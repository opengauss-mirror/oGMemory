"""Source export job persistence and restart handling."""

import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from service.migration.executor import ExecutorStore as MaintenanceStore
from service.migration.jobs import InstanceJobs
from service.migration.maintenance import MaintenanceError, OperationKind


@pytest.fixture
def queue(tmp_path):
    migration = SimpleNamespace(gate=MaintenanceStore(tmp_path / 'gate.db', 'test'),
                                cfg=SimpleNamespace(root_api_key='test-secret'))
    return InstanceJobs(migration)


def wait(queue, identity):
    for _ in range(500):
        state = queue.get(identity)
        if state['status'] != 'running':
            return state
        time.sleep(.01)
    pytest.fail('job did not finish')


@pytest.mark.parametrize("fail_at", ["file", "directory"])
def test_export_sync_error_cannot_publish_successful_receipt(queue, monkeypatch, fail_at):
    from service.migration import engine
    from tests.unit.service.migration.test_engine import Files, service

    identity = str(uuid.uuid4())
    destination = queue.gate.export_path(identity)
    exporter = service(Files())
    queue.migration.export = lambda path, *, task, progress: exporter.export(path, progress)
    def fail_sync(*args):
        assert destination.exists() == (fail_at == "directory")
        raise OSError(f"{fail_at} sync failed")
    if fail_at == "file":
        monkeypatch.setattr(engine.os, "fsync", fail_sync)
    else:
        monkeypatch.setattr(engine, "sync_directory_and_parent", fail_sync)
    job = queue.submit_export(identity=identity)
    assert wait(queue, job["id"])["status"] == "failed"
    assert f"{fail_at} sync failed" in InstanceJobs(queue.migration).get(identity)["error"]
    assert not destination.exists()


def test_failed_export_after_publication_can_clean_both_artifacts(queue, monkeypatch):
    import tempfile
    from contextlib import contextmanager
    from pathlib import Path

    from service.migration import engine
    from tests.unit.service.migration.test_engine import Files, service

    identity = str(uuid.uuid4())
    destination = queue.gate.export_path(identity)
    staging = []

    @contextmanager
    def fail_cleanup(*, dir, prefix):
        directory = tempfile.mkdtemp(dir=dir, prefix=prefix)
        staging.append(Path(directory))
        yield directory
        assert destination.is_file()
        raise OSError('staging cleanup failed after publication')

    monkeypatch.setattr(engine, 'tempfile', SimpleNamespace(TemporaryDirectory=fail_cleanup))
    exporter = service(Files())
    queue.migration.export = lambda path, *, task, progress: exporter.export(path, progress)
    queue.submit_export(identity=identity)
    job = wait(queue, identity)
    assert job['status'] == 'failed'
    assert 'staging cleanup failed' in job['error']
    assert 'result' not in job

    queue.gate.clean_failed_exports()
    assert not destination.exists()
    assert len(staging) == 1 and not staging[0].exists()


def test_execution_lock_shared_by_queue_instances(queue):
    other = InstanceJobs(queue.migration)
    with queue.gate.job_execution_lock():
        with pytest.raises(MaintenanceError, match='another migration'):
            other.submit_export(identity=str(uuid.uuid4()))
    queue.migration.export = lambda *a, **kw: {'ok': True}
    result = queue.submit_export(identity=str(uuid.uuid4()))
    saved = wait(queue, result['id'])
    assert saved['status'] == 'succeeded'
    assert {'artifact_id', 'recover_task', 'expected_sha256'}.isdisjoint(saved)


def test_job_progress_can_be_polled_during_updates(queue):
    job = dict(id=str(uuid.uuid4()), kind='export', status='running', count=0, created_at=time.time())
    queue.gate.save_job(job)
    def write():
        for i in range(100):
            job['count'] = i
            queue.gate.save_job(job)
    def poll():
        for _ in range(100):
            assert 0 <= queue.get(job['id'])['count'] < 100
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(write), *(pool.submit(poll) for _ in range(3))]
        for future in futures:
            future.result(timeout=30)
    assert queue.get(job['id'])['count'] == 99


def test_diagnostic_failure_does_not_leave_running_job(queue, monkeypatch):
    def fail(*a, **kw):
        raise RuntimeError('private failure')
    queue.migration.export = fail
    monkeypatch.setattr('service.migration.diagnostics.failure_details', fail)
    state = wait(queue, queue.submit_export(identity=str(uuid.uuid4()))['id'])
    assert state['status'] == 'failed'
    assert state['error'] == state['error_summary'] == 'Migration failed; diagnostic unavailable.'
    assert 'private failure' not in str(state)


