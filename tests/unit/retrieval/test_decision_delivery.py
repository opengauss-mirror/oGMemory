from types import SimpleNamespace

import pytest

from retrieval.decision_delivery import deliver_selected_passages
from retrieval.decision_passages import ScoredPassage
from retrieval.decision_units import EvidencePassage
from retrieval.evidence_selector import EvidenceLimits, hydrate_evidence, select_evidence

KEEP = [ScoredPassage(EvidencePassage(0, 1, "", line_start=1, line_end=1), 1)]
A = "- [memory] A\n  URI: ctx://A\n[chars 0:1]\n甲"


def snapshot(*, units=False, **bodies):
    def read(uri, ctx, unit_key=None):
        key = unit_key or uri[-1]
        return SimpleNamespace(abstract=key, content_excerpt=bodies[key], overview="summary")

    candidates = [{"uri": f"ctx://{key}"} for key in bodies]
    if units:
        candidates = [{"uri": "ctx://u", "metadata": {"unit_key": key}} for key in bodies]
        candidates.append(candidates[0])
    items, report = hydrate_evidence(candidates, read, None)
    return items, report["sources"]


def test_selected_body_and_rendered_sizes():
    items, (source,) = snapshot(A="甲乙")
    text, stats = deliver_selected_passages(items, {0: KEEP}, "", 100)
    assert text == A
    assert source["read_reason"] == source["reason"] == "ready"
    assert source["selected_ranges"] == [[0, 1]]
    assert source["delivery_reason"] == "selected_passages"
    assert source["delivered_chars"] == 1
    assert source["delivered_bytes"] == len("[chars 0:1]\n甲".encode())
    assert stats["output_chars"] == len(A)
    assert stats["output_bytes"] == len(A.encode())
    assert stats["estimated_tokens"] == (len(A) + 3) // 4
    assert stats["output_budget_chars"] == 100
    assert stats["delivered_uris"] == ["ctx://A"]


def test_native_exact_fit_and_one_short():
    items, (_, native) = snapshot(A="甲", B="body")
    heading = A + "\n\n- [memory] B\n  URI: ctx://B"
    exact = heading + "\nbody"
    for budget, expected, uris in [(len(exact), exact, ["ctx://A", "ctx://B"]),
                                   (len(exact) - 1, heading, ["ctx://A"])]:
        text, stats = deliver_selected_passages(items, {0: KEEP}, "body", budget)
        assert text == expected
        assert stats["delivered_uris"] == uris
    assert native["delivery_reason"] == "heading_only_budget"
    assert native["native_ranking"] == "lexical"


def test_interleaved_native_spans_share_one_lexical_budget_and_keep_unit_identity():
    items, sources = snapshot(units=True, A="甲", B="x" * 2000, C="丙", D="")
    limits = EvidenceLimits(max_block_bytes=64)
    items[1]["category"] = "resource"
    items[3]["category"] = "tool"
    reference_items, _ = snapshot(units=True, B="x" * 2000, D="")
    reference_items[0]["category"], reference_items[1]["category"] = "resource", "tool"
    native, reference = select_evidence(reference_items, "xx", 800, limits=limits)
    d = "- [tool] D\n  URI: ctx://u\n  unit_key: D\nsummary"
    assert native.endswith("\n\n" + d)
    b = native.removesuffix("\n\n" + d)
    assert "\n\n[chars " in b
    a = "- [memory] A\n  URI: ctx://u\n  unit_key: A\n[chars 0:1]\n甲"
    c = a.replace("A", "C").replace("甲", "丙")
    budget = len(a + c) + 4 + 800
    text, stats = deliver_selected_passages(items, {2: KEEP, 0: KEEP}, "xx", budget, limits=limits)
    assert text == "\n\n".join([a, b, c, d])
    assert stats["delivered_uris"] == ["ctx://u"] * 4
    assert stats["delivered_units"] == [{"uri": "ctx://u", "unit_key": k} for k in "ABCD"]
    assert reference["delivered_uris"] == stats["delivered_uris"][1::2]
    assert reference["delivered_units"] == stats["delivered_units"][1::2]
    assert stats["ranking"] == reference["ranking"] == "lexical"
    assert stats["embedding_text_count"] == stats["embedding_input_bytes"] == 0
    assert [s["native_ranking"] for s in sources] == ["unscored", "lexical", "unscored", "unscored"]
    assert [s["input_index"] for s in sources] == [0, 1, 2, 3]
    whole, _ = select_evidence(items, "xx", budget, limits=limits)
    assert whole != text and "[chars 0:1]\n甲" not in whole


