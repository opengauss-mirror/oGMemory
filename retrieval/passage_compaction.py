"""Select original source ranges once per Compose, before native delivery."""

from core.operation_deadline import check_deadline
from retrieval.decision_passages import select_passages
from retrieval.decision_sources import PassageSnapshot
from retrieval.error_policy import FATAL_RETRIEVAL_ERRORS
from retrieval.identity import memory_identity


def select_candidate_ranges(items, *, query, client_factory, stats):
    """Match the same live entries across native partitioning and append-only graph probes."""
    inputs = {}
    try:
        for index, item in enumerate(items):
            # hydrate_evidence passes raw code hits through without an authorized read.
            if item.get("category") == "code":
                continue
            text = item.get("overview") if item.get("category") == "skill" else None
            text = text or item.get("content") or item.get("overview")
            if not text or not text.strip():
                continue
            meta = item.get("metadata") or {}
            inputs[index] = PassageSnapshot(
                memory_identity(item.get("uri") or "", meta), text,
                dict(abstract=item.get("abstract"), when=meta.get("when"), who=meta.get("who")),
            )
        if not inputs:
            return {}
        check_deadline()

        def authorized(batch):
            return all(inputs.get(i) is snapshot for i, snapshot in batch.items())

        selected, result = select_passages(query, inputs, client_factory(), validate_inputs=authorized)
    except FATAL_RETRIEVAL_ERRORS:
        raise
    except Exception as exc:
        check_deadline()
        result = dict(status="fallback", fallback=True, request_count=0, error_type=type(exc).__name__)
        selected = None
    stats["passage_selection"] = result
    # Full selection uses the untouched native input. An empty list excludes all evidence.
    return {
        id(items[i]): [(p.unit.start, p.unit.end) for p in passages]
        for i, passages in (selected or {}).items()
        if not passages or len(passages) < passages[0].unit.unit_count
    }
