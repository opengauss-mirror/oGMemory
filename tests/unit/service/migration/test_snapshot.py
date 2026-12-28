import pytest

from service.migration.maintenance import MaintenanceError
from service.migration.executor import ExecutorStore as MaintenanceStore
from service.migration.snapshot import SourceSnapshot


def test_snapshot_readers_continue_and_writes_resume(make_admission, tmp_path):
    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    other = make_admission(MaintenanceStore(tmp_path / 'gate.db', 'instance'))
    snapshot = SourceSnapshot(gate, 'export')
    with snapshot.scope() as check:
        check()
        with other.scope():
            pass
        with pytest.raises(MaintenanceError):
            with other.content_scope():
                pass
        assert snapshot.timestamp
    with other.content_scope():
        pass


def test_snapshot_timeout_reopens_source_without_changing_writer(make_admission, tmp_path):
    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    admission = make_admission(gate)
    with admission.content_scope():
        with pytest.raises(TimeoutError):
            with SourceSnapshot(gate, 'export', timeout=0).scope():
                pytest.fail('unfinished writer cannot be snapshotted')
        assert gate.status() is None
    with admission.content_scope():
        pass


def test_snapshot_checks_deadline_inside_agfs_scan(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from core.errors import OperationDeadlineExceededError
    from service.migration.storage import AGFSStorage
    current = 10

    def monotonic():
        return current

    monkeypatch.setattr('service.migration.snapshot.time', SimpleNamespace(monotonic=monotonic))
    monkeypatch.setattr('core.operation_deadline.monotonic', monotonic)

    class SlowClient:
        timeout = 10
        calls = 0
        def ls(self, path):
            nonlocal current
            self.calls += 1
            current += 2
            return [{'name': 'a', 'isDir': True}]
    client = SlowClient()
    adapter = AGFSStorage(SimpleNamespace(agfs_mount_prefix='/local'), client)
    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    with pytest.raises(OperationDeadlineExceededError):
        with SourceSnapshot(gate, 'export', timeout=1).scope():
            adapter.check()
    assert client.calls == 1
    assert gate.status() is None
    assert client.timeout == 10


def test_snapshot_preserves_legacy_missing_hint_without_confirming_a_rejection(tmp_path, monkeypatch):
    from time import monotonic
    from types import SimpleNamespace
    from unittest.mock import MagicMock, Mock

    from pyagfs.exceptions import AGFSClientError

    from fs.agfs_adapter.client import AGFSUnclassifiedError, is_agfs_path_missing, rejection_status
    from service.migration import agfs_snapshot
    from service.migration.storage import AGFSStorage

    child = MagicMock()
    child.recv.side_effect = [('ls', ('/local/accounts',), {}), EOFError()]
    client = SimpleNamespace(ls=Mock(side_effect=AGFSClientError('legacy path not found')))
    monkeypatch.setattr(agfs_snapshot, 'create_agfs_client', lambda *args, **kwargs: client)
    monkeypatch.setattr(agfs_snapshot, 'multiprocessing', SimpleNamespace(parent_process=lambda: Mock()))
    monkeypatch.setattr(agfs_snapshot, 'threading', SimpleNamespace(Thread=Mock()))
    reply = tmp_path / 'reply'
    agfs_snapshot._read_snapshot(child, None, monotonic() + 2, reply, tmp_path / 'reader.lock')

    reader = agfs_snapshot.AGFSSnapshotReader.__new__(agfs_snapshot.AGFSSnapshotReader)
    reader._connection, reader._result = Mock(), reply
    with pytest.raises(AGFSUnclassifiedError) as error:
        reader.call('ls', '/local/accounts')
    assert is_agfs_path_missing(error.value)
    assert rejection_status(error.value) is None
    assert not AGFSStorage._missing(error.value)
    assert AGFSStorage(SimpleNamespace(agfs_mount_prefix='/local'), reader)._ls('/local/accounts') == []


def test_agfs_http_snapshot_does_not_treat_server_error_as_missing(tmp_path):
    from contextlib import closing
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from fs.agfs_adapter.client import AGFSUnclassifiedError
    from providers.unified_config import OgMemConfig
    from service.migration.storage import AGFSStorage

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error": "upstream object not found"}')

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            cfg = OgMemConfig(agfs_transport='http', agfs_base_url=f'http://127.0.0.1:{server.server_port}')
            gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
            with SourceSnapshot(gate, 'http-500', timeout=15).scope(), closing(AGFSStorage(cfg)) as adapter:
                with pytest.raises(AGFSUnclassifiedError, match='upstream object not found'):
                    adapter._ls('/local/accounts')
        finally:
            server.shutdown()
            worker.join()


def test_attachment_hash_checks_each_chunk(tmp_path, monkeypatch):
    from core.errors import OperationDeadlineExceededError
    from service.migration.assets import _file_digest
    path = tmp_path / 'large'
    path.write_bytes(b'x' * (3 * 1024 * 1024))
    checks = []
    def check():
        checks.append(1)
        if len(checks) == 3:
            raise OperationDeadlineExceededError('expired')
    monkeypatch.setattr('core.operation_deadline.check_deadline', check)
    with pytest.raises(OperationDeadlineExceededError):
        _file_digest(path)
    assert len(checks) == 3


def test_source_model_discovery_runs_after_writes_reopen(tmp_path):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from service.migration.engine import MigrationService
    from service.migration.package import open_package

    gate = MaintenanceStore(tmp_path / 'model-gate.db', 'model-review')
    observed = []
    def create_embedder():
        observed.append(gate.status())
        from service.migration.maintenance import OperationKind
        gate.register_participant('embedder')
        token = gate.admit(participant_id='embedder', kind=OperationKind.CONTENT_WRITE)
        gate.finish_operation(token)
        return SimpleNamespace(dimension=384)
    cfg = SimpleNamespace(embedding_provider='st', provider='st', st_model='test-model',
        vector_db_type='chroma', shared_spaces_enabled=False,
        to_provider_config=lambda: SimpleNamespace(create_embedder=create_embedder))
    @contextmanager
    def adapter_factory(cfg):
        yield SimpleNamespace(backend='sql', check=lambda: None,
            description=lambda: dict(backend='sql', database_type='opengauss', database_version='7'),
            export_records=lambda kinds: iter(()))
    snapshot = SourceSnapshot(gate, 'export-model', timeout=1)
    destination = tmp_path / 'model.tar.gz'
    MigrationService(cfg, adapter_factory=adapter_factory, snapshot_scope=snapshot.scope).export(destination)
    assert observed == [None]
    with open_package(destination) as package:
        assert package.manifest['source_environment']['embedding']['dimension'] == 384
def test_snapshot_does_not_wait_for_request_after_persistence(make_admission, tmp_path):
    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    admission = make_admission(gate)
    with admission.scope(write=True):
        with admission.backend(write=True):
            pass
        # The enclosing request can still calculate or stream its response.
        with SourceSnapshot(gate, 'snapshot').scope():
            with admission.backend(write=True, content=False):
                pass  # Index projection can continue.
            with pytest.raises(MaintenanceError), admission.backend(write=True):
                pass
        gate.enter('import', mode='import')
        with pytest.raises(TimeoutError):
            gate.wait_drained('import', .2)
    gate.wait_drained('import', 2)
    gate.request_refresh('import')
    gate.wait_drained('import', 2)
    gate.reopen('import')


def test_snapshot_waits_for_whole_content_mutation_then_reopens(make_admission, tmp_path):
    import threading
    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    admission = make_admission(gate)
    started, finish = threading.Event(), threading.Event()
    def write():
        with admission.content_scope():
            with admission.backend(write=True):
                started.set()
                assert finish.wait(2)
            with admission.backend(write=True):
                pass  # Completing an admitted mutation remains permitted.
    thread = threading.Thread(target=write)
    thread.start()
    assert started.wait(2)
    try:
        with pytest.raises(TimeoutError), SourceSnapshot(gate, 'slow', timeout=.02).scope():
            pytest.fail('content mutation has not finished')
        assert gate.status() is None
    finally:
        finish.set()
        thread.join(2)
    assert not thread.is_alive()
    with SourceSnapshot(gate, 'complete').scope():
        pass


@pytest.mark.parametrize('transport', ['http', 'native'])
def test_runtime_and_projection_writes_do_not_block_snapshot(make_admission, tmp_path, monkeypatch, transport):
    from fs.agfs_adapter.client import NativeAGFSClient
    from providers.unified_config import OgMemConfig
    from pyagfs.client import AGFSClient
    from server.memory_service import MemoryService
    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    admission = make_admission(gate)
    client = object.__new__(AGFSClient if transport == 'http' else NativeAGFSClient)
    # Preserve concrete transport type, replace actual I/O in this policy test.
    from types import MethodType
    client.write = MethodType(lambda self, path, data, **kwargs: None, client)
    mount = '/local/accounts/demo/_system'
    monkeypatch.setattr('server.memory_service.create_agfs_client', lambda *a, **kw: client)
    cfg = OgMemConfig(storage_backend='agfs', agfs_transport=transport, agfs_mount_prefix=mount,
                      skill_sedimentation_enabled=False)
    service = MemoryService(config=cfg, admission=admission, defer_start=True)
    client = service._get_agfs_client()
    with SourceSnapshot(gate, 'runtime').scope():
        with admission.backend(write=True, content=False):
            client.write(f'{mount}/accounts/acme/users/u/memories/x/.outbox/e.json', b'{}')
        client.write(f'{mount}/accounts/acme/sessions/s/stage_results/result/content.md', b'{}')
        for state in ('state', 'state.json'):
            with pytest.raises(MaintenanceError):
                client.write(f'{mount}/accounts/acme/sessions/s/{state}/content.md', b'{}')
        with pytest.raises(MaintenanceError):
            client.write(f'{mount}/accounts/acme/users/u/memories/x/content.md', b'changed')
        with pytest.raises(MaintenanceError):
            client.write('/outside/accounts/acme/_system/control.json', b'{}')


@pytest.mark.parametrize('name', ['_system', '.outbox', '.foo-lock', '.record.resource-mutation-lock', 'traces', 'tool-results'])
def test_business_names_do_not_bypass_content_barrier(tmp_path, name):
    from service.migration.service_admission import _content_path
    assert _content_path(f'/local/accounts/acme/users/alice/memories/preferences/{name}/content.md', '/local')
    assert _content_path(f'/local/accounts/acme/users/alice/memories/preferences/{name}', '/local')


@pytest.mark.parametrize('moved_to_dlq', [True, False])
def test_outbox_scan_handles_confirmed_disappearance_and_rechecks_dlq(monkeypatch, moved_to_dlq):
    from service.migration.package import PackageError
    from service.migration.storage import AGFSStorage

    adapter = object.__new__(AGFSStorage)
    adapter.content_snapshot = True
    listings = iter([[{'name': 'projection.json', 'isDir': False}],
                     [{'name': 'dlq', 'isDir': True}] if moved_to_dlq else []])
    monkeypatch.setattr(adapter, '_ls', lambda path: next(listings))

    def missing(path):
        raise FileNotFoundError(path)

    monkeypatch.setattr(adapter, '_read', missing)
    if moved_to_dlq:
        with pytest.raises(PackageError, match='dead-letter'):
            adapter._check_outbox('/outbox')
    else:
        adapter._check_outbox('/outbox')


def test_keyword_move_destination_is_checked(make_admission, tmp_path):
    from types import MethodType
    from fs.agfs_adapter.client import NativeAGFSClient
    client = object.__new__(NativeAGFSClient)
    calls = []
    client.mv = MethodType(lambda self, source, destination: calls.append(destination), client)
    gate = MaintenanceStore(tmp_path / 'gate.db', 'move')
    make_admission(gate).guard(client, mount_prefix='/local')
    source = '/local/accounts/acme/sessions/s/stage_results/source'
    runtime_destination = '/local/accounts/acme/sessions/s/stage_results/destination'
    with SourceSnapshot(gate, 'snapshot').scope():
        client.mv(source, destination=runtime_destination)
        with pytest.raises(MaintenanceError):
            client.mv(source,
                      destination='/local/accounts/acme/users/alice/memories/preferences/x/content.md')
    assert calls == [runtime_destination]


def test_runtime_to_content_move_requires_content_permit():
    from service.migration.service_admission import _content_arguments
    assert _content_arguments('/local', 'ctx://acme/sessions/s/state',
                              'ctx://acme/users/alice/memories/preferences/x')


@pytest.mark.parametrize('failure', ['statement', 'commit'])
def test_shared_transaction_preserves_unknown_commit(make_admission, tmp_path, failure):
    from contextlib import nullcontext
    from unittest.mock import Mock
    from server.space_repository import SpaceRepository
    gate = MaintenanceStore(tmp_path / 'gate.db', 'space')
    repo = object.__new__(SpaceRepository)
    repo._migration_admission = make_admission(gate)
    conn = Mock()
    conn.cursor.return_value = nullcontext(Mock())
    repo.pool = Mock(get_connection=Mock(return_value=conn))
    if failure == 'commit':
        conn.commit.side_effect = TimeoutError('commit confirmation lost')
    with pytest.raises((ValueError, TimeoutError)):
        with repo.transaction('acme'):
            if failure == 'statement':
                raise ValueError('rejected')
    gate.enter('snapshot', mode='export')
    if failure == 'commit':
        with pytest.raises(TimeoutError):
            gate.wait_drained('snapshot', 0)
    else:
        gate.wait_drained('snapshot', 0)


def test_normalized_transport_path_cannot_escape_runtime():
    from service.migration.service_admission import _content_path
    assert _content_path('/local/accounts/acme/_system/../users/alice/memories/preferences/x/content.md', '/local')
    assert _content_path('/local/accounts/acme/sessions/s1', '/local')
    assert _content_path('/local/accounts/acme/sessions/s1/history/a', '/local')


def test_admitted_agfs_update_can_renew_while_snapshot_drains(make_admission, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from types import MethodType

    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
    from fs.agfs_adapter.client import NativeAGFSClient

    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    admission = make_admission(gate)
    client = object.__new__(NativeAGFSClient)
    writes = []
    client.write = MethodType(lambda self, path, data: writes.append(path), client)
    admission.guard(client, mount_prefix='/local')
    fs = object.__new__(AGFSContextFS)
    fs._client = client
    path = '/local/accounts/acme/users/alice/memories/preferences/x.update-lock/lease.json'

    with ThreadPoolExecutor(max_workers=1) as workers, admission.content_scope():
        renew = fs._bind_lease_worker(client.write)
        gate.enter('snapshot', mode='export')
        with pytest.raises(TimeoutError):
            gate.wait_drained('snapshot', 0)
        with pytest.raises(MaintenanceError):
            workers.submit(client.write, path, b'{}').result(timeout=2)
        workers.submit(renew, path, b'{}').result(timeout=2)

    assert writes == [path]
    gate.wait_drained('snapshot', 0)
    gate.reopen('snapshot')


def test_snapshot_budget_defaults_and_overrides(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from providers.unified_config import OgMemConfig
    from service.migration.instance import InstanceMigration

    path = tmp_path / 'config.yaml'
    path.write_text('{}')
    monkeypatch.delenv('OGMEM_MIGRATION_SNAPSHOT_TIMEOUT_SECONDS', raising=False)
    service = SimpleNamespace(_cfg=OgMemConfig.load(str(path)),
                              _migration_participant=SimpleNamespace(store=SimpleNamespace(workspace=tmp_path)))
    migration = InstanceMigration(service)
    assert OgMemConfig().migration_snapshot_timeout_seconds == migration.snapshot_timeout == 300
    assert SourceSnapshot(None, 'task').timeout == 300 and migration.timeout == 30
    monkeypatch.setenv('OGMEM_MIGRATION_SNAPSHOT_TIMEOUT_SECONDS', '65')
    assert OgMemConfig.load(str(path)).migration_snapshot_timeout_seconds == 65
    path.write_text('storage:\n  migration_snapshot_timeout_seconds: 120\n')
    service._cfg = OgMemConfig.load(str(path))
    assert InstanceMigration(service).snapshot_timeout == 120
    assert InstanceMigration(service, timeout=2).snapshot_timeout == 2
