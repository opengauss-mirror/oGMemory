"""Shared legacy checkpoint workload for functional and CPU checks."""

from time import process_time

from extraction import incremental_edit as inc


def replay_inputs():
    tail = "".join(("  " * i + "- P\n") * 2 for i in range(48)) + "  " * 48 + "- Rome"
    a, b = "- A\n" * 11_874, "- B\n" * 11_874
    card, current = (prefix + "- Keep\n" + tail for prefix in (a + b, b + a))
    assert len(card) == 99_997
    anchor = inc.compute_edit_anchor(card, "- Rome")
    parents = anchor.pop("edit_parents")
    assert len(parents) == 48
    anchor.pop("line_split")
    anchor.update(headings=[], heading_occurrence=0, heading_count=0)
    return current, (len(current) - 6, len(current)), anchor


if __name__ == "__main__":
    current, span, anchor = replay_inputs()
    begin = process_time()
    matched = inc._edit_anchor_matches(current, span, anchor)
    elapsed = process_time() - begin
    if not matched:
        raise AssertionError("Timed checkpoint replay did not match")
    print(elapsed)
