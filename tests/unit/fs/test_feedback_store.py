"""Feedback replay and SQL persistence, including rollback at the Outbox boundary."""

import json
import os
from dataclasses import asdict, replace
from hashlib import sha256
from uuid import uuid4

import pytest

from core.errors import AccessDeniedError
from core.models import OutboxEvent, RequestContext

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
        (DeliveryItem, ITEM),
        (Assessment, ASSESSMENT),
        (
            UtilityRecord,
            dict(
                unit_id="u",
                task_signature="export",
                successes=1.0,
                failures=0.0,
                distinct_users=1,
                sortable=False,
                input_watermark="w",
            ),
        ),
    ]:
        record = model(
            **(
                dict(
                    account_id="acme",
                    owner_space="user:alice",
                    agent_id="writer",
                    scope_id=feedback_scope(CTX),
                )
                | fields
            )
        )
        assert record == model(**json.loads(json.dumps(asdict(record))))
    assert feedback_scope(CTX) != feedback_scope(replace(CTX, visible_owner_spaces=("user:alice",)))
    assert feedback_scope(CTX) == feedback_scope(replace(CTX, session_id="s2"))


# Fixtures intentionally use an opaque attempt id. It is not a business attempt number.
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


def samples(
    ctx=CTX, delivery=DELIVERY, events=(RESULT,), receipts=(RECEIPT,), chain=CHAIN, run=RUN
):
    from core.feedback import contributions

    return contributions(
        ctx, [delivery], list(events), run=run, binding=chain, receipts=list(receipts)
    )


def test_server_return_and_self_declared_confirmation_never_create_a_sample():
    from core.feedback import contributions

    for state in ("delivered", "confirmed"):
        assert not contributions(
            CTX, [dict(MANIFEST, items=[dict(ITEM, exposure=state)])], [ASSESSMENT]
        )
    assert not samples(receipts=[])
    assert not samples(events=[])
    assert not samples(run={})
    assert not samples(chain={})


@pytest.mark.parametrize(
    "change",
    [
        {"returned": False},
        {"selected": False},
        {"rendered": False},
        {"category": "profile"},
        {"render_type": "summary"},
        {"content_generation": ""},
        {"unit_revision": 0},
        {"node_created_at": ""},
        {"unit_key": ""},
        {"owner_space": "user:alice"},
        {"agent_memory_version": None},
        {"ranges": [[0, 2]]},
        {"fragment_hash": "bad"},
    ],
)
def test_only_bound_full_agent_units_contribute(change):
    assert not samples(delivery=dict(DELIVERY, items=[BODY | change]))


def test_order_and_signature_are_frozen_not_inferred_from_attempt_or_tool_execution():
    (row,) = samples()
    assert (row["weight"], row["reward"], row["observed_at"]) == (1, 1, AT)
    for change in [
        dict(completed_seq=4),
        dict(completed_seq=5),
        dict(signature_version="v2"),
        dict(registered_seq=1),
        dict(task_signature=""),
        dict(client_id="foreign"),
    ]:
        assert not samples(delivery=DELIVERY | change)
    for change in [
        dict(decision_call_id="other"),
        dict(target_receipt_id="wrong"),
        dict(business_attempt=2),
        dict(dispatch_seq=4),
        dict(complete=False),
        dict(calls=[dict(CALL, items=[])]),
        dict(calls=[dict(CALL, submission_ref="")]),
        dict(calls=[dict(CALL, sequence=2)]),
        dict(calls=[dict(CALL, attempt_id="A2")]),
    ]:
        assert not samples(chain=CHAIN | change)
    for change in [
        dict(phase="final"),
        dict(subject_type="step"),
        dict(subject_type="item"),
        dict(source_tier="judge"),
        dict(target_receipt_id=""),
        dict(observed_at=""),
    ]:
        assert not samples(events=[RESULT | change])


