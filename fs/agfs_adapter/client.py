"""HTTP-compatible client for the process-local AGFS C ABI."""

import ctypes as c
import json
import math
import os
import posixpath
import threading
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path

import yaml
from pyagfs import AGFSClient
from pyagfs.exceptions import AGFSClientError, AGFSHTTPError

from .pathlock_request import encode_bounded_request

DEFAULT_WRITE_CHUNK_SIZE = 1024 * 1024

_AGFS_READ_METHODS = frozenset({'ls', 'read', 'stat'})
_LEGACY_PATH_ERROR_OPERATIONS = frozenset({
    "access", "chmod", "create", "getnode", "getstream", "grep", "link", "lstat",
    "mkdir", "open", "openhandle", "openstream", "openwrite", "read", "readdir",
    "readdirent", "readlink", "remove", "removeall", "rename", "stat", "symlink",
    "touch", "unlink", "write",
})
# Third-party SDK classes have no project-owned migration declarations.
AGFS_SDK_MIGRATION_READ_METHODS = {AGFSClient: _AGFS_READ_METHODS | {'cat'}}

# The C library shares one mount table among all clients in a process.
_mount_lock = threading.Lock()
_mounts = {}
_consumer_configs = {}
_registration = ContextVar("agfs_registration", default=None)
_REGISTRATION_HEADER = "X-AGFS-Registration"


def write_recovery_file(client, path, data, *, write_scope=nullcontext):
    """Track each submitted recovery request, leaving local preparation outside the permit."""
    write_stream = getattr(client, "write_stream", None)
    if callable(write_stream):
        from io import BytesIO
        stream = BytesIO(data) if isinstance(data, bytes) else data
        if write_scope is nullcontext:
            write_stream(path, stream)
        elif isinstance(client, NativeAGFSClient):
            write_stream(path, stream, write_scope=write_scope)
        else:
            # A third-party stream can issue multiple requests or retry internally.
            with write_scope():
                try:
                    write_stream(path, stream)
                except Exception as exc:
                    raise RuntimeError("AGFS stream completion is unconfirmed") from exc
        return
    timeout = float(client.timeout)
    if not math.isfinite(timeout) or timeout <= 0:
        raise AGFSClientError("AGFS recovery requires a finite RPC timeout")
    response = None
    try:
        with write_scope():
            response = client.session.put(
                f"{client.api_base}/files", params={"path": path}, data=data, timeout=timeout,
            )
            response.raise_for_status()
    finally:
        if response is not None:
            response.close()


def is_not_found_error(exc):
    message = str(exc).lower()
    return any(marker in message for marker in ("no such file", "no such directory", "not found"))


def _agfs_http_response(exc):
    from requests.exceptions import HTTPError

    error = (exc.__cause__ or exc.__context__) if isinstance(exc, AGFSClientError) else exc
    return error.response if isinstance(error, HTTPError) else None


def is_transient_agfs_error(exc):
    """Only retry transport failures identified by the HTTP SDK's original exception."""
    from requests.exceptions import Timeout

    if not isinstance(exc, AGFSClientError) or isinstance(exc, (AGFSHTTPError, AGFSUnclassifiedError)):
        return False
    response = _agfs_http_response(exc)
    if response is not None:
        return not response.history and response.status_code in {502, 503, 504}
    return isinstance(exc.__cause__ or exc.__context__, Timeout)


def is_agfs_path_missing(exc):
    """Give the transport's status precedence over legacy SDK error strings."""

    if isinstance(exc, FileNotFoundError):
        return True
    if isinstance(exc, AGFSUnclassifiedError):
        return exc.path_missing
    if not isinstance(exc, AGFSClientError):
        return False
    if isinstance(exc, AGFSHTTPError) and exc.status_code is not None:
        return exc.status_code == 404
    response = _agfs_http_response(exc)
    if response is not None:
        return not response.history and response.status_code == 404
    return is_not_found_error(exc)


