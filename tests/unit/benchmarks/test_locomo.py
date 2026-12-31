"""The LoCoMo runner must not see gold, stale BM25 scoring state, or cross-batch runs."""

import hashlib
from dataclasses import replace
from pathlib import Path
from threading import Lock
from unittest.mock import Mock

import pytest
from rank_bm25 import BM25Okapi

from benchmarks.swebench.prepare import save_json
from benchmarks.trace_feedback import locomo
from benchmarks.trace_feedback.records import checked, ref


def _sample():
    return {
        "sample_id": "c1",
        "conversation": {"session_1": [
            {"speaker": "A", "dia_id": "D1:1", "text": "Jasmine railway"},
            {"speaker": "B", "dia_id": "D1:2", "text": "dinner"},
            {"speaker": "A", "dia_id": "D1:3", "text": "holiday"},
        ]},
        "qa": [
            {"category": 1, "question": "railway", "evidence": ["D1:1; D1:2"]},
            {"category": 2, "question": "railway", "answer": "dinner", "evidence": ["D1:2"]},
            {"category": 3, "question": "railway", "evidence": ["D1:99"]},
            {"category": 5, "question": "unmatchedterm", "evidence": []},
        ],
    }


def _spec(path, *, baseline_build="base", candidate_build="head"):
    return locomo.ComparisonSpec(
        batch="batch", comparison="test", baseline_build=baseline_build,
        candidate_build=candidate_build, dataset_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def test_scoring_excludes_unknown_evidence_and_keeps_all_queries(tmp_path, monkeypatch):
    path = tmp_path / "sample.json"
    save_json(path, [_sample()])
    spec = _spec(path)
    out = tmp_path / "vx"
    current = Mock(return_value="head")
    monkeypatch.setattr(locomo, "build_hash", current)
    with pytest.raises(ValueError, match="build"):
        locomo.register(path, out, spec, "baseline")
    with pytest.raises(ValueError, match="build"):
        replace(spec, baseline_build="head")
    with pytest.raises(ValueError, match="dataset"):
        locomo.register(path, out, replace(spec, dataset_sha256="wrong-dataset"), "candidate")
    for role, build in spec.builds.items():
        current.return_value = build
        locomo.register(path, out, spec, role)
    with pytest.raises(ValueError, match="build"):
        locomo.evaluate(path, out, spec, "baseline")
    # Replacing the input file with a 2-question subset must be rejected at evaluate and report.
    subset = tmp_path / "subset.json"
    save_json(subset, [{**_sample(), "qa": _sample()["qa"][:2]}])
    current.return_value = "head"
    with pytest.raises(ValueError, match="dataset"):
        locomo.evaluate(subset, out, spec, "candidate")
    for role, build in spec.builds.items():
        current.return_value = build
        locomo.evaluate(path, out, spec, role)
    with pytest.raises(ValueError, match="dataset"):
        locomo.report(out, replace(spec, dataset_sha256="wrong-dataset"))
    with pytest.raises(ValueError, match="build"):
        locomo.report(out, replace(spec, baseline_build="other"))
    with pytest.raises(ValueError, match="wrong batch"):
        locomo.report(out, replace(spec, batch="other"))
    with monkeypatch.context() as mp:
        mp.setattr(locomo, "protocol", lambda: ref("VX-2", "different"))
        with pytest.raises(ValueError, match="protocol"):
            locomo.report(out, spec)
    current.return_value = "other"
    with pytest.raises(ValueError, match="current build"):
        locomo.report(out, spec, verify_current_build=True)
    current.return_value = "head"
    summary = locomo.report(out, spec, verify_current_build=True)["sides"]["baseline"]
    rows = checked(out / "baseline/questions.json")["data"]["rows"]
    save_json(out / "candidate/run.json", checked(out / "baseline/run.json"))
    with pytest.raises(ValueError, match="unbound"):
        locomo.report(out, spec)
    assert len(rows) == 4
    assert [r["retrieved"] for r in rows] == [["D1:1"], ["D1:1"], ["D1:1"], []]
    assert summary["factual"]["scored"] == 2
    assert summary["factual"]["hit_at_10"] == 0.5
    assert summary["factual"]["recall_at_10"] == 0.25
    assert summary["factual"]["mrr_at_10"] == 0.5
    assert summary["factual"]["unscored"] == 1


def test_product_hash_covers_billing(monkeypatch):
    import billing.context

    source = Path(billing.context.__file__).resolve()
    read = Path.read_bytes
    before = locomo.build_hash()
    monkeypatch.setattr(Path, "read_bytes", lambda p: read(p) + (b"# edit" if p == source else b""))
    assert locomo.build_hash() != before


class BoundedLock:
    def __init__(self):
        self.lock = Lock()

    def __enter__(self):
        if not self.lock.acquire(timeout=1):
            pytest.fail("recursive index lock acquisition")

    def __exit__(self, *args):
        self.lock.release()


@pytest.mark.parametrize("fault", [
    "idf", "skip", "error", "empty", "short_scores", "nan_score", "post_score_error", "legacy_idf", "legacy_ok",
])
def test_zero_hit_query_requires_successful_read(tmp_path, monkeypatch, fault):
    path = tmp_path / "sample.json"
    sample = _sample()
    if fault == "empty":
        sample["qa"][-1]["question"] = "X?"
    save_json(path, [sample])
    index = locomo.Bm25Index()
    if fault.startswith("legacy_"):
        index._lock = BoundedLock()
        index.snapshot = index._snapshot_locked = None
    query = locomo.mcp_tools.query_memory
    score, search = BM25Okapi.get_scores, index.search

    def faulty_scores(model, tokens):
        scores = score(model, tokens)
        if tokens == locomo.tokenize("unmatchedterm"):
            if fault == "error":
                raise RuntimeError("failed scoring")
            if fault == "short_scores":
                return scores[:-1]
            if fault == "nan_score":
                scores[0] = float("nan")
        return scores

    def faulty_search(query, *args, **kwargs):
        hits = search(query, *args, **kwargs)
        if query == "unmatchedterm" and fault == "post_score_error":
            raise RuntimeError("post-score search failure")
        return hits

    def tamper(service, **kwargs):
        if kwargs["query"] == "unmatchedterm":
            if fault == "skip":
                return {"hits": []}
            if fault in ("idf", "legacy_idf"):
                with monkeypatch.context() as mp:
                    mp.setitem(index._bm25.idf, "holiday", 99.0)
                    return query(service, **kwargs)
        return query(service, **kwargs)

    monkeypatch.setattr(locomo, "Bm25Index", lambda: index)
    monkeypatch.setattr(BM25Okapi, "get_scores", faulty_scores)
    monkeypatch.setattr(index, "search", faulty_search)
    monkeypatch.setattr(locomo.mcp_tools, "query_memory", tamper)
    spec = _spec(path, candidate_build=locomo.build_hash())
    if fault == "legacy_ok":
        _, rows = locomo.collect(path, spec, "candidate", execute=True)
        assert rows[0]["retrieved"] == ["D1:1"] and not rows[-1]["retrieved"]
        return
    with pytest.raises(ValueError, match="BM25 scoring incomplete: c1/3"):
        locomo.collect(path, spec, "candidate", execute=True)


def test_bm25_snapshot_compat_and_schema_isolation(monkeypatch):
    index = locomo.Bm25Index()
    monkeypatch.setattr("retrieval.bm25_index._tokenize", locomo.tokenize)
    index.bulk_upsert([locomo.Bm25Document("t0", "Jasmine railway", {"uri": "ctx://a/t0"})])
    public = locomo._bm25_snapshot(index)
    assert locomo._canonical_bm25_snapshot({**index.snapshot(), "extra_diag": 42}) == public
    index.snapshot = index._snapshot_locked = None
    assert locomo._bm25_snapshot(index) == public


def test_compare_rejects_different_questions_and_reports_swapped_ranks():
    compare = locomo.compare
    row = {"id": "c1/0", "retrieved": ["D1:1", "D1:2"], "payload_hash": "a",
           "evidence": ["D1:1"], "category": 1}
    assert compare([row], [row])["changed_rankings"] == 0
    changed = {**row, "retrieved": ["D1:2", "D1:1"], "payload_hash": "b"}
    assert compare([row], [changed])["changed_rankings"] == 1
    with pytest.raises(ValueError):
        compare([row], [{**row, "id": "c1/1"}])
    payload_only = compare([row], [{**row, "payload_hash": "b"}])
    assert payload_only["changed_payloads"] == 1 and not payload_only["changed_rankings"]


def test_vx2_evidence_receipts_verify_frozen_batch():
    root = Path(locomo.__file__).parent / "vx2_evidence"
    spec = locomo.ComparisonSpec(
        batch="p0-master-822-r5", comparison="master-vs-p0",
        baseline_build="b4b0dcc5431b5c6902f53aed40e5410d9400711726a2cd88d10a2954841ac7ca",
        candidate_build="5aff58a39c3efd50e36df6752e4d022b8a6ab54421b0ccf72c0cb1aa58996cef",
        dataset_sha256="79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4",
    )
    runner_hash = "988fd26b6e6aa24bc6d7fa3cedf3a6d5fa3359e0355c45d5cfe53ee9068f517e"
    plan, sides = locomo.registration(root, spec, expected_protocol=ref("VX-2", runner_hash))
    receipt = checked(root / "report.json")
    assert receipt["ref"]["sha256"] in (root.parent / "VX2.md").read_text(encoding="utf-8")
    report = receipt["data"]
    assert report["passed"] is True and report["plan"] == plan
    assert report["comparison"]["changed_rankings"] == 0 and report["comparison"]["changed_payloads"] == 0
    for role in locomo.ROLES:
        run = checked(root / role / "run.json")
        evidence = report["sides"][role]
        assert run["ref"] == evidence["run"] and evidence["build"] == spec.builds[role]
        assert run["data"]["plan"] == plan and run["data"]["actual"] == sides[role]["data"]
        assert evidence["snapshots"] == sides[role]["data"]["snapshots"]
