import json
from contextlib import nullcontext

import pytest

from core.models import RequestContext
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService
from server.migration_lifecycle import ServiceLifecycle
from service.migration.service_admission import install
from service.migration.maintenance import MaintenanceError
from service.migration.executor import ExecutorStore as MaintenanceStore
from service.migration.executor import ServiceParticipant as Participant
from session.session_manager import SessionManager
from tests.integration.conftest import InMemoryContextFS


def test_real_session_checkpoint_precedes_cache_discard(tmp_path, monkeypatch):
    store = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    service = MemoryService(OgMemConfig(skill_sedimentation_enabled=False))
    lifecycle = ServiceLifecycle(service)
    participant = Participant(store, pause=lifecycle.pause, refresh=lifecycle.refresh, resume=lambda: None)
    install(service, participant.admission)
    fs = participant.admission.guard(InMemoryContextFS())
    manager = SessionManager(get_context_fs=lambda: fs)
    service._session_mgr = manager
    monkeypatch.setattr(service, '_session_mutation_scope', lambda *a, **k: nullcontext())
    ctx = RequestContext('acme', 'alice', 'agent', 'session', 'test')
    manager.add_message('session', 'user', 'accepted message', ctx)
    store.enter('task', mode='import')
    try:
        participant.step()
        store.wait_drained('task', 0)
        durable = next(iter(fs._store.values()))
        assert json.loads(durable.content)['buffer_messages'][0]['content'] == 'accepted message'
        with store._transaction() as db:
            db.execute("INSERT INTO imports(id,binding,phase) VALUES(?,?,'succeeded')", ('task', '{}'))
        store.request_refresh('task')
        participant.step()
        assert service._session_mgr is None
        assert json.loads(durable.content)['buffer_messages'][0]['content'] == 'accepted message'
        store.reopen('task')
    finally:
        participant.close()
        service.shutdown()


def test_health_during_import_does_not_initialize_storage(make_admission, tmp_path, monkeypatch):
    store = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    store.enter('task', mode='import')
    service = MemoryService(OgMemConfig(), admission=make_admission(store))
    monkeypatch.setattr(service, '_get_shared_sql_pool', lambda: pytest.fail('must not initialize'))
    assert service.health()['status'] == 'maintenance'
    with pytest.raises(MaintenanceError):
        service.get_session_manager()
    service.shutdown()


def test_unmodified_target_keeps_original_session_cache(make_admission, tmp_path, monkeypatch):

    store = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    service = MemoryService(OgMemConfig(), admission=make_admission(store))
    original = SessionManager()
    ctx = RequestContext('acme', 'alice', 'agent', 'session', 'test')
    original.add_message('session', 'user', 'not yet checkpointed', ctx)
    service._session_mgr = original
    store.enter('cancelled', mode='import')
    lifecycle = ServiceLifecycle(service)
    lifecycle.refresh()
    assert service._session_mgr is original
    assert original.get_or_create('session', ctx).messages[0].content == 'not yet checkpointed'
    service.shutdown()


def test_export_blocks_real_agfs_constructor_but_keeps_existing_reads(make_admission, tmp_path, monkeypatch):
    from tests.migration_fixtures import LocalClient

    client = LocalClient(tmp_path / 'files')
    client.path('/local').mkdir(parents=True)
    monkeypatch.setattr('server.memory_service.AGFSClient', lambda **kwargs: client)
    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    service = MemoryService(OgMemConfig(storage_backend='agfs', agfs_mount_prefix='/local/warm',
                                      skill_sedimentation_enabled=False), admission=make_admission(gate))
    fs = service._get_context_fs()
    assert client.path('/local/warm').is_dir()
    client.path('/local/warm/accounts/acme/users/alice/memories').mkdir(parents=True)
    service._mount_prefix = '/local/cold'
    gate.enter('export', mode='export')
    try:
        assert service._get_context_fs() is fs
        service._migration_context_fs = None
        with pytest.raises(MaintenanceError):
            service._get_context_fs()
        assert not (tmp_path / 'files/local/cold').exists()
        with service._admission.scope():
            assert fs.list_children('ctx://acme/users/alice/memories/', RequestContext('acme', 'alice', 'agent', 's', 'test')) == []
    finally:
        gate.reopen('export')
        service.shutdown()


