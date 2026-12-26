"""Real MemoryService compaction-wait, recovery, and dispose-checkpoint tests."""

import json
import logging
import sys
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock

import pytest

from core.errors import LLMTransientError
from core.models import RequestContext
from plugins.qwenpaw import client as adapter
from plugins.qwenpaw import flush
from service.lifecycle_checkpoint import lifecycle_kind
from tests.unit.qwenpaw_plugin.conftest import TEST_MEMORY_URL, isolate_qwenpaw_client_env
from tests.unit.qwenpaw_plugin.service_transport import COMPACT, TURN, WAIT, real_service_transport
from tests.unit.server import test_extraction_batch_recovery as recovery


@pytest.fixture(autouse=True)
def _fast_compact_wait_poll(monkeypatch):
    monkeypatch.setattr(adapter, "COMPACT_WAIT_POLL_INTERVAL", 0.005)


@pytest.fixture
async def service_client(qwenpaw_real_service_env):
    clients = []
    def create(service, ctx):
        transport, calls = real_service_transport(service)
        clients.append(adapter.MemoryClient({"endpoint": qwenpaw_real_service_env, "write_timeout_seconds": 1.0}, transport=transport))
        return clients[-1], {"accountId": ctx.account_id, "userId": ctx.user_id, "agentId": ctx.agent_id, "sessionId": ctx.session_id}, calls
    yield create
    for client in clients:
        await client.close()


async def test_real_service_wait_skips_unfinished_outbox_without_draining(service_client):
    ctx, fs, state = RequestContext("test-account", "alice", "qwenpaw", "session-outbox", "outbox-wait"), recovery.MemoryFS(), {"pending": [], "compact_pending": True}
    service, _, _ = recovery.setup_service(fs, ctx, entries=[recovery.candidate(body="Remember tea.")])
    service._cfg.after_turn_threshold = 10000
    service.after_turn({"sessionId": ctx.session_id, "clientRequestId": "turn-1", "messages": [{"role": "user", "content": "Remember tea."}], "_ctx": ctx})
    outbox = Mock(count_unfinished=Mock(return_value={"pending": 2, "processing": 0, "failed": 0, "total": 2, "supported": True}))
    service._get_context_fs, service._get_outbox_store = Mock(return_value=fs), Mock(return_value=outbox)
    service.drain_outbox_sync = Mock(return_value={})
    orig_wait, wait_drains = service.wait_until_idle, []
    def record_wait(params):
        before = service.drain_outbox_sync.call_count
        try:
            return orig_wait(params)
        finally:
            wait_drains.append(service.drain_outbox_sync.call_count - before)
    service.wait_until_idle = record_wait
    client, identity, calls = service_client(service, ctx)
    await flush.flush_pending(client, identity, state)
    assert [call.path for call in calls] == [WAIT, COMPACT] and 0 < calls[0].request_body["timeoutSeconds"] <= 1.0
    assert calls[0].request_body["drainOutbox"] is False and calls[0].request_body["waitOutbox"] is False
    assert calls[0].response_body["idle"] is True and calls[0].response_body["outbox"] == {"skipped": True} and calls[1].response_body["compacted"] is True
    assert state == {"pending": []} and wait_drains == [0] and not outbox.count_unfinished.called
    assert service._count_outbox_unfinished(ctx)["pending"] == 2 and [n.content for n in recovery.nodes(fs, "event")] == ["Remember tea."]


async def test_real_service_compaction_recovery_resumes_then_flushes_next_turn(service_client, caplog):
    ctx, fs, available, state = RequestContext("test-account", "alice", "qwenpaw", "session-1", "compact-recovery"), recovery.MemoryFS(), False, {"pending": [], "compact_pending": True}
    def extract(**kwargs):
        if not available:
            raise LLMTransientError("Extraction service recovering")
        return [replace(recovery.candidate(body="Atlas ships Thursday."), provenance_ids=[f"prov:1:archive:{kwargs['archive_id']}:msg-one"])]
    service, _, manager = recovery.setup_service(fs, ctx, extract=extract)
    service._cfg.after_turn_threshold = 10000
    service.after_turn({"sessionId": ctx.session_id, "clientRequestId": "original", "messages": [{"role": "user", "content": "Atlas ships Thursday."}], "_ctx": ctx})
    client, identity, calls = service_client(service, ctx)
    with caplog.at_level(logging.WARNING, logger=flush.logger.name):
        await flush.flush_pending(client, identity, state)
    assert [call.path for call in calls] == [WAIT, COMPACT]
    assert calls[1].status_code == 503 and calls[1].response_body["ok"] is False
    assert calls[1].response_body["error_detail"]["code"] == "MODEL_TEMPORARILY_UNAVAILABLE"
    assert calls[1].response_body["retry_action"] == "retry_same_request"
    assert state == {"pending": [], "compact_retry": True} and lifecycle_kind(manager.get_or_create(ctx.session_id, ctx=ctx)) == "compaction"
    assert any("HTTPStatusError" in record.getMessage() for record in caplog.records)
    state, available = json.loads(json.dumps(state)), True
    state["pending"].append({"clientRequestId": "next-turn", "messages": [{"role": "user", "content": "Continue."}]})
    await flush.flush_pending(client, identity, state)
    assert [call.path for call in calls] == [WAIT, COMPACT, WAIT, COMPACT, TURN]
    assert calls[2].response_body["reason"] == "lifecycle_recovery_pending" and calls[2].response_body["retryable"] is True
    assert calls[3].response_body["compacted"] is True and calls[4].response_body["status"] == "accumulating"
    assert state == {"pending": []} and lifecycle_kind(manager.get_or_create(ctx.session_id, ctx=ctx)) is None and [n.content for n in recovery.nodes(fs, "event")] == ["Atlas ships Thursday."]


