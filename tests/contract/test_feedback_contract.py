"""Contract at the boundary of feedback records, HTTP auth and MCP write capabilities."""

from unittest.mock import Mock

import anyio

import server.app as http
from core.errors import AccessDeniedError
from providers.unified_config import OgMemConfig
from server.mcp_server import create_mcp_server
from server.memory_service import MemoryService
from tests.feedback_samples import RECEIPT
from tests.auth_scenario import authenticated_service


def test_http_feedback_cross_account_denied_before_write(tmp_path, monkeypatch):
    account = "feedback-account"
    service, key = authenticated_service(tmp_path, account)
    monkeypatch.setattr(http, "_get_service", lambda: service)
    service._get_feedback_store = Mock()
    client = http.app.test_client()
    headers = {"X-API-Key": key, "X-Account-ID": account}
    payload = {"accountId": "acct-other", "sessionId": "s", "assessment": {
        "subject_type": "task", "subject_id": "r1", "phase": "first", "run_id": "r1",
        "event_id": "e1", "verdict": "success"}}
    assert client.post("/api/v1/feedback", json=payload, headers=headers).status_code == 403
    service._get_feedback_store.assert_not_called()


def test_http_feedback_cannot_reference_foreign_manifest(monkeypatch):
    from core.feedback import digest, feedback_scope
    from core.models import RequestContext
    from tests.feedback_samples import fake_sql_feedback_store

    service = MemoryService(config=OgMemConfig(
        storage_backend="sql", sql_connection_string="postgresql://unused/test",
        feedback_observation_enabled=True, index_workers=0,
    ), defer_start=True)
    service.get_auth_service = lambda: Mock(role_control_active=lambda: False)
    service._start_outbox_worker = Mock()
    owner_ctx = RequestContext("acct-a", "alice", "writer", "s1", "t1")
    owner_key = (owner_ctx.account_id, feedback_scope(owner_ctx), digest("manifest", "r1"))
    manifest_row = {"retrieval_id": "r1", "run_id": "run1", "items": [{"item_id": "i1", "returned": True}]}
    store, cur = fake_sql_feedback_store()
    manifest_lookups, inserts = [], []
    last_row = [None]

    def execute(sql, params=()):
        if "SELECT payload FROM feedback_log WHERE account_id=%s AND scope_id=%s AND entry_key=%s" in sql:
            key = (params[0], params[1], params[2])
            manifest_lookups.append(key)
            last_row[0] = (manifest_row,) if key == owner_key else None
        elif "SELECT watermark FROM feedback_clock" in sql:
            last_row[0] = (1,)
        else:
            if "INSERT INTO feedback_log" in sql:
                inserts.append(params)
            last_row[0] = None

    cur.execute.side_effect = execute
    cur.fetchone.side_effect = lambda: last_row[0]
    service._get_feedback_store = lambda: store
    monkeypatch.setattr(http, "_get_service", lambda: service)
    assessment = {"subject_type": "item", "subject_id": "i1", "item_id": "i1",
                  "retrieval_id": "r1", "event_id": "e1", "verdict": "useful"}
    client = http.app.test_client()
    for foreign in (
        {"accountId": "acct-b", "userId": "alice", "agentId": "writer"},
        {"accountId": "acct-a", "userId": "bob", "agentId": "writer"},
    ):
        assert client.post("/api/v1/feedback", json={**foreign, "sessionId": "s1", "assessment": assessment}).status_code == 403
    assert len(manifest_lookups) == 2 and owner_key not in manifest_lookups and not inserts
    ok = client.post("/api/v1/feedback", json={"accountId": "acct-a", "userId": "alice", "agentId": "writer",
                                               "sessionId": "s1", "assessment": assessment})
    assert ok.status_code == 200 and manifest_lookups[-1] == owner_key and len(inserts) == 1


def test_mcp_feedback_requires_write_tools_and_authenticated_context(tmp_path, monkeypatch):
    import pytest
    from mcp.server.mcpserver.exceptions import ToolError
    from core.models import RequestContext, Role

    account = "feedback-account"
    sql_cfg = dict(
        storage_backend="sql", sql_connection_string="postgresql://unused/test",
        feedback_observation_enabled=True, mcp_enable_write_tools=True, index_workers=0,
    )
    agfs_service, _ = authenticated_service(
        tmp_path / "agfs", account, feedback_observation_enabled=True, mcp_enable_write_tools=True, index_workers=0,
    )
    service, key = authenticated_service(tmp_path / "sql", account, **sql_cfg)
    service.get_tenant_admin_service().create_agent(
        RequestContext(account_id=account, user_id="alice", agent_id="", session_id="s", trace_id="t", role=Role.ADMIN),
        account, "a", owner_user_id="bob",
    )
    service.submit_feedback = Mock(return_value={"ok": True, "assessment_id": "a"})
    name = "ogm_submit_feedback"
    # Non-SQL (AGFS) services must not expose ogm_submit_feedback, even with an explicit SQL config override.
    assert agfs_service.supports_feedback_observation() is False and agfs_service._get_feedback_store() is None
    for cfg in (agfs_service._cfg, service._cfg):
        agfs_mcp = create_mcp_server(service=agfs_service, config=cfg)
        assert name not in {t.name for t in anyio.run(agfs_mcp.list_tools)}
    assert service.supports_feedback_observation() is True
    mcp = create_mcp_server(service=service, config=service._cfg)
    assert name in {t.name for t in anyio.run(mcp.list_tools)}
    for var in ("OGMEM_MCP_API_KEY", "OGMEM_MCP_ACCOUNT_ID", "OGMEM_MCP_USER_ID"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ToolError):
        anyio.run(mcp.call_tool, name, {"session_id": "s", "agent_id": "a", "assessment": {"event_id": "e"}})
    monkeypatch.setenv("OGMEM_MCP_API_KEY", key)
    monkeypatch.setenv("OGMEM_MCP_ACCOUNT_ID", "acct-other")
    monkeypatch.setenv("OGMEM_MCP_USER_ID", "bob")
    with pytest.raises(ToolError):
        anyio.run(mcp.call_tool, name, {"session_id": "s", "agent_id": "a", "assessment": {"event_id": "e"}})
    monkeypatch.setenv("OGMEM_MCP_ACCOUNT_ID", account)
    with pytest.raises(ToolError):
        anyio.run(mcp.call_tool, name, {"session_id": "s", "agent_id": "other-agent", "assessment": {"event_id": "e"}})
    service.submit_feedback.assert_not_called()
    anyio.run(mcp.call_tool, name, {"session_id": "s", "agent_id": "a", "assessment": {"event_id": "e"}})
    ctx = service.submit_feedback.call_args.args[0]["_ctx"]
    assert (ctx.account_id, ctx.user_id, ctx.agent_id, ctx.session_id) == (account, "bob", "a", "s")
    anyio.run(mcp.call_tool, name, {"session_id": "s", "agent_id": "a", "receipt": RECEIPT})
    receipt_call = service.submit_feedback.call_args.args[0]
    assert receipt_call["receipt"] == RECEIPT and (receipt_call["_ctx"].account_id, receipt_call["_ctx"].user_id) == (account, "bob")
    no_write_service, _ = authenticated_service(tmp_path / "no-write", account, **{**sql_cfg, "mcp_enable_write_tools": False})
    assert not create_mcp_server(service=no_write_service, config=no_write_service._cfg)._tool_manager.get_tool(name)
