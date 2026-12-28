"""Ordinary SQL roles publish and fairly drain tenant-owned events."""

import os
from collections import Counter
from uuid import uuid4

import pytest
from psycopg2.extensions import parse_dsn

from commit.sql_outbox_store import SQLOutboxStore
from core.models import OutboxEvent
from core.tenant_scope import DBTenantScope, tenant_scope
from fs.sql_adapter.pool import SharedConnectionPool

pytestmark = pytest.mark.integration


def test_tenant_queue_publication_and_fair_worker_batches():
    app_dsn = os.environ.get("TEST_TENANT_APP_DSN")
    owner_dsn = os.environ.get("TEST_TENANT_OWNER_DSN")
    worker_dsn = os.environ.get("TEST_TENANT_WORKER_DSN")
    if not all((app_dsn, owner_dsn, worker_dsn)):
        pytest.skip("Three isolated SQL role DSNs select this integration scenario")
    dialect = os.environ.get("TEST_TENANT_SQL_DIALECT", "opengauss")
    options = dict(pool_size=2, dialect=dialect, schema_connection_string=owner_dsn,
                   enforce_db_isolation=True,
                   schema_grant_roles=tuple(parse_dsn(dsn)["user"] for dsn in (app_dsn, worker_dsn)))
    app_pool = SharedConnectionPool(app_dsn, **options)
    worker_pool = SharedConnectionPool(worker_dsn, **options)
    publisher = SQLOutboxStore(pool=app_pool, per_tenant_cap=2)
    worker = SQLOutboxStore(pool=worker_pool, per_tenant_cap=2)
    accounts = ["queue-" + uuid4().hex for _ in range(2)]
    try:
        for account in accounts:
            with tenant_scope(DBTenantScope(account, owner_spaces=("user:alice",), user_id="alice")):
                for number in range(4):
                    event = OutboxEvent(str(uuid4()), "UPSERT_CONTEXT",
                                        f"ctx://{account}/users/alice/memories/entities/item-{number}", {}, "PENDING")
                    publisher._insert_event(event, account)
                assert len(publisher.list_recent(account)) == 4
        if worker.supports_batch_claim:
            ready = worker.claim_batch("tenant-qa", limit=16)
            assert Counter(uri.split("/")[2] for uri, _ in ready) == dict.fromkeys(accounts, 2)
        else:
            ready = [item for account in accounts for item in worker.list_pending_for_worker(
                account, max_seq=None, exclude_event_types=[])]
            assert Counter(uri.split("/")[2] for uri, _ in ready) == dict.fromkeys(accounts, 2)
        print({"request": "drain 4 queued events per account with cap 2",
               "batch_claim": worker.supports_batch_claim,
               "selected": dict(Counter(uri.split("/")[2] for uri, _ in ready))})
        for uri, event in ready:
            worker.mark_done(event, uri)
        for account in accounts:
            assert worker.count_unfinished(account)["pending"] == 2
    finally:
        for account in accounts:
            conn = worker_pool.get_connection()
            try:
                worker.bind_scope(conn, DBTenantScope(account, scope_mode="system_worker"))
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM outbox_events WHERE account_id=%s", (account,))
                conn.commit()
            finally:
                worker_pool.return_connection(conn)
        app_pool.close_all()
        worker_pool.close_all()