async def test_real_service_dispose_checkpoint_stops_without_spinning_or_corrupting(service_client, caplog):
    ctx, fs, state = RequestContext("lifecycle-test", "reader", "agent", "session-dispose", "proof"), recovery.CommitThenFailFS(), {"pending": [], "compact_pending": True}
    service, _, manager = recovery.setup_service(fs, ctx)
    service._get_context_fs, service._get_archive_store, manager._get_llm = Mock(return_value=fs), Mock(return_value=None), lambda: None
    manager.add_message(ctx.session_id, "user", "I repaired the receiver. " * 40, ctx, message_id="msg-one")
    assert service.dispose({"sessionId": ctx.session_id, "_ctx": ctx})["flushed"] is False
    settled = service.wait_until_idle({"sessionId": ctx.session_id, "_ctx": ctx, "timeoutSeconds": 3, "drainOutbox": False, "waitOutbox": False})
    buf, before = manager.get_or_create(ctx.session_id, ctx=ctx), (deepcopy(recovery.nodes(fs, "state")), deepcopy(recovery.nodes(fs, "event")))
    assert settled["idle"] is False and settled["reason"] == "lifecycle_recovery_pending" and settled["retryable"] is False and lifecycle_kind(buf) == "dispose"
    client, identity, calls = service_client(service, ctx)
    with caplog.at_level(logging.WARNING, logger=flush.logger.name):
        await flush.flush_pending(client, identity, state)
    assert [call.path for call in calls] == [WAIT] and calls[0].response_body["idle"] is False and calls[0].response_body["retryable"] is False
    assert any("CompactionWaitError" in record.getMessage() for record in caplog.records)
    assert state == {"pending": [], "compact_retry": True} and lifecycle_kind(buf) == "dispose" and (recovery.nodes(fs, "state"), recovery.nodes(fs, "event")) == before


def test_real_service_transport_fails_fast_when_flask_missing(monkeypatch):
    for name in ("flask", *(m for m in list(sys.modules) if m.startswith("flask."))):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.delitem(sys.modules, "server.app", raising=False)
    with pytest.raises(ModuleNotFoundError) as exc_info:
        real_service_transport(object())
    assert exc_info.value.name == "flask" and "flask" in str(exc_info.value)


async def test_real_service_env_isolation_clears_polluted_client_vars(monkeypatch):
    for name, value in {
        "OG_MEMORY_URL": "https://polluted.example.com/prefix", "OGMEMORY_URL": "https://legacy.example.com/old", "OG_AUTH_ACCOUNT_ID": "bad-acct", "OGMEMORY_ACCOUNT_ID": "bad-acct-old", "OG_AUTH_USER_ID": "bad-user", "OGMEMORY_USER_ID": "bad-user-old",
        "OG_AUTH_AGENT_ID": "bad-agent", "OGMEMORY_AGENT_ID": "bad-agent-old", "OG_AUTH_API_KEY": "bad-key", "OGMEMORY_API_KEY": "bad-key-old",
        "OGMEMORY_TIMEOUT_SECONDS": "999", "OGMEMORY_COMPOSE_TIMEOUT_SECONDS": "99", "OGMEMORY_BOOTSTRAP_TIMEOUT_SECONDS": "99", "OGMEMORY_TRACE_TIMEOUT_SECONDS": "99", "OGMEM_TRACE_CAPTURE_CONTENT": "false",
    }.items():
        monkeypatch.setenv(name, value)
    ctx, identity = RequestContext("test-account", "alice", "qwenpaw", "session-env", "env-isolation"), {"accountId": "test-account", "userId": "alice", "agentId": "qwenpaw", "sessionId": "session-env"}
    transport, calls = real_service_transport(recovery.setup_service(recovery.MemoryFS(), ctx)[0])
    dirty = adapter.MemoryClient({"endpoint": TEST_MEMORY_URL, "write_timeout_seconds": 1.0}, transport=transport)
    client = adapter.MemoryClient({"endpoint": isolate_qwenpaw_client_env(monkeypatch), "write_timeout_seconds": 1.0}, transport=transport)
    try:
        await dirty.post(WAIT, identity, {"timeoutSeconds": 1.0, "drainOutbox": False, "waitOutbox": False})
        result = await client.post(WAIT, identity, {"timeoutSeconds": 1.0, "drainOutbox": False, "waitOutbox": False})
        assert dirty.url == "https://polluted.example.com/prefix" and dirty.account == "bad-acct" and dirty.key == "bad-key" and "idle" not in calls[0].response_body
        assert (client.url, client.account, client.user, client.agent, client.key, client.write_timeout, client.compose_timeout, client.bootstrap_timeout, client.trace_timeout, client.capture_content) == (TEST_MEMORY_URL, "default", "", "", "", 1.0, 5.0, 5.0, 3.0, True)
        assert [c.path for c in calls] == [f"/prefix{WAIT}", WAIT] and calls[1].status_code == 200 and calls[1].response_body["idle"] is True and result["idle"] is True
    finally:
        await dirty.close()
        await client.close()
