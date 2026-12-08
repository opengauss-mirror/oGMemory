"""Contract tests for AGFSBillingStore core writes, concurrency, durability, and queries."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from billing.agfs_store import AGFSBillingStore
from billing.calculator import CreditCalculator
from billing.models import (
    AccountSubscription,
    BillingPlan,
    CreditLedgerEntry,
    CreditUsageEvent,
    InternalCostEvent,
    MeterKey,
    RateCardRule,
    StorageSnapshot,
    TokenKind,
)
from billing.store import floor_hour
from billing.trace_state import trace_event_scope, trace_id_hash
from fs.agfs_adapter.client import NativeAGFSHTTPError


class FakeAGFSClient:
    """Thread-safe in-memory AGFS client supporting mkdir, read, write, mv, rm, ls."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._files: dict[str, bytes] = {}
        self._dirs: set[str] = {"/"}
        self.write_paths: list[str] = []
        self.write_sizes: list[tuple[str, int]] = []
        self.read_sizes: list[tuple[str, int]] = []
        self.mv_ops: list[tuple[str, str]] = []
        self.fail_once_predicate: Any = None

    def _norm(self, path: str) -> str:
        return "/" + str(path or "").strip("/")

    def _maybe_fail(self, op: str, path: str) -> None:
        if self.fail_once_predicate is not None and self.fail_once_predicate(op, path):
            self.fail_once_predicate = None
            raise OSError(f"injected {op} failure for {path}")

    def mkdir(self, path: str) -> None:
        p = self._norm(path)
        with self._lock:
            cur = ""
            for seg in (s for s in p.split("/") if s):
                cur = f"{cur}/{seg}"
                self._dirs.add(cur)

    def write(self, path: str, data: bytes) -> None:
        p = self._norm(path)
        self._maybe_fail("write", p)
        parent = p.rsplit("/", 1)[0] or "/"
        with self._lock:
            self.mkdir(parent)
            self._files[p] = bytes(data)
            self.write_paths.append(p)
            self.write_sizes.append((p, len(data)))

    def read(self, path: str) -> bytes:
        p = self._norm(path)
        with self._lock:
            if p not in self._files:
                self.read_sizes.append((p, 0))
                raise FileNotFoundError(p)
            raw = self._files[p]
            self.read_sizes.append((p, len(raw)))
            return raw

    def mv(self, src: str, dst: str) -> None:
        s, d = self._norm(src), self._norm(dst)
        self._maybe_fail("mv", d)
        parent = d.rsplit("/", 1)[0] or "/"
        with self._lock:
            if s not in self._files:
                raise FileNotFoundError(s)
            self.mkdir(parent)
            self._files[d] = self._files.pop(s)
            self.mv_ops.append((s, d))

    def rm(self, path: str) -> None:
        p = self._norm(path)
        with self._lock:
            self._files.pop(p, None)

    def ls(self, path: str) -> list[dict[str, Any]]:
        p = self._norm(path).rstrip("/")
        prefix = f"{p}/" if p else "/"
        with self._lock:
            if p and p not in self._dirs and not any(k.startswith(prefix) for k in self._files):
                raise FileNotFoundError(p)
            entries: dict[str, dict[str, Any]] = {}
            for d in self._dirs:
                if d.startswith(prefix) and d != p:
                    rest = d[len(prefix):]
                    if "/" not in rest and rest:
                        entries[rest] = {"name": rest, "isDir": True, "size": 0}
            for fpath, content in self._files.items():
                if fpath.startswith(prefix):
                    rest = fpath[len(prefix):]
                    if "/" not in rest and rest:
                        entries[rest] = {"name": rest, "isDir": False, "size": len(content)}
                    elif "/" in rest:
                        child_dir = rest.split("/", 1)[0]
                        entries.setdefault(child_dir, {"name": child_dir, "isDir": True, "size": 0})
            return [entries[k] for k in sorted(entries)]


class FencedFakeAGFSClient(FakeAGFSClient):
    def stat(self, path: str) -> dict[str, Any]:
        p = self._norm(path)
        with self._lock:
            if p in self._dirs or p in self._files:
                return {"isDir": p in self._dirs, "meta": {"Name": "localfs"}}
        raise NativeAGFSHTTPError("path not found", status_code=404)

    def read(self, path: str) -> bytes:
        try:
            return super().read(path)
        except FileNotFoundError as exc:
            raise NativeAGFSHTTPError("path not found", status_code=404) from exc

    def mv(self, src: str, dst: str) -> None:
        s, d = self._norm(src), self._norm(dst)
        with self._lock:
            if s not in self._dirs:
                super().mv(src, dst)
                return
            if d in self._dirs or d in self._files:
                raise NativeAGFSHTTPError("file exists", status_code=409)
            for name in tuple(self._files):
                if name.startswith(s + "/"):
                    self._files[d + name[len(s):]] = self._files.pop(name)
            moving = {name for name in self._dirs if name == s or name.startswith(s + "/")}
            self._dirs.difference_update(moving)
            self._dirs.update(d + name[len(s):] for name in moving)

    def rm(self, path: str, *, recursive: bool = False) -> None:
        if not recursive:
            super().rm(path)
            return
        p = self._norm(path)
        with self._lock:
            if p not in self._dirs:
                raise NativeAGFSHTTPError("path not found", status_code=404)
            for name in tuple(self._files):
                if name.startswith(p + "/"):
                    del self._files[name]
            self._dirs.difference_update(name for name in tuple(self._dirs) if name == p or name.startswith(p + "/"))


