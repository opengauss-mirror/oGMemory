# oGMemory Software Architecture & Design Overview

[Documentation Hub](../README.md) · English | [中文](README_zh.md)

This document is the unified system architecture and design reference for oGMemory, covering multi-tenant control planes, memory write/extraction and Dreaming maintenance, storage abstractions (`ContextFS`), CacheFS and offline migration, hierarchical retrieval and context assembly, tool-output governance, skill sedimentation, relation graphs, scenario memory, code understanding, knowledge-base document resources, multimodal M3 pipelines, Team Shared Spaces, Memory Viewer, and memoryBot.

---

## Software Design Document Directory

This directory houses oGMemory's unified architecture overview and subsystem detailed design specifications. For user-facing guides and UI walkthroughs, see [Features & User Experience Guide](../features_en.md).

| Design Document | Scope |
| --- | --- |
| [Repository Layout & Module Boundaries](repository-layout.md) | Complete map of repository directories, runtime layers, and plugin/middleware boundaries (ZH) |
| [Memory Write Pipeline & Async Indexing](memory-pipeline.md) | Entity/preference card validation, two-stage topic processing, write receipts, Outbox indexing, and `DirectorySummarizer` (ZH) |
| [Dreaming Consolidation & Recall Snapshot Reuse](dreaming.md) | Evidence confidence/value scoring, semantic merge, temporal supersession, lifecycle aging, and `ContextReader` snapshot reuse (ZH) |
| [Storage, CacheRuntime & Offline Migration](storage-and-cache.md) | `ContextFS`, AGFS Directory Spec v1 (4-step atomic write order & `RepairJob`), `cache_runtime`/CacheFS, and migration coordination/recovery (ZH) |
| [Database Tenant Isolation](tenant-isolation.md) | Database roles, row-level security, tenant-scoped indexes, background jobs, and account lifecycle (ZH) |
| [Retrieval, Context Assembly & Skill Sedimentation](context-and-skills.md) | L0/L1/L2 + BM25 hybrid retrieval, 8-slot budgeting, two-phase compaction, Tool-Result Externalization v2, and Skill/Agent Memory (ZH) |
| [Relation Graphs & Scene Runtime](graph-and-scene.md) | SQL `SemanticContextGraph`, heterogeneous `MemoryGraph` + incremental PageRank, and `Scene Runtime` lease clustering & CAS (ZH) |
| [Code Understanding & Knowledge Base Resources](knowledge-and-code.md) | Allowlisted workspace sync, 4-way fused code retrieval (`full`/`candidate_local`), exact editing, and `DocumentBackend`/RAGFlow CAS replacement (ZH) |
| [Multimodal Memory, Operator Service & M3 Pipeline](multimodal-and-m3.md) | Multimodal layered architecture, Operator Service (13 operators, DAG, safe `when` parser), and M3 long-video pipeline & bounded QA (ZH) |
| [Team Shared Spaces & memoryBot Architecture](workspaces-and-spaces.md) | Shared Spaces control plane/privacy redaction/8-way reads, Memory Viewer SPA, port boundaries, and memoryBot multi-instance architecture (ZH) |

---

## 1. End-to-End Architecture, Core Domain Models & Repository Layout

### 1.1 End-to-End System Architecture

oGMemory treats AI Agent context as a durable data asset with an explicit lifecycle. Built on a **unified `ctx://` virtual filesystem**, **YAML-driven declarative schemas**, **pluggable canonical storage and index projections**, and **multi-protocol service entry points**, oGMemory intercepts six standard agent-loop boundaries (`message_received`, `compose`, `tool_call`, `after_turn`, `compact`, and `dispose`) to deliver persistent recall and context governance.

```mermaid
flowchart TB
    subgraph Clients["Clients & Workbenches"]
        A1["Native Agent Adapters<br/>OpenClaw / Claude Code / Codex / ZCode /<br/>OpenCode / DSH / Hermes / DeepAgents / QwenPaw"]
        A2["Standard Protocols<br/>HTTP REST · MCP (stdio/SSE/Streamable HTTP) · Python SDK"]
        A3["Web Workbenches & Assistant<br/>Memory Viewer (/memory-viewer/) · Team Spaces · memoryBot"]
    end

    subgraph Control["Service Orchestration & Control Plane (server/ & service/)"]
        AUTH["AuthService & TenantAdmin<br/>Account → User [ROOT/ADMIN/MEMBER] → Agent"]
        SVC["MemoryService & Read/Write API<br/>Session Lifecycle · Compaction · Tool Governance · Shared Spaces · Migration"]
        BOT["BotService & BotWorker<br/>Task Queue · Lease Recovery · SSE Stream · Schedules"]
        DOC["DocumentResourceRuntime<br/>Knowledge Base Catalog · Member ACL · DocumentBackend"]
    end

    subgraph Pipelines["Core Read/Write & Intelligence Subsystems"]
        WR["Write & Maintenance Pipeline<br/>Fast/Eager/Lazy/Deterministic Extraction → PolicyRouter → ContextWriter → Dreaming"]
        RD["Retrieval & Assembly Pipeline<br/>QueryPlanner → SeedRetriever (Vector+BM25 RRF) → HierarchicalSearcher → 4-Tier TokenBudget"]
        EXT["Opt-In Subsystems<br/>SemanticContextGraph · Scene Runtime · Skill Sedimentation · Code Search · Multimodal / M3"]
    end

    subgraph Storage["Canonical Storage, Caching & Async Projections (fs/ & index/ & providers/ & cache_runtime/)"]
        CFS["ContextFS (ctx:// Virtual Filesystem)<br/>SQLContextFS (openGauss/PG + RLS)  |  AGFSContextFS (HTTP/Native)"]
        CACHE["Go cache_runtime + AGFS CacheFS<br/>RedisProvider / DynamicProvider (C ABI v1)"]
        OB["Dual Outbox & Background Workers<br/>SQL LISTEN/NOTIFY · AGFS .outbox/.processing · RepairJob"]
        IDX["Multi-Engine Search & Graph Stores<br/>openGauss / pgvector / Chroma / Milvus · openGauss BM25 / SQLite FTS5 · SQLGraphStore"]
    end

    A1 & A2 & A3 --> AUTH --> SVC
    A3 --> BOT --> SVC
    A3 --> DOC
    SVC --> WR & RD & EXT
    WR --> CFS
    RD --> CFS & IDX
    EXT --> CFS & IDX
    CFS --> OB --> IDX
    CFS -. "AGFS Read Cache (Single Writer)" .-> CACHE
```

### 1.2 Core Domain Models

Core domain objects live in `core/models.py` and `scene/models.py` as lightweight stdlib dataclasses:

