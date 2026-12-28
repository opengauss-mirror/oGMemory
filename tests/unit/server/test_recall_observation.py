"""Recall manifests reflect only the evidence the caller actually received."""

from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from benchmarks.trace_feedback.scenario import recall_scenario
from core.errors import AccessDeniedError, NodeBrokenError, NodeNotFoundError
from core.models import RetrievedBlock, SearchMemoryResult
from retrieval.evidence_selector import hydrate_evidence, select_evidence
from server.mcp_security import MCPVisibilityError
from server.mcp_tools import query_memory, read_memory
from server.recall_observation import RecallObservation
from service.api import ReadAPI
from tests.unit.retrieval.graph_scenario import CTX as GRAPH_CTX, ROOT as GRAPH_ROOT, components, pipeline


class Manifests:
    def __init__(self):
        self.records = {}

    def begin_observation(self, ctx):
        return ctx.session_id

    def save_manifest(self, ctx, manifest, *, generation, event=None):
        self.event = event
        self.records[manifest["retrieval_id"]] = json.loads(json.dumps(manifest))

    def get_manifest(self, ctx, retrieval_id):
        if retrieval_id not in self.records:
            raise AccessDeniedError("feedback", ctx.account_id, "unavailable retrieval")
        return self.records[retrieval_id]

    def manifest(self, result):
        return self.records[result["retrieval_id"]]

    def only(self):
        assert len(self.records) == 1
        return next(iter(self.records.values()))


def _assert_anonymous_denial(manifest, count=1):
    assert (manifest["denied_count"] == count if count else manifest["denied_count"])
    assert not any(manifest[k] for k in ("replay", "query_hash", "candidates"))


def _attach_graph_pipeline(service, *, uris=None, before_assembly=None):
    fs, reader, graph, lane, embedder, nodes = components(uris=uris)
    pipe = pipeline(reader, graph, lane, embedder, nodes[0], before_assembly=before_assembly)
    pipe.cfg.feedback_observation_enabled = True
    service.get_read_api = lambda: ReadAPI(pipe, read_service=reader, config=pipe.cfg)
    return fs, lane, nodes


@pytest.fixture
def recall():
    return recall_scenario("ac", Manifests(), revision=7, query="export report", content="Private instructions",
                           scores={"first": .93, "second": .92, "third": .91, "last": .1})


def test_compose_preserves_score_gap_and_binds_final_read_without_storing_text(recall):
    service, params, store, node, hits = recall
    result = service.compose(params)
    manifest = store.manifest(result)
    assert manifest["request_ids"] == ["trace-main", "trace-summary"]
    assert (manifest["session_id"], manifest["run_id"], manifest["attempt_id"]) == ("session", "run", "attempt-1")
    assert not manifest["task_signature"] and store.event is None
    assert [row["score"] for row in manifest["candidates"]] == [0.93, 0.92, 0.91, 0.1]
    assert manifest["candidates"][-1]["reason"] == "score_gap" and manifest["candidates"][0]["unit_revision"] == 2
    assert manifest["replay"]["ordinary"][0]["reason"] == "ready" and manifest["replay"]["ordinary"][0]["unit_revision"] == 7
    assert [item["unit_key"] for item in result["items"]] == ["first", "second", "third"]
    assert [item["item_id"] for item in result["items"]] == [i["item_id"] for i in manifest["items"]]
    assert len({item["item_id"] for item in result["items"]}) == 3
    assert all(i["unit_revision"] == 7 and i["exposure"] == "delivered" and i["selected"] and i["rendered"] and i["returned"] for i in manifest["items"])
    assert params["query"] not in json.dumps(manifest) and "Private instructions" not in json.dumps(manifest)


def test_old_compose_and_storage_failure_never_issue_ids(recall, caplog):
    service, params, store, _, hits = recall
    hits.clear()
    service._cfg.feedback_observation_enabled = False
    baseline = service.compose(params)
    assert not store.records
    service._cfg.feedback_observation_enabled = True
    assert service.compose({**params, "include_feedback_ids": False}) == baseline and not store.only()["items"]
    store.save_manifest = Mock(side_effect=RuntimeError("do not log secrets"))
    assert service.compose(params) == baseline
    assert "feedback_manifest_missing" in caplog.text and "do not log secrets" not in caplog.text