@pytest.mark.parametrize('lookup', ['recent', 'detail', 'repeat'])
def test_abandoned_export_reopens_without_erasing_writer(queue, make_admission, lookup):
    participant = make_admission(queue.gate)
    identity = str(uuid.uuid4())
    token = queue.gate.admit(participant_id=participant.participant_id, kind=OperationKind.CONTENT_WRITE)
    queue.gate.enter(identity, mode='export')
    queue.gate.save_job(dict(id=identity, kind='export', status='running', created_at=time.time()))
    read = {
        'recent': lambda: queue.recent()[0],
        'detail': lambda: queue.get_after_recovery(identity),
        'repeat': lambda: queue.submit_export(identity=identity),
    }[lookup]
    deadline = time.monotonic() + 2
    while read().get('phase') != 'interrupted':
        assert time.monotonic() < deadline, 'abandoned job did not reach its terminal phase'
        time.sleep(.01)
    assert queue.gate.status() is None
    with queue.gate._transaction() as db:
        assert db.execute('SELECT token FROM operations').fetchone()[0] == token
    queue.gate.finish_operation(token)
    queue.gate.finish_operation(queue.gate.admit(participant_id=participant.participant_id, kind=OperationKind.CONTENT_WRITE))


def test_live_export_executor_is_not_reopened(queue):
    identity = str(uuid.uuid4())
    queue.gate.enter(identity, mode='export')
    queue.gate.save_job(dict(id=identity, kind='export', status='running', created_at=time.time()))
    with queue.gate.execution_lock():
        assert queue.recent()[0]['status'] == 'running'
        assert queue.gate.status()['id'] == identity


def test_old_export_cleanup_does_not_block_a_new_export(queue, monkeypatch):
    from threading import Event

    task = str(uuid.uuid4())
    queue.gate.save_job(dict(id=task, kind='export', status='failed', phase='interrupted'))
    cleaning, finish = Event(), Event()

    def hold_cleanup(destination):
        assert destination == queue.gate.export_path(task)
        cleaning.set()
        assert finish.wait(5)

    monkeypatch.setattr('service.migration.executor.discard_export_artifacts', hold_cleanup)
    queue.migration.export = lambda *args, **kwargs: {'ok': True}
    with ThreadPoolExecutor(max_workers=1) as workers:
        repair = workers.submit(queue.gate.clean_failed_exports)
        try:
            assert cleaning.wait(2)
            assert queue.gate.status() is None
            job = queue.submit_export(identity=str(uuid.uuid4()))
            assert wait(queue, job['id'])['status'] == 'succeeded'
            assert {item['id'] for item in queue.recent()} == {task, job['id']}
        finally:
            finish.set()
        repair.result(timeout=5)


def test_export_cleanup_retries_after_extended_sqlite_busy(queue, monkeypatch):
    import sqlite3

    task = str(uuid.uuid4())
    queue.gate.save_job(dict(id=task, kind='export', status='failed', phase='interrupted'))
    artifact = queue.gate.export_path(task)
    artifact.touch()
    error = sqlite3.OperationalError('database is locked')
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY_RECOVERY

    def locked(*args, **kwargs):
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(queue.gate, '_transaction', locked)
        queue.gate.clean_failed_exports()
    assert not artifact.exists()
    assert queue.gate.has_failed_exports_to_clean()
    queue.gate.clean_failed_exports()
    assert not queue.gate.has_failed_exports_to_clean()


