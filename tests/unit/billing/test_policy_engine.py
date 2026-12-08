from datetime import UTC, datetime
from pathlib import Path
from textwrap import dedent

from billing import (
    CreditCalculator,
    EffectiveDurationTracker,
    load_billing_policy,
    load_rate_card_yaml,
)
from billing.agfs_store import AGFSBillingStore
from billing.collector import MeteringCollector
from billing.models import AccountSubscription, BillingConfig, MeterKey, RateCardRule
from billing.service import BillingService
from core.models import RequestContext
from tests.unit.billing.test_agfs_store import FencedFakeAGFSClient


def test_default_policy_preserves_original_rates_and_skill_fallback():
    legacy_path = Path(__file__).resolve().parents[3] / "billing" / "default_rate_cards.yaml"
    legacy, _ = load_rate_card_yaml(legacy_path)
    unified = load_billing_policy().to_rate_card_rules()
    assert set(unified) == set(legacy)
    calc = CreditCalculator()
    past = datetime(2025, 1, 1, tzinfo=UTC)
    assert calc.calculate_operation_credits(MeterKey.OP_MEMORY_READ, occurred_at=past) == (100, 1)
    assert calc.calculate_operation_credits(MeterKey.OP_SKILL_SEDIMENT, occurred_at=past) == (20_000, 1)


def test_policy_routes_duration_and_keeps_published_rules_active(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text(dedent("""
        policy_id: duration-card
        version: 3
        plans:
          - plan_id: duration-plan
            name: Duration
            monthly_credits: 500
        capabilities:
          - id: op.memory.write
            rules:
              - match: {stages: [after_turn]}
                metric: chars
                base_credits: 2
                unit_step: 1000
                step_credits: 3
              - match: {stages: [after_turn]}
                sub_operation: "metric:duration_ms"
                metric: duration_ms
                base_credits: 2.0
                unit_step: 10000
                step_credits: 1.0
                effective_from: 2024-01-01T00:00:00Z
          - id: op.memory.search
            rules:
              - match: {stages: [compose]}
                metric: calls
                base_credits: 1.0
              - match: {stages: [prefetch]}
                sub_operation: prefetch
                metric: calls
                base_credits: 0.5
          - id: op.memory.read
            rules:
              - match: {stages: [read], transports: [http]}
                version: 4
                metric: calls
                base_credits: 3
                effective_to: 2030-01-01T00:00:00Z
              - metric: calls
                base_credits: 0.7
                effective_from: 2030-01-01T00:00:00Z
                effective_to: 2031-01-01T00:00:00Z
    """), encoding="utf-8")
    initial_calc = CreditCalculator(rate_card_path=path)
    for year, expected in ((2029, 100), (2030, 700), (2031, 100)):
        actual, _ = initial_calc.calculate_operation_credits(
            MeterKey.OP_MEMORY_READ, occurred_at=datetime(year, 1, 1, tzinfo=UTC),
        )
        assert actual == expected
    store = AGFSBillingStore(client=FencedFakeAGFSClient(), mount_prefix="/local")
    CreditCalculator(store=store)
    calc = CreditCalculator(rate_card_path=path, store=store)
    collector = MeteringCollector(store=store, calculator=calc, start_worker=False)
    service = BillingService(config=BillingConfig(enabled=True), store=store, calculator=calc, collector=collector)
    ctx = RequestContext("duration-account", "alice", "agent", "session", "trace")
    store.upsert_subscription(AccountSubscription(account_id=ctx.account_id, plan_id="duration-plan"))
    for stage, transport, expected in (("read", "http", 3000), ("read", "mcp", 100), ("bootstrap", "http", 100)):
        read = collector.record_credit_operation(
            ctx=ctx, stage=stage, transport=transport, meter_key=MeterKey.OP_MEMORY_READ, sub_operation="read_document",
            occurred_at=datetime(2029, 1, 1, tzinfo=UTC), idempotency_key=f"{stage}-{transport}",
            resolve_subscription=True,
        )
        assert read.milli_credits == expected
    tracker = EffectiveDurationTracker()
    tracker.record_attempt(3000, succeeded=False)
    tracker.record_retry_wait(2000)
    tracker.record_attempt(14500, succeeded=True)
    event = service.record_operation(
        ctx=ctx, stage="after_turn", sub_operation="metric:duration_ms", metrics=tracker.to_metrics(),
        retry_count=tracker.retry_count, retry_excluded_ms=tracker.retry_excluded_ms, idempotency_key="duration-event",
    )
    assert (event.meter_key, event.unit_name, event.input_units, event.milli_credits) == (
        MeterKey.OP_MEMORY_WRITE, "duration_ms", 14500, 4000,
    )
    assert event.metadata["retry_excluded_ms"] == 5000
    legacy_event = service.record_operation(
        ctx=ctx, stage="after_turn", meter_key=MeterKey.OP_MEMORY_WRITE,
        input_units=500, unit_name="chars", idempotency_key="legacy-write",
    )
    assert (legacy_event.unit_name, legacy_event.input_units, legacy_event.milli_credits) == ("chars", 500, 5000)
    prefetch = service.record_operation(
        ctx=ctx, stage="prefetch", meter_key=MeterKey.OP_MEMORY_SEARCH, metrics={"calls": 1},
        idempotency_key="prefetch-event",
    )
    assert prefetch.milli_credits == 500
    assert event.metadata["rate_card_id"] == "duration-card"
    prices = service.get_pricing(ctx)["rules"]
    assert any(r["metric"] == "duration_ms" and r["unit_step"] == 10_000 for r in prices)
    assert any(
        r["meter_key"] == MeterKey.OP_MEMORY_READ and r["transports"] == ("http",) and r["stages"] == ("read",)
        for r in prices
    )
    store.publish_rate_cards([
        RateCardRule("duration-card", 9, "credit_rule", MeterKey.OP_MEMORY_WRITE,
                     match_model="metric:duration_ms", base_milli_credits=9000),
    ], preserve_version=True)
    published = service.record_operation(ctx=ctx, stage="after_turn", metrics=tracker.to_metrics(), idempotency_key="published")
    assert (published.milli_credits, published.rate_card_version) == (9000, 9)
    qualified = calc.policy.capabilities[0].rules[1]
    version = store.publish_rate_cards([
        RateCardRule(
            "duration-card", 1, "credit_rule", MeterKey.OP_MEMORY_WRITE,
            match_model=qualified.price_selector, base_milli_credits=11000,
        ),
    ])
    updated = service.record_operation(ctx=ctx, stage="after_turn", metrics=tracker.to_metrics(), idempotency_key="updated")
    assert (updated.milli_credits, updated.rate_card_version) == (11000, version)
    assert service.shutdown()
