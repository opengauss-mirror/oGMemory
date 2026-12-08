"""Unit tests for default rate cards, CreditCalculator, and customer sanitization."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest

import billing.calculator as calc_mod
from billing.calculator import CreditCalculator, load_rate_card_yaml
from billing.models import MeterKey, RateCardRule, TokenKind
from billing.store import FORBIDDEN_CUSTOMER_KEYS, sanitize_customer_payload


def test_default_rate_card_all_meters_and_byok_multiplier():
    rules, meta = load_rate_card_yaml()
    assert meta["version"] == 1
    calc = CreditCalculator(rules=rules)

    assert calc.calculate_operation_credits(MeterKey.OP_MEMORY_WRITE, input_units=500) == (5000, 1)
    assert calc.calculate_operation_credits(MeterKey.OP_MEMORY_WRITE, input_units=2001) == (11_000, 1)
    assert calc.calculate_operation_credits(MeterKey.OP_MEMORY_COMPACT, input_units=5000) == (8000, 1)
    assert calc.calculate_operation_credits(MeterKey.OP_MEMORY_SEARCH, input_units=5) == (1000, 1)
    assert calc.calculate_operation_credits(
        MeterKey.OP_MEMORY_SEARCH, input_units=3, sub_operation="prefetch"
    ) == (500, 1)
    assert calc.calculate_operation_credits(MeterKey.OP_MEMORY_READ, input_units=1) == (100, 1)
    assert calc.calculate_operation_credits(MeterKey.OP_MEMORY_DELETE, input_units=10) == (0, 1)
    assert calc.calculate_operation_credits(MeterKey.OP_TRACE_INGEST, input_units=250) == (3000, 1)
    assert calc.calculate_operation_credits(
        MeterKey.OP_SKILL_SEDIMENT, input_units=1, sub_operation="assess"
    ) == (3000, 1)
    assert calc.calculate_operation_credits(
        MeterKey.OP_SKILL_SEDIMENT, input_units=1, sub_operation="publish"
    ) == (20_000, 1)

    managed, _ = calc.calculate_operation_credits(
        MeterKey.OP_MEMORY_WRITE, input_units=1024, billing_mode="managed"
    )
    byok, _ = calc.calculate_operation_credits(
        MeterKey.OP_MEMORY_WRITE, input_units=1024, billing_mode="byok"
    )
    assert managed == 8000
    assert byok == 3200


def test_storage_hourly_credits_internal_costs_and_hot_reload():
    calc = CreditCalculator()
    hundred_mib = 100 * 1024 * 1024
    assert calc.calculate_storage_hourly_credits(MeterKey.STORAGE_MEMORY, hundred_mib) == (208, 1)
    assert calc.calculate_storage_hourly_credits(MeterKey.STORAGE_VECTOR, 24_000) == (1000, 1)
    assert calc.calculate_storage_hourly_credits(MeterKey.STORAGE_TRACE, hundred_mib) == (83, 1)
    assert calc.calculate_storage_hourly_credits(MeterKey.STORAGE_MEMORY, 0)[0] == 0

    assert calc.calculate_internal_cost(
        TokenKind.LLM_INPUT, 1_000_000, provider="openai", model="gpt-4o-mini"
    ) == (150_000, "USD", 1)
    assert calc.calculate_internal_cost(
        TokenKind.LLM_INPUT, 1_000_000, provider="openai", model="gpt-4o-mini", local_cache_hit=True
    )[0] == 0

    class _StubStore:
        def __init__(self):
            self.rules: list[RateCardRule] = []
            self.revision = 0
            self.catalog_reads = 0

        def get_rate_catalog_revision(self):
            return self.revision

        def list_rate_cards(self, rate_card_id=None, *, card_kind=None, active_only=False):
            self.catalog_reads += 1
            return list(self.rules)

        def publish_rate_cards(self, rules, *, preserve_version=False):
            self.rules = list(rules)
            self.revision += 1
            return max((r.version for r in rules), default=1)

    store = _StubStore()
    c2 = CreditCalculator(store=store)
    store.publish_rate_cards([
        RateCardRule(
            rate_card_id="default",
            version=2,
            card_kind="credit_rule",
            meter_key=MeterKey.OP_MEMORY_READ,
            base_milli_credits=250,
            effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        )
    ])
    c2.sync_from_store(strict=True, if_changed=True)
    assert c2.calculate_operation_credits(MeterKey.OP_MEMORY_READ) == (250, 2)
    reads = store.catalog_reads
    c2.sync_from_store(strict=True, if_changed=True)
    assert store.catalog_reads == reads
    # Incremental v2 publish preserves unchanged v1 rules (never zeroes OP_MEMORY_WRITE)
    assert c2.calculate_operation_credits(MeterKey.OP_MEMORY_WRITE, input_units=1000) == (5000, 1)


def test_sanitize_customer_payload_strips_forbidden_keys_recursively():
    dirty = {
        "credits": 12.5,
        "model": "gpt-4o-mini",
        "internal_cost_micros": 900,
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read": 20,
        "cache_write": 10,
        "nested": [{"provider": "openai", "tokens": 1000, "meter_key": "op.memory.write"}],
    }
    clean = sanitize_customer_payload(dirty)
    assert clean == {"credits": 12.5, "nested": [{"meter_key": "op.memory.write"}]}
    assert "model" in FORBIDDEN_CUSTOMER_KEYS
    assert sanitize_customer_payload({"Model": "x", "credits": 1}) == {"credits": 1}


def test_effective_window_yaml_and_concurrent_sync_protection(tmp_path, monkeypatch):
    t0 = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(hours=1)
    t2 = t0 + timedelta(hours=2)
    cur_time = [t0]
    monkeypatch.setattr(calc_mod, "utc_now", lambda: cur_time[0])

    cfg = tmp_path / "window.yaml"
    cfg.write_text(
        "version: 1\ncredit_rules:\n"
        f"  - meter_key: op.memory.read\n    version: 1\n    base_milli_credits: 100\n    effective_from: '{t0.isoformat()}'\n    effective_to: '{t2.isoformat()}'\n"
        f"  - meter_key: op.memory.read\n    version: 2\n    base_milli_credits: 300\n    effective_from: '{t1.isoformat()}'\n    effective_to: '{t2.isoformat()}'\n",
        encoding="utf-8",
    )
    rules, _ = load_rate_card_yaml(cfg)
    calc = CreditCalculator(rules=rules)
    assert calc.calculate_operation_credits(MeterKey.OP_MEMORY_READ) == (100, 1)
    cur_time[0] = t1
    assert calc.calculate_operation_credits(MeterKey.OP_MEMORY_READ) == (300, 2)
    cur_time[0] = t2 + timedelta(minutes=1)
    assert calc.calculate_operation_credits(MeterKey.OP_MEMORY_READ) == (0, 1)
    assert calc.calculate_operation_credits(MeterKey.OP_MEMORY_READ, occurred_at=t0) == (100, 1)
    version, price = calc.operation_credit_pricer(MeterKey.OP_MEMORY_READ, occurred_at=t1)
    assert (version, price(1)) == (2, 300)

    # Concurrent stale sync must never regress newer set_rules(v2)
    entered, release = threading.Event(), threading.Event()
    v1_rule = RateCardRule(rate_card_id="default", version=1, card_kind="credit_rule", meter_key=MeterKey.OP_MEMORY_READ, base_milli_credits=100, effective_from=t0)
    v2_rule = RateCardRule(rate_card_id="default", version=2, card_kind="credit_rule", meter_key=MeterKey.OP_MEMORY_READ, base_milli_credits=400, effective_from=t0)

    class _SlowStore:
        def list_rate_cards(self, **kw):
            entered.set()
            release.wait(timeout=5)
            return [v1_rule]

        def publish_rate_cards(self, rs, **kw):
            return 1

    calc_sync = CreditCalculator(rules=[v1_rule])
    calc_sync._store = _SlowStore()
    th = threading.Thread(target=calc_sync.sync_from_store)
    th.start()
    assert entered.wait(timeout=5)
    calc_sync.set_rules([v2_rule])
    release.set()
    th.join(timeout=5)
    assert calc_sync.calculate_operation_credits(MeterKey.OP_MEMORY_READ) == (400, 2)

    # Scheduled stored v2 override falls back to built-in default before effective_from and after effective_to
    cur_time[0] = t0
    scheduled_v2 = RateCardRule(
        rate_card_id="default", version=2, card_kind="credit_rule",
        meter_key=MeterKey.OP_MEMORY_READ, base_milli_credits=200,
        effective_from=t1, effective_to=t2,
    )

    class _ScheduledStore:
        def list_rate_cards(self, **kw):
            return [scheduled_v2]

        def publish_rate_cards(self, rs, **kw):
            return 2

    calc_sched = CreditCalculator(store=_ScheduledStore())
    assert calc_sched.calculate_operation_credits(MeterKey.OP_MEMORY_READ) == (100, 1)
    cur_time[0] = t1
    assert calc_sched.calculate_operation_credits(MeterKey.OP_MEMORY_READ) == (200, 2)
    cur_time[0] = t2 + timedelta(minutes=1)
    assert calc_sched.calculate_operation_credits(MeterKey.OP_MEMORY_READ) == (100, 1)


def test_rate_card_yaml_validation_and_odd_denominator_rounding(tmp_path):
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text(
        "version: 1\ncredit_rules:\n  - meter_key: op.memory.read\n    unit_step: 0\n    base_milli_credits: 100\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_rate_card_yaml(bad_yaml)

    calc = CreditCalculator(
        rules=[
            RateCardRule(
                rate_card_id="default",
                version=1,
                card_kind="internal_cost",
                meter_key="internal.llm.input_tokens",
                match_provider="*",
                match_model="gpt-4o-mini",
                unit_step=3,
                internal_cost_micros=1,
                effective_from=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ]
    )
    # 2 * 1 / 3 = 0.666... -> exact half-up = 1; custom card falls back to default suffix match
    assert calc.calculate_internal_cost(
        TokenKind.LLM_INPUT, 2, provider="openai", model="openai/gpt-4o-mini", rate_card_id="custom"
    ) == (1, "USD", 1)
    assert calc.credit_value_micros(-500) == -500
