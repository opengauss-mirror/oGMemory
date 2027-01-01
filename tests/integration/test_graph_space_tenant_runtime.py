"""Graph and shared-space operations with an ordinary database role."""

import os
from contextlib import closing
from dataclasses import replace
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn, parse_dsn

from core.graph_enums import RawDataType
from core.models import ContextNode, IndexRecord, RequestContext
from core.tenant_scope import DBTenantScope, current_tenant_scope, tenant_scope
from fs.sql_adapter.pool import SharedConnectionPool
from fs.sql_adapter.sql_context_fs import SQLContextFS
from providers.graph_store.sql_graph_store import SQLGraphStore
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService
from server.space_repository import SpaceRepository
from server.sql_control_plane_store import SQLControlPlaneStore
from service.graph_service import GraphService
from service.shared_memory import SharedMemoryRetrievalService
from service.space_lifecycle import SpaceMemoryWorker
from server.api_keys import APIKeyManager
from providers.embedder.mock_embedder import MockEmbedder
from tests.integration.test_shared_space_lifecycle import EvidenceLLM, project_items

pytestmark = pytest.mark.integration


@pytest.fixture
def tenant_database():
    app_dsn = os.environ.get("TEST_TENANT_APP_DSN")
    owner_dsn = os.environ.get("TEST_TENANT_OWNER_DSN")
    if not app_dsn or not owner_dsn:
        pytest.skip("Isolated owner and application SQL role DSNs select this scenario")
    namespace = "tenant_authorized_" + uuid4().hex[:12]
    with psycopg2.connect(owner_dsn) as owner:
        with owner.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(namespace)))
    pool = SharedConnectionPool(
        make_dsn(app_dsn, options=f"-c search_path={namespace},public"),
        dialect=os.environ.get("TEST_TENANT_SQL_DIALECT", "opengauss"),
        schema_connection_string=make_dsn(owner_dsn, options=f"-c search_path={namespace},public"),
        enforce_db_isolation=True,
        schema_grant_roles=(parse_dsn(app_dsn)["user"],),
    )
    try:
        fs = SQLContextFS(pool=pool)
        ctx = RequestContext("authorized-" + uuid4().hex[:12], "alice", "ops", "session", "trace")
        SQLControlPlaneStore(pool=pool).create_account_with_admin(ctx.account_id, ctx.user_id, uuid4().hex)
        with tenant_scope(DBTenantScope.from_context(ctx)):
            yield pool, fs, ctx
    finally:
        pool.close_all()
        with psycopg2.connect(owner_dsn) as owner:
            with owner.cursor() as cur:
                cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(namespace)))


def test_ordinary_role_manages_owned_graph_and_creates_team(tenant_database):
    pool, _, ctx = tenant_database
    graph = SQLGraphStore(pool=pool)
    service = GraphService(graph)
    raw = service.create_raw_node(RawDataType.PROMPT, "authorized graph", ctx, node_id=str(uuid4()))
    extracted = service.create_extracted_node(raw.node_id, "authorized", "schema", ctx, node_id=str(uuid4()))
    memory = service.create_memory_node("authorized memory", ctx, supporting_node_ids=[extracted.node_id, raw.node_id],
                                        node_id=str(uuid4()))
    assert graph.get_node(memory.node_id, ctx).summary == "authorized memory"
    neighbors = graph.get_neighbors(extracted.node_id, ctx)
    assert len(neighbors) == 2
    for node, edge, _ in neighbors:
        assert graph.get_edge(edge.edge_id, ctx) == edge
        assert node.node_id in {raw.node_id, memory.node_id}
    graph.update_node({**raw.serialize(), "content": "updated graph"}, ctx)
    assert graph.get_node(raw.node_id, ctx).content == "updated graph"
    count = graph.get_graph_stats(ctx).total_nodes
    print({"request": "create and inspect owned graph", "nodes": count}, flush=True)
    assert count == 3

    spaces = SpaceRepository(pool)
    team = spaces.create_space(ctx, {"name": "Authorized team"})
    assert team["space"]["owner_user_id"] == ctx.user_id
    assert spaces.list_spaces(ctx)["items"][0]["space_id"] == team["space_id"]
    other = spaces.create_space(ctx, {"name": "Second team"})
    first = spaces.list_spaces(ctx, limit=1)
    assert first["next_cursor"]
    second = spaces.list_spaces(ctx, limit=1, cursor=first["next_cursor"])
    assert [page["items"][0]["space_id"] for page in (first, second)] == sorted(
        [team["space_id"], other["space_id"]]
    )
    assert spaces.list_principals(ctx, kind="user")["items"][0]["id"] == ctx.user_id
    assert spaces.list_audit(ctx, team["space_id"], action="space.create")["items"]


