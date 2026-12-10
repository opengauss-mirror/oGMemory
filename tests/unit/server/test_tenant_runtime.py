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


def test_purge_tenant_indexes_cleans_scene_lexical_when_initialized_or_restarted(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from providers.lexical_index.sql_index import SQLNativeProjectionStore
    from scene.candidate_index import LazySceneIndex
    from scene.models import SceneSnapshot

    cfg = OgMemConfig(
        provider="mock", vector_db_type="memory", storage_backend="sql",
        sql_connection_string="host=main dbname=main",
        retrieval_hybrid_enabled=True, retrieval_lexical_provider="opengauss_native",
        retrieval_lexical_options={"connection_string": "host=lex dbname=lex"},
        scene_enabled=True, scene_generation_enabled=False,
    )

    service = MemoryService(config=cfg)
    main_lex = Mock()
    main_lex.delete_account_data.return_value = 2
    service._lexical_index = main_lex
    service._vector_index = Mock(delete_account_data=Mock(return_value=1), purge_account_data=None)
    raw_scene = Mock()
    raw_scene.begin_rebuild.return_value = "rb"
    raw_scene.replace_scopes.return_value = True
    raw_scene.delete_account_data.return_value = 3
    lazy = LazySceneIndex(lambda: raw_scene)
    lazy.publish(SceneSnapshot("tenant-a", "user:alice", 1))
    lazy.publish(SceneSnapshot("tenant-b", "user:alice", 1))
    service._scene_source = SimpleNamespace(candidate_index=lazy)

    result = service._purge_tenant_indexes("tenant-a")
    assert result == {"vector": 1, "lexical": 2, "scene_lexical": 3}
    raw_scene.delete_account_data.assert_called_once_with("tenant-a")
    assert ("tenant-a", "user:alice") not in lazy._revisions
    assert ("tenant-b", "user:alice") in lazy._revisions

    restarted = MemoryService(config=cfg)
    sql_lex = SQLNativeProjectionStore.__new__(SQLNativeProjectionStore)
    sql_lex._table = "lexical_index_opengauss_native"
    executed = []

    @contextmanager
    def fake_tx():
        conn = Mock()
        cur = Mock()

        def execute(query, params=()):
            executed.append((query, params))
            if "pg_catalog.pg_class" in query:
                cur._rows = [(name, "S" if name.endswith("_seq") else "r") for name in params[0]]
            elif "SELECT DISTINCT rebuild_id" in query:
                cur._rows = [("rb-stale",)]
            else:
                cur._rows = []

        cur.execute.side_effect = execute
        cur.fetchall.side_effect = lambda: list(getattr(cur, "_rows", []))
        cur.fetchone.return_value = (1,)
        cur.rowcount = 1
        conn.cursor.return_value.__enter__ = Mock(return_value=cur)
        conn.cursor.return_value.__exit__ = Mock(return_value=False)
        yield conn

    sql_lex._write_transaction = fake_tx
    monkeypatch.setattr("providers.lexical_index.sql_index.bind_index_scope", lambda conn, f: None)
    restarted._lexical_index = sql_lex
    restarted._vector_index = Mock(delete_account_data=Mock(return_value=0), purge_account_data=None)

    with tenant_scope(DBTenantScope("tenant-a", "system_worker", worker_mode="tenant_purge")):
        restarted_result = restarted._purge_tenant_indexes("tenant-a")
    assert restarted_result == {"vector": 0, "lexical": 1, "scene_lexical": 1}
    assert restarted._scene_manager is None
    assert any("DELETE FROM scene_lexical_v1_docs WHERE account_id=%s" in q for q, _ in executed)
    assert any("DELETE FROM scene_lexical_v1_rebuilds WHERE rebuild_id = ANY(%s)" in q for q, _ in executed)

    created_configs = []
    created_index = Mock()
    created_index.delete_account_data.return_value = 4

    def fake_create(config):
        created_configs.append(dict(config.retrieval_lexical_options))
        return created_index

    monkeypatch.setattr("providers.lexical_index.factory.create_lexical_index", fake_create)
    custom = MemoryService(config=cfg)
    custom._lexical_index = Mock(delete_account_data=Mock(return_value=1))
    custom._vector_index = Mock(delete_account_data=Mock(return_value=0), purge_account_data=None)
    assert custom._purge_tenant_indexes("tenant-a") == {"vector": 0, "lexical": 1, "scene_lexical": 4}
    assert created_configs == [{"connection_string": "host=lex dbname=lex", "table_name": "scene_lexical_v1"}]
    created_index.close.assert_called_once()
