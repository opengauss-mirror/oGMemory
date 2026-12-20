"""CLI uses the same ROOT API and persistent jobs as the viewer."""
import hashlib
import json
import uuid

import httpx
import pytest

from cli.commands.migration import MigrationClient, OfflineMigrationClient, execute, run
from cli.main import build_parser


def arguments(*args):
    return build_parser().parse_args(['migration', *args])


def test_import_requires_confirmation_before_network():
    with pytest.raises(ValueError, match='--yes'):
        execute(arguments('import', '--preflight-id', str(uuid.uuid4())), MigrationClient(None))


def test_import_reuses_preflight_artifact_and_request_identity():
    preview_id, request_id = str(uuid.uuid4()), str(uuid.uuid4())
    calls = []
    def handle(request):
        calls.append(request)
        if request.method == 'GET':
            return httpx.Response(200, json={'id': preview_id, 'kind': 'preflight', 'status': 'succeeded', 'artifact_id': 'fixed-package'})
        body = json.loads(request.content)
        assert body == {'kind': 'import', 'request_id': request_id, 'preflight_id': preview_id,
                        'artifact_id': 'fixed-package', 'maintenance_confirmed': True}
        return httpx.Response(202, json={'job_id': request_id})
    with httpx.Client(base_url='http://test/api/v1/migration/', transport=httpx.MockTransport(handle)) as client:
        result = execute(arguments('--request-id', request_id, '--no-wait', 'import', '--preflight-id', preview_id, '--yes'), MigrationClient(client))
    assert result['job_id'] == request_id
    assert len(calls) == 2


def test_upload_streams_package_and_submits_preflight(tmp_path):
    path = tmp_path / 'source.gz'
    path.write_bytes(b'abc' * 500000)
    calls = []
    def handle(request):
        calls.append(request.url.path)
        if request.url.path.endswith('/uploads'):
            assert request.headers['content-type'] == 'application/octet-stream'
            assert request.content == path.read_bytes()
            return httpx.Response(201, json={'artifact_id': 'uploaded'})
        assert json.loads(request.content)['artifact_id'] == 'uploaded'
        return httpx.Response(202, json={'job_id': 'task'})
    with httpx.Client(base_url='http://test/api/v1/migration/', transport=httpx.MockTransport(handle)) as client:
        execute(arguments('--no-wait', 'preflight', str(path)), MigrationClient(client))
    assert calls == ['/api/v1/migration/uploads', '/api/v1/migration/jobs']


@pytest.mark.parametrize('payload', [b'complete', b'truncated', b'complete-extra'])
def test_download_publishes_only_verified_bytes(tmp_path, payload):
    job = {'id': str(uuid.uuid4()), 'kind': 'export', 'status': 'succeeded', 'result': {
        'archive_bytes': 8, 'archive_sha256': hashlib.sha256(b'complete').hexdigest()}}
    path = tmp_path / 'export.gz'
    with httpx.Client(base_url='http://test/', transport=httpx.MockTransport(lambda _: httpx.Response(200, content=payload))) as client:
        api = MigrationClient(client)
        if payload == b'complete':
            api.download(job, path)
            assert path.read_bytes() == payload
            with pytest.raises(FileExistsError):
                api.download(job, path)
            assert path.read_bytes() == payload
        else:
            with pytest.raises(ValueError):
                api.download(job, path)
            assert not path.exists()
    assert not list(tmp_path.glob('.ogmem-download-*'))


