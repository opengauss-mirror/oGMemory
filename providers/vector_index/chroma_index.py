# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""ChromaDB-backed Vector Index with persistence.

Data survives server restarts. Uses ChromaDB's embedding-free mode - vectors
come from the Embedder, not from ChromaDB's built-in models.
"""

import hashlib
import heapq
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from core.errors import RetrievalSearchError, before_persistent_write
from core.interfaces import VECTOR_MIGRATION_READ_METHODS, VECTOR_MIGRATION_RUNTIME_WRITES, VectorIndex
from core.lexical import vector_hit_metadata
from core.memory_names import memory_directory
from core.models import SHARED_VECTOR_FILTER_FIELDS, IndexRecord, SeedHit
from core.projection_ownership import check_projection_owner
from core.resource_identity import CODE_INDEX_METADATA_FIELDS
from core.vector_math import cosine_similarity

logger = logging.getLogger(__name__)

_RECORD_FILTER_FIELDS = ("account_id", "owner_space", "category", "context_type", "resource_type",
                         *SHARED_VECTOR_FILTER_FIELDS)

DEFAULT_CHROMA_BATCH_SIZE = 5_000
_CHROMA_LOCKS: dict[str, threading.RLock] = {}
_CHROMA_LOCKS_GUARD = threading.Lock()
_WINDOWS_LOCK_RETRY_SECONDS = 0.05


def _get_process_lock(lock_path: str) -> threading.RLock:
    with _CHROMA_LOCKS_GUARD:
        lock = _CHROMA_LOCKS.get(lock_path)
        if lock is None:
            lock = threading.RLock()
            _CHROMA_LOCKS[lock_path] = lock
        return lock


def _is_windows_lock_conflict(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in {33, 36}
    return getattr(exc, "errno", None) in {11, 13}


def _lock_windows_file(fh) -> None:
    import msvcrt

    while True:
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if not _is_windows_lock_conflict(exc):
                raise
            time.sleep(_WINDOWS_LOCK_RETRY_SECONDS)


def _unlock_windows_file(fh) -> None:
    import msvcrt

    fh.seek(0)
    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


@contextmanager
def _chroma_directory_lock(lock_path: str):
    process_lock = _get_process_lock(lock_path)
    with process_lock:
        with open(lock_path, "a+b") as fh:
            if os.name == "nt":
                _lock_windows_file(fh)
                try:
                    yield
                finally:
                    _unlock_windows_file(fh)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextmanager
def _report_unresolved_vector_ids():
    try:
        yield
    except Exception as exc:
        if "Error finding id" in str(exc):
            from chromadb import errors

            if isinstance(exc, getattr(errors, "InternalError", ())):
                # A local Chroma reader may retain an older HNSW view after
                # another process commits. Do not report this as zero matches.
                raise RetrievalSearchError(
                    "Chroma could not resolve persisted vector IDs. Reload the Chroma reader and retry."
                ) from exc
        raise


class ChromaVectorIndex(VectorIndex):
    """Persistent vector index backed by ChromaDB."""

    migration_runtime_writes = VECTOR_MIGRATION_RUNTIME_WRITES | {'migration_identity', 'release_for_migration'}

    migration_read_methods = VECTOR_MIGRATION_READ_METHODS | {
        'iter_backup_records', 'iter_records',
        'validate_recovery_record'
    }

    def __init__(
        self,
        collection_name: str = "contextengine",
        persist_directory: str = ".chroma_data",
        dimension: int = 1536,
    ):
        with before_persistent_write():
            import chromadb

            if not persist_directory:
                raise ValueError("Chroma persist_directory is required")
            self._persist_directory = str(Path(persist_directory))
        self._dimension = dimension
        Path(self._persist_directory).mkdir(parents=True, exist_ok=True)
        self._lock_path = str(Path(self._persist_directory) / ".ogmemory-chroma.lock")
        with self._locked():
            self._client = chromadb.PersistentClient(path=self._persist_directory)
            self._collection = self._client.get_or_create_collection(
                name=collection_name,
                metadata={"hnsw:space": "cosine"},
            )
            existing = self._collection.count()
        logger.info(
            "ChromaVectorIndex ready: collection=%s, dir=%s, existing=%d records",
            collection_name, self._persist_directory, existing,
        )

    def _locked(self):
        return _chroma_directory_lock(self._lock_path)

    def upsert(self, records: list[IndexRecord]) -> None:
        if not records:
            return
        ids = [r.id for r in records]
        documents = [r.text for r in records]
        metadatas = [self._record_to_meta(r) for r in records]
        embeddings = []
        for r in records:
            real_emb = (r.metadata or {}).get("_embedding")
            if real_emb and isinstance(real_emb, list):
                embeddings.append(real_emb)
            else:
                embeddings.append(self._stable_vector(r.text))
        batch_size = self._provider_batch_size()
        with self._locked():
            check_projection_owner()
            for start in range(0, len(ids), batch_size):
                end = start + batch_size
                self._collection.upsert(
                    ids=ids[start:end],
                    embeddings=embeddings[start:end],
                    documents=documents[start:end],
                    metadatas=metadatas[start:end],
                )

    def delete(self, ids: list[str], *, account_id: str = "") -> None:
        if not ids:
            return
        batch_size = self._provider_batch_size()
        with self._locked():
            check_projection_owner()
            for start in range(0, len(ids), batch_size):
                self._collection.delete(ids=ids[start : start + batch_size],
                                        **({"where": {"account_id": account_id}} if account_id else {}))

    def search_by_vector(
        self,
        query_vector: list[float],
        filters: dict[str, Any],
        top_k: int,
    ) -> list[SeedHit]:
        chroma_where = self._build_where(filters)
        with self._locked(), _report_unresolved_vector_ids():
            if "memory_directory" in filters:
                # Derive type constraints from persisted URIs before nearest-neighbor truncation.
                uris = set()
                offset = 0
                while True:
                    page = self._collection.get(
                        where=chroma_where, include=["metadatas"], limit=1000, offset=offset,
                    )
                    for meta in page["metadatas"]:
                        uri = (meta or {}).get("uri", "")
                        if memory_directory(uri) in filters["memory_directory"]:
                            uris.add(uri)
                    if len(page["ids"]) < 1000:
                        break
                    offset += len(page["ids"])
                if not uris:
                    return []
                chroma_where = self._build_where({**filters, "uri": sorted(uris)})
            count = self._collection.count()
            if count == 0:
                return []
            results = self._collection.query(
                query_embeddings=[query_vector],
                n_results=min(top_k, count),
                where=chroma_where if chroma_where else None,
                include=["documents", "metadatas", "distances"],
            )
            if chroma_where and not results["ids"][0]:
                results = self._exact_filtered_query(query_vector, chroma_where, top_k)
        hits: list[SeedHit] = []
        if not results or not results["ids"] or not results["ids"][0]:
            return hits
        for i in range(len(results["ids"][0])):
            meta = results["metadatas"][0][i] if results["metadatas"] else {}
            doc = results["documents"][0][i] if results["documents"] else ""
            level = int(meta.get("level", 2))
            meta = vector_hit_metadata(meta, level, doc)
            if "agent_memory_grounding_json" in meta:
                meta["grounding"] = json.loads(meta.pop("agent_memory_grounding_json"))
            dist = results["distances"][0][i] if results["distances"] else 1.0
            score = max(0.0, 1.0 - dist)
            hits.append(SeedHit(
                uri=meta.get("uri", ""),
                score=score,
                level=level,
                parent_uri=meta.get("parent_uri"),
                context_type=meta.get("context_type", ""),
                category=meta.get("category", ""),
                owner_space=meta.get("owner_space", ""),
                abstract=meta.get("abstract", doc[:200] if doc else ""),
                has_overview=bool(meta.get("has_overview")),
                has_content=bool(meta.get("has_content")),
                active_count=int(meta.get("active_count", 0)),
                updated_at=meta.get("updated_at"),
                metadata=dict(meta),
            ))
        return hits

    def _exact_filtered_query(self, query_vector, where, top_k):
        # Filtered HNSW can omit candidates that metadata reads still return.
        best = []
        offset = 0
        while True:
            page = self._collection.get(
                where=where, include=["embeddings", "documents", "metadatas"],
                limit=1000, offset=offset,
            )
            rows = [
                (cosine_similarity(query_vector, list(vector)), record_id, document, metadata)
                for record_id, vector, document, metadata in zip(
                    page["ids"], page["embeddings"], page["documents"], page["metadatas"],
                )
            ]
            best = heapq.nlargest(top_k, best + rows, key=lambda row: row[0])
            if len(page["ids"]) < 1000:
                break
            offset += len(page["ids"])
        return {
            "ids": [[row[1] for row in best]],
            "documents": [[row[2] for row in best]],
            "metadatas": [[row[3] for row in best]],
            "distances": [[1.0 - row[0] for row in best]],
        }

    def get_embeddings(
        self,
        uris: list[str],
        filters: dict[str, Any],
        level: int = 0,
        *, expected_texts: dict[str, str] | None = None,
    ) -> dict[str, list[float]]:
        if not uris:
            return {}
        where = self._build_where({**filters, "level": level, "uri": uris})
        with self._locked():
            result = self._collection.get(
                where=where if where else None,
                include=["embeddings", "metadatas"] + (["documents"] if expected_texts is not None else []),
            )
        output: dict[str, list[float]] = {}
        embeddings = result.get("embeddings")
        metadatas = result.get("metadatas")
        if embeddings is None:
            embeddings = []
        if metadatas is None:
            metadatas = []
        wanted = set(uris)
        documents = result.get("documents")
        for position, (embedding, metadata) in enumerate(zip(embeddings, metadatas)):
            uri = str((metadata or {}).get("uri", ""))
            if expected_texts is not None and (documents is None or position >= len(documents)
                                               or documents[position] != expected_texts.get(uri)):
                continue
            if uri in wanted:
                output[uri] = [float(value) for value in embedding]
        return output

    def search_children(
        self,
        parent_uri: str,
        query_vector: list[float],
        filters: dict[str, Any],
        top_k: int,
    ) -> list[SeedHit]:
        enhanced = dict(filters)
        enhanced["parent_uri"] = parent_uri
        return self.search_by_vector(query_vector, enhanced, top_k)

    def delete_account_data(self, account_id: str) -> int:
        return self._delete_where({"account_id": account_id})

    def delete_by_owner_space(self, account_id: str, owner_space: str) -> int:
        return self._delete_where(
            {
                "$and": [
                    {"account_id": account_id},
                    {"owner_space": owner_space},
                ]
            }
        )

    def _delete_where(self, where: dict[str, Any]) -> int:
        deleted = 0
        batch_size = self._provider_batch_size()
        with self._locked():
            while True:
                existing = self._collection.get(
                    where=where,
                    limit=batch_size,
                    include=[],
                )
                ids = list(existing.get("ids", []))
                if not ids:
                    return deleted
                self._collection.delete(ids=ids)
                deleted += len(ids)

    # -- Helpers ---------------------------------------------------------------

    @staticmethod
    def _record_to_meta(record: IndexRecord) -> dict[str, Any]:
        meta = {
            "uri": record.uri,
            "level": record.level,
            "account_id": record.filters.get("account_id", ""),
            "owner_space": record.filters.get("owner_space", ""),
        }
        for key in (
            "abstract",
            "context_type",
            "category",
            "parent_uri",
            "has_overview",
            "has_content",
            "active_count",
            "updated_at",
            "when",
            "who",
            "where",
            "routing_key",
            "unit_key",
            "agent_memory_unit_key",
            "unit_revision",
            "record_kind",
            "representation_version",
            "memory_revision",
            "canonical_revision",
            "abstract_digest",
            "overview_digest",
            "content_digest",
            "node_created_at",
            "embedding_model",
            "embedding_dimension",
            *CODE_INDEX_METADATA_FIELDS,
        ):
            val = record.metadata.get(key) if record.metadata else None
            if val is not None:
                meta[key] = val
        # Filters are authoritative even when metadata contains an old copy.
        for key in _RECORD_FILTER_FIELDS:
            if key in record.filters:
                meta[key] = record.filters[key]
        if isinstance((record.metadata or {}).get("grounding"), list):
            meta["agent_memory_grounding_json"] = json.dumps(record.metadata["grounding"], ensure_ascii=False)
        sanitized: dict[str, str | int | float | bool] = {}
        for k, v in meta.items():
            if isinstance(v, bool):
                sanitized[k] = v
            elif isinstance(v, (int, float, str)):
                sanitized[k] = v
        return sanitized

    @staticmethod
    def _build_where(filters: dict[str, Any]) -> dict | None:
        conditions: list[dict] = []
        for key, expected in filters.items():
            if key == "level":
                if isinstance(expected, list):
                    conditions.append({"level": {"$in": expected}})
                else:
                    conditions.append({"level": expected})
            elif key in ("account_id", "owner_space", "resource_type", "uri"):
                if isinstance(expected, list):
                    conditions.append({key: {"$in": expected}})
                else:
                    conditions.append({key: expected})
            elif key in (*_RECORD_FILTER_FIELDS, "record_kind", "representation_version",
                         "embedding_model", "embedding_dimension", "memory_revision", "canonical_revision"):
                if isinstance(expected, list):
                    conditions.append({key: {"$in": expected}})
                else:
                    conditions.append({key: expected})
            elif key == "parent_uri":
                conditions.append({key: expected})
        if not conditions:
            return None
        if len(conditions) == 1:
            return conditions[0]
        return {"$and": conditions}

    def _provider_batch_size(self) -> int:
        getter = getattr(self._client, "get_max_batch_size", None)
        if callable(getter):
            provider_limit = int(getter())
        else:
            provider_limit = int(
                getattr(self._client, "max_batch_size", DEFAULT_CHROMA_BATCH_SIZE)
            )
        return max(1, min(DEFAULT_CHROMA_BATCH_SIZE, provider_limit))

    def _stable_vector(self, text: str) -> list[float]:
        import numpy as np
        seed = int(hashlib.md5(text.encode()).hexdigest(), 16)
        rng = np.random.RandomState(seed % (2**31))
        vec = rng.randn(self._dimension).astype(np.float32)
        norm = np.linalg.norm(vec)
        if norm > 0:
            vec /= norm
        return vec.tolist()

    def count(self, filters: dict[str, Any] | None = None) -> int:
        with self._locked():
            if not filters:
                return self._collection.count()
            result = self._collection.get(where=self._build_where(filters), include=[])
            return len(result.get("ids") or [])

    def release_for_migration(self) -> None:
        """Release this client's SDK cache while all instance accesses are paused."""
        close = getattr(self._client, "close", None)
        if not callable(close):
            raise ValueError("online migration requires chromadb>=1.5.2 with client close() support")
        with self._locked():
            close()

    migration_backup_format = "chroma-records"

    def migration_identity(self) -> dict:
        # Resolve by name again, rather than trusting the cached collection ID.
        # Deleting/recreating the same named collection must invalidate recovery.
        with self._locked():
            collection = self._client.get_collection(self._collection.name)
            return {"backend": "chroma", "directory": str(Path(self._persist_directory).resolve()),
                    "collection": collection.name, "collection_id": str(collection.id),
                    "dimension": self._dimension}

    def check_migration_target(self, *, empty=True, include_embedding=True) -> None:
        if empty and include_embedding:
            with self._locked():
                if self._collection.count():
                    raise ValueError("target vector index is not empty")
                # A read-only query validates a retained collection dimension even
                # after every row was deleted; it does not create probe records.
                try:
                    self._collection.query(
                        query_embeddings=[[0.0] * self._dimension], n_results=1,
                        include=["distances"],
                    )
                except Exception as exc:
                    raise ValueError("target Chroma index dimension could not be validated") from exc
            return
        with self._locked():
            if empty and self._collection.count():
                raise ValueError("target vector index is not empty")
            if not include_embedding and not callable(getattr(self._client, "close", None)):
                raise ValueError("online migration requires chromadb>=1.5.2 with client close() support")
            # Fetch the persisted collection constraint, not this client's cached
            # model or HNSW reader (another process may have indexed new rows).
            try:
                collection = self._client.get_collection(self._collection.name)
            except Exception as exc:
                raise ValueError("target Chroma index dimension could not be validated") from exc
            get_model = getattr(collection, "get_model", None)
            if not include_embedding and not callable(get_model):
                raise ValueError("online migration requires chromadb>=1.5.2 with metadata-only dimension validation")
            try:
                if not callable(get_model):
                    # Older SDKs support the offline contract through a query.
                    # Use the freshly fetched collection, not a stale handle.
                    collection.query(query_embeddings=[[0.0] * self._dimension],
                                     n_results=1, include=["distances"])
                    return
                dimension = get_model().dimension
            except Exception as exc:
                raise ValueError("target Chroma index dimension could not be validated") from exc
            if ((dimension is None and self._collection.count()) or
                    (dimension is not None and (type(dimension) is not int or dimension <= 0))):
                raise ValueError("target Chroma index dimension could not be validated")
            if dimension is not None and dimension != self._dimension:
                raise ValueError("target Chroma index dimension differs from configuration")
            if include_embedding:
                try:
                    self._collection.query(query_embeddings=[[0.0] * self._dimension],
                                           n_results=1, include=["distances"])
                except Exception as exc:
                    raise ValueError("target Chroma index dimension could not be validated") from exc

    def get_record(
        self, record_id: str, *, account_id: str = "", include_embedding: bool = True,
    ) -> IndexRecord | None:
        """Fetch one :class:`IndexRecord` by id.

        Returns ``None`` when no row matches. Mirrors the
        :class:`OpenGaussVectorIndex` implementation: ``text`` comes
        back as the full stored document, and ``metadata`` carries
        the per-record scope columns (``extracted_node_id``,
        ``video_id``, ``clip_id``, ``before_clip``).

        Chroma's ``collection.get`` returns documents by id in one
        round-trip; we then rehydrate the ``IndexRecord`` shape so
        callers don't need to know which backend they're on.
        """
        if not record_id:
            return None
        result = self._collection.get(
            ids=[record_id],
            include=["documents", "metadatas"] + (["embeddings"] if include_embedding else []),
            **({"where": {"account_id": account_id}} if account_id else {}),
        )
        ids = (result or {}).get("ids") or []
        if not ids:
            return None
        return self._result_record(result, 0)

    def validate_recovery_record(self, record):
        """Reject stored metadata that the ordinary upsert cannot reproduce."""
        stored = dict(record.metadata)
        stored.pop("_embedding", None)
        if "agent_memory_grounding_json" in stored:
            stored.pop("grounding", None)
        if json.dumps(stored, sort_keys=True) != json.dumps(self._record_to_meta(record), sort_keys=True):
            raise ValueError("Chroma recovery cannot reproduce stored metadata")

    def iter_records(self, batch_size: int = 256, *, for_backup=False):
        """Read stored records and embeddings for internal recovery.

        The caller must hold a maintenance barrier for the entire scan.
        """
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        fields = ["documents", "metadatas", "embeddings"]
        if for_backup:
            fields.append("uris")
        offset = 0
        while True:
            result = self._collection.get(
                limit=batch_size, offset=offset,
                include=fields,
            )
            ids = result.get("ids") or []
            if not ids:
                return
            for position in range(len(ids)):
                if for_backup:
                    documents = result.get("documents")
                    metadatas = result.get("metadatas")
                    metadata = (metadatas[position] or {}) if metadatas else {}
                    if result["uris"][position] is not None:
                        raise ValueError("Chroma recovery cannot reproduce a stored URI")
                    if documents is None or documents[position] is None:
                        raise ValueError("Chroma recovery requires a stored document")
                    if "_embedding" in metadata or "grounding" in metadata:
                        raise ValueError("Chroma recovery cannot reproduce reserved metadata")
                yield self._result_record(result, position)
            offset += len(ids)

    def iter_backup_records(self):
        return self.iter_records(for_backup=True)

    @staticmethod
    def _result_record(result, position):
        metadatas, documents = result.get("metadatas"), result.get("documents")
        meta = (metadatas[position] if metadatas else None) or {}
        doc = (documents[position] if documents else None) or ""
        embeddings = result.get("embeddings")
        emb = embeddings[position] if embeddings is not None and len(embeddings) else []
        # Restore the same filter contract used by record builders and migration
        # verification, including optional resource scope when present.
        filters = {
            key: meta.get(key, "")
            for key in _RECORD_FILTER_FIELDS
            if key in meta or key in {"account_id", "owner_space"}
        }
        metadata = dict(meta)
        if "agent_memory_grounding_json" in metadata:
            metadata["grounding"] = json.loads(metadata["agent_memory_grounding_json"])
        if len(emb) and "_embedding" not in metadata:
            metadata["_embedding"] = [float(x) for x in emb]
        return IndexRecord(
            id=str(result["ids"][position]),
            uri=str(meta.get("uri", "")),
            level=int(meta.get("level", 2)),
            text=doc,
            filters=filters,
            metadata=metadata,
        )
