"""Real Flask/worker lifecycle with offline AGFS/model and in-process HTTP.

Deterministic wake scheduling runs real run_once; production scheduling, network
transport and cross-process recovery are outside this test's boundary.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from types import SimpleNamespace

import httpx
import pytest

pytest.importorskip("deepagents")

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Overwrite

import fs.agfs_adapter.agfs_context_fs as agfs_module
import plugins.deepagents.middleware as middleware_module
import retrieval.pipeline as retrieval_module
import server.app as app_module
import server.memory_service as service_module
from commit.outbox_store import OutboxStore
from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
from fs.agfs_adapter.agfs_trace_store import AGFSTraceEventStore
from plugins.deepagents import OGMemoryMiddleware
from providers.embedder.mock_embedder import MockEmbedder
from providers.unified_config import OgMemConfig
from providers.vector_index.in_memory_index import InMemoryVectorIndex
from server.memory_service import MemoryService
from service.extraction_recovery_discovery import AGENT_TURN_TASK
from session.archive_store import SessionArchiveStore
from tests.unit.server.test_agent_memory import ExtractionLLM, _MemoryAGFS

FACT = "The documented API accepts at most 100 items per batch."


class CaptureLLM(ExtractionLLM):
    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def complete_with_tools(self, prompt, tools, tool_choice, **kwargs):
        if any(tool["name"] == "extract_entity" for tool in tools):
            self.calls.append(("extract_entity", prompt))
            self.entered.set()
            assert self.release.wait(10), "test must release the extraction barrier"
            return [{"tool": "extract_entity", "input": {
                "object_name": "Batch API", "scope_ref": "", "routing_key": "batch_api",
                "abstract": FACT, "overview": "- " + FACT,
                "content": "# Batch API\n\n" + FACT, "confidence": .99,
            }}]
        return super().complete_with_tools(prompt, tools, tool_choice)


@pytest.fixture
def capture_rig(monkeypatch, request):
    with ExitStack() as cleanup:
        reads = cleanup.enter_context(ThreadPoolExecutor(max_workers=8, thread_name_prefix="capture-reads"))
        for module, attribute in [(service_module, "_COMPOSE_SEARCH_POOL"),
                                  (retrieval_module, "_SEED_POOL"), (agfs_module, "_NODE_READS")]:
            monkeypatch.setattr(module, attribute, reads)
        client = _MemoryAGFS()
        fs = AGFSContextFS(client)
        archive = SessionArchiveStore(fs)
        outbox = OutboxStore(client, fs)
        llm = CaptureLLM()
        service = MemoryService(config=OgMemConfig(
            storage_backend="agfs", extraction_mode="fast", after_turn_threshold=400,
            session_state_bridge_enabled=False, directory_summary_enabled=False,
            rolling_compress_enabled=False, index_workers=0, embedding_provider="mock",
            agent_memory_enabled=True, role_control_enabled=False,
            account_id="capture-account", user_id="alice", agent_id="assistant",
        ))
        def shutdown():
            assert service.shutdown(join_timeout=5)
        cleanup.callback(shutdown)
        service._get_agfs_client = lambda: client
        service._get_context_fs = lambda: fs
        service._get_archive_store = lambda: archive
        service._get_outbox_store = lambda _fs: outbox
        service._trace_event_store = AGFSTraceEventStore(client=client)
        service._vector_index = service._projection_index = InMemoryVectorIndex(dimension=16)
        service._embedder = MockEmbedder(16)
        service.get_llm = lambda: llm
        manager = service.get_session_manager()
        manager._get_context_fs = lambda: fs
        manager._get_archive_store = lambda: archive
        manager._archive_store_required = True
        ctx = service.build_context({"sessionId": "capture-session"})
        monkeypatch.setattr(app_module, "_service", service)
        monkeypatch.setattr(middleware_module, "get_config", lambda: {"configurable": {"thread_id": "capture-session"}})
        pool = cleanup.enter_context(ThreadPoolExecutor(max_workers=2, thread_name_prefix="deepagents-e2e"))
        cleanup.callback(llm.release.set)
        workers = []

        def schedule(ctx, task):
            assert task["id"] == AGENT_TURN_TASK
            workers.append(pool.submit(service._extraction_retry.run_once, ctx, task["id"]))

        service._extraction_retry.wake = schedule
        observations = []

        def bridge(request):
            response = app_module.app.test_client().post(
                request.url.path, json=json.loads(request.content), headers=dict(request.headers))
            observations.append((request.url.path, json.loads(request.content), response.status_code, response.get_json()))
            return httpx.Response(response.status_code, json=response.get_json())

        transport = httpx.MockTransport(bridge)
        sync_client = cleanup.enter_context(httpx.Client(transport=transport))
        async_client = httpx.AsyncClient(transport=transport)
        cleanup.callback(lambda: asyncio.run(async_client.aclose()))
        memory = OGMemoryMiddleware(account_id="capture-account", user_id="alice", agent_id="assistant",
                                    auto_recall=False, client=sync_client, async_client=async_client,
                                    **({"fail_open": False} | getattr(request, "param", {})))
        yield SimpleNamespace(service=service, client=client, archive=archive, outbox=outbox, ctx=ctx,
                              llm=llm, memory=memory, pool=pool, workers=workers, observations=observations)


def _hook(memory, name, asynchronous, state):
    hook = getattr(memory, ("a" if asynchronous else "") + name)
    return asyncio.run(hook(state, None)) if asynchronous else hook(state, None)


def _turn(rig, asynchronous):
    state = {"messages": [HumanMessage(content=FACT * 80, id="user")]}
    update = _hook(rig.memory, "before_agent", asynchronous, state)
    state.update({key: value.value if isinstance(value, Overwrite) else value for key, value in update.items()})
    state["messages"].append(AIMessage(id="model", content="I will inspect the API docs.", tool_calls=[
        {"id": "call", "name": "read_file", "args": {"path": "api.md"}}]))
    state["ogmemory_trace"].extend(_hook(rig.memory, "after_model", asynchronous, state)["ogmemory_trace"])
    state["messages"].extend([
        ToolMessage(content=FACT, id="tool", tool_call_id="call", name="read_file"),
        AIMessage(content="Use batches of at most 100 and verify each response.", id="final"),
    ])
    return state


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("capture_rig", [{"wait": False}], indirect=True)
def test_async_capture_projects_and_recalls(capture_rig, asynchronous, caplog, monkeypatch):
    rig = capture_rig
    state = _turn(rig, asynchronous)
    with caplog.at_level(logging.WARNING):
        request = rig.pool.submit(_hook, rig.memory, "after_agent", asynchronous, state)
        try:
            assert rig.llm.entered.wait(5), "real extraction must reach the fake model"
            request.result(timeout=2)
            path, payload, status, result = rig.observations[-1]
            assert path == "/api/v1/after_turn" and payload["wait"] is False
            assert payload["forceExtract"] is False
            assert [m["content"] for m in payload["messages"]] == [
                FACT * 80, "I will inspect the API docs.", FACT,
                "Use batches of at most 100 and verify each response."]
            assert payload["clientRequestId"]
            trace = payload["traceMessages"]
            assert [m["role"] for m in trace] == ["user", "assistant", "tool", "assistant"]
            assert trace[1]["tool_calls"][0]["id"] == trace[2]["tool_call_id"] == "call"
            assert rig.service._cfg.after_turn_threshold == 400
            assert rig.service._estimate_tokens(payload["messages"]) > 400 and result["pending_tokens"] > 400
            assert status == 202 and result["accepted"] is True
            assert result["source_status"] == "BUFFERED"
            assert result["trace_captured"] is True and result["trace_status"] == "CAPTURED"
            assert not rig.llm.release.is_set()
            assert rig.workers and not rig.workers[0].done()
        finally:
            rig.llm.release.set()
            request.result(timeout=10)
        assert rig.workers[0].result(timeout=10) == 0
        ctx = rig.ctx
        for _ in range(4):
            stats = rig.service.drain_outbox_sync(account_id=ctx.account_id)
            assert stats.get("failed", 0) == 0 and "error" not in stats
            assert stats.get("moved_to_dlq", 0) == 0
            if not rig.outbox.list_pending(ctx.account_id):
                break
        assert rig.outbox.list_pending(ctx.account_id) == []
        assert not [path for path in rig.client.files if "/dlq/" in path]
        assert len(rig.archive.list_archives(ctx.session_id, ctx)) == 1
        assert {"review_agent_memory", "summarize_agent_memory"} <= {name for name, _ in rig.llm.calls}
        # A new session excludes replaying this session's archive/buffer as recall proof.
        rig.memory.auto_recall = True
        monkeypatch.setattr(middleware_module, "get_config", lambda: {"configurable": {"thread_id": "recall-session"}})
        recalled = _hook(rig.memory, "before_agent", asynchronous,
                         {"messages": [HumanMessage(content="What is the batch limit for the API?", id="recall-input")]})
        assert FACT in recalled["ogmemory_context"]
        compose = rig.observations[-1]
        assert compose[0] == "/api/v1/compose" and compose[2] == 200
        assert FACT in compose[3]["retrievedEvidence"]
        assert "batch_api" in compose[3]["retrievedEvidence"]
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("capture_rig", [{}, {"fail_open": True}], indirect=True)
def test_default_wait_archives_locally_without_write_api(capture_rig, asynchronous, monkeypatch, caplog):
    rig = capture_rig
    monkeypatch.setattr(MemoryService, "get_write_api", lambda self: None)
    state = _turn(rig, asynchronous)
    if rig.memory.fail_open:
        _hook(rig.memory, "after_agent", asynchronous, state)
        assert any(record.name == "plugins.deepagents.middleware" and record.levelno == logging.WARNING
                   and record.getMessage() == "oGMemory after_turn failed (ValueError); continuing agent"
                   for record in caplog.records)
    else:
        # Local archival succeeds, but strict clients still reject error=null.
        with pytest.raises(ValueError, match="rejected"):
            _hook(rig.memory, "after_agent", asynchronous, state)
    assert len(rig.observations) == 1
    path, payload, status, result = rig.observations[0]
    assert path == "/api/v1/after_turn" and payload["wait"] is True and status == 202
    assert result["ok"] is True and result["archived"] is True
    assert "error" in result and result["error"] is None
    assert result["trace_captured"] is True and result["trace_status"] == "CAPTURED"
    assert rig.service.get_session_manager().get_or_create(rig.ctx.session_id, ctx=rig.ctx).messages == []
    archives = rig.archive.list_archives(rig.ctx.session_id, rig.ctx)
    assert len(archives) == 1
    archived = rig.archive.read_archive(rig.ctx.session_id, archives[0].archive_id, rig.ctx)
    assert [m["content"] for m in archived.messages] == [m["content"] for m in payload["messages"]]
    assert len({m["id"] for m in archived.messages}) == len(payload["messages"])
    assert not rig.workers and not rig.llm.calls


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("capture_rig", [{"wait": False}], indirect=True)
def test_async_write_api_unavailable_is_not_accepted(capture_rig, asynchronous, monkeypatch):
    rig = capture_rig
    monkeypatch.setattr(MemoryService, "get_write_api", lambda self: None)
    state = _turn(rig, asynchronous)
    with pytest.raises(httpx.HTTPStatusError):
        _hook(rig.memory, "after_agent", asynchronous, state)
    assert len(rig.observations) == 1
    path, payload, status, result = rig.observations[0]
    assert path == "/api/v1/after_turn" and payload["wait"] is False
    assert status == 503 and result.get("accepted") is not True
    assert rig.archive.list_archives(rig.ctx.session_id, rig.ctx) == []
    assert not rig.workers and not rig.llm.calls
