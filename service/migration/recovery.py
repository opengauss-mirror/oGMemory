"""Run a verified import under the instance gate, using the shared backup set."""
import hashlib
import json
import time
from pathlib import Path

from providers.vector_index.factory import canonical_vector_name
from service.migration.backup_set import BackupSet
from service.migration.maintenance import MaintenanceError


class RecoveryImport:
    def __init__(self, gate, workspace, components, *, quiesce, refresh,
                 request_identity=None, resource_binding=None, restore_components=None):
        self.gate = gate
        self.workspace = Path(workspace)
        self.components = components
        self.restore_components = restore_components
        self.quiesce = quiesce
        self.request_identity = request_identity
        self.refresh = refresh
        self.binding = json.dumps([resource_binding, request_identity], sort_keys=True, allow_nan=False)

    def _matches_binding(self, previous, *, recover=False):
        current, request = json.loads(self.binding)
        old, old_request = json.loads(previous)
        # Task-ID recovery adopts the recorded request; import retries compare it.
        if (not recover or request is not None) and old_request != request:
            return False
        if isinstance(old, dict) and isinstance(current, dict) and 'vector_db_type' in old and 'vector_db_type' in current:
            old = {**old, 'vector_db_type': canonical_vector_name(old['vector_db_type'])}
            current = {**current, 'vector_db_type': canonical_vector_name(current['vector_db_type'])}
        if old == current:
            return True
        # The original encoding included inactive backend locators. Compare every
        # active field when adopting an existing, unversioned recovery point.
        return (isinstance(current, dict) and current.get('scope_version') == 2
                and isinstance(old, dict) and 'scope_version' not in old
                and all(key in old and old[key] == value for key, value in current.items()
                        if key != 'scope_version'))

    def _recover_legacy_vector_binding(self, task, state):
        previous = state["binding"]
        current, request = json.loads(self.binding)
        old, saved_request = json.loads(previous)
        if not isinstance(current, dict) or not isinstance(old, dict) or old.get('scope_version') != 2:
            return False
        name = old.get('vector_db_type')
        canonical = canonical_vector_name(name)
        # Before names were normalized these three providers omitted locator fields
        # from v2 bindings. Never treat missing fields as a wildcard for new providers.
        omitted = {
            'chroma': {'chroma_collection_name', 'chroma_directory'},
            'milvus': {'milvus_collection_name', 'milvus_db_name', 'milvus'},
            'opengauss': {'opengauss_table_name', 'vector_db_dialect', 'vector_sql'},
        }.get(canonical, set())
        missing = current.keys() - old.keys()
        if (name == canonical or not missing or not missing <= omitted
                or (request is not None and request != saved_request)
                or canonical != canonical_vector_name(current.get('vector_db_type'))
                or old != {**{k: v for k, v in current.items() if k not in missing}, 'vector_db_type': name}):
            return False
        active = self.gate.status(task)
        if not active:
            return state['phase'] in {'succeeded', 'restored', 'unchanged'}
        if not self.gate.backup_digest(task):
            # These phases have made no business writes. Only the ordinary
            # drain/unchanged path may finish; never adopt an unverified locator.
            if state['phase'] in {'planning', 'unchanged'}:
                return True
            raise MaintenanceError("legacy vector binding lacks a registered recovery point to verify the target")
        self._stopped()
        point = self._point(task, restoring=True)
        point.verify_registered_vectors(active['generation'])
        verified = json.dumps([current, saved_request], sort_keys=True, allow_nan=False)
        self.gate.upgrade_import_binding(task, previous, verified)
        return True

    def _point(self, task, *, restoring=False):
        self.workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
        root = self.workspace / hashlib.sha256(task.encode()).hexdigest()
        if restoring and self.restore_components is not None:
            return BackupSet(self.gate, task, root, restore_components=self.restore_components)
        components = self.components() if callable(self.components) else self.components
        return BackupSet(self.gate, task, root, components)

    def _stopped(self):
        if self.quiesce() is not True:
            raise MaintenanceError("backend completion is unknown")

    def _open(self, task, timeout):
        if self.gate.status(task):
            deadline = time.monotonic() + timeout
            # Recovery can run in a different process from the executor that
            # still owns an unclosed resource. Wait for its renewed drain ack.
            self.gate.wait_drained(task, timeout)
            self.refresh()
            if self.gate.status(task)["phase"] == "drain":
                self.gate.request_refresh(task)
            self.gate.wait_drained(task, max(0, deadline - time.monotonic()))
            self.gate.reopen(task)
        return self.gate.outcome(task)

    def run(self, task, apply, verify, *, timeout=30, progress=lambda **kw: None,
            prepare=lambda: None, receipts=lambda: ()):
        with self.gate.execution_lock():
            prior = self.gate.outcome(task)
            if prior:
                if not self._matches_binding(prior["binding"]):
                    raise MaintenanceError("task binding differs")
                if prior["phase"] in {"succeeded", "restored", "unchanged"}:
                    return self._open(task, timeout)
                raise MaintenanceError("interrupted import requires recovery")
            self.gate.enter(task, mode="import")
            self.gate.start_import(task, self.binding)
            try:
                progress(phase="draining")
                self.gate.wait_drained(task, timeout)
                self._stopped()
                self.gate.complete_initial_drain(task)
                prepare()
                point = self._point(task)
                progress(phase="backing_up")
                point.capture(timeout=timeout)
                self.gate.set_outcome(task, "modifying")
            except Exception:
                self._stopped()
                self.gate.set_outcome(task, "unchanged")
                self._open(task, timeout)
                raise
            try:
                progress(phase="merging")
                result = apply()
                progress(phase="verifying")
                verify()
                self._stopped()
                self.gate.set_outcome(task, "succeeded", result, receipts())
            except Exception:
                if self.gate.outcome(task)["phase"] == "modifying":
                    self._restore(task, point, progress, timeout)
                raise
            return self._open(task, timeout)

    def _restore(self, task, point, progress, timeout):
        self._stopped()
        progress(phase="recovering")
        point.restore(timeout=timeout)
        self._stopped()
        self.gate.set_outcome(task, "restored")
        return self._open(task, timeout)

    def recover(self, task, *, progress=lambda **kw: None, timeout=30):
        with self.gate.execution_lock():
            state = self.gate.outcome(task)
            if state is None:
                active = self.gate.status(task)
                if not active or active["mode"] != "import" or self.gate.backup_digest(task):
                    raise MaintenanceError("unknown recovery task")
                self.gate.start_import(task, self.binding)
                state = self.gate.outcome(task)
            if (not self._matches_binding(state["binding"], recover=True)
                    and not self._recover_legacy_vector_binding(task, state)):
                raise MaintenanceError("target configuration differs")
            if state["phase"] == "modifying":
                self._stopped()
                return self._restore(task, self._point(task, restoring=True), progress, timeout)
            if state["phase"] == "planning":
                self._stopped()
                self.gate.set_outcome(task, "unchanged")
            return self._open(task, timeout)
