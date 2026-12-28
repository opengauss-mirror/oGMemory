"""Tests for the Memory Viewer billing UI and customer-safe pricing/ledger endpoints."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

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


def _make_viewer_and_billing_app(tmp_path, *, billing_enabled: bool = True, policy_path=None):
    billing_svc = None
    if billing_enabled:
        store = AGFSBillingStore(client=FencedFakeAGFSClient(), mount_prefix="/local")
        calc = CreditCalculator(store=store, rate_card_path=policy_path)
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

    for account, delta in (("acct-ui", "2.501"), ("second-tenant", "1.500")):
        result = tc.post(
            f"/api/v1/admin/billing/accounts/{account}/credits", headers={"X-Role": "ROOT"},
            json={"entry_type": "topup", "delta_credits": delta, "idempotency_key": f"topup-{account}"},
        )
        assert result.status_code == 201
    ledger = tc.get("/api/v1/billing/ledger", headers={"X-Role": "ADMIN"}).get_json()
    assert ledger["account_id"] == "acct-ui"
    assert ledger["ledger"]["entries"][0]["delta_milli_credits"] == 2501
    selected = tc.get("/api/v1/billing/ledger?account_id=second-tenant", headers={"X-Role": "ROOT"}).get_json()
    assert selected["account_id"] == "second-tenant"
    assert selected["quota"]["balance_milli_credits"] == 1500

    export = tc.get("/api/v1/billing/export?format=json", headers={"X-Role": "ADMIN"}).get_json()
    assert export["summary"]["total_milli_credits"] == 8000
    billing.shutdown()


def test_yaml_pricing_projects_active_rules_for_selected_tenants(tmp_path):
    app, billing = _make_viewer_and_billing_app(tmp_path)
    store = billing.store
    try:
        for account, card, base in (("acct-ui", "alice-card", 6200), ("second-tenant", "other-card", 7600)):
            store.upsert_plan(BillingPlan(card, card, rate_card_id=card))
            store.upsert_subscription(AccountSubscription(account_id=account, plan_id=card))
            store.publish_rate_cards([
                RateCardRule(card, 1, "credit_rule", MeterKey.OP_MEMORY_WRITE, base_milli_credits=base),
                RateCardRule(card, 1, "credit_rule", MeterKey.OP_MEMORY_SEARCH, base_milli_credits=1700),
                RateCardRule(
                    card, 1, "credit_rule", MeterKey.OP_MEMORY_WRITE, match_model="metric:duration_ms",
                    base_milli_credits=2000, unit_step=10000, step_milli_credits=1000,
                ),
            ])
        future = datetime.now(UTC) + timedelta(days=1)
        store.publish_rate_cards([RateCardRule("other-card", 1, "credit_rule", MeterKey.OP_MEMORY_WRITE,
                                              base_milli_credits=9900, effective_from=future)])

        client = app.test_client()
        for headers, path, price, expected in (
            ({"X-Role": "MEMBER"}, "/api/v1/billing/pricing", 6.2, "alice-card"),
            ({"X-Role": "ROOT"}, "/api/v1/billing/pricing?account_id=second-tenant", 7.6, "other-card"),
        ):
            response = client.get(path, headers=headers)
            assert response.status_code == 200
            data = response.get_json()
            write_rules = {row["sub_operation"]: row for row in data["rules"]
                           if row["meter_key"] == MeterKey.OP_MEMORY_WRITE}
            rule, timed = write_rules["*"], write_rules["metric:duration_ms"]
            assert (rule["rate_card_id"], rule["base_credits"], rule["metric"]) == (expected, price, "chars")
            assert (timed["rate_card_id"], timed["metric"], timed["unit_label"]) == (expected, "duration_ms", "秒（不含重试）")
            assert "每 10 秒（不含重试） 1 Credits" in timed["formula"]
            cap = next(row for row in data["capabilities"] if row["id"] == rule["meter_key"])
            assert cap["label"] == "记忆写入与抽取"
            assert cap["rules"] == list(write_rules.values())
            assert f"{price:g} Credits" in cap["formula"]
            search, = [row for row in data["rules"] if row["meter_key"] == MeterKey.OP_MEMORY_SEARCH]
            assert (search["rate_card_id"], search["sub_operation"], search["base_credits"]) == (expected, "*", 1.7)
            billed, _ = billing.calculator.calculate_operation_credits(
                MeterKey.OP_MEMORY_SEARCH, rate_card_id=expected, sub_operation="prefetch",
            )
            assert billed == 1700
            fallback = next(row for row in data["rules"] if row["meter_key"] == MeterKey.OP_MEMORY_READ)
            assert fallback["base_credits"] == 0.1
    finally:
        assert billing.shutdown()

def test_yaml_pricing_matches_route_presentation_to_the_effective_version(tmp_path, monkeypatch):
    now = datetime.now(UTC)
    cutover = now + timedelta(days=1)
    path = tmp_path / "versioned-route-policy.yaml"
    path.write_text(f"""
