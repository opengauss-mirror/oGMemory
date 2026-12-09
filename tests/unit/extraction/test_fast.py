from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from commit.write_receipts import WriteDeadlineExceededError
from core.errors import WriteRejectedBeforePersistenceError
from core.dreaming_evidence import EVIDENCE_KEY, verified_assertions
from core.models import ContextNode, RequestContext
from core.uri_resolver import URIResolver
from extraction.fast import FastExtractor
from extraction.prefetch import PrefetchResult
from extraction.schemas.registry import SchemaRegistry
from service.api import MemoryWriteAPI
from tests.unit.commit.test_memory_identity import MemoryFS
from tests.unit.extraction.test_tool_result_stub_extraction import _stub


def test_budgeted_fast_parts_restore_the_same_slices_and_source_ids():
    ctx = RequestContext("account", "reader", "agent", "session", "trace")
    model = SimpleNamespace(complete_with_tools=Mock(return_value=[_summary("Joanna documented the launch.")]))
    extractor = FastExtractor(model)
    api = MemoryWriteAPI.__new__(MemoryWriteAPI)
    api._fast_extraction = True
    api._fast_extractor = extractor
    batch = {}
    checkpoint = SimpleNamespace(slot="chunk:3", record=None, journal=SimpleNamespace(
        batch=batch, mutate=lambda update: update(batch)))
    quote = "I prefer written launch reports."
    filler = "The meeting was recorded. " * 1200
    fields = "".join(f"Field{i}: launch\n" for i in range(650))
    opening = "".join(f"Header{i}: notes\n" for i in range(650))
    text = opening + "Reader: " + "Discussion continued. " * 24 + "\nJoanna: Report\nMinutes from the meeting.\n" + fields + filler + quote + " " + filler
    messages = [{"role": "user", "content": text, "id": "report"},
                {"role": "user", "content": "Joanna filed the report.", "id": "update"}]
    parts = list(api.fast_source_parts(messages, checkpoint, None, "", ""))
    assert len(parts) > 2
    extractor.source_ranges = Mock(wraps=extractor.source_ranges)
    assert list(api.fast_source_parts(messages, checkpoint, None, "", "")) == parts
    assert extractor.source_ranges.call_count == 0
    fragments = [m for _, part, _ in parts for m in part if m["id"] == "report"]
    assert "".join(m["content"] for m in fragments) == text
    quoted, = [m for m in fragments if quote in m["content"]]
    assert "Joanna:" in quoted["_fast_context"]
    summaries = [extractor.extract(part, ctx, archive_id="archive", source_part=source_part)[0]
                 for _, part, source_part in parts]
    assert len({s.routing_key for s in summaries}) == len(parts)
    assert model.complete_with_tools.call_count == len(parts)
    assert list(api.fast_source_parts(messages[1:], SimpleNamespace(
        slot="chunk:4", record=None, journal=checkpoint.journal), None, "", "")) == [("chunk:4", messages[1:], None)]


@pytest.mark.parametrize(("budget", "offset", "quote"), [
    (70, 38, "Nora now works as a teacher"),
    (55, 6, "Nora now works as a teacher"),
    (70, 20, "Nora now works as a teacher in a local school"),
    (70, 2, "Nora now works as a teacher in a local school near the riverbed"),
])
def test_fast_prioritizes_source_over_tool_stats(budget, offset, quote):
    from extraction.occurrence_qualification import remaining_prompt_chars

    message = {"role": "user", "id": "report", "content": "x" * offset + quote + "z" * (512 - offset - len(quote))}
    model = Mock(return_value=[_summary("Meeting recorded.")])
    extractor = FastExtractor(SimpleNamespace(complete_with_tools=model))
    schema = {"tools": list(extractor._fast_tools.values())}
    _, fixed = extractor._source_prompt([{**message, "content": ""}], None, "", "T")
    stats = "T" * (remaining_prompt_chars(fixed, schema) - budget + 1)
    ctx = RequestContext("account", "reader", "agent", "session", "trace")
    api = MemoryWriteAPI(MemoryFS(), extractor._llm, extraction_mode="fast")
    api.commit_session([message], ctx, tool_stats_text=stats + '\\' * 16000)
    model.assert_called_once()
    request = model.call_args.kwargs
    assert quote in request["prompt"]
    assert remaining_prompt_chars(request["prompt"], {"tools": request["tools"]}) >= 0


def test_split_fast_reply_retains_assistant_question_as_reference():
    question = "Do you prefer written launch reports?"
    messages = [{"role": "assistant", "content": "x" * 20000 + question},
                {"role": "user", "content": "Yes, always."}]
    model = Mock(return_value=[_summary("User confirmed the preference.")])
    extractor = FastExtractor(SimpleNamespace(complete_with_tools=model))
    ranges = extractor.source_ranges(messages, None, "", "")
    ctx = RequestContext("account", "reader", "agent", "session", "trace")
    for batch, part in extractor.source_parts(messages, ranges):
        extractor.extract(batch, ctx, source_part=part)
    reference, source = model.call_args.kwargs["prompt"].split("Current source:")
    assert question in reference
    assert "Yes, always." in source


def test_direct_fast_receipt_write_volume_scales_with_parts(monkeypatch):
    fs = MemoryFS()
    ctx = RequestContext("account", "reader", "agent", "session", "trace")
    model = Mock(return_value=[_summary("Meeting recorded.")])
    api = MemoryWriteAPI(fs, SimpleNamespace(complete_with_tools=model), extraction_mode="fast")
    write = fs.write_node
    sizes = []

    def measured_write(node, ctx):
        if node.category == "stage_result":
            sizes.append(len(node.content.encode()))
        return write(node, ctx)

    monkeypatch.setattr(fs, "write_node", measured_write)
    measurements = []
    for count in (4500, 9000):
        sizes.clear()
        result = api.commit_session([{"role": "user", "id": "long", "content": "Meeting recorded. " * count}], ctx)
        measurements.append((result["writes_completed"], sum(sizes)))
    (parts, size), (more_parts, more_bytes) = measurements
    assert more_parts == 2 * parts
    assert more_bytes <= 2.5 * size


@pytest.mark.parametrize(("extra", "calls"), [(0, 1), (4000, 2)])
def test_direct_fast_split_reserves_current_profile(extra, calls):
    from extraction.occurrence_qualification import remaining_prompt_chars

    ctx = RequestContext("account", "reader", "agent", "session", "trace")
    fs = MemoryFS()
    uri = URIResolver(SchemaRegistry()).resolve("profile", {}, ctx)
    profile = "I prefer written reports. " * 80
    fs.write_node(ContextNode(uri, "MEMORY", "profile", 0, ctx.user_space_name(),
                              "Profile", "- Profile", profile, {}), ctx)
    model = Mock(return_value=[_summary("Meeting recorded.")])
    api = MemoryWriteAPI(fs, SimpleNamespace(complete_with_tools=model), extraction_mode="fast")
    extractor = api._fast_extractor
    messages = [{"role": "user", "id": "minutes", "content": ""}]
    _, prompt = extractor._source_prompt(messages, None, "", "")
    room = remaining_prompt_chars(prompt, {"tools": list(extractor._fast_tools.values())})
    quote = "Nora now works as a teacher in a local school near the riverbed"
    pad = "x" * ((room - 500 + extra) // 2)
    messages[0]["content"] = pad + quote + pad
    result = api.commit_session(messages, ctx)
    assert result["writes_completed"] == model.call_count == calls
    assert all(profile in call.kwargs["prompt"] for call in model.call_args_list)
    assert any(quote in call.kwargs["prompt"] for call in model.call_args_list)


@pytest.mark.parametrize("first_summary", ["Meeting recorded.", ""])
def test_fast_preserves_full_source_and_profile_with_a_tight_request_budget(first_summary):
    from datetime import datetime
    from extraction.occurrence_qualification import remaining_prompt_chars

    ctx = RequestContext("account", "reader", "agent", "session", "trace")
    fs = MemoryFS()
    model = Mock(side_effect=[[_summary(first_summary)], [_summary("Reports confirmed.")]])
    api = MemoryWriteAPI(fs, SimpleNamespace(complete_with_tools=model), extraction_mode="fast")
    extractor = api._fast_extractor
    uri = URIResolver(SchemaRegistry()).resolve("profile", {}, ctx)
    node = ContextNode(uri, "MEMORY", "profile", 0, ctx.user_space_name(), "Profile", "- Profile", "P", {})
    fs.write_node(node, ctx)
    message = {"role": "user", "id": "minutes", "content": ""}
    when = datetime(2026, 12, 10, 12)
    _, prompt = extractor._source_prompt([message], when, "", "")
    schema = {"tools": extractor._tools_for_profile(extractor._request_tools, True)}
    room = remaining_prompt_chars(prompt + extractor.profile_context(ctx), schema)
    node.content = "P" * (room - 70 + 1)
    fs.write_node(node, ctx)
    quote = "Nora now works as a teacher in a local school near the riverbed"
    message["content"] = "xx" + quote + "z" * 9
    result = api.commit_session([message], ctx, session_time=when)
    assert result["writes_completed"] == 1
    stored, = [n for n in fs.nodes.values() if n.category == "session_summary"]
    assert (first_summary or "Reports confirmed.") in stored.content
    assert model.call_count == 2
    offered = [{tool["name"] for tool in call.kwargs["tools"]} for call in model.call_args_list]
    assert offered[0] & offered[1] == {"summarize_session"}
    assert offered[0] | offered[1] == {tool["name"] for tool in schema["tools"]}
    for call in model.call_args_list:
        assert quote in call.kwargs["prompt"]
        assert node.content in call.kwargs["prompt"]
        assert remaining_prompt_chars(call.kwargs["prompt"], {"tools": call.kwargs["tools"]}) >= 0


def test_profile_budget_keeps_a_recalled_entity_in_the_model_request():
    from datetime import datetime
    from extraction.occurrence_qualification import remaining_prompt_chars

    ctx = RequestContext("account", "reader", "agent", "session", "trace")
    fs = MemoryFS()
    resolver = URIResolver(SchemaRegistry())
    profile_uri = resolver.resolve("profile", {}, ctx)
    team_uri = resolver.resolve("entity", {"routing_key": "team"}, ctx)
    profile = ContextNode(profile_uri, "MEMORY", "profile", 0, ctx.user_space_name(), "Profile", "- Profile", "P", {})
    team = ContextNode(team_uri, "MEMORY", "entity", 0, ctx.user_space_name(), "Team", "Team", "Team formed.",
                       {"object_name": "Team", "routing_key": "team"})
    fs.write_node(profile, ctx)
    fs.write_node(team, ctx)
    index = Mock()
    hit = SimpleNamespace(uri=team_uri, score=.99, abstract="Team")
    index.search_by_vector.side_effect = lambda **kw: [hit] if kw["filters"]["category"] == "entity" else []
    embedder = SimpleNamespace(embed_texts=lambda texts: [[1.] for _ in texts])
    fact = "Team hired a designer."
    model = Mock(return_value=[_summary(fact)])
    api = MemoryWriteAPI(fs, SimpleNamespace(complete_with_tools=model), extraction_mode="fast",
                         vector_index=index, embedder=embedder)
    extractor = api._fast_extractor
    when = datetime(2026, 12, 10, 12)
    messages = [{"role": "user", "id": "report", "content": fact}]
    _, prompt = extractor._source_prompt(messages, when, "", "")
    tools = extractor._tools_for_profile(extractor._request_tools, True)
    room = remaining_prompt_chars(prompt + extractor.profile_context(ctx), {"tools": tools})
    profile.content = "P" * (room - 100 + 1)
    fs.write_node(profile, ctx)
    api.commit_session(messages, ctx, session_time=when)
    assert any(team_uri in call.kwargs["prompt"] and team.content in call.kwargs["prompt"]
               and any(t["name"] == "append_memory" for t in call.kwargs["tools"])
               for call in model.call_args_list)


@pytest.mark.parametrize("quote", ["Nora now works\nas a teacher", "Nora earned her Ph.D. in chemistry"])
def test_fast_preserves_quotes_across_sentence_cuts(quote):
    ctx = RequestContext("account", "reader", "agent", "session", "trace")
    model = Mock(return_value=[_summary("Meeting recorded.")])
    api = MemoryWriteAPI(MemoryFS(), SimpleNamespace(complete_with_tools=model), extraction_mode="fast")
    message = {"role": "user", "id": "report", "content": "x" * 18000 + quote + "z" * 18000}
    api.commit_session([message], ctx)
    assert model.call_count > 1
    assert any(quote in call.kwargs["prompt"].split("Current source:")[1] for call in model.call_args_list)


def test_direct_fast_parts_append_to_the_latest_entity_version():
    ctx = RequestContext("account", "reader", "agent", "session", "trace")
    fs = MemoryFS()
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "team"}, ctx)
    fs.write_node(ContextNode(uri, "MEMORY", "entity", 0, ctx.user_space_name(),
                              "Team", "Team", "# Team\n\n## Facts\n- Team formed.",
                              {"object_name": "Team", "routing_key": "team"}), ctx)
    facts = ("Team hired a designer.", "Team shipped the release.")

    def respond(prompt, **kwargs):
        source = prompt.split("Current source:\n", 1)[1].split("Existing memory context:", 1)[0]
        calls = [_summary("Meeting recorded.")]
        for fact in facts:
            if fact in source:
                calls.append({"tool": "append_memory", "input": {
                    "target_uri": uri, "expected_version": fs.read_node(uri, ctx).metadata["version"],
                    "text": "- " + fact, "abstract": fact, "overview": "- " + fact,
                    "evidence_quote": fact, "confidence": .98,
                }})
        return calls

    def prefetch(*args):
        node = fs.read_node(uri, ctx)
        return PrefetchResult(read_nodes={uri: node}, read_versions={uri: node.metadata["version"]}, messages=[])

    model = SimpleNamespace(complete_with_tools=Mock(side_effect=respond))
    api = MemoryWriteAPI(fs, model, extraction_mode="fast")
    api._fast_extractor._prefetch = prefetch
    messages = [{"role": "user", "id": str(i), "content": fact + " Meeting recorded." * 1200}
                for i, fact in enumerate(facts)]
    result = api.commit_session(messages, ctx)
    stored = fs.read_node(uri, ctx)
    assert stored.metadata["version"] == 3
    assert all(fact in stored.content for fact in facts)
    assert sum(plan["target_uri"] == uri for plan in result["plans"]) == 2


