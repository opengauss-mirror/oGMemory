import io

import pytest
import yaml
from flask import Flask

from memorybot.http import create_blueprint
from memorybot.runtime import BotWorker
from memorybot.service import BotService
from memorybot.templates import TemplateRegistry
from tests.integration.test_memorybot_runtime import runtime as runtime

pytestmark = pytest.mark.integration


@pytest.fixture
def identity_http(runtime):
    memory = runtime.memory
    memory._cfg.role_control_enabled = True
    memory._cfg.root_api_key = "identity-http-root-" + runtime.ctx.account_id
    user = memory.get_tenant_admin_service().create_user(runtime.ctx, runtime.ctx.account_id, "viewer")
    service = BotService(runtime.store, memory, runtime.files, runtime.worker.config)
    app = Flask(__name__)
    app.register_blueprint(create_blueprint(lambda: service))
    headers = {"X-API-Key": memory._cfg.root_api_key,
               "X-Bot-Account-ID": runtime.ctx.account_id, "X-Bot-User-ID": "viewer"}
    yield app.test_client(), service, headers, user["user_key"]
    with runtime.store.transaction(runtime.ctx.account_id) as tx:
        tx.delete("bot_identity", {})


def register(http, headers, mode="default", request_id="identity-setup"):
    response = http.post("/api/v1/bot/identities", headers={**headers, "Idempotency-Key": request_id},
                         json={"mode": mode, "display_name": "会话助手"})
    assert response.status_code == 201, response.json
    return response.json["data"]


def complete_task(runtime, service, task_id):
    worker = BotWorker(runtime.store, service.gateway, runtime.files, runtime.worker.config)
    for _ in range(20):
        worker.run_once()
        task = runtime.store.get(runtime.ctx.account_id, "bot_task", {"task_id": task_id}, user_id="viewer")
        if task["state"] in {"succeeded", "failed"}:
            break
    assert task["state"] == "succeeded", task.get("error")
    return task


def test_management_setup_and_registered_user_restore(identity_http):
    http, service, headers, user_key = identity_http
    initial = http.get("/api/v1/bot/context", headers={"X-API-Key": headers["X-API-Key"]})
    assert initial.status_code == 200
    assert initial.json["data"]["blocking_reasons"][0]["code"] == "IDENTITY_SETUP_REQUIRED"
    identity = register(http, headers)
    directory = http.get("/api/v1/bot/identities", headers={"X-API-Key": user_key})
    assert directory.status_code == 200
    assert directory.json["data"]["default_binding_id"] == identity["binding_id"]
    ctx = service.authenticate({"X-API-Key": user_key}, agent_id=identity["agent_id"])
    agent = service.memory.get_tenant_admin_service().get_memorybot_agent(
        ctx, identity["agent_id"], service.store.get(ctx.account_id, "bot_identity",
        {"binding_id": identity["binding_id"]}, user_id=ctx.user_id)["operation_id"])
    assert agent["owner_user_id"] == "viewer"


def test_bound_conversation_uses_selected_identity(identity_http, runtime):
    http, service, headers, _ = identity_http
    identity = register(http, headers)
    created = http.post("/api/v1/bot/sessions", headers={**headers, "Idempotency-Key": "first-session"},
                        json={"title": "身份验收", "binding_id": identity["binding_id"]})
    assert created.status_code == 201, created.json
    session = created.json["data"]
    assert session["agent_id"] == identity["agent_id"]
    assert set(session["scope"]["memory_owners"]) == set(identity["default_scope"]["memory_owners"])
    context = http.get("/api/v1/bot/context", headers=headers,
                       query_string={"session_id": session["session_id"]})
    assert context.json["data"]["execution_identity"]["user_id"] == "viewer"
    response = http.post(f"/api/v1/bot/sessions/{session['session_id']}/tasks",
                         headers={**headers, "Idempotency-Key": "first-message"},
                         json={"text": "整理当前交接事项"})
    assert response.status_code == 202, response.json
    task_id = response.json["data"]["task_id"]
    task = complete_task(runtime, service, task_id)
    assert task["accepted_authz"]["actor"]["role"] == "ROOT"
    assert task["accepted_authz"]["binding_id"] == identity["binding_id"]


def test_scope_preview_and_independent_identity(identity_http):
    http, _, headers, _ = identity_http
    identity = register(http, headers)
    isolated = register(http, headers, "isolated", "separate-identity")
    assert isolated["default_scope"]["memory_owners"] == ["agent:" + isolated["agent_id"]]
    preview = http.post("/api/v1/bot/context-preview", headers=headers,
                        json={"binding_id": identity["binding_id"], "scope": identity["default_scope"],
                              "input": {"text": "归属与范围验收"}})
    assert preview.status_code == 200, preview.json
    assert preview.json["data"]["ready"] is True
    assert preview.json["data"]["context"]["agent"]["agent_id"] == identity["agent_id"]


