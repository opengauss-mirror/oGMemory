"""Regressions from the Summit Agent trace replay without discarding existing memory."""

import json
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

import extraction.agent_memory as agent_memory_module
from commit.agent_memory import AgentMemoryArchiveBuilder, AgentMemoryPolicy
from commit.context_writer import ContextWriter
from commit.outbox_store import OutboxStore
from core.models import ContextNode
from core.uri_resolver import URIResolver
from extraction.agent_memory import AgentMemoryExtractor, AgentMemoryProposalError, agent_memory_registry
from server.agent_memory import process_trace_memory, trace_memory_event
from tests.unit.server.test_agent_memory import (
    CTX,
    ExtractionLLM,
    NodeFS,
    _MemoryAGFS,
    finalized_trace,
)


def run(fs, outbox, llm, store, event):
    process_trace_memory(event, trace_store=store, outbox=outbox, fs=fs, llm=llm)


class TopicLLM(ExtractionLLM):
    conclusion = "demo_risk"

    def complete_with_tools(self, prompt, tools, tool_choice):
        calls = super().complete_with_tools(prompt, tools, tool_choice)
        if tools[0]["name"] == "maintain_agent_memory" and prompt.startswith(
            "Extract only experience;"
        ):
            change = calls[0]["input"]["changes"][0]
            change.update(
                routing_key="experience",
                key=self.conclusion,
                title=self.conclusion,
                content="Conclusion about " + self.conclusion,
            )
        return calls


def test_generic_experience_route_keeps_distinct_conclusions_and_reuses_same_topic():
    client, llm = _MemoryAGFS(), TopicLLM()
    fs = NodeFS(client)
    outbox = OutboxStore(client, fs)
    for number, topic in enumerate(["demo_risk", "dsh_compatibility", "dsh_compatibility"]):
        llm.conclusion = topic
        ctx = replace(CTX, session_id=f"topic-{number}")
        store, turn = finalized_trace(client, ctx)
        run(fs, outbox, llm, store, trace_memory_event(turn["uri"], ctx))
    nodes = [n for n in fs.nodes.values() if n.category == "experience"]
    assert len(nodes) == 2
    assert {n.metadata["structured_fields"]["key"] for n in nodes} == {
        "demo_risk",
        "dsh_compatibility",
    }
    assert all(not n.uri.endswith("/experience") for n in nodes)
    assert next(n for n in nodes if n.uri.endswith("/dsh_compatibility")).metadata["version"] == 2


def test_existing_generic_node_is_preserved_when_new_conclusion_targets_it():
    client, llm = _MemoryAGFS(), ExtractionLLM()
    fs = NodeFS(client)
    outbox = OutboxStore(client, fs)
    store, turn = finalized_trace(client)
    run(fs, outbox, llm, store, trace_memory_event(turn["uri"], CTX))
    old = next(n for n in fs.nodes.values() if n.category == "experience")
    original = deepcopy(old)
    new_ctx = replace(CTX, session_id="new-topic")
    store, turn = finalized_trace(client, new_ctx)

    class CollisionLLM(TopicLLM):
        conclusion = "dsh_compatibility"

        def complete_with_tools(self, prompt, tools, tool_choice):
            calls = super().complete_with_tools(prompt, tools, tool_choice)
            if tools[0]["name"] == "maintain_agent_memory" and prompt.startswith(
                "Extract only experience;"
            ):
                calls[0]["input"]["changes"][0]["routing_key"] = "batch_planning"
            return calls

    run(fs, outbox, CollisionLLM(), store, trace_memory_event(turn["uri"], new_ctx))
    assert fs.read_node(old.uri, CTX) == original
    assert len([n for n in fs.nodes.values() if n.category == "experience"]) == 2


def test_blank_goal_does_not_call_embedder():
    embedder = type(
        "RejectBlank",
        (),
        {"embed_texts": lambda self, texts: pytest.fail("must not embed a blank goal")},
    )()
    extractor = AgentMemoryExtractor(
        NodeFS(_MemoryAGFS()), None, vector_index=object(), embedder=embedder
    )
    assert extractor._existing(" \n\t ", CTX) == {}