@pytest.mark.parametrize("legacy_source", [False, True])
def test_authorized_member_reads_published_team_memory_and_restores_scope(tenant_database, legacy_source):
    pool, fs, ctx = tenant_database
    alice = replace(ctx, agent_id='', visible_owner_spaces=('user:alice',))
    APIKeyManager(SQLControlPlaneStore(pool=pool)).register_user(ctx.account_id, 'bob')
    uri = f'ctx://{ctx.account_id}/users/alice/memories/event/connection'
    if legacy_source:
        from pathlib import Path

        uri = uri.ljust(512, '茶')
        ddl = (Path(__file__).parents[2] / 'server/space_schema.sql').read_text()
        with pool.schema_connection() as conn, conn, conn.cursor() as cur:
            dialect = pool.sql_dialect
            dialect.execute_schema_ddl(cur, dialect.prepare_schema(ddl))
            # Existing sources predate installation of the revision trigger.
            cur.execute('DROP TRIGGER ogmemory_space_source_revision ON context_nodes')
    node = ContextNode(uri, 'MEMORY', 'event', 0, 'user:alice', 'Connection pool', 'Connection pool',
                              'Check connection leaks and long running transactions.')
    if legacy_source:
        fs.write_node(node, alice)
    repository = SpaceRepository(pool)
    first = repository.list_principals(alice, kind='user', limit=1)
    assert first['next_cursor']
    second = repository.list_principals(alice, kind='user', limit=1, cursor=first['next_cursor'])
    assert [page['items'][0]['id'] for page in (first, second)] == ['alice', 'bob']
    assert second['next_cursor'] is None
    repository.create_space(alice, {'space_id': 'ops', 'name': 'Operations'})
    repository.set_members(alice, 'ops', {'members': [
        {'principal': 'user:alice', 'role': 'manager'}, {'principal': 'user:bob', 'role': 'member'},
    ]}, expected_rev=1)
    repository.put_source(alice, 'ops', 'source', {'principal': 'user:alice', 'memory_types': ['event']}, expected_rev=0)
    repository.save_rule(alice, 'ops', 'rule', {'name': 'Connection guide', 'spec': {
        'memory_types': ['event'], 'description': 'Reusable connection troubleshooting.', 'output_kind': 'experience',
        'trigger_policy': {'debounce_seconds': 0, 'min_interval_seconds': 0, 'reconcile_seconds': 1},
    }}, expected_rev=0)
    assert repository.list_rules(alice, 'ops')['items'][0]['rule_id'] == 'rule'
    if not legacy_source:
        fs.write_node(node, alice)
    with tenant_scope(DBTenantScope(ctx.account_id, 'system_worker')):
        repository.dispatch_source_events(ctx.account_id)
        with repository.transaction(ctx.account_id) as cur:
            cur.execute('UPDATE space_rule_runtime SET next_run_at=NOW() WHERE account_id=%s', (ctx.account_id,))
        repository.reconcile_due_rules(ctx.account_id)
        job = repository.claim_job(ctx.account_id)
        assert job is not None
        SpaceMemoryWorker(repository, EvidenceLLM(), worker_count=1)._execute(job)
        completed = next(item for item in repository.list_jobs(alice, 'ops')['items'] if item['job_id'] == job['job_id'])
        assert completed['state'] == 'SUCCEEDED'
        index = project_items(repository, alice)

    bob = replace(ctx, user_id='bob', agent_id='', visible_owner_spaces=('user:bob',))
    scope = DBTenantScope.from_context(bob)
    with tenant_scope(scope):
        result = SharedMemoryRetrievalService(repository, index, MockEmbedder()).search(
            bob, 'connection', ['ops'], mode='hybrid')
        print({"request": "member hybrid search", "visible_items": len(result['items'])}, flush=True)
        assert len(result['items']) == 1
        assert 'connection' in result['items'][0]['content'].lower()
        assert current_tenant_scope() == scope
        with repository.transaction(ctx.account_id, write=False) as cur:
            [visible] = repository._visible_rows(cur, bob, ['ops'])
            assert repository._visible_rows(cur, bob, ['ops'], after=visible['item_id']) == []
            cur.execute("SELECT current_setting('app.scope_mode') AS mode, current_setting('app.owner_spaces') AS owners")
            assert dict(cur.fetchone()) == {'mode': 'strict', 'owners': dict(scope.settings())['app.owner_spaces']}


