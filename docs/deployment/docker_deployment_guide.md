# oGMemory Docker 镜像构建与部署指南

[部署与运维总览](README_zh.md) · [English](docker_deployment_guide_en.md) | 中文

> 本文聚焦 **Dockerfile 架构、镜像构建参数、容器启动与卷权限配置**。
> 开箱即用的生产 Compose 方案见 [Compose 部署指南](../../deploy/compose/README_zh.md)；运行时拓扑与兼容矩阵见 [部署与运维总览](README_zh.md)；日常监控、安全加固、备份与升级见 [生产部署与运维指南](deployment_operations_guide.md)。

---

## 1. 前置条件

| 依赖项 | 要求 |
| --- | --- |
| Docker | 20.10+（推荐开启 BuildKit：`DOCKER_BUILDKIT=1`，以便默认构建跳过未使用的 Go/AGFS 阶段） |
| Docker Compose | 插件版 2.20+（仅使用 Compose 时需要） |
| 平台架构 | `Dockerfile.standalone` 与 `Dockerfile.compose` 支持 Linux `arm64` / `amd64` 自建；官方预构建 openGauss 与 Compose 镜像面向 ARM64 |
| 构建上下文 | **必须从仓库根目录构建**，且上下文中同时包含 `agfs/` 与 `cache_runtime/`（`agfs/go.mod` 通过 `replace ../cache_runtime` 引用统一缓存运行时） |
| 数据库依赖 | 外部或 Compose 托管的 [openGauss](../OGMEMORY_ENV.md#opengauss-700-版本兼容性与空库验收)、PostgreSQL 16（含 `pgvector`）或外部 Milvus 2.6 |

### Docker 快速启动

在 ARM64 Linux 主机上使用已安装的 `ogmem` CLI，从仓库根目录运行以下命令。此流程调用 [快速部署脚本](../../deploy/user-quickstart/deploy.sh)，需要 Docker、Bash、`ss` 和常用 GNU 命令行工具。在交互式终端中，请按提示确认并启动容器。

请预先设置下方的环境变量，分别提供语言模型和嵌入模型的 API 密钥、服务地址和模型名称。将 `EMBEDDING_DIMENSION` 设为嵌入模型的实际输出维度。若宿主机端口 `18090` 已占用，请调整 `--port`。

```bash
ogmem onboard --non-interactive --mode docker --provider openai --api-key "$LLM_API_KEY" \
  --base-url "$LLM_BASE_URL" --model "$LLM_MODEL" \
  --embedding-provider openai --embedding-api-key "$EMBEDDING_API_KEY" \
  --embedding-base-url "$EMBEDDING_BASE_URL" \
  --embedding-model "$EMBEDDING_MODEL" --embedding-dimension "$EMBEDDING_DIMENSION" --port 18090
```

---

## 2. 仓库 Dockerfile 矩阵

| Dockerfile | 默认目标 / 基础镜像 | 内置组件与入口 | 适用场景 |
| --- | --- | --- | --- |
| `docker/Dockerfile.standalone` | 默认目标 **`standalone-no-agfs`**（Python `3.11-slim-bookworm`，非 root `USER ogmem`） | Python 运行时、`IndexService`、可选 MCP（`:8091/mcp`）、Gunicorn（`:8090`），入口为 `docker/entrypoint-standalone.sh`；**默认不编译/打包 Go AGFS** | **推荐**：SQL 主存储（`storage.backend: sql`）或对接外部 AGFS 服务；通过 `--build-arg VECTOR_DB_EXTRA=milvus` 按需打入 Milvus SDK |
| `docker/Dockerfile.standalone`（`--target standalone-agfs`） | `golang:1.25-bookworm` + `runtime` | 额外编译 `agfs-server` 与 `libagfsbinding.so`（同时复制 `agfs/` 与 `cache_runtime/`），设 `AGFS_DEFAULT_TRANSPORT=native` 并预置 `/opt/agfs/config.yaml` 与 `/data/agfs` | 需要容器内置 AGFS（native 绑定或本机 `:1833` HTTP）的旧部署升级或单容器 AGFS 场景 |
| `docker/Dockerfile.compose` | `golang:1.25-bookworm` + `python:3.11-slim-bookworm` | 始终编译 AGFS（含 `cache_runtime/`）并安装 `chromadb==1.5.7`；入口为 `docker/entrypoint-compose.sh` → `scripts/standalone_runtime.py`（要求 `storage.backend: agfs`）；支持 `GOPROXY`、`DEBIAN_MIRROR`、`PIP_INDEX_URL` 构建参数 | 配合 `deploy/compose/` 生成预构建 AGFS 发行镜像 |
| `docker/Dockerfile.openclaw` | `alpine/openclaw:2026.6.9`（以 `node` 用户运行） | 内置 `plugins/openclaw/`（`og-memory-context-engine`）与 `config/openclaw/ogmem.template.json`；入口 `docker/entrypoint-openclaw.sh` 自动关闭 Bonjour（`OPENCLAW_DISABLE_BONJOUR=1`）、渲染并校验 `openclaw.json`（权限 `600`） | 与远程 oGMemory 服务协同运行的 OpenClaw 网关容器 |
| `docker/Dockerfile.cv` / `Dockerfile.m3-runner` | 按需构建 | CPU 人脸检测 Sidecar / M3 基准评测容器 | 仅用于 `deploy/docker-compose.yml` 的 `with-cv` / `with-m3runner` Profile |

---

## 3. 构建镜像

所有构建命令均在 **oGMemory 仓库根目录** 执行。使用 `DOCKER_BUILDKIT=1` 可在构建默认目标 `standalone-no-agfs` 时跳过 Go 依赖下载与 AGFS 编译。

### 3.1 构建 oGMemory Standalone（默认 SQL-only，无 AGFS）

```bash
cd /path/to/oGMemory

# 默认目标为 standalone-no-agfs，默认 VECTOR_DB_EXTRA=opengauss
DOCKER_BUILDKIT=1 docker build \
  -f docker/Dockerfile.standalone \
  -t ogmemory:standalone-no-agfs .
```

### 3.2 构建内置 AGFS 的 Standalone 镜像（`standalone-agfs`）

构建上下文自动携带根目录下的 `agfs/` 与 `cache_runtime/`：

```bash
DOCKER_BUILDKIT=1 docker build \
  --target standalone-agfs \
  -f docker/Dockerfile.standalone \
  -t ogmemory:standalone-agfs .
```

> 若在受限网络或国内环境构建，可按需附加 `--build-arg GOPROXY=https://goproxy.cn,direct`。

### 3.3 构建包含 Milvus SDK 的共享镜像（`VECTOR_DB_EXTRA=milvus`）

无需单独的 Milvus Dockerfile，通过构建参数将 `pymilvus>=2.6.17,<2.7` 打入同一镜像（支持默认 `standalone-no-agfs` 或 `--target standalone-agfs`）：

```bash
# SQL 主存储 + 外部 Milvus
DOCKER_BUILDKIT=1 docker build \
  --build-arg VECTOR_DB_EXTRA=milvus \
  -f docker/Dockerfile.standalone \
  -t ogmemory:milvus .

# 如需同时内置 AGFS + 外部 Milvus
DOCKER_BUILDKIT=1 docker build \
  --target standalone-agfs \
  --build-arg VECTOR_DB_EXTRA=milvus \
  -f docker/Dockerfile.standalone \
  -t ogmemory:agfs-milvus .
```

Milvus 向量库连接参数、预检与 `no_grpc_proxy` 规则见 [Milvus 向量索引](../integrations/backends/milvus.md)。

### 3.4 构建 Compose 发行镜像与 OpenClaw 网关镜像

```bash
# Compose AGFS 镜像（可覆盖镜像源参数）
DOCKER_BUILDKIT=1 docker build \
  -f docker/Dockerfile.compose \
  --build-arg GOPROXY=https://goproxy.cn,direct \
  --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/ \
  -t ogmemory:compose-local .

# OpenClaw + oGMemory Context Engine 插件镜像（基于 alpine/openclaw:2026.6.9）
DOCKER_BUILDKIT=1 docker build \
  -f docker/Dockerfile.openclaw \
  -t openclaw-ogmemory:local .
```

---

## 4. 容器内部进程架构

`docker/entrypoint-standalone.sh` 作为 PID 1 统一编排并转发退出信号（`SIGTERM` / `SIGINT`）：

1. **解析配置**：使用 Python 先解析 YAML 再展开 `${ENV_VAR}` 占位符，将结果以 `0600` 权限写入 `/tmp/ogmem.resolved.yaml`；若检测到 `VECTOR_DB_*`（或旧 `OPENGAUSS_*`）环境变量则覆盖 `vector_db.connection_string`，若 `storage.backend: sql` 且设置了 `STORAGE_DB_HOST` 则覆盖 `storage.connection_string`。
2. **按需启动内置 AGFS**（仅 `standalone-agfs` 且 `OGMEM_START_BUNDLED_AGFS=true`，即本地 HTTP `127.0.0.1:1833` 模式）：启动 `/opt/agfs/agfs-server` 并轮询等待 `:1833` 就绪；若在 `standalone-no-agfs` 镜像中请求本地 AGFS，容器会立即报错退出。
3. **后台启动 `IndexService`**：执行 `python3 /opt/ogmem/scripts/run_index_service.py`。
4. **后台启动 MCP 服务**（当 `OGMEM_MCP_ENABLED=true`）：执行 `python3 -m cli.main mcp --transport streamable-http --host 0.0.0.0 --port 8091 --path /mcp`。
5. **前台运行 HTTP API**：以 Gunicorn `--config python:server.gunicorn_config --workers 1 --worker-class gthread --threads ${OGMEM_THREADS:-${OGMEM_WORKERS:-2}} --timeout ${OGMEM_GUNICORN_TIMEOUT:-900}` 启动 `server.app:app`。
6. **优雅关闭**：收到停止信号时先排空 HTTP API、MCP 与 `IndexService`，最后再终止内置 AGFS。

---

## 5. 启动容器

### 5.1 最小权限宿主机目录准备

`Dockerfile.standalone` 与 `Dockerfile.compose` 均以非 root 用户 `ogmem`（默认 UID/GID `1000:1000`）运行，`Dockerfile.openclaw` 以 `node`（默认 UID/GID `1000:1000`）运行。**请按最小权限配置宿主机目录属主，切勿放开全局写权限**：

```bash
# 查看镜像实际运行 UID/GID（通常为 1000:1000）
docker run --rm --entrypoint id ogmemory:standalone-no-agfs

# 准备配置与数据目录（示例以 1000:1000 为例）
mkdir -p /srv/ogmemory/config /srv/ogmemory/agfs-data /srv/ogmemory/openclaw-home
cp config/ogmem.reference.yaml /srv/ogmemory/config/ogmemory.yaml

# 配置文件仅属主可读，数据目录归属容器运行用户
chmod 600 /srv/ogmemory/config/ogmemory.yaml
sudo chown -R 1000:1000 /srv/ogmemory/config /srv/ogmemory/agfs-data /srv/ogmemory/openclaw-home
chmod 750 /srv/ogmemory/agfs-data /srv/ogmemory/openclaw-home
```

### 5.2 场景 A：SQL 主存储 + openGauss 向量库（推荐，`standalone-no-agfs`）

确保 `ogmemory.yaml` 中 `storage.backend: sql`、`storage.dialect: opengauss`、`vector_db.type: opengauss`（建库要求见[openGauss 版本矩阵](../OGMEMORY_ENV.md#opengauss-700-版本兼容性与空库验收)），通过环境变量注入凭据：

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

验证健康状态：

```bash
curl -fsS http://127.0.0.1:8090/api/v1/health
```

### 5.3 场景 B：内置 AGFS + openGauss（`standalone-agfs`）

挂载持久化 `/data/agfs` 并保留原 `agfs.mount_prefix`（默认 `/local/plugin`）：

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

> 若从旧版 AGFS 容器升级，务必阅读 [Standalone 升级与向量回填说明](../../deploy/README.standalone-upgrade.md)，切勿直接把已有 AGFS 数据目录切换为 `storage.backend: sql`。

### 5.4 场景 C：对接外部 Milvus（`VECTOR_DB_EXTRA=milvus`）

在 `ogmemory.yaml` 中设置 `vector_db.type: milvus` 与 `vector_db.milvus_uri`，凭据通过 `MILVUS_TOKEN` 传入（不要写入 YAML）：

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

> 若宿主机配置了 HTTP 代理，请通过 `no_grpc_proxy`（或 quickstart 的 `MILVUS_NO_GRPC_PROXY`）绕过 Milvus 主机，因为 gRPC 不支持 `no_proxy=*` 通配符。详情见 [Milvus 向量索引](../integrations/backends/milvus.md)。

### 5.5 场景 D：启动 OpenClaw 网关容器

`Dockerfile.openclaw` 默认内置 `og-memory-context-engine` 插件，且故意不在镜像内硬编码 `OGMEM_API_URL` 与 `OPENCLAW_GATEWAY_TOKEN`：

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

> 使用 `network_mode: host` 时保持 `OPENCLAW_DISABLE_BONJOUR=1`，否则宿主机多网卡可能导致 mDNS 探测包超过 1440 字节 UDP MTU 触发网关崩溃。

### 5.6 场景 E：使用开发多 Profile Compose（`deploy/docker-compose.yml`）

```bash
cd deploy
cp .env.example .env && chmod 600 .env
cp ogmemory.example.yaml ogmemory.yaml && chmod 600 ogmemory.yaml
# 编辑 .env 填入 VECTOR_DB_PASSWORD、STORAGE_DB_PASSWORD、LLM_* 等必填变量

# 构建并启动 openGauss + PostgreSQL + oGMemory（默认 standalone-no-agfs）
docker compose --profile with-db up -d --build

# 如需改用内置 AGFS 目标，在 deploy/.env 设置 OGMEM_BUILD_TARGET=standalone-agfs 后重新构建
# 如需同时启动 OpenClaw 网关：
docker compose --profile with-db --profile with-openclaw up -d --build

# 停止并保留数据卷
docker compose --profile with-db down
```

---

## 6. 核心容器环境变量与网络说明

完整 YAML 与环境变量映射见 [配置参考](../OGMEMORY_ENV.md)。容器入口额外关注的常用变量如下：

| 变量 | 默认值 | 适用镜像 | 说明 |
| --- | --- | --- | --- |
| `OGMEM_CONFIG` | `/etc/ogmem/config.yaml` | `standalone` / `compose` | 容器内 YAML 配置文件路径 |
| `OGMEM_HTTP_PORT` | `8090` | `standalone` / `compose` | HTTP API、Memory Viewer 与 memoryBot 监听端口 |
| `OGMEM_THREADS` / `OGMEM_WORKERS` | `2` | `standalone` / `compose` | Gunicorn 单进程 `gthread` 线程数 |
| `OGMEM_GUNICORN_TIMEOUT` | `900` | `standalone` / `compose` | Gunicorn 请求超时（秒），需覆盖慢 LLM / `prepare_compaction` |
| `OGMEM_MCP_ENABLED` / `OGMEM_MCP_PORT` / `OGMEM_MCP_PATH` | `true` / `8091` / `/mcp` | `standalone` / `compose` | Streamable HTTP MCP 开关与绑定配置 |
| `OGMEM_MCP_ALLOWED_HOSTS` | `127.0.0.1,localhost,host.docker.internal` | `standalone` / `compose` | 允许访问 MCP 的 Host 白名单（远程访问时需追加域名或 IP） |
| `STORAGE_DB_HOST` / `_HOST_PORT` / `_NAME` / `_USER` / `_PASSWORD` | — | `standalone` | 当 `storage.backend: sql` 时覆盖 `storage.connection_string` |
| `VECTOR_DB_HOST` / `_HOST_PORT` / `_NAME` / `_USER` / `_PASSWORD` | — | `standalone` | 当 `vector_db.type: opengauss` 时覆盖 `vector_db.connection_string`（兼容旧 `OPENGAUSS_*`） |
| `OGMEM_BUILD_TARGET` | `standalone-no-agfs` | `deploy/docker-compose.yml` | 切换 `standalone-no-agfs` 或 `standalone-agfs` 构建目标 |
| `OPENCLAW_DISABLE_BONJOUR` | `1` | `openclaw` | 关闭 mDNS 广播，避免 host 网络下 MTU 溢出 |

**网络模式提示**：
- 使用 `--network host` 时，容器内 `127.0.0.1` 即宿主机回环地址，Docker bridge 服务名（如 `opengauss`、`ogmem`）**无法解析**，应使用 `127.0.0.1:<宿主机映射端口>`。
- 使用 bridge 网络（如 `deploy/compose/`）时，容器内 `127.0.0.1` 指向容器自身；访问宿主机模型或代理应使用 `http://host.docker.internal:<端口>`。

---

## 7. 容器构建与启动排错

| 现象 | 原因 | 解决方法 |
| --- | --- | --- |
| `Local AGFS storage requires the standalone-agfs build target` | 默认 `standalone-no-agfs` 镜像不含 AGFS，但配置请求了本地 AGFS | 改用 `--target standalone-agfs` 重新构建，或改为 `storage.backend: sql` / 外部 AGFS 地址 |
| `go: ... ../cache_runtime: no such file or directory` | Docker 构建上下文未指向仓库根目录或缺少 `cache_runtime/` | 在仓库根目录执行 `docker build`，并确认 `.dockerignore` 未排除 `cache_runtime/` |
| `PermissionError` / 挂载目录无法写入 | 宿主机目录属主与容器用户 UID（`ogmem`/`node`，默认 `1000`）不一致 | 执行 `chown -R 1000:1000 <数据目录>` 与 `chmod 750 <数据目录>` |
| OpenClaw 报错 `Probe query packet exceeds the mtu size` | host 网络下开启了 Bonjour/mDNS 广播 | 设置 `-e OPENCLAW_DISABLE_BONJOUR=1` 并重建容器 |
| 更改 `.env` / 环境变量后未生效 | `docker restart` 不会刷新容器环境变量 | 使用 `docker compose up -d` 或 `bash deploy/compose/deploy.sh start` 重建容器 |
| Milvus 容器预检或健康检查超时 | 代理拦截了 gRPC 连接或 `MILVUS_URI` 指向容器内 `127.0.0.1` | 使用宿主机可达地址或服务名，并将 Milvus 主机加入 `no_grpc_proxy` |

---

## 相关文档

- [部署与运维总览](README_zh.md)
- [生产部署与运维指南](deployment_operations_guide.md)
- [配置参考](../OGMEMORY_ENV.md)
- [Milvus 向量索引](../integrations/backends/milvus.md)
- [Compose 部署指南](../../deploy/compose/README_zh.md)
- [Standalone 升级与向量回填说明](../../deploy/README.standalone-upgrade.md)
