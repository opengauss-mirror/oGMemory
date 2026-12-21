"""Bind user feedback and sealed tool observations to the authenticated scope."""

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from hashlib import sha256

from core.errors import AccessDeniedError
from core.feedback import feedback_scope
from core.models import RequestContext
from fs.trace_contract import iter_skill_trace_pages


def _identity(*parts):
    return sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()[:32]


_host = ContextVar("feedback_host", default=None)


@contextmanager
def controlled_run(store, ctx, registration, next_sequence, snapshot):
    """Trusted host only. Use the same sequencer for delivery, submission and dispatch."""
    if store is None:
        raise ValueError("Feedback observation requires an enabled SQL backend")
    run = store.register_run(ctx, registration)
    token = _host.set((store, run, next_sequence, dict(snapshot or {})))
    try:
        yield store
    finally:
        _host.reset(token)


def current_host(store, ctx, run_id):
    host = _host.get()
    if host and host[0] is store and host[1]["scope_id"] == feedback_scope(ctx) and host[1]["run_id"] == run_id:
        return host[1:]
    return None


_RECEIPT_IDS = {"event_id", "run_id", "attempt_id", "model_call_id", "retrieval_id", "item_id", "exposure"}
_RECEIPT_FIELDS = _RECEIPT_IDS | {"receipt_channel", "fragment_hash", "ranges", "supersedes_id", "step_seq"}


def _receipt(store, ctx, data, body):
    if not isinstance(data, dict) or data.keys() - _RECEIPT_FIELDS or not _RECEIPT_IDS <= data.keys():
        raise ValueError("Invalid receipt fields")
    for key in data.keys() - {"ranges", "step_seq"}:
        value = data[key]
        if not isinstance(value, str) or not value or value != value.strip() or len(value) > 128 or "\x00" in value:
            raise ValueError("Invalid receipt identifier")
    if "step_seq" in data and (type(data["step_seq"]) is not int or data["step_seq"] <= 0):
        raise ValueError("Invalid receipt step")
    host = current_host(store, ctx, data["run_id"])
    if not host:
        raise AccessDeniedError("feedback", ctx.account_id, "unregistered feedback host")
    if body is not None and (data["exposure"] != "partial" or not isinstance(body, str)):
        raise ValueError("Only partial receipts accept a body")
    saved = store.save_receipt(ctx, data, client_id=host[0]["client_id"], body=body)
    return {"ok": True, "event_id": saved["event_id"], "ignored": saved.get("ignored", False)}


_FIELDS = {"event_id", "subject_type", "subject_id", "run_id", "retrieval_id", "item_id",
           "phase", "target_receipt_id", "verdict", "reason", "source_ref", "observed_at", "supersedes_id"}
_RESULTS = {"success", "failure", "unknown", "retracted"}
_LABELS = {"useful", "irrelevant", "incorrect", "missing", "retracted"}


