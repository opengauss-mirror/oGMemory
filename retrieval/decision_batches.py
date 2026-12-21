"""Pack passage scoring inputs without calling the model."""
from collections.abc import Iterable, Mapping
from typing import NamedTuple

from core.operation_deadline import check_deadline
from providers.decision.client import encode_request
from providers.decision.config import DecisionConfig
from retrieval.decision_capacity import CapacityExceededError, fits
from retrieval.decision_documents import PassageDocument

_BACKGROUND_BYTES = 8192


class PassageBatch(NamedTuple):
    state: dict
    questions: dict

    def references(self):
        sources = set(self.state["new_documents"]) | {e["source"] for e in self.state["previous_selected"]}
        return sources, {key: q["instructions"]["target_unit_id"] for key, q in self.questions.items()}


def _background(documents, retained):
    entries = []
    for position, doc in enumerate(documents):
        scores = doc.effective_unit_scores(retained.get(doc.source, {}))
        for index in sorted(scores, key=lambda i: (-scores[i], i)):
            check_deadline()
            entry = doc.background(index)
            if len(encode_request([e for _, _, e in entries] + [entry])) <= _BACKGROUND_BYTES:
                entries.append((position, index, entry))
    return entries


def _request(query, spans):
    documents, questions = {}, {}
    for doc, start, stop in spans:
        documents[doc.source] = doc.numbered(start, stop)
        questions.update(doc.question(i) for i in range(start, stop))
    return {"query": query, "previous_selected": [], "new_documents": documents}, questions


def _pack(config, query, background, candidates):
    """Trim background only for the first candidate, then grow with that context fixed."""
    best = None
    for end, spans in candidates:
        check_deadline()
        state, questions = _request(query, spans)
        # Avoid retrying an oversized document once per background entry.
        if not best and background and not fits(config, state, questions):
            return None
        while True:
            state["previous_selected"] = [entry for _, _, entry in sorted(background)]
            if fits(config, state, questions):
                best = end, PassageBatch(state, questions)
                break
            if best or not background:
                return best
            check_deadline()
            background.pop()
    return best


def passage_batches(config: DecisionConfig, query: str, documents: Iterable[PassageDocument],
                    retained: Mapping[str, Mapping[int, float]]):
    """Yield (state, questions) in source order. Use unique request-local Nxx sources.

    Start with an empty mapping. Before resuming, record newly retained unit scores by source
    and zero-based unit index in retained. Automatic cards are included without caller updates.
    """
    documents = tuple(documents)
    if len({doc.source for doc in documents}) != len(documents):
        raise ValueError("Duplicate passage source")
    pending = [(doc, 0, len(doc.units)) for doc in documents if doc.automatic_score is None]
    index = 0
    while index < len(pending):
        whole = ((end, pending[index:end]) for end in range(index + 1, len(pending) + 1))
        packed = _pack(config, query, _background(documents, retained), whole)
        if packed:
            index, request = packed
            yield request
            continue

        doc, start, stop = pending[index]
        while start < stop:
            slices = ((end, [(doc, start, end)]) for end in range(start + 1, stop + 1))
            packed = _pack(config, query, _background(documents, retained), slices)
            if not packed:
                raise CapacityExceededError()
            start, request = packed
            yield request
        index += 1
