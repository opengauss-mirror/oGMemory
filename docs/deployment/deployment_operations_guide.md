# oGMemory 生产部署与日常运维指南（Day-2 Operations）

[部署与运维总览](README_zh.md) · [English](deployment_operations_guide_en.md) | 中文

> 本文面向已部署完成的 oGMemory 服务，覆盖 **统一运维 CLI、可观测性与 CacheFS 监控、安全加固、备份恢复、版本升级与故障排查**。
> 架构拓扑、后端兼容矩阵与 5 步 RBAC 初始化见 [部署与运维总览](README_zh.md)；镜像构建与容器参数见 [Docker 镜像构建与部署指南](docker_deployment_guide.md)。

---

## 1. 统一运维入口

### 1.1 `ogmem` 统一管理 CLI

| 命令 | 说明 | 常用示例 |
| --- | --- | --- |
| `ogmem check` | 环境与依赖自检（Python、数据库、端口等） | `ogmem check` |
| `ogmem status` | 查看本地托管服务运行状态 | `ogmem status` |
| `ogmem config show` | 打印解析后的生效配置（自动遮蔽密钥） | `ogmem config show` |
| `ogmem start` / `stop` | 启停本地服务（`local`、`headless`、`index`） | `ogmem start local -d -c ./ogmem.yaml`；`ogmem stop local` |
| `ogmem logs` | 跟踪指定服务日志（`ogmem`、`agfs`、`openclaw`） | `ogmem logs --service ogmem -f` |
| `ogmem skill` | 检查已发布/候选 Agent Skills 并同步到本地目录 | `ogmem skill list`；`ogmem skill candidates --state held`；`ogmem skill sync --dry-run` |
| `ogmem bot worker` | 运行 memoryBot 后台任务与定时计划执行器 | `ogmem bot worker -c /etc/ogmemory/ogmem.yaml` |
| `ogmem bot backup` | 导出、校验与释放 memoryBot 共享文件 SHA-256 备份清单 | `ogmem bot backup export\|verify\|release -c ./ogmem.yaml --manifest ./files.json` |
| `ogmem migration` | 维护窗口内启动离线记忆导入导出页面与 API | `ogmem migration --config ./ogmem.yaml --workspace /var/lib/ogmem-mig --maintenance-confirmed` |

### 1.2 标准生产 Compose 生命周期（`deploy/compose/deploy.sh`）

在包含 `compose.yaml` 的部署目录执行（详情见 [Compose 部署指南](../../deploy/compose/README_zh.md)）：

```bash
bash deploy/compose/deploy.sh status   # 检查容器健康与端口
bash deploy/compose/deploy.sh logs     # 查看实例日志
bash deploy/compose/deploy.sh stop     # 停止容器（保留宿主机数据）
bash deploy/compose/deploy.sh start    # 启动或在修改 .env/YAML 后重建容器
bash deploy/compose/deploy.sh down     # 移除容器和网络（保留宿主机数据）
```

> **运维注意**：
> - 修改 `.env` 或挂载 YAML 后必须执行 `deploy.sh start`（或 `docker compose up -d`）以重建容器；`docker restart` 不会更新容器环境变量。
> - `deploy.sh` 通过目录文件锁（`.ogmemory-deploy.lock`）与 Docker 项目互斥锁（`ogmemory-deploy-guard-<project>`）避免并发变更；异常断电遗留锁时，须先确认无在途部署再按确切容器 ID 清理。

### 1.3 SQL 后端多 Worker 生产启动

当 `storage.backend: sql` 且需要更高并发吞吐时，可直接使用 Gunicorn 多 Worker 启动（`server.gunicorn_config` 会在每个 Worker 启动时触发 `post_worker_init` 恢复持久化任务）：

```bash
export OGMEM_CONFIG=/etc/ogmemory/ogmem.yaml
gunicorn -c python:server.gunicorn_config -w 2 --threads 16 --timeout 900 -b 0.0.0.0:8090 server.app:app
```

> 若在 `storage.backend: agfs` 下开启了 `skills.sedimentation.enabled: true`，必须保持单进程（`-w 1` / `service.workers: 1`）。

---

## 2. 健康检查、可观测性与 AGFS CacheFS

### 2.1 健康检查端点

```bash
# HTTP 主服务健康检查（健康返回 HTTP 200，异常或降级返回 HTTP 503）
curl -i http://127.0.0.1:8090/api/v1/health

# 独立 HTTP AGFS 健康检查（如启用 AGFS）
curl -fsS http://127.0.0.1:1833/api/v1/health
```

