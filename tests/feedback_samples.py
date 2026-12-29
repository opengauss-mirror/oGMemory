"""Shared inputs for feedback schema, replay and SQL tests."""

from core.models import RequestContext

CTX = RequestContext("acme", "alice", "writer", "s1", "tr")
ITEM = dict(
    item_id="i1",
    uri="ctx://acme/agents/writer/memories/tools/export",
    unit_key="excel",
    unit_revision=1,
    node_created_at="2026-10-01T00:00:00Z",
    content_hash="v1",
    owner_space="agent:writer",
    category="tool",
    agent_memory_version=1,
    returned=True,
    exposure="delivered",
)
MANIFEST = dict(
    retrieval_id="r1",
    run_id="run1",
    items=[ITEM],
    candidates=[],
    task_signature="export",
    attempt_id="attempt-1",
    session_id="s1",
)
ASSESSMENT = dict(
    assessment_id="a1",
    subject_type="task",
    subject_id="run1",
    event_id="e1",
    run_id="run1",
    phase="first",
    verdict="success",
    source_tier="verifier",
    source_ref="ctx://acme/traces/s1/turns/t1",
    observed_at="2026-10-02T10:00:00Z",
)


AT = "2026-10-02T10:00:00Z"
LATER = "2026-10-04T10:00:00Z"
HASH = "sha256:a3aa1ae76f49b1b31aff64a464df6fa8c85eb535b10a4355d568cbf8f793ec6a"
RUN = dict(
    run_id="run1",
    client_id="host",
    initial_attempt_id="phase-a",
    task_signature="export",
    signature_method="planned_tools",
    signature_version="v1",
    signature_input_ref="plan-1",
    tool_version="tool-v1",
    environment_version="os-1",
    policy_version="p1",
    model_version="m1",
    learning_state="online",
    regular_policy_version="regular-v1",
    registered_seq=1,
)
BODY = dict(
    ITEM,
    selected=True,
    rendered=True,
    render_type="full_content",
    content_generation="g1",
    ranges=[[0, 3]],
    fragment_hash=HASH,
    body_chars=3,
)
DELIVERY = dict(
    MANIFEST,
    items=[BODY],
    attempt_id="phase-a",
    client_id="host",
    signature_method="planned_tools",
    signature_version="v1",
    signature_input_ref="plan-1",
    completed_seq=2,
    completed_at=AT,
    delivery_ref="response",
    registered_seq=2,
)
CALL = dict(
    attempt_id="phase-a",
    model_call_id="call",
    tool_call_ids=["tool"],
    submission_ref="request",
    reserved_seq=3,
    submitted_seq=4,
    submitted_at=AT,
    sequence=1,
    previous_call_id="",
    items=[["r1", "i1"]],
)
CHAIN = dict(
    run_id="run1",
    client_id="host",
    event_id="bind",
    calls=[CALL],
    decision_call_id="call",
    tool_call_id="tool",
    dispatch_id="d",
    dispatch_seq=5,
    target_receipt_id="target",
    target_seq=6,
    business_attempt=1,
    complete=True,
)
RESULT = dict(ASSESSMENT, target_receipt_id="target", verifier_version="v1", source_ref="result")
RECEIPT = dict(
    event_id="receipt",
    run_id="run1",
    attempt_id="phase-a",
    model_call_id="call",
    retrieval_id="r1",
    item_id="i1",
    exposure="confirmed",
    fragment_hash=HASH,
    ranges=[[0, 3]],
)


def register(store, ctx):
    return store.register_run(ctx, {k: v for k, v in RUN.items() if k != "registered_seq"})


def manifest(ctx, **changes):
    item = dict(BODY, uri=f"ctx://{ctx.account_id}/agents/writer/memories/tools/export")
    values = dict(DELIVERY, items=[item])
    del values["registered_seq"]
    return values | changes


def prepare(store, ctx, **changes):
    register(store, ctx)
    delivery = manifest(ctx, **changes)
    store.save_manifest(ctx, delivery)
    store.save_binding(ctx, CHAIN)
    return delivery


def fake_sql_feedback_store(*, fetchone=None, fetchall=()):
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    from fs.sql_adapter.feedback_store import SQLFeedbackStore

    store = object.__new__(SQLFeedbackStore)
    store._sql_dialect = "postgresql"
    cur = MagicMock(fetchall=MagicMock(return_value=list(fetchall)))
    if fetchone is not None:
        cur.fetchone.side_effect = list(fetchone)
    conn = MagicMock()
    conn.cursor.side_effect = lambda: contextmanager(lambda: (yield cur))()
    store._connection_transaction = lambda **kw: contextmanager(lambda: (yield conn))()
    store.bind_tenant = lambda *a: None
    return store, cur
