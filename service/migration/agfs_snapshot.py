"""Run snapshot reads in an isolated process so expiry can revoke its volume locks."""

import multiprocessing
import os
import pickle
import shutil
import threading
from pathlib import Path
from tempfile import TemporaryDirectory

from pyagfs.exceptions import AGFSClientError

from core.errors import OperationDeadlineExceededError
from core.operation_deadline import current_deadline, operation_deadline_at, remaining_seconds
from fs.agfs_adapter.client import (
    AGFSUnclassifiedError,
    NativeAGFSHTTPError,
    create_agfs_client,
    is_agfs_path_missing,
    rejection_status,
)
from service.migration.file_lock import exclusive_file


def _read_snapshot(connection, cfg, deadline, result_path, reader_path):
    parent = multiprocessing.parent_process()

    def stop_with_parent():
        parent.join()
        shutil.rmtree(result_path.parent, ignore_errors=True)
        os._exit(1)

    with connection, exclusive_file(reader_path), operation_deadline_at(deadline):
        if not parent.is_alive():
            shutil.rmtree(result_path.parent, ignore_errors=True)
            return
        # Native I/O can block inside the SDK after the parent disappears.
        threading.Thread(target=stop_with_parent, daemon=True).start()
        client = None
        while True:
            try:
                method, args, kwargs = connection.recv()
            except EOFError:
                return
            try:
                if client is None:
                    client = create_agfs_client(cfg, with_pathlock=False)
                if hasattr(client, "timeout"):
                    client.timeout = min(client.timeout, remaining_seconds())
                result = getattr(client, method)(*args, **kwargs)
            except Exception as exc:
                status = None
                if client is not None:
                    status = rejection_status(exc)
                    if status is None and is_agfs_path_missing(exc):
                        status = 404
                response = False, (str(exc), status, isinstance(exc, TimeoutError))
            else:
                response = True, result
            # Signal only after the complete reply is available. Receiving a
            # large pipe frame could otherwise block after poll reports ready.
            with result_path.open("wb") as stream:
                pickle.dump(response, stream)
            connection.send_bytes(b"1")


class AGFSSnapshotReader:
    def __init__(self, cfg, reader_path):
        # AGFS may embed Go, and the service has live threads. Never fork its
        # native state into the independently owned snapshot reader.
        ctx = multiprocessing.get_context("spawn")
        connection, child = ctx.Pipe()
        self._temp = TemporaryDirectory(prefix="agfs-snapshot-")
        self._result = Path(self._temp.name) / "reply"
        self._process = ctx.Process(
            target=_read_snapshot, args=(child, cfg, current_deadline(), self._result, reader_path),
            name="agfs-snapshot", daemon=True,
        )
        try:
            self._process.start()
        except BaseException:
            connection.close()
            self._temp.cleanup()
            raise
        finally:
            child.close()
        self._connection = connection

    def call(self, method, *args, **kwargs):
        if method not in {"ls", "read", "stat"}:
            raise ValueError("AGFS snapshots accept only reads")
        remaining_seconds()
        try:
            self._connection.send((method, args, kwargs))
            if not self._connection.poll(remaining_seconds()):
                raise OperationDeadlineExceededError("AGFS source snapshot read exceeded its deadline")
            self._connection.recv_bytes(1)
            with self._result.open("rb") as stream:
                success, result = pickle.load(stream)
        except EOFError as exc:
            raise AGFSClientError("AGFS snapshot reader exited") from exc
        if success:
            return result
        message, status, timed_out = result
        if timed_out:
            raise OperationDeadlineExceededError(message)
        if status is not None:
            raise NativeAGFSHTTPError(message, status_code=status)
        raise AGFSUnclassifiedError(message)

    def close(self):
        self._connection.close()
        if self._process.is_alive():
            try:
                self._process.kill()
            except ProcessLookupError:
                pass
        self._process.join(timeout=.05)
        if not self._process.is_alive():
            self._process.close()
        self._temp.cleanup()
