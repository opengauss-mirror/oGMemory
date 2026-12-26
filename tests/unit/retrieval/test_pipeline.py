"""Integration-level unit tests for retrieval.pipeline.RetrievalPipeline."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import core.operation_deadline as deadlines
from core.errors import OperationDeadlineExceededError
from core.models import (
    IndexRecord,
    LeafHit,
    RetrievalConfig,
    RetrievedBlock,
    SearchMemoryResult,
    SeedHit,
    SeedResult,
    TypedQuery,
)
from providers.embedder.mock_embedder import MockEmbedder
from providers.vector_index.in_memory_index import InMemoryVectorIndex
from retrieval.hierarchical_searcher import HierarchicalSearcher
from retrieval.pipeline import RetrievalPipeline
from retrieval.query_planner import QueryPlanner
from retrieval.result_ranker import ResultRanker
from retrieval.seed_retriever import SeedRetriever
from retrieval.trace import RetrievalTrace
from tests.unit.retrieval.conftest import make_ctx


def _build_pipeline(
    idx: InMemoryVectorIndex,
    emb: MockEmbedder,
    cfg: RetrievalConfig,
    *,
    with_expand: bool = True,
) -> RetrievalPipeline:
    planner = QueryPlanner(cfg)
    seed = SeedRetriever(idx, emb, cfg)
    expand = HierarchicalSearcher(idx, cfg) if with_expand else None
    assembly = ResultRanker(cfg)
    return RetrievalPipeline(planner, seed, expand, assembly, cfg)


def _seed_records(idx: InMemoryVectorIndex) -> None:
    records = [
        IndexRecord(
            id="a0", uri="ctx://acct-1/users/u1/memories", level=0,
            text="user memory root with profile and preferences",
            filters={"account_id": "acct-1", "owner_space": "user_u1"},
            metadata={"context_type": "MEMORY", "category": "profile"},
        ),
        IndexRecord(
            id="a1", uri="ctx://acct-1/users/u1/memories/profile", level=1,
            text="user profile overview with coding preferences",
            filters={"account_id": "acct-1", "owner_space": "user_u1"},
            metadata={"context_type": "MEMORY", "category": "profile", "parent_uri": "ctx://acct-1/users/u1/memories"},
        ),
        IndexRecord(
            id="a2", uri="ctx://acct-1/users/u1/memories/profile/detail", level=2,
            text="detailed user profile about coding habits and preference for Python",
            filters={"account_id": "acct-1", "owner_space": "user_u1"},
            metadata={"context_type": "MEMORY", "category": "profile", "parent_uri": "ctx://acct-1/users/u1/memories/profile"},
        ),
        IndexRecord(
            id="a3", uri="ctx://acct-1/users/u1/memories/entities/openai", level=2,
            text="OpenAI is a leading AI research company",
            filters={"account_id": "acct-1", "owner_space": "user_u1"},
            metadata={"context_type": "MEMORY", "category": "entities", "parent_uri": "ctx://acct-1/users/u1/memories/entities"},
        ),
    ]
    idx.upsert(records)


def test_pipeline_stops_after_seed_retrieval_exhausts_the_budget(monkeypatch):
    idx = InMemoryVectorIndex(dimension=8)
    pipeline = _build_pipeline(idx, MockEmbedder(dimension=8), RetrievalConfig())
    clock = [100.0]
    monkeypatch.setattr(deadlines, "monotonic", lambda: clock[0])

    def exhausted_seeds(queries, *args, **kwargs):
        clock[0] += 5.0
        return [SeedResult() for _ in queries]

    def expand(*args, **kwargs):
        pytest.fail("started hierarchical expansion after the deadline")

    monkeypatch.setattr(pipeline, "_run_seeds", exhausted_seeds)
    monkeypatch.setattr(pipeline, "_run_expand", expand)
    with deadlines.operation_deadline(5), pytest.raises(OperationDeadlineExceededError):
        pipeline.run("favorite color", make_ctx())


@pytest.mark.parametrize("batched", [False, True])
def test_hierarchical_search_stops_before_the_next_storage_call_at_deadline(monkeypatch, batched):
    clock = [100.0]
    monkeypatch.setattr(deadlines, "monotonic", lambda: clock[0])
    calls = []

    def search_children(*, parent_uri, **kwargs):
        calls.append(parent_uri)
        clock[0] += 5.0
        return []

    def search_vector_batch(vector, requests):
        calls.append("batch")
        clock[0] += 5.0
        return None  # An expired batch must not fall back to a scalar read.

    index = SimpleNamespace(search_children=search_children)
    if batched:
        index.search_vector_batch = search_vector_batch
    searcher = HierarchicalSearcher(index, RetrievalConfig())
    roots = ["ctx://acct-1/users/u1/memories", "ctx://acct-1/agents/a1/memories"]
    seeds = SeedResult(
        starting_points=[SeedHit(uri=uri, score=0.9) for uri in roots], query_vector=[0.5] * 8
    )
    query = TypedQuery(text="project", context_type="MEMORY", categories=[])
    with deadlines.operation_deadline(5), pytest.raises(OperationDeadlineExceededError):
        searcher.expand(query, seeds, make_ctx())

    assert len(calls) == 1
    if batched:
        assert calls == ["batch"]


def test_account_search_assembly_limits_candidates_by_the_merge_score():
    cfg = RetrievalConfig()
    pipeline = _build_pipeline(InMemoryVectorIndex(dimension=8), MockEmbedder(dimension=8), cfg)
    query = TypedQuery(
        text="when was the 2026-01-02 release", context_type="MEMORY", categories=["event"], top_k=1
    )
    prefix = "ctx://acct-1/users/u1/memories/events/"
    higher_score = LeafHit(uri=prefix + "best", category="event", level=2, score=0.9)
    date_match = LeafHit(
        uri=prefix + "date-match", category="event", level=2, score=0.8,
        metadata={"when": "2026-01-02"},
    )
    hits = [higher_score, date_match]

    ordinary = pipeline._run_assembly([query], hits, None, RetrievalTrace(), final_top_k=1)
    account = pipeline._run_assembly([query], hits, None, RetrievalTrace(), final_top_k=1, rank_by_score=True)

    assert [hit.uri for hit in ordinary] == [date_match.uri]
    assert [hit.uri for hit in account] == [higher_score.uri]


@pytest.fixture()
def cfg():
    return RetrievalConfig(
        global_search_topk=20,
        default_top_k=5,
        max_convergence_rounds=2,
        score_propagation_alpha=0.5,
        hotness_alpha=0.0,
    )


@pytest.fixture()
def ctx():
    return make_ctx()


@pytest.fixture()
def idx():
    vi = InMemoryVectorIndex(dimension=8)
    _seed_records(vi)
    return vi


@pytest.fixture()
def emb():
    return MockEmbedder(dimension=8)


class TestPipeline:
    def test_returns_search_memory_result(self, idx, emb, cfg, ctx):
        pipe = _build_pipeline(idx, emb, cfg)
        result = pipe.run("用户的偏好是什么", ctx)
        assert isinstance(result, SearchMemoryResult)

    def test_hits_are_l2_only(self, idx, emb, cfg, ctx):
        pipe = _build_pipeline(idx, emb, cfg)
        result = pipe.run("用户的偏好是什么", ctx)
        for block in result.hits:
            assert block.level_hit == "L2"

    def test_without_expand(self, idx, emb, cfg, ctx):
        pipe = _build_pipeline(idx, emb, cfg, with_expand=False)
        result = pipe.run("用户的偏好是什么", ctx)
        assert isinstance(result, SearchMemoryResult)

    def test_trace_contains_stages(self, idx, emb, cfg, ctx):
        pipe = _build_pipeline(idx, emb, cfg)
        result = pipe.run("tell me about coding", ctx)
        assert result.trace is not None
        stages = [s.stage for s in result.trace.stages]
        assert "planner" in stages
        assert "seed_retrieval" in stages

    def test_tenant_isolation(self, emb, cfg):
        vi = InMemoryVectorIndex(dimension=8)
        vi.upsert([
            IndexRecord(
                id="other", uri="ctx://other/users/x/memories/y", level=2,
                text="secret data",
                filters={"account_id": "other-acct", "owner_space": "user_x"},
                metadata={"context_type": "MEMORY"},
            ),
        ])
        pipe = _build_pipeline(vi, emb, cfg)
        ctx_mine = make_ctx(account_id="acct-1")
        result = pipe.run("secret data", ctx_mine)
        for block in result.hits:
            assert "other" not in block.uri

    def test_hierarchical_expansion_uses_internal_candidate_pool(self, ctx):
        class Planner:
            def plan(self, query, ctx, **kwargs):
                return [
                    TypedQuery(
                        text=query,
                        context_type="MEMORY",
                        categories=[],
                        top_k=5,
                        account_id=ctx.account_id,
                    )
                ]

        class Seed:
            def search(self, typed_query, ctx, *, mode):
                return SeedResult(
                    starting_points=[SeedHit(uri="ctx://acct-1/users/u1/memories/", score=0.9, level=0)],
                    query_vector=[0.1],
                )

        class Expand:
            def __init__(self) -> None:
                self.limit: int | None = None

            def expand(self, typed_query, seed_result, ctx, *, limit, mode, score_threshold):
                self.limit = limit
                return []

        cfg = RetrievalConfig(
            global_search_topk=30,
            default_top_k=5,
            candidate_pool_enabled=True,
            candidate_pool_multiplier=3,
            min_candidate_pool_size=15,
        )
        expand = Expand()
        pipe = RetrievalPipeline(
            Planner(),
            Seed(),
            expand,
            ResultRanker(cfg),
            cfg,
        )

        pipe.run("profile", ctx, top_k=5)

        assert expand.limit == 15

    def test_hierarchical_expansion_uses_final_top_k_when_candidate_pool_disabled(self, ctx):
        class Planner:
            def plan(self, query, ctx, **kwargs):
                return [
                    TypedQuery(
                        text=query,
                        context_type="MEMORY",
                        categories=[],
                        top_k=5,
                        account_id=ctx.account_id,
                    )
                ]

        class Seed:
            def search(self, typed_query, ctx, *, mode):
                return SeedResult(
                    starting_points=[SeedHit(uri="ctx://acct-1/users/u1/memories/", score=0.9, level=0)],
                    query_vector=[0.1],
                )

        class Expand:
            def __init__(self) -> None:
                self.limit: int | None = None

            def expand(self, typed_query, seed_result, ctx, *, limit, mode, score_threshold):
                self.limit = limit
                return []

        cfg = RetrievalConfig(global_search_topk=30, default_top_k=5)
        expand = Expand()
        pipe = RetrievalPipeline(
            Planner(),
            Seed(),
            expand,
            ResultRanker(cfg),
            cfg,
        )

        pipe.run("profile", ctx, top_k=5)

        assert expand.limit == 5

    def test_multiple_typed_queries_do_not_exceed_final_top_k(self, ctx):
        class Planner:
            def plan(self, query, ctx, **kwargs):
                return [
                    TypedQuery(text="memory", context_type="MEMORY", categories=[], top_k=2),
                    TypedQuery(text="skill", context_type="SKILL", categories=[], top_k=2),
                ]

        class Seed:
            def search(self, typed_query, ctx, *, mode):
                return SeedResult(
                    initial_candidates=[
                        SeedHit(uri=f"{typed_query.text}-1", score=0.9, level=2),
                        SeedHit(uri=f"{typed_query.text}-2", score=0.8, level=2),
                    ],
                    query_vector=[0.1],
                )

        class Assembly:
            def assemble(self, typed_query, leaf_hits, seed_result, **kwargs):
                if typed_query.text == "memory":
                    return [
                        RetrievedBlock(uri="memory-low-1", score=0.9, ranking_score=0.1),
                        RetrievedBlock(uri="memory-low-2", score=0.8, ranking_score=0.2),
                    ]
                return [
                    RetrievedBlock(uri="skill-high-1", score=0.7, ranking_score=0.9),
                    RetrievedBlock(uri="skill-high-2", score=0.6, ranking_score=0.8),
                ]

        cfg = RetrievalConfig(
            global_search_topk=10,
            default_top_k=2,
            global_result_rerank_enabled=True,
        )
        pipe = RetrievalPipeline(
            Planner(),
            Seed(),
            None,
            Assembly(),
            cfg,
        )

        result = pipe.run("combined query", ctx, top_k=2)

        assert len(result.hits) == 2
        assert [hit.uri for hit in result.hits] == ["skill-high-1", "skill-high-2"]

    def test_multiple_typed_queries_rank_globally_with_default_config(self, ctx):
        class Planner:
            def plan(self, query, ctx, **kwargs):
                return [
                    TypedQuery(text="memory", context_type="MEMORY", categories=[], top_k=2),
                    TypedQuery(text="skill", context_type="SKILL", categories=[], top_k=2),
                ]

        class Seed:
            def search(self, typed_query, ctx, *, mode):
                return SeedResult(
                    initial_candidates=[SeedHit(uri=f"{typed_query.text}-1", score=0.9, level=2)],
                    query_vector=[0.1],
                )

        class Assembly:
            def assemble(self, typed_query, leaf_hits, seed_result, **kwargs):
                if typed_query.text == "memory":
                    return [
                        RetrievedBlock(uri="memory-low-1", score=0.9, ranking_score=0.1),
                        RetrievedBlock(uri="memory-low-2", score=0.8, ranking_score=0.2),
                    ]
                return [
                    RetrievedBlock(uri="skill-high-1", score=0.7, ranking_score=0.9),
                    RetrievedBlock(uri="skill-high-2", score=0.6, ranking_score=0.8),
                ]

        cfg = RetrievalConfig(global_search_topk=10, default_top_k=2)
        pipe = RetrievalPipeline(
            Planner(),
            Seed(),
            None,
            Assembly(),
            cfg,
        )

        result = pipe.run("combined query", ctx, top_k=2)

        assert [hit.uri for hit in result.hits] == [
            "skill-high-1",
            "skill-high-2",
        ]

    def test_combined_queries_keep_best_ranked_memory_units(self, ctx):
        uri = "ctx://acct-1/agents/a1/memories/tools/deploy"
        groups = {
            "first": [
                RetrievedBlock(uri=uri + "/content.md", score=0.6, ranking_score=0.7,
                               metadata={"unit_key": "first"}),
                RetrievedBlock(uri=uri, score=0.7, ranking_score=0.8,
                               metadata={"unit_key": "second"}),
            ],
            "second": [
                RetrievedBlock(uri=uri, score=0.5, ranking_score=0.95,
                               metadata={"unit_key": "first"}),
                RetrievedBlock(uri="ctx://acct-1/users/u1/memories/preferences/cli",
                               score=0.9, ranking_score=0.9),
            ],
        }
        queries = [TypedQuery(text, "MEMORY", [], top_k=3) for text in groups]
        assembly = SimpleNamespace(assemble=lambda tq, *args, **kwargs: groups[tq.text])
        pipe = RetrievalPipeline(None, None, None, assembly)

        hits = pipe._run_assembly(queries, [], None, RetrievalTrace(), ctx)

        assert [(hit.ranking_score, hit.metadata.get("unit_key")) for hit in hits] == [
            (0.95, "first"), (0.9, None), (0.8, "second"),
        ]


def test_batch_backend_uses_instance_expand_for_each_route(ctx, monkeypatch):
    from unittest.mock import Mock

    index = InMemoryVectorIndex()
    monkeypatch.setattr(index, "search_vector_batch", lambda vector, requests: [[], []], raising=False)
    pipe = _build_pipeline(index, MockEmbedder(), RetrievalConfig(expand_hierarchy=True))
    queries = [TypedQuery("topic", "MEMORY", [c], top_k=3) for c in ("a", "b")]
    seed = SeedResult(starting_points=[SeedHit(uri="parent", level=1, score=.9)], query_vector=[1.])
    monkeypatch.setattr(pipe, "_run_planner", Mock(return_value=queries))
    monkeypatch.setattr(pipe, "_run_seeds", Mock(return_value=[seed, seed]))
    hooks = Mock()
    hooks.expand.return_value = []
    for name in ("prefetch", "expand_item", "expand"):
        monkeypatch.setattr(pipe.hierarchical_searcher, name, getattr(hooks, name))

    pipe.run("topic", ctx)
    assert [c[0] for c in hooks.mock_calls] == ["expand", "expand"]
    assert [c.args[0] for c in hooks.expand.call_args_list] == queries


@pytest.mark.parametrize("change", ["vector", "categories", "context_type", "limit"])
def test_prepared_search_refreshes_changed_inputs(ctx, change):
    from unittest.mock import Mock

    index = Mock()
    index.search_vector_batch.return_value = [[SeedHit(uri="first", level=2, score=.9)]]
    index.search_by_vector.return_value = [SeedHit(uri="updated", level=2, score=.9)]
    cfg = RetrievalConfig(hybrid_enabled=False, global_search_topk=20, candidate_pool_enabled=False)
    seeds = SeedRetriever(index, MockEmbedder(), cfg)
    query = TypedQuery("topic", "MEMORY", ["profile"], top_k=3)
    prepared = seeds._prepare_seed_filters(query, ctx)
    vector = (1.0,)
    seeds.batch_vector_hits([prepared], vector)
    result = seeds._search_prepared(prepared, query, ctx, query_vector=vector)
    assert result.initial_candidates[0].uri == "first"

    if change == "vector":
        vector = (2.0,)
    elif change == "categories":
        query.categories = ["preferences"]
    elif change == "context_type":
        query.context_type = "RESOURCE"
    else:
        cfg.global_search_topk = 30

    result = seeds._search_prepared(prepared, query, ctx, query_vector=vector)
    assert result.initial_candidates[0].uri == "updated"
    args = index.search_by_vector.call_args.kwargs
    assert args["query_vector"] == vector
    assert args["filters"]["category"] == query.categories
    assert args["filters"]["context_type"] == query.context_type
    assert args["top_k"] == cfg.global_search_topk


@pytest.mark.parametrize("count", [1, 3, None], ids=["short", "extra", "error"])
def test_seed_batch_falls_back_for_every_route(ctx, count):
    batches = []
    calls = []

    class BatchIndex(InMemoryVectorIndex):
        def search_vector_batch(self, vector, requests):
            batches.append([r.filters["category"][0] for r in requests])
            if count is None:
                raise RuntimeError("batch failed")
            return [[] for _ in range(count)]

        def search_by_vector(self, query_vector, filters, top_k):
            category = filters["category"][0]
            calls.append(category)
            return [SeedHit(uri=category, level=2, score=.9)]

    cfg = RetrievalConfig(hybrid_enabled=False, expand_hierarchy=False)
    pipeline = _build_pipeline(BatchIndex(), MockEmbedder(), cfg)
    queries = [TypedQuery(text="topic", context_type="MEMORY", categories=[c], top_k=3)
               for c in ("a", "b")]
    results = pipeline._run_seeds(queries, ctx, RetrievalTrace(), mode="quick", query_vectors={})

    assert batches == [["a", "b"]]
    assert sorted(calls) == ["a", "b"]
    assert [result.initial_candidates[0].uri for result in results] == ["a", "b"]


def test_prepared_seed_fallback_uses_current_filters_for_vector_and_bm25(ctx):
    from unittest.mock import Mock

    index = Mock(spec=["search_by_vector", "search_vector_batch"])
    index.search_vector_batch.return_value = None
    index.search_by_vector.return_value = [SeedHit(uri="updated", level=2, score=.9)]
    bm25 = Mock(spec=["doc_count", "search"], doc_count=1)
    bm25.search.return_value = []
    cfg = RetrievalConfig(hybrid_enabled=False, expand_hierarchy=False)
    seeds = SeedRetriever(index, MockEmbedder(), cfg, bm25_index=bm25)
    query = TypedQuery(text="topic", context_type="MEMORY", categories=["profile"], top_k=5)
    prepared = seeds._prepare_seed_filters(query, ctx)
    query.categories.append("preferences")
    query.categories = ["profile"]
    assert seeds._resolve_filters(prepared)["category"] == ["profile"]
    query.categories = ["preferences"]
    assert seeds.batch_vector_hits([prepared], (1.0,)) is None
    result = seeds._search_prepared(prepared, query, ctx, query_vector=(1.0,))
    assert result.initial_candidates[0].uri == "updated"
    assert index.search_by_vector.call_args.kwargs["filters"]["category"] == ["preferences"]
    assert bm25.search.call_args.kwargs["filters"]["category"] == ["preferences"]
