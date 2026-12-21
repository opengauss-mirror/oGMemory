from dataclasses import replace

import pytest

from providers.decision.client import encode_request
from providers.decision.config import DecisionConfig
from retrieval.decision_batches import passage_batches
from retrieval.decision_capacity import CapacityExceededError, fits
from retrieval.decision_documents import build_document
from retrieval.decision_sources import PassageSnapshot

CONFIG = DecisionConfig("http://example.invalid", "jev-1.14.0")


def document(source, text, score=None):
    snapshot = PassageSnapshot(("private", source), text, {"when": "today"})
    return build_document(source, snapshot, node_score=score)


def test_combine_whole_documents_and_include_automatic_card_only_as_background():
    card = document("N02", "date", 0.35)
    assert not list(passage_batches(CONFIG, "q", [card], {}))
    docs = [document("N00", "who", 0.34), document("N01", "where"), card]
    (state, questions), = passage_batches(CONFIG, "q", docs, {})
    assert state == {"query": "q", "previous_selected": [card.background(0)],
                     "new_documents": {doc.source: doc.numbered() for doc in docs[:2]}}
    assert questions == dict(doc.question(0) for doc in docs[:2])
    with pytest.raises(ValueError):
        list(passage_batches(CONFIG, "q", docs * 2, {}))


def test_background_byte_limit_includes_json_and_skips_overflow():
    cards = [document(f"N{i:02}", "中" * 200, 1) for i in range(13)]
    prefix = [card.background(0) for card in cards[:12]]
    sample = document("N13", "x", 1).background(0)
    remaining = 8192 - len(encode_request([*prefix, sample]))
    cards.append(document("N13", "x" * (remaining + 1), 1))
    (state, _), = passage_batches(CONFIG, "q", cards + [document("N14", "ask")], {})
    previous = state["previous_selected"]
    assert previous == [*prefix, cards[-1].background(0)]
    assert len(encode_request(previous)) == 8192
    cards[-1] = document("N13", "x" * (remaining + 2), 1)
    (state, _), = passage_batches(CONFIG, "q", cards + [document("N14", "ask")], {})
    assert state["previous_selected"] == prefix


def test_continuation_rebuilds_selected_context_in_source_order():
    doc = document("N00", "# H\n" + "\n\n".join(c * 1800 for c in "abcd"))
    config = replace(CONFIG, max_request_bytes=6800)
    retained = {}
    batches = passage_batches(config, "q", [doc], retained)
    state, questions = next(batches)
    assert questions == dict(doc.question(i) for i in range(2))
    retained["N00"] = {0: 0.6, 1: 0.9}
    state, questions = next(batches)
    assert state["previous_selected"] == [doc.background(0), doc.background(1)]
    assert state["new_documents"] == {"N00": doc.numbered(2, 3)}
    assert questions == dict([doc.question(2)])
    assert fits(config, state, questions)
    retained["N00"][2] = 0.8
    (last, questions), = batches
    assert last["previous_selected"] == [doc.background(1), doc.background(2)]
    assert questions == dict([doc.question(3)])


def test_evict_background_before_splitting_and_fail_on_oversized_unit():
    doc = document("N01", "a" * 1800 + "\n\n" + "b" * 1800)
    (state, questions), = passage_batches(CONFIG, "q", [doc], {})
    size = len(encode_request(dict(model=CONFIG.model, state=state, questions=questions)))
    config = replace(CONFIG, max_request_bytes=size)
    docs = [document("N00", "card", 1), doc, document("N02", "x" * 30000)]
    batches = passage_batches(config, "q", docs, {})
    assert next(batches) == (state, questions)
    with pytest.raises(CapacityExceededError):
        next(batches)


def test_model_limit_splits_even_when_wire_bytes_fit():
    docs = [document(f"N{i:02}", "a" * 15000) for i in range(2)]
    batches = list(passage_batches(CONFIG, "q", docs, {}))
    assert [list(state["new_documents"]) for state, _ in batches] == [["N00"], ["N01"]]
    assert all(fits(CONFIG, *batch) for batch in batches)
    with pytest.raises(CapacityExceededError):
        list(passage_batches(CONFIG, "q", [document("N00", "x" * 30000)], {}))
