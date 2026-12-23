"""Normal tenant deployment, session and provider-cache behavior."""

from unittest.mock import Mock

import pytest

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


def test_agfs_outbox_projects_unregistered_root_account_after_restart(monkeypatch):
    from commit.outbox_store import OutboxStore
    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
    from index.outbox_worker import OutboxWorker
    from providers.embedder.mock_embedder import MockEmbedder
    from providers.vector_index.in_memory_index import InMemoryVectorIndex
    from tests.unit.commit.test_request_outbox_events import make_runtime, memory_node, request_context

    monkeypatch.setenv("OGMEM_TENANT_SCOPE", "all")
    client, fs, store = make_runtime()
    ctx = request_context("dynamic")
    node = memory_node(ctx)
    fs.write_node(node, ctx)
    event = store.register_write(fs.read_node(node.uri, ctx), ctx)
    receipt = {
        "request_status": "DEGRADED", "source_status": "ARCHIVED", "semantic_status": "DEGRADED",
        "outbox_tracking_complete": True, "outbox_events": [[event.uri, event.event_id]],
    }

    service = MemoryService(config=OgMemConfig(
        provider="mock", vector_db_type="memory", account_id="default",
        role_control_enabled=True, root_api_key="root-test",
    ))
    keys = Mock()
    keys.get_accounts.return_value = []
    fs = AGFSContextFS(client)
    store = OutboxStore(client, fs)
    monkeypatch.setattr(service, "get_key_manager", lambda: keys)
    monkeypatch.setattr(service, "_get_context_fs", lambda: fs)
    monkeypatch.setattr(service, "_get_outbox_store", lambda fs: store)
    assert service._extraction_recovery_account_ids() == ["default"]
    assert service._resolve_write_outcome(receipt)["projection_status"] == "PENDING"
    worker = OutboxWorker(InMemoryVectorIndex(dimension=16), MockEmbedder(16), fs=fs)
    worker.run_once(store, service._outbox_poll_accounts(store))
    outcome = service._resolve_write_outcome(receipt)
    assert outcome["projection_status"] == "DONE"
    assert outcome["request_status"] == "DEGRADED"


@pytest.mark.parametrize("metadata", [{"created_at": "2026-01-01T00:00:00Z"}, {}])
def test_agfs_outbox_defaults_missing_account_status_to_active(monkeypatch, metadata):
    from index.outbox_worker import OutboxWorker
    from providers.embedder.mock_embedder import MockEmbedder
    from providers.vector_index.in_memory_index import InMemoryVectorIndex
    from server.control_plane_store import ControlPlaneStore
    from tests.unit.commit.test_request_outbox_events import make_runtime, memory_node, request_context

    monkeypatch.setenv("OGMEM_TENANT_SCOPE", "all")
    client, fs, store = make_runtime()
    registry = ControlPlaneStore(fs._mount_prefix, client=client)
    path = registry.global_accounts_path()
    accounts = {
        "legacy": metadata,
        "normal": {"status": "active"},
        "paused": {"status": "suspended"},
        "removing": {"status": "deleting"},
    }
    registry.write_json(path, {"accounts": accounts})
    service = MemoryService(config=OgMemConfig(
        provider="mock", vector_db_type="memory", account_id="normal",
        role_control_enabled=True, root_api_key="root-test",
    ))
    monkeypatch.setattr(service, "get_control_plane_store", lambda: registry)
    monkeypatch.setattr(service, "_get_context_fs", lambda: fs)
    for account in accounts:
        ctx = request_context(account)
        node = memory_node(ctx)
        fs.write_node(node, ctx)
        store.register_write(fs.read_node(node.uri, ctx), ctx)

    worker = OutboxWorker(InMemoryVectorIndex(dimension=16), MockEmbedder(16), fs=fs)
    worker.run_once(store, service._outbox_poll_accounts(store))
    assert [name for name in accounts if store.list_pending(name)] == ["paused", "removing"]
    assert registry.read_json(path, {}) == {"accounts": accounts}


