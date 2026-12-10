"""SQL (openGauss / PostgreSQL) BillingStore implementation.

Reuses ``SharedConnectionPool``, ensures the canonical schema via
``fs.sql_adapter.schema.ensure_schema``, routes all UPSERTs through
``pool.sql_dialect`` (PostgreSQL ``ON CONFLICT`` / openGauss ``MERGE INTO``),
and enforces tenant RLS via ``set_config('app.account_id', ..., true)``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from collections import defaultdict
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from billing.models import (
    CreditUsageEvent,
    InternalCostEvent,
    MeterKey,
    StorageSnapshot,
    TokenKind,
    ensure_utc,
    iso_utc,
    milli_credits_to_credits,
    utc_now,
)
from billing.sql_admin_store import _advisory_lock_key, _SQLBillingAdminMixin
from billing.store import (
    VALID_SUMMARY_GROUP_BY,
    VALID_USAGE_GRANULARITIES,
    floor_day,
    floor_hour,
    sanitize_customer_payload,
)
from billing.trace_state import (
    TracePricer,
    TraceTotals,
    select_new_trace_events,
    trace_event_hashes,
    update_trace_totals,
)
from core.tenant_scope import account_fence_key
from fs.sql_adapter.dialect import require_psycopg2_dialect

logger = logging.getLogger("ogmem.billing.sql_store")
_RollupKey = tuple[datetime, str, str, str, str, str, str]
_TRACE_PROJECTION_MARKER = "initialized"
_CREDIT_EVENT_COLUMNS = (
    "event_id, idempotency_key, occurred_at, account_id, user_id, agent_id, "
    "session_id, trace_id, transport, stage, meter_key, billing_mode, input_units, "
    "unit_name, milli_credits, rate_card_version, metadata"
)
_GROUP_COLUMNS = {"meter": ("meter_key", "meter_key"), "stage": ("stage", "stage"), "user": ("user_id", "user_id"), "agent": ("agent_id", "agent_id"), "session": ("session_id", "session_id")}
_STORAGE_METER_SQL = (
    "CASE resource_type "
    f"WHEN 'vector_index' THEN '{MeterKey.STORAGE_VECTOR}' "
    f"WHEN 'traces' THEN '{MeterKey.STORAGE_TRACE}' "
    f"ELSE '{MeterKey.STORAGE_MEMORY}' END"
)


def _utc_bucket_sql(col: str) -> str:
    return (
        f"to_timestamp((FLOOR(EXTRACT(EPOCH FROM ({col} - TIMESTAMPTZ '1970-01-01 00:00:00+00')) "
        "/ %s) * %s)::double precision)"
    )


def _time_windows_sql(col: str, windows: list[tuple[datetime | None, datetime, bool]]) -> tuple[str, list[Any]]:
    parts: list[str] = []
    params: list[Any] = []
    for lo, hi, hi_inc in windows:
        hi_expr = f"{col} {'<=' if hi_inc else '<'} %s"
        if lo is not None:
            parts.append(f"({col} >= %s AND {hi_expr})")
            params.extend([lo, hi])
        else:
            parts.append(f"({hi_expr})")
            params.append(hi)
    return (parts[0] if len(parts) == 1 else f"({' OR '.join(parts)})"), params


def _storage_snapshot_lock_key(hour_dt: datetime, account_id: str, owner_space: str, resource_type: str) -> int:
    payload = f"billing_storage_snapshot:{iso_utc(hour_dt)}:{account_id}:{owner_space}:{resource_type}"
    return int.from_bytes(hashlib.blake2b(payload.encode("utf-8"), digest_size=8).digest(), "big", signed=True)


def _encode_raw_cursor(occurred_at: datetime, event_id: str, cutoff_end: datetime) -> str:
    raw = json.dumps({"t": iso_utc(occurred_at), "id": event_id, "e": iso_utc(cutoff_end)}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_raw_cursor(cursor: Any) -> tuple[datetime, str, datetime]:
    if not isinstance(cursor, str) or not cursor:
        raise ValueError("invalid cursor")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid cursor") from exc
    if not isinstance(data, dict):
        raise ValueError("invalid cursor")
    ts_raw, eid_raw, end_raw = data.get("t"), data.get("id"), data.get("e")
    if not (isinstance(ts_raw, str) and isinstance(eid_raw, str) and eid_raw and isinstance(end_raw, str)):
        raise ValueError("invalid cursor")
    try:
        return ensure_utc(ts_raw), eid_raw, ensure_utc(end_raw)
    except Exception as exc:
        raise ValueError("invalid cursor") from exc


def _json_param(value: Any) -> Any:
    try:
        from psycopg2.extras import Json

        return Json(value)
    except ImportError:
        return json.dumps(value, ensure_ascii=False)


def _decode_json(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return default


def _credit_event_from_row(row: tuple[Any, ...]) -> CreditUsageEvent:
    metadata = _decode_json(row[16], {})
    return CreditUsageEvent(
        event_id=str(row[0]), idempotency_key=str(row[1]), occurred_at=ensure_utc(row[2]),
        account_id=str(row[3]), user_id=str(row[4] or ""), agent_id=str(row[5] or ""),
        session_id=str(row[6] or ""), trace_id=str(row[7] or ""), transport=str(row[8] or "http"),
        stage=str(row[9]), meter_key=str(row[10]), billing_mode=str(row[11] or "managed"),
        input_units=int(row[12] or 0), unit_name=str(row[13] or "call"),
        milli_credits=int(row[14] or 0), rate_card_version=1 if row[15] is None else int(row[15]),
        metadata=sanitize_customer_payload(metadata) if isinstance(metadata, dict) else {},
    )


def _group_column(group_by: str) -> tuple[str, str]:
    return _GROUP_COLUMNS[group_by]


def _build_time_filter(
    account_id: str,
    time_col: str,
    *,
    lo: datetime | None,
    hi: datetime,
    hi_inclusive: bool = True,
    user_id: str | None = None,
    meter_key: str | None = None,
    stage: str | None = None,
    prefix_params: list[Any] | None = None,
) -> tuple[list[str], list[Any]]:
    clauses, params = ["account_id = %s"], [*(prefix_params or []), account_id]
    if user_id:
        clauses.append("user_id = %s")
        params.append(user_id)
    if lo is not None:
        clauses.append(f"{time_col} >= %s")
        params.append(lo)
    clauses.append(f"{time_col} {'<=' if hi_inclusive else '<'} %s")
    params.append(hi)
    if meter_key:
        clauses.append("meter_key = %s")
        params.append(meter_key)
    if stage:
        clauses.append("stage = %s")
        params.append(stage)
    return clauses, params


class SQLBillingStore(_SQLBillingAdminMixin):
    """openGauss / PostgreSQL implementation of :class:`billing.store.BillingStore`."""

    def __init__(self, *, pool: Any, ensure_tables: bool = True) -> None:
        require_psycopg2_dialect("SQLBillingStore", None, pool=pool)
        self._pool = pool
        if ensure_tables:
            self._ensure_schema()

    def _ensure_schema(self) -> None:
        from fs.sql_adapter.schema import ensure_schema

        conn = self._pool.get_connection()
        try:
            ensure_schema(conn, self._pool.sql_dialect)
        finally:
            try:
                conn.rollback()
            except Exception:
                pass
            self._pool.return_connection(conn)

    @contextmanager
    def _connection(self, *, write: bool = False):
        conn = self._pool.get_connection()
        try:
            yield conn
            conn.commit() if write else conn.rollback()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._pool.return_connection(conn)

    @staticmethod
    def _bind_tenant(cur: Any, account_id: str) -> None:
        cur.execute("SELECT set_config('app.account_id', %s, true)", (account_id,))

    def _bind_writable_account(self, cur: Any, account_id: str) -> bool:
        self._bind_tenant(cur, account_id)
        self._pool.sql_dialect.acquire_shared_xact_lock(cur, account_fence_key(account_id))
        cur.execute("SELECT status FROM cp_accounts WHERE account_id=%s", (account_id,))
        account = cur.fetchone()
        return account is None or account[0] not in ("deleting", "deleted")

    @staticmethod
    def _accumulate_rollup_deltas(
        deltas: dict[_RollupKey, list[int]],
        *,
        occurred_at: datetime, account_id: str, user_id: str, agent_id: str,
        stage: str, meter_key: str, event_count: int, input_units: int,
        milli_credits: int, internal_cost_micros: int,
    ) -> None:
        for granularity, bucket in (("hour", floor_hour(occurred_at)), ("day", floor_day(occurred_at))):
            key = (bucket, granularity, account_id, user_id, agent_id, stage, meter_key)
            acc = deltas.get(key)
            if acc is None:
                deltas[key] = [int(event_count), int(input_units), int(milli_credits), int(internal_cost_micros)]
            else:
                acc[0] += int(event_count)
                acc[1] += int(input_units)
                acc[2] += int(milli_credits)
                acc[3] += int(internal_cost_micros)

    def _flush_rollup_deltas(self, cur: Any, deltas: dict[_RollupKey, list[int]]) -> None:
        dialect = self._pool.sql_dialect
        for (bucket, granularity, account_id, user_id, agent_id, stage, meter_key), vals in sorted(deltas.items()):
            dialect.upsert_billing_usage_rollup(
                cur,
                (bucket, granularity, account_id, user_id, agent_id, stage, meter_key, vals[0], vals[1], vals[2], vals[3]),
            )

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def write_credit_events(self, events: list[CreditUsageEvent]) -> int:
        if not events:
            return 0
        by_account: dict[str, list[CreditUsageEvent]] = defaultdict(list)
        for ev in events:
            by_account[ev.account_id].append(ev)

        inserted = 0
        dialect = self._pool.sql_dialect
        with self._connection(write=True) as conn:
            with conn.cursor() as cur:
                for account_id, group in sorted(by_account.items()):
                    if not self._bind_writable_account(cur, account_id):
                        continue
                    lock_key = _advisory_lock_key("billing_rollup_account", account_id)
                    if any(ev.meter_key == MeterKey.OP_TRACE_INGEST for ev in group):
                        dialect.acquire_xact_lock(cur, lock_key)
                        self._ensure_trace_projection(cur, account_id)
                    else:
                        dialect.acquire_shared_xact_lock(cur, lock_key)
                    inserted += self._write_credit_group(cur, account_id, group)
        return inserted

    def write_trace_events(
        self, account_id: str, trace_hashes: set[str], scope_keys: set[str], price: TracePricer,
    ) -> int:
        if not trace_hashes:
            return 0
        with self._connection(write=True) as conn, conn.cursor() as cur:
            if not self._bind_writable_account(cur, account_id):
                return 0
            dialect = self._pool.sql_dialect
            dialect.acquire_xact_lock(cur, _advisory_lock_key("billing_rollup_account", account_id))
            self._ensure_trace_projection(cur, account_id)
            cur.execute(
                "SELECT trace_hash FROM billing_trace_ids WHERE account_id = %s AND trace_hash = ANY(%s)",
                (account_id, sorted(trace_hashes)),
            )
            seen = {row[0] for row in cur.fetchall()}
            cur.execute(
                "SELECT scope_key, rate_card_version, input_units, milli_credits FROM billing_trace_totals "
                "WHERE account_id = %s AND scope_key = ANY(%s)",
                (account_id, sorted(scope_keys)),
            )
            totals: TraceTotals = {}
            for scope_key, version, units, milli in cur.fetchall():
                totals.setdefault(scope_key, {})[version] = (units, milli)
            events = price(set(seen), totals)
            if not events:
                return 0
            cur.execute(
                f"SELECT {_CREDIT_EVENT_COLUMNS} FROM billing_credit_events "
                "WHERE account_id = %s AND idempotency_key = ANY(%s)",
                (account_id, sorted({event.idempotency_key for event in events})),
            )
            existing = {event.idempotency_key: event for event in map(_credit_event_from_row, cur.fetchall())}
            new_events = select_new_trace_events(account_id, trace_hashes, scope_keys, seen, events, existing)
            inserted = self._write_credit_group(cur, account_id, new_events)
            if inserted != len(new_events):
                raise RuntimeError("validated trace events were not all inserted")
            return inserted

    def _write_credit_group(self, cur: Any, account_id: str, events: list[CreditUsageEvent]) -> int:
        dialect = self._pool.sql_dialect
        deltas: dict[_RollupKey, list[int]] = {}
        traces: list[CreditUsageEvent] = []
        inserted = 0
        for ev in sorted(events, key=lambda item: item.idempotency_key):
            ok = dialect.insert_billing_credit_event(
                cur,
                (
                    ev.event_id, ev.idempotency_key, ensure_utc(ev.occurred_at),
                    ev.account_id, ev.user_id, ev.agent_id, ev.session_id,
                    ev.trace_id, ev.transport, ev.stage, ev.meter_key,
                    ev.billing_mode, int(ev.input_units), ev.unit_name,
                    int(ev.milli_credits), int(ev.rate_card_version),
                    _json_param(sanitize_customer_payload(ev.metadata)),
                ),
            )
            if ok:
                inserted += 1
                self._accumulate_rollup_deltas(
                    deltas, occurred_at=ev.occurred_at, account_id=ev.account_id,
                    user_id=ev.user_id, agent_id=ev.agent_id, stage=ev.stage,
                    meter_key=ev.meter_key, event_count=1, input_units=ev.input_units,
                    milli_credits=ev.milli_credits, internal_cost_micros=0,
                )
                if ev.meter_key == MeterKey.OP_TRACE_INGEST:
                    traces.append(ev)
        if inserted:
            self._flush_rollup_deltas(cur, deltas)
            dialect.touch_billing_account(cur, account_id)
            self._apply_trace_projection(cur, account_id, traces)
        return inserted

    def _ensure_trace_projection(self, cur: Any, account_id: str) -> None:
        cur.execute(
            "SELECT 1 FROM billing_trace_ids WHERE account_id = %s AND trace_hash = %s",
            (account_id, _TRACE_PROJECTION_MARKER),
        )
        if cur.fetchone() is not None:
            return
        after: str | None = None
        while True:
            cur.execute(
                f"SELECT {_CREDIT_EVENT_COLUMNS} FROM billing_credit_events "
                "WHERE account_id = %s AND meter_key = %s "
                "AND (%s::varchar IS NULL OR event_id > %s) ORDER BY event_id LIMIT 512",
                (account_id, MeterKey.OP_TRACE_INGEST, after, after),
            )
            rows = cur.fetchall()
            if not rows:
                break
            self._apply_trace_projection(cur, account_id, map(_credit_event_from_row, rows))
            after = rows[-1][0]
        cur.execute(
            "INSERT INTO billing_trace_ids (account_id, trace_hash) VALUES (%s, %s)",
            (account_id, _TRACE_PROJECTION_MARKER),
        )

    @staticmethod
    def _apply_trace_projection(cur: Any, account_id: str, events: Iterable[CreditUsageEvent]) -> None:
        hashes: set[str] = set()
        totals: TraceTotals = {}
        for event in events:
            hashes.update(trace_event_hashes(event))
            update_trace_totals(totals, event)
        if hashes:
            cur.execute(
                "INSERT INTO billing_trace_ids (account_id, trace_hash) "
                "SELECT %s, incoming.trace_hash FROM UNNEST(%s::varchar[]) AS incoming(trace_hash) "
                "WHERE NOT EXISTS (SELECT 1 FROM billing_trace_ids known "
                "WHERE known.account_id = %s AND known.trace_hash = incoming.trace_hash)",
                (account_id, sorted(hashes), account_id),
            )
        for scope_key, versions in totals.items():
            for version, (units, milli) in versions.items():
                key = (account_id, scope_key, version)
                cur.execute(
                    "UPDATE billing_trace_totals SET input_units = input_units + %s, milli_credits = milli_credits + %s "
                    "WHERE account_id = %s AND scope_key = %s AND rate_card_version = %s",
                    (units, milli, *key),
                )
                if cur.rowcount == 0:
                    cur.execute(
                        "INSERT INTO billing_trace_totals (account_id, scope_key, rate_card_version, input_units, milli_credits) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (*key, units, milli),
                    )

    def write_internal_cost_events(self, events: list[InternalCostEvent]) -> int:
        if not events:
            return 0
        by_account: dict[str, list[InternalCostEvent]] = defaultdict(list)
        for ev in events:
            by_account[ev.account_id].append(ev)

        inserted = 0
        dialect = self._pool.sql_dialect
        with self._connection(write=True) as conn:
            with conn.cursor() as cur:
                for account_id, group in sorted(by_account.items()):
                    if not self._bind_writable_account(cur, account_id):
                        continue
                    dialect.acquire_shared_xact_lock(cur, _advisory_lock_key("billing_rollup_account", account_id))
                    deltas: dict[_RollupKey, list[int]] = {}
                    acct_inserted = 0
                    for ev in sorted(group, key=lambda item: item.idempotency_key):
                        ok = dialect.insert_billing_internal_cost_event(
                            cur,
                            (
                                ev.event_id, ev.idempotency_key, ensure_utc(ev.occurred_at),
                                ev.account_id, ev.user_id, ev.agent_id, ev.session_id,
                                ev.trace_id, ev.stage, ev.provider, ev.model, ev.token_kind,
                                int(ev.tokens), bool(ev.local_cache_hit), bool(ev.estimated),
                                int(ev.internal_cost_micros), ev.currency,
                                int(ev.rate_card_version), _json_param(ev.metadata),
                            ),
                        )
                        if ok:
                            acct_inserted += 1
                            self._accumulate_rollup_deltas(
                                deltas, occurred_at=ev.occurred_at, account_id=ev.account_id,
                                user_id=ev.user_id, agent_id=ev.agent_id, stage=ev.stage,
                                meter_key=TokenKind.METER_BY_KIND.get(ev.token_kind, f"internal.{ev.token_kind}"),
                                event_count=0, input_units=0, milli_credits=0,
                                internal_cost_micros=ev.internal_cost_micros,
                            )
                    if acct_inserted:
                        inserted += acct_inserted
                        self._flush_rollup_deltas(cur, deltas)
                        dialect.touch_billing_account(cur, account_id)
        return inserted

    def write_storage_snapshots(self, snapshots: list[StorageSnapshot]) -> int:
        if not snapshots:
            return 0
        by_account: dict[str, list[StorageSnapshot]] = defaultdict(list)
        for snap in snapshots:
            by_account[snap.account_id].append(snap)

        written = 0
        dialect = self._pool.sql_dialect
        with self._connection(write=True) as conn:
            with conn.cursor() as cur:
                for account_id, group in sorted(by_account.items()):
                    if not self._bind_writable_account(cur, account_id):
                        continue
                    dialect.acquire_shared_xact_lock(cur, _advisory_lock_key("billing_rollup_account", account_id))
                    deltas: dict[_RollupKey, list[int]] = {}
                    ordered = sorted(group, key=lambda s: (floor_hour(s.snapshot_hour), s.owner_space or "*", s.resource_type))
                    for snap in ordered:
                        hour_dt, owner = floor_hour(snap.snapshot_hour), snap.owner_space or "*"
                        dialect.acquire_xact_lock(cur, _storage_snapshot_lock_key(hour_dt, account_id, owner, snap.resource_type))
                        cur.execute(
                            """
                            SELECT milli_credits, object_count, logical_bytes
                            FROM billing_storage_snapshots
                            WHERE snapshot_hour = %s AND account_id = %s AND owner_space = %s AND resource_type = %s
                            FOR UPDATE
                            """,
                            (hour_dt, account_id, owner, snap.resource_type),
                        )
                        prev = cur.fetchone()
                        prev_milli = int(prev[0]) if prev is not None else 0
                        existed = prev is not None
                        prev_units = (int(prev[1]) if snap.resource_type == "vector_index" else int(prev[2])) if prev is not None else 0
                        dialect.upsert_billing_storage_snapshot(
                            cur,
                            (
                                hour_dt, account_id, owner, snap.resource_type,
                                int(snap.object_count), int(snap.logical_bytes),
                                int(snap.estimated_index_bytes), int(snap.milli_credits),
                                ensure_utc(snap.created_at),
                            ),
                        )
                        delta_milli = int(snap.milli_credits) - prev_milli
                        units = int(snap.object_count) if snap.resource_type == "vector_index" else int(snap.logical_bytes)
                        delta_units, event_delta = units - prev_units, 0 if existed else 1
                        if delta_milli != 0 or delta_units != 0 or event_delta != 0:
                            self._accumulate_rollup_deltas(
                                deltas, occurred_at=hour_dt, account_id=account_id,
                                user_id="", agent_id="", stage="storage_snapshot",
                                meter_key=snap.meter_key, event_count=event_delta,
                                input_units=delta_units, milli_credits=delta_milli, internal_cost_micros=0,
                            )
                        written += 1
                    self._flush_rollup_deltas(cur, deltas)
                    dialect.touch_billing_account(cur, account_id)
        return written

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def list_known_accounts(self) -> list[str]:
        accounts: set[str] = set()
        with self._connection(write=False) as conn:
            with conn.cursor() as cur:
                for table in ("cp_accounts", "billing_account_subscriptions", "billing_known_accounts", "billing_internal_cost_events"):
                    try:
                        if self._pool.sql_dialect.table_exists(cur, table):
                            cur.execute(f"SELECT DISTINCT account_id FROM {table}")
                            for row in cur.fetchall() or []:
                                if row and row[0]:
                                    accounts.add(str(row[0]))
                    except Exception:
                        conn.rollback()
        return sorted(accounts)

    def query_summary(
        self, account_id: str, *, user_id: str | None = None,
        start: datetime | None = None, end: datetime | None = None, group_by: str = "meter",
    ) -> dict[str, Any]:
        if group_by not in VALID_SUMMARY_GROUP_BY:
            raise ValueError(f"group_by must be one of {sorted(VALID_SUMMARY_GROUP_BY)}")
        col_name, field_name = _group_column(group_by)
        start_dt = ensure_utc(start) if start is not None else None
        end_dt = ensure_utc(end) if end is not None else utc_now()
        groups: dict[str, dict[str, int]] = defaultdict(lambda: {"events": 0, "input_units": 0, "milli_credits": 0})
        total_milli = total_events = 0

        if start_dt is None or start_dt <= end_dt:
            with self._connection(write=False) as conn:
                with conn.cursor() as cur:
                    self._bind_tenant(cur, account_id)
                    clauses, params = _build_time_filter(account_id, "occurred_at", lo=start_dt, hi=end_dt, user_id=user_id)
                    if not user_id and group_by != "session":
                        s_clauses, s_params = _build_time_filter(account_id, "snapshot_hour", lo=start_dt, hi=end_dt)
                        snap_key_sql = (
                            _STORAGE_METER_SQL
                            if group_by == "meter"
                            else ("'storage_snapshot'" if group_by == "stage" else "''")
                        )
                        sql = (
                            "SELECT grp_key, COALESCE(SUM(ev_cnt), 0)::bigint, "
                            "COALESCE(SUM(units), 0)::bigint, COALESCE(SUM(mc), 0)::bigint FROM ("
                            f"SELECT {col_name}::varchar AS grp_key, 1::bigint AS ev_cnt, "
                            "input_units::bigint AS units, milli_credits::bigint AS mc "
                            f"FROM billing_credit_events WHERE {' AND '.join(clauses)} "
                            "UNION ALL "
                            f"SELECT ({snap_key_sql})::varchar AS grp_key, 1::bigint AS ev_cnt, "
                            "(CASE WHEN resource_type = 'vector_index' THEN object_count ELSE logical_bytes END)::bigint AS units, "
                            "milli_credits::bigint AS mc "
                            f"FROM billing_storage_snapshots WHERE {' AND '.join(s_clauses)}"
                            ") AS combined GROUP BY grp_key"
                        )
                        cur.execute(sql, [*params, *s_params])
                    else:
                        cur.execute(
                            f"SELECT {col_name}, COUNT(*)::bigint, COALESCE(SUM(input_units), 0)::bigint, "
                            f"COALESCE(SUM(milli_credits), 0)::bigint FROM billing_credit_events "
                            f"WHERE {' AND '.join(clauses)} GROUP BY {col_name}",
                            params,
                        )
                    for key, cnt, units, milli in cur.fetchall() or []:
                        k, c, u, m = str(key or ""), int(cnt or 0), int(units or 0), int(milli or 0)
                        groups[k]["events"] += c
                        groups[k]["input_units"] += u
                        groups[k]["milli_credits"] += m
                        total_events += c
                        total_milli += m

        breakdown = [
            {
                field_name: key,
                "events": stats["events"],
                "input_units": stats["input_units"],
                "milli_credits": stats["milli_credits"],
                "credits": milli_credits_to_credits(stats["milli_credits"]),
            }
            for key, stats in sorted(groups.items(), key=lambda kv: (-kv[1]["milli_credits"], kv[0]))
        ]
        result: dict[str, Any] = {
            "account_id": account_id,
            "period": {"from": iso_utc(start_dt) if start_dt else None, "to": iso_utc(end_dt)},
            "group_by": group_by,
            "total_credits": milli_credits_to_credits(total_milli),
            "total_milli_credits": total_milli,
            "event_count": total_events,
            "breakdown": breakdown,
        }
        if user_id:
            result["user_id"] = user_id
        return result

    @staticmethod
    def _merge_bucket_row(buckets: dict[str, dict[str, Any]], bstart: Any, mkey: str, ev_cnt: int, units: int, milli_val: int) -> int:
        biso = iso_utc(ensure_utc(bstart))
        bucket = buckets.setdefault(
            biso, {"bucket_start": biso, "events": 0, "input_units": 0, "milli_credits": 0, "by_meter": defaultdict(int)}
        )
        bucket["events"] += ev_cnt
        bucket["input_units"] += units
        bucket["milli_credits"] += milli_val
        bucket["by_meter"][mkey] += milli_val
        return milli_val

    @staticmethod
    def _build_usage_union_query(
        *, account_id: str, user_id: str | None, meter_key: str | None,
        stage: str | None, granularity: str, start_dt: datetime | None, end_dt: datetime,
    ) -> tuple[str, list[Any]]:
        floor_fn = floor_hour if granularity == "hour" else floor_day
        step = timedelta(hours=1) if granularity == "hour" else timedelta(days=1)
        full_start = (
            None if start_dt is None else (start_dt if start_dt == floor_fn(start_dt) else floor_fn(start_dt) + step)
        )
        full_end_excl = floor_fn(end_dt)

        branches: list[str] = []
        all_params: list[Any] = []
        windows: list[tuple[datetime | None, datetime, bool]] = []
        if full_start is not None and full_start >= full_end_excl:
            windows.append((start_dt, end_dt, True))
        else:
            r_clauses, r_params = _build_time_filter(
                account_id, "bucket_start", lo=full_start, hi=full_end_excl, hi_inclusive=False,
                user_id=user_id, meter_key=meter_key, stage=stage,
            )
            r_clauses.extend(["granularity = %s", "meter_key NOT LIKE %s"])
            r_params.extend([granularity, "internal.%"])
            branches.append(
                "SELECT bucket_start::timestamptz AS bucket_start, meter_key::varchar AS meter_key, "
                "event_count::bigint AS ev_cnt, total_input_units::bigint AS units, "
                f"total_milli_credits::bigint AS mc FROM billing_usage_rollups WHERE {' AND '.join(r_clauses)}"
            )
            all_params.extend(r_params)
            if start_dt is not None and full_start is not None and start_dt < full_start:
                windows.append((start_dt, full_start, False))
            windows.append((full_end_excl, end_dt, True))

        bucket_secs = 3600 if granularity == "hour" else 86400
        ev_time_sql, ev_time_params = _time_windows_sql("occurred_at", windows)
        ev_clauses, ev_params = ["account_id = %s", ev_time_sql], [bucket_secs, bucket_secs, account_id, *ev_time_params]
        if user_id:
            ev_clauses.append("user_id = %s")
            ev_params.append(user_id)
        if meter_key:
            ev_clauses.append("meter_key = %s")
            ev_params.append(meter_key)
        if stage:
            ev_clauses.append("stage = %s")
            ev_params.append(stage)
        branches.append(
            f"SELECT {_utc_bucket_sql('occurred_at')} AS bucket_start, "
            "meter_key::varchar AS meter_key, 1::bigint AS ev_cnt, input_units::bigint AS units, "
            f"milli_credits::bigint AS mc FROM billing_credit_events WHERE {' AND '.join(ev_clauses)}"
        )
        all_params.extend(ev_params)

        if not user_id and (not stage or stage == "storage_snapshot") and (not meter_key or meter_key in MeterKey.STORAGE_METERS):
            s_time_sql, s_time_params = _time_windows_sql("snapshot_hour", windows)
            s_clauses, s_params = ["account_id = %s", s_time_sql], [bucket_secs, bucket_secs, account_id, *s_time_params]
            if meter_key:
                s_clauses.append(f"({_STORAGE_METER_SQL}) = %s")
                s_params.append(meter_key)
            branches.append(
                f"SELECT {_utc_bucket_sql('snapshot_hour')} AS bucket_start, "
                f"({_STORAGE_METER_SQL})::varchar AS meter_key, 1::bigint AS ev_cnt, "
                "(CASE WHEN resource_type = 'vector_index' THEN object_count ELSE logical_bytes END)::bigint AS units, "
                f"milli_credits::bigint AS mc FROM billing_storage_snapshots WHERE {' AND '.join(s_clauses)}"
            )
            all_params.extend(s_params)

        sql = (
            "SELECT bucket_start, meter_key, COALESCE(SUM(ev_cnt), 0)::bigint, "
            "COALESCE(SUM(units), 0)::bigint, COALESCE(SUM(mc), 0)::bigint "
            f"FROM ({' UNION ALL '.join(branches)}) AS combined "
            "GROUP BY bucket_start, meter_key ORDER BY bucket_start ASC, meter_key ASC"
        )
        return sql, all_params

    def query_usage(
        self, account_id: str, *, user_id: str | None = None,
        start: datetime | None = None, end: datetime | None = None, granularity: str = "day",
        limit: int = 100, cursor: str | None = None, meter_key: str | None = None, stage: str | None = None,
    ) -> dict[str, Any]:
        if granularity not in VALID_USAGE_GRANULARITIES:
            raise ValueError(f"granularity must be one of {sorted(VALID_USAGE_GRANULARITIES)}")
        if isinstance(limit, bool):
            raise ValueError("limit must be an integer")
        limit = max(1, min(1000, int(limit)))
        start_dt = ensure_utc(start) if start is not None else None
        end_dt = ensure_utc(end) if end is not None else utc_now()
        cursor_key: tuple[datetime, str, datetime] | None = None
        if granularity == "raw" and cursor is not None and cursor != "":
            cursor_key = _decode_raw_cursor(cursor)
            if end is None:
                end_dt = cursor_key[2]

        if granularity == "raw":
            events: list[dict[str, Any]] = []
            truncated, next_cursor = False, None
            if start_dt is None or start_dt <= end_dt:
                with self._connection(write=False) as conn:
                    with conn.cursor() as cur:
                        self._bind_tenant(cur, account_id)
                        clauses, params = _build_time_filter(
                            account_id, "occurred_at", lo=start_dt, hi=end_dt,
                            user_id=user_id, meter_key=meter_key, stage=stage,
                        )
                        if cursor_key is not None:
                            clauses.append("(occurred_at < %s OR (occurred_at = %s AND event_id < %s))")
                            params.extend([cursor_key[0], cursor_key[0], cursor_key[1]])
                        params.append(limit + 1)
                        cur.execute(
                            f"SELECT {_CREDIT_EVENT_COLUMNS} FROM billing_credit_events "
                            f"WHERE {' AND '.join(clauses)} ORDER BY occurred_at DESC, event_id DESC LIMIT %s",
                            params,
                        )
                        rows = cur.fetchall() or []
                        truncated, page_rows = len(rows) > limit, rows[:limit]
                        events = [event.to_dict() for event in map(_credit_event_from_row, page_rows)]
                        if truncated and page_rows:
                            next_cursor = _encode_raw_cursor(ensure_utc(page_rows[-1][2]), str(page_rows[-1][0]), end_dt)
            return {
                "account_id": account_id,
                "period": {"from": iso_utc(start_dt) if start_dt else None, "to": iso_utc(end_dt)},
                "granularity": "raw",
                "events": events,
                "count": len(events),
                "limit": limit,
                "truncated": truncated,
                "next_cursor": next_cursor,
            }

        buckets: dict[str, dict[str, Any]] = {}
        total_milli = 0
        if (start_dt is None or start_dt <= end_dt) and not (meter_key and meter_key.startswith("internal.")):
            sql, params = self._build_usage_union_query(
                account_id=account_id, user_id=user_id, meter_key=meter_key,
                stage=stage, granularity=granularity, start_dt=start_dt, end_dt=end_dt,
            )
            with self._connection(write=False) as conn:
                with conn.cursor() as cur:
                    self._bind_tenant(cur, account_id)
                    cur.execute(sql, params)
                    for bstart, mkey, ev_cnt, units, mc in cur.fetchall() or []:
                        total_milli += self._merge_bucket_row(
                            buckets, bstart, str(mkey), int(ev_cnt or 0), int(units or 0), int(mc or 0)
                        )

        series = [
            {
                "bucket_start": b["bucket_start"],
                "events": b["events"],
                "input_units": b["input_units"],
                "milli_credits": b["milli_credits"],
                "credits": milli_credits_to_credits(b["milli_credits"]),
                "by_meter": {k: milli_credits_to_credits(v) for k, v in sorted(b["by_meter"].items())},
            }
            for _, b in sorted(buckets.items())
        ]
        return {
            "account_id": account_id,
            "period": {"from": iso_utc(start_dt) if start_dt else None, "to": iso_utc(end_dt)},
            "granularity": granularity,
            "total_milli_credits": total_milli,
            "total_credits": milli_credits_to_credits(total_milli),
            "series": series,
        }

    def query_storage(self, account_id: str, *, start: datetime | None = None, end: datetime | None = None) -> dict[str, Any]:
        start_dt = ensure_utc(start) if start is not None else None
        end_dt = ensure_utc(end) if end is not None else utc_now()
        snaps: list[dict[str, Any]] = []
        if start_dt is None or start_dt <= end_dt:
            with self._connection(write=False) as conn:
                with conn.cursor() as cur:
                    self._bind_tenant(cur, account_id)
                    clauses, params = _build_time_filter(account_id, "snapshot_hour", lo=start_dt, hi=end_dt)
                    cur.execute(
                        "SELECT snapshot_hour, account_id, owner_space, resource_type, object_count, "
                        "logical_bytes, estimated_index_bytes, milli_credits, created_at "
                        f"FROM billing_storage_snapshots WHERE {' AND '.join(clauses)} "
                        "ORDER BY snapshot_hour ASC, resource_type ASC, owner_space ASC",
                        params,
                    )
                    for row in cur.fetchall() or []:
                        snaps.append(
                            StorageSnapshot(
                                snapshot_hour=ensure_utc(row[0]), account_id=str(row[1]),
                                owner_space=str(row[2] or "*"), resource_type=str(row[3]),
                                object_count=int(row[4] or 0), logical_bytes=int(row[5] or 0),
                                estimated_index_bytes=int(row[6] or 0), milli_credits=int(row[7] or 0),
                                created_at=ensure_utc(row[8]),
                            ).to_dict()
                        )

        latest_by_type: dict[str, dict[str, Any]] = {}
        total_milli = 0
        for item in snaps:
            total_milli += int(item["milli_credits"])
            rtype = str(item["resource_type"])
            existing = latest_by_type.get(rtype)
            if existing is None or item["snapshot_hour"] > existing["snapshot_hour"]:
                latest_by_type[rtype] = dict(item)
            elif item["snapshot_hour"] == existing["snapshot_hour"]:
                existing["owner_space"] = "*"
                existing["object_count"] = int(existing["object_count"]) + int(item["object_count"])
                existing["logical_bytes"] = int(existing["logical_bytes"]) + int(item["logical_bytes"])
                existing["estimated_index_bytes"] = int(existing["estimated_index_bytes"]) + int(item["estimated_index_bytes"])
                existing["milli_credits"] = int(existing["milli_credits"]) + int(item["milli_credits"])
                existing["credits"] = milli_credits_to_credits(existing["milli_credits"])
                if item["created_at"] > existing["created_at"]:
                    existing["created_at"] = item["created_at"]
        return {
            "account_id": account_id,
            "period": {"from": iso_utc(start_dt) if start_dt else None, "to": iso_utc(end_dt)},
            "total_storage_milli_credits": total_milli,
            "total_storage_credits": milli_credits_to_credits(total_milli),
            "current": latest_by_type,
            "snapshots": snaps,
        }

    def get_period_credit_usage(self, account_id: str, *, start: datetime, end: datetime) -> int:
        summary = self.query_summary(account_id, start=start, end=end, group_by="meter")
        return int(summary["total_milli_credits"])
