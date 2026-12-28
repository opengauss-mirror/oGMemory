# Claude Code Integration Guide

[Integrations Hub](../README.md) · [Agent Plugins](README.md) · English | [中文](claude-code.md)

## 1. Prerequisites & Installation

- Reachable oGMemory HTTP server (`curl -fsS http://127.0.0.1:8090/api/v1/health`)
- Python 3 (hook scripts rely only on the Python standard library)
- Claude Code with plugin and Hooks support

Install from marketplace:

```text
/plugin marketplace add https://gitcode.com/opengauss/oGMemory.git#dev
/plugin install og-memory@og-memory
/reload-plugins
```

Or load directly from a local checkout:

```bash
claude --plugin-dir ./plugins/claude-code --debug
```

## 2. Connection & Configuration

Export variables in the shell launching `claude` (or generate a mergeable settings patch with `ogmem onboard --mode plugin --agent claude-code`; see [Plugin Configuration Export](plugin-config_en.md)):

```bash
export OG_MEMORY_URL='http://127.0.0.1:8090'
export OG_MEMORY_ACCOUNT_ID='acct-1'
export OG_MEMORY_USER_ID='user-1'
export OG_MEMORY_AGENT_ID='claude-code'
export OG_AUTH_API_KEY='<tenant-key>'
export OGMEM_TRACE_CAPTURE_CONTENT='1'
```

| Variable | Default | Description |
| --- | --- | --- |
| `OG_MEMORY_URL` | `http://localhost:8090` | HTTP API base URL without `/api/v1` |
| `OG_MEMORY_ACCOUNT_ID` | `acct-demo` | `accountId` (alias: `OG_ACCOUNT_ID`) |
| `OG_MEMORY_USER_ID` | `u-claude` | `userId` (alias: `OG_USER_ID`) |
| `OG_MEMORY_AGENT_ID` | `claude-code` | `agentId` (alias: `OG_AGENT_ID`) |
| `OG_AUTH_API_KEY` | Empty | oGMemory tenant key (not LLM key); sends `X-API-Key`, `X-Account-ID`, `X-User-ID` |
| `OGMEM_AUTO_CAPTURE` | `true` | Toggle automatic transcript writeback and side-effect tool capture (does not advance `.ingest-offset` when false; Trace still uploads) |
| `OGMEM_AUTO_RECALL` | `true` | Toggle `UserPromptSubmit` automatic `/compose` context injection |
| `OGMEM_TRACE_CAPTURE_CONTENT` | `1` | Set `0`/`false`/`no`/`off` to send Trace structure & metadata only |
| `OGMEM_CODE_MEMORY_ONLY` | `false` | When `true`, disables general Trace and session persistence in favor of code-memory workflows |

Explicit `OG_MEMORY_*` env vars take precedence over local `OgMemConfig` files. Boolean toggles treat `1`/`true`/`yes` (case-insensitive) as enabled and other explicit values as disabled; restart Claude Code after changes.

## 3. Verification & Cross-Session Usage

### 3.1 Manual Commands

- `/og-compose <query>`: Run `/api/v1/compose` interactively.
- `/og-add-history`: Import historical repository conversations via `/api/v1/after_turn` with deduplication.

### 3.2 Runtime Verification & Unit Tests

```bash
pytest tests/unit/claude_plugin/test_plugin_scripts.py -q
```

1. Confirm `og-memory` appears in `/plugins` and `claude --debug` logs `[call_compose]`, `[call_after_turn]`, and `[call_add_session_message]`.
2. Confirm `UserPromptSubmit` triggers `/api/v1/compose`, `Stop` triggers `/api/v1/after_turn`, and `.ingest-offset` advances in the transcript directory.
3. Verify side-effect tool calls record `role: "tool"` on the session and a fresh session or `/og-compose <query>` recalls saved facts.

## 4. Lifecycle & Runtime Behavior

### 4.1 Hook Mapping (`plugins/claude-code/hooks/hooks.json`)

