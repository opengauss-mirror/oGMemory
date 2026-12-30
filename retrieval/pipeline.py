# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Retrieval pipeline orchestrator.

Runs 4 stages sequentially — errors are propagated, not silently degraded:
  Stage 1  QueryPlanner        — classify query into TypedQuery[]
  Stage 2  SeedRetriever       — mixed-level search, or direct L2 search
  Stage 3  HierarchicalSearcher — expand to L2 leaves, or select direct L2 hits
  Optional SceneRetrievalStage — supplement and rank scoped memory evidence
  Stage 4  ResultRanker     — keep only L2, sort, top-k -> RetrievedBlock[]

Returns a pure structured SearchMemoryResult.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass, replace
from threading import Event

from core.errors import (
    AccessDeniedError,
    EmbeddingError,
    NodeBrokenError,
    NodeNotFoundError,
    OperationDeadlineExceededError,
    RetrievalError,
    RetrievalSearchError,
)
from core.models import (
    LeafHit,
    RequestContext,
    RetrievalConfig,
    RetrievedBlock,
    RetrieverMode,
    SearchMemoryResult,
    SeedHit,
    SeedResult,
    TypedQuery,
)
from core.operation_deadline import check_deadline
from core.uri_parser import strip_l2_suffix
from core.vector_math import cosine_similarity
from retrieval.candidate_pool import candidate_top_k
from retrieval.context_reader import ContextReader
from retrieval.current_fact_ranking import lexical_ranking
from retrieval.edge_retrieval_contract import (
    GraphExpansionOutcome,
    RetrievalOrigin,
    graph_snapshot_matches,
    matches_context_type,
)
from retrieval.embedding import embed_texts_with_deadline
from retrieval.graph_retriever import GraphRetrievalReport, OneHopRetriever
from retrieval.hierarchical_searcher import ExpandWorkItem, HierarchicalSearcher
from retrieval.hotness import blend_hotness
from retrieval.identity import memory_identity, memory_unit_key
from retrieval.owner_scope import is_inaccessible_owner_space
from retrieval.query_planner import QueryPlanner, sanitize_query
from retrieval.result_ranker import ResultRanker, _vec_to_leaf, merge_memory_hits
from retrieval.scene_stage import SceneRetrievalStage
from retrieval.seed_retriever import RetrievalConfigError, SeedRetriever, PreparedSeedSearch
from retrieval.trace import RetrievalTrace, TraceTimer, search_phase
from retrieval.visibility import visible_before_deadline
from scene.retrieval import SceneRanker, SceneSearchSource, select_scene_evidence

logger = logging.getLogger(__name__)
_SEED_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="retrieval-seed")


@dataclass
class SeedWorkItem:
    query: TypedQuery
    prepared_filters: PreparedSeedSearch | None
    accessible: bool
    trace: RetrievalTrace


def submit_joined_read(pool, futures, fn, *args, **kwargs):
    """Release a queued read only after its future is tracked by the caller."""
    gate = Event()
    allowed = False

    def gated():
        gate.wait()
        if allowed:
            return fn(*args, **kwargs)

    try:
        futures.append(pool.submit(copy_context().run, gated))
        allowed = True
    finally:
        gate.set()


def _supports_batch_expand(searcher: HierarchicalSearcher) -> bool:
    return (
        getattr(type(searcher), "expand", None) is HierarchicalSearcher.expand
        and "expand" not in vars(searcher)
        and callable(getattr(searcher, "prefetch", None))
        and callable(getattr(searcher, "expand_item", None))
    )


