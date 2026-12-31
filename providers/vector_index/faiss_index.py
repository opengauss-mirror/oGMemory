# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Local exact cosine search. SQLite is authoritative, FAISS is a disposable cache."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from core.errors import before_persistent_write
from core.interfaces import (
    VECTOR_MIGRATION_READ_METHODS,
    VECTOR_MIGRATION_RUNTIME_WRITES,
    VectorIndex,
)
from core.lexical import vector_hit_metadata
from core.memory_names import memory_directory
from core.models import SHARED_VECTOR_FILTER_FIELDS, IndexRecord, SeedHit
from core.projection_ownership import check_projection_owner
from core.tenant_scope import current_tenant_scope
from providers.tenant_index import index_scope
from retrieval.owner_scope import expand_owner_space_aliases

_SCHEMA = """
CREATE TABLE IF NOT EXISTS index_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    identity TEXT NOT NULL, dimension INTEGER NOT NULL, generation INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS records (
    -- REPLACE gives every new vector a fresh id, even after deleting the last row.
    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL, id TEXT NOT NULL, owner_space TEXT NOT NULL,
    uri TEXT NOT NULL, level INTEGER NOT NULL, parent_uri TEXT, memory_directory TEXT,
    category TEXT, context_type TEXT, resource_type TEXT,
    text TEXT NOT NULL, filters TEXT NOT NULL, metadata TEXT NOT NULL, embedding BLOB NOT NULL,
    UNIQUE (account_id, id)
);
CREATE INDEX IF NOT EXISTS record_scope ON records(account_id, owner_space, level);
CREATE INDEX IF NOT EXISTS record_parent ON records(account_id, parent_uri);
CREATE INDEX IF NOT EXISTS record_uri ON records(account_id, uri, level);
"""
_COLUMNS = {
    "account_id",
    "owner_space",
    "uri",
    "level",
    "parent_uri",
    "memory_directory",
    "category",
    "context_type",
    "resource_type",
    "id",
}
_JSON_FIELDS = {
    *SHARED_VECTOR_FILTER_FIELDS,
    "space_id",
    "record_kind",
    "representation_version",
    "embedding_model",
    "embedding_dimension",
    "memory_revision",
    "canonical_revision",
    "extractor_type",
    "node_status",
    "extracted_node_id",
    "video_id",
    "clip_id",
}
_RECORD = "id,uri,level,text,filters,metadata"
_UPSERT = """
INSERT OR REPLACE INTO records
(account_id,id,owner_space,uri,level,parent_uri,memory_directory,category,context_type,
 resource_type,text,filters,metadata,embedding) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _require_sqlite_json(db: sqlite3.Connection) -> None:
    """Probe the actual SQLite build, including its JSON table-valued function."""
    try:
        row = db.execute(
            "SELECT json_extract(value, '$.id') FROM json_each(?)", ('[{"id":1}]',)
        ).fetchone()
    except sqlite3.Error as exc:
        raise RuntimeError(
            "FAISS requires SQLite JSON support (json_each and json_extract). "
            "Use a Python build linked to SQLite with JSON enabled."
        ) from exc
    if row is None or row[0] != 1:
        raise RuntimeError("SQLite json_each and json_extract failed the FAISS storage check")


def _check_private(path: Path, *, directory: bool = False) -> None:
    entry = path.lstat()
    if directory:
        if not stat.S_ISDIR(entry.st_mode):
            raise ValueError(f"FAISS requires a directory at {path}")
    elif not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise ValueError(f"FAISS requires a regular file without additional hard links at {path}")
    if os.name == "posix":
        mode = 0o700 if directory else 0o600
        if entry.st_uid != os.geteuid() or stat.S_IMODE(entry.st_mode) != mode:
            raise ValueError(
                f"FAISS storage must be private to the current user (mode {mode:04o}): {path}"
            )


def _storage_path(directory: Path, *, create: bool) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_private(directory, directory=True)
    database = directory / "index.sqlite3"
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            _check_private(directory / (database.name + suffix))
        except FileNotFoundError:
            pass  # SQLite removes these files when the last writer closes.
    if create:
        # SQLite derives WAL and shared-memory file modes from the main database.
        # Create it privately from the outset, without changing the process umask.
        try:
            database.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
    if create or database.exists() or database.is_symlink():
        _check_private(database)
    return database


def _initialize_index(db: sqlite3.Connection, dimension: int) -> str:
    """Stage first-open changes together. The runtime commits, preflight rolls back."""
    # executescript commits a pending transaction, so BEGIN belongs inside the script.
    db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
    row = db.execute("SELECT identity, dimension FROM index_state WHERE singleton = 1").fetchone()
    if row is None:
        # An interrupted first open can leave a zero-byte file or a partial schema.
        # Never assign a new identity to an existing collection or an unrelated DB.
        if db.execute("SELECT 1 FROM records LIMIT 1").fetchone():
            raise ValueError("FAISS index state is missing for existing records")
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') "
            "AND name NOT IN ('index_state', 'records', 'sqlite_sequence') LIMIT 1"
        ).fetchone():
            raise ValueError("FAISS index state is missing in a non-empty database")
        identity = uuid.uuid4().hex
        db.execute("INSERT INTO index_state VALUES (1, ?, ?, 0)", (identity, dimension))
        return identity
    if row[1] != dimension:
        raise ValueError(f"FAISS dimension mismatch: stored {row[1]}, requested {dimension}")
    return row[0]


def _where(filters: dict[str, Any]) -> tuple[str, list]:
    """Use only known columns. Keep long URI lists below SQLite's parameter limit."""
    scope = current_tenant_scope()
    if scope is not None:
        filters = {"account_id": scope.account_id, **filters}
        index_scope(filters)
        if scope.scope_mode == "strict" and "owner_space" not in filters:
            filters["owner_space"] = list(scope.owner_spaces)
    clauses, args = [], []
    for key, value in filters.items():
        if key in _COLUMNS:
            column = key
        elif key in _JSON_FIELDS:
            column = (
                f"coalesce(json_extract(filters, '$.{key}'), json_extract(metadata, '$.{key}'))"
            )
        else:
            raise ValueError(f"Unsupported FAISS filter: {key}")
        if key == "owner_space":
            # Expand only after authorization. Keep original spellings on disk
            # so existing indexes and backup records round-trip unchanged.
            owners = list(value) if isinstance(value, (list, tuple, set)) else [value]
            value = expand_owner_space_aliases(owners)
        if isinstance(value, (list, tuple, set)):
            clauses.append(f"{column} IN (SELECT value FROM json_each(?))")
            args.append(_json(list(value)))
        else:
            clauses.append(f"{column} = ?")
            args.append(value)
    return " AND ".join(clauses) or "1", args


