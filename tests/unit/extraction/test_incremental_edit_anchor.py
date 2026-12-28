"""Incremental edit checkpoint replay."""

import json
import os
import subprocess
import sys
from itertools import chain
from pathlib import Path
from time import process_time
from types import SimpleNamespace

import pytest

from extraction import incremental_edit as inc
from tests.unit.extraction import legacy_checkpoint_swap

SEPARATORS = "\u2028\u2029\x85\v\f"
SHARED = "## Work\n- Paris\u2028## Places\u2028- Rome\n- Kept\n- Milan"
SHIFTED = "## Work\n- A" + "\u2028- B" * 5 + "\n- Paris\n## Places\n- Keep\n- Rome"


# Generated with origin/dev e52fba7b43df extraction.incremental_edit.compute_edit_anchor.
def _historical_cases():
    with Path(__file__).with_name("legacy_edit_anchors.jsonl").open(encoding="utf-8") as fixtures:
        for row in map(json.loads, fixtures):
            for case in row["cases"]:
                yield case.get("bases") or [case["base"]], case["current"], case["search"], case["replay"], row["anchor"]


def _repeated_cases():
    with Path(__file__).with_name("legacy_repeated_lines.jsonl").open(encoding="utf-8") as fixtures:
        for row in map(json.loads, fixtures):
            repeat = row["repeat"] * row["count"]
            anchor = row["anchor"]
            anchor["line_hashes"] = list(chain.from_iterable(
                [item[0]] * item[1] if isinstance(item, list) else [item] for item in anchor["line_hashes"]))
            for edit in ("safe", "conflict"):
                yield pytest.param(row["base"], row[edit].format(repeat=repeat), "- Rome", edit == "safe", anchor, id=f"{edit}-{row['base']}")


def _replays(card, current, target="- Rome"):
    start = current.index(target)
    return inc._edit_anchor_matches(current, (start, start + len(target)), inc.compute_edit_anchor(card, target))


def test_conflicting_lcs_pairs():
    assert inc._all_lcs_alignments_include_pairs(["a"], ["b"], [(0, 0)]) is False
    for pair in [(-1, 0), (0, -1), (1, 0), (0, 1)]:
        assert inc._all_lcs_alignments_include_pairs(["a"], ["a"], [pair]) is False