capabilities:
  - id: op.memory.write
    rules:
      - sub_operation: "metric:duration_ms"
        version: 2
        effective_from: "{cutover.isoformat()}"
        tag: Revised HTTP write
        unit_label: processing seconds
        match: {{stages: [after_turn], transports: [http]}}
        metric: duration_ms
        step_credits: 5
        unit_step: 1000
      - sub_operation: "metric:duration_ms"
        effective_to: "{cutover.isoformat()}"
        tag: Initial HTTP write
        unit_label: write seconds
        match: {{stages: [after_turn], transports: [http]}}
        metric: duration_ms
        step_credits: 3
        unit_step: 1000
""", encoding="utf-8")
    app, billing = _make_viewer_and_billing_app(tmp_path, policy_path=path)
    try:
        client = app.test_client()
        for at, version, tag, unit, step in (
            (now + timedelta(seconds=1), 1, "Initial HTTP write", "write seconds", 3),
            (cutover, 2, "Revised HTTP write", "processing seconds", 5),
        ):
            monkeypatch.setattr("billing.service.utc_now", lambda: at)
            response = client.get("/api/v1/billing/pricing", headers={"X-Role": "MEMBER"})
            assert response.status_code == 200
            route, = [row for row in response.get_json()["rules"] if row["metric"] == "duration_ms"]
            assert (route["version"], route["tag"], route["unit_label"], route["step_credits"]) == (
                version, tag, unit, step,
            )
            assert f"每 1 {unit} {step} Credits" in route["formula"]
            assert (route["stages"], route["transports"]) == (["after_turn"], ["http"])
    finally:
        assert billing.shutdown()


def test_yaml_pricing_distinguishes_routes_with_the_same_logical_operation(tmp_path):
    path = tmp_path / "route-policy.yaml"
    path.write_text("""
capabilities:
  - id: op.memory.write
    rules:
      - sub_operation: "metric:duration_ms"
        tag: Background write
        match: {stages: [after_turn], transports: [worker]}
        metric: duration_ms
        step_credits: 1
        unit_step: 10000
      - sub_operation: "metric:duration_ms"
        tag: HTTP write
        match: {stages: [after_turn], transports: [http]}
        metric: duration_ms
        step_credits: 2
        unit_step: 10000
