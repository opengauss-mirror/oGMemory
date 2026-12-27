import time
import uuid

import pytest
from flask import Flask

from server.migration_api import create_migration_blueprint
from server.migration_http import business_wsgi
from tests.unit.service.migration.test_merge_recovery import package

pytest_plugins = ['tests.unit.service.migration.test_instance']


@pytest.fixture
def client(instance):
    service, migration, files = instance
    service._cfg.root_api_key = 'test-root-key'
    service._cfg.role_control_enabled = True
    app = Flask(__name__)
    app.register_blueprint(create_migration_blueprint(lambda: service))
    app.add_url_rule('/business', view_func=lambda: 'business')
    app.wsgi_app = business_wsgi(app.wsgi_app, lambda: service)
    return app.test_client()


HEADERS = {'X-API-Key': 'test-root-key'}


def wait(client, identity):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        response = client.get('/api/v1/migration/jobs/' + identity, headers=HEADERS)
        assert response.status_code == 200, response.json
        job = response.json
        if job['status'] != 'running':
            return job
        time.sleep(.02)
    pytest.fail('job did not finish')


def submit(client, kind, **params):
    body = dict(kind=kind, request_id=str(uuid.uuid4()), **params)
    response = client.post('/api/v1/migration/jobs', json=body, headers=HEADERS)
    assert response.status_code == 202, response.json
    return wait(client, response.json['job_id'])


@pytest.mark.parametrize('kind', ['import', 'recover'])
def test_terminal_job_readiness_uses_global_gate(tmp_path, kind):
    from types import SimpleNamespace
    from service.migration.executor import ExecutorStore

    gate = ExecutorStore(tmp_path / 'gate.sqlite', 'instance')
    service = SimpleNamespace(
        _cfg=SimpleNamespace(root_api_key='test-root-key', role_control_enabled=True),
        _migration_participant=SimpleNamespace(store=gate),
    )
    app = Flask(__name__)
    app.register_blueprint(create_migration_blueprint(lambda: service))
    client = app.test_client()
    identity, other = str(uuid.uuid4()), str(uuid.uuid4())
    job = dict(id=identity, kind=kind, status='succeeded', phase='complete', created_at=time.time())
    if kind == 'recover':
        job['recover_task'] = str(uuid.uuid4())
    gate.save_job(job)
    gate.enter(other, mode='import')
    url = '/api/v1/migration/jobs/' + identity
    with gate.job_execution_lock(), gate.execution_lock():
        response = client.get(url, headers=HEADERS)
        assert response.status_code == 200, response.json
        assert response.json['maintenance'] is None
        assert response.json['target_ready'] is False
    gate.request_refresh(other)
    gate.reopen(other)
    response = client.get(url, headers=HEADERS)
    assert response.status_code == 200, response.json
    assert response.json['maintenance'] is None
    assert response.json['target_ready'] is True


