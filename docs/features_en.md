# oGMemory Features & User Experience Guide

English | [中文](features.md)

oGMemory is a multi-tenant long-term memory and context management engine for AI Agents and enterprise applications. It helps systems persist long-term memory, govern long-conversation context, distill reusable skills and tool experience from execution traces, and unify access to code repositories, external knowledge bases, multimodal content, team shared spaces, and built-in interactive workspaces (Memory Viewer and memoryBot).

> This guide focuses on **product capabilities, copy-pasteable configuration snippets, HTTP / CLI workflows, and UI walkthroughs**. For underlying system architecture and protocol internals, see the [Architecture & Design Guide](architecture/README.md). For installation and environment variables, see [Quickstart](QUICKSTART.md) and [Configuration Reference](OGMEMORY_ENV_en.md).

---

## Feature Overview

| Capability Area | What You Get | Design Reference |
| --- | --- | --- |
| [Prerequisites: Tenant Setup & Authentication](#prerequisites-tenant-setup--authentication) | Multi-tenant hierarchy (`ROOT` → accounts → users → agents), API Key authentication, and identity headers. | [Architecture & Design](architecture/README.md) |
| [Memory Write](#memory-write) | Single-item, per-turn, and batch ingestion with idempotent write receipts; YAML schema categories; 4 extraction options (`fast`/`eager`/`lazy`/`deterministic`); Card Format, Two-Stage Node Processing, and Dreaming background maintenance. | [Architecture & Design](architecture/README.md) |
| [Memory Retrieval](#memory-retrieval) | `compose` / `query` / `read` and MCP retrieval; `deterministic` `message_evidence` and `owner_scope` disambiguation; L0/L1/L2 hierarchy; openGauss native BM25 / SQLite FTS5 hybrid RRF, `vector_free`, and JEV reranking. | [Decision Models](integrations/backends/decision-models.md) |
| [Memory Management & Cache Acceleration](#memory-management--cache-acceleration) | Paginated memory listing, soft-archive deletion, and opt-in AGFS CacheFS (Redis / DynamicProvider) read acceleration. | [CacheFS Setup](integrations/backends/cachefs-redis_en.md) |
| [Context Management](#context-management) | Rolling compression, Two-Stage Compaction, Large Tool-Result Externalization v2 with Artifact byte-range recall, TTL Cache-Delay, and Adaptive `Read`/`Bash` Output Filtering. | [Tool-Result Externalization](../features/tool_result_externalization/README.md) |
| [Skill Learning & Reuse](#skill-learning--reuse) | Trace sedimentation with Worked Examples IR, JSON & 20 MiB ZIP package validation/upload, MCP skill tools, and `ogmem skill` CLI synchronization. | [Architecture & Design](architecture/README.md) |
| [Tool & Experience Memory](#tool--experience-memory) | Distill tool parameter constraints (`tool_memory`/`tool_evidence`) and transferable problem-solving strategies (`experience`) from finalized traces, with exact `unit_key` grounding. | [Agent Memory Deployment](../deploy/agent-memory.md) |
| [Memory Relationship Network](#memory-relationship-network) | SQL `SemanticContextGraph` (one-hop / protected two-hop expansion) and heterogeneous `MemoryGraph` (provenance chains and incremental PageRank). | [Architecture & Design](architecture/README.md) |
| [Scene Memory](#scene-memory) | Automatically or manually group related memories of an activity into scenes with optimistic `revision` control, hot-reloadable configuration, `flush`, and `/memory-viewer/#scenes`. | [Architecture & Design](architecture/README.md) |
| [Code Understanding & Editing](#code-understanding--editing) | Allowlisted workspace sync, 4-way fused search (`full` / `candidate_local`), and exact source editing via MCP `ogm_edit_file`. | [MCP Integration](integrations/apis/mcp_en.md) |
| [Knowledge Base & Document Resources](#knowledge-base--document-resources) | External Knowledge Base (`ragflow`) with personal and account-shared KBs, member read/write ACLs, and document upload, replace, download, and search. | [Configuration Reference](OGMEMORY_ENV_en.md) |
| [Multimodal Memory](#multimodal-memory) | 13 built-in multimodal extraction operators, parallel & `when`-conditional DAG pipelines, and the M3 long-video episodic memory and QA pipeline. | [Architecture & Design](architecture/README.md) |
| [Memory Sharing & Access Control](#memory-sharing--access-control) | Agent sharing allowlists and full Team Shared Spaces (member management, source contribution, free-text rules, per-item ACLs, and background privacy redaction). | [Architecture & Design](architecture/README.md) |
| [Interactive Workspaces: Memory Viewer & memoryBot](#interactive-workspaces-memory-viewer--memorybot) | Browser console for tenant administration, knowledge bases, directory trees, monitoring and task management, plus the built-in memoryBot assistant (multi-source Q&A, templates, schedules, and multi-instance continuity). | [Deployment & Operations](deployment/deployment_operations_guide_en.md) |
| [Billing & Quotas (Memory Credits)](#billing--quotas-memory-credits) | Multi-tenant dual-ledger Memory Credits metering, versioned rate cards, hourly storage snapshots, progressive `QuotaGuard` & HMAC webhooks, and ROOT cost-margin analytics. | [Billing Guide (ZH)](guides/billing-credits.md) |
| [Client Integrations & Ecosystem](#client-integrations--ecosystem) | HTTP REST, Python SDK, MCP, and one-command onboarding for OpenClaw, Claude Code, Codex, OpenCode, DeepSeek Harness, Hermes, QwenPaw, Deep Agents, and ZCode. | [Integrations Overview](integrations/README.md) |

---

## Prerequisites: Tenant Setup & Authentication

Before using the features below, ensure your oGMemory HTTP server (default port `8090`), persistent storage, LLM, and Embedding backends are running (see [Quickstart](QUICKSTART.md) and [Configuration Reference](OGMEMORY_ENV_en.md)). Restart the service after merging YAML snippets; hot-reloadable scene configuration can be updated live via HTTP.

### Enable Role Control & Bootstrap Tenants

For production and multi-user deployments, enable `auth.role_control_enabled` to enforce strict isolation across **`ROOT` (Deployment Admin) → `accounts` (Tenants) → `users` → `agents`**:

```yaml
auth:
  role_control_enabled: true
  root_api_key: "<Server Root Key>"   # Or set via OG_ROOT_API_KEY env var
```

Use `ROOT_KEY` to create a tenant and its first admin, then use the tenant admin key to register members and Agents (you can also perform all of these steps visually in [Tenant Management](#tenant-management)):

```bash
export BASE="http://127.0.0.1:8090"
export ROOT_KEY="<Server Root Key>"

# 1. Create a tenant and its first tenant admin (response includes alice's user_key)
curl -fsS -X POST "$BASE/api/v1/admin/accounts" \
  -H "X-API-Key: $ROOT_KEY" -H "Content-Type: application/json" \
  -d '{"account_id":"acme","admin_user_id":"alice"}'

export ADMIN_KEY="<alice's user_key from response>"

# 2. Register a member user (role: ADMIN / MEMBER; response includes bob's user_key)
curl -fsS -X POST "$BASE/api/v1/admin/accounts/acme/users" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"user_id":"bob","role":"MEMBER"}'

# 3. Register an Agent and bind an owner (omit owner_user_id to leave unbound)
curl -fsS -X POST "$BASE/api/v1/admin/accounts/acme/agents" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"agent_id":"ops-agent","owner_user_id":"bob"}'
```

### Client Authentication & Standard Headers

| Header / Field | Purpose |
| --- | --- |
| `X-API-Key` or `Authorization: Bearer <key>` | Authenticates the caller; oGMemory API Keys are separate from upstream LLM / Embedding keys. |
| `X-Account-ID` / `X-User-ID` / `X-Agent-ID` | Identifies tenant, user, and Agent scope (when role control is active, account and user identity are authoritative from the key). |
| `sessionId` / `session_id` | Correlates multi-turn messages, compaction state, tool artifacts, and write receipts. |

> Verify connectivity and active scope with `curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/health"` and `GET /api/v1/memory-viewer/scope`.

---

## Memory Write

oGMemory transforms raw statements, dialogue turns, and business interactions into hierarchical long-term memories (`L0` abstract, `L1` overview, `L2` full content), automatically classifying and updating facts while preserving source provenance and idempotent write receipts.

### Ingestion Endpoints & Write Receipts

| Entry Point | Protocol / Route | Use Case & Key Parameters |
| --- | --- | --- |
| Explicit Single Write | `POST /api/v1/memories/write` | Accepts `text`, `agentId`, `sessionId`, `client_request_id`, `force_extract`, and `wait`. |
| End-of-Turn Submission | `POST /api/v1/after_turn` | Submits ordered `messages` (`role`/`content`) after an Agent turn; supports `forceExtract`, `wait`, and `clientRequestId`. |
| Batch Ingestion | `POST /api/v1/ingest_batch` | Bulk-loads historical messages, followed by `/after_turn` or session commit to trigger extraction. |
| MCP Write Tool | `ogm_write_memory` | Accepts `text` or `messages`; requires `mcp.enable_write_tools: true` or `mcp.default_toolset: read-write`. |
| Write Receipt Lookup | `GET /api/v1/sessions/{session_id}/write-requests[/{client_request_id}]` | Tracks ingestion status by `client_request_id`; replaying a completed request returns `status: duplicate` without double-writing. |

```bash
# Write a fact explicitly and wait for completion
curl -fsS -X POST "$BASE/api/v1/memories/write" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "agentId": "ops-agent",
    "sessionId": "release-s1",
    "text": "Remember: the order service uses Python and openGauss, releases every Thursday at 20:00, and requires API regression and security scans before release.",
    "client_request_id": "req-release-001",
    "force_extract": true,
    "wait": true
  }'

# Wait for background indexing and Outbox projection to finish
curl -fsS -X POST "$BASE/api/v1/call/wait_until_idle" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","sessionId":"release-s1","timeoutSeconds":30,"waitOutbox":true}'
```

### YAML Schema Categories

Memory schemas are defined under `extraction/schemas/definitions/*.yaml` and `agent_definitions/*.yaml` and routed by owner scope:

| Owner Scope | Categories (`category`) | Typical Content |
| --- | --- | --- |
| User Space (`users/{user_id}`) | `profile`, `preference`, `entity`, `event`, `fact`, `pattern`, `relation`, `session_summary`, `session_archive` | Identity/background, workflow preferences, projects/systems, dated events, general facts, reusable patterns, session summaries, and raw turn archives. |
| Agent Space (`agents/{agent_id}`) | `case`, `tool`, `experience`, `skill` | Troubleshooting cases, tool usage constraints, transferable task experience, and Agent Skills. |

### Four Extraction Options

Choose from four extraction engines/modes under `memory.extraction` based on latency, cost, and precision goals:

| Option | Configuration | Mechanism & Best Fit |
| --- | --- | --- |
| **`fast` (Server Default)** | `memory.extraction.mode: fast` | Combines card extraction and update decisions into a single core LLM call per batch—optimal latency/cost balance for production chat workloads. |
| **`eager` (Single / Dual-Pass)** | `memory.extraction.mode: eager`<br>`dual_pass_enabled: false \| true` | Extracts full candidates first, then executes merge decisions; set `dual_pass_enabled: true` to run two native extraction passes per span for higher recall on dense transcripts. |
| **`lazy` (Native LLM ReAct)** | `memory.extraction.mode: lazy` | The LLM reads existing memories on demand in a bounded ReAct loop before incremental edits/appends. With valid `decision` configuration and explicit `memory.extraction.decision_tool_selection_enabled` (default off), eligible paths use JEV to select tools before the loop starts. |
| **`deterministic` (spaCy + Source Span)** | `memory.extraction.engine: deterministic` | Avoids free-form LLM extraction by combining spaCy (`en_core_web_sm` / `zh_core_web_sm`) with deterministic rules while keeping **original source spans authoritative**. Requires the `deterministic` optional extra; `on_model_missing` accepts `error` (default strict check) or `rules_only`. |

```yaml
memory:
  extraction:
    mode: fast                       # fast (default) / eager / lazy
    dual_pass_enabled: false         # Enable two-pass native extraction in eager mode
    card_format_enabled: false       # Validate entity/preference cards and repair malformed output in background
    node_processing_enabled: false   # Run two-stage topic node processing after eager or lazy extraction
    # Optional deterministic extraction engine (install deterministic extra + spaCy models):
    # engine: deterministic
    # deterministic:
    #   spacy_model_en: en_core_web_sm
    #   spacy_model_zh: zh_core_web_sm
    #   on_model_missing: error      # error / rules_only
```

### Card Format & Two-Stage Node Processing

- **Card Format Validation (`card_format_enabled: true`)**: Enforces structured Markdown card contracts for `entity` and `preference` nodes and automatically recovers malformed model output asynchronously.
- **Two-Stage Node Processing (`node_processing_enabled: true`)**: Appends a dedicated topic-node consolidation stage after `eager` or `lazy` extraction to keep multi-topic conversations clean.

### Dreaming Background Consolidation

Enable Dreaming by setting `OGMEM_DREAMING_ENABLED=true` on the service process and restarting. Nodes enter background consolidation after index projection and undergo daily UTC sweeps across both SQL and AGFS backends (see [Dreaming Architecture (ZH)](architecture/dreaming.md) for scoring, temporal supersession, and authorized recall snapshot reuse):

| Observable Behavior | Trigger |
| --- | --- |
| Duplicate topics merge into one canonical node; complementary cards merge bullets & provenance with legacy URI aliases | Same authorized owner & scope confirmed semantically |
| Current recall returns updated facts while still-valid preferences on the same card remain visible | Provenance-backed dated correction closing the superseded fact interval |
| Independent `event`s promote to `pattern`; independent `case`s promote to Agent `experience` | Two or more independent authorized sources supporting the same fact |
| Cold memories remain searchable; unprotected low-value nodes soft-retire after grace periods and can be restored by owners | Daily UTC sweep combining 30-day access heat and value score |

For example, saving an address in Suzhou alongside a tea preference and later recording a dated move to Hangzhou ensures standard recall surfaces Hangzhou while preserving the tea preference; callers can also query historical valid facts at an ISO `as_of` timestamp or restore retired nodes:

```bash
# Read atomic facts valid at a specific ISO timestamp
curl -fsS -X POST "$BASE/api/v1/call/read_dreaming_memory" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","uri":"ctx://acme/users/bob/memories/entities/order-svc","as_of":"2026-01-15T00:00:00Z"}'

# Queue restoration of a retired memory in the requesting owner's space
curl -fsS -X POST "$BASE/api/v1/call/restore_dreaming_memory" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","uri":"ctx://acme/users/bob/memories/patterns/paging-rule"}'
```

---

## Memory Retrieval

oGMemory supports semantic search, hybrid lexical/vector fusion, vector-free search, and JEV evidence reranking, paired with L0/L1/L2 progressive disclosure to keep token usage bounded.

### Retrieval Entry Points

| Entry Point | Protocol / Route | Purpose |
| --- | --- | --- |
| Context Assembly | `POST /api/v1/compose` | Primary chat path: prefetches relevant memories within `tokenBudget` and outputs ready-to-send LLM `messages`. |
| Direct Query | `POST /api/v1/memories/query` | Natural-language search returning ranked hits (`uri`, `score`, `abstract`, `content_excerpt`) with `types`, `top_k` (`1–20`), and `score_threshold`. |
| Leveled Read | `POST /api/v1/memories/read` | Reads an exact `uri` at `level`: `abstract` (L0), `overview` (L1), `content` (L2), or `all` (`max_chars` `1–50000`). |
| MCP Tools | `ogm_query_memory` / `ogm_read_memory` | Standard MCP retrieval using `agent_id` and `session_id`; pass returned URIs verbatim to `ogm_read_memory`. |

```bash
# 1. Query matching entity memories
curl -fsS -X POST "$BASE/api/v1/memories/query" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","query":"What stack does the order service use and what checks run before release?","types":["entity"],"top_k":5}'

# 2. Read full L2 content for a returned URI
curl -fsS -X POST "$BASE/api/v1/memories/read" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","uri":"<uri from query hit>","level":"content","max_chars":12000}'
```

### Deterministic `message_evidence` & `case` Owner Disambiguation

- **`deterministic` `message_evidence`**: When using deterministic extraction, retrieval and context rendering attach a budget-bounded `message_evidence` payload containing quote-based excerpts directly from source turns for verifiable grounding.
- **`owner_scope` / `owner_agent_id` Disambiguation**: When reading short `case` URIs visible across multiple Agents or user scopes, pass `"owner_scope": "user"` or `"owner_agent_id": "<agent_id>"` in `POST /api/v1/memories/read` (or pass the canonical scoped URI) to resolve the exact owner node unambiguously.

### Hierarchy Expansion & Retrieval Modes

`retrieval.expand_hierarchy` (default `true`) controls whether search traverses L0/L1 parent directories before reading L2 leaves. Setting it to `false` restricts search strictly to L2 nodes (instance-level setting; restart every worker after changing it).

#### 1. Hybrid Retrieval (Vector + openGauss Native BM25 / SQLite FTS5 RRF)

Combines semantic paraphrasing recall with exact identifier/code matching. Keep the exact same `inverted_index` configuration on the API server and all Outbox workers:

```yaml
retrieval:
  mode: default
  hybrid_enabled: true
  expand_hierarchy: true
  vector_top_k: 100
  lexical_top_k: 50
  rrf_k: 60
  semantic_weight: 1.0
  lexical_weight: 1.0
  inverted_index:
    provider: opengauss_native       # openGauss RC3/LTS native BM25; or sqlite_fts
    options:
      connection_string: "host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=CHANGE_ME"
      table_name: lexical_index_opengauss_native
      # For sqlite_fts in default mode, use instead:
      # path: /data/ogmemory/lexical.db
```

#### 2. Vector-Free Mode (`vector_free`)

Run without an Embedding model or vector database on lightweight AGFS setups (`storage.backend: agfs`, `hybrid_enabled: false`; disable shared spaces, code retrieval, Scene Memory, and skill sedimentation):

```yaml
retrieval:
  mode: vector_free
  hybrid_enabled: false
  agfs_fts_ranker: literal           # literal (verified text match) or sqlite_bm25 (FTS5 BM25 order)
  inverted_index:
    provider: sqlite_fts             # sqlite_fts (process-local temp FTS5) or none (direct AGFS scan)
```

#### 3. JEV Decision Model Reranking

Enable JEV-compatible evidence reranking (official Jev, Vercel AI Gateway, or self-hosted Laya) for high-accuracy recall; see [Decision Models Reference](integrations/backends/decision-models.md):

```yaml
decision:
  provider: jev
  base_url: "https://ai-gateway.vercel.sh/typesafe"
  model: "typesafe-ai/jev"           # Provide secret via OGMEM_DECISION_API_KEY
  timeout_seconds: 30

retrieval:
  decision_rerank_enabled: true
```

---

## Memory Management & Cache Acceleration

### Pagination & Soft-Archive Deletion

Browse visible memories by category and cursor, inspect content, and archive unwanted entries with a full audit trail (`mode: archive`):

```bash
# Paginate user preferences (MCP equivalent: ogm_list_memories)
curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/memories?type=preference&limit=20"
# Continue with &cursor=<next_cursor> while truncated=true

# Soft-archive a confirmed URI (MCP: ogm_delete_memory, requires mcp.enable_delete_tools: true)
curl -fsS -X POST "$BASE/api/v1/memories/delete" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "agentId": "ops-agent",
    "sessionId": "manage-s1",
    "uri": "<confirmed exact memory URI>",
    "reason": "User requested removal of this preference"
  }'
```

### Opt-In AGFS CacheFS Read Acceleration

When running on AGFS, you can enable **CacheFS** in the AGFS server configuration (`config/agfs/config.reference.yaml`) to accelerate full reads (`Read(0, -1)`) of hot small files and directory listings via Redis or a native DynamicProvider.

- **Single-Writer Requirement**: Requires a **single AGFS instance with exclusive write ownership** over the configured LocalFS, S3FS, or SQLite SQLFS mount (multiple Python HTTP clients may share that AGFS instance; never run an embedded AGFS or mutate underlying files directly).
- **Safe Bypass & Fault Recovery**: Lock/lease coordination files, staging files, writable streams/handles, and `fresh=true` directory reads automatically bypass cache. Internal S3FS/SQLFS plugin caches are disabled automatically when wrapped. On Redis outage, CacheFS degrades transparently to the backend and recovers with a fresh epoch once bounded 1-second health probes succeed (no `FLUSHDB` required).

Add to the YAML passed to `agfs-server -c` (supports `redis` or trusted native `dynamic` adapters conforming to `cache_runtime/include/cache_provider_v1.h`):

```yaml
cache:
  provider: redis                    # Or dynamic (supply library & endpoint in params)
  command_timeout_ms: 50
  max_inflight: 32
  params:
    mode: standalone
    endpoints: ["redis://127.0.0.1:6379"]   # Use rediss:// cross-host with minimal ACL (GETRANGE/GET/SET/DEL/PING)
    pool_size: 32
    connect_timeout_ms: 1000
    # password_env: OGMEM_CACHE_REDIS_PASSWORD

cachefs:
  enabled: true
  namespace: ogmemory-prod           # Deployment keyspace isolation
  mounts: [/local]                   # localfs, s3fs, or SQLite sqlfs
  max_file_size_bytes: 1048576       # Default 1 MiB (max 16 MiB)
  max_dir_entries: 4096
  max_dir_encoded_bytes: 4194304
  file_ttl_seconds: 300              # Max 86400s
  dir_ttl_seconds: 30
  traversal_mode: backend
  bypass_prefixes: []
```

**Observability & Rollback**:

```bash
# Inspect per-mount Hits / Misses / Bypasses / Failures / Fills / Coalesced / Epochs
curl -fsS http://127.0.0.1:1833/api/v1/cachefs/stats
```

To roll back without data loss, set `cachefs.enabled: false` and restart AGFS; on-disk storage format is unchanged and shared Redis does not need flushing.

---

## Context Management

Context management spans the entire conversation lifecycle—from per-turn prefetching and rolling compaction to externalizing oversized tool outputs—so Agents stay sharp within tight token budgets.

### Session Lifecycle & Two-Stage Compaction

```yaml
memory:
  prefetch_enabled: true
  prefetch_top_k: 5
  rolling_compress_enabled: true
  compact_prepare_token_ttl: 300
```

Standard integration loop: **`/api/v1/prefetch` (optional warm-up) → `/api/v1/compose` (budget-aware prompt assembly) → LLM call → `/api/v1/after_turn` (commit turn) → `/api/v1/dispose` (flush and release session state)**.

For long sessions, execute **Two-Stage Compaction** to prevent race conditions with concurrent writes:

```bash
# Stage 1: Prepare compaction and obtain a one-time prepareToken
TOKEN=$(curl -fsS -X POST "$BASE/api/v1/prepare_compaction" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","sessionId":"release-s1","summaryMaxChars":2000,"shortTermIndexMode":"sync"}' \
  | jq -er '.prepareToken')

# Stage 2: Commit compaction with the token
curl -fsS -X POST "$BASE/api/v1/compact" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d "{\"agentId\":\"ops-agent\",\"sessionId\":\"release-s1\",\"prepareToken\":\"$TOKEN\",\"tokenBudget\":8000,\"summaryMaxChars\":2000,\"shortTermIndexMode\":\"sync\"}"
```

### Large Tool-Result Externalization v2 & Artifact Byte-Range Recall

When enabled, tool outputs exceeding `single_result_chars` (default `20000`) are persisted as Artifacts before the first model call and replaced with a bounded synopsis + key evidence stub. Agents can search or recall exact byte ranges on demand (see [Tool-Result Externalization](../features/tool_result_externalization/README.md)):

```yaml
tool_result_externalization:
  enabled: true
  first_view_enabled: true           # Govern qualifying outputs before their first LLM request
  single_result_chars: 20000
  synopsis_max_chars: 2000
  stub_summary_turn_chars: 12000
  read_default_bytes: 32768
```

```bash
# 1. Govern a large tool output before passing it to the model
curl -fsS -X POST "$BASE/api/v1/govern_first_view_tool_result" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","sessionId":"s1","adapterId":"cli-host","turnId":"t1","toolCallId":"c1","toolName":"run_tests","content":"<oversized log>"}'

# 2. List Artifacts, search within Artifacts, or recall exact byte ranges
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/sessions/s1/tool-results?agentId=ops-agent"
curl -fsS -X POST "$BASE/api/v1/sessions/s1/tool-results/search" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","query":"AssertionError","top_k":5}'
curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/sessions/s1/tool-results/<artifact_id>?agentId=ops-agent&offset_bytes=0&length_bytes=32768"
```

### TTL Cache-Delay & Adaptive `Read` / `Bash` Filtering

- **TTL Cache-Delay**: Defers compaction of medium-sized tool results while upstream prompt-prefix KV cache is still hot (see [Tool-Result Optimization](../features/tool_result_optimization/README.md)):

```yaml
tool_result_optimization:
  cache_delay:
    enabled: true
    delayed_result_chars: 2000
    idle_ttl_seconds: 300
```

- **Adaptive `Read` / `Bash` Output Filter**: Shortens verbose file reads, test suites, git diffs, and stack traces while preserving full recoverable originals under a returned `memory_uri`:

```yaml
features:
  tool_output_filter:
    enabled: true
    read_enabled: true
    bash_enabled: true
    adaptive_enabled: true
    read_min_chars: 8000
    bash_min_chars: 8000
```

Call `POST /api/v1/filter_read` (`relative_path`, `content`), `POST /api/v1/filter_bash` (`command`, `output`, `exit_code`), and recover full text via `POST /api/v1/tool_output_original` with the returned `memory_uri`.

---

## Skill Learning & Reuse

Package repeatable operating procedures and helper scripts as **Agent Skills** (`SKILL.md` plus optional `scripts/` and `assets/`). Skills can be manually uploaded into `imported` or automatically distilled from successful execution traces into `generated`, sharing one discovery and read surface.

### Package Validation, Upload & Updates (JSON / 20 MiB ZIP)

Upload multi-file JSON packages or ZIP archives (max **20 MiB** per package) using an account Admin Key or skill-publisher credential:

```bash
# 1. Validate a JSON skill package
curl -fsS -X POST "$BASE/api/v1/skills/validate?agent_id=ops-agent" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{
    "data": {
      "files": [
        {"path": "SKILL.md", "content": "---\nname: release-checklist\ndescription: Run pre-release regression and health checks\n---\n\n# Release Checklist\n\n1. Run API regression tests.\n2. Verify service health."},
        {"path": "assets/checks.json", "content": "{\"checks\":[\"regression\",\"health\"]}", "media_type": "application/json"}
      ]
    }
  }'

# 2. Install (action=create, version=1; update via PUT /api/v1/skills/release-checklist)
curl -fsS -X POST "$BASE/api/v1/skills?agent_id=ops-agent" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '<same JSON payload>'

# Or upload a ZIP archive (<= 20 MiB)
curl -fsS -X POST "$BASE/api/v1/skills?agent_id=ops-agent" \
  -H "X-API-Key: $ADMIN_KEY" -F "file=@release-checklist.zip"

# 3. Search, read SKILL.md or attachments, and delete
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/skills?agent_id=ops-agent&q=release&limit=10"
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/skills/release-checklist?agent_id=ops-agent&source=imported"
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/skills/release-checklist/assets/checks.json?agent_id=ops-agent"
curl -fsS -X DELETE -H "X-API-Key: $ADMIN_KEY" "$BASE/api/v1/skills/release-checklist?agent_id=ops-agent&source=imported"
```

### Trace Sedimentation & Worked Examples IR

When enabled, oGMemory scans finalized execution traces reported to `POST /api/v1/trace/events` (trace hooks must set `OGMEM_TRACE_CAPTURE_CONTENT=1`), builds **Worked Examples IR**, renders `SKILL.md`, and publishes reviewed skills into `generated`.

> Multi-instance coordination requires SQL storage; when enabling sedimentation on AGFS, set `service.workers: 1`.

```yaml
skills:
  sedimentation:
    enabled: true
    worked_examples_enabled: true    # Build Example IR from the first qualifying trace and render in SKILL.md
    min_evidence_turns: 1
    min_distinct_sessions: 1
    turn_score_threshold: 0.85
    publish_score_threshold: 0.90
    # sync_target: ~/.agents/skills  # Optional default directory for ogmem skill sync
```

Inspect pending and reviewed candidates with `GET /api/v1/skill-candidates?agent_id=ops-agent`.

### MCP Skill Tools & `ogmem skill` CLI

- **MCP Tools**: `ogm_list_skills`, `ogm_search_skills`, `ogm_read_skill` (read-only); `ogm_install_skill`, `ogm_update_skill` (`mcp.enable_write_tools: true`); `ogm_delete_skill` (`mcp.enable_delete_tools: true`).
- **CLI Synchronization**: Inspect skills/candidates and atomically sync `generated` skills into a local directory (guarded by `.ogmemory-managed-skills.json` so unmanaged local skills are never overwritten):

```bash
ogmem skill list --query release --limit 20
ogmem skill show release-checklist --source generated --raw
ogmem skill candidates --state pending
ogmem skill sync --target-dir ~/.agents/skills --dry-run
ogmem skill sync --target-dir ~/.agents/skills --prune
```

---

## Tool & Experience Memory

With Agent Memory enabled, oGMemory distills finalized execution traces (`tool_start`, `tool_success`, `assistant_reasoning`, `turn_end`) into two specialized knowledge stores:

- **`tool_memory` / `tool_evidence`**: Captures verified tool argument constraints, response schemas, pagination cursor rules, and failure modes, each tagged with `unit_key`, `unit_revision`, and call-level `grounding`.
- **`experience`**: Captures transferable multi-step troubleshooting and execution strategies across tools and tasks.

```yaml
agent_memory:
  enabled: true                      # Or set OGMEM_AGENT_MEMORY_ENABLED=true
```

Report trace events via `POST /api/v1/trace/events`, then search `/api/v1/memories/query` with `types: ["tool_evidence"]` or `["experience"]`. Whenever a search hit contains `unit_key`, pass it verbatim to `POST /api/v1/memories/read` (or MCP `ogm_read_memory`) to fetch the exact knowledge unit and its source grounding:

```bash
curl -fsS -X POST "$BASE/api/v1/memories/read" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","uri":"<hit URI>","unit_key":"<hit unit_key>","level":"content","max_chars":10000}'
```

See [Agent Memory Deployment](../deploy/agent-memory.md) for full end-to-end wiring.

---

## Memory Relationship Network

oGMemory offers two complementary graph systems for conversational knowledge expansion and multimodal provenance:

### 1. SQL Semantic Context Graph (`SemanticContextGraph`)

Available when `storage.backend: sql`. Persists directed semantic edges between canonical `ContextNode`s and maintains edge vector projections via Outbox (`PROJECT_GRAPH`). At retrieval time, appends **one-hop and protected two-hop semantic neighbors** without displacing native ranking, strictly enforcing caller tenant, directory, and category filters:

```yaml
graph:
  backend: sql                       # none (default) / sql (requires storage.backend: sql)
  enable_expansion: true
  expand_top_k: 5                    # Seed anchor cap (1–5)
  expand_limit: 3                    # Max expanded neighbors (1–3)
  min_weight: 0.0
  edge_similarity_threshold: 0.35
  supplement_enabled: true
```

### 2. Heterogeneous Memory Graph (`MemoryGraph`)

Built on `GraphService` with `SQLGraphStore` (production) or `MemoryGraphStore` (local/unit tests) to model multimodal assets, operator extractions, and memory evolution with incremental PageRank confidence:

| Graph Element | Types | Meaning |
| --- | --- | --- |
| Nodes (`GraphNodeType`) | `RawNode` / `ExtractedNode` / `MemoryNode` | Raw multimodal inputs (`prompt`, `image`, `video`, `document`, `webpage`, `audio`) → structured operator outputs → consolidated memories. |
| Edges (`GraphEdgeType`) | `extracted_from` / `supports` / `evolves` / `references` | Extraction origin, evidence support, memory version evolution, and custom references; inspect full lineage with `get_supporting_chain()`. |

---

## Scene Memory

Scene Memory links scattered memories belonging to the same event, release, or project into cohesive scenes—complete with title, summary, time bounds, optimistic revision, and member references—for both automated synthesis and manual curation.

### Enabling & Runtime Flow

Scene Memory runs on SQL ContextFS (PostgreSQL or [openGauss](OGMEMORY_ENV_en.md#opengauss-700-version-matrix--empty-db-acceptance)), reusing the main SQL pool to persist scene snapshots, worker leases, idempotent notification keys, and configuration history:

```yaml
scene:
  enabled: true                      # Or override with OGMEM_SCENE_ENABLED=true
  options:
    analysis_trigger_tokens: 4096    # Pending token threshold before scene analysis runs
    max_pending_nodes: 32            # Bounded evidence window size per batch
    max_llm_calls_per_batch: 3       # Per-batch LLM call budget
    lexical_enabled: false           # true uses openGauss native lexical table scene_lexical_v1 (hot-reloadable)
```

**Background Execution & Recall Flow**:

1. After standard memories finish vector indexing, the Outbox delivers idempotent scene notifications.
2. Background workers aggregate a bounded evidence window per `owner_space`, acquire and renew leases, run pre-checks, make clustering decisions, and perform quality review.
3. Publishing checks the task lease, scene `revision`, and member canonical versions; `WAIT` retains evidence for future turns, while `429` rate limits stop the current worker cleanly.
4. Retrieval combines semantic, lexical, and direct member hits to pull in same-scene context while reserving direct-evidence quota. Passing `"waitScenes": true` to `/api/v1/call/wait_until_idle` waits for active scene queues and reports `scenes` status.

### Management APIs & Optimistic Concurrency

All scene mutations share standard API-Key authentication and require the latest `revision` (conflicts return HTTP `409`; re-read and retry):

| Method & Path | Purpose |
| --- | --- |
| `GET /api/v1/scenes?owner_space=user:alice&offset=0&limit=20` | List scenes and current `revision` (`limit` `1–100`). |
| `POST /api/v1/scenes` | Create a custom scene (members must be indexed canonical memories in the same tenant and `owner_space`; up to 64 by default). |
| `PUT /api/v1/scenes/{scene_id}` | Update title, description, or members; refreshes scene vectors while keeping existing time bounds. |
| `DELETE /api/v1/scenes/{scene_id}` | Archive a scene using `owner_space` and current `revision`. |
| `GET / PUT /api/v1/scenes/configuration` | Inspect or **hot-reload** per-owner scene options (using the configuration's own `revision`). |
| `GET /api/v1/scenes/status` | Inspect queue backlog, active runs, and rate-limit halt status. |
| `POST /api/v1/scenes/flush` | Trigger immediate analysis for pending evidence (`{}` for current user or specify `owner_space`). |

```bash
# Create a custom scene
curl -fsS -X POST "$BASE/api/v1/scenes" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "owner_space": "user:bob",
    "revision": 0,
    "title": "Order Service Release Prep",
    "description": "Release review, API regression, and rollback drill milestones.",
    "member_uris": ["ctx://acme/users/bob/memories/events/release-review"]
  }'

# Hot-reload trigger threshold without restarting
curl -fsS -X PUT "$BASE/api/v1/scenes/configuration" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"owner_space":"user:bob","revision":0,"values":{"analysis_trigger_tokens":2048}}'

# Flush pending evidence immediately
curl -fsS -X POST "$BASE/api/v1/scenes/flush" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"owner_space":"user:bob"}'
```

Open **`/memory-viewer/#scenes`** in your browser to switch between user/Agent spaces, paginate scenes, and drill directly into member memory details.

---

## Code Understanding & Editing

Connect code repositories to oGMemory so Agents can locate implementations via 4-way fused search, read file-and-line grounded snippets, and apply targeted edits over MCP.

### Allowlist Sync Configuration

Local workspace registration is **fail-closed**: empty `code_workspace_allowed_roots` blocks all registrations, and `/` is prohibited:

```yaml
features:
  code_resources_enabled: true
  code_workspace_allowed_roots: ["/srv/workspaces/payment-service"]
  code_sync_enabled: true
  code_retrieval_enabled: true
  code_retrieval:
    mode: full                       # full (persistent index) or candidate_local (single-root request-local vectors)
    fusion_mode: weighted_rrf        # semantic(0.33) + bm25(0.17) + symbolic(0.17) + graph(0.33)
    result_limit: 5
    snippet_chars: 1200
    batch_chars: 8000
mcp:
  enable_code_edit_tools: true       # Expose MCP ogm_edit_file tool
  candidate_search_default_deadline_ms: 90000   # Default deadline for candidate_local via MCP (keep below client timeout)
```

### Register, 4-Way Fused Search & MCP Editing

```bash
# 1. Register a workspace and wait until index_visible (requires account Admin Key; use trigger_mode=hybrid & watch_enabled=true for live watching)
curl -fsS -X POST "$BASE/api/v1/resources/code/sync/registrations" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"path":"/srv/workspaces/payment-service","name":"payment-svc","trigger_mode":"manual","watch_enabled":false,"wait_mode":"index_visible","agentId":"ops-agent"}'

# 2. Trigger incremental sync
curl -fsS -X POST "$BASE/api/v1/resources/code/sync" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"root_id":"<root_id from registration>","wait_mode":"index_visible","agentId":"ops-agent"}'

# 3. Run 4-way fused search (narrow with scope.root_slugs, paths, glob_patterns, grep_terms)
curl -fsS -X POST "$BASE/api/v1/resources/code/search" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"query":"calculate_total","scope":{"root_slugs":["payment-svc"]},"budget":{"result_limit":5,"snippet_chars":1200,"batch_chars":3600},"agentId":"ops-agent"}'

# 4. Read exact code snippet
curl -fsS -X POST "$BASE/api/v1/resources/code/snippet" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"uri":"<evidence uri>","max_chars":1200,"agentId":"ops-agent"}'
```

- **`full` vs `candidate_local`**: `full` queries persistent multi-signal indexes across repositories; `candidate_local` runs request-local candidate discovery and embedding against a single `manual`, watch-disabled workspace with minimal index maintenance.
- **Exact Editing (`ogm_edit_file`)**: Pass the exact `locator` returned by `/resources/code/search` into MCP tool `ogm_edit_file` with `old_string`, `new_string`, and `replace_all`, then re-sync so subsequent queries reflect the updated source.
- **Canonical Path Exclusivity**: Registration resolves symlinks and `..` to canonical paths. A new registration cannot match or nest inside/above any existing registration across tenants (returns HTTP `409` without disclosing the conflicting tenant), while independent sibling directories may be registered separately. Under HTTP AGFS behind a load balancer, route a given registration request to the same lock-holding AGFS instance, and pause registration traffic during cross-version upgrades while auditing existing registrations.

---

## Knowledge Base & Document Resources

oGMemory provides multi-tenant personal and shared document knowledge bases with member ACLs and chunked search, currently shipped via **External Knowledge Base mode (`knowledge_base.mode: external`, backed by RAGFlow)**.

> [!IMPORTANT]
> The default `knowledge_base.mode: local` does not serve document operations yet and returns **HTTP 503** (`Local knowledge base document operations are unavailable`). Enable `auth.role_control_enabled: true` and configure an external RAGFlow backend before using Knowledge Base endpoints or UI.

### External Knowledge Base Configuration (RAGFlow)

```yaml
auth:
  role_control_enabled: true

knowledge_base:
  mode: external                     # Or set OGMEM_KNOWLEDGE_BASE_MODE=external
  external:
    provider: ragflow                # OGMEM_KNOWLEDGE_BASE_EXTERNAL_PROVIDER
    base_url: "https://ragflow.example.com"  # OGMEM_KNOWLEDGE_BASE_EXTERNAL_BASE_URL
    # Supply the RAGFlow API token via OGMEM_KNOWLEDGE_BASE_EXTERNAL_API_KEY
    account_namespaces:              # Optional: bind each account's default shared KB to an existing RAGFlow dataset_id
      acme: "private-dataset-id"
```

### Knowledge Base Catalog, Member ACL & Document Endpoints

| Method & Path | Access Control & Purpose |
| --- | --- |
| `GET /api/v1/knowledge-bases` | List readable personal (`private`) and shared (`shared`) knowledge bases plus caller capabilities. |
| `POST /api/v1/knowledge-bases` | Create a KB: `visibility: "private"` requires a registered user key; `visibility: "shared"` requires Account Admin or ROOT. |
| `PATCH / DELETE /api/v1/knowledge-bases/{knowledge_base_id}` | Rename, update members, or delete an **empty, non-default** KB (requires `manage` permission). |
| `GET /api/v1/knowledge-bases/{id}/members?q=...` | List granted members and searchable active account user candidates for a shared KB. |
| `PUT / DELETE /api/v1/knowledge-bases/{id}/members/{user_id}` | Grant/update member permission (`{"permission": "read" | "write"}`) or revoke access. |
| `GET /api/v1/resources/documents/scope` | Inspect accessible accounts for document resources (ROOT can switch accounts). |
| `GET / POST /api/v1/resources/documents?knowledge_base_id={id}` | List documents (`page`, `page_size` `1–100`) or upload a file via `multipart/form-data` (`file` field) for async indexing. |
| `GET / PUT / DELETE /api/v1/resources/documents/{resource_id}?knowledge_base_id={id}` | Check indexing status (`index_state`, `chunk_count`), replace source file (preserving `uri`), or delete document. |
| `GET /api/v1/resources/documents/{resource_id}/content?knowledge_base_id={id}` | Download the original uploaded document. |
| `POST /api/v1/resources/documents/search?knowledge_base_id={id}` | Search within the selected KB (`query` `1–2000` chars, `limit` `1–100`) and return matched chunks and sources. |

```bash
# Create a personal KB, upload a PDF, and search it
KB_ID=$(curl -fsS -X POST "$BASE/api/v1/knowledge-bases" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"name":"Engineering Design Docs","visibility":"private"}' | jq -er '.id')

curl -fsS -X POST "$BASE/api/v1/resources/documents?knowledge_base_id=$KB_ID" \
  -H "X-API-Key: $USER_KEY" -F "file=@architecture.pdf"

curl -fsS -X POST "$BASE/api/v1/resources/documents/search?knowledge_base_id=$KB_ID" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"query":"disaster recovery failover steps","limit":5}'
```

Manage knowledge bases visually in Memory Viewer at **`/memory-viewer/#knowledge`** (**Resource Management / 资源管理**).

---

## Multimodal Memory

oGMemory converts documents, images, audio, and video into a searchable heterogeneous memory graph using composable operators, preserving full provenance back to raw files, visual frames, and timestamps.

### 13 Built-In Extraction Operators

| Modality | Operator ID (`operator_type`) | Default Backend & Capability |
| --- | --- | --- |
| Text / General | `prompt_analyzer` | Prompt-driven LLM structured extraction. |
| Document (`document`) | `document_structure` | Pure-Python heading and section parser. |
| Image (`image`) | `image_caption` | Semantic image captioning (plug in vision backend). |
| Image (`image`) | `object_detection` | Object detection and bounding boxes. |
| Image (`image`) | `face_detection` | Face detection and localization. |
| Image (`image`) | `pose_detection` | Human pose keypoint estimation. |
| Image (`image`) | `ocr` | Optical character recognition. |
| Video (`video`) | `video_frame_extractor` | Interval-based keyframe extraction via OpenCV. |
| Video (`video`) | `audio_extractor` | Audio track extraction via FFmpeg. |
| Audio (`audio`) | `voice_segmentation` | RMS-energy Voice Activity Detection (VAD) segmentation. |
| Audio (`audio`) | `voice_asr` | Speech-to-text transcription (`faster-whisper` / `openai_http`). |
| Audio (`audio`) | `speaker_diarization` | Speaker diarization (`pyannote.audio 3.1`). |
| Audio (`audio`) | `speaker_embedding` | Speaker voiceprint embeddings (`speechbrain` ECAPA-TDNN). |

> An additional `episodic_memory_generator` operator is instantiated by M3 video pipelines with a configured multimodal LLM to generate timestamped episodic clip memories.

### Operator HTTP API & Conditional DAG Pipelines

Use `/api/v1/operators` to discover operators, run single steps, or execute sync/async DAG pipelines with **`parallel` groups**, **`alias` bindings**, and **`when` expressions** (`results.<alias>.ok`, `confidence`, `skipped` combined with `and`/`or`/`not` and comparison operators):

```bash
# Discover registered operators (optional raw_type filter)
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/operators?raw_type=image"

# Run a DAG pipeline with parallel steps and conditional `when` execution
# (For long jobs, call /api/v1/operators/pipelines/run_async and poll /api/v1/operators/tasks/{task_id})
curl -fsS -X POST "$BASE/api/v1/operators/pipelines/run" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "raw_node_id": "<existing RawNode ID>",
    "write_to_graph": true,
    "pipeline": {
      "steps": [
        {
          "parallel": [
            {"operator": "object_detection", "alias": "detect"},
            {"operator": "image_caption", "alias": "caption"}
          ]
        },
        {
          "operator": "ocr",
          "alias": "text_ocr",
          "when": "results.detect.ok and results.detect.confidence >= 0.7"
        }
      ]
    }
  }'
```

### M3 Long-Video Episodic Pipeline & QA

Long-video ingestion requires FFmpeg, `opencv-python-headless`, and `numpy`. For combined audio + CV pipelines, install the `cv` and `asr` extras and select `config/m3/pipelines/video_episodic_full.yaml`. M3 embeddings support `openai`, `st`, and `volcengine` (`volcengine-python-sdk[ark]`).

Create an M3 configuration file `m3.yaml`:

```yaml
m3:
  episodic_llm:
    provider: openai
    model: "${OGMEM_VISION_MODEL}"
    base_url: "${OGMEM_VISION_BASE_URL}"
    api_key: "${OGMEM_VISION_API_KEY}"
  qa_llm:
    provider: openai
    model: "${OGMEM_QA_MODEL}"
    base_url: "${OGMEM_QA_BASE_URL}"
    api_key: "${OGMEM_QA_API_KEY}"
  embedding:
    provider: openai                 # openai / st / volcengine
    model: "${OGMEM_M3_EMBEDDING_MODEL}"
    base_url: "${OGMEM_M3_EMBEDDING_BASE_URL}"
    api_key: "${OGMEM_M3_EMBEDDING_API_KEY}"
    dimension: 1024
  graph_store:
    connection_string: "${OGMEM_GRAPH_CONNECTION_STRING}"
  vector_index:
    backend: opengauss               # opengauss or pgvector
    table_name: m3_episodic_vectors
vector_db:
  connection_string: "${OGMEM_M3_VECTOR_CONNECTION_STRING}"
```

Run video memory construction and ReAct cross-clip QA:

```bash
# 1. Ingest video clips, generate episodic memories, and build vector index
python -m m3.run_video_pipeline \
  --video /path/to/demo.mp4 --video-id demo-001 \
  --seconds 30 --clip-seconds 10 --work-dir ./m3-work \
  --pipeline config/m3/pipelines/video_episodic.yaml \
  --config ./m3.yaml --graph-store sql --account-id acme \
  --no-audio --disable-stage extract_audio --build-index

# 2. Run ReAct QA against the built memory graph (questions.json maps video_id -> qa_list)
python -c 'from m3.qa import main_react_qa; raise SystemExit(main_react_qa())' \
  --annotations ./questions.json --video demo-001 \
  --config ./m3.yaml --graph-store sql --account-id acme \
  --output-jsonl ./qa-results.jsonl
```

Each JSONL output row contains `predicted_answer`, `search_rounds`, and traceable `search_history` evidence nodes.

---

## Memory Sharing & Access Control

Tenants serve as strict isolation boundaries. Within a tenant, oGMemory provides two complementary sharing patterns:

| Mechanism | What Is Shared | Management Entry | Access Model & Recall |
| --- | --- | --- | --- |
| **Team Shared Spaces** | Synthesized team memories generated from authorized sources using free-text rules | Memory Viewer "Team Spaces" or `/management/spaces` | Membership + source contribution grants + per-item ACL; `POST /api/spaces/search` or MCP `search_shared_memory` |
| **Agent Sharing** | Existing skills, tool knowledge, and experiences under allowlisted Agents | `sharing.agent_shared_mode` + `sharing.agent_shared_list` | Shared read access for users in the tenant via standard memory & skill APIs |

### Agent Sharing Configuration

Add team-wide Agents to `sharing.agent_shared_list` and restart the service. Every user in the tenant can read skills and experiences from those Agents using their own `user_key` while personal user memories remain strictly private:

```yaml
auth:
  role_control_enabled: true
sharing:
  agent_shared_mode: "user"          # off (default) / user
  agent_shared_list:
    - "agent-shared-ops"
    - "agent-shared-release"
```

Verify active settings via `GET /api/v1/admin/config/agent-sharing` and review administrative events via `GET /api/v1/admin/accounts/{account_id}/audit-logs`.

### Team Shared Spaces

Team Shared Spaces separate three controls cleanly: **Member Management** governs team membership; **Source Contribution** governs which raw memories may be synthesized (joining a team never exposes members' private raw memories); **Read Permissions** on each generated team memory govern who can read the final output.

#### 1. Configuration & Management Gateway Startup

Team Spaces run on openGauss + AGFS (openGauss stores registry, permissions, jobs, and vector indexes; AGFS stores content versions) or pure SQL. Multi-replica deployments must share the same `OGMEM_SPACE_CURSOR_SECRET` for signed pagination cursors:

```yaml
shared_spaces:
  enabled: true
storage:
  backend: agfs                      # agfs or sql
  dialect: opengauss
  pool_size: 5
agfs:
  base_url: http://127.0.0.1:1833
  mount_prefix: /local/plugin
vector_db:
  type: opengauss
  dimension: 1024
  table_name: vector_index
auth:
  role_control_enabled: true
```

```bash
export OGMEM_CONFIG=./ogmem.yaml
export STORAGE_DB_CONNECTION_STRING='host=127.0.0.1 port=5432 dbname=ogmemory user=ogmemory password=YOUR_PASSWORD'
export VECTOR_DB_CONNECTION_STRING="$STORAGE_DB_CONNECTION_STRING"
export OG_ROOT_API_KEY='YOUR_ROOT_KEY'
python -m server.management_app      # Listens on 127.0.0.1:8091; serves Viewer, /management/spaces & /api/spaces/search
```

#### 2. Six-Step UI Walkthrough

Open `http://127.0.0.1:8091/memory-viewer/`, connect with a registered tenant user's API Key, and navigate to **Team Spaces (团队空间)**:

**Step 1: Create a Team Space** — Click **Create Team Space**, enter a space ID (up to 64 chars) and a tenant-unique display name (up to 128 chars). The creator automatically becomes the space owner.

![Create Team Space](images/team-spaces/01-create.png)

**Step 2: Manage Members** — In **Add Registered Members**, filter active tenant users and Agents by keyword or principal type (selections persist across pages). Assign each user the **Team Member (`团队成员`)** or **Team Admin (`团队管理员`)** role (Agents join as members) and click **Save Members**.

![Select and Manage Registered Members](images/team-spaces/02-members.png)

**Step 3: Authorize Source Contributions** — Click **Add Source Contribution**, choose an authorized principal and the actual memory categories produced by that source (e.g., `case, event, entity` for native user memories or `experience` for native Agent memories), set state to **Active**, and save. Users can authorize their own memories and owned Agents; tenant admins can authorize on their behalf.

![Configure Source Contributions](images/team-spaces/03-sources.png)

**Step 4: Define Free-Text Generation Rules** — Under **Rules**, click **Add Rule** and describe what knowledge to distill and how to structure Markdown output in plain language. Member and source updates automatically refresh pipeline inputs without altering rule revisions until explicitly saved.

![Free-Text Rule Editor](images/team-spaces/04-rule.png)

**Step 5: Search & Browse Team Memories** — Once authorized sources produce memories via standard ingestion, background workers synthesize, update, and index team memories. Search supports **Keyword** (full-text + CJK substring), **Semantic** (Embedding similarity), and **Hybrid** (rank fusion) modes; click **View Details** to read full content.

![Team Memories List and Search](images/team-spaces/05-memories.png)

**Step 6: Per-Item Read Permissions (ACL) & Removal** — Inside item details, managers can switch **Read Permissions** between **Inherit Team Permissions** and **Restricted Readers** (selecting specific allowed readers). Manual ACLs carry forward across updates to the same item. Removing a member pauses their source contributions and triggers recomputation from remaining valid sources.

![Team Memory Read Permissions](images/team-spaces/06-permissions.png)

#### 3. Permission Matrix

| Action | Allowed Principals |
| --- | --- |
| Read team memories with inherited permissions | Active team members, Team Owner, Team Admin, Tenant Admin |
| Read restricted team memories | Explicitly listed active readers, Team Owner, Team Admin, Tenant Admin |
| Manage members, rules, item read permissions, and space name | Team Owner, Team Admin, Tenant Admin |
| Authorize or edit source contributions | Source user, Agent owner, Tenant Admin |
| Delete source contributions | Source owner, Team Owner, Team Admin, Tenant Admin |
| Archive, transfer ownership, or delete space | Team Owner, Tenant Admin |

> Delegated Agent search (requests passing `X-Agent-Id`) requires **both** the calling user and the Agent to satisfy team membership and per-item read permissions.

#### 4. HTTP / MCP API & Concurrency Headers

| Operation | Method & Path | Revision Source & Required Headers |
| --- | --- | --- |
| Create team space | `POST /management/spaces` | `Idempotency-Key` |
| Create source contribution / rule | `PUT /management/spaces/{space_id}/sources/{binding_id}`<br>`PUT /management/spaces/{space_id}/rules/{rule_id}` | `Idempotency-Key`, `If-None-Match: *` |
| Update members / space / ACL / delete space | `PUT .../members`, `PUT .../acl`, `DELETE /management/spaces/{space_id}` | `Idempotency-Key`, `If-Match: "<authz_rev>"` |
| Update / delete rule | `PUT / DELETE /management/spaces/{space_id}/rules/{rule_id}` | `Idempotency-Key`, `If-Match: "<rule_rev>"` |
| Update / delete source | `PUT / DELETE /management/spaces/{space_id}/sources/{binding_id}` | `Idempotency-Key`, `If-Match: "<grant_rev>"` |
| Inspect jobs, items, and permissions | `GET .../jobs`, `GET .../items`, `GET .../permissions?item_id=...` | `X-API-Key` |
| External / MCP search | `POST /api/spaces/search` (MCP: `search_shared_memory`) | `X-API-Key` (plus `X-Agent-Id` for delegated Agents) |

```bash
# Create a team space and execute a hybrid search
curl -fsS -X POST "http://127.0.0.1:8091/management/spaces" \
  -H "X-API-Key: $ALICE_KEY" -H "Content-Type: application/json" \
  -H "Idempotency-Key: create-db-ops-001" \
  -d '{"space_id":"database-ops","name":"Database Operations Team"}'

curl -fsS -X POST "http://127.0.0.1:8091/api/spaces/search" \
  -H "X-API-Key: $BOB_KEY" -H "Content-Type: application/json" \
  -d '{"query":"how to troubleshoot connection pool exhaustion","space_ids":["database-ops"],"kind":"experience","mode":"hybrid","top_k":100,"limit":20,"max_context_tokens":8192}'
```

#### 5. Background Privacy Redaction & Lifecycle

Source excerpts before synthesis and generated titles, abstracts, and bodies are automatically redacted for emails, mainland China phone numbers, and 18-digit national IDs. Admins can append custom sensitive terms in `spec.privacy_policy.redact_terms` (enforced across both UI display and search results):

```json
{
  "privacy_policy": {
    "redact_terms": ["Example Customer Corp", "Jane Doe (Client Contact)"]
  }
}
```

Background workers use database leases and paginated processing with LLM calls outside DB transactions. Search verifies authorization and versions in bulk before concurrent content fetches and performs a final authorization re-check before returning results.

---

## Interactive Workspaces: Memory Viewer & memoryBot

oGMemory ships with two integrated browser experiences: **Memory Viewer** for inspection, administration, and diagnostics, and **memoryBot**, a built-in long-term memory assistant for document Q&A, drafting, schedules, and explicit memory maintenance.

### Port & Entrypoint Quick Reference

| Service Process | Default Port | Key Paths & Role |
| --- | --- | --- |
| Primary HTTP Server (`server.app` / `ogmem start`) | `8090` (`service.http_port`) | `/memory-viewer/` (console), `#knowledge` (Knowledge Base), `#scenes` (Scene Memory), `#bot` (embedded memoryBot), `/bot` (standalone memoryBot), and `/api/v1/*`. |
| Team Spaces Gateway (`server.management_app`) | `8091` | Same-origin `/memory-viewer/`, `/management/spaces`, and `/api/spaces/search`. |
| MCP Server (`mcp.port`) | `8091` | `/mcp` (Streamable HTTP / SSE). Assign distinct ports if co-locating with `management_app`. |

When the HTTP server binds to loopback only on a remote host, tunnel securely via SSH:

```bash
ssh -N -L 18090:127.0.0.1:8090 <username>@<server-ip>
# Open http://127.0.0.1:18090/memory-viewer/ in your local browser
```

---

### Memory Viewer Guide

#### Identity & API Key

Open `/memory-viewer/`, click **Identity & API Key (`身份与 API Key`)** in the left navigation, paste your oGMemory API Key (stored in browser session storage; distinct from LLM/Embedding keys), click **Connect**, and confirm the active account in the top-right selector:

| Role | Scope & Capabilities |
| --- | --- |
| **Root (Deployment Admin)** | Switch across all tenants, create tenants and initial admins via **Tenant Management**, and enter any tenant to manage users and Agents. |
| **Tenant Admin** | Manage users, Agents, user API Keys, shared knowledge bases, and all spaces within their tenant. |
| **Member User** | Browse personal spaces plus authorized Agent spaces, shared knowledge bases, and team spaces. |

#### Tenant Management

With `auth.role_control_enabled: true`, deployment and tenant admins manage identities directly under **Tenant Management (`租户管理`)**:

1. **Create Tenant & Copy API Key**: Deployment admins click **Create Tenant**, enter the tenant ID and initial admin username, then copy the issued API Key or ready-to-use JSON connection snippet (or click **Enter Tenant** to manage users and Agents directly).

![Tenant catalog and create entry in Tenant Management](images/tenant-management/01-tenant-catalog.png)

2. **Manage Users & Issue / Rotate Keys**: Open **Tenant Management → Users**, click **Create User**, pick a tenant role, and copy the newly issued key. Duplicate IDs trigger an inline red warning focused on the input field. Admins can retrieve member keys via **More → View API Key** (audit-logged) or invalidate/reissue via **Rotate Key**. Each tenant must retain at least one admin, and owned Agents must be reassigned before removing a user.

![Tenant user list for tenant admins](images/tenant-management/02-tenant-users.png)

![Issued API Key copy dialog (masked)](images/tenant-management/05-key-issued.png)

![Duplicate user ID inline validation warning](images/tenant-management/04-duplicate-user.png)

3. **Register Agents & Transfer Ownership**: Open **Agents**, click **Register Agent**, search existing owners by substring (or leave unbound), and use **Change Owner** at any time to bind, transfer, or unbind an Agent.

![Selecting an owner user when registering an Agent](images/tenant-management/03-register-agent.png)

> For programmatic equivalents, see [Prerequisites](#prerequisites-tenant-setup--authentication). User and Agent list endpoints support `limit`, `after`, and `q` pagination; role updates use `PATCH /api/v1/admin/accounts/{account}/users/{user}/role`; key rotation/reveal use `POST .../key` and `POST .../key/reveal`; ownership updates use `PATCH /api/v1/admin/accounts/{account}/agents/{agent}`.

#### Resource Management (Knowledge Base), Directory Tree, Search & Operations

| Navigation Item | Route / Hash | Capabilities |
| --- | --- | --- |
| **Resource Management (`资源管理`)** | `/memory-viewer/#knowledge` | Switch between personal and shared KBs; create, rename, or delete empty KBs; grant/revoke shared KB member ACLs; upload, replace (preserving URI), download, and search documents. |
| **Memories (`记忆`)** | `/memory-viewer/` | Navigate the ContextFS tree (`ctx://{account}/users/{user}/memories/*` and `agents/{agent}/memories/*`) with pagination, inspect **L0 Abstract**, **L1 Overview**, **L2 Content**, and metadata, and jump with **Locate Current File**. |
| **Search (`检索`)** | `/memory-viewer/` | Run semantic/hybrid queries filtered by scope, result limit, memory category, minimum score, or Session ID with inline preview. |
| **Agent Skill** | `/memory-viewer/` | Browse `generated` and `imported` skills per Agent with abstract, overview, `SKILL.md` content, and metadata. |
| **Scene Memory (`场景记忆`)** | `/memory-viewer/#scenes` | Switch user/Agent owner spaces, paginate scenes with timestamps and revisions, and open linked member memories. |
| **Dashboard / Monitor / Task Center** | `/memory-viewer/` | **Dashboard** visualizes memory inventory and LLM call/token trends (`GET /api/v1/token_stats`, `GET /api/v1/stats/tool-usage`); **Monitor** checks service, storage, model, index, and queue health; **Task Center** filters jobs, inspects failure diagnostics, and supports one-click **Retry**. |

#### Troubleshooting

| Symptom | Resolution Checklist |
| --- | --- |
| Page does not load | Test `curl -i http://127.0.0.1:8090/api/v1/health` and `/memory-viewer/` on the host; if local works but remote fails, verify listen address, firewall/security groups, or use an SSH tunnel. |
| HTTP `404` | Confirm you are hitting HTTP port `8090` (not pure MCP port `8091`) and full path `/memory-viewer/`; ensure reverse proxies forward both `/memory-viewer/` and `/api/v1/`. |
| Auth failure / Access denied | Open **Identity & API Key** to verify the key belongs to this oGMemory instance and active tenant; reconnect with the new key after key rotation. |
| Newly written memory not visible | Verify the top-right account, expanded `users`/`agents` path, and key permissions; click refresh and check **Task Center** for indexing job status. |
| Error `is not valid JSON` | Usually caused by a reverse proxy returning HTML for an `/api/v1/` call. Inspect browser Network responses and run `docker logs --tail 100 ogmem`. |

---

### memoryBot Assistant

**memoryBot** is oGMemory's built-in long-term memory assistant for cross-session recall, multi-document and public-webpage Q&A, templated drafting & revision, exact CSV grouping/reconciliation, one-shot and recurring schedules, explicit memory maintenance, and fault-tolerant multi-instance task handoff. The browser UI, HTTP API (`/api/v1/bot`), and CLI (`ogmem bot`) share the same identity and session history.

Ask “How many memories are selected? Break them down by user and agent” for exact counts within the current scope. Ask “Summarize all selected memories” to read their summaries page by page. For a topic-specific task, try “Draft a project handover using the release memories. Distinguish confirmed facts from recommendations.” The assistant can search for relevant records and read their original text. Knowledge-base documents are searched separately from the memory inventory.

#### Architecture & Storage Compatibility

memoryBot supports **both `storage.backend: sql` AND `storage.backend: agfs` + vector DBs**, while storing uploaded sources (up to **50 MiB** per file), parsed text, and generated artifacts on the AGFS HTTP mount specified by `bot.files`:

| Core Memory Deployment | Canonical Memory Body | Search Index | Bot Sessions, Schedules & Tasks | Bot Uploads & Artifacts |
| --- | --- | --- | --- | --- |
| `storage.backend: sql` | [openGauss](OGMEMORY_ENV_en.md#opengauss-700-version-matrix--empty-db-acceptance) | Same openGauss DB | SQL tables in the same DB | AGFS HTTP mount via `bot.files` |
| `storage.backend: agfs` | Existing AGFS mount | Configured `vector_db` (Chroma / Milvus / openGauss, etc.) | SQL tables via `storage.connection_string` | AGFS HTTP mount via `bot.files` |

> AGFS file storage supports `plugins.localfs` (persistent directory or shared volume) or `plugins.s3fs` (S3-compatible object storage sharing the same bucket/prefix with `cache_enabled: false`). Even when canonical memory uses native AGFS, memoryBot reads/writes work files through `bot.files.base_url`.

#### Install, Configure & Run

```bash
# 1. Install memoryBot optional dependencies
uv sync --extra bot
```

Merge the `bot` block into `ogmem.yaml` (with `auth.role_control_enabled: true` and `storage.connection_string` pointing to a SQL database where the account can create tables on first boot):

```yaml
bot:
  enabled: true
  worker_concurrency: 4              # Concurrency per worker process
  cluster_concurrency: 16            # Global cluster concurrency cap
  tenant_concurrency: 8              # Per-tenant concurrency cap
  max_file_bytes: 52428800           # Max upload size (50 MiB)
  allowed_web_hosts:                 # Optional allowlist of public hosts for web URL ingestion
    - "docs.example.com"
  files:
    backend: agfs
    base_url: "http://127.0.0.1:1833"
    mount_prefix: /memorybot
```

**Single-Node / Multi-Instance Startup**:

```bash
# Single-node (run in two terminals with the same ogmem.yaml)
uv run ogmem start local -d -c ./ogmem.yaml     # HTTP server + UI (/memory-viewer/#bot and standalone /bot)
uv run ogmem bot worker -c ./ogmem.yaml         # Background task & schedule worker

# Multi-instance production (all ingress & worker nodes share one DB, vector DB, and AGFS mount)
# Ingress node:
OGMEM_CONFIG=/etc/ogmemory/ogmem.yaml uv run gunicorn -c python:server.gunicorn_config -w 2 --threads 16 -b 0.0.0.0:8090 server.app:app
# Worker node (if one worker stops, peers resume the task after lease expiry; schedule triggers are strictly deduplicated):
uv run ogmem bot worker -c /etc/ogmemory/ogmem.yaml
```

#### Visual UI Walkthrough

1. **Connect & Register Dedicated Session Identity**: Open `/memory-viewer/` (or standalone `/bot`), connect with your user API Key, and open **memoryBot** in the sidebar. On first use, open **Session Settings → Session Identity (`会话身份`) → New Agent** to register a dedicated memoryBot Agent (`POST /api/v1/bot/identities`). Subsequent new sessions reuse the selected identity automatically, and additional isolated Agents can be created whenever separate Agent experience is desired. `ROOT` operators select the target tenant and execution user; tenant `ADMIN` selects a user within the tenant; `MEMBER` operates under their own identity.

![oGMemory connection modal with API Key input and Connect button](assets/memorybot/usage/connect.png)

![Session Settings dialog showing Identity, Memory Sources, and Knowledge Bases tabs](assets/memorybot/session-settings.jpg)

2. **Select Memory Sources & Whole Knowledge Bases**: Under **Session Settings → Memory Sources (`记忆来源`)**, explicitly select **User Memory** (current tenant and execution user under `users/`) and **Agent Memory** (the dedicated Agent plus read-only authorized Agents under `agents/`, stored in `memory_owners`). Under **Knowledge Bases (`知识库`)**, select personal or shared KBs (`knowledge_base_ids`)—newly indexed documents in selected KBs participate dynamically in retrieval. Click **Save for New Sessions**; existing historical sessions keep their creation-time identity and scope.

![Grouped User Memory and Agent Memory source selector](assets/memorybot/session-memory-sources.jpg)

![Whole knowledge-base selector in Session Settings](assets/memorybot/session-settings-knowledge.jpg)

3. **Upload Sources & Ingest Webpages**: Under **Files (`资料`)**, upload TXT / Markdown / CSV files (≤ 50 MiB) or ingest public webpages permitted by `allowed_web_hosts`. Once a file reaches **Ready**, click **Use in Chat** to attach it to the current message independently of KB selections.

![Files and Artifacts list showing uploaded sources and generated handbooks](assets/memorybot/usage/files.png)

4. **Cross-Session Q&A, Streaming Replies & Citations**: Replies stream incrementally with stable Markdown blocks (scroll up without losing position, click **Latest Message** to jump back, or click **Stop** mid-generation). Expand **Execution Steps** below any reply to inspect step progress and memory commit status, and expand **N Sources** to verify exact quotes (`[S1]`, `[S2]`, `[S3]`) or download originals.

![Streaming chat reply with citations and execution steps](assets/memorybot/session-reply.jpg)

![Chat response with expanded execution steps](assets/memorybot/usage/chat-evidence.png)

![Expanded citation drawer with source filenames, quotes, and download links](assets/memorybot/usage/chat-citations.png)

5. **5 Built-In Templates, Revisions & Custom Skill Templates**: Open **Generation Settings** to run any of the 5 built-in templates (Markdown or CSV output). Attach a prior generated artifact in a follow-up turn to produce a linked revision (`previous_file_id`). Admins can also publish custom templates for authorized users across UI, HTTP, and CLI by declaring `memorybot_template` in an Agent Skill's `SKILL.md` frontmatter.

| Template ID | Name | Output Formats | Purpose |
| --- | --- | --- | --- |
| `weekly_report` | Weekly Report (`周报`) | `markdown` | Summarizes completed items, blockers, risks, and next steps with owners and dates. |
| `handover` | Handover Doc (`交接稿`) | `markdown` | Captures context, completed items, open actions, owners, risks, and unknowns. |
| `handbook` | Multi-Source Handbook (`多资料手册`) | `markdown` | Checkpointed per-source chapter synthesis with table of contents and cross-source summary. |
| `release_check` | Release Check (`发布检查`) | `markdown`, `csv` | Verifies checklist criteria against evidence, marking Done / Todo / Pending Confirmation with citations. |
| `csv_summary` | CSV Group Summary (`CSV 分组统计`) | `csv`, `markdown` | Deterministic high-precision grouping by column 1 and summation of column 2 (including negative adjustments and grand total). |

![Generation settings with Release Check template and CSV output format](assets/memorybot/usage/compose-template.png)

6. **One-Shot & Recurring Schedules**: Under **Schedules (`计划`) → New Schedule**, bind a target session, template, and files with a one-time trigger (`--at`), fixed interval (`--interval` ≥ 60s), or weekly schedule (`--weekdays` + `--local-time` + `--timezone`). Results post directly into the bound session, and multi-instance workers guarantee exactly one run per trigger timestamp.

![New Schedule form with target session, prompt, and trigger time](assets/memorybot/usage/plan-dialog.png)

![Schedules list showing active weekly reports, reminders, and run logs](assets/memorybot/usage/plans.png)

7. **Explicit Memory Maintenance**: Under **Memories (`记忆`)**, filter by **My Memory** or **Session Readable Memory** to **Remember** (`remember`), **Correct** (`correct`), **Forget** (`forget` — hides the fact from future Q&A and auto-synthesis while preserving original files), or **Re-remember** a previously forgotten URI.

![Memories view with scope selector, search, and Correct / Forget actions](assets/memorybot/usage/memories.png)

#### Durable SSE, Confirmation Recovery & Backup

- **Durable SSE & `410` Snapshot Recovery**: Stream live task and memory-commit progress from `GET /api/v1/bot/tasks/{task_id}/events`. Reconnect with `Last-Event-ID: {task_id}:{event_seq}` (or `?after=<seq>`). If older events have aged past `event_retention_days` (default `7`), the server responds with **HTTP `410 EVENT_CURSOR_EXPIRED`** containing `snapshot_url` and `last_event_seq`; fetch `GET /api/v1/bot/tasks/{task_id}` to resync cleanly.
- **Cancel & `waiting_confirmation`**: Cancel in-flight work via `POST /api/v1/bot/tasks/{task_id}/cancel` (`{}`). When an external side effect requires verification (`state: waiting_confirmation` or `pending_memory_confirmations`), resolve it via `POST /api/v1/bot/tasks/{task_id}/confirm` with `{"operation_id": "<id>", "decision": "recheck" | "cancel"}`.
- **Backup & Integrity Verification**: Pause writes/workers, export per-tenant file manifests alongside SQL and AGFS volume backups, and verify after restore:

```bash
uv run ogmem bot backup export  -c ./ogmem.yaml    --account-id acme --backup-id bk-001 --manifest ./bot-files.json
uv run ogmem bot backup verify  -c ./restored.yaml --manifest ./bot-files.json
uv run ogmem bot backup release -c ./ogmem.yaml    --manifest ./bot-files.json   # Release protection after retention window
```

#### memoryBot CLI & `/api/v1/bot/*` Reference

Export `OGMEM_HTTP_BASE_URL` and `OGMEM_BOT_API_KEY` to drive all memoryBot capabilities from CLI or HTTP (mutations support `Idempotency-Key`; downloads support HTTP `Range` requests):

| Capability | `ogmem bot` CLI | HTTP Endpoint (`/api/v1/bot` prefix) |
| --- | --- | --- |
| Dedicated Identities & Scopes | — (configured via UI/HTTP; admins pass `X-Bot-Account-ID` / `X-Bot-User-ID`) | `GET/POST /identities`, `GET/PATCH /identities/{binding_id}`<br>`GET /memory-sources`, `GET /knowledge-bases`, `GET /context`, `POST /context-preview` |
| Capabilities & Agents | `config`, `agent list` | `GET /config`, `GET /agents` |
| Sessions | `session create \| list \| show \| rename \| archive \| restore` | `POST/GET /sessions`, `GET/PATCH /sessions/{id}` |
| Chat & Tasks | `chat <sid> <text> [--template-id ...] [--file-id ...] --follow`<br>`task show \| events \| cancel \| confirm` | `POST /sessions/{id}/tasks`, `GET /tasks/{id}`<br>`GET /tasks/{id}/events`, `POST /tasks/{id}/cancel \| confirm` |
| Files & Artifacts | `file upload \| add-url \| list \| show \| download` | `POST/GET /files`, `GET /files/{id}`, `GET /files/{id}/content` |
| Templates | `template list [--query ...] [--output-format csv\|markdown]` | `GET /templates` |
| Schedules | `schedule create \| list \| show \| update \| pause \| resume \| cancel \| runs` | `POST/GET /schedules`, `GET/PATCH /schedules/{id}`, `GET /schedules/{id}/runs` |
| Memories & Deliveries | `memory list \| remember \| correct \| forget`, `delivery list` | `GET /memories`, `POST /memory-actions`, `GET /deliveries` |
| Worker & Backup | `worker -c ...`, `backup export \| verify \| release` | — (local operational commands) |

---

## Billing & Quotas (Memory Credits)

oGMemory ships an opt-in, multi-tenant **Memory Credits** dual-ledger billing and quota engine (see [Billing & Quotas Guide (ZH)](guides/billing-credits.md) for full operational recipes):

- **Dual Ledger & Strict Role Boundary**: Customer-facing usage is metered in fixed-point **Memory Credits (`1 Credit = 1,000 milli_credits`)** across business operations (write, compact, search, read, trace ingest, skill sedimentation) and hourly storage snapshots (memory nodes, vector index, trace storage). All customer endpoints and exports are sanitized so internal model names, token counts, and procurement costs are never exposed. Platform procurement costs are tracked in an internal dark ledger (**`1 USD = 1,000,000 micros`**) visible **strictly to `ROOT`**.
- **SQL and AGFS Ledgers**: `billing.storage_backend: auto` selects SQL for pure openGauss/PostgreSQL storage and AGFS LocalFS otherwise. Events flush asynchronously, with a local WAL for recovery.
- **Progressive `QuotaGuard` & HMAC Webhooks**: `shadow` observes quota use. `enforce` applies the configured degradation or rejection policy. The default warning threshold is 80%. Configured webhooks authenticate the raw body with HMAC-SHA256. Memory deletion remains free.

### Quick Configuration

```yaml
auth:
  role_control_enabled: true

billing:
  enabled: true                        # OGMEM_BILLING_ENABLED applies when this field is omitted
  storage_backend: "auto"              # auto | sql | agfs
  storage_snapshot_enabled: true       # Hourly memory/vector/trace storage metering
  quota_enforcement_mode: "shadow"     # shadow (observe only) | enforce (degrade/reject)
  webhook_url: ""                      # Optional outbound webhook URL for quota alerts
  webhook_secret: ""                   # Required for webhook delivery
```

### Memory Viewer Billing

Deployments with the billing view can open `/memory-viewer/#billing` with a registered identity. Members see personal usage and a limited quota status. Administrators see their tenant's billing. ROOT operations are available through the authenticated administration API.

### HTTP API & `ogmem billing` CLI Quick Reference

```bash
export OGMEM_HTTP_BASE_URL="http://127.0.0.1:8090"
export OGMEM_MCP_API_KEY="$ADMIN_KEY"

ogmem billing summary --group-by meter            # GET /api/v1/billing/summary
ogmem billing usage --granularity day             # GET /api/v1/billing/usage
ogmem billing storage                             # GET /api/v1/billing/storage
ogmem billing quota                               # GET /api/v1/billing/quota
ogmem billing export --format csv -o bill.csv     # GET /api/v1/billing/export

# ROOT-only platform commands
ogmem billing --api-key "$ROOT_KEY" cost-margin --group-by model   # GET /api/v1/admin/billing/cost-margin
ogmem billing --api-key "$ROOT_KEY" rate-cards --active-only       # GET /api/v1/admin/billing/rate-cards
ogmem billing --api-key "$ROOT_KEY" reconcile --account acme       # POST /api/v1/admin/billing/reconcile
```

---

## Client Integrations & Ecosystem

All clients share the same tenant, user, Agent, and API Key identity so memory flows seamlessly across IDEs, terminals, and custom services:

| Integration | Entry Point / Protocol | Documentation |
| --- | --- | --- |
| HTTP REST | `/api/v1/memories/*`, session & admin endpoints | [HTTP REST Guide](integrations/apis/http-rest_en.md) |
| Python SDK | `MemoryService`, `MemoryWriteAPI`, `ReadAPI` | [Python API Guide](integrations/apis/python-api_en.md) |
| MCP Server | stdio, Streamable HTTP, SSE (`ogmemory://types`, `ogmemory://status`) | [MCP Guide](integrations/apis/mcp_en.md) |
| Python Framework Middleware | LangChain Deep Agents (`OGMemoryMiddleware`) | [Deep Agents Guide (ZH)](integrations/apis/deepagents.md) |
| Agent Host Plugins | OpenClaw, Claude Code, Codex, ZCode, OpenCode, DeepSeek Harness, Hermes, QwenPaw, Portable Agent Plugin | [OpenClaw](integrations/agents/openclaw_en.md) · [Claude Code](integrations/agents/claude-code_en.md) · [Codex](integrations/agents/codex_en.md) · [ZCode](integrations/agents/zcode_en.md) · [OpenCode (ZH)](integrations/agents/opencode.md) · [DeepSeek Harness (ZH)](integrations/agents/deepseek-harness.md) · [Hermes (ZH)](integrations/agents/hermes.md) · [QwenPaw (ZH)](integrations/agents/qwenpaw.md) · [Portable Plugin](integrations/agents/agent-plugins_en.md) |

### Generate Client Config & Enable MCP Write Tools

```bash
# Auto-generate client config & README (--agent: mcp / openclaw / claude-code / codex / zcode / opencode / deepseek-harness / hermes / deepagents / agent-plugins)
python -m cli.main onboard --mode plugin --agent mcp --non-interactive \
  --ogmem-url "http://127.0.0.1:8090" \
  --mcp-url "http://127.0.0.1:8091/mcp" \
  --ogmem-api-key-env OG_AUTH_API_KEY \
  --account-id acme --user-id bob --agent-id ops-agent \
  --output-dir ./client-config
```

By default, MCP exposes read-only tools. Enable memory writes, deletes, or code editing explicitly in `ogmem.yaml` (and list reachable hostnames under `allowed_hosts` for remote MCP):

```yaml
mcp:
  enabled: true
  default_toolset: read-write        # read-only / read-write / all
  enable_write_tools: true
  enable_delete_tools: false         # Opt-in for ogm_delete_memory / ogm_delete_skill
  enable_code_edit_tools: false      # Opt-in for ogm_edit_file
  allowed_hosts: ["127.0.0.1", "localhost"]
```