@pytest.mark.parametrize('rejection', [WriteRejectedBeforePersistenceError, WriteDeadlineExceededError])
def test_direct_fast_commit_resumes_after_model_failure(monkeypatch, rejection):
    from service.fast_resume import FastCommitInterrupted

    ctx = RequestContext("account", "reader", "agent", "session", "trace")
    messages = [{"role": "user", "id": "minutes", "content": "Meeting recorded. " * 4500}]
    fs = MemoryFS()
    model = SimpleNamespace(complete_with_tools=Mock(side_effect=[
        [_summary("Meeting recorded.")], RuntimeError("model unavailable"),
    ]))
    api = MemoryWriteAPI(fs, model, extraction_mode="fast")
    with pytest.raises(FastCommitInterrupted) as failure:
        api.commit_session(messages, ctx)
    progress = failure.value.progress
    assert progress["completed_parts"] == progress["result"]["writes_completed"] == 1
    assert progress["retryable"]

    model.complete_with_tools.reset_mock(side_effect=True)
    model.complete_with_tools.return_value = [_summary("Meeting recorded.")]
    restarted = MemoryWriteAPI(fs, model, extraction_mode="fast")
    with monkeypatch.context() as patch:
        patch.setattr(restarted._session_writer, "write_candidate",
                      Mock(side_effect=rejection("storage busy")))
        with pytest.raises(FastCommitInterrupted) as rejected:
            restarted.commit_session(messages, ctx, resume_id=progress["resume_id"])
    assert rejected.value.progress["completed_parts"] == 1
    assert rejected.value.progress["retryable"]
    result = restarted.commit_session(messages, ctx, resume_id=progress["resume_id"])
    assert result["writes_completed"] == progress["total_parts"]
    assert model.complete_with_tools.call_count == progress["total_parts"] - 1
    assert restarted.get_fast_commit_status(progress["resume_id"], ctx)["result"] == result


@pytest.mark.parametrize("role", ["user", "tool", "toolResult", "tool_result"])
def test_hard_cut_completes_entity_update_quote(role):
    quote = "Nora now works as a teacher"
    filler = "meeting recorded " * 1800
    messages = [{"role": role, "content": filler + quote + filler, "id": "report"}]
    extractor = FastExtractor(Mock())
    stats = "Tool usage: lookup called once."
    bounds = extractor.source_ranges(messages, None, "", stats)
    visible = []
    for part, _ in extractor.source_parts(messages, bounds):
        current, prompt = extractor._source_prompt(part, None, "", stats)
        if quote in current:
            assert stats in prompt
            visible.append(part[0])
    fragment, = visible
    node = SimpleNamespace(category="entity", metadata={"object_name": "Nora"})
    reads = PrefetchResult(read_nodes={"nora": node})
    extractor._verify_update({"target_uri": "nora", "evidence_quote": quote}, reads,
                             [fragment["content"]], fragment["_fast_overlap"])


def test_fast_extracts_card_and_summary_and_applies_read_bound_edit_in_one_call():
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    nate_uri = "ctx://acme/users/alice/memories/entities/nate"
    nate = ContextNode(
        nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(), "Nate lives in Denver.",
        "- Lives in Denver.", "# Nate\n\n## Home\n- Lives in Denver.",
        {"version": 3, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    )
    source = "Nate moved to Boston in May. Alice adopted a cat named Fern."
    llm = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "edit_memory", "input": {
            "target_uri": nate_uri, "expected_version": 3, "search": "- Lives in Denver.",
            "replacement": "- Moved from Denver to Boston in May.",
            "abstract": "Nate lives in Boston.", "overview": "- Lives in Boston.",
            "evidence_quote": "Nate moved to Boston in May.", "confidence": 0.95,
        }},
        {"tool": "extract_entity", "input": {
            "object_name": "Fern", "scope_ref": "", "routing_key": "fern",
            "abstract": "Fern is Alice's cat.", "overview": "- Alice adopted Fern.",
            "content": "# Fern\n\n## Identity\n- Fern is Alice's cat.", "confidence": 0.95,
        }},
        {"tool": "summarize_session", "input": {
            "events_with_dates": "[May] Nate moved to Boston.",
            "facts_and_details": "Alice adopted a cat named Fern.",
            "preferences": "", "plans_and_intentions": "",
        }},
    ]))
    extractor = FastExtractor(llm, card_format_enabled=True)
    extractor._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {nate_uri}\nVersion: 3\n{nate.content}"],
        read_nodes={nate_uri: nate}, read_versions={nate_uri: 3},
    )))

    items = extractor.extract(
        [{"role": "user", "content": source, "id": "m1"}],
        ctx, datetime(2026, 5, 10), archive_id="archive1",
    )

    llm.complete_with_tools.assert_called_once()
    assert nate_uri in llm.complete_with_tools.call_args.kwargs["prompt"]
    assert [item.category for item in items] == ["entity", "entity", "session_summary"]
    assert items[0].target_uri == nate_uri
    assert items[0].expected_version == 3
    assert "Moved from Denver to Boston" in items[0].content
    assert items[1].routing_key == "fern"
    assert "Alice adopted a cat named Fern." in items[2].content
    assert all(item.provenance_ids for item in items)
    offered = {tool["name"]: tool for tool in llm.complete_with_tools.call_args.kwargs["tools"]}
    for name in ("edit_memory", "append_memory"):
        assert "evidence_quote" in offered[name]["input_schema"]["required"]
    assert offered["extract_profile"]["input_schema"]["properties"]["routing_key"]["enum"] == ["identity"]


def _summary(text):
    return {"tool": "summarize_session", "input": {
        "events_with_dates": "", "facts_and_details": text,
        "preferences": "", "plans_and_intentions": "",
    }}


@pytest.mark.parametrize("categories", [("event",), ("case",), ("event", "case")])
@pytest.mark.parametrize("config", ["subset", "disabled"])
def test_fast_extracts_add_only_schemas(tmp_path, categories, config):
    registry = SchemaRegistry(str(tmp_path))
    for schema in SchemaRegistry().list_enabled():
        if config == "disabled" or schema.memory_type in categories:
            registry.register(replace(schema, enabled=schema.memory_type in categories))
    source = "Alice fixed the API timeout by raising the timeout to 30 seconds. The request succeeded."
    calls = [{"tool": f"extract_{category}", "input": {
        "routing_key": "api_timeout", "abstract": source, "overview": source,
        "content": source, "confidence": .95,
    }} for category in categories]
    llm = SimpleNamespace(complete_with_tools=Mock(return_value=[*calls, _summary(source)]))
    extractor = FastExtractor(llm, schema_registry=registry)

    items = extractor.extract(
        [{"role": "user", "content": source, "id": "m1"}],
        RequestContext("acme", "alice", "agent", "session", "trace"),
    )

    assert [item.category for item in items] == [*categories, "session_summary"]
    assert all(item.content == source for item in items[:-1])
    assert source in items[-1].content
    llm.complete_with_tools.assert_called_once()
    offered = {tool["name"] for tool in llm.complete_with_tools.call_args.kwargs["tools"]}
    assert offered == {f"extract_{category}" for category in categories} | {
        "summarize_session", "defer_memory",
    }


@pytest.mark.parametrize("routing_keys", [None, ["custom_profile"], ["personal", "work"]])
def test_fast_writes_single_file_profile_with_custom_schema_fields(routing_keys):
    registry = SchemaRegistry()
    profile = registry.get("profile")
    fields = [field for field in profile.fields if field.name != "routing_key" or routing_keys is not None]
    registry.register(replace(profile, fields=[
        replace(field, enum=routing_keys) if field.name == "routing_key" else field for field in fields
    ]))
    source = "My name is Nora. I work as a teacher."

    def respond(**kwargs):
        values = {
            "abstract": source, "overview": source, "content": source, "confidence": .96,
            "evidence_quote": source, "attributed_speaker": "user", "attribution_basis": "self_first_person",
        }
        if routing_keys is not None:
            tool = next(tool for tool in kwargs["tools"] if tool["name"] == "extract_profile")
            values["routing_key"] = tool["input_schema"]["properties"]["routing_key"]["enum"][0]
        return [{"tool": "extract_profile", "input": values}, _summary(source)]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=respond))
    fs = MemoryFS()
    ctx = RequestContext("acme", "nora", "agent", "session", "trace")
    writer = MemoryWriteAPI(fs, llm, schema_registry=registry, extraction_mode="fast", directory_summary_enabled=False)

    result = writer.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="archive-1")

    assert result["writes_completed"] == 2
    uri = URIResolver(registry).resolve("profile", {}, ctx)
    assert fs.read_node(uri, ctx).content == source
    llm.complete_with_tools.assert_called_once()
    if routing_keys is not None:
        tool = next(tool for tool in llm.complete_with_tools.call_args.kwargs["tools"] if tool["name"] == "extract_profile")
        assert tool["input_schema"]["properties"]["routing_key"]["enum"] == routing_keys


def test_fast_updates_four_turns_from_each_latest_profile_snapshot():
    fs = MemoryFS()
    ctx = RequestContext("acme", "nora", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("profile", {}, ctx)
    facts = [f"I work as a {job}." for job in ("teacher", "baker", "pilot", "designer")]
    responses = []
    for index, fact in enumerate(facts):
        fields = dict(abstract=fact, overview=fact, confidence=.96, evidence_quote=fact,
                      attributed_speaker="user", attribution_basis="self_first_person")
        if index:
            fields.update(target_uri=uri, expected_version=index, search=facts[index - 1], replacement=fact)
        else:
            fields.update(routing_key="identity", content=fact)
        responses.append([{"tool": "edit_memory" if index else "extract_profile", "input": fields},
                          _summary(fact)])
    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=responses))
    writer = MemoryWriteAPI(fs, llm, extraction_mode="fast", directory_summary_enabled=False)

    for index, fact in enumerate(facts, 1):
        result = writer.commit_session([{"role": "user", "content": fact, "id": f"m{index}"}],
                                       ctx, archive_id=f"archive-{index}")
        assert result["writes_completed"] == 2
        node = fs.read_node(uri, ctx)
        assert (node.content, node.metadata["version"]) == (fact, index)
        offered = {tool["name"] for tool in llm.complete_with_tools.call_args.kwargs["tools"]}
        expected = {"extract_profile"} if index == 1 else {"edit_memory", "append_memory"}
        assert offered & {"extract_profile", "edit_memory", "append_memory"} == expected
        if index > 1:
            prompt = llm.complete_with_tools.call_args.kwargs["prompt"]
            assert f"URI: {uri}\nVersion: {index - 1}" in prompt
            assert f"Content: {facts[index - 2]}" in prompt


