"""Backend-independent admission scopes for the migration maintenance gate."""
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
import asyncio
import threading

from service.migration.maintenance import MaintenanceError, OperationKind


@dataclass
class Operation:
    token: str
    owner: tuple
    kind: OperationKind
    active: bool = True
    uncertain: bool = False


class Admission:
    def __init__(self, store, participant_id: str):
        self.store = store
        self.participant_id = participant_id
        self._operation = ContextVar(f"migration-operation-{id(self)}", default=None)
        self._worker_owner = ContextVar(f"migration-worker-{id(self)}", default=None)

    @staticmethod
    def _owner():
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        return threading.get_ident(), task

    def _owns_operation(self, operation):
        owner = self._owner()
        return operation.owner == owner or self._worker_owner.get() == (operation.token, owner)

    def bind_operation_worker(self, target):
        """Let a joined backend worker finish the operation that started it."""
        operation = self._operation.get()
        if (operation is None or not operation.active or not self._owns_operation(operation)
                or operation.kind is OperationKind.READ):
            return target

        context = copy_context()

        def run(*args):
            marker = self._worker_owner.set((operation.token, self._owner()))
            try:
                return target(*args)
            finally:
                self._worker_owner.reset(marker)

        return lambda *args: context.run(run, *args)

    @contextmanager
    def scope(self, kind: OperationKind = OperationKind.READ):
        current = self._operation.get()
        # A content permit ends with persistence, even inside a longer request.
        if (current is not None and current.active and self._owns_operation(current)
                and (kind is not OperationKind.CONTENT_WRITE or current.kind is kind)):
            if kind is OperationKind.RUNTIME_WRITE and current.kind is OperationKind.READ:
                self.store.upgrade_to_runtime_write(current.token)
                current.kind = kind
            yield
            return
        token = self.store.admit(participant_id=self.participant_id, kind=kind)
        operation = Operation(token, self._owner(), kind)
        marker = self._operation.set(operation)
        try:
            yield
        finally:
            operation.active = False
            try:
                if not operation.uncertain:
                    self.store.finish_operation(token)
            finally:
                self._operation.reset(marker)

    def mark_write_uncertain(self):
        """Retain admission when the caller cannot confirm a write has ended."""
        operation = self._operation.get()
        if operation is None or not operation.active or not self._owns_operation(operation) or operation.kind is OperationKind.READ:
            raise MaintenanceError("active write required")
        operation.uncertain = True

    @contextmanager
    def content_scope(self):
        with self.scope(OperationKind.CONTENT_WRITE):
            yield
