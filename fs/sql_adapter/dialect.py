# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Database-dialect strategy, capabilities, and registry for SQL-backed stores."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence, Set
from contextlib import contextmanager
from dataclasses import dataclass, fields
from typing import Any

from fs.sql_adapter.driver import (
    MYSQL_DSN_SCHEMES,
    PG_DSN_SCHEMES,
    SQLDriver,
    get_sql_driver,
    infer_driver_name_from_dsn,
)

POSTGRESQL = "postgresql"
OPENGAUSS = "opengauss"
MYSQL = "mysql"


@dataclass(frozen=True)
class DialectCapabilities:
    """Explicit capability flags declared by each SQL dialect."""

    supports_rls: bool = True
    supports_notify: bool = True
    supports_batch_claim: bool = True
    supports_returning: bool = True
    supports_native_arrays: bool = True
    supports_grouping_sets: bool = True
    supports_transactional_ddl: bool = True
    supports_xact_advisory_locks: bool = True
    xact_lock_stripe_count: int | None = None
    lock_timeout_parameter: str | None = "lock_timeout"


@dataclass(frozen=True)
class SchemaTarget:
    """Identify the namespace to lock and the installed schema to cache."""

    lock_key: tuple[Any, ...]
    cache_key: tuple[Any, ...] | None


@dataclass(frozen=True, kw_only=True)
class ToolResultArtifactInsert:
    account_id: str
    session_id: str
    owner_user_id: str
    owner_agent_id: str
    artifact_id: str
    output_text: str
    metadata: Any
    content_sha256: str
    created_at: str


    def sql_parameters(self) -> dict[str, Any]:
        """Return a fresh bind mapping without copying driver-adapted values."""
        return {field.name: getattr(self, field.name) for field in fields(self)}

def supports_namespace_probe(driver: SQLDriver) -> bool:
    """The search_path probe and runtime DSN rewrite require psycopg2."""
    return driver.name == "psycopg2"


def grant_dialect_schema_access(
    dialect: SQLDialect | str | None, cursor: Any, schema: str, identities: Any,
) -> None:
    if isinstance(dialect, SQLDialect):
        dialect.grant_schema_extras(cursor, schema, identities)
    else:
        _grant_legacy_schema_extras(dialect, cursor, schema, identities)


def _grant_legacy_schema_extras(name: str | None, cursor: Any, schema: str, identities: Any) -> None:
    """Only legacy strings and injected dialects without their own policy use this path."""
    if name == OPENGAUSS:
        from fs.sql_adapter.opengauss_dialect import OpenGaussDialect

        OpenGaussDialect().grant_schema_extras(cursor, schema, identities)


