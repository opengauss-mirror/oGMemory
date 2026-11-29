"""Persist recovery-point directory entries before recording backup readiness."""
import hashlib
import os
import sqlite3
from contextlib import closing
from pathlib import Path


def sync_directory_and_parent(path):
    if os.name == "nt":
        # Python does not expose a portable directory FlushFileBuffers handle.
        # SQLite and backup files still flush their own contents on Windows.
        return
    path = Path(path).resolve()
    for directory in (path, path.parent):
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def file_digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def open_readonly_backup_db(path):
    resolved = Path(path).resolve()
    connection = sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return closing(connection)
