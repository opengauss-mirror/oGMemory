"""Database driver adapters decoupling SQL stores from driver-specific APIs."""

from __future__ import annotations

import concurrent.futures
import inspect
import ipaddress
import json
import math
import shlex
import socket
import ssl
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

try:
    import psycopg2
    from psycopg2.errors import (
        DuplicateColumn as _Psycopg2DuplicateColumn,
    )
    from psycopg2.errors import (
        DuplicateObject as _Psycopg2DuplicateObject,
    )
    from psycopg2.errors import (
        DuplicateTable as _Psycopg2DuplicateTable,
    )
    from psycopg2.errors import (
        ForeignKeyViolation as _Psycopg2ForeignKeyViolation,
    )
    from psycopg2.errors import (
        LockNotAvailable as _Psycopg2LockNotAvailable,
    )
    from psycopg2.errors import (
        UniqueViolation as _Psycopg2UniqueViolation,
    )
    from psycopg2.extras import Json as _Psycopg2Json
    from psycopg2.extras import RealDictCursor as _Psycopg2RealDictCursor
    _PSYCOPG2_DUPLICATE_DDL_ERRORS: tuple[type[BaseException], ...] = (
        _Psycopg2DuplicateObject, _Psycopg2DuplicateTable, _Psycopg2UniqueViolation, _Psycopg2DuplicateColumn,
    )
    _HAS_PSYCOPG2 = True
except ImportError:
    psycopg2 = _Psycopg2Json = _Psycopg2RealDictCursor = None
    _Psycopg2UniqueViolation = _Psycopg2ForeignKeyViolation = _Psycopg2LockNotAvailable = None
    _PSYCOPG2_DUPLICATE_DDL_ERRORS = ()
    _HAS_PSYCOPG2 = False

try:
    import pymysql
    import pymysql.cursors
    _HAS_PYMYSQL = True
except ImportError:
    pymysql = None
    _HAS_PYMYSQL = False

_PG_DSN_SCHEMES = ("postgresql://", "postgres://")
_MYSQL_DSN_SCHEMES = ("mysql://", "mysql+pymysql://", "mysql+mysqldb://", "mariadb://")
_MYSQL_TLS_STR_KEYS = frozenset({"ssl_ca", "ssl_capath", "ssl_cert", "ssl_key", "ssl_cipher", "ssl_key_password"})
_MYSQL_TLS_BOOL_KEYS = frozenset({"ssl_verify_cert", "ssl_verify_identity", "ssl_disabled"})
_MYSQL_TIMEOUT_KEYS = frozenset({"connect_timeout", "read_timeout", "write_timeout"})
_MYSQL_KNOWN_DSN_KEYS = frozenset({"host", "port", "user", "password", "database", "unix_socket", "charset", "ssl_mode"}) | _MYSQL_TIMEOUT_KEYS | _MYSQL_TLS_STR_KEYS | _MYSQL_TLS_BOOL_KEYS
_MYSQL_BOOL_MAP = {"1": True, "true": True, "yes": True, "on": True, "0": False, "false": False, "no": False, "off": False}
_MYSQL_CLIENT_SSL, _MYSQL_DNS_SLOTS = 1 << 11, threading.BoundedSemaphore(16)
_MYSQL_CONNECTION_ERRNOS = frozenset({1927, 2002, 2003, 2006, 2013, 2055, 4031})
_MYSQL_DUPLICATE_DDL_ERRNOS = frozenset({1022, 1050, 1060, 1061, 1062, 1359})
_MYSQL_FK_VIOLATION_ERRNOS = frozenset({1451, 1452})
_MYSQL_REJECTED_WRITE_ERRNOS = frozenset({1048, 1054, 1062, 1064, 1146, 1205, 1213, 1264, 1292, 1364, 1366, 1406, 1451, 1452, 3140, 3141, 3572, 3819, 4025})
_MYSQL_OPTION_ALIASES = {"username": "user", "passwd": "password", "dbname": "database", "db": "database", "socket": "unix_socket", "sslmode": "ssl_mode"}
_MYSQL_SSL_MODE_FLAGS: dict[str, dict[str, bool]] = {
    "disabled": {"ssl_disabled": True}, "disable": {"ssl_disabled": True}, "required": {"ssl_disabled": False}, "require": {"ssl_disabled": False},
    "verify_ca": {"ssl_disabled": False, "ssl_verify_cert": True},
    "verify_identity": {"ssl_disabled": False, "ssl_verify_cert": True, "ssl_verify_identity": True}, "verify_full": {"ssl_disabled": False, "ssl_verify_cert": True, "ssl_verify_identity": True},
}

def _connect_maybe_deferred(fn: Any, *args: Any, **kwargs: Any) -> tuple[Any, bool]:
    try:
        return fn(*args, **kwargs, defer_connect=True), True
    except TypeError as exc:
        if "defer_connect" not in str(exc):
            raise
        return fn(*args, **kwargs), False


def infer_driver_name_from_dsn(dsn: str | None) -> str | None:
    """Infer driver family from an explicit URI scheme when present."""
    lowered = str(dsn or "").strip().casefold()
    return "pymysql" if lowered.startswith(_MYSQL_DSN_SCHEMES) else ("psycopg2" if lowered.startswith(_PG_DSN_SCHEMES) else None)

