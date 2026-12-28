"""Conversation orchestration and model-tool turns."""

from __future__ import annotations

import json

from memorybot.actions import action_tools, list_schedules, managed_tool
from memorybot.conversation_context import ConversationContext
from memorybot.conversation_result import ConversationResult
from memorybot.execution import prompt_bytes
from memorybot.gateway import READ_TOOLS
from memorybot.models import BotError
from memorybot.prompts import compact_conversation_instruction, conversation_instruction
from memorybot.templates import TemplateRegistry

_MATERIALS_PREFIX = "以下是本轮可参考的资料与来源：\n"
_PARTIAL_INVENTORY = {
    "role": "system",
    "content": "本轮只读取了部分记忆摘要。根据已读记录作答，并明确覆盖范围。",
}
_COUNTS_ONLY_INVENTORY = {
    "role": "system",
    "content": "本轮已获取记忆数量统计，未读取记忆摘要。根据已有回执作答；涉及内容概括时，明确说明未读取摘要及覆盖范围。",
}


def _trim_json_list(message, key, remaining, *, prefix=""):
    """Pop trailing items from a JSON list field inside message['content'] until it fits."""
    raw = message.get("content")
    if not isinstance(raw, str) or not raw.startswith(prefix):
        return remaining
    try:
        payload = json.loads(raw[len(prefix) :])
    except json.JSONDecodeError:
        return remaining
    items = payload.get(key)
    if not isinstance(items, list) or (not items and key != "entries"):
        return remaining
    remaining += prompt_bytes([message])
    updated = (
        {"entries": list(items), "partial": True}
        if key == "entries"
        else {**payload, key: list(items), "partial": True}
    )
    while True:
        content = prefix + json.dumps(updated, ensure_ascii=False)
        size = len(content.encode("utf-8"))
        if size <= remaining or not updated[key]:
            break
        updated[key].pop()
    message["content"] = content
    return remaining - size


def _trim_counts_message(message, remaining):
    """Preserve total while trimming oversized by_owner maps from a counts receipt."""
    try:
        payload = json.loads(message["content"])
    except (TypeError, json.JSONDecodeError):
        return remaining
    if type(payload.get("total")) is not int:
        return remaining
    remaining += prompt_bytes([message])
    by_owner = dict(payload.get("by_owner") or {})
    updated = {"total": payload["total"], "by_owner": by_owner, "partial": True}
    while True:
        content = json.dumps(updated, ensure_ascii=False)
        size = len(content.encode("utf-8"))
        if size <= remaining or not by_owner:
            break
        by_owner.popitem()
    if size > remaining:
        content = json.dumps({"total": payload["total"], "partial": True}, ensure_ascii=False)
        size = len(content.encode("utf-8"))
    message["content"] = content
    return remaining - size


