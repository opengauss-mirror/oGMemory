import os
from contextlib import closing
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from providers.unified_config import OgMemConfig
from server import app as app_module
from server.memory_service import MemoryService
from service.migration.maintenance import MaintenanceStore
from service.migration.service_admission import ServiceAdmission

pytestmark = pytest.mark.skipif(
    not os.environ.get("TEST_TENANT_ADMIN_DSN"),
    reason="isolated openGauss DSNs are required",
)


def test_suspend_admission_survives_import_start_before_status_write(tmp_path, monkeypatch):
    gate = MaintenanceStore(tmp_path / "migration.db", "suspend-test")
    gate.register_participant("worker")
    admission = ServiceAdmission(gate, "worker")
    admin_dsn = os.environ["TEST_TENANT_ADMIN_DSN"]
    schema = "suspend_concurrency_" + uuid4().hex[:10]
    with closing(psycopg2.connect(admin_dsn)) as conn, conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    config = OgMemConfig(
        provider="mock", vector_db_type="memory", storage_backend="sql",
        sql_dialect="opengauss", sql_connection_string=make_dsn(admin_dsn, options=f"-c search_path={schema},public"),
        role_control_enabled=True, root_api_key="test-root",
    )
    service = MemoryService(config, admission=admission, defer_start=True)
    monkeypatch.setattr(app_module, "_service", service)
    keys = service.get_key_manager()
    account = "pause-concurrency"
    keys.create_account(account, "admin")
    store = service.get_control_plane_store()
    original = store.set_account_status
    observations = []

    def start_import(account_id, status, audit=None):
        gate.enter("import", mode="import")
        observations.append(gate.drain_diagnostics("import")["pending_writes"])
        return original(account_id, status, audit=audit)

    monkeypatch.setattr(store, "set_account_status", start_import)
    try:
        response = app_module.app.test_client().post(
            f"/api/v1/admin/accounts/{account}/suspend", headers={"X-API-Key": "test-root"},
        )
        assert response.status_code == 200, response.json
        response.close()
        assert keys.get_account(account)["status"] == "suspended"
        assert [event["action"] for event in service.get_audit_service().list_logs(account)] == [
            "account_created",
            "account_suspended",
        ]
        assert observations == [1]
        assert gate.drain_diagnostics("import")["pending_writes"] == 0
    finally:
        service.shutdown(join_timeout=5)
        with closing(psycopg2.connect(admin_dsn)) as conn, conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
