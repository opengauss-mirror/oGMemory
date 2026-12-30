# HTTP REST API Reference

[Integrations Hub](../README.md) · English | [中文](http-rest.md)

Complete HTTP REST API reference (80+ routes) for oGMemory, covering conversation lifecycle and recall, memory and document resources, scene runtime, skill governance, Team Shared Spaces, offline migration, multi-tenant RBAC administration, and memoryBot.

---

## 1. Runtime Concurrency & Health

### 1.1 Starting the Server

Local AGFS mode:

```bash
ogmem start local
```

SQL (openGauss / PostgreSQL) mode:

```bash
python server/app.py
```

Production Gunicorn (recommended single worker with threads + `server/gunicorn_config.py` so `post_worker_init` launches durable source recovery):

```bash
gunicorn -w 1 --threads 32 --timeout 900 -c server/gunicorn_config.py -b 0.0.0.0:8090 server.app:app
```

> **Concurrency Constraint**: Session buffers and one-time two-phase compaction `prepareToken` values live in process memory. Do not blindly increase `-w` workers; multi-instance deployments must enforce sticky routing by `sessionId`. To serve the shared-space management gateway (`/management/spaces/*`), run `server.management_app:app`.

Default base URL: `http://127.0.0.1:8090`.

### 1.2 `GET /api/v1/health`

Verifies storage (AGFS/SQL), vector backend (openGauss / Milvus / Chroma), and core dependencies. Returns `200` when `status == "ok"`, otherwise `503`.

```bash
curl -fsS http://127.0.0.1:8090/api/v1/health
```

---

## 2. Authentication, RBAC & Tenant Admin (`/api/v1/admin/*`)

### 2.1 Headers & Error Semantics

- **Role control disabled** (isolated local verification only): `accountId`, `userId`, and `agentId` from the JSON body build `RequestContext`.
- **Role control enabled** (`role_control_enabled: true`, recommended for production): headers establish tenant and user identity; both `X-API-Key` and `Authorization: Bearer <key>` are accepted:

```http
X-API-Key: <tenant-key>          # Or Authorization: Bearer <tenant-key>
X-Account-ID: acct-1
X-User-ID: user-1
Content-Type: application/json
```

**When acting as an agent**, use the same tenant, user, and agent for writes, receipt lookups, and recall. Choose an agent the user is authorized to access.

- **Write and recall** (`POST /api/v1/after_turn` and `POST /api/v1/compose`): Include `"agentId": "agent-1"` in both JSON request bodies. Neither endpoint reads the agent identity from the `X-Agent-ID` header.
- **Look up a receipt** (`GET /api/v1/sessions/{session_id}/write-requests/{client_request_id}`): Use the session ID and request ID from the write. Pass the same agent ID in the query string (`?agentId=agent-1`) or the `X-Agent-ID: agent-1` header. The endpoint returns `403` if the identity does not match the receipt owner.

Use `service.http_ip_allowlist` to restrict source IP addresses.

| HTTP Status | Meaning |
| --- | --- |
| `400` | Invalid parameter or malformed JSON body |
| `401` | Missing or invalid API key |
| `403` | Insufficient role, unauthorized tenant/agent, or disallowed client IP |
| `404` | Resource, method, or target entity not found |
| `409` | Concurrent update conflict (e.g., Skill package version conflict, or `POST /perf/events` while perf is disabled) |
| `413` | Payload limit exceeded (e.g., Trace > 64 KiB, Skill ZIP > 20 MiB, or excessive JSON nesting) |
| `500` | Internal server error |
| `502` | External knowledge-base backend (e.g., RAGFlow) operation failed |
| `503` | Control plane disabled, knowledge-base catalog unavailable, or dependency unavailable |

Standard error body: `{"error": "error message"}`.

### 2.2 Tenant Admin Endpoints (`/api/v1/admin/*`)

Available only when `role_control_enabled: true` (returns `503` otherwise). List routes support `?limit=20&after=<cursor>&q=<prefix>`.

