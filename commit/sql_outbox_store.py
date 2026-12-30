# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""SQL-backed OutboxStore implementation.

Replaces file-based .outbox/*.json events with rows in outbox_events table.
Uses ``LISTEN/NOTIFY`` for low-latency wakeups and ``UPDATE … RETURNING`` for
atomic batch claims instead of filesystem lock files.
"""

import hashlib
import json
import time
import uuid
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

from core.enums import EventType
from core.interfaces import ContextFS
from core.logging_config import get_logger
from core.models import ContextNode, OutboxEvent, RequestContext
from core.tenant_selection import TenantSelection
from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn
from fs.sql_adapter.driver import decode_json_value, decode_utc_timestamp
from fs.sql_adapter.pool import PoolAdapterMixin, sql_transaction_outcome, sql_write_settled
from fs.sql_adapter.tenant_fence import (
    AccountFenceBusyError, InactiveAccountError, account_fence_scope,
    lock_active_account, try_session_account_fence,
)

try:
    import psycopg2
    from psycopg2.extras import Json

    _HAS_PSYCOPG2 = True
except ImportError:
    psycopg2 = None
    Json = None
    _HAS_PSYCOPG2 = False

logger = get_logger(__name__)

_PROCESSING_LOCK_CONNECT_TIMEOUT_SECONDS = 5
# Same-URI index processing can legitimately take tens of seconds (large
# entity/profile nodes embed their full content on every merge), and other
# queued events for the same hot URI must wait, not fail. A 5s budget made
# concurrent events for hot nodes exhaust their retries, move to the DLQ,
# and poison the account-wide index barrier, failing every subsequent
# ingestion chunk (parallel ingest). 300s matches the LLM/embedding scale;
# holders of the advisory lock release it as soon as the slow upsert lands.
_PROCESSING_LOCK_TIMEOUT_SECONDS = 300.0
_PROCESSING_LOCK_POLL_SECONDS = 0.05
_PROCESSING_CONNECTIONS = ContextVar("sql_outbox_processing_connections", default=None)
_INDEPENDENT_MAINTENANCE_LANES = ("PROJECT_GRAPH", "DREAM_MEMORY")


def _format_event_timestamp(value) -> str:
    if not value:
        return ""
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=UTC).isoformat()
    return str(value)


def _uri_processing_lock_key(uri: str, *, db_name: str = "") -> int:
    raw = (
        f"ogmemory:outbox:db:{len(db_name)}:{db_name}:uri:{uri}"
        if db_name
        else f"ogmemory:outbox:uri:{uri}"
    )
    digest = hashlib.sha256(raw.encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class SQLOutboxStore(PoolAdapterMixin):
    """Dialect-aware SQL outbox event storage.

    Stores OutboxEvents as rows in the ``outbox_events`` table.
    Locking uses ``UPDATE … RETURNING`` for atomic batch claims.
    """

    migration_runtime_writes = frozenset({
        'claim_agent_event', 'claim_batch', 'claim_processing_event', 'defer',
        'increment_retry', 'mark_done', 'mark_processing', 'move_to_dlq', 'processing_lock',
        'register_archive', 'register_delete', 'register_directory', 'register_once',
        'register_once_in_cursor', 'register_write', 'release', 'retry_failed', 'save_payload', 'try_acquire'
    })

    migration_read_methods = frozenset({
        'build_write_event', 'count_unfinished', 'current_max_seq', 'ensure_processing_owned', 'future_pending_delay',
        'get_event', 'get_event_status', 'is_event_current', 'list_pending', 'list_pending_events',
        'filter_pending_for_worker', 'list_pending_for_worker', 'list_recent', 'open_listener_connection',
        'worker_accepts_account', 'worker_batches',
    })

    supports_batch_claim = True
    enforces_predecessor_order = True
    notify_channel = "ogmem_outbox"

    def __init__(
        self,
        connection_string: str | None = None,
        fs: ContextFS | None = None,
        pool_size: int = 5,
        pool=None,
        dialect: str = "postgresql",
        per_tenant_cap: int = 4,
    ):
        driver = (
            getattr(pool, "sql_driver", None)
            or infer_sql_driver_for_dialect_or_dsn(
                getattr(pool, "sql_dialect", dialect),
                getattr(pool, "connection_string", getattr(pool, "_connection_string", connection_string)),
            )
        )
        if driver.name == "psycopg2":
            if not _HAS_PSYCOPG2:
                raise ImportError(
                    "psycopg2 is required for SQLOutboxStore. Install with: pip install psycopg2-binary"
                )
        else:
            driver.require_available("SQLOutboxStore")
        self._fs = fs
        self._per_tenant_cap = max(1, per_tenant_cap)
        self._tenant_selection = TenantSelection.from_environment()
        self._init_pool(pool, connection_string, pool_size, dialect)
        self.supports_batch_claim = self.sql_dialect.supports_batch_claim
        self._ensure_table()
        if self.supports_batch_claim and self.sql_dialect.capabilities.supports_rls:
            with self._connection_transaction(write=False) as conn, conn.cursor() as cur:
                cur.execute("SELECT current_user = 'ogmem_worker' OR rolsuper OR rolbypassrls "
                            "FROM pg_catalog.pg_roles WHERE rolname = current_user")
                row = cur.fetchone()
                self.supports_batch_claim = bool(row and row[0])

    # ------------------------------------------------------------------
    # Connection pool: PoolAdapterMixin provides the bounded standalone
    # pool; _create_connection uses this module's psycopg2 so unit tests
    # that patch it keep working.
    # ------------------------------------------------------------------

    def _create_connection(self):
        if self.sql_driver.name == "psycopg2":
            return psycopg2.connect(self._connection_string)
        return self.sql_driver.connect(self._connection_string)

    def _json(self, value):
        if self.sql_driver.name == "psycopg2" and Json is not None:
            return Json(value)
        return self.sql_driver.adapt_json(value)

    def _ts(self, value):
        return self.sql_driver.adapt_timestamp(value)

    def _lock_database_name(self, cur) -> str:
        if self.sql_dialect.capabilities.supports_xact_advisory_locks:
            return ""
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        if row and row[0]:
            return str(row[0])
        return str((self.sql_driver.parse_dsn(self._connection_string or "")).get("database") or "")

    def _in(self, column: str, values: list[str]) -> tuple[str, tuple]:
        if self.sql_dialect.driver_name == "psycopg2":
            return f"{column} = ANY(%s)", (values,)
        return self.sql_dialect.in_clause(column, values)

    def _not_in(self, column: str, values: list[str]) -> tuple[str, tuple]:
        if self.sql_dialect.driver_name == "psycopg2":
            return f"{column} <> ALL(%s)", (values,)
        return self.sql_dialect.not_in_clause(column, values)

    def _worker_account_filter(self) -> tuple[str, tuple]:
        selection = self._tenant_selection
        if selection.mode == "all":
            return "", ()
        predicate = self._in if selection.mode == "allow" else self._not_in
        sql, params = predicate("candidate.account_id", list(selection.accounts))
        return f"AND {sql}", params

    def _no_unfinished_predecessor(
        self, paused_projections: list[str] | None = None, *, ready_only: bool = True,
    ) -> tuple[str, tuple]:
        # Inspection includes consecutive due revisions up to the first claim or delayed retry.
        held = "" if ready_only else (
            f"AND (earlier.status = 'PROCESSING' OR earlier.next_retry_at > {self.sql_dialect.now_sql()})"
        )
        if paused_projections is None:
            excl_clause, excl_params = "", ()
        else:
            not_in_sql, excl_params = self._not_in("earlier.event_type", paused_projections)
            excl_clause = f"AND {not_in_sql}"
        sql = f"""
            NOT EXISTS (
                SELECT 1 FROM outbox_events AS earlier
                WHERE earlier.account_id = candidate.account_id
                  AND earlier.uri = candidate.uri
                  AND earlier.seq < candidate.seq
                  AND earlier.status IN ('PENDING', 'PROCESSING')
                  {held}
                  {excl_clause}
                  AND (earlier.event_type NOT IN ('PROJECT_GRAPH', 'DREAM_MEMORY')
                       OR candidate.event_type = earlier.event_type)
            )
        """
        return sql, excl_params

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _ensure_table(self) -> None:
        from fs.sql_adapter.schema import ensure_schema

        with self._schema_connection() as conn:
            ensure_schema(conn, self.sql_dialect)

    def _bind_queue(self, conn, account_id=None, *, uri=None):
        if not self.sql_dialect.capabilities.supports_rls:
            return
        from core.tenant_scope import current_tenant_scope

        if uri is not None:
            account_id = self._extract_account_id(uri)
        scope = current_tenant_scope()
        if account_id is not None or scope is not None:
            self.bind_tenant(conn, account_id if account_id is not None else scope.account_id)
        else:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL app.account_id = ''")
                cur.execute("SET LOCAL app.worker_mode = 'outbox_claim'")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _extract_account_id(self, uri: str) -> str:
        from fs.sql_adapter.sql_context_fs import parse_uri

        return parse_uri(uri)["account"]

    def _node_uri_to_directory_uri(self, node_uri: str) -> str:
        parts = node_uri.rstrip("/").rsplit("/", 1)
        return parts[0] + "/"

    def _collect_sibling_abstracts(self, node_uri: str, ctx: RequestContext) -> list[str]:
        self.bind_context(ctx)
        dir_uri = self._node_uri_to_directory_uri(node_uri)
        try:
            siblings = self._fs.list_children(dir_uri, ctx)
        except Exception:
            return []
        abstracts = []
        for sibling_uri in siblings[:20]:
            try:
                node = self._fs.read_node(sibling_uri, ctx)
                if node and node.abstract:
                    abstracts.append(node.abstract[:200])
            except Exception:
                continue
        return abstracts

    def _insert_event_in_cursor(self, cur, event: OutboxEvent, account_id: str) -> None:
        cur.execute(
            """
            INSERT INTO outbox_events
                (event_id, event_type, uri, account_id, payload,
                 status, retry_count, created_at, next_retry_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                event.event_id,
                event.event_type,
                event.uri,
                account_id,
                self._json(event.payload),
                event.status,
                event.retry_count,
                self._ts(event.created_at or datetime.now(UTC).isoformat()),
                self._ts(event.next_retry_at or None),
            ),
        )
        self.sql_dialect.notify_outbox(
            cur,
            self.notify_channel,
            json.dumps(
                {
                    "event_id": event.event_id,
                    "account_id": account_id,
                    "event_type": event.event_type,
                },
                ensure_ascii=False,
            ),
        )

    @staticmethod
    def _check_session_guard(account_id: str) -> None:
        from fs.sql_adapter.session_mutation import active_session_guard

        guard = active_session_guard()
        if guard is not None:
            if account_id != guard.ctx.account_id:
                guard.poison("outbox account does not match its mutation session")
            guard.check_active()

    def _insert_event(self, event: OutboxEvent, account_id: str) -> None:
        self._check_session_guard(account_id)
        with self._connection_transaction() as conn:
            self._bind_queue(conn, account_id)
            with conn.cursor() as cur:
                self._insert_event_in_cursor(cur, event, account_id)
        from commit.outbox_scope import record_persisted_event
        record_persisted_event(event.uri, event.event_id)

    def _row_to_event(self, row) -> tuple[str, OutboxEvent]:
        # Claim rows append sequence and ownership fields after the event data.
        (
            event_id,
            event_type,
            uri,
            payload_raw,
            status,
            retry_count,
            created_at,
            next_retry_at,
        ) = row[:8]
        payload = decode_json_value(payload_raw, {}) or {}
        event = OutboxEvent(
            event_id=event_id,
            event_type=event_type,
            uri=uri,
            payload=payload,
            status=status,
            retry_count=retry_count,
            created_at=_format_event_timestamp(created_at),
            next_retry_at=_format_event_timestamp(next_retry_at),
        )
        if len(row) > 8:
            event._outbox_seq = row[8]
        if len(row) >= 11:
            event._outbox_claim = (row[9], row[10])
        return uri, event

    def _claim_filter(self, event):
        claim = getattr(event, "_outbox_claim", None)
        if claim is None:
            return " AND status <> 'CANCELLED'", ()
        return " AND status = 'PROCESSING' AND worker_id = %s AND locked_at = %s", (claim[0], self._ts(claim[1]))

    def ensure_processing_owned(self, event: OutboxEvent, node_uri: str) -> None:
        """Validate the claim within the URI lock that protects its side effects."""
        claim = getattr(event, "_outbox_claim", None)
        if claim is None:
            return
        conn = (_PROCESSING_CONNECTIONS.get() or {}).get((self._connection_string, node_uri))
        if conn is None or self.sql_driver.is_closed(conn):
            raise RuntimeError("Outbox URI processing lock is required")
        with conn.cursor() as cur:
            cur.execute("SELECT status, worker_id, locked_at FROM outbox_events "
                        "WHERE event_id = %s AND uri = %s", (event.event_id, node_uri))
            row = cur.fetchone()
        # A verified worker can finish its cleanup after source relocation.
        if (row is None or row[0] == "CANCELLED") and getattr(event, "_outbox_verified_connection", None) is conn:
            return
        if row is None:
            raise RuntimeError("Outbox processing claim changed")
        row_ts = decode_utc_timestamp(row[2])
        claim_ts = decode_utc_timestamp(claim[1])
        actual = (row[0], row[1], row_ts if row_ts is not None else row[2])
        expected = ("PROCESSING", claim[0], claim_ts if claim_ts is not None else claim[1])
        if actual != expected:
            raise RuntimeError("Outbox processing claim changed")
        event._outbox_verified_connection = conn

    def _check_claim_update(self, cur, event, node_uri):
        if getattr(event, "_outbox_claim", None) is not None and cur.rowcount == 0:
            if self.sql_driver.name == "pymysql":
                ownership, claim = self._claim_filter(event)
                cur.execute(
                    "SELECT 1 FROM outbox_events WHERE event_id = %s AND uri = %s" + ownership,
                    (event.event_id, node_uri, *claim),
                )
                if cur.fetchone() is not None:
                    return
            self.ensure_processing_owned(event, node_uri)

    # ------------------------------------------------------------------
    # OutboxStore Protocol
    # ------------------------------------------------------------------

    def register_once_in_cursor(self, cur, event: OutboxEvent, ctx: RequestContext) -> bool:
        """Insert a unique event inside a caller-owned SQL transaction; return True when newly inserted."""
        self.bind_context(ctx)
        self._check_session_guard(ctx.account_id)
        if self._event_status_in_cursor(cur, ctx.account_id, event.uri, event.event_id) is not None:
            return False
        self._insert_event_in_cursor(cur, event, ctx.account_id)
        return True

    def register_once(self, event: OutboxEvent, ctx: RequestContext) -> None:
        self.bind_context(ctx)
        if self.get_event_status(event.uri, event.event_id) is not None:
            return
        with self.processing_lock(event.uri):
            if self.get_event_status(event.uri, event.event_id) is None:
                self._insert_event(event, ctx.account_id)

    def save_payload(self, event: OutboxEvent) -> None:
        ownership, claim = self._claim_filter(event)
        with self._connection_transaction() as conn:
            self._bind_queue(conn, uri=event.uri)
            with conn.cursor() as cur:
                cur.execute("UPDATE outbox_events SET payload = %s WHERE event_id = %s" + ownership,
                            (self._json(event.payload), event.event_id, *claim))
                self._check_claim_update(cur, event, event.uri)

    def build_write_event(self, node: ContextNode) -> OutboxEvent:
        """Build an OutboxEvent for a node write without persisting it.

        Used by SQLContextFS.write_node_with_outbox to insert the event
        in the same transaction as the node write.
        """
        from commit.code_resource_events import build_code_resource_write_event

        return build_code_resource_write_event(node)

    def register_write(self, node: ContextNode, ctx: RequestContext) -> OutboxEvent:
        self.bind_context(ctx)
        event = self.build_write_event(node)
        account_id = self._extract_account_id(node.uri)
        self._insert_event(event, account_id)
        return event

    def register_delete(self, uri: str, ctx: RequestContext) -> OutboxEvent:
        self.bind_context(ctx)
        event = self.build_delete_event(uri)
        account_id = self._extract_account_id(uri)
        self._insert_event(event, account_id)
        return event

    @staticmethod
    def build_delete_event(uri: str) -> OutboxEvent:
        """Build a self-contained DELETE event without persisting it."""
        from commit.code_resource_events import build_code_resource_delete_event

        return build_code_resource_delete_event(uri)

    def register_archive(self, uri: str, ctx: RequestContext, *, record_ids: list[str] | None = None) -> OutboxEvent:
        """Register a node archive for index synchronization.

        Pre-computes ids_to_delete so the worker can remove vector records
        for the archived node.

        Args:
            uri: URI of the archived node
            ctx: RequestContext for this operation

        Returns:
            OutboxEvent that was registered
        """
        self.bind_context(ctx)
        from core.models import IndexRecord

        l2_uri = uri.rstrip("/") + "/content.md"
        ids_to_delete = [
            IndexRecord.generate_id(uri, 0),
            IndexRecord.generate_id(uri, 1),
            IndexRecord.generate_id(l2_uri, 2),
        ]
        event = OutboxEvent(
            event_id=str(uuid.uuid4()),
            event_type=EventType.ARCHIVE_CONTEXT.value,
            uri=uri,
            payload={"ids_to_delete": record_ids if record_ids is not None else ids_to_delete},
            status="PENDING",
        )
        account_id = self._extract_account_id(uri)
        self._insert_event(event, account_id)
        return event

    def register_directory(self, node: ContextNode, ctx: RequestContext) -> OutboxEvent:
        self.bind_context(ctx)
        dir_uri = self._node_uri_to_directory_uri(node.uri)
        abstracts = self._collect_sibling_abstracts(node.uri, ctx)

        payload = {
            "directory_uri": dir_uri,
            "child_abstracts": abstracts,
            "filters": {
                "account_id": ctx.account_id,
                "owner_space": node.owner_space,
            },
        }

        event = OutboxEvent(
            event_id=str(uuid.uuid4()),
            event_type=EventType.UPSERT_DIRECTORY.value,
            uri=dir_uri,
            payload=payload,
            status="PENDING",
        )
        account_id = self._extract_account_id(node.uri)
        self._insert_event(event, account_id)
        return event

    def pending_account_ids(self) -> list[str]:
        with self._connection_transaction(write=False) as conn, conn.cursor() as cur:
            cur.execute("SELECT q.account_id FROM outbox_known_accounts q "
                        "LEFT JOIN cp_accounts a ON a.account_id = q.account_id "
                        "WHERE a.status IS NULL OR a.status = 'active' ORDER BY q.account_id")
            return [row[0] for row in cur.fetchall()]

    def current_max_seq(self, account_ids: list[str] | None = None) -> int:
        """Return the highest outbox sequence visible at the start of a polling drain."""
        if account_ids == []:
            return 0
        if self.sql_dialect.capabilities.supports_rls and not self.supports_batch_claim and account_ids and len(account_ids) > 1:
            return max(self.current_max_seq([account]) for account in dict.fromkeys(account_ids))
        conn = self._get_connection()
        try:
            self._bind_queue(conn, account_ids[0] if account_ids and len(account_ids) == 1 else None)
            with conn.cursor() as cur:
                if account_ids is None:
                    cur.execute("SELECT COALESCE(MAX(seq), 0) FROM outbox_events")
                else:
                    in_sql, in_params = self._in("account_id", account_ids)
                    cur.execute(f"SELECT COALESCE(MAX(seq), 0) FROM outbox_events WHERE {in_sql}", in_params)
                row = cur.fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)
        return int(row[0] or 0) if row else 0

    def list_pending_for_worker(
        self, account_id: str, *, max_seq: int | None, exclude_event_types: list[str],
        exclude_event_ids: list[str] | None = None,
    ) -> list[tuple[str, OutboxEvent]]:
        if not self.worker_accepts_account(account_id):
            return []
        return self.list_pending(
            account_id, ready_only=True, max_seq=max_seq, exclude_event_types=exclude_event_types,
            exclude_event_ids=exclude_event_ids, limit=self._per_tenant_cap,
        )

    def worker_accepts_account(self, account_id: str) -> bool:
        return self._tenant_selection.includes(account_id)

    def filter_pending_for_worker(
        self, events: list[tuple[str, OutboxEvent]],
    ) -> list[tuple[str, OutboxEvent]]:
        if self._tenant_selection.mode == "all":
            return events
        return [(uri, event) for uri, event in events if self.worker_accepts_account(self._extract_account_id(uri))]

    def worker_batches(self, events: list[tuple[str, OutboxEvent]], limit: int):
        """Preserve request order while bounding each tenant's batch share."""
        batch = []
        counts: dict[str, int] = {}
        for uri, event in events:
            account = self._extract_account_id(uri)
            if len(batch) == limit or counts.get(account, 0) == self._per_tenant_cap:
                yield batch
                batch, counts = [], {}
            batch.append((uri, event))
            counts[account] = counts.get(account, 0) + 1
        if batch:
            yield batch

    def list_pending(
        self, account_id: str, *, max_seq: int | None = None,
        exclude_event_types: list[str] | None = None, exclude_event_ids: list[str] | None = None,
        limit: int | None = None, ready_only: bool = False,
    ) -> list[tuple[str, OutboxEvent]]:
        """List due events and expired claims. Workers select ready lane heads before limiting."""
        d = self.sql_dialect
        now_sql = d.now_sql()
        excluded = exclude_event_types or []
        paused = [t for t in _INDEPENDENT_MAINTENANCE_LANES if t in excluded] if excluded else None
        pred_sql, pred_params = self._no_unfinished_predecessor(paused, ready_only=ready_only)
        seq_sql = " AND candidate.seq <= %s" if max_seq is not None else ""
        params: tuple = (account_id, max_seq) if max_seq is not None else (account_id,)
        excl_sql, excl_params = self._not_in("candidate.event_type", excluded) if excluded else ("1=1", ())
        tried_sql, tried_params = (self._not_in("candidate.event_id", exclude_event_ids)
                                   if exclude_event_ids else ("1=1", ()))
        limit_sql = "LIMIT %s" if limit is not None else ""
        params += excl_params + tried_params + pred_params + ((limit,) if limit is not None else ())
        conn = self._get_connection()
        try:
            self._bind_queue(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT candidate.event_id, candidate.event_type, candidate.uri,
                           candidate.payload, candidate.status, candidate.retry_count,
                           candidate.created_at, candidate.next_retry_at
                    FROM outbox_events AS candidate
                    WHERE candidate.account_id = %s{seq_sql}
                      AND (
                          (candidate.status = 'PENDING' AND (candidate.next_retry_at IS NULL OR candidate.next_retry_at <= {now_sql}))
                          OR (candidate.status = 'PROCESSING' AND candidate.locked_at < {d.fixed_interval_ago(5, 'minutes')})
                      )
                      AND {excl_sql} AND {tried_sql} AND {pred_sql}
                    ORDER BY {d.order_nulls_last('candidate.seq')}, candidate.created_at ASC
                    {limit_sql}
                    """,
                    params,
                )
                rows = cur.fetchall()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)

        return [self._row_to_event(row) for row in rows]

    def future_pending_delay(
        self, account_ids: list[str] | None, *, exclude_event_types: list[str] | None = None,
    ) -> float | None:
        """Find the next retry. None scans all accounts and includes overdue retries."""
        if account_ids == []:
            return None
        excluded = exclude_event_types or []
        with self._borrowed_connection() as conn:
            if (self.sql_dialect.capabilities.supports_rls and not self.supports_batch_claim
                    and account_ids and len(account_ids) > 1):
                delays = (self._pending_delay(conn, [account], excluded) for account in dict.fromkeys(account_ids))
                return min((delay for delay in delays if delay is not None), default=None)
            return self._pending_delay(conn, account_ids, excluded)

    def _pending_delay(self, conn, account_ids, excluded):
        """Bind each tenant in its own transaction on the borrowed connection."""
        d = self.sql_dialect
        excl_sql, excl_params = self._not_in("candidate.event_type", excluded)
        params: tuple = excl_params
        if account_ids is None:
            paused_projections = [t for t in _INDEPENDENT_MAINTENANCE_LANES if t in excluded]
            pred_sql, pred_params = self._no_unfinished_predecessor(paused_projections)
            scope = f"AND {pred_sql}"
            params += pred_params
        else:
            acct_sql, acct_params = self._in("candidate.account_id", account_ids)
            scope = f"AND {acct_sql} AND candidate.next_retry_at > {d.now_sql()}"
            params += acct_params
        tenant_filter, tenant_params = self._worker_account_filter()
        params += tenant_params
        with sql_transaction_outcome(conn):
            self._bind_queue(conn, account_ids[0] if account_ids and len(account_ids) == 1 else None)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT {d.epoch_diff_from_now('MIN(candidate.next_retry_at)')}
                    FROM outbox_events AS candidate
                    WHERE candidate.status = 'PENDING' AND candidate.next_retry_at IS NOT NULL
                      AND {excl_sql}
                      {scope}
                      {tenant_filter}
                      AND NOT EXISTS (SELECT 1 FROM cp_accounts tenant
                          WHERE tenant.account_id = candidate.account_id AND tenant.status <> 'active')
                    """,
                    params,
                )
                row = cur.fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def list_pending_events(self, references) -> list[tuple[str, OutboxEvent]]:
        """Load requested events and their unfinished per-URI predecessors."""
        references = tuple(references)
        if not references:
            return []
        d = self.sql_dialect
        accounts = {self._extract_account_id(uri) for uri, _ in references} if d.capabilities.supports_rls else set()
        if not self.supports_batch_claim and len(accounts) > 1:
            grouped = {}
            for uri, event_id in references:
                grouped.setdefault(self._extract_account_id(uri), []).append((uri, event_id))
            events = [event for group in grouped.values() for event in self.list_pending_events(group)]
            return sorted(events, key=lambda item: getattr(item[1], "_outbox_seq", None) or 0)
        in_sql, in_params = d.tuple_in_clause(("requested.uri", "requested.event_id"), references)
        conn = self._get_connection()
        try:
            self._bind_queue(conn, next(iter(accounts)) if len(accounts) == 1 else None)
            with conn.cursor() as cur:
                cur.execute(
                    f"""SELECT candidate.event_id, candidate.event_type,
                               candidate.uri, candidate.payload, candidate.status,
                               candidate.retry_count, candidate.created_at, candidate.next_retry_at, candidate.seq
                            FROM outbox_events AS candidate
                            WHERE candidate.status IN ('PENDING', 'PROCESSING')
                              AND EXISTS (
                                SELECT 1 FROM outbox_events AS requested
                                WHERE {in_sql}
                                  AND requested.account_id = candidate.account_id
                                  AND requested.uri = candidate.uri
                                  AND (candidate.event_id = requested.event_id
                                       OR candidate.seq < requested.seq))
                            ORDER BY {d.order_nulls_last('candidate.seq')}""",
                    in_params,
                )
                rows = cur.fetchall()
            conn.commit()
        except InactiveAccountError:
            conn.rollback()
            return []
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)
        return [self._row_to_event(row) for row in rows]

    def list_recent(self, account_id: str, limit: int = 200) -> list[tuple[str, OutboxEvent]]:
        """Return recent live and failed index tasks for the task center."""
        conn = self._get_connection()
        try:
            self._bind_queue(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT event_id, event_type, uri, payload, status,
                           retry_count, created_at, next_retry_at
                    FROM outbox_events
                    WHERE account_id = %s
                      AND status IN ('PENDING', 'PROCESSING', 'FAILED')
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (account_id, limit),
                )
                rows = cur.fetchall()
        finally:
            conn.rollback()
            self._return_connection(conn)

        return [self._row_to_event(row) for row in rows]

    def get_event(self, account_id: str, event_id: str) -> OutboxEvent | None:
        """Return one task scoped to an account."""
        conn = self._get_connection()
        try:
            self._bind_queue(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT event_id, event_type, uri, payload, status,
                           retry_count, created_at, next_retry_at
                    FROM outbox_events
                    WHERE account_id = %s AND event_id = %s
                    """,
                    (account_id, event_id),
                )
                row = cur.fetchone()
        finally:
            conn.rollback()
            self._return_connection(conn)
        return self._row_to_event(row)[1] if row else None

    @staticmethod
    def _event_status_in_cursor(cur, account_id: str, node_uri: str, event_id: str) -> str | None:
        cur.execute(
            "SELECT status FROM outbox_events WHERE account_id = %s AND uri = %s AND event_id = %s",
            (account_id, node_uri, event_id),
        )
        row = cur.fetchone()
        return row[0] if row else None

    def get_event_status(self, node_uri: str, event_id: str) -> str | None:
        account_id = self._extract_account_id(node_uri)
        conn = self._get_connection()
        try:
            self._bind_queue(conn, account_id)
            with conn.cursor() as cur:
                return self._event_status_in_cursor(cur, account_id, node_uri, event_id)
        finally:
            conn.rollback()
            self._return_connection(conn)

    def retry_failed(self, account_id: str, event: OutboxEvent) -> OutboxEvent | None:
        """Atomically requeue a failed task with a fresh retry budget."""
        d = self.sql_dialect
        payload = dict(event.payload)
        payload.pop("failure_reason", None)
        with self._connection_transaction() as conn:
            self._bind_queue(conn, account_id)
            with conn.cursor() as cur:
                if d.capabilities.supports_returning:
                    cur.execute(
                        """
                        UPDATE outbox_events
                        SET status = 'PENDING', retry_count = 0, payload = %s,
                            next_retry_at = NULL, worker_id = NULL, locked_at = NULL
                        WHERE account_id = %s AND event_id = %s AND status = 'FAILED'
                        RETURNING event_id, event_type, uri, payload, status,
                                  retry_count, created_at, next_retry_at
                        """,
                        (self._json(payload), account_id, event.event_id),
                    )
                    row = cur.fetchone()
                else:
                    cur.execute(
                        """
                        UPDATE outbox_events
                        SET status = 'PENDING', retry_count = 0, payload = %s,
                            next_retry_at = NULL, worker_id = NULL, locked_at = NULL
                        WHERE account_id = %s AND event_id = %s AND status = 'FAILED'
                        """,
                        (self._json(payload), account_id, event.event_id),
                    )
                    if cur.rowcount:
                        cur.execute(
                            """
                            SELECT event_id, event_type, uri, payload, status,
                                   retry_count, created_at, next_retry_at
                            FROM outbox_events
                            WHERE account_id = %s AND event_id = %s
                            """,
                            (account_id, event.event_id),
                        )
                        row = cur.fetchone()
                    else:
                        row = None
                if row:
                    d.notify_outbox(
                        cur,
                        self.notify_channel,
                        json.dumps({
                            "event_id": event.event_id,
                            "account_id": account_id,
                            "event_type": event.event_type,
                        }, ensure_ascii=False),
                    )
        return self._row_to_event(row)[1] if row else None

    def claim_batch(
        self,
        worker_id: str,
        limit: int = 100,
        timeout_seconds: int = 300,
        *,
        exclude_event_types: list[str] | None = None,
        event_ids: list[str] | None = None,
    ) -> list[tuple[str, OutboxEvent]]:
        """Claim ready work with ordered node and revision-fenced graph lanes."""
        d = self.sql_dialect
        now_sql = d.now_sql()
        excluded = exclude_event_types or []
        paused_projections = [t for t in _INDEPENDENT_MAINTENANCE_LANES if t in excluded]
        excl_sql, excl_params = self._not_in("candidate.event_type", excluded)
        tenant_filter, tenant_params = self._worker_account_filter()
        pred_sql, pred_params = self._no_unfinished_predecessor(paused_projections)
        if event_ids is not None:
            id_sql, id_params = self._in("candidate.event_id", event_ids)
            scope = f" AND {id_sql}"
        else:
            scope, id_params = "", ()
        eligible = f"""(
            (candidate.status = 'PENDING' AND
                (candidate.next_retry_at IS NULL OR candidate.next_retry_at <= {now_sql}))
            OR (candidate.status = 'PROCESSING' AND candidate.locked_at < {d.interval_seconds_ago()})
        )"""
        active_account = """NOT EXISTS (
            SELECT 1 FROM cp_accounts tenant
            WHERE tenant.account_id = candidate.account_id AND tenant.status <> 'active'
        )"""
        ordering = f"{d.order_nulls_last('candidate.seq')}, candidate.created_at ASC, candidate.event_id"
        lock_one = d.format_limit_lock("1", lock_clause="FOR UPDATE OF candidate SKIP LOCKED")
        held_session_locks: set[int] = set()
        rows = []
        claimed_by_account: dict[str, int] = {}
        with self._borrowed_connection() as conn:
            try:
                with sql_transaction_outcome(conn, write=True):
                    self._bind_queue(conn)
                    with conn.cursor() as cur:
                        lock_db = self._lock_database_name(cur)
                        busy: list[str] = []
                        while (remaining := limit - len(rows)) > 0:
                            already_claimed = [row[0] for row in rows]
                            busy_sql, busy_params = self._not_in("candidate.event_id", busy + already_claimed)
                            full_accounts = [account for account, count in claimed_by_account.items()
                                             if count == self._per_tenant_cap]
                            quota_sql, quota_params = self._not_in("candidate.account_id", full_accounts)
                            params = (timeout_seconds, *busy_params, *excl_params, *id_params, *tenant_params,
                                      *quota_params, *pred_params, remaining)
                            cur.execute(
                                f"""
                                    SELECT candidate.event_id, candidate.uri, candidate.account_id
                                    FROM outbox_events AS candidate
                                    WHERE {eligible}
                                      AND {busy_sql}
                                      AND {excl_sql}
                                      {scope}
                                      {tenant_filter}
                                      AND {quota_sql}
                                      AND {pred_sql}
                                      AND {active_account}
                                    ORDER BY ROW_NUMBER() OVER (
                                        PARTITION BY candidate.account_id ORDER BY {ordering}
                                    ), {ordering}
                                    LIMIT %s
                                """,
                                params,
                            )
                            ready = cur.fetchall()
                            previous_busy = len(busy)
                            for event_id, uri, account_id in ready:
                                claimed = claimed_by_account.get(account_id, 0)
                                if claimed == self._per_tenant_cap:
                                    continue
                                lock_key = _uri_processing_lock_key(uri, db_name=lock_db)
                                if d.capabilities.supports_xact_advisory_locks:
                                    if not d.try_xact_lock(cur, lock_key):
                                        busy.append(event_id)
                                        continue
                                elif lock_key not in held_session_locks:
                                    if not d.try_session_lock(cur, lock_key):
                                        busy.append(event_id)
                                        continue
                                    held_session_locks.add(lock_key)
                                cur.execute(
                                    f"SELECT 1 FROM outbox_events AS candidate "
                                    f"WHERE candidate.event_id = %s AND {eligible} "
                                    f"AND {pred_sql} AND {active_account} {lock_one}",
                                    (event_id, timeout_seconds, *pred_params),
                                )
                                if cur.fetchone() is None:
                                    busy.append(event_id)
                                    continue
                                if d.capabilities.supports_returning:
                                    cur.execute(
                                        f"""
                                        UPDATE outbox_events SET status = 'PROCESSING',
                                            worker_id = %s, locked_at = {now_sql}
                                        WHERE event_id = %s
                                        RETURNING event_id, event_type, uri, payload, status,
                                                  retry_count, created_at, next_retry_at,
                                                  seq, worker_id, locked_at
                                        """,
                                        (worker_id, event_id),
                                    )
                                    rows.append(cur.fetchone())
                                else:
                                    cur.execute(
                                        f"UPDATE outbox_events SET status = 'PROCESSING', "
                                        f"worker_id = %s, locked_at = {now_sql} WHERE event_id = %s",
                                        (worker_id, event_id),
                                    )
                                    cur.execute(
                                        "SELECT event_id, event_type, uri, payload, status, "
                                        "retry_count, created_at, next_retry_at, seq, worker_id, locked_at "
                                        "FROM outbox_events WHERE event_id = %s",
                                        (event_id,),
                                    )
                                    rows.append(cur.fetchone())
                                claimed_by_account[account_id] = claimed + 1
                            if len(ready) < remaining and len(busy) == previous_busy:
                                break
            finally:
                if held_session_locks and not self.sql_driver.is_closed(conn):
                    try:
                        with conn.cursor() as cur:
                            for lock_key in held_session_locks:
                                d.release_session_lock(cur, lock_key)
                        conn.rollback()
                    except Exception:
                        conn.close()

        return [self._row_to_event(row) for row in rows]

    def count_unfinished(
        self, account_id: str | None = None, *, exclude_event_types: list[str] | None = None,
    ) -> dict[str, int]:
        """Count unfinished tasks, optionally excluding a paused feature for readiness."""
        d = self.sql_dialect
        conn = self._get_connection()
        params: list[object] = []
        where = "WHERE status IN ('PENDING', 'PROCESSING', 'FAILED')"
        if account_id:
            where += " AND account_id = %s"
            params.append(account_id)
        if exclude_event_types:
            not_in_sql, not_in_params = self._not_in("event_type", exclude_event_types)
            where += f" AND {not_in_sql}"
            params.extend(not_in_params)
        try:
            self._bind_queue(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        {d.count_where("status = 'PENDING'")} AS pending,
                        {d.count_where("status = 'PROCESSING'")} AS processing,
                        {d.count_where("status = 'FAILED'")} AS failed
                    FROM outbox_events
                    {where}
                    """,
                    tuple(params),
                )
                row = cur.fetchone() or (0, 0, 0)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)

        pending = int(row[0] or 0)
        processing = int(row[1] or 0)
        failed = int(row[2] or 0)
        return {"pending": pending, "processing": processing,
                "failed": failed, "total": pending + processing}

    def open_listener_connection(self):
        """Create a dedicated autocommit connection for LISTEN/NOTIFY."""
        if not self.sql_dialect.capabilities.supports_notify:
            raise NotImplementedError(
                f"SQL dialect {self.sql_dialect.name!r} does not support LISTEN/NOTIFY"
            )
        conn = psycopg2.connect(self._connection_string)
        conn.set_session(autocommit=True)
        with conn.cursor() as cur:
            cur.execute(f"LISTEN {self.notify_channel}")
        return conn

    @contextmanager
    def processing_lock(self, node_uri: str, *, timeout_seconds: float = _PROCESSING_LOCK_TIMEOUT_SECONDS):
        """Serialize all side effects for one URI across worker processes."""
        d = self.sql_dialect
        driver = self.sql_driver
        connections = _PROCESSING_CONNECTIONS.get() or {}
        current = connections.get((self._connection_string, node_uri))
        if current is not None:
            with current.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            yield
            return
        if driver.name == "psycopg2":
            conn = psycopg2.connect(self._connection_string, connect_timeout=_PROCESSING_LOCK_CONNECT_TIMEOUT_SECONDS)
            conn.set_session(autocommit=True)
        else:
            conn = driver.connect(self._connection_string, connect_timeout=_PROCESSING_LOCK_CONNECT_TIMEOUT_SECONDS, autocommit=True)
        acquired = False
        lifetime = ExitStack()
        lock_key = _uri_processing_lock_key(node_uri)
        try:
            deadline = time.monotonic() + timeout_seconds
            with conn.cursor() as cur:
                if d.capabilities.supports_rls:
                    account_id = self._extract_account_id(node_uri)
                    cur.execute("SELECT set_config('app.account_id', %s, false)", (account_id,))
                lock_key = _uri_processing_lock_key(node_uri, db_name=self._lock_database_name(cur))
                while True:
                    acquired = d.try_session_lock(cur, lock_key)
                    if acquired:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        exc = TimeoutError("timed out acquiring URI processing lock")
                        exc.write_not_started = True
                        raise exc
                    time.sleep(min(_PROCESSING_LOCK_POLL_SECONDS, remaining))
                if d.capabilities.supports_rls:
                    if not try_session_account_fence(conn, cur, account_id):
                        exc = AccountFenceBusyError("Tenant lifecycle operation in progress")
                        exc.write_not_started = True
                        raise exc
                    lifetime.enter_context(account_fence_scope(conn, account_id))
                    try:
                        lock_active_account(conn, cur, account_id, wait=False)
                    except InactiveAccountError as exc:
                        exc.write_not_started = True
                        raise
            token = _PROCESSING_CONNECTIONS.set({**connections, (self._connection_string, node_uri): conn})
            try:
                yield
            finally:
                _PROCESSING_CONNECTIONS.reset(token)
        finally:
            lifetime.close()
            if acquired and not driver.is_closed(conn):
                try:
                    with conn.cursor() as cur:
                        d.release_session_lock(cur, lock_key)
                except Exception:
                    conn.close()
            if not driver.is_closed(conn):
                conn.close()

    @contextmanager
    def claim_processing_event(self, event: OutboxEvent, node_uri: str, worker_id: str):
        with self.processing_lock(node_uri):
            yield self.try_acquire(event, node_uri, worker_id)

    @contextmanager
    def claim_agent_event(self, event: OutboxEvent, worker_id: str):
        """Reload checkpoints under the URI lock and hold it through acknowledgement."""
        with ExitStack() as stack:
            try:
                stack.enter_context(self.processing_lock(event.uri, timeout_seconds=0))
            except (TimeoutError, AccountFenceBusyError, InactiveAccountError):
                yield False
                return
            if getattr(event, "_outbox_claim", None) is not None:
                try:
                    self.ensure_processing_owned(event, event.uri)
                except RuntimeError:
                    yield False
                    return
            ctx = RequestContext(**event.payload["context"])
            fresh = self.get_event(ctx.account_id, event.event_id)
            if fresh is None or fresh.status not in {"PENDING", "PROCESSING"}:
                yield False
                return
            event.payload, event.retry_count = fresh.payload, fresh.retry_count
            event.status, event.next_retry_at = fresh.status, fresh.next_retry_at
            next_retry_dt = decode_utc_timestamp(event.next_retry_at)
            if next_retry_dt is not None and next_retry_dt > datetime.now(UTC):
                yield False
                return
            if getattr(event, "_outbox_claim", None) is None and not self.try_acquire(event, event.uri, worker_id):
                yield False
                return
            yield True

    def mark_processing(self, event: OutboxEvent, node_uri: str) -> None:
        ownership, claim = self._claim_filter(event)
        with self._connection_transaction() as conn:
            self._bind_queue(conn, uri=node_uri)
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE outbox_events SET status = 'PROCESSING' WHERE event_id = %s" + ownership,
                    (event.event_id, *claim),
                )
                self._check_claim_update(cur, event, node_uri)
        event.status = "PROCESSING"

    def is_event_current(
        self,
        event_id: str,
        node_uri: str | None = None,
    ) -> bool:
        """Return whether a persisted event remains current, including DONE and FAILED."""
        conn = self._get_connection()
        try:
            self._bind_queue(conn, uri=node_uri)
            with conn.cursor() as cur:
                if node_uri is None:
                    cur.execute(
                        "SELECT 1 FROM outbox_events WHERE event_id = %s AND status <> 'CANCELLED'",
                        (event_id,),
                    )
                else:
                    cur.execute(
                        "SELECT 1 FROM outbox_events WHERE event_id = %s AND uri = %s AND status <> 'CANCELLED'",
                        (event_id, node_uri),
                    )
                exists = cur.fetchone() is not None
            conn.commit()
            return exists
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)

    def mark_done(self, event: OutboxEvent, node_uri: str) -> None:
        d = self.sql_dialect
        receipt_sql = d.projection_receipt_sql()
        ownership, claim = self._claim_filter(event)
        with self._connection_transaction() as conn:
            self._bind_queue(conn, uri=node_uri)
            with conn.cursor() as cur:
                returning_row = None
                if event.event_type == EventType.EXTRACT_AGENT_MEMORY.value:
                    audit = {key: event.payload[key] for key in ("trace_uri", "value_reviews") if key in event.payload}
                    cur.execute("UPDATE outbox_events SET status = 'DONE', payload = %s WHERE event_id = %s" + ownership,
                                (self._json(audit), event.event_id, *claim))
                elif d.capabilities.supports_returning:
                    cur.execute(
                        f"UPDATE outbox_events SET status = 'DONE', payload = {receipt_sql}, "
                        "worker_id = NULL, locked_at = NULL "
                        "WHERE event_id = %s AND uri = %s" + ownership + " RETURNING account_id",
                        (event.event_id, node_uri, *claim),
                    )
                    if cur.rowcount:
                        returning_row = cur.fetchone()
                else:
                    cur.execute(
                        f"UPDATE outbox_events SET status = 'DONE', payload = {receipt_sql}, "
                        "worker_id = NULL, locked_at = NULL "
                        "WHERE event_id = %s AND uri = %s" + ownership,
                        (event.event_id, node_uri, *claim),
                    )
                updated_rows = cur.rowcount
                self._check_claim_update(cur, event, node_uri)
                if (updated_rows and event.event_type == EventType.UPSERT_CONTEXT.value
                        and event.payload.get("content_rev") is not None):
                    if d.capabilities.supports_returning:
                        account_id = returning_row[0]
                    else:
                        cur.execute(
                            "SELECT account_id FROM outbox_events WHERE event_id = %s AND uri = %s",
                            (event.event_id, node_uri),
                        )
                        acct_row = cur.fetchone()
                        account_id = acct_row[0] if acct_row else self._extract_account_id(node_uri)
                    if d.driver_name == "psycopg2":
                        meta_expr = (
                            "jsonb_set(jsonb_set(metadata, '{shared_projection_ready}', 'true'::jsonb, true), "
                            "'{indexed_content_rev}', %s::jsonb, true)"
                        )
                    else:
                        meta_ready = d.json_set_path("metadata", "shared_projection_ready", "'true'")
                        meta_expr = d.json_set_path(meta_ready, "indexed_content_rev")
                    cur.execute(
                        f"""UPDATE context_nodes SET metadata = {meta_expr}
                        WHERE account_id = %s AND uri = %s AND owner_space LIKE 'space:%%' AND status = 'ACTIVE'
                          AND {d.json_extract_text('metadata', 'shared_projection_event_id')} = %s AND version = %s""",
                        (self._json(event.payload["content_rev"]), account_id, node_uri,
                         event.event_id, event.payload["content_rev"]),
                    )
        if updated_rows:
            event.status = "DONE"

    def move_to_dlq(self, event: OutboxEvent, node_uri: str) -> None:
        ownership, claim = self._claim_filter(event)
        with self._connection_transaction() as conn:
            self._bind_queue(conn, uri=node_uri)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE outbox_events
                    SET status = 'FAILED', payload = %s
                    WHERE event_id = %s
                    """ + ownership,
                    (self._json(event.payload), event.event_id, *claim),
                )
                self._check_claim_update(cur, event, node_uri)
        event.status = "FAILED"

    def increment_retry(
        self,
        event: OutboxEvent,
        node_uri: str,
        next_retry_at: datetime | None = None,
    ) -> None:
        ownership, claim = self._claim_filter(event)
        with self._connection_transaction() as conn:
            self._bind_queue(conn, uri=node_uri)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE outbox_events
                    SET retry_count = retry_count + 1,
                        status = 'PENDING',
                        payload = %s,
                        next_retry_at = %s,
                        worker_id = NULL,
                        locked_at = NULL
                    WHERE event_id = %s
                    """ + ownership,
                    (self._json(event.payload), self._ts(next_retry_at), event.event_id, *claim),
                )
                self._check_claim_update(cur, event, node_uri)
        event.retry_count += 1
        event.status = "PENDING"
        if next_retry_at:
            event.next_retry_at = next_retry_at.isoformat()

    def defer(
        self,
        event: OutboxEvent,
        node_uri: str,
        next_retry_at: datetime,
    ) -> None:
        """Reschedule an owned wakeup while its projection is progressing."""
        ownership, claim = self._claim_filter(event)
        with self._connection_transaction() as conn:
            self._bind_queue(conn, uri=node_uri)
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE outbox_events SET status = 'PENDING', next_retry_at = %s, "
                    "worker_id = NULL, locked_at = NULL "
                    "WHERE event_id = %s AND uri = %s" + ownership,
                    (self._ts(next_retry_at), event.event_id, node_uri, *claim),
                )
                self._check_claim_update(cur, event, node_uri)
        event.status = "PENDING"
        event.next_retry_at = next_retry_at.isoformat()

    def try_acquire(
        self,
        event: OutboxEvent,
        node_uri: str,
        worker_id: str,
        timeout_seconds: int = 300,
    ) -> bool:
        """Atomically claim an event while respecting per-URI predecessor order."""
        d = self.sql_dialect
        now_sql = d.now_sql()
        pred_sql, _ = self._no_unfinished_predecessor()
        try:
            with self._connection_transaction() as conn:
                self._bind_queue(conn, uri=node_uri)
                with conn.cursor() as cur:
                    if d.capabilities.supports_returning:
                        cur.execute(
                            f"""
                            UPDATE outbox_events AS candidate
                            SET status = 'PROCESSING',
                                worker_id = %s,
                                locked_at = {now_sql}
                            WHERE candidate.event_id = %s AND candidate.uri = %s
                              AND (
                                  (candidate.status = 'PENDING' AND (candidate.next_retry_at IS NULL OR candidate.next_retry_at <= {now_sql}))
                                  OR (candidate.status = 'PROCESSING' AND candidate.locked_at < {d.interval_seconds_ago()})
                              )
                              AND {pred_sql}
                            RETURNING worker_id, locked_at
                            """,
                            (worker_id, event.event_id, node_uri, timeout_seconds),
                        )
                        claim = cur.fetchone()
                        acquired = claim is not None
                    else:
                        cur.execute(
                            f"""
                            SELECT candidate.event_id
                            FROM outbox_events AS candidate
                            WHERE candidate.event_id = %s AND candidate.uri = %s
                              AND (
                                  (candidate.status = 'PENDING' AND (candidate.next_retry_at IS NULL OR candidate.next_retry_at <= {now_sql}))
                                  OR (candidate.status = 'PROCESSING' AND candidate.locked_at < {d.interval_seconds_ago()})
                              )
                              AND {pred_sql}
                            FOR UPDATE OF candidate
                            """,
                            (event.event_id, node_uri, timeout_seconds),
                        )
                        if cur.fetchone() is not None:
                            cur.execute(
                                f"""
                                UPDATE outbox_events
                                SET status = 'PROCESSING',
                                    worker_id = %s,
                                    locked_at = {now_sql}
                                WHERE event_id = %s AND uri = %s
                                """,
                                (worker_id, event.event_id, node_uri),
                            )
                            cur.execute(
                                "SELECT worker_id, locked_at FROM outbox_events "
                                "WHERE event_id = %s AND uri = %s",
                                (event.event_id, node_uri),
                            )
                            claim = cur.fetchone()
                            acquired = claim is not None
                        else:
                            claim = None
                            acquired = False
        except Exception as exc:
            if sql_write_settled(exc):
                return False
            raise
        if acquired:
            event.status = "PROCESSING"
            event._outbox_claim = tuple(claim)
        return acquired

    def release(self, event: OutboxEvent, node_uri: str) -> None:
        if getattr(event, "_outbox_claim", None) is not None and event.status == "PENDING":
            return
        ownership, claim = self._claim_filter(event)
        with self._connection_transaction() as conn:
            self._bind_queue(conn, uri=node_uri)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE outbox_events
                    SET status = 'PENDING', worker_id = NULL, locked_at = NULL
                    WHERE event_id = %s AND status = 'PROCESSING'
                    """ + ownership,
                    (event.event_id, *claim),
                )
                self._check_claim_update(cur, event, node_uri)
        event.status = "PENDING"


@contextmanager
def outbox_transaction(outbox: SQLOutboxStore, cursor_factory):
    """Share a caller-owned SQL transaction with SQLOutboxStore and track newly persisted events after commit."""
    if not isinstance(outbox, SQLOutboxStore):
        raise TypeError("outbox_transaction requires SQLOutboxStore")
    from commit.outbox_scope import record_persisted_event

    persisted: list[tuple[str, str]] = []

    def register_once(event: OutboxEvent, ctx: RequestContext) -> bool:
        inserted = outbox.register_once_in_cursor(cur, event, ctx)
        if inserted:
            persisted.append((event.uri, event.event_id))
        return inserted

    with cursor_factory() as cur:
        yield cur, register_once
    for uri, event_id in persisted:
        record_persisted_event(uri, event_id)
