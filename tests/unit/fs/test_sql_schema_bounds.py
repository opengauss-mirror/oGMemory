"""Bounded schema initialization across SQL dialects."""
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

from fs.sql_adapter import pool, schema, session_mutation, sql_context_fs, sql_trace_store
from fs.sql_adapter.dialect import SchemaTarget
from fs.sql_adapter.driver import Psycopg2Driver
from fs.sql_adapter.mysql_dialect import SchemaLockTimeoutError
from providers.relation_store.sql_relation_store import SQLRelationStore
from session.sql_archive_store import SQLSessionArchiveStore

RULE = "CREATE RULE r AS ON INSERT TO src DO ALSO (INSERT INTO log1 VALUES (NEW.i); INSERT INTO log2 VALUES (NEW.i));"


def test_context_manager_target_lock(monkeypatch):
    events = []

    @contextmanager
    def observed_lock(target):
        events.append(("enter", target))
        yield
        events.append(("exit", target))

    monkeypatch.setattr(schema, "_target_lock", observed_lock)
    with schema._acquire_target_lock("db", timeout=1):
        events.append(("initialize", "db"))
    assert events == [("enter", "db"), ("initialize", "db"), ("exit", "db")]


@pytest.mark.parametrize("setting,literal", [("on", r"'path\'"), ("off", r"'it\'s;ok'")])
@pytest.mark.parametrize("api", ["psycopg2", "psycopg3"])
def test_apply_schema_session_strings(setting, literal, api):
    status = Mock(return_value=setting)
    if api == "psycopg2":
        conn = SimpleNamespace(get_parameter_status=status)
    else:
        conn = SimpleNamespace(info=SimpleNamespace(parameter_status=status))
    cursor = Mock(connection=conn)
    ddl = f"CREATE TABLE t(v text DEFAULT {literal});"
    insert = "INSERT INTO t DEFAULT VALUES;"
    schema.resolve_sql_dialect("postgresql").apply_schema(cursor, ddl + insert)
    status.assert_called_once_with("standard_conforming_strings")
    assert cursor.execute.call_args_list == [call(ddl), call(insert)]


@pytest.mark.parametrize("expr", ["1", "CASE WHEN true THEN 1 ELSE 0 END"])
def test_apply_schema_atomic_end_alias(expr):
    cursor = Mock(connection=None)
    ddl = f"CREATE FUNCTION f() RETURNS int LANGUAGE SQL BEGIN ATOMIC SELECT {expr} end; SELECT 2; END;"
    schema.resolve_sql_dialect("postgresql").apply_schema(cursor, ddl)
    cursor.execute.assert_called_once_with(ddl)


@pytest.mark.parametrize("alias", ["if", "loop"])
def test_atomic_case_alias_statement_boundary(alias):
    ddl = f"CREATE FUNCTION f() RETURNS int LANGUAGE SQL BEGIN ATOMIC SELECT CASE WHEN true THEN 1 ELSE 0 END {alias}; END;"
    assert list(schema.split_postgres_schema_statements(ddl + " SELECT 2;")) == [ddl, "SELECT 2;"]


@pytest.mark.parametrize("expr", [
    "1 case", "1 case FROM (VALUES (1)) t", "1 case HAVING true", "(1) case HAVING true",
    "(1) case WINDOW w AS ()", "(1) case FOR UPDATE", "CASE 1 WHEN 1 THEN 2 END",
    "DISTINCT ON (1) CASE WHEN true THEN 1 END",
])
def test_atomic_select_statement_boundary(expr):
    ddl = f"CREATE FUNCTION f() RETURNS int LANGUAGE SQL BEGIN ATOMIC SELECT {expr}; END;"
    assert list(schema.split_postgres_schema_statements(ddl + " SELECT 2;")) == [ddl, "SELECT 2;"]


def test_atomic_begin_parameter_in_case():
    ddl = ("CREATE FUNCTION f(begin integer) RETURNS integer LANGUAGE SQL BEGIN ATOMIC "
           "SELECT CASE WHEN true THEN begin ELSE 0 END; END;")
    assert list(schema.split_postgres_schema_statements(ddl + " SELECT 2;")) == [ddl, "SELECT 2;"]


