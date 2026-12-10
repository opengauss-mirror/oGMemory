"""Bind user feedback and sealed tool observations to the authenticated scope."""

import json
import re
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256

from core.errors import AccessDeniedError
from core.models import OutboxEvent, RequestContext


def _identity(*parts):
    return sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()[:32]


def feedback_event(ctx, kind, key):
    from core.feedback import feedback_scope

    identity = _identity("feedback-v1", feedback_scope(ctx), kind, key)
    return OutboxEvent(
        event_id=identity, event_type=kind, status="PENDING",
        uri=f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/feedback/{identity}",
        payload={"context": asdict(ctx), "key": key},
    )


_FIELDS = {"event_id", "subject_type", "subject_id", "run_id", "retrieval_id", "item_id",
           "phase", "verdict", "reason", "source_ref", "observed_at", "supersedes_id"}
_RESULTS = {"success", "failure", "unknown", "retracted"}
_LABELS = {"useful", "irrelevant", "incorrect", "missing", "retracted"}


def submit(service, ctx, data):
    if not isinstance(ctx, RequestContext) or not ctx.user_id or not ctx.agent_id:
        raise PermissionError("Feedback requires an authenticated user and agent")
    store = service._get_feedback_store()
    if store is None:
        raise ValueError("Feedback observation requires an enabled SQL backend")
    if not isinstance(data, dict) or data.keys() - _FIELDS:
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
    from core.feedback import feedback_scope

    identity = _identity(feedback_scope(ctx), tier, row["event_id"])
    assessment = dict(row, assessment_id=identity, source_tier=tier, verifier_version="")
    event = feedback_event(ctx, "REBUILD_UTILITY", identity)
    return store.save_assessment(ctx, assessment, event=event, origin_event_id=origin_event_id)


def _failure_code(event):
    if event.get("event_type") not in {"tool_failure", "tool_result", "tool_success", "tool_message"}:
        return None
    failure = event["event_type"] == "tool_failure" or event.get("is_error") is True
    for value in (event, event.get("error"), event.get("tool_response"), event.get("content")):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                continue
        if not isinstance(value, dict):
            continue
        error = value.get("error")
        code = value.get("error_code") or (error.get("code") if isinstance(error, dict) else None)
        if code is None and value is event.get("error"):
            code = value.get("code")
        if code and str(code) not in {"0", "OK", "SUCCESS"}:
            return str(code) if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(code)) else "tool_failure"
        failure |= bool(error) or value.get("success") is False
    return "tool_failure" if failure else None


def process(service, event):
    ctx = RequestContext(**event.payload["context"])
    key = event.payload["key"]
    expected = feedback_event(ctx, event.event_type, key)
    if (event.uri, event.event_id) != (expected.uri, expected.event_id):
        raise AccessDeniedError("feedback", ctx.account_id, "invalid outbox binding")
    store = service._get_feedback_store()
    if event.event_type == "REBUILD_UTILITY":
        store.rebuild(ctx)
        return
    traces = service._get_trace_event_store()
    if not key.startswith(f"ctx://{ctx.account_id}/traces/{ctx.session_id}/turns/"):
        raise AccessDeniedError("feedback", ctx.account_id, "invalid trace binding")
    if not traces.dreaming_trace_is_visible(key, ctx):
        return
    cursor = 0
    while True:
        page = traces.read_skill_trace_event_page(
            account_id=ctx.account_id, evidence_uri=key, after_ordinal=cursor, limit=128,
        )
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
        if page["done"]:
            return
        if page["next_ordinal"] <= cursor:
            raise ValueError("Feedback trace paging did not advance")
        cursor = page["next_ordinal"]