def test_experience_failure_commits_tool_and_only_retries_failed_extraction():
    client = _MemoryAGFS()
    fs, llm = NodeFS(client), ExtractionLLM()
    outbox = OutboxStore(client, fs)
    store, turn = finalized_trace(client)
    event = trace_memory_event(turn["uri"], CTX)
    original = llm.complete_with_tools
    failed = True
    tool_requests = 0

    def invoke(prompt, tools, tool_choice):
        nonlocal tool_requests
        if tools[0]["name"] == "maintain_agent_memory":
            if prompt.startswith("Extract only tool;"):
                tool_requests += 1
            elif failed:
                raise RuntimeError("experience unavailable")
        return original(prompt, tools, tool_choice)

    llm.complete_with_tools = invoke
    with pytest.raises(RuntimeError, match="experience unavailable"):
        run(fs, outbox, llm, store, event)
    assert {n.category for n in fs.nodes.values()} == {"tool"}
    tool = deepcopy(next(iter(fs.nodes.values())))
    failed = False
    run(fs, outbox, llm, store, event)
    assert tool_requests == 1
    assert fs.read_node(tool.uri, CTX) == tool
    assert {n.category for n in fs.nodes.values()} == {"tool", "experience"}


def test_write_failure_does_not_block_other_candidate_and_retry_is_idempotent():
    client, llm = _MemoryAGFS(), ExtractionLLM()
    fs = NodeFS(client)
    outbox = OutboxStore(client, fs)
    store, turn = finalized_trace(client)
    event = trace_memory_event(turn["uri"], CTX)
    original = ContextWriter.write_candidate

    def fail_tool(writer, candidate, ctx):
        if candidate.category == "tool":
            raise RuntimeError("temporary tool write failure")
        return original(writer, candidate, ctx)

    with patch.object(ContextWriter, "write_candidate", fail_tool):
        with pytest.raises(RuntimeError, match="temporary tool write failure"):
            run(fs, outbox, llm, store, event)
    assert {n.category for n in fs.nodes.values()} == {"experience"}
    experience = deepcopy(next(iter(fs.nodes.values())))
    run(fs, outbox, llm, store, event)
    assert fs.read_node(experience.uri, CTX) == experience
    assert {n.category for n in fs.nodes.values()} == {"tool", "experience"}


def test_legacy_candidate_cursor_does_not_skip_reextracted_units():
    client, llm = _MemoryAGFS(), ExtractionLLM()
    fs = NodeFS(client)
    store, turn = finalized_trace(client)
    outbox = OutboxStore(client, fs)
    event = trace_memory_event(turn["uri"], CTX)
    event.payload.update(
        candidates=[{"structured_fields": {"items": [{"key": "legacy"}]}}],
        committed_count=1,
    )
    run(fs, outbox, llm, store, event)
    assert {node.category for node in fs.nodes.values()} == {"tool", "experience"}


# Keep the model boundary scripted; schema, routing, reviews and commits stay real.
class ExperienceLLM(ExtractionLLM):
    def __init__(self, changes, *, review=None):
        super().__init__()
        self.changes = changes
        self.review = review
        self.proposals = []

    def complete_with_tools(self, prompt, tools, tool_choice):
        calls = super().complete_with_tools(prompt, tools, tool_choice)
        if tools[0]["name"] == "maintain_agent_memory":
            changes = self.changes(prompt) if callable(self.changes) else self.changes
            changes = deepcopy(changes)
            wire = json.loads(prompt.split("\nCaptured evidence:\n")[1])
            for change in changes:
                if "key" in change:
                    change["grounding"] = [{"source_id": wire[-1]["source_id"]}]
                for removal in change.get("removals", []):
                    removal["grounding"] = [{"source_id": wire[-1]["source_id"]}]
            calls[0]["input"]["changes"] = changes
        elif tools[0]["name"] == "review_agent_memory":
            proposals = json.loads(prompt.split("Proposals:\n")[1].split("\nCaptured evidence:")[0])
            self.proposals.extend(proposals)
            if self.review:
                self.review(calls[0]["input"]["decisions"])
        return calls


def conclusion(route, key, *, content=None, correction=False):
    return {
        "routing_key": route, "key": key, "title": "Conclusion " + key,
        "content": content or "Conclusion about " + key,
        "corrections": [{"key": key, "reason": "Current evidence revises the conclusion."}]
        if correction else [],
    }


def withdrawal(route, key):
    return {"routing_key": route, "removals": [{"key": key, "reason": "Current evidence withdraws it."}]}


