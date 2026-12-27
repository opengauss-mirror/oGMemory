from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.errors import AccessDeniedError, NodeNotFoundError
from core.models import ContextNode, LeafHit, RequestContext, RetrievalConfig, Role, TypedQuery
from retrieval.context_reader import ContextReader
from retrieval.identity import canonical_uri
from retrieval.result_ranker import ResultRanker


class _VisibilityFS:
    def __init__(self, nodes):
        self.nodes = {node.uri: node for node in nodes}
        self.archived = set()
        self.denied = set()
        self.checked = []
        self.reads = []

    def exists(self, uri, ctx):
        self.checked.append(uri)
        return uri in self.nodes and uri not in self.archived and uri not in self.denied

    def read_node(self, uri, ctx):
        self.reads.append(uri)
        if uri in self.denied:
            raise AccessDeniedError(uri, ctx.account_id)
        if uri in self.archived or uri not in self.nodes:
            raise NodeNotFoundError(uri)
        return self.nodes[uri]


@pytest.fixture
def ctx():
    return RequestContext("acct", "alice", "bot", "session", "trace", Role.MEMBER,
                          ("user:alice", "agent:bot"))


def _node(index, category="preference"):
    root = {"preference": "users/alice/memories/preferences",
            "session_archive": "users/alice/memories/session_archives",
            "tool": "agents/bot/memories/tool_units"}[category]
    owner = "agent:bot" if category == "tool" else "user:alice"
    return ContextNode(f"ctx://acct/{root}/{index}", "MEMORY", category, 2, owner,
                       f"private summary {index}", f"overview {index}", f"content {index}")


def _leaves(nodes):
    return [LeafHit(uri=node.uri + "/content.md", score=1 - index / 100, level=2,
                    category=node.category, owner_space=node.owner_space, abstract=node.abstract)
            for index, node in enumerate(nodes)]


@pytest.mark.parametrize("category", ["preference", "session_archive"])
@pytest.mark.parametrize("fill", [0, 3, 5])
def test_archive_is_filtered_before_top_k_even_outside_content_fill(ctx, category, fill):
    nodes = [_node(index, category) for index in range(7)]
    fs = _VisibilityFS(nodes)
    stale_leaves = _leaves(nodes)
    fs.archived.update((nodes[1].uri, nodes[4].uri))

    result = ResultRanker().assemble(TypedQuery("private", "MEMORY", [], top_k=5),
        stale_leaves, None, ctx, fill_content_for_top_k=fill, context_reader=ContextReader(fs, storage_backend="sql"))

    expected = [node.uri for index, node in enumerate(nodes) if index not in (1, 4)]
    assert [canonical_uri(block.uri) for block in result] == expected
    assert all(uri in fs.checked for uri in (node.uri for node in nodes))
    assert len(fs.reads) == min(fill, len(expected))


def test_permissions_are_checked_for_hits_outside_content_fill(ctx):
    nodes = [_node(index) for index in range(5)]
    fs = _VisibilityFS(nodes)
    fs.denied.add(nodes[4].uri)
    leaves = _leaves(nodes)
    leaves.append(LeafHit("ctx://other/users/alice/memories/preferences/secret/content.md", .5, 2,
                          abstract="foreign secret"))

    result = ResultRanker().assemble(TypedQuery("private", "MEMORY", [], top_k=6), leaves,
        None, ctx, fill_content_for_top_k=3, context_reader=ContextReader(fs, storage_backend="sql"))

    assert [canonical_uri(block.uri) for block in result] == [node.uri for node in nodes[:4]]


def test_archive_between_visibility_check_and_content_read_is_filtered(ctx):
    node = _node(0)
    fs = _VisibilityFS([node])
    normal_read = fs.read_node

    def archive_then_read(uri, current_ctx):
        fs.archived.add(uri)
        return normal_read(uri, current_ctx)

    fs.read_node = archive_then_read
    result = ResultRanker().assemble(TypedQuery("private", "MEMORY", [], top_k=1), _leaves([node]),
        None, ctx, fill_content_for_top_k=1, context_reader=ContextReader(fs, storage_backend="sql"))

    assert result == []


