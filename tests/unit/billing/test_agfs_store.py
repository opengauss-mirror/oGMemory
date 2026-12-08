"""Contract tests for AGFSBillingStore core writes, concurrency, durability, and queries."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from billing.agfs_store import AGFSBillingStore
from billing.models import CreditUsageEvent, InternalCostEvent, MeterKey, StorageSnapshot, TokenKind
from billing.store import floor_hour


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
