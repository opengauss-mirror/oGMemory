"""Regression cases for empty strings in the default openGauss mode."""

import os
from dataclasses import replace
from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4

import psycopg2
import pytest

from billing.models import StorageSnapshot
from billing.sql_store import SQLBillingStore
from core.models import ContextNode, IndexRecord, RequestContext
from fs.sql_adapter.pool import SharedConnectionPool
from fs.sql_adapter.sql_context_fs import SQLContextFS
from fs.sql_adapter.sql_trace_store import SQLTraceEventStore
from providers.vector_index.opengauss_index import OpenGaussVectorIndex
from server.sql_control_plane_store import SQLControlPlaneStore
from service.extraction_recovery_discovery import ExtractionRecoveryDiscovery
from session.sql_archive_store import SQLSessionArchiveStore
from tests.integration.test_sql_schema_owner_upgrade import schema_database  # noqa: F401
from tests.unit.service.test_extraction_recovery_discovery import state

pytestmark = pytest.mark.integration


@pytest.fixture
def storage(schema_database):  # noqa: F811
    _, _, pool = schema_database
    fs = SQLContextFS(pool=pool)
    return pool, fs, RequestContext("acct", "alice", "agent", "session", "trace")


def test_scan_and_summary(storage):
    _, fs, ctx = storage
    node = state(ctx)
    uri = node.uri
    fs.write_node(node, ctx)
    discover = ExtractionRecoveryDiscovery(lambda: fs, fs.recovery_account_ids)
    [(recovered, task)] = discover()
    assert recovered.user_id == "alice" and task["id"] == "archive-session"
    rows, cursor = fs.scan_session_recovery("acct", limit=1)
    assert [row["uri"] for row in rows] == [uri]
    assert fs.scan_session_recovery("acct", cursor=cursor)[0] == []
    assert fs.read_node_fields(uri, ctx, "abstract").metadata["has_content"]
    profile = "ctx://acct/users/alice/memories/profile"
    fs.write_node(ContextNode(profile, "MEMORY", "profile", 0, "user:alice", "", "", "body"), ctx)
    assert [node.uri for node, _ in fs.iter_dreaming_nodes("acct")] == [profile]


@pytest.mark.parametrize("batch", [None, "requested"])
def test_trace_batch_projection(storage, batch):
    pool, _, ctx = storage
    trace = SQLTraceEventStore(pool=pool, max_turn_events=2)
    fields = dict(account_id=ctx.account_id, owner_space="user:alice", agent_id="agent", session_id="mixed")
    trace.insert(**fields, event_id=uuid4().hex, hook_type="Stop", content={"write_batch_id": "", "text": "prior"})
    for i, group in enumerate(("other", batch, "other", batch or "", None if batch else "other", batch)):
        content = {"text": str(i)}
        if group is not None:
            content["write_batch_id"] = group
        event = trace.insert(**fields, event_id=uuid4().hex, hook_type="Stop" if i == 5 else "prompt", content=content)
    result = trace.finalize_session(**fields, stop_event_index=event["event_index"])
    assert (result["event_count"], result["stored_event_count"]) == (3, 2)
    with closing(psycopg2.connect(pool.connection_string)) as conn, conn.cursor() as cur:
        SQLContextFS.bind_context(conn, ctx)
        cur.execute("SELECT content FROM trace_sessions WHERE uri=%s", (result["uri"],))
        assert [event["text"] for event in cur.fetchone()[0]] == ["1", "5"]
        cur.execute("SELECT event FROM trace_session_events WHERE evidence_uri=%s ORDER BY ordinal", (result["uri"],))
        assert [row[0]["text"] for row in cur.fetchall()] == ["1", "3", "5"]


def test_trace_without_batch(storage):
    pool, _, ctx = storage
    trace = SQLTraceEventStore(pool=pool)
    fields = dict(account_id=ctx.account_id, owner_space="user:alice", agent_id="agent", session_id="session")
    for hook in ("turn_end", "prompt", "Stop"):
        event = trace.insert(**fields, event_id=uuid4().hex, hook_type=hook, content={"text": hook})
        if hook != "prompt":
            result = trace.finalize_session(**fields, stop_event_index=event["event_index"])
    assert result["event_count"] == 2
    with closing(psycopg2.connect(pool.connection_string)) as conn, conn.cursor() as cur:
        SQLContextFS.bind_context(conn, ctx)
        cur.execute("SELECT count(*) FROM trace_session_events WHERE evidence_uri=%s", (result["uri"],))
        assert cur.fetchone() == (2,)


def test_storage_rollup(storage):
    pool, _, ctx = storage
    billing = SQLBillingStore(pool=pool)
    snap = StorageSnapshot(datetime(2026, 1, 1, tzinfo=UTC), ctx.account_id, "memory_nodes", logical_bytes=12)
    billing.write_storage_snapshots([snap])
    billing.write_storage_snapshots([snap])
    for rebuild in (False, True):
        if rebuild:
            billing.reconcile_rollups(account_id=ctx.account_id)
        with closing(psycopg2.connect(pool.connection_string)) as conn, conn.cursor() as cur:
            SQLContextFS.bind_context(conn, ctx)
            cur.execute("SELECT event_count,total_input_units FROM billing_usage_rollups WHERE account_id='acct'")
            assert cur.fetchall() == [(1, 12), (1, 12)]


