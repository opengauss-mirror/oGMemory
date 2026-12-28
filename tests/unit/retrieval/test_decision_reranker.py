from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.errors import OperationDeadlineExceededError
from core.models import SearchMemoryResult
from providers.decision import DecisionConfig, DecisionError, JevDecisionClient
from providers.token_tracker import UsagePersistenceError
from providers.unified_config import OgMemConfig
from retrieval.decision_capacity import fits
from retrieval.decision_reranker import rerank_evidence
from retrieval.evidence_selector import FATAL_READ_ERRORS
from server.memory_service import MemoryService


def items():
    return [
        {
            "uri": "ctx://a/one",
            "category": "entity",
            "content": "one",
            "score": 0.9,
            "metadata": {"unit_key": "one"},
        },
        {"uri": "ctx://a/code", "category": "code", "content": "code", "score": 0.99},
        {"uri": "ctx://a/two", "category": "event", "content": "two", "score": 0.7},
    ]


def client(scores):
    obj = Mock()
    obj.evaluate.return_value = SimpleNamespace(
        answers={f"candidate_{i}": p for i, p in enumerate(scores)}
    )
    return obj


def test_rerank_reports_probabilities_by_original_position_not_rank_or_uri():
    original = items()
    original[2].update(uri=original[0]["uri"], metadata={"unit_key": "two"})
    obj, requests = capacity_client([0.2, 0.8])
    scores = {99: 0.7}

    ranked, stats = rerank_evidence("query", original, obj, scores_by_input_index=scores)

    assert ranked == [original[2], original[1], original[0]]
    assert scores == {0: 0.2, 2: 0.8}
    assert len(requests) == 1
    assert set(stats) == {"candidate_count", "fallback", "request_count", "seconds"}
    assert [item["score"] for item in original] == [0.9, 0.99, 0.7]


@pytest.mark.parametrize(
    "probabilities, expected",
    [([0.8], {}), ([0.9, float("nan")], {}), ([0.4, 0.4], {0: 0.4, 2: 0.4})],
)
def test_generic_score_output_requires_complete_valid_answers(probabilities, expected):
    original = items()
    scores = {0: 0.9}
    ranked, stats = rerank_evidence("q", original, client(probabilities), scores_by_input_index=scores)
    assert ranked == original
    assert scores == expected
    assert stats["fallback"] == (not expected)


def test_skipped_rerank_clears_previous_scores_without_calling_model():
    obj = client([])
    scores = {0: 0.9}
    rerank_evidence("q", items()[:1], obj, scores_by_input_index=scores)
    assert not scores
    obj.evaluate.assert_not_called()


def test_rerank_only_changes_ordinary_order_not_scores_or_code():
    original = items()
    obj = client([0.2, 0.8])
    ranked, stats = rerank_evidence("query", original, obj)
    assert ranked == [original[2], original[1], original[0]]
    assert ranked[0] is original[2] and original[0]["score"] == 0.9
    assert stats["fallback"] is False and stats["candidate_count"] == 2
    state, questions = obj.evaluate.call_args.args
    assert len(questions) == 2 and all(q["type"] == "noul" for q in questions.values())
    assert "code" not in str(state)


@pytest.mark.parametrize("scores", [[0.5, 0.5], [float("nan"), 0.5], [0.8]])
def test_stable_ties_and_bad_scores_preserve_native_order(scores):
    original = items()
    ranked, stats = rerank_evidence("query", original, client(scores))
    assert ranked == original
    assert stats["fallback"] is (scores != [0.5, 0.5])


def test_error_preserves_native_order_without_exposing_exception():
    obj = Mock()
    error = DecisionError("secret source")
    error.status_code = 400
    obj.evaluate.side_effect = error
    original = items()
    ranked, stats = rerank_evidence("query", original, obj)
    assert ranked == original and stats["fallback"] is True
    assert "secret" not in str(stats) and stats["status_code"] == 400


def test_empty_and_code_only_have_no_model_calls():
    obj = Mock()
    for original in ([], [items()[1]]):
        ranked, stats = rerank_evidence("q", original, obj)
        assert ranked == original
    obj.evaluate.assert_not_called()


def test_configured_model_is_shared_and_eager_can_rerank():
    cfg = OgMemConfig(
        decision=DecisionConfig(base_url="http://localhost:1", model="multilingual"),
        extraction_mode="eager",
        retrieval_decision_rerank_enabled=True,
    )
    svc = MemoryService(cfg)
    assert svc.get_decision_client() is svc.get_decision_client()
    svc._decision_client = client([0.2, 0.8])
    ranked, stats = svc._rerank_decision_evidence("q", items())
    assert ranked[0]["uri"] == "ctx://a/two"


def test_unconfigured_decision_does_not_construct_client():
    svc = MemoryService(OgMemConfig())
    assert svc.get_decision_client() is None
    original = items()
    ranked, stats = svc._rerank_decision_evidence("q", original)
    assert ranked is original and stats is None


def test_compose_scores_only_successfully_hydrated_acl_checked_memories():
    from core.models import RequestContext
    from session.models import SessionWindowState

    cfg = OgMemConfig(
        decision=DecisionConfig(base_url="http://localhost:1", model="multilingual"),
        retrieval_decision_rerank_enabled=True,
    )
    svc = MemoryService(cfg)
    svc._get_context_fs = Mock(return_value=None)
    svc._read_profile = Mock(return_value="")
    svc._collect_archives = Mock(return_value=([], []))
    svc._get_session_state = Mock(return_value=SessionWindowState())
    original = [i for i in items() if i["category"] != "code"]
    denied = {"uri": "ctx://a/denied", "category": "entity", "abstract": "SECRET", "score": 0.8}
    svc._search_working_set = Mock(return_value=(original + [denied], [], {}))

    def read(uri, ctx, **kwargs):
        if uri == denied["uri"]:
            raise PermissionError("denied")
        return SimpleNamespace(
            abstract="hydrated", overview="", content_excerpt=uri, category="entity", metadata={}
        )

    reader = Mock()
    reader.read_memory.side_effect = read
    def read_many(requests, ctx):
        results = {}
        for uri, unit_key in requests:
            try:
                results[uri, unit_key] = reader.read_memory(uri, ctx)
            except Exception as exc:
                results[uri, unit_key] = exc
        return results
    reader.read_memories.side_effect = read_many
    svc.get_read_api = Mock(return_value=reader)
    svc._decision_client = client([0.2, 0.8])
    ctx = RequestContext("a", "u", "agent", "session", "trace")
    result = svc.compose(
        {"query": "Which memory?", "sessionId": "session", "_ctx": ctx, "messages": []}
    )
    state, _ = svc._decision_client.evaluate.call_args.args
    assert "SECRET" not in str(state) and "denied" not in str(state)
    assert result["stats"]["decision_rerank"]["candidate_count"] == 2
    assert reader.read_memory.call_count == 3


