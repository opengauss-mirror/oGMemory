"""Deterministic redaction for generated team-memory text."""
from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from functools import lru_cache
from heapq import merge

from .space_privacy_numbers import NUMBER_PATTERNS

_Span = tuple[int, int, str]

_REDACTED = '[已遮蔽]'
_PATTERNS = (
    (re.compile(r"(?<![A-Za-z0-9.!#$%&'*+/=?^_`{|}~-])[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"), '[邮箱]'),
    *NUMBER_PATTERNS,
)
_MARKERS = re.compile(
    '(' + '|'.join(re.escape(label) for label in dict.fromkeys((*(label for _, label in _PATTERNS), _REDACTED))) + ')'
)


def normalize_topic(topic: str) -> str:
    # Preserve code point boundaries and ASCII membership used by redaction patterns.
    return "".join(low if len(low := c.lower()) == 1 and low.isascii() == c.isascii() else c for c in topic.strip())


def has_redaction_marker(text: str) -> bool:
    return _MARKERS.search(text) is not None


@lru_cache(maxsize=256)
def _terms_pattern(terms):
    alternatives = '|'.join(re.escape(term) for term in sorted(terms, key=len, reverse=True))
    return re.compile(f'(?=({alternatives}))', re.IGNORECASE)


def _matches(pattern, text, replacement, group=0):
    for match in pattern.finditer(text):
        yield (*match.span(group), replacement)


def _custom_matches(text, custom):
    markers = iter(_MARKERS.finditer(text))
    marker = next(markers, None)
    for start, stop, label in _matches(custom, text, _REDACTED, 1):
        while marker is not None and marker.end() <= start:
            marker = next(markers, None)
        if marker is None or start < marker.start() or stop > marker.end():
            yield start, stop, label


def _merge_spans(streams: Iterable[Iterable[_Span]]) -> Iterator[_Span]:
    """Merge start-sorted streams. Later streams win ties on identical spans."""
    ordered = merge(*streams, key=lambda span: span[0])
    first = next(ordered, None)
    if first is None:
        return
    left, end, label = first
    for start, stop, replacement in ordered:
        if start >= end:
            yield left, end, label
            left, end, label = start, stop, replacement
        elif start == left and stop >= end:
            end, label = stop, replacement
        elif stop > end:
            end, label = stop, _REDACTED
    yield left, end, label


def _redact_segment(text, custom):
    streams = [_matches(pattern, text, label) for pattern, label in _PATTERNS]
    if custom is not None:
        streams.append(_custom_matches(text, custom))
    streams.append((*match.span(), match.group()) for match in _MARKERS.finditer(text))
    parts, end = [], 0
    for start, stop, label in _merge_spans(streams):
        parts.extend((text[end:start], label))
        end = stop
    parts.append(text[end:])
    return ''.join(parts)


def legacy_redact_topic(topic: str) -> str:
    for pattern, label in _PATTERNS:
        topic = pattern.sub(label, topic)
    return topic


def redact_text(text: str, policy: dict | None = None) -> str:
    terms = tuple((policy or {}).get('redact_terms', ()))
    return _redact_segment(text, _terms_pattern(terms) if terms else None)


def _redact_value(value, policy):
    if isinstance(value, str):
        return redact_text(value, policy)
    if isinstance(value, list):
        return [_redact_value(entry, policy) for entry in value]
    if isinstance(value, dict):
        return {redact_text(key, policy): _redact_value(entry, policy) for key, entry in value.items()}
    return value


def redact_item(item: dict, policy: dict | None = None) -> dict:
    result = dict(item)
    for key in ('content', 'abstract', 'overview', 'title', 'topic'):
        if key in result:
            result[key] = _redact_value(result[key], policy)
    if isinstance(result.get('metadata'), dict):
        metadata = dict(result['metadata'])
        for key in ('fields', 'description', 'topic', 'title'):
            if key in metadata:
                metadata[key] = _redact_value(metadata[key], policy)
        result['metadata'] = metadata
    return result