| Method | Path | Role | Description |
| --- | --- | --- | --- |
| `GET` | `/api/v1/admin/accounts` | `ROOT` / `ADMIN` | List tenant accounts |
| `POST` | `/api/v1/admin/accounts` | `ROOT` | Create tenant (`account_id`, `admin_user_id`; `201`, `Cache-Control: no-store`) |
| `GET` | `/api/v1/admin/accounts/<account_id>` | `ROOT` / own `ADMIN` | Inspect one tenant account |
| `GET` | `/api/v1/admin/accounts/<account_id>/users` | `ROOT` / `ADMIN` | List tenant users |
| `POST` | `/api/v1/admin/accounts/<account_id>/users` | `ROOT` / `ADMIN` | Create user & issue API key (`user_id`, `role`: `user`/`admin`) |
| `DELETE` | `/api/v1/admin/accounts/<account_id>/users/<user_id>` | `ROOT` / `ADMIN` | Delete user and revoke key |
| `PATCH` | `/api/v1/admin/accounts/<account_id>/users/<user_id>/role` | `ROOT` / `ADMIN` | Update role (`{"role": "admin" \| "user"}`) |
| `POST` | `/api/v1/admin/accounts/<account_id>/users/<user_id>/key` | `ROOT` / `ADMIN` | Rotate user API key (`Cache-Control: no-store`) |
| `POST` | `/api/v1/admin/accounts/<account_id>/users/<user_id>/key/reveal` | `ROOT` / `ADMIN` | Reveal member API key (audited, `Cache-Control: no-store`) |
| `GET` | `/api/v1/admin/accounts/<account_id>/roles` | `ROOT` / `ADMIN` | List tenant role assignments |
| `GET` | `/api/v1/admin/accounts/<account_id>/agents` | `ROOT` / `ADMIN` | List agents (optional `?owner_user_id=`) |
| `POST` | `/api/v1/admin/accounts/<account_id>/agents` | `ROOT` / `ADMIN` | Register agent (`agent_id`, `owner_user_id`) |
| `GET` | `/api/v1/admin/accounts/<account_id>/agents/<agent_id>` | `ROOT` / `ADMIN` | Inspect one agent |
| `PATCH` | `/api/v1/admin/accounts/<account_id>/agents/<agent_id>` | `ROOT` / `ADMIN` | Update agent ownership (`owner_user_id`; pass `null` or `""` for shared) |
| `GET` | `/api/v1/admin/config/agent-sharing` | `ROOT` / `ADMIN` | Read agent-sharing policy config |
| `GET` | `/api/v1/admin/accounts/<account_id>/audit-logs` | `ROOT` / `ADMIN` | List tenant audit logs |
| `GET` | `/api/v1/admin/accounts/<account_id>/audit-logs/<log_id>` | `ROOT` / `ADMIN` | Inspect a single audit log entry |

### 2.3 Tenant Bootstrap Example (`curl`)

```bash
export BASE="http://127.0.0.1:8090"
export ROOT_KEY="<OG_ROOT_API_KEY>"

# 1. Create account and tenant admin
curl -fsS -X POST "$BASE/api/v1/admin/accounts" \
  -H "X-API-Key: $ROOT_KEY" -H "Content-Type: application/json" \
  -d '{"account_id": "acct-1", "admin_user_id": "admin-1"}'

# 2. Create member user (response contains the newly minted api_key)
curl -fsS -X POST "$BASE/api/v1/admin/accounts/acct-1/users" \
  -H "X-API-Key: $ROOT_KEY" -H "X-Account-ID: acct-1" -H "Content-Type: application/json" \
  -d '{"user_id": "alice", "role": "user"}'

# 3. Register an authorized agent owned by alice
curl -fsS -X POST "$BASE/api/v1/admin/accounts/acct-1/agents" \
  -H "X-API-Key: $ROOT_KEY" -H "X-Account-ID: acct-1" -H "Content-Type: application/json" \
  -d '{"agent_id": "agent-1", "owner_user_id": "alice"}'

# 4. Verify role assignments
curl -fsS "$BASE/api/v1/admin/accounts/acct-1/roles" \
  -H "X-API-Key: $ROOT_KEY" -H "X-Account-ID: acct-1"
```

---

## 3. Agent Context Lifecycle Endpoints

```text
Session init: POST /api/v1/bootstrap (optional)
Per turn:
  User message
    -> POST /api/v1/prefetch (optional, stage candidates into TopicBuffer)
    -> POST /api/v1/compose (assemble layered context with _ogmem: true messages)
    -> Model response
    -> POST /api/v1/after_turn (buffer & trigger extraction by threshold or forceExtract)
Compaction:
    -> POST /api/v1/prepare_compaction (mint one-time prepareToken)
    -> POST /api/v1/compact (consume prepareToken & summarize)
Subagent coordination:
    -> POST /api/v1/prepare_subagent_spawn / POST /api/v1/on_subagent_ended
Teardown & maintenance:
    -> POST /api/v1/dispose / GET|POST /api/v1/session_working_set / POST /api/v1/evict_idle_sessions
```

