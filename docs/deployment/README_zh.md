# oGMemory 部署与运维总览

[文档中心](../README_zh.md) · [English](README.md) | 中文

本文汇总 oGMemory 的生产运行时架构、四种无重叠部署路径、存储 × 向量 × 倒排兼容矩阵、openGauss 版本兼容范围、端口与 `:8091` 冲突规划，以及多租户 RBAC 5 步初始化流程。

---

## 1. 运行时拓扑

```mermaid
flowchart LR
    subgraph Clients["客户端与网关层"]
        OC["OpenClaw Gateway (:18789)"]
        MCPClient["MCP 客户端 (Claude Code / Codex / ZCode)"]
        Browser["浏览器: Memory Viewer (/memory-viewer/) 与 memoryBot (/bot)"]
        AdminUI["团队空间管理界面 (/management)"]
    end

    subgraph Runtime["oGMemory 运行时"]
        HTTP["HTTP 服务 (:8090) — Gunicorn 单 Worker gthread 或 SQL 多 Worker"]
        MCP["MCP Streamable HTTP (:8091/mcp) — cli.main mcp (可选)"]
        Mgmt["团队空间管理网关 (:8091) — server.management_app (可选)"]
        Idx["IndexService + SQLNotifyListener — Outbox 投影与 LISTEN/NOTIFY"]
        BotW["memoryBot 执行进程 — ogmem bot worker (可选)"]
    end

    subgraph Storage["存储、索引与外部依赖"]
        SQL["SQL 主存储与控制面 — openGauss (PG 兼容) / PostgreSQL 16"]
        AGFS["AGFS 存储 (native 或 HTTP :1833) + 可选 CacheFS (Redis / DynamicProvider)"]
        Vec["向量索引 — openGauss Vector / pgvector / Milvus / Chroma"]
        Lex["词法倒排索引 (可选) — openGauss 原生 BM25 / SQLite FTS5"]
        LLM["LLM / Embedding 接口 + 可选外部 RAGFlow 知识库"]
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

**进程与并发说明**：
- **HTTP API（`:8090`）**：容器入口脚本（`docker/entrypoint-standalone.sh` 与 `scripts/standalone_runtime.py`）默认以 Gunicorn `--workers 1 --worker-class gthread --threads ${OGMEM_THREADS:-${OGMEM_WORKERS:-2}}` 配合 `--config python:server.gunicorn_config` 启动（通过 `post_worker_init` 初始化持久化源恢复）。采用 `storage.backend: sql` 时支持多 Worker（`-w N --threads M`）与多实例水平扩展；若在 `storage.backend: agfs` 下启用 `skills.sedimentation.enabled: true`，必须保持 `service.workers: 1`。
- **后台索引（`IndexService` 与 `SQLNotifyListener`）**：`scripts/run_index_service.py` 负责将 Outbox 事件异步投影至向量与倒排索引。SQL 后端通过 `SQLNotifyListener` 监听数据库 `LISTEN/NOTIFY` 即时唤醒并配合定期巡检排空 `outbox_events`；AGFS 后端按 `index.interval` 秒轮询 `.outbox/`。
- **默认抽取模式**：服务端默认使用 `memory.extraction.mode: fast`（每批一次 LLM 调用生成新卡、更新已读取卡片及会话摘要）。调整 `llm.max_tokens` 或切换 `eager`/`lazy` 见 [配置参考 — 记忆与压缩](../OGMEMORY_ENV.md#记忆与压缩)。

---

## 2. 四种无重叠部署路径

按目标运行环境选择其一：

| 路径 | 适用对象 | 入口文档 | 核心栈 |
| --- | --- | --- | --- |
| **1. 本地 CLI 单机部署** | 个人开发与单机裸金属体验 | [快速开始](../QUICKSTART_zh.md)（`ogmem onboard --mode local`） | Python 3.11+ 虚拟环境，本地 openGauss/PostgreSQL 或 AGFS + Chroma，`ogmem start local -d` |
| **2. 标准生产 Compose 部署** | ARM64 Linux / Apple Silicon 生产或团队主机 | [Compose 部署指南](../../deploy/compose/README_zh.md)（`deploy/compose/deploy.sh`） | 预构建 openGauss + oGMemory HTTP/MCP + AGFS，自动生成私有 `secrets.env`，内置目录锁与项目互斥锁 |
| **3. 多 Profile 开发 Compose 与 ARM64 一键体验** | 贡献者联调、多库验证、M3 基准评测或 ARM64 四容器体验 | [`deploy/docker-compose.yml`](../../deploy/docker-compose.yml) · [ARM64 一键部署与体验](../../deploy/user-quickstart/README_zh.md) | 灵活组合 Compose Profile（见下表），或一键拉起 openGauss + oGMemory + OpenClaw CE + OpenClaw MCP |
| **4. 自定义 Docker 镜像或 OpenClaw 源码部署** | 自建 CI/CD、x86_64 镜像、外部 Milvus 或无 Docker 的 Linux 主机 | [Docker 镜像构建与部署指南](docker_deployment_guide.md) · [OpenClaw 源码部署教程](openclaw_context_engine_quickstart_zh.md) | `Dockerfile.standalone`（`standalone-no-agfs` / `standalone-agfs`、`VECTOR_DB_EXTRA=opengauss\|milvus`）、`Dockerfile.openclaw` 或原生源码 OpenClaw `2026.6.9` |

### 开发多 Profile Compose 说明（`deploy/docker-compose.yml`）

`deploy/docker-compose.yml` 默认始终启动 `ogmem`（基于 `docker/Dockerfile.standalone` 默认目标 `standalone-no-agfs`），其余组件按 Profile 启用：

| Profile | 附加服务 | 典型用途 |
| --- | --- | --- |
| *（无）* | 仅 `ogmem` | 连接外部托管的 openGauss、PostgreSQL 或 Milvus |
| `with-db` | `opengauss` + `postgres`（`pgvector/pgvector:pg16`） | 本地完整双库（向量库 + SQL 主存储库） |
| `with-og` | `opengauss` | 本地 openGauss 向量库 + 外部 SQL 主存储 |
| `with-pg` | `postgres`（`pgvector/pgvector:pg16`） | 本地 PostgreSQL 存储（也可用 pgvector 实现单库开发模式） |
| `with-m3` | `with-pg` 的别名 | M3 SQL 图存储集成测试（显式 `up -d postgres`） |
| `with-openclaw` | `openclaw`（`:18789`） | 启动 OpenClaw 网关并对接 host 网络下的 `ogmem` |
| `with-cv` | `cv`（`:8081`） | 独立 CPU 人脸检测 Sidecar（InsightFace） |
| `with-m3runner` | `m3runner` + `cv` | M3 评测流水线容器（`sleep infinity` + 预配置 DSN 与模型缓存） |

> 同机同时启用 `opengauss` 与 `postgres` 时，必须在 `deploy/.env` 中为 `VECTOR_DB_HOST_PORT` 和 `STORAGE_DB_HOST_PORT` 分配不同的宿主机端口（二者默认值均为 `5432`）。

---

## 3. 存储 × 向量 × 倒排兼容矩阵

### 3.1 核心后端组合

| 主存储（`storage.backend`） | 向量数据库（`vector_db.type`） | 倒排索引（`retrieval.inverted_index.provider`） | 说明 |
| --- | --- | --- | --- |
| `sql`（openGauss PG 兼容模式或 PostgreSQL 16） | `opengauss`（openGauss Vector 或 PG+pgvector） | `none`、`sqlite_fts`（共享文件 `options.path`）或 `opengauss_native`（仅 RC3/LTS） | 推荐用于生产部署、多 Worker 扩展、团队空间与 memoryBot。 |
| `sql` | `milvus`（外部 Milvus 2.6，安装 `.[milvus]`） | `none`、`sqlite_fts`（或配 openGauss RC3/LTS DSN 用 `opengauss_native`） | Docker 构建需传入 `--build-arg VECTOR_DB_EXTRA=milvus`，详见 [Milvus 向量索引](../integrations/backends/milvus.md)。 |
| `sql` | `chroma`（仅本地/headless 模式） | `none` 或 `sqlite_fts` | 适用于单机本地部署；Docker 向导仅支持 `opengauss` 或 `milvus`。 |
| `agfs`（native `libagfsbinding.so` 或 HTTP `:1833`） | `opengauss`、`milvus`、`chroma` 或 `memory` | `none`、`sqlite_fts` 或 `opengauss_native`（仅 RC3/LTS） | 使用 `Dockerfile.standalone` 内置 AGFS 时必须显式指定 `--target standalone-agfs`。 |
| `agfs`（`retrieval.mode: vector_free`） | *（省略，跳过 Embedding 与向量库）* | `sqlite_fts`（默认，进程内临时 FTS5）、`opengauss_native`（RC3/LTS）或 `none`（AGFS 扫描） | 无向量部署；需关闭 `shared_spaces`、`code_retrieval`、`scene` 与 `skills.sedimentation`。 |

### 3.2 openGauss 版本兼容性（`7.0.0-RC2` / `7.0.0-RC3` / `7.0.0 LTS`）

所有承载 oGMemory 数据的 openGauss 数据库均须使用 UTF8 编码与 PG 兼容模式，并在配置中设置 `storage.dialect: opengauss`：

```sql
CREATE DATABASE ogmemory TEMPLATE template0 ENCODING 'UTF8' DBCOMPATIBILITY 'PG';
```

| openGauss 版本 | 首次部署与团队空间（Shared Spaces） | 原生 BM25（`opengauss_native`） |
| --- | --- | --- |
| **7.0.0-RC2** | 支持纯 SQL 存储（`storage.backend: sql`），以及 SQL 控制面/元数据 + AGFS 正文（`storage.backend: agfs` + `storage.connection_string`）。 | **初始化时拒绝并报最低版本错误**（RC2 重建提交存在实例崩溃风险）。部署时必须设 `retrieval.inverted_index.provider: none` 与 `retrieval.hybrid_enabled: false`。 |
| **7.0.0-RC3 / 7.0.0 LTS** | 支持上述两种存储模式。 | **完整支持**（写入、更新、作用域重建、重建后检索与并发写入）。 |

完整的 RC2/RC3 配置片段与空库 `pytest` 验收命令，请直接查阅 [配置参考 — 主存储后端与 openGauss 版本兼容](../OGMEMORY_ENV.md#主存储后端storage与-opengauss-版本兼容)。

### 3.3 特性对后端的要求

| 特性能力 | 存储与数据库要求 | 附加运行时要求 |
| --- | --- | --- |
| **memoryBot**（`bot.enabled: true`） | **同时支持** `storage.backend: sql`（正文、向量和 Bot 状态表同库 openGauss）与 `storage.backend: agfs` + 任意向量库（openGauss / Milvus / Chroma）。Bot 会话、计划与任务状态表统一通过 `storage.connection_string` 落库 SQL；上传原件与生成文件统一经由 **AGFS HTTP**（`bot.files.base_url` + `bot.files.mount_prefix`）读写（即使核心存储采用 native AGFS 模式亦然）。 | 须开启 `auth.role_control_enabled: true`、安装 `uv sync --extra bot`，并运行后台 `ogmem bot worker`。详见 [memoryBot 长期记忆助手](../features.md#memorybot-长期记忆助手)。 |
| **团队空间**（`shared_spaces.enabled: true`） | 须提供 SQL 数据库（`storage.connection_string`，openGauss `DBCOMPATIBILITY 'PG'` 或 PostgreSQL）；记忆正文支持 `sql` 或 `agfs`。与 `retrieval.mode: vector_free` 互斥。 | 须开启 `auth.role_control_enabled: true` 并通过 `server.management_app`（或同源 `/management` 挂载）提供管理面；多副本部署需共享相同的 `OGMEM_SPACE_CURSOR_SECRET`。详见 [团队共享空间](../features.md#团队共享空间team-shared-spaces)。 |
| **知识库 / 文档资源**（`knowledge_base.mode`） | 当前仅支持 `knowledge_base.mode: external`（`provider: ragflow`）配合 SQL 控制面（`storage.connection_string`）。**默认 `knowledge_base.mode: local` 不可用，调用文档接口会返回 HTTP `503`**。 | 须开启 `auth.role_control_enabled: true` 并设置 `OGMEM_KNOWLEDGE_BASE_EXTERNAL_API_KEY`。 |
| **Agent 技能沉淀**（`skills.sedimentation.enabled: true`） | 支持 SQL（单机或多实例协同）或 AGFS（**仅支持单进程**，须设 `service.workers: 1`）。与 `vector_free` 互斥。 | Trace Hook 需开启内容采集（`OGMEM_TRACE_CAPTURE_CONTENT=1`）。 |
| **AGFS CacheFS**（`cachefs.enabled: true`） | 在 `agfs-server -c` 配置文件中按需开启（默认关闭）；仅适用于单 AGFS 实例独占写入的 LocalFS、S3FS 或 SQLite 版 SQLFS。 | 需配套 Redis（跨主机建议使用 `rediss://`）或可信 C `DynamicProvider`。详见 [特性使用指南](../features.md) 与 [系统设计文档](../architecture/README_zh.md)。 |

