"""MySQL dialect unit tests for control plane, config, CLI setup, and PG-only guards."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest

from cli.lib import db_setup
from cli.main import build_parser
from fs.sql_adapter.dialect import resolve_sql_dialect
from fs.sql_adapter.pool import SharedConnectionPool
from memorybot.store import BotStore
from providers.lexical_index import factory as lex_factory
from providers.unified_config import OgMemConfig
from providers.vector_index.opengauss_index import OpenGaussVectorIndex
from scene.sql_store import SQLSceneRepository
from server import sql_control_plane_store as cp_module
from server.space_repository import SpaceRepository
from server.sql_control_plane_store import SQLControlPlaneStore


def _mock_mysql_conn():
    conn = MagicMock()
    conn.open = True
    conn.server_status = 0
    conn.get_autocommit.return_value = False
    cur = MagicMock()
    cur.rowcount = 1
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    return conn, cur


def test_mysql_schema_connection_uses_the_owner_driver_and_dsn(monkeypatch):
    owner_conn, _ = _mock_mysql_conn()
    driver = resolve_sql_dialect("mysql").driver
    connect = Mock(return_value=owner_conn)
    monkeypatch.setattr(driver, "connect", connect)
    owner_dsn = "mysql://owner:pass@127.0.0.1/db"
    pool = SharedConnectionPool(
        "mysql://runtime:pass@127.0.0.1/db",
        dialect="mysql",
        schema_connection_string=owner_dsn,
    )

    with pool.schema_connection() as conn:
        assert conn is owner_conn

    connect.assert_called_once_with(owner_dsn, connect_timeout=10)
    owner_conn.commit.assert_called_once()
    owner_conn.close.assert_called_once()


def _mysql_cp_store(monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(cp_module, "_HAS_PSYCOPG2", False)
        monkeypatch.setattr(cp_module, "psycopg2", None)
        monkeypatch.setattr(cp_module, "Json", None)
    conn, cur = _mock_mysql_conn()
    store = SQLControlPlaneStore.__new__(SQLControlPlaneStore)
    store._connection_string = "mysql://user:pass@127.0.0.1:3306/ogmem"
    store._dialect = resolve_sql_dialect("mysql")
    store._sql_dialect = "mysql"
    store._snapshots = SimpleNamespace(values={})
    store._get_connection = lambda: conn
    store._return_connection = lambda _c: None
    return store, conn, cur


@pytest.mark.parametrize("control_plane_only", [True, False])
def test_mysql_audit_index_upgrade(control_plane_only):
    store, conn, cur = _mysql_cp_store()
    conn.get_transaction_status.return_value = 0
    cur.connection = conn
    cur.fetchall.return_value = ()
    target = [] if control_plane_only else [None]
    cur.fetchone.side_effect = [
        *target, ("8.0.46",), (1,), None, None, (1,), *target, ("8.0.46",), (1,), (1,), (1,), (1,),
    ]
    store._ensure_table(control_plane_only=control_plane_only)
    store._ensure_table(control_plane_only=control_plane_only)
    steps = ("GET_LOCK", "CREATE TABLE IF NOT EXISTS cp_audit_logs", "information_schema.statistics",
             "CREATE INDEX idx_cp_audit", "RELEASE_LOCK")
    lock, init, lookup, create, lookup_rev, create_rev, release, lock2, init2, repeat, repeat_rev, release2 = [
        call for call in cur.execute.call_args_list if any(step in call.args[0] for step in steps)
    ]
    assert lookup_rev == repeat_rev and lookup_rev.args[1] == ("idx_cp_audit_account_lifecycle_rev",) and "KEY idx_cp_audit_account_lifecycle_rev (account_id, lifecycle_rev)" in init.args[0]
    assert create_rev.args[0] == "CREATE INDEX idx_cp_audit_account_lifecycle_rev ON cp_audit_logs (account_id, lifecycle_rev)"
    assert lock == lock2 and "GET_LOCK" in lock.args[0]
    assert init == init2 and "cp_audit_logs" in init.args[0]
    assert release == release2 and "RELEASE_LOCK" in release.args[0]
    assert lookup == repeat and "information_schema.statistics" in lookup.args[0]
    assert create.args[0] == ("CREATE INDEX idx_cp_audit_account_action_result_ts "
                              "ON cp_audit_logs (account_id, action, result, timestamp)")


def test_mysql_control_plane_quotes_key_locks_timestamps_and_pages(monkeypatch):
    store, conn, cur = _mysql_cp_store(monkeypatch)

    cur.fetchone.side_effect = [(1,), None, (1,), (0,)]
    store.create_account_with_admin("acct-1", "admin", "secret-key")
    sqls = [c.args[0] for c in cur.execute.call_args_list]
    assert any("ogmem_xact_locks" in s for s in sqls)
    assert any("`key`" in s and "INSERT INTO cp_users" in s for s in sqls)
    account, admin, audit = [c.args[1] for c in cur.execute.call_args_list if c.args[0].startswith("INSERT INTO cp_")]
    assert audit[4] == "account_created" and json.loads(audit[-1]) == {"admin_user_id": "admin", "admin_identity_gen": admin[-1]}
    assert isinstance(account[-1], datetime) and account[-1] == admin[-2]
    assert str(UUID(admin[-1])) == admin[-1]
    assert not any("pg_advisory_xact_lock" in s for s in sqls)

    cur.execute.reset_mock()
    cur.fetchone.side_effect = None
    naive_utc = datetime(2026, 6, 1, 12, 0, 0)
    cur.fetchone.return_value = ("acct-1", "admin", "admin", naive_utc)
    resolved = store.resolve_user_key("secret-key", include_generation=True)
    assert resolved["created_at"] == "2026-06-01T12:00:00+00:00"
    assert "u.`key`=%s" in cur.execute.call_args.args[0]

    # list_accounts_page & list_identity_page normalize MySQL naive UTC timestamps to aware UTC
    cur.fetchall.return_value = [("acct-1", "active", naive_utc, 1)]
    accts = store.list_accounts_page(10, "", "")
    assert accts[0]["created_at"].tzinfo == UTC
    cur.fetchall.return_value = [("u1", "admin", "active", naive_utc)]
    users = store.list_identity_page("users", "acct-1", 10, "", "")
    assert users[0]["created_at"].tzinfo == UTC

    cur.execute.reset_mock()
    cur.fetchone.side_effect = [
        (json.dumps({"root_id": "r1"}), "owner-1", naive_utc),
    ]
    updated = store.mutate_code_workspace_sync_state(
        "acct-1", "r1", lambda state: {**state, "lease_expires_at": 1700000000.0},
    )
    assert updated["root_id"] == "r1"
    upd_sql, upd_params = cur.execute.call_args.args
    assert "FROM_UNIXTIME(%s)" in upd_sql and "NOW(6)" in upd_sql and isinstance(upd_params[0], str)

    # Registration lock uses PyMySQL driver + innodb_lock_wait_timeout + ogmem_xact_locks
    reg_conn, reg_cur = _mock_mysql_conn()
    reg_cur.fetchone.return_value = (1,)
    monkeypatch.setattr(store.sql_driver, "connect", Mock(return_value=reg_conn))
    monkeypatch.setattr(store.sql_driver, "set_read_committed", Mock())
    with store.code_workspace_registration_lock():
        pass
    reg_sqls = [c.args[0] for c in reg_cur.execute.call_args_list]
    assert "SET SESSION max_execution_time = %s" in reg_sqls
    assert "SET SESSION innodb_lock_wait_timeout = 5" in reg_sqls
    assert any("ogmem_xact_locks" in s for s in reg_sqls)
    reg_conn.commit.assert_called_once()
    reg_conn.close.assert_called_once()


@pytest.mark.parametrize("key", ["k1", "rotated"])
def test_mysql_control_plane_write_json_null_ts_rowcount_fk_and_cp_only_schema(monkeypatch, key):
    store, _, cur = _mysql_cp_store(monkeypatch)

    # write_json: insert with missing created_at uses COALESCE(%s, NOW(6)) & quotes `key`;
    # rowcount=0 on MySQL user update falls back to SELECT 1 instead of false missing-user error!
    cur.fetchone.return_value, cur.fetchall.side_effect = (0, 0), [[("u1", "admin", "k1", datetime(2026, 6, 1, 12), "active", "")], [("u2", None, "gen")], [("u2", datetime(2026, 6, 2))]]
    data = store.read_json(path := store.users_path("acct-1"), {})
    assert all("cp_audit_logs" not in call.args[0] for call in cur.execute.call_args_list)
    cur.rowcount = 0
    cur.fetchone.side_effect = [(1,), (0, 0), *([("k1", datetime(2026, 6, 1, 12), ""), (1,)] if key == "rotated" else []), None, (0,), (1,)]
    changes, = (
        {
            "users": {
                "u1": {"role": "admin", "key": key, "status": "active", "created_at": "2026-06-01T12:00:00Z"},
                "u2": {"role": "user", "key": "k2", "status": "active"},
            }
        },
    )
    data["users"].update(changes["users"])
    store.write_json(path, data)
    w_sqls = [c.args[0] for c in cur.execute.call_args_list]
    assert any("INSERT INTO cp_users" in s and "`key`" in s and "COALESCE(%s, NOW(6))" in s for s in w_sqls)
    assert [c.args[1] for c in cur.execute.call_args_list if c.args[0].startswith("UPDATE cp_users")] == ([[key, "u1", "acct-1"]] if key == "rotated" else [])
    assert any("SELECT 1 FROM cp_users WHERE user_id=%s" in s for s in w_sqls) == (key == "rotated")

    # audit_logs insert without timestamp uses COALESCE(%s, NOW(6))
    cur.execute.reset_mock()
    store.write_json(store.audit_logs_path("acct-1"), {"events": [{"log_id": "l1", "action": "login"}]})
    assert "COALESCE(%s, NOW(6))" in cur.execute.call_args.args[0]

    # apply_control_plane_schema creates and seeds ogmem_xact_locks so control_plane_only=True works on fresh MySQL!
    _, cp_cur = _mock_mysql_conn()
    cp_cur.__enter__.return_value = cp_cur
    cp_cur.__exit__.return_value = False
    cp_conn = SimpleNamespace(open=True, server_status=0, ping=lambda reconnect=False: None, get_autocommit=lambda: False, cursor=lambda: cp_cur, commit=Mock(), rollback=Mock())
    cp_cur.connection = cp_conn
    cp_cur.fetchone.side_effect = [("8.0.46",), (1,), (1,), (1,), (1,)]
    cp_cur.fetchall.return_value = ()
    resolve_sql_dialect("mysql").apply_control_plane_schema(cp_conn, "")
    cp_sqls = [c.args[0] for c in cp_cur.execute.call_args_list]
    assert any("CREATE TABLE IF NOT EXISTS ogmem_xact_locks" in s for s in cp_sqls)
    assert any("INSERT IGNORE INTO ogmem_xact_locks" in s for s in cp_sqls)

    # FK violation fallback on user delete + insert_cp_agent without RETURNING
    cur.execute.reset_mock()
    cur.fetchone.side_effect = None

    class FakeMySQLFKError(Exception):
        args = (1451, "Cannot delete or update a parent row: a foreign key constraint fails")

    def exec_side_effect(sql, params=None):
        if sql.startswith("DELETE FROM cp_users"):
            raise FakeMySQLFKError(1451, "fk error")

    cur.execute.side_effect = exec_side_effect
    store._delete_user_row(cur, "acct-1", "u1")
    executed = [c.args[0] for c in cur.execute.call_args_list]
    assert "ROLLBACK TO SAVEPOINT cp_delete_user" in executed
    assert any("`key` = 'revoked'" in s for s in executed)

    cur.execute.side_effect = None
    cur.execute.reset_mock()
    created = datetime(2026, 6, 1, 12, 0, 0)
    cur.fetchone.side_effect = [
        (1,), (1,), (1,), None,
        ("ag-1", "u1", created, "active", "memorybot", "op-1", "Bot", "Desc"),
    ]
    agent = store.ensure_memorybot_agent(
        "acct-1", "u1", datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
        "ag-1", "op-1", "Bot", "Desc",
    )
    assert agent["agent_id"] == "ag-1" and agent["created_at"] == "2026-06-01T12:00:00+00:00"
    assert not any("RETURNING" in c.args[0] for c in cur.execute.call_args_list)


def test_unified_config_mysql_inference_validation_and_pg_only_guards():
    cfg = OgMemConfig(
        storage_backend="sql",
        sql_connection_string="mysql://root:pass@127.0.0.1:3306/ogmem",
        vector_db_type="chroma",
    )
    assert cfg.sql_dialect == "mysql" and cfg.vector_db_dialect == "opengauss"

    cfg_auto = OgMemConfig(
        storage_backend="sql",
        sql_dialect="auto",
        sql_connection_string="mysql://root:pass@127.0.0.1:3306/ogmem",
        vector_db_type="memory",
    )
    assert cfg_auto.sql_dialect == "auto" and cfg_auto.vector_db_dialect == "opengauss"

    # Reject opengauss vector DB with mysql dialect or mysql:// DSN, and sql graph backend on MySQL
    with pytest.raises(ValueError, match="does not support MySQL"):
        OgMemConfig(storage_backend="sql", sql_dialect="mysql", vector_db_type="opengauss", vector_db_dialect="mysql")
    with pytest.raises(ValueError, match="does not support MySQL"):
        OgMemConfig(vector_db_type="opengauss", opengauss_connection_string="mysql://u:p@127.0.0.1:3306/ogmem")
    with pytest.raises(ValueError, match=r"graph\.backend=sql"):
        OgMemConfig(storage_backend="sql", sql_dialect="mysql", vector_db_type="memory", graph_backend="sql")

    # openGauss native lexical index must never fall back to MySQL sql_connection_string
    with pytest.raises(ValueError):
        lex_factory._create_opengauss_native(cfg)

    mysql_pool = SimpleNamespace(
        sql_dialect=resolve_sql_dialect("mysql"),
        connection_string="mysql://u:p@127.0.0.1:3306/db",
    )
    with pytest.raises(ValueError, match="MySQL is not supported"):
        OpenGaussVectorIndex(connection_string="mysql://u:p@127.0.0.1:3306/db", dialect="mysql")
    with pytest.raises(NotImplementedError, match="PostgreSQL or openGauss"):
        SpaceRepository(mysql_pool, initialize=False)
    with pytest.raises(NotImplementedError, match="PostgreSQL or openGauss"):
        SQLSceneRepository(mysql_pool)
    with pytest.raises(NotImplementedError, match="PostgreSQL or openGauss"):
        BotStore(pool=mysql_pool, initialize=False)


def test_cli_db_setup_and_parser_support_mysql(monkeypatch):
    args = build_parser().parse_args(["onboard", "--sql-dialect", "mysql"])
    assert args.sql_dialect == "mysql"

    conn, cur = _mock_mysql_conn()
    cur.fetchone.return_value = ("8.0.46",)
    mysql_dialect = resolve_sql_dialect("mysql")
    monkeypatch.setattr(mysql_dialect.driver, "connect", Mock(return_value=conn))
    monkeypatch.setattr("fs.sql_adapter.dialect.resolve_sql_dialect", lambda _d: mysql_dialect)
    assert db_setup.check_sql_database("mysql://u:p@127.0.0.1:3306/db", "mysql") is True
    conn.close.assert_called_once()

    conn2, cur2 = _mock_mysql_conn()
    cur2.fetchone.return_value = ("8.0.46",)
    ensured = []
    monkeypatch.setattr("fs.sql_adapter.dialect.infer_sql_driver_for_dialect_or_dsn", lambda *_a: SimpleNamespace(name="pymysql", connect=Mock(return_value=conn2)))
    monkeypatch.setattr("fs.sql_adapter.schema.ensure_schema", lambda c, d: ensured.append((c, d)))
    assert db_setup.init_schema("mysql://u:p@127.0.0.1:3306/db", "auto") is True
    assert ensured == [(conn2, "mysql")]
    conn2.rollback.assert_called_once()
    conn2.commit.assert_called_once()
    conn2.close.assert_called_once()
