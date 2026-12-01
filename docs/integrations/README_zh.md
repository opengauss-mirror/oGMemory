# oGMemory 外部集成总览

[文档中心](../README_zh.md) · [English](README.md) | 中文

oGMemory 将外部集成按职责划分为三个独立目录：**AI Agent 客户端与宿主插件（`agents/`）**、**数据库与外部后端（`backends/`）** 以及 **API、协议与 Python 框架（`apis/`）**。

```mermaid
flowchart LR
    subgraph Agents["1. AI Agent 客户端 (agents/)"]
        A1["8 大原生宿主插件<br/>OpenClaw · Claude Code · Codex · ZCode<br/>OpenCode · DSH · Hermes · QwenPaw"]
        A2["通用 Agent Plugin<br/>Agent Plugins 1.0 与配置导出"]
    end

    subgraph APIs["2. API、协议与开发框架 (apis/)"]
        P1["HTTP REST API<br/>80+ 服务端路由 (/api/v1/*)"]
        P2["MCP 服务端<br/>stdio · Streamable HTTP · SSE"]
        P3["Python SDK 与框架<br/>MemoryService · Deep Agents 中间件"]
    end

    Core["oGMemory 运行时"]

    subgraph Backends["3. 数据库与外部后端 (backends/)"]
        B1["openGauss / PostgreSQL<br/>SQL 主存 · 向量索引 · 原生 BM25"]
        B2["Milvus 2.6<br/>外部向量数据库"]
        B3["RAGFlow<br/>外部文档知识库"]
        B4["Redis / DynamicProvider 与 Jev<br/>CacheFS · PathLock · 决策模型"]
    end

    Agents --> Core
    APIs --> Core
    Core --> Backends
```

---

## 1. 对接 AI Agent 客户端与宿主插件（`agents/`）

为独立编程助手与 Agent 运行时提供自动上下文召回、对话轮次写回、上下文压缩接管与执行轨迹采集。

- **总览与能力矩阵**：[AI Agent 接入总览](agents/README_zh.md) · [English](agents/README.md)
- **一键导出配置**：[Agent 接入配置生成（`ogmem onboard --mode plugin`）](agents/plugin-config.md) · [EN](agents/plugin-config_en.md)
- **跨客户端通用代理**：[通用 Agent Plugin](agents/agent-plugins.md) · [EN](agents/agent-plugins_en.md)
- **8 大原生客户端插件**：
  - [OpenClaw](agents/openclaw.md)（[EN](agents/openclaw_en.md)） · [Claude Code](agents/claude-code.md)（[EN](agents/claude-code_en.md)） · [Codex](agents/codex.md)（[EN](agents/codex_en.md)） · [ZCode](agents/zcode.md)（[EN](agents/zcode_en.md)）
  - [OpenCode](agents/opencode.md) · [DeepSeek Harness (DSH)](agents/deepseek-harness.md) · [Hermes Agent](agents/hermes.md) · [QwenPaw](agents/qwenpaw.md)

---

## 2. 对接数据库、外部后端与决策模型（`backends/`）

将 oGMemory 接入关系型数据库、向量数据库、外部文档知识库、分布式缓存/锁后端与决策模型服务。

- **总览与兼容矩阵**：[数据库与外部后端集成总览](backends/README_zh.md) · [English](backends/README.md)
- **数据库与向量库**：
  - [openGauss 与 PostgreSQL（SQL 主存 / 向量 / 原生 BM25）](backends/opengauss-postgres.md) · [EN](backends/opengauss-postgres_en.md)
  - [Milvus 2.6 外部向量数据库](backends/milvus.md) · [EN](backends/milvus_en.md)
- **知识库、缓存与决策模型**：
  - [RAGFlow 外部知识库](backends/ragflow.md) · [EN](backends/ragflow_en.md)
  - [Redis 与 DynamicProvider（AGFS CacheFS / PathLock）](backends/cachefs-redis.md) · [EN](backends/cachefs-redis_en.md)
  - [Jev 兼容决策模型参考](backends/decision-models_zh.md) · [EN](backends/decision-models.md)

---

## 3. 对接 API、标准协议与 Python 框架（`apis/`）

面向自研应用、跨语言服务或 Python 框架流水线的标准编程接口与进程内中间件。

- **总览与协议选型**：[API、协议与开发框架总览](apis/README_zh.md) · [English](apis/README.md)
- [HTTP REST API 参考（80+ 路由）](apis/http-rest.md) · [EN](apis/http-rest_en.md)
- [MCP 服务端对接参考（19 工具、10 资源模板）](apis/mcp.md) · [EN](apis/mcp_en.md)
- [MCP 协议版本兼容性（`2024-11-05` – `2026-07-28`）](apis/mcp-protocol-compatibility_zh.md) · [EN](apis/mcp-protocol-compatibility.md)
- [Python API 参考（`MemoryService` / `MemoryWriteAPI` / `ReadAPI`）](apis/python-api.md) · [EN](apis/python-api_en.md)
- [LangChain Deep Agents 中间件（`OGMemoryMiddleware`）](apis/deepagents.md)

---

## 4. 共用四元组身份与鉴权头

所有客户端与协议接入均通过统一四元组身份实现多租户、多用户与多会话隔离：

| 字段 | 含义 |
| --- | --- |
| `accountId` | 租户边界 |
| `userId` | 用户记忆命名空间 |
| `agentId` | Agent 命名空间；开启角色控制时须为租户内已授权 Agent |
| `sessionId` | 会话 ID；同一会话稳定复用，跨会话严格隔离 |

启用角色控制（`auth.role_control_enabled: true`）后，HTTP REST 与 Streamable HTTP / SSE MCP 请求须携带：

```http
X-API-Key: <tenant-key>          # 或 Authorization: Bearer <tenant-key>
X-Account-ID: <account-id>
X-User-ID: <user-id>
X-Agent-ID: <agent-id>           # MCP、Skill 与文档资源接口必填；REST 生命周期接口亦可在请求体传 agentId
```

- 非本机连接请使用 HTTPS，并通过环境变量而非明文配置注入 API Key。
- 服务端配置字段见[配置参考](../OGMEMORY_ENV.md)，联调与端到端验证见[端到端测试与记忆评测指南](../testing/README_zh.md)。
