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


def recovery_job():
    from dataclasses import asdict

    client = _MemoryAGFS()
    fs, llm = NodeFS(client), ExtractionLLM()
    store, turn = finalized_trace(client)
    outbox = OutboxStore(client, fs)
    event = trace_memory_event(turn["uri"], CTX)
    outbox.register_once(event, CTX)
    page = store.read_skill_trace_event_page(account_id=CTX.account_id, evidence_uri=turn["uri"],
                                            after_ordinal=0, limit=32)
    extractor = AgentMemoryExtractor(fs, llm)
    candidates = extractor.extract_candidates(turn["uri"], page["events"], CTX)
    event.payload.update(candidates=[asdict(c) for c in candidates], value_reviews=extractor.value_reviews,
                         completed_extraction_tasks=extractor.completed_tasks, cursor=page["next_ordinal"])
    outbox.save_payload(event)
    return fs, outbox, store, event


def pending_recovery(outbox, event):
    from core.models import OutboxEvent

    path = outbox._uri_to_agfs_path(event.uri) + ".outbox/" + event.event_id + ".json"
    return OutboxEvent(**json.loads(outbox._client.read(path)))


def quota_exception(kind):
    from billing.models import QuotaDecision, QuotaExceededError
    from index.outbox_worker import _AgentMemoryQuotaDeferredError

    if kind == "worker":
        return _AgentMemoryQuotaDeferredError("Account write quota is temporarily unavailable")
    return QuotaExceededError("Account write quota is exhausted", decision=QuotaDecision(action="reject", mode="enforce"))


@pytest.mark.parametrize("kind", ["worker", "billing"])
def test_write_quota_preserves_original_exception_and_committed_progress(kind):
    fs, outbox, store, event = recovery_job()
    error = quota_exception(kind)
    quota_calls = 0
    blocked = True
    def require_quota():
        nonlocal quota_calls
        quota_calls += 1
        if blocked and quota_calls >= 2:
            raise error
    with pytest.raises(type(error)) as caught:
        process_trace_memory(event, trace_store=store, outbox=outbox, fs=fs, llm=ExtractionLLM(),
                             require_model_quota=require_quota)
    assert caught.value is error
    saved = pending_recovery(outbox, event)
    assert saved.payload["committed_indices"] == [0]
    assert saved.payload["committed_count"] == 1
    tool = deepcopy(next(n for n in fs.nodes.values() if n.category == "tool"))
    blocked = False
    process_trace_memory(saved, trace_store=store, outbox=outbox, fs=fs, llm=ExtractionLLM(),
                         require_model_quota=require_quota)
    assert saved.payload["committed_count"] == 2
    assert fs.read_node(tool.uri, CTX) == tool
    assert {n.category: n.metadata["version"] for n in fs.nodes.values()} == {"tool": 1, "experience": 1}


@pytest.mark.parametrize("kind", ["worker", "billing"])
def test_worker_quota_deferral_does_not_consume_retry_or_enter_dlq(kind):
    from index.outbox_worker import OutboxWorker
    from providers.vector_index.in_memory_index import InMemoryVectorIndex
    from tests.unit.server.test_agent_memory import SameEmbedding

    fs, outbox, _, event = recovery_job()
    error = quota_exception(kind)
    def handler(job):
        raise error
    worker = OutboxWorker(InMemoryVectorIndex(), SameEmbedding(), fs=fs, agent_memory_handler=handler)
    result = worker.run_once(outbox, [CTX.account_id])
    assert result.get("deferred") == 1
    assert result["failed"] == 0
    assert result["moved_to_dlq"] == 0
    assert pending_recovery(outbox, event).retry_count == 0


@pytest.mark.parametrize("kind", ["worker", "billing"])
def test_extraction_quota_preserves_completed_tasks_and_candidates(kind):
    fs, outbox, store, event = recovery_job()
    for key in ("candidates", "value_reviews", "completed_extraction_tasks"):
        event.payload.pop(key)
    outbox.save_payload(event)
    error = quota_exception(kind)
    blocked = True
    class LLM(ExtractionLLM):
        def complete_with_tools(self, prompt, tools, tool_choice):
            if tools[0]["name"] == "maintain_agent_memory" and prompt.startswith("Extract only experience;") and blocked:
                raise error
            return super().complete_with_tools(prompt, tools, tool_choice)
    llm = LLM()
    with pytest.raises(type(error)) as caught:
        process_trace_memory(event, trace_store=store, outbox=outbox, fs=fs, llm=llm)
    assert caught.value is error
    saved = pending_recovery(outbox, event)
    assert saved.payload["completed_extraction_tasks"] == ["tool:read_file"]
    assert [c["category"] for c in saved.payload["candidates"]] == ["tool"]
    assert saved.payload["extraction_pending"] is True
    assert not fs.nodes
    blocked = False
    process_trace_memory(saved, trace_store=store, outbox=outbox, fs=fs, llm=llm)
    assert saved.payload["committed_count"] == 2
    assert sum(name == "maintain_agent_memory" and prompt.startswith("Extract only tool;")
               for name, prompt in llm.calls) == 1
    assert {n.category for n in fs.nodes.values()} == {"tool", "experience"}