| Model | Module | Role & Key Fields |
| --- | --- | --- |
| `RequestContext` | `core/models.py` | Immutable multi-tenant execution context carrying `account_id`, `user_id`, `agent_id`, `session_id`, `trace_id`, `role`, and `visible_owner_spaces`. Enforced across every storage, index, and graph boundary. |
| `ContextNode` | `core/models.py` | Canonical memory record with `uri`, `context_type` (`MEMORY`/`SKILL`/`RESOURCE`), `category`, `level`, `owner_space`, three content layers (`abstract` L0, `overview` L1, `content` L2), and `metadata`. |
| `RelationEdge` / `RelationNeighbor` | `core/models.py` | Directed semantic edge (`from_uri`, `to_uri`, `relation_type`, `weight`, `reason`) and authorized neighbor projection with versioned edge embeddings (`edge_projection`, `source_revision`, `target_revision`). |
| `CandidateMemory` | `core/models.py` | Structured extraction candidate carrying `category`, `owner_scope`, `routing_key`, qualifiers (`when`/`who`/`where`/`scope_ref`), `provenance_ids`, `target_uri`, `expected_version`, and alias sets. |
| `WritePlan` | `core/models.py` | Decision emitted by `MergePolicy` (`action`: `create`/`merge`/`append`/`skip`, `target_uri`, `merged_fields`, `relation_edges`) and executed atomically by `ContextWriter`. |
| `IndexRecord` | `core/models.py` | Idempotent projection record keyed by `sha256(uri + ":" + str(level))[:16]`. `filters` **must** carry `account_id` and `owner_space` to prevent cross-tenant leakage. |
| `OutboxEvent` | `core/models.py` | Durable async synchronization/maintenance event (`UPSERT_CONTEXT`, `UPSERT_DIRECTORY`, `DELETE_CONTEXT`, `ARCHIVE_CONTEXT`, `MOVE_CONTEXT`, `UPSERT_RELATION`, `PROJECT_GRAPH`, `DREAM_MEMORY`) with exponential backoff and DLQ handling. |
| `TypedQuery` / `TokenBudget` / `ComposedContext` | `core/models.py` | Scoped retrieval query, 4-tier priority token budget allocator (`identity`, `session_state`, `archive`, `working_set`), and prompt-slot assembly contract. |
| `SceneSnapshot` / `SceneRecord` | `scene/models.py` | Per-`(account_id, owner_space)` scenario memory snapshot protected by monotonic `revision` CAS, holding `SceneCluster` centroids, boundaries, timestamps, and versioned `SceneMember` lists. |

### 1.3 Repository Layout (29 Top-Level Directories)

| Group | Directory | Responsibility |
| --- | --- | --- |
| **Core Engine** | `core/` | Domain models, protocols, URI resolution, errors, validation, and Dreaming evidence/access primitives |
| | `fs/` | `ContextFS` implementations: `sql_adapter/` (openGauss/PG + RLS), `agfs_adapter/` (HTTP/Native, snapshots, Dreaming, and Shared Spaces bridge) |
| | `extraction/` | YAML schema registry, `fast`/`eager`/`lazy`/`deterministic` extractors, card validator, two-stage node processing, and multimodal operator framework |
| | `commit/` | `PolicyRouter`, 4 merge policies, `ContextWriter`, write receipts, dual Outbox stores, and Dreaming maintenance engine |
| | `index/` | `IndexRecordBuilder`, `OutboxWorker`, SQL `LISTEN/NOTIFY` listener, DAG directory summarizer, and `RepairJob` |
| | `retrieval/` | Query planner, hybrid/hierarchical/vector-free retrieval, hotness & valid-fact ranking, JEV reranker, graph expansion, 4-way code search, and access tracker |
| | `providers/` | LLM, Embedding, Decision (JEV), Vector DBs (openGauss/Chroma/Milvus/Memory), Graph stores, RAGFlow, and unified config loader |
| | `service/` | `MemoryWriteAPI`, `MemoryReadAPI`, code resources/sync, tool-output filter, Shared Spaces lifecycle, offline migration coordinator, and `GraphService`/`OperatorService` |
| | `server/` | Flask HTTP API (`app.py`), management gateway (`management_app.py`), MCP server, auth/tenant admin, Knowledge Base API, migration GUI/API, and Memory Viewer SPA |
| | `session/` | Session state management, Layer 2 rolling compression, archive store/merger, TopicBuffer, and compression quality metrics |
| **Feature Subsystems** | `features/` | Tool-result externalization v2 (Artifact Store + stubs) and KV-cache delayed externalization |
| | `skills/` | Agent Skill artifact spec, trace redaction/compaction, skill sedimentation worker, and Worked Examples IR |
| | `scene/` | Scenario memory models, SQL persistence, background clustering, and retrieval augmentation |
| | `memorybot/` | memoryBot service, multi-instance worker, tool loop, template registry, SQL/AGFS gateways, and backup verification |
| | `m3/` | M3 long-video multimodal drivers, declarative pipeline runner, bounded-context ReAct QA, and evaluation helpers |
| **Infrastructure & Clients** | `agfs/` | Go AGFS server, storage plugins (`localfs`/`s3fs`/`sqlfs`/`queuefs`), CacheFS wrapper, and `libagfsbinding` native library |
| | `cache_runtime/` | Standalone Go cache runtime module: unified KV contract, `RedisProvider`, and C ABI v1 `DynamicProvider` |
| | `cli/` | Unified `ogmem` CLI (12 subcommands: onboarding, lifecycle, MCP, skills, migration, bot, eval, diagnostics) |
| | `plugins/` | 10 native host plugins, portable bundle, and in-process framework middleware (`openclaw`, `claude-code`, `codex`, `zcode`, `opencode`, `deepseek-harness`, `hermes`, `qwenpaw`, `deepagents`, `agent-plugins`) |
| **Config, Deploy & QA** | `config/` | Reference YAML templates (`ogmem.reference.yaml`, `agfs/config.reference.yaml`, `operators.reference.yaml`, `m3/pipelines/*.yaml`) |
| | `deploy/` | Docker Compose stacks, ARM64 quickstart, openGauss setup guides, and standalone upgrade scripts |
| | `docker/` | Container Dockerfiles (Compose / Standalone / CV) and entrypoints |
| | `docs/` | Bilingual user documentation, system design, configuration reference, operations, integrations, and evaluation guides |
| | `examples/` | Runnable HTTP, Python SDK, Deep Agents, and IndexService examples |
| | `scripts/` | Local SQL launcher, deployment checks, standalone `cv_service.py`, BEAM/LoCoMo/M3 runners, and ops scripts |
| | `benchmarks/` | Benchmark manifests and recorded evaluation results (e.g. `tau2-bench`) |
| | `perf/` | Offline performance capture and cost-analysis tooling |
| | `tests/` | Multi-tier test suite: `contract/`, `unit/`, `integration/`, `e2e/` |
| | `specs/` | Internal interface specs and protocol drafts |

### 1.4 Deployment Topologies & Process Invariants

- **Single-Machine Local Mode (default)**: `storage.backend: sql` + `vector_db.type: opengauss` (or `chroma`), managed via `ogmem start local -d`, running HTTP API, Memory Viewer, and embedded recovery/indexing in one service unit.
- **Production HA Topology**: Multi-worker Gunicorn HTTP instances (launched with `-c python:server.gunicorn_config` so background recovery hooks initialize post-fork) + standalone MCP server (`ogmem mcp --transport streamable-http`) + shared openGauss (7.0.0-RC3 / 7.0.0 LTS for native BM25) or external Milvus + optional standalone AGFS (single-writer mounts may enable CacheFS).
- **Process Invariants**:
  - Database connection pools, native AGFS bindings, and `cache_runtime` handles are **never** shared across `fork()`; they are instantiated per worker process after startup.
  - Configuration is cached as a process-wide singleton; API nodes, MCP servers, and dedicated index workers must run with matching storage, vector, lexical, and feature configurations.

