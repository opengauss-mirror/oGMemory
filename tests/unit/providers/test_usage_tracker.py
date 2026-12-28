import pytest

from core.errors import OperationDeadlineExceededError
from core.write_contract import error_fields
from providers.token_tracker import TokenTracker, UsagePersistenceError, UsageTracker, usage_scope


def test_usage_tracker_correlates_tool_tokens_by_tool_category_and_session():
    tracker = UsageTracker()

    llm_call_id = tracker.record_llm(
        120,
        30,
        session_id="session-a",
    )
    tracker.record_tool_call(
        tool_name="read_memory_node",
        category="tool",
        session_id="session-a",
        status="success",
        duration_ms=25.5,
        prompt_tokens=100,
        completion_tokens=20,
        llm_call_id=llm_call_id,
    )
    tracker.record_tool_call(
        tool_name="read_memory_node",
        category="tool",
        session_id="session-a",
        status="error",
        duration_ms=None,
        prompt_tokens=10,
        completion_tokens=5,
    )

    snapshot = tracker.snapshot()

    by_tool = snapshot.tool_stats["by_tool"]["read_memory_node"]
    assert by_tool["call_count"] == 2
    assert by_tool["success_count"] == 1
    assert by_tool["fail_count"] == 1
    assert by_tool["total_prompt_tokens"] == 110
    assert by_tool["total_completion_tokens"] == 25
    assert by_tool["total_tokens"] == 135
    assert by_tool["llm_call_ids"] == [llm_call_id]

    by_category = snapshot.tool_stats["by_category"]["tool"]
    assert by_category["call_count"] == 2
    assert by_category["total_tokens"] == 135

    by_session = snapshot.tool_stats["by_session"]["session-a"]
    assert by_session["llm_calls"] == 1
    assert by_session["tool_calls"] == 2
    assert by_session["input_tokens"] == 120
    assert by_session["output_tokens"] == 30
    assert by_session["tool_tokens"] == 135


def test_token_tracker_keeps_legacy_snapshot_and_supports_tool_calls():
    tracker = TokenTracker()
    tracker.record_llm(10, 5)
    tracker.record_embed(7)
    tracker.record_tool_call(
        tool_name="calculator",
        category="tool",
        session_id="session-b",
        status="completed",
        prompt_tokens=3,
        completion_tokens=2,
    )

    snapshot = tracker.snapshot()

    assert snapshot.input_tokens == 10
    assert snapshot.output_tokens == 5
    assert snapshot.embed_tokens == 7
    assert snapshot.tool_stats["by_tool"]["calculator"]["total_tokens"] == 5


@pytest.mark.parametrize(
    "deadline,original,wrapped,status,code",
    [
        (None, TimeoutError("slot"), True, 500, "MODEL_USAGE_PERSISTENCE_FAILED"),
        (0, TimeoutError("slot"), False, 503, "WRITE_DEPENDENCY_UNAVAILABLE"),
        (123, TimeoutError("slot"), False, 503, "WRITE_DEPENDENCY_UNAVAILABLE"),
        (None, ValueError("store"), True, 500, "MODEL_USAGE_PERSISTENCE_FAILED"),
        (123, ValueError("store"), True, 500, "MODEL_USAGE_PERSISTENCE_FAILED"),
        (None, OperationDeadlineExceededError("expired"), False, 504, "WRITE_DEADLINE_EXCEEDED"),
        (123, OperationDeadlineExceededError("expired"), False, 504, "WRITE_DEADLINE_EXCEEDED"),
        (None, UsagePersistenceError("existing"), False, 500, "MODEL_USAGE_PERSISTENCE_FAILED"),
        (123, UsagePersistenceError("existing"), False, 500, "MODEL_USAGE_PERSISTENCE_FAILED"),
    ],
)
def test_usage_storage_error_contract(deadline, original, wrapped, status, code):
    class Store:
        def record(self, event, **kwargs):
            assert kwargs == ({} if deadline is None else {"deadline": deadline})
            assert event["allocations"][("a", "user:u")]["embed_tokens"] == 7
            raise original

    original.sql_commit_failed = True
    tracker = TokenTracker()
    tracker.set_usage_store(Store())
    with usage_scope("a", "user:u"), pytest.raises(Exception) as caught:
        tracker.record_embed(7, deadline=deadline)
    error = caught.value
    if wrapped:
        assert type(error) is UsagePersistenceError
        assert str(error) == "Model usage persistence failed"
        assert error.__cause__ is original and error.__cause__.sql_commit_failed
    else:
        assert error is original
    fields = error_fields(error)
    assert fields["http_status"] == status
    assert fields["error_detail"]["code"] == code
    assert fields["error_detail"]["retry_action"] == (
        "manual_review" if status == 500 else "retry_same_request"
    )


def test_usage_without_store_keeps_nonblocking_billing_sink():
    def unavailable(event):
        raise TimeoutError("billing sink unavailable")

    tracker = TokenTracker()
    tracker.set_billing_sink(unavailable)
    with usage_scope("a", "user:u"):
        tracker.record_embed(7)
    assert tracker.snapshot().embed_tokens == 7


@pytest.mark.parametrize("nested", [False, True])
def test_failure_storage_chain_preserves_diagnostics_without_provider_context(nested):
    import traceback

    secret = "SYNTHETIC_PROVIDER_PRIVATE_PAYLOAD"
    timeout = TimeoutError("slot")
    timeout.sql_commit_failed = True
    driver_err = RuntimeError("internal driver detail")

    class Store:
        def record(self, event):
            if nested:
                try:
                    raise driver_err
                except RuntimeError:
                    raise timeout from driver_err
            raise timeout

    tracker = TokenTracker()
    tracker.set_usage_store(Store())
    with usage_scope("a", "user:u"), pytest.raises(UsagePersistenceError) as caught:
        try:
            raise ValueError(secret)
        except ValueError:
            tracker.record_failure("embedding")
    error = caught.value
    assert error.__cause__ is timeout and timeout.sql_commit_failed
    if nested:
        assert timeout.__cause__ is driver_err
    fields = error_fields(error)
    rendered = "".join(traceback.format_exception(error))
    assert secret not in rendered and secret not in str(fields)
    if nested:
        assert "internal driver detail" in rendered and "internal driver detail" in str(fields)
    assert fields["http_status"] == 500
    assert fields["error_detail"]["code"] == "MODEL_USAGE_PERSISTENCE_FAILED"
    assert fields["error_detail"]["retry_action"] == "manual_review"
