# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Stage 2 — Seed retriever.

Performs a global L0/L1/L2 vector search, or L2-only without expansion, optionally
augmented with BM25 keyword search via Vector-Anchored Fusion.
Splits results into starting_points (L0/L1) and initial_candidates (L2).
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from typing import Any

from core.enums import ContextType
from core.errors import OperationDeadlineExceededError
from core.interfaces import Embedder, VectorIndex
from core.models import (
    RequestContext,
    RetrievalConfig,
    RetrieverMode,
    SeedHit,
    SeedResult,
    TypedQuery,
    VectorSearchBranch,
)
from core.operation_deadline import check_deadline, current_deadline
from retrieval.candidate_pool import candidate_top_k
from retrieval.embedding import embed_texts_with_deadline
from retrieval.identity import memory_identity
from retrieval.owner_scope import (
    allowed_owner_space_filter,
    is_inaccessible_owner_space,
    retrieval_owner_roots,
)
from retrieval.trace import search_phase
from retrieval.vector_batch import VectorBatchInputs, try_vector_batch

logger = logging.getLogger(__name__)


class RetrievalConfigError(RuntimeError):
    """Retrieval is misconfigured (missing lexical backfill coordinator,
    unavailable required backfill, lexical provider lacking mandatory security filters).

    Raised — not degraded — so a broken deployment fails fast instead of
    silently returning vector-only results forever. Subclasses
    ``RuntimeError`` so pre-existing catch sites keep working.
    """


def _query_filter_key(typed_query: TypedQuery) -> tuple[Any, ...]:
    owner_space = typed_query.owner_space
    return (
        typed_query.context_type,
        typed_query.resource_type,
        tuple(owner_space) if isinstance(owner_space, (list, tuple)) else owner_space,
        tuple(typed_query.categories) if typed_query.categories else (),
        None if typed_query.memory_directories is None else tuple(typed_query.memory_directories),
    )


@dataclass
class PreparedSeedSearch:
    typed_query: TypedQuery
    ctx: RequestContext
    filters: dict[str, Any]
    vector_hits: list[SeedHit] | None = field(default=None, init=False)
    _batch_inputs: VectorBatchInputs | None = field(default=None, init=False)
    _filter_key: tuple[Any, ...] = field(default=(), init=False)


