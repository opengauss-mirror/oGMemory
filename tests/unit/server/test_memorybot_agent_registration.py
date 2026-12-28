"""Dedicated Agent registration preserves the current user's ownership."""

from core.models import RequestContext, Role
from server.api_keys import APIKeyManager
from server.audit import AuditService
from server.control_plane_store import ControlPlaneStore
from server.tenant_admin import TenantAdminService


def test_member_registers_and_recovers_own_dedicated_agent(tmp_path):
    store = ControlPlaneStore("", local_root=str(tmp_path))
    keys = APIKeyManager(store)
    keys.create_account("tenant", "admin")
    keys.register_user("tenant", "alice")
    admin = TenantAdminService(keys, store, AuditService(store))
    ctx = RequestContext("tenant", "alice", "", "session", "trace", role=Role.MEMBER)
    user = next(row for row in keys.get_users("tenant") if row["user_id"] == "alice")

    first = admin.ensure_memorybot_agent(
        ctx, "mb_alice", "operation_alice", "Alice 的 memoryBot", "项目经验",
        user_created_at=user["created_at"],
    )
    replay = admin.ensure_memorybot_agent(
        ctx, "mb_alice", "operation_alice", "Alice 的 memoryBot", "项目经验",
        user_created_at=user["created_at"],
    )

    assert replay == first
    assert first["owner_user_id"] == "alice"
    assert first["purpose"] == "memorybot"
    assert first["provisioning_operation_id"] == "operation_alice"
    assert first["display_name"] == "Alice 的 memoryBot"
    assert first["description"] == "项目经验"
    assert admin.get_memorybot_agent(ctx, "mb_alice", "operation_alice") == first
    assert len(store.read_json(store.agents_path("tenant"), {})["agents"]) == 1
