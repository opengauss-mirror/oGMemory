"""Capture messages submitted through the MCP memory-write boundary."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from billing.models import QuotaExceededError
from core.models import RequestContext
from core.tool_status import failure_code, tool_failed
from skills.sanitizer import sanitize_trace_text

logger = logging.getLogger(__name__)
_CONTENT_CHARS = 10_000


def validate_trace_messages(messages: Any) -> None:
    """Validate the containers consumed by native-message conversion."""
    if not isinstance(messages, list):
        raise ValueError("traceMessages must be a list")
    for index, message in enumerate(messages):
        path = f"traceMessages[{index}]"
        if not isinstance(message, dict):
            raise ValueError(f"{path} must be an object")
        role = message.get("role")
        if not isinstance(role, str) or role.strip() not in {"system", "user", "assistant", "tool"}:
            raise ValueError(f"{path}.role must be system, user, assistant, or tool")
        content = message.get("content")
        if role.strip() != "tool" and content is not None:
            if not isinstance(content, (str, list)):
                raise ValueError(f"{path}.content must be text or a list of blocks")
            if isinstance(content, list) and any(
                not isinstance(block, dict) or not isinstance(block.get("type"), str) for block in content
            ):
                raise ValueError(f"{path}.content blocks must be objects with a string type")
        tool_calls = message.get("tool_calls")
        if tool_calls is not None:
            if not isinstance(tool_calls, list):
                raise ValueError(f"{path}.tool_calls must be a list")
            if any(not isinstance(call, dict) or not isinstance(call.get("function", {}), dict) for call in tool_calls):
                raise ValueError(f"{path}.tool_calls entries must be objects with a function object")


def _tool_event(source, name, call_id, content, *, observe, paired=True):
    failed = tool_failed(source) if observe else source.get("is_error")
    kind = "tool_message"
    if paired:
        # Legacy skill pairing requires a completion event even for unlabelled results.
        kind = "tool_failure" if failed else "tool_success"
    event = {"event_type": kind, "tool_name": name, "tool_use_id": call_id,
             "tool_response" if paired else "content": content}
    if not observe:
        return event
    if failed is not None:
        event["is_error"] = failed
    if failed:
        event["error_code"] = failure_code({**event, "error_code": source.get("error_code"),
                                            "error": source.get("error")})
    return event


def message_events(messages: list[dict[str, Any]], *, observe=False) -> list[dict]:
    """Convert ordered message blocks to canonical lifecycle events."""
    events, calls = [], {}
    for message in messages:
        role = str(message.get("role") or "").strip()
        content = message.get("content", "")
        call_id = str(message.get("tool_call_id", ""))
        if role == "tool" and call_id and call_id in calls:
            events.append(_tool_event(message, calls.pop(call_id), call_id, content, observe=observe))
            continue
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        texts, reasoning = [], []
        model_reasoning = message.get("reasoning_content") or message.get("reasoning")
        if role == "assistant" and model_reasoning:
            reasoning.append(str(model_reasoning))

        def flush_text():
            text = "\n".join(texts)
            if role == "assistant" and (text or reasoning):
                events.append({"event_type": "assistant_message", "assistant_message": text,
                               "reasoning": "\n".join(reasoning)})
            elif role in {"user", "system"} and text:
                events.append({"event_type": f"{role}_message", "prompt": text})
            elif role == "tool" and text:
                call_id = str(message.get("tool_call_id", ""))
                name = message.get("name") or calls.get(call_id, "unknown_tool")
                events.append(_tool_event(message, name, call_id, text, observe=observe, paired=False))
            texts.clear()
            reasoning.clear()

        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind in {"text", "output_text", "input_text"}:
                if block.get("text") is not None:
                    texts.append(str(block["text"]))
            elif kind in {"thinking", "reasoning"} and role == "assistant":
                reasoning.append(str(block.get("thinking") or block.get("text") or ""))
            elif kind == "tool_use" and role == "assistant":
                flush_text()
                call_id = str(block.get("id", ""))
                calls[call_id] = block.get("name", "unknown_tool")
                events.append({"event_type": "tool_start", "tool_name": calls[call_id],
                               "tool_use_id": call_id, "tool_input": block.get("input", {})})
            elif kind == "tool_result":
                flush_text()
                call_id = str(block.get("tool_use_id", ""))
                events.append(_tool_event(block, calls.get(call_id, "unknown_tool"), call_id, block.get("content", ""), observe=observe))
        flush_text()
        for call in (message.get("tool_calls") or []) if role == "assistant" else []:
            function = call.get("function", {})
            call_id = str(call.get("id", ""))
            calls[call_id] = function.get("name", "unknown_tool")
            events.append({"event_type": "tool_start", "tool_name": calls[call_id],
                           "tool_use_id": call_id, "tool_input": function.get("arguments", "")})
    return events


_RETRY_PREFIX = "tr1"
_MAX_BIGINT_INDEX = 9_223_372_036_854_775_807
_AUTO = object()


@dataclass(frozen=True)
class TraceCaptureResult:
    captured: bool
    batch_id: str = ""
    request_id: str = ""
    stop_event_index: int | None = None
    session_generation: str = ""
    error_code: str = ""
    retryable: bool = False
    http_status: int | None = None


@dataclass(frozen=True)
class TraceRetryTarget:
    token: str
    batch_id: str
    stop_event_index: int | None
    request_id: str
    session_generation: str = ""


def format_trace_retry_id(
    batch_id: str,
    request_id: str,
    stop_event_index: int | None = None,
    session_generation: str | None = None,
) -> str:
    """Bind a trace retry token to the original batch, persisted turn-end index, generation, and request ID."""
    stop = str(stop_event_index) if isinstance(stop_event_index, int) and stop_event_index > 0 else ""
    gen = (session_generation or "").strip()
    return f"{_RETRY_PREFIX}:{batch_id}:{stop}:{gen}:{request_id}"


def issue_trace_retry_id(outcome: TraceCaptureResult) -> str | None:
    """Single issuance rule for batch-bound trace retry tokens across initial and retry failures."""
    if outcome.retryable and outcome.batch_id and outcome.request_id:
        return format_trace_retry_id(
            outcome.batch_id, outcome.request_id, outcome.stop_event_index, outcome.session_generation,
        )
    return None


def max_trace_retry_id(client_request_id: str | None = None) -> str:
    """Upper-bound retry token shape reserved during initial request-size validation."""
    request_token = (client_request_id or "").strip() or ("0" * 64)
    return format_trace_retry_id("f" * 64, request_token, _MAX_BIGINT_INDEX, "f" * 32)


def max_trace_retry_header_bytes(client_request_id: str | None = None) -> int:
    """Upper-bound serialized JSON byte overhead for attaching trace_request_id to a retry."""
    return len(json.dumps({"trace_request_id": max_trace_retry_id(client_request_id)}, ensure_ascii=False).encode("utf-8"))


def parse_trace_retry_id(token: str) -> TraceRetryTarget:
    """Parse and validate a structured trace retry token."""
    parts = token.split(":", 4)
    if len(parts) != 5 or parts[0] != _RETRY_PREFIX:
        raise ValueError("Invalid trace_request_id")
    batch_id, stop_raw, gen_raw, request_id = parts[1], parts[2], parts[3], parts[4]
    if len(batch_id) != 64 or any(ch not in "0123456789abcdef" for ch in batch_id):
        raise ValueError("Invalid trace_request_id")
    if gen_raw and (len(gen_raw) > 32 or gen_raw != gen_raw.strip() or "\x00" in gen_raw):
        raise ValueError("Invalid trace_request_id")
    if not request_id or request_id != request_id.strip() or len(request_id) > 128 or "\x00" in request_id:
        raise ValueError("Invalid trace_request_id")
    stop_index: int | None = None
    if stop_raw:
        if not (stop_raw.isascii() and stop_raw.isdigit()) or not (0 < int(stop_raw) <= _MAX_BIGINT_INDEX):
            raise ValueError("Invalid trace_request_id")
        stop_index = int(stop_raw)
    return TraceRetryTarget(
        token=token, batch_id=batch_id, stop_event_index=stop_index,
        request_id=request_id, session_generation=gen_raw,
    )


def parse_trace_retry_request(
    trace_request_id: Any,
    *,
    client_request_id: Any = None,
) -> TraceRetryTarget:
    """Validate a public trace_request_id argument and enforce agreement with client_request_id."""
    if (
        not isinstance(trace_request_id, str)
        or not trace_request_id.strip()
        or len(trace_request_id.strip()) > 256
        or "\x00" in trace_request_id
    ):
        raise ValueError("Invalid trace_request_id")
    target = parse_trace_retry_id(trace_request_id.strip())
    if client_request_id is not None:
        raw_client = str(client_request_id).strip()
        if raw_client and raw_client != target.request_id:
            raise ValueError("trace_request_id cannot differ from client_request_id")
    return target


def trace_capture_fields(
    outcome: TraceCaptureResult,
    *,
    reusable_request_id: Any = _AUTO,
) -> dict[str, Any]:
    """Build consistent trace capture status fields without altering write receipts."""
    if outcome.captured:
        return {"trace_captured": True, "trace_status": "CAPTURED"}
    resolved = issue_trace_retry_id(outcome) if reusable_request_id is _AUTO else reusable_request_id
    retry_id = str(resolved or "").strip()
    can_retry = bool(outcome.retryable and retry_id)
    error_code = outcome.error_code or "trace_capture_failed"
    error: dict[str, Any] = {
        "code": "TRACE_CAPTURE_PENDING" if can_retry else error_code.upper(),
        "error_code": error_code,
        "retryable": can_retry,
    }
    if outcome.batch_id:
        error["trace_batch_id"] = outcome.batch_id
    if can_retry:
        error["retry_action"] = "retry_trace"
        error["trace_request_id"] = retry_id
        if outcome.stop_event_index is not None:
            error["stop_event_index"] = outcome.stop_event_index
    return {
        "trace_captured": False,
        "trace_status": "PENDING" if can_retry else "FAILED",
        "trace_error": error,
    }


def trace_retry_outcome_fields(outcome: TraceCaptureResult) -> dict[str, Any]:
    """Build top-level acknowledgement fields for trace-only retry calls."""
    fields = trace_capture_fields(outcome)
    can_retry = fields.get("trace_status") == "PENDING"
    return {
        "ok": outcome.captured,
        "status": "trace_captured" if outcome.captured else ("trace_pending" if can_retry else "trace_failed"),
        "request_status": "COMPLETED" if outcome.captured else "FAILED",
        "retryable": bool(not outcome.captured and can_retry),
        **fields,
    }


def retry_write_trace_result(
    service: Any,
    ctx: RequestContext,
    messages: list[dict[str, Any]],
    *,
    session_id: str,
    target: TraceRetryTarget,
) -> TraceCaptureResult:
    """Bind a validated retry target back to its original trace batch without repeating memory writes."""
    return capture_write_trace_result(
        service,
        ctx,
        messages,
        session_id=session_id,
        client_request_id=target.request_id,
        expected_batch_id=target.batch_id,
        stop_event_index=target.stop_event_index,
        session_generation=target.session_generation or None,
    )


def capture_write_trace_result(
    service: Any,
    ctx: RequestContext,
    messages: list[dict[str, Any]],
    *,
    session_id: str,
    client_request_id: str | None = None,
    expected_batch_id: str | None = None,
    stop_event_index: int | None = None,
    session_generation: str | None = None,
) -> TraceCaptureResult:
    """Persist an ordered, bounded write batch, finalize its turn, and keep structured failure details."""
    request_id = (client_request_id or "").strip() or uuid4().hex
    batch = ""
    stored_stop_index = stop_event_index if isinstance(stop_event_index, int) and stop_event_index > 0 else None
    bound_gen = (session_generation or "").strip()
    try:
        identity = [ctx.account_id, ctx.user_id, ctx.agent_id, session_id, request_id]
        batch = hashlib.sha256(
            json.dumps([identity, messages], ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        if expected_batch_id is not None and batch != expected_batch_id:
            return TraceCaptureResult(
                captured=False, batch_id=expected_batch_id, request_id=request_id,
                session_generation=bound_gen,
                error_code="trace_retry_batch_mismatch", retryable=False,
            )
        if expected_batch_id is None and not bound_gen:
            begin_fn = getattr(service, "begin_trace_feedback_generation", None)
            if callable(begin_fn):
                try:
                    bound_gen = str(begin_fn(ctx, session_id) or "").strip()
                except Exception as exc:
                    from core.errors import AccessDeniedError

                    retryable = not isinstance(exc, (AccessDeniedError, ValueError))
                    logger.warning("MCP write trace generation lookup failed: %s", type(exc).__name__)
                    return TraceCaptureResult(
                        captured=False, batch_id=batch, request_id=request_id,
                        error_code="trace_persistence_unavailable" if retryable else "trace_capture_failed",
                        retryable=retryable,
                    )
        if stored_stop_index is None:
            observe = getattr(getattr(service, "_cfg", None), "feedback_observation_enabled", False) is True
            events = message_events(messages, observe=observe)
            assistant = ""
            for event in events:
                for field in ("prompt", "assistant_message", "reasoning", "tool_input", "tool_response", "content"):
                    if field not in event:
                        continue
                    value = event[field]
                    content = sanitize_trace_text(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
                    event[field] = content[:_CONTENT_CHARS]
                    if len(content) > _CONTENT_CHARS:
                        event["truncated"] = True
                if event.get("assistant_message"):
                    assistant = event["assistant_message"]

            end = {"event_type": "turn_end", "status": "ok", "boundary": "mcp_write"}
            if assistant:
                end["assistant_message"] = assistant
            events.append(end)
            for index, event in enumerate(events):
                stored = _append(
                    service, ctx, batch, index, event, session_id=session_id,
                    session_generation=bound_gen if event["event_type"] == "turn_end" else "",
                )
                if not stored.get("ok"):
                    return TraceCaptureResult(
                        captured=False, batch_id=batch, request_id=request_id,
                        session_generation=bound_gen,
                        error_code=str(stored.get("error_code") or "trace_persistence_unavailable"),
                        retryable=bool(stored.get("retryable", True)),
                    )
            stored_stop_index = stored["event_index"]
        finalize_params: dict[str, Any] = {
            "_ctx": ctx,
            "sessionId": session_id,
            "stopEventIndex": stored_stop_index,
        }
        if stop_event_index is not None:
            finalize_params["writeBatchId"] = batch
        if bound_gen:
            finalize_params["feedbackSessionGeneration"] = bound_gen
        result = service.finalize_session_trace(finalize_params)
        if not result.get("ok"):
            return TraceCaptureResult(
                captured=False, batch_id=batch, request_id=request_id,
                stop_event_index=stored_stop_index,
                session_generation=bound_gen,
                error_code=str(result.get("error_code") or "trace_finalization_unavailable"),
                retryable=bool(result.get("retryable", True)),
            )
        return TraceCaptureResult(
            captured=True, batch_id=batch, request_id=request_id,
            stop_event_index=stored_stop_index,
            session_generation=bound_gen,
        )
    except QuotaExceededError as exc:
        logger.warning("MCP write trace capture quota rejected: %s", type(exc).__name__)
        code = str(getattr(exc, "error_code", None) or "QUOTA_EXCEEDED").strip().lower() or "quota_exceeded"
        http_status = getattr(exc, "http_status", None)
        return TraceCaptureResult(
            captured=False, batch_id=batch, request_id=request_id,
            stop_event_index=stored_stop_index,
            session_generation=bound_gen,
            error_code=code,
            retryable=http_status == 429,
            http_status=http_status if isinstance(http_status, int) else None,
        )
    except Exception as exc:
        logger.warning("MCP write trace capture failed: %s", type(exc).__name__)
        return TraceCaptureResult(
            captured=False, batch_id=batch, request_id=request_id,
            stop_event_index=stored_stop_index,
            session_generation=bound_gen,
            error_code="trace_capture_failed",
            retryable=isinstance(exc, (TimeoutError, ConnectionError, OSError)),
        )


def capture_write_trace(
    service: Any,
    ctx: RequestContext,
    messages: list[dict[str, Any]],
    *,
    session_id: str,
    client_request_id: str | None = None,
) -> bool:
    """Persist an ordered, bounded write batch and finalize its turn."""
    return capture_write_trace_result(
        service, ctx, messages, session_id=session_id, client_request_id=client_request_id,
    ).captured


def _append(
    service: Any, ctx: RequestContext, batch: str, index: int, event: dict[str, Any],
    *, session_id: str, session_generation: str = "",
) -> dict[str, Any]:
    event_id = hashlib.sha256(f"mcp-write:{batch}:{index}".encode()).hexdigest()
    params: dict[str, Any] = {
        "_ctx": ctx,
        "sessionId": session_id,
        "eventId": event_id,
        "hookType": event["event_type"],
        "event": {**event, "write_batch_id": batch},
    }
    if session_generation:
        params["feedbackSessionGeneration"] = session_generation
    return service.add_session_trace(params)