class SQLDialect(ABC):
    """Own database-specific SQL syntax, locking, schema, and DML strategies."""

    null_safe_equal_operator = "IS NOT DISTINCT FROM"
    name: str
    driver_name: str = "psycopg2"
    capabilities: DialectCapabilities = DialectCapabilities()
    migration_admin_query: str | None = None
    supports_batch_claim: bool = True
    lock_timeout_parameter: str | None = "lock_timeout"

    @property
    def driver(self) -> SQLDriver:
        return get_sql_driver(self.driver_name)

    # ------------------------------------------------------------------
    # Connection, tenant, timeout, and locking lifecycle
    # ------------------------------------------------------------------

    def namespace_query(self) -> str | None:
        """For psycopg2 only, predict the schema selected by prepare_namespace without DDL."""
        return None

    def prepare_namespace(self, cursor: Any) -> None:
        return None

    def grant_schema_extras(self, cursor: Any, schema: str, identities: Any) -> None:
        """Keep pre-hook grants for injected strategies that only declare a name."""
        _grant_legacy_schema_extras(self.name, cursor, schema, identities)

    def upgrade_vector_table(self, cursor: Any, table: str, uri_columns: tuple[str, ...]) -> None:
        """Upgrade an existing vector table before reinstalling its policy."""
        return None

    def bounded_text_ddl(
        self, cursor: Any, width: int, columns: tuple[tuple[str, str], ...],
    ) -> tuple[str, str]:
        """Return the column type and transactional upgrade for bounded text."""
        return f"VARCHAR({width})", ""

    def prepare_schema(self, schema_sql: str) -> str:
        return schema_sql

    def schema_ddl(self, cursor: Any, schema_sql: str) -> str:
        """Render the complete DDL for this connection, including migrations."""
        return self.prepare_schema(schema_sql)

    def apply_schema(self, cursor: Any, schema_sql: str) -> None:
        self.execute_schema_ddl(cursor, self.schema_ddl(cursor, schema_sql))

    @staticmethod
    def _standard_conforming_strings(cursor: Any) -> bool:
        conn = getattr(cursor, "connection", None)
        status = getattr(conn, "get_parameter_status", None)
        if status is None:
            status = getattr(getattr(conn, "info", None), "parameter_status", None)
        setting = status("standard_conforming_strings") if callable(status) else None
        return setting != "off"

    def execute_schema_ddl(self, cursor: Any, ddl: str) -> None:
        """Execute an already rendered schema, respecting driver statement boundaries."""
        from fs.sql_adapter.schema import split_postgres_schema_statements

        for statement in split_postgres_schema_statements(
            ddl, standard_conforming_strings=self._standard_conforming_strings(cursor)
        ):
            cursor.execute(statement)

    @abstractmethod
    def apply_control_plane_schema(self, conn: Any, schema_sql: str) -> None: ...

    @abstractmethod
    def schema_target(
        self, conn: Any, raw: Any, *, in_transaction: bool
    ) -> SchemaTarget | None: ...

    def validate_connection(self, cursor: Any) -> None:
        return None

    def migration_empty_text_columns(self, cursor: Any) -> Mapping[str, Set[str]]:
        """Columns where SQL NULL represents a logical empty string on this connection."""
        return {}

    @abstractmethod
    def is_connection_alive(self, conn: Any) -> bool: ...

    @abstractmethod
    def bind_tenant(self, conn: Any, account_id: str) -> None: ...

    @abstractmethod
    def set_statement_timeout(self, cursor: Any, timeout_ms: int) -> None: ...

    @contextmanager
    def statement_timeout(self, cursor: Any, timeout_ms: int) -> Iterator[None]:
        self.set_statement_timeout(cursor, timeout_ms)
        yield

    @abstractmethod
    def acquire_xact_lock(self, cursor: Any, lock_key: int) -> None: ...

    def acquire_shared_xact_lock(self, cursor: Any, lock_key: int) -> None:
        self.acquire_xact_lock(cursor, lock_key)

    @abstractmethod
    def try_xact_lock(self, cursor: Any, lock_key: int) -> bool: ...

    @abstractmethod
    def try_session_lock(self, cursor: Any, lock_key: int) -> bool: ...

    @abstractmethod
    def release_session_lock(self, cursor: Any, lock_key: int) -> None: ...

    @abstractmethod
    def verify_session_lock(self, cursor: Any, lock_key: int) -> bool: ...

    # ------------------------------------------------------------------
    # Portable SQL expression builders
    # ------------------------------------------------------------------

    @abstractmethod
    def quote_ident(self, identifier: str) -> str: ...

    def now_sql(self) -> str:
        return "NOW()"

    @abstractmethod
    def in_clause(self, column: str, values: Sequence[Any]) -> tuple[str, tuple[Any, ...]]: ...

    @abstractmethod
    def not_in_clause(self, column: str, values: Sequence[Any]) -> tuple[str, tuple[Any, ...]]: ...

    @abstractmethod
    def tuple_in_clause(
        self, columns: Sequence[str], rows: Sequence[tuple[Any, ...]]
    ) -> tuple[str, tuple[Any, ...]]: ...

    @abstractmethod
    def json_extract_text(self, column: str, *keys: str) -> str: ...

    @abstractmethod
    def json_extract_key_param(self, column: str, key_placeholder: str = "%s") -> str: ...

    @abstractmethod
    def json_set_path(
        self, column: str, key: str, value_placeholder: str = "%s"
    ) -> str: ...

    @abstractmethod
    def json_merge_top_level(self, column: str, value_placeholder: str = "%s") -> str:
        """Shallowly merge top-level keys of a JSON object (later keys overwrite; nulls are preserved)."""

    @abstractmethod
    def json_remove_key(self, column: str, key: str) -> str: ...

    @abstractmethod
    def json_has_key(self, column: str, key: str) -> str: ...

    @abstractmethod
    def json_contains(self, column: str, value_placeholder: str = "%s") -> str: ...

    @abstractmethod
    def json_text_cast(self, column: str) -> str: ...

    @abstractmethod
    def cast_int(self, expr: str) -> str: ...

    @abstractmethod
    def timestamp_null_check(self, placeholder: str = "%s") -> str: ...

    @abstractmethod
    def projection_receipt_sql(self) -> str: ...

    @abstractmethod
    def interval_seconds_ago(self, placeholder: str = "%s") -> str: ...

    @abstractmethod
    def interval_seconds_ahead(self, placeholder: str = "%s") -> str: ...

    @abstractmethod
    def fixed_interval_ago(self, amount: int, unit: str) -> str: ...

    @abstractmethod
    def fixed_interval_ahead(self, amount: int, unit: str) -> str: ...

    @abstractmethod
    def epoch_diff_from_now(self, timestamp_expr: str) -> str: ...

    @abstractmethod
    def from_unixtime(self, placeholder: str = "%s") -> str: ...

    @abstractmethod
    def order_nulls_last(self, expr: str) -> str: ...

    @abstractmethod
    def count_where(self, condition: str) -> str: ...

    @abstractmethod
    def concat_lines(self, *cols: str) -> str: ...

    @abstractmethod
    def utf8_byte_slice(self, column: str) -> tuple[str, str]: ...

    @abstractmethod
    def format_limit_lock(
        self, limit_placeholder: str = "%s", *, lock_clause: str = "FOR UPDATE"
    ) -> str: ...

    @abstractmethod
    def bool_or_sql(self, expr: str) -> str: ...

    @abstractmethod
    def json_array_length_sql(self, expr: str) -> str: ...

    @abstractmethod
    def json_is_array_sql(self, expr: str) -> str: ...

    @abstractmethod
    def finite_weight_condition(self, column: str = "weight") -> str: ...

    # ------------------------------------------------------------------
    # Dialect-specific DML and operational hooks
    # ------------------------------------------------------------------

    @abstractmethod
    def ensure_workspace_root(self, cursor: Any, account_id: str, root_id: str) -> None: ...

    @abstractmethod
    def ensure_extraction_work_account(self, cursor: Any, account_id: str) -> None: ...

    @abstractmethod
    def write_context_node(
        self, cursor: Any, values: tuple[Any, ...], *, create_only: bool
    ) -> bool: ...

    @abstractmethod
    def rewrite_moved_relations(
        self,
        cursor: Any,
        *,
        from_uri: str,
        to_uri: str,
        from_prefix: str,
        to_prefix: str,
        json_wrapper: Callable[[Any], Any],
        account_id: str | None = None,
        moved_uris: Sequence[str] | None = None,
    ) -> None: ...

    @abstractmethod
    def table_exists(self, cursor: Any, table_name: str) -> bool: ...

    @abstractmethod
    def insert_session_archive(self, cursor: Any, values: tuple[Any, ...]) -> None: ...

    @abstractmethod
    def upsert_relation_edge(self, cursor: Any, values: tuple[Any, ...]) -> None: ...

    def tool_result_agent_key(self, expression: str) -> str:
        return expression

    @abstractmethod
    def insert_tool_result_artifact(self, cursor: Any, artifact: ToolResultArtifactInsert) -> bool: ...

    @abstractmethod
    def insert_audit_log(self, cursor: Any, values: tuple[Any, ...]) -> None: ...

    @abstractmethod
    def notify_outbox(self, cursor: Any, channel: str, payload: str) -> None: ...

    @abstractmethod
    def insert_trace_event(
        self, cursor: Any, values: tuple[Any, ...]
    ) -> tuple[bool, Any | None]: ...

    @abstractmethod
    def upsert_trace_session(self, cursor: Any, values: tuple[Any, ...]) -> str | None: ...

    @abstractmethod
    def ensure_skill_candidate(self, cursor: Any, values: tuple[Any, ...]) -> None: ...

    @abstractmethod
    def ensure_skill_candidate_evidence(self, cursor: Any, values: tuple[Any, ...]) -> None: ...

    @abstractmethod
    def touch_skill_work_account(self, cursor: Any, account_id: str) -> None: ...

    @abstractmethod
    def insert_skill_example_evidence(self, cursor: Any, values: tuple[Any, ...]) -> None: ...

    @abstractmethod
    def insert_cp_agent(self, cursor: Any, values: tuple[Any, ...]) -> tuple[Any, ...] | None: ...

    @abstractmethod
    def replace_trace_session_events(
        self, cursor: Any, account_id: str, evidence_uri: str, events: list[Any]
    ) -> None: ...

    @abstractmethod
    def move_context_nodes_returning(
        self,
        cursor: Any,
        *,
        account_id: str,
        from_uri: str,
        to_uri: str,
        from_prefix: str,
        to_prefix: str,
    ) -> dict[str, int] | None: ...

    @abstractmethod
    def update_dreaming_metadata_cas(
        self,
        cursor: Any,
        *,
        account_id: str,
        uri: str,
        version: int,
        created_at: Any,
        field: str,
        new_value: Any,
        expected_value: Any,
    ) -> int: ...

    @abstractmethod
    @contextmanager
    def capture_node_trigger_events(
        self, cursor: Any, node_uri: str, create_only: bool
    ) -> Iterator[list[tuple[str, str]]]: ...

    @abstractmethod
    def edge_projection_claimable_sql(self) -> str: ...

    @abstractmethod
    def active_graph_projection_batch_key_sql(self) -> str: ...

    @abstractmethod
    def delete_stale_edge_projection_jobs(self, cursor: Any, account_id: str) -> int: ...

    def _unsupported_billing_hook(self, method_name: str) -> Any:
        raise NotImplementedError(f"{self.name} dialect does not support {method_name}")

    def insert_billing_credit_event(self, cursor: Any, values: tuple[Any, ...]) -> bool:
        return self._unsupported_billing_hook("insert_billing_credit_event")

    def insert_billing_internal_cost_event(self, cursor: Any, values: tuple[Any, ...]) -> bool:
        return self._unsupported_billing_hook("insert_billing_internal_cost_event")

    def upsert_billing_usage_rollup(self, cursor: Any, values: tuple[Any, ...]) -> None:
        self._unsupported_billing_hook("upsert_billing_usage_rollup")

    def upsert_billing_storage_snapshot(self, cursor: Any, values: tuple[Any, ...]) -> None:
        self._unsupported_billing_hook("upsert_billing_storage_snapshot")

    def upsert_billing_rate_card(self, cursor: Any, values: tuple[Any, ...]) -> None:
        self._unsupported_billing_hook("upsert_billing_rate_card")

    def upsert_billing_plan(self, cursor: Any, values: tuple[Any, ...]) -> None:
        self._unsupported_billing_hook("upsert_billing_plan")

    def upsert_billing_subscription(self, cursor: Any, values: tuple[Any, ...]) -> None:
        self._unsupported_billing_hook("upsert_billing_subscription")

    def insert_billing_ledger_entry(self, cursor: Any, values: tuple[Any, ...]) -> bool:
        return self._unsupported_billing_hook("insert_billing_ledger_entry")

    def touch_billing_account(self, cursor: Any, account_id: str) -> None:
        self._unsupported_billing_hook("touch_billing_account")


