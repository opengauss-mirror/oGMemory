# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""openGauss SQL-storage dialect."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Set
from pathlib import Path
from typing import Any
from uuid import uuid4

from fs.sql_adapter.column_upgrade import column_upgrade_sql
from fs.sql_adapter.dialect import OPENGAUSS, DialectCapabilities, ToolResultArtifactInsert
from fs.sql_adapter.postgresql_dialect import PostgreSQLDialect

_EMPTY_UPGRADE = Path(__file__).with_name("opengauss_empty_text_upgrade.sql").read_text(encoding="utf-8")
# Authorization fields and rollup primary keys must never lose their constraints.
_OPTIONAL_TEXT = {
    "context_nodes": {"content", "abstract", "overview"},
    "relation_edges": {"reason"},
    "edge_projection_jobs": {"reason", "target_text"},
    "bot_identity": {"display_name", "description"},
    "space_rule_runtime": {"source_after"},
    "session_archives": {"owner_user_id", "owner_agent_id", "abstract", "overview"},
    "cp_users": {"identity_gen"},
    "cp_agents": {"identity_gen", "purpose", "provisioning_operation_id", "display_name", "description"},
    "cp_audit_logs": {"actor", "target", "action", "result", "trace_id"},
    "trace_events": {"abstract", "overview"},
    "trace_sessions": {"abstract", "overview"},
    "billing_credit_events": {"user_id", "agent_id", "session_id", "trace_id"},
    "billing_internal_cost_events": {"user_id", "agent_id", "session_id", "trace_id", "provider", "model"},
    "billing_account_subscriptions": {"webhook_url"},
    "billing_credit_ledger": {"ref_type", "ref_id", "note"},
}


_TABLE_DDL = re.compile(r"\b(?:(CREATE)\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?|ALTER\s+TABLE)\s+(\w+)", re.I)
_COLUMN = re.compile(
    r"(?:[(,]|\bADD\s+COLUMN(?:\s+IF\s+NOT\s+EXISTS)?|\bALTER\s+COLUMN)\s*"
    r"(\w+)\s+(?:TYPE\s+)?(VARCHAR\s*\(\s*(\d+)\s*\)|TEXT\b)"
    r"(\s+NOT\s+NULL\s+DEFAULT\s+'')?", re.I,
)
_LIKE_TABLE = re.compile(r"\bLIKE\s+(\w+)\s+INCLUDING\b", re.I)
_TRIGGER = re.compile(
    r"\bCREATE\s+TRIGGER\s+(\w+)\s+.*?\bUPDATE\s+OF\s+(\w+(?:\s*,\s*\w+)*)\s+ON\s+(\w+)", re.I | re.S,
)


def _a_varchar_type(width: int) -> str:
    return f"NVARCHAR2({width})"


def _default_a_schema(schema_sql: str, standard_strings: bool = True) -> str:
    from fs.sql_adapter.schema import match_create_policy, postgres_static_statements, replace_sql_spans

    nullable = set()
    created = set()
    widths = {}
    inherited = {}
    policies = set()
    triggers = []
    edits = []
    for offset, code, _ in postgres_static_statements(schema_sql, standard_strings):
        if policy := match_create_policy(schema_sql[offset:offset + len(code)], standard_strings):
            policies.add((policy.table, policy.policy))
        if trigger := _TRIGGER.search(code):
            triggers.extend((trigger[3].lower(), trigger[1], col.strip()) for col in trigger[2].split(","))
        if not (statement := _TABLE_DDL.search(code)):
            continue
        table = statement[2].lower()
        if statement[1]:
            created.add(table)
            if parent := _LIKE_TABLE.search(code):
                inherited[table] = parent[1].lower()
        for field in _COLUMN.finditer(code, statement.end()):
            column = field[1].lower()
            if field[3]:
                width = int(field[3])
                key = (table, column)
                widths[key] = max(widths.get(key, 0), width)
                edits.append((offset + field.start(2), offset + field.end(2), _a_varchar_type(width)))
            if field[4]:
                if table == "billing_usage_rollups":
                    replacement = " NOT NULL"
                elif column in _OPTIONAL_TEXT.get(table, ()):
                    nullable.add((table, column))
                    replacement = " DEFAULT NULL"
                else:
                    continue
                edits.append((offset + field.start(4), offset + field.end(4), replacement))

    sql = replace_sql_spans(schema_sql, edits)
    for child, parent in inherited.items():
        for (table, column), width in list(widths.items()):
            if table == parent:
                widths.setdefault((child, column), width)
    # Ignore ALTER-only references to tables owned by other schema modules.
    targets = {key: width for key, width in widths.items() if key[0] in created}
    sql = column_upgrade_sql(
        targets, {item for item in policies if item[0] in created},
        triggers=tuple(item for item in triggers if item[0] in created),
    ) + sql
    # Trace events, sessions and derived candidates can belong to a user without an agent.
    # These columns have no DEFAULT clause, including in historical schemas.
    for table in created & {"trace_events", "trace_sessions", "skill_candidates"}:
        nullable.add((table, "agent_id"))
    if nullable:
        columns = ", ".join(f"('{table}', '{col}')" for table, col in sorted(nullable))
        sql += "\n" + _EMPTY_UPGRADE.replace("__EMPTY_TEXT_COLUMNS__", columns)
    return sql


