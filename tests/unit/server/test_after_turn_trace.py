from unittest.mock import MagicMock

import pytest

from billing.models import QuotaDecision, QuotaExceededError
from commit.outbox_store import OutboxStore
from core.tenant_scope import DBTenantScope, tenant_scope
from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
from fs.agfs_adapter.agfs_trace_store import AGFSTraceEventStore
from skills.sanitizer import sanitize_trace
from tests.unit.server.test_agent_memory import _MemoryAGFS
from tests.unit.server.test_http_auth_v1 import _make_service, app_module

_HEADERS = {"X-API-Key": "root-key", "X-Account-ID": "acct-1", "X-User-ID": "alice"}
_AFTER_TURN_BASE = {"accountId": "acct-1", "userId": "alice", "agentId": "agent"}


def _post_after_turn(client, session_id, **fields):
    return client.post("/api/v1/after_turn", json={**_AFTER_TURN_BASE, "sessionId": session_id, **fields}, headers=_HEADERS)


def _quota_error(http_status=402):
    return QuotaExceededError("quota", decision=QuotaDecision(action="reject", mode="enforce", http_status=http_status))


def _fail_finalize_once(monkeypatch, svc, first_result):
    orig, calls = svc.finalize_session_trace, []
    monkeypatch.setattr(svc, "finalize_session_trace",
                        lambda params: (calls.append(params) or first_result) if len(calls) == 0 else orig(params))


@pytest.fixture
def trace_client(monkeypatch, tmp_path):
    service, _ = _make_service(tmp_path)
    service._cfg.index_workers = 0
    agfs = _MemoryAGFS()
    store = AGFSTraceEventStore(client=agfs, mount_prefix="/local")
    outbox = OutboxStore(agfs, AGFSContextFS(agfs))
    service._get_outbox_store = lambda fs: outbox
    service._trace_event_store = store
    service._get_context_fs = lambda: None
    service._get_archive_store = lambda: None
    with tenant_scope(DBTenantScope("acct-1")):
        manager = service.get_session_manager()
    manager.load_session_state = lambda *args, **kwargs: True
    manager.save_session_state = lambda *args, **kwargs: True
    monkeypatch.setattr(app_module, "_service", service)
    try:
        yield app_module.app.test_client(), store
    finally:
        service.shutdown()


@pytest.mark.parametrize("request_key", ["clientRequestId", "client_request_id"])
def test_after_turn_retry_reuses_normalized_trace_identity(trace_client, request_key):
    client, store = trace_client
    messages = [{"role": "user", "content": "Remember the limit."},
                {"role": "assistant", "content": "Use 100."}]
    responses = []
    for identity in [" request-1 ", "request-1"]:
        response = _post_after_turn(client, "retry", messages=messages, traceMessages=messages, **{request_key: identity})
        assert response.status_code == 202
        responses.append(response.get_json())
    assert [item["status"] for item in responses] == ["accumulating", "duplicate"]
    turns = store._read_state("acct-1", collections=("turns",), session_id="retry")["turns"]
    assert len(turns) == 1 and next(iter(turns.values()))["content"][-1]["assistant_message"] == "Use 100."


@pytest.mark.parametrize("trace_messages", [
    [
        {"role": "user", "content": "Read the contract."},
        {"role": "assistant", "content": None, "reasoning_content": "Check the limit.",
         "tool_calls": [{"id": "c1", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": {"limit": 100}},
    ],
    [
        {"role": "user", "content": [{"type": "text", "text": "Read the contract."}]},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "Check the limit."},
            {"type": "tool_use", "id": "c1", "name": "read_file", "input": {}},
        ]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1",
                                       "content": [{"type": "text", "text": "Limit: 100."}]}]},
    ],
])
def test_after_turn_accepts_native_tool_and_reasoning_structures(trace_client, trace_messages):
    client, store = trace_client
    final = {"role": "assistant", "content": "Use batches of 100."}
    response = _post_after_turn(client, "native", messages=[{"role": "user", "content": "Read the contract."}, final],
                                traceMessages=trace_messages + [final])
    assert response.status_code == 202 and response.get_json()["trace_captured"] is True
    events = next(iter(store._read_state("acct-1", collections=("turns",), session_id="native")["turns"].values()))["content"]
    assert sanitize_trace(events).tools == {"read_file"} and events[1]["reasoning"] == "Check the limit."
    assert events[-1]["assistant_message"] == final["content"]


def test_http_after_turn_trace_retry_recovers_sealed_turn_under_quota_exhaustion(trace_client, monkeypatch):
    client, _ = trace_client
    svc = app_module._service
    msgs = [{"role": "user", "content": "Save rule."}, {"role": "assistant", "content": "Saved."}]
    _fail_finalize_once(monkeypatch, svc, {"ok": False, "error_code": "trace_finalization_unavailable", "retryable": True})
    first = _post_after_turn(client, "s-http", messages=msgs, traceMessages=msgs)
    assert first.status_code == 202 and first.get_json()["trace_status"] == "PENDING"
    retry_id = first.get_json()["trace_error"]["trace_request_id"]
    monkeypatch.setattr(svc, "after_turn", MagicMock(side_effect=AssertionError("re-ran after_turn")))
    monkeypatch.setattr(svc, "add_session_trace", MagicMock(side_effect=_quota_error(402)))
    bad = _post_after_turn(client, "s-http", traceMessages=[msgs[0]], traceRequestId=retry_id)
    assert bad.status_code == 400 and bad.get_json()["trace_error"]["error_code"] == "trace_retry_batch_mismatch"
    ok = _post_after_turn(client, "s-http", traceMessages=msgs, traceRequestId=retry_id)
    assert ok.status_code == 200 and ok.get_json()["trace_captured"] is True
    for status, retryable in ((429, True), (403, False)):
        monkeypatch.setattr(svc, "finalize_session_trace", MagicMock(side_effect=_quota_error(status)))
        resp = _post_after_turn(client, "s-http", traceMessages=msgs, traceRequestId=retry_id)
        assert resp.status_code == status and resp.get_json()["retryable"] is retryable


def test_trace_events_redelivery_recovers_finalize_under_quota_exhaustion(trace_client, monkeypatch):
    client, _ = trace_client
    svc = app_module._service
    _fail_finalize_once(monkeypatch, svc, {"ok": False, "retryable": True})
    ev = {"account_id": "acct-1", "user_id": "alice", "agent_id": "agent", "session_id": "s-trace-q",
          "request_id": "ev-end-1", "event": {"event_type": "turn_end", "status": "ok", "assistant_message": "done"}}
    assert client.post("/api/v1/trace/events", json=ev, headers=_HEADERS).status_code == 503
    monkeypatch.setattr("server.memory_service._service_billing_check_quota", MagicMock(side_effect=_quota_error(402)))
    recovered = client.post("/api/v1/trace/events", json=ev, headers=_HEADERS)
    assert recovered.status_code == 200 and recovered.get_json()["turn"]["ok"] is True