---

## 2. Multi-Tenant Control Plane, RBAC & Namespace Isolation

### 2.1 Tenant & Role Hierarchy

When `auth.role_control_enabled: true`, the control plane (`server/auth.py`, `server/tenant_admin.py`) enforces a three-level identity hierarchy:

```text
Account (Tenant)
 ├── User [ROOT | ADMIN | MEMBER]     ──▶ Holds a user API key (user_key), owns user:{user_id}
 └── Agent (Owned by User or Tenant)  ──▶ Owns agent:{agent_id}, callable by authorized user sessions
```

- **ROOT** (`auth.root_api_key`): Deployment administrator able to create tenants, issue initial tenant admins, and operate across accounts.
- **ADMIN** (`auth.admin_api_keys` or issued by ROOT): Account administrator managing users, agents, Team Shared Spaces, and shared knowledge bases within a tenant.
- **MEMBER**: Standard user restricted to their own `user:{user_id}` space, explicitly authorized agent spaces, joined Team Shared Spaces, and knowledge bases with explicit read/write ACL grants.

### 2.2 `ctx://` Namespace Specification

| Scope | URI Pattern | Purpose |
| --- | --- | --- |
| User Long-Term Memory | `ctx://{account}/users/{user}/memories/{category}/{slug}` | Single-file profile uses `.../memories/profile` |
| Agent Memory & Experience | `ctx://{account}/agents/{agent}/memories/{category}/{slug}` | Stores `case`, `experience`, `tool` records |
| Agent Skill Packages | `ctx://{account}/agents/{agent}/skills/{source}/{skill_name}` | `generated` (sedimented) or `imported` `SKILL.md` bundles |
| Session Archives & State | `ctx://{account}/sessions/{session_id}/...` | Raw conversation chunks, summaries, and durable session state |
| Document Resources | `ctx://{account}/resources/doc-{resource_id.hex}` | Stable account-scoped URI preserved across document replacements |

### 2.3 Defense-in-Depth Isolation

1. **Database Row-Level Security (RLS)**: `SQLContextFS` and `SQLGraphStore` execute `bind_tenant` per transaction to set session GUC variables, enforcing `account_id` filtering directly in the SQL engine.
2. **Mandatory Index Pre-Filtering**: Every vector and lexical record persists `filters = {"account_id": ..., "owner_space": ...}`. Queries bind `account_id` and `visible_owner_spaces` prior to similarity or BM25 execution.
3. **Fail-Closed Canonical Hydration**: Candidate URIs returned from any index or graph are hydrated from canonical `ContextFS` under the caller's `RequestContext`, re-verifying ACL authorization, `ACTIVE` lifecycle status, and version alignment before context injection.

---

## 3. Memory Write, Extraction & Dreaming Lifecycle

### 3.1 Write, Extraction & Dreaming Pipeline

```mermaid
flowchart LR
    TURN["after_turn / ingest / write"] --> BUF["Session Buffer & Threshold<br/>(after_turn_threshold)"]
    BUF --> EXT{"Extraction Engine & Mode"}
    EXT -->|"engine=deterministic"| DET["spaCy NER + Rules"]
    EXT -->|"mode=fast (default)"| FAST["Single LLM Call<br/>New Cards + Updates + Summary"]
    EXT -->|"mode=eager"| EAGER["Prefetch + Single/Dual Pass"]
    EXT -->|"mode=lazy"| LAZY["Bounded ReAct Loop<br/>(Native LLM Controller)"]
    EAGER & LAZY -. "node_processing_enabled" .-> NP["Two-Stage Node Processing<br/>Stage A Drafts → Stage B temp=0 Merge"]
    DET & FAST & EAGER & LAZY & NP --> CARD{"Card Validation<br/>(card_format_enabled)"}
    CARD -->|"Malformed"| REC["Durable Source Recovery<br/>2 gen retries / 3 transient retries → Degraded Archive"]
    CARD -->|"Valid"| PR["PolicyRouter<br/>4 Merge Policies + Optimistic Version Check"]
    PR --> CW["ContextWriter Atomic Commit + Receipts"]
    CW --> OB["OutboxEvent Projections<br/>Vector + Lexical + Graph + Scene"]
    OB -->|"Post-Projection / Daily UTC Sweep"| DRM["Dreaming Maintenance<br/>Duplicate Merge · Deferred Semantic Merge ·<br/>Valid-Fact Lifecycle · Corroboration Promotion"]
```

### 3.2 Extraction Modes & Engines

- **`fast` (server default)**: Produces new memory cards, updates to read cards, and a session summary in one LLM call per batch; the server validates operations/versions and generates archive summaries locally. When `mode` is unset, enabling dual-pass extraction, two-stage node processing, source occurrence reconciliation, or directory summaries automatically retains `eager`.
- **`eager`**: Prefetches related memories and executes single- or dual-pass (`dual_pass_enabled`) extraction with bounded parallel spans (`OGMEM_EXTRACT_MAX_WORKERS`, `OGMEM_EXTRACT_SPAN_TIMEOUT`).
- **`lazy`**: Uses the native LLM controller in a bounded ReAct tool loop to read existing memories on demand before writing. Configuring `decision` does not change extraction control or add a JEV coverage check.
- **`deterministic`**: Uses spaCy NER (`en_core_web_sm` / `zh_core_web_sm`) and deterministic rules without LLM calls; takes precedence over all LLM extraction modes.

### 3.3 13 Built-In YAML Schemas & 4 Merge Policies

`SchemaRegistry` loads 13 core YAML schemas from `extraction/schemas/definitions/` (plus `agent_tool` and `agent_experience` in `agent_definitions/`). `PolicyRouter` maps each candidate dynamically via `operation_mode`, `is_single_file`, and `owner_scope`:

| Merge Policy | Routing Condition | Schemas Covered (13 Core Categories) | Write & Concurrency Semantics |
| --- | --- | --- | --- |
| `ProfilePolicy` | `upsert` + `is_single_file` | `profile` | Continuous merge into a fixed URI with optimistic `expected_version` checking and no-op skipping |
| `AggregateTopicPolicy` | `upsert` + multi-file | `preference`, `entity`, `pattern`, `fact`, `relation` | Aggregates by normalized `routing_key`, merging `provenance_ids` and confirmed name aliases |
| `AppendOnlyPolicy` | `add_only` | `event`, `case`, `session_archive`, `session_summary` | Immutable history records; allocates a unique occurrence/archive ID without overwriting prior records |
| `SkillToolPolicy` | `agent` scope + `/skills/` or tool experience | `skill`, `tool`, `experience` (plus trace-derived `agent_tool`, `agent_experience`) | Idempotent upsert and version evolution for reusable skills and tool experience |

Every write persists a durable **Write Receipt**, making client retries (`clientRequestId`) and crash recovery strictly idempotent.

### 3.4 Memory Card Format & Two-Stage Node Processing