---

## 4. 端口规划与 `:8091` 冲突表

| 默认端口 | 协议 | 服务 / 组件 | 暴露建议 | 说明 |
| --- | --- | --- | --- | --- |
| **`8090`** | HTTP | `server.app:app` — REST API（`/api/v1/*`）、Memory Viewer（`/memory-viewer/`）、memoryBot 前台（`/bot`、`/memory-viewer/#bot`）与 Bot API（`/api/v1/bot/*`） | 本机回环或经 TLS 反向代理暴露 | Compose 默认宿主机端口为 `18090`。 |
| **`8091`** | HTTP | **Streamable HTTP MCP**（`ogmem mcp --transport streamable-http`，路径 `/mcp`） | 本机或受认证代理 | **默认占用 `:8091`，见下方冲突规避表。** Compose 默认宿主机端口为 `18091`。 |
| **`8091`** | HTTP | **团队空间管理网关**（`python -m server.management_app`，挂载 `/management` 与公共应用） | 内网管理平面或 SSH 隧道 | **默认占用 `:8091`，见下方冲突规避表。** |
| **`8091`** | HTTP | **离线记忆迁移服务**（`ogmem migration`，`/memory-viewer/migration`、`/api/migration/*`） | 仅 `127.0.0.1`（SSH 转发访问） | **默认占用 `:8091`，见下方冲突规避表。** |
| **`1833`** | HTTP | 内置或独立 `agfs-server` | **仅私有回环 / 内网** | 禁止暴露至不可信网络。 |
| **`5432`** | TCP | openGauss（`GS_PORT`）/ PostgreSQL | **仅内网访问** | 同机并跑两库时，通过 `VECTOR_DB_HOST_PORT`（如 `15432`）与 `STORAGE_DB_HOST_PORT`（如 `5432`）错开。 |
| **`19530`** | gRPC/HTTP | 外部 Milvus 2.6 | 内网 | 通过 `MILVUS_URI` 与 `MILVUS_TOKEN` 配置。 |
| **`18789`** | HTTP/WS | OpenClaw Gateway（`GATEWAY_PORT`） | 回环或认证局域网 | `network_mode: host` 下保持 `OPENCLAW_DISABLE_BONJOUR=1`。 |
| **`8081`** | HTTP | 可选 M3 `cv` Sidecar | 内网 / 回环 | 仅在 `with-cv` / `with-m3runner` Profile 下启动。 |

