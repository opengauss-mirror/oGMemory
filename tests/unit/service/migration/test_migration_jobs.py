"""Durable job regressions shared by all migration operations."""
import io
import time
import uuid

import pytest

from service.migration.jobs import InstanceJobs
from service.migration.package import PackageError
from tests.unit.service.migration.test_export_jobs import queue as queue, wait


def test_upload_bound_removes_partial_file(queue, monkeypatch):
    monkeypatch.setattr('service.migration.jobs.MAX_UPLOAD_BYTES', 8)
    with pytest.raises(PackageError, match='upload limit'):
        queue.upload(io.BytesIO(b'x' * 9))
    assert not list(queue.root.glob('upload-*'))


def test_unicode_report_survives_restart_and_polling(queue):
    queue.migration.preview = lambda source: {'model': '本地模型🌍', 'size': source.stat().st_size}
    artifact = queue.upload(io.BytesIO(b'package'))['artifact_id']
    job = queue.submit('preflight', identity=str(uuid.uuid4()), artifact=artifact)
    state = wait(queue, job['id'])
    assert state['result']['model'] == '本地模型🌍'
    assert InstanceJobs(queue.migration).get(job['id']) == state


@pytest.mark.parametrize('kind', ['export', 'preflight'])
def test_same_id_retry_normalizes_legacy_job_binding(queue, kind):
    identity = str(uuid.uuid4())
    artifact = queue.upload(io.BytesIO(b'package'))['artifact_id']
    queue.gate.save_job(dict(id=identity, kind=kind, status='succeeded', created_at=time.time(),
                            artifact_id=artifact, recover_task=str(uuid.uuid4())))

    retried = queue.submit(kind, identity=identity, artifact=artifact, recover_task=str(uuid.uuid4()))

    assert retried['id'] == identity and retried['status'] == 'succeeded'
    assert retried.get('recover_task') is None
    if kind == 'export':
        assert 'artifact_id' not in retried and 'recover_task' not in retried
    else:
        assert retried['artifact_id'] == artifact


@pytest.mark.parametrize('kind', ['export', 'preflight', 'import'])
def test_failure_persists_redacted_cause_and_call_sites(queue, kind, caplog):
    cfg = queue.migration.cfg
    cfg.openai_embedding_api_key = 'embedding-credential'
    cfg.sql_connection_string = "host=localhost dbname=test password='db secret'"
    def fail(*a, **kw):
        try:
            raise ConnectionError("connection refused embedding-credential db secret test-secret password='labelled-secret'")
        except ConnectionError as cause:
            raise RuntimeError('embedding connection failed') from cause
    queue.migration.export = queue.migration.preview = queue.migration.merge = fail
    artifact = queue.upload(io.BytesIO(b'package'))['artifact_id']
    job = queue.submit(kind, identity=str(uuid.uuid4()), artifact=artifact if kind != 'export' else None)
    state = wait(queue, job['id'])
    assert state['status'] == 'failed'
    text = state['error']
    records = [r for r in caplog.records if r.name == "service.migration.jobs"]
    assert records
    assert all(record.exc_info is None for record in records)
    messages = "\n".join(record.getMessage() for record in records)
    assert f"job_id={job['id']} kind={kind}" in messages
    assert text in messages
    assert 'ConnectionError' in text and 'RuntimeError' in text and '.fail:' in text
    assert 'Exception chain:' in text and 'raise ' not in text
    for secret in ('embedding-credential', 'db secret', 'test-secret', 'labelled-secret', cfg.sql_connection_string):
        assert secret not in str(state) and secret not in messages


def test_interrupted_import_remains_closed(queue):
    identity = str(uuid.uuid4())
    queue.gate.enter(identity, mode='import')
    queue.gate.save_job(dict(id=identity, kind='import', status='running', created_at=time.time()))
    assert queue.recent()[0]['phase'] == 'interrupted'
    assert queue.gate.status()['id'] == identity


def test_restart_after_open_before_job_receipt_returns_success(queue):
    identity = str(uuid.uuid4())
    artifact = queue.upload(io.BytesIO(b'package'))['artifact_id']
    queue.gate.save_job(dict(id=identity, kind='import', artifact_id=artifact, recover_task=None,
                     status='running', created_at=time.time()))
    gate = queue.gate
    gate.enter(identity, mode='import')
    gate.start_import(identity, 'bound')
    gate.set_outcome(identity, 'succeeded', {'count': 2})
    gate.request_refresh(identity)
    gate.reopen(identity)
    restarted = InstanceJobs(queue.migration)
    retry = restarted.submit('import', identity=identity, artifact=artifact)
    assert retry['status'] == 'succeeded'
    assert retry['result'] == {'outcome': 'succeeded', 'count': 2}
    assert restarted.recent()[0] == retry


