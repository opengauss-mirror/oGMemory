"""Feedback replay and SQL persistence, including rollback at the Outbox boundary."""

import json
import os
from dataclasses import asdict, replace
from uuid import uuid4

import pytest

from core.errors import AccessDeniedError
from core.models import OutboxEvent, RequestContext

CTX = RequestContext("acme", "alice", "writer", "s1", "tr")
ITEM = dict(item_id="i1", uri="ctx://acme/agents/writer/memories/tools/export",
            unit_key="excel", unit_revision=1, node_created_at="2026-10-01T00:00:00Z",
            content_hash="v1", owner_space="agent:writer", category="tool",
            agent_memory_version=1, returned=True, exposure="delivered")
MANIFEST = dict(retrieval_id="r1", run_id="run1", items=[ITEM], candidates=[], task_signature="export",
                attempt_id="attempt-1", session_id="s1")
ASSESSMENT = dict(assessment_id="a1", subject_type="task", subject_id="run1", event_id="e1",
                  run_id="run1", phase="first", verdict="success", source_tier="verifier",
                  source_ref="ctx://acme/traces/s1/turns/t1", observed_at="2026-10-02T10:00:00Z")


def test_feedback_records_round_trip_with_scope_and_empty_results():
    from core.feedback import (
        Assessment,
        DeliveryItem,
        RetrievalManifest,
        UtilityRecord,
        feedback_scope,
    )

    for model, fields in [
        (RetrievalManifest, dict(MANIFEST, items=[], candidates=[{"reason": "budget"}])),
        (DeliveryItem, ITEM), (Assessment, ASSESSMENT),
        (UtilityRecord, dict(unit_id="u", task_signature="export", successes=1.0, failures=0.0,
                             distinct_users=1, sortable=False, input_watermark="w")),
    ]:
        record = model(**(dict(account_id="acme", owner_space="user:alice", agent_id="writer",
                               scope_id=feedback_scope(CTX)) | fields))
        assert record == model(**json.loads(json.dumps(asdict(record))))
    assert feedback_scope(CTX) != feedback_scope(replace(CTX, visible_owner_spaces=("user:alice",)))
    assert feedback_scope(CTX) == feedback_scope(replace(CTX, session_id="s2"))


def test_first_attempt_only_one_complete_visible_agent_unit_per_run():
    from core.feedback import contributions

    items = [ITEM, dict(ITEM, item_id="i2"), dict(ITEM, item_id="i3", unit_key="other", exposure="partial"),
             dict(ITEM, item_id="i4", unit_key="private", owner_space="user:alice"),
             dict(ITEM, item_id="i5", unit_key="unknown", node_created_at=""),
             dict(ITEM, item_id="i6", unit_key="summary", returned=False),
             dict(ITEM, item_id="i7", unit_key="fact", category="profile")]
    manifest = dict(MANIFEST, items=items)
    lower = dict(ASSESSMENT, assessment_id="a2", verdict="failure", source_tier="judge")
    samples = contributions(CTX, [manifest], [lower, ASSESSMENT])
    assert len(samples) == 1
    assert samples[0]["assessment_id"] == "a1"
    assert samples[0]["reward"] == 1
    assert samples[0]["weight"] == 0.5
    for change in [dict(attempt_id="2"), dict(task_signature=""), dict(run_id="other")]:
        assert not contributions(CTX, [manifest | change], [ASSESSMENT])
    assert not contributions(CTX, [manifest], [dict(ASSESSMENT, phase="final")])
    assert not contributions(CTX, [manifest], [ASSESSMENT, dict(
        ASSESSMENT, assessment_id="a3", verdict="retracted", supersedes_id="a1")])


def test_explicit_item_and_step_feedback_do_not_spread_to_other_units():
    from core.feedback import contributions

    manifest = dict(MANIFEST, items=[ITEM, dict(ITEM, unit_key="other", item_id="i2")])
    for kind in ("step", "item"):
        event = dict(ASSESSMENT, subject_type=kind, phase="", verdict="failure",
                     retrieval_id="r1", item_id="i1")
        assert len(contributions(CTX, [manifest], [event])) == 1
        assert not contributions(CTX, [manifest], [dict(event, item_id="")])
        assert not contributions(CTX, [manifest], [dict(event, retrieval_id="r2")])