### 3.1 Lifecycle Route Summary

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/v1/bootstrap` | Initialize session state and load startup context |
| `POST` | `/api/v1/prefetch` | Fast pre-turn retrieval staged into the session TopicBuffer |
| `POST` | `/api/v1/compose` | Retrieve and assemble layered memory within `tokenBudget` |
| `POST` | `/api/v1/after_turn` | Persist completed turn messages (and optional `traceMessages`) and trigger extraction |
| `POST` | `/api/v1/ingest` | Append messages to the session buffer without running extraction |
| `POST` | `/api/v1/ingest_batch` | Batch append messages to the session buffer (same payload as `/ingest`) |
| `POST` | `/api/v1/prepare_compaction` | Two-phase compaction step 1: extract pre-boundary turns and issue one-time `prepareToken` |
| `POST` | `/api/v1/compact` | Two-phase compaction step 2: consume `prepareToken` and return summary + token counts |
| `POST` | `/api/v1/dispose` | Non-blocking session release; pending messages flush in background |
| `POST` | `/api/v1/prepare_subagent_spawn` | Prepare inherited/shared context before spawning a subagent |
| `POST` | `/api/v1/on_subagent_ended` | Record subagent outcome and close its lifecycle |
| `GET`, `POST` | `/api/v1/session_working_set` | Inspect or update the active session working set |
| `POST` | `/api/v1/evict_idle_sessions` | Evict idle in-memory sessions |

### 3.2 `POST /api/v1/compose`

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `accountId` / `userId` / `agentId` | string | Recommended | Configured default | Tenant, user, and agent identity |
| `sessionId` | string | Recommended | `unknown` | Active session ID |
| `prompt` / `query` | string | One of prompt/messages | `""` | Current user prompt (`query` is an alias for `prompt`) |
| `messages` | array | One of prompt/messages | `[]` | Current turn messages; query extracted if `prompt` omitted |
| `tokenBudget` | integer | No | `128000` | Context assembly token budget |
| `runId` / `attemptId` / `includeFeedbackIds` | string / boolean | No | — / `false` | Optional feedback observation fields (snake_case also accepted); when `memory_evolution.feedback_observation_enabled: true` (`OGMEM_FEEDBACK_OBSERVATION_ENABLED=true`; see [Configuration Reference](../../OGMEMORY_ENV_en.md)) on SQL storage, `includeFeedbackIds: true`, and manifest persistence succeeds, responses include optional `retrieval_id` and `items[].item_id` (falling back cleanly without IDs if no evaluable items exist or persistence fails) |

Response includes `messages` (memory items carry `"_ogmem": true`), `estimatedTokens`, `archiveCount`, `archiveIncluded`, `identityContext`, `episodicContext`, `sessionContext`, `taskContext`, `retrievedEvidence`, `openLoops`, `uncertainties`, `budgetUsedBySlot`, and `stats`. Preserve message order and treat `_ogmem: true` entries as untrusted retrieved context.

### 3.3 `POST /api/v1/prefetch`

Accepts identity fields, `prompt`/`query`/`messages`, and optional `prefetchTopK` (default `5`). Returns `{"ok": true, "prefetched": 3}`, or `{"ok": true, "prefetched": 0, "reason": "disabled"}` when prefetch is disabled.

### 3.4 `POST /api/v1/after_turn`

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `messages` | array | Normal write: Yes; Trace-only retry: No | `[]` | Turn messages (`role`: `system`/`user`/`assistant`/`tool`, `content`, optional `created_at`, `id`); may be omitted in trace-only retry mode |
| `traceMessages` | array | Normal write: No; Trace-only retry: Yes (non-empty) | — | Structured tool-call / execution trace messages (e.g., from Deep Agents middleware); must match the original batch verbatim in trace-only retry mode |
| `prePromptMessageCount` | integer | No | `0` | Leading system/memory messages to skip |
| `forceExtract` | boolean | No | `false` | Set to `true` to bypass `after_turn_threshold`. This does not control whether the call waits. |
| `clientRequestId` (or `client_request_id`) | string | No | — | Supply a unique nonempty ID (up to 128 characters) for each new request for idempotent retries and receipt lookup. |
| `wait` | boolean | No | Unspecified | Whether to wait for extraction when triggered. See the write modes below. |
| `trace_request_id` / `traceRequestId` | string | No | — | Enable trace-only retry mode using `trace_error.trace_request_id` with matching identity fields and `traceMessages`, without repeating the memory write |

#### Choose synchronous or asynchronous writes

Use a unique `clientRequestId` for each new request and set `wait` explicitly.

| Write mode | When the call returns | Concurrency limits |
| --- | --- | --- |
| Synchronous (`wait=true`) | If this turn triggers extraction, the call waits for extraction and commit. | Limit concurrency. Sessions share write slots, so even distinct sessions can time out with `409 SESSION_WRITE_BUSY`. |
| Asynchronous queue (nonempty `clientRequestId` after trimming whitespace, `wait` set to JSON boolean `false`) | The call returns on acceptance. The background queue handles any extraction triggered by this turn. | Suitable for concurrent submissions. Background work still queues, and `409` responses remain possible under load. |

With a request ID, omitting `wait` makes the call wait synchronously when extraction is triggered. To use the queue, set `wait=false` explicitly on new requests and keep the existing extraction policy.

Without a request ID, setting `wait=false` or omitting `wait` can still start a background thread and return `processing`. This path bypasses the queue. Background extraction competes with incoming requests for shared write slots, so concurrent submissions can still receive `409 SESSION_WRITE_BUSY`.

#### Extraction threshold

Both modes use `after_turn_threshold` by default. Below the threshold, even `wait=true` may only buffer messages. If you did not supply a request ID, you may have no tracking ID in this case. Set `forceExtract=true` only to bypass the threshold for this turn.

#### Asynchronous request and receipt

This example uses the default threshold. To verify completion with this short message alone, add `"forceExtract": true` before the first POST. With the default threshold, check for completion after later messages trigger extraction. Waiting or polling alone does not trigger extraction.

```json
{
  "sessionId": "demo-114",
  "agentId": "agent-1",
  "clientRequestId": "demo-114-turn-1",
  "messages": [{"role": "user", "content": "I prefer uploading 100 records per batch."}],
  "wait": false
}
```

`status=accumulating` means messages are buffered and can appear even when background extraction has been triggered. `processing` indicates work in progress. A `completed` response can include `candidates_extracted`, `candidates_filtered`, `writes_completed`, `writes_skipped`, and `writes_failed`.

**Check completion.** HTTP `202` with `accepted=true` confirms acceptance only. Neither `status=duplicate` nor `retry_action=none` proves extraction finished or warrants resubmitting with a new ID. Look up the receipt as the same tenant, user, and agent. For example, reuse the authentication, account, and user headers and specify the agent in the query string.

```http
GET /api/v1/sessions/demo-114/write-requests/demo-114-turn-1?agentId=agent-1
```

#### How to check completion

A successful receipt GET returns HTTP `200`. Check `request_status` in the response body.

| Receipt or action | What to do |
| --- | --- |
| Extraction was triggered and the receipt still shows `ACCEPTED`, or `retry_action=poll` | Query periodically with the original ID until your deadline. A newly queued request may initially show `source_status=BUFFERED` and `retry_action=none`. You can start checking before you see `poll`. |
| `SUCCEEDED` | The request succeeded. Verify retrieval separately if you need to confirm searchability. |
| `UNKNOWN` | Even `accepted=false` is inconclusive here. The original request may not yet be persisted. Check again within a time limit. If still uncertain, investigate manually without resubmitting automatically. |
| `NEEDS_CONFIRMATION`, `DEGRADED`, or `retry_action=manual_review` in other states | Stop automatic retries and investigate manually. |

#### When to retry a write

- **If acceptance is unclear, check the receipt with the original request ID first.** This applies after a client timeout, an unusable response, `409 WRITE_REQUEST_IN_PROGRESS`, or `504 WRITE_DEADLINE_EXCEEDED`. The original request may still be running even if the POST returns `accepted=false` and `retry_same_request`. If the receipt shows `UNKNOWN`, check again until your deadline, then investigate manually if still uncertain. Do not resubmit automatically while the outcome is unclear.
- For structured errors such as `409 SESSION_WRITE_BUSY` and `503 MIGRATION_MAINTENANCE`, check `error_detail.code`, `accepted`, and `retry_action`. Retry only if you have confirmed the original request was not accepted and the server indicates `retry_same_request`. Honor `Retry-After`, use exponential backoff with a retry limit, and keep the identity, session, request ID, messages, and operation parameters unchanged.

#### Trace capture and trace-only retries

When `traceMessages` is supplied on an accepted write, the original write receipt and HTTP status are preserved alongside `trace_captured`/`trace_status`: `CAPTURED` on success, `PENDING` with `trace_error` (`retryable: true`, `retry_action: "retry_trace"`, `trace_batch_id`, `trace_request_id`, optional `stop_event_index`) on retryable failure, or `FAILED` (`trace_error.retryable: false`) on permanent failure.

Trace-only retry mode distinguishes validation errors from Trace retry receipts:
- Request validation errors (invalid `trace_request_id`, mismatch with `client_request_id`, or missing/empty `traceMessages`) return HTTP `400` with the standard write error receipt (`ok: false`, `accepted: false`, `error_detail.code: "WRITE_INVALID_ARGUMENT"`, without `trace_error`).
- Trace retry receipts return `ok`, `status`, `request_status`, `retryable`, `trace_captured`, and `trace_status` (plus `trace_error` on failure): `200` on success (`status: "trace_captured"`, `request_status: "COMPLETED"`, `trace_status: "CAPTURED"`), `status: "trace_pending"`, `request_status: "FAILED"`, `retryable: true`, `trace_status: "PENDING"` on retryable failure (`503` for transient failures, or preserved quota rate-limit HTTP status `429`), and `status: "trace_failed"`, `request_status: "FAILED"`, `retryable: false`, `trace_status: "FAILED"` on permanent failure (`400` for `trace_retry_batch_mismatch` or `invalid_trace_boundary`, preserved quota policy HTTP status such as `402`, or `500` for other permanent failures).

### 3.5 Two-Phase Compaction: `POST /api/v1/prepare_compaction` → `POST /api/v1/compact`

1. `prepare_compaction` extracts pending messages and returns `{"ok": true, "prepared": true, "prepareToken": "<one-time-token>", "messagesPrepared": 2}`.
2. `compact` consumes `prepareToken` alongside `tokenBudget`, `summaryMaxChars`, and `shortTermIndexMode` (`sync`/`async`/`off`), returning `{"ok": true, "compacted": true, "result": {"summary": "...", "tokensBefore": 8200, "tokensAfter": 640, "firstKeptEntryId": "..."}}`. Reusing or passing an invalid token returns `400 {"error": "invalid prepare token"}`.

### 3.6 `POST /api/v1/dispose`

Non-blocking release of in-memory session state (`{"disposed": true, "flushed": false, "status": "background_flush_dispatched", "pending_tokens": 860}`). Returning `200` does not mean background extraction has finished.

---

## 4. Direct Memory CRUD, Write Receipts & Feedback

| Method | Path | Description |
| --- | --- | --- |
| `POST` | `/api/v1/memories/query` | Semantic memory search returning `ogmemory://` hits (`query`, `types`, `top_k`[default 5], `score_threshold`, `use_scene`/`useScene`, `sessionId`/`session_id`) |
| `POST` | `/api/v1/memories/read` | Read one `ogmemory://` item or collection (`uri`, `level`[`all`/`abstract`/`overview`/`content`], `max_chars`[default 12000], `unit_key`, `owner_scope`, `owner_agent_id`) |
| `POST` | `/api/v1/memories/write` | Submit raw `text` to the native extraction pipeline (requires `mcp_write_tools_enabled`; supports `client_request_id`/`clientRequestId`, `trace_request_id`/`traceRequestId`, `force_extract`, `wait`) |
| `POST` | `/api/v1/memories/delete` | Soft-archive one explicit `ogmemory://` URI (requires `mcp_delete_tools_enabled`; supports `reason`, `client_request_id`/`clientRequestId`) |
| `POST` | `/api/v1/feedback` | Submit a user feedback `assessment` or a controlled-host `receipt` (requires SQL backend with `memory_evolution.feedback_observation_enabled: true` / `OGMEM_FEEDBACK_OBSERVATION_ENABLED=true`) |
| `GET` | `/api/v1/sessions/<session_id>/write-requests` | List write receipts for a session |
| `GET` | `/api/v1/sessions/<session_id>/write-requests/<path:client_request_id>` | Query durable source, semantic extraction, and projection status for a `client_request_id` |

