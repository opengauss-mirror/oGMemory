"""In-memory recall service with caller-supplied tool units and feedback sink."""

from types import SimpleNamespace

from core.models import ContextNode, RequestContext, RetrievedBlock, SearchMemoryResult
from providers.unified_config import OgMemConfig
from retrieval.context_reader import ContextReader
from server.memory_service import MemoryService
from session.models import SessionWindowState


def recall_scenario(account_id, store, *, scores, revision, query, content):
    ctx = RequestContext(account_id, "user", "bot", "session", "trace")
    units = [{"key": key, "title": key.title(), "content": f"{content} {key}", "grounding": []}
             for key in scores]
    node = ContextNode(
        f"ctx://{account_id}/agents/bot/memories/tool_units/export", "MEMORY", "tool", 4, "agent:bot",
        "Export", "", "", {"created_at": "2026-09-01T00:00:00Z", "agent_memory_version": 1,
        "structured_fields": {"tool_name": "export", "units": units},
        "agent_memory": {"units": {unit["key"]: {"revision": revision} for unit in units}}},
    )
    fs = SimpleNamespace(read_node=lambda uri, ctx: node)
    reader = ContextReader(fs)
    hits = [RetrievedBlock(node.uri, category=node.category, owner_space=node.owner_space,
                           metadata={"unit_key": unit["key"], "unit_revision": 2},
                           score=scores[unit["key"]], abstract=unit["title"])
            for unit in units]

    def search_memory(query, ctx, **kwargs):
        if kwargs.get("categories") == ["session_summary"]:
            return SearchMemoryResult(request_id=ctx.trace_id + "-summary")
        return SearchMemoryResult(request_id=ctx.trace_id + "-main", hits=hits.copy())

    service = MemoryService(config=OgMemConfig(prefetch_enabled=True, feedback_observation_enabled=True))
    service._get_feedback_store = lambda: store
    service._get_context_fs = lambda: fs
    service.get_read_api = lambda: SimpleNamespace(
        read_memory=reader.read, read_memories=reader.read_many, search_memory=search_memory,
        prepare_query_vector=lambda query, **kwargs: [1.0])
    service._read_profile = lambda ctx: ""
    service._collect_archives = lambda *args: ([], [])
    service._get_session_state = lambda *args, **kwargs: SessionWindowState()
    params = {"_ctx": ctx, "query": query, "run_id": "run", "attempt_id": "attempt-1",
              "include_feedback_ids": True}
    return service, params, store, node, hits