def test_same_tier_conflict_and_revision_use_original_reward_time():
    lower = dict(RESULT, assessment_id="u", verdict="failure", source_tier="user")
    other = dict(RESULT, assessment_id="a2", verdict="failure", observed_at=LATER)
    assert samples(events=[lower, RESULT])[0]["reward"] == 1
    assert not samples(events=[RESULT, other, lower])
    revision = dict(other, supersedes_id="a1")
    (row,) = samples(events=[revision, RESULT])
    assert row["reward"] == 0 and row["observed_at"] == AT
    assert not samples(events=[RESULT, dict(revision, verdict="retracted")])


def test_cross_window_dedup_and_shadow_are_independent_of_confirmation_and_reward():
    from core.feedback import contributions, exposure_groups

    second = dict(DELIVERY, retrieval_id="r2", completed_seq=3, completed_at="2026-10-02T10:00:01Z")
    chain = dict(CHAIN, calls=[dict(CALL, items=[["r1", "i1"], ["r2", "i1"]])])
    receipt = dict(RECEIPT, retrieval_id="r2", event_id="second")

    def group(receipts):
        (row,) = exposure_groups(CTX, [second, DELIVERY], RUN, chain, receipts)
        return row

    assert group([])["shadow_exposure"] == 0.5
    assert group([receipt])["first_item"] == ["r1", "i1"]
    assert group([receipt])["confirmed_item"] == ["r2", "i1"]
    assert group([RECEIPT, receipt])["confirmed_item"] == ["r1", "i1"]
    no = dict(RECEIPT, exposure="not_injected")
    no.pop("ranges")
    no.pop("fragment_hash")
    assert group([no])["shadow_exposure"] == 0.5
    assert group([no, dict(no, retrieval_id="r2", event_id="second")])["shadow_exposure"] == 0
    assert (
        len(
            contributions(
                CTX,
                [second, DELIVERY],
                [RESULT],
                run=RUN,
                binding=chain,
                receipts=[RECEIPT, receipt],
            )
        )
        == 1
    )


def test_fragment_hash_uses_unicode_codepoints_and_checks_strict_subsets():
    from core.feedback import validate_fragment

    validate_fragment(BODY, RECEIPT)
    partial = dict(
        RECEIPT,
        exposure="partial",
        ranges=[[1, 2]],
        fragment_hash="sha256:" + sha256("😀".encode()).hexdigest(),
    )
    validate_fragment(BODY, partial, body="A😀中")
    for change in [
        dict(fragment_hash=HASH),
        dict(ranges=[[1, 3]]),
        dict(ranges=[[0, 3]]),
        dict(ranges=[[0, 2], [1, 3]]),
        dict(ranges=[[1, 1]]),
        dict(ranges=[[1, 4]]),
        dict(ranges=[[True, 2]]),
        dict(ranges=[[0, 1], [1, 3]]),
    ]:
        with pytest.raises(ValueError):
            validate_fragment(BODY, partial | change, body="A😀中")
    for state in ("unknown", "not_injected"):
        validate_fragment(BODY, dict(exposure=state))
        for forbidden in (dict(fragment_hash=None), dict(ranges=[]), dict(fragment_hash="")):
            with pytest.raises(ValueError):
                validate_fragment(BODY, dict(exposure=state) | forbidden)