### 规避 `:8091` 端口冲突

三个独立组件默认均监听 `8091`，在同一宿主机或同一网络命名空间中切勿重叠绑定：

| 共部署组合 | 推荐端口分配 |
| --- | --- |
| HTTP API + MCP | HTTP 用 `8090`，MCP 用 `8091`（或宿主机映射为 `18090` / `18091`）。 |
| HTTP API + MCP + 团队空间管理网关（`server.management_app`） | 将 MCP 改至 `OGMEM_MCP_PORT=18091`（或 `8092`），团队空间管理网关通过 Gunicorn 绑定 `127.0.0.1:8091`（或 `8093`）。 |
| 离线迁移（`ogmem migration`） | 迁移前**必须先停止所有业务 HTTP、MCP 与管理网关进程**；若共用宿主机存在其他占用，通过 `--port 8099` 指定空闲端口。 |

---

## 5. 多租户 RBAC 5 步初始化流程

在多人共用或网络可达的环境中，务必开启 `auth.role_control_enabled: true`。关闭角色控制时所有 `/api/v1/admin/*` 接口均返回 HTTP `503`；创建、轮换或查看密钥的响应会自动携带 `Cache-Control: no-store`。

### 第 1 步：配置 `ROOT` 密钥并检查健康状态

在 `ogmem.yaml` 中启用角色控制（或通过环境变量 `OG_ROLE_CONTROL_ENABLED=true` 与 `OG_ROOT_API_KEY` 注入）：

