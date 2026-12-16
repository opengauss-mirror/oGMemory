"""Paired local recall timing with fixed hits and durable manifests on a disposable SQL DSN.

Set OGMEM_TEST_SQL_DSN and run python -m benchmarks.trace_feedback.latency --out <new-directory>.
The benchmark writes to a fresh synthetic account, using a warmed shared pool.
It excludes embedding, vector lookup, SQL session lifecycle and HTTP/MCP transport.
"""

import argparse
import json
import math
import os
import platform
import statistics
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter_ns
from types import SimpleNamespace
from uuid import uuid4

from benchmarks.swebench.prepare import save_json
from core.models import ContextNode, RequestContext, RetrievedBlock, SearchMemoryResult
from fs.sql_adapter.feedback_store import SQLFeedbackStore
from fs.sql_adapter.pool import SharedConnectionPool
from providers.unified_config import OgMemConfig
from retrieval.context_reader import ContextReader
from server.mcp_tools import query_memory, read_memory
from server.memory_service import MemoryService
from session.models import SessionWindowState

EXPECTED = {"compose": (4, 3), "mcp_search": (4, 4), "mcp_read": (0, 1)}


def workload(account_id, store):
    """Four units on one node. Only Compose drops the last unit at the score gap."""
    ctx = RequestContext(account_id, "user", "bot", "session", "trace")
    units = [{"key": key, "title": key.title(), "content": f"Private instructions {key}", "grounding": []}
             for key in ("first", "second", "third", "last")]
    node = ContextNode(
        f"ctx://{account_id}/agents/bot/memories/tool_units/export", "MEMORY", "tool", 4, "agent:bot",
        "Export", "", "", {"created_at": "2026-09-01T00:00:00Z", "agent_memory_version": 1,
        "structured_fields": {"tool_name": "export", "units": units},
        "agent_memory": {"units": {unit["key"]: {"revision": 7} for unit in units}}},
    )
    fs = SimpleNamespace(read_node=lambda uri, ctx: node)
    reader = ContextReader(fs)
    hits = [RetrievedBlock(node.uri, category=node.category, owner_space=node.owner_space,
                           metadata={"unit_key": unit["key"], "unit_revision": 2},
                           score=score, abstract=unit["title"])
            for unit, score in zip(units, (0.93, 0.92, 0.91, 0.1))]

    def search_memory(query, ctx, **kwargs):
        if kwargs.get("categories") == ["session_summary"]:
            return SearchMemoryResult(request_id=ctx.trace_id + "-summary")
        return SearchMemoryResult(request_id=ctx.trace_id + "-main", hits=hits.copy())

    service = MemoryService(config=OgMemConfig(prefetch_enabled=True, feedback_observation_enabled=True))
    service._get_feedback_store = lambda: store
    service._get_context_fs = lambda: fs
    service.get_read_api = lambda: SimpleNamespace(
        read_memory=reader.read, read_memories=reader.read_many, search_memory=search_memory,
        prepare_query_vector=lambda query: [1.0])
    service._read_profile = lambda ctx: ""
    service._collect_archives = lambda *args: ([], [])
    service._get_session_state = lambda *args, **kwargs: SessionWindowState()
    params = {"_ctx": ctx, "query": "private export query", "run_id": "run", "attempt_id": "attempt-1",
              "tool_names": ["export", "search", "export"], "include_feedback_ids": True}
    return service, params, store, node, hits


def verify_counts(operation, candidates, items):
    if (candidates, items) != EXPECTED[operation]:
        raise ValueError(f"{operation} unexpected candidate/item counts: {candidates}/{items}")


def summarize(rows):
    def stats(values):
        ordered = sorted(values)
        return dict(n=len(ordered), mean=statistics.mean(ordered), p50=statistics.median(ordered),
                    p95=ordered[math.ceil(len(ordered) * .95) - 1], p99=ordered[math.ceil(len(ordered) * .99) - 1])

    return dict(off_ms=stats(row[False]["total_ms"] for row in rows),
                on_ms=stats(row[True]["total_ms"] for row in rows),
                paired_delta_ms=stats(row[True]["total_ms"] - row[False]["total_ms"] for row in rows),
                save_ms=stats(row[True]["save_ms"] for row in rows))


