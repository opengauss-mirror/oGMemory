import pytest

from retrieval.decision_passages import ScoredPassage
from retrieval.decision_ranges import select_passage_ranges
from retrieval.decision_units import EvidencePassage


def item(text):
    return {"category": "memory", "abstract": "A", "uri": "ctx://a", "content": text}


def scored(start, end, score=1, heading=""):
    unit = EvidencePassage(start, end, heading, line_start=1, line_end=1)
    return ScoredPassage(unit, score)


HEADER = "- [memory] A\n  URI: ctx://a\n"


def test_character_budget_counts_header_ancestor_offsets_and_body_without_clipping():
    text = "甲🙂乙"
    expected = HEADER + "# H\n[chars 0:3]\n" + text
    items, selected = {7: item(text)}, {7: [scored(0, 3, heading="# H")]}
    result = select_passage_ranges(items, selected, len(expected))
    assert result[7].text == expected
    assert result[7].body_bytes == len("# H\n[chars 0:3]\n甲🙂乙".encode())
    assert result[7].ranges == ((0, 3),)
    assert not select_passage_ranges(items, selected, len(expected) - 1)


def test_priority_then_source_order_and_separator_budget():
    items = {8: item("A"), 2: item("B"), 1: item("C")}
    selected = {i: [scored(0, 1, score)] for i, score in [(1, 1), (2, 0.6), (8, 0.6)]}
    one = len(HEADER + "[chars 0:1]\nA")
    assert list(select_passage_ranges(items, selected, 2 * one + 1)) == [1]
    result = select_passage_ranges(items, selected, 2 * one + 2)
    assert list(result) == [8, 1]
    assert result[8].text.endswith("A") and result[1].text.endswith("C")


def test_merge_only_touching_or_overlapping_ranges_under_same_heading():
    selected = {0: [scored(6, 8, 1, "# B"), scored(5, 6, 0.9), scored(2, 4), scored(1, 3), scored(0, 1)]}
    result = select_passage_ranges({0: item("abcdXefg")}, selected, 500)
    assert result[0].ranges == ((0, 4), (5, 6), (6, 8))
    joined = select_passage_ranges({0: item("甲乙丙丁X戊己庚")}, selected, 500)
    body = "[chars 0:4]\n甲乙丙丁\n\n[chars 5:6]\n戊\n\n# B\n[chars 6:8]\n己庚"
    assert joined[0].body_bytes == len(body.encode())
    assert result[0].text == HEADER + "[chars 0:4]\nabcd\n\n[chars 5:6]\ne\n\n# B\n[chars 6:8]\nfg"


def test_skip_oversized_unit_then_stop_at_first_priority_that_exceeds_remaining_budget():
    items = {0: item("a" * 200)}
    selected = {0: [scored(0, 150), scored(150, 151, 0.9), scored(152, 190, 0.8), scored(191, 192, 0.7)]}
    result = select_passage_ranges(items, selected, 90)
    assert result[0].ranges == ((150, 151),)


def test_equal_scores_prefer_earlier_offset_and_do_not_fill_unselected_gaps():
    result = select_passage_ranges({0: item("axc")}, {0: [scored(2, 3), scored(0, 1)]}, 50)
    assert result[0].ranges == ((0, 1),)


def test_ignore_missing_rejected_and_unscored_sources():
    items = {0: item("unscored"), 3: item("rejected")}
    assert select_passage_ranges(items, {2: [scored(0, 1)], 3: []}, 500) == {}


@pytest.mark.parametrize("start,end", [(-1, 1), (0, 4), (1, 1), (2, 1)])
def test_invalid_offsets_cannot_read_other_text(start, end):
    with pytest.raises(ValueError):
        select_passage_ranges({0: item("abc")}, {0: [scored(start, end)]}, 500)