def test_prefetch_links_original_search_even_when_live_search_deduplicates(recall):
    service, params, store, _, hits = recall
    buffer = service.get_session_manager().get_topic_buffer("session")
    save, pending = store.save_manifest, []

    def before_save(*args, **kwargs):
        pending.append(buffer.injection_snapshot().pending_hits)
        buffer.clear_injected_tracking()
        save(*args, **kwargs)

    store.save_manifest = before_save
    del hits[2:]
    buffer.mark_injected([hits[0].uri])
    assert service.prefetch(params)["prefetched"] == 2
    prefetch = store.only()
    assert pending == [None] and prefetch["channel"] == "prefetch" and not prefetch["items"]
    hits.pop()
    manifest = store.manifest(service.compose(params))
    assert [i["unit_key"] for i in manifest["items"]] == ["first", "second"]
    assert all(i["source_retrieval_id"] == prefetch["retrieval_id"] for i in manifest["items"])


def test_compose_rechecks_returned_text_and_hides_denied_candidates(recall):
    service, params, store, node, hits = recall
    del hits[1:]
    hits.append(RetrievedBlock("ctx://foreign/users/secret/memories/profile", score=0.8, category="profile"))
    original = service._to_response
    service._to_response = lambda r: (setattr(r, "retrieved_evidence", ""), original(r))[1]
    result = service.compose(params)
    manifest = store.manifest(result)
    assert "foreign" not in json.dumps(manifest) and manifest["denied_count"] == 1 and not result["items"]
    item, = manifest["items"]
    assert item["rendered"] and not item["returned"] and item["exposure"] == "unknown"


@pytest.mark.parametrize("error, fallback", [
    (None, False), (NodeBrokenError, False), (NodeNotFoundError, False),
    (PermissionError, False), (PermissionError, True),
])
def test_graph_supplement_has_returned_feedback_item(recall, error, fallback):
    service, params, store, _, _ = recall
    path = (GRAPH_ROOT + "seed", GRAPH_ROOT + "bridge", GRAPH_ROOT + "supplement")
    reject_hook = []
    fs, lane, (a, b, c) = _attach_graph_pipeline(service, uris=path, before_assembly=(lambda: reject_hook[0]()) if error and not fallback else None)
    fs.nodes[c].content = "Supplemental fact"

    def reject():
        lane.read = Mock(side_effect=error(c))

    reject_hook.append(reject)
    if fallback:
        deliver = lane.deliver

        def fail_after_denial(*args, **kwargs):
            reject()
            deliver(*args, **kwargs)
            raise RuntimeError("later rendering failure")

        lane.deliver = fail_after_denial
    service._cfg.graph_backend = "sql"
    result = service.compose(dict(params, _ctx=GRAPH_CTX, query="fact"))
    manifest = store.manifest(result)
    if error:
        assert manifest["denied_count"] == int(error is PermissionError)
        assert bool(manifest["replay"]) == (error is not PermissionError)
        assert manifest["failures"] == {NodeBrokenError: ["node_broken"], NodeNotFoundError: ["node_missing"], PermissionError: []}[error]
        return
    items = manifest["items"]
    assert f"{c}\nSupplemental fact" in result["retrievedEvidence"]
    assert [i["uri"] for i in items] == [a, b, c] and not manifest["truncated"]
    assert items[-1]["returned"] and items[-1]["item_id"] == result["items"][-1]["item_id"]
    fs.nodes[c].content = "Supplemental fact " * 5000
    tight = store.manifest(service.compose(dict(params, _ctx=GRAPH_CTX, query="fact", tokenBudget=56000)))
    assert tight["truncated"] and [i["uri"] for i in tight["items"]] == [a, b]


def test_graph_path_denial_is_anonymous(recall):
    service, params, store, node, _ = recall
    ctx = params["_ctx"]
    obs = RecallObservation.start(service, ctx, "compose", "private", params)
    entries = [dict(uri=node.uri, metadata={"graph_revision_bindings": {node.uri: 1, "bridge": 2}})]
    read = Mock(side_effect=[RetrievedBlock(node.uri, abstract="hit", metadata={"version": 1}), PermissionError()])
    obs.hydrated("ordinary", entries, *hydrate_evidence(entries, read, ctx, observe=True))
    _assert_anonymous_denial(store.records[obs.save({})])