```yaml
auth:
  role_control_enabled: true
  root_api_key: "${OG_ROOT_API_KEY}"
```

启动服务后验证健康检查：

```bash
export OGMEM_URL="http://127.0.0.1:8090"
export OG_ROOT_API_KEY="<高强度随机根密钥>"

curl -fsS "${OGMEM_URL}/api/v1/health"
```

### 第 2 步：创建租户账户（`ROOT` → `ADMIN`）

```bash
curl -fsS -X POST "${OGMEM_URL}/api/v1/admin/accounts" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${OG_ROOT_API_KEY}" \
  -d '{
    "account_id": "acct-acme",
    "admin_user_id": "u-admin"
  }'
```

接口返回 HTTP `201` 与 `u-admin` 的 `user_key`（角色为 `ADMIN`）。将其妥善保存为账户管理员密钥：

```bash
export ACME_ADMIN_KEY="<返回的管理员-user_key>"
```

### 第 3 步：创建普通用户（`ADMIN` → `USER`）

```bash
curl -fsS -X POST "${OGMEM_URL}/api/v1/admin/accounts/acct-acme/users" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${ACME_ADMIN_KEY}" \
  -d '{
    "user_id": "u-alice",
    "role": "user"
  }'
```

记录返回的 `u-alice` 专属 `user_key`：

