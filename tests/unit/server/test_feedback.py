from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from core.errors import AccessDeniedError
from core.models import RequestContext
from extraction.agent_memory import AgentMemoryExtractor, agent_source_body, project_trace
from index.outbox_worker import OutboxWorker
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService
from tests.feedback_samples import RECEIPT

CTX = RequestContext("acct", "alice", "agent", "sess", "request")
TRACE = "ctx://acct/traces/sess/turns/turn1"
TASK = dict(event_id="e1", subject_type="task", subject_id="run", run_id="run",
            phase="first", verdict="failure", retrieval_id="r1")


def service_with_store():
    from fs.sql_adapter.feedback_store import feedback_event

    service = MemoryService(config=OgMemConfig(storage_backend="sql", sql_connection_string="postgresql://unused/test",
                                             feedback_observation_enabled=True, index_workers=0))
    store = MagicMock()
    store.get_manifest.return_value = {"run_id": "run", "items": [{"item_id": "a"}]}
    store.save_assessment.side_effect = lambda ctx, assessment, **kwargs: assessment
    store.begin_observation.return_value = "gen-1"
    store.enqueue_trace_assessment.side_effect = lambda ctx, uri, *, generation, outbox: (
        outbox.register_once(feedback_event(ctx, "ASSESS_TRACE", uri, generation=generation), ctx) or True
    )
    service._get_feedback_store = lambda: store
    service._get_trace_event_store = MagicMock()
    return service, store


def test_server_assigns_user_tier_and_requires_a_bound_host_for_receipts():
    service, store = service_with_store()
    params = {"_ctx": CTX, "assessment": TASK}
    result = service.submit_feedback(params)
    assert result["assessment_id"] == service.submit_feedback(params)["assessment_id"]
    args, kwargs = store.save_assessment.call_args
    assert args[0] == CTX and args[1]["source_tier"] == "user"
    assert "event" not in kwargs  # The store owns watermark-bound rebuilds.
    with pytest.raises(AccessDeniedError):
        service.submit_feedback({"_ctx": CTX, "receipt": RECEIPT})


@pytest.mark.parametrize("extra", [
    {"source_tier": "verifier"}, {"reward": 1}, {"release_state": "active"},
    {"verifier_version": "admin"}, {"run_id": "wrong"}, {"source_ref": "ctx://else/traces/x"},
    {"subject_type": "item", "item_id": "missing", "subject_id": "missing", "phase": ""},
    {"phase": "fake"}, {"event_id": ""}, {"verdict": "retracted"}, {"observed_at": "invalid"},
])
def test_invalid_client_assessments_fail_closed(extra):
    service, store = service_with_store()
    with pytest.raises((ValueError, AccessDeniedError)):
        service.submit_feedback({"_ctx": CTX, "assessment": TASK | extra})
    store.save_assessment.assert_not_called()