@pytest.mark.parametrize("storage_dialect", ["opengauss", None])
def test_configured_projection_initializes_with_schema_owner(tenant_database, storage_dialect):
    pool, _, ctx = tenant_database
    owner_dsn = pool._schema_connection_string
    cfg = OgMemConfig(
        storage_backend="sql", sql_dialect=storage_dialect,
        sql_connection_string=pool.connection_string, sql_schema_connection_string=owner_dsn,
        vector_db_type="opengauss", opengauss_dimension=2,
        opengauss_connection_string=make_dsn(pool.connection_string, application_name="graph-vector"),
        opengauss_table_name="handoff_vectors",
    )
    service = MemoryService(config=cfg, defer_start=True)
    print({"request": "initialize configured shared vector index", "table": "handoff_vectors", "dialect": cfg.sql_dialect}, flush=True)
    try:
        index = service._get_shared_vector_index()
        uri = f"ctx://{ctx.account_id}/users/alice/memories/event/vector"
        index.upsert([IndexRecord(
            id=IndexRecord.generate_id(uri, 0), uri=uri, level=0, text="owned vector",
            filters={"account_id": ctx.account_id, "owner_space": ctx.user_space_name()},
            metadata={"_embedding": [1., 0.]},
        )])
        with pytest.raises(ValueError, match="owner_space"):
            index.search_by_vector([1., 0.], filters={"account_id": ctx.account_id}, top_k=2)
        hits = index.search_by_vector(
            [1., 0.], filters={"account_id": ctx.account_id, "owner_space": ctx.user_space_name()}, top_k=2
        )
        print({"result": [hit.uri for hit in hits]}, flush=True)
        assert [hit.uri for hit in hits] == [uri]
    finally:
        if service._sql_pool is not None:
            service._sql_pool.close_all()


def test_runtime_reopens_existing_outbox_and_drains_events(tenant_database):
    from commit.sql_outbox_store import SQLOutboxStore

    pool, _, ctx = tenant_database
    role = parse_dsn(pool.connection_string)["user"]
    uri = f"ctx://{ctx.account_id}/users/alice/memories/event/reopen"
    queue = SQLOutboxStore(pool=pool)
    first = queue.register_delete(uri, ctx)

    # Model an existing installation missing the runtime sequence grant.
    with closing(psycopg2.connect(pool._schema_connection_string)) as conn, conn, conn.cursor() as cur:
        cur.execute("SELECT current_schema()")
        schema, = cur.fetchone()
        cur.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM {}").format(
            sql.Identifier(schema, "outbox_events_seq_seq"), sql.Identifier(role),
        ))
        cur.execute("SELECT relkind FROM pg_class WHERE oid = 'outbox_events_seq_seq'::regclass")
        large_sequence = cur.fetchone() == ("z",)
        if large_sequence:
            cur.execute("CREATE TABLE unrelated_counter (id BIGSERIAL)")
            cur.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM {}").format(
                sql.Identifier(schema, "unrelated_counter_id_seq"), sql.Identifier(role),
            ))

    reopened = SQLOutboxStore(pool=pool)
    second = reopened.register_delete(uri + "-new", ctx)
    pending = reopened.list_pending(ctx.account_id)
    assert [event.event_id for _, event in pending] == [first.event_id, second.event_id]
    for path, event in pending:
        reopened.mark_done(event, path)
    assert reopened.list_pending(ctx.account_id) == []

    if large_sequence:
        with closing(psycopg2.connect(pool.connection_string)) as conn, conn, conn.cursor() as cur:
            cur.execute("""SELECT has_sequence_privilege('outbox_events_seq_seq', 'SELECT'),
                                  has_sequence_privilege('outbox_events_seq_seq', 'UPDATE'),
                                  has_sequence_privilege('unrelated_counter_id_seq', 'USAGE')""")
            assert cur.fetchone() == (False, False, False)


def test_schema_grants_follow_libpq_runtime_identity(tenant_database, monkeypatch):
    original_pool, _, ctx = tenant_database
    schema_name = "implicit_" + uuid4().hex[:10]
    owner = parse_dsn(original_pool._schema_connection_string)
    runtime = parse_dsn(original_pool.connection_string)
    with closing(psycopg2.connect(**owner)) as conn, conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name)))
    monkeypatch.setenv("PGUSER", runtime.pop("user"))
    monkeypatch.setenv("PGPASSWORD", runtime.pop("password"))
    runtime["options"] = owner["options"] = f"-c search_path={schema_name},public"
    cfg = OgMemConfig(
        storage_backend="sql", sql_dialect=original_pool.dialect,
        sql_connection_string=make_dsn(**runtime), sql_schema_connection_string=make_dsn(**owner),
    )
    service = MemoryService(config=cfg, defer_start=True)
    print({"request": "create graph input with libpq user supplied by PGUSER"}, flush=True)
    try:
        graph = GraphService(SQLGraphStore(pool=service._get_shared_sql_pool()))
        raw = graph.create_raw_node(RawDataType.IMAGE, "runtime sample", ctx)
        print({"result": raw.node_id, "content": raw.content}, flush=True)
        assert raw.content == "runtime sample"
    finally:
        if service._sql_pool is not None:
            service._sql_pool.close_all()
        with closing(psycopg2.connect(**owner)) as conn, conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema_name)))