@pytest.mark.parametrize("occupation_confidence, threshold, expected_job, occupation_first, failed_check", [
    (.96, .5, "baker", False, None),
    (.60, .8, "teacher", False, None),
    (.60, .8, "teacher", True, None),
    (.96, .5, "teacher", True, "quote"),
    (.96, .5, "teacher", True, "search"),
])
def test_fast_composes_profile_edits_with_source_evidence_without_vectors(
    monkeypatch, occupation_confidence, threshold, expected_job, occupation_first, failed_check,
):
    monkeypatch.setenv("OGMEM_DREAMING_ENABLED", "true")
    fs = MemoryFS()
    ctx = RequestContext("acme", "nora", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("profile", {}, ctx)
    original = "My name is Nora. I live in Utrecht. I work as a teacher."
    address = "I moved to Delft from Utrecht."
    occupation = "I now work as a baker."
    correction = f"{address} {occupation}"
    attribution = {"confidence": .96, "attributed_speaker": "user", "attribution_basis": "self_first_person"}
    def edit(search, replacement, quote, *, confidence, occupation):
        return {"tool": "edit_memory", "input": dict(
            attribution, target_uri=uri, expected_version=1, search=search, replacement=replacement,
            abstract=f"Nora lives in Delft and works as a {occupation}.",
            overview=f"Nora lives in Delft and works as a {occupation}.",
            evidence_quote=quote, confidence=confidence,
            evidence_assertions=[{"claim": replacement, "subject": "nora", "quote": quote,
                                  "relation": "supports"}],
        )}

    address_edit = edit("I live in Utrecht.", "I live in Delft.", address, confidence=.96,
                        occupation="baker" if occupation_first else "teacher")
    occupation_edit = edit("I work as a teacher.", "I work as a baker.", occupation,
                           confidence=occupation_confidence, occupation="baker")
    if failed_check == "quote":
        occupation_edit["input"]["evidence_quote"] = "I started working at a bakery."
    elif failed_check == "search":
        occupation_edit["input"]["search"] = "I work as a schoolteacher."
    edits = [occupation_edit, address_edit] if occupation_first else [address_edit, occupation_edit]
    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=[
        [{"tool": "extract_profile", "input": dict(
            attribution, routing_key="identity", abstract="Nora lives in Utrecht.",
            overview=original, content=original, evidence_quote=original,
        )}, _summary(original)],
        [*edits, _summary(correction)],
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", directory_summary_enabled=False)

    messages = [{"role": "user", "content": source, "id": str(idx)}
                for idx, source in enumerate((original, correction), 1)]
    for message in messages:
        result = api.commit_session([message], ctx, archive_id=f"archive-{message['id']}",
                                    confidence_threshold=threshold)
        assert result["writes_completed"] == 2

    if failed_check:
        assert result["degraded"]
        assert [failure["tool"] for failure in result["failed_nodes"]] == ["edit_memory"]
    node = fs.read_node(uri, ctx)
    assert node.metadata["version"] == 2
    assert node.content == f"My name is Nora. I live in Delft. I work as a {expected_job}."
    expected_view = node.content if occupation_first else f"Nora lives in Delft and works as a {expected_job}."
    assert node.abstract == node.overview == expected_view
    quotes = [address, occupation] if expected_job == "baker" else [address]
    assert [row["message_id"] for row in node.metadata[EVIDENCE_KEY]] == ["2"] * len(quotes)
    archive = SimpleNamespace(archive_id="archive-2", session_id=ctx.session_id, messages=messages[1:])
    assert [assertion.quote for assertion, _ in verified_assertions(node, lambda _: archive)] == quotes
    assert llm.complete_with_tools.call_count == 2
    assert f"URI: {uri}\nVersion: 1" in llm.complete_with_tools.call_args.kwargs["prompt"]


@pytest.mark.parametrize("assistant_first", [False, True])
def test_fast_keeps_user_profile_edit_with_externalized_tool_results(assistant_first):
    fs = MemoryFS()
    ctx = RequestContext("acme", "nora", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("profile", {}, ctx)
    original = "My name is Nora. I live in Utrecht. I work as a teacher."
    accepted = "My name is Nora. I live in Rotterdam. I work as a teacher."
    address = "I live in Rotterdam."
    occupation = "I work as a baker."
    attribution = {"attributed_speaker": "user", "attribution_basis": "self_first_person", "confidence": .96}

    def edit(search, replacement, view):
        return {"tool": "edit_memory", "input": dict(
            attribution, target_uri=uri, expected_version=1, search=search, replacement=replacement,
            abstract=view, overview=view, evidence_quote=replacement,
        )}

    address_view = "Nora lives in Rotterdam and works as a teacher."
    address_edit = edit("I live in Utrecht.", address,
                        "Nora lives in Rotterdam and works as a baker." if assistant_first else address_view)
    occupation_edit = edit("I work as a teacher.", occupation, "Nora works as a baker.")
    edits = [occupation_edit, address_edit] if assistant_first else [address_edit, occupation_edit]
    model = SimpleNamespace(complete_with_tools=Mock(side_effect=[
        [{"tool": "extract_profile", "input": dict(
            attribution, routing_key="identity", abstract=original, overview=original, content=original,
            evidence_quote=original,
        )}, _summary(original)],
        [*edits, _summary(address)],
    ]))
    api = MemoryWriteAPI(fs, model, extraction_mode="fast", directory_summary_enabled=False)
    api.commit_session([{"role": "user", "content": original, "id": "seed"}], ctx, archive_id="seed")
    result = api.commit_session([
        {"role": "user", "content": address, "id": "move"},
        {"role": "toolResult", "content": _stub(), "id": "tool"},
        {"role": "assistant", "content": occupation, "id": "reply"},
    ], ctx, archive_id="change")

    node = fs.read_node(uri, ctx)
    assert result["writes_completed"] == 2
    assert result["degraded"]
    assert result["failed_nodes"] == [{
        "tool": "edit_memory", "error": "Tool-call protocol failed: sensitive memory requires direct user support",
    }]
    expected_view = accepted if assistant_first else address_view
    assert (node.metadata["version"], node.content, node.abstract, node.overview) == (
        2, accepted, expected_view, expected_view,
    )


@pytest.mark.parametrize("assistant_first", [False, True])
def test_fast_creates_user_profile_with_externalized_tool_results(assistant_first):
    fs = MemoryFS()
    ctx = RequestContext("acme", "nora", "agent", "session", "trace")
    address = "I live in Rotterdam."
    occupation = "I work as a baker."

    def profile(text):
        return {"tool": "extract_profile", "input": {
            "routing_key": "identity", "abstract": text, "overview": text, "content": text,
            "evidence_quote": text, "confidence": .96,
            "attributed_speaker": "user", "attribution_basis": "self_first_person",
        }}

    calls = [profile(occupation), profile(address)] if assistant_first else [profile(address), profile(occupation)]
    model = SimpleNamespace(complete_with_tools=Mock(return_value=[*calls, _summary(address)]))
    api = MemoryWriteAPI(fs, model, extraction_mode="fast", directory_summary_enabled=False)
    result = api.commit_session([
        {"role": "user", "content": address, "id": "move"},
        {"role": "toolResult", "content": _stub(), "id": "tool"},
        {"role": "assistant", "content": occupation, "id": "reply"},
    ], ctx, archive_id="profile")

    uri = URIResolver(SchemaRegistry()).resolve("profile", {}, ctx)
    assert result["writes_completed"] == 2
    assert fs.read_node(uri, ctx).content == address


@pytest.mark.parametrize("confidence_order", [(0.35, 0.95), (0.95, 0.35)])
def test_fast_commits_confident_creation_for_same_identity_in_either_order(confidence_order):
    fs = MemoryFS()
    ctx = RequestContext("acme", "alex", "agent", "session", "trace")
    source = "Mira plays the violin."

    def create(confidence):
        instrument = "violin" if confidence == .95 else "flute"
        fact = f"Plays the {instrument}."
        return {"tool": "extract_entity", "input": {
            "routing_key": "mira", "object_name": "Mira", "scope_ref": "",
            "abstract": f"Mira plays the {instrument}.", "overview": f"- {fact}",
            "content": f"# Mira\n## Music\n- {fact}", "confidence": confidence,
        }}

    calls = [create(confidence) for confidence in confidence_order]
    model = SimpleNamespace(complete_with_tools=Mock(return_value=[*calls, _summary(source)]))
    api = MemoryWriteAPI(fs, model, extraction_mode="fast", card_format_enabled=True,
                         directory_summary_enabled=False)
    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx)

    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "mira"}, ctx)
    node = fs.read_node(uri, ctx)
    assert result["writes_completed"] == 2
    assert (node.abstract, node.overview, node.content) == (
        source, "- Plays the violin.", "# Mira\n## Music\n- Plays the violin.",
    )


@pytest.mark.parametrize(("category", "key"), [("skill", "cold_backup"), ("tool", "restic")])
def test_fast_can_store_agent_memory_types_offered_by_the_registry(category, key):
    fs = MemoryFS()
    ctx = RequestContext("acme", "nora", "agent", "session", "trace")
    text = "For a cold backup, stop workers, run restic backup, then verify with restic check."

    def model(*, tools, **kwargs):
        assert f"extract_{category}" in {tool["name"] for tool in tools}
        return [{"tool": f"extract_{category}", "input": {
            "routing_key": key, "confidence": .96, "abstract": "Cold backup workflow.",
            "overview": text, "content": text,
        }}, _summary(text)]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=model))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", directory_summary_enabled=False)

    result = api.commit_session([{"role": "user", "content": text, "id": "m1"}], ctx)

    assert result["writes_completed"] == 2
    uri = URIResolver(SchemaRegistry()).resolve(category, {"routing_key": key}, ctx)
    assert fs.read_node(uri, ctx).content == text
    llm.complete_with_tools.assert_called_once()


def test_fast_local_salvages_oversized_views_multiline_abstract_routing_key_and_missing_summary():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    source = "Caroline went to the LGBTQ support group on May 7, 2023 and met her mentor."
    long_abstract = "Line one about Caroline.\n" + ("A" * 210) + " TAIL_ABSTRACT_MARKER"
    long_overview = "- Bullet about Caroline.\n" + ("B" * 5050) + " TAIL_OVERVIEW_MARKER"
    llm = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "extract_entity", "input": {
            "object_name": "Caroline", "scope_ref": "",
            "routing_key": "entity",
            "abstract": long_abstract,
            "overview": long_overview,
            "content": "# Caroline\n\n## Activities\n- Went to the LGBTQ support group.",
            "confidence": 0.96,
        }},
        _summary(""),
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True,
                         directory_summary_enabled=False)

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="archive-1")

    llm.complete_with_tools.assert_called_once()
    assert not result.get("degraded")
    assert result["writes_completed"] == 2
    nodes = [fs.read_node(plan["target_uri"], ctx) for plan in result["plans"]]
    entity_nodes = [n for n in nodes if n.category == "entity"]
    summary_nodes = [n for n in nodes if n.category == "session_summary"]
    assert len(entity_nodes) == 1
    assert len(summary_nodes) == 1
    node = entity_nodes[0]
    assert node.metadata["routing_key"] != "entity"
    assert len(node.abstract) <= 200
    assert "\n" not in node.abstract
    assert len(node.overview) <= 5000
    assert "TAIL_ABSTRACT_MARKER" in node.content
    assert "TAIL_OVERVIEW_MARKER" in node.content
    assert "- - " not in node.content
    assert "Caroline" in summary_nodes[0].content