class TestSchemaSplitter:
    ddl, rename = "CREATE TABLE t(v text DEFAULT $📑$a;b$📑$);", "ALTER TABLE t RENAME TO x\u00a0;"
    sql = "SELECT E'part1'\n-- comment\n'part2\\'s;still literal'\r'part3\\'s;end';"
    nested = "CREATE OR REPLACE PROCEDURE p() AS v INTEGER; BEGIN v := CASE WHEN TRUE THEN 1 ELSE CASE WHEN TRUE THEN 2 ELSE 3 END END; END;"
    routines = [*(f"CREATE FUNCTION f() RETURNS int AS {body} LANGUAGE sql;" for body in ("$$ SELECT 1; $$", "'SELECT 1;'", "E'SELECT 1'", "U&'SELECT 1'", "u&'SELECT ''1;''::int' UESCAPE '!'")),
        *(f"CREATE FUNCTION f(i integer) RETURNS boolean{f' LANGUAGE {lang}' if lang else ''} RETURN i IS NULL;" for lang in ("", "SQL", '"sql"', "'Sql'", "$$sql$$", "$tag$SQL$tag$", "E'sql'", "U&'sql'")),
        *(f"CREATE FUNCTION f(i integer, {mode} result boolean) RETURN i IS NULL;" for mode in ("OUT", "INOUT")),
        "CREATE OR REPLACE FUNCTION f() RETURN INTEGER AS BEGIN RETURN 1; END;", "CREATE FUNCTION public.begin() RETURNS int AS $$ SELECT 1 $$ LANGUAGE sql;",
        *(f"CREATE FUNCTION f() RETURNS integer LANGUAGE SQL BEGIN ATOMIC SELECT 1{alias}; END;" for alias in ("", " AS begin", " AS case", " AS end")), "CREATE PROCEDURE p() BEGIN ATOMIC SELECT 1; SELECT 3; END;"]
    @pytest.mark.parametrize("sql,expected", [(r"""SELECT/* outer /* inner ; */ ; */1; -- ; ' /*
        SELECT 'a'';--', "a"";/*", E'a\';b';
        DO $tag$ BEGIN PERFORM ';'; /* ; */ END $tag$;
        SELECT name$part, $$;--$$ -- trailing ;""", ["SELECT 1;", r"""SELECT 'a'';--', "a"";/*", E'a\';b';""", "DO $tag$ BEGIN PERFORM ';'; /* ; */ END $tag$;", "SELECT name$part, $$;--$$"]),
        ("SELECT" + "/*" * 4096 + ";" + "*/" * 4096 + "2;\r-- ;\rSELECT 3;", ["SELECT 2;", "SELECT 3;"]),
        (ddl + sql + rename, [ddl, sql.replace("-- comment", " "), rename]), (RULE + "SELECT 1;", [RULE, "SELECT 1;"]), ("BEGIN; SELECT 1; COMMIT;", ["BEGIN;", "SELECT 1;", "COMMIT;"]),
        (nested + " COMMIT;", [nested, "COMMIT;"]), *((ddl + " SELECT 2;", [ddl, "SELECT 2;"]) for ddl in routines)])
    def test_split_statements(self, sql, expected):
        assert list(schema.split_postgres_schema_statements(sql)) == expected
    def test_wide_view_linear_slice_volume(self):
        class Script(str):
            copied = 0
            def __getitem__(self, key):
                self.copied += len(range(*key.indices(len(self)))) if isinstance(key, slice) else 0
                return super().__getitem__(key)
        view = "CREATE VIEW v AS SELECT " + ", ".join(f"{i} IS NULL AS c{i}" for i in range(2000)) + ";"
        assert list(schema.split_postgres_schema_statements(sql := Script(view + " SELECT 2;"))) == [view, "SELECT 2;"] and sql.copied <= len(sql)
@pytest.mark.parametrize("code,severity,connection_lost", [(c, "ERROR", c.startswith(("08", "57P"))) for c in "08006 57P01 57P04 57P05 40001 55P03 57014".split()] + [("40001", "FATAL", True), ("40001", "PANIC", True), ("25P03", "FATAL", True)])
def test_psycopg_connection_state_by_sqlstate(code, severity, connection_lost):
    psycopg2 = pytest.importorskip("psycopg2")
    class ServerError(psycopg2.InternalError if code == "25P03" else psycopg2.OperationalError):
        pgcode, diag = code, SimpleNamespace(**{"severity_nonlocalized" if severity == "FATAL" else "severity": severity})
    assert Psycopg2Driver().is_connection_error(ServerError()) is connection_lost
@pytest.fixture
def active_guard(monkeypatch, request):
    monkeypatch.setattr(session_mutation, "active_session_guard", Mock(return_value=Mock() if getattr(request, "param", True) else None))