@pytest.mark.parametrize("stage", ["search", "staging", "billing"])
def test_prefetch_timeout(recall, monkeypatch, stage):
    service, params, store, *_ = recall
    fail = Mock(side_effect=TimeoutError)
    if stage == "search":
        service.get_read_api = lambda: Mock(search_memory=fail)
    elif stage == "staging":
        monkeypatch.setattr(service.get_session_manager().get_topic_buffer("session"), "set_pending_injection", fail)
    else:
        monkeypatch.setattr("server.memory_service._service_billing_record", fail)
    assert not service.prefetch(params)["ok"]
    record = store.only()
    assert record["partial"] and record["failures"] == ["timeout"] and record["replay"]["prefetch"][stage] == "failed"
    assert bool(record["candidates"]) == (stage != "search")


def test_message_only_delivery(recall, monkeypatch):
    from tests.feedback_samples import RUN
    from tests.unit.evidence.test_context import fact, result, unit

    service, params, store, _, hits = recall
    hits.clear()
    quote = "我完成了摄影课程。"
    item = unit("u", "背景介绍。" * 20 + quote + "其他话题。" * 20)
    evidence = result([item], [fact(item, quote)], [["u"]])
    evidence.query = "我完成了什么摄影课程？"
    evidence.diagnostics.update(partial=False, truncated=False)
    monkeypatch.setattr("server.recall_observation.current_host", lambda *_: (RUN, lambda: 1, {"snapshot_ref": "s"}))
    service._retrieve_message_evidence = Mock(return_value=evidence)
    assert quote in service.compose(params)["retrievedEvidence"]
    service.get_read_api = lambda: Mock(search_memory=Mock(return_value=SearchMemoryResult(message_evidence=evidence.to_dict())))
    assert query_memory(service, query="q", request_context=params["_ctx"])["message_evidence"]["evidence"] == [item]
    compose, mcp = store.records.values()
    assert compose["truncated"] and compose["replay"]["message"]["shortened_count"] == 1 and quote not in json.dumps(store.records, ensure_ascii=False)
    for record in (compose, mcp):
        msg = record["replay"]["message"]
        assert not record["empty"] and not record["items"] and msg["returned"] and record["replay"]["snapshot_available"] and not msg["recomputable"] and msg["missing_reason"]
    service._format_working_set = Mock(side_effect=RuntimeError("ws down"))
    skipped = store.manifest(service.compose(dict(params, tokenBudget=55002)))
    assert skipped["truncated"] and skipped["replay"]["message"]["render_skip_reason"] == "character_budget"


def test_message_permission_denial_and_default_budget(recall, monkeypatch):
    service, params, store, *_ = recall
    service._cfg.extraction_engine = "deterministic"
    monkeypatch.setattr("service.evidence_service.EvidenceService.search", Mock(side_effect=TimeoutError("private timeout")))
    timed_out = service.compose(dict(params, sessionId="session-timeout"))
    assert timed_out["items"]
    timeout_manifest = store.manifest(timed_out)
    assert timeout_manifest["partial"] is True and timeout_manifest["failures"] == ["timeout"]
    assert timeout_manifest["replay"]["message"]["retrieval"] == "failed" and "private timeout" not in json.dumps(timeout_manifest)
    store.records.clear()

    monkeypatch.setattr("service.evidence_service.EvidenceService.search", Mock(side_effect=PermissionError))
    service.compose(dict(params, tokenBudget=32))
    service.compose(params)
    api = ReadAPI(Mock(run=service.get_read_api().search_memory), message_evidence_provider=service._retrieve_message_evidence)
    api._cfg.feedback_observation_enabled = True
    service.get_read_api = lambda: api
    assert query_memory(service, query="q", request_context=params["_ctx"])["hits"]
    small, compose, mcp = store.records.values()
    assert small["budget_chars"] == 80000 and small["items"]
    for row in (compose, mcp):
        _assert_anonymous_denial(row)


@pytest.mark.parametrize("only,field,kind", [(True, "content", "full_content"), (False, "overview", "overview"),
                                             (True, "abstract", "abstract"), (True, "content", None),
                                             (False, "content", None)])
