# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Bounded, source-preserving L2 evidence for composed memory context."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, fields, replace
from enum import Enum
from functools import partial
from typing import Any

from core.models import RetrievedBlock
from retrieval.error_policy import FATAL_READ_ERRORS, FATAL_RETRIEVAL_ERRORS
from retrieval.identity import canonical_uri, memory_identity, memory_unit_key


def has_evidence_field_value(block) -> bool:
    """Return True when any evidence field is present, intentionally treating '' as provided."""
    return any(getattr(block, field, None) is not None for field in ("abstract", "overview", "content_excerpt"))


@dataclass(frozen=True, kw_only=True)
class RenderedFragment:
    source: RetrievedBlock
    body: str
    rendered: str
    ranges: list[list[int]]
    budget_chars: int
    overview: bool
    byte_truncated: bool = False
    output_truncated: bool = False


@dataclass(frozen=True)
class EvidenceLimits:
    max_candidates: int = 15
    max_node_bytes: int = 64 * 1024
    max_total_bytes: int = 256 * 1024
    max_blocks: int = 256
    max_block_bytes: int = 1024
    max_embedding_blocks: int = 96
    max_embedding_bytes: int = 64 * 1024
    max_query_bytes: int = 4096


LIMITS = EvidenceLimits()


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


def _clip(text: str, limit: int) -> str:
    return text.encode("utf-8")[:max(0, limit)].decode("utf-8", errors="ignore")


def hydrate_evidence(items, read_memory, ctx, limits=LIMITS, *, read_many=None, observe=False):
    """Read canonical candidates with caller ACL before selecting passages."""
    hydrated, diagnostics, seen = [], [], set()
    total_bytes = 0
    reads = 0
    candidates = []
    requests = []
    for item in items:
        if item.get("category") == "code":
            candidates.append((item, None))
            continue
        uri = canonical_uri(item.get("uri", ""))
        identity = memory_identity(uri, item.get("metadata"))
        unit_key = identity[1]
        if identity in seen:
            continue
        seen.add(identity)
        if reads >= limits.max_candidates:
            continue
        entry = {"uri": uri, "selected_ranges": []}
        if unit_key:
            entry["unit_key"] = unit_key
        diagnostics.append(entry)
        if not uri:
            entry["reason"] = "missing_uri"
            continue
        reads += 1
        candidates.append((item, entry))
        requests.append((uri, unit_key or None))

    blocks = None
    if read_many is not None and requests:
        try:
            blocks = read_many(requests, ctx)
        except FATAL_READ_ERRORS:
            raise
        except Exception:
            pass
    for item, entry in candidates:
        if entry is None:
            hydrated.append(item)
            continue
        uri = entry["uri"]
        unit_key = entry.get("unit_key")
        try:
            if blocks is None:
                block = read_memory(uri, ctx, **({"unit_key": unit_key} if unit_key else {}))
            else:
                block = blocks[(uri, unit_key)]
                if isinstance(block, Exception):
                    raise block
        except FATAL_READ_ERRORS:
            raise
        except Exception as exc:
            entry["reason"] = "read_failed"
            entry["error_kind"] = type(exc).__name__
            continue
        if not has_evidence_field_value(block):
            entry["reason"] = "read_failed"
            continue
        # compose performs another canonical read after search. A graph score
        # must never be attached to new content or a changed source/path here.
        from retrieval.edge_retrieval_contract import graph_snapshot_matches
        if not graph_snapshot_matches(block, item.get("metadata") or {}, ctx, read_memory,
                                      diagnostics=entry if observe else None):
            if entry.pop("access_denied", 0):
                entry["error_kind"] = "AccessDeniedError"
            entry["reason"] = "graph_snapshot_changed"
            continue
        hydrated_item = {**item, "uri": uri}
        for key in ("abstract", "overview", "content", "category", "context_type"):
            field = "content_excerpt" if key == "content" else key
            value = getattr(block, field, None)
            if isinstance(value, str) and (key != "context_type" or value):
                hydrated_item[key] = value
            elif key in ("abstract", "overview", "content"):
                hydrated_item.pop(key, None)
        metadata = getattr(block, "metadata", None)
        hydrated_item["metadata"] = {
            **{
                key: value
                for key, value in (item.get("metadata") or {}).items()
                if key not in {"when", "who"}
            },
            **(metadata if isinstance(metadata, dict) else {}),
        }
        if (item.get("metadata") or {}).get("scene_expanded"):
            hydrated_item["metadata"]["scene_expanded"] = True
        content = hydrated_item.get("content", "")
        length = _size(content)
        entry.update(content_chars=len(content), content_bytes=length)
        if length > limits.max_node_bytes:
            hydrated_item["content"] = ""
            entry["reason"] = entry["byte_limit_reason"] = "node_byte_limit"
        elif total_bytes + length > limits.max_total_bytes:
            hydrated_item["content"] = ""
            entry["reason"] = entry["byte_limit_reason"] = "total_byte_limit"
        else:
            total_bytes += length
            entry["reason"] = "ready" if content else "summary_only"
        if observe:
            hydrated_item["_feedback_source"] = block
        hydrated_item["_evidence_diagnostic"] = entry
        hydrated.append(hydrated_item)
    return hydrated, {
        "read_count": reads,
        "candidate_limit": limits.max_candidates,
        "candidate_limit_skipped": max(0, len(seen) - reads),
        "admitted_content_bytes": total_bytes,
        "sources": diagnostics,
    }


