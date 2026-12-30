"""VX-2. Compare MCP fact retrieval on isolated, turn-level LoCoMo indexes."""

import argparse
import copy
import hashlib
import json
import re
from dataclasses import asdict
from functools import lru_cache
from importlib.metadata import version
from pathlib import Path
from statistics import mean
from types import SimpleNamespace
from unittest.mock import patch

from nltk.stem import PorterStemmer

from benchmarks.swebench.prepare import digest
from core.models import ContextNode, RequestContext, RetrievalConfig
from providers.unified_config import OgMemConfig
from retrieval.bm25_index import Bm25Document, Bm25Index
from retrieval.context_reader import ContextReader
from retrieval.pipeline import RetrievalPipeline
from retrieval.query_planner import QueryPlanner
from retrieval.result_ranker import ResultRanker
from retrieval.seed_retriever import SeedRetriever
from server import mcp_tools
from service.api import ReadAPI

if __package__:
    from .records import build_hash, checked, ref, seal, source_hash
else:  # Same runner, product imports from the selected PYTHONPATH.
    from records import build_hash, checked, ref, seal, source_hash


ROLES = ("baseline", "candidate")
CRITERION = "identical-assignments-rankings-and-payloads-v1"

# No corpus downloads or network during the regression. Only tokenization is replaced.
STEM = lru_cache(maxsize=32768)(PorterStemmer().stem)