@pytest.mark.parametrize("kind", ["worker", "billing"])
def test_reextract_quota_saves_completed_reextractions_before_propagating(kind, monkeypatch):
    fs, outbox, store, event = recovery_job()
    event.payload.update(reextract_indices=[0, 1], reextract=True)
    outbox.save_payload(event)
    error = quota_exception(kind)
    blocked = True
    calls = []
    original = AgentMemoryExtractor.reextract_candidate
    def reextract(extractor, trace_uri, events, ctx, candidate):
        calls.append(candidate["category"])
        return original(extractor, trace_uri, events, ctx, candidate)
    monkeypatch.setattr(AgentMemoryExtractor, "reextract_candidate", reextract)
    class LLM(ExtractionLLM):
        def complete_with_tools(self, prompt, tools, tool_choice):
            if tools[0]["name"] == "maintain_agent_memory" and prompt.startswith("Extract only experience;") and blocked:
                raise error
            return super().complete_with_tools(prompt, tools, tool_choice)
    before_reviews = len(event.payload["value_reviews"])
    with pytest.raises(type(error)) as caught:
        process_trace_memory(event, trace_store=store, outbox=outbox, fs=fs, llm=LLM())
    assert caught.value is error
    saved = pending_recovery(outbox, event)
    assert saved.payload["reextract_indices"] == [1]
    assert not saved.payload.get("reextract")
    assert len(saved.payload["value_reviews"]) == before_reviews + 1
    assert not fs.nodes
    blocked = False
    process_trace_memory(saved, trace_store=store, outbox=outbox, fs=fs, llm=LLM())
    assert calls == ["tool", "experience", "experience"]
    assert saved.payload["committed_count"] == 2
    assert {n.category: n.metadata["version"] for n in fs.nodes.values()} == {"tool": 1, "experience": 1}


@pytest.mark.parametrize("failed_index", [0, 1])
@pytest.mark.parametrize("empty_healthy", [False, True])
def test_reextract_failure_isolates_candidates_and_retries_only_pending(failed_index, empty_healthy, monkeypatch):
    fs, outbox, store, event = recovery_job()
    event.payload.update(reextract_indices=[0, 1], reextract=True)
    outbox.save_payload(event)
    healthy_index = 1 - failed_index
    failed_category = ["tool", "experience"][failed_index]
    healthy_category = ["tool", "experience"][healthy_index]
    blocked = True
    calls = []
    original = AgentMemoryExtractor.reextract_candidate
    def reextract(extractor, trace_uri, events, ctx, candidate):
        calls.append(candidate["category"])
        return original(extractor, trace_uri, events, ctx, candidate)
    monkeypatch.setattr(AgentMemoryExtractor, "reextract_candidate", reextract)
    class LLM(ExtractionLLM):
        def complete_with_tools(self, prompt, tools, tool_choice):
            if tools[0]["name"] == "maintain_agent_memory" and prompt.startswith(f"Extract only {failed_category};") and blocked:
                raise RuntimeError("reextract model temporarily unavailable")
            result = super().complete_with_tools(prompt, tools, tool_choice)
            if empty_healthy and tools[0]["name"] == "maintain_agent_memory" and prompt.startswith(f"Extract only {healthy_category};"):
                result[0]["input"]["changes"] = []
            return result
    with pytest.raises(RuntimeError, match="reextract model temporarily unavailable"):
        process_trace_memory(event, trace_store=store, outbox=outbox, fs=fs, llm=LLM())
    saved = pending_recovery(outbox, event)
    assert saved.payload["committed_indices"] == [healthy_index]
    assert saved.payload.get("committed_count", 0) == (1 if healthy_index == 0 else 0)
    assert saved.payload["reextract_indices"] == [failed_index]
    assert [failure["index"] for failure in saved.payload["reextract_failures"]] == [failed_index]
    assert not saved.payload.get("reextract")
    assert {n.category for n in fs.nodes.values()} == (set() if empty_healthy else {healthy_category})
    healthy_nodes = deepcopy(fs.nodes)
    blocked = False
    process_trace_memory(saved, trace_store=store, outbox=outbox, fs=fs, llm=LLM())
    assert calls.count(healthy_category) == 1
    assert calls.count(failed_category) == 2
    assert saved.payload["committed_count"] == 2
    assert not saved.payload.get("reextract_indices")
    assert not saved.payload.get("reextract_failures")
    assert all(fs.read_node(uri, CTX) == node for uri, node in healthy_nodes.items())
    assert {n.category for n in fs.nodes.values()} == ({failed_category} if empty_healthy else {"tool", "experience"})


def test_memory_service_worker_preserves_summary_quota_deferral():
    from billing.models import QuotaDecision
    from index.outbox_worker import OutboxWorker
    from providers.unified_config import OgMemConfig
    from providers.vector_index.in_memory_index import InMemoryVectorIndex
    from server.memory_service import MemoryService
    from tests.unit.server.test_agent_memory import SameEmbedding

    fs, outbox, store, event = recovery_job()
    service = MemoryService(OgMemConfig(agent_memory_enabled=True, index_workers=0))
    service._get_context_fs = lambda: fs
    service._get_outbox_store = lambda fs: outbox
    service._get_trace_event_store = lambda: store
    service._get_shared_vector_index = lambda: None
    service._get_shared_embedder = lambda: None
    service.get_llm = lambda: ExtractionLLM()
    blocked = True
    def quota(account, meter):
        reject = blocked and any(n.category == "tool" for n in fs.nodes.values())
        return QuotaDecision(action="reject" if reject else "allow", mode="enforce")
    worker = OutboxWorker(InMemoryVectorIndex(), SameEmbedding(), fs=fs,
                          agent_memory_handler=service._process_agent_memory, evaluate_billing_quota=quota)
    result = worker.run_once(outbox, [CTX.account_id])
    assert result.get("deferred") == 1
    assert result["failed"] == 0
    assert result["moved_to_dlq"] == 0
    saved = pending_recovery(outbox, event)
    assert saved.retry_count == 0
    assert saved.payload["committed_count"] == 1
    tool = deepcopy(next(n for n in fs.nodes.values() if n.category == "tool"))
    blocked = False
    assert worker.process_event(saved).success
    assert saved.payload["committed_count"] == 2
    assert fs.read_node(tool.uri, CTX) == tool


