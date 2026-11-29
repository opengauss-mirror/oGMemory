import os
import pytest

from service.migration.local_backup import LocalTreeBackup
from service.migration.package import PackageError


def test_attachment_restore_preserves_bytes_and_neighbor(tmp_path):
    root = tmp_path / 'assets'
    (root / 'empty').mkdir(parents=True)
    (root / 'binary').write_bytes(b'\x00\xff' * 600000)
    neighbor = tmp_path / 'credentials'
    neighbor.write_bytes(b'untouched')
    backup = LocalTreeBackup(root)
    manifest = backup.capture(tmp_path / 'backup')
    (root / 'binary').write_bytes(b'changed')
    (root / 'new').write_bytes(b'imported')
    backup.restore(tmp_path / 'backup', manifest)
    assert (root / 'binary').read_bytes() == b'\x00\xff' * 600000
    assert (root / 'empty').is_dir()
    assert not (root / 'new').exists()
    assert neighbor.read_bytes() == b'untouched'
    backup.restore(tmp_path / 'backup', manifest)


def test_corruption_rejected_before_clearing_assets(tmp_path):
    root = tmp_path / 'assets'
    root.mkdir()
    (root / 'data').write_bytes(b'original')
    backup = LocalTreeBackup(root)
    manifest = backup.capture(tmp_path / 'backup')
    next(p for p in (tmp_path / 'backup').iterdir() if p.name != 'inventory.sqlite').write_bytes(b'corrupt')
    with pytest.raises(PackageError, match='checksum'):
        backup.restore(tmp_path / 'backup', manifest)
    assert (root / 'data').read_bytes() == b'original'


def test_replaced_asset_directory_rejected_before_clear(tmp_path):
    root = tmp_path / 'assets'
    root.mkdir()
    backup = LocalTreeBackup(root)
    manifest = backup.capture(tmp_path / 'backup')
    root.rename(tmp_path / 'old')
    root.mkdir()
    (root / 'other-instance').write_bytes(b'keep')
    with pytest.raises(PackageError, match='target differs'):
        backup.restore(tmp_path / 'backup', manifest)
    assert (root / 'other-instance').read_bytes() == b'keep'


def test_link_and_overlapping_backup_are_rejected(tmp_path):
    root = tmp_path / 'assets'
    root.mkdir()
    backup = LocalTreeBackup(root)
    with pytest.raises(PackageError, match='outside'):
        backup.capture(root / 'backup')
    (root / 'outside').symlink_to(tmp_path)
    with pytest.raises(PackageError, match='links'):
        backup.capture(tmp_path / 'backup')


def test_attachment_restore_can_retry_with_read_only_directories(tmp_path):
    import os
    import stat

    if os.name == "nt":
        pytest.skip("POSIX directory permissions required")
    root = tmp_path / "assets"
    outer = root / "read-only"
    inner = outer / "nested"
    inner.mkdir(parents=True)
    (inner / "data").write_bytes(b"original")
    inner.chmod(0o500)
    outer.chmod(0o555)
    backup = LocalTreeBackup(root)
    destination = tmp_path / "backup"
    try:
        manifest = backup.capture(destination)
        for _ in range(2):
            backup.restore(destination, manifest)
            assert (inner / "data").read_bytes() == b"original"
            assert stat.S_IMODE(outer.stat().st_mode) == 0o555
            assert stat.S_IMODE(inner.stat().st_mode) == 0o500
    finally:
        outer.chmod(0o700)
        inner.chmod(0o700)


@pytest.mark.parametrize("interrupted_mode", [0o500, 0o300, 0o600])
def test_attachment_restore_can_retry_with_read_only_root(tmp_path, interrupted_mode):
    import os
    import stat

    if os.name == "nt":
        pytest.skip("POSIX directory permissions required")
    root = tmp_path / "assets"
    root.mkdir()
    (root / "data").write_bytes(b"original")
    root.chmod(0o500)
    backup = LocalTreeBackup(root)
    destination = tmp_path / "backup"
    try:
        manifest = backup.capture(destination)
        root.chmod(interrupted_mode)
        for _ in range(2):
            backup.restore(destination, manifest)
            assert (root / "data").read_bytes() == b"original"
            assert stat.S_IMODE(root.stat().st_mode) == 0o500
    finally:
        root.chmod(0o700)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX mode bits")
def test_capture_rejects_setgid_directory(tmp_path):
    root = tmp_path / "owned"
    root.mkdir()
    root.chmod(0o2750)
    with pytest.raises(PackageError, match="special permission"):
        LocalTreeBackup(root).capture(tmp_path / "backup")


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX hard links")
def test_restore_leaves_external_hard_link_permissions_intact(tmp_path):
    root = tmp_path / "assets"
    root.mkdir()
    backup = LocalTreeBackup(root)
    destination = tmp_path / "backup"
    manifest = backup.capture(destination)
    neighbor = tmp_path / "neighbor"
    neighbor.write_bytes(b"shared")
    neighbor.chmod(0o400)
    nested = root / "nested"
    nested.mkdir()
    os.link(neighbor, root / "link")
    os.link(neighbor, nested / "link")
    backup.restore(destination, manifest)
    assert neighbor.stat().st_mode & 0o777 == 0o400


@pytest.mark.skipif(os.name != "posix", reason="requires a literal backslash in a filename")
def test_capture_rejects_unrestorable_attachment_path(tmp_path):
    root = tmp_path / "assets"
    root.mkdir()
    (root / r"day\log.txt").write_bytes(b"content")
    with pytest.raises(PackageError, match="unsafe attachment backup path"):
        LocalTreeBackup(root).capture(tmp_path / "backup")
