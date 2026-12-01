# Quickstart Guide

English | [中文](QUICKSTART_zh.md)

Get oGMemory running locally in minutes, verify cross-session memory recall over HTTP, browse records in Memory Viewer, and explore the unified `ogmem` CLI. For full configuration options and environment variables, see the [Configuration Reference](OGMEMORY_ENV_en.md).

---

## 1. Prerequisites

- **Python 3.11+**
- **Database**:
  - **openGauss** (recommended default) with a PG-compatible UTF-8 database (`CREATE DATABASE ogmemory TEMPLATE template0 ENCODING 'UTF8' DBCOMPATIBILITY 'PG';`). openGauss **7.0.0-RC3 / 7.0.0 LTS** additionally enables native BM25 hybrid retrieval; see the [openGauss version matrix](OGMEMORY_ENV_en.md#opengauss-700-version-matrix--empty-db-acceptance).
  - Or **PostgreSQL 15+** with the `pgvector` extension (`CREATE EXTENSION IF NOT EXISTS vector;`).
- **Model Endpoints**: An OpenAI-compatible LLM endpoint and an Embedding endpoint (with `vector_db.dimension` matching your embedding model's output dimension).
- **Optional**: Docker (for containerized deployment) or a standalone AGFS server (if using `storage.backend: agfs`).

---

## 2. Install & Diagnose

```bash
git clone https://gitcode.com/opengauss/oGMemory.git
cd oGMemory
python3 -m venv .venv && source .venv/bin/activate

# Install core runtime, openGauss support, and dev tools
python -m pip install -e ".[dev,opengauss]"

# Verify Python, dependencies, ports, and local environment
ogmem check
```

> Install additional extras as needed: `.[chroma]` (local ChromaDB), `.[milvus]` (external Milvus 2.6), `.[bot]` (memoryBot timezones), `.[deterministic]` (spaCy extraction), or `.[deepagents]` (LangChain Deep Agents). See [Optional Python Extras](OGMEMORY_ENV_en.md#optional-python-extras-pyprojecttoml).

---

## 3. Configure & Start Locally

Run the interactive onboarding wizard. Local onboarding defaults to openGauss for SQL canonical storage and vector search, writes `config/ogmem.yaml`, and automatically configures `opengauss_native` BM25 hybrid retrieval if your openGauss instance supports it and the database role can create schema objects:

```bash
ogmem onboard --mode local
```

If you declined immediate startup during onboarding, manage the local service with:

```bash
# Start in the background (uses config/ogmem.yaml by default)
ogmem start local -d

# Check service health, PID, and endpoints
ogmem status

# Follow service logs
ogmem logs --service ogmem -f
```

Stop the managed service when finished:

```bash
ogmem stop local
```

> **Notes:**
> - Runtime data and logs default to `.ogmem_data/`.
> - In default SQL mode, `ogmem start local` runs ContextEngine without launching AGFS or a separate IndexService. If you need standalone AGFS, follow [`agfs/README.md`](../agfs/README.md); to run a dedicated index worker, run `ogmem start index -d`.
> - For **PostgreSQL + pgvector**, pass `--storage-backend sql --sql-dialect postgresql --vector-db opengauss --db-connection "$DB_CONNECTION" --vector-db-connection "$DB_CONNECTION"` to `ogmem onboard --mode local`.
> - For **minimal local SQL smoke testing** without external LLM/vector setup, see [Minimal Local Direct-SQL Launch](OGMEMORY_ENV_en.md#minimal-local-direct-sql-launch).

---

## 4. End-to-End Verification

With the local server running on `http://127.0.0.1:8090` (if `auth.role_control_enabled: true`, add `-H "X-API-Key: $OG_AUTH_API_KEY"` and identity headers as described in [HTTP REST Integration](integrations/apis/http-rest_en.md)):

### Step 1: Verify Service Health

```bash
curl -fsS http://127.0.0.1:8090/api/v1/health
```

### Step 2: Write & Extract a Memory (`POST /api/v1/after_turn`)

Pass `forceExtract: true` and `wait: true` so this short turn bypasses `after_turn_threshold` and waits for extraction and indexing to finish:

```bash
curl -fsS http://127.0.0.1:8090/api/v1/after_turn \
  -H "Content-Type: application/json" \
  -d '{
    "userId": "user-1",
    "sessionId": "quickstart-write",
    "forceExtract": true,
    "wait": true,
    "messages": [
      {"role": "user", "content": "I am Alice, a backend engineer based in London working on openGauss."},
      {"role": "assistant", "content": "Nice to meet you, Alice! I will keep that in mind."}
    ]
  }'
```

### Step 3: Recall Across a New Session (`POST /api/v1/compose`)

Query from a brand-new `sessionId` to verify persistent cross-session recall:

```bash
curl -fsS http://127.0.0.1:8090/api/v1/compose \
  -H "Content-Type: application/json" \
  -d '{
    "userId": "user-1",
    "sessionId": "quickstart-read",
    "prompt": "What does Alice do and where is she based?",
    "messages": [
      {"role": "user", "content": "What does Alice do and where is she based?"}
    ]
  }'
```

Confirm that the assembled response context includes Alice's profile/fact memory extracted in `quickstart-write`.

### Step 4: Inspect in Memory Viewer

Open the built-in static SPA in your browser on the same host and port:

```text
http://127.0.0.1:8090/memory-viewer/
```

Browse `ctx://<account>/users/user-1/memories/` to inspect L0 abstracts, L1 overviews, L2 content, metadata, background task queues, and model usage. See [Interactive Workspaces: Memory Viewer & memoryBot](features_en.md#interactive-workspaces-memory-viewer--memorybot) for SSH tunneling and multi-tenant login details.

---

## 5. Complete `ogmem` CLI Reference (12 Subcommands)

Run `ogmem <command> --help` for full flags on any subcommand:

| Subcommand | Description | Common Usage |
| --- | --- | --- |
| `onboard` | Interactive or non-interactive setup wizard (`local`, `docker`, `plugin`, `headless`) | `ogmem onboard --mode local`<br/>`ogmem onboard --mode plugin --agent openclaw` |
| `start` | Start managed services (`local`, `headless`, `index`) | `ogmem start local -d --config config/ogmem.yaml` |
| `stop` | Stop managed services (`local`, `headless`) | `ogmem stop local` |
| `status` | Display running process status, ports, and health | `ogmem status` |
| `check` | Diagnose Python, optional extras, DB, and environment readiness | `ogmem check` |
| `logs` | Tail service logs (`agfs`, `ogmem`, `openclaw`) | `ogmem logs --service ogmem -f` |
| `config` | Generate starter YAML or print resolved config with secrets masked | `ogmem config init`<br/>`ogmem config show` |
| `mcp` | Launch the MCP server (`stdio`, `sse`, or `streamable-http`) | `ogmem mcp --transport streamable-http --port 8091` |
| `skill` | Inspect published/candidate Agent Skills and sync to local skill directories | `ogmem skill list`<br/>`ogmem skill sync --target-dir ~/.agents/skills` |
| `bot` | Operate memoryBot (sessions, chat, tasks, files, templates, schedules, memory actions, deliveries, backup, worker) | `ogmem bot worker -c config/ogmem.yaml`<br/>`ogmem bot session list` |
| `migration` | Launch the maintenance-window-only offline migration GUI/API | `ogmem migration --config config/ogmem.yaml --workspace ./mig-work --maintenance-confirmed` |
| `eval` | Run LoCoMo evaluation stages (`ingest`, `qa`, `judge`, `stat`) | `ogmem eval qa input.json -o results.csv` |

---

## 6. Alternative Deployments

| Scenario | Guide |
| --- | --- |
| **Deployment & Operations Hub** | [Deployment Hub](deployment/README.md) · [Deployment Entry](deployment.md) |
| **Docker Compose** (openGauss + oGMemory HTTP/MCP + AGFS) | [Compose Deployment Guide (ZH)](../deploy/compose/README_zh.md) · [Config Directory](../config/README.md) |
| **ARM64 One-Click Quickstart** | [User Quickstart Guide (ZH)](../deploy/user-quickstart/README_zh.md) |
| **Docker Image Build & Container Reference** | [Docker Deployment Guide](deployment/docker_deployment_guide_en.md) |
| **OpenClaw Source Deployment** | [OpenClaw Context Engine Quickstart](deployment/openclaw_context_engine_quickstart.md) |

---

## 7. Next Steps

- **Run unit tests**: `python -m pytest tests/unit -q`
- **Connect your Agent or app**: See [Integrations Overview](integrations/README.md) (HTTP REST, Python SDK, MCP, LangChain Deep Agents middleware, and 8 native Agent host plugins: OpenClaw, Claude Code, Codex, ZCode, OpenCode, DeepSeek Harness, Hermes, QwenPaw)
- **Explore all capabilities**: [Features & Usage Guide](features_en.md) (Memory Viewer, memoryBot, Team Shared Spaces, Scene Memory, Skills, Code Search, Knowledge Bases, and Multimodal Memory)
- **Understand the architecture**: [System Architecture & Design](architecture/README.md)
- **Benchmark & evaluate**: [E2E Testing & Evaluation](testing/README.md) · [Scripts & Test Guide](../scripts/README.md)
