"""Feedback transactions, projection and erasure on a disposable database."""

import json
import os
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.errors import AccessDeniedError
from core.models import OutboxEvent
from fs.sql_adapter.feedback_store import SQLFeedbackStore
from tests.feedback_samples import (
    ASSESSMENT,
    AT,
    CALL,
    CHAIN,
    CTX,
    LATER,
    MANIFEST,
    RECEIPT,
    RESULT,
    RUN,
    manifest,
    prepare,
    register,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def db():
    from fs.sql_adapter.pool import SharedConnectionPool

    dsn = os.environ.get("OGMEM_TEST_SQL_DSN")
    if not dsn:
        pytest.skip("set OGMEM_TEST_SQL_DSN to a disposable SQL database")
    pool = SharedConnectionPool(dsn, dialect="auto")
    try:
        store = SQLFeedbackStore(pool, cfg=SimpleNamespace(role_control_enabled=False))
        yield store, replace(CTX, account_id="feedback-" + uuid4().hex)
    finally:
        pool.close_all()


@pytest.mark.parametrize("operation", ["session", "source"])
def test_sql_revoke_child_never_revives_parent(db, operation):
    store, ctx = db
    trace = f"ctx://{ctx.account_id}/traces/s1/turns/t1"
    parent = dict(ASSESSMENT, source_ref=trace)
    store.save_assessment(ctx, parent)
    child = dict(parent, assessment_id="a2", event_id="e2", supersedes_id="a1")
    if operation == "session":
        later = replace(ctx, session_id="s2")
        store.save_assessment(later, dict(child, verdict="retracted", source_ref=""))
        assert not store.outcomes(ctx, trace)
        store.delete_session(later, later.session_id)
    else:
        store.save_assessment(ctx, dict(child, verdict="failure", source_ref=trace + "-later"))
        store.revoke_source(ctx, trace + "-later")
        assert not store.outcomes(ctx, trace + "-later")
    assert not store.outcomes(ctx, trace)


def test_sql_revoked_source_and_erased_session_deny_queued_tool_replay(db, monkeypatch):
    from fs.sql_adapter.feedback_store import feedback_event

    store, ctx = db
    trace = f"ctx://{ctx.account_id}/traces/s1/turns/t1"
    event = feedback_event(ctx, "ASSESS_TRACE", trace)
    record = dict(
        ASSESSMENT,
        source_tier="tool",
        source_ref=trace + "#event-2",
        subject_type="step",
        subject_id="s",
        run_id="",
        phase="",
        verdict="failure",
    )
    store.save_assessment(
        ctx, dict(ASSESSMENT, source_ref="", assessment_id="unrelated"), event=event
    )
    with monkeypatch.context() as patch:
        patch.setattr(store, "_records", lambda *a, **kw: pytest.fail("scanned run history"))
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

    from fs.sql_adapter.feedback_store import feedback_event

    store, ctx = db
    event = feedback_event(ctx, "REBUILD_UTILITY", "a1")
    record = dict(ASSESSMENT, source_ref="")
    with ThreadPoolExecutor(max_workers=4) as pool:
        submitted = [
            pool.submit(store.save_assessment, ctx, record, event=event) for _ in range(10)
        ]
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
    store.save_manifest(ctx, manifest(ctx))
    store.save_assessment(ctx, dict(ASSESSMENT, source_ref=""))
    assert not store.rebuild(ctx)  # No independently registered first attempt or receipt.
    revoked = replace(ctx, visible_owner_spaces=("user:alice",))
    assert not store.utilities(revoked)


def test_sql_rejects_item_that_was_rendered_but_not_returned(db):
    store, ctx = db
    delivery = manifest(ctx)
    delivery["items"][0]["returned"] = False
    store.save_manifest(ctx, delivery)
    item = dict(ASSESSMENT, source_ref="", subject_type="item", phase="", subject_id="i1")
    with pytest.raises(AccessDeniedError):
        store.save_assessment(ctx, dict(item, retrieval_id="r1", item_id="i1"))


def test_sql_disabled_observation_can_still_erase_session(db):
    store, ctx = db
    cleanup = SQLFeedbackStore(store._shared_pool, ensure=False, cfg=store._cfg)
    cleanup.delete_session(ctx, ctx.session_id)
    cleanup.delete_user(ctx)
    assert store.watermark(ctx) == 0
    store.save_manifest(ctx, dict(MANIFEST, items=[]))
    cleanup.delete_session(ctx, ctx.session_id)
    with pytest.raises(AccessDeniedError):
        store.get_manifest(ctx, "r1")


def outbox_ids(store, ctx):
    with store._cursor(ctx, write=False) as cur:
        cur.execute(
            "SELECT event_id FROM outbox_events WHERE account_id=%s AND event_type='REBUILD_UTILITY'",
            (ctx.account_id,),
        )
        return {r[0] for r in cur.fetchall()}


@pytest.mark.parametrize("last", ["assessment", "receipt", "binding"])
def test_sql_both_inputs_and_late_binding_rebuild_once_at_the_event_time(db, last):
    store, ctx = db
    register(store, ctx)
    store.save_manifest(ctx, manifest(ctx))
    save = {
        "binding": lambda: store.save_binding(ctx, CHAIN),
        "assessment": lambda: store.save_assessment(ctx, RESULT),
        "receipt": lambda: store.save_receipt(ctx, RECEIPT, client_id="host"),
    }
    for name, action in save.items():
        if name != last:
            action()
    assert not store.rebuild(ctx, as_of=LATER)
    ids = outbox_ids(store, ctx)
    assert len(ids) >= 2
    saved = save[last]()
    assert save[last]() == saved
    assert len(outbox_ids(store, ctx) - ids) == 1
    with pytest.raises(ValueError):
        store.save_assessment(ctx, dict(RESULT, verdict="failure"))
    with pytest.raises(ValueError):
        store.save_receipt(ctx, dict(RECEIPT, exposure="partial"), client_id="host")
    (row,) = store.rebuild(ctx, as_of=LATER, gamma=0.5)
    assert row["successes"] == 0.25 and row["failures"] == 0
    assert store.utilities(ctx, as_of=LATER, gamma=0.5) == [row]
    assert store.rebuild(ctx, as_of=LATER, gamma=0.5) == [row]
    assert not store.utilities(replace(ctx, visible_owner_spaces=("user:alice",)), as_of=LATER)
    for other in [
        replace(ctx, account_id="other"),
        replace(ctx, user_id="bob"),
        replace(ctx, agent_id="other"),
    ]:
        with pytest.raises(AccessDeniedError):
            store.get_manifest(other, "r1")


def revision(event_id, parent, exposure="not_injected"):
    return dict(
        {k: v for k, v in RECEIPT.items() if k not in ("ranges", "fragment_hash")},
        event_id=event_id,
        supersedes_id=parent,
        exposure=exposure,
    )


def confirm_two(store, ctx, **changes):
    register(store, ctx)
    m = manifest(ctx)
    first = m["items"][0]
    second = dict(first, item_id="i2", **changes)
    store.save_manifest(ctx, dict(m, items=[first, second]))
    store.save_binding(ctx, dict(CHAIN, calls=[dict(CALL, items=[["r1", "i1"], ["r1", "i2"]])]))
    for receipt in [RECEIPT, dict(RECEIPT, item_id="i2", event_id="e2")]:
        store.save_receipt(ctx, receipt, client_id="host")
    store.save_assessment(ctx, RESULT)
    return first


def test_sql_correction_invalidates_current_preserves_frozen_watermark_and_retracts_one_group(db):
    store, ctx = db
    confirm_two(store, ctx, unit_key="pdf")
    before = store.rebuild(ctx, as_of=LATER, gamma=0.5)
    assert len(before) == 2
    water = before[0]["input_watermark"]
    store.save_receipt(ctx, revision("stop", "receipt"), client_id="host")
    assert not store.utilities(ctx, as_of=LATER)
    assert len(store.rebuild(ctx, as_of=LATER)) == 1
    store.save_assessment(
        ctx,
        dict(
            RESULT,
            assessment_id="rev",
            event_id="rev",
            supersedes_id="a1",
            verdict="failure",
            observed_at=LATER,
        ),
    )
    (other,) = store.rebuild(ctx, as_of=LATER, gamma=0.5)
    assert (other["successes"], other["failures"]) == (0, 0.25)
    store.save_receipt(
        ctx, dict(RECEIPT, event_id="restore", supersedes_id="stop"), client_id="host"
    )
    rows = store.rebuild(ctx, as_of=LATER, gamma=0.5)
    assert len(rows) == 2 and all(x["failures"] == 0.25 for x in rows)
    assert store.utilities(ctx, as_of=LATER, watermark=water, gamma=0.5) == before
    store.revoke_source(ctx, RESULT["source_ref"])
    assert not store.utilities(ctx, as_of=LATER)
    assert not store.utilities(ctx, as_of=LATER, watermark=water)
    assert not store.rebuild(ctx, as_of=LATER)


def test_sql_receipts_are_scoped_and_revisions_are_linear_even_out_of_order(db):
    store, ctx = db
    prepare(store, ctx)
    store.save_assessment(ctx, RESULT)
    for user, client in [(replace(ctx, user_id="bob"), "host"), (ctx, "forged")]:
        with pytest.raises(AccessDeniedError):
            store.save_receipt(user, RECEIPT, client_id=client)
    for change in [
        dict(model_call_id="other"),
        dict(attempt_id="other"),
        dict(item_id="other"),
        dict(receipt_channel="audit"),
        dict(run_id="other"),
        dict(retrieval_id="other"),
    ]:
        with pytest.raises((ValueError, AccessDeniedError)):
            store.save_receipt(ctx, RECEIPT | change, client_id="host")
    store.save_receipt(ctx, revision("child", "receipt"), client_id="host")
    store.save_receipt(ctx, RECEIPT, client_id="host")
    assert not store.rebuild(ctx, as_of=LATER)
    with pytest.raises(ValueError):
        store.save_receipt(ctx, revision("sibling", "receipt"), client_id="host")
    with pytest.raises(ValueError):
        store.save_receipt(
            ctx, dict(RECEIPT, event_id="cycle", supersedes_id="cycle"), client_id="host"
        )
    store.save_receipt(ctx, dict(RECEIPT, event_id="yes", supersedes_id="child"), client_id="host")
    store.save_receipt(ctx, revision("late", "", exposure="unknown"), client_id="host")
    assert store.rebuild(ctx, as_of=LATER)[0]["successes"] > 0


def test_sql_concurrent_receipt_revision_admits_only_one_child(db):
    from concurrent.futures import ThreadPoolExecutor

    store, ctx = db
    prepare(store, ctx)
    store.save_receipt(ctx, RECEIPT, client_id="host")

    def submit(i):
        try:
            store.save_receipt(ctx, revision(f"r{i}", "receipt"), client_id="host")
            return 1
        except ValueError:
            return 0

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(submit, range(8))) == 1


