"""Unit tests for authenticated billing REST endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from flask import Flask, jsonify

from billing.agfs_store import AGFSBillingStore
from billing.calculator import CreditCalculator
from billing.collector import MeteringCollector
from billing.models import BillingConfig, CreditUsageEvent, MeterKey, QuotaExceededError
from billing.quota import QuotaGuard
from billing.service import BillingDisabledError, BillingService
from core.models import RequestContext, Role
from server.auth import AuthorizationError
from server.billing_api import create_billing_blueprint
from tests.unit.billing.test_agfs_store import FencedFakeAGFSClient


def _make_app(billing_svc: BillingService | None):
    app = Flask(__name__)
    stub_svc = SimpleNamespace(get_billing_service=lambda: billing_svc)

    def _ctx(params: dict[str, Any], **_kw: Any) -> RequestContext:
        from flask import request

        role_name = (request.headers.get("X-Role") or "MEMBER").upper()
        return RequestContext(
            account_id=request.headers.get("X-Account", "acct-a"),
            user_id=request.headers.get("X-User", "alice"),
            agent_id="agent-1",
            session_id="s1",
            trace_id="t1",
            role=Role[role_name],
        )

    def _err(exc: Exception):
        if isinstance(exc, QuotaExceededError):
            return jsonify({"error": str(exc), "code": exc.error_code}), exc.http_status
        if isinstance(exc, BillingDisabledError):
            return jsonify({"error": str(exc), "code": "BILLING_DISABLED"}), 503
        if isinstance(exc, (AuthorizationError, PermissionError)):
            return jsonify({"error": str(exc)}), 403
        if isinstance(exc, ValueError):
            return jsonify({"error": str(exc)}), 400
        return jsonify({"error": str(exc)}), 500

    app.register_blueprint(create_billing_blueprint(lambda: stub_svc, _ctx, _err))
    return app


def test_billing_rest_blueprint_rbac_disabled_and_admin_crud(tmp_path):
    # Disabled returns 503 BILLING_DISABLED
    tc_off = _make_app(None).test_client()
    res_off = tc_off.get("/api/v1/billing/summary")
    assert res_off.status_code == 503 and res_off.get_json()["code"] == "BILLING_DISABLED"

    store = AGFSBillingStore(client=FencedFakeAGFSClient(), mount_prefix="/local")
    calc = CreditCalculator(store=store)
    collector = MeteringCollector(store=store, calculator=calc, wal_fallback_dir=str(tmp_path / "wal"), start_worker=False)
    billing = BillingService(
        config=BillingConfig(enabled=True, storage_backend="agfs"),
        store=store,
        calculator=calc,
        collector=collector,
        quota_guard=QuotaGuard(store=store, mode="shadow", cache_ttl_sec=0),
    )
    recorded_at = datetime.now(UTC)
    store.write_credit_events([
        CreditUsageEvent(
            account_id="acct-a", user_id="alice", stage="after_turn",
            meter_key=MeterKey.OP_MEMORY_WRITE, input_units=1024, milli_credits=8000,
            idempotency_key="credit:a:1", occurred_at=recorded_at,
        )
    ])

    tc = _make_app(billing).test_client()
    m_hdr = {"X-Account": "acct-a", "X-User": "alice", "X-Role": "MEMBER"}
    a_hdr = {"X-Account": "acct-a", "X-User": "admin-a", "X-Role": "ADMIN"}
    r_hdr = {"X-Account": "acct-a", "X-User": "root", "X-Role": "ROOT"}

    assert tc.get("/api/v1/billing/summary", headers=m_hdr).status_code == 200
    assert tc.get("/api/v1/billing/storage", headers=m_hdr).status_code == 403
    assert tc.get("/api/v1/billing/storage", headers=a_hdr).status_code == 200
    assert tc.get("/api/v1/billing/export?format=csv", headers=a_hdr).status_code == 200
    assert tc.get("/api/v1/admin/billing/cost-margin", headers=a_hdr).status_code == 403
    assert tc.get("/api/v1/admin/billing/cost-margin", headers=r_hdr).status_code == 200
    assert tc.post("/api/v1/admin/billing/plans", json={"plan_id": "team", "name": "Team", "monthly_milli_credits": 500_000}, headers=r_hdr).status_code == 201
    assert tc.put("/api/v1/admin/billing/accounts/acct-a/subscription", json={"plan_id": "team", "status": "active"}, headers=r_hdr).status_code == 200
    res_g = tc.post(
        "/api/v1/admin/billing/accounts/acct-a/credits",
        json={"entry_type": "grant", "delta_milli_credits": 100_000, "note": "promo", "idempotency_key": "g1"},
        headers=r_hdr,
    )
    assert res_g.status_code == 201 and res_g.get_json()["entry"]["balance_after"] == 100_000
    assert len(tc.get("/api/v1/admin/billing/accounts/acct-a/ledger", headers=r_hdr).get_json()["entries"]) == 1
    topup = tc.post(
        "/api/v1/admin/billing/accounts/acct-a/credits",
        json={"entry_type": "topup", "delta_credits": "0.0015", "idempotency_key": "topup-2"},
        headers=r_hdr,
    )
    assert topup.status_code == 201
    assert topup.get_json()["entry"]["delta_milli_credits"] == 2
    assert topup.get_json()["entry"]["balance_after"] == 100_002
    member_quota = tc.get("/api/v1/billing/quota", headers=m_hdr)
    assert member_quota.status_code == 200 and member_quota.get_json()["action"] == "allow"
    admin_quota = tc.get("/api/v1/billing/quota", headers=a_hdr)
    assert admin_quota.status_code == 200 and admin_quota.get_json()["balance_milli_credits"] == 100_002

    reconciled = tc.post(
        "/api/v1/admin/billing/reconcile",
        json={"account_id": "acct-a", "from": recorded_at.replace(minute=0, second=0, microsecond=0).isoformat(),
              "to": recorded_at.isoformat(), "run_storage_snapshot": False},
        headers=r_hdr,
    )
    assert reconciled.status_code == 200
    assert reconciled.get_json()["accounts_reconciled"] == reconciled.get_json()["events_replayed"] == 1

    endpoint = "/api/v1/admin/billing/accounts/acct-boundary/credits"
    first_credit = {"delta_milli_credits": 1, "idempotency_key": "boundary:first"}
    first = tc.post(endpoint, json=first_credit, headers=r_hdr)
    at_limit = tc.post(endpoint, json={"delta_credits": "9223372036854775.806", "idempotency_key": "boundary:limit"}, headers=r_hdr)
    retry = tc.post(endpoint, json=first_credit, headers=r_hdr)
    assert first.status_code == at_limit.status_code == retry.status_code == 201
    assert retry.get_json()["entry"] == first.get_json()["entry"]
    assert retry.get_json()["subscription"]["milli_credit_balance"] == 2**63 - 1
    billing.shutdown()
