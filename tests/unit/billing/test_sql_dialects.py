"""Unit tests for SQL billing schema, RLS constraints, and PostgreSQL/openGauss dialects."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fs.sql_adapter.dialect import SQLDialect, resolve_sql_dialect
from fs.sql_adapter.opengauss_dialect import OpenGaussDialect
from fs.sql_adapter.postgresql_dialect import PostgreSQLDialect

_BILLING_METHODS = (
    ("insert_billing_credit_event", 17),
    ("insert_billing_internal_cost_event", 19),
    ("upsert_billing_usage_rollup", 11),
    ("upsert_billing_storage_snapshot", 9),
    ("upsert_billing_rate_card", 13),
    ("upsert_billing_plan", 8),
    ("upsert_billing_subscription", 8),
    ("insert_billing_ledger_entry", 10),
)


class _LogCursor:
    def __init__(self, log: list[tuple[str, Any]], *, autocommit: bool = False) -> None:
        self.log = log
        self.rowcount = 1
        self.connection = SimpleNamespace(autocommit=autocommit)

    def execute(self, sql: str, params: Any = None) -> None:
        text = sql.strip()
        self.log.append((text, params))
        self.rowcount = -1 if text.startswith(("SAVEPOINT", "RELEASE", "ROLLBACK")) else 1

    def fetchone(self):
        return ("id-1",)


class _RaceCursor:
    def __init__(self, outcomes: list[Any], *, autocommit: bool = False) -> None:
        self._outcomes = list(outcomes)
        self.sqls: list[str] = []
        self.rowcount = 0
        self.connection = SimpleNamespace(autocommit=autocommit)

    def execute(self, sql: str, params: Any = None) -> None:
        del params
        text = sql.strip()
        self.sqls.append(text)
        if text.startswith(("SAVEPOINT", "RELEASE", "ROLLBACK")):
            self.rowcount = -1
            return
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        self.rowcount = outcome


def _pg_err(pgcode: str) -> Exception:
    exc = RuntimeError(f"pg error {pgcode}")
    exc.pgcode = pgcode  # type: ignore[attr-defined]
    return exc


def test_sql_billing_schema_tables_rls_and_dialects():
    pg, og = PostgreSQLDialect(), OpenGaussDialect()
    for method, _ in _BILLING_METHODS:
        assert method not in SQLDialect.__abstractmethods__

    sql_dir = Path(__file__).resolve().parents[3] / "fs" / "sql_adapter"
    raw_schema = (sql_dir / "db_schema.sql").read_text(encoding="utf-8")
    mysql_schema = (sql_dir / "db_schema_mysql.sql").read_text(encoding="utf-8")
    for table_name in (
        "billing_rate_cards",
        "billing_credit_events",
        "billing_internal_cost_events",
        "billing_usage_rollups",
        "billing_storage_snapshots",
        "billing_plans",
        "billing_account_subscriptions",
        "billing_credit_ledger",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table_name}" in raw_schema
        assert f"CREATE TABLE IF NOT EXISTS {table_name}" in mysql_schema

    assert raw_schema.count("UNIQUE (account_id, idempotency_key)") == 3
    prepared = og.prepare_schema(raw_schema)
    for rls_table in (
        "billing_credit_events",
        "billing_usage_rollups",
        "billing_storage_snapshots",
        "billing_credit_ledger",
    ):
        assert f"ADD CONSTRAINT {rls_table}_tenant_write_guard" in prepared

    pg_log, og_log = [], []
    for log, dialect in ((pg_log, pg), (og_log, og)):
        cur = _LogCursor(log)
        for method, arity in _BILLING_METHODS:
            res = getattr(dialect, method)(cur, tuple(range(arity)))
            if method.startswith("insert_"):
                assert res is True

    pg_dmls = [sql for sql, _ in pg_log]
    og_merges = [sql for sql, _ in og_log if sql.startswith("MERGE INTO")]
    assert len(pg_dmls) == 8 and all("ON CONFLICT" in sql for sql in pg_dmls)
    assert len(og_merges) == 8
    for idx in (0, 1, 7):
        assert "ON CONFLICT (account_id, idempotency_key)" in pg_dmls[idx]
        assert "target.account_id = source.account_id" in og_merges[idx]
        assert "target.idempotency_key = source.idempotency_key" in og_merges[idx]


def test_non_billing_dialect_subclass_instantiates_and_raises_not_implemented():
    attrs = {"name": "stub", **{m: (lambda self, *a, **k: None) for m in SQLDialect.__abstractmethods__}}
    for dialect in (type("_StubDialect", (SQLDialect,), attrs)(), resolve_sql_dialect("mysql")):
        for method, arity in _BILLING_METHODS:
            with pytest.raises(NotImplementedError, match=method):
                getattr(dialect, method)(None, tuple(range(arity)))


def test_opengauss_billing_merge_handles_concurrent_unique_violation():
    og = OpenGaussDialect()
    # 1. Concurrent first-insert rollup retries via SAVEPOINT and succeeds.
    cur_rollup = _RaceCursor([_pg_err("23505"), 1])
    og.upsert_billing_usage_rollup(cur_rollup, tuple(range(11)))
    assert any(s.startswith("ROLLBACK TO SAVEPOINT og_billing_merge_") for s in cur_rollup.sqls)
    assert sum(s.startswith("MERGE INTO") for s in cur_rollup.sqls) == 2

    # 2. Concurrent duplicate event returns False after retry sees MATCHED (rowcount=0).
    cur_dup = _RaceCursor([_pg_err("23505"), 0])
    assert og.insert_billing_credit_event(cur_dup, tuple(range(17))) is False

    # 3. Autocommit retries without emitting SAVEPOINT.
    cur_auto = _RaceCursor([_pg_err("23505"), 0], autocommit=True)
    assert og.insert_billing_ledger_entry(cur_auto, tuple(range(10))) is False
    assert not any("SAVEPOINT" in s for s in cur_auto.sqls)

    # 4. Non-unique error rolls back savepoint and propagates without retrying.
    cur_fk = _RaceCursor([_pg_err("23503")])
    with pytest.raises(RuntimeError, match="23503"):
        og.upsert_billing_subscription(cur_fk, tuple(range(8)))
    assert any(s.startswith("ROLLBACK TO SAVEPOINT") for s in cur_fk.sqls)
    assert sum(s.startswith("MERGE INTO") for s in cur_fk.sqls) == 1

    # 5. _DeadlinePsycopg2Cursor over async conn (raw autocommit=True) uses logical tx savepoints.
    import time

    from fs.sql_adapter.driver import _DeadlinePsycopg2Connection

    raw_sqls: list[str] = []
    raw_outcomes: list[Any] = [_pg_err("23505"), 0]

    class _FakeAsyncCur:
        def __init__(self, conn: Any) -> None:
            self.connection, self.rowcount = conn, 0

        def execute(self, sql: str, params: Any = None) -> None:
            del params
            text = sql.strip()
            raw_sqls.append(text)
            if text.startswith("MERGE INTO"):
                outcome = raw_outcomes.pop(0)
                if isinstance(outcome, BaseException):
                    raise outcome
                self.rowcount = outcome
            else:
                self.rowcount = -1

        def close(self) -> None:
            return None

    class _FakeAsyncConn:
        async_, autocommit = 1, True

        def cursor(self) -> _FakeAsyncCur:
            return _FakeAsyncCur(self)

    dl_conn = _DeadlinePsycopg2Connection(_FakeAsyncConn(), time.monotonic() + 30.0, lambda *_a: None)
    dl_cur = dl_conn.cursor()
    assert dl_cur.connection is dl_conn
    assert og.insert_billing_credit_event(dl_cur, tuple(range(17))) is False
    assert raw_sqls[0] == "BEGIN" and raw_sqls[1].startswith("SAVEPOINT og_billing_merge_")
    assert any(s.startswith("ROLLBACK TO SAVEPOINT og_billing_merge_") for s in raw_sqls)
    assert sum(s.startswith("MERGE INTO") for s in raw_sqls) == 2

