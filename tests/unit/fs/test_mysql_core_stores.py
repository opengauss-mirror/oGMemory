"""Unit tests verifying MySQL/PyMySQL support across archive, model-usage, and artifact stores."""

from __future__ import annotations

import hashlib
import json
import time
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from core.models import RequestContext
from features.tool_result_externalization import store_sql as artifact_module
from features.tool_result_externalization.models import ArtifactMetadata
from features.tool_result_externalization.store_sql import SQLToolResultArtifactStore
from fs.sql_adapter import model_usage_store as usage_module
from fs.sql_adapter.model_usage_store import COUNTERS, SQLModelUsageStore
from fs.sql_adapter.mysql_dialect import MySQLDialect
from session import sql_archive_store as archive_module
from session.sql_archive_store import SQLSessionArchiveStore


class _RecordingCursor:
    def __init__(self, rows=None, rowcount=1, *, errors=None):
        self.executed, self.executemany_calls = [], []
        self._rows, self._errors, self.rowcount = list(rows or []), list(errors or []), rowcount

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if self._errors and (err := self._errors.pop(0)) is not None:
            raise err
        return self.rowcount

    def executemany(self, sql, params):
        self.executemany_calls.append((sql, list(params)))
        if self._errors and (err := self._errors.pop(0)) is not None:
            raise err
        return len(params)

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        return self._rows.pop(0) if self._rows else ()


class _FakeMySQLConn:
    def __init__(self, cursor, *, rollback_error=None):
        self.open, self._cursor, self._rollback_error = True, cursor, rollback_error
        self.commits = self.rollbacks = self.closed_count = 0

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1
        if self._rollback_error is not None:
            raise self._rollback_error

    def close(self):
        if not self.open:
            raise RuntimeError("Already closed")
        self.open = False
        self.closed_count += 1


def _ctx(account_id="acct1"):
    return RequestContext(account_id=account_id, user_id="u1", agent_id="ag1", session_id="s1", trace_id="t1")


def _make_mysql_pool(conn, dsn="mysql://root:pw@127.0.0.1:3306/ogmem_a"):
    dialect = MySQLDialect()

    @contextmanager
    def _deadline_conn(_deadline):
        yield conn

    return SimpleNamespace(
        connection_string=dsn,
        sql_dialect=dialect,
        sql_driver=dialect.driver,
        get_connection=lambda *_a, **_kw: conn,
        return_connection=lambda _c: None,
        discard_connection=lambda _c: None,
        deadline_connection=_deadline_conn,
        schema_connection=lambda: nullcontext(conn),
    )


def _sample_artifact(payload: str, artifact_id: str = "tr_0123456789abcdef") -> ArtifactMetadata:
    encoded = payload.encode("utf-8")
    return ArtifactMetadata(
        schema_version=2, artifact_id=artifact_id, account_id="acct1", session_id="s1",
        owner_user_id="u1", owner_agent_id="ag1", turn_id=None, source_message_id=None,
        tool_call_id="tc1", tool_name="bash", part_path="/stdout", occurrence_index=0,
        mime_type="text/plain", detected_type="text", serialization="raw_string",
        original_chars=len(payload), original_bytes=len(encoded),
        sha256=hashlib.sha256(encoded).hexdigest(), synopsis="syn",
        externalization_reason="single_result_threshold", identity_strength="strong",
        created_at="2026-12-08T01:02:03+00:00",
    )


