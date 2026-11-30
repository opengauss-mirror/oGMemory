from types import SimpleNamespace

import pytest

from core.models import Role
from providers.unified_config import OgMemConfig
from server.api_keys import APIKeyManager
from server.audit import AuditService
from server.auth import AuthService
from server.control_plane_store import ControlPlaneStore
from server.memory_service import MemoryService
from server.tenant_admin import TenantAdminService


@pytest.fixture
def identities(tmp_path):
    cfg = OgMemConfig(role_control_enabled=True, root_api_key="setup-root", account_id="tenant")
    memory = MemoryService(config=cfg)
    memory._control_store = ControlPlaneStore("", local_root=str(tmp_path))
    memory._key_manager = APIKeyManager(memory._control_store)
    memory._auth = AuthService(cfg, memory._key_manager)
    memory._audit = AuditService(memory._control_store)
    memory._tenant_admin = TenantAdminService(memory._key_manager, memory._control_store, memory._audit)
    admin_key = memory.get_key_manager().create_account("tenant", "alice")
    member_key = memory.get_key_manager().register_user("tenant", "bob")
    yield SimpleNamespace(memory=memory, admin_key=admin_key, member_key=member_key)
    memory.shutdown()


def test_manager_selects_registered_execution_user(identities):
    from memorybot.authorization import resolve_request_identity

    principal = resolve_request_identity(identities.memory, {
        "X-API-Key": "setup-root", "X-Bot-Account-ID": "tenant", "X-Bot-User-ID": "bob",
    })
    assert principal.actor["role"] == "ROOT"
    assert (principal.context.account_id, principal.context.user_id) == ("tenant", "bob")
    assert principal.context.role == Role.MEMBER
    assert principal.authorization["actor_ref"]["kind"] == "root"
    assert principal.authorization["target_user_created_at"]


def test_registered_admin_defaults_to_own_user(identities):
    from memorybot.authorization import resolve_request_identity

    principal = resolve_request_identity(identities.memory, {"X-API-Key": identities.admin_key})
    assert principal.actor["registered_user"] is True
    assert principal.context.user_id == "alice"
    assert principal.context.role == Role.ADMIN


def test_member_uses_own_registered_identity(identities):
    from memorybot.authorization import resolve_request_identity

    principal = resolve_request_identity(identities.memory, {"X-API-Key": identities.member_key})
    assert principal.context.user_id == "bob"
    assert principal.authorization["actor_ref"]["kind"] == "registered_user"


def test_management_connection_exposes_setup_state(identities):
    from memorybot.authorization import resolve_request_identity

    principal = resolve_request_identity(identities.memory, {"X-API-Key": "setup-root"})
    assert principal.actor["role"] == "ROOT"
    assert principal.context is None


def test_delegated_task_restores_current_actor_authorization(identities):
    from memorybot.authorization import resolve_request_identity, validate_task_authorization

    principal = resolve_request_identity(identities.memory, {
        "X-API-Key": "setup-root", "X-Bot-Account-ID": "tenant", "X-Bot-User-ID": "bob",
    })
    task = {"account_id": "tenant", "user_id": "bob", "accepted_authz": principal.authorization}
    validate_task_authorization(identities.memory, task)
