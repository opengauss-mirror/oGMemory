import asyncio
import sqlite3
import threading
from contextlib import closing, contextmanager

import pytest

from service.migration.admission import Admission
from service.migration.maintenance import MaintenanceError, OperationKind, sqlite_lock_contended
from service.migration.executor import ExecutorStore as MaintenanceStore


@pytest.fixture
def admission(make_admission, tmp_path):
    return make_admission(MaintenanceStore(tmp_path / 'gate.db', 'instance'))


def test_finishing_settled_operation_survives_sqlite_writer_contention(tmp_path, monkeypatch):
    store = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    store.register_participant('service')
    admission = Admission(store, 'service')
    transaction = store._transaction
    attempts = 0

    with closing(sqlite3.connect(store.path)) as writer, monkeypatch.context() as patch:
        @contextmanager
        def no_busy_wait(timeout=5):
            nonlocal attempts
            attempts += 1
            try:
                with transaction(timeout=0) as db:
                    yield db
            except sqlite3.OperationalError:
                writer.rollback()
                raise

        with admission.scope(OperationKind.CONTENT_WRITE):
            store.enter('export', mode='export')
            writer.execute('BEGIN IMMEDIATE')
            patch.setattr(store, '_transaction', no_busy_wait)

    assert attempts == 2
    store.wait_drained('export', 0)


@pytest.mark.asyncio
async def test_async_scope_can_exit_while_sqlite_lock_outlasts_busy_timeout(tmp_path, monkeypatch):
    store = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    store.register_participant('service')
    admission = Admission(store, 'service')
    acquired, release, unlocked, retry_timed_out = (threading.Event() for _ in range(4))
    delete_operation = store._delete_operation
    event_loop_thread = threading.current_thread()

    def observe_delete(token, *, timeout=None):
        if threading.current_thread() is event_loop_thread:
            assert timeout == 0, 'SQLite permit cleanup must not wait on the event loop thread'
            return delete_operation(token, timeout=timeout)
        try:
            return delete_operation(token, timeout=.05)
        except sqlite3.OperationalError as exc:
            if sqlite_lock_contended(exc):
                retry_timed_out.set()
            raise

    monkeypatch.setattr(store, '_delete_operation', observe_delete)

    def hold_writer_lock():
        with closing(sqlite3.connect(store.path)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            acquired.set()
            # A watchdog releases the lock even when the event loop is blocked.
            release.wait(8)
            writer.rollback()
        unlocked.set()

    def permits():
        with closing(sqlite3.connect(store.path)) as db:
            return db.execute('SELECT token FROM operations').fetchall()

    with admission.content_scope():
        uncertain = admission._operation.get().token
        admission.mark_write_uncertain()

    writer = threading.Thread(target=hold_writer_lock)
    try:
        with admission.content_scope():
            settled = admission._operation.get().token
            writer.start()
            assert await asyncio.to_thread(acquired.wait, 2)
        assert not unlocked.is_set(), 'scope exit blocked until the writer unlocked'
        assert await asyncio.to_thread(retry_timed_out.wait, 2), 'no background SQLite timeout was observed'
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.Event().wait(), .01)
        assert not unlocked.is_set()
        assert set(permits()) == {(settled,), (uncertain,)}
    finally:
        release.set()
        if writer.ident is not None:
            await asyncio.to_thread(writer.join)

    async def wait_for_cleanup():
        while permits() != [(uncertain,)]:
            await asyncio.sleep(.01)

    await asyncio.wait_for(wait_for_cleanup(), 2)


def test_export_rejects_upgrade_without_leaking_reader(admission):
    with admission.scope():
        admission.store.enter('export', mode='export')
        with pytest.raises(MaintenanceError):
            with admission.backend(write=True):
                pytest.fail('backend must not be called')
    admission.store.wait_drained('export', 0)
    admission.store.reopen('export')
    admission.store.enter('import', mode='import')
    admission.store.wait_drained('import', .2)


def test_unknown_write_completion_keeps_gate_closed(admission):
    with pytest.raises(TimeoutError):
        with admission.scope():
            with admission.backend(write=True):
                raise TimeoutError('response lost')
    admission.store.enter('import', mode='import')
    with pytest.raises(TimeoutError):
        admission.store.wait_drained('import', .2)


