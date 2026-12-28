from dataclasses import replace
from functools import partial
import json
from unittest.mock import MagicMock

import anyio
import pytest

from billing.models import QuotaDecision, QuotaExceededError
from commit.dreaming_agent_evidence import _proofs
from core.errors import AccessDeniedError
from core.models import RequestContext
from core.tool_status import failure_code
from extraction.agent_memory import AgentMemoryExtractor, AgentMemoryPartialError, agent_source_body, project_trace
from fs.sql_adapter.feedback_store import feedback_event
from index.outbox_worker import OutboxWorker
from providers.unified_config import OgMemConfig
from server.mcp_server import create_mcp_server
from server.mcp_tools import write_memory
from server.mcp_trace import TraceCaptureResult, format_trace_retry_id, max_trace_retry_id, message_events, trace_capture_fields
from server.memory_service import MemoryService
from tests.feedback_samples import RECEIPT

CTX = RequestContext("acct", "alice", "agent", "sess", "request")
TRACE = "ctx://acct/traces/sess/turns/turn1"
TASK = dict(event_id="e1", subject_type="task", subject_id="run", run_id="run",
            phase="first", verdict="failure", retrieval_id="r1")


def service_with_store():
    service = MemoryService(config=OgMemConfig(storage_backend="sql", sql_connection_string="postgresql://unused/test",
                                             feedback_observation_enabled=True, index_workers=0))
    store = MagicMock(
        get_manifest=MagicMock(return_value={"run_id": "run", "items": [{"item_id": "a"}]}),
        save_assessment=MagicMock(side_effect=lambda ctx, assessment, **kw: assessment),
        begin_observation=MagicMock(return_value="gen-1"),
        enqueue_trace_assessment=MagicMock(side_effect=lambda ctx, uri, *, generation, outbox: (
            outbox.register_once(feedback_event(ctx, "ASSESS_TRACE", uri, generation=generation), ctx) or True
        )),
    )
    outbox = MagicMock()
    service._get_feedback_store, service._get_context_fs, service._get_outbox_store = (lambda: store), MagicMock(), (lambda fs: outbox)
    service._get_trace_event_store = MagicMock(return_value=MagicMock(
        finalize_session=MagicMock(return_value={"ok": True, "uri": TRACE, "feedback_session_generation": "gen-1"}),
    ))
    return service, store, outbox


def test_server_assigns_user_tier_and_requires_a_bound_host_for_receipts():
    service, store, _ = service_with_store()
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
    {"verifier_version": "admin"}, {"source_ref": "ctx://else/traces/x"},
    {"subject_type": "item", "item_id": "a", "subject_id": "a", "retrieval_id": "", "phase": "", "verdict": "useful"},
    {"phase": "fake"}, {"event_id": ""}, {"verdict": "retracted"}, {"observed_at": "invalid"},
])
def test_invalid_client_assessments_fail_closed(extra):
    service, store, _ = service_with_store()
    with pytest.raises((ValueError, AccessDeniedError)):
        service.submit_feedback({"_ctx": CTX, "assessment": TASK | extra})
    store.save_assessment.assert_not_called()
    if extra.get("source_ref"):
        service._get_trace_event_store.assert_not_called()


def test_trace_finalization_derives_tool_failures_without_inventing_task_outcomes():
    service, store, outbox = service_with_store()
    traces = service._get_trace_event_store()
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
    traces.finalize_session.return_value = {"ok": True, "uri": TRACE}
    store.enqueue_trace_assessment.reset_mock()
    assert service.finalize_session_trace(params)["ok"] and store.enqueue_trace_assessment.call_count == 0