def decode_json_value(value: Any, default: Any = None) -> Any:
    """Decode JSON returned as str/bytes by drivers like PyMySQL, or pass through dicts/lists."""
    if value is None:
        return default
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    return json.loads(value) if isinstance(value, str) else value

def decode_utc_timestamp(value: Any) -> datetime | None:
    """Normalize DB timestamps (aware, naive UTC, or ISO string) to timezone-aware UTC."""
    if isinstance(value, str):
        if not (text := value.strip()):
            return None
        dt = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    elif isinstance(value, datetime):
        dt = value
    else:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)

def _mysql_errno(exc: BaseException) -> int | None:
    return exc.args[0] if getattr(exc, "args", ()) and isinstance(exc.args[0], int) else None

def _parse_kv_dsn(dsn: str) -> dict[str, str]:
    return {k.strip(): v for tok in shlex.split(dsn) if "=" in tok for k, v in (tok.split("=", 1),)}

def _parse_mysql_bool(key: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if (parsed := _MYSQL_BOOL_MAP.get(str(value).strip().casefold())) is None:
        raise ValueError(f"Invalid boolean value for MySQL DSN option {key!r}: {value!r}")
    return parsed

def _parse_positive_timeout(key: str, value: Any) -> int | float:
    if isinstance(value, bool):
        raise ValueError(f"Invalid timeout for SQL option {key!r}: {value!r}")
    parsed: int | float = value if isinstance(value, (int, float)) else (int(s) if (s := str(value).strip()).isdigit() else float(s))
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f"SQL timeout option {key!r} must be positive: {value!r}")
    return parsed

def _remaining_deadline(deadline: float, label: str = "MySQL") -> float:
    if (remaining := deadline - time.monotonic()) <= 0:
        raise TimeoutError(f"{label} operation deadline elapsed")
    return remaining

def _apply_mysql_deadline(conn: Any, deadline: float) -> float:
    remaining = _remaining_deadline(deadline)
    for attr in ("_read_timeout", "_write_timeout"):
        if hasattr(conn, attr):
            setattr(conn, attr, remaining)
    if (sock := getattr(conn, "_sock", None)) is not None and callable(getattr(sock, "settimeout", None)):
        sock.settimeout(remaining)
    return remaining

def _close_quietly(conn: Any) -> None:
    with suppress(Exception):
        if getattr(conn, "open", True):
            conn.close()

def _abort_mysql_conn(conn: Any) -> None:
    if (sock := getattr(conn, "_sock", None)) is not None:
        with suppress(Exception):
            sock.shutdown(socket.SHUT_RDWR)
    _close_quietly(conn)

def _is_timeout_error(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (TimeoutError, socket.timeout)):
            return True
        cur = cur.__cause__ or cur.__context__
    return False

def _enforce_tls_before_auth(conn: Any) -> None:
    """Refuse plaintext downgrade before auth on servers lacking CLIENT_SSL (e.g. PyMySQL 1.1.x)."""
    orig = getattr(conn, "_request_authentication", None)
    if not callable(orig) or getattr(orig, "_ogmem_tls_wrapped", False):
        return
    def _checked(*args: Any, **kwargs: Any) -> Any:
        if isinstance(caps := getattr(conn, "server_capabilities", None), int) and (caps & _MYSQL_CLIENT_SSL) == 0:
            _close_quietly(conn)
            raise ssl.SSLError("MySQL server does not support required TLS; refusing plaintext auth")
        return orig(*args, **kwargs)
    _checked._ogmem_tls_wrapped = True
    conn._request_authentication = _checked

def _verify_tls_socket(conn: Any) -> None:
    if isinstance(getattr(conn, "_sock", None), socket.socket) and not isinstance(conn._sock, ssl.SSLSocket):
        _close_quietly(conn)
        raise ssl.SSLError("MySQL TLS handshake did not establish an encrypted socket")

