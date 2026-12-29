# oGMemory: A Context Lifecycle Engine for AI Agents

Throughout the agent loop, oGMemory manages what **enters** the context window, what **stays**, what gets **evicted**, and what the agent can **recall** later.
User memory, agent memory, team memory, scene memory, and multimodal memory. Three levels of retrieval. One virtual filesystem.
Use fewer tokens, keep relevant information in context, and carry knowledge across sessions.

English | [中文](README_zh.md)

[Documentation](docs/README.md) · [Quick start](#quick-start) · [Client integrations](docs/integrations/README.md)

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

```
  Extract      Structure     Store          Index         Recall         Compact       Archive
  from chat →  classify   →  write       →  embed      →  search      →  summarize →  save history
               and route     atomically     L0/L1/L2      expand and     and remove    and snapshot
                             in order       records       fit budget     duplicates    session state
```

Each stage has its own constraints. Extraction needs to be incremental, writes atomic, and indexing asynchronous. Retrieval must respect the token budget, and compaction must preserve important information. oGMemory handles all of these stages together.

### Six interception points

The agent loop has distinct execution stages. The key design choice is to **intercept the loop at stage boundaries**, outside model inference.

```
  ┌─────────────────────────────────────────────────────────────────────┐
  │  ① Message arrives ──▶ ② Prepare context ◀──▶ ③ Invoke tools        │
  │          ▲                      │                                   │
  │          │                      │ Response complete                 │
  │          │                      ▼                                   │
  │          │ Next turn       ④ End turn ── Session ends ──▶ ⑥ Close   │
  │          └──────────────────────┘                                   │
  │                                                                     │
  │  ⑤ Compact context as needed when the window approaches its limit.  │
  └─────────────────────────────────────────────────────────────────────┘
```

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

```
  ┌─────────────────┐    ┌─────────────────┐    ┌─────────────────┐
  │   L0 abstract   │    │   L1 overview   │    │   L2 full text  │
  │   ~100 tokens   │    │   ~500 tokens   │    │  ~5,000 tokens  │
  │  Identify topic │    │ Judge relevance │    │  Read details   │
  └────────┬────────┘    └────────┬────────┘    └────────┬────────┘
           ▼                      ▼                      ▼
      .abstract.md           .overview.md             content.md
```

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

```
            Native agent plugins / HTTP REST / MCP / Python API
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │                            MemoryService                            │
  │          Identity and access · Sessions · Context assembly          │
  └─────────────────────────────────────────────────────────────────────┘
                  ┌──────────────────┴──────────────────┐
                  ▼                                     ▼
  ┌───────────────────────────────┐     ┌───────────────────────────────┐
  │          Write path           │     │           Read path           │
  │Conversation and trace learning│     │    Plan → retrieve → rank     │
  └───────────────────────────────┘     └───────────────────────────────┘
                  └──────────────────┬──────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │       ContextFS · Content, summaries, relations and metadata        │
  │                    Primary storage · SQL / AGFS                     │
  └─────────────────────────────────────────────────────────────────────┘

  ┌─────────────────────────────────────────────────────────────────────┐
  │    Sessions · SessionManager / SessionTopicBuffer / SessionState    │
  │               Rolling compression · RollingCompressor               │
  │            Archiving · SessionCompressor / ArchiveMerger            │
  │                Asynchronous indexing · OutboxWorker                 │
  └─────────────────────────────────────────────────────────────────────┘
```

Flask serves the REST API. Python applications can call `MemoryService` directly or use `MemoryWriteAPI` and `ReadAPI` independently.

The local setup wizard defaults to openGauss for both memory storage and vector indexing. Primary storage can use SQL (openGauss, PostgreSQL, or MySQL) or AGFS. Vector indexes can use openGauss, PostgreSQL with pgvector, Chroma, Milvus, or an in-memory index. MySQL requires a separate vector backend.

### Write path

`MemoryWriteAPI` extracts memories from conversations. With trace learning enabled, oGMemory also learns from tool calls.

```
  ┌───────────────────────────────┐     ┌───────────────────────────────┐
  │         Conversation          │     │  Execution traces (optional)  │
  │ Buffer messages after a turn  │     │  Log tool calls and results   │
  │  Wait for threshold or force  │     │     Read committed traces     │
  │Extract new memories or updates│     │ Learn tool and task patterns  │
  └───────────────────────────────┘     └───────────────────────────────┘
                  └──────────────────┬──────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │                           CandidateMemory                           │
  │    ContextWriter matches existing records and calls PolicyRouter    │
  │               when it needs to select a write policy.               │
  └─────────────────────────────────────────────────────────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │  Check versions and conditions → persist via ContextFS → log event  │
  └─────────────────────────────────────────────────────────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │   OutboxWorker updates the configured vector and lexical indexes    │
  └─────────────────────────────────────────────────────────────────────┘
```

Conversation extraction and trace learning use different write policies. For example, oGMemory merges profile updates, appends events by default, and can revise tool knowledge in light of new execution results. Enable skill distillation to turn traces into reusable skills.

### Read path

`ReadAPI` retrieves memories and `MemoryService` assembles context within the token budget. The diagram shows the vector search path.

```
  ┌─────────────────────────────────────────────────────────────────────┐
  │     Query → QueryPlanner selects queries and limits their scope     │
  └─────────────────────────────────────────────────────────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │             Vector search with optional lexical search              │
  └─────────────────────────────────────────────────────────────────────┘
                  ┌──────────────────┴──────────────────┐
                  ▼                                     ▼
  ┌───────────────────────────────┐     ┌───────────────────────────────┐
  │   Hierarchical expansion on   │     │  Hierarchical expansion off   │
  │ Expand recursively from L0/L1 │     │   Skip directory expansion    │
  │ Propagate scores and merge L2 │     │  Search L2 content directly   │
  └───────────────────────────────┘     └───────────────────────────────┘
                  └──────────────────┬──────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │       Optionally add related memories from graphs and scenes        │
  │   Merge, rank, deduplicate and read with the caller's permissions   │
  └─────────────────────────────────────────────────────────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │     Optional decision model for reranking and passage selection     │
  │     Fit profile, session state and evidence into budget → agent     │
  └─────────────────────────────────────────────────────────────────────┘
```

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

In the LoCoMo long-term memory benchmark on openEuler 24.03 LTS SP5, OpenClaw with oGMemory answered 143 more questions correctly than OpenClaw with its built-in MemoryCore. **Accuracy rose from 81.10% to 90.39%**, and token usage during question answering fell by 81.82%.

Including cache reads, total token usage during question answering fell from 285,394,226 to 51,874,149. Average usage per question fell from 185,321 to 33,685 tokens.

The test used OpenClaw `2026.6.9` and oGMemory `64dd0bbe`. Both setups used the same dataset and models but differed in executors, prompt paths, memory access, and tool permissions. The results compare the two complete setups. Token counts cover question answering only and exclude history injection, memory-side model calls, grading, and embedding.

See section 4.3.1 and appendix 6.1 of the [oGMemory feature test report in openEuler QA PR !1611](https://gitcode.com/openeuler/QA/pull/1611).

---

## Quick start

### Prerequisites

- **Python 3.11+**
- **Database** — The local wizard defaults to a running openGauss instance. You can also use PostgreSQL with [pgvector](https://github.com/pgvector/pgvector).
- **Model services** — The vector search examples require LLM and embedding endpoints and credentials. Match the configured vector dimension to the embedding model's output.
- **Docker** (optional for container deployments)

### Installation

```bash
git clone --branch master https://gitcode.com/opengauss/oGMemory.git && cd oGMemory
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -e .
```

#### Option A: Local openGauss (default)

```bash
ogmem onboard --mode local
# Run only if you skipped startup in the wizard
ogmem start local -d
ogmem status
```

Start openGauss separately. The wizard checks database connectivity before saving the configuration. In local mode, startup checks the configured SQL database before launching ContextEngine. In SQL mode, starting and stopping the service leaves AGFS untouched.

For a custom configuration, pass `-c /path/to/ogmem.yaml` to `ogmem start local`. The stop command uses the verified process record, so you can omit the configuration path.

For local file storage with Chroma and AGFS, run `python -m pip install -e '.[chroma]'` and pass `--vector-db chroma --storage-backend agfs` to `ogmem onboard`. See [AGFS and CacheFS configuration](docs/OGMEMORY_ENV_en.md#agfs--cachefs-agfs).

The default AGFS HTTP transport requires a local AGFS service (port `1833` by default) or the `agfs/build/agfs-server` executable. If AGFS is not running, install Go and Make and run `make -C agfs build` from the repository root. The CLI starts the server as needed.

Docker mode runs `deploy/user-quickstart/deploy.sh` to check persistent directories and manage checks and startup for openGauss, oGMemory, MCP, and OpenClaw. The current quickstart image and host scripts require ARM64 Linux, Docker, Bash, `ss`, and standard GNU command-line tools.

Set `EMBEDDING_DIMENSION` to the actual output dimension of the selected model. For example, run `export EMBEDDING_DIMENSION=1024` for a model that returns 1024 values per vector. The example uses host port `18090` to avoid a conflict with the local service on `8090`. If that port is in use, pass a free port to `--port`.

```bash
ogmem onboard --non-interactive --mode docker --provider openai --api-key "$LLM_API_KEY" \
  --base-url "$LLM_BASE_URL" --model "$LLM_MODEL" \
  --embedding-provider openai --embedding-api-key "$EMBEDDING_API_KEY" \
  --embedding-base-url "$EMBEDDING_BASE_URL" \
  --embedding-model "$EMBEDDING_MODEL" --embedding-dimension "$EMBEDDING_DIMENSION" --port 18090
```

This non-interactive command starts the containers after the preflight checks pass. To generate the configuration and start later, run `ogmem onboard --mode docker` and decline startup when prompted.

Docker mode supports OpenAI, Volcengine, DashScope, and Zhipu. The OpenAI-compatible embedding adapter for DashScope and Zhipu preserves the supplied endpoint and key. The mock provider works only in local mode. Zhipu's default `embedding-3` configuration uses the model's native 2048 dimensions. The configured dimension must match the service's output. Changing the setting alone does not change the returned vectors.

##### Non-interactive mode (CI and automation)

```bash
python -m pip install -e '.[chroma]'
ogmem onboard --non-interactive --mode local \
  --provider openai --api-key "$LLM_API_KEY" \
  --base-url "$LLM_BASE_URL" --model "$LLM_MODEL" \
  --embedding-provider openai --embedding-api-key "$EMBEDDING_API_KEY" \
  --embedding-base-url "$EMBEDDING_BASE_URL" --embedding-model "$EMBEDDING_MODEL" \
  --embedding-dimension "$EMBEDDING_DIMENSION" --vector-db chroma \
  --storage-backend sql --sql-dialect opengauss \
  --db-connection "$DB_CONNECTION"
```

#### Option B: PostgreSQL (direct SQL storage)

**1. Install and configure PostgreSQL**

```bash
# Ubuntu / Debian: match the extension package to your PostgreSQL version
sudo apt-get install postgresql-16 postgresql-16-pgvector
sudo service postgresql start
sudo -u postgres createdb ogmemory
sudo -u postgres psql -d ogmemory -c "CREATE EXTENSION IF NOT EXISTS vector;"
```

On macOS, run `brew install postgresql@16 pgvector` and `brew services start postgresql@16`. Check that the extension matches your PostgreSQL version, then create the database and enable the extension as a local database administrator.

**2. Configure the connection**

Set `DB_CONNECTION` to a PostgreSQL connection string the application can use. The wizard uses `opengauss` for the pgvector-compatible vector backend. Choose `postgresql` as the primary storage dialect.

```bash
ogmem onboard --mode local --storage-backend sql --sql-dialect postgresql \
  --vector-db opengauss --db-connection "$DB_CONNECTION" \
  --vector-db-connection "$DB_CONNECTION"
ogmem status
```

### Usage

#### HTTP service (recommended)

If the wizard did not start the service, run `ogmem start local -d` with your configuration. SQL mode checks database connectivity. Only the AGFS HTTP transport checks and starts AGFS as needed.

The following example assumes a local development environment with role-based access control disabled. If you use Docker or enable role-based access control, follow the [HTTP integration guide](docs/integrations/apis/http-rest_en.md) to configure authentication. Use the same identity for writes, receipt lookups, and recall.

```bash
curl -fsS http://localhost:8090/api/v1/health

# Write a short conversation and trigger extraction
curl -X POST http://localhost:8090/api/v1/after_turn \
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

`accumulating` means messages are still buffered. Even if `wait: true` returns `completed`, indexing may still be in progress. Look up the receipt using the same identity, original session ID, and `clientRequestId`. For each new write, use a fresh request ID in both the payload and the lookup URL.

```bash
curl -fsS "http://localhost:8090/api/v1/sessions/session-1/write-requests/alice-001?userId=user-1"
```

If `projection_status` is `PENDING`, check the receipt again later. Once `request_status` is `SUCCEEDED`, `writes_completed` is greater than zero, and `projection_status` is `DONE`, search with the same identity and a new session ID.

```bash
curl -X POST http://localhost:8090/api/v1/compose \
  -H "Content-Type: application/json" \
  -d '{"userId": "user-1", "sessionId": "session-2", "query": "What does Alice do for work?"}'
```

Look for evidence in the returned `messages` that Alice works as a backend engineer. The profile can also supply this information, so use the receipt to verify indexing. Open `/memory-viewer/` to inspect memories and background tasks.

#### Docker

For a first deployment, run `cp .env.example .env` from the repository root. Skip the copy if `.env` already exists. Configure the root `.env` using the [Docker Compose guide (Chinese)](deploy/compose/README_zh.md), then start the service from the repository root.

```bash
bash deploy/compose/deploy.sh start
```

#### Python SDK

This example uses `MemoryService`. For direct access to `MemoryWriteAPI` or `ReadAPI`, see the [Python API reference](docs/integrations/apis/python-api_en.md).

```python
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService

memory = MemoryService(config=OgMemConfig.load("config/ogmem.yaml"))
try:
    result = memory.after_turn({
        "userId": "user-1",
        "sessionId": "sdk-demo",
        "messages": [
            {"role": "user", "content": "My name is Alice. I am a backend engineer and live in London."},
            {"role": "assistant", "content": "Hello, Alice!"},
        ],
        "forceExtract": True,
        "wait": True,
    })
    print(result["status"])
finally:
    memory.shutdown()
```

#### HTTP API reference

| Endpoint | Method | Description |
| ---- | ---- | ---- |
| `/api/v1/compose` | POST | Retrieve memories and return context for this turn |
| `/api/v1/after_turn` | POST | Buffer new messages and extract and write memories when conditions are met |
| `/api/v1/sessions/{id}/write-requests/{request_id}` | GET | Look up a write receipt by request ID |
| `/api/v1/ingest` | POST | Ingest one message |
| `/api/v1/ingest_batch` | POST | Ingest a batch of messages |
| `/api/v1/prefetch` | POST | Cache candidates in `SessionTopicBuffer` before composition |
| `/api/v1/prepare_compaction` | POST | Extract incremental changes before compaction and return a single-use `prepareToken` |
| `/api/v1/compact` | POST | Commit and archive the session synchronously and return compacted context. Accepts `prepareToken` |
| `/api/v1/bootstrap` | POST | Acknowledge session initialization. `compose` loads the profile |
| `/api/v1/dispose` | POST | Process remaining messages and release resources as needed. Background extraction may finish later |
| `/api/v1/sessions/{id}/messages` | POST | Add messages to the session buffer |
| `/api/v1/sessions/{id}/commit` | POST | Commit the session |
| `/api/v1/sessions/{id}` | GET | Get session state |
| `/api/v1/sessions/{id}/context` | GET | Get assembled session context |
| `/api/v1/session_working_set` | GET/POST | List active sessions by access time |
| `/api/v1/evict_idle_sessions` | POST | Evict sessions idle for longer than `maxIdleSeconds` |
| `/api/v1/health` | GET | Check service health |
| `/api/v1/admin/*` | Various | Manage tenants |

### Configuration

These fallback values apply when the service has no setting for an option. The sample YAML, local wizard, and container templates may supply different values. Run `ogmem config show` to inspect your configuration. See the [full configuration reference](docs/OGMEMORY_ENV_en.md).

| Variable | Default | Description |
| ---- | ---- | ---- |
| `OGMEM_API_KEY` | — | OpenAI-compatible LLM API key |
| `OGMEM_BASE_URL` | — | Custom LLM API base URL |
| `OGMEM_LLM_MODEL` | `gpt-4o-mini` | Model for extraction and classification |
| `OGMEM_EMBEDDING_MODEL` | `text-embedding-ada-002` | Embedding model for vector indexing |
| `OGMEM_EMBEDDING_API_KEY` | — | Separate embedding key. Defaults to `OGMEM_API_KEY` |
| `VECTOR_DB_TYPE` | `chroma` | `memory` / `chroma` / `opengauss` / [milvus](docs/integrations/backends/milvus_en.md) |
| `STORAGE_BACKEND` | `agfs` | `agfs` or `sql`. The local wizard defaults to SQL |
| `SQL_DIALECT` | [Dialect selection](docs/OGMEMORY_ENV_en.md#sql-dialect-selection) | Use PG mode for new openGauss databases created manually. Existing A-mode databases remain supported |
| `STORAGE_DB_CONNECTION_STRING` | — | SQL primary storage connection string. Also accepts the legacy name `SQL_CONNECTION_STRING` |
| `OGMEM_HTTP_PORT` | `8090` | HTTP listening port |
| `OGMEM_CONFIG` | Project `config/ogmem.yaml` or `/etc/ogmem/config.yaml` | Service configuration path |
| `OGMEM_EXTRACTION_MODE` | Usually `fast` | Set `fast`, `eager`, or `lazy` explicitly or use [automatic selection](#memory-extraction-modes) |
| `OGMEM_AFTER_TURN_THRESHOLD` | `400` | Pending token count that triggers automatic extraction in `after_turn` |
| `OGMEM_ROLLING_COMPRESS_ENABLED` | `true` | Enable Layer 2 rolling session compression |
| `OGMEM_ROLLING_COMPRESS_FALLBACK_ENABLED` | `false` | Fall back to rule-based compression when LLM compression is unavailable |
| `OGMEM_COMPACT_PREPARE_TOKEN_TTL` | `300` | Lifetime of `prepareToken` in seconds |
| `OGMEM_ARCHIVE_MAX_COUNT` | `10` | Target archive count after merging |
| `OGMEM_ARCHIVE_MERGE_THRESHOLD` | `10` | Archive count that triggers a merge |
| `OGMEM_PREFETCH_ENABLED` | `false` | Allow server-side prefetch. For OpenClaw, also enable `prefetchEnabled` or set `OGMEM_PREFETCH_ENABLED=true` in the plugin |
| `OGMEM_PREFETCH_TOP_K` | `5` | Maximum number of candidates to prefetch |
| `OGMEM_SESSION_STATE_BRIDGE_ENABLED` | `true` | Sync persisted `SessionState` to `SessionWindowState` |
| `OGMEM_SESSION_STATE_SYNC_INTERVAL_TURNS` | `1` | Minimum number of turns between state synchronizations |

### Repository layout

[Source tree](docs/architecture/README.md#13-repository-layout-29-top-level-directories) · [Documentation](docs/README.md) · [Client integrations](docs/integrations/README.md)

---

## Agent plugin integration

Native plugins hook into the agent loop to recall relevant memories before a response and write back the conversation after each turn. MCP clients can also call memory tools on demand through the generic plugin.

Support for automatic recall, write-back, compaction, execution traces, and skills varies by plugin.

[Plugin capabilities and lifecycle matrix](docs/integrations/agents/README.md#2-agent-capability--lifecycle-matrix) · [Generate plugin configuration](docs/integrations/agents/plugin-config_en.md) · [Deep Agents middleware (Chinese)](docs/integrations/apis/deepagents.md) · [Interactive Deep Agents example](examples/deepagents_memory.py) · [Plugin source](plugins/)

---

## Implementation status

### Benchmark results (LoCoMo10)

**LoCoMo accuracy was 90.39% (1,392 correct answers out of 1,540 questions)** with `deepseek-v4.1-flash-1214` and `BGE-M3` embeddings. See [`tests/e2e/`](tests/e2e/) for the evaluation framework.

### Implemented capabilities

| Component | Capabilities |
| ---- | ---- |
| Core models and interfaces | Type definitions, URI parsing, caller identity, and authorization scope |
| ContextFS | SQL or AGFS storage with backend-specific version checks and concurrency controls |
| Extraction pipeline | Fast, Eager, Lazy, a separate deterministic engine, and a YAML-based SchemaRegistry |
| Write path | Category-specific policies, durable receipts, retries, and recovery |
| Hierarchical retrieval | QueryPlanner, hierarchical expansion or direct L2 search, optional hybrid search and decision models |
| Asynchronous indexing | Outbox processing, index updates, and repair |
| External adapters | LLMs, embeddings, independent decision models, and multiple index backends |
| Service layer | MemoryWriteAPI, ReadAPI, and tenant isolation |
| HTTP REST API | Flask, authentication, RBAC, and session management |
| Sessions | SessionManager, SessionTopicBuffer, RollingCompressor, SessionCompressor, persistent SessionState, and ArchiveMerger |
| Context compression | Two-phase compaction, `prepareToken` expiration, rolling compression, and background archiving after `after_turn` |
| [Tool results](features/tool_result_externalization/README.md) | Store large results externally and fetch the original content on demand. Requires host support |
| [Experience and skills](docs/features_en.md#skill-learning--reuse) | Enable tool learning and skill distillation independently for completed traces. Skill distillation on AGFS requires a single worker |
| [Graphs and scenes](docs/features_en.md#memory-relationship-network) | SQL text relation graphs, heterogeneous memory graphs, scene aggregation and retrieval. Text relation graphs require SQL primary storage |
| [Memory maintenance](docs/features_en.md#dreaming-background-consolidation) | Optional background consolidation with Dreaming |
| [Team spaces](docs/features_en.md#memory-sharing--access-control) | Manage members, sources, and permissions. Requires a SQL metadata connection, role controls, and a privileged key |
| [Code and knowledge bases](docs/features_en.md#code-understanding--editing) | Sync, search, and edit code in allowed directories. External document management requires RAGFlow, SQL, and role controls |
| [Multimodal memory and M3](docs/features_en.md#multimodal-memory) | Document, image, audio, and video operators and video pipelines. Some vision operators default to mock backends |
| [Workspaces](docs/features_en.md#interactive-workspaces-memory-viewer--memorybot) | Inspect memories and tasks in Memory Viewer. Optional memoryBot requires a SQL connection and AGFS file storage |
| [Billing and quotas](docs/features_en.md#billing--quotas-memory-credits) | Optional Memory Credits ledger, usage tracking, and quotas |
| [Migration](docs/deployment/memory-migration_en.md) | Snapshot export, preflight checks, import, and recovery. Online migration requires ROOT and imports require a maintenance window |
| [Testing](docs/testing/README.md) | Contract, unit, integration, and end-to-end tests |

### Documentation

| Document | Description |
| ---- | ---- |
| [Documentation hub](docs/README.md) | Starting points by role |
| [Feature guides](docs/guides/README.md) | Guides to the memory lifecycle, retrieval, skills, graphs, scenes, code, knowledge bases, multimodal memory, team spaces, and workspaces |
| [Feature overview](docs/features_en.md) | Capabilities and configuration |
| [Configuration reference](docs/OGMEMORY_ENV_en.md) | YAML settings and environment variables |
| [Quick start](docs/QUICKSTART.md) | Local installation, startup, and cross-session verification |
| [Client integration guide](docs/integrations/README.md) | REST, Python, MCP, and agent plugins |
| [Deployment guide](docs/deployment/deployment_operations_guide_en.md) | Production deployment |
| [OpenClaw with oGMemory Context Engine](docs/deployment/openclaw_context_engine_quickstart.md) | Single-host deployment and verification |
| [OpenClaw dual integration (Chinese)](deploy/ogmem_opengauss_deploy.md) | Deploy the bundled Context Engine, configure MCP separately, and verify both integrations |
| [Benchmarks](tests/e2e/) | LoCoMo evaluation framework |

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

## SWE-bench reference workflow

See the [SWE-bench Lite guide and scripts (Chinese)](benchmarks/swebench/README.md) to compare the baseline with oGMemory using openGauss SQL storage. The guide covers single-task checks, batch runs, official scoring, and usage reporting.

## License

The repository uses the [Mulan Permissive Software License, Version 2](LICENSE). The [Python package metadata](pyproject.toml) currently lists Apache-2.0. These declarations differ.