def test_root_api_upload_preflight_import_and_snapshot_download(client, instance, tmp_path):
    service, migration, files = instance
    assert client.get('/api/v1/migration/status').status_code == 401
    assert client.get('/api/v1/migration/status', headers={'X-API-Key': 'wrong'}).status_code == 403
    content = package(tmp_path).read_bytes()
    uploaded = client.post('/api/v1/migration/uploads', data=content, content_type='application/octet-stream', headers=HEADERS)
    assert uploaded.status_code == 201, uploaded.json
    artifact = uploaded.json['artifact_id']
    preview = submit(client, 'preflight', artifact_id=artifact, archive_name='example.tar.gz')
    assert preview['status'] == 'succeeded', preview
    result = submit(client, 'import', artifact_id=artifact, preflight_id=preview['id'], maintenance_confirmed=True)
    assert result['status'] == 'succeeded', result
    assert result['archive_name'] == preview['archive_name'] == 'example.tar.gz'
    assert result['result']['outcome'] == 'succeeded'
    assert result['result']['data']['nodes']['count'] == 2
    assert result['maintenance'] is None
    # A full page of later jobs must not hide the target change.
    for _ in range(20):
        migration.gate.save_job(dict(id=str(uuid.uuid4()), kind='export', status='failed', created_at=time.time()))
    status = client.get('/api/v1/migration/status', headers=HEADERS).json
    assert all(job['id'] != result['id'] for job in status['jobs'])
    assert status['latest_successful_import_at'] == result['created_at']
    stale = client.post('/api/v1/migration/jobs', json=dict(
        kind='import', request_id=str(uuid.uuid4()), artifact_id=artifact,
        preflight_id=preview['id'], maintenance_confirmed=True), headers=HEADERS)
    assert stale.status_code == 409 and '预检已过期' in stale.json['error']
    retried = client.post('/api/v1/migration/jobs', json=dict(
        kind='import', request_id=result['id'], artifact_id=artifact,
        preflight_id=preview['id'], maintenance_confirmed=True), headers=HEADERS)
    assert retried.status_code == 202
    assert retried.json['job_id'] == result['id']
    assert service._get_shared_vector_index().count() == 4
    exported = submit(client, 'export')
    assert exported['status'] == 'succeeded', exported
    url = '/api/v1/migration/jobs/' + exported['id'] + '/download'
    assert client.get(url).status_code == 401
    downloaded = client.get(url, headers=HEADERS)
    assert downloaded.status_code == 200
    assert downloaded.data[:2] == b'\x1f\x8b'
    assert client.post(url, data={'key':'incorrect'}).status_code == 403
    form = {'key':HEADERS['X-API-Key']}
    native = client.post(url, data=form)
    assert native.data == downloaded.data
    assert native.content_length == len(downloaded.data)
    assert 'attachment' in native.headers['Content-Disposition']
    native.close()
    path = instance[1].gate.export_path(exported['id'])
    with path.open('r+b') as archive:
        archive.write(b'X')
    assert client.post(url, data=form).status_code == 400



def test_management_remains_available_while_business_is_blocked(client, instance):
    service, migration, files = instance
    gate = service._admission.store
    gate.enter('maintenance', mode='import')
    try:
        assert client.get('/business').status_code == 503
        assert client.get('/api/v1/migration/status', headers=HEADERS).status_code == 200
    finally:

        gate.wait_drained('maintenance', 2)
        gate.request_refresh('maintenance')
        gate.wait_drained('maintenance', 2)
        gate.reopen('maintenance')


@pytest.mark.parametrize('known_length', [True, False])
def test_control_body_bounded_before_json_parse(client, monkeypatch, known_length):
    import io
    original = client.application.json.loads
    def bounded(raw, *a, **kw):
        assert len(raw) <= 16 * 1024
        return original(raw, *a, **kw)
    monkeypatch.setattr(client.application.json, 'loads', bounded)
    raw = b'{"kind":"export","extra":"' + b'x' * 65536 + b'"}'
    options = {'data': raw} if known_length else {'environ_overrides': {
        'wsgi.input': io.BytesIO(raw), 'wsgi.input_terminated': True, 'CONTENT_LENGTH': ''}}
    response = client.post('/api/v1/migration/jobs', content_type='application/json', headers=HEADERS, **options)
    assert response.status_code == 413


@pytest.mark.parametrize('raw', [b'null', b'[]', b'{', b'[' * 2000])
def test_malformed_control_json_rejected(client, raw):
    assert client.post('/api/v1/migration/jobs', data=raw, content_type='application/json', headers=HEADERS).status_code == 400


def test_offline_api_is_separate_from_normal_service(client):
    assert client.get('/api/migration/status', headers=HEADERS).status_code == 404


@pytest.mark.parametrize('known_length', [True, False])
def test_upload_with_read_only_flask_limit(client, monkeypatch, known_length):
    import io

    from flask import Request
    # Flask 3.0 exposes this property without a setter.
    monkeypatch.setattr(Request, 'max_content_length', property(lambda self: 16))
    monkeypatch.setattr('server.migration_api.MAX_UPLOAD_BYTES', 32)
    for size, expected in ((24, 201), (33, 413)):
        raw = b'x' * size
        options = {'data': raw} if known_length else {'environ_overrides': {
            'wsgi.input': io.BytesIO(raw), 'wsgi.input_terminated': True, 'CONTENT_LENGTH': ''}}
        response = client.post('/api/v1/migration/uploads', content_type='application/octet-stream',
                               headers=HEADERS, **options)
        assert response.status_code == expected, response.json


