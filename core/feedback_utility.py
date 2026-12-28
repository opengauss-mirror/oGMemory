"""Read-time Beta posteriors from authorized, versioned per-run inputs."""

from collections import defaultdict
from dataclasses import asdict
from math import fsum, isfinite

from core.feedback import UtilityRecord, access_scope, digest, feedback_scope, timestamp


def family_key(sample):
    return (sample["task_signature"], sample["signature_method"], sample["signature_version"])


def _tasks(rows):
    return {s["run"]: s for s in rows}


def _counts(samples):
    return (
        fsum(s["mass"] * s["reward"] for s in samples),
        fsum(s["mass"] * (1 - s["reward"]) for s in samples),
    )


def _prior(data, unit, identity, me, minimum):
    # Exclude all runs by this user before checking each source bucket.
    peers = defaultdict(list)
    own = []
    for s in data:
        if s["user_tag"] == me:
            own.append(s)
        else:
            peers[s["unit_id"]].append(s)
    eligible = {
        key: values
        for key, values in peers.items()
        if len({s["user_tag"] for s in values}) >= minimum
    }
    if unit in eligible:
        return "agent", eligible[unit]
    account = _tasks(s for group in eligible.values() for s in group)
    if len({s["user_tag"] for s in account.values()}) >= minimum:
        return "account", list(account.values())
    used = {s["run"] for s in own if s["identity"] == identity}
    personal = _tasks(s for s in own if s["run"] not in used)
    return ("user", list(personal.values())) if personal else ("fixed", [])


def _predecessor(data, target):
    previous = target.get("previous")
    return [s for s in data if s["unit_id"] == previous and s["identity"] == target["identity"]]


def _narrow(data, target):
    if target.get("change_type") != "narrow" or not target.get("previous"):
        return data
    compatible = [
        s
        for s in _predecessor(data, target)
        if all(target.get(k) and s[k] == target[k] for k in ("tool_version", "environment_version"))
    ]
    already = {s["run"] for s in data if s["unit_id"] == target["unit_id"]}
    return data + [
        dict(s, unit_id=target["unit_id"]) for s in compatible if s["run"] not in already
    ]


def _posterior(data, target, me, at, gamma, k, a, b, minimum):
    unit = target["unit_id"]
    weighted = []
    for s in _narrow(data, target):
        elapsed = (at - timestamp(s["observed_at"])).total_seconds() / 86400
        if elapsed >= 0 and (mass := s["weight"] * gamma**elapsed) > 0:
            weighted.append(dict(s, mass=mass))
    own = [s for s in weighted if s["unit_id"] == unit and s["user_tag"] == me]
    source, parent = _prior(weighted, unit, target["identity"], me, minimum)
    ps, pf = _counts(parent)
    p0 = (ps + a) / (ps + pf + a + b)
    successes, failures = _counts(own)
    used = set(_tasks(own + parent))
    return dict(
        successes=successes,
        failures=failures,
        prior_source=source,
        parent_q=p0,
        distinct_users=len({s["user_tag"] for s in parent})
        if source in ("account", "agent")
        else 0,
        alpha=successes + k * p0,
        beta=failures + k * (1 - p0),
    ), used


def _inherit(data, target, used, me, at, gamma, k, a, b, minimum, watermark):
    cutoff = target.get("inherited_at")
    boundary = target.get("inherit_watermark")
    if (
        target.get("change_type") != "body"
        or not target.get("previous")
        or not cutoff
        or not boundary
        or (watermark and boundary > watermark)
        or timestamp(cutoff) > at
    ):
        return 0.0, 0.0
    time = timestamp(cutoff)
    eligible = [
        s
        for s in data
        if s["run"] not in used
        and 0 < s["registered_seq"] <= boundary
        and s.get("submitted_at")
        and timestamp(s["submitted_at"]) <= time
        and timestamp(s["observed_at"]) <= time
    ]
    previous = _predecessor(eligible, target)
    if not previous:
        return 0.0, 0.0
    old, _ = _posterior(eligible, previous[0], me, time, gamma, k, a, b, minimum)
    mass = old["successes"] + old["failures"]
    if old["prior_source"] == "agent":
        mass += fsum(
            s["weight"] * gamma ** ((time - timestamp(s["observed_at"])).total_seconds() / 86400)
            for s in previous
            if s["user_tag"] != me
        )
    return min(2.0, mass), old["alpha"] / (old["alpha"] + old["beta"])


def project(
    samples,
    *,
    ctx,
    as_of,
    watermark=0,
    gamma=0.99,
    k=5.0,
    a=1.0,
    b=1.0,
    minimum=5,
    targets=(),
    learning_state="online",
):
    """Produce a single user-specific posterior per target. No sub-threshold peer rows."""
    if (
        not all(isfinite(p) and p > 0 for p in (gamma, k, a, b))
        or gamma > 1
        or type(minimum) is not int
        or minimum < 1
    ):
        raise ValueError("Invalid posterior parameters")
    at = timestamp(as_of)
    me = digest(ctx.account_id, ctx.user_id)
    scope = feedback_scope(ctx)
    access = access_scope(ctx)
    families = defaultdict(dict)
    candidates = {}
    for s in samples:
        if (
            s["access_id"] != access
            or s["learning_state"] != learning_state
            or (s["user_tag"] == me and s["scope_id"] != scope)
            or timestamp(s["observed_at"]) > at
            or s["weight"] <= 0
        ):
            continue
        family = family_key(s)
        families[family][s["run"], s["unit_id"]] = s
        if s["user_tag"] == me:
            candidates[family, s["unit_id"]] = s
    for family, group in families.items():
        users = defaultdict(set)
        for s in group.values():
            if s["user_tag"] != me:
                users[s["unit_id"]].add(s["user_tag"])
                if len(users[s["unit_id"]]) >= minimum:
                    candidates.setdefault((family, s["unit_id"]), s)
    for s in targets:
        candidates[family_key(s), s["unit_id"]] = s
    results = []
    for (family, unit), target in sorted(candidates.items()):
        group = list(families[family].values())
        values, used = _posterior(group, target, me, at, gamma, k, a, b, minimum)
        h, q_old = _inherit(group, target, used, me, at, gamma, k, a, b, minimum, watermark)
        values["alpha"] += h * q_old
        values["beta"] += h * (1 - q_old)
        total = values["successes"] + values["failures"]
        results.append(
            asdict(
                UtilityRecord(
                    account_id=ctx.account_id,
                    owner_space=ctx.user_space_name(),
                    agent_id=ctx.agent_id,
                    scope_id=scope,
                    unit_id=unit,
                    task_signature=family[0],
                    signature_method=family[1],
                    signature_version=family[2],
                    learning_state=learning_state,
                    input_watermark=watermark,
                    as_of=as_of,
                    gamma=gamma,
                    prior_strength=k,
                    previous_unit_id=target.get("previous", ""),
                    inherited_weight=h,
                    effective_samples=total,
                    q=values["alpha"] / (values["alpha"] + values["beta"]),
                    sortable=total + h > 0 or values["prior_source"] != "fixed",
                    **values,
                )
            )
        )
    return results
