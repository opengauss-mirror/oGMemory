# API、标准协议与开发框架总览

[外部集成总览](../README_zh.md) · [English](README.md) | 中文

面向自研应用、跨语言业务平台、MCP 兼容客户端及 Python 框架流水线的标准编程接口与中间件。

---

## 协议与框架选型对比

| 协议 / 框架 | 文档 | 传输 / 入口 | 鉴权方式 | 核心能力覆盖 | 适用场景 |
| --- | --- | --- | --- | --- | --- |
| **HTTP REST API** | [中文](http-rest.md) · [EN](http-rest_en.md) | `http://<host>:8090/api/v1/*`（80+ 路由） | `X-API-Key` / `Bearer` + 身份请求头 | 完整对话生命周期（`/compose`、`/after_turn`、`/compact`）、记忆与知识库、场景、技能、团队空间、RBAC 管理、memoryBot | 跨语言服务、企业应用与自研 Agent 平台 |
| **MCP 服务端** | [中文](mcp.md) · [EN](mcp_en.md) | stdio、Streamable HTTP (`/mcp`)、SSE（19 工具、10 资源 URI） | 传输层鉴权上下文（禁止工具参数伪造身份） | 记忆读写删、7 个技能工具、代码检索/精确编辑（`search-edit`）、团队空间查询与系统状态 | 所有兼容 MCP 协议的 IDE、桌面客户端与 Agent 运行时 |
| **MCP 协议兼容性** | [中文](mcp-protocol-compatibility_zh.md) · [EN](mcp-protocol-compatibility.md) | MCP Python SDK 2.x（`2024-11-05` – `2026-07-28`） | 无状态（`2026-07-28`）或粘性会话（旧版） | 双代际协议协商与多 Worker 粘性路由要求 | 客户端兼容核对与多实例运维 |
| **Python API** | [中文](python-api.md) · [EN](python-api_en.md) | 进程内 `MemoryService`、`MemoryWriteAPI`、`ReadAPI` | `RequestContext` | 进程内直连生命周期、上下文组装、检索、两阶段压缩与 `ctx://` 读写 | Python 嵌入式 Agent、编排流水线与评测框架 |
| **LangChain Deep Agents** | [中文](deepagents.md) | 进程内 Python `OGMemoryMiddleware`（`invoke`/`ainvoke`/`stream`/`astream`） | `X-API-Key` + `configurable.thread_id` | 模型前 `/compose` 注入、轮次后 `/after_turn` 写回与 `traceMessages` 轨迹采集 | Python LangChain / LangGraph Deep Agents 应用 |

---

## 关联入口

- 接入现有 AI Agent 客户端？见 [AI Agent 客户端与框架接入总览](../agents/README_zh.md)。
- 对接数据库、向量库、知识库或缓存？见 [数据库与外部后端集成总览](../backends/README_zh.md)。
