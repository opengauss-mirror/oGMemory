# oGMemory Documentation

English | [中文](README_zh.md)

**oGMemory** is a context lifecycle and long-term memory infrastructure for AI Agents—combining schema-driven extraction, Dreaming background consolidation, L0/L1/L2 hierarchical & hybrid BM25 retrieval, multi-tenant RBAC, skill sedimentation, code & document resources, Team Shared Spaces, Memory Viewer, and memoryBot.

```mermaid
flowchart LR
    START["1. Getting Started & Config<br/>Quickstart · YAML & Env"] --> GUIDE["2. Feature Usage Guides<br/>9 Domain Playbooks · Feature Overview"]
    START --> ARCH["3. Software Architecture<br/>13-Domain Overview · 10 Design Specs"]
    START --> DEPLOY["4. Deployment & Operations<br/>Local · Compose · ARM64 · Ops"]
    DEPLOY --> INTEG["5. External Integrations<br/>Agents · Databases & Backends · APIs"]
    INTEG --> TEST["6. E2E Testing & Benchmarks<br/>Suite Index · Memory Eval · Reports"]
```

---

## Quick Paths by Role

| Your Role | Recommended Reading Path |
| --- | --- |
| **Agent / App Developer** | [Quickstart](QUICKSTART.md) → [Feature Usage Guides](guides/README.md) → [AI Agent Integrations](integrations/agents/README.md) → [APIs & Protocols](integrations/apis/README.md) |
| **Platform / SRE Engineer** | [Deployment & Operations Hub](deployment/README.md) → [Databases & Backends](integrations/backends/README.md) → [Configuration Reference](OGMEMORY_ENV_en.md) → [Operations Guide](deployment/deployment_operations_guide_en.md) |
| **Team Admin / Power User** | [Feature Usage Guides](guides/README.md) → [Feature Overview](features_en.md) → [Memory Viewer & memoryBot](features_en.md#interactive-workspaces-memory-viewer--memorybot) |
| **Architect / Contributor** | [Software Architecture & Design](architecture/README.md) → [Repository Layout](architecture/repository-layout.md) → [E2E Testing & Evaluation](testing/README.md) |

---

## 1. Getting Started & Configuration

Everything needed to install oGMemory, launch locally, and configure LLM, Embedding, storage, retrieval, and optional subsystems.

| Document | Description |
| --- | --- |
| [Quickstart Guide](QUICKSTART.md) · [中文](QUICKSTART_zh.md) | Local setup with `ogmem onboard`, end-to-end `after_turn` → `compose` verification, Memory Viewer, and complete `ogmem` CLI reference. |
| [Configuration Reference](OGMEMORY_ENV_en.md) · [中文](OGMEMORY_ENV.md) | Exhaustive YAML & `OGMEM_*` environment reference, `pyproject.toml` extras, openGauss 7.0.0-RC2/RC3/LTS compatibility matrix, CacheFS & PathLock pointers, and tuning knobs. |
| [`config/ogmem.reference.yaml`](../config/ogmem.reference.yaml) | Single commented YAML template shared by local and container deployments. |
| [Config Directory Guide](../config/README.md) | Reference files layout, hierarchical retrieval precedence, and AGFS/operator templates. |

---

## 2. Feature Usage Guides (`guides/`)

Domain-focused operational guides organized by prerequisites, configuration, end-to-end procedures, verification criteria, and troubleshooting:

| Document | Description |
| --- | --- |
| [Feature Usage Guides Hub](guides/README.md) · [中文](guides/README_zh.md) | Index across all 9 capability domains: memory lifecycle, retrieval & context governance, skills & agent memory, graphs & scenes, code & knowledge bases, multimodal & M3, multi-tenant RBAC & Team Shared Spaces, Memory Credits billing & quotas, and Memory Viewer / memoryBot. |
| [Feature Overview & Reference](features_en.md) · [中文](features.md) | Consolidated single-page feature reference across all capabilities and interactive workbenches. |

---

## 3. Software Architecture (`architecture/`)

Dedicated engineering design specifications in `docs/architecture/`.

| Document | Description |
| --- | --- |
| [Software Architecture & Design Hub](architecture/README.md) · [中文](architecture/README_zh.md) | 13-domain system architecture overview and index to all subsystem design specs: [Repository Layout](architecture/repository-layout.md), [Memory Pipeline](architecture/memory-pipeline.md), [Dreaming](architecture/dreaming.md), [Storage & CacheFS](architecture/storage-and-cache.md), [Database Tenant Isolation](architecture/tenant-isolation.md), [Context & Skills](architecture/context-and-skills.md), [Graphs & Scene](architecture/graph-and-scene.md), [Knowledge & Code](architecture/knowledge-and-code.md), [Multimodal & M3](architecture/multimodal-and-m3.md), [Team Spaces & memoryBot](architecture/workspaces-and-spaces.md). |

---

## 4. Deployment & Operations (`deployment/`)

Production topologies, container builds, bare-metal & ARM64 quickstarts, and Day-2 operations.

| Document | Description |
| --- | --- |
| [Deployment & Operations Hub](deployment/README.md) · [中文](deployment/README_zh.md) | Runtime topology, Storage × Vector × Lexical compatibility matrix, port boundaries (`:8090` / `:8091`), and RBAC bootstrap. |
| [Deployment Entry](deployment.md) | Quick decision table across Compose, ARM64, source, and custom image deployments. |
| [Docker Build & Deployment Guide](deployment/docker_deployment_guide_en.md) · [中文](deployment/docker_deployment_guide.md) | Multi-target Dockerfiles, build args, container architecture, and troubleshooting. |
| [Production Operations Guide](deployment/deployment_operations_guide_en.md) · [中文](deployment/deployment_operations_guide.md) | Health checks, logging, AGFS CacheFS observability & rollback, security hardening, upgrades, and recovery. |
| [OpenClaw Source Deployment](deployment/openclaw_context_engine_quickstart.md) · [中文](deployment/openclaw_context_engine_quickstart_zh.md) | Running OpenClaw and oGMemory Context Engine directly on Linux without Docker. |
| [Production Compose Stack (ZH)](../deploy/compose/README_zh.md) | Multi-container openGauss, oGMemory HTTP/MCP, and AGFS deployment. |
| [ARM64 Quickstart Stack (ZH)](../deploy/user-quickstart/README_zh.md) | Four-container ARM64 deployment with OpenClaw CE and MCP. |
| [openGauss Container Setup (ZH)](../deploy/ogmem_opengauss_deploy.md) | Step-by-step openGauss + oGMemory deployment tutorial. |
| [Agent Tool & Experience Memory Deployment (ZH)](../deploy/agent-memory.md) | Enabling and operating trace-derived Agent Memory (`agent_memory.enabled`). |

---

## 5. External Integrations (`integrations/`)

Visit the [Integrations Hub](integrations/README.md) ([中文](integrations/README_zh.md)) organized into three focused categories:

### 5.1 AI Agent Clients & Host Plugins (`integrations/agents/`)

| Document | Description |
| --- | --- |
| [AI Agent Integrations Hub](integrations/agents/README.md) · [中文](integrations/agents/README_zh.md) | Full capability & lifecycle matrix across all 10 adapters. |
| [Plugin Configuration Export](integrations/agents/plugin-config_en.md) · [中文](integrations/agents/plugin-config.md) | Export ready-to-apply client configs using `ogmem onboard --mode plugin`. |
| [Portable Agent Plugin](integrations/agents/agent-plugins_en.md) · [中文](integrations/agents/agent-plugins.md) | Zero-dependency Node.js stdio MCP proxy and bundled memory skill. |
| **8 Native Host Plugins** | [OpenClaw](integrations/agents/openclaw_en.md) ([ZH](integrations/agents/openclaw.md)) · [Claude Code](integrations/agents/claude-code_en.md) ([ZH](integrations/agents/claude-code.md)) · [Codex](integrations/agents/codex_en.md) ([ZH](integrations/agents/codex.md)) · [ZCode](integrations/agents/zcode_en.md) ([ZH](integrations/agents/zcode.md)) · [OpenCode (ZH)](integrations/agents/opencode.md) · [DeepSeek Harness (ZH)](integrations/agents/deepseek-harness.md) · [Hermes Agent (ZH)](integrations/agents/hermes.md) · [QwenPaw (ZH)](integrations/agents/qwenpaw.md) |

### 5.2 Databases, External Backends & Decision Models (`integrations/backends/`)

| Document | Description |
| --- | --- |
| [Databases & Backends Hub](integrations/backends/README.md) · [中文](integrations/backends/README_zh.md) | Storage × Vector × Lexical compatibility matrix and vector-free selection. |
| [openGauss & PostgreSQL](integrations/backends/opengauss-postgres_en.md) · [中文](integrations/backends/opengauss-postgres.md) | Canonical SQL storage, HNSW vectors, and openGauss native BM25 (7.0.0-RC2 / RC3 / LTS). |
| [Milvus 2.6 External Vector Store](integrations/backends/milvus_en.md) · [中文](integrations/backends/milvus.md) | External Milvus 2.6 cluster configuration via `pymilvus`. |
| [RAGFlow External Knowledge Base](integrations/backends/ragflow_en.md) · [中文](integrations/backends/ragflow.md) | External document parsing, personal/shared KB ACLs, and SQL CAS document replacement. |
| [Redis & DynamicProvider (CacheFS / PathLock)](integrations/backends/cachefs-redis_en.md) · [中文](integrations/backends/cachefs-redis.md) | AGFS read-through caching via Redis or C ABI v1 dynamic libraries plus optional cache-backed path locks. |
| [Jev-Compatible Decision Models](integrations/backends/decision-models.md) · [中文](integrations/backends/decision-models_zh.md) | Protocol, switches and troubleshooting. See [reranking and passage selection design](architecture/decision-retrieval.md). |

### 5.3 APIs, Protocols & Python Frameworks (`integrations/apis/`)

| Document | Description |
| --- | --- |
| [APIs, Protocols & Frameworks Hub](integrations/apis/README.md) · [中文](integrations/apis/README_zh.md) | Decision guide across HTTP REST, MCP Server, Python SDK, and LangChain Deep Agents middleware. |
| [HTTP REST API Reference](integrations/apis/http-rest_en.md) · [中文](integrations/apis/http-rest.md) | Complete contract for 80+ endpoints (`/compose`, `/after_turn`, `/compact`, `/memories/*`, `/knowledge-bases`, `/scenes`, `/bot`, `/admin`). |
| [MCP Server Reference](integrations/apis/mcp_en.md) · [中文](integrations/apis/mcp.md) | stdio, Streamable HTTP (`/mcp`), and SSE transports; 19 tools and 10 resource URI templates. |
| [MCP Protocol Compatibility](integrations/apis/mcp-protocol-compatibility.md) · [中文](integrations/apis/mcp-protocol-compatibility_zh.md) | Dual-generation MCP Python SDK 2.x support (`2024-11-05` – `2026-07-28`). |
| [Python API Reference](integrations/apis/python-api_en.md) · [中文](integrations/apis/python-api.md) | In-process usage of `MemoryService`, `MemoryWriteAPI`, and `ReadAPI`. |
| [LangChain Deep Agents Middleware (ZH)](integrations/apis/deepagents.md) | In-process Python `OGMemoryMiddleware` for `create_deep_agent` (`plugins.deepagents`). |

---

## 6. E2E Testing & Benchmarks (`testing/`)

End-to-end verification suites, multi-host memory evaluation (`ingest → qa → judge → stat`), browser UI acceptance, and operational scripts.

| Document | Description |
| --- | --- |
| [E2E Testing & Memory Evaluation Guide](testing/README.md) · [中文](testing/README_zh.md) | Complete `tests/e2e/` catalog: HTTP lifecycle, 1000-turn soak, concurrency/perf, plugin/RAGFlow smoke tests, multi-host LoCoMo & custom-dataset eval, and Team Spaces browser acceptance. |
| [tau2-bench Report & Run Manifest](benchmarks/tau2-bench/README.md) | Paired OpenClaw CE evaluation report, [results.json](benchmarks/tau2-bench/results.json), and [manifest.json](benchmarks/tau2-bench/manifest.json). |
| [Scripts & Tooling Reference](../scripts/README.md) | Local launchers, deployment verification, standalone CV service, BEAM/M3 runners, and maintenance scripts. |
