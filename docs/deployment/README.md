# oGMemory Deployment & Operations Hub

[Documentation Hub](../README.md) · English | [中文](README_zh.md)

This hub defines the production runtime architecture, deployment path selection, backend compatibility matrix, port allocation plan, and multi-tenant RBAC bootstrap workflow for oGMemory.

---

## 1. Runtime Topology

```mermaid
flowchart LR
    subgraph Clients["Client & Gateway Layer"]
        OC["OpenClaw Gateway (:18789)"]
        MCPClient["MCP Clients (Claude Code / Codex / ZCode)"]
        Browser["Browser: Memory Viewer (/memory-viewer/) & memoryBot (/bot)"]
        AdminUI["Shared-Space Admin UI (/management)"]
    end

    subgraph Runtime["oGMemory Runtime"]
        HTTP["HTTP Server (:8090) — Gunicorn 1-worker gthread or multi-worker SQL"]
        MCP["MCP Streamable HTTP (:8091/mcp) — cli.main mcp (optional)"]
        Mgmt["Management Gateway (:8091) — server.management_app (optional)"]
        Idx["IndexService + SQLNotifyListener — Outbox projection & LISTEN/NOTIFY"]
        BotW["memoryBot Worker — ogmem bot worker (optional)"]
    end

    subgraph Storage["Storage, Index & External Services"]
        SQL["SQL Store & Control Plane — openGauss (PG compat) / PostgreSQL 16"]
        AGFS["AGFS Store (native or HTTP :1833) + optional CacheFS (Redis / DynamicProvider)"]
        Vec["Vector Index — openGauss Vector / pgvector / Milvus / Chroma"]
        Lex["Lexical Index (optional) — openGauss Native BM25 / SQLite FTS5"]
        LLM["LLM & Embedding APIs + optional External RAGFlow KB"]
    end

    OC --> HTTP
    Browser --> HTTP
    MCPClient --> MCP
    AdminUI --> Mgmt
    Mgmt --> HTTP

    HTTP --> SQL
    HTTP --> AGFS
    HTTP --> Vec
    HTTP --> Lex
    HTTP --> LLM

    MCP --> SQL
    MCP --> AGFS
    MCP --> Vec
    MCP --> Lex

    Idx --> SQL
    Idx --> AGFS
    Idx --> Vec
    Idx --> Lex
    Idx --> LLM

    BotW --> SQL
    BotW --> AGFS
    BotW --> Vec
    BotW --> LLM
```

**Process & concurrency notes**:
- **HTTP API (`:8090`)**: Container entrypoints (`docker/entrypoint-standalone.sh` and `scripts/standalone_runtime.py`) launch Gunicorn with `--workers 1 --worker-class gthread --threads ${OGMEM_THREADS:-${OGMEM_WORKERS:-2}}` and `--config python:server.gunicorn_config` (which initializes durable source recovery via `post_worker_init`). With `storage.backend: sql`, you may scale horizontally or run multiple Gunicorn workers (`-w N --threads M`); when `storage.backend: agfs` is combined with `skills.sedimentation.enabled: true`, keep `service.workers: 1`.
- **Background Indexing (`IndexService` & `SQLNotifyListener`)**: `scripts/run_index_service.py` drains outbox events into vector and lexical projections. On SQL backends, `SQLNotifyListener` wakes workers immediately via database `LISTEN/NOTIFY` with periodic idle sweeps over `outbox_events`; on AGFS backends, `IndexService` polls `.outbox/` every `index.interval` seconds.
- **Default Extraction Mode**: Server deployments default to `memory.extraction.mode: fast` (one LLM call per batch for new cards, updates to read cards, and session summaries). See [Configuration Reference](../OGMEMORY_ENV_en.md) for tuning `llm.max_tokens` or switching to `eager`/`lazy`.

---

## 2. Four Non-Overlapping Deployment Paths

Choose one path based on your target environment:

