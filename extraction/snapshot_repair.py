"""Repair Fast memory snapshots while preserving facts from oversized views."""

import re
from collections.abc import Iterator
from dataclasses import replace

from core.errors import MemoryCardFormatError, ValidationError
from core.models import CandidateMemory
from core.validation import MAX_ABSTRACT_LEN, MAX_CONTENT_LEN, MAX_OVERVIEW_LEN
from extraction.card_format import validate_memory_card

UNSCOPED_ENTITY_HEADING = "## Additional facts"
SECTION_HEADING_RE = re.compile(r"(?m)^(## [^\r\n]+)\r?\n?")
NESTED_HEADING_RE = re.compile(r"(?m)^###")
BULLET_PREFIX_RE = re.compile(r"^(?:[-*](?:\s+|$)|[•●▪]\s*|\d+[.)]\s+)")


class _SectionPaths:
    """Intern slash-separated path components and share their prefixes."""

    def __init__(self):
        self._ids: dict[tuple[int, str], int] = {}

    def _intern(self, prefix: int, part: str) -> int:
        return self._ids.setdefault((prefix, part), len(self._ids) + 1)

    def extend(self, parent: tuple[int, int], title: str) -> tuple[int, int]:
        if not title:
            return parent
        path, prefix = parent
        # The spaces preserve identity with headings already flattened using " / ".
        *parts, last = (" " + title if path else title).split("/")
        for part in parts:
            prefix = self._intern(prefix, part)
        return self._intern(prefix, last), self._intern(prefix, last + " ")


class _ContentBudget:
    def __init__(self, length: int = 0):
        self.length = length

    def reserve(self, length: int) -> None:
        self.length += length
        if self.length > MAX_CONTENT_LEN:
            raise ValidationError("content", f"Length {self.length} exceeds maximum {MAX_CONTENT_LEN}")



def _join_content(parts, separator="") -> str:
    parts = list(parts)
    budget = _ContentBudget()
    budget.reserve(sum(map(len, parts)) + len(separator) * max(0, len(parts) - 1))
    return separator.join(parts)


def _leading_spaces(line: str) -> str:
    return line[:len(line) - len(line.lstrip(" \t"))]


def expand_list_indentation(line: str) -> str:
    prefix = _leading_spaces(line)
    return prefix.expandtabs(4) + line[len(prefix):] if "\t" in prefix else line


def list_indent(line: str) -> int:
    return len(_leading_spaces(line).expandtabs(4))


def truncate_single_line(text: str, max_len: int) -> str:
    clean = " ".join((text or "").split()).strip()
    if len(clean) <= max_len:
        return clean
    cut = clean[:max_len].rstrip()
    boundary = cut.rfind(" ")
    if boundary >= int(max_len * 0.75):
        cut = cut[:boundary].rstrip()
    return cut