def tokenize(text):
    return [STEM(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1]


def _canonical_bm25_snapshot(raw):
    """Project BM25 state onto the versioned VX-2 comparison schema."""
    scoring = raw.get("scoring")
    if scoring is not None:
        doc_freqs = [
            sorted((str(term), int(count)) for term, count in (freq.items() if isinstance(freq, dict) else freq))
            for freq in scoring["doc_freqs"]
        ]
        idf_items = scoring["idf"].items() if isinstance(scoring["idf"], dict) else scoring["idf"]
        scoring = {
            "corpus_size": int(scoring["corpus_size"]),
            "avgdl": float(scoring["avgdl"]),
            "doc_len": [int(n) for n in scoring["doc_len"]],
            "doc_freqs": doc_freqs,
            "idf": sorted((str(term), float(weight)) for term, weight in idf_items),
            "k1": float(scoring["k1"]),
            "b": float(scoring["b"]),
            "epsilon": float(scoring["epsilon"]),
        }
    return {
        "rebuild_count": int(raw["rebuild_count"]),
        "dirty": bool(raw["dirty"]),
        "ids": list(raw["ids"]),
        "metas": copy.deepcopy(raw["metas"]),
        "texts": list(raw["texts"]),
        "tokenized": [list(tokens) for tokens in raw["tokenized"]],
        "scoring": scoring,
    }


def _bm25_snapshot(index):
    """Read a materialized BM25 snapshot, isolating legacy baseline private layout."""
    if callable(getattr(index, "snapshot", None)):
        return _canonical_bm25_snapshot(index.snapshot())
    with index._lock:
        index._ensure_built()
        bm25 = index._bm25
        raw = {
            "rebuild_count": index._rebuild_count,
            "dirty": index._dirty,
            "ids": list(index._ids),
            "metas": index._metas,
            "texts": list(index._texts),
            "tokenized": index._tokenized,
            "scoring": None if bm25 is None else {
                "corpus_size": bm25.corpus_size, "avgdl": bm25.avgdl, "doc_len": bm25.doc_len,
                "doc_freqs": bm25.doc_freqs, "idf": bm25.idf,
                "k1": bm25.k1, "b": bm25.b, "epsilon": bm25.epsilon,
            },
        }
        return _canonical_bm25_snapshot(raw)


def build(sample_id, conversation):
    ctx = RequestContext("locomo", sample_id, "eval", sample_id, "vx2")
    nodes, ids, docs = {}, {}, []
    for turns in conversation.values():
        if not isinstance(turns, list):
            continue
        for msg in turns:
            key = f"turn-{len(ids)}"
            ids[key] = msg["dia_id"]
            uri = f"ctx://{ctx.account_id}/users/{sample_id}/memories/events/{key}"
            text = f"{msg['speaker']} {msg['text']}"
            meta = dict(uri=uri, category="event", context_type="MEMORY", level=2,
                        owner_space=ctx.user_space_name(), abstract=text[:200])
            nodes[uri] = ContextNode(**meta, overview="", content=text)
            docs.append(Bm25Document(key, text, {**meta, "account_id": ctx.account_id, "has_content": True}))
    index = Bm25Index()
    index.bulk_upsert(docs)
    # Materialize the BM25 scoring state before registration and observe every search read.
    def snapshot():
        state = _bm25_snapshot(index)
        return dict(memory=digest([ids, [asdict(node) for node in nodes.values()]]),
                    index=dict(generation=state["rebuild_count"], sha256=digest(state)))

    initial_state = _bm25_snapshot(index)
    initial_index = dict(generation=initial_state["rebuild_count"], sha256=digest(initial_state))
    read_state = {"observed": set(), "mismatches": 0}
    raw_search = index.search

    def checked_search(*args, **kwargs):
        if _bm25_snapshot(index) != initial_state:
            read_state["mismatches"] += 1
            raise ValueError("LoCoMo read view changed")
        read_state["observed"].add((initial_index["generation"], initial_index["sha256"]))
        return raw_search(*args, **kwargs)

    index.search = checked_search
    reader = ContextReader(SimpleNamespace(read_node=lambda uri, ctx: nodes[uri]))
    config = RetrievalConfig(hybrid_enabled=True, semantic_weight=0, expand_hierarchy=False,
                             hotness_alpha=0, lexical_top_k=50)
    ready = SimpleNamespace(ensure_ready=lambda context, spaces: index.doc_count == len(nodes))
    pipeline = RetrievalPipeline(
        QueryPlanner(config), SeedRetriever(None, None, config, index, ready),
        None, ResultRanker(config), config, context_reader=reader,
    )
    api = ReadAPI(pipeline, reader, config)
    service = SimpleNamespace(_cfg=OgMemConfig(), get_read_api=lambda: api)
    flags = ("feedback_observation_enabled", "utility_reranking_enabled", "step_hints_enabled",
             "memory_confidence_enabled", "content_revision_enabled")
    switches = {flag: getattr(service._cfg, flag) for flag in flags}
    if any(switches.values()):
        raise ValueError("VX-2 requires all evolution features off")

    return ctx, service, ids, snapshot, read_state, switches, asdict(config)


def metrics(rows):
    scored = [r for r in rows if r["evidence"]]
    result = {"assigned": len(rows), "scored": len(scored), "unscored": len(rows) - len(scored)}
    if scored:
        result.update(hit_at_10=mean(r["recall"] > 0 for r in scored),
                      recall_at_10=mean(r["recall"] for r in scored),
                      mrr_at_10=mean(r["rr"] for r in scored))
    return result


def compare(before, after):
    if len(before) != len(after) or not before:
        raise ValueError("unpaired assignment counts")
    changed, ranked = [], []
    for a, b in zip(before, after, strict=True):
        if any(a[key] != b[key] for key in ("id", "category", "evidence")):
            raise ValueError("unpaired question or labels")
        if a["payload_hash"] != b["payload_hash"]:
            changed.append(a["id"])
        if a["retrieved"] != b["retrieved"]:
            ranked.append(a["id"])
    return {"paired": len(before), "changed_rankings": len(ranked), "changed_payloads": len(changed),
            "ranking_changes": ranked, "payload_changes": changed}


@patch("retrieval.bm25_index._tokenize", tokenize)
def collect(path, batch, comparison, role, *, execute):
    """Derive launch and read evidence independently in registration and execution."""
    if not batch.strip() or not comparison.strip() or role not in ROLES:
        raise ValueError("batch, comparison and role are required")
    raw = path.read_bytes()
    data = json.loads(raw)
    memory, indexes, rows = {}, {}, []
    turns = 0
    policy = None
    top_k = 10
    for sample in data:
        sid = sample["sample_id"]
        if sid in memory:
            raise ValueError("duplicate conversation")
        ctx, service, ids, snapshot, read_state, switches, config = build(sid, sample["conversation"])
        effective = dict(switches=switches, retrieval=config, top_k=top_k, types=["event"],
                         response_chars=mcp_tools.configured_max_response_chars(service))
        if policy is not None and policy != effective:
            raise ValueError("changing runtime policy")
        policy = effective
        loaded = snapshot()
        memory[sid], indexes[sid] = loaded["memory"], loaded["index"]
        valid = set(ids.values())
        turns += len(ids)
        if not execute:
            continue
        for i, qa in enumerate(sample["qa"]):
            payload = mcp_tools.query_memory(service, query=qa["question"], request_context=ctx,
                                             types=effective["types"], top_k=top_k)
            if read_state["mismatches"]:
                raise ValueError("LoCoMo read view changed")
            retrieved = [ids[h["id"]] for h in payload["hits"]]
            # Gold is first consulted after the public tool has returned. No answer is used.
            labels = set(re.findall(r"D\d+:\d+", " ".join(qa["evidence"])))
            gold = labels & valid
            matches = [n for n, key in enumerate(retrieved, 1) if key in gold]
            rows.append({
                "id": f"{sid}/{i}", "category": qa["category"], "evidence": sorted(gold),
                "retrieved": retrieved, "payload_hash": digest({k: v for k, v in payload.items() if k != "request_id"}),
                "recall": len(set(retrieved) & gold) / len(gold) if gold else None,
                "rr": (1 / matches[0] if matches else 0) if gold else None,
            })
        expected_index = {(loaded["index"]["generation"], loaded["index"]["sha256"])}
        if (snapshot() != loaded or read_state["mismatches"]
                or (sample["qa"] and read_state["observed"] != expected_index)):
            raise ValueError("LoCoMo read view changed")
    if not policy or not turns:
        raise ValueError("empty memory snapshot")
    record = dict(
        batch=batch, comparison=comparison, role=role, group="A", build=build_hash(),
        coverage=dict(dataset=hashlib.sha256(raw).hexdigest(), conversations=len(data), turns=turns,
                      queries=sum(len(sample["qa"]) for sample in data)),
        policy=ref("event-lexical", policy), switches=switches, feedback=ref("disabled", switches),
        algorithm=dict(tokenizer="regex-porter-v1", nltk=version("nltk"), bm25=version("rank-bm25")),
        protocol=ref("VX-2", source_hash(Path(__file__).parent, ("locomo.py", "records.py"))),
        snapshots=dict(memory=ref("locomo-events", memory), index=ref("locomo-bm25", indexes)),
        criterion=CRITERION,
    )
    return record, rows


def register(path, out, batch, comparison, role):
    plan, _ = collect(path, batch, comparison, role, execute=False)
    return seal(out / role / "registration.json", plan)


def registration(out, batch, comparison):
    sides = {role: checked(out / role / "registration.json") for role in ROLES}
    for role, side in sides.items():
        row = side["data"]
        if (row["batch"], row["comparison"], row["role"], row["criterion"]) != (
                batch, comparison, role, CRITERION):
            raise ValueError("wrong batch, comparison, role or criterion")
    left, right = (side["data"] for side in sides.values())
    if left.keys() != right.keys() or any(left[k] != right[k] for k in left if k not in ("role", "build")):
        raise ValueError("incompatible comparison")
    return ref(f"{batch}/{comparison}/plan", {k: v["ref"] for k, v in sides.items()}), sides


def evaluate(path, out, batch, comparison, role):
    plan, sides = registration(out, batch, comparison)
    actual, rows = collect(path, batch, comparison, role, execute=True)
    if actual != sides[role]["data"] or not any(r["retrieved"] for r in rows):
        raise ValueError("execution differs from registration or empty workload")
    target = out / role
    run = seal(target / "run.json", dict(plan=plan, actual=actual, questions=digest(rows)))
    seal(target / "questions.json", dict(run=run, rows=rows))


def report(out, batch, comparison, *, verify_current_build=False):
    plan, sides = registration(out, batch, comparison)
    if verify_current_build:
        cand = sides["candidate"]["data"]
        expected_protocol = ref("VX-2", source_hash(Path(__file__).parent, ("locomo.py", "records.py")))
        if cand["build"] != build_hash() or cand["protocol"] != expected_protocol:
            raise ValueError("candidate registration does not match current build or protocol")
    evidence, paired = {}, []
    for role in ROLES:
        run = checked(out / role / "run.json")
        result = checked(out / role / "questions.json")
        rows = result["data"]["rows"]
        actual = run["data"]["actual"]
        if (actual != sides[role]["data"] or plan != run["data"]["plan"]
                or result["data"]["run"] != run["ref"] or digest(rows) != run["data"]["questions"]
                or len(rows) != actual["coverage"]["queries"]):
            raise ValueError("unbound result or runtime mismatch")
        evidence[role] = dict(run=run["ref"], questions=result["ref"], snapshots=actual["snapshots"],
                              build=actual["build"], factual=metrics([r for r in rows if r["category"] != 5]),
                              adversarial=metrics([r for r in rows if r["category"] == 5]),
                              nonempty=sum(bool(r["retrieved"]) for r in rows))
        paired.append(rows)
    diff = compare(*paired)
    passed = not diff["changed_rankings"] and not diff["changed_payloads"]
    result = dict(id=f"{batch}/{comparison}/VX-2", version=1, plan=plan, sides=evidence,
                  comparison=diff, criterion=CRITERION, passed=passed)
    seal(out / "report.json", result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["register", "run", "report"])
    parser.add_argument("--data", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--comparison", required=True)
    parser.add_argument("--role", choices=ROLES)
    parser.add_argument("--verify-current-build", action="store_true")
    args = parser.parse_args()
    if args.action == "report":
        summary = report(args.out, args.batch, args.comparison, verify_current_build=args.verify_current_build)
        print(summary)
        if not summary["passed"]:
            raise SystemExit(1)
    else:
        if not args.role or not args.data:
            parser.error("--role and --data are required")
        action = register if args.action == "register" else evaluate
        action(args.data, args.out, args.batch, args.comparison, args.role)