@pytest.mark.parametrize("damaged", [
    b'{"accounts":{', b'\xff', b'{}', b'[]', b'{"accounts":[]}',
    b'{"accounts":{"paused":null}}', b'{"accounts":{"paused":{"status":[]}}}',
    b'{"accounts":{"paused":{"account_id":"other","status":"suspended"}}}',
    b'{"accounts":{"paused":{"status":null}}}', b'{"accounts":{"paused":{"status":"unknown"}}}', None, "http_error",
])
def test_agfs_outbox_skips_failed_registry_refresh_and_retries(monkeypatch, damaged):
    from pyagfs.exceptions import AGFSHTTPError

    from index.outbox_worker import OutboxWorker
    from providers.embedder.mock_embedder import MockEmbedder
    from providers.vector_index.in_memory_index import InMemoryVectorIndex
    from server.control_plane_store import ControlPlaneStore
    from tests.unit.commit.test_request_outbox_events import make_runtime, memory_node, request_context

    monkeypatch.setenv("OGMEM_TENANT_SCOPE", "all")
    client, fs, store = make_runtime()
    registry = ControlPlaneStore(fs._mount_prefix, client=client)
    path = registry.global_accounts_path()
    service = MemoryService(config=OgMemConfig(
        provider="mock", vector_db_type="memory", account_id="default",
        role_control_enabled=True, root_api_key="root-test", index_workers=1,
    ))
    monkeypatch.setattr(service, "get_control_plane_store", lambda: registry)
    monkeypatch.setattr(service, "_get_context_fs", lambda: fs)
    monkeypatch.setattr(service, "_get_worker_outbox_store", lambda fs: store)
    for account in ("default", "paused"):
        ctx = request_context(account)
        node = memory_node(ctx)
        fs.write_node(node, ctx)
        store.register_write(fs.read_node(node.uri, ctx), ctx)
    assert service._outbox_poll_accounts(store) == ["default", "paused"]

    suspended = {"status": "suspended"}
    registry.write_json(path, {"accounts": {"default": suspended, "paused": suspended}})
    assert service._outbox_poll_accounts(store) == []
    read = client.read

    def read_registry(filename, *args, **kwargs):
        if filename == path and waits in (0, 2):
            if damaged is None:
                raise OSError("registry unavailable")
            if damaged == "http_error":
                raise AGFSHTTPError("backend not found", status_code=503)
            return damaged
        return read(filename, *args, **kwargs)

    # Fail the first refresh, then fail again after discovering a dynamic account.
    waits = 0
    polls = []
    worker = OutboxWorker(InMemoryVectorIndex(dimension=16), MockEmbedder(16), fs=fs)
    run_once = worker.run_once

    def poll(outbox_store, account_ids):
        polls.append((waits, account_ids))
        if waits == 1:
            return {}
        service._outbox_stop.set()
        return run_once(outbox_store, account_ids)

    def wait(seconds):
        nonlocal waits
        waits += 1
        if waits == 1:
            registry.write_json(path, {"accounts": {"default": suspended}})
        elif waits == 2:
            registry.write_json(path, {"accounts": {"default": suspended, "paused": suspended}})
        elif waits == 3:
            registry.write_json(path, {"accounts": {"default": suspended, "paused": {"status": "active"}}})
        else:
            service._outbox_stop.set()

    monkeypatch.setattr(client, "read", read_registry)
    monkeypatch.setattr(service._outbox_wakeup, "wait", wait)
    monkeypatch.setattr(service, "_create_outbox_worker", lambda fs: worker)
    monkeypatch.setattr(worker, "run_once", poll)
    service._start_outbox_worker()
    service._outbox_thread.join(timeout=5)
    assert not service._outbox_thread.is_alive()
    assert polls == [(1, ["paused"]), (3, ["paused"])]
    assert len(store.list_pending("default")) == 1
    assert not store.list_pending("paused")


