"""Unit tests for StorageMeteringJob (AGFS & SQL) and progressive QuotaGuard."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from billing.agfs_store import AGFSBillingStore
from billing.calculator import CreditCalculator
from billing.context import clear_quota_warning, get_quota_warning
from billing.models import (
    AccountSubscription,
    BillingPlan,
    CreditUsageEvent,
    MeterKey,
    QuotaExceededError,
    RateCardRule,
)
from billing.quota import QuotaGuard
from billing.storage_meter import StorageMeteringJob
from billing.webhook import (
    EVENT_QUOTA_DEGRADED,
    EVENT_QUOTA_EXCEEDED,
    EVENT_QUOTA_WARNING,
    BillingWebhookDispatcher,
)
from fs.sql_adapter.postgresql_dialect import PostgreSQLDialect
from tests.unit.billing.test_agfs_store import FakeAGFSClient


def test_quota_guard_shadow_and_enforce_progressive_stages():
    store = AGFSBillingStore(client=FakeAGFSClient(), mount_prefix="/local")
    delivered: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def _fake_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        delivered.append((url, json.loads(body.decode("utf-8")), dict(headers)))
        return 200

    webhook = BillingWebhookDispatcher(
        default_url="https://hooks.example.com/billing",
        default_secret="hmac-secret-123",
        base_backoff_sec=0.01,
        http_post=_fake_post,
        start_worker=False,
    )
    store.upsert_plan(
        BillingPlan(
            plan_id="starter",
            name="Starter",
            monthly_milli_credits=10_000,
            quota_policy={"overage_action": "degrade", "alert_threshold_pct": 80},
        )
    )
    store.upsert_subscription(
        AccountSubscription(account_id="acct-q", plan_id="starter", status="active", alert_threshold_pct=80)
    )
    store.write_credit_events([
        CreditUsageEvent(
            account_id="acct-q",
            stage="after_turn",
            meter_key=MeterKey.OP_MEMORY_WRITE,
            input_units=1024,
            milli_credits=8500,
            idempotency_key="credit:acct-q:seed-85",
            occurred_at=datetime.now(UTC),
        )
    ])

    shadow = QuotaGuard(store=store, mode="shadow", cache_ttl_sec=0, webhook=webhook)
    dec_shadow = shadow.check("acct-q", MeterKey.OP_MEMORY_WRITE)
    assert dec_shadow.action == "allow" and dec_shadow.warning is True and len(delivered) == 0

    clear_quota_warning()
    enforce = QuotaGuard(store=store, mode="enforce", cache_ttl_sec=0, webhook=webhook)
    dec_warn = enforce.check("acct-q", MeterKey.OP_MEMORY_WRITE)
    assert dec_warn.action == "allow" and "usage_pct=85.0" in (get_quota_warning() or "")
    enforce.check("acct-q", MeterKey.OP_MEMORY_SEARCH)
    webhook._queue.join()
    assert len(delivered) == 1 and delivered[0][2]["X-OGMem-Event"] == EVENT_QUOTA_WARNING

    store.write_credit_events([
        CreditUsageEvent(
            account_id="acct-q",
            stage="after_turn",
            meter_key=MeterKey.OP_MEMORY_WRITE,
            input_units=1024,
            milli_credits=2000,
            idempotency_key="credit:acct-q:seed-105",
            occurred_at=datetime.now(UTC),
        )
    ])
    dec_deg = enforce.check("acct-q", MeterKey.OP_MEMORY_WRITE)
    assert dec_deg.action == "degrade" and dec_deg.degraded_flags["skill_sedimentation"] is False
    webhook._queue.join()
    assert delivered[-1][2]["X-OGMem-Event"] == EVENT_QUOTA_DEGRADED

    store.upsert_subscription(
        AccountSubscription(
            account_id="acct-q",
            plan_id="starter",
            status="active",
            quota_overrides={"overage_action": "reject", "reject_http_status": 402},
        )
    )
    with pytest.raises(QuotaExceededError) as exc_info:
        enforce.check("acct-q", MeterKey.OP_MEMORY_WRITE)
    assert exc_info.value.http_status == 402 and exc_info.value.error_code == "QUOTA_EXCEEDED"
    webhook._queue.join()
    assert delivered[-1][2]["X-OGMem-Event"] == EVENT_QUOTA_EXCEEDED

    # Delete is always exempt
    dec_del = enforce.check("acct-q", MeterKey.OP_MEMORY_DELETE)
    assert dec_del.action == "allow" and dec_del.reason == "quota_exempt"
    webhook.close()
    clear_quota_warning()


def test_storage_metering_job_agfs_and_sql():
    client = FakeAGFSClient()
    store = AGFSBillingStore(client=client, mount_prefix="/local")
    store.upsert_plan(BillingPlan("custom", "Custom storage", rate_card_id="custom"))
    store.upsert_subscription(AccountSubscription(account_id="acct-agfs", plan_id="custom"))
    store.publish_rate_cards([
        RateCardRule("custom", 1, "credit_rule", meter, step_milli_credits=24)
        for meter in (MeterKey.STORAGE_MEMORY, MeterKey.STORAGE_TRACE)
    ])
    calc = CreditCalculator(store=store)
    trace_hash = hashlib.sha256(b"acct-agfs").hexdigest()
    trace_only = "acct-trace-only"
    trace_only_hash = hashlib.sha256(trace_only.encode()).hexdigest()
    trace_only_root = f"/local/.ogmemory/trace-store/accounts/{trace_only_hash}"
    trace_state = json.dumps({"account_id": trace_only}).encode()
    client.write("/local/accounts/acct-agfs/users/u1/memories/m1.json", b"a" * 4096)
    client.write("/local/accounts/acct-agfs/users/u1/memories/m2.json", b"b" * 2048)
    client.write(f"/local/.ogmemory/trace-store/accounts/{trace_hash}/t1.jsonl", b"t" * 1024)
    client.write(f"{trace_only_root}/state.json", trace_state)
    client.write(f"{trace_only_root}/t2.jsonl", b"t" * 512)

    job_agfs = StorageMeteringJob(
        store=store, calculator=calc, backend="agfs", agfs_client=client,
        agfs_mount_prefix="/local", vector_count=lambda account_id: {"acct-agfs": 7}.get(account_id, 0),
    )
    sample_time = datetime(2026, 6, 15, 15, 30, tzinfo=UTC)
    snaps = job_agfs.run_once(snapshot_time=sample_time)
    by_type = {s.resource_type: s for s in snaps if s.account_id == "acct-agfs"}
    assert by_type["memory_nodes"].logical_bytes == 6144
    assert by_type["memory_nodes"].milli_credits == 6144
    assert by_type["traces"].logical_bytes == 1024
    assert by_type["traces"].milli_credits == 1024
    assert by_type["vector_index"].object_count == 7
    assert [(s.resource_type, s.logical_bytes) for s in snaps if s.account_id == trace_only] == [
        ("memory_nodes", 0),
        ("traces", len(trace_state) + 512),
        ("vector_index", 0),
    ]
    client.rm("/local/accounts/acct-agfs/users/u1/memories/m1.json")
    client.rm("/local/accounts/acct-agfs/users/u1/memories/m2.json")
    job_agfs.run_once(account_id="acct-agfs", snapshot_time=sample_time)
    client.rm(f"/local/.ogmemory/trace-store/accounts/{trace_hash}/t1.jsonl")
    job_agfs.run_once(account_id="acct-agfs", snapshot_time=sample_time + timedelta(hours=1))
    samples = store.query_storage("acct-agfs")["snapshots"]
    assert [row["milli_credits"] for row in samples if row["resource_type"] == "memory_nodes"] == [0, 0]
    assert [row["milli_credits"] for row in samples if row["resource_type"] == "traces"] == [1024, 0]

    hundred_mib = 100 * 1024 * 1024

    class _FakeSQLCursor:
        def __init__(self):
            self._rows = []

        def execute(self, sql: str, params=None):
            if any(token in sql for token in ("information_schema.tables", "to_regclass", "pg_tables", "pg_try_advisory_xact_lock_shared")):
                self._rows = [(True,)]
            elif "FROM context_nodes" in sql:
                self._rows = [("memory_nodes", 100, hundred_mib)] if params == ("acct-sql",) else []
            elif "FROM session_archives" in sql:
                self._rows = [(1, 2048)] if params == ("acct-sql",) else [(0, 0)]
            elif "FROM trace_events" in sql:
                self._rows = [(50, hundred_mib)]
            elif "FROM trace_session_events" in sql:
                self._rows = [(8, hundred_mib)]
            elif "FROM billing_storage_accounts" in sql:
                self._rows = [("acct-sql",)]
            else:
                self._rows = [(0, 0)]

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeSQLPool:
        sql_dialect = PostgreSQLDialect()
        borrowed = False

        def get_connection(self):
            assert not self.borrowed
            self.borrowed = True
            return type("_C", (), {"cursor": lambda self: _FakeSQLCursor(), "rollback": lambda self: None})()

        def return_connection(self, conn):
            self.borrowed = False

    store_sql = AGFSBillingStore(client=FakeAGFSClient(), mount_prefix="/local")
    pool = _FakeSQLPool()

    def vector_count(account_id: str) -> int:
        assert not pool.borrowed
        return {"acct-sql": 24_000}[account_id]

    job_sql = StorageMeteringJob(
        store=store_sql, calculator=CreditCalculator(store=store_sql), backend="sql", sql_pool=pool,
        vector_count=vector_count,
    )
    snaps_sql = job_sql.run_once(snapshot_time=datetime(2026, 6, 15, 16, 15, tzinfo=UTC))
    by_sql = {s.resource_type: s for s in snaps_sql}
    assert by_sql["memory_nodes"].milli_credits == 208
    assert by_sql["vector_index"].object_count == 24_000
    assert by_sql["vector_index"].milli_credits == 1000
    assert by_sql["traces"].object_count == 58
    assert by_sql["traces"].logical_bytes == 2 * hundred_mib
    assert by_sql["traces"].milli_credits == 167

    mixed_hash = hashlib.sha256(b"acct-sql").hexdigest()
    mixed_root = f"/local/.ogmemory/trace-store/accounts/{mixed_hash}"
    mixed_state = json.dumps({"account_id": "acct-sql"}).encode()
    client.write(f"{mixed_root}/state.json", mixed_state)
    client.write(f"{mixed_root}/trace.jsonl", b"m" * 256)
    store_hybrid = AGFSBillingStore(client=FakeAGFSClient(), mount_prefix="/local")
    job_hybrid = StorageMeteringJob(
        store=store_hybrid, calculator=CreditCalculator(store=store_hybrid),
        backend="hybrid", sql_pool=pool, agfs_client=client,
    )
    scans = job_hybrid.run_once(snapshot_time=sample_time)
    assert {(item.account_id, item.resource_type): (item.object_count, item.logical_bytes) for item in scans} == {
        ("acct-sql", "memory_nodes"): (100, hundred_mib),
        ("acct-sql", "skills"): (0, 0),
        ("acct-sql", "archives"): (1, 2048),
        ("acct-sql", "traces"): (2, len(mixed_state) + 256),
        (trace_only, "memory_nodes"): (0, 0),
        (trace_only, "skills"): (0, 0),
        (trace_only, "archives"): (0, 0),
        (trace_only, "traces"): (2, len(trace_state) + 512),
    }
