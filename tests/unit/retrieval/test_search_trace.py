"""Unit tests for retrieval phase span collection and ReadAPI trace metrics."""

from __future__ import annotations

import contextvars
import threading
import time
from types import SimpleNamespace

import pytest

from retrieval.trace import TraceTimer, collect_search_spans, search_phase, search_phase_metrics


def test_collect_search_spans_merges_overlapping_worker_phases():
    with collect_search_spans() as spans:
        with search_phase("search_api"):
            def run_phase(name: str) -> None:
                with search_phase(name):
                    time.sleep(0.01)

            threads = [
                threading.Thread(target=contextvars.copy_context().run, args=(run_phase, phase))
                for phase in ("vector", "bm25")
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            with TraceTimer("hierarchical"):
                pass

    metrics = search_phase_metrics(spans)
    assert metrics["search_phase_calls"]["search_api"] == 1
    assert metrics["search_phase_calls"]["vector"] == 1
    assert metrics["search_phase_calls"]["bm25"] == 1
    assert metrics["search_phase_calls"]["expand"] == 1
    assert metrics["vector_ms"] > 0.0
    assert metrics["bm25_ms"] > 0.0
    assert metrics["search_other_ms"] >= 0.0


def test_search_phase_metrics_merges_fixed_overlapping_intervals():
    fixed = search_phase_metrics([
        ("search_api", 0.0, 1.0),
        ("vector", 0.1, 0.4),
        ("vector", 0.25, 0.5),
        ("bm25", 0.3, 0.7),
        ("graph_supplement", 0.8, 0.9),
    ])
    assert fixed["vector_ms"] == pytest.approx(400.0)
    assert fixed["bm25_ms"] == pytest.approx(400.0)
    assert fixed["graph_ms"] == pytest.approx(100.0)
    # Union of recall phases is [0.1, 0.7] U [0.8, 0.9] = 0.7s -> other = 0.3s.
    assert fixed["search_other_ms"] == pytest.approx(300.0)
    assert fixed["search_phase_calls"]["vector"] == 2
    assert fixed["search_phase_calls"]["bm25"] == 1
    assert fixed["search_phase_calls"]["graph"] == 1


def test_search_phase_outside_collector_and_empty_metrics():
    @search_phase("vector")
    def compute(x: int) -> int:
        return x + 1

    assert compute(41) == 42
    empty = search_phase_metrics([])
    assert empty["search_phase_calls"]["vector"] == 0
    assert empty["search_other_ms"] == 0.0


def test_read_api_search_attaches_phase_metrics_only_when_debug_enabled():
    from core.models import RequestContext
    from service.api import ReadAPI

    def make_result():
        return SimpleNamespace(trace=SimpleNamespace(phase_metrics=None), message_evidence=None)

    pipeline = SimpleNamespace(run=lambda *a, **kw: make_result())
    api = ReadAPI.__new__(ReadAPI)
    api._pipeline = pipeline
    api._cfg = SimpleNamespace(max_top_k=100)
    api._message_evidence_provider = None
    ctx = RequestContext("acct", "u1", "a1", "s1", "t1")

    debug_res = api.search_memory("hello", ctx, include_debug=True)
    assert debug_res.trace is not None
    assert debug_res.trace.phase_metrics["search_phase_calls"]["search_api"] == 1

    normal_res = api.search_memory("hello", ctx, include_debug=False)
    assert normal_res.trace is None


def test_nested_collect_search_spans_isolates_consecutive_searches():
    from core.models import RequestContext
    from service.api import ReadAPI

    def run_pipeline(*a, **kw):
        with search_phase("vector"):
            pass
        return SimpleNamespace(trace=SimpleNamespace(phase_metrics=None), message_evidence=None)

    api = ReadAPI.__new__(ReadAPI)
    api._pipeline = SimpleNamespace(run=run_pipeline)
    api._cfg = SimpleNamespace(max_top_k=100)
    api._message_evidence_provider = None
    ctx = RequestContext("acct", "u1", "a1", "s1", "t1")

    with collect_search_spans() as outer:
        first = api.search_memory("first", ctx, include_debug=True)
        api.search_memory("middle", ctx, include_debug=False)
        second = api.search_memory("second", ctx, include_debug=True)

    assert first.trace.phase_metrics["search_phase_calls"]["search_api"] == 1
    assert first.trace.phase_metrics["search_phase_calls"]["vector"] == 1
    assert second.trace.phase_metrics["search_phase_calls"]["search_api"] == 1
    assert second.trace.phase_metrics["search_phase_calls"]["vector"] == 1
    outer_metrics = search_phase_metrics(outer)
    assert outer_metrics["search_phase_calls"]["search_api"] == 3
    assert outer_metrics["search_phase_calls"]["vector"] == 3


@pytest.mark.parametrize("branches", [1, 2])
def test_read_api_times_hybrid_recall_and_graph_supplement(branches):
    from unittest.mock import Mock

    from core.models import RequestContext, RetrievalConfig, SeedHit, TypedQuery
    from retrieval.context_reader import ContextReader
    from retrieval.pipeline import RetrievalPipeline
    from retrieval.seed_retriever import SeedRetriever
    from service.api import ReadAPI

    cfg = RetrievalConfig(hybrid_enabled=True, expand_hierarchy=False, enable_graph_expansion=True)
    queries = [TypedQuery(str(i), "MEMORY", []) for i in range(branches)]
    reader = Mock(spec=ContextReader, uses_dreaming=True)
    reader.ranking_projection.return_value = (SimpleNamespace(abstract="", overview="", metadata={}), False)

    def delayed(result):
        def call(*args, **kwargs):
            time.sleep(0.002)
            return result
        return call

    seeds = SeedRetriever(
        vector_index=SimpleNamespace(search_by_vector=delayed([SeedHit("ctx://acct/item", 1.0)])),
        embedder=SimpleNamespace(embed_texts=lambda texts: [[1.0]]),
        config=cfg,
        bm25_index=SimpleNamespace(search=delayed([])),
        lexical_backfill=SimpleNamespace(ensure_ready=delayed(True)),
    )
    pipeline = RetrievalPipeline(
        planner=SimpleNamespace(plan=lambda *a, **kw: queries),
        seed_retriever=seeds,
        hierarchical_searcher=None,
        assembly=SimpleNamespace(assemble=lambda *a, **kw: []),
        config=cfg,
        context_reader=reader,
        graph_supplement=SimpleNamespace(select=delayed([])),
    )
    result = ReadAPI(pipeline, config=cfg).search_memory(
        "0", RequestContext("acct", "u1", "a1", "s1", "t1"),
        include_debug=True, collect_graph_supplement=True,
    )
    metrics = result.trace.phase_metrics
    assert metrics["search_phase_calls"] == {
        "vector": branches, "bm25": branches, "lexical_ready": branches, "graph": 1,
        "projection": branches, "expand": branches, "assembly": 1, "search_api": 1,
    }
    recall = [metrics[name + "_ms"] for name in ("vector", "bm25", "lexical_ready", "graph")]
    assert min(recall) >= 1
    assert metrics["projection_ms"] > 0
    if branches == 1:
        assert metrics["search_other_ms"] + sum(recall) == pytest.approx(metrics["search_api_ms"])


def test_read_api_times_vector_free_agfs_native_lexical_recall():
    from unittest.mock import MagicMock

    from core.models import RequestContext, RetrievalConfig
    from retrieval.agfs_retriever import AGFSRetrieval
    from service.api import ReadAPI

    def delayed(result):
        def call(*args, **kwargs):
            time.sleep(0.002)
            return result
        return call

    cfg = RetrievalConfig(hybrid_enabled=True, expand_hierarchy=False)
    fs = MagicMock()
    fs.list_children.return_value = []
    retriever = AGFSRetrieval(
        fs,
        cfg,
        lexical_index=SimpleNamespace(search=delayed([]), supported_filters=()),
        lexical_backfill=SimpleNamespace(ensure_ready=delayed(True)),
    )
    result = ReadAPI(retriever, config=cfg).search_memory(
        "meeting notes", RequestContext("acct", "u1", "a1", "s1", "t1"),
        include_debug=True, context_type="MEMORY",
    )
    metrics = result.trace.phase_metrics
    assert metrics["search_phase_calls"]["lexical_ready"] == 1
    assert metrics["search_phase_calls"]["bm25"] == 1
    assert metrics["lexical_ready_ms"] >= 1.0
    assert metrics["bm25_ms"] >= 1.0
    assert metrics["search_other_ms"] + metrics["lexical_ready_ms"] + metrics["bm25_ms"] == pytest.approx(
        metrics["search_api_ms"]
    )


def test_graph_worker_keeps_sql_session_on_event_loop_thread(monkeypatch):
    import asyncio

    from core.models import RetrievalConfig, SeedHit, SeedResult, TypedQuery
    from fs.sql_adapter.session_mutation import active_session_guard, session_mutation_scope
    from retrieval.pipeline import RetrievalPipeline
    from tests.unit.fs.test_sql_session_mutation import CTX, DSN, Raw, connect_raw

    connect_raw(monkeypatch, Raw())
    observed = []

    async def graph(**kwargs):
        observed.append((threading.get_ident(), active_session_guard()))
        return []

    pipeline = RetrievalPipeline(
        planner=SimpleNamespace(plan=lambda *a, **kw: [TypedQuery("query", "MEMORY", [])]),
        seed_retriever=SimpleNamespace(search=lambda *a, **kw: SeedResult(
            initial_candidates=[SeedHit("ctx://account/item", 1.0)],
        )),
        hierarchical_searcher=None,
        assembly=SimpleNamespace(assemble=lambda *a, **kw: []),
        config=RetrievalConfig(expand_hierarchy=False, enable_graph_expansion=True),
        graph_retriever=SimpleNamespace(search=graph),
    )

    async def search():
        with session_mutation_scope(DSN, CTX, 7, threading.BoundedSemaphore(1)) as guard:
            pipeline.run("query", CTX)
            (worker, worker_guard), = observed
            assert worker != threading.get_ident()
            assert worker_guard is None
            assert active_session_guard() is guard
            guard.ensure_owned()

    asyncio.run(search())


def test_partial_seed_submission_joins_started_worker(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor, wait

    from core.models import TypedQuery
    from retrieval import pipeline
    from retrieval.trace import RetrievalTrace

    started = threading.Event()
    release = threading.Event()
    joining = threading.Event()
    order = []
    submitted = []

    def seed(tq, *args, **kwargs):
        order.append(tq.text)
        started.set()
        assert release.wait(5)
        order.append("finished")

    def submit(*args, **kwargs):
        if submitted:
            assert started.wait(5)
        submitted.append(workers.submit(*args, **kwargs))
        if len(submitted) == 2:
            raise RuntimeError("can't start new thread")
        return submitted[0]

    def join(futures):
        joining.set()
        return wait(futures)

    retriever = pipeline.RetrievalPipeline(None, SimpleNamespace(embed_query=lambda text, **_: [1.0]), None, None)
    monkeypatch.setattr(retriever, "_run_seed", seed)
    monkeypatch.setattr(pipeline, "_SEED_POOL", SimpleNamespace(submit=submit))
    monkeypatch.setattr(pipeline, "wait", join)
    queries = [TypedQuery(text, "MEMORY", []) for text in ("first", "second")]

    def search():
        try:
            retriever._run_seeds(queries, None, RetrievalTrace(request_id="t"), mode="QUICK", query_vectors={})
        finally:
            order.append("returned")

    with ThreadPoolExecutor(3) as workers:
        result = workers.submit(search)
        try:
            assert joining.wait(5)
            assert submitted[1].result(timeout=5) is None
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="can't start new thread"):
            result.result(timeout=5)
    assert order == ["first", "finished", "returned"]


@pytest.mark.parametrize("ranker", ["sqlite_bm25", "literal"])
def test_read_api_times_ready_sqlite_bm25(ranker):
    from core.models import RetrievalConfig
    from retrieval.agfs_retriever import AGFSRetrieval
    from service.api import ReadAPI
    from tests.unit.retrieval.test_agfs_fts import SearchFS, _CTX, _warm

    fs = SearchFS()
    fs.add("animal", "northern salamander")
    cfg = RetrievalConfig()
    pipeline = AGFSRetrieval(fs, cfg, fts_ranker=ranker)
    api = ReadAPI(pipeline, config=cfg)

    def search():
        return api.search_memory("salamander", _CTX, include_debug=True, context_type="MEMORY").trace

    try:
        cold = search()
        assert cold.stages[0].metrics["fts"] == "building"
        assert cold.phase_metrics["search_phase_calls"]["bm25"] == 0
        _warm(pipeline, "salamander")
        ready = search()
        assert ready.stages[0].metrics["fts"] == "ready"
        metrics = ready.phase_metrics
        if ranker == "sqlite_bm25":
            assert metrics["search_phase_calls"]["bm25"] >= 1
            assert metrics["bm25_ms"] > 0
        else:
            assert metrics["search_phase_calls"]["bm25"] == 0
    finally:
        pipeline.fts.close(5)


def test_read_api_times_agfs_dreaming_projection():
    from core.models import RetrievalConfig
    from retrieval.agfs_retriever import AGFSRetrieval
    from service.api import ReadAPI
    from tests.unit.retrieval.test_agfs_fts import SearchFS, _CTX

    fs = SearchFS()
    fs.dreaming_enabled = True
    uri = fs.add("animal", "northern salamander")
    cfg = RetrievalConfig()
    pipeline = AGFSRetrieval(fs, cfg, fts_enabled=False)
    result = ReadAPI(pipeline, config=cfg).search_memory(
        "salamander", _CTX, include_debug=True, context_type="MEMORY",
    )
    assert [hit.uri for hit in result.hits] == [uri]
    metrics = result.trace.phase_metrics
    assert metrics["search_phase_calls"]["projection"] >= 1
    assert metrics["projection_ms"] > 0
    assert metrics["search_phase_calls"]["assembly"] == 1
    assert metrics["assembly_ms"] > 0


def test_projection_scoring_checks_deadline_before_embed(monkeypatch):
    from unittest.mock import Mock

    from core.errors import OperationDeadlineExceededError
    from core.operation_deadline import operation_deadline_at
    from retrieval.pipeline import RetrievalPipeline

    now = [1.0]
    monkeypatch.setattr("core.operation_deadline.monotonic", lambda: now[0])
    hit = SimpleNamespace(uri="ctx://acct/item", metadata={}, score=0.5)
    def read(*args):
        now[0] = 3.0
        return SimpleNamespace(abstract="", overview="", metadata={}, content_excerpt="current"), True

    embedder = Mock()
    pipeline = SimpleNamespace(
        _context_reader=SimpleNamespace(ranking_projection=read),
        cfg=SimpleNamespace(hybrid_enabled=False),
        seed_retriever=SimpleNamespace(embedder=embedder),
    )
    with operation_deadline_at(2.0), pytest.raises(OperationDeadlineExceededError):
        RetrievalPipeline._score_projections(pipeline, [hit], [1.0], object(), 0.0, "q", False)
    embedder.embed_texts.assert_not_called()
    embedder.embed_texts_with_timeout.assert_not_called()


def test_projection_scoring_passes_remaining_budget_to_embedder(monkeypatch):
    from unittest.mock import Mock

    from core.operation_deadline import operation_deadline_at
    from retrieval.pipeline import RetrievalPipeline

    monkeypatch.setattr("core.operation_deadline.monotonic", lambda: 2.0)
    hit = SimpleNamespace(uri="ctx://acct/item", metadata={}, score=0.5)
    body = SimpleNamespace(abstract="", overview="", metadata={}, content_excerpt="current")
    embedder = Mock()
    embedder.embed_texts_with_timeout.return_value = [[1.0]]
    pipeline = SimpleNamespace(
        _context_reader=SimpleNamespace(ranking_projection=lambda *args: (body, True)),
        cfg=SimpleNamespace(hybrid_enabled=False),
        seed_retriever=SimpleNamespace(embedder=embedder),
    )
    with operation_deadline_at(5.0):
        assert RetrievalPipeline._score_projections(
            pipeline, [hit], [1.0], object(), 0.0, "q", False
        ) == [hit]
    embedder.embed_texts_with_timeout.assert_called_once_with(["current"], timeout_seconds=3.0)
    embedder.embed_texts.assert_not_called()
