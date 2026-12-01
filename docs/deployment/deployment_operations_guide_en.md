# oGMemory Production Operations Guide (Day-2 Operations)

[Deployment Hub](README.md) · English | [中文](deployment_operations_guide.md)

> This guide covers Day-2 operations for running oGMemory in production: **unified CLI & Compose lifecycle, health/observability & AGFS CacheFS monitoring, security hardening, backup/restore, upgrades, and troubleshooting**.
> For runtime topology, backend compatibility, and 5-step RBAC bootstrap, see [Deployment & Operations Hub](README.md). For Docker image builds and container flags, see [Docker Build & Deployment Guide](docker_deployment_guide_en.md).

---

## 1. Unified Operations Interface

### 1.1 Unified `ogmem` CLI

| Command | Purpose | Common Examples |
| --- | --- | --- |
| `ogmem check` | Run environment and dependency diagnostics | `ogmem check` |
| `ogmem status` | Show local managed service status | `ogmem status` |
| `ogmem config show` | Print resolved effective configuration (secrets masked) | `ogmem config show` |
| `ogmem start` / `stop` | Start or stop local services (`local`, `headless`, `index`) | `ogmem start local -d -c ./ogmem.yaml`; `ogmem stop local` |
| `ogmem logs` | Tail service logs (`ogmem`, `agfs`, `openclaw`) | `ogmem logs --service ogmem -f` |
| `ogmem skill` | Inspect published/candidate Agent Skills and sync locally | `ogmem skill list`; `ogmem skill candidates --state held`; `ogmem skill sync --dry-run` |
| `ogmem bot worker` | Run the memoryBot background task & schedule executor | `ogmem bot worker -c /etc/ogmemory/ogmem.yaml` |
| `ogmem bot backup` | Export, verify, and release memoryBot SHA-256 file backup manifests | `ogmem bot backup export\|verify\|release -c ./ogmem.yaml --manifest ./files.json` |
| `ogmem migration` | Start the offline migration GUI/API during maintenance windows | `ogmem migration --config ./ogmem.yaml --workspace /var/lib/ogmem-mig --maintenance-confirmed` |

### 1.2 Standard Production Compose Lifecycle (`deploy/compose/deploy.sh`)

Run from the deployment directory containing `compose.yaml` (see [Production Compose Guide (ZH)](../../deploy/compose/README_zh.md)):

```bash
bash deploy/compose/deploy.sh status   # Inspect container health and ports
bash deploy/compose/deploy.sh logs     # Stream instance logs
bash deploy/compose/deploy.sh stop     # Stop containers (preserves host data)
bash deploy/compose/deploy.sh start    # Start or recreate containers after .env/YAML edits
bash deploy/compose/deploy.sh down     # Remove containers and network (preserves host data)
```

> **Operational Notes**:
> - After modifying `.env` or mounted YAML, run `deploy.sh start` (or `docker compose up -d`) to recreate containers; plain `docker restart` does not reload environment variables.
> - `deploy.sh` coordinates concurrent operations using both a directory lock (`.ogmemory-deploy.lock`) and a Docker project guard container (`ogmemory-deploy-guard-<project>`). After an abrupt power loss, verify no deployment is active before removing a stale guard container by exact container ID.

### 1.3 Multi-Worker Production Launch (SQL Backend)

With `storage.backend: sql`, scale HTTP concurrency across multiple Gunicorn workers (`server.gunicorn_config` triggers `post_worker_init` durable source recovery in each worker):

```bash
export OGMEM_CONFIG=/etc/ogmemory/ogmem.yaml
gunicorn -c python:server.gunicorn_config -w 2 --threads 16 --timeout 900 -b 0.0.0.0:8090 server.app:app
```

> If `storage.backend: agfs` is paired with `skills.sedimentation.enabled: true`, keep a single worker process (`-w 1` / `service.workers: 1`).

---

## 2. Health Checks, Observability & AGFS CacheFS

### 2.1 Health Endpoints

```bash
# Primary HTTP health check (HTTP 200 when healthy; HTTP 503 when degraded or failing)
curl -i http://127.0.0.1:8090/api/v1/health

# Standalone HTTP AGFS health check (when AGFS HTTP is enabled)
curl -fsS http://127.0.0.1:1833/api/v1/health
```

