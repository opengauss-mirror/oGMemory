"""Paused graph tasks and utility rebuilds have distinct readiness rules."""
from unittest.mock import Mock

import pytest

from commit.sql_outbox_store import SQLOutboxStore
from core.models import RequestContext
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService


@pytest.mark.parametrize("graph", [False, True])
@pytest.mark.parametrize("ordinary_pending,ordinary_failed", [(0, 0), (1, 0), (0, 1)])
def test_paused_graph_does_not_block_readiness_but_ordinary_work_does(
    monkeypatch, graph, ordinary_pending, ordinary_failed,
):
    service = MemoryService(config=OgMemConfig(provider="mock", vector_db_type="memory"))
    outbox = SQLOutboxStore.__new__(SQLOutboxStore)
    outbox.count_unfinished = Mock(side_effect=lambda account, **kwargs: {
        "total": ordinary_pending + int("PROJECT_GRAPH" not in kwargs.get("exclude_event_types", [])),
        "failed": ordinary_failed,
    })
    monkeypatch.setattr(service, "_get_context_fs", lambda: Mock())
    monkeypatch.setattr(service, "_get_outbox_store", lambda _: outbox)
    monkeypatch.setattr(service, "_graph_enabled", lambda: graph)
    ctx = RequestContext("account", "user", "agent", "session", "trace")
    assert service._code_workspace_index_visible(ctx) is (
        not graph and ordinary_pending == ordinary_failed == 0)
    excluded = ["ASSESS_TRACE", "REBUILD_UTILITY"] + ([] if graph else ["PROJECT_GRAPH"])
    outbox.count_unfinished.assert_called_once_with("account", exclude_event_types=excluded)


@pytest.mark.parametrize("graph,pending,failed,idle", [
    (False, 0, 0, True), (True, 0, 0, False),
    (False, 1, 0, False), (False, 0, 1, False),
])
def test_wait_ignores_feedback_and_paused_graph_without_hiding_public_counts(monkeypatch, graph, pending, failed, idle):
    service = MemoryService(config=OgMemConfig(provider="mock", vector_db_type="memory"))
    outbox = SQLOutboxStore.__new__(SQLOutboxStore)
    outbox.count_unfinished = Mock(side_effect=lambda account_id, **kwargs: {
        "total": pending + sum(t not in kwargs.get("exclude_event_types", [])
                               for t in ("PROJECT_GRAPH", "ASSESS_TRACE")),
        "failed": failed,
    })
    monkeypatch.setattr(service, "_get_context_fs", lambda: Mock())
    monkeypatch.setattr(service, "_get_outbox_store", lambda _: outbox)
    monkeypatch.setattr(service, "_graph_enabled", lambda: graph)
    ctx = RequestContext("account", "user", "agent", "session", "trace")
    assert service._wait_for_outbox_idle(ctx, timeout_seconds=0)["idle"] is idle
    outbox.count_unfinished.assert_called_once_with(
        account_id="account", exclude_event_types=["ASSESS_TRACE", "REBUILD_UTILITY"] + ([] if graph else ["PROJECT_GRAPH"]))
    assert service._count_outbox_unfinished(ctx) == {"total": pending + 2, "failed": failed}
    assert outbox.count_unfinished.call_args.kwargs == {"account_id": "account"}
