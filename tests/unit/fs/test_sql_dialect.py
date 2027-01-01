import pytest

from fs.sql_adapter import pool as pool_module
from fs.sql_adapter import schema as schema_module
from fs.sql_adapter.dialect import resolve_sql_dialect
from fs.sql_adapter.opengauss_dialect import OpenGaussDialect
from fs.sql_adapter.pool import SharedConnectionPool
from fs.sql_adapter.postgresql_dialect import PostgreSQLDialect


class _Cursor:
    def __init__(self):
        self.statements = []
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params=None):
        self.statements.append((sql, params))

    def fetchone(self):
        if self.statements[-1][0].startswith("SELECT pg_catalog.inet_server_addr"):
            return ("127.0.0.1", 5432, "test", 1, "tester", "public", ["pg_catalog", "public"])
        return ("PG",)

    def fetchall(self):
        return [("pg_catalog", 11), ("public", 2200)]


class _Connection:
    def __init__(self):
        self.autocommit = False
        self.cursor_instance = _Cursor()

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        self.committed = True

    def get_transaction_status(self):
        return 0


def test_postgresql_schema_is_applied_through_dialect():
    conn = _Connection()
    schema_module._schema_ensured.clear()
    schema_module.ensure_schema(conn, "postgresql")

    assert conn.committed
    schema_sql = "\n".join(sql for sql, _ in conn.cursor_instance.statements)
    assert "current_setting('app.account_id', true)" in schema_sql
    assert conn.autocommit is False
    schema_module._schema_ensured.clear()


def test_graph_trigger_uses_portable_procedure_invocation_for_both_dialects():
    from fs.sql_adapter.dialect import resolve_sql_dialect
    for name in ('postgresql','opengauss'):
        text=resolve_sql_dialect(name).prepare_schema(schema_module._SCHEMA_SQL)
        assert 'EXECUTE PROCEDURE invalidate_edge_projections_for_node_update()' in text
        assert 'EXECUTE FUNCTION invalidate_edge_projections_for_node_update()' not in text


def test_opengauss_schema_prepares_idempotent_column_add():
    schema = OpenGaussDialect().prepare_schema(
        "ALTER TABLE cp_accounts ADD COLUMN IF NOT EXISTS authz_rev BIGINT NOT NULL DEFAULT 1;"
    )

    assert "LOCK TABLE cp_accounts IN ACCESS EXCLUSIVE MODE" in schema
    assert "attrelid = 'cp_accounts'::regclass AND attname = 'authz_rev'" in schema
    assert "ALTER TABLE cp_accounts ADD COLUMN authz_rev BIGINT NOT NULL DEFAULT 1;" in schema


def test_opengauss_schema_preserves_tenant_write_isolation():
    conn = _Connection()
    schema_module._schema_ensured.clear()

    schema_module.ensure_schema(conn, "opengauss")

    assert any(statement[0] == "SHOW sql_compatibility" for statement in conn.cursor_instance.statements)
    assert conn.committed
    schema_sql = "\n".join(sql for sql, _ in conn.cursor_instance.statements)
    assert "current_setting('app.account_id')" in schema_sql
    assert "current_setting('app.account_id', true)" not in schema_sql
    assert "WITH CHECK (account_id" not in schema_sql
    assert "CHECK (account_id = current_setting('app.account_id')) NOT VALID" in schema_sql
    assert "edge_projection_jobs_tenant_write_guard" in schema_sql
    assert "ADD CONSTRAINT context_nodes_tenant_write_guard" in schema_sql
    assert "ADD CONSTRAINT code_workspace_sync_roots_tenant_write_guard" in schema_sql
    assert "ADD CONSTRAINT billing_trace_ids_tenant_write_guard" in schema_sql
    assert "ADD CONSTRAINT billing_trace_totals_tenant_write_guard" in schema_sql
    assert "billing_credit_events_tenant_write_guard" in schema_sql
    assert "billing_usage_rollups_tenant_write_guard" in schema_sql
    assert "billing_storage_snapshots_tenant_write_guard" in schema_sql
    assert "billing_credit_ledger_tenant_write_guard" in schema_sql
    assert conn.autocommit is False
    schema_module._schema_ensured.clear()


def test_shared_pool_exposes_postgresql_dialect(monkeypatch):
    monkeypatch.setattr(pool_module, "_HAS_PSYCOPG2", True)

    pool = SharedConnectionPool("dbname=test")

    assert pool.dialect == "postgresql"
    assert isinstance(pool.sql_dialect, PostgreSQLDialect)


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "mysql", "mysql+pymysql", "mysql+mysqldb", "mariadb"])
def test_builtin_dsn_dialect_matches_driver(scheme):
    from fs.sql_adapter.dialect import infer_sql_dialect_from_dsn, infer_sql_driver_for_dialect_or_dsn
    from fs.sql_adapter.driver import infer_driver_name_from_dsn

    dsn = f"{scheme}://storage/test"
    dialect = infer_sql_dialect_from_dsn(dsn)
    assert dialect is not None
    assert resolve_sql_dialect(dialect).driver.name == infer_driver_name_from_dsn(dsn)
    assert infer_sql_driver_for_dialect_or_dsn("auto", dsn).name == infer_driver_name_from_dsn(dsn)