def test_expired_deadline_never_starts_rerank():
    from core.errors import OperationDeadlineExceededError
    from core.operation_deadline import _deadline

    obj = Mock()
    token = _deadline.set(0)
    try:
        with pytest.raises(OperationDeadlineExceededError):
            rerank_evidence("query", items(), obj)
    finally:
        _deadline.reset(token)
    obj.evaluate.assert_not_called()


def test_configured_model_does_not_enable_rerank_by_itself():
    svc = MemoryService(
        OgMemConfig(decision=DecisionConfig(base_url="http://localhost:1", model="test"))
    )
    svc.get_decision_client = Mock(side_effect=AssertionError("disabled rerank constructed client"))
    original = items()
    ranked, stats = svc._rerank_decision_evidence("q", original)
    assert ranked is original and stats is None


def test_rerank_requires_model():
    with pytest.raises(ValueError, match="decision"):
        OgMemConfig(retrieval_decision_rerank_enabled=True)


@pytest.mark.parametrize("enabled", [False, True])
def test_rerank_yaml_switch(tmp_path, enabled):
    import json

    path = tmp_path / "ogmem.yaml"
    path.write_text(
        json.dumps(
            {
                "decision": {"base_url": "http://localhost:1", "model": "test"},
                "retrieval": {"decision_rerank_enabled": enabled},
            }
        )
    )
    assert OgMemConfig.load(str(path)).retrieval_decision_rerank_enabled is enabled


def test_complete_reference_template_loads():
    from pathlib import Path

    import yaml

    path = Path(__file__).resolve().parents[3] / "config/ogmem.reference.yaml"
    raw = yaml.safe_load(path.read_text())
    assert raw["retrieval"]["decision_rerank_enabled"] is False
    assert "decision_rerank_enabled" not in raw["features"]
    config = OgMemConfig.load(str(path))
    assert config.retrieval_decision_rerank_enabled is False
    assert config.decision is None


def test_usage_persistence_failure_is_not_provider_fallback():
    from providers.decision import JevDecisionClient
    from providers.token_tracker import UsagePersistenceError

    obj = JevDecisionClient(
        DecisionConfig(base_url="http://example.invalid", model="test"),
        transport=Mock(
            return_value={
                "answers": {
                    "candidate_0": {"type": "noul", "noul": 0.5},
                    "candidate_1": {"type": "noul", "noul": 0.5},
                },
                "usage": {"input_tokens": 10, "output_tokens": 2},
            }
        ),
    )
    store = Mock()
    store.record.side_effect = RuntimeError("synthetic ledger failure")
    obj.token_tracker.set_usage_store(store)
    with pytest.raises(UsagePersistenceError):
        rerank_evidence("q", items(), obj)
    store.record.assert_called_once()


def capacity_client(scores, *, model="jev-1.14.0", fail_at=None, **config):
    requests = []

    def send(payload):
        requests.append(payload)
        if len(requests) == fail_at:
            raise ValueError("bad response")
        answers = {}
        for key, question in payload["questions"].items():
            score = scores(question) if callable(scores) else scores[int(key.split("_")[1])]
            answers[key] = {"type": "noul", "noul": score}
        return {"answers": answers}

    return (
        JevDecisionClient(
            DecisionConfig("http://example.invalid", model, **config), transport=send
        ),
        requests,
    )


@pytest.mark.parametrize("model", ["jev-1.14.0", "typesafe-ai/jev-1.14.0"])
@pytest.mark.parametrize(
    "scores,expected",
    [
        ([0.05, 0.35, 0.66, 0.35, 0.1], [2, 1, 3]),
        ([0.1, 0.2, 0.3, 0.1], [2, 1, 0]),
        ([0.1, 0.2], [1, 0]),
        ([0.90, 0.80, 0.70, 0.35, 0.349], [0, 1, 2, 3]),
    ],
)
def test_capacity_stable_ranking_threshold_and_floor(model, scores, expected):
    ordinary = [{"content": str(i), "score": 1 - i / 10} for i in range(len(scores))]
    unscored = [
        {"category": "code", "content": "code"},
        {"metadata": {"scene_expanded": True}, "content": "scene"},
        {"metadata": {"retrieval_origin": "graph_neighbor"}, "content": "graph"},
        {"content": "  "},
        {"category": "skill", "content": "skill without type"},
        {"context_type": "RESOURCE", "content": "resource"},
        {"metadata": {"context_type": " SKILL "}, "content": "legacy skill"},
    ]
    original = ordinary[:1] + unscored + ordinary[1:]
    obj, requests = capacity_client(scores, model=model)
    ranked, stats = rerank_evidence("query", original, obj)
    selected = [ordinary[i] for i in expected]
    assert ranked == selected[:1] + unscored + selected[1:]
    assert stats["candidate_count"] == len(scores) and not stats["fallback"]
    assert len(requests) == 1 and len(requests[0]["questions"]) == len(scores)
    assert requests[0]["state"] == {"query": "query"} and ordinary[0]["score"] == 1


@pytest.mark.parametrize(
    "value,expected",
    [
        (["Caroline", "  Sam \n Lee ", "", 123, None], "Caroline, Sam Lee"),
        (["2023-05-07", "2023-05-08"], "2023-05-07, 2023-05-08"),
        (("second", "first"), "second, first"),
        ({"second", "first", 123}, "first, second"),
        (["  ", ""], None),
        (["x" * 255, "tail"], "x" * 255 + ","),
        ("  today\n tomorrow  ", "today tomorrow"),
        ("A\t" + "B" * 300, "A " + "B" * 254),
    ],
)
@pytest.mark.parametrize("body", ["x" * 8192, "H" + "x" * 8191 + "T", "H" + "\u4e2d" * 2731 + "T"])
def test_capacity_body_bytes_and_head_tail(body, value, expected):
    obj, requests = capacity_client([0.5, 0.5])
    original = [
        dict(content=body, abstract="Title", metadata=dict(when=value, who=value)),
        {"content": "ok", "abstract": None, "metadata": {"when": " ", "who": None}},
    ]
    ranked, stats = rerank_evidence("q", original, obj)
    fields = [q["instructions"] for q in requests[0]["questions"].values()]
    authorized = {} if expected is None else dict(when=expected, who=expected)
    assert fields[0] == dict(title="Title", content=fields[0]["content"], **authorized)
    assert fields[1] == {"title": "", "content": "ok"}
    sent = fields[0]["content"]
    assert not stats["fallback"] and len(ranked) == 2
    assert len(sent.encode()) <= 8192
    if len(body.encode()) <= 8192:
        assert sent == body
    else:
        assert sent.startswith("H") and sent.endswith("T") and "\n...\n" in sent


