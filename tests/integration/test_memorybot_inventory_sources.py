"""Inventory summaries through storage, template execution and artifact publication."""

import json
import re
from dataclasses import replace
from urllib.parse import quote

import pytest

from memorybot.conversation import ChatRun
from memorybot.execution import prompt_bytes
from memorybot.models import ChatInput
from memorybot.templates import TemplateRegistry
from tests.integration.test_memorybot_runtime import execute, task
from tests.integration.test_memorybot_runtime import runtime as runtime
from tests.integration.test_memorybot_selected_scope import save_scope, seed_sources
from tests.integration.test_memorybot_selected_scope import selected_runtime as selected_runtime

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("selected_runtime", ["agfs"], indirect=True)
def test_agfs_summary_uses_content(selected_runtime):
    active = selected_runtime
    user, _, _ = seed_sources(active)
    scope = save_scope(active, [user.owner_space])
    node = replace(user, uri=user.uri + "_empty", abstract="", content="最终验收时间是周三。")
    active.gateway.fs.write_node(node, active.ctx)
    receipt = active.gateway.memory_inventory(active.ctx, scope, {"view": "summaries"}, [])
    assert (
        next(row["summary"] for row in receipt["entries"] if row["uri"] == node.uri) == node.content
    )


@pytest.mark.parametrize("selected_runtime", ["agfs"], indirect=True)
def test_agfs_inventory_handles_encoded_uris_and_hidden(selected_runtime):
    active = selected_runtime
    user, _, _ = seed_sources(active)
    scope = save_scope(active, [user.owner_space])
    base = user.uri.rsplit("/", 1)[0]
    encoded_uris = []
    for i in range(33):
        uri = f"{base}/{quote(f'青禾_{i:02d}', safe='')}"
        node = replace(user, uri=uri, abstract=f"中文记忆{i:02d}", content=f"中文记忆{i:02d}")
        active.gateway.fs.write_node(node, active.ctx)
        encoded_uris.append(uri)

    excluded = [{"memory_uri": encoded_uris[0]}]
    assert active.gateway.memory_inventory(active.ctx, scope, {"view": "counts"}, excluded) == {
        "total": 33,
        "by_owner": {user.owner_space: 33},
    }

    first = active.gateway.memory_inventory(active.ctx, scope, {"view": "summaries"}, excluded)
    assert first["next_after_uri"] is not None
    second = active.gateway.memory_inventory(
        active.ctx,
        scope,
        {"view": "summaries", "after_uri": first["next_after_uri"]},
        excluded,
    )
    assert second["next_after_uri"] is None
    seen = [row["uri"] for row in first["entries"] + second["entries"]]
    assert len(seen) == len(set(seen)) == 33
    assert encoded_uris[0] not in seen
    assert set(seen) == {user.uri, *encoded_uris[1:]}

    viewer_page, more = active.gateway.list_memory_page(
        active.ctx, "", scope, {encoded_uris[0]}, limit=50, offset=0
    )
    assert more is False
    assert encoded_uris[0] not in {row["uri"] for row in viewer_page}
    assert len(viewer_page) == 33


