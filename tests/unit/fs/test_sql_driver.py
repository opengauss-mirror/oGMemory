"""Unit tests for SQLDriver adapters (Psycopg2Driver and PyMySQLDriver)."""

from __future__ import annotations

import socket
import ssl
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.connection_locator import sql_locator
from fs.sql_adapter import driver as drv


def test_infer_parse_locator_and_json_timestamp():
    assert drv.infer_driver_name_from_dsn("mysql://u:p@127.0.0.1:3306/ogmem") == "pymysql" and drv.infer_driver_name_from_dsn("mysql+pymysql://u:p@db/ogmem") == "pymysql"
    assert drv.infer_driver_name_from_dsn("postgresql://u:p@127.0.0.1:5432/ogmem") == "psycopg2" and drv.infer_driver_name_from_dsn("postgres://u:p@127.0.0.1:5432/ogmem") == "psycopg2"
    assert drv.infer_driver_name_from_dsn("host=127.0.0.1 dbname=ogmem") is None
    assert isinstance(drv.sql_driver_for_dsn("mysql://root:pw@127.0.0.1/db"), drv.PyMySQLDriver) and isinstance(drv.sql_driver_for_dsn("host=127.0.0.1 dbname=db"), drv.Psycopg2Driver)
    with pytest.raises(ValueError, match="Unsupported SQL driver"):
        drv.get_sql_driver("oracle")
    my, pg = drv.PyMySQLDriver(), drv.Psycopg2Driver()
    assert my.parse_dsn("mysql+pymysql://og%40user:p%23w@10.0.0.2:3307/ogmem?charset=utf8mb4&connect_timeout=5") == {"host": "10.0.0.2", "port": 3307, "user": "og@user", "password": "p#w", "database": "ogmem", "charset": "utf8mb4", "connect_timeout": 5}
    assert my.parse_dsn("host=127.0.0.1 port=3306 dbname=ogmemory user=root password='a b'") == {"host": "127.0.0.1", "port": 3306, "database": "ogmemory", "user": "root", "password": "a b"}
    assert my.connection_identity("mysql://root:secret@127.0.0.1:3306/ogmem?connect_timeout=3") == my.connection_identity("host=127.0.0.1 port=3306 dbname=ogmem user=root password=secret")
    locator = sql_locator("mysql://root:secret@127.0.0.1:3306/ogmem")
    assert (locator["host"], locator["port"], locator["dbname"]) == ("127.0.0.1", "3306", "ogmem") and "secret" not in str(locator) and "root" not in str(locator)
    assert sql_locator("host=127.0.0.1 port=5432 dbname=ogmem user=postgres password=secret") == {"host": "127.0.0.1", "hostaddr": None, "port": "5432", "dbname": "ogmem", "service": None}
    assert drv.decode_json_value('{"a": 1}') == {"a": 1} and drv.decode_json_value(b"[1, 2]") == [1, 2]
    assert drv.decode_json_value({"a": 2}) == {"a": 2} and drv.decode_json_value(None, {}) == {}
    expected_utc = datetime(2026, 12, 7, 4, 0, 0, tzinfo=UTC)
    assert drv.decode_utc_timestamp(datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone(timedelta(hours=8)))) == expected_utc
    assert drv.decode_utc_timestamp("2026-12-07T04:00:00Z") == expected_utc and drv.decode_utc_timestamp(datetime(2026, 12, 7, 4, 0, 0)) == expected_utc
    assert pg.decode_json("true") == "true" and pg.decode_json("status") == "status" and pg.decode_json(None, {}) == {}
    assert my.decode_json('"status"') == "status" and my.decode_json("true") is True and my.decode_json('{"a": 1}') == {"a": 1}
    assert my.adapt_json({"k": "v"}) == '{"k": "v"}' and my.adapt_timestamp("2026-12-07T12:00:00+08:00") == datetime(2026, 12, 7, 4, 0, 0)

