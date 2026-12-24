"""Durable tenant deletion with account fences and restartable cleanup stages."""

import json
import logging
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

import psycopg2
from psycopg2 import sql
from psycopg2.extras import Json

from core.models import Role
from core.tenant_scope import DBTenantScope, account_fence_key, tenant_scope
from core.tenant_selection import TenantSelection
from fs.sql_adapter.pool import PoolAdapterMixin, validate_runtime_role
from fs.sql_adapter.tenant_fence import AccountFenceBusyError, account_fence_scope
from memorybot.store import TABLES as MEMORYBOT_TABLES
from server.tenant_admin import TenantAdminService
from service.migration.resources import SQL_BUSINESS_TABLES

logger = logging.getLogger(__name__)
_STAGES = ("cancel_jobs", "external", "indexes", "memory", "sql", "cache", "audit")
_TENANT_SQL_TABLES = SQL_BUSINESS_TABLES | MEMORYBOT_TABLES | {
    "cp_users", "cp_agents", "graph_nodes", "graph_edges", "code_workspace_sync_accounts", "outbox_known_accounts",
    "scene_work_accounts", "scene_scopes", "scene_snapshot_history", "scene_jobs", "scene_write_notices",
    "scene_config_revisions", "knowledge_bases", "knowledge_base_members", "document_resource_bindings",
    "document_resource_pending_uploads", "model_usage_events", "billing_credit_events", "billing_trace_ids",
    "billing_trace_totals", "billing_internal_cost_events", "billing_usage_rollups", "billing_storage_snapshots",
    "billing_account_subscriptions", "billing_subscription_pricing_history", "billing_credit_ledger",
    "billing_known_accounts", "billing_storage_accounts",
}
_JOB_FIELDS = "job_id, account_id, status, phase, attempts, last_error, receipt, requested_by, trace_id"


