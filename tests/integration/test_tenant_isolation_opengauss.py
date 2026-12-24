"""Consolidated openGauss three-role isolation, upgrade, and search_path regressions."""

import json
import os
from contextlib import closing, contextmanager
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn, parse_dsn

from core.models import RequestContext
from core.tenant_scope import DBTenantScope, tenant_scope
from fs.sql_adapter.pool import PoolAdapterMixin, SharedConnectionPool

pytestmark = pytest.mark.integration

DSNS: dict[str, str] = {}
SCOPED: dict[str, str] = {}
ROLES: dict[str, str] = {}


def exec_sql(dsn: str, statement: str, args=()):
    with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
        cur.execute(statement, args)
        return cur.fetchall() if cur.description else []


@pytest.fixture(scope="module", autouse=True)
def isolated_database():
    global DSNS, SCOPED, ROLES
    env_map = {
        "pr494_admin": "MIGRATION_TEST_ADMIN_DSN",
        "ogmem_owner": "TEST_TENANT_OWNER_DSN",
        "ogmem_app": "TEST_TENANT_APP_DSN",
        "ogmem_worker": "TEST_TENANT_WORKER_DSN",
    }
    if not all(os.environ.get(v) for v in env_map.values()):
        pytest.skip("administrator, schema owner, application and worker DSNs select this scenario")
    DSNS = {k: os.environ[v] for k, v in env_map.items()}
    ROLES = {role: parse_dsn(dsn).get("user") for role, dsn in DSNS.items()}
    with isolated_schema(DSNS, ROLES) as scoped:
        SCOPED = scoped
        yield


@contextmanager
def isolated_schema(dsns, roles, *, include_public=False):
    namespace = "tenant_iso_" + uuid4().hex
    owner = dsns["ogmem_owner"]
    exec_sql(owner, sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(namespace)))
    try:
        exec_sql(owner, sql.SQL("GRANT USAGE ON SCHEMA {} TO {}, {}").format(
            sql.Identifier(namespace), sql.Identifier(roles["ogmem_app"]), sql.Identifier(roles["ogmem_worker"]),
        ))
        search_path = f"{namespace},public" if include_public else namespace
        yield {k: make_dsn(v, options=f"-c search_path={search_path}") for k, v in dsns.items()}
    finally:
        exec_sql(owner, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(namespace)))


@pytest.fixture
def purge_database():
    env = {role: f"TEST_TENANT_{role.upper()}_DSN" for role in ("app", "owner", "worker", "admin")}
    if not all(os.environ.get(name) for name in env.values()):
        pytest.skip("isolated openGauss role DSNs are required")
    dsns = {f"ogmem_{role}": os.environ[name] for role, name in env.items()}
    roles = {role: parse_dsn(dsn)["user"] for role, dsn in dsns.items()}
    with isolated_schema(dsns, roles, include_public=True) as scoped:
        yield {role: scoped[f"ogmem_{role}"] for role in env}


def grant_schema_usage(namespace: str):
    exec_sql(DSNS["ogmem_owner"], sql.SQL("GRANT USAGE ON SCHEMA {} TO {}, {}").format(
        sql.Identifier(namespace), sql.Identifier(ROLES["ogmem_app"]), sql.Identifier(ROLES["ogmem_worker"]),
    ))


def memory_config():
    from providers.unified_config import OgMemConfig

    return OgMemConfig(
        provider="mock", vector_db_type="opengauss", storage_backend="sql", sql_dialect="opengauss",
        opengauss_connection_string=SCOPED["ogmem_app"],
        sql_connection_string=SCOPED["ogmem_app"], sql_schema_connection_string=SCOPED["ogmem_owner"],
        sql_worker_connection_string=SCOPED["ogmem_worker"], deployment_mode="production",
        role_control_enabled=True, root_api_key="test-root",
    )


def report(case, request, **result):
    print(json.dumps({"case": case, "request": request, "result": result}, default=str, ensure_ascii=False))


def make_pool(role: str = "ogmem_app", size: int = 4) -> SharedConnectionPool:
    return SharedConnectionPool(
        SCOPED[role],
        pool_size=size,
        dialect="opengauss",
        schema_connection_string=SCOPED["ogmem_owner"],
        enforce_db_isolation=True,
        schema_grant_roles=(ROLES["ogmem_app"], ROLES["ogmem_worker"]),
    )


