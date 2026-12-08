"""Unit tests for Slice 8 MySQL adaptation of SQLTraceEventStore (events, turns, and core leases)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from core.models import RequestContext
from fs.sql_adapter import sql_trace_store as trace_module
from fs.sql_adapter.mysql_dialect import MySQLDialect
from fs.sql_adapter.sql_trace_store import SQLTraceEventStore


class _RecordingCursor:
    def __init__(self, rows=None, rowcount=1):
        self.executed, self.executemany_calls = [], []
        self._rows, self.rowcount = list(rows or []), rowcount

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        return self.rowcount

    def executemany(self, sql, params):
        self.executemany_calls.append((sql, list(params)))
        return len(params)

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        return self._rows.pop(0) if self._rows else ()


class _FakeMySQLConn:
    def __init__(self, cursor):
        self.open, self._cursor, self.commits, self.rollbacks = True, cursor, 0, 0

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.open = False


def _make_mysql_trace_store(monkeypatch, cursor):
    monkeypatch.setattr(trace_module, "_HAS_PSYCOPG2", False)
    monkeypatch.setattr(trace_module, "psycopg2", None)
    monkeypatch.setattr(trace_module, "Json", None)
    monkeypatch.setattr("fs.sql_adapter.schema.ensure_schema", lambda *_a, **_kw: None)
    d = MySQLDialect()
    monkeypatch.setattr(d.driver, "is_available", lambda: True)
    conn = _FakeMySQLConn(cursor)
    pool = SimpleNamespace(
        connection_string="mysql://u:p@127.0.0.1:3306/ogmem",
        sql_dialect=d,
        sql_driver=d.driver,
        get_connection=lambda *_a, **_kw: conn,
        return_connection=lambda _c: None,
        discard_connection=lambda _c: None,
    )
    return SQLTraceEventStore(pool=pool), conn


def test_mysql_trace_insert_finalize_and_event_page_without_psycopg2(monkeypatch):
    t1 = datetime(2026, 12, 8, 1, 0, 0)
    t2 = datetime(2026, 12, 8, 1, 0, 5)
    ev_row = ("evt-1", "ctx://acct1/traces/s1/events/evt-1", "acct1", "user:u1", "ag1", "s1", "turn_end", 10, t2, '{"event_type": "turn_end"}', "done", "done")
    cur = _RecordingCursor(
        rows=[
            ev_row,                                                                          # insert_trace_event SELECT
            (t2, ""),                                                                        # finalize_session stop_row
            (None,),                                                                         # prev_stop_index
            (2, t1, t2),                                                                     # _fetch_turn_events COUNT/MIN/MAX
            ((10, "turn_end", t2, '{"event_type":"turn_end","assistant_message":"ok"}', "ok"),
             (9, "UserPromptSubmit", t1, '{"event_type":"user_message","prompt":"hi"}', "hi")),  # suffix DESC
            ("ctx://acct1/traces/s1/turns/t1",),                                             # upsert_trace_session SELECT uri
            None,                                                                            # page initial check -> miss
            ('[{"event_type":"user_message","write_batch_id":"b1"}]', "user:u1", "ag1", "s1", 10, 0, 5),  # FOR UPDATE content_row (mismatch triggers fallback)
            None,                                                                            # page recheck -> miss
            (('{"event_type":"user_message","write_batch_id":"b1"}', 1),),                   # final page SELECT
        ],
        rowcount=1,
    )
    store, conn = _make_mysql_trace_store(monkeypatch, cur)

    ins = store.insert(
        event_id="evt-1", account_id="acct1", owner_space="user:u1", agent_id="ag1",
        session_id="s1", hook_type="turn_end", content={"event_type": "turn_end"},
        event_time=datetime(2026, 12, 8, 1, 0, 5, tzinfo=UTC),
    )
    assert ins["ok"] is True and ins["inserted"] is True and ins["event_index"] == 10
    assert not any("SET LOCAL" in s for s, _ in cur.executed)
    assert cur.executed[0][1][7].tzinfo is None and isinstance(cur.executed[0][1][8], str)

    fin = store.finalize_session(
        account_id="acct1", owner_space="user:u1", agent_id="ag1", session_id="s1", stop_event_index=10
    )
    assert fin["ok"] is True and fin["event_count"] == 2 and fin["stored_event_count"] == 2
    assert any("JSON_EXTRACT(content" in s and "->>" not in s for s, _ in cur.executed)
    assert any("ROW_NUMBER() OVER (ORDER BY event_index)" in s for s, _ in cur.executed)

    page = store.read_skill_trace_event_page(
        account_id="acct1", evidence_uri=fin["uri"], after_ordinal=0, limit=10
    )
    assert len(page["events"]) == 1 and page["events"][0]["event"]["write_batch_id"] == "b1" and page["done"] is True
    assert len(cur.executemany_calls) == 1 and "INSERT INTO trace_session_events" in cur.executemany_calls[0][0]
    assert conn.commits == 3


def test_mysql_trace_claim_checkpoint_renew_assess_reject_terminal_and_slice9_guards(monkeypatch):
    cur = _RecordingCursor(
        rows=[
            (("cand-1",),),  # claim_skill_candidates SELECT FOR UPDATE OF c SKIP LOCKED
            (("turn-1", "ctx://acct1/traces/s1/turns/turn-1", "acct1", "user:u1", "ag1", "s1", '{"event_count": 2}', 1, '{"k": 1}'),),
            ("user:u1", "ag1"),                                       # dreaming_trace_is_visible
            (("cand-1",),),                                           # save_skill_compaction_checkpoint lock
            (("cand-1",),),                                           # renew_skill_leases lock
            ("cand-1", '{"keep": 1, "extra": null}'),                 # mark_skill_assessed SELECT FOR UPDATE OF c
            (("cand-1", '{"staged_publication": {"example_evidence_keys": [{"example_id": "ex1", "example_hash": "h1", "evidence_uris": ["ctx://acct1/traces/s1/turns/turn-1"]}]}}', "ctx://acct1/traces/s1/turns/turn-1", "s1"),),  # mark_skill_terminal single-lock SELECT
            (3,),                                                     # count_skill_work_accounts
        ],
        rowcount=0,  # rowcount=0 proves MySQL FOR UPDATE paths don't misreport unchanged updates!
    )
    store, _ = _make_mysql_trace_store(monkeypatch, cur)
    uri = "ctx://acct1/traces/s1/turns/turn-1"

    store.enqueue_skill_candidate_from_trace(
        account_id="acct1", agent_id="ag1", session_id="s1", turn_id="turn-1", trace_uri=uri
    )
    claimed = store.claim_skill_candidates(account_id="acct1", worker_id="w1", limit=5, lease_seconds=60)
    assert len(claimed) == 1 and claimed[0]["metadata"] == {"event_count": 2} and claimed[0]["assessment"] == {"k": 1}
    assert any("FOR UPDATE OF c SKIP LOCKED" in s and "RETURNING" not in s for s, _ in cur.executed)

    ctx = RequestContext(account_id="acct1", user_id="u1", agent_id="ag1", session_id="s1", trace_id="t1")
    assert store.dreaming_trace_is_visible(uri, ctx) is True
    assert store.save_skill_compaction_checkpoint(account_id="acct1", uri=uri, worker_id="w1", checkpoint={"cursor": 5}, lease_seconds=60) is True
    assert any("JSON_SET(" in s and "::jsonb" not in s for s, _ in cur.executed)
    assert store.renew_skill_leases(account_id="acct1", uris=[uri], worker_id="w1", lease_seconds=60) == 1

    assert store.mark_skill_assessed(
        account_id="acct1", uri=uri, worker_id="w1", capability_key="cap.a",
        assessment={"score": 0.9, "staged_publication": {"should_strip": True}},
    ) is True
    assess_update_params = next(p for s, p in cur.executed if s.startswith("UPDATE skill_candidates SET state = %s, capability_key = %s"))
    merged_json = json.loads(assess_update_params[2])
    assert merged_json == {"keep": 1, "extra": None, "score": 0.9} and "staged_publication" not in merged_json

    cur.rowcount = 1
    assert store.reject_skill_candidate(account_id="acct1", uri=uri, worker_id="w1", state="held", error="low signal") is True
    assert any("UPDATE skill_candidates AS c JOIN skill_candidate_evidence e" in s for s, _ in cur.executed)
    before_term = len(cur.executed)
    assert store.mark_skill_terminal(account_id="acct1", uris=[uri], worker_id="w1", state="consumed", skill_uri="ctx://acct1/skills/s1") == 1
    term_sqls = [s for s, _ in cur.executed[before_term:]]
    assert sum("lease_until > NOW(6)" in s for s in term_sqls) == 1
    assert any("INSERT INTO skill_example_evidence" in s for s in term_sqls)
    assert any("UPDATE skill_candidates SET state = %s" in s for s in term_sqls)
    assert store.count_skill_work_accounts() == 3

    # Existing MySQL DB migration widens legacy VARCHAR(128) trace owner_space columns to VARCHAR(191).
    mig_cur = _RecordingCursor(rows=[(1,), (("trace_events",), ("trace_sessions",)), (1,)])
    MySQLDialect().apply_schema(mig_cur, "")
    alters = [s for s, _ in mig_cur.executed if s.startswith("ALTER TABLE ")]
    assert any("ALTER TABLE trace_events MODIFY COLUMN owner_space VARCHAR(191)" in s for s in alters)
    assert any("ALTER TABLE trace_sessions MODIFY COLUMN owner_space VARCHAR(191)" in s for s in alters)

    # All 13 unadapted Slice 9 skill methods MUST fail fast on MySQL instead of running PG-only SQL!
    guarded_calls = [
        lambda: store.claim_skill_evidence(account_id="a", agent_id="ag", capability_key="k", worker_id="w", min_evidence_turns=1, min_distinct_sessions=1, max_evidence_turns=2, lease_seconds=60),
        lambda: store.retry_skill_evidence(account_id="a", uris=[uri], worker_id="w", max_attempts=3, backoff_base_seconds=5, backoff_cap_seconds=60, error="e"),
        lambda: store.release_cancelled_skill_evidence(account_id="a", uris=[uri], worker_id="w"),
        lambda: store.retry_skill_candidate(account_id="a", uri=uri, worker_id="w", attempts=1, max_attempts=3, backoff_base_seconds=5, backoff_cap_seconds=60, error="e"),
        lambda: store.reset_stale_skill_publication(account_id="a", uris=[uri], worker_id="w", requeue_candidate=False, error="e", max_attempts=3, backoff_base_seconds=5, backoff_cap_seconds=60),
        lambda: store.release_cancelled_skill_candidate(account_id="a", uri=uri, worker_id="w"),
        lambda: store.list_ready_skill_capabilities(account_id="a", min_evidence_turns=1, min_distinct_sessions=1, limit=10),
        lambda: store.count_skill_distinct_sessions(account_id="a", skill_uri="ctx://a/s", evidence_uris=[uri], worker_id="w"),
        lambda: store.count_skill_example_distinct_sessions(account_id="a", skill_uri="ctx://a/s", examples=[{"example_id": "e1"}], worker_id="w"),
        lambda: store.stage_skill_publication(account_id="a", uris=[uri], worker_id="w", publication={}),
        lambda: store.release_unstaged_skill_evidence(account_id="a", uris=[uri], worker_id="w"),
        lambda: store.list_skill_candidates(account_id="a", agent_id="ag"),
        lambda: store.list_pending_skill_accounts(account_ids=["a"]),
    ]
    for fn in guarded_calls:
        with pytest.raises(ValueError, match="PostgreSQL/openGauss"):
            fn()