@dataclass(frozen=True)
class _Passage:
    start: int
    end: int
    heading: str
    bounds: tuple[int, int] | None = None


@dataclass(frozen=True)
class _ScoredPassage:
    input_index: int
    passage: _Passage
    text: str
    lexical_overlap: float


@dataclass(frozen=True)
class _EvidencePlan:
    input_index: int
    item: dict[str, Any]
    header: str
    content: str
    blocks: list[_Passage]
    minimum_budget: int


def _passages(content: str, limits: EvidenceLimits) -> list[_Passage]:
    """Group nearby lines, preserving headings and original character offsets."""
    passages = []
    headings: list[tuple[int, str]] = []
    start = end = 0
    heading = ""
    for line in content.splitlines(keepends=True):
        match = re.match(r"^(#{1,6})\s+(.+)", line)
        if match:
            if end > start:
                passages.append(_Passage(start, end, heading))
            level = len(match[1])
            headings = [(depth, title) for depth, title in headings if depth < level]
            headings.append((level, line.strip()))
            heading = _clip("\n".join(title for _, title in headings), 256)
            start = end
        line_end = end + len(line)
        while _size(content[start:line_end]) > limits.max_block_bytes:
            if end > start:
                passages.append(_Passage(start, end, heading))
                start = end
            else:
                piece = _clip(content[start:line_end], limits.max_block_bytes)
                boundary = max(piece.rfind(". "), piece.rfind("。"), piece.rfind("; "))
                cut = start + (boundary + 1 if boundary > len(piece) // 2 else len(piece))
                passages.append(_Passage(start, cut, heading))
                start = end = cut
        end = line_end
    if end > start:
        passages.append(_Passage(start, end, heading))
    return passages


def _terms(text: str) -> set[str]:
    text = text.casefold()
    return set(re.findall(r"\w+", text)) | {
        text[index:index + 2] for index in range(len(text) - 1)
        if text[index:index + 2].isalnum()
    }


def _cosine(left, right) -> float:
    dot = sum(a * b for a, b in zip(left, right))
    norm = math.sqrt(sum(a * a for a in left) * sum(b * b for b in right))
    return dot / norm if norm else 0.0


def _heading(item: dict) -> str:
    abstract = _clip(str(item.get("abstract") or ""), 512)
    lines = [f"- [{item.get('category') or 'memory'}] {abstract}",
             f"  URI: {item.get('uri', '')}"]
    metadata = item.get("metadata") or {}
    if memory_unit_key(metadata):
        lines.append(f"  unit_key: {memory_unit_key(metadata)}")
        if metadata.get("unit_revision") is not None:
            lines.append(f"  unit_revision: {metadata['unit_revision']}")
    for key in ("when", "source_uri", "source_session_id"):
        if metadata.get(key):
            lines.append(f"  {key}: {_clip(str(metadata[key]), 256)}")
    return "\n".join(lines)


def _render_passage(content, block, start, end):
    prefix = block.heading + "\n" if block.heading else ""
    return f"{prefix}[chars {start}:{end}]\n{content[start:end]}"


# Share the native evidence format with scored passage selection.
HEADER_BREAK = "\n"
EVIDENCE_BREAK = "\n\n"
evidence_heading = _heading
render_passage = _render_passage


class DeliveryStatus(Enum):
    FULL_CONTENT = ("full_content", True)
    SELECTED_PASSAGES = ("selected_passages", True)
    SUMMARY_ONLY = ("summary_only", True)
    HEADING_ONLY = ("heading_only", True)
    HEADING_ONLY_REJECTED = ("heading_only_rejected", False)
    REJECTED = ("rejected", False)
    HEADING_ONLY_BUDGET = ("heading_only_budget", False)
    OUTPUT_BUDGET = ("output_budget", False)
    CANDIDATE_LIMIT = ("candidate_limit", False)

    def __init__(self, reason: str, counts_as_delivered: bool) -> None:
        self.reason = reason
        self.counts_as_delivered = counts_as_delivered


@dataclass(frozen=True)
class EvidenceEntry:
    input_index: int
    delivery_status: DeliveryStatus
    text: str | None = None


_TRUNCATED_DELIVERY_STATUSES = frozenset({
    DeliveryStatus.SELECTED_PASSAGES, DeliveryStatus.HEADING_ONLY_BUDGET, DeliveryStatus.OUTPUT_BUDGET,
})


@dataclass(frozen=True)
class _DeliveryDiagnostic:
    native_ranking: str | None = None
    selected_ranges: list[list[int]] | None = None
    delivered_chars: int | None = None
    delivered_bytes: int | None = None
    delivery_reason: str | None = None
    source_field: str | None = None
    reason: str | None = None
    output_truncated: bool | None = None

    @classmethod
    def for_delivery(cls, delivery_status: DeliveryStatus, *, native_ranking: str = "unscored",
                     selected_ranges: list[list[int]] | None = None, delivered_bytes: int = 0,
                     reason: str | None = None, output_truncated: bool | None = None) -> _DeliveryDiagnostic:
        if reason is None and delivery_status is DeliveryStatus.OUTPUT_BUDGET:
            reason = delivery_status.reason
        if output_truncated is None and delivery_status is not DeliveryStatus.CANDIDATE_LIMIT:
            output_truncated = delivery_status in _TRUNCATED_DELIVERY_STATUSES
        ranges = [] if selected_ranges is None else selected_ranges
        return cls(native_ranking, ranges, sum(end - start for start, end in ranges),
                   delivered_bytes, delivery_status.reason, reason=reason, output_truncated=output_truncated)


def _reset_delivery_diagnostic(item, index: int) -> None:
    entry = item.get("_evidence_diagnostic", {})
    read_reason = entry.setdefault("read_reason", entry.get("reason"))
    for field in fields(_DeliveryDiagnostic):
        entry.pop(field.name, None)
    if read_reason is not None:
        entry["reason"] = read_reason
    entry["input_index"] = index


def _write_delivery_diagnostic(item, diagnostic: _DeliveryDiagnostic, *, preserve_read_reason: bool = False) -> None:
    entry = item.get("_evidence_diagnostic", {})
    for field in fields(_DeliveryDiagnostic):
        if preserve_read_reason and field.name == "reason":
            continue
        if (value := getattr(diagnostic, field.name)) is not None:
            entry[field.name] = value


def record_delivery(item, index, status, text=None, *, preserve_read_reason=True, reset=True, **kwargs):
    if reset:
        _reset_delivery_diagnostic(item, index)
    _write_delivery_diagnostic(item, _DeliveryDiagnostic.for_delivery(status, **kwargs),
                               preserve_read_reason=preserve_read_reason)
    return EvidenceEntry(index, status, text)


def select_evidence(items, query, max_chars, *, embedder_factory=None, limits=LIMITS,
                    allowed_ranges=None, fragments=None, replay=None):
    """Select complete source spans within Compose's character budget."""
    entries, stats = select_evidence_entries(
        enumerate(items), query, max_chars, embedder_factory=embedder_factory, limits=limits,
        preserve_read_reason=False, allowed_ranges=allowed_ranges, fragments=fragments, replay=replay,
    )
    return assemble_evidence(items, entries, max_chars, stats)


def assemble_evidence(items, entries, max_chars, stats):
    entries = sorted(entries, key=lambda entry: entry.input_index)
    text = EVIDENCE_BREAK.join(entry.text for entry in entries if entry.text is not None)
    uris, units = [], []
    for entry in entries:
        if entry.text is None or not entry.delivery_status.counts_as_delivered:
            continue
        item = items[entry.input_index]
        uri, key = memory_identity(item.get("uri", ""), item.get("metadata"))
        uris.append(uri)
        if key:
            units.append({"uri": uri, "unit_key": key})
    return text, {**stats, "delivered_uris": uris, "delivered_units": units,
            "output_bytes": _size(text), "output_chars": len(text),
            "output_budget_chars": max(0, max_chars), "estimated_tokens": math.ceil(len(text) / 4)}


def select_evidence_entries(indexed_items, query, max_chars, *, embedder_factory, limits,
                             preserve_read_reason: bool = True, allowed_ranges=None, fragments=None, replay=None):
    indexed_items = list(indexed_items)
    record = partial(record_delivery, preserve_read_reason=preserve_read_reason, reset=False)
    entries, stats = [], {"embedding_text_count": 0, "embedding_input_bytes": 0}
    for input_index, item in indexed_items:
        _reset_delivery_diagnostic(item, input_index)
    if max_chars <= 0:
        for input_index, item in indexed_items:
            entries.append(record(item, input_index, DeliveryStatus.OUTPUT_BUDGET))
        return entries, stats
    for input_index, item in indexed_items[limits.max_candidates:]:
        entries.append(record(item, input_index, DeliveryStatus.CANDIDATE_LIMIT))
    query = _clip(query, limits.max_query_bytes)
    remaining = max(0, max_chars)
    plans = []
    admitted = []
    restricted: dict[int, tuple[str, list[tuple[int, int]]]] = {}
    def header_break(item):
        return len(HEADER_BREAK) if item.get("content") or item.get("overview") else 0

    def full_cost(item, header):
        body = restricted[id(item)][0] if id(item) in restricted else item.get("content") or item.get("overview") or ""
        return len(header) + header_break(item) + len(body)

    def total_full_chars(pairs):
        return sum(full_cost(item, header) for item, header in pairs) + max(0, len(pairs) - 1) * len(EVIDENCE_BREAK)

    for input_index, item in indexed_items[:limits.max_candidates]:
        spans = (allowed_ranges or {}).get(id(item))
        if spans == []:
            entries.append(record(item, input_index, DeliveryStatus.REJECTED, reason="rejected"))
            continue
        if len(_heading(item)) + header_break(item) > max_chars:
            entries.append(record(item, input_index, DeliveryStatus.OUTPUT_BUDGET))
            continue
        if item.get("category") == "skill" and item.get("overview"):
            item = {**item, "content": item["overview"]}
            _write_delivery_diagnostic(item, _DeliveryDiagnostic(source_field="overview"))
        if spans:
            raw = item.get("content") or item["overview"]
            if item.get("content"):
                rendered = EVIDENCE_BREAK.join(_render_passage(raw, _Passage(a, b, ""), a, b) for a, b in spans)
                restricted[id(item)] = rendered, spans
            else:
                # Preserve native prefix clipping for summaries, without embedding them.
                item = {**item, "overview": EVIDENCE_BREAK.join(raw[a:b] for a, b in spans)}
                _write_delivery_diagnostic(item, _DeliveryDiagnostic(source_field="overview"))
        admitted.append((input_index, item))
    full_chars = total_full_chars([(item, _heading(item)) for _, item in admitted])
    all_fit = full_chars <= max_chars
    for index, (input_index, item) in enumerate(admitted):
        header = _heading(item)
        content = item.get("content") or ""
        separator_chars = len(EVIDENCE_BREAK) if index else 0
        # Rendering spends at most each entry's share, so later shares can only grow.
        allowance = max(0, max_chars // len(admitted) - len(header) - separator_chars - header_break(item))
        block_limits = replace(
            limits, max_block_bytes=max(64, min(limits.max_block_bytes, allowance // 2)),
        )
        blocks: list[_Passage] = []
        if not all_fit and content:
            if id(item) in restricted:
                for a, b in restricted[id(item)][1]:
                    blocks.extend(_Passage(a + p.start, a + p.end, p.heading, (a, b))
                                  for p in _passages(content[a:b], block_limits))
            else:
                blocks = _passages(content, block_limits)
        body_cost = min(64, len(item.get("overview") or ""))
        if content:
            body_cost = min(len(content), min(
                (len(_render_passage(content, b, b.start, b.end)) for b in blocks), default=len(content)))
        minimum_budget = len(header) + separator_chars + header_break(item) + body_cost
        plans.append(_EvidencePlan(input_index, item, header, content, blocks, minimum_budget))
    # Admit a ranked prefix with room for complete, already prepared source spans.
    while (not all_fit and len(plans) > 1
           and max(plan.minimum_budget for plan in plans) > max_chars // len(plans)):
        plan = plans.pop()
        item, header, content = plan.item, plan.header, plan.content
        full_chars -= full_cost(item, header) + len(EVIDENCE_BREAK)
        all_fit = full_chars <= max_chars
        entries.append(record(item, plan.input_index, DeliveryStatus.OUTPUT_BUDGET))
    def sample_lexical(active_plans):
        candidates, rankings = [], {}
        query_terms = _terms(query)
        for plan in active_plans:
            if not plan.blocks:
                continue
            for block in plan.blocks:
                text = block.heading + "\n" + plan.content[block.start:block.end]
                overlap = len(query_terms & _terms(text)) / max(1, len(query_terms))
                candidates.append(_ScoredPassage(plan.input_index, block, text, overlap))
            rankings[plan.input_index] = "lexical"
        if len(candidates) > limits.max_blocks:
            ranked = sorted(candidates, key=lambda candidate: -candidate.lexical_overlap)
            focused = ranked[:limits.max_blocks // 2]
            rest = [candidate for candidate in candidates if candidate not in focused]
            count = limits.max_blocks - len(focused)
            candidates = focused + [rest[index * len(rest) // count] for index in range(count)]
        return candidates, rankings, {(c.input_index, c.passage.start): c.lexical_overlap for c in candidates}

    candidates, rankings, scores = ([], {}, {}) if all_fit else sample_lexical(plans)
    semantic_candidates: list[_ScoredPassage] = []
    if candidates and query and embedder_factory:
        ranked = sorted(candidates, key=lambda candidate: -candidate.lexical_overlap)
        focused = ranked[:limits.max_embedding_blocks // 2]
        rest = [candidate for candidate in candidates if candidate not in focused]
        count = min(len(rest), limits.max_embedding_blocks - len(focused))
        ranked = focused + [rest[index * len(rest) // count] for index in range(count)]
        used_bytes = _size(query)
        for candidate in ranked:
            text = _clip(candidate.text, limits.max_block_bytes)
            if len(semantic_candidates) >= limits.max_embedding_blocks:
                break
            if used_bytes + _size(text) > limits.max_embedding_bytes:
                break
            semantic_candidates.append(replace(candidate, text=text))
            used_bytes += _size(text)
        try:
            embedder = embedder_factory()
            texts = [query] + [candidate.text for candidate in semantic_candidates]
            stats.update(embedding_text_count=len(texts), embedding_input_bytes=used_bytes)
            vectors = embedder.embed_texts(texts)
            if len(vectors) != len(texts):
                raise ValueError("embedding_count")
            semantic_scores = {key: overlap * 0.1 for key, overlap in scores.items()}
            for candidate, vector in zip(semantic_candidates, vectors[1:]):
                similarity = max(-1.0, min(1.0, _cosine(vectors[0], vector)))
                semantic_scores[candidate.input_index, candidate.passage.start] = (
                    (similarity + 1.0) * 0.45 + candidate.lexical_overlap * 0.1
                )
            scores = semantic_scores
            stats["ranking"] = "semantic"
            path = "semantic"
        except FATAL_RETRIEVAL_ERRORS:
            raise
        except Exception as exc:
            stats.update(ranking="lexical", embedding_error=type(exc).__name__)
            path = "semantic_fallback"
        for candidate in semantic_candidates:
            rankings[candidate.input_index] = path
    else:
        stats["ranking"] = "lexical" if candidates else "full_content"
    if replay is not None:
        from core.evidence import digest

        replay["semantic_enabled"] = embedder_factory is not None
        replay["semantic_inputs"] = [
            [c.input_index, c.passage.start, c.passage.end, digest(c.text)] for c in semantic_candidates
        ]
        replay["passages"] = [
            [c.input_index, c.passage.start, c.passage.end, c.lexical_overlap, scores[c.input_index, c.passage.start]]
            for c in candidates
        ]
    stats["passage_count"] = len(candidates)
    for index, plan in enumerate(plans):
        item, header, content = plan.item, plan.header, plan.content
        allowance = remaining if all_fit else remaining // (len(plans) - index)
        separator_chars = len(EVIDENCE_BREAK) if any(entry.text is not None for entry in entries) else 0
        body_budget = allowance - len(header) - separator_chars - header_break(item)
        if body_budget < 0:
            entries.append(record(item, plan.input_index, DeliveryStatus.OUTPUT_BUDGET))
            continue
        ranges = []
        overview_truncated = False
        chosen = restricted.get(id(item))
        if chosen and len(chosen[0]) <= body_budget:
            body, ranges = chosen[0], [list(pair) for pair in chosen[1]]
        elif not chosen and content and len(content) <= body_budget:
            body = content
            ranges = [[0, len(content)]]
        elif content:
            accepted = []
            eligible = [block for block in plan.blocks if (plan.input_index, block.start) in scores]
            for block in sorted(eligible, key=lambda block: -scores[plan.input_index, block.start]):
                start = max(0, block.start - 80)
                end = min(len(content), block.end + 80)
                if block.bounds:
                    start, end = max(start, block.bounds[0]), min(end, block.bounds[1])
                if any(start < old_end and end > old_start for old_start, old_end, _ in accepted):
                    continue
                passage = _render_passage(content, block, start, end)
                separator = len(EVIDENCE_BREAK) if accepted else 0
                if len(passage) + separator > body_budget:
                    start, end = block.start, block.end
                    passage = _render_passage(content, block, start, end)
                cost = len(passage) + separator
                if cost <= body_budget:
                    accepted.append((start, end, passage))
                    body_budget -= cost
            accepted.sort()
            body = EVIDENCE_BREAK.join(text for _, _, text in accepted)
            ranges = [[start, end] for start, end, _ in accepted]
        else:
            overview = item.get("overview") or ""
            body = overview[:body_budget]
            overview_truncated = len(body) < len(overview)
        rendered = header + (HEADER_BREAK + body if body else "")
        remaining -= len(rendered) + separator_chars
        content_status = None
        if content:
            if ranges == [[0, len(content)]]:
                content_status = DeliveryStatus.FULL_CONTENT
            elif ranges:
                content_status = DeliveryStatus.SELECTED_PASSAGES
            else:
                content_status = DeliveryStatus.OUTPUT_BUDGET
        if body:
            delivery_status = content_status or DeliveryStatus.SUMMARY_ONLY
        elif content or item.get("overview"):
            delivery_status = DeliveryStatus.HEADING_ONLY_BUDGET
        else:
            delivery_status = DeliveryStatus.HEADING_ONLY
        entries.append(record(
            item, plan.input_index, delivery_status, rendered, native_ranking=rankings.get(plan.input_index, "unscored"),
            selected_ranges=ranges, delivered_bytes=_size(body), reason=content_status.reason if content_status else None,
            output_truncated=True if overview_truncated else None,
        ))
        if fragments is not None and "_feedback_source" in item:
            entry = item.get("_evidence_diagnostic", {})
            fragments.append(RenderedFragment(
                source=item["_feedback_source"], body=body, rendered=rendered,
                ranges=list(ranges), budget_chars=allowance,
                overview=entry.get("source_field") == "overview",
                byte_truncated=bool(entry.get("byte_limit_reason")),
                output_truncated=overview_truncated or delivery_status in _TRUNCATED_DELIVERY_STATUSES,
            ))
    return entries, stats
