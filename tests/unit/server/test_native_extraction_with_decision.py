"""Decision configuration selects tools while retaining native extraction controllers."""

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
@pytest.mark.parametrize("configured,enabled,rerank", [(False, False, False), (True, None, True), (True, False, False), (True, True, False), (True, True, True)])
def test_write_api_passes_decision_client_to_native_extractor(monkeypatch, mode, configured, enabled, rerank):
    config = OgMemConfig(
        provider="mock",
        retrieval_mode="agfs",
        extraction_mode=mode,
        decision=DecisionConfig(base_url="https://decision.example", model="jev")
        if configured else None,
        retrieval_decision_rerank_enabled=rerank,
        **({"decision_tool_selection_enabled": enabled} if enabled is not None else {}),
    )
    service = MemoryService(config)
    llm = MockLLM()
    monkeypatch.setattr(service, "_get_context_fs", lambda: MemoryFS())
    monkeypatch.setattr(service, "_get_outbox_store", lambda _: object())
    monkeypatch.setattr(service, "get_llm", lambda: llm)
    monkeypatch.setattr(service, "_start_outbox_worker", lambda: None)

    api = service.get_write_api()
    extractor = api._pipeline._extractors[0]
    assert extractor._mode == mode
    if mode != "fast":
        assert (extractor._decision_client is not None) == bool(enabled)
        if enabled:
            assert extractor._decision_client.config is config.decision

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


@pytest.mark.parametrize("value,decision", [(True, None), ("true", None), (True, {})])
def test_extraction_selection_requires_valid_config(value, decision):
    with pytest.raises(ValueError):
        OgMemConfig(provider="mock", decision=decision, decision_tool_selection_enabled=value)


@pytest.mark.parametrize("yaml_value,env,expected", [(None, "false", False), (None, "true", True), (False, "true", False), (True, "false", True)])
def test_extraction_selection_setting_sources(monkeypatch, yaml_value, env, expected):
    raw = {"decision": {"base_url": "https://decision.example", "model": "jev"}}
    if yaml_value is not None:
        raw["memory"] = {"extraction": {"decision_tool_selection_enabled": yaml_value}}
    monkeypatch.setattr("providers.unified_config._load_yaml", lambda _: raw)
    monkeypatch.setenv("OGMEM_EXTRACTION_DECISION_TOOL_SELECTION_ENABLED", env)
    assert OgMemConfig.load("ignored.yaml").decision_tool_selection_enabled is expected
