"""Unit tests for billing fixed-point models and ContextVar propagation."""

from __future__ import annotations

import threading
from decimal import Decimal, localcontext

import pytest

from billing.context import (
    billing_scope,
    clear_quota_warning,
    copy_billing_context,
    current_billing_context,
    get_quota_warning,
    record_quota_warning,
    run_in_billing_context,
)
from billing.models import (
    MICROS_PER_UNIT,
    MILLI_CREDITS_PER_CREDIT,
    BillingConfig,
    CreditUsageEvent,
    MeterKey,
    QuotaDecision,
    QuotaExceededError,
    RateCardRule,
    ceil_div,
    credits_to_milli_credits,
    iso_utc,
    micros_to_amount,
    milli_credits_to_credits,
)
from core.models import RequestContext
from providers.unified_config import OgMemConfig


def test_fixed_point_helpers_and_iso_utc():
    assert MILLI_CREDITS_PER_CREDIT == 1000
    assert MICROS_PER_UNIT == 1_000_000
    assert ceil_div(0, 1000) == 0
    assert ceil_div(1, 1000) == 1
    assert ceil_div(1000, 1000) == 1
    assert ceil_div(1001, 1000) == 2
    assert milli_credits_to_credits(2500) == 2.5
    assert credits_to_milli_credits(2.5) == 2500
    assert credits_to_milli_credits(0.1455) == 146
    assert credits_to_milli_credits(-0.1455) == -146
    assert credits_to_milli_credits("9223372036854775.8074") == 2**63 - 1
    assert credits_to_milli_credits("-9223372036854775.8075") == -(2**63)
    assert micros_to_amount(1_250_000) == 1.25
    assert iso_utc().endswith("Z")
    for bad_args in ((0, 0), (5, 1.5), (5.5, 2), (True, 2), (5, True)):
        with pytest.raises(ValueError):
            ceil_div(*bad_args)
    for bad_step in (0, -1, 2.9, 2.0, True, False, "2.9", None):
        with pytest.raises(ValueError):
            RateCardRule.from_dict({"card_kind": "credit_rule", "meter_key": MeterKey.OP_MEMORY_WRITE, "unit_step": bad_step})
    for field_name in ("base_milli_credits", "step_milli_credits", "internal_cost_micros"):
        for bad_amt in (0.9, -1, True):
            with pytest.raises(ValueError):
                RateCardRule.from_dict({"card_kind": "credit_rule", "meter_key": MeterKey.OP_MEMORY_WRITE, field_name: bad_amt})
    zero_rule = RateCardRule.from_dict({"card_kind": "credit_rule", "meter_key": MeterKey.OP_MEMORY_DELETE, "base_milli_credits": 0, "step_milli_credits": 0, "internal_cost_micros": 0})
    assert (zero_rule.base_milli_credits, zero_rule.step_milli_credits, zero_rule.internal_cost_micros) == (0, 0, 0)
    below_half = Decimal("0.000" + "4" + "9" * 35)
    neg_below_half = below_half.copy_negate()
    for prec in (10, 28, 60):
        with localcontext() as dctx:
            dctx.prec = prec
            assert credits_to_milli_credits(below_half) == 0
            assert credits_to_milli_credits(neg_below_half) == 0
            assert credits_to_milli_credits(Decimal("0.0005")) == 1
            assert credits_to_milli_credits(Decimal("-0.0005")) == -1
    with pytest.raises(ValueError):
        credits_to_milli_credits(float("nan"))
    err_default = QuotaExceededError("quota", decision=QuotaDecision(action="reject", mode="enforce"))
    assert err_default.http_status == 402
    err_custom = QuotaExceededError("quota", decision=QuotaDecision(action="reject", http_status=429))
    assert err_custom.http_status == 429


def test_billing_config_projection_and_event_roundtrip():
    cfg = OgMemConfig(
        billing_enabled=True,
        billing_storage_backend="agfs",
        billing_quota_enforcement_mode="enforce",
        billing_webhook_signing_key="k-123",
    )
    bcfg = BillingConfig.from_ogmem_config(cfg)
    assert bcfg.enabled is True
    assert bcfg.storage_backend == "agfs"
    assert bcfg.quota_enforcement_mode == "enforce"
    assert bcfg.webhook_secret == "k-123"

    ev = CreditUsageEvent(
        account_id="acct-1",
        stage="after_turn",
        meter_key=MeterKey.OP_MEMORY_WRITE,
        input_units=1024,
        milli_credits=8000,
        idempotency_key="credit:acct-1:1",
    )
    roundtrip = CreditUsageEvent.from_dict(ev.to_dict())
    assert roundtrip.account_id == "acct-1"
    assert roundtrip.milli_credits == 8000


def test_billing_context_cross_thread_propagation_and_quota_warning():
    ctx = RequestContext(
        account_id="acct-ctx", user_id="alice", agent_id="bot-1", session_id="s1", trace_id="t1"
    )
    seen: list[tuple[str, str, str]] = []
    with billing_scope(ctx, transport="mcp", stage="write"):
        snap = copy_billing_context(stage="bg_extract")
        t = threading.Thread(
            target=lambda: run_in_billing_context(
                snap,
                "bg_extract",
                lambda: seen.append(
                    (
                        current_billing_context().account_id,
                        current_billing_context().transport,
                        current_billing_context().stage,
                    )
                ),
            )
        )
        t.start()
        t.join(timeout=5)
    assert seen == [("acct-ctx", "mcp", "bg_extract")]
    assert current_billing_context() is None

    other = RequestContext(account_id="acct-other", user_id="bob", agent_id="a2", session_id="s2", trace_id="t2")
    with billing_scope(ctx, billing_mode="byok", client_request_id="req-a", stage="write"):
        with billing_scope(other) as isolated:
            assert (isolated.account_id, isolated.billing_mode, isolated.client_request_id) == ("acct-other", "managed", "")
        with billing_scope(account_id="acct-b") as switched:
            assert (switched.account_id, switched.user_id, switched.billing_mode, switched.client_request_id) == ("acct-b", "", "managed", "")

    clear_quota_warning()
    assert get_quota_warning() is None
    record_quota_warning("usage_pct=85.0")
    assert get_quota_warning() == "usage_pct=85.0"
    clear_quota_warning()