def combined_recovery_job():
    fs, outbox, store, event = recovery_job()
    event.payload.update(
        candidates=event.payload["candidates"][:1],
        value_reviews=event.payload["value_reviews"][:1],
        completed_extraction_tasks=["tool:read_file"], extraction_pending=True,
        extraction_failures=[{"task": "experience", "error": "RuntimeError: old experience failure"}],
        reextract_indices=[0],
    )
    outbox.save_payload(event)
    return fs, outbox, store, event


class CombinedRecoveryLLM(ExtractionLLM):
    def __init__(self, *, empty_tool=False, error_category=None, error=None):
        super().__init__()
        self.empty_tool = empty_tool
        self.error_category = error_category
        self.error = error
        self.requests = {"tool": 0, "experience": 0}

    def complete_with_tools(self, prompt, tools, tool_choice):
        category = prompt.split()[2].rstrip(";") if tools[0]["name"] == "maintain_agent_memory" else None
        if category:
            self.requests[category] += 1
            if category == self.error_category:
                raise self.error
        result = super().complete_with_tools(prompt, tools, tool_choice)
        if category == "tool" and self.empty_tool:
            result[0]["input"]["changes"] = []
        return result


@pytest.mark.parametrize("empty_tool", [False, True])
def test_combined_recovery_completes_both_stages_with_aligned_indices_and_reviews(empty_tool):
    fs, outbox, store, event = combined_recovery_job()
    llm = CombinedRecoveryLLM(empty_tool=empty_tool)
    process_trace_memory(event, trace_store=store, outbox=outbox, fs=fs, llm=llm)
    saved = pending_recovery(outbox, event)
    assert llm.requests == {"tool": 1, "experience": 1}
    assert saved.payload["committed_indices"] == [0, 1]
    assert saved.payload["committed_count"] == 2
    assert [c["category"] for c in saved.payload["candidates"]] == ["tool", "experience"]
    assert [r["memory_type"] for r in saved.payload["value_reviews"]] == ["tool", "tool", "experience"]
    assert saved.payload["completed_extraction_tasks"] == ["tool:read_file", "experience"]
    assert saved.payload["extraction_pending"] is False
    assert saved.payload["extraction_failures"] == []
    assert saved.payload["reextract_failures"] == []
    assert saved.payload["write_failures"] == []
    assert not saved.payload.get("reextract_indices")
    assert {n.category for n in fs.nodes.values()} == ({"experience"} if empty_tool else {"tool", "experience"})
    assert all(n.metadata["agent_memory_unit_reviews"] for n in fs.nodes.values())


def test_combined_recovery_writes_new_extraction_while_reextract_is_still_failing():
    fs, outbox, store, event = combined_recovery_job()
    llm = CombinedRecoveryLLM(error_category="tool", error=RuntimeError("tool reextract unavailable"))
    with pytest.raises(RuntimeError, match="tool reextract unavailable") as caught:
        process_trace_memory(event, trace_store=store, outbox=outbox, fs=fs, llm=llm)
    assert "old experience failure" not in str(caught.value)
    saved = pending_recovery(outbox, event)
    assert saved.payload["reextract_indices"] == [0]
    assert saved.payload["committed_indices"] == [1]
    assert saved.payload["committed_count"] == 0
    assert saved.payload["extraction_failures"] == []
    assert saved.payload["extraction_pending"] is False
    assert llm.requests == {"tool": 1, "experience": 1}
    experience = deepcopy(next(n for n in fs.nodes.values() if n.category == "experience"))
    assert {n.category for n in fs.nodes.values()} == {"experience"}
    llm.error_category = None
    process_trace_memory(saved, trace_store=store, outbox=outbox, fs=fs, llm=llm)
    assert llm.requests == {"tool": 2, "experience": 1}
    assert saved.payload["committed_count"] == 2
    assert not saved.payload.get("reextract_indices")
    assert saved.payload["reextract_failures"] == []
    assert fs.read_node(experience.uri, CTX) == experience


def test_combined_recovery_writes_reextraction_while_extraction_is_still_failing():
    fs, outbox, store, event = combined_recovery_job()
    llm = CombinedRecoveryLLM(error_category="experience", error=RuntimeError("experience still unavailable"))
    with pytest.raises(RuntimeError, match="experience still unavailable"):
        process_trace_memory(event, trace_store=store, outbox=outbox, fs=fs, llm=llm)
    saved = pending_recovery(outbox, event)
    assert not saved.payload.get("reextract_indices")
    assert saved.payload["committed_indices"] == [0]
    assert saved.payload["committed_count"] == 1
    assert saved.payload["extraction_pending"] is True
    assert llm.requests == {"tool": 1, "experience": 1}
    tool = deepcopy(next(n for n in fs.nodes.values() if n.category == "tool"))
    llm.error_category = None
    process_trace_memory(saved, trace_store=store, outbox=outbox, fs=fs, llm=llm)
    assert llm.requests == {"tool": 1, "experience": 2}
    assert saved.payload["committed_count"] == 2
    assert saved.payload["extraction_failures"] == []
    assert fs.read_node(tool.uri, CTX) == tool


