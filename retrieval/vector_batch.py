"""Optional batched vector reads shared by retrieval stages."""

import logging
from dataclasses import dataclass
from typing import Any

from typing_extensions import TypeIs

from core.errors import OperationDeadlineExceededError
from core.interfaces import BatchVectorIndex, VectorIndex
from core.models import SeedHit, VectorSearchBranch
from core.operation_deadline import check_deadline
from retrieval.trace import search_phase

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VectorBatchInputs:
    vector: tuple[float, ...]
    filters: tuple[tuple[str, Any], ...]
    top_k: int

    @classmethod
    def capture(cls, vector: tuple[float, ...], filters: dict[str, Any], top_k: int) -> "VectorBatchInputs":
        frozen = tuple((k, tuple(v) if isinstance(v, list) else v) for k, v in sorted(filters.items()))
        return cls(vector, frozen, top_k)

    def branch(self, parent_uri: str | None = None) -> VectorSearchBranch:
        filters = {k: list(v) if isinstance(v, tuple) else v for k, v in self.filters}
        return VectorSearchBranch(filters, self.top_k, parent_uri)


def supports_vector_batch(index: object) -> TypeIs[BatchVectorIndex]:
    """Resolve methods delegated through instance attributes or __getattr__."""
    try:
        return callable(getattr(index, "search_vector_batch", None))
    except Exception:
        return False


def try_vector_batch(
    index: VectorIndex, vector: list[float], requests: list[VectorSearchBranch],
) -> list[list[SeedHit]] | None:
    """Return one complete group per branch or signal scalar fallback."""
    if not supports_vector_batch(index):
        return None
    check_deadline()
    expected = len(requests)
    try:
        with search_phase("vector"):
            groups = index.search_vector_batch(vector, requests)
        check_deadline()
        if groups is None:
            return None
        if not isinstance(groups, (list, tuple)) or len(groups) != expected:
            raise ValueError(f"Expected {expected} vector groups, received {type(groups).__name__}")
        validated: list[list[SeedHit]] = []
        for group in groups:
            if not isinstance(group, (list, tuple)) or not all(isinstance(hit, SeedHit) for hit in group):
                raise TypeError("Vector batch groups must contain SeedHit items")
            validated.append(list(group))
        return validated
    except OperationDeadlineExceededError:
        raise
    except Exception as exc:
        check_deadline()
        logger.warning("Retrying vector branches individually (%s)", type(exc).__name__)
        return None
