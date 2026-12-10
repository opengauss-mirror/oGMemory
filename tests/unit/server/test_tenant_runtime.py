"""Normal tenant deployment, session and provider-cache behavior."""

from unittest.mock import Mock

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


def test_repeated_embedding_uses_each_tenants_cache():
    from unittest.mock import patch
    from providers.embedder.openai_embedder import CachedOpenAIEmbedder, OpenAIEmbedder
    from providers.token_tracker import usage_scope

    embedder = CachedOpenAIEmbedder.__new__(CachedOpenAIEmbedder)
    embedder._cache = {}
    embedder._cache_max_size = 100
    embedder._model = "test-model"
    embedder.token_tracker = Mock()
    with patch.object(OpenAIEmbedder, "embed_texts", return_value=[[0.25, 0.75]]) as provider:
        for account in ("tenant-a", "tenant-b"):
            with usage_scope(account, "user:alice"):
                assert embedder.embed_texts(["shared wording"]) == [[0.25, 0.75]]
                assert embedder.embed_texts(["shared wording"]) == [[0.25, 0.75]]
        assert provider.call_count == 2
        assert embedder.cache_size == 2


def test_worker_account_selection_uses_configured_allowlist(monkeypatch):
    from core.tenant_selection import TenantSelection

    monkeypatch.setenv("OGMEM_TENANT_SCOPE", "allow:tenant-a,tenant-b")
    selection = TenantSelection.from_environment()
    assert selection.includes("tenant-a")
    assert selection.includes("tenant-b")
    assert selection.predicate("candidate.account_id") == (
        " AND candidate.account_id = ANY(%s)", (["tenant-a", "tenant-b"],),
    )


def test_recovery_discovers_configured_root_tenant_before_registration(monkeypatch):
    monkeypatch.setenv("OGMEM_TENANT_SCOPE", "all")
    config = OgMemConfig(provider="mock", vector_db_type="memory", account_id="default",
                         role_control_enabled=True, root_api_key="root-test")
    service = MemoryService(config=config)
    keys = Mock()
    keys.get_accounts.return_value = [{"account_id": "registered", "status": "active"}]
    monkeypatch.setattr(service, "get_key_manager", lambda: keys)
    assert service._extraction_recovery_account_ids() == ["registered", "default"]