def test_replay_decay_user_threshold_and_generation_inheritance():
    from core.feedback import contributions, project

    samples = []
    for i in range(5):
        ctx = replace(CTX, user_id=f"u{i}")
        samples += contributions(ctx, [MANIFEST], [dict(ASSESSMENT, assessment_id=f"a{i}")])
    later = dict(MANIFEST, run_id="next", items=[dict(ITEM, exposure="confirmed")])
    samples += contributions(ctx, [later], [dict(
        ASSESSMENT, assessment_id="late", run_id="next", verdict="failure",
        observed_at="2026-10-03T10:00:00Z")])
    rows = project(samples)
    assert rows == project(list(reversed(samples)))
    agent, = [r for r in rows if r["owner_space"] == "agent:writer"]
    assert agent["successes"] == pytest.approx(2.5 * 0.99)
    assert agent["failures"] == 1
    assert agent["distinct_users"] == 5 and agent["sortable"]
    assert "user:" not in json.dumps(agent)
    assert agent["input_watermark"] and agent["algorithm_version"]
    assert not next(r for r in project(samples[1:]) if r["owner_space"] == "agent:writer")["sortable"]
    successor = dict(ITEM, content_hash="v2", previous_content_hash="v1", unit_revision=3)
    changed = dict(later, run_id="third", items=[successor])
    new = contributions(ctx, [changed], [dict(ASSESSMENT, assessment_id="new", run_id="third")])
    inherited, = [r for r in project(samples + new)
                  if r["owner_space"] == "agent:writer" and r["unit_id"] == new[0]["unit_id"]]
    assert inherited["inherited_weight"] == 2
    changed["items"] = [dict(successor, node_created_at="2026-11-01T00:00:00Z")]
    fresh = contributions(ctx, [changed], [dict(ASSESSMENT, assessment_id="fresh", run_id="third")])
    assert all(not r["inherited_weight"] for r in project(samples + fresh))


@pytest.fixture
def db():
    from fs.sql_adapter.feedback_store import SQLFeedbackStore
    from fs.sql_adapter.pool import SharedConnectionPool

    dsn = os.environ.get("OGMEM_TEST_SQL_DSN")
    if not dsn:
        pytest.skip("set OGMEM_TEST_SQL_DSN to a disposable SQL database")
    pool = SharedConnectionPool(dsn, dialect="auto")
    try:
        yield SQLFeedbackStore(pool), replace(CTX, account_id="feedback-" + uuid4().hex)
    finally:
        pool.close_all()


def test_sql_scope_idempotency_outbox_and_correction(db):
    store, ctx = db
    manifest = dict(MANIFEST, items=[dict(ITEM, uri=f"ctx://{ctx.account_id}/agents/writer/memories/tools/export")])
    store.save_manifest(ctx, manifest)
    from core.feedback import DeliveryItem, RetrievalManifest

    stored = RetrievalManifest(**store.get_manifest(ctx, "r1"))
    delivered = DeliveryItem(**stored.items[0])
    assert (delivered.account_id, delivered.owner_space, delivered.scope_id, delivered.unit_revision) == (
        ctx.account_id, "agent:writer", stored.scope_id, 1)
    for other in [replace(ctx, account_id="other"), replace(ctx, agent_id="other"),
                  replace(ctx, user_id="other"), replace(ctx, visible_owner_spaces=("user:alice",))]:
        with pytest.raises(AccessDeniedError):
            store.get_manifest(other, "r1")
    event = OutboxEvent(str(uuid4()), "REBUILD_FEEDBACK", f"ctx://{ctx.account_id}/feedback", {}, "PENDING")
    record = dict(ASSESSMENT, source_ref=f"ctx://{ctx.account_id}/traces/s1/turns/t1")
    saved = store.save_assessment(ctx, record, event=event)
    assert store.save_assessment(ctx, record, event=event) == saved
    with pytest.raises(ValueError):
        store.save_assessment(ctx, dict(record, verdict="failure"))
    assert store.outcomes(ctx, record["source_ref"]) == {"first": "success"}
    before = store.rebuild(ctx)
    assert len(before) == 2
    assert before == store.rebuild(ctx) == store.utilities(ctx)
    with pytest.raises(Exception) as exc:
        store.save_assessment(ctx, dict(record, assessment_id="other", event_id="other",
                                        phase="final"), event=event)
    assert store.sql_driver.is_unique_violation(exc.value)
    assert store.outcomes(ctx, record["source_ref"]) == {"first": "success"}
    correction = dict(record, assessment_id="a2", event_id="e2", supersedes_id="a1", verdict="failure")
    store.save_assessment(ctx, correction)
    assert all(r["failures"] > 0 for r in store.rebuild(ctx))
    with pytest.raises(ValueError):
        store.save_assessment(ctx, dict(correction, assessment_id="a3", event_id="e3"))
    store.revoke_source(ctx, record["source_ref"])
    assert store.utilities(ctx) == [] and store.rebuild(ctx) == []


