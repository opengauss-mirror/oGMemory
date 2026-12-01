# Claude Code 对接指南

[外部集成总览](../README_zh.md) · [Agent 插件目录](README_zh.md) · [English](claude-code_en.md) | 中文

## 1. 前置条件与安装

- oGMemory HTTP 服务可访问（`curl -fsS http://127.0.0.1:8090/api/v1/health`）
- Python 3 可用（插件 Hook 仅依赖标准库）
- 支持插件与 Hooks 的 Claude Code

Marketplace 安装：

```text
/plugin marketplace add https://gitcode.com/opengauss/oGMemory.git#dev
/plugin install og-memory@og-memory
/reload-plugins
```

源码开发加载：

```bash
claude --plugin-dir ./plugins/claude-code --debug
```

## 2. 连接与配置

在启动 `claude` 的进程环境中设置（或通过 `ogmem onboard --mode plugin --agent claude-code` 导出可合并的 settings，见[接入配置生成](plugin-config.md)）：

```bash
export OG_MEMORY_URL='http://127.0.0.1:8090'
export OG_MEMORY_ACCOUNT_ID='acct-1'
export OG_MEMORY_USER_ID='user-1'
export OG_MEMORY_AGENT_ID='claude-code'
export OG_AUTH_API_KEY='<tenant-key>'
export OGMEM_TRACE_CAPTURE_CONTENT='1'
```

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `OG_MEMORY_URL` | `http://localhost:8090` | HTTP API 基址，不含 `/api/v1` |
| `OG_MEMORY_ACCOUNT_ID` | `acct-demo` | `accountId`（兼容 `OG_ACCOUNT_ID`） |
| `OG_MEMORY_USER_ID` | `u-claude` | `userId`（兼容 `OG_USER_ID`） |
| `OG_MEMORY_AGENT_ID` | `claude-code` | `agentId`（兼容 `OG_AGENT_ID`） |
| `OG_AUTH_API_KEY` | 空 | oGMemory 租户 Key（非模型 Key）；非空时发送 `X-API-Key`、`X-Account-ID`、`X-User-ID` |
| `OGMEM_AUTO_CAPTURE` | `true` | 控制自动 transcript 写回与副作用工具消息补录；关闭后不创建/推进 `.ingest-offset`，Trace 仍继续上传 |
| `OGMEM_AUTO_RECALL` | `true` | 控制 `UserPromptSubmit` 自动 compose 与上下文注入 |
| `OGMEM_TRACE_CAPTURE_CONTENT` | `1` | `0`/`false`/`no`/`off` 时 Trace 仅保留事件结构和元数据 |
| `OGMEM_CODE_MEMORY_ONLY` | `false` | 为 `true` 时优先禁用通用 Trace 与会话持久化，仅保留代码记忆流程 |

连接配置优先读取显式 `OG_MEMORY_*` 变量，未设置字段才回退到可加载的 `OgMemConfig` 或默认值。布尔开关以 `1`/`true`/`yes`（忽略大小写与空白）为开启，其他显式值为关闭；修改后需重启 Claude Code。

## 3. 验证与跨会话体验

### 3.1 手动命令

- `/og-compose <关键词>`：调用 `/api/v1/compose` 返回完整检索上下文。
- `/og-add-history`：导入当前仓库历史对话到 `/api/v1/after_turn`（自动去重）。

### 3.2 运行验证与单元测试

```bash
pytest tests/unit/claude_plugin/test_plugin_scripts.py -q
```

1. `/plugins` 中可见 `og-memory`，`claude --debug` 日志出现 `[call_compose]`、`[call_after_turn]`、`[call_add_session_message]`。
2. `UserPromptSubmit` 触发 `/api/v1/compose`；`Stop` 触发 `/api/v1/after_turn` 且 transcript 目录生成 `.ingest-offset`。
3. 副作用工具执行后同一 session 出现 `role: "tool"`；新开会话或执行 `/og-compose <关键词>` 可命中已写入内容。

## 4. 生命周期与运行机制

### 4.1 Hook 映射（`plugins/claude-code/hooks/hooks.json`）