@pytest.fixture
def sql_control_store(admission):
    from unittest.mock import MagicMock, patch

    from server.memory_service import MemoryService
    from server.sql_control_plane_store import SQLControlPlaneStore

    service = MagicMock(_control_store=None, _use_sql_metadata=True, _admission=admission)
    with patch.object(SQLControlPlaneStore, '__init__', return_value=None):
        store = MemoryService.get_control_plane_store(service)
    conn = MagicMock()
    store._get_connection = lambda: conn
    store._discard_connection = store._return_connection = MagicMock()
    store._insert_audit_log = MagicMock()
    return store, conn


@pytest.mark.parametrize('method, args, row', [
    ('create_account_with_admin', ('acct', 'admin', 'key'), None),
    ('set_account_status', ('acct', 'suspended'), ('active', 1)),
])
@pytest.mark.parametrize('rollback', [True, False])
def test_account_audit_write_admission(admission, sql_control_store, method, args, row, rollback):
    from psycopg2 import Error

    store, conn = sql_control_store
    conn.cursor.return_value.__enter__.return_value.fetchone.return_value = row
    write = getattr(store, method)
    if rollback:
        store._insert_audit_log.side_effect = Error('audit insert failed')
    else:
        conn.commit.side_effect = TimeoutError('commit response lost')
    with pytest.raises(Error if rollback else TimeoutError):
        write(*args)
    conn.rollback.assert_called_once()
    admission.store.enter('import', mode='import')
    if rollback:
        admission.store.wait_drained('import', .2)
    else:
        with admission.store._transaction() as db:
            assert db.execute('SELECT count(*) FROM operations WHERE writing=1 AND content=0').fetchone()[0] == 1
        with pytest.raises(TimeoutError):
            admission.store.wait_drained('import', .2)
        with pytest.raises(MaintenanceError):
            write(*args)
    store._insert_audit_log.assert_called_once()


def test_sql_audit_unknown_commit_blocks_drain_and_further_writes(admission, sql_control_store):
    from functools import partial

    from server.audit import AuditService

    store, conn = sql_control_store
    conn.commit.side_effect = TimeoutError('commit response lost')
    record = partial(AuditService(store).record, 'acct', actor='admin', target='user',
                     action='update', result='success', trace_id='t1')
    with pytest.raises(TimeoutError, match='commit response lost'):
        record()
    with admission.store._transaction() as db:
        assert db.execute('SELECT count(*) FROM operations WHERE writing=1 AND content=0').fetchone()[0] == 1
    admission.store.enter('import', mode='import')
    with pytest.raises(TimeoutError):
        admission.store.wait_drained('import', .2)
    with pytest.raises(MaintenanceError):
        record()
    store._insert_audit_log.assert_called_once()


def test_native_rejection_preserves_prior_uncertain_write(admission):
    from fs.agfs_adapter.client import NativeAGFSHTTPError

    with admission.scope():
        with pytest.raises(TimeoutError):
            with admission.backend(write=True):
                raise TimeoutError('response lost')
        with pytest.raises(NativeAGFSHTTPError):
            with admission.backend(write=True):
                raise NativeAGFSHTTPError('already exists', status_code=409)
    admission.store.enter('import', mode='import')
    with pytest.raises(TimeoutError):
        admission.store.wait_drained('import', .2)


def test_rejected_business_parameters_do_not_leak_operation(admission):
    with pytest.raises(ValueError):
        with admission.scope():
            raise ValueError('invalid input, backend not called')
    admission.store.enter('import', mode='import')
    admission.store.wait_drained('import', .2)


def test_agfs_write_access_denial_does_not_fence_source(admission):
    from unittest.mock import Mock

    from core.errors import AccessDeniedError
    from core.models import ContextNode, RequestContext, Role
    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS

    client = Mock()
    fs = admission.guard(AGFSContextFS(client, mount_prefix='/local'))
    ctx = RequestContext('acme', 'alice', 'agent', 'session', 'trace', Role.MEMBER)
    node = ContextNode(uri='ctx://other/users/alice/memories/preferences/a', context_type='MEMORY',
                       category='preferences', level=2, owner_space='user:alice',
                       abstract='', overview='', content='test')
    client.reset_mock()
    with pytest.raises(AccessDeniedError):
        fs.write_node(node, ctx)
    assert not client.mock_calls
    admission.store.enter('snapshot', mode='export')
    admission.store.wait_drained('snapshot', 0)


