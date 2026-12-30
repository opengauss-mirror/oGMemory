from dataclasses import replace
from unittest.mock import Mock

import pytest

from commit.dreaming import Dreaming, maintenance_event
from commit.dreaming_facts import assess_facts
from core.models import ContextNode, RequestContext
from extraction.agent_memory import AgentMemoryExtractor
from index.outbox_worker import OutboxWorker
from server.mcp_trace import capture_write_trace
from server.memory_service import MemoryService
from service.migration.maintenance import MaintenanceError, MaintenanceStore
from service.migration.service_admission import ServiceAdmission
from tests.unit.fs.test_agfs_trace_store import _store


def _trace(tool_id):
    return [
        {"ordinal": 1, "event": {"event_type": "tool_start", "tool_name": "catalog", "tool_use_id": tool_id,
                                 "tool_input": {"page": 1}}},
        {"ordinal": 2, "event": {"event_type": "tool_success", "tool_name": "catalog", "tool_use_id": tool_id,
                                 "tool_response": {"next_page": 2}}},
    ]


def _node(traces, category="tool"):
    grounding = []
    for uri, events in traces.items():
        _, sources, lines, _ = AgentMemoryExtractor._evidence(None, uri, events)
        citations = [{"source_id": source_id, "start_line": 1, "end_line": 1} for source_id in sources]
        grounding.extend(AgentMemoryExtractor._ground(citations, sources, lines))
    unit = {"key": "pagination", "title": "Pagination", "content": "Use the next page returned by the catalog.",
            "grounding": grounding}
    fields = {"tool_name": "catalog", "units": [unit]} if category == "tool" else unit
    return ContextNode("ctx://account/agents/agent/memories/catalog", "MEMORY", category, 0,
                       "agent:agent", "Catalog", "", unit["content"], {
                           "agent_memory_version": 1, "routing_key": "catalog",
                           "provenance_ids": list(traces), "structured_fields": fields,
                           "agent_memory_value_review": {"routing_keys": ["catalog"], "decisions": [
                               {"id": "0:pagination", "keep": True,
                                "fields": {"title": unit["title"], "content": unit["content"]}},
                           ]},
                       })


def test_tool_unit_uses_original_trace_and_counts_each_invocation_once():
    traces = {"ctx://account/traces/session/turns/one": _trace("lookup-1")}
    node = _node(traces)
    review = assess_facts(node, read_source=traces.get)
    assert review["unit_confidence"] == {"pagination": .8}
    assert review["value_reason"] == "reusable_agent_unit"
    unit = review["units"]["pagination"]
    assert len(unit["evidence"]) == 2
    assert len({proof["occurrence_id"] for proof in unit["evidence"]}) == 1

    traces["ctx://account/traces/session/turns/two"] = _trace("lookup-2")
    review = assess_facts(_node(traces), read_source=traces.get)
    assert review["unit_confidence"] == {"pagination": 64 / 65}
    assert review["recommendation"] == "recommended"


def test_experience_counts_a_captured_answer_and_its_turn_end_once():
    service = Mock()
    captured = []

    def store(params):
        ordinal = len(captured) + 1
        captured.append({"ordinal": ordinal, "event": params["event"]})
        return {"ok": True, "event_index": ordinal}

    service.add_session_trace.side_effect = store
    service.finalize_session_trace.return_value = {"ok": True}
    ctx = RequestContext("account", "user", "agent", "session", "request")
    messages = [{
        "role": "assistant", "content": "Use the next page returned by the catalog.",
        "reasoning_content": "The current response advertises another page.",
    }]
    assert capture_write_trace(service, ctx, messages, session_id="session", client_request_id="request")
    trace_uri = "ctx://account/traces/session/turns/one"
    traces = {trace_uri: captured}
    review = assess_facts(_node(traces, category="experience"), read_source=traces.get)
    assert review["unit_confidence"] == {"pagination": .8}
    assert review["recommendation"] == "observation"
    assert len(review["units"]["pagination"]["evidence"]) == 2

    captured = []
    assert capture_write_trace(service, ctx, messages, session_id="session", client_request_id="next-request")
    traces["ctx://account/traces/session/turns/two"] = captured
    review = assess_facts(_node(traces, category="experience"), read_source=traces.get)
    assert review["unit_confidence"] == {"pagination": 64 / 65}
    assert review["recommendation"] == "recommended"


