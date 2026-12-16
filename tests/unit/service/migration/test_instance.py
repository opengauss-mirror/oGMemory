"""Registered-service migration with real Chroma and local AGFS byte transport."""
import json

import pytest

from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService
from server.service_factory import close_service, create_service
from service.migration.instance import InstanceMigration
from service.migration.rebuild import Rebuilder
from service.migration.storage import AGFSStorage
from tests.unit.service.migration.test_merge_recovery import package
from tests.unit.service.migration.test_tree_backup import LocalClient


@pytest.fixture
def instance(tmp_path, monkeypatch):
    pytest.importorskip('chromadb')
    client = LocalClient(tmp_path / 'files')
    client.path('/local/accounts').mkdir(parents=True)
    monkeypatch.setattr('pyagfs.AGFSClient', lambda **kw: client)
    monkeypatch.setattr('server.memory_service.AGFSClient', lambda **kw: client)

    class LocalSnapshotReader:
        def __init__(self, _config, _reader_path):
            pass

        def call(self, method, *args, **kwargs):
            return getattr(client, method)(*args, **kwargs)

        def close(self):
            pass

    # The byte fixture is local to this process; native/HTTP integration
    # tests cover the real spawned snapshot transport.
    monkeypatch.setattr('service.migration.agfs_snapshot.AGFSSnapshotReader', LocalSnapshotReader)
    monkeypatch.setattr(MemoryService, 'start_extraction_recovery', lambda s: None)
    cfg = OgMemConfig(storage_backend='agfs', agfs_mount_prefix='/local', provider='mock',
                     skill_sedimentation_enabled=False, vector_db_type='chroma', opengauss_dimension=3,
                     chroma_persist_directory=str(tmp_path / 'chroma'), migration_workspace=str(tmp_path / 'control'))
    service = create_service(cfg)
    # Populate the process's native client before migration opens another one.
    assert service._get_shared_vector_index().count() == 0
    yield service, InstanceMigration(service, timeout=2), client
    if service._admission.store.status() is None:
        close_service(service)
    else:
        # Test fixtures may deliberately leave an uncertain migration operation.
        service._migration_participant.close()
        service.shutdown()


def test_registered_instance_merges_reopens_and_skips_repeat(instance, tmp_path):
    service, migration, client = instance
    source = package(tmp_path)
    assert migration.preview(source)['counts']['new'] == 2
    result = migration.merge(source, task='first')
    assert result['phase'] == 'succeeded'
    assert service._admission.store.status() is None
    assert service._get_shared_vector_index().count() == 4
    assert migration.preview(source)['counts']['unchanged'] == 2
    before = list(AGFSStorage(service._cfg, client).records('nodes'))
    repeated = migration.merge(source, task='second')
    assert repeated['phase'] == 'succeeded'
    assert service._get_shared_vector_index().count() == 4
    assert list(AGFSStorage(service._cfg, client).records('nodes')) == before


def test_registered_import_uses_instance_timeout_for_participant_drain(instance, tmp_path, monkeypatch):
    _, migration, _ = instance
    timeouts = []
    wait_drained = migration.gate.wait_drained

    def record_wait(task, timeout):
        timeouts.append(timeout)
        return wait_drained(task, timeout)

    monkeypatch.setattr(migration.gate, 'wait_drained', record_wait)
    assert migration.merge(package(tmp_path), task='configured-timeout')['phase'] == 'succeeded'
    assert timeouts[0] == migration.timeout
    assert all(0 <= timeout <= migration.timeout for timeout in timeouts)


def test_replay_preview_counts_relations_using_receipted_endpoints(instance, tmp_path):
    from tests.migration_support import write_described_package
    from tests.unit.service.migration.test_engine import node

    _, migration, _ = instance
    topic = node()
    event = dict(topic, uri='ctx://acme/users/alice/memories/events/meeting', category='event')
    edge = dict(from_uri=topic['uri'], to_uri=event['uri'], target_created_at=event['created_at'],
                relation_type='related_to', weight=1., reason='evidence')
    for task in ('seed', 'append'):
        source = tmp_path / f'{task}.tgz'
        records = {'nodes': [dict(event, content=task), topic], 'archives': [],
                   'relations': [edge] if task == 'append' else []}
        write_described_package(source, records, source_backend='agfs', source_version='test')
        assert migration.merge(source, task=task)['phase'] == 'succeeded'
    assert migration.preview(source)['counts'] == {'new': 0, 'unchanged': 3, 'conflicts': 0}
    result = migration.merge(source, task='repeat')
    assert json.loads(result['result'])['changes'] == {'inserted': 0, 'merged': 0, 'skipped': 3}