@pytest.mark.parametrize("store", [
    sql_context_fs.SQLContextFS, sql_trace_store.SQLTraceEventStore,
    SQLSessionArchiveStore, SQLRelationStore,
])
class TestSchemaStores:
    @pytest.mark.parametrize("active_guard,result,expected,wait", [(True, 0, SchemaLockTimeoutError, 1), (False, None, RuntimeError, 30)], indirect=["active_guard"])
    def test_mysql_store_schema_lock(self, monkeypatch, target, store, active_guard, result, expected, wait):
        cur = Mock(connection=None, **{"fetchone.side_effect": [("8.0.36",), (result,)]})
        conn = SimpleNamespace(autocommit=True, cursor=lambda: nullcontext(cur), rollback=Mock())
        owner = Mock()
        monkeypatch.setattr(store, "_schema_connection", lambda self: pool._schema_lease(conn, Psycopg2Driver(), owner.release, owner.discard))
        assert pytest.raises(expected, store, "mysql://localhost/test", dialect="mysql").match("MySQL schema lock")
        assert owner.method_calls == [call.discard(conn) if result is None else call.release(conn)]
        if result == 0:
            conn.rollback.assert_called_once_with()
        assert cur.execute.call_args.args[0] == f"SELECT GET_LOCK(%s, {wait})"
    @pytest.mark.parametrize("stage", ["timeout_restore", "autocommit_restore", "rollback"])
    @pytest.mark.parametrize("link", [None, "__cause__", "__context__"])
    def test_schema_store_discards_failed_connection(self, monkeypatch, store, stage, link):
        pool.mark_connection_unusable(failure := OSError("connection lost"), stage)
        if link:
            setattr(wrapper := OSError(), link, failure)
            failure = wrapper
        conn, discard = Mock(autocommit=True, rollback=Mock(side_effect=ConnectionError("closed"))), Mock()
        monkeypatch.setattr(store, "_schema_connection", lambda self: pool._schema_lease(conn, Psycopg2Driver(), Mock(), discard))
        monkeypatch.setattr(schema, "ensure_schema", Mock(side_effect=failure))
        assert pytest.raises(OSError, store, "mysql://localhost/test", dialect="mysql").value is failure and discard.call_args_list == [call(conn)]
@pytest.fixture
def target(monkeypatch):
    key = ("sql", "bounded")
    monkeypatch.setattr(schema, "_schema_ensured", set())
    monkeypatch.setattr(schema, "_schema_locks", {})
    monkeypatch.setattr(schema, "_schema_target", lambda *args, **kwargs: SchemaTarget(key, key))
    return key
class TestSchemaPool:
    @pytest.mark.parametrize("prefix", ["", "_"])
    def test_schema_pool_discards_failed_restore(self, prefix):
        owner, conn = Mock(_schema_pool=None, _schema_connection_string=None, _shared_pool=None, sql_driver=(driver := Psycopg2Driver())), SimpleNamespace(autocommit=False)
        getattr(owner, prefix + "get_connection").return_value = conn
        borrow = pool.PoolAdapterMixin._schema_connection if prefix else pool.SharedConnectionPool.schema_connection
        with pytest.raises(OSError), borrow(owner), schema.schema_autocommit(driver, conn, True):
            driver.set_autocommit = Mock(side_effect=OSError)
    @pytest.mark.parametrize("rollback", [None, ConnectionError("rollback failed")])
    def test_duplicate_ddl_preserved_on_restore_failure(self, monkeypatch, active_guard, target, rollback):
        failure = RuntimeError("duplicate")
        failure.pgcode = "42P07"
        conn = SimpleNamespace(autocommit=True, cursor=MagicMock(), rollback=Mock(side_effect=rollback))
        adapter = schema.resolve_sql_dialect("postgresql")
        def apply(*args):
            monkeypatch.setattr(type(adapter.driver), "set_autocommit", Mock(side_effect=OSError))
            raise failure
        monkeypatch.setattr(type(adapter), "apply_schema", operation := Mock(side_effect=apply))
        error = pytest.raises((RuntimeError, ConnectionError), schema.ensure_schema, conn).value
        assert error is (rollback or failure) and error.sql_unusable_stage == ("rollback" if rollback else "autocommit_restore")
        operation.assert_called_once()
    def test_ensure_schema_retries_after_local_lock_timeout_and_caches_success(self, monkeypatch, active_guard, target):
        with monkeypatch.context() as patch, schema._target_lock(target), pytest.raises(TimeoutError, match="initialization lock"):
            patch.setattr(schema, "ACTIVE_SESSION_SCHEMA_INIT_WAIT_SECONDS", 0.001)
            schema.ensure_schema(conn := SimpleNamespace(autocommit=False, cursor=MagicMock(), commit=Mock()))
        schema.ensure_schema(conn)
        schema.ensure_schema(conn)
        assert conn.cursor.return_value.__enter__.return_value.execute.call_args_list == [call(sql) for sql in schema.split_postgres_schema_statements(schema._SCHEMA_SQL)] and schema._schema_ensured == {target} and conn.autocommit is False