def test_http_agfs_control_client_uses_factory_with_separate_transport(make_admission, tmp_path, monkeypatch):
    from unittest.mock import Mock

    from pyagfs import AGFSClient

    clients = []
    cfg = OgMemConfig(storage_backend="agfs", agfs_base_url="https://agfs.example.test", pathlock_backend="cache")

    def configured_client(*, api_base_url):
        assert api_base_url == cfg.agfs_base_url
        client = AGFSClient(api_base_url=api_base_url, timeout=3)
        client.session.headers["X-Test"] = "configured"
        client.session.verify = "/test/ca.pem"
        clients.append(client)
        return client

    pathlock = Mock(side_effect=lambda client, config: client)
    monkeypatch.setattr("server.memory_service.AGFSClient", configured_client)
    monkeypatch.setattr("fs.agfs_adapter.pathlock.configure_pathlock", pathlock)
    gate = MaintenanceStore(tmp_path / "gate.db", "instance")
    service = MemoryService(cfg, admission=make_admission(gate), defer_start=True)
    try:
        # Construct the independent HTTP control client even during target maintenance.
        business = service._get_agfs_client()
        pathlock.assert_called_once_with(business, cfg)
        pathlock.side_effect = OSError("business cache unavailable")
        gate.enter("restore", mode="import")
        control = service.get_control_plane_store()
        assert len(clients) == 2
        pathlock.assert_called_once()
        assert control._client is clients[1] and control._client is not business
        assert control._client.session.headers["X-Test"] == "configured"
        assert control._client.session.verify == "/test/ca.pem"
        assert control._client.timeout == 3
    finally:
        service.shutdown()


def test_refresh_invalidates_business_clients_and_retains_auth(make_admission, tmp_path, monkeypatch):
    monkeypatch.setenv("OGMEM_DREAMING_ENABLED", "true")

    gate = MaintenanceStore(tmp_path / 'gate.db', 'spaces')
    service = MemoryService(OgMemConfig(), admission=make_admission(gate), defer_start=True)
    auth = service._auth = object()
    service._journal_write_apis[("eager", "llm")] = object()
    old_fs, new_fs = object(), object()
    current = [old_fs]
    monkeypatch.setattr(service, '_get_context_fs', lambda: current[0])
    assert service._dreaming_access._shared_fs() is old_fs
    current[0] = new_fs
    service._migration_context_fs = old_fs
    service._space_worker = object()
    service._space_repository = object()
    service._space_content_store = object()
    gate.enter('restore', mode='import')
    ServiceLifecycle(service).refresh()
    assert service._auth is auth
    assert service._dreaming_access._shared_fs() is new_fs
    assert not service._journal_write_apis
    assert service._migration_context_fs is None
    assert service._space_worker is None
    assert service._space_repository is None
    assert service._space_content_store is None
    service.shutdown()


def test_resume_restarts_previously_running_workspace_scheduler(tmp_path, monkeypatch):
    from unittest.mock import Mock
    service = MemoryService(OgMemConfig(skill_sedimentation_enabled=False), defer_start=True)
    sync = Mock(_scheduler=object())
    service._code_workspace_sync_service = sync
    lifecycle = ServiceLifecycle(service)
    monkeypatch.setattr(service, '_get_code_workspace_sync_service', lambda: sync)
    monkeypatch.setattr(service, 'start_extraction_recovery', lambda: None)
    assert lifecycle.pause()
    sync.pause.assert_called_once()
    assert 0 < sync.pause.call_args.args[0] <= lifecycle.timeout
    lifecycle.resume()
    sync.start.assert_called_once()
    lifecycle.resume()
    sync.start.assert_called_once()
    service._code_workspace_sync_service = None
    service.shutdown()


def test_fts_must_stop_before_refresh_and_is_discarded(make_admission, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock


    store = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    service = MemoryService(OgMemConfig(), admission=make_admission(store))
    cache = SimpleNamespace(close=Mock(return_value=False))
    service._agfs_fts = cache
    lifecycle = ServiceLifecycle(service)
    store.enter('cancelled', mode='import')
    assert lifecycle.pause() is False
    assert store.status() is not None
    cache.close.return_value = True
    assert lifecycle.pause() is True
    lifecycle.refresh()
    assert service._agfs_fts is None
    assert service._read_api is None
    service.shutdown()
