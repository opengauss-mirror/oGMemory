"""Deliver selected spans and native evidence in original candidate order."""

from retrieval import evidence_selector as evidence
from retrieval.decision_passages import ScoredPassage
from retrieval.decision_ranges import select_passage_ranges


def _budget_cost(text):
    return 0 if text is None else len(text) + len(evidence.EVIDENCE_BREAK)


def deliver_selected_passages(items, selections: dict[int, list[ScoredPassage]], query,
                              max_chars, *, limits=evidence.LIMITS):
    """Allocate spans first, then native evidence, then rejected headings."""
    native, rejected, scored, retained = [], [], {}, {}
    for i, item in enumerate(items):
        if i not in selections:
            native.append((i, item))
        elif selections[i]:
            scored[i], retained[i] = item, selections[i]
        else:
            rejected.append((i, item))
    selected = select_passage_ranges(scored, retained, max_chars)
    entries = []
    for i, item in scored.items():
        if i not in selected:
            entries.append(evidence.record_delivery(item, i, evidence.DeliveryStatus.OUTPUT_BUDGET))
            continue
        result = selected[i]
        entries.append(evidence.record_delivery(
            item, i, evidence.DeliveryStatus.SELECTED_PASSAGES, result.text,
            selected_ranges=[list(r) for r in result.ranges], delivered_bytes=result.body_bytes,
        ))

    # Each rendered entry reserves one separator for the next possible entry.
    native_budget = max_chars - sum(_budget_cost(entry.text) for entry in entries)
    native_entries, stats = evidence.select_evidence_entries(
        native, query, native_budget, embedder_factory=None, limits=limits,
    )
    entries.extend(native_entries)
    remaining = native_budget - sum(_budget_cost(entry.text) for entry in native_entries)

    for i, item in rejected:
        heading = evidence.evidence_heading(item)
        if len(heading) <= remaining:
            status = evidence.DeliveryStatus.HEADING_ONLY_REJECTED
            remaining -= _budget_cost(heading)
        else:
            status, heading = evidence.DeliveryStatus.OUTPUT_BUDGET, None
        entries.append(evidence.record_delivery(item, i, status, heading))

    return evidence.assemble_evidence(items, entries, max_chars, {
        **stats,
        "native_indices": [i for i, _ in native],
        "ranking": stats.get("ranking", "passage_selection") if native else "passage_selection",
    })