def test_sql_erasure_drops_below_peer_threshold_and_removes_private_history(db):
    store, ctx = db
    users = [ctx] + [replace(ctx, user_id=f"peer{i}") for i in range(5)]
    for user in users:
        prepare(store, user)
        store.save_receipt(user, RECEIPT, client_id="host")
        store.save_assessment(user, RESULT)
        store.rebuild(user, as_of=AT)
    (row,) = store.utilities(ctx, as_of=AT)
    assert row["distinct_users"] == 5 and row["parent_q"] == pytest.approx(6 / 7)
    store.delete_user(users[-1])
    (later,) = store.utilities(ctx, as_of=AT)
    assert later["prior_source"] == "fixed" and later["distinct_users"] == 0
    store.delete_session(ctx, ctx.session_id)
    assert not store.utilities(ctx, as_of=AT)
    with pytest.raises(AccessDeniedError):
        store.get_manifest(ctx, "r1")


def test_sql_denied_and_revoked_inputs_leave_no_linkable_candidate_or_projection(db):
    store, ctx = db
    register(store, ctx)
    m = manifest(ctx)
    denied = dict(
        uri=f"ctx://{ctx.account_id}/users/other/x", reason="access_denied", snapshot_ref="secret"
    )
    store.save_manifest(ctx, dict(m, candidates=[denied], replay={"batch": [denied["uri"]]}))
    result = store.get_manifest(ctx, "r1")
    assert result["denied_count"] == 1 and not result["candidates"]
    assert "secret" not in json.dumps(result) and "other/x" not in json.dumps(result)
    store.save_binding(ctx, CHAIN)
    store.save_receipt(ctx, RECEIPT, client_id="host")
    store.save_assessment(ctx, RESULT)
    assert store.rebuild(ctx, as_of=LATER)
    store.revoke_source(ctx, m["items"][0]["uri"])
    assert not store.rebuild(ctx, as_of=LATER)
    with pytest.raises(AccessDeniedError):
        store.get_manifest(ctx, "r1")