def test_sql_user_erasure_retracts_cross_user_totals(db):
    store, ctx = db
    other = replace(ctx, user_id="bob")
    for i, user in enumerate([ctx, other]):
        manifest = dict(MANIFEST, retrieval_id=f"r{i}", items=[
            dict(ITEM, uri=f"ctx://{ctx.account_id}/agents/writer/memories/tools/export")])
        store.save_manifest(user, manifest)
        store.save_assessment(user, dict(ASSESSMENT, assessment_id=f"a{i}", source_ref=""))
        store.rebuild(user)
    assert max(r["distinct_users"] for r in store.utilities(other)) == 2
    store.delete_user(ctx)
    assert max(r["distinct_users"] for r in store.utilities(other)) == 1
    assert all(r["owner_space"] != ctx.user_space_name() for r in store.utilities(ctx))
    store.delete_session(other, "s1")
    assert store.utilities(other) == []


def test_late_manifest_enqueues_rebuild_only_for_waiting_assessment(db):
    store, ctx = db
    event = OutboxEvent(str(uuid4()), "REBUILD_UTILITY", f"ctx://{ctx.account_id}/feedback", {}, "PENDING")
    store.save_manifest(ctx, dict(MANIFEST, run_id="unrelated", items=[]), event=event)
    store.save_assessment(ctx, dict(ASSESSMENT, source_ref=""))
    store.save_manifest(ctx, dict(MANIFEST, retrieval_id="r2", items=[
        dict(ITEM, uri=f"ctx://{ctx.account_id}/agents/writer/memories/tools/export")]), event=event)
    with store._connection_transaction(write=False) as conn, conn.cursor() as cur:
        store.bind_tenant(conn, ctx.account_id)
        cur.execute("SELECT event_type FROM outbox_events WHERE account_id=%s AND event_id=%s",
                    (ctx.account_id, event.event_id))
        assert list(cur.fetchall()) == [("REBUILD_UTILITY",)]
    assert len(store.rebuild(ctx)) == 2


def test_rebase_user_posterior_when_peer_revoked():
    from core.feedback import contributions, project, rebase_users

    own = contributions(CTX, [MANIFEST], [ASSESSMENT])
    peer = contributions(replace(CTX, user_id="bob"), [MANIFEST], [
        dict(ASSESSMENT, verdict="failure", assessment_id="bob1")])
    rows = project(own + peer)
    alice, = [row for row in rows if row["owner_space"] == CTX.user_space_name()]
    original, = [row for row in project(own) if row["owner_space"] == CTX.user_space_name()]
    assert alice["q"] != original["q"]
    agent, = [row for row in project(own) if row["owner_space"] == CTX.agent_space_name()]
    rebase_users([agent, alice])
    assert alice["q"] == original["q"]


def test_nested_observations_bind_account_and_normalize_uri_owner():
    from fs.sql_adapter.feedback_store import scoped_observation

    item = scoped_observation(CTX, dict(uri=ITEM["uri"], rank=1))
    assert item["account_id"] == CTX.account_id and item["owner_space"] == "agent:writer"
    for patch in [dict(uri="ctx://foreign/agents/writer/memories/tools/export"),
                  dict(owner_space="user:alice"), dict(account_id="other")]:
        with pytest.raises(AccessDeniedError):
            scoped_observation(CTX, item | patch)


def test_sql_revoke_child_never_revives_parent(db):
    store, ctx = db
    trace = f"ctx://{ctx.account_id}/traces/s1/turns/t1"
    record = dict(ASSESSMENT, source_ref=trace)
    store.save_assessment(ctx, record)
    store.save_assessment(ctx, dict(record, assessment_id="a2", event_id="e2", supersedes_id="a1",
                                    verdict="failure", source_ref=trace + "-later"))
    store.revoke_source(ctx, trace + "-later")
    assert not store.outcomes(ctx, trace)
    assert not store.outcomes(ctx, trace + "-later")


def test_sql_revoked_source_and_erased_session_deny_queued_tool_replay(db):
    from server.feedback import feedback_event

    store, ctx = db
    trace = f"ctx://{ctx.account_id}/traces/s1/turns/t1"
    event = feedback_event(ctx, "ASSESS_TRACE", trace)
    record = dict(ASSESSMENT, source_tier="tool", source_ref=trace + "#event-2",
                  subject_type="step", subject_id="s", phase="", verdict="failure")
    store.save_assessment(ctx, dict(ASSESSMENT, source_ref="", assessment_id="unrelated"), event=event)
    assert store.save_assessment(ctx, record, origin_event_id=event.event_id)
    store.revoke_source(ctx, trace)
    assert not store.save_assessment(ctx, record, origin_event_id=event.event_id)
    assert not store.save_assessment(ctx, record)
    with store._cursor(ctx, write=False) as cur:
        cur.execute("SELECT event_id FROM outbox_events WHERE account_id=%s", (ctx.account_id,))
        assert not cur.fetchall()
    store.delete_session(ctx, ctx.session_id)
    assert not store.save_assessment(ctx, record, origin_event_id=event.event_id)