def test_fast_local_salvages_malformed_entity_and_preference_cards():
    from extraction.card_format import validate_memory_card

    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    source = "Caroline enjoys pottery and prefers ceramic glazes over acrylic paint."
    llm = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "extract_entity", "input": {
            "object_name": "Caroline", "scope_ref": "", "routing_key": "a/b/../" + ("caroline_" * 15),
            "abstract": "Caroline\nenjoys pottery.",
            "overview": "Enjoys pottery.\nWorks with clay.",
            "content": "## Hobbies\n* Enjoys pottery\nPlain detail line",
            "confidence": 0.95,
        }},
        {"tool": "extract_preference", "input": {
            "object_name": "Art Supplies", "scope_ref": "", "routing_key": "preference",
            "abstract": "Prefers ceramic glazes\nover acrylic paint.",
            "overview": "Prefers ceramic glazes over acrylic paint.",
            "content": "Prefers ceramic glazes over acrylic paint.\nUses stoneware clay.",
            "confidence": 0.94,
        }},
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True,
                         directory_summary_enabled=False)

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="archive-1")

    llm.complete_with_tools.assert_called_once()
    assert not result.get("degraded")
    assert result["writes_completed"] == 3
    for plan in result["plans"]:
        node = fs.read_node(plan["target_uri"], ctx)
        if node.category == "session_summary":
            continue
        assert node.content.startswith("# ")
        assert node.overview.startswith("- ")
        assert "\n" not in node.abstract
        assert len(node.metadata["routing_key"]) <= 100
        assert "/" not in node.metadata["routing_key"]
        # Validate against strict card validator
        from core.models import CandidateMemory
        validate_memory_card(CandidateMemory(
            category=node.category, owner_scope="user", abstract=node.abstract, overview=node.overview,
            content=node.content, confidence=0.95, routing_key=node.metadata["routing_key"],
            object_name=node.metadata.get("object_name", ""),
        ))


def test_fast_incremental_edit_salvages_whitespace_missing_views_and_float_version():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    nate_uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    seed_content = "# Nate\n\n## Home\n- Lives in Denver.   \n- Works at Acme.\n"
    fs.write_node(ContextNode(
        nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.", seed_content,
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    source = "Nate moved to Boston in May."
    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=[
        [{"tool": "edit_memory", "input": {
            "target_uri": nate_uri,
            "expected_version": 1.0,
            "search": "- Lives in Denver.\r\n- Works at Acme.",
            "replacement": "- Lives in Boston.\n- Works at Acme.",
            "abstract": "",
            "overview": "",
            "evidence_quote": source,
            "confidence": 0.95,
        }}],
        [
            {"tool": "edit_memory", "input": {
                "target_uri": nate_uri, "expected_version": 2,
                "search": "- Nonexistent text.", "replacement": "- Replaced.",
                "abstract": "Updated.", "overview": "- Updated.",
                "evidence_quote": "Nate adopted a cat named Fern.", "confidence": 0.95,
            }},
            {"tool": "extract_entity", "input": {
                "object_name": "Fern", "scope_ref": "", "routing_key": "fern",
                "abstract": "Fern is Nate's cat.", "overview": "- Nate adopted Fern.",
                "content": "# Fern\n\n## Identity\n- Fern is Nate's cat.", "confidence": 0.95,
            }},
        ],
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True,
                         directory_summary_enabled=False)
    node_v1 = fs.read_node(nate_uri, ctx)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(side_effect=[
        PrefetchResult(messages=[f"URI: {nate_uri}\nVersion: 1\n{node_v1.content}"],
                       read_nodes={nate_uri: node_v1}, read_versions={nate_uri: 1}),
    ]))

    res1 = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="archive-1")
    assert not res1.get("degraded")
    assert res1["writes_completed"] == 2
    node_v2 = fs.read_node(nate_uri, ctx)
    assert node_v2.metadata["version"] == 2
    assert "- Lives in Boston." in node_v2.content
    assert node_v2.abstract and "\n" not in node_v2.abstract
    assert node_v2.overview.startswith("- ")

    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {nate_uri}\nVersion: 2\n{node_v2.content}"],
        read_nodes={nate_uri: node_v2}, read_versions={nate_uri: 2},
    )))
    res2 = api.commit_session([{"role": "user", "content": "Nate adopted a cat named Fern.", "id": "m2"}],
                              ctx, archive_id="archive-2")
    assert res2["degraded"] is True
    assert res2["fast_partial"] is True
    assert res2["writes_completed"] == 2  # Fern + deterministic summary
    assert [f["tool"] for f in res2["failed_nodes"]] == ["edit_memory"]
    assert fs.read_node(nate_uri, ctx).metadata["version"] == 2
    assert llm.complete_with_tools.call_count == 2


def test_fast_defer_memory_records_deferred_items_without_degrading():
    from core.errors import ExtractionOutputError

    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    source = "Caroline joined the hiking club; Melanie might move next year."
    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=[
        [
            {"tool": "extract_entity", "input": {
                "object_name": "Caroline", "scope_ref": "", "routing_key": "caroline",
                "abstract": "Caroline joined the hiking club.",
                "overview": "- Joined the hiking club.",
                "content": "# Caroline\n\n## Clubs\n- Joined the hiking club.",
                "confidence": 0.96,
            }},
            {"tool": "defer_memory", "input": {
                "reason": "unconfirmed future plan",
                "subject": "Melanie",
                "fact": "might move next year",
            }},
            _summary(source),
        ],
        [{"tool": "defer_memory", "input": {"reason": "nothing concrete"}}],
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True,
                         directory_summary_enabled=False)

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="archive-1")
    assert not result.get("degraded")
    assert result["writes_completed"] == 2
    assert result["deferred_items"] == [{
        "tool": "defer_memory", "reason": "unconfirmed future plan",
        "subject": "Melanie", "fact": "might move next year",
    }]

    with pytest.raises(ExtractionOutputError):
        api.commit_session([{"role": "user", "content": "Maybe later.", "id": "m2"}], ctx, archive_id="archive-2")


@pytest.mark.parametrize("mode", ["non_conflicting_edit", "non_conflicting_append", "conflicting_edit_isolates"])
def test_fast_replays_incremental_update_on_concurrent_modification_without_extra_llm(mode):
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    nate_uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    seed_content = "# Nate\n\n## Details\n- Lives in Denver.\n- Works at Acme."
    fs.write_node(ContextNode(
        nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.\n- Works at Acme.", seed_content,
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(nate_uri, ctx)
    source = "Nate moved to Boston and adopted a cat named Fern."

    def model_with_concurrent_writer(**kwargs):
        # Simulate another concurrent turn updating Nate from v1 -> v2 while LLM is running.
        current = fs.read_node(nate_uri, ctx)
        if mode == "conflicting_edit_isolates":
            concurrent_content = current.content.replace("- Lives in Denver.", "- Lives in Austin.")
        else:
            concurrent_content = current.content + "\n- Plays chess."
        fs.write_node(ContextNode(
            nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            current.abstract, current.overview, concurrent_content,
            {**current.metadata, "expected_version": 1},
        ), ctx)

        if mode == "non_conflicting_append":
            calls = [{
                "tool": "append_memory", "input": {
                    "target_uri": nate_uri, "expected_version": 1,
                    "text": "- Adopted a cat named Fern.",
                    "abstract": "Nate adopted a cat named Fern.",
                    "overview": "- Lives in Denver.\n- Adopted a cat named Fern.",
                    "evidence_quote": source, "confidence": 0.95,
                },
            }]
        else:
            calls = [{
                "tool": "edit_memory", "input": {
                    "target_uri": nate_uri, "expected_version": 1,
                    "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                    "abstract": "Nate moved to Boston.",
                    "overview": "- Lives in Boston.\n- Works at Acme.",
                    "evidence_quote": "Nate moved to Boston", "confidence": 0.95,
                },
            }]
        if mode == "conflicting_edit_isolates":
            calls.append({
                "tool": "extract_entity", "input": {
                    "object_name": "Fern", "scope_ref": "", "routing_key": "fern",
                    "abstract": "Fern is Nate's cat.", "overview": "- Nate adopted Fern.",
                    "content": "# Fern\n\n## Identity\n- Fern is Nate's cat.", "confidence": 0.95,
                },
            })
        calls.append(_summary(source))
        return calls

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=model_with_concurrent_writer))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True,
                         directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {nate_uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={nate_uri: node_v1}, read_versions={nate_uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="archive-1")

    llm.complete_with_tools.assert_called_once()
    updated = fs.read_node(nate_uri, ctx)
    if mode == "non_conflicting_edit":
        assert not result.get("degraded")
        assert updated.metadata["version"] == 3
        assert "- Lives in Boston." in updated.content
        assert "- Plays chess." in updated.content
    elif mode == "non_conflicting_append":
        assert not result.get("degraded")
        assert updated.metadata["version"] == 3
        assert "- Plays chess." in updated.content
        assert "- Adopted a cat named Fern." in updated.content
    else:
        assert result["degraded"] is True
        assert result["fast_partial"] is True
        assert result["writes_completed"] == 2  # Fern + summary
        assert [f["target_uri"] for f in result["failed_nodes"]] == [nate_uri]
        assert updated.metadata["version"] == 2
        assert "- Lives in Austin." in updated.content
        fern_uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "fern"}, ctx)
        assert "Fern is Nate's cat." in fs.read_node(fern_uri, ctx).content