def test_sql_outbox_atomicity_and_registration_cannot_be_backdated(db):
    store, ctx = db
    store.save_manifest(ctx, manifest(ctx))
    with pytest.raises(ValueError):
        register(store, ctx)
    event = OutboxEvent(
        str(uuid4()), "REBUILD_UTILITY", f"ctx://{ctx.account_id}/feedback", {}, "PENDING"
    )
    store.save_assessment(ctx, RESULT, event=event)
    with pytest.raises(Exception) as error:
        store.save_assessment(
            ctx, dict(RESULT, event_id="new", assessment_id="new", phase="final"), event=event
        )
    assert store.sql_driver.is_unique_violation(error.value)
    assert store.outcomes(ctx, RESULT["source_ref"]) == {"first": "unknown"}


def test_sql_earlier_decision_predecessor_and_independent_visibility(db):
    store, ctx = db
    register(store, ctx)
    store.save_manifest(ctx, manifest(ctx))
    later = manifest(ctx, retrieval_id="r2", completed_seq=6)
    store.save_manifest(ctx, later)
    # The last response arrives after the decision request but before dispatch.
    store.save_manifest(ctx, manifest(ctx, retrieval_id="late", completed_seq=9))
    decision = dict(
        CALL,
        model_call_id="next",
        sequence=2,
        previous_call_id="call",
        reserved_seq=7,
        submitted_seq=8,
        items=[["r1", "i1"], ["r2", "i1"]],
    )
    store.save_binding(
        ctx,
        dict(
            CHAIN, calls=[CALL, decision], decision_call_id="next", dispatch_seq=10, target_seq=11
        ),
    )
    store.save_receipt(ctx, revision("no", ""), client_id="host")
    (group,) = store.exposures(ctx, "run1")
    assert len(group["call_items"]) == 3 and group["shadow_exposure"] == 0.5
    store.save_assessment(ctx, RESULT)
    assert not store.rebuild(ctx, as_of=AT)
    store.save_receipt(
        ctx,
        dict(RECEIPT, event_id="later", retrieval_id="r2", model_call_id="next"),
        client_id="host",
    )
    assert store.rebuild(ctx, as_of=AT)[0]["successes"] == 1
    assert store.exposures(ctx, "run1")[0]["confirmed_item"] == ["r2", "i1"]


def test_sql_strict_context_does_not_delegate_to_another_user_or_agent(db):
    from core.tenant_scope import DBTenantScope, tenant_scope

    store, ctx = db
    for client in [ctx, replace(ctx, user_id="bob"), replace(ctx, agent_id="reader")]:
        with tenant_scope(DBTenantScope.from_context(client)):
            store.save_manifest(client, dict(MANIFEST, items=[]))
    with tenant_scope(DBTenantScope.from_context(ctx)):
        assert store.get_manifest(ctx, "r1")["owner_space"] == ctx.user_space_name()
        for other in (replace(ctx, user_id="bob"), replace(ctx, agent_id="reader")):
            with pytest.raises(AccessDeniedError):
                store.get_manifest(other, "r1")
    for op in (store.outcomes, store.revoke_source):
        with pytest.raises(AccessDeniedError):
            op(ctx, "ctx://foreign/traces/s1/turns/t1")
    foreign = replace(ctx, account_id="foreign")
    for mode in ("strict", "tenant_admin", "system_worker"):
        with tenant_scope(replace(DBTenantScope.from_context(ctx), scope_mode=mode)):
            with pytest.raises(AccessDeniedError):
                store.utilities(foreign)
            with pytest.raises(AccessDeniedError):
                register(store, foreign)
    narrow = replace(ctx, visible_owner_spaces=(ctx.user_space_name(),))
    with tenant_scope(DBTenantScope.from_context(narrow)):
        assert store.utilities(narrow) == []
        with pytest.raises(AccessDeniedError):
            store.get_manifest(ctx, "r1")
        with pytest.raises(AccessDeniedError):
            store.utilities(ctx)


def test_sql_partial_fragments_do_not_retain_body_or_claim_full_exposure(db):
    store, ctx = db
    prepare(store, ctx)
    report = dict(
        RECEIPT,
        exposure="partial",
        ranges=[[1, 2]],
        fragment_hash="sha256:" + sha256("😀".encode()).hexdigest(),
    )
    with pytest.raises(ValueError):
        store.save_receipt(ctx, report, client_id="host", body="other")
    store.save_receipt(ctx, report, client_id="host", body="A😀中")
    store.save_assessment(ctx, RESULT)
    assert not store.rebuild(ctx, as_of=LATER)
    assert store.exposures(ctx, "run1")[0]["shadow_exposure"] == 0
    with store._cursor(ctx, write=False) as cur:
        cur.execute("SELECT payload FROM feedback_log WHERE account_id=%s", (ctx.account_id,))
        assert "😀" not in str(cur.fetchall())


def test_sql_reservation_can_be_completed_but_submission_is_frozen(db):
    store, ctx = db
    register(store, ctx)
    store.save_manifest(ctx, manifest(ctx))
    reserved = dict(CALL, items=[], submission_ref="", submitted_at="", submitted_seq=0)
    store.save_binding(ctx, dict(CHAIN, event_id="reserve", calls=[reserved], complete=False))
    store.save_binding(ctx, dict(CHAIN, supersedes_id="reserve"))
    store.save_receipt(ctx, RECEIPT, client_id="host")
    for change in (dict(submission_ref="new"), dict(items="invalid"), dict(items=[])):
        with pytest.raises(ValueError):
            store.save_binding(
                ctx, dict(CHAIN, event_id="bad", supersedes_id="bind", calls=[CALL | change])
            )
    with pytest.raises(ValueError):
        store.save_manifest(ctx, manifest(ctx, retrieval_id="negative", completed_seq=-1))