class FaissVectorIndex(VectorIndex):
    """Persist originals transactionally and search normalized float32 copies."""

    migration_backup_format = "records"
    migration_read_methods = VECTOR_MIGRATION_READ_METHODS | {"iter_records", "migration_identity"}
    migration_runtime_writes = VECTOR_MIGRATION_RUNTIME_WRITES | {"delete_recovery_records"}

    def __init__(self, persist_directory: str, dimension: int):
        with before_persistent_write():
            if not persist_directory or not str(persist_directory).strip() or dimension <= 0:
                raise ValueError("FAISS requires a directory and a positive dimension")
            try:
                import faiss
                import numpy as np
            except ModuleNotFoundError as exc:
                raise ImportError(
                    "FAISS requires the optional dependencies: pip install '.[faiss]'"
                ) from exc

        self._faiss = faiss
        self._np = np
        self._dimension = dimension
        self._lock = threading.RLock()
        self._index = None
        self._row_ids = None
        self._generation = -1
        self._directory = Path(persist_directory).expanduser().resolve()
        with closing(sqlite3.connect(":memory:")) as probe:
            _require_sqlite_json(probe)
        database = _storage_path(self._directory, create=True)
        self._db = sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            with self._db as db:
                self._enable_wal(db)
                self._identity = _initialize_index(db, dimension)
        except BaseException:
            self._db.close()
            raise

    @classmethod
    def validate_storage(cls, directory: Path, dimension: int) -> None:
        """Check the selected store without creating an index or changing its records."""
        if dimension <= 0:
            raise ValueError("FAISS requires a positive dimension")
        directory = directory.resolve()
        try:
            database = _storage_path(directory, create=False)
            # Exercise SQLite writes and WAL on the target filesystem, even for a new index.
            with TemporaryDirectory(dir=directory) as temporary:
                probe_path = Path(temporary) / "probe.sqlite3"
                probe_path.touch(mode=0o600, exist_ok=False)
                with closing(sqlite3.connect(probe_path)) as probe:
                    _require_sqlite_json(probe)
                    cls._enable_wal(probe)
                    probe.executescript(_SCHEMA)
            if database.exists():
                with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db:
                    _initialize_index(db, dimension)
                    db.rollback()
        except (sqlite3.Error, OSError) as exc:
            raise ValueError(f"Cannot use FAISS index directory {directory}: {exc}") from exc

    @staticmethod
    def _enable_wal(db: sqlite3.Connection) -> None:
        # Concurrent first opens can race the journal transition even with
        # SQLite's default five-second busy timeout.
        deadline = time.monotonic() + 5
        while True:
            try:
                mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                if mode != "wal":
                    raise RuntimeError("FAISS requires SQLite WAL journal mode")
                return
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                remaining = deadline - time.monotonic()
                if remaining <= 0 or code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise
                time.sleep(min(0.01, remaining))

    def close(self) -> None:
        with self._lock:
            self._db.close()
            self._discard_cache()

    def _discard_cache(self) -> None:
        self._index = self._row_ids = None
        self._generation = -1

    def _release_if_empty(self, db: sqlite3.Connection) -> None:
        # An empty scope need not mean an empty database. Drop the whole
        # IndexFlatIP when the last record disappears to free its allocation.
        if (
            self._index is not None
            and db.execute("SELECT 1 FROM records LIMIT 1").fetchone() is None
        ):
            self._discard_cache()

    @contextmanager
    def _write(self, *, deleting: bool = False):
        # Commit the cache generation together with the rows. Readers in other
        # processes can observe replacements even if the record count is stable.
        with self._lock, self._db as db:
            db.execute("BEGIN IMMEDIATE")
            check_projection_owner()
            before = db.total_changes
            yield db
            if db.total_changes != before:
                db.execute("UPDATE index_state SET generation = generation + 1")
                if deleting:
                    self._release_if_empty(db)

    def _vector(self, values):
        np = self._np
        with np.errstate(over="ignore"):
            vector = np.asarray(values, dtype="<f4")
        if vector.shape != (self._dimension,):
            raise ValueError(f"FAISS requires an embedding of dimension {self._dimension}")
        norm = np.linalg.norm(vector.astype(np.float64))
        if not np.isfinite(norm) or norm == 0:
            raise ValueError("FAISS cosine vectors must be finite and non-zero")
        return vector

    def _encode(self, record: IndexRecord):
        fields = record.filters
        if not isinstance(fields.get("owner_space"), str) or not fields["owner_space"]:
            raise ValueError("FAISS records require owner_space")
        index_scope(fields, require_owner=True)
        metadata = dict(record.metadata)
        vector = self._vector(metadata.pop("_embedding", None))
        searchable = {**metadata, **fields}
        return (
            fields["account_id"],
            record.id,
            fields["owner_space"],
            record.uri,
            record.level,
            searchable.get("parent_uri"),
            memory_directory(record.uri),
            searchable.get("category"),
            searchable.get("context_type"),
            searchable.get("resource_type"),
            record.text,
            _json(fields),
            _json(metadata),
            vector.tobytes(),
        )

    def upsert(self, records: list[IndexRecord]) -> None:
        if not records:
            return
        with before_persistent_write():
            rows = [self._encode(record) for record in records]
        with self._write() as db:
            scope = current_tenant_scope()
            if scope and scope.scope_mode == "strict":
                # Checking only the incoming owner would allow replacing an
                # inaccessible record with the same logical id.
                existing = db.execute(
                    "SELECT DISTINCT owner_space FROM records WHERE account_id=? "
                    "AND id IN (SELECT value FROM json_each(?))",
                    (scope.account_id, _json([r.id for r in records])),
                )
                for row in existing:
                    index_scope({"account_id": scope.account_id, "owner_space": row[0]})
            db.executemany(_UPSERT, rows)

    def _delete(self, filters: dict) -> int:
        where, args = _where(filters)
        with self._write(deleting=True) as db:
            if "account_id" not in filters and current_tenant_scope() is None:
                ambiguous = db.execute(
                    f"SELECT id FROM records WHERE {where} GROUP BY id HAVING count(*) > 1 LIMIT 1",
                    args,
                ).fetchone()
                if ambiguous:
                    raise ValueError("FAISS record id is ambiguous without account_id")
            return db.execute(f"DELETE FROM records WHERE {where}", args).rowcount

    def delete(self, ids: list[str], *, account_id: str = "") -> None:
        if ids:
            self._delete({"id": ids, **({"account_id": account_id} if account_id else {})})

    def delete_account_data(self, account_id: str) -> int:
        filters = {"account_id": account_id}
        if index_scope(filters).scope_mode == "strict":
            raise PermissionError("account deletion requires a tenant administrator or worker")
        return self._delete(filters)

    def delete_by_owner_space(self, account_id: str, owner_space: str) -> int:
        return self._delete({"account_id": account_id, "owner_space": owner_space})

    def count(self, filters: dict | None = None) -> int:
        where, args = _where(filters or {})
        with self._lock:
            row = self._db.execute(f"SELECT count(*) FROM records WHERE {where}", args).fetchone()
            return row[0]

    def _decode(self, row: sqlite3.Row) -> IndexRecord:
        metadata = json.loads(row["metadata"])
        if "embedding" in row.keys():
            metadata["_embedding"] = self._np.frombuffer(row["embedding"], dtype="<f4").tolist()
        return IndexRecord(
            row["id"], row["uri"], row["level"], row["text"], json.loads(row["filters"]), metadata
        )

    def get_record(
        self, record_id: str, *, account_id: str = "", include_embedding: bool = True
    ) -> IndexRecord | None:
        where, args = _where(
            {"id": record_id, **({"account_id": account_id} if account_id else {})}
        )
        columns = _RECORD + (",embedding" if include_embedding else "")
        with self._lock:
            rows = self._db.execute(
                f"SELECT {columns} FROM records WHERE {where} LIMIT 2", args
            ).fetchall()
        if len(rows) > 1:
            raise ValueError("FAISS record id is ambiguous without account_id")
        return self._decode(rows[0]) if rows else None

    def get_embeddings(
        self,
        uris: list[str],
        filters: dict,
        level: int = 0,
        *,
        expected_texts: dict[str, str] | None = None,
    ) -> dict[str, list[float]]:
        if not uris:
            return {}
        index_scope(filters)
        where, args = _where({**filters, "uri": uris, "level": level})
        with self._lock:
            rows = self._db.execute(f"SELECT uri,text,embedding FROM records WHERE {where}", args)
            return {
                row["uri"]: self._np.frombuffer(row["embedding"], dtype="<f4").tolist()
                for row in rows
                if expected_texts is None or row["text"] == expected_texts.get(row["uri"])
            }

    def migration_identity(self) -> dict:
        return {
            "faiss_directory": str(self._directory),
            "identity": self._identity,
            "dimension": self._dimension,
        }

    def check_migration_target(self, *, empty: bool = True, include_embedding: bool = True) -> None:
        # Stored dimension is validated even on an empty database at open time.
        if empty and self.count():
            raise ValueError("FAISS migration target is not empty")

    def iter_records(self, batch_size: int = 256) -> Iterator[IndexRecord]:
        where, args = _where({})
        with self._lock:
            rows = self._db.execute(
                f"SELECT {_RECORD},embedding FROM records WHERE {where} ORDER BY row_id", args
            )
            while batch := rows.fetchmany(batch_size):
                for row in batch:
                    yield self._decode(row)

    def delete_recovery_records(self, identities) -> None:
        if current_tenant_scope() is not None:
            raise PermissionError("FAISS recovery requires offline maintenance")
        with self._write(deleting=True) as db:
            db.executemany("DELETE FROM records WHERE id=? AND account_id=?", identities)

    def _refresh(self, db: sqlite3.Connection) -> None:
        """Called inside the same SQLite read snapshot as filtering and hydration."""
        generation = db.execute("SELECT generation FROM index_state").fetchone()[0]
        if self._generation == generation:
            return
        np = self._np
        rows = db.execute("SELECT row_id FROM records ORDER BY row_id")
        row_ids = np.fromiter((row[0] for row in rows), dtype=np.int64)
        # IndexFlat compacts survivors without reordering them. SQLite assigns
        # replacements a new row_id, so only the tail needs vector data.
        index = self._index
        previous = self._row_ids
        # Unpublish before mutating: a failed refresh must rebuild from scratch.
        self._discard_cache()
        last = 0
        if index is not None and previous.size:
            last = int(previous[-1])
            removed = np.flatnonzero(~np.isin(previous, row_ids, assume_unique=True))
            if removed.size:
                index.remove_ids(removed)
        else:
            index = self._faiss.IndexFlatIP(self._dimension)
        cursor = db.execute(
            "SELECT embedding FROM records WHERE row_id > ? ORDER BY row_id", (last,)
        )
        while batch := cursor.fetchmany(1024):
            vectors = np.frombuffer(b"".join(row[0] for row in batch), dtype="<f4").reshape(
                len(batch), self._dimension
            )
            index.add(self._normalized(vectors))
        if index.ntotal != row_ids.size:
            raise RuntimeError("FAISS positions do not match the SQLite snapshot")
        self._index, self._row_ids = index, row_ids
        self._generation = generation

    def _normalized(self, vectors):
        # Double precision for the norm avoids overflow/underflow for finite float32 inputs.
        np = self._np
        norms = np.sqrt(np.einsum("ij,ij->i", vectors, vectors, dtype=np.float64))
        return np.divide(vectors, norms[:, None], out=np.empty_like(vectors))

    @staticmethod
    def _hit(row: sqlite3.Row, score: float) -> SeedHit:
        meta = vector_hit_metadata(
            {**json.loads(row["metadata"]), **json.loads(row["filters"])},
            row["level"],
            row["text"],
        )
        return SeedHit(
            uri=row["uri"],
            level=row["level"],
            score=max(0.0, min(1.0, float(score))),
            parent_uri=meta.get("parent_uri"),
            context_type=meta.get("context_type", ""),
            category=meta.get("category", ""),
            owner_space=meta["owner_space"],
            abstract=meta.get("abstract", row["text"][:200]),
            has_overview=bool(meta.get("has_overview")),
            has_content=bool(meta.get("has_content")),
            active_count=int(meta.get("active_count", 0)),
            updated_at=meta.get("updated_at"),
            metadata=meta,
        )

    def search_by_vector(
        self, query_vector: list[float], filters: dict, top_k: int
    ) -> list[SeedHit]:
        if top_k <= 0:
            return []
        index_scope(filters)
        where, args = _where(filters)
        query = self._normalized(self._vector(query_vector)[None, :])
        np = self._np
        with self._lock, self._db as db:
            db.execute("BEGIN")
            rows = db.execute(f"SELECT row_id FROM records WHERE {where}", args)
            allowed = np.fromiter((row[0] for row in rows), dtype=np.int64)
            if not allowed.size:
                self._release_if_empty(db)
                return []
            self._refresh(db)
            # IndexFlatIP positions follow the sorted SQLite row ids. Select the
            # authorized subset before ranking, even for highly selective filters.
            positions = np.searchsorted(self._row_ids, allowed)
            selector = self._faiss.IDSelectorArray(positions)
            params = self._faiss.SearchParameters(sel=selector)
            scores, labels = self._index.search(query, min(top_k, len(positions)), params=params)
            hits = []
            for score, label in zip(scores[0], labels[0], strict=True):
                if label < 0:
                    continue
                key = int(self._row_ids[label])
                row = db.execute(f"SELECT {_RECORD} FROM records WHERE row_id=?", (key,)).fetchone()
                hits.append(self._hit(row, score))
            return hits

    def search_children(
        self, parent_uri: str, query_vector: list[float], filters: dict, top_k: int
    ) -> list[SeedHit]:
        return self.search_by_vector(query_vector, {**filters, "parent_uri": parent_uri}, top_k)
