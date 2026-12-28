"""Unit tests for MeteringCollector trace coalescing, dark ledger, and WAL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from billing.agfs_store import AGFSBillingStore
from billing.calculator import CreditCalculator
from billing.collector import MeteringCollector
from billing.context import BillingContext, billing_scope
from billing.models import CreditUsageEvent, MeterKey
from core.models import RequestContext
from providers.decision.usage import DecisionTokenTracker
from providers.token_tracker import TokenTracker, distributed_usage_scope, usage_scope
from tests.unit.billing.test_agfs_store import FencedFakeAGFSClient as FakeAGFSClient


def test_collector_coalesces_trace_and_records_provider_dark_ledger(tmp_path):
    store = AGFSBillingStore(client=FakeAGFSClient(), mount_prefix="/local")
    calc = CreditCalculator(store=store)
    collector = MeteringCollector(store=store, calculator=calc, flush_interval_ms=60_000, flush_batch_size=500, wal_fallback_dir=str(tmp_path / "wal"), start_worker=False)
    ctx = RequestContext(account_id="acct-1", user_id="alice", agent_id="bot-1", session_id="s1", trace_id="t1")
    occurred = datetime.now(UTC)
    for i in range(120):
        collector.record_credit_operation(meter_key=MeterKey.OP_TRACE_INGEST, stage="trace_ingest", ctx=ctx, input_units=1, unit_name="event", idempotency_key=f"trace-ev-{i}", occurred_at=occurred)
    for i in range(5):
        collector.record_credit_operation(meter_key=MeterKey.OP_TRACE_INGEST, stage="trace_ingest", ctx=ctx, input_units=1, unit_name="event", idempotency_key=f"trace-ev-{i}", occurred_at=occurred)

    sink = collector.build_provider_sink()
    llm, emb, dec = TokenTracker(model="gpt-4o-mini", provider="openai"), TokenTracker(model="text-embedding-3-small", provider="openai"), DecisionTokenTracker(model="jev-rerank-v1")
    llm.set_billing_sink(sink)
    emb.set_billing_sink(sink)
    dec.set_billing_sink(sink)

    with usage_scope("acct-1", "user:alice"), billing_scope(ctx, transport="http", stage="after_turn"):
        llm.record_llm(1000, 500, cache_read=200)
        llm.record_cache_hit("llm")
        emb.record_embed(0, usage_known=False, estimated_tokens=400)
        dec.record_response({"usage": {"input_tokens": 300, "output_tokens": 50}})
    with usage_scope("", ""), distributed_usage_scope({("acct-1", "user:alice"): 2, ("acct-2", "user:bob"): 1}), billing_scope(account_id="", transport="worker", stage="outbox_embed"):
        emb.record_embed(900)

    stats = collector.flush()
    assert stats["credit_events"] == 1 and stats["cost_events"] >= 6
    now = datetime.now(UTC)
    start, end = now - timedelta(hours=1), now + timedelta(hours=1)
    assert store.query_summary("acct-1", start=start, end=end)["total_milli_credits"] == 2000
    margin = store.query_cost_margin(start=start, end=end, group_by="account")
    by_acct = {row["account"]: row for row in margin["breakdown"]}
    assert by_acct["acct-2"]["embed_tokens"] == 300 and by_acct["acct-1"]["embed_tokens"] == 1000 and by_acct["acct-1"]["llm_input_tokens"] == 1300
    collector.close()


def test_collector_wal_spill_and_recovery(tmp_path):
    real_store = AGFSBillingStore(client=FakeAGFSClient(), mount_prefix="/local")
    calc = CreditCalculator(store=real_store)
    fail_mode = {"fail": True}

    class _FlakyStore:
        def write_credit_events(self, events):
            if fail_mode["fail"]:
                raise ConnectionError("down")
            return real_store.write_credit_events(events)

        def write_internal_cost_events(self, events):
            if fail_mode["fail"]:
                raise ConnectionError("down")
            return real_store.write_internal_cost_events(events)

    wal_dir = tmp_path / "billing_wal"
    collector = MeteringCollector(store=_FlakyStore(), calculator=calc, wal_fallback_dir=str(wal_dir), start_worker=False)  # type: ignore[arg-type]
    ctx = RequestContext(account_id="acct-wal", user_id="u1", agent_id="a1", session_id="s1", trace_id="t1")
    collector.record_credit_operation(meter_key=MeterKey.OP_MEMORY_SEARCH, stage="compose", ctx=ctx, input_units=3, idempotency_key="wal-1")
    collector.flush()
    assert list(wal_dir.glob("*.jsonl"))
    fail_mode["fail"] = False
    collector.flush()
    assert not list(wal_dir.glob("*.jsonl"))
    now = datetime.now(UTC)
    assert real_store.query_summary("acct-wal", start=now - timedelta(hours=1), end=now + timedelta(hours=1))["total_milli_credits"] == 1000
    collector.close()


def test_collector_corrupt_wal_quarantine_partial_flush_and_sanitization(tmp_path):
    real_store = AGFSBillingStore(client=FakeAGFSClient(), mount_prefix="/local")
    calc = CreditCalculator(store=real_store)
    cost_fail = {"fail": True}

    class _PartialStore:
        write_trace_events = staticmethod(real_store.write_trace_events)

        def write_credit_events(self, events):
            return real_store.write_credit_events(events)

        def write_internal_cost_events(self, events):
            if cost_fail["fail"]:
                raise ConnectionError("cost down")
            return real_store.write_internal_cost_events(events)

    wal_dir = tmp_path / "wal"
    wal_dir.mkdir()
    (wal_dir / "wal-0000000000000-bad00001.jsonl").write_bytes(
        b'{not-json\n{"type":"cost","event":{"account_id":"acct-p","stage":"s","token_kind":"llm_input","tokens":1e309,"internal_cost_micros":1,"idempotency_key":"k"}}\n'
        b'{"type":"trace_bucket","bucket":{"account_id":"acct-p","occurred_at":"not-a-date","events":{"e1":1}}}\n'
    )
    collector = MeteringCollector(store=_PartialStore(), calculator=calc, queue_max_size=2, wal_fallback_dir=str(wal_dir), start_worker=False)  # type: ignore[arg-type]
    ctx = RequestContext(account_id="acct-p", user_id="u1", agent_id="a1", session_id="s1", trace_id="t1")
    ev = collector.record_credit_operation(meter_key=MeterKey.OP_MEMORY_READ, stage="compose", ctx=ctx, idempotency_key="p1", metadata={"model": "gpt-4o", "tokens": 99, "safe": "ok"})
    assert ev is not None and ev.metadata == {"safe": "ok"}
    # Lone UTF-16 surrogate rejected at enqueue and isolated per-record during WAL spill.
    assert collector.record_credit_operation(meter_key=MeterKey.OP_MEMORY_READ, stage="compose", ctx=ctx, idempotency_key="surr", metadata={"bad": "\ud800"}) is None
    for i in range(4):
        collector.record_credit_operation(meter_key=MeterKey.OP_TRACE_INGEST, stage="trace", ctx=ctx, idempotency_key=f"tr-{i}")
    assert collector.stats["dropped_events"] >= 3
    collector.record_provider_call({"call_id": "c1", "kind": "llm", "provider": "openai", "model": "gpt-4o-mini", "allocations": {("acct-p", "user:u1"): {"input_tokens": 500}}})
    res = collector.flush()
    assert res["credit_events"] == 2 and res["cost_events"] == 0 and collector.stats["wal_spills"] == 1
    assert list(wal_dir.glob("*.corrupt")) and len(list(wal_dir.glob("wal-*.jsonl"))) == 1
    cost_fail["fail"] = False
    assert collector.replay_wal() == 1 and not list(wal_dir.glob("wal-*.jsonl"))
    bad_ev = CreditUsageEvent(account_id="acct-p", stage="compose", meter_key=MeterKey.OP_MEMORY_READ, milli_credits=200, idempotency_key="bad-spill", metadata={"dt": datetime.now(UTC), "s": "\ud800"})
    good_ev = CreditUsageEvent(account_id="acct-p", stage="compose", meter_key=MeterKey.OP_MEMORY_READ, milli_credits=200, idempotency_key="good-spill")
    assert collector._spill_to_wal([bad_ev, good_ev], []) is True and collector.replay_wal() == 1
    assert collector.close() is True
    assert collector.record_credit_operation(meter_key=MeterKey.OP_MEMORY_READ, stage="compose", ctx=ctx, idempotency_key="after-close") is None


def test_collector_cross_flush_trace_dedup_subop_idem_and_owner_precedence(tmp_path):
    store = AGFSBillingStore(client=FakeAGFSClient(), mount_prefix="/local")
    calc = CreditCalculator(store=store)
    ctx = BillingContext(account_id="acct-x", user_id="alice", agent_id="a1", session_id="s1", trace_id="t-x", client_request_id="req-1")

    # Cross-flush & cross-restart trace retry (including transient query_usage failure -> defer, never double-bill).
    c1 = MeteringCollector(store=store, calculator=calc, wal_fallback_dir=str(tmp_path / "w1"), start_worker=False)
    c1.record_credit_operation(meter_key=MeterKey.OP_TRACE_INGEST, stage="trace", ctx=ctx, input_units=1, idempotency_key="ev-0")
    c1.flush()
    c1.close()
    fail_q = {"on": True}
    original_write = store.write_trace_events

    def _flaky_trace_write(*args, **kwargs):
        if fail_q["on"]:
            raise ConnectionError("transient trace-store error")
        return original_write(*args, **kwargs)

    store.write_trace_events = _flaky_trace_write  # type: ignore[method-assign]
    # Without WAL, persistent hydration failure makes close() return False & rejects lone-surrogate trace IDs.
    c_nowal = MeteringCollector(store=store, calculator=calc, queue_max_size=1, wal_fallback_dir=None, start_worker=False)
    c_nowal.record_credit_operation(meter_key=MeterKey.OP_TRACE_INGEST, stage="trace", ctx=ctx, idempotency_key="\ud800")
    assert c_nowal.stats["dropped_events"] == 1
    c_nowal.record_credit_operation(meter_key=MeterKey.OP_TRACE_INGEST, stage="trace", ctx=ctx, idempotency_key="ev-hold")
    assert c_nowal.flush()["credit_events"] == 0 and c_nowal.close() is False
    # With WAL, close() persists unpriced trace buckets to WAL; restart replays & deduplicates once store recovers.
    wal2 = tmp_path / "w2"
    c2 = MeteringCollector(store=store, calculator=calc, wal_fallback_dir=str(wal2), start_worker=False)
    for i in range(101):
        c2.record_credit_operation(meter_key=MeterKey.OP_TRACE_INGEST, stage="trace", ctx=ctx, input_units=1, idempotency_key=f"ev-{i}")
    assert c2.close() is True and list(wal2.glob("wal-*.jsonl"))
    fail_q["on"] = False
    store.write_trace_events = original_write  # type: ignore[method-assign]
    c3 = MeteringCollector(store=store, calculator=calc, wal_fallback_dir=str(wal2), start_worker=False)
    # Non-JSON-serializable metadata is rejected at enqueue without dropping healthy sibling events.
    assert c3.record_credit_operation(meter_key=MeterKey.OP_MEMORY_READ, stage="compose", ctx=ctx, idempotency_key="bad-meta", metadata={"when": datetime.now(UTC)}) is None
    # Auto-generated idempotency keys distinguish sub_operation (assess + publish both persist).
    c3.record_credit_operation(meter_key=MeterKey.OP_SKILL_SEDIMENT, stage="skill", sub_operation="assess", ctx=ctx)
    c3.record_credit_operation(meter_key=MeterKey.OP_SKILL_SEDIMENT, stage="skill", sub_operation="publish", ctx=ctx)
    c3.record_credit_operation(meter_key=MeterKey.OP_SKILL_SEDIMENT, stage="skill", sub_operation="publish", ctx=ctx)
    with billing_scope(ctx, stage="embed"):
        c3.record_provider_call({"call_id": "c-own", "kind": "embedding", "provider": "openai", "model": "text-embedding-3-small", "allocations": {("acct-x", "user:alice"): {"embed_tokens": 100}, ("acct-x", "user:bob"): {"embed_tokens": 200}}})
    assert c3.close() is True and not list(wal2.glob("wal-*.jsonl"))
    now = datetime.now(UTC)
    summ = store.query_summary("acct-x", start=now - timedelta(hours=1), end=now + timedelta(hours=1))
    by_meter = {r["meter_key"]: r["milli_credits"] for r in summ["breakdown"]}
    assert by_meter[MeterKey.OP_TRACE_INGEST] == 2000 and by_meter[MeterKey.OP_SKILL_SEDIMENT] == 23000
    cost_rows = store._read_internal_cost_events_range_unlocked("acct-x", now - timedelta(hours=1), now + timedelta(hours=1))
    assert {r["user_id"]: r["tokens"] for r in cost_rows} == {"alice": 100, "bob": 200}

    # Same-hour split flushes (50 + 50) bill cumulative delta (1000, not 2000); multi-collector retry dedups fresh;
    # explicit account_id override does not inherit another tenant's identity or billing_mode.
    ctx_a = BillingContext(account_id="acct-a", user_id="alice", session_id="sa", trace_id="ta", billing_mode="byok")
    ca = MeteringCollector(store=store, calculator=calc, wal_fallback_dir=None, start_worker=False)
    cb = MeteringCollector(store=store, calculator=calc, wal_fallback_dir=None, start_worker=False)
    for i in range(50):
        ca.record_credit_operation(meter_key=MeterKey.OP_TRACE_INGEST, stage="trace", account_id="acct-h", session_id="sh", idempotency_key=f"h-{i}", occurred_at=now)
    ca.flush()
    for i in range(49, 100):
        cb.record_credit_operation(meter_key=MeterKey.OP_TRACE_INGEST, stage="trace", account_id="acct-h", session_id="sh", idempotency_key=f"h-{i}", occurred_at=now)
    with billing_scope(ctx_a, stage="compose"):
        ov = cb.record_credit_operation(meter_key=MeterKey.OP_MEMORY_SEARCH, stage="compose", account_id="acct-b")
        assert ov is not None and ov.user_id == "" and ov.session_id == "" and ov.billing_mode == "managed"
    cb.flush()
    assert store.query_summary("acct-h", start=now - timedelta(hours=1), end=now + timedelta(hours=1))["total_milli_credits"] == 1000
    ca.close()
    cb.close()