# ---------------------------------------------------------------------------
# Abstract Factory & Registry for SQL dialects
# ---------------------------------------------------------------------------

_DialectFactory = Callable[[], SQLDialect]
_DIALECT_FACTORIES: dict[str, _DialectFactory] = {}
_DIALECT_ALIASES: dict[str, str] = {}
_DSN_SCHEME_DIALECTS: dict[str, str] = {}


def register_sql_dialect(
    name: str,
    factory: _DialectFactory,
    *,
    aliases: Sequence[str] = (),
    dsn_schemes: Sequence[str] = (),
) -> None:
    """Register a dialect strategy and optional aliases / URI schemes."""
    canonical = str(name).strip().casefold()
    if not canonical or canonical == "auto":
        raise ValueError(f"invalid dialect name: {name!r}")
    norm_aliases: list[str] = []
    for alias in aliases:
        alias_norm = str(alias).strip().casefold()
        if not alias_norm or alias_norm == "auto":
            raise ValueError(f"invalid dialect alias: {alias!r}")
        norm_aliases.append(alias_norm)
    norm_schemes: list[str] = []
    for scheme in dsn_schemes:
        scheme_norm = str(scheme).strip().casefold()
        if not scheme_norm:
            raise ValueError(f"invalid dialect DSN scheme: {scheme!r}")
        norm_schemes.append(scheme_norm)
    _DIALECT_FACTORIES[canonical] = factory
    for alias_norm in norm_aliases:
        _DIALECT_ALIASES[alias_norm] = canonical
    for scheme_norm in norm_schemes:
        _DSN_SCHEME_DIALECTS[scheme_norm] = canonical


