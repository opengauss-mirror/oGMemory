"""Compare total tokens across repeated SWE-bench batches (multi-run method).

Each batch/arm pair counts as one run only when every selected instance has a
completed, officially graded final attempt with valid tool isolation and
complete token evidence; error attempts keep their tokens but are excluded.
All runs, in either arm, must share the frozen task content (each batch's
dataset.json, checked against its manifest dataset_hash and then digested in
instance_id order, so the same tasks run in another order still match), the
model YAML and the runtime evidence both arms use (model endpoint, Claude
Code, SWE-bench, product source); sql
runs must also share the ogmemory YAML (including the profile) and the
resolved embedding model and database image, which run.py records only for
batches with an sql arm.  So baseline and sql may come from separate
single-arm batches, but differing settings are rejected, not averaged.  Savings
compare the mean run total of the sql arm with the mean run total of the
baseline arm; a percentile bootstrap over instances gives
the uncertainty.  Single batches are too noisy for 10%-scale claims.
"""

import argparse
import hashlib
import json
import random
import statistics
from pathlib import Path

from prepare import digest, read_json
from report import final_rows


def _invalid_reason(row):
    if row["status"] != "completed" or row["resolved"] is None:
        return f"{row['instance_id']} is {row['status']} without an official verdict"
    if read_json(Path(row["result_path"])).get("isolation_valid") is not True:
        return f"{row['instance_id']} failed tool isolation"
    if type(row["tokens"]) is not int:
        return f"{row['instance_id']} has incomplete token evidence"
    return None


# Resolved values from the manifest evidence; YAML may hold only ${ENV} placeholders.
COMMON_EVIDENCE = ("model_base_url", "claude_version", "source_hash", "swebench_version")
# run.py resolves these only when the batch has an sql arm.
SQL_EVIDENCE = ("embedding", "database_image_id")


def experiment_setting(manifest, task_digest=None):
    """Settings that change what a run measures; work_dir, concurrency, arms etc. do not.

    "common" applies to both arms; "sql" only to sql runs, since baseline uses
    neither oGMemory nor its embedding model or database.
    """

    cfg = manifest.get("config", {})
    ogmemory = dict(cfg.get("ogmemory") or {})
    ogmemory.setdefault("profile", "code")
    evidence = manifest.get("evidence") or {}
    return {
        "common": {"model": cfg.get("model"),
                   "runtime": {key: evidence.get(key) for key in COMMON_EVIDENCE},
                   # Same IDs are not enough: the frozen task content must match too.
                   "dataset": {"hash": task_digest}},
        "sql": {"ogmemory": ogmemory,
                "runtime": {key: evidence.get(key) for key in SQL_EVIDENCE}},
    }


def _scoped(run, scope):
    return (run.get("setting") or {}).get(scope)


def _differing_fields(settings):
    """Name the setting fields that differ, without echoing values such as endpoints."""

    fields = set()
    for group in sorted(set().union(*(s or {} for s in settings))):
        values = [(s or {}).get(group) or {} for s in settings]
        for key in set().union(*values):
            if len({json.dumps(v.get(key), sort_keys=True) for v in values}) > 1:
                fields.add(f"{group}.{key}")
    return sorted(fields)


def _require_one_setting(runs, scope, label):
    settings = [_scoped(r, scope) for r in runs]
    distinct = {json.dumps(s, sort_keys=True) for s in settings}
    if len(distinct) > 1:
        raise ValueError(
            f"{label} must use the same experiment setting; found {len(distinct)} settings "
            f"differing in {', '.join(_differing_fields(settings))}; compare them separately"
        )


