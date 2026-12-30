# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Canonical schema application — dialect-delegated single source of truth.

Every store calls :func:`ensure_schema` from its ``_ensure_table`` method so
that schema DDL is applied idempotently for each resolved storage target,
regardless of dialect or which store is instantiated first.
"""

import logging
import re
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from fs.sql_adapter.dialect import SQLDialect, resolve_sql_dialect, supports_namespace_probe
from fs.sql_adapter.pool import (
    mark_connection_unusable,
    sql_connection_reusable,
    sql_transaction_outcome,
)

from fs.sql_adapter.tenant_rls import validate_policy_identifier

logger = logging.getLogger(__name__)
ACTIVE_SESSION_SCHEMA_INIT_WAIT_SECONDS = 1.0

_SCHEMA_SQL = (Path(__file__).parent / "db_schema.sql").read_text(encoding="utf-8")
_MYSQL_SCHEMA_SQL = (Path(__file__).parent / "db_schema_mysql.sql").read_text(encoding="utf-8")
_MYSQL_COLUMN_ALREADY_EXISTS_ERRNO = 1060
_MYSQL_TRIGGER_ALREADY_EXISTS_ERRNO = 1359
_MYSQL_COMPOUND_DDL_OBJECTS = frozenset({"TRIGGER", "PROCEDURE", "FUNCTION", "EVENT"})
_MYSQL_END_MODIFIERS = frozenset({"IF", "LOOP", "WHILE", "REPEAT"})


_PG_DOLLAR = re.compile(r"\$(?:[A-Za-z_\x80-\U0010ffff][A-Za-z0-9_\x80-\U0010ffff]*)?\$")
_PG_WORD = re.compile(r"[A-Za-z_\x80-\U0010ffff][A-Za-z0-9_$\x80-\U0010ffff]*")
_PG_LINE_END = re.compile(r"[\r\n]")
_PG_QUOTED_PREFIX = ("'", "E'", "e'", "U&'", "u&'", 'U&"', 'u&"')
_SQL_WHITESPACE = " \t\r\n\f\v"
def postgres_literal_value(raw: str, mode: str, escape: str = "\\") -> str:
    if raw.startswith("$"):
        return raw[(width := raw.index("$", 1) + 1):-width]
    value = raw[raw.index("'") + 1:-1]
    if mode == "U&":
        marker = re.escape(escape)
        value = re.sub(rf"{marker}({marker}|[0-9a-fA-F]{{4}}|\+[0-9a-fA-F]{{6}})",
                       lambda m: escape if m[1] == escape else chr(int(m[1], 16)), value.replace("''", "'"))
    elif mode == "E":
        def unescape(match):
            if match[1]:
                return bytes(int(b[1:], 16) if b.startswith("x") else int(b, 8) % 256 for b in match[1][1:].split("\\")).decode()
            escape = match[2] or "'"
            return chr(int(escape[1:], 16)) if len(escape) > 1 else {"n": "\n", "r": "\r", "t": "\t", "f": "\f", "b": "\b"}.get(escape, escape)

        value = re.sub(r"''|((?:\\(?:[0-7]{1,3}|x[\da-fA-F]{1,2}))+)|\\(u[\da-fA-F]{4}|U[\da-fA-F]{8}|.)", unescape, value)
    else:
        return value.replace("''", "'")
    return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le")

def postgres_schema_tokens(sql: str, standard_conforming_strings: bool):
    """Yield start, end, token (None for comments, empty for literals), continuation and escape mode."""
    i, n, string_end, mode = 0, len(sql), None, ""
    while i < n:
        if sql[i] in _SQL_WHITESPACE:
            i += 1
            continue
        if sql.startswith(("--", "/*"), i):
            comment = i
            if sql[i] == "-":
                i = end.start() if (end := _PG_LINE_END.search(sql, i + 2)) else n
            else:
                depth = 1
                for mark in re.compile(r"/\*|\*/").finditer(sql, i + 2):
                    depth += 1 if mark[0] == "/*" else -1
                    if not depth:
                        i = mark.end()
                        break
                else:
                    raise ValueError("Unterminated SQL comment")
            yield comment, i, None, False, ""
            continue
        continued = string_end is not None and sql[i] == "'" and bool(_PG_LINE_END.search(sql, string_end, i))
        string_end, pos = None, i
        if sql[i] == '"' or sql.startswith(_PG_QUOTED_PREFIX, i):
            if not continued:
                i += 2 if sql[i] in "Uu" else int(sql[i] in "Ee")
                mode = sql[pos:i].upper() or ("E" if sql[i] == "'" and not standard_conforming_strings else "")
            quote, i = sql[i], i + 1
            token = quote if quote == '"' else ""
            pattern = r"\\[\s\S]|''|[^'\\]" if mode == "E" else quote * 2 + "|[^" + quote + "]"
            if not (literal := re.compile("(?:" + pattern + ")*+" + quote).match(sql, i)):
                raise ValueError("Unterminated SQL quote")
            i = literal.end()
            string_end = i if token == "" else None
        elif tag := _PG_DOLLAR.match(sql, i):
            if (end := sql.find(tag.group(), tag.end())) < 0:
                raise ValueError("Unterminated SQL dollar quote")
            i, token = end + len(tag.group()), ""
        elif word := _PG_WORD.match(sql, i):
            token, i = word.group().upper(), word.end()
        else:
            token, i = sql[i], i + 1
        yield pos, i, token, continued, mode if token == "" else ""


def postgres_static_statements(sql: str, standard_strings: bool, offset: int = 0):
    """Yield offsets and code-only SQL, descending into static DDL in DO bodies."""
    start = 0
    code = list(sql)
    first = None
    for i, end, token, _, _ in postgres_schema_tokens(sql, standard_strings):
        if token == ";":
            yield offset + start, "".join(code[start:i]), bool(offset)
            start, first = end, None
        elif token is None:
            code[i:end] = " " * (end - i)
        elif token in ("", '"'):
            if first == "DO" and sql[i] == "$":
                tag = sql.index("$", i + 1) - i + 1
                yield from postgres_static_statements(sql[i + tag:end - tag], standard_strings, offset + i + tag)
            if sql[i:end] != "''":
                code[i:end] = "#" * (end - i)
        elif first is None:
            first = token
    if start < len(sql):
        yield offset + start, "".join(code[start:]), bool(offset)


@dataclass(frozen=True)
class PolicyTarget:
    policy: str
    table: str
    start: int
    end: int


def match_create_policy(statement: str, standard_strings: bool = True) -> PolicyTarget | None:
    """Read the policy header and validate complete identifier tokens."""
    if "POLICY" not in statement.upper():
        return None
    tokens = (
        (start, end, token)
        for start, end, token, _, _ in postgres_schema_tokens(statement, standard_strings)
        if token is not None
    )

    def identifier(kind):
        item = next(tokens, None)
        if item is None:
            raise ValueError(f"Missing CREATE POLICY {kind} name")
        start, end, _ = item
        name = statement[start:end]
        validate_policy_identifier(name, kind)
        return name.lower(), end

    create_start = None
    for start, _, token in tokens:
        if create_start is not None and token == "POLICY":
            policy, _ = identifier("policy")
            on = next(tokens, None)
            if on is None or on[2] != "ON":
                raise ValueError("Expected ON after CREATE POLICY name")
            table, end = identifier("table")
            following = next(tokens, None)
            if following is not None and following[2] == ".":
                raise ValueError(f"Unsupported schema-qualified CREATE POLICY table name starting with {table!r}")
            return PolicyTarget(policy, table, create_start, end)
        create_start = start if token == "CREATE" else None
    return None


def replace_sql_spans(sql: str, edits: list[tuple[int, int, str]]) -> str:
    """Replace ordered, non-overlapping source spans without reformatting SQL."""
    parts = []
    previous = 0
    for start, end, replacement in edits:
        parts.extend((sql[previous:start], replacement))
        previous = end
    return "".join((*parts, sql[previous:]))


def classify_block_token(before, prev, token, in_block):
    if token == "BEGIN" and (not in_block or prev in (";", "BEGIN", "THEN", "ELSE", "LOOP", "DECLARE", "EXCEPTION", "DO")
                             or (before, prev) == (">", ">")):
        return "BEGIN"
    return token if in_block and prev not in (".", "AS") and (token == "END" or token == "CASE" and prev != "END") else None
class _RoutineSplitterState:
    atomic = False
    cases = 0
    pending_case = False
    phase, prefix, parens, blocks, previous, before, lang_sql, returns = "NORMAL", (), 0, 0, None, None, False, False
    def feed(self, token, sql, i, end, mode):
        if self.pending_case:
            if token not in {",", ";", ")", "FROM", "WHERE", "GROUP", "HAVING", "WINDOW",
                             "ORDER", "LIMIT", "OFFSET", "FOR",
                             "FETCH", "UNION", "INTERSECT", "EXCEPT", "INTO", "END"}:
                self.cases += 1
            self.pending_case = False
        before, prev = self.before, self.previous
        self.before, self.previous = prev, token
        if self.phase == "BODY":
            self.phase = "DECL" if token else "HEADER"
        elif self.phase == "ATOMIC":
            self.atomic = token == "ATOMIC"
            self.phase, self.blocks = ("BLOCK", 1) if self.atomic else ("HEADER", 0)
        elif self.phase == "END":
            self.blocks -= token not in ("IF", "LOOP")
            self.phase = "BLOCK" if self.blocks else "HEADER"
            if token in ("IF", "LOOP", "CASE"):
                return
        if token in ("(", ")"):
            self.parens = max(0, self.parens + (1 if token == "(" else -1))
        elif prev == "." or (self.phase == "NORMAL" and len(self.prefix) == 4):
            return
        elif self.phase == "NORMAL":
            if token in ("FUNCTION", "PROCEDURE") and self.prefix in (("CREATE",), ("CREATE", "OR", "REPLACE")):
                self.phase = "HEADER"
            self.prefix += (token,)
        elif self.phase == "HEADER":
            self.returns |= (self.parens == 1 and token in ("OUT", "INOUT")) or (self.parens == 0 and token == "RETURNS")
            if self.parens:
                return
            if prev == "LANGUAGE":
                name = postgres_literal_value(sql[i:end], mode) if token == "" else sql[i+1:end-1] if token == '"' else token
                self.lang_sql = name.lower() == "sql"
            elif token == "RETURN" and (self.lang_sql or self.returns):
                self.phase = "NORMAL"
            else:
                self.phase = {"AS": "BODY", "IS": "BODY", "BEGIN": "ATOMIC"}.get(token, "HEADER")
        elif self.atomic and token == "ATOMIC" and prev == "BEGIN" and before in (";", "ATOMIC"):
            self.blocks += 1
        elif boundary := classify_block_token(before, prev, token, self.phase == "BLOCK"):
            if self.atomic:
                if boundary == "CASE":
                    self.pending_case = prev not in ("", '"', "TRUE", "FALSE", "NULL", "]") and not prev.isdigit()
                elif boundary == "END":
                    if self.cases:
                        self.cases -= 1
                    elif prev == ";" or (before, prev) == ("BEGIN", "ATOMIC"):
                        self.blocks -= 1
                        self.phase = "BLOCK" if self.blocks else "HEADER"
                return
            self.phase = "END" if boundary == "END" else "BLOCK"
            self.blocks += boundary != "END"

def split_postgres_schema_statements(sql: str, standard_conforming_strings: bool = True):
    """Split at top-level semicolons, preserving optimizer hints."""
    start, parts, state = 0, [], _RoutineSplitterState()
    for i, end, token, _, mode in postgres_schema_tokens(sql, standard_conforming_strings):
        if token is None:
            if not sql.startswith("/*+", i):
                parts.extend((sql[start:i], "\n" if _PG_LINE_END.search(sql, i, end) else " "))
                start = end
            continue
        state.feed(token, sql, i, end, mode)
        if token == ";" and state.parens == 0 and state.phase not in ("DECL", "BLOCK"):
            if statement := "".join((*parts, sql[start:i])).strip(_SQL_WHITESPACE):
                yield statement + ";"
            start, parts, state = end, [], _RoutineSplitterState()
    if statement := "".join((*parts, sql[start:])).strip(_SQL_WHITESPACE):
        yield statement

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
    if args[0] == 1061:  # Duplicate key name on repeated schema initialization.
        return _mysql_create_object_kind(_tokenize_mysql_ddl(stmt)) in {"INDEX", "UNIQUE"}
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

    Reapplying a feedback index, trigger or single-column addition tolerates the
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


@contextmanager
def _acquire_target_lock(target, *, timeout: float | None = None):
    lock = _target_lock(target)
    if not hasattr(lock, "acquire"):
        with lock:
            yield
        return
    if not lock.acquire(timeout=-1 if timeout is None else timeout):
        raise TimeoutError("Timed out waiting for schema initialization lock")
    try:
        yield
    finally:
        lock.release()


@contextmanager
def _locked_schema_target(conn, raw, adapter, timeout):
    deadline = monotonic() + timeout if timeout is not None else None
    target = _schema_target(conn, raw, adapter, in_transaction=False)
    while True:
        lock_key = target.lock_key if target is not None else None
        remaining = None if deadline is None else max(0, deadline - monotonic())
        with _acquire_target_lock(lock_key, timeout=remaining):
            if not adapter.capabilities.supports_transactional_ddl:
                yield target
                return
            target = _schema_target(conn, raw, adapter, in_transaction=False)
            current_key = target.lock_key if target is not None else None
            if current_key == lock_key:
                yield target
                return
        # Another namespace may have become visible while we waited.
        if deadline is not None and monotonic() >= deadline:
            raise TimeoutError("Schema initialization target changed while waiting for its lock")


@contextmanager
def schema_autocommit(driver, conn, enabled):
    if (previous := driver.get_autocommit(conn)) != enabled:
        driver.set_autocommit(conn, enabled)
    failure = None
    try:
        yield
    except BaseException as exc:
        failure = exc
        raise
    finally:
        try:
            if not driver.is_closed(conn) and driver.get_autocommit(conn) != previous:
                driver.set_autocommit(conn, previous)
        except Exception as restore_error:
            mark_connection_unusable(failure if failure is not None else restore_error, "autocommit_restore")
            if failure is None:
                raise


@contextmanager
def schema_initialization_cursor(conn, adapter, *, lock_key=None):
    """Use the caller's schema transaction for the lock, namespace and DDL."""
    with conn.cursor() as cur:
        if lock_key is not None:
            adapter.acquire_xact_lock(cur, lock_key)
        if supports_namespace_probe(adapter.driver) and adapter.namespace_query():
            adapter.prepare_namespace(cur)
        yield cur