class TimedStore(SQLFeedbackStore):
    def save_manifest(self, ctx, manifest, **kwargs):
        start = perf_counter_ns()
        super().save_manifest(ctx, manifest, **kwargs)
        self.timing = dict(save_ms=(perf_counter_ns() - start) / 1e6, retrieval_id=manifest["retrieval_id"],
                           request_ids=manifest["request_ids"], candidates=len(manifest["candidates"]),
                           items=len(manifest["items"]))


def measure(service, params, store, operation, enabled, pair):
    service._cfg.feedback_observation_enabled = enabled
    store.timing = None
    ctx = params["_ctx"]
    options = {k: v for k, v in params.items() if k not in {"query", "_ctx"}}
    start = perf_counter_ns()
    if operation == "compose":
        result = service.compose(params)
    elif operation == "mcp_search":
        result = query_memory(service, query=params["query"], request_context=ctx, **options)
    else:
        result = read_memory(service, uri="ogmemory://memories/tool_evidence/export", unit_key="first",
                             request_context=ctx, **options)
    row = dict(operation=operation, pair=pair, enabled=enabled, trace_id=ctx.trace_id,
               total_ms=(perf_counter_ns() - start) / 1e6, save_ms=0)
    if enabled:
        if not store.timing or result.pop("retrieval_id", None) != store.timing["retrieval_id"]:
            raise ValueError(f"{operation} missing persisted retrieval")
        row.update(store.timing)
        verify_counts(operation, row["candidates"], row["items"])
        if operation == "compose":
            result.pop("items")
        elif operation == "mcp_search":
            for hit in result["hits"]:
                hit.pop("item_id")
        else:
            result.pop("item_id")
            result.pop("request_id")
    elif store.timing or "retrieval_id" in result:
        raise ValueError("Disabled observation produced a manifest")
    row["residual_ms"] = row["total_ms"] - row["save_ms"]
    return row, result


def run(out, dsn, count, warmup):
    if count < 1 or warmup < 0:
        raise ValueError("Expected positive sample count and non-negative warmup")
    out.mkdir(parents=True, exist_ok=False)
    pool = SharedConnectionPool(dsn, dialect="auto")
    try:
        service, params, store, _, _ = workload("latency-" + uuid4().hex, TimedStore(pool))
        ctx = params["_ctx"]
        summary = dict(started_at=datetime.now(UTC).isoformat(), platform=platform.platform(),
                       python=platform.python_version(), account_id=ctx.account_id, concurrency=1,
                       paired_requests=count, warmup=warmup, results={})
        with (out / "requests.jsonl").open("w", encoding="utf-8") as log:
            for operation in EXPECTED:
                rows = []
                for pair in range(-warmup, count):
                    key = uuid4().hex
                    args = dict(params, _ctx=replace(ctx, trace_id=key), run_id=key)
                    measurements, results = {}, {}
                    for enabled in (bool(pair % 2), not bool(pair % 2)):
                        row, result = measure(service, args, store, operation, enabled, pair)
                        measurements[enabled], results[enabled] = row, result
                        log.write(json.dumps(row) + "\n")
                    if results[False] != results[True]:
                        raise ValueError(f"{operation} changed recall output in pair {pair}")
                    if pair >= 0:
                        rows.append(measurements)
                summary["results"][operation] = summarize(rows)
        with store._cursor(ctx, write=False) as cur:
            cur.execute("SELECT version()")
            summary["database"] = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM feedback_log WHERE kind='manifest' AND account_id=%s", (ctx.account_id,))
            summary["stored"] = cur.fetchone()[0]
        if summary["stored"] != (count + warmup) * len(EXPECTED):
            raise ValueError("Manifest count does not match the observed requests")
        save_json(out / "summary.json", summary)
        return summary
    finally:
        pool.close_all()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--count", type=int, default=300)
    parser.add_argument("--warmup", type=int, default=30)
    args = parser.parse_args()
    if not (dsn := os.getenv("OGMEM_TEST_SQL_DSN")):
        parser.error("Set OGMEM_TEST_SQL_DSN to a disposable SQL database")
    print(json.dumps(run(args.out, dsn, args.count, args.warmup), indent=2))