def test_mysql_session_archive_store_without_psycopg2(monkeypatch):
    monkeypatch.setattr(archive_module, "_HAS_PSYCOPG2", False)
    monkeypatch.setattr(archive_module, "psycopg2", None)
    monkeypatch.setattr(archive_module, "Json", None)
    monkeypatch.setattr("fs.sql_adapter.schema.ensure_schema", lambda *_a, **_kw: None)
    d = MySQLDialect()
    monkeypatch.setattr(d.driver, "is_available", lambda: True)

    naive_dt = datetime(2026, 12, 8, 1, 2, 3)
    list_row = ("arc1", "s1", "abs1", "ov1", json.dumps([{"role": "user", "content": "hi"}]), json.dumps({"tag": "k"}), naive_dt)
    cur = _RecordingCursor(
        rows=[
            (list_row,),       # list_archives
            (list_row,),       # list_archives_since
            list_row,          # read_archive
            (list_row,),       # read_archive_by_id
            (1,),              # mark_archive_merged rowcount==0 fallback SELECT 1
        ],
        rowcount=1,
    )
    conn = _FakeMySQLConn(cur)
    pool = _make_mysql_pool(conn)
    store = SQLSessionArchiveStore(pool=pool)
    ctx = _ctx()

    res = store.write_archive("s1", "ov1", "abs1", [{"role": "user", "content": "hi"}], ctx, archive_id="arc1")
    assert res.success is True
    assert not any("SET LOCAL" in sql for sql, _ in cur.executed)
    assert "INSERT INTO session_archives" in cur.executed[0][0]
    assert isinstance(cur.executed[0][1][5], str) and isinstance(cur.executed[0][1][7], datetime) and cur.executed[0][1][7].tzinfo is None

    entries = store.list_archives("s1", ctx)
    assert len(entries) == 1 and entries[0].created_at == "2026-12-08 01:02:03+00:00"
    assert "->>" not in cur.executed[1][0] and "JSON_EXTRACT(metadata" in cur.executed[1][0]

    since_entries = store.list_archives_since(datetime(2026, 12, 8, 0, 0, 0, tzinfo=UTC), ctx)
    assert len(since_entries) == 1 and since_entries[0].messages == [{"role": "user", "content": "hi"}]
    assert cur.executed[2][1][1].tzinfo is None

    assert store.read_archive("s1", "arc1", ctx).created_at.endswith("+00:00")
    assert store.read_archive_by_id("arc1", ctx).archive_id == "arc1"

    # Unchanged MySQL UPDATE (rowcount==0) still succeeds when SELECT 1 confirms row exists.
    cur.rowcount = 0
    assert store.mark_archive_merged("s1", "arc1", ctx, merged_into="arc2") is True
    assert any("JSON_OBJECTAGG" in sql and "::jsonb" not in sql for sql, _ in cur.executed)
    assert any("SELECT 1 FROM session_archives" in sql for sql, _ in cur.executed)

    # Missing row returns False even on MySQL.
    assert store.mark_archive_merged("s1", "missing", ctx, merged_into="arc2") is False