def _resolve_mysql_addrs(host: str, port: int, deadline: float) -> list[tuple[Any, ...]]:
    if "%" not in host:
        with suppress(ValueError):
            ip = ipaddress.ip_address(host)
            return [(socket.AF_INET6 if ip.version == 6 else socket.AF_INET, socket.SOCK_STREAM, 0, (host, port))]
    if not _MYSQL_DNS_SLOTS.acquire(timeout=_remaining_deadline(deadline)):
        raise TimeoutError("MySQL operation deadline elapsed")
    fut: concurrent.futures.Future[list[tuple[Any, ...]]] = concurrent.futures.Future()
    def _lookup() -> None:
        try:
            seen = dict.fromkeys((af, st, pr, sa) for af, st, pr, _, sa in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
            if not seen:
                raise OSError(f"No addresses resolved for MySQL host {host!r}")
            fut.set_result(list(seen))
        except Exception as exc:
            fut.set_exception(exc)
        finally:
            _MYSQL_DNS_SLOTS.release()
    try:
        threading.Thread(target=_lookup, daemon=True, name="mysql-dns").start()
    except Exception:
        _MYSQL_DNS_SLOTS.release()
        raise
    try:
        return fut.result(timeout=_remaining_deadline(deadline))
    except concurrent.futures.TimeoutError as exc:
        raise TimeoutError("MySQL operation deadline elapsed") from exc

def _wrap_mysql_connect_error(host: str, exc: Exception) -> Exception:
    op_err = getattr(pymysql, "OperationalError", None)
    return op_err(2003, f"Can't connect to MySQL server on {host!r} ({exc})") if isinstance(op_err, type) and issubclass(op_err, Exception) else exc

def _connect_tcp_within_deadline(host: str, port: int, deadline: float) -> socket.socket:
    try:
        addrs = _resolve_mysql_addrs(host, port, deadline)
    except TimeoutError:
        raise
    except OSError as exc:
        raise _wrap_mysql_connect_error(host, exc) from exc
    last_exc: Exception | None = None
    for af, st, pr, sa in addrs:
        sock = socket.socket(af, st, pr)
        try:
            sock.settimeout(_remaining_deadline(deadline))
            sock.connect(sa)
            with suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return sock
        except Exception as exc:
            sock.close()
            if _is_timeout_error(exc) or time.monotonic() >= deadline:
                raise TimeoutError("MySQL operation deadline elapsed") from exc
            last_exc = exc
    raise _wrap_mysql_connect_error(host, last_exc or OSError(f"Failed to connect to MySQL {host}:{port}")) from last_exc

def _deadline_expired_error(exc: BaseException, deadline: float) -> bool:
    return _is_timeout_error(exc) or (time.monotonic() >= deadline and _mysql_errno(exc) in _MYSQL_CONNECTION_ERRNOS)

def _call_within_deadline(conn: Any, deadline: float, fn: Any, *args: Any, mark_commit_unknown: bool = False, **kwargs: Any) -> Any:
    _apply_mysql_deadline(conn, deadline)
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        if _deadline_expired_error(exc, deadline):
            _close_quietly(conn)
            timeout_exc = TimeoutError("MySQL operation deadline elapsed")
            if mark_commit_unknown:
                timeout_exc.sql_commit_failed = True
            raise timeout_exc from exc
        if mark_commit_unknown:
            exc.sql_commit_failed = True
        raise

def _install_packet_deadline_hooks(conn: Any, deadline: float) -> None:
    for attr_name in ("_read_bytes", "_write_bytes"):
        orig = getattr(conn, attr_name, None)
        if callable(orig) and not getattr(orig, "_ogmem_deadline_wrapped", False):
            def _make(fn: Any) -> Any:
                def _wrapped(*args: Any, **kwargs: Any) -> Any:
                    return _call_within_deadline(conn, deadline, fn, *args, **kwargs)
                _wrapped._ogmem_deadline_wrapped = True
                return _wrapped
            setattr(conn, attr_name, _make(orig))

def _parse_dsn_raw(dsn: str, schemes: tuple[str, ...], db_key: str) -> dict[str, str]:
    if not (text := str(dsn or "").strip()):
        return {}
    if not text.casefold().startswith(schemes):
        return _parse_kv_dsn(text)
    url = urlsplit(text)
    opts = {
        k: unquote(v) for k, v in (
            ("host", url.hostname), ("user", url.username), ("password", url.password),
            (db_key, url.path.lstrip("/") if url.path else ""),
        ) if v is not None and (k != db_key or v)
    }
    if url.port is not None:
        opts["port"] = str(url.port)
    opts.update(parse_qsl(url.query, keep_blank_values=True))
    return opts

def _sql_tokens(query: Any) -> tuple[str, ...]:
    text = query.decode("utf-8", errors="ignore") if isinstance(query, (bytes, bytearray)) else query
    if not isinstance(text, str) or not (stripped := text.lstrip()):
        return ()
    return tuple(tok.rstrip(";").upper() for tok in stripped.split(None, 3)[:3])

class _CursorProxyMixin:
    def __enter__(self) -> Any:
        if callable(enter := getattr(self._target, "__enter__", None)):
            enter()
        return self
    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        exit_fn = getattr(self._target, "__exit__", None)
        return exit_fn(exc_type, exc, tb) if callable(exit_fn) else (self._target.close(), False)[1]
    def __iter__(self) -> Iterator[Any]: return self
    def __next__(self) -> Any:
        if (row := self.fetchone()) is None:
            raise StopIteration
        return row

class _DeadlinePsycopg2Cursor(_CursorProxyMixin):
    def __init__(self, target: Any, owner: _DeadlinePsycopg2Connection): self._target, self._owner = target, owner
    @property
    def connection(self) -> Any: return self._owner
    def __getattr__(self, name: str) -> Any: return getattr(self._target, name)
    def execute(self, query: Any, vars: Any = None) -> Any:
        tokens = self._owner._prepare_query(query)
        head = tokens[0] if tokens else ""
        try:
            res = self._target.execute(query, vars) if vars is not None else self._target.execute(query)
            self._owner._wait()
        except Exception as exc:
            if head in {"COMMIT", "END"}:
                exc.sql_commit_failed = True
            raise
        self._owner._sync_tx(tokens)
        return res
    def executemany(self, query: Any, vars_list: Any) -> None:
        for item in vars_list:
            self.execute(query, item)
    def callproc(self, procname: str, parameters: Any = None) -> Any:
        self._owner._prepare_query("")
        res = self._target.callproc(procname, parameters) if parameters is not None else self._target.callproc(procname)
        self._owner._wait()
        return res

class _DeadlinePsycopg2Connection:
    """Sync-compatible deadline proxy over psycopg2 async connections."""
    def __init__(self, conn: Any, deadline: float, wait_fn: Any):
        self._conn, self._deadline, self._wait_fn, self._autocommit, self._in_tx = conn, deadline, wait_fn, False, False
    def __getattr__(self, name: str) -> Any: return getattr(self._conn, name)
    def _is_in_tx(self) -> bool:
        return gs() != 0 if callable(gs := getattr(self._conn, "get_transaction_status", None)) else self._in_tx
    def _sync_tx(self, tokens: tuple[str, ...]) -> None:
        if callable(gs := getattr(self._conn, "get_transaction_status", None)):
            self._in_tx = gs() != 0
            return
        head = tokens[0] if tokens else ""
        if head in {"BEGIN", "START"}:
            self._in_tx = True
        elif head in {"COMMIT", "END", "ABORT"} or (head == "ROLLBACK" and "TO" not in tokens[1:3]):
            self._in_tx = False
    @property
    def autocommit(self) -> bool: return self._autocommit
    @autocommit.setter
    def autocommit(self, enabled: bool) -> None:
        if self._is_in_tx():
            raise RuntimeError("Cannot change autocommit inside an active PostgreSQL transaction")
        self._autocommit = bool(enabled)
    def _wait(self) -> None: self._wait_fn(self._conn, self._deadline)
    def _exec_control(self, sql: str) -> None:
        _remaining_deadline(self._deadline, "PostgreSQL")
        cur = self._conn.cursor()
        try:
            cur.execute(sql)
            self._wait()
        finally:
            cur.close()
    def _prepare_query(self, query: Any) -> tuple[str, ...]:
        _remaining_deadline(self._deadline, "PostgreSQL")
        tokens = _sql_tokens(query)
        head = tokens[0] if tokens else ""
        if getattr(self._conn, "async_", 0) and not self._autocommit and not self._is_in_tx() and head not in {"BEGIN", "START", "COMMIT", "END", "ROLLBACK", "ABORT"}:
            self.begin()
        return tokens
    def begin(self) -> None:
        if getattr(self._conn, "async_", 0) and not self._is_in_tx():
            self._exec_control("BEGIN")
            self._in_tx = True
    def _end_tx(self, sql: str, method: str, mark_commit: bool = False) -> None:
        if not getattr(self._conn, "async_", 0):
            getattr(self._conn, method)()
            return
        if not self._is_in_tx():
            return
        try:
            self._exec_control(sql)
        except Exception as exc:
            if mark_commit:
                exc.sql_commit_failed = True
            raise
        self._in_tx = False
    def commit(self) -> None: self._end_tx("COMMIT", "commit", mark_commit=True)
    def rollback(self) -> None: self._end_tx("ROLLBACK", "rollback")
    def cursor(self, *args: Any, **kwargs: Any) -> _DeadlinePsycopg2Cursor:
        _remaining_deadline(self._deadline, "PostgreSQL")
        return _DeadlinePsycopg2Cursor(self._conn.cursor(*args, **kwargs), self)

class _DeadlineProxy:
    _BOUNDED_METHODS: frozenset[str] = frozenset()
    def __init__(self, target: Any, conn: Any, deadline: float):
        self._target, self._conn, self._deadline = target, conn, deadline
    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._target, name)
        if name in self._BOUNDED_METHODS and callable(attr):
            return lambda *a, **kw: _call_within_deadline(self._conn, self._deadline, attr, *a, mark_commit_unknown=(name == "commit"), **kw)
        return attr