def extract_missing_overflow(
    content: str,
    blocks: list[str],
    *,
    normalize_bullets: bool = False,
    unscoped_heading: str = "",
) -> str:
    """Return overflow lines from blocks not already covered in content, preserving section & parent context."""
    def _heading_level(line: str) -> int:
        if line.startswith("##"):
            level = len(line) - len(line.lstrip("#"))
            if level <= 6:
                return level
        return 0

    content_lines = content.splitlines()
    h1_cf = ""
    for line in content_lines:
        stripped = line.strip()
        if stripped:
            if stripped.startswith("# ") and stripped[2:].strip():
                h1_cf = stripped[2:].strip().casefold()
            break

    def _pop_parents(stack, raw: str) -> int:
        indent = list_indent(raw)
        if indent < 2:
            indent = 0
        while stack and stack[-1][0] >= indent:
            stack.pop()
        return indent

    all_entries: set[tuple[tuple[str, ...], str]] = set()
    section_entries: set[tuple[int, tuple[str, ...], str]] = set()
    paths = _SectionPaths()
    root = (0, 0)
    c_stack: list[tuple[int, tuple[int, int]]] = []
    c_parents: list[tuple[int, str]] = []
    path = 0
    for raw in content_lines:
        if not raw.strip():
            continue
        level = _heading_level(raw)
        if level:
            title = raw.lstrip("#").strip().casefold()
            while c_stack and c_stack[-1][0] >= level:
                c_stack.pop()
            if title:
                parent = c_stack[-1][1] if c_stack else root
                c_stack.append((level, paths.extend(parent, title)))
            path = c_stack[-1][1][0] if c_stack else 0
            c_parents.clear()
            continue
        if raw.startswith("# "):
            continue
        indent = _pop_parents(c_parents, raw)
        norm = expand_list_indentation(raw.rstrip(" \t"))
        parents = tuple(line for _, line in c_parents)
        all_entries.add((parents, norm))
        section_entries.add((path, parents, norm))
        c_parents.append((indent, norm))

    def _segments(block: str) -> Iterator[tuple[list[str], int, list[str]]]:
        stack: list[tuple[int, str, tuple[int, int]]] = []
        cur_items: list[str] = []

        def _segment() -> tuple[list[str], int, list[str]]:
            return [heading for _, heading, _ in stack], stack[-1][2][0] if stack else 0, cur_items

        for raw in block.splitlines():
            if not raw.strip():
                continue
            if raw.startswith("# ") and h1_cf and raw[2:].strip().casefold() == h1_cf:
                continue
            level = _heading_level(raw)
            if level:
                if cur_items or (stack and stack[-1][0] >= level):
                    yield _segment()
                    cur_items = []
                while stack and stack[-1][0] >= level:
                    stack.pop()
                parent = stack[-1][2] if stack else root
                title = raw.lstrip("#").strip().casefold()
                stack.append((level, raw.rstrip(" \t"), paths.extend(parent, title)))
                continue
            cur_items.append(raw)
        if stack or cur_items:
            yield _segment()

    budget = _ContentBudget(-1)
    out: list[str] = []
    unscoped_items: list[str] = []
    unscoped_path, _ = paths.extend(root, unscoped_heading[3:].strip().casefold())
    for block in blocks:
        for heading_lines, path, raw_items in _segments(block):
            if not raw_items:
                # Preserve empty headings so strict card validation can reject lossy inputs.
                budget.reserve(sum(len(line) + 1 for line in heading_lines))
                out.extend(heading_lines)
                continue
            kept_items: list[str] = []
            parents: list[tuple[int, str, str, bool]] = []
            for raw in raw_items:
                indent = _pop_parents(parents, raw)
                line = _as_bullet(raw) if normalize_bullets and not parents else raw.rstrip(" \t")
                if not line:
                    continue
                norm = expand_list_indentation(line)
                ancestors = tuple(parent_key for _, parent_key, _, _ in parents)
                key = (ancestors, norm)
                section_key = (path or unscoped_path, ancestors, norm)
                present = section_key in section_entries if path else key in all_entries
                if not present:
                    section_entries.add(section_key)
                    all_entries.add(key)
                    for index, (level, parent_key, parent_line, emitted) in enumerate(parents):
                        if not emitted:
                            budget.reserve(len(parent_line) + 1)
                            kept_items.append(parent_line)
                            parents[index] = (level, parent_key, parent_line, True)
                    budget.reserve(len(line) + 1)
                    kept_items.append(line)
                parents.append((indent, norm, line, not present))
            if not heading_lines and unscoped_heading:
                unscoped_items.extend(kept_items)
            elif kept_items:
                budget.reserve(sum(len(line) + 1 for line in heading_lines))
                out.extend(heading_lines)
                out.extend(kept_items)
    if unscoped_items:
        budget.reserve(len(unscoped_heading) + 1)
        out = [unscoped_heading, *unscoped_items, *out]
    return "\n".join(out)


def _merge_section_bodies(bodies: list[str]) -> str:
    direct, nested = [], []
    for body in bodies:
        heading = NESTED_HEADING_RE.search(body)
        offset = heading.start() if heading else len(body)
        if text := body[:offset].strip("\r\n"):
            direct.append(text)
        if heading:
            nested.append(body[offset:].rstrip("\r\n"))
    return _join_content([*direct, *nested], "\n")


