"""Native AGFS file-backed BillingStore with atomic mv swaps, sharded idempotency, and crash recovery."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from billing.agfs_query_store import _AGFSBillingQueryMixin
from billing.agfs_trace_state import BillingLeaseFS
from billing.models import (
    CreditUsageEvent,
    InternalCostEvent,
    MeterKey,
    StorageSnapshot,
    TokenKind,
    ensure_utc,
    iso_utc,
)
from billing.store import floor_day, floor_hour, sanitize_customer_payload
from billing.trace_state import (
    TracePricer,
    TraceTotals,
    select_new_trace_events,
    trace_event_hashes,
    trace_event_scope,
    update_trace_totals,
)

try:
    from pyagfs.exceptions import AGFSClientError
except ImportError:  # pragma: no cover

    class AGFSClientError(Exception):  # type: ignore[no-redef]
        pass


_MISSING, _CORRUPT, _TRIE_LEAF_MAX = object(), object(), 16

def _account_hash(account_id: str) -> str: return hashlib.sha256(account_id.encode("utf-8")).hexdigest()
def _idem_hash(key: str) -> str: return hashlib.sha256(key.encode("utf-8")).hexdigest()
def _date_key(dt: datetime) -> str: return ensure_utc(dt).strftime("%Y-%m-%d")
def _month_key(dt: datetime) -> str: return ensure_utc(dt).strftime("%Y-%m")
def _group_field_name(group_by: str) -> str:
    return {"meter": "meter_key", "stage": "stage", "user": "user_id", "agent": "agent_id", "session": "session_id"}[group_by]
def _snapshot_units(resource_type: str, object_count: int, logical_bytes: int) -> int:
    return int(object_count) if resource_type == "vector_index" else int(logical_bytes)

def _iter_dates(start: datetime, end: datetime) -> list[str]:
    cur, stop, keys = ensure_utc(start).date(), ensure_utc(end).date(), []
    while cur <= stop:
        keys.append(cur.isoformat())
        cur += timedelta(days=1)
    return keys

def _iter_months(start: datetime, end: datetime) -> list[str]:
    cur, stop, months = ensure_utc(start).date().replace(day=1), ensure_utc(end).date().replace(day=1), []
    while cur <= stop:
        months.append(cur.strftime("%Y-%m"))
        cur = cur.replace(year=cur.year + 1, month=1) if cur.month == 12 else cur.replace(month=cur.month + 1)
    return months


class AGFSBillingStore(_AGFSBillingQueryMixin):
    """Native AGFS implementation of :class:`billing.store.BillingStore`."""

    def __init__(self, *, client: Any, mount_prefix: str = "/local", ensure_dirs: bool = True) -> None:
        self._client = client
        self._mount_prefix = mount_prefix.rstrip("/")
        self._lock = threading.RLock()
        self._config_lock = threading.RLock()
        self._account_locks_guard = threading.Lock()
        self._account_locks: dict[str, threading.RLock] = {}
        self._root = f"{self._mount_prefix}/.ogmemory/billing-store"
        self._config_dir = f"{self._root}/config"
        self._accounts_dir = f"{self._root}/accounts"
        if ensure_dirs:
            self._mkdir_p(self._config_dir)
            self._mkdir_p(self._accounts_dir)
        stat = getattr(client, "stat", None) if ensure_dirs else None
        mount_type = (stat(self._accounts_dir).get("meta") or {}).get("Name") if callable(stat) else None
        self._lease_fs = BillingLeaseFS(client, mount_prefix) if mount_type == "localfs" else None
        self._active_lease = threading.local()

    @property
    def supports_trace_accounting(self) -> bool:
        return self._lease_fs is not None

    @contextmanager
    def _account_lock(self, account_id: str):
        with self._account_locks_guard:
            lock = self._account_locks.get(account_id)
            if lock is None:
                lock = threading.RLock()
                self._account_locks[account_id] = lock
        with lock:
            active = getattr(self._active_lease, "accounts", {})
            root = self._account_dir(account_id)
            if self._lease_fs is None or root in active:
                yield
                return
            with self._lease_fs.account_lease(account_id) as lease:
                active[root] = lease
                self._active_lease.accounts = active
                try:
                    yield
                finally:
                    del active[root]

    @contextmanager
    def _pricing_config_lock(self):
        with self._config_lock:
            if self._lease_fs is None or getattr(self._active_lease, "pricing_config", None) is not None:
                yield
                return
            with self._lease_fs.pricing_config_lease() as lease:
                self._active_lease.pricing_config = lease
                try:
                    yield
                finally:
                    del self._active_lease.pricing_config

    @contextmanager
    def _pricing_config_read_lock(self):
        with self._config_lock:
            if self._lease_fs is None or not self._lease_fs.pricing_config_locked():
                yield
                return
            with self._pricing_config_lock():
                yield

    def _stream_lease(self, path: str):
        if path in (self._plans_path(), self._rate_cards_path()):
            return getattr(self._active_lease, "pricing_config", None)
        for root, lease in getattr(self._active_lease, "accounts", {}).items():
            if path.startswith(root + "/"):
                parts = path[len(root) + 1:].split("/")
                if parts[0] in {
                    "credit_events", "internal_cost_events", "storage_snapshots", "rollups",
                    "trace_scopes", "_pending.json", "registered.json", "subscription.json",
                    "ledger", "_pending_ledger.json",
                } or (
                    parts[0] == "idempotency" and parts[1] in {"credit", "cost", "trace", "ledger", "ledger_id"}
                ):
                    return lease
        return None

    # Low-level AGFS I/O helpers (mirrors AGFSTraceEventStore conventions)

    @staticmethod
    def _is_missing(exc: Exception) -> bool:
        if isinstance(exc, FileNotFoundError):
            return True
        msg = str(exc).lower()
        return any(m in msg for m in ("not found", "no such file", "no such directory", "does not exist"))

    def _mkdir_p(self, path: str) -> None:
        current = ""
        parts = [p for p in path.split("/") if p]
        mount_len = len([p for p in self._mount_prefix.split("/") if p])
        for idx, part in enumerate(parts):
            current += "/" + part
            if idx < mount_len:
                continue
            try:
                self._client.mkdir(current)
            except Exception as exc:
                if not isinstance(exc, FileExistsError) and "exist" not in str(exc).lower():
                    raise

    def _read_exact_bytes(self, path: str, *, size: int | None = None) -> bytes | None:
        try:
            if size is None:
                data = self._client.read(path)
            else:
                try:
                    data = self._client.read(path, size=size)
                except TypeError:
                    data = self._client.read(path)[:size]
            return bytes(data) if isinstance(data, (bytes, bytearray)) else str(data).encode("utf-8")
        except Exception as exc:
            if self._is_missing(exc):
                return None
            raise

    def _read_bytes(self, path: str) -> bytes | None:
        primary = self._read_exact_bytes(path)
        return primary if primary is not None else self._read_exact_bytes(path + ".bak")

    def _remove_if_present(self, path: str) -> None:
        if self._stream_lease(path) is not None:
            self._write_json(path, {"t": "L", "k": {}} if "/idempotency/" in path else {})
            return
        try:
            self._client.rm(path)
        except Exception as exc:
            if not self._is_missing(exc):
                raise

    @classmethod
    def _is_valid_primary(cls, path: str, raw: bytes) -> bool:
        if path.endswith(".jsonl"):
            return bool(raw.strip()) and not cls._parse_jsonl_bytes(raw)[1]
        if path.endswith(".json"):
            if not raw:
                return False
            try:
                json.loads(raw.decode("utf-8"))
                return True
            except (UnicodeDecodeError, json.JSONDecodeError):
                return False
        return bool(raw)

    def _replace_bytes(self, path: str, payload: bytes) -> None:
        """Atomically swap ``path`` via ``temp`` + ``client.mv`` retaining valid ``.bak``."""
        self._mkdir_p(path.rsplit("/", 1)[0])
        if (lease := self._stream_lease(path)) is not None:
            staged = f"{lease.lock_path}/.tmp-{lease.owner_token}-{uuid.uuid4().hex}"
            lease.ensure_owned()
            self._client.write(staged, payload)
            lease.ensure_owned()
            self._client.mv(staged, path)
            return
        temp_path, backup_path = f"{path}.tmp-{uuid.uuid4().hex}", f"{path}.bak"
        moved_to_backup = False
        try:
            self._client.write(temp_path, payload)
            existing = self._read_exact_bytes(path)
            if existing is not None:
                if self._read_exact_bytes(backup_path) is not None and not self._is_valid_primary(path, existing):
                    self._remove_if_present(path)
                else:
                    self._remove_if_present(backup_path)
                    self._client.mv(path, backup_path)
                    moved_to_backup = True
            self._client.mv(temp_path, path)
        except Exception:
            self._remove_if_present(temp_path)
            if moved_to_backup:
                try:
                    self._client.mv(backup_path, path)
                except Exception:
                    pass
            raise
        self._remove_if_present(backup_path)

    def _read_json_strict(self, path: str, *, allow_corrupt_primary: bool = True) -> Any:
        saw_any = False
        for candidate in (path, path + ".bak"):
            raw = self._read_exact_bytes(candidate)
            if raw is None:
                continue
            saw_any = True
            if not raw:
                if candidate == path and not allow_corrupt_primary:
                    return _CORRUPT
                continue
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                if candidate == path and not allow_corrupt_primary:
                    return _CORRUPT
                continue
        return _CORRUPT if saw_any else _MISSING

    def _read_json(self, path: str, default: Any) -> Any:
        val = self._read_json_strict(path)
        return default if val in (_MISSING, _CORRUPT) else val

    def _write_json(self, path: str, obj: Any) -> None:
        self._replace_bytes(path, json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    @staticmethod
    def _parse_jsonl_bytes(raw: bytes) -> tuple[list[dict[str, Any]], bool]:
        """Split JSONL strictly on LF bytes (preserving U+2028/U+2029 inside records)."""
        rows, had_corrupt = [], False
        for raw_line in raw.split(b"\n"):
            trimmed = raw_line.strip(b" \t\r")
            if not trimmed:
                continue
            try:
                item = json.loads(trimmed.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                had_corrupt = True
                continue
            if isinstance(item, dict):
                rows.append(item)
            else:
                had_corrupt = True
        return rows, had_corrupt

    def _read_jsonl(self, path: str) -> list[dict[str, Any]]:
        primary_raw, bak_raw = self._read_exact_bytes(path), self._read_exact_bytes(path + ".bak")
        primary = self._parse_jsonl_bytes(primary_raw) if (primary_raw and primary_raw.strip()) else None
        bak = self._parse_jsonl_bytes(bak_raw) if (bak_raw and bak_raw.strip()) else None
        if primary is not None and not primary[1]:
            return primary[0]
        if bak is not None and not bak[1]:
            return bak[0]
        if primary is not None:
            return primary[0]
        return bak[0] if bak is not None else []

    def _write_jsonl(self, path: str, rows: list[dict[str, Any]]) -> None:
        payload = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows).encode("utf-8")
        self._replace_bytes(path, payload)

    def _append_jsonl(self, path: str, records: list[dict[str, Any]]) -> None:
        if records:
            self._write_jsonl(path, self._read_jsonl(path) + records)

    def _list_dir_names(self, path: str) -> list[str]:
        try:
            entries = self._client.ls(path) or []
        except Exception as exc:
            if self._is_missing(exc):
                return []
            raise
        names: list[str] = []
        for entry in entries:
            raw = entry.get("name") if isinstance(entry, dict) else getattr(entry, "name", entry)
            name = str(raw or "").rstrip("/").rsplit("/", 1)[-1]
            if not name or ".tmp-" in name:
                continue
            if name.endswith(".bak"):
                name = name[:-4]
            if name:
                names.append(name)
        return sorted(set(names))

    # Path builders & account index
    def _rate_cards_path(self) -> str: return f"{self._config_dir}/rate_cards.json"
    def _plans_path(self) -> str: return f"{self._config_dir}/plans.json"
    def _accounts_index_path(self) -> str: return f"{self._config_dir}/accounts_index.json"
    def _account_dir(self, account_id: str) -> str: return f"{self._accounts_dir}/{_account_hash(account_id)}"
    def _pending_path(self, account_id: str) -> str: return f"{self._account_dir(account_id)}/_pending.json"
    def _idempotency_dir(self, account_id: str, namespace: str = "credit") -> str: return f"{self._account_dir(account_id)}/idempotency/{namespace}"
    def _idempotency_node_path(self, account_id: str, prefix: str, namespace: str = "credit") -> str:
        return f"{self._idempotency_dir(account_id, namespace)}/n_{prefix or 'root'}.json"
    def _idempotency_path(self, account_id: str, key: str, namespace: str = "credit") -> str:
        return self._find_idem_leaf_path_unlocked(account_id, key, namespace)
    def _credit_events_path(self, account_id: str, day_key: str) -> str: return f"{self._account_dir(account_id)}/credit_events/{day_key}.jsonl"
    def _internal_cost_events_path(self, account_id: str, day_key: str) -> str: return f"{self._account_dir(account_id)}/internal_cost_events/{day_key}.jsonl"
    def _hour_rollup_path(self, account_id: str, day_key: str) -> str: return f"{self._account_dir(account_id)}/rollups/hour/{day_key}.json"
    def _day_rollup_path(self, account_id: str, month_key: str) -> str: return f"{self._account_dir(account_id)}/rollups/day/{month_key}.json"
    def _storage_snapshots_path(self, account_id: str, day_key: str) -> str: return f"{self._account_dir(account_id)}/storage_snapshots/{day_key}.jsonl"
    def _subscription_path(self, account_id: str) -> str: return f"{self._account_dir(account_id)}/subscription.json"
    def _ledger_path(self, account_id: str, month_key: str) -> str: return f"{self._account_dir(account_id)}/ledger/{month_key}.jsonl"

    def _register_accounts(self, account_ids: set[str]) -> None:
        cleaned = {a for a in account_ids if a}
        if not cleaned:
            return
        if self._lease_fs is not None:
            for account_id in sorted(cleaned):
                with self._account_lock(account_id):
                    path = f"{self._account_dir(account_id)}/registered.json"
                    if self._read_json_strict(path) != account_id:
                        self._write_json(path, account_id)
            return
        with self._config_lock:
            existing = set((self._read_json(self._accounts_index_path(), {"accounts": []})).get("accounts") or [])
            if not cleaned.issubset(existing):
                self._write_json(self._accounts_index_path(), {"accounts": sorted(existing | cleaned)})

    def _register_accounts_unlocked(self, account_ids: set[str]) -> None:
        self._register_accounts(account_ids)

    def list_known_accounts(self) -> list[str]:
        with self._config_lock:
            index = self._read_json(self._accounts_index_path(), {"accounts": []})
            accounts = {str(a) for a in (index.get("accounts") or []) if a}
        for folder in self._list_dir_names(self._accounts_dir):
            if re.fullmatch(r"[0-9a-f]{64}", folder):
                account = self._read_json_strict(f"{self._accounts_dir}/{folder}/registered.json")
                if isinstance(account, str) and _account_hash(account) == folder:
                    accounts.add(account)
        return sorted(accounts)

    # Key-addressable idempotency index & self-healing recovery

    def _stream_source_dir(self, account_id: str, namespace: str) -> str:
        sub = {"credit": "credit_events", "cost": "internal_cost_events"}.get(namespace, "ledger")
        return f"{self._account_dir(account_id)}/{sub}"

    @staticmethod
    def _is_valid_trie_node(raw: Any) -> bool:
        if not isinstance(raw, dict):
            return False
        ntype = raw.get("t")
        if ntype == "L":
            return isinstance(raw.get("k"), dict)
        return ntype == "B" and isinstance(raw.get("c"), int) and not isinstance(raw.get("c"), bool) and 1 <= raw["c"] <= 0xFFFF

    @classmethod
    def _build_trie_nodes(cls, prefix: str, entries: dict[str, str]) -> dict[str, dict[str, Any]]:
        if len(entries) <= _TRIE_LEAF_MAX or len(prefix) >= 64:
            return {prefix: {"t": "L", "k": dict(entries)}}
        grouped: dict[str, dict[str, str]] = defaultdict(dict)
        depth = len(prefix)
        for k, v in entries.items():
            grouped[_idem_hash(k)[depth]][k] = v
        nodes: dict[str, dict[str, Any]] = {}
        mask = 0
        for nib, sub in grouped.items():
            mask |= 1 << int(nib, 16)
            nodes.update(cls._build_trie_nodes(prefix + nib, sub))
        nodes[prefix] = {"t": "B", "c": mask}
        return nodes

    def _write_trie_nodes_unlocked(self, account_id: str, namespace: str, nodes: dict[str, dict[str, Any]]) -> None:
        for p in sorted(nodes, key=lambda s: (-len(s), s)):
            self._write_json(self._idempotency_node_path(account_id, p, namespace), nodes[p])

    def _rebuild_idempotency_namespace_unlocked(
        self, account_id: str, namespace: str, *, prefix: str = ""
    ) -> dict[str, dict[str, Any]]:
        src_dir = self._stream_source_dir(account_id, namespace)
        key_field = "ledger_id" if namespace == "ledger_id" else "idempotency_key"
        id_field = "idempotency_key" if namespace == "ledger_id" else ("ledger_id" if namespace == "ledger" else "event_id")
        entries: dict[str, str] = {}
        strict = namespace in ("ledger", "ledger_id")
        for fname in self._list_dir_names(src_dir):
            if not fname.endswith(".jsonl"):
                continue
            fpath = f"{src_dir}/{fname}"
            if strict:
                rows, clean = self._read_clean_jsonl_file_unlocked(fpath)
                if not clean:
                    raise ValueError(f"corrupted ledger shard: {fpath}")
            else:
                rows = self._read_jsonl(fpath)
            for row in rows:
                ikey = str(row.get(key_field) or "")
                if ikey and (not prefix or _idem_hash(ikey).startswith(prefix)):
                    entries[ikey] = str(row.get(id_field) or "")
        if not entries and not prefix:
            self._remove_if_present(self._idempotency_node_path(account_id, "", namespace))
            return {}
        nodes = self._build_trie_nodes(prefix, entries)
        self._write_trie_nodes_unlocked(account_id, namespace, nodes)
        return nodes

    def _load_trie_node_unlocked(
        self, account_id: str, namespace: str, prefix: str, cache: dict[str, dict[str, Any]], *, expected: bool
    ) -> dict[str, Any] | None:
        if prefix in cache:
            return cache[prefix]
        raw = self._read_json_strict(self._idempotency_node_path(account_id, prefix, namespace))
        if namespace == "trace":
            if not self._is_valid_trie_node(raw):
                raise ValueError("invalid AGFS trace hash index")
            cache[prefix] = raw
            return raw
        if self._is_valid_trie_node(raw):
            if prefix == "" and raw["t"] == "L" and not raw["k"]:
                if any(f.endswith(".jsonl") for f in self._list_dir_names(self._stream_source_dir(account_id, namespace))):
                    rebuilt = self._rebuild_idempotency_namespace_unlocked(account_id, namespace, prefix="")
                    cache.update(rebuilt)
                    return cache.get("")
            cache[prefix] = raw
            return raw
        if raw is not _MISSING or expected or (
            prefix == "" and any(f.endswith(".jsonl") for f in self._list_dir_names(self._stream_source_dir(account_id, namespace)))
        ):
            rebuilt = self._rebuild_idempotency_namespace_unlocked(account_id, namespace, prefix=prefix)
            cache.update(rebuilt)
            return cache.get(prefix)
        return None

    def _trie_lookup_unlocked(
        self, account_id: str, namespace: str, key: str, cache: dict[str, dict[str, Any]]
    ) -> tuple[bool, str]:
        h, prefix = _idem_hash(key), ""
        node = self._load_trie_node_unlocked(account_id, namespace, "", cache, expected=False)
        if node is None:
            return False, ""
        while node["t"] == "B":
            nib = h[len(prefix)]
            if not (node["c"] & (1 << int(nib, 16))):
                return False, prefix + nib
            prefix += nib
            node = self._load_trie_node_unlocked(account_id, namespace, prefix, cache, expected=True)
            if node is None:
                return False, prefix
        return (key in node["k"]), prefix

    def _trie_insert_cached(self, cache: dict[str, dict[str, Any]], dirty: set[str], key: str, val: str) -> None:
        h, prefix = _idem_hash(key), ""
        if "" not in cache:
            cache[""] = {"t": "L", "k": {key: val}}
            dirty.add("")
            return
        while True:
            node = cache[prefix]
            if node["t"] == "B":
                nib = h[len(prefix)]
                child = prefix + nib
                if not (node["c"] & (1 << int(nib, 16))):
                    node["c"] |= 1 << int(nib, 16)
                    cache[child] = {"t": "L", "k": {key: val}}
                    dirty.update((prefix, child))
                    return
                prefix = child
                continue
            node["k"][key] = val
            if len(node["k"]) <= _TRIE_LEAF_MAX or len(prefix) >= 64:
                dirty.add(prefix)
                return
            split_nodes = self._build_trie_nodes(prefix, node["k"])
            cache.update(split_nodes)
            dirty.update(split_nodes)
            return

    def _find_idem_leaf_path_unlocked(self, account_id: str, key: str, namespace: str = "credit") -> str:
        _, target_prefix = self._trie_lookup_unlocked(account_id, namespace, key, {})
        return self._idempotency_node_path(account_id, target_prefix, namespace)

    def _idempotency_key_exists_unlocked(self, account_id: str, key: str, namespace: str = "credit") -> bool:
        exists, _ = self._trie_lookup_unlocked(account_id, namespace, key, {})
        return exists

    # Rollup mutation & idempotent crash-recovery helpers

    @staticmethod
    def _rollup_composite_key(bucket_iso: str, user_id: str, agent_id: str, stage: str, meter_key: str) -> str:
        return json.dumps([bucket_iso, user_id, agent_id, stage, meter_key], separators=(",", ":"))

    @staticmethod
    def _deltas_from_source_rows(
        account_id: str,
        credit_rows: list[dict[str, Any]],
        cost_rows: list[dict[str, Any]],
        snap_rows: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        deltas: list[dict[str, Any]] = [
            {"occurred_at": ensure_utc(ev["occurred_at"]), "user_id": str(ev.get("user_id") or ""), "agent_id": str(ev.get("agent_id") or ""), "stage": str(ev.get("stage") or ""), "meter_key": str(ev.get("meter_key") or ""), "event_count": 1, "input_units": int(ev.get("input_units", 0)), "milli_credits": int(ev.get("milli_credits", 0)), "internal_cost_micros": 0}
            for ev in credit_rows
        ]
        for cev in cost_rows:
            tkind = str(cev.get("token_kind") or "")
            deltas.append({"occurred_at": ensure_utc(cev["occurred_at"]), "user_id": str(cev.get("user_id") or ""), "agent_id": str(cev.get("agent_id") or ""), "stage": str(cev.get("stage") or ""), "meter_key": TokenKind.METER_BY_KIND.get(tkind, f"internal.{tkind}"), "event_count": 0, "input_units": 0, "milli_credits": 0, "internal_cost_micros": int(cev.get("internal_cost_micros", 0))})
        for snap in snap_rows:
            rtype, ts = str(snap.get("resource_type") or "memory_nodes"), ensure_utc(snap["snapshot_hour"])
            mkey = str(snap.get("meter_key") or StorageSnapshot(snapshot_hour=ts, account_id=account_id, resource_type=rtype).meter_key)
            deltas.append({"occurred_at": ts, "user_id": "", "agent_id": "", "stage": "storage_snapshot", "meter_key": mkey, "event_count": 1, "input_units": _snapshot_units(rtype, int(snap.get("object_count", 0)), int(snap.get("logical_bytes", 0))), "milli_credits": int(snap.get("milli_credits", 0)), "internal_cost_micros": 0})
        return deltas

    def _accumulate_into_table(
        self, table: dict[str, dict[str, Any]], account_id: str, granularity: str, items: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        floor_fn, now_iso = (floor_hour if granularity == "hour" else floor_day), iso_utc()
        for item in items:
            bucket_iso = iso_utc(floor_fn(item["occurred_at"]))
            rkey = self._rollup_composite_key(bucket_iso, item["user_id"], item["agent_id"], item["stage"], item["meter_key"])
            row = table.setdefault(
                rkey,
                {"bucket_start": bucket_iso, "granularity": granularity, "account_id": account_id, "user_id": item["user_id"], "agent_id": item["agent_id"], "stage": item["stage"], "meter_key": item["meter_key"], "event_count": 0, "total_input_units": 0, "total_milli_credits": 0, "internal_cost_micros": 0},
            )
            row["event_count"] += int(item.get("event_count", 0))
            row["total_input_units"] += int(item.get("input_units", 0))
            row["total_milli_credits"] += int(item.get("milli_credits", 0))
            row["internal_cost_micros"] += int(item.get("internal_cost_micros", 0))
            row["updated_at"] = now_iso
        return table

    def _apply_rollup_deltas_unlocked(self, account_id: str, deltas: list[dict[str, Any]]) -> None:
        if not deltas:
            return
        hour_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
        day_by_month: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in deltas:
            dt = ensure_utc(item["occurred_at"])
            hour_by_day[_date_key(dt)].append(item)
            day_by_month[_month_key(dt)].append(item)
        for gran, grouped, path_fn, rebuild_fn in (
            ("hour", hour_by_day, self._hour_rollup_path, self._rebuild_hour_rollup_day_unlocked),
            ("day", day_by_month, self._day_rollup_path, self._rebuild_day_rollup_month_unlocked),
        ):
            for shard in sorted(grouped):
                path = path_fn(account_id, shard)
                raw = self._read_json_strict(path)
                if not isinstance(raw, dict) or any(not isinstance(v, dict) for v in raw.values()):
                    rebuild_fn(account_id, shard)
                else:
                    self._write_json(path, self._accumulate_into_table(raw, account_id, gran, grouped[shard]))

    def _rebuild_hour_rollup_day_unlocked(self, account_id: str, day_key: str) -> None:
        deltas = self._deltas_from_source_rows(account_id, self._read_jsonl(self._credit_events_path(account_id, day_key)), self._read_jsonl(self._internal_cost_events_path(account_id, day_key)), self._read_jsonl(self._storage_snapshots_path(account_id, day_key)))
        path = self._hour_rollup_path(account_id, day_key)
        self._write_json(path, self._accumulate_into_table({}, account_id, "hour", deltas)) if deltas else self._remove_if_present(path)

    def _rebuild_day_rollup_month_unlocked(self, account_id: str, month_key: str) -> None:
        prefix, acct_dir = f"{month_key}-", self._account_dir(account_id)
        rows_by_sub = {
            sub: [r for f in self._list_dir_names(f"{acct_dir}/{sub}") if f.startswith(prefix) and f.endswith(".jsonl") for r in self._read_jsonl(f"{acct_dir}/{sub}/{f}")]
            for sub in ("credit_events", "internal_cost_events", "storage_snapshots")
        }
        deltas = self._deltas_from_source_rows(account_id, rows_by_sub["credit_events"], rows_by_sub["internal_cost_events"], rows_by_sub["storage_snapshots"])
        path = self._day_rollup_path(account_id, month_key)
        self._write_json(path, self._accumulate_into_table({}, account_id, "day", deltas)) if deltas else self._remove_if_present(path)

    def _record_pending_unlocked(
        self, account_id: str, *, days: set[str], months: set[str], namespaces: set[str],
        credit_appends: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        p = self._pending_path(account_id)
        raw = self._read_json(p, {})
        cur = raw if isinstance(raw, dict) else {}
        if "credit_appends" in cur:
            raise RuntimeError("priced AGFS credit appends are pending recovery")
        pending = {"dirty_days": sorted(set(cur.get("dirty_days") or []) | days), "dirty_months": sorted(set(cur.get("dirty_months") or []) | months), "dirty_idem_namespaces": sorted(set(cur.get("dirty_idem_namespaces") or []) | namespaces)}
        if credit_appends:
            pending["credit_appends"] = credit_appends
        self._write_json(p, pending)

    def _resume_credit_appends_unlocked(self, account_id: str, appends: dict[str, list[dict[str, Any]]]) -> None:
        if self._stream_lease(self._pending_path(account_id)) is None:
            raise RuntimeError("priced AGFS credit appends require a fenced lease")
        if not isinstance(appends, dict) or not appends:
            raise ValueError("invalid AGFS credit append journal")
        for day, planned in sorted(appends.items()):
            if not isinstance(planned, list) or not planned:
                raise ValueError("invalid AGFS credit append shard")
            pending = {}
            for row in planned:
                if row["account_id"] != account_id or _date_key(ensure_utc(row["occurred_at"])) != day:
                    raise ValueError("invalid AGFS credit append journal scope")
                key = row["idempotency_key"]
                if not isinstance(key, str) or not key or key in pending:
                    raise ValueError("invalid AGFS credit append identity")
                pending[key] = row
            path = self._credit_events_path(account_id, day)
            rows, clean = self._read_clean_jsonl_file_unlocked(path)
            if not clean:
                raise ValueError(f"invalid AGFS credit source: {path}")
            seen = set()
            for row in rows:
                key = row.get("idempotency_key")
                if key not in pending:
                    continue
                if pending[key] != row or key in seen:
                    raise ValueError(f"AGFS credit append conflicts with committed event: {path}")
                seen.add(key)
            missing = [row for key, row in pending.items() if key not in seen]
            if missing:
                self._write_jsonl(path, rows + missing)

    def _recover_pending_unlocked(self, account_id: str) -> None:
        p = self._pending_path(account_id)
        fenced = self._stream_lease(p) is not None
        raw = self._read_json_strict(p, allow_corrupt_primary=not fenced)
        if raw is _MISSING or raw == {}:
            return
        if not isinstance(raw, dict):
            if fenced:
                raise ValueError("invalid fenced AGFS credit journal")
            acct_dir = self._account_dir(account_id)
            days = {f.removesuffix(".jsonl") for sub in ("credit_events", "internal_cost_events", "storage_snapshots") for f in self._list_dir_names(f"{acct_dir}/{sub}") if f.endswith(".jsonl")}
            raw = {"dirty_days": sorted(days), "dirty_months": sorted({d[:7] for d in days if len(d) >= 7}), "dirty_idem_namespaces": ["credit", "cost"]}
        if "credit_appends" in raw:
            self._resume_credit_appends_unlocked(account_id, raw["credit_appends"])
        for ns in sorted(set(raw.get("dirty_idem_namespaces") or [])):
            if ns == "trace":
                self._rebuild_trace_state(account_id)
            else:
                self._rebuild_idempotency_namespace_unlocked(account_id, str(ns))
        for day_key in sorted(set(raw.get("dirty_days") or [])):
            self._rebuild_hour_rollup_day_unlocked(account_id, str(day_key))
        for month_key in sorted(set(raw.get("dirty_months") or [])):
            self._rebuild_day_rollup_month_unlocked(account_id, str(month_key))
        self._remove_if_present(p)

    # Write operations

    def _trace_scope_path(self, account_id: str, scope: str) -> str:
        return f"{self._account_dir(account_id)}/trace_scopes/{scope[:2]}/{scope}.json"

    def _read_trace_totals(self, account_id: str, scopes: set[str]) -> TraceTotals:
        totals: TraceTotals = {}
        for scope in scopes:
            path = self._trace_scope_path(account_id, scope)
            versions = self._read_json_strict(path)
            if versions is _MISSING:
                continue
            if not isinstance(versions, dict):
                raise ValueError(f"invalid AGFS trace totals: {path}")
            totals[scope] = {int(version): (int(values[0]), int(values[1])) for version, values in versions.items()}
        return totals

    def _rebuild_trace_state(self, account_id: str) -> None:
        if self._stream_lease(self._pending_path(account_id)) is None:
            raise RuntimeError("AGFS trace billing requires fenced localfs publication")
        source = self._stream_source_dir(account_id, "credit")
        entries: dict[str, str] = {}
        totals: TraceTotals = {}
        shards = {name.removesuffix(".bak") for name in self._list_dir_names(source) if name.endswith((".jsonl", ".jsonl.bak"))}
        for shard in sorted(shards):
            path = f"{source}/{shard}"
            rows, clean = self._read_clean_jsonl_file_unlocked(path)
            if not clean:
                raise ValueError(f"invalid AGFS trace source: {path}")
            for row in rows:
                if row.get("meter_key") == MeterKey.OP_TRACE_INGEST:
                    event = CreditUsageEvent.from_dict(row)
                    update_trace_totals(totals, event)
                    entries.update(dict.fromkeys(trace_event_hashes(event), event.event_id))
        for scope, versions in totals.items():
            self._write_json(self._trace_scope_path(account_id, scope), versions)
        self._write_trie_nodes_unlocked(account_id, "trace", self._build_trie_nodes("", entries))

    def _ensure_trace_state(self, account_id: str) -> None:
        if not self._is_valid_trie_node(self._read_json_strict(self._idempotency_node_path(account_id, "", "trace"))):
            self._rebuild_trace_state(account_id)

    def _apply_trace_events(self, account_id: str, events: list[CreditUsageEvent]) -> None:
        totals = self._read_trace_totals(account_id, {trace_event_scope(event) for event in events})
        cache: dict[str, dict[str, Any]] = {}
        dirty: set[str] = set()
        for event in events:
            for trace_hash in sorted(trace_event_hashes(event)):
                found, _ = self._trie_lookup_unlocked(account_id, "trace", trace_hash, cache)
                if not found:
                    self._trie_insert_cached(cache, dirty, trace_hash, event.event_id)
            update_trace_totals(totals, event)
        self._write_trie_nodes_unlocked(account_id, "trace", {prefix: cache[prefix] for prefix in dirty})
        for scope, versions in totals.items():
            self._write_json(self._trace_scope_path(account_id, scope), versions)

    def _existing_trace_credit_events(
        self, account_id: str, events: list[CreditUsageEvent],
    ) -> dict[str, CreditUsageEvent]:
        cache: dict[str, dict[str, Any]] = {}
        by_day: dict[str, dict[str, str]] = defaultdict(dict)
        for event in events:
            key = event.idempotency_key
            found, prefix = self._trie_lookup_unlocked(account_id, "credit", key, cache)
            if found:
                by_day[_date_key(event.occurred_at)][key] = cache[prefix]["k"][key]

        existing: dict[str, CreditUsageEvent] = {}
        for day, requested in by_day.items():
            path = self._credit_events_path(account_id, day)
            rows, clean = self._read_clean_jsonl_file_unlocked(path)
            if not clean:
                raise ValueError(f"invalid AGFS credit source: {path}")
            for row in rows:
                key = row.get("idempotency_key")
                if key in requested:
                    if key in existing or row.get("event_id") != requested[key]:
                        raise ValueError(f"AGFS credit index conflicts with its source: {path}")
                    existing[key] = CreditUsageEvent.from_dict(row)
            if requested.keys() - existing.keys():
                raise ValueError(f"AGFS indexed credit event is absent from its expected shard: {path}")
        return existing

    def write_trace_events(
        self, account_id: str, trace_hashes: set[str], scope_keys: set[str], price: TracePricer,
    ) -> int:
        if any(not re.fullmatch(r"[0-9a-f]{64}", key) for key in scope_keys):
            raise ValueError("invalid trace scope key")
        if self._lease_fs is None:
            raise RuntimeError("AGFS trace billing requires fenced localfs publication")
        with self._account_lock(account_id):
            self._recover_pending_unlocked(account_id)
            self._ensure_trace_state(account_id)
            cache: dict[str, dict[str, Any]] = {}
            seen = {key for key in trace_hashes if self._trie_lookup_unlocked(account_id, "trace", key, cache)[0]}
            events = price(seen.copy(), self._read_trace_totals(account_id, scope_keys))
            existing = self._existing_trace_credit_events(account_id, events)
            return self.write_credit_events(select_new_trace_events(account_id, trace_hashes, scope_keys, seen, events, existing))

    def _write_event_stream(
        self, events: list[Any], *, namespace: str, events_path_fn: Any, rollup_delta_fn: Any
    ) -> int:
        if not events:
            return 0
        by_acct: dict[str, list[Any]] = defaultdict(list)
        for ev in events:
            by_acct[ev.account_id].append(ev)
        self._register_accounts(set(by_acct))
        inserted = 0
        for account_id in sorted(by_acct):
            acct_events = by_acct[account_id]
            with self._account_lock(account_id):
                self._recover_pending_unlocked(account_id)
                trie_cache: dict[str, dict[str, Any]] = {}
                dirty_nodes: set[str] = set()
                by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
                trace_events: list[CreditUsageEvent] = []
                rollup_deltas: list[dict[str, Any]] = []
                dirty_months: set[str] = set()
                for ev in acct_events:
                    exists, _ = self._trie_lookup_unlocked(account_id, namespace, ev.idempotency_key, trie_cache)
                    if exists:
                        continue
                    self._trie_insert_cached(trie_cache, dirty_nodes, ev.idempotency_key, ev.event_id)
                    dt = ensure_utc(ev.occurred_at)
                    by_day[_date_key(dt)].append(sanitize_customer_payload(ev.to_dict()) if namespace == "credit" else ev.to_dict())
                    if namespace == "credit" and ev.meter_key == MeterKey.OP_TRACE_INGEST and self._lease_fs is not None:
                        trace_events.append(ev)
                    dirty_months.add(_month_key(dt))
                    rollup_deltas.append(rollup_delta_fn(ev))
                    inserted += 1
                if not by_day:
                    continue

                namespaces = {namespace}
                if trace_events:
                    self._ensure_trace_state(account_id)
                    namespaces.add("trace")
                self._record_pending_unlocked(
                    account_id, days=set(by_day), months=dirty_months, namespaces=namespaces,
                    credit_appends=by_day if trace_events else None,
                )
                for day_key in sorted(by_day):
                    self._append_jsonl(events_path_fn(account_id, day_key), by_day[day_key])
                self._write_trie_nodes_unlocked(account_id, namespace, {p: trie_cache[p] for p in dirty_nodes})
                if trace_events:
                    self._apply_trace_events(account_id, trace_events)
                self._apply_rollup_deltas_unlocked(account_id, rollup_deltas)
                self._remove_if_present(self._pending_path(account_id))
        return inserted

    def write_credit_events(self, events: list[CreditUsageEvent]) -> int:
        return self._write_event_stream(
            events, namespace="credit", events_path_fn=self._credit_events_path,
            rollup_delta_fn=lambda ev: {"occurred_at": ev.occurred_at, "user_id": ev.user_id, "agent_id": ev.agent_id, "stage": ev.stage, "meter_key": ev.meter_key, "event_count": 1, "input_units": ev.input_units, "milli_credits": ev.milli_credits, "internal_cost_micros": 0},
        )

    def write_internal_cost_events(self, events: list[InternalCostEvent]) -> int:
        return self._write_event_stream(
            events, namespace="cost", events_path_fn=self._internal_cost_events_path,
            rollup_delta_fn=lambda ev: {"occurred_at": ev.occurred_at, "user_id": ev.user_id, "agent_id": ev.agent_id, "stage": ev.stage, "meter_key": TokenKind.METER_BY_KIND.get(ev.token_kind, f"internal.{ev.token_kind}"), "event_count": 0, "input_units": 0, "milli_credits": 0, "internal_cost_micros": ev.internal_cost_micros},
        )

    def write_storage_snapshots(self, snapshots: list[StorageSnapshot]) -> int:
        if not snapshots:
            return 0
        by_acct: dict[str, list[StorageSnapshot]] = defaultdict(list)
        for snap in snapshots:
            normalized = StorageSnapshot(
                snapshot_hour=floor_hour(snap.snapshot_hour), account_id=snap.account_id,
                owner_space=snap.owner_space or "*", resource_type=snap.resource_type,
                object_count=snap.object_count, logical_bytes=snap.logical_bytes,
                estimated_index_bytes=snap.estimated_index_bytes, milli_credits=snap.milli_credits,
                created_at=snap.created_at,
            )
            by_acct[normalized.account_id].append(normalized)

        self._register_accounts(set(by_acct))
        written = 0
        for account_id in sorted(by_acct):
            with self._account_lock(account_id):
                self._recover_pending_unlocked(account_id)
                by_day: dict[str, list[StorageSnapshot]] = defaultdict(list)
                dirty_months: set[str] = set()
                for snap in by_acct[account_id]:
                    by_day[_date_key(snap.snapshot_hour)].append(snap)
                    dirty_months.add(_month_key(snap.snapshot_hour))

                self._record_pending_unlocked(account_id, days=set(by_day), months=dirty_months, namespaces=set())
                all_deltas: list[dict[str, Any]] = []
                for day_key in sorted(by_day):
                    path = self._storage_snapshots_path(account_id, day_key)
                    by_pk: dict[tuple[str, str, str], dict[str, Any]] = {
                        (str(r.get("snapshot_hour") or ""), str(r.get("owner_space") or "*"), str(r.get("resource_type") or "")): r
                        for r in self._read_jsonl(path)
                    }
                    for snap in by_day[day_key]:
                        pk = (iso_utc(snap.snapshot_hour), snap.owner_space, snap.resource_type)
                        prev = by_pk.get(pk)
                        existed = prev is not None
                        prev_milli = int(prev.get("milli_credits", 0)) if prev is not None else 0
                        prev_units = _snapshot_units(str(prev.get("resource_type") or snap.resource_type), int(prev.get("object_count", 0)), int(prev.get("logical_bytes", 0))) if prev is not None else 0
                        new_units = _snapshot_units(snap.resource_type, snap.object_count, snap.logical_bytes)
                        by_pk[pk] = snap.to_dict()
                        delta_milli, delta_units, event_delta = int(snap.milli_credits) - prev_milli, new_units - prev_units, 0 if existed else 1
                        if delta_milli != 0 or event_delta != 0 or delta_units != 0:
                            all_deltas.append({
                                "occurred_at": snap.snapshot_hour, "user_id": "", "agent_id": "",
                                "stage": "storage_snapshot", "meter_key": snap.meter_key,
                                "event_count": event_delta, "input_units": delta_units,
                                "milli_credits": delta_milli, "internal_cost_micros": 0,
                            })
                        written += 1
                    payload = "".join(
                        json.dumps(by_pk[k], ensure_ascii=False, separators=(",", ":")) + "\n" for k in sorted(by_pk)
                    ).encode("utf-8")
                    self._replace_bytes(path, payload)
                self._apply_rollup_deltas_unlocked(account_id, all_deltas)
                self._remove_if_present(self._pending_path(account_id))
        return written

    # Read / Query helpers

    def _read_jsonl_range_unlocked(
        self, directory: str, ts_field: str, start: datetime | None, end: datetime | None
    ) -> list[dict[str, Any]]:
        start_dt = ensure_utc(start) if start is not None else None
        end_dt = ensure_utc(end) if end is not None else None
        if start_dt is not None and end_dt is not None and start_dt > end_dt:
            return []
        candidate_files = (
            [f"{d}.jsonl" for d in _iter_dates(start_dt, end_dt)]
            if start_dt and end_dt
            else [f for f in self._list_dir_names(directory) if f.endswith(".jsonl")]
        )
        results: list[dict[str, Any]] = []
        for fname in candidate_files:
            day_str = fname.removesuffix(".jsonl")
            if (start_dt and day_str < _date_key(start_dt)) or (end_dt and day_str > _date_key(end_dt)):
                continue
            for row in self._read_jsonl(f"{directory}/{fname}"):
                ts = ensure_utc(row.get(ts_field))
                if (start_dt and ts < start_dt) or (end_dt and ts > end_dt):
                    continue
                results.append(row)
        return results

    def _read_credit_events_range_unlocked(self, account_id: str, start: datetime | None, end: datetime | None) -> list[dict[str, Any]]: return self._read_jsonl_range_unlocked(f"{self._account_dir(account_id)}/credit_events", "occurred_at", start, end)
    def _read_internal_cost_events_range_unlocked(self, account_id: str, start: datetime | None, end: datetime | None) -> list[dict[str, Any]]: return self._read_jsonl_range_unlocked(f"{self._account_dir(account_id)}/internal_cost_events", "occurred_at", start, end)
    def _read_storage_snapshots_range_unlocked(self, account_id: str, start: datetime | None, end: datetime | None) -> list[dict[str, Any]]: return self._read_jsonl_range_unlocked(f"{self._account_dir(account_id)}/storage_snapshots", "snapshot_hour", start, end)

    def _read_rollups_unlocked(
        self, account_id: str, granularity: str, start: datetime | None, end: datetime | None
    ) -> list[dict[str, Any]]:
        with self._account_lock(account_id):
            self._recover_pending_unlocked(account_id)
            start_dt = ensure_utc(start) if start is not None else None
            end_dt = ensure_utc(end) if end is not None else None
            if start_dt is not None and end_dt is not None and start_dt > end_dt:
                return []
            acct_dir = self._account_dir(account_id)
            src_days = {
                f.removesuffix(".jsonl")
                for sub in ("credit_events", "internal_cost_events", "storage_snapshots")
                for f in self._list_dir_names(f"{acct_dir}/{sub}") if f.endswith(".jsonl")
            }
            if granularity == "hour":
                rdir, bucket_floor = f"{acct_dir}/rollups/hour", (floor_hour(start_dt) if start_dt else None)
                src_shards = src_days
                files = [f"{d}.json" for d in _iter_dates(start_dt, end_dt)] if start_dt and end_dt else sorted({f for f in self._list_dir_names(rdir) if f.endswith(".json")} | {f"{s}.json" for s in src_shards})
                rebuild_fn = self._rebuild_hour_rollup_day_unlocked
            else:
                rdir, bucket_floor = f"{acct_dir}/rollups/day", (floor_day(start_dt) if start_dt else None)
                src_shards = {d[:7] for d in src_days if len(d) >= 7}
                files = [f"{m}.json" for m in _iter_months(start_dt, end_dt)] if start_dt and end_dt else sorted({f for f in self._list_dir_names(rdir) if f.endswith(".json")} | {f"{s}.json" for s in src_shards})
                rebuild_fn = self._rebuild_day_rollup_month_unlocked
            rows: list[dict[str, Any]] = []
            for fname in files:
                shard, fpath = fname.removesuffix(".json"), f"{rdir}/{fname}"
                raw = self._read_json_strict(fpath)
                if raw is _MISSING and shard not in src_shards:
                    continue
                if not isinstance(raw, dict) or any(not isinstance(v, dict) for v in raw.values()):
                    rebuild_fn(account_id, shard)
                    raw = self._read_json(fpath, {})
                    if not isinstance(raw, dict):
                        continue
                for row in raw.values():
                    if not isinstance(row, dict):
                        continue
                    ts = ensure_utc(row.get("bucket_start"))
                    if (bucket_floor and ts < bucket_floor) or (end_dt and ts > end_dt):
                        continue
                    rows.append(row)
            return rows
