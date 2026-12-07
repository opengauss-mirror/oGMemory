"""Online export jobs and service participation in migration maintenance."""
from contextlib import contextmanager
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time
import uuid

from service.migration.diagnostics import add_export_error_hint
from service.migration.durability import discard_export_artifacts
from service.migration.file_lock import exclusive_file
from service.migration.maintenance import (
    PENDING_PARTICIPANT_ACK, MaintenanceError, MaintenanceStore, ResourceClosePending, sqlite_lock_contended,
)
from service.migration.participants import Participant
from service.migration.service_admission import ServiceAdmission

logger = logging.getLogger(__name__)


_WRITE_LABELS = {
    "agfs-restore": "AGFS restore write",
    "agfs-restore:rm": "AGFS restore delete",
    "agfs-restore:mkdir": "AGFS restore mkdir",
    "agfs-restore:chmod": "AGFS restore chmod",
    "agfs-restore:write": "AGFS restore file write",
    "agfs-import": "AGFS import write",
    "graph-sql": "graph SQL commit",
    "sql-content:merge_nodes": "SQL content merge_nodes",
    "sql-content:restore": "SQL content restore",
    "sql-content:replace_relations": "SQL content replace_relations",
    "sql-restore:content": "SQL content recovery",
    "sql-restore:vectors": "SQL vector recovery",
    "sql-restore:lexical": "SQL lexical recovery",
    "vector:upsert": "vector upsert",
    "vector:delete": "vector delete",
    "lexical:begin_rebuild": "lexical begin_rebuild",
    "lexical:replace_scopes": "lexical replace_scopes",
    "lexical:abort_rebuild": "lexical abort_rebuild",
}


def job_binding(kind, artifact, recover_task):
    return (None if kind == 'export' else artifact,
            recover_task if kind == 'recover' else None)


def target_job_result(outcome):
    return {'outcome': outcome['phase'], **(json.loads(outcome['result'] or 'null') or {})}