def test_reuse_resets_delivery_even_for_dropped_scored_and_read_limited_sources():
    items, sources = snapshot(units=True, A="甲", B="b" * 70000, C="c" * 2000)
    choices = {0: KEEP}
    _, first = deliver_selected_passages(items, choices, "cc", 600)
    assert len(first["delivered_units"]) == 3
    assert sources[2]["native_ranking"] == "lexical"
    text, stats = deliver_selected_passages(items, choices, "", -1)
    assert not text and stats["output_budget_chars"] == 0
    assert stats["delivered_uris"] == stats["delivered_units"] == []
    assert [s["reason"] for s in sources] == ["ready", "node_byte_limit", "ready"]
    for source in sources:
        assert source["delivery_reason"] == "output_budget"
        assert source["native_ranking"] == "unscored"
        assert source["selected_ranges"] == []
        assert source["delivered_chars"] == source["delivered_bytes"] == 0


def test_scored_source_cannot_fall_back_even_when_summary_fits():
    items, (source,) = snapshot(A="甲乙")
    text, stats = deliver_selected_passages(items, {0: KEEP}, "", len(A) - 1)
    assert text == ""
    assert stats["delivered_uris"] == stats["delivered_units"] == []
    assert source["delivery_reason"] == "output_budget"


def test_empty_native_releases_gap_for_rejected_heading():
    items, (_, native, rejected) = snapshot(A="甲", B="b", C="c")
    exact = A + "\n\n- [memory] C\n  URI: ctx://C"
    for budget, expected, reason in [(len(exact), exact, "heading_only_rejected"),
                                     (len(exact) - 1, A, "output_budget")]:
        text, stats = deliver_selected_passages(items, {0: KEEP, 2: []}, "", budget)
        assert text == expected
        assert stats["delivered_uris"] == ["ctx://A"]
        assert native["delivery_reason"] == "output_budget"
        assert native["input_index"] == 1
        assert native["reason"] == rejected["reason"] == "ready"
        assert stats["native_indices"] == [1]
        assert rejected["delivery_reason"] == reason
        assert rejected["selected_ranges"] == []


def test_rejected_headings_interleave_after_native_allocation():
    items, _ = snapshot(A="甲", B="b", C="c", D="d")
    prefix = A + "\n\n- [memory] B\n  URI: ctx://B\nb"
    c = "- [memory] C\n  URI: ctx://C"
    d = "- [memory] D\n  URI: ctx://D\nd"
    choices = {0: KEEP, 2: []}
    exact = "\n\n".join([prefix, c, d])
    text, stats = deliver_selected_passages(items, choices, "", len(exact))
    assert text == exact
    assert stats["native_indices"] == [1, 3]
    assert stats["delivered_uris"] == ["ctx://A", "ctx://B", "ctx://D"]
    assert deliver_selected_passages(items, choices, "", len(exact) - 1)[0] == prefix + "\n\n" + d


def test_all_rejected_only_fitting_headings_in_candidate_order():
    items, sources = snapshot(units=True, A="a", B="b", C="c")
    a = "- [memory] A\n  URI: ctx://u\n  unit_key: A"
    expected = a + "\n\n" + a.replace("A", "B")
    text, stats = deliver_selected_passages(items, {2: [], 1: [], 0: []}, "", len(expected))
    assert text == expected
    assert stats["delivered_uris"] == stats["delivered_units"] == []
    assert stats["ranking"] == "passage_selection"
    assert [s["delivery_reason"] for s in sources] == ["heading_only_rejected"] * 2 + ["output_budget"]
    assert stats["native_indices"] == []
    items[0]["abstract"] = "too long"
    text, _ = deliver_selected_passages(items, {0: [], 1: [], 2: []}, "", len(a))
    assert text == a.replace("A", "B") and sources[0]["delivery_reason"] == "output_budget"
    _, mixed = deliver_selected_passages(items, {0: KEEP, 1: []}, "", 500)
    assert mixed["delivered_uris"] == ["ctx://u", "ctx://u"]
    assert mixed["delivered_units"] == [{"uri": "ctx://u", "unit_key": k} for k in "AC"]