class _InventoryBudget:
    """Tracks memory_inventory receipts and fits the final no-tools turn into budget."""

    def __init__(self, current_user=None, *, compact_system=None):
        self.current_user = current_user
        self.compact_system = compact_system or compact_conversation_instruction(
            template=None, output_format=None
        )
        self.pages = []
        self.count_messages = []
        self.counts_total = None
        self.pending_page = False

    @property
    def active(self):
        return bool(self.pages) or self.counts_total is not None

    def record_skipped(self, call):
        if (
            call["tool"] == "memory_inventory"
            and isinstance(call.get("input"), dict)
            and call["input"].get("view") == "summaries"
        ):
            self.pending_page = True

    def record_result(self, call, tool_result, message):
        if call["tool"] != "memory_inventory":
            return
        if "entries" in tool_result:
            self.pages.append(message)
            self.pending_page = bool(tool_result["next_after_uri"])
        elif type(tool_result.get("total")) is int and isinstance(
            tool_result.get("by_owner"), dict
        ):
            self.count_messages.append(message)
            self.counts_total = tool_result["total"]

    def _fit_prompt(self, prompt, token_limit, notice):
        """Shrink prompt sections in priority order so the final inventory answer fits."""
        limit_bytes = token_limit * 3 - 1
        reserve = (
            prompt_bytes([notice])
            if notice is not None and (not prompt or prompt[-1] != notice)
            else 0
        )
        if limit_bytes <= reserve:
            reserve = 0
        remaining = limit_bytes - prompt_bytes(prompt) - reserve
        if remaining >= 0:
            return False
        for message in reversed(self.pages):
            remaining = _trim_json_list(message, "entries", remaining)
            if remaining >= 0:
                return True
        user_idx = next((i for i, row in enumerate(prompt) if row is self.current_user), -1)
        while remaining < 0 and user_idx > 2:
            drop = (
                2
                if user_idx > 3
                and prompt[2].get("role") == "user"
                and prompt[3].get("role") == "assistant"
                else 1
            )
            for _ in range(drop):
                remaining += prompt_bytes([prompt.pop(2)])
                user_idx -= 1
        if remaining >= 0:
            return True
        for message in prompt[user_idx + 1 :]:
            if (
                message.get("role") == "assistant"
                and message.get("tool_calls")
                and message.get("content")
            ):
                remaining += prompt_bytes([message]) - len(b"None")
                message["content"] = None
                if remaining >= 0:
                    return True
        if prompt and prompt[0].get("role") == "system":
            old_size = prompt_bytes([prompt[0]])
            new_size = len(self.compact_system.encode("utf-8"))
            if new_size < old_size:
                prompt[0]["content"] = self.compact_system
                remaining += old_size - new_size
                if remaining >= 0:
                    return True
        if len(prompt) > 1 and str(prompt[1].get("content", "")).startswith(_MATERIALS_PREFIX):
            for field in ("documents", "sources"):
                remaining = _trim_json_list(prompt[1], field, remaining, prefix=_MATERIALS_PREFIX)
                if remaining >= 0:
                    return True
            if remaining < 0:
                remaining += prompt_bytes([prompt.pop(1)])
                if user_idx > 1:
                    user_idx -= 1
                if remaining >= 0:
                    return True
        protected = {id(row) for row in self.pages} | {id(row) for row in self.count_messages}
        for message in reversed(prompt[user_idx + 1 :]):
            if message.get("role") == "tool" and id(message) not in protected:
                remaining = _trim_json_list(message, "sources", remaining)
                if remaining >= 0:
                    return True
        for message in reversed(self.count_messages):
            remaining = _trim_counts_message(message, remaining)
            if remaining >= 0:
                return True
        return True

    def turn_tools(self, prompt, available_tools, execution):
        if not self.active:
            return available_tools
        token_limit = execution.config.max_input_tokens
        overflow_notice = (
            _PARTIAL_INVENTORY
            if self.pages
            else _COUNTS_ONLY_INVENTORY
            if (self.counts_total or 0) > 0
            else None
        )
        trimmed = self._fit_prompt(prompt, token_limit, overflow_notice)
        exhausted = (
            trimmed
            or execution.model_count + 1 >= execution.config.max_model_calls
            or execution.tool_count >= execution.config.max_tool_calls
        )
        if not exhausted:
            return available_tools
        notice = None if self.pages and not (trimmed or self.pending_page) else overflow_notice
        if (
            notice is not None
            and (not prompt or prompt[-1] != notice)
            and prompt_bytes(prompt) + prompt_bytes([notice]) < token_limit * 3
        ):
            prompt.append(notice)
        return []


