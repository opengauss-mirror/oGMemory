"""Internal vector recovery points. Never call an embedding provider on restore."""
import json
import math
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path

from core.interfaces import VectorRecoveryIndex
from core.models import IndexRecord
from service.migration.durability import file_digest, open_readonly_backup_db, sync_directory_and_parent
from service.migration.package import PackageError


def _encode(record):
    raw = asdict(record)
    vector = raw["metadata"].get("_embedding")
    if not isinstance(vector, list) or not vector or any(
        isinstance(n, bool) or not isinstance(n, (int, float)) or not math.isfinite(n)
        for n in vector
    ):
        raise PackageError("vector backup requires the stored finite embedding")
    return json.dumps(raw, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _equivalent(stored, record):
    expected, actual = json.loads(stored), json.loads(_encode(record))
    before = expected['metadata'].pop('_embedding')
    after = actual['metadata'].pop('_embedding')
    # Cosine backends may renormalize float32 vectors on reinsertion. Only
    # vector round-off is tolerated; every business field remains exact.
    return (expected == actual and len(before) == len(after)
            and all(math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-7)
                    for a, b in zip(before, after, strict=True)))


class VectorBackup:
    """The identity callback must resolve the actual backend resource on every call.

    Callers hold maintenance throughout capture/restore. A manifest is stored in
    the durable task, outside the data and collection that this component clears.
    """
    def __init__(self, index: VectorRecoveryIndex):
        self.index = index

    @contextmanager
    def _sql_backup(self):
        from service.migration.sql_backup import SQLBackup

        recovery_table = getattr(self.index, "recovery_table", None)
        if not callable(recovery_table):
            raise PackageError("vector recovery target differs from SQL backup")
        with recovery_table() as (conn, schema, table):
            yield SQLBackup(conn, schema, [table])

    def _backup_records(self):
        scan = getattr(self.index, "iter_backup_records", self.index.iter_records)
        return scan()

    def capture(self, path):
        if callable(getattr(self.index, "recovery_table", None)):
            with self._sql_backup() as sql_backup:
                return {"sql_table": sql_backup.capture(path)}
        path = Path(path)
        # Do not replace a previously verified recovery point.
        with path.open("xb"):
            pass
        os.chmod(path, 0o600)
        resource = self.index.migration_identity()
        count = 0
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("CREATE TABLE records (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
            for record in self._backup_records():
                db.execute("INSERT INTO records VALUES(?,?)", (record.id, _encode(record)))
                count += 1
            db.commit()
        sync_directory_and_parent(path.parent)
        manifest = {"resource": resource, "sha256": file_digest(path), "records": count}
        self.verify_live(path, manifest)
        return manifest

    def validate(self, path, manifest):
        if "sql_table" in manifest:
            with self._sql_backup() as sql_backup:
                return sql_backup.validate(path, manifest["sql_table"])
        if callable(getattr(self.index, "recovery_table", None)):
            raise PackageError("legacy SQL vector backup lacks physical columns")
        if self.index.migration_identity() != manifest["resource"]:
            raise PackageError("vector recovery target differs from backup")
        if file_digest(path) != manifest["sha256"]:
            raise PackageError("vector backup checksum mismatch")
        with open_readonly_backup_db(path) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise PackageError("vector backup database is corrupt")
            count = 0
            validate_record = getattr(self.index, "validate_recovery_record", None)
            for identity, body in db.execute("SELECT id,body FROM records"):
                record = IndexRecord(**json.loads(body))
                if record.id != identity or _encode(record) != body:
                    raise PackageError("vector backup record differs from its identity")
                if validate_record is not None:
                    validate_record(record)
                count += 1
            if count != manifest["records"]:
                raise PackageError("vector backup record count mismatch")

    def restore(self, path, manifest):
        self.validate(path, manifest)
        return self._restore_prevalidated(path, manifest)

    def _restore_prevalidated(self, path, manifest):
        if "sql_table" in manifest:
            with self._sql_backup() as sql_backup:
                return sql_backup._restore_prevalidated(path, manifest["sql_table"])
        # The collection-level preflight has already validated this point.

        # Snapshot IDs before deleting: offset-based scans would otherwise skip rows.
        with closing(sqlite3.connect("")) as ids:
            ids.execute("CREATE TABLE ids (id TEXT PRIMARY KEY)")
            for record in self.index.iter_records():
                ids.execute("INSERT INTO ids VALUES(?)", (record.id,))
            cursor = ids.execute("SELECT id FROM ids")
            while batch := cursor.fetchmany(256):
                self.index.delete([row[0] for row in batch])
        with open_readonly_backup_db(path) as db:
            cursor = db.execute("SELECT body FROM records ORDER BY id")
            while batch := cursor.fetchmany(64):
                self.index.upsert([IndexRecord(**json.loads(row[0])) for row in batch])
        self._verify_live(path, manifest)

    def verify_live(self, path, manifest):
        if "sql_table" in manifest:
            with self._sql_backup() as sql_backup:
                return sql_backup.verify_live(path, manifest["sql_table"])
        self.validate(path, manifest)
        self._verify_live(path, manifest)

    def _verify_live(self, path, manifest):
        with open_readonly_backup_db(path) as db:
            count = 0
            for record in self._backup_records():
                row = db.execute("SELECT body FROM records WHERE id=?", (record.id,)).fetchone()
                if row is None or not _equivalent(row[0], record):
                    raise PackageError("restored vector differs from backup")
                count += 1
            if count != manifest["records"]:
                raise PackageError("restored vector count differs from backup")