- **Memory Card Format (`card_format_enabled`)**: Enforces Markdown structure for `entity` (single-line abstract, bulleted overview, single H1 name + named H2 fact sections) and `preference` (single H1 topic + bullets) before checkpoint acceptance and before storage commit. Malformed cards enter durable background source recovery (synchronous turns receive `status=queued, reason=memory_card_format`) with up to 2 validation-feedback regeneration retries and 3 transient provider retries. When retries exhaust, recovery completes from persisted raw chunks by writing a deterministic archive flagged `memory_extraction_degraded=true`. On restart, SQL scans the content-free `extraction_work_accounts` directory under per-account RLS, while AGFS uses renewable storage leases.
- **Two-Stage Node Processing (`node_processing_enabled`)**: Stage A (`eager` single pass or `lazy` single ReAct) persists complementary entity/preference drafts along with their complete focused extraction spans. Stage B runs at `temperature=0`, partitioning drafts by `(category, owner, scope, preference_holder)`, reading paginated identity catalogs plus lexical/vector candidates, and issuing bounded `create`/`update`/`noop`/`defer` decisions with exact local edits. Owner/category identity fences serialize concurrent topic writes for the same owner while keeping distinct owners parallel; pre-write version conflicts automatically refresh snapshots and replay from a new checkpoint revision.

### 3.5 Dreaming: Persistent Maintenance, Valid-Fact Serving & Deferred Semantic Merge

Dreaming (`commit/dreaming.py`, `dreaming_policy.py`, `dreaming_facts.py`, `dreaming_promotion.py`) runs asynchronous background consolidation on committed nodes:

1. **Event-Driven & Periodic Scheduling**:
   - After vector projection finishes, `Dreaming.projection_ready()` idempotently enqueues a `DREAM_MEMORY` event keyed by `(uri, version, created_at)`.
   - `Dreaming.sweep()` runs a daily UTC pass across all managed categories (`case`, `entity`, `event`, `experience`, `pattern`, `preference`, `profile`, `skill`, `tool`), skipping nodes already reviewed on the current UTC day/version.
2. **Native SQL & AGFS Persistent Merges with Interrupted Receipt Replay**:
   - Both SQL and AGFS implement native persistent duplicate merging (`merge_dreaming_duplicate`) and crash recovery (`resume_dreaming_merge`).
   - Merges transfer durable `write_receipts`, `projection_receipts`, routing/object aliases, and observation sources (`dreaming_receipt_transfer`) onto the canonical representative (preferring pinned or earliest-created nodes), ensuring replays survive mid-merge crashes without duplicating records or leaving orphan index entries.
3. **Deferred Cross-Node Semantic Merge Preserving Extraction Recovery**:
   - LLM-based cross-node semantic equivalence and compatibility merging (`equivalent` / `compatible` / `independent`, including automated section-preserving card merges for compatible `entity`/`preference` nodes) is **deferred out of the hot write path into background Dreaming**.
   - Keeping semantic merging asynchronous preserves extraction recovery checkpoints, contributor mappings, and write-receipt guarantees while still converging fragmented topic nodes over time.
4. **Lifecycle Temperature, Corrections & Corroboration Promotion**:
   - Using `AccessTracker` 30-day UTC-bucketed access stats (`hit_count_30d`, `last_accessed_at`) and hotness scoring, Dreaming advances node temperature (`hot`/`warm`/`cold`) and recall eligibility (`active` → low-value `pattern`/`case`/`experience` cold for 90 days enter `retiring` → `retired` after 7 days; pinned, linked, or pending-evidence nodes are protected).
   - When a newer node introduces a scoped correction, Dreaming locates peer nodes in the same correction scope, closes superseded facts with `valid_to`, and emits index hide/restore Outbox events (`ARCHIVE_CONTEXT` / re-upsert).
   - **Promotion & Demotion**: Once at least two independent unrefuted observations corroborate the same claim, Dreaming promotes `user:event → pattern` and `agent:case → experience` (`dream_<sha256>`); if supporting evidence later changes or is archived, derived nodes are automatically withdrawn.
5. **Temporal Valid-Fact Serving**:
   - Retrieval and canonical reads apply `recall_eligible()`, `projection_hidden()`, and `valid_at(valid_from, valid_to)` checks alongside in-memory FTS5 current-body ranking (`retrieval/current_fact_ranking.py`) so queries surface currently valid facts.

---

## 4. Storage Abstraction (`ContextFS`), Dual Outbox, CacheFS & Offline Migration

### 4.1 Canonical Storage Backends: `SQLContextFS` vs `AGFSContextFS`

| Dimension | `SQLContextFS` (openGauss / PostgreSQL) | `AGFSContextFS` (HTTP / Native AGFS) |
| --- | --- | --- |
| **Physical Layout** | `context_nodes` table keyed by `(account_id, uri)` with JSONB metadata and version column | Directory per node: `content.md`, `.relations.json`, `.abstract.md`, `.overview.md`, `.meta.json` |
| **Atomicity & Locking** | ACID transactions + row/advisory locks + optimistic version CAS + tenant RLS | Strict **4-step atomic write order** (below) + update/resource-mutation locks + `_read_node_snapshot` double-check |
| **Async Outbox** | Transactional SQL Outbox + `LISTEN/NOTIFY` push wakeups (`FOR UPDATE SKIP LOCKED` on PG, dialect-aware batch claim on openGauss) | `.outbox/{event_id}.json` + `.processing` 300s soft locks + `OutboxScheduler` polling |
| **Crash Repair** | Database transaction rollback + lease expiry recovery + DLQ | `RepairJob` scans `/accounts/**/` to rebuild orphan `content.md`, activate complete `PENDING` nodes, or flag `BROKEN` |

**AGFS 4-Step Atomic Write Order:**

```text
① Write content.md (largest payload first)
   ↓
② Write .relations.json (outgoing edges)
   ↓
③ Write .abstract.md (L0) + .overview.md (L1) in parallel
   ↓
④ Write .meta.json with status=ACTIVE   ★ COMMIT POINT (PENDING nodes are invisible to readers)
   ↓
⑤ Register .outbox/{event_id}.json
```

### 4.2 Bottom-Up DAG Directory Summarization

When `memory.directory_summary_enabled: true`, `DirectoryEventHandler` processes `UPSERT_DIRECTORY` events bottom-up:
1. Recursively dispatches child directories and files, tracking `pending = len(children_dirs) + len(file_children)`.
2. When `pending` reaches zero, invokes `DirectorySummarizer` (bounded by `max_children=50`, `max_concurrent_llm=10`), falling back to deterministic category-grouped Markdown if the LLM fails.
3. Persists the directory `ContextNode` and upserts its L0/L1 `IndexRecord`s for hierarchical signpost recall.

### 4.3 Multi-Engine Vector & Lexical Projections

- **Idempotent Record IDs**: Leaf nodes emit L0 and optional L2 records; directory summaries and selected memory types emit L1; semantic graph nodes additionally emit L3 connection descriptors (excluded from ordinary search and BM25). Every record ID is `sha256(uri:level)[:16]`.
- **Vector Backends**: `OpenGaussVectorIndex` (HNSW, supporting both native openGauss `vector(N)` and PostgreSQL `pgvector`), `ChromaVectorIndex`, `MilvusVectorIndex`, and `InMemoryVectorIndex`.
- **Lexical Backends**: `opengauss_native` (native BM25 on openGauss 7.0.0-RC3 / 7.0.0 LTS), `sqlite_fts` (shared persistent SQLite in `default` mode, or process-local ephemeral FTS5 in `vector_free` mode), and literal scan (`none`).

### 4.4 Unified Go `cache_runtime/` & AGFS `CacheFS`

