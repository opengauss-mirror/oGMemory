"""Target identity and reuse policy for shared-space publication."""

from __future__ import annotations

from server.space_privacy import has_redaction_marker
from server.space_rules import digest


def evidence_fingerprint(sources) -> str:
    return digest(sorted((s["uri"], s["sha256"]) for s in sources))


def reusable_target_eligible(previous: dict, rule_rev: int, evidence_hash: str) -> bool:
    return (previous["state"] in {"ACTIVE", "RECOMPUTING"}
            and previous["kind"] == "experience" and previous["rule_rev"] == rule_rev
            and previous["evidence_fingerprint"] == evidence_hash)


def stored_topic_identity(item: dict) -> str | None:
    metadata = item["metadata"]
    identity = metadata.get("topic_identity")
    return digest(metadata["topic"]) if identity == "" else identity


def stored_topic_matches(item: dict, plan: dict) -> bool | None:
    identity = stored_topic_identity(item)
    return None if identity is None else identity == plan.get("topic_digest")


def legacy_plain_topic_digest(item: dict) -> str | None:
    topic = item["metadata"]["topic"]
    return None if has_redaction_marker(topic) else digest(topic)


def topic_matches(item: dict, plan: dict, *, allow_legacy_plain: bool = False) -> bool:
    matched = stored_topic_matches(item, plan)
    if matched is not None:
        return matched
    if not allow_legacy_plain:
        return False
    legacy = legacy_plain_topic_digest(item)
    return legacy is not None and legacy == plan.get("topic_digest")


def reuses_target(
    plan: dict,
    previous: dict,
    rule_rev: int,
    evidence_hash: str,
    *,
    allow_legacy_plain: bool = False,
    allow_preserve_legacy: bool = False,
) -> bool:
    if not reusable_target_eligible(previous, rule_rev, evidence_hash):
        return False
    if allow_preserve_legacy and plan.get("preserve_legacy_topic") and stored_topic_identity(previous) is None:
        return True
    return topic_matches(previous, plan, allow_legacy_plain=allow_legacy_plain)