@pytest.mark.parametrize("stage", ["reextract", "extract"])
@pytest.mark.parametrize("kind", ["worker", "billing"])
def test_combined_recovery_quota_saves_each_stage_and_resumes_without_repeating_it(stage, kind):
    fs, outbox, store, event = combined_recovery_job()
    error = quota_exception(kind)
    llm = CombinedRecoveryLLM(error_category="tool" if stage == "reextract" else "experience", error=error)
    with pytest.raises(type(error)) as caught:
        process_trace_memory(event, trace_store=store, outbox=outbox, fs=fs, llm=llm)
    assert caught.value is error
    saved = pending_recovery(outbox, event)
    assert saved.payload["extraction_pending"] is True
    assert saved.payload.get("reextract_indices", []) == ([0] if stage == "reextract" else [])
    assert [r["memory_type"] for r in saved.payload["value_reviews"]] == (["tool"] if stage == "reextract" else ["tool", "tool"])
    assert not fs.nodes
    assert llm.requests == {"tool": 1, "experience": 0 if stage == "reextract" else 1}
    llm.error_category = None
    process_trace_memory(saved, trace_store=store, outbox=outbox, fs=fs, llm=llm)
    assert llm.requests == ({"tool": 2, "experience": 1} if stage == "reextract" else {"tool": 1, "experience": 2})
    assert saved.payload["committed_count"] == 2
    assert saved.payload["extraction_pending"] is False
    assert saved.payload["extraction_failures"] == []
    assert {n.category: n.metadata["version"] for n in fs.nodes.values()} == {"tool": 1, "experience": 1}


def test_combined_recovery_finishes_on_last_worker_attempt_instead_of_entering_dlq(monkeypatch):
    from index.outbox_worker import OutboxWorker, WorkerConfig
    from providers.vector_index.in_memory_index import InMemoryVectorIndex
    from tests.unit.server.test_agent_memory import SameEmbedding

    client = _MemoryAGFS()
    fs = NodeFS(client)
    outbox = OutboxStore(client, fs)
    store, turn = finalized_trace(client)
    event = trace_memory_event(turn["uri"], CTX)
    outbox.register_once(event, CTX)
    llm = CombinedRecoveryLLM(error_category="experience", error=RuntimeError("experience temporarily unavailable"))
    original = ContextWriter.write_candidate
    concurrent = False
    def write(writer, candidate, ctx):
        nonlocal concurrent
        if candidate.category == "tool" and not concurrent:
            concurrent = True
            other_ctx = replace(CTX, session_id="concurrent-combined")
            other_store, other_turn = finalized_trace(client, other_ctx)
            page = other_store.read_skill_trace_event_page(account_id=CTX.account_id, evidence_uri=other_turn["uri"],
                                                          after_ordinal=0, limit=32)
            other = next(c for c in AgentMemoryExtractor(fs, ExtractionLLM()).extract_candidates(
                other_turn["uri"], page["events"], other_ctx) if c.category == "tool")
            original(writer, other, other_ctx)
        return original(writer, candidate, ctx)
    monkeypatch.setattr(ContextWriter, "write_candidate", write)
    worker = OutboxWorker(InMemoryVectorIndex(), SameEmbedding(), fs=fs,
                          config=WorkerConfig(max_retry=2, base_delay_ms=0, max_delay_ms=0),
                          agent_memory_handler=lambda job: process_trace_memory(
                              job, trace_store=store, outbox=outbox, fs=fs, llm=llm))
    first = worker.run_once(outbox, [CTX.account_id])
    assert first["failed"] == 1
    saved = pending_recovery(outbox, event)
    assert saved.retry_count == 1
    assert saved.payload["extraction_pending"] is True
    assert saved.payload["reextract_indices"] == [0]
    llm.error_category = None
    second = worker.run_once(outbox, [CTX.account_id])
    third = worker.run_once(outbox, [CTX.account_id])
    state = outbox.get_event_status(event.uri, event.event_id)
    print("max_retry=2 experience_requests=", llm.requests["experience"], "second=", second,
          "third=", third, "event_status=", state)
    assert second["moved_to_dlq"] + third["moved_to_dlq"] == 0
    assert second["failed"] == 0
    assert state == "DONE"
    assert llm.requests["experience"] == 2
    assert {n.category: n.metadata["version"] for n in fs.nodes.values()} == {"tool": 2, "experience": 1}
    assert len(next(n for n in fs.nodes.values() if n.category == "tool").metadata["provenance_ids"]) == 2


class StageTwoFault:
    """Inject retrieval faults only inside extract_candidates, after real re-extraction."""

    def __init__(self, monkeypatch, fs, site, error=None):
        from types import SimpleNamespace

        self.blocked, self.active = True, False
        self.error = error or RuntimeError("stage two " + site + " unavailable")
        self.seed = seed_experience(fs, "historical_topic", "historical_fact") if site.startswith("node_") else None
        original_extract = AgentMemoryExtractor.extract_candidates
        original_evidence = AgentMemoryExtractor._evidence
        original_read = fs.read_node

        def fail():
            if self.active and self.blocked:
                raise self.error

        def extract(extractor, *args, **kwargs):
            self.active = True
            try:
                if site == "entry":
                    fail()
                result = original_extract(extractor, *args, **kwargs)
                if site == "after_tasks":
                    fail()
                return result
            finally:
                self.active = False

        def evidence(extractor, *args):
            if site == "evidence":
                fail()
            return original_evidence(extractor, *args)

        def embed(texts):
            if site == "embedding":
                fail()
            return [[1.0, 0.0] for _ in texts]

        def search(vector, filters, top_k):
            if site == "search":
                fail()
            if self.active and self.seed:
                return [SimpleNamespace(uri=self.seed.uri, metadata={"agent_memory_unit_key": "historical_fact"})]
            return []

        def read(uri, ctx):
            if self.active and self.seed and uri == self.seed.uri:
                if site == "node_read":
                    fail()
                if site == "node_validation" and self.blocked:
                    return replace(original_read(uri, ctx), owner_space="agent:other")
            return original_read(uri, ctx)

        monkeypatch.setattr(AgentMemoryExtractor, "extract_candidates", extract)
        monkeypatch.setattr(AgentMemoryExtractor, "_evidence", evidence)
        monkeypatch.setattr(fs, "read_node", read)
        self.options = {"embedder": SimpleNamespace(embed_texts=embed),
                        "vector_index": SimpleNamespace(search_by_vector=search)}