```mermaid
flowchart LR
    PY["Python ContextFS / Outbox"] -->|"pyagfs HTTP / libagfsbinding"| MFS["AGFS MountableFS"]
    MFS --> CFSW["CachedFileSystem<br/>Policy · Generation · Singleflight"]
    CFSW -->|"Miss / Bypass / Write"| BE["LocalFS / S3FS / SQLite SQLFS"]
    CFSW -->|"Get / Set / MGet / Del"| RT["Go cache_runtime/"]
    RT --> RD["RedisProvider<br/>(Standalone · GETRANGE/GET/SET/DEL)"]
    RT --> DY["DynamicProvider<br/>(C ABI v1: cache_provider_v1.h)"]
    DY --> EXT["External Cache Adapter .so/.dylib"]
```

- **Module Architecture**: `cache_runtime/` is a standalone Go module offering byte KV operations (`Get`/`Set`/`Delete`/`MGet`), capability assertions (`Require`), connection pooling, concurrency/timeout budgets, and an `OPEN → CLOSING → CLOSED` shutdown lifecycle. External cache systems plug in through the versioned C ABI v1 (`cache_provider_v1.h`, `OV_CACHE_PROVIDER_EXPORT_ENTRY`, host allocator) via `DynamicProvider` with zero vendor SDK lock-in in the core repo.
- **Mount Wrapping & Single-Writer Invariant**: Configured in AGFS's own `config/agfs/config.reference.yaml` (disabled by default). `CachedFileSystem` wraps `localfs`, `s3fs`, and SQLite `sqlfs` mounts while automatically disabling internal S3FS/SQLFS caches. Requires **one exclusive AGFS writer per backend storage space**; multiple Python HTTP workers may share that AGFS server.
- **Key & Envelope Contract**: Keys follow `ogmem:cachefs:v1:<deployment>:<mount-id>:<epoch>:{file|dir}:<path-hash>`, wrapping payloads in an `OGCF\x01` + JSON envelope carrying canonical path verification, logical expiry, and full `FileInfo`.
- **Bypass & Admission Rules**: Caches whole small files (`Read(0, -1)`, default ≤ 1 MiB) and raw `ReadDir` (≤ 4096 entries); `Stat`, range reads, large files, and `NotFound` hit the backend directly.
  - **Mandatory Bypass**: `.lock`/`.lck`/`.path.ovlock` files and subtrees, AGFS resource/update lock trees, trace-store `candidates`/`candidate_claims` leases, side-effecting plugins (`queuefs`), and permission-dependent reads.
  - **Default No-Cache (Bypass)**: Short-lived staging directories, `.meta.update-*` temporary publish files, `.outbox/*.processing`, and tool-result `_writing.json` markers.
  - **Active Write-Stream Protection**: Opening any writable stream/handle (`OpenWrite` / `OpenHandle`) places the mount into bypass mode and rotates its epoch; caching resumes under a fresh epoch only after the final writable handle closes cleanly.
- **Invalidation & Fail-Open Recovery**: An in-process authoritative generation table tracks path and subtree versions for immediate mutation invalidation (including conservative invalidation on partial errors). On Redis/provider outages, reads fail open to the backend and probe once per second, rotating to a fresh mount epoch upon recovery (no `FLUSHDB`). Inspect runtime counters via `GET /api/v1/cachefs/stats` (Hits, Misses, Bypasses, Failures, Fills, Coalesced, Epochs).

### 4.5 Offline Migration & Maintenance Coordination

- **Gzip/USTAR v1 Package Contract**: Single portable archive (UID/GID 0, member cap < 8 GiB, rejecting PAX/GNU extensions, sparse files, and non-zero trailing bytes) containing `manifest.json` (format version, sanitized source descriptors, record counts, SHA-256 checksums), `entities/*.jsonl` (canonical nodes, relations, archives excluding transient runtime state), and `blobs/sha256/*` (deduplicated attachments).
- **4-Way Conversion & Index Rebuild**: Supports full instance migration across `AGFS↔AGFS`, `AGFS↔SQL`, and `SQL↔SQL`. Preflight verifies empty target state and model/dimension compatibility (`check_migration_target()`, `validate_records()`), restores logical records and declared attachments, rebuilds target vector/lexical/relation projections using the target model, and reconciles read-backs.
- **Maintenance Coordination Foundation (`service/migration/`)**: Persists maintenance state and active participants in a workspace SQLite store. Business processes register pause/refresh/resume callbacks with `Participant` and acquire admission permits via `Participant.admission`: `scope()` for reads, `RUNTIME_WRITE` for transient state, and `content_scope()` as the export write barrier. Export drains content writes while keeping reads live; target import calls `wait_drained()` to pause all reads/writes (preserving uncertain writes via `mark_write_uncertain()`) and re-opens traffic only after every participant confirms refresh.
- **Target Backup, Verify & Recovery**: Under `execution_lock()`, captures explicit backup sets covering SQL tables, AGFS directories, attachments, and vector indexes:
  - **SQL COPY Format v3**: Preserves exact table physical rows (including historical nulls), fixed date/timezone/float formatting, cluster identity, and sequence states.
  - **Chroma Format v2**: Verifies raw document, physical URI, and metadata replayability during capture and rejects legacy unversioned backups during preflight.
  - **Linux `localfs` Recovery**: Verifies parent directory realpath and identity, refuses setuid/setgid/sticky bits, populates content first, and restores/verifies directory permissions bottom-up. AGFS HTTP recovery enforces an 8 MiB single-file limit while Native AGFS uses chunked writes. Interrupted recoveries can be safely resumed by a takeover process after verifying the maintenance round ID and published manifest digest.

---

## 5. Memory Retrieval & Context Assembly (`compose`)

### 5.1 Retrieval & Assembly Pipeline

```mermaid
flowchart LR
    Q["User Query / Prompt + RequestContext"] --> QP["QueryPlanner<br/>Intent · Categories · Directory Filters"]
    QP --> SR["SeedRetriever<br/>Vector + Optional BM25 (Weighted RRF)<br/>or vector_free (FTS5 / Literal)"]
    SR -->|"L0/L1 Signposts"| HS["HierarchicalSearcher<br/>Expand to L2 · Score Propagation<br/>α·child + (1-α)·parent"]
    SR -->|"Direct L2 Hits"| RK
    HS --> RK["Ranking & Temporal Filtering<br/>Hotness Decay · Valid-Fact valid_at ·<br/>current_fact_ranking"]
    RK --> OPT["Optional Enrichment<br/>Scene Augmentation · SemanticContextGraph (1/2-hop) ·<br/>JEV Decision Rerank"]
    OPT --> HYD["ContextReader Canonical ACL Hydration<br/>+ AccessTracker Hit Accounting"]
    HYD --> BUD["4-Tier TokenBudget Allocation & Assembly<br/>Stable Slots First (KV-Cache Friendly)"]
```

### 5.2 Retrieval Stages

