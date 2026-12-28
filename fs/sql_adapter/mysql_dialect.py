"""MySQL 8.0.17+ SQL-storage dialect."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from fs.sql_adapter.dialect import MYSQL, DialectCapabilities, SQLDialect, SchemaTarget, ToolResultArtifactInsert
from fs.sql_adapter.driver import _close_quietly, decode_json_value
from fs.sql_adapter.pool import mark_connection_unusable
from fs.sql_adapter.schema import ACTIVE_SESSION_SCHEMA_INIT_WAIT_SECONDS, apply_mysql_schema

_MYSQL_SCHEMA_SQL, _MYSQL_PROBE_TIMEOUT_SECONDS, _MYSQL_DUP_ENTRY_ERRNO, _XACT_LOCK_SLOT_COUNT = (Path(__file__).parent / "db_schema_mysql.sql").read_text(encoding="utf-8"), 3.0, 1062, 4096
_XACT_LOCKS_DDL = _MYSQL_SCHEMA_SQL.split("-- BEGIN TRANSACTION LOCKS", 1)[1].split("-- END TRANSACTION LOCKS", 1)[0]
_OWNER_SPACE_TABLES = frozenset({"context_nodes", "trace_events", "trace_sessions"})
_FEEDBACK_NULLABLE_COLUMNS = {
    ("feedback_log", "session_id"): "VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL",
    ("feedback_log", "run_id"): "VARCHAR(191) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL",
    ("feedback_revocations", "session_id"): "VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NULL",
}
_HEX_DIGITS_SQL = " UNION ALL ".join(f"SELECT {i} AS n" for i in range(16))
_SEED_XACT_LOCKS_SQL = f"INSERT IGNORE INTO ogmem_xact_locks (lock_key) SELECT a.n + b.n * 16 + c.n * 256 FROM ({_HEX_DIGITS_SQL}) a CROSS JOIN ({_HEX_DIGITS_SQL}) b CROSS JOIN ({_HEX_DIGITS_SQL}) c"
_SAFE_MYSQL_JSON_KEY_RE, _MYSQL_VERSION_RE = re.compile(r"^[A-Za-z0-9_.:-]+$"), re.compile(r"^(\d+)\.(\d+)\.(\d+)")
_MYSQL_UNIT_MAP = {k: v for ks, v in ((("microsecond", "microseconds"), ("MICROSECOND", 1)), (("millisecond", "milliseconds"), ("MICROSECOND", 1000)), (("second", "seconds"), ("SECOND", 1)), (("minute", "minutes"), ("MINUTE", 1)), (("hour", "hours"), ("HOUR", 1)), (("day", "days"), ("DAY", 1)), (("week", "weeks"), ("WEEK", 1)), (("month", "months"), ("MONTH", 1)), (("year", "years"), ("YEAR", 1))) for k in ks}
def _mysql_json_path_sql(*keys: str) -> str:
    if not keys:
        raise ValueError("at least one JSON key is required")
    return ("'$" + "".join(f'."{k}"' for k in keys) + "'") if all(_SAFE_MYSQL_JSON_KEY_RE.fullmatch(k) for k in keys) else f"CONVERT(X'{('$' + ''.join('.' + json.dumps(k, ensure_ascii=False) for k in keys)).encode('utf-8').hex()}' USING utf8mb4)"
def _mysql_dynamic_json_path_sql(key_expr: str) -> str: return f"CONCAT('$.', JSON_QUOTE({key_expr}))"
def _escape_like_literal(value: str) -> str: return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")
def _effective_probe_timeout(current: Any, cap: float = _MYSQL_PROBE_TIMEOUT_SECONDS) -> float: return min(float(current), float(cap)) if isinstance(current, (int, float)) and not isinstance(current, bool) and current > 0 else float(cap)
def _mysql_errno(exc: BaseException) -> int | None: return args[0] if (args := getattr(exc, "args", ())) and type(args[0]) is int else None
def _xact_lock_slot(lock_key: int) -> int: return int(lock_key) & (_XACT_LOCK_SLOT_COUNT - 1)
def _session_lock_name(lock_key: int) -> str: return f"ogmem:{lock_key}"
def _mysql_interval_expr(amount: int, unit: str) -> str:
    if isinstance(amount, bool):
        raise ValueError(f"Invalid SQL interval amount: {amount!r}")
    if (spec := _MYSQL_UNIT_MAP.get(str(unit).strip().casefold())) is None:
        raise ValueError(f"Unsupported SQL interval unit: {unit!r}")
    return f"INTERVAL {int(amount) * spec[1]} {spec[0]}"
def _execute_insert_ignore_dup(cursor: Any, sql: str, params: tuple[Any, ...] | dict[str, Any]) -> bool:
    try:
        cursor.execute(sql, params)
        return cursor.rowcount > 0
    except Exception as exc:
        if _mysql_errno(exc) == _MYSQL_DUP_ENTRY_ERRNO:
            return False
        raise
class SchemaLockTimeoutError(TimeoutError, RuntimeError):
    """Timed out waiting for a MySQL named schema lock."""
class MySQLDialect(SQLDialect):
    """Complete MySQL 8.0.17+ dialect implementation using PyMySQL."""
    null_safe_equal_operator = "<=>"
    name, driver_name, migration_admin_query, supports_batch_claim, lock_timeout_parameter = MYSQL, "pymysql", None, False, None
    capabilities = DialectCapabilities(False, False, False, False, False, False, False, False, _XACT_LOCK_SLOT_COUNT, None)
    def _adapt_mysql_json(self, value: Any) -> Any: return value if value is None or isinstance(value, str) else self.driver.adapt_json(getattr(value, "adapted", value))
    def _require_idle_for_ddl(self, conn: Any) -> None:
        if conn is not None and not self.driver.is_idle_transaction(conn):
            raise RuntimeError("Schema initialization for mysql requires an idle connection (DDL causes an implicit commit)")
    def _widen_owner_space_columns(self, cursor: Any) -> None:
        cursor.execute("SELECT table_name FROM information_schema.columns WHERE table_schema = DATABASE() AND table_name IN ('context_nodes', 'trace_events', 'trace_sessions') AND column_name = 'owner_space' AND CHARACTER_MAXIMUM_LENGTH < 191")
        for row in list(cursor.fetchall() or ()):
            if row and (tbl := str(row[0])) in _OWNER_SPACE_TABLES:
                cursor.execute(f"ALTER TABLE {tbl} MODIFY COLUMN owner_space VARCHAR(191) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL")
    def _migrate_feedback_nullable_columns(self, cursor: Any) -> None:
        targets = ", ".join(f"('{tbl}', '{col}')" for tbl, col in _FEEDBACK_NULLABLE_COLUMNS)
        cursor.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            f"WHERE table_schema = DATABASE() AND (table_name, column_name) IN ({targets}) AND is_nullable = 'NO'"
        )
        for row in list(cursor.fetchall() or ()):
            if row and len(row) >= 2 and (spec := _FEEDBACK_NULLABLE_COLUMNS.get((str(row[0]), str(row[1])))) is not None:
                cursor.execute(f"ALTER TABLE {row[0]} MODIFY COLUMN {row[1]} {spec}")
    def _ensure_audit_index(self, cursor: Any, name="idx_cp_audit_account_action_result_ts", columns="account_id, action, result, timestamp") -> None:
        if self._fetch_one(cursor, """SELECT 1 FROM information_schema.statistics
                WHERE table_schema=DATABASE() AND table_name='cp_audit_logs'
                AND index_name=%s LIMIT 1""", (name,)):
            return
        try:
            cursor.execute(f"CREATE INDEX {name} ON cp_audit_logs ({columns})")
        except Exception as exc:
            # Full and control-plane initializers use distinct named locks.
            if _mysql_errno(exc) != 1061:
                raise

    def _run_locked_ddl(
        self, cursor: Any, lock_name: str, ddl: str, *,
        migrate_owner_space: bool = False, migrate_feedback_columns: bool = False,
    ) -> None:
        from fs.sql_adapter.session_mutation import active_session_guard
        self._require_idle_for_ddl(conn := getattr(cursor, "connection", None))
        wait = max(1, int(ACTIVE_SESSION_SCHEMA_INIT_WAIT_SECONDS)) if active_session_guard() is not None else 30
        try:
            row = self._fetch_one(cursor, f"SELECT GET_LOCK(%s, {wait})", (lock_name,))
            if not row or row[0] not in (0, 1):
                raise RuntimeError(f"Failed to acquire MySQL schema lock {lock_name!r}")
        except BaseException as exc:
            mark_connection_unusable(exc, "get_lock")
            if hasattr(conn, "__dict__"):
                mark_connection_unusable(conn, "get_lock")
            raise
        if row[0] == 0:
            raise SchemaLockTimeoutError(f"Timed out waiting for MySQL schema lock {lock_name!r}")
        failure = None
        try:
            apply_mysql_schema(cursor, ddl)
            if migrate_owner_space:
                self._widen_owner_space_columns(cursor)
            if migrate_feedback_columns:
                self._migrate_feedback_nullable_columns(cursor)
            self._ensure_audit_index(cursor)
            self._ensure_audit_index(cursor, "idx_cp_audit_account_lifecycle_rev", "account_id, lifecycle_rev")
            cursor.execute(_SEED_XACT_LOCKS_SQL)
            if conn is not None and not self.driver.get_autocommit(conn) and callable(getattr(conn, "commit", None)):
                conn.commit()
        except BaseException as exc:
            failure = exc
            raise
        finally:
            try:
                released = self._fetch_one(cursor, "SELECT RELEASE_LOCK(%s)", (lock_name,))
                if not released or released[0] != 1:
                    raise RuntimeError(f"Failed to release MySQL schema lock {lock_name!r}")
            except BaseException as cleanup:
                mark_connection_unusable(failure if failure is not None else cleanup, "release_lock")
                if hasattr(conn, "__dict__"):
                    mark_connection_unusable(conn, "release_lock")
                if failure is None:
                    raise
    def apply_control_plane_schema(self, conn: Any, schema_sql: str) -> None:
        del schema_sql
        self._require_idle_for_ddl(conn)
        with conn.cursor() as cur:
            self.validate_connection(cur)
            cp_ddl = _MYSQL_SCHEMA_SQL.split("-- BEGIN CONTROL PLANE", 1)[1].split("-- END CONTROL PLANE", 1)[0]
            self._run_locked_ddl(cur, "ogmem:cp_schema_init", _XACT_LOCKS_DDL + cp_ddl)
        conn.commit()
    def schema_target(self, conn: Any, raw: Any, *, in_transaction: bool) -> SchemaTarget | None:
        del in_transaction
        with conn.cursor() as cur:
            row = self._fetch_one(cur, "SELECT @@hostname, @@port, DATABASE(), CURRENT_USER()")
        if not row or len(row) != 4 or not row[2] or not row[3]:
            return None
        host, port, database, role = row
        socket = getattr(raw, "unix_socket", None)
        if isinstance(socket, str) and socket:
            endpoint = ("unix", socket, int(port or 0))
        else:
            number = int(port) if port not in (None, "") else int(getattr(raw, "port", 3306))
            endpoint = ("tcp", str(host or getattr(raw, "host", "")), number)
        key = (self.name, endpoint, str(database), str(role))
        return SchemaTarget(key, key)

    def validate_connection(self, cursor: Any) -> None:
        if not (version := str(row[0] if (row := self._fetch_one(cursor, "SELECT VERSION()")) else "").strip()):
            raise RuntimeError("MySQL server version could not be determined")
        if "mariadb" in version.casefold() or not (m := _MYSQL_VERSION_RE.match(version)) or tuple(int(p) for p in m.groups()) < (8, 0, 17):
            raise RuntimeError(f"oGMemory MySQL storage requires MySQL 8.0.17+ (detected {version})")
    def is_connection_alive(self, conn: Any) -> bool:
        if self.driver.is_closed(conn):
            return False
        saved, sock, sec = tuple((a, getattr(conn, a)) for a in ("_read_timeout", "_write_timeout") if hasattr(conn, a)), getattr(conn, "_sock", None), float(_MYSQL_PROBE_TIMEOUT_SECONDS)
        prev_t = sock.gettimeout() if (sock is not None and callable(getattr(sock, "gettimeout", None)) and callable(getattr(sock, "settimeout", None))) else False
        restore_sock = prev_t is None or (isinstance(prev_t, (int, float)) and not isinstance(prev_t, bool))
        try:
            for attr, prev in saved:
                setattr(conn, attr, _effective_probe_timeout(prev, sec))
            if restore_sock:
                sock.settimeout(_effective_probe_timeout(prev_t, sec))
            with conn.cursor() as cur:
                self._fetch_one(cur, f"SELECT /*+ MAX_EXECUTION_TIME({max(1, int(sec * 1000))}) */ 1")
            return conn.rollback() or True
        except Exception:
            return _close_quietly(conn) or False
        finally:
            if not self.driver.is_closed(conn):
                for attr, prev in saved:
                    setattr(conn, attr, prev)
                with suppress(Exception):
                    if restore_sock:
                        sock.settimeout(prev_t)
    def bind_tenant(self, conn: Any, account_id: str) -> None: del conn, account_id
    def prepare_schema(self, schema_sql: str) -> str: return _MYSQL_SCHEMA_SQL
    def apply_schema(self, cursor: Any, schema_sql: str) -> None:
        self._run_locked_ddl(
            cursor, "ogmem:schema_init", _MYSQL_SCHEMA_SQL,
            migrate_owner_space=True, migrate_feedback_columns=True,
        )
    def set_statement_timeout(self, cursor: Any, timeout_ms: int) -> None:
        with suppress(Exception):
            cursor.execute("SET SESSION max_execution_time = %s", (max(1, int(timeout_ms)),))
    @contextmanager
    def statement_timeout(self, cursor: Any, timeout_ms: int) -> Iterator[None]:
        prev: int | None = None
        with suppress(Exception):
            prev = int(row[0]) if (row := self._fetch_one(cursor, "SELECT @@SESSION.max_execution_time")) is not None and row[0] is not None else None
        self.set_statement_timeout(cursor, timeout_ms)
        try:
            yield
        finally:
            with suppress(Exception):
                if prev is not None:
                    cursor.execute("SET SESSION max_execution_time = %s", (max(0, prev),))
    @staticmethod
    def xact_lock_slot(lock_key: int) -> int: return _xact_lock_slot(lock_key)
    def _lock_xact_slot(self, cursor: Any, lock_key: int, *, nowait: bool) -> bool:
        try:
            if self._fetch_one(cursor, "SELECT lock_key FROM ogmem_xact_locks WHERE lock_key = %s FOR UPDATE" + (" NOWAIT" if nowait else ""), (slot := self.xact_lock_slot(lock_key),)) is not None:
                return True
        except Exception as exc:
            if nowait and self.driver.is_lock_nowait_error(exc):
                return False
            raise
        raise RuntimeError(f"MySQL xact lock slot {slot} is missing; initialize schema with apply_schema() first")
    def acquire_xact_lock(self, cursor: Any, lock_key: int) -> None: self._lock_xact_slot(cursor, lock_key, nowait=False)
    def try_xact_lock(self, cursor: Any, lock_key: int) -> bool: return self._lock_xact_slot(cursor, lock_key, nowait=True)
    def _fetch_one(self, cursor: Any, sql: str, params: tuple[Any, ...] | None = None) -> Any:
        cursor.execute(sql) if params is None else cursor.execute(sql, params)
        return cursor.fetchone()
    def _exec_rowcount(self, cursor: Any, sql: str, params: tuple[Any, ...]) -> int:
        cursor.execute(sql, params)
        return int(cursor.rowcount)
    def try_session_lock(self, cursor: Any, lock_key: int) -> bool: return bool((row := self._fetch_one(cursor, "SELECT GET_LOCK(%s, 0)", (_session_lock_name(lock_key),))) and row[0] == 1)
    def release_session_lock(self, cursor: Any, lock_key: int) -> None: self._fetch_one(cursor, "SELECT RELEASE_LOCK(%s)", (_session_lock_name(lock_key),))
    def verify_session_lock(self, cursor: Any, lock_key: int) -> bool: return bool((row := self._fetch_one(cursor, "SELECT IS_USED_LOCK(%s) = CONNECTION_ID()", (_session_lock_name(lock_key),))) and row[0])
    def quote_ident(self, identifier: str) -> str: return "`" + identifier.replace("`", "``") + "`"
    def now_sql(self) -> str: return "NOW(6)"
    def json_text_cast(self, column: str) -> str: return f"CAST({column} AS CHAR)"
    def cast_int(self, expr: str) -> str: return f"CAST({expr} AS SIGNED)"
    def timestamp_null_check(self, placeholder: str = "%s") -> str: return f"{placeholder} IS NULL"
    def interval_seconds_ago(self, placeholder: str = "%s") -> str: return f"TIMESTAMPADD(MICROSECOND, -CAST(({placeholder}) * 1000000 AS SIGNED), NOW(6))"
    def interval_seconds_ahead(self, placeholder: str = "%s") -> str: return f"TIMESTAMPADD(MICROSECOND, CAST(({placeholder}) * 1000000 AS SIGNED), NOW(6))"
    def fixed_interval_ago(self, amount: int, unit: str) -> str: return f"DATE_SUB(NOW(6), {_mysql_interval_expr(amount, unit)})"
    def fixed_interval_ahead(self, amount: int, unit: str) -> str: return f"DATE_ADD(NOW(6), {_mysql_interval_expr(amount, unit)})"
    def epoch_diff_from_now(self, timestamp_expr: str) -> str: return f"(TIMESTAMPDIFF(MICROSECOND, NOW(6), {timestamp_expr}) / 1000000.0)"
    def from_unixtime(self, placeholder: str = "%s") -> str: return f"FROM_UNIXTIME({placeholder})"
    def order_nulls_last(self, expr: str) -> str: return f"({expr} IS NULL) ASC, {expr} ASC"
    def count_where(self, condition: str) -> str: return f"COALESCE(SUM(CASE WHEN {condition} THEN 1 ELSE 0 END), 0)"
    def concat_lines(self, *cols: str) -> str: return f"CONCAT_WS(CHAR(10 USING utf8mb4), {', '.join(cols)})"
    def utf8_byte_slice(self, column: str) -> tuple[str, str]: return f"SUBSTRING(CONVERT({column} USING binary), %s, %s)", f"OCTET_LENGTH({column})"
    def format_limit_lock(self, limit_placeholder: str = "%s", *, lock_clause: str = "FOR UPDATE") -> str: return f"LIMIT {limit_placeholder} {lock_clause}" if lock_clause else f"LIMIT {limit_placeholder}"
    def bool_or_sql(self, expr: str) -> str: return f"(MAX(CASE WHEN {expr} THEN 1 ELSE 0 END) = 1)"
    def json_array_length_sql(self, expr: str) -> str: return f"JSON_LENGTH({expr})"
    def json_is_array_sql(self, expr: str) -> str: return f"JSON_TYPE({expr}) = 'ARRAY'"
    def finite_weight_condition(self, column: str = "weight") -> str: return f"{column} IS NOT NULL"
    def json_extract_key_param(self, column: str, key_placeholder: str = "%s") -> str: return f"JSON_EXTRACT({column}, {_mysql_dynamic_json_path_sql(key_placeholder)})"
    def json_set_path(self, column: str, key: str, value_placeholder: str = "%s") -> str: return f"JSON_SET(COALESCE({column}, JSON_OBJECT()), {_mysql_json_path_sql(key)}, CAST({value_placeholder} AS JSON))"
    def json_remove_key(self, column: str, key: str) -> str: return f"JSON_REMOVE(COALESCE({column}, JSON_OBJECT()), {_mysql_json_path_sql(key)})"
    def json_has_key(self, column: str, key: str) -> str: return f"JSON_CONTAINS_PATH(COALESCE({column}, JSON_OBJECT()), 'one', {_mysql_json_path_sql(key)})"
    def json_contains(self, column: str, value_placeholder: str = "%s") -> str: return f"JSON_CONTAINS({column}, CAST({value_placeholder} AS JSON))"
    def active_graph_projection_batch_key_sql(self) -> str: return "@ogmem_graph_projection_batch_key"
    def notify_outbox(self, cursor: Any, channel: str, payload: str) -> None: del cursor, channel, payload
    def in_clause(self, column: str, values: Sequence[Any]) -> tuple[str, tuple[Any, ...]]: return ("1 = 0", ()) if not (items := list(values)) else (f"{column} IN ({', '.join(['%s'] * len(items))})", tuple(items))
    def not_in_clause(self, column: str, values: Sequence[Any]) -> tuple[str, tuple[Any, ...]]: return ("1 = 1", ()) if not (items := list(values)) else (f"{column} NOT IN ({', '.join(['%s'] * len(items))})", tuple(items))
    def tuple_in_clause(self, columns: Sequence[str], rows: Sequence[tuple[Any, ...]]) -> tuple[str, tuple[Any, ...]]:
        if not (col_list := list(columns)):
            raise ValueError("at least one column is required for tuple_in_clause")
        if not (items := [tuple(row) for row in rows]):
            return "1 = 0", ()
        if any(len(row) != (width := len(col_list)) for row in items):
            raise ValueError("all rows in tuple_in_clause must match the column count")
        return f"({', '.join(col_list)}) IN ({', '.join(['(' + ', '.join(['%s'] * width) + ')'] * len(items))})", tuple(v for item in items for v in item)
    def json_extract_text(self, column: str, *keys: str) -> str: return f"(CASE WHEN JSON_TYPE(JSON_EXTRACT({column}, {(p := _mysql_json_path_sql(*keys))})) = 'NULL' THEN NULL ELSE JSON_UNQUOTE(JSON_EXTRACT({column}, {p})) COLLATE utf8mb4_0900_bin END)"
    def json_merge_top_level(self, column: str, value_placeholder: str = "%s") -> str:
        kp, base = _mysql_dynamic_json_path_sql("ks.k"), f"COALESCE({column}, JSON_OBJECT())"
        return f"(SELECT COALESCE(JSON_OBJECTAGG(ks.k, IF(JSON_CONTAINS_PATH(p.doc, 'one', {kp}), JSON_EXTRACT(p.doc, {kp}), JSON_EXTRACT({base}, {kp}))), JSON_OBJECT()) FROM (SELECT CAST({value_placeholder} AS JSON) AS doc) AS p JOIN JSON_TABLE(JSON_MERGE_PRESERVE(COALESCE(JSON_KEYS({base}), JSON_ARRAY()), COALESCE(JSON_KEYS(p.doc), JSON_ARRAY())), '$[*]' COLUMNS (k TEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin PATH '$')) AS ks)"
    def projection_receipt_sql(self) -> str:
        owner = "CASE WHEN JSON_TYPE(JSON_EXTRACT(payload, '$.filters')) = 'OBJECT' THEN JSON_EXTRACT(payload, '$.filters.owner_space') ELSE JSON_EXTRACT(payload, '$.records[0].filters.owner_space') END"
        return f"CASE WHEN JSON_TYPE(JSON_EXTRACT(payload, '$.task_owner_spaces')) = 'ARRAY' THEN JSON_OBJECT('task_owner_spaces', JSON_EXTRACT(payload, '$.task_owner_spaces')) WHEN ({owner}) IS NOT NULL THEN JSON_OBJECT('filters', JSON_OBJECT('owner_space', {owner})) ELSE JSON_OBJECT() END"
    def ensure_workspace_root(self, cursor: Any, account_id: str, root_id: str) -> None: _execute_insert_ignore_dup(cursor, "INSERT INTO code_workspace_sync_roots (account_id, root_id) VALUES (%s, %s)", (account_id, root_id))
    def ensure_extraction_work_account(self, cursor: Any, account_id: str) -> None: _execute_insert_ignore_dup(cursor, "INSERT INTO extraction_work_accounts (account_id) VALUES (%s)", (account_id,))
    def write_context_node(self, cursor: Any, values: tuple[Any, ...], *, create_only: bool) -> bool:
        normalized = (*values[:9], self._adapt_mysql_json(values[9]), self._adapt_mysql_json(values[10]), values[11], self.driver.adapt_timestamp(values[12]))
        base = "INSERT INTO context_nodes (uri, account_id, owner_space, category, context_type, level, status, content, abstract, overview, relations, metadata, version, created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, 'ACTIVE', %s, %s, %s, %s, %s, %s, %s, NOW(6))"
        return _execute_insert_ignore_dup(cursor, base, normalized) if create_only else (cursor.execute(f"{base} ON DUPLICATE KEY UPDATE status='ACTIVE', content=%s, abstract=%s, overview=%s, relations=%s, metadata=%s, version=%s, updated_at=NOW(6)", (*normalized, *normalized[6:12])) is not None or True)
    @staticmethod
    def _moved_uri(value: str, from_uri: str, to_uri: str, from_prefix: str, to_prefix: str) -> str:
        return to_uri if value == from_uri else (to_prefix + value[len(from_prefix):] if value.startswith(from_prefix) else value)
    def rewrite_moved_relations(self, cursor: Any, *, from_uri: str, to_uri: str, from_prefix: str, to_prefix: str, json_wrapper: Callable[[Any], Any], account_id: str | None = None, moved_uris: Sequence[str] | None = None) -> None:
        if not account_id:
            raise ValueError("account_id is required for MySQL rewrite_moved_relations")
        exact_pat, prefix_pat, moved_set = _escape_like_literal(from_uri), f"{_escape_like_literal(from_prefix)}%", (set(moved_uris) if moved_uris is not None else None)
        if moved_set is not None and not moved_set:
            return
        cursor.execute("SELECT uri, relations FROM context_nodes WHERE account_id = %s AND (JSON_SEARCH(relations, 'one', %s, '!', '$[*].from_uri', '$[*].to_uri') IS NOT NULL OR JSON_SEARCH(relations, 'one', %s, '!', '$[*].from_uri', '$[*].to_uri') IS NOT NULL) FOR UPDATE", (account_id, exact_pat, prefix_pat))
        for node_uri, raw_relations in cursor.fetchall():
            relations, changed = list(decode_json_value(raw_relations, []) or []), False
            for rel in (r for r in relations if isinstance(r, dict)):
                for key in ("from_uri", "to_uri"):
                    if (moved_set is None or (old_val := str(rel.get(key, ""))) in moved_set) and (new_val := self._moved_uri(old_val := str(rel.get(key, "")), from_uri, to_uri, from_prefix, to_prefix)) != old_val:
                        rel[key], changed = new_val, True
            if changed:
                cursor.execute("UPDATE context_nodes SET relations = %s, updated_at = NOW(6) WHERE account_id = %s AND uri = %s", (self._adapt_mysql_json(json_wrapper(relations) if callable(json_wrapper) else relations), account_id, node_uri))
    def table_exists(self, cursor: Any, table_name: str) -> bool: return self._fetch_one(cursor, "SELECT 1 FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = %s LIMIT 1", (table_name,)) is not None
    def insert_session_archive(self, cursor: Any, values: tuple[Any, ...]) -> None: _execute_insert_ignore_dup(cursor, "INSERT INTO session_archives (archive_id, session_id, account_id, abstract, overview, messages, metadata, created_at, owner_user_id, owner_agent_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", (*values[:5], self._adapt_mysql_json(values[5]), self._adapt_mysql_json(values[6]), self.driver.adapt_timestamp(values[7]), *values[8:]))
    def upsert_relation_edge(self, cursor: Any, values: tuple[Any, ...]) -> None: cursor.execute("INSERT INTO relation_edges (from_uri, to_uri, relation_type, weight, reason, account_id) VALUES (%s, %s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE weight=%s, reason=%s, updated_at=NOW(6)", (*values, values[3], values[4]))
    def insert_tool_result_artifact(self, cursor: Any, artifact: ToolResultArtifactInsert) -> bool:
        params = artifact.sql_parameters()
        params["metadata"] = self._adapt_mysql_json(artifact.metadata)
        params["created_at"] = self.driver.adapt_timestamp(artifact.created_at)
        return _execute_insert_ignore_dup(
            cursor,
            """
            INSERT INTO tool_result_artifacts
                (account_id, session_id, owner_user_id, owner_agent_id,
                 artifact_id, output_text, metadata, content_sha256, created_at)
            VALUES (%(account_id)s, %(session_id)s, %(owner_user_id)s, %(owner_agent_id)s,
                    %(artifact_id)s, %(output_text)s, %(metadata)s, %(content_sha256)s, %(created_at)s)
            """,
            params,
        )

    def insert_audit_log(self, cursor: Any, values: tuple[Any, ...]) -> None: _execute_insert_ignore_dup(cursor, "INSERT INTO cp_audit_logs (log_id, account_id, actor, target, action, timestamp, result, trace_id, details) VALUES (%s, %s, %s, %s, %s, COALESCE(%s, NOW(6)), %s, %s, %s)", (*values[:5], self.driver.adapt_timestamp(values[5]), *values[6:8], self._adapt_mysql_json(values[8])))
    def insert_trace_event(self, cursor: Any, values: tuple[Any, ...]) -> tuple[bool, Any | None]:
        n = (*values[:7], self.driver.adapt_timestamp(values[7]), self._adapt_mysql_json(values[8]), *values[9:])
        return (True, self._fetch_one(cursor, "SELECT event_id, uri, account_id, owner_space, agent_id, session_id, hook_type, event_index, event_time, content, abstract, overview FROM trace_events WHERE account_id = %s AND event_id = %s", (n[2], n[0]))) if _execute_insert_ignore_dup(cursor, "INSERT INTO trace_events (event_id, uri, account_id, owner_space, agent_id, session_id, hook_type, event_time, content, abstract, overview) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", n) else (False, None)
    def upsert_trace_session(self, cursor: Any, values: tuple[Any, ...]) -> str | None:
        n = (*values[:6], self.driver.adapt_timestamp(values[6]), self.driver.adapt_timestamp(values[7]), *values[8:11], self._adapt_mysql_json(values[11]), self._adapt_mysql_json(values[12]), *values[13:])
        cursor.execute("INSERT INTO trace_sessions (turn_id, uri, account_id, owner_space, agent_id, session_id, started_at, ended_at, event_count, abstract, overview, content, metadata, status, stop_event_index, prev_stop_event_index) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'finalized', %s, %s) ON DUPLICATE KEY UPDATE ended_at=%s, event_count=%s, abstract=%s, overview=%s, content=%s, metadata=%s, status='finalized', updated_at=NOW(6)", (*n, *n[7:13]))
        return str(row[0]) if (row := self._fetch_one(cursor, "SELECT uri FROM trace_sessions WHERE account_id = %s AND turn_id = %s", (n[2], n[0]))) else None
    def ensure_skill_candidate(self, cursor: Any, values: tuple[Any, ...]) -> None: _execute_insert_ignore_dup(cursor, "INSERT INTO skill_candidates (candidate_id, account_id, agent_id, state) VALUES (%s, %s, %s, 'pending')", values)
    def ensure_skill_candidate_evidence(self, cursor: Any, values: tuple[Any, ...]) -> None: _execute_insert_ignore_dup(cursor, "INSERT INTO skill_candidate_evidence (account_id, candidate_id, evidence_uri, evidence_type, session_id) VALUES (%s, %s, %s, 'trace', %s)", values)
    def touch_skill_work_account(self, cursor: Any, account_id: str) -> None: cursor.execute("INSERT INTO skill_work_accounts (account_id, updated_at) VALUES (%s, NOW(6)) ON DUPLICATE KEY UPDATE updated_at = NOW(6)", (account_id,))
    def insert_skill_example_evidence_rows(self, cursor: Any, skill_uri: str | None, account_id: str, rows: Sequence[tuple[Any, Any, Any]]) -> None:
        for raw_assessment, ev_uri, sess_id in rows:
            for item in ((decode_json_value(raw_assessment, {}) or {}).get("staged_publication") or {}).get("example_evidence_keys") or ():
                if isinstance(item, dict) and isinstance(item.get("evidence_uris"), (list, tuple)) and ev_uri in item["evidence_uris"]:
                    _execute_insert_ignore_dup(cursor, "INSERT INTO skill_example_evidence (account_id, skill_uri, example_id, example_hash, evidence_uri, session_id) VALUES (%s, %s, %s, %s, %s, %s)", (account_id, skill_uri, item.get("example_id"), item.get("example_hash"), ev_uri, sess_id))
    def insert_skill_example_evidence(self, cursor: Any, values: tuple[Any, ...]) -> None:
        skill_uri, account_id, evidence_uris, lease_owner = values
        if not (uris := list(evidence_uris or ())):
            return
        in_sql, in_params = self.in_clause("evidence.evidence_uri", uris)
        cursor.execute(f"SELECT candidate.assessment, evidence.evidence_uri, evidence.session_id FROM skill_candidates AS candidate JOIN skill_candidate_evidence AS evidence ON evidence.account_id = candidate.account_id AND evidence.candidate_id = candidate.candidate_id WHERE candidate.account_id = %s AND {in_sql} AND candidate.state = 'processing' AND candidate.lease_owner = %s AND candidate.lease_until > NOW(6)", (account_id, *in_params, lease_owner))
        self.insert_skill_example_evidence_rows(cursor, skill_uri, account_id, cursor.fetchall())
    def insert_cp_agent(self, cursor: Any, values: tuple[Any, ...]) -> tuple[Any, ...] | None:
        cursor.execute("INSERT INTO cp_agents (account_id, agent_id, owner_user_id, status, purpose, provisioning_operation_id, display_name, description) VALUES (%s, %s, %s, 'active', %s, %s, %s, %s)", values)
        return self._fetch_one(cursor, "SELECT agent_id, owner_user_id, created_at, status, purpose, provisioning_operation_id, display_name, description FROM cp_agents WHERE account_id = %s AND agent_id = %s", (values[0], values[1]))
    def replace_trace_session_events(self, cursor: Any, account_id: str, evidence_uri: str, events: list[Any]) -> None:
        cursor.execute("DELETE FROM trace_session_events WHERE account_id = %s AND evidence_uri = %s", (account_id, evidence_uri))
        if events:
            cursor.executemany("INSERT INTO trace_session_events (account_id, evidence_uri, ordinal, event) VALUES (%s, %s, %s, %s)", [(account_id, evidence_uri, idx, self._adapt_mysql_json(ev)) for idx, ev in enumerate(events, start=1)])
    def move_context_nodes_returning(self, cursor: Any, *, account_id: str, from_uri: str, to_uri: str, from_prefix: str, to_prefix: str) -> dict[str, int] | None:
        if to_uri.startswith(from_prefix):
            raise ValueError(f"Cannot move node {from_uri!r} into its own descendant {to_uri!r}")
        cursor.execute("SELECT uri, version FROM context_nodes WHERE account_id = %s AND (uri = %s OR uri LIKE %s ESCAPE '!') ORDER BY uri FOR UPDATE", (account_id, from_uri, f"{_escape_like_literal(from_prefix)}%"))
        if not (rows := list(cursor.fetchall())) or not any(uri == from_uri for uri, _ in rows):
            return None
        if from_uri == to_uri:
            return dict(rows)
        if self._exec_rowcount(cursor, "UPDATE context_nodes SET uri = %s, updated_at = NOW(6) WHERE account_id = %s AND uri = %s", (to_uri, account_id, from_uri)) == 0:
            return None
        if desc_uris := [uri for uri, _ in rows if uri != from_uri]:
            in_sql, in_params = self.in_clause("uri", desc_uris)
            cursor.execute(f"UPDATE context_nodes SET uri = CONCAT(%s, SUBSTRING(uri, %s)), updated_at = NOW(6) WHERE account_id = %s AND {in_sql}", (to_prefix, len(from_prefix) + 1, account_id, *in_params))
        return {self._moved_uri(uri, from_uri, to_uri, from_prefix, to_prefix): ver for uri, ver in rows}
    def update_dreaming_metadata_cas(self, cursor: Any, *, account_id: str, uri: str, version: int, created_at: Any, field: str, new_value: Any, expected_value: Any) -> int:
        p = _mysql_json_path_sql(field)
        if self._fetch_one(cursor, f"SELECT 1 FROM context_nodes WHERE account_id = %s AND uri = %s AND status = 'ACTIVE' AND version = %s AND created_at = %s AND COALESCE(JSON_EXTRACT(metadata, {p}), CAST('null' AS JSON)) = CAST(%s AS JSON) FOR UPDATE", (account_id, uri, version, self.driver.adapt_timestamp(created_at), json.dumps(expected_value, ensure_ascii=False))) is None:
            return 0
        cursor.execute(f"UPDATE context_nodes SET metadata = JSON_SET(COALESCE(metadata, JSON_OBJECT()), {p}, CAST(%s AS JSON)) WHERE account_id = %s AND uri = %s AND status = 'ACTIVE' AND version = %s", (json.dumps(new_value, ensure_ascii=False), account_id, uri, version))
        return 1
    @contextmanager
    def capture_node_trigger_events(self, cursor: Any, node_uri: str, create_only: bool) -> Iterator[list[tuple[str, str]]]:
        from commit.outbox_scope import is_capturing_outbox_events
        references, capture = [], not create_only and is_capturing_outbox_events()
        if capture:
            cursor.execute("SET @ogmemory_node_write_events = NULL")
        try:
            yield references
            if capture and isinstance(res := decode_json_value((row[0] if (row := self._fetch_one(cursor, "SELECT @ogmemory_node_write_events")) else None), {}) or {}, dict) and res.get("uri") == node_uri:
                references.extend((node_uri, str(eid)) for eid in (res.get("event_ids") or ()))
        finally:
            with suppress(Exception):
                if capture:
                    cursor.execute("SET @ogmemory_node_write_events = NULL")
    def edge_projection_claimable_sql(self) -> str: return "((status='PENDING' AND (mutation_batch_key IS NULL OR next_retry_at IS NULL OR next_retry_at<=NOW(6) OR IS_FREE_LOCK(CONCAT('ogmem:', mutation_batch_key))=1)) OR (status='FAILED' AND (next_retry_at IS NULL OR next_retry_at<=NOW(6))) OR (status='PROCESSING' AND updated_at<=DATE_SUB(NOW(6), INTERVAL 5 MINUTE)))"
    def delete_stale_edge_projection_jobs(self, cursor: Any, account_id: str) -> int: return self._exec_rowcount(cursor, "DELETE j FROM edge_projection_jobs AS j WHERE j.account_id=%s AND NOT EXISTS (SELECT 1 FROM relation_edges r WHERE r.account_id=j.account_id AND r.projection_edge_id=j.edge_id AND r.from_uri=j.source_uri AND r.to_uri=j.target_uri AND r.relation_type=j.relation_type)", (account_id,))
