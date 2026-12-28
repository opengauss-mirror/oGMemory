"""Unit checks for memory inventory turn-budget reservation and context compaction."""

import json
from types import SimpleNamespace

from memorybot.conversation import (
    _COUNTS_ONLY_INVENTORY,
    _MATERIALS_PREFIX,
    _PARTIAL_INVENTORY,
    _InventoryBudget,
)
from memorybot.execution import prompt_bytes
from memorybot.prompts import compact_conversation_instruction


def _execution(
    *, model_count=1, max_model_calls=2, tool_count=1, max_tool_calls=12, max_input_tokens=60000
):
    return SimpleNamespace(
        model_count=model_count,
        tool_count=tool_count,
        config=SimpleNamespace(
            max_model_calls=max_model_calls,
            max_tool_calls=max_tool_calls,
            max_input_tokens=max_input_tokens,
        ),
    )


def _record_counts(budget, prompt, receipt):
    message = {
        "role": "tool",
        "tool_call_id": "c1",
        "content": json.dumps(receipt, ensure_ascii=False),
    }
    prompt.append(message)
    budget.record_result(
        {"tool": "memory_inventory", "input": {"view": "counts"}}, receipt, message
    )
    return message


def _record_page(budget, prompt, receipt):
    message = {
        "role": "tool",
        "tool_call_id": "p1",
        "content": json.dumps(receipt, ensure_ascii=False),
    }
    prompt.append(message)
    budget.record_result(
        {"tool": "memory_inventory", "input": {"view": "summaries"}}, receipt, message
    )
    return message


def test_counts_only_notice_respects_tiny_budget_and_deduplicates():
    tools = [{"name": "memory_inventory"}]
    receipt = {"total": 3, "by_owner": {"user:u": 3}}

    # Budget smaller than the notice itself: keep intact counts receipt without overflowing.
    prompt = []
    budget = _InventoryBudget()
    _record_counts(budget, prompt, receipt)
    tight_limit = prompt_bytes(prompt) // 3 + 1
    assert budget.turn_tools(prompt, tools, _execution(max_input_tokens=tight_limit)) == []
    assert len(prompt) == 1 and json.loads(prompt[0]["content"]) == receipt

    # Roomy budget: appends notice once and does not duplicate on repeated invocation.
    prompt = []
    budget = _InventoryBudget()
    _record_counts(budget, prompt, receipt)
    assert budget.turn_tools(prompt, tools, _execution()) == []
    assert prompt[-1] == _COUNTS_ONLY_INVENTORY
    assert budget.turn_tools(prompt, tools, _execution()) == []
    assert prompt.count(_COUNTS_ONLY_INVENTORY) == 1


def test_summaries_followed_by_counts_keeps_summary_coverage_state():
    tools = [{"name": "memory_inventory"}]
    page_receipt = {"entries": [{"uri": "ctx://a"}], "next_after_uri": None}

    # All summaries already read before counts: reserve final turn without false partial notice.
    prompt = []
    budget = _InventoryBudget()
    _record_page(budget, prompt, page_receipt)
    _record_counts(budget, prompt, {"total": 1, "by_owner": {"user:u": 1}})
    assert budget.turn_tools(prompt, tools, _execution()) == []
    assert prompt[-1]["role"] == "tool"

    # Unread summary pages remain: reserve final turn with partial-summaries notice.
    prompt = []
    budget = _InventoryBudget()
    _record_page(budget, prompt, {**page_receipt, "next_after_uri": "ctx://a"})
    _record_counts(budget, prompt, {"total": 40, "by_owner": {"user:u": 40}})
    assert budget.turn_tools(prompt, tools, _execution()) == []
    assert prompt[-1] == _PARTIAL_INVENTORY


def test_counts_overflow_compacts_system_materials_and_oversized_owners_keeping_total():
    tools = [{"name": "memory_inventory"}]
    user_msg = {"role": "user", "content": "统计并概括当前记忆"}
    prompt = [
        {"role": "system", "content": "系统说明：" + "明" * 1000},
        {
            "role": "user",
            "content": _MATERIALS_PREFIX
            + json.dumps(
                {"sources": [{"uri": "ctx://s", "text": "料" * 200}], "documents": []},
                ensure_ascii=False,
            ),
        },
        user_msg,
        {"role": "assistant", "content": "草稿" * 100, "tool_calls": [{"id": "c1"}]},
    ]
    owners = {f"agent:bot_{i:03d}": 1 for i in range(60)}
    budget = _InventoryBudget(user_msg)
    counts_msg = _record_counts(budget, prompt, {"total": 60, "by_owner": owners})

    # Tight enough that system, materials, draft text, AND part of by_owner must be trimmed.
    limit_tokens = 250
    result_tools = budget.turn_tools(
        prompt, tools, _execution(max_model_calls=8, max_input_tokens=limit_tokens)
    )
    assert result_tools == []
    assert prompt_bytes(prompt) < limit_tokens * 3
    parsed = json.loads(counts_msg["content"])
    assert parsed["total"] == 60
    assert parsed["partial"] is True
    assert prompt[-1] == _COUNTS_ONLY_INVENTORY


def test_empty_counts_overflow_compacts_without_unread_summary_notice():
    tools = [{"name": "memory_inventory"}]
    user_msg = {"role": "user", "content": "统计当前记忆"}
    prompt = [
        {"role": "system", "content": "系统说明：" + "明" * 800},
        {"role": "user", "content": _MATERIALS_PREFIX + '{"sources": [], "documents": []}'},
        user_msg,
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
    ]
    initial_size = prompt_bytes(prompt[:3])
    budget = _InventoryBudget(user_msg)
    counts_msg = _record_counts(budget, prompt, {"total": 0, "by_owner": {}})

    limit_tokens = (initial_size + 4) // 3 + 1
    assert (
        budget.turn_tools(
            prompt, tools, _execution(max_model_calls=8, max_input_tokens=limit_tokens)
        )
        == []
    )
    assert prompt_bytes(prompt) < limit_tokens * 3
    assert json.loads(counts_msg["content"]) == {"total": 0, "by_owner": {}}
    assert prompt[-1] is counts_msg


def test_compact_system_preserves_template_instruction_and_csv_requirement():
    tools = [{"name": "memory_inventory"}]
    template = {"instruction": "按发布的检查项逐条列出完成状态与风险。"}
    user_msg = {"role": "user", "content": "统计并按模板输出"}
    prompt = [
        {"role": "system", "content": "系统说明：" + "明" * 1000 + "\n" + template["instruction"]},
        {"role": "user", "content": _MATERIALS_PREFIX + '{"sources": [], "documents": []}'},
        user_msg,
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
    ]
    initial_size = prompt_bytes(prompt[:3])
    budget = _InventoryBudget(
        user_msg,
        compact_system=compact_conversation_instruction(template=template, output_format="csv"),
    )
    _record_counts(budget, prompt, {"total": 2, "by_owner": {"user:u": 2}})

    limit_tokens = (initial_size + 4) // 3 + 1
    assert (
        budget.turn_tools(
            prompt, tools, _execution(max_model_calls=2, max_input_tokens=limit_tokens)
        )
        == []
    )
    assert prompt_bytes(prompt) < limit_tokens * 3
    assert template["instruction"] in prompt[0]["content"]
    assert "输出带表头的 CSV 正文。" in prompt[0]["content"]
    assert prompt[-1] == _COUNTS_ONLY_INVENTORY