def test_time_decay_and_prior_exclude_all_own_runs_before_threshold():
    from core.feedback import project

    (own,) = samples()
    assert project([own], ctx=CTX, as_of=LATER, gamma=0.5)[0]["successes"] == 0.25
    peers = [
        samples(
            replace(CTX, user_id=f"peer{i}"),
            events=[dict(RESULT, verdict="success" if i < 3 else "failure")],
        )[0]
        for i in range(5)
    ]
    for reward, alpha, beta, q in [(0, 8 / 7, 13 / 7, 8 / 21), (1, 15 / 7, 6 / 7, 5 / 7)]:
        data = peers + [dict(own, reward=reward)]
        (row,) = project(data, ctx=CTX, as_of=AT, k=2)
        assert row == project(data[::-1], ctx=CTX, as_of=AT, k=2)[0]
        assert row["parent_q"] == pytest.approx(4 / 7)
        assert (row["alpha"], row["beta"], row["q"]) == pytest.approx((alpha, beta, q))
        assert row["distinct_users"] == 5
    fewer = peers[:-1] + [own, dict(own, run="another")]
    (row,) = project(fewer, ctx=CTX, as_of=AT)
    assert row["parent_q"] == 0.5 and row["distinct_users"] == 0 and row["prior_source"] == "fixed"
    (other,) = project(fewer, ctx=replace(CTX, user_id="another"), as_of=AT)
    assert other["distinct_users"] == 5 and other["successes"] == 0
    assert not project(peers[:4], ctx=CTX, as_of=AT)
    assert not project(
        peers, ctx=replace(CTX, visible_owner_spaces=("agent:writer", "space:team")), as_of=AT
    )


def test_task_baselines_recheck_each_bucket_and_count_a_run_only_once():
    from core.feedback import project

    (own,) = samples()
    peers = [samples(replace(CTX, user_id=f"p{i}"))[0] for i in range(5)]
    data = [own] + [dict(x, unit_id=u) for u in ("second", "third") for x in peers]
    data += [
        dict(x, unit_id="small", run="bad" + str(i), reward=0) for i, x in enumerate(peers[:4])
    ]
    first = next(r for r in project(data, ctx=CTX, as_of=AT) if r["unit_id"] == own["unit_id"])
    assert first["prior_source"] == "account" and first["parent_q"] == pytest.approx(6 / 7)
    first = next(
        r
        for r in project([own, dict(own, unit_id="other", identity="different")], ctx=CTX, as_of=AT)
        if r["unit_id"] == own["unit_id"]
    )
    assert first["prior_source"] == "fixed"


def test_inheritance_uses_registered_predecessor_at_cutoff_not_a_hash_match():
    from core.feedback import project

    (old,) = samples()
    target = dict(
        old,
        unit_id="new",
        previous=old["unit_id"],
        change_type="body",
        inherited_at=AT,
        inherit_watermark=2,
    )

    def current(data, **changes):
        return next(
            x
            for x in project(data, ctx=CTX, as_of=LATER, targets=[target | changes])
            if x["unit_id"] == "new"
        )

    row = current([old])
    assert row["inherited_weight"] == 1 and row["sortable"] and not row["successes"]
    assert row["alpha"] == pytest.approx(2.5 + 3.5 / 6)
    for change in [
        dict(registered_seq=3),
        dict(submitted_at=LATER),
        dict(observed_at=LATER),
        dict(submitted_at=""),
    ]:
        assert current([old | change])["inherited_weight"] == 0
    assert current([old], identity="recreated")["inherited_weight"] == 0
    assert not current([])["sortable"]
    narrowed = current(
        [old], change_type="narrow", tool_version="tool-v1", environment_version="os-1"
    )
    assert narrowed["successes"] > 0 and narrowed["inherited_weight"] == 0
    assert not current([old], change_type="narrow", tool_version="other")["successes"]
    own_new = dict(target, run=old["run"])
    assert current([old, own_new])["inherited_weight"] == 0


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


def test_nested_observations_bind_account_and_normalize_uri_owner():
    from fs.sql_adapter.feedback_store import scoped_observation

    item = scoped_observation(CTX, dict(uri=ITEM["uri"], rank=1))
    assert item["account_id"] == CTX.account_id and item["owner_space"] == "agent:writer"
    for patch in [
        dict(uri="ctx://foreign/agents/writer/memories/tools/export"),
        dict(owner_space="user:alice"),
        dict(account_id="other"),
    ]:
        with pytest.raises(AccessDeniedError):
            scoped_observation(CTX, item | patch)


