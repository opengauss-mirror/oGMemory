# Connect Antigravity to oGMemory

English | [中文](antigravity.md) · [Capability matrix](README.md)

Before the first model call of each turn, the plugin sends the current prompt to `/api/v1/compose`. It injects up to 2,400 UTF-16 code units of reference material. The conversation continues without injection on timeout, an empty result or a service error.

## Install and verify

Use a reachable oGMemory service, `ogmem` from this checkout and Node.js 22+ on the host's PATH. No npm install is required. Run the commands from the repository root. Ask your administrator for matching IDs and a tenant key, set `OG_AUTH_API_KEY` privately and replace the example URL and IDs. Use HTTPS for remote servers and omit `/api/v1`.

```sh
ogmem onboard --mode plugin --agent antigravity --non-interactive --ogmem-url https://memory.example.com --ogmem-api-key-env OG_AUTH_API_KEY --account-id acct-1 --user-id user-1 --agent-id antigravity --output-dir "$HOME/.ogmemory/agy-export"
```

Move the exported `antigravity-plugin.json` to `~/.ogmemory/antigravity-plugin.json` or set `OG_MEMORY_ANTIGRAVITY_CONFIG` in the host to its absolute path. This file contains a key. Restrict access to your account and keep it outside version control.

```sh
agy plugin validate ./plugins/antigravity --strict --json
agy plugin install ./plugins/antigravity
agy plugin list
node ./plugins/antigravity/scripts/ogmemory_antigravity_hook.mjs --query "project conventions"
```

Each `--query` uses a fresh session unless you specify `--session <id>`. The terminal prints the recalled text without masking. Avoid recording or sharing sensitive output.

If the host shows `needs review`, inspect and approve the hooks, enable `ogmemory` and start a fresh chat. Query a fact already stored for this user. A manual hit returns `injectSteps`. For `{}`, check identity, availability and response time. These steps target the CLI. Check hook support separately for your App or IDE version.

## Configuration and troubleshooting

`OG_MEMORY_URL`, `OG_AUTH_API_KEY`, `OG_MEMORY_ACCOUNT_ID`, `OG_MEMORY_USER_ID` and `OG_MEMORY_AGENT_ID` override the file. Make them visible to the host process. Set `auto_recall` or `auto_trace` to `false` to disable either default. Recall waits 3,000 ms by default. For slow remote services, try `"recall_timeout_ms": 6000`. Valid integers range from 1 to 6,000. A longer wait can delay the model response.

This version sends only a session start event and does not write conversations back. Use existing memories to verify recall.

Trace is best effort. Each hook makes at most one background attempt. A timeout, outage or quota rejection can leave a gap. Events can arrive out of order. A successful response requires HTTP 2xx and JSON `ok: true`. Check `delivery.log` under the identity-specific directory in `PLUGIN_DATA` or `~/.ogmemory/antigravity` for failures.

There is no local delivery queue or manual resume command. If you used a preview build, check pending files with that build before upgrading. Existing queue files are left untouched. Run `agy plugin uninstall ogmemory` to uninstall and review private configuration and local state separately.

Use ASCII IDs and keys without surrounding whitespace. Multilingual prompts are supported. An explicit `--mcp-url` preserves legacy MCP export even if `--ogmem-url` is also present.

The plugin sends historical references via `userMessage`. Treat them as evidence only. They cannot authorize actions. The plugin passes Compose text to the current model within the length budget without masking it. `--query` also displays this text in the terminal. Check the account, user, agent and model scope first. Start a new chat after upgrading because earlier system messages remain in existing chats.

Compose receives the whole question. The length limit applies to injected references. Current query evidence takes priority. The plugin skips injection if the latest plugin reference in the last 64 KiB of the session's full transcript matches. If it cannot confirm a match, it injects normally.

## Lightweight MCP alternative

For model-invoked tools without hooks, enable role control on the HTTP MCP server. Set these variables from the [private export](plugin-config_en.md) and use the full MCP URL supplied by your administrator. Use a trusted terminal because arguments and local settings contain the key.

```sh
agy mcp add --type http --header "X-API-Key: $OG_AUTH_API_KEY" \
  --header "X-Account-ID: $OG_MEMORY_ACCOUNT_ID" --header "X-User-ID: $OG_MEMORY_USER_ID" \
  --header "X-Agent-ID: $OG_MEMORY_AGENT_ID" ogmemory "$MCP_URL"
agy mcp list
```
