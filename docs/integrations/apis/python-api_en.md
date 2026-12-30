# Python API Reference

[Integrations Hub](../README.md) · English | [中文](python-api.md)

## 1. Installation & Configuration

`psycopg2-binary` is included in core dependencies, so installing the base package supports both AGFS and SQL (openGauss / PostgreSQL) storage out of the box:

```bash
pip install -e .
cp config/ogmem.reference.yaml config/ogmem.yaml
```

Install optional extras as needed (e.g., `.[chroma]`, `.[milvus]`, `.[deterministic]`, `.[deepagents]`, `.[e2e]`):

```yaml
storage:
  backend: sql
  dialect: opengauss  # opengauss or postgresql
  connection_string: "host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=CHANGE_ME"

llm:
  provider: openai
  model: gpt-4o-mini
```

LLM, embedding, and storage settings can also be set via environment variables; see [Configuration Reference](../../OGMEMORY_ENV_en.md).

Python provides two integration layers:

- `MemoryService`: Automatically assembles storage, LLM, embeddings, vector index, Outbox, and SessionManager from `OgMemConfig`. **Preferred for production**.
- `MemoryWriteAPI` and `ReadAPI`: Dependency-injected lower-level APIs for custom component wiring.

---

## 2. `RequestContext`

Every lower-level read and write requires a `RequestContext`:

```python
from core.models import RequestContext, Role

ctx = RequestContext(
    account_id="acct-1",
    user_id="user-1",
    agent_id="agent-1",
    session_id="session-1",
    trace_id="trace-1",
    role=Role.MEMBER,
    visible_owner_spaces=("user:user-1", "agent:agent-1"),
)
```

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `account_id` | string | Yes | Tenant isolation boundary |
| `user_id` | string | Yes | User memory scope |
| `agent_id` | string | Yes | Agent scope |
| `session_id` | string | Yes | Session ID |
| `trace_id` | string | Yes | Request trace ID |
| `role` | `Role` / string | No | Defaults to `Role.MEMBER` |
| `visible_owner_spaces` | tuple | No | Authorized `user:` / `agent:` search spaces |

Never reuse a `RequestContext` across different users.

---

## 3. High-Level Entrypoint: `MemoryService`

### 3.1 Initialization & Context Building

```python
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService

config = OgMemConfig.load("config/ogmem.yaml")
memory = MemoryService(config=config)

params = {
    "accountId": "acct-1",
    "userId": "user-1",
    "agentId": "agent-1",
    "sessionId": "session-1",
}
ctx = memory.build_context(params)
```

- `MemoryService` lazily initializes storage, indexes, and model clients on first read/write.
- `build_context(params, identity=None) -> RequestContext`: defaults `sessionId` to `unknown` and missing identity fields to config values; enforces RBAC and agent visibility when `ResolvedIdentity` is supplied.

### 3.2 `compose`, `after_turn`, Two-Phase `compact`, and `dispose`

```python
# 1. Retrieve & assemble turn context (same schema as HTTP POST /api/v1/compose)
composed = memory.compose({
    **params,
    "_ctx": ctx,
    "prompt": "What is the user's preferred programming language?",
    "messages": [{"role": "user", "content": "What is the user's preferred programming language?"}],
    "tokenBudget": 32000,
})
model_messages = composed["messages"]

# 2. Persist turn (status: accumulating / processing / completed / no_new_messages)
write_res = memory.after_turn({
    **params,
    "_ctx": ctx,
    "messages": [
        {"role": "user", "content": "Use uv for all Python projects going forward."},
        {"role": "assistant", "content": "Noted."},
    ],
    "forceExtract": True,
})

# 3. Two-phase compaction (prepareToken is single-use; reuse raises ValueError)
prepared = memory.prepare_compaction({**params, "_ctx": ctx})
compacted = memory.compact({
    **params,
    "_ctx": ctx,
    "prepareToken": prepared["prepareToken"],
    "tokenBudget": 32000,
    "summaryMaxChars": 4000,
    "shortTermIndexMode": "sync",
})

# 4. Graceful session release & shutdown
memory.dispose({**params, "_ctx": ctx})
memory.wait_until_idle({**params, "_ctx": ctx})
memory.shutdown()
```

`_ctx` is process-internal and never serialized over HTTP. `dispose()` is non-blocking; call `wait_until_idle()` followed by `shutdown()` before process exit so pending writes flush cleanly.

### 3.3 Feedback Submission & Controlled Host Runs (`submit_feedback` / `feedback_run`)

When `memory_evolution.feedback_observation_enabled: true` (`OGMEM_FEEDBACK_OBSERVATION_ENABLED=true`; see [Configuration Reference](../../OGMEMORY_ENV_en.md)) is enabled on a SQL backend, `MemoryService` exposes two feedback entrypoints:

- `memory.submit_feedback({"_ctx": ctx, "assessment": ...})`: submits a user assessment (server enforces `source_tier="user"`) and returns `{"ok": True, "assessment_id": "..."}`.
- `memory.feedback_run(ctx, registration, next_sequence, snapshot=None)` (wrapping `server.feedback.controlled_run`): trusted in-process host context manager that freezes the task run registration and binds the host scope. **Controlled-host restriction**: `receipt` payloads are accepted only inside an active `feedback_run` / `controlled_run` block; submitting `receipt` outside raises `AccessDeniedError`.
- `retrieval_id` and `items[].item_id` returned by `compose(..., include_feedback_ids=True)` are optional (attached only when manifest persistence succeeds with evaluable items); skip submission cleanly when absent instead of treating it as an error.
- Generate a unique `event_id` for each new assessment and reuse the same `event_id` + payload only when retrying that exact submission (reusing an `event_id` with different content raises `ValueError`).