def test_pymysql_state_errors_init_and_tls(monkeypatch):
    driver, captured = drv.PyMySQLDriver(), {}
    assert driver.is_closed(SimpleNamespace(open=True)) is False and driver.is_closed(SimpleNamespace(open=False)) is True
    fake_mysql_err = type("FakeMySQLError", (Exception,), {})
    fake_iface_err = type("FakeInterfaceError", (fake_mysql_err,), {})
    monkeypatch.setattr("fs.sql_adapter.driver.pymysql", SimpleNamespace(MySQLError=fake_mysql_err, InterfaceError=fake_iface_err))
    assert driver.is_unique_violation(fake_mysql_err(1062, "dup")) and driver.is_foreign_key_violation(fake_mysql_err(1452, "fk"))
    assert driver.is_duplicate_ddl_error(fake_mysql_err(1060, "col")) and driver.is_lock_nowait_error(fake_mysql_err(3572, "lock"))
    assert driver.is_write_rejected(fake_mysql_err(1062, "dup")) and not driver.is_write_rejected(fake_mysql_err(2006, "gone"))
    assert driver.is_connection_error(fake_mysql_err(2006, "gone")) and driver.is_connection_error(fake_iface_err(0, "closed"))
    class _FakeSSLContext:
        def __init__(self, cafile=None, capath=None):
            self.cafile, self.capath, self.check_hostname, self.verify_mode, self.cert_chain, self.ciphers = cafile, capath, False, None, None, None
        def load_cert_chain(self, certfile=None, keyfile=None, password=None): self.cert_chain = (certfile, keyfile, password)
        def set_ciphers(self, cipher): self.ciphers = cipher
    monkeypatch.setattr("fs.sql_adapter.driver._HAS_PYMYSQL", True)
    monkeypatch.setattr("fs.sql_adapter.driver.pymysql", SimpleNamespace(connect=lambda **kw: (captured.clear(), captured.update(kw), SimpleNamespace(open=True))[2]))
    driver.connect("mysql://u:p@127.0.0.1:3306/ogmem")
    assert captured["init_command"] == "SET time_zone = '+00:00', SESSION transaction_isolation = 'READ-COMMITTED'" and "TRANSACTION ISOLATION LEVEL" not in captured["init_command"]
    driver.connect("mysql://u:p@127.0.0.1:3306/ogmem?ssl_mode=required")
    assert isinstance(captured["ssl"], ssl.SSLContext) and bool(captured["ssl"]) is True and captured["ssl"].verify_mode == ssl.CERT_NONE and captured["ssl"].check_hostname is False and "ssl_capath" not in captured and "ssl_cipher" not in captured
    driver.connect("mysql://u:p@127.0.0.1:3306/ogmem?ssl_mode=disabled")
    assert captured["ssl_disabled"] is True and "ssl" not in captured
    monkeypatch.setattr("fs.sql_adapter.driver.ssl.create_default_context", lambda *, cafile=None, capath=None: _FakeSSLContext(cafile, capath))
    driver.connect("mysql://u:p@127.0.0.1:3306/ogmem?ssl_ca=/certs/ca.pem&ssl_capath=/certs/dir&ssl_cert=/certs/c.pem&ssl_key=/certs/k.pem&ssl_cipher=HIGH&ssl_verify_identity=1")
    ctx = captured["ssl"]
    assert (ctx.cafile, ctx.capath, ctx.cert_chain, ctx.ciphers) == ("/certs/ca.pem", "/certs/dir", ("/certs/c.pem", "/certs/k.pem", None), "HIGH")
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True and "ssl_capath" not in captured and "ssl_cipher" not in captured
    for bad in ("tls_version=TLSv1.3", "ssl_mode=preferred", "ssl_disabled=true&ssl_ca=/c.pem", "ssl_verify_cert=false&ssl_verify_identity=true", "ssl_key=/k.pem"):
        with pytest.raises(ValueError):
            driver.connect(f"mysql://u:p@127.0.0.1:3306/ogmem?{bad}")

