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


def test_registration_instant_preserves_microseconds_and_requires_offset():
    from datetime import datetime

    from memorybot.authorization import same_generation

    registered = datetime.fromisoformat("2026-12-31T23:59:59.123456+00:00")
    for equivalent in ("2026-12-31T23:59:59.123456Z", "2027-01-01T07:59:59.123456+08:00",
                       "2026-12-31T18:29:59.123456-05:30"):
        assert same_generation(registered, equivalent)
        assert same_generation(equivalent, registered)
    for invalid in ("2027-01-01T07:59:59.123457+08:00", "2026-12-31T23:59:59.123456",
                    "2026-12-31T23:59:59.123456+08:00", registered.replace(tzinfo=None),
                    "invalid", None):
        assert not same_generation(invalid, registered)
        assert not same_generation(registered, invalid)


def test_queued_authorization_checks_both_registration_instants(identities):
    from datetime import datetime, timedelta, timezone

    from memorybot.authorization import resolve_request_identity, validate_task_authorization
    from memorybot.models import BotError

    principal = resolve_request_identity(identities.memory, {"X-API-Key": identities.member_key})
    auth = principal.authorization
    task = {"account_id": "tenant", "user_id": "bob", "accepted_authz": auth}
    registered = datetime.fromisoformat(auth["target_user_created_at"])
    alternate = registered.astimezone(timezone(timedelta(hours=8))).isoformat()
    auth["target_user_created_at"] = auth["actor_ref"]["created_at"] = alternate
    validate_task_authorization(identities.memory, task)
    for snapshot, key in ((auth, "target_user_created_at"), (auth["actor_ref"], "created_at")):
        snapshot[key] = (registered + timedelta(microseconds=1)).isoformat()
        with pytest.raises(BotError) as denied:
            validate_task_authorization(identities.memory, task)
        assert denied.value.status == 403
        snapshot[key] = alternate


def test_recreated_user_cannot_resume_queued_task(identities):
    from memorybot.authorization import resolve_request_identity, validate_task_authorization
    from memorybot.models import BotError

    principal = resolve_request_identity(identities.memory, {"X-API-Key": identities.member_key})
    task = {"account_id": "tenant", "user_id": "bob", "accepted_authz": principal.authorization}
    keys = identities.memory.get_key_manager()
    assert keys.delete_user("tenant", "bob")
    keys.register_user("tenant", "bob")
    with pytest.raises(BotError) as denied:
        validate_task_authorization(identities.memory, task)
    assert denied.value.status == 403
