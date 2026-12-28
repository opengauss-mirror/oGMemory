import os

import pytest

from service.migration.backup_set import BackupSet
from service.migration.maintenance import MaintenanceStore
from service.migration.package import PackageError


class Component:
    def __init__(self):
        self.live = b"original"
        self.captures = 0

    def capture(self, path):
        self.captures += 1
        path.write_bytes(self.live)
        return {"value": self.live.decode()}

    def validate(self, path, manifest):
        if path.read_bytes() != manifest["value"].encode():
            raise PackageError("component differs from backup")

    def _restore_prevalidated(self, path, manifest):
        self.live = path.read_bytes()


@pytest.mark.skipif(os.name == "nt", reason="requires durable directory publication")
@pytest.mark.parametrize("committed", [False, True])
def test_published_backup_survives_digest_interruption(tmp_path, monkeypatch, committed):
    workspace = tmp_path / "workspace"
    gate = MaintenanceStore.for_workspace(workspace)
    component = Component()
    point = BackupSet(gate, "task", tmp_path / "backup", {"data": component})
    record_digest = gate.record_backup_digest

    def interrupt(task, digest):
        if committed:
            record_digest(task, digest)
        raise KeyboardInterrupt

    with gate.execution_lock():
        gate.enter("task", mode="import")
        monkeypatch.setattr(gate, "record_backup_digest", interrupt)
        with pytest.raises(KeyboardInterrupt):
            point.capture()
        assert (point.directory / "manifest.json").is_file()
        assert bool(gate.backup_digest("task")) == committed

    successor = MaintenanceStore.for_workspace(workspace)
    adopted = BackupSet(successor, "task", point.directory, {"data": component})
    with successor.execution_lock():
        adopted.capture()
        assert successor.backup_digest("task")
        assert component.captures == 1
        component.live = b"imported"
        adopted.restore()
    assert component.live == b"original"


@pytest.mark.skipif(os.name == "nt", reason="requires durable directory publication")
def test_reused_task_id_does_not_adopt_previous_generation(tmp_path):
    gate = MaintenanceStore.for_workspace(tmp_path / "workspace")
    component = Component()
    point = BackupSet(gate, "task", tmp_path / "backup", {"data": component})
    with gate.execution_lock():
        gate.enter("task", mode="import")
        point.capture()
        gate.request_refresh("task")
        gate.reopen("task")
        component.live = b"new original"
        gate.enter("task", mode="import")
        with pytest.raises(PackageError, match="maintenance task"):
            point.capture()
        assert gate.backup_digest("task") is None
    assert component.live == b"new original"


def test_windows_capture_rejected_before_publishing(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from service.migration import backup_set

    gate = MaintenanceStore.for_workspace(tmp_path / "workspace")
    point = BackupSet(gate, "task", tmp_path / "backup", {"data": Component()})
    gate.enter("task", mode="import")
    monkeypatch.setattr(backup_set, "os", SimpleNamespace(name="nt"))
    with pytest.raises(PackageError, match="directory fsync"):
        point.capture()
    assert not point.directory.exists()
    assert gate.backup_digest("task") is None
