"""Exact local edits of complete snapshots supplied to extraction."""

from __future__ import annotations

import difflib
import hashlib
import math
from collections import Counter
from dataclasses import fields as dataclass_fields

from core.errors import ToolCallProtocolError
from core.models import CandidateMemory, ContextNode, RequestContext
from core.validation import MAX_ABSTRACT_LEN, MAX_OVERVIEW_LEN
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
_MAX_DIFF3_PAIR_COMPARISONS = 50_000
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


def _normalized_lines_with_span(content: str, span: tuple[int, int]) -> tuple[list[str], int, int, str, str]:
    """Split normalized content into lines and locate the [start_line, end_line) covered by span."""
    start, end = span
    before = content[:start].replace("\r\n", "\n").replace("\r", "\n")
    matched = content[start:end].replace("\r\n", "\n").replace("\r", "\n")
    after = content[end:].replace("\r\n", "\n").replace("\r", "\n")

    before_lines = before.split("\n")
    matched_lines = matched.split("\n")
    after_lines = after.split("\n")

    line_prefix = before_lines[-1]
    line_suffix = after_lines[0].rstrip(" \t")
    start_line = len(before_lines) - 1
    end_line = start_line + len(matched_lines)

    norm_lines = [line.rstrip(" \t") for line in (before + matched + after).splitlines()]
    end_line = min(end_line, len(norm_lines))
    return norm_lines, start_line, end_line, line_prefix, line_suffix


def _heading_level(line: str) -> int:
    return len(line) - len(line.lstrip("#")) if line.startswith(("##", "# ")) else 0


def _heading_context(norm_lines: list[str], line_index: int) -> tuple[list[str], int, int]:
    """Return (heading_path, 0-based section occurrence, total occurrences of path) at line_index."""
    stack: list[tuple[int, str]] = []
    counts: dict[tuple[str, ...], int] = {}
    target_path: tuple[str, ...] = ()
    target_occ = 0
    for idx, line in enumerate(norm_lines):
        if idx == line_index:
            target_path = tuple(text for _, text in stack)
            target_occ = counts.get(target_path, 1) - 1
        if level := _heading_level(line):
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, line.strip()))
            path = tuple(text for _, text in stack)
            counts[path] = counts.get(path, 0) + 1
    return list(target_path), target_occ, counts.get(target_path, 0)


def append_heading_anchor(content: str) -> list:
    lines = content.splitlines()
    return list(_heading_context([*lines, ""], len(lines)))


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


def _anchor_for_span(content: str, span: tuple[int, int]) -> dict[str, object]:
    """Capture 3-way diff line hashes, exact span boundaries, and heading occurrence for an edit."""
    norm_lines, start_line, end_line, line_prefix, line_suffix = _normalized_lines_with_span(content, span)
    headings, heading_occ, heading_count = _heading_context(norm_lines, start_line)
    return {
        "line_hashes": [_line_hash(line) for line in norm_lines],
        "start_line": start_line,
        "end_line": end_line,
        "line_prefix": line_prefix,
        "line_suffix": line_suffix,
        "headings": headings,
        "heading_occurrence": heading_occ,
        "heading_count": heading_count,
    }


def compute_edit_anchor(
    content: str, search: str, *, allow_whitespace_normalization: bool = False,
) -> dict[str, object] | None:
    span = _find_unique_span(content, search, allow_whitespace_normalization=allow_whitespace_normalization)
    return _anchor_for_span(content, span) if span is not None else None


def _edit_anchor_matches(content: str, span: tuple[int, int], expected: dict[str, object]) -> bool:
    """Verify via strict diff3 that span maps unambiguously to untouched original lines.

    Requires at least one untouched separator line between the edited span and any
    concurrent change (matching standard git/diff3 touching-hunk conflict semantics),
    plus identical enclosing heading path and section occurrence count.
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

    theirs_lines, t_start, t_end, line_prefix, line_suffix = _normalized_lines_with_span(content, span)
    if line_prefix != expected.get("line_prefix") or line_suffix != expected.get("line_suffix"):
        return False

    headings, heading_occ, heading_count = _heading_context(theirs_lines, t_start)
    if (
        headings != expected.get("headings")
        or heading_occ != expected.get("heading_occurrence")
        or heading_count != expected.get("heading_count")
    ):
        return False

    theirs_hashes = [_line_hash(line) for line in theirs_lines]
    m, k = len(base_hashes), len(theirs_hashes)
    limit = min(m, k)
    prefix = 0
    while prefix < limit and base_hashes[prefix] == theirs_hashes[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and base_hashes[m - 1 - suffix] == theirs_hashes[k - 1 - suffix]:
        suffix += 1

    # O(N) fast paths when the edited span sits wholly inside the untouched prefix or suffix.
    if b_end <= prefix:
        if t_start != b_start or t_end != b_end:
            return False
        return (b_end < prefix) or (b_end == m and prefix == k)
    b_suf, t_suf = m - suffix, k - suffix
    if b_start >= b_suf:
        if t_start - b_start != k - m or t_end - b_end != k - m:
            return False
        return (b_start > b_suf) or (b_start == 0 and t_suf == 0)

    # Bound worst-case SequenceMatcher work on repeated lines to prevent lock stalls.
    lo = max(0, prefix - 1)
    hi_b = min(m, b_suf + 1)
    hi_t = min(k, t_suf + 1)
    rem_base = base_hashes[lo:hi_b]
    rem_theirs = theirs_hashes[lo:hi_t]
    rem_theirs_counts = Counter(rem_theirs)
    if sum(cnt * rem_theirs_counts.get(h, 0) for h, cnt in Counter(rem_base).items()) > _MAX_DIFF3_PAIR_COMPARISONS:
        return False

    matcher = difflib.SequenceMatcher(None, rem_base, rem_theirs, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            continue
        real_i1 = 0 if i1 == 0 and lo > 0 else lo + i1
        real_j1 = 0 if j1 == 0 and lo > 0 else lo + j1
        real_i2 = m if i2 == len(rem_base) and hi_b < m else lo + i2
        real_j2 = k if j2 == len(rem_theirs) and hi_t < k else lo + j2
        if not (real_i1 <= b_start and b_end <= real_i2):
            continue
        mapped_start = real_j1 + (b_start - real_i1)
        mapped_end = real_j1 + (b_end - real_i1)
        if mapped_start != t_start or mapped_end != t_end:
            return False
        before_safe = (b_start > real_i1) or (b_start == 0 and real_j1 == 0)
        after_safe = (b_end < real_i2) or (b_end == m and real_j2 == k)
        return before_safe and after_safe
    return False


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
    if m == 1:
        return block_lines[0] in content_lines
    if m > len(content_lines):
        return False
    lps = [0] * m
    prefix_len = 0
    for i in range(1, m):
        while prefix_len and block_lines[i] != block_lines[prefix_len]:
            prefix_len = lps[prefix_len - 1]
        if block_lines[i] == block_lines[prefix_len]:
            prefix_len += 1
            lps[i] = prefix_len
    matched = 0
    for line in content_lines:
        while matched and line != block_lines[matched]:
            matched = lps[matched - 1]
        if line == block_lines[matched]:
            matched += 1
            if matched == m:
                return True
    return False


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
