"""Fixed-point CreditCalculator for customer Memory Credits and internal provider costs."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from billing.models import (
    MILLI_CREDITS_PER_CREDIT,
    MeterKey,
    RateCardRule,
    TokenKind,
    _require_int,
    ceil_div,
    ensure_utc,
    utc_now,
)
from billing.policy import (
    BillingPolicy,
    logical_operation,
    parse_billing_policy,
    read_policy_yaml,
    scoped_operation_metric,
)

logger = logging.getLogger("ogmem.billing.calculator")

_DEFAULT_CREDIT_PRICE_MICROS = 1000  # $0.001 per Credit benchmark for ROOT margin reporting
_DEFAULT_MODE_MULTIPLIERS = {"managed": 1000, "byok": 400}


def _free_credits(_: int) -> int:
    return 0


def load_rate_card_yaml(
    path: str | Path | None = None,
) -> tuple[list[RateCardRule], dict[str, Any]]:
    """Load versioned credit rules and internal cost rules from YAML."""
    _, raw = read_policy_yaml(path)
    policy = parse_billing_policy(raw)
    return _parse_rate_card(policy.rate_card_document(), policy)


def _parse_rate_card(raw: dict[str, Any], policy: BillingPolicy) -> tuple[list[RateCardRule], dict[str, Any]]:
    rate_card_id = str(raw.get("rate_card_id") or "default")
    version = _require_int(raw.get("version", 1), "version", min_value=1)
    currency = str(raw.get("currency") or "USD")
    default_eff_from = (ensure_utc(raw["effective_from"]) if raw.get("effective_from") is not None
                        else datetime.min.replace(tzinfo=UTC))
    default_eff_to = ensure_utc(raw["effective_to"]) if raw.get("effective_to") is not None else None
    rules: list[RateCardRule] = []

    for item in raw.get("credit_rules") or []:
        eff_from = ensure_utc(item["effective_from"]) if item.get("effective_from") is not None else default_eff_from
        eff_to = ensure_utc(item["effective_to"]) if item.get("effective_to") is not None else default_eff_to
        rules.append(
            RateCardRule(
                rate_card_id=str(item.get("rate_card_id") or rate_card_id),
                version=_require_int(item.get("version", version), "version", min_value=1),
                card_kind="credit_rule",
                meter_key=str(item["meter_key"]),
                match_provider=str(item.get("match_provider") or "*"),
                match_model=str(item.get("match_model") or "*"),
                base_milli_credits=item.get("base_milli_credits", 0),
                unit_step=item.get("unit_step", 1),
                step_milli_credits=item.get("step_milli_credits", 0),
                internal_cost_micros=0,
                currency=str(item.get("currency") or currency),
                effective_from=eff_from,
                effective_to=eff_to,
            )
        )

    for item in raw.get("internal_costs") or []:
        eff_from = ensure_utc(item["effective_from"]) if item.get("effective_from") is not None else default_eff_from
        eff_to = ensure_utc(item["effective_to"]) if item.get("effective_to") is not None else default_eff_to
        rules.append(
            RateCardRule(
                rate_card_id=str(item.get("rate_card_id") or rate_card_id),
                version=_require_int(item.get("version", version), "version", min_value=1),
                card_kind="internal_cost",
                meter_key=str(item["meter_key"]),
                match_provider=str(item.get("match_provider") or "*"),
                match_model=str(item.get("match_model") or "*"),
                base_milli_credits=0,
                unit_step=item.get("unit_step", 1_000_000),
                step_milli_credits=0,
                internal_cost_micros=item.get("internal_cost_micros", 0),
                currency=str(item.get("currency") or currency),
                effective_from=eff_from,
                effective_to=eff_to,
            )
        )

    keys = {(r.rate_card_id, r.version, r.card_kind, r.meter_key, r.match_provider, r.match_model) for r in rules}
    if len(keys) != len(rules):
        raise ValueError("duplicate selectors in the same billing rate card version")
    meta = {
        "rate_card_id": rate_card_id,
        "policy": policy,
        "version": version,
        "currency": currency,
        "credit_price_micros": _require_int(
            raw.get("credit_price_micros", _DEFAULT_CREDIT_PRICE_MICROS),
            "credit_price_micros",
            min_value=0,
        ),
        "billing_mode_multipliers": {
            str(k): _require_int(v, f"billing_mode_multipliers[{k}]", min_value=0)
            for k, v in (raw.get("billing_mode_multipliers") or _DEFAULT_MODE_MULTIPLIERS).items()
        },
    }
    return rules, meta


class CreditCalculator:
    """Deterministic fixed-point calculator for Memory Credits and internal costs.

    Customer-facing credit calculations depend ONLY on ``(meter_key, sub_operation,
    input_units, billing_mode)`` — never on underlying LLM token jitter.
    """

    def __init__(
        self,
        *,
        rate_card_path: str | Path | None = None,
        store: Any | None = None,
        rules: list[RateCardRule] | None = None,
        credit_price_micros: int | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self._sync_generation = 0
        self._catalog_revision: str | int | None = None
        self._next_transition_at: datetime | None = None
        self._store = store
        self._rate_card_path = rate_card_path
        yaml_rules, meta = load_rate_card_yaml(rate_card_path)
        self._policy: BillingPolicy = meta["policy"]
        self._default_rules: list[RateCardRule] = list(rules) if rules is not None else yaml_rules
        fallback = _parse_rate_card(self._policy.fallback_rate_card(), self._policy)[0] if rules is None and self._policy.capabilities else []
        self._fallback_entries = [(r, -1) for r in fallback]
        self._rule_entries = self._fallback_entries + [(r, 1) for r in self._default_rules]
        self._credit_price_micros = (
            int(credit_price_micros)
            if credit_price_micros is not None
            else int(meta.get("credit_price_micros", _DEFAULT_CREDIT_PRICE_MICROS))
        )
        self._currency = str(meta.get("currency") or "USD")
        self._mode_multipliers: dict[str, int] = dict(
            meta.get("billing_mode_multipliers") or _DEFAULT_MODE_MULTIPLIERS
        )
        self._index_rules_unlocked()
        if store is not None:
            self.sync_from_store()

    def _index_rules_unlocked(self, now: datetime | None = None) -> None:
        ref = now if now is not None else utc_now()
        by_key: dict[tuple[str, str, str, str, str], tuple[tuple[int, int, datetime], RateCardRule]] = {}
        history = {}
        future_boundaries: list[datetime] = []
        for rule, source_prio in self._rule_entries:
            lookup = (rule.rate_card_id, rule.card_kind, rule.meter_key, rule.match_provider, rule.match_model)
            rank = (source_prio, rule.version, rule.effective_from)
            history.setdefault(lookup, []).append((rank, rule))
            if rule.effective_from > ref:
                future_boundaries.append(rule.effective_from)
                continue
            if rule.effective_to is not None:
                if rule.effective_to <= ref:
                    continue
                future_boundaries.append(rule.effective_to)
            prev = by_key.get(lookup)
            if prev is None or rank >= prev[0]:
                by_key[lookup] = (rank, rule)
        self._active_index = {key: entry[1] for key, entry in by_key.items()}
        self._historical_index = {
            key: [rule for _, rule in sorted(reversed(entries), key=lambda entry: entry[0], reverse=True)]
            for key, entries in history.items()
        }
        latest_versions: dict[tuple[str, str], int] = {}
        capability_rules: dict[tuple[str, str, str], RateCardRule] = {}
        for rule in self._active_index.values():
            if rule.card_kind == "credit_rule" and scoped_operation_metric(rule.match_model) is None:
                scope = (rule.rate_card_id, rule.meter_key, rule.match_provider)
                previous = capability_rules.get(scope)
                if previous is None or (logical_operation(rule.match_model) != "*", rule.match_model) < (
                    logical_operation(previous.match_model) != "*", previous.match_model,
                ):
                    capability_rules[scope] = rule
            pair = (rule.rate_card_id, rule.card_kind)
            if rule.version > latest_versions.get(pair, 0):
                latest_versions[pair] = rule.version
        self._latest_versions = latest_versions
        self._active_capability_rules = capability_rules
        self._meters_with_quota_overrides = {
            rule.meter_key for rule in capability_rules.values() if rule.quota_exempt is not None
        }
        self._next_transition_at = min(future_boundaries) if future_boundaries else None

    def _ensure_fresh_index_unlocked(self) -> None:
        if self._next_transition_at is not None and utc_now() >= self._next_transition_at:
            self._index_rules_unlocked()

    @property
    def policy(self) -> BillingPolicy:
        return self._policy

    def _rate_card_order(self, rate_card_id: str) -> tuple[str, ...]:
        return tuple(dict.fromkeys((rate_card_id, self._policy.policy_id, "default")))

    def active_capability_rule(self, rate_card_id: str, billing_mode: str, meter_key: str) -> RateCardRule | None:
        with self._lock:
            self._ensure_fresh_index_unlocked()
            return next((
                rule for card in self._rate_card_order(rate_card_id) for mode in (billing_mode, "*")
                if (rule := self._active_capability_rules.get((card, meter_key, mode))) is not None
            ), None)

    def has_quota_override(self, meter_key: str) -> bool:
        with self._lock:
            self._ensure_fresh_index_unlocked()
            return meter_key in self._meters_with_quota_overrides

    @property
    def default_rules(self) -> list[RateCardRule]:
        return list(self._default_rules)

    @property
    def credit_price_micros(self) -> int:
        return self._credit_price_micros

    def sync_from_store(self, *, strict: bool = False, if_changed: bool = False) -> None:
        """Load persisted rate cards from BillingStore, seeding defaults if empty."""
        if self._store is None:
            return
        try:
            revision_reader = getattr(self._store, "get_rate_catalog_revision", None)
            revision = revision_reader() if callable(revision_reader) else None
            with self._lock:
                if if_changed and revision is not None and revision == self._catalog_revision:
                    return
            with self._sync_lock:
                if if_changed and callable(revision_reader):
                    revision = revision_reader()
                with self._lock:
                    if if_changed and revision is not None and revision == self._catalog_revision:
                        return
                    start_gen = self._sync_generation
                stored = self._store.list_rate_cards(active_only=False)
                if not stored and self._default_rules:
                    self._store.publish_rate_cards(self._default_rules, preserve_version=True)
                    revision = revision_reader() if callable(revision_reader) else None
                    stored = self._store.list_rate_cards(active_only=False)
                if stored:
                    entries = self._fallback_entries + [(r, 0) for r in self._default_rules] + [(r, 1) for r in stored]
                    with self._lock:
                        if self._sync_generation != start_gen:
                            return
                        self._sync_generation += 1
                        self._catalog_revision = revision
                        self._rule_entries = entries
                        self._index_rules_unlocked()
        except Exception as exc:
            if strict:
                raise
            logger.warning("Failed to sync billing rate cards from store: %s", exc)

    def set_rules(self, rules: list[RateCardRule]) -> None:
        with self._lock:
            self._sync_generation += 1
            self._rule_entries = [(r, 1) for r in rules]
            self._index_rules_unlocked()

    def effective_credit_rules(
        self, rate_card_id: str, billing_mode: str, *, pricing_at: datetime | None = None,
    ) -> list[RateCardRule]:
        with self._lock:
            now = pricing_at if pricing_at is not None else utc_now()
            if self._next_transition_at is not None and now >= self._next_transition_at:
                self._index_rules_unlocked(now)
            selected: list[RateCardRule] = []
            for card_id in self._rate_card_order(rate_card_id):
                for rule in self._active_index.values():
                    if rule.rate_card_id != card_id or rule.card_kind != "credit_rule" or rule.meter_key not in MeterKey.ALL:
                        continue
                    if self._find_credit_rule(
                        rule.meter_key, billing_mode=billing_mode, sub_operation=rule.match_model,
                        rate_card_id=rate_card_id, occurred_at=now,
                    ) is rule:
                        selected.append(rule)
            return selected

    def _operation_multiplier(self, rule: RateCardRule, billing_mode: str) -> int:
        return self._mode_multipliers.get(billing_mode, 1000) if rule.match_provider == "*" else 1000

    def operation_display_credits(self, rule: RateCardRule, billing_mode: str) -> tuple[float, float]:
        if rule.meter_key == MeterKey.OP_MEMORY_DELETE:
            return 0.0, 0.0
        multiplier = self._operation_multiplier(rule, billing_mode)
        base, step = rule.base_milli_credits * multiplier, rule.step_milli_credits * multiplier
        if step == 0:
            base = (base + 500) // 1000 * 1000
        return base / 1_000_000, step / 1_000_000

    def active_version(self, rate_card_id: str = "default", card_kind: str = "credit_rule") -> int:
        with self._lock:
            self._ensure_fresh_index_unlocked()
            return int(self._latest_versions.get((rate_card_id, card_kind), 1))

    def _find_credit_rule(
        self,
        meter_key: str,
        *,
        billing_mode: str = "managed",
        sub_operation: str = "*",
        rate_card_id: str = "default",
        occurred_at: datetime | None = None,
    ) -> RateCardRule | None:
        selector, _, fallback = sub_operation.partition("~fallback:")
        operation = logical_operation(selector)
        groups = [tuple(dict.fromkeys((selector, operation)))]
        if operation != "*" and scoped_operation_metric(selector) is None:
            groups.append(tuple(dict.fromkeys((fallback or "*", "*"))))
        with self._lock:
            ref = ensure_utc(occurred_at) if occurred_at is not None else None
            if ref is None:
                self._ensure_fresh_index_unlocked()

            def active_rule(key: tuple[str, str, str, str, str]) -> RateCardRule | None:
                if ref is None:
                    return self._active_index.get(key)
                return next((
                    rule for rule in self._historical_index.get(key, ())
                    if rule.effective_from <= ref and (rule.effective_to is None or ref < rule.effective_to)
                ), None)

            for card_id in self._rate_card_order(rate_card_id):
                for group in groups:
                    for mode in (billing_mode, "*"):
                        candidates = (active_rule((card_id, "credit_rule", meter_key, mode, selector)) for selector in group)
                        rule = max((r for r in candidates if r is not None), key=lambda r: r.pricing_version or r.version, default=None)
                        if rule is not None:
                            return rule
        return None

    def _find_internal_cost_rule(
        self,
        meter_key: str,
        *,
        provider: str = "*",
        model: str = "*",
        rate_card_id: str = "default",
    ) -> RateCardRule | None:
        prov = (provider or "*").strip().lower() or "*"
        mod = (model or "*").strip() or "*"
        mod_suffix = mod.rsplit("/", 1)[-1] if "/" in mod else mod
        candidates: list[tuple[str, str, str, str, str]] = []
        for card_id in self._rate_card_order(rate_card_id):
            candidates.append((card_id, "internal_cost", meter_key, prov, mod))
            candidates.append((card_id, "internal_cost", meter_key, "*", mod))
            if mod_suffix != mod:
                candidates.append((card_id, "internal_cost", meter_key, prov, mod_suffix))
                candidates.append((card_id, "internal_cost", meter_key, "*", mod_suffix))
            candidates.append((card_id, "internal_cost", meter_key, prov, "*"))
            candidates.append((card_id, "internal_cost", meter_key, "*", "*"))
        with self._lock:
            self._ensure_fresh_index_unlocked()
            for key in candidates:
                rule = self._active_index.get(key)
                if rule is not None:
                    return rule
        return None

    def calculate_operation_credits(
        self,
        meter_key: str,
        input_units: int = 0,
        *,
        sub_operation: str = "*",
        billing_mode: str = "managed",
        rate_card_id: str = "default",
        prior_units_by_version: dict[int, int] | None = None,
        occurred_at: datetime | None = None,
    ) -> tuple[int, int]:
        """Return ``(milli_credits, rate_card_version)`` for a customer operation."""
        version, price = self.operation_credit_pricer(
            meter_key, sub_operation=sub_operation, billing_mode=billing_mode, rate_card_id=rate_card_id,
            occurred_at=occurred_at,
        )
        if price is _free_credits:
            return 0, version
        units = int(input_units or 0) + (prior_units_by_version or {}).get(version, 0)
        return price(units), version

    def operation_credit_pricer(
        self, meter_key: str, *, sub_operation: str = "*", billing_mode: str = "managed",
        rate_card_id: str = "default", occurred_at: datetime | None = None,
    ) -> tuple[int, Callable[[int], int]]:
        """Snapshot the selected version and its price for total operation units."""
        _, version, _, price = self.operation_credit_quote(
            meter_key, sub_operation=sub_operation, billing_mode=billing_mode,
            rate_card_id=rate_card_id, occurred_at=occurred_at,
        )
        return version, price

    def operation_credit_quote(
        self, meter_key: str, *, sub_operation: str = "*", billing_mode: str = "managed",
        rate_card_id: str = "default", occurred_at: datetime | None = None,
    ) -> tuple[str, int, tuple[str, str], Callable[[int], int]]:
        """Return the matched card, version, rule selectors, and pricing function."""
        card, version, match, price, _ = self.operation_quote_with_metric(
            meter_key, sub_operation=sub_operation, billing_mode=billing_mode,
            rate_card_id=rate_card_id, occurred_at=occurred_at,
        )
        return card, version, match, price

    def operation_quote_with_metric(
        self, meter_key: str, *, sub_operation: str = "*", billing_mode: str = "managed",
        rate_card_id: str = "default", occurred_at: datetime | None = None,
    ) -> tuple[str, int, tuple[str, str], Callable[[int], int], str | None]:
        if meter_key == MeterKey.OP_MEMORY_DELETE:
            return rate_card_id, self.active_version(rate_card_id), ("*", "*"), _free_credits, None
        with self._lock:
            rule = self._find_credit_rule(
                meter_key, billing_mode=billing_mode, sub_operation=sub_operation or "*", rate_card_id=rate_card_id,
                occurred_at=occurred_at,
            )
            if rule is None:
                version = int(self._latest_versions.get((rate_card_id, "credit_rule"), 1))
                return rate_card_id, version, ("*", "*"), _free_credits, None
            multiplier = self._operation_multiplier(rule, billing_mode)

        def price(total_units: int) -> int:
            steps = ceil_div(max(0, total_units), rule.unit_step) if rule.step_milli_credits > 0 else 0
            raw_milli = int(rule.base_milli_credits) + steps * int(rule.step_milli_credits)
            return max(0, (raw_milli * multiplier + 500) // 1000)

        version = rule.pricing_version if meter_key == MeterKey.OP_TRACE_INGEST else None
        return rule.rate_card_id, int(version or rule.version), (rule.match_provider, rule.match_model), price, rule.metric

    def calculate_storage_hourly_credits(
        self,
        meter_key: str,
        quantity_units: int,
        *,
        billing_mode: str = "managed",
        rate_card_id: str = "default",
    ) -> tuple[int, int]:
        """Return ``(hourly_milli_credits, rate_card_version)`` for one hourly snapshot."""
        qty = max(0, int(quantity_units or 0))
        rule = self._find_credit_rule(
            meter_key,
            billing_mode=billing_mode,
            sub_operation="*",
            rate_card_id=rate_card_id,
        )
        if rule is None or qty == 0:
            return 0, (int(rule.version) if rule else self.active_version(rate_card_id, "credit_rule"))

        multiplier = (
            self._mode_multipliers[billing_mode]
            if rule.match_provider == "*" and billing_mode in self._mode_multipliers
            else 1000
        )
        denominator = int(rule.unit_step) * 24 * 1000
        numerator = qty * int(rule.step_milli_credits) * multiplier
        # Single exact half-up rounding across hourly amortization and billing_mode multiplier.
        hourly_milli = (numerator * 2 + denominator) // (2 * denominator)
        return max(0, hourly_milli), int(rule.version)

    def calculate_internal_cost(
        self,
        token_kind: str,
        tokens: int,
        *,
        provider: str = "*",
        model: str = "*",
        local_cache_hit: bool = False,
        rate_card_id: str = "default",
    ) -> tuple[int, str, int]:
        """Return ``(internal_cost_micros, currency, rate_card_version)`` for dark-ledger cost."""
        meter_key = TokenKind.METER_BY_KIND.get(token_kind, f"internal.{token_kind}")
        rule = self._find_internal_cost_rule(
            meter_key,
            provider=provider,
            model=model,
            rate_card_id=rate_card_id,
        )
        version = int(rule.version) if rule else self.active_version(rate_card_id, "internal_cost")
        currency = rule.currency if rule else self._currency
        if local_cache_hit or tokens <= 0 or rule is None:
            return 0, currency, version
        toks = max(0, int(tokens))
        cost_micros = (toks * int(rule.internal_cost_micros) * 2 + rule.unit_step) // (2 * rule.unit_step)
        return max(0, cost_micros), currency, version

    def credit_value_micros(self, milli_credits: int) -> int:
        """Convert billed milli-credits to benchmark internal revenue micros (ROOT margin view)."""
        mc = int(milli_credits)
        sign = -1 if mc < 0 else 1
        mag = (abs(mc) * self._credit_price_micros * 2 + MILLI_CREDITS_PER_CREDIT) // (
            2 * MILLI_CREDITS_PER_CREDIT
        )
        return sign * mag
