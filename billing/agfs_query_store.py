"""AGFS BillingStore query, cost-margin, rate-card, reconciliation, and ledger mixin."""

from __future__ import annotations

import base64
import json
import re
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from billing.models import (
    MILLI_CREDITS_PER_CREDIT,
    AccountSubscription,
    BillingPlan,
    CreditLedgerEntry,
    RateCardRule,
    StorageSnapshot,
    TokenKind,
    ensure_utc,
    iso_utc,
    micros_to_amount,
    milli_credits_to_credits,
    utc_now,
    validate_milli_credits,
)
from billing.rate_edit import RateCardEdit
from billing.store import (
    VALID_COST_MARGIN_GROUP_BY,
    VALID_SUMMARY_GROUP_BY,
    VALID_USAGE_GRANULARITIES,
    floor_day,
    floor_hour,
    sanitize_customer_payload,
)


def _date_key(dt: datetime) -> str: return ensure_utc(dt).strftime("%Y-%m-%d")
def _month_key(dt: datetime) -> str: return ensure_utc(dt).strftime("%Y-%m")
def _group_field_name(group_by: str) -> str:
    return {"meter": "meter_key", "stage": "stage", "user": "user_id", "agent": "agent_id", "session": "session_id"}[group_by]
def _snapshot_units(snap: dict[str, Any]) -> int:
    return int(snap.get("object_count", 0)) if snap.get("resource_type") == "vector_index" else int(snap.get("logical_bytes", 0))


