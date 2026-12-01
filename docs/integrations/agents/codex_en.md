# Codex Integration Guide

[Integrations Hub](../README.md) · [Agent Plugins](README.md) · English | [中文](codex.md)

The native Codex plugin (`plugins/ogmemory/`) connects all **11 Codex lifecycle hooks** to a remote or local oGMemory HTTP service.

## 1. Prerequisites & Installation

- Codex Desktop App or Codex CLI with plugin and Hooks support
- Python 3.11+ (used to execute hook scripts)
- Reachable oGMemory HTTP server (remote HTTPS or local/WSL2)

For Windows Codex App users: prepare a reachable oGMemory server → install the plugin from Windows PowerShell → create `%USERPROFILE%\.ogmemory\codex-plugin.json` in Windows → fully quit and relaunch the App → trust the hooks in `/hooks`.

### 1.1 Install the Plugin

```bash
codex plugin marketplace add https://gitcode.com/opengauss/oGMemory.git --ref dev --sparse .agents/plugins --sparse plugins/ogmemory
codex plugin add ogmemory@ogmemory
codex plugin list
```

Verify `ogmemory@ogmemory` is listed, restart Codex, open `/hooks`, and trust all **11 lifecycle hooks**.

On Windows, if `codex` is not on `PATH`, locate the bundled `codex.exe` under `$env:LOCALAPPDATA\OpenAI\Codex\bin` and run the same `plugin marketplace add` / `plugin add` commands using the same Windows user and `CODEX_HOME` (`%USERPROFILE%\.codex`), then fully restart Codex App.

## 2. Connection & Configuration

### 2.1 Configuration File & Environment Variables

Create `~/.ogmemory/codex-plugin.json` (or export it via `ogmem onboard --mode plugin --agent codex`; see [Plugin Configuration Export](plugin-config_en.md)):

```json
{
  "url": "https://memory.example.com",
  "api_key": "<tenant-key>",
  "account_id": "<account-id>",
  "user_id": "<user-id>",
  "agent_id": "codex"
}
```

- Use HTTPS for remote `url` and omit `/api/v1`. Leave `api_key` empty if role control is disabled locally.
- Override config path with `OG_MEMORY_CODEX_CONFIG`. Never commit files containing API keys.
- If omitted on local dev, defaults are `http://127.0.0.1:8090`, `acct-demo`, `u-codex`, `codex`.

Environment overrides (higher priority than JSON):

| Variable | JSON Field |
| --- | --- |
| `OG_MEMORY_URL` | `url` |
| `OG_AUTH_API_KEY` | `api_key` |
| `OG_MEMORY_ACCOUNT_ID` | `account_id` |
| `OG_MEMORY_USER_ID` | `user_id` |
| `OG_MEMORY_AGENT_ID` | `agent_id` |

### 2.2 Automatic Capture & Recall Controls

`OGMEM_AUTO_CAPTURE` and `OGMEM_AUTO_RECALL` default to `true` (also configurable via `"auto_capture"` and `"auto_recall"` in `codex-plugin.json`; env vars take precedence; `1`/`true`/`yes` enables). Restart Codex after changes. Disabling capture stops buffering, turn writeback, bootstrap, compaction, subagent writes, and dispose while keeping recall and Trace active.

## 3. Verification & Cross-Session Usage

1. Task 1: `"Remember: the Codex verification code is OG-CODEX-2026. Reply only 'Recorded'."`
2. Fresh Task 2: `"What is the Codex verification code? Reply with the code only."` → expected `OG-CODEX-2026`.

## 4. Lifecycle & Runtime Behavior

The plugin wires all **11 lifecycle hooks** via [`plugins/ogmemory/hooks/hooks.json`](../../../plugins/ogmemory/hooks/hooks.json):

| Codex Hook | oGMemory Endpoint | Timeout / Context Limit | Purpose |
| --- | --- | --- | --- |
| `SessionStart` | `/bootstrap`, `/compose` | 30s / 2500 chars | Initialize session and inject relevant memory |
| `UserPromptSubmit` | `/compose` | 15s / 2500 chars | Record prompt and recall task memory |
| `PreToolUse` | `/compose` | 15s / 1800 chars | Recall tool constraints before tool execution |
| `PermissionRequest` | `/trace/events` | 8s | Capture permission-request context |
| `PostToolUse` | `/trace/events` | 8s | Capture bounded tool inputs and outputs |
| `PreCompact` | `/prepare_compaction` | 15s | Prepare extraction and compaction state |
| `PostCompact` | `/compact` | 15s | Commit compaction state |
| `SubagentStart` | `/prepare_subagent_spawn`, `/compose` | 30s / 2500 chars | Initialize subagent and inject memory |
| `SubagentStop` | `/on_subagent_ended` | 15s | Persist subagent outcome and close lifecycle |
| `Stop` | `/after_turn` | 15s | Persist completed user/assistant turn |
| `SessionEnd` | `/dispose` | 3s | Flush pending memory and release session |

Every stage posts redacted events to `/api/v1/trace/events`. Hook failures fail open without blocking Codex; injected memories are treated as untrusted reference data.

## 5. Troubleshooting & Maintenance

- **Recall misses across tasks**: Verify all 11 hooks are trusted in `/hooks`, confirm the config file location (`%USERPROFILE%\.ogmemory\codex-plugin.json` on Windows, separate from WSL2 home), inspect server logs (`ogmem logs --service ogmem`), and verify `account_id` / `user_id` / `agent_id`.
- **Windows App config not taking effect**: Store `auto_capture` / `auto_recall` and connection settings in `codex-plugin.json` instead of shell-only env vars, then fully quit and relaunch Codex App.
- **Endpoint unreachable**: Verify `/api/v1/health` (or `Test-NetConnection 127.0.0.1 -Port 8090` for WSL2) before retrying.