def test_trace_finalization_derives_tool_failures_without_inventing_task_outcomes():
    service, store = service_with_store()
    outbox = MagicMock()
    service._get_context_fs = MagicMock()
    service._get_outbox_store = lambda fs: outbox
    traces = service._get_trace_event_store()
    traces.finalize_session.return_value = {"ok": True, "uri": TRACE, "feedback_session_generation": "gen-1"}
    traces.dreaming_trace_is_visible.return_value = True
    events = [{"event_type": "tool_start"}, {"event_type": "turn_end", "status": "error"}]
    events.append({"event_type": "tool_success", "tool_response": '{"error":{"code":"ENOENT"}}'})
    events.append({"event_type": "tool_result", "is_error": False, "tool_response": {"error_code": "ENOENT"}})

    def page(after_ordinal, **kwargs):
        end = after_ordinal + 2
        return {"events": [{"ordinal": i, "event": e} for i, e in enumerate(events, 1) if after_ordinal < i <= end],
                "done": end >= len(events), "next_ordinal": end}
    traces.read_skill_trace_event_page.side_effect = page
    params = {"_ctx": CTX, "sessionId": "sess", "stopEventIndex": 4}
    assert service.finalize_session_trace(params)["ok"]
    event = outbox.register_once.call_args.args[0]
    worker = OutboxWorker(None, None, feedback_handler=service._process_feedback)
    assert worker.process_event(event).success
    assert not worker.process_event(replace(event, uri="ctx://other/users/x")).success
    assert "REBUILD_UTILITY" in worker.excluded_event_types()
    store.save_assessment.assert_not_called()
    events.insert(1, {"event_type": "tool_failure", "tool_use_id": "call1",
                      "error": {"code": "INVALID_ARGUMENT", "message": "private data"}})
    events.insert(2, {"event_type": "tool_result", "tool_use_id": "call2",
                      "tool_response": {"error_code": "BAD_REQUEST"}})
    for _ in range(2):
        service._process_feedback(event)
    rows = [call.args[1] for call in store.save_assessment.call_args_list]
    assert len(rows) == 4 and rows[0] == rows[2] and rows[1] == rows[3]
    assert all(row["subject_type"] == "step" and row["source_tier"] == "tool" for row in rows)
    assert rows[0]["source_ref"] == TRACE + "#event-2"
    assert "INVALID_ARGUMENT" in rows[0]["reason"] and "private data" not in str(rows)
    assert rows[1]["reason"] == "BAD_REQUEST"
    from contextlib import contextmanager
    from fs.sql_adapter.feedback_store import SQLFeedbackStore

    real_store = object.__new__(SQLFeedbackStore)
    real_store._sql_dialect = "postgresql"
    cur = MagicMock()
    cur.fetchone.side_effect = [None, ("gen-new",), (1,), ("ok",), ("ok",), ("ok",), ("ok",)]
    cur.fetchall.return_value = []
    conn = MagicMock()
    conn.cursor.side_effect = lambda: contextmanager(lambda: (yield cur))()
    real_store._connection_transaction = lambda **kw: contextmanager(lambda: (yield conn))()
    real_store.bind_tenant = lambda *a: None
    assert real_store.enqueue_trace_assessment(CTX, TRACE, generation="gen-old", outbox=outbox) is False
    assert real_store.enqueue_trace_assessment(CTX, TRACE, generation="gen-new", outbox=outbox) is False
    assert real_store.enqueue_trace_assessment(CTX, TRACE, generation="", outbox=outbox) is False
    # Session-level erasure allows ROOT/ADMIN contexts with omitted agent_id while writes still require it.
    no_agent_ctx = replace(CTX, agent_id="", role="ROOT")
    real_store.delete_session(no_agent_ctx, "missing-sess")
    with pytest.raises(AccessDeniedError):
        real_store.save_assessment(no_agent_ctx, TASK)
    # Missing generation on a finalized trace must not mint a new generation or enqueue feedback.
    traces.finalize_session.return_value = {"ok": True, "uri": TRACE}
    store.enqueue_trace_assessment.reset_mock()
    assert service.finalize_session_trace(params)["ok"] and store.enqueue_trace_assessment.call_count == 0
    # outcomes() uses feedback_dependencies index rather than scanning feedback_log JSON.
    cur.execute.reset_mock()
    assert real_store.outcomes(CTX, TRACE) == {}
    assert "FROM feedback_dependencies d JOIN feedback_log l" in cur.execute.call_args.args[0]


