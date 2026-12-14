"""Exercise the normal export route and source gate on real storage."""

import time
import uuid

import httpx
import pytest
from flask import Flask

from cli.commands.migration import MigrationClient, execute
from cli.main import build_parser
from core.errors import SourceContentPaused
from core.models import ContextNode, RequestContext, Role
from server.migration_api import create_migration_blueprint
from server.service_factory import close_service, create_service
from service.migration.engine import MigrationService
from service.migration.package import PackageError, open_package
from service.migration.records import node_object
from service.migration.storage import storage
from tests.integration.test_memory_migration import clean_isolated_databases, fixtures, new_config as new_storage, pytestmark


def new_config(backend, label):
    cfg = new_storage(backend, label)
    if backend == "agfs":
        with storage(cfg) as adapter:
            adapter._mkdir(cfg.agfs_mount_prefix)
    return cfg


def test_sql_export_reads_all_datasets_from_one_transaction(tmp_path, monkeypatch):
    import psycopg2

    from fs.sql_adapter.pool import PoolAdapterMixin
    from service.migration.executor import ExecutorStore
    from service.migration.snapshot import SourceSnapshot
    from service.migration.storage import SQLStorage

    cfg = new_config('sql', 'single-snapshot')
    data = fixtures()
    with storage(cfg) as adapter:
        for kind, records in data.items():
            adapter.restore(kind, records)

    read = SQLStorage.records
    committed = []

    def records(adapter, kind):
        yield from read(adapter, kind)
        if kind == 'nodes':
            # An independent SQL session is not coordinated by the app gate.
            from contextlib import closing

            with closing(psycopg2.connect(cfg.sql_connection_string)) as writer, writer, writer.cursor() as cur:
                account = data['archives'][0]['account_id']
                PoolAdapterMixin.bind_tenant(writer, account)
                cur.execute("UPDATE session_archives SET overview=%s", ('changed between datasets',))
                assert cur.rowcount == 1
                cur.execute("UPDATE relation_edges SET reason=%s", ('changed between datasets',))
                assert cur.rowcount == 1
            committed.append(True)

    monkeypatch.setattr(SQLStorage, 'records', records)
    gate = ExecutorStore.for_workspace(tmp_path / 'gate')
    snapshot = SourceSnapshot(gate, 'export')
    destination = tmp_path / 'snapshot.tar.gz'
    MigrationService(cfg, snapshot_scope=snapshot.scope).export(destination)
    assert committed == [True]
    with open_package(destination) as package:
        assert list(package.records('archives')) == data['archives']
        assert list(package.records('relations')) == data['relations']
    assert gate.status() is None


@pytest.mark.parametrize("backend", ["sql", "agfs"])
def test_online_export_uses_one_snapshot_and_keeps_service_available(backend, tmp_path, monkeypatch):
    cfg = new_config(backend, "online-export")
    cfg.role_control_enabled, cfg.root_api_key = True, uuid.uuid4().hex
    cfg.migration_workspace = str(tmp_path / "state")
    original = fixtures()["nodes"][0]
    original["metadata"] = {}
    with storage(cfg) as adapter:
        adapter.restore("nodes", [original])

    service = create_service(cfg)
    try:
        fs = service._get_context_fs()
        ctx = RequestContext("acme", "alice", "main", "session", "trace", Role.ROOT)
        later = node_object({**original, "content": "written after snapshot"})
        gate = service._migration_participant.store
        export = MigrationService.export
        phases = []

        def observe(engine, destination, progress):
            def check(**fields):
                phases.append(fields["phase"])
                if fields["phase"] == "snapshotting":
                    assert gate.status()["mode"] == "export"
                    assert fs.read_node(original["uri"], ctx).content == original["content"]
                    with pytest.raises(SourceContentPaused):
                        fs.write_node(later, ctx)
                elif fields["phase"] == "exporting":
                    assert gate.status() is None
                    fs.write_node(later, ctx)
                progress(**fields)
            return export(engine, destination, check)

        monkeypatch.setattr(MigrationService, "export", observe)
        app = Flask(__name__)
        app.register_blueprint(create_migration_blueprint(lambda: service))
        client = app.test_client()
        headers = {"X-API-Key": cfg.root_api_key}
        payload = {"kind": "export", "request_id": str(uuid.uuid4())}
        assert client.post("/api/v1/migration/jobs", json=payload).status_code == 401
        assert client.post("/api/v1/migration/jobs", headers=headers, json={**payload, "kind": "import"}).status_code == 400
        accepted = client.post("/api/v1/migration/jobs", headers=headers, json=payload)
        assert accepted.status_code == 202, accepted.json
        task_url = f"/api/v1/migration/jobs/{accepted.json['job_id']}"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = client.get(task_url, headers=headers).json
            if state["status"] != "running":
                break
            time.sleep(.05)
        assert state["status"] == "succeeded", state
        assert phases.index("snapshotting") < phases.index("exporting")

        path = tmp_path / "export.tar.gz"
        args = build_parser().parse_args(["migration", "status", payload["request_id"], "--output", str(path)])
        with httpx.Client(base_url="http://test/api/v1/migration/", headers=headers,
                          transport=httpx.WSGITransport(app=app)) as http:
            assert execute(args, MigrationClient(http))["status"] == "succeeded"
        with open_package(path) as saved:
            assert [item["content"] for item in saved.records("nodes")] == [original["content"]]
        assert fs.read_node(original["uri"], ctx).content == later.content
    finally:
        close_service(service)