def submit(service, ctx, data, receipt=None, body=None):
    if not isinstance(ctx, RequestContext) or not ctx.user_id or not ctx.agent_id:
        raise PermissionError("Feedback requires an authenticated user and agent")
    store = service._get_feedback_store()
    if store is None:
        raise ValueError("Feedback observation requires an enabled SQL backend")
    if receipt is not None and data is None:
        result = _receipt(store, ctx, receipt, body)
        service._start_outbox_worker()
        return result
    if receipt is not None or body is not None or not isinstance(data, dict) or data.keys() - _FIELDS:
        raise ValueError("Unsupported feedback fields")
    row = {key: data.get(key, "") for key in _FIELDS}
    for key, value in row.items():
        limit = 512 if key in {"source_ref", "reason"} else 128
        if not isinstance(value, str) or len(value) > limit or "\x00" in value or value != value.strip():
            raise ValueError(f"Invalid feedback field: {key}")
    kind = row["subject_type"]
    if (kind not in {"task", "step", "item"} or not row["event_id"] or not row["subject_id"]
            or row["verdict"] not in (_LABELS if kind == "item" else _RESULTS)
            or (row["verdict"] == "retracted" and not row["supersedes_id"])):
        raise ValueError("Invalid feedback subject or verdict")
    if row["observed_at"] and datetime.fromisoformat(row["observed_at"]).tzinfo is None:
        raise ValueError("observed_at must include timezone")
    if kind == "task":
        if (row["phase"] not in {"first", "final"} or row["subject_id"] != row["run_id"]
                or row["item_id"]):
            raise ValueError("Task feedback requires a run and phase")
    elif row["phase"]:
        raise ValueError("Only task outcomes have a phase")
    if kind == "item" and (not row["item_id"] or row["item_id"] != row["subject_id"]):
        raise ValueError("Item feedback requires a matching item")
    if row["retrieval_id"]:
        manifest = store.get_manifest(ctx, row["retrieval_id"])
        if (row["run_id"] and manifest.get("run_id") != row["run_id"]
                or row["item_id"] and not any(i["item_id"] == row["item_id"] and i.get("returned")
                                              for i in manifest["items"])):
            raise AccessDeniedError("feedback", ctx.account_id, "unrelated retrieval")
        row["run_id"] = manifest.get("run_id", "")
    elif row["item_id"]:
        raise ValueError("Missing retrieval_id")
    if row["source_ref"]:
        uri = row["source_ref"]
        if not (uri.startswith(f"ctx://{ctx.account_id}/traces/{ctx.session_id}/turns/")
                and service._get_trace_event_store().dreaming_trace_is_visible(uri, ctx)):
            raise AccessDeniedError("feedback", ctx.account_id, "inaccessible trace")
    result = _save(store, ctx, row, "user")
    service._start_outbox_worker()
    return {"ok": True, "assessment_id": result["assessment_id"]}


def _save(store, ctx, row, tier, *, origin_event_id=""):
    identity = _identity(feedback_scope(ctx), tier, row["event_id"])
    assessment = dict(row, assessment_id=identity, source_tier=tier, verifier_version="")
    return store.save_assessment(ctx, assessment, origin_event_id=origin_event_id)


def _is_error_code(code):
    return bool(code) and str(code) not in {"0", "OK", "SUCCESS"}


def _tool_failed(event):
    kind = event.get("event_type")
    if kind not in {"tool_result", "tool_message"}:
        return kind == "tool_failure"
    # Explicit host status takes precedence over arbitrary data returned by the tool.
    if isinstance(event.get("is_error"), bool):
        return event["is_error"]
    if isinstance(event.get("success"), bool):
        return not event["success"]
    if _is_error_code(event.get("error_code")):
        return True
    response = event.get("tool_response")
    if kind != "tool_result" or not isinstance(response, dict):
        return False
    if isinstance(response.get("isError"), bool):
        return response["isError"]
    if isinstance(response.get("success"), bool):
        return not response["success"]
    return _is_error_code(response.get("error_code"))


def _failure_code(event):
    if not _tool_failed(event):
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
        if _is_error_code(code) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(code)):
            return str(code)
    return "tool_failure"


def process(service, event):
    from fs.sql_adapter.feedback_store import feedback_event

    ctx = RequestContext(**event.payload["context"])
    key = event.payload["key"]
    expected = feedback_event(ctx, event.event_type, key)
    if event.event_type != "ASSESS_TRACE" or (event.uri, event.event_id) != (expected.uri, expected.event_id):
        raise AccessDeniedError("feedback", ctx.account_id, "invalid outbox binding")
    store = service._get_feedback_store()
    traces = service._get_trace_event_store()
    if not key.startswith(f"ctx://{ctx.account_id}/traces/{ctx.session_id}/turns/"):
        raise AccessDeniedError("feedback", ctx.account_id, "invalid trace binding")
    if not traces.dreaming_trace_is_visible(key, ctx):
        return
    for page in iter_skill_trace_pages(traces, account_id=ctx.account_id, evidence_uri=key):
        for item in page["events"]:
            tool = item["event"]
            code = _failure_code(tool)
            if not code:
                continue
            ref = f"{key}#event-{item['ordinal']}"
            step = _identity(key, tool.get("tool_use_id") or item["ordinal"])
            row = dict(event_id=_identity(ref), subject_type="step", subject_id=step,
                       verdict="failure", reason=code, source_ref=ref, phase="",
                       run_id="", retrieval_id="", item_id="", observed_at="", supersedes_id="")
            _save(store, ctx, row, "tool", origin_event_id=event.event_id)
