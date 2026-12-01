# ZCode Native Hook Integration Guide

[Integrations Hub](../README.md) · [Agent Plugins](README.md) · English | [中文](zcode.md)

The native ZCode plugin (`plugins/zcode/`) wires **7 ZCode lifecycle hooks** to oGMemory, providing automatic memory and published Skill recall, `Stop`-time turn writeback, full canonical Trace capture (tools, permission requests, and failures), and a durable local SQLite delivery queue with background draining. To extract reusable Agent Memory from captured traces, enable Agent Memory on the server (see [Agent Memory Deployment](../../../deploy/agent-memory.md)).

## 1. Prerequisites & Installation

1. Deploy the [oGMemory HTTP server](../apis/http-rest_en.md) and prepare an authorized tenant, user, and agent. With role control enabled, use a member key authorized for the target agent. **HTTPS is mandatory for non-loopback endpoints** (loopback HTTP `127.0.0.1` / `localhost` / `::1` is allowed for local SSH forwarding).
2. Verify `python` (Python 3.10+ with built-in `sqlite3`) is executable by ZCode. If your interpreter has another name (e.g., `python3`), update `command` in `plugins/zcode/hooks/hooks.json` to its absolute path.
3. Merge the following into `~/.zcode/cli/config.json` (preserving existing plugin directories and settings) and start a new task:

```json
{
  "plugins": {
    "enabled": true,
    "dirs": ["/absolute/path/to/oGMemory/plugins/zcode"]
  },
  "hooks": {
    "enabled": true
  }
}
```

## 2. Connection & Configuration

### 2.1 Configuration Export & Environment Variables

Export your private config via CLI (see [Plugin Configuration Export](plugin-config_en.md)):

```bash
ogmem onboard --mode plugin --agent zcode --non-interactive \
  --ogmem-url https://memory.example.com \
  --ogmem-api-key-env OG_AUTH_API_KEY \
  --account-id acct-1 --user-id u-zcode --agent-id zcode
```

Place `zcode-plugin.json` at `~/.ogmemory/zcode-plugin.json`, or point `OG_MEMORY_ZCODE_CONFIG` to a private path. Environment variables (`OG_MEMORY_URL`, `OG_AUTH_API_KEY`, `OG_MEMORY_ACCOUNT_ID`, `OG_MEMORY_USER_ID`, `OG_MEMORY_AGENT_ID`) override JSON fields.

### 2.2 Feature Toggles & Queue Settings

| Env Variable (JSON Key) | Default | Description |
| --- | --- | --- |
| `OGMEM_AUTO_RECALL` (`auto_recall`) | `true` | Enable memory & published Skill auto-recall |
| `OGMEM_AUTO_CAPTURE` (`auto_capture`) | `true` | Enable `Stop` conversation writeback |
| `OGMEM_AUTO_TRACE` (`auto_trace`) | `true` | Enable canonical Trace capture |
| `OGMEM_TRACE_CAPTURE_CONTENT` (`trace_capture_content`) | `true` | Include redacted Trace bodies (12,000 B/field cap, 63,000 B payload cap) |
| `OGMEM_FORCE_EXTRACT_ON_STOP` (`force_extract_on_stop`) | `false` | Do not force extraction on every Stop; explicit remember markers still trigger extraction |
| `OGMEM_ZCODE_QUEUE_LIMIT` | `10000` | Max pending queued records per service identity |
| `OGMEM_ZCODE_RETENTION_DAYS` | `7` | Retention window in days for completed records & turn mappings |
| `ZCODE_PLUGIN_DATA` | `~/.ogmemory/zcode` | Storage directory for `state.sqlite` and `delivery.log` |

## 3. Verification & Cross-Session Usage

Run a direct CLI recall check:

```bash
python plugins/zcode/scripts/ogmemory_zcode_hook.py --query "your query" --session zcode-test
```

End-to-end cross-session checklist:

1. In a ZCode session, run a tool call and ask the Agent to remember a distinct fact.
2. Confirm tool trace events, turn archival, and extraction on the oGMemory server, then query the fact in a fresh session after indexing completes.
3. If Agent Memory is enabled on the server, verify reusable experience extraction from the finalized trace.

## 4. Lifecycle & Runtime Behavior

### 4.1 7-Hook Lifecycle Mapping (`plugins/zcode/hooks/hooks.json`)

All hooks invoke `${ZCODE_PLUGIN_ROOT}/scripts/ogmemory_zcode_hook.py` (`timeoutMs: 7500`):

| ZCode Hook | Auto-Recall | Trace `event_type` | Turn Writeback Behavior |
| --- | --- | --- | --- |
| `SessionStart` | Calls `/compose` to inject initial project/user context | `session_start` | Prunes expired local queue records |
| `UserPromptSubmit` | Calls `/compose` + `/skills?q=...` (fetches top Skill body when `score >= 0.20`; capped at 2400 chars / 9600 bytes) | `user_message` | Saves prompt for the active turn in SQLite |
| `PreToolUse` | — | `tool_start` | — |
| `PermissionRequest` | — | `permission_request` | — |
| `PostToolUse` | — | `tool_success` | — |
| `PostToolUseFailure` | — | `tool_failure` | — |
| `Stop` | — | `turn_end` | Enqueues user + assistant turn to `/after_turn` (if a turn fires multiple Stops, user prompt is attached only on the first write; explicit phrases `remember` / `记住` / `记下` / `保存到记忆` automatically set `forceExtract: true`) |

### 4.2 Local SQLite Asynchronous Queue

- Turn writebacks and Trace events queue independently in `state.sqlite` and are flushed asynchronously by a detached background `--drain` worker (65 s lease), keeping ZCode responsive.
- After transient network outages, subsequent hooks automatically restart the worker to retry pending rows.

## 5. Troubleshooting & Maintenance

- **Delivery paused after config or auth error**: Fix `zcode-plugin.json` or credentials and resume delivery with the same config and `ZCODE_PLUGIN_DATA`:
  ```bash
  python plugins/zcode/scripts/ogmemory_zcode_hook.py --resume-delivery
  ```
- **Inspect delivery diagnostics**: Check `<ZCODE_PLUGIN_DATA>/delivery.log` (default `~/.ogmemory/zcode/delivery.log`).
- **Hook execution failures**: Confirm `command` in `plugins/zcode/hooks/hooks.json` resolves to Python 3.10+ with `sqlite3`, and verify non-loopback endpoints use HTTPS.