def test_dialect_factory_returns_postgresql_implementation():
    dialect = resolve_sql_dialect("postgres")

    assert isinstance(dialect, PostgreSQLDialect)


def test_dialect_factory_returns_opengauss_implementation():
    assert isinstance(resolve_sql_dialect("opengauss"), OpenGaussDialect)


def test_dialect_factory_returns_mysql_implementation():
    from fs.sql_adapter.mysql_dialect import MySQLDialect

    assert isinstance(resolve_sql_dialect("mysql"), MySQLDialect)


def test_dialect_factory_rejects_unknown_implementation():
    with pytest.raises(ValueError, match="sql dialect must be"):
        resolve_sql_dialect("oracle")


def test_workspace_root_sql_is_owned_by_postgresql_dialect():
    cursor = _Cursor()

    PostgreSQLDialect().ensure_workspace_root(cursor, "acct", "root")

    assert "ON CONFLICT" in cursor.statements[0][0]


def test_opengauss_uses_merge_and_polling():
    cursor = _Cursor()
    dialect = OpenGaussDialect()

    dialect.ensure_workspace_root(cursor, "acct", "root")
    dialect.notify_outbox(cursor, "ogmem_outbox", "{}")

    assert "MERGE INTO" in cursor.statements[0][0]
    assert dialect.supports_batch_claim is False
    assert len(cursor.statements) == 1


@pytest.mark.parametrize("mode", ["A", "PG"])
def test_opengauss_accepts_supported_mode(mode):
    cursor = _Cursor()
    cursor.fetchone = lambda: (mode,)
    OpenGaussDialect().validate_connection(cursor)


def test_opengauss_rejects_unvalidated_mode():
    cursor = _Cursor()
    cursor.fetchone = lambda: ("B",)

    with pytest.raises(RuntimeError, match="Unsupported openGauss mode"):
        OpenGaussDialect().validate_connection(cursor)


def test_postgresql_declares_notify_capability():
    cursor = _Cursor()
    dialect = PostgreSQLDialect()

    dialect.notify_outbox(cursor, "ogmem_outbox", "{}")

    assert dialect.supports_batch_claim is True
    assert dialect.capabilities.supports_notify is True
    assert dialect.capabilities.supports_rls is True
    assert "pg_notify" in cursor.statements[0][0]


def test_dialect_capabilities_and_expression_builders():
    from fs.sql_adapter.dialect import (
        dialect_from_server_version,
        infer_sql_dialect_from_dsn,
        supported_sql_dialects,
    )

    pg = PostgreSQLDialect()
    og = OpenGaussDialect()
    assert "postgresql" in supported_sql_dialects()
    assert "opengauss" in supported_sql_dialects()
    assert og.capabilities.supports_notify is False
    assert og.capabilities.supports_batch_claim is False
    assert og.capabilities.lock_timeout_parameter is None
    assert infer_sql_dialect_from_dsn("postgresql://u:p@localhost/db") == "postgresql"
    assert dialect_from_server_version("PostgreSQL 16.2").name == "postgresql"
    assert dialect_from_server_version("openGauss 7.0.0-RC3").name == "opengauss"

    assert pg.quote_ident("key") == '"key"'
    assert pg.in_clause("uri", ["a", "b"]) == ("uri = ANY(%s)", (["a", "b"],))
    assert pg.in_clause("uri", []) == ("1 = 0", ())
    assert pg.not_in_clause("event_type", ["X"]) == ("event_type <> ALL(%s)", (["X"],))
    assert pg.not_in_clause("event_type", []) == ("1 = 1", ())
    assert pg.tuple_in_clause(["a", "b"], []) == ("1 = 0", ())
    assert pg.tuple_in_clause(["a", "b"], [(1, 2)]) == ("(a, b) IN %s", (((1, 2),),))
    with pytest.raises(ValueError):
        pg.tuple_in_clause(["a", "b"], [(1,)])
    assert pg.json_extract_text("metadata", "archive_id") == "metadata->>'archive_id'"
    assert pg.json_extract_text("payload", "rev", "version") == "payload->'rev'->>'version'"
    # Keys with %, \, or ' use hex UTF-8 decoding (immune to psycopg2 % parsing and standard_conforming_strings).
    for special_key in ("progress%", "a%s", r"a\b", "o'b"):
        expr = pg.json_extract_text("metadata", special_key)
        assert "%" not in expr and "\\" not in expr
        assert special_key.encode("utf-8").hex() in expr
    set_expr = pg.json_set_path("metadata", "progress%s\\a'b")
    assert set_expr.count("%s") == 1 and "\\" not in set_expr
    assert b"progress%s\\a'b".hex() in set_expr
    assert pg.json_merge_top_level("assessment") == "COALESCE(assessment, '{}'::jsonb) || %s::jsonb"
    assert pg.fixed_interval_ago(5, "minutes") == "NOW() - INTERVAL '5 minutes'"
    with pytest.raises(ValueError, match="Unsupported SQL interval unit"):
        pg.fixed_interval_ago(5, "minutes'; DROP TABLE x; --")
    assert pg.format_limit_lock("%s", lock_clause="FOR UPDATE SKIP LOCKED") == "LIMIT %s FOR UPDATE SKIP LOCKED"
    assert pg.order_nulls_last("seq") == "seq ASC NULLS LAST"
    assert pg.count_where("status = 'PENDING'") == "COUNT(*) FILTER (WHERE status = 'PENDING')"
    finite_sql = pg.finite_weight_condition("w")
    assert "'-Infinity'::double precision" in finite_sql and "'Infinity'::double precision" in finite_sql
    assert "'NaN'::double precision" in finite_sql

    cur = _Cursor()
    pg.replace_trace_session_events(cur, "acct", "viking://trace/1", [{"type": "msg"}])
    assert "item.ordinality, item.event" in cur.statements[-1][0]
    assert "item.ordinality - 1" not in cur.statements[-1][0]

    from fs.sql_adapter import dialect as dialect_mod
    from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn, register_sql_dialect

    assert infer_sql_driver_for_dialect_or_dsn(None, "mysql://u:p@127.0.0.1/db").name == "pymysql"
    assert infer_sql_driver_for_dialect_or_dsn("postgresql", "mysql://u:p@127.0.0.1/db").name == "psycopg2"
    with pytest.raises(ValueError, match="invalid dialect DSN scheme"):
        register_sql_dialect("custom", PostgreSQLDialect, dsn_schemes=("",))

    # Registered custom dialect DSN scheme drives driver resolution when dialect is None or "auto".
    class _CustomMySQLDialect(PostgreSQLDialect):
        name = "custom_tidb"
        driver_name = "pymysql"

    register_sql_dialect("custom_tidb", _CustomMySQLDialect, dsn_schemes=("tidb://",))
    try:
        assert infer_sql_driver_for_dialect_or_dsn(None, "tidb://u:p@db/app").name == "pymysql"
        assert infer_sql_driver_for_dialect_or_dsn("auto", "tidb://u:p@db/app").name == "pymysql"
    finally:
        dialect_mod._DIALECT_FACTORIES.pop("custom_tidb", None)
        dialect_mod._DSN_SCHEME_DIALECTS.pop("tidb://", None)