def make_control(pool: SharedConnectionPool):
    from server.auth import APIKeyManager
    from server.sql_control_plane_store import SQLControlPlaneStore

    store = SQLControlPlaneStore(pool=pool)
    return store, APIKeyManager(store=store)


def test_ordinary_owner_bootstraps_resources_and_workspace_binding():
    from core.resource_identity import compute_workspace_root_id
    from fs.sql_adapter.sql_context_fs import SQLContextFS
    from server.document_resource_store import SQLDocumentResourceStore

    p = make_pool()
    try:
        store = SQLDocumentResourceStore(p)
        with tenant_scope(DBTenantScope("schema-smoke", scope_mode="system_worker")):
            assert store.catalog.list("schema-smoke") == []
        _, keys = make_control(p)
        account = "workspace-" + uuid4().hex
        keys.create_account(account, "alice")
        ctx = RequestContext(account, "alice", "", "session", "trace")
        fs = SQLContextFS(pool=p)
        expected = (compute_workspace_root_id(account, "f" * 64), "project", "f" * 64)
        assert fs.reserve_code_workspace_root_binding(
            ctx=ctx, root_slug="project", root_fingerprint="f" * 64,
        ) == expected
        assert fs.read_code_workspace_root_binding(ctx=ctx, root_slug="project") == expected
    finally:
        p.close_all()


@pytest.mark.parametrize("table", ["tool_result_artifacts", "dream_recalls", "trace_events", "trace_sessions"])
def test_schema_reinit_enforces_owner_rls_on_existing_rows(table, monkeypatch):
    from fs.sql_adapter import schema

    p = make_pool()
    _, keys = make_control(p)
    account = "upgrade-" + uuid4().hex
    keys.create_account(account, "alice")
    statements = {
        "tool_result_artifacts": (
            "INSERT INTO tool_result_artifacts(account_id,session_id,owner_user_id,owner_agent_id,"
            "artifact_id,output_text,metadata,content_sha256) VALUES (%s,'s',%s,'ag',%s,%s,'{}','d')"
        ),
        "dream_recalls": "INSERT INTO dream_recalls(account_id,owner_space,uri) VALUES (%s,%s,%s)",
        "trace_events": (
            "INSERT INTO trace_events(account_id,owner_space,uri,event_id,agent_id,session_id,"
            "hook_type,event_time) VALUES (%s,%s,%s,%s,'ag','s','after_turn',NOW())"
        ),
        "trace_sessions": (
            "INSERT INTO trace_sessions(account_id,owner_space,uri,turn_id,agent_id,session_id,"
            "started_at,ended_at,stop_event_index) VALUES (%s,%s,%s,%s,'ag','s',NOW(),NOW(),1)"
        ),
    }
    try:
        with p.schema_connection() as conn, conn.cursor() as cur:
            policy = sql.Identifier("dream_recalls_tenant" if table == "dream_recalls" else "tenant_isolation")
            relation = sql.Identifier(table)
            cur.execute(sql.SQL(
                "DROP POLICY {} ON {}; CREATE POLICY {} ON {} "
                "USING (account_id = current_setting('app.account_id'))"
            ).format(policy, relation, policy, relation))
            for user in ("alice", "bob"):
                PoolAdapterMixin.bind_tenant(conn, account)
                uri = f"ctx://{account}/users/{user}/traces/legacy"
                args = (
                    (account, user, user, user)
                    if table == "tool_result_artifacts"
                    else (
                        (account, f"user:{user}", uri)
                        if table == "dream_recalls"
                        else (account, f"user:{user}", uri, user)
                    )
                )
                cur.execute(statements[table], args)
            conn.commit()
            with monkeypatch.context() as patch:
                patch.setattr(schema, "_schema_ensured", set())
                schema.ensure_schema(conn, p.sql_dialect)
        with tenant_scope(DBTenantScope(account, owner_spaces=("user:alice",), user_id="alice", agent_id="ag")):
            conn = p.get_connection()
            try:
                PoolAdapterMixin.bind_scope(conn, DBTenantScope(account))
                with conn.cursor() as cur:
                    owner_col = "owner_user_id" if table == "tool_result_artifacts" else "owner_space"
                    cur.execute(
                        sql.SQL("SELECT {} FROM {} WHERE account_id=%s ORDER BY 1").format(
                            sql.Identifier(owner_col), sql.Identifier(table),
                        ),
                        (account,),
                    )
                    rows = cur.fetchall()
            finally:
                conn.rollback()
                p.return_connection(conn)
        assert rows == [("alice" if table == "tool_result_artifacts" else "user:alice",)]
    finally:
        p.close_all()


