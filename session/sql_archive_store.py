# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""PostgreSQL-backed SessionArchiveStore implementation.

Stores session archives in a ``session_archives`` table instead of
per-archive AGFS directories.  Same public interface as
``session.archive_store.SessionArchiveStore``.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime

from core.models import RequestContext, Role
from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn
from fs.sql_adapter.driver import decode_json_value, decode_utc_timestamp
from fs.sql_adapter.pool import PoolAdapterMixin
from session.models import ArchiveEntry, ArchiveWriteResult

try:
    import psycopg2
    from psycopg2.extras import Json

    _HAS_PSYCOPG2 = True
except ImportError:
    psycopg2 = None
    Json = None
    _HAS_PSYCOPG2 = False

logger = logging.getLogger(__name__)


def _metadata_from_db(raw) -> dict:
    decoded = decode_json_value(raw, {})
    return dict(decoded) if isinstance(decoded, dict) else {}


def _format_timestamp(value) -> str:
    if not value:
        return ""
    if isinstance(value, datetime):
        dt = decode_utc_timestamp(value)
        return str(dt) if dt is not None else str(value)
    return str(value)


def _is_merged_metadata(metadata: dict) -> bool:
    return str(metadata.get("archive_status", metadata.get("status", ""))).upper() == "MERGED"


