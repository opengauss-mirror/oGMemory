"""The LoCoMo runner must not see gold, stale BM25 scoring state, or cross-batch runs."""

import hashlib
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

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


@pytest.mark.parametrize("fault", ["idf", "skip", "error", "empty", "short_scores", "nan_score", "post_score_error"])
def test_zero_hit_query_requires_successful_read(tmp_path, monkeypatch, fault):
    path = tmp_path / "sample.json"
    sample = _sample()
    if fault == "empty":
        sample["qa"][-1]["question"] = "X?"
    save_json(path, [sample])
    active = False

    class FaultyBm25Index(locomo.Bm25Index):
        def bulk_upsert(self, documents):
            super().bulk_upsert(documents)
            with self._lock:
                self._ensure_built()
            raw_scores = self._bm25.get_scores
            raw_search = self.search

            def wrapped_scores(tokens):
                if active:
                    if fault == "error":
                        raise RuntimeError("failed scoring")
                    if fault == "short_scores":
                        return raw_scores(tokens)[:-1]
                    if fault == "nan_score":
                        return [float("nan"), *raw_scores(tokens)[1:]]
                return raw_scores(tokens)

            def wrapped_search(*args, **kwargs):
                hits = raw_search(*args, **kwargs)
                if active and fault == "post_score_error":
                    raise RuntimeError("post-score search failure")
                return hits

            # Wrap BEFORE _observe_searches installs checked_scores / checked_search.
            self._bm25.get_scores = wrapped_scores
            self.search = wrapped_search

    index = FaultyBm25Index()
    monkeypatch.setattr(locomo, "Bm25Index", lambda: index)
    query = locomo.mcp_tools.query_memory

    def tamper(service, **kwargs):
        nonlocal active
        if kwargs["query"] != "unmatchedterm":
            return query(service, **kwargs)
        if fault == "skip":
            return {"hits": []}
        active = True
        try:
            with monkeypatch.context() as mp:
                if fault == "idf":
                    mp.setitem(index._bm25.idf, "holiday", 99.0)
                return query(service, **kwargs)
        finally:
            active = False

    monkeypatch.setattr(locomo.mcp_tools, "query_memory", tamper)
    spec = _spec(path, candidate_build=locomo.build_hash())
    with pytest.raises(ValueError, match="BM25 scoring incomplete: c1/3"):
        locomo.collect(path, spec, "candidate", execute=True)


def test_bm25_snapshot_compat_and_schema_isolation(monkeypatch):
    from retrieval.bm25_index import Bm25Document, Bm25Index

    index = Bm25Index()
    monkeypatch.setattr("retrieval.bm25_index._tokenize", locomo.tokenize)
    index.bulk_upsert([Bm25Document("t0", "Jasmine railway", {"uri": "ctx://a/t0"})])
    public = locomo._bm25_snapshot(index)
    assert locomo._canonical_bm25_snapshot({**index.snapshot(), "extra_diag": 42}) == public
    monkeypatch.setattr(index, "snapshot", None)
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
        batch="p0-master-822-r4", comparison="master-vs-p0",
        baseline_build="a0bf57132bc3cea45342b0c3a393832be57f27bacc1d97ba5fe9337d92853f13",
        candidate_build="3573766626cc3669e0c5bb0dbde0c0f7069593916cc95a17ea09612ff7a11aec",
        dataset_sha256="79fa87e90f04081343b8c8debecb80a9a6842b76a7aa537dc9fdf651ea698ff4",
    )
    runner_hash = "208953290ed642c6feee9b336d22219276217c6775c8afa866e597b2aaee82d0"
    plan, sides = locomo.registration(root, spec, expected_protocol=ref("VX-2", runner_hash))
    report = checked(root / "report.json")["data"]
    assert report["passed"] is True and report["plan"] == plan
    assert report["comparison"]["changed_rankings"] == 0 and report["comparison"]["changed_payloads"] == 0
    for role in locomo.ROLES:
        run = checked(root / role / "run.json")
        evidence = report["sides"][role]
        assert run["ref"] == evidence["run"] and evidence["build"] == spec.builds[role]
        assert run["data"]["plan"] == plan and run["data"]["actual"] == sides[role]["data"]
        assert evidence["snapshots"] == sides[role]["data"]["snapshots"]