def test_pymysql_deadline_connection_enforces_shared_absolute_budget(monkeypatch):
    clock, sock_timeouts, commits = [100.0], [], []
    class _FakeCur:
        def __init__(self, conn): self._conn = conn
        def execute(self, sql):
            self._conn._read_bytes(4)
            clock[0] += 0.2
            self._conn._read_bytes(4)
            clock[0] += 0.15
            return 1
        def close(self): pass
    class _FakeConn:
        def __init__(self, **kw):
            self.open = not kw.get("defer_connect", False)
            self._read_timeout, self._write_timeout = kw.get("read_timeout"), kw.get("write_timeout")
            self._sock = SimpleNamespace(settimeout=sock_timeouts.append, shutdown=lambda *_: None)
        def connect(self):
            self._read_bytes(4)
            clock[0] += 0.2
            self.open = True
        def _read_bytes(self, n): return b"x" * n
        def _write_bytes(self, data): return len(data)
        def cursor(self): return _FakeCur(self)
        def commit(self):
            clock[0] += 0.1
            commits.append("ok")
            return "committed"
        def close(self): self.open = False
    monkeypatch.setattr("fs.sql_adapter.driver.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("fs.sql_adapter.driver._HAS_PYMYSQL", True)
    monkeypatch.setattr("fs.sql_adapter.driver.pymysql", SimpleNamespace(connect=lambda **kw: _FakeConn(**kw)))
    with drv.PyMySQLDriver().deadline_connection("mysql://u:p@127.0.0.1:3306/ogmem", 100.6) as conn:
        assert sock_timeouts[0] == pytest.approx(0.6) and sock_timeouts[-1] == pytest.approx(0.4)
        cur = conn.cursor()
        assert cur.execute("SELECT 1") == 1 and sock_timeouts[-1] == pytest.approx(0.2)
        assert conn.commit() == "committed" and commits == ["ok"] and sock_timeouts[-1] == pytest.approx(0.05)
        with pytest.raises(TimeoutError, match="deadline elapsed"):
            cur.execute("SELECT 2")

def test_pymysql_is_idle_transaction_and_tls_downgrade_protection(monkeypatch):
    driver = drv.PyMySQLDriver()
    class _StaleConn:
        def __init__(self, live: int): self.server_status, self._live, self.ping_calls = 0, live, []
        def get_autocommit(self): return False
        def ping(self, reconnect=False):
            self.ping_calls.append(reconnect)
            self.server_status = self._live
    in_tx, idle = _StaleConn(0x0001), _StaleConn(0x0000)
    assert driver.is_idle_transaction(in_tx) is False and in_tx.ping_calls == [False]
    assert driver.is_idle_transaction(idle) is True and idle.ping_calls == [False]
    assert driver.is_idle_transaction(SimpleNamespace(server_status=0, get_autocommit=lambda: False)) is False
    auth_calls, caps = [], [0]
    class _FakeTLSConn:
        def __init__(self, **kw): self.open, self.server_capabilities, self._sock = not kw.get("defer_connect", False), 0, None
        def connect(self):
            self.server_capabilities = caps[0]
            self._request_authentication()
            self.open = True
        def _request_authentication(self): auth_calls.append("sent")
        def close(self): self.open = False
    monkeypatch.setattr("fs.sql_adapter.driver._HAS_PYMYSQL", True)
    monkeypatch.setattr("fs.sql_adapter.driver.pymysql", SimpleNamespace(connect=lambda **kw: _FakeTLSConn(**kw)))
    with pytest.raises(ssl.SSLError, match="refusing plaintext auth"):
        driver.connect("mysql://u:p@127.0.0.1:3306/ogmem?ssl_mode=required", defer_connect=False)
    assert auth_calls == []
    caps[0] = 0x0800
    assert driver.connect("mysql://u:p@127.0.0.1:3306/ogmem?ssl_mode=required", defer_connect=False).open is True and auth_calls == ["sent"]
    s1, s2 = socket.socketpair()
    try:
        class _PlainSockConn(_FakeTLSConn):
            def connect(self):
                self._sock = s1
                super().connect()
        monkeypatch.setattr("fs.sql_adapter.driver.pymysql", SimpleNamespace(connect=lambda **kw: _PlainSockConn(**kw)))
        with pytest.raises(ssl.SSLError, match="encrypted socket"):
            driver.connect("mysql://u:p@127.0.0.1:3306/ogmem?ssl_mode=required")
    finally:
        s1.close()
        s2.close()

def test_pymysql_deadline_dns_commit_close_and_gaierror(monkeypatch):
    release_dns, connect_calls = threading.Event(), []
    class _FakeSockConn:
        def __init__(self, **kw): self.open, self.host, self._sock = not kw.get("defer_connect", False), kw.get("host"), None
        def connect(self, sock=None):
            connect_calls.append((self.host, sock))
            self.open = True
        def commit(self): raise RuntimeError("lost connection before deadline")
        def close(self): self.open = False
    monkeypatch.setattr("fs.sql_adapter.driver._HAS_PYMYSQL", True)
    monkeypatch.setattr("fs.sql_adapter.driver.pymysql", SimpleNamespace(connect=lambda **kw: _FakeSockConn(**kw)))
    monkeypatch.setattr("fs.sql_adapter.driver.socket.getaddrinfo", lambda *a, **kw: (release_dns.wait(5.0), [])[1])
    try:
        t0 = time.monotonic()
        with pytest.raises(TimeoutError, match="deadline elapsed"):
            with drv.PyMySQLDriver().deadline_connection("mysql://u:p@slow.invalid:3306/ogmem", t0 + 0.08):
                pass
        assert time.monotonic() - t0 < 1.0 and connect_calls == []
    finally:
        release_dns.set()
    fake_sock = SimpleNamespace(close=lambda: None, settimeout=lambda *_: None, shutdown=lambda *_: None)
    monkeypatch.setattr("fs.sql_adapter.driver._connect_tcp_within_deadline", lambda h, p, d: fake_sock)
    with drv.PyMySQLDriver().deadline_connection("mysql://u:p@db.internal:3306/ogmem", time.monotonic() + 5.0) as conn:
        assert connect_calls == [("db.internal", fake_sock)]
        with pytest.raises(RuntimeError, match="lost connection") as exc_info:
            conn.commit()
        assert getattr(exc_info.value, "sql_commit_failed", False) is True
        conn._conn.close = lambda: (_ for _ in ()).throw(RuntimeError("Already closed"))
    fake_op_err, driver = type("FakeOpError", (Exception,), {}), drv.PyMySQLDriver()
    monkeypatch.undo()
    monkeypatch.setattr("fs.sql_adapter.driver._HAS_PYMYSQL", True)
    monkeypatch.setattr("fs.sql_adapter.driver.pymysql", SimpleNamespace(connect=lambda **kw: _FakeSockConn(**kw), MySQLError=fake_op_err, OperationalError=fake_op_err, InterfaceError=type("_I", (Exception,), {})))
    monkeypatch.setattr("fs.sql_adapter.driver.socket.getaddrinfo", lambda *a, **kw: (_ for _ in ()).throw(socket.gaierror("NXDOMAIN")))
    with pytest.raises(fake_op_err) as dns_exc:
        with driver.deadline_connection("mysql://u:p@missing.invalid:3306/ogmem", time.monotonic() + 2.0):
            pass
    assert driver.is_connection_error(dns_exc.value) and driver.is_connection_error(socket.gaierror("NXDOMAIN"))

def test_psycopg2_errors_connect_timeout_and_deadline_proxy(monkeypatch):
    driver, seen = drv.Psycopg2Driver(), []
    assert driver.is_unique_violation(SimpleNamespace(pgcode="23505")) and driver.is_foreign_key_violation(SimpleNamespace(pgcode="23503"))
    assert driver.is_duplicate_ddl_error(SimpleNamespace(pgcode="42710")) and driver.is_lock_nowait_error(SimpleNamespace(pgcode="55P03"))
    monkeypatch.setattr("fs.sql_adapter.driver._HAS_PSYCOPG2", True)
    monkeypatch.setattr("fs.sql_adapter.driver.psycopg2", SimpleNamespace(connect=lambda dsn, **kw: (seen.append(kw), SimpleNamespace(closed=0))[1]))
    driver.connect("host=127.0.0.1 dbname=ogmem", connect_timeout=0.5)
    driver.connect("host=127.0.0.1 dbname=ogmem", connect_timeout=2.1)
    assert [c["connect_timeout"] for c in seen] == [1, 3] and all(type(c["connect_timeout"]) is int for c in seen)
    for bad in (0, -1, True, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            driver.connect("host=127.0.0.1 dbname=ogmem", connect_timeout=bad)
    executed, polled, fail_commit = [], [], [False]
    class _FakeAsyncCur:
        def __init__(self, conn): self._conn, self._ready, self._last = conn, False, ""
        def execute(self, sql, vars=None):
            executed.append((sql, vars))
            self._ready, self._last, self._conn._pending = False, sql.strip().rstrip(";").upper(), self
        def fetchone(self):
            if not self._ready:
                raise RuntimeError("no results to fetch")
            return ("PostgreSQL 16.0",)
        def close(self): pass
    class _FakeAsyncConn:
        def __init__(self): self.async_, self.closed, self._pending, self._tx = 1, 0, None, 0
        def get_transaction_status(self): return self._tx
        def cursor(self, *a, **kw): return _FakeAsyncCur(self)
        def commit(self): raise RuntimeError("commit cannot be used in asynchronous mode")
        def rollback(self): raise RuntimeError("rollback cannot be used in asynchronous mode")
        def set_session(self, **_kw): raise RuntimeError("set_session cannot be used in asynchronous mode")
    fake_conn = _FakeAsyncConn()
    @contextmanager
    def _fake_dl(dsn, dl): yield fake_conn
    def _fake_wait(c, dl):
        polled.append(dl)
        if fail_commit[0] and executed[-1][0] == "COMMIT":
            raise TimeoutError("PostgreSQL operation deadline elapsed")
        if (cur := c._pending) is not None:
            cur._ready = True
            c._tx = 2 if cur._last == "BEGIN" else (0 if cur._last in {"COMMIT", "ROLLBACK"} else c._tx)
    monkeypatch.setattr("fs.sql_adapter.pool._deadline_connection", _fake_dl)
    monkeypatch.setattr("fs.sql_adapter.pool.wait_for_postgres", _fake_wait)
    with driver.deadline_connection("host=127.0.0.1 dbname=ogmem", time.monotonic() + 5.0) as conn:
        driver.set_read_committed(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT version()")
            assert cur.fetchone() == ("PostgreSQL 16.0",)
            cur.executemany("INSERT INTO t VALUES (%s)", [(1,), (2,)])
            cur.execute("SAVEPOINT s1")
            cur.execute("ROLLBACK TO SAVEPOINT s1")
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("INSERT INTO t VALUES (%s)", (3,))
            cur.execute("COMMIT;")
            cur.execute("INSERT INTO t VALUES (%s)", (4,))
        conn.rollback()
        fail_commit[0] = True
        with conn.cursor() as cur:
            cur.execute("INSERT INTO t VALUES (%s)", (5,))
        with pytest.raises(TimeoutError) as c_exc:
            conn.commit()
        assert getattr(c_exc.value, "sql_commit_failed", False) is True
    assert [sql for sql, _ in executed] == [
        "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL READ COMMITTED",
        "BEGIN", "SELECT version()", "INSERT INTO t VALUES (%s)", "INSERT INTO t VALUES (%s)",
        "SAVEPOINT s1", "ROLLBACK TO SAVEPOINT s1", "COMMIT",
        "BEGIN", "INSERT INTO t VALUES (%s)", "COMMIT;", "BEGIN", "INSERT INTO t VALUES (%s)", "ROLLBACK",
        "BEGIN", "INSERT INTO t VALUES (%s)", "COMMIT",
    ] and len(polled) == len(executed)