`/api/v1/health` 返回的关键排查字段：
- `status`：`ok`（HTTP `200`）或 `degraded`/错误（HTTP `503`）。
- `storage_backend`、`sql`/`sql_dialect`（校验 `SELECT 1`）或 `agfs`/`agfs_transport`（校验根目录可读）。
- `lexical_provider`、`lexical`、`lexical_backfill`：若历史倒排回填存在排队、运行中、冷却失败或错误，`status` 会降级为 `degraded` 并返回 `503`。
- `vector_db`：使用 Milvus 时会执行实时有超时探测，断连或权限失效立即返回 `503`。
- `llm`：当前配置的模型名称。
- `skill_sedimentation`（启用时）：后台线程存活状态与待处理租户积压（`scheduler_backlog`）。

### 2.2 运营统计与会话管理端点

| 端点 | 方法 | 用途 | 示例 |
| --- | --- | --- | --- |
| `/api/v1/token_stats` | `GET` / `POST` | 查询累计 LLM 与 Embedding Token 消耗；`POST {"reset": true}` 返回当前快照并清零计数器 | `curl -fsS http://127.0.0.1:8090/api/v1/token_stats` |
| `/api/v1/stats/tool-usage` | `GET` | 查询内部工具调用聚合统计（兼容旧别名 `/stats/tool-usage`） | `curl -fsS http://127.0.0.1:8090/api/v1/stats/tool-usage` |
| `/api/v1/session_working_set` | `GET` / `POST` | 查看按最近访问时间排序的活跃会话工作集 | `curl -fsS http://127.0.0.1:8090/api/v1/session_working_set` |
| `/api/v1/evict_idle_sessions` | `POST` | 按 `maxIdleSeconds` 主动淘汰空闲会话，释放内存 | `curl -fsS -X POST -H 'Content-Type: application/json' -d '{"maxIdleSeconds": 3600}' http://127.0.0.1:8090/api/v1/evict_idle_sessions` |

> **超时预算提醒**：`POST /api/v1/prepare_compaction` 当前在 HTTP Worker 内同步执行本轮增量抽取。大上下文或慢模型会占用请求线程，生产环境应确保 Gunicorn `--timeout`（默认 `900s`）与上游反代超时足够，并优先让 OpenClaw 启用两阶段 compact。

### 2.3 Memory Viewer 与 memoryBot 前台

