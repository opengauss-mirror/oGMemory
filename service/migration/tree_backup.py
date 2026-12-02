"""Byte-preserving recovery of explicitly owned AGFS trees under maintenance."""
import hashlib
import os
import posixpath
import sqlite3
import uuid
from contextlib import closing, nullcontext
from pathlib import Path
from functools import partial

from fs.agfs_adapter.agfs_context_fs import _is_not_found_error
from fs.agfs_adapter.client import write_recovery_file
from service.migration.durability import file_digest, open_readonly_backup_db, sync_directory_and_parent
from service.migration.package import PackageError


# Legacy HTTP PUT buffers the whole request on the server. Native writes are chunked.
_HTTP_FILE_LIMIT = 8 * 1024 * 1024


def native_recovery_scope(prefix):
    return {"transport": "native", "prefix": prefix}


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


def _entry_name(entry):
    name = entry["name"]
    if not isinstance(name, str) or name in {"", ".", ".."} or "/" in name or "\\" in name:
        raise PackageError("unsafe AGFS backup entry")
    return name


class AGFSTreeBackup:
    def __init__(self, client, roots, identity, *, recovery_write_scope=nullcontext,
                 max_bytes=50 * 1024**3, max_entries=1_000_000):
        self.client = client
        self.recovery_write_scope = recovery_write_scope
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

    def _resource_identity(self, anchors=None):
        endpoint = getattr(self.client, "api_base", None)
        if not isinstance(endpoint, str) or not endpoint:
            raise PackageError("AGFS recovery requires an identified endpoint")
        locations = self._checked_root_parents(anchors)
        parents = {}
        for parent in set(locations.values()):
            info = self.client.stat(parent)
            metadata = info.get("meta") or {}
            content = metadata.get("Content") or metadata.get("content") or {}
            backing_path = content.get("local_path")
            file_identity = content.get("file_identity")
            if not info.get("isDir") or not backing_path or not file_identity:
                raise PackageError("AGFS recovery requires an identified backing directory")
            parents[parent] = {"path": backing_path, "identity": file_identity}
        return {"endpoint": endpoint, "roots": list(self.roots),
                "parents": parents, "resource": self.identity()}

    def _walk(self, root):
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
                name = _entry_name(entry)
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

    def _checked_root_parents(self, anchors=None):
        """Use parent listings so a backend cannot follow a link while checking it."""
        mounts = [entry["path"] for entry in self.client.mounts()]
        for root in self.roots:
            if any(path == root or path.startswith(root + "/") for path in mounts):
                raise PackageError("AGFS recovery scope contains a mount")
            if not any(root.startswith(path.rstrip("/") + "/") for path in mounts):
                raise PackageError("AGFS recovery scope is outside the mount table")
        listings = {}
        parents = {}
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
            if anchors is not None:
                candidates = [anchor for anchor in anchors if root.startswith(anchor.rstrip("/") + "/")]
                if not candidates:
                    raise PackageError("AGFS recovery anchor is missing")
                parent = max(candidates, key=len)
                if any(mount.startswith(parent.rstrip("/") + "/") and
                       root.startswith(mount.rstrip("/") + "/") for mount in mounts):
                    raise PackageError("AGFS recovery anchor crosses a new mount")
            parents[root] = parent
        return parents

    def probe_restore(self):
        """Prove the actual byte-write path before any original root is removed."""
        parents = self._checked_root_parents()
        for parent in set(parents.values()):
            probe = parent.rstrip("/") + "/.migration-probe-" + uuid.uuid4().hex
            self.client.mkdir(probe)
            self.client.chmod(probe, 0o700)
            if self.client.stat(probe)["mode"] & 0o777 != 0o700:
                raise PackageError("AGFS recovery cannot preserve permissions")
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
                    if mode & ((1 << 23) | (1 << 22) | (1 << 20)):
                        raise PackageError("unsupported AGFS special permission bits")
                    db.execute("INSERT INTO files VALUES(?,?,?,?,?,?)",
                               (root, relative, int(directory), blob, digest.hexdigest(), mode & 0o777))
            db.commit()
        sync_directory_and_parent(destination)
        root_modes = []
        for root in self.roots:
            try:
                mode = self.client.stat(root).get("mode")
            except Exception as exc:
                if not _is_not_found_error(exc):
                    raise
                root_modes.append(None)
                continue
            if type(mode) is not int:
                raise PackageError("AGFS recovery requires a readable root mode")
            root_modes.append(mode & 0o777)
        manifest = {"resource": resource, "roots": list(self.roots),
                    "root_modes": root_modes,
                    "sha256": file_digest(destination / "inventory.sqlite"), "bytes": total}
        self._verify_live(destination, manifest)
        return manifest

    def validate(self, destination, manifest):
        destination = Path(destination)
        saved = manifest["resource"]
        current = self._resource_identity(saved["parents"])
        scope = saved["resource"]
        if (current["endpoint"].startswith("agfs-native://") and current["resource"].get("transport") == "native"
                and isinstance(scope, dict) and set(scope) == {"prefix", "endpoint"}):
            # Legacy native recovery points included the unused HTTP endpoint.
            # Keep the actual client's endpoint, root anchors and prefix bound.
            saved = {**saved, "resource": native_recovery_scope(scope["prefix"])}
        if (current != saved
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
        self.probe_restore()
        return self._restore_prevalidated(destination, manifest)

    def _restore_write(self, operation, *args, **kwargs):
        # The permit survives process exit between sending a write and receiving its response.
        with self.recovery_write_scope(operation):
            return getattr(self.client, operation)(*args, **kwargs)

    def _restore_prevalidated(self, destination, manifest):
        destination = Path(destination)
        write_scope = self.recovery_write_scope
        file_write = nullcontext if write_scope is nullcontext else partial(write_scope, "write")
        for root in self.roots:
            try:
                self._make_removable(root)
                self._restore_write("rm", root, recursive=True)
            except Exception as exc:
                if not _is_not_found_error(exc):
                    raise
        with open_readonly_backup_db(destination / "inventory.sqlite") as db:
            for root, relative, directory, blob, _, mode in db.execute("SELECT root, path, directory, blob, digest, mode FROM files ORDER BY root,length(path),path"):
                path = root + ("/" + relative if relative else "")
                if directory:
                    self._restore_write("mkdir", path, mode="700")
                    self._restore_write("chmod", path, 0o700)
                else:
                    with (destination / blob).open("rb") as stream:
                        write_recovery_file(self.client, path, stream, write_scope=file_write)
                    self._restore_write("chmod", path, mode)
            for root, relative, mode in db.execute(
                "SELECT root,path,mode FROM files WHERE directory=1 ORDER BY root,length(path) DESC,path"
            ):
                self._restore_write("chmod", root + ("/" + relative if relative else ""), mode)
        self._verify_live(destination, manifest)

    def _make_removable(self, root):
        pending = [root]
        while pending:
            path = pending.pop()
            mode = self.client.stat(path)["mode"] & 0o777
            if mode & 0o700 != 0o700:
                self._restore_write("chmod", path, mode | 0o700)
            for entry in self.client.ls(path):
                if entry.get("isDir") and not entry.get("isLink"):
                    if not entry_directory(entry):
                        raise PackageError("invalid directory in AGFS recovery target")
                    pending.append(posixpath.join(path, _entry_name(entry)))

    def verify_live(self, destination, manifest):
        self.validate(destination, manifest)
        self._verify_live(destination, manifest)

    def _verify_live(self, destination, manifest):
        with open_readonly_backup_db(Path(destination) / "inventory.sqlite") as db:
            count = 0
            for root in self.roots:
                for relative, directory in self._walk(root):
                    row = db.execute("SELECT directory,digest,mode FROM files WHERE root=? AND path=?", (root, relative)).fetchone()
                    if row is None or bool(row[0]) != directory:
                        raise PackageError("restored AGFS entries differ from backup")
                    path = root + ("/" + relative if relative else "")
                    if self.client.stat(path)["mode"] & 0o777 != row[2]:
                        raise PackageError("restored AGFS entry permissions differ from backup")
                    if not directory:
                        digest = hashlib.sha256()
                        for chunk in self._chunks(root + "/" + relative):
                            digest.update(chunk)
                        if digest.hexdigest() != row[1]:
                            raise PackageError("restored AGFS file differs from backup")
                    count += 1
            if count != db.execute("SELECT count(*) FROM files").fetchone()[0]:
                raise PackageError("restored AGFS entry count differs from backup")
