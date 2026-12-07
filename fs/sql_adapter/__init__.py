"""Dialect-aware SQL-backed ContextFS implementation."""

from .dialect import (
    MYSQL,
    OPENGAUSS,
    POSTGRESQL,
    DialectCapabilities,
    SQLDialect,
    infer_sql_dialect_from_dsn,
    normalize_sql_dialect,
    register_sql_dialect,
    resolve_sql_dialect,
)
from .driver import SQLDriver, get_sql_driver
from .pool import SharedConnectionPool
from .sql_context_fs import SQLContextFS, parse_uri

__all__ = ["DialectCapabilities", "MYSQL", "OPENGAUSS", "POSTGRESQL", "SQLContextFS", "SQLDialect", "SQLDriver", "SharedConnectionPool", "get_sql_driver", "infer_sql_dialect_from_dsn", "normalize_sql_dialect", "parse_uri", "register_sql_dialect", "resolve_sql_dialect"]
