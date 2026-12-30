"""The LoCoMo runner must not see gold, stale BM25 scoring state, or cross-batch runs."""

from types import SimpleNamespace

import pytest

from benchmarks.swebench.prepare import read_json, save_json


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
    from benchmarks.trace_feedback.locomo import ROLES, evaluate, register, report

    path = tmp_path / "sample.json"
    save_json(path, [_sample()])
    out = tmp_path / "vx"
    for role in ROLES:
        register(path, out, "batch", "test", role)
    evaluate(path, out, "batch", "test", "baseline")
    with monkeypatch.context() as patch:
        patch.setattr("benchmarks.trace_feedback.locomo.build_hash", lambda: "different-build")
        with pytest.raises(ValueError, match="execution differs"):
            evaluate(path, out, "batch", "test", "candidate")
    evaluate(path, out, "batch", "test", "candidate")
    summary = report(out, "batch", "test", verify_current_build=True)["sides"]["baseline"]
    with monkeypatch.context() as patch:
        patch.setattr("benchmarks.trace_feedback.locomo.build_hash", lambda: "other-build")
        with pytest.raises(ValueError, match="current build"):
            report(out, "batch", "test", verify_current_build=True)
    rows = read_json(out / "baseline/questions.json")["data"]["rows"]
    with pytest.raises(ValueError):
        report(out, "other", "test")
    run = out / "candidate/run.json"
    save_json(run, read_json(out / "baseline/run.json"))
    with pytest.raises(ValueError):
        report(out, "batch", "test")
    assert len(rows) == 4
    assert [r["retrieved"] for r in rows] == [["D1:1"], ["D1:1"], ["D1:1"], []]
    assert summary["factual"]["scored"] == 2
    assert summary["factual"]["hit_at_10"] == 0.5
    assert summary["factual"]["recall_at_10"] == 0.25
    assert summary["factual"]["mrr_at_10"] == 0.5
    assert summary["factual"]["unscored"] == 1


def test_bm25_scoring_mutation_rejected_even_on_single_zero_hit_query(tmp_path, monkeypatch):
    from benchmarks.trace_feedback import locomo

    path = tmp_path / "sample.json"
    save_json(path, [_sample()])
    out = tmp_path / "vx"
    for role in locomo.ROLES:
        locomo.register(path, out, "batch", "test", role)
    locomo.evaluate(path, out, "batch", "test", "baseline")

    orig_build = locomo.build

    def mutated_idf_build(sid, conv):
        ctx, service, ids, snapshot, read_state, switches, config = orig_build(sid, conv)
        bm25 = service.get_read_api()._pipeline.seed_retriever.bm25_index
        bm25._bm25.idf["holiday"] = 99.0
        return ctx, service, ids, snapshot, read_state, switches, config

    with monkeypatch.context() as patch:
        patch.setattr(locomo, "build", mutated_idf_build)
        with pytest.raises(ValueError, match="execution differs|read view changed"):
            locomo.evaluate(path, out, "batch", "test", "candidate")

    # Mutate IDF ONLY on the single zero-hit query and restore immediately after -> still rejected.
    orig_query = locomo.mcp_tools.query_memory

    def single_query_tamper(service, **kwargs):
        if kwargs.get("query") != "unmatchedterm":
            return orig_query(service, **kwargs)
        bm25 = service.get_read_api()._pipeline.seed_retriever.bm25_index
        saved = bm25._bm25.idf["holiday"]
        bm25._bm25.idf["holiday"] = 99.0
        try:
            return orig_query(service, **kwargs)
        finally:
            bm25._bm25.idf["holiday"] = saved

    with monkeypatch.context() as patch:
        patch.setattr(locomo.mcp_tools, "query_memory", single_query_tamper)
        with pytest.raises(ValueError, match="read view changed"):
            locomo.evaluate(path, out, "batch", "test", "candidate")


def test_bm25_snapshot_compat_and_schema_isolation():
    from benchmarks.trace_feedback.locomo import _bm25_snapshot, _canonical_bm25_snapshot, tokenize
    from retrieval.bm25_index import Bm25Document, Bm25Index

    index = Bm25Index()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("retrieval.bm25_index._tokenize", tokenize)
        index.bulk_upsert([Bm25Document("t0", "Jasmine railway", {"uri": "ctx://a/t0", "tags": ["x"]})])
        public = _bm25_snapshot(index)
        legacy = SimpleNamespace(
            _lock=index._lock, _ensure_built=index._ensure_built, _bm25=index._bm25,
            _rebuild_count=index._rebuild_count, _dirty=index._dirty,
            _ids=index._ids, _metas=index._metas, _texts=index._texts, _tokenized=index._tokenized,
        )
        assert _bm25_snapshot(legacy) == public
        # Extra future diagnostic fields on public snapshot do not break dual-side comparison.
        assert _canonical_bm25_snapshot({**index.snapshot(), "extra_diag": 42}) == public
        public["metas"][0]["tags"].append("mutated")
        assert index._metas[0]["tags"] == ["x"]


def test_compare_rejects_different_questions_and_reports_swapped_ranks():
    from benchmarks.trace_feedback.locomo import compare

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
    from pathlib import Path
    from benchmarks.trace_feedback import locomo
    from benchmarks.trace_feedback.records import checked

    root = Path(locomo.__file__).parent / "vx2_evidence"
    plan, sides = locomo.registration(root, "p0-master-575", "master-vs-p0")
    report = checked(root / "report.json")["data"]
    assert report["passed"] is True and report["plan"] == plan
    assert report["comparison"]["changed_rankings"] == 0 and report["comparison"]["changed_payloads"] == 0
    for role in locomo.ROLES:
        run = checked(root / role / "run.json")
        assert run["ref"] == report["sides"][role]["run"]
        assert run["data"]["plan"] == plan and run["data"]["actual"] == sides[role]["data"]
        assert sides[role]["data"]["build"] and sides[role]["data"]["protocol"]["sha256"]