def extract_experience(fs, llm, turn="new", *, existing=None, extractor=None):
    extractor = extractor or AgentMemoryExtractor(fs, llm)
    uri = f"ctx://acct/traces/session/turns/{turn}"
    events = [{"ordinal": 1, "event": {"event_type": "assistant_message",
               "assistant_message": "Current conclusion, rationale and withdrawal evidence."}}]
    return extractor._extract_type(uri, CTX, "experience", extractor._evidence(uri, events), existing or {})


def save_experiences(fs, llm, candidates):
    policy = AgentMemoryPolicy(fs, URIResolver(agent_memory_registry()))
    builder = AgentMemoryArchiveBuilder(llm)
    nodes = []
    for candidate in candidates:
        node = builder.build(candidate, policy.plan(candidate, CTX), CTX)
        fs.write_node(node, CTX)
        nodes.append(fs.read_node(node.uri, CTX))
    return nodes


def seed_experience(fs, route="experience", key="demo_risk", *, withdrawn=False):
    llm = ExperienceLLM([conclusion("seed_route", key)])
    candidate = extract_experience(fs, llm, "seed")[0]
    # Old reserved routes predate the new-node rule; use the real storage policy.
    candidate.routing_key = route
    node = save_experiences(fs, llm, [candidate])[0]
    if withdrawn:
        llm = ExperienceLLM([withdrawal(route, key)])
        node = save_experiences(fs, llm, extract_experience(fs, llm, "seed-withdraw"))[0]
    return node


def seed_dreaming(fs, route):
    node = ContextNode(f"ctx://acct/agents/codex/memories/experiences/{route}",
                       "MEMORY", "experience", 0, CTX.agent_space_name(), "Dreamed conclusion", "",
                       "A separate dreaming observation.", {"routing_key": route, "dreaming_promotion": {}})
    fs.write_node(node, CTX)
    return fs.read_node(node.uri, CTX)


def maintenance_prompts(llm):
    return [p for name, p in llm.calls if name == "maintain_agent_memory"]


@pytest.mark.parametrize("reverse", [False, True])
def test_batch_shared_custom_route_splits_both_conclusions(reverse):
    fs = NodeFS(_MemoryAGFS())
    changes = [conclusion("wtdbg2_migration", key)
               for key in ("makefile_arch_flags", "simde_sse2_porting")]
    llm = ExperienceLLM(changes[::-1] if reverse else changes)
    nodes = save_experiences(fs, llm, extract_experience(fs, llm))
    assert {node.uri.rsplit("/", 1)[-1] for node in nodes} == {"makefile_arch_flags", "simde_sse2_porting"}
    assert all(node.metadata["agent_memory_unit_reviews"] for node in nodes)
    assert len(maintenance_prompts(llm)) == 1


@pytest.mark.parametrize("route", ["experience", "batch_planning"])
def test_cross_turn_collision_preserves_original_node(route):
    fs = NodeFS(_MemoryAGFS())
    original = deepcopy(seed_experience(fs, route))
    llm = ExperienceLLM([conclusion(route, "dsh_compatibility")])
    node = save_experiences(fs, llm, extract_experience(fs, llm))[0]
    assert node.uri.endswith("/dsh_compatibility")
    assert fs.read_node(original.uri, CTX) == original


def test_legacy_reserved_route_maintenance_through_proposals_and_commits():
    fs = NodeFS(_MemoryAGFS())
    original = seed_experience(fs)
    steps = [
        (conclusion("experience", "demo_risk"), "evidence_extend", "Conclusion about demo_risk"),
        (conclusion("experience", "demo_risk", content="Revised risk.", correction=True), "correction", "Revised risk."),
        (withdrawal("experience", "demo_risk"), "remove", None),
        (conclusion("experience", "demo_risk", content="Restored risk.", correction=True), "correction", "Restored risk."),
    ]
    for number, (change, action, content) in enumerate(steps, 2):
        llm = ExperienceLLM([change])
        node = save_experiences(fs, llm, extract_experience(fs, llm, f"step-{number}"))[0]
        assert node.uri == original.uri
        state = node.metadata["agent_memory"]
        assert state["units"]["demo_risk"]["revision"] == number
        assert state["revisions"][-1]["action"] == action
        assert state["units"]["demo_risk"]["withdrawn"] is (content is None)
        assert node.metadata["structured_fields"].get("content") == content
        assert len(maintenance_prompts(llm)) == 2
        assert original.uri in maintenance_prompts(llm)[1]
        if content is not None:
            assert all(p["existing_unit"] for p in llm.proposals)