class RetrievalPipeline:
    def __init__(
        self,
        planner: QueryPlanner,
        seed_retriever: SeedRetriever,
        hierarchical_searcher: HierarchicalSearcher | None,
        assembly: ResultRanker,
        config: RetrievalConfig | None = None,
        context_reader=None,
        access_tracker=None,
        scene_ranker: SceneRanker | None = None,
        scene_source: SceneSearchSource | None = None,
        scene_enabled: bool = True,
        graph_retriever=None,
        graph_supplement=None,
        bind_joined_read=None,
    ) -> None:
        self.planner = planner
        self.seed_retriever = seed_retriever
        self.hierarchical_searcher = hierarchical_searcher
        self.assembly = assembly
        self.cfg = config or RetrievalConfig()
        self._context_reader = context_reader
        self._access_tracker = access_tracker
        self._scene_enabled = scene_enabled
        self._scene_stage = (
            SceneRetrievalStage(scene_source, scene_ranker)
            if scene_source is not None and scene_ranker is not None else None
        )
        self._graph_retriever = graph_retriever
        self._graph_supplement = graph_supplement
        self._bind_joined_read = bind_joined_read

    def run(
        self,
        query: str,
        ctx: RequestContext,
        *,
        top_k: int | None = None,
        categories: list[str] | None = None,
        target_uri: str | None = None,
        session_archive: dict | None = None,
        hints: dict | None = None,
        rank_by_score: bool = False,
        score_threshold: float | None = None,
        mode: str = RetrieverMode.QUICK,
        fill_content_for_top_k: int = 0,
        context_type: str | None = None,
        resource_type: str | None = None,
        memory_directories: list[str] | None = None,
        collect_graph_supplement: bool = False,
        use_scene: bool | None = None,
        final_top_k: int | None = None,
        query_vector: list[float] | None = None,
    ) -> SearchMemoryResult:
        if use_scene is not None and not isinstance(use_scene, bool):
            raise ValueError("use_scene must be boolean")
        scene_enabled = self._scene_enabled if use_scene is None else use_scene
        t0 = time.monotonic()
        observe = getattr(self.cfg, "feedback_observation_enabled", False) is True
        trace = RetrievalTrace(feedback={} if observe else None)

        # Stage 1
        check_deadline()
        typed_queries = self._run_planner(
            query, ctx, trace,
            top_k=top_k, categories=categories,
            hints=hints, session_archive=session_archive,
            context_type=context_type,
            resource_type=resource_type,
        )

        # Stage 2
        for tq in typed_queries:
            tq.memory_directories = memory_directories
        all_seed_results = self._run_seeds(
            typed_queries, ctx, trace, mode=mode,
            query_vectors={sanitize_query(query): query_vector} if query_vector is not None else {},
        )
        level_counts: dict[str, int] = {"L0": 0, "L1": 0, "L2": 0}
        for sr in all_seed_results:
            for h in sr.starting_points:
                level_counts[f"L{h.level}"] = level_counts.get(f"L{h.level}", 0) + 1
            for h in sr.initial_candidates:
                level_counts[f"L{h.level}"] = level_counts.get(f"L{h.level}", 0) + 1
        trace.level_histogram = level_counts

        # Stage 3
        all_leaf_hits: list[LeafHit] = []
        query_results = []
        dreaming = isinstance(self._context_reader, ContextReader) and self._context_reader.uses_dreaming
        scene_stage = (self._scene_stage.bind(ctx, typed_queries, trace)
                       if scene_enabled and self._scene_stage else None)
        items = []
        for tq, sr in zip(typed_queries, all_seed_results, strict=True):
            limit = candidate_top_k(self.cfg, tq.top_k, fallback_top_k=tq.top_k)
            if getattr(self._context_reader, "uses_dreaming", False) is True:
                limit = max(limit, self.cfg.global_search_topk)
            items.append(ExpandWorkItem(tq, sr, limit, mode, score_threshold))
        searcher = self.hierarchical_searcher
        use_batch_expand = False
        if self.cfg.expand_hierarchy and len(items) > 1 and searcher is not None:
            use_batch_expand = _supports_batch_expand(searcher)
            if use_batch_expand:
                with search_phase("hierarchical"):
                    searcher.prefetch(items, ctx)
        for item in items:
            check_deadline()
            tq, sr = item.typed_query, item.seed_result
            reserve = None
            leaves = self._run_expand(item, ctx, trace, use_batch_expand)
            if scene_stage is not None:
                check_deadline()
                is_visible = getattr(self._context_reader, "is_visible", None)
                if callable(is_visible):
                    leaves = [hit for hit in leaves if visible_before_deadline(is_visible, hit.uri, ctx)]
                    check_deadline()
                candidates = scene_stage.apply(leaves, tq, sr.query_vector, ctx, trace)
                leaves, reserve = candidates.hits, candidates.direct_evidence_reserve
            seed = sr if self.cfg.expand_hierarchy and not dreaming else None
            query_results.append((tq, leaves, seed, reserve))
            all_leaf_hits.extend(leaves)

        if self.cfg.enable_graph_expansion and categories != ["session_summary"]:
            check_deadline()
            memory_queries = [(tq, leaves, seed)
                              for (tq, leaves, _, _), seed in zip(query_results, all_seed_results)
                              if str(tq.context_type).upper() == "MEMORY"]
            if memory_queries:
                memory_hits = [hit for _, leaves, _ in memory_queries for hit in leaves]
                graph_categories = set(categories) if categories else None
                if graph_categories is None and all(tq.categories for tq, _, _ in memory_queries):
                    graph_categories = {category for tq, _, _ in memory_queries for category in tq.categories}
                vector = next((seed.query_vector for tq, _, seed in memory_queries
                               if tq.text == query and seed.query_vector), None)
                expanded_memory = memory_hits
                if self._graph_retriever:
                    expanded_memory = self._expand_by_graph(
                        query, memory_hits, ctx, trace, query_vector=vector, categories=graph_categories,
                        memory_directories=memory_directories, context_type="MEMORY",
                    )
                    all_leaf_hits.extend(expanded_memory[len(memory_hits):])
                if collect_graph_supplement and self.cfg.graph_supplement_enabled and self._graph_supplement:
                    try:
                        with search_phase("graph_supplement"):
                            trace.graph_expansion["two_hop_supplement"] = self._graph_supplement.select(
                                query, memory_hits, expanded_memory, ctx, query_vector=vector, context_type="MEMORY",
                                **({"observe": True} if observe else {}),
                                **({"categories": graph_categories} if graph_categories is not None else {}),
                                **({"memory_directories": memory_directories} if memory_directories is not None else {}),
                            )
                    except Exception as exc:
                        logger.warning("Graph supplement failed; preserving baseline: %s", exc)
                        trace.graph_expansion["two_hop_supplement_error"] = type(exc).__name__

        # Stage 4
        # Direct mode must not reintroduce candidates rejected by its threshold.
        merged_seed = self._merge_seeds(all_seed_results) if self.cfg.expand_hierarchy and not dreaming else None
        check_deadline()
        blocks = self._run_assembly(
            typed_queries, all_leaf_hits, merged_seed, trace, ctx,
            fill_content_for_top_k=fill_content_for_top_k,
            query_results=query_results if scene_stage is not None else None,
            final_top_k=final_top_k,
            **({"rank_by_score": True} if rank_by_score else {}),
        )

        # Deterministic hits can contain stale index abstracts during source cleanup.
        # Hydrate only marked new cards; legacy result paths remain unchanged.
        verified_blocks = []
        for block in blocks:
            if (block.metadata.get("extraction_method") == "deterministic" or block.metadata.get("deterministic")
                    or block.metadata.get("evidence_derived")
                    or "/memories/" in block.uri and (block.metadata.get("node_type") == "directory" or block.uri.endswith("/"))):
                if self._context_reader is None:
                    continue
                check_deadline()
                try:
                    current = self._context_reader.read_authorized(block.uri, ctx)
                except (NodeNotFoundError, AccessDeniedError):
                    continue
                retrieval_metadata = {
                    key: value
                    for key, value in block.metadata.items()
                    if key in {"retrieval_origin", "scene_expanded"} or key.startswith("graph_")
                }
                if not graph_snapshot_matches(
                    current, retrieval_metadata, ctx, self._context_reader.read_authorized, diagnostics=trace.feedback
                ):
                    continue
                block.abstract, block.overview = current.abstract, current.overview
                block.content_excerpt = current.content_excerpt
                block.metadata = {**current.metadata, **retrieval_metadata}
            verified_blocks.append(block)
        blocks = verified_blocks
        trace.total_ms = (time.monotonic() - t0) * 1000

        # Track access hits
        if self._access_tracker is not None:
            hit_uris = [b.uri for b in blocks if hasattr(b, 'uri')]
            self._access_tracker.record_hits(hit_uris, ctx)

        result = SearchMemoryResult(
            request_id=trace.request_id,
            query=query,
            typed_queries=typed_queries,
            hits=blocks,
            trace=trace,
            partial=any(seed.lexical_warming for seed in all_seed_results),
        )
        # Debug traces may be dropped before the caller records delivery.
        if trace.feedback:
            result._feedback_denied = trace.feedback.get("access_denied", 0)
        return result

    def _graph_blocks(self, uris, ctx):
        reader = self._context_reader
        if uris and getattr(reader, "supports_batch_read", False) is True:
            try:
                return reader.read_authorized_many(uris, ctx)
            except Exception as exc:
                logger.debug("Using individual graph reads (%s)", type(exc).__name__)
        return None

    def _expand_by_graph(
        self,
        query: str,
        candidates: list[LeafHit],
        ctx: RequestContext,
        trace: RetrievalTrace,
        *,
        query_vector: list[float] | None = None,
        categories: set[str] | None = None,
        memory_directories: list[str] | None = None,
        context_type: str | None = None,
    ) -> list[LeafHit]:
        """Expand candidates via the configured graph retriever (serial).

        Runs after hierarchical expansion: the top-K candidates are used as
        seeds, the retriever returns ``GraphHit[]`` (seeds + neighbors with
        inherited scores), and non-seed hits are converted to ``LeafHit`` and
        appended. The injected OneHopRetriever uses the existing relation reader.

        Returns the original candidates plus the graph-expanded neighbors.
        """
        if not candidates:
            return candidates

        with TraceTimer("graph_expansion") as st:
            st.input_count = len(candidates)

            # Take top-k seed nodes for expansion
            seeds = candidates[: self.cfg.graph_expand_top_k]
            if type(self._graph_retriever) is OneHopRetriever:
                # Index deletion is asynchronous and archiving need not change
                # the node revision. Canonical hydration must gate anchors too.
                visible_seeds = []
                seed_uris = [strip_l2_suffix(seed.uri) for seed in seeds]
                anchors = self._graph_blocks(seed_uris, ctx)
                for seed, uri in zip(seeds, seed_uris, strict=True):
                    try:
                        block = anchors[uri] if anchors is not None else self._context_reader.read_authorized(uri, ctx)
                        if not matches_context_type(block, context_type):
                            continue
                    except Exception:
                        continue  # fail closed; preserve ordinary assembly
                    visible_seeds.append(seed)
                seeds = visible_seeds
            seed_hits = [
                SeedHit(
                    uri=c.uri,
                    score=c.score,
                    level=c.level,
                    category=c.category,
                    abstract=c.abstract,
                )
                for c in seeds
            ]

            try:
                search_method = getattr(
                    self._graph_retriever,
                    "search_with_report",
                    self._graph_retriever.search,
                )
                # Only the native retriever opts into this additive contract.
                # Third-party retrievers keep their existing signatures.
                extra = {}
                if type(self._graph_retriever) is OneHopRetriever and categories is not None:
                    extra["categories"] = categories
                if (type(self._graph_retriever) is OneHopRetriever
                        and self._graph_retriever._embedder is self.seed_retriever.embedder):
                    extra["query_vector"] = query_vector
                if self._bind_joined_read:
                    search_method = self._bind_joined_read(search_method)
                search_result = self._run_async(
                    search_method(
                        query=query,
                        ctx=ctx,
                        seed_hits=seed_hits,
                        top_k=self.cfg.graph_expand_limit * max(1, len(seeds)),
                        **extra,
                    )
                )
                if (
                    isinstance(search_result, tuple)
                    and len(search_result) == 2
                    and isinstance(search_result[1], GraphRetrievalReport)
                ):
                    graph_hits, report = search_result
                else:
                    graph_hits = search_result
                    report = GraphRetrievalReport(
                        outcome=(
                            GraphExpansionOutcome.ADDED_NEIGHBORS
                            if any(hit.hop_distance > 0 for hit in graph_hits)
                            else GraphExpansionOutcome.NO_EDGES
                        ),
                        anchor_count=len(seeds),
                        graph_added_node_count=sum(hit.hop_distance > 0 for hit in graph_hits),
                    )
            except Exception as exc:
                logger.debug("[graph_expansion] search failed: %s", exc)
                st.output_count = len(candidates)
                report = GraphRetrievalReport(
                    outcome=GraphExpansionOutcome.GRAPH_FAILURE,
                    anchor_count=len(seeds),
                    graph_lookup_failure_count=1,
                )
                st.metrics = report.to_dict()
                trace.graph_expansion = dict(st.metrics)
                trace.add_stage(st)
                return candidates

            # Normalise URIs before dedup: vector hits carry /content.md,
            # graph neighbour URIs do not — without stripping, a node that
            # is both a seed and a neighbour would appear twice.
            read_stats = trace.feedback
            candidate_uris = {strip_l2_suffix(c.uri) for c in candidates}
            expanded_hits: list[LeafHit] = []
            pending = []
            endpoints: list[str] = []
            for hit in graph_hits:
                norm = strip_l2_suffix(hit.uri)
                receipt = {}
                if norm not in candidate_uris:
                    if type(self._graph_retriever) is OneHopRetriever:
                        bindings = {
                            strip_l2_suffix(hit.anchor_uri): hit.source_revision,
                            norm: hit.target_revision,
                        }
                        receipt = dict(graph_revision_bindings=bindings, graph_context_type=context_type)
                        endpoints.extend(bindings)
                    else:
                        endpoints.append(hit.uri)
                pending.append((hit, norm, receipt))
            snapshot = self._graph_blocks(list(dict.fromkeys(endpoints)), ctx)

            def read_endpoint(uri, ctx):
                return snapshot[uri] if snapshot is not None else self._context_reader.read_authorized(uri, ctx)

            for hit, norm, receipt in pending:
                if norm in candidate_uris:
                    if hit.hop_distance > 0:
                        report.deduplicated_target_count += 1
                    continue
                # Traversal output is only a candidate reference. Hydrate it
                # through the same ACL-aware ContextFS path used by explicit
                # reads before it can enter prompt assembly.
                if self._context_reader is None:
                    report.hydration_rejection_count += 1
                    continue
                try:
                    hydrated = read_endpoint(norm if receipt else hit.uri, ctx)
                except Exception as exc:
                    if read_stats is not None and isinstance(exc, (AccessDeniedError, PermissionError)):
                        read_stats["access_denied"] = read_stats.get("access_denied", 0) + 1
                    logger.debug("[graph_expansion] hydration rejected %s: %s", hit.uri, exc)
                    report.hydration_rejection_count += 1
                    continue
                if not matches_context_type(hydrated, context_type):
                    report.hydration_rejection_count += 1
                    continue
                if receipt and not graph_snapshot_matches(hydrated, receipt, ctx, read_endpoint,
                                                          diagnostics=read_stats):
                    report.hydration_rejection_count += 1
                    continue
                if categories is not None and hydrated.category not in categories:
                    report.hydration_rejection_count += 1
                    continue
                from core.memory_names import memory_directory
                if memory_directories is not None and memory_directory(hydrated.uri) not in memory_directories:
                    report.hydration_rejection_count += 1
                    continue
                candidate_uris.add(norm)
                expanded_hits.append(
                    LeafHit(
                        uri=hydrated.uri,
                        score=hit.score,
                        level=2,  # Graph-expanded nodes are treated as L2
                        category=hydrated.category,
                        owner_space=hydrated.owner_space,
                        abstract="",
                        has_overview=bool(hydrated.overview),
                        has_content=bool(hydrated.content_excerpt),
                        metadata={
                            **dict(hydrated.metadata or {}),
                            **receipt,
                            "context_type": hydrated.context_type,
                            "retrieval_origin": RetrievalOrigin.GRAPH_NEIGHBOR.value,
                            "graph_anchor_uri": hit.anchor_uri,
                            "graph_target_uri": hit.uri,
                            "graph_relation": (
                                hit.relation_types[0] if hit.relation_types else None
                            ),
                            "graph_edge_similarity": hit.edge_similarity,
                            "graph_edge_weight": hit.edge_weight,
                            "graph_score": hit.score,
                            "graph_hop_distance": hit.hop_distance,
                            "graph_explanation": hit.explanation,
                        },
                        overview=hydrated.overview,
                        content_excerpt=hydrated.content_excerpt,
                    )
                )

            st.output_count = len(candidates) + len(expanded_hits)
            report.graph_added_node_count = len(expanded_hits)
            if report.hydration_rejection_count and not expanded_hits:
                report.outcome = GraphExpansionOutcome.HYDRATION_REJECTION
            st.metrics = report.to_dict()
            trace.graph_expansion = dict(st.metrics)
        trace.add_stage(st)

        return candidates + expanded_hits

    @staticmethod
    def _run_async(coro):
        """Drive an async coroutine from sync context.

        The retrieval pipeline is synchronous, but graph retrievers expose an
        async ``search``. We run the coroutine in a throwaway event loop, or
        in a worker thread if a loop is already running on this thread.
        """
        try:
            asyncio.get_running_loop()
            in_running_loop = True
        except RuntimeError:
            in_running_loop = False

        if not in_running_loop:
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(coro)
            finally:
                loop.close()

        # Running loop on this thread — execute in a worker thread.
        from fs.sql_adapter.session_mutation import copy_worker_context

        with ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(copy_worker_context().run, asyncio.run, coro).result()

    # -- Stage runners with degradation ------------------------------------

    def _run_planner(
        self,
        query,
        ctx,
        trace,
        *,
        top_k,
        categories,
        hints,
        session_archive,
        context_type,
        resource_type,
    ) -> list[TypedQuery]:
        with TraceTimer("planner") as st:
            st.input_count = 1
            try:
                queries = self.planner.plan(
                    query, ctx,
                    session_archive=session_archive,
                    hints=hints,
                    categories=categories,
                    top_k=top_k,
                    context_type=context_type,
                    resource_type=resource_type,
                )
            except RetrievalError:
                raise
            except Exception as exc:
                logger.error("[planner] failed: %s", exc, exc_info=True)
                raise
            st.output_count = len(queries)
        trace.add_stage(st)
        return queries

    def _run_seeds(self, queries, ctx, trace, *, mode, query_vectors):
        from fs.sql_adapter.session_mutation import active_session_guard

        embed_query = getattr(self.seed_retriever, "embed_query", None)
        prepare = getattr(type(self.seed_retriever), "_prepare_seed_filters", None)
        parallel = len(queries) >= 2 and callable(embed_query) and active_session_guard() is None
        items = []
        for tq in queries:
            prepared_filters = prepare(self.seed_retriever, tq, ctx) if callable(prepare) else None
            owner_space = prepared_filters.filters.get("owner_space") if prepared_filters is not None else None
            items.append(SeedWorkItem(
                query=tq,
                prepared_filters=prepared_filters,
                accessible=not is_inaccessible_owner_space(owner_space),
                trace=RetrievalTrace(request_id=trace.request_id) if parallel else trace,
            ))

        if not parallel:
            results = []
            for item in items:
                text = item.query.text
                result = self._run_seed(
                    item.query, ctx, item.trace, mode=mode, query_vector=query_vectors.get(text),
                    prepared_filters=item.prepared_filters,
                )
                if item.accessible and (result.query_vector or text not in query_vectors):
                    query_vectors[text] = result.query_vector
                results.append(result)
            return results

        with TraceTimer("query_embedding") as st:
            for item in items:
                text = item.query.text
                if item.accessible and text not in query_vectors:
                    query_vectors[text] = embed_query(text)
                    st.input_count += 1
            st.output_count = st.input_count
        trace.add_stage(st)
        if (type(self.seed_retriever) is SeedRetriever
                and all(item.accessible and item.query.text == items[0].query.text for item in items)):
            self.seed_retriever.batch_vector_hits(
                [item.prepared_filters for item in items], query_vectors[items[0].query.text],
            )
        run_seed = self._bind_joined_read(self._run_seed) if self._bind_joined_read else self._run_seed
        futures = []
        try:
            for item in items:
                submit_joined_read(
                    _SEED_POOL, futures, run_seed, item.query, ctx, item.trace,
                    mode=mode, query_vector=query_vectors[item.query.text] if item.accessible else [],
                    prepared_filters=item.prepared_filters,
                )
            results = [future.result() for future in futures]
        finally:
            if futures:
                wait(futures)
        for item in items:
            for stage in item.trace.stages:
                trace.add_stage(stage)
        return results

    def _run_seed(self, tq, ctx, trace, *, mode, query_vector=None, prepared_filters=None) -> SeedResult:
        with TraceTimer("seed_retrieval") as st:
            st.input_count = 1
            try:
                options = {"query_vector": query_vector} if query_vector is not None else {}
                search_prepared = getattr(type(self.seed_retriever), "_search_prepared", None)
                if prepared_filters is not None and callable(search_prepared):
                    result = search_prepared(self.seed_retriever, prepared_filters, tq, ctx, mode=mode, **options)
                else:
                    result = self.seed_retriever.search(tq, ctx, mode=mode, **options)
            except (OperationDeadlineExceededError, RetrievalConfigError, RetrievalSearchError):
                # Explicitly surfaced retrieval failures are distinct from
                # a successful search with no matching memories.
                raise
            except Exception as exc:
                # Do not re-raise: during embedder/vector-index outages
                # every turn would otherwise fail. Fall back to a seed
                # rooted at the typed query's root URIs (score 0.0) so
                # hierarchical expansion / fallback L2 still has
                # something to walk and the search run continues.
                logger.error(
                    "[seed_retrieval] failed: %s — degrading to "
                    "root-URI-only seed", exc, exc_info=True,
                )
                root_uris = SeedRetriever._get_root_uris(
                    getattr(tq, "context_type", None), ctx,
                )
                result = SeedResult(
                    starting_points=[
                        SeedHit(uri=uri, score=0.0)
                        for uri in root_uris
                    ],
                    initial_candidates=[],
                    query_vector=[],
                    root_uris=root_uris,
                )
            st.output_count = len(result.starting_points) + len(result.initial_candidates)
            if result.lexical_warming:
                st.warnings.append("agfs_lexical_warming")
        trace.add_stage(st)
        return result

    def _run_expand(self, item: ExpandWorkItem, ctx, trace, use_batch_expand: bool) -> list[LeafHit]:
        tq, sr, limit = item.typed_query, item.seed_result, item.limit
        score_threshold = item.score_threshold
        threshold = self.cfg.default_score_threshold if score_threshold is None else score_threshold
        if not self.cfg.expand_hierarchy:
            with TraceTimer("direct_retrieval") as st:
                st.input_count = len(sr.initial_candidates)
                hits = [hit for hit in self._fallback_l2_from_seed(sr) if hit.score > threshold]
                # Use the existing candidate pool before local semantic heat.
                hits.sort(key=lambda hit: hit.score, reverse=True)
                hits = hits[:limit]
                if sr.query_vector:
                    for hit in hits:
                        hit.score = blend_hotness(hit.score, hit.active_count, hit.updated_at, self.cfg)
                    hits.sort(key=lambda hit: hit.score, reverse=True)
                hits = self._refresh_projection_scores(hits, sr.query_vector, ctx, threshold,
                                                       query=tq.text, blend=bool(sr.query_vector))
                st.output_count = len(hits)
            trace.add_stage(st)
            return hits

        if not sr.starting_points and not sr.initial_candidates:
            return []

        has_dirs = any(v.level < 2 for v in sr.starting_points)

        # Review item 7: hierarchical expansion ranks children by cosine
        # similarity against sr.query_vector — with an empty vector (embed
        # degradation, root-URI-only fallback seed) search_children would
        # build SQL against []::vector, which pgvector cannot execute (and
        # the expand error path re-raises, failing the whole turn). Skip
        # the semantic traversal and keep whatever L2 hits the seed has.
        has_dirs = has_dirs and bool(sr.query_vector)

        if has_dirs and self.hierarchical_searcher:
            with TraceTimer("hierarchical") as st:
                st.input_count = len(sr.starting_points) + len(sr.initial_candidates)
                try:
                    if use_batch_expand and item.has_prefetch_state:
                        leaves = self.hierarchical_searcher.expand_item(item, ctx)
                    else:
                        leaves = self.hierarchical_searcher.expand(
                            tq, sr, ctx, limit=limit, mode=item.mode, score_threshold=score_threshold,
                        )
                    leaves = self._refresh_projection_scores(leaves, sr.query_vector, ctx, threshold, query=tq.text, blend=True)
                except Exception as exc:
                    logger.error("[hierarchical] expand failed: %s", exc, exc_info=True)
                    raise
                st.output_count = len(leaves)
            trace.add_stage(st)
            return leaves

        return self._refresh_projection_scores(self._fallback_l2_from_seed(sr), sr.query_vector, ctx, threshold, query=tq.text)

    def _refresh_projection_scores(self, hits, query_vector, ctx, threshold, *, query, blend=False):
        """Score current fact projections with the query's existing vector."""
        reader = self._context_reader
        hybrid = self.cfg.hybrid_enabled
        if ((not query_vector and not hybrid) or ctx is None
                or not isinstance(reader, ContextReader) or not reader.uses_dreaming):
            return hits
        with search_phase("projection"):
            return self._score_projections(hits, query_vector, ctx, threshold, query, blend)

    def _score_projections(self, hits, query_vector, ctx, threshold, query, blend):
        reader = self._context_reader
        hybrid = self.cfg.hybrid_enabled
        projected, unavailable, bodies = [], set(), {}
        ordered = sorted(hits, key=lambda hit: bool(memory_unit_key(hit.metadata))) if hybrid else hits
        for hit in ordered:
            check_deadline()
            unit_key = memory_unit_key(hit.metadata)
            if (str(hit.metadata.get("context_type", "MEMORY")).upper() != "MEMORY"
                    or (unit_key and (not hybrid or not projected))):
                continue
            try:
                if unit_key:
                    current, changed = reader.read_authorized(hit.uri, ctx, unit_key=unit_key), False
                else:
                    current, changed = reader.ranking_projection(hit.uri, ctx)
            except (AccessDeniedError, PermissionError, NodeNotFoundError, NodeBrokenError, FileNotFoundError):
                unavailable.add(id(hit))
                continue
            except ValueError:
                if not unit_key:
                    raise
                unavailable.add(id(hit))
                continue
            hit.abstract, hit.overview = current.abstract, current.overview
            hit.metadata.update(current.metadata)
            bodies[id(hit)] = current
            if changed:
                projected.append((hit, current))
        check_deadline()
        visible = [hit for hit in hits if id(hit) not in unavailable]
        if projected:
            pool = [hit for hit in visible if id(hit) in bodies] if hybrid else [hit for hit, _ in projected]
            try:
                scored = []
                if query_vector and (not hybrid or self.cfg.semantic_weight > 0):
                    texts = [bodies[id(hit)].content_excerpt for hit in pool]
                    vectors = embed_texts_with_deadline(self.seed_retriever.embedder, texts)
                    scored = [(hit, cosine_similarity(query_vector, vector, strict_dimensions=True))
                              for hit, vector in zip(pool, vectors, strict=True)]
                if hybrid:
                    semantic = [replace(hit, score=score) for hit, score in sorted(
                        scored, key=lambda pair: pair[1], reverse=True) if score > 0]
                    lexical = lexical_ranking(query, pool, bodies) if self.cfg.lexical_weight > 0 else []
                    fused = self.seed_retriever._weighted_rrf(semantic, lexical,
                        semantic_weight=self.cfg.semantic_weight, lexical_weight=self.cfg.lexical_weight,
                        rrf_k=self.cfg.rrf_k)
                    visible = [hit for hit in visible if id(hit) not in bodies]
                    for seed in fused:
                        if seed.score > threshold:
                            seed.score = blend_hotness(seed.score, seed.active_count, seed.updated_at, self.cfg) if blend else seed.score
                            visible.append(_vec_to_leaf(seed))
                else:
                    for hit, score in scored:
                        if score <= threshold:
                            visible.remove(hit)
                        else:
                            hit.score = blend_hotness(score, hit.active_count, hit.updated_at, self.cfg) if blend else score
            except OperationDeadlineExceededError:
                raise
            except (EmbeddingError, TimeoutError, ConnectionError, sqlite3.Error) as exc:
                check_deadline()
                logger.warning("Current-content ranking unavailable (%s)", type(exc).__name__)
                pending = {id(hit) for hit, _ in projected}
                visible = [hit for hit in visible if id(hit) not in pending]
        visible.sort(key=lambda hit: hit.score, reverse=True)
        return visible

    def _run_assembly(
        self, typed_queries, leaf_hits, merged_seed, trace, ctx=None,
        fill_content_for_top_k=0, query_results=None,
        final_top_k=None, rank_by_score=False,
    ) -> list[RetrievedBlock]:
        with TraceTimer("assembly") as st:
            st.input_count = len(leaf_hits)
            all_blocks = []
            # Assembly may reread canonical content. Preserve the edge-bound
            # snapshot independently of metadata returned by that later read.
            graph_receipts = {strip_l2_suffix(hit.uri): {
                key: hit.metadata[key] for key in ("graph_revision_bindings", "graph_context_type")
                if key in hit.metadata}
                for hit in leaf_hits if "graph_revision_bindings" in hit.metadata}
            best_blocks = {}

            def rank_key(block):
                ranking_score = getattr(block, "ranking_score", None)
                score = getattr(block, "score", 0.0)
                return (ranking_score if not rank_by_score and ranking_score is not None else score, score)

            # Run assembly for each typed query (e.g., memory/skill/resource)
            # and deduplicate results by URI
            inputs = query_results if query_results is not None else [
                (tq, leaf_hits, merged_seed, None)
                for tq in (typed_queries or [TypedQuery(text="", context_type="", categories=[])])
            ]
            if query_results is None and type(self.assembly) is ResultRanker:
                inputs = list({(tq.text, tq.top_k): (tq, hits, seed, reserve)
                               for tq, hits, seed, reserve in inputs}.values())
            for tq, query_hits, query_seed, reserve in inputs:
                check_deadline()
                if query_results is not None and str(tq.context_type).upper() == "MEMORY":
                    # Scene candidates keep their per-query reserve. Graph
                    # additions still reach assembly without replacing them.
                    known = {memory_identity(h.uri, h.metadata) for h in query_hits}
                    query_hits = query_hits + [h for h in leaf_hits
                        if h.metadata.get("retrieval_origin") == "graph_neighbor"
                        and memory_identity(h.uri, h.metadata) not in known
                        and (not tq.categories or h.category in tq.categories)]
                try:
                    blocks = self.assembly.assemble(
                        tq, query_hits, query_seed, ctx=ctx,
                        fill_content_for_top_k=fill_content_for_top_k,
                        context_reader=self._context_reader,
                        **({"direct_evidence_reserve": reserve} if reserve is not None else {}),
                        **({"rank_by_score": True} if rank_by_score else {}),
                    )
                except Exception as exc:
                    logger.error("[assembly] assemble failed: %s", exc, exc_info=True)
                    raise

                for b in blocks:
                    uri = getattr(b, "uri", None) or getattr(b, "source_uri", None)
                    identity = memory_identity(uri, getattr(b, "metadata", None)) if uri else None
                    if identity:
                        previous = best_blocks.get(identity)
                        if previous is None or rank_key(b) > rank_key(previous):
                            best_blocks[identity] = b
                    else:
                        all_blocks.append(b)

            all_blocks.extend(best_blocks.values())

            final_limit = final_top_k if final_top_k is not None else max(
                (getattr(tq, "top_k", 0) for tq in typed_queries), default=0,
            )
            if final_limit > 0 and not rank_by_score:
                graph_blocks = [b for b in all_blocks if b.metadata.get("retrieval_origin") == "graph_neighbor"]
                all_blocks = [b for b in all_blocks if b.metadata.get("retrieval_origin") != "graph_neighbor"]
                all_blocks.sort(key=rank_key, reverse=True)
                reserve = next((reserve for _, _, _, reserve in inputs if reserve is not None), None)
                selected = select_scene_evidence(
                    all_blocks, final_limit, reserve,
                    lambda block: bool(block.metadata.get("scene_expanded")),
                )
                selected_ids = {id(block) for block in selected}
                all_blocks = [block for block in all_blocks if id(block) in selected_ids]
                all_blocks.extend(graph_blocks)

            verified = []
            for block in all_blocks:
                receipt = graph_receipts.get(strip_l2_suffix(block.uri))
                if receipt is not None:
                    check_deadline()
                    reader = getattr(self._context_reader, "read_authorized", None)
                    if not graph_snapshot_matches(block, receipt, ctx, reader, recheck_target=True,
                                                  diagnostics=trace.feedback):
                        trace.graph_expansion["final_snapshot_rejections"] = (
                            trace.graph_expansion.get("final_snapshot_rejections", 0) + 1)
                        continue
                    block.metadata.update(receipt)
                verified.append(block)
            all_blocks = merge_memory_hits(verified, final_limit) if rank_by_score and final_limit > 0 else verified
            st.output_count = len(all_blocks)
        trace.add_stage(st)
        return all_blocks

    # -- Helpers -----------------------------------------------------------

    @staticmethod
    def _fallback_l2_from_seed(sr: SeedResult) -> list[LeafHit]:
        """Extract L2 hits from seed result using the shared _vec_to_leaf utility."""
        out: list[LeafHit] = []
        for v in sr.initial_candidates:
            if v.level == 2:
                out.append(_vec_to_leaf(v))
        return out

    @staticmethod
    def _merge_seeds(seed_results: list[SeedResult]) -> SeedResult | None:
        if not seed_results:
            return None
        if len(seed_results) == 1:
            return seed_results[0]
        merged = SeedResult()
        seen_sp: set[str] = set()
        seen_ic: set[tuple[str, str]] = set()
        for sr in seed_results:
            for v in sr.starting_points:
                if v.uri not in seen_sp:
                    merged.starting_points.append(v)
                    seen_sp.add(v.uri)
            for v in sr.initial_candidates:
                identity = memory_identity(v.uri, v.metadata)
                if identity not in seen_ic:
                    merged.initial_candidates.append(v)
                    seen_ic.add(identity)
            if not merged.query_vector and sr.query_vector:
                merged.query_vector = sr.query_vector
            merged.root_uris.extend(sr.root_uris)
        return merged
