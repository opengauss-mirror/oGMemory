from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from core.errors import AccessDeniedError
from extraction.agent_memory import AgentMemoryExtractor, agent_source_body, project_trace
from index.outbox_worker import OutboxWorker
from tests.unit.server.test_memory_service_trace import _context, _service

CTX = _context()
TRACE = "ctx://acct/traces/sess/turns/turn1"
TASK = dict(event_id="e1", subject_type="task", subject_id="run", run_id="run",
            phase="first", verdict="failure", retrieval_id="r1")


def service_with_store():
    service = _service(feedback_observation_enabled=True)
    store = MagicMock()
    store.get_manifest.return_value = {"run_id": "run", "items": [{"item_id": "a"}]}
    store.save_assessment.side_effect = lambda ctx, assessment, event, **kwargs: assessment
    service._get_feedback_store = lambda: store
    service._get_trace_event_store = MagicMock()
    return service, store


def test_task_feedback_is_bound_to_server_identity_and_rebuilds_asynchronously():
    service, store = service_with_store()
    params = {"_ctx": CTX, "assessment": TASK}
    result = service.submit_feedback(params)
    assert result["assessment_id"] == service.submit_feedback(params)["assessment_id"]
    args, kwargs = store.save_assessment.call_args
    assert args[0] == CTX and args[1]["source_tier"] == "user"
    event = kwargs["event"]
    assert event.event_type == "REBUILD_UTILITY"
    worker = OutboxWorker(None, None, feedback_handler=service._process_feedback)
    assert worker.process_event(event).success
    store.rebuild.assert_called_once_with(CTX)
    assert "REBUILD_UTILITY" in OutboxWorker(None, None).excluded_event_types()
    assert not worker.process_event(replace(event, uri="ctx://other/users/x")).success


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
    traces.finalize_session.return_value = {"ok": True, "uri": TRACE}
    traces.dreaming_trace_is_visible.return_value = True
    events = [{"event_type": "tool_start"}, {"event_type": "turn_end", "status": "error"}]
    def page(**kwargs):
        return {"events": [{"ordinal": i, "event": e} for i, e in enumerate(events, 1)], "done": True}
    traces.read_skill_trace_event_page.side_effect = page
    params = {"_ctx": CTX, "sessionId": "sess", "stopEventIndex": 4}
    assert service.finalize_session_trace(params)["ok"]
    event = outbox.register_once.call_args.args[0]
    service._process_feedback(event)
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


@pytest.mark.parametrize("status, verdict", [("error", "failure"), ("ok", "success")])
def test_outcome_context_is_not_citable_and_preserves_old_source_hash(status, verdict):
    events = [{"ordinal": 1, "event": {"event_type": "turn_end", "status": status,
                                        "assistant_message": "attempted export"}}]
    source = project_trace(events)["experience"][0]
    assert source["status"] == status
    assert agent_source_body(source) == '{"assistant_message": "attempted export"}'
    llm = MagicMock()
    llm.complete_with_tools.return_value = [{"tool": "maintain_agent_memory", "input": {"changes": []}}]
    extractor = AgentMemoryExtractor(MagicMock(), llm, outcomes={"first": verdict, "final": "success"})
    extractor.extract_candidates(TRACE, events, CTX)
    prompt = llm.complete_with_tools.call_args.args[0]
    assert f'"first": "{verdict}"' in prompt and '"final": "success"' in prompt
    assert "failure" in prompt and status in prompt

def test_turn_status_alone_is_preserved_without_creating_evidence():
    events = [{"ordinal": 3, "event": {"event_type": "turn_end", "status": "error"}}]
    projection = project_trace(events)["experience"]
    assert projection == [{"ordinal": 3, "event_type": "turn_end", "status": "error"}]
    assert not agent_source_body(projection[0])


def test_feedback_may_only_reference_a_returned_item():
    service, store = service_with_store()
    store.get_manifest.return_value = {"run_id": "run", "items": [{"item_id": "a", "returned": False}]}
    with pytest.raises(AccessDeniedError):
        service.submit_feedback({"_ctx": CTX, "assessment": TASK | dict(
            subject_type="item", subject_id="a", item_id="a", phase="", verdict="useful")})
    store.save_assessment.assert_not_called()
