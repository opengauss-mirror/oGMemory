# AI Agent 客户端与宿主插件接入总览

[外部集成总览](../README_zh.md) · [English](README.md) | 中文

通过 **9 个原生客户端插件**或跨客户端**通用 Agent Plugin**，将独立编程助手与 Agent 运行时接入 oGMemory。如需在 Python 代码中接入 LangChain Deep Agents 框架中间件，请见 [API、协议与开发框架总览](../apis/README_zh.md)。

> **一键导出配置**：运行 `ogmem onboard --mode plugin` 即可为已安装的 Agent 生成可直接合并的配置文件，客户端无需安装数据库或模型依赖。详见[Agent 接入配置生成](plugin-config.md)。

---

## 1. 选型决策流程

```mermaid
flowchart TD
    Start["为 AI Agent 接入 oGMemory"] --> Q1{"是否使用受支持的独立 Agent 客户端？"}
    Q1 -->|是| Q2{"需要自动召回？写回与 Trace 能力见下表"}
    Q2 -->|是| Native["使用原生宿主插件<br/>OpenClaw · Claude Code · Codex · ZCode · Antigravity<br/>OpenCode · DSH · Hermes · QwenPaw"]
    Q2 -->|"否（仅需模型按需调用）"| Portable["使用通用 Agent Plugin<br/>(stdio MCP 代理 + 内置 Skill)"]
    Q1 -->|否| Q3{"Python 框架或自研应用？"}
    Q3 -->|"LangChain Deep Agents"| DA["Deep Agents 中间件<br/>(../apis/deepagents.md)"]
    Q3 -->|"MCP / REST / Python SDK"| APIs["API 与标准协议<br/>(../apis/README_zh.md)"]
```

---

## 2. Agent 能力与生命周期矩阵

| 宿主 / 插件 | 文档 | 集成机制 | 自动召回 | 自动写回 | 压缩接管 | Trace / Skill 能力 |
| --- | --- | --- | :---: | :---: | :---: | :---: |
| **通用 Agent Plugin** | [中文](agent-plugins.md) · [EN](agent-plugins_en.md) | Agent Plugins 1.0 stdio 代理 + `SKILL.md`（3 工具） | 模型按需（`ogm_query_memory`） | 模型按需（`ogm_write_memory`） | — | 随包 `ogmemory-memory` Skill |
| **OpenClaw** | [中文](openclaw.md) · [EN](openclaw_en.md) | Context Engine 插件（`og-memory-context-engine`） | `assemble`（`/prefetch` + `/compose`） | `ingest` + `afterTurn` | 两阶段接管（含失败上报） | 全量 Trace Hook + 工具结果外置化 |
| **Claude Code** | [中文](claude-code.md) · [EN](claude-code_en.md) | 原生 Hooks（`hooks.json`） | `UserPromptSubmit`（`/compose`） | `Stop`（后台）与 `PreCompact`（同步） | 压缩前同步刷新 | 本地 Trace spool + `Read`/`Bash` 过滤 + `/og-*` |
| **Codex** | [中文](codex.md) · [EN](codex_en.md) | 全 11 阶段生命周期 Hooks | `SessionStart`、`UserPromptSubmit`、`PreToolUse`、`SubagentStart` | `Stop`、`SubagentStop`、`SessionEnd` | `PreCompact` + `PostCompact` | 全 11 阶段 canonical Trace |
| **ZCode** | [中文](zcode.md) · [EN](zcode_en.md) | 原生 Hooks（`hooks.json`）+ 本地 SQLite 队列 | `SessionStart`、`UserPromptSubmit`（记忆 + Skill） | `Stop` 写回（本地队列 + `--resume-delivery`） | — | 全量 Trace 采集（工具、权限请求、失败） |
| **Antigravity** | [中文](antigravity.md) · [EN](antigravity_en.md) | Node.js 22+ Hooks | `PreInvocation(0)` | — | — | `SessionStart` |
| **OpenCode** | [中文](opencode.md) | OpenCode 生命周期 Hooks（1.15.11+） | `chat.message` + `system.transform` | 多边界 `/after_turn` 写回 | `experimental.session.compacting` 刷新 | 异步脱敏 canonical Trace |
| **DeepSeek Harness (DSH)** | [中文](deepseek-harness.md) | DSH 插件（`0.1.5-rc.2` 用 `0.1.1`；`0.2.1-rc.2` 用 `0.2.1`） | 回答前自动上下文注入 | 后台 `/after_turn` 写回队列 | — | 按会话持久化 Trace 队列；Web UI 与 Headless |
| **Hermes Agent** | [中文](hermes.md) | 原生 `MemoryProvider` | `prefetch`（`/compose`） | `sync_turn`（`/after_turn`） | 会话结束/切换/压缩同步 | 主动 `ogmemory_search` 与 `ogmemory_remember` 工具 |
| **QwenPaw** | [中文](qwenpaw.md) | 官方 `PluginApi` 与 AgentScope 中间件（2.1.x+） | 模型前 `/compose`（同轮工具循环复用） | 轮次后 `/after_turn` + `bootstrap` | 自动压缩与手动 `/compact` 钩子 | canonical Trace（`permission_request`、工具、轮次） |

---

## 3. 配置导出与关联参考

- **自动生成客户端配置**：[Agent 接入配置生成](plugin-config.md) 支持 `openclaw`、`claude-code`、`codex`、`zcode`、`antigravity`、`opencode`、`deepseek-harness`、`hermes`、`deepagents`、`agent-plugins` 及任意 MCP 目标。
- **对接自研接口或数据库？** 请前往 [API 与标准协议](../apis/README_zh.md) 或 [数据库与外部后端](../backends/README_zh.md)。
- **跨宿主端到端验证**：见 [端到端测试与记忆评测指南](../../testing/README_zh.md)。
