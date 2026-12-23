"""PostgreSQL/openGauss persistence for agent lifecycle traces."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime

from core.errors import before_persistent_write
from fs.sql_adapter.dialect import (
    SQLDialect,
    infer_sql_driver_for_dialect_or_dsn,
    resolve_sql_dialect,
)
from fs.sql_adapter.driver import decode_json_value
from fs.sql_adapter.pool import PoolAdapterMixin, sql_transaction_outcome
from fs.trace_contract import TRACE_READ_METHODS, TRACE_RUNTIME_WRITES
from skills.artifact import validate_skill_publication

try:
    import psycopg2
    from psycopg2.extras import Json

    _HAS_PSYCOPG2 = True
except ImportError:
    psycopg2 = None
    Json = None
    _HAS_PSYCOPG2 = False

logger = logging.getLogger(__name__)

_EVENT_COLUMNS = (
    "event_id, uri, account_id, owner_space, agent_id, session_id, "
    "hook_type, event_index, event_time, content, abstract, overview"
)


def _json_value(value):
    return Json(value)


def _insert_trace_session_events(
    cur,
    *,
    account_id: str,
    evidence_uri: str,
    owner_space: str,
    agent_id: str,
    session_id: str,
    after_event_index: int,
    stop_event_index: int,
    write_batch_id: str = "",
    dialect: SQLDialect | None = None,
) -> int:
    """Project one complete turn into its indexed event stream."""
    d = dialect or resolve_sql_dialect("postgresql")
    batch_expr = d.json_extract_text("content", "write_batch_id")
    cur.execute(
        f"""
        INSERT INTO trace_session_events
            (account_id, evidence_uri, ordinal, event)
        SELECT %s, %s,
               ROW_NUMBER() OVER (ORDER BY event_index),
               content
        FROM trace_events
        WHERE account_id = %s AND session_id = %s
          AND owner_space = %s AND agent_id = %s
          AND event_index > %s AND event_index <= %s
          AND COALESCE({batch_expr}, '') = %s
        ORDER BY event_index
        """,
        (
            account_id,
            evidence_uri,
            account_id,
            session_id,
            owner_space,
            agent_id,
            after_event_index,
            stop_event_index,
            write_batch_id,
        ),
    )
    return int(cur.rowcount)


def _event_uri(account_id: str, session_id: str, event_id: str) -> str:
    return f"ctx://{account_id}/traces/{session_id}/events/{event_id}"


def _turn_id(
    account_id: str,
    owner_space: str,
    agent_id: str,
    session_id: str,
    stop_event_index: int,
) -> str:
    identity = "\0".join((account_id, owner_space, agent_id, session_id, str(stop_event_index)))
    return f"turn_{hashlib.sha256(identity.encode()).hexdigest()[:32]}"


def _event_preview(content: dict, limit: int) -> str:
    event_type = str(content.get("event_type") or "")
    if event_type == "user_message":
        preview = str(content.get("prompt") or "")
    elif event_type in {"tool_start", "tool_success", "tool_failure"}:
        tool_name = str(content.get("tool_name") or "unknown_tool")
        preview = f"[{content.get('hook_type') or event_type}] {tool_name}"
    elif (
        event_type in {"assistant_message", "turn_end"}
        and content.get("assistant_message") is not None
    ):
        preview = str(content.get("assistant_message") or "")
    else:
        preview = f"[{content.get('hook_type') or event_type or 'hook_event'}]"
    return preview.replace("\n", " ")[:limit]


class SQLTraceEventStore(PoolAdapterMixin):
    """Store individual hook events and finalized per-turn aggregates."""

    # These SQL lookups may backfill events or retire completed scheduler entries.
    migration_runtime_writes = TRACE_RUNTIME_WRITES | {
        'list_pending_skill_accounts', 'read_skill_trace_event_page',
    }
    migration_read_methods = TRACE_READ_METHODS - migration_runtime_writes

    def __init__(
        self,
        connection_string: str | None = None,
        pool_size: int = 5,
        pool=None,
        max_turn_events: int = 128,
        dialect: str = "postgresql",
    ) -> None:
        driver = infer_sql_driver_for_dialect_or_dsn(
            pool.sql_dialect if pool is not None else dialect,
            pool.connection_string if pool is not None else connection_string,
        )
        if driver.name == "psycopg2":
            if not _HAS_PSYCOPG2:
                raise ImportError(
                    "psycopg2 is required for SQLTraceEventStore. "
                    "Install with: pip install psycopg2-binary"
                )
        else:
            driver.require_available("SQLTraceEventStore")
        if max_turn_events < 2 or max_turn_events > 1024:
            raise ValueError("max_turn_events must be between 2 and 1024")
        self._max_turn_events = max_turn_events
        self._init_pool(pool, connection_string, pool_size, dialect)
        self._ensure_table()

    def _create_connection(self):
        # Use this module's psycopg2 for PG/openGauss so unit tests that patch
        # it at module level keep working; delegate to sql_driver otherwise.
        if self.sql_driver.name == "psycopg2":
            return psycopg2.connect(self._connection_string)
        return self.sql_driver.connect(self._connection_string)

    def _bind_tenant(self, conn, account_id: str) -> None:
        if self.sql_dialect.name == "mysql":
            self.bind_tenant(conn, account_id, dialect=self.sql_dialect)
        else:
            self.bind_tenant(conn, account_id)

    def _json(self, value):
        if self.sql_dialect.name == "mysql":
            return self.sql_driver.adapt_json(value)
        return _json_value(value)

    def _lock_mysql_candidates_by_evidence(
        self, cur, *, account_id: str, uris: list[str], worker_id: str
    ) -> list[str]:
        in_sql, in_params = self.sql_dialect.in_clause("e.evidence_uri", uris)
        cur.execute(
            f"SELECT DISTINCT c.candidate_id FROM skill_candidates AS c "
            f"JOIN skill_candidate_evidence e ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
            f"WHERE c.account_id = %s AND {in_sql} AND c.state = 'processing' "
            f"  AND c.lease_owner = %s AND c.lease_until > NOW(6) FOR UPDATE OF c",
            (account_id, *in_params, worker_id),
        )
        return [row[0] for row in cur.fetchall()]

    def _update_candidates_by_evidence_sql(self, set_clause: str, extra_where: str) -> str:
        """Build a dialect-portable multi-table UPDATE over skill_candidates + evidence."""
        if self.sql_dialect.name == "mysql":
            return (
                "UPDATE skill_candidates AS c "
                "JOIN skill_candidate_evidence e "
                "  ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                f"SET {set_clause} "
                f"WHERE c.account_id = %s AND {extra_where}"
            )
        return (
            "UPDATE skill_candidates AS c "
            f"SET {set_clause} "
            "FROM skill_candidate_evidence e "
            "WHERE c.account_id = %s "
            "  AND e.account_id = c.account_id "
            "  AND e.candidate_id = c.candidate_id "
            f"  AND {extra_where}"
        )

    def _ensure_table(self) -> None:
        from fs.sql_adapter.schema import ensure_schema

        with self._schema_connection() as conn:
            try:
                ensure_schema(conn, self.sql_dialect)
            except Exception as exc:
                from fs.sql_adapter.schema import store_schema_error
                raise store_schema_error(exc, f"Failed to ensure trace schema: {exc}") from exc

    def insert(
        self,
        *,
        event_id: str,
        account_id: str,
        owner_space: str,
        agent_id: str,
        session_id: str,
        hook_type: str,
        content: dict,
        event_time: datetime | None = None,
    ) -> dict:
        """Persist one hook event idempotently by ``event_id``."""
        with before_persistent_write():
            if not event_id:
                raise ValueError("event_id is required")
            if len(event_id) > 64:
                raise ValueError("event_id exceeds 64 characters")
            if not account_id:
                raise ValueError("account_id is required")
            if not session_id or session_id == "unknown":
                raise ValueError("valid session_id is required")
            if len(session_id) > 128:
                raise ValueError("session_id exceeds 128 characters")
            if len(hook_type) > 64:
                raise ValueError("hook_type exceeds 64 characters")
            if not isinstance(content, dict):
                raise ValueError("trace content must be an object")

            event_time = event_time or datetime.now(UTC)
            uri = _event_uri(account_id, session_id, event_id)
            abstract = _event_preview(content, 200)
            overview = _event_preview(content, 500)

        with self._connection_transaction() as conn:
            self._bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                inserted, row = self.sql_dialect.insert_trace_event(
                    cur,
                    (
                        event_id,
                        uri,
                        account_id,
                        owner_space,
                        agent_id,
                        session_id,
                        hook_type,
                        event_time,
                        self._json(content),
                        abstract,
                        overview,
                    ),
                )
                if row is None:
                    cur.execute(
                        f"SELECT {_EVENT_COLUMNS} FROM trace_events "
                        "WHERE account_id = %s AND event_id = %s",
                        (account_id, event_id),
                    )
                    row = cur.fetchone()
                if row is None:
                    raise RuntimeError("trace event was not persisted")

        return {
            "ok": True,
            "event_id": row[0],
            "uri": row[1],
            "event_index": int(row[7]),
            "inserted": inserted,
        }

    def find_event(
        self,
        *,
        event_id: str,
        account_id: str,
        owner_space: str,
        agent_id: str,
        session_id: str,
        hook_type: str,
    ) -> dict | None:
        """Return an already-persisted authenticated trace event without consuming write quota."""
        with self._connection_transaction(write=False) as conn:
            self._bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT event_id, uri, event_index FROM trace_events "
                    "WHERE account_id = %s AND owner_space = %s AND agent_id = %s "
                    "AND session_id = %s AND event_id = %s AND hook_type = %s",
                    (account_id, owner_space, agent_id, session_id, event_id, hook_type),
                )
                row = cur.fetchone()
        if row is None:
            return None
        return {"ok": True, "event_id": row[0], "uri": row[1], "event_index": int(row[2]), "inserted": False}

    def finalize_session(
        self,
        *,
        account_id: str,
        owner_space: str,
        agent_id: str,
        session_id: str,
        stop_event_index: int,
        expected_batch_id: str | None = None,
    ) -> dict:
        """Aggregate exactly one turn-end-bounded turn into ``trace_sessions``."""
        if not session_id or session_id == "unknown":
            raise ValueError("valid session_id is required")
        if stop_event_index <= 0:
            raise ValueError("stop_event_index must be positive")

        d = self.sql_dialect
        batch_expr = d.json_extract_text("content", "write_batch_id")
        gen_expr = d.json_extract_text("content", "feedback_session_generation")
        with self._connection_transaction() as conn:
            self._bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT event_time, COALESCE({batch_expr}, ''), COALESCE({gen_expr}, '')
                    FROM trace_events
                    WHERE account_id = %s AND session_id = %s
                      AND owner_space = %s AND agent_id = %s
                      AND event_index = %s
                      AND hook_type IN ('turn_end', 'Stop')
                    """,
                    (
                        account_id,
                        session_id,
                        owner_space,
                        agent_id,
                        stop_event_index,
                    ),
                )
                stop_row = cur.fetchone()
                if stop_row is None:
                    raise ValueError("turn-end event not found")

                write_batch_id = stop_row[1]
                feedback_generation = str(stop_row[2] or "") if len(stop_row) > 2 else ""
                if expected_batch_id and write_batch_id != expected_batch_id:
                    raise ValueError("turn-end batch mismatch")
                prev_stop_index = None
                if not write_batch_id:
                    cur.execute(
                        f"""
                        SELECT MAX(event_index)
                        FROM trace_events
                        WHERE account_id = %s AND session_id = %s
                          AND owner_space = %s AND agent_id = %s
                          AND hook_type IN ('turn_end', 'Stop') AND event_index < %s
                          AND COALESCE({batch_expr}, '') = ''
                        """,
                        (
                            account_id,
                            session_id,
                            owner_space,
                            agent_id,
                            stop_event_index,
                        ),
                    )
                    previous_row = cur.fetchone()
                    prev_stop_index = previous_row[0] if previous_row else None

                events, total_event_count, started_at, ended_at = self._fetch_turn_events(
                    cur,
                    account_id,
                    owner_space,
                    agent_id,
                    session_id,
                    int(prev_stop_index or 0),
                    stop_event_index,
                    write_batch_id,
                )
                if not events:
                    raise RuntimeError("turn-end-bounded trace turn is empty")

                turn_id = _turn_id(
                    account_id,
                    owner_space,
                    agent_id,
                    session_id,
                    stop_event_index,
                )
                uri = f"ctx://{account_id}/traces/{session_id}/turns/{turn_id}"
                abstract = self._session_abstract(events)
                metadata = self._session_metadata(events, total_event_count)
                stored_content = [event["content"] for event in events]
                persisted_uri = self.sql_dialect.upsert_trace_session(
                    cur,
                    (
                        turn_id,
                        uri,
                        account_id,
                        owner_space,
                        agent_id,
                        session_id,
                        started_at or stop_row[0],
                        ended_at or stop_row[0],
                        total_event_count,
                        abstract,
                        abstract,
                        self._json(stored_content),
                        self._json(metadata),
                        stop_event_index,
                        prev_stop_index,
                    ),
                )
                cur.execute(
                    """
                    DELETE FROM trace_session_events
                    WHERE account_id = %s AND evidence_uri = %s
                    """,
                    (account_id, uri),
                )
                _insert_trace_session_events(
                    cur,
                    account_id=account_id,
                    evidence_uri=uri,
                    owner_space=owner_space,
                    agent_id=agent_id,
                    session_id=session_id,
                    after_event_index=int(prev_stop_index or 0),
                    stop_event_index=stop_event_index,
                    write_batch_id=write_batch_id,
                    dialect=d,
                )

        return {
            "ok": True,
            "uri": persisted_uri or uri,
            "turn_id": turn_id,
            "event_count": total_event_count,
            "stored_event_count": len(events),
            "stop_event_index": stop_event_index,
            "prev_stop_event_index": prev_stop_index,
            "status": "finalized",
            "feedback_session_generation": feedback_generation,
        }

    def enqueue_skill_candidate_from_trace(
        self,
        *,
        account_id: str,
        agent_id: str,
        session_id: str,
        turn_id: str,
        trace_uri: str,
    ) -> dict:
        """Idempotently make one finalized trace available to skill sedimentation."""
        candidate_id = f"ctx://{account_id}/skills/candidates/{turn_id}"
        with self._connection_transaction() as conn:
            self._bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                self.sql_dialect.ensure_skill_candidate(
                    cur,
                    (candidate_id, account_id, agent_id),
                )
                self.sql_dialect.ensure_skill_candidate_evidence(
                    cur,
                    (account_id, candidate_id, trace_uri, session_id),
                )
                self.sql_dialect.touch_skill_work_account(cur, account_id)
        return {"ok": True, "candidate_id": candidate_id}

    def claim_skill_candidates(
        self,
        *,
        account_id: str,
        worker_id: str,
        limit: int,
        lease_seconds: int,
    ) -> list[dict]:
        """Lease finalized turns for skill assessment without double work."""
        if not worker_id or len(worker_id) > 128:
            raise ValueError("valid worker_id is required")
        if min(limit, lease_seconds) < 1:
            raise ValueError("limit and lease_seconds must be positive")
        d = self.sql_dialect
        if d.name == "mysql":
            now_sql, lease_ahead = d.now_sql(), d.interval_seconds_ahead()
            has_staged = d.json_has_key("c.assessment", "staged_publication")
            with self._connection_transaction() as conn:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT c.candidate_id FROM skill_candidates c "
                        f"JOIN skill_candidate_evidence e ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        f"JOIN trace_sessions t ON t.account_id = e.account_id AND t.uri = e.evidence_uri "
                        f"WHERE c.account_id = %s AND t.status = 'finalized' AND c.next_attempt_at <= {now_sql} "
                        f"  AND (c.state = 'pending' OR (c.state = 'processing' AND c.lease_until <= {now_sql} "
                        f"       AND c.capability_key IS NULL AND NOT {has_staged})) "
                        f"ORDER BY t.ended_at, c.candidate_id LIMIT %s FOR UPDATE OF c SKIP LOCKED",
                        (account_id, limit),
                    )
                    candidate_ids = list(dict.fromkeys(row[0] for row in cur.fetchall()))
                    rows = []
                    if candidate_ids:
                        in_sql, in_params = d.in_clause("candidate_id", candidate_ids)
                        cur.execute(
                            f"UPDATE skill_candidates SET state = 'processing', attempts = attempts + 1, "
                            f"lease_owner = %s, lease_until = {lease_ahead}, error = NULL, updated_at = {now_sql} "
                            f"WHERE account_id = %s AND {in_sql}",
                            (worker_id, lease_seconds, account_id, *in_params),
                        )
                        c_in_sql, c_in_params = d.in_clause("c.candidate_id", candidate_ids)
                        cur.execute(
                            f"SELECT t.turn_id, t.uri, t.account_id, t.owner_space, t.agent_id, t.session_id, "
                            f"       t.metadata, c.attempts, c.assessment "
                            f"FROM skill_candidates c "
                            f"JOIN skill_candidate_evidence e ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                            f"JOIN trace_sessions t ON t.account_id = e.account_id AND t.uri = e.evidence_uri "
                            f"WHERE c.account_id = %s AND {c_in_sql} ORDER BY t.ended_at, c.candidate_id",
                            (account_id, *c_in_params),
                        )
                        rows = cur.fetchall()
            return [
                {
                    "turn_id": row[0], "uri": row[1], "account_id": row[2],
                    "owner_space": row[3], "agent_id": row[4], "session_id": row[5],
                    "metadata": m if isinstance(m := decode_json_value(row[6], {}), dict) else {},
                    "skill_attempts": int(row[7]),
                    "assessment": a if isinstance(a := decode_json_value(row[8], {}), dict) else {},
                }
                for row in rows
            ]
        with self._connection_transaction() as conn:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    WITH candidates AS (
                        SELECT c.candidate_id
                        FROM skill_candidates c
                        JOIN skill_candidate_evidence e
                          ON e.account_id = c.account_id
                         AND e.candidate_id = c.candidate_id
                        JOIN trace_sessions t
                          ON t.account_id = e.account_id
                         AND t.uri = e.evidence_uri
                        WHERE c.account_id = %s AND t.status = 'finalized'
                          AND c.next_attempt_at <= NOW()
                          AND (
                              c.state = 'pending'
                              OR (
                                  c.state = 'processing' AND c.lease_until <= NOW()
                                  AND c.capability_key IS NULL
                                  AND NOT (COALESCE(c.assessment, '{}'::jsonb)
                                           ? 'staged_publication')
                              )
                          )
                        ORDER BY t.ended_at, c.candidate_id
                        FOR UPDATE SKIP LOCKED
                        LIMIT %s
                    )
                    UPDATE skill_candidates AS c
                    SET state = 'processing',
                        attempts = attempts + 1,
                        lease_owner = %s,
                        lease_until = NOW() + (%s * INTERVAL '1 second'),
                        error = NULL,
                        updated_at = NOW()
                    FROM candidates, skill_candidate_evidence e, trace_sessions t
                    WHERE c.candidate_id = candidates.candidate_id
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND t.account_id = e.account_id
                      AND t.uri = e.evidence_uri
                    RETURNING t.turn_id, t.uri, t.account_id,
                              t.owner_space, t.agent_id, t.session_id,
                              t.metadata, c.attempts, c.assessment
                    """,
                    (account_id, limit, worker_id, lease_seconds),
                )
                rows = cur.fetchall()
        return [
            {
                "turn_id": row[0],
                "uri": row[1],
                "account_id": row[2],
                "owner_space": row[3],
                "agent_id": row[4],
                "session_id": row[5],
                "metadata": row[6] if isinstance(row[6], dict) else {},
                "skill_attempts": int(row[7]),
                "assessment": row[8] if isinstance(row[8], dict) else {},
            }
            for row in rows
        ]

    def dreaming_trace_is_visible(self, evidence_uri, ctx):
        conn = self._get_connection()
        try:
            self.bind_context(conn, ctx)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT owner_space, agent_id FROM trace_sessions "
                    "WHERE account_id=%s AND uri=%s AND status='finalized'",
                    (ctx.account_id, evidence_uri),
                )
                row = cur.fetchone()
                return bool(row and row[1] == ctx.agent_id
                            and (not ctx.user_id or row[0] == ctx.user_space_name()))
        finally:
            conn.rollback()
            self._return_connection(conn)

    def read_skill_trace_event_page(
        self,
        *,
        account_id: str,
        evidence_uri: str,
        after_ordinal: int,
        limit: int,
    ) -> dict:
        """Read one bounded, ordered page from a candidate's finalized trace."""
        with before_persistent_write():
            if after_ordinal < 0 or limit < 1:
                raise ValueError("after_ordinal must be non-negative and limit must be positive")
        from core.tenant_scope import current_tenant_scope

        d = self.sql_dialect
        backfilled = False
        with self._borrowed_connection() as conn, sql_transaction_outcome(conn, commit_if=lambda: backfilled):
            self._bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                scope = current_tenant_scope()
                if not d.capabilities.supports_rls and scope is not None and scope.scope_mode == "strict":
                    owner_filter, owner_params = d.in_clause("owner_space", scope.owner_spaces)
                    cur.execute(f"SELECT 1 FROM trace_sessions WHERE account_id = %s AND uri = %s "
                                f"AND status = 'finalized' AND {owner_filter}",
                                (account_id, evidence_uri, *owner_params))
                    if cur.fetchone() is None:
                        return {"events": [], "next_ordinal": after_ordinal, "done": True}
                cur.execute(
                    """
                    SELECT 1
                    FROM trace_session_events
                    WHERE account_id = %s AND evidence_uri = %s
                    LIMIT 1
                    """,
                    (account_id, evidence_uri),
                )
                if cur.fetchone() is None:
                    cur.execute(
                        """
                        SELECT content, owner_space, agent_id, session_id,
                               stop_event_index,
                               COALESCE(prev_stop_event_index, 0),
                               event_count
                        FROM trace_sessions t
                        WHERE t.account_id = %s AND t.uri = %s
                          AND t.status = 'finalized'
                        FOR UPDATE
                        """,
                        (account_id, evidence_uri),
                    )
                    content_row = cur.fetchone()
                    cur.execute(
                        """
                        SELECT 1
                        FROM trace_session_events
                        WHERE account_id = %s AND evidence_uri = %s
                        LIMIT 1
                        """,
                        (account_id, evidence_uri),
                    )
                    if content_row is not None and cur.fetchone() is None:
                        decoded_content = decode_json_value(content_row[0], [])
                        events_list = decoded_content if isinstance(decoded_content, list) else []
                        last_item = events_list[-1] if events_list and isinstance(events_list[-1], dict) else {}
                        projected_count = _insert_trace_session_events(
                            cur,
                            account_id=account_id,
                            evidence_uri=evidence_uri,
                            owner_space=content_row[1],
                            agent_id=content_row[2],
                            session_id=content_row[3],
                            after_event_index=int(content_row[5]),
                            stop_event_index=int(content_row[4]),
                            write_batch_id=last_item.get("write_batch_id", ""),
                            dialect=d,
                        )
                        if projected_count != int(content_row[6]):
                            if d.capabilities.supports_native_arrays:
                                cur.execute(
                                    """
                                    DELETE FROM trace_session_events
                                    WHERE account_id = %s AND evidence_uri = %s
                                    """,
                                    (account_id, evidence_uri),
                                )
                                cur.execute(
                                    """
                                    INSERT INTO trace_session_events
                                        (account_id, evidence_uri, ordinal, event)
                                    SELECT %s, %s, item.ordinality, item.event
                                    FROM jsonb_array_elements(%s::jsonb)
                                        WITH ORDINALITY AS item(event, ordinality)
                                    """,
                                    (
                                        account_id,
                                        evidence_uri,
                                        self._json(events_list),
                                    ),
                                )
                                backfilled = cur.rowcount > 0
                            else:
                                d.replace_trace_session_events(
                                    cur, account_id, evidence_uri, events_list
                                )
                                backfilled = bool(events_list)
                        else:
                            backfilled = projected_count > 0
                cur.execute(
                    """
                    SELECT event, ordinal
                    FROM trace_session_events
                    WHERE account_id = %s AND evidence_uri = %s
                      AND ordinal > %s
                      AND EXISTS (SELECT 1 FROM trace_sessions parent
                                  WHERE parent.account_id = trace_session_events.account_id
                                    AND parent.uri = trace_session_events.evidence_uri
                                    AND parent.status = 'finalized')
                    ORDER BY ordinal
                    LIMIT %s
                    """,
                    (account_id, evidence_uri, after_ordinal, limit + 1),
                )
                rows = cur.fetchall()
        visible = rows[:limit]
        events = []
        for row in visible:
            decoded_ev = decode_json_value(row[0], {})
            events.append(
                {
                    "ordinal": int(row[1]),
                    "event": decoded_ev if isinstance(decoded_ev, dict) else {},
                }
            )
        return {
            "events": events,
            "next_ordinal": events[-1]["ordinal"] if events else after_ordinal,
            "done": len(rows) <= limit,
        }

    def save_skill_compaction_checkpoint(
        self,
        *,
        account_id: str,
        uri: str,
        worker_id: str,
        checkpoint: dict,
        lease_seconds: int,
    ) -> bool:
        """Persist a bounded sanitized compaction cursor under the active lease."""
        d = self.sql_dialect
        if d.name == "mysql":
            with self._connection_transaction() as conn:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    matched = self._lock_mysql_candidates_by_evidence(
                        cur, account_id=account_id, uris=[uri], worker_id=worker_id
                    )
                    if not matched:
                        return False
                    cur.execute(
                        f"UPDATE skill_candidates SET assessment = {d.json_set_path('assessment', 'compaction')}, "
                        f"lease_until = {d.interval_seconds_ahead()}, updated_at = NOW(6) "
                        "WHERE account_id = %s AND candidate_id = %s",
                        (json.dumps(checkpoint), lease_seconds, account_id, matched[0]),
                    )
            return True
        with self._connection_transaction() as conn:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE skill_candidates AS c
                    SET assessment = jsonb_set(COALESCE(c.assessment, '{}'::jsonb),
                                               '{compaction}', %s::jsonb, true),
                        lease_until = NOW() + (%s * INTERVAL '1 second'),
                        updated_at = NOW()
                    FROM skill_candidate_evidence e
                    WHERE c.account_id = %s AND c.lease_owner = %s
                      AND c.state = 'processing'
                      AND c.lease_until > NOW()
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND e.evidence_uri = %s
                    """,
                    (json.dumps(checkpoint), lease_seconds, account_id, worker_id, uri),
                )
                updated = cur.rowcount == 1
        return updated

    def renew_skill_leases(
        self,
        *,
        account_id: str,
        uris: list[str],
        worker_id: str,
        lease_seconds: int,
    ) -> int:
        """Extend leases owned by one worker immediately before slow external work."""
        if not uris:
            return 0
        if not worker_id or len(worker_id) > 128 or lease_seconds < 1:
            raise ValueError("valid worker_id and positive lease_seconds are required")
        d = self.sql_dialect
        if d.name == "mysql":
            with self._connection_transaction() as conn:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    matched_ids = self._lock_mysql_candidates_by_evidence(
                        cur, account_id=account_id, uris=uris, worker_id=worker_id
                    )
                    if matched_ids:
                        cid_sql, cid_params = d.in_clause("candidate_id", matched_ids)
                        cur.execute(
                            f"UPDATE skill_candidates SET lease_until = {d.interval_seconds_ahead()}, "
                            f"updated_at = NOW(6) WHERE account_id = %s AND {cid_sql}",
                            (lease_seconds, account_id, *cid_params),
                        )
            return len(matched_ids)
        with self._connection_transaction() as conn:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE skill_candidates AS c
                    SET lease_until = NOW() + (%s * INTERVAL '1 second'),
                        updated_at = NOW()
                    FROM skill_candidate_evidence e
                    WHERE c.account_id = %s
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND e.evidence_uri = ANY(%s)
                      AND c.state = 'processing' AND c.lease_owner = %s
                      AND c.lease_until > NOW()
                    """,
                    (lease_seconds, account_id, uris, worker_id),
                )
                changed = cur.rowcount
        return int(changed)

    def mark_skill_assessed(
        self,
        *,
        account_id: str,
        uri: str,
        worker_id: str,
        capability_key: str,
        assessment: dict,
    ) -> bool:
        return self._finish_skill_processing(
            account_id=account_id,
            uri=uri,
            worker_id=worker_id,
            state="assessed",
            capability_key=capability_key,
            assessment=assessment,
        )

    def reject_skill_candidate(
        self,
        *,
        account_id: str,
        uri: str,
        worker_id: str,
        state: str,
        error: str,
    ) -> bool:
        """Reject only a turn still owned by the caller's active lease."""
        if state not in {"skipped", "held"}:
            raise ValueError("rejected candidate state must be skipped or held")
        d = self.sql_dialect
        now_sql = d.now_sql()
        sql = self._update_candidates_by_evidence_sql(
            f"state = %s, error = %s, lease_owner = NULL, lease_until = NULL, updated_at = {now_sql}",
            f"e.evidence_uri = %s AND c.state = 'processing' AND c.lease_owner = %s AND c.lease_until > {now_sql}",
        )
        with self._connection_transaction() as conn:
            self._bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(sql, (state, error[:2000], account_id, uri, worker_id))
                changed = cur.rowcount == 1
        return changed

    def mark_skill_terminal(
        self,
        *,
        account_id: str,
        uris: list[str],
        worker_id: str,
        state: str,
        skill_uri: str | None = None,
        error: str | None = None,
    ) -> int:
        """Terminalize only evidence still owned by ``worker_id``."""
        if state not in {"consumed", "held", "skipped"}:
            raise ValueError("invalid terminal skill state")
        if not uris:
            return 0
        d = self.sql_dialect
        if d.name == "mysql":
            with self._connection_transaction() as conn:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    in_sql, in_params = d.in_clause("e.evidence_uri", uris)
                    cur.execute(
                        f"SELECT c.candidate_id, c.assessment, e.evidence_uri, e.session_id "
                        f"FROM skill_candidates AS c "
                        f"JOIN skill_candidate_evidence e "
                        f"  ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        f"WHERE c.account_id = %s AND {in_sql} AND c.state = 'processing' "
                        f"  AND c.lease_owner = %s AND c.lease_until > NOW(6) FOR UPDATE OF c",
                        (account_id, *in_params, worker_id),
                    )
                    locked_rows = list(cur.fetchall())
                    matched_ids = list(dict.fromkeys(row[0] for row in locked_rows))
                    if matched_ids:
                        if state == "consumed":
                            d.insert_skill_example_evidence_rows(
                                cur,
                                skill_uri,
                                account_id,
                                [(row[1], row[2], row[3]) for row in locked_rows],
                            )
                        cid_sql, cid_params = d.in_clause("candidate_id", matched_ids)
                        cur.execute(
                            f"UPDATE skill_candidates SET state = %s, skill_uri = %s, error = %s, "
                            f"consumed_at = CASE WHEN %s = 'consumed' THEN NOW(6) ELSE NULL END, "
                            f"lease_owner = NULL, lease_until = NULL, updated_at = NOW(6) "
                            f"WHERE account_id = %s AND {cid_sql}",
                            (state, skill_uri, (error or "")[:2000] or None, state, account_id, *cid_params),
                        )
            return len(matched_ids)
        with self._connection_transaction() as conn:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                if state == "consumed":
                    self.sql_dialect.insert_skill_example_evidence(
                        cur,
                        (skill_uri, account_id, uris, worker_id),
                    )
                cur.execute(
                    """
                    UPDATE skill_candidates AS c
                    SET state = %s, skill_uri = %s, error = %s,
                        consumed_at = CASE WHEN %s = 'consumed' THEN NOW() ELSE NULL END,
                        lease_owner = NULL, lease_until = NULL,
                        updated_at = NOW()
                    FROM skill_candidate_evidence e
                    WHERE c.account_id = %s
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND e.evidence_uri = ANY(%s)
                      AND c.state = 'processing'
                      AND c.lease_owner = %s
                      AND c.lease_until > NOW()
                    """,
                    (
                        state,
                        skill_uri,
                        (error or "")[:2000] or None,
                        state,
                        account_id,
                        uris,
                        worker_id,
                    ),
                )
                changed = cur.rowcount
        return int(changed)

    def claim_skill_evidence(
        self,
        *,
        account_id: str,
        agent_id: str,
        capability_key: str,
        worker_id: str,
        min_evidence_turns: int,
        min_distinct_sessions: int,
        max_evidence_turns: int,
        lease_seconds: int,
    ) -> list[dict]:
        """Atomically lease an eligible capability batch to one compiler.

        A transaction-scoped advisory lock serializes contenders for the same
        tenant, agent, and capability. Selection favours one turn per session
        before taking additional turns, preserving evidence diversity under
        the configured bound. Expired compilation leases are reclaimable.
        """
        if not worker_id or len(worker_id) > 128:
            raise ValueError("valid worker_id is required")
        if not capability_key:
            raise ValueError("capability_key is required")
        if min_evidence_turns < 1 or min_distinct_sessions < 1:
            raise ValueError("evidence thresholds must be positive")
        if max_evidence_turns < max(min_evidence_turns, min_distinct_sessions):
            raise ValueError("max_evidence_turns must cover both evidence thresholds")
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")

        lock_digest = hashlib.sha256("\0".join((account_id, agent_id)).encode()).digest()
        lock_key = int.from_bytes(lock_digest[:8], "big", signed=True)
        d = self.sql_dialect
        if d.name == "mysql":
            has_staged_plain = d.json_has_key("assessment", "staged_publication")
            has_staged_c = d.json_has_key("c.assessment", "staged_publication")
            has_source_c = d.json_has_key("c.assessment", "source_events")
            elig_expr = d.json_extract_text("c.assessment", "eligibility_state")
            pending_support = d.bool_or_sql(f"COALESCE({elig_expr}, 'eligible') = 'pending_support'")
            claiming = False
            rows = []
            with self._borrowed_connection() as conn, sql_transaction_outcome(conn, commit_if=lambda: claiming):
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    if not d.try_xact_lock(cur, lock_key):
                        return []
                    cur.execute("SELECT NOW(6)")
                    tx_now = (cur.fetchone() or (datetime.now(UTC).replace(tzinfo=None),))[0]
                    cur.execute(
                        f"SELECT capability_key FROM skill_candidates "
                        f"WHERE account_id = %s AND agent_id = %s AND capability_key IS NOT NULL "
                        f"  AND state IN ('assessed', 'processing') AND {has_staged_plain} "
                        f"ORDER BY updated_at, capability_key LIMIT 1",
                        (account_id, agent_id),
                    )
                    staged_row = cur.fetchone()
                    if staged_row is not None and str(staged_row[0]) != capability_key:
                        return []
                    cur.execute(
                        "SELECT EXISTS (SELECT 1 FROM skill_candidates "
                        "WHERE account_id = %s AND agent_id = %s AND capability_key IS NOT NULL "
                        "  AND state = 'processing' AND lease_until > %s)",
                        (account_id, agent_id, tx_now),
                    )
                    if bool((cur.fetchone() or (False,))[0]):
                        return []
                    eligible = (
                        "c.account_id = %s AND c.agent_id = %s AND c.capability_key = %s "
                        "AND c.next_attempt_at <= %s "
                        "AND (c.state = 'assessed' OR (c.state = 'processing' AND c.lease_until <= %s))"
                    )
                    cur.execute(
                        f"SELECT COUNT(*), COUNT(DISTINCT e.session_id), {pending_support} "
                        f"FROM skill_candidates c JOIN skill_candidate_evidence e "
                        f"  ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        f"WHERE {eligible}",
                        (account_id, agent_id, capability_key, tx_now, tx_now),
                    )
                    count, session_count, has_pending_support = cur.fetchone() or (0, 0, False)
                    required_evidence = max(
                        min_evidence_turns, 2 if has_pending_support else min_evidence_turns
                    )
                    if int(count) < required_evidence or int(session_count) < min_distinct_sessions:
                        cur.execute(
                            f"SELECT EXISTS (SELECT 1 FROM skill_candidates "
                            f"WHERE account_id = %s AND agent_id = %s AND capability_key = %s "
                            f"  AND state = 'processing' AND lease_until <= %s AND {has_staged_plain})",
                            (account_id, agent_id, capability_key, tx_now),
                        )
                        if not bool((cur.fetchone() or (False,))[0]):
                            return []
                    cur.execute(
                        f"WITH ranked AS ("
                        f"  SELECT c.candidate_id, e.evidence_uri, e.session_id, t.ended_at, "
                        f"         {has_staged_c} AS is_staged, "
                        f"         ROW_NUMBER() OVER (PARTITION BY e.session_id ORDER BY t.ended_at, e.evidence_uri) AS session_rank "
                        f"  FROM skill_candidates c "
                        f"  JOIN skill_candidate_evidence e ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        f"  JOIN trace_sessions t ON t.account_id = e.account_id AND t.uri = e.evidence_uri "
                        f"  WHERE {eligible}"
                        f") SELECT candidate_id FROM ranked "
                        f"ORDER BY is_staged DESC, CASE WHEN session_rank = 1 THEN 0 ELSE 1 END, ended_at, evidence_uri LIMIT %s",
                        (account_id, agent_id, capability_key, tx_now, tx_now, max_evidence_turns),
                    )
                    candidate_ids = list(dict.fromkeys(row[0] for row in cur.fetchall()))
                    if candidate_ids:
                        in_sql, in_params = d.in_clause("candidate_id", candidate_ids)
                        cur.execute(
                            f"SELECT candidate_id FROM skill_candidates "
                            f"WHERE account_id = %s AND {in_sql} AND agent_id = %s AND capability_key = %s "
                            f"  AND next_attempt_at <= %s "
                            f"  AND (state = 'assessed' OR (state = 'processing' AND lease_until <= %s)) "
                            f"FOR UPDATE",
                            (account_id, *in_params, agent_id, capability_key, tx_now, tx_now),
                        )
                        locked_ids = [r[0] for r in cur.fetchall()]
                        if len(locked_ids) == len(candidate_ids):
                            claiming = True
                            l_sql, l_params = d.in_clause("candidate_id", locked_ids)
                            cur.execute(
                                f"UPDATE skill_candidates SET state = 'processing', "
                                f"compile_attempts = compile_attempts + 1, lease_owner = %s, "
                                f"lease_until = {d.interval_seconds_ahead()}, "
                                f"error = NULL, updated_at = NOW(6) WHERE account_id = %s AND {l_sql}",
                                (worker_id, lease_seconds, account_id, *l_params),
                            )
                            c_sql, c_params = d.in_clause("c.candidate_id", locked_ids)
                            cur.execute(
                                f"SELECT t.uri, e.session_id, "
                                f"       CASE WHEN {has_source_c} THEN NULL ELSE t.content END AS legacy_content, "
                                f"       c.assessment, c.compile_attempts "
                                f"FROM skill_candidates c "
                                f"JOIN skill_candidate_evidence e ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                                f"JOIN trace_sessions t ON t.account_id = e.account_id AND t.uri = e.evidence_uri "
                                f"WHERE c.account_id = %s AND {c_sql} ORDER BY t.ended_at, e.evidence_uri",
                                (account_id, *c_params),
                            )
                            rows = cur.fetchall()
            out = []
            for row in rows:
                assessment = a if isinstance(a := decode_json_value(row[3], {}), dict) else {}
                legacy = lc if isinstance(lc := decode_json_value(row[2], []), list) else []
                out.append(
                    {
                        "uri": row[0],
                        "session_id": row[1],
                        "content": assessment.get("source_events", []) if "source_events" in assessment else legacy,
                        "assessment": assessment,
                        "staged_publication": assessment.get("staged_publication"),
                        "skill_compile_attempts": int(row[4]),
                    }
                )
            return out
        claiming = False
        with self._borrowed_connection() as conn, sql_transaction_outcome(conn, commit_if=lambda: claiming):
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_try_advisory_xact_lock(%s)",
                    (lock_key,),
                )
                if not bool((cur.fetchone() or (False,))[0]):
                    return []
                cur.execute(
                    """
                    SELECT capability_key
                    FROM skill_candidates
                    WHERE account_id = %s AND agent_id = %s
                      AND capability_key IS NOT NULL
                      AND state IN ('assessed', 'processing')
                      AND COALESCE(assessment, '{}'::jsonb)
                          ? 'staged_publication'
                    ORDER BY updated_at, capability_key
                    LIMIT 1
                    """,
                    (account_id, agent_id),
                )
                staged_row = cur.fetchone()
                if staged_row is not None and str(staged_row[0]) != capability_key:
                    return []
                # The advisory lock only serializes claim transactions.  A
                # compilation lease outlives that transaction, so refuse to
                # form a second cohort while another worker still owns one
                # for the same tenant/agent catalog. Semantic deduplication is
                # a scan-then-write operation, so different capability labels
                # must not compile concurrently into duplicate skills.
                cur.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM skill_candidates
                        WHERE account_id = %s AND agent_id = %s
                          AND capability_key IS NOT NULL
                          AND state = 'processing'
                          AND lease_until > NOW()
                    )
                    """,
                    (account_id, agent_id),
                )
                if bool((cur.fetchone() or (False,))[0]):
                    return []
                eligible = """
                    c.account_id = %s AND c.agent_id = %s
                    AND c.capability_key = %s
                    AND c.next_attempt_at <= NOW()
                    AND (
                        c.state = 'assessed'
                        OR (c.state = 'processing' AND c.lease_until <= NOW())
                    )
                """
                cur.execute(
                    f"""
                    SELECT COUNT(*), COUNT(DISTINCT e.session_id),
                           BOOL_OR(
                               COALESCE(c.assessment->>'eligibility_state', 'eligible')
                                   = 'pending_support'
                           ) AS has_pending_support
                    FROM skill_candidates c
                    JOIN skill_candidate_evidence e
                      ON e.account_id = c.account_id
                     AND e.candidate_id = c.candidate_id
                    WHERE {eligible}
                    """,
                    (account_id, agent_id, capability_key),
                )
                count, session_count, has_pending_support = cur.fetchone() or (0, 0, False)
                required_evidence = max(
                    min_evidence_turns,
                    2 if has_pending_support else min_evidence_turns,
                )
                if int(count) < required_evidence or int(session_count) < min_distinct_sessions:
                    cur.execute(
                        """
                        SELECT EXISTS (
                            SELECT 1 FROM skill_candidates
                            WHERE account_id = %s AND agent_id = %s
                              AND capability_key = %s
                              AND state = 'processing' AND lease_until <= NOW()
                              AND COALESCE(assessment, '{}'::jsonb) ? 'staged_publication'
                        )
                        """,
                        (account_id, agent_id, capability_key),
                    )
                    if not bool((cur.fetchone() or (False,))[0]):
                        return []
                claiming = True
                cur.execute(
                    f"""
                    WITH ranked AS (
                        SELECT c.candidate_id, e.evidence_uri, e.session_id, t.ended_at,
                               COALESCE(c.assessment, '{{}}'::jsonb)
                                   ? 'staged_publication' AS is_staged,
                               ROW_NUMBER() OVER (
                                   PARTITION BY e.session_id ORDER BY t.ended_at, e.evidence_uri
                               ) AS session_rank
                        FROM skill_candidates c
                        JOIN skill_candidate_evidence e
                          ON e.account_id = c.account_id
                         AND e.candidate_id = c.candidate_id
                        JOIN trace_sessions t
                          ON t.account_id = e.account_id
                         AND t.uri = e.evidence_uri
                        WHERE {eligible}
                    ), selected AS (
                        SELECT candidate_id
                        FROM ranked
                        ORDER BY is_staged DESC,
                                 CASE WHEN session_rank = 1 THEN 0 ELSE 1 END,
                                 ended_at, evidence_uri
                        LIMIT %s
                    )
                    UPDATE skill_candidates AS c
                    SET state = 'processing',
                        compile_attempts = compile_attempts + 1,
                        lease_owner = %s,
                        lease_until = NOW() + (%s * INTERVAL '1 second'),
                        error = NULL,
                        updated_at = NOW()
                    FROM selected, skill_candidate_evidence e, trace_sessions t
                    WHERE c.account_id = %s
                      AND c.candidate_id = selected.candidate_id
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND t.account_id = e.account_id
                      AND t.uri = e.evidence_uri
                    RETURNING t.uri, e.session_id,
                              CASE
                                  WHEN COALESCE(c.assessment, '{{}}'::jsonb)
                                       ? 'source_events'
                                  THEN NULL
                                  ELSE t.content
                              END AS legacy_content,
                              c.assessment, c.compile_attempts
                    """,
                    (
                        account_id,
                        agent_id,
                        capability_key,
                        max_evidence_turns,
                        worker_id,
                        lease_seconds,
                        account_id,
                    ),
                )
                rows = cur.fetchall()
        return [
            {
                "uri": row[0],
                "session_id": row[1],
                "content": (
                    row[3].get("source_events", [])
                    if isinstance(row[3], dict) and "source_events" in row[3]
                    else (row[2] if isinstance(row[2], list) else [])
                ),
                "assessment": row[3] if isinstance(row[3], dict) else {},
                "staged_publication": (
                    row[3].get("staged_publication") if isinstance(row[3], dict) else None
                ),
                "skill_compile_attempts": int(row[4]),
            }
            for row in rows
        ]

    def retry_skill_evidence(
        self,
        *,
        account_id: str,
        uris: list[str],
        worker_id: str,
        max_attempts: int,
        backoff_base_seconds: int,
        backoff_cap_seconds: int,
        error: str,
    ) -> str:
        """Release an owned batch with separately bounded staged-write recovery."""
        if not uris:
            return "assessed"
        if min(max_attempts, backoff_base_seconds, backoff_cap_seconds) < 1:
            raise ValueError("retry limits must be positive")
        d = self.sql_dialect
        if d.name == "mysql":
            with self._connection_transaction() as conn:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    in_sql, in_params = d.in_clause("e.evidence_uri", uris)
                    cur.execute(
                        f"SELECT c.candidate_id, c.compile_attempts, c.assessment "
                        f"FROM skill_candidates AS c "
                        f"JOIN skill_candidate_evidence e ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        f"WHERE c.account_id = %s AND {in_sql} AND c.state = 'processing' "
                        f"  AND c.lease_owner = %s AND c.lease_until > NOW(6) FOR UPDATE OF c",
                        (account_id, *in_params, worker_id),
                    )
                    by_id = {row[0]: (int(row[1]), decode_json_value(row[2], {})) for row in cur.fetchall()}
                    compile_attempts = max((v[0] for v in by_id.values()), default=0)
                    assessments = [v[1] if isinstance(v[1], dict) else {} for v in by_id.values()]
                    prev_rec = max(
                        (int(a["staged_recovery_attempts"]) for a in assessments if a.get("staged_recovery_attempts") is not None),
                        default=0,
                    )
                    staged = any("staged_publication" in a for a in assessments)
                    recovery_attempts = prev_rec + 1
                    effective_attempts = recovery_attempts if staged else compile_attempts
                    terminal = effective_attempts >= max_attempts
                    state = "held" if terminal else ("processing" if staged else "assessed")
                    delay = min(backoff_cap_seconds, backoff_base_seconds * (2 ** max(0, effective_attempts - 1)))
                    if by_id:
                        cid_sql, cid_params = d.in_clause("candidate_id", list(by_id))
                        ahead = d.interval_seconds_ahead()
                        set_rec = d.json_set_path("assessment", "staged_recovery_attempts")
                        cur.execute(
                            f"UPDATE skill_candidates SET state = %s, "
                            f"assessment = CASE WHEN %s THEN {set_rec} ELSE assessment END, "
                            f"next_attempt_at = {ahead}, lease_owner = NULL, "
                            f"lease_until = CASE WHEN %s AND %s <> 'held' THEN {ahead} ELSE NULL END, "
                            f"error = %s, updated_at = NOW(6) WHERE account_id = %s AND {cid_sql}",
                            (state, staged, json.dumps(recovery_attempts), delay, staged, state, delay, error[:2000], account_id, *cid_params),
                        )
            return state
        with self._connection_transaction() as conn:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COALESCE(MAX(c.compile_attempts), 0),
                           COALESCE(MAX(
                               (COALESCE(c.assessment, '{}'::jsonb)
                                   ->>'staged_recovery_attempts')::int
                           ), 0),
                           BOOL_OR(
                               COALESCE(c.assessment, '{}'::jsonb)
                                   ? 'staged_publication'
                           )
                    FROM skill_candidates c
                    JOIN skill_candidate_evidence e
                      ON e.account_id = c.account_id
                     AND e.candidate_id = c.candidate_id
                    WHERE c.account_id = %s AND e.evidence_uri = ANY(%s)
                      AND c.state = 'processing' AND c.lease_owner = %s
                      AND c.lease_until > NOW()
                    """,
                    (account_id, uris, worker_id),
                )
                row = cur.fetchone() or (0, 0, False)
                compile_attempts = int(row[0])
                recovery_attempts = int(row[1]) + 1
                staged = bool(row[2])
                effective_attempts = recovery_attempts if staged else compile_attempts
                terminal = effective_attempts >= max_attempts
                state = "held" if terminal else ("processing" if staged else "assessed")
                delay = min(
                    backoff_cap_seconds,
                    backoff_base_seconds * (2 ** max(0, effective_attempts - 1)),
                )
                cur.execute(
                    """
                    UPDATE skill_candidates AS c
                    SET state = %s,
                        assessment = CASE WHEN %s THEN
                            jsonb_set(
                                COALESCE(assessment, '{}'::jsonb),
                                '{staged_recovery_attempts}', %s::jsonb, true
                            )
                            ELSE assessment
                        END,
                        next_attempt_at = NOW() + (%s * INTERVAL '1 second'),
                        lease_owner = NULL,
                        lease_until = CASE
                            WHEN %s AND %s <> 'held'
                            THEN NOW() + (%s * INTERVAL '1 second') ELSE NULL
                        END,
                        error = %s, updated_at = NOW()
                    FROM skill_candidate_evidence e
                    WHERE c.account_id = %s
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND e.evidence_uri = ANY(%s)
                      AND c.state = 'processing' AND c.lease_owner = %s
                      AND c.lease_until > NOW()
                    """,
                    (
                        state,
                        staged,
                        str(recovery_attempts),
                        delay,
                        staged,
                        state,
                        delay,
                        error[:2000],
                        account_id,
                        uris,
                        worker_id,
                    ),
                )
        return state

    def release_cancelled_skill_evidence(
        self,
        *,
        account_id: str,
        uris: list[str],
        worker_id: str,
    ) -> int:
        """Release a cancelled compile claim without consuming a retry attempt."""
        if not uris:
            return 0
        d = self.sql_dialect
        if d.name == "mysql":
            with self._connection_transaction() as conn:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    matched_ids = self._lock_mysql_candidates_by_evidence(
                        cur, account_id=account_id, uris=uris, worker_id=worker_id
                    )
                    if matched_ids:
                        cid_sql, cid_params = d.in_clause("candidate_id", matched_ids)
                        cur.execute(
                            f"UPDATE skill_candidates SET state = 'assessed', "
                            f"compile_attempts = GREATEST(compile_attempts - 1, 0), "
                            f"next_attempt_at = NOW(6), lease_owner = NULL, lease_until = NULL, "
                            f"error = NULL, updated_at = NOW(6) WHERE account_id = %s AND {cid_sql}",
                            (account_id, *cid_params),
                        )
            return len(matched_ids)
        with self._connection_transaction() as conn:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE skill_candidates AS c
                    SET state = 'assessed',
                        compile_attempts = GREATEST(compile_attempts - 1, 0),
                        next_attempt_at = NOW(),
                        lease_owner = NULL, lease_until = NULL,
                        error = NULL, updated_at = NOW()
                    FROM skill_candidate_evidence e
                    WHERE c.account_id = %s
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND e.evidence_uri = ANY(%s)
                      AND c.state = 'processing' AND c.lease_owner = %s
                      AND c.lease_until > NOW()
                    """,
                    (account_id, uris, worker_id),
                )
                changed = cur.rowcount
        return int(changed)

    def retry_skill_candidate(
        self,
        *,
        account_id: str,
        uri: str,
        worker_id: str,
        attempts: int,
        max_attempts: int,
        backoff_base_seconds: int,
        backoff_cap_seconds: int,
        error: str,
    ) -> str:
        """Release a candidate with separately bounded staged-write recovery."""
        if min(max_attempts, backoff_base_seconds, backoff_cap_seconds) < 1:
            raise ValueError("retry limits must be positive")
        d = self.sql_dialect
        if d.name == "mysql":
            with self._connection_transaction() as conn:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT c.candidate_id, c.assessment FROM skill_candidates AS c "
                        "JOIN skill_candidate_evidence e ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        "WHERE c.account_id = %s AND e.evidence_uri = %s AND c.state = 'processing' "
                        "  AND c.lease_owner = %s AND c.lease_until > NOW(6) FOR UPDATE OF c",
                        (account_id, uri, worker_id),
                    )
                    row = cur.fetchone()
                    assess = a if row is not None and isinstance(a := decode_json_value(row[1], {}), dict) else {}
                    recovery_attempts = int(assess.get("staged_recovery_attempts") or 0) + 1
                    staged = "staged_publication" in assess
                    effective_attempts = recovery_attempts if staged else attempts
                    terminal = effective_attempts >= max_attempts
                    state = "held" if terminal else ("processing" if staged else "pending")
                    delay = min(backoff_cap_seconds, backoff_base_seconds * (2 ** max(0, effective_attempts - 1)))
                    if row is not None:
                        ahead = d.interval_seconds_ahead()
                        set_rec = d.json_set_path("assessment", "staged_recovery_attempts")
                        cur.execute(
                            f"UPDATE skill_candidates SET state = %s, "
                            f"assessment = CASE WHEN %s THEN {set_rec} ELSE assessment END, "
                            f"next_attempt_at = {ahead}, lease_owner = NULL, "
                            f"lease_until = CASE WHEN %s AND %s <> 'held' THEN {ahead} ELSE NULL END, "
                            f"error = %s, updated_at = NOW(6) WHERE account_id = %s AND candidate_id = %s",
                            (state, staged, json.dumps(recovery_attempts), delay, staged, state, delay, error[:2000], account_id, row[0]),
                        )
            return state
        with self._connection_transaction() as conn:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COALESCE(
                               (c.assessment->>'staged_recovery_attempts')::int, 0
                           ),
                           COALESCE(c.assessment, '{}'::jsonb) ? 'staged_publication'
                    FROM skill_candidates c
                    JOIN skill_candidate_evidence e
                      ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id
                    WHERE c.account_id = %s AND e.evidence_uri = %s
                      AND c.state = 'processing' AND c.lease_owner = %s
                      AND c.lease_until > NOW()
                    """,
                    (account_id, uri, worker_id),
                )
                row = cur.fetchone() or (0, False)
                recovery_attempts = int(row[0]) + 1
                staged = bool(row[1])
                effective_attempts = recovery_attempts if staged else attempts
                terminal = effective_attempts >= max_attempts
                state = "held" if terminal else ("processing" if staged else "pending")
                delay = min(
                    backoff_cap_seconds,
                    backoff_base_seconds * (2 ** max(0, effective_attempts - 1)),
                )
                cur.execute(
                    """
                    UPDATE skill_candidates AS c
                    SET state = %s,
                        assessment = CASE WHEN %s THEN
                            jsonb_set(
                                COALESCE(assessment, '{}'::jsonb),
                                '{staged_recovery_attempts}', %s::jsonb, true
                            )
                            ELSE assessment
                        END,
                        next_attempt_at = NOW() + (%s * INTERVAL '1 second'),
                        lease_owner = NULL,
                        lease_until = CASE
                            WHEN %s AND %s <> 'held'
                            THEN NOW() + (%s * INTERVAL '1 second') ELSE NULL
                        END,
                        error = %s, updated_at = NOW()
                    FROM skill_candidate_evidence e
                    WHERE c.account_id = %s
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND e.evidence_uri = %s
                      AND c.state = 'processing' AND c.lease_owner = %s
                      AND c.lease_until > NOW()
                    """,
                    (
                        state,
                        staged,
                        str(recovery_attempts),
                        delay,
                        staged,
                        state,
                        delay,
                        error[:2000],
                        account_id,
                        uri,
                        worker_id,
                    ),
                )
        return state

    def reset_stale_skill_publication(
        self,
        *,
        account_id: str,
        uris: list[str],
        worker_id: str,
        requeue_candidate: bool,
        error: str,
        max_attempts: int,
        backoff_base_seconds: int,
        backoff_cap_seconds: int,
    ) -> str:
        """Bound stale rebases and discard only the obsolete staged payload."""
        if not uris:
            return "lost"
        if min(max_attempts, backoff_base_seconds, backoff_cap_seconds) < 1:
            raise ValueError("retry limits must be positive")
        d = self.sql_dialect
        if d.name == "mysql":
            with self._connection_transaction() as conn:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    in_sql, in_params = d.in_clause("e.evidence_uri", uris)
                    cur.execute(
                        f"SELECT c.candidate_id, c.attempts, c.compile_attempts "
                        f"FROM skill_candidates AS c "
                        f"JOIN skill_candidate_evidence e ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        f"WHERE c.account_id = %s AND {in_sql} AND c.state = 'processing' "
                        f"  AND c.lease_owner = %s AND c.lease_until > NOW(6) FOR UPDATE OF c",
                        (account_id, *in_params, worker_id),
                    )
                    by_id = {row[0]: (int(row[1]), int(row[2])) for row in cur.fetchall()}
                    attempts = max((v[0] if requeue_candidate else v[1] for v in by_id.values()), default=0)
                    terminal = attempts >= max_attempts
                    state = "held" if terminal else ("pending" if requeue_candidate else "assessed")
                    delay = min(backoff_cap_seconds, backoff_base_seconds * (2 ** max(0, attempts - 1)))
                    if by_id:
                        cid_sql, cid_params = d.in_clause("candidate_id", list(by_id))
                        rm_staged = d.json_remove_key("assessment", "staged_publication")
                        cur.execute(
                            f"UPDATE skill_candidates SET state = %s, "
                            f"capability_key = CASE WHEN %s THEN NULL ELSE capability_key END, "
                            f"assessment = {rm_staged}, next_attempt_at = {d.interval_seconds_ahead()}, "
                            f"lease_owner = NULL, lease_until = NULL, error = %s, updated_at = NOW(6) "
                            f"WHERE account_id = %s AND {cid_sql}",
                            (state, requeue_candidate, delay, error[:2000], account_id, *cid_params),
                        )
            return state if len(by_id) == len(uris) else "lost"
        with self._connection_transaction() as conn:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COALESCE(MAX(
                        CASE WHEN %s THEN c.attempts ELSE c.compile_attempts END
                    ), 0)
                    FROM skill_candidates c
                    JOIN skill_candidate_evidence e
                      ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id
                    WHERE c.account_id = %s AND e.evidence_uri = ANY(%s)
                      AND c.state = 'processing' AND c.lease_owner = %s
                      AND c.lease_until > NOW()
                    """,
                    (requeue_candidate, account_id, uris, worker_id),
                )
                attempts = int((cur.fetchone() or (0,))[0])
                terminal = attempts >= max_attempts
                state = "held" if terminal else ("pending" if requeue_candidate else "assessed")
                delay = min(
                    backoff_cap_seconds,
                    backoff_base_seconds * (2 ** max(0, attempts - 1)),
                )
                cur.execute(
                    """
                    UPDATE skill_candidates AS c
                    SET state = %s,
                        capability_key = CASE WHEN %s THEN NULL ELSE capability_key END,
                        assessment = COALESCE(assessment, '{}'::jsonb) - 'staged_publication',
                        next_attempt_at = NOW() + (%s * INTERVAL '1 second'),
                        lease_owner = NULL, lease_until = NULL,
                        error = %s, updated_at = NOW()
                    FROM skill_candidate_evidence e
                    WHERE c.account_id = %s
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND e.evidence_uri = ANY(%s)
                      AND c.state = 'processing' AND c.lease_owner = %s
                      AND c.lease_until > NOW()
                    """,
                    (
                        state,
                        requeue_candidate,
                        delay,
                        error[:2000],
                        account_id,
                        uris,
                        worker_id,
                    ),
                )
                changed = cur.rowcount
        return state if changed == len(uris) else "lost"

    def release_cancelled_skill_candidate(
        self,
        *,
        account_id: str,
        uri: str,
        worker_id: str,
    ) -> bool:
        """Release a cancelled assessment claim without consuming a retry attempt."""
        if self.sql_dialect.name == "mysql":
            with self._connection_transaction() as conn:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT c.candidate_id, c.assessment FROM skill_candidates AS c "
                        "JOIN skill_candidate_evidence e ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        "WHERE c.account_id = %s AND e.evidence_uri = %s AND c.state = 'processing' "
                        "  AND c.lease_owner = %s AND c.lease_until > NOW(6) FOR UPDATE OF c",
                        (account_id, uri, worker_id),
                    )
                    row = cur.fetchone()
                    if row is None:
                        return False
                    assess = a if isinstance(a := decode_json_value(row[1], {}), dict) else {}
                    has_staged = "staged_publication" in assess
                    cur.execute(
                        "UPDATE skill_candidates SET state = %s, attempts = GREATEST(attempts - 1, 0), "
                        "next_attempt_at = NOW(6), lease_owner = NULL, "
                        "lease_until = CASE WHEN %s THEN NOW(6) ELSE NULL END, "
                        "error = NULL, updated_at = NOW(6) WHERE account_id = %s AND candidate_id = %s",
                        ("processing" if has_staged else "pending", has_staged, account_id, row[0]),
                    )
            return True
        with self._connection_transaction() as conn:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE skill_candidates AS c
                    SET state = CASE
                            WHEN COALESCE(c.assessment, '{}'::jsonb) ? 'staged_publication'
                            THEN 'processing' ELSE 'pending'
                        END,
                        attempts = GREATEST(attempts - 1, 0),
                        next_attempt_at = NOW(),
                        lease_owner = NULL,
                        lease_until = CASE
                            WHEN COALESCE(c.assessment, '{}'::jsonb) ? 'staged_publication'
                            THEN NOW() ELSE NULL
                        END,
                        error = NULL, updated_at = NOW()
                    FROM skill_candidate_evidence e
                    WHERE c.account_id = %s
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND e.evidence_uri = %s
                      AND c.state = 'processing' AND c.lease_owner = %s
                      AND c.lease_until > NOW()
                    """,
                    (account_id, uri, worker_id),
                )
                changed = cur.rowcount == 1
        return changed

    def list_ready_skill_capabilities(
        self,
        *,
        account_id: str,
        min_evidence_turns: int,
        min_distinct_sessions: int,
        limit: int,
    ) -> list[dict]:
        """Return assessed capability cohorts ready for compilation.

        This read path is the durable recovery source when a process exits
        after assessment but before compilation is claimed.
        """
        if min_evidence_turns < 1 or min_distinct_sessions < 1:
            raise ValueError("evidence thresholds must be positive")
        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        d = self.sql_dialect
        if d.name == "mysql":
            has_staged = d.json_has_key("c.assessment", "staged_publication")
            any_staged = d.bool_or_sql(has_staged)
            elig_expr = d.json_extract_text("c.assessment", "eligibility_state")
            any_pending = d.bool_or_sql(f"COALESCE({elig_expr}, 'eligible') = 'pending_support'")
            conn = self._get_connection()
            try:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT c.agent_id, c.capability_key, COUNT(*) AS evidence_count, "
                        f"       COUNT(DISTINCT e.session_id) AS distinct_session_count "
                        f"FROM skill_candidates c JOIN skill_candidate_evidence e "
                        f"  ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        f"WHERE c.account_id = %s AND c.capability_key IS NOT NULL AND c.next_attempt_at <= NOW(6) "
                        f"  AND (c.state = 'assessed' OR (c.state = 'processing' AND c.lease_until <= NOW(6) AND {has_staged})) "
                        f"GROUP BY c.agent_id, c.capability_key "
                        f"HAVING {any_staged} OR (COUNT(*) >= %s AND COUNT(DISTINCT e.session_id) >= %s "
                        f"       AND (COUNT(*) >= 2 OR NOT {any_pending})) "
                        f"ORDER BY {any_staged} DESC, MIN(c.created_at), c.agent_id, c.capability_key LIMIT %s",
                        (account_id, min_evidence_turns, min_distinct_sessions, limit),
                    )
                    rows = cur.fetchall()
                conn.rollback()
            except Exception:
                conn.rollback()
                raise
            finally:
                self._return_connection(conn)
            return [
                {"agent_id": r[0], "capability_key": r[1], "evidence_count": int(r[2]), "distinct_session_count": int(r[3])}
                for r in rows
            ]
        conn = self._get_connection()
        try:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT c.agent_id, c.capability_key,
                           COUNT(*) AS evidence_count,
                           COUNT(DISTINCT e.session_id) AS distinct_session_count
                    FROM skill_candidates c
                    JOIN skill_candidate_evidence e
                      ON e.account_id = c.account_id
                     AND e.candidate_id = c.candidate_id
                    WHERE c.account_id = %s
                      AND c.capability_key IS NOT NULL
                      AND c.next_attempt_at <= NOW()
                      AND (
                          c.state = 'assessed'
                          OR (
                              c.state = 'processing' AND c.lease_until <= NOW()
                              AND COALESCE(c.assessment, '{}'::jsonb)
                                  ? 'staged_publication'
                          )
                      )
                    GROUP BY c.agent_id, c.capability_key
                    HAVING BOOL_OR(
                               COALESCE(c.assessment, '{}'::jsonb)
                                   ? 'staged_publication'
                           )
                        OR (
                            COUNT(*) >= %s
                            AND COUNT(DISTINCT e.session_id) >= %s
                            AND (
                                COUNT(*) >= 2
                                OR NOT BOOL_OR(
                                    COALESCE(
                                        c.assessment->>'eligibility_state', 'eligible'
                                    ) = 'pending_support'
                                )
                            )
                        )
                    ORDER BY BOOL_OR(
                                 COALESCE(c.assessment, '{}'::jsonb)
                                     ? 'staged_publication'
                             ) DESC,
                             MIN(c.created_at), c.agent_id, c.capability_key
                    LIMIT %s
                    """,
                    (
                        account_id,
                        min_evidence_turns,
                        min_distinct_sessions,
                        limit,
                    ),
                )
                rows = cur.fetchall()
            conn.rollback()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)
        return [
            {
                "agent_id": row[0],
                "capability_key": row[1],
                "evidence_count": int(row[2]),
                "distinct_session_count": int(row[3]),
            }
            for row in rows
        ]

    def count_skill_distinct_sessions(
        self,
        *,
        account_id: str,
        skill_uri: str,
        evidence_uris: list[str],
        worker_id: str,
    ) -> int:
        """Count historical and currently leased evidence sessions exactly once."""
        if not skill_uri or not evidence_uris:
            raise ValueError("skill_uri and evidence_uris are required")
        if not worker_id or len(worker_id) > 128:
            raise ValueError("valid worker_id is required")
        d = self.sql_dialect
        if d.name == "mysql":
            in_sql, in_params = d.in_clause("e.evidence_uri", evidence_uris)
            conn = self._get_connection()
            try:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT COUNT(DISTINCT e.session_id) FROM skill_candidates c "
                        f"JOIN skill_candidate_evidence e ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        f"WHERE c.account_id = %s AND ((c.state = 'consumed' AND c.skill_uri = %s) "
                        f"  OR ({in_sql} AND c.state = 'processing' AND c.lease_owner = %s AND c.lease_until > NOW(6)))",
                        (account_id, skill_uri, *in_params, worker_id),
                    )
                    count = int((cur.fetchone() or (0,))[0])
                conn.rollback()
            except Exception:
                conn.rollback()
                raise
            finally:
                self._return_connection(conn)
            return count
        conn = self._get_connection()
        try:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COUNT(DISTINCT e.session_id)
                    FROM skill_candidates c
                    JOIN skill_candidate_evidence e
                      ON e.account_id = c.account_id
                     AND e.candidate_id = c.candidate_id
                    WHERE c.account_id = %s
                      AND (
                          (c.state = 'consumed' AND c.skill_uri = %s)
                          OR (
                              e.evidence_uri = ANY(%s)
                              AND c.state = 'processing'
                              AND c.lease_owner = %s
                              AND c.lease_until > NOW()
                          )
                      )
                    """,
                    (account_id, skill_uri, evidence_uris, worker_id),
                )
                count = int((cur.fetchone() or (0,))[0])
            conn.rollback()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)
        return count

    def count_skill_example_distinct_sessions(
        self,
        *,
        account_id: str,
        skill_uri: str,
        examples: list[dict[str, object]],
        worker_id: str,
    ) -> dict[str, int]:
        """Count historical and currently leased sessions for each exact example."""
        if not skill_uri or not examples:
            raise ValueError("skill_uri and examples are required")
        if not worker_id or len(worker_id) > 128:
            raise ValueError("valid worker_id is required")
        normalized = []
        for item in examples:
            example_id = item.get("example_id") if isinstance(item, dict) else None
            example_hash = item.get("example_hash") if isinstance(item, dict) else None
            evidence_uris = item.get("evidence_uris") if isinstance(item, dict) else None
            if (
                example_id not in {"primary", "branch-1", "branch-2"}
                or not isinstance(example_hash, str)
                or len(example_hash) != 64
                or any(char not in "0123456789abcdef" for char in example_hash)
                or not isinstance(evidence_uris, list)
                or any(not isinstance(uri, str) or not uri for uri in evidence_uris)
                or len(set(evidence_uris)) != len(evidence_uris)
            ):
                raise ValueError("invalid worked example evidence key")
            normalized.append((example_id, example_hash, evidence_uris))
        d = self.sql_dialect
        if d.name == "mysql":
            conn = self._get_connection()
            try:
                self._bind_tenant(conn, account_id)
                counts = {}
                with conn.cursor() as cur:
                    cur.execute("SELECT NOW(6)")
                    tx_now = (cur.fetchone() or (datetime.now(UTC).replace(tzinfo=None),))[0]
                    for example_id, example_hash, evidence_uris in normalized:
                        in_sql, in_params = d.in_clause("evidence.evidence_uri", evidence_uris)
                        cur.execute(
                            f"SELECT COUNT(DISTINCT sessions.session_id) FROM ("
                            f"  SELECT mapped.session_id FROM skill_example_evidence AS mapped "
                            f"  WHERE mapped.account_id = %s AND mapped.skill_uri = %s "
                            f"    AND mapped.example_id = %s AND mapped.example_hash = %s "
                            f"  UNION ALL "
                            f"  SELECT evidence.session_id FROM skill_candidates AS candidate "
                            f"  JOIN skill_candidate_evidence AS evidence "
                            f"    ON evidence.account_id = candidate.account_id AND evidence.candidate_id = candidate.candidate_id "
                            f"  WHERE candidate.account_id = %s AND {in_sql} "
                            f"    AND candidate.state = 'processing' AND candidate.lease_owner = %s "
                            f"    AND candidate.lease_until > %s"
                            f") AS sessions",
                            (account_id, skill_uri, example_id, example_hash, account_id, *in_params, worker_id, tx_now),
                        )
                        counts[f"{example_id}:{example_hash}"] = int((cur.fetchone() or (0,))[0])
                conn.rollback()
            except Exception:
                conn.rollback()
                raise
            finally:
                self._return_connection(conn)
            return counts
        conn = self._get_connection()
        try:
            self.bind_tenant(conn, account_id)
            counts = {}
            with conn.cursor() as cur:
                for example_id, example_hash, evidence_uris in normalized:
                    cur.execute(
                        """
                        SELECT COUNT(DISTINCT sessions.session_id)
                        FROM (
                            SELECT mapped.session_id
                            FROM skill_example_evidence AS mapped
                            WHERE mapped.account_id = %s
                              AND mapped.skill_uri = %s
                              AND mapped.example_id = %s
                              AND mapped.example_hash = %s
                            UNION ALL
                            SELECT evidence.session_id
                            FROM skill_candidates AS candidate
                            JOIN skill_candidate_evidence AS evidence
                              ON evidence.account_id = candidate.account_id
                             AND evidence.candidate_id = candidate.candidate_id
                            WHERE candidate.account_id = %s
                              AND evidence.evidence_uri = ANY(%s)
                              AND candidate.state = 'processing'
                              AND candidate.lease_owner = %s
                              AND candidate.lease_until > NOW()
                        ) AS sessions
                        """,
                        (
                            account_id,
                            skill_uri,
                            example_id,
                            example_hash,
                            account_id,
                            evidence_uris,
                            worker_id,
                        ),
                    )
                    key = f"{example_id}:{example_hash}"
                    counts[key] = int((cur.fetchone() or (0,))[0])
            conn.rollback()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)
        return counts

    def stage_skill_publication(
        self,
        *,
        account_id: str,
        uris: list[str],
        worker_id: str,
        publication: dict,
    ) -> int:
        """Durably stage a publication on evidence owned by the compiler."""
        if not uris:
            return 0
        if not worker_id or len(worker_id) > 128:
            raise ValueError("valid worker_id is required")
        publication = validate_skill_publication(publication)
        capability_key = publication.get("capability_key")
        d = self.sql_dialect
        if d.name == "mysql":
            with self._connection_transaction() as conn:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    matched_ids = self._lock_mysql_candidates_by_evidence(
                        cur, account_id=account_id, uris=uris, worker_id=worker_id
                    )
                    if matched_ids:
                        cid_sql, cid_params = d.in_clause("candidate_id", matched_ids)
                        cur.execute(
                            f"UPDATE skill_candidates SET capability_key = COALESCE(capability_key, %s), "
                            f"assessment = {d.json_set_path('assessment', 'staged_publication')}, "
                            f"updated_at = NOW(6) WHERE account_id = %s AND {cid_sql}",
                            (capability_key, self._json(publication), account_id, *cid_params),
                        )
            return len(matched_ids)
        with self._connection_transaction() as conn:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE skill_candidates AS c
                    SET capability_key = COALESCE(c.capability_key, %s),
                        assessment = jsonb_set(COALESCE(assessment, '{}'::jsonb),
                                               '{staged_publication}', %s::jsonb, true),
                        updated_at = NOW()
                    FROM skill_candidate_evidence e
                    WHERE c.account_id = %s
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND e.evidence_uri = ANY(%s)
                      AND c.state = 'processing'
                      AND c.lease_owner = %s
                      AND c.lease_until > NOW()
                    """,
                    (capability_key, _json_value(publication), account_id, uris, worker_id),
                )
                changed = cur.rowcount
        return int(changed)

    def release_unstaged_skill_evidence(
        self, *, account_id: str, uris: list[str], worker_id: str
    ) -> int:
        """Return evidence accidentally co-claimed with a staged recovery batch."""
        if not uris:
            return 0
        d = self.sql_dialect
        if d.name == "mysql":
            with self._connection_transaction() as conn:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    in_sql, in_params = d.in_clause("e.evidence_uri", uris)
                    cur.execute(
                        f"SELECT DISTINCT c.candidate_id FROM skill_candidates AS c "
                        f"JOIN skill_candidate_evidence e ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        f"WHERE c.account_id = %s AND {in_sql} AND c.state = 'processing' "
                        f"  AND c.lease_owner = %s FOR UPDATE OF c",
                        (account_id, *in_params, worker_id),
                    )
                    matched_ids = [row[0] for row in cur.fetchall()]
                    if matched_ids:
                        cid_sql, cid_params = d.in_clause("candidate_id", matched_ids)
                        cur.execute(
                            f"UPDATE skill_candidates SET state = 'assessed', "
                            f"compile_attempts = GREATEST(compile_attempts - 1, 0), "
                            f"lease_owner = NULL, lease_until = NULL, updated_at = NOW(6) "
                            f"WHERE account_id = %s AND {cid_sql}",
                            (account_id, *cid_params),
                        )
            return len(matched_ids)
        with self._connection_transaction() as conn:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE skill_candidates AS c
                    SET state = 'assessed',
                        compile_attempts = GREATEST(compile_attempts - 1, 0),
                        lease_owner = NULL, lease_until = NULL,
                        updated_at = NOW()
                    FROM skill_candidate_evidence e
                    WHERE c.account_id = %s
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND e.evidence_uri = ANY(%s)
                      AND c.state = 'processing' AND c.lease_owner = %s
                    """,
                    (account_id, uris, worker_id),
                )
                changed = cur.rowcount
        return int(changed)

    def list_skill_candidates(
        self,
        *,
        account_id: str,
        agent_id: str,
        state: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Expose safe candidate summaries without trace content or identifiers."""
        state_map = {None: ("assessed", "held"), "accumulating": ("assessed",), "held": ("held",)}
        if state not in state_map:
            raise ValueError("state must be accumulating or held")
        if limit < 1 or limit > 500:
            raise ValueError("limit must be between 1 and 500")
        d = self.sql_dialect
        if d.name == "mysql":
            in_sql, in_params = d.in_clause("c.state", list(state_map[state]))
            summary_expr = d.json_extract_text("c.assessment", "summary")
            reason_expr = d.json_extract_text("c.assessment", "reason")
            conn = self._get_connection()
            try:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT c.capability_key, c.state, COUNT(*) AS evidence_count, "
                        f"       COUNT(DISTINCT e.session_id) AS session_count, "
                        f"       MAX({summary_expr}) AS summary, "
                        f"       MAX(COALESCE(c.error, {reason_expr})) AS reason "
                        f"FROM skill_candidates c JOIN skill_candidate_evidence e "
                        f"  ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        f"WHERE c.account_id = %s AND c.agent_id = %s AND {in_sql} "
                        f"GROUP BY c.capability_key, c.state ORDER BY MAX(c.updated_at) DESC LIMIT %s",
                        (account_id, agent_id, *in_params, limit),
                    )
                    rows = cur.fetchall()
                conn.rollback()
            except Exception:
                conn.rollback()
                raise
            finally:
                self._return_connection(conn)
            return [
                {
                    "capability_key": r[0] or "unclassified",
                    "state": "accumulating" if r[1] == "assessed" else r[1],
                    "evidence_count": int(r[2]),
                    "distinct_session_count": int(r[3]),
                    "summary": r[4] or "",
                    "reason": r[5] or "",
                }
                for r in rows
            ]
        conn = self._get_connection()
        try:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT c.capability_key, c.state,
                           COUNT(*) AS evidence_count,
                           COUNT(DISTINCT e.session_id) AS session_count,
                           MAX(c.assessment->>'summary') AS summary,
                           MAX(COALESCE(c.error, c.assessment->>'reason')) AS reason
                    FROM skill_candidates c
                    JOIN skill_candidate_evidence e
                      ON e.account_id = c.account_id
                     AND e.candidate_id = c.candidate_id
                    WHERE c.account_id = %s AND c.agent_id = %s
                      AND c.state = ANY(%s)
                    GROUP BY c.capability_key, c.state
                    ORDER BY MAX(c.updated_at) DESC
                    LIMIT %s
                    """,
                    (account_id, agent_id, list(state_map[state]), limit),
                )
                rows = cur.fetchall()
            conn.rollback()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)
        return [
            {
                "capability_key": row[0] or "unclassified",
                "state": "accumulating" if row[1] == "assessed" else row[1],
                "evidence_count": int(row[2]),
                "distinct_session_count": int(row[3]),
                "summary": row[4] or "",
                "reason": row[5] or "",
            }
            for row in rows
        ]

    def list_pending_skill_accounts(
        self,
        *,
        account_ids: list[str] | None = None,
        limit: int = 1000,
        excluded_account_ids: tuple[str, ...] = (),
    ) -> list[str]:
        """Filter an authorized account set to tenants with actionable work.

        The caller supplies account IDs already visible through the control
        plane. Each probe binds RLS independently and rolls the transaction
        back before the connection is reused, avoiding any tenant-wide bypass.
        """
        with before_persistent_write():
            if limit < 1 or limit > 10000:
                raise ValueError("limit must be between 1 and 10000")
            excluded = set(excluded_account_ids)
            unique_accounts = (
                None if account_ids is None
                else list(dict.fromkeys(str(item) for item in account_ids if item and str(item) not in excluded))
            )
        if unique_accounts == []:
            return []
        d = self.sql_dialect
        now_sql = "NOW(6)" if d.name == "mysql" else "NOW()"
        pending: list[str] = []
        with self._borrowed_connection() as conn:
            with sql_transaction_outcome(conn, write=False):
                with conn.cursor() as cur:
                    if unique_accounts is None and not excluded:
                        cur.execute(
                            "SELECT account_id FROM skill_work_accounts ORDER BY updated_at ASC LIMIT %s",
                            (limit,),
                        )
                    else:
                        account_filter, params = (
                            d.not_in_clause("account_id", sorted(excluded)) if unique_accounts is None
                            else d.in_clause("account_id", unique_accounts)
                        )
                        cur.execute(
                            f"SELECT account_id FROM skill_work_accounts WHERE {account_filter} "
                            "ORDER BY updated_at ASC, account_id LIMIT %s",
                            (*params, limit),
                        )
                    unique_accounts = [str(row[0]) for row in cur.fetchall()]
            for account_id in unique_accounts:
                owned = False
                with sql_transaction_outcome(conn, commit_if=lambda: owned):
                    self._bind_tenant(conn, account_id)
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT account_id FROM skill_work_accounts "
                            "WHERE account_id = %s FOR UPDATE",
                            (account_id,),
                        )
                        if cur.fetchone() is None:
                            continue
                        owned = True
                        cur.execute(
                            f"""
                            SELECT
                                EXISTS (
                                    SELECT 1 FROM skill_candidates
                                    WHERE account_id = %s
                                      AND next_attempt_at <= {now_sql}
                                      AND (
                                          state IN ('pending', 'assessed')
                                          OR (
                                              state = 'processing'
                                              AND lease_until <= {now_sql}
                                          )
                                      )
                                ),
                                EXISTS (
                                    SELECT 1 FROM skill_candidates
                                    WHERE account_id = %s
                                      AND state IN ('pending', 'assessed', 'processing')
                                )
                            """,
                            (account_id, account_id),
                        )
                        has_work, has_nonterminal = cur.fetchone() or (False, False)
                        if bool(has_work):
                            pending.append(account_id)
                        if bool(has_nonterminal):
                            cur.execute(
                                f"UPDATE skill_work_accounts SET updated_at = {now_sql} WHERE account_id = %s",
                                (account_id,),
                            )
                        else:
                            cur.execute(
                                "DELETE FROM skill_work_accounts WHERE account_id = %s",
                                (account_id,),
                            )
        return pending

    def count_skill_work_accounts(self, *, account_ids=None, excluded_account_ids=()) -> int:
        """Return the durable scheduler backlog for the selected tenants."""
        query = "SELECT COUNT(*) FROM skill_work_accounts"
        params = ()
        if account_ids is not None:
            clause, params = self.sql_dialect.in_clause(
                "account_id", [account for account in account_ids if account not in excluded_account_ids],
            )
            query += f" WHERE {clause}"
        elif excluded_account_ids:
            clause, params = self.sql_dialect.not_in_clause("account_id", excluded_account_ids)
            query += f" WHERE {clause}"
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
                count = int((cur.fetchone() or (0,))[0])
            conn.rollback()
        except Exception:
            conn.rollback()
            raise
        finally:
            self._return_connection(conn)
        return count

    def _finish_skill_processing(
        self,
        *,
        account_id: str,
        uri: str,
        worker_id: str,
        state: str,
        capability_key: str | None = None,
        assessment: dict | None = None,
    ) -> bool:
        if self.sql_dialect.name == "mysql":
            with self._connection_transaction() as conn:
                self._bind_tenant(conn, account_id)
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT c.candidate_id, c.assessment FROM skill_candidates AS c "
                        "JOIN skill_candidate_evidence e ON e.account_id = c.account_id AND e.candidate_id = c.candidate_id "
                        "WHERE c.account_id = %s AND e.evidence_uri = %s "
                        "  AND c.state = 'processing' AND c.lease_owner = %s AND c.lease_until > NOW(6) FOR UPDATE OF c",
                        (account_id, uri, worker_id),
                    )
                    row = cur.fetchone()
                    if row is None:
                        return False
                    existing = decode_json_value(row[1], {})
                    merged = dict(existing) if isinstance(existing, dict) else {}
                    merged.update({k: v for k, v in (assessment or {}).items() if k != "staged_publication"})
                    cur.execute(
                        "UPDATE skill_candidates SET state = %s, capability_key = %s, assessment = %s, "
                        "lease_owner = NULL, lease_until = NULL, updated_at = NOW(6) "
                        "WHERE account_id = %s AND candidate_id = %s",
                        (state, capability_key, self._json(merged), account_id, row[0]),
                    )
            return True
        with self._connection_transaction() as conn:
            self.bind_tenant(conn, account_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE skill_candidates AS c
                    SET state = %s, capability_key = %s,
                        assessment = COALESCE(assessment, '{}'::jsonb)
                                     || (%s::jsonb - 'staged_publication'),
                        lease_owner = NULL,
                        lease_until = NULL, updated_at = NOW()
                    FROM skill_candidate_evidence e
                    WHERE c.account_id = %s
                      AND e.account_id = c.account_id
                      AND e.candidate_id = c.candidate_id
                      AND e.evidence_uri = %s
                      AND c.state = 'processing' AND c.lease_owner = %s
                      AND c.lease_until > NOW()
                    """,
                    (
                        state,
                        capability_key,
                        _json_value(assessment or {}),
                        account_id,
                        uri,
                        worker_id,
                    ),
                )
                changed = cur.rowcount == 1
        return changed

    def _fetch_turn_events(
        self,
        cur,
        account_id: str,
        owner_space: str,
        agent_id: str,
        session_id: str,
        previous_stop_index: int,
        stop_event_index: int,
        write_batch_id: str = "",
    ) -> tuple[list[dict], int, datetime | None, datetime | None]:
        batch_expr = self.sql_dialect.json_extract_text("content", "write_batch_id")
        cur.execute(
            f"""
            SELECT COUNT(*), MIN(event_time), MAX(event_time)
            FROM trace_events
            WHERE account_id = %s AND session_id = %s
              AND owner_space = %s AND agent_id = %s
              AND event_index > %s AND event_index <= %s
              AND COALESCE({batch_expr}, '') = %s
            """,
            (
                account_id,
                session_id,
                owner_space,
                agent_id,
                previous_stop_index,
                stop_event_index,
                write_batch_id,
            ),
        )
        aggregate = cur.fetchone() or (0, None, None)
        total_event_count = int(aggregate[0] or 0)
        first_row = None
        suffix_limit = self._max_turn_events
        if total_event_count > self._max_turn_events and self._max_turn_events > 1:
            cur.execute(
                f"""
                SELECT event_index, hook_type, event_time, content, abstract
                FROM trace_events
                WHERE account_id = %s AND session_id = %s
                  AND owner_space = %s AND agent_id = %s
                  AND event_index > %s AND event_index <= %s
                  AND COALESCE({batch_expr}, '') = %s
                ORDER BY event_index
                LIMIT 1
                """,
                (
                    account_id,
                    session_id,
                    owner_space,
                    agent_id,
                    previous_stop_index,
                    stop_event_index,
                    write_batch_id,
                ),
            )
            first_row = cur.fetchone()
            suffix_limit -= 1
        cur.execute(
            f"""
            SELECT event_index, hook_type, event_time, content, abstract
            FROM trace_events
            WHERE account_id = %s AND session_id = %s
              AND owner_space = %s AND agent_id = %s
              AND event_index > %s AND event_index <= %s
              AND COALESCE({batch_expr}, '') = %s
            ORDER BY event_index DESC
            LIMIT %s
            """,
            (
                account_id,
                session_id,
                owner_space,
                agent_id,
                previous_stop_index,
                stop_event_index,
                write_batch_id,
                suffix_limit,
            ),
        )
        rows = list(cur.fetchall())
        rows.reverse()
        if first_row is not None and (not rows or first_row[0] != rows[0][0]):
            rows.insert(0, first_row)
        events = []
        for index, hook_type, event_time, content, abstract in rows:
            decoded_content = decode_json_value(content, {})
            events.append(
                {
                    "event_index": int(index),
                    "hook_type": hook_type,
                    "event_time": event_time,
                    "content": decoded_content if isinstance(decoded_content, dict) else {},
                    "abstract": abstract or "",
                }
            )
        return events, total_event_count, aggregate[1], aggregate[2]

    @staticmethod
    def _session_abstract(events: list[dict]) -> str:
        first_user = next(
            (
                event["abstract"]
                for event in events
                if event["content"].get("event_type") == "user_message"
            ),
            "",
        )
        last_assistant = next(
            (
                event["abstract"]
                for event in reversed(events)
                if event["content"].get("event_type") == "assistant_message"
                or (
                    event["content"].get("event_type") == "turn_end"
                    and event["content"].get("assistant_message") is not None
                )
            ),
            "",
        )
        if first_user and last_assistant:
            return f"{first_user} → {last_assistant}"[:500]
        return (first_user or last_assistant)[:500]

    @staticmethod
    def _session_metadata(events: list[dict], total_event_count: int) -> dict:
        hook_counts: dict[str, int] = {}
        tools: set[str] = set()
        tool_call_count = 0
        for event in events:
            hook_type = event["hook_type"]
            hook_counts[hook_type] = hook_counts.get(hook_type, 0) + 1
            content = event["content"]
            if content.get("event_type") in {
                "tool_start",
                "tool_success",
                "tool_failure",
            }:
                tool_call_count += 1
                tool_name = content.get("tool_name")
                if isinstance(tool_name, str) and tool_name:
                    tools.add(tool_name)
        return {
            "event_count": total_event_count,
            "stored_event_count": len(events),
            "truncated": total_event_count > len(events),
            "stored_tool_event_count": tool_call_count,
            "stored_tools_used": sorted(tools),
            "stored_hook_event_counts": hook_counts,
        }