def test_agfs_trace_projection_hydrates_and_reuses_across_hours():
    client = FencedFakeAGFSClient()
    store = AGFSBillingStore(client=client)
    account = "acct-old-trace"
    now = datetime(2026, 6, 15, 10, 30, tzinfo=UTC)
    old_event = CreditUsageEvent(
        account_id=account, stage="writer", meter_key=MeterKey.OP_TRACE_INGEST,
        input_units=50, milli_credits=1000, idempotency_key="legacy-traces", occurred_at=now,
        metadata={"trace_event_ids": ["old-trace"]},
    )
    raw_path = store._credit_events_path(account, "2026-06-15")
    client.write(raw_path + ".bak", (json.dumps(old_event.to_dict()) + "\n").encode())
    old_hash, new_hash = trace_id_hash("old-trace"), trace_id_hash("new-trace")
    new_event = CreditUsageEvent(
        account_id=account, stage="writer", meter_key=MeterKey.OP_TRACE_INGEST,
        input_units=1, milli_credits=1000, idempotency_key="new-traces", occurred_at=now + timedelta(hours=1),
        metadata={"trace_id_hashes": [new_hash]},
    )
    old_scope, new_scope = trace_event_scope(old_event), trace_event_scope(new_event)

    def price(seen, totals):
        assert seen == {old_hash}
        assert totals == {old_scope: {1: (50, 1000)}}
        return [new_event]

    assert store.write_trace_events(account, {old_hash, new_hash}, {old_scope, new_scope}, price) == 1

    def already_priced(seen, totals):
        assert seen == {old_hash, new_hash}
        assert totals == {new_scope: {1: (1, 1000)}}
        return [replace(new_event, event_id="retry-event", occurred_at=new_event.occurred_at + timedelta(minutes=1))]

    reopened = AGFSBillingStore(client=client)
    assert reopened.write_trace_events(account, {old_hash, new_hash}, {new_scope}, already_priced) == 0
    assert [row["event_id"] for row in reopened._read_jsonl(raw_path)] == [old_event.event_id, new_event.event_id]


def test_agfs_recovers_priced_batch_across_day_shards():
    client = FencedFakeAGFSClient()
    store = AGFSBillingStore(client=client)
    account = "trace-midnight"
    now = datetime(2026, 6, 30, 23, 59, tzinfo=UTC)
    events = [
        CreditUsageEvent(
            account_id=account, stage="writer", meter_key=MeterKey.OP_TRACE_INGEST,
            input_units=75, milli_credits=1000 * (index + 1), rate_card_version=index + 1,
            idempotency_key=f"trace-{index}", occurred_at=now + timedelta(minutes=index),
            metadata={"trace_id_hashes": [trace_id_hash(str(index))]},
        )
        for index in range(2)
    ]
    first_day, second_day = (store._credit_events_path(account, day) for day in ("2026-06-30", "2026-07-01"))
    hashes, scopes = {trace_id_hash(str(i)) for i in range(2)}, {trace_event_scope(item) for item in events}
    client.fail_once_predicate = lambda op, path: op == "mv" and path == second_day
    with suppress(OSError):
        store.write_trace_events(account, hashes, scopes, lambda *_: events)
    assert store._read_jsonl(first_day) == [events[0].to_dict()]
    assert not store._read_jsonl(second_day)
    journal = store._read_json_strict(store._pending_path(account))
    assert list(journal["credit_appends"]) == ["2026-06-30", "2026-07-01"]

    def after_recovery(seen, totals):
        assert seen == hashes
        assert totals == {trace_event_scope(event): {event.rate_card_version: (75, event.milli_credits)} for event in events}
        return []

    reopened = AGFSBillingStore(client=client)
    assert reopened.write_trace_events(account, hashes, scopes, after_recovery) == 0
    assert reopened._read_jsonl(first_day) + reopened._read_jsonl(second_day) == [event.to_dict() for event in events]
    assert reopened._read_json_strict(reopened._pending_path(account)) == {}


def test_agfs_independent_account_registrations_keep_legacy_discovery():
    class OverlappingClient(FencedFakeAGFSClient):
        gate = threading.Barrier(2, timeout=5)

        def mv(self, src: str, dst: str) -> None:
            if dst.endswith(("/registered.json", "/accounts_index.json")):
                self.gate.wait()
            super().mv(src, dst)

    client = OverlappingClient()
    first, second = AGFSBillingStore(client=client), AGFSBillingStore(client=client)
    client.write(first._accounts_index_path(), b'{"accounts":["legacy-account"]}')
    with ThreadPoolExecutor(2) as pool:
        left = pool.submit(first._register_accounts, {"first-new-account"})
        right = pool.submit(second._register_accounts, {"second-new-account"})
        left.result(timeout=8)
        right.result(timeout=8)
    assert first.list_known_accounts() == ["first-new-account", "legacy-account", "second-new-account"]