def test_code_delivery_matches_response(recall, only, field, kind, tmp_path):
    from service.code_resource_lifecycle import build_code_resource_nodes

    service, params, store, _, hits = recall
    if only or kind:
        hits.clear()
    service._cfg.code_retrieval_enabled = True
    service._rerank_decision_evidence = lambda q, items, **kw: (items, {"order": [i["uri"] for i in items]})
    path = tmp_path / "main.py"
    path.write_text("answer = 42")
    node = build_code_resource_nodes(account_id="ac", workspace_root=tmp_path, file_path=path, resource_root_slug="test")[2][0]
    item = dict(uri=node.uri, category="code", metadata=node.metadata, persisted=bool(kind), **{field: getattr(node, field)})
    service._get_code_retrieval_service = lambda: Mock(search=Mock(return_value=([item], {})))
    result = service.compose(dict(params, query="show code in src/main.py", code_memory_only=only, tokenBudget=32 if only and not kind else 128000))
    manifest = store.manifest(result)
    assert "[code]" in result["retrievedEvidence"] and not manifest["empty"]
    if not kind:
        assert item["uri"] not in json.dumps(manifest)
        if only:
            assert not result["items"] and not manifest["items"] and manifest["truncated"]
        else:
            assert manifest["items"][0]["rank"] == 2 and not manifest["replay"]["decision"]["recomputable"]
            for decision_stats, skipped in (
                ({"candidate_count": 2, "request_count": 0, "fallback": True, "error_type": "CapacityExceededError"}, False),
                ({"candidate_count": 1, "request_count": 0, "fallback": False}, True),
            ):
                service._rerank_decision_evidence = lambda q, items, stats=decision_stats, **kw: (items, stats)
                decision = store.manifest(service.compose(dict(params, query="show code in src/main.py")))["replay"]["decision"]
                assert bool(decision.get("skipped")) is skipped
                assert (decision.get("recomputable") is False and decision.get("missing_reason") == "transient_code") is (not skipped)
        return
    row, = manifest["items"]
    assert row["render_type"] == kind and row["content_generation"] == node.metadata["chunk_key"]
    assert row["content_hash"] == "sha256:" + node.metadata["chunk_hash"]
    assert result["items"][0]["item_id"] == row["item_id"] and row["ranges"] == [[0, len(item[field])]]


def test_injection_failure_discards_all_mapped_items(recall, monkeypatch):
    service, params, store, _, _ = recall
    monkeypatch.setattr(service.get_session_manager().get_topic_buffer("session"), "consume_injection", Mock(side_effect=RuntimeError))
    response = service.compose(params)
    manifest = store.manifest(response)
    assert not response["items"] and manifest["replay"]["assembly"] == "fallback"
    assert manifest["items"] and not any(i["returned"] for i in manifest["items"])


def test_mcp_search_read_link_and_exposure_after_character_budget(recall):
    service, params, store, _, _ = recall
    options = dict(request_context=params["_ctx"], run_id="run", include_feedback_ids=True)
    result = query_memory(service, query=params["query"], **options)
    search = store.manifest(result)
    assert search["request_ids"] == [result["request_id"]] and all(i["exposure"] == "unknown" for i in search["items"])
    hit = result["hits"][0]
    source = dict(uri=hit["uri"], unit_key=hit["unit_key"], source_retrieval_id=result["retrieval_id"], source_item_id=hit["item_id"], level="content")

    def read(**extra):
        return read_memory(service, **source, **(options | extra))

    detail = read()
    item, = store.manifest(detail)["items"]
    assert (item["item_id"], item["source_item_id"]) == (detail["item_id"], hit["item_id"]) and item["exposure"] == "delivered" and item["unit_revision"] == 7
    partial, = store.manifest(read(max_chars=8))["items"]
    assert partial["exposure"] == "partial" and partial["ranges"] == [[0, 8]]
    assert "source_item_id" not in store.manifest(read(run_id="other"))["items"][0]
    del store.records[result["retrieval_id"]]
    assert "source_retrieval_id" not in store.manifest(read())["items"][0]