@pytest.mark.parametrize("failure", ["missing_dsn", "invalid_table", "no_connection"])
def test_vector_initialization_failure_before_ddl_does_not_block_import(admission, tmp_path, failure):
    from providers.unified_config import OgMemConfig
    from server.memory_service import MemoryService

    cfg = OgMemConfig(
        storage_backend="agfs",
        vector_db_type="opengauss",
        vector_db_dialect="opengauss",
        opengauss_connection_string=None,
    )
    if failure == "missing_dsn":
        error, message = ValueError, "OPENGAUSS_CONNECTION_STRING is required"
    else:
        psycopg2 = pytest.importorskip("psycopg2")
        cfg.opengauss_connection_string = f"host={tmp_path / 'absent'} dbname=postgres user=postgres"
        if failure == "invalid_table":
            cfg.opengauss_table_name = "bad.table"
            error, message = ValueError, "Invalid table name"
        else:
            error, message = psycopg2.OperationalError, "absent"
    service = MemoryService(cfg, admission=admission, defer_start=True)

    with pytest.raises(error, match=message):
        service._get_shared_vector_index()

    admission.store.enter("import", mode="import")
    admission.store.wait_drained("import", .2)


def test_milvus_connection_failure_does_not_block_import(admission, monkeypatch):
    pymilvus = pytest.importorskip("pymilvus")

    from providers.unified_config import OgMemConfig
    from server.memory_service import MemoryService

    def fail_connect(**_kwargs):
        raise TimeoutError("Milvus connection timed out")

    monkeypatch.setattr(pymilvus, "MilvusClient", fail_connect)
    service = MemoryService(
        OgMemConfig(storage_backend="agfs", vector_db_type="milvus"),
        admission=admission,
        defer_start=True,
    )

    with pytest.raises(TimeoutError, match="Milvus connection timed out"):
        service._get_shared_vector_index()

    admission.store.enter("import", mode="import")
    admission.store.wait_drained("import", .5)


def test_vector_schema_commit_response_loss_still_blocks_import(admission, monkeypatch):
    from unittest.mock import MagicMock

    from providers.unified_config import OgMemConfig
    from providers.vector_index.opengauss_index import OpenGaussVectorIndex
    from server.memory_service import MemoryService

    conn = MagicMock()
    conn.commit.side_effect = TimeoutError("schema commit response lost")
    monkeypatch.setattr(OpenGaussVectorIndex, "_create_connection", lambda self: conn)
    service = MemoryService(
        OgMemConfig(storage_backend="agfs", vector_db_type="opengauss",
                    vector_db_dialect="opengauss", opengauss_connection_string="dbname=index"),
        admission=admission,
        defer_start=True,
    )

    with pytest.raises(RuntimeError, match="schema commit response lost"):
        service._get_shared_vector_index()

    conn.commit.assert_called_once()
    admission.store.enter("import", mode="import")
    with pytest.raises(TimeoutError):
        admission.store.wait_drained("import", 0)


@pytest.mark.parametrize("confirmed_conflict", [True, False])
def test_cache_lock_timeout_retains_only_unconfirmed_requests(admission, confirmed_conflict):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from core.models import RequestContext, Role
    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
    from fs.agfs_adapter.pathlock import CachePathLocks

    backend = CachePathLocks.__new__(CachePathLocks)
    if confirmed_conflict:
        backend.execute = Mock(return_value={"status": "conflict"})
    else:
        backend.execute = Mock(side_effect=TimeoutError("cache acquire response lost"))
    client = SimpleNamespace(_pathlock_backend=backend, rm=Mock())
    fs = AGFSContextFS.__new__(AGFSContextFS)
    fs._client, fs._mount_prefix = client, "/local"
    admission.guard(fs)
    ctx = RequestContext("acme", "alice", "agent", "session", "trace", Role.ROOT)
    uri = "ctx://acme/resources/example"
    with pytest.raises(TimeoutError):
        with fs.resource_mutation_lock(uri, ctx, timeout_seconds=0):
            pytest.fail("the lease was not acquired")

    client.rm.assert_not_called()
    admission.store.enter("import", mode="import")
    if confirmed_conflict:
        admission.store.wait_drained("import", .5)
    else:
        with pytest.raises(TimeoutError):
            admission.store.wait_drained("import", .5)


