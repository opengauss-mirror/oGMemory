"""Recovery of the instance-owned attachment directory, preserving actual bytes."""
import hashlib
import os
import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from service.migration.durability import file_digest, open_readonly_backup_db, sync_directory_and_parent
from service.migration.package import PackageError


def _backup_mode(path):
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o7000:
        raise PackageError("unsupported attachment special permission bits")
    return mode


class LocalTreeBackup:
    def __init__(self, root, *, max_bytes=50 * 1024**3, max_entries=1_000_000):
        self.root = Path(root).resolve()
        if self.root == Path(self.root.anchor) or not self.root.is_dir():
            raise PackageError('attachment recovery requires an existing owned directory')
        self.max_bytes, self.max_entries = max_bytes, max_entries

    def identity(self):
        stat = self.root.stat()
        return {'path': str(self.root.resolve()), 'device': stat.st_dev, 'inode': stat.st_ino}

    def _walk(self):
        pending = [self.root]
        count = 0
        while pending:
            for path in sorted(pending.pop().iterdir()):
                if path.is_symlink() or not (path.is_dir() or path.is_file()):
                    raise PackageError('attachment recovery does not support links or special files')
                relative = path.relative_to(self.root).as_posix()
                if '\\' in relative:
                    raise PackageError('unsafe attachment backup path')
                count += 1
                if count > self.max_entries or relative.count('/') > 64:
                    raise PackageError('attachment recovery entry/depth limit exceeded')
                directory = path.is_dir()
                yield relative, directory
                if directory:
                    pending.append(path)

    def capture(self, destination):
        destination = Path(destination).resolve()
        if destination.is_relative_to(self.root):
            raise PackageError('backup must be outside the attachment directory')
        destination.mkdir(mode=0o700)
        resource = self.identity()
        size, count = 0, 0
        with closing(sqlite3.connect(destination / 'inventory.sqlite')) as db:
            db.execute('CREATE TABLE files(path TEXT PRIMARY KEY,directory INTEGER,blob TEXT,digest TEXT,mode INTEGER)')
            for relative, directory in self._walk():
                blob = hashlib.sha256(relative.encode()).hexdigest()
                digest = None
                if not directory:
                    source = self.root / relative
                    if size + source.stat().st_size > self.max_bytes:
                        raise PackageError('attachment backup exceeds byte limit')
                    digest_builder = hashlib.sha256()
                    with source.open('rb') as inp, (destination / blob).open('xb') as out:
                        while chunk := inp.read(1024 * 1024):
                            size += len(chunk)
                            if size > self.max_bytes:
                                raise PackageError('attachment backup exceeds byte limit')
                            digest_builder.update(chunk)
                            out.write(chunk)
                        out.flush()
                        os.fsync(out.fileno())
                    digest = digest_builder.hexdigest()
                    if file_digest(source) != digest:
                        raise PackageError('attachment changed during backup')
                db.execute('INSERT INTO files VALUES(?,?,?,?,?)',
                           (relative, directory, blob, digest, _backup_mode(self.root / relative)))
                count += 1
            db.commit()
        sync_directory_and_parent(destination)
        manifest = {'resource': resource, 'inventory_sha256': file_digest(destination / 'inventory.sqlite'),
                    'entries': count, 'bytes': size,
                    'root_mode': _backup_mode(self.root)}
        self._verify_live(destination, manifest)
        return manifest

    def _inventory(self, destination):
        return open_readonly_backup_db(Path(destination) / "inventory.sqlite")

    def validate(self, destination, manifest):
        destination = Path(destination)
        if self.identity() != manifest['resource']:
            raise PackageError('attachment recovery target differs from backup')
        if destination.resolve().is_relative_to(self.root):
            raise PackageError('backup overlaps the attachment directory')
        if file_digest(destination / 'inventory.sqlite') != manifest['inventory_sha256']:
            raise PackageError('attachment backup inventory checksum mismatch')
        with self._inventory(destination) as db:
            for relative, directory, blob, digest, mode in db.execute('SELECT path,directory,blob,digest,mode FROM files'):
                path = Path(relative)
                if (path.is_absolute() or '..' in path.parts or '\\' in relative
                        or hashlib.sha256(relative.encode()).hexdigest() != blob
                        or not isinstance(mode, int) or not 0 <= mode <= 0o777):
                    raise PackageError('unsafe attachment backup path')
                if not directory and file_digest(destination / blob) != digest:
                    raise PackageError('attachment backup checksum mismatch')
            if db.execute('SELECT count(*) FROM files').fetchone()[0] != manifest['entries']:
                raise PackageError('attachment backup entry count differs')

    @staticmethod
    def _make_removable(root):
        pending = [root]
        while pending:
            path = pending.pop()
            info = path.lstat()
            if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                continue
            mode = stat.S_IMODE(info.st_mode)
            if not stat.S_ISDIR(info.st_mode):
                if os.name == "nt" and mode & stat.S_IWUSR == 0:
                    path.chmod(mode | stat.S_IWUSR)
                continue
            if mode & stat.S_IRWXU != stat.S_IRWXU:
                path.chmod(mode | stat.S_IRWXU)
            pending.extend(path.iterdir())

    def restore(self, destination, manifest):
        self.validate(destination, manifest)
        return self._restore_prevalidated(destination, manifest)

    def _restore_prevalidated(self, destination, manifest):
        root_mode = manifest.get('root_mode')
        if type(root_mode) is not int or not 0 <= root_mode <= 0o777:
            raise PackageError('invalid attachment root mode')
        current_mode = stat.S_IMODE(self.root.stat().st_mode)
        try:
            if current_mode & stat.S_IRWXU != stat.S_IRWXU:
                self.root.chmod(current_mode | stat.S_IRWXU)
            for path in self.root.iterdir():
                if path.is_symlink() or not path.is_dir():
                    if os.name == "nt" and not path.is_symlink():
                        mode = stat.S_IMODE(path.stat().st_mode)
                        if os.name == "nt" and mode & stat.S_IWUSR == 0:
                            path.chmod(mode | stat.S_IWUSR)
                    path.unlink()
                else:
                    self._make_removable(path)
                    shutil.rmtree(path)
            with self._inventory(destination) as db:
                for relative, directory, blob, _, mode in db.execute('SELECT path,directory,blob,digest,mode FROM files ORDER BY length(path),path'):
                    path = self.root / relative
                    if directory:
                        path.mkdir(mode=0o700)
                    else:
                        with (Path(destination) / blob).open('rb') as inp, os.fdopen(
                                os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as out:
                            shutil.copyfileobj(inp, out, length=1024 * 1024)
                            out.flush()
                            os.fchmod(out.fileno(), mode) if hasattr(os, 'fchmod') else os.chmod(path, mode)
                            os.fsync(out.fileno())
                for relative, mode in db.execute('SELECT path,mode FROM files WHERE directory=1 ORDER BY length(path) DESC'):
                    path = self.root / relative
                    os.chmod(path, mode)
                    sync_directory_and_parent(path)
            sync_directory_and_parent(self.root)
        finally:
            os.chmod(self.root, root_mode)
        self._verify_live(destination, manifest)

    def verify_live(self, destination, manifest):
        self.validate(destination, manifest)
        self._verify_live(destination, manifest)

    def _verify_live(self, destination, manifest):
        if self.root.stat().st_mode & 0o777 != manifest["root_mode"]:
            raise PackageError("restored attachment root permissions differ")
        count = 0
        with self._inventory(destination) as db:
            for relative, directory in self._walk():
                row = db.execute('SELECT directory,digest,mode FROM files WHERE path=?', (relative,)).fetchone()
                if row is None or bool(row[0]) != directory:
                    raise PackageError('restored attachment entries differ')
                if (self.root / relative).stat().st_mode & 0o777 != row[2]:
                    raise PackageError("restored attachment permissions differ")
                if not directory and file_digest(self.root / relative) != row[1]:
                    raise PackageError('restored attachment bytes differ')
                count += 1
        if count != manifest['entries']:
            raise PackageError('restored attachment count differs')