@pytest.mark.parametrize("expand", [False, True], ids=["summary", "original"])
def test_template_cites_inventory_only_memory(runtime, monkeypatch, expand):
    user, _, _ = seed_sources(runtime)
    save_scope(runtime, [user.owner_space])
    # This canonical node is available to the inventory before vector indexing.
    node = replace(
        user, uri=user.uri + "_new", abstract="冷链已验收", content="冷链已验收，凭证编号为 C7。"
    )
    runtime.gateway.fs.write_node(node, runtime.ctx)
    if not expand:
        runtime.worker.config.max_model_calls = 2
        for i in range(32):
            runtime.gateway.fs.write_node(replace(node, uri=f"{node.uri}_{i:02}"), runtime.ctx)

    def model(messages, tools, **kwargs):
        replies = [m for m in messages if m["role"] == "tool"]
        if not replies:
            return [{"tool": "memory_inventory", "input": {"view": "summaries"}}], ""
        receipt = json.loads(replies[-1]["content"])
        if not expand:
            assert tools == []
        if "sources" in receipt:
            original = receipt["sources"][0]
            assert original["text"] == node.content
            return [], f"{original['text']} [{original['citation_id']}]"
        rows = receipt["entries"]
        entry = next(row for row in rows if row["uri"] == node.uri)
        if expand:
            return [{"tool": "read_memory", "input": {"uri": entry["uri"]}}], ""
        return [], f"{entry['summary']} [{entry.get('citation_id', '缺少编号')}]"

    monkeypatch.setattr(runtime.llm, "complete_with_tools_messages", model)
    result = execute(
        runtime,
        task(
            runtime,
            "chat",
            ChatInput(
                text="从全部记忆整理验收摘要，标注来源", template_id="weekly_report"
            ).model_dump(mode="json"),
        ),
    )["result"]
    assert [row["uri"] for row in result["citations"]] == [node.uri], result
    file = runtime.store.get(runtime.ctx.account_id, "bot_file", {"file_id": result["file_ids"][0]})
    sources = file["metadata"]["memory_sources"]
    assert [(row["uri"], row["node_version"]) for row in sources] == [(node.uri, 1)]


def test_legacy_template_receives_authorized_instructions(runtime, monkeypatch):
    template = TemplateRegistry().get("weekly_report")
    template.update(id="legacy_report", tools=["search_memory", "read_memory"])
    runtime.worker.templates = TemplateRegistry([template])

    def model(messages, tools, **kwargs):
        names = [tool["name"] for tool in tools]
        instruction = messages[0]["content"]
        assert set(names) == {"search_memory", "read_memory"}
        if "调用 memory_inventory" in instruction:
            return [{"tool": "memory_inventory", "input": {"view": "counts"}}], ""
        assert "已读范围" in instruction and "无法确认的总量" in instruction
        return [], "本模板可根据已读取的来源归纳，无法确认完整条数。"

    monkeypatch.setattr(runtime.llm, "complete_with_tools_messages", model)
    result = execute(
        runtime,
        task(
            runtime,
            "chat",
            ChatInput(text="在此模板下统计全部记忆", template_id=template["id"]).model_dump(
                mode="json"
            ),
        ),
    )["result"]
    assert "无法确认完整条数" in result["text"]