def test_generator_holds_admission_until_closed(admission):
    @admission.wrap
    def stream():
        yield 'first'
        yield 'last'
    iterator = stream()
    assert next(iterator) == 'first'
    admission.store.enter('import', mode='import')
    with pytest.raises(TimeoutError):
        admission.store.wait_drained('import', .2)
    iterator.close()
    admission.store.wait_drained('import', .2)


def test_context_manager_preserves_value_and_lifetime(admission):
    @admission.wrap
    @contextmanager
    def locked():
        yield 'lease'
    with locked() as lease:
        assert lease == 'lease'
        admission.store.enter('import', mode='import')
        with pytest.raises(TimeoutError):
            admission.store.wait_drained('import', .2)
    admission.store.wait_drained('import', .2)


@pytest.mark.asyncio
async def test_async_child_has_independent_lifetime(admission):
    started, release = asyncio.Event(), asyncio.Event()

    @admission.wrap
    async def child():
        with admission.backend(write=True):
            started.set()
            await release.wait()

    with admission.scope():
        task = asyncio.create_task(child())
        await started.wait()
    admission.store.enter('import', mode='import')
    with pytest.raises(TimeoutError):
        admission.store.wait_drained('import', .2)
    release.set()
    await task
    admission.store.wait_drained('import', .2)


@pytest.mark.asyncio
async def test_delayed_child_cannot_bypass_gate(admission):
    release = asyncio.Event()

    async def child():
        await release.wait()
        with admission.scope():
            pytest.fail('must not enter maintenance')

    with admission.scope():
        task = asyncio.create_task(child())
    admission.store.enter('import', mode='import')
    release.set()
    with pytest.raises(MaintenanceError):
        await task
    admission.store.wait_drained('import', .2)


def test_actual_adapter_remains_guarded_after_service_returns(admission):
    class Repairable:
        migration_private_writes = {"_repair"}

        def _repair(self):
            pytest.fail("mutation started during export")

    class Storage(Repairable):
        migration_read_methods = {"read_node"}

        def read_node(self, *, repair=False):
            if repair:
                self._repair()
            return 'data'
        def write_node(self):
            return 'written'
        def get(self):
            pytest.fail('undeclared mutation was admitted')
    storage = admission.guard(Storage())
    assert isinstance(storage, Storage)
    assert storage.read_node() == 'data'
    admission.store.enter('export', mode='export')
    assert storage.read_node() == 'data'
    with pytest.raises(MaintenanceError):
        storage.read_node(repair=True)
    with pytest.raises(MaintenanceError):
        storage.write_node()
    with pytest.raises(MaintenanceError):
        storage.get()
    admission.store.reopen('export')
    admission.store.enter('import', mode='import')
    with pytest.raises(MaintenanceError):
        storage.read_node()
    admission.store.wait_drained('import', .2)


def test_agfs_read_remains_available_during_snapshot(admission, tmp_path):
    from pyagfs.exceptions import AGFSClientError

    from core.models import RequestContext
    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
    from service.migration.storage import AGFSStorage
    from tests.unit.service.migration.test_engine import config, node
    from tests.migration_fixtures import LocalClient

    class AdapterClient(LocalClient):
        def read(self, path, offset=0, size=-1):
            try:
                return super().read(path, offset=offset, size=size)
            except FileNotFoundError as exc:
                raise AGFSClientError(str(exc)) from exc

    client = AdapterClient(tmp_path / 'files')
    client.path('/local').mkdir(parents=True)
    AGFSStorage(config(), client).restore('nodes', [node()])
    fs = admission.guard(AGFSContextFS(client, mount_prefix='/local'))
    ctx = RequestContext('acme', 'alice', '', '', 'test')
    admission.store.enter('export', mode='export')
    assert fs.read_node(node()['uri'], ctx).content == node()['content']
    with pytest.raises(MaintenanceError):
        fs._recover_acknowledging_delete('unused', 'unused', {})
    admission.store.wait_drained('export', 0)


