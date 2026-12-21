"""Canonical schema application — dialect-delegated single source of truth.

Every store calls :func:`ensure_schema` from its ``_ensure_table`` method so
that schema DDL is applied idempotently for each resolved storage target,
regardless of dialect or which store is instantiated first.
"""

import logging
import threading
from contextlib import nullcontext
from pathlib import Path

from fs.sql_adapter.dialect import SQLDialect, resolve_sql_dialect

logger = logging.getLogger(__name__)

_SCHEMA_SQL = (Path(__file__).parent / "db_schema.sql").read_text(encoding="utf-8")
_MYSQL_SCHEMA_SQL = (Path(__file__).parent / "db_schema_mysql.sql").read_text(encoding="utf-8")
_MYSQL_COLUMN_ALREADY_EXISTS_ERRNO = 1060
_MYSQL_TRIGGER_ALREADY_EXISTS_ERRNO = 1359
_MYSQL_COMPOUND_DDL_OBJECTS = frozenset({"TRIGGER", "PROCEDURE", "FUNCTION", "EVENT"})
_MYSQL_END_MODIFIERS = frozenset({"IF", "LOOP", "WHILE", "REPEAT"})


def _tokenize_mysql_ddl(sql: str) -> list[tuple[str, str, int, int]]:
    """Tokenize MySQL DDL into (kind, text, start, end), skipping whitespace and comments."""
    tokens: list[tuple[str, str, int, int]] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-" and (i + 2 == n or sql[i + 2] in " \t\r\n"):
            nl = sql.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
        elif ch == "#":
            nl = sql.find("\n", i + 1)
            i = n if nl == -1 else nl + 1
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
        elif ch in ("'", '"', "`"):
            start, quote = i, ch
            i += 1
            while i < n:
                if quote != "`" and sql[i] == "\\" and i + 1 < n:
                    i += 2
                elif sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    i += 1
            tokens.append(("OTHER", sql[start:i], start, i))
        elif ch == ";":
            tokens.append(("SEMI", ";", i, i + 1))
            i += 1
        elif ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] in "_$"):
                i += 1
            tokens.append(("WORD", sql[start:i], start, i))
        else:
            tokens.append(("OTHER", ch, i, i + 1))
            i += 1
    return tokens


def _mysql_create_object_kind(tokens: list[tuple[str, str, int, int]]) -> str | None:
    if len(tokens) < 2 or tokens[0][0] != "WORD" or tokens[0][1].upper() != "CREATE":
        return None
    idx = 1
    if idx + 1 < len(tokens) and tokens[idx][1].upper() == "OR" and tokens[idx + 1][1].upper() == "REPLACE":
        idx += 2
    if idx < len(tokens) and tokens[idx][0] == "WORD" and tokens[idx][1].upper() == "DEFINER":
        idx += 1
        if idx < len(tokens) and tokens[idx][1] == "=":
            idx += 1
        if idx < len(tokens):
            idx += 1
            if idx + 1 < len(tokens) and tokens[idx][1] == "(" and tokens[idx + 1][1] == ")":
                idx += 2
            elif idx + 1 < len(tokens) and tokens[idx][1] == "@":
                idx += 2
    return tokens[idx][1].upper() if idx < len(tokens) and tokens[idx][0] == "WORD" else None


def split_mysql_schema_statements(sql: str | None = None) -> list[str]:
    """Split a MySQL DDL script into executable statements, keeping BEGIN...END triggers intact."""
    script = _MYSQL_SCHEMA_SQL if sql is None else sql
    tokens = _tokenize_mysql_ddl(script)
    stmts: list[str] = []
    stmt_start: int | None = None
    stmt_tokens: list[tuple[str, str, int, int]] = []
    compound_stack: list[str] = []
    i, n = 0, len(tokens)
    while i < n:
        kind, text, start, end = tokens[i]
        if stmt_start is None:
            stmt_start = start
        stmt_tokens.append(tokens[i])
        if kind == "WORD" and not (len(stmt_tokens) >= 2 and stmt_tokens[-2][1] == "."):
            up = text.upper()
            if up == "BEGIN" and _mysql_create_object_kind(stmt_tokens) in _MYSQL_COMPOUND_DDL_OBJECTS:
                compound_stack.append("BEGIN")
            elif up == "CASE" and compound_stack:
                compound_stack.append("CASE")
            elif up == "END" and compound_stack:
                nxt = tokens[i + 1][1].upper() if i + 1 < n and tokens[i + 1][0] == "WORD" else ""
                if nxt in _MYSQL_END_MODIFIERS:
                    i += 1
                    stmt_tokens.append(tokens[i])
                elif nxt == "CASE":
                    i += 1
                    stmt_tokens.append(tokens[i])
                    if compound_stack[-1] == "CASE":
                        compound_stack.pop()
                else:
                    compound_stack.pop()
        elif kind == "SEMI" and not compound_stack:
            stmt = script[stmt_start:start].strip()
            if stmt:
                stmts.append(stmt)
            stmt_start = None
            stmt_tokens = []
        i += 1
    if stmt_start is not None:
        tail = script[stmt_start:].strip()
        if tail:
            stmts.append(tail)
    return stmts