管理界面由同一 `:8090` HTTP 服务提供（详见 [Memory Viewer 使用指南](../features.md#memory-viewer-使用指南)）：
- 记忆浏览、语义检索、监控面板与任务重试：`http://<host>:8090/memory-viewer/`
- memoryBot 交互前台：`http://<host>:8090/memory-viewer/#bot` 或 `http://<host>:8090/bot`

当服务仅监听 `127.0.0.1` 时，推荐通过 SSH 隧道安全访问：

```bash
ssh -N -L 18090:127.0.0.1:8090 <user>@<server-ip>
# 本地浏览器打开 http://127.0.0.1:18090/memory-viewer/
```

### 2.4 AGFS CacheFS 监控与快速回滚

AGFS CacheFS 默认关闭，适用于单 AGFS 实例独占写入的 LocalFS、S3FS 或 SQLite 版 SQLFS，后端支持 Redis（跨主机须使用 `rediss://`）或可信 C `DynamicProvider`。详细配置与使用见 [特性使用指南（CacheFS）](../features.md) 与 [系统设计文档](../architecture/README_zh.md)。

**实时状态监控**：

```bash
curl -fsS http://127.0.0.1:1833/api/v1/cachefs/stats
```

返回按挂载路径分组的计数器：
- `Hits` / `Misses` / `Fills` / `Coalesced`：常规小文件完整读取命中、回源填充与并发回源合并次数。
- `Bypasses`：锁文件、lease/claim、暂存/工作态及范围读取等自动绕过缓存的次数（正常现象）。
- `Failures` / `Epochs`：缓存后端故障次数与命名空间代次切换次数。Redis 不可用时 CacheFS 自动 fail-open 回源并每秒执行有界探测，恢复后自动递增 epoch 切回缓存，**无需对 Redis 执行 `FLUSHDB`**。

**零数据风险回滚**：
1. 将传入 `agfs-server -c` 的配置文件中 `cachefs.enabled` 改回 `false`。
2. 重启 `agfs-server`。底层持久化存储格式完全不变，也不会清空共享 Redis。

---

## 3. 安全加固

### 3.1 RBAC 密钥生命周期与审计

开启 `auth.role_control_enabled: true` 后（初始化步骤见 [部署与运维总览](README_zh.md#5-多租户-rbac-5-步初始化流程)）：
- **最小权限分发**：`root_api_key` 仅保留给平台运维（建租户与离线迁移）；日常租户管理使用账户 Admin Key，终端应用与用户仅使用专属 User Key。
- **常用管理接口**（携带 `X-API-Key`，涉及密钥的接口均返回 `Cache-Control: no-store`）：

| 操作 | 方法与路径 | 说明 |
| --- | --- | --- |
| 轮换用户密钥 | `POST /api/v1/admin/accounts/<account_id>/users/<user_id>/key` | 立即签发新密钥并使旧密钥失效，记入审计日志 |
| 查看成员密钥 | `POST /api/v1/admin/accounts/<account_id>/users/<user_id>/key/reveal` | 管理员找回活跃密钥，操作写入审计日志 |
| 调整用户角色 | `PATCH /api/v1/admin/accounts/<account_id>/users/<user_id>/role` | 请求体 `{"role": "admin"\|"user"}`，保留至少一名管理员 |
| 查询角色清单 | `GET /api/v1/admin/accounts/<account_id>/roles` | 巡检租户内所有用户的权限级别 |
| 查询审计日志 | `GET /api/v1/admin/accounts/<account_id>/audit-logs` | 查看账户、用户、密钥轮换/查看、Agent 变更的完整审计记录（单条查 `/audit-logs/<log_id>`） |

- **外部密钥库集成**：生产环境建议使用 `llm.api_key_command` 与 `embedding.api_key_command`（须为代码内置白名单允许的绝对路径 CLI，如 1Password `op`），避免在 YAML 中落盘明文模型密钥；所有 `.env`、`secrets.env` 与 YAML 文件统一设为 `chmod 600`。

### 3.2 IP 白名单与 TLS 反向代理

在 `ogmem.yaml`（或环境变量 `OG_HTTP_IP_ALLOWLIST` / `OG_HTTP_IP_ALLOWLIST_TRUST_PROXY` / `OG_HTTP_TRUSTED_PROXIES`）配置来源限制：

```yaml
service:
  http_ip_allowlist:
    - "127.0.0.1"
    - "10.0.0.0/8"
  http_ip_allowlist_trust_proxy: true
  http_trusted_proxies:
    - "127.0.0.1"
```

仅当直连 `REMOTE_ADDR` 命中 `http_trusted_proxies` 时，服务端才采信 `X-Forwarded-For` / `X-Real-IP`。

Nginx TLS 反向代理参考片段：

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
        proxy_buffering off;   # 保障 SSE 与 memoryBot 事件流实时推送
    }
}
```

### 3.3 MCP 与主机最小权限加固

- **MCP Host 与工具集限制**：始终在 `mcp.allowed_hosts`（`OGMEM_MCP_ALLOWED_HOSTS`）显式声明允许的域名/IP，并按需配置 `mcp.allowed_origins`；遵循最小权限默认保持 `mcp.default_toolset: read-only`、`mcp.enable_delete_tools: false` 与 `mcp.max_sse_connections: 64`。使用 SSE 传输时，必须启用 `OG_ROLE_CONTROL_ENABLED=true` 并配置 `OG_ROOT_API_KEY` 或 `OG_ADMIN_API_KEYS`。
- **非 root 与隔离端口**：容器保持 `USER ogmem` / `node` 运行，宿主机卷目录使用 `chown` 赋权容器 UID 及 `chmod 750`；通过云安全组或宿主机防火墙严格封禁外部对 AGFS（`:1833`）、数据库（`:5432`/`:15432`）与 Milvus（`:19530`）端口的访问。

---

## 4. 备份与恢复

### 4.1 SQL 数据库备份与恢复

**openGauss**：

```bash
# 逻辑备份（custom 格式）
gs_dump -U gaussdb -h 127.0.0.1 -p 15432 -F c -f "ogmemory_$(date +%F).dump" ogmemory

# 恢复到预先创建的 PG 兼容空库
gsql -U gaussdb -h 127.0.0.1 -p 15432 -d postgres \
  -c "CREATE DATABASE ogmemory_restore TEMPLATE template0 ENCODING 'UTF8' DBCOMPATIBILITY 'PG';"
