"""Durable migration jobs shared by the normal server's local worker processes."""
import json
import logging
import os
import sqlite3
import threading
import time
import uuid

from service.migration.durability import sync_directory_and_parent
from service.migration.maintenance import MaintenanceError, sqlite_lock_contended
from service.migration.package import PackageError

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 10 * 1024**3


def _job_binding(kind, artifact, recover_task):
    return (None if kind == 'export' else artifact,
            recover_task if kind == 'recover' else None)


def _load_job(body):
    job = json.loads(body)
    # Apply the same binding to historical rows and new idempotent requests.
    job['artifact_id'], job['recover_task'] = _job_binding(
        job['kind'], job.get('artifact_id'), job.get('recover_task'))
    return job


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
        self._repair_interrupted_target_jobs()

    def get_after_recovery(self, identity):
        self._refresh_interrupted_jobs()
        return self.get(identity)

    def recent(self):
        self._refresh_interrupted_jobs()
        return self.gate.recent_jobs()

    def _repair_interrupted_target_jobs(self):
        running = ("SELECT id,body FROM migration_jobs WHERE json_extract(body,'$.status')='running'"
                   " AND json_extract(body,'$.kind') IN ('preflight','import','recover')")
        with self.gate._connection() as db:
            if not db.execute(running + " LIMIT 1").fetchone():
                return
        try:
            with self.gate.job_execution_lock(), self.gate.execution_lock(), self.gate._transaction(timeout=0) as db:
                active = self.gate._active(db)
                for row in db.execute(running).fetchall():
                    job = _load_job(row['body'])
                    job.update(status='failed', phase='interrupted', error='任务执行进程已退出，请检查维护状态并恢复。')
                    if job['kind'] in {'import', 'recover'}:
                        task = job.get('recover_task') or job['id']
                        outcome = db.execute('SELECT phase,result FROM imports WHERE id=?', (task,)).fetchone()
                        terminal = {'succeeded'} if job['kind'] == 'import' else {'restored', 'unchanged', 'succeeded'}
                        if (not active or active['id'] != task) and outcome and outcome['phase'] in terminal:
                            job.pop('error')
                            job.update(status='succeeded', phase='complete', result={
                                'outcome': outcome['phase'], **(json.loads(outcome['result'] or 'null') or {})})
                    job['updated_at'] = time.time()
                    db.execute('UPDATE migration_jobs SET body=? WHERE id=?', (json.dumps(job), row['id']))
        except BlockingIOError:
            pass
        except sqlite3.OperationalError as exc:
            if not sqlite_lock_contended(exc):
                raise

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

    def _existing(self, identity, kind, artifact, recover_task, expected_sha256):
        try:
            previous = self.get(identity)
        except FileNotFoundError:
            return None
        if (previous['kind'], previous.get('artifact_id'), previous.get('recover_task')) != (kind, artifact, recover_task):
            raise PackageError('request identity is already bound to another operation')
        if expected_sha256 is not None and previous.get('expected_sha256') not in (None, expected_sha256):
            raise PackageError('request identity is already bound to another preflight digest')
        return previous

    def submit(self, kind, *, identity, artifact=None, recover_task=None, expected_sha256=None, authorize=lambda: None):
        identity = str(uuid.UUID(identity))
        if kind not in {'export', 'preflight', 'import', 'recover'}:
            raise PackageError('unknown migration operation')
        artifact, recover_task = _job_binding(kind, artifact, recover_task)
        source = self.artifact(artifact) if kind in {'preflight', 'import'} else None
        if kind == 'recover':
            original = self.get(recover_task)
            if original['kind'] != 'import':
                raise PackageError('only an import task can be recovered')
            recover_task = original['id']
            artifact = original['artifact_id']
            source = self.artifact(artifact)
        previous = self._existing(identity, kind, artifact, recover_task, expected_sha256)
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
                   expected_sha256=expected_sha256, status='running', phase='queued', created_at=time.time())
        try:
            previous = self._existing(identity, kind, artifact, recover_task, expected_sha256)
            if previous:
                lease.__exit__(None, None, None)
                return previous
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
                                              expected_sha256=job.get("expected_sha256"))
            else:
                result = self.migration.recover(source, task=job['recover_task'], progress=progress)
            if kind in {'import', 'recover'}:
                result = {'outcome': result['phase'], **(json.loads(result['result'] or 'null') or {})}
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
