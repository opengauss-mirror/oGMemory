# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Backend-neutral contracts for lexical retrieval projections."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from core.dreaming_evidence import timestamp
from core.models import IndexRecord

LEXICAL_METADATA_VERSION = 2
DEFAULT_MAX_DOCUMENT_CHARS = 262_144


def agfs_l0_text(abstract: str, overview: str) -> str:
    return f"{abstract}\n{overview}" if overview else abstract


def lexical_text_digest(text: str) -> str:
    """Hash the complete field before applying search or indexing limits."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def scoring_digest_field(level: int) -> str:
    return {0: "abstract_digest", 1: "overview_digest"}.get(level, "content_digest")


def missing_vector_digest(metadata: dict, level: int) -> str | None:
    field = scoring_digest_field(level)
    return None if metadata.get(field) else field


def vector_hit_metadata(metadata: dict, level: int, text: str | None) -> dict:
    """Recover legacy evidence while the provider still has the scored document."""
    result = dict(metadata)
    field = missing_vector_digest(metadata, level)
    if field and isinstance(text, str):
        result[field] = lexical_text_digest(text)
    return result


BM25_SCORE_FIELDS = (
    "_bm25_raw_score",
    "_bm25_content_digest",
    "_bm25_projected_digest",
    "_bm25_scored_uri",
)


def clear_bm25_score(metadata: dict) -> None:
    for key in BM25_SCORE_FIELDS:
        metadata.pop(key, None)


def lexical_document_metadata(record: LexicalRecord, content: str) -> dict:
    source = record.text or ""
    metadata = vector_hit_metadata(record.metadata or {}, record.level, source)
    # Scores describe one query. Only document evidence survives reindexing.
    clear_bm25_score(metadata)
    metadata.update(uri=record.uri, level=record.level, text_digest=lexical_text_digest(content))
    if len(content) < len(source):
        prefix = {0: "l0_prefix_digest", 1: "overview_prefix_digest", 2: "content_prefix_digest"}
        if record.level in prefix:
            metadata[prefix[record.level]] = metadata["text_digest"]
    return metadata


INDEXABLE_METADATA_FIELDS = frozenset(
    {
        "account_id",
        "owner_space",
        "context_type",
        "category",
        "parent_uri",
        "abstract",
        "has_overview",
        "has_content",
        "active_count",
        "updated_at",
        "level",
        "uri",
        "unit_key",
        "agent_memory_unit_key",
        "unit_revision",
        "agent_memory_version",
        "canonical_revision",
        "abstract_digest",
        "overview_digest",
        "content_digest",
        "l0_prefix_digest",
        "overview_prefix_digest",
        "content_prefix_digest",
        "node_created_at",
        "grounding",
    }
)


def normalize_creation_time(value: object) -> str:
    text = "" if value is None else str(value).strip()
    parsed = timestamp(text)
    return parsed.isoformat() if parsed else text


# A bounded lexical query prevents pathological expressions from monopolizing
# either an embedded or remote provider. Providers may expose a configurable
# override, but should keep a finite limit.
DEFAULT_MAX_QUERY_TERMS = 64  # Conservative operational bound, configurable.


@dataclass(frozen=True)
class LexicalRecord:
    """Minimal document projection required by a lexical provider."""

    id: str
    uri: str
    level: int
    text: str
    account_id: str
    owner_space: str
    metadata: dict[str, Any]


@dataclass(frozen=True)
class LexicalHit:
    """Backend-neutral lexical search result."""

    id: str
    score: float
    metadata: dict[str, Any]


@runtime_checkable
class LexicalAnalyzer(Protocol):
    """Deterministic document/query analyzer."""

    @property
    def identity(self) -> str: ...

    def analyze_document(self, text: str) -> list[str]: ...

    def analyze_query(self, text: str) -> list[str]: ...


LEXICAL_MIGRATION_READ_METHODS = frozenset({'dirty_generations', 'health', 'ready_scopes', 'search'})
LEXICAL_MIGRATION_RUNTIME_WRITES = frozenset({
    'abort_rebuild', 'begin_rebuild', 'delete', 'delete_for_account', 'delete_scope', 'mark_all_scopes_dirty',
    'mark_scopes_dirty', 'replace_scopes', 'upsert_many',
})


@runtime_checkable
class LexicalIndex(Protocol):
    """Small capability contract shared by lexical providers."""

    @property
    def supported_filters(self) -> frozenset[str]: ...

    def upsert_many(self, records: Sequence[LexicalRecord]) -> None: ...

    def delete(self, record_ids: Sequence[str]) -> None: ...

    def delete_scope(self, *, account_id: str, owner_space: str | None = None) -> int: ...

    def begin_rebuild(self) -> str: ...

    def replace_scopes(
        self,
        *,
        rebuild_id: str,
        account_id: str,
        owner_spaces: Sequence[str],
        records: Iterable[LexicalRecord],
    ) -> bool: ...

    def abort_rebuild(self, rebuild_id: str) -> None: ...

    def search(
        self,
        query: str,
        top_k: int,
        filters: dict[str, Any] | None = None,
    ) -> list[LexicalHit]: ...

    def health(self) -> dict[str, Any]: ...

    def close(self, timeout: float = 5.0) -> bool: ...


@dataclass(frozen=True)
class LexicalSQLResources:
    """Physical SQL objects owned by a lexical projection and its durable rebuild state."""
    connection_string: str = field(repr=False)
    tables: tuple[str, ...]
    sequences: tuple[str, ...]


@runtime_checkable
class RecoverableSQLLexicalIndex(Protocol):
    def migration_sql_resources(self) -> LexicalSQLResources: ...


@runtime_checkable
class MigrationLexicalVerifier(Protocol):
    """Verify each canonical scope and the physical size of the entire projection."""
    def migration_record_count(self) -> int: ...

    def matches_scope(self, account_id: str, owner_space: str, records: Iterable[LexicalRecord]) -> bool: ...


@runtime_checkable
class LexicalCheckpointStore(Protocol):
    """Durable projection-validity capability required for hybrid retrieval."""

    def ready_scopes(
        self, account_id: str, owner_spaces: Sequence[str]
    ) -> frozenset[str]: ...

    def dirty_generations(
        self, account_id: str, owner_spaces: Sequence[str]
    ) -> dict[str, int]:
        """Return monotonic invalidations, including global scope state."""
        ...

    def mark_scopes_dirty(
        self, scopes: Sequence[tuple[str, str]]
    ) -> None: ...

    def mark_all_scopes_dirty(self) -> None: ...


@runtime_checkable
class HybridLexicalIndex(LexicalIndex, LexicalCheckpointStore, Protocol):
    """Exact lexical capability set required by hybrid retrieval."""


@runtime_checkable
class AccountScopedLexicalDelete(Protocol):
    def delete_for_account(self, record_ids: Sequence[str], *, account_id: str) -> None: ...


def delete_lexical_records(index: LexicalIndex, record_ids: Sequence[str], account_id: str) -> None:
    if isinstance(index, AccountScopedLexicalDelete):
        index.delete_for_account(record_ids, account_id=account_id)
    else:
        index.delete(record_ids)


def purge_lexical_account(index: LexicalIndex, account_id: str) -> int:
    purge = getattr(index, "delete_account_data", None)
    if callable(purge):
        count: int = purge(account_id)
        return count
    return index.delete_scope(account_id=account_id)


def lexical_record_from_index_record(record: IndexRecord) -> LexicalRecord:
    """Create a minimal lexical projection from the shared index record."""

    filters = dict(record.filters or {})
    account_id = str(filters.get("account_id", ""))
    owner_space = str(filters.get("owner_space", ""))
    if not account_id or not owner_space:
        raise ValueError("lexical records require account_id and owner_space")

    combined = dict(record.metadata or {})
    combined.update(filters)
    combined.update({"uri": record.uri, "level": record.level})
    if record.level == 0 and not combined.get("abstract"):
        combined["abstract"] = record.text
    metadata = {
        key: combined[key]
        for key in INDEXABLE_METADATA_FIELDS
        if key in combined and combined[key] is not None
    }
    return LexicalRecord(
        id=record.id,
        uri=record.uri,
        level=record.level,
        text=record.text,
        account_id=account_id,
        owner_space=owner_space,
        metadata=vector_hit_metadata(metadata, record.level, record.text),
    )


def lexical_scopes_from_index_records(
    records: Sequence[IndexRecord],
) -> tuple[tuple[str, str], ...]:
    """Return the distinct lexical scopes affected by projection records."""

    scopes: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for record in records:
        filters = dict(record.filters or {})
        scope = (
            str(filters.get("account_id", "")),
            str(filters.get("owner_space", "")),
        )
        if all(scope) and scope not in seen:
            seen.add(scope)
            scopes.append(scope)
    return tuple(scopes)