def test_capacity_floor_requires_both_ends_and_can_clip_short_body():
    from providers.decision.client import encode_request

    original = [{"content": "H" + "x" * 100 + "T"}, {"content": "ok"}]
    probe, requests = capacity_client([0.5, 0.5])
    rerank_evidence("q", original, probe)
    payload = requests[0]
    payload["questions"] = {"candidate_0": payload["questions"]["candidate_0"]}
    payload["questions"]["candidate_0"]["instructions"]["content"] = "H\n...\n"
    ceiling = len(encode_request(payload))
    for extra in (0, 10):
        obj, sent = capacity_client([0.5, 0.5], max_request_bytes=ceiling + extra)
        ranked, stats = rerank_evidence("q", original, obj)
        if not extra:
            assert ranked is original and stats["fallback"] and sent == []
            assert stats["error_type"] == "CapacityExceededError"
        else:
            assert not stats["fallback"] and len(sent) == 2
            body = sent[0]["questions"]["candidate_0"]["instructions"]["content"]
            assert body.startswith("H") and body.endswith("T") and len(body) < 102


@pytest.fixture
def compose_case():
    from core.models import RequestContext, RetrievedBlock
    from session.models import SessionWindowState

    def make(
        *, model="jev-1.14.0", scores=(0.1, 0.6, 0.7, 0.8), mode=None, enabled=True, **options
    ):
        options |= {
            "graph": {
                "graph_backend": "sql",
                "storage_backend": "sql",
                "sql_connection_string": "host=storage dbname=test",
            },
            "vector_free": {"retrieval_mode": "vector_free", "storage_backend": "agfs"},
            "lexical": {"retrieval_hybrid_enabled": True, "retrieval_semantic_weight": 0},
        }.get(mode, {})
        options.update(retrieval_decision_rerank_enabled=enabled, prefetch_enabled=True)
        config = DecisionConfig("http://example.invalid", model)
        svc = MemoryService(OgMemConfig(decision=config, **options))
        if mode == "graph":
            # SQL compose acquires its session lock independently of the mocked ContextFS.
            svc._session_mutation_lock = Mock(return_value=nullcontext())
        svc._get_context_fs = Mock(return_value=None)
        svc._read_profile = Mock(return_value="")
        svc._collect_archives = Mock(return_value=([], []))
        svc._get_session_state = Mock(return_value=SessionWindowState())
        ctx = RequestContext("a", "u", "agent", "session", "trace")
        blocks = [
            RetrievedBlock(
                category="entity",
                score=0.9,
                uri=f"ctx://a/resources/{i}",
                abstract=f"Title {i}",
                content_excerpt=f"Full body {i}",
            )
            for i in range(4)
        ]
        api = Mock(prepare_query_vector=Mock(return_value=[] if mode == "empty" else [1.0]))
        api.append_graph_supplement.side_effect = lambda working, *args: working

        def search(hits):
            api.search_memory.side_effect = lambda **kw: SearchMemoryResult(
                hits=[] if kw.get("categories") == ["session_summary"] else hits
            )

        def prefetch(hits, main=None):
            search(hits)
            assert svc.prefetch(params)["prefetched"] == len(hits)
            search(blocks[:3] if main is None else main)

        search(blocks)
        api.read_memory.side_effect = lambda uri, ctx, **kw: next(b for b in blocks if b.uri == uri)

        def read_many(requests, ctx):
            results = {}
            for uri, key in requests:
                try:
                    results[uri, key] = api.read_memory(uri, ctx, unit_key=key)
                except Exception as exc:
                    results[uri, key] = exc
            return results

        api.read_memories.side_effect = read_many
        svc.get_read_api = Mock(return_value=api)
        svc._decision_client, requests = capacity_client(
            scores, model=model, fail_at=1 if mode == "failure" else None
        )
        params = {"query": "Find details", "sessionId": "session", "_ctx": ctx, "messages": []}
        return SimpleNamespace(
            svc=svc, api=api, blocks=blocks, requests=requests, params=params, prefetch=prefetch
        )

    return make


def test_compose_acl_sends_exact_authorized_candidate_set(compose_case):
    case = compose_case()
    case.blocks[0].metadata = {"when": "now", "who": "Alice"}
    case.blocks[1].metadata = {"when": "deleted time", "who": "deleted person"}
    read = case.api.read_memory.side_effect

    def authorized(uri, ctx, **kw):
        if uri == case.blocks[3].uri:
            raise PermissionError("not visible")
        block = read(uri, ctx, **kw)
        return replace(block, metadata={}) if uri == case.blocks[1].uri else block

    case.api.read_memory.side_effect = authorized
    result = case.svc.compose(case.params)
    assert result["stats"]["decision_rerank"]["candidate_count"] == 3
    assert len(case.requests) == 1
    fields = [q["instructions"] for q in case.requests[0]["questions"].values()]
    assert {f["content"] for f in fields} == {"Full body 0", "Full body 1", "Full body 2"}
    assert fields[0]["when"] == "now" and fields[0]["who"] == "Alice"
    assert "when" not in fields[1] and "who" not in fields[1]
    calls = case.api.search_memory.call_args_list
    main = next(c.kwargs for c in calls if c.kwargs.get("categories") != ["session_summary"])
    assert main["top_k"] == 15
    assert any(c.kwargs.get("top_k") == 1 for c in calls)


@pytest.mark.parametrize("mode", ["graph", "vector_free", "lexical"])
@pytest.mark.parametrize("model", ["jev-1.14.0", "multilingual"])
def test_compose_skips_inapplicable_capacity_models_only(compose_case, mode, model):
    case = compose_case(model=model, mode=mode)
    if model == "jev-1.14.0":
        case.svc.get_decision_client = Mock(side_effect=AssertionError("must skip construction"))
    result = case.svc.compose(case.params)
    assert len(case.requests) == (0 if model == "jev-1.14.0" else 1)
    assert ("decision_rerank" in result["stats"]) == (model != "jev-1.14.0")


