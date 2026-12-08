"""Transactional PostgreSQL tool-result artifact store."""

from __future__ import annotations

import hashlib
import re
from contextlib import suppress

from core.models import RequestContext
from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn
from fs.sql_adapter.driver import decode_json_value
from fs.sql_adapter.pool import PoolAdapterMixin

from .models import ArtifactMetadata
from .store_base import (
    ArtifactNotVisibleError,
    ArtifactStoreUnavailableError,
    ToolResultArtifactStore,
    artifact_reuse_matches,
    decode_utf8_range,
    metadata_visible,
    require_session_owner,
)

try:
    import psycopg2
    from psycopg2.extras import Json
except ImportError:
    psycopg2 = None
    Json = None


_ARTIFACT_ID = re.compile(r"^tr_[a-f0-9]{16,64}(?:_[a-f0-9]{8,16})?$")


class SQLToolResultArtifactStore(PoolAdapterMixin, ToolResultArtifactStore):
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
            if psycopg2 is None:
                raise ImportError("psycopg2 is required for SQLToolResultArtifactStore")
        else:
            driver.require_available("SQLToolResultArtifactStore")
        self._init_pool(pool, connection_string, pool_size, dialect)
        from fs.sql_adapter.schema import ensure_schema

        conn = self._get_connection()
        try:
            ensure_schema(conn, self.sql_dialect)
        finally:
            self._return_connection(conn)

    def _create_connection(self):
        if self.sql_driver.name == "psycopg2":
            return psycopg2.connect(self._connection_string)
        return self.sql_driver.connect(self._connection_string)

    def _bind_tenant(self, conn, account_id: str) -> None:
        if self.sql_dialect.capabilities.supports_rls:
            self.bind_tenant(conn, account_id)
        else:
            self.bind_tenant(conn, account_id, dialect=self.sql_dialect)

    def _json(self, value):
        if self.sql_driver.name == "psycopg2" and Json is not None:
            return Json(value)
        return self.sql_driver.adapt_json(value)

    @staticmethod
    def _rollback_failed_read(conn) -> None:
        try:
            conn.rollback()
        except Exception:
            with suppress(Exception):
                conn.close()

    @staticmethod
    def _metadata(raw) -> ArtifactMetadata:
        return ArtifactMetadata.from_dict(decode_json_value(raw, {}))

    def write(self, metadata: ArtifactMetadata, output_text: str, ctx: RequestContext) -> bool:
        self.bind_context(ctx, session_id=metadata.session_id)
        require_session_owner(metadata.session_id, ctx)
        if not metadata_visible(metadata, metadata.session_id, ctx):
            raise ArtifactNotVisibleError("not_found_or_not_visible")
        encoded = output_text.encode("utf-8")
        if (
            len(encoded) != metadata.original_bytes
            or hashlib.sha256(encoded).hexdigest() != metadata.sha256
        ):
            raise ValueError("artifact output does not match metadata")
        conn = self._get_connection()
        try:
            self._bind_tenant(conn, ctx.account_id)
            with conn.cursor() as cur:
                params = (
                    ctx.account_id,
                    metadata.session_id,
                    ctx.user_id,
                    ctx.agent_id,
                    metadata.artifact_id,
                    output_text,
                    self._json(metadata.to_dict()),
                    metadata.sha256,
                    metadata.created_at,
                )
                inserted = self.sql_dialect.insert_tool_result_artifact(cur, params)
                if inserted:
                    conn.commit()
                    return False
                # INSERT waits for a concurrent unique-key winner. A new
                # READ COMMITTED statement can then observe and verify it.
                cur.execute(
                    """
                    SELECT metadata, output_text FROM tool_result_artifacts
                    WHERE account_id=%s AND session_id=%s AND owner_user_id=%s
                      AND owner_agent_id=%s AND artifact_id=%s
                    """,
                    (
                        ctx.account_id,
                        metadata.session_id,
                        ctx.user_id,
                        ctx.agent_id,
                        metadata.artifact_id,
                    ),
                )
                existing = cur.fetchone()
                if existing is None:
                    raise ArtifactStoreUnavailableError(
                        "concurrent artifact write could not be verified"
                    )
                existing_metadata = self._metadata(existing[0])
                if artifact_reuse_matches(
                    existing_metadata,
                    metadata,
                    existing[1],
                    output_text,
                ):
                    conn.rollback()
                    return True
                raise FileExistsError("artifact identity conflict")
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)

    def read_all(
        self, artifact_id: str, session_id: str, ctx: RequestContext
    ) -> tuple[ArtifactMetadata, str]:
        self.bind_context(ctx, session_id=session_id)
        require_session_owner(session_id, ctx)
        conn = self._get_connection()
        try:
            self._bind_tenant(conn, ctx.account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT metadata, output_text FROM tool_result_artifacts
                    WHERE account_id=%s AND session_id=%s AND owner_user_id=%s
                      AND owner_agent_id=%s AND artifact_id=%s
                    """,
                    (ctx.account_id, session_id, ctx.user_id, ctx.agent_id, artifact_id),
                )
                row = cur.fetchone()
            conn.rollback()
        except Exception:
            self._rollback_failed_read(conn)
            raise
        finally:
            self._return_connection(conn)
        if not row:
            raise ArtifactNotVisibleError("not_found_or_not_visible")
        metadata, output = self._metadata(row[0]), row[1]
        encoded = output.encode("utf-8")
        if (
            not metadata_visible(metadata, session_id, ctx)
            or len(encoded) != metadata.original_bytes
            or hashlib.sha256(encoded).hexdigest() != metadata.sha256
        ):
            raise ArtifactNotVisibleError("not_found_or_not_visible")
        return metadata, output

    def read_metadata(
        self,
        artifact_id: str,
        session_id: str,
        ctx: RequestContext,
    ) -> ArtifactMetadata:
        self.bind_context(ctx, session_id=session_id)
        require_session_owner(session_id, ctx)
        conn = self._get_connection()
        try:
            self._bind_tenant(conn, ctx.account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT metadata FROM tool_result_artifacts
                    WHERE account_id=%s AND session_id=%s AND owner_user_id=%s
                      AND owner_agent_id=%s AND artifact_id=%s
                    """,
                    (ctx.account_id, session_id, ctx.user_id, ctx.agent_id, artifact_id),
                )
                row = cur.fetchone()
            conn.rollback()
        except Exception:
            self._rollback_failed_read(conn)
            raise
        finally:
            self._return_connection(conn)
        if not row:
            raise ArtifactNotVisibleError("not_found_or_not_visible")
        metadata = self._metadata(row[0])
        if not metadata_visible(metadata, session_id, ctx):
            raise ArtifactNotVisibleError("not_found_or_not_visible")
        return metadata

    def read_range(self, artifact_id, session_id, ctx, offset_bytes, length_bytes):
        self.bind_context(ctx, session_id=session_id)
        require_session_owner(session_id, ctx)
        if offset_bytes < 0 or length_bytes < 1:
            raise ValueError("offset_bytes must be non-negative and length_bytes must be positive")
        slice_expr, length_expr = self.sql_dialect.utf8_byte_slice("output_text")
        conn = self._get_connection()
        try:
            self._bind_tenant(conn, ctx.account_id)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT metadata,
                           {slice_expr},
                           {length_expr}
                    FROM tool_result_artifacts
                    WHERE account_id=%s AND session_id=%s AND owner_user_id=%s
                      AND owner_agent_id=%s AND artifact_id=%s
                    """,
                    (
                        # Up to three leading continuation bytes may be skipped
                        # and three trailing bytes may finish the last codepoint.
                        offset_bytes + 1,
                        length_bytes + 6,
                        ctx.account_id,
                        session_id,
                        ctx.user_id,
                        ctx.agent_id,
                        artifact_id,
                    ),
                )
                row = cur.fetchone()
            conn.rollback()
        except Exception:
            self._rollback_failed_read(conn)
            raise
        finally:
            self._return_connection(conn)
        if not row:
            raise ArtifactNotVisibleError("not_found_or_not_visible")
        metadata = self._metadata(row[0])
        if not metadata_visible(metadata, session_id, ctx):
            raise ArtifactNotVisibleError("not_found_or_not_visible")
        total_bytes = int(row[2])
        base_offset = min(offset_bytes, total_bytes)
        raw_val = row[1]
        if base_offset >= total_bytes or not raw_val:
            raw = b""
        elif isinstance(raw_val, str):
            raw = raw_val.encode("utf-8")
        else:
            raw = bytes(raw_val)
        decoded = decode_utf8_range(raw, 0, length_bytes)
        decoded["actual_offset_bytes"] += base_offset
        decoded["next_offset_bytes"] += base_offset
        decoded["eof"] = decoded["next_offset_bytes"] >= total_bytes
        return {"metadata": metadata.to_dict(), "ref": metadata.ref, **decoded}

    def list(
        self, session_id: str, ctx: RequestContext, limit: int = 50, cursor: str | None = None
    ) -> dict:
        self.bind_context(ctx, session_id=session_id)
        require_session_owner(session_id, ctx)
        if limit < 1 or limit > 100:
            raise ValueError("limit must be between 1 and 100")
        if cursor is not None and not _ARTIFACT_ID.fullmatch(cursor):
            raise ValueError("invalid cursor")
        conn = self._get_connection()
        try:
            self._bind_tenant(conn, ctx.account_id)
            with conn.cursor() as cur:
                if cursor is not None:
                    cur.execute(
                        """
                        SELECT 1 FROM tool_result_artifacts
                        WHERE account_id=%s AND session_id=%s AND owner_user_id=%s
                          AND owner_agent_id=%s AND artifact_id=%s
                        """,
                        (ctx.account_id, session_id, ctx.user_id, ctx.agent_id, cursor),
                    )
                    if cur.fetchone() is None:
                        raise ValueError("invalid cursor")
                cur.execute(
                    """
                    SELECT artifact_id, metadata FROM tool_result_artifacts
                    WHERE account_id=%s AND session_id=%s AND owner_user_id=%s
                      AND owner_agent_id=%s AND (%s IS NULL OR artifact_id < %s)
                    ORDER BY artifact_id DESC LIMIT %s
                    """,
                    (
                        ctx.account_id,
                        session_id,
                        ctx.user_id,
                        ctx.agent_id,
                        cursor,
                        cursor,
                        limit + 1,
                    ),
                )
                rows = cur.fetchall()
            conn.rollback()
        except Exception:
            self._rollback_failed_read(conn)
            raise
        finally:
            self._return_connection(conn)
        truncated = len(rows) > limit
        rows = rows[:limit]
        artifacts = []
        for _, raw in rows:
            metadata = self._metadata(raw)
            if metadata_visible(metadata, session_id, ctx):
                artifacts.append(metadata.to_dict() | {"ref": metadata.ref})
        return {
            "artifacts": artifacts,
            "truncated": truncated,
            "next_cursor": rows[-1][0] if truncated and rows else None,
        }

    def delete_session_artifacts(self, session_id: str, ctx: RequestContext) -> int:
        self.bind_context(ctx, session_id=session_id)
        require_session_owner(session_id, ctx)
        conn = self._get_connection()
        try:
            self._bind_tenant(conn, ctx.account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM tool_result_artifacts
                    WHERE account_id=%s AND session_id=%s AND owner_user_id=%s
                      AND owner_agent_id=%s
                    """,
                    (ctx.account_id, session_id, ctx.user_id, ctx.agent_id),
                )
                count = cur.rowcount
            conn.commit()
            return count
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)
