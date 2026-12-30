# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Exact local edits of complete snapshots supplied to extraction."""

from __future__ import annotations

import hashlib
import math
import re
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from dataclasses import fields as dataclass_fields
from itertools import accumulate, islice
from typing import NamedTuple

from core.errors import ToolCallProtocolError
from core.models import CandidateMemory, ContextNode, RequestContext
from core.validation import MAX_ABSTRACT_LEN, MAX_OVERVIEW_LEN
from extraction import _exact_lcs as lcs
from extraction.schemas.registry import SchemaRegistry, schema_version_major
from extraction.snapshot_repair import (
    BULLET_PREFIX_RE,
    UNSCOPED_ENTITY_HEADING,
    expand_list_indentation,
    extract_missing_overflow,
    list_indent,
    merge_snapshot_overflow,
    salvage_snapshot,
)

INCREMENTAL_TOOLS = frozenset({"edit_memory", "append_memory"})
UPDATE_CATEGORIES = frozenset({"profile", "entity", "preference", "pattern"})
INCREMENTAL_REPLAY_KEY = "_fast_incremental_steps"
_COMMON_FIELDS = {"target_uri", "expected_version", "abstract", "overview", "confidence",
                  "evidence_quote", "attributed_speaker", "attribution_basis"}
_FRESH_EVIDENCE = {"evidence_quote", "attributed_speaker", "attribution_basis", "provenance_ids"}


def _normalize_whitespace_map(text: str) -> tuple[str, list[int]]:
    """Collapse CRLF->LF and strip trailing spaces/tabs before line breaks, mapping each char to source index."""
    chars: list[str] = []
    starts: list[int] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in ("\r", "\n"):
            while chars and chars[-1] in (" ", "\t"):
                chars.pop()
                starts.pop()
            chars.append("\n")
            starts.append(i)
            i += 2 if ch == "\r" and i + 1 < n and text[i + 1] == "\n" else 1
        else:
            chars.append(ch)
            starts.append(i)
            i += 1
    while chars and chars[-1] in (" ", "\t"):
        chars.pop()
        starts.pop()
    return "".join(chars), starts


def _find_unique_span(
    content: str, search: str, *, allow_whitespace_normalization: bool = False,
) -> tuple[int, int] | None:
    """Return the unique (start, end) span of search in content, or None if missing/ambiguous."""
    if not allow_whitespace_normalization:
        start = content.find(search)
        if start < 0 or content.find(search, start + 1) >= 0:
            return None
        return start, start + len(search)
    search_body = search.rstrip(" \t")
    trailing_ws = search[len(search_body):]
    norm_content, orig_starts = _normalize_whitespace_map(content)
    norm_body, _ = _normalize_whitespace_map(search_body)
    if not norm_body:
        return None
    if not trailing_ws:
        start = norm_content.find(norm_body)
        if start < 0 or norm_content.find(norm_body, start + 1) >= 0:
            return None
        end = start + len(norm_body)
        return orig_starts[start], orig_starts[end] if end < len(orig_starts) else len(content)

    match = None
    for suffix in ("\n", trailing_ws):
        needle = norm_body + suffix
        start = norm_content.find(needle)
        if start < 0:
            continue
        if match is not None or norm_content.find(needle, start + 1) >= 0:
            return None
        end = orig_starts[start + len(norm_body)]
        match = (orig_starts[start], end + (len(trailing_ws) if suffix == trailing_ws else 0))
    if norm_content.endswith(norm_body):
        if match is not None:
            return None
        return orig_starts[len(norm_content) - len(norm_body)], len(content)
    return match


def _line_hash(line: str) -> str:
    return hashlib.blake2b(line.encode("utf-8"), digest_size=8).hexdigest()


def _card_line_spans(text: str, keep_tail: bool = False):
    start = 0
    for br in re.finditer(r"\r\n?|\n", text):
        yield start, br.end(), text[start:br.start()]
        start = br.end()
    if keep_tail or start < len(text):
        yield start, len(text), text[start:]


def card_lines(text: str, *, keep_tail: bool = False) -> list[str]:
    return [line for _, _, line in _card_line_spans(text, keep_tail)]


class HashSpan(NamedTuple):
    hashes: list[str]
    start_line: int
    end_line: int


class LineSpan(NamedTuple):
    lines: list[str]
    start_line: int
    end_line: int
    prefix: str
    suffix: str


def _normalized_lines_with_span(content: str, span: tuple[int, int]) -> LineSpan:
    """Split normalized content into lines and locate the [start_line, end_line) covered by span."""
    start, end = span
    starts, _, lines = zip(*_card_line_spans(content, keep_tail=True), strict=True)
    start_line, last = bisect_right(starts, start) - 1, bisect_right(starts, end) - 1
    line_prefix = lines[start_line][:start - starts[start_line]]
    line_suffix = lines[last][end - starts[last]:].rstrip(" \t")
    norm_lines = [line.rstrip(" \t") for line in (lines if lines[-1] else lines[:-1])]
    return LineSpan(norm_lines, start_line, min(last + 1, len(norm_lines)), line_prefix, line_suffix)