@pytest.mark.parametrize(
    "scenario", ["empty_search", "prepare_double_sanitize", "vector_ok_search_fail"]
)
@pytest.mark.parametrize("model", ["jev-1.14.0", "multilingual"])
def test_prefetched_bodies_survive_vector_and_search_failures(compose_case, model, scenario):
    from core.models import RetrievalConfig
    from service.api import ReadAPI

    case = compose_case(
        model=model, scores=[0.8] * 4, retrieval_max_top_k=10, skill_sedimentation_enabled=False
    )
    api = case.api
    pipeline = Mock(run=Mock(return_value=SearchMemoryResult(hits=case.blocks)))
    read_api = ReadAPI(pipeline, config=RetrievalConfig(max_top_k=10))
    api.search_memory.side_effect = read_api.search_memory
    assert case.svc.prefetch(case.params)["prefetched"] == 4
    query = "Find details"
    api.prepare_query_vector.return_value = [1.0] if scenario == "vector_ok_search_fail" else []
    if scenario == "prepare_double_sanitize":
        query = '<in-app-browser-context source="ambient-ui-state">x</in-app-browser-context>'
        case.params["query"] = "[Fri 2026-03-27 06:16 UTC] " + query
        api.prepare_query_vector.side_effect = ReadAPI(pipeline).prepare_query_vector
    factory = case.svc.get_decision_client = Mock(return_value=case.svc._decision_client)
    store = Mock()
    case.svc._decision_client.token_tracker.set_usage_store(store)
    result = case.svc.compose(case.params)
    assert all(f"Full body {i}" in result["retrievedEvidence"] for i in range(4))
    assert "decision_query_vector_available" not in result["stats"]
    expected_top_k = [5] if scenario == "prepare_double_sanitize" else [1, 5, 15]
    assert sorted(c.kwargs["top_k"] for c in api.search_memory.call_args_list) == expected_top_k
    api.prepare_query_vector.assert_called_once_with(query, fatal_errors=FATAL_READ_ERRORS)
    if model == "jev-1.14.0" and scenario != "vector_ok_search_fail":
        factory.assert_not_called()
        assert case.requests == [] and "decision_rerank" not in result["stats"]
        store.record.assert_not_called()
    else:
        factory.assert_called_once()
        assert len(case.requests) == 1
        assert result["stats"]["decision_rerank"]["candidate_count"] == 4
        assert not result["stats"]["decision_rerank"]["fallback"]
        store.record.assert_called_once()


@pytest.mark.parametrize(
    "keys,accepted",
    [
        (("", "K1"), ("K1",)),
        (("", "K1", "K2"), ("K1", "K2")),
        (("", "K1"), ("", "K1")),
        (("", "K1"), ()),
    ],
)
def test_compose_consumes_delivered_topic_identities(compose_case, keys, accepted):
    case = compose_case(scores=[0.9] * 3 + [0.8 if key in accepted else 0.01 for key in keys])
    shared = case.blocks[3]
    topics = [replace(shared, metadata={"unit_key": key} if key else {}) for key in keys]
    case.prefetch(topics)

    authorized = {block.uri: block for block in case.blocks}
    case.api.read_memory.side_effect = lambda uri, ctx, **kw: (
        replace(shared, content_excerpt="Topic " + (kw.get("unit_key") or "whole"))
        if uri == shared.uri
        else authorized[uri]
    )
    result = case.svc.compose(case.params)
    topic = case.svc.get_session_manager().get_topic_buffer("session")
    for key in keys:
        assert ("Topic " + (key or "whole") in result["retrievedEvidence"]) == (key in accepted)
        assert topic.was_injected(shared.uri, {"unit_key": key}) == (key in accepted)
    assert [h.metadata.get("unit_key", "") for h in topic.get_pending_injection() or []] == [
        key for key in keys if key not in accepted
    ]
    if len(accepted) == 1:
        assert result["stats"]["evidence_delivery"]["delivered_uris"].count(shared.uri) == 1
    case.svc._decision_client, _ = capacity_client([0.9] * 6)
    case.svc.compose(case.params)
    assert topic.get_pending_injection() is None


@pytest.mark.parametrize("stored_scene", [False, None, "missing"])
@pytest.mark.parametrize("enabled", [False, True])
def test_prefetched_scenes_stay_unscored(compose_case, stored_scene, enabled):
    case = compose_case(enabled=enabled)
    case.blocks[3].metadata = {"scene_expanded": True, "retrieval_origin": "graph_neighbor"}
    case.prefetch([case.blocks[3]])
    topic = case.svc.get_session_manager().get_topic_buffer("session")
    assert topic.get_pending_injection()[0].metadata == {
        "source": "prefetch",
        "scene_expanded": True,
    }
    case.blocks[3].metadata = {} if stored_scene == "missing" else {"scene_expanded": stored_scene}
    result = case.svc.compose(case.params)
    assert "Full body 3" in result["retrievedEvidence"]
    assert topic.get_pending_injection() is None
    if enabled:
        assert result["stats"]["decision_rerank"]["candidate_count"] == 3
        assert len(case.requests) == 1
        fields = [q["instructions"]["content"] for q in case.requests[0]["questions"].values()]
        assert fields == ["Full body 0", "Full body 1", "Full body 2"]
    else:
        assert not case.requests


@pytest.mark.parametrize(
    "field", ["query", "content", "abstract", "when", "who", "when_list", "who_list", "capacity"]
)
def test_all_candidate_encodings_are_checked_before_first_batch(field):
    original = [{"content": "x" * 8100} for _ in range(5)]
    query = "\ud800" if field == "query" else "q"
    if field in {"when", "who", "when_list", "who_list"}:
        value = ["Caroline", "x" * 300, "\ud800"] if field.endswith("_list") else "\ud800"
        original[-1]["metadata"] = {field.removesuffix("_list"): value}
    elif field == "capacity":
        original[-1]["abstract"] = "large title" * 4000
    elif field != "query":
        original[-1][field] = "\ud800"
    obj, requests = capacity_client([0.5] * 5)
    ranked, stats = rerank_evidence(query, original, obj)
    assert ranked is original and requests == []
    assert stats["fallback"] and stats["error_type"] == (
        "CapacityExceededError" if field == "capacity" else "invalid_input_encoding"
    )


@pytest.mark.parametrize("fail_later", [False, True])
def test_batches_fit_and_late_failure_restores_entire_input(fail_later):
    original = [{"content": str(i) + "x" * 8191} for i in range(7)]
    probabilities = [0.4, 0.9, 0.6, 0.8, 0.5, 0.7, 0.3]
    obj, requests = capacity_client(probabilities, fail_at=2 if fail_later else None)
    scores = {0: 1.0}
    ranked, stats = rerank_evidence("q", original, obj, scores_by_input_index=scores)
    assert scores == ({} if fail_later else dict(enumerate(probabilities)))
    assert len(requests) == (2 if fail_later else 3)
    assert all(fits(obj.config, r["state"], r["questions"]) for r in requests)
    keys = [key for r in requests for key in r["questions"]]
    assert len(keys) == len(set(keys))
    assert stats["fallback"] == fail_later
    assert ranked is original if fail_later else ranked == [original[i] for i in (1, 3, 5, 2, 4, 0)]


@pytest.mark.parametrize("failure", ["transport", "deadline", "ledger"])
def test_capacity_single_request_failure_and_fatal_errors(failure):
    from core.operation_deadline import _deadline, operation_deadline
    from providers.token_tracker import UsagePersistenceError

    def disconnect(payload):
        if failure == "deadline":
            _deadline.set(0)
        raise TimeoutError("connection lost")

    transport = Mock(side_effect=disconnect)
    obj = JevDecisionClient(
        DecisionConfig("http://example.invalid", "jev-1.14.0"), transport=transport
    )
    store = Mock(record=Mock(side_effect=RuntimeError("ledger unavailable")))
    if failure == "ledger":
        obj.token_tracker.set_usage_store(store)
    expected = {"deadline": OperationDeadlineExceededError, "ledger": UsagePersistenceError}
    original = items()
    scores = {0: 0.9}
    with operation_deadline(None):
        with pytest.raises(expected[failure]) if failure in expected else nullcontext():
            ranked, stats = rerank_evidence("q", original, obj, scores_by_input_index=scores)
            assert ranked is original and stats["fallback"]
    assert not scores
    transport.assert_called_once()
    if failure == "ledger":
        store.record.assert_called_once()


