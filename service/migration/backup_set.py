"""Verified backups for explicitly selected resources of a maintained target."""

import hashlib
import json
import os
from pathlib import Path

from service.migration.durability import sync_directory_and_parent
from service.migration.maintenance import MaintenanceError
from service.migration.package import PackageError


class BackupSet:
    """Capture and restore a set of disjoint resources under target maintenance.

    The executor holds the maintenance execution lock across capture, import
    and any recovery. Opening the gate and choosing resource scopes are the
    executor's responsibility.
    """

    def __init__(self, gate, task, directory, components):
        self.gate, self.task = gate, task
        self.directory = Path(directory)
        self.components = dict(components)
        if not self.components or any(not name.isidentifier() for name in self.components):
            raise ValueError("named backup components are required")

    def _require_drained_target(self, timeout):
        state = self.gate.status(self.task)
        if state is None or state["mode"] != "import" or state["phase"] != "drain":
            raise MaintenanceError("backup requires active target maintenance")
        self.gate.wait_drained(self.task, timeout)

    def capture(self, *, timeout=30):
        """Persist the complete manifest after all components have been captured."""
        self._require_drained_target(timeout)
        self.directory.mkdir(mode=0o700)
        items = {name: adapter.capture(self.directory / name) for name, adapter in self.components.items()}
        manifest = json.dumps(
            {"task": self.task, "components": items}, sort_keys=True, allow_nan=False,
        ).encode("utf-8")
        pending = self.directory / "manifest.tmp"
        with pending.open("xb") as stream:
            stream.write(manifest)
            stream.flush()
            os.fsync(stream.fileno())
        pending.replace(self.directory / "manifest.json")
        sync_directory_and_parent(self.directory)
        self.gate.record_backup_digest(self.task, hashlib.sha256(manifest).hexdigest())

    def restore(self, *, timeout=30):
        """Validate the complete recovery point before changing any resource."""
        self._require_drained_target(timeout)
        encoded = (self.directory / "manifest.json").read_bytes()
        if hashlib.sha256(encoded).hexdigest() != self.gate.backup_digest(self.task):
            raise PackageError("backup manifest checksum mismatch")
        manifest = json.loads(encoded)
        items = manifest.get("components")
        if manifest.get("task") != self.task or not isinstance(items, dict) or items.keys() != self.components.keys():
            raise PackageError("backup does not match the task or recovery scope")
        for name, adapter in self.components.items():
            adapter.validate(self.directory / name, items[name])
        for name, adapter in self.components.items():
            adapter.restore_prevalidated(self.directory / name, items[name])
