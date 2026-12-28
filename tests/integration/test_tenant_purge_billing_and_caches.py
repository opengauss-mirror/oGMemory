from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock
from uuid import uuid4

import psycopg2
import pytest

from billing.collector import MeteringCollector
from billing.models import AccountSubscription, CreditLedgerEntry, CreditUsageEvent, MeterKey
from billing.sql_store import SQLBillingStore
from core.models import RequestContext, Role
from fs.sql_adapter.tenant_fence import AccountFenceBusyError
from providers.embedder.openai_embedder import CachedOpenAIEmbedder
from providers.llm.openai_llm import CachedOpenAILLM
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService
from tests.integration.test_tenant_isolation_opengauss import purge_database as purge_database

pytestmark = pytest.mark.integration


@pytest.fixture
def deployed(purge_database):
    config = OgMemConfig(provider="mock", storage_backend="sql", sql_dialect="opengauss",
        sql_connection_string=purge_database["app"], sql_schema_connection_string=purge_database["owner"],
        sql_worker_connection_string=purge_database["worker"], deployment_mode="production",
        role_control_enabled=True, root_api_key="root-secret", vector_db_type="memory")
    service = MemoryService(config, defer_start=True)
    try:
        for account in ("purge-me", "keep-me"):
            service.get_key_manager().create_account(account, "alice")
        purge = service.get_tenant_purge_service()
        assert purge.close()
        root = RequestContext("purge-me", "root", "", "http", str(uuid4()), role=Role.ROOT)
        yield config, service, purge, root, purge_database["admin"]
    finally:
        service.shutdown(join_timeout=5)


def test_completed_purge_flushes_other_account_from_same_batch_and_wal(deployed, tmp_path):
    _, service, purge, root, admin = deployed
    billing = SQLBillingStore(pool=service._get_shared_sql_pool(), ensure_tables=False)
    collector = MeteringCollector(store=billing, calculator=Mock(), wal_fallback_dir=tmp_path, start_worker=False)

    def event(account, name):
        return CreditUsageEvent(account_id=account, stage="write", meter_key=MeterKey.OP_MEMORY_WRITE,
                                input_units=1, milli_credits=1, idempotency_key=name)

    old = event("purge-me", "original")
    assert billing.write_credit_events([old]) == 1
    for account in ("purge-me", "keep-me"):
        sub = billing.upsert_subscription(AccountSubscription(account_id=account, plan_id="free"))
        assert sub.account_id == account
        entry, balance = billing.append_ledger_entry(CreditLedgerEntry(
            account_id=account, idempotency_key="wallet-funding", entry_type="grant", delta_milli_credits=100,
        ))
        assert entry.account_id == account and balance.milli_credit_balance == 100
    assert collector._spill_to_wal([old, event("keep-me", "wal")], [])
    job = purge.request(root, root.account_id)
    assert purge.run_once(root.account_id)
    assert purge.status(root, root.account_id)["status"] == "completed"
    assert billing.write_credit_events([old, event("keep-me", "batch")]) == 1
    assert collector.replay_wal() == 1
    assert purge.status(root, root.account_id)["job_id"] == job["job_id"]
    with closing(psycopg2.connect(admin)) as conn, conn.cursor() as cur:
        cur.execute("SELECT account_id, idempotency_key FROM billing_credit_events ORDER BY idempotency_key")
        assert cur.fetchall() == [("keep-me", "batch"), ("keep-me", "wal")]
        cur.execute("SELECT account_id, idempotency_key FROM billing_credit_ledger")
        assert cur.fetchall() == [("keep-me", "wallet-funding")]


def test_completed_purge_reconciles_another_workers_session_and_model_caches(deployed):
    config, first, purge, root, _ = deployed
    other = MemoryService(config, defer_start=True)
    try:
        for memory in (first, other):
            for account in ("purge-me", "keep-me"):
                ctx = RequestContext(account, "alice", "main", "session", str(uuid4()))
                memory.get_session_manager(ctx).get_or_create("session", ctx).add("user", "local buffer")
        llm = CachedOpenAILLM.__new__(CachedOpenAILLM)
        llm._cache = {("purge-me", "model"): {"text": "gone"}, ("keep-me", "model"): {"text": "stays"}}
        embedder = CachedOpenAIEmbedder.__new__(CachedOpenAIEmbedder)
        embedder._cache = {("purge-me", "model"): [0.5], ("keep-me", "model"): [0.1]}
        other._llm, other._embedder = llm, embedder
        peer = other.get_tenant_purge_service()
        peer._next_account = lambda: None
        purge.request(root, root.account_id)
        assert purge.run_once(root.account_id)
        deadline = monotonic() + 15
        while root.account_id in other._tenant_session_managers and monotonic() < deadline:
            sleep(0.1)
        assert set(first._tenant_session_managers) == {"keep-me"}
        assert set(other._tenant_session_managers) == {"keep-me"}
        assert set(llm._cache) == {("keep-me", "model")}
        assert set(embedder._cache) == {("keep-me", "model")}
    finally:
        other._llm = other._embedder = None
        other.shutdown(join_timeout=5)


def test_reconciliation_before_purge_leaves_no_tenant_rollups(deployed, monkeypatch):
    _, service, purge, root, admin = deployed
    billing = SQLBillingStore(pool=service._get_shared_sql_pool(), ensure_tables=False)
    events = [CreditUsageEvent(account_id=account, stage="write", meter_key=MeterKey.OP_MEMORY_WRITE,
                               input_units=1, milli_credits=1, idempotency_key=account)
              for account in ("purge-me", "keep-me")]
    assert billing.write_credit_events(events) == 2
    entered, resume, contended = Event(), Event(), Event()
    flush = billing._flush_rollup_deltas

    def pause_flush(cur, deltas):
        entered.set()
        assert resume.wait(15)
        return flush(cur, deltas)

    def request():
        deadline = monotonic() + 15
        while monotonic() < deadline:
            try:
                return purge.request(root, root.account_id)
            except AccountFenceBusyError:
                contended.set()
                sleep(0.05)
        raise TimeoutError("purge request did not acquire its account fence")

    monkeypatch.setattr(billing, "_flush_rollup_deltas", pause_flush)
    with ThreadPoolExecutor(2) as pool:
        reconcile = pool.submit(billing.reconcile_rollups, account_id=root.account_id)
        try:
            assert entered.wait(8)
            deletion = pool.submit(request)
            assert contended.wait(8)
        finally:
            resume.set()
        assert reconcile.result(timeout=20)["events_replayed"] == 1
        assert deletion.result(timeout=20)["status"] == "queued"

    assert purge.run_once(root.account_id)
    assert purge.status(root, root.account_id)["status"] == "completed"
    assert billing.reconcile_rollups(account_id="keep-me") == {
        "ok": True, "accounts_reconciled": 1, "events_replayed": 1,
    }
    with closing(psycopg2.connect(admin)) as conn, conn.cursor() as cur:
        cur.execute("SELECT account_id, granularity FROM billing_usage_rollups ORDER BY granularity")
        assert cur.fetchall() == [("keep-me", "day"), ("keep-me", "hour")]
