"""Pure feedback replay, scope and utility tests."""

from dataclasses import replace
from hashlib import sha256

import pytest

from core.errors import AccessDeniedError
from tests.feedback_samples import (
    ASSESSMENT,
    AT,
    BODY,
    CALL,
    CHAIN,
    CTX,
    DELIVERY,
    HASH,
    ITEM,
    LATER,
    MANIFEST,
    RECEIPT,
    RESULT,
    RUN,
)


def test_scope_includes_visibility_but_not_session():
    from core.feedback import feedback_scope

    assert feedback_scope(CTX) != feedback_scope(replace(CTX, visible_owner_spaces=("user:alice",)))
    assert feedback_scope(CTX) == feedback_scope(replace(CTX, session_id="s2"))


# Fixtures intentionally use an opaque attempt id. It is not a business attempt number.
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


def test_terminal_history_checks_legacy_receipts_and_conflicting_results():
    from core.feedback import resolve_task_end, task_evidence

    run = dict(RUN, deadline=LATER)
    binding = dict(CHAIN, terminal_ref="done")
    end = dict(
        run_id=run["run_id"],
        client_id=run["client_id"],
        terminal_ref="done",
        ended_at=AT,
        execution_complete=True,
        target_receipt_ids=["target"],
        last_result_ref="result",
    )
    assert resolve_task_end(run, binding, [end]) == (end, False)
    assert resolve_task_end(run, dict(binding, complete=False), [end]) == (None, True)
    retry = dict(end, target_receipt_ids=["target", "retry"])
    assert resolve_task_end(run, binding, [retry]) == (None, True)
    other = dict(end, terminal_ref="other", last_result_ref="conflict")
    conflict = resolve_task_end(run, binding, [end, other])
    assert conflict == (None, True)
    final = dict(RESULT, phase="final")
    assert task_evidence(final, run, binding, task_end=resolve_task_end(run, binding, []))
    assert not task_evidence(final, run, binding, task_end=conflict)


def test_terminal_dispatch_requires_distinct_events_and_consistent_bindings():
    from core.feedback import outcome_proof, resolve_task_end

    run = dict(RUN, deadline=LATER)
    binding = dict(CHAIN, calls=[dict(CALL, tool_call_ids=["tool", "t2"])],
                   terminal_ref="done", terminal_receipt_id="retry")
    dispatch = dict(attempt_id=CALL["attempt_id"], model_call_id="call", submission_ref="request",
                    submitted_seq=4, tool_call_id="t2", dispatch_id="d2", dispatch_seq=7,
                    target_seq=9, target_receipt_id="retry", business_attempt=2)
    end = dict(run_id=run["run_id"], client_id=run["client_id"], terminal_ref="done", ended_at=AT,
               execution_complete=True, target_receipt_ids=["target", "retry"], last_result_ref="result")
    final = dict(RESULT, phase="final", target_receipt_id="retry")
    legacy = dict(end, terminal_ref="other")
    for seq in (7, 5, 6):
        record = dict(end, terminal_dispatch=dict(dispatch, dispatch_seq=seq))
        resolved = resolve_task_end(run, binding, [record, legacy])
        assert bool(outcome_proof(final, run, binding, resolved)) == (seq == 7)
    other = dict(legacy, terminal_dispatch=dict(dispatch, submission_ref="other"))
    assert resolve_task_end(run, binding, [dict(end, terminal_dispatch=dispatch), legacy, other]).conflict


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
    assert group([])["call_items"][0] == ["run1", "phase-a", "call", "r1", "i1"]
    assert group([receipt])["first_item"] == ["r1", "i1"]
    assert group([receipt])["confirmed_item"] == ["r2", "i1"]
    assert group([RECEIPT, receipt])["confirmed_item"] == ["r1", "i1"]
    no = dict(RECEIPT, exposure="not_injected")
    no.pop("ranges")
    no.pop("fragment_hash")
    assert group([no])["shadow_exposure"] == 0.5
    assert group([no, dict(no, retrieval_id="r2", event_id="second")])["shadow_exposure"] == 0
    rows = contributions(
        CTX, [second, DELIVERY], [RESULT], run=RUN, binding=chain, receipts=[RECEIPT, receipt]
    )
    assert len(rows) == 1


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
    rejected = dict(RESULT, source_tier="tool", verdict="failure", reason="target_rejected")
    assert samples(events=[rejected])[0]["weight"] == 0.5


def test_unverified_tool_failure_is_not_a_target_rejection():
    assert not samples(
        events=[dict(RESULT, source_tier="tool", verdict="failure", reason="timeout")]
    )