def test_same_uri_whole_node_excluded_when_only_unit_fits():
    candidates = [{"uri": "ctx://u", "metadata": {"unit_key": "A"}}, {"uri": "ctx://u"}]
    items, _ = hydrate_evidence(candidates, lambda *a, **kw: SimpleNamespace(content_excerpt="甲"), None)
    expected = "- [memory] \n  URI: ctx://u\n  unit_key: A\n[chars 0:1]\n甲"
    text, stats = deliver_selected_passages(items, {0: KEEP}, "", len(expected))
    assert text == expected
    assert stats["delivered_uris"] == ["ctx://u"]
    assert stats["delivered_units"] == [{"uri": "ctx://u", "unit_key": "A"}]


@pytest.mark.parametrize("native_budget,budget", [(1000, 500), (1000, 0), (0, 500), (0, 0)])
def test_native_snapshot_reuse_cleans_diagnostics_for_each_scored_outcome(native_budget, budget):
    items, sources = snapshot(units=True, A="a" * 2000, B="b" * 2000, C="c" * 2000)
    for item in items:
        item.update(category="skill", overview="s" * 2000)
    select_evidence(items, "ss", native_budget)
    for source in sources:
        assert (source["source_field"], source["native_ranking"], bool(source["selected_ranges"])) == (
            "overview", "lexical", True) if native_budget else source["reason"] == "output_budget"
    text, stats = deliver_selected_passages(list(reversed(items)), {0: KEEP, 1: [], 2: KEEP}, "", budget)
    assert stats["delivered_units"] == ([{"uri": "ctx://u", "unit_key": k} for k in ("C", "A")] if budget else [])
    assert bool(text) == bool(budget)
    for index, source in enumerate(reversed(sources)):
        assert "source_field" not in source
        expected = (index, "ready", "ready", "unscored", [[0, 1]] if budget and index != 1 else [],
                    ("heading_only_rejected" if index == 1 else "selected_passages") if budget else "output_budget")
        assert tuple(source[key] for key in (
            "input_index", "reason", "read_reason", "native_ranking", "selected_ranges", "delivery_reason")) == expected


def test_mixed_scored_outcomes_keep_noncontiguous_native_identity():
    items, sources = snapshot(units=True, A="a", B="x" * 2000, C="c" * 2000, D="y" * 2000, E="e")
    dropped = [ScoredPassage(EvidencePassage(0, 2000, "", line_start=1, line_end=1), 0.5)]
    text, stats = deliver_selected_passages(items, {0: KEEP, 2: dropped, 4: []}, "xx yy", 574,
                                           limits=EvidenceLimits(max_block_bytes=64))
    assert stats["native_indices"] == [1, 3]
    assert [(s["input_index"], s["native_ranking"], s["delivery_reason"]) for s in sources] == [
        (0, "unscored", "selected_passages"), (1, "lexical", "selected_passages"),
        (2, "unscored", "output_budget"), (3, "lexical", "selected_passages"),
        (4, "unscored", "heading_only_rejected")]
    assert [s["selected_ranges"] for s in sources] == [
        [[0, 1]], [[0, 144], [1984, 2000]], [], [[0, 144], [1984, 2000]], []]
    heading = "- [memory] {}\n  URI: ctx://u\n  unit_key: {}"
    def native(char):
        return "[chars 0:144]\n" + char * 144 + "\n\n[chars 1984:2000]\n" + char * 16
    assert text == "\n\n".join([heading.format("A", "A") + "\n[chars 0:1]\na",
                                heading.format("B", "B") + "\n" + native("x"),
                                heading.format("D", "D") + "\n" + native("y"), heading.format("E", "E")])
    assert stats["delivered_units"] == [{"uri": "ctx://u", "unit_key": k} for k in "ABD"]
    assert stats["delivered_uris"] == ["ctx://u"] * 3
    assert stats["embedding_text_count"] == stats["embedding_input_bytes"] == 0


def test_native_candidate_limit_does_not_spend_a_separator():
    items, sources = snapshot(A="a", B="b")
    text, stats = select_evidence(items, "", 29, limits=EvidenceLimits(max_candidates=1))
    assert text == "- [memory] A\n  URI: ctx://A\na"
    assert [s["delivery_reason"] for s in sources] == ["full_content", "candidate_limit"]
    assert stats["delivered_uris"] == ["ctx://A"]