def test_agfs_core_idempotent_writes_storage_delta_and_unicode_separators():
    client = FakeAGFSClient()
    store = AGFSBillingStore(client=client, mount_prefix="/local")
    now = datetime(2026, 6, 15, 10, 30, 0, tzinfo=UTC)

    # U+2028 / U+2029 inside fields must survive write, read, and subsequent append intact.
    ev1 = CreditUsageEvent(
        account_id="acct-a", user_id="alice\u2028one", stage="after_turn",
        meter_key=MeterKey.OP_MEMORY_WRITE, input_units=2048, milli_credits=7000,
        idempotency_key="credit:acct-a:write:1", occurred_at=now,
        metadata={"note": "line1\u2028line2\u2029end"},
    )
    ev2 = CreditUsageEvent(
        account_id="acct-a", user_id="bob\u2029two", stage="after_turn",
        meter_key=MeterKey.OP_MEMORY_READ, input_units=1, milli_credits=100,
        idempotency_key="credit:acct-a:read:2", occurred_at=now,
    )
    assert store.write_credit_events([ev1]) == 1
    assert store.write_credit_events([ev1]) == 0
    assert store.write_credit_events([ev2]) == 1
    rows = store._read_credit_events_range_unlocked("acct-a", now - timedelta(minutes=1), now + timedelta(minutes=1))
    assert len(rows) == 2
    assert rows[0]["user_id"] == "alice\u2028one" and rows[0]["metadata"]["note"] == "line1\u2028line2\u2029end"
    assert rows[1]["user_id"] == "bob\u2029two"
    # Atomic swap never writes directly to final .jsonl/.json target paths (always writes .tmp-* then mv).
    assert all(".tmp-" in p for p in client.write_paths)
    assert any(dst.endswith("2026-06-15.jsonl") and ".tmp-" in src for src, dst in client.mv_ops)

    cost = InternalCostEvent(
        account_id="acct-a", stage="after_turn", provider="openai", model="gpt-4o-mini",
        token_kind=TokenKind.LLM_INPUT, tokens=10_000, internal_cost_micros=1500,
        idempotency_key="cost:acct-a:1", occurred_at=now,
    )
    assert store.write_internal_cost_events([cost]) == 1
    assert store.write_internal_cost_events([cost]) == 0

    hour = floor_hour(now)
    assert store.write_storage_snapshots([
        StorageSnapshot(account_id="acct-a", snapshot_hour=hour, resource_type="memory_nodes", logical_bytes=1024, object_count=2, milli_credits=100)
    ]) == 1
    assert store.write_storage_snapshots([
        StorageSnapshot(account_id="acct-a", snapshot_hour=hour, resource_type="memory_nodes", logical_bytes=4096, object_count=6, milli_credits=150)
    ]) == 1
    rollups = store._read_rollups_unlocked("acct-a", "hour", hour - timedelta(hours=1), hour + timedelta(hours=1))
    assert sum(r["total_milli_credits"] for r in rollups if r["meter_key"] == MeterKey.STORAGE_MEMORY) == 150
    assert sum(r["total_input_units"] for r in rollups if r["meter_key"] == MeterKey.STORAGE_MEMORY) == 4096
    assert store._read_storage_snapshots_range_unlocked("acct-a", hour + timedelta(minutes=1), hour + timedelta(minutes=30)) == []


