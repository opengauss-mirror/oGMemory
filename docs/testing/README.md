# oGMemory E2E Testing & Memory Evaluation Guide

[Documentation Hub](../README.md) · English | [中文](README_zh.md)

This guide covers how to run every end-to-end (E2E) test suite, live smoke test, multi-host memory evaluation pipeline, and browser UI verification script under `tests/e2e/`. Run all commands from the repository root.

---

## 1. Complete `tests/e2e/` Suite Index

| Category | Script / File | Prerequisites & Target | Typical Command |
| --- | --- | --- | --- |
| **HTTP Lifecycle** | `test_session_lifecycle.py` | AGFS (`:1833`) + ContextEngine (`:8090`) | `PYTHONPATH=. python tests/e2e/test_session_lifecycle.py` |
| **1000-Turn Stress** | `test_stress_1000_turns.py` | ContextEngine (`:8090`); optional LoCoMo dataset | `PYTHONPATH=. python tests/e2e/test_stress_1000_turns.py --synthetic` |
| **Concurrency Perf** | `perf_locomo_concurrency.py` | Running HTTP server + LoCoMo JSON | `python tests/e2e/perf_locomo_concurrency.py --base http://127.0.0.1:8090/api/v1 --workers 4` |
| **OpenClaw Native MCP** | `test_openclaw_mcp_native.py` | `pytest`; live probe requires `openclaw` CLI (`integration` marker) | `pytest tests/e2e/test_openclaw_mcp_native.py -m integration -v` |
| **Portable Plugin Smoke** | `run_agent_plugin_smoke.py` | Node.js 22+, `OGMEM_AGENT_PLUGIN_CONFIG`, writable MCP server | `python tests/e2e/run_agent_plugin_smoke.py` |
| **Deep Agents Smoke** | `run_deepagents_smoke.py` | `.[deepagents]` + `langchain-openai` + live LLM & server | `python tests/e2e/run_deepagents_smoke.py --wait-seconds 300` |
| **External KB / RAGFlow Smoke** | `run_resource_ragflow_smoke.py` | Role control enabled + `knowledge_base.mode: external` (`ragflow`) | `python tests/e2e/run_resource_ragflow_smoke.py` |
| **Multi-Host Memory Eval** | `eval.py` (shared lib `agent_plugin_locomo.py`) | 7 native plugin adapters + MCP + Deep Agents (`ingest→qa→judge→stat`) | `python tests/e2e/eval.py --help` |
| **7 Native Plugin Adapters** | `run_{openclaw,opencode,claude_code,hermes,dsh,codex,qwenpaw}_plugin_locomo.py` | Respective Agent host + repo plugin (DSH pins in `environments/dsh/package.json`) | `python tests/e2e/eval.py ingest ... --agent <host> --transport plugin` |
| **MCP / Deep Agents Eval** | `run_mcp_locomo.py`, `run_deepagents_locomo.py` | Streamable HTTP MCP + OpenClaw Gateway, or `--host-factory` | See Section 5 |
| **Judge, Audit & Retrieval** | `judge_parallel.py`, `evaluation_audit.py`, `evaluation_settlement.py`, `eval_retrieval.py` | Resumable parallel LLM judge, read-only durable settlement, retrieval diagnostics | See Section 5.5 |
| **Browser UI E2E (Shared Spaces & memoryBot)** | `shared_spaces_browser.cjs`, `shared_spaces_live_browser.cjs`, `shared_spaces_permissions.cjs`, `memorybot_identity_browser.cjs` | Node.js `node --test` + Chrome + Puppeteer / Playwright (`shared_spaces_ux_contract.md`, `premium-ui.json`) | `node --test tests/e2e/shared_spaces_browser.cjs` · `node --test tests/e2e/memorybot_identity_browser.cjs` |
| **Migration viewer browser E2E** | `migration_viewer_browser.cjs` | Node.js, Playwright and Chromium with mocked migration API | `node --test tests/e2e/migration_viewer_browser.cjs` |

> **Pytest Marker Note**: `pyproject.toml` registers **only one** pytest marker: **`integration`** (tests requiring AGFS, OpenClaw CLI, or external services). Do not pass unregistered `-m` markers.

---

## 2. Environment Setup

E2E and evaluation scripts require Python 3.11+, Git, and `curl`:

