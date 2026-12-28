"""Provider protocol failures must leave the M3 adapter reusable."""

from unittest.mock import Mock

import pytest

from core.errors import ToolCallProtocolError
from core.models import RequestContext
from m3.config import M3BENCH_ACCOUNT_ID
from m3.control_adapter import M3TaskContext, OGMemoryControlAdapter
from m3.eval import answer_with_adapter
from providers.embedder import MockEmbedder
from providers.graph_store import MemoryGraphStore
from providers.llm import MockLLM
from service.graph_service import GraphService


@pytest.fixture
def protocol_failure_adapter():
    provider = MockLLM()
    adapter = OGMemoryControlAdapter(
        llm=provider, graph=GraphService(MemoryGraphStore()),
        embedder=MockEmbedder(dimension=16),
    )
    error = ToolCallProtocolError("malformed provider tool call", tool_choice="auto")
    responses = iter([
        ([{"tool": "Search", "input": {"query": "red mug", "top_k": 1}}], ""),
        error,
        ([], "Recovered answer"),
    ])

    def respond(**kwargs):
        response = next(responses)
        if response is error:
            # A real Search has populated per-run state before the provider
            # fails, so the finally cleanup assertions are meaningful.
            assert adapter._search_cache
            assert adapter._search_config is not None
            assert adapter._current_task_ctx is not None
            raise error
        return response

    provider.complete_with_tools_messages = Mock(side_effect=respond)
    return adapter, provider, error


def assert_run_state_released(adapter):
    assert adapter._search_config is None
    assert adapter._current_task_ctx is None
    assert adapter._search_cache == {}
    assert adapter._seen_evidence == set()
    assert not adapter._run_lock.locked()


def test_protocol_error_propagates_and_same_adapter_can_run_again(protocol_failure_adapter):
    adapter, provider, error = protocol_failure_adapter
    ctx = RequestContext(M3BENCH_ACCOUNT_ID, "user", "agent", "session", "trace")
    task = M3TaskContext(question="What colour is the mug?", video_id="video")
    with pytest.raises(ToolCallProtocolError) as caught:
        adapter.run(ctx, task)
    assert caught.value is error
    assert len(task.search_history) == 1
    assert_run_state_released(adapter)

    result = adapter.run(ctx, M3TaskContext(question="Next question", video_id="next"))
    assert result.completed
    assert result.output == ["Recovered answer"]
    assert provider.complete_with_tools_messages.call_count == 3
    assert_run_state_released(adapter)


def test_eval_records_protocol_failure_and_answers_next_question(protocol_failure_adapter):
    adapter, provider, error = protocol_failure_adapter
    failed = answer_with_adapter(
        adapter=adapter, question="What colour is the mug?", video_id="video",
        question_id="failed", temporal_policy="unrestricted",
    )
    assert failed.error == str(error)
    assert failed.predicted_answer == ""
    assert_run_state_released(adapter)

    following = answer_with_adapter(
        adapter=adapter, question="Next question", video_id="next",
        question_id="following", temporal_policy="unrestricted",
    )
    assert following.error == ""
    assert following.predicted_answer == "Recovered answer"
    assert following.finish_reason == "done"
    assert provider.complete_with_tools_messages.call_count == 3
    assert_run_state_released(adapter)