def test_sql_concurrent_replay_enqueues_once_and_user_erasure_cleans_outbox(db):
    from concurrent.futures import ThreadPoolExecutor

    from server.feedback import feedback_event

    store, ctx = db
    event = feedback_event(ctx, "REBUILD_UTILITY", "a1")
    record = dict(ASSESSMENT, source_ref="")
    with ThreadPoolExecutor(max_workers=4) as pool:
        submitted = [pool.submit(store.save_assessment, ctx, record, event=event) for _ in range(10)]
        assert len({f.result()["received_at"] for f in submitted}) == 1
    other = replace(ctx, user_id="bob")
    second = feedback_event(other, "REBUILD_UTILITY", "a2")
    store.save_assessment(other, record, event=second)
    store.delete_user(ctx)
    with store._cursor(other, write=False) as cur:
        cur.execute("SELECT event_id FROM outbox_events WHERE account_id=%s", (ctx.account_id,))
        assert [r[0] for r in cur.fetchall()] == [second.event_id]


def test_sql_rejects_foreign_retrieval_at_insert_even_if_scope_changed_after_validation(db):
    store, ctx = db
    store.save_manifest(ctx, dict(MANIFEST, items=[]))
    assessed = dict(ASSESSMENT, retrieval_id="r1", source_ref="")
    with pytest.raises(AccessDeniedError):
        store.save_assessment(replace(ctx, user_id="bob"), assessed)
    with pytest.raises(AccessDeniedError):
        store.save_assessment(ctx, dict(assessed, run_id="unrelated"))


def test_sql_suppress_agent_utility_after_visibility_loss(db):
    store, ctx = db
    store.save_manifest(ctx, dict(MANIFEST, items=[
        dict(ITEM, uri=f"ctx://{ctx.account_id}/agents/writer/memories/tools/export")]))
    store.save_assessment(ctx, dict(ASSESSMENT, source_ref=""))
    assert len(store.rebuild(ctx)) == 2
    revoked = replace(ctx, visible_owner_spaces=("user:alice",))
    assert not store.utilities(revoked)


def test_sql_rejects_item_that_was_rendered_but_not_returned(db):
    store, ctx = db
    item = dict(ITEM, uri=f"ctx://{ctx.account_id}/agents/writer/memories/tools/export",
                rendered=True, returned=False)
    store.save_manifest(ctx, dict(MANIFEST, items=[item]))
    with pytest.raises(AccessDeniedError):
        store.save_assessment(ctx, dict(ASSESSMENT, source_ref="", subject_type="item",
                                        retrieval_id="r1", item_id="i1", subject_id="i1", phase=""))


def test_sql_disabled_observation_can_still_erase_session(db):
    from fs.sql_adapter.feedback_store import SQLFeedbackStore

    store, ctx = db
    store.save_manifest(ctx, dict(MANIFEST, items=[]))
    cleanup = SQLFeedbackStore(store._shared_pool, ensure=False)
    cleanup.delete_session(ctx, ctx.session_id)
    with pytest.raises(AccessDeniedError):
        store.get_manifest(ctx, "r1")


def test_erasing_a_correction_session_does_not_restore_an_older_outcome(db):
    store, ctx = db
    trace = f"ctx://{ctx.account_id}/traces/s1/turns/first"
    parent = dict(ASSESSMENT, source_ref=trace)
    store.save_assessment(ctx, parent)
    later = replace(ctx, session_id="s2")
    store.save_assessment(later, dict(parent, source_ref="", assessment_id="a2", event_id="e2",
                                    verdict="retracted", supersedes_id="a1"))
    assert not store.outcomes(ctx, trace)
    store.delete_session(later, later.session_id)
    assert not store.outcomes(ctx, trace)

def test_late_results_use_event_time_across_timezones():
    from core.feedback import contributions

    earlier = dict(ASSESSMENT, observed_at="2026-10-02T10:00:00+08:00")
    later = dict(ASSESSMENT, assessment_id="later", observed_at="2026-10-02T03:00:00Z",
                 verdict="failure")
    for order in ([earlier, later], [later, earlier]):
        chosen, = contributions(CTX, [MANIFEST], order)
        assert chosen["assessment_id"] == "later" and chosen["reward"] == 0