def test_agent_units_check_the_canonical_node_without_collapsing_units(ctx):
    node = _node(0, "tool")
    fs = _VisibilityFS([node])
    leaves = [LeafHit(node.uri + "/content.md", .9, 2, category="tool",
                      metadata={"unit_key": key}) for key in ("batch", "cursor")]

    result = ResultRanker().assemble(TypedQuery("limits", "MEMORY", [], top_k=2), leaves, None,
        ctx, context_reader=ContextReader(fs, storage_backend="sql"))

    assert [block.metadata["unit_key"] for block in result] == ["batch", "cursor"]
    assert set(fs.checked) == {node.uri}
    fs.archived.add(node.uri)
    assert ResultRanker().assemble(TypedQuery("limits", "MEMORY", [], top_k=2), leaves, None,
        ctx, context_reader=ContextReader(fs, storage_backend="sql")) == []


@pytest.mark.parametrize("mode", ["direct", "hierarchical", "graph", "scene", "pipeline"])
@pytest.mark.parametrize("fill", [0, 2])
def test_dreaming_fills_top_k_with_current_agent_units(ctx, mode, fill):
    node = _node(0, "tool")
    units = [{"key": key, "title": "Current " + key, "content": "Current content " + key, "grounding": []}
             for key in ("current-a", "current-b")]
    node.metadata.update(version=2, agent_memory_version=1,
        structured_fields={"tool_name": "SearchDatabase", "units": units},
        agent_memory={"units": {unit["key"]: {"revision": 2} for unit in units}})
    fs = _VisibilityFS([node])
    fs.dreaming_enabled = True
    leaves = [LeafHit(node.uri + "/content.md", 1 - index / 10, 2, category="tool",
        abstract="Indexed " + key, metadata={"unit_key": key, "unit_revision": 1})
        for index, key in enumerate(("obsolete", "current-a", "current-b"))]
    if mode == "graph":
        for hit in (leaves[0], leaves[2]):
            hit.metadata["retrieval_origin"] = "graph_neighbor"
    if mode == "scene":
        leaves[2].metadata["scene_expanded"] = True
    config = RetrievalConfig(expand_hierarchy=mode == "hierarchical", enable_graph_expansion=mode == "graph")

    reader = ContextReader(fs, storage_backend="sql")
    if mode == "pipeline":
        from core.models import IndexRecord
        from providers.embedder.mock_embedder import MockEmbedder
        from providers.vector_index.in_memory_index import InMemoryVectorIndex
        from tests.unit.retrieval.test_pipeline import _build_pipeline

        index = InMemoryVectorIndex(dimension=8)
        index.upsert([IndexRecord(hit.metadata["unit_key"], hit.uri, 2, hit.abstract,
            {"account_id": ctx.account_id, "owner_space": node.owner_space, "context_type": "MEMORY", "category": "tool"},
            {**hit.metadata, "context_type": "MEMORY", "category": "tool"}) for hit in leaves])
        pipeline = _build_pipeline(index, MockEmbedder(dimension=8), config)
        pipeline._context_reader = reader
        result = pipeline.run("Indexed obsolete", ctx, top_k=2, categories=["tool"],
            score_threshold=-1, fill_content_for_top_k=fill, context_type="MEMORY").hits
    else:
        result = ResultRanker(config).assemble(TypedQuery("Current", "MEMORY", [], top_k=2), leaves, None,
            ctx, fill_content_for_top_k=fill, context_reader=reader,
            direct_evidence_reserve=.5 if mode == "scene" else None)

    assert [block.metadata["unit_key"] for block in result] == [unit["key"] for unit in units]
    assert [block.abstract for block in result] == [unit["title"] for unit in units]
    assert all(block.metadata["unit_revision"] == 2 for block in result)
    if fill:
        assert all(unit["content"] in block.content_excerpt for block, unit in zip(result, units))