@pytest.mark.parametrize("action", ["evidence_extend", "correction", "remove"])
@pytest.mark.parametrize("reverse", [False, True])
def test_legacy_maintenance_and_new_topic_share_initial_route(action, reverse):
    fs = NodeFS(_MemoryAGFS())
    original = seed_experience(fs)
    old = withdrawal("experience", "demo_risk") if action == "remove" else conclusion(
        "experience", "demo_risk", content="Revised risk." if action == "correction" else None,
        correction=action == "correction")
    changes = [old, conclusion("experience", "dsh_compatibility")]
    llm = ExperienceLLM(changes[::-1] if reverse else changes)
    nodes = save_experiences(fs, llm, extract_experience(fs, llm))
    assert {n.uri for n in nodes} == {original.uri, original.uri.rsplit("/", 1)[0] + "/dsh_compatibility"}
    updated = fs.read_node(original.uri, CTX)
    assert updated.metadata["agent_memory"]["revisions"][-1]["action"] == action
    assert updated.metadata["agent_memory"]["revisions"][:-1] == original.metadata["agent_memory"]["revisions"]


@pytest.mark.parametrize("final_occupied", [False, True])
def test_dreaming_occupants_are_never_overwritten(final_occupied):
    fs = NodeFS(_MemoryAGFS())
    original = deepcopy(seed_dreaming(fs, "dream_initial"))
    if final_occupied:
        final = deepcopy(seed_dreaming(fs, "demo_risk"))
    llm = ExperienceLLM([conclusion("dream_initial", "demo_risk")])
    if final_occupied:
        with pytest.raises(AgentMemoryProposalError, match="maintenance target owner/category/version mismatch"):
            extract_experience(fs, llm)
        assert fs.read_node(final.uri, CTX) == final
        assert len(maintenance_prompts(llm)) == 2
    else:
        assert save_experiences(fs, llm, extract_experience(fs, llm))[0].uri.endswith("/demo_risk")
    assert fs.read_node(original.uri, CTX) == original


@pytest.mark.parametrize("key,route", [("a__b", "a_b"), ("a--b", "a_b"), ("a-_b", "a_b"), ("a-", "a")])
def test_generated_routes_are_legal_without_changing_conclusion_identity(key, route):
    fs = NodeFS(_MemoryAGFS())
    llm = ExperienceLLM([conclusion("experience", key)])
    extractor = AgentMemoryExtractor(fs, llm)
    candidate = extract_experience(fs, llm, extractor=extractor)[0]
    assert candidate.routing_key == route
    assert extractor._experience_route_from_key(route) == route
    assert candidate.structured_fields["key"] == key
    node = save_experiences(fs, llm, [candidate])[0]
    fields = node.metadata["structured_fields"]
    digest = sha256(json.dumps([fields["title"], fields["content"]], ensure_ascii=False).encode()).hexdigest()
    assert node.metadata["agent_memory_unit_reviews"] == {key: digest}
    assert len(maintenance_prompts(llm)) == 1


@pytest.mark.parametrize("changes,error", [
    ([conclusion("shared", "a__b"), conclusion("shared", "a_b")], "Return routing_key='a_b' exactly once"),
    ([conclusion("shared", "same"), conclusion("shared", "same")], "Return routing_key='shared' exactly once"),
    ([conclusion("experience", "experience")], "reserved"),
    ([conclusion("experience", "experience-")], "reserved"),
])
def test_ambiguous_or_reserved_final_routes_fail_inside_proposal_retry(changes, error):
    fs = NodeFS(_MemoryAGFS())
    llm = ExperienceLLM(changes)
    with pytest.raises(AgentMemoryProposalError, match=error):
        extract_experience(fs, llm)
    assert len(maintenance_prompts(llm)) == 2
    assert llm.proposals == []
    assert not fs.nodes