| Path | Target Audience | Entry Point | Primary Stack |
| --- | --- | --- | --- |
| **1. Local CLI** | Individual developers & bare-metal single-machine setups | [Quickstart](../QUICKSTART.md) (`ogmem onboard --mode local`) | Python 3.11+ venv, local openGauss/PostgreSQL or AGFS + Chroma, `ogmem start local -d` |
| **2. Standard Production Compose** | Production / team ARM64 Linux & Apple Silicon servers | [Compose Guide (ZH)](../../deploy/compose/README_zh.md) (`deploy/compose/deploy.sh`) | Prebuilt openGauss + oGMemory HTTP/MCP + AGFS, per-instance `secrets.env`, directory & Docker project locking |
| **3. Dev Multi-Profile Compose & ARM64 Quickstart** | Contributors, multi-DB testing, M3 benchmarks, or 4-container ARM64 evaluation | [`deploy/docker-compose.yml`](../../deploy/docker-compose.yml) · [ARM64 User Quickstart (ZH)](../../deploy/user-quickstart/README_zh.md) | Composable profiles (see below), or 4-container ARM64 bundle (openGauss + oGMemory + OpenClaw CE + OpenClaw MCP) |
| **4. Custom Docker Images or Bare-Metal OpenClaw** | Custom CI/CD pipelines, x86_64 builds, Milvus, or Docker-free OpenClaw hosts | [Docker Build & Deployment Guide](docker_deployment_guide_en.md) · [OpenClaw Source Quickstart](openclaw_context_engine_quickstart.md) | `Dockerfile.standalone` (`standalone-no-agfs` / `standalone-agfs`, `VECTOR_DB_EXTRA=opengauss\|milvus`), `Dockerfile.openclaw`, or native Linux OpenClaw `2026.6.9` |

### Dev Multi-Profile Compose Reference (`deploy/docker-compose.yml`)

`deploy/docker-compose.yml` always starts `ogmem` (built from `docker/Dockerfile.standalone`, default target `standalone-no-agfs`) and enables optional services via Compose profiles:

| Profile | Services Added | Typical Use Case |
| --- | --- | --- |
| *(none)* | `ogmem` only | Connect to external/managed openGauss, PostgreSQL, or Milvus |
| `with-db` | `opengauss` + `postgres` (`pgvector/pgvector:pg16`) | Full local dual-DB stack (vector DB + SQL storage DB) |
| `with-og` | `opengauss` | Local openGauss vector DB with external SQL storage |
| `with-pg` | `postgres` (`pgvector/pgvector:pg16`) | Local PostgreSQL storage (also usable as single-DB vector store via pgvector) |
| `with-m3` | Alias for `with-pg` | M3 SQL Graph Store integration tests (`up -d postgres`) |
| `with-openclaw` | `openclaw` (`:18789`) | OpenClaw Gateway wired to host-networked `ogmem` |
| `with-cv` | `cv` (`:8081`) | Standalone CPU face-detection sidecar (InsightFace) |
| `with-m3runner` | `m3runner` + `cv` | M3 benchmark pipeline runner (`sleep infinity` + pre-wired DSNs/caches) |

> When running both `opengauss` and `postgres` profiles on the same host, set distinct host ports via `VECTOR_DB_HOST_PORT` and `STORAGE_DB_HOST_PORT` in `deploy/.env` (both default to `5432`).

---

## 3. Storage × Vector × Lexical Compatibility Matrix

### 3.1 Core Backend Combinations