### 4.1 `POST /api/v1/feedback`

Uses the same tenant/user/agent authentication rules as lifecycle routes (`X-API-Key` or `Authorization: Bearer`, `X-Account-ID`, `X-User-ID`, `X-Agent-ID` when role control is enabled). Pass identity fields plus either `assessment` or `receipt` (+ optional `body`):

- **User `assessment`**: accepts `event_id`, `subject_type` (`task`/`step`/`item`), `subject_id`, `verdict` (`useful`/`irrelevant`/`incorrect`/`missing`/`retracted` for `item`; `success`/`failure`/`unknown`/`retracted` for `task`/`step`), plus `run_id`, `phase` (`first`/`final` for `task`), `retrieval_id`, `item_id`, `reason`, `source_ref`, `observed_at`, and `supersedes_id`. The server always enforces `source_tier="user"` and returns `200 {"ok": true, "assessment_id": "..."}`.
- **Controlled-host restriction**: `receipt` is restricted to trusted in-process hosts bound via `MemoryService.feedback_run(...)` / `server.feedback.controlled_run(...)`; external HTTP callers submitting `receipt` receive `403`. Other status codes: `400` invalid fields or SQL feedback disabled, `403` unauthorized scope or unreturned item reference, `503 {"error": "feedback_unavailable", "retryable": true}` transient backend outage.
- **Optional feedback IDs**: `retrieval_id` and `items[].item_id` on `POST /api/v1/compose` are optional and present only after manifest persistence succeeds with evaluable items; missing IDs or empty `items` are normal fail-open fallbacks—skip feedback submission rather than treating them as errors.
- **Idempotency key**: generate a unique `event_id` for each new assessment, and reuse the same `event_id` and payload only when retrying that exact submission (reusing an `event_id` with a different payload returns `400`).