def _is_repeatable_mysql_ddl_error(stmt: str, exc: BaseException) -> bool:
    args = getattr(exc, "args", ())
    if not args or type(args[0]) is not int:
        return False
    if args[0] == _MYSQL_TRIGGER_ALREADY_EXISTS_ERRNO:
        return _mysql_create_object_kind(_tokenize_mysql_ddl(stmt)) == "TRIGGER"
    if args[0] != _MYSQL_COLUMN_ALREADY_EXISTS_ERRNO:
        return False
    tokens = _tokenize_mysql_ddl(stmt)
    prefix = [token[1].upper() for token in tokens[:5]]
    if (
        len(tokens) < 6
        or prefix[:2] != ["ALTER", "TABLE"]
        or prefix[3:] != ["ADD", "COLUMN"]
        or tokens[5][1] == "("
    ):
        return False
    depth = 0
    for _, token, _, _ in tokens[5:]:
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
        elif token == "," and depth == 0:
            return False
    return True


def apply_mysql_schema(cur, sql: str | None = None) -> int:
    """Execute MySQL schema DDL statement-by-statement.

    Reapplying a trigger or a single-column addition tolerates the respective
    already-exists error so initialization can resume after interrupted DDL.
    """
    stmts = split_mysql_schema_statements(sql)
    for stmt in stmts:
        try:
            cur.execute(stmt)
        except Exception as exc:
            if not _is_repeatable_mysql_ddl_error(stmt, exc):
                raise
    return len(stmts)

# Serialize DDL only for the same resolved storage target, across store pools.
_schema_ensured: set[tuple] = set()
_schema_locks: dict[tuple, threading.Lock] = {}
_schema_locks_guard = threading.Lock()
_unidentified_schema_lock = threading.Lock()


def _schema_target(conn, raw, adapter, *, in_transaction):
    return adapter.schema_target(conn, raw, in_transaction=in_transaction)


def _target_lock(target):
    if target is None:
        return _unidentified_schema_lock
    with _schema_locks_guard:
        return _schema_locks.setdefault(target, threading.Lock())


def ensure_control_plane_schema(conn, dialect: str | SQLDialect) -> None:
    adapter = resolve_sql_dialect(dialect)
    try:
        adapter.apply_control_plane_schema(conn, _SCHEMA_SQL)
    except Exception as exc:
        if not adapter.capabilities.supports_transactional_ddl or not adapter.driver.is_duplicate_ddl_error(exc):
            raise
        conn.rollback()
        adapter.apply_control_plane_schema(conn, _SCHEMA_SQL)


def ensure_schema(conn, dialect: str | SQLDialect = "postgresql") -> None:
    """Apply the canonical schema (idempotent).

    Cache only complete, durable initialization of a resolved server/database,
    effective search path and role. An existing caller transaction keeps its
    pending work and owns any uncached DDL; that DDL is not cached before commit.
    """
    adapter = resolve_sql_dialect(dialect)
    driver = adapter.driver
    from fs.sql_adapter.session_mutation import active_session_guard

    guard = active_session_guard()
    raw = guard.raw if guard is not None and conn is guard.connection else conn
    if raw is not conn:
        guard.check_active()
    if not driver.is_usable_transaction(raw):
        raise RuntimeError("Schema initialization requires an idle connection or usable transaction")
    idle = driver.is_idle_transaction(raw)
    if not idle and not adapter.capabilities.supports_transactional_ddl:
        raise RuntimeError(
            f"Schema initialization for {adapter.name} requires an idle connection "
            "(DDL causes an implicit commit)"
        )
    was_autocommit = driver.get_autocommit(raw)
    try:
        if idle and not was_autocommit:
            driver.set_autocommit(raw, True)
        target = _schema_target(conn, raw, adapter, in_transaction=not idle)
        # Caller transactions can already hold DDL locks awaited by an idle initializer.
        # Keep their subsequent DDL in database lock ordering alone.
        with _target_lock(target) if idle else nullcontext():
            if target is not None and target in _schema_ensured:
                return
            with conn.cursor() as cur:
                adapter.validate_connection(cur)
                # In a caller transaction the later commit owns the write. Idle
                # initialization executes DDL in autocommit on this connection.
                try:
                    adapter.apply_schema(cur, _SCHEMA_SQL)
                except Exception as exc:
                    if not driver.is_duplicate_ddl_error(exc) or not idle:
                        raise
                    # A transactional initializer may have committed while this
                    # autocommit DDL waited on its newly created catalog rows.
                    adapter.apply_schema(cur, _SCHEMA_SQL)
            if idle and target is not None:
                _schema_ensured.add(target)
            logger.info("Schema ensured (dialect=%s)", adapter.name)
    finally:
        if idle and driver.get_autocommit(raw) != was_autocommit:
            driver.set_autocommit(raw, was_autocommit)
