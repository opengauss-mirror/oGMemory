# oGMemory Documentation

English | [中文](README_zh.md)

**oGMemory** is a context lifecycle and long-term memory infrastructure for AI Agents—combining schema-driven extraction, Dreaming background consolidation, L0/L1/L2 hierarchical & hybrid BM25 retrieval, multi-tenant RBAC, skill sedimentation, code & document resources, Team Shared Spaces, Memory Viewer, and memoryBot.

```mermaid
flowchart LR
    START["1. Getting Started & Config<br/>Quickstart · YAML & Env · Decision Models"] --> ARCH["2. Architecture & Features<br/>Software Design Specs · Capabilities & UI"]
    START --> DEPLOY["3. Deployment & Operations<br/>Local · Compose · ARM64 · Migration · Ops"]
    DEPLOY --> INTEG["4. External Integrations<br/>Agents · Databases & Backends · APIs"]
    INTEG --> TEST["5. E2E Testing & Benchmarks<br/>Suite Index · Memory Eval · Browser UI"]
```

---

## Quick Paths by Role

| Your Role | Recommended Reading Path |
| --- | --- |
| **Agent / App Developer** | [Quickstart](QUICKSTART.md) → [AI Agent Integrations](integrations/agents/README.md) → [APIs & Protocols](integrations/apis/README.md) |
| **Platform / SRE Engineer** | [Deployment & Operations Hub](deployment/README.md) → [Databases & Backends](integrations/backends/README.md) → [Configuration Reference](OGMEMORY_ENV_en.md) → [Operations Guide](deployment/deployment_operations_guide_en.md) |
| **Team Admin / Power User** | [Features & Usage Guide](features_en.md) → [Team Shared Spaces](features_en.md#memory-sharing--access-control) → [Memory Viewer & memoryBot](features_en.md#interactive-workspaces-memory-viewer--memorybot) |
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

## 2. Software Architecture & Feature Guides

Dedicated engineering design specifications in `docs/architecture/` paired with a unified user-facing feature & workbench guide.

| Document | Description |
| --- | --- |
| [Software Architecture & Design Hub](architecture/README.md) · [中文](architecture/README_zh.md) | 13-domain system architecture overview and index to all subsystem design specs: [Repository Layout](architecture/repository-layout.md), [Memory Pipeline](architecture/memory-pipeline.md), [Dreaming](architecture/dreaming.md), [Storage & CacheFS](architecture/storage-and-cache.md), [Context & Skills](architecture/context-and-skills.md), [Graphs & Scene](architecture/graph-and-scene.md), [Knowledge & Code](architecture/knowledge-and-code.md), [Multimodal & M3](architecture/multimodal-and-m3.md), [Team Spaces & memoryBot](architecture/workspaces-and-spaces.md). |
| [Features & Usage Guide](features_en.md) · [中文](features.md) | Practical walkthroughs and verification workflows for memory write/recall/Dreaming/management, CacheFS, compaction & tool-result externalization, skills & agent memory, relation networks, Scene Memory, code understanding & editing, Knowledge Bases, multimodal memory, Team Shared Spaces, Memory Viewer, and memoryBot. |

---

## 3. Deployment & Operations

Production topologies, container builds, bare-metal & ARM64 quickstarts, Day-2 operations, and maintenance-window migration.

| Document | Description |
| --- | --- |
| [Deployment & Operations Hub](deployment/README.md) · [中文](deployment/README_zh.md) | Runtime topology, Storage × Vector × Lexical compatibility matrix, port boundaries (`:8090` / `:8091`), and RBAC bootstrap. |
| [Deployment Entry](deployment.md) | Quick decision table across Compose, ARM64, source, and custom image deployments. |
| [Docker Build & Deployment Guide](deployment/docker_deployment_guide_en.md) · [中文](deployment/docker_deployment_guide.md) | Multi-target Dockerfiles, build args, container architecture, and troubleshooting. |
| [Production Operations Guide](deployment/deployment_operations_guide_en.md) · [中文](deployment/deployment_operations_guide.md) | Health checks, logging, AGFS CacheFS observability & rollback, security hardening, upgrades, and recovery. |
| [OpenClaw Source Deployment](deployment/openclaw_context_engine_quickstart.md) · [中文](deployment/openclaw_context_engine_quickstart_zh.md) | Running OpenClaw and oGMemory Context Engine directly on Linux without Docker. |
| [Memory Migration Operations](deployment/memory-migration_en.md) · [中文](deployment/memory-migration.md) | Maintenance-window export, 4-way AGFS/SQL transfer, attachment restoration, target backup/recovery, and index rebuild. |
| [Production Compose Stack (ZH)](../deploy/compose/README_zh.md) | Turnkey Compose deployment for openGauss, oGMemory HTTP/MCP, and AGFS. |
| [ARM64 One-Click Quickstart (ZH)](../deploy/user-quickstart/README_zh.md) | Four-container ARM64 Linux experience with OpenClaw CE & MCP. |
| [openGauss Container Guide (ZH)](../deploy/ogmem_opengauss_deploy.md) | Step-by-step openGauss + oGMemory container deployment. |
| [Agent Tool & Experience Deployment](../deploy/agent-memory.md) | Enabling and operating trace-driven Agent Memory (`agent_memory.enabled`). |

---

## 4. External Integrations (`integrations/`)

Browse the [Integrations Hub](integrations/README.md) ([中文](integrations/README_zh.md)), organized into three categories:

### 4.1 AI Agent Clients & Host Plugins (`integrations/agents/`)

| Guide | Description |
| --- | --- |
| [AI Agent Integrations Hub](integrations/agents/README.md) · [中文](integrations/agents/README_zh.md) | Full capability & lifecycle hook matrix and adapter selection guide. |
| [Plugin Configuration Export](integrations/agents/plugin-config_en.md) · [中文](integrations/agents/plugin-config.md) | Generate client configs for existing agents via `ogmem onboard --mode plugin`. |
| [Portable Agent Plugins](integrations/agents/agent-plugins_en.md) · [中文](integrations/agents/agent-plugins.md) | Cross-client Agent Plugins 1.0 stdio proxy and bundled memory Skill. |
| **Native Host Plugins (8 Clients)** | [OpenClaw](integrations/agents/openclaw_en.md) ([中文](integrations/agents/openclaw.md)) · [Claude Code](integrations/agents/claude-code_en.md) ([中文](integrations/agents/claude-code.md)) · [Codex](integrations/agents/codex_en.md) ([中文](integrations/agents/codex.md)) · [ZCode](integrations/agents/zcode_en.md) ([中文](integrations/agents/zcode.md)) · [OpenCode (ZH)](integrations/agents/opencode.md) · [DeepSeek Harness (ZH)](integrations/agents/deepseek-harness.md) · [Hermes (ZH)](integrations/agents/hermes.md) · [QwenPaw (ZH)](integrations/agents/qwenpaw.md) |

### 4.2 Databases, External Backends & Decision Models (`integrations/backends/`)

| Guide | Description |
| --- | --- |
| [Databases & External Backends Hub](integrations/backends/README.md) · [中文](integrations/backends/README_zh.md) | Storage × Vector × Lexical compatibility matrix and vector-free mode options. |
| [openGauss & PostgreSQL](integrations/backends/opengauss-postgres_en.md) · [中文](integrations/backends/opengauss-postgres.md) | Canonical SQL storage, HNSW vector search, and openGauss native BM25 (7.0.0-RC2 / RC3 / LTS). |
| [Milvus 2.6 Vector Database](integrations/backends/milvus_en.md) · [中文](integrations/backends/milvus.md) | External Milvus 2.6 vector index integration via `pymilvus`. |
| [RAGFlow External Knowledge Base](integrations/backends/ragflow_en.md) · [中文](integrations/backends/ragflow.md) | Managed document parsing, personal/shared KB ACLs, and CAS document replacement. |
| [Redis & DynamicProvider (CacheFS / PathLock)](integrations/backends/cachefs-redis_en.md) · [中文](integrations/backends/cachefs-redis.md) | Opt-in AGFS read caching and cache-backed PathLock via Redis or custom C ABI v1 libraries. |
| [Jev-Compatible Decision Models](integrations/backends/decision-models.md) · [中文](integrations/backends/decision-models_zh.md) | External decision model protocol for retrieval reranking and Lazy extraction gating. |

### 4.3 APIs, Standard Protocols & Python Frameworks (`integrations/apis/`)

| Guide | Description |
| --- | --- |
| [APIs, Protocols & Frameworks Hub](integrations/apis/README.md) · [中文](integrations/apis/README_zh.md) | Selection guide across HTTP REST, MCP Server, Python SDK, and LangChain Deep Agents middleware. |
| [HTTP REST API](integrations/apis/http-rest_en.md) · [中文](integrations/apis/http-rest.md) | Complete 80+ route contract (`/compose`, `/after_turn`, `/compact`, `/memories/*`, `/knowledge-bases`, `/scenes`, `/bot`, `/admin`). |
| [MCP Server](integrations/apis/mcp_en.md) · [中文](integrations/apis/mcp.md) | stdio, Streamable HTTP (`/mcp`), and SSE transports, 19 tools, and 10 resource URIs. |
| [MCP Protocol Compatibility](integrations/apis/mcp-protocol-compatibility.md) · [中文](integrations/apis/mcp-protocol-compatibility_zh.md) | Dual-era MCP Python SDK 2.x protocol support (`2024-11-05` – `2026-07-28`). |
| [Python API](integrations/apis/python-api_en.md) · [中文](integrations/apis/python-api.md) | In-process `MemoryService`, `MemoryWriteAPI`, and `ReadAPI` integration. |
| [LangChain Deep Agents Middleware (ZH)](integrations/apis/deepagents.md) | In-process Python `OGMemoryMiddleware` for `create_deep_agent` (`invoke`/`ainvoke`/`stream`/`astream`). |

---

## 5. End-to-End Testing & Benchmarks

End-to-end test suites, multi-host memory evaluation (`ingest → qa → judge → stat`), browser UI verification, and repository tooling scripts.

| Document | Description |
| --- | --- |
| [E2E Testing & Memory Evaluation Guide](testing/README.md) · [中文](testing/README_zh.md) | Complete index and runnable guide for `tests/e2e/`: HTTP lifecycle, 1000-turn stress, concurrency perf, live plugin/RAGFlow smokes, multi-host LoCoMo & custom-dataset evaluation, and Shared Spaces browser UI verification. |
| [tau2-bench Evaluation Report](benchmarks/tau2-bench/README.md) | Paired OpenClaw CE benchmark report, [results.json](benchmarks/tau2-bench/results.json), and [manifest.json](benchmarks/tau2-bench/manifest.json). |
| [Scripts & Tooling Guide](../scripts/README.md) | Development, deployment check, standalone CV service, BEAM/M3, and maintenance scripts. |
