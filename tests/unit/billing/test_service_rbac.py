"""Unit tests for BillingService 3-role RBAC visibility, sanitization, exports, and audit."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime
from typing import Any

import pytest

from billing.agfs_store import AGFSBillingStore
from billing.calculator import CreditCalculator
from billing.collector import MeteringCollector
from billing.models import (
    BillingConfig,
    CreditUsageEvent,
    InternalCostEvent,
    MeterKey,
    StorageSnapshot,
    TokenKind,
)
from billing.quota import QuotaGuard
from billing.service import BillingService
from billing.store import FORBIDDEN_CUSTOMER_KEYS, floor_hour
from core.models import RequestContext, Role
from tests.unit.billing.test_agfs_store import FencedFakeAGFSClient


def _assert_no_forbidden_keys(obj: Any, path: str = "$") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert k.lower() not in FORBIDDEN_CUSTOMER_KEYS, f"Leaked {k!r} at {path}.{k}"
            _assert_no_forbidden_keys(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_forbidden_keys(item, f"{path}[{idx}]")


def test_billing_service_three_role_boundary_and_audit(tmp_path):
    store = AGFSBillingStore(client=FencedFakeAGFSClient(), mount_prefix="/local")
    calc = CreditCalculator(store=store)
    collector = MeteringCollector(store=store, calculator=calc, wal_fallback_dir=str(tmp_path / "wal"), start_worker=False)
    audit_records: list[dict[str, Any]] = []
    audit = type("_A", (), {"record": lambda self, acct, **kw: audit_records.append({"account_id": acct, **kw})})()
    svc = BillingService(
        config=BillingConfig(enabled=True, storage_backend="agfs"),
        store=store,
        calculator=calc,
        collector=collector,
        quota_guard=QuotaGuard(store=store, mode="shadow", cache_ttl_sec=0),
        audit_service=audit,
    )

    now = datetime.now(UTC)
    store.write_credit_events([
        CreditUsageEvent(
            account_id="acct-a", user_id="alice", session_id="@session", stage="after_turn",
            meter_key=MeterKey.OP_MEMORY_WRITE, input_units=2048, milli_credits=7000,
            idempotency_key="credit:a:1", occurred_at=now,
            metadata={"model": "gpt-4o-mini", "internal_cost_micros": 9999, "ok": True},
        ),
        CreditUsageEvent(
            account_id="acct-a", user_id="bob", stage="compose",
            meter_key=MeterKey.OP_MEMORY_SEARCH, input_units=1, milli_credits=1000,
            idempotency_key="credit:a:2", occurred_at=now,
        ),
        CreditUsageEvent(
            account_id="acct-b", user_id="charlie", stage="after_turn",
            meter_key=MeterKey.OP_MEMORY_WRITE, input_units=1024, milli_credits=6000,
            idempotency_key="credit:b:1", occurred_at=now,
        ),
    ])
    store.write_internal_cost_events([
        InternalCostEvent(
            account_id="acct-a", user_id="alice", stage="after_turn", provider="openai",
            model="gpt-4o-mini", token_kind=TokenKind.LLM_INPUT, tokens=50_000,
            internal_cost_micros=7500, idempotency_key="cost:a:1", occurred_at=now,
        )
    ])
    store.write_storage_snapshots([
        StorageSnapshot(
            account_id="acct-a", snapshot_hour=floor_hour(now), resource_type="memory_nodes",
            logical_bytes=4096, object_count=2, milli_credits=50,
        )
    ])

    member = RequestContext("acct-a", "alice", "a1", "s1", "t1", role=Role.MEMBER)
    admin = RequestContext("acct-a", "admin-a", "a1", "s1", "t2", role=Role.ADMIN)
    root = RequestContext("acct-a", "root", "a1", "s1", "t3", role=Role.ROOT)

    # MEMBER sees only own credits, denied storage/other user/other account/ROOT
    m_sum = svc.get_summary(member)
    assert m_sum["total_milli_credits"] == 7000
    _assert_no_forbidden_keys(m_sum)
    with pytest.raises(PermissionError):
        svc.get_summary(member, user_id="bob")
    with pytest.raises(PermissionError):
        svc.get_storage(member)
    with pytest.raises(PermissionError):
        svc.get_cost_margin(member)

    # ADMIN sees tenant summary/storage/export with zero leaked keys, denied other account & ROOT
    a_sum = svc.get_summary(admin)
    assert a_sum["total_milli_credits"] == 8050
    _assert_no_forbidden_keys(a_sum)
    _assert_no_forbidden_keys(svc.get_usage(admin, granularity="raw"))
    statement, _, _ = svc.export_statement(admin)
    events = statement["events"]
    assert statement["event_count"] == len(events) == 3
    assert sum(row["milli_credits"] for row in events) == statement["summary"]["total_milli_credits"] == 8050
    assert [(row["resource_type"], row["milli_credits"]) for row in events if row["stage"] == "storage_snapshot"] == [
        ("memory_nodes", 50),
    ]
    assert [row["session_id"] for row in events if row.get("user_id") == "alice"] == ["@session"]
    _assert_no_forbidden_keys(statement)

    csv_body, ctype, _ = svc.export_statement(admin, fmt="csv")
    assert "text/csv" in ctype
    reader = csv.DictReader(io.StringIO(csv_body))
    assert reader.fieldnames and all(c.lower() not in FORBIDDEN_CUSTOMER_KEYS for c in reader.fieldnames)
    rows = list(reader)
    assert len(rows) == 3 and sum(int(row["milli_credits"]) for row in rows) == 8050
    assert [row["session_id"] for row in rows if row["user_id"] == "alice"] == ["'@session"]
    assert [row["milli_credits"] for row in rows if row["stage"] == "storage_snapshot"] == ["50"]

    for ctx, filters in ((member, {}), (admin, {"user_id": "alice"})):
        scoped, _, _ = svc.export_statement(ctx, **filters)
        assert scoped["event_count"] == 1
        assert scoped["summary"]["total_milli_credits"] == 7000
        assert [(row["user_id"], row["milli_credits"]) for row in scoped["events"]] == [("alice", 7000)]
    with pytest.raises(PermissionError):
        svc.get_summary(admin, account_id="acct-b")
    with pytest.raises(PermissionError):
        svc.get_cost_margin(admin)

    # ROOT accesses cross-account, cost-margin, rate-card publish (audited), reconcile
    assert svc.get_summary(root, account_id="acct-b")["total_milli_credits"] == 6000
    cm = svc.get_cost_margin(root, group_by="account")
    assert cm["totals"]["internal_cost_micros"] == 7500
    pub = svc.publish_rate_cards(root, [{"card_kind": "credit_rule", "meter_key": MeterKey.OP_MEMORY_READ, "base_milli_credits": 200}])
    assert pub["version"] == 2
    assert any(r["action"] == "billing.rate_card.published" for r in audit_records)
    assert svc.reconcile(root, account_id="acct-a")["accounts_reconciled"] == 1

    adjustment = {
        "entry_type": "grant", "delta_milli_credits": 2500,
        "idempotency_key": "grant:a:opening", "note": "opening credits",
    }
    granted = svc.adjust_credits(root, "acct-a", **adjustment)
    retried = svc.adjust_credits(root, "acct-a", **adjustment)
    assert retried["entry"] == granted["entry"]
    assert retried["subscription"]["milli_credit_balance"] == 2500
    wallet_audits = [r["details"] for r in audit_records if r["action"] == "billing.credits.grant"]
    assert wallet_audits == [{
        "ledger_id": granted["entry"]["ledger_id"], "delta_milli_credits": 2500, "balance_after": 2500,
    }]
    assert svc.get_quota(member) == {
        "action": "allow", "mode": "shadow", "warning": False,
        "degraded_flags": {}, "reason": "shadow_mode",
    }
    assert svc.get_quota(admin)["balance_milli_credits"] == 2500
    svc.shutdown()