class SeedRetriever:
    """Global search with optional BM25 hybrid fusion and direct L2 mode."""

    def __init__(
        self,
        vector_index: VectorIndex,
        embedder: Embedder,
        config: RetrievalConfig | None = None,
        bm25_index: Any | None = None,
        lexical_backfill: Any | None = None,
        *,
        allow_lexical_warming: bool = False,
    ) -> None:
        self.vector_index = vector_index
        self.embedder = embedder
        self.config = config or RetrievalConfig()
        self.bm25_index = bm25_index
        self.lexical_backfill = lexical_backfill
        self._allow_lexical_warming = allow_lexical_warming

    def embed_query(self, text: str, *, fatal_errors: tuple[type[BaseException], ...] = ()) -> list[float]:
        if self.config.hybrid_enabled and self.config.semantic_weight <= 0:
            return []
        try:
            return embed_texts_with_deadline(self.embedder, [text])[0]
        except fatal_errors:
            raise
        except Exception as exc:
            # A caller-owned deadline is always fatal. Without a caller
            # deadline, preserve ordinary retrieval's keyword fallback unless
            # the caller explicitly designated the provider error as fatal.
            if isinstance(exc, OperationDeadlineExceededError) and current_deadline() is not None:
                raise
            check_deadline()
            logger.warning(
                "SeedRetriever: embed failed for query (%s: %s); continuing with keyword retrieval",
                type(exc).__name__, exc,
            )
            return []

    def _prepare_seed_filters(
        self,
        typed_query: TypedQuery,
        ctx: RequestContext,
    ) -> PreparedSeedSearch:
        prepared = PreparedSeedSearch(
            typed_query=typed_query,
            ctx=ctx,
            filters=copy.deepcopy(self.prepare_search_filters(typed_query, ctx)),
        )
        prepared._filter_key = _query_filter_key(typed_query)
        return prepared

    def _resolve_filters(self, prepared: PreparedSeedSearch) -> dict[str, Any]:
        if _query_filter_key(prepared.typed_query) == prepared._filter_key:
            return copy.deepcopy(prepared.filters)
        return self.prepare_search_filters(prepared.typed_query, prepared.ctx)

    def search(
        self,
        typed_query: TypedQuery,
        ctx: RequestContext,
        *,
        mode: str = RetrieverMode.QUICK,
        query_vector: list[float] | None = None,
    ) -> SeedResult:
        return self._search_with_filters(
            self._prepare_seed_filters(typed_query, ctx),
            mode=mode,
            query_vector=query_vector,
        )

    def _search_prepared(
        self,
        prepared: PreparedSeedSearch,
        typed_query: TypedQuery,
        ctx: RequestContext,
        *,
        mode: str = RetrieverMode.QUICK,
        query_vector: list[float] | None = None,
    ) -> SeedResult:
        if (
            not isinstance(prepared, PreparedSeedSearch)
            or prepared.typed_query is not typed_query
            or prepared.ctx is not ctx
        ):
            raise ValueError("prepared search filters do not match query context")
        return self._search_with_filters(
            prepared,
            mode=mode,
            query_vector=query_vector,
        )

    def _search_with_filters(
        self,
        prepared: PreparedSeedSearch,
        *,
        mode: str = RetrieverMode.QUICK,
        query_vector: list[float] | None = None,
    ) -> SeedResult:
        check_deadline()
        typed_query = prepared.typed_query
        ctx = prepared.ctx
        base_filters = self._resolve_filters(prepared)
        if is_inaccessible_owner_space(base_filters.get("owner_space")):
            return SeedResult(
                starting_points=[],
                initial_candidates=[],
                query_vector=[],
                root_uris=[],
            )
        semantic_enabled = (
            not self.config.hybrid_enabled or self.config.semantic_weight > 0
        )
        if semantic_enabled:
            # Root URIs are the hierarchical seeds _merge_starting_points
            # walks; they do not depend on the embedder, so compute them
            # unconditionally (when hierarchy expansion is enabled) — an
            # embedder failure degrades the vector search, not the root
            # starting points.
            root_uris = (
                self._get_root_uris(typed_query.context_type, ctx)
                if self.config.expand_hierarchy else []
            )
            if query_vector is None:
                query_vector = self.embed_query(typed_query.text)
            check_deadline()
            if (
                prepared.vector_hits is not None and query_vector
                and prepared._batch_inputs == self._batch_inputs(tuple(query_vector), typed_query, base_filters)
            ):
                global_results = copy.deepcopy(prepared.vector_hits)
            elif query_vector:
                global_results = self._global_vector_search(
                    query_vector, typed_query, base_filters
                )
            else:
                global_results = []
        else:
            query_vector = []
            root_uris = []
            global_results = []

        # Database-native hybrid retrieval compares ranks rather than provider-
        # specific score scales. The legacy in-memory path remains disabled
        # unless an index is explicitly supplied, preserving default behavior.
        lexical_enabled = (
            not self.config.hybrid_enabled or self.config.lexical_weight > 0
        )
        lexical_warming = False
        check_deadline()
        if self.bm25_index and lexical_enabled and (
            self.config.hybrid_enabled
            or getattr(self.bm25_index, "doc_count", 0) > 0
        ):
            try:
                if self.config.hybrid_enabled:
                    owner_spaces = self._hybrid_owner_spaces(base_filters.get("owner_space"))
                    if not owner_spaces:
                        bm25_results = []
                    else:
                        if self.lexical_backfill is None:
                            raise RetrievalConfigError(
                                "hybrid retrieval requires a lexical backfill coordinator"
                            )
                        with search_phase("lexical_ready"):
                            ready = self.lexical_backfill.ensure_ready(ctx, owner_spaces)
                        check_deadline()
                        if ready:
                            bm25_results = self._bm25_search(typed_query, ctx, base_filters)
                        elif self._allow_lexical_warming:
                            lexical_warming = True
                            bm25_results = []
                        else:
                            raise RetrievalConfigError("required lexical backfill is not ready")
                else:
                    bm25_results = self._bm25_search(typed_query, ctx, base_filters)
            except (OperationDeadlineExceededError, RetrievalConfigError):
                # Misconfiguration must fail fast — silently degrading to
                # vector-only results would hide a broken deployment forever.
                # Operational failures (any other exception, including a
                # RuntimeError from the index itself) still degrade below.
                raise
            except Exception as exc:
                # A transient/operational BM25 failure must not raise: log and
                # continue with whatever the vector side produced (possibly
                # nothing — the caller degrades rather than failing the turn).
                logger.warning(
                    "SeedRetriever: BM25 search failed (%s: %s) — "
                    "continuing without lexical results",
                    type(exc).__name__, exc,
                )
                bm25_results = []
            if bm25_results:
                if self.config.hybrid_enabled:
                    global_results = self._weighted_rrf(
                        global_results,
                        bm25_results,
                        semantic_weight=self.config.semantic_weight,
                        lexical_weight=self.config.lexical_weight,
                        rrf_k=self.config.rrf_k,
                    )
                else:
                    global_results = self._fuse_results(
                        global_results, bm25_results
                    )

        shared_prefix = f"ctx://{ctx.account_id}/spaces/"
        global_results = [hit for hit in global_results if not hit.uri.startswith(shared_prefix)]

        if not self.config.expand_hierarchy or not query_vector:
            # Hierarchy expansion is vector-driven: _merge_starting_points
            # yields starting points that HierarchicalSearcher resolves via
            # search_children, which builds cosine-distance SQL against the
            # query vector — pgvector cannot execute a match against
            # []::vector. Without a usable query vector (embedder degraded,
            # or lexical-only mode) return the lexical L2 hits directly and
            # skip the semantic traversal.
            return SeedResult(
                initial_candidates=[hit for hit in global_results if hit.level == 2],
                query_vector=query_vector,
                lexical_warming=lexical_warming,
            )

        starting_points, initial_candidates = self._merge_starting_points(
            root_uris, global_results,
        )

        return SeedResult(
            starting_points=starting_points,
            initial_candidates=initial_candidates,
            query_vector=query_vector,
            root_uris=root_uris,
            lexical_warming=lexical_warming,
        )

    @staticmethod
    def _get_root_uris(context_type: str | None, ctx: RequestContext) -> list[str]:
        # SECURITY: URI format per CLAUDE.md §1:
        # - ctx://{account}/users/{user}/memories/
        # - ctx://{account}/agents/{agent}/memories/
        # - ctx://{account}/agents/{agent}/skills/
        account = ctx.account_id
        user_roots, agent_roots, skill_roots = retrieval_owner_roots(ctx, single_agent=False, trailing_slash=True)
        if not context_type:
            return [*user_roots, f"ctx://{account}/resources/", *agent_roots, *skill_roots]
        ct = context_type.upper()
        if ct == ContextType.MEMORY.value:
            return [*user_roots, *agent_roots]
        if ct == ContextType.RESOURCE.value:
            return [f"ctx://{account}/resources/"]
        if ct == ContextType.SKILL.value:
            return skill_roots
        return []

    @search_phase("vector")
    def _global_vector_search(
        self,
        query_vector: list[float],
        typed_query: TypedQuery,
        base_filters: dict[str, Any],
    ) -> list[SeedHit]:
        branch = self._vector_request(typed_query, base_filters)
        return self.vector_index.search_by_vector(
            query_vector=query_vector, filters=branch.filters, top_k=branch.top_k,
        )

    def _vector_request(self, typed_query, base_filters) -> VectorSearchBranch:
        filters = {
            **base_filters,
            "level": [0, 1, 2] if self.config.expand_hierarchy else 2,
        }
        limit = self.config.vector_top_k if self.config.hybrid_enabled else candidate_top_k(
            self.config, typed_query.top_k, fallback_top_k=self.config.global_search_topk,
        )
        return VectorSearchBranch(filters, limit)

    def _batch_inputs(self, vector, query, filters) -> VectorBatchInputs:
        branch = self._vector_request(query, filters)
        return VectorBatchInputs.capture(vector, branch.filters, branch.top_k)

    def batch_vector_hits(self, prepared, vector):
        for search in prepared:
            search.vector_hits = None
            search._batch_inputs = None
        if (not vector or len(prepared) > 16
                or (self.config.hybrid_enabled and self.config.semantic_weight <= 0)):
            return None
        frozen_vector = tuple(vector)
        inputs = [
            self._batch_inputs(frozen_vector, p.typed_query, self._resolve_filters(p))
            for p in prepared
        ]
        groups = try_vector_batch(self.vector_index, list(frozen_vector), [snapshot.branch() for snapshot in inputs])
        if groups is not None:
            for search, snapshot, hits in zip(prepared, inputs, groups, strict=True):
                search.vector_hits = hits
                search._batch_inputs = snapshot
        return groups

    def prepare_search_filters(
        self,
        typed_query: TypedQuery,
        ctx: RequestContext,
    ) -> dict[str, Any]:
        filters: dict[str, Any] = {"account_id": ctx.account_id}
        if typed_query.context_type:
            filters["context_type"] = typed_query.context_type
        if typed_query.resource_type:
            filters["resource_type"] = typed_query.resource_type
        owner_space = allowed_owner_space_filter(
            typed_query,
            ctx,
            enforce_visible_scope=(
                True
                if self.config.hybrid_enabled
                else getattr(self.config, "owner_scope_filter_enabled", False)
            ),
        )
        if owner_space:
            filters["owner_space"] = owner_space
        if typed_query.categories:
            filters["category"] = typed_query.categories
        if typed_query.memory_directories is not None:
            filters["memory_directory"] = typed_query.memory_directories
        return filters

    @search_phase("bm25")
    def _bm25_search(
        self,
        typed_query: TypedQuery,
        ctx: RequestContext,
        base_filters: dict[str, Any] | None = None,
    ) -> list[SeedHit]:
        """BM25 keyword search with metadata filtering."""
        if base_filters is None:
            base_filters = self.prepare_search_filters(typed_query, ctx)
        filters = base_filters.copy()
        lexical_only = (
            self.config.hybrid_enabled and self.config.semantic_weight <= 0
        )
        l2_only = lexical_only or not self.config.expand_hierarchy
        if l2_only:
            filters["level"] = 2
        elif str(typed_query.context_type).upper() == "MEMORY":
            filters["level"] = [0, 1, 2]

        supported_filters = frozenset(
            getattr(self.bm25_index, "supported_filters", filters)
        )
        if "memory_directory" in filters and "memory_directory" not in supported_filters:
            # Provider-capability mismatches are misconfiguration, not
            # operational failures: raise RetrievalConfigError so the
            # caller's degrade-to-BM25 catch re-raises them (dev contract:
            # fail fast) instead of silently returning vector-only results.
            raise RetrievalConfigError("typed memory retrieval requires a lexical provider with a memory_directory filter")
        if not self.config.expand_hierarchy and "level" not in supported_filters:
            raise RetrievalConfigError("direct L2 retrieval requires a lexical provider with a level filter")
        if self.config.hybrid_enabled and not {
            "account_id", "owner_space"
        }.issubset(supported_filters):
            raise RetrievalConfigError(
                "lexical provider must support account_id and owner_space security filters"
            )
        provider_filters = {
            key: value for key, value in filters.items() if key in supported_filters
        }
        bm25_hits = self.bm25_index.search(
            query=typed_query.text,
            top_k=(
                self.config.lexical_top_k
                if self.config.hybrid_enabled
                else candidate_top_k(
                    self.config,
                    typed_query.top_k,
                    fallback_top_k=self.config.global_search_topk,
                )
            ),
            filters=provider_filters,
        )
        hits: list[SeedHit] = []
        for h in bm25_hits:
            meta = h.metadata
            metadata = dict(meta or {})
            if int(metadata.get("level", 2)) not in (0, 1, 2) or (l2_only and int(metadata.get("level", 2)) != 2):
                continue
            if self.config.hybrid_enabled:
                if metadata.get("account_id") != ctx.account_id:
                    logger.warning("Discarded lexical result outside account scope")
                    continue
                allowed_spaces = filters.get("owner_space")
                if allowed_spaces:
                    allowed = (
                        {str(value) for value in allowed_spaces}
                        if isinstance(allowed_spaces, (list, tuple, set, frozenset))
                        else {str(allowed_spaces)}
                    )
                    if str(metadata.get("owner_space", "")) not in allowed:
                        logger.warning("Discarded lexical result outside owner scope")
                        continue
            metadata["_bm25_raw_score"] = h.score
            hits.append(SeedHit(
                uri=meta.get("uri", ""),
                score=0.0,  # score set by _fuse_results
                level=int(meta.get("level", 2)),
                parent_uri=meta.get("parent_uri"),
                context_type=meta.get("context_type", ""),
                category=meta.get("category", ""),
                owner_space=meta.get("owner_space", ""),
                abstract=meta.get("abstract", ""),
                has_overview=bool(meta.get("has_overview")),
                has_content=bool(meta.get("has_content")),
                active_count=int(meta.get("active_count", 0)),
                updated_at=meta.get("updated_at"),
                metadata=metadata,
            ))
        return hits

    @staticmethod
    def _hybrid_owner_spaces(value: str | list[str] | None) -> list[str]:
        if not value or is_inaccessible_owner_space(value):
            return []
        return list(value) if isinstance(value, list) else [str(value)]

    @staticmethod
    def _fuse_results(
        vector_hits: list[SeedHit],
        bm25_hits: list[SeedHit],
        alpha: float = 0.7,
        saturation_k: float = 5.0,
    ) -> list[SeedHit]:
        """Vector-Anchored Fusion: combine vector and BM25 results.

        Formula:
            sat_bm25 = raw_bm25 / (raw_bm25 + saturation_k)
            final_score = alpha * vec_score + (1 - alpha) * sat_bm25

        Args:
            vector_hits: Results from vector search (score = cosine similarity)
            bm25_hits: Results from BM25 search (score = raw BM25 score)
            alpha: Weight for vector score (default 0.7 = 70% vector)
            saturation_k: BM25 saturation constant (default 5.0)
        """
        # Fuse matching nodes or units within the same layer.
        fused: dict[tuple[str, str, int], SeedHit] = {}
        vec_scores: dict[tuple[str, str, int], float] = {}
        bm25_scores: dict[tuple[str, str, int], float] = {}

        for hit in vector_hits:
            key = (*memory_identity(hit.uri, hit.metadata), hit.level)
            fused[key] = hit
            vec_scores[key] = hit.score

        for hit in bm25_hits:
            key = (*memory_identity(hit.uri, hit.metadata), hit.level)
            bm25_scores[key] = hit.metadata.get("_bm25_raw_score", 0.0)
            if key not in fused:
                fused[key] = hit

        if not fused:
            return []

        # Compute floor defaults (minimum score from each path)
        min_vec = min(vec_scores.values()) if vec_scores else 0.0
        min_bm25_sat = min(
            s / (s + saturation_k) for s in bm25_scores.values()
        ) if bm25_scores else 0.0

        # Compute fused scores
        results: list[SeedHit] = []
        for uri, hit in fused.items():
            vec_s = vec_scores.get(uri, min_vec)
            raw_bm25 = bm25_scores.get(uri, 0.0)
            sat_bm25 = raw_bm25 / (raw_bm25 + saturation_k) if raw_bm25 > 0 else min_bm25_sat
            fused_score = alpha * vec_s + (1 - alpha) * sat_bm25

            results.append(SeedHit(
                uri=hit.uri,
                score=fused_score,
                level=hit.level,
                parent_uri=hit.parent_uri,
                context_type=hit.context_type,
                category=hit.category,
                owner_space=hit.owner_space,
                abstract=hit.abstract,
                has_overview=hit.has_overview,
                has_content=hit.has_content,
                active_count=hit.active_count,
                updated_at=hit.updated_at,
                metadata=hit.metadata,
            ))

        results.sort(key=lambda h: h.score, reverse=True)
        return results

    @staticmethod
    def _weighted_rrf(
        vector_hits: list[SeedHit],
        lexical_hits: list[SeedHit],
        *,
        semantic_weight: float,
        lexical_weight: float,
        rrf_k: float,
    ) -> list[SeedHit]:
        """Fuse heterogeneous result rankings with weighted reciprocal rank."""
        if rrf_k <= 0:
            raise ValueError("rrf_k must be positive")
        hits: dict[tuple[str, str, int], SeedHit] = {}
        scores: dict[tuple[str, str, int], float] = {}
        ranks: dict[tuple[str, str, int], dict[str, int]] = {}
        for path, path_hits, weight in (
            ("semantic", vector_hits, semantic_weight),
            ("lexical", lexical_hits, lexical_weight),
        ):
            if weight <= 0:
                continue
            seen: set[tuple[str, str, int]] = set()
            for rank, hit in enumerate(path_hits, start=1):
                key = (*memory_identity(hit.uri, hit.metadata), hit.level)
                if not hit.uri or key in seen:
                    continue
                seen.add(key)
                hits.setdefault(key, hit)
                scores[key] = scores.get(key, 0.0) + weight / (rrf_k + rank)
                ranks.setdefault(key, {})[path] = rank

        max_score = (semantic_weight + lexical_weight) / (rrf_k + 1.0)
        results: list[SeedHit] = []
        for key, raw_score in scores.items():
            hit = hits[key]
            metadata = dict(hit.metadata or {})
            metadata["_fusion_strategy"] = "weighted_rrf"
            metadata["_retrieval_ranks"] = ranks[key]
            results.append(SeedHit(
                uri=hit.uri,
                score=raw_score / max_score if max_score > 0 else 0.0,
                level=hit.level,
                parent_uri=hit.parent_uri,
                context_type=getattr(hit, "context_type", metadata.get("context_type", "")),
                category=hit.category,
                owner_space=hit.owner_space,
                abstract=hit.abstract,
                has_overview=hit.has_overview,
                has_content=hit.has_content,
                active_count=hit.active_count,
                updated_at=hit.updated_at,
                metadata=metadata,
            ))
        results.sort(key=lambda hit: hit.score, reverse=True)
        return results

    @staticmethod
    def _merge_starting_points(
        root_uris: list[str],
        global_results: list[SeedHit],
    ) -> tuple[list[SeedHit], list[SeedHit]]:
        initial_candidates: list[SeedHit] = []
        points: list[SeedHit] = []
        seen: set[str] = set()

        for hit in global_results:
            if hit.level == 2:
                initial_candidates.append(hit)
            else:
                if hit.uri not in seen:
                    points.append(hit)
                    seen.add(hit.uri)

        for uri in root_uris:
            if uri not in seen:
                points.append(SeedHit(uri=uri, score=0.0, level=0))
                seen.add(uri)

        return points, initial_candidates
