"""Deadline-aware embedding shared by retrieval stages."""

from core.interfaces import Embedder
from core.operation_deadline import check_deadline, remaining_seconds


def embed_texts_with_deadline(embedder: Embedder, texts: list[str]) -> list[list[float]]:
    timeout = remaining_seconds()
    embed_with_timeout = getattr(embedder, "embed_texts_with_timeout", None)
    if timeout is not None and callable(embed_with_timeout):
        vectors = embed_with_timeout(texts, timeout_seconds=timeout)
    else:
        vectors = embedder.embed_texts(texts)
    check_deadline()
    return vectors
