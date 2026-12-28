from dataclasses import replace
from unittest.mock import Mock

import pytest

from core.errors import OperationDeadlineExceededError
from core.evidence_query import MessageEvidenceResult
from providers.token_tracker import UsagePersistenceError
from tests.unit.retrieval.test_decision_reranker import capacity_client
from tests.unit.retrieval.test_decision_reranker import compose_case as compose_case


def scoring(make, **options):
    return make(enabled=False, retrieval_passage_selection_enabled=True, **options)


@pytest.mark.parametrize("rerank,select,mode", [
    (False, False, None), (True, False, None), (True, True, None), (True, True, "failure"),
    (False, True, "empty"), (False, True, "lexical"), (False, True, "vector_free"),
])
def test_independent_switches(compose_case, rerank, select, mode):
    def score(q):
        return 0.1 if "target_unit_id" in q["instructions"] else 0.95

    case = compose_case(enabled=rerank, mode=mode, retrieval_passage_selection_enabled=select, scores=score)
    result = case.svc.compose(case.params)
    assert ("decision_rerank" in result["stats"]) is rerank
    assert ("passage_selection" in result["stats"]) is select
    assert len(case.requests) == int(rerank) + int(select)
    assert bool(result["retrievedEvidence"]) is not select


@pytest.mark.parametrize("budget", [55330, 65000])
def test_native_ranges_and_context_stay_inside_selected_text(compose_case, budget):
    def score(q):
        return 0.1 if q["instructions"]["target_unit_id"] == "N00:U001" else 0.9

    case = scoring(compose_case, scores=score)
    heading = "# Parent\r\n"
    first = "前文" * 110 + "\r\n"
    rejected = "\r\n---\r\nexcluded\r\n\r\n---\r\n"
    last = "Find details. " + "x" * 900 + "\r\n"
    original = heading + first + rejected + last + "\r\n---\r\n"
    case.blocks[0].content_excerpt = original
    result = case.svc.compose({**case.params, "tokenBudget": budget})
    text = result["retrievedEvidence"]
    ranges = result["stats"]["evidence_delivery"]["sources"][0]["selected_ranges"]
    assert "excluded" not in text and "---" not in text and "Find details" in text
    assert "# Parent" not in text
    last_start = original.index(last)
    for start, end in ranges:
        assert end <= len(heading + first) or start >= last_start
        assert f"[chars {start}:{end}]\n{original[start:end]}" in text
    if budget == 65000:
        assert ranges == [[len(heading), len(heading + first)], [last_start, last_start + len(last)]]
    else:
        assert ranges and sum(b - a for a, b in ranges) < len(last)


@pytest.mark.parametrize("empty", [False, True])
def test_skip_without_model_or_units(compose_case, empty):
    case = scoring(compose_case, model="jev-1.14.0" if empty else "generic")
    if empty:
        for block in case.blocks:
            block.content_excerpt = "---\n" * 151
    result = case.svc.compose(case.params)
    assert not case.requests
    assert case.blocks[0].content_excerpt in result["retrievedEvidence"]


@pytest.mark.parametrize("fail", [False, True])
def test_multibatch_retains_reranking_and_reads_once(compose_case, fail):
    case = compose_case(retrieval_passage_selection_enabled=True)
    for i, block in enumerate(case.blocks):
        block.content_excerpt = f"Detail {i} " + "x" * 550

    def score(q):
        ins = q["instructions"]
        if "target_unit_id" not in ins:
            return 0.1 if "Detail 3" in ins["content"] else 0.9
        if fail and sum("new_documents" in req["state"] for req in requests) == 2:
            raise ValueError("unavailable")
        return 0.1 if ins["target_unit_id"].startswith("N01:") else 0.9

    case.svc._decision_client, requests = capacity_client(score, max_request_bytes=4100)
    result = case.svc.compose(case.params)
    batches = [r["state"] for r in requests if "new_documents" in r["state"]]
    assert batches[1]["previous_selected"][0]["text"].startswith("Detail 0 ")
    assert case.api.read_memories.call_count == 1
    assert sorted(c.args[0] for c in case.api.read_memory.call_args_list) == sorted(b.uri for b in case.blocks)
    assert result["stats"]["passage_selection"]["fallback"] is fail
    assert ("Detail 1 " in result["retrievedEvidence"]) is fail
    assert "Detail 3 " not in result["retrievedEvidence"]