@pytest.mark.parametrize("site", ["evidence", "embedding", "search", "node_read", "node_validation", "entry", "after_tasks"])
def test_circuit_stage_two_failure_commits_reextraction_and_resumes_only_pending(site, monkeypatch):
    fs, outbox, store, event = combined_recovery_job()
    fault = StageTwoFault(monkeypatch, fs, site)
    llm = CombinedRecoveryLLM()
    with pytest.raises(RuntimeError, match="Agent memory incomplete:"):
        process_trace_memory(event, trace_store=store, outbox=outbox, fs=fs, llm=llm, **fault.options)
    saved = pending_recovery(outbox, event)
    assert saved.payload["extraction_pending"] is True
    assert not saved.payload.get("reextract_indices")
    assert saved.payload["completed_extraction_tasks"] == (["tool:read_file", "experience"] if site == "after_tasks" else ["tool:read_file"])
    assert saved.payload["committed_indices"] == ([0, 1] if site == "after_tasks" else [0])
    assert saved.payload["extraction_failures"][-1]["task"] == "extraction"
    assert [r["memory_type"] for r in saved.payload["value_reviews"]] == (["tool", "tool", "experience"] if site == "after_tasks" else ["tool", "tool"])
    snapshots = deepcopy(fs.nodes)
    assert next(n for n in snapshots.values() if n.category == "tool").metadata["version"] == 1
    fault.blocked = False
    process_trace_memory(saved, trace_store=store, outbox=outbox, fs=fs, llm=llm, **fault.options)
    assert llm.requests == {"tool": 1, "experience": 1}
    assert saved.payload["extraction_pending"] is False
    assert saved.payload["extraction_failures"] == []
    assert saved.payload["committed_count"] == 2
    assert all(fs.read_node(uri, CTX) == node for uri, node in snapshots.items())


def fail_preparation(monkeypatch, store, site, error=None):
    """Return controls for real trace paging or extractor construction failures."""
    control = {"blocked": True, "ordinals": []}
    error = error or RuntimeError("shared preparation unavailable")
    original_page = store.read_skill_trace_event_page
    original_init = AgentMemoryExtractor.__init__

    def page(**kwargs):
        ordinal = kwargs["after_ordinal"]
        control["ordinals"].append(ordinal)
        if control["blocked"] and site == "first":
            raise error
        result = original_page(**kwargs)
        if control["blocked"] and site in ("later", "stalled"):
            if ordinal:
                raise error
            result = {**result, "events": result["events"][:1], "done": False,
                      "next_ordinal": 1 if site == "later" else 0}
        return result

    def initialize(extractor, *args, **kwargs):
        if control["blocked"] and site == "constructor":
            raise error
        return original_init(extractor, *args, **kwargs)

    monkeypatch.setattr(store, "read_skill_trace_event_page", page)
    monkeypatch.setattr(AgentMemoryExtractor, "__init__", initialize)
    return control


@pytest.mark.parametrize("site", ["first", "later", "stalled", "constructor"])
@pytest.mark.parametrize("reextract", [False, True])
def test_circuit_shared_preparation_failure_commits_healthy_and_preserves_cursor(site, reextract, monkeypatch):
    fs, outbox, store, event = recovery_job()
    event.payload.update(extraction_pending=True, cursor=73)
    if reextract:
        event.payload["reextract_indices"] = [0]
    before_candidates = deepcopy(event.payload["candidates"])
    before_tasks = event.payload["completed_extraction_tasks"][:]
    outbox.save_payload(event)
    control = fail_preparation(monkeypatch, store, site)
    llm = CombinedRecoveryLLM()
    with pytest.raises(RuntimeError, match="Agent memory incomplete:"):
        run(fs, outbox, llm, store, event)
    saved = pending_recovery(outbox, event)
    assert saved.payload["candidates"] == before_candidates
    assert saved.payload["completed_extraction_tasks"] == before_tasks
    assert saved.payload["cursor"] == 73
    assert saved.payload["extraction_pending"] is True
    assert len(saved.payload["extraction_failures"]) == 1
    assert [f["index"] for f in saved.payload.get("reextract_failures", [])] == ([0] if reextract else [])
    assert saved.payload["committed_indices"] == ([1] if reextract else [0, 1])
    assert llm.requests == {"tool": 0, "experience": 0}
    assert all(name == "summarize_agent_memory" for name, _ in llm.calls)
    snapshots = deepcopy(fs.nodes)
    control["blocked"] = False
    run(fs, outbox, llm, store, saved)
    assert saved.payload["extraction_failures"] == []
    assert not saved.payload.get("reextract_failures")
    assert saved.payload["extraction_pending"] is False
    assert saved.payload["committed_count"] == 2
    assert all(fs.read_node(uri, CTX) == node for uri, node in snapshots.items())


