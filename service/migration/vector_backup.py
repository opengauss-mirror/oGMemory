"""Internal vector recovery points. Never call an embedding provider on restore."""
import json
import math
import os
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path

from core.interfaces import VectorRecoveryIndex
from core.models import IndexRecord
from service.migration.durability import (
    file_digest,
    open_readonly_backup_db,
    sync_directory_and_parent,
)
from service.migration.package import PackageError


_ACCOUNT_ID_SQL = "COALESCE(json_extract(body, '$.filters.account_id'), '')"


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


def _backup_adapter(index, recovery_write_scope):
    strategy = getattr(index, "migration_backup_format", None)
    if strategy == "sql-table":
        return _SQLVectorBackup(index, recovery_write_scope)
    if strategy == "chroma-records":
        return _ChromaBackup(index)
    if strategy == "records":
        return _RecordBackup(index)
    return None


def check_vector_recovery(index):
    adapter = _backup_adapter(index, nullcontext)
    check = getattr(adapter, "check_compatibility", None)
    if check is not None:
        check()


class VectorBackup:
    """Select the backup implementation once for the maintained vector target."""

    def __init__(self, index: VectorRecoveryIndex, *, sql_recovery_write_scope=nullcontext):
        self._adapter = _backup_adapter(index, sql_recovery_write_scope)
        if self._adapter is None:
            raise PackageError("vector provider has no supported migration backup format")

    def capture(self, path):
        return self._adapter.capture(path)

    def validate(self, path, manifest):
        self._adapter.validate(path, manifest)

    def restore(self, path, manifest):
        self.validate(path, manifest)
        self._restore_prevalidated(path, manifest)

    def _restore_prevalidated(self, path, manifest):
        self._adapter._restore_prevalidated(path, manifest)

    def verify_live(self, path, manifest):
        self._adapter.verify_live(path, manifest)


class _SQLVectorBackup:
    def __init__(self, index, recovery_write_scope):
        self.index = index
        self._recovery_write_scope = recovery_write_scope

    @contextmanager
    def _table(self):
        from service.migration.sql_backup import SQLBackup

        with self.index.recovery_table() as (conn, schema, table):
            yield SQLBackup(conn, schema, [table], recovery_write_scope=self._recovery_write_scope)

    def check_compatibility(self):
        with self._table() as table:
            table.check_compatibility()

    def capture(self, path):
        with self._table() as table:
            return {"sql_table": table.capture(path)}

    def _manifest(self, manifest):
        if "sql_table" not in manifest:
            raise PackageError("legacy SQL vector backup lacks physical columns")
        return manifest["sql_table"]

    def validate(self, path, manifest):
        payload = self._manifest(manifest)
        with self._table() as table:
            table.validate(path, payload)

    def _restore_prevalidated(self, path, manifest):
        with self._table() as table:
            table._restore_prevalidated(path, manifest["sql_table"])

    def verify_live(self, path, manifest):
        payload = self._manifest(manifest)
        with self._table() as table:
            table.verify_live(path, payload)


class _RecordBackup:
    format_fields = {}

    def __init__(self, index):
        self.index = index

    def _recovery_records(self):
        iterate = getattr(self.index, "iter_recovery_records", self.index.iter_records)
        return iterate()

    def _backup_records(self):
        return self._recovery_records()

    def capture(self, path):
        path = Path(path)
        # Do not replace a previously verified recovery point.
        with path.open("xb"):
            pass
        os.chmod(path, 0o600)
        resource = self.index.migration_identity()
        count = 0
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("CREATE TABLE records (id TEXT NOT NULL, body TEXT NOT NULL)")
            db.execute(f"CREATE UNIQUE INDEX record_identity ON records (id, {_ACCOUNT_ID_SQL})")
            for record in self._backup_records():
                db.execute("INSERT INTO records VALUES(?,?)", (record.id, _encode(record)))
                count += 1
            db.commit()
        sync_directory_and_parent(path.parent)
        manifest = {"resource": resource, "sha256": file_digest(path), "records": count}
        manifest.update(self.format_fields)
        self.verify_live(path, manifest)
        return manifest

    def validate(self, path, manifest):
        if "sql_table" in manifest:
            raise PackageError("vector recovery target differs from SQL backup")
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

    def _restore_prevalidated(self, path, manifest):
        # Snapshot IDs before deleting: offset-based scans would otherwise skip rows.
        with closing(sqlite3.connect("")) as ids:
            ids.execute("CREATE TABLE ids (id TEXT NOT NULL, account_id TEXT NOT NULL, "
                        "PRIMARY KEY (id, account_id))")
            for record in self._recovery_records():
                ids.execute("INSERT INTO ids VALUES(?,?)", (record.id, record.filters.get("account_id", "")))
            cursor = ids.execute("SELECT id,account_id FROM ids")
            while batch := cursor.fetchmany(256):
                delete = getattr(self.index, "delete_recovery_records", None)
                if delete is not None:
                    delete(batch)
                else:
                    self.index.delete([row[0] for row in batch])
        with open_readonly_backup_db(path) as db:
            cursor = db.execute("SELECT body FROM records ORDER BY id")
            while batch := cursor.fetchmany(64):
                self.index.upsert([IndexRecord(**json.loads(row[0])) for row in batch])
        self._verify_live(path, manifest)

    def verify_live(self, path, manifest):
        self.validate(path, manifest)
        self._verify_live(path, manifest)

    def _verify_live(self, path, manifest):
        with open_readonly_backup_db(path) as db:
            count = 0
            lookup = f"SELECT body FROM records WHERE id=? AND {_ACCOUNT_ID_SQL}=?"
            for record in self._backup_records():
                key = record.id, record.filters.get("account_id", "")
                row = db.execute(lookup, key).fetchone()
                if row is None or not _equivalent(row[0], record):
                    raise PackageError("restored vector differs from backup")
                count += 1
            if count != manifest["records"]:
                raise PackageError("restored vector count differs from backup")


class _ChromaBackup(_RecordBackup):
    # Version 2 certifies that raw document presence, URI and metadata were checked.
    format_fields = {"chroma_format": 2}

    def _backup_records(self):
        return self.index.iter_backup_records()

    def validate(self, path, manifest):
        if manifest.get("chroma_format") != self.format_fields["chroma_format"]:
            raise PackageError("unsupported Chroma backup format")
        super().validate(path, manifest)
