# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Thread-safe shared connection pool for all SQL stores.

All SQL-backed stores (SQLContextFS, SQLOutboxStore, SQLRelationStore,
SQLSessionArchiveStore) share one pool instance so that:

1. Connection count stays bounded (one pool, not N stores × pool_size).
2. Cross-store operations (e.g. write_node + outbox INSERT) can use the
   same connection for a single atomic transaction.

The pool enforces a hard cap on total connections (idle + active) via a
semaphore.  When ``pool_size`` connections are already checked out, the
next ``get_connection()`` call blocks until one is returned.
"""

import ipaddress
import logging
import os
import selectors
import socket
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager, suppress

from fs.sql_adapter.dialect import (
    OPENGAUSS,
    SQLDialect,
    infer_sql_driver_for_dialect_or_dsn,
    normalize_sql_dialect,
    resolve_sql_dialect,
    supports_namespace_probe,
)
from fs.sql_adapter.dialect import (
    dialect_from_server_version as _dialect_from_server_version,
)
from fs.sql_adapter.driver import (
    Psycopg2Driver,
    PyMySQLDriver,
    SQLDriver,
)

try:
    import psycopg2

    _HAS_PSYCOPG2 = True
except ImportError:
    _HAS_PSYCOPG2 = False
    psycopg2 = None

logger = logging.getLogger(__name__)
_dns_slots = threading.BoundedSemaphore(4)
DEFAULT_SESSION_MUTATION_LIMIT = 8


@contextmanager
def sql_transaction_outcome(connection, *, write=True, commit_if=None):
    """Report rollback before COMMIT separately from a failed COMMIT.

    The yielded callback lets batch writers commit intermediate transactions
    using the same result tracking as the final commit. For a write-capable
    read, commit_if can skip committing when no changes were made.
    """
    committing = False

    def commit():
        nonlocal committing
        committing = True
        connection.commit()
        committing = False

    try:
        yield commit
        if write and (commit_if is None or commit_if()):
            commit()
            return
    except BaseException as exc:
        if committing:
            exc.sql_commit_failed = True
        try:
            connection.rollback()
        except BaseException as rollback_error:
            if not isinstance(exc, Exception):
                mark_connection_unusable(exc, "rollback")
                raise exc from rollback_error
            mark_connection_unusable(rollback_error, "rollback")
            raise rollback_error from exc
        if not committing:
            exc.sql_rollback_confirmed = True
        raise

    try:
        connection.rollback()
    except BaseException as exc:
        mark_connection_unusable(exc, "rollback")
        raise


def sql_write_rejected(error):
    # A backend rejection settles a COMMIT or autocommit DDL. Transport and
    # unknown completion errors (including 40003) must retain the permit.
    return (
        Psycopg2Driver().is_write_rejected(error)
        or PyMySQLDriver().is_write_rejected(error)
    )


def sql_write_settled(error):
    if not sql_connection_reusable(error):
        return False
    if getattr(error, "sql_commit_failed", False):
        return sql_write_rejected(error)
    return (getattr(error, "sql_rollback_confirmed", False) is True
            or getattr(error, "write_not_started", False) is True)


def mark_connection_unusable(target, stage):
    vars(target).setdefault("sql_unusable_stage", stage)

def sql_connection_reusable(error):
    pending, seen = [error], set()
    while pending:
        exc = pending.pop()
        if exc is None or id(exc) in seen:
            continue
        seen.add(id(exc))
        if getattr(exc, "sql_unusable_stage", None):
            return False
        pending.extend((exc.__cause__, exc.__context__))
    return True


@contextmanager
def pooled_sql_connection(borrow, release, discard):
    from core.errors import before_persistent_write

    with before_persistent_write():
        connection = borrow()
    reusable = True
    try:
        yield connection
    except BaseException as exc:
        reusable = sql_connection_reusable(exc)
        raise
    finally:
        (release if reusable else discard)(connection)


@contextmanager
def pooled_sql_transaction(borrow, release, discard, *, write=True):
    with pooled_sql_connection(borrow, release, discard) as connection:
        with sql_transaction_outcome(connection, write=write):
            yield connection


@contextmanager
def _schema_lease(conn, driver, release, discard):
    previous, reusable = None, False
    try:
        previous = driver.get_autocommit(conn)
        yield conn
        reusable = driver.get_autocommit(conn) == previous
    except BaseException as exc:
        if previous is not None and sql_connection_reusable(exc):
            try:
                if getattr(exc, "sql_rollback_confirmed", False) is not True:
                    conn.rollback()
                reusable = driver.get_autocommit(conn) == previous
            except BaseException as cleanup:
                mark_connection_unusable(exc, "rollback")
                raise exc from cleanup
        raise
    finally:
        if isinstance(getattr(conn, "sql_unusable_stage", None), str):
            reusable = False
        (release if reusable else discard)(conn)


def grant_schema_access(conn, roles, *, expected_schema=None, dialect=None):
    """Grant initialized tables and sequences to the configured runtime roles."""
    if not roles:
        return
    from psycopg2 import sql
    with conn.cursor() as cur:
        cur.execute("SELECT current_schema()")
        schema, = cur.fetchone()
        if expected_schema and schema != expected_schema:
            raise ValueError("openGauss owner search_path changed during schema initialization")
        namespace = sql.Identifier(schema)
        identities = sql.SQL(", ").join(sql.Identifier(role) for role in roles)
        for statement in (
            "GRANT USAGE ON SCHEMA {} TO {}",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT USAGE, SELECT ON SEQUENCES TO {}",
        ):
            cur.execute(sql.SQL(statement).format(namespace, identities))
        for kinds, statement in (
            (["r", "p", "v", "m", "f"], "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {} TO {}"),
            (["S"], "GRANT USAGE, SELECT ON SEQUENCE {} TO {}"),
        ):
            cur.execute(
                "SELECT c.relname FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname=%s AND c.relkind::text=ANY(%s) "
                "AND c.relowner=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname=current_user) "
                "ORDER BY c.relname",
                (schema, kinds),
            )
            relations = [sql.Identifier(schema, name) for (name,) in cur.fetchall()]
            if relations:
                cur.execute(sql.SQL(statement).format(sql.SQL(", ").join(relations), identities))
        if dialect == OPENGAUSS:
            # BIGSERIAL uses relkind z. Only the owned Outbox counter needs nextval.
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
    conn.commit()


def validate_runtime_role(conn, dialect="postgresql", *, deadline=None):
    """Return the ordinary runtime identity after checking its RLS privileges."""
    with conn.cursor() as cur:
        def query(statement):
            if deadline is not None:
                remaining_seconds(deadline)
            cur.execute(statement)
            if deadline is not None:
                wait_for_postgres(conn, deadline)

        query(
            "SELECT attname FROM pg_catalog.pg_attribute "
            "WHERE attrelid='pg_catalog.pg_roles'::regclass AND attnum>0 "
            "AND NOT attisdropped AND attname IN ('rolsuper','rolbypassrls','rolsystemadmin')"
        )
        attributes = {row[0] for row in cur.fetchall()}
        columns = [name for name in ("rolsuper", "rolbypassrls", "rolsystemadmin") if name in attributes]
        query("SELECT rolname" + "".join(", " + name for name in columns)
              + " FROM pg_catalog.pg_roles WHERE rolname=current_user")
        row = cur.fetchone()
        if not row or any(row[1:]):
            raise RuntimeError("Database isolation requires an ordinary runtime role")
        role = row[0]
        query(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE c.relowner=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname=current_user) "
            "AND c.relkind IN ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema') "
            "AND n.nspname NOT LIKE 'pg_toast%')"
        )
        if cur.fetchone()[0]:
            raise RuntimeError("Database isolation requires runtime and schema owner roles to differ")
    if deadline is None:
        conn.rollback()
    return role


def sql_connection_identity(dsn, dialect=None):
    """Conservative identity for sharing an authenticated SQL session.

    Ignore only transport/diagnostic settings. Credentials, options (including
    search_path), endpoints and all unknown settings must still match.
    """
    driver = infer_sql_driver_for_dialect_or_dsn(dialect or "auto", dsn)
    return driver.connection_identity(dsn)


def sql_connections_match(left: str | None, right: str | None) -> bool:
    """Check whether both DSNs can use the same authenticated connection."""
    if not left or not right:
        return False
    return left == right or sql_connection_identity(left) == sql_connection_identity(right)


def _is_mysql_style_connection(conn) -> bool:
    """Detect real PyMySQL or plain fake MySQL connections without matching MagicMock."""
    cls_open = getattr(type(conn), "open", None)
    if isinstance(cls_open, (bool, property)):
        return True
    inst_dict = getattr(conn, "__dict__", None)
    return isinstance(inst_dict, dict) and isinstance(inst_dict.get("open"), bool)


_MYSQL_PROBE_TIMEOUT_SECONDS = 3.0


def _effective_probe_timeout(current, cap=_MYSQL_PROBE_TIMEOUT_SECONDS):
    if isinstance(current, (int, float)) and not isinstance(current, bool) and current > 0:
        return min(float(current), float(cap))
    return float(cap)


def is_connection_alive(conn, dialect=None):
    """Validate an idle session without leaving a transaction open."""
    if dialect is not None:
        return resolve_sql_dialect(dialect).is_connection_alive(conn)
    if _is_mysql_style_connection(conn):
        if not conn.open:
            return False
        had_read, prev_read = hasattr(conn, "_read_timeout"), getattr(conn, "_read_timeout", None)
        had_write, prev_write = hasattr(conn, "_write_timeout"), getattr(conn, "_write_timeout", None)
        sock = getattr(conn, "_sock", None)
        has_timeout = sock is not None and callable(getattr(sock, "gettimeout", None)) and callable(getattr(sock, "settimeout", None))
        prev_timeout = None
        try:
            probe_sec = float(_MYSQL_PROBE_TIMEOUT_SECONDS)
            if had_read:
                conn._read_timeout = _effective_probe_timeout(prev_read, probe_sec)
            if had_write:
                conn._write_timeout = _effective_probe_timeout(prev_write, probe_sec)
            if has_timeout:
                prev_timeout = sock.gettimeout()
                sock.settimeout(_effective_probe_timeout(prev_timeout, probe_sec))
            with conn.cursor() as cur:
                cur.execute(f"SELECT /*+ MAX_EXECUTION_TIME({max(1, int(probe_sec * 1000))}) */ 1")
                cur.fetchone()
            conn.rollback()
            return True
        except Exception:
            with suppress(Exception):
                conn.close()
            return False
        finally:
            if getattr(conn, "open", False):
                if had_read:
                    conn._read_timeout = prev_read
                if had_write:
                    conn._write_timeout = prev_write
                if has_timeout:
                    with suppress(Exception):
                        sock.settimeout(prev_timeout)
    if getattr(conn, "closed", 0) != 0:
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


def remaining_seconds(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('PostgreSQL operation deadline elapsed')
    return remaining


def _resolved_hosts(dsn, deadline):
    """Resolve TCP names before libpq, with bounded DNS workers and caller wait."""
    options = psycopg2.extensions.parse_dsn(dsn)
    hosts = options.get('host', os.environ.get('PGHOST', '')).split(',')
    addresses = options.get('hostaddr', os.environ.get('PGHOSTADDR', '')).split(',')
    ports = options.get('port', os.environ.get('PGPORT', '5432')).split(',')

    def needs_dns(index, host):
        if not host or host.startswith(('/', '@')) or (index < len(addresses) and addresses[index]):
            return False
        try:
            ipaddress.ip_address(host)
            return False
        except ValueError:
            return True

    if not any(needs_dns(index, host) for index, host in enumerate(hosts)):
        return {}
    if not _dns_slots.acquire(timeout=remaining_seconds(deadline)):
        raise TimeoutError('PostgreSQL DNS slot deadline elapsed')
    result = Future()

    def resolve():
        try:
            resolved = []
            resolution_error = None
            for index, host in enumerate(hosts):
                port = ports[index] if len(ports) > 1 else ports[0]
                address = addresses[index] if index < len(addresses) else ''
                if address or not host or host.startswith(('/', '@')):
                    resolved.append((host, address, port))
                    continue
                try:
                    infos = socket.getaddrinfo(host, port or 5432, type=socket.SOCK_STREAM)
                except socket.gaierror as exc:
                    resolution_error = exc
                    continue
                for address in dict.fromkeys(info[4][0] for info in infos):
                    resolved.append((host, address, port))
            if not resolved:
                raise resolution_error or psycopg2.OperationalError('No PostgreSQL host addresses')
            result.set_result({
                'host': ','.join(host for host, _, _ in resolved),
                'hostaddr': ','.join(address for _, address, _ in resolved),
                'port': ','.join(port for _, _, port in resolved),
            })
        except Exception as exc:
            result.set_exception(psycopg2.OperationalError(str(exc)))
        finally:
            _dns_slots.release()

    try:
        threading.Thread(target=resolve, daemon=True, name='postgres-dns').start()
    except Exception:
        _dns_slots.release()
        raise
    return result.result(timeout=remaining_seconds(deadline))


def wait_for_postgres(conn, deadline):
    from psycopg2.extensions import POLL_OK, POLL_READ, POLL_WRITE

    while True:
        remaining = remaining_seconds(deadline)
        state = conn.poll()
        if state == POLL_OK:
            return
        if state not in (POLL_READ, POLL_WRITE):
            raise psycopg2.OperationalError(f'Unexpected PostgreSQL poll state: {state}')
        with selectors.DefaultSelector() as selector:
            selector.register(conn, selectors.EVENT_READ if state == POLL_READ else selectors.EVENT_WRITE)
            if not selector.select(remaining):
                raise TimeoutError('PostgreSQL operation deadline elapsed')


@contextmanager
def _deadline_connection(connection_string, deadline):
    addresses = _resolved_hosts(connection_string, deadline)
    remaining_seconds(deadline)
    conn = psycopg2.connect(connection_string, async_=True, **addresses)
    try:
        wait_for_postgres(conn, deadline)
        yield conn
    finally:
        conn.close()


def dialect_from_server_version(version, *, driver_name=None):
    return _dialect_from_server_version(version, driver_name=driver_name)


def resolve_connection_dialect(value, connection_string, connect_timeout_seconds=10, *, deadline=None):
    """Resolve an automatic dialect within one client-side connection/query budget."""
    if normalize_sql_dialect(value) != "auto":
        return resolve_sql_dialect(value)
    local_deadline = time.monotonic() + connect_timeout_seconds
    deadline = local_deadline if deadline is None else min(deadline, local_deadline)
    driver = infer_sql_driver_for_dialect_or_dsn("auto", connection_string)
    if driver.name != "psycopg2":
        with driver.deadline_connection(connection_string, deadline) as conn:
            with conn.cursor() as cursor:
                cursor.execute("SELECT VERSION()")
                row = cursor.fetchone()
                return dialect_from_server_version(row[0] if row else "", driver_name=driver.name)
    with _deadline_connection(connection_string, deadline) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT version()")
            wait_for_postgres(conn, deadline)
            return dialect_from_server_version(cursor.fetchone()[0], driver_name="psycopg2")


def resolve_owner_namespace(dialect, owner_dsn, deadline, *, schema_pool=None) -> str | None:
    """Plan the first DDL namespace before opening any runtime connections."""
    if not supports_namespace_probe(dialect.driver):
        return None
    query = dialect.namespace_query() if owner_dsn else None
    if not query:
        return getattr(schema_pool, "_owner_namespace", None)

    from fs.sql_adapter.resource_identity import probe_owner_namespace

    with _deadline_connection(owner_dsn, deadline) as conn:
        return probe_owner_namespace(conn, query, deadline=deadline)


class SharedConnectionPool:
    """Process-level, thread-safe psycopg2 connection pool.

    ``pool_size`` caps the total number of live connections (idle + active).
    ``get_connection()`` blocks when the cap is reached until a connection
    is returned.

    Idle connections are validated by default before reuse. Callers whose
    operations are independently bounded and retried may skip the preflight.

    Usage::

        pool = SharedConnectionPool(dsn="...", pool_size=10)
        conn = pool.get_connection()
        try:
            ...
            conn.commit()
        except:
            conn.rollback()
            raise
        finally:
            pool.return_connection(conn)
    """

    def __init__(
        self,
        connection_string: str,
        pool_size: int = 10,
        connect_timeout_seconds: int = 10,
        dialect: str | SQLDialect = "postgresql",
        *, deadline=None, schema_connection_string=None, enforce_db_isolation=False,
        schema_grant_roles=(), schema_pool=None,
    ):
        if connect_timeout_seconds < 1:
            raise ValueError("connect_timeout_seconds must be positive")
        driver = infer_sql_driver_for_dialect_or_dsn(dialect, connection_string)
        if driver.name == "psycopg2":
            if not _HAS_PSYCOPG2:
                raise ImportError(
                    "psycopg2 is required for SharedConnectionPool. "
                    "Install with: pip install psycopg2-binary"
                )
        else:
            driver.require_available("SharedConnectionPool")
        self._connection_string = connection_string
        limit = time.monotonic() + connect_timeout_seconds
        deadline = limit if deadline is None else min(limit, deadline)
        self._dialect = resolve_connection_dialect(
            dialect, connection_string, connect_timeout_seconds, deadline=deadline
        )
        self._driver = self._dialect.driver
        self._connect_timeout_seconds = connect_timeout_seconds
        self._schema_connection_string = schema_connection_string
        self._owner_namespace = resolve_owner_namespace(
            self._dialect, schema_connection_string, deadline, schema_pool=schema_pool
        )
        self._schema_grant_roles = tuple(schema_grant_roles)
        if self._owner_namespace:
            from fs.sql_adapter.resource_identity import RuntimeSchema

            roles = (self._schema_grant_roles or None) if schema_connection_string else schema_pool._schema_grant_roles
            plan = RuntimeSchema(self._owner_namespace, roles)
            self._connection_string = plan.dsn(connection_string)
            if self._connection_string == connection_string or roles is not None:
                with _deadline_connection(self._connection_string, deadline) as conn:
                    if plan.target(conn, deadline=deadline)[1] != self._owner_namespace:
                        raise ValueError("openGauss runtime search_path differs from the owner schema")
        self._schema_pool = schema_pool
        self.enforce_db_isolation = enforce_db_isolation
        self._pool_size = pool_size
        self._pool: list = []
        self._lock = threading.Lock()
        # Semaphore limits total concurrent connections to pool_size
        self._semaphore = threading.Semaphore(pool_size)
        # Session mutations reserve dedicated connections alongside the shared pool.
        self.session_mutation_slots = threading.BoundedSemaphore(
            max(DEFAULT_SESSION_MUTATION_LIMIT, pool_size)
        )

    @property
    def connection_string(self) -> str:
        return self._connection_string

    @property
    def dialect(self) -> str:
        return self._dialect.name

    @property
    def sql_dialect(self) -> SQLDialect:
        return self._dialect

    @property
    def sql_driver(self) -> SQLDriver:
        return self._driver

    def _is_connection_alive(self, conn) -> bool:
        """Check that an idle connection is still usable."""
        return self._dialect.is_connection_alive(conn)

    def _open_new_connection(self):
        if self._driver.name == "psycopg2":
            return psycopg2.connect(
                self._connection_string,
                connect_timeout=self._connect_timeout_seconds,
            )
        return self._driver.connect(
            self._connection_string,
            connect_timeout=self._connect_timeout_seconds,
        )

    def get_connection(
        self,
        timeout: float | None = 30.0,
        *,
        validate: bool = True,
    ):
        """Borrow a connection (blocks if pool is exhausted).

        Args:
            timeout: Seconds to wait for a free slot. ``None`` waits forever.
                     Raises ``RuntimeError`` on timeout.

        Returns:
            A live database connection.
        """
        acquired = self._semaphore.acquire(timeout=timeout)
        if not acquired:
            raise RuntimeError(
                f"SharedConnectionPool: timed out waiting for a connection "
                f"slot (pool_size={self._pool_size})"
            )

        while True:
            with self._lock:
                if not self._pool:
                    break
                conn = self._pool.pop()
            if not self._driver.is_closed(conn) and (not validate or self._is_connection_alive(conn)):
                return conn
            # The acquired slot remains reserved while unusable idle
            # connections are discarded and replaced.

        try:
            conn = self._open_new_connection()
            try:
                if self.enforce_db_isolation:
                    validate_runtime_role(conn, self.dialect)
                return conn
            except Exception:
                conn.close()
                raise
        except Exception:
            # Connection creation failed — release the slot
            self._semaphore.release()
            raise

    def return_connection(self, conn):
        """Return a connection to the pool for reuse."""
        closed = self._driver.is_closed(conn)
        with self._lock:
            if len(self._pool) < self._pool_size and not closed:
                self._pool.append(conn)
                self._semaphore.release()
                return
        # Pool full or connection closed — discard
        if not closed:
            conn.close()
        self._semaphore.release()

    def discard_connection(self, conn):
        """Retire an unconfirmed session without returning it to idle reuse."""
        try:
            conn.close()
        finally:
            self._semaphore.release()

    @contextmanager
    def schema_connection(self):
        """Borrow the schema initializer's connection."""
        from core.errors import before_persistent_write

        if self._schema_pool is not None:
            with self._schema_pool.schema_connection() as conn:
                yield conn
            return
        if self._schema_connection_string:
            grant_runtime_access = self._driver.name == "psycopg2"
            roles = self._schema_grant_roles
            if grant_runtime_access and not roles:
                with pooled_sql_transaction(self.get_connection, self.return_connection,
                                            self.discard_connection, write=False) as runtime:
                    from fs.sql_adapter.resource_identity import runtime_grant_roles
                    roles = runtime_grant_roles(runtime, roles)
            with before_persistent_write():
                conn = self._driver.connect(
                    self._schema_connection_string, connect_timeout=self._connect_timeout_seconds,
                )
            try:
                yield conn
                if grant_runtime_access:
                    grant_schema_access(
                        conn, roles, expected_schema=self._owner_namespace, dialect=self._dialect.name,
                    )
                else:
                    conn.commit()
            finally:
                conn.close()
        else:
            with before_persistent_write():
                conn = self.get_connection()
            with _schema_lease(conn, self.sql_driver, self.return_connection, self.discard_connection):
                yield conn

    @contextmanager
    def deadline_connection(self, deadline):
        """Use a bounded, nonblocking session within the shared connection limit."""
        if not self._semaphore.acquire(timeout=remaining_seconds(deadline)):
            raise TimeoutError(f"{self._dialect.name} connection slot deadline elapsed")
        try:
            # Replace one idle session so the physical connection cap also holds.
            with self._lock:
                idle = self._pool.pop() if self._pool else None
            if idle is not None and not self._driver.is_closed(idle):
                with suppress(Exception):
                    idle.close()
            if self._driver.name == "psycopg2":
                with _deadline_connection(self._connection_string, deadline) as conn:
                    if self.enforce_db_isolation:
                        validate_runtime_role(conn, self.dialect, deadline=deadline)
                    yield conn
            else:
                with self._driver.deadline_connection(self._connection_string, deadline) as conn:
                    yield conn
        finally:
            self._semaphore.release()

    def close_all(self):
        """Close every idle connection in the pool (for shutdown / tests)."""
        with self._lock:
            while self._pool:
                conn = self._pool.pop()
                if not self._driver.is_closed(conn):
                    conn.close()