@pytest.mark.parametrize("status, failed", [
    ({"success": False}, True), ({"is_error": False, "error_code": "E"}, False),
    ({"error_code": "E"}, True), ({"error_code": "sk-123456789abc"}, True), ({}, None),
])
def test_tool_status_consistent_across_trace_inputs(status, failed):
    from core.tool_status import failure_code
    from server.mcp_trace import message_events

    call = {"id": "c", "function": {"name": "read"}}
    content = {"success": False, "error_code": "DATA"} if not failed else "log"
    messages = [dict(role="assistant", tool_calls=[call]), dict(role="tool", tool_call_id="c", content=content, **status)]
    assert message_events(messages, observe=False)[-1]["event_type"] == "tool_success"
    paired = message_events(messages, observe=True)[-1]
    block = message_events([dict(role="user", content=[dict(type="tool_result", content="log", **status)])], observe=True)[0]
    assert paired["event_type"] == block["event_type"] == ("tool_failure" if failed else "tool_success")
    assert paired.get("is_error") is block.get("is_error") is failed
    if status.get("error_code", "").startswith("sk-"):
        assert paired["error_code"] == block["error_code"] == failure_code(paired) == "tool_failure"
    assert failure_code(paired) == failure_code(block) == failure_code(dict(event_type="tool_result", **status))
    messages[-1] = dict(role="tool", tool_call_id="c", is_error=True, content={"error": {"code": "INVALID_FORMAT"}})
    assert failure_code(message_events(messages, observe=True)[-1]) == "INVALID_FORMAT"


@pytest.mark.parametrize("status, verdict, expected", [
    ("ok", "failure", "unknown"), ("ok", "failure", "failure"), ("ok", "failure", "success"),
    ("error", "failure", "success"), ("ok", "success", "unknown"),
])
def test_outcome_context_is_not_citable_and_preserves_old_source_hash(status, verdict, expected):
    events = [{"ordinal": 1, "event": {"event_type": "turn_end", "status": status,
                                        "assistant_message": "attempted export"}}]
    from commit.dreaming_agent_evidence import _proofs
    from extraction.agent_memory import AgentMemoryPartialError

    source = project_trace(events)["experience"][0]
    assert "status" not in source
    assert agent_source_body(source) == '{"assistant_message": "attempted export"}'
    llm = MagicMock()
    change = dict(routing_key="export", key="export", title="Export", content="Use the verified export.",
                  grounding=[{"source_id": "first_attempt_outcome"}], corrections=[], removals=[])
    llm.complete_with_tools.return_value = [{"tool": "maintain_agent_memory", "input": {"changes": [change]}}]
    proof = dict(run_id="run", attempt_id="a", model_call_id="call", submission_ref="request",
                 tool_call_id="tool", dispatch_id="d", target_receipt_id="target", business_attempt=1,
                 assessment_id="valid", source_ref=TRACE, source_tier="verifier", verifier_version="v1", verdict=verdict)
    final = dict(proof, attempt_id="b", model_call_id="c2", submission_ref="retry", business_attempt=2,
                 tool_call_id="t2", dispatch_id="d2", target_receipt_id="r2", assessment_id="f", verdict=expected)
    if verdict == "failure":
        del proof["verifier_version"]
        proof.update(source_tier="tool", rule_version="target_rejected-v1")
    outcomes = {"first": proof, "final": final if expected != "unknown" else "success"}
    extractor = AgentMemoryExtractor(MagicMock(), llm, outcomes=outcomes)
    old = "f6dca50067b3703c1b279a50246f2a48f3d1c4404d266b6619a6787a6095b44b"
    ref, = extractor._evidence(TRACE, events)[3]
    node = MagicMock(uri="ctx://acct/agents/agent", category="experience", metadata={"provenance_ids": [TRACE]})
    unit = {"grounding": [dict(ref, content_hash=old, resource_version=old, quote="attempted export")]}
    assert list(_proofs(node, unit, lambda uri: events, {}))
    with pytest.raises(AgentMemoryPartialError, match="first_attempt_outcome"):
        extractor.extract_candidates(TRACE, events, CTX)
    prompt = llm.complete_with_tools.call_args.args[0]
    assert f'"first_attempt_outcome": "{verdict}"' in prompt and f'"final_outcome": "{expected}"' in prompt
    assert '"assessment_id": "valid"' in prompt and '"submission_ref": "request"' in prompt
    assert f'"turn_end_status": [{{"ordinal": 1, "status": "{status}"}}]' in prompt
    del events[0]["event"]["assistant_message"]
    assert not project_trace(events)["experience"]