def test_status_reads_gate_after_interrupted_export_cleanup(monkeypatch, request):
    from service.migration.participants import Participant

    # Let the status request perform recovery for this interrupted export.
    monkeypatch.setattr(Participant, 'start', lambda self: None)
    client = request.getfixturevalue('client')
    _, migration, _ = request.getfixturevalue('instance')
    identity = str(uuid.uuid4())
    with migration.gate.job_execution_lock(), migration.gate.execution_lock():
        migration.gate.save_job(dict(id=identity, kind='export', status='running', created_at=time.time()))
        migration.gate.enter(identity, mode='export')
    deadline = time.monotonic() + 10
    while True:
        response = client.get('/api/v1/migration/status', headers=HEADERS)
        assert response.status_code == 200
        status = response.json
        job = status['jobs'][0]
        if job['status'] != 'running':
            assert job['phase'] == 'interrupted'
            assert status['maintenance'] is None
            break
        # A concurrent participant may temporarily hold the recovery lock.
        assert time.monotonic() < deadline, status
        time.sleep(.02)
    assert migration.gate.status() is None


@pytest.mark.parametrize('fields', [
    {'kind': []}, {'kind': {}}, {'request_id': None}, {'request_id': 7},
    {'kind': 'preflight', 'artifact_id': None},
    {'kind': 'import', 'maintenance_confirmed': True, 'preflight_id': []},
    {'kind': 'recover', 'recover_task': None},
])
def test_invalid_control_fields_return_bad_request(client, fields):
    body = {'kind': 'export', 'request_id': str(uuid.uuid4()), **fields}
    response = client.post('/api/v1/migration/jobs', json=body, headers=HEADERS)
    assert response.status_code == 400


def test_export_status_and_retry_ignore_unrelated_recovery_fields(client, instance):
    from service.migration.jobs import InstanceJobs

    extra = {'recover_task': {'unexpected': 1}, 'artifact_id': 'unused'}
    job = submit(client, 'export', **extra)
    assert job['status'] == 'succeeded'
    assert job['maintenance'] is None
    assert job.get('recover_task') is job.get('artifact_id') is None
    queue = InstanceJobs(instance[1])
    queue.gate.save_job({**queue.get(job['id']), **extra})
    retried = client.post('/api/v1/migration/jobs', json={'request_id': job['id'], 'kind': 'export'},
                          headers=HEADERS)
    assert retried.status_code == 202
    assert wait(client, job['id'])['maintenance'] is None


def test_replaced_valid_upload_is_rejected_before_maintenance(client, instance, tmp_path):
    from service.migration.jobs import InstanceJobs
    from tests.migration_support import write_described_package
    from tests.unit.service.migration.test_engine import node

    _, migration, _ = instance
    queue = InstanceJobs(migration)
    with package(tmp_path).open('rb') as stream:
        artifact = queue.upload(stream)['artifact_id']
    preview = submit(client, 'preflight', artifact_id=artifact)
    assert preview['status'] == 'succeeded'
    replacement = tmp_path / 'replacement.tar.gz'
    write_described_package(replacement, {'nodes': [node()], 'archives': [], 'relations': []},
                            source_backend='agfs', source_version='different')
    replacement.replace(queue.artifact(artifact))
    job = submit(client, 'import', artifact_id=artifact, preflight_id=preview['id'],
                 maintenance_confirmed=True)
    assert job['status'] == 'failed' and 'differs from preflight' in job['error']
    assert migration.gate.outcome(job['id']) is None
    assert migration.gate.status() is None


def test_get_job_and_status_while_sqlite_writer_holds_uncommitted_progress(client, instance):
    from service.migration.jobs import InstanceJobs

    _, migration, _ = instance
    queue = InstanceJobs(migration)
    job_id = str(uuid.uuid4())
    queue.gate.save_job(dict(id=job_id, kind='export', status='running', phase='queued', created_at=time.time()))
    with queue.gate._transaction() as writer:
        writer.execute("UPDATE migration_jobs SET body=json_set(body,'$.phase','exporting') WHERE id=?", (job_id,))
        job = client.get('/api/v1/migration/jobs/' + job_id, headers=HEADERS)
        assert job.status_code == 200 and job.json['phase'] == 'queued'
        status = client.get('/api/v1/migration/status', headers=HEADERS)
        assert status.status_code == 200 and status.json['jobs'][0]['phase'] == 'queued'
    assert client.get('/api/v1/migration/jobs/' + job_id, headers=HEADERS).json['phase'] == 'interrupted'


