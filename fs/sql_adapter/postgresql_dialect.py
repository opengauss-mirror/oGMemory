# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""PostgreSQL SQL-storage dialect."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

from fs.sql_adapter.column_upgrade import column_upgrade_sql
from fs.sql_adapter.dialect import POSTGRESQL, DialectCapabilities, SQLDialect, SchemaTarget, ToolResultArtifactInsert, supports_namespace_probe
from fs.sql_adapter.outbox_receipt import PROJECTION_RECEIPT_SQL

_CONTROL_PLANE_LOCK_KEY = 0x4F474D454D435041
_PG_INTERVAL_UNITS = frozenset({
    "microsecond", "microseconds", "millisecond", "milliseconds",
    "second", "seconds", "minute", "minutes", "hour", "hours",
    "day", "days", "week", "weeks", "month", "months", "year", "years",
})


_SAFE_PG_SQL_STR_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")


def _pg_sql_str(value: str) -> str:
    text = str(value)
    if _SAFE_PG_SQL_STR_RE.fullmatch(text):
        return f"'{text}'"
    # Hex-encoded UTF-8 avoids driver '%' interpolation and standard_conforming_strings sensitivity.
    return f"convert_from(decode('{text.encode('utf-8').hex()}', 'hex'), 'UTF8')"


def _pg_interval_literal(amount: int, unit: str) -> str:
    if isinstance(amount, bool):
        raise ValueError(f"Invalid SQL interval amount: {amount!r}")
    norm_unit = str(unit).strip().casefold()
    if norm_unit not in _PG_INTERVAL_UNITS:
        raise ValueError(f"Unsupported SQL interval unit: {unit!r}")
    return f"INTERVAL '{int(amount)} {norm_unit}'"


def _escape_like_prefix(prefix: str) -> str:
    return prefix.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


