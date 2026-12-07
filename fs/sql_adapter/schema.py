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
