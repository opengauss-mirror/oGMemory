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
from collections.abc import Callable, Mapping
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import Any

from core.tenant_scope import current_tenant_scope
from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn
from fs.sql_adapter.driver import decode_json_value, decode_utc_timestamp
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


def _account_status_audit_context(context: IdentityAuditContext, account_id: str, status: str,
                                  revision: int) -> IdentityAuditContext:
    action = "account_status_changed"
    suspended = context.action == "account_suspended" and status == "suspended"
    compatible = (context.target in (None, "accounts", f"account:{account_id}")
                  and (context.action in (None, action) or suspended))
    details = dict(context.details or {}) if compatible else {}
    details.update(status=status, authz_rev=revision)
    return replace(
        context,
        action=(context.action or action) if compatible else action,
        target=f"account:{account_id}",
        details=details,
    )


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
        self._snapshots = threading.local()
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
        return "%s"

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
        result = self._read_json(path, default)
        snapshots = getattr(self._snapshots, "values", None)
        if snapshots is None:
            snapshots = self._snapshots.values = {}
        if self._parse_path(path)[0] in ('accounts', 'users', 'agents'):
            if path not in snapshots and len(snapshots) >= 8:
                snapshots.pop(next(iter(snapshots)))
            snapshots[path] = copy.deepcopy(result)
        return result

    def list_accounts_page(self, limit: int, after: str, query: str) -> list[dict]:
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT a.account_id,a.status,a.created_at, "
                    "(SELECT COUNT(*) FROM cp_users u WHERE u.account_id=a.account_id AND u.status='active') "
                    "FROM (SELECT account_id,status,created_at FROM cp_accounts WHERE account_id>%s "
                    "AND POSITION(LOWER(%s) IN LOWER(account_id))>0 ORDER BY account_id LIMIT %s) a "
                    "ORDER BY a.account_id",
                    (after, query, limit + 1),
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
        params = [account_id, after, query]
        owner_filter = ""
        if kind == "agents" and owner_user_id is not None:
            owner_filter = "AND owner_user_id=%s "
            params.append(owner_user_id)
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {fields} FROM {table} WHERE account_id=%s AND status='active' "
                    f"AND {id_field}>%s AND POSITION(LOWER(%s) IN LOWER({id_field}))>0 "
                    f"{owner_filter}ORDER BY {id_field} LIMIT %s",
                    (*params, limit + 1),
                )
                columns = fields.split(", ")
                items = [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]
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
        self._snapshots.values = {}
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
                cur.execute("INSERT INTO cp_accounts(account_id,created_at) VALUES (%s,%s)", (account_id, now))
                cur.execute(
                    f"INSERT INTO cp_users(account_id,user_id,role,{key_col},created_at) VALUES (%s,%s,'admin',%s,%s)",
                    (account_id, user_id, key, now),
                )
                context = IdentityAuditContext.coerce(audit)
                target = f"account:{account_id}"
                compatible = context.target in (None, "accounts", target)
                details = dict(context.details or {}) if compatible else {}
                details["admin_user_id"] = user_id
                self._identity_audit(cur, account_id, replace(context, action="account_created", target=target, details=details))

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

    def _read_json(self, path: str, default: Any) -> Any:
        entity, account_id = self._parse_path(path)
        key_col = self._col("key")
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                if entity == "accounts":
                    cur.execute("SELECT account_id, created_at, status FROM cp_accounts")
                    rows = cur.fetchall()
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
                    cur.execute(
                        f"SELECT user_id, role, {key_col}, created_at, status "
                        "FROM cp_users WHERE account_id = %s AND status = 'active'",
                        (account_id,),
                    )
                    rows = cur.fetchall()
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
                    cur.execute(
                        "SELECT agent_id, owner_user_id, created_at, status, purpose, "
                        "provisioning_operation_id, display_name, description "
                        "FROM cp_agents WHERE account_id = %s AND status = 'active'",
                        (account_id,),
                    )
                    rows = cur.fetchall()
                    if not rows:
                        return default
                    return {
                        "agents": {
                            r[0]: {
                                "owner_user_id": r[1],
                                "created_at": self._format_iso(r[2]),
                                "status": r[3],
                                "purpose": r[4],
                                "provisioning_operation_id": r[5],
                                "display_name": r[6],
                                "description": r[7],
                            }
                            for r in rows
                        }
                    }

                elif entity == "audit_logs":
                    cur.execute(
                        "SELECT log_id, actor, target, action, "
                        "timestamp, result, trace_id, details "
                        "FROM cp_audit_logs WHERE account_id = %s "
                        "ORDER BY timestamp",
                        (account_id,),
                    )
                    rows = cur.fetchall()
                    if not rows:
                        return default
                    return {
                        "events": [
                            {
                                "log_id": r[0],
                                "actor": r[1],
                                "target": r[2],
                                "action": r[3],
                                "timestamp": self._format_iso(r[4]),
                                "result": r[5],
                                "trace_id": r[6],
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
            logger.warning(
                "[SQLControlPlaneStore] read_json failed for %s",
                path,
                exc_info=True,
            )
            return default
        finally:
            conn.rollback()
            self._return_connection(conn)

    def _identity_audit(self, cur, account_id, audit: IdentityAuditContext):
        if not account_id:
            raise ValueError("Identity audit requires an account ID")
        event = build_audit_log(actor=audit.actor, target=audit.target or f"account:{account_id}", action=audit.action,
                                result="success", trace_id=audit.trace_id, details=audit.details)
        self._insert_audit_log(cur, {"account_id": account_id, **asdict(event)})

    def write_json(self, path: str, data: Any, *, preserve_admin: bool = False) -> None:
        entity, account_id = self._parse_path(path)
        if entity not in ("accounts", "users", "agents"):
            return self._write_json(path, data)
        snapshots = getattr(self._snapshots, "values", {})
        previous = snapshots.pop(path, {}).get(entity, {})
        current = data.get(entity, {})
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
                for identity in previous.keys() - current.keys():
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
                                "WHERE account_id=%s AND user_id=%s",
                                (account_id, identity),
                            )
                        else:
                            self._delete_user_row(cur, account_id, identity)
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
                    cur.execute(f"UPDATE {table} SET status='deleted' WHERE {where}", values)
                for identity, info in current.items():
                    before = previous.get(identity)
                    owner = info.get("owner_user_id")
                    if entity == "agents" and owner and owner != (before or {}).get("owner_user_id"):
                        cur.execute(
                            "SELECT 1 FROM cp_users WHERE account_id=%s AND user_id=%s AND status='active'",
                            (account_id, owner),
                        )
                        if not cur.fetchone():
                            raise ValueError("Agent owner is no longer registered")
                    if before is None:
                        where = f"{id_column}=%s"
                        identity_values = [identity]
                        if entity != "accounts":
                            where += " AND account_id=%s"
                            identity_values.append(account_id)
                        cur.execute(f"SELECT status FROM {table} WHERE {where} FOR UPDATE", identity_values)
                        existing = cur.fetchone()
                        if existing and (entity == "users" or existing[0] != "deleted"):
                            raise ValueError(f"{entity[:-1]} already exists: {identity}")
                        field_values = [
                            (
                                self._ts(info.get(field) or None)
                                if field == "created_at"
                                else (info.get(field, defaults[field]) or defaults[field])
                            )
                            for field in fields
                        ]
                        if existing:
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
                        placeholders = ",".join(self._value_placeholder(col) for col in columns)
                        quoted_cols = ",".join(self._col(col) for col in columns)
                        cur.execute(f"INSERT INTO {table} ({quoted_cols}) VALUES ({placeholders})", values)
                    else:
                        changed = [field for field in fields if info.get(field) != before.get(field)]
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
                        if entity == "users":
                            where += " AND status = 'active'"
                        cur.execute(
                            f"UPDATE {table} SET "
                            + ",".join(f"{self._col(field)}={self._value_placeholder(field)}" for field in changed)
                            + f" WHERE {where}",
                            values,
                        )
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
                if entity in ("users", "agents"):
                    cur.execute("UPDATE cp_accounts SET authz_rev=authz_rev+1 WHERE account_id=%s", (account_id,))

    def _delete_user_row(self, cur, account_id, user_id):
        key_col = self._col("key")
        params = (account_id, user_id)
        cur.execute("SAVEPOINT cp_delete_user")
        try:
            cur.execute("DELETE FROM cp_users WHERE account_id = %s AND user_id = %s", params)
        except Exception as exc:
            if not self.sql_driver.is_foreign_key_violation(exc):
                raise
            cur.execute("ROLLBACK TO SAVEPOINT cp_delete_user")
            cur.execute(
                f"UPDATE cp_users SET status = 'deleted', {key_col} = 'revoked' "
                "WHERE account_id = %s AND user_id = %s",
                params,
            )
        cur.execute("RELEASE SAVEPOINT cp_delete_user")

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
