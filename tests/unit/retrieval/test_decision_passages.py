from unittest.mock import Mock

import pytest

from core.errors import OperationDeadlineExceededError
from providers.decision import DecisionConfig, JevDecisionClient
from providers.token_tracker import UsagePersistenceError
from retrieval.decision_passages import select_passages
from retrieval.decision_sources import PassageSnapshot


def snapshot(text):
    return PassageSnapshot(("private", ""), text, {})


def client(send, limit=131072):
    return JevDecisionClient(DecisionConfig("http://example.invalid", "jev-1.14.0", max_request_bytes=limit),
                             transport=send)


def answer(payload):
    return {"answers": {key: {"type": "noul", "noul": 0.35} for key in payload["questions"]}}


def test_original_indices_and_automatic_card_checked_with_target():
    items = {8: snapshot("date"), 2: snapshot("who"), 4: snapshot("where")}
    sent = []

    def send(payload):
        sent.append(payload)
        response = answer(payload)
        response["answers"]["keep_N02_U000"]["noul"] = 0.34
        return response

    checked = Mock(return_value=True)
    result, stats = select_passages("q", items, client(send), node_scores={2: 0.1, 8: 0.8}, validate_inputs=checked)
    checked.assert_called_once_with(items)
    assert sent[0]["state"]["previous_selected"][0]["text"] == "date"
    assert list(sent[0]["state"]["new_documents"]) == ["N01", "N02"]
    assert result[8][0].unit_useful == 0.8 and result[2][0].unit_useful == 0.35
    assert result[4] == [] and stats["request_count"] == 1
    only, stats = select_passages("q", {8: items[8]}, client(send), node_scores={8: 0.8})
    assert only[8] == result[8] and stats["request_count"] == 0 and len(sent) == 1


@pytest.mark.parametrize("reject", [True, False])
def test_last_batch_failure_discards_every_score_including_automatic(reject):
    items = {7: snapshot("card"), 6: snapshot("a" * 1700), 5: snapshot("b" * 1700)}
    checks, sent = [], []

    def validate(batch):
        checks.append(list(batch))
        return not reject or 5 not in batch

    def send(payload):
        sent.append(payload)
        return answer(payload) if len(sent) == 1 else {"answers": {}}

    result, stats = select_passages("q", items, client(send, 5200), node_scores={7: 1}, validate_inputs=validate)
    assert checks == [[7, 6], [7, 6, 5]]
    assert result is None and stats["fallback"]
    assert stats["request_count"] == len(sent) == (1 if reject else 2)


def test_invalid_automatic_background_prevents_send():
    send = Mock()
    items = {1: snapshot("hidden"), 0: snapshot("ask")}
    result, stats = select_passages("q", items, client(send), node_scores={1: 1},
                                    validate_inputs=lambda batch: 1 not in batch)
    assert result is None and stats["request_count"] == 0
    send.assert_not_called()


def test_deadline_and_usage_failure_escape_without_retry():
    error = OperationDeadlineExceededError("expired")
    with pytest.raises(OperationDeadlineExceededError) as raised:
        select_passages("q", {1: snapshot("ask")}, client(answer), validate_inputs=Mock(side_effect=error))
    assert raised.value is error
    obj = client(answer)
    store = Mock()
    store.record.side_effect = RuntimeError("failed")
    obj.token_tracker.set_usage_store(store)
    with pytest.raises(UsagePersistenceError):
        select_passages("q", {1: snapshot("ask")}, obj, validate_inputs=lambda _: True)
    store.record.assert_called_once()


def test_split_source_keeps_original_unit_indices():
    text = "a" * 1700 + "\n\n" + "b" * 1700
    items = {9: snapshot(text), 3: PassageSnapshot(("code", ""), "x", {"category": "code"})}
    result, stats = select_passages("q", items, client(answer, 5200), validate_inputs=lambda b: list(b) == [9])
    assert stats["request_count"] == 2 and list(result) == [9]
    assert [p.unit.unit_id for p in result[9]] == ["N00:U000", "N00:U001"]
    assert text[result[9][1].unit.start:] == "b" * 1700
