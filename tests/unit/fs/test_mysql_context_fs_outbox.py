"""Unit tests verifying MySQL SQL generation, locking, and ordered polling in SQLOutboxStore."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from commit import sql_outbox_store
from commit.sql_outbox_store import SQLOutboxStore
from core.models import ContextNode, OutboxEvent, RequestContext
from fs.sql_adapter.mysql_dialect import MySQLDialect
from fs.sql_adapter.sql_context_fs import SQLContextFS


class _RecordingCursor:
    def __init__(self, rows=None, rowcount=1): self.executed, self._rows, self.rowcount = [], list(rows or []), rowcount
    def __enter__(self): return self
    def __exit__(self, *_a): return False
    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        return self.rowcount
    def fetchone(self): return self._rows.pop(0) if self._rows else None
    def fetchall(self): return self._rows.pop(0) if self._rows else ()

class _FakeMySQLConn:
    def __init__(self, cursor): self.open, self._cursor, self.commits, self.rollbacks, self.closed_count = True, cursor, 0, 0, 0
    def cursor(self): return self._cursor
    def commit(self): self.commits += 1
    def rollback(self): self.rollbacks += 1
    def close(self): self.open, self.closed_count = False, self.closed_count + 1

def _make_mysql_fs(cursor):
    fs, conn = SQLContextFS.__new__(SQLContextFS), _FakeMySQLConn(cursor)
    fs._dialect, fs._sql_dialect, fs._connection_string, fs._shared_pool, fs.dreaming_enabled = MySQLDialect(), "mysql", "mysql://root:pw@127.0.0.1:3306/ogmem", None, False
    fs._get_connection, fs._return_connection, fs._discard_connection = (lambda *_a, **_kw: conn), (lambda _c: None), (lambda _c: None)
    return fs

def _make_mysql_outbox(cursor):
    from core.tenant_selection import TenantSelection

    store, conn = SQLOutboxStore.__new__(SQLOutboxStore), _FakeMySQLConn(cursor)
    store._dialect, store._sql_dialect, store._connection_string, store._shared_pool, store.supports_batch_claim = MySQLDialect(), "mysql", "mysql://root:pw@127.0.0.1:3306/ogmem", None, False
    store._get_connection, store._return_connection, store._discard_connection = (lambda *_a, **_kw: conn), (lambda _c: None), (lambda _c: None)
    store._tenant_selection = TenantSelection()
    store._per_tenant_cap = 4
    return store, conn


def test_mysql_context_fs_and_outbox_init_without_psycopg2(monkeypatch):
    ctx, uri = RequestContext("acct1", "u1", "a1", "s1", "t1"), "ctx://acct1/users/u1/memories/facts/f1"
    cur, cur2, cur3 = _RecordingCursor(), _RecordingCursor(rows=[()]), _RecordingCursor(rowcount=1)
    node = ContextNode(uri=uri, context_type="MEMORY", category="fact", level=2, owner_space="user:u1", abstract="abs", overview="ov", content="body", metadata={"version": 1})
    _make_mysql_fs(cur).write_node(node, ctx)
    _make_mysql_fs(cur2).read_nodes([uri], ctx)
    _make_mysql_fs(cur3).archive_node(uri, ctx)
    sqls = [sql for sql, _ in cur.executed]
    assert not any("SET LOCAL" in s for s in sqls) and any("ON DUPLICATE KEY UPDATE" in s for s in sqls) and "uri IN (%s)" in cur2.executed[0][0] and "ANY(" not in cur2.executed[0][0] and "JSON_SET(" in cur3.executed[0][0] and "::jsonb" not in cur3.executed[0][0]
    monkeypatch.setattr(sql_outbox_store, "_HAS_PSYCOPG2", False)
    monkeypatch.setattr(sql_outbox_store, "psycopg2", None)
    monkeypatch.setattr(sql_outbox_store, "Json", None)
    d = MySQLDialect()
    monkeypatch.setattr(d.driver, "is_available", lambda: True)
    conn = _FakeMySQLConn(_RecordingCursor(rows=[("8.0.46",), (1,), (1,)]))
    pool = SimpleNamespace(connection_string="mysql://u:p@127.0.0.1:3306/ogmem", sql_dialect=d, sql_driver=d.driver, get_connection=lambda *_a, **_kw: conn, return_connection=lambda _c: None, discard_connection=lambda _c: None)
    monkeypatch.setattr("fs.sql_adapter.schema.ensure_schema", lambda *_a, **_kw: None)
    store = SQLOutboxStore(pool=pool)
    assert store.supports_batch_claim is False and store.enforces_predecessor_order is True
    with pytest.raises(NotImplementedError, match="LISTEN/NOTIFY"):
        store.open_listener_connection()


def test_mysql_outbox_queries_try_acquire_mark_done_and_unchanged_claim():
    naive_now = datetime(2026, 12, 8, 1, 0, 0)
    cur = _RecordingCursor(rows=[(), (2, 1, 0), (12.5,), ()])
    store, _ = _make_mysql_outbox(cur)
    assert store.list_pending("acct1") == [] and "DATE_SUB(NOW(6), INTERVAL 5 MINUTE)" in cur.executed[0][0] and "INTERVAL '5 minutes'" not in cur.executed[0][0]
    assert store.count_unfinished("acct1", exclude_event_types=["PROJECT_GRAPH"]) == {"pending": 2, "processing": 1, "failed": 0, "total": 3} and "FILTER" not in cur.executed[1][0] and "NOT IN (%s)" in cur.executed[1][0]
    assert store.future_pending_delay(["acct1"], exclude_event_types=["PROJECT_GRAPH"]) == 12.5 and "TIMESTAMPDIFF(MICROSECOND, NOW(6), MIN(candidate.next_retry_at))" in cur.executed[2][0]
    assert store.list_pending_events([("ctx://acct1/u/1", "e1")]) == [] and "(requested.uri, requested.event_id) IN ((%s, %s))" in cur.executed[3][0] and "NULLS LAST" not in cur.executed[3][0]
    cur_acq = _RecordingCursor(rows=[("e1",), ("w1", naive_now)], rowcount=1)
    store_acq, _ = _make_mysql_outbox(cur_acq)
    ev = OutboxEvent(event_id="e1", event_type="UPSERT_CONTEXT", uri="ctx://acct1/spaces/ops/memories/pool", payload={"records": [], "content_rev": 3}, status="PENDING", created_at=datetime.now(UTC).isoformat())
    assert store_acq.try_acquire(ev, ev.uri, "w1") is True and ev._outbox_claim == ("w1", naive_now) and "FOR UPDATE OF candidate" in cur_acq.executed[0][0] and "earlier.seq < candidate.seq" in cur_acq.executed[0][0] and "RETURNING" not in cur_acq.executed[1][0] and "locked_at = NOW(6)" in cur_acq.executed[1][0]
    cur_blocked = _RecordingCursor(rows=[None], rowcount=0)
    assert _make_mysql_outbox(cur_blocked)[0].try_acquire(ev, ev.uri, "w2") is False and len(cur_blocked.executed) == 1 and "NOT EXISTS" in cur_blocked.executed[0][0]
    cur_unchanged = _RecordingCursor(rows=[(1,), (1,)], rowcount=0)
    store_unchanged, _ = _make_mysql_outbox(cur_unchanged)
    store_unchanged.mark_processing(ev, ev.uri)
    store_unchanged.save_payload(ev)
    assert any("SELECT 1 FROM outbox_events" in s for s, _ in cur_unchanged.executed)
    cur_done = _RecordingCursor(rows=[("acct1",)], rowcount=1)
    store_done, _ = _make_mysql_outbox(cur_done)
    store_done.mark_done(ev, ev.uri)
    assert ev.status == "DONE" and "RETURNING" not in cur_done.executed[0][0] and "JSON_OBJECT" in cur_done.executed[0][0] and "JSON_SET(" in cur_done.executed[-1][0] and "account_id = %s AND uri = %s" in cur_done.executed[-1][0] and "set_config" not in cur_done.executed[-1][0] and json.loads(store_done._json({"ok": True})) == {"ok": True}


def test_mysql_outbox_claim_batch_uses_db_scoped_session_lock_and_releases_after_commit():
    naive_ts = datetime(2026, 12, 8, 1, 0, 0)
    claimed_row = ("e2", "UPSERT_CONTEXT", "ctx://acct1/users/u1/memories/facts/f2", json.dumps({"records": []}), "PROCESSING", 0, naive_ts, None, 2, "w1", naive_ts)
    ready_rows = (("e1", "ctx://acct1/users/u1/memories/facts/f1", "acct1"),
                  ("e2", "ctx://acct1/users/u1/memories/facts/f2", "acct1"))
    cur = _RecordingCursor(rows=[("db_a",), ready_rows, (0,), (1,), (1,), claimed_row, (), (1,)], rowcount=1)
    store, conn = _make_mysql_outbox(cur)
    claimed = store.claim_batch("w1", limit=10, timeout_seconds=60)
    assert len(claimed) == 1 and claimed[0][1].event_id == "e2" and claimed[0][1].created_at.endswith("+00:00")
    sqls = [s for s, _ in cur.executed]
    assert sqls[0] == "SELECT DATABASE()" and "LIMIT 1 FOR UPDATE OF candidate SKIP LOCKED" in sqls[4]
    assert any("SELECT GET_LOCK(%s, 0)" in s for s in sqls) and any("SELECT RELEASE_LOCK(%s)" in s for s in sqls)
    assert all("pg_try_advisory" not in s and "ogmem_xact_locks" not in s for s in sqls) and conn.commits == 1 and conn.rollbacks == 1
    k1 = f"ogmem:{sql_outbox_store._uri_processing_lock_key('ctx://acct1/users/u1/memories/facts/f1', db_name='db_a')}"
    k2 = f"ogmem:{sql_outbox_store._uri_processing_lock_key('ctx://acct1/users/u1/memories/facts/f2', db_name='db_a')}"
    assert [p[0] for s, p in cur.executed if s == "SELECT GET_LOCK(%s, 0)"] == [k1, k2]


def test_mysql_outbox_retry_failed_and_db_scoped_processing_lock(monkeypatch):
    naive_ts = datetime(2026, 12, 8, 1, 5, 0)
    cur = _RecordingCursor(rows=[("e-fail", "UPSERT_CONTEXT", "ctx://acct1/u/1", '{"k": 1}', "PENDING", 0, naive_ts, None)], rowcount=1)
    store, _ = _make_mysql_outbox(cur)
    ev = OutboxEvent("e-fail", "UPSERT_CONTEXT", "ctx://acct1/u/1", {"k": 1, "failure_reason": "err"}, "FAILED", 3)
    retried = store.retry_failed("acct1", ev)
    assert retried is not None and retried.status == "PENDING" and retried.payload == {"k": 1} and "RETURNING" not in cur.executed[0][0]

    lock_cur_a, lock_cur_b = _RecordingCursor(rows=[("db_a",), (1,), (1,)]), _RecordingCursor(rows=[("db_b",), (1,), (1,)])
    lock_conns = [_FakeMySQLConn(lock_cur_a), _FakeMySQLConn(lock_cur_b)]
    monkeypatch.setattr(store.sql_driver, "connect", lambda dsn, **kw: lock_conns.pop(0))
    with store.processing_lock("ctx://acct1/u/1", timeout_seconds=1.0):
        assert lock_cur_a.executed[0][0] == "SELECT DATABASE()" and lock_cur_a.executed[1][0] == "SELECT GET_LOCK(%s, 0)"
    with store.processing_lock("ctx://acct1/u/1", timeout_seconds=1.0):
        pass
    assert lock_cur_a.executed[-1][0] == "SELECT RELEASE_LOCK(%s)" and lock_cur_a.executed[1][1] != lock_cur_b.executed[1][1]
    assert lock_cur_a.executed[1][1] == (f"ogmem:{sql_outbox_store._uri_processing_lock_key('ctx://acct1/u/1', db_name='db_a')}",)

    future_naive = (datetime.now(UTC) + timedelta(minutes=5)).replace(tzinfo=None)
    _, decoded = store._row_to_event(("e-fut", "EXTRACT_AGENT_MEMORY", "ctx://acct1/u/1", "{}", "PENDING", 0, naive_ts, future_naive))
    assert decoded.next_retry_at.endswith("+00:00") and datetime.fromisoformat(decoded.next_retry_at) > datetime.now(UTC)


def test_mysql_polling_ordered_drain_and_disabled_dreaming_regressions(monkeypatch):
    from index.index_record_builder import build_index_records
    from index.outbox_worker import OutboxWorker
    from providers.embedder.mock_embedder import MockEmbedder
    from providers.vector_index.in_memory_index import InMemoryVectorIndex

    uri = "ctx://acct1/users/u1/memories/facts/recreated"
    node = ContextNode(uri=uri, context_type="MEMORY", category="fact", level=2, owner_space="user:u1", content="fresh body", abstract="fresh abs", overview="fresh ov")
    recreated_records = build_index_records(node)
    del_ev = SQLOutboxStore.build_delete_event(uri)
    ups_payload = {"records": [{"id": r.id, "uri": r.uri, "level": r.level, "text": r.text, "filters": r.filters} for r in recreated_records]}
    upsert_ev = OutboxEvent(event_id="evt-upsert-recreated", event_type="UPSERT_CONTEXT", uri=uri, status="PENDING", payload=ups_payload)
    def _row(seq, eid, etype, payload, *, retry_count=0, next_retry_at=None, acct="acct1", u=uri):
        return {"seq": seq, "event_id": eid, "event_type": etype, "uri": u, "account_id": acct, "payload": json.dumps(payload), "status": "PENDING", "retry_count": retry_count, "created_at": datetime(2026, 12, 8, 1, 0, seq), "next_retry_at": next_retry_at, "worker_id": None, "locked_at": None}
    rows = [_row(1, del_ev.event_id, del_ev.event_type, del_ev.payload, retry_count=1, next_retry_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=30)), _row(2, upsert_ev.event_id, upsert_ev.event_type, upsert_ev.payload)]

    class _SimCursor:
        def __init__(self): self._one, self._all, self.rowcount = None, (), 0
        def __enter__(self): return self
        def __exit__(self, *_a): return False
        def _has_predecessor(self, cand):
            return any(e["account_id"] == cand["account_id"] and e["uri"] == cand["uri"] and e["seq"] < cand["seq"] and e["status"] in ("PENDING", "PROCESSING") and (e["event_type"] not in ("PROJECT_GRAPH", "DREAM_MEMORY") or cand["event_type"] == e["event_type"]) for e in rows)
        def _to_tuple(self, r):
            return (r["event_id"], r["event_type"], r["uri"], r["payload"], r["status"], r["retry_count"], r["created_at"], r["next_retry_at"])
        def execute(self, sql, params=None):
            now, s = datetime.now(UTC).replace(tzinfo=None), " ".join(sql.split())
            def _find(eid, u=None): return next((r for r in rows if r["event_id"] == eid and (u is None or r["uri"] == u)), None)
            if s == "SELECT DATABASE()":
                self._one = ("ogmem_sim",)
            elif s.startswith(("SELECT GET_LOCK", "SELECT RELEASE_LOCK")) or s == "SELECT 1":
                self._one = (1,)
            elif s.startswith("SELECT COALESCE(MAX(seq), 0) FROM outbox_events"):
                accts = set(params or ())
                self._one = (max((r["seq"] for r in rows if not accts or r["account_id"] in accts), default=0),)
            elif s.startswith("SELECT COALESCE(SUM(CASE WHEN status = 'PENDING'"):
                acct, excl = params[0], set(params[1:])
                m = [r for r in rows if r["account_id"] == acct and r["status"] in ("PENDING", "PROCESSING", "FAILED") and r["event_type"] not in excl]
                self._one = (sum(r["status"] == "PENDING" for r in m), sum(r["status"] == "PROCESSING" for r in m), sum(r["status"] == "FAILED" for r in m))
            elif s.startswith("SELECT candidate.event_id, candidate.event_type") and "EXISTS ( SELECT 1 FROM outbox_events AS requested" in s:
                pairs = {(params[i], params[i + 1]) for i in range(0, len(params), 2)}
                reqs = [r for r in rows if (r["uri"], r["event_id"]) in pairs]
                self._all = tuple(self._to_tuple(c) for c in sorted(rows, key=lambda x: x["seq"]) if c["status"] in ("PENDING", "PROCESSING") and any(req["account_id"] == c["account_id"] and req["uri"] == c["uri"] and (c["event_id"] == req["event_id"] or c["seq"] < req["seq"]) for req in reqs))
            elif s.startswith("SELECT candidate.event_id, candidate.event_type"):
                import re

                assert "NOT EXISTS" in s and "earlier.seq < candidate.seq" in s and "'DREAM_MEMORY'" in s
                max_seq = params[1] if "candidate.seq <= %s" in s else None
                param_index = 2 if max_seq is not None else 1
                exclusions = {}
                for column in ("event_type", "event_id"):
                    clause = re.search(rf"candidate\.{column} NOT IN \(([^)]+)\)", s)
                    count = clause[1].count("%s") if clause else 0
                    exclusions[column] = set(params[param_index:param_index + count])
                    param_index += count
                ready = (self._to_tuple(r) for r in sorted(rows, key=lambda x: x["seq"])
                         if r["account_id"] == params[0] and (max_seq is None or r["seq"] <= max_seq)
                         and r["status"] == "PENDING" and (r["next_retry_at"] is None or r["next_retry_at"] <= now)
                         and all(r[column] not in values for column, values in exclusions.items())
                         and not self._has_predecessor(r))
                self._all = tuple(ready)[:params[-1]] if s.endswith("LIMIT %s") else tuple(ready)
            elif s.startswith("SELECT candidate.event_id FROM outbox_events AS candidate"):
                assert "NOT EXISTS" in s and "FOR UPDATE OF candidate" in s and "'DREAM_MEMORY'" in s
                cand = _find(params[0], params[1])
                self._one = (params[0],) if (cand and cand["status"] == "PENDING" and (cand["next_retry_at"] is None or cand["next_retry_at"] <= now) and not self._has_predecessor(cand)) else None
            elif s.startswith("UPDATE outbox_events SET status = 'PROCESSING'"):
                cand = _find(params[1], params[2])
                cand["status"], cand["worker_id"], cand["locked_at"], self.rowcount = "PROCESSING", params[0], now, 1
            elif s.startswith("SELECT worker_id, locked_at FROM outbox_events"):
                cand = _find(params[0], params[1])
                self._one = (cand["worker_id"], cand["locked_at"])
            elif s.startswith("SELECT 1 FROM outbox_events WHERE event_id = %s AND uri = %s AND status <> 'CANCELLED'"):
                cand = _find(params[0], params[1])
                self._one = (1,) if (cand and cand["status"] != "CANCELLED") else None
            elif s.startswith("SELECT status, worker_id, locked_at FROM outbox_events"):
                cand = _find(params[0], params[1])
                self._one = (cand["status"], cand["worker_id"], cand["locked_at"]) if cand else None
            elif s.startswith("UPDATE outbox_events SET status = 'DONE'"):
                cand = _find(params[0], params[1])
                cand["status"], cand["worker_id"], cand["locked_at"], self.rowcount = "DONE", None, None, 1
            elif s.startswith("UPDATE outbox_events SET status = 'FAILED'"):
                cand = _find(params[1])
                cand["status"], cand["payload"], self.rowcount = "FAILED", params[0], 1
            return self.rowcount
        def fetchone(self): return self._one
        def fetchall(self): return self._all

    store, _ = _make_mysql_outbox(_SimCursor())
    monkeypatch.setattr(store.sql_driver, "connect", lambda dsn, **kw: _FakeMySQLConn(_SimCursor()))
    index = InMemoryVectorIndex(dimension=16)
    worker = OutboxWorker(index, MockEmbedder(16))

    assert store.list_pending("acct1") == []
    with store.claim_processing_event(upsert_ev, uri, "w-poll") as claimed:
        assert claimed is False
    stats_waiting = worker.run_once(store, ["acct1"], "w-poll", pending_events=[(uri, del_ev), (uri, upsert_ev)])
    assert stats_waiting["succeeded"] == 0 and stats_waiting["deferred"] is True and stats_waiting["pending"] == 2 and index._records == {}

    rows[0]["next_retry_at"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    stats_both = worker.run_once(store, ["acct1"], "w-poll")
    assert stats_both["succeeded"] == 2 and rows[0]["status"] == "DONE" and rows[1]["status"] == "DONE" and {r.id for r in recreated_records}.issubset(set(index._records))

    del2, ups2 = SQLOutboxStore.build_delete_event(uri), OutboxEvent(event_id="evt-upsert-recreated-2", event_type="UPSERT_CONTEXT", uri=uri, payload=ups_payload, status="PENDING")
    rows.extend([_row(3, del2.event_id, del2.event_type, del2.payload), _row(4, ups2.event_id, ups2.event_type, ups2.payload)])
    stats_targeted = worker.run_once(store, ["acct1"], "w-poll", pending_events=[(uri, del2), (uri, ups2)])
    assert stats_targeted["succeeded"] == 2 and "deferred" not in stats_targeted and {r.id for r in recreated_records}.issubset(set(index._records))

    del_after_dream = SQLOutboxStore.build_delete_event(uri)
    dream_row, del_row = _row(5, "evt-dream-leftover", "DREAM_MEMORY", {"version": 1}), _row(6, del_after_dream.event_id, del_after_dream.event_type, del_after_dream.payload)
    rows.extend([dream_row, del_row])
    stats_after_disable = worker.run_once(store, ["acct1"], "w-poll")
    assert stats_after_disable["succeeded"] == 1 and dream_row["status"] == "PENDING" and del_row["status"] == "DONE" and not any(r.id in index._records for r in recreated_records)

    dlq_row, ups_dlq_row = _row(7, "evt-dlq-pre", "DELETE_CONTEXT", del_ev.payload, retry_count=worker._config.max_retry), _row(8, "evt-ups-after-dlq", "UPSERT_CONTEXT", ups_payload)
    rows.extend([dlq_row, ups_dlq_row])
    stats_dlq = worker.run_once(store, ["acct1"], "w-poll")
    assert stats_dlq["moved_to_dlq"] == 1 and stats_dlq["succeeded"] == 1 and "deferred" not in stats_dlq and dlq_row["status"] == "FAILED" and ups_dlq_row["status"] == "DONE"

    rows.append(_row(9, "evt-stream-0", "UPSERT_CONTEXT", ups_payload))
    orig_mark_done, added = store.mark_done, [0]
    def _enqueue_on_done(ev, node_uri):
        orig_mark_done(ev, node_uri)
        added[0] += 1
        rows.append(_row(9 + added[0], f"evt-stream-{added[0]}", "UPSERT_CONTEXT", ups_payload))
    monkeypatch.setattr(store, "mark_done", _enqueue_on_done)
    stats_stream = worker.run_once(store, ["acct1"], "w-poll")
    monkeypatch.setattr(store, "mark_done", orig_mark_done)
    assert stats_stream["succeeded"] == 1 and stats_stream["deferred"] is True and stats_stream["pending"] == 1 and added[0] == 1
    rows[:] = [
        *(_row(11 + i, f"a1-{i}", "DELETE_CONTEXT", {"ids_to_delete": []}, acct="acct1", u=f"ctx://acct1/u/{i}") for i in range(17)),
        _row(28, "a2-0", "DELETE_CONTEXT", {"ids_to_delete": []}, acct="acct2", u="ctx://acct2/u/0"),
        _row(29, "a3-0", "DELETE_CONTEXT", {"ids_to_delete": []}, acct="acct3", u="ctx://acct3/u/0"),
    ]
    seen_order = []
    def _record_done(ev, node_uri):
        seen_order.append(ev.event_id)
        orig_mark_done(ev, node_uri)
    monkeypatch.setattr(store, "mark_done", _record_done)
    s_all = worker.run_once(store, ["acct1", "acct2", "acct3"], "w-fair")
    monkeypatch.setattr(store, "mark_done", orig_mark_done)
    assert s_all["succeeded"] == 19 and "deferred" not in s_all and seen_order[:5] == ["a1-0", "a2-0", "a3-0", "a1-1", "a1-2"] and all(r["status"] == "DONE" for r in rows)
