# oGMemory Docker Build & Deployment Guide

[Deployment Hub](README.md) · English | [中文](docker_deployment_guide.md)

> This guide covers **Dockerfile architecture, build targets/arguments, container launch commands, and least-privilege volume permissions**.
> For turnkey production Compose, see [Production Compose Guide (ZH)](../../deploy/compose/README_zh.md). For runtime topology and backend compatibility, see [Deployment & Operations Hub](README.md). For Day-2 monitoring, hardening, backups, and upgrades, see [Production Operations Guide](deployment_operations_guide_en.md).

---

## 1. Prerequisites

| Requirement | Specification |
| --- | --- |
| Docker | 20.10+ (enable BuildKit via `DOCKER_BUILDKIT=1` so the default target skips unused Go/AGFS stages) |
| Docker Compose | Plugin v2.20+ (if using Compose) |
| Architecture | `Dockerfile.standalone` and `Dockerfile.compose` can be built on Linux `arm64` or `amd64`; official prebuilt openGauss and Compose images target ARM64 |
| Build Context | **Must be the repository root** containing **both `agfs/` and `cache_runtime/`** (`agfs/go.mod` uses `replace ../cache_runtime` for the shared cache runtime) |
| Databases | External or Compose-managed [openGauss](../OGMEMORY_ENV_en.md#opengauss-700-version-matrix--empty-db-acceptance), PostgreSQL 16 (with `pgvector`), or external Milvus 2.6 |

### Docker quick start

On an ARM64 Linux host with the `ogmem` CLI installed, run the command below from the repository root. It calls the [quickstart script](../../deploy/user-quickstart/deploy.sh) and requires Docker, Bash, `ss`, and standard GNU utilities. In an interactive terminal, follow the prompts to start the containers.

Set the environment variables below with the API key, base URL, and model name for each service. Set `EMBEDDING_DIMENSION` to the embedding model’s actual output dimension. If host port `18090` is in use, change `--port`.

```bash
ogmem onboard --non-interactive --mode docker --provider openai --api-key "$LLM_API_KEY" \
  --base-url "$LLM_BASE_URL" --model "$LLM_MODEL" \
  --embedding-provider openai --embedding-api-key "$EMBEDDING_API_KEY" \
  --embedding-base-url "$EMBEDDING_BASE_URL" \
  --embedding-model "$EMBEDDING_MODEL" --embedding-dimension "$EMBEDDING_DIMENSION" --port 18090
```

---

## 2. Dockerfile Matrix

| Dockerfile | Default Target / Base Image | Bundled Components & Entrypoint | Best Fit |
| --- | --- | --- | --- |
| `docker/Dockerfile.standalone` | Default target **`standalone-no-agfs`** (`python:3.11-slim-bookworm`, unprivileged `USER ogmem`) | Python runtime, `IndexService`, optional MCP (`:8091/mcp`), Gunicorn (`:8090`), `docker/entrypoint-standalone.sh`; **no Go build or bundled AGFS by default** | **Recommended**: SQL storage (`storage.backend: sql`) or external AGFS; add `--build-arg VECTOR_DB_EXTRA=milvus` for external Milvus |
| `docker/Dockerfile.standalone` (`--target standalone-agfs`) | `golang:1.25-bookworm` + `runtime` | Compiles `agfs-server` and `libagfsbinding.so` (copies both `agfs/` and `cache_runtime/`), sets `AGFS_DEFAULT_TRANSPORT=native`, includes `/opt/agfs/config.yaml` and `/data/agfs` | Legacy AGFS upgrades or single-container deployments requiring bundled AGFS (native binding or local `:1833` HTTP) |
| `docker/Dockerfile.compose` | `golang:1.25-bookworm` + `python:3.11-slim-bookworm` | Always compiles AGFS (with `cache_runtime/`) and installs `chromadb==1.5.7`; uses `docker/entrypoint-compose.sh` → `scripts/standalone_runtime.py` (requires `storage.backend: agfs`); parameterized mirrors (`GOPROXY`, `DEBIAN_MIRROR`, `PIP_INDEX_URL`) | Building prepackaged AGFS release images for `deploy/compose/` |
| `docker/Dockerfile.openclaw` | `alpine/openclaw:2026.6.9` (runs as `node`) | Bundles `plugins/openclaw/` (`og-memory-context-engine`) and `config/openclaw/ogmem.template.json`; `docker/entrypoint-openclaw.sh` disables Bonjour (`OPENCLAW_DISABLE_BONJOUR=1`), renders/validates `openclaw.json` (`0600`) | OpenClaw Gateway connected to a remote oGMemory server |
| `docker/Dockerfile.cv` / `Dockerfile.m3-runner` | Opt-in build | CPU face-detection sidecar / M3 benchmark pipeline runner | Used exclusively with `deploy/docker-compose.yml` `with-cv` / `with-m3runner` profiles |

---

## 3. Building Images

Run all `docker build` commands from the **repository root**. Enable BuildKit (`DOCKER_BUILDKIT=1`) so the default `standalone-no-agfs` target skips the Go/AGFS builder stages completely.

### 3.1 Build oGMemory Standalone (Default SQL-Only, No AGFS)

```bash
cd /path/to/oGMemory

# Default target is standalone-no-agfs; default VECTOR_DB_EXTRA is opengauss
DOCKER_BUILDKIT=1 docker build \
  -f docker/Dockerfile.standalone \
  -t ogmemory:standalone-no-agfs .
```

### 3.2 Build Standalone with Bundled AGFS (`standalone-agfs`)

The repository-root context supplies both `agfs/` and `cache_runtime/`:

```bash
DOCKER_BUILDKIT=1 docker build \
  --target standalone-agfs \
  -f docker/Dockerfile.standalone \
  -t ogmemory:standalone-agfs .
```

> Pass `--build-arg GOPROXY=https://goproxy.cn,direct` when building in regions requiring a Go module mirror.

### 3.3 Build Shared Image with Milvus SDK (`VECTOR_DB_EXTRA=milvus`)

No separate Milvus Dockerfile is needed. Pass `VECTOR_DB_EXTRA=milvus` to bundle `pymilvus>=2.6.17,<2.7` into either target:

```bash
# SQL storage + external Milvus
DOCKER_BUILDKIT=1 docker build \
  --build-arg VECTOR_DB_EXTRA=milvus \
  -f docker/Dockerfile.standalone \
  -t ogmemory:milvus .

# Bundled AGFS + external Milvus
DOCKER_BUILDKIT=1 docker build \
  --target standalone-agfs \
  --build-arg VECTOR_DB_EXTRA=milvus \
  -f docker/Dockerfile.standalone \
  -t ogmemory:agfs-milvus .
```

See [Milvus Vector Index](../integrations/backends/milvus_en.md) for Milvus connection settings, preflight checks, and `no_grpc_proxy`.

### 3.4 Build Compose Release Image & OpenClaw Gateway Image

```bash
# Compose AGFS release image (customizable mirrors)
DOCKER_BUILDKIT=1 docker build \
  -f docker/Dockerfile.compose \
  --build-arg GOPROXY=https://goproxy.cn,direct \
  --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ \
  -t ogmemory:compose-local .

# OpenClaw + bundled oGMemory Context Engine plugin (alpine/openclaw:2026.6.9)
DOCKER_BUILDKIT=1 docker build \
  -f docker/Dockerfile.openclaw \
  -t openclaw-ogmemory:local .
```

---

## 4. Container Process Architecture

`docker/entrypoint-standalone.sh` runs as PID 1 and orchestrates startup and graceful shutdown (`SIGTERM` / `SIGINT`):

1. **Resolve configuration**: Parses YAML before interpolating `${ENV_VAR}` values and writes `/tmp/ogmem.resolved.yaml` with `0600` permissions. Overrides `vector_db.connection_string` when `VECTOR_DB_*` (or legacy `OPENGAUSS_*`) env vars are set, and overrides `storage.connection_string` when `storage.backend: sql` and `STORAGE_DB_HOST` is set.
2. **Optional bundled AGFS** (`standalone-agfs` with `OGMEM_START_BUNDLED_AGFS=true`, i.e., local HTTP `127.0.0.1:1833`): Launches `/opt/agfs/agfs-server` and waits for readiness on `:1833`. Requesting local AGFS on a `standalone-no-agfs` image fails fast with an explanatory error.
3. **Background `IndexService`**: Runs `python3 /opt/ogmem/scripts/run_index_service.py`.
4. **Background MCP Server** (when `OGMEM_MCP_ENABLED=true`): Runs `python3 -m cli.main mcp --transport streamable-http --host 0.0.0.0 --port 8091 --path /mcp`.
5. **Foreground HTTP API**: Launches Gunicorn with `--config python:server.gunicorn_config --workers 1 --worker-class gthread --threads ${OGMEM_THREADS:-${OGMEM_WORKERS:-2}} --timeout ${OGMEM_GUNICORN_TIMEOUT:-900}` serving `server.app:app`.
6. **Ordered shutdown**: Drains HTTP API, MCP, and `IndexService` first, then stops bundled AGFS last so in-flight writes can finish.

---

## 5. Running Containers

### 5.1 Least-Privilege Host Directory Setup

Both `Dockerfile.standalone` and `Dockerfile.compose` run as non-root `ogmem` (UID/GID `1000:1000`), and `Dockerfile.openclaw` runs as `node` (UID/GID `1000:1000`). **Assign explicit ownership rather than using world-writable permissions**:

```bash
# Confirm container runtime UID/GID (typically 1000:1000)
docker run --rm --entrypoint id ogmemory:standalone-no-agfs

# Prepare config and data directories
mkdir -p /srv/ogmemory/config /srv/ogmemory/agfs-data /srv/ogmemory/openclaw-home
cp config/ogmem.reference.yaml /srv/ogmemory/config/ogmemory.yaml

# Restrict config secrets to owner read/write and assign ownership to container UID
chmod 600 /srv/ogmemory/config/ogmemory.yaml
sudo chown -R 1000:1000 /srv/ogmemory/config /srv/ogmemory/agfs-data /srv/ogmemory/openclaw-home
chmod 750 /srv/ogmemory/agfs-data /srv/ogmemory/openclaw-home
```

### 5.2 Scenario A: SQL Storage + openGauss Vector DB (Recommended, `standalone-no-agfs`)

Ensure `ogmemory.yaml` specifies `storage.backend: sql`, `storage.dialect: opengauss`, and `vector_db.type: opengauss` (see the [openGauss version matrix](../OGMEMORY_ENV_en.md#opengauss-700-version-matrix--empty-db-acceptance)), and pass credentials via environment variables:

```bash
docker run -d \
  --name ogmem \
  --restart unless-stopped \
  --network host \
  -v /srv/ogmemory/config/ogmemory.yaml:/etc/ogmem/config.yaml:ro \
  -e OGMEM_API_KEY="${LLM_API_KEY}" \
  -e STORAGE_DB_HOST="127.0.0.1" \
  -e STORAGE_DB_HOST_PORT="15432" \
  -e STORAGE_DB_NAME="ogmemory" \
  -e STORAGE_DB_USER="gaussdb" \
  -e STORAGE_DB_PASSWORD="${STORAGE_DB_PASSWORD}" \
  -e VECTOR_DB_HOST="127.0.0.1" \
  -e VECTOR_DB_HOST_PORT="15432" \
  -e VECTOR_DB_NAME="ogmemory" \
  -e VECTOR_DB_USER="gaussdb" \
  -e VECTOR_DB_PASSWORD="${VECTOR_DB_PASSWORD}" \
  -e OGMEM_HTTP_PORT="8090" \
  -e OGMEM_MCP_PORT="8091" \
  ogmemory:standalone-no-agfs
```

Verify health:

```bash
curl -fsS http://127.0.0.1:8090/api/v1/health
```

### 5.3 Scenario B: Bundled AGFS + openGauss (`standalone-agfs`)

Mount persistent `/data/agfs` and keep your existing `agfs.mount_prefix` (default `/local/plugin`):

```bash
docker run -d \
  --name ogmem \
  --restart unless-stopped \
  --network host \
  -v /srv/ogmemory/config/ogmemory.yaml:/etc/ogmem/config.yaml:ro \
  -v /srv/ogmemory/agfs-data:/data/agfs \
  -e OGMEM_API_KEY="${LLM_API_KEY}" \
  -e VECTOR_DB_HOST="127.0.0.1" \
  -e VECTOR_DB_HOST_PORT="15432" \
  -e VECTOR_DB_NAME="postgres" \
  -e VECTOR_DB_USER="gaussdb" \
  -e VECTOR_DB_PASSWORD="${VECTOR_DB_PASSWORD}" \
  ogmemory:standalone-agfs
```

> Upgrading an existing AGFS deployment? Read [Standalone Upgrade & Vector Backfill Notes (ZH)](../../deploy/README.standalone-upgrade.md). Never flip an existing AGFS deployment to `storage.backend: sql` in place — use offline migration instead.

### 5.4 Scenario C: External Milvus (`VECTOR_DB_EXTRA=milvus`)

Set `vector_db.type: milvus` and `vector_db.milvus_uri` in `ogmemory.yaml`, and inject `MILVUS_TOKEN` via environment variable (never commit tokens to YAML):

```bash
docker run -d \
  --name ogmem \
  --restart unless-stopped \
  --network host \
  -v /srv/ogmemory/config/ogmemory.yaml:/etc/ogmem/config.yaml:ro \
  -e OGMEM_API_KEY="${LLM_API_KEY}" \
  -e STORAGE_DB_HOST="127.0.0.1" \
  -e STORAGE_DB_HOST_PORT="5432" \
  -e STORAGE_DB_NAME="ogmemory" \
  -e STORAGE_DB_USER="ogmem" \
  -e STORAGE_DB_PASSWORD="${STORAGE_DB_PASSWORD}" \
  -e MILVUS_URI="http://127.0.0.1:19530" \
  -e MILVUS_TOKEN="${MILVUS_TOKEN}" \
  ogmemory:milvus
```

> When using Docker HTTP proxies, include the Milvus hostname in `no_grpc_proxy` (or `MILVUS_NO_GRPC_PROXY` in quickstart), because gRPC does not honor wildcard `no_proxy=*`. See [Milvus Vector Index](../integrations/backends/milvus_en.md).

### 5.5 Scenario D: OpenClaw Gateway Container

`Dockerfile.openclaw` bundles `og-memory-context-engine` and intentionally omits hardcoded `OGMEM_API_URL` and `OPENCLAW_GATEWAY_TOKEN` so runtime values win:

```bash
docker run -d \
  --name openclaw-ogmem \
  --restart unless-stopped \
  --network host \
  -v /srv/ogmemory/openclaw-home:/home/node/.openclaw \
  -e LLM_PROVIDER="openai" \
  -e LLM_BASE_URL="https://dashscope.aliyuncs.com/compatible-mode/v1" \
  -e LLM_MODEL="qwen-plus" \
  -e LLM_API_KEY="${LLM_API_KEY}" \
  -e OGMEM_URL="http://127.0.0.1:8090" \
  -e OGMEM_API_URL="http://127.0.0.1:8090" \
  -e OG_AUTH_API_KEY="${OGMEM_USER_KEY}" \
  -e OG_AUTH_ACCOUNT_ID="acct-acme" \
  -e GATEWAY_PORT="18789" \
  -e OPENCLAW_GATEWAY_TOKEN="${OPENCLAW_GATEWAY_TOKEN}" \
  -e OPENCLAW_DISABLE_BONJOUR="1" \
  openclaw-ogmemory:local
```

> Keep `OPENCLAW_DISABLE_BONJOUR=1` under `network_mode: host` to avoid mDNS probe packets exceeding the 1440-byte UDP MTU on multi-interface hosts.

### 5.6 Scenario E: Dev Multi-Profile Compose (`deploy/docker-compose.yml`)

```bash
cd deploy
cp .env.example .env && chmod 600 .env
cp ogmemory.example.yaml ogmemory.yaml && chmod 600 ogmemory.yaml
# Edit .env and populate VECTOR_DB_PASSWORD, STORAGE_DB_PASSWORD, LLM_* variables

# Build and start openGauss + PostgreSQL + oGMemory (default standalone-no-agfs)
docker compose --profile with-db up -d --build

# To include bundled AGFS, set OGMEM_BUILD_TARGET=standalone-agfs in deploy/.env before building
# To add OpenClaw Gateway:
docker compose --profile with-db --profile with-openclaw up -d --build

# Stop while preserving named volumes
docker compose --profile with-db down
```

---

## 6. Key Container Environment Variables & Networking

For the full schema and fallback order, see [Configuration Reference](../OGMEMORY_ENV_en.md). Container-specific overrides include:

| Variable | Default | Image | Purpose |
| --- | --- | --- | --- |
| `OGMEM_CONFIG` | `/etc/ogmem/config.yaml` | `standalone` / `compose` | Path to mounted YAML configuration |
| `OGMEM_HTTP_PORT` | `8090` | `standalone` / `compose` | HTTP API, Memory Viewer, and memoryBot listening port |
| `OGMEM_THREADS` / `OGMEM_WORKERS` | `2` | `standalone` / `compose` | Gunicorn single-process `gthread` thread count |
| `OGMEM_GUNICORN_TIMEOUT` | `900` | `standalone` / `compose` | Gunicorn request timeout (seconds) for slow LLM / `prepare_compaction` |
| `OGMEM_MCP_ENABLED` / `OGMEM_MCP_PORT` / `OGMEM_MCP_PATH` | `true` / `8091` / `/mcp` | `standalone` / `compose` | Streamable HTTP MCP toggle and bind settings |
| `OGMEM_MCP_ALLOWED_HOSTS` | `127.0.0.1,localhost,host.docker.internal` | `standalone` / `compose` | Allowed `Host` header values for MCP (add public domains/IPs for remote access) |
| `STORAGE_DB_HOST` / `_HOST_PORT` / `_NAME` / `_USER` / `_PASSWORD` | — | `standalone` | Overrides `storage.connection_string` when `storage.backend: sql` |
| `VECTOR_DB_HOST` / `_HOST_PORT` / `_NAME` / `_USER` / `_PASSWORD` | — | `standalone` | Overrides `vector_db.connection_string` when `vector_db.type: opengauss` (legacy `OPENGAUSS_*` supported) |
| `OGMEM_BUILD_TARGET` | `standalone-no-agfs` | `deploy/docker-compose.yml` | Selects `standalone-no-agfs` or `standalone-agfs` |
| `OPENCLAW_DISABLE_BONJOUR` | `1` | `openclaw` | Disables mDNS broadcasting under host networking |

**Networking rules**:
- Under `--network host`, `127.0.0.1` inside the container is the host loopback; Docker bridge DNS names (`opengauss`, `ogmem`) **do not resolve** — dial `127.0.0.1:<published-port>`.
- Under bridge networking (such as `deploy/compose/`), `127.0.0.1` is the container itself; reach host-local LLM or proxy endpoints via `http://host.docker.internal:<port>`.

---

## 7. Container Build & Startup Troubleshooting

| Symptom | Cause | Resolution |
| --- | --- | --- |
| `Local AGFS storage requires the standalone-agfs build target` | Default `standalone-no-agfs` image lacks AGFS binaries, but config requested local AGFS | Rebuild with `--target standalone-agfs`, or switch to `storage.backend: sql` / an external AGFS server |
| `go: ... ../cache_runtime: no such file or directory` | Docker build context was not the repository root or excluded `cache_runtime/` | Run `docker build` from the repository root and ensure both `agfs/` and `cache_runtime/` are in context |
| `PermissionError` writing to mounted volumes | Host directory owner does not match container UID (`ogmem` / `node`, default `1000`) | Run `chown -R 1000:1000 <dir>` and `chmod 750 <dir>` |
| OpenClaw crashes with `Probe query packet exceeds the mtu size` | Bonjour/mDNS enabled under host networking | Set `-e OPENCLAW_DISABLE_BONJOUR=1` and recreate the container |
| `.env` or env var changes have no effect | `docker restart` reuses original container env | Recreate the container via `docker compose up -d` or `bash deploy/compose/deploy.sh start` |
| Milvus preflight or `/api/v1/health` times out | HTTP proxy intercepts gRPC or `MILVUS_URI` points to container loopback | Point `MILVUS_URI` at a reachable address and add the Milvus host to `no_grpc_proxy` |

---

## Related Guides

- [Deployment & Operations Hub](README.md)
- [Production Operations Guide](deployment_operations_guide_en.md)
- [Configuration Reference](../OGMEMORY_ENV_en.md)
- [Milvus Vector Index](../integrations/backends/milvus_en.md)
- [Production Compose Guide (ZH)](../../deploy/compose/README_zh.md)
- [Standalone Upgrade & Vector Backfill Notes (ZH)](../../deploy/README.standalone-upgrade.md)
