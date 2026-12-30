# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Dialect-aware SQL implementation of ContextFS protocol.

Stores all node data (content, abstract, overview, relations, metadata)
in a single `context_nodes` table. Dialect-specific atomic upserts replace
the AGFS atomic 4-step write order.

Follows the same psycopg2 connection pool pattern as OpenGaussVectorIndex.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from urllib.parse import unquote

from commit.outbox_scope import record_persisted_event
from core.dreaming_evidence import EVIDENCE_KEY, merge_evidence, node_created_at
from core.enums import ContextType, EventType, NodeStatus
from core.errors import (
    AccessDeniedError,
    ConcurrentModificationError,
    NodeBrokenError,
    NodeNotFoundError,
    before_persistent_write,
)
from core.memory_names import merge_name_aliases
from core.models import ContextNode, OutboxEvent, RelationEdge, RequestContext
from core.operation_deadline import check_deadline
from core.resource_identity import (
    CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID,
    RootBindingError,
    reserve_workspace_root_binding_state,
    resolve_workspace_root_binding_state,
    validate_resource_uri_slug,
)
from core.tenant_scope import current_tenant_scope
from fs.access_control import check_uri_access
from fs.sql_adapter.outbox_receipt import projection_receipt_sql
from fs.sql_adapter.pagination import cursor_clause
from fs.sql_adapter.pool import PoolAdapterMixin, SharedConnectionPool
from fs.sql_adapter.relation_endpoints import lock_relation_endpoints
from fs.sql_adapter.tenant_fence import account_fence_scope, try_session_account_fence


def query_active_uris(cur, dialect, account_id: str, uris: list[str]) -> set[str]:
    clause, values = dialect.in_clause("uri", uris)
    cur.execute(
        f"SELECT uri FROM context_nodes WHERE account_id = %s AND status = 'ACTIVE' AND {clause}",
        (account_id, *values),
    )
    return {row[0] for row in cur.fetchall()}


def committed_node_metadata(raw, created_at, version):
    meta = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    # A write precondition in legacy JSON does not describe the committed revision.
    meta.pop("expected_version", None)
    meta.pop("_expected_version", None)
    meta["version"] = version
    meta["_storage_created_at"] = str(created_at) if created_at else ""
    return meta


def _stored_node_metadata(raw, created_at, updated_at, version):
    meta = committed_node_metadata(raw, created_at, version)
    meta.setdefault("created_at", meta["_storage_created_at"])
    meta.setdefault("updated_at", str(updated_at) if updated_at else "")
    return meta


# ---------------------------------------------------------------------------
# URI parsing (independent copy — no dependency on agfs_adapter)
# ---------------------------------------------------------------------------

_SKILL_URI_PATTERN = re.compile(
    r"^ctx://(?P<account>[^/]+)/agents/(?P<owner_id>[^/]+)/"
    r"(?P<skill_root>skills)/(?P<skill_source>generated|imported)/"
    r"(?P<skill_name>[^/]+)$"
)
_LEGACY_SKILL_URI_PATTERN = re.compile(
    r"^ctx://(?P<account>[^/]+)/agents/(?P<owner_id>[^/]+)/"
    r"(?P<skill_root>skills)/(?P<skill_name>[^/]+)$"
)
_SKILLS_DIR_PATTERN = re.compile(
    r"^ctx://(?P<account>[^/]+)/agents/(?P<owner_id>[^/]+)/"
    r"(?P<skill_root>skills)(?:/(?P<skill_source>generated|imported))?/?$"
)
_RESOURCE_URI_PATTERN = re.compile(r"^ctx://(?P<account>[^/]+)/resources/(?P<slug>[^/]+)$")
_RESOURCES_DIR_PATTERN = re.compile(r"^ctx://(?P<account>[^/]+)/resources/?$")
_PROFILE_URI_PATTERN = re.compile(
    r"^ctx://(?P<account>[^/]+)/users/(?P<owner_id>[^/]+)/memories/profile$"
)
_MEMORY_URI_PATTERN = re.compile(
    r"^ctx://(?P<account>[^/]+)/(?P<owner_type>users|agents)/(?P<owner_id>[^/]+)/"
    r"memories/(?P<category>[^/]+)/(?P<slug>[^/]+)$"
)
_CATEGORY_DIR_PATTERN = re.compile(
    r"^ctx://(?P<account>[^/]+)/(?P<owner_type>users|agents)/(?P<owner_id>[^/]+)/"
    r"memories/(?P<category>[^/]+)/?$"
)
_MEMORIES_ROOT_PATTERN = re.compile(
    r"^ctx://(?P<account>[^/]+)/(?P<owner_type>users|agents)/(?P<owner_id>[^/]+)/memories/?$"
)
_SESSION_ARCHIVE_PATTERN = re.compile(
    r"^ctx://(?P<account>[^/]+)/sessions/(?P<session_id>[^/]+)/history/(?P<archive_id>[^/]+)$"
)
_SESSION_HISTORY_PATTERN = re.compile(
    r"^ctx://(?P<account>[^/]+)/sessions/(?P<session_id>[^/]+)/history/?$"
)
_SESSION_STATE_PATTERN = re.compile(
    r"^ctx://(?P<account>[^/]+)/sessions/(?P<session_id>[^/]+)/state(?:\.json)?$"
)
_SESSION_STAGE_PATTERN = re.compile(
    r"^ctx://(?P<account>[^/]+)/sessions/(?P<session_id>[^/]+)/stage_results(?:/(?P<stage_id>[0-9a-f]{64}))?$"
)
_READ_NODE_SQL = (
    "SELECT uri, context_type, category, level, owner_space, "
    "abstract, overview, content, relations, metadata, "
    "status, created_at, updated_at, version "
    "FROM context_nodes WHERE account_id=%s"
)


def parse_uri(uri: str) -> dict:
    """Parse a ContextEngine URI into its components."""
    from core.evidence import parse_evidence_uri

    evidence = parse_evidence_uri(uri)
    if evidence is not None:
        return evidence
    shared = re.fullmatch(r"ctx://([^/]+)/spaces/([^/]+)/(memories|skills)/(.+)", uri)
    if shared:
        return {"account": shared[1], "owner_type": "spaces", "owner_id": shared[2],
                "category": shared[3], "slug": shared[4]}
    match = _SKILL_URI_PATTERN.match(uri)
    if match:
        g = match.groupdict()
        return {
            "account": g["account"],
            "owner_type": "agents",
            "owner_id": g["owner_id"],
            "category": f"{g['skill_root']}/{g['skill_source']}",
            "slug": unquote(g["skill_name"]),
        }

    match = _LEGACY_SKILL_URI_PATTERN.match(uri)
    if match:
        g = match.groupdict()
        return {
            "account": g["account"],
            "owner_type": "agents",
            "owner_id": g["owner_id"],
            "category": g["skill_root"],
            "slug": unquote(g["skill_name"]),
        }

    stripped = uri.rstrip("/")
    match = _SKILLS_DIR_PATTERN.match(stripped)
    if match:
        g = match.groupdict()
        return {
            "account": g["account"],
            "owner_type": "agents",
            "owner_id": g["owner_id"],
            "category": (
                f"{g['skill_root']}/{g['skill_source']}"
                if g.get("skill_source")
                else g["skill_root"]
            ),
            "slug": "",
        }

    match = _RESOURCE_URI_PATTERN.match(uri)
    if match:
        g = match.groupdict()
        return {
            "account": g["account"],
            "owner_type": "resources",
            "owner_id": "",
            "category": "resource",
            "slug": validate_resource_uri_slug(g["slug"]),
        }

    match = _RESOURCES_DIR_PATTERN.match(stripped)
    if match:
        return {
            "account": match.group("account"),
            "owner_type": "resources",
            "owner_id": "",
            "category": "resource",
            "slug": "",
        }

    match = _PROFILE_URI_PATTERN.match(uri)
    if match:
        g = match.groupdict()
        return {
            "account": g["account"],
            "owner_type": "users",
            "owner_id": g["owner_id"],
            "category": "profile",
            "slug": "profile",
        }

    match = _MEMORY_URI_PATTERN.match(uri)
    if match:
        g = match.groupdict()
        return {
            "account": g["account"],
            "owner_type": g["owner_type"],
            "owner_id": g["owner_id"],
            "category": g["category"],
            "slug": unquote(g["slug"]),
        }

    match = _CATEGORY_DIR_PATTERN.match(stripped)
    if match:
        g = match.groupdict()
        return {
            "account": g["account"],
            "owner_type": g["owner_type"],
            "owner_id": g["owner_id"],
            "category": g["category"],
            "slug": "",
        }

    match = _MEMORIES_ROOT_PATTERN.match(stripped)
    if match:
        g = match.groupdict()
        return {
            "account": g["account"],
            "owner_type": g["owner_type"],
            "owner_id": g["owner_id"],
            "category": "",
            "slug": "",
        }

    match = _SESSION_ARCHIVE_PATTERN.match(uri)
    if match:
        g = match.groupdict()
        return {
            "account": g["account"],
            "owner_type": "sessions",
            "owner_id": g["session_id"],
            "category": "history",
            "slug": g["archive_id"],
        }

    match = _SESSION_HISTORY_PATTERN.match(stripped)
    if match:
        g = match.groupdict()
        return {
            "account": g["account"],
            "owner_type": "sessions",
            "owner_id": g["session_id"],
            "category": "history",
            "slug": "",
        }

    match = _SESSION_STAGE_PATTERN.fullmatch(uri)
    if match:
        g = match.groupdict()
        return {"account": g["account"], "owner_type": "sessions", "owner_id": g["session_id"],
                "category": "stage_result", "slug": g["stage_id"] or ""}

    match = _SESSION_STATE_PATTERN.match(uri)
    if match:
        g = match.groupdict()
        return {
            "account": g["account"],
            "owner_type": "sessions",
            "owner_id": g["session_id"],
            "category": "state",
            "slug": "state",
        }

    raise ValueError(f"Invalid URI format: {uri}")


try:
    import psycopg2
    from psycopg2.extras import Json

    _HAS_PSYCOPG2 = True
except ImportError:
    _HAS_PSYCOPG2 = False
    psycopg2 = None
    Json = None

logger = logging.getLogger(__name__)