def test_fast_replay_rejects_whitespace_equivalent_ambiguity_when_concurrent_exact_copy_added():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    nate_uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    v1_content = "# Nate\r\n\r\n## Home\r\n- Lives in Denver.   \r\n- Works at Acme.\r\n"
    fs.write_node(ContextNode(
        nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.", v1_content,
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(nate_uri, ctx)
    source = "Nate moved to Boston and Fern is his cat."

    def llm_fn(**kwargs):
        cur = fs.read_node(nate_uri, ctx)
        fs.write_node(ContextNode(
            nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            cur.abstract, cur.overview,
            cur.content + "\n## Notes\n- Lives in Denver.\n- Works at Acme.\n",
            {**cur.metadata, "expected_version": 1},
        ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": nate_uri, "expected_version": 1,
                "search": "- Lives in Denver.\n- Works at Acme.",
                "replacement": "- Lives in Boston.\n- Works at Acme.",
                "abstract": "Nate lives in Boston.", "overview": "- Lives in Boston.",
                "evidence_quote": "Nate moved to Boston", "confidence": 0.96,
            }},
            {"tool": "extract_entity", "input": {
                "object_name": "Fern", "scope_ref": "", "routing_key": "fern",
                "abstract": "Fern is Nate's cat.", "overview": "- Nate's cat.",
                "content": "# Fern\n\n## Identity\n- Nate's cat.", "confidence": 0.95,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_fn))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {nate_uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={nate_uri: node_v1}, read_versions={nate_uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="archive-1")

    llm.complete_with_tools.assert_called_once()
    assert result["degraded"] is True
    assert result["fast_partial"] is True
    assert [f["target_uri"] for f in result["failed_nodes"]] == [nate_uri]
    after = fs.read_node(nate_uri, ctx)
    assert after.metadata["version"] == 2
    assert "- Lives in Boston." not in after.content
    fern_uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "fern"}, ctx)
    assert "Nate's cat." in fs.read_node(fern_uri, ctx).content


def test_fast_replay_preserves_activation_enabled_in_graph_mode():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    nate_uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    fs.write_node(ContextNode(
        nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.",
        "# Nate\n\n## Details\n- Lives in Denver.\n- Works at Acme.",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(nate_uri, ctx)
    source = "Nate moved to Boston."

    def llm_fn(**kwargs):
        cur = fs.read_node(nate_uri, ctx)
        fs.write_node(ContextNode(
            nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            cur.abstract, cur.overview, cur.content + "\n- Plays chess.",
            {**cur.metadata, "expected_version": 1},
        ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": nate_uri, "expected_version": 1,
                "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                "abstract": "Nate lives in Boston.", "overview": "- Lives in Boston.",
                "evidence_quote": "Nate moved to Boston.",
                "update_activation": "Nate moved from Denver to Boston.",
                "confidence": 0.96,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_fn))
    api = MemoryWriteAPI(
        fs, llm, extraction_mode="fast", graph_enabled=True, relation_store=Mock(),
        directory_summary_enabled=False,
    )
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {nate_uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={nate_uri: node_v1}, read_versions={nate_uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="archive-1")

    llm.complete_with_tools.assert_called_once()
    assert not result.get("degraded")
    after = fs.read_node(nate_uri, ctx)
    assert after.metadata["version"] == 3
    assert "- Lives in Boston." in after.content
    assert "- Plays chess." in after.content
    assert after.metadata["update_activation"] == "Nate moved from Denver to Boston."


def test_fast_replay_preserves_concurrent_context_metadata_updates():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    nate_uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    fs.write_node(ContextNode(
        nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.\n- Works at Acme.\n- Plays guitar.",
        "# Nate\n\n## Details\n- Lives in Denver.\n- Works at Acme.\n- Plays guitar.",
        {
            "version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": "",
            "where": "Denver", "when": "2026-01-01", "who": "Nate",
        },
    ), ctx)
    node_v1 = fs.read_node(nate_uri, ctx)
    source = "Nate switched from guitar to piano."

    def llm_fn(**kwargs):
        cur = fs.read_node(nate_uri, ctx)
        fs.write_node(ContextNode(
            nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            "Nate lives in Boston.", "- Lives in Boston.\n- Plays guitar.",
            cur.content.replace("- Lives in Denver.", "- Lives in Boston."),
            {**cur.metadata, "where": "Boston", "when": "2026-05-01", "expected_version": 1},
        ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": nate_uri, "expected_version": 1,
                "search": "- Plays guitar.", "replacement": "- Plays piano.",
                "abstract": "Nate plays piano.", "overview": "- Plays piano.",
                "evidence_quote": source, "confidence": 0.96,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_fn))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {nate_uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={nate_uri: node_v1}, read_versions={nate_uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="archive-1")

    llm.complete_with_tools.assert_called_once()
    assert not result.get("degraded")
    after = fs.read_node(nate_uri, ctx)
    assert after.metadata["version"] == 3
    assert "- Lives in Boston." in after.content
    assert "- Plays piano." in after.content
    assert after.metadata["where"] == "Boston"
    assert after.metadata["when"] == "2026-05-01"


def test_fast_whitespace_tolerance_never_strips_search_trailing_space_mid_line():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "ticket"}, ctx)
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Ticket 12345.", "- ID: 12345",
        "# Ticket\n\n## Info\n- ID: 12345\n- Code: 123\n- Note: 123 foo",
        {"version": 1, "routing_key": "ticket", "object_name": "Ticket", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Ticket ID changed to 999 and code changed to 456."
    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=[
        [
            {"tool": "edit_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "search": "- ID: 123 ", "replacement": "- ID: 999",
                "abstract": "Ticket 999.", "overview": "- ID: 999",
                "evidence_quote": source, "confidence": 0.96,
            }},
            _summary(source),
        ],
        [
            {"tool": "edit_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "search": "- Code: 123 ", "replacement": "- Code: 456",
                "abstract": "Ticket 456.", "overview": "- Code: 456",
                "evidence_quote": source, "confidence": 0.96,
            }},
            _summary(source),
        ],
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    # Trailing space in "- ID: 123 " must NOT match mid-line prefix of "- ID: 12345".
    res1 = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")
    assert res1["degraded"] is True
    assert fs.read_node(uri, ctx).metadata["version"] == 1
    assert "- ID: 12345" in fs.read_node(uri, ctx).content
    assert "99945" not in fs.read_node(uri, ctx).content

    # Trailing space in "- Code: 123 " IS allowed when content has an actual line end after "123".
    res2 = api.commit_session([{"role": "user", "content": source, "id": "m2"}], ctx, archive_id="a2")
    assert not res2.get("degraded")
    node_v2 = fs.read_node(uri, ctx)
    assert node_v2.metadata["version"] == 2
    assert "- Code: 456\n" in node_v2.content
    assert "- ID: 12345\n" in node_v2.content


@pytest.mark.parametrize("change", ["scope_ref", "object_name"])
def test_fast_replay_rejects_concurrent_identity_or_scope_change(change):
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "atlas"}, ctx)
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Atlas in Project A.", "- Status: alpha",
        "# Atlas\n\n## Details\n- Status: alpha\n- Owner: Alice",
        {"version": 1, "routing_key": "atlas", "object_name": "Atlas", "scope_ref": "Project A"},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Atlas status changed to beta and Fern is a cat."

    def llm_fn(**kwargs):
        cur = fs.read_node(uri, ctx)
        updated_meta = {**cur.metadata, "expected_version": 1}
        if change == "scope_ref":
            updated_meta["scope_ref"] = "Project B"
        else:
            updated_meta["object_name"] = "Orion"
            updated_meta["object_name_aliases"] = ["Orion"]
        fs.write_node(ContextNode(
            uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            "Updated node.", "- Status: alpha",
            "# Atlas\n\n## Details\n- Status: alpha\n- Owner: Bob",
            updated_meta,
        ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "search": "- Status: alpha", "replacement": "- Status: beta",
                "abstract": "Atlas is beta.", "overview": "- Status: beta",
                "evidence_quote": "Atlas status changed to beta", "confidence": 0.96,
            }},
            {"tool": "extract_entity", "input": {
                "object_name": "Fern", "scope_ref": "", "routing_key": "fern",
                "abstract": "Fern is a cat.", "overview": "- Fern is a cat.",
                "content": "# Fern\n\n## Identity\n- Fern is a cat.", "confidence": 0.95,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_fn))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    llm.complete_with_tools.assert_called_once()
    assert result["degraded"] is True
    assert result["fast_partial"] is True
    assert [f["target_uri"] for f in result["failed_nodes"]] == [uri]
    after = fs.read_node(uri, ctx)
    assert after.metadata["version"] == 2
    assert "- Status: alpha" in after.content
    assert "- Status: beta" not in after.content


def test_fast_replay_succeeds_for_coalesced_multi_step_incremental_edits():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.\n- Works at Acme.\n- Enjoys hiking.",
        "# Nate\n\n## Details\n- Lives in Denver.\n- Works at Acme.\n- Enjoys hiking.",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Nate moved to Boston and Nate now works at Beta."

    def llm_fn(**kwargs):
        cur = fs.read_node(uri, ctx)
        fs.write_node(ContextNode(
            uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            cur.abstract, cur.overview, cur.content + "\n- Plays chess.",
            {**cur.metadata, "expected_version": 1},
        ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                "abstract": "Nate lives in Boston.", "overview": "- Lives in Boston.",
                "evidence_quote": "Nate moved to Boston", "confidence": 0.96,
            }},
            {"tool": "edit_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "search": "- Works at Acme.", "replacement": "- Works at Beta.",
                "abstract": "Nate lives in Boston and works at Beta.",
                "overview": "- Lives in Boston.\n- Works at Beta.",
                "evidence_quote": "Nate now works at Beta.", "confidence": 0.95,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_fn))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    llm.complete_with_tools.assert_called_once()
    assert not result.get("degraded")
    after = fs.read_node(uri, ctx)
    assert after.metadata["version"] == 3
    assert "- Lives in Boston." in after.content
    assert "- Works at Beta." in after.content
    assert "- Plays chess." in after.content


@pytest.mark.parametrize("mode", ["non_conflicting", "conflicting"])
def test_fast_uncheckpointed_write_time_conflict_replays_or_records_partial_failure(mode):
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.",
        "# Nate\n\n## Details\n- Lives in Denver.\n- Works at Acme.",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Nate moved to Boston and Fern is his cat."
    llm = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "edit_memory", "input": {
            "target_uri": uri, "expected_version": 1,
            "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
            "abstract": "Nate lives in Boston.", "overview": "- Lives in Boston.",
            "evidence_quote": "Nate moved to Boston", "confidence": 0.96,
        }},
        {"tool": "extract_entity", "input": {
            "object_name": "Fern", "scope_ref": "", "routing_key": "fern",
            "abstract": "Fern is Nate's cat.", "overview": "- Nate's cat.",
            "content": "# Fern\n\n## Identity\n- Nate's cat.", "confidence": 0.95,
        }},
        _summary(source),
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    def concurrent_after_precheck():
        cur = fs.read_node(uri, ctx)
        body = (
            cur.content + "\n- Plays chess."
            if mode == "non_conflicting"
            else cur.content.replace("- Lives in Denver.", "- Lives in Austin.")
        )
        fs.write_node(ContextNode(
            uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            cur.abstract, cur.overview, body, {**cur.metadata, "expected_version": 1},
        ), ctx)

    result = api.commit_session(
        [{"role": "user", "content": source, "id": "m1"}],
        ctx, archive_id="a1", before_write=concurrent_after_precheck,
    )

    llm.complete_with_tools.assert_called_once()
    assert result["writes_failed"] == 0
    after = fs.read_node(uri, ctx)
    if mode == "non_conflicting":
        assert not result.get("degraded")
        assert result["writes_completed"] == 3
        assert after.metadata["version"] == 3
        assert "- Lives in Boston." in after.content
        assert "- Plays chess." in after.content
    else:
        assert result["degraded"] is True
        assert result["fast_partial"] is True
        assert result["writes_completed"] == 2
        assert [f["target_uri"] for f in result["failed_nodes"]] == [uri]
        assert after.metadata["version"] == 2
        assert "- Lives in Austin." in after.content


def test_fast_preference_card_normalization_preserves_heading_semantics_and_rejects_lossy_empty_headings():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    source = "我对花生过敏，我喜欢苹果，不吃辣。"
    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=[
        [
            {"tool": "extract_preference", "input": {
                "object_name": "饮食", "scope_ref": "", "routing_key": "diet",
                "abstract": "用户的饮食过敏与偏好。",
                "overview": "- 过敏：花生\n- 喜欢：苹果",
                "content": "# 饮食\n## 过敏\n- 花生\n## 喜欢\n- 苹果",
                "confidence": 0.96,
            }},
            _summary(source),
        ],
        [
            {"tool": "extract_preference", "input": {
                "object_name": "饮食禁忌", "scope_ref": "", "routing_key": "diet_taboo",
                "abstract": "用户的饮食禁忌。",
                "overview": "- 不吃辣\n- 喜欢：苹果",
                "content": "# 饮食禁忌\n## 不吃辣\n## 喜欢\n- 苹果",
                "confidence": 0.96,
            }},
            _summary(source),
        ],
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)

    res1 = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")
    assert not res1.get("degraded")
    pref_plans = [p for p in res1["plans"] if "/preferences/" in p["target_uri"]]
    assert len(pref_plans) == 1
    assert fs.read_node(pref_plans[0]["target_uri"], ctx).content == "# 饮食\n- 过敏: 花生\n- 喜欢: 苹果"

    res2 = api.commit_session([{"role": "user", "content": source, "id": "m2"}], ctx, archive_id="a2")
    assert res2["degraded"] is True
    assert res2["fast_partial"] is True
    assert [f["tool"] for f in res2["failed_nodes"]] == ["extract_preference"]


def test_fast_as_bullet_preserves_negative_signs_flags_and_emphasis():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    source = "该传感器支持的最低温度为 -5 °C，支持 --verbose 参数和 *high* 精度模式。"
    llm = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "extract_entity", "input": {
            "object_name": "Sensor", "scope_ref": "", "routing_key": "sensor",
            "abstract": "传感器最低工作温度为 -5 °C。",
            "overview": "-5 °C 是最低温度\n--verbose 启用日志\n*high* 精度模式",
            "content": "# Sensor\n## Specs\n-5 °C 是最低温度\n--verbose 启用日志\n*high* 精度模式\n-\n•内置校准",
            "confidence": 0.96,
        }},
        _summary(source),
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert not result.get("degraded")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "sensor"}, ctx)
    node = fs.read_node(uri, ctx)
    assert node.content == (
        "# Sensor\n\n## Specs\n- -5 °C 是最低温度\n- --verbose 启用日志\n- *high* 精度模式\n- 内置校准"
    )
    assert node.overview == "- -5 °C 是最低温度\n- --verbose 启用日志\n- *high* 精度模式"


def test_fast_entity_card_normalization_preserves_nested_heading_hierarchy():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    source = "Alice 对花生和青霉素过敏，常用标签 #medical。"
    llm = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "extract_entity", "input": {
            "object_name": "Alice", "scope_ref": "", "routing_key": "alice",
            "abstract": "Alice 的过敏信息。",
            "overview": "- 对花生和青霉素过敏",
            "content": "# Alice\n## 过敏\n### 食物\n- 花生\n### 药物\n- 青霉素\n## 标签\n#medical",
            "confidence": 0.96,
        }},
        _summary(source),
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert not result.get("degraded")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "alice"}, ctx)
    node = fs.read_node(uri, ctx)
    assert node.content == (
        "# Alice\n\n## 过敏 / 食物\n- 花生\n\n## 过敏 / 药物\n- 青霉素\n\n## 标签\n- #medical"
    )


