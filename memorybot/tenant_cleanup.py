"""Restartable shared-file cleanup within the tenant purge external stage."""

from core.tenant_scope import DBTenantScope
from fs.sql_adapter.pool import PoolAdapterMixin, pooled_sql_transaction
from memorybot.config import BotConfig
from memorybot.files import AGFSFileStore
from memorybot.models import UPLOAD_OPERATION
from memorybot.store import GC_OPERATION


def _has_file_records(pool, account_id):
    scope = DBTenantScope(account_id, scope_mode="system_worker", worker_mode="tenant_purge")
    with pooled_sql_transaction(pool.get_connection, pool.return_connection,
                                pool.discard_connection, write=False) as conn, conn.cursor() as cur:
        PoolAdapterMixin.bind_scope(conn, scope)
        cur.execute("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname=current_schema() "
                    "AND tablename IN ('bot_file', 'bot_request', 'bot_step')")
        tables = {name for (name,) in cur.fetchall()}
        checks = (
            ("bot_file", "SELECT 1 FROM bot_file WHERE account_id=%s LIMIT 1", (account_id,)),
            ("bot_request", "SELECT 1 FROM bot_request WHERE account_id=%s AND operation IN (%s,%s) LIMIT 1",
             (account_id, UPLOAD_OPERATION, GC_OPERATION)),
            ("bot_step", "SELECT 1 FROM bot_step WHERE account_id=%s AND kind='file_publish' LIMIT 1",
             (account_id,)),
        )
        for table, query, params in checks:
            if table in tables:
                cur.execute(query, params)
                if cur.fetchone():
                    return True
    return False


def purge_account_files(account_id, *, config, pool):
    configured = (config.files_base_url, config.files_mount_prefix) != (
        BotConfig.files_base_url, BotConfig.files_mount_prefix,
    )
    if not (config.enabled or configured or _has_file_records(pool, account_id)):
        return {"files": 0}
    files = AGFSFileStore(config.files_base_url, config.files_mount_prefix,
                          timeout=config.http_timeout_seconds)
    return files.delete_account_objects(account_id)