@pytest.mark.parametrize('client_type', [MigrationClient, OfflineMigrationClient])
def test_lost_submission_reports_only_a_known_identity(capsys, client_type):
    identity = str(uuid.uuid4())
    def fail(request):
        raise httpx.ReadTimeout('response lost')
    with httpx.Client(base_url='http://test/', transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(httpx.ReadTimeout):
            client_type(client).submit('export', identity if client_type is MigrationClient else None)
    error = capsys.readouterr().err
    assert error == (f'task_id={identity}\n' if client_type is MigrationClient else '')


def test_wait_timeout_does_not_resubmit_or_cancel():
    identity = str(uuid.uuid4())
    calls = []
    def handle(request):
        calls.append(request.method)
        return httpx.Response(200, json={'status': 'running', 'phase': 'backing_up'})
    with httpx.Client(base_url='http://test/', transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(TimeoutError, match=identity):
            MigrationClient(client).wait(identity, 0)
    assert calls == ['GET']


def test_root_key_required_and_provider_url_not_used(monkeypatch, capsys):
    monkeypatch.delenv('OGMEM_ROOT_API_KEY', raising=False)
    monkeypatch.setenv('OGMEM_BASE_URL', 'https://llm.invalid')
    assert run(arguments('status')) == 1
    assert 'OGMEM_ROOT_API_KEY' in capsys.readouterr().err


from tests.unit.server.test_migration_api import client as client
from tests.unit.service.migration.test_instance import instance as instance


def test_cli_live_service_roundtrip_and_status_download(client, instance, tmp_path):
    from service.migration.package import open_package
    from tests.unit.service.migration.test_merge_recovery import package
    source = package(tmp_path)
    with httpx.Client(base_url='http://test/api/v1/migration/', headers={'X-API-Key': 'test-root-key'},
                      transport=httpx.WSGITransport(app=client.application)) as transport:
        api = MigrationClient(transport)
        preview = execute(arguments('preflight', str(source)), api)
        assert preview['status'] == 'succeeded'
        imported = execute(arguments('import', '--preflight-id', preview['id'], '--yes'), api)
        assert imported['status'] == 'succeeded'
        assert imported['result']['data']['nodes']['count'] == 2
        output = tmp_path / 'export.gz'
        exported = execute(arguments('export', '--output', str(output)), api)
        assert exported['status'] == 'succeeded'
        second = tmp_path / 'download.gz'
        execute(arguments('status', exported['id'], '--output', str(second)), api)
        assert second.read_bytes() == output.read_bytes()
        with open_package(second) as archive:
            assert len(list(archive.records('nodes'))) == 2
        assert instance[0]._get_shared_vector_index().count() == 4


def test_cli_recovers_interrupted_real_instance(client, instance, tmp_path, monkeypatch):
    from service.migration.jobs import InstanceJobs
    from service.migration.rebuild import Rebuilder
    from tests.unit.service.migration.test_merge_recovery import package
    service, migration, _ = instance
    queue = InstanceJobs(migration)
    with package(tmp_path).open('rb') as source:
        artifact = queue.upload(source)['artifact_id']
    original = str(uuid.uuid4())
    queue.gate.save_job({'id': original, 'kind': 'import', 'artifact_id': artifact, 'status': 'running', 'created_at': 0})
    verify = Rebuilder.verify
    def interrupt(*args):
        raise KeyboardInterrupt()
    monkeypatch.setattr(Rebuilder, 'verify', interrupt)
    with pytest.raises(KeyboardInterrupt):
        migration.merge(queue.artifact(artifact), task=original)
    monkeypatch.setattr(Rebuilder, 'verify', verify)
    with httpx.Client(base_url='http://test/api/v1/migration/', headers={'X-API-Key': 'test-root-key'},
                      transport=httpx.WSGITransport(app=client.application)) as transport:
        result = execute(arguments('recover', original, '--yes'), MigrationClient(transport))
    assert result['status'] == 'succeeded'
    assert result['result']['outcome'] == 'restored'
    assert service._get_shared_vector_index().count() == 0


def test_failed_export_preserves_error_report_without_downloading(tmp_path):
    identity = str(uuid.uuid4())
    calls = []
    def handle(request):
        calls.append(request.url.path)
        if request.method == 'POST':
            return httpx.Response(202, json={'job_id': identity})
        return httpx.Response(200, json={'id': identity, 'kind': 'export', 'status': 'failed',
                                       'phase': 'snapshotting', 'error': 'source unavailable'})
    output = tmp_path / 'failed.gz'
    with httpx.Client(base_url='http://test/', transport=httpx.MockTransport(handle)) as client:
        job = execute(arguments('export', '--output', str(output)), MigrationClient(client))
    assert job['error'] == 'source unavailable'
    assert not output.exists()
    assert not any(path.endswith('/download') for path in calls)


def test_preflight_retry_reuses_task_and_rejects_changed_package(client, tmp_path):
    from tests.unit.service.migration.test_merge_recovery import package
    source = package(tmp_path)
    request_id = str(uuid.uuid4())
    args = arguments('--request-id', request_id, 'preflight', str(source))
    with httpx.Client(base_url='http://test/api/v1/migration/', headers={'X-API-Key': 'test-root-key'},
                      transport=httpx.WSGITransport(app=client.application)) as transport:
        api = MigrationClient(transport)
        first = execute(args, api)
        assert first['status'] == 'succeeded'
        second = execute(args, api)
        assert second['id'] == first['id']
        assert second['artifact_id'] == first['artifact_id']
        assert len(api.request('GET', 'status')['jobs']) == 1
        source.write_bytes(b'another package')
        with pytest.raises(ValueError, match='package differs'):
            execute(args, api)
        assert len(api.request('GET', 'status')['jobs']) == 1


def test_cli_wait_prints_drain_blockers(capsys, monkeypatch):
    identity = str(uuid.uuid4())
    monkeypatch.setattr('cli.commands.migration.time.sleep', lambda _: None)
    running = {'status': 'running', 'phase': 'draining', 'maintenance': {'drain': {
        'pending_participants': [{'id': 'writer', 'pid': 42}], 'pending_writes': 3, 'elapsed_seconds': 8,
    }}}
    responses = iter([running, {'status': 'succeeded', 'phase': 'complete'}])
    with httpx.Client(base_url='http://test/', transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=next(responses)))) as client:
        assert MigrationClient(client).wait(identity, 1)['status'] == 'succeeded'
    assert 'waiting 8s; pending write registrations: 3; participants awaiting acknowledgement: writer (PID 42)' in capsys.readouterr().err