@pytest.mark.parametrize("child_first", [False, True])
def test_sql_cannot_attach_items_after_submission(db, child_first):
    store, ctx = db
    register(store, ctx)
    parent = dict(CHAIN, calls=[dict(CALL, items=[])])
    child = dict(CHAIN, event_id="revision", supersedes_id="bind")
    store.save_binding(ctx, child if child_first else parent)
    before = store.watermark(ctx)
    with pytest.raises(ValueError, match="submitted request"):
        store.save_binding(ctx, parent if child_first else child)
    assert store.watermark(ctx) == before


def test_sql_closed_first_attempt_survives_terminal_update(db):
    store, ctx = db
    prepare(store, ctx)
    store.save_receipt(ctx, RECEIPT, client_id="host")
    store.save_assessment(ctx, RESULT)
    before = store.rebuild(ctx, as_of=AT)
    assert before[0]["successes"] == 1
    child = dict(CHAIN, event_id="later", supersedes_id="bind")
    for change in (
        dict(dispatch_id="retry"),
        dict(target_receipt_id="other"),
        dict(complete=False),
        dict(dispatch_seq=7, target_seq=8),
        dict(decision_call_id="other"),
    ):
        with pytest.raises(ValueError, match="closed first attempt"):
            store.save_binding(ctx, child | change)
    assert store.watermark(ctx) == before[0]["input_watermark"]
    assert store.utilities(ctx, as_of=AT) == before
    store.save_binding(ctx, dict(child, terminal_ref="done", terminal_receipt_id="retry"))
    assert store.outcomes(ctx, "result") == {"first": "success"}
    assert store.rebuild(ctx, as_of=AT)[0]["successes"] == 1


def test_sql_pending_child_cannot_replace_closed_dispatch(db):
    store, ctx = db
    register(store, ctx)
    store.save_binding(ctx, dict(CHAIN, event_id="later", supersedes_id="bind", dispatch_id="other"))
    with pytest.raises(ValueError, match="closed first attempt"):
        store.save_binding(ctx, CHAIN)


@pytest.mark.parametrize("operation", ["session", "source"])
def test_sql_narrow_revocation_rebuilds_each_snapshot_from_remaining_evidence(db, operation):
    store, ctx = db
    register(store, ctx)
    store.save_manifest(ctx, manifest(ctx, delivery_ref="first"))
    store.save_manifest(ctx, manifest(ctx, retrieval_id="r2"))
    store.save_binding(ctx, dict(CHAIN, calls=[dict(CALL, items=[["r1", "i1"], ["r2", "i1"]])]))
    store.save_receipt(replace(ctx, session_id="s2"), RECEIPT, client_id="host")
    store.save_assessment(ctx, RESULT)
    early = store.watermark(ctx)
    label = dict(RESULT, assessment_id="l", event_id="l", verdict="useful", source_ref="label")
    store.save_assessment(ctx, label)
    store.save_receipt(ctx, dict(RECEIPT, retrieval_id="r2", event_id="copy"), client_id="host")
    assert store.rebuild(ctx, as_of=AT)[0]["successes"] == 1
    narrowed = replace(ctx, visible_owner_spaces=("user:alice",))
    store.revoke_source(narrowed, "label")
    assert store.utilities(ctx, as_of=AT)[0]["successes"] == 1
    before = outbox_ids(store, ctx)
    if operation == "session":
        store.delete_session(narrowed, "s2")
    else:
        store.revoke_source(narrowed, "first")
    assert store.exposures(ctx, "run1")[0]["confirmed_item"] == ["r2", "i1"]
    assert store.outcomes(ctx, "result") == {"first": "success"}
    (job,) = outbox_ids(store, ctx) - before
    with pytest.raises(AccessDeniedError):
        store.rebuild_from_event(narrowed, job)
    assert store.utilities(ctx, as_of=AT, watermark=early) == []
    recovered = store.utilities(ctx, as_of=AT)
    assert recovered[0]["successes"] == 1
    store.rebuild_from_event(ctx, job)
    assert store.utilities(ctx, as_of=AT, watermark=early) == []
    assert store.utilities(ctx, as_of=AT) == recovered
    store.revoke_source(narrowed, "result")
    assert store.utilities(ctx, as_of=AT) == []
    store.rebuild_from_event(ctx, job)
    assert store.utilities(replace(ctx, user_id="bob"), as_of=AT) is None
    assert store.rebuild(ctx, as_of=AT) == []
    with pytest.raises(AccessDeniedError):
        store.save_assessment(ctx, RESULT)


