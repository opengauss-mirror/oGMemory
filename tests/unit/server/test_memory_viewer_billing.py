"""Tests for the Memory Viewer billing UI and customer-safe pricing/ledger endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from flask import Flask, jsonify, request

from billing.agfs_store import AGFSBillingStore
from billing.calculator import CreditCalculator
from billing.collector import MeteringCollector
from billing.models import (
    AccountSubscription,
    BillingConfig,
    BillingPlan,
    CreditUsageEvent,
    MeterKey,
    RateCardRule,
)
from billing.quota import QuotaGuard
from billing.service import BillingDisabledError, BillingService
from core.models import RequestContext, Role
from server.auth import AuthorizationError
from server.billing_api import create_billing_blueprint
from server.memory_viewer import create_memory_viewer_blueprint
from tests.unit.billing.test_agfs_store import FencedFakeAGFSClient


def _make_viewer_and_billing_app(tmp_path, *, billing_enabled: bool = True):
    billing_svc = None
    if billing_enabled:
        store = AGFSBillingStore(client=FencedFakeAGFSClient(), mount_prefix="/local")
        calc = CreditCalculator(store=store)
        collector = MeteringCollector(
            store=store, calculator=calc, wal_fallback_dir=str(tmp_path / "wal"), start_worker=False
        )
        billing_svc = BillingService(
            config=BillingConfig(enabled=True, storage_backend="agfs"),
            store=store,
            calculator=calc,
            collector=collector,
            quota_guard=QuotaGuard(store=store, mode="shadow", cache_ttl_sec=0),
        )
        store.upsert_plan(BillingPlan("ui-plan", "Viewer Test", monthly_milli_credits=10000))
        store.upsert_subscription(AccountSubscription(account_id="acct-ui", plan_id="ui-plan"))
        store.upsert_subscription(AccountSubscription(account_id="second-tenant", plan_id="ui-plan"))
        store.write_credit_events([
            CreditUsageEvent(
                account_id="acct-ui", user_id="alice", stage="after_turn",
                meter_key=MeterKey.OP_MEMORY_WRITE, input_units=1024, milli_credits=8000,
                idempotency_key="credit:ui:1", occurred_at=datetime.now(UTC),
            )
        ])

    stub_svc = SimpleNamespace(
        _cfg=SimpleNamespace(billing_enabled=billing_enabled),
        default_agent_id="agent-1",
        get_billing_service=lambda: billing_svc,
        get_auth_service=lambda: SimpleNamespace(role_control_active=lambda: True),
        get_tenant_admin_service=lambda: SimpleNamespace(
            list_agents=lambda ctx, acct: {"agents": [{"agent_id": "agent-1", "owner_user_id": "alice"}]},
            list_visible_agent_ids=lambda acct, uid, cfg: ["agent-1"],
        ),
    )

    def _ctx(params, **_kw):
        role_name = (request.headers.get("X-Role") or "ADMIN").upper()
        return RequestContext(
            account_id=request.headers.get("X-Account", "acct-ui"),
            user_id=request.headers.get("X-User", "alice"),
            agent_id="agent-1", session_id="s-ui", trace_id="t-ui", role=Role[role_name],
        )

    def _err(exc):
        if isinstance(exc, BillingDisabledError):
            return jsonify({"error": str(exc), "code": "BILLING_DISABLED"}), 503
        if isinstance(exc, (AuthorizationError, PermissionError)):
            return jsonify({"error": str(exc)}), 403
        return jsonify({"error": str(exc)}), 500

    app = Flask(__name__)
    app.register_blueprint(create_memory_viewer_blueprint(lambda: stub_svc, _ctx, _err))
    app.register_blueprint(create_billing_blueprint(lambda: stub_svc, _ctx, _err))
    return app, billing_svc


def test_memory_viewer_serves_billing_assets_html_and_scope_flag(tmp_path):
    app, billing = _make_viewer_and_billing_app(tmp_path, billing_enabled=True)
    tc = app.test_client()

    res_js = tc.get("/memory-viewer/billing.js")
    assert res_js.status_code == 200 and "window.billingPanel" in res_js.get_data(as_text=True)
    assert "script-src 'self'" in res_js.headers.get("Content-Security-Policy", "")
    assert ".billing-table-wrap" in tc.get("/memory-viewer/billing.css").get_data(as_text=True)

    html = tc.get("/memory-viewer/").get_data(as_text=True)
    for token in ('data-view="billing"', 'id="billing-view"', 'id="billing-tab-wallet"',
                  'id="billing-tab-pricing"', 'id="billing-detail-dialog"', "/memory-viewer/billing.js"):
        assert token in html
    scope = tc.get("/api/v1/memory-viewer/scope?includeAgents=false", headers={"X-Role": "MEMBER"}).get_json()
    assert scope["billing_enabled"] is True
    assert scope["role"] == "MEMBER"

    quota = tc.get("/api/v1/billing/quota", headers={"X-Role": "MEMBER"}).get_json()
    assert quota["action"] == "allow"
    assert quota["warning"] is True
    card = "tenant-viewer-rate"
    billing.store.upsert_plan(BillingPlan(card, "Custom Viewer Rates", rate_card_id=card))
    billing.store.upsert_subscription(AccountSubscription(account_id="acct-ui", plan_id=card, billing_mode="byok"))
    version = billing.store.publish_rate_cards([
        RateCardRule(card, 1, "credit_rule", MeterKey.OP_MEMORY_SEARCH, base_milli_credits=1701, step_milli_credits=3),
    ])
    pricing = tc.get("/api/v1/billing/pricing", headers={"X-Role": "MEMBER"}).get_json()
    search, = [rule for rule in pricing["rules"] if rule["meter_key"] == MeterKey.OP_MEMORY_SEARCH]
    assert (pricing["billing_mode"], search["sub_operation"], search["base_credits"], search["step_credits"]) == (
        "byok", "*", 0.6804, 0.0012,
    )
    read, = [rule for rule in pricing["rules"] if rule["meter_key"] == MeterKey.OP_MEMORY_READ]
    assert read["base_credits"] == 0.04
    assert billing.calculator.calculate_operation_credits(
        MeterKey.OP_MEMORY_SEARCH, 1, rate_card_id=card, sub_operation="prefetch", billing_mode="byok",
    ) == (682, version)

    billing.shutdown()