def test_cli_bad_package_keeps_json_and_prints_action_on_stderr(client, tmp_path, monkeypatch, capsys):
    archive = tmp_path / 'broken.tar.gz'
    archive.write_bytes(b'not a migration archive')
    transport = httpx.WSGITransport(app=client.application)
    client_class = httpx.Client
    monkeypatch.setenv('OGMEM_ROOT_API_KEY', 'test-root-key')
    monkeypatch.setattr('httpx.Client', lambda **kwargs: client_class(transport=transport, **kwargs))

    assert run(arguments('--base-url', 'http://test', 'preflight', str(archive))) == 1
    output = capsys.readouterr()
    job = json.loads(output.out)
    assert job['status'] == 'failed'
    assert job['error_action'] == 'replace_archive'
    assert job['error_summary'] == 'InvalidArchive: invalid or truncated archive'
    assert job['error_summary'] in output.err
    assert job['error_hint'] in output.err
    assert 'service.migration.jobs._run' not in output.err


@pytest.mark.parametrize(('kind', 'action', 'notice'), [
    ('preflight', 'import', 'Shared spaces to import: 2'),
    ('preflight', 'skipped', 'Shared spaces to skip (entire batch): 2'),
    ('import', 'import', 'Shared spaces imported: 2'),
    ('import', 'skipped', 'Ordinary memory import completed. Shared spaces skipped (entire batch): 2'),
])
def test_cli_shared_space_summary_preserves_success_json(kind, action, notice, capsys, monkeypatch):
    identity = str(uuid.uuid4())
    reason = 'target_source_authority_changed' if action == 'skipped' else None
    result = {'shared_spaces': {'spaces': 2, 'action': action, 'reason': reason}}
    if reason:
        result['shared_space_reason'] = {'en': 'authorization on the target has changed'}
    job = {'id': identity, 'kind': kind, 'status': 'succeeded', 'result': result}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=job))
    client_class = httpx.Client
    monkeypatch.setenv('OGMEM_ROOT_API_KEY', 'test-root-key')
    monkeypatch.setattr('httpx.Client', lambda **kwargs: client_class(transport=transport, **kwargs))

    assert run(arguments('--base-url', 'http://test', 'status', identity)) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == job
    assert notice in output.err
    if reason:
        assert 'authorization on the target has changed' in output.err


def test_offline_cli_round_trip_uses_standalone_api(tmp_path, monkeypatch, capsys):
    from server.migration_server import create_app
    from tests.unit.service.migration.test_server import Service, cfg

    class ArchiveService(Service):
        def export(self, destination, progress):
            report = super().export(destination, progress)
            data = destination.read_bytes()
            return {**report, 'archive_bytes': len(data), 'archive_sha256': hashlib.sha256(data).hexdigest()}

        def restore(self, source, progress):
            assert source.read_bytes() == b'package'
            return super().restore(source, progress)

    monkeypatch.delenv('OGMEM_MIGRATION_API_KEY', raising=False)
    monkeypatch.setenv('OGMEM_ROOT_API_KEY', 'test-secret')
    app = create_app(cfg(), tmp_path / 'workspace', maintenance_confirmed=True, service=ArchiveService())
    client_class = httpx.Client
    transport = httpx.WSGITransport(app=app)
    monkeypatch.setattr('httpx.Client', lambda **kwargs: client_class(transport=transport, **kwargs))

    def command(*args):
        assert run(arguments('--offline', '--base-url', 'http://test', *args)) == 0
        output = capsys.readouterr()
        job = json.loads(output.out)
        assert job['status'] == 'succeeded'
        assert f"task_id={job['id']}" in output.err
        return job

    archive = tmp_path / 'memory.tar.gz'
    command('--maintenance-confirmed', 'export', '--output', str(archive))
    preflight = command('--maintenance-confirmed', 'preflight', str(archive))
    command('import', '--preflight-id', preflight['id'], '--yes')


@pytest.mark.parametrize(('flags', 'action', 'message'), [
    ([], ['export', '--output', 'out.gz'], '--maintenance-confirmed'),
    (['--request-id', str(uuid.uuid4())], ['preflight', 'in.gz'], '--request-id'),
    ([], ['recover', str(uuid.uuid4()), '--yes'], 'online migration service'),
])
def test_offline_rejects_unsupported_or_unconfirmed_requests_before_io(flags, action, message):
    with pytest.raises(ValueError, match=message):
        execute(arguments('--offline', *flags, *action), OfflineMigrationClient(None))
