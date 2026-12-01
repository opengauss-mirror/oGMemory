# OpenClaw Integration Guide

[Integrations Hub](../README.md) · [Agent Plugins](README.md) · English | [中文](openclaw.md)

oGMemory integrates with OpenClaw as a native Context Engine plugin (ID: `og-memory-context-engine`, kind: `context-engine`), providing pre-turn prefetch & recall, incremental turn writeback, two-phase compaction takeover with explicit failure reporting, optional large tool-result externalization, and full canonical Trace capture.

## 1. Prerequisites & Installation

- Node.js 18+ and OpenClaw installed
- **Remote mode** (recommended): running oGMemory HTTP server
- **Local mode**: host capable of running AGFS and oGMemory Python services

```bash
cd plugins/openclaw
openclaw plugins install --link .
openclaw gateway restart
```

You can also export a merge-ready config patch with `ogmem onboard --mode plugin --agent openclaw`; see [Plugin Configuration Export](plugin-config_en.md).

## 2. Connection & Configuration

### 2.1 Remote Mode Configuration

`~/.openclaw/openclaw.json`:

```jsonc
{
  "plugins": {
    "slots": {
      "contextEngine": "og-memory-context-engine"
    },
    "entries": {
      "og-memory-context-engine": {
        "enabled": true,
        "hooks": {
          "allowConversationAccess": true
        },
        "config": {
          "mode": "remote",
          "memoryApiBaseUrl": "https://ogmemory.example.com",
          "authApiKey": "<tenant-key>",
          "authAccountId": "acct-1",
          "accountId": "acct-1",
          "userId": "user-1",
          "agentId": "openclaw",
          "autoCapture": true,
          "autoRecall": true,
          "traceTimeoutMs": 3000,
          "traceCaptureContent": true,
          "prefetchEnabled": true,
          "prefetchTopK": 5,
          "compactTakeoverEnabled": true,
          "summaryMaxChars": 4000,
          "shortTermIndexMode": "sync"
        }
      }
    }
  }
}
```

> `memoryApiBaseUrl` must omit `/api/v1`. Non-builtin plugins **must** set `"hooks": {"allowConversationAccess": true}` alongside `config`; otherwise OpenClaw blocks `before_agent_run` / `agent_end` from accessing raw prompt and assistant text.

### 2.2 Local Mode Configuration

In `local` mode, OpenClaw Gateway auto-checks and launches AGFS (default port `1833`) and the ContextEngine HTTP server (default port `8090`). Explicit LLM/Embedding fields in plugin config take precedence over `projectRoot/config/ogmem.yaml`:

```jsonc
{
  "plugins": {
    "slots": { "contextEngine": "og-memory-context-engine" },
    "entries": {
      "og-memory-context-engine": {
        "enabled": true,
        "hooks": { "allowConversationAccess": true },
        "config": {
          "mode": "local",
          "projectRoot": "/absolute/path/oGMemory",
          "agfsServerDir": "/absolute/path/oGMemory/agfs",
          "agfsDataDir": "/absolute/path/ogmemory-data",
          "agfsPort": 1833,
          "contextEnginePort": 8090,
          "startupTimeoutMs": 60000,
          "accountId": "acct-1",
          "userId": "user-1",
          "agentId": "openclaw",
          "llmProvider": "openai",
          "llmApiKey": "<model-key>",
          "llmBaseUrl": "https://api.openai.com/v1",
          "llmModel": "gpt-4o-mini",
          "embeddingProvider": "openai",
          "embeddingApiKey": "<embedding-key>",
          "embeddingBaseUrl": "https://api.openai.com/v1",
          "embeddingModel": "text-embedding-ada-002"
        }
      }
    }
  }
}
```

### 2.3 Configuration Reference (`plugins/openclaw/openclaw.plugin.json`)

| Key | Mode | Env Override | Default | Description |
| --- | --- | --- | --- | --- |
| `mode` | All | — | `remote` | `local` or `remote` |
| `memoryApiBaseUrl` | remote | `OGMEM_API_URL` | `http://127.0.0.1:8090` | HTTP API base URL (no `/api/v1`) |
| `authApiKey` / `authAccountId` | remote | `OG_AUTH_API_KEY` / `OG_AUTH_ACCOUNT_ID` | Empty | Tenant API key and auth account |
| `accountId` / `userId` / `agentId` | All | — | Configured | Default tenant, user (overridable by message tags), and agent |
| `autoCapture` / `autoRecall` | All | `OGMEM_AUTO_CAPTURE` / `OGMEM_AUTO_RECALL` | `true` | Independently toggle `ingest`/`afterTurn` writes and `assemble` recall (does not disable explicit `compact`, Trace, or externalization) |
| `prefetchEnabled` / `prefetchTopK` | All | — | `false` / `5` | Pre-stage candidates via `/prefetch` before `/compose` |
| `compactTakeoverEnabled` | All | — | `true` | Whether oGMemory owns final compact summary generation |
| `summaryMaxChars` / `shortTermIndexMode` | All | — | `4000` / `sync` | Max summary chars and short-term index mode (`sync`/`async`/`off`) |
| `toolResultExternalizationEnabled` | All | — | `false` | Enable large tool-result externalization lifecycle (match server config) |
| `toolResultFirstViewExternalizationEnabled` | All | `OGMEM_TOOL_RESULT_FIRST_VIEW_ENABLED` | `true` | Intercept qualifying tool outputs before their first model view |
| `toolResultFirstViewMinChars` | All | `OGMEM_TOOL_RESULT_FIRST_VIEW_MIN_CHARS` | `20000` | Local prefilter threshold (align with server `single_result_chars`) |
| `toolResultFirstViewStateDir` | All | `OGMEM_TOOL_RESULT_FIRST_VIEW_STATE_DIR` | Under `OPENCLAW_STATE_DIR` | Private `0700` dir for HMAC-attested active Turn leases |
| `semanticTurnMode` | All | — | `user_message` | Tool-result externalization turn boundary mode |
| `traceTimeoutMs` / `traceCaptureContent` | All | — | `3000` / `true` | Trace upload timeout and redacted content capture |
| `commitTokenThreshold` | All | — | `20000` | Compatibility field; server threshold is governed by `OGMEM_AFTER_TURN_THRESHOLD` |
| `agfsServerDir` / `agfsPort` / `agfsDataDir` | local | `AGFS_*` | `1833` | Local AGFS paths & port |
| `projectRoot` / `contextEnginePort` / `startupTimeoutMs` | local | `CONTEXTENGINE_*` | `8090` / `60000` | Local ContextEngine path, port, and startup timeout |
| `llmProvider` / `llmApiKey` / `llmBaseUrl` / `llmModel` | local | `CONTEXTENGINE_PROVIDER` / `OGMEM_*` | `mock` / `gpt-4o-mini` | Local LLM settings (also supports `llmReasoningEffort`, `llmIsReasoningModel`, `llmExtraBody`) |
| `embeddingProvider` / `embeddingApiKey` / `embeddingBaseUrl` / `embeddingModel` | local | `EMBEDDING_PROVIDER` / `OGMEM_EMBEDDING_*` | Inherits LLM | Local embedding settings |