def test_grounding_only_keeps_generation_but_correction_tracks_predecessor(recall):
    service, params, store, node, hits = recall
    unit = node.metadata["structured_fields"]["units"][0]
    revisions = node.metadata["agent_memory"]["units"]["first"]

    def read():
        detail = read_memory(service, uri="ogmemory://memories/tool_evidence/export", unit_key="first",
                             request_context=params["_ctx"], include_feedback_ids=True)
        return store.records[detail["retrieval_id"]]["items"][0]

    initial = read()
    unit["grounding"].append({"locator": "https://example.org/support"})
    revisions["revision"] += 1
    extended = read()
    assert initial["content_generation"] == extended["content_generation"]
    assert initial["content_hash"] == extended["content_hash"]
    assert initial["fragment_hash"] != extended["fragment_hash"]
    before = unit.copy()
    unit["content"] = "Changed instructions"
    revisions["revision"] += 1
    node.metadata["agent_memory"]["revisions"] = [
        {"key": "first", "action": "correction", "before": before, "after": unit, "revision": 9}]
    changed = read()
    assert changed["content_hash"] != initial["content_hash"]
    assert changed["previous_content_hash"] == initial["content_hash"]
    assert changed["previous_generation"] == initial["content_generation"] != changed["content_generation"]


def test_mcp_contract_has_opt_in_arguments_and_preserves_old_payloads(recall):
    import anyio

    from server.mcp_server import create_mcp_server

    service, params, store, _, _ = recall
    server = create_mcp_server(service=service, config=service._cfg)
    tools = {tool.name: tool.input_schema for tool in anyio.run(server.list_tools)}
    for name in ("ogm_query_memory", "ogm_read_memory"):
        schema = tools[name]
        fields = {"run_id", "attempt_id", "include_feedback_ids"}
        assert "tool_names" not in schema["properties"]
        if name == "ogm_read_memory":
            fields.update({"source_retrieval_id", "source_item_id"})
        assert fields <= schema["properties"].keys()
        assert fields.isdisjoint(schema["required"])
    ctx = params["_ctx"]
    service.get_auth_service = lambda: SimpleNamespace(role_control_active=lambda: False)
    service.build_context = lambda arguments, identity=None: ctx

    def call(tool_name, arguments):
        out = anyio.run(server.call_tool, tool_name, arguments)
        return out[1] if isinstance(out, tuple) else out.structured_content

    result = call("ogm_query_memory", {"query": params["query"]})
    assert len(store.records) == 1 and "retrieval_id" not in result and "item_id" not in result["hits"][0]
    observed = call("ogm_query_memory", {"query": params["query"], "run_id": "run", "attempt_id": "attempt-1", "include_feedback_ids": True})
    search_manifest = store.manifest(observed)
    assert (search_manifest["run_id"], search_manifest["attempt_id"]) == ("run", "attempt-1")
    hit = observed["hits"][0]
    detail = call("ogm_read_memory", {
        "uri": hit["uri"], "unit_key": hit["unit_key"], "level": "content",
        "run_id": "run", "attempt_id": "attempt-1", "include_feedback_ids": True,
        "source_retrieval_id": observed["retrieval_id"], "source_item_id": hit["item_id"],
    })
    read_item, = store.manifest(detail)["items"]
    assert (read_item["source_retrieval_id"], read_item["source_item_id"]) == (observed["retrieval_id"], hit["item_id"])
    service._cfg.feedback_observation_enabled = False
    assert result == call("ogm_query_memory", {"query": params["query"], "include_feedback_ids": True})


