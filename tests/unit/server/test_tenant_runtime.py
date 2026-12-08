"""Normal tenant deployment, session and provider-cache behavior."""

from core.models import RequestContext
from core.tenant_scope import DBTenantScope, tenant_scope
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService


def test_production_configuration_selects_three_database_roles():
    config = OgMemConfig(
        provider="mock", vector_db_type="memory", deployment_mode="production",
        role_control_enabled=True, root_api_key="test-root",
        storage_backend="sql", sql_dialect="opengauss",
        sql_connection_string="host=localhost dbname=memory user=ogmem_app",
        sql_schema_connection_string="host=localhost dbname=memory user=ogmem_owner",
        sql_worker_connection_string="host=localhost dbname=memory user=ogmem_worker",
    )
    assert config.tenancy_enforce_db_isolation is True
    assert config.outbox_per_tenant_cap == 4


def test_sessions_with_same_name_have_independent_tenant_buffers():
    service = MemoryService(config=OgMemConfig(
        provider="mock", vector_db_type="memory", role_control_enabled=True,
        root_api_key="test-root", session_state_bridge_enabled=False,
    ))
    managers = []
    for account, text in (("tenant-a", "Alpha context"), ("tenant-b", "Beta context")):
        ctx = RequestContext(account, "alice", "main", "same-session", "test")
        with tenant_scope(DBTenantScope.from_context(ctx)):
            manager = service.get_session_manager()
            manager.get_or_create("same-session", ctx).add("user", text)
            managers.append(manager)
    for account, text, manager in zip(("tenant-a", "tenant-b"),
                                     ("Alpha context", "Beta context"), managers):
        with tenant_scope(DBTenantScope(account)):
            assert service.get_session_manager() is manager
            assert manager.get_or_create("same-session").messages[0].content == text