def test_sql_revoke_child_never_revives_parent(db):
    store, ctx = db
    trace = f"ctx://{ctx.account_id}/traces/s1/turns/t1"
    record = dict(ASSESSMENT, source_ref=trace)
    store.save_assessment(ctx, record)
    store.save_assessment(
        ctx,
        dict(
            record,
            assessment_id="a2",
            event_id="e2",
            supersedes_id="a1",
            verdict="failure",
            source_ref=trace + "-later",
        ),
    )
    store.revoke_source(ctx, trace + "-later")
    assert not store.outcomes(ctx, trace)
    assert not store.outcomes(ctx, trace + "-later")


def test_sql_revoked_source_and_erased_session_deny_queued_tool_replay(db):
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
        phase="",
        verdict="failure",
    )
    store.save_assessment(
        ctx, dict(ASSESSMENT, source_ref="", assessment_id="unrelated"), event=event
    )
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
    store.save_manifest(
        ctx,
        dict(
            MANIFEST,
            items=[dict(ITEM, uri=f"ctx://{ctx.account_id}/agents/writer/memories/tools/export")],
        ),
    )
    store.save_assessment(ctx, dict(ASSESSMENT, source_ref=""))
    assert not store.rebuild(ctx)  # No independently registered first attempt or receipt.
    revoked = replace(ctx, visible_owner_spaces=("user:alice",))
    assert not store.utilities(revoked)


def test_sql_rejects_item_that_was_rendered_but_not_returned(db):
    store, ctx = db
    item = dict(
        ITEM,
        uri=f"ctx://{ctx.account_id}/agents/writer/memories/tools/export",
        rendered=True,
        returned=False,
    )
    store.save_manifest(ctx, dict(MANIFEST, items=[item]))
    with pytest.raises(AccessDeniedError):
        store.save_assessment(
            ctx,
            dict(
                ASSESSMENT,
                source_ref="",
                subject_type="item",
                retrieval_id="r1",
                item_id="i1",
                subject_id="i1",
                phase="",
            ),
        )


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
    store.save_assessment(
        later,
        dict(
            parent,
            source_ref="",
            assessment_id="a2",
            event_id="e2",
            verdict="retracted",
            supersedes_id="a1",
        ),
    )
    assert not store.outcomes(ctx, trace)
    store.delete_session(later, later.session_id)
    assert not store.outcomes(ctx, trace)


def register(store, ctx):
    return store.register_run(ctx, {k: v for k, v in RUN.items() if k != "registered_seq"})


def manifest(ctx, **changes):
    item = dict(BODY, uri=f"ctx://{ctx.account_id}/agents/writer/memories/tools/export")
    values = dict(DELIVERY, items=[item])
    del values["registered_seq"]
    return values | changes


def outbox_ids(store, ctx):
    with store._cursor(ctx, write=False) as cur:
        cur.execute(
            "SELECT event_id FROM outbox_events WHERE account_id=%s AND event_type='REBUILD_UTILITY'",
            (ctx.account_id,),
        )
        return {r[0] for r in cur.fetchall()}


def prepare(store, ctx):
    register(store, ctx)
    store.save_manifest(ctx, manifest(ctx))
    store.save_binding(ctx, CHAIN)


@pytest.mark.parametrize("first", ["assessment", "receipt", "binding"])
def test_sql_both_inputs_and_late_binding_rebuild_once_at_the_event_time(db, first):
    store, ctx = db
    register(store, ctx)
    store.save_manifest(ctx, manifest(ctx))
    save = {
        "binding": lambda: store.save_binding(ctx, CHAIN),
        "receipt": lambda: store.save_receipt(ctx, RECEIPT, client_id="host"),
        "assessment": lambda: store.save_assessment(ctx, RESULT),
    }
    if first == "binding":
        save["assessment"]()
        save["receipt"]()
        last = "binding"
    else:
        save["binding"]()
        save[first]()
        last = "receipt" if first == "assessment" else "assessment"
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