def test_space_schema_reapplies_when_only_dialect_migration_changes(tenant_database, monkeypatch):
    from fs.sql_adapter import opengauss_dialect

    pool, _, _ = tenant_database
    if pool.dialect != "opengauss":
        pytest.skip("requires openGauss A-mode migrations")
    with pool.schema_connection() as conn, conn.cursor() as cur:
        cur.execute("SHOW sql_compatibility")
        if cur.fetchone()[0] != "A":
            pytest.skip("requires openGauss A-mode migrations")

    # Simulate an installation predating the nullable cursor upgrade.
    with monkeypatch.context() as old:
        old.setattr(opengauss_dialect, "_EMPTY_UPGRADE", "")
        SpaceRepository(pool)
        with pool.schema_connection() as conn, conn.cursor() as cur:
            cur.execute("ALTER TABLE space_rule_runtime ALTER COLUMN source_after SET NOT NULL")
            cur.execute("SELECT fingerprint FROM shared_space_schema_state WHERE id=1")
            previous = cur.fetchone()[0]

    SpaceRepository(pool)
    with pool.schema_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT fingerprint FROM shared_space_schema_state WHERE id=1")
        assert cur.fetchone()[0] != previous
        cur.execute("SELECT is_nullable FROM information_schema.columns WHERE table_schema=current_schema() "
                    "AND table_name='space_rule_runtime' AND column_name='source_after'")
        assert cur.fetchone() == ("YES",)


def test_empty_space_source(tenant_database):
    pool, fs, ctx = tenant_database
    alice = replace(ctx, agent_id="", visible_owner_spaces=("user:alice",))
    repo = SpaceRepository(pool)
    repo.create_space(alice, {"space_id": "ops", "name": "Operations"})
    repo.put_source(alice, "ops", "source", {"principal": "user:alice", "memory_types": ["event"]}, expected_rev=0)
    uri = f"ctx://{ctx.account_id}/users/alice/memories/event/empty"
    fs.write_node(ContextNode(uri, "MEMORY", "event", 0, "user:alice", "title", "", ""), alice)
    job = dict(account_id=ctx.account_id, space_id="ops", rule_id="rule", rule_rev=1,
               snapshot={"rule": {"spec": {"memory_types": ["event"]}}})
    with tenant_scope(DBTenantScope(ctx.account_id, "system_worker")), repo.transaction(ctx.account_id) as cur:
        [source] = repo._job_sources(cur, job)
        assert source["content"] == ""


def test_epoch_event_and_query_normalization(tenant_database):
    pool, fs, ctx = tenant_database
    uri = f"ctx://{ctx.account_id}/users/alice/memories/event/epoch"
    fs.write_node(ContextNode(uri, "MEMORY", "event", 0, "user:alice", "title", "", "body"), ctx)
    repo = SpaceRepository(pool)
    with pool.schema_connection() as conn, conn, conn.cursor() as cur:
        # Preserve legacy JSON representations while exercising the AFTER trigger.
        cur.execute("DROP TRIGGER ogmemory_space_source_revision ON context_nodes")
    with tenant_scope(DBTenantScope(ctx.account_id, "system_worker")), repo.transaction(ctx.account_id) as cur:
        for raw in ('{}', '{"shared_source_epoch":""}', '{"shared_source_epoch":"   "}'):
            cur.execute("UPDATE context_nodes SET metadata=%s::jsonb WHERE uri=%s", (raw, uri))
            cur.execute("SELECT ogmemory_source_epoch(metadata->>'shared_source_epoch') AS epoch "
                        "FROM context_nodes WHERE uri=%s", (uri,))
            assert cur.fetchone()["epoch"] == "legacy"
        cur.execute("SELECT event_id FROM outbox_events WHERE event_type='SOURCE_CHANGED' AND uri=%s", (uri,))
        assert not cur.fetchall()
        cur.execute("UPDATE context_nodes SET content='changed' WHERE uri=%s", (uri,))
        cur.execute("SELECT payload->>'source_epoch' AS epoch FROM outbox_events "
                    "WHERE event_type='SOURCE_CHANGED' AND uri=%s", (uri,))
        assert [row["epoch"] for row in cur.fetchall()] == ["legacy"]