@pytest.mark.parametrize("unknown_user", [False, True])
def test_invalid_export_directory_is_a_configuration_error(client, instance, tmp_path, unknown_user):
    cfg = instance[0]._cfg
    destination = tmp_path / 'not-a-directory'
    destination.touch()
    cfg.migration_export_directory = "~nonexistent-ogmemory-user/exports" if unknown_user else str(destination)
    response = client.post('/api/v1/migration/jobs', headers=HEADERS, json={
        'kind': 'export', 'request_id': str(uuid.uuid4())})
    assert response.status_code == 400
    assert '导出目录' in response.json['error']
    assert client.get('/api/v1/migration/status', headers=HEADERS).status_code == 200


def test_invalid_upload_is_actionable_without_losing_diagnostics(client, instance):
    uploaded = client.post('/api/v1/migration/uploads', headers=HEADERS,
                           content_type='application/octet-stream', data=b'not a migration archive')
    job = submit(client, 'preflight', artifact_id=uploaded.json['artifact_id'], archive_name='broken.tar.gz')
    assert job['status'] == 'failed' and job['error_action'] == 'replace_archive'
    assert '重新选择文件' in job['error_hint']
    assert 'invalid or truncated archive' in job['error']

    artifact = uploaded.json['artifact_id']
    path = instance[1].gate.jobs_path / f'upload-{artifact}.tar.gz'
    # Receipt publication precedes cleanup in the worker thread.
    deadline = time.monotonic() + 2
    while path.exists() and time.monotonic() < deadline:
        time.sleep(.01)
    assert not path.exists()
    replay = client.post('/api/v1/migration/jobs', headers=HEADERS, json={
        'kind': 'preflight', 'request_id': job['id'], 'artifact_id': artifact,
    })
    assert replay.status_code == 202
    assert replay.json['job_id'] == job['id']
    assert wait(client, job['id'])['error_action'] == 'replace_archive'


def test_target_preflight_failure_retains_upload(client, instance, monkeypatch):
    from service.migration.instance import InstanceMigration
    from service.migration.rebuild import TargetVectorProjectionMismatch

    def unavailable(self, source):
        raise TargetVectorProjectionMismatch('target index unavailable')

    monkeypatch.setattr(InstanceMigration, 'preview', unavailable)
    uploaded = client.post('/api/v1/migration/uploads', headers=HEADERS,
                           content_type='application/octet-stream', data=b'reusable')
    artifact = uploaded.json['artifact_id']
    job = submit(client, 'preflight', artifact_id=artifact)
    assert job['status'] == 'failed'
    assert job['error_hint'] == TargetVectorProjectionMismatch.hint
    assert (instance[1].gate.jobs_path / f'upload-{artifact}.tar.gz').read_bytes() == b'reusable'


