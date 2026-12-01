# 团队共享空间与 memoryBot 架构设计

[架构设计总览](README_zh.md) · [文档中心](../README_zh.md)

本文描述 oGMemory 的协作与工作台层架构，包括 **团队共享空间（Team Shared Spaces）**、**Memory Viewer 可视化工作台与端口边界**，以及 **memoryBot 长期记忆助手的多实例运行时架构**。界面操作与体验步骤见 [特性与用户使用指南](../features.md)。

---

## 1. 团队共享空间架构

团队共享空间（`service/space_lifecycle.py`、`server/space_*`、`fs/agfs_adapter/space_bridge.py`）支持团队成员在严格隐私边界内将个人或 Agent 记忆受控共享与规则综合。

### 1.1 SQL 控制面与双正文存储

- **SQL 控制面**：openGauss / PostgreSQL 保存团队空间定义、成员角色（团队管理员 / 成员）、来源贡献声明（`identity + categories`）、自然语言综合规则、后台综合任务队列及条目级读 ACL。
- **SQL / AGFS 双正文后端**：记忆正文既可直接存储在 SQL 中，也可存储在 AGFS 中；兼容 openGauss 7.0.0-RC2（禁用原生 BM25）及 RC3 / 7.0.0 LTS。

### 1.2 事务外规则综合与确定性隐私脱敏

- **事务外 LLM 调用**：授权来源发生变更时，后台综合 Worker 将所有 LLM 综合调用置于**数据库事务之外**执行，消除长事务锁竞争，生成结果校验通过后再短事务提交发布。
- **发布前确定性脱敏（`server/space_privacy.py`）**：综合产出在写入发布前必经确定性正则与自定义词表脱敏，统一将邮箱替换为 `[邮箱]`、手机号替换为 `[手机号]`、身份证号替换为 `[身份证号]`，并将团队配置的 `redact_terms` 替换为 `[已遮蔽]`。

### 1.3 条目级读 ACL、8 路并发读与签名游标

- **条目级可见性**：每条团队记忆可继承空间全员可见，或收窄至指定成员列表。
- **AGFS 8 路并发授权读**：当团队记忆正文位于 AGFS 时，`space_bridge.py` 通过 `ThreadPoolExecutor(max_workers=8)` 并发执行已授权正文读取，降低大列表与检索组装延迟。
- **检索与安全分页**：支持关键词、语义与混合检索，分页游标使用 `OGMEM_SPACE_CURSOR_SECRET` 签名校验防篡改。

---

## 2. Memory Viewer 工作台与端口安全边界

Memory Viewer 为零构建静态单页应用（`server/memory_viewer_static/`），由 HTTP 服务挂载于 `/memory-viewer/`，统一提供记忆目录树（L0/L1/L2）、混合检索、多租户与用户管理、知识库、团队共享空间、场景记忆、后台任务、模型用量及 memoryBot 入口。

视觉样式以 `server/memory_viewer_static/theme.css` 与 `styles.css` 为运行时唯一 token 来源，共享浅/深色主题与侧栏导航布局（团队空间工作台样式定义在 `#spaces-view` 命名空间下）。

### 服务端口与网络隔离边界

| 入口进程 | 默认端口 | 承载路由与暴露建议 |
| --- | --- | --- |
| `server/app.py`（公共 HTTP API） | `8090`（`service.http_port`） | `/api/v1/*`、`/memory-viewer/`、`/api/v1/bot/*` |
| `server/management_app.py`（管理网关） | `8091` | 通过 `DispatcherMiddleware` 叠加挂载 `/management/*`（团队空间管理）；仅对管理网段或经反向代理鉴权暴露 |
| `ogmem mcp --transport streamable-http` | `8091`（`mcp.port`） | 独立 Streamable HTTP / SSE MCP 入口（`/mcp`）；与管理网关同机部署时须分配独立端口 |
| `ogmem migration`（离线迁移台） | `8091` | 仅维护窗口启用，不启动业务 Worker |

---

## 3. memoryBot 系统架构

memoryBot（`memorybot/`）是内置于 oGMemory 的长期记忆助手，负责跨会话文档资料问答、模板化长文生成、定时任务与显式记忆维护。

### 3.1 总体分层架构

![memoryBot 总体分层架构](../assets/memorybot/software-architecture.svg)

