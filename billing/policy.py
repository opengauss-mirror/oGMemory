"""Declarative YAML Billing Policy engine and non-retry effective duration tracker.

Separates objective multi-dimensional Trace/operation fact collection from
commercial pricing rules configured entirely in ``billing/billing.policy.yaml``.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from billing.models import (
    BillingPlan,
    MeterKey,
    RateCardRule,
    _require_int,
    credits_to_milli_credits,
    ensure_utc,
    milli_credits_to_credits,
    utc_now,
)

SUPPORTED_METRICS = ("calls", "chars", "bytes", "files", "items", "events", "duration_ms")
_METER_UNITS = {
    MeterKey.OP_MEMORY_WRITE: "chars",
    MeterKey.OP_MEMORY_COMPACT: "chars",
    MeterKey.OP_TRACE_INGEST: "events",
    MeterKey.STORAGE_MEMORY: "bytes",
    MeterKey.STORAGE_TRACE: "bytes",
    MeterKey.STORAGE_VECTOR: "items",
}

_DEFAULT_METRIC_UNITS: dict[str, dict[str, Any]] = {
    "calls": {"label": "次", "exclude_retries": False},
    "chars": {"label": "字符", "exclude_retries": False},
    "bytes": {"label": "字节", "exclude_retries": False},
    "files": {"label": "份文档", "exclude_retries": False},
    "items": {"label": "条记忆", "exclude_retries": False},
    "events": {"label": "条轨迹", "exclude_retries": False},
    "duration_ms": {"label": "秒（不含重试）", "display_divisor": 1000, "exclude_retries": True},
}

_DEFAULT_DIMENSIONS: tuple[dict[str, str], ...] = (
    {"key": "meter", "label": "按记忆能力"},
    {"key": "user", "label": "按用户"},
    {"key": "agent", "label": "按 Agent"},
    {"key": "session", "label": "按会话"},
)

_REPO_POLICY_FILE = Path(__file__).with_name("billing.policy.yaml")
_LEGACY_RATE_CARD_FILE = Path(__file__).with_name("default_rate_cards.yaml")


def scoped_operation_metric(sub_operation: str) -> str | None:
    prefix, _, metric = logical_operation(sub_operation).partition(":")
    return metric if prefix == "metric" and metric in SUPPORTED_METRICS else None


def logical_operation(selector: str) -> str:
    return selector.partition("~fallback:")[0].partition("~route:")[0]


def native_operation_metric(meter_key: str) -> str:
    return _METER_UNITS.get(meter_key, "calls")


class EffectiveDurationTracker:
    """Measure non-retry effective execution duration in milliseconds.

    Failed attempts and retry backoff sleep intervals are strictly excluded from
    ``effective_duration_ms`` and tracked separately in ``retry_excluded_ms`` so
    customers are never billed for transient infrastructure retries.
    """

    def __init__(self) -> None:
        self._effective_ms: int = 0
        self._retry_excluded_ms: int = 0
        self._retry_count: int = 0

    @property
    def effective_duration_ms(self) -> int:
        return self._effective_ms

    @property
    def retry_excluded_ms(self) -> int:
        return self._retry_excluded_ms

    @property
    def retry_count(self) -> int:
        return self._retry_count

    def record_attempt(self, elapsed_ms: int, *, succeeded: bool) -> None:
        ms = max(0, int(elapsed_ms))
        if succeeded:
            self._effective_ms = ms
        else:
            self._retry_excluded_ms += ms
            self._retry_count += 1

    def record_retry_wait(self, wait_ms: int) -> None:
        self._retry_excluded_ms += max(0, int(wait_ms))

    @contextmanager
    def attempt(self):
        """Time one execution attempt; only a non-raising attempt counts as effective."""
        started = time.monotonic()
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            elapsed = max(0, int(round((time.monotonic() - started) * 1000)))
            self.record_attempt(elapsed, succeeded=succeeded)

    def to_metrics(self, extra: dict[str, int] | None = None) -> dict[str, int]:
        metrics = dict(extra or {})
        metrics["duration_ms"] = self._effective_ms
        return metrics

    def to_metadata(self) -> dict[str, Any]:
        meta: dict[str, Any] = {"effective_duration_ms": self._effective_ms}
        if self._retry_count > 0:
            meta["retry_count"] = self._retry_count
            meta["retry_excluded_ms"] = self._retry_excluded_ms
        return meta


@dataclass(frozen=True)
class CapabilityRulePolicy:
    """Single billing rule inside a capability policy."""

    meter_key: str
    sub_operation: str = "*"
    tag: str = ""
    stages: tuple[str, ...] = ()
    transports: tuple[str, ...] = ()
    metric: str = "calls"
    unit_label: str = "次"
    base_milli_credits: int = 0
    unit_step: int = 1
    step_milli_credits: int = 0
    billing_mode: str = "*"
    version: int | None = None
    effective_from: datetime | str | None = None
    effective_to: datetime | str | None = None

    @property
    def price_selector(self) -> str:
        if not (self.stages or self.transports):
            return self.sub_operation
        route = (sorted(set(self.stages)), sorted(set(self.transports)))
        digest = hashlib.sha256(repr(route).encode("utf-8")).hexdigest()[:24]
        return f"{self.sub_operation}~route:{digest}"


    def format_formula(
        self, metric_units: dict[str, dict[str, Any]] | None = None, prices: tuple[float, float] | None = None,
    ) -> str:
        base, step = prices if prices is not None else (
            milli_credits_to_credits(self.base_milli_credits), milli_credits_to_credits(self.step_milli_credits),
        )
        base_text, step_text = (f"{value:.6f}".rstrip("0").rstrip(".") for value in (base, step))
        if base == 0 and step == 0:
            return "免费（0 Credits）"
        if step == 0:
            return f"{base_text} Credits / 次"
        u_cfg = (metric_units or _DEFAULT_METRIC_UNITS).get(self.metric, {})
        divisor = int(u_cfg.get("display_divisor", 1) or 1)
        unit_label = self.unit_label or str(u_cfg.get("label") or self.metric)
        if divisor > 1:
            step_val = self.unit_step / divisor
            step_str = f"{step_val:g} {unit_label}"
        else:
            step_str = f"{self.unit_step:,} {unit_label}"
        initial = f"基础 {base_text} Credits + " if base > 0 else ""
        rounding = "（合计四舍五入至 0.001 Credits）" if prices is not None else ""
        return f"{initial}每 {step_str} {step_text} Credits{rounding}"


@dataclass(frozen=True)
class CapabilityPolicy:
    """Declarative product capability billing definition."""

    capability_id: str
    label: str
    enabled: bool = True
    quota_exempt: bool = False
    rules: tuple[CapabilityRulePolicy, ...] = ()



@dataclass
class BillingPolicy:
    """Loaded declarative billing policy (capabilities, metrics, plans, dimensions)."""

    policy_id: str = "default"
    version: int = 1
    unit_name: str = "Credits"
    currency: str = "USD"
    credit_price_micros: int = 1000
    billing_mode_multipliers: dict[str, int] = field(
        default_factory=lambda: {"managed": 1000, "byok": 400}
    )
    analytics_dimensions: tuple[dict[str, str], ...] = _DEFAULT_DIMENSIONS
    metric_units: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {k: dict(v) for k, v in _DEFAULT_METRIC_UNITS.items()}
    )
    capabilities: tuple[CapabilityPolicy, ...] = ()
    plans: tuple[BillingPlan, ...] = ()
    source: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def rate_presentation(
        self, rate: RateCardRule, *, pricing_at: datetime | None = None,
    ) -> CapabilityRulePolicy | None:
        candidates = (
            rule for cap in self.capabilities if cap.enabled and cap.capability_id == rate.meter_key
            for rule in cap.rules if rule.price_selector == rate.match_model and rule.billing_mode in ("*", rate.match_provider)
        )
        rate_end = rate.effective_to or datetime.max.replace(tzinfo=UTC)
        active_routes = []
        for rule in candidates:
            start, end = self.rule_window(rule)
            version = rule.version or self.version
            exact_mode = rule.billing_mode == rate.match_provider
            if rate.rate_card_id == self.policy_id and exact_mode and (
                version, start, end
            ) == (rate.version, rate.effective_from, rate_end):
                return rule
            if pricing_at is not None and "~route:" in rate.match_model and start <= pricing_at < end:
                active_routes.append(((exact_mode, version, start), rule))
        selected = max(active_routes, key=lambda entry: entry[0], default=None)
        return selected[1] if selected else None

    @property
    def quota_exempt_meters(self) -> frozenset[str]:
        configured = {c.capability_id for c in self.capabilities if c.enabled and c.quota_exempt}
        return frozenset(MeterKey.QUOTA_EXEMPT_METERS | configured)

    def to_rate_card_rules(self) -> list[RateCardRule]:
        from billing.calculator import _parse_rate_card

        return _parse_rate_card(self.rate_card_document(), self)[0]

    def fallback_rate_card(self) -> dict[str, Any]:
        _, legacy = read_policy_yaml(_LEGACY_RATE_CARD_FILE)
        disabled = {cap.capability_id for cap in self.capabilities if not cap.enabled}
        return {
            "rate_card_id": self.policy_id, "version": legacy["version"],
            "credit_rules": [rule for rule in legacy["credit_rules"] if rule["meter_key"] not in disabled],
        }

    def rate_card_document(self) -> dict[str, Any]:
        if not self.capabilities:
            return self.source
        _, defaults = read_policy_yaml(_LEGACY_RATE_CARD_FILE)
        default_selectors = {
            (r["meter_key"], r["match_provider"], r["match_model"]): r for r in defaults["credit_rules"]
        }
        rules = list(self.source.get("credit_rules") or [])
        for capability in self.capabilities:
            if not capability.enabled:
                continue
            for rule in capability.rules:
                values = {
                    "meter_key": capability.capability_id, "match_provider": rule.billing_mode,
                    "match_model": rule.sub_operation, "base_milli_credits": rule.base_milli_credits,
                    "unit_step": rule.unit_step, "step_milli_credits": rule.step_milli_credits,
                }
                for field_name in ("version", "effective_from", "effective_to"):
                    if (value := getattr(rule, field_name)) is not None:
                        values[field_name] = value
                selector = (capability.capability_id, rule.billing_mode, rule.sub_operation)
                if (values != default_selectors.get(selector) or self.version != defaults["version"]
                        or self.source.get("effective_from") or self.source.get("effective_to")):
                    values["match_model"] = rule.price_selector
                if len(values["match_model"]) > 128:
                    raise ValueError(f"billing price selector exceeds 128 characters: {selector}")
                rules.append(values)
        selectors = {(r["meter_key"], r.get("match_provider") or "*", r.get("match_model") or "*") for r in rules}
        disabled = {cap.capability_id for cap in self.capabilities if not cap.enabled}
        rules.extend(
            r for r in defaults["credit_rules"]
            if r["meter_key"] not in disabled
            and (r["meter_key"], r.get("match_provider") or "*", r.get("match_model") or "*") not in selectors
        )
        return {
            **self.source,
            "rate_card_id": self.policy_id, "version": self.version, "credit_rules": rules,
            "internal_costs": self.source.get("internal_costs", defaults["internal_costs"]),
        }

    def find_rule(
        self,
        *,
        meter_key: str | None = None,
        stage: str = "",
        sub_operation: str = "*",
        transport: str = "http",
        billing_mode: str = "managed",
        occurred_at: datetime | None = None,
        is_measurable: Callable[[CapabilityRulePolicy], bool] | None = None,
    ) -> tuple[CapabilityPolicy | None, CapabilityRulePolicy | None]:
        """Match a supplied operation or infer one from the stage and transport."""
        at = ensure_utc(occurred_at) if occurred_at is not None else utc_now()
        wildcard_allowed = scoped_operation_metric(sub_operation) is None
        fallback_caps = []
        for cap in self.capabilities:
            if not cap.enabled or (meter_key and cap.capability_id != meter_key):
                continue
            active = []
            for rule in cap.rules:
                matches_operation = sub_operation in ("*", rule.sub_operation) or (wildcard_allowed and rule.sub_operation == "*")
                if stage and stage in rule.stages and matches_operation and cap not in fallback_caps:
                    fallback_caps.append(cap)
                if rule.transports and transport not in rule.transports:
                    continue
                start, end = self.rule_window(rule)
                if start <= at < end and rule.billing_mode in (billing_mode, "*") and (
                    stage in rule.stages or (meter_key and not rule.stages)
                ) and (is_measurable is None or is_measurable(rule)):
                    active.append(((rule.billing_mode == billing_mode, rule.version or self.version, start), rule))
            candidates = [rule for _, rule in sorted(active, key=lambda item: item[0], reverse=True)]
            if sub_operation != "*":
                selected = next((rule for rule in candidates if rule.sub_operation == sub_operation), None)
                if selected is None and wildcard_allowed:
                    selected = next((rule for rule in candidates if rule.sub_operation == "*"), None)
                if selected is not None or meter_key:
                    return cap, selected
                continue
            if staged := next((rule for rule in candidates if stage and stage in rule.stages), None):
                return cap, staged
            if meter_key:
                fallback = next((rule for rule in candidates if rule.sub_operation == "*"), None)
                return cap, fallback
        return (fallback_caps[0] if len(fallback_caps) == 1 else None), None

    def rule_window(self, rule: CapabilityRulePolicy) -> tuple[datetime, datetime]:
        start = rule.effective_from or self.source.get("effective_from")
        end = rule.effective_to or self.source.get("effective_to")
        return (
            ensure_utc(start) if start is not None else datetime.min.replace(tzinfo=UTC),
            ensure_utc(end) if end is not None else datetime.max.replace(tzinfo=UTC),
        )

    def validate_routes(self) -> None:
        selectors: dict[tuple[str, str, str], list[CapabilityRulePolicy]] = {}
        for cap in self.capabilities:
            if not cap.enabled:
                continue
            for rule in cap.rules:
                key = (cap.capability_id, rule.billing_mode, rule.sub_operation)
                start, end = self.rule_window(rule)
                if end <= start:
                    raise ValueError(f"effective_to must be after effective_from: {key}")
                for other in selectors.setdefault(key, []):
                    other_start, other_end = self.rule_window(other)
                    stages_overlap = not rule.stages or not other.stages or set(rule.stages).intersection(other.stages)
                    entries_overlap = not rule.transports or not other.transports or set(rule.transports).intersection(other.transports)
                    if start < other_end and other_start < end and stages_overlap and entries_overlap and (
                        rule.price_selector != other.price_selector
                    ):
                        raise ValueError(f"overlapping billing routes require distinct sub_operation selectors: {key}")
                selectors[key].append(rule)

    @staticmethod
    def extract_metric_units(
        metric: str,
        *,
        metrics: dict[str, int | float] | None = None,
        fallback_units: int = 0,
        fallback_unit_name: str = "call",
    ) -> tuple[int, str] | None:
        """Extract configured metric quantity (preferring non-retry duration for duration_ms)."""
        if metrics:
            if metric == "duration_ms":
                if "effective_duration_ms" in metrics:
                    return max(0, int(metrics["effective_duration_ms"])), "duration_ms"
                if "duration_ms" in metrics:
                    return max(0, int(metrics["duration_ms"])), "duration_ms"
                if "duration_sec" in metrics:
                    return max(0, int(round(float(metrics["duration_sec"]) * 1000))), "duration_ms"
            elif metric in metrics:
                return max(0, int(metrics[metric])), metric
        if metric == "calls":
            if fallback_unit_name in {"call", "calls", "query", "item", "operation"}:
                return max(1, int(fallback_units or 1)), "calls"
            return 1, "calls"
        if fallback_unit_name == metric:
            return max(0, int(fallback_units or 0)), metric
        return None

    def versioned_metrics(self, meter_key: str, sub_operation: str) -> tuple[str, ...]:
        if sub_operation.startswith("metric:") or meter_key in MeterKey.STORAGE_METERS:
            return ()
        if meter_key == MeterKey.OP_TRACE_INGEST:
            return ("events",)
        if native_operation_metric(meter_key) == "chars":
            return ("calls", "chars")
        return ("calls",)

    def public_rule(
        self, rule: RateCardRule, prices: tuple[float, float] | None = None, *, pricing_at: datetime | None = None,
    ) -> dict[str, Any]:
        base, step = prices if prices is not None else (
            milli_credits_to_credits(rule.base_milli_credits), milli_credits_to_credits(rule.step_milli_credits),
        )
        metric = scoped_operation_metric(rule.match_model) or rule.metric or native_operation_metric(rule.meter_key)
        payload = {
            "rate_card_id": rule.rate_card_id, "version": int(rule.version), "meter_key": rule.meter_key,
            "billing_mode": rule.match_provider, "sub_operation": rule.match_model,
            "display_sub_operation": logical_operation(rule.match_model), "metric": metric,
            "base_credits": base, "unit_step": int(rule.unit_step), "step_credits": step,
        }
        if rule.meter_key in MeterKey.STORAGE_METERS:
            return payload
        presentation = self.rate_presentation(rule, pricing_at=pricing_at)
        unit_label = (presentation.unit_label if presentation and presentation.metric == metric
                      else str(self.metric_units.get(metric, {}).get("label") or metric))
        priced = CapabilityRulePolicy(
            meter_key=rule.meter_key, metric=metric, unit_label=unit_label, unit_step=rule.unit_step,
            base_milli_credits=rule.base_milli_credits, step_milli_credits=rule.step_milli_credits,
        )
        payload.update(
            unit_label=unit_label, tag=presentation.tag if presentation else "",
            formula=priced.format_formula(self.metric_units, prices),
            stages=list(presentation.stages) if presentation else [],
            transports=list(presentation.transports) if presentation else [],
        )
        return payload

    def to_public_catalog(
        self,
        *,
        active_rules: list[dict[str, Any]] | None = None,
        capability_rules: dict[str, RateCardRule | None] | None = None,
        plans: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Build strictly sanitized customer-facing catalog for Memory Viewer & APIs."""
        rules = active_rules if active_rules is not None else [
            self.public_rule(rule) for rule in self.to_rate_card_rules() if rule.card_kind == "credit_rule"
        ]
        by_meter: dict[str, list[dict[str, Any]]] = {}
        for rule in rules:
            by_meter.setdefault(rule["meter_key"], []).append(rule)
        caps_payload = []
        for cap in self.capabilities:
            if not cap.enabled:
                continue
            card_rules = by_meter.get(cap.capability_id, [])
            unit_labels = list(dict.fromkeys(r["unit_label"] for r in card_rules if r.get("unit_label")))
            formulas = [f'{r.get("tag") or r["display_sub_operation"]} {r["formula"]}' for r in card_rules if r.get("formula")]
            governing = capability_rules.get(cap.capability_id) if capability_rules else None
            override = governing.quota_exempt if governing else None
            exempt = cap.quota_exempt if override is None else override
            caps_payload.append({
                "id": cap.capability_id, "label": (governing.label if governing else None) or cap.label,
                "quota_exempt": exempt or cap.capability_id in MeterKey.QUOTA_EXEMPT_METERS,
                "unit": " / ".join(unit_labels), "formula": "；".join(formulas), "rules": card_rules,
            })
        return {
            "policy_id": self.policy_id,
            "rate_card_version": self.version,
            "unit_name": self.unit_name,
            "analytics_dimensions": list(self.analytics_dimensions),
            "metric_units": {k: dict(v) for k, v in self.metric_units.items()},
            "capabilities": caps_payload,
            "rules": rules,
            "plans": plans if plans is not None else [p.to_dict() for p in self.plans],
        }


