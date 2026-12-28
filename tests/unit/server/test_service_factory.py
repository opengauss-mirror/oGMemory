import time

import pytest

from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService
from server.service_factory import close_service, create_service
from service.migration.maintenance import MaintenanceError
from service.migration.executor import ExecutorStore as MaintenanceStore


def test_normal_shutdown_accepts_chroma_without_sdk_close(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from providers.vector_index.chroma_index import ChromaVectorIndex

    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', lambda service: None)
    service = create_service(OgMemConfig(migration_workspace=str(tmp_path), skill_sedimentation_enabled=False))
    vector = object.__new__(ChromaVectorIndex)
    vector._client = SimpleNamespace()
    service._vector_index = vector
    close_service(service)
    assert service._migration_participant is None



def test_server_startup_registers_before_workers_and_closes(tmp_path, monkeypatch):
    cfg = OgMemConfig(migration_workspace=str(tmp_path), skill_sedimentation_enabled=False)
    seen = []

    def startup(service):
        store = service._admission.store
        with store._transaction() as db:
            assert db.execute('SELECT count(*) FROM participants').fetchone()[0] == 1
            assert db.execute('SELECT count(*) FROM operations WHERE writing=1').fetchone()[0] == 1
        seen.append('started')

    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', startup)
    service = create_service(cfg)
    assert seen == ['started']
    gate = service._admission.store
    close_service(service)
    with gate._transaction() as db:
        assert db.execute('SELECT count(*) FROM participants').fetchone()[0] == 0
    with pytest.raises(MaintenanceError, match='stopping'):
        with service._admission.scope():
            pass


def test_service_started_during_export_runs_extraction_recovery(tmp_path, monkeypatch):
    from threading import Event
    from service.extraction_recovery_discovery import ExtractionRecoveryDiscovery

    discovered = Event()
    def discover(self):
        discovered.set()
        return ()

    monkeypatch.setattr(ExtractionRecoveryDiscovery, '__call__', discover)
    gate = MaintenanceStore(tmp_path / 'maintenance.sqlite', str(tmp_path.resolve()))
    gate.enter('snapshot', mode='export')
    service = create_service(OgMemConfig(migration_workspace=str(tmp_path), skill_sedimentation_enabled=False))
    try:
        assert discovered.wait(2)
        worker = service._extraction_retry._thread
        gate.reopen('snapshot')
        assert worker is service._extraction_retry._thread and worker.is_alive()
    finally:
        if gate.status('snapshot'):
            gate.reopen('snapshot')
        close_service(service)


def test_server_starting_during_import_remains_dormant(tmp_path, monkeypatch):
    gate = MaintenanceStore(tmp_path / 'maintenance.sqlite', str(tmp_path.resolve()))
    gate.enter('import', mode='import')
    seen = []
    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', lambda s: seen.append('started'))
    service = create_service(OgMemConfig(migration_workspace=str(tmp_path), skill_sedimentation_enabled=False))
    try:
        assert seen == []
        assert service.health()['status'] == 'maintenance'
        with pytest.raises(MaintenanceError):
            service.get_session_manager()
        gate.wait_drained('import', 2)
        gate.request_refresh('import')
        gate.wait_drained('import', 2)
        gate.reopen('import')
        deadline = time.monotonic() + 2
        while not seen and time.monotonic() < deadline:
            time.sleep(.01)
        assert seen == ['started']
    finally:
        close_service(service)


def test_rejected_shutdown_preserves_maintenance_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', lambda s: None)
    service = create_service(OgMemConfig(migration_workspace=str(tmp_path), skill_sedimentation_enabled=False))
    gate = service._admission.store
    gate.enter('import', mode='import')
    try:
        gate.wait_drained('import', 2)
        with pytest.raises(MaintenanceError):
            close_service(service)
        assert not service._migration_participant.stop.is_set()
        gate.request_refresh('import')
        gate.wait_drained('import', 2)
        gate.reopen('import')
    finally:
        close_service(service)


def test_shutdown_can_retry_after_inflight_reader_finishes(tmp_path, monkeypatch):
    import threading
    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', lambda s: None)
    service = create_service(OgMemConfig(migration_workspace=str(tmp_path), skill_sedimentation_enabled=False))
    entered, finish = threading.Event(), threading.Event()
    def reader():
        with service._admission.scope():
            entered.set()
            finish.wait(3)
    worker = threading.Thread(target=reader)
    worker.start()
    assert entered.wait(2)
    try:
        with pytest.raises(MaintenanceError, match='operations have not stopped'):
            close_service(service, timeout=.1)
        with pytest.raises(MaintenanceError, match='stopping'):
            with service._admission.scope():
                pass
    finally:
        finish.set()
        worker.join(2)
    close_service(service, timeout=2)
    assert service._migration_participant is None


def test_shared_worker_start_and_shutdown_follow_registered_lifecycle(tmp_path, monkeypatch):
    seen = []
    cfg = OgMemConfig(migration_workspace=str(tmp_path), skill_sedimentation_enabled=False)
    cfg.shared_spaces_enabled = True
    monkeypatch.setattr('server.memory_service._check_shared_agfs_storage', lambda *a, **kw: None)
    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', lambda service: None)
    class Worker:
        def stop(self, timeout):
            seen.append('stopped')
            return True
    def start(service):
        assert service._admission._operation.get() is not None
        service._space_worker = Worker()
        seen.append('started')
    monkeypatch.setattr(MemoryService, '_start_space_worker', start)
    service = create_service(cfg)
    assert seen == ['started']
    close_service(service)
    assert seen == ['started', 'stopped']


@pytest.mark.parametrize("backend", ["agfs", "sql"])
@pytest.mark.parametrize("factory_name", [
    "_get_context_fs", "_get_trace_event_store", "get_control_plane_store", "_get_archive_store",
])
def test_cached_storage_checks_current_config_before_reuse(tmp_path, monkeypatch, backend, factory_name):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fs.sql_adapter.dialect import resolve_sql_dialect

    cfg = OgMemConfig(
        provider="mock", vector_db_type="memory", migration_workspace=str(tmp_path),
        storage_backend=backend, sql_connection_string="host=storage dbname=test" if backend == "sql" else None,
    )
    monkeypatch.setattr(MemoryService, "start_extraction_recovery", lambda service: None)
    monkeypatch.setattr("server.memory_service.create_agfs_client", lambda *a, **kw: SimpleNamespace(mkdir=Mock()))
    pool = Mock(connection_string=cfg.sql_connection_string, sql_dialect=resolve_sql_dialect("postgresql"))
    pool_factory = Mock(return_value=pool)
    monkeypatch.setattr("fs.sql_adapter.pool.SharedConnectionPool", pool_factory)
    for adapter in (
        "server.memory_service.SQLContextFS", "fs.sql_adapter.sql_trace_store.SQLTraceEventStore",
        "server.sql_control_plane_store.SQLControlPlaneStore", "session.sql_archive_store.SQLSessionArchiveStore",
    ):
        monkeypatch.setattr(f"{adapter}._ensure_table", Mock())

    service = create_service(cfg)
    try:
        factory = getattr(service, factory_name)
        store = factory()
        assert store is not None and factory() is store
        if backend == "sql":
            assert store._shared_pool is pool
            with monkeypatch.context() as changed:
                changed.setattr(cfg, "sql_connection_string", "")
                with pytest.raises(RuntimeError, match="SQL backend"):
                    factory()
        else:
            pool_factory.assert_not_called()
        with monkeypatch.context() as changed:
            changed.setattr(cfg, "storage_backend", "unknown")
            with pytest.raises(ValueError, match="storage.backend"):
                factory()
        with monkeypatch.context() as changed:
            changed.setattr(cfg, "storage_backend", "sql" if backend == "agfs" else "agfs")
            changed.setattr(cfg, "sql_connection_string", "host=storage dbname=test")
            with pytest.raises(RuntimeError, match="restart"):
                factory()
            health = service.health()
            assert health["status"] == "error" and "restart" in health["error"]
        assert factory() is store
    finally:
        close_service(service)


def test_storage_cache_filled_while_waiting_for_lock_is_validated(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import SimpleNamespace

    cfg = OgMemConfig(provider="mock", vector_db_type="memory")
    service = MemoryService(cfg, defer_start=True)
    monkeypatch.setattr("server.memory_service.create_agfs_client", lambda *a, **kw: SimpleNamespace())
    lock = service._init_lock
    waiting = Event()

    class ObservedLock:
        def __enter__(self):
            waiting.set()
            lock.acquire()

        def __exit__(self, *args):
            lock.release()

    monkeypatch.setattr(service, "_init_lock", ObservedLock())
    with ThreadPoolExecutor(max_workers=1) as workers, monkeypatch.context() as changed:
        with lock:
            caller = workers.submit(service.get_control_plane_store)
            assert waiting.wait(5)
            store = service.get_control_plane_store()
            changed.setattr(cfg, "storage_backend", "unknown")
        with pytest.raises(ValueError, match="storage.backend"):
            caller.result(timeout=5)
    assert service.get_control_plane_store() is store


def test_shutdown_defers_pending_projection_until_restart(tmp_path, monkeypatch, caplog):
    from threading import Event

    from service.extraction_recovery_discovery import DISCOVERY_KEY

    scanned, closing, refreshed = Event(), Event(), Event()
    pending = {"projection_pending": True}
    row = {
        "uri": "ctx://tenant/sessions/s1/state.json", "owner_space": "user:reader",
        "metadata": {"session_id": "s1", "owner_user_id": "reader", "owner_agent_id": "agent",
                     DISCOVERY_KEY: pending},
    }

    class Storage:
        def scan_session_recovery(self, account_id, **kwargs):
            scanned.set()
            assert closing.wait(5)
            return [row], None

    def refresh(service, ctx):
        pending["projection_pending"] = False
        refreshed.set()

    monkeypatch.setattr(MemoryService, "_get_context_fs", lambda self: Storage())
    monkeypatch.setattr(MemoryService, "_extraction_recovery_account_ids", lambda self: ["tenant"])
    monkeypatch.setattr(MemoryService, "_refresh_write_outcomes", refresh)
    cfg = OgMemConfig(migration_workspace=str(tmp_path), skill_sedimentation_enabled=False)
    service = create_service(cfg)
    shutdown = service.shutdown

    def release_scan(**kwargs):
        # close_service has closed admission but has not yet joined discovery.
        closing.set()
        return shutdown(**kwargs)

    monkeypatch.setattr(service, "shutdown", release_scan)
    try:
        assert scanned.wait(5)
    finally:
        close_service(service)
    assert not refreshed.is_set()
    assert pending["projection_pending"]
    assert not service._extraction_retry._thread.is_alive()
    assert "Cannot refresh write projection receipts" not in caplog.text
    assert "business process is stopping" not in caplog.text

    restarted = create_service(cfg)
    try:
        assert refreshed.wait(5)
        assert not pending["projection_pending"]
    finally:
        close_service(restarted)