- **双存储模式支持**：
  - 业务状态、会话、任务队列、租约、SSE 事件日志与定时计划统一通过 `storage.connection_string` 持久化在 SQL 数据库（openGauss / PostgreSQL）中。
  - 长期记忆正文同时兼容 **`storage.backend: sql`** 与 **`storage.backend: agfs` + `vector_db`** 两种模式；上传资料与生成工件通过 `bot.files`（本地目录或 AGFS HTTP）受控存储。

### 3.2 任务运行时与 Agent 执行循环

![memoryBot Agent 执行循环与任务接续](../assets/memorybot/agent-loop.svg)

- **HTTP / Worker 解耦**：HTTP 服务（`/api/v1/bot/*`）负责鉴权、`Idempotency-Key` 幂等受理与任务入队；独立 `ogmem bot worker` 进程通过数据库租约领取并执行长耗时任务（受 `worker_concurrency`、`cluster_concurrency`、`tenant_concurrency` 三级并发限额约束），支持多实例水平扩展与异常接管。
- **持久 SSE 与 `410` 快照恢复**：`GET /api/v1/bot/tasks/{task_id}/events` 基于持久化事件序号流式推送进度；断线重连携带 `Last-Event-ID: {task_id}:{event_seq}`（或 `?after=<seq>`）。若游标超出 `event_retention_days`（默认 7 天），返回 HTTP `410 EVENT_CURSOR_EXPIRED` 并附 `snapshot_url` 与 `last_event_seq`，客户端拉取任务快照即可无缝续接。

### 3.3 存储部署与备份校验

![memoryBot 存储与部署拓扑](../assets/memorybot/deployment.svg)

### 3.4 用户交互链路与待确认恢复

![memoryBot 用户交互与状态流转](../assets/memorybot/user-flow.svg)

- **不确定副作用保护**：外部写入或记忆提交结果不确定时任务进入 `waiting_confirmation`（并记录 `pending_memory_confirmations`），由调用方通过 `POST /api/v1/bot/tasks/{task_id}/confirm` 显式选择 `recheck` 或 `cancel`。
- **备份清单与完整性校验**：维护停写窗口内通过 `ogmem bot backup export` 导出租户文件清单（记录文件大小、SHA-256 摘要并加保留保护），同步备份 SQL 与文件卷，恢复后由 `ogmem bot backup verify` 校验全部对象一致后再启动 Worker。

### 3.5 专用会话身份与读取范围架构

memoryBot 通过独立身份绑定表与显式范围白名单实现用户/Agent 记忆归属解耦及整库知识库授权：

- **专用身份表 `bot_identity`（共享 SQL 存储）**：按 `(account_id, binding_id)` 主键与 `(account_id, agent_id)` 唯一约束记录执行用户（`user_id`、`user_created_at`）、专用 Agent、状态机（`provisioning` / `ready` / `action_required`）、默认范围（`default_scope` JSONB）、幂等操作号（`operation_id`、`request_digest`）、配置者审计（`configured_by`）及并发 `revision`。默认身份通过 `(account_id, user_id, user_created_at) WHERE is_default` 部分唯一索引保证单用户唯一；注册分步持久化，中断后可凭原幂等键与预留 `agent_id` 安全续作。
- **控制面与会话扩展**：`cp_agents`（及 AGFS `accounts/{account_id}/_system/agents.json`）扩展 `purpose="memorybot"`、`provisioning_operation_id`、`display_name`、`description`；`bot_session` 记录 `binding_id` 与创建期快照 `scope`（`memory_owners` 与 `knowledge_base_ids` 各最多 100 项，修改默认范围仅影响后续新会话，历史会话保持原绑定）。
- **统一读取策略与写边界**：有效读取集合严格取交集 `执行用户原生授权 ∩ 会话选定 memory_owners ∩ 模板声明范围`，在检索、上下文组装、SQL/AGFS 目录枚举与工具调用前统一生效；知识库按库 ID 选择并在每次取材时实时核对当前用户权限（库内新索引文档动态生效）。写入目标限定在当前执行用户空间与专用 Agent 空间，其他勾选 Agent 仅作只读来源。
- **管理员委托执行**：`ROOT` 与租户 `ADMIN` 可通过请求头 `X-Bot-Account-ID` / `X-Bot-User-ID` 指定目标执行用户；请求入口将连接凭据解析为 `g.bot_actor`，校验管理权限与目标用户有效状态后构造真实执行上下文 `g.bot_ctx`，并对操作者与执行用户分别审计。