class LinePair(NamedTuple):
    base_line: int
    current_line: int


def _locate_legacy_target(
    checkpoint: HashSpan, physical: LineSpan, physical_to_logical, lines,
) -> tuple[HashSpan, HashSpan] | None:
    current_logical_start = physical_to_logical[physical.start_line]
    current_logical_end = physical_to_logical[physical.end_line]
    current = list(map(_line_hash, lines))
    block = current[current_logical_start:current_logical_end]
    hashes, physical_start, physical_end = checkpoint
    if physical.end_line - physical.start_line != physical_end - physical_start or not block:
        return None
    matches = list(islice((i for i in _block_starts(hashes, block) if i >= physical_start), 2))
    if len(matches) != 1 or list(islice(_block_starts(current, block), 2)) != [current_logical_start]:
        return None
    base_logical_start = matches[0]
    # Legacy splitlines() erased separator identity on neighboring physical lines.
    if base_logical_start != physical_start or base_logical_start + len(block) != len(hashes):
        return None
    if physical.start_line and current_logical_start - physical_to_logical[physical.start_line - 1] != 1:
        return None
    base_span = HashSpan(hashes, base_logical_start, len(hashes))
    return base_span, HashSpan(current, current_logical_start, current_logical_end)


def _legacy_anchor_matches(content, checkpoint: HashSpan, physical, logical, heading):
    widths = (len(content[a:b].splitlines()) for a, b, _ in _card_line_spans(content))
    physical_to_logical, lines = list(accumulate(widths, initial=0)), logical.logical_lines
    blocks = _locate_legacy_target(checkpoint, physical, physical_to_logical, lines)
    if not blocks:
        return False
    base_span, current_span = blocks
    base, base_logical_start, _ = base_span
    logical_hashes, current_logical_start, current_logical_end = current_span
    context = logical.heading if current_logical_start == logical.start else _heading_context(lines, current_logical_start)
    if _checkpoint_heading(context) != heading:
        return False
    indices = [entry.line_index for entry in logical.heading]
    section = LinePair(-1, -1)
    if indices:
        starts = LinePair(base_logical_start + logical.start - current_logical_start, logical.start)
        original = _resolve_ancestors(base, logical_hashes, indices, starts, heading=True)
        if original is None:
            if base_logical_start != current_logical_start or base[:starts.base_line] != logical_hashes[:logical.start]:
                return False
            original = indices
        elif not _verify_resolved_ancestors(base, logical_hashes, original, indices, starts.base_line):
            return False
        section = LinePair(original[-1], indices[-1])
    ancestors = [entry.line_index for entry in logical.parent]
    parents = _edit_parent((lines[i] for i in physical_to_logical[:-1]), physical.start_line, physical.end_line)
    if parents and not ancestors:
        return False
    if ancestors or any(list_indent(line) >= 2 for line in lines[current_logical_start:current_logical_end]):
        offset = max(0, ancestors[-1] + 1 - current_logical_start) if ancestors else 0
        starts = LinePair(base_logical_start + offset, current_logical_start + offset)
        if not _legacy_parent_matches(base, lines, logical_hashes, starts, ancestors, section):
            return False
    left = 1
    if logical.parent and [physical_to_logical[e.line_index] for e in parents] != ancestors:
        left = max(left, current_logical_start - ancestors[0])
    return _matches_anchor_lines(base_span, current_span, left=left)


def _heading_level(line: str) -> int:
    return len(line) - len(line.lstrip("#")) if line.startswith(("##", "# ")) else 0


class HeadingOccurrence(NamedTuple):
    text: str
    line_index: int
    occurrence: int
    count: int


def _heading_context(norm_lines: list[str], line_index: int) -> tuple[HeadingOccurrence, ...]:
    stack, target = [], ()
    counts: dict[tuple[str, ...], int] = {}
    for idx, line in enumerate(norm_lines):
        if idx == line_index:
            target = tuple(stack)
        if level := _heading_level(line):
            while stack and stack[-1][0] >= level:
                stack.pop()
            path = (stack[-1][1] if stack else ()) + (line.strip(),)
            counts[path] = counts.get(path, 0) + 1
            stack.append((level, path, idx, counts[path] - 1))
    return tuple(HeadingOccurrence(path[-1], idx, occ, counts[path]) for _, path, idx, occ in target)


def _checkpoint_heading(entries):
    path = [e.text for e in entries]
    return [path, entries[-1].occurrence, entries[-1].count] if entries else [[], 0, 0]


def append_heading_anchor(content: str) -> list:
    lines = content.splitlines()
    return _checkpoint_heading(_heading_context([*lines, ""], len(lines)))


def _starts_section(line: str) -> bool:
    return line.startswith("## ") and bool(line[3:].strip())


def _first_nonempty_line(text: str) -> str:
    return next((line for line in text.splitlines() if line.strip()), "")


def _append_section_start(lines: list[str], first: str) -> int:
    if not _starts_section(first):
        child_level = _heading_level(first)
        for index in range(len(lines) - 1, -1, -1):
            level = _heading_level(lines[index])
            if level and (not child_level or level < child_level):
                return index + 1
    return 0