def test_inventory_citation_keeps_the_version_seen_by_the_model(selected_runtime, monkeypatch):
    runtime = selected_runtime
    user, _, _ = seed_sources(runtime)
    save_scope(runtime, [user.owner_space])
    node = replace(user, uri=user.uri + "_handover", abstract="周一验收", content="周一验收")
    runtime.gateway.fs.write_node(node, runtime.ctx)

    def model(messages, tools, **kwargs):
        receipts = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        if not receipts:
            return [{"tool": "memory_inventory", "input": {"view": "summaries"}}], ""
        summary = next(row for row in receipts[0]["entries"] if row["uri"] == node.uri)
        if len(receipts) == 1:
            runtime.gateway.fs.write_node(
                replace(
                    node,
                    abstract="周三验收",
                    content="周三验收",
                    metadata={**node.metadata, "_expected_version": 1},
                ),
                runtime.ctx,
            )
            return [{"tool": "read_memory", "input": {"uri": node.uri}}], ""
        original = receipts[1]["sources"][0]
        return (
            [],
            f"原安排：{summary['summary']} [{summary['citation_id']}]。新安排：{original['text']} [{original['citation_id']}]。",
        )

    monkeypatch.setattr(runtime.llm, "complete_with_tools_messages", model)
    result = execute(
        runtime,
        task(
            runtime,
            "chat",
            ChatInput(
                text="比较两次读取的验收安排，分别引用来源", template_id="weekly_report"
            ).model_dump(mode="json"),
        ),
    )["result"]
    file = runtime.store.get(runtime.ctx.account_id, "bot_file", {"file_id": result["file_ids"][0]})
    sources = file["metadata"]["memory_sources"]
    assert [c["quote"] for c in result["citations"]] == ["周一验收", "周三验收"], result
    assert [(s["uri"], s["node_version"]) for s in sources] == [(node.uri, 1), (node.uri, 2)]

    def revise(messages, tools, **kwargs):
        materials = json.loads(messages[1]["content"].split("\n", 1)[1])
        document = materials["documents"][0]
        sources_by_id = {row["citation_id"]: row for row in materials["sources"]}
        latest = next(row for row in materials["sources"] if row["uri"] == node.uri)
        assert latest["text"] == "周三验收"
        assert document["text"] == f"原安排：周一验收 。新安排：周三验收 [{latest['citation_id']}]。"
        cited = re.findall(r"\[(S[1-9][0-9]*)\]", document["text"])
        assert [sources_by_id[cid]["text"] for cid in cited] == ["周三验收"]
        return [], f"修订稿：验收从周一调整至周三 [{latest['citation_id']}]。"

    monkeypatch.setattr(runtime.llm, "complete_with_tools_messages", revise)
    revised = execute(
        runtime,
        task(
            runtime,
            "chat",
            ChatInput(text="把验收变更整理为一句话", file_ids=[file["file_id"]]).model_dump(
                mode="json"
            ),
        ),
    )["result"]
    updated = runtime.store.get(
        runtime.ctx.account_id, "bot_file", {"file_id": revised["file_ids"][0]}
    )
    assert updated["previous_file_id"] == file["file_id"]
    assert [c["quote"] for c in revised["citations"]] == ["周三验收"], revised
    assert [(s["uri"], s["node_version"]) for s in updated["metadata"]["memory_sources"]] == [
        (node.uri, 2)
    ]


def test_last_inventory_page_reserves_final_answer(runtime, monkeypatch):
    user, _, _ = seed_sources(runtime)
    save_scope(runtime, [user.owner_space])
    runtime.worker.config.max_model_calls = 2

    def model(messages, tools, **kwargs):
        replies = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        if not replies:
            return [{"tool": "memory_inventory", "input": {"view": "summaries"}}], ""
        assert replies[0]["next_after_uri"] is None
        if tools:
            return [{"tool": "read_memory", "input": {"uri": user.uri}}], ""
        assert messages[-1]["role"] == "tool"
        return [], "全部摘要已读：" + replies[0]["entries"][0]["summary"]

    monkeypatch.setattr(runtime.llm, "complete_with_tools_messages", model)
    result = execute(
        runtime,
        task(runtime, "chat", ChatInput(text="概括全部记忆并核实原文").model_dump(mode="json")),
    )["result"]
    assert result["text"] == "全部摘要已读：" + user.abstract