class ChatRun:
    def __init__(self, execution):
        self.execution = execution
        self.context = ConversationContext(execution)

    def run(self):
        self.context.load()
        text, csv_body, memory_action_used, stream_result = self.generate()
        ConversationResult(self.execution, self.context).publish(
            text, csv_body, memory_action_used, stream_result
        )

    def generate(self):
        execution = self.execution
        deterministic = execution.step(
            (
                "tool"
                if self.context.template.get("executor", self.context.template.get("id"))
                == "csv_summary"
                else "retrieve"
            ),
            {"template": self.context.template},
            lambda value, *_: {
                "value": TemplateRegistry.execute_frozen(value["template"], self.context.documents)
            },
        )["value"]
        # Scope management tools to the user's current direct request.
        managed_actions, managed_tools = (
            action_tools(self.context.data.get("text", ""))
            if not self.context.template_id and (not execution.task.get("schedule_id"))
            else ({}, [])
        )
        memory_action_used = False
        handbook = self.context.template_id == "handbook"
        if handbook:
            from memorybot.handbook import build_handbook

            text, csv_body = (
                build_handbook(
                    execution,
                    self.context.documents,
                    self.context.template,
                    self.context.document_citations,
                ),
                None,
            )
        elif deterministic:
            text, csv_body = (deterministic["text"], deterministic.get("csv"))
            if self.context.document_citations:
                text += "\n\n来源：" + " ".join(
                    dict.fromkeys(
                        f"[{row['citation_id']}]" for row in self.context.document_citations
                    )
                )
        else:
            text, csv_body, memory_action_used = self.generate_with_tools(
                managed_actions, managed_tools
            )
        return (text, csv_body, memory_action_used, bool(deterministic or handbook))

    def build_prompt(self, managed_actions, managed_tools, allowed_tools):
        execution = self.execution
        instruction = conversation_instruction(
            execution.config,
            managed_tools=managed_tools,
            allowed_tools=allowed_tools,
            template=self.context.template,
            output_format=self.context.data.get("output_format"),
        )
        materials = [{"title": row["name"], "text": row["text"]} for row in self.context.documents]
        prompt = [
            {"role": "system", "content": instruction},
            {
                "role": "user",
                "content": _MATERIALS_PREFIX
                + json.dumps(
                    {"sources": self.context.sources, "documents": materials}, ensure_ascii=False
                ),
            },
            *self.context.retrieved["messages"],
        ]
        if "update_schedule" in managed_actions:
            schedule_snapshot = execution.step(
                "retrieve",
                {"session_id": self.context.session["session_id"], "object": "schedules"},
                lambda value, *_: {
                    "schedules": [
                        {
                            key: row[key]
                            for key in (
                                "schedule_id",
                                "name",
                                "rule",
                                "timezone",
                                "state",
                                "revision",
                            )
                        }
                        for row in execution.rows(
                            "bot_schedule", {"session_id": value["session_id"]}, limit=50
                        )
                    ]
                },
            )
            prompt.insert(
                -1,
                {
                    "role": "user",
                    "content": "已有计划：" + json.dumps(schedule_snapshot, ensure_ascii=False),
                },
            )
        return prompt

    def generate_with_tools(self, managed_actions, managed_tools):
        execution = self.execution
        allowed_tools = (
            self.context.execution_scope["tool_names"]
            if self.context.template_id
            else ["search_memory", "read_memory", "memory_inventory", "list_schedules"]
        )
        available_tools = [
            tool for tool in READ_TOOLS if tool["name"] in allowed_tools
        ] + managed_tools
        prompt = self.build_prompt(managed_actions, managed_tools, allowed_tools)
        memory_action_used = False
        if execution.task["attempt"] > 1:
            execution.event(
                "answer.reset",
                {
                    "attempt": execution.task["attempt"],
                    "replaced_attempt": execution.task["attempt"] - 1,
                },
            )
        inventory = _InventoryBudget(
            prompt[-1],
            compact_system=compact_conversation_instruction(
                template=self.context.template,
                output_format=self.context.data.get("output_format"),
            ),
        )
        while True:
            tools = inventory.turn_tools(prompt, available_tools, execution)
            model_result = execution.model(prompt, tools=tools)
            if not model_result["calls"]:
                text, csv_body = (model_result["text"], None)
                break
            for index, call in enumerate(model_result["calls"]):
                call["id"] = (
                    call.get("id") or f"call_{execution.task['task_id']}_{execution.number}_{index}"
                )
            # Keep the full call list so each tool reply resolves its tool_call_id.
            prompt.append(
                {
                    "role": "assistant",
                    "content": model_result["text"] or None,
                    "tool_calls": [
                        {
                            "id": call["id"],
                            "type": "function",
                            "function": {
                                "name": call["tool"],
                                "arguments": json.dumps(call["input"], ensure_ascii=False),
                            },
                        }
                        for call in model_result["calls"]
                    ],
                }
            )
            for call in model_result["calls"]:
                if call["tool"] not in allowed_tools and call["tool"] not in managed_actions:
                    raise ValueError("工具超出模板权限")
                if inventory.active and execution.tool_count >= execution.config.max_tool_calls:
                    prompt.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": '{"status":"skipped","reason":"tool_call_limit"}',
                        }
                    )
                    inventory.record_skipped(call)
                    continue
                execution.tool_count += 1
                if execution.tool_count > execution.config.max_tool_calls:
                    raise BotError("BUDGET_EXHAUSTED", "达到工具调用次数上限")
                if call["tool"] in managed_actions:
                    tool_result = execution.step(
                        "tool",
                        call,
                        lambda value, op, waiting, tx: managed_tool(
                            execution, value, op, waiting, tx, managed_actions
                        ),
                        atomic=True,
                    )
                    memory_action_used = memory_action_used or call["tool"] == "memory_action"
                else:
                    tool_result = execution.step(
                        "tool",
                        call,
                        lambda value, *_: (
                            list_schedules(execution)
                            if value["tool"] == "list_schedules"
                            else execution.gateway.tool(
                                execution.task,
                                value["tool"],
                                value["input"],
                                self.context.execution_scope,
                                self.context.excluded,
                            )
                        ),
                    )
                if call["tool"] == "memory_inventory" and "entries" in tool_result:
                    tool_result = {
                        **tool_result,
                        "entries": self.context.register_inventory_entries(tool_result["entries"]),
                    }
                if "sources" in tool_result:
                    tool_result = {
                        **tool_result,
                        "sources": self.context.register_sources(tool_result["sources"]),
                    }
                prompt.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": json.dumps(tool_result, ensure_ascii=False),
                    }
                )
                inventory.record_result(call, tool_result, prompt[-1])
        return (text, csv_body, memory_action_used)
