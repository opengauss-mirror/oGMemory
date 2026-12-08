"""Atomic edits to one effective operation rate."""

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from billing.models import (
    MeterKey,
    RateCardRule,
    credits_to_milli_credits,
    ensure_utc,
    validate_milli_credits,
    validate_rate_governance,
)


class RateCardEditConflictError(ValueError):
    """The selected tariff changed while the editor was open."""


def editable_meter(meter_key: str) -> bool:
    return meter_key in MeterKey.ALL and meter_key not in MeterKey.STORAGE_METERS and meter_key != MeterKey.OP_MEMORY_DELETE


def selector(rule: RateCardRule) -> tuple[str, str, str, str]:
    return rule.rate_card_id, rule.meter_key, rule.match_provider, rule.match_model


def exact_credits(value: int) -> str:
    whole, remainder = divmod(value, 1000)
    return f"{whole}.{remainder:03d}"


@dataclass(frozen=True)
class RateCardEdit:
    key: tuple[str, str, str, str]
    expected_version: int
    base_milli_credits: int | None
    unit_step: int | None
    step_milli_credits: int | None
    metric: str | None
    label: str | None = None
    quota_exempt: bool | None = None

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "RateCardEdit":
        card = payload.get("rate_card_id")
        meter = payload.get("meter_key")
        mode = payload.get("billing_mode")
        operation = payload.get("sub_operation")
        if any(not isinstance(value, str) or not value.strip() for value in (card, meter, mode, operation)):
            raise ValueError("rate_card_id, meter_key, billing_mode and sub_operation are required")
        if not editable_meter(meter):
            raise ValueError("select a metered operation rate")
        if set(payload) - {
            "rate_card_id", "meter_key", "billing_mode", "sub_operation", "expected_version",
            "base_credits", "unit_step", "step_credits", "metric", "label", "quota_exempt",
        }:
            raise ValueError("unsupported rate editor field")

        version = payload.get("expected_version")
        if type(version) is not int or not 1 <= version < 2**31:
            raise ValueError("expected_version must be the selected rate version")
        raw_step = payload.get("unit_step")
        if isinstance(raw_step, str) and raw_step.isascii() and raw_step.isdecimal() and len(raw_step) <= 19:
            raw_step = int(raw_step)
        units = validate_milli_credits(raw_step, field="unit_step") if raw_step is not None else None
        if units is not None and units < 1:
            raise ValueError("unit_step must be positive")

        def amount(field: str) -> int | None:
            raw = payload.get(field)
            if raw is None:
                return None
            milli = credits_to_milli_credits(raw)
            if milli < 0 or str(raw).lstrip().startswith("-"):
                raise ValueError(f"{field} must be nonnegative")
            return milli

        metric = payload.get("metric")
        if metric is not None and metric not in ("calls", "chars", "duration_ms", "events"):
            raise ValueError("select an available billing metric")
        label, exempt = payload.get("label"), payload.get("quota_exempt")
        validate_rate_governance(label, exempt)
        values = amount("base_credits"), units, amount("step_credits"), metric, label, exempt
        if all(value is None for value in values):
            raise ValueError("provide a rate or capability policy change")
        return cls((card, meter, mode, operation), version, *values)

    def replacement(self, rules: list[RateCardRule], now: datetime) -> RateCardRule:
        matching = [rule for rule in rules if rule.card_kind == "credit_rule" and selector(rule) == self.key]
        active = [
            rule for rule in matching
            if ensure_utc(rule.effective_from) <= now
            and (rule.effective_to is None or now < ensure_utc(rule.effective_to))
        ]
        current = max(active, key=lambda rule: (rule.version, ensure_utc(rule.effective_from)), default=None)
        if current is None or current.version != self.expected_version:
            raise RateCardEditConflictError("refresh pricing and select the current rate")
        ends = [ensure_utc(rule.effective_from) for rule in matching if ensure_utc(rule.effective_from) > now]
        if current.effective_to is not None:
            ends.append(ensure_utc(current.effective_to))
        pricing = {name: value for name in ("base_milli_credits", "unit_step", "step_milli_credits", "metric")
                   if (value := getattr(self, name)) is not None}
        governance_only = (self.label is not None or self.quota_exempt is not None) and all(
            value == getattr(current, name) for name, value in pricing.items()
        )
        return replace(
            current, effective_from=now, effective_to=min(ends, default=None),
            pricing_version=(current.pricing_version or current.version) if governance_only else None,
            **pricing,
            **{name: value for name in ("label", "quota_exempt")
               if (value := getattr(self, name)) is not None},
        )