```python
from uuid import uuid4

# Uses the post() helper from Section 10 (adds auth headers and sessionId)
composed = post("/api/v1/compose", {
    "prompt": "export report workflow",
    "messages": [{"role": "user", "content": "export report workflow"}],
    "includeFeedbackIds": True,
})
retrieval_id = composed.get("retrieval_id")
items = composed.get("items") or []
item_id = items[0].get("item_id") if items else None
if retrieval_id and item_id:
    event_id = f"fb-{uuid4().hex}"  # reuse the same event_id + payload only when retrying
    post("/api/v1/feedback", {
        "assessment": {
            "event_id": event_id, "subject_type": "item", "subject_id": item_id,
            "retrieval_id": retrieval_id, "item_id": item_id, "verdict": "useful",
        }
    })
```

> **Important Contract Notes**:
> - **`deterministic` `message_evidence`**: When `memory.extraction.engine: deterministic` is enabled, untyped `POST /api/v1/memories/query` calls can return source messages, verified facts, and message groups under `message_evidence`, while regular memories remain in `hits` (same contract as MCP `ogm_query_memory`).
> - **Case Ownership Disambiguation (`owner_scope` / `owner_agent_id`)**: When both user and agent spaces contain matching case URIs, query hits return `owner_scope: "user"` or `owner_agent_id: "<agent>"`. Pass these fields verbatim to `POST /api/v1/memories/read` while keeping `agentId` as the caller's agent; omitting them when multiple visible owners match raises an ambiguity error.