def ensure_agfs_directory(client, path, *, existing_root, stat=None):
    """Create parents below a known root, optionally probing each path before writing."""
    if path.rstrip("/") == existing_root:
        return
    depth = len(existing_root.strip("/").split("/")) if existing_root else 0
    current = ""
    for index, part in enumerate(part for part in path.split("/") if part):
        current += "/" + part
        if index < depth:
            continue
        if stat is not None:
            try:
                info = stat(current)
            except (AGFSClientError, FileNotFoundError) as exc:
                if not is_agfs_path_missing(exc):
                    raise
            else:
                if info.get("isDir") is not True:
                    raise NotADirectoryError(current)
                continue
        try:
            client.mkdir(current)
        except AGFSClientError as exc:
            if stat is not None or "exists" not in str(exc).lower():
                raise


def enable_registration_fence(client):
    """Tag SDK requests in the registering context, including lifecycle binding writes."""
    if not isinstance(client, AGFSClient):
        return
    session = client.session
    prepare = session.prepare_request
    if getattr(prepare, "_registration_fenced", False):
        return

    def prepare_request(request):
        prepared = prepare(request)
        active = _registration.get()
        if active is not None:
            base, token = active
            if not prepared.url.startswith(base + "/"):
                raise RuntimeError("registration request uses a different AGFS endpoint")
            prepared.url = base + "/registration-session" + prepared.url[len(base):]
            prepared.headers[_REGISTRATION_HEADER] = token
        return prepared

    prepare_request._registration_fenced = True
    session.prepare_request = prepare_request


@contextmanager
def registration_session(client, path):
    if isinstance(client, NativeAGFSClient):
        if not hasattr(client.lib, "AGFS_LockRegistration"):
            raise RuntimeError("AGFS does not support workspace registration sessions")
        try:
            result = client._json("LockRegistration", path.encode())
        except AGFSClientError as exc:
            if str(exc) == "workspace registration is busy":
                raise RuntimeError("workspace registration is busy") from None
            raise RuntimeError("cannot acquire workspace registration session") from None
        if not result["supported"]:
            raise RuntimeError("mount does not support workspace registration sessions")
        reset = _registration.set((client.api_base, result["id"]))
        try:
            yield
        finally:
            _registration.reset(reset)
            client.lib.AGFS_UnlockRegistration(result["id"])
    elif isinstance(client, AGFSClient):
        with client.session.post(
            f"{client.api_base}/registration-session", params={"path": path},
            stream=True, timeout=client.timeout, allow_redirects=False,
        ) as response:
            if response.status_code in {404, 501}:
                raise RuntimeError("mount does not support workspace registration sessions")
            if response.status_code == 409:
                raise RuntimeError("workspace registration is busy")
            if response.status_code != 200:
                raise RuntimeError("cannot acquire workspace registration session")
            token = response.headers.get(_REGISTRATION_HEADER)
            if not token:
                raise RuntimeError("AGFS registration session unavailable")
            reset = _registration.set((client.api_base, token))
            try:
                yield
            finally:
                _registration.reset(reset)
    else:
        raise RuntimeError("AGFS does not support workspace registration sessions")


def list_workspace_registry(client, path):
    """Both directory levels of a claim scan must bypass instance-local caches."""
    if isinstance(client, NativeAGFSClient):
        return client._file_op("LsFresh", path)["files"]
    if not isinstance(client, AGFSClient):
        return client.ls(path)
    response = client.session.get(
        f"{client.api_base}/directories", params={"path": path, "fresh": "true"}, timeout=client.timeout,
    )
    if response.headers.get("X-AGFS-Fresh") != "true":
        raise RuntimeError("AGFS does not support fresh directory listings")
    if response.status_code == 404:
        raise FileNotFoundError
    response.raise_for_status()
    entries = response.json()["files"]
    if entries is not None and not isinstance(entries, list):
        raise ValueError("invalid directory listing")
    return entries or []


def publish_staged_file(client, staged, target, payload=None):
    """Atomically publish a staged file while its write lock is held."""
    try:
        client.mv(staged, target)
    except AGFSClientError as exc:
        if str(exc).partition(":")[0].lower() != "file already exists":
            raise
        info = client.stat(target)
        if info.get("isDir") is not False or info.get("meta", {}).get("Name") != "sqlfs":
            raise
        # SQLFS writes all bytes with one SQL UPDATE; the old row stays visible until commit.
        client.write(target, client.read(staged) if payload is None else payload)
        try:
            client.rm(staged)
        except AGFSClientError:
            pass  # Publication succeeded; the unlisted staging file is safe to leave.


class AGFSUnclassifiedError(AGFSClientError):
    """An AGFS error without a confirmed status, with an optional read-side hint."""

    def __init__(self, message, *, path_missing=False):
        super().__init__(message)
        self.path_missing = path_missing


