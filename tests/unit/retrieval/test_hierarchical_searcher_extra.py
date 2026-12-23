"""Additional tests for retrieval.hierarchical_searcher."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.models import RetrievalConfig, SeedHit, SeedResult, TypedQuery, VectorSearchBranch
from retrieval.hierarchical_searcher import ExpandWorkItem, HierarchicalSearcher
from tests.unit.retrieval.conftest import make_ctx


class FakeVectorIndex:
    def __init__(self, mapping: dict[str, list[SeedHit]]) -> None:
        self.mapping = mapping
        self.calls: list[tuple[str, dict, int]] = []

    def search_children(self, parent_uri, query_vector, filters, top_k):
        self.calls.append((parent_uri, filters, top_k))
        return self.mapping.get(parent_uri, [])


def test_expand_walks_hierarchy_and_returns_sorted_leaf_hits():
    mapping = {
        "ctx://acct-1/users/u1/memories/preferences": [
            SeedHit(
                uri="ctx://acct-1/users/u1/memories/preferences/coffee",
                score=0.9,
                level=2,
                parent_uri="ctx://acct-1/users/u1/memories/preferences",
                category="preferences",
                owner_space="user:u1",
                abstract="coffee",
                has_overview=True,
                has_content=True,
            ),
            SeedHit(
                uri="ctx://acct-1/users/u1/memories/preferences/nested",
                score=0.8,
                level=1,
                parent_uri="ctx://acct-1/users/u1/memories/preferences",
                category="preferences",
                owner_space="user:u1",
            ),
            SeedHit(
                uri="ctx://acct-1/users/u1/memories/preferences/ignore",
                score=0.1,
                level=2,
                parent_uri="ctx://acct-1/users/u1/memories/preferences",
                category="preferences",
                owner_space="user:u1",
            ),
        ],
        "ctx://acct-1/users/u1/memories/preferences/nested": [
            SeedHit(
                uri="ctx://acct-1/users/u1/memories/preferences/nested/tea",
                score=0.95,
                level=2,
                parent_uri="ctx://acct-1/users/u1/memories/preferences/nested",
                category="preferences",
                owner_space="user:u1",
                abstract="tea",
                has_content=True,
            )
        ],
    }
    vector_index = FakeVectorIndex(mapping)
    searcher = HierarchicalSearcher(
        vector_index,
        RetrievalConfig(
            max_convergence_rounds=2,
            score_propagation_alpha=0.5,
            hotness_alpha=0.0,
            default_score_threshold=0.5,
        ),
    )
    seed_result = SeedResult(
        query_vector=[0.1, 0.2],
        initial_candidates=[
            SeedHit(
                uri="ctx://acct-1/users/u1/memories/profile",
                score=0.7,
                level=2,
                category="profile",
                owner_space="user:u1",
                abstract="profile",
            )
        ],
        starting_points=[
            SeedHit(
                uri="ctx://acct-1/users/u1/memories/preferences",
                score=0.8,
                level=1,
                parent_uri="ctx://acct-1/users/u1/memories",
            )
        ],
    )

    results = searcher.expand(
        TypedQuery(text="coffee", context_type="MEMORY", categories=["preferences"], owner_space="user:u1"),
        seed_result,
        make_ctx(),
        limit=3,
        score_threshold=0.5,
    )

    uris = [hit.uri for hit in results]
    assert "ctx://acct-1/users/u1/memories/preferences/ignore" not in uris
    assert "ctx://acct-1/users/u1/memories/preferences/coffee" in uris
    assert "ctx://acct-1/users/u1/memories/preferences/nested/tea" in uris
    assert results[0].uri == "ctx://acct-1/users/u1/memories/preferences/nested/tea"
    assert vector_index.calls[0][1] == {
        "account_id": "acct-1",
        "context_type": "MEMORY",
        "owner_space": "user:u1",
        "category": ["preferences"],
    }


def test_recursive_search_stops_after_convergence():
    repeated_leaf = SeedHit(
        uri="ctx://acct-1/users/u1/memories/preferences/coffee",
        score=0.9,
        level=2,
        parent_uri="ctx://acct-1/users/u1/memories/preferences",
    )
    vector_index = FakeVectorIndex(
        {
            "ctx://acct-1/users/u1/memories/preferences": [repeated_leaf],
            "ctx://acct-1/users/u1/memories/preferences_alt": [repeated_leaf],
        }
    )
    searcher = HierarchicalSearcher(
        vector_index,
        RetrievalConfig(max_convergence_rounds=1, hotness_alpha=0.0),
    )

    results = searcher._recursive_search(
        query_vector=[0.1],
        starting_points=[
            SeedHit(uri="ctx://acct-1/users/u1/memories/preferences", score=0.8, level=1),
            SeedHit(uri="ctx://acct-1/users/u1/memories/preferences_alt", score=0.7, level=1),
        ],
        initial_candidates=[],
        base_filters={"account_id": "acct-1", "context_type": "MEMORY"},
        ctx=make_ctx(),
        limit=1,
        threshold=None,
    )

    assert len(results) == 1
    assert len(vector_index.calls) == 2


def test_convert_results_blends_hotness_and_tolerates_invalid_timestamps():
    searcher = HierarchicalSearcher(
        FakeVectorIndex({}),
        RetrievalConfig(hotness_alpha=0.5, hotness_half_life_days=7.0),
    )

    results = searcher._convert_results(
        [
            {
                "uri": "one",
                "level": 2,
                "_final_score": 0.4,
                "active_count": 10,
                "updated_at": datetime.now(timezone.utc),
            },
            {
                "uri": "two",
                "level": 2,
                "_final_score": 0.9,
                "active_count": 0,
                "updated_at": "not-a-date",
            },
        ],
        limit=2,
    )

    assert {hit.uri for hit in results} == {"one", "two"}
    assert results[0].score >= results[1].score


def test_prefetched_frontier_preserves_nested_priority_and_score():
    class BatchIndex(FakeVectorIndex):
        def search_vector_batch(self, vector, requests):
            return [self.search_children(r.parent_uri, vector, r.filters, r.top_k) for r in requests]

    ctx = make_ctx()
    tq = TypedQuery(text="topic", context_type="MEMORY", categories=[], top_k=3)
    root = "ctx://acct-1/users/u1/memories/"
    dirs = [SeedHit(uri=root + name, level=1, score=score)
            for name, score in [("a", .95), ("b", .55), ("nested", .93)]]
    mapping = {dirs[0].uri: [dirs[2]],
               dirs[1].uri: [SeedHit(uri=root + "second", score=.6, level=2)],
               dirs[2].uri: [SeedHit(uri=root + "first", score=.98, level=2)]}
    sr = SeedResult(starting_points=dirs[:2], query_vector=[1., 0.])
    scalar = HierarchicalSearcher(FakeVectorIndex(mapping))
    batch = HierarchicalSearcher(BatchIndex(mapping))
    item = ExpandWorkItem(tq, sr, 3)
    batch.prefetch([item], ctx)
    assert list(item.prefetched) == [d.uri for d in dirs[:2]]
    assert batch.expand_item(item, ctx) == scalar.expand(tq, sr, ctx, limit=3)


@pytest.mark.parametrize("change", ["edit_vector", "replace_vector", "context_type", "categories", "limit"])
def test_expand_item_refreshes_prefetched_children_when_inputs_change(change):
    from unittest.mock import Mock

    index = FakeVectorIndex({})
    index.search_vector_batch = Mock(side_effect=[
        [[SeedHit(uri=uri, level=2, score=.9)], []] for uri in ("original", "updated")
    ])
    searcher = HierarchicalSearcher(index)
    ctx = make_ctx()
    query = TypedQuery(text="topic", context_type="MEMORY", categories=["profile"])
    parents = [SeedHit(uri=p, level=1, score=.9) for p in ("a", "b")]
    seed = SeedResult(starting_points=parents, query_vector=[1., 0.])
    item = ExpandWorkItem(query, seed, 5)
    searcher.prefetch([item], ctx)
    assert searcher.expand_item(item, ctx)[0].uri == "original"

    if change == "edit_vector":
        seed.query_vector[1] = 1.
    elif change == "replace_vector":
        seed.query_vector = [0., 1.]
    elif change == "context_type":
        query.context_type = "RESOURCE"
    elif change == "categories":
        query.categories.append("preferences")
    else:
        item.limit = 12

    assert searcher.expand_item(item, ctx)[0].uri == "updated"
    assert index.search_vector_batch.call_count == 2
    vector, branches = index.search_vector_batch.call_args.args
    assert vector == seed.query_vector
    assert [b.parent_uri for b in branches] == ["a", "b"]
    for branch in branches:
        assert branch.filters["context_type"] == query.context_type
        assert branch.filters["category"] == query.categories
        assert branch.top_k == (24 if change == "limit" else 20)


@pytest.mark.parametrize("stage", ["seed", "children"])
def test_batch_dispatch_preserves_original_inputs(stage):
    from unittest.mock import Mock

    from retrieval.seed_retriever import SeedRetriever

    ctx = make_ctx()
    query = TypedQuery("topic", "MEMORY", ["profile"])
    vector = [1.]
    index = FakeVectorIndex({})

    def dispatch(sent, branches):
        vector.append(2.)
        query.categories.append("preferences")
        return [[] for _ in branches]

    index.search_vector_batch = Mock(side_effect=dispatch)
    if stage == "seed":
        index.search_by_vector = Mock(return_value=[SeedHit(uri="updated", level=2, score=.9)])
        seeds = SeedRetriever(index, Mock())
        prepared = seeds._prepare_seed_filters(query, ctx)
        seeds.batch_vector_hits([prepared], vector)
        result = seeds._search_prepared(prepared, query, ctx, query_vector=vector)
        assert result.initial_candidates[0].uri == "updated"
    else:
        parents = [SeedHit(uri=p, level=1, score=.9) for p in ("a", "b")]
        seed = SeedResult(starting_points=parents, query_vector=vector)
        HierarchicalSearcher(index).prefetch([ExpandWorkItem(query, seed, 3)], ctx)

    sent, branches = index.search_vector_batch.call_args.args
    assert sent == [1.]
    for branch in branches:
        assert branch.filters["category"] == ["profile"]


@pytest.mark.parametrize("prefetch", [True, False])
def test_instance_batch_adapter_reuses_prefetched_hits(prefetch):
    from unittest.mock import Mock

    from retrieval.seed_retriever import SeedRetriever

    backend = Mock()
    adapter = FakeVectorIndex({})
    adapter.search_vector_batch = backend.search_vector_batch
    ctx = make_ctx()
    query = TypedQuery(text="topic", context_type="MEMORY", categories=[], top_k=3)
    vector = [1.0]
    seeds = SeedRetriever(adapter, Mock())
    parents = [SeedHit(uri=p, level=1, score=.9) for p in ("a", "b")]
    backend.search_vector_batch.return_value = [parents]
    prepared = seeds._prepare_seed_filters(query, ctx)
    assert seeds.batch_vector_hits([prepared], vector) == [parents]

    searcher = HierarchicalSearcher(adapter)
    seed = SeedResult(starting_points=parents, query_vector=vector)
    item = ExpandWorkItem(query, seed, 3)
    if prefetch:
        nested = [SeedHit(uri=p, level=1, score=.8) for p in ("c", "d")]
        backend.search_vector_batch.return_value = [nested, []]
        searcher.prefetch([item], ctx)
        assert item.prefetched == {"a": nested, "b": []}
    original = item.prefetched.copy() if item.prefetched is not None else None
    backend.search_vector_batch.reset_mock()
    backend.search_vector_batch.return_value = [[SeedHit(uri="leaf", level=2, score=.9)], []]
    for _ in range(2):
        hits = searcher.expand_item(item, ctx)
        assert hits[0].uri == "leaf"
        assert item.prefetched == original
        assert item.allow_batch
    assert backend.search_vector_batch.call_count == 2


def test_batch_vectors_keep_lexical_checks_and_searches_concurrent():
    from threading import Barrier
    from unittest.mock import Mock

    from retrieval.pipeline import RetrievalPipeline
    from retrieval.seed_retriever import SeedRetriever
    from retrieval.trace import RetrievalTrace

    barrier = Barrier(2, timeout=5)
    completed = []

    class BatchIndex:
        def search_vector_batch(self, vector, requests):
            assert all(isinstance(r, VectorSearchBranch) for r in requests)
            return [[SeedHit(uri=r.filters["category"][0], level=2, score=.9)] for r in requests]

    class LexicalIndex:
        def search(self, *, query, filters, top_k):
            barrier.wait()
            completed.append(filters["category"][0])
            return []

    cfg = RetrievalConfig(hybrid_enabled=True, expand_hierarchy=False)
    backfill = Mock()
    backfill.ensure_ready.return_value = True
    embedder = Mock()
    embedder.embed_texts.return_value = [[1., 0.]]
    seeds = SeedRetriever(BatchIndex(), embedder, cfg, LexicalIndex(), backfill)
    pipeline = RetrievalPipeline(None, seeds, None, None, cfg)
    queries = [TypedQuery(text="topic", context_type="MEMORY", categories=[c], top_k=3)
               for c in ("a", "b")]
    results = pipeline._run_seeds(queries, make_ctx(), RetrievalTrace(), mode="quick", query_vectors={})
    assert backfill.ensure_ready.call_count == 2
    assert sorted(completed) == ["a", "b"]
    assert [sr.initial_candidates[0].uri for sr in results] == ["a", "b"]


@pytest.mark.parametrize("prefetch", [True, False], ids=["frontier", "recursive"])
@pytest.mark.parametrize("count", [1, 3, None], ids=["short", "extra", "error"])
def test_child_batch_falls_back_for_every_parent(prefetch, count):
    class BatchIndex(FakeVectorIndex):
        def search_vector_batch(self, vector, requests):
            batches.append([r.parent_uri for r in requests])
            vector[:] = [0., 1.]
            requests[0].filters.pop("category", None)
            if count is None:
                raise RuntimeError("batch failed")
            return [[] for _ in range(count)]

    batches = []
    parents = ["a", "b"]
    index = BatchIndex({p: [SeedHit(uri=p + "/leaf", level=2, score=.9)] for p in parents})
    searcher = HierarchicalSearcher(index)
    query = TypedQuery(text="topic", context_type="MEMORY", categories=["profile"], top_k=12)
    seed = SeedResult(starting_points=[SeedHit(uri=p, level=1, score=.9) for p in parents],
                      query_vector=[1., 0.])
    item = ExpandWorkItem(query, seed, 12)
    ctx = make_ctx()
    if prefetch:
        searcher.prefetch([item], ctx)
    hits = searcher.expand_item(item, ctx)

    assert batches == [parents]
    assert seed.query_vector == [1., 0.]
    assert [(uri, f["category"], k) for uri, f, k in index.calls] == [(p, ["profile"], 24) for p in parents]
    assert sorted(hit.uri for hit in hits) == ["a/leaf", "b/leaf"]