def _append_parent(lines: list[str], child_indent: int) -> tuple[int | None, list[str] | None]:
    stack: list[tuple[int, int, str]] = []
    paths: Counter[tuple[str, ...]] = Counter()
    for index, line in enumerate(lines):
        line = expand_list_indentation(line).rstrip(" \t")
        body = line.lstrip(" ")
        if not body:
            continue
        indent = len(line) - len(body)
        if indent >= child_indent:
            continue
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if BULLET_PREFIX_RE.match(body):
            stack.append((indent, index, line))
            paths[tuple(entry[2] for entry in stack)] += 1
    if not stack:
        return None, None
    path = tuple(entry[2] for entry in stack)
    return stack[-1][1], list(path) if paths[path] == 1 else None


def append_parent_anchor(content: str, text: str) -> list[str] | None:
    first = _first_nonempty_line(text)
    if (indent := list_indent(first)) >= 2:
        lines = content.splitlines()
        _, anchor = _append_parent(lines[_append_section_start(lines, first):], indent)
        return anchor
    return None


def _append_preserves_target(content: str, text: str, step: dict) -> bool:
    first = _first_nonempty_line(text)
    if _starts_section(first):
        return True
    if list_indent(first) >= 2:
        expected_parent = step.get("append_parent")
        if expected_parent is None or append_parent_anchor(content, text) != expected_parent:
            return False
    current = append_heading_anchor(content)
    expected_heading = step.get("append_heading")
    if expected_heading is None:
        return not any(heading.startswith("##") for heading in current[0])
    return current == expected_heading


class HeadingEntry(NamedTuple):
    line_index: int
    text: str


class ParentEntry(NamedTuple):
    line_index: int
    indent: int
    text: str


def _edit_parent(lines, start, end) -> tuple[ParentEntry, ...]:
    stack = []
    for index, line in enumerate(islice(lines, end)):
        if _heading_level(line):
            stack.clear()
            continue
        line = expand_list_indentation(line).rstrip(" \t")
        if not line.strip():
            continue
        indent = list_indent(line)
        level = indent if indent >= 2 else 0
        while stack and stack[-1].indent >= level:
            stack.pop()
        if index >= start and stack:
            return tuple(stack)
        stack.append(ParentEntry(index, indent, line.lstrip(" ")))
    return ()


class LineContext(NamedTuple):
    start: int
    logical_lines: list[str]
    heading: tuple[HeadingOccurrence, ...]
    parent: tuple[ParentEntry, ...]


def _edit_context(content, span) -> LineContext:
    lines = [line.rstrip(" \t") for line in content.splitlines()]
    first, last = (len(lines) - len(content[pos:].splitlines()) for pos in span)
    return LineContext(first, lines, _heading_context(lines, first), _edit_parent(lines, first, last + 1))


@dataclass(frozen=True)
class LogicalAnchor:
    heading: tuple[HeadingEntry, ...]
    parents: tuple[ParentEntry, ...]
    logical_hashes: list[str]

    @classmethod
    def decode(cls, anchor):
        heading, parents = anchor.get("logical_heading"), anchor.get("edit_parents")
        hashes = anchor.get("logical_hashes", anchor["line_hashes"])
        if not all(isinstance(rows, list) for rows in (heading, parents, hashes)):
            return None
        if any(not isinstance(r, list) or len(r) != 2 for r in heading):
            return None
        if any(not isinstance(r, list) or len(r) != 3 or type(r[1]) is not int for r in parents):
            return None
        return cls(tuple(HeadingEntry(i, text) for text, i in heading), tuple(ParentEntry(*r) for r in parents), hashes)

    @classmethod
    def capture(cls, logical, lines, hashes):
        if (logical.parent or logical.heading) and logical.logical_lines != lines:
            hashes = list(map(_line_hash, logical.logical_lines))
        return cls(tuple(HeadingEntry(e.line_index, e.text) for e in logical.heading), logical.parent, hashes)

    def encode(self, hashes):
        data = {"logical_heading": [[e.text, e.line_index] for e in self.heading],
                "edit_parents": list(map(list, self.parents))}
        if self.logical_hashes is not hashes:
            data["logical_hashes"] = self.logical_hashes
        return data

    def matches(self, other):
        if [e.text for e in self.heading] != [e.text for e in other.heading]:
            return False
        if [(e.indent, e.text) for e in self.parents] != [(e.indent, e.text) for e in other.parents]:
            return False
        for base, current in ((self.heading, other.heading), (self.parents, other.parents)):
            pairs = [(a.line_index, b.line_index) for a, b in zip(base, current, strict=True)]
            if not _all_lcs_alignments_include_pairs(self.logical_hashes, other.logical_hashes, pairs):
                return False
        return True


def _anchor_for_span(content: str, span: tuple[int, int]) -> dict[str, object]:
    norm_lines, start_line, end_line, line_prefix, line_suffix = _normalized_lines_with_span(content, span)
    hashes = list(map(_line_hash, norm_lines))
    logical = LogicalAnchor.capture(_edit_context(content, span), norm_lines, hashes)
    return {
        "line_split": "crlf",
        "line_hashes": hashes,
        "start_line": start_line,
        "end_line": end_line,
        "line_prefix": line_prefix,
        "line_suffix": line_suffix,
        **logical.encode(hashes),
    }


