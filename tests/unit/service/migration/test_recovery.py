from dataclasses import replace

import pytest

from service.migration.maintenance import MaintenanceError
from service.migration.executor import ExecutorStore as MaintenanceStore
from service.migration.recovery import RecoveryImport
from service.migration.package import PackageError
from service.migration.tree_backup import AGFSTreeBackup
from service.migration.vector_backup import VectorBackup
from tests.unit.service.migration.test_tree_backup import LocalClient
from tests.unit.service.migration.test_vector_backup import record


@pytest.mark.parametrize("failure", ["checksum", "generation"])
def test_restore_factory_requires_registered_current_manifest(tmp_path, failure):
    import hashlib
    import json

    from service.migration.backup_set import BackupSet

    gate = MaintenanceStore(tmp_path / "control.db", "instance")
    gate.enter("task", mode="import")
    directory = tmp_path / "backup"
    directory.mkdir()
    generation = gate.status("task")["generation"]
    encoded = json.dumps({"task": "task", "generation": f"old-{generation}", "components": {}}).encode()
    (directory / "manifest.json").write_bytes(encoded)
    gate.record_backup_digest("task", hashlib.sha256(encoded if failure == "generation" else b"").hexdigest())
    point = BackupSet(gate, "task", directory,
                      restore_components=lambda _: pytest.fail("factory opened before verification"))
    with pytest.raises(ValueError, match="capture requires a component mapping"):
        point.capture()
    with pytest.raises(PackageError, match="checksum" if failure == "checksum" else "recovery scope"):
        point.restore()


def test_task_id_recovery_uses_recorded_request_but_import_retry_checks_it(tmp_path):
    gate = MaintenanceStore(tmp_path / "control.db", "instance")
    gate.enter("task", mode="import")
    bound = RecoveryImport(gate, tmp_path, {}, quiesce=lambda: True, refresh=lambda: None,
                           request_identity={"package": "original"})
    gate.start_import("task", bound.binding)
    resumed = RecoveryImport(gate, tmp_path, {}, quiesce=lambda: True, refresh=lambda: None)
    with pytest.raises(MaintenanceError, match="task binding differs"):
        resumed.run("task", lambda: pytest.fail("retry accepted the wrong request"), lambda: None)
    assert resumed.recover("task")["phase"] == "unchanged"
    assert gate.outcome("task")["binding"] == bound.binding


