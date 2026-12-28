"""Durable migration jobs shared by the normal server's local worker processes."""
import logging
import os
from pathlib import Path
import threading
import time
import uuid

from service.migration.confirmation import PreflightConfirmation
from service.migration.durability import sync_directory_and_parent
from service.migration.executor import job_binding, target_job_result
from service.migration.maintenance import MaintenanceError
from service.migration.package import InvalidArchive, PackageError
from service.migration.rebuild import TargetVectorProjectionMismatch
from service.migration.space_reasons import SpaceSkipReason

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 10 * 1024**3


class InstanceJobs:
    def __init__(self, migration):
        self.migration = migration
        self.gate = migration.gate
        self.root = self.gate.jobs_path
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    @property
    def export_directory(self):
        configured = getattr(self.migration.cfg, 'migration_export_directory', None)
        return Path(configured) if configured else self.root

    def get(self, identity):
        return self.gate.get_job(str(uuid.UUID(identity)))

    @staticmethod
    def _describe_job(job):
        result = job.get('result') or {}
        selection = result.get('shared_spaces') or {}
        labels = SpaceSkipReason.describe(selection.get('reason'))
        if labels:
            job['result'] = {**result, 'shared_space_reason': labels}
        return job

    def maintenance(self, task=None):
        active = self.gate.status(task)
        if not active:
            return None
        state = {key: active[key] for key in ('id', 'mode', 'phase')}
        if active['mode'] == 'import':
            outcome = self.gate.outcome(active['id'])
            phase = outcome['phase'] if outcome else None
            state.update(data_phase=phase, modified=phase in {'modifying', 'succeeded', 'restored'})
            drain = self.gate.drain_diagnostics(active['id'])
            if drain is not None:
                state['drain'] = drain
        return state

    def _refresh_interrupted_jobs(self):
        self.gate.retire_interrupted_exports()
        self.gate.repair_interrupted_target_jobs()

    def get_after_recovery(self, identity):
        self._refresh_interrupted_jobs()
        return self._describe_job(self.get(identity))

    def recent(self):
        self._refresh_interrupted_jobs()
        return [self._describe_job(job) for job in self.gate.recent_jobs()]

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

    def submit(self, kind, *, identity, artifact=None, recover_task=None, confirmation=None, archive_name=None,
               authorize=lambda: None, **preflight_fields):
        confirmation = PreflightConfirmation.resolve(confirmation, preflight_fields)
        identity = str(uuid.UUID(identity))
        if kind not in {'export', 'preflight', 'import', 'recover'}:
            raise PackageError('unknown migration operation')
        artifact, recover_task = job_binding(kind, artifact, recover_task)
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
            # Replay a durable receipt even when its rejected upload has been removed.
            # Resolve new inputs under the same lease that protects preflight cleanup.
            source = self.artifact(artifact) if kind in {'preflight', 'import'} else None
            if kind == 'import' and confirmation.preflight_created_at is not None:
                if confirmation.preflight_created_at < self.gate.latest_successful_import_at():
                    raise MaintenanceError('目标已完成新的导入，原预检已过期，请重新预检迁移包。')
            if archive_name and kind in {'preflight', 'import'}:
                job['archive_name'] = archive_name
            if kind == 'export':
                try:
                    directory = self.export_directory.expanduser().resolve()
                    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                except (OSError, RuntimeError) as exc:
                    raise PackageError('无法使用服务端导出目录，请检查路径及服务进程的权限。') from exc
                job['export_directory'] = str(directory)
                if getattr(self.migration.cfg, 'migration_export_directory', None):
                    # Multiple workspaces may publish the same request ID to a shared directory.
                    job['export_artifact_id'] = str(uuid.uuid4())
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
                destination = self.gate.export_path(task)
                result = self.migration.export(destination, task=task, progress=progress)
                result['export_path'] = str(destination)
            elif kind == 'preflight':
                progress(phase='validating')
                result = {**self.migration.preview(source), 'artifact_id': job['artifact_id']}
            elif kind == 'import':
                result = self.migration.merge(source, task=task, progress=progress,
                                              confirmation=PreflightConfirmation.from_job(job))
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
            from service.migration.diagnostics import add_export_error_hint, failure_details
            try:
                diagnostic, summary = failure_details(exc, self.migration.cfg)
            except Exception:
                diagnostic = summary = 'Migration failed; diagnostic unavailable.'
            logger.error('migration job_id=%s kind=%s phase=%s failed: %s',
                         job['id'], job['kind'], job['phase'], diagnostic)
            job.update(status='failed', error=diagnostic, error_summary=summary)
            invalid_preflight_archive = job['kind'] == 'preflight' and isinstance(exc, InvalidArchive)
            if invalid_preflight_archive:
                job['error_action'] = 'replace_archive'
                job['error_hint'] = '迁移包无法读取或校验未通过，请重新选择文件。'
            if isinstance(exc, TargetVectorProjectionMismatch):
                job['error_hint'] = exc.hint
            add_export_error_hint(job, exc)
            self.gate.save_job(job)
            if invalid_preflight_archive:
                try:
                    source.unlink(missing_ok=True)
                    sync_directory_and_parent(source.parent)
                except OSError:
                    logger.warning('Could not clean invalid migration upload for job %s', job['id'])
        finally:
            lease.__exit__(None, None, None)