@pytest.mark.parametrize("legacy_flag", [False, True])
def test_circuit_reextract_only_preparation_failure_has_no_orphan_extraction_failure(legacy_flag, monkeypatch):
    fs, outbox, store, event = recovery_job()
    event.payload.update({"reextract": True} if legacy_flag else {"reextract_indices": [0]})
    outbox.save_payload(event)
    control = fail_preparation(monkeypatch, store, "first")
    llm = CombinedRecoveryLLM()
    with pytest.raises(RuntimeError, match="Agent memory incomplete:"):
        run(fs, outbox, llm, store, event)
    saved = pending_recovery(outbox, event)
    assert not saved.payload.get("reextract")
    assert saved.payload["reextract_indices"] == [0]
    assert [f["index"] for f in saved.payload["reextract_failures"]] == [0]
    assert not saved.payload.get("extraction_failures")
    assert not saved.payload.get("extraction_pending")
    assert saved.payload["committed_indices"] == [1]
    assert {n.category for n in fs.nodes.values()} == {"experience"}
    control["blocked"] = False
    run(fs, outbox, llm, store, saved)
    assert not saved.payload.get("reextract_indices")
    assert saved.payload["reextract_failures"] == []
    assert not saved.payload.get("extraction_failures")
    assert llm.requests == {"tool": 1, "experience": 0}
    assert saved.payload["committed_count"] == 2


def test_circuit_first_extraction_preparation_failure_stays_pending_and_recovers(monkeypatch):
    fs, outbox, store, event = recovery_job()
    for key in ("candidates", "value_reviews", "completed_extraction_tasks", "cursor"):
        event.payload.pop(key)
    outbox.save_payload(event)
    control = fail_preparation(monkeypatch, store, "first")
    llm = CombinedRecoveryLLM()
    with pytest.raises(RuntimeError, match="Agent memory incomplete:"):
        run(fs, outbox, llm, store, event)
    saved = pending_recovery(outbox, event)
    assert saved.payload["candidates"] == []
    assert saved.payload["extraction_pending"] is True
    assert saved.payload["extraction_failures"][0]["task"] == "extraction"
    assert "cursor" not in saved.payload
    assert not fs.nodes
    assert not llm.calls
    control["blocked"] = False
    run(fs, outbox, llm, store, saved)
    assert {n.category for n in fs.nodes.values()} == {"tool", "experience"}
    assert saved.payload["extraction_pending"] is False
    assert saved.payload["committed_count"] == 2


def test_circuit_preparation_failure_still_records_new_write_conflict_and_commits_other_candidate(monkeypatch):
    fs, outbox, store, event = recovery_job()
    event.payload["extraction_pending"] = True
    outbox.save_payload(event)
    control = fail_preparation(monkeypatch, store, "first")
    original = ContextWriter.write_candidate
    concurrent = False

    def write(writer, candidate, ctx):
        nonlocal concurrent
        if candidate.category == "tool" and not concurrent:
            concurrent = True
            other_ctx = replace(CTX, session_id="preparation-conflict")
            other_store, turn = finalized_trace(fs.client, other_ctx)
            page = other_store.read_skill_trace_event_page(account_id=CTX.account_id, evidence_uri=turn["uri"],
                                                          after_ordinal=0, limit=32)
            other = AgentMemoryExtractor(fs, ExtractionLLM()).extract_candidates(turn["uri"], page["events"], other_ctx)[0]
            original(writer, other, other_ctx)
        return original(writer, candidate, ctx)

    monkeypatch.setattr(ContextWriter, "write_candidate", write)
    llm = CombinedRecoveryLLM()
    with pytest.raises(RuntimeError, match="Agent memory incomplete:"):
        run(fs, outbox, llm, store, event)
    saved = pending_recovery(outbox, event)
    assert concurrent
    assert saved.payload["reextract_indices"] == [0]
    assert saved.payload["committed_indices"] == [1]
    assert len(saved.payload["write_failures"]) == 1
    experience = deepcopy(next(n for n in fs.nodes.values() if n.category == "experience"))
    control["blocked"] = False
    run(fs, outbox, llm, store, saved)
    assert saved.payload["committed_count"] == 2
    assert fs.read_node(experience.uri, CTX) == experience
    tool = next(n for n in fs.nodes.values() if n.category == "tool")
    assert tool.metadata["version"] == 2
    assert len(tool.metadata["provenance_ids"]) == 2