1. **Query Planning (`QueryPlanner`)**: Infers intent (`MEMORY`/`SKILL`/`RESOURCE`), categories, and directory filters while binding the caller's `account_id` and authorized `owner_space` set.
2. **Seed Recall (`SeedRetriever`)**: Runs vector similarity search—or fuses vector and inverted-index matches (`opengauss_native` BM25 / `sqlite_fts`) via weighted RRF (`rrf_k=60`) when `retrieval.hybrid_enabled: true`. In `vector_free` mode, queries AGFS SQLite FTS5 or literal scan directly.
3. **Hierarchical Expansion (`HierarchicalSearcher`)**: Uses L0 abstracts and L1 directory overviews as focused signposts to traverse down to L2 evidence with score propagation (`α·child + (1-α)·parent`). Set `retrieval.expand_hierarchy: false` to bypass expansion and search L2 directly.
4. **Hotness & Valid-Fact Ranking**: Combines recency/access hotness (7-day half-life, `hotness_alpha=0.2`), Dreaming `recall_eligible()` temporal validity, and `current_fact_ranking` lexical scoring over hydrated current bodies.
5. **Optional Enrichment & Reranking**: Applies Scene retrieval augmentation, zero-LLM 1-hop/2-hop SemanticContextGraph expansion, and optional JEV decision reranking (`retrieval.decision_rerank_enabled: true`, generic models reorder only; fixed-capacity JEV 1.14 models batch ACL-hydrated ordinary memories and summaries, then retain probabilities >= 0.35 with a top-three floor; native admission and budgets remain unchanged).

### 5.3 4-Tier `TokenBudget` & KV-Cache Slot Ordering

`TokenBudget.allocate()` distributes the total window (default 128,000 tokens) in three passes (non-degradable floors → priority-ordered caps → leftover expansion) into `ComposedContext` slots ordered **most-stable first** to maximize LLM prompt prefix-cache reuse:

| Priority | Tier (`BudgetTier`) | Default Min / Max | Degradable / Expandable | `ComposedContext` Slot |
| --- | --- | --- | --- | --- |
| `0` (Highest) | `identity` | `500` / `5,000` | No / No | `identity_context` (Layer 1a: profile & stable preferences) |
| `1` | `session_state` | `1,000` / `10,000` | No / No | `session_context` (Layer 2: active goals, constraints, open loops) |
| `5` | `archive` | `500` / `40,000` | Yes (L2→L1→L0) / No | `episodic_context` (Layer 1b: historical archive chain) |
| `8` (Elastic) | `working_set` | `0` / `20,000` | Yes / **Yes** | `retrieved_evidence` (Layer 3: dynamic turn recall hits) |

---

## 6. Context Management & Tool-Output Governance

1. **Rolling Compression & State Bridge (`session/`)**: `RollingCompressor` maintains concise Layer 2 rolling summaries across long sessions (with optional rule fallback), `SessionStateBridge` syncs durable `SessionState` into active window state, and `ArchiveMerger` consolidates archives once count reaches `archive_merge_threshold`.
2. **Two-Stage Compaction**: `POST /api/v1/prepare_compaction` extracts pending turns and issues a single-use `prepareToken` (default 300s TTL); `POST /api/v1/compact` consumes the token to archive the session and emit compacted context without repeating extraction.
3. **Large Tool-Result Externalization v2 & Artifact Store (`features/tool_result_externalization/`)**: Tool outputs exceeding `single_result_chars` (default 20,000) are persisted to session-scoped Artifact Stores (SQL / AGFS / Local) and replaced by bounded stubs (deterministic synopsis, key facts, retained critical records; 2,000 chars/stub, 12,000 chars/turn). With `first_view_enabled: true`, compatible hosts swap results before the model's first view; models inspect full payloads on demand via chunked search (16 KiB chunks, 1 KiB overlap) and paged read (32 KiB default).
4. **TTL Cache-Delay Optimization (`features/tool_result_optimization/cache_delay.py`)**: Delays externalization of medium outputs (`2,000..20,000` chars) until an idle TTL (default 300s) elapses so hot prompt prefixes keep hitting model KV caches.
5. **Adaptive `Read` / `Bash` Output Filter (`service/tool_output_filtering.py`)**: Classifies verbose tool output into `test`, `diff`, `error`, or `generic` profiles and applies category-specific line ceilings without misclassifying source code reads as logs.

---

## 7. Skill Learning & Tool Experience Memory

1. **Canonical Turn Trace**: Native hooks with `OGMEM_TRACE_CAPTURE_CONTENT=1` capture bounded turn events (`storage.trace_max_turn_events`), stripped of sensitive secrets via `skills/trace_redaction_rules.json` and `sanitizer.py`.
2. **`SkillSedimentationWorker` (`skills/sedimentation.py`)**: Periodically scans high-scoring finalized turns (`turn_score_threshold: 0.85`, `publish_score_threshold: 0.90`), synthesizes versioned `SKILL.md` packages, and reconciles updates/holds via semantic similarity thresholds (`0.92` / `0.80`). SQL supports multi-instance lease coordination; AGFS requires `service.workers: 1`. Published skills sync to local Agent directories (`~/.agents/skills`) via `ogmem skill sync`.
3. **Worked Examples IR (`worked_examples_enabled`)**: Extracts structured Example IR from the first successful trace and renders concrete worked examples into `SKILL.md`.
4. **Agent Tool & Experience Memory (`agent_memory.enabled`)**: Extracts `agent_tool` (usage constraints, pitfalls) and `agent_experience` (troubleshooting recipes) into `agent:{agent_id}` namespaces for automatic recall on subsequent tasks.

---

## 8. Memory Relation Networks

oGMemory maintains two independent graph subsystems:

### 8.1 SQL `SemanticContextGraph` (`graph.backend: sql`)

Opt-in semantic graph built directly on SQL `ContextFS` and the shared vector index—**no separate graph database and zero retrieval-time LLM calls**:
- **Ingestion**: Extraction appends a single-line `update_activation` connection descriptor indexed as a separate **L3** vector record (excluded from L0/L1/L2 search and BM25). `RelationCandidateService` finds historical descriptors (up to 5 per new memory, 20 per batch, cosine ≥ 0.40), and one ingestion LLM call proposes validated directed edges committed atomically alongside projection jobs and `PROJECT_GRAPH` wakeups. Workers embed **relation + target memory** (`relation-target-v2` / `relation-target-factorized-full-v1`); DB triggers invalidate stale projections on node update, move, or deletion.
- **Retrieval**:
  - **Native 1-Hop**: Expands top 5 canonically authorized anchors across up to 3 outgoing edges each (cosine ≥ 0.35, score = cosine × weight), appended after ordinary Top-K hits.
  - **Compose 2-Hop Supplement**: Traverses incoming/outgoing edges up to 2 hops (decay `0.8`, max 30 expanded nodes, max 128 destinations per adjacency), interleaving semantic Top-3 and positive-IDF BM25 Top-3, verifying path revisions and injecting up to 15 complete memories strictly within remaining budget.

### 8.2 Heterogeneous `MemoryGraph`

Implemented in `core/graph_models.py`, `providers/graph_store/` (`SQLGraphStore` / `MemoryGraphStore`), and `service/graph_service.py` for multimodal provenance:
- **3 Node Layers**: `RawNode` (`PROMPT`/`IMAGE`/`VIDEO`/`DOCUMENT`/`WEBPAGE`/`AUDIO`) → `ExtractedNode` → `MemoryNode`.
- **4 Typed Edges**: `EXTRACTED_FROM`, `SUPPORTS`, `EVOLVES`, `REFERENCES`, with deterministic `sha1(typed_seed)[:32]` IDs.
- **PageRank & Provenance**: Edge insertion triggers `calculate_pagerank_incremental()` in SQL; `MemoryNode.confidence = min(1.0, len(supporting_node_ids) * 0.1 + pagerank * 0.5)`; `get_supporting_chain()` runs a depth-5 recursive CTE returning the full `Memory → Extracted → Raw` chain.