def test_agfs_crash_recovery_day_rollup_and_mv_rollback():
    client = FakeAGFSClient()
    store = AGFSBillingStore(client=client, mount_prefix="/local")
    t1 = datetime(2026, 6, 15, 10, 30, 0, tzinfo=UTC)
    hour = floor_hour(t1)

    # 1. Inject day-rollup failure on credit write -> retry recovers day rollup with exact 7000 (no double-count).
    ev = CreditUsageEvent(
        account_id="acct-rec", user_id="u1", stage="s", meter_key=MeterKey.OP_MEMORY_WRITE,
        input_units=10, milli_credits=7000, idempotency_key="k-rec-1", occurred_at=t1,
    )
    client.fail_once_predicate = lambda op, p: op == "mv" and "/rollups/day/" in p and not p.endswith(".bak")
    with pytest.raises(OSError, match="injected mv failure"):
        store.write_credit_events([ev])
    assert store.write_credit_events([ev]) == 0
    hr = store._read_rollups_unlocked("acct-rec", "hour", hour, hour + timedelta(hours=1))
    dy = store._read_rollups_unlocked("acct-rec", "day", hour, hour + timedelta(hours=1))
    assert sum(r["total_milli_credits"] for r in hr) == 7000
    assert sum(r["total_milli_credits"] for r in dy) == 7000

    # 2. Inject day-rollup failure on storage snapshot -> retry recovers day rollup with exact 7000.
    snap = StorageSnapshot(
        account_id="acct-snap", snapshot_hour=hour, resource_type="memory_nodes",
        logical_bytes=2048, object_count=4, milli_credits=7000,
    )
    client.fail_once_predicate = lambda op, p: op == "mv" and "/rollups/day/" in p and not p.endswith(".bak")
    with pytest.raises(OSError, match="injected mv failure"):
        store.write_storage_snapshots([snap])
    assert store.write_storage_snapshots([snap]) == 1
    s_hr = store._read_rollups_unlocked("acct-snap", "hour", hour, hour + timedelta(hours=1))
    s_dy = store._read_rollups_unlocked("acct-snap", "day", hour, hour + timedelta(hours=1))
    assert sum(r["total_milli_credits"] for r in s_hr) == 7000
    assert sum(r["total_milli_credits"] for r in s_dy) == 7000

    # 3. Inject mv(tmp, path) failure on existing file -> .bak is restored cleanly.
    idx_path = store._accounts_index_path()
    before = client.read(idx_path)
    client.fail_once_predicate = lambda op, p: op == "mv" and p == idx_path
    with pytest.raises(OSError, match="injected mv failure"):
        store._write_json(idx_path, {"accounts": ["broken"]})
    assert client.read(idx_path) == before

    # 4. .bak-only day shard after interrupted swap is enumerated and recovered into day rollups.
    ev_path = store._credit_events_path("acct-rec", "2026-06-15")
    client.mv(ev_path, ev_path + ".bak")
    client.rm(store._day_rollup_path("acct-rec", "2026-06"))
    store._record_pending_unlocked("acct-rec", days={"2026-06-15"}, months={"2026-06"}, namespaces={"credit"})
    dy_bak = store._read_rollups_unlocked("acct-rec", "day", hour, hour + timedelta(hours=1))
    assert sum(r["total_milli_credits"] for r in dy_bak) == 7000

    # 5. Corrupt or 0-byte primary + valid .bak: failed replacement preserves valid .bak.
    for bad_primary in (b'{"broken":', b""):
        client.write(ev_path, bad_primary)
        client.fail_once_predicate = lambda op, p: op == "mv" and p == ev_path
        with pytest.raises(OSError, match="injected mv failure"):
            store._append_jsonl(ev_path, [{"event_id": "new"}])
        recovered = store._read_jsonl(ev_path)
        assert len(recovered) == 1 and recovered[0]["milli_credits"] == 7000

    # 6. Corrupt OR missing hour/day rollup without .bak: write & read both rebuild full totals without double-count.
    client.write(ev_path, client.read(ev_path + ".bak"))
    client.rm(ev_path + ".bak")
    client.write(store._hour_rollup_path("acct-rec", "2026-06-15"), b"{corrupt")
    client.rm(store._day_rollup_path("acct-rec", "2026-06"))
    ev_more = CreditUsageEvent(account_id="acct-rec", user_id="u1", stage="s", meter_key=MeterKey.OP_MEMORY_WRITE, input_units=1, milli_credits=100, idempotency_key="k-rec-2", occurred_at=t1)
    assert store.write_credit_events([ev_more]) == 1
    assert sum(r["total_milli_credits"] for r in store._read_rollups_unlocked("acct-rec", "hour", hour, hour + timedelta(hours=1))) == 7100
    assert sum(r["total_milli_credits"] for r in store._read_rollups_unlocked("acct-rec", "day", hour, hour + timedelta(hours=1))) == 7100
    client.rm(store._hour_rollup_path("acct-rec", "2026-06-15"))
    assert sum(r["total_milli_credits"] for r in store._read_rollups_unlocked("acct-rec", "hour", hour, hour + timedelta(hours=1))) == 7100


def test_agfs_idempotency_namespaces_cross_day_self_heal_and_o1_lookup():
    client = FakeAGFSClient()
    store = AGFSBillingStore(client=client, mount_prefix="/local")
    t1, t2 = datetime(2026, 6, 15, 10, 0, tzinfo=UTC), datetime(2026, 6, 16, 10, 0, tzinfo=UTC)

    def _cev(key: str, dt: datetime, *, user: str = "u", agent: str = "", milli: int = 100) -> CreditUsageEvent:
        return CreditUsageEvent(account_id="acct-ns", user_id=user, agent_id=agent, stage="s", meter_key=MeterKey.OP_MEMORY_READ, input_units=1, milli_credits=milli, idempotency_key=key, occurred_at=dt)

    i_ev = InternalCostEvent(account_id="acct-ns", stage="s", provider="openai", model="gpt-4o", token_kind=TokenKind.LLM_INPUT, tokens=100, internal_cost_micros=50, idempotency_key="shared-key-1", occurred_at=t1)
    assert store.write_credit_events([_cev("shared-key-1", t1, user="u|a", agent="b"), _cev("unique-key-2", t1, user="u", agent="a|b", milli=200)]) == 2
    assert store.write_internal_cost_events([i_ev]) == 1

    # Root-node deletion, corrupt leaf, or failed D1 marker write -> D2 replay still deduplicates.
    client.rm(store._idempotency_path("acct-ns", "shared-key-1", "credit"))
    assert store.write_credit_events([_cev("shared-key-1", t2, user="u|a", agent="b")]) == 0
    client.write(store._idempotency_path("acct-ns", "unique-key-2", "credit"), b"{corrupt")
    assert store.write_credit_events([_cev("unique-key-2", t2, user="u", agent="a|b", milli=200)]) == 0
    client.fail_once_predicate = lambda op, p: op == "mv" and "/idempotency/credit/" in p
    with pytest.raises(OSError, match="injected mv failure"):
        store.write_credit_events([_cev("fail-idem-key", t1, milli=300)])
    assert store.write_credit_events([_cev("fail-idem-key", t2, milli=300)]) == 0
    assert len(store._read_credit_events_range_unlocked("acct-ns", t1, t2)) == 3

    # Write 60 keys across 10 days to force multi-level radix-trie splitting (>16 leaf cap).
    for i in range(60):
        assert store.write_credit_events([_cev(f"hist-key-{i}", t1 + timedelta(days=2 + (i % 10)), milli=10)]) == 1
    root_node = store._read_json(store._idempotency_node_path("acct-ns", "", "credit"), {})
    assert root_node.get("t") == "B"

    # Delete ONLY a single child leaf (keeping root branch intact!) -> cross-day replay still deduplicates.
    leaf_path = store._idempotency_path("acct-ns", "shared-key-1", "credit")
    assert not leaf_path.endswith("n_root.json")
    client.rm(leaf_path)
    assert store.write_credit_events([_cev("shared-key-1", t2, user="u|a", agent="b")]) == 0

    # Writing 10 new keys on day 15 reads ZERO historical credit_events files and bounded O(log N) bytes.
    r0, w0 = len(client.read_sizes), len(client.write_sizes)
    for j in range(10):
        assert store.write_credit_events([_cev(f"new-key-{j}", t1 + timedelta(days=15), milli=10)]) == 1
    hist_ev_reads = [p for p, _ in client.read_sizes[r0:] if "/credit_events/" in p and "2026-06-30" not in p]
    idem_r = sum(sz for p, sz in client.read_sizes[r0:] if "/idempotency/credit/" in p)
    idem_w = sum(sz for p, sz in client.write_sizes[w0:] if "/idempotency/credit/" in p)
    assert hist_ev_reads == [] and idem_r <= 20_000 and idem_w <= 20_000