class _DialectAwareMethod:
    """Support both static class calls and instance calls carrying ``self.sql_dialect``."""

    def __init__(self, func):
        self._func = func

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self._func

        def _bound(*args, **kwargs):
            if "dialect" not in kwargs:
                dialect = getattr(obj, "_dialect", None)
                if not isinstance(dialect, SQLDialect) and not (isinstance(dialect, str) and dialect != "auto"):
                    dialect = getattr(obj, "_sql_dialect", None)
                if isinstance(dialect, SQLDialect) or (isinstance(dialect, str) and dialect != "auto"):
                    kwargs["dialect"] = dialect
            return self._func(*args, **kwargs)

        return _bound


def _resolve_active_dialect(dialect, guard):
    if dialect is not None:
        return resolve_sql_dialect(dialect)
    if guard is not None:
        guard_dialect = getattr(guard, "sql_dialect", None)
        return (
            guard_dialect
            if isinstance(guard_dialect, SQLDialect)
            else resolve_sql_dialect(guard.dialect)
        )
    return None


class PoolAdapterMixin:
    """Mixin that adds optional shared-pool support to a SQL store.

    Subclasses may rely on the mixin's standalone (no-pool) connection
    pool: a hard cap on **total live** connections (idle + checked-out)
    enforced with a semaphore, so N concurrent ``_get_connection`` calls
    queue for a slot instead of each opening their own connection.  When
    a shared ``SharedConnectionPool`` is provided, its bounded methods
    are bound to the instance instead.

    Usage in a store::

        class SQLSomeStore(PoolAdapterMixin):
            def __init__(self, connection_string=None, pool_size=5, pool=None):
                self._init_pool(pool, connection_string, pool_size)
                self._ensure_table()

    Subclasses that patch ``psycopg2`` at module level (for unit tests)
    override ``_create_connection`` to use their module reference.

    Timeout semantics (P3-2): the two pool wirings differ by design —
    the standalone path's ``_get_connection(timeout=None)`` **blocks
    forever** waiting for a free slot, while a shared
    ``SharedConnectionPool.get_connection`` defaults to ``timeout=30.0``
    and raises ``PoolTimeout`` after 30 s. The same call site can thus
    hang or raise depending on wiring; long-lived batch consumers that
    must not hang should pass an explicit ``timeout=``.
    """

    def _init_pool(
        self,
        pool,
        connection_string,
        pool_size,
        dialect="postgresql",
    ):
        """Initialise pool wiring. Call from ``__init__``."""
        self._shared_pool = pool
        if pool is not None:
            self._connection_string = pool.connection_string
            self._dialect = pool.sql_dialect
            self._sql_dialect = self._dialect.name
            self._get_connection = pool.get_connection
            self._return_connection = self._return_shared_connection
        else:
            if not connection_string:
                raise ValueError("connection_string is required when pool is not provided")
            self._connection_string = connection_string
            self._dialect = resolve_connection_dialect(dialect, connection_string)
            self._sql_dialect = self._dialect.name
            self._pool_size = pool_size
            self._pool: list = []
            # Guards the idle-queue length check + append/pop, and bounds
            # total live connections (idle + active) so concurrent
            # borrowers queue for a slot instead of over-connecting.
            self._lock = threading.Lock()
            self._semaphore = threading.Semaphore(max(1, pool_size))

        # Wrap both shared-pool aliases and the standalone pool methods
        # with the session-mutation guard (SQL archive safety net).
        from fs.sql_adapter.session_mutation import guard_pool_methods
        guard_pool_methods(self, self._connection_string)

    def _return_shared_connection(self, conn):
        self._shared_pool.return_connection(conn)

    def _discard_connection(self, conn):
        if getattr(self, '_shared_pool', None) is not None:
            self._shared_pool.discard_connection(conn)
            return
        try:
            conn.close()
        finally:
            if (slot := getattr(self, '_semaphore', None)) is not None:
                slot.release()

    def _borrowed_connection(self):
        return pooled_sql_connection(self._get_connection, self._return_connection, self._discard_connection)

    def _connection_transaction(self, *, write=True):
        return pooled_sql_transaction(self._get_connection, self._return_connection,
                                      self._discard_connection, write=write)

    @contextmanager
    def _schema_connection(self):
        from core.errors import before_persistent_write
        pool = getattr(self, "_shared_pool", None)
        if pool is not None and callable(getattr(type(pool), "schema_connection", None)):
            with pool.schema_connection() as conn:
                yield conn
        else:
            with before_persistent_write():
                conn = self._get_connection()
            with _schema_lease(conn, self.sql_driver, self._return_connection, self._discard_connection):
                yield conn

    # ------------------------------------------------------------------
    # Standalone (no shared pool) connection management
    # ------------------------------------------------------------------

    def _create_connection(self):
        """Open a new database connection.

        Subclasses whose unit tests patch ``psycopg2`` at their own module
        level must override this to use their module reference when running on
        PostgreSQL/openGauss.
        """
        driver = self.sql_dialect.driver
        if driver.name == "psycopg2":
            import psycopg2

            return psycopg2.connect(self._connection_string)
        return driver.connect(self._connection_string)

    def _pooled_connection_alive(self, conn) -> bool:
        """Liveness check for a pooled connection on borrow.

        Default is the cheap closed flag; subclasses that must survive
        database restarts / network drops override this with a round-trip
        validation (e.g. ``is_connection_alive``). Fresh connections from
        ``_create_connection`` are never validated.
        """
        return not self.sql_dialect.driver.is_closed(conn)

    def _standalone_get_connection(self, timeout=None):
        """Borrow a standalone connection (blocks if the cap is reached).

        ``timeout=None`` blocks until a slot frees up; a numeric ``timeout``
        raises ``RuntimeError`` when it elapses.  Dead pooled connections
        are discarded (loop) until the pool is empty, then a fresh
        connection is opened.  Objects built via ``__new__`` (no
        ``_init_pool``) fall back to the legacy unbounded pop-or-create
        path.
        """
        semaphore = getattr(self, "_semaphore", None)
        if semaphore is None:
            pool = getattr(self, "_pool", None)
            while pool:
                conn = pool.pop()
                if self._pooled_connection_alive(conn):
                    return conn
                # Defensive close for symmetry with the semaphore path
                # (the conn may already be closed; never raise here).
                try:
                    conn.close()
                except Exception:
                    pass
            return self._create_connection()
        if timeout is None:
            semaphore.acquire()
        elif not semaphore.acquire(timeout=timeout):
            raise RuntimeError(
                f"{type(self).__name__}: timed out waiting for a connection "
                f"slot (pool_size={self._pool_size})"
            )
        try:
            while True:
                with self._lock:
                    conn = self._pool.pop() if self._pool else None
                if conn is None:
                    return self._create_connection()
                if self._pooled_connection_alive(conn):
                    return conn
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception:
            semaphore.release()
            raise

    def _standalone_return_connection(self, conn):
        """Return a standalone connection; always release its slot."""
        closed = self.sql_dialect.driver.is_closed(conn)
        semaphore = getattr(self, "_semaphore", None)
        if semaphore is None:
            pool = getattr(self, "_pool", None)
            if (
                pool is not None
                and len(pool) < getattr(self, "_pool_size", 0)
                and not closed
            ):
                pool.append(conn)
            elif not closed:
                conn.close()
            return
        try:
            with self._lock:
                if len(self._pool) < self._pool_size and not closed:
                    self._pool.append(conn)
                    return
            if not closed:
                conn.close()
        finally:
            semaphore.release()

    def _get_connection(self, timeout=None):
        return self._standalone_get_connection(timeout=timeout)

    def _return_connection(self, conn):
        self._standalone_return_connection(conn)

    @property
    def sql_dialect(self) -> SQLDialect:
        dialect = getattr(self, "_dialect", None)
        if dialect is None:
            dialect = resolve_sql_dialect(getattr(self, "_sql_dialect", None))
            self._dialect = dialect
        return dialect

    @property
    def sql_driver(self) -> SQLDriver:
        return self.sql_dialect.driver

    @_DialectAwareMethod
    def bind_context(conn_or_ctx, ctx=None, *, session_id=None, dialect=None, wait_for_fence=True):
        conn = conn_or_ctx if ctx is not None else None
        ctx = ctx if ctx is not None else conn_or_ctx
        from fs.sql_adapter.session_mutation import active_session_guard
        guard = active_session_guard()
        if guard is not None:
            guard.check_context(ctx)
            if session_id is not None and session_id != guard.ctx.session_id:
                guard.poison("SQL archive operation changed its mutation session")
                guard.check_active()
        if conn is not None:
            from core.tenant_scope import DBTenantScope, current_tenant_scope
            scope = current_tenant_scope()
            if scope is None:
                scope = DBTenantScope.from_context(ctx)
            elif scope.account_id != ctx.account_id:
                raise PermissionError("Database scope account differs from request context")
            active_dialect = _resolve_active_dialect(dialect, guard)
            if active_dialect is not None and not active_dialect.capabilities.supports_rls:
                return
            PoolAdapterMixin.bind_scope(conn, scope, wait_for_fence=wait_for_fence)

    @_DialectAwareMethod
    def bind_scope(conn, scope, *, wait_for_fence=True, dialect=None):
        from core.operation_deadline import check_deadline
        from core.tenant_scope import current_tenant_scope
        current = current_tenant_scope()
        if current is not None:
            if current.account_id != scope.account_id:
                raise PermissionError("Database transaction scope changed account")
            if current.scope_mode == "strict":
                scope = current
        from fs.sql_adapter.session_mutation import active_session_guard
        guard = active_session_guard()
        if guard is not None:
            if scope.account_id != guard.ctx.account_id:
                guard.poison("mutation tenant does not match its owning session")
            guard.check_active()
        active_dialect = _resolve_active_dialect(dialect, guard)
        if active_dialect is not None and not active_dialect.capabilities.supports_rls:
            return
        if _is_mysql_style_connection(conn):
            return
        with conn.cursor() as cur:
            for name, value in scope.settings():
                check_deadline()
                cur.execute(f"SET LOCAL {name} = %s", (value,))
            if scope.worker_mode != "tenant_purge":
                from fs.sql_adapter.tenant_fence import lock_active_account

                lock_active_account(conn, cur, scope.account_id, wait=wait_for_fence)

    @_DialectAwareMethod
    def bind_tenant(
        conn,
        account_id: str,
        *,
        dialect: str | SQLDialect | None = None,
        wait_for_fence: bool = True,
    ) -> None:
        """Bind tenant identity to the current transaction for RLS-capable dialects.

        Must be called at the start of every transaction that touches
        tenant-scoped tables. On PostgreSQL/openGauss this sets ``SET LOCAL
        app.account_id``; on dialects without native RLS (such as MySQL) the
        session guard still validates tenant ownership while queries enforce
        explicit ``account_id`` predicates.
        """
        from core.tenant_scope import DBTenantScope, current_tenant_scope
        from fs.sql_adapter.postgresql_dialect import PostgreSQLDialect
        from fs.sql_adapter.session_mutation import active_session_guard

        guard = active_session_guard()
        if guard is not None:
            if account_id != guard.ctx.account_id:
                guard.poison("mutation tenant does not match its owning session")
            guard.check_active()
        scope = current_tenant_scope()
        if scope is None:
            scope = (
                DBTenantScope.from_context(guard.ctx)
                if guard is not None
                else DBTenantScope(account_id, scope_mode="system_worker")
            )
        if scope.account_id != account_id:
            raise PermissionError("Database scope account differs from requested account")
        active_dialect = _resolve_active_dialect(dialect, guard)
        if active_dialect is not None:
            if not active_dialect.capabilities.supports_rls:
                return
            if type(active_dialect).bind_tenant is not PostgreSQLDialect.bind_tenant:
                active_dialect.bind_tenant(conn, account_id)
                return
        if _is_mysql_style_connection(conn):
            return
        PoolAdapterMixin.bind_scope(conn, scope, wait_for_fence=wait_for_fence)