def test_http_stream_is_drained_and_control_page_stays_available(admission):
    from types import SimpleNamespace

    from server.migration_http import business_wsgi

    def application(environ, start):
        start('200 OK', [])
        yield b'first'
        yield b'last'
    response_status = []
    serve = business_wsgi(application, lambda: SimpleNamespace(_admission=admission))
    def start(status, headers):
        response_status.append(status)
    response = serve({'PATH_INFO': '/api/v1/memories'}, start)
    assert next(response) == b'first'
    admission.store.enter('import', mode='import')
    with pytest.raises(TimeoutError):
        admission.store.wait_drained('import', .2)
    rejected = b''.join(serve({'PATH_INFO': '/api/v1/memories'}, start))
    assert b'migration_maintenance' in rejected
    assert response_status[-1].startswith('503')
    assert b''.join(serve({'PATH_INFO': '/api/v1/migration/status'}, start)) == b'firstlast'
    response.close()
    admission.store.wait_drained('import', .2)


@pytest.mark.asyncio
async def test_mcp_request_uses_same_maintenance_gate(admission):
    from types import SimpleNamespace

    from server.mcp_server import _CaptureMCPRequestContext

    middleware = _CaptureMCPRequestContext(SimpleNamespace(_admission=admission))
    async def call_next(ctx):
        return 'memory'
    assert await middleware(None, call_next) == 'memory'
    admission.store.enter('import', mode='import')
    from mcp.shared.exceptions import MCPError
    with pytest.raises(MCPError, match='migration_maintenance') as rejected:
        await middleware(None, call_next)
    assert rejected.value.data == {'status': 503, 'retryable': True}


def test_trace_runtime_repair_continues_during_export(admission):
    from fs.agfs_adapter.agfs_trace_store import AGFSTraceEventStore
    from tests.unit.fs.test_agfs_trace_store import _MemoryAGFS

    client = _MemoryAGFS()
    trace = admission.guard(AGFSTraceEventStore(client=client))
    admission.store.enter('export', mode='export')
    assert trace.list_pending_skill_accounts() == []
    admission.store.wait_drained('export', 0)
    admission.store.reopen('export')
    assert trace.list_pending_skill_accounts() == []
    assert '/local/.ogmemory/trace-store/work-accounts-index.json' in client.files
    # Once repaired the same read needs no mutation and remains available.
    admission.store.enter('next', mode='export')
    before = dict(client.files)
    assert trace.list_pending_skill_accounts() == []
    assert client.files == before


def test_background_handoff_is_reserved_before_child_starts(admission, monkeypatch):
    from types import SimpleNamespace

    calls = []
    def delayed_thread(*, target, name, daemon):
        calls.append(target)
        return SimpleNamespace(start=lambda: None, ident=None)
    monkeypatch.setattr('service.migration.admission.threading.Thread', delayed_thread)
    admission.launch(lambda: None)
    admission.store.enter('import', mode='import')
    with pytest.raises(TimeoutError):
        admission.store.wait_drained('import', .2)
    calls.pop()()
    admission.store.wait_drained('import', .2)


def test_thread_start_failure_releases_handoff(admission, monkeypatch):
    from types import SimpleNamespace

    def fail():
        raise RuntimeError('cannot start thread')
    monkeypatch.setattr('service.migration.admission.threading.Thread',
                        lambda **_: SimpleNamespace(start=fail, ident=None))
    with pytest.raises(RuntimeError, match='cannot start'):
        admission.launch(lambda: None)
    admission.store.enter('import', mode='import')
    admission.store.wait_drained('import', .2)


def test_wsgi_garbage_collection_closes_in_original_context(admission):
    import gc
    from types import SimpleNamespace

    from server.migration_http import business_wsgi

    def app(environ, start_response):
        start_response('200 OK', [])
        yield b'first'
        yield b'last'
    wrapped = business_wsgi(app, lambda: SimpleNamespace(_admission=admission))
    response = wrapped({'PATH_INFO': '/business'}, lambda *a: None)
    assert next(response) == b'first'
    admission.store.enter('import', mode='import')
    del response
    gc.collect()
    admission.store.wait_drained('import', .2)


