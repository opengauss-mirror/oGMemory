# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Stage 4 — Result ranker.

Filters to L2 leaf nodes only, deduplicates by URI, sorts by score,
truncates to top_k, and converts into RetrievedBlock list.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
from typing import Protocol

from core.errors import AccessDeniedError, NodeBrokenError, NodeNotFoundError, OperationDeadlineExceededError
from core.models import (
    LeafHit,
    RequestContext,
    RetrievalConfig,
    RetrievedBlock,
    SeedHit,
    SeedResult,
    TypedQuery,
)
from core.operation_deadline import check_deadline
from retrieval.context_reader import ContextReader
from retrieval.identity import canonical_uri, memory_identity, memory_unit_key
from retrieval.temporal import ISO_DATE as _ISO_DATE
from retrieval.temporal import date_tokens as _date_tokens
from retrieval.visibility import visible_before_deadline
from scene.retrieval import select_scene_evidence

logger = logging.getLogger(__name__)
_UNAVAILABLE_ERRORS = (AccessDeniedError, PermissionError, NodeNotFoundError, NodeBrokenError, FileNotFoundError)


@contextmanager
def _optional_read(operation: str, uri: str = "", *, propagate_unavailable: bool = False):
    """Allow best-effort enrichment only while the caller's budget remains."""
    check_deadline()
    try:
        yield
    except OperationDeadlineExceededError:
        raise
    except Exception as exc:
        check_deadline()
        if propagate_unavailable and isinstance(exc, _UNAVAILABLE_ERRORS):
            raise
        logger.debug("%s failed for %s: %s", operation, uri, exc)
    else:
        check_deadline()


def merge_memory_hits(hits: Iterable[RetrievedBlock], top_k: int) -> list[RetrievedBlock]:
    """Rank hits across searches by their best score per memory unit."""
    best = {}
    for hit in hits:
        identity = memory_identity(hit.uri, hit.metadata)
        if identity not in best or hit.score > best[identity].score:
            best[identity] = hit
    ranked = sorted(best, key=lambda identity: (-best[identity].score, identity))
    return [best[identity] for identity in ranked[:top_k]]


_TEMPORAL_KEYWORDS = re.compile(
    r"\b("
    r"when|date|day|before|after|since|until|during|last|next|previous|"
    r"following|weekend|month|year|today|yesterday|tomorrow"
    r")\b",
    re.IGNORECASE,
)


def is_temporal_query(query: str | None) -> bool:
    text = query or ""
    return bool(_TEMPORAL_KEYWORDS.search(text) or _ISO_DATE.search(text))


def _temporal_bonus(hit: LeafHit, query_dates: set[str]) -> float:
    metadata = hit.metadata or {}
    when = str(metadata.get("when") or "")
    searchable = " ".join(
        str(value)
        for value in (
            when,
            hit.abstract,
        )
        if value
    )

    bonus = 0.0
    if when:
        bonus += 0.03
    if hit.category == "event":
        bonus += 0.02
    if query_dates:
        hit_dates = _date_tokens(searchable)
        if hit_dates & query_dates:
            bonus += 0.18
        elif hit_dates:
            bonus -= 0.04
    return bonus


def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        return " ".join(str(item) for item in value if item)
    return str(value)


