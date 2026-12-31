"""VX-2. Compare MCP fact retrieval on isolated, turn-level LoCoMo indexes."""

import argparse
import copy
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import lru_cache
from importlib.metadata import version
from math import isfinite
from pathlib import Path
from statistics import mean
from threading import local
from types import SimpleNamespace
from unittest.mock import patch

from nltk.stem import PorterStemmer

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
    from .records import build_hash, checked, digest, ref, seal, source_hash
else:  # Same runner, product imports from the selected PYTHONPATH.
    from records import build_hash, checked, digest, ref, seal, source_hash


ROLES = ("baseline", "candidate")
CRITERION = "identical-assignments-rankings-and-payloads-v1"

# No corpus downloads or network during the regression. Only tokenization is replaced.
STEM = lru_cache(maxsize=32768)(PorterStemmer().stem)


def tokenize(text):
    return [STEM(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1]


def _canonical_bm25_snapshot(raw):
    """Select VX-2 fields. digest() sorts mapping keys when hashing the snapshot."""
    state = {k: raw[k] for k in ("rebuild_count", "dirty", "ids", "metas", "texts", "fields", "tokenized")}
    scoring = raw["scoring"]
    keys = ("corpus_size", "avgdl", "doc_len", "doc_freqs", "idf", "k1", "b", "epsilon")
    state["scoring"] = None if scoring is None else {k: scoring[k] for k in keys}
    return state


def _locked_bm25_view(index):
    """Scoring already holds the lock. A public snapshot alone may try to acquire it again."""
    if callable(getattr(index, "_snapshot_locked", None)):
        return _canonical_bm25_snapshot(index._snapshot_locked())
    # Older builds have no lock-held view, even when they expose snapshot().
    return _canonical_bm25_snapshot(dict(
        rebuild_count=index._rebuild_count, dirty=index._dirty, ids=index._ids,
        metas=index._metas, texts=index._texts, fields=index._fields, tokenized=index._tokenized,
        scoring=None if index._bm25 is None else vars(index._bm25),
    ))


def _bm25_snapshot(index):
    if callable(getattr(index, "_snapshot_locked", None)) and callable(getattr(index, "snapshot", None)):
        return _canonical_bm25_snapshot(index.snapshot())
    with index._lock:
        index._ensure_built()
        return copy.deepcopy(_locked_bm25_view(index))


def _observe_searches(index):
    expected = _bm25_snapshot(index)
    if index._bm25 is None:
        raise ValueError("empty LoCoMo scoring index")
    score, search = index._bm25.get_scores, index.search
    reads, current = [], local()

    def checked_scores(tokens):
        if not tokens or _locked_bm25_view(index) != expected:
            raise ValueError("LoCoMo read view changed")
        scores = score(tokens)
        current.scored = len(scores) == len(expected["ids"]) and all(map(isfinite, scores))
        return scores

    def checked_search(*args, **kwargs):
        current.scored = False
        success = False
        try:
            hits = search(*args, **kwargs)
            success = current.scored
            return hits
        finally:
            # The retriever can swallow search errors or return before scoring.
            reads.append(success)

    index._bm25.get_scores = checked_scores
    index.search = checked_search
    return reads


@dataclass(frozen=True, kw_only=True)
class ComparisonSpec:
    batch: str
    comparison: str
    baseline_build: str
    candidate_build: str
    dataset_sha256: str

    def __post_init__(self):
        if not self.batch.strip() or not self.comparison.strip():
            raise ValueError("batch and comparison are required")
        if not all(self.builds.values()) or self.baseline_build == self.candidate_build:
            raise ValueError("two distinct builds are required")
        if not self.dataset_sha256.strip():
            raise ValueError("dataset_sha256 is required")

    @property
    def builds(self):
        return {"baseline": self.baseline_build, "candidate": self.candidate_build}

    def check_build(self, role, actual):
        if role not in ROLES or actual != self.builds[role]:
            raise ValueError(f"{role} build mismatch")

    def check_dataset(self, actual):
        if actual != self.dataset_sha256:
            raise ValueError("dataset sha256 mismatch")


@dataclass
class ConversationRun:
    ctx: RequestContext
    service: SimpleNamespace
    ids: dict[str, str]
    snapshot: Callable[[], dict]
    reads: list[bool]
    policy: dict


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
    reads = _observe_searches(index)

    def snapshot():
        state = _bm25_snapshot(index)
        return dict(memory=digest([ids, [asdict(node) for node in nodes.values()]]),
                    index=dict(generation=state["rebuild_count"], sha256=digest(state)))

    frozen = {uri: asdict(node) for uri, node in nodes.items()}

    def read_node(uri, ctx):
        node = nodes.get(uri)
        if node is None or asdict(node) != frozen.get(uri):
            reads.append(False)
            raise ValueError("LoCoMo memory changed")
        return node

    reader = ContextReader(SimpleNamespace(read_node=read_node))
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

    policy = dict(switches=switches, retrieval=asdict(config), top_k=10, types=["event"],
                  response_chars=mcp_tools.configured_max_response_chars(service))
    return ConversationRun(ctx=ctx, service=service, ids=ids, snapshot=snapshot, reads=reads, policy=policy)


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
def collect(path, spec, role, *, execute):
    """Derive launch and read evidence independently in registration and execution."""
    actual_build = build_hash()
    spec.check_build(role, actual_build)
    raw = path.read_bytes()
    actual_dataset = hashlib.sha256(raw).hexdigest()
    spec.check_dataset(actual_dataset)
    data = json.loads(raw)
    memory, indexes, rows = {}, {}, []
    turns = 0
    policy = None
    for sample in data:
        sid = sample["sample_id"]
        if sid in memory:
            raise ValueError("duplicate conversation")
        run = build(sid, sample["conversation"])
        if policy is not None and policy != run.policy:
            raise ValueError("changing runtime policy")
        policy = run.policy
        loaded = run.snapshot()
        memory[sid], indexes[sid] = loaded["memory"], loaded["index"]
        valid = set(run.ids.values())
        if len(valid) != len(run.ids):
            raise ValueError(f"duplicate dialogue ID in {sid}")
        turns += len(run.ids)
        if not execute:
            continue
        for i, qa in enumerate(sample["qa"]):
            run.reads.clear()
            payload = mcp_tools.query_memory(run.service, query=qa["question"], request_context=run.ctx,
                                             types=policy["types"], top_k=policy["top_k"])
            if not run.reads or not all(run.reads):
                raise ValueError(f"LoCoMo read view changed or BM25 scoring incomplete: {sid}/{i}")
            retrieved = [run.ids[h["id"]] for h in payload["hits"]]
            # Gold is first consulted after the public tool has returned. No answer is used.
            if not isinstance(qa["evidence"], list):
                raise ValueError(f"invalid evidence list: {sid}/{i}")
            labels = set(re.findall(r"D\d+:\d+", " ".join(qa["evidence"])))
            gold = labels & valid
            matches = [n for n, key in enumerate(retrieved, 1) if key in gold]
            rows.append({
                "id": f"{sid}/{i}", "category": qa["category"], "evidence": sorted(gold),
                "retrieved": retrieved, "payload_hash": digest({k: v for k, v in payload.items() if k != "request_id"}),
                "recall": len(set(retrieved) & gold) / len(gold) if gold else None,
                "rr": (1 / matches[0] if matches else 0) if gold else None,
            })
        if run.snapshot() != loaded:
            raise ValueError("LoCoMo read view changed")
    if not policy or not turns:
        raise ValueError("empty memory snapshot")
    switches = policy["switches"]
    record = dict(
        batch=spec.batch, comparison=spec.comparison, role=role, group="A",
        build=actual_build, expected_builds=spec.builds,
        coverage=dict(dataset=actual_dataset, conversations=len(data), turns=turns,
                      queries=sum(len(sample["qa"]) for sample in data)),
        policy=ref("event-lexical", policy), switches=switches, feedback=ref("disabled", switches),
        algorithm=dict(tokenizer="regex-porter-v1", nltk=version("nltk"), bm25=version("rank-bm25")),
        protocol=protocol(),
        snapshots=dict(memory=ref("locomo-events", memory), index=ref("locomo-bm25", indexes)),
        criterion=CRITERION,
    )
    return record, rows


def protocol():
    return ref("VX-2", source_hash(Path(__file__).parent, ("locomo.py", "records.py")))


def register(path, out, spec, role):
    plan, _ = collect(path, spec, role, execute=False)
    return seal(out / role / "registration.json", plan)


def registration(out, spec, *, expected_protocol):
    sides = {role: checked(out / role / "registration.json") for role in ROLES}
    for role, side in sides.items():
        row = side["data"]
        spec.check_build(role, row["build"])
        spec.check_dataset(row["coverage"]["dataset"])
        if row["expected_builds"] != spec.builds:
            raise ValueError("unexpected build pair")
        if row["protocol"] != expected_protocol:
            raise ValueError("wrong runner protocol")
        if (row["batch"], row["comparison"], row["role"], row["criterion"]) != (
                spec.batch, spec.comparison, role, CRITERION):
            raise ValueError("wrong batch, comparison, role or criterion")
    left, right = (side["data"] for side in sides.values())
    if left.keys() != right.keys() or any(left[k] != right[k] for k in left if k not in ("role", "build")):
        raise ValueError("incompatible comparison")
    return ref(f"{spec.batch}/{spec.comparison}/plan", {k: v["ref"] for k, v in sides.items()}), sides


def evaluate(path, out, spec, role):
    plan, sides = registration(out, spec, expected_protocol=protocol())
    actual, rows = collect(path, spec, role, execute=True)
    if actual != sides[role]["data"] or not any(r["retrieved"] for r in rows):
        raise ValueError("execution differs from registration or empty workload")
    target = out / role
    run = seal(target / "run.json", dict(plan=plan, actual=actual, questions=digest(rows)))
    seal(target / "questions.json", dict(run=run, rows=rows))


def report(out, spec, *, verify_current_build=False):
    plan, sides = registration(out, spec, expected_protocol=protocol())
    if verify_current_build and spec.candidate_build != build_hash():
        raise ValueError("candidate registration does not match current build")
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
    result = dict(id=f"{spec.batch}/{spec.comparison}/VX-2", version=1, plan=plan, sides=evidence,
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
    parser.add_argument("--baseline-build", required=True)
    parser.add_argument("--candidate-build", required=True)
    parser.add_argument("--dataset-sha256", required=True)
    args = parser.parse_args()
    spec = ComparisonSpec(batch=args.batch, comparison=args.comparison,
                          baseline_build=args.baseline_build, candidate_build=args.candidate_build,
                          dataset_sha256=args.dataset_sha256)
    if args.action == "report":
        summary = report(args.out, spec, verify_current_build=args.verify_current_build)
        print(summary)
        if not summary["passed"]:
            raise SystemExit(1)
    else:
        if not args.role or not args.data:
            parser.error("--role and --data are required")
        action = register if args.action == "register" else evaluate
        action(args.data, args.out, spec, args.role)
