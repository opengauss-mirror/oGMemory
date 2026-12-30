# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Shared, append-only provider usage ledger (one identity per actual call)."""

import hashlib
import math
import time
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta

from fs.sql_adapter.dialect import resolve_sql_dialect
from fs.sql_adapter.driver import _is_timeout_error
from fs.sql_adapter.pool import wait_for_postgres
from providers.token_tracker import _empty_daily_counters

try:
    import psycopg2
    from psycopg2.errors import UniqueViolation
except ImportError:
    psycopg2 = None
    UniqueViolation = ()

COUNTERS = tuple(_empty_daily_counters()) + (
    "failed_calls",
    "missing_usage_calls",
    "local_cache_hits",
)
_MYSQL_WRITE_TIMEOUT_SECONDS = 5.0


class SQLModelUsageStore:
    def __init__(self, pool):
        self.pool = pool
        dialect = self._dialect()
        driver = dialect.driver
        if driver.name == "psycopg2":
            if psycopg2 is None:
                raise ImportError("psycopg2 is required for SQLModelUsageStore")
        else:
            driver.require_available("SQLModelUsageStore")
        with pool.schema_connection() as conn:
            with conn.cursor() as cur:
                dialect.prepare_namespace(cur)
                if dialect.table_exists(cur, "model_usage_events"):
                    conn.rollback()
                    return
                columns = ", ".join(f"{name} BIGINT NOT NULL DEFAULT 0" for name in COUNTERS)
                if dialect.name == "mysql":
                    cur.execute("SELECT DATABASE()")
                    db_row = cur.fetchone()
                    db_name = str(db_row[0]) if db_row and db_row[0] else ""
                    db_tag = hashlib.sha256(db_name.encode("utf-8")).hexdigest()[:16]
                    lock_name = f"ogmem:usage_ddl:{db_tag}"
                    cur.execute("SELECT GET_LOCK(%s, 30)", (lock_name,))
                    lock_row = cur.fetchone()
                    if not lock_row or lock_row[0] != 1:
                        raise RuntimeError(f"Failed to acquire MySQL DDL lock {lock_name!r}")
                    try:
                        if not dialect.table_exists(cur, "model_usage_events"):
                            cur.execute(
                                f"""CREATE TABLE IF NOT EXISTS model_usage_events (
                                event_id VARCHAR(191) NOT NULL,
                                account_id VARCHAR(128) NOT NULL,
                                owner_space VARCHAR(191) NOT NULL,
                                model VARCHAR(255) NOT NULL,
                                kind VARCHAR(32) NOT NULL,
                                occurred_at DATETIME(6) NOT NULL,
                                {columns},
                                PRIMARY KEY (event_id, account_id, owner_space),
                                INDEX model_usage_scope_time (account_id, owner_space, occurred_at)
                            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin"""
                            )
                    finally:
                        with suppress(Exception):
                            cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))
                            cur.fetchone()
                else:
                    # Serialize first-start DDL across API, MCP and Index.
                    dialect.acquire_xact_lock(cur, 734810291)
                    cur.execute(f"""CREATE TABLE IF NOT EXISTS model_usage_events (
                        event_id TEXT NOT NULL, account_id TEXT NOT NULL,
                        owner_space TEXT NOT NULL, model TEXT NOT NULL, kind TEXT NOT NULL,
                        occurred_at TIMESTAMPTZ NOT NULL, {columns},
                        PRIMARY KEY (event_id, account_id, owner_space))""")
                    cur.execute("""CREATE INDEX IF NOT EXISTS model_usage_scope_time
                        ON model_usage_events(account_id, owner_space, occurred_at)""")
            conn.commit()

    def _dialect(self):
        dialect = getattr(self.pool, "sql_dialect", None)
        return dialect if dialect is not None else resolve_sql_dialect("postgresql")

    def _driver(self):
        return self._dialect().driver

    @contextmanager
    def _mysql_socket_budget(self, conn, op_deadline: float):
        """Cap PyMySQL read/write/socket timeouts until op_deadline, restoring them on exit."""
        driver = self._driver()
        saved_attrs: list[tuple[str, object]] = [
            (attr, getattr(conn, attr))
            for attr in ("_read_timeout", "_write_timeout")
            if hasattr(conn, attr)
        ]
        sock = getattr(conn, "_sock", None)
        prev_sock_timeout = None
        restore_sock = False
        if (
            sock is not None
            and callable(getattr(sock, "gettimeout", None))
            and callable(getattr(sock, "settimeout", None))
        ):
            prev_sock_timeout = sock.gettimeout()
            restore_sock = prev_sock_timeout is None or (
                isinstance(prev_sock_timeout, (int, float))
                and not isinstance(prev_sock_timeout, bool)
            )

        def _tighten() -> float:
            rem = op_deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("MySQL usage write timed out")
            cap = min(_MYSQL_WRITE_TIMEOUT_SECONDS, rem)
            for attr, prev in saved_attrs:
                eff = (
                    min(float(prev), cap)
                    if isinstance(prev, (int, float)) and not isinstance(prev, bool) and prev > 0
                    else cap
                )
                setattr(conn, attr, eff)
            if restore_sock and sock is not None:
                eff_sock = (
                    min(float(prev_sock_timeout), cap)
                    if isinstance(prev_sock_timeout, (int, float)) and prev_sock_timeout > 0
                    else cap
                )
                sock.settimeout(eff_sock)
            return cap

        try:
            _tighten()
            yield _tighten
        finally:
            if not driver.is_closed(conn):
                for attr, prev in saved_attrs:
                    setattr(conn, attr, prev)
                if restore_sock and sock is not None:
                    with suppress(Exception):
                        sock.settimeout(prev_sock_timeout)

    def _release(self, conn, *, op_deadline: float | None = None):
        driver = self._driver()
        try:
            if driver.name != "psycopg2":
                if driver.is_closed(conn):
                    return
                cleanup_deadline = (
                    op_deadline
                    if op_deadline is not None
                    else time.monotonic() + _MYSQL_WRITE_TIMEOUT_SECONDS
                )
                if cleanup_deadline <= time.monotonic():
                    with suppress(Exception):
                        conn.close()
                    return
                with self._mysql_socket_budget(conn, cleanup_deadline):
                    conn.rollback()
            else:
                conn.rollback()
        except Exception as exc:
            if (
                _is_timeout_error(exc)
                or driver.is_driver_error(exc)
                or (psycopg2 is not None and isinstance(exc, psycopg2.Error))
            ):
                with suppress(Exception):
                    conn.close()
            else:
                raise
        finally:
            self.pool.return_connection(conn)

    @contextmanager
    def _mysql_write_budget(self, conn, cur, *, op_deadline: float):
        """Bound InnoDB lock wait, session parameter restore, and socket I/O for fallback MySQL pools."""
        driver = self._driver()
        remaining = op_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("MySQL operation deadline elapsed")
        lock_wait_sec = max(1, math.ceil(min(_MYSQL_WRITE_TIMEOUT_SECONDS, remaining)))
        prev_lock_wait = None
        lock_wait_changed = False

        with self._mysql_socket_budget(conn, op_deadline) as tighten:
            try:
                cur.execute("SELECT @@SESSION.innodb_lock_wait_timeout")
                row = cur.fetchone()
                if row is not None and row[0] is not None:
                    prev_lock_wait = int(row[0])
                tighten()
                cur.execute("SET SESSION innodb_lock_wait_timeout = %s", (lock_wait_sec,))
                lock_wait_changed = True
                yield tighten
            except Exception as exc:
                if _is_timeout_error(exc):
                    with suppress(Exception):
                        conn.close()
                    raise TimeoutError("MySQL usage write timed out") from exc
                raise
            finally:
                if lock_wait_changed and prev_lock_wait is not None and not driver.is_closed(conn):
                    try:
                        if op_deadline <= time.monotonic():
                            raise TimeoutError("MySQL usage write timed out")
                        tighten()
                        cur.execute(
                            "SET SESSION innodb_lock_wait_timeout = %s",
                            (max(1, prev_lock_wait),),
                        )
                    except Exception:
                        with suppress(Exception):
                            conn.close()

    def _insert_events(self, cur, events, deadline=None):
        dialect = self._dialect()
        driver = dialect.driver
        if driver.name != "psycopg2":
            value_rows = [
                (
                    event["id"],
                    *scope,
                    event["model"],
                    event["kind"],
                    driver.adapt_timestamp(event["at"]),
                    *(counters.get(k, 0) for k in COUNTERS),
                )
                for event in events
                for scope, counters in sorted(event["allocations"].items())
            ]
            if not value_rows:
                return
            placeholders = ", ".join(["%s"] * (6 + len(COUNTERS)))
            cur.executemany(
                "INSERT INTO model_usage_events "
                f"(event_id,account_id,owner_space,model,kind,occurred_at,{','.join(COUNTERS)}) "
                f"VALUES ({placeholders})",
                value_rows,
            )
            return

        def execute(query, params=None):
            cur.execute(query, params)
            if deadline is not None:
                wait_for_postgres(cur.connection, deadline)

        execute("SET LOCAL statement_timeout = '5s'")
        lock_timeout = dialect.lock_timeout_parameter
        if lock_timeout:
            execute(f"SET LOCAL {lock_timeout} = '5s'")
        rows = []
        for event in events:
            for scope, counters in sorted(event["allocations"].items()):
                values = (
                    event["id"],
                    *scope,
                    event["model"],
                    event["kind"],
                    event["at"],
                    *(counters.get(k, 0) for k in COUNTERS),
                )
                rows.append(cur.mogrify("(" + ",".join(["%s"] * len(values)) + ")", values))
        execute(
            b"INSERT INTO model_usage_events "
            b"(event_id,account_id,owner_space,model,kind,occurred_at,"
            + ",".join(COUNTERS).encode()
            + b") VALUES "
            + b",".join(rows)
        )

    def record(self, event, *, deadline=None):
        """Retry persistence with the same event ID, including uncertain commits."""
        self.record_many([event], deadline=deadline)

    def record_many(self, events, *, deadline=None):
        """Persist and replay an atomic batch with stable per-event identities."""
        if not events:
            return
        driver = self._driver()
        op_deadline = (
            deadline if deadline is not None else time.monotonic() + _MYSQL_WRITE_TIMEOUT_SECONDS
        )
        use_mysql_deadline = (
            driver.name != "psycopg2"
            and callable(getattr(self.pool, "deadline_connection", None))
        )
        for attempt in range(3):
            conn = None
            try:
                if deadline is not None or use_mysql_deadline:
                    effective_deadline = deadline if driver.name == "psycopg2" else op_deadline
                    with self.pool.deadline_connection(effective_deadline) as bounded:
                        with bounded.cursor() as cur:
                            if driver.name == "psycopg2":
                                cur.execute("BEGIN")
                                wait_for_postgres(bounded, effective_deadline)
                                self._insert_events(cur, events, effective_deadline)
                                cur.execute("COMMIT")
                                wait_for_postgres(bounded, effective_deadline)
                            else:
                                rem = op_deadline - time.monotonic()
                                if rem <= 0:
                                    raise TimeoutError("MySQL operation deadline elapsed")
                                lock_wait_sec = max(
                                    1, math.ceil(min(_MYSQL_WRITE_TIMEOUT_SECONDS, rem))
                                )
                                cur.execute(
                                    "SET SESSION innodb_lock_wait_timeout = %s",
                                    (lock_wait_sec,),
                                )
                                self._insert_events(cur, events, op_deadline)
                                bounded.commit()
                    return
                conn = self.pool.get_connection()
                with conn.cursor() as cur:
                    if driver.name == "psycopg2":
                        self._insert_events(cur, events)
                        conn.commit()
                    else:
                        with self._mysql_write_budget(
                            conn, cur, op_deadline=op_deadline
                        ) as apply_budget:
                            self._insert_events(cur, events)
                            apply_budget()
                            conn.commit()
                return
            except Exception as exc:
                if isinstance(exc, TimeoutError):
                    raise
                if driver.is_unique_violation(exc) or (
                    UniqueViolation and isinstance(exc, UniqueViolation)
                ):
                    return
                if driver.is_connection_error(exc) or (
                    psycopg2 is not None
                    and isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))
                ):
                    if conn is not None:
                        with suppress(Exception):
                            conn.close()
                    if attempt == 2:
                        raise
                    continue
                raise
            finally:
                if conn is not None:
                    self._release(conn, op_deadline=op_deadline)

    def metrics(self, days, account_id, owner_spaces=()):
        """Read cumulative and UTC daily totals from one consistent SQL statement."""
        dialect = self._dialect()
        days = max(1, min(90, int(days)))
        today = datetime.now(UTC).date()
        dates = [(today - timedelta(days=i)).isoformat() for i in reversed(range(days))]
        where = "account_id = %s"
        params = [account_id]
        if owner_spaces:
            if dialect.capabilities.supports_native_arrays:
                where += " AND owner_space = ANY(%s)"
                params.append(list(owner_spaces))
            else:
                in_sql, in_params = dialect.in_clause("owner_space", owner_spaces)
                where += f" AND {in_sql}"
                params.extend(in_params)
        sums = ",".join(
            (
                f"COUNT(DISTINCT CASE WHEN {k}>0 THEN event_id END)"
                if k
                in {
                    "llm_calls",
                    "embed_calls",
                    "failed_calls",
                    "missing_usage_calls",
                    "local_cache_hits",
                }
                else f"SUM({k})"
            )
            + f" AS {k}"
            for k in COUNTERS
        )
        conn = self.pool.get_connection()
        try:
            with conn.cursor() as cur:
                if dialect.capabilities.supports_grouping_sets:
                    cur.execute(
                        f"""SELECT (occurred_at AT TIME ZONE 'UTC')::date,
                        model,kind,{sums} FROM model_usage_events WHERE {where}
                        GROUP BY GROUPING SETS (
                            ((occurred_at AT TIME ZONE 'UTC')::date,model,kind), (model,kind))""",
                        params,
                    )
                else:
                    cur.execute(
                        f"""SELECT DATE(occurred_at), model, kind, {sums}
                        FROM model_usage_events WHERE {where}
                        GROUP BY model, kind, DATE(occurred_at) WITH ROLLUP
                        HAVING GROUPING(kind) = 0""",
                        params,
                    )
                rows = cur.fetchall()
        finally:
            self._release(conn)
        daily = {d: dict.fromkeys(COUNTERS, 0) for d in dates}
        total = dict.fromkeys(COUNTERS, 0)
        models = []
        decision_total = dict.fromkeys(COUNTERS, 0)
        decision_daily = {d: dict.fromkeys(COUNTERS, 0) for d in dates}
        for day, model, kind, *values in rows:
            counters = dict(zip(COUNTERS, (int(v or 0) for v in values)))
            if day is None:
                models.append({"model": model, "kind": kind, **counters})
                target = decision_total if kind == "decision" else total
            else:
                day_key = day.isoformat()[:10] if hasattr(day, "isoformat") else str(day)[:10]
                target = (decision_daily if kind == "decision" else daily).get(day_key)
            if target is not None:
                for k, value in counters.items():
                    target[k] += value
        series = [
            dict(
                date=d,
                llm_input=c["input_tokens"],
                llm_output=c["output_tokens"],
                embedding_input=c["embed_tokens"],
                decision_input=decision_daily[d]["input_tokens"],
                decision_output=decision_daily[d]["output_tokens"],
                total=c["input_tokens"]
                + c["output_tokens"]
                + c["embed_tokens"]
                + decision_daily[d]["input_tokens"]
                + decision_daily[d]["output_tokens"],
                llm_calls=c["llm_calls"],
                embedding_calls=c["embed_calls"],
            )
            for d, c in daily.items()
        ]
        return {
            "enabled": True,
            "persistent": True,
            "timezone": "UTC",
            "scope": {"account_id": account_id, "owner_spaces": list(owner_spaces)},
            "models": {
                "llm": ", ".join(sorted({m["model"] for m in models if m["kind"] == "llm"})),
                "decision": ", ".join(
                    sorted({m["model"] for m in models if m["kind"] == "decision"})
                ),
                "embedding": ", ".join(
                    sorted({m["model"] for m in models if m["kind"] == "embedding"})
                ),
            },
            "by_model": models,
            "today": series[-1],
            "series": series,
            "cumulative": {
                "total_tokens": total["input_tokens"]
                + total["output_tokens"]
                + total["embed_tokens"]
                + decision_total["input_tokens"]
                + decision_total["output_tokens"],
                "llm": {
                    **{
                        k: total[k]
                        for k in ("input_tokens", "output_tokens", "cache_read", "cache_write")
                    },
                    "total_tokens": total["input_tokens"] + total["output_tokens"],
                    "calls": total["llm_calls"],
                },
                "embedding": {"total_tokens": total["embed_tokens"], "calls": total["embed_calls"]},
                "decision": {
                    "input_tokens": decision_total["input_tokens"],
                    "output_tokens": decision_total["output_tokens"],
                    "total_tokens": decision_total["input_tokens"]
                    + decision_total["output_tokens"],
                    "calls": decision_total["llm_calls"],
                    "failed_calls": decision_total["failed_calls"],
                    "missing_usage_calls": decision_total["missing_usage_calls"],
                },
                "failed_calls": total["failed_calls"] + decision_total["failed_calls"],
                "missing_usage_calls": total["missing_usage_calls"]
                + decision_total["missing_usage_calls"],
                "local_cache_hits": total["local_cache_hits"],
            },
        }
