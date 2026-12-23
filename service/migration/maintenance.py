"""Small durable state machine for migration maintenance coordination."""
import asyncio
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from enum import Enum, auto
from pathlib import Path

from core.errors import MaintenanceError, SourceContentPaused
from service.migration.file_lock import exclusive_file


logger = logging.getLogger(__name__)


class OperationKind(Enum):
    READ = auto()
    RUNTIME_WRITE = auto()
    CONTENT_WRITE = auto()


PENDING_PARTICIPANT_ACK = "(participants.stage IS NOT tasks.phase OR participants.error IS NOT NULL)"


def sqlite_lock_contended(error):
    # SQLite encodes the primary result in the low byte of extended codes.
    return (getattr(error, 'sqlite_errorcode', 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


class ResourceClosePending(MaintenanceError):
    _components = ('lexical', 'vector', 'embedder', 'pool')

    def __init__(self, component):
        if component not in self._components:
            raise ValueError("unknown migration component")
        self.code = f"close_pending:{component}"
        super().__init__(f"migration {component} has not finished closing")

    @classmethod
    def diagnostics(cls, persisted):
        for component in cls._components:
            pending = cls(component)
            # Pre-code SQLite records contained this exact English message.
            legacy = f"migration {component} has not finished closing"
            if pending.code in persisted or legacy in persisted:
                yield str(pending)
        if "migration resource still open" in persisted:
            yield "migration resource still open"


class MaintenanceStore:
    """Persist the maintenance gate shared by service processes."""
    def __init__(self, path, instance_id):
        self._finished_operations = deque()
        self._finished_operations_lock = threading.Lock()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Status readers share a committed snapshot with in-flight progress writes.
        deadline = time.monotonic() + 5
        with self._connection() as db:
            while True:
                try:
                    db.execute("PRAGMA journal_mode=WAL").fetchone()
                    break
                except sqlite3.OperationalError as exc:
                    # Concurrent cold starts can race the journal transition.
                    if not sqlite_lock_contended(exc) or time.monotonic() >= deadline:
                        raise
                    time.sleep(.02)
        with self._transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS instance (id INTEGER PRIMARY KEY CHECK(id=1), identity TEXT NOT NULL)")
            row = db.execute("SELECT identity FROM instance").fetchone()
            if row is None:
                db.execute("INSERT INTO instance VALUES(1,?)", (instance_id,))
            elif row[0] != instance_id:
                raise MaintenanceError("workspace belongs to another instance")
            db.execute("CREATE TABLE IF NOT EXISTS operations (token TEXT PRIMARY KEY, writing INTEGER NOT NULL, content INTEGER NOT NULL, participant TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, mode TEXT NOT NULL, phase TEXT NOT NULL)")
            task_columns = {column["name"] for column in db.execute("PRAGMA table_info(tasks)")}
            if "generation" not in task_columns:
                db.execute("ALTER TABLE tasks ADD COLUMN generation TEXT")
            if "drain_started_at" not in task_columns:
                db.execute("ALTER TABLE tasks ADD COLUMN drain_started_at REAL")
            db.execute("UPDATE tasks SET generation=? WHERE generation IS NULL", (uuid.uuid4().hex,))
            db.execute("CREATE TABLE IF NOT EXISTS backup_digests (task TEXT PRIMARY KEY, digest TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS gate (id INTEGER PRIMARY KEY CHECK(id=1), task TEXT)")
            db.execute("INSERT OR IGNORE INTO gate(id,task) VALUES(1,NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS participants (id TEXT PRIMARY KEY, task TEXT, stage TEXT, error TEXT)")
            if "pid" not in {column["name"] for column in db.execute("PRAGMA table_info(participants)")}:
                db.execute("ALTER TABLE participants ADD COLUMN pid INTEGER")

    @classmethod
    def for_workspace(cls, directory):
        root = Path(directory).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        return cls(root / "maintenance.sqlite", str(root))

    @contextmanager
    def _connection(self, timeout=5):
        db = sqlite3.connect(self.path, timeout=timeout, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def _transaction(self, timeout=5):
        with self._connection(timeout) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _active(self, db):
        return db.execute("SELECT tasks.* FROM gate JOIN tasks ON tasks.id=gate.task").fetchone()

    def _blocks(self, db, kind):
        task = self._active(db)
        return task is not None and (task["mode"] == "import" or kind is OperationKind.CONTENT_WRITE)

    def admit(self, *, participant_id: str, kind: OperationKind = OperationKind.READ):
        with self._transaction() as db:
            if db.execute(
                "SELECT 1 FROM participants WHERE id=?", (participant_id,),
            ).fetchone() is None:
                raise MaintenanceError("participant is not registered")
            active = self._active(db)
            if active and active["mode"] == "import":
                raise MaintenanceError("instance is in migration maintenance")
            if active and kind is OperationKind.CONTENT_WRITE:
                raise SourceContentPaused("instance is in migration maintenance")
            token = uuid.uuid4().hex
            db.execute(
                "INSERT INTO operations(token,writing,content,participant) VALUES(?,?,?,?)",
                (token, int(kind is not OperationKind.READ), int(kind is OperationKind.CONTENT_WRITE), participant_id),
            )
            return token

    def upgrade_to_runtime_write(self, token):
        with self._transaction() as db:
            if self._blocks(db, OperationKind.RUNTIME_WRITE):
                raise MaintenanceError("instance is in migration maintenance")
            if not db.execute("UPDATE operations SET writing=1 WHERE token=?", (token,)).rowcount:
                raise MaintenanceError("operation has ended")

    def finish_operation(self, token):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            self._retry_finish_operation(token)
            return
        # Keep the usual immediate release, but never wait for a competing
        # SQLite writer on the event loop.
        try:
            self._delete_operation(token, timeout=0)
        except sqlite3.OperationalError as exc:
            if not sqlite_lock_contended(exc):
                raise
            self._defer_finish_operation(token)

    def _delete_operation(self, token, *, timeout=5):
        with self._transaction(timeout=timeout) as db:
            db.execute("DELETE FROM operations WHERE token=?", (token,))

    def _retry_finish_operation(self, token):
        # A stale permit from a live participant would block maintenance.
        while True:
            try:
                self._delete_operation(token)
                return
            except sqlite3.OperationalError as exc:
                if not sqlite_lock_contended(exc):
                    raise
                time.sleep(.02)

    def _defer_finish_operation(self, token):
        with self._finished_operations_lock:
            self._finished_operations.append(token)
            # The current token stays queued until its attempt completes, so
            # one worker handles all pending releases for this store.
            if len(self._finished_operations) == 1:
                worker = threading.Thread(target=self._drain_finished_operations,
                                          name="migration-permit-release", daemon=True)
                try:
                    worker.start()
                except RuntimeError:
                    self._finished_operations.pop()
                    raise

    def _drain_finished_operations(self):
        while True:
            with self._finished_operations_lock:
                token = self._finished_operations[0]
            try:
                self._retry_finish_operation(token)
            except sqlite3.Error:
                logger.exception("Failed to clear a settled migration operation")
            with self._finished_operations_lock:
                self._finished_operations.popleft()
                if not self._finished_operations:
                    return

    def has_other_operations(self, participant, token, *, timeout):
        with self._connection(timeout=timeout) as db:
            return db.execute(
                "SELECT 1 FROM operations WHERE participant=? AND token<>? LIMIT 1",
                (participant, token),
            ).fetchone() is not None

    def enter(self, task_id, *, mode):
        if mode not in {"export", "import"}:
            raise ValueError("invalid maintenance mode")
        with self._transaction() as db:
            if self._active(db) is not None:
                raise MaintenanceError("another migration owns maintenance")
            db.execute(
                "INSERT INTO tasks(id,mode,phase,generation,drain_started_at) VALUES(?,?,?,?,?)",
                (task_id, mode, "drain", uuid.uuid4().hex, time.time() if mode == "import" else None),
            )
            db.execute("UPDATE gate SET task=? WHERE id=1", (task_id,))
            if mode == "import":
                db.execute("UPDATE participants SET task=?,stage=NULL,error=NULL", (task_id,))

    def status(self, task_id=None):
        with self._connection() as db:
            task = self._active(db)
            if task is not None and (task_id is None or task["id"] == task_id):
                return dict(task)
            return None

    def drain_diagnostics(self, task_id):
        """Read the blockers of the active import without advancing its gate."""
        with self._connection() as db, db:
            db.execute("BEGIN")
            task = self._active(db)
            if not task or task["id"] != task_id or task["phase"] != "drain" or task["drain_started_at"] is None:
                return None
            participants = db.execute(
                "SELECT participants.id, participants.pid FROM participants JOIN tasks ON tasks.id=participants.task "
                f"WHERE tasks.id=? AND {PENDING_PARTICIPANT_ACK} ORDER BY participants.id",
                (task_id,),
            )
            pending = [dict(row) for row in participants]
            writes = db.execute("SELECT count(*) FROM operations WHERE writing=1").fetchone()[0]
            started = task["drain_started_at"]
            return {
                "pending_participants": pending,
                "pending_writes": writes,
                "elapsed_seconds": max(0, int(time.time() - started)),
            }

    def _owned(self, db, task_id):
        task = self._active(db)
        if task is None or task["id"] != task_id:
            raise MaintenanceError("task does not own maintenance")
        return task

    @staticmethod
    def _drained(db, mode):
        query = "SELECT 1 FROM operations"
        if mode == "export":
            query += " WHERE writing=1 AND content=1"
        return db.execute(query + " LIMIT 1").fetchone() is None

    def wait_drained(self, task_id, timeout):
        """Wait for in-flight operations and the target's current stage acknowledgements."""
        deadline = time.monotonic() + timeout
        while True:
            with self._transaction() as db:
                task = self._owned(db, task_id)
                if task["mode"] == "export":
                    ready = self._drained(db, "export")
                else:
                    ready = self._reap_and_check_import_ready(db, task_id)
                if ready:
                    if task["phase"] == "drain" and task["drain_started_at"] is not None:
                        db.execute("UPDATE tasks SET drain_started_at=NULL WHERE id=?", (task_id,))
                    return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("maintenance has not drained")
            time.sleep(min(.05, remaining))

    def reopen(self, task_id, *, timeout=5):
        with self._transaction(timeout) as db:
            self._reopen(db, task_id)

    def _reopen(self, db, task_id):
        task = self._owned(db, task_id)
        if task["mode"] == "import" and (
            task["phase"] != "refresh"
            or not self._reap_and_check_import_ready(db, task_id)
        ):
            raise MaintenanceError("target has not finished refreshing")
        db.execute("UPDATE participants SET task=NULL,stage=NULL,error=NULL WHERE task=?", (task_id,))
        db.execute("UPDATE gate SET task=NULL WHERE id=1")
        db.execute("DELETE FROM backup_digests WHERE task=?", (task_id,))
        db.execute("DELETE FROM tasks WHERE id=?", (task_id,))

    def record_backup_digest(self, task_id, digest):
        with self._transaction() as db:
            task = self._owned(db, task_id)
            if task["mode"] != "import" or task["phase"] != "drain":
                raise MaintenanceError("backup requires active target maintenance")
            if not db.execute(
                "INSERT OR IGNORE INTO backup_digests(task,digest) VALUES(?,?)", (task_id, digest),
            ).rowcount:
                raise MaintenanceError("task already has a backup")

    def backup_digest(self, task_id):
        with self._transaction() as db:
            self._owned(db, task_id)
            row = db.execute("SELECT digest FROM backup_digests WHERE task=?", (task_id,)).fetchone()
            return row["digest"] if row else None

    def participant_path(self, participant):
        return self.path.with_name(f"{self.path.stem}.participant-{participant}.lock")

    def register_participant(self, participant):
        with self._transaction() as db:
            task = self._active(db)
            task_id = task["id"] if task is not None and task["mode"] == "import" else None
            db.execute("INSERT INTO participants(id,task,pid) VALUES(?,?,?)", (participant, task_id, os.getpid()))

    def remove_participant(self, participant):
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM operations WHERE participant=? LIMIT 1", (participant,)).fetchone():
                raise MaintenanceError("participant still has active operations")
            db.execute("DELETE FROM participants WHERE id=?", (participant,))

    def lifecycle_request(self, participant):
        with self._transaction() as db:
            row = db.execute(
                "SELECT tasks.id,tasks.phase,participants.stage, "
                f"{PENDING_PARTICIPANT_ACK} AS needs_ack, "
                "EXISTS(SELECT 1 FROM operations WHERE participant=participants.id) AS busy "
                "FROM gate JOIN tasks ON tasks.id=gate.task "
                "JOIN participants ON participants.task=tasks.id "
                "WHERE tasks.mode='import' AND participants.id=?",
                (participant,),
            ).fetchone()
            return dict(row) if row else None

    def acknowledge(self, participant, task_id, stage, *, error=None):
        with self._transaction() as db:
            db.execute(
                "UPDATE participants SET stage=CASE WHEN ? IS NULL THEN ? ELSE stage END,error=? "
                "WHERE id=? AND task=?",
                (error, stage, error, participant, task_id),
            )

    def _reap_and_check_import_ready(self, db, task_id):
        """Remove stopped participants' read permits before checking stage readiness."""
        pending = db.execute(
            "SELECT participants.id FROM participants JOIN tasks ON participants.task=tasks.id "
            f"WHERE tasks.id=? AND {PENDING_PARTICIPANT_ACK}",
            (task_id,),
        ).fetchall()
        ready = True
        for row in pending:
            participant = row["id"]
            try:
                with exclusive_file(self.participant_path(participant)):
                    # A dead process cannot have an in-flight read. Its writes
                    # may have reached the backend and still need reconciliation.
                    db.execute("DELETE FROM operations WHERE participant=? AND writing=0", (participant,))
                    db.execute(
                        "DELETE FROM participants WHERE id=? "
                        "AND NOT EXISTS (SELECT 1 FROM operations WHERE participant=?)",
                        (participant, participant),
                    )
            except BlockingIOError:
                ready = False
        return ready and self._drained(db, "import")

    def request_refresh(self, task_id):
        with self._transaction() as db:
            task = self._owned(db, task_id)
            if task["mode"] != "import" or task["phase"] != "drain":
                raise MaintenanceError("task is not in target maintenance drain")
            if not self._reap_and_check_import_ready(db, task_id):
                raise MaintenanceError("target has not finished draining")
            db.execute("UPDATE tasks SET phase='refresh' WHERE id=?", (task_id,))

    def execution_lock(self):
        """Acquire the executor lock or immediately raise BlockingIOError if held."""
        return exclusive_file(self.path.with_suffix(".executor.lock"))

    @property
    def snapshot_reader_path(self):
        return self.path.with_suffix('.snapshot-reader.lock')