def test_combining_receipted_nodes_previews_new_evidence(instance, tmp_path):
    from core.provenance_resolver import ProvenanceResolver
    from tests.migration_support import write_described_package
    from tests.unit.service.migration.test_engine import node

    _, migration, _ = instance
    topic = node()
    event = dict(node(), category='event', uri='ctx://acme/users/alice/memories/events/meeting')
    topic['metadata']['provenance_ids'] = [ProvenanceResolver.build_id('memory', event['uri'])]
    later = dict(event, content='Later meeting')
    for task, nodes in [('seed', [event, topic]), ('append', [later]), ('combined', [later, topic])]:
        source = tmp_path / f'{task}.tgz'
        write_described_package(source, {'nodes': nodes, 'relations': [], 'archives': []},
                                source_backend='agfs', source_version='test')
        if task == 'combined':
            assert migration.preview(source)['counts'] == {'new': 0, 'unchanged': 1, 'conflicts': 1}
        outcome = migration.merge(source, task=task)
    assert json.loads(outcome['result'])['changes'] == {'inserted': 0, 'merged': 1, 'skipped': 1}
    assert migration.preview(source)['counts'] == {'new': 0, 'unchanged': 2, 'conflicts': 0}


def test_registered_instance_restores_after_verification_failure(instance, tmp_path, monkeypatch):
    service, migration, client = instance
    source = package(tmp_path)
    migration.merge(source, task='seed')
    before = {r.id: r for r in service._get_shared_vector_index().iter_records()}
    original = list(AGFSStorage(service._cfg, client).records('nodes'))
    def reject(*args):
        raise ValueError('injected verification failure')
    monkeypatch.setattr(Rebuilder, 'verify', reject)
    with pytest.raises(ValueError, match='injected'):
        migration.merge(source, task='rollback')
    assert service._admission.store.outcome('rollback')['phase'] == 'restored'
    assert {r.id: r for r in service._get_shared_vector_index().iter_records()} == before
    assert list(AGFSStorage(service._cfg, client).records('nodes')) == original
    assert any(json.loads(path.read_text())['components']['vectors']['records'] == 4
               for path in (migration.workspace / 'backups').glob('*/manifest.json'))


def test_attachment_directory_sync_failure_rolls_back_import(instance, tmp_path, monkeypatch):
    import hashlib

    from tests.migration_support import write_described_package
    from tests.unit.service.migration.test_engine import node

    service, migration, client = instance
    assets = tmp_path / 'assets'
    assets.mkdir()
    migration.asset_root = assets
    blob = tmp_path / 'source-blob'
    blob.write_bytes(b'durable attachment')
    digest = hashlib.sha256(blob.read_bytes()).hexdigest()
    uploaded = blob.rename(tmp_path / digest)
    record = node()
    record['metadata']['source_path'] = f'ogmem-blob://{digest}'
    source = tmp_path / 'attached.tar.gz'
    write_described_package(source, {'nodes': [record], 'archives': [], 'relations': []},
                            source_backend='agfs', source_version='test', blobs=[uploaded])

    def fail_sync(path):
        assert (path / digest).read_bytes() == b'durable attachment'
        raise OSError('attachment directory sync failed')

    monkeypatch.setattr('service.migration.assets.sync_directory_and_parent', fail_sync)
    with pytest.raises(OSError, match='attachment directory sync failed'):
        migration.merge(source, task='attachment-sync')
    assert migration.gate.outcome('attachment-sync')['phase'] == 'restored'
    assert migration.gate.status() is None
    assert list(assets.iterdir()) == []
    assert list(AGFSStorage(service._cfg, client).records('nodes')) == []