def _public_setting(base_run, sql_run):
    """Report the setting with runtime evidence reduced to a digest (it holds endpoints)."""

    common, sql = _scoped(base_run, "common") or {}, _scoped(sql_run, "sql") or {}
    runtime = {"common": common.get("runtime"), "sql": sql.get("runtime")}
    return {
        "model": common.get("model"),
        "ogmemory": sql.get("ogmemory"),
        "runtime_digest": hashlib.sha256(
            json.dumps(runtime, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16],
    }


def collect_runs(batches):
    """Return complete runs as {"batch", "arm", "setting", "tokens": {id: n}, "resolved": {id: bool|None}}."""

    runs, skipped = [], []
    for batch in batches:
        manifest = read_json(Path(batch) / "manifest.json")
        tasks = read_json(Path(batch) / "dataset.json")
        rows = final_rows(batch)
        recorded = manifest.get("dataset_hash")
        if recorded is not None and digest(tasks) != recorded:
            for arm in sorted({r["arm"] for r in rows}):
                skipped.append({"batch": str(batch), "arm": arm,
                                "reason": "dataset.json does not match the manifest dataset_hash"})
            continue
        # dataset_hash follows the configured order; compare content independent of it.
        task_digest = digest(sorted(tasks, key=lambda task: task["instance_id"]))
        setting = experiment_setting(manifest, task_digest)
        for arm in sorted({r["arm"] for r in rows}):
            group = [r for r in rows if r["arm"] == arm]
            reason = next(filter(None, map(_invalid_reason, group)), None)
            if reason:
                skipped.append({"batch": str(batch), "arm": arm, "reason": reason})
                continue
            runs.append({
                "batch": str(batch),
                "arm": arm,
                "setting": setting,
                "tokens": {r["instance_id"]: r["tokens"] for r in group},
                "resolved": {r["instance_id"]: r["resolved"] for r in group},
            })
    return runs, skipped


def saving(sql_runs, base_runs, ids):
    base = statistics.mean(sum(r["tokens"][i] for i in ids) for r in base_runs)
    sql = statistics.mean(sum(r["tokens"][i] for i in ids) for r in sql_runs)
    return None if base == 0 else 100.0 * (base - sql) / base


def compare(runs, *, samples=4000, seed=0):
    by_arm = {}
    for run in runs:
        by_arm.setdefault(run["arm"], []).append(run)
    base_runs, sql_runs = by_arm.get("baseline", []), by_arm.get("sql", [])
    if not base_runs or not sql_runs:
        raise ValueError("need at least one complete baseline run and one complete sql run")
    ids = sorted(base_runs[0]["tokens"])
    if any(sorted(r["tokens"]) != ids for r in runs):
        raise ValueError("all runs must cover the same instance set")
    _require_one_setting(runs, "common", "all runs")
    _require_one_setting(sql_runs, "sql", "all sql runs")

    rng = random.Random(seed)
    draws = sorted(
        saving(sql_runs, base_runs, [rng.choice(ids) for _ in ids]) for _ in range(samples)
    )
    median = {
        arm: sum(statistics.median(r["tokens"][i] for r in group) for i in ids)
        for arm, group in (("baseline", base_runs), ("sql", sql_runs))
    }
    paired = []
    for batch in sorted({r["batch"] for r in runs}):
        pair = {r["arm"]: r for r in runs if r["batch"] == batch}
        if {"baseline", "sql"} <= set(pair):
            paired.append({"batch": batch, "saving_percent": saving([pair["sql"]], [pair["baseline"]], ids)})
    return {
        "instances": len(ids),
        "setting": _public_setting(base_runs[0], sql_runs[0]),
        "runs": {
            arm: [{"batch": r["batch"], "total_tokens": sum(r["tokens"].values()),
                   "resolved": sum(1 for v in r["resolved"].values() if v is True)} for r in group]
            for arm, group in (("baseline", base_runs), ("sql", sql_runs))
        },
        "mean_saving_percent": saving(sql_runs, base_runs, ids),
        "bootstrap_90_percent": [draws[int(0.05 * samples)], draws[int(0.95 * samples) - 1]],
        "median_sum_saving_percent": 100.0 * (median["baseline"] - median["sql"]) / median["baseline"],
        "paired_batches": paired,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batches", nargs="+", type=Path, help="Batch directories printed by run.py")
    parser.add_argument("--samples", type=int, default=4000, help="Bootstrap resamples over instances")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--output", type=Path, help="Optional JSON output path")
    args = parser.parse_args()
    runs, skipped = collect_runs([b.resolve() for b in args.batches])
    for s in skipped:
        print(f"skipped {s['batch']} {s['arm']}: {s['reason']}")
    result = compare(runs, samples=args.samples, seed=args.seed)
    result["skipped"] = skipped
    if args.output:
        args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    for arm, group in result["runs"].items():
        totals = " / ".join(f"{r['total_tokens'] / 1e6:.2f}M" for r in group)
        passes = " / ".join(str(r["resolved"]) for r in group)
        print(f"{arm}: {len(group)} runs, totals {totals}, resolved {passes}")
    low, high = result["bootstrap_90_percent"]
    print(f"mean saving {result['mean_saving_percent']:.1f}% (90% CI {low:.1f}% .. {high:.1f}%), "
          f"median-sum saving {result['median_sum_saving_percent']:.1f}%, instances {result['instances']}")
    for p in result["paired_batches"]:
        print(f"paired {p['batch']}: {p['saving_percent']:.1f}%")


if __name__ == "__main__":
    main()