def test_authorized_content_and_next_request_revocation(compose_case):
    case = scoring(compose_case, scores=lambda _: 0.9)
    case.blocks[0].metadata = {"scene_expanded": True, "when": "Friday", "who": "Lee"}
    case.blocks[1].category = "tool"
    case.blocks[2].category = "skill"
    case.blocks[3].content_excerpt = "oversized" * 10000
    assert "Full body 0" in case.svc.compose(case.params)["retrievedEvidence"]
    docs = case.requests[0]["state"]["new_documents"]
    assert len(docs) == 3 and docs["N00"]["when"] == "Friday" and docs["N00"]["who"] == "Lee"
    assert "oversized" not in str(docs)
    case.api.read_memories.side_effect = RuntimeError("batch unavailable")
    read = case.api.read_memory.side_effect

    def revoked(uri, ctx, **kw):
        if uri == case.blocks[0].uri:
            raise PermissionError("denied")
        return read(uri, ctx, **kw)

    case.api.read_memory.side_effect = revoked
    text = case.svc.compose(case.params)["retrievedEvidence"]
    assert "Full body 0" not in text and "Full body 0" not in str(case.requests[-1])
    assert "Full body 1" in text and "Full body 2" in text


def test_scoring_uses_full_snapshot_after_rerank_truncation(compose_case):
    case = compose_case(retrieval_passage_selection_enabled=True, scores=lambda _: 0.9)
    case.blocks[0].content_excerpt = "start " * 900 + "\n\nMIDDLE FACT\n\n" + "end " * 1400
    case.svc.compose(case.params)
    assert "MIDDLE FACT" not in str(case.requests[0])
    assert "MIDDLE FACT" in str(case.requests[1:])


@pytest.mark.parametrize("error", [OperationDeadlineExceededError, UsagePersistenceError, RuntimeError])
def test_client_failure(compose_case, error):
    case = scoring(compose_case)
    case.svc.get_decision_client = Mock(side_effect=error("failure"))
    if error is RuntimeError:
        result = case.svc.compose(case.params)
        assert result["stats"]["passage_selection"]["fallback"]
        assert result["retrievedEvidence"] == compose_case(enabled=False).svc.compose(case.params)["retrievedEvidence"]
    else:
        with pytest.raises(error):
            case.svc.compose(case.params)


@pytest.mark.parametrize("partial", [False, True])
def test_prefetch_overview_selection(compose_case, partial):
    keep = "N00:U001" if partial else None
    case = scoring(compose_case, scores=lambda q: 0.9 if q["instructions"]["target_unit_id"] == keep else 0.1)
    pending = case.blocks[-1]
    pending.category, pending.content_excerpt, pending.overview = "resource", "", "# " + "x" * 620 + "\n## Selected"
    case.prefetch([pending], main=[])
    result = case.svc.compose(case.params)
    assert "xxx" in str(case.requests) and "xxx" not in result["retrievedEvidence"]
    assert ("## Selected" in result["retrievedEvidence"]) is partial
    topic = case.svc.get_session_manager().get_topic_buffer("session")
    if partial:
        source = result["stats"]["evidence_delivery"]["sources"][0]
        assert source["source_field"] == "overview" and source["delivery_reason"] == "summary_only"
    else:
        assert pending.uri in {hit.uri for hit in topic.get_pending_injection()}


@pytest.mark.parametrize("rerank", [False, True])
def test_topic_consumption_matches_native_for_identical_delivery(compose_case, rerank):
    def run(select):
        case = compose_case(enabled=rerank, mode="empty", retrieval_passage_selection_enabled=select, scores=lambda _: 0.9)
        shared = case.blocks[3]
        unit = replace(shared, metadata={"unit_key": "K1"}, content_excerpt="topic unit")
        case.prefetch([unit, shared], main=[])
        case.api.read_memory.side_effect = lambda uri, ctx, **kw: (
            unit if kw.get("unit_key") == "K1" else replace(shared, abstract="x" * 1000)
        )
        result = case.svc.compose({**case.params, "tokenBudget": 55180})
        topic = case.svc.get_session_manager().get_topic_buffer("session")
        assert "topic unit" in result["retrievedEvidence"] and shared.content_excerpt not in result["retrievedEvidence"]
        assert topic.was_injected(shared.uri, unit.metadata)
        return topic.was_injected(shared.uri, {})

    assert run(True) == run(False)