def test_vector_empty_text(storage):
    pool, _, _ = storage
    if pool.dialect == "postgresql":
        with closing(psycopg2.connect(pool.connection_string)) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regtype('vector')")
            if cur.fetchone()[0] is None:
                pytest.skip("PostgreSQL vector coverage requires pgvector")
    scope = {"account_id": "acct", "owner_space": "user:alice"}
    with OpenGaussVectorIndex(pool=pool, dimension=3, table_name="review_vectors") as index:
        for uri in ("ctx://acct/short", "ctx://acct/" + "中" * 240):
            rid = IndexRecord.generate_id(uri, 0)
            index.upsert([IndexRecord(rid, uri, 0, "", scope, {"_embedding": [1., 0., 0.]})])
            assert index.get_record(rid, account_id="acct").text == ""
        assert len(index.search_by_vector([1., 0., 0.], scope, 2)) == 2


def test_control_plane_first_page(storage):
    pool, _, _ = storage
    control = SQLControlPlaneStore(pool=pool)
    control.write_json(control.global_accounts_path(), {"accounts": {"acct": {"created_at": "2026-01-01"}}})
    control.write_json(control.users_path("acct"), {"users": {"alice": {"key": "demo", "created_at": "2026-01-01"}}})
    assert control.list_accounts_page(10, "", "")[0]["account_id"] == "acct"
    assert control.list_identity_page("users", "acct", 10, "", "")[0]["user_id"] == "alice"
    assert not control.list_identity_page("users", "acct", 10, "alice", "")
    assert not control.list_accounts_page(10, "", "absent")


def test_archive_without_agent(storage):
    pool, _, _ = storage
    ctx = RequestContext("acct", "alice", "", "session", "trace")
    store = SQLSessionArchiveStore(pool=pool)
    result = store.write_archive("session", "", "", [], ctx, archive_id="test")
    assert result.success, result.error
    assert store.read_archive("session", "test", ctx)
    other = RequestContext("acct", "alice", "other", "session", "trace")
    assert store.read_archive("session", "test", other) is None
    assert store.delete_session_archives("session", other) == 0
    assert store.delete_session_archives("session", ctx) == 1


@pytest.mark.parametrize("env, expected", [
    ("OGMEM_SPLIT_OWNER_DSN", None),
    ("OGMEM_CUSTOM_OWNER_DSN", "custom_owner"),
])
def test_split_runtime_schema(env, expected, monkeypatch):
    from types import SimpleNamespace
    from fs.sql_adapter.resource_identity import validate_sql_role_targets
    from fs.sql_adapter import schema as schema_module

    dsn = os.environ.get(env)
    if not dsn:
        pytest.skip("requires separate runtime and worker accounts")
    expected = expected or psycopg2.extensions.parse_dsn(dsn)["user"]
    roles = ("ogruntime", "ogworker")
    runtime, background = [psycopg2.extensions.make_dsn(dsn, user=role) for role in roles]

    def validate(worker_dsn):
        validate_sql_role_targets(SimpleNamespace(
            sql_dialect="opengauss", sql_schema_connection_string=dsn,
            sql_connection_string=runtime, sql_worker_connection_string=worker_dsn,
        ))

    validate(background)
    explicit = psycopg2.extensions.make_dsn(background, options=f"-c search_path={expected},public")
    validate(explicit)
    if env == "OGMEM_SPLIT_OWNER_DSN":
        # A failed first DDL must roll back the planned owner namespace as well.
        with closing(psycopg2.connect(dsn)) as conn, monkeypatch.context() as patch:
            patch.setattr(schema_module, "_SCHEMA_SQL", "CREATE TABLE broken (id NOT_A_REAL_TYPE);")
            with pytest.raises(psycopg2.errors.UndefinedObject):
                schema_module.ensure_schema(conn, "opengauss")
            assert not conn.autocommit
        # Both probes and the failed initialization leave the database untouched.
        with closing(psycopg2.connect(dsn)) as conn, conn.cursor() as cur:
            cur.execute("SELECT current_schema(), EXISTS (SELECT 1 FROM pg_namespace WHERE nspname=current_user)")
            assert cur.fetchone() == ("public", False)
    app = SharedConnectionPool(
        runtime, dialect="opengauss", schema_connection_string=dsn, schema_grant_roles=roles
    )
    worker = SharedConnectionPool(background, dialect="opengauss", schema_pool=app)
    try:
        for path in ("public", f"public,{expected}"):
            wrong = psycopg2.extensions.make_dsn(background, options=f"-c search_path={path}")
            with pytest.raises(ValueError, match="same database and schema"):
                validate(wrong)
            with pytest.raises(ValueError, match="search_path"):
                SharedConnectionPool(wrong, dialect="opengauss", schema_pool=app)
        configured = SharedConnectionPool(explicit, dialect="opengauss", schema_pool=app)
        try:
            assert configured.connection_string == explicit
        finally:
            configured.close_all()
        SQLContextFS(pool=app)
        with closing(psycopg2.connect(dsn)) as conn, monkeypatch.context() as patch:
            def unexpected_ddl(_cursor):
                pytest.fail("a cache hit ran namespace DDL")

            patch.setattr(type(app.sql_dialect), "prepare_namespace", staticmethod(unexpected_ddl))
            schema_module.ensure_schema(conn, app.sql_dialect)
        validate(background)
        for pool in (app, worker):
            conn = pool.get_connection()
            try:
                SQLContextFS.bind_tenant(conn, "acct")
                with conn.cursor() as cur:
                    cur.execute("SELECT current_schema(), (SELECT count(*) FROM context_nodes)")
                    assert cur.fetchone() == (expected, 0)
            finally:
                conn.rollback()
                pool.return_connection(conn)
    finally:
        worker.close_all()
        app.close_all()