```bash
python3 -m venv .venv-e2e
source .venv-e2e/bin/activate
python -m pip install -e '.[dev,e2e]'
mkdir -p results tests/e2e/data
```

Start your oGMemory service following [Quickstart](../QUICKSTART.md), [Deployment Guide](../deployment/README.md), and [Configuration Reference](../OGMEMORY_ENV_en.md), then verify `/api/v1/health`:

```bash
curl -fsS http://127.0.0.1:8090/api/v1/health
```

---

## 3. HTTP Lifecycle, Stress & Concurrency Suites

### 3.1 Session Lifecycle (`test_session_lifecycle.py`)

Exercises `/sessions/<sid>/messages`, `/after_turn` accumulation, `/commit`, and `/compose` against `http://localhost:8090/api/v1` (local dev mode without auth):

```bash
PYTHONPATH=. python tests/e2e/test_session_lifecycle.py
```

### 3.2 1000+ Turn Stress Test (`test_stress_1000_turns.py`)

Loads `tests/e2e/data/locomo10.json` if present, or runs synthetic dialogues with `--synthetic`:

```bash
PYTHONPATH=. python tests/e2e/test_stress_1000_turns.py --synthetic --num-turns 1200 --threshold 500
```

### 3.3 Multi-Session Concurrency Perf (`perf_locomo_concurrency.py`)

Drives concurrent `/after_turn` and `/compose` sessions to trigger server perf spans and print a JSON summary (defaults to `OGMEM_BASE_URL_TEST` or `http://127.0.0.1:8091/api/v1`):

```bash
python tests/e2e/perf_locomo_concurrency.py \
  --base http://127.0.0.1:8090/api/v1 \
  --data tests/e2e/data/locomo10.json \
  --sample 0 --sessions 4 --turns 12 --workers 4 \
  --account acct-perfconc --user u-perfconc --agent main
```

Optional flags: `--prefix`, `--no-compose`, `--marker`.

---

## 4. Protocol, Plugin & External Knowledge Base Smoke Tests

### 4.1 OpenClaw Native MCP Probe (`test_openclaw_mcp_native.py`)

```bash
# Offline filter & probe-parser checks
pytest tests/e2e/test_openclaw_mcp_native.py -m "not integration" -q

# Live OpenClaw CLI + Streamable HTTP MCP probe (skips if openclaw is unavailable)
OPENCLAW_BIN="$(command -v openclaw)" pytest tests/e2e/test_openclaw_mcp_native.py -m integration -v
```

### 4.2 Portable Agent Plugin Live Smoke (`run_agent_plugin_smoke.py`)

Spawns `plugins/agent-plugins/servers/mcp-proxy.mjs` over stdio, asserts the 3-tool surface, writes a unique fact (`force_extract=true, wait=true`), and recalls + reads it in a new session. **Use an isolated test identity** (see [Portable Agent Plugin](../integrations/agents/agent-plugins_en.md)):

```bash
export OGMEM_AGENT_PLUGIN_CONFIG="/absolute/path/private/test-agent-plugin.json"
python tests/e2e/run_agent_plugin_smoke.py
```

### 4.3 LangChain Deep Agents Live Smoke (`run_deepagents_smoke.py`)

Runs real sync & async `create_deep_agent` sessions with `OGMemoryMiddleware`, writing JSON reports to `.tmp/deepagents-e2e/` (see [Deep Agents Guide](../integrations/apis/deepagents.md)):

```bash
python -m pip install -e '.[deepagents]' 'langchain-openai>=1.1,<2'
export OGMEM_URL="http://127.0.0.1:8090"
export OGMEM_API_KEY="<test-tenant-key>"
export OGMEM_ACCOUNT_ID="acct-test"
export OGMEM_USER_ID="u-deepagents-smoke"
export OGMEM_AGENT_ID="deepagents-test"
export LLM_BASE_URL="https://provider.example/v1"
export LLM_MODEL="gpt-4o-mini"
export LLM_API_KEY="<llm-key>"

python tests/e2e/run_deepagents_smoke.py --wait-seconds 300
```

### 4.4 External Knowledge Base / RAGFlow Document Smoke (`run_resource_ragflow_smoke.py`)

Exercises the full document lifecycle on `server/document_resource_api.py` backed by a live RAGFlow server:

1. Uploads a uniquely tagged text document via `POST /api/v1/resources/documents` (`201`, verifying `id` and `uri`);
2. Polls `GET /api/v1/resources/documents/<id>` up to 120 s until `index_state == "ready"` and `chunk_count > 0`;
3. Downloads exact bytes via `GET /api/v1/resources/documents/<id>/content`;
4. Searches via `POST /api/v1/resources/documents/search` verifying `uri`, `content`, `chunk_id`, and positive integer `rank`;
5. Replaces the document in place via `PUT /api/v1/resources/documents/<id>` and re-verifies indexing, download, and search;
6. Executes `DELETE /api/v1/resources/documents/<id>` twice to verify cleanup and idempotent `204` behavior.

Run (requires `role_control_enabled: true` and `knowledge_base.mode: external` with `provider: ragflow`):

```bash
export OGMEM_BASE_URL="http://127.0.0.1:8090"
export OGMEM_API_KEY="<tenant-user-or-admin-key>"
python tests/e2e/run_resource_ragflow_smoke.py
```

Exits `0` with a JSON timing/status report (`2` if env vars are missing; `1` on assertion failure with automatic cleanup in `finally`).

---

## 5. Multi-Host Memory Evaluation (`eval.py` 4-Stage Pipeline)

```mermaid
flowchart LR
    Data["LoCoMo or Custom memory JSON"] --> Eval["tests/e2e/eval.py"]
    Eval --> Plugins["7 Native Plugin Adapters<br/>openclaw / opencode / claude-code /<br/>hermes / dsh / codex / qwenpaw"]
    Eval --> MCP["run_mcp_locomo.py<br/>(mcp / gateway)"]
    Eval --> DA["run_deepagents_locomo.py<br/>(--host-factory)"]
    Plugins --> S["oGMemory HTTP / MCP"]
    MCP --> S
    DA --> S
```

All evaluation adapters share four stages: `ingest` (replay sessions and settle writes/indexes) → `qa` (fresh logical session per question with `Answer the question directly: {question}`) → `judge` (LLM grading as `CORRECT` / `WRONG`) → `stat` (accuracy, per-category breakdown, and token totals).

### 5.1 Evaluation Adapter Matrix

| Selector Flags | Backing Script | Transport / Mode |
| --- | --- | --- |
| `--agent openclaw --transport plugin` | `run_openclaw_plugin_locomo.py` | Managed OpenClaw Context Engine plugin |
| `--agent opencode --transport plugin` | `run_opencode_plugin_locomo.py` | Native OpenCode plugin (`--disable-host-tools`) |
| `--agent claude-code --transport plugin` | `run_claude_code_plugin_locomo.py` | Native Claude Code Hooks (Anthropic endpoint) |
| `--agent hermes --transport plugin` | `run_hermes_plugin_locomo.py` | Native Hermes `MemoryProvider` |
| `--agent dsh --transport plugin` | `run_dsh_plugin_locomo.py` | DeepSeek Harness plugin (pinned deps in `tests/e2e/environments/dsh/package.json`) |
| `--agent codex --transport plugin` | `run_codex_plugin_locomo.py` | Native Codex Hooks (Responses API) |
| `--agent qwenpaw --transport plugin` | `run_qwenpaw_plugin_locomo.py` | Official QwenPaw middleware + Console API |
| `--agent openclaw --transport mcp` | `run_mcp_locomo.py` | Managed OpenClaw Gateway using Streamable HTTP MCP tools |
| `--agent openclaw --transport ce` | `run_openclaw_plugin_locomo.py` | Existing OpenClaw CE Gateway (`--base-url`) |
| `--agent openclaw --transport gateway` | `run_mcp_locomo.py` | Existing MCP Gateway (`--base-url` + `--gateway-state-dir`) |
| Standalone | `run_deepagents_locomo.py` | Custom `OGMemoryMiddleware` app via `--host-factory module:fn` |

### 5.2 Datasets

**Option A — LoCoMo Dataset (CC BY-NC 4.0)**:

```bash
curl -fL https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json \
  -o tests/e2e/data/locomo10.json
```

Use `--sample 0 --sessions 1-4 --count 35` for fast iteration, `--sample 0` for `conv-26` (19 sessions, 152 category 1–4 questions), or `--all-samples` for all 10 conversations (272 sessions, 1540 category 1–4 questions; category 5 excluded).