@pytest.mark.parametrize("expand", [False, True])
@pytest.mark.parametrize("hybrid", [False, True])
@pytest.mark.parametrize("ranker", ["semantic", "metadata_aware"])
@pytest.mark.parametrize("query,expected,timeout,current_when,date_text", [
    ("access token", 1, False, None, None), ("lunch", 0, False, None, None),
    ("access token", 1, True, None, None), ("access token lunch 2026-10-01", 1, False, None, None),
    ("lunch 2026-12-01", 0, False, "2026-12-01", "2026-12-01"),
    ("lunch 2026-12-01", 0, False, "2026-12-01T00:00:00+00:00", "2026-12-01"),
    ("lunch 2026-12-01", 0, False, ["2026-10-01", "2026-12-01"], "2026-12-01"),
    ("lunch 2026-12-01", 0, False, "2026-12-01", "1 December 2026"),
    ("lunch 2026-12-01", 0, False, "2026-12-01", "December 1, 2026"),
    ("lunch 2026-12-01", 0, False, "2026-12-01", "1 Dec 2026"),
])
def test_current_facts_determine_pipeline_relevance(
    ctx, expand, hybrid, ranker, query, expected, timeout, current_when, date_text,
):
    from datetime import UTC, datetime, timedelta

    from commit.dreaming import review
    from core.models import IndexRecord
    from providers.embedder.mock_embedder import MockEmbedder
    from providers.vector_index.in_memory_index import InMemoryVectorIndex
    from tests.unit.retrieval.test_pipeline import _build_pipeline

    class TopicEmbedder(MockEmbedder):
        def _hash_to_vector(self, text):
            if timeout and text == "# Preferences\n- Lunch is vegan.":
                raise TimeoutError("projection embedding request timed out")
            text = text.lower()
            return [float("access" in text or "token" in text), .2 * float("lunch" in text), .4 * float("mfa" in text)]

    nodes = [_node(index) for index in range(2)]
    old = "Access token expires 2026-10-01."
    current = "Lunch is vegan on " + date_text + "." if current_when else "Lunch is vegan."
    nodes[0].content = "# Preferences\n- " + old + "\n- " + current
    nodes[1].content = "# Preferences\n- Use MFA for every access token."
    now = datetime.now(UTC)
    for node in nodes:
        node.overview = "\n".join(line for line in node.content.splitlines() if line.startswith("- "))
        node.metadata.update(version=1, created_at="2026-10-01T00:00:00Z")
        node.metadata["dreaming_review"] = review(node, now)
    nodes[0].metadata["when"] = current_when or "2026-10-01"
    for fact in nodes[0].metadata["dreaming_review"]["facts"].values():
        if old in fact["content"]:
            fact["valid_to"] = (now - timedelta(days=1)).isoformat()
    fs = _VisibilityFS(nodes)
    fs.dreaming_enabled = True
    embedder = TopicEmbedder(dimension=3)
    index = InMemoryVectorIndex(dimension=3)
    index.upsert([IndexRecord(str(i), node.uri + "/content.md", 2, node.content,
        {"account_id": ctx.account_id, "owner_space": node.owner_space, "context_type": "MEMORY", "category": "preference"},
        {"abstract": node.content, "context_type": "MEMORY", "category": "preference",
         "_embedding": embedder.embed_texts([node.content])[0]}) for i, node in enumerate(nodes)])
    pipeline = _build_pipeline(index, embedder, RetrievalConfig(
        expand_hierarchy=expand, hybrid_enabled=hybrid, result_ranker_strategy=ranker))
    pipeline._context_reader = ContextReader(fs, storage_backend="sql")
    assert pipeline._context_reader.read_authorized(nodes[0].uri, ctx).content_excerpt == "# Preferences\n- " + current

    result = pipeline.run(query, ctx, top_k=1, categories=["preference"], score_threshold=.1,
                          fill_content_for_top_k=1, context_type="MEMORY")

    assert [canonical_uri(hit.uri) for hit in result.hits] == [nodes[expected].uri]
    assert (current if expected == 0 else "MFA") in result.hits[0].content_excerpt
    if current_when:
        assert result.hits[0].metadata["when"] == (
            ["2026-12-01"] if isinstance(current_when, list) else current_when)