def _parse_credits_to_milli(item: dict[str, Any], credits_key: str, milli_key: str) -> int:
    if milli_key in item and item[milli_key] is not None:
        return _require_int(item[milli_key], milli_key, min_value=0)
    if credits_key in item and item[credits_key] is not None:
        return credits_to_milli_credits(item[credits_key])
    return 0


def load_billing_policy(path: str | Path | None = None) -> BillingPolicy:
    _, raw = read_policy_yaml(path)
    return parse_billing_policy(raw)


def read_policy_yaml(path: str | Path | None = None) -> tuple[Path, dict[str, Any]]:
    import yaml

    resolved = Path(path) if path is not None else _REPO_POLICY_FILE
    raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"invalid billing policy YAML: {resolved}")
    return resolved, raw


def parse_billing_policy(raw: dict[str, Any]) -> BillingPolicy:
    policy_id = str(raw.get("policy_id") or raw.get("rate_card_id") or "default")
    version = _require_int(raw.get("version", 1), "version", min_value=1)
    currency = str(raw.get("currency") or "USD")
    unit_name = str(raw.get("unit_name") or "Credits")

    metric_units = {k: dict(v) for k, v in _DEFAULT_METRIC_UNITS.items()}
    for k, v in (raw.get("metric_units") or {}).items():
        if isinstance(v, dict):
            metric_units[str(k)] = dict(v)

    raw_dims = raw.get("analytics_dimensions")
    dims = (
        tuple({"key": str(d["key"]), "label": str(d["label"])} for d in raw_dims if isinstance(d, dict))
        if isinstance(raw_dims, list) and raw_dims
        else _DEFAULT_DIMENSIONS
    )

    capabilities: list[CapabilityPolicy] = []
    for cap_raw in raw.get("capabilities") or []:
        cap_id = str(cap_raw["id"])
        cap_rules: list[CapabilityRulePolicy] = []
        for r_raw in cap_raw.get("rules") or []:
            metric = str(r_raw.get("metric") or "calls")
            if metric not in metric_units:
                raise ValueError(f"unsupported billing metric '{metric}' in capability '{cap_id}'")
            sub_operation = str(r_raw.get("sub_operation") or "*")
            if logical_operation(sub_operation) != sub_operation:
                raise ValueError("use the unqualified sub_operation in billing policy")
            operation_metric = scoped_operation_metric(sub_operation)
            if sub_operation.startswith("metric:") and operation_metric is None:
                raise ValueError(f"unsupported billing metric selector '{sub_operation}'")
            native_metric = native_operation_metric(cap_id)
            if cap_id == MeterKey.OP_TRACE_INGEST or cap_id in MeterKey.STORAGE_METERS:
                if metric != native_metric or sub_operation != "*":
                    raise ValueError(f"{cap_id} requires the wildcard selector and {native_metric} units")
            elif metric != (operation_metric or native_metric):
                raise ValueError(f"{cap_id}/{sub_operation} requires {native_metric} units or a metric:{metric} selector")
            match = r_raw.get("match") or {}
            if cap_id in MeterKey.STORAGE_METERS and (match.get("stages") or match.get("transports")):
                raise ValueError(f"{cap_id} does not support stage or transport conditions")
            cap_rules.append(
                CapabilityRulePolicy(
                    meter_key=cap_id,
                    sub_operation=sub_operation,
                    tag=str(r_raw.get("tag") or ""),
                    stages=tuple(str(s) for s in (match.get("stages") or ())),
                    transports=tuple(str(t) for t in (match.get("transports") or ())),
                    metric=metric,
                    unit_label=str(r_raw.get("unit_label") or metric_units[metric].get("label") or metric),
                    base_milli_credits=_parse_credits_to_milli(r_raw, "base_credits", "base_milli_credits"),
                    unit_step=_require_int(r_raw.get("unit_step", 1), "unit_step", min_value=1),
                    step_milli_credits=_parse_credits_to_milli(r_raw, "step_credits", "step_milli_credits"),
                    billing_mode=str(r_raw.get("billing_mode") or "*"),
                    version=r_raw.get("version"),
                    effective_from=r_raw.get("effective_from"),
                    effective_to=r_raw.get("effective_to"),
                )
            )
        capabilities.append(
            CapabilityPolicy(
                capability_id=cap_id,
                label=str(cap_raw.get("label") or cap_id),
                enabled=bool(cap_raw.get("enabled", True)),
                quota_exempt=bool(cap_raw.get("quota_exempt", False)),
                rules=tuple(cap_rules),
            )
        )

    plans: list[BillingPlan] = []
    for p_raw in raw.get("plans") or []:
        monthly_milli = _parse_credits_to_milli(p_raw, "monthly_credits", "monthly_milli_credits")
        plans.append(
            BillingPlan(
                plan_id=str(p_raw["plan_id"]),
                name=str(p_raw.get("name") or p_raw["plan_id"]),
                billing_mode=str(p_raw.get("billing_mode") or "managed"),
                monthly_milli_credits=monthly_milli,
                rate_card_id=str(p_raw.get("rate_card_id") or policy_id),
                quota_policy=dict(p_raw.get("quota_policy") or {}),
                is_active=bool(p_raw.get("is_active", True)),
            )
        )

    policy = BillingPolicy(
        policy_id=policy_id,
        version=version,
        unit_name=unit_name,
        currency=currency,
        credit_price_micros=_require_int(raw.get("credit_price_micros", 1000), "credit_price_micros", min_value=0),
        billing_mode_multipliers={
            str(k): _require_int(v, f"billing_mode_multipliers[{k}]", min_value=0)
            for k, v in (raw.get("billing_mode_multipliers") or {"managed": 1000, "byok": 400}).items()
        },
        analytics_dimensions=dims,
        metric_units=metric_units,
        capabilities=tuple(capabilities),
        plans=tuple(plans),
        source=raw,
    )
    policy.validate_routes()
    return policy
