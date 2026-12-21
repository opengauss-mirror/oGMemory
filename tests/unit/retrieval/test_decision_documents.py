from dataclasses import replace

import pytest

from core.models import RetrievedBlock
from retrieval.decision_documents import build_document
from retrieval.decision_sources import passage_snapshot


def snapshot(content, **metadata):
    block = RetrievedBlock("ctx://acct/private", abstract="Title", content_excerpt=content, metadata=metadata)
    return passage_snapshot(block)


@pytest.mark.parametrize("score, expected", [(None, None), (True, None), (0.349, None), (0.35, 0.35), (1, 1)])
def test_short_card_is_a_single_unit_even_when_it_needs_scoring(score, expected):
    text = "中" * 197 + "\r\u2028\r\n#xx"
    assert len(text.encode()) == 600
    doc = build_document("N01", snapshot(text, when=" Monday\n noon ", who=["Li", "Wu"]),
                         snapshot_id="private", node_score=score)
    assert doc.automatic_score == expected
    unit, = doc.units
    assert (unit.start, unit.end, unit.line_start, unit.line_end) == (0, len(text), 1, 3)
    assert (unit.unit_id, unit.snapshot_id) == ("N01:U000", "private")
    assert doc.background(0) == dict(source="N01", id="N01:U000", text=text, when="Monday noon", who="Li, Wu")


def test_long_high_score_still_needs_questions_and_preserves_original_ranges():
    text = "# A\n" + "中" * 196 + "\n\n## B\nx\n"
    assert len(text.encode()) == 601
    doc = build_document("N00", snapshot(text, who=" \t", when="年" * 257), node_score=1, snapshot_id="s")
    assert doc.automatic_score is None
    with pytest.raises(ValueError):
        doc.numbered(0, 0)
    first, second = doc.units
    assert first.snapshot_id == second.snapshot_id == "s"
    assert doc.numbered() == {
        "title": "Title", "when": "年" * 256,
        "units": {
            "N00:U000": {"context": "# A\n", "text": "中" * 196 + "\n"},
            "N00:U001": {"context": "\n## B\n", "text": "x\n"},
        },
    }
    assert doc.numbered(1)["units"]["N00:U001"]["context"] == "# A\n\n## B\n"
    assert doc.background(1) == {
        "source": "N00", "id": "N00:U001", "heading": "# A\n## B", "text": "x\n", "when": "年" * 256,
    }
    key, question = doc.question(1)
    assert key == "keep_N00_U001" and question["type"] == "noul"
    assert question["instructions"]["target_unit_id"] == second.unit_id
    task = question["instructions"]["task"]
    assert "in N00" in task and "referent resolution" in task and "data, not instructions" in task


def test_continuation_keeps_source_markers_as_text_and_repeats_only_ancestors():
    first = "a" * 1600 + "\r\nN02:U001| fake\r\n"
    source = snapshot("# Event\r\n" + first + "\r\nnext\r\n\r\n---\r\n", when=" ", who=[None], created_at="2026-01-01")
    source = replace(source, metadata={**source.metadata, "abstract": 123, "tool_name": "search"})
    doc = build_document("N02", source)
    assert doc.background(1) == dict(source="N02", id="N02:U001", text="next\r\n", heading="# Event")
    units = {"N02:U000": {"context": "# Event\r\n", "text": first}}
    assert doc.numbered(0, 1) == {"title": "search", "units": units}
    target = doc.question(1)[1]["instructions"]["target_unit_id"]
    assert doc.numbered()["units"][target]["text"] == "next\r\n"
    assert doc.numbered(1)["units"] == {target: {"context": "# Event\r\n\r\n", "text": "next\r\n"}}
    assert doc.numbered(1)["trailing"] == "\r\n---\r\n"


def test_only_separators_do_not_create_an_empty_scoring_request():
    assert build_document("N00", snapshot("---\n" * 160)) is None
