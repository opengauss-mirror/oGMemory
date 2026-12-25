"""Tool status at the Trace boundary. Result content alone is not execution status."""

import json
import re


def _is_error_code(code):
    return bool(code) and str(code) not in {"0", "OK", "SUCCESS"}


def tool_failed(event, response=None):
    """Return True for failure, False for explicit success, None for unknown."""
    kind = event.get("event_type")
    if kind in ("tool_success", "tool_failure"):
        return kind == "tool_failure"
    if isinstance(event.get("is_error"), bool):
        return event["is_error"]
    if isinstance(event.get("success"), bool):
        return not event["success"]
    if _is_error_code(event.get("error_code")):
        return True
    if isinstance(response, dict):
        if isinstance(response.get("isError"), bool):
            return response["isError"]
        if isinstance(response.get("success"), bool):
            return not response["success"]
        if _is_error_code(response.get("error_code")):
            return True
    return None


def failure_code(event):
    kind = event.get("event_type")
    if kind not in ("tool_failure", "tool_result", "tool_message"):
        return None
    if not tool_failed(event, event.get("tool_response") if kind == "tool_result" else None):
        return None
    response = event.get("tool_response")
    for value in (event, response, event.get("content")):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                continue
        if not isinstance(value, dict):
            continue
        error = value.get("error")
        code = value.get("error_code") or (error.get("code") if isinstance(error, dict) else None)
        if code != "tool_failure" and _is_error_code(code) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(code)):
            from core.trace_redaction import sanitize_trace_text

            return str(code) if sanitize_trace_text(str(code)) == str(code) else "tool_failure"
    return "tool_failure"