gs_restore -U gaussdb -h 127.0.0.1 -p 15432 -d ogmemory_restore "ogmemory_$(date +%F).dump"
```

**PostgreSQL**：

```bash
pg_dump -Fc -U ogmem -h 127.0.0.1 -p 5432 -d ogmemory -f "ogmemory_$(date +%F).dump"
pg_restore -U ogmem -h 127.0.0.1 -p 5432 -d ogmemory_restore "ogmemory_$(date +%F).dump"
```

### 4.2 AGFS 一致性快照

当采用 AGFS 保存记忆正文时，**切勿只备份数据库而不备份 AGFS 目录**，否则正文与向量/控制面索引会失步：

1. 停止业务写入与索引进程（Compose 实例执行 `bash deploy/compose/deploy.sh stop`）。
2. 在同一时间点打包 AGFS 数据目录（如 `data/<project>/agfs`）、openGauss 备份、私有 `secrets.env` 与 `ogmemory.yaml`。
3. 恢复完成后再执行 `start` 启动服务。

### 4.3 memoryBot 共享文件 SHA-256 备份清单

使用 `ogmem bot backup` 为数据库记录与 AGFS/S3 共享文件建立同一时间点的完整性校验（详见 [memoryBot 长期记忆助手](../features.md#memorybot-长期记忆助手)）：

```bash
# 1. 停止写入并停止 ogmem bot worker，等待在途任务落盘
# 2. 按租户导出备份清单（自动记录文件大小与 SHA-256 摘要并施加保留保护）
ogmem bot backup export \
  -c /etc/ogmemory/ogmem.yaml \
  --account-id acct-acme \
  --backup-id bkp-001 \
  --retain-days 90 \
  --manifest /srv/backups/acct-acme-files.json

# 3. 同步完成 openGauss/PostgreSQL 数据库备份与 AGFS 共享卷/对象存储快照

# 4. 恢复到目标环境后，在启动 bot worker 前校验清单（确认输出 verified=true）
ogmem bot backup verify \
  -c /etc/ogmemory/restored.yaml \
  --manifest /srv/backups/acct-acme-files.json

# 5. 备份保留期满后，解除清单对应的文件保护
ogmem bot backup release \
  -c /etc/ogmemory/ogmem.yaml \
  --manifest /srv/backups/acct-acme-files.json
```

### 4.4 跨机器或跨存储后端迁移

需在不同主机之间迁移，或在 AGFS 与 SQL 之间转换存储后端、更换 Embedding 模型时，请使用维护窗口离线迁移工具，见 [记忆导入导出操作说明](memory-migration.md)。

---

## 5. 版本升级与向量索引维护

### 5.1 `standalone-no-agfs` 与 `standalone-agfs` 升级兼容

自 Standalone 默认镜像移除 Go/AGFS 阶段后（详见 [Standalone 升级与向量回填说明](../../deploy/README.standalone-upgrade.md)）：

- **已有 SQL 部署**：直接使用默认目标 `standalone-no-agfs` 升级，无需改动存储配置。
- **已有 AGFS 部署**：
  1. 停止写入，备份原 YAML、环境变量与宿主机 `/data/agfs` 目录。
  2. 构建时**必须显式指定 `--target standalone-agfs`**（`deploy/docker-compose.yml` 用户在 `deploy/.env` 中设置 `OGMEM_BUILD_TARGET=standalone-agfs`）。
  3. 保持原有 `/data/agfs` 卷挂载与 `agfs.mount_prefix` 不变。
  4. **切勿为了升级直接把 `storage.backend` 从 `agfs` 改为 `sql`**：这不会迁移数据，会导致旧记忆不可见；转换后端须执行 [离线记忆迁移](memory-migration.md)。
  5. 升级后检查 `/api/v1/health` 的 `agfs_transport`，读取一条旧记忆并写入一条测试记忆，重启容器后确认两者均持久化可读。

### 5.2 旧向量表一次性回填与去重压缩（`scripts/migrate_vector_index.py`）

向量索引构造函数已不再在启动时扫描并回填历史行（避免百万级数据启动卡顿）。对于早于显式 `account_id`/`owner_space`/`node_uri`/`node_id` 列的历史表，请在维护窗口执行一次性回填脚本（全量操作可能持锁并产生较多 WAL，切勿在业务高峰运行）：

```bash
# 1. 停止写入并备份向量数据库
# 2. 通过环境变量传入 DSN（不要把密码写在命令行参数中）
export VECTOR_DB_DSN='host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=CHANGE_ME'

# 3. 一次性历史列回填（成功后写入 ogmem_vector_migrations；重复运行幂等跳过）
python3 scripts/migrate_vector_index.py \
  --table vector_index \
  --dimension 1536 \
  --dialect opengauss