@pytest.mark.parametrize('status', [403, 404, 409, 500, 502, 504])
@pytest.mark.parametrize('method, verb', [('mkdir', 'post'), ('rm', 'delete')])
def test_http_agfs_rejection_admission(admission, monkeypatch, status, method, verb):
    import requests
    from pyagfs import AGFSClient
    from pyagfs.exceptions import AGFSClientError

    client = admission.guard(AGFSClient())
    response = requests.Response()
    response.status_code = status
    response._content = b'{"error":"filesystem rejection"}'
    monkeypatch.setattr(client.session, verb, lambda *args, **kwargs: response)
    with pytest.raises(AGFSClientError):
        getattr(client, method)('/existing')
    admission.store.enter('export', mode='export')
    if status in {403, 404, 409}:
        admission.store.wait_drained('export', 0)
    else:
        with pytest.raises(TimeoutError):
            admission.store.wait_drained('export', 0)


def test_http_agfs_cat_is_read_during_export(admission, monkeypatch):
    import requests
    from pyagfs import AGFSClient

    client = admission.guard(AGFSClient())
    response = requests.Response()
    response.status_code = 200
    response._content = b'hello'
    monkeypatch.setattr(client.session, 'get', lambda *args, **kwargs: response)
    admission.store.enter('export', mode='export')
    assert client.cat('/file') == b'hello'
    admission.store.wait_drained('export', 0)