def test_mysql_model_usage_store_ddl_lock_insert_deadline_and_rollup_metrics(monkeypatch):
    monkeypatch.setattr(usage_module, "psycopg2", None)
    monkeypatch.setattr(usage_module, "UniqueViolation", ())
    d = MySQLDialect()
    monkeypatch.setattr(d.driver, "is_available", lambda: True)

    # 1. First-start DDL acquires DB-scoped GET_LOCK, creates table, and releases lock.
    ddl_cur_a = _RecordingCursor(rows=[None, ("db_a",), (1,), None, (1,)])
    ddl_cur_b = _RecordingCursor(rows=[None, ("db_b",), (1,), None, (1,)])
    store_a = SQLModelUsageStore(_make_mysql_pool(_FakeMySQLConn(ddl_cur_a)))
    SQLModelUsageStore(_make_mysql_pool(_FakeMySQLConn(ddl_cur_b)))
    lock_a = next(p[0] for s, p in ddl_cur_a.executed if "GET_LOCK" in s)
    lock_b = next(p[0] for s, p in ddl_cur_b.executed if "GET_LOCK" in s)
    assert lock_a != lock_b and len(lock_a) <= 64
    assert any(
        "CREATE TABLE IF NOT EXISTS model_usage_events" in s
        and "owner_space VARCHAR(191)" in s
        and "DATETIME(6)" in s
        and "utf8mb4_0900_bin" in s
        for s, _ in ddl_cur_a.executed
    )
    assert any("RELEASE_LOCK" in s for s, _ in ddl_cur_a.executed)

    # 2. record_many on MySQL uses deadline_connection even when deadline=None (bounding connect/handshake,
    #    InnoDB lock wait, INSERT, and COMMIT within one 5s budget); fallback pools without deadline_connection
    #    still bound socket timeouts from initial SELECT through SET SESSION restore and _release() rollback.
    max_owner = "agent:" + "a" * 128  # 134 chars (max 128-char agent_id + prefix)
    ev = {
        "id": "ev-1", "model": "gpt-4o", "kind": "llm",
        "at": datetime(2026, 12, 8, 2, 0, 0, tzinfo=UTC),
        "allocations": {("acct1", max_owner): {"llm_calls": 1, "input_tokens": 12, "output_tokens": 3}},
    }

    dl_cur = _RecordingCursor()
    dl_conn = _FakeMySQLConn(dl_cur)
    seen_deadlines = []

    @contextmanager
    def _rec_deadline_conn(dl):
        seen_deadlines.append(dl)
        yield dl_conn

    store_a.pool = SimpleNamespace(
        connection_string="mysql://root:pw@127.0.0.1:3306/ogmem_a",
        sql_dialect=d,
        sql_driver=d.driver,
        deadline_connection=_rec_deadline_conn,
        get_connection=lambda: (_ for _ in ()).throw(AssertionError("get_connection must not be used")),
        return_connection=lambda _c: None,
    )
    t_before = time.monotonic()
    store_a.record(ev)
    store_a.record_many([ev], deadline=time.monotonic() + 10.0)
    assert len(seen_deadlines) == 2 and t_before < seen_deadlines[0] <= t_before + 6.0
    assert len(dl_cur.executemany_calls) == 2
    assert dl_cur.executemany_calls[0][1][0][2] == max_owner and len(max_owner) == 134
    assert dl_cur.executemany_calls[0][1][0][5].tzinfo is None
    assert dl_conn.commits == 2
    assert [p for s, p in dl_cur.executed if "SET SESSION innodb_lock_wait_timeout" in s] == [(5,), (5,)]
    assert not any(s in ("BEGIN", "COMMIT") for s, _ in dl_cur.executed)

    # Fallback pool without deadline_connection still bounds socket BEFORE SELECT through restore & rollback.
    events_log = []

    class _OrderedSock:
        def __init__(self, timeout=None):
            self.timeout = timeout

        def gettimeout(self):
            return self.timeout

        def settimeout(self, val):
            events_log.append(("sock_timeout", val))
            self.timeout = val

    class _OrderedCursor(_RecordingCursor):
        def execute(self, sql, params=None):
            events_log.append(("sql", sql, params))
            return super().execute(sql, params)

    class _OrderedConn(_FakeMySQLConn):
        def rollback(self):
            events_log.append(("rollback", self._sock.timeout))
            return super().rollback()

    ins_cur = _OrderedCursor(rows=[(50,)])
    ins_conn = _OrderedConn(ins_cur)
    ins_conn._read_timeout = None
    ins_conn._write_timeout = 30.0
    ins_conn._sock = _OrderedSock(None)
    store_a.pool = SimpleNamespace(
        connection_string="mysql://root:pw@127.0.0.1:3306/ogmem_a",
        sql_dialect=d, sql_driver=d.driver,
        get_connection=lambda: ins_conn, return_connection=lambda _c: None,
    )
    store_a.record(ev)
    assert ins_conn._read_timeout is None and ins_conn._write_timeout == 30.0 and ins_conn._sock.timeout is None
    first_sql_idx = next(i for i, e in enumerate(events_log) if e[0] == "sql")
    restore_sql_idx = max(i for i, e in enumerate(events_log) if e[0] == "sql" and "SET SESSION innodb_lock_wait_timeout" in e[1])
    first_restore_sock_idx = next(i for i, e in enumerate(events_log) if e == ("sock_timeout", None))
    rollback_entry = next(e for e in events_log if e[0] == "rollback")
    assert events_log[0][0] == "sock_timeout" and 0 < events_log[0][1] <= 5.0 and first_sql_idx > 0
    assert restore_sql_idx < first_restore_sock_idx
    assert rollback_entry[1] is not None and 0 < rollback_entry[1] <= 5.0

    # Restore failure closes dirty connection so leaked innodb_lock_wait_timeout never returns to pool.
    dirty_cur = _RecordingCursor(rows=[(50,)], errors=[None, None, None, TimeoutError("restore hung")])
    dirty_conn = _FakeMySQLConn(dirty_cur)
    store_a.pool = SimpleNamespace(
        connection_string="mysql://root:pw@127.0.0.1:3306/ogmem_a",
        sql_dialect=d, sql_driver=d.driver,
        get_connection=lambda: dirty_conn, return_connection=lambda _c: None,
    )
    store_a.record(ev)
    assert dirty_conn.closed_count == 1

    # 3. Duplicate key (errno 1062) is idempotent; socket/deadline TimeoutError does not retry.
    dup_cur = _RecordingCursor(errors=[None, Exception(1062, "Duplicate entry")])
    store_a.pool = _make_mysql_pool(_FakeMySQLConn(dup_cur))
    store_a.record(ev)

    sock_to_conn = _FakeMySQLConn(_RecordingCursor(rows=[(50,)], errors=[None, None, TimeoutError("timed out")]))
    store_a.pool = SimpleNamespace(
        connection_string="mysql://root:pw@127.0.0.1:3306/ogmem_a",
        sql_dialect=d, sql_driver=d.driver,
        get_connection=lambda: sock_to_conn, return_connection=lambda _c: None,
    )
    with pytest.raises(TimeoutError):
        store_a.record(ev)
    assert sock_to_conn.closed_count == 1

    timeout_attempts = []
    def _timeout_pool_conn(_deadline):
        timeout_attempts.append(1)
        raise TimeoutError("MySQL operation deadline elapsed")
    store_a.pool = SimpleNamespace(
        sql_dialect=d, sql_driver=d.driver,
        deadline_connection=_timeout_pool_conn, get_connection=lambda: None, return_connection=lambda _c: None,
    )
    with pytest.raises(TimeoutError):
        store_a.record(ev, deadline=time.monotonic() + 1.0)
    assert len(timeout_attempts) == 1

    # 4. Connection error closes safely without double-close crash on _release() and retries on a fresh connection.
    class _FakeConnDropError(Exception):
        pass
    drop_conn = _FakeMySQLConn(_RecordingCursor(rows=[(50,)], errors=[None, None, _FakeConnDropError(2006, "gone away")]), rollback_error=_FakeConnDropError(0, "Already closed"))
    retry_conn = _FakeMySQLConn(_RecordingCursor(rows=[(50,)]))
    conns = [drop_conn, retry_conn]
    monkeypatch.setattr(d.driver, "is_driver_error", lambda exc: isinstance(exc, _FakeConnDropError))
    store_a.pool = SimpleNamespace(
        connection_string="mysql://root:pw@127.0.0.1:3306/ogmem_a", sql_dialect=d, sql_driver=d.driver,
        get_connection=lambda: conns.pop(0), return_connection=lambda _c: None,
    )
    store_a.record(ev)
    assert drop_conn.closed_count == 1 and retry_conn.commits == 1

    # 5. metrics() runs a single atomic WITH ROLLUP + HAVING GROUPING(kind) = 0 query.
    today = datetime.now(UTC).date()
    counts = {k: 0 for k in COUNTERS} | {"llm_calls": 1, "input_tokens": 12, "output_tokens": 3}
    vals = tuple(counts[k] for k in COUNTERS)
    met_cur = _RecordingCursor(rows=[[(today, "gpt-4o", "llm", *vals), (None, "gpt-4o", "llm", *vals)]])
    store_a.pool = _make_mysql_pool(_FakeMySQLConn(met_cur))
    res = store_a.metrics(7, "acct1", owner_spaces=("user:u1", "user:u2"))
    assert len(met_cur.executed) == 1
    sql, params = met_cur.executed[0]
    assert "WITH ROLLUP" in sql and "HAVING GROUPING(kind) = 0" in sql and "GROUPING SETS" not in sql and "owner_space IN (%s, %s)" in sql
    assert params == ["acct1", "user:u1", "user:u2"]
    assert res["cumulative"]["llm"]["total_tokens"] == 15 and res["today"]["total"] == 15