def test_online_agfs_export_rejects_pending_content_events(tmp_path):
    from server.agent_memory import trace_memory_event
    from service.migration.instance import InstanceMigration

    cfg = new_config('agfs', 'export-pending-content')
    cfg.migration_workspace = str(tmp_path / 'state')
    ctx = RequestContext('acme', 'alice', 'main', 'session', 'trace', Role.ROOT)
    event = trace_memory_event('ctx://acme/traces/session/turns/trace', ctx)
    service = create_service(cfg)
    try:
        fs = service._get_context_fs()
        service._get_outbox_store(fs).register_once(event, ctx)
        migration = InstanceMigration(service)
        destination = tmp_path / 'export.tar.gz'
        with pytest.raises(PackageError, match='unfinished business operation in AGFS outbox'):
            migration.export(destination, task=str(uuid.uuid4()))
        assert not destination.exists()
        assert migration.gate.status() is None
        with service._admission.content_scope():
            pass
    finally:
        close_service(service)


@pytest.mark.parametrize('backend', ['sql', 'agfs'])
@pytest.mark.parametrize('extensions', [
    {'memory_agent_turn_pending': True},
    {'memory_extraction_recovery': {'version': 1, 'batch': {'retry_task': {'status': 'needs_confirmation'}}}},
])
def test_online_snapshot_rejects_pending_session_extraction(tmp_path, monkeypatch, backend, extensions):
    import json
    from dataclasses import replace
    from server.memory_service import MemoryService
    from service.migration.instance import InstanceMigration

    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', lambda service: None)
    cfg = new_config(backend, 'pending-session')
    cfg.migration_workspace = str(tmp_path / 'state')
    ctx = RequestContext('acme', 'alice', 'main', 'session', 'trace', Role.ROOT)
    node = ContextNode(uri='ctx://acme/sessions/session/state.json', context_type='SESSION', category='state',
                       level=2, owner_space='session:session', abstract='', overview='',
                       content=json.dumps({'runtime_extensions': extensions}))
    service = create_service(cfg)
    try:
        fs = service._get_context_fs()
        fs.write_node(node, ctx)
        migration = InstanceMigration(service)
        destination = tmp_path / 'export.tar.gz'
        with pytest.raises(PackageError, match='unfinished session extraction'):
            migration.export(destination, task=str(uuid.uuid4()))
        assert not destination.exists() and migration.gate.status() is None
        fs.write_node(replace(node, content='{}'), ctx)
        migration.export(destination, task=str(uuid.uuid4()))
        with open_package(destination) as package:
            assert not list(package.records('nodes'))
    finally:
        close_service(service)


