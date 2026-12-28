"""Ranked candidate selection keeps canonical checks within the result budget."""

from types import SimpleNamespace

from core.models import ContextNode, LeafHit, RequestContext, TypedQuery
from retrieval.context_reader import ContextReader
from retrieval.result_ranker import ResultRanker


def test_ranked_selection_checks_the_returned_prefix():
    ctx = RequestContext(account_id="acct", user_id="user", agent_id="agent", session_id="session", trace_id="trace")
    checked = []

    def is_visible(uri, read_ctx):
        assert read_ctx is ctx
        checked.append(uri)
        return True

    hits = [LeafHit(uri=f"ctx://acct/users/user/memories/entity/{i}",
                    score=i / 100, level=2) for i in range(45)]
    result = ResultRanker().assemble(
        TypedQuery(text="memory", context_type="MEMORY", categories=[], top_k=15), hits, None,
        ctx=ctx, context_reader=SimpleNamespace(is_visible=is_visible),
    )

    assert [block.uri for block in result] == [hit.uri for hit in reversed(hits[30:])]
    assert checked == [block.uri for block in result]


def test_scene_selection_retains_direct_and_expanded_quotas():
    ctx = RequestContext(account_id="acct", user_id="user", agent_id="agent", session_id="session", trace_id="trace")
    hits = [LeafHit(uri=f"ctx://acct/users/user/memories/entity/{i}",
                    score=i / 10, level=2, metadata={"scene_expanded": i >= 3})
            for i in range(6)]
    result = ResultRanker().assemble(
        TypedQuery(text="memory", context_type="MEMORY", categories=[], top_k=4), hits, None,
        ctx=ctx, context_reader=SimpleNamespace(is_visible=lambda uri, ctx: True),
        direct_evidence_reserve=0.5,
    )
    assert [block.uri for block in result] == [hits[i].uri for i in (5, 4, 2, 1)]


def test_public_search_fills_ranked_content_in_one_batch():
    ctx = RequestContext("acct", "user", "agent", "session", "trace")
    uris = [f"ctx://acct/users/user/memories/entity/{i}" for i in range(3)]
    nodes = {uri: ContextNode(uri=uri, context_type="MEMORY", category="entity",
                              owner_space="user:user", level=2, abstract=f"Memory {i}",
                              overview=f"Overview {i}", content=f"Full memory {i}",
                              metadata={"version": 2}) for i, uri in enumerate(uris)}
    batches = []

    def read_nodes(keys, read_ctx):
        assert read_ctx is ctx
        batches.append(keys)
        return {uri: nodes[uri] for uri in keys}

    reader = ContextReader(SimpleNamespace(read_nodes=read_nodes, exists=lambda uri, ctx: True))
    hits = [LeafHit(uri=uri, score=0.9 - i / 10, level=2) for i, uri in enumerate(uris)]
    result = ResultRanker().assemble(
        TypedQuery(text="memory", context_type="MEMORY", categories=[], top_k=3),
        hits, None, ctx=ctx, context_reader=reader, fill_content_for_top_k=3,
    )
    assert batches == [uris]
    assert [block.content_excerpt for block in result] == [nodes[uri].content for uri in uris]
    assert [block.metadata["version"] for block in result] == [2, 2, 2]


def test_sql_visibility_batches_nodes_and_retains_ordered_units():
    ctx = RequestContext("acct", "user", "agent", "session", "trace")
    root = "ctx://acct/users/user/memories/entity"
    retired, guide, next_hit = (f"{root}/{i}" for i in range(3))
    calls = []

    class Storage:
        def active_uris(self, keys, context):
            calls.append((keys, context))
            return {guide, next_hit}

    hits = [
        LeafHit(retired, 1.0),
        LeafHit(guide + "/content.md", 0.9, metadata={"unit_key": "batch"}),
        LeafHit(guide, 0.8, metadata={"unit_key": "cursor"}),
        LeafHit(next_hit, 0.7),
    ]
    blocks = ResultRanker().assemble(
        TypedQuery(text="memory", context_type="MEMORY", categories=[], top_k=2),
        hits, None, ctx=ctx, context_reader=ContextReader(Storage(), storage_backend="sql"),
    )

    assert calls == [([retired, guide, next_hit], ctx)]
    assert [(b.uri, b.metadata["unit_key"]) for b in blocks] == [
        (guide + "/content.md", "batch"), (guide, "cursor"),
    ]


def test_batch_visibility_and_graph_hydration_preserve_rank_and_scope():
    ctx = RequestContext("acct", "user", "agent", "session", "trace")
    uris = [f"ctx://acct/users/user/memories/entity/{i}" for i in range(3)]
    calls = []

    class Storage:
        def active_uris(self, keys, context):
            calls.append((keys, context))
            return set(keys[1:])

        def read_nodes(self, keys, context):
            calls.append((keys, context))
            return {key: ContextNode(uri=key, context_type="MEMORY", category="entity",
                                     owner_space="user:user", level=2, abstract=key, overview=key, content=key,
                                     metadata={"version": 3}) for key in keys}

    reader = ContextReader(Storage(), storage_backend="sql")
    hits = [LeafHit(uri=uri, score=1 - i / 10, level=2) for i, uri in enumerate(uris)]
    result = ResultRanker().assemble(
        TypedQuery(text="memory", context_type="MEMORY", categories=[], top_k=2),
        hits, None, ctx=ctx, context_reader=reader,
    )
    assert [block.uri for block in result] == uris[1:]
    blocks = reader.read_authorized_many(uris + uris, ctx)
    assert list(blocks) == uris
    assert calls == [(uris, ctx), (uris, ctx)]
    assert [b.metadata["version"] for b in blocks.values()] == [3, 3, 3]


def test_sql_reader_honors_scalar_overrides_and_explicit_batch_methods():
    storage = SimpleNamespace(active_uris=lambda keys, ctx: set(keys), read_nodes=lambda keys, ctx: {})

    class CustomReader(ContextReader):
        def is_visible(self, uri, ctx):
            return uri.endswith("/visible")

        def read_authorized(self, uri, ctx, *, unit_key=None):
            return super().read_authorized(uri, ctx, unit_key=unit_key)

    class BatchReader(CustomReader):
        def visible_uris(self, uris, ctx):
            return {uri for uri in uris if self.is_visible(uri, ctx)}

        def read_authorized_many(self, uris, ctx):
            return {uri: self.read_authorized(uri, ctx) for uri in uris}

    class Grandchild(BatchReader):
        def is_visible(self, uri, ctx):
            return uri.endswith("/public")

        def read_authorized(self, uri, ctx, *, unit_key=None):
            return super().read_authorized(uri, ctx, unit_key=unit_key)

    reader = CustomReader(storage, storage_backend="sql")
    assert (reader.supports_batch_visibility, reader.supports_batch_read) == (False, False)
    batch = BatchReader(storage, storage_backend="sql")
    assert (batch.supports_batch_visibility, batch.supports_batch_read) == (True, True)
    grandchild = Grandchild(storage, storage_backend="sql")
    assert (grandchild.supports_batch_visibility, grandchild.supports_batch_read) == (False, False)