@pytest.mark.parametrize("backend, changed, expected", [
    ("agfs", ["existing", "new"], [["existing"], ["existing", "new"]]),
    ("agfs", [], [["existing"], []]),
    ("agfs", ValueError("invalid registry"), [["existing"]]),
    ("sql", ["existing", "new"], [["existing"], ["existing"]]),
])
def test_outbox_account_refresh_during_continuous_drain(monkeypatch, backend, changed, expected):
    service = MemoryService(config=OgMemConfig(
        provider="mock", vector_db_type="memory", storage_backend=backend,
        sql_dialect="opengauss", sql_connection_string="host=localhost dbname=test",
        role_control_enabled=True, root_api_key="root-test", index_workers=1,
    ))
    store = object()
    worker = Mock()
    polls = []

    def poll(outbox_store, account_ids):
        polls.append(account_ids)
        if len(polls) == 1:
            return {"succeeded": 1}
        service._outbox_stop.set()
        return {}

    worker.run_once = poll
    monkeypatch.setattr(service, "_get_context_fs", lambda: object())
    monkeypatch.setattr(service, "_get_worker_outbox_store", lambda fs: store)
    monkeypatch.setattr(service, "_create_outbox_worker", lambda fs: worker)
    monkeypatch.setattr(service, "_outbox_poll_accounts", Mock(side_effect=[["existing"], changed]))
    monkeypatch.setattr(service._outbox_wakeup, "wait", lambda seconds: service._outbox_stop.set())
    service._start_outbox_worker()
    service._outbox_thread.join(timeout=5)
    assert not service._outbox_thread.is_alive()
    assert polls == expected


def test_agfs_outbox_respects_disabled_accounts_and_tenant_scope(monkeypatch):
    from tests.unit.commit.test_request_outbox_events import make_runtime, memory_node, request_context

    _, fs, store = make_runtime()
    for account in ("dynamic", "registered", "inactive", "excluded"):
        ctx = request_context(account)
        fs.write_node(memory_node(ctx), ctx)
    service = MemoryService(config=OgMemConfig(
        provider="mock", vector_db_type="memory", account_id="default",
        role_control_enabled=True, root_api_key="root-test",
    ))
    keys = Mock()
    keys.get_accounts.return_value = [{"account_id": "registered"}, {"account_id": "inactive", "status": "disabled"}]
    monkeypatch.setattr(service, "get_key_manager", lambda: keys)
    monkeypatch.setattr(service, "_get_context_fs", lambda: fs)
    monkeypatch.setenv("OGMEM_TENANT_SCOPE", "allow:registered,dynamic,inactive")
    assert service._outbox_poll_accounts(store) == ["registered", "dynamic"]
    monkeypatch.setenv("OGMEM_TENANT_SCOPE", "deny:excluded,default")
    assert service._outbox_poll_accounts(store) == ["registered", "dynamic"]


@pytest.mark.parametrize("scope, disabled, expected", [
    ("all", True, ["registered"]),
    ("allow:registered", False, ["registered"]),
    ("all", False, ["registered", "default"]),
])
def test_agfs_outbox_directory_failure_keeps_filtered_accounts(monkeypatch, scope, disabled, expected):
    from pyagfs.exceptions import AGFSClientError
    from tests.unit.commit.test_request_outbox_events import make_runtime

    client, fs, store = make_runtime()
    service = MemoryService(config=OgMemConfig(
        provider="mock", vector_db_type="memory", account_id="default",
        role_control_enabled=True, root_api_key="root-test",
    ))
    keys = Mock()
    registered = [{"account_id": "registered"}]
    if disabled:
        registered.append({"account_id": "default", "status": "disabled"})
    keys.get_accounts.return_value = registered
    monkeypatch.setattr(service, "get_key_manager", lambda: keys)
    monkeypatch.setattr(service, "_get_context_fs", lambda: fs)
    monkeypatch.setenv("OGMEM_TENANT_SCOPE", scope)
    error = AGFSClientError("directory unavailable")
    monkeypatch.setattr(client, "ls", Mock(side_effect=[error, [], error]))

    assert service._outbox_poll_accounts(store) == expected
    # A successful scan must not leave stale accounts on the next failed refresh.
    assert service._outbox_poll_accounts(store) == expected
    registered[0]["status"] = "disabled"
    assert service._outbox_poll_accounts(store) == [account for account in expected if account != "registered"]
    assert client.ls.call_count == 3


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
