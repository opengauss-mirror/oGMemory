"""The LoCoMo runner must not see gold, stale BM25 scoring state, or cross-batch runs."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from benchmarks.swebench.prepare import save_json
from benchmarks.trace_feedback import locomo
from benchmarks.trace_feedback.records import checked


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


def test_scoring_excludes_unknown_evidence_and_keeps_all_queries(tmp_path, monkeypatch):
    path = tmp_path / "sample.json"
    save_json(path, [_sample()])
    out = tmp_path / "vx"
    builds = {"baseline": "base", "candidate": "head"}
    args = (out, "batch", "test")
    current = Mock(return_value="head")
    monkeypatch.setattr(locomo, "build_hash", current)
    with pytest.raises(ValueError, match="build"):
        locomo.register(path, *args, "baseline", builds)
    with pytest.raises(ValueError, match="build"):
        locomo.register(path, *args, "baseline", dict.fromkeys(builds, "head"))
    for role in builds:
        current.return_value = builds[role]
        locomo.register(path, *args, role, builds)
    with pytest.raises(ValueError, match="build"):
        locomo.evaluate(path, *args, "baseline", builds)
    for role in builds:
        current.return_value = builds[role]
        locomo.evaluate(path, *args, role, builds)
    with pytest.raises(ValueError, match="build"):
        locomo.report(*args, {**builds, "baseline": "other"})
    with pytest.raises(ValueError, match="wrong batch"):
        locomo.report(out, "other", "test", builds)
    current.return_value = "other"
    with pytest.raises(ValueError, match="current build"):
        locomo.report(*args, builds, verify_current_build=True)
    current.return_value = "head"
    summary = locomo.report(*args, builds, verify_current_build=True)["sides"]["baseline"]
    rows = checked(out / "baseline/questions.json")["data"]["rows"]
    save_json(out / "candidate/run.json", checked(out / "baseline/run.json"))
    with pytest.raises(ValueError, match="unbound"):
        locomo.report(*args, builds)
    assert len(rows) == 4
    assert [r["retrieved"] for r in rows] == [["D1:1"], ["D1:1"], ["D1:1"], []]
    assert summary["factual"]["scored"] == 2
    assert summary["factual"]["hit_at_10"] == 0.5
    assert summary["factual"]["recall_at_10"] == 0.25
    assert summary["factual"]["mrr_at_10"] == 0.5
    assert summary["factual"]["unscored"] == 1


@pytest.mark.parametrize("fault", ["idf", "skip", "error"])
def test_zero_hit_query_requires_successful_read(tmp_path, monkeypatch, fault):
    path = tmp_path / "sample.json"
    save_json(path, [_sample()])
    query = locomo.mcp_tools.query_memory

    def tamper(service, **kwargs):
        if kwargs["query"] != "unmatchedterm":
            return query(service, **kwargs)
        if fault == "skip":
            return {"hits": []}
        index = service.get_read_api()._pipeline.seed_retriever.bm25_index
        with monkeypatch.context() as mp:
            if fault == "idf":
                mp.setitem(index._bm25.idf, "holiday", 99.0)
            else:
                mp.setattr(index._bm25, "get_scores", Mock(side_effect=RuntimeError("failed search")))
            return query(service, **kwargs)

    monkeypatch.setattr(locomo.mcp_tools, "query_memory", tamper)
    builds = {"baseline": "base", "candidate": locomo.build_hash()}
    with pytest.raises(ValueError, match="read view changed"):
        locomo.collect(path, "batch", "test", "candidate", builds, execute=True)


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
    builds = {
        "baseline": "4add0ac5e97af2ad5aab50e5cd0ccbda42de0f96dbb24e129fd4fb398b662b81",
        "candidate": "042796a1e60262c23711afd1a5036fde5b6d6a2b63be5f9361cbc8cff714ade0",
    }
    plan, sides = locomo.registration(root, "p0-master-822", "master-vs-p0", builds)
    report = checked(root / "report.json")["data"]
    assert report["passed"] is True and report["plan"] == plan
    assert report["comparison"]["changed_rankings"] == 0 and report["comparison"]["changed_payloads"] == 0
    for role in locomo.ROLES:
        run = checked(root / role / "run.json")
        evidence = report["sides"][role]
        assert run["ref"] == evidence["run"] and evidence["build"] == builds[role]
        assert run["data"]["plan"] == plan and run["data"]["actual"] == sides[role]["data"]
        assert evidence["snapshots"] == sides[role]["data"]["snapshots"]
