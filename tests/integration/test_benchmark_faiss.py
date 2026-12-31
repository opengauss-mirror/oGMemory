# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Check the FAISS benchmark's independent reference and update validation."""

from argparse import Namespace

import numpy as np
import pytest

from scripts.benchmark_faiss import _recall_at_10, benchmark


def test_recall_accepts_ties_only_for_remaining_slots():
    scores = np.array([1.0] + [0.5] * 10 + [0.0])
    uris = list("abcdefghijkl")
    assert _recall_at_10(scores, uris, set("abcdefghij")) == 1.0
    assert _recall_at_10(scores, uris, set("acdefghijk")) == 1.0
    assert _recall_at_10(scores, uris, set("bcdefghijk")) == 0.9  # Missed the best.
    assert _recall_at_10(scores, uris, set("abcdefghil")) == 0.9  # Below cutoff.


def test_recall_uses_available_candidates_for_small_scopes():
    assert _recall_at_10(np.array([1.0, 0.0]), ["a", "b"], {"a"}) == 0.5


@pytest.mark.integration
def test_benchmark_handles_many_equal_cosine_scores(tmp_path):
    pytest.importorskip("faiss")
    args = Namespace(rows=256, dimension=1, queries=3, seed=42)
    result = benchmark(args, str(tmp_path))
    assert result["recall_at_10_vs_numpy"] == 1.0


@pytest.mark.integration
def test_benchmark_detects_missing_update(tmp_path, monkeypatch):
    pytest.importorskip("faiss")
    from providers.vector_index.faiss_index import FaissVectorIndex

    upsert = FaissVectorIndex.upsert

    def skip_replacement(index, records):
        if len(records) > 1:
            return upsert(index, records)

    monkeypatch.setattr(FaissVectorIndex, "upsert", skip_replacement)
    args = Namespace(rows=256, dimension=1, queries=3, seed=42)
    with pytest.raises(RuntimeError, match="updated record missing"):
        benchmark(args, str(tmp_path))