def test_identity_edges_use_uuid_equality(storage):
    from core.errors import NodeNotFoundError
    from core.graph_enums import GraphEdgeType, RawDataType
    from core.graph_models import create_graph_edge, create_raw_node
    from providers.graph_store.sql_graph_store import SQLGraphStore

    pool, _, ctx = storage
    graph = SQLGraphStore(pool=pool)
    first, second = str(uuid4()), str(uuid4())
    for node_id in (first, second):
        node = create_raw_node(RawDataType.PROMPT, "item", ctx.account_id, node_id=node_id)
        graph.create_node(node.serialize(), ctx)
    edges = [
        create_graph_edge(src, dst, GraphEdgeType.SAME_IDENTITY, ctx.account_id)
        for src, dst in ((first, second), (first.upper(), second.upper()))
    ]
    assert graph.ensure_identity_edges(edges, ctx) == 1
    assert graph.ensure_identity_edges(edges, ctx) == 0

    missing = create_graph_edge(first, str(uuid4()), GraphEdgeType.SAME_IDENTITY, ctx.account_id)
    with pytest.raises(NodeNotFoundError):
        graph.create_edge(missing, ctx)
    with pytest.raises(ValueError, match="endpoint"):
        graph.ensure_identity_edges([missing], ctx)


@pytest.mark.parametrize("kind", ["vector", "lexical"])
def test_index_initializes_before_core_schema(kind):
    from providers.lexical_index.native_sql_index import OpenGaussLexicalIndex

    owner = os.environ.get(f"OGMEM_{kind.upper()}_OWNER_DSN")
    if not owner:
        pytest.skip("requires a fresh database dedicated to this index")
    roles = ("ogruntime", "ogworker")
    app = psycopg2.extensions.make_dsn(owner, user=roles[0])
    options = dict(connection_string=app, schema_connection_string=owner, schema_grant_roles=roles)
    with closing(psycopg2.connect(owner)) as conn, conn.cursor() as cur:
        cur.execute("SELECT current_schema(), EXISTS (SELECT 1 FROM pg_namespace WHERE nspname=current_user)")
        assert cur.fetchone() == ("public", False)
    if kind == "vector":
        table = "first_vectors"
        with OpenGaussVectorIndex(**options, dialect="opengauss", table_name=table, dimension=3) as index:
            uri = "ctx://acct/users/alice/memories/event/first"
            scope = {"account_id": "acct", "owner_space": "user:alice"}
            record = IndexRecord(IndexRecord.generate_id(uri, 0), uri, 0, "first", scope, {"_embedding": [1., 0., 0.]})
            index.upsert([record])
            assert [hit.uri for hit in index.search_by_vector([1., 0., 0.], scope, 1)] == [uri]
    else:
        table = "first_lex_docs"
        with closing(OpenGaussLexicalIndex(**options, table_name="first_lex")) as index:
            assert index.health()["available"]
    with closing(psycopg2.connect(owner)) as conn, conn.cursor() as cur:
        cur.execute("SELECT schemaname FROM pg_tables WHERE tablename=%s", (table,))
        assert cur.fetchall() == [(psycopg2.extensions.parse_dsn(owner)["user"],)]


def test_first_session_write_uses_runtime_namespace():
    from providers.unified_config import OgMemConfig
    from server.memory_service import MemoryService

    owner = os.getenv("OGMEM_SESSION_OWNER_DSN")
    if not owner:
        pytest.skip("requires a fresh session database with separate owner and runtime roles")
    app = psycopg2.extensions.make_dsn(owner, user="ogruntime")
    cfg = OgMemConfig(provider="mock", storage_backend="sql", sql_dialect="opengauss",
                      sql_connection_string=app, sql_schema_connection_string=owner, vector_db_type="memory")
    service = MemoryService(cfg, defer_start=True)
    ctx = RequestContext("firstwrite", "alice", "agent", "session", "trace")
    try:
        fs = SQLContextFS(pool=service._get_shared_sql_pool())
        assert service._write_api is None
        node = state(ctx)
        with service._session_mutation_lock(ctx, refresh=False):
            fs.write_node(node, ctx)
            assert fs.read_node(node.uri, ctx).content == node.content
    finally:
        service.shutdown(join_timeout=5)


@pytest.mark.parametrize("legacy", [False, True])
def test_bot_identity_default_description(storage, monkeypatch, legacy):
    from memorybot.store import BotStore

    pool, _, ctx = storage
    if legacy:
        with monkeypatch.context() as old:
            old.setattr(pool.sql_dialect, "schema_ddl", lambda cur, sql: pool.sql_dialect.prepare_schema(sql))
            BotStore(pool=pool)
    bot = BotStore(pool=pool)
    with bot.transaction(ctx.account_id, ctx.user_id) as tx:
        row = tx.insert("bot_identity", dict(
            binding_id="bi1", user_created_at=datetime.now(UTC), agent_id="agent", is_default=True,
            operation_id="op1", request_digest="digest", default_scope={}, configured_by={},
            display_name="Bot", description="",
        ))
        assert row["description"] == ""
        assert tx.get("bot_identity", {"binding_id": "bi1"})["description"] == ""
        assert tx.list("bot_identity")[0]["description"] == ""
        assert tx.update("bot_identity", {"binding_id": "bi1"}, {"description": ""})["description"] == ""
        text = {"display_name": "名" * 64, "description": "述" * 240}
        updated = tx.update("bot_identity", {"binding_id": "bi1"}, text)
        assert all(updated[field] == value for field, value in text.items())