Key fields returned by `/api/v1/health`:
- `status`: `ok` (HTTP `200`) or `degraded`/error (HTTP `503`).
- `storage_backend`, `sql`/`sql_dialect` (verifies `SELECT 1`), or `agfs`/`agfs_transport` (verifies root listing).
- `lexical_provider`, `lexical`, `lexical_backfill`: status becomes `degraded` (HTTP `503`) if historical lexical backfill is queued, running, cooling down, or reporting errors.
- `vector_db`: for Milvus, executes a live timeout-bounded probe and returns `503` on disconnect or revoked privileges.
- `llm`: configured LLM model identifier.
- `skill_sedimentation` (when enabled): background thread liveness and `scheduler_backlog` count.

### 2.2 Operational Telemetry & Session Maintenance Endpoints

| Endpoint | Method | Purpose | Example |
| --- | --- | --- | --- |
| `/api/v1/token_stats` | `GET` / `POST` | Read cumulative LLM & embedding token usage; `POST {"reset": true}` snapshots and zeroes counters | `curl -fsS http://127.0.0.1:8090/api/v1/token_stats` |
| `/api/v1/stats/tool-usage` | `GET` | Read internal oGMemory tool usage aggregates (legacy alias `/stats/tool-usage`) | `curl -fsS http://127.0.0.1:8090/api/v1/stats/tool-usage` |
| `/api/v1/session_working_set` | `GET` / `POST` | Inspect active session working sets ordered by last access time | `curl -fsS http://127.0.0.1:8090/api/v1/session_working_set` |
| `/api/v1/evict_idle_sessions` | `POST` | Evict idle sessions older than `maxIdleSeconds` to reclaim memory | `curl -fsS -X POST -H 'Content-Type: application/json' -d '{"maxIdleSeconds": 3600}' http://127.0.0.1:8090/api/v1/evict_idle_sessions` |

> **Timeout Sizing**: `POST /api/v1/prepare_compaction` currently runs incremental extraction synchronously inside the HTTP worker. Ensure Gunicorn `--timeout` (default `900s`) and reverse-proxy timeouts accommodate large contexts or slow LLMs, and prefer two-phase compaction in OpenClaw.

### 2.3 Memory Viewer & memoryBot UI

