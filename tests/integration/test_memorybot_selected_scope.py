"""Selected source snapshots through SQL and AGFS Bot execution."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core.models import ContextNode
from memorybot.gateway import create_gateway
from memorybot.models import ChatInput
from memorybot.runtime import BotWorker
from memorybot.templates import TemplateRegistry
from server.memory_service import MemoryService
from tests.integration.test_memorybot_runtime import execute, source, task
from tests.integration.test_memorybot_runtime import runtime as runtime

pytestmark = pytest.mark.integration


@pytest.fixture(params=["sql", "agfs"])
def selected_runtime(runtime, request):
    if request.param == "sql":
        yield runtime
        return
    config = replace(
        runtime.memory._cfg,
        storage_backend="agfs",
        agfs_base_url=runtime.files.client.api_base,
        agfs_mount_prefix=f"/local/{runtime.ctx.account_id}",
        shared_spaces_enabled=False,
        role_control_enabled=True,
        root_api_key="selected-scope-root",
    )
    runtime.files.client.mkdir(config.agfs_mount_prefix)
    memory = MemoryService(config)
    memory._llm = runtime.llm
    memory.get_key_manager().create_account(runtime.ctx.account_id, runtime.ctx.user_id)
    memory.get_tenant_admin_service().create_agent(
        runtime.ctx, runtime.ctx.account_id, runtime.ctx.agent_id,
        owner_user_id=runtime.ctx.user_id,
    )
    memory.get_read_api(start_outbox_worker=False)
    active = SimpleNamespace(
        ctx=runtime.ctx, memory=memory, store=runtime.store,
        files=runtime.files, llm=runtime.llm,
    )
    active.gateway = create_gateway(
        memory,
        lambda item: replace(
            active.ctx,
            session_id=item["accepted_authz"].get("memory_session_id", item["task_id"]),
        ),
    )
    active.worker = BotWorker(
        active.store, active.gateway, active.files, config=runtime.worker.config
    )
    try:
        yield active
    finally:
        memory.shutdown()
        memory._sql_pool.close_all()


def seed_sources(active):
    ctx = active.ctx
    owners = (ctx.user_space_name(), ctx.agent_space_name(), "agent:delivery")
    active.ctx = replace(ctx, visible_owner_spaces=owners)
    ctx = active.ctx
    active.gateway.context_resolver = lambda item: replace(
        active.ctx, session_id=item["accepted_authz"].get("memory_session_id", item["task_id"])
    )
    active.memory.get_tenant_admin_service().create_agent(
        ctx, ctx.account_id, "delivery", owner_user_id=ctx.user_id
    )
    fs = active.memory._get_context_fs()
    nodes = []
    for owner, text in zip(
        owners,
        ("青禾用户发布负责人为林悦。", "青禾专用Agent记录周五验收。", "青禾交付Agent记录双人复核。"),
    ):
        kind, owner_id = owner.split(":", 1)
        category, directory = ("entity", "entities") if kind == "user" else ("case", "cases")
        node = ContextNode(
            f"ctx://{ctx.account_id}/{kind}s/{owner_id}/memories/{directory}/selected_release",
            "MEMORY", category, 2, owner, text, text, text,
            {"routing_key": "selected_release", "object_name": "青禾发布"},
        )
        owner_ctx = replace(ctx, agent_id=owner_id) if kind == "agent" else ctx
        fs.write_node(node, owner_ctx)
        active.memory._get_outbox_store(fs).register_write(node, owner_ctx)
        nodes.append(node)
    active.memory.drain_outbox_sync(ctx.account_id)
    return nodes


def save_scope(active, owners):
    scope = {"memory_scope": "authorized", "memory_owners": owners, "resource_ids": []}
    with active.store.transaction(active.ctx.account_id, active.ctx.user_id) as tx:
        tx.update("bot_session", {"session_id": active.ctx.session_id}, {"scope": scope})
    return scope


def materials(active):
    return json.loads(active.llm.messages[-1][1]["content"].split("\n", 1)[1])


def test_selected_memory_sources_drive_directory_search_and_uri_tools(selected_runtime):
    active = selected_runtime
    nodes = seed_sources(active)
    for selected in (
        [active.ctx.user_space_name(), active.ctx.agent_space_name()],
        ["agent:delivery"],
        [],
    ):
        scope = save_scope(active, selected)
        expected = {node.uri for node in nodes if node.owner_space in selected}
        page, more = active.gateway.list_memory_page(
            active.ctx, "", scope, set(), limit=30, offset=0
        )
        assert {row["uri"] for row in page} == expected
        assert more is False
        hits = active.gateway.list_memories(active.ctx, "青禾", scope)
        assert {row["uri"] for row in hits} == expected
        output = active.gateway.tool(
            {"task_id": "read", "input": {}, "accepted_authz": {}},
            "search_memory", {"query": "青禾"}, scope, [],
        )
        assert {row["uri"] for row in output["sources"]} == expected
        for uri in expected:
            output = active.gateway.tool(
                {"task_id": "read", "input": {}, "accepted_authz": {}},
                "read_memory", {"uri": uri}, scope, [],
            )
            assert [row["uri"] for row in output["sources"]] == [uri]


def test_selected_sources_and_independent_attachment_enter_chat_and_template(selected_runtime):
    active = selected_runtime
    nodes = seed_sources(active)
    document = source(active, "发布资料.md", "青禾本次资料签收人为陈蕾。")
    template = TemplateRegistry().get("weekly_report")
    template.update(
        id="selected_materials",
        permission_requirements=[
            {"action": "memory.read", "scope": "authorized"},
            {"action": "resource.read", "scope": "user"},
            {"action": "file.write", "scope": "user"},
        ],
    )
    active.worker.templates = TemplateRegistry([template])
    for template_id in (None, "selected_materials"):
        for selected in (["agent:delivery"], []):
            save_scope(active, selected)
            completed = execute(
                active,
                task(
                    active, "chat",
                    ChatInput(
                        text="整理青禾发布，本轮确认周一交接。", template_id=template_id,
                        file_ids=[document["file_id"]],
                    ).model_dump(mode="json"),
                ),
            )
            assert completed["state"] == "succeeded"
            used = materials(active)
            assert {row["uri"] for row in used["sources"] if row["context_type"] == "MEMORY"} == {
                node.uri for node in nodes if node.owner_space in selected
            }
            assert {row["uri"] for row in used["sources"] if row["context_type"] == "RESOURCE"} == {
                row["uri"] for row in document["metadata"]["memory_sources"]
            }
            assert used["documents"][0]["text"] == "青禾本次资料签收人为陈蕾。"
            assert active.llm.messages[-1][-1]["content"] == "整理青禾发布，本轮确认周一交接。"