@pytest.mark.parametrize('kind', ['import', 'recover'])
def test_target_job_reconstructs_result_after_success_receipt_write_fails(queue, monkeypatch, kind):
    import threading

    artifact = queue.upload(io.BytesIO(b'package'))['artifact_id']
    identity, original = str(uuid.uuid4()), str(uuid.uuid4())
    gate = queue.gate

    def finish(source=None, *, task, **kwargs):
        if kind == 'import':
            gate.enter(task, mode='import')
            gate.start_import(task, 'bound')
        phase = 'succeeded' if kind == 'import' else 'restored'
        gate.set_outcome(task, phase, {'count': 2})
        gate.request_refresh(task)
        gate.reopen(task)
        return gate.outcome(task)

    if kind == 'recover':
        gate.save_job(dict(id=original, kind='import', artifact_id=artifact,
                           status='failed', created_at=time.time()))
        gate.enter(original, mode='import')
        gate.start_import(original, 'bound')
    queue.migration.merge = queue.migration.recover = finish

    failed = threading.Event()
    save = gate.save_job

    def fail_terminal_write(job):
        if job['id'] == identity and job['status'] == 'succeeded':
            failed.set()
            raise OSError('terminal receipt write failed')
        save(job)

    monkeypatch.setattr(gate, 'save_job', fail_terminal_write)
    queue.submit(kind, identity=identity, artifact=artifact, recover_task=original)
    assert failed.wait(5)
    assert gate.status() is None
    deadline = time.monotonic() + 5
    while (state := queue.get_after_recovery(identity))['status'] == 'running':
        assert time.monotonic() < deadline, state
        time.sleep(.01)
    assert state['status'] == 'succeeded'
    assert state['result'] == {'outcome': 'succeeded' if kind == 'import' else 'restored', 'count': 2}


def test_failure_summary_is_sanitized_and_keeps_details_in_report():
    from types import SimpleNamespace

    from service.migration.diagnostics import failure_details

    secret = 'fixture-only-root-key'
    error = ValueError(f'upload rejected for {secret}')
    error.add_note(f'additional diagnostic for {secret}')
    report, summary = failure_details(error, SimpleNamespace(root_api_key=secret))
    assert summary == 'ValueError: upload rejected for [REDACTED_SECRET]'
    assert 'additional diagnostic for [REDACTED_SECRET]' in report
    assert secret not in report


@pytest.mark.parametrize(('job_phase', 'data_phase', 'blocked', 'backed_up', 'show_drain'), [
    ('draining', 'planning', False, False, True),
    ('interrupted', 'planning', True, False, True),
    ('interrupted', 'planning', False, False, False),
    ('interrupted', 'modifying', True, False, False),
    ('interrupted', 'planning', True, True, False),
    ('backing_up', 'planning', True, False, False),
])
def test_upgrade_preserves_only_active_legacy_drain(queue, job_phase, data_phase, blocked, backed_up, show_drain):
    from service.migration.executor import ExecutorStore
    from service.migration.maintenance import OperationKind

    gate = queue.gate
    task = str(uuid.uuid4())
    if blocked:
        gate.register_participant('old-writer')
        writing = gate.admit(participant_id='old-writer', kind=OperationKind.CONTENT_WRITE)
    gate.enter(task, mode='import')
    gate.start_import(task, 'legacy-binding')
    gate.set_outcome(task, data_phase)
    if backed_up:
        gate.record_backup_digest(task, 'legacy-backup-digest')
    gate.save_job(dict(id=task, kind='import', phase=job_phase, status='running',
                       created_at=time.time()))
    with gate._transaction() as db:
        db.execute('ALTER TABLE tasks ADD COLUMN started_at REAL')
        db.execute('UPDATE tasks SET started_at=?, drain_started_at=NULL WHERE id=?',
                   (time.time() - 6, task))

    instance_id = 'test'
    upgraded = ExecutorStore(gate.path, instance_id)
    diagnostic = upgraded.drain_diagnostics(task)
    if show_drain:
        assert diagnostic['elapsed_seconds'] >= 6
        assert diagnostic['pending_writes'] == int(blocked)
        if blocked:
            upgraded.finish_operation(writing)
        upgraded.wait_drained(task, 0)
    else:
        assert diagnostic is None
    assert ExecutorStore(gate.path, instance_id).drain_diagnostics(task) is None
