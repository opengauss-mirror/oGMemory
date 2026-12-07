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

    def get_transaction_status(self):
        return 0


def test_postgresql_schema_is_applied_through_dialect():
    conn = _Connection()
    schema_module._schema_ensured.clear()
    schema_module.ensure_schema(conn, "postgresql")

    schema_sql = conn.cursor_instance.statements[-1][0]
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
    schema_sql = conn.cursor_instance.statements[-1][0]
    assert "current_setting('app.account_id')" in schema_sql
    assert "current_setting('app.account_id', true)" not in schema_sql
    assert "WITH CHECK (account_id" not in schema_sql
    assert "CHECK (account_id = current_setting('app.account_id')) NOT VALID" in schema_sql
    assert schema_sql.count("_tenant_write_guard") == 12
    assert "edge_projection_jobs_tenant_write_guard" in schema_sql
    assert conn.autocommit is False
    schema_module._schema_ensured.clear()


def test_shared_pool_exposes_postgresql_dialect(monkeypatch):
    monkeypatch.setattr(pool_module, "_HAS_PSYCOPG2", True)

    pool = SharedConnectionPool("dbname=test")

    assert pool.dialect == "postgresql"
    assert isinstance(pool.sql_dialect, PostgreSQLDialect)


def test_dialect_factory_returns_postgresql_implementation():
    dialect = resolve_sql_dialect("postgres")

    assert isinstance(dialect, PostgreSQLDialect)


def test_dialect_factory_returns_opengauss_implementation():
    assert isinstance(resolve_sql_dialect("opengauss"), OpenGaussDialect)


def test_dialect_factory_rejects_unknown_implementation():
    with pytest.raises(ValueError, match="postgresql or opengauss"):
        resolve_sql_dialect("mysql")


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


def test_opengauss_requires_pg_compatibility():
    cursor = _Cursor()
    cursor.fetchone = lambda: ("A",)

    with pytest.raises(RuntimeError, match="DBCOMPATIBILITY 'PG'"):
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