def _encode_cursor(ts: datetime, item_id: str, cutoff_end: datetime | None = None, tie_key: str | None = None) -> str:
    payload: dict[str, str] = {"t": iso_utc(ts), "id": item_id}
    if cutoff_end is not None:
        payload["e"] = iso_utc(cutoff_end)
    if tie_key is not None:
        payload["k"] = tie_key
    return base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: Any, *, allow_cutoff: bool = False, require_tie: bool = False) -> tuple[datetime, str, datetime | None, str]:
    if not isinstance(cursor, str) or not cursor:
        raise ValueError("invalid cursor")
    try:
        data = json.loads(base64.urlsafe_b64decode((cursor + "=" * (-len(cursor) % 4)).encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise ValueError("invalid cursor") from exc
    if not isinstance(data, dict):
        raise ValueError("invalid cursor")
    ts_raw, id_raw, end_raw, tie_raw = data.get("t"), data.get("id"), data.get("e"), data.get("k")
    if not (isinstance(ts_raw, str) and isinstance(id_raw, str) and (bool(id_raw) or require_tie)) or (require_tie and not isinstance(tie_raw, str)) or (tie_raw is not None and not isinstance(tie_raw, str)):
        raise ValueError("invalid cursor")
    try:
        return ensure_utc(ts_raw), id_raw, (ensure_utc(end_raw) if (allow_cutoff and isinstance(end_raw, str) and end_raw) else None), (tie_raw or "")
    except Exception as exc:
        raise ValueError("invalid cursor") from exc


def _require_limit(limit: Any) -> int:
    if isinstance(limit, bool):
        raise ValueError("limit must be an integer")
    return max(1, min(1000, int(limit)))


_PRICING_DEFAULTS = {"billing_mode": "managed", "plan_id": "free", "rate_card_id": "default"}
_SUBSCRIPTION_PRICING = ("billing_mode", "plan_id")
_PricingHistory = list[tuple[datetime | None, tuple[str, ...]]]
_RATE_CATALOG_PREFIX = re.compile(rb'^\{"revision":"([0-9a-f]{32})","rules":')
_RATE_CATALOG_PREFIX_SIZE = len(b'{"revision":"","rules":') + 32


def _pricing_value(payload: dict[str, Any], fields: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(str(payload.get(field) or _PRICING_DEFAULTS[field]) for field in fields)


def _pricing_history(payload: dict[str, Any] | None, fields: tuple[str, ...]) -> _PricingHistory:
    if payload is None:
        return []
    if not isinstance(payload, dict):
        raise ValueError("corrupted AGFS pricing record")
    current = _pricing_value(payload, fields)
    if "_pricing_history" not in payload:
        return [(None, current)]
    rows = payload["_pricing_history"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("corrupted AGFS pricing history")
    history: _PricingHistory = []
    for row in rows:
        if not isinstance(row, list) or len(row) != 2:
            raise ValueError("corrupted AGFS pricing revision")
        timestamp, values = row
        if (timestamp is not None and not isinstance(timestamp, str)) or (
            not isinstance(values, list) or len(values) != len(fields)
            or not all(isinstance(value, str) and value for value in values)
        ):
            raise ValueError("corrupted AGFS pricing revision")
        effective_at = ensure_utc(timestamp) if timestamp is not None else None
        if history:
            previous = history[-1][0]
            if effective_at is None or (previous is not None and effective_at <= previous):
                raise ValueError("corrupted AGFS pricing revision order")
        history.append((effective_at, tuple(values)))
    if history[-1][1] != current:
        raise ValueError("AGFS pricing history does not match current pricing")
    return history


def _save_pricing_history(
    payload: dict[str, Any], history: _PricingHistory, fields: tuple[str, ...], now: datetime,
) -> None:
    current = _pricing_value(payload, fields)
    if not history or history[-1][1] != current:
        previous = history[-1][0] if history else None
        if previous is not None:
            now = max(now, previous + timedelta(microseconds=1))
        history = [*history, (now, current)]
    payload["_pricing_history"] = [
        [iso_utc(timestamp) if timestamp is not None else None, list(values)]
        for timestamp, values in history
    ]


def _effective_pricing(history: _PricingHistory, at: datetime) -> tuple[str, ...] | None:
    for effective_at, values in reversed(history):
        if effective_at is None or effective_at <= at:
            return values
    return None


class _AGFSBillingQueryMixin:
    """Query, ROOT cost-margin, rate-card, reconciliation, and Phase-2 ledger methods."""

    def _pending_ledger_path(self, account_id: str) -> str:
        return f"{self._account_dir(account_id)}/_pending_ledger.json"

    def _clear_pending_ledger(self, path: str) -> None:
        if self._stream_lease(path) is not None:
            self._write_json(path, {"settled": True})
        else:
            self._remove_if_present(path)

    @staticmethod
    def _valid_seq(val: Any) -> int | None:
        return val if isinstance(val, int) and not isinstance(val, bool) and val > 0 else None

    def _read_clean_jsonl_file_unlocked(self, path: str) -> tuple[list[dict[str, Any]], bool]:
        p_raw, b_raw = self._read_exact_bytes(path), self._read_exact_bytes(path + ".bak")
        if p_raw is None and b_raw is None:
            return [], True
        p_res = self._parse_jsonl_bytes(p_raw) if (p_raw and p_raw.strip()) else None
        b_res = self._parse_jsonl_bytes(b_raw) if (b_raw and b_raw.strip()) else None
        if p_res is not None and not p_res[1]:
            return p_res[0], True
        if b_res is not None and not b_res[1]:
            return b_res[0], True
        return [], False

    def _read_clean_ledger_rows_unlocked(self, account_id: str) -> tuple[list[dict[str, Any]], bool]:
        ldir = f"{self._account_dir(account_id)}/ledger"
        rows: list[dict[str, Any]] = []
        for fname in self._list_dir_names(ldir):
            if not fname.endswith(".jsonl"):
                continue
            shard_rows, clean = self._read_clean_jsonl_file_unlocked(f"{ldir}/{fname}")
            if not clean:
                return [], False
            rows.extend(shard_rows)
        return rows, True

    def _recover_ledger_unlocked(self, account_id: str) -> None:
        p = self._pending_ledger_path(account_id)
        if self._read_bytes(p) is None:
            return
        raw = self._read_json(p, None)
        if raw == {"settled": True}:
            return
        sub_path = self._subscription_path(account_id)
        sub_raw = self._read_dict_or_raise_corrupt(sub_path, "subscription")
        history = _pricing_history(sub_raw, _SUBSCRIPTION_PRICING)
        recorded_row: dict[str, Any] | None = None
        valid_marker = isinstance(raw, dict) and all(isinstance(raw.get(k), str) and bool(raw[k].strip()) for k in ("ledger_id", "idempotency_key", "month_key"))
        pending_sub = raw.get("sub") if valid_marker else None
        pending_history = _pricing_history(pending_sub, _SUBSCRIPTION_PRICING) if isinstance(pending_sub, dict) else []
        if valid_marker:
            lid, ikey, mkey, exp_seq = raw["ledger_id"], raw["idempotency_key"], raw["month_key"], self._valid_seq(raw.get("commit_seq"))
            lpath = self._ledger_path(account_id, mkey)
            shard_rows, shard_clean = self._read_clean_jsonl_file_unlocked(lpath)
            if not shard_clean:
                raise ValueError(f"corrupted ledger shard: {lpath}")
            for row in shard_rows:
                if str(row.get("ledger_id") or "") == lid and str(row.get("idempotency_key") or "") == ikey and (exp_seq is None or self._valid_seq(row.get("_commit_seq")) == exp_seq):
                    recorded_row = row
                    break
        else:
            all_rows, clean = self._read_clean_ledger_rows_unlocked(account_id)
            if not clean or not all_rows:
                raise ValueError(f"corrupted pending ledger state: {p}")
            seen_seqs: set[int] = set()
            latest_seq = 0
            for row in all_rows:
                seq = self._valid_seq(row.get("_commit_seq"))
                if seq is None or seq in seen_seqs:
                    raise ValueError(f"corrupted pending ledger state: {p}")
                seen_seqs.add(seq)
                if seq > latest_seq:
                    latest_seq, recorded_row = seq, row
            if sub_raw is not None and (sub_seq := self._valid_seq(sub_raw.get("_ledger_seq"))) is not None and latest_seq < sub_seq:
                raise ValueError(f"corrupted pending ledger state: {p}")

        if recorded_row is not None:
            if valid_marker and not self._read_clean_ledger_rows_unlocked(account_id)[1]:
                raise ValueError(f"corrupted ledger history for account: {account_id}")
            new_bal, rec_seq = int(recorded_row.get("balance_after", 0)), self._valid_seq(recorded_row.get("_commit_seq"))
            if len(pending_history) > len(history):
                sub_raw, history = pending_sub, pending_history
            if sub_raw is None:
                self._ensure_plan_exists("free", "managed")
            base_sub = AccountSubscription.from_dict(sub_raw) if sub_raw is not None else AccountSubscription(account_id=account_id)
            repaired = replace(base_sub, milli_credit_balance=new_bal, quota_overrides=dict(base_sub.quota_overrides), updated_at=utc_now())
            sub_payload = repaired.to_dict()
            prev_seq = self._valid_seq(sub_raw.get("_ledger_seq")) if isinstance(sub_raw, dict) else None
            if (seqs := [s for s in (rec_seq, prev_seq) if s is not None]):
                sub_payload["_ledger_seq"] = max(seqs)
            _save_pricing_history(sub_payload, history, _SUBSCRIPTION_PRICING, repaired.updated_at)
            self._write_json(sub_path, sub_payload)
            self._rebuild_idempotency_namespace_unlocked(account_id, "ledger")
            self._rebuild_idempotency_namespace_unlocked(account_id, "ledger_id")
        self._clear_pending_ledger(p)

    def _read_dict_or_raise_corrupt(self, path: str, label: str) -> dict[str, Any] | None:
        if self._read_bytes(path) is None:
            return None
        parsed = self._read_json(path, None)
        if not isinstance(parsed, dict):
            raise ValueError(f"corrupted {label} file: {path}")
        return parsed

    # Tenant queries

    def query_summary(
        self, account_id: str, *, user_id: str | None = None,
        start: datetime | None = None, end: datetime | None = None, group_by: str = "meter",
    ) -> dict[str, Any]:
        if group_by not in VALID_SUMMARY_GROUP_BY:
            raise ValueError(f"group_by must be one of {sorted(VALID_SUMMARY_GROUP_BY)}")
        field_name = _group_field_name(group_by)
        start_dt, end_dt = (ensure_utc(start) if start is not None else None), (ensure_utc(end) if end is not None else utc_now())
        groups: dict[str, dict[str, int]] = defaultdict(lambda: {"events": 0, "input_units": 0, "milli_credits": 0})
        total_milli = total_events = 0

        if start_dt is None or start_dt <= end_dt:
            with self._account_lock(account_id):
                self._recover_pending_unlocked(account_id)
                for ev in self._read_credit_events_range_unlocked(account_id, start_dt, end_dt):
                    if user_id and str(ev.get("user_id") or "") != user_id:
                        continue
                    g = groups[str(ev.get(field_name) or "")]
                    milli = int(ev.get("milli_credits", 0))
                    g["events"] += 1
                    g["input_units"] += int(ev.get("input_units", 0))
                    g["milli_credits"] += milli
                    total_milli += milli
                    total_events += 1
                if not user_id and group_by != "session":
                    for snap in self._read_storage_snapshots_range_unlocked(account_id, start_dt, end_dt):
                        mkey = str(snap.get("meter_key") or StorageSnapshot.from_dict(snap).meter_key)
                        g = groups[mkey if group_by == "meter" else ("storage_snapshot" if group_by == "stage" else "")]
                        milli = int(snap.get("milli_credits", 0))
                        g["events"] += 1
                        g["input_units"] += _snapshot_units(snap)
                        g["milli_credits"] += milli
                        total_milli += milli
                        total_events += 1

        breakdown = [
            {field_name: key, "events": stats["events"], "input_units": stats["input_units"], "milli_credits": stats["milli_credits"], "credits": milli_credits_to_credits(stats["milli_credits"])}
            for key, stats in sorted(groups.items(), key=lambda kv: (-kv[1]["milli_credits"], kv[0]))
        ]
        result: dict[str, Any] = {
            "account_id": account_id, "period": {"from": iso_utc(start_dt) if start_dt else None, "to": iso_utc(end_dt)},
            "group_by": group_by, "total_credits": milli_credits_to_credits(total_milli),
            "total_milli_credits": total_milli, "event_count": total_events, "breakdown": breakdown,
        }
        if user_id:
            result["user_id"] = user_id
        return result

    def query_usage(
        self, account_id: str, *, user_id: str | None = None, start: datetime | None = None,
        end: datetime | None = None, granularity: str = "day", limit: int = 100,
        cursor: str | None = None, meter_key: str | None = None, stage: str | None = None,
    ) -> dict[str, Any]:
        if granularity not in VALID_USAGE_GRANULARITIES:
            raise ValueError(f"granularity must be one of {sorted(VALID_USAGE_GRANULARITIES)}")
        limit = _require_limit(limit)
        start_dt = ensure_utc(start) if start is not None else None
        cursor_key = _decode_cursor(cursor, allow_cutoff=True, require_tie=(granularity == "raw")) if (cursor is not None and cursor != "") else None
        end_dt = ensure_utc(end) if end is not None else (cursor_key[2] if (cursor_key is not None and cursor_key[2] is not None) else utc_now())

        if granularity == "raw":
            collected: list[tuple[datetime, str, str, dict[str, Any]]] = []
            eff_end = min(end_dt, cursor_key[0]) if cursor_key is not None else end_dt
            if start_dt is None or start_dt <= eff_end:
                min_day, max_day = (_date_key(start_dt) if start_dt is not None else None), _date_key(eff_end)
                with self._account_lock(account_id):
                    self._recover_pending_unlocked(account_id)
                    cdir = f"{self._account_dir(account_id)}/credit_events"
                    day_files = sorted(
                        (f for f in self._list_dir_names(cdir) if f.endswith(".jsonl") and (min_day is None or f[:-6] >= min_day) and f[:-6] <= max_day),
                        reverse=True,
                    )
                    for fname in day_files:
                        day_rows: list[tuple[datetime, str, str, dict[str, Any]]] = []
                        for ev in self._read_jsonl(f"{cdir}/{fname}"):
                            ts = ensure_utc(ev.get("occurred_at"))
                            if (start_dt and ts < start_dt) or ts > end_dt:
                                continue
                            if (user_id and str(ev.get("user_id") or "") != user_id) or (meter_key and str(ev.get("meter_key") or "") != meter_key) or (stage and str(ev.get("stage") or "") != stage):
                                continue
                            eid, ikey = str(ev.get("event_id") or ""), str(ev.get("idempotency_key") or "")
                            if cursor_key is not None and (ts, eid, ikey) >= (cursor_key[0], cursor_key[1], cursor_key[3]):
                                continue
                            day_rows.append((ts, eid, ikey, ev))
                        day_rows.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
                        collected.extend(day_rows[: limit + 1 - len(collected)])
                        if len(collected) > limit:
                            break
            truncated, page_items = len(collected) > limit, collected[:limit]
            page = [sanitize_customer_payload(item[3]) for item in page_items]
            next_cursor = _encode_cursor(page_items[-1][0], page_items[-1][1], end_dt, tie_key=page_items[-1][2]) if truncated and page_items else None
            return {
                "account_id": account_id, "period": {"from": iso_utc(start_dt) if start_dt else None, "to": iso_utc(end_dt)},
                "granularity": "raw", "events": page, "count": len(page), "limit": limit, "truncated": truncated, "next_cursor": next_cursor,
            }

        floor_fn = floor_hour if granularity == "hour" else floor_day
        buckets: dict[str, dict[str, Any]] = {}
        total_milli = 0
        if start_dt is None or start_dt <= end_dt:
            with self._account_lock(account_id):
                self._recover_pending_unlocked(account_id)
                for ev in self._read_credit_events_range_unlocked(account_id, start_dt, end_dt):
                    mkey = str(ev.get("meter_key") or "")
                    if (user_id and str(ev.get("user_id") or "") != user_id) or (meter_key and mkey != meter_key) or (stage and str(ev.get("stage") or "") != stage):
                        continue
                    bstart = iso_utc(floor_fn(ensure_utc(ev.get("occurred_at"))))
                    b = buckets.setdefault(bstart, {"bucket_start": bstart, "events": 0, "input_units": 0, "milli_credits": 0, "by_meter": defaultdict(int)})
                    mc = int(ev.get("milli_credits", 0))
                    b["events"] += 1
                    b["input_units"] += int(ev.get("input_units", 0))
                    b["milli_credits"] += mc
                    b["by_meter"][mkey] += mc
                    total_milli += mc
                if not user_id and (not stage or stage == "storage_snapshot"):
                    for snap in self._read_storage_snapshots_range_unlocked(account_id, start_dt, end_dt):
                        mkey = str(snap.get("meter_key") or StorageSnapshot.from_dict(snap).meter_key)
                        if meter_key and mkey != meter_key:
                            continue
                        bstart = iso_utc(floor_fn(ensure_utc(snap.get("snapshot_hour"))))
                        b = buckets.setdefault(bstart, {"bucket_start": bstart, "events": 0, "input_units": 0, "milli_credits": 0, "by_meter": defaultdict(int)})
                        mc = int(snap.get("milli_credits", 0))
                        b["events"] += 1
                        b["input_units"] += _snapshot_units(snap)
                        b["milli_credits"] += mc
                        b["by_meter"][mkey] += mc
                        total_milli += mc

        series = [
            {
                "bucket_start": b["bucket_start"], "events": b["events"], "input_units": b["input_units"],
                "milli_credits": b["milli_credits"], "credits": milli_credits_to_credits(b["milli_credits"]),
                "by_meter": {k: milli_credits_to_credits(v) for k, v in sorted(b["by_meter"].items())},
            }
            for b in (buckets[k] for k in sorted(buckets))
        ]
        return {
            "account_id": account_id, "period": {"from": iso_utc(start_dt) if start_dt else None, "to": iso_utc(end_dt)},
            "granularity": granularity, "total_milli_credits": total_milli, "total_credits": milli_credits_to_credits(total_milli), "series": series,
        }

    def query_storage(self, account_id: str, *, start: datetime | None = None, end: datetime | None = None) -> dict[str, Any]:
        start_dt, end_dt = (ensure_utc(start) if start is not None else None), (ensure_utc(end) if end is not None else utc_now())
        snaps: list[dict[str, Any]] = []
        if start_dt is None or start_dt <= end_dt:
            with self._account_lock(account_id):
                snaps = self._read_storage_snapshots_range_unlocked(account_id, start_dt, end_dt)
        snaps.sort(key=lambda r: (ensure_utc(r.get("snapshot_hour")), str(r.get("resource_type") or ""), str(r.get("owner_space") or "*")))
        latest_hour: dict[str, datetime] = {}
        latest_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
        total_milli = 0
        for row in snaps:
            total_milli += int(row.get("milli_credits", 0))
            rtype, ts = str(row.get("resource_type") or ""), ensure_utc(row.get("snapshot_hour"))
            prev_ts = latest_hour.get(rtype)
            if prev_ts is None or ts > prev_ts:
                latest_hour[rtype], latest_rows[rtype] = ts, [row]
            elif ts == prev_ts:
                latest_rows[rtype].append(row)
        current: dict[str, dict[str, Any]] = {}
        for rtype, rows in latest_rows.items():
            if len(rows) == 1:
                current[rtype] = rows[0]
            else:
                m_sum = sum(int(r.get("milli_credits", 0)) for r in rows)
                current[rtype] = {
                    **rows[0], "owner_space": "*", "object_count": sum(int(r.get("object_count", 0)) for r in rows),
                    "logical_bytes": sum(int(r.get("logical_bytes", 0)) for r in rows),
                    "estimated_index_bytes": sum(int(r.get("estimated_index_bytes", 0)) for r in rows),
                    "milli_credits": m_sum, "credits": milli_credits_to_credits(m_sum),
                }
        return {
            "account_id": account_id, "period": {"from": iso_utc(start_dt) if start_dt else None, "to": iso_utc(end_dt)},
            "total_storage_milli_credits": total_milli, "total_storage_credits": milli_credits_to_credits(total_milli),
            "current": current, "snapshots": snaps,
        }

    # ROOT cost-margin analysis

    def query_cost_margin(
        self, *, account_id: str | None = None, start: datetime | None = None,
        end: datetime | None = None, group_by: str = "account", credit_price_micros: int = 1000,
    ) -> dict[str, Any]:
        if group_by not in VALID_COST_MARGIN_GROUP_BY:
            raise ValueError(f"group_by must be one of {sorted(VALID_COST_MARGIN_GROUP_BY)}")
        if isinstance(credit_price_micros, bool) or not isinstance(credit_price_micros, int) or credit_price_micros < 0:
            raise ValueError("credit_price_micros must be a non-negative integer")
        start_dt = ensure_utc(start) if start is not None else None
        end_dt = ensure_utc(end) if end is not None else utc_now()

        groups: dict[str, dict[str, Any]] = {}

        def _ensure_group(gkey: str) -> dict[str, Any]:
            if gkey not in groups:
                groups[gkey] = {
                    group_by: gkey, "billed_milli_credits": 0, "internal_cost_micros": 0,
                    "llm_input_tokens": 0, "llm_output_tokens": 0, "llm_cache_read_tokens": 0,
                    "llm_cache_write_tokens": 0, "embed_tokens": 0, "local_cache_hits": 0,
                    "estimated_events": 0, "credit_events": 0, "provider_events": 0,
                }
            return groups[gkey]

        token_fields = {
            TokenKind.LLM_INPUT: "llm_input_tokens", TokenKind.LLM_OUTPUT: "llm_output_tokens",
            TokenKind.LLM_CACHE_READ: "llm_cache_read_tokens", TokenKind.LLM_CACHE_WRITE: "llm_cache_write_tokens",
            TokenKind.EMBED: "embed_tokens",
        }
        total_billed_milli = total_cost_micros = 0
        total_tokens_by_kind: dict[str, int] = defaultdict(int)
        non_usd: set[str] = set()

        if start_dt is None or start_dt <= end_dt:
            accounts = sorted(set([account_id] if account_id else self.list_known_accounts()))
            for acct in accounts:
                with self._account_lock(acct):
                    self._recover_pending_unlocked(acct)
                    cost_rows = self._read_internal_cost_events_range_unlocked(acct, start_dt, end_dt)
                    for cev in cost_rows:
                        code = str(cev.get("currency") or "USD").strip().upper() or "USD"
                        if code != "USD":
                            non_usd.add(code)
                    if non_usd:
                        continue
                    for ev in self._read_credit_events_range_unlocked(acct, start_dt, end_dt):
                        milli = int(ev.get("milli_credits", 0))
                        total_billed_milli += milli
                        gkey = acct if group_by == "account" else (str(ev.get("stage") or "unknown") if group_by == "stage" else "__credits__")
                        b = _ensure_group(gkey)
                        b["billed_milli_credits"] += milli
                        b["credit_events"] += 1
                    for snap in self._read_storage_snapshots_range_unlocked(acct, start_dt, end_dt):
                        milli = int(snap.get("milli_credits", 0))
                        total_billed_milli += milli
                        gkey = acct if group_by == "account" else ("storage_snapshot" if group_by == "stage" else "__storage__")
                        b = _ensure_group(gkey)
                        b["billed_milli_credits"] += milli
                        b["credit_events"] += 1
                    for cev in cost_rows:
                        cmicros, toks = int(cev.get("internal_cost_micros", 0)), int(cev.get("tokens", 0))
                        tkind = str(cev.get("token_kind") or "")
                        total_cost_micros += cmicros
                        total_tokens_by_kind[tkind] += toks
                        gkey = acct if group_by == "account" else (str(cev.get("stage") or "unknown") if group_by == "stage" else str(cev.get("model") or "unknown"))
                        b = _ensure_group(gkey)
                        b["internal_cost_micros"] += cmicros
                        b["provider_events"] += 1
                        if cev.get("local_cache_hit"):
                            b["local_cache_hits"] += 1
                        if cev.get("estimated"):
                            b["estimated_events"] += 1
                        if (field := token_fields.get(tkind)) is not None:
                            b[field] += toks

        if non_usd:
            raise ValueError("query_cost_margin only supports USD internal costs; unsupported currencies: " + ", ".join(sorted(non_usd)))

        def _finalize(row: dict[str, Any]) -> dict[str, Any]:
            bm, cost = int(row["billed_milli_credits"]), int(row["internal_cost_micros"])
            rev = (bm * credit_price_micros + MILLI_CREDITS_PER_CREDIT // 2) // MILLI_CREDITS_PER_CREDIT
            margin = rev - cost
            return {
                **row, "billed_credits": milli_credits_to_credits(bm),
                "estimated_revenue_micros": rev, "estimated_revenue": micros_to_amount(rev),
                "internal_cost": micros_to_amount(cost), "gross_margin_micros": margin,
                "gross_margin": micros_to_amount(margin), "gross_margin_pct": round((margin / rev) * 100.0, 2) if rev > 0 else None,
            }

        breakdown = [_finalize(item) for item in sorted(groups.values(), key=lambda r: (-int(r["internal_cost_micros"]), -int(r["billed_milli_credits"]), str(r[group_by])))]
        total_rev = (total_billed_milli * credit_price_micros + MILLI_CREDITS_PER_CREDIT // 2) // MILLI_CREDITS_PER_CREDIT
        total_margin = total_rev - total_cost_micros
        return {
            "scope": {"account_id": account_id or "*"}, "period": {"from": iso_utc(start_dt) if start_dt else None, "to": iso_utc(end_dt)},
            "group_by": group_by, "currency": "USD", "credit_price_micros": credit_price_micros,
            "totals": {
                "billed_milli_credits": total_billed_milli, "billed_credits": milli_credits_to_credits(total_billed_milli),
                "estimated_revenue_micros": total_rev, "estimated_revenue": micros_to_amount(total_rev),
                "internal_cost_micros": total_cost_micros, "internal_cost": micros_to_amount(total_cost_micros),
                "gross_margin_micros": total_margin, "gross_margin": micros_to_amount(total_margin),
                "gross_margin_pct": round((total_margin / total_rev) * 100.0, 2) if total_rev > 0 else None,
                "tokens": dict(total_tokens_by_kind),
            },
            "breakdown": breakdown,
        }

    # Rate cards

    def _read_rate_catalog_prefix(self) -> bytes | None:
        path = self._rate_cards_path()
        prefix = self._read_exact_bytes(path, size=_RATE_CATALOG_PREFIX_SIZE)
        return prefix if prefix is not None else self._read_exact_bytes(path + ".bak", size=_RATE_CATALOG_PREFIX_SIZE)

    def _write_rate_catalog(self, payload: dict[str, Any]) -> str:
        revision = uuid4().hex
        catalog = {"revision": revision}
        catalog.update({key: value for key, value in payload.items() if key != "revision"})
        self._write_json(self._rate_cards_path(), catalog)
        return revision

    def get_rate_catalog_revision(self) -> str | None:
        with self._pricing_config_read_lock():
            prefix = self._read_rate_catalog_prefix()
        if prefix is None:
            return None
        if match := _RATE_CATALOG_PREFIX.match(prefix):
            return match.group(1).decode("ascii")
        with self._pricing_config_lock():
            if match := _RATE_CATALOG_PREFIX.match(self._read_rate_catalog_prefix() or b""):
                return match.group(1).decode("ascii")
            payload = self._read_dict_or_raise_corrupt(self._rate_cards_path(), "rate_cards")
            if payload is None:
                return None
            rules = payload.get("rules", [])
            if not isinstance(rules, list) or any(not isinstance(rule, dict) for rule in rules):
                raise ValueError("corrupted AGFS rate catalog")
            return self._write_rate_catalog({**payload, "rules": rules})

    def list_rate_edit_audit(self, account_id: str) -> list[dict[str, Any]]:
        with self._pricing_config_read_lock():
            payload = self._read_dict_or_raise_corrupt(self._rate_cards_path(), "rate_cards") or {}
        return payload.get("edit_audit", {}).get(account_id, [])

    def list_rate_cards(
        self, rate_card_id: str | None = None, *, card_kind: str | None = None, active_only: bool = False,
    ) -> list[RateCardRule]:
        with self._pricing_config_read_lock():
            payload = self._read_json(self._rate_cards_path(), {"rules": []})
        rules = [RateCardRule.from_dict(r, stored=True) for r in (payload.get("rules") or [])]
        if rate_card_id:
            rules = [r for r in rules if r.rate_card_id == rate_card_id]
        if card_kind:
            rules = [r for r in rules if r.card_kind == card_kind]
        if active_only:
            now = utc_now()
            chosen: dict[tuple[str, str, str, str, str], RateCardRule] = {}
            for rule in rules:
                eff_from, eff_to = ensure_utc(rule.effective_from), (ensure_utc(rule.effective_to) if rule.effective_to is not None else None)
                if eff_from > now or (eff_to is not None and eff_to <= now):
                    continue
                rkey = (rule.rate_card_id, rule.card_kind, rule.meter_key, rule.match_provider, rule.match_model)
                prev = chosen.get(rkey)
                if prev is None or (rule.version, eff_from) > (prev.version, ensure_utc(prev.effective_from)):
                    chosen[rkey] = rule
            rules = list(chosen.values())
        rules.sort(key=lambda r: (r.rate_card_id, r.card_kind, -r.version, r.meter_key, r.match_provider, r.match_model))
        return rules

    def publish_rate_cards(
        self, rules: list[RateCardRule], *, preserve_version: bool = False, edit: RateCardEdit | None = None,
        audit: tuple[str, dict[str, Any]] | None = None,
    ) -> int:
        if not rules and edit is None:
            raise ValueError("at least one rate card rule is required")
        with self._pricing_config_lock():
            now = utc_now()
            payload = self._read_dict_or_raise_corrupt(self._rate_cards_path(), "rate_cards") or {"rules": []}
            existing = [RateCardRule.from_dict(r, stored=True) for r in (payload.get("rules") or [])]
            if edit is not None:
                rules = [edit.replacement(existing, now)]
            target_pairs = {(r.rate_card_id, r.card_kind) for r in rules}
            target_version = (
                max(int(r.version) for r in rules) if preserve_version
                else max((int(r.version) for r in existing if (r.rate_card_id, r.card_kind) in target_pairs), default=0) + 1
            )

            prepared: list[tuple[RateCardRule, int, datetime, datetime | None]] = []
            seen_pks: set[tuple[str, int, str, str, str, str]] = set()
            for item in rules:
                ver = int(item.version) if preserve_version else target_version
                eff_from = ensure_utc(item.effective_from) if preserve_version else max(now, ensure_utc(item.effective_from))
                eff_to = ensure_utc(item.effective_to) if item.effective_to is not None else None
                if eff_to is not None and eff_to <= eff_from:
                    raise ValueError("effective_to must be after effective_from")
                pk = (item.rate_card_id, ver, item.card_kind, item.meter_key, item.match_provider, item.match_model)
                if pk in seen_pks:
                    raise ValueError(f"duplicate rate card rule in publish batch: {pk}")
                seen_pks.add(pk)
                prepared.append((item, ver, eff_from, eff_to))

            close_cutoffs = {
                (item.rate_card_id, item.card_kind, item.meter_key, item.match_provider, item.match_model): eff_from
                for item, _ver, eff_from, eff_to in prepared if (not preserve_version and eff_to is None)
            }
            by_pk: dict[tuple[str, int, str, str, str, str], RateCardRule] = {}
            for old in existing:
                cutoff = close_cutoffs.get((old.rate_card_id, old.card_kind, old.meter_key, old.match_provider, old.match_model))
                old_from = ensure_utc(old.effective_from)
                old_to = ensure_utc(old.effective_to) if old.effective_to is not None else None
                if cutoff is not None and old_from <= cutoff and (old_to is None or old_to > cutoff):
                    old = replace(old, effective_from=old_from, effective_to=cutoff)
                by_pk[(old.rate_card_id, old.version, old.card_kind, old.meter_key, old.match_provider, old.match_model)] = old

            for item, ver, eff_from, eff_to in prepared:
                new_rule = replace(item, version=ver, unit_step=max(1, int(item.unit_step)), effective_from=eff_from, effective_to=eff_to)
                by_pk[(new_rule.rate_card_id, new_rule.version, new_rule.card_kind, new_rule.meter_key, new_rule.match_provider, new_rule.match_model)] = new_rule

            payload["rules"] = [r.to_dict(stored=True) for r in by_pk.values()]
            if audit is not None:
                account_id, record = audit
                events = payload.setdefault("edit_audit", {}).setdefault(account_id, [])
                events.append({**record, "details": {**record["details"], "version": target_version}})
            self._write_rate_catalog(payload)
            return target_version

    # Bounded reconciliation & period totals

    def reconcile_rollups(
        self, *, account_id: str | None = None, start: datetime | None = None, end: datetime | None = None,
    ) -> dict[str, Any]:
        start_dt = ensure_utc(start) if start is not None else None
        end_dt = ensure_utc(end) if end is not None else None
        if start_dt is not None and end_dt is not None and start_dt > end_dt:
            return {"ok": True, "accounts_reconciled": 0, "events_replayed": 0}

        hour_lo, hour_hi = (floor_hour(start_dt) if start_dt else None), (floor_hour(end_dt) if end_dt else None)
        day_lo, day_hi = (floor_day(start_dt) if start_dt else None), (floor_day(end_dt) if end_dt else None)
        scan_hi = (day_hi + timedelta(days=1) - timedelta(microseconds=1)) if day_hi is not None else None
        bounded = start_dt is not None or end_dt is not None

        accounts = [account_id] if account_id else self.list_known_accounts()
        replayed = 0
        for acct in sorted(set(accounts)):
            with self._account_lock(acct):
                self._recover_pending_unlocked(acct)
                acct_dir = self._account_dir(acct)
                deltas = self._deltas_from_source_rows(acct, self._read_credit_events_range_unlocked(acct, day_lo, scan_hi), self._read_internal_cost_events_range_unlocked(acct, day_lo, scan_hi), self._read_storage_snapshots_range_unlocked(acct, day_lo, scan_hi))
                hour_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
                day_by_month: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for item in deltas:
                    ts = ensure_utc(item["occurred_at"])
                    h_b, d_b = floor_hour(ts), floor_day(ts)
                    in_hour = (hour_lo is None or h_b >= hour_lo) and (hour_hi is None or h_b <= hour_hi)
                    in_day = (day_lo is None or d_b >= day_lo) and (day_hi is None or d_b <= day_hi)
                    if not (in_hour or in_day):
                        continue
                    if in_hour:
                        hour_by_day[_date_key(ts)].append(item)
                    if in_day:
                        day_by_month[_month_key(ts)].append(item)
                    replayed += 1

                affected_days = set(hour_by_day) | {
                    f[:-5] for f in self._list_dir_names(f"{acct_dir}/rollups/hour")
                    if f.endswith(".json") and (not bounded or ((day_lo is None or f[:-5] >= _date_key(day_lo)) and (day_hi is None or f[:-5] <= _date_key(day_hi))))
                }
                affected_months = set(day_by_month) | {
                    f[:-5] for f in self._list_dir_names(f"{acct_dir}/rollups/day")
                    if f.endswith(".json") and (not bounded or ((day_lo is None or f[:-5] >= _month_key(day_lo)) and (day_hi is None or f[:-5] <= _month_key(day_hi))))
                }
                if affected_days or affected_months:
                    self._record_pending_unlocked(acct, days=affected_days, months=affected_months, namespaces=set())
                if not bounded:
                    for sub in ("hour", "day"):
                        for fname in self._list_dir_names(f"{acct_dir}/rollups/{sub}"):
                            self._remove_if_present(f"{acct_dir}/rollups/{sub}/{fname}")
                    for gran, grouped, path_fn in (("hour", hour_by_day, self._hour_rollup_path), ("day", day_by_month, self._day_rollup_path)):
                        for shard in sorted(grouped):
                            self._write_json(path_fn(acct, shard), self._accumulate_into_table({}, acct, gran, grouped[shard]))
                else:
                    for gran, shards, grouped, b_lo, b_hi, path_fn, rebuild_fn in (
                        ("hour", affected_days, hour_by_day, hour_lo, hour_hi, self._hour_rollup_path, self._rebuild_hour_rollup_day_unlocked),
                        ("day", affected_months, day_by_month, day_lo, day_hi, self._day_rollup_path, self._rebuild_day_rollup_month_unlocked),
                    ):
                        for shard in sorted(shards):
                            fpath = path_fn(acct, shard)
                            table = self._read_json_strict(fpath)
                            if not isinstance(table, dict) or any(not isinstance(v, dict) or not v.get("bucket_start") for v in table.values()):
                                rebuild_fn(acct, shard)
                                continue
                            kept = {k: v for k, v in table.items() if (b_lo is not None and ensure_utc(v.get("bucket_start")) < b_lo) or (b_hi is not None and ensure_utc(v.get("bucket_start")) > b_hi)}
                            if shard in grouped:
                                self._write_json(fpath, self._accumulate_into_table(kept, acct, gran, grouped[shard]))
                            elif len(kept) != len(table):
                                self._write_json(fpath, kept) if kept else self._remove_if_present(fpath)
                self._remove_if_present(self._pending_path(acct))
        return {"ok": True, "accounts_reconciled": len(set(accounts)), "events_replayed": replayed}

    def get_period_credit_usage(self, account_id: str, *, start: datetime, end: datetime) -> int:
        return int(self.query_summary(account_id, start=start, end=end, group_by="meter")["total_milli_credits"])

    # Plans, subscriptions, and append-only credit ledger

    def _read_plans_unlocked(self) -> dict[str, Any]:
        payload = self._read_dict_or_raise_corrupt(self._plans_path(), "plans") or {}
        plans = payload.get("plans", {})
        if not isinstance(plans, dict) or any(not isinstance(plan, dict) for plan in plans.values()):
            raise ValueError("corrupted AGFS plans")
        return plans

    def _write_plan_unlocked(self, plan: BillingPlan, plans: dict[str, Any]) -> None:
        history = _pricing_history(plans.get(plan.plan_id), ("rate_card_id",))
        payload = plan.to_dict()
        _save_pricing_history(payload, history, ("rate_card_id",), utc_now())
        plans[plan.plan_id] = payload
        self._write_json(self._plans_path(), {"plans": plans})

    def _ensure_plan_exists(self, plan_id: str, billing_mode: str) -> None:
        with self._pricing_config_lock():
            plans = self._read_plans_unlocked()
            if plan_id not in plans:
                self._write_plan_unlocked(BillingPlan(plan_id=plan_id, name=plan_id.title(), billing_mode=billing_mode), plans)
            else:
                _pricing_history(plans[plan_id], ("rate_card_id",))

    def upsert_plan(self, plan: BillingPlan, *, only_if_absent: bool = False) -> BillingPlan:
        plan.validate_quota()
        with self._pricing_config_lock():
            plans = self._read_plans_unlocked()
            if only_if_absent and (existing := plans.get(plan.plan_id)) is not None:
                return BillingPlan.from_dict(existing)
            self._write_plan_unlocked(plan, plans)
        return plan

    def get_plan(self, plan_id: str) -> BillingPlan | None:
        with self._config_lock:
            raw = (self._read_json(self._plans_path(), {"plans": {}}).get("plans") or {}).get(plan_id)
        return BillingPlan.from_dict(raw) if isinstance(raw, dict) else None

    def list_plans(self) -> list[BillingPlan]:
        with self._config_lock:
            plans = self._read_json(self._plans_path(), {"plans": {}}).get("plans") or {}
        return [BillingPlan.from_dict(v) for _, v in sorted(plans.items()) if isinstance(v, dict)]

    def upsert_subscription(self, subscription: AccountSubscription) -> AccountSubscription:
        subscription.validate_quota()
        with self._account_lock(subscription.account_id):
            self._recover_ledger_unlocked(subscription.account_id)
            existing_raw = self._read_dict_or_raise_corrupt(self._subscription_path(subscription.account_id), "subscription")
            history = _pricing_history(existing_raw, _SUBSCRIPTION_PRICING)
            bal = AccountSubscription.from_dict(existing_raw).milli_credit_balance if existing_raw is not None else int(subscription.milli_credit_balance)
            self._ensure_plan_exists(subscription.plan_id, subscription.billing_mode)
            self._register_accounts({subscription.account_id})
            updated = replace(subscription, milli_credit_balance=bal, alert_threshold_pct=int(subscription.alert_threshold_pct), quota_overrides=dict(subscription.quota_overrides), updated_at=utc_now())
            sub_payload = updated.to_dict()
            _save_pricing_history(sub_payload, history, _SUBSCRIPTION_PRICING, updated.updated_at)
            if (prev_seq := self._valid_seq(existing_raw.get("_ledger_seq")) if existing_raw is not None else None) is not None:
                sub_payload["_ledger_seq"] = prev_seq
            self._write_json(self._subscription_path(updated.account_id), sub_payload)
            return updated

    def get_subscription(self, account_id: str) -> AccountSubscription | None:
        with self._account_lock(account_id):
            self._recover_ledger_unlocked(account_id)
            raw = self._read_dict_or_raise_corrupt(self._subscription_path(account_id), "subscription")
        return AccountSubscription.from_dict(raw) if raw is not None else None

    def get_account_pricing_at(self, account_id: str, occurred_at: datetime) -> tuple[str, str] | None:
        at = ensure_utc(occurred_at)
        with self._account_lock(account_id):
            self._recover_ledger_unlocked(account_id)
            sub = self._read_dict_or_raise_corrupt(self._subscription_path(account_id), "subscription")
            pricing = _effective_pricing(_pricing_history(sub, _SUBSCRIPTION_PRICING), at)
            if pricing is None:
                return None
            billing_mode, plan_id = pricing
            with self._pricing_config_read_lock():
                plan = self._read_plans_unlocked().get(plan_id)
            card = _effective_pricing(_pricing_history(plan, ("rate_card_id",)), at)
            return billing_mode, card[0] if card is not None else "default"

    def append_ledger_entry(self, entry: CreditLedgerEntry) -> tuple[CreditLedgerEntry, AccountSubscription]:
        delta = validate_milli_credits(entry.delta_milli_credits, field="delta_milli_credits")
        if not isinstance(entry.idempotency_key, str) or not entry.idempotency_key.strip():
            raise ValueError("idempotency_key must be a non-empty string")
        if not isinstance(entry.ledger_id, str) or not entry.ledger_id.strip():
            raise ValueError("ledger_id must be a non-empty string")
        with self._account_lock(entry.account_id):
            self._recover_ledger_unlocked(entry.account_id)
            raw_sub = self._read_dict_or_raise_corrupt(self._subscription_path(entry.account_id), "subscription")
            history = _pricing_history(raw_sub, _SUBSCRIPTION_PRICING)
            if raw_sub is not None:
                sub = AccountSubscription.from_dict(raw_sub)
            else:
                self._ensure_plan_exists("free", "managed")
                sub = AccountSubscription(account_id=entry.account_id, plan_id="free")
            self._register_accounts({entry.account_id})

            trie_cache: dict[str, dict[str, Any]] = {}
            exists, _ = self._trie_lookup_unlocked(entry.account_id, "ledger", entry.idempotency_key, trie_cache)
            if exists:
                ldir = f"{self._account_dir(entry.account_id)}/ledger"
                for fname in self._list_dir_names(ldir):
                    if not fname.endswith(".jsonl"):
                        continue
                    for row in self._read_jsonl(f"{ldir}/{fname}"):
                        if row.get("idempotency_key") == entry.idempotency_key:
                            return CreditLedgerEntry.from_dict(row), sub
                return entry, sub

            lid_cache: dict[str, dict[str, Any]] = {}
            lid_exists, _ = self._trie_lookup_unlocked(entry.account_id, "ledger_id", entry.ledger_id, lid_cache)
            if lid_exists:
                raise ValueError(f"duplicate ledger_id: {entry.ledger_id}")

            new_balance = validate_milli_credits(sub.milli_credit_balance + delta, field="milli_credit_balance")
            prev_seq = self._valid_seq(raw_sub.get("_ledger_seq")) if raw_sub is not None else None
            if prev_seq is None:
                all_rows, clean = self._read_clean_ledger_rows_unlocked(entry.account_id)
                if not clean:
                    raise ValueError(f"corrupted ledger history for account: {entry.account_id}")
                prev_seq = max((self._valid_seq(r.get("_commit_seq")) or 0 for r in all_rows), default=0)
            next_seq = prev_seq + 1

            recorded = replace(entry, balance_after=new_balance)
            updated_sub = replace(sub, milli_credit_balance=new_balance, quota_overrides=dict(sub.quota_overrides), updated_at=utc_now())
            sub_payload = {**updated_sub.to_dict(), "_ledger_seq": next_seq}
            _save_pricing_history(sub_payload, history, _SUBSCRIPTION_PRICING, updated_sub.updated_at)
            dirty_nodes: set[str] = set()
            dirty_lid_nodes: set[str] = set()
            self._trie_insert_cached(trie_cache, dirty_nodes, recorded.idempotency_key, recorded.ledger_id)
            self._trie_insert_cached(lid_cache, dirty_lid_nodes, recorded.ledger_id, recorded.idempotency_key)
            month_key = _month_key(recorded.created_at)
            target_path = self._ledger_path(entry.account_id, month_key)
            shard_rows, shard_clean = self._read_clean_jsonl_file_unlocked(target_path)
            if not shard_clean:
                raise ValueError(f"corrupted ledger shard: {target_path}")
            self._write_json(self._pending_ledger_path(entry.account_id), {"ledger_id": recorded.ledger_id, "idempotency_key": recorded.idempotency_key, "month_key": month_key, "commit_seq": next_seq, "sub": sub_payload})
            payload = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in (*shard_rows, {**recorded.to_dict(), "_commit_seq": next_seq})).encode("utf-8")
            self._replace_bytes(target_path, payload)
            self._write_json(self._subscription_path(entry.account_id), sub_payload)
            self._write_trie_nodes_unlocked(entry.account_id, "ledger", {p: trie_cache[p] for p in dirty_nodes})
            self._write_trie_nodes_unlocked(entry.account_id, "ledger_id", {p: lid_cache[p] for p in dirty_lid_nodes})
            self._clear_pending_ledger(self._pending_ledger_path(entry.account_id))
            return recorded, updated_sub

    def list_ledger_entries(self, account_id: str, *, limit: int = 100, cursor: str | None = None) -> dict[str, Any]:
        limit = _require_limit(limit)
        cursor_key = _decode_cursor(cursor, allow_cutoff=False) if (cursor is not None and cursor != "") else None
        cursor_month = _month_key(cursor_key[0]) if cursor_key is not None else None
        collected: list[tuple[datetime, str, dict[str, Any]]] = []
        with self._account_lock(account_id):
            self._recover_ledger_unlocked(account_id)
            ldir = f"{self._account_dir(account_id)}/ledger"
            for fname in sorted((f for f in self._list_dir_names(ldir) if f.endswith(".jsonl") and (cursor_month is None or f[:-6] <= cursor_month)), reverse=True):
                mrows: list[tuple[datetime, str, dict[str, Any]]] = []
                for row in self._read_jsonl(f"{ldir}/{fname}"):
                    ts, lid = ensure_utc(row.get("created_at")), str(row.get("ledger_id") or "")
                    if cursor_key is not None and (ts, lid) >= (cursor_key[0], cursor_key[1]):
                        continue
                    mrows.append((ts, lid, {k: v for k, v in row.items() if k != "_commit_seq"}))
                mrows.sort(key=lambda item: (item[0], item[1]), reverse=True)
                collected.extend(mrows[: limit + 1 - len(collected)])
                if len(collected) > limit:
                    break
        truncated, page_items = len(collected) > limit, collected[:limit]
        page = [item[2] for item in page_items]
        next_cursor = _encode_cursor(page_items[-1][0], page_items[-1][1]) if truncated and page_items else None
        return {"account_id": account_id, "entries": page, "count": len(page), "limit": limit, "truncated": truncated, "next_cursor": next_cursor}