@pytest.fixture
def guarded_trace(tmp_path):
    ctx = RequestContext("account", "user", "agent", "session", "request")
    store = _store()
    common = dict(account_id=ctx.account_id, owner_space=ctx.user_space_name(),
                  agent_id=ctx.agent_id, session_id=ctx.session_id)
    events = _trace("lookup")
    events.append({"ordinal": 3, "event": {"event_type": "turn_end", "assistant_message": "Page verified."}})
    for row in events:
        event = row["event"]
        saved = store.insert(**common, event_id=str(row["ordinal"]), hook_type=event["event_type"], content=event)
    uri = store.finalize_session(**common, stop_event_index=saved["event_index"])["uri"]
    gate = MaintenanceStore(tmp_path / "gate.db", "instance")
    gate.register_participant("worker")
    ServiceAdmission(gate, "worker").guard(store)
    return store, gate, ctx, uri, events


@pytest.mark.parametrize("category", ["tool", "experience"])
def test_dreaming_reviews_guarded_trace_pages(guarded_trace, category):
    store, _, ctx, uri, events = guarded_trace
    node = _node({uri: events}, category)
    node.metadata["version"] = 1
    fs = Mock()
    fs.read_node.return_value = node
    service = Mock()
    service._get_trace_event_store.return_value = store
    page = store.read_skill_trace_event_page
    cursors = []

    def small_page(**kwargs):
        cursors.append(kwargs["after_ordinal"])
        kwargs["limit"] = 1
        return page(**kwargs)

    store.read_skill_trace_event_page = small_page
    dreaming = Dreaming(fs, allow_merge=False,
                        read_source=lambda ref, c: MemoryService._dreaming_source(service, ref, c))
    event = maintenance_event(node.uri, 1)
    outbox = Mock()
    outbox.list_pending.return_value = [(node.uri, event)]
    stats = OutboxWorker(None, None, dreaming=dreaming).run_once(outbox, [ctx.account_id])
    assert stats["succeeded"] == 1 and stats["failed"] == 0
    outbox.mark_done.assert_called_once_with(event, node.uri)
    assert cursors == [0, 1, 2]
    fs.record_dreaming_review.assert_called_once()
    assert fs.record_dreaming_review.call_args.args[2]["units"]["pagination"]["evidence"]


def test_trace_visibility_and_maintenance(guarded_trace):
    store, gate, ctx, uri, _ = guarded_trace
    assert store.dreaming_trace_is_visible(evidence_uri=uri, ctx=ctx)
    assert store.dreaming_trace_is_visible(uri, ctx)
    assert not store.dreaming_trace_is_visible("ctx://account/traces/bad", ctx)
    for field in ("account_id", "agent_id", "user_id"):
        assert not store.dreaming_trace_is_visible(uri, replace(ctx, **{field: "other"}))
    gate.enter("restore", mode="import")
    with pytest.raises(MaintenanceError):
        store.dreaming_trace_is_visible(uri, ctx)
    with pytest.raises(MaintenanceError):
        store.read_skill_trace_event_page(account_id=ctx.account_id, evidence_uri=uri, after_ordinal=0, limit=1)


def test_trace_read_failure_propagates(guarded_trace):
    store, _, ctx, uri, _ = guarded_trace
    service = Mock()
    service._get_trace_event_store.return_value = store
    store.read_skill_trace_event_page = Mock(side_effect=OSError("trace unavailable"))
    assert MemoryService._dreaming_source(service, uri, replace(ctx, user_id="other")) is None
    store.read_skill_trace_event_page.assert_not_called()
    with pytest.raises(OSError, match="trace unavailable"):
        MemoryService._dreaming_source(service, uri, ctx)