def _metadata_values(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def _contains_token(query: str, value: object) -> bool:
    query_text = query.lower()
    for item in _metadata_values(value):
        phrase = item.lower()
        if re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", query_text):
            return True
    return False


def _metadata_bonus(hit: LeafHit, query: str, query_dates: set[str]) -> float:
    metadata = hit.metadata or {}
    bonus = 0.0

    when = metadata.get("when")
    if when:
        bonus += 0.02
        hit_dates = _date_tokens(_as_text(when))
        if query_dates and hit_dates & query_dates:
            bonus += 0.08
        elif query_dates and hit_dates:
            bonus -= 0.04

    if _contains_token(query, metadata.get("who")):
        bonus += 0.03
    if _contains_token(query, metadata.get("where")):
        bonus += 0.03
    if hit.category == "event" and is_temporal_query(query):
        bonus += 0.02

    return max(-0.04, min(0.12, bonus))


@dataclass(frozen=True)
class RankedHit:
    hit: LeafHit
    rank_score: float
    reason: str


class CandidateRanker(Protocol):
    def rank(self, query: TypedQuery, hits: list[LeafHit]) -> list[RankedHit]:
        ...


class SemanticRanker:
    def rank(self, query: TypedQuery, hits: list[LeafHit]) -> list[RankedHit]:
        query_dates = _date_tokens(query.text)
        temporal = is_temporal_query(query.text)

        ranked = [
            RankedHit(
                hit=hit,
                rank_score=hit.score + (_temporal_bonus(hit, query_dates) if temporal else 0.0),
                reason=f"vector score {hit.score:.4f}",
            )
            for hit in hits
        ]
        ranked.sort(key=lambda item: (item.rank_score, item.hit.score), reverse=True)
        return ranked


class MetadataAwareRanker:
    def rank(self, query: TypedQuery, hits: list[LeafHit]) -> list[RankedHit]:
        query_dates = _date_tokens(query.text)
        ranked = []
        for hit in hits:
            bonus = _metadata_bonus(hit, query.text, query_dates)
            ranked.append(
                RankedHit(
                    hit=hit,
                    rank_score=hit.score + bonus,
                    reason=(
                        f"metadata-aware rank {hit.score + bonus:.4f} "
                        f"(vector score {hit.score:.4f})"
                    ),
                )
            )
        ranked.sort(key=lambda item: (item.rank_score, item.hit.score), reverse=True)
        return ranked


def _make_ranker(strategy: str | None) -> CandidateRanker:
    if (strategy or "semantic").lower() == "metadata_aware":
        return MetadataAwareRanker()
    return SemanticRanker()


def _vec_to_leaf(v: SeedHit) -> LeafHit:
    """Convert a SeedHit to a LeafHit.

    This is a shared utility used by ResultRanker and RetrievalPipeline.
    """
    return LeafHit(
        uri=v.uri,
        score=v.score,
        level=v.level,
        parent_uri=v.parent_uri,
        category=v.category,
        owner_space=v.owner_space,
        abstract=v.abstract,
        has_overview=v.has_overview,
        has_content=v.has_content,
        active_count=v.active_count,
        updated_at=v.updated_at,
        metadata=dict(v.metadata or {}),
    )


class ResultRanker:
    def __init__(self, config: RetrievalConfig | None = None, relation_store=None) -> None:
        self.cfg = config or RetrievalConfig()
        self._relation_store = relation_store
        self._ranker = _make_ranker(getattr(self.cfg, "result_ranker_strategy", "semantic"))

    def assemble(
        self,
        typed_query: TypedQuery,
        leaf_hits: list[LeafHit],
        seed_result: SeedResult | None,
        ctx: RequestContext | None = None,
        *,
        fill_content_for_top_k: int = 0,
        context_reader=None,
        direct_evidence_reserve: float | None = None,
        rank_by_score: bool = False,
    ) -> list[RetrievedBlock]:
        candidates = list(leaf_hits) if leaf_hits else []

        if not candidates and seed_result:
            candidates = self._l2_from_seed(seed_result)

        l2_only = [h for h in candidates if h.level == 2]

        # Keep the highest-scored hit for each node or knowledge unit.
        seen_uris: dict[tuple[str, str], LeafHit] = {}
        for hit in l2_only:
            identity = memory_identity(hit.uri, hit.metadata)
            if identity not in seen_uris or hit.score > seen_uris[identity].score:
                seen_uris[identity] = hit
        l2_only = list(seen_uris.values())

        graph_hits = [h for h in l2_only if h.metadata.get("retrieval_origin") == "graph_neighbor"]
        vector_hits = [h for h in l2_only if h.metadata.get("retrieval_origin") != "graph_neighbor"]
        if rank_by_score:
            direct_evidence_reserve = None
            ranked = [
                RankedHit(hit, hit.score, f"retrieval score {hit.score:.4f}")
                for hit in sorted(vector_hits, key=lambda hit: (-hit.score, memory_identity(hit.uri, hit.metadata)))
            ]
        else:
            ranked = self._ranker.rank(typed_query, vector_hits)
        dreaming = isinstance(context_reader, ContextReader) and context_reader.uses_dreaming
        filled = None
        is_visible = getattr(context_reader, "is_visible", None)
        if ctx is not None and dreaming:
            limit = typed_query.top_k
            if direct_evidence_reserve is not None or limit < 0:
                limit = len(ranked)
            ranked, filled = self._read_visible_prefix(ranked, limit, limit, context_reader, ctx)
            if graph_hits:
                graph_keys = [(hit.uri, memory_unit_key(hit.metadata) or None) for hit in graph_hits]
                check_deadline()
                graph_bodies = context_reader.read_many(graph_keys, ctx)
                check_deadline()
                graph_hits = [hit for hit, key in zip(graph_hits, graph_keys, strict=True)
                              if self._has_snapshot(graph_bodies[key], strict=True, unit_key=key[1])]
                filled.update(graph_bodies)
        elif ctx is not None and getattr(context_reader, "supports_batch_visibility", False) is True:
            uris = [item.hit.uri for item in ranked] + [hit.uri for hit in graph_hits]
            check_deadline()
            allowed = context_reader.visible_uris(uris, ctx)
            check_deadline()
            ranked = [item for item in ranked if item.hit.uri in allowed]
            if direct_evidence_reserve is None and typed_query.top_k >= 0:
                ranked = ranked[:typed_query.top_k]
            graph_hits = [hit for hit in graph_hits if hit.uri in allowed]
        elif ctx is not None and callable(is_visible):
            if (direct_evidence_reserve is None and not graph_hits
                    and not self.cfg.expand_hierarchy and not self.cfg.enable_graph_expansion
                    and typed_query.top_k > 0 and fill_content_for_top_k > 0
                    and isinstance(context_reader, ContextReader) and context_reader.uses_native_agfs):
                ranked, filled = self._read_visible_prefix(
                    ranked, typed_query.top_k, fill_content_for_top_k, context_reader, ctx,
                )
            else:
                visible = (item for item in ranked if visible_before_deadline(is_visible, item.hit.uri, ctx))
                ranked = list(islice(visible, typed_query.top_k)) if (
                    direct_evidence_reserve is None and typed_query.top_k >= 0
                ) else list(visible)
            graph_hits = [hit for hit in graph_hits if visible_before_deadline(is_visible, hit.uri, ctx)]
        top = select_scene_evidence(
            ranked, typed_query.top_k, direct_evidence_reserve,
            lambda item: bool(item.hit.metadata.get("scene_expanded")),
        )
        if direct_evidence_reserve is not None:
            top.sort(key=lambda item: (item.rank_score, item.hit.score), reverse=True)
        top += [RankedHit(h, h.score, f"graph score {h.score:.4f}")
                for h in sorted(graph_hits, key=lambda h: (-h.score,h.uri))]

        blocks: list[RetrievedBlock] = []
        for item in top:
            hit = item.hit
            blocks.append(
                RetrievedBlock(
                    uri=hit.uri,
                    level_hit="L2",
                    score=hit.score,
                    ranking_score=item.rank_score,
                    category=hit.category,
                    owner_space=hit.owner_space,
                    abstract=hit.abstract or None,
                    overview=hit.overview,
                    content_excerpt=hit.content_excerpt,
                    has_overview=hit.has_overview,
                    has_content=hit.has_content,
                    match_reason=item.reason,
                    metadata=dict(hit.metadata or {}),
                    context_type=(hit.metadata or {}).get("context_type", ""),
                )
            )

        # Fill content_excerpt for top-K results (read full content from AGFS)
        unavailable = set()
        if (dreaming or fill_content_for_top_k > 0) and context_reader and ctx:
            top_k_to_fill = len(blocks) if dreaming else min(fill_content_for_top_k, len(blocks))
            read_many = getattr(context_reader, "read_many", None)
            if filled is None and callable(read_many):
                requests = [(block.uri, memory_unit_key(block.metadata) or None)
                            for block in blocks[:top_k_to_fill]]
                with _optional_read("batch content fill"):
                    filled = read_many(requests, ctx)
            for i in range(top_k_to_fill):
                block = blocks[i]
                try:
                    with _optional_read("content fill", block.uri, propagate_unavailable=True):
                        unit_key = memory_unit_key(block.metadata)
                        if filled is None:
                            content_block = context_reader.read(
                                block.uri, ctx, **({"unit_key": unit_key} if unit_key else {}))
                        else:
                            content_block = filled[block.uri, unit_key or None]
                            if isinstance(content_block, Exception):
                                raise content_block
                        scene_expanded = block.metadata.get("scene_expanded")
                        block.metadata.update(content_block.metadata or {})
                        if scene_expanded:
                            block.metadata["scene_expanded"] = True
                        block.context_type = content_block.context_type
                        if dreaming:
                            block.abstract = content_block.abstract
                            block.overview = content_block.overview
                            block.has_overview = content_block.has_overview
                            block.has_content = content_block.has_content
                            if i < fill_content_for_top_k or block.content_excerpt is not None:
                                block.content_excerpt = content_block.content_excerpt
                        elif content_block.overview:
                            block.overview = content_block.overview
                        if not dreaming and content_block.content_excerpt:
                            block.content_excerpt = content_block.content_excerpt
                except _UNAVAILABLE_ERRORS:
                    unavailable.add(i)

        if unavailable:
            blocks = [block for index, block in enumerate(blocks) if index not in unavailable]

        # Fill relations from relation store
        if self._relation_store and ctx:
            for block in blocks:
                with _optional_read("relation fetch", block.uri):
                    block.relations = self._relation_store.get_one_hop(canonical_uri(block.uri), ctx, limit=3)

        return blocks

    @staticmethod
    def _has_snapshot(block, *, strict=False, unit_key=None):
        if strict and isinstance(block, Exception):
            if isinstance(block, _UNAVAILABLE_ERRORS) or (unit_key is not None and isinstance(block, ValueError)):
                return False
            raise block
        return isinstance(block, RetrievedBlock) and block.content_excerpt is not None

    @staticmethod
    def _read_visible_prefix(ranked, top_k, fill_count, reader, ctx):
        """Use committed body reads to select the hydrated prefix in rank order."""
        visible = []
        filled = {}
        cursor = 0
        fill_count = min(fill_count, top_k)
        dreaming = reader.uses_dreaming
        while cursor < len(ranked) and len(visible) < fill_count:
            batch = ranked[cursor:cursor + fill_count - len(visible)]
            cursor += len(batch)
            keys = [(item.hit.uri, memory_unit_key(item.hit.metadata) or None) for item in batch]
            check_deadline()
            bodies = reader.read_many(keys, ctx)
            check_deadline()
            for item, key in zip(batch, keys, strict=True):
                block = bodies[key]
                if (ResultRanker._has_snapshot(block, strict=dreaming, unit_key=key[1])
                        or (not dreaming and visible_before_deadline(reader.is_visible, item.hit.uri, ctx))):
                    visible.append(item)
                    filled[key] = block
        if not dreaming:
            remaining = (item for item in ranked[cursor:]
                         if visible_before_deadline(reader.is_visible, item.hit.uri, ctx))
            visible.extend(islice(remaining, top_k - len(visible)))
        return visible, filled


    @staticmethod
    def _l2_from_seed(seed: SeedResult) -> list[LeafHit]:
        out: list[LeafHit] = []
        for v in seed.initial_candidates:
            if v.level == 2:
                out.append(_vec_to_leaf(v))
        return out