def test_sql_worker_rebuilds_before_publishing_shared_unit(db):
    from unittest.mock import patch

    from commit.sql_outbox_store import SQLOutboxStore
    from providers.unified_config import OgMemConfig
    from server.memory_service import MemoryService
    from server.sql_control_plane_store import SQLControlPlaneStore
    from server.tenant_admin import TenantAdminService

    store, base = db

    def contribute(user, run, signature):
        spaces = (f"user:{user}", base.agent_space_name(), "agent:reader")
        owner = replace(base, user_id=user, visible_owner_spaces=spaces)
        store.register_run(owner, dict(RUN, run_id=run, task_signature=signature))
        store.save_manifest(owner, manifest(owner, run_id=run, task_signature=signature))
        store.save_binding(owner, dict(CHAIN, run_id=run))
        store.save_receipt(
            replace(owner, session_id="receipt"), dict(RECEIPT, run_id=run), client_id="host"
        )
        store.save_assessment(owner, dict(RESULT, run_id=run, subject_id=run))
        store.rebuild(owner, as_of=AT)
        return owner

    ctx = contribute("alice", "first", "export")
    peer = contribute("bob", "second", "export")
    assert store.utilities(peer, as_of=AT, minimum=1)[0]["prior_source"] == "agent"
    before = outbox_ids(store, ctx)
    store.delete_session(replace(ctx, visible_owner_spaces=("user:alice",)), "receipt")
    (job,) = outbox_ids(store, ctx) - before
    assert store.utilities(peer, as_of=AT, minimum=1) is None
    (remaining,) = store.utilities(ctx, as_of=AT, minimum=1)
    assert remaining["successes"] == 0 and remaining["prior_source"] == "agent"
    current = remaining["input_watermark"]
    with patch("fs.sql_adapter.feedback_store._watermark", side_effect=(current, current + 1)):
        assert store.utilities(ctx, as_of=AT, minimum=1) is None

    config = OgMemConfig(
        provider="mock",
        vector_db_type="memory",
        storage_backend="sql",
        sql_connection_string=store._shared_pool.connection_string,
        sql_dialect=store._shared_pool.sql_dialect.name,
        role_control_enabled=True,
        agent_shared_mode="user",
        agent_shared_list=[ctx.agent_id, "reader"],
    )
    service = MemoryService(config, defer_start=True)
    service._sql_pool = store._shared_pool
    control = SQLControlPlaneStore(pool=service._sql_pool, initialize_schema=False)
    service._tenant_admin = TenantAdminService(None, control, None)
    store = SQLFeedbackStore(service._sql_pool, ensure=False, cfg=service._cfg)
    assert store.utilities(ctx, as_of=AT, minimum=1) == []
    worker = service._create_outbox_worker(None)
    outbox = SQLOutboxStore(pool=store._shared_pool)
    event = outbox.get_event(ctx.account_id, job)
    with store._cursor(ctx) as cur:
        cur.execute("INSERT INTO cp_accounts(account_id) VALUES (%s)", (ctx.account_id,))
        for user in (ctx.user_id, peer.user_id, "carol"):
            cur.execute(
                f"INSERT INTO cp_users(account_id,user_id,{control._col('key')}) VALUES (%s,%s,'test')",
                (ctx.account_id, user),
            )
    denied = worker.process_event(event)
    assert not denied.success and denied.error_message == "Feedback agent access denied"
    worker._config.base_delay_ms = 0
    stats = worker.run_once(outbox, [ctx.account_id], pending_events=[(event.uri, event)])
    assert stats["processed"] == 1 and outbox.get_event(ctx.account_id, job).retry_count == 0
    with patch.object(service, "_get_context_fs"), patch.object(
        service, "_get_outbox_store", return_value=outbox
    ):
        assert service._code_workspace_index_visible(ctx)
        assert outbox.get_event_status(event.uri, job) == "PENDING"
    assert store.utilities(peer, as_of=AT, minimum=1) is None
    with store._cursor(ctx) as cur:
        for agent in (ctx.agent_id, "reader", "new"):
            cur.execute(
                "INSERT INTO cp_agents(account_id,agent_id,owner_user_id) VALUES (%s,%s,%s)",
                (ctx.account_id, agent, ctx.user_id),
            )
    carol = contribute("carol", "third", "import")
    for viewer, expected in ((ctx, ["export", "import"]), (peer, ["import"])):
        rows = store.utilities(viewer, as_of=AT, minimum=1)
        assert sorted(r["task_signature"] for r in rows) == expected
        assert all(r["prior_source"] == "agent" for r in rows)
    with patch.object(service._cfg, "role_control_enabled", False):
        assert len(store.utilities(ctx, as_of=AT, minimum=1)) == 2
    with patch.object(service._cfg, "agent_shared_list", [ctx.agent_id]):
        assert store.utilities(ctx, as_of=AT, minimum=1) == []
    list_visible = service._tenant_admin.list_visible_agent_ids

    def set_owner(owner):
        path = control.agents_path(ctx.account_id)
        data = control.read_json(path, {})
        data["agents"][ctx.agent_id]["owner_user_id"] = owner
        control.write_json(path, data)

    def revoke_after_lookup(account, user, cfg):
        visible = list_visible(account, user, cfg)
        set_owner("")
        return visible

    with patch.object(service._cfg, "agent_shared_mode", "off"), patch.object(
        service._tenant_admin, "list_visible_agent_ids", revoke_after_lookup
    ):
        stale = worker.process_event(event)
    assert not stale.success and stale.error_message == "Feedback authorization changed"
    assert stale.deferred
    assert [r["task_signature"] for r in store.utilities(peer, as_of=AT, minimum=1)] == ["import"]
    set_owner(ctx.user_id)
    with patch.object(service._cfg, "agent_shared_mode", "off"):
        stats = worker.run_once(outbox, [ctx.account_id], pending_events=[(event.uri, event)])
    assert stats["succeeded"] == 1 and outbox.get_event_status(event.uri, job) == "DONE"
    rows = store.utilities(peer, as_of=AT, minimum=1)
    (row,) = [r for r in rows if r["task_signature"] == "export"]
    assert row["successes"] == 1 and row["prior_source"] == "fixed"
    set_owner("carol")
    with patch.object(service._cfg, "agent_shared_list", ["reader"]):
        assert store.utilities(peer, as_of=AT, minimum=1) == []
        assert store.utilities(carol, as_of=AT, minimum=1)[0]["task_signature"] == "import"


def test_sql_ready_zero_is_distinct_from_pending_and_states_do_not_mix(db):
    store, ctx = db
    register(store, ctx)
    store.save_manifest(ctx, manifest(ctx))
    assert store.utilities(ctx, as_of=AT) == []
    store.save_assessment(ctx, RESULT)
    assert store.utilities(ctx, as_of=AT) is None
    assert store.utilities(ctx, as_of=AT, learning_state="isolated") == []
    assert store.rebuild(ctx, as_of=AT) == []


@pytest.mark.parametrize(
    "patch,target",
    [
        (dict(complete=False), "target"),
        ({}, ""),
        ({}, "other"),
        (dict(terminal_receipt_id="retry"), "target"),
        (dict(terminal_ref="other"), "target"),
    ],
)
def test_sql_final_requires_closed_binding_and_matching_receipt(db, patch, target):
    store, ctx = db
    store.register_run(ctx, dict(RUN, deadline=LATER, terminal_ref="done"))
    store.save_binding(ctx, dict(CHAIN, terminal_ref="done") | patch)
    store.save_assessment(ctx, dict(RESULT, phase="final", target_receipt_id=target))
    assert store.outcomes(ctx, "result") == {"final": "unknown"}