class _DeadlineMySQLCursor(_CursorProxyMixin, _DeadlineProxy):
    _BOUNDED_METHODS = frozenset({"execute", "executemany", "callproc", "fetchone", "fetchmany", "fetchall", "nextset"})

class _DeadlineMySQLConnection(_DeadlineProxy):
    _BOUNDED_METHODS = frozenset({"commit", "rollback", "begin", "ping"})
    def __init__(self, conn: Any, deadline: float): super().__init__(conn, conn, deadline)
    def cursor(self, *args: Any, **kwargs: Any) -> _DeadlineMySQLCursor:
        _apply_mysql_deadline(self._conn, self._deadline)
        return _DeadlineMySQLCursor(self._conn.cursor(*args, **kwargs), self._conn, self._deadline)

def _parse_mysql_dsn(dsn: str) -> dict[str, Any]:
    options: dict[str, Any] = {}
    for key, val in _parse_dsn_raw(dsn, _MYSQL_DSN_SCHEMES, "database").items():
        raw_k = key.strip().casefold().replace("-", "_")
        mapped = _MYSQL_OPTION_ALIASES.get(raw_k, raw_k)
        if mapped == "port":
            options[mapped] = int(val)
        elif mapped in _MYSQL_TIMEOUT_KEYS:
            options[mapped] = _parse_positive_timeout(mapped, val)
        elif mapped in _MYSQL_TLS_BOOL_KEYS:
            options[mapped] = _parse_mysql_bool(mapped, val)
        else:
            options[mapped] = val
    return options