@pytest.mark.parametrize("status, failed", [
    ({"success": False}, True), ({"is_error": False, "error_code": "E"}, False),
    ({"error_code": "E"}, True), ({"error_code": "sk-123456789abc"}, True), ({}, None),
])
def test_tool_status_consistent_across_trace_inputs(status, failed):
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
    events = [{"ordinal": 1, "event": {"event_type": "turn_end", "status": status, "assistant_message": "attempted export"}}]
    source = project_trace(events)["experience"][0]
    assert "status" not in source and agent_source_body(source) == '{"assistant_message": "attempted export"}'
    change = dict(routing_key="export", key="export", title="Export", content="Use the verified export.",
                  grounding=[{"source_id": "first_attempt_outcome"}], corrections=[], removals=[])
    llm = MagicMock(complete_with_tools=MagicMock(return_value=[{"tool": "maintain_agent_memory", "input": {"changes": [change]}}]))
    proof = dict(run_id="run", attempt_id="a", model_call_id="call", submission_ref="request",
                 tool_call_id="tool", dispatch_id="d", target_receipt_id="target", business_attempt=1,
                 assessment_id="valid", source_ref=TRACE, source_tier="verifier", verifier_version="v1", verdict=verdict)
    final = dict(proof, attempt_id="b", model_call_id="c2", submission_ref="retry", business_attempt=2,
                 tool_call_id="t2", dispatch_id="d2", target_receipt_id="r2", assessment_id="f", verdict=expected)
    if verdict == "failure":
        proof.pop("verifier_version")
        proof.update(source_tier="tool", rule_version="target_rejected-v1")
    extractor = AgentMemoryExtractor(MagicMock(), llm, outcomes={"first": proof, "final": final if expected != "unknown" else "success"})
    old = "f6dca50067b3703c1b279a50246f2a48f3d1c4404d266b6619a6787a6095b44b"
    ref, = extractor._evidence(TRACE, events)[3]
    node = MagicMock(uri="ctx://acct/agents/agent", category="experience", metadata={"provenance_ids": [TRACE]})
    assert list(_proofs(node, {"grounding": [dict(ref, content_hash=old, resource_version=old, quote="attempted export")]}, lambda _: events, {}))
    with pytest.raises(AgentMemoryPartialError, match="first_attempt_outcome"):
        extractor.extract_candidates(TRACE, events, CTX)
    prompt = llm.complete_with_tools.call_args.args[0]
    assert f'"first_attempt_outcome": "{verdict}"' in prompt and f'"final_outcome": "{expected}"' in prompt
    assert '"assessment_id": "valid"' in prompt and '"submission_ref": "request"' in prompt
    assert f'"turn_end_status": [{{"ordinal": 1, "status": "{status}"}}]' in prompt
    del events[0]["event"]["assistant_message"]
    assert not project_trace(events)["experience"]


def test_feedback_may_only_reference_a_returned_item():
    from fs.sql_adapter.driver import decode_json_value
    from tests.feedback_samples import fake_sql_feedback_store

    service, _, _ = service_with_store()
    manifest_row = {"run_id": "run", "items": [{"item_id": "a", "returned": True}, {"item_id": "b", "returned": False}]}
    for bad in (
        TASK | dict(run_id="wrong", subject_id="wrong"),
        TASK | dict(subject_type="item", subject_id="b", item_id="b", phase="", verdict="useful"),
        TASK | dict(subject_type="item", subject_id="missing", item_id="missing", phase="", verdict="useful"),
    ):
        store, _ = fake_sql_feedback_store(fetchone=[(manifest_row,), None])
        service._get_feedback_store = lambda s=store: s
        with pytest.raises(AccessDeniedError):
            service.submit_feedback({"_ctx": CTX, "assessment": bad})
    item_req = dict(event_id="e-item", subject_type="item", subject_id="a", item_id="a", retrieval_id="r1", verdict="useful")
    store, cur = fake_sql_feedback_store(fetchone=[(manifest_row,), None, (1,), None])
    service._get_feedback_store = lambda: store
    saved = service.submit_feedback({"_ctx": CTX, "assessment": item_req})
    assert saved["ok"] is True
    insert_args = next(c.args[1] for c in cur.execute.call_args_list if "INSERT INTO feedback_log" in c.args[0])
    insert_payload = getattr(insert_args[-1], "adapted", decode_json_value(insert_args[-1]))
    assert insert_payload["run_id"] == "run"
    assert sum("SELECT payload FROM feedback_log" in c.args[0] and "entry_key=%s" in c.args[0] for c in cur.execute.call_args_list) == 1
    replay_store, _ = fake_sql_feedback_store(fetchone=[(manifest_row,), (insert_payload, insert_args[7], insert_args[8])])
    service._get_feedback_store = lambda: replay_store
    assert service.submit_feedback({"_ctx": CTX, "assessment": item_req}) == saved
    store2, _ = fake_sql_feedback_store(fetchone=[(manifest_row,), None])
    with pytest.raises(AccessDeniedError):
        store2.save_assessment(CTX, dict(insert_payload, run_id="", source_tier="verifier"))