def test_mcp_candidate_filters_and_truncation_are_explained(recall, monkeypatch):
    service, params, store, _, hits = recall
    service._cfg.mcp_max_response_chars = 3
    hits.insert(0, RetrievedBlock("ctx://ac/users/user/memories/preferences/example", category="preference"))

    def search(**extra):
        return query_memory(service, query=params["query"], types=["tool_evidence"], request_context=params["_ctx"], **extra)

    result = search(top_k=2, include_feedback_ids=True)
    manifest = store.only()
    assert [c["reason"] for c in manifest["candidates"]] == ["type_filter", "truncated", "output_budget", "top_k", "top_k"]
    assert manifest["truncated"] and len(result["hits"]) == len(manifest["items"]) == 1
    assert "retrieval_id" not in result and "item_id" not in result["hits"][0]
    hits[:] = [hits[1], hits[0]]
    hits[0].metadata["grounding"] = [{"uri": "long-source"}]
    service._cfg.mcp_max_response_chars = len(hits[0].abstract)
    result = search(top_k=2, include_feedback_ids=True)
    assert result["hits"][0]["abstract"] == hits[0].abstract and not result["hits"][0]["grounding"]
    assert "retrieval_id" not in result and "item_id" not in result["hits"][0]
    assert [c["reason"] for c in list(store.records.values())[-1]["candidates"]] == ["truncated", "type_filter"]
    short_meta = {k: v for k, v in hits[0].metadata.items() if k != "grounding"}
    hits[:] = [replace(hits[0], uri=f"{hits[0].uri}-{i}", abstract=f"Short {i}", metadata=dict(short_meta)) for i in range(4)]
    service._cfg.mcp_max_response_chars = 10_000
    base_search = search(top_k=4)
    assert len(base_search["hits"]) == 4
    service._cfg.mcp_max_response_chars = len(json.dumps(base_search, ensure_ascii=False))
    bounded_search = search(top_k=4, include_feedback_ids=True)
    assert len(bounded_search["hits"]) >= 1 and len(json.dumps(bounded_search, ensure_ascii=False)) <= service._cfg.mcp_max_response_chars
    assert store.manifest(bounded_search)["truncated"] is True
    with monkeypatch.context() as mp:
        mp.setattr(store, "save_manifest", Mock(side_effect=RuntimeError("db down")))
        assert search(top_k=4, include_feedback_ids=True) == base_search


@pytest.mark.parametrize("content, expect_ids", [("Export instructions " * 20, True), ("tiny", False)])
def test_mcp_read_feedback_id_budget(recall, monkeypatch, content, expect_ids):
    service, params, store, node, _ = recall
    node.metadata["structured_fields"]["units"][0]["content"] = content
    read_args = dict(uri="ogmemory://memories/tool_evidence/export", unit_key="first", request_context=params["_ctx"])
    service._cfg.mcp_max_response_chars = 10_000
    base = read_memory(service, **read_args)
    before = len(store.records)
    service._cfg.mcp_max_response_chars = len(json.dumps(base, ensure_ascii=False))
    bounded = read_memory(service, **read_args, include_feedback_ids=True)
    assert len(json.dumps(bounded, ensure_ascii=False)) <= service._cfg.mcp_max_response_chars
    assert len(store.records) == before + 1 and ("retrieval_id" in bounded) is expect_ids
    if expect_ids:
        manifest = store.manifest(bounded)
        assert manifest["truncated"] is True and manifest["items"][0]["body_chars"] == len(bounded["content"]) > 0
        service._cfg.mcp_max_response_chars = len(json.dumps(base, ensure_ascii=False)) - 50
        over_cap = read_memory(service, **read_args, include_feedback_ids=True)
        assert "retrieval_id" in over_cap and len(json.dumps(over_cap, ensure_ascii=False)) <= service._cfg.mcp_max_response_chars
        service._cfg.mcp_max_response_chars = len(json.dumps(base, ensure_ascii=False))
        with monkeypatch.context() as mp:
            mp.setattr(store, "save_manifest", Mock(side_effect=RuntimeError("db down")))
            assert read_memory(service, **read_args, include_feedback_ids=True) == base
    else:
        assert bounded["content"] == base["content"]
    before_over = len(store.records)
    service._cfg.mcp_max_response_chars = 10
    over_baseline = read_memory(service, **read_args, include_feedback_ids=True)
    assert len(store.records) == before_over + 1 and "retrieval_id" not in over_baseline and "item_id" not in over_baseline


def test_failed_search_preserves_error_and_records_no_query_or_body(recall):
    service, params, store, _, _ = recall
    service.get_read_api = lambda: SimpleNamespace(search_memory=Mock(side_effect=TimeoutError("private exception")))
    with pytest.raises(TimeoutError):
        query_memory(service, query=params["query"], request_context=params["_ctx"])
    manifest = store.only()
    assert manifest["empty"] and manifest["partial"] and manifest["failures"] == ["timeout"] and "private" not in json.dumps(manifest)


def test_mcp_graph_denial_without_debug(recall):
    service, _, store, *_ = recall
    fs, _, (_, b, _) = _attach_graph_pipeline(service)
    fs.before_read = lambda uri, _: (_ for _ in ()).throw(PermissionError()) if uri == b else None
    result = query_memory(service, query="fact", request_context=GRAPH_CTX, include_feedback_ids=True)
    manifest = store.manifest(result)
    _assert_anonymous_denial(manifest, count=0)
    assert manifest["items"][0]["item_id"] == result["hits"][0]["item_id"]