def test_online_agfs_export_waits_for_session_state_publication(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from server.memory_service import MemoryService
    from service.migration.instance import InstanceMigration

    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', lambda service: None)
    cfg = new_config('agfs', 'concurrent-session')
    cfg.migration_workspace = str(tmp_path / 'workspace')
    ctx = RequestContext('acme', 'alice', 'main', 'session', 'trace', Role.ROOT)
    node = ContextNode(uri='ctx://acme/sessions/session/state.json', context_type='RESOURCE',
                       category='state', level=0, owner_space='session:session', abstract='',
                       overview='', content='{}', metadata={'owner_user_id': 'alice', 'owner_agent_id': 'main'})
    service = create_service(cfg)
    partial, finish, waiting = Event(), Event(), Event()
    try:
        fs = service._get_context_fs()
        original_write = fs._client.write
        migration = InstanceMigration(service)
        original_wait = migration.gate.wait_drained
        destination = tmp_path / 'export.tar.gz'

        def hold_write(path, data, **kwargs):
            result = original_write(path, data, **kwargs)
            if path.endswith('/state.json/content.md'):
                partial.set()
                assert finish.wait(15)
            return result

        def wait_drained(task, timeout):
            try:
                original_wait(task, 0)
            except TimeoutError:
                waiting.set()
                original_wait(task, timeout)

        monkeypatch.setattr(fs._client, 'write', hold_write)
        monkeypatch.setattr(migration.gate, 'wait_drained', wait_drained)
        with ThreadPoolExecutor(max_workers=2) as workers:
            writer = workers.submit(fs.write_node, node, ctx)
            try:
                assert partial.wait(5)
                export = workers.submit(migration.export, destination, task=str(uuid.uuid4()))
                assert waiting.wait(5), export.exception(timeout=5) if export.done() else 'export did not reach drain'
                assert not destination.exists()
                with pytest.raises(SourceContentPaused):
                    fs.write_node(node, ctx)
            finally:
                finish.set()
            writer.result(timeout=5)
            export.result(timeout=15)
        with open_package(destination) as package:
            assert not list(package.records('nodes'))
        assert migration.gate.status() is None
    finally:
        close_service(service)


def test_online_export_accepts_a_resource_lock_during_marker_publication(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from fs.agfs_adapter.agfs_context_fs import RESOURCE_LOCK_MARKER, resource_lock_temporary_marker
    from server.memory_service import MemoryService
    from service.migration.instance import InstanceMigration

    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', lambda service: None)
    cfg = new_config('agfs', 'lock-marker-publication')
    cfg.migration_workspace = str(tmp_path / 'workspace')
    svc = create_service(cfg)
    try:
        fs = svc._get_context_fs()
        ctx = RequestContext('acme', 'alice', 'main', 's', 'trace', Role.ROOT)
        published, resume = Event(), Event()
        move = fs._client.mv

        def held_move(src, dst, **kwargs):
            directory, name = src.rsplit('/', 1)
            owner_token = directory.rsplit('-', 1)[-1]
            if name == resource_lock_temporary_marker(owner_token) and dst == f'{directory}/{RESOURCE_LOCK_MARKER}':
                published.set()
                assert resume.wait(15)
            return move(src, dst, **kwargs)

        monkeypatch.setattr(fs._client, 'mv', held_move)

        def write():
            with fs.memory_identity_lock('ctx://acme/users/alice/memories/preferences/', ctx):
                pass

        with ThreadPoolExecutor(max_workers=1) as workers:
            writer = workers.submit(write)
            try:
                assert published.wait(5), writer.exception() if writer.done() else None
                migration = InstanceMigration(svc)
                destination = tmp_path / 'export.tar.gz'
                migration.export(destination, task=str(uuid.uuid4()))
                with open_package(destination) as package:
                    assert not list(package.records('nodes'))
            finally:
                resume.set()
            writer.result(timeout=5)
    finally:
        close_service(svc)


def test_online_export_includes_agfs_node_with_a_lock_shaped_name(tmp_path):
    from service.migration.executor import ExecutorStore
    from service.migration.snapshot import SourceSnapshot

    cfg = new_config('agfs', 'lock-shaped-node')
    original = fixtures()['nodes'][0]
    category = '.record.resource-mutation-lock'
    node = {**original, 'category': category, 'metadata': {},
            'uri': 'ctx://acme/users/alice/memories/' + category + '/record'}
    with storage(cfg) as adapter:
        adapter.restore('nodes', [node])
    gate = ExecutorStore.for_workspace(tmp_path / 'gate')
    package_path = tmp_path / 'snapshot.tar.gz'
    MigrationService(cfg, snapshot_scope=SourceSnapshot(gate, 'export').scope).export(package_path)
    with open_package(package_path) as package:
        assert [record['uri'] for record in package.records('nodes')] == [node['uri']]


@pytest.mark.parametrize('method', ['write_node', 'write_node_with_outbox'])
def test_review_sql_conflict_and_snapshot_read(tmp_path, monkeypatch, method):
    from dataclasses import replace

    from core.errors import ConcurrentModificationError
    from core.models import RequestContext, Role
    from server.memory_service import MemoryService
    from server.service_factory import close_service, create_service
    from service.migration.instance import InstanceMigration
    from service.migration.snapshot import SourceSnapshot
    from tests.unit.commit.test_memory_identity import memory

    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', lambda self: None)
    cfg = new_config('sql', 'review-conflict')
    cfg.migration_workspace = str(tmp_path / 'control')
    service = create_service(cfg)
    try:
        ctx = RequestContext('acme', 'alice', '', 'review', 'review', Role.ROOT)
        written = service.get_write_api().write_memory(
            replace(memory('editor', category='preference', content='Use editor.'), provenance_ids=[]), ctx)
        fs = service._get_context_fs()
        current = fs.read_node(written['target_uri'], ctx)
        stale = replace(current, content='must not persist', metadata={**current.metadata, '_expected_version': current.metadata['version'] + 1})
        with service._admission.scope(write=True):
            token = service._admission._operation.get().token
            with pytest.raises(ConcurrentModificationError):
                getattr(fs, method)(stale, ctx)
        assert fs.read_node(current.uri, ctx).content == 'Use editor.'
        gate = service._admission.store
        with gate._transaction() as db:
            assert db.execute('SELECT 1 FROM operations WHERE token=?', (token,)).fetchone() is None
        with SourceSnapshot(gate, 'snapshot-read', timeout=2).scope():
            assert service._get_context_fs().read_node(current.uri, ctx).content == 'Use editor.'
            assert service.get_read_api().read_memory(current.uri, ctx).content_excerpt == 'Use editor.'
        result = InstanceMigration(service).export(tmp_path / 'export.tar.gz', task='export-after-conflict')
        assert result['data']['nodes']['count'] >= 1
    finally:
        close_service(service)


@pytest.mark.parametrize('method', ['delete_node', 'archive_node', 'move_node'])
def test_missing_sql_node_does_not_block_snapshot(tmp_path, monkeypatch, method):
    from core.errors import AccessDeniedError, NodeNotFoundError
    from core.models import RequestContext, Role
    from server.memory_service import MemoryService
    from server.service_factory import close_service, create_service
    from service.migration.instance import InstanceMigration

    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', lambda self: None)
    cfg = new_config('sql', 'missing-node')
    cfg.migration_workspace = str(tmp_path / 'control')
    service = create_service(cfg)
    try:
        ctx = RequestContext('acme', 'alice', '', 's', 'review', Role.ROOT)
        fs = service._get_context_fs()
        uri = 'ctx://acme/sessions/s/stage_results/' + 'a' * 64
        args = (uri, uri[:-64] + 'b' * 64, ctx) if method == 'move_node' else (uri, ctx)
        with service._admission.scope(write=True):
            token = service._admission._operation.get().token
            with pytest.raises(NodeNotFoundError):
                getattr(fs, method)(*args)
        with service._admission.store._transaction() as db:
            assert db.execute('SELECT 1 FROM operations WHERE token=?', (token,)).fetchone() is None
        invalid_args = (uri, 'invalid', ctx) if method == 'move_node' else ('invalid', ctx)
        with pytest.raises(AccessDeniedError):
            getattr(fs, method)(*invalid_args)
        InstanceMigration(service, timeout=2).export(tmp_path / 'snapshot.tar.gz', task='after-missing')
    finally:
        close_service(service)


@pytest.mark.parametrize('operation', ['query', 'fetch', 'lock'])
def test_sql_snapshot_deadline_closes_connection_and_reopens_gate(tmp_path, monkeypatch, operation):
    import time

    import psycopg2

    from service.migration.executor import ExecutorStore as MaintenanceStore
    from service.migration.snapshot import SourceSnapshot
    from service.migration.storage import SQLStorage

    cfg = new_config('sql', 'deadline')
    with storage(cfg) as initialized:
        initialized.conn.commit()
    cfg.sql_dialect = 'auto'
    gate = MaintenanceStore(tmp_path / 'deadline.db', 'instance')
    connections = []
    original_connect = psycopg2.connect
    def connect(*args, **kwargs):
        conn = original_connect(*args, **kwargs)
        connections.append(conn)
        return conn
    monkeypatch.setattr(psycopg2, 'connect', connect)
    blocker = psycopg2.connect(cfg.sql_connection_string)
    try:
        if operation == 'lock':
            with blocker.cursor() as cur:
                cur.execute('LOCK TABLE context_nodes IN ACCESS EXCLUSIVE MODE')
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            with SourceSnapshot(gate, 'snapshot', timeout=1).scope():
                adapter = SQLStorage(cfg)
                try:
                    if operation == 'query':
                        with adapter.conn.cursor() as cur:
                            cur.execute('SELECT pg_sleep(5)')
                    elif operation == 'fetch':
                        with adapter.conn.cursor(name='slow') as cur:
                            cur.itersize = 1
                            cur.execute('SELECT pg_sleep(CASE WHEN i=1 THEN 0 ELSE 5 END) FROM generate_series(1,2) i')
                            rows = iter(cur)
                            next(rows)
                            next(rows)
                    else:
                        list(adapter._rows('context_nodes', ['uri']))
                finally:
                    adapter.close()
        assert time.monotonic() - started < 3
        assert gate.status() is None
        assert all(conn.closed for conn in connections if conn is not blocker)
    finally:
        blocker.rollback()
        blocker.close()


def test_agfs_conflict_and_control_reads_with_full_admission(tmp_path, monkeypatch):
    from dataclasses import replace

    import server.app as app_module
    from core.errors import ConcurrentModificationError, NodeNotFoundError
    from core.models import ContextNode, RequestContext, Role
    from server.memory_service import MemoryService
    from server.service_factory import close_service, create_service

    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', lambda self: None)
    cfg = new_config('agfs', 'review-maintenance')
    cfg.migration_workspace = str(tmp_path / 'control')
    cfg.role_control_enabled = True
    cfg.root_api_key = 'migration-test-root'
    service = create_service(cfg)
    gate = service._admission.store
    ctx = RequestContext(account_id='acme', user_id='alice', agent_id='agent',
                         session_id='s', trace_id='t', role=Role.ROOT)
    node = ContextNode(uri='ctx://acme/users/alice/memories/preferences/editor',
                       context_type='MEMORY', category='preferences', level=2, owner_space='user:alice',
                       abstract='original', overview='original', content='original', metadata={'version': 2})
    try:
        fs = service._get_context_fs()
        fs.write_node(node, ctx)
        with pytest.raises(ConcurrentModificationError):
            fs.write_node(replace(node, metadata={'_expected_version': 1}), ctx)
        fs.write_node(replace(node, metadata={'_expected_version': 2}), ctx)
        with pytest.raises(ConcurrentModificationError):
            fs.write_node(replace(node, metadata={'_expected_version': 0}), ctx)
        with pytest.raises(NodeNotFoundError):
            fs.move_node(node.uri + '-missing', node.uri + '-other', ctx)
        with pytest.raises(NodeNotFoundError):
            fs.delete_node(node.uri + '-missing', ctx)
        archives = service._get_archive_store()
        archive = fixtures()["archives"][0]
        with storage(cfg) as adapter:
            adapter.restore("archives", [archive])
        gate.enter('warm-archive', mode='export')
        try:
            gate.wait_drained('warm-archive', 2)
            assert service._get_archive_store() is archives
            archive_ctx = replace(ctx, agent_id=archive["owner_agent_id"])
            assert archives.read_archive_by_id(archive["archive_id"], archive_ctx) is not None
            assert fs.find_dreaming_archive_uri(archive["archive_id"], archive_ctx)
            assert fs.resolve_dreaming_relation_target(node.uri, ctx, None) == node.uri
        finally:
            gate.reopen('warm-archive')
        service.get_key_manager().create_account('acme', 'alice')
        monkeypatch.setattr(app_module, '_service', service)
        gate.enter('control-test', mode='import')
        gate.wait_drained('control-test', 2)

        gate.wait_drained('control-test', 5)
        client = app_module.app.test_client()
        headers = {'X-API-Key': cfg.root_api_key, 'X-Account-ID': 'acme', 'X-User-ID': 'alice'}
        response = client.get('/api/v1/admin/accounts', headers=headers)
        assert response.status_code == 200, response.json
        assert client.get('/api/v1/admin/accounts/acme/roles', headers=headers).status_code == 200
        assert client.get('/api/v1/admin/accounts', headers={'X-API-Key': 'invalid'}).status_code == 401
    finally:
        if gate.status() is not None:

            gate.request_refresh('control-test')
            gate.wait_drained('control-test', 5)
            gate.reopen('control-test')
        close_service(service)


def test_dreaming_search_remains_available_during_export(tmp_path, monkeypatch):
    from dataclasses import replace
    from core.models import RequestContext, Role
    from server.service_factory import close_service, create_service
    from service.migration.instance import InstanceMigration
    from tests.unit.commit.test_memory_identity import memory

    monkeypatch.setenv('OGMEM_DREAMING_ENABLED', 'true')
    cfg = new_config('agfs', 'dreaming-snapshot')
    cfg.account_id, cfg.user_id = 'acme', 'alice'
    cfg.retrieval_mode = 'vector_free'
    cfg.retrieval_agfs_fts_enabled = False
    cfg.migration_workspace = str(tmp_path / 'control')
    service = create_service(cfg)
    gate = InstanceMigration(service).gate
    ctx = RequestContext('acme', 'alice', '', 'session', 'migration-test', Role.ROOT)
    try:
        uri = service.get_write_api().write_memory(replace(
            memory('editor', category='preference', content='salamander migration preference'),
            provenance_ids=[]), ctx)['target_uri']
        def search():
            assert uri in [hit.uri for hit in service.get_read_api().search_memory('salamander', ctx, top_k=5).hits]
        def hits():
            return service._dreaming_access.get_stats(uri, ctx)['hit_count_30d']
        search()
        before = hits()
        assert before > 0
        gate.enter('snapshot', mode='export')
        try:
            search()
            assert hits() == before
        finally:
            gate.reopen('snapshot')
        search()
        assert hits() == before + 1
    finally:
        close_service(service)


def _folder_model():
    from tests.fast_summary_llm import FastSummaryLLM

    class FolderModel(FastSummaryLLM):
        def complete_with_tools(self, *args, **kwargs):
            summary = super().complete_with_tools(*args, **kwargs)
            entity = {"object_name": "Blue Folder", "routing_key": "blue-folder",
                      "abstract": "Blue folder", "overview": "The blue folder",
                      "content": "# Blue Folder\n\n## Identity\n- Remember the blue folder.",
                      "confidence": 0.95, "scope_ref": ""}
            return [{"tool": "extract_entity", "input": entity}, *summary]

    return FolderModel()


@pytest.mark.parametrize("backend", ["agfs", "sql"])
def test_snapshot_rejected_write_can_retry_same_request(tmp_path, monkeypatch, backend):
    import server.app as http
    from core.models import RequestContext, Role
    from server.service_factory import close_service, create_service
    from service.migration.instance import InstanceMigration
    from service.migration.snapshot import SourceSnapshot

    cfg = new_config(backend, "snapshot-write")
    cfg.mcp_enable_write_tools = True
    cfg.mcp_default_toolset = "all"
    cfg.index_workers = 1
    cfg.migration_workspace = str(tmp_path / "gate")
    cfg.account_id, cfg.user_id = "acme", "alice"
    service = create_service(cfg)
    try:
        monkeypatch.setattr(service, "_llm", _folder_model())
        ctx = RequestContext("acme", "alice", "main", "session", "test", Role.ROOT)
        monkeypatch.setattr(http, "_service", service)
        monkeypatch.setattr(http, "_build_authenticated_context", lambda params: ctx)
        client = http.app.test_client()
        request_id = str(uuid.uuid4())
        payload = {"force_extract": True, "wait": True, "text": "Remember the blue folder",
                   "session_id": "session", "client_request_id": request_id}
        with SourceSnapshot(InstanceMigration(service).gate, "export", timeout=20).scope():
            response = client.post("/api/v1/memories/write", json=payload)
            assert response.status_code == 503
            assert response.headers["Retry-After"] == "5"
            assert response.json["accepted"] is False
            assert response.json["retryable"] is True
            detail = response.json["error_detail"]
            assert detail["code"] == "MIGRATION_MAINTENANCE"
            assert detail["request_id"] == request_id
            assert detail["retry_action"] == "retry_same_request"
            assert detail["component"] == "migration"

        retry = client.post("/api/v1/memories/write", json=payload)
        assert retry.status_code == 200
        receipt = retry.json
        assert receipt["accepted"] is True
        deadline = time.monotonic() + 10
        while receipt["request_status"] == "PROJECTING" and time.monotonic() < deadline:
            time.sleep(.05)
            status = client.get(f"/api/v1/sessions/{ctx.session_id}/write-requests/{request_id}")
            assert status.status_code == 200
            receipt = status.json
        assert receipt["request_status"] == "SUCCEEDED", receipt
        with storage(cfg) as adapter:
            entities = [node for node in adapter.records("nodes") if node["category"] == "entity"]
        assert len(entities) == 1
        assert "Remember the blue folder." in entities[0]["content"]
    finally:
        close_service(service)
