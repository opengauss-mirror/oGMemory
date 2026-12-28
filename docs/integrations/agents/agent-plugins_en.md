# Portable Agent Plugin Integration

[Integrations Hub](../README.md) · [Agent Plugins](README.md) · English | [中文](agent-plugins.md)

The Portable Agent Plugin (`plugins/agent-plugins/`) bundles a zero-dependency Node.js 22+ stdio MCP proxy (`servers/mcp-proxy.mjs`) and the `ogmemory-memory` Skill (`skills/ogmemory-memory/SKILL.md`), exposing exactly **3 tools** (`ogm_query_memory`, `ogm_read_memory`, `ogm_write_memory`) across Claude Code, Codex, OpenClaw, DeepSeek Harness (DSH), and any standard MCP client.

## 1. Prerequisites & Installation

### 1.1 Prepare the oGMemory MCP Server

Deploy oGMemory (see [Deployment Guide](../../deployment/README.md)) and enable Streamable HTTP MCP with role control and memory writes (see [MCP Reference](../apis/mcp_en.md)):

```yaml
mcp:
  enabled: true
  port: 8091
  path: /mcp
  enable_write_tools: true
  enable_delete_tools: false
```

Gather `mcp_url` (HTTPS for remote hosts), `api_key` (oGMemory tenant key, not an LLM key), `account_id`, `user_id`, and an authorized `agent_id`.

### 1.2 Obtain the Plugin Package

Install Node.js 22+ on the Agent host and obtain `plugins/agent-plugins/` (or build a release ZIP via `python plugins/agent-plugins/scripts/package.py --output ./dist`). No npm dependencies are required.

## 2. Connection & Configuration

### 2.1 Export Config & Run Doctor

Export `~/.ogmemory/agent-plugin.json` using the CLI (or copy `config.example.json`; see [Plugin Configuration Export](plugin-config_en.md)):

```bash
ogmem onboard --mode plugin --agent agent-plugins --non-interactive \
  --mcp-url https://memory.example.com:18091/mcp \
  --ogmem-api-key-env OG_AUTH_API_KEY \
  --account-id customer-a --user-id alice --agent-id customer-a-agent
```

Example `agent-plugin.json` (store outside the plugin directory with `chmod 600`; override path with `OGMEM_AGENT_PLUGIN_CONFIG`):

```json
{
  "mcp_url": "https://memory.example.com:18091/mcp",
  "api_key": "<tenant-key>",
  "account_id": "customer-a",
  "user_id": "alice",
  "agent_id": "customer-a-agent",
  "timeout_ms": 120000
}
```

Verify connectivity and the exact 3-tool surface:

```bash
node /absolute/path/plugins/agent-plugins/scripts/doctor.mjs
```

Expected: `connected: true` with `ogm_query_memory`, `ogm_read_memory`, and `ogm_write_memory`. Avoid running this plugin alongside a native auto-capture adapter in the same profile/workspace to prevent duplicate turn writes.

### 2.2 Client Setup Summary

| Client | MCP Registration | Skill Location & Notes |
| --- | --- | --- |
| **Claude Code** | Merge `mcpServers.ogmemory` (`type: "stdio"`, `command: "node"`, `args: ["/abs/.../mcp-proxy.mjs"]`, `env.OGMEM_AGENT_PLUGIN_CONFIG`) into `.mcp.json`; verify with `claude mcp list` | Copy `skills/ogmemory-memory/` to `.claude/skills/ogmemory-memory/` and instruct `CLAUDE.md` to invoke the skill before persistent memory actions |
| **Codex** | Add `[mcp_servers.ogmemory]` with `startup_timeout_sec = 30`, `tool_timeout_sec = 180` in `config.toml`; verify with `codex mcp list` | Copy skill to `.agents/skills/ogmemory-memory/`. For non-interactive `codex exec`, explicitly set `approval_mode = "approve"` per tool under `[mcp_servers.ogmemory.tools.<name>]` |
| **OpenClaw** | Merge `mcp.servers.ogmemory` (`requestTimeoutMs: 180000`, `connectionTimeoutMs: 30000`) into `openclaw.json` without setting `plugins.slots.contextEngine`; run `openclaw mcp probe ogmemory --json` | Copy skill to workspace `skills/ogmemory-memory/` and use a tool profile that permits MCP tools |
| **DSH** | Apply a profile patch inserting `@deepseek-ai/dsh-mcp-client` (`transport: stdio`, `serverName: ogmemory`, `toolCallTimeoutMs: 180000`, explicit `OGMEM_AGENT_PLUGIN_CONFIG`) | Load the bundled skill into your profile; tools appear as `mcp__ogmemory__ogm_*` |

## 3. Verification & Cross-Session Usage

1. In Session 1, ask the Agent to remember a unique project fact using oGMemory (`force_extract=true`, `wait=true`) and confirm the tool receipt (`ok: true`, `status: "completed"`, non-zero writes).
2. In a fresh Session 2 (new session ID, same `account_id`/`user_id`/`agent_id`), ask for the fact and confirm `ogm_query_memory` + `ogm_read_memory` calls in the client tool trace.
3. For scripted end-to-end verification against a test identity, run [`tests/e2e/run_agent_plugin_smoke.py`](../../../tests/e2e/run_agent_plugin_smoke.py). Acceptance records across all 4 clients are stored in [agent-plugins-acceptance.json](agent-plugins-acceptance.json).

## 4. Lifecycle & Runtime Behavior

- **Model-Driven 3-Tool Contract**: Exposes only `ogm_query_memory`, `ogm_read_memory`, and `ogm_write_memory`, guided by the bundled `ogmemory-memory` Skill to verify write receipts before confirming saves.
- **Identity & Scope**: Reuse `account_id`, `user_id`, and authorized `agent_id` across sessions while assigning a fresh business `session_id` per conversation; memory visibility is enforced server-side.
- **Custom Agents via MCP SDK**: Any custom agent can spawn `servers/mcp-proxy.mjs` over stdio (`initialize` → `tools/list` → `tools/call`) while managing its own business session IDs.
- **Proxy Boundaries**: Each proxy process executes requests serially without offline queues, automatic reconnect, or background subscriptions; canceling a request does not roll back an already accepted server write.

## 5. Troubleshooting & Maintenance

### 5.1 Common Checks

- **Only 2 tools visible**: Enable `mcp.enable_write_tools: true` on the server.
- **`401` / `403` errors**: Verify the oGMemory tenant key (not an LLM key), `account_id`, `user_id`, and authorized `agent_id`.
- **Non-interactive Codex approval errors**: `approval_policy = "never"` does not approve MCP writes; set `approval_mode = "approve"` per tool under `[mcp_servers.ogmemory.tools.<name>]` for isolated test identities.
- **Timeouts or MCP 404**: Increase proxy/client timeouts (`timeout_ms`, `tool_timeout_sec`) and reconnect after server restarts without blindly replaying uncertain writes.

### 5.2 Related Documentation

- [MCP Server Reference](../apis/mcp_en.md)
- [Plugin Configuration Export](plugin-config_en.md)
- Native lifecycle adapters: [Claude Code](claude-code_en.md) · [Codex](codex_en.md) · [OpenClaw](openclaw_en.md) · [DeepSeek Harness](deepseek-harness.md)