```bash
export ALICE_USER_KEY="<返回的-alice-user_key>"
```

### 第 4 步：登记归属于用户的 Agent

```bash
curl -fsS -X POST "${OGMEM_URL}/api/v1/admin/accounts/acct-acme/agents" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: ${ACME_ADMIN_KEY}" \
  -d '{
    "agent_id": "agent-dev",
    "owner_user_id": "u-alice"
  }'
```

### 第 5 步：验证鉴权记忆请求（`compose`）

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
    "prompt": "你好",
    "messages": [{"role": "user", "content": "你好"}]
  }'
```

返回 HTTP `200` 即验证认证链路与租户/用户/Agent 作用域隔离生效。完成后清理终端临时密钥变量（`unset OG_ROOT_API_KEY ACME_ADMIN_KEY ALICE_USER_KEY`）。

---

## 6. 部署与运维文档导航

- **镜像构建与容器运行**：[Docker 镜像构建与部署指南](docker_deployment_guide.md)
- **生产日常运维、安全加固、备份恢复与升级**：[生产部署与运维指南](deployment_operations_guide.md)
- **无 Docker 的 OpenClaw 单机源码部署**：[OpenClaw Context Engine 源码部署教程](openclaw_context_engine_quickstart_zh.md)
- **离线跨机/跨后端全量迁移**：[记忆导入导出操作说明](memory-migration.md)
- **开箱即用 Compose 与 ARM64 方案**：[Compose 部署指南](../../deploy/compose/README_zh.md) · [ARM64 一键部署与体验](../../deploy/user-quickstart/README_zh.md) · [Standalone 升级与向量回填说明](../../deploy/README.standalone-upgrade.md)
- **配置与集成参考**：[配置参考](../OGMEMORY_ENV.md) · [Milvus 向量索引](../integrations/backends/milvus.md) · [客户端接入总览](../integrations/README_zh.md)