class TestLegacyCheckpoint:
    def test_duplicate_parent_chain_after_swap(self):
        # Keep the full replay under pytest coverage. Time only the matcher in a fresh interpreter.
        assert inc._edit_anchor_matches(*legacy_checkpoint_swap.replay_inputs())
        # pytest-cov 5/6 and coverage.py use separate subprocess startup hooks.
        env = {key: value for key, value in os.environ.items() if not key.startswith("COV_CORE_")}
        env.pop("COVERAGE_PROCESS_START", None)
        result = subprocess.run(
            [sys.executable, "-m", legacy_checkpoint_swap.__name__],
            cwd=Path(__file__).resolve().parents[3],
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        assert float(result.stdout) < 0.2

    @pytest.mark.parametrize("bases,current,search,replay,anchor", [*_historical_cases(), *_repeated_cases()])
    def test_replay(self, bases, current, search, replay, anchor):
        begin = process_time()
        start = current.index(search)
        assert inc._edit_anchor_matches(current, (start, start + len(search)), anchor) is replay, bases
        assert process_time() - begin < 10


class TestEditReplay:
    @pytest.mark.parametrize("card,current,target,expected_current", [
        *((card, card + "- Lyon\n", "- Rome", True) for card in [
            "# Alice\n## Places\n- Paris\n# Bob\n## Places\n- Rome\n- Untouched\n" + "- Paris\n" * 224]),
        ("- X\n- Y\n- Z\n- W\n- V\n## Places\n- Rome\n- Untouched",
         "- X\n- a\n- Y\n- b\n- Z\n- c\n- W\n- d\n- V\n## Places\n- Rome\n- Untouched\n- X\n- Y\n- Z\n- W\n- V", "- Rome", True),
        *((f"{m} Office\n{lines}{m} Home\n{tail}", f"{m} Home\n{lines}{tail}", indent + "- Rome", False)
          for m, indent in [("##", ""), ("-", "  ")] for lines, tail in [(f"{indent}- Paris\n" * 197, f"{indent}- Untouched\n{indent}- Rome")]),
        *((base, current, "- Rome", False) for sep in SEPARATORS for line in ["- Rome\n- Keep"]
          for base, current in [(line, line + sep), (line + sep, line)]),
        ("- Rome\n- A\u2028- B", "- Rome\n- A\n- B", "- Rome", False),
        ("- A\n- B\u2028- C\n- Rome", "- A\u2028- B\n- C\n- Rome", "- Rome", False),
        *((card, card.replace("- Paris", "- Paris\n- Paris"), "- Rome", False)
          for card in ["## Places\n- Rome\n- Paris\n- Milan", "## Places\n- Milan\n- Paris\n- Rome"]),
        (SHARED, SHARED, "- Rome", True),
        (SHARED, SHARED.replace("Milan", "Lyon"), "- Rome", True),
        (SHARED.replace("Kept\n- Milan", "Kept\u2028- Milan"), SHARED.replace("Milan", "Lyon"), "- Rome", False),
        *((f"- A{sep}- B\n- Rome", f"- A{other}- B\n- Rome", "- Rome", False)
          for sep in SEPARATORS for other in SEPARATORS + "\n" if other != sep),
        *((f"## Places\n- Paris\n- Old{sep}- Keep\n- Rome", "## Places\n- Lyon\n- Old\n- Keep\n- Rome",
          "- Rome", False) for sep in SEPARATORS),
        *((SHARED, SHARED.replace(old, new), "- Rome", False) for old, new in [("Places", "Cities"), ("Work", "Jobs")]),
        *((card, card.replace("Milan", "Venice"), "- Paris\u2028- Rome", True) for card in [
            "## Places\n- Paris\u2028- Rome\n- Untouched\n- Paris\n- Rome\n- Milan",
            "## Intro\n- Milan\n## Places\n- Paris\u2028- Rome\n- Untouched\n- Paris\n- Rome",
            "## Places\n- Paris\u2028- Rome\n- Untouched\n## Work\n- Paris\n- Rome\n- Milan",
            "## Places\n- Paris\n- Rome\n- Original\n- Paris\u2028- Rome\n- Untouched\n- Milan"]),
        *((f"{root}A\u2028B\u2028C\u2028D\n- Paris\n- Rome\n{middle}\n{target}",
          f"{root}{sep.join('ABCD')}\n{target}\n{middle}\n- Paris\n- Rome", target, False)
          for target in ["- Paris\u2028- Rome"] for root, middle, sep in [
              ("", "- Untouched", "\u2028"), ("", "- Untouched", "\n"), ("## A\n", "## B", "\u2028")]),
        ("# Trips\u2028- Paris\u2029- Rome\u2028- Kept\n- Paris\u2028- Rome\n- End",
         "# Trips\n- Paris\u2028- Rome\n- Kept\n- Paris\n- Rome\n- Changed", "- Paris\u2028- Rome", False),
        ("- Rome\n- A\u2028- B\u2028- C", "- Rome\n- A\n- B\n- Changed", "- Rome", False),
        *((card, card.replace(sep, br).replace(old, "Changed"), "- Rome", expected_current)
          for sep in SEPARATORS for card in [f"## Places\n- Rome\n- A{sep}- B{sep}- C\n- End"]
          for br, old, expected_current in [(sep, "End", True), (sep, "C", False), ("\n", "End", False), ("\n", "C", False)]),
        *((card, card.replace("North", "Changed"), "- Rome", True) for indent in ["  ", "    "]
          for card in [f"- Home\n{indent}- North\n{indent}- Kept\n{indent}- Rome"]),
        *((card, card.replace(old, new), target, True) for card, old, new, target in [
            ("## Places\n- Rome\n- Keep\n- Stay\n- Old", "Old", "New", "- Rome"),
            ("## Places\n- Rome\n- Keep\n- End\n## Work\n- Old\n- Rome\u2028- Keep", "Old", "New", "- Rome\n"),
            ("## Work\n- A\n## Places\n- Paris\u2028- Rome\n- Keep\n- Paris\n- Rome", "- A", "- A\n- B", "- Paris\u2028- Rome"),
            ("# Doc\n## Places\n- Rome\n- Keep\n## Work\n- Paris", "Paris", "Lyon", "- Rome"),
            ("## Work\n- Old\u2028- B\n## Places\n- Keep\n- Rome\u2028- Milan\n- End\n## Other\n- Rome\n- Milan", "Old", "New", "- Rome\u2028- Milan"),
            ("## Work\n- Paris\n## Places\n- A\u2028- Rome\n- Keep\n- A\n- Rome", "Paris", "Lyon", "- A\u2028- Rome"),
            ("- X\n- Paris\u2028- Rome\n- Keep\n- Paris\n- Rome\n## Work\n- Milan", "Milan", "Berlin", "- Paris\u2028- Rome")])])
    def test_physical_line_conflict(self, card, current, target, expected_current):
        assert _replays(card, current, target) is expected_current

    @pytest.mark.parametrize("card,old,new,expected_replay", [
        ("## Places\n- A\n- B\n- Untouched\n- Rome", "- A\n", "- New\n- A\u2028", True),
        *(("## Office\n- Paris\n## Home\n- Untouched\n- Rome", "## Office\n- Paris\n## Home", prefix, ok)
          for prefix, ok in [("## Home\n- Paris", False), ("## Office\n- Lyon\n## Home", True)]),
        ("# Person\n## Places\n- Before\u2028- Home\n  - Kept\n  - Rome", "Before", "Changed", True),
        ("## Work\n- Old\n- A\u2028- Home\n  - Kept\n  - Rome", "Old", "New", True),
        ("# Alice\n## Work\n- Paris\n# Bob\n## Places\n- Kept\n- Rome", "Alice", "Bob", True),
        ("## Places\n- Home\n  - North\n- Home\n  - Kept\n  - Rome", "Home\n  - North", "Office\n  - North", True),
        ("- Office\n  - Paris\n- Home\n  - Kept\n  - Rome", "Office", "Home", True),
        ("# Alice\n## Intro\n- A" + "\u2028- B" * 4 + "\n# Bob\n## Places\n- Keep\n- Rome",
         "- A" + "\u2028- B" * 4 + "\n# Bob", "- Q\n- A" + "\u2028- B" * 4, False),
        *((bob, old, new, False) for bob in ["## Work\n- X\u2028- Y\u2028- Z\u2028- W\n# Bob\n## Places\n- Kept\n- Rome"]
          for old, new in [("# Bob\n", ""), ("# Bob", "- Other"), ("- W\n# Bob", "- Q\n- W")]),
        *(("# Alice\n- A" + (sep + "- B") * 3 + "\n# Bob\n## Places\n- Keep\n- Rome", "# Bob\n", "", False) for sep in SEPARATORS),
        ("## Intro\n## Places\n- Untouched\n- Rome", "## Places\n", "", False),
        ("# Bob\n## Places\n- Kept\n- Rome", "# Bob", "# Bob\n# Bob", False),
        ("- Home\n  - Kept\n  - Rome", "- Home", "- Home\n- Home", False),
        ("- Branch B\n- Branch A\n  - Kept\n  - Rome", "- Branch A", "  - New", False),
        ("# Person\n## Places\n- Untouched\n- Rome", "# Person\n", "", False),
        ("- Italy\n  City: A\n    - Kept\n    - Rome", "City: A", "City: B", False)])
    def test_ancestor_change(self, card, old, new, expected_replay):
        assert _replays(card, card.replace(old, new)) is expected_replay

    @pytest.mark.parametrize("card,old,new,target", [
        ("# Person\n## Work\n- Paris\u2028## Places\n- Kept\n- Rome", "## Work", "## Jobs", "- Rome"),
        (SHIFTED, "Paris", "Lyon", "- Rome"),
        ("## Places\n- Home\n  - Italy\n    - Milan\n- Work\n  - Italy\n    - Untouched\n    - Rome", "Milan", "Milan\n    - Venice", "    - Rome"),
        ("# Bob\n## Places\n- Kept\n- Rome\n- End\n# Alice\n## Work", "Alice", "Bob", "- Rome"),
        ("- Home\n  - Kept\n  - Rome\n  - End\n- Office", "Office", "Home", "- Rome"),
        ("# Bob\n## Places\n- Kept\n- Rome\n- After\n# Bob\n## Work\n# Alice\n## Notes", "Alice", "Bob", "- Rome"),
        ("- Home\n  - Kept\n  - Rome\n  - After\n- Home\n- Office", "Office", "Home", "- Rome")])
    def test_independent_branch_edit(self, card, old, new, target):
        assert _replays(card, card.replace(old, new), target=target)

    @pytest.mark.parametrize("card,search,first,stop", [
        ("## Places\n- Rome\n", "- Rome", 1, 2),
        *(("A\r\nB\r\n", *case) for case in [("A\r", 0, 1), ("\nB", 0, 2), ("B", 1, 2), ("A\r\n", 0, 2)])])
    def test_checkpoint_anchor(self, card, search, first, stop):
        anchor = inc.compute_edit_anchor(card, search)
        hashes = list(map(inc._line_hash, card.splitlines()))
        assert (anchor["start_line"], anchor["end_line"], anchor["line_hashes"]) == (first, stop, hashes)
        assert inc._edit_anchor_matches(card, (start := card.index(search), start + len(search)), anchor)

    @pytest.mark.parametrize("prefix,indented,section", [
        ("## Intro\n", "  ## Places\n", ""),
        ("## Work\n", "  # Person\n", "## Places\n"), ("# Person\n### Work\n", "  ## Home\n", "### Places\n")])
    def test_indented_content_replay(self, prefix, indented, section):
        card = prefix + indented + section + "- Untouched\n- Rome"
        current, anchor = card.replace(indented, ""), inc.compute_edit_anchor(card, "- Rome")
        assert [r[0] for r in anchor["logical_heading"]] == inc.append_heading_anchor(current)[0]
        assert inc._edit_anchor_matches(current, (current.index("- Rome"), len(current)), anchor)

    def test_cross_parent_heading_conflict(self):
        card = "# A\n## Home\n- Paris\n# B\n## Home\n- Untouched\n- Rome"
        current = "# A\n## Other\n# B\n## Home\n- Paris\n- Untouched\n- Rome"
        anchor, hashes = inc.compute_edit_anchor(card, "- Rome"), list(map(inc._line_hash, current.splitlines()))
        assert inc._all_lcs_alignments_include_pairs(anchor["line_hashes"], hashes, [(4, 3)]) is False
        assert inc._edit_anchor_matches(current, (current.index("- Rome"), len(current)), anchor) is False

    @pytest.mark.parametrize("depth, inner", [(0, False), (100, False), (100, True)])
    def test_replay_reversed_frequent_lines(self, depth, inner):
        prefix, indent = "".join("  " * i + f"- {i}\n" for i in range(depth)) or "## Places\n", "  " * depth
        groups = [f"{indent}- Place {i}\n" * 400 for i in range(100)]
        parent, indent = (f"{indent}- Europe\n" if inner else ""), indent + "  " * inner
        tail = f"{parent}{indent}- Italy\n{indent}- Rome"
        card, current = (prefix + "".join(order) + tail for order in (groups, reversed(groups)))
        assert len((anchor := inc.compute_edit_anchor(card, "- Rome"))["edit_parents"]) == depth + inner
        start = process_time()
        assert inc._edit_anchor_matches(current, (current.index("- Rome"), len(current)), anchor)
        assert process_time() - start < 30

    def test_replay_reversed_distinct_lines(self):
        right = (lines := [f"- Place {i}" for i in range(5000)])[::-1]
        card, current = ("\n".join(["## Places", *seq, "- Italy", "- Rome"]) for seq in (lines, right))
        assert _replays(card, current)

    @pytest.mark.parametrize("root,in_work", [("", False), ("# Person\n", False), ("# Person\n", True)])
    def test_replay_after_earlier_section_edit_over_pair_budget(self, root, in_work):
        work, places = root + "## Work\n- Office\n", "## Places\n- Rome\n- Untouched\n"
        card = work + ("- Paris\n" * 224 + places if in_work else places + "- Paris\n" * 224)
        assert _replays(card, card.replace("- Office", "- Studio"))

    @pytest.mark.parametrize("marker,indent,extra", [
        ("##", "", ""), ("##", "", "- New\n"),
        ("-", "  ", "")])
    def test_repeated_context_ancestor_conflict(self, marker, indent, extra):
        tail = f"{indent}- Untouched\n{indent}- Rome"
        base = f"- X\n{marker} Office\n{indent}- Paris\n- X\n{marker} Home\n{tail}"
        current = f"- X\n{marker} Home\n{indent}- Paris\n{extra}{indent}- X\n{tail}"
        assert _replays(base, current, indent + "- Rome") is False

    @pytest.mark.parametrize("prefix,middle", [("- Paris\n" * 224, ""), ("", "- Paris\n" * 224), ("", "  - Paris\n" * 224)])
    def test_outer_parent_replacement_over_pair_budget(self, prefix, middle, monkeypatch):
        target, tail = "    - Rome", "  - Italy\n    - Untouched\n    - Rome"
        base = f"{prefix}- Office\n  - Lyon\n{middle}- Home\n{tail}"
        current = f"{prefix}- Home\n  - Lyon\n{middle}{tail}"
        anchor = inc.compute_edit_anchor(base, target)
        step = {"tool": "edit_memory", "input": {"search": target, "replacement": "    - Milan"}, "anchor": anchor}
        candidate = SimpleNamespace(metadata={inc.INCREMENTAL_REPLAY_KEY: [step]})
        monkeypatch.setattr(inc, "fast_target_identity_matches", lambda *_: True)
        node = SimpleNamespace(content=current, metadata={"version": 2})
        assert inc.replay_fast_incremental_candidate(candidate, node, None, None) is None

    @pytest.mark.parametrize("card,key,value", [
        ("# Person\n## Places\u2028- Rome\n- Untouched\n- Berlin", "logical_heading", [["# Person", 0], ["## Places", 1]]),
        ("## Places\n- Home\u2028  - Rome\n  - Untouched\n  - Berlin", "edit_parents", [[1, 0, "- Home"]])])
    def test_edit_after_shared_line(self, card, key, value):
        target = "- Berlin"
        anchor, current = inc.compute_edit_anchor(card, target), card.replace("Rome", "Lyon")
        assert anchor[key] == value
        assert inc._edit_anchor_matches(current, (current.index(target), len(current)), anchor)

    def test_multiline_edit_parent(self):
        card = "## Places\n- Home\n  - Untouched\n\n  - Rome"
        assert inc.compute_edit_anchor(card, "\n  - Rome")["edit_parents"] == [[1, 0, "- Home"]]

    def test_deep_edit_anchor(self):
        card = "\n".join("  " * i + f"- Level {i}" for i in range(100))
        anchor = inc.compute_edit_anchor(card, "- Level 99")
        assert inc.LogicalAnchor.decode(anchor).parents == inc._edit_parent(card.splitlines(), 99, 100)
        assert len(json.dumps(anchor["edit_parents"])) < len(card)
        assert anchor["edit_parents"] == [[i, 2 * i, f"- Level {i}"] for i in range(99)]
        assert inc._edit_anchor_matches(card, (card.index("- Level 99"), len(card)), json.loads(json.dumps(anchor)))

    @pytest.mark.parametrize("body,indent", [
        *(("## Places\n- Home\n" + body, indent) for body, indent in [
            ("  - Milan", "  "), ("    - Milan", "  "), ("  - Italy\n    - Milan", "    ")]),
        ("- Home\n  - Milan\n" + "  - Paris\n" * 224 + "  - Italy", "    "),
        *(("- Home\n  - Milan\n" + siblings + "  - Italy\n    - Cities", "      ")
          for siblings in ["  - Paris\n" * 224, "  - Paris\n  - Lyon\n" * 159])])
    def test_isolated_sibling_edit(self, body, indent):
        card = f"{body}\n{indent}- Untouched\n{indent}- Rome"
        assert _replays(card, card.replace("Milan", "Venice"), target=indent + "- Rome")

    @pytest.mark.parametrize("sibling", ["", "  - Berlin\n"], ids=["insert", "insert-and-rename"])
    def test_large_sibling_insertion_before_repeated_lines(self, sibling):
        prefix, suffix = "- Home\n  - Milan\n", "  - Paris\n" * 224 + f"{sibling}  - Italy\n    - Untouched\n    - Rome"
        extras = "".join(f"  - Extra {i}\n" for i in range(257))
        assert _replays(prefix + suffix, prefix + extras + suffix.replace("Berlin", "Munich"), target="    - Rome")

    def test_replay_after_repeated_sibling_insertion_and_swap(self):
        siblings, tail = "  - Paris\n" * 224, "  - Italy\n    - Untouched\n    - Rome"
        card = "- Home\n  - Milan\n" + siblings + "  - Berlin\n" + tail
        current = "- Home\n" + "  - Berlin\n" * 514 + siblings + "  - Milan\n" + tail
        assert _replays(card, current, target="    - Rome")

    @pytest.mark.parametrize("prefix", ["", "- Office\n  - Paris\n  - Lyon\n"])
    def test_deep_replay_with_edits_flanking_repeated_siblings(self, prefix):
        card = prefix + "- Home\n  - Milan\n" + "  - Paris\n  - Lyon\n" * 159
        card += "  - Berlin\n  - Italy\n    - Cities\n      - Untouched\n      - Rome"
        assert _replays(card, card.replace("Milan", "Venice").replace("Berlin", "Munich"), target="      - Rome")

    @pytest.mark.parametrize("before,after,replay", [
        ("# ", "#", True), ("## Other\n- X\n## Intro", "## Other\n## Intro\n- New", True),
        ("- Office\n  - Paris\n- Home", "- Home\n  - Paris", False),
        ("- Home\n  - Paris\n- Home", "- Home\n  - Paris", False),
        ("- Home\n  - Paris", "- Home\n  - Lyon", True), ("- Home\n  - Paris", "- New\n- Home\n  - Paris", True)])
    def test_parent_mapping(self, before, after, replay):
        indent = "" if before.startswith("#") else "  "
        tail = f"\n{indent}- Untouched\n{indent}- Rome"
        assert _replays(before + tail, after + tail, target=indent + "- Rome") is replay

    def test_replay_with_frequent_line_after_reversed_unique_lines(self):
        items, repeated, tail = [f"- Place {i}\n" for i in range(1000)], "- Paris\n" * 9000, "- Untouched\n- Rome"
        card = "## Places\n" + "".join(items) + repeated + "- Milan\n- Lyon\n" + tail
        current = "## Places\n" + "".join(reversed(items)) + repeated + "- Lyon\n- Milan\n" + tail
        anchor, start = inc.compute_edit_anchor(card, "- Rome"), process_time()
        assert inc._edit_anchor_matches(current, (current.index("- Rome"), len(current)), anchor)
        assert process_time() - start < 10

    @pytest.mark.parametrize("card,old,new,target,replay", [
        ("## Places\n- Milan\n- North\n- Rome\n- South\n- Naples", "Milan", "Venice", "- Rome", True),
        *(("- Home\n  - Milan\n" + "  - Paris\n" * 224 + "  - North\n  - Rome\n  - South\n  - Naples", old, new, "  - Rome", ok)
          for old, new, ok in [("Milan", "Venice", True), ("North", "Northwest", False)])])
    def test_flanking_edits(self, card, old, new, target, replay):
        assert _replays(card, card.replace(old, new).replace("Naples", "Bari"), target=target) is replay
