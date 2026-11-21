from unittest.mock import Mock

import pytest

from core.models import ContextNode, RequestContext
from providers.unified_config import OgMemConfig
from server import mcp_resources
from server.mcp_tools import read_memory
from server.memory_service import MemoryService
from tests.unit.commit.test_memory_identity import MemoryFS


@pytest.mark.parametrize("category,directory", [("preference", "preferences"), ("case", "cases")])
@pytest.mark.parametrize("route", ["tool", "resource"])
def test_mcp_reads_project_each_node_once(category, directory, route, monkeypatch):
    ctx = RequestContext("account", "alice", "agent", "session", "trace")
    fs = MemoryFS()
    fs.dreaming_enabled = True
    uri = f"ctx://account/users/alice/memories/{directory}/fact"
    fs.write_node(ContextNode(uri, "MEMORY", category, 4, ctx.user_space_name(), "Verified fact", "Fact",
                              "Verified fact", {}), ctx)
    service = MemoryService(config=OgMemConfig(provider="mock", embedding_provider="mock",
                                              vector_db_type="memory", index_workers=0))
    service._get_context_fs = lambda: fs
    project = Mock(wraps=mcp_resources.project_active_memory)
    monkeypatch.setattr(mcp_resources, "project_active_memory", project)
    external = mcp_resources.internal_to_external_uri(uri, category=category)

    try:
        result = (read_memory(service, uri=external, request_context=ctx) if route == "tool"
                  else mcp_resources.render_item_resource(service, external, ctx))
    finally:
        service.shutdown()

    assert result["content"] == "Verified fact"
    assert project.call_count == 1