def ensure_control_plane_schema(conn, dialect: str | SQLDialect) -> None:
    adapter = resolve_sql_dialect(dialect)
    try:
        adapter.apply_control_plane_schema(conn, _SCHEMA_SQL)
    except Exception as exc:
        if not adapter.capabilities.supports_transactional_ddl or not adapter.driver.is_duplicate_ddl_error(exc):
            raise
        conn.rollback()
        adapter.apply_control_plane_schema(conn, _SCHEMA_SQL)

def store_schema_error(exc, message):
    if isinstance(exc, TimeoutError) or not sql_connection_reusable(exc):
        raise exc
    error = RuntimeError(message)
    error.sql_rollback_confirmed = getattr(exc, "sql_rollback_confirmed", False)
    return error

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
    with schema_autocommit(driver, raw, True) if idle else nullcontext():
        # Existing caller transactions use database lock ordering alone.
        timeout = ACTIVE_SESSION_SCHEMA_INIT_WAIT_SECONDS if guard is not None else None
        if idle:
            resolved_target = _locked_schema_target(conn, raw, adapter, timeout)
        else:
            resolved_target = nullcontext(_schema_target(conn, raw, adapter, in_transaction=True))
        with resolved_target as target:
            cache_key = target.cache_key if target is not None else None
            if cache_key is not None and cache_key in _schema_ensured:
                return

            def apply():
                with schema_initialization_cursor(conn, adapter) as cur:
                    adapter.validate_connection(cur)
                    adapter.apply_schema(cur, _SCHEMA_SQL)

            def initialize():
                if idle and adapter.capabilities.supports_transactional_ddl:
                    with schema_autocommit(driver, raw, False), sql_transaction_outcome(conn):
                        apply()
                else:
                    apply()

            try:
                initialize()
            except Exception as exc:
                if not idle or not sql_connection_reusable(exc) or not driver.is_duplicate_ddl_error(exc):
                    raise
                initialize()
            if idle and target is not None:
                if cache_key is None:
                    # Publish the installed OIDs while still holding the logical lock.
                    installed = _schema_target(conn, raw, adapter, in_transaction=False)
                    if installed is not None and installed.lock_key == target.lock_key:
                        cache_key = installed.cache_key
                if cache_key is not None:
                    _schema_ensured.add(cache_key)
            logger.info("Schema ensured (dialect=%s)", adapter.name)