| Canonical Storage (`storage.backend`) | Vector Backend (`vector_db.type`) | Lexical / Inverted Index (`retrieval.inverted_index.provider`) | Notes |
| --- | --- | --- | --- |
| `sql` (openGauss PG-compat or PostgreSQL 16) | `opengauss` (openGauss Vector or PG+pgvector) | `none`, `sqlite_fts` (shared file `options.path`), or `opengauss_native` (RC3/LTS only) | Recommended for production, multi-worker scaling, Team Shared Spaces, and memoryBot. |
| `sql` | `milvus` (external Milvus 2.6, install `.[milvus]`) | `none` or `sqlite_fts` (or `opengauss_native` with openGauss RC3/LTS DSN) | Requires `--build-arg VECTOR_DB_EXTRA=milvus` in Docker. See [Milvus Integration](../integrations/backends/milvus_en.md). |
| `sql` | `chroma` (local/headless only) | `none` or `sqlite_fts` | Supported for single-node local/headless setups; Docker onboarding restricts to `opengauss` or `milvus`. |
| `agfs` (native `libagfsbinding.so` or HTTP `:1833`) | `opengauss`, `milvus`, `chroma`, or `memory` | `none`, `sqlite_fts`, or `opengauss_native` (RC3/LTS only) | Requires `--target standalone-agfs` when using bundled AGFS in `Dockerfile.standalone`. |
| `agfs` (`retrieval.mode: vector_free`) | *(omitted — no embedding/vector DB)* | `sqlite_fts` (default, process-local FTS5), `opengauss_native` (RC3/LTS), or `none` (AGFS scan) | Skips embedding & vector DB. Must disable `shared_spaces`, `code_retrieval`, `scene`, and `skills.sedimentation`. |

### 3.2 openGauss Version Compatibility (`7.0.0-RC2` / `7.0.0-RC3` / `7.0.0 LTS`)

All openGauss databases used by oGMemory must be created with `ENCODING 'UTF8'` and `DBCOMPATIBILITY 'PG'`, and configured with `storage.dialect: opengauss`:

```sql
CREATE DATABASE ogmemory TEMPLATE template0 ENCODING 'UTF8' DBCOMPATIBILITY 'PG';
```

| openGauss Version | Fresh Deployment & Team Shared Spaces | Native BM25 (`opengauss_native`) |
| --- | --- | --- |
| **7.0.0-RC2** | Supported for pure SQL (`storage.backend: sql`) and SQL control plane + AGFS bodies (`storage.backend: agfs` + `storage.connection_string`). | **Disabled / rejected at initialization** with a minimum-version error (index rebuild commit carries instance crash risk on RC2). Set `retrieval.inverted_index.provider: none` and `retrieval.hybrid_enabled: false`. |
| **7.0.0-RC3 / 7.0.0 LTS** | Supported for both pure SQL and SQL + AGFS storage modes. | **Fully supported** (writes, updates, scope rebuilds, post-rebuild search, and concurrent writes). |