# 4. 可选：清理 metadata JSONB 中残留的重复向量副本，回收存储空间
python3 scripts/migrate_vector_index.py \
  --table vector_index \
  --dimension 1536 \
  --dialect opengauss \
  --trim-duplicate-embeddings
```

> 在容器内执行时，脚本路径为 `/opt/ogmem/scripts/migrate_vector_index.py`。

### 5.3 更换 Embedding 模型或维度

已有实例**禁止直接原地更改** `embedding.model` 或 `vector_db.dimension`（会导致向量空间失真或维度写入报错）。正确做法是新建目标实例并通过 [记忆导入导出操作说明](memory-migration.md) 在目标端按新模型重新生成向量索引。

---

## 6. HTTP 状态码与运行故障排查矩阵

| 状态码 / 现象 | 常见原因 | 排查与解决方法 |
| --- | --- | --- |
| **HTTP `400`** | 请求体非 JSON 对象、参数校验失败或 Embedding 维度与表不一致 | 核对请求字段与 `vector_db.dimension`，检查模型实际输出维度 |
| **HTTP `401`** | 开启 RBAC 后缺少或错误传入 `X-API-Key` / `Authorization: Bearer` | 确认携带对应用户/管理员的 oGMemory API Key（非模型 API Key） |
| **HTTP `403`** | 跨租户访问、来源 IP 未命中 `http_ip_allowlist`、写/删工具关闭或非 Agent 所有者操作 | 检查租户/用户/Agent 归属、审计日志及 `service.http_ip_allowlist` |
| **HTTP `404`** | URI、会话、技能或工件不存在，或当前身份无可见权限 | 核对 `accountId`/`userId`/`agentId` 作用域与资源路径 |
| **HTTP `409`** | 同一会话并发写入/压缩（`session_operation_in_progress`，可重试）或乐观锁修订版本冲突 | 遵循客户端退避重试，更新前重新读取最新 `revision` |
| **HTTP `413`** | 请求体超出 `mcp.max_request_bytes` 或上传大小限制 | 拆分请求或调大对应上传/请求上限 |
| **HTTP `429`** | `OperatorService` 并发繁忙或上游 LLM/Embedding 限流 | 调低 `OGMEM_EMBED_MAX_CONCURRENCY`（如 `4`）并配置客户端退避重试 |
| **HTTP `503`** | 1) RBAC 未开启时调用 `/api/v1/admin/*`；2) `knowledge_base.mode: local` 下调用文档接口；3) Milvus 断连或倒排历史回填 `degraded`；4) 身份并发锁忙（`retryable: true`） | 分别检查 `auth.role_control_enabled`、切换 `knowledge_base.mode: external`（RAGFlow）、查看 `/api/v1/health` 详情并恢复依赖 |
| openGauss 7.0.0-RC2 初始化报错（最低版本要求 RC3） | 在 RC2 上启用了 `retrieval.inverted_index.provider: opengauss_native` | RC2 上设 `provider: none` 与 `hybrid_enabled: false`，或升级至 openGauss 7.0.0-RC3 / 7.0.0 LTS（见 [配置参考](../OGMEMORY_ENV.md#主存储后端storage与-opengauss-版本兼容)） |
| 端口 `:8091` `Address already in use` | MCP、`server.management_app` 与 `ogmem migration` 默认共用 `8091` | 按 [端口规划表](README_zh.md#4-端口规划与-8091-冲突表) 分配独立端口；迁移前先停止业务服务 |
| `prepare_compaction` 超时或网关返回 `504` | 大上下文同步抽取耗时长，超过反代或 Gunicorn 超时 | 提高反代 `proxy_read_timeout` 与 `OGMEM_GUNICORN_TIMEOUT`（如 `900s`），增加 Gunicorn 线程数 |
| 写入成功但跨会话检索不到记忆 | `IndexService` 未运行、Embedding 报错或写入/读取身份不一致 | 检查 `IndexService` 日志与 `/api/v1/health`，核对写入与查询的 `accountId`/`userId`/`agentId` |

---

## 相关文档

- [部署与运维总览](README_zh.md)
- [Docker 镜像构建与部署指南](docker_deployment_guide.md)
- [记忆导入导出操作说明](memory-migration.md)
- [配置参考](../OGMEMORY_ENV.md)
- [Memory Viewer 使用指南](../features.md#memory-viewer-使用指南)
- [系统设计文档（含 CacheFS 与离线迁移架构）](../architecture/README_zh.md)
- [Standalone 升级与向量回填说明](../../deploy/README.standalone-upgrade.md)