def test_agfs_concurrent_multi_tenant_writes():
    client = FakeAGFSClient()
    store = AGFSBillingStore(client=client, mount_prefix="/local")
    now, errors = datetime(2026, 6, 15, 12, 0, tzinfo=UTC), []

    def _worker(idx: int) -> None:
        try:
            acct = f"tenant-{idx}"
            store.write_credit_events([
                CreditUsageEvent(account_id=acct, user_id=f"u-{idx}", stage="compose", meter_key=MeterKey.OP_MEMORY_SEARCH, input_units=1, milli_credits=1000, idempotency_key=f"credit:{acct}:s:{i}", occurred_at=now)
                for i in range(10)
            ])
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors and sorted(store.list_known_accounts()) == [f"tenant-{i}" for i in range(4)]


def test_agfs_queries_cost_margin_reconcile_and_ledger():
    client = FakeAGFSClient()
    store = AGFSBillingStore(client=client, mount_prefix="/local")
    _ = CreditCalculator(store=store)
    assert len(store.list_rate_cards(active_only=True)) > 0

    hour = floor_hour(datetime(2026, 6, 15, 14, 0, 0, tzinfo=UTC))
    store.write_credit_events([
        CreditUsageEvent(account_id="acct-s", user_id="alice", agent_id="a1", session_id="s1", stage="after_turn", meter_key=MeterKey.OP_MEMORY_WRITE, input_units=1024, milli_credits=6000, idempotency_key="credit:acct-s:w1", occurred_at=hour + timedelta(minutes=10)),
        CreditUsageEvent(account_id="acct-s", user_id="bob", agent_id="a2", session_id="s2", stage="compose", meter_key=MeterKey.OP_MEMORY_SEARCH, input_units=1, milli_credits=1000, idempotency_key="credit:acct-s:s1", occurred_at=hour + timedelta(minutes=15)),
        CreditUsageEvent(account_id="acct-s", user_id="bob", agent_id="a2", session_id="s2", stage="compose", meter_key=MeterKey.OP_MEMORY_READ, input_units=1, milli_credits=200, idempotency_key="credit:acct-s:prev", occurred_at=hour - timedelta(minutes=30)),
    ])
    store.write_internal_cost_events([
        InternalCostEvent(account_id="acct-s", stage="after_turn", provider="openai", model="gpt-4o-mini", token_kind=TokenKind.LLM_INPUT, tokens=10_000, internal_cost_micros=1500, idempotency_key="cost:acct-s:c1", occurred_at=hour + timedelta(minutes=10))
    ])
    store.write_storage_snapshots([
        StorageSnapshot(account_id="acct-s", owner_space="u:a", snapshot_hour=hour, resource_type="memory_nodes", logical_bytes=2048, object_count=1, milli_credits=100),
        StorageSnapshot(account_id="acct-s", owner_space="u:b", snapshot_hour=hour, resource_type="memory_nodes", logical_bytes=2048, object_count=1, milli_credits=50),
    ])

    start, end = hour, hour + timedelta(hours=2)
    assert store.query_summary("acct-s", start=start, end=end)["total_milli_credits"] == 7150
    assert store.query_summary("acct-s", start=start, end=end, user_id="alice")["total_milli_credits"] == 6000
    assert store.query_summary("acct-s", start=hour + timedelta(minutes=12), end=end)["total_milli_credits"] == 1000

    # Keyset pagination on raw usage & exact boundary on hour/day usage (excludes 13:30 and 14:10).
    p1 = store.query_usage("acct-s", start=start, end=end, granularity="raw", limit=1)
    assert p1["truncated"] is True and p1["next_cursor"]
    p2 = store.query_usage("acct-s", start=start, end=end, granularity="raw", limit=1, cursor=p1["next_cursor"])
    assert len(p2["events"]) == 1 and p2["events"][0]["event_id"] != p1["events"][0]["event_id"] and p2["truncated"] is False
    partial = store.query_usage("acct-s", start=hour + timedelta(minutes=12), end=hour + timedelta(minutes=30), granularity="hour")
    assert partial["total_milli_credits"] == 1000
    with pytest.raises(ValueError, match="invalid cursor"):
        store.query_usage("acct-s", granularity="raw", cursor="-1")
    with pytest.raises(ValueError, match="limit"):
        store.query_usage("acct-s", granularity="raw", limit=True)

    # Multi-owner_space latest storage aggregation + exact start boundary.
    st = store.query_storage("acct-s", start=start, end=end)
    assert st["total_storage_milli_credits"] == 150
    assert st["current"]["memory_nodes"]["owner_space"] == "*" and st["current"]["memory_nodes"]["logical_bytes"] == 4096

    # Cost margin + non-USD currency rejection.
    margin = store.query_cost_margin(start=start, end=end, group_by="account")
    assert margin["totals"]["billed_milli_credits"] == 7150 and margin["totals"]["internal_cost_micros"] == 1500
    store.write_internal_cost_events([
        InternalCostEvent(account_id="acct-eur", stage="s", provider="mistral", model="m", token_kind=TokenKind.LLM_INPUT, tokens=100, internal_cost_micros=2_000_000, currency="EUR", idempotency_key="cost:eur:1", occurred_at=hour + timedelta(minutes=10))
    ])
    with pytest.raises(ValueError, match="EUR"):
        store.query_cost_margin(account_id="acct-eur", start=start, end=end)

    # Bounded reconcile preserves unaffected 13:00 hour bucket & 2026-06-14 day bucket even when shards
    # are missing, and skips reading historical shards outside the bounded range.
    store.write_credit_events([
        CreditUsageEvent(account_id="acct-s", user_id="bob", agent_id="a2", session_id="s2", stage="compose", meter_key=MeterKey.OP_MEMORY_READ, input_units=1, milli_credits=50, idempotency_key="credit:acct-s:hist", occurred_at=hour - timedelta(days=35)),
        CreditUsageEvent(account_id="acct-s", user_id="bob", agent_id="a2", session_id="s2", stage="compose", meter_key=MeterKey.OP_MEMORY_READ, input_units=1, milli_credits=300, idempotency_key="credit:acct-s:prevday", occurred_at=hour - timedelta(days=1)),
    ])
    client.rm(store._hour_rollup_path("acct-s", "2026-06-15"))
    client.rm(store._day_rollup_path("acct-s", "2026-06"))
    r0 = len(client.read_sizes)
    assert store.reconcile_rollups(start=start, end=end, account_id="acct-s")["accounts_reconciled"] == 1
    assert [p for p, _ in client.read_sizes[r0:] if "/rollups/" in p and "2026-05" in p] == []
    hr_all = store._read_rollups_unlocked("acct-s", "hour", hour - timedelta(hours=1), hour + timedelta(hours=1))
    assert sum(r["total_milli_credits"] for r in hr_all if not r["meter_key"].startswith("internal.")) == 7350
    day_all = store._read_rollups_unlocked("acct-s", "day", hour - timedelta(days=1), hour + timedelta(days=1))
    assert sum(r["total_milli_credits"] for r in day_all if not r["meter_key"].startswith("internal.")) == 7650

    # Rate card publish: per-rule-key update preserves other v1 rules, duplicate batch rejected atomically.
    v2 = store.publish_rate_cards([RateCardRule(rate_card_id="default", version=1, card_kind="credit_rule", meter_key=MeterKey.OP_MEMORY_READ, base_milli_credits=250)])
    active = {(r.meter_key, r.version) for r in store.list_rate_cards(rate_card_id="default", card_kind="credit_rule", active_only=True)}
    assert (MeterKey.OP_MEMORY_READ, v2) in active and any(mk == MeterKey.OP_MEMORY_WRITE for mk, _ in active)
    with pytest.raises(ValueError, match="duplicate rate card rule"):
        store.publish_rate_cards([
            RateCardRule(rate_card_id="default", version=1, card_kind="credit_rule", meter_key=MeterKey.OP_MEMORY_READ, base_milli_credits=300, effective_from=hour),
            RateCardRule(rate_card_id="default", version=1, card_kind="credit_rule", meter_key=MeterKey.OP_MEMORY_READ, base_milli_credits=400, effective_from=hour + timedelta(hours=1)),
        ])

    # Plans, subscriptions (preserve balance & threshold=0), ledger crash recovery & keyset pagination.
    store.upsert_plan(BillingPlan(plan_id="pro", name="Pro", monthly_milli_credits=500_000))
    sub0 = store.upsert_subscription(AccountSubscription(account_id="acct-s", plan_id="pro", milli_credit_balance=100_000, alert_threshold_pct=0))
    assert sub0.alert_threshold_pct == 0 and sub0.milli_credit_balance == 100_000
    entry1 = CreditLedgerEntry(account_id="acct-s", idempotency_key="ledger:acct-s:1", entry_type="grant", delta_milli_credits=250_000, note="bonus", created_at=hour)
    saved1, sub1 = store.append_ledger_entry(entry1)
    saved2, sub2 = store.append_ledger_entry(entry1)
    assert saved1.balance_after == 350_000 and saved2.balance_after == 350_000
    assert sub1.milli_credit_balance == 350_000 and sub2.milli_credit_balance == 350_000
    # Updating webhook with stale balance=0 preserves DB balance 350_000.
    upd = store.upsert_subscription(AccountSubscription(account_id="acct-s", plan_id="pro", milli_credit_balance=0, alert_threshold_pct=0, webhook_url="https://hook.test"))
    assert upd.milli_credit_balance == 350_000 and upd.webhook_url == "https://hook.test" and upd.alert_threshold_pct == 0
    # Crash after ledger JSONL append & before subscription.json write self-heals balance without double-credit.
    entry2 = CreditLedgerEntry(account_id="acct-s", idempotency_key="ledger:acct-s:2", entry_type="topup", delta_milli_credits=50_000, note="topup", created_at=hour + timedelta(minutes=1))
    client.fail_once_predicate = lambda op, p: op == "mv" and p.endswith("subscription.json")
    with pytest.raises(OSError, match="injected mv failure"):
        store.append_ledger_entry(entry2)
    assert store.get_subscription("acct-s").milli_credit_balance == 400_000
    rec2, sub_after2 = store.append_ledger_entry(entry2)
    assert rec2.balance_after == 400_000 and sub_after2.milli_credit_balance == 400_000
    # Keyset pagination on ledger entries.
    lp1 = store.list_ledger_entries("acct-s", limit=1)
    assert lp1["truncated"] is True and lp1["entries"][0]["idempotency_key"] == "ledger:acct-s:2"
    lp2 = store.list_ledger_entries("acct-s", limit=1, cursor=lp1["next_cursor"])
    assert lp2["truncated"] is False and lp2["entries"][0]["idempotency_key"] == "ledger:acct-s:1"
    with pytest.raises(ValueError, match="invalid cursor"):
        store.list_ledger_entries("acct-s", cursor="-1")
    # Corrupted subscription.json raises instead of silently zeroing balance.
    client.write(store._subscription_path("acct-s"), b"{corrupt")
    with pytest.raises(ValueError, match="corrupted subscription"):
        store.upsert_subscription(AccountSubscription(account_id="acct-s", plan_id="pro", milli_credit_balance=0))


