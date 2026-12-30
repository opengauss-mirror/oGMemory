# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""PostgreSQL-backed ControlPlaneStore.

Replaces JSON-file storage with SQL tables (cp_accounts, cp_users,
cp_agents, cp_audit_logs).  Exposes the same public interface as
ControlPlaneStore so consumers (APIKeyManager, AuditService,
TenantAdminService) work without changes.
"""

from __future__ import annotations

import copy
import logging
import threading
import uuid
from collections import namedtuple
from collections.abc import Callable, Mapping
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from core.tenant_scope import current_tenant_scope
from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn
from fs.sql_adapter.driver import decode_json_value, decode_utc_timestamp
from fs.sql_adapter.pagination import cursor_clause
from fs.sql_adapter.pool import PoolAdapterMixin
from server.audit import IdentityAuditContext, build_audit_log
from server.control_plane_store import CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID
from server.space_locks import lock_space_account

try:
    import psycopg2
    from psycopg2.extras import Json

    _HAS_PSYCOPG2 = True
except ImportError:
    psycopg2 = None
    Json = None
    _HAS_PSYCOPG2 = False

logger = logging.getLogger(__name__)

# Sentinel prefix — never collides with real filesystem paths.
_CP = "__cp__"
_registration_connection: ContextVar[tuple[object, Any] | None] = ContextVar(
    "workspace_registration_connection", default=None
)


_USER_DELETION_KEYS = ("soft_delete", "soft_deleted_users", "removed_registrations", "removed_bootstrap_admin", "registration_source_unknown")
class _RegistrySnapshot(dict):
    __slots__ = ("_snapshot", "_owner_gens")
    def __copy__(self):
        clone, snap = _RegistrySnapshot(self), self._snapshot
        clone._snapshot = snap if any(getattr(v, "_snapshot", None) is snap for v in self.values()) else list(snap)
        return clone
_IdentityMutation = namedtuple("_IdentityMutation", "identity kind fields status value", defaults=((), None, None))
def _account_status_audit_context(context: IdentityAuditContext, account_id: str, status: str,
                                  revision: int, *, single_event: bool = True) -> IdentityAuditContext:
    action = "account_status_changed"
    suspended = context.action == "account_suspended" and status == "suspended"
    compatible = (context.target in (None, "accounts", f"account:{account_id}")
                  and (context.action in (None, action) or suspended or (context.action == "account_activated" and status == "active")))
    details = dict(context.details or {}) if compatible else {}
    details.pop("statuses", None)
    details.update(status=status, authz_rev=revision)
    return replace(
        context,
        action=(context.action or action) if compatible and single_event else action,
        target=f"account:{account_id}",
        details=details,
    )


_AGENT_TEXT_FIELDS = ("purpose", "provisioning_operation_id", "display_name", "description")


def _agent_text(row: dict) -> dict:
    for field in _AGENT_TEXT_FIELDS:
        row[field] = row[field] or ""
    return row


class SQLControlPlaneStore(PoolAdapterMixin):
    """PostgreSQL-backed control-plane store.

    Path helpers return sentinel strings that ``read_json`` / ``write_json``
    dispatch to the correct table operations.
    """

    transactional_identity_audit = True
    _registration_lock = threading.Lock()

    @contextmanager
    def code_workspace_registration_lock(self):
        """Use a separate connection so registration also works with pool_size=1."""
        with self._registration_lock:
            driver = self.sql_driver
            dialect = self.sql_dialect
            if driver.name == "psycopg2":
                conn = psycopg2.connect(self._connection_string, connect_timeout=5)
            else:
                conn = driver.connect(self._connection_string, connect_timeout=5)
            token = _registration_connection.set((self, conn))
            try:
                # The scan after the advisory lock must see the previous holder's commit.
                if driver.name == "psycopg2":
                    conn.set_session(isolation_level="READ COMMITTED")
                else:
                    driver.set_read_committed(conn)
                with conn.cursor() as cur:
                    if driver.name == "psycopg2":
                        cur.execute("SET LOCAL statement_timeout = 5000")
                    else:
                        dialect.set_statement_timeout(cur, 5000)
                        if dialect.name == "mysql":
                            cur.execute("SET SESSION innodb_lock_wait_timeout = 5")
                    dialect.acquire_xact_lock(cur, 0x4F474D5753524547)
                yield
                conn.commit()
            except Exception:
                with suppress(Exception):
                    conn.rollback()
                raise
            finally:
                _registration_connection.reset(token)
                with suppress(Exception):
                    conn.close()

    @contextmanager
    def _workspace_sync_connection(self, account_id=None, *, write=False):
        active = _registration_connection.get()
        transaction = (
            nullcontext(active[1]) if active is not None and active[0] is self
            else self._connection_transaction(write=write)
        )
        with transaction as conn:
            if account_id is not None:
                self.bind_tenant(conn, account_id)
            yield conn

    def __init__(
        self,
        connection_string: str | None = None,
        pool_size: int = 5,
        pool=None,
        dialect: str = "postgresql",
        *,
        initialize_schema: bool = True,
        control_plane_only: bool = False,
    ):
        driver = infer_sql_driver_for_dialect_or_dsn(
            pool.sql_dialect if pool is not None else dialect,
            pool.connection_string if pool is not None else connection_string,
        )
        if driver.name == "psycopg2":
            if not _HAS_PSYCOPG2:
                raise ImportError(
                    "psycopg2 is required for SQLControlPlaneStore. "
                    "Install with: pip install psycopg2-binary"
                )
        else:
            driver.require_available("SQLControlPlaneStore")
        self._init_pool(pool, connection_string, pool_size, dialect)
        if initialize_schema:
            self._ensure_table(control_plane_only=control_plane_only)

    def _json(self, value: Any) -> Any:
        if self.sql_dialect.name == "mysql":
            return self.sql_driver.adapt_json(value)
        if Json is not None:
            return Json(value)
        return self.sql_driver.adapt_json(value)

    def _ts(self, value: Any) -> Any:
        return self.sql_driver.adapt_timestamp(value)

    def _col(self, name: str) -> str:
        if name == "key" and self.sql_dialect.name == "mysql":
            return self.sql_dialect.quote_ident(name)
        return name

    def _value_placeholder(self, field: str) -> str:
        if field == "created_at" and self.sql_dialect.name == "mysql":
            return "COALESCE(%s, NOW(6))"
        return "COALESCE(%s, NOW())" if field == "created_at" else "%s"

    @staticmethod
    def _format_iso(raw: Any) -> str:
        dt = decode_utc_timestamp(raw)
        return dt.isoformat() if dt is not None else ""

    # ------------------------------------------------------------------
    # Connection pool: provided by PoolAdapterMixin (bounded standalone
    # pool; shared pool binds its own methods at __init__ time).
    # ------------------------------------------------------------------

    def _ensure_table(self, *, control_plane_only: bool = False) -> None:
        from fs.sql_adapter.schema import ensure_control_plane_schema, ensure_schema

        initialize = ensure_control_plane_schema if control_plane_only else ensure_schema
        with self._schema_connection() as conn:
            initialize(conn, self.sql_dialect)

    # ------------------------------------------------------------------
    # Path helpers — return sentinel strings
    # ------------------------------------------------------------------

    def global_accounts_path(self) -> str:
        return f"{_CP}:accounts"

    def users_path(self, account_id: str) -> str:
        return f"{_CP}:users:{account_id}"

    def agents_path(self, account_id: str) -> str:
        return f"{_CP}:agents:{account_id}"

    def audit_logs_path(self, account_id: str) -> str:
        return f"{_CP}:audit_logs:{account_id}"

    def code_workspace_sync_path(self, account_id: str, root_id: str) -> str:
        self._validate_workspace_sync_identity(account_id, root_id)
        return f"{_CP}:code_workspace_sync:{account_id}:{root_id}"

    def read_code_workspace_sync_state(
        self, account_id: str, root_id: str
    ) -> dict[str, Any] | None:
        """Read the protected durable state for one registered workspace."""

        self._validate_workspace_sync_identity(account_id, root_id)
        with self._workspace_sync_connection(account_id) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT state, lease_owner, lease_expires_at "
                    "FROM code_workspace_sync_roots "
                    "WHERE account_id = %s AND root_id = %s",
                    (account_id, root_id),
                )
                row = cur.fetchone()
            return self._workspace_state(*row) if row is not None else None

    def write_code_workspace_sync_state(
        self,
        account_id: str,
        root_id: str,
        state: Mapping[str, Any],
    ) -> dict[str, Any]:
        replacement = copy.deepcopy(dict(state))
        return self.mutate_code_workspace_sync_state(
            account_id,
            root_id,
            lambda _current: replacement,
        )

    def list_code_workspace_sync_states(self, account_id: str) -> list[tuple[str, dict[str, Any]]]:
        """List one account's durable workspace states for reconciliation."""

        self._validate_workspace_sync_identity(account_id, "registry")
        with self._workspace_sync_connection(account_id) as conn, conn.cursor() as cur:
            return self._list_workspace_states(cur, account_id)

    @staticmethod
    def _list_workspace_states(cur, account_id):
        cur.execute(
            "SELECT root_id, state, lease_owner, lease_expires_at "
            "FROM code_workspace_sync_roots "
            "WHERE account_id = %s AND root_id <> %s ORDER BY root_id",
            (account_id, CODE_WORKSPACE_SYNC_BINDINGS_ROOT_ID),
        )
        return [
            (root_id, SQLControlPlaneStore._workspace_state(raw, owner, expires))
            for root_id, raw, owner, expires in cur.fetchall()
        ]

    @staticmethod
    def _workspace_state(raw, owner, expires):
        decoded = decode_json_value(raw, {})
        state = dict(decoded) if isinstance(decoded, Mapping) else {}
        expires = decode_utc_timestamp(expires)
        state["lease_owner"] = owner
        state["lease_expires_at"] = expires.timestamp() if expires is not None else None
        return state

    def list_code_workspace_sync_registrations(
        self,
    ) -> list[tuple[str, str, dict[str, Any]]]:
        """Scan registered accounts for recovery and directory conflict checks."""
        result = []
        with self._workspace_sync_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT account_id FROM code_workspace_sync_accounts ORDER BY account_id")
            accounts = cur.fetchall()
            for (account_id,) in accounts:
                self.sql_dialect.bind_tenant(conn, account_id)
                for root_id, state in self._list_workspace_states(cur, account_id):
                    try:
                        self._validate_workspace_sync_identity(account_id, root_id)
                    except ValueError:
                        continue
                    result.append((account_id, root_id, state))
            if accounts:
                scope = current_tenant_scope()
                self.sql_dialect.bind_tenant(conn, scope.account_id if scope else "")
        return result

    def mutate_code_workspace_sync_state(
        self,
        account_id: str,
        root_id: str,
        mutator: Callable[[dict[str, Any] | None], Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Apply one workspace state transition under a SQL row lock."""

        self._validate_workspace_sync_identity(account_id, root_id)
        if not callable(mutator):
            raise ValueError("workspace sync mutator must be callable")
        d = self.sql_dialect
        with self._workspace_sync_connection(account_id, write=True) as conn:
            with conn.cursor() as cur:
                d.ensure_workspace_root(cur, account_id, root_id)
                cur.execute(
                    "SELECT state, lease_owner, lease_expires_at "
                    "FROM code_workspace_sync_roots "
                    "WHERE account_id = %s AND root_id = %s FOR UPDATE",
                    (account_id, root_id),
                )
                row = cur.fetchone()
                if row is None:
                    raise RuntimeError("workspace sync state row was not created")
                current = self._workspace_state(*row)
                updated = mutator(copy.deepcopy(current))
                if not isinstance(updated, Mapping):
                    raise ValueError("workspace sync mutator must return a mapping")
                result = copy.deepcopy(dict(updated))
                lease_owner = result.get("lease_owner")
                lease_expires_at = result.get("lease_expires_at")
                cur.execute(
                    "UPDATE code_workspace_sync_roots "
                    f"SET state = %s, lease_owner = %s, lease_expires_at = {d.from_unixtime()}, "
                    f"updated_at = {d.now_sql()} "
                    "WHERE account_id = %s AND root_id = %s",
                    (
                        self._json(result),
                        str(lease_owner) if lease_owner else None,
                        float(lease_expires_at) if lease_expires_at is not None else None,
                        account_id,
                        root_id,
                    ),
                )
            return result

    @staticmethod
    def _validate_workspace_sync_identity(account_id: str, root_id: str) -> None:
        for label, value in (("account_id", account_id), ("root_id", root_id)):
            if (
                not isinstance(value, str)
                or not value
                or len(value) > 128
                or "/" in value
                or "\\" in value
                or value in {".", ".."}
            ):
                raise ValueError(f"workspace sync {label} is invalid")

    # ------------------------------------------------------------------
    # Sentinel parsing
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_path(path: str) -> tuple[str, str]:
        """Parse sentinel path → (entity_type, account_id).

        Returns ("accounts", "") for global accounts.
        """
        if not path.startswith(_CP + ":"):
            raise ValueError(f"Invalid control-plane path: {path}")
        rest = path[len(_CP) + 1 :]
        parts = rest.split(":", 1)
        entity = parts[0]
        account_id = parts[1] if len(parts) > 1 else ""
        return entity, account_id

    # ------------------------------------------------------------------
    # read_json / write_json — interface-compatible with ControlPlaneStore
    # ------------------------------------------------------------------

    def read_json(self, path: str, default: Any) -> Any:
        result = self._read_json(path, default, snapshot := [path, None, {}, (None, None), frozenset(), [0], 0, {}])
        if (entity := self._parse_path(path)[0]) in ("accounts", "users", "agents") and isinstance(result, dict):
            (result := _RegistrySnapshot(result))._snapshot, snapshot[1] = snapshot, copy.deepcopy(result.get(entity, {}))
            result[entity], result[entity]._snapshot = _RegistrySnapshot(result.get(entity, {})), snapshot
        return result

    @staticmethod
    def _page_filters(column, after, query):
        lower_bound, values = cursor_clause(column, after)
        clauses = [lower_bound] if lower_bound else []
        params = list(values)
        if query:
            clauses.append(f"AND POSITION(LOWER(%s) IN LOWER({column}))>0")
            params.append(query)
        return " ".join(clauses), params

    def list_accounts_page(self, limit: int, after: str, query: str) -> list[dict]:
        filters, params = self._page_filters("account_id", after, query)
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT a.account_id,a.status,a.created_at, "
                    "(SELECT COUNT(*) FROM cp_users u WHERE u.account_id=a.account_id AND u.status='active') "
                    "FROM (SELECT account_id,status,created_at FROM cp_accounts WHERE 1=1 "
                    f"{filters} ORDER BY account_id LIMIT %s) a "
                    "ORDER BY a.account_id",
                    (*params, limit + 1),
                )
                fields = ("account_id", "status", "created_at", "user_count")
                items = [dict(zip(fields, row, strict=True)) for row in cur.fetchall()]
                if self.sql_dialect.name == "mysql":
                    for item in items:
                        if item["created_at"] is not None:
                            item["created_at"] = decode_utc_timestamp(item["created_at"])
                return items
        finally:
            conn.rollback()
            self._return_connection(conn)

    def list_identity_page(
        self, kind: str, account_id: str, limit: int, after: str, query: str, *, owner_user_id: str | None = None,
    ) -> list[dict]:
        table, id_field, fields = {
            "users": ("cp_users", "user_id", "user_id, role, status, created_at"),
            "agents": ("cp_agents", "agent_id", "agent_id, owner_user_id, status, created_at, purpose, provisioning_operation_id, display_name, description"),
        }[kind]
        filters, values = self._page_filters(id_field, after, query)
        params = [account_id, *values]
        owner_filter = ""
        if kind == "agents" and owner_user_id is not None:
            owner_filter = "AND owner_user_id=%s "
            params.append(owner_user_id)
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {fields} FROM {table} WHERE account_id=%s AND status='active' "
                    f"{filters} "
                    f"{owner_filter}ORDER BY {id_field} LIMIT %s",
                    (*params, limit + 1),
                )
                columns = fields.split(", ")
                items = [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]
                if kind == "agents":
                    for item in items:
                        _agent_text(item)
                if self.sql_dialect.name == "mysql":
                    for item in items:
                        if item.get("created_at") is not None:
                            item["created_at"] = decode_utc_timestamp(item["created_at"])
                return items
        finally:
            conn.rollback()
            self._return_connection(conn)

    def ensure_memorybot_agent(
        self, account_id: str, user_id: str, user_created_at, agent_id: str,
        operation_id: str, display_name: str, description: str,
    ) -> dict:
        """Register a fixed dedicated Agent for one current user generation."""
        fields = ("agent_id", "owner_user_id", "created_at", "status", "purpose",
                  "provisioning_operation_id", "display_name", "description")
        with self._connection_transaction() as conn:
            with conn.cursor() as cur:
                lock_space_account(cur, account_id, dialect=self.sql_dialect)
                cur.execute(
                    "SELECT 1 FROM cp_accounts WHERE account_id=%s AND status='active'",
                    (account_id,),
                )
                if not cur.fetchone():
                    raise PermissionError("account is inactive or missing")
                cur.execute(
                    "SELECT 1 FROM cp_users WHERE account_id=%s AND user_id=%s "
                    "AND status='active' AND created_at=%s FOR UPDATE",
                    (account_id, user_id, self._ts(user_created_at)),
                )
                if not cur.fetchone():
                    raise PermissionError("user identity has changed")
                cur.execute(
                    "SELECT " + ", ".join(fields) + " FROM cp_agents "
                    "WHERE account_id=%s AND agent_id=%s FOR UPDATE",
                    (account_id, agent_id),
                )
                existing = cur.fetchone()
                if existing:
                    agent = dict(zip(fields, existing, strict=True))
                    if (agent["owner_user_id"], agent["purpose"],
                        agent["provisioning_operation_id"], agent["status"]) != (
                            user_id, "memorybot", operation_id, "active"
                        ):
                        raise PermissionError("dedicated Agent registration differs from its reservation")
                else:
                    inserted = self.sql_dialect.insert_cp_agent(
                        cur,
                        (account_id, agent_id, user_id, "memorybot", operation_id, display_name, description),
                    )
                    agent = dict(zip(fields, inserted, strict=True))
                    cur.execute(
                        "UPDATE cp_accounts SET authz_rev=authz_rev+1 WHERE account_id=%s",
                        (account_id,),
                    )
        _agent_text(agent)
        agent["created_at"] = self._format_iso(agent["created_at"])
        return agent

    def get_account(self, account_id: str) -> dict | None:
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT status, authz_rev, created_at FROM cp_accounts WHERE account_id=%s",
                            (account_id,))
                row = cur.fetchone()
                return ({"account_id": account_id, "status": row[0], "authz_rev": row[1],
                         "created_at": self._format_iso(row[2])} if row else None)
        finally:
            conn.rollback()
            self._return_connection(conn)

    def set_account_status(self, account_id: str, status: str, *, audit: IdentityAuditContext | dict | None = None) -> dict:
        from core.tenant_scope import account_fence_key
        with self._connection_transaction() as conn:
            with conn.cursor() as cur:
                self.sql_dialect.acquire_xact_lock(cur, account_fence_key(account_id))
                lock_space_account(cur, account_id, dialect=self.sql_dialect)
                cur.execute("SELECT status, authz_rev FROM cp_accounts WHERE account_id=%s FOR UPDATE",
                            (account_id,))
                row = cur.fetchone()
                if row is None:
                    raise FileNotFoundError("account not found")
                if row[0] == "deleted" and status != "deleted":
                    raise ValueError("account is deleted")
                if row[0] == "deleting" and status != "deleting":
                    raise ValueError("account deletion is in progress")
                revision = row[1] + (row[0] != status)
                cur.execute("UPDATE cp_accounts SET status=%s, authz_rev=%s WHERE account_id=%s",
                            (status, revision, account_id))
                if audit is not None or row[0] != status:
                    context = IdentityAuditContext.coerce(audit)
                    self._identity_audit(cur, account_id, _account_status_audit_context(
                        context, account_id, status, revision,
                    ))
        return {"account_id": account_id, "status": status, "authz_rev": revision}

    def create_account_with_admin(
        self, account_id: str, user_id: str, key: str, *, audit: IdentityAuditContext | dict | None = None,
    ) -> None:
        key_col = self._col("key")
        with self._connection_transaction() as conn:
            with conn.cursor() as cur:
                lock_space_account(cur, "__accounts__", dialect=self.sql_dialect)
                cur.execute("SELECT 1 FROM cp_accounts WHERE account_id=%s", (account_id,))
                if cur.fetchone():
                    raise ValueError(f"account already exists: {account_id}")
                now = self._ts(datetime.now(UTC))
                cur.execute("INSERT INTO cp_accounts(account_id,registry_rev,created_at) VALUES (%s,%s,%s)", (account_id, rev := self._audit_rev(cur, account_id, initial=True) + 1, now))
                cur.execute(
                    f"INSERT INTO cp_users(account_id,user_id,role,{key_col},created_at,identity_gen) VALUES (%s,%s,'admin',%s,%s,%s)", (account_id, user_id, key, now, admin_gen := str(uuid.uuid4())),
                )
                context = IdentityAuditContext.coerce(audit)
                target = f"account:{account_id}"
                compatible = context.target in (None, "accounts", target)
                details = dict(context.details or {}) if compatible else {}
                details.update({"status": "active"} if details.keys() & {"status", "statuses"} else {})
                details.pop("statuses", None)
                details.pop("authz_rev", None)
                details["admin_user_id"] = user_id
                details["admin_identity_gen"] = admin_gen
                self._identity_audit(cur, account_id, replace(context, action="account_created", target=target, details=details), rev=rev)

    def get_member_key(self, account_id: str, user_id: str) -> str | None:
        key_col = self._col("key")
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT u.{key_col} FROM cp_users u JOIN cp_accounts a USING(account_id) "
                    "WHERE u.account_id=%s AND u.user_id=%s AND u.status='active' AND a.status='active' "
                    "AND LOWER(u.role) IN ('user', 'member')",
                    (account_id, user_id),
                )
                row = cur.fetchone()
                return row[0] if row else None
        finally:
            conn.rollback()
            self._return_connection(conn)

    def resolve_user_key(
        self, api_key: str, account_hint: str | None = None, *, include_generation: bool = False
    ) -> dict | None:
        key_col = self._col("key")
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT u.account_id,u.user_id,u.role,u.created_at FROM cp_users u "
                    "JOIN cp_accounts a USING(account_id) "
                    f"WHERE u.{key_col}=%s AND u.status='active' AND a.status='active' "
                    "AND (%s IS NULL OR u.account_id=%s) LIMIT 1",
                    (api_key, account_hint, account_hint),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                account_id, user_id, role, created_at = row
                identity = {"account_id": account_id, "user_id": user_id, "role": role}
                if include_generation and created_at is not None:
                    identity["created_at"] = self._format_iso(created_at)
                return identity
        finally:
            conn.rollback()
            self._return_connection(conn)

    def _read_json(self, path: str, default: Any, snapshot) -> Any:
        entity, account_id = self._parse_path(path)
        key_col = self._col("key")
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                def registry_rows(query, params):
                    rev = self._registry_rev(cur, account_id)
                    for _ in range(5):
                        cur.execute(query, params)
                        rows, prior_rev, rev = cur.fetchall(), rev, self._registry_rev(cur, account_id)
                        if prior_rev == rev:
                            snapshot[2], snapshot[3] = {r[0]: r[-1] for r in rows}, rev
                            return rows
                    raise ValueError("Registry read conflict")
                if entity == "accounts":
                    cur.execute("SELECT account_id, created_at, status, authz_rev FROM cp_accounts")
                    rows = cur.fetchall()
                    snapshot[2].update((r[0], r[3]) for r in rows)
                    if not rows:
                        return default
                    return {
                        "accounts": {
                            r[0]: {
                                "created_at": self._format_iso(r[1]),
                                "status": r[2],
                            }
                            for r in rows
                        }
                    }

                elif entity == "users":
                    rows = registry_rows(
                        f"SELECT user_id, role, {key_col}, created_at, status "
                        ", identity_gen "
                        "FROM cp_users WHERE account_id = %s AND status = 'active'",
                        (account_id,),
                    )
                    if not rows:
                        return default
                    return {
                        "users": {
                            r[0]: {
                                "role": r[1],
                                "key": r[2],
                                "created_at": self._format_iso(r[3]),
                                "status": r[4],
                            }
                            for r in rows
                        }
                    }

                elif entity == "agents":
                    rows = registry_rows(
                        "SELECT agent_id, owner_user_id, created_at, status, purpose, "
                        "provisioning_operation_id, display_name, description "
                        ", identity_gen "
                        "FROM cp_agents WHERE account_id = %s AND status = 'active'",
                        (account_id,),
                    )
                    if not rows:
                        return default
                    return {
                        "agents": {
                            r[0]: _agent_text({
                                "owner_user_id": r[1],
                                "created_at": self._format_iso(r[2]),
                                "status": r[3],
                                "purpose": r[4],
                                "provisioning_operation_id": r[5],
                                "display_name": r[6],
                                "description": r[7],
                            })
                            for r in rows
                        }
                    }

                elif entity == "audit_logs":
                    cur.execute(
                        "SELECT log_id, actor, target, action, "
                        "timestamp, result, trace_id, details "
                        "FROM cp_audit_logs WHERE account_id = %s "
                        "ORDER BY timestamp, CASE WHEN action='user_deleted' THEN 1 ELSE 0 END, log_id",
                        (account_id,),
                    )
                    rows = cur.fetchall()
                    if not rows:
                        return default
                    return {
                        "events": [
                            {
                                "log_id": r[0],
                                "actor": r[1] or "",
                                "target": r[2] or "",
                                "action": r[3] or "",
                                "timestamp": self._format_iso(r[4]),
                                "result": r[5] or "",
                                "trace_id": r[6] or "",
                                "details": (
                                    decoded if isinstance((decoded := decode_json_value(r[7], {})), dict) else {}
                                ),
                            }
                            for r in rows
                        ]
                    }

                else:
                    return default
        except Exception:
            if entity in ("accounts", "users", "agents"):
                raise
            logger.warning(
                "[SQLControlPlaneStore] read_json failed for %s",
                path,
                exc_info=True,
            )
            return default
        finally:
            conn.rollback()
            self._return_connection(conn)

    def _identity_audit(self, cur, account_id, audit: IdentityAuditContext, *, track_rev=True, rev=None):
        if not account_id:
            raise ValueError("Identity audit requires an account ID")
        event = build_audit_log(actor=audit.actor, target=audit.target or f"account:{account_id}", action=audit.action,
                                result="success", trace_id=audit.trace_id, details=audit.details)
        self._insert_audit_log(cur, {"account_id": account_id, **asdict(event)})

        if track_rev and audit.action in ("user_created", "user_deleted", "agent_created", "agent_deleted", "agent_updated", "user_key_rotated", "role_changed"):
            mysql = self.sql_dialect.name == "mysql"
            cur.execute("UPDATE cp_accounts SET registry_rev=" + ("LAST_INSERT_ID(registry_rev+1) WHERE account_id=%s" if mysql else "registry_rev+1 WHERE account_id=%s RETURNING registry_rev"), (account_id,))
            rev = (cur.lastrowid if mysql else cur.fetchone()[0]) if cur.rowcount > 0 else self._audit_rev(cur, account_id) + 1
        if rev is not None:
            cur.execute("UPDATE cp_audit_logs SET lifecycle_rev=%s WHERE log_id=%s", (rev, event.log_id))
            return rev
    def write_json(self, path: str, data: Any, *, preserve_admin: bool = False, audit: IdentityAuditContext | dict | None = None) -> bool | None:
        entity, account_id = self._parse_path(path)
        if entity not in ("accounts", "users", "agents"):
            return self._write_json(path, data)
        current = data.get(entity, {})
        outer, inner = (doc._snapshot if isinstance(doc, _RegistrySnapshot) else None for doc in (data, current))
        snapshot = None if (wrong_path := any(s is not None and s[0] != path for s in (outer, inner))) else outer or inner
        previous, generations, (read_rev, snapshot_authz_rev), own_revs = snapshot[1:5] if snapshot else ({}, {}, (None, None), frozenset())
        generations, observed, context, writes = generations.copy(), snapshot[7].copy() if snapshot else {}, IdentityAuditContext.coerce(audit), []
        update_field = {("users", "role_changed"): "role", ("users", "user_key_rotated"): "key", ("agents", "agent_updated"): "owner_user_id"}.get((entity, context.action))
        table, id_column, fields = {
            "accounts": ("cp_accounts", "account_id", ("status", "created_at")),
            "users": ("cp_users", "user_id", ("role", "key", "status", "created_at")),
            "agents": ("cp_agents", "agent_id", ("owner_user_id", "created_at", "status", "purpose", "provisioning_operation_id", "display_name", "description")),
        }[entity]
        defaults = {
            "role": "user", "key": "", "status": "active", "owner_user_id": "", "created_at": None,
            "purpose": "", "provisioning_operation_id": "", "display_name": "", "description": "",
        }
        key_col = self._col("key")

        def normalize(field, value, *, stored=False):
            if field == "created_at":
                return decode_utc_timestamp(value)
            if stored and field in _AGENT_TEXT_FIELDS and value is None:
                return ""
            return defaults[field] if not stored and value in (None, "") else value

        for identity, info in current.items():
            before, normalized = previous.get(identity), {f: normalize(f, info.get(f)) for f in fields}
            pending = [f for f in fields if before is None or normalized[f] != normalize(f, before.get(f, defaults[f]), stored=True) != normalize(f, info.get(f, defaults[f]), stored=True)]
            if (explicit := update_field if context.target == f"{entity[:-1]}:{identity}" else None) or pending:
                writes.append((identity, before, normalized, pending, explicit))
        batch = len(pending_ids := previous.keys() - current.keys()) + len(writes) > 1

        def matches(identity, row):
            if not row:
                return False
            if entity == "accounts":
                return row[-1] == generations[identity]
            # Legacy generations are NULL on A and empty elsewhere. Both
            # still require the creation time to match the snapshot.
            expected = generations.get(identity) or ""
            if (row[-1] or "") != expected:
                return False
            return bool(expected) or decode_utc_timestamp(row[-2]) == decode_utc_timestamp(
                previous[identity].get("created_at")
            )

        def missing(identity=None):
            if batch:
                raise ValueError("conflicting registry snapshots" if identity is None else f"{entity[:-1]} no longer exists: {identity}")
            return False
        if wrong_path or (outer is not None and inner is not outer) or (snapshot and snapshot[5][0] != snapshot[6]):
            return missing()
        with self._connection_transaction() as conn:
            with conn.cursor() as cur:
                if account_id:
                    self.bind_tenant(conn, account_id, wait_for_fence=False)
                lock_space_account(cur, account_id or "__accounts__", dialect=self.sql_dialect)
                had_admin = False
                if preserve_admin:
                    cur.execute(
                        "SELECT 1 FROM cp_users WHERE account_id=%s AND role='admin' "
                        "AND status='active' LIMIT 1", (account_id,),
                    )
                    had_admin = bool(cur.fetchone())
                mutations, matched, unchanged, generated = [], False, None, {}
                registrations, bootstrap = self._registration_ids(cur, account_id, pending_ids) if entity == "users" and pending_ids and not preserve_admin else (set(), None)
                for identity in pending_ids:
                    if entity != "accounts":
                        cur.execute(f"SELECT created_at, identity_gen FROM {table} WHERE account_id=%s AND {id_column}=%s AND status='active' FOR UPDATE", (account_id, identity))
                        if not matches(identity, cur.fetchone()):
                            return missing(identity)
                    if entity == "users":
                        if preserve_admin:
                            cur.execute(
                                "SELECT 1 FROM cp_agents WHERE account_id=%s AND owner_user_id=%s "
                                "AND status='active' LIMIT 1", (account_id, identity),
                            )
                            if cur.fetchone():
                                raise ValueError("Reassign the user's Agents before removing this user")
                            cur.execute(
                                f"UPDATE cp_users SET status='deleted', {key_col}='revoked' "
                                "WHERE account_id=%s AND user_id=%s AND status='active'",
                                (account_id, identity),
                            )
                            affected, physical = cur.rowcount > 0, False
                        else:
                            affected, physical = self._delete_user_row(cur, account_id, identity)
                        if not affected:
                            return missing(identity)
                        mutations.append(_IdentityMutation(identity, "removed" if physical else "soft_deleted"))
                        if self.sql_dialect.table_exists(cur, "feedback_log"):
                            from fs.sql_adapter.feedback_store import SQLFeedbackStore

                            self.bind_tenant(conn, account_id)
                            SQLFeedbackStore.delete_user_in_transaction(
                                cur, account_id, identity, self.sql_dialect,
                            )
                        continue
                    where = f"{id_column}=%s"
                    values = [identity]
                    if entity != "accounts":
                        where += " AND account_id=%s"
                        values.append(account_id)
                        cur.execute(f"UPDATE {table} SET status='deleted' WHERE {where} AND status='active'", values)
                    else:
                        if (before_status := normalize("status", previous[identity].get("status"))) == "deleted":
                            cur.execute("SELECT 1 FROM cp_accounts WHERE account_id=%s AND status='deleted' AND authz_rev=%s FOR UPDATE", (identity, generations[identity]))
                            if cur.fetchone():
                                continue
                            return missing(identity)
                        cur.execute(f"UPDATE cp_accounts SET status='deleted', authz_rev=authz_rev+1 WHERE {where} AND status=%s AND status<>'deleted' AND authz_rev=%s", (identity, before_status, generations[identity]))
                    if cur.rowcount <= 0:
                        return missing(identity)
                    mutations.append(_IdentityMutation(identity, "updated", ("status",), "deleted") if entity == "accounts" else _IdentityMutation(identity, "soft_deleted"))
                fields, created, deleted = fields if entity == "accounts" else (*fields, "identity_gen"), f"{entity[:-1]}_created", f"{entity[:-1]}_deleted"
                def action_for(uid): return context.action if context.target in (None, entity, f"{entity[:-1]}:{uid}") else None
                candidates = {uid for uid, before, *_ in writes if before is None and (snapshot or action_for(uid) != created)} if entity != "accounts" else set()
                current_rev, current_authz_rev = self._registry_rev(cur, account_id, lock=True) if snapshot and entity != "accounts" else (None, None)
                def audited(ids, actions, kind=entity, field=None): return {uid for uid, *_, rev in self._identity_audits(cur, account_id, ids, actions, kind, read_rev) if rev not in own_revs and (field is None or rev > observed.get((uid, field), read_rev))} if ids else set()
                blocked_ids = audited(candidates, (created, deleted) if snapshot else (deleted,)) if not snapshot or current_rev != read_rev else set()
                if blocked_ids and snapshot_authz_rev == 0 and current_authz_rev:
                    raise ValueError("Registry write conflict")
                replay_actions = {"key": "user_key_rotated", "role": "role_changed"} if entity == "users" else {"owner_user_id": "agent_updated"}
                stale, expected = read_rev is not None and current_rev != read_rev + len(own_revs), getattr(data, "_owner_gens", {})
                replayed_ids = {field: audited({uid for uid, before, _, pending, _ in writes if before is not None and field in pending}, (action,), field=field) for field, action in replay_actions.items()} if stale else {}
                replaced = audited({info["owner_user_id"] for _, _, info, pending, _ in writes if "owner_user_id" in pending and info["owner_user_id"]}, ("user_created", "user_deleted"), "users") if stale and entity == "agents" else set()
                for identity, before, info, pending, explicit_update in writes:
                    owner = info.get("owner_user_id")
                    if entity == "agents" and owner and owner != (before or {}).get("owner_user_id"):
                        cur.execute(
                            "SELECT identity_gen FROM cp_users WHERE account_id=%s AND user_id=%s AND status='active' FOR UPDATE",
                            (account_id, owner),
                        )
                        if not (row := cur.fetchone()):
                            raise ValueError("Agent owner is no longer registered")
                        if owner in replaced or (owner in expected and row[0] != expected[owner]):
                            raise ValueError("Registry write conflict")
                    if before is None:
                        where = f"{id_column}=%s"
                        identity_values = [identity]
                        if entity != "accounts":
                            where += " AND account_id=%s"
                            identity_values.append(account_id)
                        cur.execute(f"SELECT status FROM {table} WHERE {where} FOR UPDATE", identity_values)
                        existing = cur.fetchone()
                        restore = ((action := action_for(identity)) == created or (entity == "accounts" and info["status"] == "active" and action in ("account_status_changed", "account_activated"))) and context.target == f"{entity[:-1]}:{identity}" and info["status"] != "deleted"
                        if existing and existing[0] == "deleted" and (entity == "accounts" if snapshot else entity != "users" and not restore):
                            return missing(identity)
                        if existing and (entity == "users" or existing[0] != "deleted"):
                            if snapshot is None and action != created and not batch:
                                return False
                            raise ValueError(f"{entity[:-1]} already exists: {identity}")
                        if entity != "accounts":
                            if identity in blocked_ids:
                                return missing(identity)
                            info["identity_gen"] = generations[identity] = str(uuid.uuid4())
                        if existing and entity == "accounts":
                            cur.execute("UPDATE cp_accounts SET status = %s, authz_rev = authz_rev + 1 WHERE account_id = %s", (status := info["status"], identity))
                            mutations.append(_IdentityMutation(identity, "updated", ("status",), status))
                            continue
                        field_values = [
                            (
                                self._ts(info.get(field) or None)
                                if field == "created_at"
                                else info[field]
                            )
                            for field in fields
                        ]
                        if existing:
                            if entity == "agents":
                                mutations.append(_IdentityMutation(identity, "restored", status=info["status"], value=owner))
                            cur.execute(
                                f"UPDATE {table} SET "
                                + ",".join(f"{self._col(field)}={self._value_placeholder(field)}" for field in fields)
                                + f" WHERE {where}",
                                [*field_values, *identity_values],
                            )
                            continue
                        columns = [id_column, *fields]
                        values = [identity, *field_values]
                        if entity != "accounts":
                            columns.insert(0, "account_id")
                            values.insert(0, account_id)
                        else:
                            columns.append("registry_rev")
                            values.append(self._audit_rev(cur, identity, initial=True))
                        placeholders = ",".join(self._value_placeholder(col) for col in columns)
                        quoted_cols = ",".join(self._col(col) for col in columns)
                        cur.execute(f"INSERT INTO {table} ({quoted_cols}) VALUES ({placeholders})", values)
                        mutations.append(_IdentityMutation(identity, "created", status=info["status"], value=info.get("role", owner)))
                    else:
                        lookup, identity_values = (f"{id_column}=%s", [identity]) if entity == "accounts" else (f"{id_column}=%s AND account_id=%s AND status = 'active'", [identity, account_id])
                        selected = pending + ([extra] if (read_extra := (extra := "owner_user_id" if entity == "agents" else explicit_update) and extra not in pending) else [])
                        columns = ",".join(map(self._col, selected)) + (",authz_rev" if entity == "accounts" else ",created_at,identity_gen")
                        cur.execute(f"SELECT {columns} FROM {table} WHERE {lookup} FOR UPDATE", identity_values)
                        if not matches(identity, row := cur.fetchone()):
                            return missing(identity)
                        conflict = any((actual := normalize(f, v, stored=True)) != normalize(f, before.get(f, defaults[f]), stored=entity != "accounts") and (entity == "accounts" or actual != info[f]) for f, v in zip(pending, row))
                        changed = [f for f, value in zip(pending, row) if info[f] != normalize(f, value, stored=True)]
                        row, matched, role_conflict = row[:len(selected)], True, "role" in changed and decode_utc_timestamp(row[-2]) != decode_utc_timestamp(before.get("created_at"))
                        if conflict or role_conflict or any(field in changed and identity in ids for field, ids in replayed_ids.items()) or (explicit_update and read_extra and info[update_field] != normalize(update_field, row[-1], stored=True)):
                            raise ValueError("Registry write conflict")
                        if explicit_update and update_field not in changed and (entity == "users" or not set(changed) - {"status"}):
                            unchanged = _IdentityMutation(identity, "unchanged", (update_field,), status="active" if entity != "accounts" else info["status"], value=info.get("role", owner))
                        observed.update({(identity, f): current_rev for f in (selected if explicit_update else pending) if f in replay_actions and f not in changed})
                        if not changed:
                            continue
                        values = [
                            (
                                self._ts(info.get(field) or None)
                                if field == "created_at"
                                else info.get(field, defaults[field])
                            )
                            for field in changed
                        ]
                        where = f"{id_column}=%s"
                        values.append(identity)
                        if entity != "accounts":
                            where += " AND account_id=%s"
                            values.append(account_id)
                            where += " AND status = 'active'"
                        cur.execute(
                            f"UPDATE {table} SET "
                            + ",".join(f"{self._col(field)}={self._value_placeholder(field)}" for field in changed)
                            + f" WHERE {where}",
                            values,
                        )
                        if entity == "accounts" and "status" in changed:
                            cur.execute("UPDATE cp_accounts SET authz_rev=authz_rev+1 WHERE account_id=%s", (identity,))
                        mutations.append(_IdentityMutation(identity, "updated", tuple(changed), info["status"] if entity == "accounts" or "status" in changed else "active", row[-1] if entity == "agents" and read_extra else info.get("role", owner)))
                        if entity == "users" and cur.rowcount == 0:
                            if self.sql_dialect.name == "mysql":
                                cur.execute(
                                    "SELECT 1 FROM cp_users WHERE user_id=%s AND account_id=%s AND status='active'",
                                    (identity, account_id),
                                )
                                if cur.fetchone() is None:
                                    raise ValueError(f"user no longer exists: {identity}")
                            else:
                                raise ValueError(f"user no longer exists: {identity}")
                if had_admin:
                    cur.execute(
                        "SELECT 1 FROM cp_users WHERE account_id=%s AND role='admin' "
                        "AND status='active' LIMIT 1",
                        (account_id,),
                    )
                    if not cur.fetchone():
                        raise ValueError("Keep at least one tenant administrator")
                if unchanged and not (entity == "agents" and any(m.kind == "restored" for m in mutations) and all(m.identity != unchanged.identity for m in mutations)):
                    self._audit_mutations(cur, entity, account_id, [unchanged], registrations, bootstrap, context, generations, track_rev=False)
                    audit, unchanged = replace(context, action=None, target=None, details=None), None
                if mutations:
                    own_revs |= self._audit_mutations(cur, entity, account_id, mutations + [unchanged] if unchanged else mutations, registrations, bootstrap, replace(context, target="agents") if unchanged else audit, generations)
                if mutations and entity != "accounts":
                    cur.execute("UPDATE cp_accounts SET authz_rev=authz_rev+1 WHERE account_id=%s", (account_id,))
                refreshed = {uid: dict(previous.get(uid, current[uid])) for uid in current} if snapshot and (mutations or unchanged or matched) else None
                if refreshed is not None and (ids := [uid for uid, _, info, pending, _ in writes if "created_at" in pending and not info["created_at"]]):
                    cur.execute(f"SELECT {id_column}, created_at FROM {table} WHERE {'account_id=%s AND ' if account_id else ''}{id_column} IN ({','.join(['%s'] * len(ids))})", (account_id, *ids) if account_id else ids)
                    generated = {uid: self._format_iso(stamp) for uid, stamp in cur.fetchall()}
        if refreshed is not None:
            for uid, _, info, pending, _ in writes:
                refreshed[uid].update({f: (generated.get(uid) or self._format_iso(info[f])) if f == "created_at" else info[f] for f in pending})
                if type(record := current[uid]) is dict:
                    record.update((f, refreshed[uid][f]) for f in pending)
                elif type(current) in (dict, _RegistrySnapshot):
                    current[uid] = refreshed[uid].copy()
            snapshot[3] = read_rev, current_authz_rev + 1 if entity == "users" and mutations and current_authz_rev and snapshot_authz_rev == current_authz_rev else snapshot_authz_rev
            snapshot[6] = snapshot[5][0] = snapshot[5][0] + 1
            snapshot[1], snapshot[2], snapshot[4], snapshot[7] = refreshed, generations, own_revs, observed
        return bool(mutations or unchanged or matched)
    def _audit_mutations(self, cur, entity, account_id, mutations, registrations, bootstrap, audit, generations, *, track_rev=True):
        context, account_events, audit_events, revisions, values, statuses = IdentityAuditContext.coerce(audit), [], {}, set(), {m.identity: m.value for m in mutations}, {m.identity: m.status for m in mutations}
        include_status, supplied, batch = bool({"status", "statuses"} & (caller_details := dict(context.details or {})).keys()), caller_details.pop("role", None), caller_details.pop("roles", None)
        caller_details, physical_deleted, soft_deleted, restored = {k: v for k, v in caller_details.items() if k not in ("status", "statuses", "owner_user_id", "owner_user_ids")}, set(), set(), any(m.kind == "restored" for m in mutations)
        for identity, kind, fields, status, _ in mutations:
            if entity == "accounts":
                if kind == "created" or "status" in fields:
                    account_events.append((identity, "account_created" if kind == "created" else "account_status_changed", {"status": status} if include_status or "status" in fields else {}))
                if "created_at" in fields:
                    account_events.append((identity, "account_updated", {"fields": ["created_at"]}))
                continue
            if kind == "created" or (entity == "agents" and kind == "restored" and context.action == "agent_created"):
                audit_events.setdefault((entity[:-1] + "_created", track_rev), []).append(identity)
                continue
            if (removed := kind in ("removed", "soft_deleted")) or "status" in fields:
                audit_events.setdefault((action := entity[:-1] + ("_deleted" if removed or status == "deleted" else "_status_changed"), track_rev), []).append(identity)
                action == "user_deleted" and (physical_deleted if kind == "removed" else soft_deleted).add(identity)
            if entity == "agents" and (kind == "restored" or set(fields) - {"status"}):
                audit_events.setdefault(("agent_updated", track_rev and kind != "unchanged" and "owner_user_id" in fields), []).append(identity)
            for field, action in (("created_at", "user_updated"), ("role", "role_changed"), ("key", "user_key_rotated")):
                if entity == "users" and field in fields:
                    audit_events.setdefault((action, track_rev), []).append(identity)
        if entity == "accounts":
            context = replace(context, details=(caller_details := {k: v for k, v in caller_details.items() if k not in ("admin_user_id", "admin_identity_gen", "authz_rev")}))
            for identity, action, details in account_events:
                if action in ("account_created", "account_status_changed"):
                    cur.execute("SELECT authz_rev FROM cp_accounts WHERE account_id=%s", (identity,))
                    generations[identity] = cur.fetchone()[0]
                if action == "account_status_changed":
                    self._identity_audit(cur, identity, _account_status_audit_context(context, identity, details["status"], generations[identity], single_event=len(account_events) == 1))
                    continue
                target = context.target if (compatible := context.target in (None, "accounts", f"account:{identity}") and context.action == action) and len(account_events) == 1 and action != "account_updated" else None
                self._identity_audit(cur, identity, replace(context, action=action, target=target, details={**caller_details, **details} if compatible else details))
        for (action, track_event), ids in audit_events.items():
            compatible = context.target in (None, entity, identity_target := f"{entity[:-1]}:{ids[0]}" if len(ids) == 1 else None) and len(audit_events) == 1 and context.action == action
            details, key = {**(caller_details if compatible else {}), entity: sorted(ids)}, {"user_created": "role", "role_changed": "role", "agent_created": "owner_user_id", "agent_updated": "owner_user_id"}.get(action)
            if action.endswith("_status_changed") or (compatible and include_status and (action.endswith("_created") or (action == "agent_updated" and restored))):
                details["status" if identity_target else "statuses"] = statuses[ids[0]] if identity_target else {i: statuses[i] for i in ids}
            if key:
                if compatible and key == "role" and (supplied in ("ADMIN", "MEMBER") or isinstance(batch, dict) and any(v in ("ADMIN", "MEMBER") for v in batch.values())):
                    values = {i: {"admin": "ADMIN", "user": "MEMBER"}.get(values[i], values[i]) for i in ids}
                details[key if identity_target else key + "s"] = values[ids[0]] if identity_target else {i: values[i] for i in ids}
            if action == "user_created":
                details["registered_created_at"], details["registered_identity_gen"] = self._user_identities(cur, account_id, ids)
            if action == "user_deleted":
                details = {k: v for k, v in details.items() if k not in _USER_DELETION_KEYS} | (dict(soft_delete=True, soft_deleted_users=sorted(soft_deleted)) if soft_deleted else {})
                attribution = dict(removed_registrations=len(registrations & physical_deleted), removed_bootstrap_admin=bootstrap in physical_deleted, registration_source_unknown=bool(physical_deleted - registrations - {bootstrap}))
                details.update({k: v for k, v in attribution.items() if v})
            target = (context.target if compatible else identity_target if audit else None) or {"agent_created": identity_target or "agents", "user_created": identity_target}.get(action)
            revisions.add(self._identity_audit(cur, account_id, replace(context, action=action, target=target, details=details), track_rev=track_event))
        return revisions - {None, 0}
    def _bootstrap_user(self, cur, account_id, user_ids, since=None, generation=None):
        cur.execute(f"""SELECT 1 FROM cp_audit_logs WHERE account_id=%s AND result='success' AND action='user_deleted' AND {self.sql_dialect.json_contains("details")} LIMIT 1""", (account_id, self._json({"removed_bootstrap_admin": True})))
        if cur.fetchone():
            return None
        join = "FROM cp_users u JOIN cp_accounts a ON a.account_id=u.account_id WHERE u.account_id=%s"
        if since is not None:
            uid, = user_ids
            if generation:
                return uid if self._user_identities(cur, account_id, [uid])[1].get(uid) == generation else None
            cur.execute(f"SELECT u.created_at, a.created_at {join} AND u.user_id=%s AND u.created_at <= %s", (account_id, uid, since))
            return uid if (row := cur.fetchone()) and all(row) and timedelta() <= decode_utc_timestamp(row[0]) - decode_utc_timestamp(row[1]) <= timedelta(milliseconds=5) else None
        cur.execute(f"SELECT u.user_id {join} AND u.created_at=a.created_at LIMIT 2", (account_id,))
        if len(candidates := cur.fetchall()) == 1 and (uid := candidates[0][0]) in user_ids:
            cur.execute("SELECT 1 FROM cp_audit_logs WHERE account_id=%s AND action='account_updated' AND result='success' LIMIT 1", (account_id,))
            return None if cur.fetchone() or any(self._identity_audits(cur, account_id, [uid], ("user_deleted", "user_updated"))) else uid
    def _registration_ids(self, cur, account_id, user_ids):
        cur.execute("""SELECT details, timestamp FROM cp_audit_logs WHERE account_id=%s AND result='success' AND action='account_created' ORDER BY timestamp ASC LIMIT 1""", (account_id,))
        uid = details.get("admin_user_id") if (creation := cur.fetchone()) and isinstance(details := decode_json_value(creation[0], {}), dict) else None
        candidates = (user_ids & {uid} if uid else user_ids) - (registrations := self._registered_user_ids(cur, account_id, user_ids, uid, creation[1] if uid else None))
        return registrations, self._bootstrap_user(cur, account_id, candidates, creation[1] if uid else None, details.get("admin_identity_gen") if uid else None) if candidates else None
    def _registry_rev(self, cur, account_id, lock=False):
        cur.execute("SELECT registry_rev, authz_rev FROM cp_accounts WHERE account_id=%s" + (" FOR UPDATE" if lock else ""), (account_id,))
        return row if (row := cur.fetchone()) is not None else (self._audit_rev(cur, account_id), 0)
    def _audit_rev(self, cur, account_id, initial=False):
        if initial:
            lock_space_account(cur, account_id, dialect=self.sql_dialect)
        cur.execute("SELECT COALESCE(MAX(lifecycle_rev), 0) FROM cp_audit_logs WHERE account_id=%s", (account_id,))
        return row[0] if (row := cur.fetchone()) is not None else 0
    def _identity_audits(self, cur, account_id, ids, actions, entity="users", revision=None, *, seen_logs=None, match_ids=None):
        actions = (*actions, "account_created") if revision is not None and "user_created" in actions else actions
        marks, filters = ",".join(["%s"] * len(ids)), " OR ".join([self.sql_dialect.json_contains("details")] * len(ids))
        targets, values, last = [f"{entity[:-1]}:{uid}" for uid in ids], [self._json({entity: [uid]}) for uid in ids], ()
        skip = f"AND log_id NOT IN ({','.join(['%s'] * len(excluded))})" if (excluded := sorted(seen_logs or ())) else ""
        while last is not None:
            cur.execute(f"""SELECT log_id, action, timestamp, target, details, lifecycle_rev FROM cp_audit_logs WHERE account_id=%s AND result='success' AND action IN ({",".join(["%s"] * len(actions))})
                            {"AND lifecycle_rev > %s" if revision is not None else ""} AND (action='account_created' OR target IN ({marks}) OR (target IN (%s, %s) AND ({filters}))) {skip} {"AND log_id > %s" if last else ""} ORDER BY log_id LIMIT 64""", (account_id, *actions, *(() if revision is None else (revision,)), *targets, entity, f"account:{account_id}", *values, *excluded, *last))
            for log_id, action, stamp, target, payload, *revision_fields in (rows := cur.fetchall()):
                if seen_logs is not None and target in (entity, f"account:{account_id}"):
                    seen_logs.add(log_id)
                details = data if isinstance(data := decode_json_value(payload, {}), dict) else {}
                members = [details.get("admin_user_id")] if action == "account_created" else [target.partition(":")[2]] if target.startswith(f"{entity[:-1]}:") else details.get(entity)
                yield from ((uid, action, stamp, details, (revision_fields or [0])[0] or 0) for uid in (members if isinstance(members, list) else ()) if isinstance(uid, str) and uid in (ids if match_ids is None else match_ids))
            last = (rows[-1][0],) if len(rows) == 64 else None
    def _user_identities(self, cur, account_id, ids):
        cur.execute(f"SELECT user_id, created_at, identity_gen FROM cp_users WHERE account_id=%s AND user_id IN ({','.join(['%s'] * len(ids))})", (account_id, *ids))
        rows = cur.fetchall()
        return {u: self._format_iso(t) for u, t, _ in rows}, {u: g for u, _, g in rows}
    def _registered_user_ids(self, cur, account_id, user_ids, admin_id=None, since=None):
        registered, ids, latest, seen_logs, all_ids = set(), list(user_ids), {}, set(), set(user_ids)
        for start in range(0, len(ids), 100):
            for uid, action, stamp, details, rev in self._identity_audits(cur, account_id, ids[start:start + 100], ("user_created", "user_deleted"), seen_logs=seen_logs, match_ids=all_ids):
                if uid != admin_id or rev > 0 or details.get("registered_identity_gen") or stamp >= since:
                    latest[uid] = max(latest.get(uid, ()), (rev > 0, rev, decode_utc_timestamp(stamp), action == "user_deleted", details), key=lambda event: event[:4])
        for start in range(0, len(ids), 100):
            created, generations = self._user_identities(cur, account_id, ids[start:start + 100])
            for uid, (_, _, stamp, deleted, details) in ((u, latest[u]) for u in created if u in latest):
                generation, current, recorded = gens.get(uid) if isinstance(gens := details.get("registered_identity_gen"), dict) else None, decode_utc_timestamp(created[uid]), times.get(uid) if isinstance(times := details.get("registered_created_at"), dict) else None
                matches = generations[uid] == generation if generation else decode_utc_timestamp(recorded) == current if recorded is not None else stamp >= current
                registered.update([uid] if not deleted and matches else [])
        return registered

    def _delete_user_row(self, cur, account_id, user_id):
        key_col = self._col("key")
        params = (account_id, user_id)
        cur.execute("SAVEPOINT cp_delete_user")
        try:
            cur.execute("DELETE FROM cp_users WHERE account_id = %s AND user_id = %s AND status='active'", params)
            affected = physical = cur.rowcount > 0
        except Exception as exc:
            if not self.sql_driver.is_foreign_key_violation(exc):
                raise
            cur.execute("ROLLBACK TO SAVEPOINT cp_delete_user")
            cur.execute(
                f"UPDATE cp_users SET status = 'deleted', {key_col} = 'revoked' "
                "WHERE account_id = %s AND user_id = %s AND status='active'",
                params,
            )
            affected, physical = cur.rowcount > 0, False
        cur.execute("RELEASE SAVEPOINT cp_delete_user")
        return affected, physical

    def _write_json(self, path: str, data: Any) -> None:
        entity, account_id = self._parse_path(path)
        if entity != 'audit_logs':
            raise ValueError(f'Unknown control-plane entity: {entity}')
        with self._connection_transaction() as conn:
            with conn.cursor() as cur:
                for event in data.get('events', []):
                    self._insert_audit_log(cur, {**event, "account_id": account_id})

    def append_audit_log(self, account_id, event):
        with self._connection_transaction() as conn:
            with conn.cursor() as cur:
                self._insert_audit_log(cur, {**event, "account_id": account_id})

    def _insert_audit_log(self, cur, event):
        self.sql_dialect.insert_audit_log(cur, (
            event.get('log_id'), event['account_id'], event.get('actor', ''),
            event.get('target', ''), event.get('action', ''),
            event.get('timestamp') or None, event.get('result', ''),
            event.get('trace_id', ''), self._json(event.get('details', {})),
        ))