def test_trace_no_agent(storage):
    pool, _, ctx = storage
    trace = SQLTraceEventStore(pool=pool)
    fields = dict(account_id=ctx.account_id, owner_space="user:alice", agent_id="", session_id="no-agent")

    for hook in ("Stop", "prompt", "Stop"):
        trace.insert(**dict(fields, agent_id="another"), event_id=uuid4().hex, hook_type="Stop", content={})
        event = trace.insert(**fields, event_id=uuid4().hex, hook_type=hook, content={"text": hook})
    result = trace.finalize_session(**fields, stop_event_index=event["event_index"])
    assert result["event_count"] == 2
    with closing(psycopg2.connect(pool.connection_string)) as conn, conn.cursor() as cur:
        SQLContextFS.bind_context(conn, ctx)
        cur.execute("SELECT count(*) FROM trace_session_events WHERE evidence_uri=%s", (result["uri"],))
        assert cur.fetchone() == (2,)
    assert trace.dreaming_trace_is_visible(result["uri"], replace(ctx, agent_id=""))
    assert not trace.dreaming_trace_is_visible(result["uri"], ctx)
    trace.enqueue_skill_candidate_from_trace(
        account_id=ctx.account_id, agent_id="", session_id=fields["session_id"],
        turn_id=result["turn_id"], trace_uri=result["uri"],
    )
    [turn] = trace.claim_skill_candidates(account_id=ctx.account_id, worker_id="test", limit=1, lease_seconds=30)
    assert turn["agent_id"] == ""


@pytest.mark.parametrize("valid_owner", [True, False])
def test_legacy_graph_owner_backfill(storage, valid_owner):
    from pathlib import Path

    from providers.graph_store.sql_graph_store import SQLGraphStore

    pool, _, ctx = storage
    schema = (Path(__file__).parents[2] / "fs/sql_adapter/graph_schema.sql").read_text()
    legacy = schema.split("DO $$ BEGIN", 1)[0]
    with closing(psycopg2.connect(pool.connection_string)) as conn, conn, conn.cursor() as cur:
        cur.execute(legacy)
        cur.execute("ALTER TABLE graph_nodes DROP COLUMN owner_space")
        cur.execute("INSERT INTO graph_nodes(node_id,node_type,account_id,metadata) VALUES(%s,'raw',%s,%s)",
                    (str(uuid4()), ctx.account_id, '{"owner_space":"user:alice"}' if valid_owner else '{}'))
    if not valid_owner:
        with pytest.raises(psycopg2.Error, match="valid owner_space"):
            SQLGraphStore(pool=pool)
        with closing(psycopg2.connect(pool.connection_string)) as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema=current_schema() "
                        "AND table_name='graph_nodes' AND column_name='owner_space'")
            assert cur.fetchone() == (0,)
        return
    SQLGraphStore(pool=pool)
    with closing(psycopg2.connect(pool.connection_string)) as conn, conn.cursor() as cur:
        SQLContextFS.bind_context(conn, ctx)
        cur.execute("SELECT is_nullable FROM information_schema.columns WHERE table_schema=current_schema() "
                    "AND table_name='graph_nodes' AND column_name='owner_space'")
        assert cur.fetchone() == ("NO",)
        cur.execute("SELECT owner_space FROM graph_nodes")
        assert cur.fetchall() == [("user:alice",)]


@pytest.mark.parametrize("legacy", [False, True])
def test_vector_full_length_body(storage, legacy):
    from index.index_record_builder import build_index_records

    pool, fs, ctx = storage
    uri = "ctx://acct/users/alice/memories/event/".ljust(512, "x")
    node = ContextNode(uri, "MEMORY", "event", 0, "user:alice", "summary", "", "body")
    fs.write_node(node, ctx)
    records = build_index_records(node)
    for record in records:
        record.metadata["_embedding"] = [1., 0., 0.]
    if pool.dialect == "postgresql":
        with closing(psycopg2.connect(pool.connection_string)) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regtype('vector')")
            if cur.fetchone()[0] is None:
                pytest.skip("requires pgvector")
    options = dict(pool=pool, dimension=3, table_name="long_vectors")
    if legacy:
        with OpenGaussVectorIndex(**options) as index:
            index.upsert(records[:1])
        with closing(psycopg2.connect(pool.connection_string)) as conn, conn, conn.cursor() as cur:
            old_type = "NVARCHAR2(512)" if pool.dialect == "opengauss" else "VARCHAR(512)"
            cur.execute(f"ALTER TABLE long_vectors ALTER COLUMN uri TYPE {old_type}")
            cur.execute("ALTER TABLE long_vectors ALTER COLUMN node_uri TYPE VARCHAR(512)")
    with OpenGaussVectorIndex(**options) as index:
        if legacy:
            assert index.get_record(records[0].id, account_id="acct").uri == uri
        index.upsert(records)
        body = next(record for record in records if record.level == 2)
        assert index.get_record(body.id, account_id="acct").uri == uri + "/content.md"


def test_agent_optional_text(storage):
    pool, _, ctx = storage
    control = SQLControlPlaneStore(pool=pool)
    control.write_json(control.global_accounts_path(), {"accounts": {"acct": {"created_at": "2026-01-01"}}})
    control.write_json(control.users_path("acct"), {"users": {"alice": {"key": "ordinary", "created_at": "2026-01-01"}}})
    control.write_json(control.agents_path(ctx.account_id), {"agents": {
        "agent": {"owner_user_id": "alice", "created_at": "2026-01-01"}}})
    full = control.read_json(control.agents_path(ctx.account_id), {})["agents"]["agent"]
    [paged] = control.list_identity_page("agents", ctx.account_id, 10, "", "")
    for key in ("purpose", "provisioning_operation_id", "display_name", "description"):
        assert full[key] == paged[key] == ""