def test_sql_correction_invalidates_current_preserves_frozen_watermark_and_retracts_one_group(db):
    store, ctx = db
    register(store, ctx)
    first = manifest(ctx)
    store.save_manifest(
        ctx,
        dict(first, items=first["items"] + [dict(first["items"][0], item_id="i2", unit_key="pdf")]),
    )
    store.save_binding(ctx, dict(CHAIN, calls=[dict(CALL, items=[["r1", "i1"], ["r1", "i2"]])]))
    for receipt in [RECEIPT, dict(RECEIPT, item_id="i2", event_id="e2")]:
        store.save_receipt(ctx, receipt, client_id="host")
    store.save_assessment(ctx, RESULT)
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
            with pytest.raises((AccessDeniedError, PermissionError)):
                store.get_manifest(other, "r1")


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


def test_sql_missing_or_incompatible_submission_cannot_create_a_confirmed_group(db):
    store, ctx = db
    prepare(store, ctx)
    store.save_receipt(ctx, RECEIPT, client_id="host")
    with pytest.raises(ValueError):
        store.save_binding(
            ctx,
            dict(
                CHAIN,
                event_id="replace",
                supersedes_id="bind",
                calls=[dict(CALL, submission_ref="new")],
            ),
        )
    with pytest.raises(ValueError):
        store.save_binding(
            ctx,
            dict(CHAIN, event_id="bad", supersedes_id="bind", calls=[dict(CALL, items="invalid")]),
        )
    with pytest.raises(ValueError):
        store.save_manifest(ctx, manifest(ctx, retrieval_id="negative", completed_seq=-1))


def test_sql_revoke_source_under_narrower_authority_cannot_restore_old_view(db):
    store, ctx = db
    prepare(store, ctx)
    store.save_assessment(ctx, RESULT)
    store.save_receipt(ctx, RECEIPT, client_id="host")
    assert store.rebuild(ctx, as_of=AT)
    narrowed = replace(ctx, visible_owner_spaces=("user:alice",))
    store.revoke_source(narrowed, "result")
    assert not store.utilities(ctx, as_of=AT)
    assert not store.rebuild(ctx, as_of=AT)
    with pytest.raises(AccessDeniedError):
        store.save_assessment(ctx, RESULT)


def test_sql_ready_zero_is_distinct_from_pending_and_states_do_not_mix(db):
    store, ctx = db
    register(store, ctx)
    store.save_manifest(ctx, manifest(ctx))
    assert store.utilities(ctx, as_of=AT) == []
    store.save_assessment(ctx, RESULT)
    assert store.utilities(ctx, as_of=AT) is None
    assert store.utilities(ctx, as_of=AT, learning_state="isolated") == []
    assert store.rebuild(ctx, as_of=AT) == []


def test_sql_conflicting_first_results_and_final_success_are_distinct(db):
    store, ctx = db
    store.register_run(ctx, dict(RUN, deadline=LATER))
    store.save_manifest(ctx, manifest(ctx))
    store.save_binding(ctx, dict(CHAIN, terminal_ref="completed"))
    store.save_assessment(ctx, RESULT)
    store.save_assessment(
        ctx, dict(RESULT, assessment_id="again", event_id="again", verdict="failure")
    )
    store.save_assessment(ctx, dict(RESULT, assessment_id="final", event_id="final", phase="final"))
    assert store.outcomes(ctx, "result") == {"first": "unknown", "final": "success"}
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


def test_sql_phase_without_a_verified_target_is_not_success(db):
    store, ctx = db
    store.save_assessment(ctx, RESULT)
    assert store.outcomes(ctx, "result") == {"first": "unknown"}
    register(store, ctx)
    store.save_binding(ctx, CHAIN)
    assert store.outcomes(ctx, "result") == {"first": "success"}
    store.save_assessment(
        ctx,
        dict(
            RESULT,
            source_tier="user",
            source_ref="opinion",
            event_id="subjective",
            assessment_id="subjective",
            phase="final",
        ),
    )
    assert store.outcomes(ctx, "opinion") == {"final": "unknown"}


