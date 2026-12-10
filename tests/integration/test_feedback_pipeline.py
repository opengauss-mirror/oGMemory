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
from tests.unit.fs.test_feedback_store import ITEM, MANIFEST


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
    for _ in range(4):
        pending = outbox.list_pending(ctx.account_id)
        if not pending:
            return
        stats = worker.run_once(outbox, [ctx.account_id], pending_events=pending)
        assert stats["failed"] == 0
    pytest.fail("feedback queue did not drain")


def test_late_task_replay_via_http_and_admin_erasure(runtime, monkeypatch):
    service, ctx = runtime
    keys = service.get_key_manager()
    keys.create_account(ctx.account_id, "admin")
    keys.register_user(ctx.account_id, ctx.user_id)
    monkeypatch.setattr(http, "_get_service", lambda: service)
    store = service._get_feedback_store()
    uri = f"ctx://{ctx.account_id}/agents/writer/memories/tools/export"
    store.save_manifest(ctx, dict(MANIFEST, items=[dict(ITEM, uri=uri)]))
    client = http.app.test_client()
    row = dict(event_id="evt", subject_type="task", subject_id="run1", run_id="run1",
               retrieval_id="r1", phase="first", verdict="success")
    def post(**overrides):
        return client.post("/api/v1/feedback", json={"sessionId": "s1", "userId": "alice",
                           "agentId": "writer", "assessment": row | overrides})
    response = post()
    assert response.status_code == 200, response.json
    assert post().json == response.json
    assert post(verdict="failure").status_code == 400
    drain(service, ctx)
    rows = store.utilities(ctx)
    assert len(rows) == 2 and all(r["successes"] == pytest.approx(.4) for r in rows)
    assert post(event_id="fix", verdict="failure", supersedes_id=response.json["assessment_id"]).status_code == 200
    drain(service, ctx)
    assert all(r["successes"] == 0 and r["failures"] > 0 for r in store.utilities(ctx))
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
        cur.execute("SELECT source_ref FROM feedback_assessments WHERE account_id=%s", (ctx.account_id,))
        refs = cur.fetchall()
    assert len(refs) == 1 and refs[0][0].startswith(result["uri"] + "#event-")
    assert not store.outcomes(ctx, result["uri"])
    for phase, verdict in (("first", "failure"), ("final", "success")):
        service.submit_feedback({"_ctx": ctx, "assessment": dict(
            event_id=phase, phase=phase, verdict=verdict, subject_type="task",
            subject_id="export", run_id="export", source_ref=result["uri"],
        )})
    drain(service, ctx)
    assert store.outcomes(ctx, result["uri"]) == {"first": "failure", "final": "success"}
    assert not store.utilities(ctx)  # No recorded delivery, even though the host reported success.
    store.revoke_source(ctx, result["uri"])
    assert not store.outcomes(ctx, result["uri"])

def test_compose_to_frozen_unit_and_retraction(runtime):
    from benchmarks.trace_feedback.latency import workload

    service, ctx = runtime
    store = service._get_feedback_store()
    host, params, _, node, _ = workload(ctx.account_id, store)
    try:
        result = host.compose(params)
    finally:
        host.shutdown()
    ctx = params["_ctx"]
    retrieved = result["retrieval_id"]
    item = result["items"][0]["item_id"]
    manifest = store.get_manifest(ctx, retrieved)
    assert len(manifest["candidates"]) == 4 and manifest["candidates"][-1]["reason"] == "score_gap"
    assert [i["item_id"] for i in manifest["items"]] == [i["item_id"] for i in result["items"]]
    assert manifest["items"][0]["unit_revision"] == 7
    node.metadata["agent_memory"]["units"]["first"]["revision"] = 8
    row = dict(event_id="rating", subject_type="item", subject_id=item, item_id=item,
               retrieval_id=retrieved, verdict="useful")
    saved = service.submit_feedback({"_ctx": ctx, "assessment": row})
    drain(service, ctx)
    assert len(store.utilities(ctx)) == 2
    assert store.get_manifest(ctx, retrieved)["items"][0]["unit_revision"] == 7
    row.update(event_id="retract", supersedes_id=saved["assessment_id"], verdict="retracted")
    service.submit_feedback({"_ctx": ctx, "assessment": row})
    drain(service, ctx)
    assert store.utilities(ctx) == []