def test_interrupted_initial_drain_ends_before_recovery_refresh_preparation(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from service.migration.maintenance import OperationKind

    gate = MaintenanceStore(tmp_path / "control.db", "instance")
    gate.register_participant("writer")
    writing = gate.admit(participant_id="writer", kind=OperationKind.CONTENT_WRITE)
    preparing_refresh = Event()
    release_refresh = Event()

    def refresh():
        preparing_refresh.set()
        assert release_refresh.wait(5), "test did not release refresh preparation"

    def interrupt(phase):
        assert phase == "draining"
        raise SystemExit("executor stopped during initial drain")

    importer = RecoveryImport(gate, tmp_path, {},
                              quiesce=lambda: gate.wait_drained("task", 0) is None,
                              refresh=refresh)

    def unexpected_write():
        pytest.fail("interrupted initial drain must not apply business writes")

    with pytest.raises(SystemExit, match="executor stopped"):
        importer.run("task", unexpected_write, unexpected_write, progress=interrupt)
    with pytest.raises(TimeoutError, match="maintenance has not drained"):
        importer.recover("task", timeout=0)
    assert gate.drain_diagnostics("task")["pending_writes"] == 1
    gate.finish_operation(writing)

    with ThreadPoolExecutor(max_workers=1) as executor:
        recovering = executor.submit(importer.recover, "task", timeout=2)
        try:
            assert preparing_refresh.wait(5), "recovery did not start refresh preparation"
            assert gate.outcome("task")["phase"] == "unchanged"
            assert gate.status("task")["phase"] == "drain"
            assert gate.drain_diagnostics("task") is None
        finally:
            release_refresh.set()
        assert recovering.result(timeout=5)["phase"] == "unchanged"
    assert gate.status() is None


@pytest.fixture
def stored_vector(tmp_path):
    pytest.importorskip("chromadb")
    from providers.vector_index.chroma_index import ChromaVectorIndex
    return ChromaVectorIndex(collection_name="recovery", persist_directory=str(tmp_path / "chroma"), dimension=3)


@pytest.fixture
def recovery(tmp_path, stored_vector):
    vector = stored_vector
    client = LocalClient(tmp_path / "remote")
    root = client.path("/local/accounts")
    root.mkdir(parents=True)
    (root / "state").write_bytes(b"original runtime")
    vector.upsert([record()])
    gate = MaintenanceStore(tmp_path / "control.db", "instance")
    importer = RecoveryImport(gate, tmp_path / "backup", {
        "content": AGFSTreeBackup(client, ["/local/accounts"], lambda: {"root": "accounts"}),
        "vector": VectorBackup(vector),
    }, quiesce=lambda: True, refresh=lambda: None)
    return gate, importer, root, vector


def changed(root, vector):
    (root / "state").write_bytes(b"changed")
    (root / "imported").write_bytes(b"new")
    vector.upsert([replace(record(), text="changed"), replace(record(), id="new")])


def assert_restored(gate, root, vector):
    assert gate.status() is None
    assert (root / "state").read_bytes() == b"original runtime"
    assert not (root / "imported").exists()
    assert vector.count() == 1
    assert vector.get_record("original").text == "original"


def test_verification_failure_restores_content_and_real_vectors(recovery):
    gate, importer, root, vector = recovery

    def apply():
        with pytest.raises(MaintenanceError):
            gate.admit(participant_id="blocked")
        changed(root, vector)

    def verify():
        raise ValueError("validation failed")

    with pytest.raises(ValueError, match="validation failed"):
        importer.run("task", apply, verify)
    assert gate.outcome("task")["phase"] == "restored"
    assert_restored(gate, root, vector)
    # A repeated recovery after reopening is read-only.
    (root / "after-recovery").write_bytes(b"new business write")
    importer.recover("task")
    assert (root / "after-recovery").read_bytes() == b"new business write"


def test_process_interruption_requires_explicit_recovery(recovery):
    gate, importer, root, vector = recovery

    def interrupted():
        changed(root, vector)
        raise SystemExit("process stopped")

    with pytest.raises(SystemExit):
        importer.run("task", interrupted, lambda: None)
    with pytest.raises(MaintenanceError):
        gate.admit(participant_id="blocked")
    importer.recover("task")
    assert_restored(gate, root, vector)


def test_success_ack_loss_does_not_roll_back_committed_data(recovery):
    gate, importer, root, vector = recovery

    def refresh_failure():
        raise OSError("client refresh unavailable")

    importer.refresh = refresh_failure
    with pytest.raises(OSError):
        importer.run("task", lambda: changed(root, vector), lambda: None)
    assert gate.outcome("task")["phase"] == "succeeded"
    importer.refresh = lambda: None
    importer.recover("task")
    assert gate.status() is None
    assert (root / "state").read_bytes() == b"changed"
    assert vector.count() == 2


def test_unknown_completion_and_wrong_target_keep_maintenance(recovery):
    gate, importer, root, vector = recovery

    def failed():
        changed(root, vector)
        importer.quiesce = lambda: False
        raise OSError("timeout; write may still be active")

    with pytest.raises(MaintenanceError, match="unknown"):
        importer.run("task", failed, lambda: None)
    assert (root / "state").read_bytes() == b"changed"
    importer.quiesce = lambda: True
    vector.migration_identity = lambda: {"collection": "other"}
    with pytest.raises(PackageError, match="target differs"):
        importer.recover("task")
    assert (root / "state").read_bytes() == b"changed"
    assert gate.status() is not None


def test_only_one_executor_may_run(tmp_path):
    gate = MaintenanceStore(tmp_path / "gate.db", "instance")
    with gate.execution_lock():
        with pytest.raises(BlockingIOError):
            with gate.execution_lock():
                pass


def test_deferred_resources_open_after_drain_and_bind_before_changes(recovery, tmp_path):
    gate, original, root, vector = recovery
    calls = []

    def stopped():
        assert gate.status()['id'] == 'deferred'
        calls.append('stopped')
        return True

    def components():
        assert calls[-1] == 'stopped'
        assert gate.status()['phase'] == 'drain'
        calls.append('opened')
        return original.components

    importer = RecoveryImport(gate, tmp_path / 'deferred', components,
                              resource_binding={'instance': 'configured'},
                              quiesce=stopped, refresh=lambda: None)
    importer.run('deferred', lambda: changed(root, vector), lambda: None)
    assert calls[:2] == ['stopped', 'opened']
    import json
    binding = json.loads(gate.outcome('deferred')['binding'])
    assert binding[0] == {'instance': 'configured'}
    # Reading a completed result cannot reopen a native client over live users.
    importer = RecoveryImport(gate, tmp_path / 'deferred', lambda: pytest.fail('must not open'),
                              resource_binding={'instance': 'configured'},
                              quiesce=lambda: pytest.fail('must not stop'), refresh=lambda: None)
    assert importer.run('deferred', lambda: pytest.fail('must not apply'), lambda: None)['phase'] == 'succeeded'


def test_deferred_recovery_rejects_changed_native_identity(recovery, tmp_path):
    gate, original, root, vector = recovery
    importer = RecoveryImport(gate, tmp_path / 'deferred', lambda: original.components,
                              resource_binding={'instance': 'configured'},
                              quiesce=lambda: True, refresh=lambda: None)
    def interrupted():
        changed(root, vector)
        raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        importer.run('task', interrupted, lambda: None)
    vector.migration_identity = lambda: {'collection': 'replaced'}
    resumed = RecoveryImport(gate, tmp_path / 'deferred', lambda: original.components,
                             resource_binding={'instance': 'configured'},
                             quiesce=lambda: True, refresh=lambda: None)
    with pytest.raises(PackageError, match='target differs'):
        resumed.recover('task')
    assert (root / 'state').read_bytes() == b'changed'
    assert gate.outcome('task')['phase'] == 'modifying'


def _interrupt_agfs_restore(db_path, point_dir, remote_path, pending):
    from service.migration.backup_set import BackupSet

    store = MaintenanceStore(db_path, 'instance')
    client = LocalClient(remote_path)
    def scope(operation):
        return store.mutation('original-task', component=f'agfs-restore:{operation}')
    component = AGFSTreeBackup(client, ['/local/accounts'], lambda: {}, recovery_write_scope=scope)
    def delayed_remove(path, recursive=False):
        # The independent backend can finish the accepted request after this client exits.
        pending.send(path)
        import threading
        threading.Event().wait()
    original_remove = client.rm
    client.rm = lambda path, recursive=False: (delayed_remove(path, recursive) if path == '/local/accounts'
                                               else original_remove(path, recursive=recursive))
    with store.execution_lock():
        BackupSet(store, 'original-task', point_dir, {'content': component}).restore()


def test_second_recovery_waits_for_unconfirmed_agfs_restore_after_process_exit(tmp_path):
    import multiprocessing
    from service.migration.backup_set import BackupSet

    store = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    remote = tmp_path / 'remote'
    client = LocalClient(remote)
    root = client.path('/local/accounts')
    root.mkdir(parents=True)
    body = root / 'body'
    body.write_bytes(b'original')
    task = 'original-task'
    component = AGFSTreeBackup(client, ['/local/accounts'], lambda: {})
    point = BackupSet(store, task, tmp_path / 'point', {'content': component})
    store.enter(task, mode='import')
    store.start_import(task, 'binding')
    point.capture()
    store.set_outcome(task, 'modifying')
    body.write_bytes(b'partial import')
    ctx = multiprocessing.get_context('spawn')
    receiver, sender = ctx.Pipe(duplex=False)
    worker = ctx.Process(target=_interrupt_agfs_restore, args=(store.path, point.directory, remote, sender))
    worker.start()
    try:
        assert receiver.poll(30)
        accepted_path = receiver.recv()
        worker.kill()
        worker.join(10)
        assert worker.exitcode is not None and worker.exitcode != 0
        with store.execution_lock(), pytest.raises(TimeoutError, match="AGFS restore delete"):
            point.restore(timeout=.1)
        assert body.read_bytes() == b'partial import'
        client.rm(accepted_path, recursive=True)
        with store.execution_lock(), pytest.raises(TimeoutError, match="AGFS restore delete"):
            point.restore(timeout=.1)
        assert store.status(task)['phase'] == 'drain'
    finally:
        if worker.is_alive():
            worker.kill()
        worker.join(5)
        receiver.close()
        sender.close()


@pytest.mark.parametrize("reason", ["close_pending:lexical", "migration lexical has not finished closing"])
def test_drain_reports_pending_write_and_unclosed_resource(tmp_path, reason):
    from service.migration.participants import Participant

    gate = MaintenanceStore(tmp_path / 'maintenance.db', 'instance')
    owner = Participant(gate, pause=lambda: True, refresh=lambda: None, resume=lambda: None)
    try:
        gate.enter('task', mode='import')
        gate.start_import('task', 'binding')
        gate.set_outcome('task', 'modifying')
        with pytest.raises(ConnectionError), gate.mutation('task', component='agfs-restore'):
            raise ConnectionError('response lost')
        gate.acknowledge(owner.id, 'task', 'drain', error=reason)
        with pytest.raises(TimeoutError) as failure:
            gate.wait_drained('task', timeout=0)
        assert "AGFS restore write has no completion acknowledgement" in str(failure.value)
        assert "lexical has not finished closing" in str(failure.value)
        assert gate.status('task')['phase'] == 'drain'
    finally:
        owner.close()


@pytest.mark.parametrize(('component', 'operation'), [
    ('vector', 'upsert'), ('lexical', 'replace_scopes'),
])
def test_drain_identifies_unconfirmed_index_operation(tmp_path, component, operation):
    from types import SimpleNamespace
    from service.migration.instance import InstanceMigration

    gate = MaintenanceStore(tmp_path / 'maintenance.db', 'instance')
    gate.enter('task', mode='import')
    gate.start_import('task', 'binding')
    gate.set_outcome('task', 'modifying')

    def lost_response():
        raise ConnectionError('response lost')

    migration = InstanceMigration.__new__(InstanceMigration)
    migration.gate = gate
    index = SimpleNamespace(**{operation: lost_response})
    migration._track(index, [operation], 'task', component=component)
    with pytest.raises(ConnectionError):
        getattr(index, operation)()

    with pytest.raises(TimeoutError, match=f'{component} {operation} has no completion acknowledgement'):
        gate.wait_drained('task', 0)
    assert gate.status('task')['phase'] == 'drain'


def test_backup_rejected_by_component_before_first_business_write(recovery, monkeypatch):
    gate, importer, root, vector = recovery
    def incompatible(*args):
        raise PackageError('legacy encoding cannot be restored')
    monkeypatch.setattr(importer.components['vector'], 'validate', incompatible)
    with pytest.raises(PackageError, match='legacy encoding') as failure:
        importer.run('task', lambda: pytest.fail('business write began'), lambda: None)
    assert 'backup component vector: validate' in failure.value.__notes__
    assert gate.outcome('task')['phase'] == 'unchanged'
    assert_restored(gate, root, vector)


@pytest.mark.parametrize("recreate", [True, False])
def test_recover_legacy_alias_requires_original_collection(stored_vector, tmp_path, recreate):
    import json

    task = "legacy"
    gate = MaintenanceStore(tmp_path / "gate.db", "target")
    gate.enter(task, mode="import")
    old = {"scope_version": 2, "vector_db_type": " ChRoMa "}
    previous = json.dumps([old, {"package": "original"}])
    gate.start_import(task, previous)
    stored_vector.upsert([record()])
    components = {"vectors": VectorBackup(stored_vector)}
    current = {**old, "vector_db_type": "chroma", "chroma_directory": str(tmp_path / "chroma"), "chroma_collection_name": "recovery"}
    manager = RecoveryImport(gate, tmp_path / "points", components, quiesce=lambda: True,
                             refresh=lambda: None, resource_binding=current)
    manager._point(task).capture()
    gate.set_outcome(task, "modifying")
    if recreate:
        stored_vector._client.delete_collection("recovery")
        stored_vector._client.create_collection("recovery")
        with pytest.raises(PackageError, match="target differs"):
            manager.recover(task)
        assert gate.outcome(task)["binding"] == previous
        assert gate.status(task) is not None
    else:
        assert manager.recover(task)["phase"] == "restored"
        assert json.loads(gate.outcome(task)["binding"]) == [current, {"package": "original"}]
        assert gate.status() is None


@pytest.mark.parametrize('phase', ['planning', 'modifying'])
def test_legacy_alias_without_backup_only_reopens_prewrite_task(tmp_path, phase):
    import json

    gate = MaintenanceStore(tmp_path / 'control.db', 'instance')
    gate.enter('task', mode='import')
    old = {'scope_version': 2, 'vector_db_type': ' ChRoMa '}
    previous = json.dumps([old, {'package': 'original'}])
    gate.start_import('task', previous)
    current = {**old, 'chroma_directory': '/data', 'chroma_collection_name': 'docs'}
    manager = RecoveryImport(gate, tmp_path, lambda: pytest.fail('opened a backup without a digest'),
                             quiesce=lambda: True, refresh=lambda: None, resource_binding=current)
    if phase == 'modifying':
        gate.set_outcome('task', phase)
        with pytest.raises(MaintenanceError, match='registered recovery point'):
            manager.recover('task')
        assert gate.status('task') is not None
    else:
        assert manager.recover('task')['phase'] == 'unchanged'
        assert manager.recover('task')['phase'] == 'unchanged'
        assert gate.status() is None
    assert gate.outcome('task')['binding'] == previous


@pytest.mark.parametrize('phase', ['succeeded', 'restored'])
def test_completed_legacy_task_returns_stored_outcome_without_reopening(tmp_path, phase):
    import json

    gate = MaintenanceStore(tmp_path / 'gate.db', 'instance')
    old = {'scope_version': 2, 'vector_db_type': 'ChRoMa'}
    gate.enter('old', mode='import')
    gate.start_import('old', json.dumps([old, None]))
    gate.set_outcome('old', 'modifying')
    gate.set_outcome('old', phase)
    gate.request_refresh('old')
    gate.reopen('old')
    expected = gate.outcome('old')
    gate.enter('other', mode='import')
    binding = {**old, 'vector_db_type': 'chroma', 'chroma_directory': str(tmp_path / 'store'),
               'chroma_collection_name': 'docs'}
    manager = RecoveryImport(gate, tmp_path, {}, quiesce=None, refresh=None, resource_binding=binding)
    assert manager.recover('old') == expected
    assert gate.status()['id'] == 'other'
