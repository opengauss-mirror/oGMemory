# Agent Plugin Configuration Export

[Integrations Hub](../README.md) · English | [中文](plugin-config.md)

`ogmem onboard --mode plugin` exports ready-to-merge oGMemory client configuration for an already-installed Agent. It uses only the Python standard library—no target Agent, database driver, model dependencies, or network access are required.

## 1. Usage

```bash
# Export OG_AUTH_API_KEY first using the tenant API key issued by your oGMemory admin
ogmem onboard --mode plugin --agent openclaw --non-interactive \
  --ogmem-url https://memory.example.com \
  --ogmem-api-key-env OG_AUTH_API_KEY \
  --account-id acct-1 --user-id user-1 --agent-id openclaw

# Export native ZCode Hook plugin config
ogmem onboard --mode plugin --agent zcode --non-interactive \
  --ogmem-url https://memory.example.com \
  --ogmem-api-key-env OG_AUTH_API_KEY \
  --account-id acct-1 --user-id user-1 --agent-id zcode

# Export Streamable HTTP MCP config for any Agent without a native adapter
ogmem onboard --mode plugin --agent my-agent --non-interactive \
  --mcp-url https://memory.example.com:18091/mcp \
  --ogmem-api-key-env OG_AUTH_API_KEY \
  --account-id acct-1 --user-id user-1 --agent-id my-agent
```

Omit `--non-interactive` to launch the interactive wizard. Explicit flags take precedence and only missing values are prompted. Non-interactive plugin mode without `--agent` defaults to `openclaw`.

## 2. Supported Adapters & Artifacts

| `--agent` (and aliases) | Generated Files | Target Location on the Agent Host |
| --- | --- | --- |
| `openclaw` | `openclaw.config.patch.json` | Merge `plugins` section into the active profile's `openclaw.json`; see [OpenClaw](openclaw_en.md) |
| `claude-code` / `claude` / `claude_hooks` | `claude.settings.patch.json` | Merge `env` block into project or user Claude settings; see [Claude Code](claude-code_en.md) |
| `codex` | `codex-plugin.json` | `~/.ogmemory/codex-plugin.json` or `OG_MEMORY_CODEX_CONFIG`; see [Codex](codex_en.md) |
| `zcode` | `zcode-plugin.json` | `~/.ogmemory/zcode-plugin.json` or `OG_MEMORY_ZCODE_CONFIG`; see [ZCode](zcode_en.md) |
| `antigravity` | `antigravity-plugin.json` | `~/.ogmemory/antigravity-plugin.json` or `OG_MEMORY_ANTIGRAVITY_CONFIG` · [Antigravity](antigravity_en.md) |
| `opencode` | `opencode.config.patch.json`, `ogmemory-config.json` | Append plugin declaration and copy config to `~/.config/opencode/ogmemory-config.json`; see [OpenCode](opencode.md) |
| `deepseek-harness` / `dsh` | `ogmemory.env.sh`, `ogmemory.env.ps1` | Source in the shell launching the target DSH profile; see [DSH](deepseek-harness.md) |
| `hermes` | `hermes.config.patch.yaml`, `ogmemory.env.sh`, `ogmemory.env.ps1` | Merge `memory.provider` and source env script; see [Hermes](hermes.md) |
| `deepagents` / `deepagent` | `ogmemory_deepagents.py`, `ogmemory.env.sh`, `ogmemory.env.ps1` | Pass middleware to `create_deep_agent(middleware=[...])`; see [Deep Agents](../apis/deepagents.md) |
| `agent-plugins` | `agent-plugin.json` | `~/.ogmemory/agent-plugin.json` or `OGMEM_AGENT_PLUGIN_CONFIG`; see [Portable Agent Plugin](agent-plugins_en.md) |
| `mcp` or any custom name | `mcp.config.json` | Client settings supporting Streamable HTTP MCP with custom headers; see [MCP](../apis/mcp_en.md) |

> Note: QwenPaw is installed via `qwenpaw plugin install` and configured in `data/config.json`; see [QwenPaw Guide](qwenpaw.md).

Every export includes a `README.md` detailing plugin acquisition, merging, and verification. Configuration files alone do not install plugin code. MCP and Portable Agent Plugin exports provide model-driven tools only—automatic recall, turn capture, and compaction require a native adapter.

## 3. Flags, Endpoints & Security Checks

- `--ogmem-url`: HTTP API base URL reachable from the Agent, **without `/api/v1`** (default `http://127.0.0.1:8090`; `--port` changes the default port).
- `--mcp-url`: Complete Streamable HTTP MCP URL including port and path. Required for non-interactive `mcp` and `agent-plugins` exports; never inferred from the REST URL.
- `--ogmem-api-key` / `--ogmem-api-key-env`: Service authentication key (separate from backend LLM `--api-key`).
- `--account-id`, `--user-id`, `--agent-id`: Server-authorized identity (defaults to `acct-demo`, `u-alice`, and adapter name for local dev).
- `--output-dir`: Defaults to `./ogmem-client-config/<adapter>/`. Re-running with identical content succeeds idempotently; differing existing files fail closed without overwriting.
- **HTTPS enforcement**: `opencode`, `deepseek-harness`, `antigravity`, `zcode`, and `agent-plugins` reject non-loopback `http://` endpoints during export.
- Files are written with `0600` permissions on POSIX (`0700` directory) and the default output directory is gitignored. Missing MCP keys emit `<OGMEM_TENANT_API_KEY>` placeholders that must be replaced before use.

## 4. Apply & Verify

1. Install/load the plugin on the Agent host and merge the generated config while preserving unrelated model, gateway, and plugin settings.
2. OpenClaw's `contextEngine` slot and Hermes's `memory.provider` are exclusive—check existing owners before replacing them.
3. Reload the Agent via its normal process manager (plugin export does not modify `config/ogmem.yaml` or start/stop Agents).
4. Verify `/api/v1/health` and recall for native adapters. For adapters with writeback, also verify a full cross-session save/recall turn. Verify MCP initialization, auth, tool discovery, and a live query for MCP exports.
