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
    from tests.feedback_samples import fake_sql_feedback_store

    service = MemoryService(config=OgMemConfig(feedback_observation_enabled=True))
    store, cur = fake_sql_feedback_store(fetchone=[None])
    service._get_feedback_store = lambda: store
    monkeypatch.setattr(http, "_get_service", lambda: service)
    payload = {"sessionId": "s", "agentId": "a", "assessment": {
        "subject_type": "item", "subject_id": "i", "item_id": "i", "retrieval_id": "foreign",
        "event_id": "e1", "verdict": "useful"}}
    assert http.app.test_client().post("/api/v1/feedback", json=payload).status_code == 403
    assert not any("INSERT INTO feedback_log" in call.args[0] for call in cur.execute.call_args_list)


def test_mcp_feedback_requires_write_tools_and_authenticated_context(tmp_path, monkeypatch):
    import pytest
    from mcp.server.mcpserver.exceptions import ToolError
    from core.models import RequestContext, Role

    account = "feedback-account"
    service, key = authenticated_service(tmp_path, account)
    service.get_tenant_admin_service().create_agent(
        RequestContext(account_id=account, user_id="alice", agent_id="", session_id="s", trace_id="t", role=Role.ADMIN),
        account, "a", owner_user_id="bob",
    )
    service._cfg.feedback_observation_enabled = service._cfg.mcp_enable_write_tools = True
    service.submit_feedback = Mock(return_value={"ok": True, "assessment_id": "a"})
    name = "ogm_submit_feedback"
    mcp = create_mcp_server(service=service, config=service._cfg)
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
    service._cfg.mcp_enable_write_tools = False
    assert not create_mcp_server(service=service, config=service._cfg)._tool_manager.get_tool(name)