class PostgreSQLDialect(SQLDialect):
    migration_admin_query = "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
    name = POSTGRESQL
    driver_name = "psycopg2"
    capabilities = DialectCapabilities()

    # ------------------------------------------------------------------
    # Connection, schema, tenant, timeout, and locking lifecycle
    # ------------------------------------------------------------------

    def upgrade_vector_table(self, cursor: Any, table: str, uri_columns: tuple[str, ...]) -> None:
        # Projection URIs include suffixes such as /content.md beyond the node limit.
        cursor.execute(column_upgrade_sql(
            {(table, column): None for column in uri_columns}, {(table, "tenant_isolation")}
        ))

    def _prepare_control_plane_ddl(self, ddl: str) -> str:
        return ddl

    def apply_control_plane_schema(self, conn: Any, schema_sql: str) -> None:
        ddl = schema_sql.split("-- BEGIN CONTROL PLANE", 1)[1].split("-- END CONTROL PLANE", 1)[0]
        from fs.sql_adapter.schema import schema_initialization_cursor

        with schema_initialization_cursor(conn, self, lock_key=_CONTROL_PLANE_LOCK_KEY) as cur:
            ddl = self._prepare_control_plane_ddl(ddl)
            self.apply_schema(cur, ddl)
        conn.commit()

    def schema_target(
        self, conn: Any, raw: Any, *, in_transaction: bool
    ) -> SchemaTarget | None:
        query = self.namespace_query() if supports_namespace_probe(self.driver) else None
        planned_column = f", ({query})" if query else ""
        savepoint = "schema_lookup_" + uuid4().hex if in_transaction else None
        with conn.cursor() as cur:
            if savepoint:
                cur.execute(f"SAVEPOINT {savepoint}")
            try:
                cur.execute(
                    "SELECT pg_catalog.inet_server_addr()::pg_catalog.text, pg_catalog.inet_server_port(), "
                    "pg_catalog.current_database(), "
                    "(SELECT oid FROM pg_catalog.pg_database WHERE datname=pg_catalog.current_database()), "
                    "current_user, pg_catalog.current_schema(), pg_catalog.current_schemas(true)"
                    + planned_column
                )
                row = cur.fetchone()
                namespaces = {}
                if row and len(row) == (8 if query else 7) and isinstance(row[6], (list, tuple)):
                    cur.execute(
                        "SELECT nspname, oid FROM pg_catalog.pg_namespace "
                        "WHERE nspname = ANY(pg_catalog.current_schemas(true))"
                    )
                    namespaces = dict(cur.fetchall())
            except Exception:
                if savepoint:
                    cur.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    cur.execute(f"RELEASE SAVEPOINT {savepoint}")
                raise
            else:
                if savepoint:
                    cur.execute(f"RELEASE SAVEPOINT {savepoint}")
        if not row or len(row) != (8 if query else 7):
            return None
        address, port, database, database_oid, role, schema, search_path = row[:7]
        namespace = row[7] if query else schema
        if (
            not database
            or not database_oid
            or not role
            or not schema
            or not namespace
            or not isinstance(search_path, (list, tuple))
        ):
            return None
        if schema not in namespaces or any(name not in namespaces for name in search_path):
            return None
        if address and port:
            endpoint = ("tcp", address, port)
        else:
            info = getattr(raw, "info", None)
            if info is None or not info.host or not info.host.startswith(("/", "@")) or not info.port:
                return None
            endpoint = ("unix", info.host, info.port)
        lock_key = (self.name, endpoint, database, database_oid, namespace)
        if namespace != schema:
            return SchemaTarget(lock_key, cache_key=None)
        resolved_path = tuple((name, namespaces[name]) for name in search_path)
        cache_key = (self.name, endpoint, database, database_oid, role, schema, resolved_path)
        return SchemaTarget(lock_key, cache_key)

    def is_connection_alive(self, conn: Any) -> bool:
        if self.driver.is_closed(conn):
            return False
        try:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = 3000")
                cur.execute("SELECT 1")
                cur.fetchone()
            conn.rollback()
            return True
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            return False

    def bind_tenant(self, conn: Any, account_id: str) -> None:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL app.account_id = %s", (account_id,))

    def set_statement_timeout(self, cursor: Any, timeout_ms: int) -> None:
        cursor.execute(
            "SELECT set_config(%s, %s, true)",
            ("statement_timeout", str(max(1, int(timeout_ms)))),
        )

    def acquire_xact_lock(self, cursor: Any, lock_key: int) -> None:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))

    def acquire_shared_xact_lock(self, cursor: Any, lock_key: int) -> None:
        cursor.execute("SELECT pg_advisory_xact_lock_shared(%s)", (lock_key,))

    def try_xact_lock(self, cursor: Any, lock_key: int) -> bool:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", (lock_key,))
        row = cursor.fetchone()
        return bool(row and row[0])

    def try_session_lock(self, cursor: Any, lock_key: int) -> bool:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", (lock_key,))
        row = cursor.fetchone()
        return bool(row and row[0])

    def release_session_lock(self, cursor: Any, lock_key: int) -> None:
        cursor.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))

    def verify_session_lock(self, cursor: Any, lock_key: int) -> bool:
        unsigned = lock_key & ((1 << 64) - 1)
        cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' "
            "AND pid=pg_backend_pid() AND classid=%s AND objid=%s AND objsubid=1)",
            (unsigned >> 32, unsigned & ((1 << 32) - 1)),
        )
        row = cursor.fetchone()
        return bool(row and row[0])

    # ------------------------------------------------------------------
    # Portable SQL expression builders
    # ------------------------------------------------------------------

    def quote_ident(self, identifier: str) -> str:
        return '"' + identifier.replace('"', '""') + '"'

    def in_clause(self, column: str, values: Sequence[Any]) -> tuple[str, tuple[Any, ...]]:
        items = list(values)
        if not items:
            return "1 = 0", ()
        return f"{column} = ANY(%s)", (items,)

    def not_in_clause(self, column: str, values: Sequence[Any]) -> tuple[str, tuple[Any, ...]]:
        items = list(values)
        if not items:
            return "1 = 1", ()
        return f"{column} <> ALL(%s)", (items,)

    def tuple_in_clause(
        self, columns: Sequence[str], rows: Sequence[tuple[Any, ...]]
    ) -> tuple[str, tuple[Any, ...]]:
        col_list = list(columns)
        if not col_list:
            raise ValueError("at least one column is required for tuple_in_clause")
        normalized = tuple(tuple(row) for row in rows)
        if not normalized:
            return "1 = 0", ()
        if any(len(row) != len(col_list) for row in normalized):
            raise ValueError("all rows in tuple_in_clause must match the column count")
        cols = ", ".join(col_list)
        return f"({cols}) IN %s", (normalized,)

    def json_extract_text(self, column: str, *keys: str) -> str:
        if not keys:
            raise ValueError("at least one JSON key is required")
        expr = column
        for key in keys[:-1]:
            expr = f"{expr}->{_pg_sql_str(key)}"
        return f"{expr}->>{_pg_sql_str(keys[-1])}"

    def json_extract_key_param(self, column: str, key_placeholder: str = "%s") -> str:
        return f"{column}->{key_placeholder}"

    def json_set_path(
        self, column: str, key: str, value_placeholder: str = "%s"
    ) -> str:
        return f"jsonb_set({column}, ARRAY[{_pg_sql_str(key)}], {value_placeholder}::jsonb, true)"

    def json_merge_top_level(self, column: str, value_placeholder: str = "%s") -> str:
        return f"COALESCE({column}, '{{}}'::jsonb) || {value_placeholder}::jsonb"

    def json_remove_key(self, column: str, key: str) -> str:
        return f"COALESCE({column}, '{{}}'::jsonb) - {_pg_sql_str(key)}"

    def json_has_key(self, column: str, key: str) -> str:
        return f"(COALESCE({column}, '{{}}'::jsonb) ? {_pg_sql_str(key)})"

    def json_contains(self, column: str, value_placeholder: str = "%s") -> str:
        return f"{column} @> {value_placeholder}::jsonb"

    def json_text_cast(self, column: str) -> str:
        return f"{column}::text"

    def cast_int(self, expr: str) -> str:
        return f"({expr})::integer"

    def timestamp_null_check(self, placeholder: str = "%s") -> str:
        return f"{placeholder}::timestamptz IS NULL"

    def projection_receipt_sql(self) -> str:
        return PROJECTION_RECEIPT_SQL

    def interval_seconds_ago(self, placeholder: str = "%s") -> str:
        return f"NOW() - {placeholder} * INTERVAL '1 second'"

    def interval_seconds_ahead(self, placeholder: str = "%s") -> str:
        return f"NOW() + ({placeholder} * INTERVAL '1 second')"

    def fixed_interval_ago(self, amount: int, unit: str) -> str:
        return f"NOW() - {_pg_interval_literal(amount, unit)}"

    def fixed_interval_ahead(self, amount: int, unit: str) -> str:
        return f"NOW() + {_pg_interval_literal(amount, unit)}"

    def epoch_diff_from_now(self, timestamp_expr: str) -> str:
        return f"EXTRACT(EPOCH FROM ({timestamp_expr} - NOW()))"

    def from_unixtime(self, placeholder: str = "%s") -> str:
        return f"to_timestamp({placeholder})"

    def order_nulls_last(self, expr: str) -> str:
        return f"{expr} ASC NULLS LAST"

    def count_where(self, condition: str) -> str:
        return f"COUNT(*) FILTER (WHERE {condition})"

    def concat_lines(self, *cols: str) -> str:
        return f"concat_ws(E'\\n', {', '.join(cols)})"

    def utf8_byte_slice(self, column: str) -> tuple[str, str]:
        return (
            f"substring(convert_to({column}, 'UTF8') from %s for %s)",
            f"octet_length(convert_to({column}, 'UTF8'))",
        )

    def format_limit_lock(
        self, limit_placeholder: str = "%s", *, lock_clause: str = "FOR UPDATE"
    ) -> str:
        return f"LIMIT {limit_placeholder} {lock_clause}" if lock_clause else f"LIMIT {limit_placeholder}"

    def bool_or_sql(self, expr: str) -> str:
        return f"BOOL_OR({expr})"

    def json_array_length_sql(self, expr: str) -> str:
        return f"jsonb_array_length({expr})"

    def json_is_array_sql(self, expr: str) -> str:
        return f"jsonb_typeof({expr}) = 'array'"

    def finite_weight_condition(self, column: str = "weight") -> str:
        return (
            f"({column} > '-Infinity'::double precision "
            f"AND {column} < 'Infinity'::double precision "
            f"AND {column} <> 'NaN'::double precision)"
        )

    # ------------------------------------------------------------------
    # Dialect-specific DML hooks
    # ------------------------------------------------------------------

    def insert_cp_agent(self, cursor: Any, values: tuple[Any, ...]) -> tuple[Any, ...] | None:
        cursor.execute(
            "INSERT INTO cp_agents "
            "(account_id, agent_id, owner_user_id, status, purpose, "
            " provisioning_operation_id, display_name, description) "
            "VALUES (%s, %s, %s, 'active', %s, %s, %s, %s) "
            "RETURNING agent_id, owner_user_id, created_at, status, purpose, "
            "provisioning_operation_id, display_name, description",
            values,
        )
        return cursor.fetchone()

    def replace_trace_session_events(
        self, cursor: Any, account_id: str, evidence_uri: str, events: list[Any]
    ) -> None:
        cursor.execute(
            "DELETE FROM trace_session_events WHERE account_id = %s AND evidence_uri = %s",
            (account_id, evidence_uri),
        )
        if not events:
            return
        cursor.execute(
            """
            INSERT INTO trace_session_events (account_id, evidence_uri, ordinal, event)
            SELECT %s, %s, item.ordinality, item.event
            FROM jsonb_array_elements(%s::jsonb) WITH ORDINALITY AS item(event, ordinality)
            """,
            (account_id, evidence_uri, self.driver.adapt_json(events)),
        )

    def move_context_nodes_returning(
        self,
        cursor: Any,
        *,
        account_id: str,
        from_uri: str,
        to_uri: str,
        from_prefix: str,
        to_prefix: str,
    ) -> dict[str, int] | None:
        if to_uri.startswith(from_prefix):
            raise ValueError(f"Cannot move node {from_uri!r} into its own descendant {to_uri!r}")
        cursor.execute(
            "UPDATE context_nodes SET uri = %s, updated_at = NOW() "
            "WHERE account_id = %s AND uri = %s RETURNING uri, version",
            (to_uri, account_id, from_uri),
        )
        if cursor.rowcount == 0:
            return None
        versions = dict(cursor.fetchall())
        cursor.execute(
            "UPDATE context_nodes "
            "SET uri = concat(%s, substring(uri from %s)), updated_at = NOW() "
            "WHERE account_id = %s AND uri LIKE %s ESCAPE '!' RETURNING uri, version",
            (to_prefix, len(from_prefix) + 1, account_id, _escape_like_prefix(from_prefix)),
        )
        versions.update(cursor.fetchall())
        return versions

    def update_dreaming_metadata_cas(
        self,
        cursor: Any,
        *,
        account_id: str,
        uri: str,
        version: int,
        created_at: Any,
        field: str,
        new_value: Any,
        expected_value: Any,
    ) -> int:
        cursor.execute(
            "UPDATE context_nodes SET metadata=jsonb_set(metadata, %s::text[], %s::jsonb, true) "
            "WHERE account_id=%s AND uri=%s "
            "AND status='ACTIVE' AND version=%s AND created_at=%s "
            "AND COALESCE(metadata->%s, 'null'::jsonb) = %s::jsonb",
            (
                [field],
                self.driver.adapt_json(new_value),
                account_id,
                uri,
                version,
                created_at,
                field,
                self.driver.adapt_json(expected_value),
            ),
        )
        return int(cursor.rowcount)

    @contextmanager
    def capture_node_trigger_events(
        self, cursor: Any, node_uri: str, create_only: bool
    ) -> Iterator[list[tuple[str, str]]]:
        from commit.outbox_scope import is_capturing_outbox_events

        references: list[tuple[str, str]] = []
        capture = not create_only and is_capturing_outbox_events()
        if capture:
            cursor.execute("SELECT set_config('ogmemory.node_write_events', '', true)")
        yield references
        if capture:
            cursor.execute("SELECT current_setting('ogmemory.node_write_events')")
            row = cursor.fetchone()
            result = json.loads((row[0] if row else "") or "{}")
            if result.get("uri") == node_uri:
                references.extend((node_uri, event_id) for event_id in result["event_ids"])

    def edge_projection_claimable_sql(self) -> str:
        return """((status='PENDING' AND (mutation_batch_key IS NULL OR next_retry_at IS NULL OR next_retry_at<=NOW()
            OR NOT EXISTS (
                SELECT 1 FROM pg_locks batch_lock
                WHERE batch_lock.locktype='advisory' AND batch_lock.granted AND batch_lock.objsubid=1
                  AND batch_lock.database=(SELECT oid FROM pg_database WHERE datname=current_database())
                  AND batch_lock.classid::bigint=(edge_projection_jobs.mutation_batch_key >> 32)
                  AND batch_lock.objid::bigint=(edge_projection_jobs.mutation_batch_key & 4294967295)
            )))
            OR (status='FAILED' AND (next_retry_at IS NULL OR next_retry_at<=NOW()))
            OR (status='PROCESSING' AND updated_at<=NOW()-INTERVAL '5 minutes'))"""

    def active_graph_projection_batch_key_sql(self) -> str:
        return "ogmem_graph_projection_batch_key()"

    def delete_stale_edge_projection_jobs(self, cursor: Any, account_id: str) -> int:
        cursor.execute(
            """DELETE FROM edge_projection_jobs j
            WHERE j.account_id=%s
              AND NOT EXISTS (SELECT 1 FROM relation_edges r
                WHERE r.account_id=j.account_id AND r.projection_edge_id=j.edge_id
                  AND r.from_uri=j.source_uri AND r.to_uri=j.target_uri AND r.relation_type=j.relation_type)""",
            (account_id,),
        )
        return int(cursor.rowcount)

    def ensure_extraction_work_account(self, cursor: Any, account_id: str) -> None:
        cursor.execute("INSERT INTO extraction_work_accounts (account_id) VALUES (%s) "
                       "ON CONFLICT (account_id) DO NOTHING", (account_id,))

    def ensure_workspace_root(self, cursor: Any, account_id: str, root_id: str) -> None:
        cursor.execute(
            "INSERT INTO code_workspace_sync_roots (account_id, root_id) "
            "VALUES (%s, %s) ON CONFLICT (account_id, root_id) DO NOTHING",
            (account_id, root_id),
        )

    def write_context_node(
        self, cursor: Any, values: tuple[Any, ...], *, create_only: bool
    ) -> bool:
        if create_only:
            cursor.execute(
                """
                INSERT INTO context_nodes
                    (uri, account_id, owner_space, category, context_type,
                     level, status, content, abstract, overview,
                     relations, metadata, version, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'ACTIVE', %s, %s, %s,
                        %s, %s, %s, %s, NOW())
                ON CONFLICT (uri) DO NOTHING
                """,
                values,
            )
            return cursor.rowcount > 0

        cursor.execute(
            """
            INSERT INTO context_nodes
                (uri, account_id, owner_space, category, context_type,
                 level, status, content, abstract, overview,
                 relations, metadata, version, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, 'ACTIVE', %s, %s, %s,
                    %s, %s, %s, %s, NOW())
            ON CONFLICT (uri) DO UPDATE SET
                status       = 'ACTIVE',
                content      = EXCLUDED.content,
                abstract     = EXCLUDED.abstract,
                overview     = EXCLUDED.overview,
                relations    = EXCLUDED.relations,
                metadata     = EXCLUDED.metadata,
                version      = EXCLUDED.version,
                updated_at   = NOW()
            """,
            values,
        )
        return True

    def rewrite_moved_relations(
        self,
        cursor: Any,
        *,
        from_uri: str,
        to_uri: str,
        from_prefix: str,
        to_prefix: str,
        json_wrapper: Callable[[Any], Any],
        account_id: str | None = None,
        moved_uris: Sequence[str] | None = None,
    ) -> None:
        del json_wrapper
        acct_sql = " AND account_id = %s" if account_id is not None else ""
        extra = (account_id,) if account_id is not None else ()
        if moved_uris is not None:
            if not (moved_list := list(moved_uris)):
                return
            cases = "".join(f" || CASE WHEN elem->>'{k}' = ANY(%s::text[]) AND elem->>'{k}' = %s THEN jsonb_build_object('{k}', %s::text) WHEN elem->>'{k}' = ANY(%s::text[]) AND left(elem->>'{k}', %s) = %s THEN jsonb_build_object('{k}', concat(%s::text, substring(elem->>'{k}' from %s))) ELSE '{{}}'::jsonb END" for k in ("from_uri", "to_uri"))
            ep = (moved_list, from_uri, to_uri, moved_list, len(from_prefix), from_prefix, to_prefix, len(from_prefix) + 1)
            cursor.execute("UPDATE context_nodes SET relations = (SELECT COALESCE(jsonb_agg(CASE WHEN jsonb_typeof(elem) = 'object' THEN elem" + cases + " ELSE elem END), '[]'::jsonb) FROM jsonb_array_elements(relations) AS elem), updated_at = NOW() WHERE jsonb_typeof(relations) = 'array'" + acct_sql + " AND EXISTS (SELECT 1 FROM jsonb_array_elements(relations) AS e WHERE jsonb_typeof(e) = 'object' AND (e->>'from_uri' = ANY(%s::text[]) OR e->>'to_uri' = ANY(%s::text[])))", (*ep, *ep, *extra, moved_list, moved_list))
            return
        cursor.execute(
            """
            UPDATE context_nodes
            SET relations = (
                    SELECT COALESCE(jsonb_agg(
                        jsonb_set(
                            jsonb_set(elem,
                                '{from_uri}',
                                CASE
                                    WHEN elem->>'from_uri' = %s
                                        THEN to_jsonb(%s::text)
                                    WHEN elem->>'from_uri' LIKE %s
                                        THEN to_jsonb(concat(%s,
                                            substring(elem->>'from_uri' from %s)))
                                    ELSE elem->'from_uri'
                                END
                            ),
                            '{to_uri}',
                            CASE
                                WHEN elem->>'to_uri' = %s
                                    THEN to_jsonb(%s::text)
                                WHEN elem->>'to_uri' LIKE %s
                                    THEN to_jsonb(concat(%s,
                                        substring(elem->>'to_uri' from %s)))
                                ELSE elem->'to_uri'
                            END
                        )
                    ), '[]'::jsonb)
                    FROM jsonb_array_elements(relations) AS elem
                ),
                updated_at = NOW()
            WHERE relations::text LIKE %s""" + acct_sql,
            (
                from_uri,
                to_uri,
                from_prefix + "%",
                to_prefix,
                len(from_prefix) + 1,
                from_uri,
                to_uri,
                from_prefix + "%",
                to_prefix,
                len(from_prefix) + 1,
                "%" + from_uri + "%",
                *extra,
            ),
        )

    def table_exists(self, cursor: Any, table_name: str) -> bool:
        cursor.execute("SELECT to_regclass(%s)", (table_name,))
        row = cursor.fetchone()
        return bool(row and row[0] is not None)

    def insert_session_archive(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            INSERT INTO session_archives
                (archive_id, session_id, account_id, abstract, overview,
                 messages, metadata, created_at, owner_user_id, owner_agent_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (account_id, session_id, archive_id) DO NOTHING
            """,
            values,
        )

    def upsert_relation_edge(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            INSERT INTO relation_edges
                (from_uri, to_uri, relation_type, weight, reason, account_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (from_uri, to_uri, relation_type) DO UPDATE SET
                weight = EXCLUDED.weight,
                reason = EXCLUDED.reason,
                updated_at = NOW()
            """,
            values,
        )

    def insert_tool_result_artifact(self, cursor: Any, artifact: ToolResultArtifactInsert) -> bool:
        cursor.execute(
            """
            INSERT INTO tool_result_artifacts
                (account_id, session_id, owner_user_id, owner_agent_id,
                 artifact_id, output_text, metadata, content_sha256, created_at)
            VALUES (%(account_id)s, %(session_id)s, %(owner_user_id)s, %(owner_agent_id)s,
                    %(artifact_id)s, %(output_text)s, %(metadata)s, %(content_sha256)s, %(created_at)s)
            ON CONFLICT
                (account_id, session_id, owner_user_id, owner_agent_id, artifact_id)
            DO NOTHING
            RETURNING artifact_id
            """,
            artifact.sql_parameters(),
        )
        return cursor.fetchone() is not None

    def insert_audit_log(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            "INSERT INTO cp_audit_logs "
            "(log_id, account_id, actor, target, action, timestamp, result, "
            " trace_id, details) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (log_id) DO NOTHING",
            values,
        )

    def notify_outbox(self, cursor: Any, channel: str, payload: str) -> None:
        cursor.execute("SELECT pg_notify(%s, %s)", (channel, payload))

    def insert_trace_event(self, cursor: Any, values: tuple[Any, ...]) -> tuple[bool, Any | None]:
        cursor.execute(
            """
            INSERT INTO trace_events
                (event_id, uri, account_id, owner_space, agent_id, session_id,
                 hook_type, event_time, content, abstract, overview)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (account_id, event_id) DO NOTHING
            RETURNING event_id, uri, account_id, owner_space, agent_id,
                      session_id, hook_type, event_index, event_time,
                      content, abstract, overview
            """,
            values,
        )
        row = cursor.fetchone()
        return row is not None, row

    def upsert_trace_session(self, cursor: Any, values: tuple[Any, ...]) -> str | None:
        cursor.execute(
            """
            INSERT INTO trace_sessions
                (turn_id, uri, account_id, owner_space, agent_id, session_id,
                 started_at, ended_at, event_count, abstract, overview,
                 content, metadata, status, stop_event_index,
                 prev_stop_event_index)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, 'finalized', %s, %s)
            ON CONFLICT (account_id, turn_id) DO UPDATE SET
                ended_at = EXCLUDED.ended_at,
                event_count = EXCLUDED.event_count,
                abstract = EXCLUDED.abstract,
                overview = EXCLUDED.overview,
                content = EXCLUDED.content,
                metadata = EXCLUDED.metadata,
                status = 'finalized',
                updated_at = NOW()
            RETURNING uri
            """,
            values,
        )
        row = cursor.fetchone()
        return str(row[0]) if row else None

    def ensure_skill_candidate(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            INSERT INTO skill_candidates
                (candidate_id, account_id, agent_id, state)
            VALUES (%s, %s, %s, 'pending')
            ON CONFLICT (account_id, candidate_id) DO NOTHING
            """,
            values,
        )

    def ensure_skill_candidate_evidence(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            INSERT INTO skill_candidate_evidence
                (account_id, candidate_id, evidence_uri, evidence_type, session_id)
            VALUES (%s, %s, %s, 'trace', %s)
            ON CONFLICT (account_id, candidate_id, evidence_uri) DO NOTHING
            """,
            values,
        )

    def touch_skill_work_account(self, cursor: Any, account_id: str) -> None:
        cursor.execute(
            """
            INSERT INTO skill_work_accounts (account_id, updated_at)
            VALUES (%s, NOW())
            ON CONFLICT (account_id) DO UPDATE SET updated_at = EXCLUDED.updated_at
            """,
            (account_id,),
        )

    def insert_skill_example_evidence(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            INSERT INTO skill_example_evidence (
                account_id, skill_uri, example_id, example_hash,
                evidence_uri, session_id
            )
            SELECT candidate.account_id, %s,
                   item->>'example_id', item->>'example_hash',
                   evidence.evidence_uri, evidence.session_id
            FROM skill_candidates AS candidate
            JOIN skill_candidate_evidence AS evidence
              ON evidence.account_id = candidate.account_id
             AND evidence.candidate_id = candidate.candidate_id
            CROSS JOIN LATERAL jsonb_array_elements(
                COALESCE(
                    candidate.assessment
                        -> 'staged_publication'
                        -> 'example_evidence_keys',
                    '[]'::jsonb
                )
            ) AS item
            CROSS JOIN LATERAL jsonb_array_elements_text(
                COALESCE(item->'evidence_uris', '[]'::jsonb)
            ) AS source(evidence_uri)
            WHERE candidate.account_id = %s
              AND evidence.evidence_uri = ANY(%s)
              AND evidence.evidence_uri = source.evidence_uri
              AND candidate.state = 'processing'
              AND candidate.lease_owner = %s
              AND candidate.lease_until > NOW()
            ON CONFLICT (
                account_id, skill_uri, example_id, example_hash, evidence_uri
            ) DO NOTHING
            """,
            values,
        )

    def insert_billing_credit_event(self, cursor: Any, values: tuple[Any, ...]) -> bool:
        cursor.execute(
            """
            INSERT INTO billing_credit_events
                (event_id, idempotency_key, occurred_at, account_id, user_id,
                 agent_id, session_id, trace_id, transport, stage, meter_key,
                 billing_mode, input_units, unit_name, milli_credits,
                 rate_card_version, metadata)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (account_id, idempotency_key) DO NOTHING
            RETURNING event_id
            """,
            values,
        )
        return cursor.fetchone() is not None

    def insert_billing_internal_cost_event(self, cursor: Any, values: tuple[Any, ...]) -> bool:
        cursor.execute(
            """
            INSERT INTO billing_internal_cost_events
                (event_id, idempotency_key, occurred_at, account_id, user_id,
                 agent_id, session_id, trace_id, stage, provider, model,
                 token_kind, tokens, local_cache_hit, estimated,
                 internal_cost_micros, currency, rate_card_version, metadata)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (account_id, idempotency_key) DO NOTHING
            RETURNING event_id
            """,
            values,
        )
        return cursor.fetchone() is not None

    def upsert_billing_usage_rollup(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            INSERT INTO billing_usage_rollups
                (bucket_start, granularity, account_id, user_id, agent_id,
                 stage, meter_key, event_count, total_input_units,
                 total_milli_credits, internal_cost_micros, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (bucket_start, granularity, account_id, user_id, agent_id, stage, meter_key)
            DO UPDATE SET
                event_count = billing_usage_rollups.event_count + EXCLUDED.event_count,
                total_input_units = billing_usage_rollups.total_input_units + EXCLUDED.total_input_units,
                total_milli_credits = billing_usage_rollups.total_milli_credits + EXCLUDED.total_milli_credits,
                internal_cost_micros = billing_usage_rollups.internal_cost_micros + EXCLUDED.internal_cost_micros,
                updated_at = NOW()
            """,
            values,
        )

    def upsert_billing_storage_snapshot(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            INSERT INTO billing_storage_snapshots
                (snapshot_hour, account_id, owner_space, resource_type,
                 object_count, logical_bytes, estimated_index_bytes,
                 milli_credits, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (snapshot_hour, account_id, owner_space, resource_type)
            DO UPDATE SET
                object_count = EXCLUDED.object_count,
                logical_bytes = EXCLUDED.logical_bytes,
                estimated_index_bytes = EXCLUDED.estimated_index_bytes,
                milli_credits = EXCLUDED.milli_credits
            """,
            values,
        )

    def upsert_billing_rate_card(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            INSERT INTO billing_rate_cards
                (rate_card_id, version, card_kind, meter_key, match_provider,
                 match_model, base_milli_credits, unit_step, step_milli_credits,
                 internal_cost_micros, currency, metric, label, quota_exempt, pricing_version, effective_from, effective_to)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (rate_card_id, version, card_kind, meter_key, match_provider, match_model)
            DO UPDATE SET
                base_milli_credits = EXCLUDED.base_milli_credits,
                unit_step = EXCLUDED.unit_step,
                step_milli_credits = EXCLUDED.step_milli_credits,
                internal_cost_micros = EXCLUDED.internal_cost_micros,
                currency = EXCLUDED.currency, metric = EXCLUDED.metric,
                label = EXCLUDED.label, quota_exempt = EXCLUDED.quota_exempt, pricing_version = EXCLUDED.pricing_version,
                effective_from = EXCLUDED.effective_from,
                effective_to = EXCLUDED.effective_to
            """,
            values,
        )

    def upsert_billing_plan(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            INSERT INTO billing_plans
                (plan_id, name, billing_mode, monthly_milli_credits,
                 rate_card_id, quota_policy, is_active, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (plan_id) DO UPDATE SET
                name = EXCLUDED.name,
                billing_mode = EXCLUDED.billing_mode,
                monthly_milli_credits = EXCLUDED.monthly_milli_credits,
                rate_card_id = EXCLUDED.rate_card_id,
                quota_policy = EXCLUDED.quota_policy,
                is_active = EXCLUDED.is_active
            """,
            values,
        )

    def upsert_billing_subscription(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            INSERT INTO billing_account_subscriptions
                (account_id, plan_id, billing_mode, status,
                 milli_credit_balance, alert_threshold_pct, quota_overrides,
                 webhook_url, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (account_id) DO UPDATE SET
                plan_id = EXCLUDED.plan_id,
                billing_mode = EXCLUDED.billing_mode,
                status = EXCLUDED.status,
                milli_credit_balance = EXCLUDED.milli_credit_balance,
                alert_threshold_pct = EXCLUDED.alert_threshold_pct,
                quota_overrides = EXCLUDED.quota_overrides,
                webhook_url = EXCLUDED.webhook_url,
                updated_at = NOW()
            """,
            values,
        )

    def insert_billing_ledger_entry(self, cursor: Any, values: tuple[Any, ...]) -> bool:
        cursor.execute(
            """
            INSERT INTO billing_credit_ledger
                (ledger_id, account_id, idempotency_key, entry_type,
                 delta_milli_credits, balance_after, ref_type, ref_id, note, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (account_id, idempotency_key) DO NOTHING
            RETURNING ledger_id
            """,
            values,
        )
        return cursor.fetchone() is not None

    def touch_billing_account(self, cursor: Any, account_id: str) -> None:
        cursor.execute(
            """
            INSERT INTO billing_known_accounts (account_id, updated_at)
            VALUES (%s, NOW())
            ON CONFLICT (account_id) DO NOTHING
            """,
            (account_id,),
        )
