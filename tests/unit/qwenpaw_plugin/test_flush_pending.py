"""Compaction wait ordering, loop-deadline budgets, and failure retention tests."""

import asyncio
import json
import logging
import time
from inspect import isawaitable

import httpx
import pytest

from plugins.qwenpaw import client as adapter
from plugins.qwenpaw import flush

IDENTITY = {"accountId": "account", "userId": "user", "agentId": "agent", "sessionId": "s"}
BATCH = {"clientRequestId": "turn", "messages": [{"role": "user", "content": "Remember tea."}]}
WAIT, COMPACT, TURN = "/api/v1/call/wait_until_idle", "/api/v1/compact", "/api/v1/after_turn"


@pytest.fixture
async def make_client(monkeypatch):
    monkeypatch.delenv("OGMEMORY_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setattr(adapter, "COMPACT_WAIT_POLL_INTERVAL", 0.005)
    clients = []
    def create(reply=None, timeout=2.0):
        calls = []
        async def handle(request):
            calls.append(request)
            data = reply(request) if reply else {"ok": True, "idle": True}
            return httpx.Response(200, json=await data if isawaitable(data) else data)
        clients.append(adapter.MemoryClient({"write_timeout_seconds": timeout}, transport=httpx.MockTransport(handle)))
        return clients[-1], calls
    yield create
    await asyncio.gather(*(c.close() for c in clients))


async def test_normal_turn_and_compaction_ordering_contract(make_client):
    client, calls = make_client()
    state = {"pending": [BATCH]}
    await flush.flush_pending(client, IDENTITY, state)
    assert [r.url.path for r in calls] == [TURN] and state == {"pending": []}
    assert json.loads(calls[0].content) == {**IDENTITY, **BATCH}
    calls.clear()
    state, checkpoints = {"pending": [BATCH], "compact_retry": True, "compact_pending": True}, []
    async def checkpoint():
        checkpoints.append((len(calls), {**state, "pending": list(state["pending"])}))
    await flush.flush_pending(client, IDENTITY, state, checkpoint)
    assert [r.url.path for r in calls] == [WAIT, COMPACT, TURN, WAIT, COMPACT] and state == {"pending": []}
    assert checkpoints == [(3, {"pending": [], "compact_retry": True})]


async def test_wait_polls_agent_extraction_and_allows_retryable_recovery(make_client):
    busy = {"idle": False, "reason": "agent_extraction_pending", "retryable": True}
    replies = iter([busy, busy, {"idle": True}, {"idle": False, "reason": "lifecycle_recovery_pending", "retryable": True}])
    client, calls = make_client(lambda r: next(replies) if r.url.path == WAIT else {"ok": True})
    state = {"pending": [], "compact_retry": True, "compact_pending": True}
    await flush.flush_pending(client, IDENTITY, state)
    assert [r.url.path for r in calls] == [WAIT, WAIT, WAIT, COMPACT, WAIT, COMPACT] and state == {"pending": []}
    for req in [r for r in calls if r.url.path == WAIT]:
        body = json.loads(req.content)
        assert body["drainOutbox"] is False and body["waitOutbox"] is False
        assert 0 < body["timeoutSeconds"] <= 2.0 and req.extensions["timeout"]["read"] == pytest.approx(body["timeoutSeconds"])


@pytest.mark.parametrize(("outcome", "timeout", "match", "state_in"), [
    ({"idle": False, "reason": "agent_extraction_pending", "retryable": True}, 0.04, "timed out", {"pending": [], "compact_pending": True}),
    ({"idle": False, "reason": "lifecycle_recovery_pending", "retryable": False}, 1.0, "not retryable", {"pending": [BATCH], "compact_retry": True}),
    (httpx.ReadTimeout("timeout"), 1.0, "timed out", {"pending": [BATCH], "compact_retry": True}),
    ("stall", 0.04, "timed out", {"pending": [], "compact_retry": True}),
    ("overrun", 0.04, "timed out", {"pending": [], "compact_pending": True}),
])
async def test_wait_failures_raise_and_retain_state(make_client, caplog, outcome, timeout, match, state_in):
    assert not issubclass(adapter.CompactionWaitError, (TimeoutError, httpx.HTTPError))
    async def reply(_):
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == "overrun":
            time.sleep(0.08)
            return {"idle": True}
        return await asyncio.Event().wait() if outcome == "stall" else outcome
    client, calls = make_client(reply, timeout=timeout)
    with pytest.raises(adapter.CompactionWaitError, match=match):
        await asyncio.wait_for(adapter.compact_after_wait(client, IDENTITY), timeout=1.0)
    assert calls and all(r.url.path == WAIT for r in calls)
    calls.clear()
    state = {**state_in, "pending": list(state_in["pending"])}
    with caplog.at_level(logging.WARNING, logger=flush.logger.name):
        await asyncio.wait_for(flush.flush_pending(client, IDENTITY, state), timeout=1.0)
    assert calls and all(r.url.path == WAIT for r in calls)
    assert state == {"pending": list(state_in["pending"]), "compact_retry": True}
    assert any("CompactionWaitError" in record.getMessage() for record in caplog.records)