For complete RC2/RC3 YAML snippets and the official empty-database pytest verification commands, see [Configuration Reference — openGauss Compatibility](../OGMEMORY_ENV_en.md#canonical-storage-storage--opengauss-compatibility).

### 3.3 Feature Backend Requirements

| Feature | Storage & Database Requirements | Additional Runtime Requirements |
| --- | --- | --- |
| **memoryBot** (`bot.enabled: true`) | Supports **both** `storage.backend: sql` (bodies, vectors, and Bot tables in one openGauss DB) **and** `storage.backend: agfs` + any configured `vector_db` (openGauss / Milvus / Chroma). Bot sessions, plans, tasks, and state always use SQL tables via `storage.connection_string`; uploaded files and generated artifacts always use **AGFS HTTP** (`bot.files.base_url` + `bot.files.mount_prefix`, even when core storage uses native AGFS). | `auth.role_control_enabled: true`, `uv sync --extra bot`, background `ogmem bot worker`. See [memoryBot Assistant](../features_en.md#memorybot-assistant). |
| **Team Shared Spaces** (`shared_spaces.enabled: true`) | Requires SQL (`storage.connection_string` on PostgreSQL or openGauss `DBCOMPATIBILITY 'PG'`). Bodies may live in SQL (`storage.backend: sql`) or AGFS (`storage.backend: agfs`). Mutually exclusive with `retrieval.mode: vector_free`. | `auth.role_control_enabled: true`, `server.management_app` (or `/management` mount); multi-replica deployments must share `OGMEM_SPACE_CURSOR_SECRET`. See [Team Shared Spaces](../features_en.md#team-shared-spaces). |
| **Knowledge Base / Document Resources** (`knowledge_base.mode`) | Requires `knowledge_base.mode: external` (currently `provider: ragflow`) plus SQL (`storage.connection_string`) for the catalog/control plane. **The default `knowledge_base.mode: local` is unavailable and returns HTTP `503`**. | `auth.role_control_enabled: true` and `OGMEM_KNOWLEDGE_BASE_EXTERNAL_API_KEY`. |
| **Agent Skill Sedimentation** (`skills.sedimentation.enabled: true`) | Supports SQL (single or multi-instance) or AGFS (**single oGMemory worker process only**, `service.workers: 1`). Mutually exclusive with `vector_free`. | Trace hooks must capture content (`OGMEM_TRACE_CAPTURE_CONTENT=1`). |
| **AGFS CacheFS** (`cachefs.enabled: true`) | Configured in `agfs-server -c` YAML (opt-in, default off). Single-writer AGFS instance over LocalFS, S3FS, or SQLite SQLFS. | Redis (`redis://` / `rediss://`) or trusted C `DynamicProvider`. See [Features & Usage Guide](../features_en.md) and [System Design](../architecture/README.md). |

---

## 4. Port Plan and `:8091` Collision Matrix

| Default Port | Protocol | Service / Component | Exposure Policy | Notes |
| --- | --- | --- | --- | --- |
| **`8090`** | HTTP | `server.app:app` — REST API (`/api/v1/*`), Memory Viewer (`/memory-viewer/`), memoryBot UI (`/bot`, `/memory-viewer/#bot`) & Bot API (`/api/v1/bot/*`) | Loopback or TLS reverse proxy | Compose default host port is `18090`. |
| **`8091`** | HTTP | **Streamable HTTP MCP** (`ogmem mcp --transport streamable-http`, path `/mcp`) | Loopback or authenticated proxy | **Shares default `:8091` — see collision table below.** Compose default host port is `18091`. |
| **`8091`** | HTTP | **Shared-Space Management Gateway** (`python -m server.management_app`, mounts `/management` + public app) | Private admin network / SSH tunnel | **Shares default `:8091` — see collision table below.** |
| **`8091`** | HTTP | **Offline Migration Service** (`ogmem migration`, `/memory-viewer/migration`, `/api/migration/*`) | `127.0.0.1` only (SSH tunnel) | **Shares default `:8091` — see collision table below.** |
| **`1833`** | HTTP | Bundled or standalone `agfs-server` | **Private / loopback only** | Never expose to untrusted networks. |
| **`5432`** | TCP | openGauss (`GS_PORT`) / PostgreSQL | **Private network only** | Use distinct host ports (`VECTOR_DB_HOST_PORT` vs `STORAGE_DB_HOST_PORT`, e.g., `15432` and `5432`) if co-located. |
| **`19530`** | gRPC/HTTP | External Milvus 2.6 | Private network | Set `MILVUS_URI` and `MILVUS_TOKEN`. |
| **`18789`** | HTTP/WS | OpenClaw Gateway (`GATEWAY_PORT`) | Loopback or authenticated LAN | Disable Bonjour (`OPENCLAW_DISABLE_BONJOUR=1`) under host networking. |
| **`8081`** | HTTP | Optional M3 `cv` sidecar | Private / loopback | Enabled only under `with-cv` / `with-m3runner`. |

### Avoiding `:8091` Collisions

Three components default to port `8091`. Never bind two of them to `8091` in the same host or network namespace:

| Co-Deployed Components | Recommended Port Assignment |
| --- | --- |
| HTTP API + MCP | HTTP on `8090`, MCP on `8091` (or host-published `18090` / `18091`). |
| HTTP API + MCP + Shared-Space Management (`server.management_app`) | Run MCP on `OGMEM_MCP_PORT=18091` (or `8092`), and run `server.management_app` behind Gunicorn on `127.0.0.1:8091` (or `8093`). |
| Offline Migration (`ogmem migration`) | **Always stop all business HTTP, MCP, and management processes first** during the maintenance window; if running on a shared host, pass `--port 8099`. |

---

## 5. Multi-Tenant RBAC Bootstrap (5-Step Walkthrough)

Enable role-based access control (`auth.role_control_enabled: true`) in every multi-user or network-accessible deployment. All `/api/v1/admin/*` endpoints return HTTP `503` when role control is disabled and emit `Cache-Control: no-store` on key creation/rotation/reveal responses.

### Step 1: Configure `ROOT` Credentials & Verify Health

Add to `ogmem.yaml` (or supply via `OG_ROLE_CONTROL_ENABLED=true` and `OG_ROOT_API_KEY`):

```yaml
auth:
  role_control_enabled: true
  root_api_key: "${OG_ROOT_API_KEY}"
```

Start oGMemory and confirm health:

```bash
export OGMEM_URL="http://127.0.0.1:8090"
export OG_ROOT_API_KEY="<strong-random-root-key>"

curl -fsS "${OGMEM_URL}/api/v1/health"
```

### Step 2: Create a Tenant Account (`ROOT` → `ADMIN`)

```bash
curl -fsS -X POST "${OGMEM_URL}/api/v1/admin/accounts" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${OG_ROOT_API_KEY}" \
  -d '{
    "account_id": "acct-acme",
    "admin_user_id": "u-admin"
  }'
```

Expected HTTP `201` response includes `"user_key"` for `u-admin` (`role: "ADMIN"`). Save it securely:

```bash
export ACME_ADMIN_KEY="<returned-admin-user-key>"
```

### Step 3: Register a Regular User (`ADMIN` → `USER`)

```bash
curl -fsS -X POST "${OGMEM_URL}/api/v1/admin/accounts/acct-acme/users" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${ACME_ADMIN_KEY}" \
  -d '{
    "user_id": "u-alice",
    "role": "user"
  }'
```

Save the returned `"user_key"` for `u-alice`:

```bash
export ALICE_USER_KEY="<returned-alice-user-key>"
```

### Step 4: Register an Agent Owned by the User

```bash
curl -fsS -X POST "${OGMEM_URL}/api/v1/admin/accounts/acct-acme/agents" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${ACME_ADMIN_KEY}" \
  -d '{
    "agent_id": "agent-dev",
    "owner_user_id": "u-alice"
  }'
```

### Step 5: Verify an Authenticated Memory Request (`compose`)

```bash
curl -fsS -X POST "${OGMEM_URL}/api/v1/compose" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${ALICE_USER_KEY}" \
  -H "X-Account-ID: acct-acme" \
  -H "X-User-ID: u-alice" \
  -H "X-Agent-ID: agent-dev" \
  -d '{
    "accountId": "acct-acme",
    "userId": "u-alice",
    "agentId": "agent-dev",
    "sessionId": "rbac-smoke-01",
    "prompt": "Hello",
    "messages": [{"role": "user", "content": "Hello"}]
  }'
```

Receiving HTTP `200` confirms end-to-end authentication and tenant/user/agent scoping. Remember to clear exported keys from your shell history when done (`unset OG_ROOT_API_KEY ACME_ADMIN_KEY ALICE_USER_KEY`).

---

## 6. Deployment & Operations Documentation Map

- **Image Building & Containers**: [Docker Build & Deployment Guide](docker_deployment_guide_en.md)
- **Day-2 Operations, Security, Backups & Upgrades**: [Production Operations Guide](deployment_operations_guide_en.md)
- **Bare-Metal OpenClaw (No Docker)**: [OpenClaw Context Engine Quickstart](openclaw_context_engine_quickstart.md)
- **Offline Cross-Machine / Cross-Backend Migration**: [Memory Import & Export Guide](memory-migration_en.md)
- **Turnkey Compose & ARM64 Bundles**: [Production Compose Guide (ZH)](../../deploy/compose/README_zh.md) · [ARM64 User Quickstart (ZH)](../../deploy/user-quickstart/README_zh.md) · [Standalone Upgrade Notes (ZH)](../../deploy/README.standalone-upgrade.md)
- **Configuration & Integrations**: [Configuration Reference](../OGMEMORY_ENV_en.md) · [Milvus Integration](../integrations/backends/milvus_en.md) · [Client Integrations](../integrations/README.md)
