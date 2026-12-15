"""Tenant lifecycle HTTP routes forward an authenticated ROOT context."""

from unittest.mock import Mock

from core.models import RequestContext, Role
from providers.unified_config import OgMemConfig
from server.auth import ResolvedIdentity


def test_tenant_suspend_and_purge_routes(monkeypatch):
    import server.app as module

    ctx = RequestContext("control", "root", "", "http", "tenant-http", role=Role.ROOT)
    service = Mock()
    service._cfg = OgMemConfig(provider="mock", vector_db_type="memory")
    service._admission = None
    service._code_retrieval_service = None
    service.get_auth_service().role_control_active.return_value = True
    service.get_auth_service().resolve_control_plane_identity.return_value = ResolvedIdentity(
        role=Role.ROOT, account_id="control", user_id="root",
    )
    service.build_context.return_value = ctx
    service.get_tenant_admin_service().suspend_account.return_value = {
        "account_id": "team-a", "status": "suspended", "authz_rev": 2,
    }
    purge = service.get_tenant_purge_service.return_value
    purge.request.return_value = {"account_id": "team-a", "status": "queued", "job_id": "job-a"}
    purge.status.return_value = {"account_id": "team-a", "status": "completed", "job_id": "job-a"}
    monkeypatch.setattr(module, "_service", service)
    client = module.app.test_client()
    headers = {"X-API-Key": "root-key"}
    response = client.post("/api/v1/admin/accounts/team-a/suspend", headers=headers)
    assert response.status_code == 200
    assert response.get_json()["authz_rev"] == 2
    service.get_tenant_admin_service().suspend_account.assert_called_once_with(ctx, "team-a")
    response = client.delete("/api/v1/admin/accounts/team-a", headers=headers)
    assert response.status_code == 202 and response.get_json()["job_id"] == "job-a"
    purge.request.assert_called_once_with(ctx, "team-a")
    response = client.get("/api/v1/admin/accounts/team-a/purge", headers=headers)
    assert response.status_code == 200 and response.get_json()["status"] == "completed"
    purge.status.assert_called_once_with(ctx, "team-a")