@pytest.mark.parametrize(
    "terminal_ref,target,receipts,expected",
    [
        ("done", "terminal", ["target", "terminal"], "failure"),
        ("done", "target", ["target"], "unknown"),
        ("done", "terminal", ["target", "terminal", "retry"], "unknown"),
        ("", "terminal", ["target", "terminal"], "failure"),
    ],
)
def test_sql_terminal_rejection_does_not_require_first_request_mapping(
    db, terminal_ref, target, receipts, expected
):
    store, ctx = db
    store.register_run(ctx, dict(RUN, deadline=LATER, terminal_ref=terminal_ref))
    store.save_binding(ctx, dict(CHAIN, calls=[], terminal_ref="done", terminal_receipt_id="terminal"))
    rejection = dict(RESULT, source_tier="tool", verdict="failure", reason="target_rejected")
    store.save_assessment(ctx, rejection)
    store.save_assessment(
        ctx, dict(rejection, phase="final", target_receipt_id=target, assessment_id="f", event_id="f")
    )
    assert store.outcomes(ctx, "result")["final"] == "unknown"  # A retry may still be underway.
    end = dict(
        run_id=RUN["run_id"],
        client_id=RUN["client_id"],
        terminal_ref="done",
        ended_at=LATER,
        execution_complete=True,
        target_receipt_ids=receipts,
        last_result_ref="result",
    )
    if terminal_ref and expected == "failure":
        for invalid in (dict(execution_complete=False), dict(target_receipt_ids=[])):
            with pytest.raises(ValueError, match="Incomplete task end"):
                store.save_task_end(ctx, end | invalid)
    end = store.save_task_end(ctx, end)
    assert store.outcomes(ctx, "result") == {"first": "unknown", "final": expected}
    if expected == "failure":
        retry = dict(
            end,
            terminal_ref="later",
            last_result_ref="retry-result",
            target_receipt_ids=[*receipts, "retry"],
        )
        store.save_task_end(ctx, retry)
        assert store.outcomes(ctx, "result")["final"] == "unknown"
        if terminal_ref:
            store.revoke_source(ctx, "later")
            assert store.outcomes(ctx, "result")["final"] == "failure"
    store.revoke_source(ctx, "done")
    assert store.outcomes(ctx, "result") == {"first": "unknown", "final": "unknown"}


@pytest.mark.parametrize("retry_first", ["target", "other"])
@pytest.mark.parametrize("complete,first", [(False, "unknown"), (True, "failure")])
def test_sql_conflicting_first_results_and_final_success_are_distinct(
    db, complete, first, retry_first
):
    store, ctx = db
    store.register_run(ctx, dict(RUN, deadline=LATER))
    store.save_manifest(ctx, manifest(ctx))
    chain = dict(CHAIN, complete=complete, terminal_ref="done", terminal_receipt_id="retry")
    store.save_binding(ctx, chain)
    store.save_assessment(ctx, dict(RESULT, verdict="failure"))
    final = dict(RESULT, assessment_id="final", event_id="final", phase="final")
    store.save_assessment(ctx, dict(final, target_receipt_id="retry"))
    assert store.outcomes(ctx, "result") == {"first": first, "final": "success"}
    assert set(store.outcomes(ctx, "result", with_evidence=True)) == ({"first"} if complete else set())
    end = dict(
        run_id=RUN["run_id"], client_id=RUN["client_id"], ended_at=LATER, execution_complete=True
    )
    dispatch = dict(attempt_id="a2", model_call_id="c2", submission_ref="request2", submitted_seq=7,
                    tool_call_id="tool2", dispatch_id="d2", dispatch_seq=8, target_seq=9,
                    target_receipt_id="retry", business_attempt=2)
    for ref, result, receipts in (
        ("done", "result", ["target", "retry"]),
        ("later", "later-result", [retry_first, "retry", "again"]),
    ):
        store.save_task_end(
            ctx, dict(end, terminal_ref=ref, last_result_ref=result, target_receipt_ids=receipts,
                      terminal_dispatch=dispatch if ref == "done" else None)
        )
        proof = store.outcomes(ctx, "result", with_evidence=True)
        if ref == "done":
            assert proof["final"]["submission_ref"] == "request2" and proof["final"]["business_attempt"] == 2
        else:
            assert "final" not in proof
    assert store.outcomes(ctx, "result") == {"first": first, "final": "unknown"}
    store.revoke_source(ctx, "later")
    other = dict(RESULT, assessment_id="again", event_id="again", source_ref="other")
    store.save_assessment(ctx, other)
    assert store.outcomes(ctx, "result") == {"first": "unknown", "final": "success"}
    assert store.outcomes(ctx, "other") == {"first": "unknown"}
    store.save_receipt(ctx, RECEIPT, client_id="host")
    assert not store.rebuild(ctx, as_of=AT)


def test_sql_qualified_peer_projection_and_authorization_after_user_cleanup(db):
    from core.tenant_scope import DBTenantScope, tenant_scope

    store, ctx = db
    for client in (ctx, replace(ctx, agent_id="other"), replace(ctx, user_id="bob")):
        with tenant_scope(DBTenantScope.from_context(client)):
            register(store, client)
            store.save_manifest(client, manifest(client, items=[]))
            store.save_assessment(client, RESULT)
            store.rebuild(client, as_of=AT)
    with tenant_scope(DBTenantScope(ctx.account_id, scope_mode="tenant_admin")):
        store.delete_user(ctx)
    for client in (ctx, replace(ctx, agent_id="other")):
        with pytest.raises(AccessDeniedError):
            store.get_manifest(client, "r1")
    assert store.get_manifest(replace(ctx, user_id="bob"), "r1")["owner_space"] == "user:bob"


def test_sql_target_rejection_has_its_own_rule_and_dispatch(db):
    store, ctx = db
    register(store, ctx)
    store.save_binding(ctx, CHAIN)
    store.save_assessment(ctx, dict(RESULT, verdict="failure", source_tier="tool",
                                    reason="target_rejected", verifier_version=""))
    proof = store.outcomes(ctx, "result", with_evidence=True)["first"]
    assert proof["rule_version"] == "target_rejected-v1" and "verifier_version" not in proof
    assert proof["dispatch_id"] == CHAIN["dispatch_id"] and proof["verdict"] == "failure"