def test_root_drain_diagnostics_reports_current_blockers(client, instance, monkeypatch):
    import os
    from service.migration.maintenance import OperationKind

    service, migration, _ = instance
    assert service._drain_service_resources(lambda: 5.0)
    monkeypatch.setattr(service._migration_participant, 'pause', lambda: True)
    gate = migration.gate
    identity = str(uuid.uuid4())
    gate.register_participant('writer')
    gate.register_participant('reader')
    writing = gate.admit(participant_id='writer', kind=OperationKind.CONTENT_WRITE)
    reading = gate.admit(participant_id='reader')
    gate.enter(identity, mode='import')
    gate.start_import(identity, 'binding')
    job = dict(id=identity, kind='import', phase='draining', status='running', created_at=time.time())
    gate.save_job(job)
    status_path = '/api/v1/migration/status'
    job_path = '/api/v1/migration/jobs/' + identity
    try:
        # A held executor lease makes this the same state as live polling.
        with gate.job_execution_lock():
            with gate._transaction() as db:
                db.execute("UPDATE tasks SET drain_started_at=? WHERE id=?", (time.time() - 6, identity))
            assert client.get(status_path).status_code == 401
            for path in (status_path, job_path):
                state = client.get(path, headers=HEADERS).json['maintenance']
                drain = state['drain']
                assert drain['elapsed_seconds'] >= 6
                assert drain['pending_writes'] == 1
                participants = {entry['id']: entry['pid'] for entry in drain['pending_participants']}
                assert participants['writer'] == participants['reader'] == os.getpid()

            gate.save_job({**job, 'phase': 'interrupted', 'status': 'failed'})
            recover_id = str(uuid.uuid4())
            gate.save_job(dict(id=recover_id, kind='recover', recover_task=identity, phase='queued',
                               status='running', created_at=time.time()))
            for path in (status_path, job_path, '/api/v1/migration/jobs/' + recover_id):
                assert client.get(path, headers=HEADERS).json['maintenance']['drain']['pending_writes'] == 1

            gate.finish_operation(writing)
            gate.acknowledge('writer', identity, 'drain')
            drain = client.get(job_path, headers=HEADERS).json['maintenance']['drain']
            assert drain['pending_writes'] == 0
            assert 'writer' not in {entry['id'] for entry in drain['pending_participants']}
            # The persisted wait ends even if the job receipt still shows an interrupted drain.
            gate.finish_operation(reading)
            gate.wait_drained(identity, 3)
            assert 'drain' not in client.get(job_path, headers=HEADERS).json['maintenance']
            assert 'drain' not in client.get(status_path, headers=HEADERS).json['maintenance']
    finally:
        gate.finish_operation(writing)
        gate.finish_operation(reading)
        gate.remove_participant('writer')
        gate.remove_participant('reader')
        gate.wait_drained(identity, 3)
        gate.request_refresh(identity)
        gate.wait_drained(identity, 3)
        gate.reopen(identity)


@pytest.mark.parametrize('mismatch', ['missing_projection', 'extra_projection'])
def test_target_vector_mismatch_has_retry_guidance(client, instance, tmp_path, mismatch):
    from dataclasses import replace

    service, migration, _ = instance
    archive = package(tmp_path)
    migration.merge(archive, task='seed-index')
    vector = service._get_shared_vector_index()
    record = next(iter(vector.iter_records()))
    if mismatch == 'missing_projection':
        vector.delete([record.id])
    else:
        vector.upsert([replace(record, id='extra-vector')])
    upload = client.post('/api/v1/migration/uploads', headers=HEADERS,
                         content_type='application/octet-stream', data=archive.read_bytes())
    job = submit(client, 'preflight', artifact_id=upload.json['artifact_id'])
    assert job['status'] == 'failed'
    assert job['artifact_id'] == upload.json['artifact_id']
    assert job.get('error_action') != 'replace_archive'
    assert job['error_summary'].startswith('TargetVectorProjectionMismatch:')
    assert job['error_summary'] in job['error']
    assert '等待完成后重新预检' in job['error_hint']
    assert '修复目标向量索引后重新预检' in job['error_hint']
    assert job['maintenance'] is None


def test_job_labels_shared_skip_for_current_and_historical_receipts(client, instance):
    from service.migration.space_reasons import SpaceSkipReason

    gate = instance[1].gate
    for index, reason in enumerate([*SpaceSkipReason, 'future_reason']):
        identity = str(uuid.uuid4())
        code = reason.value if isinstance(reason, SpaceSkipReason) else reason
        selection = {'action': 'skipped', 'spaces': 2, 'reason': code}
        gate.save_job(dict(id=identity, kind='import', status='succeeded', phase='complete',
                           created_at=time.time() + index, result={'shared_spaces': selection}))
        status = client.get('/api/v1/migration/status', headers=HEADERS).json
        job = client.get('/api/v1/migration/jobs/' + identity, headers=HEADERS).json
        listed = next(entry for entry in status['jobs'] if entry['id'] == identity)
        assert listed['result'] == job['result']
        assert job['result']['shared_spaces'] == selection
        if isinstance(reason, SpaceSkipReason):
            assert job['result']['shared_space_reason'] == reason.labels
        else:
            assert 'shared_space_reason' not in job['result']
        assert gate.get_job(identity)['result'] == {'shared_spaces': selection}