---

## 5. Stateful Sessions, Tool-Result Artifacts & Output Filters

| Method | Path | Description |
| --- | --- | --- |
| `POST` | `/api/v1/sessions/<session_id>/messages` | Append a single message (`content` required, `role` defaults to `user`, optional `created_at`) |
| `GET` | `/api/v1/sessions/<session_id>` | Inspect session metadata and `pending_tokens` |
| `DELETE` | `/api/v1/sessions/<session_id>` | Delete a session and all oGMemory-owned session resources |
| `POST` | `/api/v1/sessions/<session_id>/commit` | Archive and extract buffered session messages (`wait: true` supported) |
| `GET` | `/api/v1/sessions/<session_id>/context` | Retrieve assembled session context (`?token_budget=32000`) |
| `GET` | `/api/v1/sessions/<session_id>/tool-results` | List externalized tool-result artifact metadata (requires `tool_result_externalization_enabled`) |
| `GET` | `/api/v1/sessions/<session_id>/tool-results/<artifact_id>` | Read a bounded UTF-8 byte range (`?offset_bytes=0&length_bytes=...&full=false`) |
| `POST` | `/api/v1/sessions/<session_id>/tool-results/search` | Search precise structural fragments in session artifacts (`query`, `top_k`[1–20], `max_chars`[default 20000]) |
| `POST` | `/api/v1/govern_first_view_tool_result` | Rewrite a qualifying oversized ToolResult into an externalized stub before its first model view |
| `POST` | `/api/v1/filter_read` | Filter an oversized `Read` tool output and return a bounded replacement |
| `POST` | `/api/v1/filter_bash` | Filter supported `Bash` output (without executing commands) and return a bounded replacement |
| `POST` | `/api/v1/tool_output_original` | Recover the caller agent's stored original tool output by URI (includes `untrusted_data_notice`) |

---

## 6. Canonical Trace & Telemetry

| Method | Path | Description |
| --- | --- | --- |
| `POST` | `/api/v1/trace/events` | Persist one canonical agent lifecycle Trace event |
| `GET`, `POST` | `/api/v1/token_stats` | `GET` returns cumulative LLM/embedding token usage; `POST {"reset": true}` resets counters and returns the snapshot |
| `GET` | `/api/v1/stats/tool-usage` | Internal oGMemory tool usage diagnostics (legacy alias: `/stats/tool-usage`) |
| `GET`, `POST` | `/api/v1/perf/events` | `GET` returns in-memory perf events (`MemorySink`; default `JsonlSink` writes to `OGMEM_PERF_OUT`); `POST` appends a `SpanEvent` (authenticated; `409` if perf disabled) |

`POST /api/v1/trace/events` enforces a **64 KiB** body cap and requires `request_id`, `session_id`, and a non-empty `event` object. Common `event_type` values: `session_start`, `user_message`, `assistant_message`, `tool_start`, `tool_success`, `tool_failure`, `permission_request`, `pre_compact`, `post_compact`, `turn_end` (finalizes the turn trace), `session_end` (wakes background Skill sedimentation).

---

## 7. Agent Skills API

| Method | Path | Role (RBAC On) | Description |
| --- | --- | --- | --- |
| `GET` | `/api/v1/skills` | `ROOT` / `ADMIN` / `MEMBER` | List or search (`?q=<query>&limit=50&cursor=...&agent_id=...`) published Skills |
| `POST` | `/api/v1/skills` | `ROOT` / `ADMIN` | Install imported Skill package via JSON, multipart ZIP, or raw `application/zip` (`201 Created`) |
| `POST` | `/api/v1/skills/validate` | `ROOT` / `ADMIN` / `MEMBER` | Dry-run validation (`valid`, `errors`, `warnings`; supports `strict`, `skill_dir_name`, `source_path`) |
| `GET` | `/api/v1/skills/<name>` | `ROOT` / `ADMIN` / `MEMBER` | Read a published Skill (`?source=generated\|imported&include_files=true&agent_id=...`) |
| `PUT` | `/api/v1/skills/<name>` | `ROOT` / `ADMIN` | Full package replacement for an imported Skill (`version` +1; `404` if missing, `409` on concurrent conflict) |
| `DELETE` | `/api/v1/skills/<name>` | `ROOT` / `ADMIN` | Delete a published Skill — **must specify `?source=generated\|imported`** |
| `GET` | `/api/v1/skills/<name>/<path:file_path>` | `ROOT` / `ADMIN` / `MEMBER` | Read an auxiliary package file (`scripts/`, `references/`, `assets/`) |
| `GET` | `/api/v1/skill-candidates` | `ROOT` / `ADMIN` / `MEMBER` | Inspect safe Skill candidate summaries (`?state=accumulating\|held`; raw traces withheld) |