def _build_mysql_tls_params(options: dict[str, Any]) -> dict[str, Any]:
    """Translate DSN TLS options into a PyMySQL-safe ssl.SSLContext or ssl_disabled flag."""
    tls: dict[str, Any] = {k: str(options[k]) for k in _MYSQL_TLS_STR_KEYS if options.get(k) not in (None, "")}
    tls.update({k: _parse_mysql_bool(k, options[k]) for k in _MYSQL_TLS_BOOL_KEYS if options.get(k) is not None})
    if (mode_raw := options.get("ssl_mode")) is not None:
        mode = str(mode_raw).strip().casefold().replace("-", "_")
        if (required := _MYSQL_SSL_MODE_FLAGS.get(mode)) is None:
            raise ValueError(f"Unsupported MySQL ssl_mode: {mode_raw!r}")
        for flag, expected in required.items():
            if flag in tls and tls[flag] is not expected:
                raise ValueError(f"Conflicting MySQL TLS options for ssl_mode={mode_raw!r}")
            tls[flag] = expected
        if mode == "verify_ca":
            tls.setdefault("ssl_verify_identity", False)
    if not tls:
        return {}
    if tls.get("ssl_disabled") is True:
        if any(k in tls for k in _MYSQL_TLS_STR_KEYS) or tls.get("ssl_verify_cert") is True or tls.get("ssl_verify_identity") is True:
            raise ValueError("Conflicting MySQL TLS options: ssl_disabled cannot be combined with TLS settings")
        return {"ssl_disabled": True}
    if tls.get("ssl_verify_identity") is True and tls.get("ssl_verify_cert") is False:
        raise ValueError("Conflicting MySQL TLS options: ssl_verify_identity requires ssl_verify_cert")
    if (tls.get("ssl_key") or tls.get("ssl_key_password")) and not tls.get("ssl_cert"):
        raise ValueError("MySQL ssl_key/ssl_key_password requires ssl_cert")
    verify_identity = bool(tls.get("ssl_verify_identity", False))
    if bool(tls.get("ssl_verify_cert", verify_identity or bool(tls.get("ssl_ca") or tls.get("ssl_capath")))):
        ctx = ssl.create_default_context(cafile=tls.get("ssl_ca"), capath=tls.get("ssl_capath"))
        ctx.check_hostname, ctx.verify_mode = verify_identity, ssl.CERT_REQUIRED
    else:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    if tls.get("ssl_cert"):
        ctx.load_cert_chain(certfile=tls["ssl_cert"], keyfile=tls.get("ssl_key"), password=tls.get("ssl_key_password"))
    if tls.get("ssl_cipher"):
        ctx.set_ciphers(tls["ssl_cipher"])
    return {"ssl": ctx}


class SQLDriver(ABC):
    """Driver-specific connection, type adaptation, and error classification adapter."""
    name: str
    install_hint: str

    @abstractmethod
    def is_available(self) -> bool: ...
    @abstractmethod
    def parse_dsn(self, dsn: str) -> dict[str, Any]: ...
    @abstractmethod
    def connection_identity(self, dsn: str) -> tuple[tuple[str, str], ...]: ...
    @abstractmethod
    def connection_locator(self, dsn: str) -> dict[str, Any]: ...
    @abstractmethod
    def connect(self, dsn: str, *, connect_timeout: int | float | None = None, autocommit: bool = False, **kwargs: Any) -> Any: ...
    @abstractmethod
    @contextmanager
    def deadline_connection(self, dsn: str, deadline: float) -> Iterator[Any]: ...
    @abstractmethod
    def is_closed(self, conn: Any) -> bool: ...
    @abstractmethod
    def get_autocommit(self, conn: Any) -> bool: ...
    @abstractmethod
    def set_autocommit(self, conn: Any, enabled: bool) -> None: ...
    @abstractmethod
    def is_idle_transaction(self, conn: Any) -> bool: ...
    @abstractmethod
    def is_usable_transaction(self, conn: Any) -> bool: ...
    @abstractmethod
    def dict_cursor(self, conn: Any) -> Any: ...
    @abstractmethod
    def set_read_committed(self, conn: Any) -> None: ...
    @abstractmethod
    def adapt_json(self, value: Any) -> Any: ...
    @abstractmethod
    def is_driver_error(self, exc: BaseException) -> bool: ...
    @abstractmethod
    def is_connection_error(self, exc: BaseException) -> bool: ...
    @abstractmethod
    def is_unique_violation(self, exc: BaseException) -> bool: ...
    @abstractmethod
    def is_foreign_key_violation(self, exc: BaseException) -> bool: ...
    @abstractmethod
    def is_duplicate_ddl_error(self, exc: BaseException) -> bool: ...
    @abstractmethod
    def is_lock_nowait_error(self, exc: BaseException) -> bool: ...
    @abstractmethod
    def is_write_rejected(self, exc: BaseException) -> bool: ...

    def require_available(self, context: str) -> None:
        if not self.is_available():
            raise ImportError(f"{self.name} is required for {context}. Install with: {self.install_hint}")
    def decode_json(self, value: Any, default: Any = None) -> Any: return default if value is None else value
    def adapt_timestamp(self, value: Any) -> Any: return value
    def decode_timestamp(self, value: Any) -> datetime | None: return decode_utc_timestamp(value)
    def constraint_name(self, exc: BaseException) -> str | None:
        return getattr(diag, "constraint_name", None) if (diag := getattr(exc, "diag", None)) is not None else None


