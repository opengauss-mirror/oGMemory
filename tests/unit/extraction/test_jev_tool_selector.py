"""Tool selection contracts and the actual assembled extraction requests."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from unittest.mock import Mock

import pytest

from core.errors import OperationDeadlineExceededError
from core.models import RequestContext
from core.uri_resolver import URIResolver
from extraction.occurrence_qualification import prompt_fits
from extraction.prompt_assembly import assemble_prepared
from extraction.schemas.registry import SchemaRegistry
from extraction.tool_builder import build_extraction_tools
from extraction.tools import Extractor, _PreparedSpan, _Span
from providers.decision import DecisionConfig, JevDecisionClient
from providers.decision.client import DecisionError
from providers.llm.mock_llm import MockLLM
from providers.llm_observation import capture_llm_events, observe_call


def setup(scores=None, mode="eager", fs=None):
    calls = []

    def transport(payload):
        calls.append(payload)
        answers = {name: {"type": "noul", "noul": (scores or {}).get(name, 0.01)}
                   for name in payload["questions"]}
        return {"answers": answers}

    client = JevDecisionClient(
        DecisionConfig(base_url="https://decision.example", model="jev"), transport=transport
    )
    registry = SchemaRegistry()
    extractor = Extractor(MockLLM(), decision_client=client, mode=mode, fs=fs or Mock(),
                          schema_registry=registry, uri_resolver=URIResolver(registry))
    extractor._llm.complete_json = Mock(side_effect=AssertionError("main LLM selection"))
    ctx = RequestContext("acct", "alice", "agent", "session", "trace")
    source = "alice: I am an engineer. I met Bob yesterday."
    span = _Span(0, 0, source_context=source)
    span.prompt_parts = extractor._build_prompt_parts("English", source, ctx=ctx)
    prepared = _PreparedSpan(span, span.prompt_parts.render(), "sha", source)
    return extractor, prepared, ctx, calls


@pytest.mark.parametrize("mode", ["eager", "lazy"])
@pytest.mark.parametrize(
    "scores,expected,reason",
    [
        ({"tool:extract_event": 0.149}, set(), None),
        ({"tool:extract_event": 0.15}, {"extract_event"}, "top1_floor"),
        ({"tool:extract_event": 0.82, "tool:extract_preference": 0.24}, {"extract_event"}, None),
        ({"tool:extract_profile": 0.25, "tool:extract_event": 0.35},
         {"extract_profile", "extract_event"}, None),
    ],
)
def test_thresholds_and_actual_assembled_menu(mode, scores, expected, reason):
    scores = dict(scores, **{"opt:get_relations": 0.50, "opt:get_access_stats": 0.499})
    extractor, prepared, ctx, calls = setup(scores, mode)
    request = assemble_prepared(extractor, prepared, ctx)
    names = {t["name"] for t in request.tools}
    assert {name for name in names if name.startswith("extract_")} == expected
    assert ("edit_memory" in names) == bool(expected & {"extract_profile", "extract_entity"})
    assert prepared.assembly_state.selection.reason == reason
    assert len(calls) == 1
    if expected:
        assert request.parts.examples == extractor._prompt_manager.render(
            "extraction", "examples", categories=request.contract.categories
        )
        assert request.contract.system_prompt_filtered is False
        assert request.contract.examples_filtered is bool(request.parts.include_examples and request.parts.examples)
        if mode == "lazy":
            assert {"read", "list", "get_relations"} <= names
            assert "get_access_stats" not in names


@pytest.mark.parametrize("mode", ["eager", "lazy"])
def test_multispan_selection_uses_source_and_deduplicates(mode):
    extractor, _, ctx, calls = setup({"tool:extract_event": 0.8}, mode)
    messages = [
        {"role": "user", "content": f"Meeting {index}", "id": f"m{index}"} for index in range(15)
    ]
    spans = [_Span(0, 0), _Span(7, 7), _Span(14, 14), _Span(0, 0)]
    states = extractor._select_spans(spans, messages, datetime(2026, 12, 3), "", ctx)
    assert len(calls) == 3
    assert len({call["state"]["source"] for call in calls}) == 3
    assert states[0].selection is states[3].selection


@pytest.mark.parametrize("include_content", [False, True])
def test_selection_observations_share_request_and_exclude_source(include_content):
    extractor, prepared, ctx, _ = setup({"tool:extract_event": 0.8})
    with capture_llm_events(include_content=include_content) as events:
        observe_call("parent", lambda: assemble_prepared(extractor, prepared, ctx))
    selected = [event for event in events if event["stage"] == "selection"]
    assert {event["event"] for event in selected} == {"request", "result", "usage", "decision"}
    assert len({event["request_id"] for event in selected}) == 1
    assert prepared.source_context not in repr(selected)
    assert next(e for e in selected if e["event"] == "decision")["scores"]["tool:extract_event"] == 0.8


@pytest.mark.parametrize("jev_fails", [False, True])
def test_lazy_eager_recovery_preserves_jev_menu_and_full_fallback(monkeypatch, jev_fails):
    extractor, prepared, ctx, _ = setup({"tool:extract_event": 0.8}, "lazy")
    if jev_fails:
        extractor._decision_client.evaluate = Mock(side_effect=DecisionError("down"))
    monkeypatch.setattr(
        "extraction.extraction_react_loop.ExtractionReActLoop.run",
        Mock(side_effect=RuntimeError("lazy failed")),
    )
    eager = Mock(return_value=[])
    extractor._structure_span_eager = eager
    extractor._structure_prepared_span(prepared, ctx, archive_id="archive")
    eager_tools = {t["name"] for t in eager.call_args.kwargs["extraction_tools"]}
    if jev_fails:
        assert eager_tools == {t["name"] for t in extractor._extraction_tools}
    else:
        assert eager_tools == {"extract_event"}
    assert prepared.assembly_state.attempts[-1].reason == "lazy_eager_recovery"


@pytest.mark.parametrize("mode", ["eager", "lazy"])
@pytest.mark.parametrize("case", ["scoped", "oversize", "full_recovery", "native_edge"])
def test_real_request_example_budgets(mode, case):
    extractor, _, ctx, calls = setup({"tool:extract_event": 0.82}, mode)
    extractor._fs.exists.return_value = False
    padding = {"oversize": 34000, "native_edge": 28500}.get(case, 8000)
    source = "I met Bob yesterday. " + "a" * padding
    prepared = extractor._prepare_span(
        _Span(0, 0), [{"role": "user", "content": source}],
        "English", datetime(2026, 12, 3), "", "", ctx,
    )
    request = assemble_prepared(extractor, prepared, ctx)
    assert len(calls) == 1
    assert request.parts.include_examples is (case != "oversize")
    assert request.parts.system_prompt == extractor._prompt_manager.render(
        "extraction", "system_prompt", session_summary="")
    assert source in request.prompt
    if case == "scoped":
        assert prompt_fits(request.prompt, {"tools": request.tools})
        assert not prompt_fits(request.prompt, {"tools": extractor._extraction_tools})
    elif case == "full_recovery":
        prepared.assembly_state.contract = replace(request.contract, scope="full")
        full = assemble_prepared(extractor, prepared, ctx)
        assert full.contract.scope == "full"
        assert not full.parts.include_examples
        assert {t["name"] for t in extractor._extraction_tools} <= {t["name"] for t in full.tools}
        assert source in full.prompt
    if mode == "lazy" and case in {"scoped", "native_edge"}:
        sent = []
        def capture(**kwargs):
            sent.append(deepcopy(kwargs))
            return [], "[]"
        extractor._llm.complete_with_tools_messages = Mock(side_effect=capture)
        extractor._structure_prepared_span(prepared, ctx, archive_id="archive")
        assert prompt_fits(sent[0]["messages"], {"tools": sent[0]["tools"]})
        assert (request.parts.examples in sent[0]["messages"][0]["content"]) is (case == "scoped")
        assert request.parts.system_prompt in sent[0]["messages"][0]["content"]
        assert source in sent[0]["messages"][-1]["content"]
        assert {t["name"] for t in sent[0]["tools"]} == {"extract_event", "read", "list"}

@pytest.mark.parametrize("case", ["budget", "error", "deadline", "add_only", "no_task"])
@pytest.mark.parametrize("mode", ["eager", "lazy"])
def test_selection_failure_schema_and_no_task_contracts(monkeypatch, case, mode):
    extractor, prepared, ctx, calls = setup({"tool:extract_profile": 0.9}, mode)
    if case == "budget":
        monkeypatch.setattr("extraction.jev_tool_selector.prompt_fits", lambda *args: False)
    elif case in {"error", "deadline"}:
        error = DecisionError("failed") if case == "error" else OperationDeadlineExceededError("expired")
        extractor._decision_client.evaluate = Mock(side_effect=error)
    elif case == "add_only":
        registry = extractor._schema_registry
        registry.register(replace(registry.get("profile"), operation_mode="add_only"))
        extractor._extraction_tools = build_extraction_tools(registry)
    else:
        extractor, prepared, ctx, calls = setup({}, mode)
        extractor._structure_span_eager = Mock(side_effect=AssertionError("no_task extracted"))
        assert extractor._structure_prepared_span(prepared, ctx) == []
        assert len(calls) == 1
        return
    if case == "deadline":
        with pytest.raises(OperationDeadlineExceededError):
            assemble_prepared(extractor, prepared, ctx)
        return
    request = assemble_prepared(extractor, prepared, ctx)
    names = {t["name"] for t in request.tools}
    if case == "add_only":
        assert "extract_profile" in names
        assert not names & {"edit_memory", "append_memory"}
        assert not request.parts.runtime_instruction.strip()
    else:
        assert request.contract.scope == "full"
        assert {t["name"] for t in extractor._extraction_tools} <= names
        assert request.parts.examples == prepared.span.prompt_parts.examples