@pytest.mark.parametrize("threshold,version,mode", [(0, 1, "native"), (.5, 1, "native"),
                                                    (0, 2, "native"), (0, 1, "sqlite_bm25")])
def test_current_facts_determine_agfs_top_k(ctx, threshold, version, mode):
    from datetime import UTC, datetime, timedelta
    import time

    from commit.dreaming import review
    from core.lexical import LexicalHit
    from retrieval.agfs_retriever import AGFSRetrieval

    nodes = [_node(0), _node(1)]
    nodes[0].content = "# Preferences\n- Access token expires 2026-10-01.\n- Lunch is vegan."
    nodes[1].content = "# Preferences\n- Use MFA for every access token lunch."
    if mode == "sqlite_bm25":
        nodes[0].content = "# Preferences\n- " + "Access token lunch " * 12 + "expires 2026-10-01.\n- Lunch is vegan."
        nodes[1].content += " Account guidance stays available."
        for node in nodes:
            node.abstract = " ".join(node.content.splitlines())
    now = datetime.now(UTC)
    for index, node in enumerate(nodes):
        node.overview = "\n".join(line for line in node.content.splitlines() if line.startswith("- "))
        node.metadata["version"] = version if index == 0 else 1
        node.metadata["dreaming_review"] = review(node, now)
    for fact in nodes[0].metadata["dreaming_review"]["facts"].values():
        if "expires" in fact["content"]:
            fact["valid_to"] = (now - timedelta(days=1)).isoformat()

    class SearchFS(_VisibilityFS):
        dreaming_enabled = True

        def read_search_node(self, uri, ctx, max_field_bytes):
            return self.read_node(uri, ctx)

        def list_children_including_inactive(self, uri, ctx):
            root = f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories"
            if uri == root:
                return [root + "/preferences"]
            return list(self.nodes) if uri == root + "/preferences" else []

    class NativeIndex:
        def search(self, query, top_k, filters):
            return [LexicalHit(str(index), score, {"uri": node.uri, "account_id": ctx.account_id,
                "owner_space": node.owner_space, "canonical_revision": 1})
                for index, (node, score) in enumerate(zip(nodes, (.29, .27)))]

    fs = SearchFS(nodes)
    assert ContextReader(fs, storage_backend="agfs").read_authorized(nodes[0].uri, ctx).content_excerpt == (
        "# Preferences\n- Lunch is vegan.")
    pipeline = AGFSRetrieval(fs, RetrievalConfig(),
        fts_ranker="sqlite_bm25" if mode == "sqlite_bm25" else "literal",
        lexical_index=NativeIndex() if mode == "native" else None)
    lookups = []
    try:
        if pipeline.fts is not None:
            candidates = pipeline.fts.candidates

            def observe(*args, **kwargs):
                lookup = candidates(*args, **kwargs)
                lookups.append(lookup)
                return lookup

            pipeline.fts.candidates = observe
            deadline = time.monotonic() + 5
            while True:
                warmed = pipeline.run("access token lunch", ctx, context_type="MEMORY")
                if warmed.trace.stages[0].metrics.get("fts") == "ready":
                    break
                assert time.monotonic() < deadline
                time.sleep(.01)
        result = pipeline.run("access token lunch", ctx, context_type="MEMORY", categories=["preference"],
                              top_k=1, score_threshold=threshold, fill_content_for_top_k=1)
        assert [hit.uri for hit in result.hits] == [nodes[1].uri]
        assert "MFA" in result.hits[0].content_excerpt
        if version == 2:
            assert result.hits[0].score == pytest.approx(.27 / 1.27)
        if lookups:
            assert lookups[-1].uris[0] == nodes[0].uri
    finally:
        if pipeline.fts is not None:
            pipeline.fts.close(5)