def test_interrupted_import_restores_on_explicit_recovery(instance, tmp_path, monkeypatch):
    service, migration, client = instance
    source = package(tmp_path)
    original_verify = Rebuilder.verify
    def interrupt(*args):
        raise KeyboardInterrupt()
    monkeypatch.setattr(Rebuilder, 'verify', interrupt)
    with pytest.raises(KeyboardInterrupt):
        migration.merge(source, task='interrupted')
    assert service._admission.store.outcome('interrupted')['phase'] == 'modifying'
    monkeypatch.setattr(Rebuilder, 'verify', original_verify)
    source.unlink()
    manifest = next((migration.workspace / 'backups').glob('*/manifest.json'))
    saved = manifest.read_bytes()
    manifest.write_bytes(b'{}')
    from service.migration.package import PackageError
    with pytest.raises(PackageError, match='manifest checksum mismatch'):
        migration.recover(task='interrupted')
    assert migration.gate.status()['id'] == 'interrupted'
    manifest.write_bytes(saved)
    from contextlib import contextmanager

    gate = migration.gate
    execution_lock, outcome = gate.execution_lock, gate.outcome
    locked = False

    @contextmanager
    def tracked_lock():
        nonlocal locked
        with execution_lock():
            locked = True
            try:
                yield
            finally:
                locked = False

    def locked_outcome(task):
        assert locked, 'recovery read its binding before acquiring the execution lock'
        return outcome(task)

    with monkeypatch.context() as tracking:
        tracking.setattr(gate, 'execution_lock', tracked_lock)
        tracking.setattr(gate, 'outcome', locked_outcome)
        assert migration.recover(task='interrupted')['phase'] == 'restored'
    assert list(AGFSStorage(service._cfg, client).records('nodes')) == []
    assert service._get_shared_vector_index().count() == 0


def test_unknown_vector_write_completion_never_starts_rollback(instance, tmp_path, monkeypatch):
    from providers.vector_index.chroma_index import ChromaVectorIndex
    service, migration, client = instance
    migration.timeout = .1
    def timeout(*args):
        raise TimeoutError('write completion unknown')
    monkeypatch.setattr(ChromaVectorIndex, 'upsert', timeout)
    with pytest.raises(TimeoutError):
        migration.merge(package(tmp_path), task='unknown')
    assert service._admission.store.outcome('unknown')['phase'] == 'modifying'
    with service._admission.store._transaction() as db:
        assert db.execute('SELECT count(*) FROM operations').fetchone()[0] >= 1
    # Clearing canonical data would be unsafe while the mutation is unresolved.
    assert len(list(AGFSStorage(service._cfg, client).records('nodes'))) == 2


def test_missing_target_vector_rejects_before_backup_or_business_write(instance, tmp_path, monkeypatch):
    from service.migration.package import PackageError

    service, migration, client = instance
    source = package(tmp_path)
    migration.merge(source, task='seed')
    vector = service._get_shared_vector_index()
    vector.delete([next(iter(vector.iter_records())).id])
    before = list(AGFSStorage(service._cfg, client).records('nodes'))
    with pytest.raises(PackageError, match='repair the target index'):
        migration.preview(source)
    monkeypatch.setattr('service.migration.instance.backup_components',
                        lambda *a, **kw: pytest.fail('incomplete target must reject before backup'))
    with pytest.raises(PackageError, match='repair the target index'):
        migration.merge(source, task='missing-index')
    state = service._admission.store.outcome('missing-index')
    assert state['phase'] == 'unchanged'
    assert service._admission.store.status() is None
    assert service._get_shared_vector_index().count() == 3
    assert list(AGFSStorage(service._cfg, client).records('nodes')) == before


def test_initialized_content_reader_remains_available_during_export(instance):
    service, migration, client = instance
    fs = service._get_context_fs()
    with migration.gate.execution_lock():
        migration.gate.enter('read-during-export', mode='export')
        try:
            with service._admission.scope():
                assert service._get_context_fs() is fs
        finally:
            migration.gate.reopen('read-during-export')