| Claude Code Hook | Matcher | 执行脚本 | oGMemory 调用 | 超时 |
| --- | --- | --- | --- | --- |
| `SessionStart` | — | `call_add_session_message.py` | Trace `session_start` | 5s |
| `UserPromptSubmit` | — | `call_add_session_message.py` | Trace `user_message` | 5s |
| `UserPromptSubmit` | — | `call_compose.py` | `POST /api/v1/compose`（返回 `additionalContext`） | 365s |
| `PreToolUse` | — | `call_add_session_message.py` | Trace `tool_start` | 5s |
| `PostToolUse` | — | `call_add_session_message.py` | Trace `tool_success`；副作用工具追加 session message | 10s |
| `PostToolUse` | `Read` | `call_filter_read.py` | `POST /api/v1/filter_read`（大文件读取结果有界过滤） | 15s |
| `PostToolUse` | `Bash` | `call_filter_bash.py` | `POST /api/v1/filter_bash`（大段 Bash 输出有界过滤） | 15s |
| `PostToolUseFailure` | — | `call_add_session_message.py` | Trace `tool_failure` | 5s |
| `Stop` | — | `call_add_session_message.py` | Trace `turn_end` | 5s |
| `Stop` | — | `stop_detach.sh` → `call_after_turn.py` | 后台 `POST /api/v1/after_turn` | 10s 派发 |
| `SubagentStop` | — | `call_add_session_message.py` | Trace `assistant_message` | 5s |
| `PreCompact` | — | `call_add_session_message.py` + `call_after_turn.py` | Trace `pre_compact` + 同步 `POST /api/v1/after_turn` | 5s + 600s |
| `SessionEnd` | — | `call_add_session_message.py` | Trace `session_end` | 5s |

Hook 定义见 [`plugins/claude-code/hooks/hooks.json`](../../../plugins/claude-code/hooks/hooks.json)。

### 4.2 自动召回、写回、工具过滤与 Trace

- **Prompt 前自动召回（`UserPromptSubmit`）**：读取 `prompt` 和 `session_id` 调用 `POST /api/v1/compose`，按序提取 `_ogmem: true` 消息、兼容字段及语义字段，并通过 `hookSpecificOutput.additionalContext` 注入；失败时 fail-open 不阻塞对话。
- **轮次结束后自动写回（`Stop` / `PreCompact`）**：`call_after_turn.py` 增量读取 Claude Code transcript JSONL（仅保留 `user`/`assistant` 文本块，跳过 `system`/`progress`/`file-history-snapshot`），只有 HTTP 成功后才推进同目录 `.ingest-offset` 侧车文件。`Stop` 使用后台分离进程防阻塞；`PreCompact` 同步等待防压缩丢数据。
- **副作用工具消息**：`Write`、`Edit`、`MultiEdit`、`Bash`、`NotebookEdit` 成功执行后将有界摘要写入 `POST /api/v1/sessions/<session-id>/messages`（`role: "tool"`）；`Read`/`Glob`/`Grep` 等只读工具不追加 session message。
- **Read / Bash 输出过滤**：当服务端开启 `features.tool_output_filter.enabled` 时，`PostToolUse` 钩子自动过滤超长 `Read`/`Bash` 输出；可通过 `ogm_read_memory(recover_original=true)` 或 `POST /api/v1/tool_output_original` 按 URI 恢复原文。
- **Trace 与本地 Spool**：向 `POST /api/v1/trace/events`（上限 64 KiB）上传前不可逆脱敏邮箱、手机号、证件号、IP、API Key、Cookie 及带凭据连接串；上传失败落入私有 spool 并在后续恢复，不阻塞主流程。

## 5. 故障排查与维护

- **Hook 未触发或配置未生效**：使用 `claude --debug` 启动查看 `[call_compose]`、`[call_after_turn]` 等日志，确认 `/plugins` 中已启用 `og-memory`；修改 `OG_MEMORY_*` 或 `OGMEM_*` 环境变量后须重启 Claude Code。
- **未写回或重复写回检查**：确认 `OGMEM_AUTO_CAPTURE` 未被设为关闭，检查 transcript 同目录 `.ingest-offset` 是否正常推进以及 `OG_AUTH_API_KEY` 与身份变量是否与服务端一致。
- **卸载插件**：

```text
/plugin uninstall og-memory@og-memory
/reload-plugins
```
