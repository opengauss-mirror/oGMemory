"""Choose complete scored ranges within the shared evidence character budget."""
from dataclasses import dataclass

from retrieval import evidence_selector as evidence
from retrieval.decision_passages import ScoredPassage


@dataclass(frozen=True, repr=False)
class RenderedPassages:
    text: str
    ranges: tuple[tuple[int, int], ...]
    body_bytes: int = 0


def _render(content, header, units):
    merged = []
    for unit in sorted(units, key=lambda u: u.start):
        if merged:
            previous, end = merged[-1]
            if unit.start <= end and unit.heading == previous.heading:
                merged[-1] = previous, max(end, unit.end)
                continue
        merged.append((unit, unit.end))
    body = evidence.EVIDENCE_BREAK.join(evidence.render_passage(content, unit, unit.start, end) for unit, end in merged)
    return RenderedPassages(header + body, tuple((unit.start, end) for unit, end in merged), len(body.encode()))


def select_passage_ranges(items: dict[int, dict], selections: dict[int, list[ScoredPassage]],
                          max_chars: int) -> dict[int, RenderedPassages]:
    """Supply scored snapshots in delivery order, keyed by original input index."""
    if max_chars <= 0:
        return {}
    headers = {i: evidence.evidence_heading(item) + evidence.HEADER_BREAK
               for i, item in items.items() if selections.get(i)}
    candidates = []
    for index, header in headers.items():
        content = items[index]["content"]
        for passage in sorted(selections[index], key=lambda p: p.unit.start):
            unit = passage.unit
            if not 0 <= unit.start < unit.end <= len(content):
                raise ValueError("Invalid passage range")
            cost = len(evidence.render_passage(content, unit, unit.start, unit.end))
            if len(header) + cost <= max_chars:
                candidates.append((passage.unit_useful, index, unit, cost))

    # Stable ties preserve input order, then source offsets. Keep a priority prefix.
    kept, total = {}, 0
    for _, index, unit, cost in sorted(candidates, key=lambda row: -row[0]):
        cost += 0 if index in kept else len(headers[index])
        cost += len(evidence.EVIDENCE_BREAK) if total else 0
        if total + cost > max_chars:
            break
        kept.setdefault(index, []).append(unit)
        total += cost

    return {i: _render(items[i]["content"], headers[i], kept[i]) for i in items if i in kept}