_RESOURCE_MUTATION_LOCK_NAMESPACE = "ogmemory:sql:code-resource-mutation:v1"

# Tool-output retention holds a session-level advisory lock while it performs
# several independent ContextFS operations.  Keep those extra sessions
# bounded, and never wait indefinitely for either a connection slot or the
# database lock.  These values intentionally mirror the bounded URI lock used
# by ``SQLOutboxStore.processing_lock``.
_TOOL_OUTPUT_LOCK_CONNECT_TIMEOUT_SECONDS = 5
_TOOL_OUTPUT_LOCK_TIMEOUT_SECONDS = 5.0
_MEMORY_IDENTITY_LOCK_TIMEOUT_SECONDS = 120.0
_TOOL_OUTPUT_LOCK_POLL_SECONDS = 0.05
_TOOL_OUTPUT_LOCK_MAX_CONNECTIONS = 8
_TOOL_OUTPUT_LOCK_CONNECTION_SLOTS = threading.BoundedSemaphore(_TOOL_OUTPUT_LOCK_MAX_CONNECTIONS)
_MEMORY_IDENTITY_LOCK_STATE = threading.local()


def _resource_mutation_lock_key(account_id: str, uri: str) -> int:
    """Return the stable signed BIGINT used to serialize resource mutations."""

    normalized_account = str(account_id).strip()
    normalized_uri = str(uri).rstrip("/")
    payload = "\0".join((_RESOURCE_MUTATION_LOCK_NAMESPACE, normalized_account, normalized_uri))
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class SQLContextFS(PoolAdapterMixin):
    """SQL-backed implementation of ContextFS.

    Each ContextNode maps to a single row in ``context_nodes``.
    The atomic 4-step write from AGFS is replaced by one SQL transaction.

    Usage::

        fs = SQLContextFS("host=localhost dbname=ogmemory")
        fs.write_node(node, ctx)
    """

    migration_runtime_writes = frozenset({'memory_identity_lock'})

    migration_read_methods = frozenset({
        'exists', 'active_uris', 'read_node', 'iter_dreaming_nodes',
        'count_memory_children', 'list_children',
        'list_node_summaries', 'list_node_summaries_page',
        'list_node_uris_page', 'read_code_workspace_root_binding', 'read_dreaming_alias',
        'read_node_fields', 'read_node_with_cursor', 'read_nodes', 'scan_session_recovery'
    })

    def __init__(
        self,
        connection_string: str | None = None,
        pool_size: int = 5,
        pool: SharedConnectionPool | None = None,
        dialect: str = "postgresql",
        dreaming_enabled: bool = False,
    ):
        if not _HAS_PSYCOPG2:
            from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn
            if infer_sql_driver_for_dialect_or_dsn(getattr(pool, "sql_dialect", dialect), getattr(pool, "_connection_string", connection_string)).name == "psycopg2":
                raise ImportError("psycopg2 is required for SQLContextFS. Install with: pip install psycopg2-binary")
        self.dreaming_enabled = dreaming_enabled
        self._init_pool(pool, connection_string, pool_size, dialect)
        self._ensure_table()

    # ------------------------------------------------------------------
    # Connection pool: PoolAdapterMixin provides the bounded standalone
    # pool; _create_connection uses this module's psycopg2 so unit tests
    # that patch it keep working.
    # ------------------------------------------------------------------

    def _create_connection(self):
        if self.sql_dialect.driver_name == "psycopg2":
            return psycopg2.connect(self._connection_string)
        return self.sql_dialect.driver.connect(self._connection_string)

    def _adapt_json(self, value):
        if self.sql_dialect.driver_name == "psycopg2":
            return Json(value)
        return self.sql_dialect.driver.adapt_json(value)

    # ------------------------------------------------------------------
    # Schema management
    # ------------------------------------------------------------------

    def _ensure_table(self) -> None:
        from fs.sql_adapter.schema import ensure_schema

        with self._schema_connection() as conn:
            try:
                ensure_schema(conn, self.sql_dialect)
            except Exception as exc:
                from fs.sql_adapter.schema import store_schema_error
                raise store_schema_error(exc, f"Failed to ensure schema: {exc}") from exc

    def _decode_workspace_state(self, row):
        try:
            raw = self.sql_dialect.driver.decode_json(row[0]) if row is not None else None
        except ValueError:
            return None
        return dict(raw) if isinstance(raw, Mapping) else None

    def recovery_account_ids(self):
        """Read the content-free scheduler directory before binding tenant RLS."""
        conn = self._get_connection()
        try:
            with conn.cursor() as cur, self.sql_dialect.statement_timeout(cur, 30000):
                cur.execute("SELECT account_id FROM extraction_work_accounts ORDER BY account_id")
                return [row[0] for row in cur.fetchall()]
        finally:
            conn.rollback()
            self._return_connection(conn)

    def find_archive_uri(self, archive_id: str, ctx: RequestContext) -> str | None:
        """Resolve a unique canonical archive under the caller's account and owner."""
        if not (ctx.user_id or ctx.agent_id):
            return None
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                d = self.sql_dialect
                cur.execute(
                    f"SELECT uri FROM context_nodes WHERE account_id = %s AND category = 'history' "
                    f"AND status = 'ACTIVE' AND {d.json_extract_text('metadata', 'archive_id')} = %s "
                    f"AND {d.json_extract_text('metadata', 'owner_user_id')} = %s "
                    f"AND (%s OR {d.json_extract_text('metadata', 'owner_agent_id')} = %s) LIMIT 2",
                    (ctx.account_id, archive_id, ctx.user_id, not ctx.agent_id, ctx.agent_id),
                )
                rows = cur.fetchall()
            return rows[0][0] if len(rows) == 1 else None
        finally:
            conn.rollback()
            self._return_connection(conn)

    def scan_session_recovery(self, account_id, *, cursor=None, limit=32):
        """Page through canonical session metadata for the service recovery worker."""
        limit = max(1, min(int(limit), 50))
        conn = self._get_connection()
        try:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur, self.sql_dialect.statement_timeout(cur, 30000):
                page_filter, page_args = cursor_clause("uri", cursor)
                cur.execute(
                    "SELECT uri, owner_space, metadata, version, updated_at FROM context_nodes "
                    "WHERE account_id=%s AND category='state' AND status='ACTIVE' "
                    f"{page_filter} ORDER BY uri LIMIT %s",
                    (account_id, *page_args, limit),
                )
                rows = [{"uri": row[0], "owner_space": row[1],
                         "metadata": json.loads(row[2]) if isinstance(row[2], str) else row[2],
                         "version": row[3], "updated_at": str(row[4])}
                        for row in cur.fetchall()]
            return rows, rows[-1]["uri"] if len(rows) == limit else None
        finally:
            conn.rollback()
            self._return_connection(conn)

    def read_code_workspace_root_binding(
        self,
        *,
        ctx: RequestContext,
        root_slug: str | None = None,
        root_fingerprint: str | None = None,
    ) -> tuple[str, str, str] | None:
        """Read one protected account-wide code-workspace root binding."""

        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT state FROM code_workspace_sync_roots "
                    "WHERE account_id = %s AND root_id = %s",
                    (ctx.account_id, CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID),
                )
                row = cur.fetchone()
            state = self._decode_workspace_state(row)
            if row is not None and state is None:
                raise RootBindingError("workspace root binding state is invalid")
            return resolve_workspace_root_binding_state(
                state,
                account_id=ctx.account_id,
                root_slug=root_slug,
                root_fingerprint=root_fingerprint,
            )
        finally:
            conn.rollback()
            self._return_connection(conn)

    def reserve_code_workspace_root_binding(
        self,
        *,
        ctx: RequestContext,
        root_slug: str,
        root_fingerprint: str,
    ) -> tuple[str, str, str]:
        """Serialize one account-wide binding transition under a SQL row lock."""

        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                self._acquire_resource_mutation_lock(
                    cur, ctx.account_id, CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID,
                )
                self.sql_dialect.ensure_workspace_root(
                    cur,
                    ctx.account_id,
                    CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID,
                )
                cur.execute(
                    "SELECT state FROM code_workspace_sync_roots "
                    "WHERE account_id = %s AND root_id = %s FOR UPDATE",
                    (ctx.account_id, CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID),
                )
                row = cur.fetchone()
                state = self._decode_workspace_state(row)
                if state is None:
                    raise RootBindingError("workspace root binding state is invalid")
                updated = reserve_workspace_root_binding_state(
                    state,
                    account_id=ctx.account_id,
                    root_slug=root_slug,
                    root_fingerprint=root_fingerprint,
                )
                cur.execute(
                    "UPDATE code_workspace_sync_roots "
                    f"SET state = %s, updated_at = {self.sql_dialect.now_sql()} "
                    "WHERE account_id = %s AND root_id = %s",
                    (self._adapt_json(updated), ctx.account_id, CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)
        binding = resolve_workspace_root_binding_state(
            updated,
            account_id=ctx.account_id,
            root_fingerprint=root_fingerprint,
        )
        if binding is None:
            raise RootBindingError("workspace root binding state is invalid")
        return binding

    # ------------------------------------------------------------------
    # Access control (reuses parse_uri from agfs_adapter)
    # ------------------------------------------------------------------

    @staticmethod
    def _is_accessible(uri: str, ctx: RequestContext) -> bool:
        """Check URI accessibility with visible_owner_spaces support (SQL mode)."""
        try:
            components = parse_uri(uri)
            return check_uri_access(ctx, components, strict_mode=False)
        except ValueError:
            return False

    @classmethod
    def _ensure_accessible(cls, uri: str, ctx: RequestContext) -> None:
        from fs.sql_adapter.session_mutation import active_session_guard
        guard = active_session_guard()
        if guard is not None:
            guard.check_context(ctx)
        if not cls._is_accessible(uri, ctx):
            try:
                components = parse_uri(uri)
                owner_id = components.get("owner_id", "")
                if owner_id:
                    raise AccessDeniedError(
                        uri,
                        ctx.account_id,
                        f"owner mismatch: URI owner={owner_id}, request user={ctx.user_id}",
                    )
                raise AccessDeniedError(
                    uri,
                    ctx.account_id,
                    f"URI belongs to account '{components['account']}'",
                )
            except ValueError:
                raise AccessDeniedError(uri, ctx.account_id, "Invalid URI format")

    def _validate_write_access(self, uris, ctx):
        """Validate only before acquiring a write connection."""
        with before_persistent_write():
            for uri in uris:
                if uri.rstrip("/").endswith("/stage_results") and _SESSION_STAGE_PATTERN.fullmatch(uri.rstrip("/")):
                    raise AccessDeniedError(uri, ctx.account_id, "stage collection is read-only")
                self._ensure_accessible(uri, ctx)

    @contextmanager
    def _write_transaction(self, ctx):
        with self._connection_transaction() as conn:
            self.bind_context(conn, ctx)
            yield conn

    def _extract_account_id(self, uri: str) -> str:
        """Extract account_id from URI for row-level storage."""
        components = parse_uri(uri)
        return components["account"]

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _build_row_data(self, node: ContextNode) -> tuple[list, dict, int, str]:
        """Prepare relations JSON, metadata dict, new version, and timestamp."""
        now = datetime.now(UTC).isoformat()
        relations = node.metadata.get("_relations", [])
        relations_json = [
            {
                "from_uri": e.from_uri,
                "to_uri": e.to_uri,
                "relation_type": e.relation_type,
                "weight": e.weight,
                "reason": e.reason,
            }
            for e in relations
        ]

        extra_meta = {k: v for k, v in node.metadata.items() if not k.startswith("_") and k != "expected_version"}
        extra_meta.setdefault("created_at", now)
        extra_meta["updated_at"] = now

        expected_version = node.metadata.get(
            "_expected_version", node.metadata.get("expected_version")
        )
        create_only = node.metadata.get("_expected_version") == 0
        if create_only:
            new_version = 1
        elif expected_version is not None:
            new_version = expected_version + 1
        else:
            new_version = node.metadata.get("version", 1)
        extra_meta["version"] = new_version

        return relations_json, extra_meta, new_version, now

    @staticmethod
    def _is_code_resource_node(node: ContextNode) -> bool:
        normalized_uri = str(node.uri).rstrip("/")
        return (
            node.context_type == ContextType.RESOURCE.value
            and node.metadata.get("resource_type") == "code"
            and _RESOURCE_URI_PATTERN.fullmatch(normalized_uri) is not None
        )

    def _acquire_resource_mutation_lock(self, cur, account_id: str, uri: str) -> None:
        """Serialize writes and durable deletes for one account-scoped resource URI."""
        self.sql_dialect.acquire_xact_lock(cur, _resource_mutation_lock_key(account_id, uri))

    @contextmanager
    def session_mutation_lock(self, uri: str, ctx: RequestContext, *, timeout_seconds=1.0):
        """Fence session mutations on the same SQL connection as their writes."""
        from session.session_state import SessionState
        if uri != SessionState.state_uri(ctx.account_id, ctx.session_id):
            raise ValueError("session mutation lock requires its canonical state URI")
        self._ensure_accessible(uri, ctx)
        slots = (self._shared_pool.session_mutation_slots if self._shared_pool is not None
                 else _TOOL_OUTPUT_LOCK_CONNECTION_SLOTS)
        with self.configured_session_mutation_lock(
            self._connection_string, ctx, timeout_seconds=timeout_seconds, dialect=self.sql_dialect,
            slots=slots,
        ) as guard:
            yield guard

    def requires_thread_bound_access(self):
        """Native extraction must keep lazy reads on its owning SQL thread."""
        from fs.sql_adapter.session_mutation import active_session_guard
        return active_session_guard() is not None

    @staticmethod
    @contextmanager
    def configured_session_mutation_lock(dsn, ctx, *, slots, timeout_seconds=1.0, dialect="postgresql"):
        """Acquire before constructing stores, which otherwise borrow from their pool."""
        from fs.sql_adapter.session_mutation import session_mutation_scope
        from session.session_state import SessionState
        uri = SessionState.state_uri(ctx.account_id, ctx.session_id)
        with session_mutation_scope(dsn, ctx, _resource_mutation_lock_key(ctx.account_id, uri),
                                    slots, timeout_seconds, dialect=dialect) as guard:
            yield guard

    @contextmanager
    def tool_output_mutation_lock(
        self, uri: str, ctx: RequestContext, *, timeout_seconds: float = _TOOL_OUTPUT_LOCK_TIMEOUT_SECONDS,
    ):
        """Hold a shared account/Agent lock for Tool Output retention.

        Tool-output repository operations use separate ContextFS calls, so a
        transaction-scoped lock would be released before the write or prune
        completed.  A dedicated session-level lock keeps the whole repository
        mutation serialized without consuming a pooled connection.  The
        dedicated sessions are bounded per process and use a try-lock/deadline
        loop so a stalled holder cannot make later filter requests wait
        forever.  A timeout is intentionally surfaced to the caller; the HTTP
        hook treats that failure as a request to preserve the native output.
        """

        self._ensure_accessible(uri, ctx)
        from fs.sql_adapter.session_mutation import active_session_guard
        guard = active_session_guard()
        if guard is not None:
            with guard.identity_lock(
                _resource_mutation_lock_key(ctx.account_id, str(uri).rstrip("/")), ctx,
                min(timeout_seconds, 1.0),
            ):
                yield
            return
        connect = getattr(psycopg2, "connect", None) if self.sql_dialect.driver_name == "psycopg2" else self.sql_dialect.driver.connect
        if not callable(connect):
            raise RuntimeError("SQL advisory locking is unavailable")

        deadline = time.monotonic() + timeout_seconds
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not _TOOL_OUTPUT_LOCK_CONNECTION_SLOTS.acquire(timeout=remaining):
            raise TimeoutError("timed out waiting for a SQL tool-output lock connection")

        conn = None
        lock_key = _resource_mutation_lock_key(
            ctx.account_id,
            str(uri).rstrip("/"),
        )
        acquired = False
        try:
            remaining = deadline - time.monotonic()
            connect_timeout = min(
                _TOOL_OUTPUT_LOCK_CONNECT_TIMEOUT_SECONDS,
                int(remaining),
            )
            if connect_timeout < 1:
                raise TimeoutError("timed out before opening a SQL tool-output lock connection")
            conn = connect(
                self._connection_string,
                connect_timeout=connect_timeout,
            )
            tenant_bound = False
            scope = current_tenant_scope()
            needs_fence = self.sql_dialect.capabilities.supports_rls and (
                scope is None or scope.worker_mode != "tenant_purge"
            )
            with ExitStack() as lifetime, conn.cursor() as cur:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("timed out acquiring SQL tool-output mutation lock")
                    if not tenant_bound:
                        if needs_fence:
                            if not try_session_account_fence(conn, cur, ctx.account_id):
                                time.sleep(min(_TOOL_OUTPUT_LOCK_POLL_SECONDS, remaining))
                                continue
                            lifetime.enter_context(account_fence_scope(conn, ctx.account_id))
                        self.bind_context(conn, ctx)
                        tenant_bound = True
                    acquired = self.sql_dialect.try_session_lock(cur, lock_key)
                    if acquired:
                        break
                    time.sleep(min(_TOOL_OUTPUT_LOCK_POLL_SECONDS, remaining))
                yield conn
        finally:
            try:
                if acquired and conn is not None:
                    try:
                        with conn.cursor() as cur:
                            self.sql_dialect.release_session_lock(cur, lock_key)
                    except Exception:
                        # Closing the dedicated session below still releases a
                        # session-level advisory lock.  Do not mask the
                        # mutation or timeout error with an unlock failure.
                        logger.warning(
                            "Failed to release SQL tool-output mutation lock",
                            exc_info=True,
                        )
            finally:
                if conn is not None:
                    try:
                        conn.rollback()
                    except Exception:
                        logger.debug(
                            "Failed to rollback SQL tool-output lock session",
                            exc_info=True,
                        )
                    try:
                        conn.close()
                    except Exception:
                        logger.debug(
                            "Failed to close SQL tool-output lock session",
                            exc_info=True,
                        )
                _TOOL_OUTPUT_LOCK_CONNECTION_SLOTS.release()

    @contextmanager
    def memory_identity_lock(self, directory: str, ctx: RequestContext):
        from fs.sql_adapter.session_mutation import SQLSessionGuard, active_session_guard
        active = active_session_guard()
        guard = active or getattr(_MEMORY_IDENTITY_LOCK_STATE, "guard", None)
        key = _resource_mutation_lock_key(ctx.account_id, directory)
        if guard is not None:
            self._ensure_accessible(directory, ctx)
            guard.check_database(self._connection_string, self.sql_dialect.name)
            timeout = 1.0 if active else _MEMORY_IDENTITY_LOCK_TIMEOUT_SECONDS
            if active and getattr(active, "wait_for_identity_lock", False):
                from core.operation_deadline import remaining_seconds
                remaining = remaining_seconds()
                timeout = (_MEMORY_IDENTITY_LOCK_TIMEOUT_SECONDS if remaining is None
                           else min(_MEMORY_IDENTITY_LOCK_TIMEOUT_SECONDS, remaining))
            with guard.identity_lock(key, ctx, timeout):
                yield
            return
        with self.tool_output_mutation_lock(
            directory, ctx, timeout_seconds=_MEMORY_IDENTITY_LOCK_TIMEOUT_SECONDS,
        ) as conn:
            conn.rollback()
            # Reuse the lock session while ordinary store operations keep their own transactions.
            _MEMORY_IDENTITY_LOCK_STATE.guard = SQLSessionGuard(
                conn, self._connection_string, ctx, key, self.sql_dialect.name)
            try:
                yield
            finally:
                _MEMORY_IDENTITY_LOCK_STATE.guard = None

    def _guard_code_resource_write(
        self,
        cur,
        node: ContextNode,
        account_id: str,
    ) -> None:
        """Reject a code-resource write while its durable DELETE remains live."""

        if not self._is_code_resource_node(node):
            return

        normalized_uri = str(node.uri).rstrip("/")
        self._acquire_resource_mutation_lock(cur, account_id, normalized_uri)
        cur.execute(
            "SELECT 1 FROM outbox_events "
            "WHERE account_id = %s AND uri = %s AND event_type = %s "
            "AND status IN ('PENDING', 'PROCESSING', 'FAILED') LIMIT 1",
            (account_id, normalized_uri, EventType.DELETE_CONTEXT.value),
        )
        if cur.fetchone() is not None:
            raise RuntimeError("code resource URI is pending durable deletion")

    # ------------------------------------------------------------------
    # ContextFS Protocol implementation
    # ------------------------------------------------------------------

    def _execute_write(
        self,
        cur,
        node,
        account_id,
        expected_version,
        create_only,
        relations_json,
        extra_meta,
        new_version,
        now,
    ):
        """Execute the INSERT/UPDATE SQL for a node write on the given cursor.

        Shared by write_node and write_node_with_outbox to avoid duplication.
        """
        if relations_json:
            endpoints = {node.uri}
            for relation in relations_json:
                endpoints.update((relation["from_uri"], relation["to_uri"]))
            lock_relation_endpoints(cur, account_id, endpoints, dialect=self.sql_dialect)
        if node.category == "state":
            self.sql_dialect.ensure_extraction_work_account(cur, account_id)
        if getattr(self, "dreaming_enabled", False):
            from core.dreaming_access import ACCESS_KEY

            cur.execute(
                f"SELECT {self.sql_dialect.json_extract_key_param('metadata')} FROM context_nodes WHERE account_id=%s AND uri=%s FOR UPDATE",
                (ACCESS_KEY, account_id, node.uri),
            )
            row = cur.fetchone()
            extra_meta.pop(ACCESS_KEY, None)
            if row and row[0] is not None:
                extra_meta[ACCESS_KEY] = self.sql_dialect.driver.decode_json(row[0])
        if expected_version is not None and not create_only:
            cur.execute(
                f"""
                UPDATE context_nodes SET
                    status       = 'ACTIVE',
                    content      = %s,
                    abstract     = %s,
                    overview     = %s,
                    relations    = %s,
                    metadata     = %s,
                    version      = version + 1,
                    updated_at   = {self.sql_dialect.now_sql()}
                WHERE uri = %s AND version = %s
                """,
                (
                    node.content,
                    node.abstract,
                    node.overview,
                    self._adapt_json(relations_json),
                    self._adapt_json(extra_meta),
                    node.uri,
                    expected_version,
                ),
            )
            if cur.rowcount == 0:
                cur.execute(
                    "SELECT version FROM context_nodes WHERE uri = %s",
                    (node.uri,),
                )
                row = cur.fetchone()
                actual = row[0] if row else 0
                raise ConcurrentModificationError(node.uri, expected_version, actual)
            return

        values = (
            node.uri,
            account_id,
            node.owner_space,
            node.category,
            node.context_type,
            node.level,
            node.content,
            node.abstract,
            node.overview,
            self._adapt_json(relations_json),
            self._adapt_json(extra_meta),
            1 if create_only else new_version,
            now if getattr(self, "dreaming_enabled", False) else extra_meta.get("created_at", now),
        )
        written = self.sql_dialect.write_context_node(cur, values, create_only=create_only)
        if not written:
            cur.execute(
                "SELECT version FROM context_nodes WHERE uri = %s",
                (node.uri,),
            )
            row = cur.fetchone()
            raise ConcurrentModificationError(node.uri, 0, row[0] if row else 0)

    @contextmanager
    def _capture_node_trigger_events(self, cur, node, create_only):
        with self.sql_dialect.capture_node_trigger_events(cur, node.uri, create_only) as references:
            yield references

    def _enqueue_dreaming(self, cur, node, account_id):
        if getattr(self, "dreaming_enabled", False) is not True:
            return
        from commit.dreaming import eligible, maintenance_event

        if eligible(node):
            cur.execute("SELECT version, created_at FROM context_nodes WHERE account_id=%s AND uri=%s",
                        (account_id, node.uri))
            version, created_at = cur.fetchone()
            ts = self.sql_dialect.driver.decode_timestamp(created_at)
            event = maintenance_event(node.uri, version, created_at=(ts.isoformat() if ts else created_at.astimezone(UTC).isoformat()))
            cur.execute("SELECT 1 FROM outbox_events WHERE event_id=%s", (event.event_id,))
            if cur.fetchone() is None:
                self._insert_dreaming_outbox(cur, event, account_id)

    def _insert_dreaming_outbox(self, cur, event, account_id):
        cur.execute(
            "INSERT INTO outbox_events "
            "(event_id,event_type,uri,account_id,payload,status,retry_count) "
            "VALUES (%s,%s,%s,%s,%s,%s,0)",
            (event.event_id, event.event_type, event.uri, account_id, self._adapt_json(event.payload), event.status),
        )
        self.sql_dialect.notify_outbox(
            cur, "ogmem_outbox", json.dumps({
                "event_id": event.event_id, "account_id": account_id, "event_type": event.event_type,
            }),
        )

    def iter_dreaming_nodes(self, account_id: str):
        from commit.dreaming import MANAGED_CATEGORIES

        after_uri = ""
        page_size = 32
        categories = sorted(MANAGED_CATEGORIES)
        while True:
            conn = self._get_connection()
            try:
                self.bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    cat_sql, cat_params = self.sql_dialect.in_clause("category", categories)
                    page_filter, page_args = cursor_clause("uri", after_uri)
                    cur.execute(
                        _READ_NODE_SQL + f" AND status='ACTIVE' AND {cat_sql} "
                        "AND (owner_space LIKE 'user:%%' OR owner_space LIKE 'agent:%%') "
                        f"{page_filter} ORDER BY uri LIMIT %s",
                        (account_id, *cat_params, *page_args, page_size),
                    )
                    rows = cur.fetchall()
            finally:
                conn.rollback()
                self._return_connection(conn)
            for row in rows:
                node = self._decode_node(row[0], row)
                scope, _, owner = node.owner_space.partition(":")
                user, agent = (owner, "") if scope == "user" else ("", owner)
                yield node, RequestContext(account_id, user, agent, "", "dreaming-sweep")
            if len(rows) < page_size:
                return
            after_uri = rows[-1][0]

    def dreaming_duplicates(self, node, ctx):
        self._ensure_accessible(node.uri, ctx)
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    _READ_NODE_SQL + " AND owner_space=%s AND category=%s AND status='ACTIVE' "
                    "AND uri<>%s AND content=%s ORDER BY created_at, uri LIMIT 32",
                    (ctx.account_id, node.owner_space, node.category, node.uri, node.content),
                )
                return [self._decode_node(row[0], row) for row in cur.fetchall()
                        if row[0].rsplit("/", 1)[0] == node.uri.rsplit("/", 1)[0]]
        finally:
            conn.rollback()
            self._return_connection(conn)

    def record_dreaming_review(self, node, ctx, review):
        self._record_dreaming_metadata(node, ctx, "dreaming_review", review)

    def record_dreaming_access(self, node, ctx, access):
        from core.dreaming_access import ACCESS_KEY

        self._record_dreaming_metadata(node, ctx, ACCESS_KEY, access)

    def _record_dreaming_metadata(self, node, ctx, field, value):
        self._ensure_accessible(node.uri, ctx)
        version = node.metadata["version"]
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                updated = self.sql_dialect.update_dreaming_metadata_cas(
                    cur, account_id=ctx.account_id, uri=node.uri, version=version,
                    created_at=node_created_at(node.metadata), field=field, new_value=value,
                    expected_value=node.metadata.get(field),
                )
                if updated != 1:
                    raise ConcurrentModificationError(node.uri, version, version)
            conn.commit()
        finally:
            conn.rollback()
            self._return_connection(conn)

    def merge_dreaming_duplicate(self, canonical, duplicate, ctx):
        for node in (canonical, duplicate):
            self._ensure_accessible(node.uri, ctx)
        directory = canonical.parent_uri.rstrip("/")
        if (canonical.owner_space != duplicate.owner_space
                or directory != duplicate.parent_uri.rstrip("/")):
            raise ValueError("Dreaming merge requires a shared owner and directory")
        with self.memory_identity_lock(directory, ctx):
            return self._merge_dreaming_duplicate(canonical, duplicate, ctx)

    def _merge_dreaming_duplicate(self, canonical, duplicate, ctx):
        from commit.code_resource_events import build_code_resource_write_event
        from commit.write_receipts import PROJECTION_RECEIPTS_KEY, RECEIPTS_KEY
        from core.models import IndexRecord

        nodes = {node.uri: node for node in (canonical, duplicate)}
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                d = self.sql_dialect
                in_sql, in_params = d.in_clause("uri", sorted(nodes))
                cur.execute(
                    _READ_NODE_SQL + f" AND {in_sql} AND status='ACTIVE' ORDER BY uri FOR UPDATE",
                    (ctx.account_id, *in_params),
                )
                locked = {row[0]: row for row in cur.fetchall()}
                stored = {}
                for uri, node in nodes.items():
                    expected = node.metadata["version"]
                    actual = locked[uri][-1] if uri in locked else 0
                    if actual != expected:
                        raise ConcurrentModificationError(uri, expected, actual)
                    metadata = self._decode_node(uri, locked[uri]).metadata
                    identity = node_created_at(metadata)
                    if not identity or identity != node_created_at(node.metadata):
                        raise ConcurrentModificationError(uri, expected, actual)
                    stored[uri] = metadata
                current, source = stored[canonical.uri], stored[duplicate.uri]
                if source.get("pinned") or d.driver.decode_json(locked[duplicate.uri][8], []):
                    return False
                cur.execute(
                    "SELECT EXISTS (SELECT 1 FROM relation_edges WHERE account_id=%s AND (from_uri=%s OR to_uri=%s)) "
                    f"OR EXISTS (SELECT 1 FROM context_nodes WHERE account_id=%s AND {d.json_contains('relations', '%s')})",
                    (ctx.account_id, duplicate.uri, duplicate.uri, ctx.account_id, self._adapt_json([{"to_uri": duplicate.uri}])),
                )
                if cur.fetchone()[0]:
                    return False
                receipts = dict(current.get(RECEIPTS_KEY, {}))
                for key, digest in source.get(RECEIPTS_KEY, {}).items():
                    if receipts.setdefault(key, digest) != digest:
                        return False
                provenance = list(dict.fromkeys(
                    [*current.get("provenance_ids", []), *source.get("provenance_ids", [])],
                ))
                event_id = str(uuid.uuid4())
                projection_receipts = dict(current.get(PROJECTION_RECEIPTS_KEY, {}))
                for key in source.get(RECEIPTS_KEY, {}):
                    projection_receipts[key] = {"event_id": event_id}
                metadata = {
                    **merge_name_aliases(current, source),
                    "provenance_ids": provenance,
                    RECEIPTS_KEY: receipts,
                    PROJECTION_RECEIPTS_KEY: projection_receipts,
                    "version": locked[canonical.uri][-1] + 1,
                }
                evidence = merge_evidence(current.get(EVIDENCE_KEY), source.get(EVIDENCE_KEY),
                                          references=set(provenance))
                if evidence:
                    metadata[EVIDENCE_KEY] = evidence
                observations = list(dict.fromkeys([
                    *current.get("memory_observations", []), *source.get("memory_observations", []),
                ]))
                if observations:
                    metadata["memory_observations"] = observations
                for field in ("memory_observation_sources", "occurrence_replay_sources"):
                    merged_sources = dict(current.get(field, {}))
                    for key, references in source.get(field, {}).items():
                        merged_sources[key] = list(dict.fromkeys([*merged_sources.get(key, []), *references]))
                    if merged_sources:
                        metadata[field] = merged_sources
                raw_metadata = locked[canonical.uri][9]
                previous = json.loads(raw_metadata) if isinstance(raw_metadata, str) else (raw_metadata or {})
                metadata = {**previous, **metadata}
                metadata.pop("expected_version", None)
                cur.execute(
                    "UPDATE context_nodes SET metadata=%s, version=version+1 WHERE account_id=%s AND uri=%s",
                    (self._adapt_json(metadata), ctx.account_id, canonical.uri),
                )
                set_meta = d.json_set_path(d.json_set_path("metadata", "dreaming_canonical_uri"), "dreaming_canonical_created_at")
                cur.execute(
                    f"UPDATE context_nodes SET status='ARCHIVED', version=version+1, metadata={set_meta} WHERE account_id=%s AND uri=%s",
                    (self._adapt_json(canonical.uri), self._adapt_json(node_created_at(current)), ctx.account_id, duplicate.uri),
                )
                refreshed = self.read_node_with_cursor(cur, canonical.uri, ctx)
                event = build_code_resource_write_event(refreshed)
                event.event_id = event_id
                self._insert_dreaming_outbox(cur, event, ctx.account_id)
                self._enqueue_dreaming(cur, refreshed, ctx.account_id)
                source_version, source_created_at = locked[duplicate.uri][-1], node_created_at(source)
                archive_key = f"dream-archive:{duplicate.uri}:{source_version}:{source_created_at}"
                event_id = hashlib.sha256(archive_key.encode()).hexdigest()
                self._insert_dreaming_outbox(cur, OutboxEvent(
                    event_id=event_id[:32], event_type=EventType.ARCHIVE_CONTEXT.value, uri=duplicate.uri,
                    payload={
                        "ids_to_delete": [
                            IndexRecord.generate_id(duplicate.uri, 0),
                            IndexRecord.generate_id(duplicate.uri, 1),
                            IndexRecord.generate_id(duplicate.uri.rstrip("/") + "/content.md", 2),
                        ],
                        "dreaming_archive_revision": {
                            "version": source_version + 1, "created_at": source_created_at, "persisted_with_archive": True,
                        },
                    },
                    status="PENDING",
                ), ctx.account_id)
            conn.commit()
            return True
        finally:
            conn.rollback()
            self._return_connection(conn)

    def write_node(self, node: ContextNode, ctx: RequestContext) -> None:
        """Write a node — atomic upsert with optimistic locking.

        For merge operations (expected_version present), uses a single
        UPDATE … WHERE version = expected_version to avoid TOCTOU races.

        Initial-create semantics are delegated to the configured dialect.

        Args:
            node: ContextNode to write.
            ctx:  RequestContext for access control.

        Raises:
            AccessDeniedError: If account_id doesn't match.
            ConcurrentModificationError: On optimistic lock failure.
            RuntimeError: If a code-resource DELETE remains unfinished.
        """
        self._validate_write_access((node.uri,), ctx)
        if self._is_code_resource_node(node):
            raise RuntimeError("code resource writes require write_node_with_outbox")
        account_id = self._extract_account_id(node.uri)
        expected_version = node.metadata.get(
            "_expected_version", node.metadata.get("expected_version")
        )
        create_only = node.metadata.get("_expected_version") == 0
        relations_json, extra_meta, new_version, now = self._build_row_data(node)

        with self._write_transaction(ctx) as conn:
            with (
                conn.cursor() as cur,
                self._capture_node_trigger_events(cur, node, create_only) as references,
            ):
                self._guard_code_resource_write(cur, node, account_id)
                self._execute_write(
                    cur,
                    node,
                    account_id,
                    expected_version,
                    create_only,
                    relations_json,
                    extra_meta,
                    new_version,
                    now,
                )
                self._enqueue_dreaming(cur, node, account_id)
        for uri, event_id in references:
            record_persisted_event(uri, event_id)

    def write_node_with_outbox(
        self, node: ContextNode, ctx: RequestContext, outbox_event: OutboxEvent | None = None
    ) -> None:
        """Write a node and register an outbox event in a single transaction.

        Both the context_nodes INSERT/UPDATE and the outbox_events INSERT
        execute on the same connection within one commit, guaranteeing
        atomicity: either both succeed or both roll back.

        Args:
            node: ContextNode to write.
            ctx:  RequestContext for access control.
            outbox_event: Pre-built OutboxEvent (from SQLOutboxStore.build_write_event).
                         If None, only the node is written (delegates to write_node).

        Raises:
            AccessDeniedError: If account_id doesn't match.
            ConcurrentModificationError: On optimistic lock failure.
            RuntimeError: If a code-resource DELETE remains unfinished.
        """
        if outbox_event is None:
            return self.write_node(node, ctx)

        self._validate_write_access((node.uri,), ctx)
        account_id = self._extract_account_id(node.uri)
        expected_version = node.metadata.get(
            "_expected_version", node.metadata.get("expected_version")
        )
        create_only = node.metadata.get("_expected_version") == 0
        relations_json, extra_meta, new_version, now = self._build_row_data(node)

        with self._write_transaction(ctx) as conn:
            with (
                conn.cursor() as cur,
                self._capture_node_trigger_events(cur, node, create_only) as references,
            ):
                # Step 1: Serialize against durable deletion and write the node.
                self._guard_code_resource_write(cur, node, account_id)
                self._execute_write(
                    cur,
                    node,
                    account_id,
                    expected_version,
                    create_only,
                    relations_json,
                    extra_meta,
                    new_version,
                    now,
                )

                # Step 2: Register outbox event in same transaction.
                # Wake capable outbox workers for prompt processing.
                cur.execute(
                    """
                    INSERT INTO outbox_events
                        (event_id, event_type, uri, account_id, payload,
                         status, retry_count, created_at, next_retry_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        outbox_event.event_id,
                        outbox_event.event_type,
                        outbox_event.uri,
                        account_id,
                        self._adapt_json(outbox_event.payload),
                        outbox_event.status,
                        outbox_event.retry_count,
                        self.sql_dialect.driver.adapt_timestamp(outbox_event.created_at or datetime.now(UTC)),
                        None,
                    ),
                )
                self.sql_dialect.notify_outbox(
                    cur,
                    "ogmem_outbox",
                    json.dumps(
                        {
                            "event_id": outbox_event.event_id,
                            "account_id": account_id,
                            "event_type": outbox_event.event_type,
                        },
                        ensure_ascii=False,
                    ),
                )
                self._enqueue_dreaming(cur, node, account_id)
        for uri, event_id in references:
            record_persisted_event(uri, event_id)

    @contextmanager
    def _node_read_cursor(self, ctx: RequestContext):
        check_deadline()
        conn = self._get_connection()
        try:
            check_deadline()
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                check_deadline()
                yield cur
        finally:
            conn.rollback()  # Reset SET LOCAL for RLS
            self._return_connection(conn)

    def read_node(self, uri: str, ctx: RequestContext) -> ContextNode:
        """Read a node from PostgreSQL.

        Raises:
            AccessDeniedError: If account_id doesn't match.
            NodeNotFoundError: If node doesn't exist or status != ACTIVE.
            NodeBrokenError: If node is in BROKEN state.
        """
        self._ensure_accessible(uri, ctx)

        with self._node_read_cursor(ctx) as cur:
            return self.read_node_with_cursor(cur, uri, ctx)

    @classmethod
    def read_node_with_cursor(cls, cursor, uri: str, ctx: RequestContext) -> ContextNode:
        """Read canonical evidence inside the caller's tenant-bound transaction."""
        cls._ensure_accessible(uri, ctx)
        cursor.execute(
            _READ_NODE_SQL + " AND uri=%s",
            (ctx.account_id, uri),
        )
        return cls._decode_node(uri, cursor.fetchone())

    def read_dreaming_alias(self, uri: str, ctx: RequestContext, *, expected_created_at: str | None = None) -> ContextNode:
        """Resolve a merged memory URI within its authorized directory."""
        self._ensure_accessible(uri, ctx)
        original_uri = uri
        directory = uri.rsplit("/", 1)[0]
        visited = set()
        target_created_at = expected_created_at
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                while uri not in visited:
                    visited.add(uri)
                    cur.execute(_READ_NODE_SQL + " AND uri=%s", (ctx.account_id, uri))
                    row = cur.fetchone()
                    if row is None:
                        break
                    raw_metadata, status, created_at = row[9:12]
                    if (target_created_at is not None
                            and node_created_at({"_storage_created_at": str(created_at)}) != target_created_at):
                        break
                    if status != NodeStatus.ARCHIVED.value:
                        return self._decode_node(uri, row)
                    meta = raw_metadata if isinstance(raw_metadata, dict) else json.loads(raw_metadata or "{}")
                    target = meta.get("dreaming_canonical_uri")
                    target_created_at = meta.get("dreaming_canonical_created_at")
                    if not target_created_at or not isinstance(target, str) or target.rsplit("/", 1)[0] != directory:
                        break
                    uri = target
                raise NodeNotFoundError(original_uri)
        finally:
            conn.rollback()
            self._return_connection(conn)

    def read_nodes(
        self, uris: list[str], ctx: RequestContext,
    ) -> dict[str, ContextNode | Exception]:
        """Read canonical nodes in one tenant-bound transaction."""
        results = {}
        allowed = []
        for uri in dict.fromkeys(uris):
            try:
                self._ensure_accessible(uri, ctx)
            except Exception as exc:
                results[uri] = exc
            else:
                allowed.append(uri)
        if not allowed:
            return results

        in_sql, in_params = self.sql_dialect.in_clause("uri", allowed)
        with self._node_read_cursor(ctx) as cur:
            cur.execute(f"{_READ_NODE_SQL} AND {in_sql}", (ctx.account_id, *in_params))
            rows = {row[0]: row for row in cur.fetchall()}

        for uri in allowed:
            try:
                results[uri] = self._decode_node(uri, rows.get(uri))
            except Exception as exc:
                results[uri] = exc
        return results

    @staticmethod
    def _decode_node(uri: str, row) -> ContextNode:
        if row is None:
            raise NodeNotFoundError(uri)

        (
            uri_val,
            context_type,
            category,
            level,
            owner_space,
            abstract,
            overview,
            content,
            relations_raw,
            metadata_raw,
            status,
            created_at,
            updated_at,
            version,
        ) = row

        if status == NodeStatus.BROKEN.value:
            raise NodeBrokenError(uri)
        if status != NodeStatus.ACTIVE.value:
            raise NodeNotFoundError(uri)

        # Parse relations
        relations = []
        if relations_raw:
            rel_list = (
                json.loads(relations_raw) if isinstance(relations_raw, str) else relations_raw
            )
            relations = [
                RelationEdge(
                    from_uri=r["from_uri"],
                    to_uri=r["to_uri"],
                    relation_type=r["relation_type"],
                    weight=r["weight"],
                    reason=r["reason"],
                )
                for r in rel_list
            ]

        meta = _stored_node_metadata(metadata_raw, created_at, updated_at, version)
        meta["_relations"] = relations

        return ContextNode(
            uri=uri_val,
            context_type=context_type,
            category=category,
            level=level,
            owner_space=owner_space,
            abstract=abstract or "",
            overview=overview or "",
            content=content or "",
            metadata=meta,
        )

    def read_node_fields(self, uri: str, ctx: RequestContext, level: str) -> ContextNode:
        """Read only fields needed by MCP read_memory(level=...)."""

        if level not in {"abstract", "overview", "content", "all"}:
            raise ValueError("level must be one of: abstract, overview, content, all")
        self._ensure_accessible(uri, ctx)

        abstract_expr = "abstract" if level in {"abstract", "all"} else "'' AS abstract"
        overview_expr = "overview" if level in {"overview", "all"} else "'' AS overview"
        content_expr = "content" if level in {"content", "all"} else "'' AS content"

        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT uri, context_type, category, level, owner_space,
                           {abstract_expr}, {overview_expr}, {content_expr},
                           metadata, status, created_at, updated_at, version,
                           COALESCE(length(content), 0) > 0 AS has_content
                    FROM context_nodes
                    WHERE uri = %s
                    """,
                    (uri,),
                )
                row = cur.fetchone()
        finally:
            conn.rollback()
            self._return_connection(conn)

        if row is None:
            raise NodeNotFoundError(uri)

        (
            uri_val,
            context_type,
            category,
            node_level,
            owner_space,
            abstract,
            overview,
            content,
            metadata_raw,
            status,
            created_at,
            updated_at,
            version,
            has_content,
        ) = row

        if status == NodeStatus.BROKEN.value:
            raise NodeBrokenError(uri)
        if status != NodeStatus.ACTIVE.value:
            raise NodeNotFoundError(uri)

        meta = _stored_node_metadata(metadata_raw, created_at, updated_at, version)
        meta["has_content"] = bool(has_content)

        return ContextNode(
            uri=uri_val,
            context_type=context_type,
            category=category,
            level=node_level,
            owner_space=owner_space,
            abstract=abstract or "",
            overview=overview or "",
            content=content or "",
            metadata=meta,
        )

    def active_uris(self, uris: list[str], ctx: RequestContext) -> set[str]:
        """Resolve active, accessible URIs within one tenant-bound read."""
        allowed = [uri for uri in dict.fromkeys(uris) if self._is_accessible(uri, ctx)]
        if not allowed:
            return set()
        with self._node_read_cursor(ctx) as cur:
            return query_active_uris(cur, self.sql_dialect, ctx.account_id, allowed)

    def exists(self, uri: str, ctx: RequestContext) -> bool:
        """Check if node exists and is ACTIVE."""
        if not self._is_accessible(uri, ctx):
            return False

        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM context_nodes WHERE uri = %s AND status = 'ACTIVE' LIMIT 1",
                    (uri,),
                )
                return cur.fetchone() is not None
        finally:
            conn.rollback()  # Reset SET LOCAL for RLS
            self._return_connection(conn)

    def archived_node_version(self, uri: str, ctx: RequestContext, *, created_at: str | None = None) -> int | None:
        self._ensure_accessible(uri, ctx)
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                d = self.sql_dialect
                ts = d.driver.adapt_timestamp(created_at) if created_at is not None else None
                cur.execute(
                    f"SELECT CASE WHEN status = 'ARCHIVED' AND ({d.timestamp_null_check('%s')} OR created_at = %s) "
                    "THEN version END FROM context_nodes WHERE uri = %s AND account_id = %s",
                    (ts, ts, uri, ctx.account_id),
                )
                row = cur.fetchone()
                if row is None and created_at:
                    cur.execute(
                        f"""
                        SELECT {d.cast_int(d.json_extract_text('event.payload', 'dreaming_archive_revision', 'version'))}
                        FROM outbox_events AS event
                        WHERE event.account_id = %s AND event.uri = %s AND event.event_type = 'ARCHIVE_CONTEXT'
                          AND event.status IN ('PENDING', 'PROCESSING')
                          AND {d.json_extract_text('event.payload', 'dreaming_archive_revision', 'persisted_with_archive')} = 'true'
                          AND {d.json_extract_text('event.payload', 'dreaming_archive_revision', 'created_at')} = %s
                          AND NOT EXISTS (
                            SELECT 1 FROM context_nodes AS node
                            WHERE node.account_id = event.account_id AND node.uri = event.uri
                          )
                        LIMIT 1
                        """,
                        (ctx.account_id, uri, created_at),
                    )
                    row = cur.fetchone()
                return row[0] if row else None
        finally:
            conn.rollback()
            self._return_connection(conn)

    def delete_node(self, uri: str, ctx: RequestContext) -> None:
        """Delete a node.

        Raises:
            AccessDeniedError: If account_id doesn't match.
            NodeNotFoundError: If node doesn't exist.
        """
        self._validate_write_access((uri,), ctx)

        with self._write_transaction(ctx) as conn:
            with conn.cursor() as cur:
                normalized_uri = str(uri).rstrip("/")
                if _RESOURCE_URI_PATTERN.fullmatch(normalized_uri) is not None:
                    account_id = self._extract_account_id(normalized_uri)
                    self._acquire_resource_mutation_lock(
                        cur,
                        account_id,
                        normalized_uri,
                    )
                    cur.execute(
                        "SELECT context_type, metadata FROM context_nodes "
                        "WHERE account_id = %s AND uri = %s FOR UPDATE",
                        (account_id, normalized_uri),
                    )
                    row = cur.fetchone()
                    if row is None:
                        raise NodeNotFoundError(uri)
                    raw_metadata = row[1]
                    metadata = (
                        json.loads(raw_metadata) if isinstance(raw_metadata, str) else raw_metadata
                    )
                    if (
                        row[0] == ContextType.RESOURCE.value
                        and isinstance(metadata, Mapping)
                        and metadata.get("resource_type") == "code"
                    ):
                        raise RuntimeError("code resource deletes require delete_nodes_with_outbox")
                cur.execute(
                    "DELETE FROM context_nodes WHERE uri = %s",
                    (uri,),
                )
                if cur.rowcount == 0:
                    raise NodeNotFoundError(uri)

    def delete_nodes_with_outbox(
        self,
        uris: list[str],
        ctx: RequestContext,
        outbox_events: list[OutboxEvent],
    ) -> int:
        """Atomically delete nodes, suppress stale UPSERTs, and retain DELETE markers."""

        targets = sorted({str(uri).rstrip("/") for uri in uris if str(uri).strip()})
        if not targets:
            return 0

        for uri in targets:
            self._validate_write_access((uri,), ctx)
        account_ids = {self._extract_account_id(uri) for uri in targets}
        if account_ids != {ctx.account_id}:
            raise AccessDeniedError(
                targets[0],
                ctx.account_id,
                "all deleted resources must belong to the request account",
            )

        events_by_uri: dict[str, OutboxEvent] = {}
        for event in outbox_events:
            event_uri = str(event.uri).rstrip("/")
            if event_uri in events_by_uri:
                raise ValueError("duplicate DELETE Outbox event URI")
            if event.event_type != EventType.DELETE_CONTEXT.value:
                raise ValueError("delete transaction accepts DELETE_CONTEXT events only")
            record_ids = event.payload.get("ids_to_delete")
            if not isinstance(record_ids, list) or len(record_ids) != 3:
                raise ValueError("DELETE Outbox event must contain complete record ids")
            events_by_uri[event_uri] = event
        if set(events_by_uri) != set(targets):
            raise ValueError("DELETE Outbox events must match target URIs exactly")

        with self._write_transaction(ctx) as conn:
            with conn.cursor() as cur:
                # Acquire deterministic locks in URI order.  Unlike row locks,
                # advisory locks also cover targets that do not exist yet.
                for uri in (sorted(targets, key=lambda u: (self.sql_dialect.xact_lock_slot(_resource_mutation_lock_key(ctx.account_id, u)), u)) if self.sql_dialect.capabilities.xact_lock_stripe_count else targets):
                    self._acquire_resource_mutation_lock(cur, ctx.account_id, uri)

                # Lock every currently present target row so concurrent writes
                # that acquired the mutation lock first finish before deletion.
                in_sql, in_params = self.sql_dialect.in_clause("uri", targets)
                receipt_sql = projection_receipt_sql(self.sql_dialect)
                cur.execute(
                    "SELECT uri FROM context_nodes "
                    f"WHERE account_id = %s AND {in_sql} ORDER BY uri FOR UPDATE",
                    (ctx.account_id, *in_params),
                )
                cur.fetchall()

                cur.execute(
                    f"DELETE FROM context_nodes WHERE account_id = %s AND {in_sql}",
                    (ctx.account_id, *in_params),
                )
                deleted = cur.rowcount if isinstance(cur.rowcount, int) else 0

                cur.execute(
                    "DELETE FROM outbox_events "
                    f"WHERE account_id = %s AND {in_sql} "
                    "AND event_type IN (%s, %s) "
                    "AND status IN ('PENDING', 'PROCESSING')",
                    (
                        ctx.account_id,
                        *in_params,
                        EventType.UPSERT_CONTEXT.value,
                        EventType.UPSERT_DIRECTORY.value,
                    ),
                )

                cur.execute(
                    f"UPDATE outbox_events SET payload = {receipt_sql} "
                    f"WHERE account_id = %s AND {in_sql} AND status = 'DONE' "
                    f"AND event_type IN (%s, %s) AND payload <> {receipt_sql}",
                    (ctx.account_id, *in_params, EventType.UPSERT_CONTEXT.value, EventType.UPSERT_DIRECTORY.value),
                )

                for uri in targets:
                    event = events_by_uri[uri]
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
                            uri,
                            ctx.account_id,
                            self._adapt_json(event.payload),
                            event.status,
                            event.retry_count,
                            self.sql_dialect.driver.adapt_timestamp(event.created_at or datetime.now(UTC)),
                            self.sql_dialect.driver.adapt_timestamp(event.next_retry_at) if event.next_retry_at else None,
                        ),
                    )
                    self.sql_dialect.notify_outbox(
                        cur,
                        "ogmem_outbox",
                        json.dumps(
                            {
                                "event_id": event.event_id,
                                "account_id": ctx.account_id,
                                "event_type": event.event_type,
                            },
                            ensure_ascii=False,
                        ),
                    )
        return deleted

    def archive_node(self, uri: str, ctx: RequestContext) -> None:
        """Archive a node (soft delete). Marks status as ARCHIVED.

        Args:
            uri: URI of the node to archive
            ctx: RequestContext for this operation

        Raises:
            AccessDeniedError: If account_id doesn't match.
            NodeNotFoundError: If node doesn't exist.
        """
        self._validate_write_access((uri,), ctx)

        with self._write_transaction(ctx) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE context_nodes SET status = 'ARCHIVED', "
                    f"metadata = {self.sql_dialect.json_set_path('metadata', 'archived_at')}, "
                    f"updated_at = {self.sql_dialect.now_sql()} "
                    "WHERE uri = %s AND status = 'ACTIVE'",
                    (
                        self._adapt_json(datetime.now(UTC).isoformat()),
                        uri,
                    ),
                )
                if cur.rowcount == 0:
                    raise NodeNotFoundError(uri)

    def list_children(self, uri: str, ctx: RequestContext) -> list[str]:
        """List immediate child URIs under a given parent URI.

        Finds all rows whose URI starts with ``parent_uri/`` and has
        exactly one additional path segment.
        """
        self._ensure_accessible(uri, ctx)
        account_id = self._extract_account_id(uri)

        # Normalise parent: ensure no trailing slash for prefix matching
        parent = uri.rstrip("/")
        prefix = parent + "/"

        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT uri FROM context_nodes
                    WHERE uri LIKE %s
                      AND account_id = %s
                      AND status = 'ACTIVE'
                    """,
                    (prefix + "%", account_id),
                )
                rows = cur.fetchall()
        finally:
            conn.rollback()  # Reset SET LOCAL for RLS
            self._return_connection(conn)

        children = []
        for (child_uri,) in rows:
            # Extract the segment after the parent prefix
            remainder = child_uri[len(prefix) :]
            # Only include immediate children (no further slashes)
            if remainder and "/" not in remainder:
                children.append(child_uri)

        return children

    def count_memory_children(self, ctx: RequestContext) -> dict[str, int]:
        """Count active memory items by parent directory in one scoped query."""
        allowed = {
            "profile": "profile", "preferences": "preference", "entities": "entity",
            "events": "event", "cases": "case", "patterns": "pattern", "facts": "fact",
            "tools": "tool", "tool_units": "tool", "experiences": "experience", "session_summaries": "session_summary",
            "session_archives": "session_archive",
        }
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cat_sql, cat_params = self.sql_dialect.in_clause("category", list(dict.fromkeys(allowed.values())))
                cur.execute(
                    f"""
                    SELECT regexp_replace(uri, '/[^/]+$', '') AS parent, category, COUNT(*)
                    FROM context_nodes
                    WHERE account_id = %s AND status = 'ACTIVE'
                      AND {cat_sql}
                      AND (position('/memories/' in uri) > 0)
                    GROUP BY parent, category
                    """,
                    (ctx.account_id, *cat_params),
                )
                rows = cur.fetchall()
        finally:
            conn.rollback()
            self._return_connection(conn)

        directories = {}
        for parent, category, count in rows:
            parts = parent.split("/")
            if len(parts) == 7 and parts[3] in {"users", "agents"} and parts[5] == "memories":
                if allowed.get(parts[6]) == category:
                    directories[parent] = int(count)
            elif len(parts) == 6 and parts[3] == "users" and parts[5] == "memories":
                if category == "profile":
                    directories[parent + "/profile"] = int(count)
        return directories

    def list_node_summaries(
        self, uri: str, ctx: RequestContext, limit: int = 50
    ) -> list[ContextNode]:
        """List immediate child summaries without selecting full content."""

        return self.list_node_summaries_page(uri, ctx, limit=limit, after_uri=None)

    def list_node_summaries_page(
        self,
        uri: str,
        ctx: RequestContext,
        *,
        limit: int = 50,
        after_uri: str | None = None,
    ) -> list[ContextNode]:
        """List one stable URI-ordered page of immediate child summaries."""

        rows = self._list_child_page_rows(uri, ctx, limit=limit, after_uri=after_uri, include_summaries=True)
        summaries: list[ContextNode] = []
        for row in rows:
            (
                child_uri,
                context_type,
                category,
                level,
                owner_space,
                abstract,
                metadata_raw,
                created_at,
                updated_at,
                version,
                has_content,
            ) = row
            metadata = _stored_node_metadata(metadata_raw, created_at, updated_at, version)
            metadata["has_content"] = bool(has_content)
            summaries.append(
                ContextNode(
                    uri=child_uri,
                    context_type=context_type,
                    category=category,
                    level=level,
                    owner_space=owner_space,
                    abstract=abstract or "",
                    overview="",
                    content="",
                    metadata=metadata,
                )
            )

        return summaries

    def list_node_uris_page(
        self,
        uri: str,
        ctx: RequestContext,
        *,
        limit: int = 50,
        after_uri: str | None = None,
    ) -> list[str]:
        """Page through visible child URIs using only the SQL catalog."""
        rows = self._list_child_page_rows(uri, ctx, limit=limit, after_uri=after_uri, include_summaries=False)
        return [row[0] for row in rows]

    def _list_child_page_rows(self, uri, ctx, *, limit, after_uri, include_summaries):
        self._ensure_accessible(uri, ctx)
        if limit <= 0:
            return []
        account_id = self._extract_account_id(uri)
        parent = uri.rstrip("/")
        prefix = parent + "/"
        components = parse_uri(parent)
        owner_type = components.get("owner_type")
        owner_id = components.get("owner_id")
        owner_space = None
        if owner_type in {"users", "agents"} and owner_id:
            owner_space = f"{owner_type[:-1]}:{owner_id}"

        columns = (
            "uri, context_type, category, level, owner_space, abstract, metadata, created_at, updated_at, version, "
            "COALESCE(length(content), 0) > 0 AS has_content"
            if include_summaries else "uri"
        )
        page_filter, page_args = cursor_clause("uri", after_uri)
        with self._node_read_cursor(ctx) as cur:
            cur.execute(
                f"""
                SELECT {columns}
                FROM context_nodes
                WHERE SUBSTRING(uri FROM 1 FOR CHAR_LENGTH(%s)) = %s
                  AND CHAR_LENGTH(uri) > CHAR_LENGTH(%s)
                  AND account_id = %s
                  AND (%s IS NULL OR owner_space = %s)
                  AND status = 'ACTIVE'
                  {page_filter}
                  AND POSITION('/' IN SUBSTRING(uri FROM %s)) = 0
                ORDER BY uri
                LIMIT %s
                """,
                (
                    prefix,
                    prefix,
                    prefix,
                    account_id,
                    owner_space,
                    owner_space,
                    *page_args,
                    len(prefix) + 1,
                    limit,
                ),
            )
            rows = cur.fetchall()
        return [row for row in rows if "/" not in row[0][len(prefix):]][:limit]

    def move_node(self, from_uri: str, to_uri: str, ctx: RequestContext) -> None:
        """Move/rename a node (and cascade to children + relation/outbox refs).

        Raises:
            AccessDeniedError: If either URI account doesn't match.
            NodeNotFoundError: If source node doesn't exist.
        """
        self._validate_write_access((from_uri, to_uri), ctx)
        account_id = self._extract_account_id(from_uri)

        from_prefix = from_uri.rstrip("/") + "/"
        to_prefix = to_uri.rstrip("/") + "/"
        if to_uri.startswith(from_prefix):
            raise ValueError(f"Cannot move node {from_uri!r} into its own descendant {to_uri!r}")
        def _esc_like(val: str) -> str:
            return val.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        from_like, to_like = _esc_like(from_prefix) + "%", _esc_like(to_prefix) + "%"
        from_uri_like = "%" + _esc_like(json.dumps(from_uri, ensure_ascii=False)[1:-1]) + "%"

        from core.tenant_scope import DBTenantScope, current_tenant_scope

        scope = current_tenant_scope() or DBTenantScope.from_context(ctx)
        with self._write_transaction(ctx) as conn:
            with conn.cursor() as cur:
                # Same write order as projection workers: nodes, jobs, edges.
                cur.execute(
                    f"SELECT uri,version FROM context_nodes WHERE account_id=%s "
                    f"AND (uri=%s OR uri LIKE %s ESCAPE '!' OR {self.sql_dialect.json_text_cast('relations')} LIKE %s ESCAPE '!') "
                    f"ORDER BY uri FOR UPDATE",
                    (account_id, from_uri, from_like, from_uri_like),
                )
                old_versions = dict(cur.fetchall())
                set_scope = self.sql_dialect.capabilities.supports_rls
                if set_scope:
                    cur.execute("SET LOCAL app.scope_mode = 'system_worker'")
                cur.execute(
                    "SELECT edge_id,source_uri,target_uri,relation_type FROM edge_projection_jobs WHERE account_id=%s "
                    "AND (source_uri=%s OR source_uri LIKE %s ESCAPE '!' OR target_uri=%s OR target_uri LIKE %s ESCAPE '!') "
                    "ORDER BY edge_id FOR UPDATE",
                    (account_id, from_uri, from_like, from_uri, from_like),
                )
                projection_jobs = cur.fetchall()
                if set_scope:
                    cur.execute("SET LOCAL app.scope_mode = %s", (scope.scope_mode,))
                # 1-2) Move the node and its descendants via dialect strategy
                new_versions = self.sql_dialect.move_context_nodes_returning(
                    cur, account_id=account_id, from_uri=from_uri, to_uri=to_uri,
                    from_prefix=from_prefix, to_prefix=to_prefix,
                )
                if new_versions is None:
                    raise NodeNotFoundError(from_uri)
                old_to_new = {(from_uri if nu == to_uri else from_prefix + nu[len(to_prefix):]): nu for nu in sorted(new_versions)}
                moved_old_uris = list(old_to_new)

                # 3) Cascade: update relation_edges (only if table exists)
                if self.sql_dialect.table_exists(cur, "relation_edges"):
                    cur.execute(
                        "UPDATE relation_edges SET from_uri = %s WHERE account_id = %s AND from_uri = %s",
                        (to_uri, account_id, from_uri),
                    )
                    cur.execute(
                        "UPDATE relation_edges SET to_uri = %s WHERE account_id = %s AND to_uri = %s",
                        (to_uri, account_id, from_uri),
                    )
                    if moved_desc := [u for u in moved_old_uris if u != from_uri]:
                        fi_sql, fi_p = self.sql_dialect.in_clause("from_uri", moved_desc)
                        ti_sql, ti_p = self.sql_dialect.in_clause("to_uri", moved_desc)
                        cur.execute(f"UPDATE relation_edges SET from_uri = concat(%s, substring(from_uri from %s)) WHERE account_id = %s AND {fi_sql}", (to_prefix, len(from_prefix) + 1, account_id, *fi_p))
                        cur.execute(f"UPDATE relation_edges SET to_uri = concat(%s, substring(to_uri from %s)) WHERE account_id = %s AND {ti_sql}", (to_prefix, len(from_prefix) + 1, account_id, *ti_p))

                # 4) Cascade: rewrite URIs inside context_nodes.relations JSONB
                #
                # move_node updates context_nodes.uri and relation_edges, but the
                # per-node relations JSONB column still holds old from_uri /
                # to_uri values.  When relation_edges is empty the fallback path
                # in SQLRelationStore reads from this column, so stale URIs would
                # leak through.  Rewrite both fields in-place.
                self.sql_dialect.rewrite_moved_relations(
                    cur,
                    from_uri=from_uri,
                    to_uri=to_uri,
                    from_prefix=from_prefix,
                    to_prefix=to_prefix,
                    json_wrapper=self._adapt_json,
                    account_id=account_id,
                    moved_uris=moved_old_uris,
                )
                from uuid import uuid4

                from providers.relation_store.projection_identity import canonical_edge_id
                def moved(uri):
                    return old_to_new.get(uri, uri)
                if projection_jobs and set_scope:
                    cur.execute("SET LOCAL app.scope_mode = 'system_worker'")
                for old_id,source,target,relation in projection_jobs:
                    if source not in old_to_new and target not in old_to_new:
                        continue
                    source_version = old_versions.get(source) if moved(source) in new_versions else None
                    target_version = old_versions.get(target) if moved(target) in new_versions else None
                    source,target=moved(source),moved(target)
                    new_id=canonical_edge_id(account_id,source,target,relation)
                    cur.execute("""UPDATE edge_projection_jobs SET edge_id=%s,source_uri=%s,target_uri=%s,
                        source_revision=CASE WHEN source_revision=%s THEN %s ELSE source_revision END,
                        target_revision=CASE WHEN target_revision=%s THEN %s ELSE target_revision END,
                        status='PENDING',claim_token=NULL,last_error=NULL,next_retry_at=NULL,updated_at=NOW()
                        WHERE account_id=%s AND edge_id=%s""",
                        (new_id,source,target,source_version,new_versions.get(source),
                         target_version,new_versions.get(target),account_id,old_id))
                    cur.execute("""UPDATE relation_edges SET projection_edge_id=%s,edge_projection=NULL,updated_at=NOW()
                        WHERE account_id=%s AND projection_edge_id=%s""",(new_id,account_id,old_id))
                    cur.execute("""INSERT INTO outbox_events
                        (event_id,event_type,uri,account_id,payload,status,retry_count)
                        VALUES (%s,'PROJECT_GRAPH',%s,%s,%s,'PENDING',0)""",
                        (str(uuid4()), source, account_id, self._adapt_json({"edge_id": new_id})))

                if projection_jobs and set_scope:
                    cur.execute("SET LOCAL app.scope_mode = %s", (scope.scope_mode,))
                # 5) Cascade: update outbox_events (only if table exists)
                if self.sql_dialect.table_exists(cur, "outbox_events"):
                    import uuid as _uuid

                    # Preserve cancellation receipts for workers and write-status queries.
                    old_in_sql, old_in_params = self.sql_dialect.in_clause("uri", moved_old_uris)
                    cur.execute(
                        "UPDATE outbox_events SET status = 'CANCELLED', payload = %s, "
                        "worker_id = NULL, locked_at = NULL, next_retry_at = NULL "
                        f"WHERE account_id = %s AND {old_in_sql} "
                        "AND status IN ('PENDING', 'PROCESSING')",
                        (self._adapt_json({"cancel_reason": "node_moved"}), account_id, *old_in_params),
                    )

                    # --- 5b) Emit DELETE_CONTEXT for old URIs.
                    #
                    # Build ids using the canonical IndexRecord.generate_id().
                    from core.lexical import lexical_text_digest
                    from core.models import IndexRecord as _IndexRecord

                    def _record_id(uri: str, level: int) -> str:
                        return _IndexRecord.generate_id(uri, level)

                    # Restrict events strictly to the nodes actually moved by this call
                    # (never pre-existing children already under to_prefix).
                    moved_in_sql, moved_in_params = self.sql_dialect.in_clause("uri", sorted(new_versions))
                    cur.execute(
                        f"SELECT uri FROM context_nodes WHERE account_id = %s AND (uri = %s OR uri LIKE %s ESCAPE '!') AND {moved_in_sql}",
                        (account_id, to_uri, to_like, *moved_in_params),
                    )
                    all_new_uris = [row[0] for row in cur.fetchall() if row[0] in new_versions]

                    for new_uri in all_new_uris:
                        old_uri = (
                            from_uri
                            if new_uri == to_uri
                            else from_prefix + new_uri[len(to_prefix) :]
                        )
                        # Build ids for L0, L1, L2 (with /content.md suffix)
                        ids_to_delete = [
                            _record_id(old_uri, 0),
                            _record_id(old_uri, 1),
                            _record_id(old_uri.rstrip("/") + "/content.md", 2),
                        ]
                        cur.execute(
                            """
                            INSERT INTO outbox_events
                                (event_id, event_type, uri, account_id,
                                 payload, status, retry_count, created_at)
                            VALUES (%s, 'DELETE_CONTEXT', %s, %s,
                                    %s, 'PENDING', 0, NOW())
                            """,
                            (
                                str(_uuid.uuid4()),
                                old_uri,
                                account_id,
                                self._adapt_json({"ids_to_delete": ids_to_delete}),
                            ),
                        )

                    # --- 5c) Emit UPSERT_CONTEXT for new URIs.
                    #
                    # Reuse the complete builder, including L3 descriptors and
                    # canonical revisions. Keep the move path's existing L1.
                    cur.execute(
                        "SELECT uri, abstract, overview, content, "
                        "owner_space, category, context_type, metadata, version, created_at "
                        "FROM context_nodes "
                        f"WHERE account_id = %s AND (uri = %s OR uri LIKE %s ESCAPE '!') AND {moved_in_sql}",
                        (account_id, to_uri, to_like, *moved_in_params),
                    )
                    moved_rows = [row for row in cur.fetchall() if row[0] in new_versions]

                    for row in moved_rows:
                        (r_uri, r_abstract, r_overview, r_content, r_owner, r_cat, r_ct,
                         raw_metadata, version, created_at) = row
                        from index.index_record_builder import build_index_records
                        metadata = committed_node_metadata(
                            self.sql_dialect.driver.decode_json(raw_metadata, {}), created_at, version
                        )
                        node = ContextNode(uri=r_uri, context_type=r_ct, category=r_cat, level=2,
                            owner_space=r_owner, abstract=r_abstract or "", overview=r_overview or "",
                            content=r_content or "", metadata=metadata)
                        built = build_index_records(node)
                        if r_overview and built and not any(record.level == 1 for record in built):
                            built.append(_IndexRecord(id=_record_id(r_uri, 1), uri=r_uri, level=1,
                                text=r_overview, filters=dict(built[0].filters),
                                metadata={
                                    **built[0].metadata,
                                    "level": "overview",
                                    "record_kind": "node_overview",
                                    "overview_digest": lexical_text_digest(r_overview),
                                }))
                        from dataclasses import asdict
                        records = [asdict(record) for record in built]

                        if records:
                            cur.execute(
                                """
                                INSERT INTO outbox_events
                                    (event_id, event_type, uri, account_id,
                                     payload, status, retry_count, created_at)
                                VALUES (%s, 'UPSERT_CONTEXT', %s, %s,
                                        %s, 'PENDING', 0, NOW())
                                """,
                                (
                                    str(_uuid.uuid4()),
                                    r_uri,
                                    account_id,
                                    self._adapt_json({"records": records}),
                                ),
                            )