- Pass `agent_id` via query string or `X-Agent-ID`. Imported Skills are stored at `ctx://{account_id}/agents/{agent_id}/skills/imported/{name}`.
- ZIP uploads (both compressed and extracted) are capped at **20 MiB** (`413` on overflow) and must contain `SKILL.md` at the root or inside a single top-level directory.
- `MEMBER` calls to `POST`/`PUT`/`DELETE` return `403`.

---

## 8. Code Resources & 4-Way Hybrid Search (`/api/v1/resources/code/*`)

Requires `features.code_resources_enabled` / `features.code_retrieval_enabled` (and `features.code_sync_enabled` for workspace sync). Combines Semantic + BM25 + Symbolic + Code Graph signals across `full` and `candidate_local` modes.

| Method | Path | Description |
| --- | --- | --- |
| `POST` | `/api/v1/resources/code/sync/registrations` | Register a code workspace beneath `code_workspace_allowed_roots` (never echoes host path) |
| `POST` | `/api/v1/resources/code/sync` | Run an explicit sync for a registered workspace |
| `POST` | `/api/v1/resources/code/refresh` | Deterministic refresh or missing-file cleanup for one code file |
| `POST` | `/api/v1/resources/code/upsert` | Refresh one code path via the lifecycle facade |
| `POST` | `/api/v1/resources/code/search` | Run 4-way search scoped strictly to imported code resources |
| `POST` | `/api/v1/resources/code/snippet` | Read bounded code evidence for one exact imported code URI |

---

## 9. Knowledge Bases & Document Resources (`server/document_resource_api.py`)

> **Mode & Auth Prerequisites**:
> 1. Requires `role_control_enabled: true` (returns `503` otherwise).
> 2. Under the default `knowledge_base.mode: local`, all 9 endpoints return **`503` (`Local knowledge base document operations are unavailable`)**.
> 3. Configure `knowledge_base.mode: external` with `provider: ragflow`, `base_url`, `OGMEM_KNOWLEDGE_BASE_EXTERNAL_API_KEY`, and optional `account_namespaces`.
> 4. External backend failures return `502`; catalog store failures return `503`. Every response carries `Cache-Control: private, no-store`.

### 9.1 All 9 Routes

| # | Method | Path | Auth / Query / Body | Description |
| --- | --- | --- | --- | --- |
| 1 | `GET`, `POST` | `/api/v1/knowledge-bases` | `GET` lists readable KBs; `POST` creates (`visibility: "private"` requires registered user key, `"shared"` requires `ADMIN`/`ROOT`) | List or create tenant knowledge bases (`201` on create) |
| 2 | `PATCH`, `DELETE` | `/api/v1/knowledge-bases/<uuid:knowledge_base_id>` | Requires `manage` permission on the KB | Update or delete a knowledge base (`204` on delete) |
| 3 | `GET` | `/api/v1/knowledge-bases/<uuid:knowledge_base_id>/members` | Optional `?q=` search filter | List knowledge base members & grants |
| 4 | `PUT`, `DELETE` | `/api/v1/knowledge-bases/<uuid:knowledge_base_id>/members/<path:user_id>` | `PUT` JSON sets permission; `DELETE` removes member (`204`) | Grant or revoke member access |
| 5 | `GET`, `POST` | `/api/v1/resources/documents` | Optional `?knowledge_base_id=<uuid>`; `GET` supports `page` (1–2147483647), `page_size` (1–100); `POST` multipart single field `file` | Paginate documents or upload & trigger indexing (`201` with `id`, `uri`, `filename`, `media_type`, `indexing_submitted: true`) |
| 6 | `GET`, `PUT`, `DELETE` | `/api/v1/resources/documents/<uuid:resource_id>` | `GET` returns `index_state`, `chunk_count`; `PUT` multipart `file` replaces (`cleanup_pending`); `DELETE` idempotent `204` | Poll indexing status, replace in place, or delete |
| 7 | `GET` | `/api/v1/resources/documents/<uuid:resource_id>/content` | Optional `?knowledge_base_id=<uuid>` | Download raw document bytes as attachment |
| 8 | `GET` | `/api/v1/resources/documents/scope` | Authenticated caller | Return accessible `account_id` and `accounts` list |
| 9 | `POST` | `/api/v1/resources/documents/search` | JSON: `query` (1–2000 chars), `limit` (1–100, default 10); optional `?knowledge_base_id=<uuid>` | Search indexed document chunks; returns `{"hits": [...]}` |

### 9.2 Upload, Poll, Search & Delete Example