def test_agfs_ledger_validation_and_corrupt_marker_recovery():
    client = FakeAGFSClient()
    store = AGFSBillingStore(client=client, mount_prefix="/local")
    t10 = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    t09 = datetime(2026, 6, 15, 9, 0, tzinfo=UTC)

    # Empty / whitespace idempotency_key or ledger_id rejected before persistence.
    with pytest.raises(ValueError, match="idempotency_key"):
        store.append_ledger_entry(CreditLedgerEntry(account_id="acct-l", idempotency_key="  ", entry_type="topup", delta_milli_credits=100, created_at=t10))
    with pytest.raises(ValueError, match="ledger_id"):
        store.append_ledger_entry(CreditLedgerEntry(account_id="acct-l", ledger_id=" ", idempotency_key="k0", entry_type="topup", delta_milli_credits=100, created_at=t10))
    assert store.get_subscription("acct-l") is None

    # Duplicate ledger_id with different idempotency_key rejected even after ledger_id trie loss.
    e1, s1 = store.append_ledger_entry(CreditLedgerEntry(account_id="acct-l", ledger_id="lid-1", idempotency_key="k1", entry_type="topup", delta_milli_credits=100, created_at=t10))
    assert e1.balance_after == 100 and s1.milli_credit_balance == 100
    client.rm(store._idempotency_node_path("acct-l", "", "ledger_id"))
    with pytest.raises(ValueError, match="duplicate ledger_id"):
        store.append_ledger_entry(CreditLedgerEntry(account_id="acct-l", ledger_id="lid-1", idempotency_key="k2", entry_type="topup", delta_milli_credits=200, created_at=t10))

    # Backfilled earlier created_at (09:00 after 10:00) + corrupt pending marker recovers by _commit_seq (150, not 100).
    client.fail_once_predicate = lambda op, p: op == "mv" and p.endswith("subscription.json")
    with pytest.raises(OSError, match="injected mv failure"):
        store.append_ledger_entry(CreditLedgerEntry(account_id="acct-l", ledger_id="lid-2", idempotency_key="k2", entry_type="topup", delta_milli_credits=50, created_at=t09))
    client.write(store._pending_ledger_path("acct-l"), b"{corrupt")
    assert store.get_subscription("acct-l").milli_credit_balance == 150
    listed = store.list_ledger_entries("acct-l")["entries"]
    assert len(listed) == 2 and all("_commit_seq" not in row for row in listed)

    # Ambiguous corrupt pending marker (ledger row missing _commit_seq) raises and preserves fault state.
    store.append_ledger_entry(CreditLedgerEntry(account_id="acct-bad", ledger_id="b1", idempotency_key="bk1", entry_type="topup", delta_milli_credits=100, created_at=t10))
    lpath = store._ledger_path("acct-bad", "2026-06")
    raw_rows = [{k: v for k, v in r.items() if k != "_commit_seq"} for r in store._read_jsonl(lpath)]
    client.write(lpath, (json.dumps(raw_rows[0]) + "\n").encode("utf-8"))
    client.write(store._pending_ledger_path("acct-bad"), b"{corrupt")
    with pytest.raises(ValueError, match="corrupted pending ledger state"):
        store.get_subscription("acct-bad")
    assert client.read(store._pending_ledger_path("acct-bad")) == b"{corrupt"
    assert json.loads(client.read(store._subscription_path("acct-bad")).decode("utf-8"))["milli_credit_balance"] == 100

    # Corrupt target ledger shard raises BEFORE overwriting shard or touching balance (even with valid _ledger_seq).
    corrupt_shard = store._ledger_path("acct-l", "2026-06")
    orig_corrupt = client.read(corrupt_shard) + b"{broken-json\n"
    client.write(corrupt_shard, orig_corrupt)
    with pytest.raises(ValueError, match="corrupted ledger shard"):
        store.append_ledger_entry(CreditLedgerEntry(account_id="acct-l", ledger_id="lid-3", idempotency_key="k3", entry_type="topup", delta_milli_credits=50, created_at=t10))
    assert client.read(corrupt_shard) == orig_corrupt and store.get_subscription("acct-l").milli_credit_balance == 150

    # Multi-month ledger pagination prunes irrelevant months & stops early without reading older/newer shards.
    for mo, lid, mn in ((4, "m4", 0), (5, "m5a", 0), (5, "m5b", 1), (6, "m6a", 0), (6, "m6b", 1)):
        ts = datetime(2026, mo, 10, 12, mn, tzinfo=UTC)
        store.append_ledger_entry(CreditLedgerEntry(account_id="acct-pg", ledger_id=lid, idempotency_key=f"ik:{lid}", entry_type="topup", delta_milli_credits=10, created_at=ts))
    r0 = len(client.read_sizes)
    pg1 = store.list_ledger_entries("acct-pg", limit=1)
    assert pg1["entries"][0]["ledger_id"] == "m6b" and pg1["truncated"] is True
    assert [p for p, _ in client.read_sizes[r0:] if "/ledger/2026-04" in p or "/ledger/2026-05" in p] == []
    pg2 = store.list_ledger_entries("acct-pg", limit=1, cursor=pg1["next_cursor"])
    pg3 = store.list_ledger_entries("acct-pg", limit=1, cursor=pg2["next_cursor"])
    r1 = len(client.read_sizes)
    pg4 = store.list_ledger_entries("acct-pg", limit=1, cursor=pg3["next_cursor"])
    assert [pg2["entries"][0]["ledger_id"], pg3["entries"][0]["ledger_id"], pg4["entries"][0]["ledger_id"]] == ["m6a", "m5b", "m5a"]
    assert [p for p, _ in client.read_sizes[r1:] if "/ledger/2026-06" in p] == []

    # Raw usage pagination: tie-breaks on idempotency_key (including empty event_id) and sanitizes metadata.
    store.write_credit_events([
        CreditUsageEvent(event_id="dup-ev", account_id="acct-pg", stage="compose", meter_key=MeterKey.OP_MEMORY_READ, milli_credits=10, idempotency_key="ik-a", occurred_at=t10, metadata={"model": "gpt-4o", "tokens": 99, "internal_cost_micros": 500, "ok": 1}),
        CreditUsageEvent(event_id="dup-ev", account_id="acct-pg", stage="compose", meter_key=MeterKey.OP_MEMORY_READ, milli_credits=10, idempotency_key="ik-b", occurred_at=t10, metadata={"provider": "openai", "ok": 2}),
        CreditUsageEvent(event_id="", account_id="acct-pg", stage="compose", meter_key=MeterKey.OP_MEMORY_READ, milli_credits=10, idempotency_key="ik-e2", occurred_at=t09),
        CreditUsageEvent(event_id="", account_id="acct-pg", stage="compose", meter_key=MeterKey.OP_MEMORY_READ, milli_credits=10, idempotency_key="ik-e1", occurred_at=t09),
    ])
    ev_path = store._credit_events_path("acct-pg", "2026-06-15")
    client.write(ev_path, client.read(ev_path).replace(b'"ok":1', b'"ok":1,"model":"secret","tokens":7'))
    seen_keys, cur = [], None
    for _ in range(4):
        pg = store.query_usage("acct-pg", granularity="raw", limit=1, cursor=cur)
        ev = pg["events"][0]
        assert not (set(ev.get("metadata", {})) & {"model", "provider", "tokens", "internal_cost_micros"})
        seen_keys.append(ev["idempotency_key"])
        cur = pg["next_cursor"]
    assert seen_keys == ["ik-b", "ik-a", "ik-e2", "ik-e1"] and cur is None

    # Corrupt historical ledger shard blocks recovery index rebuild & preserves existing idempotency index + marker.
    old_m = store._ledger_path("acct-pg", "2026-05")
    client.write(old_m, b"{corrupt-old-month\n")
    client.fail_once_predicate = lambda op, p: op == "mv" and p.endswith("subscription.json")
    with pytest.raises(OSError, match="injected mv failure"):
        store.append_ledger_entry(CreditLedgerEntry(account_id="acct-pg", ledger_id="m6c", idempotency_key="ik:m6c", entry_type="topup", delta_milli_credits=10, created_at=t10))
    with pytest.raises(ValueError, match="corrupted ledger"):
        store.get_subscription("acct-pg")
    assert store._read_bytes(store._pending_ledger_path("acct-pg")) is not None
    assert store._idempotency_key_exists_unlocked("acct-pg", "ik:m5a", "ledger") is True