def _resolve_ancestors(base, current, indices, starts, section=LinePair(-1, -1), *, heading=False):
    def count(rows, start, end):
        return max(0, bisect_right(rows, end - 1) - bisect_right(rows, start - 1))

    left, right = map(lcs.line_positions, (base, current))
    fwd = bwd = None
    root, current_root = section
    resolved, lo, prev_t = [], root + 1, current_root
    for t in indices:
        h = current[t]
        source, target = left.get(h, ()), right[h]
        candidates = source[bisect_right(source, lo - 1):]
        if len(candidates) > 1:
            if len(source) == len(target) and count(source, root + 1, lo) != count(target, current_root + 1, prev_t + 1):
                return None
            if fwd is None:
                fwd = lcs._lcs_prefix(base, current, checkpoints=set(indices))
                bwd = lcs._lcs_prefix(base[::-1], current[::-1], checkpoints={len(current) - i - 1 for i in indices})
                full = fwd(len(base))
            candidates = [b for b in candidates if 1 + fwd(b, t) + bwd(len(base) - b - 1, len(current) - t - 1) == full]
        if len(candidates) != 1:
            return None
        b = candidates[0]
        if heading and len(source) > 1 and count(source, lo, starts.base_line) != count(target, prev_t + 1, starts.current_line):
            if b != t or count(source, b + 1, starts.base_line):
                return None
        resolved.append(b)
        lo, prev_t = b + 1, t
    return resolved


def _all_lcs_alignments_include_pairs(base, current, pairs):
    for b, t in pairs:
        if type(b) is not int or type(t) is not int:
            return False
        if not (0 <= b < len(base) and 0 <= t < len(current)) or base[b] != current[t]:
            return False
    if any(b >= nb or t >= nt for (b, t), (nb, nt) in zip(pairs, pairs[1:])):
        return False

    # Split at the mandatory pair nearest the combined midpoint of both windows.
    stack = [(0, len(base), 0, len(current), pairs)]
    while stack:
        b_lo, b_hi, t_lo, t_hi, sub = stack.pop()
        if not sub:
            continue
        center = b_lo + b_hi + t_lo + t_hi
        k = min(range(len(sub)), key=lambda i: abs(2 * sum(sub[i]) - center))
        b, t = sub[k]
        left, right = base[b_lo:b_hi], current[t_lo:t_hi]
        edge = b - b_lo, t - t_lo
        if lcs._lcs_through(left, right, *edge) <= lcs._exact_lcs_len(left, right, forbid=edge):
            return False
        stack.append((b_lo, b, t_lo, t, sub[:k]))
        stack.append((b + 1, b_hi, t + 1, t_hi, sub[k + 1:]))
    return True


def compute_edit_anchor(
    content: str, search: str, *, allow_whitespace_normalization: bool = False,
) -> dict[str, object] | None:
    span = _find_unique_span(content, search, allow_whitespace_normalization=allow_whitespace_normalization)
    return _anchor_for_span(content, span) if span is not None else None


@lcs.bounded_replay
def _edit_anchor_matches(content: str, span: tuple[int, int], expected: dict[str, object]) -> bool:
    """Verify via strict diff3 that span maps unambiguously to untouched original lines.

    Requires at least one untouched separator line between the edited span and any
    concurrent change (matching standard git/diff3 touching-hunk conflict semantics),
    plus matching heading and list ancestry.
    """
    base_hashes = expected.get("line_hashes")
    b_start = expected.get("start_line")
    b_end = expected.get("end_line")
    if (
        not isinstance(base_hashes, list)
        or type(b_start) is not int
        or type(b_end) is not int
        or not (0 <= b_start < b_end <= len(base_hashes))
    ):
        return False

    lcs.charge(len(base_hashes))
    lines = _normalized_lines_with_span(content, span)
    theirs_lines, t_start, t_end, line_prefix, line_suffix = lines
    if line_prefix != expected.get("line_prefix") or line_suffix != expected.get("line_suffix"):
        return False

    logical = _edit_context(content, span)
    if "line_split" not in expected:
        heading = [expected.get(key) for key in ("headings", "heading_occurrence", "heading_count")]
        checkpoint = HashSpan(base_hashes, b_start, b_end)
        return "edit_parents" not in expected and _legacy_anchor_matches(content, checkpoint, lines, logical, heading)
    base_span = HashSpan(base_hashes, b_start, b_end)
    anchor = LogicalAnchor.decode(expected)
    if expected["line_split"] != "crlf" or anchor is None:
        return False
    theirs_hashes = [_line_hash(line) for line in theirs_lines]
    return (anchor.matches(LogicalAnchor.capture(logical, theirs_lines, theirs_hashes))
            and _matches_anchor_lines(base_span, HashSpan(theirs_hashes, t_start, t_end)))


