"""Source-bound assertions consumed by Dreaming."""

import json
import os
from bisect import bisect_left
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from hashlib import sha256
from itertools import chain

from core.memory_names import canonical_object_name, canonical_scope
from core.provenance_resolver import ProvenanceResolver

EVIDENCE_KEY = "dreaming_evidence_v1"
EVIDENCE_INPUT = "evidence_assertions"


def has_temporal_bounds(node):
    metadata = node.metadata
    assessment = metadata.get("dreaming_review", {})
    evidence = metadata.get(EVIDENCE_KEY)
    records = chain((metadata, assessment), assessment.get("facts", {}).values(),
                    evidence if isinstance(evidence, list) else ())
    return any(isinstance(record, dict) and (record.get("valid_from") or record.get("valid_to"))
               for record in records)


def memory_qualifiers(node):
    metadata = node.metadata
    who = str(metadata.get("who") or "")
    if (node.category == "preference" and node.owner_space.startswith("user:")
            and canonical_scope(who) in {"", "user", "<user>", "用户"}):
        who = node.owner_space.split(":", 1)[-1]
    return str(metadata.get("when") or ""), str(metadata.get("where") or ""), who


def enabled():
    return os.environ.get("OGMEM_DREAMING_ENABLED", "").lower() in {"1", "true"}


def merge_evidence(*groups, references=None):
    rows = {}
    for group in groups:
        if isinstance(group, list):
            for row in group:
                if isinstance(row, dict) and (references is None or (
                        isinstance(row.get("source_ref"), str) and row["source_ref"] in references)):
                    rows.setdefault(json.dumps(row, sort_keys=True, ensure_ascii=False), row)
    return list(rows.values())


def evidence_metadata(candidate, *contributors):
    merged = {}
    for key in (EVIDENCE_KEY, EVIDENCE_INPUT):
        rows = merge_evidence(candidate.metadata.get(key), *(source.metadata.get(key) for source in contributors))
        if rows:
            merged[key] = rows
    return {**candidate.metadata, **merged} if merged else candidate.metadata


def has_new_evidence(candidate, existing):
    incoming = candidate.metadata.get(EVIDENCE_KEY)
    if not incoming:
        return False
    previous = merge_evidence(existing.metadata.get(EVIDENCE_KEY))
    return merge_evidence(previous, incoming) != previous


def timestamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)
    except (OverflowError, ValueError):
        return None


def claim_text(value):
    return " ".join(value.split())


def fact_blocks(content, evidence_claims=()):
    blocks = []
    headings = {}
    for line in content.splitlines():
        if not line.strip():
            continue
        marker, _, title = line.partition(" ")
        if title.strip() and marker in ("#", "##", "###", "####", "#####", "######"):
            headings = {level: heading for level, heading in headings.items() if level < len(marker)}
            headings[len(marker)] = line
            continue
        if blocks and blocks[-1][0] == list(headings.values()) and line.startswith(("  ", "\t")):
            blocks[-1][1].append(line.rstrip())
        else:
            blocks.append((list(headings.values()), [line.rstrip()]))
    sorted_claims = sorted(evidence_claims)
    records = []
    index = 0
    while index < len(blocks):
        headers, body = blocks[index]
        claim = claim_text("\n".join(body).strip().removeprefix("- "))
        text, end = claim, index + 1
        for next_index in range(end, len(blocks)):
            next_headers, continuation = blocks[next_index]
            prefix = text + " "
            position = bisect_left(sorted_claims, prefix)
            if (next_headers != headers or position == len(sorted_claims)
                    or not sorted_claims[position].startswith(prefix)):
                break
            text = prefix + claim_text("\n".join(continuation))
            if text in evidence_claims:
                claim, end = text, next_index + 1
        records.append((claim, "\n".join([*headers, *(line for _, lines in blocks[index:end] for line in lines)])))
        index = end
    return records


@dataclass(frozen=True)
class Assertion:
    claim: str
    subject: str
    relation: str
    quote: str
    slot: str = ""
    value: str = ""
    valid_from: str = ""
    valid_to: str = ""
    effect: str = ""
    retain: bool = False
    scope_ref: str = ""
    durability: str = ""

    @classmethod
    def parse(cls, row):
        if not isinstance(row, dict):
            return None
        fields = {key: row.get(key, "") for key in (
            "claim", "subject", "relation", "quote", "slot", "value",
            "valid_from", "valid_to", "effect", "scope_ref", "durability",
        )}
        if any(not isinstance(value, str) for value in fields.values()):
            return None
        if not all(fields[key].strip() for key in ("claim", "subject", "quote")):
            return None
        assertion = cls(**fields, retain=row.get("retain") is True)
        start, end = timestamp(assertion.valid_from), timestamp(assertion.valid_to)
        if (assertion.relation not in ("supports", "refutes", "unknown")
                or assertion.durability not in ("", "long_term", "transient")
                or (assertion.valid_from and start is None)
                or (assertion.valid_to and end is None)
                or (start and end and start >= end)
                or bool(assertion.slot) != bool(assertion.value)):
            return None
        if assertion.effect == "correction":
            if not (assertion.relation == "supports" and start and assertion.slot.strip() and assertion.value.strip()):
                return None
        elif assertion.effect == "revocation":
            if not (assertion.relation == "refutes" and start and end is None):
                return None
        elif assertion.effect:
            return None
        return assertion