def test_mysql_tool_result_artifact_store_without_psycopg2(monkeypatch):
    monkeypatch.setattr(artifact_module, "psycopg2", None)
    monkeypatch.setattr(artifact_module, "Json", None)
    monkeypatch.setattr("fs.sql_adapter.schema.ensure_schema", lambda *_a, **_kw: None)
    d = MySQLDialect()
    monkeypatch.setattr(d.driver, "is_available", lambda: True)

    payload = "你好世界🚀Hello"
    meta = _sample_artifact(payload)
    meta_json = json.dumps(meta.to_dict())
    cur = _RecordingCursor(
        rows=[
            (meta_json, payload),                                    # read_all
            (meta_json, payload.encode("utf-8")[1:18], len(payload.encode("utf-8"))),  # read_range
            ((meta.artifact_id, meta_json),),                        # list
        ],
        rowcount=1,
    )
    conn = _FakeMySQLConn(cur)
    store = SQLToolResultArtifactStore(pool=_make_mysql_pool(conn))
    ctx = _ctx()

    assert store.write(meta, payload, ctx) is False
    assert "INSERT INTO tool_result_artifacts" in cur.executed[0][0]
    write_params = cur.executed[0][1]
    assert json.loads(write_params["metadata"]) == meta.to_dict()
    assert isinstance(write_params["created_at"], datetime) and write_params["created_at"].tzinfo is None
    assert not any("SET LOCAL" in sql for sql, _ in cur.executed)

    got_meta, got_text = store.read_all(meta.artifact_id, "s1", ctx)
    assert got_meta.artifact_id == meta.artifact_id and got_text == payload

    sliced = store.read_range(meta.artifact_id, "s1", ctx, offset_bytes=1, length_bytes=10)
    assert "SUBSTRING(CONVERT(output_text USING binary), %s, %s)" in cur.executed[2][0] and "OCTET_LENGTH(output_text)" in cur.executed[2][0]
    assert sliced["actual_offset_bytes"] == 3 and sliced["content"].startswith("好世界")

    listed = store.list("s1", ctx, limit=10)
    assert len(listed["artifacts"]) == 1 and listed["artifacts"][0]["artifact_id"] == meta.artifact_id
    assert store.delete_session_artifacts("s1", ctx) == 1