def test_fast_replay_salvages_plain_text_append_when_card_format_enabled():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.",
        "# Nate\n\n## Details\n- Lives in Denver.",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Nate plays chess."

    def llm_with_concurrent_append(**kwargs):
        cur = fs.read_node(uri, ctx)
        fs.write_node(ContextNode(
            uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            cur.abstract, cur.overview, cur.content + "\n- Works at Acme.",
            {**cur.metadata, "expected_version": 1},
        ), ctx)
        return [
            {"tool": "append_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "text": "Plays chess.",
                "abstract": "Nate plays chess.", "overview": "- Lives in Denver.\n- Plays chess.",
                "evidence_quote": source, "confidence": 0.96,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_with_concurrent_append))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    llm.complete_with_tools.assert_called_once()
    assert not result.get("degraded")
    after = fs.read_node(uri, ctx)
    assert after.metadata["version"] == 3
    assert after.content == "# Nate\n\n## Details\n- Lives in Denver.\n- Works at Acme.\n- Plays chess."


def test_fast_fallback_summary_excludes_stale_snapshot_facts_from_incremental_updates():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uris = URIResolver(SchemaRegistry())
    nate_uri = uris.resolve("entity", {"routing_key": "nate"}, ctx)
    melanie_uri = uris.resolve("entity", {"routing_key": "melanie"}, ctx)
    fs.write_node(ContextNode(
        nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.",
        "# Nate\n\n## Details\n- Lives in Denver.",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    fs.write_node(ContextNode(
        melanie_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Melanie paints landscapes.", "- Paints landscapes.",
        "# Melanie\n\n## Art\n- Paints landscapes.",
        {"version": 1, "routing_key": "melanie", "object_name": "Melanie", "scope_ref": ""},
    ), ctx)
    nate_v1 = fs.read_node(nate_uri, ctx)
    melanie_v1 = fs.read_node(melanie_uri, ctx)
    source = "Nate moved to Boston and Melanie started sculpting."

    def llm_with_conflict(**kwargs):
        m = fs.read_node(melanie_uri, ctx)
        fs.write_node(ContextNode(
            melanie_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            "Melanie paints portraits.", "- Paints portraits.",
            "# Melanie\n\n## Art\n- Paints portraits.",
            {**m.metadata, "expected_version": 1},
        ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": nate_uri, "expected_version": 1,
                "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                "abstract": "Nate lives in Boston.", "overview": "- Lives in Boston.",
                "evidence_quote": "Nate moved to Boston", "confidence": 0.96,
            }},
            {"tool": "edit_memory", "input": {
                "target_uri": melanie_uri, "expected_version": 1,
                "search": "- Paints landscapes.", "replacement": "- Paints landscapes and sculpts.",
                "abstract": "Melanie paints landscapes and sculpts.",
                "overview": "- Paints landscapes.\n- Sculpting clay.",
                "evidence_quote": "Melanie started sculpting.", "confidence": 0.96,
            }},
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_with_conflict))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[
            f"URI: {nate_uri}\nVersion: 1\n{nate_v1.content}",
            f"URI: {melanie_uri}\nVersion: 1\n{melanie_v1.content}",
        ],
        read_nodes={nate_uri: nate_v1, melanie_uri: melanie_v1},
        read_versions={nate_uri: 1, melanie_uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert result["degraded"] is True
    assert [f["target_uri"] for f in result["failed_nodes"]] == [melanie_uri]
    summaries = [
        fs.read_node(plan["target_uri"], ctx) for plan in result["plans"]
        if plan["action"] != "skip" and fs.read_node(plan["target_uri"], ctx).category == "session_summary"
    ]
    assert len(summaries) == 1
    assert source in summaries[0].content
    assert "landscapes" not in summaries[0].content


@pytest.mark.parametrize("mode", ["non_conflicting", "conflicting"])
def test_fast_checkpointed_write_replays_or_isolates_resolver_version_value_error(mode):
    from service.extraction_checkpoint import ExtractionBatchJournal
    from session.session_manager import SessionManager

    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    manager = SessionManager(get_context_fs=lambda: fs, session_state_bridge_enabled=False)
    source = "Nate moved to Boston."
    manager.add_message(ctx.session_id, "user", source, ctx, message_id="m1")
    buf = manager.get_or_create(ctx.session_id, ctx)
    journal = ExtractionBatchJournal(
        manager, buf, ctx, list(buf.messages),
        archive_id="a1", messages=[{"role": "user", "content": source, "id": "m1"}],
        session_time=None, session_summary="", tool_stats_text="",
        client_request_id=f"req-resolver-ve-{mode}",
        extraction_config={"engine": "llm", "extraction_mode": "fast"},
    )
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.",
        "# Nate\n\n## Details\n- Lives in Denver.\n- Works at Acme.",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    llm = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "edit_memory", "input": {
            "target_uri": uri, "expected_version": 1,
            "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
            "abstract": "Nate lives in Boston.", "overview": "- Lives in Boston.",
            "evidence_quote": source, "confidence": 0.96,
        }},
        _summary(source),
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    resolver = api._session_writer._identity_resolver
    orig_write_once = resolver._write_once
    injected = [False]

    def bump_before_write_once(candidate, request_ctx, commit):
        if candidate.target_uri == uri and not injected[0]:
            injected[0] = True
            cur = fs.read_node(uri, request_ctx)
            body = (
                cur.content + "\n- Plays chess."
                if mode == "non_conflicting"
                else cur.content.replace("- Lives in Denver.", "- Lives in Austin.")
            )
            fs.write_node(ContextNode(
                uri, "MEMORY", "entity", 0, request_ctx.user_space_name(),
                cur.abstract, cur.overview, body, {**cur.metadata, "expected_version": 1},
            ), request_ctx)
        return orig_write_once(candidate, request_ctx, commit)

    resolver._write_once = bump_before_write_once

    result = api.commit_session(
        [{"role": "user", "content": source, "id": "m1"}],
        ctx, archive_id="a1", candidate_checkpoint=journal.checkpoint("chunk:0"),
    )

    llm.complete_with_tools.assert_called_once()
    assert result["writes_failed"] == 0
    after = fs.read_node(uri, ctx)
    if mode == "non_conflicting":
        assert not result.get("degraded")
        assert result["writes_completed"] == 2
        assert after.metadata["version"] == 3
        assert "- Lives in Boston." in after.content
        assert "- Plays chess." in after.content
    else:
        assert result["degraded"] is True
        assert result["fast_partial"] is True
        assert result["writes_completed"] == 1
        assert [f["target_uri"] for f in result["failed_nodes"]] == [uri]
        assert after.metadata["version"] == 2
        assert "- Lives in Austin." in after.content


def test_fast_replay_rejects_edit_when_match_moved_to_different_section_or_context():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    v1_content = (
        "# Nate\n\n"
        "## Current\n"
        "- Lives in Denver.\n\n"
        "## History\n"
        "- Graduated in 2020."
    )
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.", v1_content,
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Nate moved to Boston."

    def llm_with_concurrent_move(**kwargs):
        cur = fs.read_node(uri, ctx)
        v2_content = (
            "# Nate\n\n"
            "## Current\n"
            "- Lives in Austin.\n\n"
            "## History\n"
            "- Graduated in 2020.\n"
            "- Lives in Denver."
        )
        fs.write_node(ContextNode(
            uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            cur.abstract, cur.overview, v2_content,
            {**cur.metadata, "expected_version": 1},
        ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                "abstract": "Nate lives in Boston.", "overview": "- Lives in Boston.",
                "evidence_quote": source, "confidence": 0.96,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_with_concurrent_move))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    llm.complete_with_tools.assert_called_once()
    assert result["degraded"] is True
    assert result["fast_partial"] is True
    assert [f["target_uri"] for f in result["failed_nodes"]] == [uri]
    after = fs.read_node(uri, ctx)
    assert after.metadata["version"] == 2
    assert "- Lives in Austin." in after.content
    assert "- Lives in Denver." in after.content.split("## History", 1)[-1]
    assert "- Lives in Boston." not in after.content


def test_fast_append_memory_dedup_requires_complete_entry_not_substring():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate has pet Max.", "- Max", "# Nate\n\n## Pets\n- Max",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Nate also adopted Fern."

    def llm_with_concurrent_prefix_collision(**kwargs):
        cur = fs.read_node(uri, ctx)
        fs.write_node(ContextNode(
            uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            cur.abstract, cur.overview, cur.content + "\n- Fern Jr.",
            {**cur.metadata, "expected_version": 1},
        ), ctx)
        return [
            {"tool": "append_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "text": "- Fern",
                "abstract": "Nate has pets Max and Fern.", "overview": "- Max\n- Fern",
                "evidence_quote": source, "confidence": 0.96,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_with_concurrent_prefix_collision))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert not result.get("degraded")
    after = fs.read_node(uri, ctx)
    assert after.metadata["version"] == 3
    lines = [line.strip() for line in after.content.splitlines()]
    assert "- Fern Jr." in lines
    assert "- Fern" in lines

    # Exact duplicate entry is still deduplicated without repeating.
    llm2 = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "append_memory", "input": {
            "target_uri": uri, "expected_version": 3,
            "text": "- Fern",
            "abstract": "Nate has pets Max, Fern Jr. and Fern.", "overview": "- Max\n- Fern Jr.\n- Fern",
            "evidence_quote": source, "confidence": 0.96,
        }},
        _summary(source),
    ]))
    api2 = MemoryWriteAPI(fs, llm2, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api2._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 3\n{after.content}"],
        read_nodes={uri: after}, read_versions={uri: 3},
    )))
    api2.commit_session([{"role": "user", "content": source, "id": "m2"}], ctx, archive_id="a2")
    final_lines = [line.strip() for line in fs.read_node(uri, ctx).content.splitlines()]
    assert final_lines.count("- Fern") == 1


def test_fast_oversized_content_degrades_instead_of_silently_truncating_trailing_facts():
    from core.errors import NodeNotFoundError
    from core.validation import MAX_CONTENT_LEN

    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uris = URIResolver(SchemaRegistry())
    alice_uri = uris.resolve("entity", {"routing_key": "alice"}, ctx)
    bob_uri = uris.resolve("entity", {"routing_key": "bob"}, ctx)
    fs.write_node(ContextNode(
        bob_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Bob lives in NYC.", "- Lives in NYC.", "# Bob\n\n## Details\n- Lives in NYC.",
        {"version": 1, "routing_key": "bob", "object_name": "Bob", "scope_ref": ""},
    ), ctx)
    bob_v1 = fs.read_node(bob_uri, ctx)
    source = "Alice has a long note and is allergic to peanuts. Bob also has a long note."
    oversized = "- Long log: " + ("A" * MAX_CONTENT_LEN)
    llm = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "extract_entity", "input": {
            "object_name": "Alice", "scope_ref": "", "routing_key": "alice",
            "abstract": "Alice is allergic to peanuts.",
            "overview": "- Lives in Seattle.\n- Allergic to peanuts.",
            "content": f"# Alice\n\n## Details\n- Lives in Seattle.\n{oversized}\n- Allergic to peanuts.",
            "confidence": 0.96,
        }},
        {"tool": "append_memory", "input": {
            "target_uri": bob_uri, "expected_version": 1,
            "text": f"{oversized}\n- Plays violin.",
            "abstract": "Bob plays violin.", "overview": "- Lives in NYC.\n- Plays violin.",
            "evidence_quote": "Bob also has a long note.", "confidence": 0.96,
        }},
        _summary(source),
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {bob_uri}\nVersion: 1\n{bob_v1.content}"],
        read_nodes={bob_uri: bob_v1}, read_versions={bob_uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert result["degraded"] is True
    assert result["fast_partial"] is True
    assert result["writes_completed"] == 1  # summary only; neither oversized card silently truncated
    assert [f["tool"] for f in result["failed_nodes"]] == ["extract_entity", "append_memory"]
    with pytest.raises(NodeNotFoundError):
        fs.read_node(alice_uri, ctx)
    bob_after = fs.read_node(bob_uri, ctx)
    assert bob_after.metadata["version"] == 1
    assert bob_after.content == bob_v1.content


def test_fast_entity_card_rejects_lossy_empty_fact_heading():
    from core.errors import NodeNotFoundError

    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    source = "Alice 不吃辣，喜欢徒步。"
    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=[
        [
            {"tool": "extract_entity", "input": {
                "object_name": "Alice", "scope_ref": "", "routing_key": "alice",
                "abstract": "Alice 不吃辣，喜欢徒步。",
                "overview": "- 不吃辣\n- 喜欢徒步",
                "content": "# Alice\n## 不吃辣\n## 爱好\n- 徒步",
                "confidence": 0.96,
            }},
            _summary(source),
        ],
        [
            {"tool": "extract_entity", "input": {
                "object_name": "Alice", "scope_ref": "", "routing_key": "alice",
                "abstract": "Alice 喜欢徒步，不吃辣。",
                "overview": "- 喜欢徒步\n- 不吃辣",
                "content": "# Alice\n## 爱好\n- 徒步\n## 不吃辣",
                "confidence": 0.96,
            }},
            _summary(source),
        ],
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    alice_uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "alice"}, ctx)

    for idx in (1, 2):
        res = api.commit_session([{"role": "user", "content": source, "id": f"m{idx}"}], ctx, archive_id=f"a{idx}")
        assert res["degraded"] is True
        assert res["fast_partial"] is True
        assert [f["tool"] for f in res["failed_nodes"]] == ["extract_entity"]
        with pytest.raises(NodeNotFoundError):
            fs.read_node(alice_uri, ctx)


