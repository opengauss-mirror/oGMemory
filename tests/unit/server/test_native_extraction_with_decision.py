"""Retrieval Decision configuration must not select an extraction controller."""

from unittest.mock import Mock

import pytest

from core.models import RequestContext
from extraction.tools import _Span
from providers.decision import DecisionConfig
from providers.llm.mock_llm import MockLLM
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService
from tests.unit.commit.test_memory_identity import MemoryFS


@pytest.mark.parametrize("mode", ["lazy", "eager", "fast"])
@pytest.mark.parametrize("configured", [False, True])
def test_write_api_does_not_initialize_retrieval_decision_client(monkeypatch, mode, configured):
    config = OgMemConfig(
        provider="mock",
        retrieval_mode="agfs",
        extraction_mode=mode,
        decision=DecisionConfig(base_url="https://decision.example", model="jev")
        if configured else None,
        retrieval_decision_rerank_enabled=configured,
    )
    service = MemoryService(config)
    llm = MockLLM()
    decision_factory = Mock(side_effect=AssertionError("extraction initialized Decision"))
    monkeypatch.setattr(service, "_get_context_fs", lambda: MemoryFS())
    monkeypatch.setattr(service, "_get_outbox_store", lambda _: object())
    monkeypatch.setattr(service, "get_llm", lambda: llm)
    monkeypatch.setattr(service, "get_decision_client", decision_factory)
    monkeypatch.setattr(service, "_start_outbox_worker", lambda: None)

    api = service.get_write_api()
    extractor = api._pipeline._extractors[0]
    assert extractor._mode == mode
    decision_factory.assert_not_called()

    if mode == "lazy":
        chat = Mock(return_value=([], "[]"))
        eager = Mock(side_effect=AssertionError("native completion fell back to eager"))
        monkeypatch.setattr(llm, "complete_with_tools_messages", chat)
        monkeypatch.setattr(llm, "complete_with_tools", eager)
        ctx = RequestContext("acme", "alice", "assistant", "session", "trace")
        candidates = extractor._structure_span_lazy(
            _Span(0, 0, categories=["preference"]), "Hello.", ctx, archive_id="archive",
            focused_messages=[{"role": "user", "content": "Hello."}],
            categories=frozenset({"preference"}),
        )
        assert candidates == []
        chat.assert_called_once()
        eager.assert_not_called()
        decision_factory.assert_not_called()
