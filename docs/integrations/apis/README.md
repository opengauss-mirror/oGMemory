# APIs, Standard Protocols & Python Frameworks

[Integrations Hub](../README.md) · English | [中文](README_zh.md)

Integrate custom applications, multi-language platforms, MCP-compatible tools, or in-process Python frameworks directly with oGMemory.

---

## Protocol & Framework Comparison

| Integration | Guide | Transport / Entrypoint | Auth Model | Primary Capabilities | Best For |
| --- | --- | --- | --- | --- | --- |
| **HTTP REST API** | [EN](http-rest_en.md) · [中文](http-rest.md) | `http://<host>:8090/api/v1/*` (80+ routes) | `X-API-Key` / `Bearer` + identity headers | Full lifecycle (`/compose`, `/after_turn`, `/compact`), memories, knowledge bases, scenes, skills, shared spaces, RBAC admin, memoryBot | Cross-language services, web apps, and custom Agent platforms |
| **MCP Server** | [EN](mcp_en.md) · [中文](mcp.md) | stdio, Streamable HTTP (`/mcp`), SSE (19 tools, 10 `ogmemory://` URIs) | Authenticated transport context | Memory read/write/delete, 7 Skill tools, Code search/edit (`search-edit`), Team Shared Spaces, health & status | Any MCP-compatible IDE, desktop client, or Agent runtime |
| **MCP Compatibility** | [EN](mcp-protocol-compatibility.md) · [中文](mcp-protocol-compatibility_zh.md) | MCP Python SDK 2.x (`2024-11-05` – `2026-07-28`) | Stateless (`2026-07-28`) or sticky session (legacy) | Protocol negotiation & multi-worker routing requirements | Operations & client compatibility verification |
| **Python API** | [EN](python-api_en.md) · [中文](python-api.md) | In-process `MemoryService`, `MemoryWriteAPI`, `ReadAPI` | `RequestContext` | Direct in-process lifecycle, context assembly, search, compaction, and `ctx://` reads | Embedded Python Agents, data pipelines, and evaluation harnesses |
| **LangChain Deep Agents** | [中文](deepagents.md) | In-process Python `OGMemoryMiddleware` (`invoke`/`ainvoke`/`stream`/`astream`) | `X-API-Key` + `configurable.thread_id` | Pre-model `/compose` injection, post-turn `/after_turn` writeback, and `traceMessages` capture | Python LangChain / LangGraph Deep Agents applications |

---

## Related Hubs

- Connecting a ready-made AI Agent host? See [AI Agent Integrations](../agents/README.md).
- Connecting databases, vector stores, knowledge bases, or caches? See [Databases & External Backends](../backends/README.md).
