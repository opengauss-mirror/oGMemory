"""Unit tests for Slice 9 MySQL adaptation of SQLTraceEventStore skill sedimentation lifecycle."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

from fs.sql_adapter import sql_trace_store as trace_module
from fs.sql_adapter.mysql_dialect import MySQLDialect
from fs.sql_adapter.sql_trace_store import SQLTraceEventStore


class _Cur:
    def __init__(self, rows=None, rowcount=0):
        self.executed: list[tuple[str, object]] = []
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        return self.rowcount

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        return self._rows.pop(0) if self._rows else ()


class _Conn:
    def __init__(self, cur):
        self.open, self._cur, self.commits, self.rollbacks = True, cur, 0, 0

    def cursor(self):
        return self._cur

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.open = False


def _make_store(monkeypatch, cur):
    monkeypatch.setattr(trace_module, "_HAS_PSYCOPG2", False)
    monkeypatch.setattr(trace_module, "psycopg2", None)
    monkeypatch.setattr(trace_module, "Json", None)
    monkeypatch.setattr("fs.sql_adapter.schema.ensure_schema", lambda *_a, **_kw: None)
    d = MySQLDialect()
    monkeypatch.setattr(d.driver, "is_available", lambda: True)
    conn = _Conn(cur)
    pool = SimpleNamespace(
        connection_string="mysql://u:p@127.0.0.1:3306/ogmem",
        sql_dialect=d,
        sql_driver=d.driver,
        get_connection=lambda *_a, **_kw: conn,
        return_connection=lambda _c: None,
        discard_connection=lambda _c: None,
    )
    return SQLTraceEventStore(pool=pool), conn


def test_mysql_claim_retry_cancel_reset_and_stage_without_psycopg2(monkeypatch):
    tx_now = datetime(2026, 12, 8, 5, 0, 0)
    u1, u2 = "ctx://a/traces/s1/turns/t1", "ctx://a/traces/s2/turns/t2"
    pub = {
        "capability_key": "cap.a",
        "evidence_uris": [u1],
        "example_evidence_keys": [{"example_id": "primary", "example_hash": "a" * 64, "evidence_uris": [u1]}],
    }
    cur = _Cur(
        rows=[
            # claim_skill_evidence: try_xact_lock, SELECT NOW(6), staged_row, active_lease, counts, ranked, lock, readback
            (10,),
            (tx_now,),
            None,
            (0,),
            (2, 2, 0),
            (("cand-1",), ("cand-2",)),
            (("cand-1",), ("cand-2",)),
            (
                (u1, "s1", '[{"event_type":"turn_end"}]', '{"summary":"s1"}', 1),
                (u2, "s2", None, '{"source_events":[{"k":1}],"staged_publication":{"v":1}}', 2),
            ),
            # stage_skill_publication (rowcount=0 proves FOR UPDATE immunity!)
            (("cand-1",),),
            # retry_skill_evidence (staged -> processing + increments staged_recovery_attempts)
            (("cand-1", 1, json.dumps({"staged_publication": pub, "staged_recovery_attempts": 1})),),
            # retry_skill_candidate (non-staged -> pending)
            ("cand-2", '{"summary":"s2"}'),
            # reset_stale_skill_publication: 1 of 2 URIs owned -> "lost"; then 1 of 1 owned -> "assessed"
            (("cand-1", 1, 1),),
            (("cand-1", 1, 1),),
            # release_cancelled_skill_evidence
            (("cand-1",),),
            # release_cancelled_skill_candidate (staged -> stays processing with lease_until = NOW(6))
            ("cand-1", json.dumps({"staged_publication": pub})),
            # release_unstaged_skill_evidence (no lease_until filter)
            (("cand-2",),),
        ],
        rowcount=0,
    )
    store, conn = _make_store(monkeypatch, cur)

    claimed = store.claim_skill_evidence(
        account_id="a", agent_id="ag", capability_key="cap.a", worker_id="w1",
        min_evidence_turns=1, min_distinct_sessions=1, max_evidence_turns=4, lease_seconds=60,
    )
    assert len(claimed) == 2
    assert claimed[0]["content"] == [{"event_type": "turn_end"}]
    assert claimed[1]["content"] == [{"k": 1}] and claimed[1]["staged_publication"] == {"v": 1}
    assert any("ogmem_xact_locks" in s for s, _ in cur.executed)
    assert any("SELECT NOW(6)" == s for s, _ in cur.executed)
    upd_claim_sql, upd_claim_params = next((s, p) for s, p in cur.executed if s.startswith("UPDATE skill_candidates SET state = 'processing'"))
    assert "NOW(6)" in upd_claim_sql and "updated_at = NOW(6)" in upd_claim_sql and tx_now not in upd_claim_params
    assert all("pg_try_advisory_xact_lock" not in s and "RETURNING" not in s and "BOOL_OR" not in s for s, _ in cur.executed)

    assert store.stage_skill_publication(account_id="a", uris=[u1], worker_id="w1", publication=pub) == 1
    assert any("JSON_SET(" in s and "::jsonb" not in s for s, _ in cur.executed)

    assert store.retry_skill_evidence(
        account_id="a", uris=[u1], worker_id="w1", max_attempts=5,
        backoff_base_seconds=5, backoff_cap_seconds=60, error="boom",
    ) == "processing"
    assert store.retry_skill_candidate(
        account_id="a", uri=u2, worker_id="w1", attempts=1, max_attempts=3,
        backoff_base_seconds=5, backoff_cap_seconds=60, error="err",
    ) == "pending"

    assert store.reset_stale_skill_publication(
        account_id="a", uris=[u1, u2], worker_id="w1", requeue_candidate=False,
        error="stale", max_attempts=3, backoff_base_seconds=5, backoff_cap_seconds=60,
    ) == "lost"
    assert store.reset_stale_skill_publication(
        account_id="a", uris=[u1], worker_id="w1", requeue_candidate=False,
        error="stale", max_attempts=3, backoff_base_seconds=5, backoff_cap_seconds=60,
    ) == "assessed"
    assert any("JSON_REMOVE(" in s for s, _ in cur.executed)

    assert store.release_cancelled_skill_evidence(account_id="a", uris=[u1], worker_id="w1") == 1
    assert store.release_cancelled_skill_candidate(account_id="a", uri=u1, worker_id="w1") is True
    assert store.release_unstaged_skill_evidence(account_id="a", uris=[u2], worker_id="w1") == 1
    assert conn.commits == 9


def test_mysql_ready_capabilities_counts_listings_and_pending_accounts(monkeypatch):
    ex_hash = "b" * 64
    u1 = "ctx://a/traces/s1/turns/t1"
    cur = _Cur(
        rows=[
            # list_ready_skill_capabilities
            (("ag", "cap.a", 2, 2),),
            # count_skill_distinct_sessions
            (3,),
            # count_skill_example_distinct_sessions (SELECT NOW(6) + non-empty + empty evidence_uris)
            (datetime(2026, 12, 8, 5, 0, 0),),
            (2,),
            (1,),
            # list_skill_candidates
            (("cap.a", "assessed", 2, 2, "sum", "why"),),
            # list_pending_skill_accounts: acct1 has work+nonterminal, acct2 empty -> deleted
            (("acct1",), ("acct2",)),
            ("acct1",),
            (1, 1),
            ("acct2",),
            (0, 0),
        ],
    )
    store, conn = _make_store(monkeypatch, cur)

    ready = store.list_ready_skill_capabilities(account_id="a", min_evidence_turns=1, min_distinct_sessions=1, limit=10)
    assert ready == [{"agent_id": "ag", "capability_key": "cap.a", "evidence_count": 2, "distinct_session_count": 2}]
    assert store.count_skill_distinct_sessions(account_id="a", skill_uri="ctx://a/s", evidence_uris=[u1], worker_id="w1") == 3
    ex_counts = store.count_skill_example_distinct_sessions(
        account_id="a", skill_uri="ctx://a/s", worker_id="w1",
        examples=[
            {"example_id": "primary", "example_hash": ex_hash, "evidence_uris": [u1]},
            {"example_id": "branch-1", "example_hash": ex_hash, "evidence_uris": []},
        ],
    )
    assert ex_counts == {f"primary:{ex_hash}": 2, f"branch-1:{ex_hash}": 1}
    assert any("1 = 0" in s for s, _ in cur.executed)

    listed = store.list_skill_candidates(account_id="a", agent_id="ag", state=None, limit=10)
    assert listed == [{
        "capability_key": "cap.a", "state": "accumulating", "evidence_count": 2,
        "distinct_session_count": 2, "summary": "sum", "reason": "why",
    }]

    pending = store.list_pending_skill_accounts(limit=10)
    assert pending == ["acct1"]
    assert any("DELETE FROM skill_work_accounts" in s for s, _ in cur.executed)
    assert any("UPDATE skill_work_accounts SET updated_at = NOW(6)" in s for s, _ in cur.executed)
    assert all("ANY(" not in s and "->>" not in s and "SET LOCAL" not in s for s, _ in cur.executed)
    assert conn.commits == 2
