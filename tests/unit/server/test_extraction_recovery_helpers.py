"""Unit tests for unified extraction retry helpers and batch ownership checks."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.models import RequestContext
from core.write_contract import OUTCOMES_KEY
from service.extraction_checkpoint import EXTENSION_KEY
from service.extraction_receipts import request_belongs_to_batch, unarchived_buffered_source_ids
from service.extraction_recovery_discovery import AGENT_TURN_TASK, has_schedulable_retry_status
from service.extraction_retry import ExtractionRetryWorker
from tests.unit.commit.test_memory_identity import MemoryFS
from tests.unit.server.test_extraction_batch_recovery import setup_service

_B1 = {"client_request_id": "req-1", "message_ids": ["m1"]}
_B2 = {"client_request_id": "req-1", "message_ids": ["m1", "m2"]}


def _ctx(s, t):
    return RequestContext(account_id="acc", user_id="u1", agent_id="a1", session_id=s, trace_id=t)


def _rec(status, src, arch=()):
    return {"source_status": status, "source_message_ids": list(src),
            **({"archived_source_ids": list(arch)} if arch else {})}


@pytest.mark.parametrize("task,expected", [
    ({"status": "queued"}, True), ({"status": "running"}, True), ({"status": "failed"}, True),
    ({"status": "needs_confirmation"}, False), ({"status": "completed"}, False),
    (None, False), ({}, False), ("queued", False),
])
def test_has_schedulable_retry_status(task, expected):
    assert has_schedulable_retry_status(task) is expected


def test_wake_pending_agent_turn_forwards_ready_at_ms():
    worker = ExtractionRetryWorker(SimpleNamespace())
    worker.wake = Mock()
    ctx = _ctx("s1", "t1")
    worker.wake_pending_agent_turn(ctx)
    worker.wake_pending_agent_turn(ctx, 123456)
    assert worker.wake.call_args_list == [
        ((ctx, {"id": AGENT_TURN_TASK, "status": "queued", "ready_at_ms": None}), {}),
        ((ctx, {"id": AGENT_TURN_TASK, "status": "queued", "ready_at_ms": 123456}), {}),
    ]


@pytest.mark.parametrize("receipt,expected", [
    (_rec("BUFFERED", ["m1", "m2"]), {"m1", "m2"}),
    (_rec("BUFFERED", ["m1", "m2"], ["m1"]), {"m2"}),
    (_rec("BUFFERED", ["m1"], ["m1"]), set()),
    (_rec("ARCHIVED", ["m1"]), set()), (None, set()),
])
def test_unarchived_buffered_source_ids_cases(receipt, expected):
    assert unarchived_buffered_source_ids(receipt) == expected


@pytest.mark.parametrize("batch,request_id,receipt,expected", [
    ({"client_request_id": "", "message_ids": ["m1"]}, "", None, False),
    (_B1, "req-1", None, True), (_B1, "req-2", None, False),
    (_B2, "req-2", _rec("BUFFERED", ["m2"]), True),
    (_B2, "req-2", _rec("BUFFERED", ["m1", "m2"], ["m1"]), True),
    (_B1, "req-2", _rec("BUFFERED", ["m1"], ["m1"]), False),
    (_B1, "req-1", _rec("ARCHIVED", ["m1"]), False),
    (_B1, "req-2", _rec("ARCHIVED", ["m1"]), False),
    ({}, "req-1", None, False), (None, "req-1", None, False), (_B1, "req-1", "bad", False),
])
def test_request_belongs_to_batch_cases(batch, request_id, receipt, expected):
    assert request_belongs_to_batch(batch, request_id, receipt) is expected


def test_get_write_request_status_batch_ownership_and_archived_exclusion():
    fs, ctx = MemoryFS(), _ctx("s-own", "t2")
    service, _, manager = setup_service(fs, ctx)
    buf = manager.get_or_create(ctx.session_id, ctx=ctx)
    batch = {"archive_id": "arch-1", "client_request_id": "req-owner", "message_ids": ["m1", "m2"]}
    buf.runtime_extensions[EXTENSION_KEY] = {"version": 1, "batch": batch}
    def receipt(
        rid, src_ids, archived=(), *, status="ACCEPTED", src_status="BUFFERED",
        semantic_status="PENDING", outbox_tracking_complete=False,
    ):
        rec = {"request_id": rid, "request_status": status, "semantic_status": semantic_status,
               **_rec(src_status, src_ids, archived)}
        if outbox_tracking_complete:
            rec["outbox_tracking_complete"] = True
        return rec
    buf.runtime_extensions[OUTCOMES_KEY] = {"entries": {
        "req-cross": receipt("req-cross", ["m2"]),
        "req-partial": receipt("req-partial", ["m1", "m2"], ["m1"]),
        "req-all-arch": receipt("req-all-arch", ["m1"], ["m1"]),
        "req-archived": receipt("req-archived", ["m1"], status="SUCCEEDED", src_status="ARCHIVED",
                                semantic_status="COMPLETE", outbox_tracking_complete=True),
    }}
    assert manager.save_session_state(ctx.session_id, ctx)
    def query(rid):
        req = {"sessionId": ctx.session_id, "clientRequestId": rid, "_ctx": ctx}
        return service.get_write_request_status(req)["request_status"]
    for rid, status in (("req-owner", "RUNNING"), ("req-cross", "RUNNING"),
                        ("req-partial", "RUNNING"), ("req-all-arch", "ACCEPTED"),
                        ("req-archived", "SUCCEEDED")):
        assert query(rid) == status
    batch["retry_task"] = {"id": "arch-1", "status": "queued"}
    assert manager.save_session_state(ctx.session_id, ctx)
    assert query("req-owner") == "RECOVERING"
