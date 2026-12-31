# AI Agent Integrations

[Integrations Hub](../README.md) · English | [中文](README_zh.md)

Connect standalone AI coding assistants and agent runtimes to oGMemory using **9 native host plugins** or the cross-client **Portable Agent Plugin**. For in-process Python framework middleware (`LangChain Deep Agents`), see [APIs, Protocols & Frameworks](../apis/README.md).

> **Quick Config Export**: Run `ogmem onboard --mode plugin` to generate ready-to-merge client configuration files without installing server-side database or model dependencies. See [Plugin Configuration Export](plugin-config_en.md).

---

## 1. Selection Flowchart

```mermaid
flowchart TD
    Start["Connect an AI Agent to oGMemory"] --> Q1{"Supported standalone Agent host?"}
    Q1 -->|Yes| Q2{"Need automatic recall? Check writeback and Trace support below."}
    Q2 -->|Yes| Native["Use Native Host Plugin<br/>OpenClaw · Claude Code · Codex · ZCode · Antigravity<br/>OpenCode · DSH · Hermes · QwenPaw"]
    Q2 -->|"No (model-invoked tools only)"| Portable["Use Portable Agent Plugin<br/>(stdio MCP proxy + bundled Skill)"]
    Q1 -->|No| Q3{"Python framework or custom app?"}
    Q3 -->|"LangChain Deep Agents"| DA["Deep Agents Middleware<br/>(../apis/deepagents.md)"]
    Q3 -->|"MCP / REST / Python SDK"| APIs["APIs & Standard Protocols<br/>(../apis/README.md)"]
```

---

## 2. Agent Capability & Lifecycle Matrix

| Agent / Plugin | Guide | Hook / Integration Mechanism | Auto-Recall | Auto-Writeback | Compaction | Trace / Skills |
| --- | --- | --- | :---: | :---: | :---: | :---: |
| **Portable Agent Plugin** | [EN](agent-plugins_en.md) · [中文](agent-plugins.md) | Agent Plugins 1.0 stdio proxy + `SKILL.md` (3 tools) | Model-driven (`ogm_query_memory`) | Model-driven (`ogm_write_memory`) | — | Bundled `ogmemory-memory` Skill |
| **OpenClaw** | [EN](openclaw_en.md) · [中文](openclaw.md) | Context Engine plugin (`og-memory-context-engine`) | `assemble` (`/prefetch` + `/compose`) | `ingest` + `afterTurn` | Two-phase takeover (with failure reporting) | Full Trace hooks + Tool-Result Externalization |
| **Claude Code** | [EN](claude-code_en.md) · [中文](claude-code.md) | Native Hooks (`hooks.json`) | `UserPromptSubmit` (`/compose`) | `Stop` (detached) & `PreCompact` (sync) | Pre-compaction sync flush | Local Trace spool + `Read`/`Bash` filters + `/og-*` |
| **Codex** | [EN](codex_en.md) · [中文](codex.md) | Full 11-stage lifecycle Hooks | `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `SubagentStart` | `Stop`, `SubagentStop`, `SessionEnd` | `PreCompact` + `PostCompact` | Canonical Trace across all 11 stages |
| **ZCode** | [EN](zcode_en.md) · [中文](zcode.md) | Native Hooks (`hooks.json`) + local SQLite queue | `SessionStart`, `UserPromptSubmit` (memory + Skills) | `Stop` writeback (local queue + `--resume-delivery`) | — | Full Trace capture (tools, permissions, failures) |
| **Antigravity** | [中文](antigravity.md) · [EN](antigravity_en.md) | Node.js 22+ Hooks | `PreInvocation(0)` | — | — | `SessionStart` |
| **OpenCode** | [中文](opencode.md) | OpenCode lifecycle hooks (1.15.11+) | `chat.message` + `system.transform` | Multi-boundary `/after_turn` flush | `experimental.session.compacting` flush | Async redacted canonical Trace |
| **DeepSeek Harness (DSH)** | [中文](deepseek-harness.md) | DSH plugin (`0.1.1` for `0.1.5-rc.2`; `0.2.1` for `0.2.1-rc.2`) | Pre-turn context injection | Background `/after_turn` queue | — | Persistent per-session Trace queue; Web UI & Headless |
| **Hermes Agent** | [中文](hermes.md) | Native `MemoryProvider` | `prefetch` (`/compose`) | `sync_turn` (`/after_turn`) | Session end/switch/compact sync | Explicit `ogmemory_search` & `ogmemory_remember` tools |
| **QwenPaw** | [中文](qwenpaw.md) | Official `PluginApi` & AgentScope middleware (2.1.x+) | Pre-model `/compose` (cached per tool loop) | Post-turn `/after_turn` + `bootstrap` | Auto & manual `/compact` hooks | Canonical Trace (`permission_request`, tools, turns) |

---

## 3. Configuration Export & Testing

- **Export Ready-to-Merge Configs**: [Plugin Configuration Export](plugin-config_en.md) supports `openclaw`, `claude-code`, `codex`, `zcode`, `antigravity`, `opencode`, `deepseek-harness`, `hermes`, `deepagents`, `agent-plugins`, and custom MCP targets.
- **Need Protocol / Database Guides?** See [APIs & Standard Protocols](../apis/README.md) or [Databases & External Backends](../backends/README.md).
- **End-to-End Verification**: See [E2E Testing & Evaluation Guide](../../testing/README.md).
