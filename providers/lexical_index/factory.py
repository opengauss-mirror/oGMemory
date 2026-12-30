# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Construction and registration for lexical providers."""

from __future__ import annotations

import os
import shlex
from collections.abc import Callable
from threading import RLock
from typing import Any

from core.lexical import DEFAULT_MAX_QUERY_TERMS, HybridLexicalIndex

LexicalFactory = Callable[[Any], HybridLexicalIndex]

_PROVIDERS: dict[str, LexicalFactory] = {}
_PROVIDER_LOCK = RLock()

_OPENGAUSS_NATIVE_OPTIONS = frozenset(
    {
        "connection_string",
        "schema_connection_string",
        "table_name",
        "pool_size",
        "max_write_batch_size",
        "max_query_terms",
        "max_query_chars",
        "rebuild_lease_seconds",
        "max_document_chars",
        "bm25_topk",
        "bm25_k1",
        "bm25_b",
        "bm25_taat",
        "query_timeout_ms",
        "connect_timeout_seconds",
        "operation_timeout_ms",
    }
)
_SQLITE_OPTIONS = frozenset({
    "path", "max_query_terms", "max_query_chars", "max_document_chars", "query_timeout_ms",
})


def _extract_search_path(options_value: str) -> str:
    tokens = shlex.split(options_value or "")
    search_path = ""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "-c" and index + 1 < len(tokens):
            assignment = tokens[index + 1]
            index += 2
        elif token.startswith("-c"):
            assignment = token[2:]
            index += 1
        elif token.startswith("--search_path="):
            assignment = token[2:]
            index += 1
        else:
            index += 1
            continue
        key, sep, value = assignment.partition("=")
        if sep and key.strip().casefold() == "search_path":
            search_path = ",".join(part.strip() for part in value.split(",") if part.strip())
    return search_path


def _sql_target(dsn: str) -> tuple[str, ...]:
    from psycopg2.extensions import parse_dsn

    values = parse_dsn(dsn)
    return (
        values.get("host", ""),
        values.get("hostaddr", ""),
        values.get("port") or os.environ.get("PGPORT", "5432"),
        values.get("dbname", ""),
        values.get("service", ""),
        _extract_search_path(values.get("options", "")),
    )


def _resolve_schema_connection(config, runtime_dsn: str, options: dict[str, Any]) -> str | None:
    explicit = options.get("schema_connection_string")
    fallback = getattr(config, "sql_schema_connection_string", None)
    if explicit is not None:
        schema_dsn = str(explicit).strip()
        if not schema_dsn:
            raise ValueError("openGauss lexical schema_connection_string must not be empty")
        mismatch = (
            "openGauss lexical schema_connection_string must target the same database and schema as connection_string"
        )
    elif fallback:
        schema_dsn = str(fallback).strip()
        mismatch = (
            "separate openGauss lexical database or schema requires "
            "retrieval.inverted_index.options.schema_connection_string targeting the same database and schema"
        )
    else:
        return None

    if _sql_target(schema_dsn) != _sql_target(runtime_dsn):
        raise ValueError(mismatch)
    if getattr(config, "tenancy_enforce_db_isolation", False):
        from psycopg2.extensions import parse_dsn

        runtime_user = parse_dsn(runtime_dsn).get("user")
        schema_user = parse_dsn(schema_dsn).get("user")
        if not runtime_user or not schema_user or runtime_user == schema_user:
            raise ValueError(
                "database tenant isolation requires distinct explicit SQL users for lexical "
                "connection_string and schema_connection_string"
            )
    return schema_dsn


def _validated_options(config, supported: frozenset[str], provider: str) -> dict[str, Any]:
    options = dict(getattr(config, "retrieval_lexical_options", {}) or {})
    unknown = set(options) - supported
    if unknown:
        raise ValueError(f"unknown {provider} lexical provider options: {sorted(unknown)}")
    return options


def _lexical_runtime_roles(config, runtime_dsn, schema_dsn):
    if not schema_dsn:
        return ()
    from psycopg2.extensions import parse_dsn

    worker_dsn = getattr(config, "sql_worker_connection_string", None)
    users = (parse_dsn(dsn).get("user") for dsn in (runtime_dsn, worker_dsn) if dsn)
    return tuple(dict.fromkeys(user for user in users if user))


def _normalize_provider_name(name: str) -> str:
    key = name.strip().casefold()
    if not key:
        raise ValueError("lexical provider name must not be empty")
    return key


