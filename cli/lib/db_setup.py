# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Database setup helpers for ogmem onboard."""

from __future__ import annotations

import logging
import time

logger = logging.getLogger(__name__)


def check_postgresql(connection_string: str) -> bool:
    """Check if PostgreSQL is reachable with the given connection string."""
    try:
        import psycopg2
        conn = psycopg2.connect(connection_string)
        conn.close()
        return True
    except Exception as e:
        logger.debug("PostgreSQL check failed: %s", e)
        return False


def check_sql_database(connection_string: str, dialect: str = "postgresql") -> bool:
    """Check if the configured SQL database (openGauss, PostgreSQL, or MySQL) is reachable."""
    from fs.sql_adapter.dialect import (
        infer_sql_dialect_from_dsn,
        normalize_sql_dialect,
        resolve_sql_dialect,
    )

    normalized = normalize_sql_dialect(dialect)
    effective = (
        infer_sql_dialect_from_dsn(connection_string) or "postgresql"
        if normalized == "auto"
        else normalized
    )
    if effective != "mysql":
        return check_postgresql(connection_string)
    try:
        adapter = resolve_sql_dialect("mysql")
        conn = adapter.driver.connect(connection_string, connect_timeout=5)
        try:
            with conn.cursor() as cursor:
                adapter.validate_connection(cursor)
        finally:
            conn.close()
        return True
    except Exception as exc:
        logger.debug("MySQL check failed: %s", exc)
        return False


def resolve_schema_init_dsn(runtime_dsn: str, schema_dsn: str | None, dialect: str) -> str:
    """Use the MySQL schema account after verifying its database matches the runtime target."""
    if not schema_dsn:
        return runtime_dsn
    from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn
    from fs.sql_adapter.driver import infer_driver_name_from_dsn

    driver = infer_sql_driver_for_dialect_or_dsn(dialect, runtime_dsn)
    if driver.name != "pymysql":
        return runtime_dsn
    message = (
        "Set storage.schema_connection_string or STORAGE_SCHEMA_CONNECTION_STRING to a "
        "schema account on the selected MySQL database, or clear it if the runtime "
        "account manages the schema."
    )
    if infer_driver_name_from_dsn(schema_dsn) not in (None, driver.name):
        raise ValueError(message)

    deadline = time.monotonic() + 5

    def database_target(dsn):
        with driver.deadline_connection(dsn, deadline) as conn, conn.cursor() as cur:
            cur.execute("SELECT @@server_uuid, DATABASE()")
            return cur.fetchone()

    try:
        runtime_target = database_target(runtime_dsn)
        schema_target = database_target(schema_dsn)
    except Exception:
        raise ValueError(message) from None
    if not runtime_target or not all(runtime_target) or runtime_target != schema_target:
        raise ValueError(message)
    return schema_dsn


def check_opengauss_compatibility(connection_string: str) -> bool:
    """Validate SQL compatibility before schema initialization or startup."""
    try:
        import psycopg2
        from fs.sql_adapter.opengauss_dialect import OpenGaussDialect

        conn = psycopg2.connect(connection_string)
        try:
            with conn.cursor() as cursor:
                OpenGaussDialect().validate_connection(cursor)
        finally:
            conn.close()
        return True
    except Exception as exc:
        logger.error("openGauss compatibility check failed: %s", exc)
        return False


def supports_opengauss_bm25(connection_string: str) -> bool:
    """Check native BM25 and the privileges needed to create its projection."""
    from contextlib import closing

    try:
        import psycopg2
    except ImportError:
        return False

    from providers.lexical_index.native_sql_index import supports_native_bm25

    try:
        with closing(psycopg2.connect(connection_string, connect_timeout=5)) as conn:
            with conn.cursor() as cursor:
                if not supports_native_bm25(cursor):
                    return False
                cursor.execute(
                    "SELECT has_schema_privilege(current_schema(), 'USAGE') "
                    "AND has_schema_privilege(current_schema(), 'CREATE')"
                )
                row = cursor.fetchone()
                return bool(row and row[0])
    except psycopg2.Error as exc:
        logger.debug("Native BM25 capability check failed: %s", exc)
        return False


def init_schema(connection_string: str, dialect: str = "postgresql") -> bool:
    """Initialize the oG-Memory schema in the database.

    Uses the canonical ensure_schema from fs/sql_adapter/schema.py.
    Idempotent — safe to run multiple times.
    """
    try:
        from fs.sql_adapter.dialect import (
            dialect_from_server_version,
            infer_sql_driver_for_dialect_or_dsn,
            normalize_sql_dialect,
        )
        from fs.sql_adapter.schema import ensure_schema

        normalized = normalize_sql_dialect(dialect)
        driver = infer_sql_driver_for_dialect_or_dsn(normalized, connection_string)
        conn = driver.connect(connection_string)
        try:
            if normalized == "auto":
                with conn.cursor() as cursor:
                    cursor.execute("SELECT version()")
                    row = cursor.fetchone()
                conn.rollback()
                normalized = dialect_from_server_version(
                    row[0] if row else "", driver_name=driver.name
                ).name
            ensure_schema(conn, normalized)
            conn.commit()
        finally:
            conn.close()
        return True
    except TimeoutError:
        raise
    except ImportError as e:
        logger.error("Missing dependency: %s", e)
        return False
    except Exception as e:
        logger.error("Schema init failed: %s", e)
        return False