**Option B — Custom Memory Dataset (`--dataset-format memory`)**:

```json
[
  {
    "sample_id": "release-window",
    "sessions": [
      {
        "session_id": "planning-1",
        "message": "Alice: Atlas code freeze is every Wednesday at 18:00.",
        "date_time": "2026-10-19 10:00"
      }
    ],
    "questions": [
      {
        "question": "When is Atlas code freeze?",
        "answer": "Every Wednesday at 18:00",
        "category": "release",
        "evidence": ["planning-1"]
      }
    ]
  }
]
```

`--dataset-format auto` (default) auto-detects both schemas.

### 5.3 Standard 4-Stage Workflow

Use a fresh user and agent identity per run, with `--verify-writes` (strict fingerprint + idle + outbox + dispose verification) and `--read-only-qa` (blocks writes during QA):

```bash
export MEMORY_URL="http://127.0.0.1:8090"
export MEMORY_ACCOUNT="locomo-eval"
export RUN_ID="opencode-$(date +%Y%m%d-%H%M%S)"
export MEMORY_USER="eval-$RUN_ID"
export MEMORY_AGENT="agent-$RUN_ID"
export DATA="$PWD/tests/e2e/data/locomo10.json"
export OUT="$PWD/results/$RUN_ID"
mkdir -p "$OUT"

COMMON=(
  --agent opencode --transport plugin
  --user "$MEMORY_USER" --account-id "$MEMORY_ACCOUNT" --memory-agent-id "$MEMORY_AGENT"
  --run-id "$RUN_ID" --ogmemory-url "$MEMORY_URL"
  --ogmemory-api-key-env OGMEM_LOCOMO_OGMEMORY_API_KEY
  --llm-api-key-env OGMEM_API_KEY --llm-base-url "$MODEL_BASE" --llm-model "$MODEL_NAME"
  --sample 0 --sessions 1-4 --verify-writes --parallel 2
  --opencode-command "$(command -v opencode)" --disable-host-tools
)

# 0. Preflight
python tests/e2e/eval.py ingest "$DATA" "${COMMON[@]}" --runtime-root "$OUT/pre" --output-dir "$OUT/preflight" --preflight-only

# 1. Ingest
python tests/e2e/eval.py ingest "$DATA" "${COMMON[@]}" \
  --runtime-root "$OUT/runtime" --output-dir "$OUT/artifacts" \
  --ingest-record "$OUT/ingest-record.json" --output "$OUT/ingest.txt"

# 2. QA (read-only)
python tests/e2e/eval.py qa "$DATA" "${COMMON[@]}" --read-only-qa --count 35 \
  --runtime-root "$OUT/runtime" --output-dir "$OUT/artifacts" --output "$OUT/qa"

# 3. Judge
python tests/e2e/eval.py judge "$OUT/qa.csv" \
  --judge-api-key-env OGMEM_API_KEY --api-base "$MODEL_BASE" --judge-model "$MODEL_NAME" \
  --judge-profile locomo --judge-api-mode chat --judge-parallel 1 \
  --output-dir "$OUT/artifacts" --output "$OUT/qa_judged.csv"

# 4. Stat
python tests/e2e/eval.py stat "$OUT/qa_judged.csv" \
  --output-dir "$OUT/artifacts" --output "$OUT/summary.json"
```

- **MCP Evaluation**: Start writable Streamable HTTP MCP (`ogmem mcp --transport streamable-http --port 8091 --path /mcp`), export `OGMEMORY_MCP_URL`, `OGMEMORY_MCP_API_KEY`, `OGMEMORY_MCP_ACCOUNT_ID`, and `LOCOMO_OPENCLAW_CONFIG`, then pass `--agent openclaw --transport mcp --openclaw-port 18792`.
- **Deep Agents Evaluation**: `python tests/e2e/run_deepagents_locomo.py ingest "$DATA" --host-factory my_app.eval_host:create_host --run-id "$RUN_ID" --sample 0 --verify-writes`.
- **One-Click Deployment Wrapper**: On quickstart deployments ([`deploy/user-quickstart/README_zh.md`](../../deploy/user-quickstart/README_zh.md)), run `bash deploy/user-quickstart/test-locomo.sh --config ./locomo.env --sample 0` (or `--all`).

### 5.4 Key Flags & Output Artifacts