def _ensure_builtin_dialects_registered() -> None:
    if POSTGRESQL not in _DIALECT_FACTORIES:
        def _build_pg() -> SQLDialect:
            from fs.sql_adapter.postgresql_dialect import PostgreSQLDialect

            return PostgreSQLDialect()

        register_sql_dialect(
            POSTGRESQL,
            _build_pg,
            aliases=("postgres",),
            dsn_schemes=PG_DSN_SCHEMES,
        )
    if OPENGAUSS not in _DIALECT_FACTORIES:
        def _build_og() -> SQLDialect:
            from fs.sql_adapter.opengauss_dialect import OpenGaussDialect

            return OpenGaussDialect()

        register_sql_dialect(OPENGAUSS, _build_og)
    if MYSQL not in _DIALECT_FACTORIES:
        def _build_mysql() -> SQLDialect:
            from fs.sql_adapter.mysql_dialect import MySQLDialect
            return MySQLDialect()
        register_sql_dialect(MYSQL, _build_mysql, dsn_schemes=MYSQL_DSN_SCHEMES)


def supported_sql_dialects() -> tuple[str, ...]:
    _ensure_builtin_dialects_registered()
    return tuple(_DIALECT_FACTORIES.keys())


def infer_sql_dialect_from_dsn(dsn: str | None) -> str | None:
    """Infer a dialect name from a DSN URI scheme when unambiguously registered."""
    _ensure_builtin_dialects_registered()
    lowered = str(dsn or "").strip().casefold()
    for scheme, dialect_name in sorted(
        _DSN_SCHEME_DIALECTS.items(), key=lambda item: len(item[0]), reverse=True
    ):
        if lowered.startswith(scheme):
            return dialect_name
    return None


