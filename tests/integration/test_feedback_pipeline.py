"""Exercise the actual SQL queue, trace finalizer, HTTP feedback and account erasure."""

import os
from uuid import uuid4

import pytest

import server.app as http
from core.errors import AccessDeniedError
from core.models import RequestContext
from index.outbox_worker import OutboxWorker
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService
from tests.feedback_samples import AT, CALL, CHAIN, RECEIPT, RESULT, RUN
from tests.integration.test_sql_feedback_store import prepare


pytestmark = pytest.mark.integration


@pytest.fixture
def runtime():
    dsn = os.getenv("OGMEM_TEST_SQL_DSN")
    if not dsn:
        pytest.skip("requires disposable OGMEM_TEST_SQL_DSN")
    account = "feedback-" + uuid4().hex
    service = MemoryService(config=OgMemConfig(
        storage_backend="sql", sql_connection_string=dsn, sql_dialect="auto",
        feedback_observation_enabled=True, index_workers=0, account_id=account,
        user_id="alice", agent_id="writer",
    ))
    try:
        yield service, RequestContext(account, "alice", "writer", "s1", "req")
    finally:
        service.shutdown()


def drain(service, ctx):
    outbox = service._get_outbox_store(service._get_context_fs())
    worker = OutboxWorker(None, None, feedback_handler=service._process_feedback)
    worker._utility_rebuild_handler = service._process_utility_rebuild
    for _ in range(4):
        pending = outbox.list_pending(ctx.account_id)
        if not pending:
            return
        stats = worker.run_once(outbox, [ctx.account_id], pending_events=pending)
        assert stats["failed"] == 0
    pytest.fail("feedback queue did not drain")


def test_http_receipt_rating_replay_and_admin_erasure(runtime, monkeypatch):
    service, ctx = runtime
    keys = service.get_key_manager()
    keys.create_account(ctx.account_id, "admin")
    keys.register_user(ctx.account_id, ctx.user_id)
    monkeypatch.setattr(http, "_get_service", lambda: service)
    store = service._get_feedback_store()
    prepare(store, ctx)
    client = http.app.test_client()

    def post(**fields):
        return client.post("/api/v1/feedback", json={"sessionId": "s1", "userId": "alice",
                           "agentId": "writer", **fields})

    assert post(receipt=RECEIPT).status_code == 403
    with service.feedback_run(ctx, RUN, lambda: 2):
        assert post(receipt=RECEIPT).status_code == 200
        assert post(receipt=dict(RECEIPT, client_id="host")).status_code == 400
    row = dict(event_id="rating", subject_type="item", subject_id="i1", item_id="i1",
               retrieval_id="r1", verdict="useful")
    response = post(assessment=row)
    assert response.status_code == 200 and post(assessment=row).json == response.json
    assert post(assessment=dict(row, verdict="incorrect")).status_code == 400
    drain(service, ctx)
    assert not store.utilities(ctx)
    assert keys.delete_user(ctx.account_id, "alice", preserve_admin=True)
    assert store.utilities(ctx) == []
    with pytest.raises(AccessDeniedError):
        store.get_manifest(ctx, "r1")


def test_sealed_tool_failure_replay_is_idempotent(runtime):
    service, ctx = runtime
    for index, event in enumerate([{"event_type": "tool_failure", "error": {"code": "INVALID_ARGUMENT"}},
                                   {"event_type": "turn_end", "status": "ok"}]):
        saved = service.add_session_trace({"_ctx": ctx, "sessionId": ctx.session_id, "event": event,
                                          "hookType": event["event_type"], "eventId": str(index)})
        assert saved["ok"], saved
    store = service._get_feedback_store()
    for _ in range(2):
        result = service.finalize_session_trace({"_ctx": ctx, "sessionId": ctx.session_id,
                                                 "stopEventIndex": saved["event_index"]})
        assert result["ok"], result
        drain(service, ctx)
    with store._cursor(ctx, write=False) as cur:
        refs = [r["source_ref"] for kind, r in store._records(cur, ctx, "") if kind == "assessment"]
    assert len(refs) == 1 and refs[0].startswith(result["uri"] + "#event-")
    assert not store.outcomes(ctx, result["uri"])
    for phase, verdict in (("first", "failure"), ("final", "success")):
        service.submit_feedback({"_ctx": ctx, "assessment": dict(
            event_id=phase, phase=phase, verdict=verdict, subject_type="task",
            subject_id="export", run_id="export", source_ref=result["uri"],
        )})
    drain(service, ctx)
    assert store.outcomes(ctx, result["uri"]) == {"first": "unknown", "final": "unknown"}
    assert not store.utilities(ctx)  # No recorded delivery, even though the host reported success.
    store.revoke_source(ctx, result["uri"])
    assert not store.outcomes(ctx, result["uri"])


def test_compose_saves_only_after_checkpoint_under_session_lock(runtime, monkeypatch):
    from fs.sql_adapter.session_mutation import active_session_guard

    service, ctx = runtime
    store = service._get_feedback_store()
    params = {"_ctx": ctx, "sessionId": ctx.session_id, "include_feedback_ids": True}
    calls = []
    monkeypatch.setattr(service.get_session_manager(), "save_session_state", lambda *_: checkpoint)
    monkeypatch.setattr(store, "save_manifest", lambda *a, **kw: calls.append(active_session_guard()))
    checkpoint = False
    assert service.compose(params)["status"] == "needs_confirmation" and not calls
    checkpoint = True
    assert service.compose(params)["retrieval_id"] and len(calls) == 1 and calls[0] is not None


def test_compose_to_frozen_unit_and_retraction(runtime):
    from benchmarks.trace_feedback.scenario import recall_scenario

    service, ctx = runtime
    store = service._get_feedback_store()
    host, params, _, node, _ = recall_scenario(
        ctx.account_id, store, scores={"first": .9}, revision=7, query="export", content="Export instructions",
    )
    ctx = params["_ctx"]
    with service.feedback_run(ctx, RUN, lambda: 2):
        try:
            result = host.compose(dict(params, run_id="run1", attempt_id="phase-a"))
        finally:
            host.shutdown()
        rid, iid = result["retrieval_id"], result["items"][0]["item_id"]
        item = store.get_manifest(ctx, rid)["items"][0]
        assert item["unit_revision"] == 7
        node.metadata["agent_memory"]["units"]["first"]["revision"] = 8
        store.save_binding(ctx, dict(CHAIN, calls=[dict(CALL, items=[[rid, iid]])]))
        store.save_assessment(ctx, RESULT)
        assert not store.utilities(ctx, as_of=AT)
        receipt = dict(RECEIPT, retrieval_id=rid, item_id=iid, fragment_hash=item["fragment_hash"],
                       ranges=item["ranges"])
        service.submit_feedback({"_ctx": ctx, "receipt": receipt})
        drain(service, ctx)
        assert store.utilities(ctx, as_of=AT)[0]["successes"] == 1
        del receipt["ranges"], receipt["fragment_hash"]
        receipt.update(event_id="undo", exposure="unknown", supersedes_id="receipt")
        service.submit_feedback({"_ctx": ctx, "receipt": receipt})
        drain(service, ctx)
        assert not store.utilities(ctx, as_of=AT)