def test_selected_attachment_authorizes_published_template(identity_http, runtime):
    http, service, headers, _ = identity_http
    identity = register(http, headers)
    uploaded = http.post(
        "/api/v1/bot/files", query_string={"binding_id": identity["binding_id"]},
        headers={**headers, "Idempotency-Key": "template-attachment"},
        data={"file": (io.BytesIO("发布先验证回滚，再执行灰度。".encode()), "release.md")},
    )
    assert uploaded.status_code == 202, uploaded.json
    file_id = uploaded.json["data"]["file"]["file_id"]
    complete_task(runtime, service, uploaded.json["data"]["task"]["task_id"])
    file = runtime.store.get(runtime.ctx.account_id, "bot_file", {"file_id": file_id}, user_id="viewer")
    uri = file["metadata"]["memory_sources"][0]["uri"]
    declaration = TemplateRegistry().get("weekly_report")
    declaration.update(id="release_material", name="发布资料", tools=["read_memory"],
                       permission_requirements=[{"action": "resource.read", "scope": uri}])
    publisher = service.authenticate({"X-API-Key": headers["X-API-Key"]}, agent_id=identity["agent_id"])
    content = "---\n" + yaml.safe_dump({"name": "release-material", "description": "整理发布资料",
        "memorybot_template": declaration}, allow_unicode=True) + "---\n依据资料整理发布步骤。"
    service.memory.add_managed_skill(publisher, content)
    created = http.post("/api/v1/bot/sessions", headers={**headers, "Idempotency-Key": "material-session"},
                        json={"title": "附件模板验收", "binding_id": identity["binding_id"]})
    assert created.status_code == 201, created.json
    session = created.json["data"]
    message = {"text": "整理发布步骤", "template_id": "release_material", "file_ids": [file_id]}
    preview = http.post("/api/v1/bot/context-preview", headers=headers,
                        json={"session_id": session["session_id"], "input": message})
    assert preview.status_code == 200 and preview.json["data"]["ready"], preview.json
    submitted = http.post(f"/api/v1/bot/sessions/{session['session_id']}/tasks",
                          headers={**headers, "Idempotency-Key": "material-message"}, json=message)
    assert submitted.status_code == 202, submitted.json
    task = complete_task(runtime, service, submitted.json["data"]["task_id"])
    assert uri in [source["uri"] for source in task["result"]["citations"]]


@pytest.mark.parametrize("operation", ["memory_action", "create_schedule"])
def test_conversation_actions_keep_bound_operator_authorization(identity_http, runtime, operation):
    http, service, headers, _ = identity_http
    identity = register(http, headers)
    created = http.post("/api/v1/bot/sessions", headers={**headers, "Idempotency-Key": "action-session"},
                        json={"title": "会话操作归属", "binding_id": identity["binding_id"]})
    assert created.status_code == 201, created.json
    session = created.json["data"]
    if operation == "memory_action":
        message = "请记住青禾发布由林悦负责"
        arguments = {"action": "remember", "new_text": "青禾发布由林悦负责", "fact_scope": {"mode": "entry"}}
    else:
        message = "提醒我复核青禾发布"
        arguments = {"name": "发布复核", "rule": {"type": "once", "at": "2030-01-01T10:00:00+08:00"},
                     "task_input": {"text": "复核青禾发布"}}
    runtime.llm.planned_calls.append({"tool": operation, "input": arguments})
    submitted = http.post(f"/api/v1/bot/sessions/{session['session_id']}/tasks",
                          headers={**headers, "Idempotency-Key": "action-message"}, json={"text": message})
    assert submitted.status_code == 202, submitted.json
    parent = complete_task(runtime, service, submitted.json["data"]["task_id"])
    if operation == "memory_action":
        rows = runtime.store.list(runtime.ctx.account_id, "bot_task", {"parent_task_id": parent["task_id"]}, user_id="viewer")
    else:
        rows = runtime.store.list(runtime.ctx.account_id, "bot_schedule", {"session_id": session["session_id"]}, user_id="viewer")
    assert len(rows) == 1
    authorization = rows[0]["accepted_authz"]
    assert authorization["binding_id"] == identity["binding_id"]
    for key in ("actor", "actor_ref", "target_user_created_at", "binding_operation_id"):
        assert authorization[key] == parent["accepted_authz"][key]
    assert authorization["scope"] == session["scope"]
