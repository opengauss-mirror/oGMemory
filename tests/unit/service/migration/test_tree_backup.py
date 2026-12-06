
import pytest

from service.migration.package import PackageError
from service.migration.tree_backup import AGFSTreeBackup


from tests.migration_fixtures import LocalClient


def test_raw_tree_restore_preserves_runtime_and_binary_files(tmp_path):
    client = LocalClient(tmp_path / "remote")
    root = client.path("/local/accounts")
    (root / "a/.outbox").mkdir(parents=True)
    (root / "a/.outbox/pending.json").write_bytes(b'{"status":"PENDING"}')
    (root / "a/binary").write_bytes(b"\x00\xff" * 600000)
    (root / "empty").mkdir()
    (root / "a").chmod(0o500)
    (root / "a/binary").chmod(0o600)
    neighbor = client.path("/local/control")
    neighbor.write_bytes(b"credential")
    backup = AGFSTreeBackup(client, ["/local/accounts"], lambda: {"instance": "a"})
    destination = tmp_path / "backup"
    manifest = backup.capture(destination)
    (root / "a/binary").write_bytes(b"changed")
    (root / "added").write_bytes(b"new")
    backup.restore(destination, manifest)
    assert (root / "a/binary").read_bytes() == b"\x00\xff" * 600000
    assert not (root / "added").exists()
    assert (root / "empty").is_dir()
    assert (root / "a").stat().st_mode & 0o777 == 0o500
    assert (root / "a/binary").stat().st_mode & 0o777 == 0o600
    assert neighbor.read_bytes() == b"credential"
    backup.restore(destination, manifest)


@pytest.mark.parametrize("operation", ["capture", "restore"])
def test_agfs_backup_propagates_confirmed_denial(tmp_path, monkeypatch, operation):
    from unittest.mock import Mock

    from pyagfs.exceptions import AGFSClientError
    from requests import Response
    from requests.exceptions import HTTPError

    client = LocalClient(tmp_path / "remote")
    root = "/local/accounts/acme/.space-content"
    client.path(root).mkdir(parents=True)
    original = client.path(root) / "old-body.json"
    original.write_bytes(b"before migration")
    backup = AGFSTreeBackup(client, [root], lambda: {})
    destination = tmp_path / "backup"
    response = Response()
    response.status_code = 403

    def denied(*args, **kwargs):
        try:
            raise HTTPError(response=response)
        except HTTPError:
            raise AGFSClientError("resource not found or forbidden")

    if operation == "capture":
        probe = client.ls
        monkeypatch.setattr(client, "ls", lambda path: denied() if path == root else probe(path))
        invoke = lambda: backup.capture(destination)
    else:
        manifest = backup.capture(destination)
        remove = client.rm

        def remove_root(path, *args, **kwargs):
            if path == root:
                denied()
            return remove(path, *args, **kwargs)

        monkeypatch.setattr(client, "rm", remove_root)
        mkdir = Mock(wraps=client.mkdir)
        monkeypatch.setattr(client, "mkdir", mkdir)
        invoke = lambda: backup.restore(destination, manifest)

    with pytest.raises(AGFSClientError, match="not found or forbidden"):
        invoke()
    assert original.read_bytes() == b"before migration"
    if operation == "restore":
        # The recoverability probe may create its own sibling, never the root.
        assert all(call.args[0] != root for call in mkdir.call_args_list)


def test_retry_after_root_removal_and_reject_changed_backing_directory(tmp_path):
    client = LocalClient(tmp_path / "remote")
    root = client.path("/local/accounts")
    root.mkdir(parents=True)
    (root / "data").write_bytes(b"original")
    backup = AGFSTreeBackup(client, ["/local/accounts"], lambda: {})
    destination = tmp_path / "backup"
    manifest = backup.capture(destination)
    client.rm("/local/accounts", recursive=True)
    backup.restore(destination, manifest)
    assert (root / "data").read_bytes() == b"original"

    swapped = LocalClient(tmp_path / "different-remote")
    current = swapped.path("/local/accounts")
    current.mkdir(parents=True)
    (current / "data").write_bytes(b"current")
    backup = AGFSTreeBackup(swapped, ["/local/accounts"], lambda: {})
    with pytest.raises(PackageError, match="target differs"):
        backup.restore(destination, manifest)
    assert (current / "data").read_bytes() == b"current"