_WITH_CHECK_RE = re.compile(r"\bWITH\s+CHECK\s*\(", re.IGNORECASE)


_ADD_COLUMN_RE = re.compile(
    r"\bALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+(\w+)\s+", re.I,
)


def _guard_column_additions(sql: str, standard_strings: bool) -> str:
    from fs.sql_adapter.schema import postgres_static_statements, replace_sql_spans

    edits = []
    for offset, code, nested in postgres_static_statements(sql, standard_strings):
        if match := _ADD_COLUMN_RE.search(code):
            end = offset + len(code)
            definition = sql[offset + match.end():end]
            block = _add_column_if_missing(*match.groups(), definition)
            if not nested:
                tag = "$add_column$"
                while tag in definition:
                    tag = tag[:-1] + "_$"
                block = f"DO {tag} {block} {tag}"
            edits.append((offset + match.start(), end, block))
    return replace_sql_spans(sql, edits)


def _add_column_if_missing(table, column, definition):
    return f"""BEGIN
    LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
        WHERE attrelid = '{table.lower()}'::regclass AND attname = '{column.lower()}'
            AND attnum > 0 AND NOT attisdropped
    ) THEN
        ALTER TABLE {table} ADD COLUMN {column} {definition};
    END IF;
END"""


def _strip_write_checks(schema_sql: str, standard_strings: bool):
    from fs.sql_adapter.schema import match_create_policy, postgres_static_statements, replace_sql_spans

    guards = {}
    edits = []
    for offset, code, _ in postgres_static_statements(schema_sql, standard_strings):
        policy = match_create_policy(schema_sql[offset:offset + len(code)], standard_strings)
        if policy is None or not (check := _WITH_CHECK_RE.search(code, policy.end)):
            continue
        depth, end = 1, check.end()
        while depth and end < len(code):
            depth += (code[end] == "(") - (code[end] == ")")
            end += 1
        if depth:
            raise ValueError("Unbalanced policy WITH CHECK expression")
        table = policy.table
        if table not in {"knowledge_bases", "knowledge_base_members", "document_resource_bindings",
                         "document_resource_pending_uploads"} and not re.search(
            r"\bSELECT\b", code[check.end():end - 1], re.IGNORECASE
        ):
            guards[table] = schema_sql[offset + check.end():offset + end - 1]
        edits.append((offset + check.start(), offset + end, ""))
    return replace_sql_spans(schema_sql, edits), guards


def _tenant_write_constraints(guards: dict[str, str]) -> str:
    return "\n".join(
        f"""
ALTER TABLE {table_name} DROP CONSTRAINT IF EXISTS {table_name}_tenant_write_guard;
ALTER TABLE {table_name}
    ADD CONSTRAINT {table_name}_tenant_write_guard
    CHECK ({predicate}) NOT VALID;
"""
        for table_name, predicate in guards.items()
    )


def grant_outbox_sequence_usage(cur: Any, schema: str, identities: Any) -> None:
    """Grant nextval access only to the owned Outbox counter on builds using relkind z."""
    from psycopg2 import sql

    cur.execute("""
        SELECT s.relname FROM pg_catalog.pg_class s
        JOIN pg_catalog.pg_namespace n ON n.oid = s.relnamespace
        JOIN pg_catalog.pg_depend d ON d.objid = s.oid
        JOIN pg_catalog.pg_class t ON t.oid = d.refobjid
        JOIN pg_catalog.pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
        WHERE n.nspname = %s AND s.relkind = 'z' AND s.relname = 'outbox_events_seq_seq'
          AND s.relowner = (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = current_user)
          AND d.classid = 'pg_catalog.pg_class'::regclass AND d.refclassid = d.classid
          AND d.deptype = 'a' AND t.relnamespace = s.relnamespace AND t.relowner = s.relowner
          AND t.relname = 'outbox_events' AND a.attname = 'seq'
    """, (schema,))
    for (name,) in cur.fetchall():
        cur.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
            sql.Identifier(schema, name), identities,
        ))