@pytest.mark.parametrize("model", ["typesafe-ai/jev", "multilingual", "test", "jev-1.14.0"])
def test_generic_models_keep_protocol_and_candidates(model):
    original = [
        {"content": ""},
        {"content": "body", "context_type": "RESOURCE", "metadata": {"scene_expanded": True}},
        {"content": "skill", "category": "skill", "context_type": "SKILL"},
        {"content": "graph", "metadata": {"retrieval_origin": "graph_neighbor"}},
        {"content": "fourth", "context_type": "MEMORY", "metadata": {"context_type": "SKILL"}},
    ]
    obj, requests = capacity_client([0.1] * len(original), model=model)
    ranked, stats = rerank_evidence("q", original, obj)
    assert ranked == original and not stats["fallback"]
    if model == "jev-1.14.0":
        assert requests == [] and stats["candidate_count"] == 1
        return
    assert len(requests) == 1
    candidate = requests[0]["state"]["candidates"]["candidate_0"]
    assert candidate == dict(abstract="", overview="", content="")
    assert isinstance(requests[0]["questions"]["candidate_0"]["instructions"], str)


def test_compose_keeps_newer_prefetch_batch_when_consuming_old_snapshot(compose_case):
    case = compose_case(scores=[0.8] * 4)
    case.prefetch([case.blocks[3]])

    def send(payload):
        case.requests.append(payload)
        case.api.search_memory.side_effect = lambda **kw: SearchMemoryResult(hits=case.blocks[:1])
        assert case.svc.prefetch(case.params)["prefetched"] == 1
        return {"answers": {key: {"type": "noul", "noul": 0.8} for key in payload["questions"]}}

    case.svc._decision_client = JevDecisionClient(case.svc._cfg.decision, transport=send)
    result = case.svc.compose(case.params)
    assert len(case.requests) == 1 and "Full body 3" in result["retrievedEvidence"]
    topic = case.svc.get_session_manager().get_topic_buffer("session")
    assert [hit.uri for hit in topic.get_pending_injection() or []] == [case.blocks[0].uri]
    assert topic.was_injected(case.blocks[3].uri) and not topic.was_injected(case.blocks[0].uri)


@pytest.mark.parametrize("kind", ["skill", "pattern", "tool", "failure", "node", "total"])
def test_compose_preserves_native_skill_rendering_and_byte_admission(compose_case, kind):
    skill = kind not in {"node", "total"}

    def score(question):
        return 0.1 if question["instructions"]["content"] == "Full body 0" else 0.8

    case = compose_case(
        scores=score if skill else [0.8] * 5, mode="failure" if kind == "failure" else None
    )
    if skill:
        case.blocks[0].category = "skill" if kind == "failure" else kind
        case.blocks[0].context_type = "SKILL"
        case.blocks[0].overview = "Skill short overview"
        case.blocks[0].metadata = {"context_type": "MEMORY"}
    elif kind == "node":
        case.blocks[3].content_excerpt = "N" * 65537
    else:
        case.blocks.append(replace(case.blocks[0], uri="ctx://a/resources/4"))
        for block in case.blocks:
            block.content_excerpt = "T" * 65536
    result = case.svc.compose(case.params)
    assert case.requests and result["stats"]["decision_rerank"]["fallback"] is (kind == "failure")
    if skill:
        assert len(case.requests) == 1
        delivered = "Skill short overview" if kind in {"skill", "failure"} else "Full body 0"
        assert delivered in result["retrievedEvidence"]
        assert result["stats"]["decision_rerank"]["candidate_count"] == 3
        assert [q["instructions"]["content"] for q in case.requests[0]["questions"].values()] == [
            f"Full body {i}" for i in (1, 2, 3)
        ]
        if kind in {"skill", "failure"}:
            assert "Full body 0" not in result["retrievedEvidence"]
    else:
        cleared, reason, count, admitted = (
            (3, "node_byte_limit", 3, 33) if kind == "node" else (4, "total_byte_limit", 4, 262144)
        )
        assert result["stats"]["decision_rerank"]["candidate_count"] == count
        delivery = result["stats"]["evidence_delivery"]
        assert delivery["sources"][cleared]["reason"] == reason
        assert delivery["sources"][cleared]["selected_ranges"] == []
        assert delivery["admitted_content_bytes"] == admitted
        assert sum(len(r["questions"]) for r in case.requests) == count
    case.svc._cfg.retrieval_decision_rerank_enabled = False
    sent = len(case.requests)
    assert case.api.read_memory.call_count == len(case.blocks)
    native = case.svc.compose(case.params)
    assert case.api.read_memory.call_count == 2 * len(case.blocks)
    assert native["retrievedEvidence"] == result["retrievedEvidence"]
    assert len(case.requests) == sent
    if not skill:
        uri = f"ctx://a/resources/{cleared}"
        for response in (native, result):
            delivery = response["stats"]["evidence_delivery"]
            source = next(s for s in delivery["sources"] if s["uri"] == uri)
            assert source["reason"] == reason and source["selected_ranges"] == []
            assert uri in response["retrievedEvidence"] and uri in delivery["delivered_uris"]