def infer_sql_driver_for_dialect_or_dsn(
    dialect: str | SQLDialect | None, dsn: str | None = None
) -> SQLDriver:
    """Return the driver adapter implied by an explicit dialect or a DSN scheme."""
    if isinstance(dialect, SQLDialect):
        return dialect.driver
    if dialect is not None and str(dialect).strip():
        normalized = normalize_sql_dialect(dialect)
        if normalized != "auto":
            return resolve_sql_dialect(normalized).driver
    if (inferred_dialect := infer_sql_dialect_from_dsn(dsn)) is not None:
        return resolve_sql_dialect(inferred_dialect).driver
    inferred = infer_driver_name_from_dsn(dsn)
    return get_sql_driver(inferred or "psycopg2")


def require_psycopg2_dialect(store_name: str, dialect: Any, dsn: str | None = None, pool: Any = None) -> None:
    """Fail fast when an unadapted store receives a non-psycopg2 dialect or DSN."""
    eff_dialect = getattr(pool, "sql_dialect", None)
    eff_dsn = getattr(pool, "connection_string", getattr(pool, "_connection_string", dsn))
    if any(infer_sql_driver_for_dialect_or_dsn(d, eff_dsn).name != "psycopg2" for d in (eff_dialect if eff_dialect is not None else dialect, dialect, None)):
        raise ValueError(f"{store_name} only supports PostgreSQL/openGauss dialects")


def normalize_sql_dialect(value: str | SQLDialect | None) -> str:
    _ensure_builtin_dialects_registered()
    if isinstance(value, SQLDialect):
        return value.name
    dialect = str(value or POSTGRESQL).strip().casefold()
    dialect = _DIALECT_ALIASES.get(dialect, dialect)
    if dialect != "auto" and dialect not in _DIALECT_FACTORIES:
        allowed = ", ".join(sorted(_DIALECT_FACTORIES))
        raise ValueError(f"sql dialect must be one of {allowed}, or auto")
    return dialect


def resolve_sql_dialect(value: str | SQLDialect | None) -> SQLDialect:
    _ensure_builtin_dialects_registered()
    if isinstance(value, SQLDialect):
        return value
    dialect = normalize_sql_dialect(value)
    if dialect == "auto":
        raise ValueError("auto SQL dialect requires a database connection")
    return _DIALECT_FACTORIES[dialect]()


def dialect_from_server_version(version: str, *, driver_name: str | None = None) -> SQLDialect:
    """Resolve a concrete dialect from a server version string."""
    _ensure_builtin_dialects_registered()
    normalized = str(version or "").casefold()
    norm_driver = str(driver_name or "").strip().casefold()
    if "opengauss" in normalized and OPENGAUSS in _DIALECT_FACTORIES:
        return resolve_sql_dialect(OPENGAUSS)
    if "postgresql" in normalized and POSTGRESQL in _DIALECT_FACTORIES:
        return resolve_sql_dialect(POSTGRESQL)
    if MYSQL in _DIALECT_FACTORIES and (
        (norm_driver == "pymysql" and bool(normalized.strip()))
        or "mysql" in normalized
        or "mariadb" in normalized
    ):
        return resolve_sql_dialect(MYSQL)
    raise ValueError("Unrecognized SQL server; configure its dialect explicitly")


def migration_dialect_supported(name: str | None) -> bool:
    if not name:
        return False
    try:
        dialect = resolve_sql_dialect(name)
    except ValueError:
        return False
    return dialect.name == name and dialect.migration_admin_query is not None
