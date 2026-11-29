"""Verified backups for explicitly selected resources of a maintained target."""

import hashlib
import json
import os
import shutil
import tempfile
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
        return state["generation"]

    def _preflight(self, encoded, generation, *, allow_legacy=False):
        try:
            manifest = json.loads(encoded)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PackageError("invalid backup manifest") from exc
        if not isinstance(manifest, dict):
            raise PackageError("invalid backup manifest")
        items = manifest.get("components")
        if (manifest.get("task") != self.task or not isinstance(items, dict)
                or items.keys() != self.components.keys()
                or (manifest.get("generation") != generation
                    and not (allow_legacy and "generation" not in manifest))):
            raise PackageError("backup does not match the maintenance task or recovery scope")
        for name, adapter in self.components.items():
            adapter.validate(self.directory / name, items[name])
        return items

    def _read_manifest(self):
        manifest = self.directory / "manifest.json"
        if self.directory.is_symlink() or manifest.is_symlink() or not manifest.is_file():
            raise PackageError("backup directory or manifest is invalid")
        return manifest.read_bytes()

    def capture(self, *, timeout=30):
        """Persist the complete manifest after all components have been captured."""
        if os.name == "nt":
            raise PackageError("durable backup publication requires directory fsync")
        generation = self._require_drained_target(timeout)
        expected = self.gate.backup_digest(self.task)
        if self.directory.exists() or self.directory.is_symlink():
            encoded = self._read_manifest()
            digest = hashlib.sha256(encoded).hexdigest()
            if expected is not None and expected != digest:
                raise PackageError("backup manifest checksum mismatch")
            self._preflight(encoded, generation, allow_legacy=expected is not None)
            if expected is None:
                sync_directory_and_parent(self.directory)
                self.gate.record_backup_digest(self.task, digest)
            return
        if expected is not None:
            raise PackageError("registered backup is missing")

        staging = Path(tempfile.mkdtemp(prefix=".migration-backup-", dir=self.directory.parent))
        try:
            items = {name: adapter.capture(staging / name) for name, adapter in self.components.items()}
            encoded = json.dumps(
                {"task": self.task, "generation": generation, "components": items},
                sort_keys=True, allow_nan=False,
            ).encode("utf-8")
            with (staging / "manifest.json").open("xb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            sync_directory_and_parent(staging)
            staging.rename(self.directory)
            sync_directory_and_parent(self.directory)
            self.gate.record_backup_digest(self.task, hashlib.sha256(encoded).hexdigest())
        finally:
            # The published point remains available even if committing its digest was interrupted.
            shutil.rmtree(staging, ignore_errors=True)

    def restore(self, *, timeout=30):
        """Validate the complete recovery point before changing any resource."""
        generation = self._require_drained_target(timeout)
        encoded = self._read_manifest()
        if hashlib.sha256(encoded).hexdigest() != self.gate.backup_digest(self.task):
            raise PackageError("backup manifest checksum mismatch")
        items = self._preflight(encoded, generation, allow_legacy=True)
        for adapter in self.components.values():
            probe = getattr(adapter, "probe_restore", None)
            if probe is not None:
                probe()
        for name, adapter in self.components.items():
            adapter._restore_prevalidated(self.directory / name, items[name])