@pytest.mark.parametrize(
    "mode,model,enabled",
    [(mode, "jev-1.14.0", True) for mode in (None, "failure", "empty")]
    + [
        (None, "multilingual", True),
        (None, "jev-1.14.0", False),
        ("read_failure", "multilingual", True),
    ],
)
def test_unit_delivery_preserves_unread_whole_topic(compose_case, mode, model, enabled):
    case = compose_case(model=model, mode=mode, enabled=enabled, scores=[0.8] * 15)
    shared = case.blocks[0]
    whole = replace(shared, content_excerpt="Unread whole topic", metadata={})
    case.blocks[:] = [replace(shared, content_excerpt="Delivered K1", metadata={"unit_key": "K1"})]
    case.blocks.extend(
        replace(whole, uri=f"ctx://a/resources/fill{i}", content_excerpt=f"Filler {i}")
        for i in range(13 if mode == "read_failure" else 14)
    )
    case.prefetch([whole, case.blocks[0]], case.blocks)
    read_memory = case.api.read_memory.side_effect
    if mode == "read_failure":

        def read(uri, ctx, unit_key=None):
            if uri == shared.uri and unit_key is None:
                raise OSError("whole node unavailable")
            return read_memory(uri, ctx, unit_key=unit_key)

        case.api.read_memory.side_effect = read
    result = case.svc.compose(case.params)
    assert "Delivered K1" in result["retrievedEvidence"]
    assert "Unread whole topic" not in result["retrievedEvidence"]
    assert result["stats"]["evidence_delivery"]["read_count"] == 15
    assert result["stats"]["evidence_delivery"]["delivered_uris"].count(shared.uri) == 1
    if enabled and mode != "empty":
        assert len(case.requests) == 1
        assert result["stats"]["decision_rerank"]["fallback"] is (mode == "failure")
    else:
        assert not case.requests and "decision_rerank" not in result["stats"]
    topic = case.svc.get_session_manager().get_topic_buffer("session")
    assert topic.was_injected(shared.uri, {"unit_key": "K1"})
    protected = enabled
    assert topic.was_injected(shared.uri) is (not protected)
    pending = topic.get_pending_injection() or []
    assert [h.metadata.get("unit_key", "") for h in pending] == ([""] if protected else [])
    if mode == "read_failure":
        assert not case.svc._cfg.decision.supports_retrieval_capacity()
        delivery = result["stats"]["evidence_delivery"]
        source = next(s for s in delivery["sources"] if s["uri"] == shared.uri and not s.get("unit_key"))
        assert source["reason"] == "read_failed"
        assert delivery["delivered_units"] == [{"uri": shared.uri, "unit_key": "K1"}]
        assert not topic.was_injected(shared.uri)
        assert [h.metadata.get("unit_key", "") for h in pending] == [""]
    case.svc._cfg.retrieval_decision_rerank_enabled = False
    case.api.read_memory.side_effect = read_memory
    case.blocks[:] = [whole]
    followup = case.svc.compose(case.params)
    assert "Unread whole topic" in followup["retrievedEvidence"]
    assert topic.get_pending_injection() is None


@pytest.mark.parametrize("network,ledger", [(False, True), (True, False), (True, True)])
def test_rerank_usage_timeout_contract(network, ledger):
    from providers.token_tracker import UsagePersistenceError, usage_scope

    original = [{"content": str(i) + "x" * 8191} for i in range(7)]
    obj, requests = capacity_client([0.8] * 7)
    if network:

        def send(payload):
            requests.append(payload)
            raise TimeoutError("network")

        obj = JevDecisionClient(obj.config, transport=send)
    cause = TimeoutError("ledger slot")
    store = Mock(record=Mock(side_effect=cause if ledger else None))
    obj.token_tracker.set_usage_store(store)
    with usage_scope("a", "user:u"):
        if ledger:
            with pytest.raises(UsagePersistenceError) as caught:
                rerank_evidence("q", original, obj)
            assert caught.value.__cause__ is cause
        else:
            ranked, stats = rerank_evidence("q", original, obj)
            assert ranked is original and stats["fallback"]
    assert len(requests) == store.record.call_count == 1
    event = store.record.call_args.args[0]
    assert event["allocations"][("a", "user:u")].get("failed_calls", 0) == int(network)


@pytest.mark.parametrize("failure", ["rerank", "ledger", "deadline", "network"])
def test_compose_native_trim_timeout_contract(compose_case, failure):
    from providers.embedder.openai_embedder import OpenAIEmbedder
    from providers.token_tracker import UsagePersistenceError

    case = compose_case(enabled=failure == "rerank", scores=[0.8] * 4)
    case.blocks[0].content_excerpt = "Find details long paragraph. " * 500
    case.prefetch([case.blocks[3]])
    case.params["tokenBudget"] = 55180
    topic = case.svc.get_session_manager().get_topic_buffer("session")
    cause = TimeoutError("ledger slot")
    store = Mock(record=Mock(side_effect=cause))
    sdk = Mock()
    sdk.embeddings.create.side_effect = lambda **kw: SimpleNamespace(
        data=[SimpleNamespace(embedding=[1.0]) for _ in kw["input"]]
    )
    deadline = OperationDeadlineExceededError("expired")
    if failure in {"rerank", "deadline", "network"}:
        embedder = Mock(
            embed_texts=Mock(
                side_effect=deadline if failure == "deadline" else TimeoutError("network")
            )
        )
    else:
        embedder = OpenAIEmbedder(api_key="test", dimension=1)
        embedder._client = sdk
        embedder.token_tracker.set_usage_store(store)
    case.svc._get_shared_embedder = Mock(return_value=embedder)
    if failure == "rerank":
        case.svc._decision_client.token_tracker.set_usage_store(store)
    if failure == "network":
        result = case.svc.compose(case.params)
        assert result["stats"]["evidence_delivery"]["ranking"] == "lexical"
        assert "Find details" in result["retrievedEvidence"]
    else:
        expected = (
            OperationDeadlineExceededError if failure == "deadline" else UsagePersistenceError
        )
        with pytest.raises(expected) as caught:
            case.svc.compose(case.params)
        if failure == "deadline":
            assert caught.value is deadline
        else:
            assert caught.value.__cause__ is cause
        assert [h.uri for h in topic.get_pending_injection()] == [case.blocks[3].uri]
        assert not topic.was_injected(case.blocks[3].uri)
    if failure == "rerank":
        assert len(case.requests) == 1
        sdk.embeddings.create.assert_not_called()
        case.svc._get_shared_embedder.assert_not_called()
    elif failure == "ledger":
        sdk.embeddings.create.assert_called_once()
    else:
        embedder.embed_texts.assert_called_once()


@pytest.mark.parametrize("path", ["/api/v1/compose", "/api/v1/call/compose"])
def test_compose_http_failure_accounting_privacy(compose_case, monkeypatch, caplog, path):
    import logging

    import server.app as app_module
    from providers.embedder.openai_embedder import OpenAIEmbedder

    case = compose_case(enabled=False)
    case.blocks[0].content_excerpt = "Find details long paragraph. " * 500
    case.params["tokenBudget"] = 55180
    secret = "SYNTHETIC_PROVIDER_PRIVATE_PAYLOAD"
    sdk = Mock()
    sdk.embeddings.create.side_effect = ValueError(secret)
    cause = TimeoutError("ledger slot")
    store = Mock(record=Mock(side_effect=cause))
    embedder = OpenAIEmbedder(api_key="test", dimension=1)
    embedder._client = sdk
    embedder.token_tracker.set_usage_store(store)
    case.svc._get_shared_embedder = Mock(return_value=embedder)
    monkeypatch.setattr(app_module, "_service", case.svc)
    monkeypatch.setattr(
        app_module, "_build_authenticated_context", lambda *a, **kw: case.params["_ctx"]
    )
    with caplog.at_level(logging.ERROR):
        response = app_module.app.test_client().post(
            path, json={k: v for k, v in case.params.items() if k != "_ctx"}
        )
    assert response.status_code == 500
    assert response.get_json() == {"error": "Model usage persistence failed"}
    assert secret not in response.get_data(as_text=True)
    assert sdk.embeddings.create.call_count == store.record.call_count == 1
    event = store.record.call_args.args[0]
    assert any(a.get("failed_calls") == 1 for a in event["allocations"].values())
    http = [r for r in caplog.records if r.name == "ogmem.http" and r.levelno == logging.ERROR]
    assert http
    assert secret not in "".join(logging.Formatter().format(r) for r in http)
    records = [
        r
        for r in caplog.records
        if r.name == "providers.token_tracker" and r.levelno == logging.ERROR
    ]
    assert records and event["id"] in records[-1].getMessage()
    assert "TimeoutError" in records[-1].getMessage() and records[-1].exc_info is None