def test_circuit_last_worker_attempt_commits_reextraction_before_failed_retrieval_enters_dlq(monkeypatch):
    from index.outbox_worker import OutboxWorker, WorkerConfig
    from providers.vector_index.in_memory_index import InMemoryVectorIndex
    from tests.unit.server.test_agent_memory import SameEmbedding

    fs, outbox, store, event = combined_recovery_job()
    class LLM(CombinedRecoveryLLM):
        blocked = True

        def complete_with_tools(self, prompt, tools, tool_choice):
            if self.blocked and tools[0]["name"] == "maintain_agent_memory":
                raise RuntimeError("first retry unavailable")
            return super().complete_with_tools(prompt, tools, tool_choice)

    llm = LLM()
    fault = StageTwoFault(monkeypatch, fs, "search")
    fault.blocked = False
    worker = OutboxWorker(InMemoryVectorIndex(), SameEmbedding(), fs=fs,
                          config=WorkerConfig(max_retry=2, base_delay_ms=0, max_delay_ms=0),
                          agent_memory_handler=lambda job: process_trace_memory(
                              job, trace_store=store, outbox=outbox, fs=fs, llm=llm, **fault.options))
    first = worker.run_once(outbox, [CTX.account_id])
    assert first["failed"] == 1
    assert pending_recovery(outbox, event).retry_count == 1
    saved = pending_recovery(outbox, event)
    assert saved.payload["extraction_pending"] is True
    assert saved.payload["reextract_indices"] == [0]
    llm.blocked = False
    fault.blocked = True
    second = worker.run_once(outbox, [CTX.account_id])
    tool = next((n for n in fs.nodes.values() if n.category == "tool"), None)
    assert tool is not None, "last permitted execution must commit the re-extracted tool"
    assert tool.metadata["version"] == 1
    assert second["failed"] == 1
    assert outbox.get_event_status(event.uri, event.event_id) != "DONE"
    final = pending_recovery(outbox, event)
    assert final.retry_count == 2
    assert final.payload["committed_indices"] == [0]
    assert final.payload["extraction_pending"] is True
    assert not final.payload.get("reextract_indices")
    third = worker.run_once(outbox, [CTX.account_id])
    print("last-attempt preparation failure:", second, third, "tool version=", tool.metadata["version"])
    assert second["moved_to_dlq"] + third["moved_to_dlq"] == 1
    assert outbox.get_event_status(event.uri, event.event_id) == "FAILED"
    assert fs.read_node(tool.uri, CTX) == tool


def legacy_circuit_job(*, old_flag=False):
    fs, outbox, store, event = recovery_job()
    event.payload.update(
        candidates=[{"structured_fields": {"items": [{"key": "legacy"}]}}],
        committed_count=4, committed_indices=[0, 3], reextract=old_flag, reextract_indices=[0, 7],
        completed_extraction_tasks=["tool:read_file", "experience"], extraction_pending=False,
        extraction_failures=[{"task": "experience", "error": "obsolete extraction failure"}],
        reextract_failures=[{"index": 7, "error": "obsolete reextract failure"}],
        write_failures=[{"index": 3, "error": "obsolete write failure"}], cursor=93,
    )
    if old_flag:
        event.payload.pop("reextract_indices")
    outbox.save_payload(event)
    return fs, outbox, store, event


@pytest.mark.parametrize("old_flag, result", [(True, "both"), (False, "short"), (False, "empty")])
def test_circuit_legacy_migration_resets_all_array_dependent_state_and_reextracts(old_flag, result):
    fs, outbox, store, event = legacy_circuit_job(old_flag=old_flag)
    before = pending_recovery(outbox, event)
    identity = before.event_id, before.uri, before.payload["context"], before.payload["trace_uri"]
    history = deepcopy(event.payload["value_reviews"])

    class LLM(CombinedRecoveryLLM):
        def complete_with_tools(self, prompt, tools, tool_choice):
            calls = super().complete_with_tools(prompt, tools, tool_choice)
            if tools[0]["name"] == "maintain_agent_memory" and (result == "empty" or (result == "short" and prompt.startswith("Extract only experience;"))):
                calls[0]["input"]["changes"] = []
            return calls

    llm = LLM()
    run(fs, outbox, llm, store, event)
    saved = pending_recovery(outbox, event)
    assert (saved.event_id, saved.uri, saved.payload["context"], saved.payload["trace_uri"]) == identity
    assert saved.payload["value_reviews"][:len(history)] == history
    assert llm.requests == {"tool": 1, "experience": 1}
    assert saved.payload["completed_extraction_tasks"] == ["tool:read_file", "experience"]
    assert saved.payload["committed_count"] == {"both": 2, "short": 1, "empty": 0}[result]
    assert saved.payload["committed_indices"] == {"both": [0, 1], "short": [0], "empty": []}[result]
    assert saved.payload["extraction_pending"] is False
    assert not any(saved.payload.get(k) for k in ("reextract", "reextract_indices", "extraction_failures", "reextract_failures", "write_failures"))
    assert saved.payload["cursor"] != 93
    assert {n.category for n in fs.nodes.values()} == {"both": {"tool", "experience"}, "short": {"tool"}, "empty": set()}[result]


@pytest.mark.parametrize("kind", ["worker", "billing"])
def test_circuit_legacy_reset_is_durable_before_quota_precheck(kind):
    fs, outbox, store, event = legacy_circuit_job(old_flag=True)
    history = deepcopy(event.payload["value_reviews"])
    error = quota_exception(kind)

    def quota():
        saved = pending_recovery(outbox, event)
        assert saved.payload["committed_count"] == 0
        assert saved.payload["extraction_pending"] is True
        assert not any(k in saved.payload for k in ("candidates", "committed_indices", "reextract", "reextract_indices",
                       "completed_extraction_tasks", "extraction_failures", "reextract_failures", "write_failures", "cursor"))
        assert saved.payload["value_reviews"] == history
        raise error

    with pytest.raises(type(error)) as caught:
        process_trace_memory(event, trace_store=store, outbox=outbox, fs=fs, llm=ExtractionLLM(), require_model_quota=quota)
    assert caught.value is error
    assert not fs.nodes