def test_busy_cleanup_probe_does_not_block_participant_acknowledgement(queue, monkeypatch):
    import sqlite3
    from contextlib import contextmanager
    from unittest.mock import MagicMock, Mock

    from service.migration.executor import ServiceParticipant

    gate = queue.gate
    task = str(uuid.uuid4())
    gate.save_job(dict(id=task, kind='export', status='failed', phase='interrupted'))
    artifact = gate.export_path(task)
    artifact.touch()
    pause, refresh = Mock(), Mock()
    participant = ServiceParticipant(gate, pause=pause, refresh=refresh, resume=lambda: None)
    gate.enter('maintenance', mode='import')

    error = sqlite3.OperationalError('database is locked')
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY_RECOVERY
    original_connection = gate._connection
    probe = Mock(side_effect=error)

    @contextmanager
    def locked_probe(*args, **kwargs):
        with original_connection(*args, **kwargs) as db:
            def execute(sql, *params):
                if sql.startswith(gate._exports_to_clean) and 'LIMIT' in sql:
                    return probe()
                return db.execute(sql, *params)

            connection = MagicMock(wraps=db)
            connection.__enter__.side_effect = db.__enter__
            connection.__exit__.side_effect = db.__exit__
            connection.execute.side_effect = execute
            yield connection

    try:
        with monkeypatch.context() as patch:
            patch.setattr(gate, '_connection', locked_probe)
            participant.step()
        probe.assert_called_once_with()
        pause.assert_called_once_with()
        gate.wait_drained('maintenance', 0)
        assert artifact.exists()

        gate.request_refresh('maintenance')
        participant.step()
        refresh.assert_called_once_with()
        gate.wait_drained('maintenance', 0)
        deadline = time.monotonic() + 3
        while True:
            remaining = max(0, deadline - time.monotonic())
            if participant._export_cleaner is not None:
                participant._export_cleaner.join(remaining)
                assert not participant._export_cleaner.is_alive(), 'cleanup worker did not stop'
            with gate._connection(timeout=max(0, deadline - time.monotonic())) as db:
                completed = db.execute(
                    "SELECT json_extract(body, '$.cleanup_complete') FROM migration_jobs WHERE id=?",
                    (task,),
                ).fetchone()[0]
            if completed == 1:
                break
            assert time.monotonic() < deadline
            participant.step()
        assert not artifact.exists()
        gate.reopen('maintenance')
    finally:
        participant.close()


@pytest.mark.parametrize('mode', ['export', 'import'])
def test_job_recovery_leaves_unrelated_maintenance_alone(queue, mode):
    queue.gate.enter('separate-maintenance', mode=mode)
    queue.gate.save_job(dict(id=str(uuid.uuid4()), kind='export', status='running', created_at=time.time()))
    assert queue.recent()[0]['phase'] == 'interrupted'
    assert queue.gate.status()['id'] == 'separate-maintenance'


def test_archives_keep_the_configured_server_directory_after_restart(queue, tmp_path):
    from service.migration.jobs import InstanceJobs

    directory = tmp_path / 'server-exports'
    queue.migration.cfg.migration_export_directory = str(directory)
    def export(path, **kwargs):
        path.write_bytes(b'archive')
        return {}
    queue.migration.export = export
    identity = str(uuid.uuid4())
    queue.submit_export(identity=identity)
    saved = wait(queue, identity)
    assert saved['result']['export_path'] == str(directory / f"export-{saved['export_artifact_id']}.tar.gz")
    queue.migration.cfg.migration_export_directory = str(tmp_path / 'new-exports')
    assert InstanceJobs(queue.migration).gate.export_path(identity).read_bytes() == b'archive'


def test_failed_export_cannot_clean_another_workspaces_archive(queue, tmp_path):
    directory = tmp_path / 'exports'
    identity = str(uuid.uuid4())
    queue.migration.cfg.migration_export_directory = str(directory)
    def publish(path, **kwargs):
        with path.open('xb') as output:
            output.write(b'first archive')
        return {}
    queue.migration.export = publish
    queue.submit_export(identity=identity)
    assert wait(queue, identity)['status'] == 'succeeded'

    other = InstanceJobs(SimpleNamespace(gate=MaintenanceStore(tmp_path / 'other.db', 'other'),
                                         cfg=queue.migration.cfg))
    def fail_after_write(path, **kwargs):
        publish(path)
        raise OSError('failed to sync archive')
    other.migration.export = fail_after_write
    other.submit_export(identity=identity)
    assert wait(other, identity)['status'] == 'failed'
    other.gate.clean_failed_exports()
    assert not other.gate.export_path(identity).exists()
    assert queue.gate.export_path(identity).read_bytes() == b'first archive'


def test_legacy_snapshot_failure_and_new_timeout_share_a_hint(queue):
    def timeout(path, *, progress, **kwargs):
        progress(phase='snapshotting')
        raise TimeoutError('new backend timeout')
    queue.migration.export = timeout
    live_id = str(uuid.uuid4())
    queue.submit_export(identity=live_id)
    hint = wait(queue, live_id)['error_hint']
    assert 'migration_snapshot_timeout_seconds' in hint
    legacy_id = str(uuid.uuid4())
    diagnostic = 'OperationDeadlineExceededError: AGFS source snapshot read exceeded its deadline'
    queue.gate.save_job(dict(id=legacy_id,kind='export',status='failed',error=diagnostic,created_at=time.time()))
    detail = queue.get(legacy_id)
    recent = next(job for job in queue.recent() if job['id'] == legacy_id)
    assert detail['error_hint'] == recent['error_hint'] == hint
    assert detail['error'] == recent['error'] == diagnostic