@pytest.mark.parametrize("fill", [0, 1])
def test_dreaming_reuses_one_snapshot_to_return_current_evidence(ctx, fill):
    nodes = [_node(0), _node(1)]
    nodes[0].metadata = {
        "version": 2,
        "dreaming_review": {
            "version": 2,
            "facts": {
                "previous": {"abstract": "Old address", "content": "Suzhou", "valid_to": "2020-01-01"},
                "current": {"abstract": "Current address", "content": "Hangzhou"},
            },
        },
    }
    fs = _VisibilityFS(nodes)
    fs.dreaming_enabled = True
    fs.read_nodes = lambda uris, current: {uri: fs.read_node(uri, current) for uri in uris}

    blocks = ResultRanker().assemble(TypedQuery("address", "MEMORY", [], top_k=2), _leaves(nodes),
        None, ctx, fill_content_for_top_k=fill, context_reader=ContextReader(fs))

    assert fs.reads == [node.uri for node in nodes]
    assert [block.abstract for block in blocks] == ["Current address", nodes[1].abstract]
    assert [block.content_excerpt for block in blocks] == ["Hangzhou" if fill else None, None]


@pytest.mark.parametrize("mode", ["vector", "graph", "scene"])
@pytest.mark.parametrize("fill", [0, 1])
@pytest.mark.parametrize("batch", [False, True])
def test_dreaming_returns_current_memory_through_a_merged_alias(ctx, mode, fill, batch):
    from commit.outbox_store import OutboxStore
    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
    from tests.unit.fs.test_agfs_context_fs import _AtomicMemoryAGFSClient, _dreaming_job

    client = _AtomicMemoryAGFSClient()
    client.api_base = f"memory://recall-alias-{mode}-{fill}-{batch}"
    fs = AGFSContextFS(client, dreaming_enabled=True)
    nodes = [_node(index) for index in range(2)]
    for node in nodes:
        node.abstract, node.overview, node.content = "Current beverages", "Tea", "# Preferences\n\n- Tea without sugar."
        node.metadata = {"_expected_version": 0, "routing_key": "beverages"}
        fs.write_node(node, ctx)
    canonical, source = [fs.read_node(node.uri, ctx) for node in nodes]
    hit = _leaves([source])[0]
    if mode == "graph":
        hit.metadata["retrieval_origin"] = "graph_neighbor"
    if mode == "scene":
        hit.metadata["scene_expanded"] = True
    outbox = OutboxStore(client, fs)
    with _dreaming_job(outbox, ctx, "recall-alias", source.uri) as event:
        assert fs.merge_dreaming_duplicate(canonical, source, ctx, event=event, outbox=outbox)
    if not batch:
        fs.read_nodes = None

    result = ResultRanker().assemble(TypedQuery("beverages", "MEMORY", [], top_k=1), [hit], None,
        ctx, fill_content_for_top_k=fill, context_reader=ContextReader(fs),
        direct_evidence_reserve=.5 if mode == "scene" else None)

    assert len(result) == 1
    assert result[0].abstract == canonical.abstract
    assert result[0].metadata["version"] == 2
    assert result[0].content_excerpt == (canonical.content if fill else None)