@pytest.mark.parametrize("result,expected", [
    (KeyboardInterrupt(), KeyboardInterrupt), (RuntimeError("fetch"), RuntimeError),
    (None, RuntimeError), ((None,), RuntimeError), ((0,), TimeoutError),
])
def test_mysql_get_lock_lease(result, expected):
    conn = SimpleNamespace(autocommit=True, get_transaction_status=lambda: 0, rollback=Mock())
    cur = Mock(connection=conn, **{"fetchone.side_effect": [result]})
    owner = Mock()
    with pytest.raises(expected) as error, pool._schema_lease(conn, Psycopg2Driver(), owner.release, owner.discard):
        schema.resolve_sql_dialect("mysql")._run_locked_ddl(cur, "schema", "ddl")
    if expected is TimeoutError:
        assert owner.method_calls == [call.release(conn)]
    else:
        assert error.value.sql_unusable_stage == conn.sql_unusable_stage == "get_lock"
        assert owner.method_calls == [call.discard(conn)]


@pytest.mark.parametrize("release", [OSError("unlock"), (0,), (None,), None])
@pytest.mark.parametrize("ddl_error", [False, True])
def test_mysql_release_failure(monkeypatch, release, ddl_error):
    from fs.sql_adapter import mysql_dialect

    conn = SimpleNamespace(autocommit=True, get_transaction_status=lambda: 0)
    cur = Mock(connection=conn, **{"fetchone.side_effect": [(1,), release]})
    failure = ValueError("ddl") if ddl_error else None
    monkeypatch.setattr(mysql_dialect, "apply_mysql_schema", Mock(side_effect=failure))
    monkeypatch.setattr(mysql_dialect.MySQLDialect, "_ensure_audit_index", Mock())
    discard = Mock()
    lease = pool._schema_lease(conn, Psycopg2Driver(), Mock(), discard)
    with pytest.raises((ValueError, OSError, RuntimeError)) as error, lease:
        mysql_dialect.MySQLDialect()._run_locked_ddl(cur, "schema", "ddl")
    if ddl_error:
        assert error.value is failure
    assert error.value.sql_unusable_stage == "release_lock"
    discard.assert_called_once_with(conn)


def test_schema_lease_discards_tainted_session_on_normal_exit():
    conn, discard = SimpleNamespace(autocommit=True), Mock()
    with pool._schema_lease(conn, Psycopg2Driver(), Mock(), discard):
        pool.mark_connection_unusable(conn, "release_lock")
    discard.assert_called_once_with(conn)


@pytest.mark.parametrize("fail", [False, True])
def test_schema_statements_share_transaction(monkeypatch, target, fail):
    sql = ["CREATE TABLE t(v text DEFAULT 'a;b');", "DO $x$ BEGIN PERFORM ';'; END $x$;"]
    monkeypatch.setattr(schema, "_SCHEMA_SQL", "/* outer /* ; */ ; */".join(sql))
    conn = Mock(autocommit=True, closed=False, get_transaction_status=lambda: 0)
    cur = Mock(execute=Mock(side_effect=[None, ValueError("ddl") if fail else None]))
    conn.cursor.return_value = nullcontext(cur)
    with pytest.raises(ValueError, match="ddl") if fail else nullcontext():
        schema.ensure_schema(conn)
    assert cur.execute.call_args_list == [call(s) for s in sql]
    assert conn.method_calls == [call.cursor(), call.rollback() if fail else call.commit()]
    assert conn.autocommit is True


def test_billing_discards_connection_on_autocommit_restore(monkeypatch, target):
    from billing.sql_store import SQLBillingStore

    class Connection:
        closed = False
        autocommit = False

        def __setattr__(self, name, value):
            if name == "autocommit" and value is False:
                raise OSError("restore failed")
            super().__setattr__(name, value)

    schema._schema_ensured.add(target)
    shared = pool.SharedConnectionPool("postgresql://localhost/test")
    conn = Connection()
    monkeypatch.setattr(shared, "get_connection", lambda: conn)
    monkeypatch.setattr(shared, "discard_connection", discard := Mock())
    with pytest.raises(OSError, match="restore failed") as error:
        SQLBillingStore(pool=shared)
    assert error.value.sql_unusable_stage == "autocommit_restore"
    discard.assert_called_once_with(conn)


def test_cli_schema_timeout(monkeypatch):
    from cli.lib.db_setup import init_schema

    driver = schema.resolve_sql_dialect("postgresql").driver
    conn = Mock()
    monkeypatch.setattr(driver, "connect", lambda dsn: conn)
    timeout = TimeoutError("schema initialization lock")
    monkeypatch.setattr(schema, "ensure_schema", Mock(side_effect=timeout))
    with pytest.raises(TimeoutError) as error:
        init_schema("postgresql://localhost/test")
    assert error.value is timeout
    conn.close.assert_called_once()