@pytest.mark.parametrize("only", [False, True])
def test_code_hits_are_not_authorized_by_working_set_membership(compose_case, only):
    case = scoring(compose_case, code_retrieval_enabled=True, scores=lambda _: 0.1)
    item = dict(uri="ctx://a/resources/code/keep.py", category="code", content="def useful(): pass",
                metadata=dict(relative_path="keep.py", start_line=4, end_line=8))
    case.svc._get_code_retrieval_service = Mock(return_value=Mock(search=Mock(return_value=([item], {}))))
    result = case.svc.compose({**case.params, "query": "Find function useful in src/keep.py", "code_memory_only": only})
    assert "keep.py:4-8" in result["retrievedEvidence"] and "def useful" in result["retrievedEvidence"]
    assert "def useful" not in str(case.requests) and bool(case.requests) is not only


@pytest.mark.parametrize("keep_neighbor", [True, False])
def test_graph_delivery_stays_native(compose_case, keep_neighbor):
    rejected = {"N01:U000"} if keep_neighbor else {"N01:U000", "N03:U000"}
    case = scoring(compose_case, mode="graph",
                   scores=lambda q: 0.1 if q["instructions"]["target_unit_id"] in rejected else 0.9)
    case.blocks[-1].metadata = {"retrieval_origin": "graph_neighbor"}

    def supplement(items, query, stats, ctx, budget, formatter):
        assert [item["content"] for item in items] == [block.content_excerpt for block in case.blocks]
        extra = dict(uri="ctx://a/resources/extra", content="Later node", category="entity",
                     metadata={"retrieval_origin": "graph_neighbor"})
        stats["probe"] = formatter([*items, extra], budget)
        return [*items, extra]

    case.api.append_graph_supplement.side_effect = supplement
    result = case.svc.compose(case.params)
    text = result["retrievedEvidence"]
    assert [len(r["state"]["new_documents"]) for r in case.requests] == [4]
    assert "Full body 1" not in text and "Title 1" not in text
    for rendered in (result["stats"]["probe"], text):
        assert ("Full body 3" in rendered) is keep_neighbor and ("Title 3" in rendered) is keep_neighbor
    assert "Later node" in result["stats"]["probe"] and result["stats"]["probe"] in text
    assert "Later node" not in str(case.requests)


def test_overlapping_message_groups_are_outside_scoring(compose_case):
    case = scoring(compose_case, scores=lambda _: 0.1)
    units = [dict(evidence_unit_id=k, text=t, parent_span=[0, len(t)], session_id="s",
                  message_id=k, role="user", speaker="Alice") for k, t in [("a", "requested fact"), ("b", "dependency")]]
    case.svc._retrieve_message_evidence = Mock(return_value=MessageEvidenceResult(
        "r", "details", evidence=units, diagnostics={"evidence_groups": [["a"], ["a", "b"]]}))
    text = case.svc.compose(case.params)["retrievedEvidence"]
    assert "requested fact" in text and "dependency" in text
    assert "requested fact" not in str(case.requests) and "dependency" not in str(case.requests)


@pytest.mark.parametrize("budget", [55000, 55180, 65000])
def test_all_selected_preserves_native_delivery(compose_case, budget):
    def run(select):
        case = compose_case(enabled=False, retrieval_passage_selection_enabled=select, scores=lambda _: 0.9)
        case.blocks[0].category = "resource"
        case.blocks[0].content_excerpt = "# Notes\n" + "Find details. " * 65 + "\n\n---\n\nReleased Tuesday.\n\n---\n"
        embed = Mock()
        embed.embed_texts.side_effect = lambda texts: [
            [1.0, 0.0] if not i or "Tuesday" in text else [0.0, 1.0] for i, text in enumerate(texts)
        ]
        case.svc._get_shared_embedder = lambda: embed
        result = case.svc.compose({**case.params, "tokenBudget": budget})
        assert ("Tuesday" in str(case.requests)) is select
        if budget > 55000:
            assert "Tuesday" in result["retrievedEvidence"]
        return result["retrievedEvidence"], result["stats"]["evidence_delivery"]

    assert run(True) == run(False)
