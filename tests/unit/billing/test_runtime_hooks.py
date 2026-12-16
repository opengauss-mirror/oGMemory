"""Integration tests for runtime billing hooks across HTTP, MemoryService, OutboxWorker, and Skills."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import UTC, datetime
from types import SimpleNamespace

from billing.agfs_store import AGFSBillingStore
from billing.calculator import CreditCalculator
from billing.collector import MeteringCollector
from billing.models import (
    AccountSubscription,
    BillingConfig,
    BillingPlan,
    CreditUsageEvent,
    MeterKey,
)
from billing.service import BillingService
from core.models import IndexRecord, OutboxEvent, RequestContext, Role
from fs.agfs_adapter.agfs_trace_store import AGFSTraceEventStore
from index.outbox_worker import OutboxWorker
from providers.token_tracker import TokenTracker
from providers.unified_config import OgMemConfig
from server import app as server_app
from server.control_plane_store import ControlPlaneStore
from server.memory_service import MemoryService
from skills.sedimentation import SkillSedimentationService
from tests.unit.billing.test_agfs_store import FencedFakeAGFSClient
from tests.unit.fs.test_agfs_trace_store import _MemoryAGFS
from tests.unit.skills.test_sedimentation import (
    FakeFS,
    FakeLLM,
    FakeStore,
    _assessment,
    _settings,
    _turn,
)


def _make_billing(tmp_path, *, quota_mode: str = "shadow"):
    store = AGFSBillingStore(client=FencedFakeAGFSClient(), mount_prefix="/local")
    calc = CreditCalculator(store=store)
    collector = MeteringCollector(
        store=store, calculator=calc, wal_fallback_dir=str(tmp_path / "wal"), start_worker=False
    )
    config = BillingConfig(enabled=True, quota_enforcement_mode=quota_mode, storage_backend="agfs", quota_cache_ttl_sec=0)
    billing = BillingService(config=config, store=store, calculator=calc, collector=collector)
    return store, billing


def _bind_authenticated_billing(monkeypatch, tmp_path, billing, *, account_id, admin_api_keys, root_api_key=None):
    service = MemoryService(
        config=OgMemConfig(
            provider="mock", account_id=account_id, role_control_enabled=True,
            admin_api_keys=admin_api_keys, root_api_key=root_api_key, billing_enabled=True,
        ),
        defer_start=True,
    )
    service._billing_service = billing
    service._control_store = ControlPlaneStore(mount_prefix="", local_root=str(tmp_path / "auth"))
    monkeypatch.setattr(server_app, "_service", service)
    return service


def test_authenticated_http_context_reports_quota_warning_and_records_usage(monkeypatch, tmp_path):
    store, billing = _make_billing(tmp_path, quota_mode="enforce")
    store.upsert_plan(
        BillingPlan(
            plan_id="warn-plan",
            name="Warn",
            monthly_milli_credits=10_000,
            quota_policy={"overage_action": "degrade", "alert_threshold_pct": 80},
        )
    )
    store.upsert_subscription(AccountSubscription(account_id="acct-http", plan_id="warn-plan", status="active"))
    store.write_credit_events([
        CreditUsageEvent(
            account_id="acct-http", stage="after_turn", meter_key=MeterKey.OP_MEMORY_WRITE,
            input_units=1024, milli_credits=8500, idempotency_key="credit:acct-http:seed",
            occurred_at=datetime.now(UTC),
        )
    ])
    service = _bind_authenticated_billing(
        monkeypatch, tmp_path, billing, account_id="acct-http", admin_api_keys=["acct-http:runtime-admin"],
    )
    session_context = {"messages": [{"role": "user", "content": "Stored context"}]}
    monkeypatch.setattr(service, "get_session_manager", lambda ctx=None: SimpleNamespace(
        get_context=lambda session_id, budget, ctx: session_context,
    ))

    tc = server_app.app.test_client()
    headers = {"X-API-Key": "runtime-admin"}
    res = tc.get("/api/v1/sessions/sess-1/context", headers=headers)
    assert res.status_code == 200
    assert res.get_json() == session_context
    assert res.headers["X-OGMem-Quota-Warning"] == "credit_quota_warning"
    billing.flush()
    summary = tc.get("/api/v1/billing/summary", headers=headers)
    assert summary.status_code == 200 and summary.get_json()["total_milli_credits"] == 8600
    billing.shutdown()


def test_authenticated_bootstrap_uses_tenant_subscription_pricing(monkeypatch, tmp_path):
    store, billing = _make_billing(tmp_path)
    tenants = {"acct-managed": ("managed", 100), "acct-byok": ("byok", 40)}
    _bind_authenticated_billing(
        monkeypatch, tmp_path, billing, account_id="acct-managed",
        admin_api_keys=[f"{account}:runtime-{mode}" for account, (mode, _) in tenants.items()],
    )
    tc = server_app.app.test_client()
    for account, (mode, _) in tenants.items():
        store.upsert_subscription(AccountSubscription(account_id=account, plan_id="free", billing_mode=mode))
        response = tc.post("/api/v1/bootstrap", headers={"X-API-Key": f"runtime-{mode}"},
                           json={"sessionId": "bootstrap-session"})
        assert response.status_code == 200 and response.get_json() == {"bootstrapped": True}
    billing.flush()
    for account, (mode, credits) in tenants.items():
        response = tc.get("/api/v1/billing/usage?granularity=raw", headers={"X-API-Key": f"runtime-{mode}"})
        assert response.status_code == 200
        event, = response.get_json()["events"]
        assert (event["account_id"], event["billing_mode"], event["milli_credits"]) == (account, mode, credits)
        assert (event["stage"], event["meter_key"], event["input_units"]) == ("bootstrap", MeterKey.OP_MEMORY_READ, 1)
    billing.shutdown()


def test_authenticated_bootstrap_and_trace_use_published_plan_rate_card(monkeypatch, tmp_path):
    _, billing = _make_billing(tmp_path)
    account_id = "acct-custom"
    rate_card_id = "runtime-custom"
    service = _bind_authenticated_billing(
        monkeypatch, tmp_path, billing, account_id=account_id,
        admin_api_keys=[f"{account_id}:runtime-tenant"], root_api_key="runtime-root",
    )
    service._trace_event_store = AGFSTraceEventStore(client=_MemoryAGFS())
    tc = server_app.app.test_client()
    root = {"X-API-Key": "runtime-root"}
    tenant = {"X-API-Key": "runtime-tenant"}

    published = tc.post("/api/v1/admin/billing/rate-cards", headers=root, json={"rules": [
        {"rate_card_id": rate_card_id, "card_kind": "credit_rule", "meter_key": MeterKey.OP_MEMORY_READ,
         "base_milli_credits": 700},
        {"rate_card_id": rate_card_id, "card_kind": "credit_rule", "meter_key": MeterKey.OP_TRACE_INGEST,
         "unit_step": 2, "step_milli_credits": 150},
    ]})
    assert published.status_code == 201
    version = published.get_json()["version"]
    plan = tc.post("/api/v1/admin/billing/plans", headers=root, json={
        "plan_id": "runtime-plan", "name": "Runtime", "rate_card_id": rate_card_id,
    })
    assert plan.status_code == 201 and plan.get_json()["rate_card_id"] == rate_card_id
    subscribed = tc.put(f"/api/v1/admin/billing/accounts/{account_id}/subscription", headers=root,
                        json={"plan_id": "runtime-plan"})
    assert subscribed.status_code == 200 and subscribed.get_json()["plan_id"] == "runtime-plan"

    session_id = "runtime-custom-session"
    bootstrap = tc.post("/api/v1/bootstrap", headers=tenant, json={"sessionId": session_id})
    assert bootstrap.status_code == 200 and bootstrap.get_json() == {"bootstrapped": True}
    for sequence in range(3):
        trace = tc.post("/api/v1/trace/events", headers=tenant, json={
            "request_id": f"trace-{sequence}", "session_id": session_id,
            "event": {"event_type": "tool_success", "tool_name": "inventory", "result": "completed"},
        })
        assert trace.status_code == 200 and trace.get_json()["inserted"] is True

    billing.flush()
    raw = tc.get("/api/v1/billing/usage?granularity=raw", headers=tenant)
    assert raw.status_code == 200
    events = raw.get_json()["events"]
    assert {(row["account_id"], row["stage"], row["meter_key"], row["input_units"],
             row["milli_credits"], row["metadata"]["rate_card_id"], row["rate_card_version"])
            for row in events} == {
        (account_id, "bootstrap", MeterKey.OP_MEMORY_READ, 1, 700, rate_card_id, version),
        (account_id, "trace_ingest", MeterKey.OP_TRACE_INGEST, 3, 300, rate_card_id, version),
    }
    assert len(events) == 2
    billing.shutdown()


def test_billing_enabled_memory_service_buffers_a_short_turn(monkeypatch, tmp_path):
    _, billing = _make_billing(tmp_path)
    svc = MemoryService(config=OgMemConfig(billing_enabled=True), defer_start=True)
    svc._billing_service = billing
    monkeypatch.setattr(svc, "_get_context_fs", SimpleNamespace)
    ctx = RequestContext("acct-ms", "alice", "agent-1", "sess-ms", "trace-ms", role=Role.ADMIN)
    result = svc.after_turn({"sessionId": ctx.session_id, "messages": [{"role": "user", "content": "hi"}], "_ctx": ctx})
    assert result["ok"] is True and result["source_status"] == "BUFFERED"
    billing.shutdown()


def test_outbox_worker_distributes_dark_ledger_billing_across_tenants(tmp_path):
    store, billing = _make_billing(tmp_path)

    class _TrackedEmbedder:
        def __init__(self):
            self.token_tracker = TokenTracker(model="text-embedding-3-small", provider="openai")
            self.token_tracker.set_billing_sink(billing.build_provider_sink())
            self.call_count = 0

        def embed_texts(self, texts):
            self.call_count += 1
            self.token_tracker.record_embed(900)
            return [[0.1, 0.2] for _ in texts]

    embedder = _TrackedEmbedder()
    worker = OutboxWorker(vector_index=SimpleNamespace(upsert=lambda recs: None), embedder=embedder)
    events = []
    for idx, acct in enumerate(["acct-1", "acct-2", "acct-1"]):
        uri = f"ctx://{acct}/users/u1/memories/events/e-{idx}"
        rec = IndexRecord(f"id-{idx}", uri, 0, "hello", {"account_id": acct, "owner_space": "user:u1"})
        ev = OutboxEvent(
            event_id=f"ev-{idx}", event_type="UPSERT_CONTEXT", uri=uri,
            payload={"uri": uri, "records": [{"id": rec.id, "uri": rec.uri, "level": 0, "text": rec.text, "filters": rec.filters, "metadata": {}}]},
            status="PENDING",
        )
        events.append((uri, ev))

    outbox_store = SimpleNamespace(try_acquire=lambda ev, uri, wid: True, mark_done=lambda ev, uri: None)
    stats = {"processed": 0, "succeeded": 0, "failed": 0, "moved_to_dlq": 0, "skipped": 0}
    with ExitStack() as stack:
        worker._process_pending_events(events, outbox_store, stats, "w1", [], stack)

    assert embedder.call_count == 1
    billing.flush()
    margin = store.query_cost_margin(group_by="account")
    by_acct = {row["account"]: row["embed_tokens"] for row in margin["breakdown"]}
    assert by_acct["acct-1"] == 600 and by_acct["acct-2"] == 300
    billing.shutdown()


def test_skill_sedimentation_assesses_and_charges_candidate(tmp_path):
    store, billing = _make_billing(tmp_path, quota_mode="enforce")
    turn = _turn()
    account_id = turn["account_id"]
    store.upsert_plan(BillingPlan(plan_id="skill", name="Skill", monthly_milli_credits=10_000))
    store.upsert_subscription(AccountSubscription(account_id=account_id, plan_id="skill"))
    svc = SkillSedimentationService(
        trace_store=FakeStore([turn], []), context_fs=FakeFS(),
        assessor_llm=FakeLLM([_assessment()]), reviewer_llm=FakeLLM([]),
        settings=_settings(), get_billing_service=lambda: billing,
    )
    result = svc.process_batch(account_id=account_id, worker_id="w1", limit=1)
    assert (result["claimed"], result["assessed"]) == (1, 1)
    billing.flush()
    charge, = store.query_usage(account_id, granularity="raw")["events"]
    assert (charge["stage"], charge["meter_key"], charge["milli_credits"]) == (
        "skill_assess", MeterKey.OP_SKILL_SEDIMENT, 3000,
    )
    assert charge["idempotency_key"] == f"credit:{account_id}:{MeterKey.OP_SKILL_SEDIMENT}:skill-assess:{turn['uri']}"
    billing.shutdown()
