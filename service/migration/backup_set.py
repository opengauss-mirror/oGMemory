"""Verified backups for explicitly selected resources of a maintained target."""

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from contextlib import contextmanager

from service.migration.durability import sync_directory_and_parent
from service.migration.maintenance import MaintenanceError
from service.migration.package import PackageError


@contextmanager
def _component_errors(operation, name):
    try:
        yield
    except Exception as exc:
        exc.add_note(f"backup component {name}: {operation}")
        raise


class BackupSet:
    """Capture and restore a set of disjoint resources under target maintenance.

    The executor holds the maintenance execution lock across capture, import
    and any recovery. Opening the gate and choosing resource scopes are the
    executor's responsibility. On restart, the restore component factory
    receives the registered manifest after its digest has been verified.
    """

    def __init__(self, gate, task, directory, components=None, *, restore_components=None):
        if (components is None) == (restore_components is None):
            raise ValueError("provide either a component mapping or a restore component factory")
        self.gate, self.task = gate, task
        self.directory = Path(directory)
        self.components = self._named_components(components) if components is not None else None
        self.restore_components = restore_components

    @staticmethod
    def _named_components(components):
        components = dict(components)
        if not components or any(not name.isidentifier() for name in components):
            raise ValueError("named backup components are required")
        return components

    def _require_drained_target(self, timeout):
        state = self.gate.status(self.task)
        if state is None or state["mode"] != "import" or state["phase"] != "drain":
            raise MaintenanceError("backup requires active target maintenance")
        self.gate.wait_drained(self.task, timeout)
        return state["generation"]

    def _manifest_components(self, encoded, generation, *, allow_legacy=False):
        try:
            manifest = json.loads(encoded)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PackageError("invalid backup manifest") from exc
        if not isinstance(manifest, dict):
            raise PackageError("invalid backup manifest")
        items = manifest.get("components")
        if (manifest.get("task") != self.task or not isinstance(items, dict)
                or (manifest.get("generation") != generation
                    and not (allow_legacy and "generation" not in manifest))):
            raise PackageError("backup does not match the maintenance task or recovery scope")
        return items

    @staticmethod
    def _validate_components(items, components, directory):
        if items.keys() != components.keys():
            raise PackageError("backup does not match the maintenance task or recovery scope")
        for name, adapter in components.items():
            with _component_errors("validate", name):
                adapter.validate(directory / name, items[name])

    def _read_manifest(self):
        manifest = self.directory / "manifest.json"
        if self.directory.is_symlink() or manifest.is_symlink() or not manifest.is_file():
            raise PackageError("backup directory or manifest is invalid")
        return manifest.read_bytes()

    def capture(self, *, timeout=30):
        """Persist the complete manifest after all components have been captured."""
        if self.components is None:
            raise ValueError("backup capture requires a component mapping")
        if os.name == "nt":
            raise PackageError("durable backup publication requires directory fsync")
        generation = self._require_drained_target(timeout)
        expected = self.gate.backup_digest(self.task)
        if self.directory.exists() or self.directory.is_symlink():
            encoded = self._read_manifest()
            digest = hashlib.sha256(encoded).hexdigest()
            if expected is not None and expected != digest:
                raise PackageError("backup manifest checksum mismatch")
            items = self._manifest_components(encoded, generation, allow_legacy=expected is not None)
            self._validate_components(items, self.components, self.directory)
            if expected is None:
                sync_directory_and_parent(self.directory)
                self.gate.record_backup_digest(self.task, digest)
            return
        if expected is not None:
            raise PackageError("registered backup is missing")

        staging = Path(tempfile.mkdtemp(prefix=".migration-backup-", dir=self.directory.parent))
        try:
            items = {}
            for name, adapter in self.components.items():
                with _component_errors("capture", name):
                    items[name] = adapter.capture(staging / name)
            encoded = json.dumps(
                {"task": self.task, "generation": generation, "components": items},
                sort_keys=True, allow_nan=False,
            ).encode("utf-8")
            self._validate_components(self._manifest_components(encoded, generation), self.components, staging)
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

    def _registered_components(self, generation):
        encoded = self._read_manifest()
        if hashlib.sha256(encoded).hexdigest() != self.gate.backup_digest(self.task):
            raise PackageError("backup manifest checksum mismatch")
        items = self._manifest_components(encoded, generation, allow_legacy=True)
        components = self.components
        if self.restore_components is not None:
            components = self._named_components(self.restore_components(items))
        return items, components

    def verify_registered_vectors(self, generation):
        """Prove the original vector resource for an older, incomplete configuration binding."""
        items, components = self._registered_components(generation)
        if items.keys() != components.keys() or 'vectors' not in items:
            raise PackageError("recovery point lacks the original vector resource")
        components['vectors'].validate(self.directory / 'vectors', items['vectors'])

    def restore(self, *, timeout=30):
        """Validate the complete recovery point before changing any resource."""
        items, components = self._registered_components(self._require_drained_target(timeout))
        self._validate_components(items, components, self.directory)
        for name, adapter in components.items():
            probe = getattr(adapter, "probe_restore", None)
            if probe is not None:
                with _component_errors("probe restore", name):
                    probe()
        for name, adapter in components.items():
            with _component_errors("restore", name):
                adapter._restore_prevalidated(self.directory / name, items[name])