def test_legacy_agent_chinese_limits(schema_database):  # noqa: F811
    from pathlib import Path

    _, _, pool = schema_database
    fixture = Path(__file__).parents[1] / "fixtures/sql/pre_default_a.sql"
    with closing(psycopg2.connect(pool.connection_string)) as conn, conn, conn.cursor() as cur:
        cur.execute(fixture.read_text())
        cur.execute("INSERT INTO cp_accounts(account_id) VALUES ('acct')")
        cur.execute("INSERT INTO cp_users(account_id,user_id,key) VALUES ('acct','alice','old-key')")
        cur.execute("INSERT INTO cp_agents(account_id,agent_id,owner_user_id,purpose,"
                    "provisioning_operation_id,display_name,description) VALUES "
                    "('acct','old','alice','bot','operation','old name','old description')")
    control = SQLControlPlaneStore(pool=pool)
    with closing(psycopg2.connect(pool.connection_string)) as conn, conn, conn.cursor() as cur:
        cur.execute("UPDATE cp_agents SET description='' WHERE agent_id='old'")
    users_path = control.users_path("acct")
    users = control.read_json(users_path, {})
    users["users"]["alice"]["key"] = "new-key"
    control.write_json(users_path, users)
    assert control.resolve_user_key("new-key", "acct")["user_id"] == "alice"
    agents_path = control.agents_path("acct")
    agents = control.read_json(agents_path, {})
    agents["agents"]["old"].update(display_name="名" * 64, description="述" * 240)
    control.write_json(agents_path, agents)
    [agent] = control.list_identity_page("agents", "acct", 10, "", "")
    assert (agent["display_name"], agent["description"]) == ("名" * 64, "述" * 240)


def test_upgraded_layout_matches_fresh_database(schema_database):  # noqa: F811
    """Compare a full byte-width installation to a fresh default-A installation."""
    from pathlib import Path
    from psycopg2 import sql
    from memorybot.store import BotStore
    from providers.graph_store.sql_graph_store import SQLGraphStore
    from server.space_repository import SpaceRepository

    dialect, _, pool = schema_database
    if dialect != "opengauss":
        pytest.skip("openGauss A-mode width upgrade")

    def install(target):
        SQLContextFS(pool=target)
        SQLGraphStore(pool=target)
        SpaceRepository(target)
        BotStore(pool=target)

    def layout(target):
        with closing(psycopg2.connect(target.connection_string)) as conn, conn.cursor() as cur:
            cur.execute("""SELECT table_name, column_name, udt_name, character_maximum_length, is_nullable
                           FROM information_schema.columns WHERE table_schema=current_schema()""")
            columns = set(cur.fetchall())
            cur.execute("""SELECT tablename, policyname, policycmd FROM pg_rlspolicies
                           WHERE schemaname=current_schema()""")
            policies = set(cur.fetchall())
            cur.execute("""SELECT c.relname, t.tgname, t.tgenabled FROM pg_trigger t
                           JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
                           WHERE n.nspname=current_schema() AND NOT t.tgisinternal""")
            triggers = set(cur.fetchall())
            cur.execute("SELECT tablename, indexname FROM pg_indexes WHERE schemaname=current_schema()")
            indexes = set(cur.fetchall())
            cur.execute("""SELECT c.relname, k.conname, k.contype, k.convalidated FROM pg_constraint k
                           JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
                           WHERE n.nspname=current_schema()""")
            constraints = set(cur.fetchall())
            return columns, policies, triggers, indexes, constraints

    root = Path(__file__).parents[2]
    with closing(psycopg2.connect(pool.connection_string)) as conn, conn, conn.cursor() as cur:
        cur.execute("SHOW sql_compatibility")
        if cur.fetchone() != ("A",):
            pytest.skip("requires A mode")
        for file in ("fs/sql_adapter/db_schema.sql", "fs/sql_adapter/graph_schema.sql",
                     "server/space_schema.sql", "memorybot/schema.sql"):
            ddl = pool.sql_dialect.prepare_schema((root / file).read_text())
            pool.sql_dialect.execute_schema_ddl(cur, ddl)
        cur.execute("INSERT INTO cp_accounts(account_id) VALUES ('preserve-me')")

        cur.execute("INSERT INTO billing_plans(plan_id,name) VALUES ('base','Original')")
        cur.execute("INSERT INTO billing_account_subscriptions(account_id,plan_id,webhook_url) "
                    "VALUES ('acct','base','https://example.org')")

    install(pool)
    ctx = RequestContext("acct", "alice", "agent", "session", "trace")
    SQLContextFS(pool=pool).write_node(state(ctx), ctx)
    reference = "fresh_" + uuid4().hex
    with closing(psycopg2.connect(pool.connection_string)) as conn, conn.cursor() as cur:
        cur.execute("UPDATE billing_plans SET rate_card_id='new-rate' WHERE plan_id='base'")
        cur.execute("SELECT rate_card_id FROM billing_plan_pricing_history WHERE plan_id='base' ORDER BY revision_id")
        assert cur.fetchall() == [("default",), ("new-rate",)]
        cur.execute("UPDATE billing_account_subscriptions SET billing_mode='external' WHERE account_id='acct'")
        cur.execute("SELECT billing_mode FROM billing_subscription_pricing_history "
                    "WHERE account_id='acct' ORDER BY revision_id")
        assert cur.fetchall() == [("managed",), ("external",)]
        cur.execute("SELECT account_id FROM billing_storage_accounts WHERE account_id='acct'")
        assert cur.fetchone() == ("acct",)
        cur.execute("SELECT account_id FROM cp_accounts")
        assert cur.fetchall() == [("preserve-me",)]
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(reference)))
        conn.commit()
        fresh = SharedConnectionPool(psycopg2.extensions.make_dsn(
            pool.connection_string, options=f"-c search_path={reference}"), dialect=dialect)
        try:
            install(fresh)
            for upgraded, expected in zip(layout(pool), layout(fresh), strict=True):
                assert upgraded == expected
        finally:
            fresh.close_all()
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(reference)))
            conn.commit()