def archive_evidence_ref(value):
    if not isinstance(value, str):
        return None
    try:
        ref = ProvenanceResolver.parse_id(value)
    except ValueError:
        return None
    if (ref["version"] == 1 and ref["source_type"] == "archive" and ref["source_id"] and ref["detail"]
            and ProvenanceResolver.build_id("archive", ref["source_id"], ref["detail"]) == value):
        return ref["source_id"], set(ref["detail"])
    return None


def node_created_at(metadata):
    stored = timestamp(metadata.get("_storage_created_at") or metadata.get("created_at"))
    return stored.isoformat() if stored else ""


def matches_node_version(metadata, version, created_at=""):
    return metadata.get("version") == version and (not created_at or node_created_at(metadata) == created_at)


def archive_user_messages(messages, ids=None):
    users, seen = {}, set()
    for message in messages:
        if (not isinstance(message, dict) or not isinstance(msg_id := message.get("id"), str)
                or (ids is not None and msg_id not in ids)):
            continue
        if msg_id in seen:
            users.pop(msg_id, None)
        elif message.get("role") == "user" and isinstance(content := message.get("content"), str):
            users[msg_id] = content
        seen.add(msg_id)
    return users


def _revision(content):
    return sha256(content.encode("utf-8")).hexdigest()


def _cached_revision(content, revisions):
    if revisions is None:
        return _revision(content)
    if content not in revisions:
        revisions[content] = _revision(content)
    return revisions[content]


def archive_proof_matches(messages, proof, message_ids, *, revisions=None):
    """Verify one cited user message against the captured source revision."""
    message_id, quote = proof.get("message_id"), proof.get("quote")
    if not isinstance(message_id, str) or message_id not in message_ids or not isinstance(quote, str) or not quote:
        return False
    content = messages.get(message_id)
    return content is not None and quote in content and _cached_revision(content, revisions) == proof.get("source_revision")


def slice_contains_quote(quote, content, overlap=""):
    if quote in content:
        return True
    # Only a match ending in the new slice owns evidence across a hard cut.
    edge = len(quote) - 1
    return bool(overlap and edge > 0 and quote in overlap[-edge:] + content[:edge])


def bind_archive_evidence(rows, source_ref, messages, *, archive_messages=None, revisions=None):
    """Resolve a quote in the visible source and record the archived message revision."""
    if not (ref := archive_evidence_ref(source_ref)):
        return []
    users = archive_user_messages(messages, ref[1])
    originals = users if archive_messages is None else archive_user_messages(archive_messages, ref[1])
    overlap = messages[0].get("_fast_overlap", "") if archive_messages is not None and len(messages) == 1 else ""
    if revisions is None:
        revisions = {}
    bound = []
    for row in rows:
        if (assertion := Assertion.parse(row)) is None:
            continue
        matches = [msg_id for msg_id, content in users.items() if slice_contains_quote(assertion.quote, content, overlap)]
        if len(matches) == 1 and matches[0] in originals:
            msg_id = matches[0]
            payload = asdict(assertion)
            if not assertion.durability:
                payload.pop("durability")
            bound.append({
                **payload, "source_ref": source_ref, "message_id": msg_id,
                "source_revision": _cached_revision(originals[msg_id], revisions),
            })
    return bound


def verified_assertions(node, read_source):
    if read_source is None:
        return
    subject = canonical_object_name(node.metadata.get("object_name") or node.metadata.get("who")
                                    or node.owner_space.split(":", 1)[-1])
    scope = canonical_scope(node.metadata.get("scope_ref") or "")
    refs = node.metadata.get("provenance_ids") or ()
    rows = node.metadata.get(EVIDENCE_KEY)
    if not subject or not isinstance(rows, list) or not isinstance(refs, (list, tuple)):
        return
    archives, messages, revisions = {}, {}, {}
    for row in rows:
        assertion = Assertion.parse(row)
        if (assertion is None or assertion.relation == "unknown"
                or canonical_object_name(assertion.subject) != subject
                or canonical_scope(assertion.scope_ref) != scope):
            continue
        source_ref, msg_id = row.get("source_ref"), row.get("message_id")
        if (not isinstance(source_ref, str) or source_ref not in refs or not (ref := archive_evidence_ref(source_ref))
                or not isinstance(msg_id, str) or msg_id not in ref[1]):
            continue
        archive_id, ids = ref
        if archive_id not in archives:
            archives[archive_id] = read_source(archive_id)
        archive = archives[archive_id]
        if getattr(archive, "archive_id", None) != archive_id:
            continue
        if source_ref not in messages:
            messages[source_ref] = archive_user_messages(archive.messages, ids)
        content = messages[source_ref].get(msg_id)
        if content is None or assertion.quote not in content:
            continue
        message_key = archive_id, msg_id
        if message_key not in revisions:
            revisions[message_key] = _revision(content)
        if row.get("source_revision") != revisions[message_key]:
            continue
        occurrence = (archive.session_id or archive_id, msg_id)
        yield assertion, {
            "source_ref": source_ref,
            "message_id": msg_id,
            "source_revision": row["source_revision"],
            "occurrence_id": sha256(repr(occurrence).encode()).hexdigest(),
            "quote": assertion.quote,
            "weight": 4,
            "supports": assertion.relation == "supports",
        }