@pytest.mark.parametrize("fill", [0, 2])
def test_dreaming_reads_one_node_snapshot_for_two_agent_units(ctx, fill):
    node = _node(0, "tool")
    units = [{"key": key, "title": key.title(), "content": "Use " + key, "grounding": []}
             for key in ("cursor", "limit")]
    node.metadata = {"version": 1, "agent_memory_version": 1,
                     "structured_fields": {"tool_name": "Search", "units": units}}
    fs = _VisibilityFS([node])
    fs.dreaming_enabled = True
    fs.read_nodes = lambda uris, current: {uri: fs.read_node(uri, current) for uri in uris}
    hits = [LeafHit(node.uri + "/content.md", 1, 2, category="tool", metadata={"unit_key": unit["key"]})
            for unit in units]

    result = ResultRanker().assemble(TypedQuery("search", "MEMORY", [], top_k=2), hits, None, ctx,
        fill_content_for_top_k=fill, context_reader=ContextReader(fs))

    assert fs.reads == [node.uri]
    assert [block.abstract for block in result] == [unit["title"] for unit in units]
    assert [block.metadata["unit_key"] for block in result] == [unit["key"] for unit in units]
    excerpts = ["Search\n\nCursor\n\nUse cursor", "Search\n\nLimit\n\nUse limit"] if fill else [None, None]
    assert [block.content_excerpt for block in result] == excerpts


@pytest.mark.parametrize("reader", [None, ContextReader(), SimpleNamespace()])
def test_ranker_supports_index_only_readers(ctx, reader):
    leaves = _leaves([_node(0)])
    result = ResultRanker().assemble(TypedQuery("private", "MEMORY", [], top_k=1), leaves,
                                    None, ctx, context_reader=reader)
    assert [block.uri for block in result] == [leaves[0].uri]


def test_visibility_storage_failure_is_not_a_visible_hit(ctx):
    node = _node(0)
    fs = _VisibilityFS([node])

    def unavailable(uri, current_ctx):
        raise RuntimeError("storage unavailable")

    fs.exists = unavailable
    with pytest.raises(RuntimeError, match="storage unavailable"):
        ResultRanker().assemble(TypedQuery("private", "MEMORY", [], top_k=1), _leaves([node]),
            None, ctx, context_reader=ContextReader(fs, storage_backend="sql"))


def test_visibility_reads_stop_when_shared_budget_expires(ctx, monkeypatch):
    from core.errors import OperationDeadlineExceededError
    from core.operation_deadline import operation_deadline_at

    now = [1.0]
    monkeypatch.setattr("core.operation_deadline.monotonic", lambda: now[0])
    nodes = [_node(0), _node(1)]
    fs = _VisibilityFS(nodes)
    exists = fs.exists

    def expiring_exists(uri, read_ctx):
        result = exists(uri, read_ctx)
        now[0] = 3.0
        return result

    fs.exists = expiring_exists
    with operation_deadline_at(2.0), pytest.raises(OperationDeadlineExceededError):
        ResultRanker().assemble(
            TypedQuery("test", "MEMORY", [], top_k=2), _leaves(nodes), None, ctx,
            fill_content_for_top_k=0, context_reader=ContextReader(fs, storage_backend="sql"),
        )
    assert fs.checked == [nodes[0].uri]


def test_native_visibility_prefix_stops_at_shared_deadline(ctx, monkeypatch):
    from core.errors import OperationDeadlineExceededError
    from core.operation_deadline import operation_deadline_at

    now = [1.0]
    monkeypatch.setattr("core.operation_deadline.monotonic", lambda: now[0])
    ranked = [SimpleNamespace(hit=hit) for hit in _leaves([_node(0), _node(1)])]
    checked = []

    def is_visible(uri, read_ctx):
        checked.append(uri)
        now[0] = 3.0
        return True

    reader = SimpleNamespace(uses_dreaming=False, is_visible=is_visible)
    with operation_deadline_at(2.0), pytest.raises(OperationDeadlineExceededError):
        ResultRanker._read_visible_prefix(ranked, 2, 0, reader, ctx)
    assert checked == [ranked[0].hit.uri]