def test_feedback_may_only_reference_a_returned_item():
    service, store = service_with_store()
    store.get_manifest.return_value = {"run_id": "run", "items": [{"item_id": "a", "returned": False}]}
    with pytest.raises(AccessDeniedError):
        service.submit_feedback({"_ctx": CTX, "assessment": TASK | dict(
            subject_type="item", subject_id="a", item_id="a", phase="", verdict="useful")})
    store.save_assessment.assert_not_called()


def test_mcp_write_exposes_retryable_trace_status_when_feedback_enqueue_fails():
    import anyio

    from billing.models import QuotaDecision, QuotaExceededError
    from server.mcp_server import create_mcp_server
    from server.mcp_tools import write_memory
    from server.mcp_trace import TraceCaptureResult, trace_capture_fields

    service, store = service_with_store()
    service._cfg.mcp_enable_write_tools = service._cfg.mcp_enable_delete_tools = True
    service.get_auth_service = lambda: MagicMock(role_control_active=lambda: False)
    service.build_context = lambda params, identity=None: CTX
    outbox = MagicMock()
    outbox.register_once.side_effect = [OSError("queue down"), OSError("still down"), None]
    service._get_context_fs = MagicMock()
    service._get_outbox_store = lambda fs: outbox
    service.after_turn = MagicMock(return_value={"ok": True, "status": "accumulating"})
    stored_ids = []

    def add_trace(params):
        if params["eventId"] not in stored_ids:
            stored_ids.append(params["eventId"])
        return {"ok": True, "event_index": stored_ids.index(params["eventId"]) + 1}

    service.add_session_trace = MagicMock(side_effect=add_trace)
    service._get_trace_event_store().finalize_session.return_value = {
        "ok": True, "uri": TRACE, "feedback_session_generation": "gen-1",
    }
    mcp = create_mcp_server(service=service, config=service._cfg)
    tools = {tool.name: tool.input_schema["properties"] for tool in anyio.run(mcp.list_tools)}
    assert "trace_request_id" in tools["ogm_write_memory"] and "trace_request_id" not in tools["ogm_delete_memory"]
    write_tool = mcp._tool_manager.get_tool("ogm_write_memory")

    first_res = write_tool.fn(text="Remember this.", session_id="sess")
    first = first_res.structured_content
    assert first_res.is_error is False and first["ok"] is True and first["status"] == "accumulating" and first["retryable"] is False
    assert first["trace_captured"] is False and first["trace_status"] == "PENDING"
    assert first["trace_error"]["retry_action"] == "retry_trace" and first["trace_error"]["retryable"] is True
    retry_id = first["trace_error"]["trace_request_id"]

    # Quota exhausted on ingest must not block retrying finalization of an already-persisted batch.
    quota_err = QuotaExceededError("trace quota exhausted", decision=QuotaDecision(action="reject", mode="enforce", http_status=402))
    service.add_session_trace = MagicMock(side_effect=quota_err)
    mismatch = write_tool.fn(text="Remember this. ", session_id="sess", trace_request_id=retry_id)
    assert mismatch.is_error is True and mismatch.structured_content["trace_error"]["error_code"] == "trace_retry_batch_mismatch"
    assert service.add_session_trace.call_count == 0 and service.after_turn.call_count == 1

    still_down = write_tool.fn(text="Remember this.", session_id="sess", trace_request_id=retry_id)
    assert still_down.is_error is True and still_down.structured_content["trace_status"] == "PENDING"

    retried_res = write_tool.fn(text="Remember this.", session_id="sess", trace_request_id=retry_id)
    retried = retried_res.structured_content
    assert retried_res.is_error is False and retried["ok"] is True and retried["trace_captured"] is True and retried["trace_status"] == "CAPTURED"
    assert "trace_error" not in retried and service.after_turn.call_count == 1 and service.add_session_trace.call_count == 0 and len(stored_ids) == 2
    assert outbox.register_once.call_args.args[0].event_type == "ASSESS_TRACE"

    quota_fail = write_memory(service, text="New write.", session_id="sess", client_request_id="req-q", request_context=CTX)
    assert quota_fail["trace_status"] == "FAILED" and quota_fail["trace_error"]["error_code"] == "quota_exceeded"

    service.add_session_trace = MagicMock(return_value={"ok": False, "error_code": "trace_unsupported_dialect", "retryable": False})
    perm = write_memory(service, text="Remember this.", session_id="sess", client_request_id="req-2", request_context=CTX)
    assert perm["trace_captured"] is False and perm["trace_status"] == "FAILED"
    assert perm["trace_error"]["retryable"] is False and "retry_action" not in perm["trace_error"]
    assert perm["trace_error"]["error_code"] == "trace_unsupported_dialect"

    no_id = trace_capture_fields(TraceCaptureResult(False, batch_id="b", error_code="trace_finalization_unavailable", retryable=True), reusable_request_id="")
    assert no_id["trace_status"] == "FAILED" and no_id["trace_error"]["retryable"] is False and "retry_action" not in no_id["trace_error"]

    # Near-limit accepted MCP writes reserve enough space to retry verbatim with trace_request_id.
    import json
    from server.mcp_trace import format_trace_retry_id, max_trace_retry_id

    assert len(format_trace_retry_id("a" * 64, "c", 9_223_372_036_854_775_807, "b" * 32)) <= len(max_trace_retry_id("c"))
    near_text = "k" * 200
    service._cfg.mcp_max_request_bytes = len(json.dumps({
        "messages": [{"role": "user", "content": near_text}],
        "session_id": "sess", "agent_id": None, "client_request_id": None,
        "trace_request_id": max_trace_retry_id(None), "force_extract": False, "wait": False,
    }, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    with pytest.raises(ValueError, match="mcp_max_request_bytes"):
        write_memory(service, text=near_text + "x", session_id="sess", request_context=CTX)
    outbox.register_once.side_effect = [OSError("queue down"), None]
    service.add_session_trace = MagicMock(side_effect=add_trace)
    near_first = write_memory(service, text=near_text, session_id="sess", request_context=CTX)
    near_retry = write_memory(service, text=near_text, session_id="sess",
                              trace_request_id=near_first["trace_error"]["trace_request_id"], request_context=CTX)
    assert near_first["trace_status"] == "PENDING" and near_retry["trace_captured"] is True

    # First finalization failure -> session deletion -> retry must keep original generation, not mint a new one.
    store.begin_observation.reset_mock()
    service._get_trace_event_store().finalize_session.side_effect = [RuntimeError("db down"), {"ok": True, "uri": TRACE, "feedback_session_generation": "gen-1"}]
    first_fin_fail = write_memory(service, text="Before erase.", session_id="sess", request_context=CTX)
    assert first_fin_fail["trace_status"] == "PENDING" and store.begin_observation.call_count == 1
    store.enqueue_trace_assessment.side_effect = lambda ctx, uri, *, generation, outbox: False
    after_erase = write_memory(service, text="Before erase.", session_id="sess",
                               trace_request_id=first_fin_fail["trace_error"]["trace_request_id"], request_context=CTX)
    assert after_erase["trace_captured"] is True and store.begin_observation.call_count == 1
    # Transient DB error while binding initial session generation keeps trace retryable.
    store.begin_observation.side_effect = RuntimeError("db unavailable")
    gen_fail = write_memory(service, text="Transient gen.", session_id="sess", request_context=CTX)
    assert gen_fail["trace_status"] == "PENDING" and gen_fail["trace_error"]["retryable"] is True
