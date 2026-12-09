"""Regressions from the Summit Agent trace replay without discarding existing memory."""

from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

import pytest

from commit.context_writer import ContextWriter
from commit.outbox_store import OutboxStore
from extraction.agent_memory import AgentMemoryExtractor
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