Served directly from the `:8090` HTTP server (see [Memory Viewer Guide](../features_en.md#memory-viewer-guide)):
- Memory browser, semantic search, monitoring dashboard, and task retry: `http://<host>:8090/memory-viewer/`
- memoryBot workspace UI: `http://<host>:8090/memory-viewer/#bot` or `http://<host>:8090/bot`

When `:8090` binds only to loopback, access remotely over an SSH tunnel:

```bash
ssh -N -L 18090:127.0.0.1:8090 <user>@<server-ip>
# Open http://127.0.0.1:18090/memory-viewer/ locally
```

### 2.4 AGFS CacheFS Monitoring & Rollback

AGFS CacheFS is opt-in (default off) for single-writer AGFS instances backed by LocalFS, S3FS, or SQLite SQLFS, using Redis (use `rediss://` across hosts) or a trusted C `DynamicProvider`. See [Features & Usage Guide](../features_en.md) and [System Design](../architecture/README.md).

**Monitor live counters**:

```bash
curl -fsS http://127.0.0.1:1833/api/v1/cachefs/stats
```

Per-mount counters reported:
- `Hits` / `Misses` / `Fills` / `Coalesced`: cache hits, origin misses/fills, and coalesced singleflight reads for regular full-file reads and raw directory listings.
- `Bypasses`: automatic bypasses for lock/lease/claim files, staging/working state, range reads, and writable streams (expected behavior).
- `Failures` / `Epochs`: cache backend failures and namespace epoch increments. On Redis outage, CacheFS fails open directly to the storage backend, probes once per second with bounded timeouts, and advances the epoch on recovery (**no Redis `FLUSHDB` required**).

**Clean zero-risk rollback**:
1. Set `cachefs.enabled: false` in the YAML passed to `agfs-server -c`.
2. Restart `agfs-server`. On-disk persistence format is untouched and shared Redis is not flushed.

---

## 3. Security Hardening

### 3.1 RBAC Key Lifecycle & Audit Trail

With `auth.role_control_enabled: true` (bootstrap walkthrough in [Deployment & Operations Hub](README.md#5-multi-tenant-rbac-bootstrap-5-step-walkthrough)):
- **Least privilege**: Reserve `root_api_key` for platform bootstrap and offline migration; distribute per-account admin keys and per-user keys for everyday clients.
- **Administrative endpoints** (authenticate via `X-API-Key`; key responses include `Cache-Control: no-store`):

| Operation | Method & Path | Notes |
| --- | --- | --- |
| Rotate user key | `POST /api/v1/admin/accounts/<account_id>/users/<user_id>/key` | Issues a new key, invalidates the old key, writes an audit entry |
| Reveal member key | `POST /api/v1/admin/accounts/<account_id>/users/<user_id>/key/reveal` | Audited admin recovery of an active member key |
| Change user role | `PATCH /api/v1/admin/accounts/<account_id>/users/<user_id>/role` | Body `{"role": "admin"\|"user"}`; preserves at least one account admin |
| List roles | `GET /api/v1/admin/accounts/<account_id>/roles` | Audit role assignments across an account |
| Query audit logs | `GET /api/v1/admin/accounts/<account_id>/audit-logs` | Inspect account/user/key/agent audit events (single entry via `/audit-logs/<log_id>`) |

- **Secret vault integration**: Use `llm.api_key_command` and `embedding.api_key_command` (absolute path to an allowlisted vault binary such as 1Password `op`) rather than plaintext keys in YAML. Restrict `.env`, `secrets.env`, and YAML files to `chmod 600`.

### 3.2 IP Allowlist & TLS Reverse Proxy

Restrict client source networks via `ogmem.yaml` (or `OG_HTTP_IP_ALLOWLIST`, `OG_HTTP_IP_ALLOWLIST_TRUST_PROXY`, `OG_HTTP_TRUSTED_PROXIES`):

```yaml
service:
  http_ip_allowlist:
    - "127.0.0.1"
    - "10.0.0.0/8"
  http_ip_allowlist_trust_proxy: true
  http_trusted_proxies:
    - "127.0.0.1"
```

Forwarded headers (`X-Forwarded-For` / `X-Real-IP`) are trusted only when `REMOTE_ADDR` matches `http_trusted_proxies`.

Reference Nginx TLS reverse proxy:

```nginx
server {
    listen 443 ssl http2;
    server_name ogmem.example.com;

    ssl_certificate     /etc/nginx/certs/fullchain.pem;
    ssl_certificate_key /etc/nginx/certs/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8090;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 900s;
        proxy_buffering off;   # Required for SSE and memoryBot event streams
    }
}
```

### 3.3 MCP & Host Hardening

- **MCP host & toolset controls**: Explicitly configure `mcp.allowed_hosts` (`OGMEM_MCP_ALLOWED_HOSTS`) and `mcp.allowed_origins`; keep `mcp.default_toolset: read-only`, `mcp.enable_delete_tools: false`, and `mcp.max_sse_connections: 64` unless write/delete tools are explicitly required. SSE transport requires `OG_ROLE_CONTROL_ENABLED=true` plus `OG_ROOT_API_KEY` or `OG_ADMIN_API_KEYS`.
- **Non-root & private backend ports**: Keep containers running as `ogmem` / `node` with explicit `chown` and `chmod 750` on mounted directories. Block external firewall access to AGFS (`:1833`), databases (`:5432`/`:15432`), and Milvus (`:19530`).

---

## 4. Backup & Restore

### 4.1 SQL Database Backup & Restore

**openGauss**:

```bash
# Logical backup (custom archive format)
gs_dump -U gaussdb -h 127.0.0.1 -p 15432 -F c -f "ogmemory_$(date +%F).dump" ogmemory

# Restore into a fresh PG-compatible database
gsql -U gaussdb -h 127.0.0.1 -p 15432 -d postgres \
  -c "CREATE DATABASE ogmemory_restore TEMPLATE template0 ENCODING 'UTF8' DBCOMPATIBILITY 'PG';"
gs_restore -U gaussdb -h 127.0.0.1 -p 15432 -d ogmemory_restore "ogmemory_$(date +%F).dump"
```

**PostgreSQL**:

```bash
pg_dump -Fc -U ogmem -h 127.0.0.1 -p 5432 -d ogmemory -f "ogmemory_$(date +%F).dump"
pg_restore -U ogmem -h 127.0.0.1 -p 5432 -d ogmemory_restore "ogmemory_$(date +%F).dump"
```

### 4.2 Point-in-Time AGFS Snapshot

When storing memory bodies in AGFS, **never back up the database without AGFS** — otherwise memory bodies and vector/control-plane indexes diverge:

1. Stop writers and index workers (for Compose: `bash deploy/compose/deploy.sh stop`).
2. Capture the AGFS data directory (`data/<project>/agfs`), database dump, private `secrets.env`, and `ogmemory.yaml` at the same point in time.
3. Restart the stack once backup completes.

### 4.3 memoryBot SHA-256 Backup Manifests

Use `ogmem bot backup` to anchor SQL state and AGFS/S3 shared files to a verified SHA-256 manifest (see [memoryBot Assistant](../features_en.md#memorybot-assistant)):

```bash
# 1. Quiesce writes and stop ogmem bot worker until in-flight tasks settle
# 2. Export per-tenant manifest (records sizes & SHA-256 digests and sets retention hold)
ogmem bot backup export \
  -c /etc/ogmemory/ogmem.yaml \
  --account-id acct-acme \
  --backup-id bkp-001 \
  --retain-days 90 \
  --manifest /srv/backups/acct-acme-files.json

# 3. Capture the SQL database dump and AGFS shared-volume / S3 snapshot together

# 4. After restoring to target, verify integrity before starting bot worker (expect verified=true)
ogmem bot backup verify \
  -c /etc/ogmemory/restored.yaml \
  --manifest /srv/backups/acct-acme-files.json

# 5. Once retention expires, release the backup hold
ogmem bot backup release \
  -c /etc/ogmemory/ogmem.yaml \
  --manifest /srv/backups/acct-acme-files.json
```

### 4.4 Cross-Machine & Cross-Backend Migration

To migrate between hosts, convert between AGFS and SQL, or re-embed with a new model, follow the offline migration runbook in [Memory Import & Export Guide](memory-migration_en.md).

---

## 5. Upgrades & Vector Index Maintenance

### 5.1 `standalone-no-agfs` vs `standalone-agfs` Upgrade Policy

`docker/Dockerfile.standalone` defaults to `standalone-no-agfs` without bundled AGFS (see [Standalone Upgrade Notes (ZH)](../../deploy/README.standalone-upgrade.md)):

- **Existing SQL deployments**: Upgrade directly using the default `standalone-no-agfs` target.
- **Existing AGFS deployments**:
  1. Stop writes and back up YAML, env files, and the host `/data/agfs` directory.
  2. Build explicitly with **`--target standalone-agfs`** (for `deploy/docker-compose.yml`, set `OGMEM_BUILD_TARGET=standalone-agfs` in `deploy/.env`).
  3. Preserve the `/data/agfs` volume mount and existing `agfs.mount_prefix`.
  4. **Never switch `storage.backend` from `agfs` to `sql` in place as an upgrade**: that does not migrate data and makes old files invisible. Use [Memory Import & Export](memory-migration_en.md) to change storage backends.
  5. After startup, verify `agfs_transport` in `/api/v1/health`, read an existing memory, write a probe memory, restart the container, and confirm both remain readable.

### 5.2 One-Time Legacy Vector Table Maintenance (`scripts/migrate_vector_index.py`)

Vector index constructors no longer run historical backfill `UPDATE` scans at startup. For legacy tables missing explicit `account_id`, `owner_space`, `node_uri`, or `node_id` columns, run the maintenance script during an off-peak maintenance window (table-wide updates can hold locks and generate substantial WAL):

```bash
# 1. Stop writers and back up the vector database
# 2. Supply the DSN via environment variable (never put passwords on the CLI)
export VECTOR_DB_DSN='host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=CHANGE_ME'

# 3. One-time legacy backfill (records completion in ogmem_vector_migrations; idempotent on re-run)
python3 scripts/migrate_vector_index.py \
  --table vector_index \
  --dimension 1536 \
  --dialect opengauss

# 4. Optional: compact duplicate embeddings from metadata JSONB
python3 scripts/migrate_vector_index.py \
  --table vector_index \
  --dimension 1536 \
  --dialect opengauss \
  --trim-duplicate-embeddings
```

> Inside containers, run `/opt/ogmem/scripts/migrate_vector_index.py`.

### 5.3 Changing Embedding Models or Dimensions

**Never change `embedding.model` or `vector_db.dimension` in place** on a populated instance (mixing vector spaces corrupts recall and dimension mismatches fail writes). Stand up a fresh target instance and use [Memory Import & Export](memory-migration_en.md) to re-embed cleanly.

---

## 6. HTTP & Runtime Troubleshooting Matrix

| HTTP Status / Symptom | Root Cause | Diagnosis & Fix |
| --- | --- | --- |
| **HTTP `400`** | Non-object JSON body, validation failure, or embedding dimension mismatch | Check request schema and ensure `vector_db.dimension` matches embedding output |
| **HTTP `401`** | Missing or invalid `X-API-Key` / `Authorization: Bearer` with RBAC enabled | Pass the oGMemory user/admin API key (not the LLM provider key) |
| **HTTP `403`** | Cross-tenant access, client IP blocked by `http_ip_allowlist`, write/delete tools disabled, or non-owner agent access | Verify account/user/agent ownership, inspect audit logs, and review `service.http_ip_allowlist` |
| **HTTP `404`** | Unknown URI/session/skill/artifact or insufficient visibility | Verify `accountId`/`userId`/`agentId` scope and resource path |
| **HTTP `409`** | Concurrent session mutation/compaction (`session_operation_in_progress`, retryable) or stale optimistic revision | Retry with backoff; re-fetch current `revision` before patching |
| **HTTP `413`** | Payload exceeds `mcp.max_request_bytes` or upload limit | Split payload or raise configured request/upload limit |
| **HTTP `429`** | `OperatorService` busy or upstream LLM/embedder rate limit | Reduce `OGMEM_EMBED_MAX_CONCURRENCY` (e.g., to `4`) and apply client retry backoff |
| **HTTP `503`** | 1) `/api/v1/admin/*` called with RBAC disabled; 2) document APIs called with `knowledge_base.mode: local`; 3) Milvus unavailable or lexical backfill `degraded`; 4) identity mutation busy (`retryable: true`) | Enable `auth.role_control_enabled`, configure `knowledge_base.mode: external` (RAGFlow), inspect `/api/v1/health`, and recover failing backends |
| openGauss 7.0.0-RC2 startup error (minimum version RC3) | `retrieval.inverted_index.provider: opengauss_native` enabled on RC2 | Set `provider: none` and `hybrid_enabled: false` on RC2, or upgrade to openGauss 7.0.0-RC3 / 7.0.0 LTS ([Configuration Reference](../OGMEMORY_ENV_en.md#canonical-storage-storage--opengauss-compatibility)) |
| Port `:8091` `Address already in use` | MCP, `server.management_app`, and `ogmem migration` all default to `:8091` | Assign distinct ports per the [Port Plan](README.md#4-port-plan-and-8091-collision-matrix); stop business services before running migration |
| `prepare_compaction` timeout / reverse-proxy `504` | Synchronous extraction over large context exceeds proxy or Gunicorn timeout | Raise proxy `proxy_read_timeout` and `OGMEM_GUNICORN_TIMEOUT` (e.g., `900s`) and increase Gunicorn threads |
| Writes succeed but cross-session recall returns empty | `IndexService` not running, embedder errors, or mismatched tenant/user/agent identity | Inspect `IndexService` logs and `/api/v1/health`; verify identical `accountId`/`userId`/`agentId` across write and read |

---

## Related Guides

- [Deployment & Operations Hub](README.md)
- [Docker Build & Deployment Guide](docker_deployment_guide_en.md)
- [Memory Import & Export Guide](memory-migration_en.md)
- [Configuration Reference](../OGMEMORY_ENV_en.md)
- [Memory Viewer Guide](../features_en.md#memory-viewer-guide)
- [System Design (CacheFS & Offline Migration Architecture)](../architecture/README.md)
- [Standalone Upgrade & Vector Backfill Notes (ZH)](../../deploy/README.standalone-upgrade.md)
