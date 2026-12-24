"""SQLite FTS5 projection of the canonical records."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from itertools import islice
from pathlib import Path
from typing import Any

from core.default_lexical_analyzer import DefaultLexicalAnalyzer
from core.errors import OperationDeadlineExceededError
from core.lexical import (
    DEFAULT_MAX_DOCUMENT_CHARS,
    DEFAULT_MAX_QUERY_TERMS,
    LEXICAL_METADATA_VERSION,
    LEXICAL_MIGRATION_READ_METHODS,
    LEXICAL_MIGRATION_RUNTIME_WRITES,
    LexicalHit,
    LexicalRecord,
    lexical_document_metadata,
)
from core.memory_names import memory_directory
from core.operation_deadline import check_deadline, operation_deadline, remaining_seconds
from core.projection_ownership import check_projection_owner

logger = logging.getLogger(__name__)

_BUSY_TIMEOUT_MS = 5000
_REBUILD_LEASE_SECONDS = 3600
_REBUILD_BATCH_SIZE = 256
_DOCUMENT_COLUMNS = (
    "record_id,account_id,owner_space,context_type,category,level,memory_directory,metadata,terms"
)
_UPSERT = f"""
    INSERT INTO documents({_DOCUMENT_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(record_id) DO UPDATE SET account_id=excluded.account_id,
        owner_space=excluded.owner_space,context_type=excluded.context_type,
        category=excluded.category,level=excluded.level,memory_directory=excluded.memory_directory,
        metadata=excluded.metadata,terms=excluded.terms
"""
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS projection_state (
        id INTEGER PRIMARY KEY CHECK(id=1), generation INTEGER NOT NULL,
        all_scopes_dirty INTEGER NOT NULL, records_deleted INTEGER NOT NULL,
        schema_identity TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS projection_metadata_state (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), metadata_version INTEGER NOT NULL DEFAULT 1
    );
    CREATE TABLE IF NOT EXISTS account_generations (
        account_id TEXT PRIMARY KEY, generation INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS scope_checkpoints (
        account_id TEXT, owner_space TEXT, rebuilt INTEGER NOT NULL, dirty INTEGER NOT NULL,
        PRIMARY KEY(account_id, owner_space)
    );
    CREATE TABLE IF NOT EXISTS scope_metadata_versions (
        account_id TEXT NOT NULL, owner_space TEXT NOT NULL,
        metadata_version INTEGER NOT NULL, metadata_generation INTEGER NOT NULL,
        PRIMARY KEY(account_id, owner_space)
    );
    CREATE TABLE IF NOT EXISTS documents (
        row_id INTEGER PRIMARY KEY, record_id TEXT NOT NULL UNIQUE,
        account_id TEXT NOT NULL, owner_space TEXT NOT NULL, context_type TEXT, category TEXT,
        level INTEGER NOT NULL, memory_directory TEXT, metadata TEXT NOT NULL, terms TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS document_scope ON documents(account_id,owner_space);
    CREATE INDEX IF NOT EXISTS document_missing_text_digest ON documents(account_id,owner_space)
        WHERE json_extract(metadata, '$.text_digest') IS NULL;
    CREATE VIRTUAL TABLE IF NOT EXISTS postings USING fts5(
        terms, content='documents', content_rowid='row_id'
    );
    CREATE TRIGGER IF NOT EXISTS document_insert AFTER INSERT ON documents BEGIN
        INSERT INTO postings(rowid,terms) VALUES (new.row_id,new.terms);
    END;
    CREATE TRIGGER IF NOT EXISTS document_delete AFTER DELETE ON documents BEGIN
        INSERT INTO postings(postings,rowid,terms) VALUES ('delete',old.row_id,old.terms);
    END;
    CREATE TRIGGER IF NOT EXISTS document_update AFTER UPDATE ON documents BEGIN
        INSERT INTO postings(postings,rowid,terms) VALUES ('delete',old.row_id,old.terms);
        INSERT INTO postings(rowid,terms) VALUES (new.row_id,new.terms);
    END;
    CREATE TABLE IF NOT EXISTS rebuilds (
        id TEXT PRIMARY KEY, generation INTEGER NOT NULL, expires_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS staged_documents (
        rebuild_id TEXT NOT NULL REFERENCES rebuilds(id) ON DELETE CASCADE,
        record_id TEXT NOT NULL, account_id TEXT NOT NULL, owner_space TEXT NOT NULL,
        context_type TEXT, category TEXT, level INTEGER NOT NULL, memory_directory TEXT,
        metadata TEXT NOT NULL, terms TEXT NOT NULL, PRIMARY KEY(rebuild_id,record_id)
    );
    CREATE INDEX IF NOT EXISTS staged_document_record ON staged_documents(record_id,account_id);
"""


class SQLiteLexicalIndex:
    """Shared local BM25 index with transactional projection checkpoints."""

    migration_runtime_writes = LEXICAL_MIGRATION_RUNTIME_WRITES
    migration_read_methods = LEXICAL_MIGRATION_READ_METHODS | {"migration_record_count", "matches_scope"}

    supported_filters = frozenset(
        {
            "account_id",
            "owner_space",
            "context_type",
            "category",
            "level",
            "memory_directory",
        }
    )

    def __init__(
        self,
        path: str,
        *,
        max_query_terms: int = DEFAULT_MAX_QUERY_TERMS,
        max_query_chars: int = 32768,
        max_document_chars: int = DEFAULT_MAX_DOCUMENT_CHARS,
        query_timeout_ms: int = 5000,
    ) -> None:
        if not path or path == ":memory:":
            raise ValueError("SQLite lexical index requires a shared database file path")
        for name, value, limit in (
            ("max_query_terms", max_query_terms, 256),
            ("max_query_chars", max_query_chars, 262144),
            ("max_document_chars", max_document_chars, 1048576),
            ("query_timeout_ms", query_timeout_ms, 300000),
        ):
            if not 1 <= value <= limit:
                raise ValueError(f"{name} must be between 1 and {limit}")
        self._path = Path(path).expanduser().resolve()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._analyzer = DefaultLexicalAnalyzer()
        self._max_query_terms = max_query_terms
        self._max_query_chars = max_query_chars
        self._max_document_chars = max_document_chars
        self._query_timeout_seconds = query_timeout_ms / 1000
        self._lock = threading.Lock()
        self._closed = False
        self._db = sqlite3.connect(
            self._path, timeout=_BUSY_TIMEOUT_MS / 1000, check_same_thread=False
        )
        try:
            self._enable_wal()
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript("BEGIN IMMEDIATE; " + _SCHEMA)
            identity = f"fts5-v1:{self._analyzer.identity}:chars={max_document_chars}"
            with self._db as db:
                stored = db.execute(
                    "SELECT schema_identity FROM projection_state WHERE id=1"
                ).fetchone()
                if stored and stored[0] != identity:
                    raise RuntimeError(
                        "SQLite lexical index schema changed; configure a new projection path"
                    )
                if not stored:
                    db.execute("INSERT INTO projection_state(id,generation,all_scopes_dirty,records_deleted,"
                               "schema_identity) VALUES (1,0,0,0,?)", (identity,))
                row = db.execute("SELECT metadata_version FROM projection_metadata_state WHERE singleton=1").fetchone()
                if not row or row[0] < LEXICAL_METADATA_VERSION:
                    if stored:
                        db.execute("UPDATE projection_state SET all_scopes_dirty=? WHERE id=1",
                                   (self._next_generation(db),))
                    db.execute(
                        "INSERT OR REPLACE INTO projection_metadata_state VALUES (1,?)", (LEXICAL_METADATA_VERSION,),
                    )
        except Exception:
            self._db.close()
            raise

    def _enable_wal(self) -> None:
        deadline = time.monotonic() + _BUSY_TIMEOUT_MS / 1000
        while True:
            try:
                mode = self._db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                if mode != "wal":
                    raise RuntimeError("SQLite lexical index requires WAL journal mode")
                return
            except sqlite3.OperationalError as exc:
                remaining = deadline - time.monotonic()
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if remaining <= 0 or code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise
                time.sleep(min(0.01, remaining))

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._db as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _next_generation(db: sqlite3.Connection) -> int:
        db.execute("UPDATE projection_state SET generation=generation+1 WHERE id=1")
        return int(db.execute("SELECT generation FROM projection_state WHERE id=1").fetchone()[0])

    @staticmethod
    def _touch_accounts(db: sqlite3.Connection, accounts: Iterable[str], generation: int) -> None:
        db.executemany(
            "INSERT INTO account_generations VALUES (?,?) "
            "ON CONFLICT(account_id) DO UPDATE SET generation=excluded.generation",
            ((account, generation) for account in dict.fromkeys(accounts)),
        )

    def _document(self, record: LexicalRecord) -> tuple:
        if not record.account_id or not record.owner_space:
            raise ValueError("lexical records require account_id and owner_space")
        content = (record.text or "")[: self._max_document_chars]
        metadata = lexical_document_metadata(record, content)
        metadata.update(account_id=record.account_id, owner_space=record.owner_space)
        terms = self._analyzer.analyze_document(content)
        return (
            record.id,
            record.account_id,
            record.owner_space,
            metadata.get("context_type"),
            metadata.get("category"),
            record.level,
            memory_directory(record.uri),
            json.dumps(metadata, ensure_ascii=False),
            " ".join(terms),
        )

    def upsert_many(self, records: Sequence[LexicalRecord]) -> None:
        if records:
            documents = [self._document(record) for record in records]
            with self._write() as db:
                check_projection_owner()
                self._touch_accounts(db, (r.account_id for r in records), self._next_generation(db))
                db.executemany(_UPSERT, documents)

    def delete_for_account(self, record_ids: Sequence[str], *, account_id: str) -> None:
        self.delete(record_ids, account_id=account_id)

    def delete(self, record_ids: Sequence[str], *, account_id: str = "") -> None:
        if not record_ids:
            return
        with self._write() as db:
            check_projection_owner()
            generation = self._next_generation(db)
            if account_id:
                self._touch_accounts(db, (account_id,), generation)
                db.executemany(
                    "DELETE FROM documents WHERE record_id=? AND account_id=?",
                    ((key, account_id) for key in record_ids),
                )
                return

            accounts: set[str] = set()
            missed = False
            for key in dict.fromkeys(record_ids):
                owners = db.execute(
                    "SELECT account_id FROM documents WHERE record_id=? "
                    "UNION ALL SELECT account_id FROM staged_documents WHERE record_id=?",
                    (key, key),
                ).fetchall()
                if not owners:
                    missed = True
                else:
                    accounts.update(row[0] for row in owners)
                    db.execute("DELETE FROM documents WHERE record_id=?", (key,))
            if missed:
                db.execute("UPDATE projection_state SET records_deleted=? WHERE id=1", (generation,))
            else:
                self._touch_accounts(db, accounts, generation)

    def delete_scope(self, *, account_id: str, owner_space: str | None = None) -> int:
        if not account_id:
            raise ValueError("account_id is required")
        filters = {"account_id": account_id}
        if owner_space is not None:
            filters["owner_space"] = owner_space
        where, args = self._filters(filters)
        with self._write() as db:
            check_projection_owner()
            self._touch_accounts(db, (account_id,), self._next_generation(db))
            db.execute(
                f"DELETE FROM rebuilds WHERE id IN (SELECT rebuild_id FROM staged_documents AS d WHERE {where})",
                args,
            )
            db.execute(f"DELETE FROM scope_checkpoints AS d WHERE {where}", args)
            db.execute(f"DELETE FROM scope_metadata_versions AS d WHERE {where}", args)
            return db.execute(f"DELETE FROM documents AS d WHERE {where}", args).rowcount

    @staticmethod
    def _filters(filters: dict[str, Any]) -> tuple[str, tuple]:
        clauses = []
        args: list[Any] = []
        for name, value in filters.items():
            values = value if isinstance(value, (tuple, list, set, frozenset)) else (value,)
            values = tuple(item for item in values if item is not None)
            clauses.append(f"d.{name} IN ({','.join('?' for _ in values)})" if values else "1=0")
            args.extend(values)
        return " AND ".join(clauses), tuple(args)

    def search(
        self, query: str, top_k: int, filters: dict[str, Any] | None = None
    ) -> list[LexicalHit]:
        filters = dict(filters or {})
        unknown = set(filters) - self.supported_filters
        if unknown:
            raise ValueError(f"unsupported lexical filters: {sorted(unknown)}")
        if not isinstance(filters.get("account_id"), str) or not filters["account_id"]:
            raise ValueError("lexical search requires an account_id filter")
        if top_k < 1:
            return []
        with operation_deadline(self._query_timeout_seconds):
            terms = dict.fromkeys(self._analyzer.analyze_query(query[: self._max_query_chars]))
            expression = " OR ".join(f'"{term}"' for term in islice(terms, self._max_query_terms))
            if not expression:
                return []
            where, args = self._filters(filters)
            if not self._lock.acquire(timeout=remaining_seconds()):
                raise OperationDeadlineExceededError("Operation deadline exceeded")
            try:
                milliseconds = max(1, int(remaining_seconds() * 1000))
                self._db.execute(f"PRAGMA busy_timeout={milliseconds}")
                expires_at = time.monotonic() + milliseconds / 1000
                self._db.set_progress_handler(lambda: int(time.monotonic() >= expires_at), 1000)
                rows = self._db.execute(
                    "SELECT d.record_id,d.metadata,rank FROM postings "
                    "JOIN documents d ON d.row_id=postings.rowid "
                    f"WHERE postings MATCH ? AND {where} ORDER BY rank,d.row_id LIMIT ?",
                    (expression, *args, top_k),
                ).fetchall()
                check_deadline()
            except sqlite3.OperationalError:
                check_deadline()
                raise
            finally:
                try:
                    self._db.set_progress_handler(None, 0)
                    self._db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
                finally:
                    self._lock.release()
        return [
            LexicalHit(record_id, -score, json.loads(metadata))
            for record_id, metadata, score in rows
        ]

    def begin_rebuild(self) -> str:
        rebuild_id = uuid.uuid4().hex
        now = time.time()
        with self._write() as db:
            db.execute("DELETE FROM rebuilds WHERE expires_at<=?", (now,))
            db.execute(
                "INSERT INTO rebuilds VALUES (?,?,?)",
                (rebuild_id, self._next_generation(db), now + _REBUILD_LEASE_SECONDS),
            )
        return rebuild_id

    def abort_rebuild(self, rebuild_id: str) -> None:
        with self._write() as db:
            db.execute("DELETE FROM rebuilds WHERE id=?", (rebuild_id,))

    def replace_scopes(
        self,
        *,
        rebuild_id: str,
        account_id: str,
        owner_spaces: Sequence[str],
        records: Iterable[LexicalRecord],
    ) -> bool:
        scopes = tuple(dict.fromkeys(scope for scope in owner_spaces if scope))
        if not account_id or not scopes:
            raise ValueError("account_id and owner_spaces are required")
        scope_set = frozenset(scopes)

        def staged_records():
            for record in records:
                if record.account_id != account_id or record.owner_space not in scope_set:
                    raise ValueError("replacement records must belong to the requested scopes")
                yield (rebuild_id, *self._document(record))

        def rebuild_is_current(db: sqlite3.Connection) -> bool:
            return db.execute(
                "SELECT 1 FROM rebuilds r CROSS JOIN projection_state s "
                "LEFT JOIN account_generations a ON a.account_id=? "
                "WHERE r.id=? AND r.expires_at>? AND r.generation >= "
                "MAX(s.all_scopes_dirty,s.records_deleted,COALESCE(a.generation,0))",
                (account_id, rebuild_id, time.time()),
            ).fetchone() is not None

        staged = staged_records()
        try:
            while batch := list(islice(staged, _REBUILD_BATCH_SIZE)):
                with self._write() as db:
                    if not rebuild_is_current(db):
                        db.execute("DELETE FROM rebuilds WHERE id=?", (rebuild_id,))
                        return False
                    db.executemany(
                        "INSERT OR REPLACE INTO staged_documents VALUES (?,?,?,?,?,?,?,?,?,?)",
                        batch,
                    )
            with self._write() as db:
                publish = rebuild_is_current(db)
                if publish:
                    where, args = self._filters({"account_id": account_id, "owner_space": scopes})
                    db.execute(f"DELETE FROM documents AS d WHERE {where}", args)
                    db.execute(
                        f"INSERT INTO documents ({_DOCUMENT_COLUMNS}) "
                        f"SELECT {_DOCUMENT_COLUMNS} FROM staged_documents WHERE rebuild_id=?",
                        (rebuild_id,),
                    )
                    generation = self._next_generation(db)
                    self._touch_accounts(db, (account_id,), generation)
                    db.executemany(
                        "INSERT INTO scope_checkpoints VALUES (?,?,?,0) "
                        "ON CONFLICT(account_id,owner_space) DO UPDATE SET rebuilt=excluded.rebuilt",
                        ((account_id, scope, generation) for scope in scopes),
                    )
                    db.executemany(
                        "INSERT INTO scope_metadata_versions VALUES (?,?,?,?) "
                        "ON CONFLICT(account_id,owner_space) DO UPDATE SET "
                        "metadata_version=excluded.metadata_version, "
                        "metadata_generation=excluded.metadata_generation",
                        ((account_id, scope, LEXICAL_METADATA_VERSION, generation) for scope in scopes),
                    )
                db.execute("DELETE FROM rebuilds WHERE id=?", (rebuild_id,))
                return publish
        except Exception:
            try:
                self.abort_rebuild(rebuild_id)
            except sqlite3.Error:
                logger.warning("Unable to discard SQLite lexical rebuild", exc_info=True)
            raise

    def ready_scopes(self, account_id: str, owner_spaces: Sequence[str]) -> frozenset[str]:
        if not account_id or not owner_spaces:
            return frozenset()
        where, args = self._filters({"account_id": account_id, "owner_space": owner_spaces})
        with self._lock:
            rows = self._db.execute(
                "SELECT d.owner_space FROM scope_checkpoints d "
                "JOIN scope_metadata_versions m ON m.account_id=d.account_id AND m.owner_space=d.owner_space "
                "CROSS JOIN projection_state s "
                f"WHERE {where} AND d.rebuilt>=MAX(d.dirty,s.all_scopes_dirty) "
                "AND m.metadata_version>=? AND m.metadata_generation=d.rebuilt "
                "AND NOT EXISTS (SELECT 1 FROM documents doc WHERE doc.account_id=d.account_id "
                "AND doc.owner_space=d.owner_space AND json_extract(doc.metadata, '$.text_digest') IS NULL)",
                (*args, LEXICAL_METADATA_VERSION),
            ).fetchall()
        return frozenset(scope for (scope,) in rows)

    def dirty_generations(self, account_id: str, owner_spaces: Sequence[str]) -> dict[str, int]:
        if not account_id or not owner_spaces:
            return {}
        where, args = self._filters({"account_id": account_id, "owner_space": owner_spaces})
        with self._lock:
            rows = self._db.execute(
                "SELECT d.owner_space,d.dirty,s.all_scopes_dirty FROM projection_state s "
                f"LEFT JOIN scope_checkpoints d ON {where}",
                args,
            ).fetchall()
        global_dirty = rows[0][2]
        dirty = {scope: max(generation, global_dirty) for scope, generation, _ in rows if scope}
        return {scope: dirty.get(scope, global_dirty) for scope in owner_spaces}

    def mark_scopes_dirty(self, scopes: Sequence[tuple[str, str]]) -> None:
        scopes = tuple((account, scope) for account, scope in scopes if account and scope)
        if scopes:
            with self._write() as db:
                generation = self._next_generation(db)
                self._touch_accounts(db, (account for account, _ in scopes), generation)
                db.executemany(
                    "INSERT INTO scope_checkpoints VALUES (?,?,0,?) "
                    "ON CONFLICT(account_id,owner_space) DO UPDATE SET dirty=excluded.dirty",
                    ((account, scope, generation) for account, scope in scopes),
                )

    def mark_all_scopes_dirty(self) -> None:
        with self._write() as db:
            db.execute(
                "UPDATE projection_state SET all_scopes_dirty=? WHERE id=1",
                (self._next_generation(db),),
            )

    def migration_record_count(self):
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM documents").fetchone()[0]

    def matches_scope(self, account_id, owner_space, records):
        if owner_space not in self.ready_scopes(account_id, [owner_space]):
            return False
        with self._lock:
            expected_count = 0
            for record in records:
                row = self._db.execute(
                    f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE record_id=? AND account_id=? AND owner_space=?",
                    (record.id, account_id, owner_space),
                ).fetchone()
                if row is None or tuple(row) != self._document(record):
                    return False
                expected_count += 1
            count, = self._db.execute("SELECT count(*) FROM documents WHERE account_id=? AND owner_space=?",
                                      (account_id, owner_space)).fetchone()
            return count == expected_count

    def health(self) -> dict[str, Any]:
        with self._lock:
            records = (
                0
                if self._closed
                else self._db.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            )
            return {"provider": "sqlite_fts", "available": not self._closed, "records": records}

    def close(self, timeout: float = 5.0) -> bool:
        if not self._lock.acquire(timeout=max(timeout, 0.0)):
            return False
        try:
            if not self._closed:
                self._db.close()
                self._closed = True
            return True
        finally:
            self._lock.release()
