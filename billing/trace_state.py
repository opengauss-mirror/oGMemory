import json
import re
from collections.abc import Callable
from datetime import datetime
from hashlib import sha256

from billing.models import CreditUsageEvent, MeterKey, iso_utc
from billing.store import floor_hour

TraceTotals = dict[str, dict[int, tuple[int, int]]]
TracePricer = Callable[[set[str], TraceTotals], list[CreditUsageEvent]]
_TRACE_HASH = re.compile(r"[a-f0-9]{32}\Z")


def trace_id_hash(event_id: str) -> str:
    return sha256(event_id.encode("utf-8")).hexdigest()[:32]


def trace_scope_key(
    occurred_at: datetime, user_id: str, agent_id: str, session_id: str, billing_mode: str, stage: str,
    *, rate_card_id: str = "default", rate_card_match: tuple[str, str] = ("*", "*"),
) -> str:
    fields = (iso_utc(floor_hour(occurred_at)), user_id, agent_id, session_id, billing_mode, stage)
    if rate_card_id != "default":
        fields += (rate_card_id,)
    if rate_card_match != ("*", "*"):
        fields += (rate_card_match,)
    encoded = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()


def trace_event_scope(event: CreditUsageEvent) -> str:
    rate_card_id = event.metadata.get("rate_card_id")
    match = event.metadata.get("rate_card_match")
    rate_card_match = (match[0], match[1]) if (
        isinstance(match, (tuple, list)) and len(match) == 2 and all(isinstance(value, str) for value in match)
    ) else ("*", "*")
    return trace_scope_key(
        event.occurred_at, event.user_id, event.agent_id, event.session_id, event.billing_mode, event.stage,
        rate_card_id=rate_card_id if isinstance(rate_card_id, str) and rate_card_id else "default",
        rate_card_match=rate_card_match,
    )


def trace_event_hashes(event: CreditUsageEvent) -> set[str]:
    hashes = event.metadata.get("trace_id_hashes")
    legacy_ids = event.metadata.get("trace_event_ids")
    result = {value for value in hashes if isinstance(value, str) and _TRACE_HASH.fullmatch(value)} if isinstance(hashes, list) else set()
    if isinstance(legacy_ids, list):
        result.update(trace_id_hash(value) for value in legacy_ids if isinstance(value, str))
    return result


def update_trace_totals(totals: TraceTotals, event: CreditUsageEvent) -> None:
    versions = totals.setdefault(trace_event_scope(event), {})
    units, milli = versions.get(event.rate_card_version, (0, 0))
    versions[event.rate_card_version] = (units + event.input_units, milli + event.milli_credits)


def _trace_identity(event: CreditUsageEvent) -> tuple[str, str, str, set[str], int, int, int]:
    return (
        event.account_id, event.meter_key, trace_event_scope(event), trace_event_hashes(event),
        event.input_units, event.rate_card_version, event.milli_credits,
    )


def select_new_trace_events(
    account_id: str, trace_hashes: set[str], scope_keys: set[str], seen: set[str],
    events: list[CreditUsageEvent], existing: dict[str, CreditUsageEvent],
) -> list[CreditUsageEvent]:
    available = trace_hashes.copy()
    keys: set[str] = set()
    new_events = []
    for event in events:
        key = event.idempotency_key
        account, meter, scope, hashes, *_ = _trace_identity(event)
        if (account != account_id or meter != MeterKey.OP_TRACE_INGEST or scope not in scope_keys
                or not hashes or not hashes <= available or not key or key in keys):
            raise ValueError("invalid priced trace event or repeated idempotency key")
        keys.add(key)
        available.difference_update(hashes)
        original = existing.get(key)
        if original is not None:
            if _trace_identity(event) != _trace_identity(original) or not hashes <= seen:
                raise ValueError("trace idempotency key conflicts with a committed event")
        elif hashes & seen:
            raise ValueError("priced trace event includes a committed trace ID")
        else:
            new_events.append(event)
    return new_events