def test_split_scopes_and_repeat_deliveries_do_not_inflate_user_count():
    from core.feedback import project

    peers = [samples(replace(CTX, user_id=f"peer{i}"))[0] for i in range(4)]
    assert not project(peers + [dict(peers[0], run="run2", scope_id="other")], ctx=CTX, as_of=AT)
    assert not project(
        peers + [dict(peers[0], user_tag="fifth", run="new", weight=0)], ctx=CTX, as_of=AT
    )
    assert not project(
        peers + [dict(peers[0], user_tag="fifth", run="new", learning_state="other")],
        ctx=CTX,
        as_of=AT,
    )


def test_conflicting_or_missing_target_and_ambiguous_verification_stay_diagnostic():
    assert not samples(chain=dict(CHAIN, calls=[dict(CALL, tool_call_ids=["another"])]))
    assert not samples(chain=dict(CHAIN, calls=[dict(CALL, submitted_seq=True)]))
    assert not samples(delivery=dict(DELIVERY, completed_seq=True))
    assert not samples(events=[dict(RESULT, source_tier="tool", verdict="success")])
    assert (
        samples(
            events=[dict(RESULT, source_tier="tool", verdict="failure", reason="target_rejected")]
        )[0]["weight"]
        == 0.5
    )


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


def test_sql_source_erasure_drops_only_linked_generation_and_all_its_copies(db):
    store, ctx = db
    register(store, ctx)
    m = manifest(ctx)
    first = m["items"][0]
    second = dict(first, item_id="i2", uri=first["uri"] + "-other")
    store.save_manifest(ctx, dict(m, items=[first, second]))
    store.save_binding(ctx, dict(CHAIN, calls=[dict(CALL, items=[["r1", "i1"], ["r1", "i2"]])]))
    store.save_receipt(ctx, RECEIPT, client_id="host")
    store.save_receipt(ctx, dict(RECEIPT, event_id="other", item_id="i2"), client_id="host")
    store.save_assessment(ctx, RESULT)
    assert len(store.rebuild(ctx, as_of=AT)) == 2
    store.revoke_source(ctx, first["uri"] + "/content.md")
    assert len(store.utilities(ctx, as_of=AT)) == 1
    assert len(store.rebuild(ctx, as_of=AT)) == 1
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
    register(store, ctx)
    store.save_manifest(ctx, manifest(ctx))
    store.save_binding(ctx, CHAIN)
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
    if operation == "session":
        store.delete_session(ctx, ctx.session_id)
    else:
        store.revoke_source(ctx, "source-a")
    with pytest.raises(AccessDeniedError):
        store.get_manifest(ctx, "r1")
    assert store.get_manifest(other, "r2")["delivery_ref"] == "source-b"


def test_sql_nested_replay_cannot_name_an_invisible_owner(db):
    store, ctx = db
    foreign = f"ctx://{ctx.account_id}/users/another/evidence/messages/a"
    with pytest.raises(AccessDeniedError):
        store.save_manifest(ctx, manifest(ctx, replay={"stages": [{"source_ref": foreign}]}))
    assert store.watermark(ctx) == 0


def test_unverified_tool_failure_is_not_a_target_rejection():
    assert not samples(
        events=[dict(RESULT, source_tier="tool", verdict="failure", reason="timeout")]
    )


def test_opengauss_feedback_tables_keep_tenant_write_guards():
    from fs.sql_adapter.opengauss_dialect import OpenGaussDialect
    from fs.sql_adapter.schema import _SCHEMA_SQL
    from service.migration.resources import SQL_BUSINESS_TABLES

    ddl = OpenGaussDialect().prepare_schema(_SCHEMA_SQL)
    tables = {name for name in SQL_BUSINESS_TABLES if name.startswith("feedback_")}
    assert tables == {
        "feedback_clock",
        "feedback_log",
        "feedback_dependencies",
        "feedback_utility_history",
        "feedback_revocations",
    }
    for name in tables:
        assert f"ADD CONSTRAINT {name}_tenant_write_guard" in ddl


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