def test_fast_unhashable_expected_version_isolates_candidate_without_aborting_batch():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uris = URIResolver(SchemaRegistry())
    nate_uri = uris.resolve("entity", {"routing_key": "nate"}, ctx)
    fern_uri = uris.resolve("entity", {"routing_key": "fern"}, ctx)
    fs.write_node(ContextNode(
        nate_uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.",
        "# Nate\n\n## Details\n- Lives in Denver.",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    nate_v1 = fs.read_node(nate_uri, ctx)
    source = "Nate moved to Boston and Fern is his cat."
    llm = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "edit_memory", "input": {
            "target_uri": nate_uri, "expected_version": [],
            "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
            "abstract": "Nate lives in Boston.", "overview": "- Lives in Boston.",
            "evidence_quote": "Nate moved to Boston", "confidence": 0.96,
        }},
        {"tool": "extract_entity", "input": {
            "object_name": "Fern", "scope_ref": "", "routing_key": "fern",
            "abstract": "Fern is Nate's cat.", "overview": "- Nate's cat.",
            "content": "# Fern\n\n## Identity\n- Fern is Nate's cat.", "confidence": 0.96,
        }},
        _summary(source),
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {nate_uri}\nVersion: 1\n{nate_v1.content}"],
        read_nodes={nate_uri: nate_v1}, read_versions={nate_uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert result["degraded"] is True
    assert result["fast_partial"] is True
    assert result["writes_completed"] == 2  # Fern + summary persisted
    assert [f["tool"] for f in result["failed_nodes"]] == ["edit_memory"]
    assert "Fern is Nate's cat." in fs.read_node(fern_uri, ctx).content
    assert fs.read_node(nate_uri, ctx).metadata["version"] == 1


@pytest.mark.parametrize("variant", ["replaced_then_inserted_before_next", "inserted_before_replaced_after_prev"])
def test_fast_replay_rejects_same_section_displaced_match_before_or_after_replacement(variant):
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    if variant == "replaced_then_inserted_before_next":
        v1_content = "# Nate\n\n## Details\n- Lives in Denver.\n- Works at Acme."
        v2_content = "# Nate\n\n## Details\n- Lives in Austin.\n- Lives in Denver.\n- Works at Acme."
    else:
        v1_content = "# Nate\n\n## Details\n- Works at Acme.\n- Lives in Denver.\n- Plays guitar."
        v2_content = "# Nate\n\n## Details\n- Works at Acme.\n- Lives in Denver.\n- Lives in Austin.\n- Plays guitar."
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.", v1_content,
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Nate moved to Boston."

    def llm_with_same_section_displacement(**kwargs):
        cur = fs.read_node(uri, ctx)
        fs.write_node(ContextNode(
            uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            cur.abstract, cur.overview, v2_content,
            {**cur.metadata, "expected_version": 1},
        ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                "abstract": "Nate lives in Boston.", "overview": "- Lives in Boston.",
                "evidence_quote": source, "confidence": 0.96,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_with_same_section_displacement))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert result["degraded"] is True
    assert result["fast_partial"] is True
    assert [f["target_uri"] for f in result["failed_nodes"]] == [uri]
    after = fs.read_node(uri, ctx)
    assert after.metadata["version"] == 2
    assert after.content == v2_content


@pytest.mark.parametrize("with_surrounding_lines", [False, True])
def test_fast_replay_rejects_duplicate_section_heading_history_copy(with_surrounding_lines):
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    if with_surrounding_lines:
        v1_content = "# Nate\n\n## Location\n- Country: USA\n- Lives in Denver.\n- Zip: 80202"
        v2_content = (
            "# Nate\n\n## Location\n- Country: USA\n- Lives in Austin.\n- Zip: 78701\n\n"
            "## Location\n- Country: USA\n- Lives in Denver.\n- Zip: 80202"
        )
    else:
        v1_content = "# Nate\n\n## Location\n- Lives in Denver."
        v2_content = "# Nate\n\n## Location\n- Lives in Austin.\n\n## Location\n- Lives in Denver."
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.", v1_content,
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Nate moved to Boston."

    def llm_with_duplicate_section(**kwargs):
        cur = fs.read_node(uri, ctx)
        fs.write_node(ContextNode(
            uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            cur.abstract, cur.overview, v2_content,
            {**cur.metadata, "expected_version": 1},
        ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                "abstract": "Nate lives in Boston.", "overview": "- Lives in Boston.",
                "evidence_quote": source, "confidence": 0.96,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_with_duplicate_section))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert result["degraded"] is True
    assert result["fast_partial"] is True
    assert [f["target_uri"] for f in result["failed_nodes"]] == [uri]
    after = fs.read_node(uri, ctx)
    assert after.metadata["version"] == 2
    assert after.content == v2_content


def test_fast_replay_allows_non_adjacent_insert_before_target_in_same_section():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    v1_content = "# Nate\n\n## Details\n- Works at Acme.\n- Lives in Denver."
    v2_content = "# Nate\n\n## Details\n- Plays chess.\n- Works at Acme.\n- Lives in Denver."
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Works at Acme.\n- Lives in Denver.", v1_content,
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Nate moved to Boston."

    def llm_with_non_adjacent_insert(**kwargs):
        cur = fs.read_node(uri, ctx)
        fs.write_node(ContextNode(
            uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            cur.abstract, cur.overview, v2_content,
            {**cur.metadata, "expected_version": 1},
        ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                "abstract": "Nate lives in Boston.", "overview": "- Works at Acme.\n- Lives in Boston.",
                "evidence_quote": source, "confidence": 0.96,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_with_non_adjacent_insert))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert not result.get("degraded")
    after = fs.read_node(uri, ctx)
    assert after.metadata["version"] == 3
    assert after.content == "# Nate\n\n## Details\n- Plays chess.\n- Works at Acme.\n- Lives in Boston."


def test_fast_replay_rejects_end_of_section_append_touching_edited_last_line():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    v1_content = "# Nate\n\n## Details\n- Works at Acme.\n- Lives in Denver."
    v2_content = "# Nate\n\n## Details\n- Works at Acme.\n- Lives in Denver.\n- Lives in Austin."
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Works at Acme.\n- Lives in Denver.", v1_content,
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Nate moved to Boston."

    def llm_with_touching_eof_append(**kwargs):
        cur = fs.read_node(uri, ctx)
        fs.write_node(ContextNode(
            uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            cur.abstract, cur.overview, v2_content,
            {**cur.metadata, "expected_version": 1},
        ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                "abstract": "Nate lives in Boston.", "overview": "- Works at Acme.\n- Lives in Boston.",
                "evidence_quote": source, "confidence": 0.96,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_with_touching_eof_append))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert result["degraded"] is True
    assert result["fast_partial"] is True
    assert [f["target_uri"] for f in result["failed_nodes"]] == [uri]
    after = fs.read_node(uri, ctx)
    assert after.metadata["version"] == 2
    assert after.content == v2_content


def test_fast_incremental_edit_preserves_oversized_view_facts_and_degrades_if_content_overflows():
    from core.validation import MAX_ABSTRACT_LEN, MAX_CONTENT_LEN, MAX_OVERVIEW_LEN

    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.",
        "# Nate\n\n## Details\n- Lives in Denver.",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Nate moved to Boston, speaks Japanese fluently, and collects vintage vinyl."
    long_abstract = "Nate moved to Boston. " + ("A" * MAX_ABSTRACT_LEN) + " TAIL_ABSTRACT_JAPANESE"
    long_overview = "- Lives in Boston.\n" + ("B" * (MAX_OVERVIEW_LEN + 50)) + " TAIL_OVERVIEW_VINYL"
    llm = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "edit_memory", "input": {
            "target_uri": uri, "expected_version": 1,
            "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
            "abstract": long_abstract, "overview": long_overview,
            "evidence_quote": "Nate moved to Boston", "confidence": 0.96,
        }},
        _summary(source),
    ]))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert not result.get("degraded")
    after = fs.read_node(uri, ctx)
    assert after.metadata["version"] == 2
    assert len(after.abstract) <= MAX_ABSTRACT_LEN
    assert len(after.overview) <= MAX_OVERVIEW_LEN
    assert "TAIL_ABSTRACT_JAPANESE" in after.content
    assert "TAIL_OVERVIEW_VINYL" in after.content

    # When preserving the overflow would exceed MAX_CONTENT_LEN, isolate the candidate without truncating.
    llm_overflow = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "edit_memory", "input": {
            "target_uri": uri, "expected_version": 2,
            "search": "- Lives in Boston.", "replacement": "- Lives in Seattle.",
            "abstract": "Nate moved to Seattle.",
            "overview": "- Lives in Seattle.\n- " + ("Z" * MAX_CONTENT_LEN),
            "evidence_quote": "Nate moved to Boston", "confidence": 0.96,
        }},
        _summary(source),
    ]))
    api2 = MemoryWriteAPI(fs, llm_overflow, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api2._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 2\n{after.content}"],
        read_nodes={uri: after}, read_versions={uri: 2},
    )))
    res2 = api2.commit_session([{"role": "user", "content": source, "id": "m2"}], ctx, archive_id="a2")
    assert res2["degraded"] is True
    assert [f["tool"] for f in res2["failed_nodes"]] == ["edit_memory"]
    assert fs.read_node(uri, ctx).metadata["version"] == 2


def test_default_eager_lazy_append_memory_preserves_substring_dedup_contract():
    from extraction.tool_builder import parse_tool_call

    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    registry = SchemaRegistry()
    uri = URIResolver(registry).resolve("entity", {"routing_key": "nate"}, ctx)
    node = ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate played chess.", "- Recently played chess at lunch.",
        "# Nate\n\n## Details\n- Recently played chess at lunch.",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    )
    parsed = parse_tool_call(
        "append_memory",
        {
            "target_uri": uri, "expected_version": 1,
            "text": "played chess",
            "abstract": "Nate played chess.",
            "overview": "- Recently played chess at lunch.",
            "confidence": 0.95,
        },
        registry, read_nodes={uri: node}, ctx=ctx,
    )
    assert parsed is not None
    assert parsed[2].content == node.content


