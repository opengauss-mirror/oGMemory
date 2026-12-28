from time import monotonic
from typing import NamedTuple

from core.errors import OperationDeadlineExceededError
from core.operation_deadline import check_deadline
from providers.decision import DecisionError, JevDecisionClient
from providers.token_tracker import UsagePersistenceError
from retrieval.decision_batches import passage_batches
from retrieval.decision_documents import build_document
from retrieval.decision_reranker import RELEVANCE_THRESHOLD
from retrieval.decision_sources import PassageSnapshot
from retrieval.decision_units import EvidencePassage


class ScoredPassage(NamedTuple):
    unit: EvidencePassage
    unit_useful: float


def select_passages(query: str, items: dict[int, PassageSnapshot], client: JevDecisionClient, *,
                    validate_inputs=None, node_scores: dict[int, float] | None = None):
    """Key authorized snapshots, node scores and results by original reranker index.
    Require True for each sent subset. Caller excludes invalid sources on fallback.
    None discards all scores. Missing indices were skipped and empty lists retain no units."""
    started = monotonic()
    deadline = started + client.config.timeout_seconds
    stats = dict(request_count=0, fallback=False)

    def check_time():
        check_deadline()
        if monotonic() >= deadline:
            raise TimeoutError("Passage scoring timed out")

    def count_attempt():
        stats["request_count"] += 1

    try:
        documents, originals, positions = [], {}, {}
        for number, (index, snapshot) in enumerate(items.items()):
            check_time()
            if snapshot.metadata.get("category") == "code":
                continue
            source = f"N{number:02d}"
            doc = build_document(source, snapshot, node_score=(node_scores or {}).get(index))
            if doc is not None:
                documents.append(doc)
                originals[source] = index, snapshot
                positions.update((unit.unit_id, (source, i)) for i, unit in enumerate(doc.units))
        retained = {}
        for request in passage_batches(client.config, query, documents, retained):
            check_time()
            sources, targets = request.references()
            def validate(sources=sources):
                batch = dict(originals[src] for src in originals if src in sources)
                if validate_inputs is None or validate_inputs(batch) is not True:
                    raise DecisionError("Passage sources not confirmed")
            batch = client.submit_noul(client.prepare_noul(*request), request.questions, deadline=deadline,
                                       validate=validate, on_attempt=count_attempt, on_response=None)
            check_time()
            for key, score in batch.answers.items():
                if score >= RELEVANCE_THRESHOLD:
                    source, i = positions[targets[key]]
                    retained.setdefault(source, {})[i] = score
        result = {}
        for doc in documents:
            scores = doc.effective_unit_scores(retained.get(doc.source, {}))
            result[originals[doc.source][0]] = [ScoredPassage(doc.units[i], scores[i]) for i in sorted(scores)]
        check_time()
        stats["status"] = "succeeded" if result else "skipped"
        return result or None, stats
    except (OperationDeadlineExceededError, UsagePersistenceError):
        raise
    except Exception as exc:
        check_deadline()
        stats.update(status="fallback", fallback=True, error_type=type(exc).__name__)
        return None, stats
    finally:
        stats["seconds"] = monotonic() - started