def test_sql_phase_without_a_verified_target_is_not_success(db):
    store, ctx = db
    for key, bad in (("blank", "   "), ("secret", "sk-123456789abc")):
        store.save_assessment(ctx, dict(RESULT, assessment_id=key, event_id=key,
                                        verifier_version=bad))
    store.save_assessment(ctx, RESULT)
    assert store.outcomes(ctx, "result") == {"first": "unknown"}
    store.register_run(ctx, dict(RUN, deadline=LATER))
    store.save_binding(ctx, dict(CHAIN, terminal_ref="done"))
    assert store.outcomes(ctx, "result") == {"first": "success"}
    for ref, patch in (("opinion", dict(source_tier="user")), ("label", dict(verdict="useful"))):
        row = dict(RESULT, source_ref=ref, **patch)
        for phase in ("first", "final"):
            key = ref + phase
            store.save_assessment(ctx, dict(row, assessment_id=key, event_id=key, phase=phase))
        assert store.outcomes(ctx, ref) == {"first": "unknown", "final": "unknown"}
    store.save_assessment(ctx, dict(RESULT, assessment_id="f", event_id="f", phase="final"))
    assert store.outcomes(ctx, "result") == {"first": "success", "final": "success"}
    proof = store.outcomes(ctx, "result", with_evidence=True)
    assert proof["first"]["assessment_id"] == RESULT["assessment_id"]
    assert proof["first"]["submission_ref"] == CALL["submission_ref"]
    assert proof["final"]["assessment_id"] == "f"
    store.revoke_source(ctx, "done")
    assert store.outcomes(ctx, "result") == {"first": "success", "final": "unknown"}


def test_sql_late_confirmed_replacement_does_not_change_frozen_history(db):
    store, ctx = db
    prepare(store, ctx)
    store.save_receipt(ctx, RECEIPT, client_id="host")
    store.save_assessment(ctx, RESULT)
    original = store.watermark(ctx)
    store.save_receipt(ctx, revision("undo", "receipt", "unknown"), client_id="host")
    assert not store.rebuild(ctx, as_of=LATER)
    assert store.utilities(ctx, watermark=original, as_of=AT)[0]["q"] == pytest.approx(3.5 / 6)
    assert store.exposures(ctx, "run1", watermark=original)[0]["shadow_exposure"] == 1
    assert store.exposures(ctx, "run1")[0]["shadow_exposure"] == 0.5


@pytest.mark.parametrize("narrow", [False, True])
def test_sql_source_erasure_drops_only_linked_generation_and_all_its_copies(db, narrow):
    store, ctx = db
    first = confirm_two(
        store, ctx, uri=f"ctx://{ctx.account_id}/agents/writer/memories/tools/other"
    )
    before = store.rebuild(ctx, as_of=AT)
    assert len(before) == 2
    item = dict(
        RESULT,
        subject_type="item",
        subject_id="i1",
        retrieval_id="r1",
        item_id="i1",
        verdict="useful",
    )
    store.save_assessment(ctx, dict(item, assessment_id="i", event_id="i", source_ref="opinion"))
    store.save_assessment(
        ctx, dict(item, assessment_id="j", event_id="j", source_ref="edit", supersedes_id="i")
    )
    store.revoke_source(ctx, "edit")
    assert store.outcomes(ctx, "result") == {"first": "success"}
    assert store.utilities(ctx, as_of=AT, watermark=before[0]["input_watermark"]) == before
    with store._cursor(ctx, write=False) as cur:
        rows = store._records(cur, ctx, "run1")
        assert [r["assessment_id"] for k, r in rows if k == "assessment"] == ["a1"]
    caller = replace(ctx, visible_owner_spaces=("user:alice",)) if narrow else ctx
    store.revoke_source(caller, first["uri"] + "/content.md")
    remaining = store.utilities(ctx, as_of=AT)
    assert len(remaining) == 1 and store.rebuild(ctx, as_of=AT) == remaining
    assert [r["item_id"] for r in store.get_manifest(ctx, "r1")["items"]] == ["i2"]
    with pytest.raises(AccessDeniedError):
        store.save_receipt(ctx, RECEIPT, client_id="host")


def test_sql_rejects_cross_scope_outbox_and_delivery_ids(db):
    from fs.sql_adapter.feedback_store import feedback_event

    store, ctx = db
    register(store, ctx)
    m = manifest(ctx)
    for patch in (dict(agent_id="other"), dict(scope_id="foreign")):
        with pytest.raises(AccessDeniedError):
            store.save_manifest(ctx, dict(m, items=[m["items"][0] | patch]))
    another = feedback_event(replace(ctx, user_id="bob"), "REBUILD_UTILITY", "key")
    with pytest.raises(AccessDeniedError):
        store.save_assessment(ctx, RESULT, event=another)
    assert not outbox_ids(store, ctx)


def test_sql_replay_in_new_session_and_late_manifest(db):
    store, ctx = db
    register(store, ctx)
    store.save_assessment(ctx, RESULT)
    ids = outbox_ids(store, ctx)
    store.save_manifest(ctx, manifest(ctx))
    assert len(outbox_ids(store, ctx) - ids) == 1
    store.save_binding(ctx, CHAIN)
    stored = store.save_receipt(ctx, RECEIPT, client_id="host")
    other = replace(ctx, session_id="s2")
    assert store.save_receipt(other, RECEIPT, client_id="host") == stored
    assert store.rebuild(other, as_of=AT)[0]["successes"] == 1


def test_sql_cross_scope_user_projection_does_not_leak_private_evidence(db):
    store, ctx = db
    prepare(store, ctx)
    store.save_assessment(ctx, RESULT)
    store.save_receipt(ctx, RECEIPT, client_id="host")
    store.rebuild(ctx, as_of=AT)
    with store._cursor(ctx, write=False) as cur:
        cur.execute(
            "SELECT payload FROM feedback_utility_history WHERE account_id=%s", (ctx.account_id,)
        )
        values = str(cur.fetchall())
        assert all(
            key not in values
            for key in ("alice", "result", "ctx://", "i1", "model_call_id", "source_ref")
        )


def test_sql_chain_missing_parent_must_not_cross_run(db):
    store, ctx = db
    prepare(store, ctx)
    store.save_receipt(ctx, revision("child", "future"), client_id="host")
    store.register_run(ctx, dict(RUN, run_id="other"))
    store.save_manifest(ctx, manifest(ctx, run_id="other", retrieval_id="r2"))
    with pytest.raises(ValueError):
        store.save_receipt(
            ctx,
            dict(RECEIPT, run_id="other", retrieval_id="r2", event_id="future"),
            client_id="host",
        )