| Flag / Artifact | Description |
| --- | --- |
| `--verify-writes` / `--write-wait-timeout` | Strict source fingerprint, idle, outbox drain, and dispose settlement check (default `1200s`) |
| `--read-only-qa` | Intercepts plugin writes during QA or restricts managed MCP to query/read tools |
| `--judge-api-mode chat\|responses` / `--judge-disable-thinking` | Choose Judge API protocol and optionally disable reasoning thinking |
| `--force-ingest` / `--clear-ingest-record` / `--resume` | Control re-ingestion and invocation log resumption |
| `summary.json`, `qa.csv`, `qa_judged.csv` | Coverage, overall accuracy (`CORRECT / total rows`), per-category accuracy, timing, and token totals |
| `artifacts/source-completion.json`, `artifacts/*-write-observations.json`, `artifacts/*-tool-receipts.json` | Audit evidence for write settlement, QA write interception, and native MCP tool receipts |

### 5.5 Parallel Judge, Read-Only Audit & Retrieval Diagnostics

- **`judge_parallel.py`**: Resumable parallel LLM grader backing `eval.py judge`; reuses graded rows matching `(sample_id, qi, question, expected, response)` and judge signature, supporting `--judge-parallel N`, `--rate-limit-retry-delay`, and `--stop-on-rate-limit`.
- **`evaluation_audit.py` & `evaluation_settlement.py`**: Read-only isolated-account verification modules inspecting `NODE_AUDIT_ACCOUNT_ROOT` for `expected_user_texts` hashes, `completed_request_ids`, outbox/DLQ drain, and embedding dimension/finiteness checks.
- **`eval_retrieval.py`**: Direct retrieval keyword-overlap diagnostic script (note: legacy helper targeting `/api/v1/assemble`, reading `CONTEXTENGINE_URL`, default `http://localhost:8090`).

---

## 6. Shared Spaces Browser UI & Permission Suites (Node.js)

Browser verification for Shared Team Spaces runs via Node's built-in test runner (`node --test`), governed by [`tests/e2e/shared_spaces_ux_contract.md`](../../tests/e2e/shared_spaces_ux_contract.md) and [`tests/e2e/premium-ui.json`](../../tests/e2e/premium-ui.json):

| Check | Command | Requirements |
| --- | --- | --- |
| JS syntax check | `node --check server/memory_viewer_static/spaces.js` | Node.js 20+ |
| Mocked backend UX & layout regression | `NODE_PATH=<puppeteer-dir> CHROME_PATH=<chrome> node --test tests/e2e/shared_spaces_browser.cjs` | Chrome/Chromium + `puppeteer` (optional `SPACE_UI_SCREENSHOT`) |
| Live stack browser flow | `SPACE_QA_CONFIG=/path/qa.json NODE_PATH=<puppeteer-dir> CHROME_PATH=<chrome> node --test tests/e2e/shared_spaces_live_browser.cjs` | Live openGauss + AGFS; `qa.json` with `{url, alice_key, bob_key}` (auto-skips if unset) |
| Multi-user RBAC browser acceptance | `SPACE_QA_CONFIG=/path/qa.json CHROME_PATH=<chrome> node --test tests/e2e/shared_spaces_permissions.cjs` | `playwright-core` + Chrome; `qa.json` with `{url, alice_key, bob_key, carol_key, other_key}` (optional `SPACE_QA_REPORT`) |
| memoryBot dedicated identity & scope UI | `NODE_PATH=<puppeteer-dir> CHROME_PATH=<chrome> node --test tests/e2e/memorybot_identity_browser.cjs` | Chrome/Chromium + `puppeteer`; verifies `MEMBER` / `ADMIN` / `ROOT` identity setup, sources, KBs, chat, and plans |

### Migration viewer browser regression

Install Playwright in an isolated directory and install its Chromium. Run from the repository root. If Playwright is already resolvable by Node.js, omit `NODE_PATH`. To use an existing Chromium executable, set `CHROME_PATH` to its absolute path and skip the browser install.

```bash
browser_deps=$(mktemp -d)
npm install --prefix "$browser_deps" playwright
"$browser_deps/node_modules/.bin/playwright" install chromium
NODE_PATH="$browser_deps/node_modules" node --test tests/e2e/migration_viewer_browser.cjs
```