## 3. Verification & Cross-Session Usage

Run plugin diagnostics, unit tests, and server health checks:

```bash
openclaw doctor
npm test --prefix plugins/openclaw
curl -fsS http://127.0.0.1:8090/api/v1/health
```

Cross-session and compaction verification:

1. State a preference in Session 1 and confirm `/after_turn` receives the turn on the server.
2. Query the preference in a fresh Session 2 and verify `/compose` returns `retrievedEvidence` or `_ogmem` messages.
3. Trigger compaction and verify `prepareToken` consumption and local compaction boundary persistence.

## 4. Lifecycle & Runtime Behavior

### 4.1 HTTP Authentication & Context Engine Lifecycle

HTTP timeouts: `after_turn` 300 s, other Context Engine methods 120 s, Trace `traceTimeoutMs`. Auth headers send `X-API-Key`, `X-Account-ID`, and `X-User-ID` when configured.

| Method | Endpoint | Behavior |
| --- | --- | --- |
| `ingest(params)` | `POST /api/v1/ingest` | Append messages to session buffer (`autoCapture` gated) |
| `assemble(params)` | Optional `POST /api/v1/prefetch` → `POST /api/v1/compose` | Assemble layered memory; fails open returning raw `params.messages` (`estimatedTokens: 0`) on server error |
| `afterTurn(params)` | `POST /api/v1/after_turn` | Buffer turns & trigger extraction (`autoCapture` gated) |
| `compact(params)` | `POST /api/v1/prepare_compaction` → (if takeover) `POST /api/v1/compact` | Always runs `prepare_compaction` first; when `compactTakeoverEnabled=true`, writes oGMemory summary to OpenClaw's compaction boundary; when `false`, delegates final compaction to OpenClaw runtime |
| `dispose()` | `POST /api/v1/dispose` | Releases session state and dispatches background flush |

### 4.2 Explicit Compaction Failure Reporting

- `prepare_compaction` and `compact` call the backend with `structuredFailures: true` so any HTTP `>= 400`, error field, or `transport_error` fails explicitly instead of silently succeeding.
- During takeover (`compactTakeoverEnabled=true`), the plugin resolves the host `SessionManager` from `openclaw/plugin-sdk/agent-sessions` (falling back to `@mariozechner/pi-coding-agent`) to persist `summary`, `tokensBefore`, and `firstKeptEntryId` locally.
- If backend `/compact` succeeds but local compaction boundary persistence fails (missing `sessionFile`/`tokensBefore`, unavailable `SessionManager`, no active leaf, or unconfirmed `firstKeptEntryId`/`compactionEntryId`), the plugin logs the error and returns:
  ```json
  {
    "ok": false,
    "compacted": false,
    "reason": "oGMemory backend compact completed; local compaction boundary failed: <error>"
  }
  ```
  preventing OpenClaw from treating an unpersisted compaction boundary as completed.

### 4.3 Trace Hook Mapping

| OpenClaw Hook | Canonical `event_type` |
| --- | --- |
| `session_start` | `session_start` |
| `before_agent_run` | `user_message` |
| `before_tool_call` | `tool_start` |
| `after_tool_call` (success / failure) | `tool_success` / `tool_failure` |
| `agent_end` | `turn_end` |
| `before_compaction` | `pre_compact` |
| `session_end` | `session_end` |

Trace events are posted asynchronously to `POST /api/v1/trace/events` (up to 2 attempts, redacted before upload, fail-open).

## 5. Troubleshooting & Maintenance

- **Hooks missing prompt/reply text**: Verify `plugins.entries.og-memory-context-engine.hooks.allowConversationAccess` is `true` and restart OpenClaw Gateway.
- **Tool-result externalization inactive**: Confirm `toolResultExternalizationEnabled` matches the server feature flag and align `toolResultFirstViewMinChars` with server `single_result_chars`.
- **Local compaction boundary errors**: Inspect the returned `reason` field and OpenClaw logs to verify `sessionFile`, `tokensBefore`, and host `SessionManager` availability.
- **Rollback**: Remove `og-memory-context-engine` from `plugins.slots.contextEngine`, disable the entry, and restart OpenClaw.
