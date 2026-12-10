"""Versioned recall observations and deterministic, replayable utility estimates."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from core.evidence import digest as digest
from core.models import RequestContext

# Provisional P0 parameters. Changing any of these requires a new projection version.
ALGORITHM_VERSION = "feedback-beta-v1"
_TIER_WEIGHT = {"verifier": 1.0, "user": 0.8, "tool": 0.5, "judge": 0.25}
_EXPOSURE_WEIGHT = {"delivered": 0.5, "confirmed": 1.0}
_REWARD = {"success": 1, "useful": 1, "failure": 0, "incorrect": 0, "irrelevant": 0}


def feedback_scope(ctx: RequestContext) -> str:
    owners = ctx.visible_owner_spaces or (ctx.user_space_name(), ctx.agent_space_name())
    return digest(ctx.account_id, ctx.user_id, ctx.agent_id, sorted(set(owners)))


@dataclass(frozen=True, kw_only=True)
class _Scoped:
    account_id: str
    owner_space: str
    agent_id: str
    scope_id: str


@dataclass(frozen=True, kw_only=True)
class RetrievalManifest(_Scoped):
    retrieval_id: str
    session_id: str = ""
    run_id: str = ""
    attempt_id: str = ""
    task_signature: str = ""
    channel: str = ""
    query_hash: str = ""
    request_ids: list[str] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)
    items: list[dict] = field(default_factory=list)
    partial: bool = False
    denied_count: int = 0
    candidate_limits: dict[str, int] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)
    budget_chars: int = 0
    truncated: bool = False
    empty: bool = False


@dataclass(frozen=True, kw_only=True)
class DeliveryItem(_Scoped):
    item_id: str
    uri: str
    category: str = ""
    agent_memory_version: int | None = None
    unit_key: str = ""
    unit_revision: int | None = None
    node_created_at: str = ""
    content_hash: str = ""
    previous_content_hash: str = ""
    fragment_hash: str = ""
    ranges: list[list[int]] = field(default_factory=list)
    rank: int = 0
    selected: bool = False
    rendered: bool = False
    returned: bool = False
    exposure: str = "unknown"
    render_type: str = ""
    source_item_id: str = ""
    source_retrieval_id: str = ""


@dataclass(frozen=True, kw_only=True)
class Assessment(_Scoped):
    assessment_id: str
    event_id: str
    subject_type: str
    subject_id: str
    verdict: str
    source_tier: str
    run_id: str = ""
    retrieval_id: str = ""
    item_id: str = ""
    phase: str = ""
    reason: str = ""
    source_ref: str = ""
    verifier_version: str = ""
    observed_at: str = ""
    received_at: str = ""
    supersedes_id: str = ""


@dataclass(frozen=True, kw_only=True)
class UtilityRecord(_Scoped):
    unit_id: str
    task_signature: str
    successes: float
    failures: float
    distinct_users: int
    sortable: bool
    input_watermark: str
    algorithm_version: str = ALGORITHM_VERSION
    q: float = 0.5
    inherited_weight: float = 0.0
    previous_unit_id: str = ""
    effective_samples: float = 0.0
    confirmed_fraction: float = 0.0


def active_assessments(events):
    superseded = {e.get("supersedes_id") for e in events}
    return [e for e in events if e["assessment_id"] not in superseded and e["verdict"] != "retracted"]


def priority(event):
    return (_TIER_WEIGHT[event["source_tier"]], _time(event), event["assessment_id"])


def contributions(ctx: RequestContext, manifests: list[dict], events: list[dict]) -> list[dict]:
    """Resolve only original deliveries. A later read of the node cannot change attribution."""
    by_run = defaultdict(list)
    for manifest in manifests:
        if (manifest.get("run_id") and manifest.get("task_signature")
                and manifest.get("attempt_id") in ("1", "attempt-1")):
            by_run[manifest["run_id"]].append(manifest)
    winners = {}
    for event in sorted(active_assessments(events), key=priority):
        reward = _REWARD.get(event["verdict"])
        task = event["subject_type"] == "task"
        if reward is None or (task and event.get("phase") != "first"):
            continue
        if not task and (not event.get("retrieval_id") or not event.get("item_id")):
            continue
        for manifest in by_run[event["run_id"]]:
            if event.get("retrieval_id") and event["retrieval_id"] != manifest["retrieval_id"]:
                continue
            for item in manifest["items"]:
                if event.get("item_id") and event["item_id"] != item["item_id"]:
                    continue
                exposure = _EXPOSURE_WEIGHT.get(item.get("exposure"))
                if (not exposure or not item.get("returned")
                        or item.get("category") not in {"tool", "experience"}
                        or item.get("agent_memory_version") != 1
                        or item.get("owner_space") != ctx.agent_space_name()
                        or not item.get("uri", "").startswith(f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/")
                        or not all(item.get(k) for k in ("node_created_at", "unit_key", "unit_revision", "content_hash"))):
                    continue
                identity = (ctx.account_id, item["owner_space"], item["uri"], item["node_created_at"], item["unit_key"])
                unit_id = digest(*identity, item["content_hash"])
                previous = item.get("previous_content_hash")
                scope_id = manifest.get("scope_id") or feedback_scope(ctx)
                run = digest(scope_id, event["run_id"])
                key = (run, unit_id)
                if key in winners and winners[key]["assessment_id"] == event["assessment_id"] and winners[key]["confirmed"]:
                    continue
                winners[key] = dict(
                    account_id=ctx.account_id, agent_id=ctx.agent_id, owner_space=ctx.user_space_name(),
                    user_tag=digest(ctx.account_id, ctx.user_id), scope_id=scope_id, run=run,
                    unit_id=unit_id, previous=digest(*identity, previous) if previous else "",
                    task_signature=manifest["task_signature"], assessment_id=event["assessment_id"],
                    observed_at=event.get("observed_at") or event["received_at"],
                    weight=_TIER_WEIGHT[event["source_tier"]] * exposure, reward=reward,
                    confirmed=item["exposure"] == "confirmed",
                )
    return list(winners.values())


def _time(sample):
    stamp = datetime.fromisoformat(sample.get("observed_at") or sample["received_at"])
    return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _counts(samples):
    end = _time(samples[-1])
    s = f = 0.0
    for sample in samples:
        weight = sample["weight"] * 0.99 ** ((end - _time(sample)).total_seconds() / 86400)
        s += weight * sample["reward"]
        f += weight * (1 - sample["reward"])
    return s, f


def project(samples: list[dict]) -> list[dict]:
    """Recompute user and Agent buckets. Anonymous inputs only enter aggregate counts."""
    buckets = defaultdict(list)
    baselines = defaultdict(dict)
    for sample in sorted(samples, key=lambda s: (_time(s), s["assessment_id"], s["unit_id"], s["scope_id"])):
        task = sample["task_signature"]
        account, agent = sample["account_id"], sample["agent_id"]
        baselines[account, task][sample["run"]] = sample
        unit = sample["unit_id"]
        buckets[account, agent, "", task, unit].append(sample)
        if sample.get("owner_space"):
            buckets[account, agent, sample["scope_id"], task, unit].append(sample)
    rates = {}
    for key, runs in baselines.items():
        s, f = _counts(sorted(runs.values(), key=_time))
        rates[key] = (s + 1) / (s + f + 2)
    rows = []
    for key, group in sorted(buckets.items()):
        account, agent, scope, task, unit = key
        s, f = _counts(group)
        num_users = len({sample["user_tag"] for sample in group})
        rows.append(asdict(UtilityRecord(
            account_id=account, agent_id=agent, scope_id=scope or digest(account, agent),
            owner_space=group[0]["owner_space"] if scope else f"agent:{agent}",
            unit_id=unit, task_signature=task, successes=s, failures=f, distinct_users=num_users,
            sortable=bool(scope) or num_users >= 5, previous_unit_id=group[0]["previous"],
            q=rates[account, task], effective_samples=s + f,
            confirmed_fraction=sum(sample["confirmed"] for sample in group) / len(group),
            input_watermark=digest([(sample["assessment_id"], sample["scope_id"]) for sample in group]),
        )))
    _posterior([r for r in rows if r["owner_space"].startswith("agent:")])
    rebase_users(rows)
    return rows


def _posterior(rows):
    """Only an explicit, same-scope predecessor grants a generation prior."""
    pending = {(r["scope_id"], r["task_signature"], r["unit_id"]): r for r in rows}
    done = {}
    while pending:
        before = len(pending)
        for key, row in list(pending.items()):
            previous = (*key[:-1], row["previous_unit_id"])
            if previous in pending:
                continue
            prior = done.get(previous)
            inherited = min(2.0, prior["effective_samples"]) if prior else 0.0
            row["inherited_weight"] = inherited
            mass = 5 * row["q"] + (inherited * prior["q"] if prior else 0)
            row["q"] = (row["successes"] + mass) / (row["effective_samples"] + 5 + inherited)
            done[key] = pending.pop(key)
        if len(pending) == before:
            # A revert to a previous hash can introduce a cycle. Never infer lineage.
            for row in pending.values():
                row["previous_unit_id"] = ""


def rebase_users(rows):
    """Private counts survive peer erasure. Always read the current Agent prior."""
    parents = {}
    private = []
    for row in rows:
        if row["owner_space"].startswith("agent:"):
            parents[row["account_id"], row["agent_id"], row["task_signature"], row["unit_id"]] = row["q"]
        else:
            private.append(row)
    for row in private:
        row["q"] = parents[row["account_id"], row["agent_id"], row["task_signature"], row["unit_id"]]
    _posterior(private)