class TenantPurgeService:
    def __init__(self, pool, key_manager, audit, *, cleanup_external, cleanup_indexes,
                 cleanup_cache, cleanup_memory=None):
        self._pool, self._keys, self._audit = pool, key_manager, audit
        self._callbacks = {"external": cleanup_external, "indexes": cleanup_indexes,
                           "cache": cleanup_cache, "memory": cleanup_memory}
        self._stop, self._wake = threading.Event(), threading.Event()
        self._thread = None
        self._local_cache_cleared = set()
        with self._transaction("__tenant_purge__") as runtime, runtime.cursor() as cur:
            cur.execute("SELECT current_user")
            worker_role, = cur.fetchone()
        with pool.schema_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (0x4F474D5055524745,))
            pool.sql_dialect.prepare_namespace(cur)
            cur.execute("""CREATE TABLE IF NOT EXISTS tenant_purge_jobs (
                account_id VARCHAR(128) PRIMARY KEY,
                job_id VARCHAR(36) NOT NULL UNIQUE,
                status VARCHAR(16) NOT NULL DEFAULT 'queued',
                phase INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                receipt TEXT NOT NULL DEFAULT '{}',
                requested_by VARCHAR(128) NOT NULL,
                trace_id VARCHAR(36) NOT NULL,
                next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
            condition = ("account_id = current_setting('app.account_id', true) OR "
                         "(current_user = " + sql.Literal(worker_role).as_string(conn) +
                         " AND current_setting('app.worker_mode', true) = 'tenant_purge_claim')")
            ddl = f"""ALTER TABLE tenant_purge_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_purge_jobs FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_purge_scope ON tenant_purge_jobs;
CREATE POLICY tenant_purge_scope ON tenant_purge_jobs USING ({condition}) WITH CHECK ({condition});"""
            cur.execute(pool.sql_dialect.prepare_schema(ddl))
            conn.commit()

    @staticmethod
    def _require_root(ctx, account_id):
        if Role(ctx.role) != Role.ROOT:
            raise PermissionError("ROOT required")
        TenantAdminService._validate_id(account_id, "account_id")

    @contextmanager
    def _transaction(self, account_id):
        scope = DBTenantScope(account_id, scope_mode="system_worker", worker_mode="tenant_purge")
        with tenant_scope(scope):
            conn = self._pool.get_connection()
            try:
                PoolAdapterMixin.bind_scope(conn, scope)
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                self._pool.return_connection(conn)

    @staticmethod
    def _job(row):
        if row is None:
            return None
        result = dict(zip((field.strip() for field in _JOB_FIELDS.split(",")), row))
        result["receipt"] = json.loads(result["receipt"])
        result["stage"] = _STAGES[result["phase"]] if result["phase"] < len(_STAGES) else "completed"
        return result

    def request(self, ctx, account_id):
        self._require_root(ctx, account_id)
        with self._transaction(account_id) as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_xact_lock(%s)", (account_fence_key(account_id),))
            if not cur.fetchone()[0]:
                raise AccountFenceBusyError("Tenant lifecycle operation in progress")
            cur.execute("SELECT status FROM cp_accounts WHERE account_id=%s FOR UPDATE", (account_id,))
            account = cur.fetchone()
            if account is None:
                raise FileNotFoundError("account not found")
            cur.execute(f"SELECT {_JOB_FIELDS} FROM tenant_purge_jobs WHERE account_id=%s", (account_id,))
            row = cur.fetchone()
            if row is None:
                cur.execute("INSERT INTO tenant_purge_jobs(account_id,job_id,requested_by,trace_id) VALUES (%s,%s,%s,%s)",
                            (account_id, str(uuid4()), ctx.user_id, ctx.trace_id))
            if account[0] != "deleted":
                cur.execute("UPDATE cp_accounts SET status='deleting', authz_rev=authz_rev+1 "
                            "WHERE account_id=%s AND status <> 'deleting'", (account_id,))
            cur.execute(f"SELECT {_JOB_FIELDS} FROM tenant_purge_jobs WHERE account_id=%s", (account_id,))
            result = self._job(cur.fetchone())
        self._wake.set()
        return result

    def status(self, ctx, account_id):
        self._require_root(ctx, account_id)
        with self._transaction(account_id) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT {_JOB_FIELDS} FROM tenant_purge_jobs WHERE account_id=%s", (account_id,))
            result = self._job(cur.fetchone())
            if result is None:
                raise FileNotFoundError("tenant purge job not found")
            return result

    @contextmanager
    def _claim_transaction(self):
        with self._transaction("__tenant_purge__") as conn, conn.cursor() as cur:
            cur.execute("SET LOCAL app.worker_mode = 'tenant_purge_claim'")
            yield cur

    def _next_account(self):
        predicate, params = TenantSelection.from_environment().predicate("account_id")
        with self._claim_transaction() as cur:
            cur.execute("SELECT account_id FROM tenant_purge_jobs WHERE status <> 'completed' "
                        "AND next_attempt_at <= NOW()" + predicate + " ORDER BY updated_at, account_id LIMIT 1", params)
            row = cur.fetchone()
            return row[0] if row else None

    def run_once(self, account_id=None):
        account_id = account_id or self._next_account()
        if (not account_id or not TenantSelection.from_environment().includes(account_id)
                or not self._pool.session_mutation_slots.acquire(blocking=False)):
            return False
        conn = None
        try:
            scope = DBTenantScope(account_id, scope_mode="system_worker", worker_mode="tenant_purge")
            with tenant_scope(scope):
                conn = psycopg2.connect(self._pool.connection_string, connect_timeout=5)
                if self._pool.enforce_db_isolation:
                    validate_runtime_role(conn, self._pool.dialect)
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_try_advisory_lock(%s)", (account_fence_key(account_id),))
                    locked = cur.fetchone()[0]
                conn.commit()
                if not locked:
                    return False
                PoolAdapterMixin.bind_scope(conn, scope)
                with conn.cursor() as cur:
                    cur.execute(f"SELECT {_JOB_FIELDS} FROM tenant_purge_jobs WHERE account_id=%s", (account_id,))
                    job = self._job(cur.fetchone())
                conn.commit()
                if job is None or job["status"] == "completed":
                    return False
                with account_fence_scope(conn, account_id):
                    self._run_stages(conn, scope, job)
                return True
        finally:
            if conn is not None:
                conn.close()
            self._pool.session_mutation_slots.release()

    def _run_stages(self, conn, scope, job):
        account = scope.account_id
        try:
            while job["phase"] < len(_STAGES):
                phase = _STAGES[job["phase"]]
                PoolAdapterMixin.bind_scope(conn, scope)
                with conn.cursor() as cur:
                    cur.execute("UPDATE tenant_purge_jobs SET status='running', attempts=attempts+1, "
                                "last_error='', updated_at=NOW() WHERE account_id=%s", (account,))
                conn.commit()
                if phase == "cancel_jobs":
                    result = self._cancel_jobs(account)
                elif phase == "sql":
                    result = self._cleanup_sql(account)
                elif phase == "audit":
                    result = self._complete(conn, scope, job)
                else:
                    callback = self._callbacks[phase]
                    result = callback(account) if callback is not None else {}
                    if phase == "cache":
                        self._local_cache_cleared.add(account)
                job["receipt"][phase] = {"completed_at": datetime.now(UTC).isoformat(), "result": result or {}}
                job["phase"] += 1
                PoolAdapterMixin.bind_scope(conn, scope)
                with conn.cursor() as cur:
                    cur.execute("UPDATE tenant_purge_jobs SET phase=%s, receipt=%s, updated_at=NOW(), "
                                "status=%s WHERE account_id=%s",
                                (job["phase"], json.dumps(job["receipt"], ensure_ascii=False),
                                 "completed" if job["phase"] == len(_STAGES) else "running", account))
                conn.commit()
        except Exception as exc:
            conn.rollback()
            PoolAdapterMixin.bind_scope(conn, scope)
            with conn.cursor() as cur:
                cur.execute("UPDATE tenant_purge_jobs SET status='failed', last_error=%s, updated_at=NOW(), "
                            "next_attempt_at=NOW() + INTERVAL '60 seconds' WHERE account_id=%s",
                            (f"{type(exc).__name__}: {exc}"[:1000], account))
            conn.commit()
            logger.exception("tenant purge stage failed account=%s phase=%s", account, job["phase"])

    def _tables(self, cur):
        cur.execute("SELECT c.table_name FROM information_schema.columns c "
                    "JOIN information_schema.tables t ON t.table_schema=c.table_schema AND t.table_name=c.table_name "
                    "WHERE c.table_schema=current_schema() AND c.column_name='account_id' "
                    "AND t.table_type='BASE TABLE' AND c.table_name=ANY(%s)", (sorted(_TENANT_SQL_TABLES),))
        return {row[0] for row in cur.fetchall()}

    def _cancel_jobs(self, account):
        result = {}
        with self._transaction(account) as conn, conn.cursor() as cur:
            tables = self._tables(cur)
            for table in ("outbox_events", "space_jobs", "scene_jobs", "edge_projection_jobs"):
                if table in tables:
                    cur.execute(sql.SQL("DELETE FROM {} WHERE account_id=%s").format(sql.Identifier(table)), (account,))
                    result[table] = cur.rowcount
        return result

    def _cleanup_sql(self, account):
        result = {}
        with self._transaction(account) as conn, conn.cursor() as cur:
            tables = self._tables(cur)
            cur.execute("SELECT child.relname, parent.relname FROM pg_catalog.pg_constraint c "
                        "JOIN pg_catalog.pg_class child ON child.oid=c.conrelid "
                        "JOIN pg_catalog.pg_namespace n ON n.oid=child.relnamespace "
                        "JOIN pg_catalog.pg_class parent ON parent.oid=c.confrelid "
                        "JOIN pg_catalog.pg_namespace pn ON pn.oid=parent.relnamespace "
                        "WHERE c.contype='f' AND n.nspname=current_schema() AND pn.nspname=current_schema()")
            children = {table: set() for table in tables}
            for child, parent in cur.fetchall():
                if child in tables and parent in tables and child != parent:
                    children[parent].add(child)
            ordered, active = [], set()

            def visit(table):
                if table in ordered:
                    return
                if table in active:
                    raise RuntimeError("tenant cleanup has cyclic table dependencies")
                active.add(table)
                for child in sorted(children[table]):
                    visit(child)
                active.remove(table)
                ordered.append(table)

            for table in sorted(tables):
                visit(table)
            for table in ordered:
                cur.execute(sql.SQL("DELETE FROM {} WHERE account_id=%s").format(sql.Identifier(table)), (account,))
                result[table] = cur.rowcount
            if "outbox_events" in tables:
                cur.execute("DELETE FROM outbox_events WHERE account_id=%s", (account,))
                result["outbox_events"] += cur.rowcount
            for table in ordered:
                cur.execute(sql.SQL("SELECT EXISTS(SELECT 1 FROM {} WHERE account_id=%s)").format(sql.Identifier(table)),
                            (account,))
                if cur.fetchone()[0]:
                    raise RuntimeError(f"tenant cleanup still has rows in {table}")
        return result

    def _complete(self, conn, scope, job):
        PoolAdapterMixin.bind_scope(conn, scope)
        with conn.cursor() as cur:
            self._pool.sql_dialect.insert_audit_log(cur, (
                job["job_id"], scope.account_id, job["requested_by"], f"account:{scope.account_id}",
                "account_deleted", datetime.now(UTC).isoformat(), "success", job["trace_id"], Json(job["receipt"]),
            ))
            cur.execute("UPDATE cp_accounts SET status='deleted', authz_rev=authz_rev+1 "
                        "WHERE account_id=%s AND status <> 'deleted'", (scope.account_id,))
        return {"account_status": "deleted"}

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="tenant-purge", daemon=True)
        self._thread.start()

    def _reconcile_local_caches(self):
        with self._claim_transaction() as cur:
            cur.execute("SELECT account_id FROM tenant_purge_jobs WHERE status='completed'")
            completed = {account for (account,) in cur.fetchall()}
        for account in completed - self._local_cache_cleared:
            self._callbacks["cache"](account)
            self._local_cache_cleared.add(account)

    def _loop(self):
        while not self._stop.is_set():
            try:
                processed = self.run_once()
            except Exception:
                logger.exception("tenant purge worker failed")
                processed = False
            try:
                self._reconcile_local_caches()
            except Exception:
                logger.exception("tenant purge cache invalidation failed")
            self._wake.wait(1 if processed else 5)
            self._wake.clear()

    def close(self, timeout=5):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout)
            return not self._thread.is_alive()
        return True