class SQLSessionArchiveStore(PoolAdapterMixin):
    """PostgreSQL-backed session archive storage.

    Provides the same ``write_archive``, ``list_archives``,
    ``read_archive``, and ``read_archive_abstract`` methods as the
    AGFS-based ``SessionArchiveStore``, but backed by a single
    ``session_archives`` table.
    """

    migration_read_methods = frozenset({
        'get_session_owner', 'list_archives', 'list_archives_since', 'read_archive',
        'read_archive_abstract', 'read_archive_by_id'
    })
    migration_private_writes = frozenset({'_persist_archive'})

    def __init__(
        self,
        connection_string: str | None = None,
        pool_size: int = 5,
        pool=None,
        dialect: str = "postgresql",
    ):
        driver = infer_sql_driver_for_dialect_or_dsn(
            pool.sql_dialect if pool is not None else dialect,
            pool.connection_string if pool is not None else connection_string,
        )
        if driver.name == "psycopg2":
            if not _HAS_PSYCOPG2:
                raise ImportError(
                    "psycopg2 is required for SQLSessionArchiveStore. "
                    "Install with: pip install psycopg2-binary"
                )
        else:
            driver.require_available("SQLSessionArchiveStore")
        self._init_pool(pool, connection_string, pool_size, dialect)
        self._ensure_table()

    # ------------------------------------------------------------------
    # Connection pool: PoolAdapterMixin provides the bounded standalone
    # pool; _create_connection uses this module's psycopg2 for PG/openGauss
    # so unit tests that patch it keep working, and sql_driver otherwise.
    # ------------------------------------------------------------------

    def _create_connection(self):
        if self.sql_driver.name == "psycopg2":
            return psycopg2.connect(self._connection_string)
        return self.sql_driver.connect(self._connection_string)

    def _archive_owner_filter(self, ctx):
        if self.sql_dialect.capabilities.supports_rls or ctx.role in (Role.ADMIN, Role.ROOT):
            return "", ()
        return " AND owner_user_id = %s AND owner_agent_id = %s", (ctx.user_id, ctx.agent_id)

    def _json(self, value):
        if self.sql_driver.name == "psycopg2" and Json is not None:
            return Json(value)
        return self.sql_driver.adapt_json(value)

    def _ts(self, value):
        return self.sql_driver.adapt_timestamp(value)

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _ensure_table(self) -> None:
        from fs.sql_adapter.schema import ensure_schema, store_schema_error

        with self._schema_connection() as conn:
            try:
                ensure_schema(conn, self.sql_dialect)
            except Exception as exc:
                raise store_schema_error(exc, f"Failed to ensure schema: {exc}") from exc

    def write_archive(
        self,
        session_id: str,
        overview: str,
        abstract: str,
        messages: list[dict],
        ctx: RequestContext,
        archive_id: str | None = None,
        metadata: dict | None = None,
    ) -> ArchiveWriteResult:
        """Write an archive idempotently using the configured SQL dialect."""
        self.bind_context(ctx, session_id=session_id)
        if archive_id is None:
            archive_id = f"{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"

        uri = f"ctx://{ctx.account_id}/sessions/{session_id}/history/{archive_id}"
        now = datetime.now(UTC).isoformat()

        archive_metadata = dict(metadata or {})
        archive_metadata.update(
            {
                "archive_id": archive_id,
                "session_id": session_id,
                "created_at": now,
                "message_count": len(messages),
                "owner_user_id": ctx.user_id,
                "owner_agent_id": ctx.agent_id,
            }
        )

        try:
            self._persist_archive(ctx, (
                archive_id, session_id, ctx.account_id, abstract or '', overview or '',
                self._json(messages), self._json(archive_metadata), now, ctx.user_id, ctx.agent_id,
            ))
            return ArchiveWriteResult(
                archive_id=archive_id,
                session_id=session_id,
                uri=uri,
                success=True,
                created_at=now,
            )
        except Exception as exc:
            if getattr(exc, "write_not_started", False):
                raise
            return ArchiveWriteResult(
                archive_id=archive_id,
                session_id=session_id,
                uri=uri,
                success=False,
                error=str(exc),
            )

    def _persist_archive(self, ctx, params):
        # Let admission observe the transaction outcome before returning the
        # public ArchiveWriteResult to callers of write_archive.
        with self._connection_transaction() as conn, conn.cursor() as cur:
            self.bind_context(conn, ctx)
            self.sql_dialect.insert_session_archive(cur, params)

    def list_archives(self, session_id: str, ctx: RequestContext) -> list[ArchiveEntry]:
        """List all archives for a session, newest first."""
        self.bind_context(ctx, session_id=session_id)
        d = self.sql_dialect
        archive_status_expr = d.json_extract_text("metadata", "archive_status")
        status_expr = d.json_extract_text("metadata", "status")
        owner_filter, owner_params = self._archive_owner_filter(ctx)
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT archive_id, session_id, abstract, overview,
                           messages, metadata, created_at
                    FROM session_archives
                    WHERE account_id = %s AND session_id = %s{owner_filter}
                      AND UPPER(COALESCE(
                            {archive_status_expr}, {status_expr}, 'ACTIVE'
                          )) <> 'MERGED'
                    ORDER BY created_at DESC
                    """,
                    (ctx.account_id, session_id, *owner_params),
                )
                rows = cur.fetchall()
        except Exception:
            return []
        finally:
            conn.rollback()
            self._return_connection(conn)

        entries: list[ArchiveEntry] = []
        for row in rows:
            (
                archive_id,
                sess_id,
                abstract,
                overview,
                messages_raw,
                metadata_raw,
                created_at,
            ) = row

            meta = _metadata_from_db(metadata_raw)
            if _is_merged_metadata(meta):
                continue

            entries.append(
                ArchiveEntry(
                    archive_id=archive_id,
                    session_id=sess_id,
                    overview=overview or "",
                    abstract=abstract or "",
                    messages=[],  # Don't include full messages in list
                    created_at=_format_timestamp(created_at),
                    metadata=meta,
                )
            )
        return entries

    def list_archives_since(
        self,
        since: datetime,
        ctx: RequestContext,
        limit: int = 50,
    ) -> list[ArchiveEntry]:
        """List archives created since a given timestamp, across all sessions.

        Args:
            since: Only return archives created after this timestamp
            ctx: RequestContext for account_id
            limit: Maximum number of archives to return (default 50)

        Returns:
            List of ArchiveEntry with messages included, ordered by created_at DESC
        """
        self.bind_context(ctx)
        d = self.sql_dialect
        archive_status_expr = d.json_extract_text("metadata", "archive_status")
        status_expr = d.json_extract_text("metadata", "status")
        owner_filter, owner_params = self._archive_owner_filter(ctx)
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT archive_id, session_id, abstract, overview,
                           messages, metadata, created_at
                    FROM session_archives
                    WHERE account_id = %s AND created_at > %s{owner_filter}
                      AND UPPER(COALESCE(
                            {archive_status_expr}, {status_expr}, 'ACTIVE'
                          )) <> 'MERGED'
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (ctx.account_id, self._ts(since), *owner_params, limit),
                )
                rows = cur.fetchall()
        except Exception:
            return []
        finally:
            conn.rollback()
            self._return_connection(conn)

        entries: list[ArchiveEntry] = []
        for row in rows:
            (
                archive_id,
                sess_id,
                abstract,
                overview,
                messages_raw,
                metadata_raw,
                created_at,
            ) = row

            # Parse messages
            decoded_messages = decode_json_value(messages_raw, [])
            messages = list(decoded_messages) if decoded_messages is not None else []

            meta = _metadata_from_db(metadata_raw)
            if _is_merged_metadata(meta):
                continue

            entries.append(
                ArchiveEntry(
                    archive_id=archive_id,
                    session_id=sess_id,
                    overview=overview or "",
                    abstract=abstract or "",
                    messages=messages,
                    created_at=_format_timestamp(created_at),
                    metadata=meta,
                )
            )
        return entries

    def read_archive(
        self,
        session_id: str,
        archive_id: str,
        ctx: RequestContext,
    ) -> ArchiveEntry | None:
        """Read a full session archive including messages."""
        self.bind_context(ctx, session_id=session_id)
        owner_filter, owner_params = self._archive_owner_filter(ctx)
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT archive_id, session_id, abstract, overview,
                           messages, metadata, created_at
                    FROM session_archives
                    WHERE archive_id = %s AND session_id = %s AND account_id = %s{owner_filter}
                    """,
                    (archive_id, session_id, ctx.account_id, *owner_params),
                )
                row = cur.fetchone()
        except Exception:
            return None
        finally:
            conn.rollback()
            self._return_connection(conn)

        if row is None:
            return None

        return self._entry_from_row(row)

    @staticmethod
    def _entry_from_row(row) -> ArchiveEntry:
        (
            aid,
            sess_id,
            abstract,
            overview,
            messages_raw,
            metadata_raw,
            created_at,
        ) = row

        # Parse messages
        decoded_messages = decode_json_value(messages_raw, [])
        messages = list(decoded_messages) if decoded_messages is not None else []

        meta = _metadata_from_db(metadata_raw)

        return ArchiveEntry(
            archive_id=aid,
            session_id=sess_id,
            overview=overview or "",
            abstract=abstract or "",
            messages=messages,
            created_at=_format_timestamp(created_at),
            metadata=meta,
        )

    def read_user_archive_evidence(self, archive_id, ctx):
        from core.tenant_scope import DBTenantScope, current_tenant_scope, tenant_scope

        current = current_tenant_scope()
        if current and (current.account_id, current.user_id) != (ctx.account_id, ctx.user_id):
            raise PermissionError("Archive evidence scope differs from the request")
        evidence_ctx = replace(ctx, agent_id="")
        scope = DBTenantScope(ctx.account_id, user_id=ctx.user_id, worker_mode="archive_evidence")
        with tenant_scope(scope):
            return self.read_archive_by_id(archive_id, evidence_ctx)

    def read_archive_by_id(self, archive_id: str, ctx: RequestContext) -> ArchiveEntry | None:
        """Resolve a unique archive within the requested account and owner."""
        if not (ctx.user_id or ctx.agent_id):
            return None
        self.bind_context(ctx)
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT archive_id, session_id, abstract, overview, messages, metadata, created_at "
                    "FROM session_archives WHERE account_id = %s AND archive_id = %s "
                    f"AND NULLIF(owner_user_id, '') {self.sql_dialect.null_safe_equal_operator} NULLIF(%s, '') "
                    "AND (%s OR owner_agent_id = %s) LIMIT 2",
                    (ctx.account_id, archive_id, ctx.user_id, not ctx.agent_id, ctx.agent_id),
                )
                rows = cur.fetchall()
        finally:
            conn.rollback()
            self._return_connection(conn)
        return self._entry_from_row(rows[0]) if len(rows) == 1 else None

    def read_archive_abstract(
        self,
        session_id: str,
        archive_id: str,
        ctx: RequestContext,
    ) -> str | None:
        """Read only the abstract from an archive."""
        self.bind_context(ctx, session_id=session_id)
        owner_filter, owner_params = self._archive_owner_filter(ctx)
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT abstract, metadata FROM session_archives
                    WHERE archive_id = %s AND session_id = %s AND account_id = %s{owner_filter}
                    """,
                    (archive_id, session_id, ctx.account_id, *owner_params),
                )
                row = cur.fetchone()
        except Exception:
            return None
        finally:
            conn.rollback()
            self._return_connection(conn)

        if row is None:
            return None
        return row[0] or None

    def delete_archive(
        self,
        session_id: str,
        archive_id: str,
        ctx: RequestContext,
    ) -> bool:
        """Delete a single archive row for the current account and session."""
        self.bind_context(ctx, session_id=session_id)
        owner_filter, owner_params = self._archive_owner_filter(ctx)
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    DELETE FROM session_archives
                    WHERE archive_id = %s AND session_id = %s AND account_id = %s{owner_filter}
                    """,
                    (archive_id, session_id, ctx.account_id, *owner_params),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return False
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            return False
        finally:
            self._return_connection(conn)

    def delete_session_archives(self, session_id: str, ctx: RequestContext) -> int:
        """Delete exact-owner rows plus ADMIN/ROOT-visible ownerless legacy rows."""
        self.bind_context(ctx, session_id=session_id)
        role = ctx.role if isinstance(ctx.role, Role) else Role(str(ctx.role).upper())
        may_delete_legacy = role in (Role.ADMIN, Role.ROOT)
        if not may_delete_legacy and not (ctx.user_id or ctx.agent_id):
            return 0
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    DELETE FROM session_archives
                    WHERE account_id = %s AND session_id = %s
                      AND (
                        (NULLIF(owner_user_id, '') {self.sql_dialect.null_safe_equal_operator} NULLIF(%s, '')
                         AND NULLIF(owner_agent_id, '') {self.sql_dialect.null_safe_equal_operator} NULLIF(%s, ''))
                        OR (%s AND NULLIF(owner_user_id, '') IS NULL
                               AND NULLIF(owner_agent_id, '') IS NULL)
                      )
                    """,
                    (ctx.account_id, session_id, ctx.user_id, ctx.agent_id, may_delete_legacy),
                )
                count = cur.rowcount
            conn.commit()
            return count
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)

    def get_session_owner(self, session_id: str, ctx: RequestContext) -> tuple[str, str] | None:
        from core.tenant_scope import DBTenantScope, tenant_scope

        self.bind_context(ctx, session_id=session_id)
        conn = self._get_connection()
        try:
            with tenant_scope(DBTenantScope(ctx.account_id, scope_mode="system_worker")):
                self.bind_tenant(conn, ctx.account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT owner_user_id, owner_agent_id
                    FROM session_archives
                    WHERE account_id = %s AND session_id = %s
                    """,
                    (ctx.account_id, session_id),
                )
                rows = cur.fetchall()
            conn.rollback()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)
        owners = {(user or "", agent or "") for user, agent in rows}
        owners.discard(("", ""))
        if len(owners) > 1:
            raise PermissionError("conflicting durable session owners")
        owner = next(iter(owners)) if owners else None
        if owner is not None and not all(owner):
            raise PermissionError("invalid durable session owner metadata")
        return owner

    def unmark_archive_merged(
        self,
        session_id: str,
        archive_id: str,
        ctx: RequestContext,
        merged_into: str,
    ) -> bool:
        """Undo a merge marker when a merge operation rolls back."""
        self.bind_context(ctx, session_id=session_id)
        owner_filter, owner_params = self._archive_owner_filter(ctx)
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT metadata FROM session_archives
                    WHERE archive_id = %s AND session_id = %s AND account_id = %s{owner_filter}
                    """,
                    (archive_id, session_id, ctx.account_id, *owner_params),
                )
                row = cur.fetchone()
                if row is None:
                    conn.rollback()
                    return False

                metadata = _metadata_from_db(row[0])
                if metadata.get("merged_into") != merged_into:
                    conn.rollback()
                    return False

                metadata.pop("archive_status", None)
                if str(metadata.get("status", "")).upper() == "MERGED":
                    metadata.pop("status", None)
                metadata.pop("merged_into", None)
                metadata.pop("merged_at", None)

                cur.execute(
                    f"""
                    UPDATE session_archives
                    SET metadata = %s
                    WHERE archive_id = %s AND session_id = %s AND account_id = %s{owner_filter}
                    """,
                    (self._json(metadata), archive_id, session_id, ctx.account_id, *owner_params),
                )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            return False
        finally:
            self._return_connection(conn)

    def mark_archive_merged(
        self,
        session_id: str,
        archive_id: str,
        ctx: RequestContext,
        merged_into: str,
    ) -> bool:
        """Mark an archive row as merged into another archive."""
        self.bind_context(ctx, session_id=session_id)
        merge_expr = self.sql_dialect.json_merge_top_level("metadata")
        owner_filter, owner_params = self._archive_owner_filter(ctx)
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            marker = {
                "archive_status": "MERGED",
                "merged_into": merged_into,
                "merged_at": datetime.now(UTC).isoformat(),
            }
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE session_archives
                    SET metadata = {merge_expr}
                    WHERE archive_id = %s AND session_id = %s AND account_id = %s{owner_filter}
                    """,
                    (self._json(marker), archive_id, session_id, ctx.account_id, *owner_params),
                )
                matched = cur.rowcount == 1
                if not matched and cur.rowcount == 0 and self.sql_dialect.name == "mysql":
                    cur.execute(
                        f"""
                        SELECT 1 FROM session_archives
                        WHERE archive_id = %s AND session_id = %s AND account_id = %s{owner_filter}
                        """,
                        (archive_id, session_id, ctx.account_id, *owner_params),
                    )
                    matched = cur.fetchone() is not None
                if not matched:
                    conn.rollback()
                    return False
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            return False
        finally:
            self._return_connection(conn)
