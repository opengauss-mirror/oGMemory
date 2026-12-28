"""Hourly StorageMeteringJob supporting both SQL and native AGFS backends."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from billing.calculator import CreditCalculator
from billing.models import MeterKey, StorageSnapshot, ensure_utc, utc_now
from billing.store import BillingStore, floor_hour
from fs.agfs_adapter.client import rejection_status
from fs.sql_adapter.pool import PoolAdapterMixin

logger = logging.getLogger("ogmem.billing.storage_meter")

_ESTIMATED_BYTES_PER_VECTOR = 4096  # ~1024-dim float32 vector + HNSW graph overhead
_StorageMetric = tuple[str, int, int]
_SQL_STORAGE_FIELDS = (
    ("relation_edges", "memory_nodes", ("from_uri", "to_uri", "reason"), ()),
    ("session_archives", "archives", ("abstract", "overview"), ("messages", "metadata")),
    ("trace_events", "traces", (), ("content",)),
    ("trace_sessions", "traces", (), ("content",)),
    ("trace_session_events", "traces", (), ("event",)),
)
_STORAGE_METERS = {"vector_index": MeterKey.STORAGE_VECTOR, "traces": MeterKey.STORAGE_TRACE}


class StorageMeteringJob:
    """Periodically samples per-account storage footprint and accrues hourly credits.

    Measures:
    - ``memory_nodes`` (context_nodes + relation_edges) -> ``storage.memory``
    - ``archives`` (session_archives) -> ``storage.memory``
    - ``skills`` (managed & generated skills) -> ``storage.memory``
    - ``vector_index`` (L0/L1/L2 vector records) -> ``storage.vector``
    - ``traces`` (trace_events + trace_sessions) -> ``storage.trace``

    Hybrid deployments use SQL for cataloged content and AGFS for trace data.
    """

    def __init__(
        self,
        *,
        store: BillingStore,
        calculator: CreditCalculator,
        backend: str = "sql",
        sql_pool: Any | None = None,
        agfs_client: Any | None = None,
        agfs_mount_prefix: str = "/local",
        vector_count: Callable[[str], int] | None = None,
        interval_sec: int = 3600,
        start_worker: bool = False,
    ) -> None:
        self._store = store
        self._calculator = calculator
        self._backend = str(backend or "sql").lower()
        if self._backend == "hybrid" and (sql_pool is None or agfs_client is None):
            raise ValueError("Hybrid storage metering requires a SQL pool and an AGFS client")
        self._sql_pool = sql_pool
        self._agfs_client = agfs_client
        self._agfs_mount_prefix = str(agfs_mount_prefix or "/local").rstrip("/")
        self._agfs_trace_root = f"{self._agfs_mount_prefix}/.ogmemory/trace-store/accounts"
        self._vector_count = vector_count
        self._interval_sec = max(10, int(interval_sec))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if start_worker:
            self.start()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name="ogmem-billing-storage-meter",
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> bool:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)
            return not thread.is_alive()
        return True

    def _run_loop(self) -> None:
        missing_from = None
        while not self._stop.is_set():
            sampled = utc_now()
            hour = floor_hour(sampled)
            if missing_from is not None and missing_from < hour:
                logger.warning("Storage metering missed hours in [%s, %s)", missing_from, hour)
            try:
                self.run_once(snapshot_time=sampled)
            except Exception as exc:
                logger.warning("StorageMeteringJob cycle failed: %s", exc)
            next_tick = (sampled.timestamp() // self._interval_sec + 1) * self._interval_sec
            next_tick_hour = floor_hour(datetime.fromtimestamp(next_tick, UTC))
            missing_from = max(hour + timedelta(hours=1), next_tick_hour)
            self._stop.wait(timeout=max(0.0, next_tick - utc_now().timestamp()))

    def run_once(
        self,
        *,
        account_id: str | None = None,
        snapshot_time: datetime | None = None,
    ) -> list[StorageSnapshot]:
        """Collect one hourly storage snapshot across accounts (or a single account)."""
        snap_hour = floor_hour(ensure_utc(snapshot_time) if snapshot_time else utc_now())
        if self._backend == "hybrid":
            raw_metrics = self._scan_hybrid(account_id=account_id)
        elif self._backend == "sql" and self._sql_pool is not None:
            raw_metrics = self._scan_sql(account_id=account_id)
        elif self._agfs_client is not None:
            raw_metrics = self._scan_agfs(account_id=account_id)
        else:
            raw_metrics = {}

        snapshots: list[StorageSnapshot] = []
        for acct, metrics in raw_metrics.items():
            try:
                snapshots.extend(self._account_snapshots(acct, snap_hour, metrics))
            except Exception as exc:
                if account_id is not None:
                    raise
                logger.warning("Storage metering deferred for account %r: %s", acct, exc)

        if snapshots:
            self._store.write_storage_snapshots(snapshots)
        return snapshots

    def _account_snapshots(
        self, account_id: str, snap_hour: datetime, metrics: list[_StorageMetric],
    ) -> list[StorageSnapshot]:
        if self._vector_count is not None:
            count = self._vector_count(account_id)
            metrics = [*metrics, ("vector_index", count, 0)]
        sub = self._store.get_subscription(account_id)
        plan = self._store.get_plan(sub.plan_id) if sub is not None else None
        billing_mode = sub.billing_mode if sub is not None else "managed"
        rate_card_id = plan.rate_card_id if plan is not None else "default"
        snapshots = []
        for resource, count, logical_bytes in metrics:
            is_vector = resource == "vector_index"
            hourly_milli, _ = self._calculator.calculate_storage_hourly_credits(
                _STORAGE_METERS.get(resource, MeterKey.STORAGE_MEMORY),
                quantity_units=count if is_vector else logical_bytes,
                billing_mode=billing_mode,
                rate_card_id=rate_card_id,
            )
            snapshots.append(StorageSnapshot(
                snapshot_hour=snap_hour,
                account_id=account_id,
                resource_type=resource,
                object_count=count,
                logical_bytes=logical_bytes,
                estimated_index_bytes=count * _ESTIMATED_BYTES_PER_VECTOR if is_vector else 0,
                milli_credits=hourly_milli,
            ))
        return snapshots

    # ------------------------------------------------------------------
    # SQL storage scanner (respects tenant RLS per account)
    # ------------------------------------------------------------------

    def _discover_sql_accounts(self, conn: Any, cur: Any, accounts: set[str]) -> list[str]:
        for table in ("cp_accounts", "extraction_work_accounts", "skill_work_accounts", "billing_storage_accounts"):
            try:
                if self._sql_pool.sql_dialect.table_exists(cur, table):
                    cur.execute(f"SELECT DISTINCT account_id FROM {table}")
                    accounts.update(str(row[0]) for row in cur.fetchall() if row and row[0])
            except Exception as exc:
                conn.rollback()
                logger.warning("Storage metering account discovery failed for %s: %s", table, exc)
        return sorted(accounts)

    def _scan_sql(
        self, *, account_id: str | None = None, extra_accounts: Iterable[str] = (),
    ) -> dict[str, list[_StorageMetric]]:
        known_accounts = {account_id} if account_id is not None else set(self._store.list_known_accounts()).union(extra_accounts)
        metrics = {}
        conn = self._sql_pool.get_connection()
        try:
            with conn.cursor() as cur:
                dialect = self._sql_pool.sql_dialect
                source_tables = (name for name, resource, _, _ in _SQL_STORAGE_FIELDS
                                 if self._backend != "hybrid" or resource != "traces")
                tables = {table for table in ("context_nodes", *source_tables) if dialect.table_exists(cur, table)}
                accounts = [account_id] if account_id is not None else self._discover_sql_accounts(conn, cur, known_accounts)
                for acct in accounts:
                    try:
                        PoolAdapterMixin.bind_tenant(conn, acct, dialect=dialect, wait_for_fence=False)
                        metrics[acct] = self._scan_sql_account(cur, acct, tables)
                    except Exception as exc:
                        if account_id is not None:
                            raise
                        logger.warning("Storage metering deferred for account %r: %s", acct, exc)
                    finally:
                        conn.rollback()
            conn.rollback()
        finally:
            self._sql_pool.return_connection(conn)
        return metrics

    def _scan_sql_account(self, cur: Any, account_id: str, tables: set[str]) -> list[_StorageMetric]:
        json_text = self._sql_pool.sql_dialect.json_text_cast
        resources = ("memory_nodes", "skills", "archives")
        if self._backend != "hybrid":
            resources += ("traces",)
        totals = dict.fromkeys(resources, (0, 0))
        if "context_nodes" in tables:
            cur.execute(
                f"""
                SELECT CASE WHEN category = 'skill' THEN 'skills' ELSE 'memory_nodes' END,
                       COUNT(*),
                       COALESCE(SUM(octet_length(COALESCE(content, ''))
                           + octet_length(COALESCE(abstract, ''))
                           + octet_length(COALESCE(overview, ''))
                           + octet_length(COALESCE({json_text('metadata')}, ''))), 0)
                FROM context_nodes
                WHERE account_id = %s AND status = 'ACTIVE'
                GROUP BY 1
                """,
                (account_id,),
            )
            totals.update((resource, (int(count), int(size))) for resource, count, size in cur.fetchall())
        for table, resource, text_columns, json_columns in _SQL_STORAGE_FIELDS:
            if table not in tables:
                continue
            columns = (*text_columns, *map(json_text, json_columns))
            size = " + ".join(f"octet_length(COALESCE({column}, ''))" for column in columns)
            cur.execute(
                f"SELECT COUNT(*), COALESCE(SUM({size}), 0) "
                f"FROM {table} WHERE account_id = %s",
                (account_id,),
            )
            count, logical_bytes = cur.fetchone()
            old_count, old_bytes = totals[resource]
            totals[resource] = old_count + int(count), old_bytes + int(logical_bytes)
        return [(resource, count, size) for resource, (count, size) in totals.items()]

    # ------------------------------------------------------------------
    # Native AGFS storage scanner
    # ------------------------------------------------------------------

    @staticmethod
    def _confirmed_missing(exc: Exception) -> bool:
        return isinstance(exc, FileNotFoundError) or rejection_status(exc) == 404

    @staticmethod
    def _safe_component(name: Any) -> bool:
        return (
            isinstance(name, str) and name not in {"", ".", ".."}
            and not any(char in name for char in ("/", "\\", "\x00"))
        )

    @staticmethod
    def _agfs_entry(entry: Any) -> tuple[str, bool, int | None]:
        if isinstance(entry, dict):
            return entry.get("name", ""), bool(entry.get("isDir") or entry.get("is_dir")), entry.get("size")
        return getattr(entry, "name", ""), bool(getattr(entry, "isDir", getattr(entry, "is_dir", False))), getattr(entry, "size", None)

    def _ls_agfs(self, path: str, *, optional: bool = False) -> list[Any]:
        try:
            return list(self._agfs_client.ls(path) or [])
        except Exception as exc:
            if optional and self._confirmed_missing(exc):
                return []
            raise

    def _walk_agfs_bytes(self, root_path: str) -> tuple[int, int]:
        """Recursively count files and logical byte size under an AGFS path."""
        file_count = total_bytes = 0
        stack = [(root_path, True)]
        while stack:
            current, optional = stack.pop()
            for entry in self._ls_agfs(current, optional=optional):
                name, is_dir, size = self._agfs_entry(entry)
                if not self._safe_component(name):
                    raise ValueError(f"invalid AGFS directory entry: {name!r}")
                child_path = f"{current}/{name}"
                if is_dir:
                    stack.append((child_path, False))
                else:
                    file_count += 1
                    total_bytes += int(size) if size is not None else len(self._agfs_client.read(child_path))
        return file_count, total_bytes

    def _trace_account_id(self, trace_root: str, shard: str) -> str | None:
        for suffix in ("", ".bak"):
            try:
                raw = self._agfs_client.read(f"{trace_root}/{shard}/state.json{suffix}")
            except Exception as exc:
                if self._confirmed_missing(exc):
                    continue
                raise
            account_id = json.loads(raw)["account_id"]
            if not self._safe_component(account_id) or hashlib.sha256(account_id.encode()).hexdigest() != shard:
                raise ValueError("AGFS trace account does not match its storage shard")
            return account_id
        return None

    def _discover_agfs_accounts(self, accounts_root: str) -> list[str]:
        accounts = set(self._store.list_known_accounts())
        for entry in self._ls_agfs(accounts_root, optional=True):
            name, is_dir, _ = self._agfs_entry(entry)
            if is_dir and self._safe_component(name) and not name.startswith("."):
                accounts.add(name)
        accounts.update(self._discover_agfs_trace_accounts())
        return sorted(accounts)

    def _discover_agfs_trace_accounts(self) -> set[str]:
        accounts = set()
        trace_root = self._agfs_trace_root
        for entry in self._ls_agfs(trace_root, optional=True):
            shard, is_dir, _ = self._agfs_entry(entry)
            if not is_dir or not isinstance(shard, str) or not re.fullmatch(r"[0-9a-f]{64}", shard):
                continue
            try:
                account_id = self._trace_account_id(trace_root, shard)
                if account_id is not None:
                    accounts.add(account_id)
            except Exception as exc:
                logger.warning("Storage metering trace account discovery deferred for %s: %s", shard, exc)
        return accounts

    def _scan_hybrid(self, *, account_id: str | None) -> dict[str, list[_StorageMetric]]:
        trace_accounts = self._discover_agfs_trace_accounts() if account_id is None else ()
        sql_metrics = self._scan_sql(account_id=account_id, extra_accounts=trace_accounts)
        measurements = {}
        for acct, metrics in sql_metrics.items():
            shard = hashlib.sha256(acct.encode()).hexdigest()
            try:
                count, size = self._walk_agfs_bytes(f"{self._agfs_trace_root}/{shard}")
                measurements[acct] = [*metrics, ("traces", count, size)]
            except Exception as exc:
                if account_id is not None:
                    raise
                logger.warning("Storage metering deferred for account %r: %s", acct, exc)
        return measurements

    def _scan_agfs(self, *, account_id: str | None = None) -> dict[str, list[_StorageMetric]]:
        accounts_root = f"{self._agfs_mount_prefix}/accounts"
        trace_root = self._agfs_trace_root
        accounts = [account_id] if account_id is not None else self._discover_agfs_accounts(accounts_root)
        metrics = {}
        for acct in accounts:
            try:
                if not self._safe_component(acct):
                    raise ValueError("invalid AGFS storage-meter account ID")
                shard = hashlib.sha256(acct.encode()).hexdigest()
                measurements = []
                for root, resource in ((f"{accounts_root}/{acct}", "memory_nodes"), (f"{trace_root}/{shard}", "traces")):
                    count, size = self._walk_agfs_bytes(root)
                    measurements.append((resource, count, size))
                metrics[acct] = measurements
            except Exception as exc:
                if account_id is not None:
                    raise
                logger.warning("Storage metering deferred for account %r: %s", acct, exc)
        return metrics