def _verify_resolved_ancestors(base, current, original, ancestors, start):
    return original[-1] < start and _all_lcs_alignments_include_pairs(
        base, current, list(zip(original, ancestors, strict=True))
    )


def _legacy_parent_matches(base, lines, logical_hashes, starts, ancestors, section):
    start, current = starts
    if not ancestors or list_indent(lines[ancestors[0]]) >= 2:
        first = start - current + section.current_line
        return base[first:start] == logical_hashes[section.current_line:current] if section.current_line >= 0 else base[:start] == logical_hashes[:current]
    # Every optimum consumes the entire common suffix on at least one side.
    # A parent absent from both earlier prefixes must then align by ordinal.
    suffix = lcs.common_suffix(base, logical_hashes, min(len(base), len(logical_hashes)))
    shift = len(base) - len(logical_hashes)
    first = ancestors[0]
    parent = logical_hashes[first]
    if (first >= len(logical_hashes) - suffix and first + shift > section.base_line
            and parent not in base[:-suffix] and parent not in logical_hashes[:-suffix]):
        return ancestors[-1] + shift < start
    original = _resolve_ancestors(base, logical_hashes, ancestors, starts, section)
    if not original or not _verify_resolved_ancestors(base, logical_hashes, original, ancestors, start):
        return False
    blank = _line_hash("")
    for b, t, end, stop in zip(original, ancestors, original[1:] + [start], ancestors[1:] + [current]):
        interval = iter(logical_hashes[t + 1:stop])
        if any(h != blank and h not in interval for h in base[b + 1:end]):
            return False
    return True