def test_unfinished_close_blocks_refresh_across_recovery_controllers(instance, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import SimpleNamespace

    from service.migration.maintenance import MaintenanceError

    service, migration, _ = instance
    observer = create_service(service._cfg)
    retry = InstanceMigration(observer, timeout=2)
    source = package(tmp_path)
    task = 'close-failed'
    release = Event()
    waiting = Event()
    resources = []
    original_verify = Rebuilder.verify

    def verify(indexes, inv):
        original_verify(indexes, inv)
        # The SQL-backed lexical provider reports close timeouts as False.
        indexes.lexical = SimpleNamespace(close=release.is_set)
        resources.append((indexes, indexes.lexical))

    monkeypatch.setattr(Rebuilder, 'verify', verify)
    try:
        with pytest.raises(MaintenanceError, match='lexical has not finished closing'):
            migration.merge(source, task=task)
        indexes, lexical = resources[0]
        assert indexes.lexical is lexical
        assert retry.gate.outcome(task)['phase'] == 'succeeded'
        assert retry.gate.status(task)['phase'] == 'drain'
        with pytest.raises(MaintenanceError):
            with observer._admission.scope():
                pytest.fail('business read admitted before release')

        source.unlink()
        retry.timeout = 0.05
        with pytest.raises(TimeoutError, match='lexical has not finished closing'):
            retry.recover(task=task)
        assert retry.gate.status(task)['phase'] == 'drain'
        retry.timeout = 2
        wait_drained = retry.gate.wait_drained
        def wait(task_id, timeout):
            waiting.set()
            return wait_drained(task_id, timeout)
        monkeypatch.setattr(retry.gate, 'wait_drained', wait)
        with ThreadPoolExecutor(max_workers=1) as worker:
            recovery = worker.submit(retry.recover, task=task)
            try:
                assert waiting.wait(2)
                assert retry.gate.status(task)['phase'] == 'drain'
                assert not recovery.done()
            finally:
                release.set()
            assert recovery.result(timeout=5)['phase'] == 'succeeded'
        assert indexes.lexical is None and indexes.vector is None
        assert retry.gate.status() is None
        assert observer._get_shared_vector_index().count() == 4
    finally:
        release.set()
        if retry.gate.status() is not None:
            retry.recover(task=task)
        close_service(observer)


@pytest.mark.parametrize('field,value', [('uri', 'ctx://another/users/bob/private'), ('level', 99)])
def test_wrong_projection_identity_rejected_at_equal_count(instance, tmp_path, monkeypatch, field, value):
    from dataclasses import replace
    from service.migration.package import PackageError

    service, migration, _ = instance
    source = package(tmp_path)
    migration.merge(source, task='seed')
    index = service._get_shared_vector_index()
    read = index.get_record
    monkeypatch.setattr(index, 'get_record', lambda *a, **kw: replace(read(*a, **kw), **{field: value}))
    with pytest.raises(PackageError, match='differs from canonical data'):
        migration.preview(source)


@pytest.mark.parametrize('scope', ['workspace_parent', 'workspace_child', 'chroma', ' ChRoMa '])
def test_target_operations_reject_overlapping_attachment_scope(instance, tmp_path, scope):
    from service.migration.package import PackageError

    _, migration, _ = instance
    if scope == 'workspace_parent':
        migration.asset_root = migration.workspace.parent
    elif scope == 'workspace_child':
        migration.asset_root = migration.workspace / 'jobs'
    else:
        migration.cfg.vector_db_type = scope
        migration.cfg.chroma_persist_directory = str(tmp_path / 'state' / 'chroma')
        migration.asset_root = tmp_path / 'state'

    source = tmp_path / 'unopened.tar.gz'
    for operation in (migration.preview, lambda path: migration.merge(path, task='import'),
                      lambda path: migration.recover(task='import')):
        with pytest.raises(PackageError, match='attachment.*overlap'):
            operation(source)
    assert migration.gate.status() is None


def test_preflight_checks_the_registered_lexical_sql_connection(instance, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from core.lexical import LexicalSQLResources
    from service.migration.package import PackageError

    service, migration, _ = instance
    source = package(tmp_path)
    service._cfg.retrieval_lexical_provider = 'opengauss_native'
    declared = LexicalSQLResources('lexical-connection', ('lexical_rows',), ('lexical_generation',))
    lexical = SimpleNamespace(migration_sql_resources=lambda: declared)
    monkeypatch.setattr(service, '_get_shared_projection_index', lambda: SimpleNamespace(lexical_index=lexical))

    def check():
        raise PackageError('SQL recovery requires a database administrator with RLS bypass')

    def open_sql(connection, tables, lifetime, *, sequences, recovery_write_scope):
        assert connection == declared.connection_string
        assert tables == declared.tables and sequences == declared.sequences
        return SimpleNamespace(check_compatibility=check)

    monkeypatch.setattr('service.migration.bundle._sql_backup', open_sql)
    with pytest.raises(PackageError, match='lexical: SQL recovery requires a database administrator'):
        migration.preview(source)
    assert migration.gate.status() is None