""", encoding="utf-8")
    app, billing = _make_viewer_and_billing_app(tmp_path, policy_path=path)
    try:
        response = app.test_client().get("/api/v1/billing/pricing", headers={"X-Role": "MEMBER"})
        assert response.status_code == 200
        rows = [row for row in response.get_json()["rules"] if row["meter_key"] == MeterKey.OP_MEMORY_WRITE]
        timed = {row["tag"]: row for row in rows if row["metric"] == "duration_ms"}
        assert [(timed[tag]["transports"], timed[tag]["stages"], timed[tag]["step_credits"]) for tag in (
            "Background write", "HTTP write",
        )] == [(["worker"], ["after_turn"], 1.0), (["http"], ["after_turn"], 2.0)]
        assert {row["display_sub_operation"] for row in timed.values()} == {"metric:duration_ms"}
        assert len({row["sub_operation"] for row in timed.values()}) == 2
        assert all(row["sub_operation"].startswith("metric:duration_ms~route:") for row in timed.values())
        selected = timed["HTTP write"]
        edited = app.test_client().put("/api/v1/admin/billing/policy?account_id=acct-ui", headers={"X-Role": "ROOT"}, json={
            **{key: selected[key] for key in ("rate_card_id", "meter_key", "billing_mode", "sub_operation")},
            "expected_version": selected["version"], "step_credits": "3.000",
        })
        assert edited.status_code == 200
        updated = {row["tag"]: row for row in edited.get_json()["rules"] if row.get("metric") == "duration_ms"}
        assert (updated["HTTP write"]["sub_operation"], updated["HTTP write"]["step_credits"]) == (
            selected["sub_operation"], 3.0,
        )
        assert (updated["Background write"]["sub_operation"], updated["Background write"]["step_credits"]) == (
            timed["Background write"]["sub_operation"], 1.0,
        )
        assert updated["HTTP write"]["editable_metrics"] == []
    finally:
        assert billing.shutdown()


def test_trace_usage_keeps_its_hourly_price_across_governance_edits(tmp_path, monkeypatch):
    at = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    monkeypatch.setattr("billing.agfs_query_store.utc_now", lambda: at)
    app, billing = _make_viewer_and_billing_app(tmp_path)
    try:
        meter = MeterKey.OP_TRACE_INGEST
        price_version = billing.store.publish_rate_cards([
            RateCardRule("default", 1, "credit_rule", meter, unit_step=100, step_milli_credits=1000, effective_from=at),
        ])
        for batch in ("before", "after"):
            if batch == "after":
                at += timedelta(minutes=1)
                edit = app.test_client().put("/api/v1/admin/billing/policy", headers={"X-Role": "ROOT"}, json={
                    "rate_card_id": "default", "meter_key": meter, "billing_mode": "*", "sub_operation": "*",
                    "expected_version": price_version, "label": "Trace collection",
                })
                published = edit.get_json()["updated_rule_version"]
                assert billing.store.list_rate_edit_audit("acct-ui")[0]["details"]["version"] == published
            billing.collector.record_credit_operation(
                meter_key=meter, account_id="acct-ui", stage="trace_ingest", session_id="session",
                input_units=50, occurred_at=at, idempotency_key=batch,
            )
            assert billing.collector.flush()["credit_events"] == 1
        events = billing.store.query_usage("acct-ui", granularity="raw", meter_key=meter)["events"]
        assert sorted((r["input_units"], r["milli_credits"], r["rate_card_version"]) for r in events) == [
            (50, 0, price_version), (50, 1000, price_version),
        ]
    finally:
        assert billing.shutdown()


def test_edited_metric_replays_only_measured_units_from_their_rate_versions(tmp_path):
    app, billing = _make_viewer_and_billing_app(tmp_path)
    store, collector = billing.store, billing.collector
    try:
        meter = MeterKey.OP_MEMORY_WRITE
        ctx = RequestContext("acct-ui", "alice", "agent-1", "edited-metric", "trace")
        store.upsert_plan(BillingPlan("metric-plan", "Metric", rate_card_id="metric-card"))
        store.upsert_subscription(AccountSubscription(account_id=ctx.account_id, plan_id="metric-plan"))
        v1 = store.publish_rate_cards([
            RateCardRule("metric-card", 1, "credit_rule", meter, unit_step=1000, step_milli_credits=50, metric="chars"),
        ])
        old_at = datetime.now(UTC)
        client = app.test_client()
        headers = {"X-Role": "ROOT"}
        pending = {"meter_key": meter, "stage": "after_turn", "ctx": ctx, "resolve_subscription": True}

        def edit_metric(version, metric, step):
            response = client.put("/api/v1/admin/billing/policy?account_id=acct-ui", headers=headers, json={
                "rate_card_id": "metric-card", "meter_key": meter, "billing_mode": "*", "sub_operation": "*",
                "expected_version": version, "base_credits": "0.100", "unit_step": step,
                "step_credits": "0.050", "metric": metric,
            })
            assert response.status_code == 200
            data = response.get_json()
            rule = next(row for row in data["rules"] if row["meter_key"] == meter)
            assert rule["metric"] == metric
            assert rule["editable_metrics"] == ["calls", "chars"]
            return data["updated_rule_version"]

        with patch.object(store, "get_account_pricing_at", side_effect=TimeoutError), patch.object(collector, "_wal_dir", tmp_path / "wal"):
            collector.record_credit_operation(**pending, occurred_at=old_at, input_units=1200, unit_name="chars", idempotency_key="old-metric")
        v2 = edit_metric(v1, "calls", 1)
        call_at = datetime.now(UTC)
        with patch.object(store, "get_account_pricing_at", side_effect=TimeoutError), patch.object(collector, "_wal_dir", tmp_path / "wal"):
            collector.record_credit_operation(**pending, occurred_at=call_at, input_units=9000, unit_name="chars", idempotency_key="calls-metric")
        v3 = edit_metric(v2, "chars", 1000)
        assert collector.replay_wal() == 2
        latest = collector.record_credit_operation(**pending, input_units=2200, unit_name="chars", idempotency_key="chars-metric")
        assert (latest.input_units, latest.unit_name, latest.milli_credits, latest.rate_card_version) == (2200, "chars", 250, v3)
        events = store.query_usage(ctx.account_id, granularity="raw", meter_key=meter)["events"]
        measured = {event["idempotency_key"].rsplit(":", 1)[-1]: (
            event["input_units"], event["unit_name"], event["milli_credits"], event["rate_card_version"],
        ) for event in events}
        assert measured["old-metric"] == (1200, "chars", 100, v1)
        assert measured["calls-metric"] == (1, "calls", 150, v2)
    finally:
        assert billing.shutdown()