def test_slice3_pool_schema_and_session_guard_compat(monkeypatch):
    import socket
    import threading
    import time
    from types import SimpleNamespace

    from psycopg2.errors import DuplicateObject

    from fs.sql_adapter import session_mutation as sm
    from fs.sql_adapter.driver import Psycopg2Driver
    from fs.sql_adapter.session_mutation import (
        SessionMutationBusyError,
        SQLSessionGuard,
        session_mutation_scope,
    )

    assert Psycopg2Driver().is_duplicate_ddl_error(DuplicateObject("already exists")) is True

    # SQLSessionGuard.check_database accepts aliases & SQLDialect objects without poisoning.
    guard = SQLSessionGuard(SimpleNamespace(closed=0), "dbname=test", SimpleNamespace(account_id="a"), 1, "postgresql")
    guard.check_database("dbname=test", "postgres")
    guard.check_database("dbname=test", PostgreSQLDialect())

    # is_connection_alive bounds PyMySQL _read_timeout/_write_timeout and socket timeout, then restores them.
    seen_probe_timeouts = []
    class _FakeMySQLConn:
        def __init__(self):
            self.open = True
            self._read_timeout = None
            self._write_timeout = None
            self.stmts = []
            self._sock = SimpleNamespace(gettimeout=lambda: 15.0, settimeout=lambda v: None)
        def cursor(self):
            conn = self
            class _C(_Cursor):
                def execute(self, sql, params=None):
                    seen_probe_timeouts.append((conn._read_timeout, conn._write_timeout))
                    super().execute(sql, params)
            cur = _C()
            self.stmts = cur.statements
            return cur
        def rollback(self):
            pass
    my_conn = _FakeMySQLConn()
    assert pool_module.is_connection_alive(my_conn) is True
    assert "MAX_EXECUTION_TIME(3000)" in my_conn.stmts[0][0]
    assert seen_probe_timeouts == [(3.0, 3.0)]
    assert my_conn._read_timeout is None and my_conn._write_timeout is None

    # Unresponsive peer times out through PyMySQL's _read_timeout instead of hanging forever.
    s_client, s_server = socket.socketpair()
    try:
        class _HungPyMySQLConn:
            def __init__(self):
                self.open = True
                self._read_timeout = None
                self._write_timeout = None
                self._sock = s_client
            def cursor(self):
                conn = self
                class _C:
                    def __enter__(self): return self
                    def __exit__(self, *_a): return False
                    def execute(self, _sql):
                        # Mirrors PyMySQL _read_bytes applying self._read_timeout before socket recv.
                        conn._sock.settimeout(conn._read_timeout)
                        conn._sock.recv(1)
                    def fetchone(self): return (1,)
                return _C()
            def rollback(self): pass
            def close(self):
                self.open = False
                self._sock.close()
        monkeypatch.setattr(pool_module, "_MYSQL_PROBE_TIMEOUT_SECONDS", 0.05)
        hung = _HungPyMySQLConn()
        t0 = time.monotonic()
        assert pool_module.is_connection_alive(hung) is False
        assert time.monotonic() - t0 < 1.0 and hung.open is False
    finally:
        s_client.close()
        s_server.close()

    # session_mutation_scope recomputes remaining budget after DNS and skips connect if exhausted.
    clock, connect_calls = [100.0], []
    def _slow_dns(dsn, dl):
        clock[0] += 1.2
        return {"host": "127.0.0.1", "hostaddr": "127.0.0.1", "port": "5432"}
    monkeypatch.setattr(pool_module, "_resolved_hosts", _slow_dns)
    monkeypatch.setattr(sm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(sm, "psycopg2", SimpleNamespace(
        connect=lambda dsn, **kw: (connect_calls.append(kw["connect_timeout"]), (_ for _ in ()).throw(RuntimeError("stop")))[1],
        Error=RuntimeError, InterfaceError=RuntimeError, OperationalError=RuntimeError,
    ))
    with pytest.raises(RuntimeError, match="stop"):
        with session_mutation_scope("dbname=test", SimpleNamespace(account_id="a"), 1, threading.Semaphore(1), timeout_seconds=2.05):
            pass
    assert connect_calls == [1]  # 2.05 - 1.2 = 0.85s -> ceil(0.85) = 1s (NOT 3s!)

    connect_calls.clear()
    with pytest.raises(SessionMutationBusyError, match="deadline elapsed"):
        with session_mutation_scope("dbname=test", SimpleNamespace(account_id="a"), 1, threading.Semaphore(1), timeout_seconds=1.0):
            pass
    assert connect_calls == []  # budget exhausted during DNS -> skipped psycopg2.connect entirely


def test_session_mutation_preserves_custom_unregistered_dialect_instance(monkeypatch):
    from types import SimpleNamespace

    from core.models import RequestContext
    from fs.sql_adapter import session_mutation as sm
    from fs.sql_adapter.pool import PoolAdapterMixin
    from fs.sql_adapter.sql_context_fs import SQLContextFS
    from session.session_state import SessionState

    calls = []

    class _CustomLockDialect(PostgreSQLDialect):
        name = "unregistered_custom_pg"

        def try_session_lock(self, cursor, lock_key):
            calls.append(("try_lock", lock_key))
            return True

        def verify_session_lock(self, cursor, lock_key):
            calls.append(("verify_lock", lock_key))
            return True

        def release_session_lock(self, cursor, lock_key):
            calls.append(("release_lock", lock_key))

        def bind_tenant(self, conn, account_id):
            calls.append(("bind_tenant", account_id))

    class _FakeConn:
        closed = 0
        autocommit = False
        def get_transaction_status(self): return 0
        def commit(self): pass
        def cursor(self): return _Cursor()
        def rollback(self): pass
        def close(self): self.closed = 1

    monkeypatch.setattr(pool_module, "_HAS_PSYCOPG2", True)
    monkeypatch.setattr(pool_module, "_resolved_hosts", lambda dsn, dl: {})
    monkeypatch.setattr(pool_module.psycopg2, "connect", lambda dsn, **kw: _FakeConn())
    monkeypatch.setattr(sm, "psycopg2", SimpleNamespace(connect=lambda dsn, **kw: _FakeConn()))

    custom = _CustomLockDialect()
    pool = SharedConnectionPool("dbname=test", dialect=custom)
    fs = SQLContextFS(connection_string="dbname=test", pool=pool)
    ctx = RequestContext(account_id="acct-1", user_id="u1", agent_id="a1", session_id="s1", trace_id="t1")
    state_uri = SessionState.state_uri(ctx.account_id, ctx.session_id)
    with fs.session_mutation_lock(state_uri, ctx, timeout_seconds=2.0) as guard:
        assert guard.sql_dialect is custom
        borrowed = fs._get_connection()
        try:
            PoolAdapterMixin.bind_tenant(borrowed, "acct-1")
        finally:
            fs._return_connection(borrowed)
        with guard.identity_lock(99, ctx, 1.0):
            pass
    assert [c[0] for c in calls] == ["try_lock", "bind_tenant", "try_lock", "release_lock", "verify_lock"]

    # MagicMock store double with only _sql_dialect="postgresql" must fall back instead of passing a Mock sql_dialect.
    from unittest.mock import MagicMock

    from fs.sql_adapter.session_mutation import guard_pool_methods, session_mutation_scope

    mock_store = MagicMock()
    mock_store._sql_dialect = "postgresql"
    guard_pool_methods(mock_store, "dbname=test")
    with session_mutation_scope("dbname=test", ctx, 7, __import__("threading").Semaphore(1), timeout_seconds=2.0, dialect="postgresql"):
        conn = mock_store._get_connection()
        mock_store._return_connection(conn)


def test_vector_upgrade_is_dialect_owned_and_validates_before_ddl():
    cursor = _Cursor()
    columns = ("uri", "node_uri")
    PostgreSQLDialect().upgrade_vector_table(cursor, "vectors", columns)
    [(upgrade, _)] = cursor.statements
    assert all(f"('vectors','{col}',0)" in upgrade for col in columns)
    assert "WHEN t.width=0 THEN 'TEXT'" in upgrade
    cursor.statements.clear()
    with pytest.raises(ValueError):
        OpenGaussDialect().upgrade_vector_table(cursor, "bad;name", columns)
    assert not cursor.statements
    OpenGaussDialect().upgrade_vector_table(cursor, "vectors", columns)
    *widths, nullable = [sql for sql, _ in cursor.statements]
    upgrade = "".join(widths)
    assert "current_setting('sql_compatibility') = 'A'" in nullable
    assert "ALTER TABLE vectors ALTER COLUMN text DROP NOT NULL" in nullable
    assert all(column in upgrade for column in columns)


def test_outbox_grants_follow_exact_dialect_name(monkeypatch):
    from unittest.mock import Mock

    from fs.sql_adapter import opengauss_dialect

    class NoProbe(PostgreSQLDialect):
        name = "opengauss"

    class Compatible(OpenGaussDialect):
        name = "custom_gauss"

    grant = Mock()
    monkeypatch.setattr(opengauss_dialect, "grant_outbox_sequence_usage", grant)
    for dialect, expected in (
        (NoProbe(), 1), (OpenGaussDialect(), 1), ("opengauss", 1),
        (Compatible(), 0), (PostgreSQLDialect(), 0), ("auto", 0), (None, 0),
    ):
        conn = _Connection()
        monkeypatch.setattr(conn.cursor_instance, "fetchall", lambda: [])
        pool_module.grant_schema_access(conn, ("app",), dialect=dialect)
        assert conn.committed
        assert grant.call_count == expected
        grant.reset_mock()


def test_explicit_schema_grant_policy_takes_precedence_over_legacy_name(monkeypatch):
    from unittest.mock import Mock

    from fs.sql_adapter import opengauss_dialect

    class NoExtras(PostgreSQLDialect):
        name = "opengauss"

        def grant_schema_extras(self, cursor, schema, identities):
            assert cursor is conn.cursor_instance
            assert schema == "PG"
            assert not hasattr(conn, "committed")
            calls.append(schema)

    calls = []
    conn = _Connection()
    grant = Mock()
    monkeypatch.setattr(conn.cursor_instance, "fetchall", lambda: [])
    monkeypatch.setattr(opengauss_dialect, "grant_outbox_sequence_usage", grant)
    pool_module.grant_schema_access(conn, ("app",), dialect=NoExtras())
    assert calls == ["PG"]
    assert conn.committed
    grant.assert_not_called()


def test_pool_uses_namespace_probe_capability_instead_of_dialect_name(monkeypatch):
    from unittest.mock import MagicMock
    from psycopg2.extensions import parse_dsn

    class NoProbe(PostgreSQLDialect):
        name = "opengauss"

    class Compatible(OpenGaussDialect):
        name = "custom_gauss"

    connect = MagicMock()
    monkeypatch.setattr(pool_module, "_deadline_connection", connect)
    monkeypatch.setattr(pool_module, "wait_for_postgres", lambda *_: None)
    cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ("planned",)
    runtime = "dbname=test user=app"
    owner = "dbname=test user=owner"
    plain = SharedConnectionPool(runtime, dialect=NoProbe(), schema_connection_string=owner)
    assert plain.connection_string == runtime
    connect.assert_not_called()
    pool = SharedConnectionPool(runtime, dialect=Compatible(), schema_connection_string=owner)
    cursor.execute.assert_called_once_with(Compatible().namespace_query())
    assert parse_dsn(pool.connection_string)["options"] == '-c search_path="planned",public'


@pytest.mark.parametrize("inherited", [False, True], ids=["owner-dsn", "worker-pool"])
def test_non_psycopg2_dialect_skips_namespace_probe(monkeypatch, inherited):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from fs.sql_adapter.mysql_dialect import MySQLDialect
    from fs.sql_adapter.resource_identity import validate_sql_role_targets

    class CustomMySQL(MySQLDialect):
        name = "custom_mysql"

        namespace_query = MagicMock(return_value="SELECT DATABASE()")

    dialect = CustomMySQL()
    owner, app, worker = [f"mysql://{role}@db/main" for role in ("owner", "app", "worker")]
    connect = MagicMock()
    cursor = connect.return_value.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ("main", "main", "server", 3306)
    monkeypatch.setattr(dialect.driver, "connect", connect)
    monkeypatch.setattr(dialect.driver, "require_available", lambda *_: None)
    pg_connect = MagicMock(side_effect=AssertionError("unexpected psycopg2 connection"))
    monkeypatch.setattr(pool_module, "_deadline_connection", pg_connect)

    validate_sql_role_targets(SimpleNamespace(
        sql_dialect=dialect, sql_schema_connection_string=owner,
        sql_connection_string=app, sql_worker_connection_string=worker,
    ))
    assert [call.args[0] for call in connect.call_args_list] == [owner, app, worker]
    if inherited:
        parent = SimpleNamespace(_owner_namespace="planned")
        pool = SharedConnectionPool(worker, dialect=dialect, schema_pool=parent)
        assert pool.connection_string == worker
    else:
        pool = SharedConnectionPool(app, dialect=dialect, schema_connection_string=owner)
        assert pool.connection_string == app
    dialect.namespace_query.assert_not_called()
    pg_connect.assert_not_called()


def test_default_a_uri_upgrades_survive_ddl_reformatting():
    import re

    cursor = _Cursor()
    cursor.fetchone = lambda: ("A",)
    dialect = OpenGaussDialect()
    schema, count = re.subn(
        r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+context_nodes\s*\(",
        "create\n TABLE  if not\nexists CONTEXT_NODES\n(",
        schema_module._SCHEMA_SQL, flags=re.IGNORECASE,
    )
    assert count == 1
    dialect.apply_schema(cursor, schema)
    ddl = "\n".join(sql for sql, _ in cursor.statements)
    for table, columns in (
        ("context_nodes", ("uri",)),
        ("outbox_events", ("uri",)),
        ("relation_edges", ("from_uri", "to_uri")),
        ("edge_projection_jobs", ("source_uri", "target_uri")),
    ):
        policy = ddl.index(f"CREATE POLICY tenant_isolation ON {table}")
        for column in columns:
            upgrade = f"('{table}','{column}',512)"
            assert ddl.count(upgrade) == 1
            assert ddl.index(upgrade) < policy

    assert "$width$" not in dialect.schema_ddl(cursor, "ALTER TABLE context_nodes ENABLE ROW LEVEL SECURITY;")
    cursor.fetchone = lambda: ("PG",)
    assert "$width$" not in dialect.schema_ddl(cursor, schema)


@pytest.mark.parametrize("spacing", [" ", "\n  ", "\t", "   "])
def test_empty_field_upgrade_and_column_add_ignore_sql_whitespace(spacing):
    cursor = _Cursor()
    cursor.fetchone = lambda: ("A",)
    ddl = "ALTER TABLE space_rule_runtime ADD COLUMN IF NOT EXISTS source_after TEXT NOT NULL DEFAULT '';"
    dialect = OpenGaussDialect()
    expected = dialect.schema_ddl(cursor, ddl)
    assert "ADD COLUMN source_after TEXT DEFAULT NULL" in expected
    assert "('space_rule_runtime', 'source_after')" in expected
    assert dialect.schema_ddl(cursor, ddl.replace(" ", spacing)) == expected


def test_empty_field_conversion_respects_allowlist_and_pg_constraints():
    cursor = _Cursor()
    ddl = """CREATE TABLE context_nodes (
        content VARCHAR ( 512 ) not\nnull\tdefault '',
        owner_space TEXT NOT NULL DEFAULT ''
    );"""
    dialect = OpenGaussDialect()
    assert dialect.schema_ddl(cursor, ddl).strip() == ddl
    cursor.fetchone = lambda: ("A",)
    rendered = dialect.schema_ddl(cursor, ddl)
    assert "content NVARCHAR2(512) DEFAULT NULL" in rendered
    assert "owner_space TEXT NOT NULL DEFAULT ''" in rendered
    assert "('context_nodes', 'owner_space')" not in rendered


def test_default_a_relaxes_only_optional_agent_columns():
    dialect = OpenGaussDialect()
    cursor = _Cursor()
    cursor.fetchone = lambda: ("A",)
    ddl = dialect.schema_ddl(cursor, schema_module._SCHEMA_SQL)
    for table in ("trace_events", "trace_sessions", "skill_candidates"):
        assert f"('{table}', 'agent_id')" in ddl
    assert "('cp_agents', 'agent_id')" not in ddl
    assert "('graph_nodes', 'owner_space')" not in ddl
    cursor.fetchone = lambda: ("PG",)
    assert "$upgrade$" not in dialect.schema_ddl(cursor, schema_module._SCHEMA_SQL)


def test_column_migration_normalizes_names_and_rejects_invalid_targets():
    from fs.sql_adapter.column_upgrade import column_upgrade_sql

    ddl = column_upgrade_sql({("Mixed_Table", "Label"): 64}, {("Mixed_Table", "Tenant")})
    assert "('mixed_table','label',64)" in ddl
    assert "DROP POLICY IF EXISTS tenant ON mixed_table" in ddl
    assert "character_maximum_length <= t.width" in ddl
    assert "character_maximum_length IS NOT NULL" in ddl
    for bad in ({("table", "bad;"): 4}, {("table", "label"): -1}, {("table", "label"): "text"}):
        with pytest.raises(ValueError):
            column_upgrade_sql(bad, set())


def test_schema_widths_come_from_local_tables_and_include_like_columns():
    from fs.sql_adapter.opengauss_dialect import _default_a_schema

    ddl = _default_a_schema("""
        CREATE TABLE IF NOT EXISTS Base (type VARCHAR (24), label VARCHAR(64));
        CREATE TABLE IF NOT EXISTS copied (LIKE Base INCLUDING CONSTRAINTS);
        ALTER TABLE other ADD COLUMN IF NOT EXISTS unrelated VARCHAR(99);
        ALTER TABLE base ALTER COLUMN label TYPE VARCHAR(128);
    """)
    assert "('base','type',24)" in ddl and "('copied','type',24)" in ddl
    assert "('base','label',128)" in ddl
    assert "('other','unrelated'" not in ddl


def test_default_a_scans_static_ddl_without_rewriting_literals_or_comments():
    from fs.sql_adapter.opengauss_dialect import _default_a_schema

    ddl = _default_a_schema("""
        CREATE TABLE demo (
            note TEXT DEFAULT 'it''s a ; fake VARCHAR(12)', -- ; skipped VARCHAR(23)
            label /* ; */ VARCHAR(64),
            value TEXT DEFAULT $s$; CREATE TABLE bogus (fake VARCHAR(44));$s$
        ); CREATE TABLE adjacent (name VARCHAR(24));
        DO $patch$ BEGIN
            ALTER TABLE demo ADD COLUMN extra VARCHAR(33);
            EXECUTE 'ALTER TABLE demo ADD COLUMN bogus VARCHAR(37);';
        END $patch$;
        /* CREATE POLICY bogus ON demo; */
        CREATE FUNCTION demo_fn() RETURNS text AS $$ SELECT 'fake VARCHAR(22)' $$ LANGUAGE sql;
    """)
    assert "('demo','label',64)" in ddl and "('demo','extra',33)" in ddl
    assert "('adjacent','name',24)" in ddl
    assert "('demo','bogus'" not in ddl and "DROP POLICY IF EXISTS bogus" not in ddl
    assert "label /* ; */ NVARCHAR2(64)" in ddl and "extra NVARCHAR2(33)" in ddl
    for width in (12, 23, 44, 37, 22):
        assert f"VARCHAR({width})" in ddl and f"NVARCHAR2({width})" not in ddl


def test_default_a_trigger_dependencies_follow_schema_declarations():
    from fs.sql_adapter.opengauss_dialect import _default_a_schema

    ddl = _default_a_schema("""
        CREATE TABLE demo (label VARCHAR(64), extra VARCHAR(20));
        CREATE TRIGGER renamed AFTER INSERT OR UPDATE OF label,
            extra ON demo FOR EACH ROW EXECUTE PROCEDURE record_change();
        -- CREATE TRIGGER ignored AFTER UPDATE OF label ON demo
        CREATE TRIGGER unrelated AFTER INSERT ON demo FOR EACH ROW EXECUTE PROCEDURE other();
    """)
    upgrade = ddl.split("END $width$;")[0]
    assert "('demo','renamed','label')" in upgrade and "('demo','renamed','extra')" in upgrade
    assert "ignored" not in upgrade and "unrelated" not in upgrade
    assert "billing" not in upgrade


def test_default_a_uses_connection_string_escaping_and_nested_add_guard():
    cursor = _Cursor()
    cursor.fetchone = lambda: ("A",)
    cursor.connection = type("Connection", (), {"get_parameter_status": lambda self, name: "off"})()
    ddl = OpenGaussDialect().schema_ddl(cursor, r"""
        CREATE TABLE demo (note TEXT DEFAULT 'it\'s; ok', label VARCHAR(64));
        DO $$ BEGIN
            ALTER TABLE demo ADD COLUMN IF NOT EXISTS label VARCHAR(64) DEFAULT 'x;y';
        END $$;
    """)
    assert "('demo','label',64)" in ddl
    assert "ADD COLUMN label NVARCHAR2(64) DEFAULT 'x;y';" in ddl
    assert ddl.count("DO $$") == 1 and "DO $add_column$" not in ddl


def test_opengauss_policy_conversion_uses_scanned_policy_boundaries():
    ddl = OpenGaussDialect().prepare_schema("""
        -- CREATE POLICY fake ON unrelated WITH CHECK (false);
        CREATE POLICY tenant ON demo
            USING (note <> 'WITH CHECK (false)')
            WITH CHECK (note = 'SELECT;)' /* ) ; */);
    """)
    assert "USING (note <> 'WITH CHECK (false)')" in ddl
    assert "ADD CONSTRAINT demo_tenant_write_guard" in ddl
    assert "CHECK (note = 'SELECT;)' /* ) ; */) NOT VALID" in ddl
    assert "unrelated_tenant_write_guard" not in ddl


@pytest.mark.parametrize(("policy", "table", "message"), [
    ("tenant", "demoé", "table name 'demoé'"),
    ("tenant", "demo\u0301", "table name 'demo\u0301'"),
    ("tenant", "demo$archive", "table name 'demo$archive'"),
    ("tenanté", "demo", "policy name 'tenanté'"),
    ("tenant", '"demo"', """table name '"demo"'"""),
    ("tenant", 'U&"demo"', """table name 'U&"demo"'"""),
    ("tenant", "public.demo", "schema-qualified CREATE POLICY table name"),
])
def test_policy_rewriters_reject_unsupported_complete_identifiers(policy, table, message):
    from fs.sql_adapter.tenant_rls import _render_policies

    cursor = _Cursor()
    cursor.fetchone = lambda: ("A",)
    ddl = f"CREATE POLICY {policy} ON {table} USING (true) WITH CHECK (allowed);"
    dialect = OpenGaussDialect()
    for render in (
        lambda: dialect.schema_ddl(cursor, ddl),
        lambda: dialect.prepare_schema(ddl),
        lambda: _render_policies(ddl, {"demo": ("tenant", "allowed")}),
    ):
        with pytest.raises(ValueError) as error:
            render()
        assert message in str(error.value)


def test_policy_tokens_keep_offsets_through_inline_comments():
    ddl = "CREATE /* separator */ POLICY Tenant ON /* ; */ Demo WITH CHECK (allowed);"
    rendered = OpenGaussDialect().prepare_schema(ddl)
    assert "CREATE /* separator */ POLICY Tenant ON /* ; */ Demo ;" in rendered
    assert "ALTER TABLE demo DROP CONSTRAINT IF EXISTS demo_tenant_write_guard" in rendered


@pytest.mark.parametrize(("mode", "expected"), [("A", "NVARCHAR2(255)"), ("PG", "VARCHAR(255)")])
def test_bounded_text_schema_only_migrates_requested_columns(mode, expected):
    cursor = _Cursor()
    cursor.fetchone = lambda: (mode,)
    tables = ("document_resource_bindings", "document_resource_pending_uploads")
    columns = tuple((table, column) for table in tables for column in ("filename", "media_type"))
    assert resolve_sql_dialect("postgresql").bounded_text_ddl(cursor, 255, columns) == ("VARCHAR(255)", "")
    type_sql, upgrade = OpenGaussDialect().bounded_text_ddl(cursor, 255, columns)
    assert type_sql == expected
    if mode == "A":
        for table, column in columns:
            assert f"('{table}','{column}',255)" in upgrade
        assert "account_id" not in upgrade
    else:
        assert upgrade == ""


@pytest.mark.parametrize(("dialect_name", "mode", "expected"), [
    ("postgresql", None, "VARCHAR(128)"),
    ("opengauss", "PG", "VARCHAR(128)"),
    ("opengauss", "A", "NVARCHAR2(128)"),
])
def test_knowledge_base_name_ddl_and_upgrade(dialect_name, mode, expected):
    from contextlib import nullcontext
    from server.knowledge_base_repository import KnowledgeBaseRepository

    cursor = _Cursor()
    cursor.fetchone = lambda: (mode,)
    repository = KnowledgeBaseRepository(lambda: nullcontext(cursor))
    repository.ensure_schema(cursor, resolve_sql_dialect(dialect_name))

    statements = [sql for sql, _ in cursor.statements]
    create = next(sql for sql in statements if "CREATE TABLE IF NOT EXISTS knowledge_bases (" in sql)
    assert f"name {expected} NOT NULL" in create
    assert "account_id VARCHAR(128) NOT NULL" in create
    upgrades = [sql for sql in statements if "DO $width$" in sql]
    if mode == "A":
        [upgrade] = upgrades
        assert "('knowledge_bases','name',128)" in upgrade
        assert "('knowledge_bases','account_id'," not in upgrade
        assert statements.index(upgrade) > statements.index(create)
    else:
        assert not upgrades


@pytest.mark.parametrize("dialect_name", ["postgresql", "opengauss", "mysql"])
def test_tool_artifact_insert_binds_names_independently_of_mapping_order(dialect_name, monkeypatch):
    import json
    import re
    from copy import deepcopy
    from datetime import datetime

    from fs.sql_adapter.dialect import ToolResultArtifactInsert

    cursor = _Cursor()
    input_values = dict(
        owner_agent_id="agent-id",
        owner_user_id="user-id",
        session_id="session-id",
        account_id="account-id",
        artifact_id="artifact-id",
        output_text="body",
        metadata={"tag": "example"},
        content_sha256="content-digest",
        created_at="2026-01-02T03:04:05+00:00",
    )
    # Take the expectation from the fixture before production code can mutate it.
    expected_values = deepcopy(input_values)
    row = ToolResultArtifactInsert(**input_values)
    serialized = row.sql_parameters()
    assert serialized == expected_values
    reverse_order = dict(reversed(tuple(serialized.items())))
    monkeypatch.setattr(ToolResultArtifactInsert, "sql_parameters", lambda self: reverse_order.copy())
    dialect = resolve_sql_dialect(dialect_name)
    assert dialect.insert_tool_result_artifact(cursor, row) is True
    statement, args = cursor.statements[0]
    insert = re.search(
        r"\bINSERT(?:\s+INTO\s+tool_result_artifacts)?\s*\(([^)]+)\)\s*"
        r"VALUES\s*\((.*?)\)\s*(?:ON CONFLICT\b|$)",
        statement,
        re.DOTALL,
    )
    assert insert is not None
    target_columns = [column.strip() for column in insert[1].split(",")]
    values = [value.strip() for value in insert[2].split(",")]

    if dialect_name == "opengauss":
        source = re.search(r"\bUSING\s*\(\s*SELECT\s+(.*?)\)\s+source\b", statement, re.DOTALL)
        assert source is not None
        source_bindings = {}
        for projection in source[1].split(","):
            expression, alias = re.split(r"\s+AS\s+", projection.strip())
            (parameter,) = re.findall(r"%\(([a-z_0-9]+)\)s", expression)
            assert alias not in source_bindings
            source_bindings[alias] = parameter
        # Resolve each MERGE target through its VALUES reference and SELECT alias.
        assert all(value.startswith("source.") for value in values)
        bound_fields = [source_bindings[value.removeprefix("source.")] for value in values]
        assert set(source_bindings.values()) == input_values.keys()
    else:
        bound_fields = []
        for value in values:
            placeholder = re.fullmatch(r"%\(([a-z_0-9]+)\)s", value)
            assert placeholder is not None
            bound_fields.append(placeholder[1])

    assert len(target_columns) == len(set(target_columns))
    column_bindings = dict(zip(target_columns, bound_fields, strict=True))
    assert column_bindings == {name: name for name in input_values}
    assert tuple(args) == tuple(reverse_order)
    stored_values = {column: args[parameter] for column, parameter in column_bindings.items()}
    if dialect_name == "mysql":
        stored_values["metadata"] = json.loads(stored_values["metadata"])
        expected_values["created_at"] = datetime(2026, 1, 2, 3, 4, 5)
    else:
        assert stored_values["metadata"] is input_values["metadata"]
    assert stored_values == expected_values
    if dialect_name == "opengauss":
        assert "ogmemory_tool_result_agent_key(%(owner_agent_id)s::text)::varchar AS owner_agent_id" in statement
