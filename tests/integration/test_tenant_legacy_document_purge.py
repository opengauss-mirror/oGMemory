import json
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

import psycopg2
import pytest

from core.models import RequestContext, Role
from providers.unified_config import ExternalKnowledgeBaseConfig, KnowledgeBaseConfig, OgMemConfig
from server.memory_service import MemoryService
from tests.integration.test_tenant_isolation_opengauss import purge_database as purge_database

pytestmark = pytest.mark.integration


@contextmanager
def document_service(objects):
    class Handler(BaseHTTPRequestHandler):
        def do_DELETE(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            objects.difference_update(request["ids"])
            response = json.dumps({"code": 0, "data": {"deleted": len(request["ids"])}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(5)


def test_legacy_document_purge_resumes_with_external_config(purge_database):
    account, namespace = "legacy-purge", "legacy-dataset"
    with closing(psycopg2.connect(purge_database["owner"])) as conn, conn, conn.cursor() as cur:
        cur.execute("""CREATE TABLE document_resource_bindings (
            account_id VARCHAR(128) NOT NULL, resource_id VARCHAR(36) NOT NULL,
            filename VARCHAR(255) NOT NULL, media_type VARCHAR(255) NOT NULL,
            dataset_id VARCHAR(128) NOT NULL, document_id VARCHAR(128) NOT NULL,
            retired_document_id VARCHAR(128), deleted BOOLEAN NOT NULL DEFAULT FALSE,
            PRIMARY KEY (account_id, resource_id))""")
        cur.execute("INSERT INTO document_resource_bindings "
                    "(account_id,resource_id,filename,media_type,dataset_id,document_id) VALUES (%s,%s,%s,%s,%s,%s)",
                    (account,str(uuid4()),"a.txt","text/plain",namespace,"legacy-doc"))
    cfg = OgMemConfig(provider="mock", storage_backend="sql", sql_dialect="opengauss",
            sql_connection_string=purge_database["app"], sql_schema_connection_string=purge_database["owner"],
            sql_worker_connection_string=purge_database["worker"], deployment_mode="production",
            role_control_enabled=True, root_api_key="root-secret", vector_db_type="memory")
    objects = {"legacy-doc"}
    service = MemoryService(cfg, defer_start=True)
    try:
        service.get_key_manager().create_account(account, "alice")
        purge = service.get_tenant_purge_service()
        assert purge.close()
        ctx = RequestContext(account, "root", "", "http", str(uuid4()), role=Role.ROOT)
        job = purge.request(ctx, account)
        assert purge.run_once(account)
        with document_service(objects) as url:
            cfg.knowledge_base = KnowledgeBaseConfig(mode="external",
                external=ExternalKnowledgeBaseConfig("ragflow", url, "fixture", {account:namespace}))
            assert purge.run_once(account)
        outcome = purge.status(ctx, account)
        assert outcome["status"] == "completed", outcome
        assert outcome["job_id"] == job["job_id"]
        assert outcome["receipt"]["external"]["result"]["documents"] == 1
        assert objects == set()
    finally:
        service.shutdown(join_timeout=5)