def test_opengauss_feedback_tables_keep_tenant_write_guards():
    from fs.sql_adapter.opengauss_dialect import OpenGaussDialect, _default_a_schema
    from fs.sql_adapter.schema import _SCHEMA_SQL
    from service.migration.resources import SQL_BUSINESS_TABLES

    ddl = OpenGaussDialect().prepare_schema(_default_a_schema(_SCHEMA_SQL))
    tables = {name for name in SQL_BUSINESS_TABLES if name.startswith("feedback_")}
    assert tables == {
        "feedback_sessions",
        "feedback_clock",
        "feedback_log",
        "feedback_dependencies",
        "feedback_utility_history",
        "feedback_revocations",
    }
    for name in tables:
        assert f"ADD CONSTRAINT {name}_tenant_write_guard" in ddl
    assert "run_id NVARCHAR2(191)," in ddl and "run_id=''" not in ddl
    assert "WHERE kind='assessment'" in ddl


def test_outcomes_uses_feedback_dependencies_index():
    from core.feedback import digest, feedback_scope
    from retrieval.identity import canonical_uri
    from tests.feedback_samples import fake_sql_feedback_store

    trace_uri = f"ctx://{CTX.account_id}/traces/{CTX.session_id}/turns/t1"
    store, cur = fake_sql_feedback_store(fetchall=[
        (RUN["run_id"], "run", RUN),
        (RUN["run_id"], "binding", CHAIN),
        (RUN["run_id"], "assessment", dict(RESULT, source_ref=trace_uri)),
    ])
    assert store.outcomes(CTX, trace_uri) == {"first": "success"}
    sql, args = cur.execute.call_args.args
    scope_id = feedback_scope(CTX)
    assert "FROM feedback_dependencies d JOIN feedback_log l" in sql
    assert "l.run_id IS NOT NULL AND length(l.run_id)>0" in sql and "''" not in sql
    assert args == (CTX.account_id, scope_id, CTX.account_id, digest(canonical_uri(trace_uri)), scope_id, scope_id, trace_uri)


def test_taskless_feedback_writes_null_and_avoids_empty_string_sql_predicates():
    from core.feedback import feedback_scope
    from tests.feedback_samples import fake_sql_feedback_store

    store, cur = fake_sql_feedback_store(fetchone=[None, (1,), None, None, (2,)])
    store.save_manifest(CTX, dict(MANIFEST, run_id="", items=[]))
    store.save_assessment(
        replace(CTX, session_id=""),
        dict(ASSESSMENT, event_id="tool-e", assessment_id="tool-a", run_id="", phase="",
             subject_type="step", subject_id="step-1", retrieval_id="", item_id="",
             source_tier="tool", verdict="failure", reason="timeout"),
    )
    inserts = [c.args[1] for c in cur.execute.call_args_list if "INSERT INTO feedback_log" in c.args[0]]
    assert len(inserts) == 2 and inserts[0][5] is None and inserts[1][4] is None and inserts[1][5] is None

    scope_id = feedback_scope(CTX)
    cleanup_store, cleanup_cur = fake_sql_feedback_store(
        fetchone=[("ok",), ("ok",), ("ok",), ("ok",), (2,)],
    )
    cleanup_cur.fetchall.side_effect = [[], [(scope_id, None, CTX.agent_id), (scope_id, "", CTX.agent_id)], []]
    cleanup_store.delete_session(CTX, CTX.session_id)
    unbound_sql = [c.args[0] for c in cleanup_cur.execute.call_args_list if "length(run_id)=0" in c.args[0]]
    assert len(unbound_sql) == 1 and "run_id=''" not in unbound_sql[0]


def test_enqueue_trace_assessment_and_user_erasure_guards():
    from dataclasses import replace
    from unittest.mock import MagicMock

    from commit.sql_outbox_store import SQLOutboxStore
    from core.errors import AccessDeniedError
    from tests.feedback_samples import ASSESSMENT, fake_sql_feedback_store

    trace_uri = f"ctx://{CTX.account_id}/traces/{CTX.session_id}/turns/t1"
    store, _ = fake_sql_feedback_store(fetchone=[None, ("gen-new",), (1,), ("ok",), ("ok",), ("ok",), ("ok",)])
    outbox = MagicMock(spec=SQLOutboxStore)
    assert store.enqueue_trace_assessment(CTX, trace_uri, generation="gen-old", outbox=outbox) is False
    assert store.enqueue_trace_assessment(CTX, trace_uri, generation="gen-new", outbox=outbox) is False
    assert store.enqueue_trace_assessment(CTX, trace_uri, generation="", outbox=outbox) is False
    no_agent_ctx = replace(CTX, agent_id="", role="ROOT")
    store.delete_session(no_agent_ctx, "missing-sess")
    with pytest.raises(AccessDeniedError):
        store.save_assessment(no_agent_ctx, ASSESSMENT)