def test_column_upgrade_with_semicolons(schema_database):  # noqa: F811
    dialect, _, pool = schema_database
    if dialect != "opengauss":
        pytest.skip("openGauss column migration")
    with closing(psycopg2.connect(pool.connection_string)) as conn, conn, conn.cursor() as cur:
        cur.execute("SHOW sql_compatibility")
        if cur.fetchone() != ("A",):
            pytest.skip("requires A mode")
        cur.execute("CREATE TABLE migration_probe (label VARCHAR(64))")
        pool.sql_dialect.apply_schema(cur, """
            CREATE TABLE IF NOT EXISTS migration_probe (
                note TEXT DEFAULT 'a;b', -- ; ignored
                label VARCHAR(64)
            );
            ALTER TABLE migration_probe ADD COLUMN IF NOT EXISTS note TEXT DEFAULT 'a;b';
        """)
        cur.execute("INSERT INTO migration_probe(label) VALUES (%s) RETURNING label, note", ("名" * 64,))
        assert cur.fetchone() == ("名" * 64, "a;b")


def test_concurrent_first_core_initialization_runs_ddl_once(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Barrier

    from fs.sql_adapter import schema
    from fs.sql_adapter.opengauss_dialect import OpenGaussDialect

    dsn = os.environ.get("OGMEM_CONCURRENT_OWNER_DSN")
    if not dsn:
        pytest.skip("requires a fresh default-A database dedicated to concurrent initialization")
    owner = psycopg2.extensions.parse_dsn(dsn)["user"]
    with closing(psycopg2.connect(dsn)) as conn, conn.cursor() as cur:
        cur.execute("SHOW sql_compatibility")
        assert cur.fetchone() == ("A",)
        cur.execute("SELECT current_schema(), EXISTS (SELECT 1 FROM pg_namespace WHERE nspname=current_user)")
        assert cur.fetchone() == ("public", False)

    before_lock = Barrier(2)
    lock_keys = []
    ddl_runs = []
    acquire = schema._acquire_target_lock
    apply = OpenGaussDialect.apply_schema

    @contextmanager
    def acquire_together(key, **kwargs):
        lock_keys.append(key)
        before_lock.wait(timeout=20)
        with acquire(key, **kwargs):
            yield

    def record_ddl(dialect, cursor, ddl):
        ddl_runs.append(cursor.connection.get_backend_pid())
        apply(dialect, cursor, ddl)

    def initialize():
        with closing(psycopg2.connect(dsn)) as conn:
            schema.ensure_schema(conn, "opengauss")
            with conn.cursor() as cur:
                cur.execute("SELECT current_schema(), EXISTS (SELECT 1 FROM pg_tables "
                            "WHERE schemaname=current_schema() AND tablename='context_nodes')")
                assert cur.fetchone() == (owner, True)

    monkeypatch.setattr(schema, "_schema_ensured", set())
    monkeypatch.setattr(OpenGaussDialect, "apply_schema", record_ddl)
    with monkeypatch.context() as patch:
        patch.setattr(schema, "_acquire_target_lock", acquire_together)
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(initialize)
            second = workers.submit(initialize)
            first.result(timeout=60)
            second.result(timeout=60)

    # The same logical lock must also be used once the owner schema exists.
    @contextmanager
    def record_lock(key, **kwargs):
        lock_keys.append(key)
        with acquire(key, **kwargs):
            yield

    monkeypatch.setattr(schema, "_acquire_target_lock", record_lock)
    initialize()
    assert len(ddl_runs) == 1, f"core DDL ran on backend sessions {ddl_runs}"
    assert len(lock_keys) == 3 and lock_keys[0] == lock_keys[1] == lock_keys[2]


def test_policy_conversion_rejects_non_ascii_table_without_rewriting_schema(schema_database):  # noqa: F811
    dialect, namespace, pool = schema_database
    if dialect != "opengauss":
        pytest.skip("requires openGauss policy conversion")
    sql_dialect = pool.sql_dialect
    with closing(psycopg2.connect(pool.connection_string)) as conn, conn, conn.cursor() as cur:
        cur.execute("SHOW sql_compatibility")
        if cur.fetchone() != ("A",):
            pytest.skip("requires A mode")
        cur.execute("CREATE TABLE demo (allowed boolean); CREATE TABLE demoé (allowed boolean)")
        policy = "CREATE POLICY verify_policy ON demoé USING (true) WITH CHECK (allowed);"
        with pytest.raises(ValueError, match="Unsupported CREATE POLICY table name 'demoé'"):
            sql_dialect.apply_schema(cur, policy)

        cur.execute("SELECT tablename FROM pg_rlspolicies WHERE schemaname=%s AND policyname='verify_policy'",
                    (namespace,))
        assert cur.fetchall() == []
        cur.execute("SELECT k.conname FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid "
                    "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s "
                    "AND c.relname IN ('demo','demoé')", (namespace,))
        assert cur.fetchall() == []


@pytest.mark.parametrize("legacy", [False, True], ids=["fresh", "upgrade"])
def test_document_resource_multibyte_fields(schema_database, legacy):  # noqa: F811
    from core.document_backend import DocumentRef
    from core.knowledge_base import KnowledgeBase
    from core.resource_models import DocumentResource
    from core.tenant_scope import DBTenantScope, tenant_scope
    from server.document_resource_store import SQLDocumentResourceStore

    dialect, _, pool = schema_database
    if dialect != "opengauss":
        pytest.skip("requires default-A column semantics")
    account = "document-name"
    base = KnowledgeBase(account, uuid4(), "Documents", "shared", None, "external/ragflow", uuid4().hex)

    def ref(filename, media_type="text/plain"):
        return DocumentRef(DocumentResource(account, uuid4(), filename, media_type),
                           base.backend, base.namespace, uuid4().hex)

    with tenant_scope(DBTenantScope(account, scope_mode="system_worker", worker_mode="tenant_purge")):
        store = SQLDocumentResourceStore(pool)
        store.catalog.add(base, {})
        if legacy:
            old_bound = ref("legacy-bound.txt")
            old_pending = ref("legacy-pending.txt")
            store.add(old_bound)
            store.track_pending_upload(old_pending)
            with closing(psycopg2.connect(pool.connection_string)) as conn, conn, conn.cursor() as cur:
                for table in ("document_resource_bindings", "document_resource_pending_uploads"):
                    cur.execute(f"ALTER TABLE {table} ALTER COLUMN filename TYPE VARCHAR(255), "
                                "ALTER COLUMN media_type TYPE VARCHAR(255)")
            store = SQLDocumentResourceStore(pool)
            assert store.get(account, old_bound.resource.resource_id).ref == old_bound

        prefix = "text/plain; title="
        media_type = prefix + "文" * (255 - len(prefix))
        pending = ref("待" * 251 + ".txt", media_type)
        store.track_pending_upload(pending)
        seen = []

        def collect(item):
            seen.append(item)
            return True

        assert store.retry_pending_uploads(account, base.backend, base.namespace, collect)
        assert pending in seen
        if legacy:
            assert old_pending in seen
        bound = ref("文" * 251 + ".txt", media_type)
        store.add(bound)
        assert store.get(account, bound.resource.resource_id).ref == bound


@pytest.mark.parametrize("legacy", [False, True])
def test_knowledge_base_multibyte_name_via_api(schema_database, legacy, tmp_path, monkeypatch):  # noqa: F811
    from contextlib import nullcontext
    from types import SimpleNamespace

    from flask import Flask

    from core.knowledge_base import KnowledgeBase
    from core.tenant_scope import DBTenantScope, tenant_scope
    from providers.unified_config import ExternalKnowledgeBaseConfig, KnowledgeBaseConfig, OgMemConfig
    from server.api_keys import APIKeyManager
    from server.control_plane_store import ControlPlaneStore
    from server.document_resource_api import create_document_resource_blueprint
    from server.document_resource_runtime import DocumentResourceRuntime
    from server.document_resource_store import SQLDocumentResourceStore
    from tests.integration.test_sql_schema_owner_upgrade import is_default_a

    _, schema_name, pool = schema_database
    account = "kb-name-test"
    config = OgMemConfig(
        role_control_enabled=True,
        root_api_key="fixture-root",
        knowledge_base=KnowledgeBaseConfig(
            mode="external",
            external=ExternalKnowledgeBaseConfig("ragflow", "https://fixture.invalid", "fixture-key", {}),
        ),
    )
    control = ControlPlaneStore(mount_prefix="", local_root=str(tmp_path))
    key = APIKeyManager(control).create_account(account, "admin")
    old_base = None
    if legacy:
        store = SQLDocumentResourceStore(pool)
        old_base = KnowledgeBase(account, uuid4(), "Existing library", "shared", None,
                                 "external/ragflow", uuid4().hex)
        with tenant_scope(DBTenantScope(account, scope_mode="system_worker", worker_mode="tenant_purge")):
            store.catalog.add(old_base, {})
        with closing(psycopg2.connect(pool.connection_string)) as conn, conn, conn.cursor() as cur:
            cur.execute("ALTER TABLE knowledge_bases ALTER COLUMN name TYPE VARCHAR(128)")

    runtime = DocumentResourceRuntime(config, pool, control)
    # Only provider dataset provisioning is mocked; HTTP, auth, validation and SQL catalog remain real.
    monkeypatch.setattr(runtime, "_adapter", lambda: nullcontext(SimpleNamespace(create_dataset=lambda name: name)))
    app = Flask(__name__)
    app.testing = True
    app.register_blueprint(create_document_resource_blueprint(lambda: runtime, lambda exc: pytest.fail(str(exc))))
    client = app.test_client()
    headers = {"X-API-Key": key}
    endpoint = "/api/v1/knowledge-bases"
    initial = "文" * 128
    updated = "库" * 128
    created = client.post(endpoint, headers=headers, json={"name": initial, "visibility": "shared"})
    assert created.status_code == 201, created.get_json()
    assert created.get_json()["name"] == initial
    identifier = created.get_json()["id"]
    renamed = client.patch(f"{endpoint}/{identifier}", headers=headers, json={"name": updated})
    assert renamed.status_code == 200, renamed.get_json()
    assert renamed.get_json()["name"] == updated
    # Reopen schema initialization to verify idempotence and persisted legacy/new rows.
    reopened = SQLDocumentResourceStore(pool)
    with tenant_scope(DBTenantScope(account, scope_mode="system_worker", worker_mode="tenant_purge")):
        names = {str(base.id): base.name for base, _ in reopened.catalog.list(account)}
    assert names[identifier] == updated
    if old_base is not None:
        assert names[str(old_base.id)] == old_base.name

    with closing(psycopg2.connect(pool.connection_string)) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT data_type, character_maximum_length, is_nullable FROM information_schema.columns "
            "WHERE table_schema=%s AND table_name='knowledge_bases' AND column_name='name'",
            (schema_name,),
        )
        assert cur.fetchone() == ("nvarchar2" if is_default_a(pool) else "character varying", 128, "NO")


