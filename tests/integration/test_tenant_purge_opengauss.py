"""Consolidated openGauss three-role suspend, durable purge, and separate-lexical backfill regressions."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from core.models import ContextNode, RequestContext, Role
from core.tenant_scope import DBTenantScope, tenant_scope
from fs.sql_adapter.node_scanner import SQLCanonicalNodeScanner
from fs.sql_adapter.sql_context_fs import SQLContextFS
from fs.sql_adapter.tenant_fence import AccountFenceBusyError, InactiveAccountError
from index.index_record_builder import build_index_records
from providers.lexical_backfill import LexicalBackfill
from providers.lexical_index.factory import create_lexical_index
from providers.unified_config import OgMemConfig
from server.audit import AuditService
from server.tenant_purge import TenantPurgeService
from tests.integration import test_tenant_isolation_opengauss as iso

pytestmark = pytest.mark.integration
isolated_database = iso.isolated_database


def test_suspend_and_durable_purge_leave_zero_sql_residue():
    app_pool = iso.make_pool("ogmem_app")
    worker_pool = iso.make_pool("ogmem_worker")
    try:
        cp, keys = iso.make_control(app_pool)
        audit = AuditService(store=cp)
        fs = SQLContextFS(pool=app_pool)
        account = "purge-" + uuid4().hex
        keys.create_account(account, "alice")
        user_ctx = RequestContext(account, "alice", "", "s1", "t1")
        root_ctx = RequestContext("root", "root", "", "sr", "tr", role=Role.ROOT)
        with tenant_scope(DBTenantScope.from_context(user_ctx)):
            fs.write_node(
                ContextNode(
                    uri=f"ctx://{account}/users/alice/memories/events/m1",
                    context_type="MEMORY",
                    category="events",
                    level=2,
                    owner_space="user:alice",
                    abstract="note",
                    overview="",
                    content="private-body",
                    metadata={},
                ),
                user_ctx,
            )
        purge = TenantPurgeService(
            worker_pool, keys, audit,
            cleanup_external=lambda _a: {},
            cleanup_indexes=lambda _a: {},
            cleanup_cache=lambda _a: {},
        )
        req = purge.request(root_ctx, account)
        assert req["status"] == "queued"
        with pytest.raises(InactiveAccountError), tenant_scope(DBTenantScope.from_context(user_ctx)):
            fs.read_node(f"ctx://{account}/users/alice/memories/events/m1", user_ctx)
        assert purge.run_once(account) is True
        done = purge.status(root_ctx, account)
        assert done["status"] == "completed"
        assert done["receipt"]["audit"]["result"]["account_status"] == "deleted"
        rows = iso.exec_sql(iso.SCOPED["pr494_admin"], "SELECT count(*) FROM context_nodes WHERE account_id=%s", (account,))
        assert rows[0][0] == 0
    finally:
        worker_pool.close_all()
        app_pool.close_all()


def test_separate_lexical_db_backfill_cannot_resurrect_purged_account():
    """P1 regression: both main-DB account_fence and separate-lexical purge watermark block resurrection."""
    lex_owner_base = os.environ.get("TEST_TENANT_LEX_OWNER_DSN")
    lex_app_base = os.environ.get("TEST_TENANT_LEX_APP_DSN")
    if not (lex_owner_base and lex_app_base):
        pytest.skip("TEST_TENANT_LEX_OWNER_DSN and TEST_TENANT_LEX_APP_DSN select separate lexical DB")

    suffix = uuid4().hex[:12]
    lex_ns = f"lex_p1_{suffix}"
    iso.exec_sql(
        lex_owner_base,
        sql.SQL("CREATE SCHEMA {namespace}; GRANT USAGE ON SCHEMA {namespace} TO {app}, {worker}").format(
            namespace=sql.Identifier(lex_ns),
            app=sql.Identifier(iso.ROLES["ogmem_app"]),
            worker=sql.Identifier(iso.ROLES["ogmem_worker"]),
        ),
    )
    lex_owner = make_dsn(lex_owner_base, options=f"-c search_path={lex_ns}")
    lex_app = make_dsn(lex_app_base, options=f"-c search_path={lex_ns}")
    app_pool = iso.make_pool("ogmem_app")
    worker_pool = iso.make_pool("ogmem_worker")
    lexical = None
    try:
        cp, keys = iso.make_control(app_pool)
        audit = AuditService(store=cp)
        fs = SQLContextFS(pool=app_pool)
        cfg = OgMemConfig(
            storage_backend="sql",
            sql_dialect="opengauss",
            sql_connection_string=iso.SCOPED["ogmem_app"],
            sql_schema_connection_string=iso.SCOPED["ogmem_owner"],
            sql_worker_connection_string=iso.SCOPED["ogmem_worker"],
            deployment_mode="production",
            tenancy_enforce_db_isolation=True,
            role_control_enabled=True,
            root_api_key="test-root",
            retrieval_lexical_provider="opengauss_native",
            retrieval_lexical_options={
                "connection_string": lex_app,
                "schema_connection_string": lex_owner,
                "table_name": f"lex_{suffix}",
            },
        )
        lexical = create_lexical_index(cfg)
        purge = TenantPurgeService(
            worker_pool, keys, audit,
            cleanup_external=lambda _a: {},
            cleanup_indexes=lambda a: {"lexical": lexical.delete_account_data(a)},
            cleanup_cache=lambda _a: {},
        )
        root_ctx = RequestContext("root", "root", "", "sr", "tr", role=Role.ROOT)

        acct_a = f"p1-fence-{suffix}"
        keys.create_account(acct_a, "alice")
        ctx_a = RequestContext(acct_a, "alice", "", "s1", "t1")
        node_a = ContextNode(
            uri=f"ctx://{acct_a}/users/alice/memories/events/secret",
            context_type="MEMORY", category="events", level=2, owner_space="user:alice",
            abstract="payroll", overview="", content="secret-payroll-fence", metadata={},
        )
        with tenant_scope(DBTenantScope.from_context(ctx_a)):
            fs.write_node(node_a, ctx_a)

        paused, resume = threading.Event(), threading.Event()

        def pausing_builder(node):
            recs = build_index_records(node)
            paused.set()
            assert resume.wait(timeout=15)
            return recs

        backfill = LexicalBackfill(SQLCanonicalNodeScanner(app_pool), lexical, record_builder=pausing_builder)
        with ThreadPoolExecutor(max_workers=1) as executor:
            rebuilding = executor.submit(backfill._run_once, (acct_a, "user:alice"))
            try:
                assert paused.wait(timeout=10)
                with pytest.raises(AccountFenceBusyError):
                    purge.request(root_ctx, acct_a)
            finally:
                resume.set()
            assert rebuilding.result(timeout=15) is True
        with tenant_scope(DBTenantScope(acct_a, "system_worker")):
            hits = lexical.search("payroll", 5, {"account_id": acct_a})
            assert node_a.uri in {hit.metadata["uri"] for hit in hits}
        assert purge.request(root_ctx, acct_a)["status"] == "queued"
        assert purge.run_once(acct_a) is True
        with tenant_scope(DBTenantScope(acct_a, "system_worker")):
            assert lexical.search("payroll", 5, {"account_id": acct_a}) == []

        acct_b = f"p1-watermark-{suffix}"
        keys.create_account(acct_b, "alice")
        stale_rb = lexical.begin_rebuild()
        cached_records = [
            rec for rec in build_index_records(ContextNode(
                uri=f"ctx://{acct_b}/users/alice/memories/events/secret",
                context_type="MEMORY", category="events", level=2, owner_space="user:alice",
                abstract="payroll", overview="", content="secret-payroll-watermark", metadata={},
            ))
            if rec.level in (0, 1, 2)
        ]
        from core.lexical import lexical_record_from_index_record

        purge.request(root_ctx, acct_b)
        assert purge.run_once(acct_b) is True
        with tenant_scope(DBTenantScope(acct_b, "system_worker")):
            assert lexical.replace_scopes(
                rebuild_id=stale_rb,
                account_id=acct_b,
                owner_spaces=("user:alice",),
                records=[lexical_record_from_index_record(r) for r in cached_records],
            ) is False
            assert lexical.search("payroll", 5, {"account_id": acct_b}) == []
    finally:
        if lexical is not None:
            lexical.close()
        worker_pool.close_all()
        app_pool.close_all()
        iso.exec_sql(lex_owner_base, f"DROP SCHEMA IF EXISTS {lex_ns} CASCADE")