def test_corrupt_file_rejected_before_clearing_root(tmp_path):
    client = LocalClient(tmp_path / "remote")
    root = client.path("/local/accounts")
    root.mkdir(parents=True)
    (root / "data").write_bytes(b"original")
    backup = AGFSTreeBackup(client, ["/local/accounts"], lambda: {"instance": "a"})
    destination = tmp_path / "backup"
    manifest = backup.capture(destination)
    blob = next(p for p in destination.iterdir() if p.name != "inventory.sqlite")
    blob.write_bytes(b"broken")
    with pytest.raises(PackageError, match="checksum"):
        backup.restore(destination, manifest)
    assert (root / "data").read_bytes() == b"original"


@pytest.mark.parametrize("roots", [["/"], ["/a/../b"], ["/a", "/a/b"]])
def test_unsafe_roots_rejected(roots):
    with pytest.raises(ValueError):
        AGFSTreeBackup(None, roots, lambda: {})


def test_write_capability_failure_never_deletes_original(tmp_path):
    client = LocalClient(tmp_path / "remote")
    root = client.path("/local/accounts")
    root.mkdir(parents=True)
    (root / "original").write_bytes(b"original")
    backup = AGFSTreeBackup(client, ["/local/accounts"], lambda: {})
    destination = tmp_path / "backup"
    manifest = backup.capture(destination)
    def unavailable(*args, **kwargs):
        raise OSError("write unavailable")
    client.put = unavailable
    with pytest.raises(OSError):
        backup.restore(destination, manifest)
    assert (root / "original").read_bytes() == b"original"


@pytest.mark.parametrize('mode', [1 << 27, 1 << 26, 1 << 25, 1 << 24, 1 << 19])
def test_real_agfs_mode_rejects_special_files_before_read(tmp_path, mode):
    from types import SimpleNamespace
    client = SimpleNamespace(ls=lambda path: [{'name': 'content.md', 'mode': mode | 0o777, 'isDir': False}])
    backup = AGFSTreeBackup(client, ['/local/accounts'], lambda: {})
    with pytest.raises(PackageError, match='file type'):
        list(backup._walk('/local/accounts'))


def test_http_file_limit_checked_on_capture_and_before_restore(tmp_path, monkeypatch):
    from service.migration import tree_backup

    client = LocalClient(tmp_path / "remote")
    root = client.path("/local/accounts")
    root.mkdir(parents=True)
    original = root / "data"
    original.write_bytes(b"x" * 11)
    backup = AGFSTreeBackup(client, ["/local/accounts"], lambda: {})
    destination = tmp_path / "backup"

    monkeypatch.setattr(tree_backup, "_HTTP_FILE_LIMIT", 10)
    with pytest.raises(PackageError, match="HTTP recovery file exceeds"):
        backup.capture(tmp_path / "rejected")
    assert original.read_bytes() == b"x" * 11

    monkeypatch.setattr(tree_backup, "_HTTP_FILE_LIMIT", 11)
    manifest = backup.capture(destination)
    original.write_bytes(b"changed")
    monkeypatch.setattr(tree_backup, "_HTTP_FILE_LIMIT", 10)
    with pytest.raises(PackageError, match="HTTP recovery file exceeds"):
        backup.restore(destination, manifest)
    assert original.read_bytes() == b"changed"

    monkeypatch.setattr(tree_backup, "_HTTP_FILE_LIMIT", 11)
    backup.restore(destination, manifest)
    assert original.read_bytes() == b"x" * 11


@pytest.mark.parametrize("overlay", ["/local/accounts", "/local/accounts/nested"])
def test_restore_rejects_new_overlay_on_existing_directory(tmp_path, overlay):
    client = LocalClient(tmp_path / "remote")
    root = client.path("/local/accounts")
    (root / "nested").mkdir(parents=True)
    backup = AGFSTreeBackup(client, ["/local/accounts"], lambda: {})
    destination = tmp_path / "backup"
    manifest = backup.capture(destination)
    client.mounts = lambda: [{"path": "/local"}, {"path": overlay}]
    sentinel = client.path(overlay) / "keep"
    sentinel.write_bytes(b"other mount")
    with pytest.raises(PackageError, match="contains a mount"):
        backup.restore(destination, manifest)
    assert sentinel.read_bytes() == b"other mount"


def test_invalid_http_timeout_precedes_recovery_permit(tmp_path):
    from pyagfs.exceptions import AGFSClientError
    from fs.agfs_adapter.client import write_recovery_file

    client = LocalClient(tmp_path)
    client.timeout = float("inf")
    with pytest.raises(AGFSClientError, match="finite RPC timeout"):
        write_recovery_file(client, "/data", b"bytes",
                            write_scope=lambda: pytest.fail("invalid request acquired a write permit"))