class Psycopg2Driver(SQLDriver):
    """PostgreSQL / openGauss driver adapter backed by psycopg2."""
    name, install_hint = "psycopg2", "pip install psycopg2-binary"

    def is_available(self) -> bool: return _HAS_PSYCOPG2 and psycopg2 is not None
    def parse_dsn(self, dsn: str) -> dict[str, Any]:
        return dict(psycopg2.extensions.parse_dsn(dsn or "")) if _HAS_PSYCOPG2 and psycopg2 is not None else _parse_dsn_raw(dsn, _PG_DSN_SCHEMES, "dbname")
    def connection_identity(self, dsn: str) -> tuple[tuple[str, str], ...]:
        values = {k: v for k, v in self.parse_dsn(dsn).items() if k not in {"connect_timeout", "application_name", "fallback_application_name"}}
        return tuple(sorted((str(k), str(v)) for k, v in values.items()))
    def connection_locator(self, dsn: str) -> dict[str, Any]:
        o = self.parse_dsn(dsn)
        return {k: o.get(k) for k in ("host", "hostaddr", "port", "dbname", "service")}
    def connect(self, dsn: str, *, connect_timeout: int | float | None = None, autocommit: bool = False, **kwargs: Any) -> Any:
        self.require_available("PostgreSQL/openGauss connection")
        params = dict(kwargs)
        if connect_timeout is not None:
            # libpq connect_timeout requires integer seconds; round sub-second budgets up (>=1, never 0=infinite).
            params["connect_timeout"] = max(1, math.ceil(_parse_positive_timeout("connect_timeout", connect_timeout)))
        conn = psycopg2.connect(dsn, **params)
        if autocommit:
            self.set_autocommit(conn, True)
        return conn
    @contextmanager
    def deadline_connection(self, dsn: str, deadline: float) -> Iterator[Any]:
        from fs.sql_adapter.pool import _deadline_connection, wait_for_postgres
        with _deadline_connection(dsn, deadline) as conn:
            yield _DeadlinePsycopg2Connection(conn, deadline, wait_for_postgres)
    def is_closed(self, conn: Any) -> bool: return getattr(conn, "closed", 0) != 0
    def get_autocommit(self, conn: Any) -> bool: return bool(getattr(conn, "autocommit", False))
    def set_autocommit(self, conn: Any, enabled: bool) -> None:
        if callable(set_session := getattr(conn, "set_session", None)) and not hasattr(conn, "autocommit"):
            set_session(autocommit=enabled)
        else:
            conn.autocommit = enabled
    def is_idle_transaction(self, conn: Any) -> bool: return True if not callable(gs := getattr(conn, "get_transaction_status", None)) else gs() == 0
    def is_usable_transaction(self, conn: Any) -> bool: return True if not callable(gs := getattr(conn, "get_transaction_status", None)) else gs() in (0, 2)
    def dict_cursor(self, conn: Any) -> Any:
        self.require_available("PostgreSQL/openGauss dictionary cursor")
        return conn.cursor(cursor_factory=_Psycopg2RealDictCursor)
    def set_read_committed(self, conn: Any) -> None:
        if getattr(conn, "async_", 0):
            sql = "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL READ COMMITTED"
            if callable(exec_ctl := getattr(conn, "_exec_control", None)):
                exec_ctl(sql)
            else:
                with conn.cursor() as cur:
                    cur.execute(sql)
            return
        if callable(set_session := getattr(conn, "set_session", None)):
            set_session(isolation_level="READ COMMITTED")
    def adapt_json(self, value: Any) -> Any: return _Psycopg2Json(value) if _Psycopg2Json is not None else json.dumps(value, ensure_ascii=False)
    def is_driver_error(self, exc: BaseException) -> bool: return psycopg2 is not None and isinstance(exc, psycopg2.Error)
    def is_connection_error(self, exc: BaseException) -> bool:
        diag = getattr(exc, "diag", None)
        if any(getattr(diag, field, None) in ("FATAL", "PANIC") for field in ("severity_nonlocalized", "severity")):
            return True
        if psycopg2 is None or not isinstance(exc, (psycopg2.InterfaceError, psycopg2.OperationalError)):
            return False
        code = getattr(exc, "pgcode", None)
        return code is None or code.startswith("08") or code in {"57P01", "57P02", "57P03", "57P04", "57P05"}
    def is_unique_violation(self, exc: BaseException) -> bool:
        return getattr(exc, "pgcode", None) == "23505" or (_Psycopg2UniqueViolation is not None and isinstance(exc, _Psycopg2UniqueViolation))
    def is_foreign_key_violation(self, exc: BaseException) -> bool:
        return getattr(exc, "pgcode", None) == "23503" or (_Psycopg2ForeignKeyViolation is not None and isinstance(exc, _Psycopg2ForeignKeyViolation))
    def is_duplicate_ddl_error(self, exc: BaseException) -> bool:
        return getattr(exc, "pgcode", None) in {"42710", "42P07", "23505", "42701"} or isinstance(exc, _PSYCOPG2_DUPLICATE_DDL_ERRORS)
    def is_lock_nowait_error(self, exc: BaseException) -> bool:
        return getattr(exc, "pgcode", None) == "55P03" or (_Psycopg2LockNotAvailable is not None and isinstance(exc, _Psycopg2LockNotAvailable))
    def is_write_rejected(self, exc: BaseException) -> bool:
        code = (getattr(exc, "pgcode", None) or "") if self.is_driver_error(exc) else ""
        return code[:2] in {"0A", "22", "23", "42"} or code in {"40000", "40001", "40002", "40P01"}


