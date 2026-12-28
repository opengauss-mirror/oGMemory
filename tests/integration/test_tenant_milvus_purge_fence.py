import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest

from core.models import RequestContext, Role
from fs.sql_adapter.tenant_fence import AccountFenceBusyError
from index.outbox_worker import OutboxWorker
from providers.embedder.mock_embedder import MockEmbedder
from providers.unified_config import OgMemConfig
from providers.vector_index.milvus_index import MilvusVectorIndex
from server.memory_service import MemoryService
from tests.integration.test_milvus_vector_index import make_record
from tests.integration.test_sql_outbox_claim_ownership import publish
from tests.integration.test_tenant_isolation_opengauss import purge_database as purge_database

pytestmark = pytest.mark.integration


def test_claimed_projection_finishes_before_purge_receipt(monkeypatch, purge_database):
    pytest.importorskip("pymilvus")
    account, keep = "purge-race", "purge-keep"
    uri = os.environ.get("OGMEM_TEST_MILVUS_URI")
    if not uri:
        pytest.skip("OGMEM_TEST_MILVUS_URI is required")
    cfg = OgMemConfig(provider="mock", storage_backend="sql", sql_dialect="opengauss",
        sql_connection_string=purge_database["app"], sql_schema_connection_string=purge_database["owner"],
        sql_worker_connection_string=purge_database["worker"], deployment_mode="production",
        role_control_enabled=True, root_api_key="root-secret", vector_db_type="memory")
    service = MemoryService(cfg, defer_start=True)
    index = MilvusVectorIndex(uri, token=os.environ.get("MILVUS_TOKEN", ""), dimension=3,
                              collection_name="purge_fence_" + uuid4().hex)
    entered, resume, contended = Event(), Event(), Event()
    root = RequestContext(account, "root", "", "http", str(uuid4()), role=Role.ROOT)
    tenant = RequestContext(account, "reader", "main", "session", str(uuid4()))
    rpc = index._rpc

    def pause_upsert(method, **kwargs):
        if method == "upsert" and any(row.get("account_id")==account for row in kwargs["data"]):
            entered.set()
            assert resume.wait(30)
        return rpc(method, **kwargs)

    def register_purge(purge):
        deadline = monotonic() + 25
        while monotonic() < deadline:
            try:
                return purge.request(root, account)
            except AccountFenceBusyError:
                contended.set()
                sleep(0.05)
        raise TimeoutError("purge request did not acquire its account fence")

    try:
        service._vector_index = index
        service.get_key_manager().create_account(account, "reader")
        index.upsert([make_record("retained", account=keep)])
        app_store = service._get_outbox_store(None)
        worker_store = service._get_worker_outbox_store(None)
        purge = service.get_tenant_purge_service()
        assert purge.close()
        event, _ = publish(app_store, tenant, "entry", "Durable vector")
        monkeypatch.setattr(index, "_rpc", pause_upsert)
        worker = OutboxWorker(index, MockEmbedder(3))
        with ThreadPoolExecutor(2) as pool:
            projection = pool.submit(worker.run_once, worker_store, [account], pending_events=[(event.uri, event)])
            try:
                assert entered.wait(20)
                assert app_store.get_event(account, event.event_id).status == "PROCESSING"
                deletion = pool.submit(register_purge, purge)
                assert contended.wait(8)
            finally:
                resume.set()
            result = projection.result(timeout=30)
            job = deletion.result(timeout=30)
        assert result["succeeded"] == 1, result
        assert index.count({"account_id": account}) == 1
        assert purge.run_once(account)
        receipt = purge.status(root, account)
        assert receipt["job_id"] == job["job_id"]
        assert receipt["status"] == "completed", receipt
        assert index.count({"account_id": account}) == 0
        assert index._client.query(collection_name=index._collection_name, filter=f'account_id == "{account}"',
                                   output_fields=["id"], consistency_level="Strong") == []
        assert index.count({"account_id": keep}) == 1
    finally:
        index._client.drop_collection(collection_name=index._collection_name)
        service.shutdown(join_timeout=5)
