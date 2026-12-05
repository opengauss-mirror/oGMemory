"""Fix persisted content while readers, model work and index projections continue."""
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

from providers.unified_config import DEFAULT_MIGRATION_SNAPSHOT_TIMEOUT_SECONDS
from service.migration.file_lock import exclusive_file
from service.migration.maintenance import MaintenanceError

source_snapshot_deadline = ContextVar('source_snapshot_deadline', default=None)
source_snapshot_reader_path = ContextVar('source_snapshot_reader_path', default=None)


class SourceSnapshot:
    def __init__(self, gate, task, *, timeout=DEFAULT_MIGRATION_SNAPSHOT_TIMEOUT_SECONDS):
        self.gate = gate
        self.task = task
        self.timeout = timeout
        self.timestamp = None

    @contextmanager
    def scope(self):
        with self.gate.execution_lock():
            if self.gate.status(self.task) is not None:
                raise MaintenanceError('snapshot task already exists; use its saved result or a new task')
            self.gate.enter(self.task, mode='export')
            deadline = time.monotonic() + self.timeout

            def check():
                if time.monotonic() >= deadline:
                    raise TimeoutError('source snapshot exceeded its write-pause budget')

            try:
                self.gate.wait_drained(self.task, max(0, deadline - time.monotonic()))
                self.timestamp = datetime.now(UTC).isoformat()
                check()
                from core.operation_deadline import operation_deadline
                with operation_deadline(deadline - time.monotonic()):
                    token = source_snapshot_deadline.set(deadline)
                    reader = source_snapshot_reader_path.set(self.gate.snapshot_reader_path)
                    try:
                        yield check
                        check()
                    finally:
                        source_snapshot_reader_path.reset(reader)
                        source_snapshot_deadline.reset(token)
            finally:
                try:
                    with exclusive_file(self.gate.snapshot_reader_path):
                        self.gate.reopen(self.task)
                except BlockingIOError as exc:
                    raise MaintenanceError('AGFS snapshot reader is still stopping') from exc