class NativeAGFSHTTPError(AGFSHTTPError):
    """A completed filesystem rejection from the synchronous native client."""


def rejection_status(exc):
    """Return a confirmed filesystem rejection status for one AGFS request."""
    if isinstance(exc, NativeAGFSHTTPError):
        return exc.status_code
    response = _agfs_http_response(exc)
    if response is not None and not response.history and response.status_code in {403, 404, 409}:
        return response.status_code
    return None


def confirmed_rejection(exc):
    return rejection_status(exc) is not None


class NativeAGFSClient:

    migration_read_methods = _AGFS_READ_METHODS

    def __init__(self, library_path, config_path):
        library_path = str(Path(library_path).resolve())
        self.api_base = f"agfs-native://{library_path}"
        self.lib = c.CDLL(library_path)
        signatures = {
            "NewClient": ([], c.c_int64),
            "FreeClient": ([c.c_int64], None),
            "FreeString": ([c.c_void_p], None),
            "GetLastError": ([c.c_int64], c.c_void_p),
            "Mount": ([c.c_int64, c.c_char_p, c.c_char_p, c.c_char_p], c.c_void_p),
            "Read": (
                [
                    c.c_int64,
                    c.c_char_p,
                    c.c_int64,
                    c.c_int64,
                    c.POINTER(c.c_void_p),
                    c.POINTER(c.c_int64),
                ],
                c.c_int64,
            ),
            "Write": ([c.c_int64, c.c_char_p, c.c_void_p, c.c_int64], c.c_void_p),
            "Create": ([c.c_int64, c.c_char_p], c.c_void_p),
            "Mkdir": ([c.c_int64, c.c_char_p, c.c_uint], c.c_void_p),
            "Ls": ([c.c_int64, c.c_char_p], c.c_void_p),
            "Stat": ([c.c_int64, c.c_char_p], c.c_void_p),
            "Mv": ([c.c_int64, c.c_char_p, c.c_char_p], c.c_void_p),
            "Rm": ([c.c_int64, c.c_char_p, c.c_int], c.c_void_p),
        }
        for name, (args, result) in signatures.items():
            fn = getattr(self.lib, "AGFS_" + name)
            fn.argtypes = args
            fn.restype = result
        if hasattr(self.lib, "AGFS_GetLastErrorWithStatus"):
            self.lib.AGFS_GetLastErrorWithStatus.argtypes = [c.c_int64, c.POINTER(c.c_int)]
            self.lib.AGFS_GetLastErrorWithStatus.restype = c.c_void_p
        if hasattr(self.lib, "AGFS_LsFresh"):
            self.lib.AGFS_LsFresh.argtypes = signatures["Ls"][0]
            self.lib.AGFS_LsFresh.restype = c.c_void_p
        if hasattr(self.lib, "AGFS_Mounts"):
            self.lib.AGFS_Mounts.argtypes = [c.c_int64]
            self.lib.AGFS_Mounts.restype = c.c_void_p
        if hasattr(self.lib, "AGFS_Chmod"):
            self.lib.AGFS_Chmod.argtypes = signatures["Mkdir"][0]
            self.lib.AGFS_Chmod.restype = c.c_void_p
        if hasattr(self.lib, "AGFS_LockRegistration"):
            self.lib.AGFS_LockRegistration.argtypes = signatures["Ls"][0]
            self.lib.AGFS_LockRegistration.restype = c.c_void_p
            self.lib.AGFS_UnlockRegistration.argtypes = [c.c_int64]
            self.lib.AGFS_UnlockRegistration.restype = None
        if hasattr(self.lib, "AGFS_PathLock"):
            self.lib.AGFS_PathLock.argtypes = [c.c_int64, c.c_char_p]
            self.lib.AGFS_PathLock.restype = c.c_void_p
        self._id = self.lib.AGFS_NewClient()
        settings = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
        volumes = {}
        with _mount_lock:
            cachefs_enabled = (settings.get("cachefs") or {}).get("enabled", False)
            pathlock_enabled = (settings.get("pathlock") or {}).get("backend") == "cache"
            key = (os.getpid(), library_path)
            # Mount-only clients do not reconfigure process-global consumers.
            explicit_cache = any(name in settings for name in ("cache", "cachefs", "pathlock"))
            if cachefs_enabled or pathlock_enabled or (key in _consumer_configs and explicit_cache):
                identity = json.dumps({key: settings.get(key) for key in ("cache", "cachefs", "pathlock")}, sort_keys=True)
                if key in _consumer_configs:
                    if _consumer_configs[key] != identity:
                        raise AGFSClientError("Conflicting native cache consumer configuration")
                else:
                    if pathlock_enabled and not hasattr(self.lib, "AGFS_PathLock"):
                        raise AGFSClientError("native AGFS lacks cache pathlock support")
                    if not hasattr(self.lib, "AGFS_ConfigureCache"):
                        raise AGFSClientError("native AGFS lacks cache configuration support")
                    configure = self.lib.AGFS_ConfigureCache
                    configure.argtypes, configure.restype = [c.c_char_p], c.c_void_p
                    error = configure(identity.encode())
                    if error:
                        raise AGFSClientError(self._string(error))
                    _consumer_configs[key] = identity

            mounted = _mounts.setdefault((os.getpid(), library_path), {})
            for kind, entries in settings["plugins"].items():
                for entry in entries if isinstance(entries, list) else [entries]:
                    if not entry.get("enabled", False):
                        continue
                    path = posixpath.normpath("/" + entry["path"].lstrip("/"))
                    options = entry.get("config") or {}
                    volumes[path] = os.path.abspath(options["local_dir"]) if kind == "localfs" else None
                    config = json.dumps(options, sort_keys=True)
                    identity = (kind, config)
                    if path in mounted:
                        if mounted[path] != identity:
                            raise AGFSClientError(f"Conflicting native mount: {path}")
                        continue
                    self._json("Mount", kind.encode(), path.encode(), config.encode())
                    mounted[path] = identity
        self._volumes = sorted(volumes.items(), key=lambda item: len(item[0]), reverse=True)

    @property
    def id(self):
        active = _registration.get()
        if active is None:
            return self._id
        if active[0] != self.api_base:
            raise RuntimeError("registration request uses a different native AGFS library")
        return active[1]

    @contextmanager
    def _volume_lock(self, path, *, shared):
        # Native workers share this directory inode; a read must span stat and open
        # while a full write must span truncation and publication of the new bytes.
        path = posixpath.normpath("/" + path.lstrip("/"))
        directory = next((directory for mount, directory in self._volumes
                          if path == mount or path.startswith(mount.rstrip("/") + "/")), None)
        if directory is None:
            yield
            return
        import fcntl

        try:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            raise AGFSUnclassifiedError(f"cannot open AGFS volume lock: {exc}") from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _file_op(self, method, path, *args):
        with self._volume_lock(path, shared=method in {"Ls", "LsFresh", "Stat"}):
            return self._json(method, path.encode(), *args)

    def _string(self, pointer):
        if not pointer:
            raise AGFSClientError("AGFS returned an empty response pointer")
        try:
            return c.string_at(pointer).decode()
        finally:
            self.lib.AGFS_FreeString(pointer)

    def _error(self, error_id):
        get_error = getattr(self.lib, "AGFS_GetLastErrorWithStatus", None)
        if get_error is not None:
            status = c.c_int()
            message = self._string(get_error(error_id, c.byref(status)))
            if status.value in {403, 404, 409}:
                raise NativeAGFSHTTPError(message, status_code=status.value)
            raise AGFSUnclassifiedError(message)
        message = self._string(self.lib.AGFS_GetLastError(error_id))
        lower = message.lower()
        # Go's PathError includes the physical path before the actual OS error.
        matches = (
            (404, ("not found", "no such file", "no such file or directory", "no such directory")),
            (409, ("already exists", "file exists")),
            (403, ("permission denied", "access denied")),
        )
        header = lower.split(": ", 1)[0]
        # Some Go errors name their category first and put an arbitrary path last.
        if "/" not in header:
            for status, phrases in matches:
                if any(header == phrase or header.endswith(" " + phrase) for phrase in phrases):
                    raise NativeAGFSHTTPError(message, status_code=status)
        # Only Go's operation/path formats put the reason after the path.
        detail = lower.partition(": ")[2] if header.startswith("failed to ") else lower
        operation, _, path = detail.partition(" ")
        # AGFS errors use "op: path: reason" and keep the caller's relative
        # path. Go system errors use "op /physical/path: errno".
        path_format = operation.endswith(":") or path.startswith(("/", "\\")) or path[1:3] in {":/", ":\\"}
        if operation.removesuffix(":") in _LEGACY_PATH_ERROR_OPERATIONS and path_format and ": " in path:
            reason = detail.rsplit(": ", 1)[-1].strip()
            if reason.startswith("permission denied (") and reason.endswith(")"):
                raise NativeAGFSHTTPError(message, status_code=403)
            for status, phrases in matches:
                if reason in phrases:
                    raise NativeAGFSHTTPError(message, status_code=status)
        raise AGFSUnclassifiedError(message)

    def _json(self, method, *args):
        value = json.loads(
            self._string(getattr(self.lib, "AGFS_" + method)(self.id, *args))
        )
        if isinstance(value, dict) and "error_id" in value:
            self._error(value["error_id"])
        return value

    def read(self, path, offset=0, size=-1):
        pointer = c.c_void_p()
        length = c.c_int64()
        with self._volume_lock(path, shared=True):
            error = self.lib.AGFS_Read(
                self.id, path.encode(), offset, size, c.byref(pointer), c.byref(length)
            )
        if error:
            self._error(error)
        try:
            return c.string_at(pointer, length.value) if length.value else b""
        finally:
            if pointer:
                self.lib.AGFS_FreeString(pointer)

    def write(self, path, data):
        return self._file_op("Write", path, data, len(data))["message"]

    def write_stream(self, path, stream, *, write_scope=nullcontext):
        """Restore a file through the C ABI with bounded transfer buffers."""
        write = getattr(self.lib, "AGFS_WriteChunk", None)
        if write is None:
            raise AGFSClientError("native AGFS library requires WriteChunk for migration recovery")
        write.argtypes = [c.c_int64, c.c_char_p, c.c_void_p, c.c_int64, c.c_int64, c.c_int]
        write.restype = c.c_void_p
        max_chunk = DEFAULT_WRITE_CHUNK_SIZE
        get_limit = getattr(self.lib, "AGFS_MaxWriteChunkSize", None)
        if get_limit is not None:
            get_limit.restype = c.c_int64
            max_chunk = int(get_limit())
        encoded_path = path.encode()
        with self._volume_lock(path, shared=False):
            offset = 0
            while True:
                chunk = stream.read(max_chunk)
                if not isinstance(chunk, bytes):
                    raise TypeError("AGFS recovery requires a binary stream")
                length = len(chunk)
                with write_scope():
                    value = self._json("WriteChunk", encoded_path, chunk, length, offset, int(offset == 0))
                    if value.get('bytes_written') != length:
                        raise AGFSClientError('incomplete AGFS recovery write')
                offset += length
                if not chunk:
                    break

    def create(self, path):
        return self._json("Create", path.encode())

    def mkdir(self, path, mode="755"):
        return self._json("Mkdir", path.encode(), int(mode, 8))

    def mounts(self):
        return self._json("Mounts")["mounts"]

    def chmod(self, path, mode):
        return self._json("Chmod", path.encode(), mode)

    def ls(self, path="/"):
        return self._file_op("Ls", path)["files"]

    def stat(self, path):
        return self._file_op("Stat", path)

    def mv(self, source, destination):
        return self._file_op("Mv", source, destination.encode())

    def rm(self, path, recursive=False):
        return self._json("Rm", path.encode(), int(recursive))

    def pathlock_execute(self, request):
        if not hasattr(self.lib, "AGFS_PathLock"):
            raise AGFSClientError("native AGFS lacks cache pathlock support")
        result = self._json("PathLock", encode_bounded_request(request))
        if "error" in result:
            raise AGFSClientError(result["error"])
        return result

    def close(self):
        self.lib.AGFS_FreeClient(self.id)


def create_agfs_client(config, *, http_client_class=AGFSClient, with_pathlock=True):
    from .pathlock import configure_pathlock
    if config.agfs_transport == "native":
        client = NativeAGFSClient(config.agfs_native_library, config.agfs_native_config)
    elif config.agfs_transport == "http":
        client = http_client_class(api_base_url=config.agfs_base_url)
    else:
        raise ValueError("agfs.transport must be http or native")
    return configure_pathlock(client, config) if with_pathlock else client