| Claude Code Hook | Matcher | Script | oGMemory Call | Timeout |
| --- | --- | --- | --- | --- |
| `SessionStart` | — | `call_add_session_message.py` | Trace `session_start` | 5s |
| `UserPromptSubmit` | — | `call_add_session_message.py` | Trace `user_message` | 5s |
| `UserPromptSubmit` | — | `call_compose.py` | `POST /api/v1/compose` (`additionalContext`) | 365s |
| `PreToolUse` | — | `call_add_session_message.py` | Trace `tool_start` | 5s |
| `PostToolUse` | — | `call_add_session_message.py` | Trace `tool_success`; side-effect tools append session message | 10s |
| `PostToolUse` | `Read` | `call_filter_read.py` | `POST /api/v1/filter_read` (bounded `Read` output filter) | 15s |
| `PostToolUse` | `Bash` | `call_filter_bash.py` | `POST /api/v1/filter_bash` (bounded `Bash` output filter) | 15s |
| `PostToolUseFailure` | — | `call_add_session_message.py` | Trace `tool_failure` | 5s |
| `Stop` | — | `call_add_session_message.py` | Trace `turn_end` | 5s |
| `Stop` | — | `stop_detach.sh` → `call_after_turn.py` | Detached `POST /api/v1/after_turn` | 10s dispatch |
| `SubagentStop` | — | `call_add_session_message.py` | Trace `assistant_message` | 5s |
| `PreCompact` | — | `call_add_session_message.py` + `call_after_turn.py` | Trace `pre_compact` + synchronous `POST /api/v1/after_turn` | 5s + 600s |
| `SessionEnd` | — | `call_add_session_message.py` | Trace `session_end` | 5s |

Hook manifest: [`plugins/claude-code/hooks/hooks.json`](../../../plugins/claude-code/hooks/hooks.json).

### 4.2 Automatic Recall, Writeback, Output Filtering & Trace

- **Automatic Recall**: `UserPromptSubmit` sends `prompt` and `session_id` to `POST /api/v1/compose` and injects returned `_ogmem: true` / semantic context via `hookSpecificOutput.additionalContext` (fail-open on error).
- **Incremental Turn Writeback**: `call_after_turn.py` tails only new bytes from the Claude Code JSONL transcript (keeping `user`/`assistant` text blocks; skipping `system`/`progress`/`file-history-snapshot`) and advances the sidecar `.ingest-offset` file only after HTTP success. `Stop` runs detached; `PreCompact` blocks up to 600 s to prevent pre-compaction loss.
- **Side-Effect Tool Capture**: `Write`, `Edit`, `MultiEdit`, `Bash`, and `NotebookEdit` append bounded summaries to `POST /api/v1/sessions/<session-id>/messages` (`role: "tool"`); read-only tools (`Read`, `Glob`, `Grep`) do not.
- **Read / Bash Filtering**: When `features.tool_output_filter.enabled` is active on the server, `PostToolUse` filters oversized `Read`/`Bash` outputs; original output remains recoverable via `ogm_read_memory(recover_original=true)` or `POST /api/v1/tool_output_original`.
- **Redacted Trace Spool**: PII, tokens, cookies, and credentialed URIs are redacted prior to `POST /api/v1/trace/events` (64 KiB cap); transient failures queue to a private local spool for later retry without blocking Claude Code.

## 5. Troubleshooting & Maintenance

- **Hooks not firing or config changes ignored**: Launch with `claude --debug` to inspect `[call_compose]` / `[call_after_turn]` logs, verify `og-memory` is enabled in `/plugins`, and restart Claude Code after editing `OG_MEMORY_*` or `OGMEM_*` variables.
- **Missing writebacks**: Confirm `OGMEM_AUTO_CAPTURE` is not disabled, check `.ingest-offset` advancement beside the transcript file, and verify `OG_AUTH_API_KEY` and identity headers match server authorization.
- **Uninstall**:

```text
/plugin uninstall og-memory@og-memory
/reload-plugins
```
