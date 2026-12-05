"""Durable migration jobs shared by the normal server's local worker processes."""
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass

from service.migration.durability import sync_directory_and_parent
from service.migration.executor import job_binding, target_job_result
from service.migration.maintenance import MaintenanceError
from service.migration.package import PackageError

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 10 * 1024**3


@dataclass(frozen=True)
class PreflightConfirmation:
    expected_sha256: str | None = None
    shared_selection: dict | None = None
    preflight_created_at: float | None = None

    @classmethod
    def from_preview(cls, preview):
        result = preview.get('result') or {}
        if not result.get('archive_sha256'):
            raise PackageError('请重新预检以确认迁移包摘要。')
        return cls(result['archive_sha256'], result.get('shared_spaces'), preview['created_at'])

    @classmethod
    def from_job(cls, job):
        return cls(job.get('expected_sha256'), job.get('shared_selection'))

    def fields(self):
        fields = {'expected_sha256': self.expected_sha256}
        if self.shared_selection is not None:
            fields['shared_selection'] = self.shared_selection
        return fields

    def check_replay(self, previous):
        if self.expected_sha256 is not None and previous.expected_sha256 not in (None, self.expected_sha256):
            raise PackageError('request identity is already bound to another preflight digest')
        if previous.shared_selection != self.shared_selection:
            raise PackageError('request identity is already bound to another shared-space selection')


class InstanceJobs:
    def __init__(self, migration):
        self.migration = migration
        self.gate = migration.gate
        self.root = self.gate.jobs_path
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def get(self, identity):
        return self.gate.get_job(str(uuid.UUID(identity)))

    def _refresh_interrupted_jobs(self):
        self.gate.retire_interrupted_exports()
        self.gate.repair_interrupted_target_jobs()

    def get_after_recovery(self, identity):
        self._refresh_interrupted_jobs()
        return self.get(identity)

    def recent(self):
        self._refresh_interrupted_jobs()
        return self.gate.recent_jobs()

    def artifact(self, identity):
        path = self.root / f'upload-{uuid.UUID(identity)}.tar.gz'
        if not path.is_file():
            raise FileNotFoundError('uploaded package does not exist')
        return path

    def upload(self, stream):
        identity = str(uuid.uuid4())
        path = self.root / f'upload-{identity}.tar.gz'
        size = 0
        try:
            with path.open('xb') as output:
                os.chmod(path, 0o600)
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise PackageError('migration package exceeds upload limit')
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            sync_directory_and_parent(path.parent)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return {'artifact_id': identity, 'size': size}

    def _existing(self, identity, kind, artifact, recover_task, confirmation):
        try:
            previous = self.get(identity)
        except FileNotFoundError:
            return None
        if (previous['kind'], previous.get('artifact_id'), previous.get('recover_task')) != (kind, artifact, recover_task):
            raise PackageError('request identity is already bound to another operation')
        confirmation.check_replay(PreflightConfirmation.from_job(previous))
        return previous

    def submit(self, kind, *, identity, artifact=None, recover_task=None, confirmation=None,
               authorize=lambda: None, **preflight_fields):
        if confirmation is None:
            confirmation = PreflightConfirmation(**preflight_fields)
        elif preflight_fields:
            raise TypeError('pass either confirmation or individual preflight fields')
        identity = str(uuid.UUID(identity))
        if kind not in {'export', 'preflight', 'import', 'recover'}:
            raise PackageError('unknown migration operation')
        artifact, recover_task = job_binding(kind, artifact, recover_task)
        source = self.artifact(artifact) if kind in {'preflight', 'import'} else None
        if kind == 'recover':
            original = self.get(recover_task)
            if original['kind'] != 'import':
                raise PackageError('only an import task can be recovered')
            recover_task = original['id']
            artifact = original['artifact_id']
        previous = self._existing(identity, kind, artifact, recover_task, confirmation)
        if previous:
            if previous['status'] == 'running':
                return self.get_after_recovery(identity)
            return previous
        lease = self.gate.job_execution_lock()
        try:
            lease.__enter__()
        except OSError as exc:
            raise MaintenanceError('another migration task is running') from exc
        job = dict(id=identity, kind=kind, artifact_id=artifact, recover_task=recover_task,
                   **confirmation.fields(), status='running', phase='queued', created_at=time.time())
        try:
            previous = self._existing(identity, kind, artifact, recover_task, confirmation)
            if previous:
                lease.__exit__(None, None, None)
                return previous
            if kind == 'import' and confirmation.preflight_created_at is not None:
                if confirmation.preflight_created_at < self.gate.latest_successful_import_at():
                    raise MaintenanceError('目标已完成新的导入，原预检已过期，请重新预检迁移包。')
            self.gate.save_job(job)
            thread = threading.Thread(target=self._run, args=(job, source, authorize, lease), daemon=True)
            thread.start()
        except BaseException:
            lease.__exit__(None, None, None)
            raise
        return dict(job)

    def submit_export(self, *, identity, authorize=lambda: None):
        return self.submit('export', identity=identity, authorize=authorize)

    def _run(self, job, source, authorize, lease):
        authorized_write = False
        def progress(**fields):
            nonlocal authorized_write
            if fields.get('phase') == 'merging' and not authorized_write:
                authorize()
                authorized_write = True
            if fields.get('phase') == 'draining':
                job['maintenance_started_at'] = time.time()
            job.update(fields)
            self.gate.save_job(job)
        try:
            authorize()
            kind, task = job['kind'], job['id']
            if kind == 'export':
                result = self.migration.export(self.gate.export_path(task), task=task, progress=progress)
            elif kind == 'preflight':
                progress(phase='validating')
                result = {**self.migration.preview(source), 'artifact_id': job['artifact_id']}
            elif kind == 'import':
                result = self.migration.merge(source, task=task, progress=progress,
                                              **PreflightConfirmation.from_job(job).fields())
            else:
                result = self.migration.recover(task=job['recover_task'], progress=progress)
            if kind in {'import', 'recover'}:
                result = target_job_result(result)
            job.update(status='succeeded', phase='complete', result=result)
            self.gate.save_job(job)
        except Exception as exc:
            if job['kind'] in {'import', 'recover'} and job['status'] == 'succeeded':
                # The gate already holds the terminal result. Leave the running receipt
                # recoverable instead of downgrading a committed target operation to failed.
                logger.warning('Could not save terminal migration receipt for job %s (%s)',
                               job['id'], type(exc).__name__)
                return
            job.pop('result', None)
            from service.migration.diagnostics import _failure_diagnostic
            try:
                diagnostic = _failure_diagnostic(exc, self.migration.cfg)
            except Exception:
                diagnostic = 'Migration failed; diagnostic unavailable.'
            logger.error('migration job_id=%s kind=%s phase=%s failed: %s',
                         job['id'], job['kind'], job['phase'], diagnostic)
            job.update(status='failed', error=diagnostic)
            self.gate.save_job(job)
        finally:
            lease.__exit__(None, None, None)