def test_fast_salvaged_routing_key_remaps_unambiguous_relation_endpoints_only():
    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    source = "Caroline works at Acme."
    llm_unambiguous = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "extract_entity", "input": {
            "object_name": "Caroline", "scope_ref": "", "routing_key": "entity",
            "abstract": "Caroline works at Acme.", "overview": "- Works at Acme.",
            "content": "# Caroline\n\n## Work\n- Works at Acme.",
            "update_activation": "Caroline works at Acme.", "confidence": 0.96,
        }},
        {"tool": "extract_entity", "input": {
            "object_name": "Acme", "scope_ref": "", "routing_key": "acme",
            "abstract": "Acme employs Caroline.", "overview": "- Employs Caroline.",
            "content": "# Acme\n\n## Staff\n- Employs Caroline.",
            "update_activation": "Acme employs Caroline.", "confidence": 0.96,
        }},
        {"tool": "extract_relation", "input": {
            "from_category": "entity", "from_routing_key": "entity",
            "to_category": "entity", "to_routing_key": "acme",
            "relation_type": "belongs_to", "weight": 0.9, "reason": "Caroline works at Acme",
        }},
        _summary(source),
    ]))
    api = MemoryWriteAPI(
        fs, llm_unambiguous, extraction_mode="fast", card_format_enabled=True,
        directory_summary_enabled=False, graph_enabled=True, relation_store=Mock(),
    )
    res1 = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")
    assert res1["graph"]["native_relation_accepted"] == 1
    assert res1["graph"]["native_relation_rejections"] == []
    caroline_uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "caroline"}, ctx)
    assert "entity" not in fs.read_node(caroline_uri, ctx).metadata.get("routing_key_aliases", [])

    # Ambiguous: two entities in the same batch both used routing_key="entity" -> do NOT guess endpoint.
    fs2 = MemoryFS()
    llm_ambiguous = SimpleNamespace(complete_with_tools=Mock(return_value=[
        {"tool": "extract_entity", "input": {
            "object_name": "Caroline", "scope_ref": "", "routing_key": "entity",
            "abstract": "Caroline works at Acme.", "overview": "- Works at Acme.",
            "content": "# Caroline\n\n## Work\n- Works at Acme.",
            "update_activation": "Caroline works at Acme.", "confidence": 0.96,
        }},
        {"tool": "extract_entity", "input": {
            "object_name": "Melanie", "scope_ref": "", "routing_key": "entity",
            "abstract": "Melanie paints.", "overview": "- Paints.",
            "content": "# Melanie\n\n## Art\n- Paints.",
            "update_activation": "Melanie paints.", "confidence": 0.96,
        }},
        {"tool": "extract_entity", "input": {
            "object_name": "Acme", "scope_ref": "", "routing_key": "acme",
            "abstract": "Acme.", "overview": "- Company.",
            "content": "# Acme\n\n## Staff\n- Company.",
            "update_activation": "Acme is a company.", "confidence": 0.96,
        }},
        {"tool": "extract_relation", "input": {
            "from_category": "entity", "from_routing_key": "entity",
            "to_category": "entity", "to_routing_key": "acme",
            "relation_type": "belongs_to", "weight": 0.9, "reason": "ambiguous ref",
        }},
        _summary(source),
    ]))
    api2 = MemoryWriteAPI(
        fs2, llm_ambiguous, extraction_mode="fast", card_format_enabled=True,
        directory_summary_enabled=False, graph_enabled=True, relation_store=Mock(),
    )
    res2 = api2.commit_session([{"role": "user", "content": source, "id": "m2"}], ctx, archive_id="a2")
    assert res2["graph"]["native_relation_accepted"] == 0
    assert res2["graph"]["native_relation_rejections"] == ["missing_endpoint"]


def test_fast_diff3_handles_large_repeated_inputs():
    from extraction.incremental_edit import _edit_anchor_matches, _find_unique_span, compute_edit_anchor

    n_lines = 4000
    # 1) Suffix fast path: change at top, 4000 repeated lines, target at bottom -> O(N) & merges cleanly.
    base_suf = "# Doc\n\n## Log\n" + ("- ok\n" * n_lines) + "- Separator.\n- Target line.\n"
    theirs_suf = "# Doc\n\n## Log\n- new\n" + ("- ok\n" * n_lines) + "- Separator.\n- Target line.\n"
    anchor_suf = compute_edit_anchor(base_suf, "- Target line.", allow_whitespace_normalization=True)
    span_suf = _find_unique_span(theirs_suf, "- Target line.", allow_whitespace_normalization=True)
    assert _edit_anchor_matches(theirs_suf, span_suf, anchor_suf) is True

    # 2) Adversarial middle slice: changes at BOTH top AND bottom around 4000 repeated lines -> fast False.
    base_mid = "# Doc\n\n## Log\n- Top A\n" + ("- ok\n" * n_lines) + "- Target line.\n- ok\n- Bottom A\n"
    theirs_mid = "# Doc\n\n## Log\n- Top B\n" + ("- ok\n" * n_lines) + "- Target line.\n- ok\n- Bottom B\n"
    anchor_mid = compute_edit_anchor(base_mid, "- Target line.", allow_whitespace_normalization=True)
    span_mid = _find_unique_span(theirs_mid, "- Target line.", allow_whitespace_normalization=True)
    assert _edit_anchor_matches(theirs_mid, span_mid, anchor_mid) is False


def test_fast_replay_preserves_salvaged_oversized_view_facts_without_resurrecting_stale_lines():
    from core.validation import MAX_ABSTRACT_LEN, MAX_OVERVIEW_LEN

    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "nate"}, ctx)
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Nate lives in Denver.", "- Lives in Denver.\n- Works at Acme.\n- Enjoys hiking.",
        "# Nate\n\n## Details\n- Lives in Denver.\n- Works at Acme.\n- Enjoys hiking.",
        {"version": 1, "routing_key": "nate", "object_name": "Nate", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Nate moved to Boston, speaks Japanese fluently, and collects vintage vinyl."
    long_abstract = "Nate moved to Boston. " + ("A" * MAX_ABSTRACT_LEN) + " TAIL_ABSTRACT_JAPANESE"
    long_overview = (
        "- Lives in Boston.\n- Works at Acme.\n- Enjoys hiking.\n"
        + ("B" * (MAX_OVERVIEW_LEN + 50)) + " TAIL_OVERVIEW_VINYL"
    )

    def llm_with_concurrent_edit(**kwargs):
        cur = fs.read_node(uri, ctx)
        # Concurrently update '- Enjoys hiking.' -> '- Enjoys cycling.' and append '- Plays chess.'
        # (leaving '- Works at Acme.' untouched as diff3 separator after '- Lives in Denver.').
        v2_content = cur.content.replace("- Enjoys hiking.", "- Enjoys cycling.") + "\n- Plays chess."
        fs.write_node(ContextNode(
            uri, "MEMORY", "entity", 0, ctx.user_space_name(),
            cur.abstract, cur.overview, v2_content,
            {**cur.metadata, "expected_version": 1},
        ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                "abstract": long_abstract, "overview": long_overview,
                "evidence_quote": "Nate moved to Boston", "confidence": 0.96,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_with_concurrent_edit))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert not result.get("degraded")
    after = fs.read_node(uri, ctx)
    assert after.metadata["version"] == 3
    assert "- Lives in Boston." in after.content
    assert "- Plays chess." in after.content
    assert "- Enjoys cycling." in after.content
    assert "- Enjoys hiking." not in after.content  # stale v1 line from overview was NOT resurrected
    assert "TAIL_ABSTRACT_JAPANESE" in after.content
    assert "TAIL_OVERVIEW_VINYL" in after.content


def test_fast_append_block_matches_large_repeated_inputs_and_trims_leading_blanks():
    from extraction.incremental_edit import _append_block_present

    assert _append_block_present("x\nx\nx\ny", "x\nx\ny") is True
    assert _append_block_present("x\nx\ny\nz", "x\nx\nx") is False
    assert _append_block_present("- Fern Jr.\n- Max", "- Fern") is False
    assert _append_block_present("- Fern Jr.\n- Fern", "- Fern") is True

    content = "x\n" * 33000
    text = ("x\n" * 16000) + "y"
    assert _append_block_present(content, text) is False

    # Leading blank lines must be trimmed via O(M) indexing, not repeated list.pop(0).
    leading_blanks_text = ("\n" * 90000) + "- Fact B."
    assert _append_block_present("# Doc\n\n## Details\n- Fact A.", leading_blanks_text) is False


@pytest.mark.parametrize("mode", ["normal", "replay"])
def test_fast_overflow_dedup_preserves_same_entry_under_distinct_section(mode):
    from core.validation import MAX_OVERVIEW_LEN

    fs = MemoryFS()
    ctx = RequestContext("acme", "alice", "agent", "session", "trace")
    uri = URIResolver(SchemaRegistry()).resolve("entity", {"routing_key": "alice"}, ctx)
    v1_content = (
        "# Alice\n\n"
        "## Family\n"
        "- Morgan\n\n"
        "## Notes\n"
        "- Lives in Denver.\n"
        "- Works at Acme."
    )
    fs.write_node(ContextNode(
        uri, "MEMORY", "entity", 0, ctx.user_space_name(),
        "Alice's family and notes.", "- Morgan\n- Lives in Denver.", v1_content,
        {"version": 1, "routing_key": "alice", "object_name": "Alice", "scope_ref": ""},
    ), ctx)
    node_v1 = fs.read_node(uri, ctx)
    source = "Alice moved to Boston and listed Morgan as her emergency contact."
    long_overview = (
        "- Lives in Boston.\n"
        "- " + ("X" * MAX_OVERVIEW_LEN) + "\n"
        "## Family\n"
        "- Morgan\n"
        "## Emergency Contact\n"
        "- Morgan"
    )

    def llm_fn(**kwargs):
        if mode == "replay":
            cur = fs.read_node(uri, ctx)
            fs.write_node(ContextNode(
                uri, "MEMORY", "entity", 0, ctx.user_space_name(),
                cur.abstract, cur.overview, cur.content + "\n- Plays chess.",
                {**cur.metadata, "expected_version": 1},
            ), ctx)
        return [
            {"tool": "edit_memory", "input": {
                "target_uri": uri, "expected_version": 1,
                "search": "- Lives in Denver.", "replacement": "- Lives in Boston.",
                "abstract": "Alice moved to Boston; Morgan is emergency contact.",
                "overview": long_overview,
                "evidence_quote": "Alice moved to Boston", "confidence": 0.96,
            }},
            _summary(source),
        ]

    llm = SimpleNamespace(complete_with_tools=Mock(side_effect=llm_fn))
    api = MemoryWriteAPI(fs, llm, extraction_mode="fast", card_format_enabled=True, directory_summary_enabled=False)
    api._pipeline._extractors[0]._prefetcher = SimpleNamespace(prefetch_for_span=Mock(return_value=PrefetchResult(
        messages=[f"URI: {uri}\nVersion: 1\n{node_v1.content}"],
        read_nodes={uri: node_v1}, read_versions={uri: 1},
    )))

    result = api.commit_session([{"role": "user", "content": source, "id": "m1"}], ctx, archive_id="a1")

    assert not result.get("degraded")
    after = fs.read_node(uri, ctx)
    assert after.metadata["version"] == (3 if mode == "replay" else 2)
    assert after.content.count("## Family") == 1
    assert "## Emergency Contact" in after.content
    assert "- Morgan" in after.content.split("## Emergency Contact", 1)[-1]
    assert sum(1 for line in after.content.splitlines() if line.strip() == "- Morgan") == 2
    if mode == "replay":
        assert "- Plays chess." in after.content


def test_fast_overflow_keeps_parent_with_new_children():
    from extraction.snapshot_repair import extract_missing_overflow

    content = "# Alice\n\n## Pets\n- Dog\n  - Adopted in May."
    overview = "## Pets\n- Cat\n- Dog\n  - Adopted in May.\n  - Allergic to peanuts.\n  - Likes walks."

    assert extract_missing_overflow(content, [overview]) == (
        "## Pets\n- Cat\n- Dog\n  - Allergic to peanuts.\n  - Likes walks."
    )


def test_fast_overflow_reuses_flattened_section_path():
    from extraction.snapshot_repair import extract_missing_overflow

    parent = "Pets / Birds"
    content = f"# Alice\n## {parent} / Parrot\n- Morgan\n  - Adopted in May."
    overview = (
        f"## {parent}\n"
        + "### Parrot\n- Morgan\n  - Adopted in May.\n" * 500
        + "### Cockatiel\n- Morgan"
    )

    assert extract_missing_overflow(content, [overview]) == f"## {parent}\n### Cockatiel\n- Morgan"