def test_tool_artifacts_without_agent_are_isolated(schema_database):  # noqa: F811
    from features.tool_result_externalization.store_base import ArtifactNotVisibleError
    from features.tool_result_externalization.store_sql import SQLToolResultArtifactStore
    from tests.unit.features.test_tool_result_externalization import _metadata

    _, _, pool = schema_database
    store = SQLToolResultArtifactStore(pool=pool)
    no_agent = RequestContext("acct", "user", "", "session", "trace")
    with_agent = replace(no_agent, agent_id="agent")
    artifact_id = "tr_" + "a" * 32
    ephemeral = replace(_metadata(artifact_id, "no-agent output"), owner_agent_id="")
    agent_owned = _metadata(artifact_id, "agent output")
    assert store.write(ephemeral, "no-agent output", no_agent) is False
    assert store.write(ephemeral, "no-agent output", no_agent) is True
    with pytest.raises(ArtifactNotVisibleError):
        store.read_all(artifact_id, "session", with_agent)
    assert store.write(agent_owned, "agent output", with_agent) is False

    for ctx, metadata, output in (
        (no_agent, ephemeral, "no-agent output"),
        (with_agent, agent_owned, "agent output"),
    ):
        assert store.read_all(artifact_id, "session", ctx) == (metadata, output)
        assert store.read_metadata(artifact_id, "session", ctx) == metadata
        assert store.read_range(artifact_id, "session", ctx, 0, 4)["content"] == output[:4]
        assert [row["owner_agent_id"] for row in store.list("session", ctx)["artifacts"]] == [ctx.agent_id]

        # Verify row-level authorization with no application owner WHERE clause.
        conn = pool.get_connection()
        try:
            store.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute("SELECT output_text FROM tool_result_artifacts")
                assert cur.fetchall() == [(output,)]
        finally:
            conn.rollback()
            pool.return_connection(conn)

    assert store.list("session", replace(no_agent, agent_id="/"))["artifacts"] == []
    older_id = "tr_" + "9" * 32
    older = replace(ephemeral, artifact_id=older_id)
    assert store.write(older, "no-agent output", no_agent) is False
    first_page = store.list("session", no_agent, limit=1)
    assert first_page["next_cursor"] == artifact_id
    next_page = store.list("session", no_agent, limit=1, cursor=first_page["next_cursor"])
    assert [row["artifact_id"] for row in next_page["artifacts"]] == [older_id]
    with pytest.raises(ValueError, match="invalid cursor"):
        store.list("session", with_agent, cursor=older_id)

    assert store.delete_session_artifacts("session", no_agent) == 2
    assert store.list("session", no_agent)["artifacts"] == []
    assert store.read_all(artifact_id, "session", with_agent) == (agent_owned, "agent output")