def _matches_anchor_lines(base_span: HashSpan, theirs_span: HashSpan, *, left=1) -> bool:
    """Require an unambiguous diff3 mapping and an untouched line between changes."""
    base_hashes, b_start, b_end = base_span
    theirs_hashes, t_start, t_end = theirs_span
    m, k = len(base_hashes), len(theirs_hashes)
    limit = min(m, k)
    prefix = 0
    while prefix < limit and base_hashes[prefix] == theirs_hashes[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and base_hashes[m - 1 - suffix] == theirs_hashes[k - 1 - suffix]:
        suffix += 1

    # O(N) fast paths when the edited span sits wholly inside the untouched prefix or suffix.
    neighbors = [base_hashes[i] for i in (b_start - 1, b_end) if 0 <= i < m]
    if left == 1 and b_end <= prefix:
        if t_start != b_start or t_end != b_end:
            return False
        if b_end == m == k or (b_end < prefix and all(h not in base_hashes[prefix:] and h not in theirs_hashes[prefix:] for h in neighbors)):
            return True
    b_suf, t_suf = m - suffix, k - suffix
    if left == 1 and b_start >= b_suf:
        if t_start - b_start != k - m or t_end - b_end != k - m:
            return False
        if b_start == t_suf == 0 or (b_start > b_suf and all(h not in base_hashes[:b_suf] and h not in theirs_hashes[:t_suf] for h in neighbors)):
            return True

    if b_end - b_start != t_end - t_start or (b_start == 0) != (t_start == 0) or (b_end == m) != (t_end == k):
        return False
    b1, t1 = max(0, b_start - left), max(0, t_start - left)
    b2, t2 = min(m, b_end + 1), min(k, t_end + 1)
    if base_hashes[b1:b2] != theirs_hashes[t1:t2]:
        return False

    before = lcs._exact_lcs_len(base_hashes[:b1], theirs_hashes[:t1])
    after = lcs._exact_lcs_len(base_hashes[b2:], theirs_hashes[t2:])
    total = before + (b2 - b1) + after
    # Mandatory endpoints force every pair inside equal, aligned windows.
    edges = {(b1, t1), (b_start, t_start), (b_end - 1, t_end - 1), (b2 - 1, t2 - 1)}
    return all(total > lcs._exact_lcs_len(base_hashes, theirs_hashes, forbid=edge) for edge in edges)


def _append_block_present(content: str, text: str) -> bool:
    """Return True only when text already appears in content as complete consecutive line(s) (O(N+M) KMP)."""
    content_lines = [line.rstrip(" \t") for line in content.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    raw_block = [line.rstrip(" \t") for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    start = 0
    end = len(raw_block)
    while start < end and not raw_block[start]:
        start += 1
    while end > start and not raw_block[end - 1]:
        end -= 1
    block_lines = raw_block[start:end]
    m = len(block_lines)
    if m == 0:
        return True
    first = block_lines[0]
    content_lines = content_lines[_append_section_start(content_lines, first):]
    if (indent := list_indent(first)) >= 2:
        parent, _ = _append_parent(content_lines, indent)
        if parent is None:
            raise ToolCallProtocolError("incremental memory update requires a parent list item for nested append")
        content_lines = [expand_list_indentation(line) for line in content_lines[parent + 1:]]
        block_lines = [expand_list_indentation(line) for line in block_lines]
    if m > len(content_lines):
        return False
    if m == 1:
        return block_lines[0] in content_lines
    return next(_block_starts(content_lines, block_lines), None) is not None


def _block_starts(content_lines, block_lines):
    m = len(block_lines)
    lps = [0] * m
    prefix_len = 0
    for i in range(1, m):
        while prefix_len and block_lines[i] != block_lines[prefix_len]:
            prefix_len = lps[prefix_len - 1]
        if block_lines[i] == block_lines[prefix_len]:
            prefix_len += 1
            lps[i] = prefix_len
    matched = 0
    for stop, line in enumerate(content_lines, 1):
        while matched and line != block_lines[matched]:
            matched = lps[matched - 1]
        if line == block_lines[matched]:
            matched += 1
            if matched == m:
                yield stop - m
                matched = lps[matched - 1]


def _derive_views_from_content(content: str, category: str) -> tuple[str, str]:
    lines = content.splitlines()
    if category in {"entity", "preference"}:
        lines = [line.strip() for line in lines if line.strip().startswith("- ")] or lines
    lines = [line.strip() for line in lines if line.strip()]
    overview_lines: list[str] = []
    total = 0
    for line in lines:
        item = line if category not in {"entity", "preference"} or line.startswith("- ") else f"- {line}"
        needed = len(item) + (1 if overview_lines else 0)
        if total + needed > MAX_OVERVIEW_LEN:
            if not overview_lines:
                overview_lines.append(item[:MAX_OVERVIEW_LEN].rstrip())
            break
        overview_lines.append(item)
        total += needed
    overview = "\n".join(overview_lines).strip()
    first = overview_lines[0] if overview_lines else content
    if first.startswith("- "):
        first = first[2:]
    abstract = " ".join(first.split())[:MAX_ABSTRACT_LEN].rstrip()
    return abstract, overview


def build_incremental_tools() -> list[dict]:
    common = {
        "target_uri": {"type": "string", "minLength": 1},
        "expected_version": {"type": "integer", "minimum": 1},
        "abstract": {"type": "string", "minLength": 1, "maxLength": MAX_ABSTRACT_LEN},
        "overview": {"type": "string", "minLength": 1, "maxLength": MAX_OVERVIEW_LEN},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "evidence_quote": {"type": "string", "minLength": 1},
        "attributed_speaker": {"type": "string", "minLength": 1},
        "attribution_basis": {"type": "string", "enum": ["self_first_person", "self_named", "other_named"]},
    }
    description = (
        "Update ONLY a profile, entity, preference or pattern whose full body and version "
        "were successfully read in this extraction. Identity and unchanged facts are kept "
        "locally. Never use a catalog, list or summary as read authorization. Return complete "
        "updated abstract and overview summarizing the whole resulting memory. For profile "
        "supply NEW source evidence_quote, attributed_speaker and attribution_basis; never "
        "copy old evidence as support for a new change. For preference supply current evidence "
        "when available. Multiple edits to one read version are applied in call order. "
        "event/case, skill/tool and new memories require their extract_* tools. "
    )
    tools = []
    for name, fields, instruction in (
        ("edit_memory", {"search": {"type": "string", "minLength": 1},
                         "replacement": {"type": "string"}},
         "Replace one exact substring in content. search must occur exactly once; no fuzzy matching."),
        ("append_memory", {"text": {"type": "string", "minLength": 1}},
         "Append nonempty text to content. An exact text already present is not appended again."),
    ):
        tools.append({"name": name, "description": description + instruction,
                      "input_schema": {"type": "object", "properties": {**common, **fields},
                                       "required": ["target_uri", "expected_version", "abstract", "overview", "confidence", *fields],
                                       "additionalProperties": False}})
    return tools


def incremental_read_key(inputs: dict) -> tuple[str, int]:
    if not isinstance(inputs, dict):
        raise ToolCallProtocolError("incremental memory update requires object arguments")
    uri, version = inputs.get("target_uri"), inputs.get("expected_version")
    if not isinstance(uri, str) or not uri.strip() or type(version) is not int or version < 1:
        raise ToolCallProtocolError("incremental memory update requires a read URI and positive integer version")
    return uri, version


def materialize_incremental_input(
    name: str, inputs: dict, registry: SchemaRegistry,
    read_nodes: dict[str, ContextNode] | None, ctx: RequestContext | None,
    current_content: str | None = None,
    *,
    allow_whitespace_normalization: bool = False,
    derive_missing_views: bool = False,
    strict_append_dedup: bool = False,
) -> tuple[str, dict]:
    """Produce schema input without reading storage or accepting identity from the model."""
    def reject(reason):
        raise ToolCallProtocolError("incremental memory update " + reason)

    fields = {"search", "replacement"} if name == "edit_memory" else {"text"}
    if not isinstance(inputs, dict) or inputs.keys() - (_COMMON_FIELDS | fields):
        reject("contains unsupported fields")
    uri, version = incremental_read_key(inputs)
    if ctx is None:
        reject("requires a read URI and positive integer version")
    node = (read_nodes or {}).get(uri)
    if (node is None or node.uri != uri or type(node.metadata.get("version")) is not int
            or node.metadata["version"] != version):
        reject("requires the complete snapshot of that successful read")
    schema = registry.get_compatible(node.category)
    if (node.category not in UPDATE_CATEGORIES or schema is None or not schema.enabled
            or schema.operation_mode != "upsert"
            or not (schema.is_single_file if node.category == "profile" else schema.is_multi_file)):
        reject("does not support this category or schema")
    stored_schema = node.metadata.get("schema_version")
    if stored_schema is not None and schema_version_major(stored_schema) != schema_version_major(schema.version):
        reject("has an incompatible stored schema")
    owner = ctx.user_space_name() if schema.owner_scope == "user" else ctx.agent_space_name()
    from core.uri_resolver import URIResolver

    resolver = URIResolver(registry)
    directory = (resolver.resolve(node.category, {}, ctx) if schema.is_single_file
                 else resolver.get_directory_uri(node.category, ctx).rstrip("/"))
    valid_path = uri == directory if schema.is_single_file else uri.rsplit("/", 1)[0] == directory
    expected_context_type = "SKILL" if node.category == "pattern" else "MEMORY"
    if node.owner_space != owner or node.context_type != expected_context_type or not valid_path or not resolver.validate_uri(uri, ctx):
        reject("must retain the current category and owner namespace")
    if not all(isinstance(value, str) and value.strip() for value in (node.abstract, node.overview, node.content)):
        reject("requires a complete nonempty read body")
    if not derive_missing_views:
        for field in ("abstract", "overview"):
            if not isinstance(inputs.get(field), str) or not inputs[field].strip():
                reject("requires complete abstract and overview")
    confidence = inputs.get("confidence")
    if type(confidence) not in (int, float) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
        reject("requires confidence between zero and one")
    for field in _FRESH_EVIDENCE & inputs.keys():
        if not isinstance(inputs[field], str) or not inputs[field].strip():
            reject("requires nonempty current evidence and attribution")
    content = node.content if current_content is None else current_content
    if name == "edit_memory":
        search, replacement = inputs.get("search"), inputs.get("replacement")
        if not isinstance(search, str) or not search.strip() or not isinstance(replacement, str):
            reject("requires nonempty search and string replacement")
        span = _find_unique_span(
            content, search, allow_whitespace_normalization=allow_whitespace_normalization,
        )
        if span is None:
            reject("search must match exactly once")
        content = content[:span[0]] + replacement + content[span[1]:]
    else:
        text = inputs.get("text")
        if not isinstance(text, str) or not text.strip():
            reject("requires nonempty append text")
        already_present = _append_block_present(content, text) if strict_append_dedup else (text in content)
        if not already_present:
            content += ("" if content.endswith("\n") else "\n") + text
    if not content.strip():
        reject("cannot leave empty content")
    routing_key = node.metadata.get("routing_key")
    if not isinstance(routing_key, str) or not routing_key.strip():
        reject("requires the stored routing identity")
    # Retain schema fields and identity, but obtain evidence only from this call.
    full = {field.name: node.metadata[field.name] for field in schema.fields
            if field.name in node.metadata and field.name not in _FRESH_EVIDENCE}
    full.update({key: value for key, value in inputs.items() if key not in fields})
    if derive_missing_views:
        derived_abstract, derived_overview = _derive_views_from_content(content, node.category)
        raw_abstract = full.get("abstract")
        if not isinstance(raw_abstract, str) or not raw_abstract.strip():
            full["abstract"] = derived_abstract
        raw_overview = full.get("overview")
        if not isinstance(raw_overview, str) or not raw_overview.strip():
            full["overview"] = derived_overview
    full.update(content=content, routing_key=routing_key,
                object_name=node.metadata.get("object_name", ""), scope_ref=node.metadata.get("scope_ref", ""))
    return schema.tool_name, full


class _ComposedIncrementalCandidate(CandidateMemory):
    # Not a dataclass field: source checks must not change serialized memory or digests.
    source_steps: tuple[CandidateMemory, ...]


def incremental_source_steps(candidate: CandidateMemory) -> tuple[CandidateMemory, ...]:
    steps = getattr(candidate, "source_steps", None)
    return steps if isinstance(candidate, _ComposedIncrementalCandidate) and steps else (candidate,)


def coalesce_incremental_edits(entries: list[tuple[bool, CandidateMemory]]) -> list[CandidateMemory]:
    """Keep the final composed edit per read version; reject mixed snapshot contracts."""
    modes: dict[str, bool] = {}
    positions: dict[tuple[str, int | None], int] = {}
    result = []
    for incremental, candidate in entries:
        uri = candidate.target_uri
        if uri:
            if uri in modes and modes[uri] != incremental:
                raise ToolCallProtocolError("cannot mix incremental and complete snapshot operations for one target")
            modes[uri] = incremental
        key = (uri, candidate.expected_version)
        if incremental and key in positions:
            position = positions[key]
            previous = result[position]
            composed = _ComposedIncrementalCandidate(**{
                field.name: getattr(candidate, field.name) for field in dataclass_fields(CandidateMemory)
            })
            composed.confidence = min(previous.confidence, candidate.confidence)
            composed.source_steps = incremental_source_steps(previous) + incremental_source_steps(candidate)
            prev_steps = list(previous.metadata.get(INCREMENTAL_REPLAY_KEY, []))
            curr_steps = list(candidate.metadata.get(INCREMENTAL_REPLAY_KEY, []))
            if prev_steps or curr_steps:
                composed.metadata = {**candidate.metadata, INCREMENTAL_REPLAY_KEY: [*prev_steps, *curr_steps]}
            result[position] = composed
        else:
            if incremental:
                positions[key] = len(result)
            result.append(candidate)
    return result


def fast_target_identity_matches(
    current_node: ContextNode,
    candidate: CandidateMemory,
    ctx: RequestContext,
) -> bool:
    """Return whether current_node still matches candidate's verified scope/identity."""
    from commit.identity_resolver import MemoryIdentityResolver
    from core.memory_names import canonical_scope

    if current_node.uri != candidate.target_uri:
        return False
    if not MemoryIdentityResolver._in_scope(current_node, candidate, ctx):
        return False
    if candidate.category != "profile" and not MemoryIdentityResolver._names_match(current_node, candidate):
        return False
    if candidate.category == "preference":
        stored_holder = MemoryIdentityResolver._self_holder(current_node.metadata.get("who"), ctx)
        incoming_holder = MemoryIdentityResolver._self_holder(candidate.who, ctx)
        if stored_holder != incoming_holder and not ({stored_holder, incoming_holder} <= {"", canonical_scope(ctx.user_id)}):
            return False
    return True


@lcs.bounded_replay
def replay_fast_incremental_candidate(
    candidate: CandidateMemory,
    current_node: ContextNode,
    registry: SchemaRegistry,
    ctx: RequestContext,
    *,
    card_format_enabled: bool = False,
    activation_enabled: bool | None = None,
) -> CandidateMemory | None:
    """Reapply validated Fast incremental steps onto a refreshed target version with 0 LLM calls."""
    steps = candidate.metadata.get(INCREMENTAL_REPLAY_KEY)
    if not isinstance(steps, list) or not steps:
        return None
    version = current_node.metadata.get("version")
    if type(version) is not int or version < 1 or not fast_target_identity_matches(current_node, candidate, ctx):
        return None
    from dataclasses import replace

    from core.validation import validate_attribution, validate_candidate
    from extraction.card_format import validate_memory_card
    from extraction.tool_builder import parse_fast_incremental_draft

    content = current_node.content
    replayed = None
    try:
        for step in steps:
            if not isinstance(step, dict):
                return None
            tool_name = step.get("tool")
            raw_inputs = step.get("input")
            if tool_name not in INCREMENTAL_TOOLS or not isinstance(raw_inputs, dict):
                return None
            if tool_name == "edit_memory" and isinstance(step.get("anchor"), dict):
                search = raw_inputs.get("search")
                if not isinstance(search, str) or not search.strip():
                    return None
                span = _find_unique_span(content, search, allow_whitespace_normalization=True)
                if span is None or not _edit_anchor_matches(content, span, step["anchor"]):
                    return None
            if tool_name == "append_memory":
                text = raw_inputs.get("text")
                if not isinstance(text, str) or not _append_preserves_target(content, text, step):
                    return None
            step_activation = (
                bool(step["activation_enabled"])
                if "activation_enabled" in step
                else bool(activation_enabled)
            )
            step_inputs = {**raw_inputs, "target_uri": current_node.uri, "expected_version": version}
            replayed = parse_fast_incremental_draft(
                tool_name,
                step_inputs,
                registry,
                read_nodes={current_node.uri: current_node},
                ctx=ctx,
                current_content=content,
                activation_enabled=step_activation,
            )
            salvaged_overflow = step.get("salvaged_overflow")
            if isinstance(salvaged_overflow, str) and salvaged_overflow.strip():
                entity_card = card_format_enabled and replayed.category == "entity"
                missing = extract_missing_overflow(
                    replayed.content, [salvaged_overflow],
                    unscoped_heading=UNSCOPED_ENTITY_HEADING if entity_card else "",
                )
                if missing:
                    replayed = replace(
                        replayed,
                        content=merge_snapshot_overflow(replayed.content, missing, entity_card=entity_card),
                    )
            step_abstract, step_overview = _derive_views_from_content(replayed.content, replayed.category)
            replayed, _ = salvage_snapshot(
                replace(replayed, abstract=step_abstract, overview=step_overview),
                card_format_enabled=card_format_enabled,
            )
            content = replayed.content
        if replayed is None:
            return None
        abstract, overview = _derive_views_from_content(content, replayed.category)
        preserved_metadata = {**replayed.metadata, **candidate.metadata}
        revised = replace(
            candidate,
            when=replayed.when,
            who=candidate.who if candidate.category == "preference" and candidate.who else replayed.who,
            where=replayed.where,
            tool_stats=replayed.tool_stats,
            content=content,
            abstract=abstract,
            overview=overview,
            expected_version=version,
            metadata=preserved_metadata,
        )
        revised = validate_candidate(validate_attribution(revised, user_id=ctx.user_id))
        if card_format_enabled:
            validate_memory_card(revised)
        return revised
    except Exception:
        return None
