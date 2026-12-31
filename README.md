<div align="center">

# oGMemory: A Context Lifecycle Engine <br> for AI Agents

Throughout the agent loop, oGMemory manages what **enters** the context window, what **stays**, what gets **evicted**, and what the agent can **recall** later.<br>
User memory, agent memory, team memory, scene memory, and multimodal memory. Three levels of retrieval. One virtual filesystem.<br>
Use fewer tokens, keep relevant information in context, and carry knowledge across sessions.

English · [中文](README_zh.md)

[Documentation](docs/README.md) · [Quick start](#quick-start) · [Client integrations](docs/integrations/README.md) · [Deployment](docs/deployment/deployment_operations_guide_en.md) · [Evaluation](#ogmemory-evaluation-results)

</div>

---

## The problem: Token budgets limit context

Every AI agent works within a **context window and a token budget**. Each message, tool result, and retrieved document takes up space and adds to the cost of a model call.

| Symptom | Root cause | Missing lifecycle step |
| ---- | ---- | ---- |
| The agent forgets earlier messages | Old messages leave the window before the agent saves them | ④ **afterTurn** — extract and persist memories |
| The agent repeats mistakes across sessions | Lessons from previous sessions never reach the next one | ⑥ **session_end** — archive the session, then ② **compose** — load prior context |
| Simple queries consume too many tokens | Flat retrieval loads full documents when a summary would suffice | ② **compose** — retrieve at the right level of detail |
| Agents cannot coordinate | Agents lack access to each other's working context | ④ **afterTurn** — share memories across sessions within tenant boundaries |
| Context keeps growing in long sessions | The agent has no systematic way to compact history | ⑤ **compact** — extract incrementally and carry summaries forward |

These are infrastructure problems. oGMemory supplies the missing context management layer.

---

## Design philosophy

### Core insight: Context has a lifecycle

A basic vector RAG pipeline typically embeds the query, searches a vector store, and returns matches. **Context in an agent system has a full lifecycle**, much like data in a database.

| Stage | Operation |
| --- | --- |
| Extract | Capture information from the conversation. |
| Structure | Classify by type and route by policy. |
| Store | Write atomically and in order. |
| Index | Embed and index L0, L1 and L2 records. |
| Recall | Search, expand and load within the token budget. |
| Compact | Summarize and remove duplicates. |
| Archive | Save history and snapshot the session state. |

Each stage has its own constraints. Extraction needs to be incremental, writes atomic, and indexing asynchronous. Retrieval must respect the token budget, and compaction must preserve important information. oGMemory handles all of these stages together.

### Six interception points

The agent loop has distinct execution stages. The key design choice is to **intercept the loop at stage boundaries**, outside model inference.

**Each turn** follows ① Message arrives → ② Prepare context → ④ End turn. The next turn returns to ①. When the session ends, proceed to ⑥ Close.

**As needed**, ③ Invoke tools and return the results to ②. Trigger ⑤ Compact context when the window approaches its limit.

See the [agent integration guide](docs/integrations/agents/README.md) for the stages each client supports.

| Stage | When | What happens |
| ---- | ---- | ---- |
| ① Message arrival | Before inference | Identify intent and prefetch candidate context |
| ② Inference preparation | While assembling the context window | Load initial context, track the topic, allocate tokens, load content by level, and remove duplicates |
| ③ Tool use | Before and after execution | Recall prior tool experience, capture traces, filter output, and store large results externally |
| ④ End of turn | After the agent completes a turn | Buffer messages, extract memories incrementally, build relations, resolve conflicts, and index asynchronously |
| ⑤ Compaction | As the window fills | Extract pending memories, carry summaries forward, merge archives, and evaluate compression quality |
| ⑥ Session close | When the session ends | Extract remaining memories, archive the session, snapshot state, and release resources |

### Not all context is equal

The meaning of a memory determines how it should change over time. An append-only store makes it hard to keep a current profile. Overwriting every record destroys history. The ten examples below illustrate the difference.

#### User memory

| Type | Why it changes | Write policy | URI pattern |
| ---- | ---- | ---- | ---- |
| **Profile** | A user may move from Beijing to Tokyo | Merge explicit changes into the profile and preserve dated history | `.../memories/profile` |
| **Preference** | A user can have different preferences for different topics | Merge by subject and topic | `.../memories/preferences/{slug}` |
| **Entity** | Project Alpha remains the same project as facts accumulate | Merge by entity identity | `.../memories/entities/{slug}` |
| **Event** | Separate events need separate records, but a date may need correction | Append by default. Correct a verified match when evidence supports the change | `.../memories/events/{event_id}` |
| **Pattern** | Repeated observations reveal patterns that evolve over time | Merge by topic within the same scope | `.../memories/patterns/{slug}` |
| **Fact** | Each atomic fact needs traceable evidence | Verify sources during deterministic extraction and deduplicate by fact ID | `.../memories/facts/det_{fact_id}` |

#### Agent memory

| Type | Why it changes | Write policy | URI pattern |
| ---- | ---- | ---- | ---- |
| **Case** | New evidence can clarify how an agent solved a problem | Append by default. Correct a verified match when evidence supports the change | `.../memories/cases/{case_id}` |
| **Tool** | Repeated use reveals constraints and failure modes | Merge knowledge by tool and version the supporting trace evidence | `.../memories/tools/{routing_key}` (tool memory)<br>`.../memories/tool_units/{routing_key}` (trace evidence) |
| **Experience** | Traces from different tasks can confirm or revise a lesson | Merge by topic and track revisions as evidence accumulates or entries are corrected or withdrawn | `.../memories/experiences/{routing_key}` |
| **Skill** | Reusable procedures improve with practice | Create once and merge subsequent updates | `.../skills/{routing_key}` |

---

## Key architectural decisions

### Why use YAML schemas?

**Problem.** Hard-coding extraction schemas in Python can spread changes for each new type across the extraction pipeline, policy router, and URI resolver.

**Design.** YAML schemas declare context types. At startup, `SchemaRegistry` loads the definitions. `PolicyRouter` and `URIResolver` use the registered schemas to select write policies and construct URIs.

**Trade-off.** Adding a type such as Decision or Handoff across three modules increases regression risk. A type that reuses existing extraction logic, write policies, and URI rules can be added through YAML configuration.

### Why use the Outbox pattern for asynchronous indexing?

**Problem.** Generating embeddings and updating a vector index take time. Doing both synchronously in `afterTurn` delays the agent's response.

**Design.** The write path registers an `OutboxEvent`. A background worker consumes the event, generates embeddings, and upserts index records. It retries recoverable errors with exponential backoff and moves exhausted events to a dead-letter queue. SQL backends that support batch claiming can use `FOR UPDATE SKIP LOCKED` to let multiple processes claim work concurrently.

**Trade-off.** Synchronous indexing makes the agent wait for writes to finish. Skipping indexing entirely would leave later queries without semantic search.

### Why use three retrieval levels?

**Problem.** The longer a document, the more concepts its embedding must represent. Consider the query “What does Alice do for work?” In a 5,000-token document about Go, Kubernetes, PostgreSQL, and migration strategies, “backend engineer” is one detail among dozens. A short L0 abstract such as “Alice is a backend engineer” gives the query a much stronger signal.

**Design.** oGMemory can index context at three levels of detail. In this example, the L0 abstract (~100 tokens) identifies the topic, the L1 overview (~500 tokens) helps judge relevance, and the L2 body (~5,000 tokens) preserves the details. With hierarchical expansion enabled, a vector search can cover all three levels. The searcher uses L0 and L1 hits as **entry points** and recursively visits their children. Score propagation (`final = α·child + (1-α)·parent`) can boost a marginal L2 match under a strongly matching parent.

| Level | Approx. tokens | Purpose | File |
| --- | --- | --- | --- |
| L0 abstract | 100 | Identify the topic | `.abstract.md` |
| L1 overview | 500 | Judge relevance | `.overview.md` |
| L2 full text | 5,000 | Read details | `content.md` |

**Recall benefit.** A flat L2 search can miss relevant passages whose scores fall below the threshold. Expanding a strong L0 or L1 match can recover them.

### Why use a filesystem abstraction?

**Problem.** Context operations need atomic writes, concurrency control, access isolation, and garbage collection.

**Design.** A `ctx://` URI identifies each node. `ContextFS` gives SQL and AGFS a common interface for reading, writing, moving, archiving, and listing nodes. Tenant and owner-space checks restrict access.

**Trade-off.** A shared filesystem abstraction lets the system reuse the same operations across backends instead of implementing atomic writes, locking, and access checks separately for every feature.

### Why use optimistic locking for concurrent writes?

**Problem.** Multiple sessions for the same user can update the same profile concurrently.

**Design.** Read the current version and write only if it still matches. Version checks need no separate coordination service. On conflict, the writer can read again and retry or report the conflict to the caller. SQL backends also use conditional updates and locks where needed.

**Trade-off.** A distributed lock service such as etcd or ZooKeeper adds operational overhead. Unchecked writes risk overwriting another session's changes.

### Memory extraction modes

When `memory.extraction.mode` is unset, the server defaults to `fast`. Enabling source occurrence reconciliation, dual-pass extraction, node processing, or directory summaries changes that default to `eager`.

In `fast` mode, one model call can produce new memory cards, updates to previously read cards, and a session summary. If the extraction tools are split into batches, each batch gets a separate call. The server validates the operations and checks existing card versions before writing.

Set `memory.extraction.mode` to `eager` to prefetch existing memories before extraction, or to `lazy` to read and extract memories in a bounded ReAct loop. An explicit setting overrides the default. The deterministic extraction engine takes precedence over these LLM modes. See the [configuration reference](docs/OGMEMORY_ENV_en.md#memory--compression-memory).

```
  Lazy iteration 1   read(profile_uri) → "Alice, backend engineer, London"
                     → No new information. Skip.

  Lazy iteration 2   read(entities/go) → "Go expert, prefers error-handling pattern X"
                     → New information: "Alice now uses Rust for side projects."
                     → extract_entity(routing_key="rust", ...)
```

---


## Architecture

### Overall architecture

| Component | Role |
| --- | --- |
| Entry points | Native agent plugins, HTTP REST, MCP and the Python API call `MemoryService`. |
| Service layer | `MemoryService` checks identity and access, manages sessions and assembles context. |
| Write path | Extract memories from conversations and learn from traces. |
| Read path | Plan queries, retrieve candidates and rank results. |
| `ContextFS` | Access content, summaries, relations and metadata on both paths using SQL or AGFS storage. |
| Sessions | `SessionManager`, `SessionTopicBuffer`, `SessionState` |
| Rolling compression | `RollingCompressor` |
| Compression and archiving | `SessionCompressor`, `ArchiveMerger` |
| Asynchronous indexing | `OutboxWorker` |

Flask serves the REST API. Python applications can call `MemoryService` directly or use `MemoryWriteAPI` and `ReadAPI` independently.

The local setup wizard defaults to openGauss for both memory storage and vector indexing. Primary storage can use SQL (openGauss, PostgreSQL, or MySQL) or AGFS. Vector indexes can use openGauss, PostgreSQL with pgvector, Chroma, FAISS, Milvus, or an in-memory index. MySQL requires a separate vector backend.

### Write path

`MemoryWriteAPI` extracts memories from conversations. With trace learning enabled, oGMemory also learns from tool calls.

Two inputs produce `CandidateMemory` records.

- **Conversations**. Buffer messages after each turn. Extract new memories or updates when the threshold is reached or extraction is forced.
- **Execution traces (optional)**. Log tool calls and results, then read committed traces to learn tool and task patterns.

Both inputs follow the same write path.

1. `ContextWriter` matches existing records and calls `PolicyRouter` when it needs to select a write policy.
2. Check versions and write conditions, persist through `ContextFS` and log an Outbox event.
3. `OutboxWorker` updates the configured vector and lexical indexes.

Conversation extraction and trace learning use different write policies. For example, oGMemory merges profile updates, appends events by default, and can revise tool knowledge in light of new execution results. Enable skill distillation to turn traces into reusable skills.

### Read path

`ReadAPI` retrieves memories and `MemoryService` assembles context within the token budget. The following steps describe vector search.

1. `QueryPlanner` selects queries and limits their scope.
2. Run vector search, optionally combined with lexical search.
3. Follow the configured retrieval path.
   - **Hierarchical expansion on**. Expand recursively from L0/L1, propagate scores and merge L2 results.
   - **Hierarchical expansion off**. Skip directory expansion and search L2 content directly.
4. Optionally add related memories from graphs and scenes. Merge, rank, deduplicate and read with the caller's permissions.
5. Optionally use a decision model to rerank results and select passages.
6. Assemble the profile, session state and evidence within budget and return them to the agent.

In hierarchical search, L0 and L1 matches provide entry points for directory expansion. Direct L2 matches also participate in ranking. Each child inherits part of its parent's score according to `final = α·child + (1-α)·parent`.

Vector search can run alongside native openGauss BM25 or SQLite FTS. AGFS also supports `retrieval.mode: vector_free`. This mode requires team spaces, code search, scene memory, and skill distillation to be disabled.

**Evidence selection** — A [decision model](docs/integrations/backends/decision-models.md) can select extraction tools, rerank candidates, and choose passages from the source text. Enable each feature separately. Passage selection requires a model that supports the selection protocol. Selected passages still count against the final context budget.

**Namespace isolation** — The service determines which memories the caller can read based on the account, user, agent, and sharing grants. See [Team spaces and permissions](docs/features_en.md#memory-sharing--access-control).

### ContextFS virtual filesystem

ContextFS organizes context under `ctx://` URIs. SQL and AGFS expose the same operations for reading and writing nodes, traversing directories, moving nodes, and archiving data. The service checks the caller's tenant and space membership to limit reads and writes.

L0 holds the abstract, L1 the overview, and L2 the full content. On AGFS, `RepairJob` can scan for and repair inconsistent nodes. You can also configure [CacheFS](docs/integrations/backends/cachefs-redis_en.md) to cache file and directory reads in Redis or another supported backend.

---

## Data flow: End-to-end walkthrough

How does a fact from one conversation reach the next? Follow Alice's occupation across two sessions for the same user.

```
  Session 1: "My name is Alice. I am a backend engineer and live in London."
  ──────────────────────────────────────────────────────────────────────────

    User message ──▶ ④ afterTurn → /api/v1/after_turn
                              │
                              ▼
                    Buffer until the threshold is met or extraction is forced
                    LLM extracts the name, occupation and location
                              │
                              ▼
                    CandidateMemory(category="profile")
                              │
                              ▼
                    ContextWriter → PolicyRouter → ProfilePolicy
                    Create a profile or check the version and merge updates
                              │
                              ▼
                    ContextWriter → ContextFS
                    SQL  ── Write the node and Outbox event in one transaction
                    AGFS ── Write node files in order
                            ① content.md
                            ② .relations.json
                            ③ .abstract.md + .overview.md
                            ④ .meta.json (status=ACTIVE) ← commit point
                              │
                              ▼
                    OutboxEvent → OutboxWorker updates indexes asynchronously
                              │
                              ▼
                    build_index_records (profile vector index)
                    L0: abstract → embed → upsert
                    L2: full content → embed → upsert (if present)


  Session 2: "What does Alice do for work?"
  ──────────────────────────────────────────────────────────────────────────

    User message ──▶ ② assemble (OpenClaw)
                              │
                              ▼
                    Prefetch candidate memories if enabled
                    Call /api/v1/compose
                              │
                              ▼
                    Plan the budget → allocate tokens
                    Load the user profile
                    QueryPlanner identifies intent → retrieve relevant memories
                    Hierarchical search can expand L0 hits to L2 content
                    Rank by relevance → deduplicate → assemble context
                    → Inject "Alice is a backend engineer."
                              │
                              ▼
                    Agent replies: "Alice is a backend engineer."
```

---

## How oGMemory compares

The basic vector RAG example below uses document chunking, vector search, and prompt assembly. Mem0's open-source edition (OSS) and hosted service (Platform) differ in how they retrieve and write memories.

| Dimension | oGMemory | Basic vector RAG | Mem0 |
| ---- | ---- | ---- | ---- |
| **Lifecycle** | Extraction, structuring, storage, indexing, recall, compression, archiving | Ingestion, retrieval, generation | Memory extraction, storage, retrieval, management |
| **Write policy** | Merge, append, or version updates by memory type | Chunk and index documents | Extract and deduplicate facts from conversations |
| **Retrieval** | Recursive L0/L1/L2 expansion and score propagation | Top-K chunks by vector similarity | Multiple signals for recall, with graph memory on Platform |
| **Context types** | Profiles, preferences, events, tool knowledge, skills, and more | Chunks and metadata | Facts scoped to a user, agent, or session |
| **Tenant isolation** | Tenant and space checks, RBAC, and explicit sharing | Application and storage controls | Identity and metadata filters, with boundaries set by deployment and authorization |
| **Concurrent writes** | Version checks, conditional updates, and backend locks | Backend-dependent | Depends on version and storage implementation |
| **Asynchronous indexing** | Outbox with exponential backoff and dead-letter handling | Depends on indexing pipeline | Platform processes `add` asynchronously by default |
| **Context assembly** | Load profiles and memories within budget, deduplicate, and select evidence | Combine retrieved chunks with the question | Return relevant memories for the application to assemble |
| **Agent learning** | Learn tool usage, task strategies, and reusable skills from traces | Application extensions | Store and retrieve memories per agent |

**Key difference** — oGMemory manages context throughout its lifecycle. It extracts memories from conversations, recalls them on demand, and carries reusable experience into later sessions.

For Mem0 edition differences, see [How it works](https://docs.mem0.ai/core-concepts/how-it-works) and the [migration guide](https://docs.mem0.ai/migration/oss-v2-to-v3). See also [References](#references).

---

## oGMemory evaluation results

On openEuler 24.03 LTS SP5, OpenClaw with oGMemory answered 143 more questions correctly across 1,540 LoCoMo long-term memory questions. **Accuracy rose from 81.10% to 90.39%**, and token usage during question answering fell by **81.82%**.

| Metric | OpenClaw + built-in MemoryCore | OpenClaw + oGMemory |
| --- | ---: | ---: |
| Correct answers | 1,249 | 1,392 |
| Total tokens during question answering (including cache reads) | 285,394,226 | 51,874,149 |
| Average tokens per question | 185,321 | 33,685 |

The test used OpenClaw `2026.6.9`, oGMemory `64dd0bbe`, `deepseek-v4.1-flash-1214` as the language model, and `BGE-M3` for embeddings. Both setups used the same dataset and models but differed in executors, prompt paths, memory access, and tool permissions. The results compare the two complete setups. Token counts cover question answering only and exclude history injection, memory-side model calls, grading, and embedding.

See section 4.3.1 and appendix 6.1 of the [oGMemory feature test report in openEuler QA PR !1611](https://gitcode.com/openeuler/QA/pull/1611).

---

## Quick start

Save Alice’s occupation in one session and recall it in another. You need Python 3.11+, a running openGauss database, and endpoints and credentials for a language model and an embedding model. See the [local setup guide](docs/QUICKSTART.md) for database setup and PostgreSQL options or the [Docker quick start](docs/deployment/docker_deployment_guide_en.md#docker-quick-start) for containers.

### 1. Install and start the service

Run these commands in Bash. In the wizard, keep openGauss for both storage and vector search, then enter your database connection and model settings. Match the vector dimension to the embedding model’s output. For a new empty database, accept schema initialization, then choose to start the service.

```bash
git clone --branch master https://gitcode.com/opengauss/oGMemory.git && cd oGMemory
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -e .
ogmem onboard --mode local
ogmem status
```

To store content in AGFS and use a [local FAISS index](docs/integrations/backends/faiss_en.md), set up [AGFS](agfs/README.md) first and replace the onboarding command above with `ogmem onboard --mode local --vector-db faiss --storage-backend agfs`.

If you skipped startup, run `ogmem start local -d`. These commands assume the default port and a local setup with role controls disabled. If role controls are enabled, include authentication and identity headers on all requests as described in the [HTTP guide](docs/integrations/apis/http-rest_en.md).

### 2. Write a conversation and check the receipt

```bash
curl -fsS http://localhost:8090/api/v1/health
curl -fsS -X POST http://localhost:8090/api/v1/after_turn \
  -H "Content-Type: application/json" \
  -d '{
    "userId": "user-1", "sessionId": "session-1",
    "clientRequestId": "alice-001", "forceExtract": true, "wait": true,
    "messages": [
      {"role": "user", "content": "My name is Alice. I am a backend engineer and live in London."},
      {"role": "assistant", "content": "Hello, Alice!"}
    ]
  }'
```

Indexing may continue after the write returns `completed`. Check the receipt with the original session and request IDs. For each new write, change `clientRequestId` in both the payload and the receipt URL.

```bash
curl -fsS "http://localhost:8090/api/v1/sessions/session-1/write-requests/alice-001?userId=user-1"
```

If `projection_status` is `PENDING`, check again shortly. Continue once `request_status` is `SUCCEEDED`, `writes_completed` is greater than zero, and `projection_status` is `DONE`.

### 3. Recall the memory in a new session

Keep the same `userId` and switch `sessionId` to `session-2`.

```bash
curl -fsS -X POST http://localhost:8090/api/v1/compose \
  -H "Content-Type: application/json" \
  -d '{"userId": "user-1", "sessionId": "session-2", "query": "What does Alice do for work?"}'
```

Check the returned `messages` for evidence that Alice is a backend engineer. You can also inspect memories and background tasks in [Memory Viewer](http://localhost:8090/memory-viewer/).

---

## Core features

| Use case | How oGMemory helps |
| --- | --- |
| Cross-session memory | Extract facts and preferences from conversations, track writes, and recall relevant details in later sessions. |
| Long conversations and tool calls | Retrieve summaries or full text and compress older turns. Supported hosts can store large tool results separately and fetch them on demand. |
| Experience and skills | Learn tool usage and distill reusable skills from completed tasks. Enable each capability independently. |
| Team collaboration | Manage members, shared sources, and permissions in team spaces. Requires a SQL metadata connection, role controls, and a privileged key. |
| Graphs and multimodal memory | Organize memories by relationship and scene and process documents, images, audio, and video. Some vision operators use mock backends by default. |
| Operations and migration | Inspect memories and tasks in Memory Viewer, migrate data using snapshots, and optionally track usage and manage quotas. |

[Feature overview](docs/features_en.md) · [Feature guides](docs/guides/README.md)

---

## Agent plugin integration

Native plugins hook into the agent loop to recall relevant memories before a response and write back the conversation after each turn. MCP clients can also call memory tools on demand through the generic plugin.

Support for automatic recall, write-back, compaction, execution traces, and skills varies by plugin.

[Plugin capabilities and lifecycle matrix](docs/integrations/agents/README.md#2-agent-capability--lifecycle-matrix) · [Generate plugin configuration](docs/integrations/agents/plugin-config_en.md) · [Deep Agents middleware (Chinese)](docs/integrations/apis/deepagents.md) · [Interactive Deep Agents example](examples/deepagents_memory.py) · [Plugin source](plugins/)

---

## Documentation

| Task | Resources |
| --- | --- |
| Install and configure | [Local setup](docs/QUICKSTART.md) · [Configuration](docs/OGMEMORY_ENV_en.md) · [Docker Compose (Chinese)](deploy/compose/README_zh.md) |
| Connect an application | [Client integrations](docs/integrations/README.md) · [HTTP API](docs/integrations/apis/http-rest_en.md) · [Python SDK](docs/integrations/apis/python-api_en.md) |
| Set up OpenClaw | [Single-host deployment](docs/deployment/openclaw_context_engine_quickstart.md) · [Context Engine and MCP (Chinese)](deploy/ogmem_opengauss_deploy.md) |
| Deploy and migrate | [Deployment guide](docs/deployment/deployment_operations_guide_en.md) · [Memory migration](docs/deployment/memory-migration_en.md) |
| Develop and evaluate | [Architecture](docs/architecture/README.md) · [Testing](docs/testing/README.md) · [LoCoMo framework](tests/e2e/) · [SWE-bench Lite guide and scripts (Chinese)](benchmarks/swebench/README.md) |

---

## References

### Benchmarks and evaluation
- [LoCoMo: Evaluating Long-Context Conversational Memory](https://arxiv.org/abs/2402.10790) — Maharana et al., 2024 — Long-context conversational memory benchmark

### Memory architectures for LLM agents
- [MemoryBank: Enhancing LLMs with Long-Term Memory](https://arxiv.org/abs/2305.10250) — Zhong et al., 2023 — Emotion-aware memory processing
- [A-MEM: Agentic Memory for LLM Agents](https://arxiv.org/abs/2502.12110) — 2025 — Dynamic memory organization and indexing
- [Mem0: Production-Ready AI Agents with Scalable Long-Term Memory](https://arxiv.org/abs/2504.19413) — 2025 — User, session, and agent scopes
- [SeCom: Memory Construction and Retrieval for Personalized Conversational Agents](https://arxiv.org/abs/2502.05589) — 2025 — Segment-level memory and conversation segmentation

### Hierarchical retrieval at multiple granularities
- [ReadAgent: Gist Memory of Very Long Contexts](https://arxiv.org/abs/2402.09727) — Lee et al., 2024 — Gist memory for a 20× effective context length
- [MemoRAG: Memory-Augmented Retrieval](https://arxiv.org/abs/2409.05591) — Qian et al., 2024 — Dual-system architecture
- [LATTICE: LLM-guided Hierarchical Retrieval](https://arxiv.org/abs/2510.13217) — Gupta et al., 2025 — Hierarchical retrieval framework

### Context compression
- [LLMLingua-2: Task-Agnostic Prompt Compression](https://arxiv.org/abs/2403.12968) — Pan et al., 2024 — Efficient prompt compression up to 20×
- [LongLLMLingua: Question-Aware Compression for Long Context](https://aclanthology.org/2024.acl-long.91.pdf) — Jiang et al., 2024, ACL — Coarse-to-fine compression
- [Prompt Compression for Large Language Models: A Survey](https://arxiv.org/abs/2410.12388) — 2024 — Survey

### Reasoning and acting
- [ReAct: Synergizing Reasoning and Acting in Language Models](https://arxiv.org/abs/2210.03629) — Yao et al., 2023, ICLR

### Multi-agent systems and governance
- [Governed Memory](https://arxiv.org/abs/2603.17787) — Taheri, 2026 — Memory governance and access control
- [Collaborative Memory](https://arxiv.org/abs/2505.18279) — Multi-user memory sharing and dynamic ACLs
- [Multi-Agent Memory Systems for Production](https://mem0.ai/blog/multi-agent-memory-systems) — Mem0, 2026
- [Cemri et al.](https://arxiv.org/abs/2503.13657) — Analysis of multi-agent coordination failures

### Infrastructure
- oGMemory supports SQL or AGFS for persistent memory and session data.
- [AI Agent Memory Architectures](https://zylos.ai/research/2026-03-09-multi-agent-memory-architectures-shared-isolated-hierarchical) — Zylos Research, 2026

## License

- The main oGMemory project uses the [Mulan Permissive Software License, Version 2 (MulanPSL-2.0)](LICENSE).
- The AGFS file storage component uses the [Apache License 2.0](agfs/README.md#license).
