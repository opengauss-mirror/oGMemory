"""Source-aligned Markdown evidence units with Python character offsets."""
import re
from dataclasses import dataclass, field
from itertools import accumulate

from markdown_it import MarkdownIt

_PARSER = MarkdownIt("commonmark", {"inline_definitions": True})
_PARSER.enable("table").disable("inline")
_KINDS = {"paragraph_open": "paragraph", "blockquote_open": "quote",
          "bullet_list_open": "list", "ordered_list_open": "list"}
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


@dataclass(frozen=True)
class EvidencePassage:
    """Body [start, end) and heading_ranges use character offsets. Lines are inclusive, 1-based.

    heading joins ancestor Markdown headings from outermost to innermost with newlines.
    A heading-only unit's own title is in content[start:end].
    context_start is zero for the first unit, then the previous unit's exclusive end.
    The gap before the body may contain separators and need not include all ancestor headings.
    """
    start: int
    end: int
    heading: str
    unit_id: str = ""
    snapshot_id: str | None = None
    line_start: int = field(kw_only=True)
    line_end: int = field(kw_only=True)
    context_start: int = 0
    heading_ranges: tuple[tuple[int, int], ...] = ()
    unit_count: int = field(default=1, kw_only=True, compare=False)
    context_headings: tuple[tuple[int, int], ...] = field(default=(), kw_only=True, compare=False)


@dataclass
class _Span:
    """Zero-based line range with an exclusive end."""
    start_line_index: int
    end_line_index_exclusive: int
    ancestors: tuple["_Heading", ...]

    def char_range(self, offsets):
        return offsets[self.start_line_index], offsets[self.end_line_index_exclusive]


@dataclass
class _Heading:
    level: int
    title: str
    span: _Span
    carried: bool = False


def _blocks(content, lines):
    """Yield ``(start, end, token_type, markup)`` for top-level blocks by line index."""
    # Terminate only the parser input to avoid markdown-it 4.0.0 reading past an empty quote at EOF.
    parse_text = content + "\n" if content and not content.endswith(("\r", "\n")) else content
    parsed = _PARSER.parse(parse_text)
    # At the parser's nesting limit, finer boundaries are unreliable.
    if any(t.type in ("list_item_open", "blockquote_open") and t.level + 1 >= _PARSER.options.maxNesting
           for t in parsed):
        yield 0, len(lines), "document", ""
        return
    # A list may absorb separator lines, but never trim a leaf block's own range.
    leaf_ends = {t.map[1] for t in parsed if t.map and not t.nesting}
    for token in parsed:
        if token.level or token.nesting < 0:
            continue
        start, end = token.map
        while end not in leaf_ends and end > start + 1 and not lines[end - 1].strip(" \t\r\n"):
            end -= 1
        yield start, end, token.type, token.markup


def source_units(content: str, *, source_id: str, snapshot_id: str | None = None, whole: bool = False) -> list[EvidencePassage]:
    """Split Markdown into source_id-prefixed units for the given snapshot_id.
    With whole=True, preserve nonempty input as one unit without parsing Markdown.
    Group adjacent paragraphs, quotes or lists of one kind up to 1536 UTF-8 bytes.
    Keep oversized blocks intact and emit standalone headings as spans.
    At the nesting limit, return the entire source as one unit.

    >>> text = "# Notes\\nHello"
    >>> [text[u.start:u.end] for u in source_units(text, source_id="N01")]
    ['Hello']
    """
    lines = _LINE.findall(content)  # splitlines() would also split Unicode separators.
    offsets = list(accumulate(map(len, lines), initial=0))
    headings, groups = [], []
    last_kind = None

    def flush_heading(heading):
        if not heading.carried:
            groups.append(heading.span)

    blocks = [(0, len(lines), "document", "")] if whole and lines else _blocks(content, lines)
    for start, end, token_type, markup in blocks:
        if token_type == "heading_open":
            level = len(markup) if markup.startswith("#") else 1 if markup == "=" else 2
            # ATX titles are their stripped line; Setext titles keep the underline.
            title = (lines[start].strip() if markup.startswith("#")
                     else content[offsets[start]:offsets[end]].rstrip("\r\n"))
            while headings and headings[-1].level >= level:
                flush_heading(headings.pop())
            headings.append(_Heading(level, title, _Span(start, end, tuple(headings))))
            last_kind = None
            continue
        if token_type == "hr":
            last_kind = None
            continue
        for heading in headings:
            heading.carried = True
        kind = _KINDS.get(token_type)
        if kind and kind == last_kind:
            previous = groups[-1]
            if len(content[offsets[previous.start_line_index]:offsets[end]].encode()) <= 1536:
                previous.end_line_index_exclusive = end
                continue
        groups.append(_Span(start, end, tuple(headings)))
        last_kind = kind
    for heading in headings:
        flush_heading(heading)
    groups.sort(key=lambda group: group.start_line_index)
    return [
        EvidencePassage(
            *span.char_range(offsets),
            "\n".join(h.title for h in span.ancestors),
            f"{source_id}:U{i:03d}", snapshot_id=snapshot_id,
            line_start=span.start_line_index + 1, line_end=span.end_line_index_exclusive,
            context_start=offsets[groups[i - 1].end_line_index_exclusive] if i else 0,
            heading_ranges=tuple(h.span.char_range(offsets) for h in span.ancestors),
            unit_count=len(groups),
            # Standalone ancestors have their own scores and cannot be restored as context.
            context_headings=tuple(h.span.char_range(offsets) for h in span.ancestors if h.carried),
        )
        for i, span in enumerate(groups)
    ]
