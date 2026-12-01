"""Durable migration jobs shared by the normal server's local worker processes."""
import logging
import threading
import time
import uuid

from service.migration.maintenance import MaintenanceError
from service.migration.package import PackageError

logger = logging.getLogger(__name__)


class InstanceJobs:
    def __init__(self, migration):
        self.migration = migration
        self.gate = migration.gate
        self.gate.jobs_path.mkdir(parents=True, exist_ok=True, mode=0o700)

    def get(self, identity):
        return self.gate.get_job(str(uuid.UUID(identity)))

    def get_after_recovery(self, identity):
        self.gate.retire_interrupted_exports()
        return self.get(identity)

    def recent(self):
        self.gate.retire_interrupted_exports()
        return self.gate.recent_jobs()

    def _existing(self, identity):
        try:
            previous = self.gate.get_job(identity)
        except FileNotFoundError:
            return None
        if previous['kind'] != 'export':
            raise PackageError('request identity is already bound to another operation')
        return previous

    def submit_export(self, *, identity, authorize=lambda: None):
        identity = str(uuid.UUID(identity))
        previous = self._existing(identity)
        if previous:
            if previous['status'] == 'running':
                return self.get_after_recovery(identity)
            return previous
        lease = self.gate.job_execution_lock()
        try:
            lease.__enter__()
        except OSError as exc:
            raise MaintenanceError('another migration task is running') from exc
        job = dict(id=identity, kind='export', status='running', phase='queued', created_at=time.time())
        try:
            previous = self._existing(identity)
            if previous:
                lease.__exit__(None, None, None)
                return previous
            self.gate.save_job(job)
            thread = threading.Thread(target=self._run, args=(job, authorize, lease), daemon=True)
            thread.start()
        except BaseException:
            lease.__exit__(None, None, None)
            raise
        return dict(job)

    def _run(self, job, authorize, lease):
        def progress(**fields):
            job.update(fields)
            self.gate.save_job(job)

        destination = self.gate.export_path(job['id'])
        try:
            authorize()
            task = job['id']
            result = self.migration.export(destination, task=task, progress=progress)
            job.update(status='succeeded', phase='complete', result=result)
            self.gate.save_job(job)
        except Exception as exc:
            # Failed jobs remain eligible for artifact cleanup even if export
            # raised after publication and never returned a result.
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