@pytest.mark.parametrize("failure", ["ledger", "deadline"])
def test_compose_graph_baseline_fatal_errors(compose_case, failure):
    import traceback

    from core.models import RetrievalConfig
    from providers.embedder.openai_embedder import OpenAIEmbedder
    from providers.token_tracker import UsagePersistenceError
    from retrieval.graph_supplement import (
        PROTOCOL,
        REFERENCE_METHOD,
        GraphSupplement,
        binding,
        digest,
    )
    from service.api import ReadAPI

    case = compose_case(enabled=False, mode="graph")
    case.blocks[0].content_excerpt = "Find details long paragraph. " * 500
    case.prefetch([case.blocks[3]])
    case.params["tokenBudget"] = 55180
    topic = case.svc.get_session_manager().get_topic_buffer("session")
    cause = TimeoutError("ledger slot")
    store = Mock(record=Mock(side_effect=[cause, None]))
    sdk = Mock()
    sdk.embeddings.create.side_effect = lambda **kw: SimpleNamespace(
        data=[SimpleNamespace(embedding=[1.0]) for _ in kw["input"]]
    )
    deadline = OperationDeadlineExceededError("expired")
    if failure == "ledger":
        embedder = OpenAIEmbedder(api_key="test", dimension=1)
        embedder._client = sdk
        embedder.token_tracker.set_usage_store(store)
    else:
        embedder = Mock(embed_texts=Mock(side_effect=deadline))
    case.svc._get_shared_embedder = Mock(return_value=embedder)
    profile = dict(
        profile_id="test",
        model="test-embedding",
        dimension=1,
        representation_version="relation-target-v2",
    )
    supplement = GraphSupplement(None, None, None, embedder, profile)
    pipeline = SimpleNamespace(_graph_supplement=supplement)
    api = ReadAPI(
        pipeline,
        config=RetrievalConfig(enable_graph_expansion=True, graph_supplement_enabled=True),
    )
    case.api.append_graph_supplement.side_effect = api.append_graph_supplement
    audit = dict(
        protocol=PROTOCOL,
        reference_method=REFERENCE_METHOD,
        embedding_profile=profile,
        query_sha256=digest(case.params["query"]),
        scope=binding(case.params["_ctx"]),
        selected=[],
    )
    case.api.search_memory.side_effect = lambda **kw: SearchMemoryResult(
        hits=[] if kw.get("categories") == ["session_summary"] else case.blocks[:3],
        trace=SimpleNamespace(graph_expansion={"two_hop_supplement": audit}),
    )
    formatted = case.svc._format_working_set = Mock(wraps=case.svc._format_working_set)
    expected = UsagePersistenceError if failure == "ledger" else OperationDeadlineExceededError
    with pytest.raises(expected) as caught:
        case.svc.compose(case.params)
    frames = {frame.name for frame in traceback.extract_tb(caught.value.__traceback__)}
    assert {"append_graph_supplement", "deliver"} <= frames
    if failure == "ledger":
        assert caught.value.__cause__ is cause
        assert (
            formatted.call_count == sdk.embeddings.create.call_count == store.record.call_count == 1
        )
    else:
        assert caught.value is deadline
        assert formatted.call_count == embedder.embed_texts.call_count == 1
    assert [h.uri for h in topic.get_pending_injection()] == [case.blocks[3].uri]
    assert not topic.was_injected(case.blocks[3].uri)


@pytest.mark.parametrize("error", [UsagePersistenceError("usage"), OperationDeadlineExceededError("deadline"), ValueError()])
@pytest.mark.parametrize("enabled", [True, False])
def test_query_fatal_policy(compose_case, error, enabled, monkeypatch):
    from concurrent.futures import wait

    from core.models import RetrievalConfig
    from retrieval.seed_retriever import SeedRetriever
    from service.api import ReadAPI

    case = compose_case(enabled=enabled)
    joined = Mock(wraps=wait)
    monkeypatch.setattr("server.memory_service.wait", joined)
    seed = SeedRetriever(Mock(), Mock(spec=["embed_texts"], embed_texts=Mock(side_effect=error)), RetrievalConfig())
    api = ReadAPI(SimpleNamespace(seed_retriever=seed))
    case.api.prepare_query_vector.side_effect = api.prepare_query_vector
    assert api.prepare_query_vector("query") == []
    if enabled and not isinstance(error, ValueError):
        with pytest.raises(type(error)) as caught:
            case.svc.compose(case.params)
        assert caught.value is error
        case.api.search_memory.assert_not_called()
        joined.assert_not_called()
    else:
        case.svc.compose(case.params)
        assert [c.kwargs["query_vector"] for c in case.api.search_memory.call_args_list] == [[], []]
        joined.assert_called_once()


