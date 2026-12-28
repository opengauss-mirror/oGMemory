"""Exact LCS scores and sparse memory use."""

import tracemalloc

from extraction import _exact_lcs as lcs


def test_sparse_reversed_lines():
    assert lcs._exact_lcs_len("HXHX", "XHXH", forbid=(2, 1)) == 3
    right = (lines := [f"- Place {i}" for i in range(5000)])[::-1]
    tracemalloc.start()
    try:
        assert lcs._bitparallel_lcs_len(lines, right) == 1
        assert tracemalloc.get_traced_memory()[1] < 300 * len(lines)
    finally:
        tracemalloc.stop()


def test_lcs_candidate_scores():
    for a, b in [("AABA", "AABA"), ("ABAB", "BAB"), ("AB", "AAB"), ("ABBA", "ACBA")]:
        for t in range(len(b)):
            fwd, bwd = lcs._lcs_prefix(a, b[:t]), lcs._lcs_prefix(a[::-1], b[t + 1:][::-1])
            for i, symbol in enumerate(a):
                if symbol == b[t]:
                    assert 1 + fwd(i) + bwd(len(a) - i - 1) == lcs._lcs_through(a, b, i, t)