---

## 9. Scenario Memory Runtime

Scenario memory (`scene/`) clusters fragmented facts belonging to the same event or initiative into coherent scene snapshots:
1. **Outbox Lease-Driven Clustering**: Post-projection Outbox events enqueue idempotent scene notifications. Background workers aggregate bounded per-owner evidence windows (`analysis_trigger_tokens`, `max_pending_nodes`), acquire renewable SQL leases, and run pre-check, clustering decision, and quality review. Insufficient evidence stays in `WAIT`; HTTP 429 records rate-limit failure and halts the worker cleanly.
2. **Optimistic `revision` CAS & Hot Reload**: Both background clustering and manual `/api/v1/scenes*` CRUD enforce monotonic `SceneSnapshot.revision` CAS (HTTP 409 on conflict) and validate member versions. Per-owner options—including optional native BM25 table `scene_lexical_v1`—hot-reload via `PUT /api/v1/scenes/configuration`.
3. **Retrieval & UI**: Combines scene semantic/lexical hits and direct-member lookups to enrich recall while protecting direct-evidence quotas; browsable at `/memory-viewer/#scenes`.

---

## 10. Code Understanding & Precise Editing

1. **Allowlisted Workspace Sync (`service/code_resource_lifecycle.py`, `code_workspace_sync.py`)**: Local workspace registration fails closed unless paths fall beneath `features.code_workspace_allowed_roots` (never `/`). Sync (`code_sync_enabled`) supports `hybrid` (watcher + periodic reconcile), `manual`, and `external_event` modes with `accepted` / `filesystem_complete` / `index_visible` wait contracts.
2. **4-Way Fused Retrieval (`retrieval/code_retrieval.py`, `code_candidate_local.py`)**: Fuses **semantic**, **BM25**, **symbolic**, and **dependency graph** routes (default `weighted_rrf`, weights `0.33 / 0.17 / 0.17 / 0.33`) in two process-static modes: `full` (persisted code index) and `candidate_local` (single-root request-local discovery and bounded on-demand embedding).
3. **Recall & Snippet Quality**:
   - Splits large classes by member while reusing class-graph metadata; extracts module signatures in top-level AST order.
   - Aligns `full` and `candidate_local` source filtering (same-file literal AND + whole-word block matches), applies file/directory/glob scoping before read budgets, and deduplicates duplicate paths in Git conflict indexes.
   - Prioritizes symbol definitions, explicitly named modules, and matching test modules (excluding comment/config noise), with camelCase token splitting protection.
   - Preserves indentation, symbol boundaries, decorators, and missing-line range markers, exposing a dedicated `search-edit` MCP toolset with compact workspace-relative headers, per-session hit deduplication, and batched `edits` support.
4. **Exact Editing (`service/code_file_edit.py`)**: Gated by `mcp.enable_code_edit_tools: true`, `ogm_edit_file` applies targeted anchor-verified edits with structured retryable error feedback.

---

## 11. Knowledge Base & Document Resources

1. **Catalog & ACL (`server/document_resource_runtime.py`, `knowledge_base_repository.py`)**: `DocumentResourceRuntime` runs independently of `MemoryService` while reusing `AuthService` and tenant admin tables. `KnowledgeBase` supports user-owned `private` bases and tenant-owned `shared` bases with per-user `read`/`write` ACLs bound to `user_generation` (re-created usernames require fresh grants). Documents receive stable URIs `ctx://{account_id}/resources/doc-{resource_id.hex}`.
2. **`DocumentBackend` Protocol & RAGFlow Adapter**: `knowledge_base.mode` chooses one deployment-wide backend (`ingest`, `status`, `download`, `delete`, `search`). The shipped **`external` mode (`RagFlowDocumentBackend`)** provisions private per-KB RAGFlow datasets, keeps credentials server-side, and projects retrieved chunks into `ResourceChunk` records mapped back to `DocumentResource.uri`.
3. **CAS Replacement & Cleanup**: `document_resource_bindings` tracks active `document_id`, up to one `retired_document_id`, and a logical `deleted` flag. `PUT /api/v1/resources/documents/{id}` preserves the URI, uploads and triggers parsing for the new file, atomically swaps pointers via SQL CAS, and cleans up the retired remote document (retrying on subsequent operations if cleanup fails).
4. **Runtime Boundaries**:
   - **`local` mode currently returns HTTP 503**: configure `knowledge_base.mode: external` (RAGFlow) for active document operations.

---

## 12. Multimodal Memory & M3 Long-Video Pipeline

### 12.1 Operator Service & 13 Built-In Operators

Multimodal ingestion separates **pure operators** (`extraction/operators/`, no graph/FS/env I/O) → **orchestration facade** (`OperatorService` writing `ExtractedNode`s + `TaskStore` async jobs at `/api/v1/operators/*`) → **pluggable backends** (`CVBackend`: `MockBackend`, `OpenCVBackend`, `HTTPBackend` backed by FastAPI `scripts/cv_service.py`; multimodal `LLM.complete_multimodal`).

- **`MaterializationPolicy`**: Fans out multi-item operator outputs into child `RawNode`s (`REFERENCES`, e.g. sampled video frames) or child `ExtractedNode`s (`EXTRACTED_FROM`, e.g. face detections).
- **13 Built-In Operators** (`extraction/operators/builtin/` + `PromptExtractor`):
  1. Text/Document: `prompt_extractor` (`PROMPT`), `document_structure` (`DOCUMENT`)
  2. Vision: `image_caption`, `object_detection`, `face_detection`, `pose_detection`, `ocr` (`IMAGE`)
  3. Video/Audio Extraction: `video_frame_extractor` (OpenCV), `audio_extractor` (ffmpeg) (`VIDEO`)
  4. Speech & Speaker: `voice_segmentation` (VAD), `voice_asr` (faster-whisper / OpenAI HTTP), `speaker_diarization` (pyannote 3.1), `speaker_embedding` (ECAPA-TDNN) (`AUDIO`)
  - Plus LLM-injected **`episodic_memory_generator`** for joint vision/audio/transcript episode synthesis.
- **DAG `OperatorPipeline` & Safe `when` Expressions**: Supports sequential, parallel (`ThreadPoolExecutor`), and conditional steps evaluated by a restricted recursive-descent parser over `results.<alias>.{ok|confidence|skipped}`—preventing arbitrary code execution.

### 12.2 M3 Long-Video Episodic Pipeline & Bounded-Context QA