@pytest.mark.parametrize("grant_before", [True, False])
def test_lexical_schema_validation_accepts_inaccessible_leading_search_path(grant_before):
    """Resolve the shared lexical schema through the configured search path."""
    from providers.lexical_index.factory import create_lexical_index
    from providers.unified_config import OgMemConfig

    suffix = uuid4().hex[:12]
    hidden = f"hidden_ns_{suffix}"
    shared = f"shared_lex_{suffix}"
    exec_sql(
        DSNS["pr494_admin"],
        f"CREATE SCHEMA {hidden}; REVOKE ALL ON SCHEMA {hidden} FROM PUBLIC;",
    )
    exec_sql(DSNS["ogmem_owner"], sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(shared)))
    if grant_before:
        grant_schema_usage(shared)
    try:
        sp = f"{hidden},{shared}" if grant_before else f"{hidden},{shared},public"
        lex_app = make_dsn(DSNS["ogmem_app"], options=f"-c search_path={sp}")
        lex_owner = make_dsn(DSNS["ogmem_owner"], options=f"-c search_path={sp}")
        cfg = OgMemConfig(
            storage_backend="sql",
            sql_dialect="opengauss",
            sql_connection_string=SCOPED["ogmem_app"],
            sql_schema_connection_string=SCOPED["ogmem_owner"],
            sql_worker_connection_string=SCOPED["ogmem_worker"],
            deployment_mode="production",
            tenancy_enforce_db_isolation=True,
            role_control_enabled=True,
            root_api_key="test-root",
            retrieval_lexical_provider="opengauss_native",
            retrieval_lexical_options={
                "connection_string": lex_app,
                "schema_connection_string": lex_owner,
                "table_name": f"lex_{suffix}",
            },
        )
        index = create_lexical_index(cfg)
        index.close()
    finally:
        exec_sql(DSNS["ogmem_owner"], f"DROP SCHEMA IF EXISTS {shared} CASCADE")
        exec_sql(DSNS["pr494_admin"], f"DROP SCHEMA IF EXISTS {hidden} CASCADE")


@pytest.mark.parametrize("path_order", ["planned", "shadowed", "implicit"])
def test_runtime_plan_matches_preflight_pool_and_lexical(path_order):
    from types import SimpleNamespace
    from fs.sql_adapter.resource_identity import validate_sql_role_targets
    from providers.lexical_index.native_sql_index import OpenGaussLexicalIndex

    name = "planned_" + uuid4().hex[:10]
    owner = make_dsn(DSNS["ogmem_owner"], options=f"-c search_path={name},public")
    path = f"public,{name}" if path_order == "shadowed" else f"{name},public"
    def runtime(role):
        dsn = DSNS[role]
        return dsn if path_order == "implicit" else make_dsn(dsn, options=f"-c search_path={path}")

    app, worker = runtime("ogmem_app"), runtime("ogmem_worker")
    config = SimpleNamespace(sql_dialect="opengauss", sql_schema_connection_string=owner,
                             sql_connection_string=app, sql_worker_connection_string=worker)
    options = dict(connection_string=app, schema_connection_string=owner)
    exec_sql(owner, sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
    try:
        if path_order == "shadowed":
            with pytest.raises(ValueError, match="same database and schema"):
                validate_sql_role_targets(config)
            with pytest.raises(ValueError, match="search_path"):
                SharedConnectionPool(**options, dialect="opengauss")
            with pytest.raises(ValueError, match="same database and schema"):
                OpenGaussLexicalIndex(**options)
            return
        validate_sql_role_targets(config)
        # Unlisted roles cannot rely on an upcoming USAGE grant.
        excluded = (ROLES["ogmem_worker"],)
        with pytest.raises(ValueError, match="search_path"):
            SharedConnectionPool(**options, dialect="opengauss", schema_grant_roles=excluded)
        with pytest.raises(ValueError, match="same database and schema"):
            OpenGaussLexicalIndex(**options, schema_grant_roles=excluded)
        pool = SharedConnectionPool(**options, dialect="opengauss")
        try:
            with closing(OpenGaussLexicalIndex(**options, table_name="runtime_plan")) as index:
                assert index.health()["available"]
            assert exec_sql(pool.connection_string, "SELECT current_schema()") == [(name,)]
        finally:
            pool.close_all()
    finally:
        exec_sql(owner, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))