def test_sql_client_local_receipt_ids_are_scoped_and_unrelated_revisions_rejected(db):
    store, ctx = db
    for i in (1, 2):
        host = f"producer-{i}"
        run = f"run{i}"
        retrieval = f"r{i}"
        store.register_run(ctx, dict(RUN, client_id=host, run_id=run))
        store.save_manifest(ctx, manifest(ctx, client_id=host, run_id=run, retrieval_id=retrieval))
        store.save_binding(
            ctx,
            dict(CHAIN, run_id=run, client_id=host, calls=[dict(CALL, items=[[retrieval, "i1"]])]),
        )
        store.save_receipt(ctx, dict(RECEIPT, run_id=run, retrieval_id=retrieval), client_id=host)
        assert store.exposures(ctx, run)[0]["confirmed_item"] == [retrieval, "i1"]


def test_sql_receipt_does_not_accept_wrong_client_on_exact_retry(db):
    store, ctx = db
    prepare(store, ctx)
    store.save_receipt(ctx, RECEIPT, client_id="host")
    with pytest.raises(AccessDeniedError):
        store.save_receipt(ctx, RECEIPT, client_id="other")


def test_sql_candidate_only_erasure_preserves_confirmed_delivery(db):
    store, ctx = db
    uri = f"ctx://{ctx.account_id}/users/alice/memories/unused"
    prepare(store, ctx, candidates=[dict(uri=uri)], replay={"via": uri})
    store.save_receipt(ctx, RECEIPT, client_id="host")
    store.save_assessment(ctx, RESULT)
    assert store.rebuild(ctx, as_of=AT)
    store.revoke_source(ctx, uri)
    saved = store.get_manifest(ctx, "r1")
    assert saved["partial"] and not saved["candidates"] and not saved["replay"]
    assert store.utilities(ctx, as_of=AT)[0]["successes"] == 1


def test_sql_revocation_blocks_indirect_replay_reference(db):
    store, ctx = db
    uri = f"ctx://{ctx.account_id}/users/alice/evidence/messages/a"
    register(store, ctx)
    store.save_manifest(ctx, manifest(ctx, replay={"graph": [{"via": uri}]}))
    store.revoke_source(ctx, uri)
    with pytest.raises(AccessDeniedError):
        store.get_manifest(ctx, "r1")
    with pytest.raises(AccessDeniedError):
        store.save_manifest(ctx, manifest(ctx, replay={"source": uri + "#old"}))


def test_sql_link_to_erased_source_is_not_reintroduced_via_previously_ignored_head(db):
    store, ctx = db
    prepare(store, ctx)
    store.save_receipt(ctx, RECEIPT, client_id="host")
    store.save_receipt(ctx, revision("ignored", ""), client_id="host")
    with pytest.raises(ValueError):
        store.save_receipt(ctx, revision("steal", "ignored"), client_id="host")


@pytest.mark.parametrize("operation", ["session", "source"])
def test_sql_unbound_recall_is_not_one_shared_run(db, operation):
    store, ctx = db
    other = replace(ctx, session_id="s2")
    first = manifest(ctx, run_id="", delivery_ref="source-a")
    second = manifest(other, run_id="", retrieval_id="r2", delivery_ref="source-b")
    store.save_manifest(ctx, first)
    store.save_manifest(other, second)
    item = dict(ASSESSMENT, subject_type="item", subject_id="i1", run_id="", retrieval_id="r1",
                item_id="i1", source_ref="", phase="")
    store.save_assessment(other, item)
    store.save_assessment(other, dict(item, assessment_id="a2", event_id="e2", supersedes_id="a1"))
    if operation == "session":
        store.delete_session(ctx, ctx.session_id)
    else:
        store.revoke_source(ctx, "source-a")
    with pytest.raises(AccessDeniedError):
        store.get_manifest(ctx, "r1")
    assert store.get_manifest(other, "r2")["delivery_ref"] == "source-b"
    with store._cursor(other, write=False) as cur:
        assert [kind for kind, _ in store._records(cur, other, "")] == ["manifest"]


def test_sql_nested_replay_cannot_name_an_invisible_owner(db):
    store, ctx = db
    foreign = f"ctx://{ctx.account_id}/users/another/evidence/messages/a"
    with pytest.raises(AccessDeniedError):
        store.save_manifest(ctx, manifest(ctx, replay={"stages": [{"source_ref": foreign}]}))
    assert store.watermark(ctx) == 0


def test_sql_rejects_invalid_cutoffs_before_append(db):
    store, ctx = db
    with pytest.raises(ValueError):
        store.register_run(ctx, dict(RUN, deadline="2026-10-02"))
    assert store.watermark(ctx) == 0
    register(store, ctx)
    data = manifest(ctx)
    data["items"][0].update(change_type="body", inherited_at="bad", inherit_watermark=1)
    with pytest.raises(ValueError):
        store.save_manifest(ctx, data)
    assert store.watermark(ctx) == 1


def test_mysql_schema_upgrade_allows_taskless_and_sessionless_writes(db):
    from fs.sql_adapter import schema as schema_module

    store, ctx = db
    if store.sql_dialect.name != "mysql":
        pytest.skip("MySQL legacy feedback column upgrade check")
    with store._schema_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE feedback_log SET session_id='' WHERE session_id IS NULL")
            cur.execute("UPDATE feedback_log SET run_id='' WHERE run_id IS NULL")
            cur.execute("UPDATE feedback_revocations SET session_id='' WHERE session_id IS NULL")
            cur.execute("ALTER TABLE feedback_log MODIFY COLUMN session_id VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL")
            cur.execute("ALTER TABLE feedback_log MODIFY COLUMN run_id VARCHAR(191) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL")
            cur.execute("ALTER TABLE feedback_revocations MODIFY COLUMN session_id VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL")
        conn.commit()
        schema_module._schema_ensured.clear()
        schema_module.ensure_schema(conn, store.sql_dialect)

    unbound = manifest(ctx, run_id="", retrieval_id="r-mysql-unbound")
    store.save_manifest(ctx, unbound)
    store.revoke_source(replace(ctx, session_id=""), unbound["items"][0]["uri"])
    with pytest.raises(AccessDeniedError):
        store.get_manifest(ctx, "r-mysql-unbound")
