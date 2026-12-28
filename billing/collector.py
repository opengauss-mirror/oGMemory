"""Asynchronous non-blocking MeteringCollector with batch flush, trace coalescing, and WAL fallback."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import quote
from uuid import uuid4

from billing.calculator import CreditCalculator
from billing.context import BillingContext, current_billing_context
from billing.models import (
    CreditUsageEvent,
    InternalCostEvent,
    MeterKey,
    TokenKind,
    ensure_utc,
    iso_utc,
    utc_now,
)
from billing.policy import logical_operation, native_operation_metric, scoped_operation_metric
from billing.store import BillingStore, floor_hour, sanitize_customer_payload
from billing.trace_state import TraceTotals, trace_id_hash, trace_scope_key, update_trace_totals

logger = logging.getLogger("ogmem.billing.collector")
_Result = TypeVar("_Result")
_MAX_BIGINT = (1 << 63) - 1


def _nonneg_int(val: Any) -> int: return 0 if (val is None or isinstance(val, bool)) else max(0, int(val))


def _wal_account(account_id: str) -> str:
    return hashlib.sha256(account_id.encode("utf-8")).hexdigest()

def _bounded_idempotency_key(key: str) -> str:
    return key if len(key) <= 256 else f"{key.partition(':')[0]}:sha256:{hashlib.sha256(key.encode('utf-8')).hexdigest()}"


def _encode_wal_record(rtype: str, payload: dict[str, Any]) -> bytes:
    key = "bucket" if rtype == "trace_bucket" else "event"
    return json.dumps({"type": rtype, key: payload}, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


class MeteringCollector:
    """Buffers customer credit events and internal model cost events off the hot path."""

    def __init__(
        self, *, store: BillingStore, calculator: CreditCalculator, flush_interval_ms: int = 1000,
        flush_batch_size: int = 200, queue_max_size: int = 50000,
        wal_fallback_dir: str | Path | None = "./billing_wal", start_worker: bool = True,
    ) -> None:
        if not getattr(store, "supports_trace_accounting", True):
            raise ValueError("Trace billing requires an AGFS LocalFS mount or the SQL billing store")
        self._store, self._calculator = store, calculator
        self._flush_interval_sec = max(0.01, float(flush_interval_ms) / 1000.0)
        self._flush_batch_size, self._queue_max_size = max(1, int(flush_batch_size)), max(1, int(queue_max_size))
        self._wal_dir = Path(wal_fallback_dir) if wal_fallback_dir else None
        self._lock, self._flush_lock = threading.Lock(), threading.Lock()
        self._flush_request = threading.Lock()
        self._credit_queue: deque[CreditUsageEvent] = deque()
        self._cost_queue: deque[InternalCostEvent] = deque()
        self._trace_buckets: dict[tuple[str, str, str, str, str, str, str, str, str], dict[str, Any]] = {}
        self._pending_trace_ids = 0
        self._dropped_events = self._flushed_credit_events = self._flushed_cost_events = self._wal_spills = 0
        self._wake, self._stop = threading.Event(), threading.Event()
        self._closed = self._durability_failed = False
        self._thread: threading.Thread | None = None
        if start_worker:
            self.start()

    def start(self) -> None:
        with self._lock:
            if self._closed or (self._thread is not None and self._thread.is_alive()):
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run_loop, daemon=True, name="ogmem-billing-collector")
            self._thread.start()

    @property
    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "queued_credit_events": len(self._credit_queue) + len(self._trace_buckets), "queued_cost_events": len(self._cost_queue),
                "flushed_credit_events": self._flushed_credit_events, "flushed_cost_events": self._flushed_cost_events,
                "dropped_events": self._dropped_events, "wal_spills": self._wal_spills,
            }

    def record_credit_operation(
        self, *, meter_key: str | None = None, stage: str, input_units: int = 0, unit_name: str = "call",
        metrics: dict[str, int | float] | None = None, effective_duration_ms: int | None = None,
        retry_count: int = 0, retry_excluded_ms: int = 0,
        sub_operation: str = "*", idempotency_key: str | None = None, ctx: BillingContext | Any | None = None,
        account_id: str | None = None, user_id: str | None = None, agent_id: str | None = None,
        session_id: str | None = None, trace_id: str | None = None, transport: str | None = None,
        billing_mode: str | None = None, metadata: dict[str, Any] | None = None, occurred_at: Any | None = None,
        rate_card_id: str = "default", resolve_subscription: bool = False,
    ) -> CreditUsageEvent | None:
        """Compute deterministic credits and enqueue a public-ledger event."""
        try:
            active = current_billing_context()
            explicit_acct = str(account_id or "").strip()
            ctx_acct = str(getattr(ctx, "account_id", "") or "").strip()
            active_acct = str(active.account_id if active else "").strip()
            resolved_account = explicit_acct or ctx_acct or active_acct
            if not resolved_account:
                return None

            match_ctx = ctx if (ctx is not None and (not ctx_acct or ctx_acct == resolved_account)) else None
            match_active = active if (active is not None and (not active_acct or active_acct == resolved_account)) else None

            def _inherit(explicit: str | None, attr: str, default: str = "") -> str:
                if explicit is not None:
                    return str(explicit)
                return str((getattr(match_ctx, attr, "") if match_ctx is not None else "") or (getattr(match_active, attr, "") if match_active is not None else "") or default)

            resolved_user, resolved_agent = _inherit(user_id, "user_id"), _inherit(agent_id, "agent_id")
            resolved_session, resolved_trace = _inherit(session_id, "session_id"), _inherit(trace_id, "trace_id")
            resolved_transport = str(transport or _inherit(None, "transport", "http") or "http")
            resolved_mode = str(billing_mode or _inherit(None, "billing_mode", "managed") or "managed")
            rate_card_id = str(rate_card_id or "default")
            ts = ensure_utc(occurred_at) if occurred_at is not None else utc_now()
            sub_operation = logical_operation(sub_operation or "*")

            if isinstance(input_units, bool):
                raise ValueError("input_units must be an integer within the ledger range")
            facts = dict(metrics or {})
            if effective_duration_ms is not None:
                facts["effective_duration_ms"] = effective_duration_ms
            metadata = dict(metadata or {})
            if (elapsed := facts.get("effective_duration_ms", facts.get("duration_ms"))) is not None:
                metadata["effective_duration_ms"] = max(0, int(elapsed))
            if retry_count > 0:
                metadata.update(retry_count=int(retry_count), retry_excluded_ms=max(0, int(retry_excluded_ms)))

            units = max(0, int(input_units or 0))
            if units > _MAX_BIGINT:
                raise ValueError("input_units must be an integer within the ledger range")
            clean_idem = str(idempotency_key).strip() if idempotency_key is not None else ""
            is_trace = meter_key == MeterKey.OP_TRACE_INGEST
            key_seed = clean_idem or (
                str(getattr(match_ctx, "client_request_id", "") or "").strip()
                or (match_active.client_request_id.strip() if match_active and match_active.client_request_id else "")
                or resolved_trace.strip() or uuid4().hex
            )
            event = CreditUsageEvent(
                account_id=resolved_account, user_id=resolved_user, agent_id=resolved_agent, session_id=resolved_session,
                trace_id=resolved_trace, transport=resolved_transport, stage=stage, meter_key=meter_key or "",
                billing_mode=resolved_mode, input_units=max(1, units) if is_trace else units,
                unit_name=unit_name, milli_credits=0, occurred_at=ts,
                idempotency_key=key_seed,
                metadata={} if is_trace else sanitize_customer_payload(dict(metadata or {})),
            )
            if resolve_subscription:
                try:
                    resolved_mode, selected_card = self._operation_rate(event, rate_card_id, bool(billing_mode))
                    if not is_trace:
                        self._calculator.sync_from_store(strict=True, if_changed=True)
                    rate_card_id = selected_card
                except Exception:
                    with self._flush_lock:
                        with self._lock:
                            if self._closed:
                                return None
                        pending = {**event.to_dict(), "sub_operation": sub_operation or "*",
                                   "rate_card_id": rate_card_id, "explicit_mode": bool(billing_mode), "routing_facts": facts, "explicit_key": bool(clean_idem)}
                        self._durability_failed |= not self._spill_to_wal([], [], unpriced=[pending])
                    return None
            requested_operation = sub_operation
            event, sub_operation = self._route_credit_event(event, requested_operation, resolved_mode, facts)
            if event is None:
                return None
            event = self._operation_key(event, requested_operation, bool(clean_idem))
            if event.meter_key == MeterKey.OP_TRACE_INGEST:
                self._enqueue_trace_ingest(self._trace_bucket(event, resolved_mode, rate_card_id, sub_operation))
                return None
            event = self._price_credit_event(event, sub_operation, resolved_mode, rate_card_id, facts)
            return event if self.enqueue_credit_event(event) else None
        except Exception:
            logger.debug("record_credit_operation failed", exc_info=True)
            return None

    @staticmethod
    def _operation_key(event: CreditUsageEvent, sub_operation: str, explicit: bool) -> CreditUsageEvent:
        seed = event.idempotency_key
        if event.meter_key == MeterKey.OP_TRACE_INGEST:
            return event if explicit else replace(event, idempotency_key=event.event_id)
        if explicit:
            key = seed if seed.startswith("credit:") else f"credit:{event.account_id}:{event.meter_key}:{seed}"
        else:
            stage = quote(str(event.stage or "").strip() or "*", safe="")
            operation = quote(logical_operation(sub_operation).strip() or "*", safe="")
            key = f"credit:{event.account_id}:{event.meter_key}:{stage}:{operation}:{seed}"
        return replace(event, idempotency_key=_bounded_idempotency_key(key))

    def _route_credit_event(
        self, event: CreditUsageEvent, sub_operation: str, mode: str, facts: dict,
    ) -> tuple[CreditUsageEvent | None, str]:
        scoped = scoped_operation_metric(sub_operation)
        policy = self._calculator.policy
        measure = partial(policy.extract_metric_units, metrics=facts, fallback_units=event.input_units, fallback_unit_name=event.unit_name)
        capability, rule = policy.find_rule(
            meter_key=event.meter_key, stage=event.stage, sub_operation=sub_operation, transport=event.transport,
            billing_mode=mode, occurred_at=event.occurred_at,
            is_measurable=lambda candidate: bool(event.meter_key and not scoped_operation_metric(candidate.sub_operation))
            or measure(candidate.metric) is not None,
        )
        meter = capability.capability_id if capability is not None else event.meter_key
        selector = rule.price_selector if rule is not None else sub_operation
        if rule is not None and rule.sub_operation == "*" and sub_operation != "*":
            selector = f"{sub_operation}~fallback:{selector}"
        alternate_metric = scoped_operation_metric(rule.sub_operation) if rule is not None else None
        if event.meter_key and not facts and not (scoped or alternate_metric):
            return event, selector
        metric = scoped or (rule.metric if rule else None)
        if metric is None and meter:
            metric = native_operation_metric(meter)
        measured = measure(metric) if metric else None
        if measured is None:
            if scoped or not event.meter_key:
                return None, sub_operation
            return event, sub_operation if alternate_metric else selector
        units, unit = measured
        event = replace(event, meter_key=meter, input_units=max(1, units) if meter == MeterKey.OP_TRACE_INGEST else units,
                        unit_name=unit, metadata={} if meter == MeterKey.OP_TRACE_INGEST else event.metadata)
        return (event if meter else None), selector

    def _operation_rate(self, event: CreditUsageEvent, rate_card_id: str, explicit_mode: bool) -> tuple[str, str]:
        pricing = self._store.get_account_pricing_at(event.account_id, event.occurred_at)
        if pricing is None:
            return event.billing_mode, rate_card_id
        mode, card = pricing
        return event.billing_mode if explicit_mode else mode, card

    def _price_credit_event(
        self, event: CreditUsageEvent, sub_operation: str, mode: str, rate_card_id: str,
        facts: dict[str, int | float] | None,
    ) -> CreditUsageEvent:
        card, version, _, price, metric = self._calculator.operation_quote_with_metric(
            event.meter_key, sub_operation=sub_operation,
            billing_mode=mode, rate_card_id=rate_card_id, occurred_at=event.occurred_at,
        )
        if metric is not None and facts is not None:
            measured = self._calculator.policy.extract_metric_units(
                metric, metrics=facts, fallback_units=event.input_units, fallback_unit_name=event.unit_name,
            )
            if measured is None:
                raise ValueError("recorded facts do not supply the selected billing metric")
            units, unit_name = measured
            event = replace(event, input_units=units, unit_name=unit_name)
        metadata = event.metadata if card == "default" else {**event.metadata, "rate_card_id": card}
        return replace(event, billing_mode=mode, milli_credits=price(event.input_units), rate_card_version=version, metadata=metadata)

    @staticmethod
    def _trace_bucket(event: CreditUsageEvent, mode: str, rate_card_id: str, sub_operation: str) -> dict[str, Any]:
        return {
            "account_id": event.account_id, "user_id": event.user_id, "agent_id": event.agent_id,
            "session_id": event.session_id, "trace_id": event.trace_id, "transport": event.transport,
            "stage": event.stage, "billing_mode": mode, "occurred_at": event.occurred_at,
            "events": {event.idempotency_key: event.input_units}, "event_count": event.input_units,
            "event_times": {event.idempotency_key: event.occurred_at},
            "rate_card_id": rate_card_id, "sub_operation": sub_operation or "*",
        }

    def _enqueue_trace_ingest(self, incoming: dict[str, Any]) -> bool:
        trace_event_id, event_count = next(iter(incoming["events"].items()))
        try:
            trace_event_id.encode("utf-8")
            for field in incoming.values():
                if isinstance(field, str):
                    field.encode("utf-8")
        except (UnicodeEncodeError, AttributeError):
            logger.warning("Dropping non-UTF-8 trace event")
            with self._lock:
                self._dropped_events += 1
            return False
        hour_iso = iso_utc(floor_hour(incoming["occurred_at"]))
        key = (incoming["account_id"], incoming["user_id"], incoming["agent_id"], incoming["session_id"],
               hour_iso, incoming["billing_mode"], incoming["stage"], incoming["rate_card_id"], incoming["sub_operation"])
        with self._lock:
            if self._closed:
                return False
            bucket = self._trace_buckets.get(key)
            if bucket and trace_event_id in bucket["events"]:
                return True
            count = bucket["event_count"] if bucket else 0
            if len(self._credit_queue) + self._pending_trace_ids >= self._queue_max_size:
                self._dropped_events += 1
                return False
            if bucket is None:
                self._trace_buckets[key] = bucket = incoming
            else:
                bucket["events"][trace_event_id] = event_count
                bucket["event_times"][trace_event_id] = incoming["occurred_at"]
            bucket["event_count"] = count + event_count
            self._pending_trace_ids += 1
            should_wake = bucket["event_count"] >= self._flush_batch_size
        if should_wake:
            self._wake.set()
        return True

    @staticmethod
    def _is_valid_ledger_event(event: CreditUsageEvent | InternalCostEvent) -> bool:
        values = (event.input_units, event.milli_credits) if isinstance(event, CreditUsageEvent) else (event.tokens, event.internal_cost_micros)
        if any(value < 0 or value > _MAX_BIGINT for value in values):
            return False
        try:
            json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            return True
        except (TypeError, ValueError, OverflowError, UnicodeEncodeError):
            return False

    def _enqueue_event(self, queue_obj: deque[Any], event: CreditUsageEvent | InternalCostEvent, *, count_trace: bool) -> bool:
        if not self._is_valid_ledger_event(event):
            logger.warning("Dropping unrepresentable billing event %s", event.idempotency_key)
            with self._lock:
                self._dropped_events += 1
            return False
        with self._lock:
            if self._closed:
                return False
            used = len(queue_obj) + (max(len(self._trace_buckets), self._pending_trace_ids) if count_trace else 0)
            if used >= self._queue_max_size:
                self._dropped_events += 1
                return False
            queue_obj.append(event)
            should_wake = len(queue_obj) >= self._flush_batch_size
        if should_wake:
            self._wake.set()
        return True

    def enqueue_credit_event(self, event: CreditUsageEvent) -> bool: return self._enqueue_event(self._credit_queue, event, count_trace=True)
    def enqueue_internal_cost_event(self, event: InternalCostEvent) -> bool: return self._enqueue_event(self._cost_queue, event, count_trace=False)
    def build_provider_sink(self): return lambda payload: self.record_provider_call(payload)

    def record_provider_call(self, payload: dict[str, Any]) -> None:
        try:
            call_id, kind = str(payload.get("call_id") or uuid4().hex), str(payload.get("kind") or "llm")
            provider, model = str(payload.get("provider") or ""), str(payload.get("model") or "unknown")
            occurred_at = ensure_utc(payload.get("occurred_at"))
            local_cache_hit, estimated = bool(payload.get("local_cache_hit", False)), bool(payload.get("estimated", False))
            allocations, active = (payload.get("allocations") or {}), current_billing_context()

            for scope, counters in allocations.items():
                if not isinstance(counters, dict):
                    continue
                scope_account, scope_owner = scope if (isinstance(scope, tuple) and len(scope) == 2) else ("", "")
                account_id = str(scope_account or (active.account_id if active else "") or "").strip()
                if not account_id:
                    continue
                owner_str = str(scope_owner or "").strip()
                owner_user = owner_str.split(":", 1)[1] if owner_str.startswith("user:") else ""
                owner_agent = owner_str.split(":", 1)[1] if owner_str.startswith("agent:") else ""
                same_ctx = active if (active and active.account_id == account_id) else None
                if owner_user:
                    match_ctx = same_ctx if (same_ctx and same_ctx.user_id == owner_user) else None
                    user_id, agent_id = owner_user, (match_ctx.agent_id if match_ctx else "")
                elif owner_agent:
                    match_ctx = same_ctx if (same_ctx and same_ctx.agent_id == owner_agent) else None
                    user_id, agent_id = (match_ctx.user_id if match_ctx else ""), owner_agent
                else:
                    match_ctx = same_ctx
                    user_id, agent_id = (same_ctx.user_id if same_ctx else ""), (same_ctx.agent_id if same_ctx else "")
                session_id, trace_id = (match_ctx.session_id if match_ctx else ""), (match_ctx.trace_id if match_ctx else "")
                stage = (active.stage if active and active.stage else kind) or kind

                token_items: list[tuple[str, int]] = []
                if kind in {"llm", "decision"}:
                    mapping = ((TokenKind.LLM_INPUT, _nonneg_int(counters.get("input_tokens", 0))), (TokenKind.LLM_OUTPUT, _nonneg_int(counters.get("output_tokens", 0))), (TokenKind.LLM_CACHE_READ, _nonneg_int(counters.get("cache_read", 0))), (TokenKind.LLM_CACHE_WRITE, _nonneg_int(counters.get("cache_write", 0))))
                    token_items = [(tk, val) for tk, val in mapping if val > 0] or ([(TokenKind.LLM_INPUT, 0)] if local_cache_hit else [])
                elif kind.startswith("embedding"):
                    emb_tokens = _nonneg_int(counters.get("embed_tokens", 0))
                    if emb_tokens > 0 or local_cache_hit:
                        token_items = [(TokenKind.EMBED, emb_tokens)]
                owner_suffix = f":{owner_str}" if owner_str else ""
                for token_kind, token_count in token_items:
                    cost_micros, currency, rc_ver = self._calculator.calculate_internal_cost(token_kind, token_count, provider=provider or "*", model=model, local_cache_hit=local_cache_hit)
                    self.enqueue_internal_cost_event(InternalCostEvent(
                        account_id=account_id, user_id=user_id, agent_id=agent_id, session_id=session_id, trace_id=trace_id,
                        stage=stage, provider=provider, model=model, token_kind=token_kind, tokens=token_count,
                        local_cache_hit=local_cache_hit, estimated=estimated, internal_cost_micros=cost_micros,
                        currency=currency, rate_card_version=rc_ver, idempotency_key=_bounded_idempotency_key(f"cost:{account_id}:{call_id}{owner_suffix}:{model}:{token_kind}"),
                        occurred_at=occurred_at, metadata={"kind": kind, "owner_space": owner_str},
                    ))
        except Exception:
            logger.debug("record_provider_call failed", exc_info=True)

    @staticmethod
    def _validate_trace_bucket(raw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        if not isinstance(raw, dict) or not isinstance(raw.get("account_id"), str) or not raw["account_id"].strip() or not isinstance(raw.get("events"), dict):
            raise ValueError("invalid trace_bucket record")
        raw["account_id"].encode("utf-8")
        if raw["occurred_at"] is None:
            raise ValueError("trace_bucket occurred_at is required")
        ts = ensure_utc(raw["occurred_at"])
        event_times = raw.get("event_times")
        if event_times is not None and not isinstance(event_times, dict):
            raise ValueError("invalid trace_bucket event_times")
        clean_times = {}
        clean_events: dict[str, int] = {}
        rejected = {}
        for eid, cnt in raw["events"].items():
            try:
                eid.encode("utf-8")
                if event_times is None:
                    occurred_at = ts
                else:
                    timestamp = event_times.get(eid)
                    if not isinstance(timestamp, str):
                        raise ValueError("invalid trace event timestamp")
                    occurred_at = ensure_utc(timestamp)
            except (AttributeError, ValueError, OverflowError):
                rejected[eid] = cnt
                continue
            if type(cnt) is not int or not 0 < cnt <= _MAX_BIGINT:
                rejected[eid] = cnt
                continue
            clean_events[eid] = cnt
            clean_times[eid] = occurred_at
        defaults = dict(user_id="", agent_id="", session_id="", trace_id="", transport="http", stage="trace_ingest",
                        billing_mode="managed", rate_card_id="default", sub_operation="*")
        fields: dict[str, Any] = {key: raw.get(key, default) for key, default in defaults.items()}
        for val in fields.values():
            if not isinstance(val, str):
                raise ValueError("invalid trace_bucket field")
            val.encode("utf-8")
        fields["rate_card_id"] = fields["rate_card_id"] or "default"
        count = sum(clean_events.values())
        return {"account_id": raw["account_id"], "occurred_at": ts, "events": clean_events,
                "event_times": clean_times, "event_count": count, **fields}, rejected

    @staticmethod
    def _trace_scope(bucket: dict[str, Any]) -> str:
        return trace_scope_key(
            bucket["occurred_at"], bucket["user_id"], bucket["agent_id"], bucket["session_id"],
            bucket["billing_mode"], bucket["stage"], rate_card_id=bucket["effective_rate_card_id"],
            rate_card_match=bucket["rate_card_match"],
        )

    def _quarantine_trace_overflow(self, bucket: dict[str, Any], rejected: dict[str, int]) -> None:
        if self._wal_dir is not None:
            affected = {**bucket, "events": rejected, "event_count": sum(rejected.values())}
            encoded = self._encode_wal_lines([], [], [affected])[_wal_account(bucket["account_id"])]
            name = f"wal-range-{hashlib.sha256(encoded[0]).hexdigest()}.corrupt"
            if not self._write_wal_bytes_atomic(self._wal_dir / name, encoded):
                raise OSError("could not quarantine trace events outside the ledger range")
        with self._lock:
            self._dropped_events += len(rejected)

    def _quote_trace_buckets(self, buckets: list[dict[str, Any]]) -> list[tuple[dict[str, Any], Callable[[int], int]]]:
        quoted = []
        for bucket in buckets:
            groups = {}
            for eid, count in bucket["events"].items():
                occurred_at = bucket["event_times"][eid]
                card, version, match, price = self._calculator.operation_credit_quote(
                    MeterKey.OP_TRACE_INGEST, billing_mode=bucket["billing_mode"], sub_operation=bucket["sub_operation"],
                    rate_card_id=bucket["rate_card_id"], occurred_at=occurred_at,
                )
                key = (floor_hour(occurred_at), card, version, match)
                if key not in groups:
                    priced = {**bucket, "occurred_at": occurred_at, "effective_rate_card_id": card,
                              "rate_card_version": version, "rate_card_match": match,
                              "events": {}, "event_times": {}, "event_count": 0}
                    groups[key] = priced
                    quoted.append((priced, price))
                priced = groups[key]
                priced["events"][eid] = count
                priced["event_times"][eid] = occurred_at
                priced["event_count"] += count
        return quoted

    def _materialize_trace_buckets(self, buckets: list[tuple[dict[str, Any], Callable[[int], int]]],
                                   seen_hashes: set[str], totals: TraceTotals) -> list[CreditUsageEvent]:
        events = []
        for bucket, price in buckets:
            acct = bucket["account_id"]
            scope = self._trace_scope(bucket)
            version = bucket["rate_card_version"]
            rate_card_id = bucket["effective_rate_card_id"]
            match = bucket["rate_card_match"]
            fresh: dict[str, tuple[str, int]] = {}
            for eid, cnt in bucket["events"].items():
                h = trace_id_hash(eid)
                if h not in seen_hashes:
                    fresh.setdefault(h, (eid, cnt))
            if not fresh:
                continue
            prior_units, prior_milli = totals.get(scope, {}).get(version, (0, 0))
            new_units = sum(count for _, count in fresh.values())
            total_units = prior_units + new_units
            fresh_hashes = list(fresh)
            if total_units > _MAX_BIGINT or (cum_milli := price(total_units)) > _MAX_BIGINT:
                fresh_hashes, rejected = [], {}
                new_units, cum_milli = 0, prior_milli
                for event_hash, (event_id, count) in fresh.items():
                    candidate_units = prior_units + new_units + count
                    if candidate_units <= _MAX_BIGINT and (candidate_milli := price(candidate_units)) <= _MAX_BIGINT:
                        fresh_hashes.append(event_hash)
                        new_units += count
                        cum_milli = candidate_milli
                    else:
                        rejected[event_id] = count
                self._quarantine_trace_overflow(bucket, rejected)
                if not fresh_hashes:
                    continue
            delta_milli = max(0, cum_milli - prior_milli)
            seen_hashes.update(fresh_hashes)
            fresh_hashes.sort()
            digest = hashlib.sha256(f"{scope}:{''.join(fresh_hashes)}".encode("ascii")).hexdigest()[:24]
            metadata = {"coalesced_event_count": new_units, "trace_id_hashes": fresh_hashes}
            if rate_card_id != "default":
                metadata["rate_card_id"] = rate_card_id
            if match != ("*", "*"):
                metadata["rate_card_match"] = list(match)
            event = CreditUsageEvent(
                account_id=acct, user_id=bucket["user_id"], agent_id=bucket["agent_id"], session_id=bucket["session_id"],
                trace_id=bucket["trace_id"], transport=bucket["transport"], stage=bucket["stage"],
                meter_key=MeterKey.OP_TRACE_INGEST, billing_mode=bucket["billing_mode"], input_units=new_units,
                unit_name="events", milli_credits=delta_milli, rate_card_version=version,
                idempotency_key=f"credit:{acct}:{MeterKey.OP_TRACE_INGEST}:{digest}",
                occurred_at=bucket["occurred_at"],
                metadata=metadata,
            )
            update_trace_totals(totals, event)
            events.append(event)
        return events

    def _encode_wal_lines(self, credit_events: list[CreditUsageEvent], cost_events: list[InternalCostEvent],
                          trace_buckets: list[dict[str, Any]] | None = None, unpriced: list[dict[str, Any]] | None = None) -> dict[str, list[bytes]]:
        encoded: dict[str, list[bytes]] = defaultdict(list)
        for rtype, items in (("credit", credit_events), ("cost", cost_events), ("trace_bucket", trace_buckets or []), ("unpriced_credit", unpriced or [])):
            for item in items:
                try:
                    if rtype == "trace_bucket":
                        payload = {**item, "occurred_at": iso_utc(item["occurred_at"]),
                                   "event_times": {eid: iso_utc(item["event_times"][eid]) for eid in item["events"]}}
                    else:
                        payload = item if rtype == "unpriced_credit" else item.to_dict()
                    line = _encode_wal_record(rtype, payload)
                    encoded[_wal_account(str(payload["account_id"]))].append(line)
                except (KeyError, TypeError, ValueError, OverflowError, UnicodeEncodeError) as exc:
                    with self._lock:
                        self._dropped_events += 1
                    logger.warning("Dropping non-serializable %s during WAL spill: %s", rtype, exc)
        return encoded

    def _write_wal_bytes_atomic(self, target: Path, encoded_lines: list[bytes]) -> bool:
        temp: Path | None = None
        try:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temp = target.parent / f".{target.name}.{uuid4().hex[:8]}.tmp"
            with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
                handle.writelines(line + b"\n" for line in encoded_lines)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, target)
            if os.name == "posix":
                directory = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            return True
        except Exception as exc:
            if temp is not None:
                temp.unlink(missing_ok=True)
            logger.error("Failed to write billing WAL %s: %s", target.name, exc)
            return False

    def _spill_to_wal(self, credit_events: list[CreditUsageEvent], cost_events: list[InternalCostEvent],
                      trace_buckets: list[dict[str, Any]] | None = None, *, unpriced: list[dict[str, Any]] | None = None) -> bool:
        tb_list = trace_buckets or []
        if not credit_events and not cost_events and not tb_list and not unpriced:
            return True
        if self._wal_dir is None:
            with self._lock:
                self._dropped_events += len(credit_events) + len(cost_events) + len(tb_list) + len(unpriced or [])
            return False
        encoded = self._encode_wal_lines(credit_events, cost_events, tb_list, unpriced)
        spills = dropped = 0
        for account, lines in encoded.items():
            target = self._wal_dir / f"wal-{int(time.time() * 1000)}-{uuid4().hex[:8]}-{account}.jsonl"
            if self._write_wal_bytes_atomic(target, lines):
                spills += 1
            else:
                dropped += len(lines)
        with self._lock:
            self._wal_spills += spills
            self._dropped_events += dropped
        return spills > 0 and dropped == 0

    def _write_trace_buckets(self, buckets: list[dict[str, Any]], *, refresh_catalog: bool = False) -> tuple[int, list[dict[str, Any]]]:
        if buckets and refresh_catalog:
            try:
                self._calculator.sync_from_store(strict=True, if_changed=True)
            except Exception:
                logger.warning("Billing rate catalog refresh failed; retaining trace input", exc_info=True)
                return 0, buckets
        by_account = defaultdict(list)
        for bucket in buckets:
            by_account[bucket["account_id"]].append(bucket)
        written, failed = 0, []
        for account, group in by_account.items():
            for offset in range(0, len(group), self._flush_batch_size):
                chunk = group[offset : offset + self._flush_batch_size]
                quoted = []
                try:
                    quoted = self._quote_trace_buckets(chunk)
                    hashes = {trace_id_hash(event_id) for bucket in chunk for event_id in bucket["events"]}
                    scopes = {self._trace_scope(bucket) for bucket, _ in quoted}
                    written += self._store.write_trace_events(
                        account, hashes, scopes, lambda seen, totals, quoted=quoted: self._materialize_trace_buckets(quoted, seen, totals),
                    )
                except Exception:
                    logger.warning("BillingStore trace flush failed; retaining trace input", exc_info=True)
                    failed.extend((bucket for bucket, _ in quoted) if quoted else chunk)
                    failed.extend(group[offset + len(chunk):])
                    break
        with self._lock:
            self._flushed_credit_events += written
        return written, failed

    def _replay_wal_locked(self) -> tuple[int, bool, set[str | None]]:
        blocked_accounts: set[str | None] = set()
        replayed, all_ok = 0, True
        catalog_ready = None
        wal_files = self._wal_dir.glob("wal-*.jsonl") if self._wal_dir is not None else ()
        for wal_file in sorted(wal_files):
            credit_batch, cost_batch, wal_buckets, corrupt_lines = [], [], [], []
            pending_unpriced = False
            try:
                raw_bytes = wal_file.read_bytes()
            except OSError as exc:
                logger.warning("Billing WAL read failed for %s: %s", wal_file.name, exc)
                owner = wal_file.stem.rsplit("-", 1)[-1]
                if len(owner) != 64:
                    return replayed, False, {None}
                blocked_accounts.add(owner)
                all_ok = False
                continue
            for raw_line in raw_bytes.split(b"\n"):
                if not (trimmed := raw_line.strip(b" \t\r")):
                    continue
                try:
                    rec = json.loads(trimmed.decode("utf-8"))
                    rtype = rec.get("type") if isinstance(rec, dict) else None
                    ev_dict = rec.get("bucket" if rtype == "trace_bucket" else "event") if isinstance(rec, dict) else None
                    if not isinstance(ev_dict, dict):
                        raise ValueError("WAL record must contain an event object")
                    if rtype in ("trace_bucket", "unpriced_credit"):
                        if catalog_ready is None:
                            try:
                                self._calculator.sync_from_store(strict=True, if_changed=True)
                            except Exception:
                                catalog_ready = False
                            else:
                                catalog_ready = True
                        if not catalog_ready:
                            pending_unpriced = True
                            if rtype == "trace_bucket" or ev_dict.get("meter_key") in ("", MeterKey.OP_TRACE_INGEST):
                                blocked_accounts.add(_wal_account(ev_dict["account_id"]))
                            continue
                    if rtype == "trace_bucket":
                        bucket, rejected = self._validate_trace_bucket(ev_dict)
                        if bucket["events"]:
                            wal_buckets.append(bucket)
                        if rejected:
                            payload = {**ev_dict, "events": rejected}
                            corrupt_lines.append(json.dumps({"type": rtype, "bucket": payload}, ensure_ascii=True).encode("ascii"))
                        continue
                    if rtype not in ("credit", "cost", "unpriced_credit"):
                        raise ValueError(f"unknown WAL record type: {rtype!r}")
                    is_credit = rtype != "cost"
                    event = (CreditUsageEvent if is_credit else InternalCostEvent).from_dict(ev_dict)
                    if rtype == "unpriced_credit":
                        sub_operation, rate_card_id = ev_dict["sub_operation"], ev_dict["rate_card_id"]
                        explicit_mode = ev_dict["explicit_mode"]
                        if (not isinstance(sub_operation, str) or not isinstance(rate_card_id, str) or type(explicit_mode) is not bool
                                or not event.account_id or not event.idempotency_key or not ev_dict.get("event_id") or not ev_dict.get("occurred_at")
                                or not self._is_valid_ledger_event(event)):
                            raise ValueError("WAL record contains an invalid unpriced event")
                        try:
                            mode, rate_card_id = self._operation_rate(event, rate_card_id, explicit_mode)
                        except Exception:
                            pending_unpriced = True
                            if event.meter_key in ("", MeterKey.OP_TRACE_INGEST):
                                blocked_accounts.add(_wal_account(event.account_id))
                            continue
                        facts = ev_dict.get("routing_facts")
                        if "routing_facts" in ev_dict:
                            explicit = ev_dict.get("explicit_key")
                            if not isinstance(facts, dict) or ("explicit_key" in ev_dict and type(explicit) is not bool):
                                raise ValueError("invalid billing routing facts or idempotency seed")
                            event, sub_operation = self._route_credit_event(event, sub_operation, mode, facts)
                            if event is None:
                                continue
                            if explicit is not None:
                                event = self._operation_key(event, ev_dict["sub_operation"], explicit)
                        if event.meter_key == MeterKey.OP_TRACE_INGEST:
                            wal_buckets.append(self._trace_bucket(event, mode, rate_card_id, sub_operation))
                            continue
                        event = self._price_credit_event(event, sub_operation, mode, rate_card_id, facts)
                    if not self._is_valid_ledger_event(event):
                        raise ValueError("WAL record contains an invalid event")
                    (credit_batch if is_credit else cost_batch).append(event)
                except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
                    corrupt_lines.append(trimmed)

            w_credit, rem_credit = self._flush_chunks(credit_batch, is_credit=True)
            blocked_accounts.update(_wal_account(event.account_id) for event in rem_credit if event.meter_key == MeterKey.OP_TRACE_INGEST)
            ready = [bucket for bucket in wal_buckets if _wal_account(bucket["account_id"]) not in blocked_accounts]
            w_trace, rem_trace = self._write_trace_buckets(ready)
            blocked_accounts.update(_wal_account(bucket["account_id"]) for bucket in rem_trace)
            w_cost, rem_cost = self._flush_chunks(cost_batch, is_credit=False)
            replayed += w_trace + w_credit + w_cost
            if corrupt_lines:
                if not self._write_wal_bytes_atomic(wal_file.with_suffix(".corrupt"), corrupt_lines):
                    all_ok = False
                    continue
                logger.error("Quarantined %d corrupt WAL record(s) from %s", len(corrupt_lines), wal_file.name)
            if pending_unpriced or rem_trace or rem_credit or rem_cost or len(ready) != len(wal_buckets):
                all_ok = False
                continue
            try:
                wal_file.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Could not remove replayed billing WAL %s: %s", wal_file.name, exc)
                all_ok = False
        return replayed, all_ok, blocked_accounts

    def replay_wal(self) -> int:
        with self._flush_lock:
            return self._replay_wal_locked()[0]

    def _flush_chunks(self, batch: list[Any], *, is_credit: bool) -> tuple[int, list[Any]]:
        written = 0
        write_fn = self._store.write_credit_events if is_credit else self._store.write_internal_cost_events
        for idx in range(0, len(batch), self._flush_batch_size):
            chunk = batch[idx : idx + self._flush_batch_size]
            try:
                n = write_fn(chunk)
                written += n
                with self._lock:
                    if is_credit:
                        self._flushed_credit_events += n
                    else:
                        self._flushed_cost_events += n
            except Exception as exc:
                logger.warning("BillingStore %s flush failed; spilling to WAL: %s", "credit" if is_credit else "cost", exc)
                return written, batch[idx:]
        return written, []

    def _flush_locked(self) -> tuple[int, int, bool, bool]:
        _, wal_ok, blocked_accounts = self._replay_wal_locked()
        with self._lock:
            buckets = list(self._trace_buckets.values())
            self._trace_buckets.clear()
            self._pending_trace_ids = 0
            credit_batch = list(self._credit_queue)
            self._credit_queue.clear()
            cost_batch = list(self._cost_queue)
            self._cost_queue.clear()
        ready = [bucket for bucket in buckets if None not in blocked_accounts and _wal_account(bucket["account_id"]) not in blocked_accounts]
        written_trace, deferred = self._write_trace_buckets(ready, refresh_catalog=True)
        deferred.extend(bucket for bucket in buckets if None in blocked_accounts or _wal_account(bucket["account_id"]) in blocked_accounts)
        written_credit, failed_credit = self._flush_chunks(credit_batch, is_credit=True)
        written_cost, failed_cost = self._flush_chunks(cost_batch, is_credit=False)
        spill_ok = self._spill_to_wal(failed_credit, failed_cost, deferred)
        self._durability_failed |= not spill_ok
        durable = wal_ok and not self._durability_failed
        pending = not durable or bool(failed_credit or failed_cost or deferred)
        pending |= self._wal_dir is not None and next(self._wal_dir.glob("wal-*.jsonl"), None) is not None
        return written_trace + written_credit, written_cost, durable, pending

    def _await_flush(self, finish: Callable[[tuple[int, int, bool, bool]], _Result], timeout: float) -> _Result:
        deadline = time.monotonic() + max(0.0, timeout)
        if not self._flush_request.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise TimeoutError("billing flush is still running")
        result: Future[_Result] = Future()

        def run() -> None:
            try:
                with self._flush_lock:
                    result.set_result(finish(self._flush_locked()))
            except BaseException as exc:
                result.set_exception(exc)
            finally:
                self._flush_request.release()

        try:
            threading.Thread(target=run, daemon=True, name="ogmem-billing-flush").start()
        except BaseException:
            self._flush_request.release()
            raise
        return result.result(timeout=max(0.0, deadline - time.monotonic()))

    def flush(self, timeout: float = 5.0) -> dict[str, int]:
        return self._await_flush(lambda result: {"credit_events": result[0], "cost_events": result[1]}, timeout)

    def flush_pending(self, timeout: float) -> bool:
        """Flush buffered events and report outstanding ledger writes."""
        return self._await_flush(lambda result: result[3], timeout)

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=self._flush_interval_sec)
            self._wake.clear()
            try:
                with self._flush_lock:
                    if not self._stop.is_set():
                        self._flush_locked()
            except Exception:
                logger.debug("Background billing flush error", exc_info=True)

    def close(self, timeout: float = 5.0) -> bool:
        with self._lock:
            self._closed = True
            self._stop.set()
        self._wake.set()
        try:
            return self._await_flush(lambda result: result[2], timeout)
        except TimeoutError:
            return False
