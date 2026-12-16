"""In-memory graph and retrieval pipeline shared by retrieval and delivery tests."""
from copy import deepcopy
from unittest.mock import Mock

from core.errors import NodeNotFoundError
from core.models import ContextNode, LeafHit, RelationNeighbor, RequestContext, RetrievalConfig, SeedResult, TypedQuery
from retrieval.context_reader import ContextReader
from retrieval.graph_retriever import OneHopRetriever
from retrieval.graph_supplement import GraphSupplement
from retrieval.pipeline import RetrievalPipeline
from retrieval.result_ranker import ResultRanker
from service.graph_service import GraphService

PROFILE = dict(profile_id="test", model="test-embedding", dimension=2,
               representation_version="relation-target-v2")
CTX = RequestContext("acct", "user", "agent", "session", "trace")
ROOT = "ctx://acct/users/user/memories/entities/"


class MemoryFS:
    def __init__(self, nodes):
        self.nodes = nodes
        self.before_read = None
        self.reads = {}

    def read_node(self, uri, ctx):
        self.reads[uri] = self.reads.get(uri, 0) + 1
        if self.before_read:
            self.before_read(uri, self.reads[uri])
        if uri not in self.nodes:
            raise NodeNotFoundError(uri)
        return deepcopy(self.nodes[uri])

    def exists(self, uri, ctx):
        node = self.nodes.get(uri)
        return node is not None and node.metadata.get("status", "active") == "active"


def node(uri, *, context_type="MEMORY", version=1):
    skill = context_type == "SKILL"
    return ContextNode(uri=uri, context_type=context_type, category="tool" if skill else "entity",
        level=3, owner_space="agent:agent" if skill else "user:user", abstract=uri.rsplit("/", 1)[-1],
        overview="Stable overview", content="Original canonical body", metadata={"version": version})


def projection():
    return dict(vector=[1., 0.], embedding_profile=PROFILE["profile_id"], model=PROFILE["model"],
                dimension=2, representation_version=PROFILE["representation_version"],
                source_revision=1, target_revision=1)


def components(*, uris=None, skill_bridge=False, before_edge_return=None):
    a, b, c = uris or (ROOT+"a", ROOT+"b", ROOT+"c")
    if skill_bridge:
        b = "ctx://acct/agents/agent/skills/tool"
    fs = MemoryFS({a: node(a), b: node(b, context_type="SKILL" if skill_bridge else "MEMORY"), c: node(c)})
    reader = ContextReader(fs, storage_backend="sql")
    rows = [dict(source_uri=s, target_uri=t, relation_type="supports", weight=1.,
                 source_revision=1, target_revision=1, edge_projection=projection())
            for s, t in ((a, b), (b, c))]
    relations = Mock()

    def outgoing(uri, ctx, **kwargs):
        result = [RelationNeighbor(uri=e["target_uri"], category=fs.nodes[e["target_uri"]].category,
            reason="Old revision-one relationship", weight=1., relation_type="supports",
            source_revision=1, target_revision=1, edge_projection=projection())
            for e in rows if e["source_uri"] == uri]
        if before_edge_return:
            before_edge_return(fs)
        return result

    relations.get_relation_neighbors.side_effect = outgoing
    relations.get_traversal_neighbors.side_effect = lambda uri, ctx, **kwargs: [
        dict(e) for e in rows if uri in (e["source_uri"], e["target_uri"])]
    service = GraphService(None, relation_reader=relations)
    embedder = Mock()
    embedder.embed_texts.return_value = [[1., 0.]]
    graph = OneHopRetriever(service, embedder=embedder, embedding_profile=PROFILE)
    index = Mock(spec=["get_record"])
    index.get_record.return_value = None
    lane = GraphSupplement(service, reader, index, embedder, PROFILE)
    return fs, reader, graph, lane, embedder, (a, b, c)


def pipeline(reader, graph, lane, embedder, anchor, *, before_assembly=None):
    cfg = RetrievalConfig(enable_graph_expansion=True, expand_hierarchy=False)
    assembly = ResultRanker(cfg)
    if before_assembly:
        original = assembly.assemble

        def assemble(*args, **kwargs):
            before_assembly()
            return original(*args, **kwargs)

        assembly.assemble = assemble
    seed = Mock()
    seed.embedder = embedder
    seed.search.return_value = SeedResult(query_vector=[1., 0.])
    result = RetrievalPipeline(Mock(), seed, None, assembly, cfg, context_reader=reader,
                               graph_retriever=graph, graph_supplement=lane)
    result._run_planner = Mock(return_value=[TypedQuery("fact", "MEMORY", [], top_k=5)])
    result._run_expand = Mock(return_value=[LeafHit(anchor, .9, category="entity",
        content_excerpt="Original ordinary evidence", metadata={"version": 1})])
    return result
