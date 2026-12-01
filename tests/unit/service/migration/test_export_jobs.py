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
    migration = SimpleNamespace(workspace=tmp_path, gate=MaintenanceStore(tmp_path / 'gate.db', 'test'),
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
    destination = queue.root / f"export-{identity}.tar.gz"
    exporter = service(Files())
    queue.migration.export = lambda path, *, task, progress: exporter.export(path, progress)
    def fail_sync(*args):
        assert destination.exists() == (fail_at == "directory")
        raise OSError(f"{fail_at} sync failed")
    if fail_at == "file":
        monkeypatch.setattr(engine.os, "fsync", fail_sync)
    else:
        monkeypatch.setattr(engine, "sync_directory_and_parent", fail_sync)
    job = queue.submit("export", identity=identity)
    assert wait(queue, job["id"])["status"] == "failed"
    assert f"{fail_at} sync failed" in InstanceJobs(queue.migration).get(identity)["error"]
    assert not destination.exists()


def test_execution_lock_shared_by_queue_instances(queue):
    from service.migration.file_lock import exclusive_file
    other = InstanceJobs(queue.migration)
    with exclusive_file(queue.root / 'execution.lock'):
        with pytest.raises(MaintenanceError, match='another migration'):
            other.submit('export', identity=str(uuid.uuid4()))
    queue.migration.export = lambda *a, **kw: {'ok': True}
    result = queue.submit('export', identity=str(uuid.uuid4()))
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
    monkeypatch.setattr('service.migration.diagnostics._failure_diagnostic', fail)
    state = wait(queue, queue.submit('export', identity=str(uuid.uuid4()))['id'])
    assert state['status'] == 'failed'
    assert 'diagnostic unavailable' in state['error']
    assert 'private failure' not in str(state)


def test_abandoned_export_reopens_without_erasing_writer(queue, make_admission):
    participant = make_admission(queue.gate)
    identity = str(uuid.uuid4())
    token = queue.gate.admit(participant_id=participant.participant_id, kind=OperationKind.CONTENT_WRITE)
    queue.gate.enter(identity, mode='export')
    queue.gate.save_job(dict(id=identity, kind='export', status='running', created_at=time.time()))
    assert queue.recent()[0]['phase'] == 'interrupted'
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


@pytest.mark.parametrize('mode', ['export', 'import'])
def test_job_recovery_leaves_unrelated_maintenance_alone(queue, mode):
    queue.gate.enter('separate-maintenance', mode=mode)
    queue.gate.save_job(dict(id=str(uuid.uuid4()), kind='export', status='running', created_at=time.time()))
    assert queue.recent()[0]['phase'] == 'interrupted'
    assert queue.gate.status()['id'] == 'separate-maintenance'


@pytest.mark.parametrize('watching', [True, False])
def test_export_process_exit_resumes_writes_without_status_poll(queue, watching):
    import subprocess
    import sys
    from service.migration.executor import ServiceParticipant

    identity = str(uuid.uuid4())
    code = '''
import os,sys,time
from pathlib import Path
from types import SimpleNamespace
from service.migration.jobs import InstanceJobs
from service.migration.executor import ExecutorStore as MaintenanceStore
from service.migration.file_lock import exclusive_file
from service.migration.snapshot import SourceSnapshot
root, identity = Path(sys.argv[1]), sys.argv[2]
gate = MaintenanceStore(root / 'gate.db', 'test')
queue = InstanceJobs(SimpleNamespace(workspace=root,gate=gate))
with exclusive_file(queue.root / 'execution.lock'):
 queue.gate.save_job(dict(id=identity,kind='export',status='running',created_at=time.time()))
 artifact = queue.root / f'export-{identity}.tar.gz'
 artifact.write_text('uncommitted export')
 (queue.root / f'.{artifact.name}-partial').mkdir()
 with SourceSnapshot(gate,identity).scope():
  os._exit(17)
'''
    participant = ServiceParticipant(queue.gate, pause=lambda: True, refresh=lambda: True, resume=lambda: True)
    try:
        if watching:
            participant.start_service()
        result = subprocess.run([sys.executable, '-c', code, str(queue.migration.workspace), identity], timeout=15)
        assert result.returncode == 17
        if not watching:
            assert queue.gate.status()['mode'] == 'export'
            participant.start_service()
            assert queue.gate.status() is None
        assert wait(queue, identity)['phase'] == 'interrupted'
        with participant.admission.content_scope():
            assert queue.gate.status() is None
        artifact = queue.root / f'export-{identity}.tar.gz'
        deadline = time.monotonic() + 2
        while artifact.exists() or list(queue.root.glob(f'.{artifact.name}-*')):
            assert time.monotonic() < deadline
            time.sleep(.01)
    finally:
        participant.close()
