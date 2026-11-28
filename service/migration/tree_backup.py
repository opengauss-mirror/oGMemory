"""Byte-preserving recovery of explicitly owned AGFS trees under maintenance."""
import hashlib
import os
import posixpath
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from fs.agfs_adapter.client import write_recovery_file
from service.migration.durability import file_digest, open_readonly_backup_db, sync_directory_and_parent
from service.migration.package import PackageError


# Legacy HTTP PUT buffers the whole request on the server. Native writes are chunked.
_HTTP_FILE_LIMIT = 8 * 1024 * 1024


def entry_directory(entry):
    """Validate Go os.FileMode as returned by HTTP AGFS and AGFS_Ls."""
    directory = bool(entry.get('isDir'))
    mode = entry.get('mode')
    if entry.get('isLink'):
        raise PackageError('unsafe AGFS backup entry: symbolic link')
    if mode is not None:
        if type(mode) is not int or not 0 <= mode <= 0xffffffff:
            raise PackageError('invalid AGFS file mode')
        kind = mode & 0x8f280000  # ModeType: dir, link, device, pipe, socket, irregular.
        if kind != (0x80000000 if directory else 0):
            raise PackageError('unsafe AGFS backup entry: unsupported file type')
    return directory


class AGFSTreeBackup:
    def __init__(self, client, roots, identity, *, max_bytes=50 * 1024**3, max_entries=1_000_000):
        self.client = client
        self.roots = tuple(roots)
        self.identity = identity
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        if not self.roots or len(set(self.roots)) != len(self.roots):
            raise ValueError("distinct owned roots are required")
        for root in self.roots:
            if (not root.startswith("/") or root == "/" or posixpath.normpath(root) != root
                    or root.startswith("//") or "\\" in root or any(other != root and root.startswith(other + "/") for other in self.roots)):
                raise ValueError("unsafe or overlapping recovery roots")

    def _resource_identity(self):
        endpoint = getattr(self.client, "api_base", None)
        if not isinstance(endpoint, str) or not endpoint:
            raise PackageError("AGFS recovery requires an identified endpoint")
        return {"endpoint": endpoint, "roots": list(self.roots),
                "resource": self.identity()}

    def _walk(self, root):
        from fs.agfs_adapter.agfs_context_fs import _is_not_found_error
        try:
            entries = self.client.ls(root)
        except Exception as exc:
            if _is_not_found_error(exc):
                return
            raise
        yield "", True
        pending = [("", entries)]
        count = 1
        while pending:
            parent, entries = pending.pop()
            for entry in entries:
                name = entry["name"]
                if (not isinstance(name, str) or name in {"", ".", ".."}
                        or "/" in name or "\\" in name or entry.get("isLink")):
                    raise PackageError("unsafe AGFS backup entry")
                relative = f"{parent}/{name}".lstrip("/")
                if relative.count("/") > 64:
                    raise PackageError("AGFS backup directory depth exceeded")
                count += 1
                if count > self.max_entries:
                    raise PackageError("AGFS backup entry limit exceeded")
                directory = entry_directory(entry)
                yield relative, directory
                if directory:
                    pending.append((relative, self.client.ls(root + "/" + relative)))

    def _chunks(self, path):
        offset = 0
        while True:
            data = self.client.read(path, offset=offset, size=1024 * 1024)
            if not isinstance(data, bytes):
                raise PackageError("AGFS backup requires binary reads")
            if not data:
                return
            yield data
            offset += len(data)

    def _check_file_size(self, size):
        if size > _HTTP_FILE_LIMIT and not callable(getattr(self.client, "write_stream", None)):
            raise PackageError("AGFS HTTP recovery file exceeds the 8 MiB limit")

    def _checked_root_parents(self):
        """Use parent listings so a backend cannot follow a link while checking it."""
        listings = {}
        parents = set()
        for root in self.roots:
            parent = "/"
            parts = root.strip("/").split("/")
            for index, name in enumerate(parts):
                if parent not in listings:
                    listings[parent] = {entry["name"]: entry for entry in self.client.ls(parent) or ()}
                entry = listings[parent].get(name)
                if entry is None:
                    break  # An uncreated root may be part of the rollback scope.
                child = posixpath.join(parent, name)
                mode = entry.get("mode")
                # Native AGFS omits mount metadata. Virtual mount directories
                # use isDir=true with permission bits only.
                mount = bool(entry.get("isDir")) and type(mode) is int and 0 <= mode <= 0o777
                directory = entry_directory({**entry, "mode": None} if mount else entry)
                if not directory or (mount and index == len(parts) - 1):
                    raise PackageError(f"AGFS backup root requires a regular directory: {child}")
                if index == len(parts) - 1:
                    break
                parent = child
            parents.add(parent)
        return parents

    def probe_restore(self):
        """Prove the actual byte-write path before any original root is removed."""
        parents = self._checked_root_parents()
        for parent in parents:
            probe = parent.rstrip("/") + "/.migration-probe-" + uuid.uuid4().hex
            self.client.mkdir(probe)
            # On an uncertain failed request leave only this task-owned probe;
            # do not race a late write with cleanup, and never touch original data.
            write_recovery_file(self.client, probe + "/bytes", b"\x00\xffrecovery")
            if b"".join(self._chunks(probe + "/bytes")) != b"\x00\xffrecovery":
                raise PackageError("AGFS recovery write probe differs")
            write_recovery_file(self.client, probe + "/bytes", b"x")
            if b"".join(self._chunks(probe + "/bytes")) != b"x":
                raise PackageError("AGFS recovery overwrite probe differs")
            self.client.rm(probe, recursive=True)

    def capture(self, destination):
        destination = Path(destination)
        destination.mkdir(mode=0o700)
        resource = self._resource_identity()
        self.probe_restore()
        total = 0
        with closing(sqlite3.connect(destination / "inventory.sqlite")) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("CREATE TABLE files (root TEXT, path TEXT, directory INTEGER, blob TEXT, digest TEXT, mode INTEGER, PRIMARY KEY(root,path))")
            for root in self.roots:
                for relative, directory in self._walk(root):
                    blob = hashlib.sha256((root + "/" + relative).encode()).hexdigest()
                    digest = hashlib.sha256()
                    if not directory:
                        with (destination / blob).open("xb") as stream:
                            for chunk in self._chunks(root + "/" + relative):
                                self._check_file_size(stream.tell() + len(chunk))
                                total += len(chunk)
                                if total > self.max_bytes:
                                    raise PackageError("AGFS backup byte limit exceeded")
                                stream.write(chunk)
                                digest.update(chunk)
                            stream.flush()
                            os.fsync(stream.fileno())
                    mode = self.client.stat(root + ("/" + relative if relative else "")).get("mode")
                    if type(mode) is not int:
                        raise PackageError("AGFS recovery requires readable entry permissions")
                    db.execute("INSERT INTO files VALUES(?,?,?,?,?,?)",
                               (root, relative, int(directory), blob, digest.hexdigest(), mode & 0o777))
            db.commit()
        sync_directory_and_parent(destination)
        root_modes = []
        for root in self.roots:
            mode = self.client.stat(root).get("mode")
            if type(mode) is not int:
                raise PackageError("AGFS recovery requires a readable root mode")
            root_modes.append(mode & 0o777)
        manifest = {"resource": resource, "roots": list(self.roots),
                    "root_modes": root_modes,
                    "sha256": file_digest(destination / "inventory.sqlite"), "bytes": total}
        self.verify_live(destination, manifest)
        return manifest

    def validate(self, destination, manifest):
        self._checked_root_parents()
        destination = Path(destination)
        if (self._resource_identity() != manifest["resource"]
                or list(self.roots) != manifest["roots"]
                or len(manifest.get("root_modes", [])) != len(self.roots)):
            raise PackageError("AGFS recovery target differs from backup")
        if file_digest(destination / "inventory.sqlite") != manifest["sha256"]:
            raise PackageError("AGFS backup inventory checksum mismatch")
        with open_readonly_backup_db(destination / "inventory.sqlite") as db:
            for root, relative, directory, blob, digest, mode in db.execute("SELECT root, path, directory, blob, digest, mode FROM files"):
                expected = hashlib.sha256((root + "/" + relative).encode()).hexdigest()
                if root not in self.roots or blob != expected or relative.startswith("/") or ".." in relative.split("/"):
                    raise PackageError("AGFS backup path differs from owned roots")
                if not directory:
                    file = destination / blob
                    self._check_file_size(file.stat().st_size)
                    if file_digest(file) != digest:
                        raise PackageError("AGFS backup file checksum mismatch")

    def restore(self, destination, manifest):
        self.validate(destination, manifest)
        return self.restore_prevalidated(destination, manifest)

    def restore_prevalidated(self, destination, manifest):
        from fs.agfs_adapter.agfs_context_fs import _is_not_found_error
        destination = Path(destination)
        self.validate(destination, manifest)  # Validate every file before removing any root.
        self.probe_restore()
        for root in self.roots:
            try:
                self.client.rm(root, recursive=True)
            except Exception as exc:
                if not _is_not_found_error(exc):
                    raise
        with open_readonly_backup_db(destination / "inventory.sqlite") as db:
            for root, relative, directory, blob, _, mode in db.execute("SELECT root, path, directory, blob, digest, mode FROM files ORDER BY root,length(path),path"):
                path = root + ("/" + relative if relative else "")
                if directory:
                    mode = manifest["root_modes"][self.roots.index(root)] if not relative else mode
                    # Create writable while backfilling, then restore the saved mode.
                    create_mode = 0o700
                    try:
                        self.client.mkdir(path, mode=f"{create_mode:o}")
                    except TypeError:
                        self.client.mkdir(path)
                    finally:
                        chmod = getattr(self.client, "chmod", None)
                        if not callable(chmod):
                            if mode != 0o755:
                                raise PackageError("AGFS backend cannot restore directory permissions")
                        else:
                            chmod(path, mode)
                else:
                    with (destination / blob).open("rb") as stream:
                        write_recovery_file(self.client, path, stream)
        self.verify_live(destination, manifest)

    def verify_live(self, destination, manifest):
        self.validate(destination, manifest)
        with open_readonly_backup_db(Path(destination) / "inventory.sqlite") as db:
            count = 0
            for root in self.roots:
                for relative, directory in self._walk(root):
                    row = db.execute("SELECT directory,digest FROM files WHERE root=? AND path=?", (root, relative)).fetchone()
                    if row is None or bool(row[0]) != directory:
                        raise PackageError("restored AGFS entries differ from backup")
                    if not directory:
                        digest = hashlib.sha256()
                        for chunk in self._chunks(root + "/" + relative):
                            digest.update(chunk)
                        if digest.hexdigest() != row[1]:
                            raise PackageError("restored AGFS file differs from backup")
                    count += 1
            if count != db.execute("SELECT count(*) FROM files").fetchone()[0]:
                raise PackageError("restored AGFS entry count differs from backup")