@pytest.mark.parametrize("injected", [False, True])
def test_summary_fatal_read_preserves_topic_for_next_compose(compose_case, injected):
    from pyagfs import AGFSClient
    from requests import ReadTimeout

    from core.models import RetrievalConfig, SeedHit
    from core.operation_deadline import operation_deadline
    from fs.agfs_adapter.agfs_context_fs import AGFSContextFS
    from retrieval.context_reader import ContextReader
    from retrieval.pipeline import RetrievalPipeline
    from retrieval.query_planner import QueryPlanner
    from retrieval.result_ranker import ResultRanker
    from retrieval.seed_retriever import SeedRetriever
    from service.api import ReadAPI

    case = compose_case()
    pending = case.blocks[3]
    case.prefetch([pending])
    topic = case.svc.get_session_manager().get_topic_buffer("session")
    client = AGFSClient(api_base_url="http://example.invalid")
    client.session = Mock()
    timeout = ReadTimeout("summary")
    client.session.get.side_effect = timeout
    usage = UsagePersistenceError("usage")
    if injected:
        client.cat = Mock(side_effect=usage)
    reader = ContextReader(AGFSContextFS(client, dreaming_enabled=True))
    read = reader.ranking_projection
    failures = []

    def observe(*args, **kwargs):
        try:
            return read(*args, **kwargs)
        except (OperationDeadlineExceededError, UsagePersistenceError) as exc:
            failures.append(exc)
            raise

    reader.ranking_projection = observe
    hit = SeedHit(uri="ctx://a/users/u/memories/session_summary/one",
                  category="session_summary", level=2, score=0.9)

    def search(query_vector, filters, top_k):
        return [hit] if filters.get("category") == ["session_summary"] else []

    cfg = RetrievalConfig(expand_hierarchy=False)
    embedder = Mock(spec=["embed_texts"], embed_texts=Mock(return_value=[[1.0]]))
    seed = SeedRetriever(SimpleNamespace(search_by_vector=search), embedder, cfg)
    pipe = RetrievalPipeline(QueryPlanner(cfg), seed, None, ResultRanker(cfg), cfg, context_reader=reader)
    api = ReadAPI(pipe, reader, cfg)
    native_search = case.api.search_memory.side_effect
    case.api.prepare_query_vector.side_effect = api.prepare_query_vector
    case.api.search_memory.side_effect = api.search_memory
    expected = UsagePersistenceError if injected else OperationDeadlineExceededError
    with operation_deadline(60), pytest.raises(expected) as caught:
        case.svc.compose(case.params)
    assert len(failures) == 1 and caught.value is failures[0]
    if injected:
        assert caught.value is usage
    else:
        assert caught.value.__cause__.__context__ is timeout
        client.session.get.assert_called_once()
    assert [h.uri for h in topic.get_pending_injection()] == [pending.uri]
    assert not topic.was_injected(pending.uri)
    case.api.search_memory.side_effect = native_search
    case.blocks[3] = replace(pending, content_excerpt="Newly hydrated topic")
    result = case.svc.compose(case.params)
    assert "Newly hydrated topic" in result["retrievedEvidence"]
    assert topic.was_injected(pending.uri)
    embedder.embed_texts.reset_mock()
    embedder.embed_texts.side_effect = UsagePersistenceError("usage")
    assert not api.search_memory("query", case.params["_ctx"]).hits
    assert embedder.embed_texts.called


@pytest.mark.parametrize("main_fatal", [False, True])
def test_main_failure_joins_running_fatal_summary(compose_case, monkeypatch, main_fatal):
    from concurrent.futures import wait
    from threading import Event

    case = compose_case()
    started, release, finished = Event(), Event(), Event()
    main = OperationDeadlineExceededError("main") if main_fatal else ValueError("main")
    summary = UsagePersistenceError("summary")

    def search(**kwargs):
        if kwargs.get("categories"):
            started.set()
            assert release.wait(5)
            finished.set()
            raise summary
        assert started.wait(5)
        raise main

    def join(futures):
        assert started.is_set()
        release.set()
        return wait(futures)

    joined = Mock(wraps=join)
    monkeypatch.setattr("server.memory_service.wait", joined)
    case.api.search_memory.side_effect = search
    expected = main if main_fatal else summary
    with pytest.raises(type(expected)) as caught:
        case.svc.compose(case.params)
    joined.assert_called_once()
    assert finished.is_set()
    assert caught.value is expected
    assert case.api.search_memory.call_count == 2


@pytest.mark.parametrize("mode", ["sql", "vector_free"])
@pytest.mark.parametrize("failure", ["main", "summary", "ordinary"])
def test_serial_fatal_search(compose_case, mode, failure):
    from threading import get_ident

    from fs.sql_adapter.session_mutation import _ACTIVE, SQLSessionGuard

    case = compose_case(model="multilingual", mode=mode)
    ctx = case.params["_ctx"]
    calls = []
    error = UsagePersistenceError("serial")

    def search(**kwargs):
        calls.append((kwargs["top_k"], get_ident()))
        if failure == "ordinary":
            raise ValueError("main")
        if failure == "main" or kwargs.get("categories"):
            raise error
        return SearchMemoryResult(hits=[])

    case.api.search_memory.side_effect = search
    guard = SQLSessionGuard(SimpleNamespace(closed=False), "dbname=test host=localhost", ctx, 7)
    token = _ACTIVE.set(guard if mode == "sql" else None)
    try:
        if failure == "ordinary":
            case.svc.compose(case.params)
        else:
            with pytest.raises(UsagePersistenceError) as caught:
                case.svc.compose(case.params)
            assert caught.value is error
    finally:
        _ACTIVE.reset(token)
    assert calls == [(k, get_ident()) for k in ([15, 1] if failure == "summary" else [15])]
    assert case.api.prepare_query_vector.call_count == int(mode == "sql")


@pytest.mark.parametrize("mode", ["graph", "lexical", "vector_free"])
@pytest.mark.parametrize("model", ["multilingual", "jev-1.14.0"])
def test_summary_fatal_model_scope(compose_case, mode, model):
    case = compose_case(mode=mode, model=model)
    error = UsagePersistenceError("summary")

    def search(**kwargs):
        if kwargs.get("categories"):
            raise error
        return SearchMemoryResult(hits=[])

    case.api.search_memory.side_effect = search
    if model == "multilingual":
        with pytest.raises(UsagePersistenceError) as caught:
            case.svc.compose(case.params)
        assert caught.value is error
    else:
        case.svc.compose(case.params)
    assert case.api.search_memory.call_count == 2


def test_decision_rerank_ready_requires_vector_availability(compose_case):
    with pytest.raises(TypeError, match="query_vector_available"):
        compose_case().svc._decision_rerank_ready()


@pytest.mark.parametrize("initial", [True, False])
def test_compose_keeps_initial_fatal_policy_when_decision_changes(compose_case, initial):
    case = compose_case()
    enabled = case.svc._decision_rerank_configured = Mock(side_effect=[initial, not initial])
    error = UsagePersistenceError("query")
    case.api.prepare_query_vector.side_effect = error

    if initial:
        with pytest.raises(UsagePersistenceError) as caught:
            case.svc.compose(case.params)
        assert caught.value is error
        case.api.prepare_query_vector.assert_called_once_with("Find details", fatal_errors=FATAL_READ_ERRORS)
    else:
        assert not case.svc.compose(case.params)["retrievedEvidence"]
        case.api.prepare_query_vector.assert_called_once_with("Find details", fatal_errors=())
    enabled.assert_called_once_with()


def test_summary_interrupt_joins_submitted_future(compose_case, monkeypatch):
    from concurrent.futures import Future, wait

    case, future, interrupt = compose_case(), Future(), KeyboardInterrupt()
    future.result = Mock(side_effect=interrupt)
    monkeypatch.setattr("server.memory_service.submit_joined_read", lambda pool, fs, fn: fs.append(future))

    def join(futures):
        assert futures == [future] and not future.done()
        future.set_result(None)
        return wait(futures)

    monkeypatch.setattr("server.memory_service.wait", join)
    with pytest.raises(KeyboardInterrupt) as caught:
        case.svc.compose(case.params)
    future.result.assert_called_once_with()
    assert caught.value is interrupt and future.done()
