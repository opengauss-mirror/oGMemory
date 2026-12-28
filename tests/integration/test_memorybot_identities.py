"""Dedicated identity setup, shared restoration and scope revision on SQL BotStore."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from core.models import RequestContext, Role
from memorybot.identities import BotIdentityService
from memorybot.identity_models import IdentityCreate
from memorybot.models import digest, jsonable, new_id
from memorybot.store import BotStore
from server.api_keys import APIKeyManager
from server.audit import AuditService
from server.control_plane_store import ControlPlaneStore
from server.sql_control_plane_store import SQLControlPlaneStore
from server.tenant_admin import TenantAdminService

pytestmark = pytest.mark.integration


class IdentityMemory:
    def __init__(self, keys, admin):
        self.keys, self.admin = keys, admin

    def get_key_manager(self):
        return self.keys

    def get_tenant_admin_service(self):
        return self.admin

    def build_context(self, params, *, identity):
        cfg = SimpleNamespace(role_control_enabled=True, agent_shared_mode="user", agent_shared_list=[])
        visible = self.admin.list_visible_agent_ids(identity.account_id, identity.user_id, cfg)
        return RequestContext(
            identity.account_id, identity.user_id, params["agentId"], params["sessionId"], "trace",
            role=identity.role,
            visible_owner_spaces=tuple([f"user:{identity.user_id}"] + [f"agent:{item}" for item in visible]),
        )


@pytest.fixture(params=["sql", "json"])
def identity_service(request, tmp_path):
    dsn = os.environ.get("MEMORYBOT_TEST_DSN") or os.environ.get("TEST_SQL_CONNECTION_STRING")
    if not dsn:
        pytest.skip("MEMORYBOT_TEST_DSN selects an isolated integration database")
    dialect = os.environ.get("MEMORYBOT_TEST_DIALECT", "postgresql")
    store = BotStore(dsn, dialect=dialect, pool_size=8)
    control = (SQLControlPlaneStore(pool=store.pool, control_plane_only=True)
               if request.param == "sql" else ControlPlaneStore("", local_root=str(tmp_path)))
    keys = APIKeyManager(control)
    account = new_id("identity")
    keys.create_account(account, "admin")
    keys.register_user(account, "alice")
    admin = TenantAdminService(keys, control, AuditService(control))
    memory = IdentityMemory(keys, admin)
    service = BotIdentityService(store, memory)
    ctx = RequestContext(account, "alice", "", "draft", "trace", role=Role.MEMBER,
                         visible_owner_spaces=("user:alice",))
    yield service, ctx, control
    with store.transaction(account) as tx:
        tx.delete("bot_request", {})
        tx.delete("bot_identity", {})
    if request.param == "sql":
        with store.transaction(account) as tx:
            for table in ("cp_audit_logs", "cp_agents", "cp_users", "cp_accounts"):
                tx.cursor.execute(f"DELETE FROM {table} WHERE account_id=%s", (account,))
    store.close()


def test_default_identity_is_shared_across_instances_and_new_requests(identity_service):
    service, ctx, control = identity_service
    peer_store = BotStore(pool=service.store.pool, initialize=False)
    peer = BotIdentityService(peer_store, service.memory)
    with ThreadPoolExecutor(max_workers=12) as executor:
        results = list(executor.map(
            lambda pair: pair[0].ensure(ctx, {"mode": "default", "display_name": "发布助手"}, pair[1]),
            [(service if index % 2 else peer, f"default-{index}") for index in range(12)],
        ))
    assert sorted(status for status, _ in results) == [200] * 11 + [201]
    first = results[0][1]
    assert {body["binding_id"] for _, body in results} == {first["binding_id"]}
    assert {body["agent_id"] for _, body in results} == {first["agent_id"]}
    assert set(first["default_scope"]["memory_owners"]) == {"user:alice", f"agent:{first['agent_id']}"}
    assert peer.get(ctx, first["binding_id"])["state"] == "ready"
    directory = peer.list(ctx)
    assert directory["default_binding_id"] == first["binding_id"]
    assert len(directory["items"]) == 1
    agents = control.read_json(control.agents_path(ctx.account_id), {})["agents"]
    assert len(agents) == 1
    assert agents[first["agent_id"]]["owner_user_id"] == "alice"
    assert agents[first["agent_id"]]["purpose"] == "memorybot"


def test_isolated_identity_replays_fixed_agent_and_keeps_its_own_scope(identity_service):
    service, ctx, _ = identity_service
    _, default = service.ensure(ctx, {"mode": "default"}, "default")
    request = {"mode": "isolated", "display_name": "独立项目", "description": "独立积累经验"}
    first = service.ensure(ctx, request, "isolated")
    replay = service.ensure(ctx, request, "isolated")
    assert first == replay
    status, identity = first
    assert status == 201
    assert identity["agent_id"] != default["agent_id"]
    assert identity["is_default"] is False
    assert identity["default_scope"]["memory_owners"] == [f"agent:{identity['agent_id']}"]
    assert len(service.list(ctx)["items"]) == 2


@pytest.mark.parametrize("stage", ["reserved", "registered"])
def test_saved_reservation_finishes_with_its_original_agent(identity_service, stage):
    service, ctx, _ = identity_service
    user = service._user(ctx)
    generation = service._generation(user)
    request_id = "recover-identity"
    data = IdentityCreate(display_name="恢复助手").model_dump()
    operation_id = digest([ctx.account_id, ctx.user_id, jsonable(generation), request_id])
    agent_id, binding_id = new_id("mb"), new_id("bi")
    with service.store.transaction(ctx.account_id, ctx.user_id) as tx:
        tx.insert("bot_identity", {
            "binding_id": binding_id, "agent_id": agent_id, "user_created_at": generation,
            "is_default": True, "state": "provisioning", "operation_id": operation_id,
            "request_digest": digest(data), "display_name": data["display_name"],
            "description": "", "configured_by": {"user_id": ctx.user_id},
            "default_scope": {"memory_scope": "authorized", "resource_ids": [],
                              "memory_owners": ["user:alice", f"agent:{agent_id}"]},
        })
    if stage == "registered":
        service.memory.get_tenant_admin_service().ensure_memorybot_agent(
            ctx, agent_id, operation_id, data["display_name"], "", user_created_at=generation,
        )
    restored = service.get(ctx, binding_id)
    assert restored["state"] == "ready"
    assert restored["agent_id"] == agent_id
    _, repeated = service.ensure(ctx, data, request_id)
    assert repeated["binding_id"] == binding_id
    assert repeated["agent_id"] == agent_id


def test_default_scope_revision_saves_authorized_sources_and_replays(identity_service):
    service, ctx, _ = identity_service
    _, identity = service.ensure(ctx, {"display_name": "日常助手"}, "setup")
    admin_ctx = RequestContext(ctx.account_id, "admin", "", "draft", "trace", role=Role.ADMIN)
    service.memory.admin.create_agent(admin_ctx, ctx.account_id, "delivery", owner_user_id="alice")
    data = {"expected_revision": 1, "default_scope": {
        "memory_scope": "authorized", "memory_owners": ["agent:delivery", "user:alice"],
        "resource_ids": [],
    }}
    first = service.update(ctx, identity["binding_id"], data, "scope-update")
    assert first == service.update(ctx, identity["binding_id"], data, "scope-update")
    assert first[1]["revision"] == 2
    assert first[1]["default_scope"]["memory_owners"] == ["agent:delivery", "user:alice"]
    assert service.get(ctx, identity["binding_id"])["default_scope"] == first[1]["default_scope"]


def test_agent_metadata_survives_control_plane_projection_and_update(identity_service):
    service, ctx, control = identity_service
    actor = RequestContext(ctx.account_id, "root", "", "draft", "trace", role=Role.ROOT)
    _, identity = service.ensure(ctx, {
        "display_name": "交接助手", "description": "记录交接经验",
    }, "metadata", actor=actor)
    admin_ctx = RequestContext(ctx.account_id, "admin", "", "draft", "trace", role=Role.ADMIN)
    agent = service.memory.admin.update_agent(
        admin_ctx, ctx.account_id, identity["agent_id"], owner_user_id="alice"
    )
    page = service.memory.admin.list_agents(admin_ctx, ctx.account_id, limit=30)["agents"]
    assert page[0]["display_name"] == "交接助手"
    assert page[0]["description"] == "记录交接经验"
    assert page[0]["purpose"] == "memorybot"
    assert page[0]["provisioning_operation_id"] == agent["provisioning_operation_id"]
    assert control.read_json(control.agents_path(ctx.account_id), {})["agents"][agent["agent_id"]]["purpose"] == "memorybot"
    with service.store.transaction(ctx.account_id, ctx.user_id) as tx:
        row = tx.get("bot_identity", {"binding_id": identity["binding_id"]})
    assert row["configured_by"]["user_id"] == "root"
    assert agent["owner_user_id"] == "alice"