class ExecutorStore(MaintenanceStore):
    _active_export_job = (
        "SELECT tasks.id FROM gate JOIN tasks ON tasks.id=gate.task "
        "JOIN migration_jobs ON migration_jobs.id=tasks.id "
        "WHERE tasks.mode='export' AND json_extract(migration_jobs.body,'$.kind')='export'"
    )
    _running_exports = (
        "SELECT id,body FROM migration_jobs WHERE json_extract(body,'$.status')='running'"
        " AND json_extract(body,'$.kind')='export'"
    )
    _running_target_jobs = (
        "SELECT id,body FROM migration_jobs WHERE json_extract(body,'$.status')='running'"
        " AND json_extract(body,'$.kind') IN ('preflight','import','recover')"
    )
    _export_cleanup_pending = (
        "json_extract(body,'$.kind')='export' AND json_extract(body,'$.status')='failed'"
        " AND COALESCE(json_extract(body,'$.cleanup_complete'),0)=0"
    )
    _exports_to_clean = "SELECT id FROM migration_jobs WHERE " + _export_cleanup_pending

    def __init__(self, path, instance_id):
        super().__init__(path, instance_id)
        with self._transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS migration_jobs(id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS running_jobs ON migration_jobs(id) "
                       "WHERE json_extract(body,'$.status')='running'")
            db.execute("CREATE INDEX IF NOT EXISTS failed_exports_to_clean ON migration_jobs(id) WHERE "
                       + self._export_cleanup_pending)
            db.execute("CREATE INDEX IF NOT EXISTS recent_jobs ON migration_jobs(json_extract(body,'$.created_at') DESC)")

            db.execute("CREATE TABLE IF NOT EXISTS imports (id TEXT PRIMARY KEY, binding TEXT NOT NULL, phase TEXT NOT NULL, result TEXT)")
            self._adopt_legacy_drain(db)
            db.execute("CREATE TABLE IF NOT EXISTS migration_receipts (digest TEXT PRIMARY KEY, target TEXT NOT NULL)")
            # Earlier workers insert two positional values. Keep that table's
            # shape during rolling upgrades. Also read the short-lived inline format.
            self._inline_incarnations = any(row['name'] == 'created_at'
                                            for row in db.execute("PRAGMA table_info(migration_receipts)"))
            if self._inline_incarnations:
                self._lookup_receipt = "SELECT target,created_at FROM migration_receipts WHERE digest=?"
            else:
                db.execute("CREATE TABLE IF NOT EXISTS migration_receipt_incarnations "
                           "(digest TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
                self._lookup_receipt = ("SELECT r.target,i.created_at FROM migration_receipts r "
                                        "LEFT JOIN migration_receipt_incarnations i USING(digest) WHERE r.digest=?")

    @staticmethod
    def _adopt_legacy_drain(db):
        if not any(column["name"] == "started_at" for column in db.execute("PRAGMA table_info(tasks)")):
            return
        # Earlier receipts lost the stage on interruption. Adopt those only
        # when the gate is still blocked and no target data has been changed.
        # Consume the old timestamp so a later restart cannot resurrect it.
        db.execute(f"""
            UPDATE tasks SET drain_started_at=started_at, started_at=NULL
            WHERE id=(SELECT task FROM gate WHERE id=1) AND mode='import' AND phase='drain'
              AND started_at IS NOT NULL AND drain_started_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM backup_digests WHERE backup_digests.task=tasks.id)
              AND COALESCE((SELECT phase FROM imports WHERE imports.id=tasks.id), 'planning')
                  IN ('planning', 'unchanged')
              AND EXISTS (
                  SELECT 1 FROM migration_jobs WHERE migration_jobs.id=tasks.id
                    AND (json_extract(body, '$.phase')='draining'
                         OR (json_extract(body, '$.phase')='interrupted' AND (
                             EXISTS (SELECT 1 FROM operations)
                             OR EXISTS (SELECT 1 FROM participants WHERE participants.task=tasks.id
                                 AND {PENDING_PARTICIPANT_ACK})
                         )))
              )
        """)

    @staticmethod
    def _decode_job(body):
        job = json.loads(body)
        if job['kind'] == 'export':
            add_export_error_hint(job)
            for field in ('artifact_id', 'recover_task', 'expected_sha256', 'cleanup_complete'):
                job.pop(field, None)
        else:
            job['artifact_id'], job['recover_task'] = job_binding(
                job['kind'], job.get('artifact_id'), job.get('recover_task'))
        return job

    @staticmethod
    def _write_job(db, job):
        job['updated_at'] = time.time()
        db.execute('INSERT OR REPLACE INTO migration_jobs(id,body) VALUES(?,?)',
                   (job['id'], json.dumps(job)))

    def save_job(self, job):
        with self._transaction() as db:
            self._write_job(db, job)

    def get_job(self, identity):
        with self._connection() as db:
            row = db.execute('SELECT body FROM migration_jobs WHERE id=?', (identity,)).fetchone()
        if row is None:
            raise FileNotFoundError('migration task does not exist')
        return self._decode_job(row[0])

    def recent_jobs(self):
        with self._connection() as db:
            return [self._decode_job(row[0]) for row in db.execute(
                "SELECT body FROM migration_jobs ORDER BY json_extract(body,'$.created_at') DESC LIMIT 20")]

    def latest_successful_import_at(self):
        # Import outcomes are durable before the worker publishes its final job
        # receipt. Include that window even if the previous worker exited.
        with self._connection() as db:
            row = db.execute("""
                SELECT json_extract(j.body,'$.created_at')
                FROM migration_jobs j LEFT JOIN imports i ON i.id=j.id
                WHERE json_extract(j.body,'$.kind')='import'
                  AND (json_extract(j.body,'$.status')='succeeded' OR i.phase='succeeded')
                ORDER BY json_extract(j.body,'$.created_at') DESC LIMIT 1
            """).fetchone()
        return row[0] if row else 0

    @property
    def workspace(self):
        return self.path.parent

    @property
    def jobs_path(self):
        return self.workspace / 'jobs'

    def export_path(self, task):
        identity = str(uuid.UUID(task))
        try:
            job = self.get_job(identity)
        except FileNotFoundError:
            job = {}
        directory = Path(job.get('export_directory') or self.jobs_path)
        artifact_id = uuid.UUID(job.get('export_artifact_id', identity))
        return directory / f'export-{artifact_id}.tar.gz'

    def job_execution_lock(self):
        return exclusive_file(self.jobs_path / 'execution.lock')

    def has_failed_exports_to_clean(self):
        return bool(self._pending_export_cleanup(limit=1))

    def clean_failed_exports(self):
        for row in self._pending_export_cleanup():
            self._clean_failed_export(row['id'])

    def _pending_export_cleanup(self, *, limit=-1):
        try:
            with self._connection(timeout=0) as db:
                return db.execute(self._exports_to_clean + ' LIMIT ?', (limit,)).fetchall()
        except sqlite3.OperationalError as exc:
            if not sqlite_lock_contended(exc):
                raise
            return []

    def retire_interrupted_exports(self):
        """Release abandoned execution leases without doing filesystem cleanup."""
        with self._connection() as db:
            abandoned = (db.execute(self._active_export_job).fetchone()
                         or db.execute(self._running_exports + ' LIMIT 1').fetchone())
        if not abandoned:
            return

        try:
            with self.job_execution_lock(), self.execution_lock(), exclusive_file(self.snapshot_reader_path):
                with self._transaction(timeout=0) as db:
                    active = db.execute(self._active_export_job).fetchone()
                    interrupted = db.execute(self._running_exports).fetchall()
                    for row in interrupted:
                        job = self._decode_job(row['body'])
                        summary = '导出进程已退出，请重新导出。'
                        job.update(status='failed', phase='interrupted', error=summary, error_summary=summary)
                        self._write_job(db, job)
                    if active:
                        self._reopen(db, active['id'])
        except BlockingIOError:
            pass  # A live executor or another participant still owns the job.
        except sqlite3.OperationalError as exc:
            if not sqlite_lock_contended(exc):
                raise

    def repair_interrupted_target_jobs(self):
        with self._connection() as db:
            if not db.execute(self._running_target_jobs + " LIMIT 1").fetchone():
                return
        try:
            with self.job_execution_lock(), self.execution_lock(), self._transaction(timeout=0) as db:
                active = self._active(db)
                for row in db.execute(self._running_target_jobs).fetchall():
                    job = self._decode_job(row['body'])
                    summary = '任务执行进程已退出，请检查维护状态并恢复。'
                    job.update(status='failed', phase='interrupted', error=summary, error_summary=summary)
                    if job['kind'] in {'import', 'recover'}:
                        task = job['recover_task'] or job['id']
                        outcome = db.execute('SELECT phase,result FROM imports WHERE id=?', (task,)).fetchone()
                        terminal = {'succeeded'} if job['kind'] == 'import' else {'restored', 'unchanged', 'succeeded'}
                        if (not active or active['id'] != task) and outcome and outcome['phase'] in terminal:
                            job.pop('error')
                            job.pop('error_summary')
                            job.update(status='succeeded', phase='complete', result=target_job_result(outcome))
                    self._write_job(db, job)
        except BlockingIOError:
            pass  # The executor still owns an execution lock.
        except sqlite3.OperationalError as exc:
            if not sqlite_lock_contended(exc):
                raise

    def _clean_failed_export(self, task):
        try:
            with exclusive_file(self.jobs_path / 'cleanup-locks' / uuid.uuid5(uuid.NAMESPACE_OID, task).hex):
                with self._connection() as db:
                    pending = db.execute(self._exports_to_clean + ' AND id=?', (task,)).fetchone()
                if pending is None:
                    return
                try:
                    destination = self.export_path(task)
                except ValueError:
                    pass  # Older internal records may lack a UUID artifact name.
                else:
                    discard_export_artifacts(destination)
                with self._transaction(timeout=0) as db:
                    db.execute("UPDATE migration_jobs SET body=json_set(body,'$.cleanup_complete',json('true')) "
                               "WHERE id=?", (task,))
        except BlockingIOError:
            pass  # Another participant owns this cleanup.
        except sqlite3.OperationalError as exc:
            if not sqlite_lock_contended(exc):
                raise
        except OSError:
            logger.exception('Unable to clean failed export %s', task)

    def outcome(self, task):
        with self._connection() as db:
            row = db.execute("SELECT * FROM imports WHERE id=?", (task,)).fetchone()
            return dict(row) if row else None

    def start_import(self, task, binding):
        with self._transaction() as db:
            self._owned(db, task)
            db.execute("INSERT INTO imports(id,binding,phase) VALUES(?,?,'planning')", (task, binding))

    def upgrade_import_binding(self, task, previous, verified):
        with self._transaction() as db:
            self._owned(db, task)
            if not db.execute("UPDATE imports SET binding=? WHERE id=? AND binding=?",
                              (verified, task, previous)).rowcount:
                raise MaintenanceError("import binding changed during recovery")

    def set_outcome(self, task, phase, result=None, receipts=()):
        with self._transaction() as db:
            self._owned(db, task)
            if not db.execute("UPDATE imports SET phase=?,result=? WHERE id=?",
                              (phase, json.dumps(result), task)).rowcount:
                raise MaintenanceError("unknown import")
            for digest, (target, created_at) in receipts:
                previous = db.execute(self._lookup_receipt, (digest,)).fetchone()
                if previous and (previous['target'] != target or previous['created_at'] not in (None, created_at)):
                    raise MaintenanceError("source record already mapped to another target incarnation")
                if self._inline_incarnations:
                    db.execute("INSERT INTO migration_receipts(digest,target,created_at) VALUES(?,?,?) "
                               "ON CONFLICT(digest) DO UPDATE SET created_at=excluded.created_at", (digest, target, created_at))
                else:
                    db.execute("INSERT OR IGNORE INTO migration_receipts(digest,target) VALUES(?,?)", (digest, target))
                    db.execute("INSERT OR IGNORE INTO migration_receipt_incarnations VALUES(?,?)", (digest, created_at))

    @contextmanager
    def receipt_lookup(self):
        # One read connection per plan/preview. Do not reserve the gate's
        # SQLite writer while scanning a large package or calling a model.
        with self._connection() as db:
            def find(digest):
                row = db.execute(self._lookup_receipt, (digest,)).fetchone()
                return tuple(row) if row else None
            yield find

    def wait_drained(self, task_id, timeout):
        try:
            super().wait_drained(task_id, timeout)
        except TimeoutError as exc:
            with self._connection() as db:
                prefix = f"executor:{task_id}:"
                pending = {row[0][len(prefix):] for row in db.execute(
                    "SELECT DISTINCT participant FROM operations WHERE substr(participant,1,?)=?",
                    (len(prefix), prefix),
                )}
                errors = {row[0] for row in db.execute(
                    "SELECT DISTINCT error FROM participants WHERE task=? AND error IS NOT NULL", (task_id,))}
            reasons = list(ResourceClosePending.diagnostics(errors))
            reasons.extend(
                f"{label} has no completion acknowledgement"
                for operation, label in _WRITE_LABELS.items() if operation in pending
            )
            if reasons:
                raise TimeoutError("; ".join(reasons)) from exc
            raise

    def _owned_write(self, db, owner):
        token = uuid.uuid4().hex
        db.execute("INSERT INTO operations(token,writing,content,participant) VALUES(?,1,1,?)", (token, owner))
        return token

    def callback_operation(self, task, participant):
        with self._transaction() as db:
            state = self._owned(db, task)
            if state["mode"] != "import" or not db.execute(
                "SELECT 1 FROM participants WHERE id=? AND task=?", (participant, task)
            ).fetchone():
                raise MaintenanceError("unregistered maintenance callback")
            return self._owned_write(db, participant)

    @contextmanager
    def mutation(self, task, *, settled=lambda exc: False, component=None):
        with self._transaction() as db:
            self._owned(db, task)
            row = db.execute("SELECT phase FROM imports WHERE id=?", (task,)).fetchone()
            if not row or row[0] != "modifying":
                raise MaintenanceError("migration write requires a backup")
            owner = "executor:" + task
            token = self._owned_write(db, owner if component is None else owner + ":" + component)
        try:
            yield
        except BaseException as exc:
            if settled(exc):
                self.finish_operation(token)
            raise
        else:
            self.finish_operation(token)


class ServiceParticipant(Participant):
    def __init__(self, store, *, pause, refresh, resume, interval=.1):
        self._step_lock = threading.Lock()
        self._export_cleaner = None
        self._pending_closes = {}

        def callback(function):
            def run():
                with self.admission.maintenance_scope(store.status()["id"]):
                    return function()
            return run
        super().__init__(store, pause=callback(pause), refresh=callback(refresh), resume=resume, interval=interval)
        self.admission = ServiceAdmission(store, self.id)

    def start_service(self):
        self.store.retire_interrupted_exports()
        super().start_service()

    def defer_close(self, task, release, pending):
        # Keep the actual handle on its owning process. Revoking its stage
        # acknowledgement fences a retry from any other migration controller.
        with self._step_lock:
            self._pending_closes[release] = (task, pending.code)
            self.store.acknowledge(self.id, task, 'drain', error=pending.code)

    def step(self):
        self.store.retire_interrupted_exports()
        with self._step_lock:
            self._start_export_cleanup()
            for release, (task, reason) in list(self._pending_closes.items()):
                try:
                    release()
                except ResourceClosePending as pending:
                    if pending.code != reason:
                        self._pending_closes[release] = (task, pending.code)
                        self.store.acknowledge(self.id, task, 'drain', error=pending.code)
                    raise
                del self._pending_closes[release]
            super().step()

    def _start_export_cleanup(self):
        # A slow filesystem must not delay recovery of newer exports or
        # lifecycle acknowledgements. Pending jobs survive process exit.
        if self._export_cleaner is not None and self._export_cleaner.is_alive():
            return
        if self.store.has_failed_exports_to_clean():
            self._export_cleaner = threading.Thread(
                target=self.store.clean_failed_exports, name='migration-export-cleanup', daemon=True,
            )
            self._export_cleaner.start()

    def wait_for_other_operations(self, deadline):
        own = self.admission._operation.get().token
        while self.store.has_other_operations(self.id, own, timeout=max(0, deadline - time.monotonic())):
            delay = min(.05, deadline - time.monotonic())
            if delay <= 0:
                raise MaintenanceError('business operations have not stopped')
            time.sleep(delay)

    def shutdown(self, close_resources, timeout):
        deadline = time.monotonic() + timeout

        def remaining():
            return max(0, deadline - time.monotonic())

        try:
            with self.admission.scope(write=True, _shutdown=True):
                self.stop.set()
                if self._thread is not None:
                    self._thread.join(remaining())
                    if self._thread.is_alive():
                        raise MaintenanceError("maintenance callback is still running")
                with self.admission._lock:
                    self.admission._closing = True
                close_resources(deadline)
        except BaseException:
            self.stop.clear()
            if self._thread is not None and not self._thread.is_alive():
                self._thread = None
                self.start()
            raise
        self.close()