def test_feedback_taskless_and_outcomes_in_default_a_mode(storage):
    from core.errors import AccessDeniedError
    from fs.sql_adapter.feedback_store import SQLFeedbackStore
    from tests.feedback_samples import ASSESSMENT, CHAIN, MANIFEST, RESULT, RUN

    pool, _, ctx = storage
    store = SQLFeedbackStore(pool=pool)
    trace_uri = f"ctx://{ctx.account_id}/traces/{ctx.session_id}/turns/turn-1"
    item_uri = f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/memories/tool_units/export"
    unbound = dict(MANIFEST, account_id=ctx.account_id, owner_space=ctx.user_space_name(),
                   agent_id=ctx.agent_id, session_id=ctx.session_id, run_id="", retrieval_id="r-unbound",
                   items=[{**MANIFEST["items"][0], "account_id": ctx.account_id,
                           "owner_space": f"agent:{ctx.agent_id}", "uri": item_uri}])
    store.save_manifest(ctx, unbound)
    store.save_assessment(ctx, dict(ASSESSMENT, account_id=ctx.account_id, owner_space=ctx.user_space_name(),
                                    agent_id=ctx.agent_id, event_id="step-fail", assessment_id="a-step",
                                    run_id="", phase="", subject_type="step", subject_id="step-1",
                                    retrieval_id="", item_id="", source_tier="tool", verdict="failure",
                                    reason="timeout", source_ref=trace_uri + "#event-1"))
    store.register_run(ctx, dict(RUN, account_id=ctx.account_id, owner_space=ctx.user_space_name(), agent_id=ctx.agent_id))
    store.save_binding(ctx, dict(CHAIN, account_id=ctx.account_id, owner_space=ctx.user_space_name(), agent_id=ctx.agent_id))
    store.save_assessment(ctx, dict(RESULT, account_id=ctx.account_id, owner_space=ctx.user_space_name(),
                                    agent_id=ctx.agent_id, source_ref=trace_uri))
    assert store.outcomes(ctx, trace_uri) == {"first": "success"}

    store.revoke_source(replace(ctx, session_id=""), item_uri)
    with pytest.raises(AccessDeniedError):
        store.get_manifest(ctx, "r-unbound")
    store.delete_session(ctx, ctx.session_id)
    with closing(psycopg2.connect(pool.connection_string)) as conn, conn.cursor() as cur:
        SQLContextFS.bind_context(conn, ctx)
        cur.execute("SELECT count(*) FROM feedback_log WHERE account_id=%s", (ctx.account_id,))
        assert cur.fetchone() == (0,)