```bash
export BASE="http://127.0.0.1:8090"
export API_KEY="<user-or-admin-key>"

# 1. Upload a document
DOC_JSON=$(curl -fsS -X POST "$BASE/api/v1/resources/documents" \
  -H "Authorization: Bearer $API_KEY" \
  -F "file=@spec.txt;type=text/plain")
DOC_ID=$(python -c "import json,sys; print(json.loads(sys.argv[1])['id'])" "$DOC_JSON")

# 2. Poll until index_state == "ready"
curl -fsS "$BASE/api/v1/resources/documents/$DOC_ID" \
  -H "Authorization: Bearer $API_KEY"

# 3. Search document chunks
curl -fsS -X POST "$BASE/api/v1/resources/documents/search" \
  -H "Authorization: Bearer $API_KEY" -H "Content-Type: application/json" \
  -d '{"query": "release approval policy", "limit": 5}'

# 4. Delete (idempotent 204)
curl -fsS -X DELETE "$BASE/api/v1/resources/documents/$DOC_ID" \
  -H "Authorization: Bearer $API_KEY"
```

---

## 10. Extension Subsystems & Minimal Client

Additional subsystems mounted in oGMemory (see [Features Guide](../../features_en.md) and [Architecture & Design](../../architecture/README.md)):

| Subsystem | Module / Prefix | Endpoints |
| --- | --- | --- |
| **Scene Memory** | `server/scene_api.py` (`/api/v1/scenes`) | `GET/POST /api/v1/scenes`, `GET/PUT /configuration`, `GET /status`, `POST /flush`, `PUT/DELETE /<scene_id>` |
| **Shared Team Spaces** | `server/space_management.py` & `server/management_app.py` | Public search: `POST /api/spaces/search`; Management gateway (`/management/spaces`): `GET/POST ""`, `GET /principals`, `PATCH/DELETE /<space_id>`, `PUT /<space_id>/members`, `PUT/DELETE /<space_id>/sources/<binding_id>`, `PUT /<space_id>/acl`, `GET /<space_id>/permissions`, `GET/PUT/DELETE /<space_id>/rules*`, `GET /<space_id>/{items,jobs,audit}` |
| **Multimodal Operators** | `server/app.py` (`/api/v1/operators`) | `GET /api/v1/operators`, `GET /<operator_type>`, `POST /<operator_type>/run`, `POST /pipelines/run`, `POST /pipelines/run_async`, `GET /tasks/<task_id>` |
| **Memory Viewer UI & API** | `server/memory_viewer.py` | `/memory-viewer/`, `GET /api/v1/memories`, `GET /api/v1/memories/detail`, `GET /api/v1/memory-viewer/{scope,inventory,metrics,monitoring,tasks,admin/tree,admin/memories,admin/detail}`, `POST /api/v1/memory-viewer/{search,tasks/<task_id>/retry}` |
| **Offline Migration** | `server/migration_server.py` (standalone server) | `/memory-viewer/migration`, `POST /api/migration/{login,uploads,jobs}`, `GET /api/migration/{status,jobs/<job_id>,jobs/<job_id>/download}` |
| **memoryBot** | `memorybot/http.py` & `identity_routes.py` (`/bot`, `/api/v1/bot`) | `GET /bot`, `GET /api/v1/bot/{config,agents,templates,deliveries,memories,memory-sources,knowledge-bases,context}`, `POST /context-preview`, `GET/POST/PATCH /identities*`, `GET/POST/PATCH /sessions*`, `GET/POST /tasks*` (`cancel`, `confirm`, `events`), `GET/POST /files*` (`content`), `GET/POST/PATCH /schedules*` (`runs`), `POST /memory-actions` |
| **Generic Dispatch** | `server/app.py` | `POST /api/v1/call/<method>` (`delete_session` and code-memory canonical facades are blocked with `404`) |

### Minimal Python Client

```python
import requests

BASE = "http://127.0.0.1:8090"
IDENTITY = {
    "accountId": "acct-1",
    "userId": "user-1",
    "agentId": "agent-1",
    "sessionId": "session-1",
}

def post(path: str, payload: dict) -> dict:
    response = requests.post(
        BASE + path,
        json={**IDENTITY, **payload},
        headers={
            "X-API-Key": "<tenant-key>",
            "X-Account-ID": IDENTITY["accountId"],
            "X-User-ID": IDENTITY["userId"],
        },
        timeout=120,
    )
    response.raise_for_status()
    return response.json()

def before_model(user_text: str, messages: list[dict]) -> list[dict]:
    return post("/api/v1/compose", {
        "prompt": user_text,
        "messages": messages,
        "tokenBudget": 32000,
    })["messages"]

def after_model(user_text: str, assistant_text: str, request_id: str) -> dict:
    return post("/api/v1/after_turn", {
        "clientRequestId": request_id,
        "wait": False,
        "messages": [
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": assistant_text},
        ]
    })
```

If `after_model` raises `requests.HTTPError`, read the error body with `exc.response.json()` inside `except requests.HTTPError as exc`. Treat a missing or unparseable response as unknown acceptance.

For `after_turn`, follow the retry rules in §3.4. For other endpoints, use bounded exponential backoff for `408`, `429`, and `5xx`. Never auto-retry `400`/`401`/`403`. Fail open on `compose`/write errors so the main conversation continues uninterrupted.
