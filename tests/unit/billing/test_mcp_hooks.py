"""Unit tests for MCP tool billing metering."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from flask import Flask

from billing.agfs_store import AGFSBillingStore
from billing.calculator import CreditCalculator
from billing.collector import MeteringCollector
from billing.models import BillingConfig, MeterKey
from billing.quota import QuotaGuard
from billing.service import BillingService
from core.models import ContextNode, RequestContext, RetrievedBlock, Role
from server import mcp_tools
from server.app import _error_response
from server.auth import ResolvedIdentity
from server.memory_service import MemoryService
from server.space_management import create_shared_search_blueprint
from tests.unit.billing.test_agfs_store import FencedFakeAGFSClient as FakeAGFSClient


def test_mcp_tools_metering_and_search_skills_no_double_charge(tmp_path):
    store = AGFSBillingStore(client=FakeAGFSClient(), mount_prefix="/local")
    calc = CreditCalculator(store=store)
    collector = MeteringCollector(
        store=store, calculator=calc, wal_fallback_dir=str(tmp_path / "wal"), start_worker=False
    )
    billing = BillingService(
        config=BillingConfig(enabled=True, storage_backend="agfs"),
        store=store,
        calculator=calc,
        collector=collector,
        quota_guard=QuotaGuard(store=store, mode="shadow", cache_ttl_sec=0),
    )
    ctx = RequestContext("acct-mcp", "u1", "a1", "s1", "t-mcp")
    identity = ResolvedIdentity(Role.MEMBER, ctx.account_id, ctx.user_id)
    fake_node = ContextNode(
        uri="ctx://acct-mcp/users/u1/memories/events/evt-1",
        context_type="MEMORY",
        category="events",
        level=0,
        owner_space="user:u1",
        abstract="Meeting note",
        overview="Discussed roadmap",
        content="Full roadmap details",
    )

    class _FakeService:
        _cfg = SimpleNamespace(
            billing_enabled=True,
            retrieval_mode="default",
            evidence_enabled=False,
            max_request_bytes=1024 * 1024,
            max_response_chars=50_000,
        )
        skill_search_scan_limit = 50
        _billing_check_quota = billing.check_quota
        _billing_record = billing.record_operation
        search_shared_memory = MemoryService.search_shared_memory

        def get_billing_service(self):
            return billing

        def get_read_api(self):
            return SimpleNamespace(
                search_memory=lambda query, c, **kw: SimpleNamespace(
                    request_id="req-search-1",
                    query=query,
                    partial=False,
                    trace=None,
                    message_evidence=None,
                    hits=[
                        RetrievedBlock(
                            uri=fake_node.uri,
                            context_type="MEMORY",
                            category="events",
                            abstract="Meeting note",
                            overview="Discussed roadmap",
                            content_excerpt="Full roadmap details",
                            score=0.95,
                        )
                    ],
                    total_searched=1,
                )
            )

        def _get_context_fs(self):
            return SimpleNamespace(
                read_node=lambda uri, c: fake_node,
                list_children=lambda uri, c: [fake_node.uri],
            )

        def forget_memory(self, uri, c, **kw):
            return {"ok": True, "deleted": True, "mode": "archive"}

        def get_shared_memory_retrieval(self, mode):
            def search(c, *, query, space_ids, **kw):
                assert c.account_id == ctx.account_id
                return {"items": [{"content": query, "space_id": space_ids[0]}]}

            return SimpleNamespace(search=search)

        def list_published_skills(self, c, *, limit=50, cursor=None):
            return {
                "skills": [{"name": "deploy-app", "description": "Deploy web app", "source": "generated"}],
                "truncated": False,
            }

        def build_context(self, params, **kw):
            return replace(ctx, trace_id=uuid4().hex)

        def get_auth_service(self):
            return SimpleNamespace(role_control_active=lambda: True, resolve_identity=lambda headers: identity)

    svc = _FakeService()
    mcp_tools.query_memory(svc, query="roadmap", top_k=5, request_context=ctx)
    mcp_tools.read_memory(svc, uri="ogmemory://memories/event/evt-1", request_context=ctx)
    other = RequestContext("acct-mcp", "u2", "a1", "s1", "t-mcp")
    for owner, event_id in ((ctx, "evt-1"), (ctx, "evt-2"), (other, "evt-1")):
        deleted = mcp_tools.delete_memory(
            svc, uri=f"ogmemory://memories/event/{event_id}", client_request_id="req-1", request_context=owner,
        )
        assert deleted["deleted"]
    mcp_tools.search_skills(svc, query="deploy", top_k=3, agent_id="a1")
    query = {"query": "roadmap", "space_ids": ["team-space"]}
    shared = mcp_tools.search_shared_memory(svc, **query)
    http = Flask(__name__)
    http.register_blueprint(create_shared_search_blueprint(lambda: svc, _error_response))
    response = http.test_client().post("/api/spaces/search", json=query)
    assert response.status_code == 200
    assert response.get_json()["items"] == shared["items"] == [{"content": "roadmap", "space_id": "team-space"}]

    billing.flush()
    now = datetime.now(UTC)
    summary = store.query_summary("acct-mcp", start=now - timedelta(hours=1), end=now + timedelta(hours=1), group_by="meter")
    by_meter = {b["meter_key"]: (b["events"], b["milli_credits"]) for b in summary["breakdown"]}
    assert by_meter[MeterKey.OP_MEMORY_SEARCH] == (4, 4000)
    assert by_meter[MeterKey.OP_MEMORY_READ] == (1, 100)
    assert by_meter[MeterKey.OP_MEMORY_DELETE] == (3, 0)
    events = store.query_usage(ctx.account_id, granularity="raw", stage="shared_memory_search")["events"]
    assert len(events) == 2
    assert {(event["user_id"], event["transport"]) for event in events} == {(ctx.user_id, "http"), (ctx.user_id, "mcp")}
    billing.shutdown()