def test_mcp_write_exposes_retryable_trace_status_when_feedback_enqueue_fails():
    service, store, outbox = service_with_store()
    service._cfg.mcp_enable_write_tools = service._cfg.mcp_enable_delete_tools = True
    service.get_auth_service = lambda: MagicMock(role_control_active=lambda: False)
    service.build_context = lambda params, identity=None: CTX
    outbox.register_once.side_effect = [OSError("queue down"), OSError("still down"), None]
    service.after_turn = MagicMock(return_value={"ok": True, "status": "accumulating"})
    stored_ids = []

    def add_trace(params):
        if params["eventId"] not in stored_ids:
            stored_ids.append(params["eventId"])
        return {"ok": True, "event_index": stored_ids.index(params["eventId"]) + 1}

    service.add_session_trace = MagicMock(side_effect=add_trace)
    mcp = create_mcp_server(service=service, config=service._cfg)
    tools = {tool.name: tool.input_schema["properties"] for tool in anyio.run(mcp.list_tools)}
    assert "trace_request_id" in tools["ogm_write_memory"] and "trace_request_id" not in tools["ogm_delete_memory"]
    call_write = partial(mcp._tool_manager.get_tool("ogm_write_memory").fn, session_id="sess")
    write = partial(write_memory, service, session_id="sess", request_context=CTX)

    first_res = call_write(text="Remember this.")
    first = first_res.structured_content
    assert first_res.is_error is False and first["ok"] is True and first["status"] == "accumulating" and first["retryable"] is False
    assert first["trace_captured"] is False and first["trace_status"] == "PENDING"
    assert first["trace_error"]["retry_action"] == "retry_trace" and first["trace_error"]["retryable"] is True
    retry_id = first["trace_error"]["trace_request_id"]

    quota_err = QuotaExceededError("trace quota exhausted", decision=QuotaDecision(action="reject", mode="enforce", http_status=402))
    service.add_session_trace = MagicMock(side_effect=quota_err)
    mismatch = call_write(text="Remember this. ", trace_request_id=retry_id)
    assert mismatch.is_error is True and mismatch.structured_content["trace_error"]["error_code"] == "trace_retry_batch_mismatch"
    assert service.add_session_trace.call_count == 0 and service.after_turn.call_count == 1
    still_down = call_write(text="Remember this.", trace_request_id=retry_id)
    assert still_down.is_error is True and still_down.structured_content["trace_status"] == "PENDING"
    retried_res = call_write(text="Remember this.", trace_request_id=retry_id)
    retried = retried_res.structured_content
    assert retried_res.is_error is False and retried["ok"] is True and retried["trace_captured"] is True and retried["trace_status"] == "CAPTURED"
    assert "trace_error" not in retried and service.after_turn.call_count == 1 and service.add_session_trace.call_count == 0 and len(stored_ids) == 2
    assert outbox.register_once.call_args.args[0].event_type == "ASSESS_TRACE"

    quota_fail = write(text="New write.", client_request_id="req-q")
    assert quota_fail["trace_status"] == "FAILED" and quota_fail["trace_error"]["error_code"] == "quota_exceeded"
    service.add_session_trace = MagicMock(return_value={"ok": False, "error_code": "trace_unsupported_dialect", "retryable": False})
    perm = write(text="Remember this.", client_request_id="req-2")
    assert perm["trace_captured"] is False and perm["trace_status"] == "FAILED" and perm["trace_error"]["retryable"] is False
    assert "retry_action" not in perm["trace_error"] and perm["trace_error"]["error_code"] == "trace_unsupported_dialect"
    no_id = trace_capture_fields(TraceCaptureResult(False, batch_id="b", request_id="", error_code="trace_finalization_unavailable", retryable=True))
    assert no_id["trace_status"] == "FAILED" and no_id["trace_error"]["retryable"] is False and "retry_action" not in no_id["trace_error"]

    assert len(format_trace_retry_id("a" * 64, "c", 9_223_372_036_854_775_807, "b" * 32)) <= len(max_trace_retry_id("c"))
    near_text = "k" * 200
    service._cfg.mcp_max_request_bytes = len(json.dumps({
        "messages": [{"role": "user", "content": near_text}], "session_id": "sess", "agent_id": None,
        "client_request_id": None, "trace_request_id": max_trace_retry_id(None), "force_extract": False, "wait": False,
    }, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    with pytest.raises(ValueError, match="mcp_max_request_bytes"):
        write(text=near_text + "x")
    outbox.register_once.side_effect = [OSError("queue down"), None]
    service.add_session_trace = MagicMock(side_effect=add_trace)
    near_first = write(text=near_text)
    assert near_first["trace_status"] == "PENDING" and write(text=near_text, trace_request_id=near_first["trace_error"]["trace_request_id"])["trace_captured"] is True

    store.begin_observation.reset_mock()
    service._get_trace_event_store().finalize_session.side_effect = [RuntimeError("db down"), {"ok": True, "uri": TRACE, "feedback_session_generation": "gen-1"}]
    first_fin_fail = write(text="Before erase.")
    assert first_fin_fail["trace_status"] == "PENDING" and store.begin_observation.call_count == 1
    store.enqueue_trace_assessment.side_effect = lambda ctx, uri, *, generation, outbox: False
    assert write(text="Before erase.", trace_request_id=first_fin_fail["trace_error"]["trace_request_id"])["trace_captured"] is True and store.begin_observation.call_count == 1


def test_mcp_write_keeps_trace_retryable_when_initial_generation_lookup_fails():
    service, store, outbox = service_with_store()
    service.after_turn = MagicMock(return_value={"ok": True, "status": "accumulating"})
    stored: list[dict] = []

    def insert_event(**kw):
        stored.append(kw["content"])
        return {"ok": True, "event_index": len(stored)}

    traces = service._get_trace_event_store()
    traces.find_event = MagicMock(return_value=None)
    traces.insert = MagicMock(side_effect=insert_event)
    traces.finalize_session = MagicMock(side_effect=lambda **kw: {
        "ok": True, "uri": TRACE,
        "feedback_session_generation": stored[-1].get("feedback_session_generation", ""),
    })
    store.begin_observation.side_effect = [RuntimeError("db unavailable"), "gen-reused"]
    res = write_memory(service, text="Transient gen.", session_id="sess", request_context=CTX)
    assert res["ok"] is True and res["trace_status"] == "PENDING"
    assert res["trace_error"]["error_code"] == "trace_persistence_unavailable" and res["trace_error"]["retryable"] is True
    retry_id = res["trace_error"]["trace_request_id"]
    assert retry_id and not stored

    # Session was deleted and reused before retry: empty-generation replay must not bind the new generation.
    retried = write_memory(service, text="Transient gen.", session_id="sess", request_context=CTX, trace_request_id=retry_id)
    assert retried["ok"] is True and retried["trace_captured"] is True and retried["trace_status"] == "CAPTURED"
    assert store.begin_observation.call_count == 1
    assert "feedback_session_generation" not in stored[-1]
    assert store.enqueue_trace_assessment.call_count == 0 and outbox.register_once.call_count == 0

    # AGFS services do not support SQL feedback and must keep original trace event conversion.
    agfs = MemoryService(config=OgMemConfig(storage_backend="agfs", feedback_observation_enabled=True, index_workers=0), defer_start=True)
    agfs.after_turn = MagicMock(return_value={"ok": True, "status": "accumulating"})
    agfs_events: list[dict] = []
    agfs.add_session_trace = MagicMock(side_effect=lambda p: agfs_events.append(p["event"]) or {"ok": True, "event_index": len(agfs_events)})
    agfs.finalize_session_trace = MagicMock(return_value={"ok": True, "uri": TRACE})
    tool_error_msgs = [
        {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "read"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "err", "error_code": "E"},
    ]
    agfs_res = write_memory(agfs, session_id="sess", request_context=CTX, messages=tool_error_msgs)
    assert agfs_res["trace_captured"] is True and agfs_events[1]["event_type"] == "tool_success"
    sql_events: list[dict] = []
    service.add_session_trace = MagicMock(side_effect=lambda p: sql_events.append(p["event"]) or {"ok": True, "event_index": len(sql_events)})
    store.begin_observation.side_effect = None
    store.begin_observation.return_value = "gen-sql"
    assert write_memory(service, session_id="sess", request_context=CTX, messages=tool_error_msgs)["trace_captured"] is True
    assert sql_events[1]["event_type"] == "tool_failure"