@pytest.mark.parametrize("state,correction,error", [
    ("same", False, None),
    ("same", True, None),
    ("different", False, "AGENT_MEMORY_EXPERIENCE_REQUIRES_ONE_CONCLUSION"),
    ("withdrawn", False, "AGENT_MEMORY_CORRECTION_REQUIRED"),
    ("withdrawn", True, None),
])
def test_rerouted_final_target_uses_its_own_maintenance_state(state, correction, error):
    fs = NodeFS(_MemoryAGFS())
    original = deepcopy(seed_experience(fs, "demo_risk", "other" if state == "different" else "demo_risk",
                                        withdrawn=state == "withdrawn"))
    def changes(prompt):
        # Repair against the supplied final URI, without hiding invalid operations.
        route = "demo_risk" if "Repair the proposal:" in prompt else "experience"
        return [conclusion(route, "demo_risk", content="Revised risk." if correction else None,
                           correction=correction and "Repair the proposal:" in prompt)]
    llm = ExperienceLLM(changes)
    if error:
        with pytest.raises(AgentMemoryProposalError, match=error):
            extract_experience(fs, llm)
        assert fs.read_node(original.uri, CTX) == original
    else:
        node = save_experiences(fs, llm, extract_experience(fs, llm))[0]
        assert node.uri == original.uri
        assert node.metadata["agent_memory"]["units"]["demo_risk"]["revision"] == (3 if state == "withdrawn" else 2)
    assert len(maintenance_prompts(llm)) == 2
    assert original.uri in maintenance_prompts(llm)[1].split("Current maintenance state:\n")[1]


def test_review_filter_keeps_original_routing_position_and_digest():
    fs = NodeFS(_MemoryAGFS())
    def review(decisions):
        decisions[0]["keep"] = False
        decisions[1]["fields"]["content"] = "Distilled portable SSE2 conclusion."
    llm = ExperienceLLM([conclusion("shared", "makefile_arch_flags"), conclusion("shared", "simde_sse2_porting")],
                        review=review)
    candidate = extract_experience(fs, llm)[0]
    assert candidate.routing_key == "simde_sse2_porting"
    assert candidate.value_review["routing_keys"] == ["makefile_arch_flags", "simde_sse2_porting"]
    assert candidate.value_review["decisions"][1]["id"] == "1:simde_sse2_porting"
    node = save_experiences(fs, llm, [candidate])[0]
    fields = node.metadata["structured_fields"]
    assert fields["content"] == "Distilled portable SSE2 conclusion."
    digest = sha256(json.dumps([fields["title"], fields["content"]], ensure_ascii=False).encode()).hexdigest()
    assert node.metadata["agent_memory_unit_reviews"] == {"simde_sse2_porting": digest}
    assert len(fs.nodes) == 1


def test_review_time_occupancy_does_not_redirect_reviewed_candidate():
    fs = NodeFS(_MemoryAGFS())
    captured = []
    def review(decisions):
        captured.append(deepcopy(seed_experience(fs, "custom_route", "other")))
    llm = ExperienceLLM([conclusion("custom_route", "demo_risk")], review=review)
    with pytest.raises(ValueError, match="Reconsider the supplied current target snapshots"):
        extract_experience(fs, llm)
    assert list(fs.nodes) == [captured[0].uri]
    assert fs.read_node(captured[0].uri, CTX) == captured[0]


@pytest.mark.parametrize("state", ["missing", "same", "different"])
def test_reextract_candidate_locks_target_in_both_parses(state):
    fs = NodeFS(_MemoryAGFS())
    original = None if state == "missing" else deepcopy(seed_experience(
        fs, "locked_route", "other" if state == "different" else "demo_risk"))
    llm = ExperienceLLM([conclusion("locked_route", "demo_risk")])
    extractor = AgentMemoryExtractor(fs, llm)
    events = [{"ordinal": 1, "event": {"event_type": "assistant_message", "assistant_message": "Current conclusion."}}]
    if state == "different":
        with pytest.raises(AgentMemoryProposalError, match="AGENT_MEMORY_EXPERIENCE_REQUIRES_ONE_CONCLUSION"):
            extractor.reextract_candidate("ctx://acct/traces/session/turns/reextract", events, CTX,
                                          {"category": "experience", "routing_key": "locked_route"})
    else:
        candidates = extractor.reextract_candidate("ctx://acct/traces/session/turns/reextract", events, CTX,
                                                  {"category": "experience", "routing_key": "locked_route"})
        assert [c.routing_key for c in candidates] == ["locked_route"]
    if original:
        assert fs.read_node(original.uri, CTX) == original