def test_mcp_denial_retains_only_anonymous_count(recall):
    service, params, store, _, _ = recall
    service._get_context_fs = lambda: SimpleNamespace(read_node=Mock(side_effect=PermissionError("private exception")))
    with pytest.raises(MCPVisibilityError):
        read_memory(service, uri="ogmemory://memories/tool_evidence/unavailable", unit_key="secret", request_context=params["_ctx"])
    manifest = store.only()
    assert manifest["denied_count"] == 1 and manifest["items"] == []
    assert "unavailable" not in json.dumps(manifest) and "secret" not in json.dumps(manifest)


def test_prefetch_reference_does_not_cross_users_with_identical_session_ids(recall):
    service, params, store, _, hits = recall
    del hits[1:]
    assert service.prefetch(params)["prefetched"] == 1
    assert "source_retrieval_id" not in store.manifest(service.compose({**params, "_ctx": replace(params["_ctx"], user_id="other")}))["items"][0]


def test_compose_partial_passages_and_unknown_generation_never_learn(recall):
    service, params, store, node, hits = recall
    del hits[1:]
    node.metadata["structured_fields"]["units"][0]["content"] = "export text " * 2000
    service._get_shared_embedder = lambda: None
    manifest = store.manifest(service.compose({**params, "tokenBudget": 55300}))
    item, = manifest["items"]
    assert manifest["truncated"] and item["render_type"] == "passages" and item["exposure"] == "partial"
    assert item["ranges"] == [[0, item["body_chars"]]] and store.event is None
    node.metadata.pop("created_at")
    manifest = store.manifest(service.compose(params))
    item, = manifest["items"]
    assert not manifest["truncated"] and item["render_type"] == "full_content" and item["exposure"] == "unknown" and store.event is None
    dropped = store.manifest(service.compose({**params, "tokenBudget": 55001}))
    assert dropped["truncated"] and not dropped["items"]
    node.category = hits[0].category = "skill"
    node.overview, node.content, node.metadata, hits[0].metadata = "Short overview", "x" * 70000, {}, {}
    byte_clipped = store.manifest(service.compose(params))
    assert byte_clipped["truncated"] and byte_clipped["items"][0]["render_type"] == "overview"
    probe_item = {"uri": node.uri, "abstract": "A", "content": "word " * 50,
                  "_feedback_source": hits[0], "_evidence_diagnostic": {"uri": node.uri, "reason": "ready"}}
    select_evidence([probe_item], "word", 40)
    frags = []
    select_evidence([probe_item], "word", 2000, fragments=frags)
    assert probe_item["_evidence_diagnostic"]["output_truncated"] is False and frags[0].output_truncated is False


def test_latency_report_uses_paired_deltas_and_checks_each_manifest():
    import sqlite3
    from benchmarks.trace_feedback.latency import count_unbound_manifests, summarize, verify_counts

    rows = [
        {False: {"total_ms": 10}, True: {"total_ms": 11, "save_ms": 0.1}},
        {False: {"total_ms": 1}, True: {"total_ms": 6, "save_ms": 0.5}},
    ]
    report = summarize(rows)
    assert report["paired_delta_ms"]["p95"] == 5
    assert report["on_ms"]["p95"] - report["off_ms"]["p95"] == 1
    verify_counts("compose", 4, 3)
    for counts in ((3, 3), (4, 2)):
        with pytest.raises(ValueError):
            verify_counts("compose", *counts)

    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE feedback_log (account_id TEXT, kind TEXT, run_id TEXT)")
        conn.executemany(
            "INSERT INTO feedback_log VALUES (?, ?, ?)",
            [("a", "manifest", None), ("a", "manifest", ""), ("a", "manifest", "run-1"),
             ("a", "assessment", None), ("other", "manifest", None)],
        )
        cur = conn.cursor()
        adapter = SimpleNamespace(execute=lambda sql, args=(): cur.execute(sql.replace("%s", "?"), args), fetchone=cur.fetchone)
        assert count_unbound_manifests(adapter, "a") == 2
