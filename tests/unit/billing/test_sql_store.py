"""Unit tests for SQLBillingStore core writes, RLS binding, and customer queries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from billing.models import CreditUsageEvent, InternalCostEvent, MeterKey, StorageSnapshot, TokenKind
from billing.sql_store import SQLBillingStore
from billing.store import floor_hour
from fs.sql_adapter.mysql_dialect import MySQLDialect
from fs.sql_adapter.opengauss_dialect import OpenGaussDialect
from fs.sql_adapter.postgresql_dialect import PostgreSQLDialect


class _RecordingCursor:
    def __init__(self, log: list[tuple[str, Any]], responses: list[Any]) -> None:
        self.log, self._responses, self.rowcount, self._current = log, responses, 1, []

    def execute(self, sql: str, params: Any = None) -> None:
        text = sql.strip()
        self.log.append((text, params))
        if text.startswith(("SAVEPOINT ", "RELEASE SAVEPOINT ", "ROLLBACK TO SAVEPOINT ")):
            self.rowcount = -1
            return
        if self._responses:
            resp = self._responses.pop(0)
            self.rowcount = resp.get("rowcount", 1) if isinstance(resp, dict) else 1
            self._current = resp.get("rows", []) if isinstance(resp, dict) else resp
        else:
            self.rowcount, self._current = 1, []

    def fetchone(self):
        return (self._current[0] if self._current else None) if isinstance(self._current, list) else self._current

    def fetchall(self):
        return self._current if isinstance(self._current, list) else ([self._current] if self._current is not None else [])

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _RecordingPool:
    def __init__(self, dialect, responses: list[Any] | None = None) -> None:
        self.sql_dialect, self.log, self._responses = dialect, [], list(responses or [])

    def get_connection(self):
        return SimpleNamespace(
            cursor=lambda: _RecordingCursor(self.log, self._responses),
            commit=lambda: None,
            rollback=lambda: None,
        )

    def return_connection(self, conn) -> None:
        del conn


def test_sql_billing_store_rejects_mysql_dialect():
    mysql_pool = SimpleNamespace(sql_dialect=MySQLDialect(), connection_string="mysql://u:p@127.0.0.1/db")
    with pytest.raises(ValueError, match="PostgreSQL/openGauss"):
        SQLBillingStore(pool=mysql_pool, ensure_tables=False)


@pytest.mark.parametrize("dialect_cls", [PostgreSQLDialect, OpenGaussDialect])
def test_sql_billing_store_rls_idempotency_sanitization_and_account_directory(dialect_cls):
    dialect = dialect_cls()
    responses = [
        {"rowcount": 1},  # set_config
        {"rowcount": 1, "rows": [("ev-1",)]},  # insert ev1
        {"rowcount": 0, "rows": []},  # insert ev2 (dup)
        {"rowcount": 1},  # day rollup
        {"rowcount": 1},  # hour rollup
        {"rowcount": 1},  # touch_billing_account
    ]
    pool = _RecordingPool(dialect, responses=responses)
    store = SQLBillingStore(pool=pool, ensure_tables=False)
    now = datetime(2026, 6, 15, 10, 0, 0, tzinfo=UTC)
    ev1 = CreditUsageEvent(
        event_id="ev-1", account_id="acct-sql", user_id="alice", stage="after_turn",
        meter_key=MeterKey.OP_MEMORY_WRITE, input_units=1024, milli_credits=6000,
        idempotency_key="credit:acct-sql:1", occurred_at=now,
        metadata={"ok": 1, "model": "gpt-4o", "input_tokens": 500},
    )
    ev2 = CreditUsageEvent(
        event_id="ev-2", account_id="acct-sql", user_id="alice", stage="after_turn",
        meter_key=MeterKey.OP_MEMORY_WRITE, input_units=1024, milli_credits=6000,
        idempotency_key="credit:acct-sql:1", occurred_at=now,
    )
    assert store.write_credit_events([ev1, ev2]) == 1
    assert any("set_config('app.account_id'" in sql and params == ("acct-sql",) for sql, params in pool.log)
    assert len([sql for sql, _ in pool.log if "billing_usage_rollups" in sql]) == 2
    assert any("billing_known_accounts" in sql and params == ("acct-sql",) for sql, params in pool.log)
    insert_entry = next((sql, params) for sql, params in pool.log if "billing_credit_events" in sql)
    assert getattr(insert_entry[1][-1], "adapted", insert_entry[1][-1]) == {"ok": 1}
    expected_sql = "MERGE INTO billing_credit_events" if dialect_cls is OpenGaussDialect else "ON CONFLICT (account_id, idempotency_key) DO NOTHING"
    assert expected_sql in insert_entry[0]


def test_sql_billing_store_storage_locking_exact_bounds_and_account_listing():
    dialect = PostgreSQLDialect()
    hour = floor_hour(datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC))
    t_lo, t_hi = datetime(2026, 6, 15, 10, 30, 0, tzinfo=UTC), datetime(2026, 6, 15, 10, 50, 0, tzinfo=UTC)
    responses = [
        {"rowcount": 1}, {"rowcount": 1}, {"rows": [(100, 1, 1024)]}, {"rowcount": 1}, {"rowcount": 1}, {"rowcount": 1}, {"rowcount": 1},
        {"rowcount": 1}, {"rows": [("op.memory.write", 1, 1024, 6000)]},  # single UNION ALL summary
        {"rowcount": 1}, {"rows": [(datetime(2026, 6, 15, 10, 0, 0, tzinfo=UTC), "op.memory.write", 1, 1024, 6000)]},  # partial hour usage
        {"rowcount": 1}, {"rows": [
            (datetime(2026, 6, 15, 10, 0, 0, tzinfo=UTC), "op.memory.write", 1, 50, 200),
            (datetime(2026, 6, 15, 11, 0, 0, tzinfo=UTC), "op.memory.write", 1, 100, 500),
            (datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC), "op.memory.write", 1, 25, 100),
        ]},  # single UNION ALL spanning 10:30..12:20
        {"rowcount": 1}, {"rows": [
            (hour, "acct-sql", "user:a", "memory_nodes", 2, 1000, 200, 50, hour),
            (hour, "acct-sql", "user:b", "memory_nodes", 3, 2000, 400, 90, hour),
        ]},  # query_storage
        {"rows": [(False,)]}, {"rows": [(False,)]}, {"rows": [(True,)]}, {"rows": [("acct-only-credit",)]}, {"rows": [(False,)]},
    ]
    pool = _RecordingPool(dialect, responses=responses)
    store = SQLBillingStore(pool=pool, ensure_tables=False)
    assert store.write_storage_snapshots([
        StorageSnapshot(account_id="acct-sql", snapshot_hour=hour, resource_type="memory_nodes", logical_bytes=2048, object_count=2, milli_credits=140)
    ]) == 1
    assert any("pg_advisory_xact_lock" in sql for sql, _ in pool.log)
    assert any("FOR UPDATE" in sql and "billing_storage_snapshots" in sql for sql, _ in pool.log)
    assert any("billing_known_accounts" in sql for sql, _ in pool.log)
    rollup_params = [params for sql, params in pool.log if "billing_usage_rollups" in sql]
    assert len(rollup_params) == 2 and rollup_params[0][7:10] == (0, 1024, 40)

    # query_summary uses a single UNION ALL snapshot and filters snapshots by exact start_dt (10:30).
    before = len(pool.log)
    summary = store.query_summary("acct-sql", start=t_lo, end=t_hi, group_by="meter")
    assert summary["total_milli_credits"] == 6000
    sum_qs = [entry for entry in pool.log[before:] if "set_config" not in entry[0]]
    assert len(sum_qs) == 1 and "UNION ALL" in sum_qs[0][0]
    assert t_lo in sum_qs[0][1] and floor_hour(t_lo) not in sum_qs[0][1]

    # Single partial hour [10:30, 10:50] uses a single UNION ALL over raw events/snapshots (skips rollups).
    before = len(pool.log)
    partial = store.query_usage("acct-sql", start=t_lo, end=t_hi, granularity="hour")
    assert partial["total_milli_credits"] == 6000 and partial["series"][0]["bucket_start"] == "2026-06-15T10:00:00Z"
    part_qs = [entry for entry in pool.log[before:] if "set_config" not in entry[0]]
    assert len(part_qs) == 1 and "FROM billing_usage_rollups" not in part_qs[0][0]

    # Multi-hour range [10:30, 12:20] uses UTC epoch bucketing (session-TZ independent) in ONE SQL snapshot.
    shanghai = timezone(timedelta(hours=8))
    before = len(pool.log)
    spanning = store.query_usage("acct-sql", start=t_lo, end=datetime(2026, 6, 15, 12, 20, 0, tzinfo=UTC), granularity="hour")
    assert spanning["total_milli_credits"] == 800
    span_qs = [entry for entry in pool.log[before:] if "set_config" not in entry[0]]
    assert len(span_qs) == 1 and "UNION ALL" in span_qs[0][0] and "date_trunc" not in span_qs[0][0]
    assert "TIMESTAMPTZ '1970-01-01 00:00:00+00'" in span_qs[0][0] and 3600 in span_qs[0][1]
    assert "FROM billing_usage_rollups" in span_qs[0][0] and "meter_key NOT LIKE %s" in span_qs[0][0]

    # Non-UTC (Asia/Shanghai) session timestamptz results normalize to exact UTC hour & day buckets.
    tz_pool = _RecordingPool(dialect, responses=[
        {"rowcount": 1}, {"rows": [
            (datetime(2026, 6, 15, 18, 0, 0, tzinfo=shanghai), "op.memory.write", 1, 10, 100),
            (datetime(2026, 6, 15, 19, 0, 0, tzinfo=shanghai), "op.memory.write", 1, 20, 200),
        ]},
        {"rowcount": 1}, {"rows": [
            (datetime(2026, 6, 15, 8, 0, 0, tzinfo=shanghai), "op.memory.write", 2, 30, 300),
        ]},
    ])
    tz_store = SQLBillingStore(pool=tz_pool, ensure_tables=False)
    hr = tz_store.query_usage("acct-tz", start=datetime(2026, 6, 15, 10, 0, tzinfo=UTC), end=datetime(2026, 6, 15, 11, 30, tzinfo=UTC), granularity="hour")
    dy = tz_store.query_usage("acct-tz", start=datetime(2026, 6, 14, 16, 30, tzinfo=UTC), end=datetime(2026, 6, 15, 11, 30, tzinfo=UTC), granularity="day")
    assert [s["bucket_start"] for s in hr["series"]] == ["2026-06-15T10:00:00Z", "2026-06-15T11:00:00Z"]
    assert [s["bucket_start"] for s in dy["series"]] == ["2026-06-15T00:00:00Z"]
    assert any(86400 in (p or ()) for sql, p in tz_pool.log if "UNION ALL" in sql)

    storage = store.query_storage("acct-sql", start=hour, end=hour + timedelta(minutes=30))
    cur = storage["current"]["memory_nodes"]
    assert cur["owner_space"] == "*" and cur["object_count"] == 5 and cur["logical_bytes"] == 3000 and cur["milli_credits"] == 140
    assert store.list_known_accounts() == ["acct-only-credit"]

    with pytest.raises(ValueError, match="invalid cursor"):
        store.query_usage("acct-sql", granularity="raw", cursor="-1")
    with pytest.raises(ValueError, match="limit"):
        store.query_usage("acct-sql", granularity="raw", limit=True)


def test_sql_billing_store_canonical_rollup_order_and_keyset_pagination():
    dialect = PostgreSQLDialect()
    t1, t2, t3 = (datetime(2026, 6, 15, 10, m, 0, tzinfo=UTC) for m in (1, 2, 3))
    ev_w = CreditUsageEvent(event_id="ev-w", account_id="acct-1", user_id="u1", stage="s", meter_key=MeterKey.OP_MEMORY_WRITE, input_units=10, milli_credits=200, idempotency_key="k2", occurred_at=t1)
    ev_s = CreditUsageEvent(event_id="ev-s", account_id="acct-1", user_id="u1", stage="s", meter_key=MeterKey.OP_MEMORY_SEARCH, input_units=5, milli_credits=100, idempotency_key="k1", occurred_at=t1)
    orders = []
    for batch in ([ev_w, ev_s], [ev_s, ev_w]):
        pool = _RecordingPool(dialect, responses=[{"rowcount": 1}, {"rowcount": 1, "rows": [("e1",)]}, {"rowcount": 1, "rows": [("e2",)]}])
        assert SQLBillingStore(pool=pool, ensure_tables=False).write_credit_events(batch) == 2
        orders.append([params[:7] for sql, params in pool.log if "billing_usage_rollups" in sql])
    assert orders[0] == orders[1] and orders[0] == sorted(orders[0])

    ic_out = InternalCostEvent(event_id="ic-2", account_id="acct-1", stage="s", provider="p", model="m", token_kind=TokenKind.LLM_OUTPUT, tokens=10, internal_cost_micros=50, idempotency_key="ic2", occurred_at=t1)
    ic_in = InternalCostEvent(event_id="ic-1", account_id="acct-1", stage="s", provider="p", model="m", token_kind=TokenKind.LLM_INPUT, tokens=10, internal_cost_micros=20, idempotency_key="ic1", occurred_at=t1)
    ic_pool = _RecordingPool(dialect, responses=[{"rowcount": 1}, {"rowcount": 1, "rows": [("ic-1",)]}, {"rowcount": 1, "rows": [("ic-2",)]}])
    assert SQLBillingStore(pool=ic_pool, ensure_tables=False).write_internal_cost_events([ic_out, ic_in]) == 2
    ic_keys = [params[:7] for sql, params in ic_pool.log if "billing_usage_rollups" in sql]
    assert ic_keys == sorted(ic_keys)

    def _row(eid: str, ik: str, ts: datetime):
        return (eid, ik, ts, "acct-1", "u1", "", "", "", "http", "s", "op.memory.write", "managed", 1, "call", 100, 1, {})

    page_pool = _RecordingPool(dialect, responses=[
        {"rowcount": 1}, {"rows": [_row("ev-c", "kc", t3), _row("ev-b", "kb", t2), _row("ev-a", "ka", t1)]},
        {"rowcount": 1}, {"rows": [_row("ev-a", "ka", t1)]},
    ])
    store = SQLBillingStore(pool=page_pool, ensure_tables=False)
    p1 = store.query_usage("acct-1", granularity="raw", limit=2)
    assert [e["event_id"] for e in p1["events"]] == ["ev-c", "ev-b"] and p1["truncated"] is True and p1["next_cursor"]
    p2 = store.query_usage("acct-1", granularity="raw", limit=2, cursor=p1["next_cursor"])
    assert [e["event_id"] for e in p2["events"]] == ["ev-a"] and p2["truncated"] is False and p2["next_cursor"] is None
    assert p2["period"]["to"] == p1["period"]["to"]
    raw_sqls = [(sql, params) for sql, params in page_pool.log if "FROM billing_credit_events" in sql]
    assert len(raw_sqls) == 2 and all("OFFSET" not in sql for sql, _ in raw_sqls)
    assert "(occurred_at < %s OR (occurred_at = %s AND event_id < %s))" in raw_sqls[1][0] and "ev-b" in raw_sqls[1][1]