def merge_snapshot_overflow(content: str, addition: str, *, entity_card: bool) -> str:
    """Fold an entity card's overflow facts into its existing general section."""
    if not addition:
        return content
    if not entity_card and not addition.startswith(UNSCOPED_ENTITY_HEADING + "\n"):
        return _join_content((content.rstrip(), "\n", addition))

    general = UNSCOPED_ENTITY_HEADING.casefold()
    prefix, *sections = SECTION_HEADING_RE.split(addition)
    remaining = [prefix]
    bodies = []
    for heading, body in zip(sections[::2], sections[1::2]):
        if heading.rstrip().casefold() == general:
            bodies.append(body)
        else:
            remaining.extend([heading, "\n" + body])
    if not bodies:
        return _join_content((content.rstrip(), "\n", addition))

    existing = list(SECTION_HEADING_RE.finditer(content))
    for index, heading in enumerate(existing):
        if heading[1].rstrip().casefold() == general:
            end = existing[index + 1].start() if index + 1 < len(existing) else len(content)
            section = _merge_section_bodies([content[heading.end():end], *bodies])
            suffix = content[end:]
            content = _join_content((content[:heading.end()].rstrip(), "\n", section))
            if suffix:
                content = _join_content((content, "\n\n", suffix))
            break
    else:
        offset = existing[0].start() if existing else len(content)
        section = _merge_section_bodies(bodies)
        parts = (content[:offset].rstrip(), f"{UNSCOPED_ENTITY_HEADING}\n{section}".rstrip(), content[offset:])
        content = _join_content(filter(None, parts), "\n\n")
    remainder = "".join(remaining).strip("\r\n")
    return _join_content((content.rstrip(), "\n", remainder)) if remainder else content