@pytest.mark.parametrize("after_review", [False, True])
def test_target_lock_is_checked_by_parser_even_without_enum(after_review):
    fs = NodeFS(_MemoryAGFS())
    llm = ExperienceLLM([])
    extractor = AgentMemoryExtractor(fs, llm)
    uri = "ctx://acct/traces/session/turns/locked"
    events = [{"ordinal": 1, "event": {"event_type": "assistant_message", "assistant_message": "Evidence."}}]
    _, sources, lines, _ = extractor._evidence(uri, events)
    proposal = conclusion("wrong_target", "demo_risk")
    proposal["grounding"] = [{"source_id": next(iter(sources))}]
    with pytest.raises(ValueError, match="target"):
        extractor._parse_candidates([{"tool": "maintain_agent_memory", "input": {"changes": [proposal]}}],
                                    uri, CTX, sources, lines, {}, "experience",
                                    target_key="locked_route", allow_reroute=not after_review)


@pytest.mark.parametrize("routes", [("batch_planning",), ("batch_planning", "response_planning")])
def test_distinct_routes_for_same_conclusion_remain_compatible(routes):
    fs = NodeFS(_MemoryAGFS())
    for turn in ("first", "second"):
        llm = ExperienceLLM([conclusion(route, "batch_limit") for route in routes])
        nodes = save_experiences(fs, llm, extract_experience(fs, llm, turn))
        assert {n.uri.rsplit("/", 1)[-1] for n in nodes} == set(routes)
    assert len(fs.nodes) == len(routes)
    assert all(n.metadata["version"] == 2 for n in fs.nodes.values())


@pytest.mark.parametrize("change,error", [
    (withdrawal("experience", "missing"), "Withdrawals require a supplied existing unit"),
    (conclusion("experience", "missing", correction=True), "routing_key='experience' is reserved"),
])
def test_invalid_maintenance_does_not_gain_new_route(change, error):
    fs = NodeFS(_MemoryAGFS())
    original = deepcopy(seed_experience(fs))
    llm = ExperienceLLM([change])
    with pytest.raises(AgentMemoryProposalError, match=error):
        extract_experience(fs, llm)
    assert fs.nodes == {original.uri: original}


def test_reserved_routes_follow_loaded_definition_stem_and_current_directory(monkeypatch, tmp_path):
    definitions = Path(agent_memory_module.__file__).parent / "schemas/agent_definitions"
    renamed = tmp_path / "custom_container.yaml"
    renamed.write_text((definitions / "agent_experience.yaml").read_text())
    original_glob = Path.glob
    def glob(path, pattern):
        if path == definitions:
            return iter([definitions / "agent_tool.yaml", renamed])
        return original_glob(path, pattern)
    monkeypatch.setattr(Path, "glob", glob)
    fs = NodeFS(_MemoryAGFS())
    llm = ExperienceLLM([conclusion("custom_container", "demo_risk")])
    extractor = AgentMemoryExtractor(fs, llm)
    schema = extractor.registry.get("experience")
    extractor.registry.register(replace(schema, directory="ctx://{{ account_id }}/agents/{{ agent_id }}/memories/lessons/"))
    assert extract_experience(fs, llm, extractor=extractor)[0].routing_key == "demo_risk"
    llm.changes = [conclusion("lessons", "demo_risk")]
    assert extract_experience(fs, llm, extractor=extractor)[0].routing_key == "demo_risk"
    llm.changes = [conclusion("agent_tool", "demo_risk")]
    assert extract_experience(fs, llm, extractor=extractor)[0].routing_key == "agent_tool"
    llm.changes = [conclusion("agent_experience", "demo_risk")]
    assert extract_experience(fs, llm, extractor=extractor)[0].routing_key == "agent_experience"
    resolver = URIResolver(agent_memory_registry())
    assert "tool" in extractor._reserved_experience_routes("tool", resolver, CTX)
    assert "experience" not in extractor._reserved_experience_routes("tool", resolver, CTX)


@pytest.mark.parametrize("withdrawn", [False, True], ids=["active", "withdrawn"])
def test_new_conclusion_with_removal_cannot_reuse_reserved_history_route(withdrawn):
    fs = NodeFS(_MemoryAGFS())
    original = deepcopy(seed_experience(fs, withdrawn=withdrawn))
    change = conclusion("experience", "new_topic")
    change["removals"] = withdrawal("experience", "demo_risk")["removals"]
    llm = ExperienceLLM([change])
    with pytest.raises(AgentMemoryProposalError, match="routing_key='experience' is reserved"):
        save_experiences(fs, llm, extract_experience(fs, llm))
    assert len(maintenance_prompts(llm)) == 2
    assert llm.proposals == []
    assert fs.nodes == {original.uri: original}
    assert "new_topic" not in fs.read_node(original.uri, CTX).metadata["agent_memory"]["units"]