```python
from uuid import uuid4

composed = memory.compose({
    **params, "_ctx": ctx, "prompt": "export report workflow",
    "messages": [{"role": "user", "content": "export report workflow"}],
    "include_feedback_ids": True,
})
retrieval_id = composed.get("retrieval_id")
items = composed.get("items") or []
item_id = items[0].get("item_id") if items else None
if retrieval_id and item_id:
    event_id = f"fb-{uuid4().hex}"  # reuse the same event_id + payload only when retrying
    memory.submit_feedback({
        "_ctx": ctx,
        "assessment": {
            "event_id": event_id, "subject_type": "item", "subject_id": item_id,
            "retrieval_id": retrieval_id, "item_id": item_id, "verdict": "useful",
        },
    })
```

---

## 4. `MemoryWriteAPI`

In production, prefer `write_api = memory.get_write_api()` (which wires Outbox, vector index, and embedder automatically). For custom injection:

```python
from fs.sql_adapter import SQLContextFS
from providers.config import ProviderConfig
from service.api import MemoryWriteAPI

provider = ProviderConfig.from_env()
fs = SQLContextFS(
    connection_string="host=127.0.0.1 port=5432 dbname=ogmemory user=postgres password=postgres"
)
write_api = MemoryWriteAPI(
    fs=fs,
    llm=provider.create_llm(),
    outbox_store=None,
    schema_registry=None,
    vector_index=None,
    embedder=None,
    uri_resolver=None,
    internal_tool_usage_tracker=None,
    extraction_mode="eager",  # direct constructor defaults to eager; server deployments default to fast
)
```

### Key Methods

| Method | Description |
| --- | --- |
| `commit_session(messages, ctx, confidence_threshold=0.5, wait=True, session_time=None, session_summary="", tool_stats_text="", archive_id=None)` | Extract, filter, and persist memories; returns `archive_id`, `candidates_extracted`, `writes_completed`, `plans`, etc. |
| `commit_session_async(messages, ctx, confidence_threshold=0.5)` / `get_task_status(task_id)` | Submit asynchronous extraction and poll `processing` / `completed` / `failed` status |
| `write_memory(candidate, ctx)` / `write_memories(candidates, ctx, parallel=True)` | Directly persist structured `CandidateMemory` objects (`category`, `owner_scope`[`user`/`agent`], `routing_key`, `abstract`, `overview`, `content`, `confidence`[`0.0–1.0`]), bypassing LLM extraction |
| `write_raw_chunk(messages, ctx, chunk_index=0, session_id=..., session_time=...)` | Persist raw dialogue chunks as `session_archive`; returns `{"action": "create\|merge\|skip", "target_uri": "..."}` |

---

## 5. `ReadAPI`

Acquire via `read_api = memory.get_read_api()`:

### 5.1 `search_memory`

```python
result = read_api.search_memory(
    query="Python package manager preference",
    ctx=ctx,
    top_k=5,
    categories=["preference", "pattern"],
    target_uri=None,
    session_archive=None,
    score_threshold=0.2,
    include_debug=False,
    mode="QUICK",  # QUICK or THINKING
    fill_content_for_top_k=3,
)

for hit in result.hits:
    print(hit.uri, hit.score, hit.abstract, hit.content_excerpt)
```

- `SearchMemoryResult` provides `request_id`, `query`, `typed_queries`, `hits`, `trace`, and optional `message_evidence`.
- When `memory.extraction.engine: deterministic` is enabled, untyped queries through `memory.get_read_api()` expose source message evidence and verified facts in `result.message_evidence`, and `memory.compose(params)` merges the same evidence path into `retrievedEvidence` within budget.
- Each `RetrievedBlock` contains `uri`, `score`, `ranking_score`, `category`, `owner_space`, `abstract`, `overview`, `content_excerpt`, `relations`, and `metadata`.

### 5.2 `read_memory` & `read_memories`

```python
block = read_api.read_memory(uri=result.hits[0].uri, ctx=ctx)
print(block.content_excerpt)
```

`ReadAPI` operates on internal `ctx://` URIs; external `ogmemory://` mapping is handled by the HTTP/MCP layer.

---

## 6. Complete In-Process Agent Example

```python
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService

memory = MemoryService(OgMemConfig.load("config/ogmem.yaml"))
identity = {
    "accountId": "acct-1",
    "userId": "user-1",
    "agentId": "agent-1",
    "sessionId": "session-1",
}
ctx = memory.build_context(identity)

def before_model(prompt: str, history: list[dict]) -> list[dict]:
    return memory.compose({
        **identity,
        "_ctx": ctx,
        "prompt": prompt,
        "messages": history + [{"role": "user", "content": prompt}],
    })["messages"]

def after_model(prompt: str, answer: str) -> dict:
    return memory.after_turn({
        **identity,
        "_ctx": ctx,
        "messages": [
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": answer},
        ],
    })

try:
    messages_for_model = before_model("Continue yesterday's task", [])
    answer = "..."  # replace with model invocation
    after_model("Continue yesterday's task", answer)
finally:
    memory.dispose({**identity, "_ctx": ctx})
    memory.wait_until_idle({**identity, "_ctx": ctx})
    memory.shutdown()
```
