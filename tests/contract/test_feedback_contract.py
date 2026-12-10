"""Contract at the boundary of feedback records, HTTP auth and MCP write capabilities."""

import json
from dataclasses import asdict
from unittest.mock import Mock

import anyio
import pytest

import server.app as http
from core.errors import AccessDeniedError
from core.feedback import Assessment, DeliveryItem, RetrievalManifest, UtilityRecord
from providers.unified_config import OgMemConfig
from server.mcp_server import create_mcp_server
from server.memory_service import MemoryService
from tests.unit.server.test_http_auth_v1 import _make_service


@pytest.mark.parametrize("record,fields", [
    (DeliveryItem, dict(item_id="i", uri="ctx://a/agents/b/memories/tools/t")),
    (RetrievalManifest, dict(retrieval_id="r")),
    (Assessment, dict(assessment_id="a", event_id="e", subject_type="task", subject_id="r",
                      source_tier="user", verdict="success")),
    (UtilityRecord, dict(unit_id="unit", task_signature="sig", successes=1, failures=0,
                         distinct_users=1, sortable=False, input_watermark="hash")),
])
def test_record_scope_roundtrip(record, fields):
    data = dict(account_id="a", owner_space="agent:b", agent_id="b", scope_id="s", **fields)
    assert record(**json.loads(json.dumps(asdict(record(**data))))) == record(**data)
    for required in ("account_id", "owner_space"):
        with pytest.raises(TypeError):
            record(**{k: v for k, v in data.items() if k != required})


def test_http_feedback_cross_account_denied_before_write(tmp_path, monkeypatch):
    service, key = _make_service(tmp_path)
    monkeypatch.setattr(http, "_get_service", lambda: service)
    service._get_feedback_store = Mock()
    client = http.app.test_client()
    headers = {"X-API-Key": key, "X-Account-ID": "acct-1"}
    payload = {"accountId": "acct-other", "sessionId": "s", "assessment": {
        "subject_type": "task", "subject_id": "r1", "phase": "first", "run_id": "r1",
        "event_id": "e1", "verdict": "success"}}
    assert client.post("/api/v1/feedback", json=payload, headers=headers).status_code == 403
    service._get_feedback_store.assert_not_called()


def test_http_feedback_cannot_reference_foreign_manifest(monkeypatch):
    service = MemoryService(config=OgMemConfig(feedback_observation_enabled=True))
    store = Mock()
    store.get_manifest.side_effect = AccessDeniedError("feedback", "acct")
    service._get_feedback_store = lambda: store
    monkeypatch.setattr(http, "_get_service", lambda: service)
    payload = {"sessionId": "s", "agentId": "a", "assessment": {
        "subject_type": "item", "subject_id": "i", "item_id": "i", "retrieval_id": "foreign",
        "event_id": "e1", "verdict": "useful"}}
    assert http.app.test_client().post("/api/v1/feedback", json=payload).status_code == 403
    store.save_assessment.assert_not_called()


def test_mcp_feedback_requires_write_tools_and_authenticated_context():
    cfg = OgMemConfig(feedback_observation_enabled=True, mcp_enable_write_tools=True)
    service = MemoryService(config=cfg)
    service.submit_feedback = Mock(return_value={"ok": True, "assessment_id": "a"})
    name = "ogm_submit_feedback"
    mcp = create_mcp_server(service=service, config=cfg)
    anyio.run(mcp.call_tool, name, {"session_id": "s", "agent_id": "a", "assessment": {"event_id": "e"}})
    params = service.submit_feedback.call_args.args[0]
    assert params["_ctx"].agent_id == "a" and params["_ctx"].session_id == "s"
    cfg.mcp_enable_write_tools = False
    assert not create_mcp_server(service=service, config=cfg)._tool_manager.get_tool(name)