@pytest.mark.parametrize('first', ['timeout', 502])
@pytest.mark.parametrize('later', [200, 409])
def test_http_write_does_not_retry_unknown_completion(admission, monkeypatch, first, later):
    import requests
    from pyagfs import AGFSClient
    from pyagfs.exceptions import AGFSClientError

    client = admission.guard(AGFSClient())
    calls = []
    def put(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1 and first == 'timeout':
            raise requests.exceptions.ReadTimeout('unknown completion')
        response = requests.Response()
        response.status_code = first if len(calls) == 1 else later
        response._content = b'{"error":"rejected","message":"OK"}'
        return response
    monkeypatch.setattr(client.session, 'put', put)
    with pytest.raises(AGFSClientError):
        client.write('/file', b'payload', max_retries=3)
    assert len(calls) == 1
    admission.store.enter('export', mode='export')
    with pytest.raises(TimeoutError):
        admission.store.wait_drained('export', 0)


@pytest.mark.parametrize("rejected", [True, False])
def test_business_sql_commit_releases_only_confirmed_rejection(admission, rejected):
    from unittest.mock import Mock
    from psycopg2 import Error

    from fs.sql_adapter.pool import sql_transaction_outcome

    class SerializationFailure(Error):
        pgcode = "40001"

    conn = Mock()
    failure = SerializationFailure("rollback confirmed") if rejected else TimeoutError("commit response lost")
    conn.commit.side_effect = failure
    with pytest.raises(type(failure)), admission.backend(write=True), sql_transaction_outcome(conn):
        pass
    conn.rollback.assert_called_once()
    admission.store.enter("export", mode="export")
    if rejected:
        admission.store.wait_drained("export", 0)
    else:
        with pytest.raises(TimeoutError):
            admission.store.wait_drained("export", 0)


@pytest.mark.parametrize('confirmed', [False, True])
def test_sql_conflict_releases_only_confirmed_rollback(admission, confirmed):
    from core.errors import ConcurrentModificationError
    exc = ConcurrentModificationError('ctx://a/node', 1, 2)
    if confirmed:
        exc.sql_rollback_confirmed = True
    with pytest.raises(ConcurrentModificationError):
        with admission.backend(write=True):
            raise exc
    admission.store.enter('export', mode='export')
    if confirmed:
        admission.store.wait_drained('export', 0)
    else:
        with pytest.raises(TimeoutError):
            admission.store.wait_drained('export', 0)


@pytest.mark.parametrize('method', ['delete_node', 'archive_node', 'move_node'])
@pytest.mark.parametrize('rollback_fails', [False, True])
def test_sql_missing_node_settles_only_after_rollback(admission, method, rollback_fails):
    from unittest.mock import MagicMock

    from core.errors import NodeNotFoundError
    from core.models import RequestContext, Role
    from fs.sql_adapter.sql_context_fs import SQLContextFS

    fs = SQLContextFS.__new__(SQLContextFS)
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.rowcount = 0
    cur.fetchone.return_value = None
    fs._get_connection = lambda: conn
    fs._return_connection = lambda connection: None
    if rollback_fails:
        conn.rollback.side_effect = ConnectionError('rollback unknown')
    call = admission.wrap(getattr(fs, method), write=True, backend=True)
    uri = 'ctx://acme/users/alice/memories/preferences/missing'
    ctx = RequestContext('acme', 'alice', '', 's', 'test', Role.ROOT)
    args = (uri, uri + '-moved', ctx) if method == 'move_node' else (uri, ctx)
    with pytest.raises(ConnectionError if rollback_fails else NodeNotFoundError):
        call(*args)
    conn.rollback.assert_called_once()
    with admission.store._transaction() as db:
        assert db.execute('SELECT count(*) FROM operations').fetchone()[0] == int(rollback_fails)


def test_settled_sql_rejection_does_not_clear_prior_unknown_write(admission):
    from core.errors import NodeNotFoundError
    with admission.scope(write=True):
        with pytest.raises(TimeoutError), admission.backend(write=True):
            raise TimeoutError('write completion unknown')
        exc = NodeNotFoundError('ctx://acme/missing')
        exc.sql_rollback_confirmed = True
        with pytest.raises(NodeNotFoundError), admission.backend(write=True):
            raise exc
    admission.store.enter('export', mode='export')
    with pytest.raises(TimeoutError):
        admission.store.wait_drained('export', 0)


@pytest.mark.parametrize('method', ['delete_node', 'archive_node', 'move_node'])
@pytest.mark.parametrize('prior_unknown', [False, True])
def test_sql_access_rejection_precedes_connection(admission, method, prior_unknown):
    from core.errors import AccessDeniedError
    from core.models import RequestContext, Role
    from fs.sql_adapter.sql_context_fs import SQLContextFS

    fs = SQLContextFS.__new__(SQLContextFS)
    fs._get_connection = lambda: pytest.fail('validation must precede SQL access')
    ctx = RequestContext('acme', 'alice', '', 's', 'test', Role.ROOT)
    call = admission.wrap(getattr(fs, method), write=True, backend=True)
    uri = 'ctx://acme/users/alice/memories/preferences/item'
    args = (uri, 'invalid', ctx) if method == 'move_node' else ('invalid', ctx)
    with admission.scope(write=True):
        if prior_unknown:
            with pytest.raises(TimeoutError), admission.backend(write=True):
                raise TimeoutError('unknown completion')
        with pytest.raises(AccessDeniedError):
            call(*args)
    with admission.store._transaction() as db:
        assert db.execute('SELECT count(*) FROM operations').fetchone()[0] == int(prior_unknown)


def test_joined_reads_reuse_the_owner_permit(admission):
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    def token():
        with admission.backend(write=False):
            return admission._operation.get().token

    async def graph():
        return token()

    with admission.scope(), ThreadPoolExecutor(1) as executor:
        permit = admission._operation.get().token
        assert token() == permit
        worker = admission.bind_joined_read(token)
        assert executor.submit(copy_context().run, worker).result() == permit
        assert asyncio.run(admission.bind_joined_read(graph)()) == permit


@pytest.mark.parametrize("running_loop", [False, True])
def test_pipeline_workers_share_read_permit(admission, running_loop):
    from threading import Barrier, get_ident
    from types import SimpleNamespace
    from unittest.mock import patch

    from core.models import RequestContext, RetrievalConfig, SeedHit, SeedResult, TypedQuery
    from retrieval.pipeline import RetrievalPipeline
    from service.migration.maintenance import OperationKind

    queries = [TypedQuery(text, "MEMORY", []) for text in ("first", "second")]
    reads = {}
    ready = Barrier(2)

    def record(name):
        with admission.backend(write=False):
            reads[name] = (admission._operation.get().token, get_ident())

    def seed(tq, ctx, **kwargs):
        ready.wait(timeout=5)
        record(tq.text)
        return SeedResult(initial_candidates=[SeedHit(f"ctx://acct/{tq.text}", 1.0)])

    async def graph(**kwargs):
        record("graph")
        return []

    pipeline = RetrievalPipeline(
        planner=SimpleNamespace(plan=lambda *a, **kw: queries),
        seed_retriever=SimpleNamespace(embed_query=lambda text, **_: [1.0], search=seed),
        hierarchical_searcher=None,
        assembly=SimpleNamespace(assemble=lambda *a, **kw: []),
        config=RetrievalConfig(expand_hierarchy=False, enable_graph_expansion=True),
        graph_retriever=SimpleNamespace(search=graph),
        bind_joined_read=admission.bind_joined_read,
    )

    def search():
        with admission.scope(OperationKind.READ):
            token = admission._operation.get().token
            pipeline.run("first", RequestContext("acct", "u1", "a1", "s1", "t1"))
            assert reads.keys() == {"first", "second", "graph"}
            assert {value[0] for value in reads.values()} == {token}
            assert len({get_ident(), reads["first"][1], reads["second"][1]}) == 3
            assert (reads["graph"][1] != get_ident()) == running_loop

    async def search_in_loop():
        search()

    with patch.object(admission.store, "admit", wraps=admission.store.admit) as admit:
        if running_loop:
            asyncio.run(search_in_loop())
        else:
            search()
        admit.assert_called_once()


def test_working_set_summary_submission_fails_after_enqueue(admission, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from unittest.mock import Mock

    from core.models import RequestContext
    from server import memory_service

    queued = []

    def submit(*args, **kwargs):
        queued.append(workers.submit(*args, **kwargs))
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(memory_service, "_COMPOSE_SEARCH_POOL", SimpleNamespace(submit=submit))
    service = memory_service.MemoryService.__new__(memory_service.MemoryService)
    service._admission = admission
    service._cfg = SimpleNamespace(retrieval_decision_rerank_enabled=False, skill_sedimentation_enabled=False)
    api = SimpleNamespace(prepare_query_vector=lambda q, **_: None, search_memory=Mock())
    service.get_read_api = lambda: api
    with ThreadPoolExecutor(1) as workers:
        with admission.scope():
            service._search_working_set("query", RequestContext("acct", "u1", "a1", "s1", "t1"), fatal_errors=())
        assert queued[0].result(timeout=5) is None
    api.search_memory.assert_not_called()


def test_working_set_summary_and_nested_seeds_share_read_permit(admission):
    from threading import get_ident
    from types import SimpleNamespace
    from unittest.mock import patch

    from core.models import RequestContext, SeedResult, TypedQuery
    from retrieval.pipeline import RetrievalPipeline
    from server.memory_service import MemoryService

    threads = {}

    def seed(tq, ctx, **kwargs):
        with admission.backend(write=False):
            threads[tq.text] = get_ident()
            return SeedResult(initial_candidates=[])

    pipeline = RetrievalPipeline(
        planner=SimpleNamespace(plan=lambda *a, **kw: [
            TypedQuery(text, "MEMORY", ["session_summary"]) for text in ("first", "second")
        ]),
        seed_retriever=SimpleNamespace(embed_query=lambda text, **_: [1.0], search=seed),
        hierarchical_searcher=None,
        assembly=SimpleNamespace(assemble=lambda *a, **kw: []),
        bind_joined_read=admission.bind_joined_read,
    )

    def search_memory(query, ctx, categories=None, **kwargs):
        with admission.backend(write=False):
            if categories == ["session_summary"]:
                threads["summary"] = get_ident()
                return pipeline.run(query, ctx, categories=categories)
            threads["main"] = get_ident()
            return SimpleNamespace(hits=[])

    service = MemoryService.__new__(MemoryService)
    service._admission = admission
    service._cfg = SimpleNamespace(retrieval_decision_rerank_enabled=False, skill_sedimentation_enabled=False)
    service.get_read_api = lambda: SimpleNamespace(prepare_query_vector=lambda q, **_: None, search_memory=search_memory)
    with patch.object(admission.store, "admit", wraps=admission.store.admit) as admit:
        with admission.scope():
            service._search_working_set("query", RequestContext("acct", "u1", "a1", "s1", "t1"), fatal_errors=())
        assert threads["main"] == get_ident()
        assert threads["summary"] != threads["main"]
        assert all(threads[name] != threads["summary"] for name in ("first", "second"))
        admit.assert_called_once()
