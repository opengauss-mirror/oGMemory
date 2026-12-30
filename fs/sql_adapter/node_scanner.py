# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Canonical-node scanner for the SQL storage adapter."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from core.enums import EventType, NON_INDEX_FEEDBACK_EVENTS
from core.models import ContextNode
from fs.sql_adapter.dialect import SQLDialect, resolve_sql_dialect
from fs.sql_adapter.pool import PoolAdapterMixin
from fs.sql_adapter.sql_context_fs import committed_node_metadata
from fs.sql_adapter.tenant_fence import account_fence_scope


def _best_effort_rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


class SQLCanonicalNodeScanner:
    """Page through active SQL nodes using the shared storage pool."""

    def __init__(
        self,
        pool,
        *,
        hydrate_nodes: Callable[[list[ContextNode]], Iterable[ContextNode]] | None = None,
        statement_timeout_ms: int = 30_000,
    ) -> None:
        if statement_timeout_ms < 1:
            raise ValueError("statement_timeout_ms must be positive")
        self._pool = pool
        self._hydrate_nodes = hydrate_nodes
        self._statement_timeout_ms = statement_timeout_ms
        self._fenced_connection: ContextVar[tuple[str, Any] | None] = ContextVar(
            f"sql_scanner_fence_{id(self)}", default=None,
        )

    @contextmanager
    def account_fence(self, account_id: str) -> Iterator[None]:
        """Hold a shared main-storage account fence across an entire lexical backfill."""
        dialect = self._dialect
        if not dialect.capabilities.supports_rls:
            yield
            return
        conn = self._pool.get_connection(validate=False)
        discard = False
        try:
            PoolAdapterMixin.bind_tenant(conn, account_id, dialect=dialect, wait_for_fence=False)
            token = self._fenced_connection.set((account_id, conn))
            try:
                with account_fence_scope(conn, account_id):
                    yield
            finally:
                self._fenced_connection.reset(token)
            conn.rollback()
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                discard = True
            raise
        finally:
            if discard and hasattr(self._pool, "discard_connection"):
                self._pool.discard_connection(conn)
            else:
                self._pool.return_connection(conn)

    @property
    def _dialect(self) -> SQLDialect:
        dialect = getattr(self._pool, "sql_dialect", None)
        return dialect if isinstance(dialect, SQLDialect) else resolve_sql_dialect("postgresql")

    def _set_statement_timeout(self, cur) -> None:
        self._dialect.set_statement_timeout(cur, self._statement_timeout_ms)

    def projection_is_quiescent(self, *, account_id: str) -> bool:
        """Return whether canonical lexical projection work has settled."""
        dialect = self._dialect
        excluded = (EventType.EXTRACT_AGENT_MEMORY.value, "PROJECT_GRAPH", *NON_INDEX_FEEDBACK_EVENTS)
        placeholders = ", ".join(["%s"] * len(excluded))
        conn = self._pool.get_connection(validate=False)
        try:
            PoolAdapterMixin.bind_tenant(conn, account_id, dialect=dialect)
            with conn.cursor() as cur, dialect.statement_timeout(cur, self._statement_timeout_ms):
                cur.execute(
                    f"""
                    SELECT 1 FROM outbox_events
                    WHERE account_id=%s
                      AND status IN ('PENDING','PROCESSING')
                      AND event_type NOT IN ({placeholders})
                    LIMIT 1
                    """,
                    (account_id, *excluded),
                )
                pending = cur.fetchone()
            conn.rollback()
            return pending is None
        except Exception:
            _best_effort_rollback(conn)
            raise
        finally:
            self._pool.return_connection(conn)

    def scan_active_nodes(
        self,
        *,
        account_id: str,
        owner_spaces: Sequence[str],
        page_size: int,
    ) -> Iterator[ContextNode]:
        dialect = self._dialect
        last_uri = ""
        scopes = list(dict.fromkeys(str(scope) for scope in owner_spaces if scope))
        while scopes:
            scope_sql, scope_params = dialect.in_clause("owner_space", scopes)
            fenced = self._fenced_connection.get()
            reused = fenced is not None and fenced[0] == account_id
            conn = fenced[1] if reused else self._pool.get_connection(validate=False)
            try:
                if not reused:
                    PoolAdapterMixin.bind_tenant(conn, account_id, dialect=dialect)
                with conn.cursor() as cur, self._dialect.statement_timeout(cur, self._statement_timeout_ms):
                    cur.execute(
                        f"""
                        SELECT uri, context_type, category, level, owner_space,
                               abstract, overview, content, metadata, created_at, version
                        FROM context_nodes
                        WHERE account_id=%s AND status='ACTIVE'
                          AND {scope_sql} AND uri>%s
                        ORDER BY uri LIMIT %s
                        """,
                        (account_id, *scope_params, last_uri, page_size),
                    )
                    rows = cur.fetchall()
                if not reused:
                    conn.rollback()
            except Exception:
                if not reused:
                    _best_effort_rollback(conn)
                raise
            finally:
                if not reused:
                    self._pool.return_connection(conn)
            if not rows:
                return
            nodes = []
            for row in rows:
                nodes.append(ContextNode(
                    uri=str(row[0]),
                    context_type=str(row[1]),
                    category=str(row[2]),
                    level=int(row[3]),
                    owner_space=str(row[4]),
                    abstract=str(row[5] or ""),
                    overview=str(row[6] or ""),
                    content=str(row[7] or ""),
                    metadata=committed_node_metadata(row[8], row[9], row[10]),
                ))
            yield from self._hydrate_nodes(nodes) if self._hydrate_nodes is not None else nodes
            last_uri = str(rows[-1][0])
            if len(rows) < page_size:
                return