def truncate_lines(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    kept: list[str] = []
    total = 0
    lines = text.splitlines()
    for line in lines:
        needed = len(line) + (1 if kept else 0)
        if total + needed > max_len:
            continue
        kept.append(line)
        total += needed
    if not kept and lines:
        kept.append(lines[0][:max_len].rstrip())
    return "\n".join(kept).rstrip()


def _as_bullet(line: str) -> str:
    cleaned = BULLET_PREFIX_RE.sub("", line.strip()).strip()
    return f"- {cleaned}" if cleaned else ""


def _heading_only_preference_paths(lines: list[str]) -> Iterator[str]:
    stack: list[tuple[int, str]] = []
    for line in lines:
        level = len(line) - len(line.lstrip("#"))
        title = line[level:].strip()
        if not title:
            continue
        if stack and stack[-1][0] >= level:
            yield " / ".join(name for _, name in stack)
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
    if stack:
        yield " / ".join(name for _, name in stack)


def _normalize_card_content(content: str, *, category: str, title: str) -> str:
    raw_lines = [line.rstrip() for line in (content or "").splitlines() if line.strip()]
    if not raw_lines:
        return content
    first = raw_lines[0]
    if first.startswith("# ") and first[2:].strip():
        h1, body = first, raw_lines[1:]
    elif first.startswith("#") and not first.startswith("##") and first[1:].strip():
        h1, body = f"# {first[1:].strip()}", raw_lines[1:]
    else:
        h1, body = f"# {title}", raw_lines
    def _is_heading(line: str) -> bool:
        return line.startswith("##") or line.startswith("# ")

    def _push_heading(stack: list[list], level: int, heading: str) -> bool:
        while stack and stack[-1][0] >= level:
            if not stack[-1][2]:
                return False
            stack.pop()
        stack.append([level, heading, False])
        return True

    budget = _ContentBudget(len(h1))
    if category == "preference":
        bullets: list[str] = []

        def add_line(*parts: str) -> None:
            budget.reserve(1 + sum(map(len, parts)))
            bullets.append("".join(parts))

        if all(_is_heading(line) for line in body):
            for path in _heading_only_preference_paths(body):
                add_line("- ", path)
            return "\n".join([h1, *bullets]) if bullets else content
        heading_stack: list[list] = []  # [level, heading, has_items]
        for line in body:
            indented = expand_list_indentation(line)
            if indented.startswith("  ") and bullets and (not heading_stack or heading_stack[-1][2]):
                add_line(indented)
                continue
            if indented != line:
                return content
            if _is_heading(line):
                level = len(line) - len(line.lstrip("#"))
                heading = line.lstrip("#").strip()
                if heading and not _push_heading(heading_stack, level, heading):
                    return content
                continue
            text = BULLET_PREFIX_RE.sub("", line.strip()).strip()
            if not text:
                continue
            if heading_stack:
                prefix = " / ".join(entry[1] for entry in heading_stack)
                for entry in heading_stack:
                    entry[2] = True
                if not text.casefold().startswith(prefix.casefold()):
                    add_line("- ", prefix, ": ", text)
                    continue
            add_line("- ", text)
        if any(not entry[2] for entry in heading_stack):
            return content
        return "\n".join([h1, *bullets]) if bullets else content

    sections: list[tuple[str, list[str]]] = []
    loose: list[str] = []
    heading_stack: list[list] = []  # [level, heading, has_items]
    cur_items: list[str] = []

    def _flush_section() -> None:
        nonlocal cur_items
        if heading_stack and cur_items:
            budget.reserve(5 + sum(len(entry[1]) for entry in heading_stack)
                           + 3 * (len(heading_stack) - 1))
            sections.append((" / ".join(entry[1] for entry in heading_stack), cur_items))
        cur_items = []

    for line in body:
        indented = expand_list_indentation(line)
        items = cur_items if heading_stack else loose
        if _is_heading(line):
            _flush_section()
            level = len(line) - len(line.lstrip("#"))
            heading = line.lstrip("#").strip()
            if not heading or not _push_heading(heading_stack, level, heading):
                return content
        elif indented.startswith("  ") and items:
            budget.reserve(1 + len(indented))
            items.append(indented)
        elif indented != line:
            return content
        else:
            bullet = _as_bullet(line)
            if not bullet:
                continue
            budget.reserve(1 + len(bullet))
            if not heading_stack:
                if not loose:
                    budget.reserve(len("\n\n## Details"))
                loose.append(bullet)
            else:
                for entry in heading_stack:
                    entry[2] = True
                cur_items.append(bullet)
    _flush_section()
    if any(not entry[2] for entry in heading_stack):
        return content
    if loose:
        sections.insert(0, ("Details", loose))
    if not sections:
        return content
    parts = [h1]
    for heading, items in sections:
        parts.extend(["", f"## {heading}", *items])
    return "\n".join(parts)


def _extract_view_overflow(candidate: CandidateMemory, normalized_overview: str, *, is_card: bool) -> str:
    content = candidate.content or ""
    abstract = candidate.abstract or ""
    overview = candidate.overview or ""
    if not content.strip():
        return ""
    extras = []
    if len(abstract) > MAX_ABSTRACT_LEN and abstract.strip() and abstract.strip() not in content:
        extras.append(abstract.strip())
    if (max(len(overview), len(normalized_overview)) > MAX_OVERVIEW_LEN
            and overview.strip() and overview.strip() not in content):
        extras.append(overview.strip())
    if not extras:
        return ""
    return extract_missing_overflow(
        content, extras, normalize_bullets=is_card,
        unscoped_heading=UNSCOPED_ENTITY_HEADING if is_card and candidate.category == "entity" else "",
    )


def salvage_snapshot(
    candidate: CandidateMemory, *, card_format_enabled: bool,
) -> tuple[CandidateMemory, str]:
    content = candidate.content or ""
    abstract = candidate.abstract or ""
    overview = candidate.overview or ""
    is_card = card_format_enabled and candidate.category in {"entity", "preference"}
    overview_was_empty = not overview.strip()

    if is_card:
        raw_lines = [line.strip() for line in overview.splitlines() if line.strip()]
        if raw_lines and any(not line.startswith("- ") for line in raw_lines):
            overview = "\n".join(bullet for line in raw_lines if (bullet := _as_bullet(line)))
    addition = _extract_view_overflow(candidate, overview, is_card=is_card)
    content = merge_snapshot_overflow(content, addition, entity_card=is_card and candidate.category == "entity")

    if is_card and content.strip():
        title = (candidate.object_name or candidate.title or candidate.routing_key or candidate.category).strip()
        try:
            validate_memory_card(replace(candidate, content=content, abstract="ok", overview="- ok"))
        except MemoryCardFormatError:
            content = _normalize_card_content(content, category=candidate.category, title=title)

    if overview_was_empty:
        if is_card:
            overview = "\n".join(line.strip() for line in content.splitlines() if line.strip().startswith("- "))
        elif content.strip():
            overview = content.strip()
    if len(overview) > MAX_OVERVIEW_LEN:
        overview = truncate_lines(overview, MAX_OVERVIEW_LEN)

    if not abstract.strip() or "\n" in abstract or "\r" in abstract or len(abstract) > MAX_ABSTRACT_LEN:
        seed = abstract.strip()
        if not seed:
            first_line = next((line.strip() for line in (overview or content).splitlines() if line.strip()), "")
            seed = BULLET_PREFIX_RE.sub("", first_line.lstrip("#").strip())
        abstract = truncate_single_line(seed, MAX_ABSTRACT_LEN)

    if (abstract, overview, content) == (candidate.abstract, candidate.overview, candidate.content):
        return candidate, addition
    return replace(candidate, abstract=abstract, overview=overview, content=content), addition
