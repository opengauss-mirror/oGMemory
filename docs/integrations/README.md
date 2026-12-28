# oGMemory Integrations Hub

[Documentation Hub](../README.md) · English | [中文](README_zh.md)

oGMemory separates external integrations into three categories: **AI Agent Clients & Host Plugins (`agents/`)**, **Databases, External Backends & Decision Models (`backends/`)**, and **APIs, Protocols & Python Frameworks (`apis/`)**.

```mermaid
flowchart LR
    subgraph Agents["1. AI Agent Clients (agents/)"]
        A1["8 Native Host Plugins<br/>OpenClaw · Claude Code · Codex · ZCode<br/>OpenCode · DSH · Hermes · QwenPaw"]
        A2["Portable Agent Plugin<br/>Agent Plugins 1.0 + Config Export"]
    end

    subgraph APIs["2. APIs, Protocols & Frameworks (apis/)"]
        P1["HTTP REST API<br/>80+ routes (/api/v1/*)"]
        P2["MCP Server<br/>stdio · Streamable HTTP · SSE"]
        P3["Python SDK & Frameworks<br/>MemoryService · Deep Agents Middleware"]
    end

    Core["oGMemory Runtime"]

    subgraph Backends["3. Databases & External Backends (backends/)"]
        B1["openGauss / PostgreSQL<br/>SQL · Vector · Native BM25"]
        B2["Milvus 2.6<br/>External Vector Database"]
        B3["RAGFlow<br/>External Knowledge Base"]
        B4["Redis / DynamicProvider & Jev<br/>CacheFS · PathLock · Decision Models"]
    end

    Agents --> Core
    APIs --> Core
    Core --> Backends
```

---

## 1. AI Agent Clients & Host Plugins (`agents/`)

Connect standalone coding assistants and agent runtimes with automatic context recall, turn writeback, compaction takeover, and execution trace capture.

- **Hub & Full Capability Matrix**: [AI Agent Integrations](agents/README.md) · [中文](agents/README_zh.md)
- **Quick Config Export**: [Plugin Configuration Export (`ogmem onboard --mode plugin`)](agents/plugin-config_en.md) · [中文](agents/plugin-config.md)
- **Cross-Client MCP Proxy**: [Portable Agent Plugin](agents/agent-plugins_en.md) · [中文](agents/agent-plugins.md)
- **Native Host Plugins (8 Clients)**:
  - [OpenClaw](agents/openclaw_en.md) ([中文](agents/openclaw.md)) · [Claude Code](agents/claude-code_en.md) ([中文](agents/claude-code.md)) · [Codex](agents/codex_en.md) ([中文](agents/codex.md)) · [ZCode](agents/zcode_en.md) ([中文](agents/zcode.md))
  - [OpenCode (ZH)](agents/opencode.md) · [DeepSeek Harness (ZH)](agents/deepseek-harness.md) · [Hermes Agent (ZH)](agents/hermes.md) · [QwenPaw (ZH)](agents/qwenpaw.md)

---

## 2. Databases, External Backends & Decision Models (`backends/`)

Plug oGMemory into external relational databases, vector databases, external knowledge bases, distributed caches/locks, and decision models.

- **Hub & Compatibility Matrix**: [Databases & External Backends](backends/README.md) · [中文](backends/README_zh.md)
- **Databases & Vector Stores**:
  - [openGauss & PostgreSQL (`sql` / `opengauss` vector / native BM25)](backends/opengauss-postgres_en.md) · [中文](backends/opengauss-postgres.md)
  - [Milvus 2.6 External Vector Database](backends/milvus_en.md) · [中文](backends/milvus.md)
- **Knowledge Base, Cache & Decision Models**:
  - [RAGFlow External Knowledge Base](backends/ragflow_en.md) · [中文](backends/ragflow.md)
  - [Redis & DynamicProvider (AGFS CacheFS & PathLock)](backends/cachefs-redis_en.md) · [中文](backends/cachefs-redis.md)
  - [Jev-Compatible Decision Models](backends/decision-models.md) · [中文](backends/decision-models_zh.md)

---

## 3. APIs, Standard Protocols & Python Frameworks (`apis/`)

Build custom Agents, multi-language services, or in-process Python pipelines directly against oGMemory.

- **Hub & Protocol Selection**: [APIs, Protocols & Frameworks](apis/README.md) · [中文](apis/README_zh.md)
- [HTTP REST API Reference (80+ routes)](apis/http-rest_en.md) · [中文](apis/http-rest.md)
- [MCP Server Reference (19 tools, 10 URI templates)](apis/mcp_en.md) · [中文](apis/mcp.md)
- [MCP Protocol Compatibility (`2024-11-05` – `2026-07-28`)](apis/mcp-protocol-compatibility.md) · [中文](apis/mcp-protocol-compatibility_zh.md)
- [Python API Reference (`MemoryService`, `MemoryWriteAPI`, `ReadAPI`)](apis/python-api_en.md) · [中文](apis/python-api.md)
- [LangChain Deep Agents Middleware (`OGMemoryMiddleware`, ZH)](apis/deepagents.md)

---

## 4. Shared Identity & Authentication Contract

All client and protocol integrations isolate memory using the same 4-tuple identity:

| Field | Scope |
| --- | --- |
| `accountId` | Tenant boundary |
| `userId` | User memory namespace |
| `agentId` | Agent namespace (must be authorized in the tenant when role control is enabled) |
| `sessionId` | Conversation session ID; reuse stably within one conversation and isolate across conversations |

When `auth.role_control_enabled: true`, include the authentication headers on HTTP REST and Streamable HTTP / SSE MCP requests:

```http
X-API-Key: <tenant-key>          # Or Authorization: Bearer <tenant-key>
X-Account-ID: <account-id>
X-User-ID: <user-id>
X-Agent-ID: <agent-id>           # Required by MCP, Skill, and Document routes; REST lifecycle routes also accept agentId in JSON
```

- Use HTTPS for non-loopback connections and inject API keys through environment variables rather than hardcoded config files.
- See [Configuration Reference](../OGMEMORY_ENV_en.md) for server-side configuration and [E2E Testing & Evaluation](../testing/README.md) for integration verification.
