"""Synthetic per-request budget tests; no provider network calls."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.errors import OperationDeadlineExceededError
from core.operation_deadline import operation_deadline_at
from providers.embedder.volcengine_embedder import VolcengineEmbedder


def test_volcengine_stops_batch_at_shared_deadline(monkeypatch):
    now = [1.0]
    monkeypatch.setattr("core.operation_deadline.monotonic", lambda: now[0])
    embedder = VolcengineEmbedder.__new__(VolcengineEmbedder)
    embedder._model_name = "mock"
    embedder._dimension = 1
    embedder.token_tracker = Mock()

    def first(**kwargs):
        now[0] = 3.0
        return SimpleNamespace(data=SimpleNamespace(embedding=[1.0]), usage=None)

    create = Mock(side_effect=first)
    embedder._client = SimpleNamespace(multimodal_embeddings=SimpleNamespace(create=create))
    with operation_deadline_at(2.0), pytest.raises(OperationDeadlineExceededError):
        embedder.embed_texts(["first", "second"])
    assert create.call_count == 1
    assert create.call_args.kwargs["timeout"] == 1.0


def test_volcengine_recomputes_request_budget(monkeypatch):
    now = [1.0]
    monkeypatch.setattr("core.operation_deadline.monotonic", lambda: now[0])
    embedder = VolcengineEmbedder.__new__(VolcengineEmbedder)
    embedder._model_name = "mock"
    embedder._dimension = 1
    embedder.token_tracker = Mock()

    def reply(**kwargs):
        now[0] += 1.0
        return SimpleNamespace(data=SimpleNamespace(embedding=[1.0]), usage=None)

    create = Mock(side_effect=reply)
    embedder._client = SimpleNamespace(multimodal_embeddings=SimpleNamespace(create=create))
    assert embedder.embed_texts_with_timeout(["a", "b"], timeout_seconds=4.0) == [[1.0], [1.0]]
    assert [call.kwargs["timeout"] for call in create.call_args_list] == [4.0, 3.0]
    create.reset_mock()
    assert embedder.embed_texts(["normal"]) == [[1.0]]
    assert "timeout" not in create.call_args.kwargs