class OpenGaussDialect(PostgreSQLDialect):
    migration_admin_query = "SELECT rolsuper OR rolsystemadmin FROM pg_roles WHERE rolname = current_user"
    name = OPENGAUSS
    capabilities = DialectCapabilities(
        supports_notify=False,
        supports_batch_claim=False,
        lock_timeout_parameter=None,
    )
    # Select the polling outbox path and the graph queue's FOR UPDATE path.
    supports_batch_claim = False
    # Ordinary roles cannot set lockwait_timeout. statement_timeout also bounds
    # statements waiting for locks, without requiring an administrative role.
    lock_timeout_parameter = None

    def ensure_extraction_work_account(self, cursor: Any, account_id: str) -> None:
        cursor.execute("INSERT INTO extraction_work_accounts (account_id) VALUES (%s) "
                       "ON DUPLICATE KEY UPDATE NOTHING", (account_id,))

    # The default "$user",public search path automatically selects a schema
    # owned by the login. Preserve explicitly configured paths and existing tables.
    # The read-only startup probe and DDL must make the same choice on a fresh database.
    _CREATE_OWNER_SCHEMA = """current_setting('sql_compatibility') IN ('A', 'PG')
        AND current_schema() = 'public'
        AND replace(current_setting('search_path'), ' ', '') = '"$user",public'
        AND NOT EXISTS (
            SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relkind IN ('r','v','m','f')
        )"""

    def namespace_query(self) -> str:
        return f"SELECT CASE WHEN {self._CREATE_OWNER_SCHEMA} THEN current_user ELSE current_schema() END"

    def prepare_namespace(self, cursor: Any) -> None:
        cursor.execute(f"""
            DO $$ BEGIN
                IF {self._CREATE_OWNER_SCHEMA} THEN
                    EXECUTE 'CREATE SCHEMA AUTHORIZATION ' || quote_ident(current_user);
                END IF;
            EXCEPTION WHEN duplicate_schema OR unique_violation THEN NULL;
            END $$;
        """)

    def grant_schema_extras(self, cursor: Any, schema: str, identities: Any) -> None:
        # A renamed subclass must explicitly opt in to openGauss grants.
        if self.name == OPENGAUSS:
            grant_outbox_sequence_usage(cursor, schema, identities)

    def upgrade_vector_table(self, cursor: Any, table: str, uri_columns: tuple[str, ...]) -> None:
        super().upgrade_vector_table(cursor, table, uri_columns)
        # A stores an empty L0 summary as NULL. Preserve the same
        # logical text on reads, including rows created before upgrade.
        cursor.execute(f"""
            DO $vector$ BEGIN
                IF current_setting('sql_compatibility') = 'A' AND EXISTS (
                    SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema()
                    AND table_name='{table.lower()}' AND column_name='text' AND is_nullable='NO'
                ) THEN
                    ALTER TABLE {table} ALTER COLUMN text DROP NOT NULL;
                END IF;
            END $vector$;
        """)

    def prepare_schema(self, schema_sql: str, *, standard_strings: bool = True) -> str:
        sql = re.sub(
            r"current_setting\(('app\.[^']+'),\s*true\)",
            r"current_setting(\1)", schema_sql,
        )
        sql, guards = _strip_write_checks(sql, standard_strings)
        sql = _guard_column_additions(sql, standard_strings)
        return sql + "\n" + _tenant_write_constraints(guards)

    def _uses_a_character_width(self, cursor: Any) -> bool:
        return self.validate_connection(cursor) == "A"

    def migration_empty_text_columns(self, cursor: Any) -> Mapping[str, Set[str]]:
        return _OPTIONAL_TEXT if self.validate_connection(cursor) == "A" else {}

    def bounded_text_ddl(
        self, cursor: Any, width: int, columns: tuple[tuple[str, str], ...],
    ) -> tuple[str, str]:
        if not self._uses_a_character_width(cursor):
            return super().bounded_text_ddl(cursor, width, columns)
        return _a_varchar_type(width), column_upgrade_sql(
            {column: width for column in columns}, set(),
        )

    def schema_ddl(self, cursor: Any, schema_sql: str) -> str:
        standard_strings = self._standard_conforming_strings(cursor)
        if self._uses_a_character_width(cursor):
            schema_sql = _default_a_schema(schema_sql, standard_strings)
        return self.prepare_schema(schema_sql, standard_strings=standard_strings)

    @staticmethod
    def validate_connection(cursor: Any) -> str:
        cursor.execute("SHOW sql_compatibility")
        row = cursor.fetchone()
        compatibility = str(row[0] if row else "").strip().upper()
        if compatibility not in {"A", "PG"}:
            raise RuntimeError(
                f"Unsupported openGauss mode: {compatibility}. SQL storage supports A and PG"
            )

        return compatibility

    def ensure_workspace_root(self, cursor: Any, account_id: str, root_id: str) -> None:
        cursor.execute(
            "MERGE INTO code_workspace_sync_roots target "
            "USING (SELECT %s::varchar AS account_id, %s::varchar AS root_id) source "
            "ON (target.account_id = source.account_id AND target.root_id = source.root_id) "
            "WHEN NOT MATCHED THEN INSERT (account_id, root_id) "
            "VALUES (source.account_id, source.root_id)",
            (account_id, root_id),
        )

    def write_context_node(
        self, cursor: Any, values: tuple[Any, ...], *, create_only: bool
    ) -> bool:
        matched_sql = ""
        if not create_only:
            matched_sql = """
                WHEN MATCHED THEN UPDATE SET
                    status = 'ACTIVE', content = source.content,
                    abstract = source.abstract, overview = source.overview,
                    relations = source.relations, metadata = source.metadata,
                    version = source.version, updated_at = NOW()
            """
        cursor.execute(
            f"""
            MERGE INTO context_nodes target
            USING (
                SELECT %s::varchar AS uri, %s::varchar AS account_id,
                       %s::varchar AS owner_space, %s::varchar AS category,
                       %s::varchar AS context_type, %s::integer AS level,
                       %s::text AS content, %s::text AS abstract,
                       %s::text AS overview, %s::jsonb AS relations,
                       %s::jsonb AS metadata, %s::integer AS version,
                       %s::timestamptz AS created_at
            ) source ON (target.uri = source.uri)
            {matched_sql}
            WHEN NOT MATCHED THEN INSERT
                (uri, account_id, owner_space, category, context_type, level,
                 status, content, abstract, overview, relations, metadata,
                 version, created_at, updated_at)
            VALUES
                (source.uri, source.account_id, source.owner_space,
                 source.category, source.context_type, source.level, 'ACTIVE',
                 source.content, source.abstract, source.overview,
                 source.relations, source.metadata, source.version,
                 source.created_at, NOW())
            """,
            values,
        )
        return not create_only or cursor.rowcount > 0

    @staticmethod
    def _moved_uri(
        value: str,
        from_uri: str,
        to_uri: str,
        from_prefix: str,
        to_prefix: str,
    ) -> str:
        if value == from_uri:
            return to_uri
        if value.startswith(from_prefix):
            return to_prefix + value[len(from_prefix) :]
        return value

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
        moved_uris: Any = None,
    ) -> None:
        moved_set = set(moved_uris) if moved_uris is not None else None
        if moved_set is not None and not moved_set:
            return
        acct_sql = " AND account_id = %s" if account_id is not None else ""
        extra = (account_id,) if account_id is not None else ()
        cursor.execute(
            "SELECT uri, relations FROM context_nodes WHERE relations::text LIKE %s" + acct_sql + " FOR UPDATE",
            ("%" + from_uri + "%", *extra),
        )
        for node_uri, raw_relations in cursor.fetchall():
            relations = (
                json.loads(raw_relations)
                if isinstance(raw_relations, str)
                else list(raw_relations or [])
            )
            changed = False
            for relation in relations:
                if not isinstance(relation, dict):
                    continue
                for key in ("from_uri", "to_uri"):
                    old_value = str(relation.get(key, ""))
                    if moved_set is not None and old_value not in moved_set:
                        continue
                    new_value = self._moved_uri(
                        old_value,
                        from_uri,
                        to_uri,
                        from_prefix,
                        to_prefix,
                    )
                    if new_value != old_value:
                        relation[key] = new_value
                        changed = True
            if changed:
                cursor.execute(
                    "UPDATE context_nodes SET relations = %s, updated_at = NOW() WHERE uri = %s" + acct_sql,
                    (json_wrapper(relations), node_uri, *extra),
                )

    def table_exists(self, cursor: Any, table_name: str) -> bool:
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_catalog.pg_class AS relation
                WHERE relation.relname = %s
                  AND relation.relkind IN ('r', 'p', 'v', 'm', 'f')
                  AND pg_catalog.pg_table_is_visible(relation.oid)
            )
            """,
            (table_name,),
        )
        row = cursor.fetchone()
        return bool(row and row[0])

    def insert_session_archive(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            MERGE INTO session_archives target
            USING (
                SELECT %s::varchar AS archive_id, %s::varchar AS session_id,
                       %s::varchar AS account_id, %s::text AS abstract,
                       %s::text AS overview, %s::jsonb AS messages,
                       %s::jsonb AS metadata, %s::timestamptz AS created_at,
                       %s::varchar AS owner_user_id,
                       %s::varchar AS owner_agent_id
            ) source
            ON (target.account_id = source.account_id
                AND target.session_id = source.session_id
                AND target.archive_id = source.archive_id)
            WHEN NOT MATCHED THEN INSERT
                (archive_id, session_id, account_id, abstract, overview,
                 messages, metadata, created_at, owner_user_id, owner_agent_id)
            VALUES
                (source.archive_id, source.session_id, source.account_id,
                 source.abstract, source.overview, source.messages,
                 source.metadata, source.created_at, source.owner_user_id,
                 source.owner_agent_id)
            """,
            values,
        )

    def upsert_relation_edge(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            MERGE INTO relation_edges target
            USING (
                SELECT %s::varchar AS from_uri, %s::varchar AS to_uri,
                       %s::varchar AS relation_type,
                       %s::double precision AS weight, %s::text AS reason,
                       %s::varchar AS account_id
            ) source
            ON (target.from_uri = source.from_uri
                AND target.to_uri = source.to_uri
                AND target.relation_type = source.relation_type)
            WHEN MATCHED THEN UPDATE SET
                weight = source.weight, reason = source.reason, updated_at = NOW()
            WHEN NOT MATCHED THEN INSERT
                (from_uri, to_uri, relation_type, weight, reason, account_id)
            VALUES
                (source.from_uri, source.to_uri, source.relation_type,
                 source.weight, source.reason, source.account_id)
            """,
            values,
        )

    def tool_result_agent_key(self, expression: str) -> str:
        return f"ogmemory_tool_result_agent_key({expression}::text)"

    def insert_tool_result_artifact(self, cursor: Any, artifact: ToolResultArtifactInsert) -> bool:
        agent_key = self.tool_result_agent_key("%(owner_agent_id)s")
        cursor.execute(
            f"""
            MERGE INTO tool_result_artifacts target
            USING (
                SELECT %(account_id)s::varchar AS account_id, %(session_id)s::varchar AS session_id,
                       %(owner_user_id)s::varchar AS owner_user_id,
                       {agent_key}::varchar AS owner_agent_id,
                       %(artifact_id)s::varchar AS artifact_id, %(output_text)s::text AS output_text,
                       %(metadata)s::jsonb AS metadata, %(content_sha256)s::varchar AS content_sha256,
                       %(created_at)s::timestamptz AS created_at
            ) source
            ON (target.account_id = source.account_id
                AND target.session_id = source.session_id
                AND target.owner_user_id = source.owner_user_id
                AND target.owner_agent_id = source.owner_agent_id
                AND target.artifact_id = source.artifact_id)
            WHEN NOT MATCHED THEN INSERT
                (account_id, session_id, owner_user_id, owner_agent_id,
                 artifact_id, output_text, metadata, content_sha256, created_at)
            VALUES
                (source.account_id, source.session_id, source.owner_user_id,
                 source.owner_agent_id, source.artifact_id, source.output_text,
                 source.metadata, source.content_sha256, source.created_at)
            """,
            artifact.sql_parameters(),
        )
        return cursor.rowcount > 0

    def insert_audit_log(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            MERGE INTO cp_audit_logs target
            USING (
                SELECT %s::varchar AS log_id, %s::varchar AS account_id,
                       %s::varchar AS actor, %s::varchar AS target_name,
                       %s::varchar AS action, %s::timestamptz AS event_time,
                       %s::varchar AS result, %s::varchar AS trace_id,
                       %s::jsonb AS details
            ) source ON (target.log_id = source.log_id)
            WHEN NOT MATCHED THEN INSERT
                (log_id, account_id, actor, target, action, timestamp,
                 result, trace_id, details)
            VALUES
                (source.log_id, source.account_id, source.actor,
                 source.target_name, source.action, source.event_time,
                 source.result, source.trace_id, source.details)
            """,
            values,
        )

    def notify_outbox(self, cursor: Any, channel: str, payload: str) -> None:
        del cursor, channel, payload

    def insert_trace_event(self, cursor: Any, values: tuple[Any, ...]) -> tuple[bool, Any | None]:
        cursor.execute(
            """
            MERGE INTO trace_events target
            USING (
                SELECT %s::varchar AS event_id, %s::varchar AS uri,
                       %s::varchar AS account_id, %s::varchar AS owner_space,
                       %s::varchar AS agent_id, %s::varchar AS session_id,
                       %s::varchar AS hook_type, %s::timestamptz AS event_time,
                       %s::jsonb AS content, %s::text AS abstract,
                       %s::text AS overview
            ) source
            ON (target.account_id = source.account_id
                AND target.event_id = source.event_id)
            WHEN NOT MATCHED THEN INSERT
                (event_id, uri, account_id, owner_space, agent_id, session_id,
                 hook_type, event_time, content, abstract, overview)
            VALUES
                (source.event_id, source.uri, source.account_id,
                 source.owner_space, source.agent_id, source.session_id,
                 source.hook_type, source.event_time, source.content,
                 source.abstract, source.overview)
            """,
            values,
        )
        return cursor.rowcount > 0, None

    def upsert_trace_session(self, cursor: Any, values: tuple[Any, ...]) -> str | None:
        cursor.execute(
            """
            MERGE INTO trace_sessions target
            USING (
                SELECT %s::varchar AS turn_id, %s::varchar AS uri,
                       %s::varchar AS account_id, %s::varchar AS owner_space,
                       %s::varchar AS agent_id, %s::varchar AS session_id,
                       %s::timestamptz AS started_at,
                       %s::timestamptz AS ended_at,
                       %s::integer AS event_count, %s::text AS abstract,
                       %s::text AS overview, %s::jsonb AS content,
                       %s::jsonb AS metadata, %s::bigint AS stop_event_index,
                       %s::bigint AS prev_stop_event_index
            ) source
            ON (target.account_id = source.account_id
                AND target.turn_id = source.turn_id)
            WHEN MATCHED THEN UPDATE SET
                ended_at = source.ended_at,
                event_count = source.event_count,
                abstract = source.abstract,
                overview = source.overview,
                content = source.content,
                metadata = source.metadata,
                status = 'finalized',
                updated_at = NOW()
            WHEN NOT MATCHED THEN INSERT
                (turn_id, uri, account_id, owner_space, agent_id, session_id,
                 started_at, ended_at, event_count, abstract, overview,
                 content, metadata, status, stop_event_index,
                 prev_stop_event_index)
            VALUES
                (source.turn_id, source.uri, source.account_id,
                 source.owner_space, source.agent_id, source.session_id,
                 source.started_at, source.ended_at, source.event_count,
                 source.abstract, source.overview, source.content,
                 source.metadata, 'finalized', source.stop_event_index,
                 source.prev_stop_event_index)
            """,
            values,
        )
        return None

    def ensure_skill_candidate(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            MERGE INTO skill_candidates target
            USING (
                SELECT %s::varchar AS candidate_id,
                       %s::varchar AS account_id,
                       %s::varchar AS agent_id
            ) source
            ON (target.account_id = source.account_id
                AND target.candidate_id = source.candidate_id)
            WHEN NOT MATCHED THEN INSERT
                (candidate_id, account_id, agent_id, state)
            VALUES
                (source.candidate_id, source.account_id,
                 source.agent_id, 'pending')
            """,
            values,
        )

    def ensure_skill_candidate_evidence(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            MERGE INTO skill_candidate_evidence target
            USING (
                SELECT %s::varchar AS account_id,
                       %s::varchar AS candidate_id,
                       %s::varchar AS evidence_uri,
                       %s::varchar AS session_id
            ) source
            ON (target.account_id = source.account_id
                AND target.candidate_id = source.candidate_id
                AND target.evidence_uri = source.evidence_uri)
            WHEN NOT MATCHED THEN INSERT
                (account_id, candidate_id, evidence_uri,
                 evidence_type, session_id)
            VALUES
                (source.account_id, source.candidate_id, source.evidence_uri,
                 'trace', source.session_id)
            """,
            values,
        )

    def touch_skill_work_account(self, cursor: Any, account_id: str) -> None:
        cursor.execute(
            """
            MERGE INTO skill_work_accounts target
            USING (SELECT %s::varchar AS account_id) source
            ON (target.account_id = source.account_id)
            WHEN MATCHED THEN UPDATE SET updated_at = NOW()
            WHEN NOT MATCHED THEN INSERT (account_id, updated_at)
            VALUES (source.account_id, NOW())
            """,
            (account_id,),
        )

    def insert_skill_example_evidence(self, cursor: Any, values: tuple[Any, ...]) -> None:
        cursor.execute(
            """
            MERGE INTO skill_example_evidence target
            USING (
                SELECT candidate.account_id, %s AS skill_uri,
                       item->>'example_id' AS example_id,
                       item->>'example_hash' AS example_hash,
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
            ) source
            ON (target.account_id = source.account_id
                AND target.skill_uri = source.skill_uri
                AND target.example_id = source.example_id
                AND target.example_hash = source.example_hash
                AND target.evidence_uri = source.evidence_uri)
            WHEN NOT MATCHED THEN INSERT
                (account_id, skill_uri, example_id, example_hash,
                 evidence_uri, session_id)
            VALUES
                (source.account_id, source.skill_uri, source.example_id,
                 source.example_hash, source.evidence_uri, source.session_id)
            """,
            values,
        )

    def _execute_billing_merge(
        self,
        cursor: Any,
        sql: str,
        values: tuple[Any, ...],
        *,
        max_attempts: int = 3,
    ) -> int:
        conn = getattr(cursor, "connection", None)
        use_savepoint = (
            conn is None
            or not self.driver.get_autocommit(conn)
            or not self.driver.is_idle_transaction(conn)
            or bool(getattr(conn, "_in_tx", False))
        )
        for attempt in range(max_attempts):
            savepoint = f"og_billing_merge_{uuid4().hex}" if use_savepoint else None
            if savepoint is not None:
                cursor.execute(f"SAVEPOINT {savepoint}")
            try:
                cursor.execute(sql, values)
                rowcount = int(getattr(cursor, "rowcount", 0) or 0)
            except Exception as exc:
                retry = self.driver.is_unique_violation(exc) and attempt + 1 < max_attempts
                if savepoint is not None:
                    if retry:
                        cursor.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                        cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
                        continue
                    try:
                        cursor.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                        cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
                    except Exception:
                        pass
                elif retry:
                    continue
                raise
            if savepoint is not None:
                cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
            return rowcount
        return 0

    def insert_billing_credit_event(self, cursor: Any, values: tuple[Any, ...]) -> bool:
        return self._execute_billing_merge(
            cursor,
            """
            MERGE INTO billing_credit_events target
            USING (
                SELECT %s::varchar AS event_id, %s::varchar AS idempotency_key, %s::timestamptz AS occurred_at,
                       %s::varchar AS account_id, %s::varchar AS user_id, %s::varchar AS agent_id,
                       %s::varchar AS session_id, %s::varchar AS trace_id, %s::varchar AS transport,
                       %s::varchar AS stage, %s::varchar AS meter_key, %s::varchar AS billing_mode,
                       %s::bigint AS input_units, %s::varchar AS unit_name, %s::bigint AS milli_credits,
                       %s::integer AS rate_card_version, %s::jsonb AS metadata
            ) source ON (target.account_id = source.account_id AND target.idempotency_key = source.idempotency_key)
            WHEN NOT MATCHED THEN INSERT
                (event_id, idempotency_key, occurred_at, account_id, user_id, agent_id, session_id,
                 trace_id, transport, stage, meter_key, billing_mode, input_units, unit_name,
                 milli_credits, rate_card_version, metadata)
            VALUES
                (source.event_id, source.idempotency_key, source.occurred_at, source.account_id, source.user_id,
                 source.agent_id, source.session_id, source.trace_id, source.transport, source.stage,
                 source.meter_key, source.billing_mode, source.input_units, source.unit_name,
                 source.milli_credits, source.rate_card_version, source.metadata)
            """,
            values,
        ) > 0

    def insert_billing_internal_cost_event(self, cursor: Any, values: tuple[Any, ...]) -> bool:
        return self._execute_billing_merge(
            cursor,
            """
            MERGE INTO billing_internal_cost_events target
            USING (
                SELECT %s::varchar AS event_id, %s::varchar AS idempotency_key, %s::timestamptz AS occurred_at,
                       %s::varchar AS account_id, %s::varchar AS user_id, %s::varchar AS agent_id,
                       %s::varchar AS session_id, %s::varchar AS trace_id, %s::varchar AS stage,
                       %s::varchar AS provider, %s::varchar AS model, %s::varchar AS token_kind,
                       %s::bigint AS tokens, %s::boolean AS local_cache_hit, %s::boolean AS estimated,
                       %s::bigint AS internal_cost_micros, %s::varchar AS currency,
                       %s::integer AS rate_card_version, %s::jsonb AS metadata
            ) source ON (target.account_id = source.account_id AND target.idempotency_key = source.idempotency_key)
            WHEN NOT MATCHED THEN INSERT
                (event_id, idempotency_key, occurred_at, account_id, user_id, agent_id, session_id, trace_id,
                 stage, provider, model, token_kind, tokens, local_cache_hit, estimated,
                 internal_cost_micros, currency, rate_card_version, metadata)
            VALUES
                (source.event_id, source.idempotency_key, source.occurred_at, source.account_id, source.user_id,
                 source.agent_id, source.session_id, source.trace_id, source.stage, source.provider,
                 source.model, source.token_kind, source.tokens, source.local_cache_hit, source.estimated,
                 source.internal_cost_micros, source.currency, source.rate_card_version, source.metadata)
            """,
            values,
        ) > 0

    def upsert_billing_usage_rollup(self, cursor: Any, values: tuple[Any, ...]) -> None:
        # Control characters cannot occur in tenant identities. Only A-mode
        # empty identities become SQL NULL. Both live and rebuilt deltas use this MERGE.
        self._execute_billing_merge(
            cursor,
            """
            MERGE INTO billing_usage_rollups target
            USING (
                SELECT %s::timestamptz AS bucket_start, %s::varchar AS granularity, %s::varchar AS account_id,
                       coalesce(%s::varchar, chr(1)) AS user_id, coalesce(%s::varchar, chr(1)) AS agent_id, %s::varchar AS stage,
                       %s::varchar AS meter_key, %s::bigint AS event_count, %s::bigint AS total_input_units,
                       %s::bigint AS total_milli_credits, %s::bigint AS internal_cost_micros
            ) source ON (
                target.bucket_start = source.bucket_start AND target.granularity = source.granularity
                AND target.account_id = source.account_id AND target.user_id = source.user_id
                AND target.agent_id = source.agent_id AND target.stage = source.stage
                AND target.meter_key = source.meter_key
            )
            WHEN MATCHED THEN UPDATE SET
                event_count = target.event_count + source.event_count,
                total_input_units = target.total_input_units + source.total_input_units,
                total_milli_credits = target.total_milli_credits + source.total_milli_credits,
                internal_cost_micros = target.internal_cost_micros + source.internal_cost_micros,
                updated_at = NOW()
            WHEN NOT MATCHED THEN INSERT
                (bucket_start, granularity, account_id, user_id, agent_id, stage, meter_key,
                 event_count, total_input_units, total_milli_credits, internal_cost_micros, updated_at)
            VALUES
                (source.bucket_start, source.granularity, source.account_id, source.user_id, source.agent_id,
                 source.stage, source.meter_key, source.event_count, source.total_input_units,
                 source.total_milli_credits, source.internal_cost_micros, NOW())
            """,
            values,
        )

    def upsert_billing_storage_snapshot(self, cursor: Any, values: tuple[Any, ...]) -> None:
        self._execute_billing_merge(
            cursor,
            """
            MERGE INTO billing_storage_snapshots target
            USING (
                SELECT %s::timestamptz AS snapshot_hour, %s::varchar AS account_id, %s::varchar AS owner_space,
                       %s::varchar AS resource_type, %s::bigint AS object_count, %s::bigint AS logical_bytes,
                       %s::bigint AS estimated_index_bytes, %s::bigint AS milli_credits, %s::timestamptz AS created_at
            ) source ON (
                target.snapshot_hour = source.snapshot_hour AND target.account_id = source.account_id
                AND target.owner_space = source.owner_space AND target.resource_type = source.resource_type
            )
            WHEN MATCHED THEN UPDATE SET
                object_count = source.object_count, logical_bytes = source.logical_bytes,
                estimated_index_bytes = source.estimated_index_bytes, milli_credits = source.milli_credits
            WHEN NOT MATCHED THEN INSERT
                (snapshot_hour, account_id, owner_space, resource_type, object_count,
                 logical_bytes, estimated_index_bytes, milli_credits, created_at)
            VALUES
                (source.snapshot_hour, source.account_id, source.owner_space, source.resource_type,
                 source.object_count, source.logical_bytes, source.estimated_index_bytes,
                 source.milli_credits, source.created_at)
            """,
            values,
        )

    def upsert_billing_rate_card(self, cursor: Any, values: tuple[Any, ...]) -> None:
        self._execute_billing_merge(
            cursor,
            """
            MERGE INTO billing_rate_cards target
            USING (
                SELECT %s::varchar AS rate_card_id, %s::integer AS version, %s::varchar AS card_kind,
                       %s::varchar AS meter_key, %s::varchar AS match_provider, %s::varchar AS match_model,
                       %s::bigint AS base_milli_credits, %s::bigint AS unit_step, %s::bigint AS step_milli_credits,
                       %s::bigint AS internal_cost_micros, %s::varchar AS currency, %s::varchar AS metric,
                       %s::varchar AS label, %s::boolean AS quota_exempt, %s::integer AS pricing_version,
                       %s::timestamptz AS effective_from, %s::timestamptz AS effective_to
            ) source ON (
                target.rate_card_id = source.rate_card_id AND target.version = source.version
                AND target.card_kind = source.card_kind AND target.meter_key = source.meter_key
                AND target.match_provider = source.match_provider AND target.match_model = source.match_model
            )
            WHEN MATCHED THEN UPDATE SET
                base_milli_credits = source.base_milli_credits, unit_step = source.unit_step,
                step_milli_credits = source.step_milli_credits, internal_cost_micros = source.internal_cost_micros,
                currency = source.currency, metric = source.metric, label = source.label, quota_exempt = source.quota_exempt,
                pricing_version = source.pricing_version, effective_from = source.effective_from, effective_to = source.effective_to
            WHEN NOT MATCHED THEN INSERT
                (rate_card_id, version, card_kind, meter_key, match_provider, match_model, base_milli_credits,
                 unit_step, step_milli_credits, internal_cost_micros, currency, metric, label, quota_exempt, pricing_version, effective_from, effective_to)
            VALUES
                (source.rate_card_id, source.version, source.card_kind, source.meter_key, source.match_provider,
                 source.match_model, source.base_milli_credits, source.unit_step, source.step_milli_credits,
                 source.internal_cost_micros, source.currency, source.metric, source.label, source.quota_exempt,
                 source.pricing_version, source.effective_from, source.effective_to)
            """,
            values,
        )

    def upsert_billing_plan(self, cursor: Any, values: tuple[Any, ...]) -> None:
        self._execute_billing_merge(
            cursor,
            """
            MERGE INTO billing_plans target
            USING (
                SELECT %s::varchar AS plan_id, %s::varchar AS name, %s::varchar AS billing_mode,
                       %s::bigint AS monthly_milli_credits, %s::varchar AS rate_card_id,
                       %s::jsonb AS quota_policy, %s::boolean AS is_active, %s::timestamptz AS created_at
            ) source ON (target.plan_id = source.plan_id)
            WHEN MATCHED THEN UPDATE SET
                name = source.name, billing_mode = source.billing_mode,
                monthly_milli_credits = source.monthly_milli_credits, rate_card_id = source.rate_card_id,
                quota_policy = source.quota_policy, is_active = source.is_active
            WHEN NOT MATCHED THEN INSERT
                (plan_id, name, billing_mode, monthly_milli_credits,
                 rate_card_id, quota_policy, is_active, created_at)
            VALUES
                (source.plan_id, source.name, source.billing_mode, source.monthly_milli_credits,
                 source.rate_card_id, source.quota_policy, source.is_active, source.created_at)
            """,
            values,
        )

    def upsert_billing_subscription(self, cursor: Any, values: tuple[Any, ...]) -> None:
        self._execute_billing_merge(
            cursor,
            """
            MERGE INTO billing_account_subscriptions target
            USING (
                SELECT %s::varchar AS account_id, %s::varchar AS plan_id, %s::varchar AS billing_mode,
                       %s::varchar AS status, CAST(%s AS BIGINT) AS milli_credit_balance,
                       %s::integer AS alert_threshold_pct, %s::jsonb AS quota_overrides, %s::varchar AS webhook_url
            ) source ON (target.account_id = source.account_id)
            WHEN MATCHED THEN UPDATE SET
                plan_id = source.plan_id, billing_mode = source.billing_mode, status = source.status,
                milli_credit_balance = source.milli_credit_balance, alert_threshold_pct = source.alert_threshold_pct,
                quota_overrides = source.quota_overrides, webhook_url = source.webhook_url, updated_at = NOW()
            WHEN NOT MATCHED THEN INSERT
                (account_id, plan_id, billing_mode, status, milli_credit_balance,
                 alert_threshold_pct, quota_overrides, webhook_url, updated_at)
            VALUES
                (source.account_id, source.plan_id, source.billing_mode, source.status, source.milli_credit_balance,
                 source.alert_threshold_pct, source.quota_overrides, source.webhook_url, NOW())
            """,
            values,
        )

    def insert_billing_ledger_entry(self, cursor: Any, values: tuple[Any, ...]) -> bool:
        return self._execute_billing_merge(
            cursor,
            """
            MERGE INTO billing_credit_ledger target
            USING (
                SELECT %s::varchar AS ledger_id, %s::varchar AS account_id, %s::varchar AS idempotency_key,
                       %s::varchar AS entry_type, CAST(%s AS BIGINT) AS delta_milli_credits,
                       CAST(%s AS BIGINT) AS balance_after,
                       %s::varchar AS ref_type, %s::varchar AS ref_id, %s::text AS note, %s::timestamptz AS created_at
            ) source ON (target.account_id = source.account_id AND target.idempotency_key = source.idempotency_key)
            WHEN NOT MATCHED THEN INSERT
                (ledger_id, account_id, idempotency_key, entry_type, delta_milli_credits,
                 balance_after, ref_type, ref_id, note, created_at)
            VALUES
                (source.ledger_id, source.account_id, source.idempotency_key, source.entry_type,
                 source.delta_milli_credits, source.balance_after, source.ref_type, source.ref_id,
                 source.note, source.created_at)
            """,
            values,
        ) > 0

    def touch_billing_account(self, cursor: Any, account_id: str) -> None:
        self._execute_billing_merge(
            cursor,
            """
            MERGE INTO billing_known_accounts target
            USING (SELECT %s::varchar AS account_id) source
            ON (target.account_id = source.account_id)
            WHEN NOT MATCHED THEN INSERT (account_id, updated_at)
            VALUES (source.account_id, NOW())
            """,
            (account_id,),
        )