@pytest.mark.parametrize(
    "case", ["model_limit", "empty_counts", "tool_batch", "counts_then_summaries"]
)
def test_inventory_counts_reserves_final_answer(runtime, monkeypatch, case):
    user, _, _ = seed_sources(runtime)
    save_scope(runtime, [] if case == "empty_counts" else [user.owner_space])
    if case in {"model_limit", "empty_counts"}:
        runtime.worker.config.max_model_calls = 2
    elif case == "tool_batch":
        runtime.worker.config.max_tool_calls = 1
    else:
        runtime.worker.config.max_model_calls = 3

    def model(messages, tools, **kwargs):
        replies = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        if not replies:
            calls = [{"tool": "memory_inventory", "input": {"view": "counts"}}]
            if case == "tool_batch":
                calls.append({"tool": "memory_inventory", "input": {"view": "summaries"}})
            return calls, ""
        if tools:
            assert case == "counts_then_summaries" and len(replies) == 1
            return [{"tool": "memory_inventory", "input": {"view": "summaries"}}], ""
        total = replies[0]["total"]
        if case in {"model_limit", "tool_batch"}:
            assert "未读取记忆摘要" in messages[-1]["content"]
            assert "覆盖范围" in messages[-1]["content"]
            if case == "tool_batch":
                assert len(replies) == 2 and replies[1]["status"] == "skipped"
            return [], f"共 {total} 条记忆，尚未读取记忆摘要。"
        assert messages[-1]["role"] == "tool"
        if case == "empty_counts":
            return [], "当前共 0 条记忆。"
        return [], f"共 {total} 条记忆：{replies[1]['entries'][0]['summary']}"

    monkeypatch.setattr(runtime.llm, "complete_with_tools_messages", model)
    result = execute(
        runtime,
        task(runtime, "chat", ChatInput(text="统计并概括当前记忆").model_dump(mode="json")),
    )["result"]
    if case == "empty_counts":
        assert result["text"] == "当前共 0 条记忆。"
    elif case == "counts_then_summaries":
        assert result["text"] == f"共 1 条记忆：{user.abstract}"
    else:
        assert result["text"] == "共 1 条记忆，尚未读取记忆摘要。"


@pytest.mark.parametrize("case", ["tight_minimal", "tight_with_history", "weekly_report"])
def test_inventory_counts_context_budget_preserves_total_and_notice(runtime, monkeypatch, case):
    user, _, _ = seed_sources(runtime)
    save_scope(runtime, [user.owner_space])
    template_id = "weekly_report" if case == "weekly_report" else None
    template_instruction = (
        TemplateRegistry().get("weekly_report")["instruction"] if template_id else None
    )
    if case == "tight_with_history":
        monkeypatch.setattr(
            runtime.llm,
            "complete_with_tools_messages",
            lambda *args, **kwargs: ([], "已了解背景。"),
        )
        execute(
            runtime,
            task(
                runtime, "chat", ChatInput(text="历史背景：" + "背" * 2000).model_dump(mode="json")
            ),
        )

    orig_build = ChatRun.build_prompt
    first_prompt_bytes = {}

    def build_and_cap(self_run, managed_actions, managed_tools, allowed_tools):
        prompt = orig_build(self_run, managed_actions, managed_tools, allowed_tools)
        size = prompt_bytes(prompt)
        first_prompt_bytes["size"] = size
        # First turn fits cleanly, while appending the counts receipt alone would overflow.
        self_run.execution.config.max_input_tokens = (size + 4) // 3 + 1
        return prompt

    monkeypatch.setattr(ChatRun, "build_prompt", build_and_cap)
    turns = []

    def model(messages, tools, **kwargs):
        turns.append((prompt_bytes(messages), [tool["name"] for tool in tools]))
        replies = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        if not replies:
            return [{"tool": "memory_inventory", "input": {"view": "counts"}}], ""
        assert tools == []
        if template_instruction:
            assert template_instruction in messages[0]["content"]
        assert replies[0]["total"] >= 1
        assert "未读取记忆摘要" in messages[-1]["content"]
        assert "覆盖范围" in messages[-1]["content"]
        return [], f"共 {replies[0]['total']} 条记忆，上下文已达上限，未读取摘要。"

    monkeypatch.setattr(runtime.llm, "complete_with_tools_messages", model)
    result = execute(
        runtime,
        task(
            runtime,
            "chat",
            ChatInput(text="统计并概括当前记忆", template_id=template_id).model_dump(mode="json"),
        ),
    )["result"]
    limit_bytes = runtime.worker.config.max_input_tokens * 3
    assert len(turns) == 2
    assert first_prompt_bytes["size"] < limit_bytes
    assert turns[0][0] < limit_bytes and turns[1][0] < limit_bytes
    assert result["text"].endswith("条记忆，上下文已达上限，未读取摘要。")
    if template_id:
        assert len(result["file_ids"]) == 1
