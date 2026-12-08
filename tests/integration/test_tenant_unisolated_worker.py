import os
from contextlib import closing

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from core.models import RequestContext
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService


pytestmark = pytest.mark.skipif(
    not all(os.environ.get(name) for name in
            ("TEST_TENANT_OWNER_DSN", "TEST_TENANT_APP_DSN", "TEST_TENANT_WORKER_DSN")),
    reason="isolated openGauss DSNs are required",
)


@pytest.mark.parametrize("separate_owner", [True, False])
def test_explicitly_unisolated_worker_starts_on_application_schema(separate_owner):
    schema = "worker_with_owner" if separate_owner else "worker_without_owner"
    owner_dsn = os.environ["TEST_TENANT_OWNER_DSN"]
    with closing(psycopg2.connect(owner_dsn)) as conn, conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        if not separate_owner:
            app_role = psycopg2.extensions.parse_dsn(os.environ["TEST_TENANT_APP_DSN"])["user"]
            worker_role = psycopg2.extensions.parse_dsn(os.environ["TEST_TENANT_WORKER_DSN"])["user"]
            cur.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA {} TO {}").format(
                sql.Identifier(schema), sql.Identifier(app_role)))
            cur.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                sql.Identifier(schema), sql.Identifier(worker_role)))
    dsns = {role: make_dsn(os.environ[f"TEST_TENANT_{role.upper()}_DSN"], options=f"-c search_path={schema},public")
            for role in ("app", "owner", "worker")}
    config = OgMemConfig(
        provider="mock", vector_db_type="memory", deployment_mode="production",
        role_control_enabled=True, root_api_key="root-test-test",
        storage_backend="sql", sql_dialect="opengauss", tenancy_enforce_db_isolation=False,
        sql_connection_string=dsns["app"],
        sql_schema_connection_string=dsns["owner"] if separate_owner else None,
        sql_worker_connection_string=dsns["worker"],
    )
    service = MemoryService(config, defer_start=True)
    try:
        app_store = service._get_outbox_store(None)
        if not separate_owner:
            with closing(psycopg2.connect(dsns["app"])) as conn, conn, conn.cursor() as cur:
                cur.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON outbox_events TO {}").format(
                    sql.Identifier(worker_role)))
                cur.execute(sql.SQL("GRANT SELECT ON cp_accounts TO {}").format(sql.Identifier(worker_role)))
        worker_store = service._get_worker_outbox_store(None)
        for pool in (service._get_shared_sql_pool(), service._get_worker_sql_pool()):
            conn = pool.get_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT current_schema()")
                    assert cur.fetchone() == (schema,)
            finally:
                conn.rollback()
                pool.return_connection(conn)
        account, user = "worker-account", "alice"
        ctx = RequestContext(account, user, "main", "session", "worker-probe")
        event = app_store.build_delete_event(f"ctx://{account}/users/{user}/memories/example")
        app_store.register_once(event, ctx)
        [(uri, claimed)] = worker_store.claim_batch("probe", event_ids=[event.event_id])
        assert claimed.event_id == event.event_id
        worker_store.mark_done(claimed, uri)
        assert app_store.get_event(account, event.event_id).status == "DONE"
    finally:
        service.shutdown(join_timeout=5)
        with closing(psycopg2.connect(owner_dsn)) as conn, conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
