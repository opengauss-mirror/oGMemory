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
from uuid import uuid4

from benchmarks.swebench.prepare import save_json
from benchmarks.trace_feedback.scenario import recall_scenario
from fs.sql_adapter.feedback_store import SQLFeedbackStore, UNBOUND_RUN_SQL
from fs.sql_adapter.pool import SharedConnectionPool
from server.mcp_tools import query_memory, read_memory

EXPECTED = {"compose": (4, 3), "mcp_search": (4, 4), "mcp_read": (0, 1)}


def count_unbound_manifests(cur, account_id):
    cur.execute(
        f"SELECT COUNT(*) FROM feedback_log WHERE kind='manifest' AND {UNBOUND_RUN_SQL} AND account_id=%s",
        (account_id,),
    )
    return cur.fetchone()[0]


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
        if operation == "mcp_search":
            for hit in result["hits"]:
                hit.pop("item_id")
        else:
            for key in (("items",) if operation == "compose" else ("item_id", "request_id")):
                result.pop(key)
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
        service, params, store, _, _ = recall_scenario(
            "latency-" + uuid4().hex, TimedStore(pool),
            scores={"first": 0.93, "second": 0.92, "third": 0.91, "last": 0.1},
            revision=7, query="private export query", content="Private instructions",
        )
        ctx = params["_ctx"]
        for key in ("run_id", "attempt_id"):
            params.pop(key)
        summary = dict(started_at=datetime.now(UTC).isoformat(), platform=platform.platform(),
                       python=platform.python_version(), account_id=ctx.account_id, concurrency=1,
                       paired_requests=count, warmup=warmup, results={}, task_binding="omitted")
        with (out / "requests.jsonl").open("w", encoding="utf-8") as log:
            for operation in EXPECTED:
                rows = []
                for pair in range(-warmup, count):
                    args = dict(params, _ctx=replace(ctx, trace_id=uuid4().hex))
                    measurements, results = {}, {}
                    for enabled in (bool(pair % 2), not bool(pair % 2)):
                        measurements[enabled], results[enabled] = measure(service, args, store, operation, enabled, pair)
                        log.write(json.dumps(measurements[enabled]) + "\n")
                    if results[False] != results[True]:
                        raise ValueError(f"{operation} changed recall output in pair {pair}")
                    if pair >= 0:
                        rows.append(measurements)
                summary["results"][operation] = summarize(rows)
        with store._cursor(ctx, write=False) as cur:
            cur.execute("SELECT version()")
            summary["database"] = cur.fetchone()[0]
            summary["stored"] = count_unbound_manifests(cur, ctx.account_id)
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