The M3 pipeline (`m3/`, `config/m3/pipelines/*.yaml`) orchestrates long-video ingestion through declarative stages (`preprocess → load_clips → extract_frames / extract_audio → detect_faces / voice_asr / speaker_* → episodic_memory → index_episodic → semantic_consolidation → qa`) connected by JSONL manifests and protected by `input_provenance.json` SHA-256 verification for safe smart resume:
- **Episodic Synthesis**: Combines sampled frames, verified non-empty WAV audio (guarding against header-only WAVs), and ASR transcripts per 30s clip with bounded overload retry backoff (HTTP 408/429/5xx/529) and targeted failure recovery (`--retry-failed`).
- **Idempotent Semantic Consolidation**: Updates video-level `MemoryNode`s in place and reconciles `SUPPORTS` / `EVOLVES` edges cleanly across reruns with account-scoped deterministic IDs.
- **Dedicated `OpenGaussVectorIndex` & `ClipScope` SQL Pushdown**: `m3.index_episodic` writes to `m3_episodic_vectors` (inheriting `vector_db.connection_string`) with HNSW + partial indexes pushing `(account_id, video_id, extractor_type, before_clip <= N)` filters directly into SQL rather than scanning JSONB.
- **3-Layer Bounded-Context ReAct QA (`m3.qa_context`)**: Enforces (1) server-side caps (`max_top_k`, `max_candidates`, `max_result_nodes`, `max_neighbor_clips`, `max_search_calls`); (2) content-version deduplication, coherent narrative preservation, and cached-search reference compaction; and (3) full-request budget verification using UTF-8 bytes or a pinned local tokenizer (`.[m3-budget]`).

---

## 13. Memory Sharing, Team Shared Spaces & Web Workbenches

### 13.1 Agent Sharing & Team Shared Spaces

- **Agent Sharing**: `sharing.agent_shared_mode: user` with `agent_shared_list` lets authorized agents share user-scoped memory views.
- **Team Shared Spaces (`service/space_lifecycle.py`, `server/space_*`, `fs/agfs_adapter/space_bridge.py`)**:
  - **SQL Control Plane + Dual Body Storage**: openGauss/PG holds spaces, membership roles, source contributions (`identity + categories`), free-text synthesis rules, synthesis job queues, and per-item read ACLs, while memory bodies reside in either SQL or AGFS.
  - **Out-of-Transaction Rule Synthesis & Privacy Redaction**: Authorized source updates trigger background synthesis whose LLM calls run **outside database transactions** to avoid lock contention. Outputs pass through deterministic redaction (`server/space_privacy.py`) masking emails (`[邮箱]`), phone numbers (`[手机号]`), national IDs (`[身份证号]`), and team-configured `redact_terms` (`[已遮蔽]`) prior to publication.
  - **Per-Item Read ACL & 8-Way Concurrent Authorized Reads**: Each team memory either inherits space membership or restricts access to named members. On AGFS body storage, `space_bridge.py` executes **8-way concurrent authorized body reads** via `ThreadPoolExecutor(max_workers=8)`. Search supports keyword, semantic, and hybrid modes with signed pagination cursors (`OGMEM_SPACE_CURSOR_SECRET`).

### 13.2 Memory Viewer & Port Boundaries

Memory Viewer is a zero-build static SPA (`server/memory_viewer_static/`) served at `/memory-viewer/` by the HTTP service, covering tree browsing (L0/L1/L2), search, tenant/user administration, knowledge bases, Team Shared Spaces, Scene browsing, background jobs, model usage, and memoryBot. Port ownership boundaries:

| Entrypoint | Default Port | Routes & Network Boundary |
| --- | --- | --- |
| `server/app.py` (Public HTTP API) | `8090` (`service.http_port`) | `/api/v1/*`, `/memory-viewer/`, `/api/v1/bot/*` |
| `server/management_app.py` (Management Gateway) | `8091` | Mounts `/management/*` (Shared Spaces admin) alongside the public app via `DispatcherMiddleware`; expose only on admin networks or reverse proxy |
| `ogmem mcp --transport streamable-http` | `8091` (`mcp.port`) | Standalone Streamable HTTP / SSE MCP server (`/mcp`); assign a distinct port if co-hosted with `management_app` |
| `ogmem migration` (Offline Migration Console) | `8091` | Maintenance-window-only GUI/API with business workers disabled |

### 13.3 memoryBot Architecture & Multi-Instance Execution

memoryBot (`memorybot/`) orchestrates oGMemory's long-term memory, document resources, skill templates, and RBAC into a durable, horizontally scalable assistant accessible via Web (`/memory-viewer/#bot`), HTTP (`/api/v1/bot/*`), and CLI (`ogmem bot`).

![memoryBot User Workflow](../assets/memorybot/user-flow.svg)

#### Dual-Backend Memory Support & Component Architecture

memoryBot supports **both `storage.backend: sql` and `storage.backend: agfs` + vector databases (openGauss / Chroma / Milvus)**:
- **SQL Operational State (`storage.connection_string`)**: Nine tables (`bot_session`, `bot_task`, `bot_step`, `bot_event`, `bot_file`, `bot_schedule`, `bot_delivery`, `bot_forget`, `bot_request`) persist idempotent intake, per-session ordering, worker leases, step checkpoints, SSE events, and schedules.
- **Adaptive Memory Gateway**: `MemoryGateway` (SQL canonical memory) and `AGFSMemoryGateway` (AGFS canonical memory with `archive_receipts` verification and Outbox projection tracking) expose an identical retrieval, citation, correction, and forget contract.
- **Shared File Gateway (`bot.files`)**: Uploaded sources, fetched web pages, and generated deliverables (Markdown/CSV/handbooks, up to 50 MiB/file) are stored through AGFS HTTP (`s3fs` or shared `localfs`), with manifest-based backup verification (`ogmem bot backup export/verify/release`).

![memoryBot Software Architecture](../assets/memorybot/software-architecture.svg)

#### Intent Routing, Agent Loop & Step Checkpointing

- **Three-Layer Routing & Tool Governance**: Explicit template routing (deterministic CSV summary, multi-file handbook, or admin-published Agent Skill `memorybot_template`s) + intent-gated management tools (`create_schedule`, `update_schedule`, `memory_action`) + server-side authorization and revision checks, alongside read-only tools (`search_memory`, `read_memory`, `list_schedules`).
- **Resumable Agent Loop**: Each `chat` task executes multi-turn model/tool rounds (default budgets: 8 model calls, 12 tool calls, 120s chat / 900s file timeout). Frozen inputs, outputs, and receipts persist per `step_no` in `bot_step`, while incremental deltas stream via `bot_event` (`Last-Event-ID` resume, `410 EVENT_CURSOR_EXPIRED` snapshot fallback, and `answer.reset` before tool rounds).

![memoryBot Agent Execution Loop](../assets/memorybot/agent-loop.svg)

#### Multi-Instance High Availability & Failover

Stateless HTTP intake instances and background execution workers (`ogmem bot worker`) scale independently:
- **Session Ordering & Lease Takeover**: Claiming a `chat` task locks `bot_session` to serialize turns by `seq` within a session while running different sessions concurrently across workers (`worker_concurrency` / `cluster_concurrency` / `tenant_concurrency`). Workers hold 30s DB leases renewed every 10s; if a worker crashes, another instance increments `attempt` after lease expiry and resumes from the last committed `bot_step` reusing stable `operation_id`s.
- **Idempotency & Confirmation State Machine**: Uncertain external memory writes transition to `waiting_confirmation`, allowing `recheck` receipt verification without duplicate mutations. Schedules enforce uniqueness on `(account_id, schedule_id, scheduled_at)` so multi-instance polling fires each due run exactly once.

![memoryBot Multi-Instance Deployment](../assets/memorybot/deployment.svg)