class PyMySQLDriver(SQLDriver):
    """MySQL 8.0+ driver adapter backed by PyMySQL."""
    name, install_hint = "pymysql", "pip install pymysql"

    def is_available(self) -> bool: return _HAS_PYMYSQL and pymysql is not None
    def parse_dsn(self, dsn: str) -> dict[str, Any]: return _parse_mysql_dsn(dsn)
    def connection_identity(self, dsn: str) -> tuple[tuple[str, str], ...]:
        values = {k: v for k, v in self.parse_dsn(dsn).items() if k not in _MYSQL_TIMEOUT_KEYS}
        if "unix_socket" not in values:
            values.setdefault("host", "127.0.0.1")
            values.setdefault("port", 3306)
        return tuple(sorted((str(k), str(v)) for k, v in values.items()))
    def connection_locator(self, dsn: str) -> dict[str, Any]:
        o = self.parse_dsn(dsn)
        return {"host": o.get("host"), "hostaddr": None, "port": str(p) if (p := o.get("port")) is not None else None, "dbname": o.get("database"), "service": None, "unix_socket": o.get("unix_socket")}

    def connect(self, dsn: str, *, connect_timeout: int | float | None = None, autocommit: bool = False, **kwargs: Any) -> Any:
        self.require_available("MySQL connection")
        options = self.parse_dsn(dsn)
        if unknown := sorted(k for k in options if k not in _MYSQL_KNOWN_DSN_KEYS):
            raise ValueError(f"Unsupported MySQL DSN option(s): {', '.join(unknown)}")
        params: dict[str, Any] = {
            "charset": options.get("charset", "utf8mb4"), "autocommit": autocommit,
            "init_command": "SET time_zone = '+00:00', SESSION transaction_isolation = 'READ-COMMITTED'",
            **{k: options[k] for k in ("host", "port", "user", "password", "database", "unix_socket") if options.get(k) is not None},
        }
        if "unix_socket" not in params:
            params.setdefault("host", "127.0.0.1")
            params.setdefault("port", 3306)
        if (eff := connect_timeout if connect_timeout is not None else options.get("connect_timeout")) is not None:
            params["connect_timeout"] = _parse_positive_timeout("connect_timeout", eff)
        params.update({k: _parse_positive_timeout(k, options[k]) for k in ("read_timeout", "write_timeout") if k in options})
        params.update(_build_mysql_tls_params(options))
        params.update(kwargs)
        tls_required, caller_deferred = bool(params.get("ssl")) and not params.get("ssl_disabled"), bool(params.pop("defer_connect", False))
        if tls_required and not caller_deferred:
            conn, deferred = _connect_maybe_deferred(pymysql.connect, **params)
            if deferred:
                conn._ogmem_tls_required = True
                _enforce_tls_before_auth(conn)
                if callable(getattr(conn, "connect", None)) and not getattr(conn, "open", True):
                    try:
                        conn.connect()
                    except Exception:
                        _close_quietly(conn)
                        raise
            _verify_tls_socket(conn)
            return conn
        if caller_deferred:
            params["defer_connect"] = True
        conn = pymysql.connect(**params)
        if tls_required:
            conn._ogmem_tls_required = True
            _enforce_tls_before_auth(conn)
        return conn

    @contextmanager
    def deadline_connection(self, dsn: str, deadline: float) -> Iterator[Any]:
        remaining, options = _remaining_deadline(deadline), self.parse_dsn(dsn)
        conn, timer, pre_sock = None, None, None
        close_lock, finished = threading.Lock(), threading.Event()
        def _cleanup(sock: Any = None) -> None:
            finished.set()
            if timer is not None:
                timer.cancel()
            with close_lock:
                for obj in (sock, conn):
                    if obj is not None:
                        _close_quietly(obj)
        def _watchdog() -> None:
            with close_lock:
                if not finished.is_set() and conn is not None:
                    _abort_mysql_conn(conn)
        try:
            conn, _ = _connect_maybe_deferred(self.connect, dsn, connect_timeout=remaining, read_timeout=remaining, write_timeout=remaining)
            _install_packet_deadline_hooks(conn, deadline)
            timer = threading.Timer(_remaining_deadline(deadline), _watchdog)
            timer.daemon = True
            timer.start()
            if callable(getattr(conn, "connect", None)) and not getattr(conn, "open", True):
                for cattr in ("connect_timeout", "_connect_timeout"):
                    if hasattr(conn, cattr):
                        setattr(conn, cattr, _remaining_deadline(deadline))
                _apply_mysql_deadline(conn, deadline)
                if "sock" in inspect.signature(conn.connect).parameters and not options.get("unix_socket"):
                    pre_sock = _connect_tcp_within_deadline(options.get("host") or "127.0.0.1", int(options.get("port") or 3306), deadline)
                    conn.connect(sock=pre_sock)
                    pre_sock = None
                else:
                    conn.connect()
                if getattr(conn, "_ogmem_tls_required", False):
                    _verify_tls_socket(conn)
        except Exception as exc:
            _cleanup(pre_sock)
            if _deadline_expired_error(exc, deadline):
                raise TimeoutError("MySQL operation deadline elapsed") from exc
            raise
        try:
            _apply_mysql_deadline(conn, deadline)
            yield _DeadlineMySQLConnection(conn, deadline)
        finally:
            _cleanup()

    def is_closed(self, conn: Any) -> bool: return not bool(conn.open) if hasattr(conn, "open") else getattr(conn, "closed", 0) != 0
    def get_autocommit(self, conn: Any) -> bool: return bool(g()) if callable(g := getattr(conn, "get_autocommit", None)) else bool(getattr(conn, "autocommit", False))
    def set_autocommit(self, conn: Any, enabled: bool) -> None:
        setter(enabled) if callable(setter := getattr(conn, "autocommit", None)) else setattr(conn, "autocommit", enabled)
    def is_idle_transaction(self, conn: Any) -> bool:
        if callable(gs := getattr(conn, "get_transaction_status", None)):
            return gs() == 0
        # PyMySQL does not refresh conn.server_status from SELECT EOF packets;
        # COM_PING returns an OK packet that refreshes SERVER_STATUS_IN_TRANS without starting a tx.
        if callable(ping := getattr(conn, "ping", None)):
            try:
                ping(reconnect=False)
            except Exception:
                return False
            return isinstance(st := getattr(conn, "server_status", None), int) and (st & 0x0001) == 0
        return ((st & 0x0001) == 0 if isinstance(st := getattr(conn, "server_status", None), int) else True) if self.get_autocommit(conn) else False
    def is_usable_transaction(self, conn: Any) -> bool: return not self.is_closed(conn)
    def dict_cursor(self, conn: Any) -> Any:
        self.require_available("MySQL dictionary cursor")
        return conn.cursor(pymysql.cursors.DictCursor)
    def set_read_committed(self, conn: Any) -> None:
        with conn.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
    def adapt_json(self, value: Any) -> Any: return json.dumps(value, ensure_ascii=False)
    def decode_json(self, value: Any, default: Any = None) -> Any: return decode_json_value(value, default=default)
    def adapt_timestamp(self, value: Any) -> Any:
        return None if value is None else (value if (dt := decode_utc_timestamp(value)) is None else dt.replace(tzinfo=None))
    def is_driver_error(self, exc: BaseException) -> bool: return pymysql is not None and isinstance(exc, pymysql.MySQLError)
    def is_connection_error(self, exc: BaseException) -> bool:
        return isinstance(exc, (socket.timeout, socket.gaierror, TimeoutError, ConnectionError)) or (pymysql is not None and isinstance(exc, pymysql.InterfaceError)) or _mysql_errno(exc) in _MYSQL_CONNECTION_ERRNOS
    def is_unique_violation(self, exc: BaseException) -> bool: return _mysql_errno(exc) == 1062
    def is_foreign_key_violation(self, exc: BaseException) -> bool: return _mysql_errno(exc) in _MYSQL_FK_VIOLATION_ERRNOS
    def is_duplicate_ddl_error(self, exc: BaseException) -> bool: return _mysql_errno(exc) in _MYSQL_DUPLICATE_DDL_ERRNOS
    def is_lock_nowait_error(self, exc: BaseException) -> bool: return _mysql_errno(exc) == 3572
    def is_write_rejected(self, exc: BaseException) -> bool: return self.is_driver_error(exc) and _mysql_errno(exc) in _MYSQL_REJECTED_WRITE_ERRNOS


_DRIVERS: dict[str, SQLDriver] = {"psycopg2": Psycopg2Driver(), "pymysql": PyMySQLDriver()}

def get_sql_driver(name: str = "psycopg2") -> SQLDriver:
    """Return the singleton SQLDriver adapter for the given driver name."""
    if (driver := _DRIVERS.get(str(name or "psycopg2").strip().casefold())) is None:
        raise ValueError(f"Unsupported SQL driver: {name!r}")
    return driver

def sql_driver_for_dsn(dsn: str | None, *, default: str = "psycopg2") -> SQLDriver:
    """Resolve the driver adapter from a DSN scheme, falling back to default."""
    return get_sql_driver(infer_driver_name_from_dsn(dsn) or default)