@pytest.mark.parametrize("stage", ["legacy", "preparation", "extraction", "reextraction", "reextraction_failure", "after_write"])
def test_circuit_checkpoint_failure_propagates_and_saved_operation_recovers_idempotently(stage, monkeypatch):
    if stage == "legacy":
        fs, outbox, store, event = legacy_circuit_job(old_flag=True)
    else:
        fs, outbox, store, event = combined_recovery_job()
    llm = CombinedRecoveryLLM()
    if stage == "reextraction_failure":
        llm.error_category, llm.error = "tool", RuntimeError("reextract unavailable")
    control = fail_preparation(monkeypatch, store, "first") if stage == "preparation" else None
    fault = StageTwoFault(monkeypatch, fs, "evidence") if stage == "extraction" else None
    original_save = outbox.save_payload
    failure = OSError("checkpoint unavailable")
    attempts, writes, quota_calls = [], [], []
    original_write = ContextWriter.write_candidate

    def write(writer, candidate, ctx):
        writes.append(candidate.category)
        return original_write(writer, candidate, ctx)

    def quota():
        quota_calls.append(True)

    def save(job):
        payload = job.payload
        target = (stage == "legacy"
                  or stage == "preparation" and payload.get("extraction_failures", [{}])[-1].get("task") == "extraction"
                  or stage == "extraction" and payload.get("extraction_failures", [{}])[-1].get("task") == "extraction"
                  or stage in ("reextraction", "reextraction_failure") and "reextract_failures" in payload
                  or stage == "after_write" and payload.get("committed_indices") == [0])
        if target:
            attempts.append(deepcopy(payload))
            raise failure
        return original_save(job)

    monkeypatch.setattr(ContextWriter, "write_candidate", write)
    monkeypatch.setattr(outbox, "save_payload", save)
    with pytest.raises(OSError) as caught:
        process_trace_memory(event, trace_store=store, outbox=outbox, fs=fs, llm=llm,
                             require_model_quota=quota, **(fault.options if fault else {}))
    assert caught.value is failure
    assert len(attempts) == 1
    assert writes == (["tool"] if stage == "after_write" else [])
    if stage == "legacy":
        assert not quota_calls
    if stage == "after_write":
        assert len(fs.nodes) == 1
        node = deepcopy(next(iter(fs.nodes.values())))
        assert node.metadata["version"] == 1
    else:
        assert not fs.nodes
    monkeypatch.setattr(outbox, "save_payload", original_save)
    if control:
        control["blocked"] = False
    if fault:
        fault.blocked = False
    llm.error_category = None
    restored = pending_recovery(outbox, event)
    run(fs, outbox, llm, store, restored)
    assert {n.category: n.metadata["version"] for n in fs.nodes.values()} == {"tool": 1, "experience": 1}
    assert all(len(n.metadata["provenance_ids"]) == 1 for n in fs.nodes.values())
    if stage == "after_write":
        assert fs.read_node(node.uri, CTX) == node


@pytest.mark.parametrize("kind", ["worker", "billing"])
@pytest.mark.parametrize("stage", ["quota_entry", "trace", "constructor", "reextract", "extract", "summary"])
def test_circuit_quota_identity_defers_worker_without_retry_and_does_not_repeat_completed_stages(stage, kind, monkeypatch):
    from index.outbox_worker import OutboxWorker, WorkerConfig
    from providers.vector_index.in_memory_index import InMemoryVectorIndex
    from tests.unit.server.test_agent_memory import SameEmbedding

    fs, outbox, store, event = combined_recovery_job()
    error = quota_exception(kind)
    control = fail_preparation(monkeypatch, store, "constructor" if stage == "constructor" else "first", error) if stage in ("trace", "constructor") else {"blocked": True}
    fault = StageTwoFault(monkeypatch, fs, "embedding", error) if stage == "extract" else None
    llm = CombinedRecoveryLLM(error_category="tool" if stage == "reextract" else None, error=error)
    quota_calls, observed = 0, []

    def quota():
        nonlocal quota_calls
        quota_calls += 1
        if control["blocked"] and (stage == "quota_entry" or stage == "summary" and quota_calls == 3):
            raise error

    def handler(job):
        try:
            process_trace_memory(job, trace_store=store, outbox=outbox, fs=fs, llm=llm,
                                 require_model_quota=quota, **(fault.options if fault else {}))
        except Exception as exc:
            observed.append(exc)
            raise

    worker = OutboxWorker(InMemoryVectorIndex(), SameEmbedding(), fs=fs,
                          config=WorkerConfig(max_retry=2, base_delay_ms=0, max_delay_ms=0), agent_memory_handler=handler)
    first = worker.run_once(outbox, [CTX.account_id])
    assert observed == [error]
    assert observed[0] is error
    assert first.get("deferred") == 1
    assert first["failed"] == first["moved_to_dlq"] == 0
    saved = pending_recovery(outbox, event)
    assert saved.retry_count == 0
    assert saved.payload.get("committed_indices", []) == ([0] if stage == "summary" else [])
    snapshots = deepcopy(fs.nodes)
    assert bool(snapshots) == (stage == "summary")
    if stage in ("extract", "summary"):
        assert not saved.payload.get("reextract_indices")
    control["blocked"] = False
    if fault:
        fault.blocked = False
    llm.error_category = None
    second = worker.run_once(outbox, [CTX.account_id])
    assert second["failed"] == second["moved_to_dlq"] == 0
    assert outbox.get_event_status(event.uri, event.event_id) == "DONE"
    assert llm.requests == {"tool": 2 if stage == "reextract" else 1, "experience": 1}
    assert all(fs.read_node(uri, CTX) == node for uri, node in snapshots.items())
    assert {n.category: n.metadata["version"] for n in fs.nodes.values()} == {"tool": 1, "experience": 1}