def register_lexical_provider(name: str, provider_factory: LexicalFactory) -> None:
    """Register a lexical provider factory."""

    key = _normalize_provider_name(name)
    if not callable(provider_factory):
        raise TypeError("lexical provider factory must be callable")
    with _PROVIDER_LOCK:
        if key in _PROVIDERS:
            raise ValueError(f"lexical provider {key!r} is already registered")
        _PROVIDERS[key] = provider_factory


def _create_opengauss_native(config) -> HybridLexicalIndex:
    """Create the built-in database-native openGauss lexical index."""

    options = _validated_options(config, _OPENGAUSS_NATIVE_OPTIONS, "openGauss")
    from fs.sql_adapter.dialect import infer_sql_dialect_from_dsn

    sql_dsn = getattr(config, "sql_connection_string", None)
    sql_is_mysql = (
        getattr(config, "sql_dialect", None) == "mysql"
        or infer_sql_dialect_from_dsn(sql_dsn) == "mysql"
    )
    sql_fallback = None if sql_is_mysql else sql_dsn
    runtime_dsn = str(
        options.get("connection_string")
        or getattr(config, "opengauss_connection_string", None)
        or sql_fallback
        or ""
    )
    if not runtime_dsn:
        raise ValueError("openGauss lexical retrieval requires an openGauss connection")
    schema_dsn = _resolve_schema_connection(config, runtime_dsn, options)

    from providers.lexical_index.native_sql_index import (
        DEFAULT_MAX_QUERY_CHARS,
        OpenGaussLexicalIndex,
    )
    from providers.lexical_index.sql_index import (
        DEFAULT_MAX_DOCUMENT_CHARS,
        DEFAULT_MAX_WRITE_BATCH_SIZE,
        DEFAULT_POOL_SIZE,
        DEFAULT_REBUILD_LEASE_SECONDS,
    )
    return OpenGaussLexicalIndex(
        connection_string=runtime_dsn,
        table_name=str(options.get("table_name", "lexical_index_opengauss_native")),
        provider_name="opengauss_native",
        pool_size=int(options.get("pool_size", DEFAULT_POOL_SIZE)),
        max_write_batch_size=int(
            options.get("max_write_batch_size", DEFAULT_MAX_WRITE_BATCH_SIZE)
        ),
        max_query_terms=int(options.get("max_query_terms", DEFAULT_MAX_QUERY_TERMS)),
        max_query_chars=int(options.get("max_query_chars", DEFAULT_MAX_QUERY_CHARS)),
        rebuild_lease_seconds=int(
            options.get("rebuild_lease_seconds", DEFAULT_REBUILD_LEASE_SECONDS)
        ),
        max_document_chars=int(
            options.get("max_document_chars", DEFAULT_MAX_DOCUMENT_CHARS)
        ),
        query_timeout_ms=int(options.get("query_timeout_ms", 5000)),
        connect_timeout_seconds=int(options.get("connect_timeout_seconds", 10)),
        operation_timeout_ms=int(options.get("operation_timeout_ms", 300000)),
        bm25_topk=int(options["bm25_topk"]) if "bm25_topk" in options else None,
        bm25_k1=float(options["bm25_k1"]) if "bm25_k1" in options else None,
        bm25_b=float(options["bm25_b"]) if "bm25_b" in options else None,
        bm25_taat=options.get("bm25_taat"),
        schema_connection_string=schema_dsn,
        enforce_db_isolation=getattr(config, "tenancy_enforce_db_isolation", False),
        schema_grant_roles=_lexical_runtime_roles(config, runtime_dsn, schema_dsn),
    )


def _create_sqlite(config) -> HybridLexicalIndex:
    from providers.lexical_index.sqlite_index import SQLiteLexicalIndex

    options = _validated_options(config, _SQLITE_OPTIONS, "SQLite")
    path = options.pop("path", None)
    if not isinstance(path, str) or not path.strip():
        raise ValueError("SQLite lexical projection requires retrieval.inverted_index.options.path")
    return SQLiteLexicalIndex(path, **{name: int(value) for name, value in options.items()})


register_lexical_provider("opengauss_native", _create_opengauss_native)
register_lexical_provider("sqlite_fts", _create_sqlite)


def create_lexical_index(config) -> HybridLexicalIndex:
    """Create the configured lexical index."""

    name = _normalize_provider_name(str(config.retrieval_lexical_provider))
    with _PROVIDER_LOCK:
        provider_factory = _PROVIDERS.get(name)
        if provider_factory is None:
            available = ", ".join(sorted(_PROVIDERS))
            raise ValueError(
                f"unsupported lexical provider {name!r}; available providers: {available}"
            )
    return provider_factory(config)
