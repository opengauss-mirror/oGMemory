"""Versioned recall observations and deterministic, replayable utility estimates."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import NamedTuple

from core.evidence import digest as digest
from core.models import RequestContext
from retrieval.identity import canonical_uri

# Provisional P0 parameters. Changing any of these requires a new projection version.
ALGORITHM_VERSION = "feedback-beta-v2"
_TIER_WEIGHT = {"verifier": 1.0, "user": 0.8, "tool": 0.5, "judge": 0.25}
_REWARD = {"success": 1, "failure": 0}


class FeedbackAuthorizationPending(PermissionError):
    """A utility rebuild must wait for current grants to cover its original scope."""


def feedback_owners(ctx: RequestContext) -> frozenset[str]:
    return frozenset(ctx.visible_owner_spaces or (ctx.user_space_name(), ctx.agent_space_name()))


def feedback_scope(ctx: RequestContext) -> str:
    return digest(ctx.account_id, ctx.user_id, ctx.agent_id, sorted(feedback_owners(ctx)))


@dataclass(frozen=True, kw_only=True)
class _Scoped:
    account_id: str
    owner_space: str
    agent_id: str
    scope_id: str


def access_scope(ctx):
    # Compare equivalent grants without pooling arbitrary private spaces.
    return digest(
        ctx.account_id,
        ctx.agent_id,
        sorted({("self" if o == ctx.user_space_name() else o) for o in feedback_owners(ctx)}),
    )


@dataclass(frozen=True, kw_only=True)
class TaskBinding(_Scoped):
    run_id: str
    client_id: str
    initial_attempt_id: str
    task_signature: str
    signature_method: str
    signature_version: str
    signature_input_ref: str
    tool_version: str
    environment_version: str
    model_version: str
    policy_version: str
    learning_state: str
    regular_policy_version: str
    registered_seq: int = 0
    deadline: str = ""
    terminal_ref: str | None = ""  # Empty if not pinned, None if the pinned source was erased.
    shadow_discount: float = 0.5
    discount_version: str = "preset-v1"


@dataclass(frozen=True, kw_only=True)
class FirstAttempt(_Scoped):
    run_id: str
    client_id: str
    event_id: str
    calls: list[dict]
    decision_call_id: str
    tool_call_id: str
    dispatch_id: str
    dispatch_seq: int
    target_receipt_id: str
    target_seq: int
    business_attempt: int
    complete: bool
    subgoal_id: str = ""
    retry_of: str = ""
    terminal_ref: str = ""
    # A later attempt can close the task without replacing the first target receipt.
    terminal_receipt_id: str = ""
    supersedes_id: str = ""


@dataclass(frozen=True, kw_only=True)
class TaskEnd(_Scoped):
    """Host execution record with all target receipts in order through task termination."""

    run_id: str
    client_id: str
    terminal_ref: str
    ended_at: str
    execution_complete: bool
    target_receipt_ids: list[str]
    last_result_ref: str
    # Host-observed request and dispatch for the last receipt after a retry.
    terminal_dispatch: dict | None = None


@dataclass(frozen=True, kw_only=True)
class UsageReceipt(_Scoped):
    event_id: str
    run_id: str
    attempt_id: str
    model_call_id: str
    retrieval_id: str
    item_id: str
    exposure: str
    receipt_channel: str = "regular"
    step_seq: int | None = None
    fragment_hash: str | None = None
    ranges: list[list[int]] | None = None
    supersedes_id: str = ""


@dataclass(frozen=True, kw_only=True)
class RetrievalManifest(_Scoped):
    retrieval_id: str
    session_id: str = ""
    run_id: str = ""
    attempt_id: str = ""
    task_signature: str = ""
    client_id: str = ""
    signature_method: str = ""
    signature_version: str = ""
    signature_input_ref: str = ""
    registered_seq: int = 0
    completed_seq: int = 0
    completed_at: str = ""
    delivery_ref: str = ""
    release_view: str = ""
    index_generation: str = ""
    statistics_version: str = ""
    replay: dict = field(default_factory=dict)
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
    content_generation: str = ""
    previous_generation: str = ""
    change_type: str = ""
    inherited_at: str = ""
    inherit_watermark: int = 0
    body_chars: int = 0
    budget_chars: int = 0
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
    target_receipt_id: str = ""
    producer_id: str = ""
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
    input_watermark: int
    algorithm_version: str = ALGORITHM_VERSION
    q: float = 0.5
    inherited_weight: float = 0.0
    previous_unit_id: str = ""
    effective_samples: float = 0.0
    prior_source: str = "fixed"
    parent_q: float = 0.5
    prior_strength: float = 5.0
    alpha: float = 0.0
    beta: float = 0.0
    as_of: str = ""
    gamma: float = 0.99
    learning_state: str = ""
    signature_method: str = ""
    signature_version: str = ""


def timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("Feedback time must include timezone")
    return stamp.astimezone(UTC)


def validate_fragment(item, receipt, *, body=None):
    """Check actual submitted code points. Never put the supplied text in the log."""
    state = receipt["exposure"]
    if state in ("unknown", "not_injected"):
        if "ranges" in receipt or "fragment_hash" in receipt:
            raise ValueError("Unobserved text must omit fragment fields")
        return
    n = item.get("body_chars", 0)
    ranges = receipt.get("ranges")
    if (
        state not in ("partial", "confirmed")
        or type(n) is not int
        or n <= 0
        or not isinstance(ranges, list)
        or not ranges
    ):
        raise ValueError("Invalid exposure or missing ranges")
    end = total = 0
    for pair in ranges:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or any(type(p) is not int for p in pair)
            or not end <= pair[0] < pair[1] <= n
        ):
            raise ValueError("Invalid code point range")
        end = pair[1]
        total += end - pair[0]
    actual = receipt.get("fragment_hash")
    original = item.get("fragment_hash")
    if not isinstance(original, str) or not re.fullmatch("sha256:[0-9a-f]{64}", original):
        raise ValueError("Invalid original digest")
    if state == "confirmed":
        if ranges != [[0, n]] or original != actual or not _full(item):
            raise ValueError("Full returned body required")
    else:
        if not isinstance(body, str) or len(body) != n or total >= n:
            raise ValueError("Partial evidence requires the original text and a strict subset")
        submitted = "".join(body[a:b] for a, b in ranges)
        if (
            original != "sha256:" + sha256(body.encode()).hexdigest()
            or actual != "sha256:" + sha256(submitted.encode()).hexdigest()
        ):
            raise ValueError("Fragment digest mismatch")


def _full(item):
    return (
        all(item.get(k) is True for k in ("selected", "rendered", "returned"))
        and item.get("render_type") == "full_content"
        and item.get("body_chars", 0) > 0
        and item.get("ranges") == [[0, item["body_chars"]]]
    )


class CallItemKey(NamedTuple):
    run_id: str
    attempt_id: str
    model_call_id: str
    retrieval_id: str
    item_id: str

    @classmethod
    def from_receipt(cls, receipt):
        return cls(*(receipt[name] for name in cls._fields))

    @classmethod
    def from_call(cls, run_id, call, pair):
        return cls(run_id, call["attempt_id"], call["model_call_id"], *pair)


def chain_heads(records, id_field):
    """Follow only connected revisions. A missing parent cannot make its child effective."""
    children = {r["supersedes_id"]: r for r in records if r.get("supersedes_id")}
    for root in records:
        if root.get("supersedes_id"):
            continue
        head = root
        while head[id_field] in children:
            head = children[head[id_field]]
        yield root, head


def active_assessments(events):
    return [
        dict(head, observed_at=root.get("observed_at", ""))
        for root, head in chain_heads(events, "assessment_id")
        if head["verdict"] != "retracted"
    ]


def winner(events):
    """Resolve a single target. Contradictory peers are not a last-write-wins register."""
    eligible = [
        e
        for e in events
        if e["verdict"] in _REWARD
        and e["source_tier"] in _TIER_WEIGHT
        and e["source_tier"] != "judge"
    ]  # No trained judge calibration in P0.
    if not eligible:
        return None
    grade = max(_TIER_WEIGHT[e["source_tier"]] for e in eligible)
    best = [e for e in eligible if _TIER_WEIGHT[e["source_tier"]] == grade]
    if len({_REWARD[e["verdict"]] for e in best}) != 1:
        return None
    return min(best, key=lambda e: (timestamp(e["observed_at"]), e["assessment_id"]))


def _same_task(run, binding):
    return all(run.get(k) and run[k] == binding.get(k) for k in ("client_id", "run_id"))


def first_calls(run, binding):
    """Only a closed causal prefix ending at the first received target is evidence."""
    if (
        not run
        or not binding
        or binding.get("complete") is not True
        or any(
            type(binding.get(k)) is not int
            for k in ("business_attempt", "dispatch_seq", "target_seq")
        )
        or binding.get("business_attempt") != 1
        or binding.get("retry_of")
        or not _same_task(run, binding)
        or not all(
            binding.get(k) for k in ("tool_call_id", "dispatch_id", "target_receipt_id", "calls")
        )
    ):
        return []
    previous = ""
    last = 0
    seen = set()
    for i, call in enumerate(binding["calls"], 1):
        key = call.get("model_call_id")
        if (
            not key
            or key in seen
            or any(
                type(call.get(k)) is not int for k in ("sequence", "reserved_seq", "submitted_seq")
            )
            or call.get("attempt_id") != run["initial_attempt_id"]
            or call.get("sequence") != i
            or call.get("previous_call_id") != previous
            or not call.get("submission_ref")
            or not call.get("submitted_at")
            or not last < call.get("reserved_seq", 0) < call.get("submitted_seq", 0)
        ):
            return []
        seen.add(key)
        previous = key
        last = call["submitted_seq"]
    if binding["tool_call_id"] not in binding["calls"][-1].get("tool_call_ids", []):
        return []
    if (
        previous != binding.get("decision_call_id")
        or not last < binding["dispatch_seq"] < binding["target_seq"]
    ):
        return []
    return binding["calls"]


def is_task_result(row):
    """Check the assessment itself, independent of binding arrival and revision time."""
    if (
        row["subject_type"] != "task"
        or row.get("verdict") not in _REWARD
        or not row.get("source_ref")
        or not row.get("target_receipt_id")
    ):
        return False
    if row["source_tier"] == "verifier":
        version = row.get("verifier_version")
        return isinstance(version, str) and bool(version.strip())
    if row["source_tier"] == "tool":
        return row["verdict"] == "failure" and row.get("reason") == "target_rejected"
    return row["source_tier"] == "user"


_REQUEST = ("attempt_id", "model_call_id", "submission_ref")
_DISPATCH = ("business_attempt", "tool_call_id", "dispatch_id", "target_receipt_id")
_SEQUENCE = ("submitted_seq", "dispatch_seq", "target_seq")
_REJECTION_RULE = "target_rejected-v1"


def _valid_terminal_dispatch(end):
    dispatch = end.get("terminal_dispatch")
    if dispatch is None:
        return True
    receipts = end["target_receipt_ids"]
    return (
        isinstance(dispatch, dict)
        and dispatch.keys() == set(_REQUEST + _DISPATCH + _SEQUENCE)
        and all(type(dispatch[k]) is int for k in (*_SEQUENCE, "business_attempt"))
        and all(isinstance(dispatch[k], str) and dispatch[k].strip()
                for k in (*_REQUEST, "tool_call_id", "dispatch_id"))
        and dispatch["business_attempt"] == len(receipts) > 1
        and dispatch["target_receipt_id"] == receipts[-1]
        and 0 < dispatch["submitted_seq"] < dispatch["dispatch_seq"] < dispatch["target_seq"]
    )


def complete_task_end(task_end):
    """Check the host record without requiring the first attempt to have arrived."""
    targets = task_end.get("target_receipt_ids")
    return (
        task_end.get("execution_complete") is True
        and all(
            isinstance(task_end.get(k), str) and task_end[k].strip()
            for k in ("terminal_ref", "last_result_ref", "ended_at")
        )
        and isinstance(targets, list)
        and bool(targets)
        and all(isinstance(t, str) and t.strip() for t in targets)
        and len(set(targets)) == len(targets)
        and _valid_terminal_dispatch(task_end)
    )


def _terminal_receipt(run, binding):
    """Only legacy bindings without an explicit receipt may use a verified first dispatch."""
    receipt = binding.get("terminal_receipt_id", "")
    if receipt == "" and first_calls(run, binding):
        receipt = binding["target_receipt_id"]
    return receipt if isinstance(receipt, str) and receipt.strip() else None


class TaskEndResolution(NamedTuple):
    record: dict | None = None
    conflict: bool = False


def resolve_task_end(run, binding, task_ends) -> TaskEndResolution:
    """Distinguish a missing match from contradictory execution histories."""
    if not run or not binding or not run.get("deadline") or not _same_task(run, binding):
        return TaskEndResolution()
    deadline = timestamp(run["deadline"])
    selected = history = terminal_dispatch = None
    for end in task_ends:
        if (
            not _same_task(run, end)
            or not complete_task_end(end)
            or timestamp(end["ended_at"]) > deadline
        ):
            continue
        # Compare all complete histories before applying the binding's reference or first receipt.
        current = (end["target_receipt_ids"], end["last_result_ref"])
        if history is not None and current != history:
            return TaskEndResolution(conflict=True)
        history = current
        # Legacy records neither supply nor invalidate an explicit dispatch.
        if end.get("terminal_dispatch") is not None:
            if terminal_dispatch is not None and end["terminal_dispatch"] != terminal_dispatch:
                return TaskEndResolution(conflict=True)
            terminal_dispatch = end["terminal_dispatch"]
        if end["terminal_ref"] == binding.get("terminal_ref"):
            selected = end
    if history is not None:
        targets, _ = history
        first = binding.get("target_receipt_id")
        if (first and targets[0] != first) or targets[-1] != _terminal_receipt(run, binding):
            return TaskEndResolution(conflict=True)
    return TaskEndResolution(record=selected)


def task_evidence(row, run, binding, *, task_end: TaskEndResolution = TaskEndResolution()):
    """Verify attribution and evidence before applying outcome or learning policy."""
    if (
        not run
        or not is_task_result(row)
        or row.get("run_id") != run["run_id"]
        or row["subject_id"] != run["run_id"]
        or not row.get("observed_at")
        or not binding
        or not _same_task(run, binding)
    ):
        return False
    phase = row.get("phase")
    if phase == "first":
        if not first_calls(run, binding):
            return False
        receipt = binding["target_receipt_id"]
        return (
            isinstance(receipt, str)
            and bool(receipt.strip())
            and row["target_receipt_id"] == receipt
        )

    terminal = binding.get("terminal_ref")
    if (
        phase != "final"
        or task_end.conflict
        or not isinstance(terminal, str)
        or not terminal.strip()
        or run.get("terminal_ref", "") not in ("", terminal)
        or not run.get("deadline")
        or timestamp(row["observed_at"]) > timestamp(run["deadline"])
        or row["target_receipt_id"] != _terminal_receipt(run, binding)
    ):
        return False
    if row["source_tier"] == "tool":
        record = task_end.record
        return (
            record is not None
            and record["last_result_ref"] == row["source_ref"]
            and timestamp(row["observed_at"]) <= timestamp(record["ended_at"])
        )
    return row["source_tier"] == "verifier" or bool(first_calls(run, binding))


def valid_outcome(proof, trace_uri, phase):
    """One allowlist for choosing evidence and admitting it to the extraction prompt."""
    from core.trace_redaction import sanitize_trace_text

    if not isinstance(proof, dict) or proof.get("source_ref") != trace_uri:
        return False
    attempt = proof.get("business_attempt")
    if type(attempt) is not int or attempt < 1 or (phase == "first" and attempt != 1):
        return False
    fields = {"run_id", "assessment_id", "source_ref", "source_tier", "verdict", *_REQUEST, *_DISPATCH}
    if proof.get("source_tier") == "tool":
        if proof.get("verdict") != "failure" or proof.get("rule_version") != _REJECTION_RULE:
            return False
        fields.add("rule_version")
    elif proof.get("source_tier") == "verifier" and proof.get("verdict") in ("success", "failure"):
        fields.add("verifier_version")
    else:
        return False
    return proof.keys() == fields and all(
        isinstance(v, str) and v.strip() and len(v) <= 512 and sanitize_trace_text(v) == v
        for k, v in proof.items() if k != "business_attempt"
    )


def outcome_proof(row, run, binding, task_end):
    """Project an already qualified assessment onto its own received dispatch."""
    if row["target_receipt_id"] == binding["target_receipt_id"]:
        calls = first_calls(run, binding)
        if not calls:
            return None
        request, dispatch = calls[-1], binding
    else:
        dispatch = (task_end.record or {}).get("terminal_dispatch")
        if (
            row["phase"] != "final" or not dispatch
            or dispatch["target_receipt_id"] != row["target_receipt_id"]
            or dispatch["dispatch_id"] == binding["dispatch_id"]
            or type(binding["dispatch_seq"]) is not int
            or type(binding["target_seq"]) is not int
            or dispatch["target_seq"] <= binding["target_seq"]
        ):
            return None
        occupied = {binding["dispatch_seq"], binding["target_seq"]}
        occupied.update(
            call[k] for call in binding["calls"] for k in ("reserved_seq", "submitted_seq")
            if type(call.get(k)) is int
        )
        if dispatch["dispatch_seq"] in occupied or dispatch["target_seq"] in occupied:
            return None
        # A single response can dispatch multiple calls. A later submission,
        # however, cannot reuse the original request or its attempt ID.
        if dispatch["attempt_id"] == run["initial_attempt_id"]:
            if not any(
                all(call.get(k) == dispatch[k] for k in (*_REQUEST, "submitted_seq"))
                and dispatch["tool_call_id"] in call.get("tool_call_ids", [])
                and dispatch["tool_call_id"] != binding["tool_call_id"]
                for call in first_calls(run, binding)
            ):
                return None
        elif (
            dispatch["submitted_seq"] <= binding["dispatch_seq"]
            or dispatch["submitted_seq"] in occupied
            or any(
                call.get("model_call_id") == dispatch["model_call_id"]
                or call.get("submission_ref") == dispatch["submission_ref"]
                for call in binding["calls"]
            )
        ):
            return None
        request = dispatch
    proof = {
        **{k: row[k] for k in ("run_id", "assessment_id", "source_ref", "source_tier", "verdict")},
        **{k: request[k] for k in _REQUEST},
        **{k: dispatch[k] for k in _DISPATCH},
        **({"rule_version": _REJECTION_RULE} if row["source_tier"] == "tool" else {"verifier_version": row["verifier_version"]}),
    }
    return proof if valid_outcome(proof, row["source_ref"], row["phase"]) else None


def is_clean_text(value, *, max_length: int = 128, required: bool = False) -> bool:
    """Validate a bounded single-token or plain text identifier without outer whitespace or NUL bytes."""
    return isinstance(value, str) and (bool(value) or not required) and len(value) <= max_length and value == value.strip() and "\x00" not in value


_SIGNATURE = ("task_signature", "signature_method", "signature_version", "signature_input_ref")


def delivered_unit(ctx, item):
    if (
        not _full(item)
        or not re.fullmatch("sha256:[0-9a-f]{64}", item.get("fragment_hash", ""))
        or item.get("category") not in ("experience", "tool")
        or item.get("agent_memory_version") != 1
        or item.get("owner_space") != ctx.agent_space_name()
        or not item.get("uri", "").startswith(f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/")
        or not all(
            item.get(k)
            for k in (
                "unit_key",
                "unit_revision",
                "content_generation",
                "content_hash",
                "node_created_at",
                "fragment_hash",
            )
        )
    ):
        return None
    identity = digest(
        ctx.account_id,
        item["owner_space"],
        canonical_uri(item["uri"]),
        item["node_created_at"],
        item["unit_key"],
    )
    return identity, digest(identity, item["content_generation"], item["content_hash"])


def exposure_groups(ctx, manifests, run, binding, receipts):
    calls = first_calls(run, binding)
    if not calls or ctx.agent_space_name() not in feedback_owners(ctx):
        return []
    heads = {}
    for _, r in chain_heads(receipts, "event_id"):
        if r.get("receipt_channel", "regular") == "regular" and r["run_id"] == run["run_id"]:
            heads.setdefault(CallItemKey.from_receipt(r), r)
    groups = defaultdict(list)
    for m in manifests:
        if (
            m.get("scope_id", feedback_scope(ctx)) != feedback_scope(ctx)
            or any(not m.get(k) or m[k] != run.get(k) for k in (*_SIGNATURE, "client_id", "run_id"))
            or m.get("attempt_id") != run["initial_attempt_id"]
            or not m.get("delivery_ref")
            or not m.get("completed_at")
            or not 0 < run.get("registered_seq", 0) < m.get("registered_seq", 0)
            or type(m.get("completed_seq")) is not int
            or not 0 < m.get("completed_seq", 0) < calls[-1]["submitted_seq"]
        ):
            continue
        for item in m["items"]:
            unit = delivered_unit(ctx, item)
            if unit:
                groups[unit].append((m, item))

    result = []
    for (identity, unit), copies in groups.items():
        ordered = sorted(
            copies,
            key=lambda x: (timestamp(x[0]["completed_at"]), x[0]["retrieval_id"], x[1]["item_id"]),
        )
        first, first_item = ordered[0]
        group = dict(
            unit_id=unit,
            identity=identity,
            first_item=[first["retrieval_id"], first_item["item_id"]],
            first_at=first["completed_at"],
            confirmed_item=None,
            shadow_exposure=0.0,
            discount_version=run.get("discount_version", "preset-v1"),
            call_items=[],
            unbound=0,
        )
        unknown = False
        for manifest, item in ordered:
            pair = [manifest["retrieval_id"], item["item_id"]]
            for call in calls:
                if manifest["completed_seq"] >= call["submitted_seq"]:
                    continue
                key = CallItemKey.from_call(run["run_id"], call, pair)
                group["call_items"].append(list(key))
                if pair not in call["items"]:
                    group["unbound"] += 1
                    unknown = True
                    continue
                receipt = heads.get(key)
                if not receipt or receipt["exposure"] == "unknown":
                    unknown = True
                elif receipt["exposure"] == "confirmed" and not group["confirmed_item"]:
                    validate_fragment(item, receipt)
                    group.update(
                        confirmed_item=pair,
                        submitted_at=call["submitted_at"],
                        registered_seq=manifest["registered_seq"],
                        confirmation_id=receipt["event_id"],
                    )
        if group["confirmed_item"]:
            group["shadow_exposure"] = 1.0
        elif unknown:
            group["shadow_exposure"] = run.get("shadow_discount", 0.5)
        result.append(group)
    return result


def contributions(ctx, manifests, events, *, run=None, binding=None, receipts=()):
    """One confirmed unit generation per run, independent of delivery multiplicity."""
    if not run or not binding:
        return []
    scope = feedback_scope(ctx)
    outcome = winner(
        [
            e
            for e in active_assessments(events)
            if e.get("scope_id", scope) == scope
            and e.get("phase") == "first"
            and task_evidence(e, run, binding)
        ]
    )
    if not outcome:
        return []
    samples = []
    for group in exposure_groups(ctx, manifests, run, binding, receipts):
        if not group["confirmed_item"]:
            continue
        rid, iid = group["confirmed_item"]
        item = next(
            i
            for m in manifests
            if m["retrieval_id"] == rid
            for i in m["items"]
            if i["item_id"] == iid
        )
        previous = ""
        if item.get("previous_generation") and item.get("previous_content_hash"):
            previous = digest(
                group["identity"], item["previous_generation"], item["previous_content_hash"]
            )
        samples.append(
            dict(
                account_id=ctx.account_id,
                agent_id=ctx.agent_id,
                scope_id=scope,
                access_id=access_scope(ctx),
                user_tag=digest(ctx.account_id, ctx.user_id),
                run=digest(scope, run["run_id"]),
                unit_id=group["unit_id"],
                identity=group["identity"],
                previous=previous,
                registered_seq=group["registered_seq"],
                submitted_at=group["submitted_at"],
                change_type=item.get("change_type", ""),
                inherited_at=item.get("inherited_at", ""),
                inherit_watermark=item.get("inherit_watermark", 0),
                observed_at=outcome["observed_at"],
                weight=_TIER_WEIGHT[outcome["source_tier"]],
                source_tier=outcome["source_tier"],
                reward=_REWARD[outcome["verdict"]],
                **{
                    k: run[k]
                    for k in (
                        "task_signature",
                        "signature_version",
                        "signature_method",
                        "learning_state",
                        "tool_version",
                        "environment_version",
                    )
                },
            )
        )
    return samples


def project(samples, **options):
    from core.feedback_utility import project as calculate

    return calculate(samples, **options)
