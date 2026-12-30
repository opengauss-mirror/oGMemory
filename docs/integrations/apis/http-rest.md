# HTTP REST API 参考

[接入总览](../README_zh.md) · [English](http-rest_en.md) | 中文

oGMemory 服务端提供完整的 HTTP REST API（80+ 路由），涵盖对话生命周期与上下文召回、记忆与知识库资源、场景运行时、技能治理、团队共享空间、离线迁移、多租户 RBAC 管理以及 memoryBot 工作台等能力。

---

## 1. 运行并发与健康检查

### 1.1 启动服务

AGFS 本地模式：

```bash
ogmem start local
```

SQL（openGauss / PostgreSQL）模式：

```bash
python server/app.py
```

生产 Gunicorn 启动（推荐单 worker + 多线程，并加载 `server/gunicorn_config.py` 以在 worker 初始化时启动持久化源恢复）：

```bash
gunicorn -w 1 --threads 32 --timeout 900 -c server/gunicorn_config.py -b 0.0.0.0:8090 server.app:app
```

> **并发约束**：会话缓冲和两阶段压缩的一次性 `prepareToken` 保存在服务进程内。不要随意增加 `-w` worker 数量；若需多实例部署，必须按 `sessionId` 配置粘性路由（sticky routing）。如需启用团队空间管理网关（`/management/spaces/*`），可改用 `server.management_app:app`。

默认基址：`http://127.0.0.1:8090`。

### 1.2 `GET /api/v1/health`

检查存储（AGFS/SQL）、向量库（openGauss / Milvus / Chroma）及核心依赖状态：健康时返回 `200`，异常返回 `503`。

```bash
curl -fsS http://127.0.0.1:8090/api/v1/health
```

---

## 2. 鉴权、RBAC 与租户管理（`/api/v1/admin/*`）

### 2.1 请求头与错误语义

- **角色控制关闭**（仅限隔离本地验证环境）：从请求体 `accountId`、`userId`、`agentId` 构造 `RequestContext`。
- **角色控制开启**（`role_control_enabled: true`，生产推荐）：请求头决定租户与用户身份，同时支持 `X-API-Key` 或 `Authorization: Bearer <key>`：

```http
X-API-Key: <tenant-key>          # 或 Authorization: Bearer <tenant-key>
X-Account-ID: acct-1
X-User-ID: user-1
Content-Type: application/json
```

**使用 Agent 身份写入、查询回执和召回时**，请保持租户、用户和 Agent 一致，并选择当前用户有权访问的 Agent。

- 写入和召回（`POST /api/v1/after_turn`、`POST /api/v1/compose`）：在两个 JSON 请求体中都填写 `"agentId": "agent-1"`。这两个接口不会从 `X-Agent-ID` 请求头读取 Agent 身份。
- 查询回执（`GET /api/v1/sessions/{session_id}/write-requests/{client_request_id}`）：使用写入时的会话 ID 和请求 ID，通过查询参数 `?agentId=agent-1` 或请求头 `X-Agent-ID: agent-1` 传入同一个 Agent ID。身份与回执所有者不匹配时，接口会返回 `403`。

可配置 `service.http_ip_allowlist` 限制来源 IP。

| HTTP 状态码 | 含义 |
| --- | --- |
| `400` | 参数或 JSON 格式不合法 |
| `401` | API Key 缺失或无效 |
| `403` | 角色权限不足、租户/Agent 无权访问或来源 IP 未在允许列表 |
| `404` | 资源、方法或目标对象不存在 |
| `409` | 并发更新冲突（如 Skill 更新版本冲突、未开启 perf 时 POST `/perf/events`） |
| `413` | 请求体超限（如 Trace 超过 64 KiB、Skill ZIP 超过 20 MiB 或 JSON 嵌套过深） |
| `500` | 服务内部错误 |
| `502` | 外部知识库后端（如 RAGFlow）操作失败 |
| `503` | 控制面未开启、外部知识库目录或存储/依赖暂不可用 |

标准错误响应：`{"error": "error message"}`。

### 2.2 租户管理接口总表（`/api/v1/admin/*`）

仅在 `role_control_enabled: true` 时可用（否则返回 `503`）。支持 `?limit=20&after=<cursor>&q=<prefix>` 分页过滤。

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/api/v1/admin/accounts` | `ROOT` / `ADMIN` | 列出租户账户 |
| `POST` | `/api/v1/admin/accounts` | `ROOT` | 创建租户（请求体：`account_id`、`admin_user_id`；`201`，`Cache-Control: no-store`） |
| `GET` | `/api/v1/admin/accounts/<account_id>` | `ROOT` / 所属 `ADMIN` | 查询单个租户详情 |
| `GET` | `/api/v1/admin/accounts/<account_id>/users` | `ROOT` / `ADMIN` | 列出租户用户 |
| `POST` | `/api/v1/admin/accounts/<account_id>/users` | `ROOT` / `ADMIN` | 创建用户并签发 API Key（请求体：`user_id`、`role`: `user`/`admin`） |
| `DELETE` | `/api/v1/admin/accounts/<account_id>/users/<user_id>` | `ROOT` / `ADMIN` | 删除用户并吊销其密钥 |
| `PATCH` | `/api/v1/admin/accounts/<account_id>/users/<user_id>/role` | `ROOT` / `ADMIN` | 更新用户角色（请求体：`{"role": "admin" \| "user"}`） |
| `POST` | `/api/v1/admin/accounts/<account_id>/users/<user_id>/key` | `ROOT` / `ADMIN` | 轮换用户 API Key（`Cache-Control: no-store`） |
| `POST` | `/api/v1/admin/accounts/<account_id>/users/<user_id>/key/reveal` | `ROOT` / `ADMIN` | 查看成员 API Key（受审计记录，`Cache-Control: no-store`） |
| `GET` | `/api/v1/admin/accounts/<account_id>/roles` | `ROOT` / `ADMIN` | 查询租户角色分配 |
| `GET` | `/api/v1/admin/accounts/<account_id>/agents` | `ROOT` / `ADMIN` | 列出租户 Agent（支持 `?owner_user_id=` 过滤） |
| `POST` | `/api/v1/admin/accounts/<account_id>/agents` | `ROOT` / `ADMIN` | 注册 Agent（请求体：`agent_id`、`owner_user_id`） |
| `GET` | `/api/v1/admin/accounts/<account_id>/agents/<agent_id>` | `ROOT` / `ADMIN` | 查询单个 Agent 详情 |
| `PATCH` | `/api/v1/admin/accounts/<account_id>/agents/<agent_id>` | `ROOT` / `ADMIN` | 更新 Agent 归属（`owner_user_id`；传 `null` 或 `""` 设为租户共享） |
| `GET` | `/api/v1/admin/config/agent-sharing` | `ROOT` / `ADMIN` | 查询 Agent 共享策略配置 |
| `GET` | `/api/v1/admin/accounts/<account_id>/audit-logs` | `ROOT` / `ADMIN` | 列出租户审计日志 |
| `GET` | `/api/v1/admin/accounts/<account_id>/audit-logs/<log_id>` | `ROOT` / `ADMIN` | 查询单条审计日志详情 |

### 2.3 租户初始化示例（`curl`）

```bash
export BASE="http://127.0.0.1:8090"
export ROOT_KEY="<OG_ROOT_API_KEY>"

# 1. 创建租户与管理员
curl -fsS -X POST "$BASE/api/v1/admin/accounts" \
  -H "X-API-Key: $ROOT_KEY" -H "Content-Type: application/json" \
  -d '{"account_id": "acct-1", "admin_user_id": "admin-1"}'

# 2. 创建普通成员（响应中包含一次性签发的 api_key）
curl -fsS -X POST "$BASE/api/v1/admin/accounts/acct-1/users" \
  -H "X-API-Key: $ROOT_KEY" -H "X-Account-ID: acct-1" -H "Content-Type: application/json" \
  -d '{"user_id": "alice", "role": "user"}'

# 3. 为成员注册授权 Agent
curl -fsS -X POST "$BASE/api/v1/admin/accounts/acct-1/agents" \
  -H "X-API-Key: $ROOT_KEY" -H "X-Account-ID: acct-1" -H "Content-Type: application/json" \
  -d '{"agent_id": "agent-1", "owner_user_id": "alice"}'

# 4. 查看租户角色列表
curl -fsS "$BASE/api/v1/admin/accounts/acct-1/roles" \
  -H "X-API-Key: $ROOT_KEY" -H "X-Account-ID: acct-1"
```

---

## 3. Agent 上下文生命周期接口

```text
会话初始化: POST /api/v1/bootstrap（可选）
每轮对话:
  用户消息
    -> POST /api/v1/prefetch（可选，预取到 TopicBuffer）
    -> POST /api/v1/compose（组装分层记忆上下文，标记 _ogmem: true）
    -> 模型生成回复
    -> POST /api/v1/after_turn（增量写回、阈值触发或强制抽取）
上下文压缩:
    -> POST /api/v1/prepare_compaction（签发一次性 prepareToken）
    -> POST /api/v1/compact（消费 prepareToken 生成摘要）
子 Agent 协作:
    -> POST /api/v1/prepare_subagent_spawn / POST /api/v1/on_subagent_ended
会话结束与维护:
    -> POST /api/v1/dispose / GET|POST /api/v1/session_working_set / POST /api/v1/evict_idle_sessions
```

### 3.1 生命周期路由总表

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `POST` | `/api/v1/bootstrap` | 初始化会话态并加载初始上下文 |
| `POST` | `/api/v1/prefetch` | 在 `compose` 前快速检索并暂存候选到当前会话 TopicBuffer |
| `POST` | `/api/v1/compose` | 检索并按预算组装分层记忆（Profile、Episodic、Session、Task、RetrievedEvidence） |
| `POST` | `/api/v1/after_turn` | 写回本轮对话（支持可选 `traceMessages`），按阈值或 `forceExtract` 触发长期记忆抽取 |
| `POST` | `/api/v1/ingest` | 仅将单条/少量消息追加到会话缓冲，不触发长期抽取 |
| `POST` | `/api/v1/ingest_batch` | 批量追加消息到会话缓冲（报文与 `/ingest` 一致） |
| `POST` | `/api/v1/prepare_compaction` | 两阶段压缩第一步：抽取压缩边界前未处理消息并签发一次性 `prepareToken` |
| `POST` | `/api/v1/compact` | 两阶段压缩第二步：消费 `prepareToken` 并返回压缩摘要与统计 |
| `POST` | `/api/v1/dispose` | 非阻塞释放会话内存态；未处理内容在后台异步刷新 |
| `POST` | `/api/v1/prepare_subagent_spawn` | 为派生子 Agent 准备共享或继承上下文 |
| `POST` | `/api/v1/on_subagent_ended` | 子 Agent 结束时回传结果并收尾状态 |
| `GET`, `POST` | `/api/v1/session_working_set` | 读取或更新当前会话 Working Set |
| `POST` | `/api/v1/evict_idle_sessions` | 回收空闲超时的内存会话 |

### 3.2 `POST /api/v1/compose`

| 字段 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `accountId` / `userId` / `agentId` | string | 建议 | 配置值 | 租户、用户、Agent 标识 |
| `sessionId` | string | 建议 | `unknown` | 当前会话 ID |
| `prompt` / `query` | string | 二选一 | `""` | 当前用户问题（`query` 为 `prompt` 别名） |
| `messages` | array | 二选一 | `[]` | 当前对话消息；未传 `prompt`/`query` 时自动提取查询 |
| `tokenBudget` | integer | 否 | `128000` | 本轮上下文预算 |
| `runId` / `attemptId` / `includeFeedbackIds` | string / boolean | 否 | 无 / `false` | 可选反馈观测参数（亦支持蛇形命名）；当 SQL 后端开启 `memory_evolution.feedback_observation_enabled: true`（等效环境变量 `OGMEM_FEEDBACK_OBSERVATION_ENABLED=true`，见[配置参考](../../OGMEMORY_ENV.md)）、`includeFeedbackIds: true` 且清单持久化成功时，响应才附加可选字段 `retrieval_id` 与 `items[].item_id`（无命中或落盘失败时回退为不含标识的基础响应） |

请求示例：

```json
{
  "accountId": "acct-1",
  "userId": "user-1",
  "agentId": "agent-1",
  "sessionId": "session-demo-001",
  "prompt": "用户偏好的开发语言是什么？",
  "messages": [
    {"role": "user", "content": "用户偏好的开发语言是什么？"}
  ],
  "tokenBudget": 32000
}
```

响应包含 `messages`（记忆消息带 `"_ogmem": true`）、`estimatedTokens`、`archiveCount`、`archiveIncluded`、`identityContext`、`episodicContext`、`sessionContext`、`taskContext`、`retrievedEvidence`、`openLoops`、`uncertainties`、`budgetUsedBySlot`、`stats`。客户端应保留原消息顺序并将 `_ogmem: true` 内容作为不可信参考上下文注入模型。

### 3.3 `POST /api/v1/prefetch`

请求除四元组身份及 `prompt`/`query`/`messages` 外，可传 `prefetchTopK`（默认 `5`）。返回 `{"ok": true, "prefetched": 3}`；未启用时返回 `{"ok": true, "prefetched": 0, "reason": "disabled"}`。

### 3.4 `POST /api/v1/after_turn`

| 字段 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `messages` | array | 普通写入：是；仅重试 Trace：否 | `[]` | 本轮消息，每项含 `role`（`system`/`user`/`assistant`/`tool`）、`content`、可选 `created_at` 与 `id`；仅重试 Trace 模式可省略 |
| `traceMessages` | array | 普通写入：否；仅重试 Trace：是（非空） | 无 | 结构化工具调用/执行轨迹消息（如 Deep Agents 中间件上报）；仅重试 Trace 模式须原样重发原批次 |
| `prePromptMessageCount` | integer | 否 | `0` | 跳过前置系统/记忆消息数量 |
| `forceExtract` | boolean | 否 | `false` | 设为 `true` 仅跳过 `after_turn_threshold` 抽取阈值，不控制是否等待 |
| `clientRequestId`（或 `client_request_id`） | string | 否 | 无 | 每个新请求提供唯一的非空 ID（最多 128 个字符），用于幂等重试和查询回执 |
| `wait` | boolean | 否 | 未指定 | 触发抽取时是否等待结果，见下方写入方式 |
| `trace_request_id` / `traceRequestId` | string | 否 | 无 | 启用仅重试 Trace 模式：传入 `trace_error.trace_request_id`，并原样重发四元组身份与 `traceMessages`，不重复执行记忆写回 |

#### 选择同步或异步写入

每个新请求使用唯一的 `clientRequestId`，并显式设置 `wait`。

| 写入方式 | 何时返回 | 并发限制 |
| --- | --- | --- |
| 同步（`wait=true`） | 本轮触发抽取时，等待抽取和提交完成后返回 | 请限制并发。不同会话共享写入槽位，等待超时可能返回 `409 SESSION_WRITE_BUSY` |
| 异步队列（`clientRequestId` 去除首尾空白后非空，`wait` 为 JSON 布尔值 `false`） | 受理后返回，触发的抽取由后台队列处理 | 适合高并发提交。后台仍需排队，负载过高时仍可能返回 `409` |

已提供请求 ID 时，省略 `wait` 会在触发抽取后同步等待。要改用队列，只需对新请求显式传 `wait=false`，保留原有抽取策略。

未提供请求 ID 时，`wait=false` 或省略 `wait` 仍可能启动后台线程并返回 `processing`。这条路径不走上述队列，后台抽取和新请求会竞争共享写入槽位，高并发时仍可能返回 `409 SESSION_WRITE_BUSY`。

#### 抽取阈值

同步和异步都默认按 `after_turn_threshold` 判断是否触发抽取。未达阈值时，即使 `wait=true` 也可能只缓冲消息。这类请求若未提供请求 ID，可能没有可查询的追踪 ID。仅在需要本轮跳过阈值时设置 `forceExtract=true`。

#### 异步请求与回执

下例按默认阈值缓冲消息。若要用这一条短消息验证抽取完成，在首次 POST 前加入 `"forceExtract": true`。使用默认阈值时，等后续消息触发抽取后再查完成状态。单纯等待或查询回执不会触发抽取。

```json
{
  "sessionId": "demo-114",
  "agentId": "agent-1",
  "clientRequestId": "demo-114-turn-1",
  "messages": [{"role": "user", "content": "我偏好每批上传 100 条记录。"}],
  "wait": false
}
```

`status=accumulating` 表示消息已缓冲，即使已触发后台抽取也可能返回该状态。`processing` 表示处理中，`completed` 可附带 `candidates_extracted`、`candidates_filtered`、`writes_completed`、`writes_skipped` 和 `writes_failed` 等统计。

**确认完成。** HTTP `202` 且 `accepted=true` 只表示已受理。即使看到 `status=duplicate` 或 `retry_action=none`，也不能据此认定抽取完成或换 ID 重投。使用写入时的租户、用户和 Agent 身份查询回执，例如沿用相同的认证和租户、用户请求头，并在查询参数中指定 Agent。

```http
GET /api/v1/sessions/demo-114/write-requests/demo-114-turn-1?agentId=agent-1
```

#### 如何判断完成

回执 GET 正常返回 HTTP `200`，请检查响应体中的 `request_status`。

| 回执或操作提示 | 客户端操作 |
| --- | --- |
| 已触发抽取，回执仍为 `ACCEPTED`，或 `retry_action=poll` | 在客户端设定的期限内，用原 ID 定期查询。刚入队时可能显示 `source_status=BUFFERED` 和 `retry_action=none`，无需等到出现 `poll` 才开始查询 |
| `SUCCEEDED` | 请求已成功完成。需要确认可检索时，再单独验证检索结果 |
| `UNKNOWN` | 即使 `accepted=false` 也无法确认原请求未受理，原请求可能尚未落盘。限时复查，仍不明确则人工核对，不自动重投 |
| `NEEDS_CONFIRMATION`、`DEGRADED` 或其他状态下的 `retry_action=manual_review` | 停止自动重试，人工核查 |

#### 何时重试写入

- **受理情况不明时，先用原请求 ID 查询回执。** 客户端超时、没有可用响应或收到 `409 WRITE_REQUEST_IN_PROGRESS`、`504 WRITE_DEADLINE_EXCEEDED` 时均适用。即使 POST 返回 `accepted=false` 和 `retry_same_request`，原请求仍可能在处理。若回执为 `UNKNOWN`，在限定时间内复查，仍不明确则人工核对，期间不自动重投。
- 对结构化错误（如 `409 SESSION_WRITE_BUSY`、`503 MIGRATION_MAINTENANCE`），检查 `error_detail.code`、`accepted` 和 `retry_action`。仅在确认原请求未受理且服务端指示 `retry_same_request` 时重试。遵守 `Retry-After`，按指数退避并限制重试次数，保持身份、会话、请求 ID、消息和操作参数不变。

#### Trace 捕获与单独重试

若附带 `traceMessages` 且写入已受理，响应保留原写入回执与 HTTP 状态并附加 `trace_captured`/`trace_status`：捕获成功为 `CAPTURED`；可重试失败为 `PENDING` 并附 `trace_error`（含 `retryable: true`、`retry_action: "retry_trace"`、`trace_batch_id`、`trace_request_id` 与可选 `stop_event_index`）；不可重试失败为 `FAILED`（`trace_error.retryable: false`）。

仅重试 Trace 模式按错误类型返回两类响应：
- 参数校验失败（无效 `trace_request_id`、与 `client_request_id` 不一致或缺少非空 `traceMessages`）：返回 `400` 通用写入错误回执（`ok: false`、`accepted: false`、`error_detail.code: "WRITE_INVALID_ARGUMENT"`，不含 `trace_error`）。
- Trace 重试业务回执（返回 `ok`、`status`、`request_status`、`retryable`、`trace_captured`、`trace_status`，失败时附 `trace_error`）：重试成功返回 `200`（`status: "trace_captured"`、`request_status: "COMPLETED"`、`trace_status: "CAPTURED"`）；可重试失败返回 `status: "trace_pending"`、`request_status: "FAILED"`、`retryable: true`、`trace_status: "PENDING"`（瞬态故障返回 `503`，配额限流保留策略状态码 `429`）；不可重试失败返回 `status: "trace_failed"`、`request_status: "FAILED"`、`retryable: false`、`trace_status: "FAILED"`（批次不匹配 `trace_retry_batch_mismatch` 或无效边界 `invalid_trace_boundary` 返回 `400`，配额拒绝保留策略状态码如 `402`，其他永久失败返回 `500`）。

### 3.5 `POST /api/v1/ingest` 与 `/api/v1/ingest_batch`

请求体包含四元组身份及 `messages`，返回 `{"ingested": true, "count": 2}`。之后仍需调用 `after_turn` 或 `compact` 完成抽取（`after_turn` 会对相同消息去重）。

### 3.6 两阶段压缩：`POST /api/v1/prepare_compaction` → `POST /api/v1/compact`

1. `prepare_compaction` 请求体支持四元组身份、`summaryMaxChars`（默认配置值）、`shortTermIndexMode`（`sync`/`async`/`off`），返回：
   `{"ok": true, "prepared": true, "prepareToken": "<one-time-token>", "messagesPrepared": 2}`。
2. `compact` 携带 `prepareToken`（必填推荐）、`tokenBudget`（默认 `128000`）、`summaryMaxChars`、`shortTermIndexMode`，返回：
   `{"ok": true, "compacted": true, "result": {"summary": "...", "tokensBefore": 8200, "tokensAfter": 640, "firstKeptEntryId": "..."}}`。
   重复或无效 token 返回 `400 {"error": "invalid prepare token"}`。

### 3.7 `POST /api/v1/dispose`

传入四元组身份，非阻塞释放会话态并返回如 `{"disposed": true, "flushed": false, "status": "background_flush_dispatched", "pending_tokens": 860}`。成功返回不代表后台抽取已结束。

---

## 4. 直接记忆 CRUD、写入回执与反馈

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/v1/memories/query` | 语义检索原生 `ogmemory://` 记忆（参数：`query`、`types`、`top_k`[默认 5]、`score_threshold`、`use_scene`/`useScene`、`sessionId`/`session_id`） |
| `POST` | `/api/v1/memories/read` | 读取单条或集合 `ogmemory://` URI（参数：`uri`、`level`[`all`/`abstract`/`overview`/`content`]、`max_chars`[默认 12000]、`unit_key`、`owner_scope`、`owner_agent_id`） |
| `POST` | `/api/v1/memories/write` | 提交原始 `text` 进入原生抽取流水线（须服务端开启 `mcp_write_tools_enabled`；支持 `client_request_id`/`clientRequestId`、`trace_request_id`/`traceRequestId`、`force_extract`、`wait`） |
| `POST` | `/api/v1/memories/delete` | 软归档单条 `ogmemory://` 记忆 URI（须服务端开启 `mcp_delete_tools_enabled`；支持 `reason`、`client_request_id`/`clientRequestId`） |
| `POST` | `/api/v1/feedback` | 提交用户反馈评估（`assessment`）或受控宿主注入回执（`receipt`）；需 SQL 存储且开启 `memory_evolution.feedback_observation_enabled: true`（`OGMEM_FEEDBACK_OBSERVATION_ENABLED=true`） |
| `GET` | `/api/v1/sessions/<session_id>/write-requests` | 查询当前会话的写入回执列表 |
| `GET` | `/api/v1/sessions/<session_id>/write-requests/<path:client_request_id>` | 查询指定 `client_request_id` 的源提交、语义抽取与投影落盘状态 |

### 4.1 `POST /api/v1/feedback`

与生命周期接口共用同一鉴权规则（开启角色控制时通过 `X-API-Key` / `Authorization: Bearer`、`X-Account-ID`、`X-User-ID`、`X-Agent-ID` 绑定身份）。请求体传入身份字段与 `assessment`（或 `receipt` + 可选 `body`）：

- **用户评估（`assessment`）**：支持 `subject_type`（`task`/`step`/`item`）、`event_id`、`subject_id`、`verdict`（`item`：`useful`/`irrelevant`/`incorrect`/`missing`/`retracted`；`task`/`step`：`success`/`failure`/`unknown`/`retracted`），以及 `run_id`、`phase`（`task` 必填 `first`/`final`）、`retrieval_id`、`item_id`、`reason`、`source_ref`、`observed_at`、`supersedes_id`。服务端强制标注 `source_tier="user"`，成功返回 `200 {"ok": true, "assessment_id": "..."}`。
- **受控宿主限制**：`receipt` 仅接受同一进程内经 `MemoryService.feedback_run(...)` / `server.feedback.controlled_run(...)` 绑定的受控宿主调用；外部 HTTP 客户端提交 `receipt` 统一返回 `403`。其他错误语义：`400` 参数不合法或未启用 SQL 反馈、`403` 越权或引用未返回命中项、`503 {"error": "feedback_unavailable", "retryable": true}` 后端暂不可用。
- **可选标识处理**：`POST /api/v1/compose` 中的 `retrieval_id` 与 `items[].item_id` 均为可选返回字段（仅在开启观测、清单落盘成功且存在可评价条目时出现）；缺失标识或 `items` 为空属于正常的 fail-open 回退，客户端跳过反馈提交即可。
- **幂等键约束**：每条新评价须生成独立的 `event_id`；仅重试同一笔提交时保留原 `event_id` 与载荷，使用同一 `event_id` 提交不同载荷会返回 `400` 冲突错误。

```python
from uuid import uuid4

# 复用第 10 节的 post() 辅助函数（自动携带鉴权头与 sessionId）
composed = post("/api/v1/compose", {
    "prompt": "导出报表步骤",
    "messages": [{"role": "user", "content": "导出报表步骤"}],
    "includeFeedbackIds": True,
})
retrieval_id = composed.get("retrieval_id")
items = composed.get("items") or []
item_id = items[0].get("item_id") if items else None
if retrieval_id and item_id:
    event_id = f"fb-{uuid4().hex}"  # 仅在重试同一笔提交时复用原 event_id 与载荷
    post("/api/v1/feedback", {
        "assessment": {
            "event_id": event_id, "subject_type": "item", "subject_id": item_id,
            "retrieval_id": retrieval_id, "item_id": item_id, "verdict": "useful",
        }
    })
```

> **关键契约说明**：
> - **`deterministic` 抽取引擎的 `message_evidence`**：当服务端配置 `memory.extraction.engine: deterministic` 时，未指定 `types` 的 `POST /api/v1/memories/query` 响应可在 `message_evidence` 中返回命中原文、已核验事实及消息分组，常规记忆仍从 `hits` 返回（与 MCP `ogm_query_memory` 保持同一契约）。
> - **Case 记忆来源消歧（`owner_scope` / `owner_agent_id`）**：当用户空间与可见 Agent 空间存在同名案例 URI 时，查询结果会附带 `owner_scope: "user"` 或 `owner_agent_id: "<agent>"`；调用 `POST /api/v1/memories/read` 时应原样回传对应字段以消除歧义，`agentId` 仍表示调用者使用的 Agent。

---

## 5. 有状态会话、工具结果产物与输出过滤

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/v1/sessions/<session_id>/messages` | 向会话缓冲追加单条消息（`content` 必填，`role` 默认 `user`，可选 `created_at`） |
| `GET` | `/api/v1/sessions/<session_id>` | 读取会话元数据与 `pending_tokens` |
| `DELETE` | `/api/v1/sessions/<session_id>` | 删除指定会话及 oGMemory 侧关联资源 |
| `POST` | `/api/v1/sessions/<session_id>/commit` | 提交会话：归档并执行抽取（支持 `wait: true`） |
| `GET` | `/api/v1/sessions/<session_id>/context` | 获取组装后的会话上下文（支持 `?token_budget=32000`） |
| `GET` | `/api/v1/sessions/<session_id>/tool-results` | 列出已外置的工具结果产物元数据（需启用 `tool_result_externalization`） |
| `GET` | `/api/v1/sessions/<session_id>/tool-results/<artifact_id>` | 按字节范围分页读取单个工具结果产物（支持 `?offset_bytes=0&length_bytes=...&full=false`） |
| `POST` | `/api/v1/sessions/<session_id>/tool-results/search` | 在当前会话工具结果产物中检索精确片段（`query`、`top_k`[1–20]、`max_chars`[默认 20000]） |
| `POST` | `/api/v1/govern_first_view_tool_result` | 在超大工具结果首次进入模型前由服务端改写为外置存根 |
| `POST` | `/api/v1/filter_read` | 过滤超大 `Read` 工具结果并返回有界替代文本 |
| `POST` | `/api/v1/filter_bash` | 过滤受支持的 `Bash` 输出（不执行命令）并返回有界替代文本 |
| `POST` | `/api/v1/tool_output_original` | 按 URI 恢复当前 Agent 已存储的原始工具输出（带 `untrusted_data_notice`） |

---

## 6. Canonical Trace 与遥测统计

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/v1/trace/events` | 写入单条规范化生命周期 Trace 事件 |
| `GET`, `POST` | `/api/v1/token_stats` | `GET` 查询累计 LLM/Embedding token 统计；`POST {"reset": true}` 重置计数器并返回快照 |
| `GET` | `/api/v1/stats/tool-usage` | 查询内部 oGMemory 工具调用聚合统计（兼容旧路径 `/stats/tool-usage`） |
| `GET`, `POST` | `/api/v1/perf/events` | `GET` 读取性能事件（仅 `MemorySink` 返回内存事件；默认 `JsonlSink` 持久化到 `OGMEM_PERF_OUT`）；`POST` 追加 `SpanEvent`（强制鉴权，未启用 perf 返回 `409`） |

### `POST /api/v1/trace/events` 约束

请求体最大 **64 KiB**，`request_id`、`session_id` 和非空 `event` 对象必填：

```json
{
  "request_id": "event-0001",
  "timestamp": "2026-01-15T10:00:00+08:00",
  "account_id": "acct-1",
  "user_id": "user-1",
  "agent_id": "agent-1",
  "session_id": "session-demo-001",
  "event": {
    "event_type": "tool_success",
    "object_id": "tool-call-1",
    "terminal_state": "success",
    "metadata": {"tool": "write_file"}
  }
}
```

常用 `event_type`：`session_start`、`user_message`、`assistant_message`、`tool_start`、`tool_success`、`tool_failure`、`permission_request`、`pre_compact`、`post_compact`、`turn_end`、`session_end`。收到 `turn_end` 时立即 finalize 当前轮次 Trace；收到 `session_end` 时唤醒后台 Skill 沉淀流程。

---

## 7. Agent Skills 接口

| 方法 | 路径 | 权限（开启角色控制时） | 说明 |
| --- | --- | --- | --- |
| `GET` | `/api/v1/skills` | `ROOT` / `ADMIN` / `MEMBER` | 列出或搜索（`?q=<query>&limit=50&cursor=...&agent_id=...`）已发布 Skill |
| `POST` | `/api/v1/skills` | `ROOT` / `ADMIN` | 导入 Skill（JSON、`multipart/form-data` ZIP 或原始 `application/zip`；`201 Created`） |
| `POST` | `/api/v1/skills/validate` | `ROOT` / `ADMIN` / `MEMBER` | 校验完整 Skill 包而不持久化（返回 `valid`、`errors`、`warnings`；支持 `strict`、`skill_dir_name`、`source_path`） |
| `GET` | `/api/v1/skills/<name>` | `ROOT` / `ADMIN` / `MEMBER` | 读取已发布 Skill 正文（支持 `?source=generated\|imported&include_files=true&agent_id=...`） |
| `PUT` | `/api/v1/skills/<name>` | `ROOT` / `ADMIN` | 全量替换已导入 Skill 包（JSON 或 ZIP，`version` +1；不存在返回 `404`，并发冲突返回 `409`） |
| `DELETE` | `/api/v1/skills/<name>` | `ROOT` / `ADMIN` | 删除已发布 Skill，**必须指定 `?source=generated\|imported`** |
| `GET` | `/api/v1/skills/<name>/<path:file_path>` | `ROOT` / `ADMIN` / `MEMBER` | 读取已导入 Skill 包内单个文件（如 `scripts/`、`references/`、`assets/`） |
| `GET` | `/api/v1/skill-candidates` | `ROOT` / `ADMIN` / `MEMBER` | 查看安全候选摘要（`?state=accumulating\|held`，不暴露原始 Trace） |

- `agent_id` 须通过查询参数或 `X-Agent-ID` 请求头传入；导入后的命名空间为 `ctx://{account_id}/agents/{agent_id}/skills/imported/{name}`。
- ZIP 压缩包及解压后大小均不得超过 **20 MiB**（超限返回 `413`），且根目录或唯一外层目录必须包含 `SKILL.md`。
- `MEMBER` 角色尝试导入、替换或删除 Skill 时返回 `403`。

ZIP 上传示例：

```bash
curl -X POST "http://127.0.0.1:8090/api/v1/skills?agent_id=agent-1" \
  -H "X-API-Key: <tenant-admin-key>" \
  -H "X-Account-ID: acct-1" \
  -H "X-User-ID: admin-1" \
  -F "file=@review-code.zip;type=application/zip"
```

---

## 8. 代码资源与四路混合检索（`/api/v1/resources/code/*`）

需在服务端启用 `features.code_resources_enabled` / `features.code_retrieval_enabled`（以及同步功能 `features.code_sync_enabled`）。支持语义（Semantic）+ BM25 + 符号（Symbolic）+ 代码图（Graph）四路混合检索，以及 `full` 与 `candidate_local` 两种检索模式。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/v1/resources/code/sync/registrations` | 注册本地代码工作区（仅允许位于 `code_workspace_allowed_roots` 之下，不回显本机路径） |
| `POST` | `/api/v1/resources/code/sync` | 对已注册代码工作区执行显式同步 |
| `POST` | `/api/v1/resources/code/refresh` | 对单个代码文件执行确定性刷新或缺失文件清理 |
| `POST` | `/api/v1/resources/code/upsert` | 通过生命周期门面刷新单个代码路径 |
| `POST` | `/api/v1/resources/code/search` | 仅在已导入代码资源中执行四路混合检索 |
| `POST` | `/api/v1/resources/code/snippet` | 按精确导入代码 URI 读取有界代码片段证据 |

---

## 9. 知识库与文档资源（`server/document_resource_api.py`）

> **前置条件与模式差异**：
> 1. 必须启用角色控制（`role_control_enabled: true`），否则返回 `503`。
> 2. 服务端默认 `knowledge_base.mode: local` 尚未开放文档资源操作，所有 9 个路由在 `local` 模式下统一返回 **`503`（`Local knowledge base document operations are unavailable`）**。
> 3. 须将 `knowledge_base.mode` 配置为 `external` 并接入外部后端（当前支持 `provider: ragflow`、`base_url`、`OGMEM_KNOWLEDGE_BASE_EXTERNAL_API_KEY` 及可选 `account_namespaces`）。
> 4. 外部后端故障返回 `502`，目录库不可用返回 `503`；所有响应均带 `Cache-Control: private, no-store`。

### 9.1 全部 9 个路由

| # | 方法 | 路径 | 权限 / 参数 | 说明 |
| --- | --- | --- | --- | --- |
| 1 | `GET`, `POST` | `/api/v1/knowledge-bases` | `GET` 列出可读知识库；`POST` 创建（`visibility: "private"` 需已注册用户密钥，`visibility: "shared"` 需 `ADMIN`/`ROOT`） | 管理租户知识库目录（创建返回 `201`） |
| 2 | `PATCH`, `DELETE` | `/api/v1/knowledge-bases/<uuid:knowledge_base_id>` | 需具备该知识库 `manage` 权限 | 重命名或删除知识库（删除返回 `204`） |
| 3 | `GET` | `/api/v1/knowledge-bases/<uuid:knowledge_base_id>/members` | 支持 `?q=` 检索成员 | 列出知识库成员及授权 |
| 4 | `PUT`, `DELETE` | `/api/v1/knowledge-bases/<uuid:knowledge_base_id>/members/<path:user_id>` | `PUT` 请求体设置权限；`DELETE` 移除成员返回 `204` | 授予或撤销成员的知识库访问权限 |
| 5 | `GET`, `POST` | `/api/v1/resources/documents` | 可选 `?knowledge_base_id=<uuid>`；`GET` 支持 `page`（1–2147483647）、`page_size`（1–100）；`POST` 传单文件 `multipart/form-data` 字段 `file` | 分页列出文档，或上传文档并提交异步索引（`201`，含 `id`、`uri`、`filename`、`media_type`、`indexing_submitted: true`） |
| 6 | `GET`, `PUT`, `DELETE` | `/api/v1/resources/documents/<uuid:resource_id>` | `GET` 返回 `index_state` 与 `chunk_count`；`PUT` 传 `file` 原位替换（含 `cleanup_pending`）；`DELETE` 幂等删除返回 `204` | 查询索引状态、替换文档或删除文档 |
| 7 | `GET` | `/api/v1/resources/documents/<uuid:resource_id>/content` | 可选 `?knowledge_base_id=<uuid>` | 以附件形式下载文档原始内容 |
| 8 | `GET` | `/api/v1/resources/documents/scope` | 已认证身份 | 返回当前身份可访问的 `account_id` 与 `accounts` 列表 |
| 9 | `POST` | `/api/v1/resources/documents/search` | JSON 请求体：`query`（1–2000 字符）、`limit`（1–100，默认 10）；可选 `?knowledge_base_id=<uuid>` | 在目标知识库中执行文档检索，返回 `{"hits": [...]}` |

### 9.2 文档上传、轮询、检索与删除示例

```bash
export BASE="http://127.0.0.1:8090"
export API_KEY="<user-or-admin-key>"

# 1. 上传文档
DOC_JSON=$(curl -fsS -X POST "$BASE/api/v1/resources/documents" \
  -H "Authorization: Bearer $API_KEY" \
  -F "file=@spec.txt;type=text/plain")
DOC_ID=$(python -c "import json,sys; print(json.loads(sys.argv[1])['id'])" "$DOC_JSON")

# 2. 轮询索引状态直至 index_state == "ready"
curl -fsS "$BASE/api/v1/resources/documents/$DOC_ID" \
  -H "Authorization: Bearer $API_KEY"

# 3. 检索文档切片
curl -fsS -X POST "$BASE/api/v1/resources/documents/search" \
  -H "Authorization: Bearer $API_KEY" -H "Content-Type: application/json" \
  -d '{"query": "发布审批要求", "limit": 5}'

# 4. 清理文档（幂等返回 204）
curl -fsS -X DELETE "$BASE/api/v1/resources/documents/$DOC_ID" \
  -H "Authorization: Bearer $API_KEY"
```

---

## 10. 扩展子系统与最小客户端实现

以下扩展子系统均由同一套身份与配置体系驱动，详见[功能特性指南](../../features.md)与[架构设计](../../architecture/README_zh.md)：

| 子系统 | 路由前缀 / 入口模块 | 核心路由 |
| --- | --- | --- |
| **场景记忆（Scenes）** | `server/scene_api.py`（`/api/v1/scenes`） | `GET/POST /api/v1/scenes`、`GET/PUT /configuration`、`GET /status`、`POST /flush`、`PUT/DELETE /<scene_id>` |
| **团队共享空间（Shared Spaces）** | `server/space_management.py` & `server/management_app.py` | 公共检索：`POST /api/spaces/search`；管理网关（`/management/spaces`）：`GET/POST ""`、`GET /principals`、`PATCH/DELETE /<space_id>`、`PUT /<space_id>/members`、`PUT/DELETE /<space_id>/sources/<binding_id>`、`PUT /<space_id>/acl`、`GET /<space_id>/permissions`、`GET/PUT/DELETE /<space_id>/rules*`、`GET /<space_id>/{items,jobs,audit}` |
| **多模态算子（Operators）** | `server/app.py`（`/api/v1/operators`） | `GET /api/v1/operators`、`GET /<operator_type>`、`POST /<operator_type>/run`、`POST /pipelines/run`、`POST /pipelines/run_async`、`GET /tasks/<task_id>` |
| **Memory Viewer UI 与 API** | `server/memory_viewer.py` | `/memory-viewer/`、`GET /api/v1/memories`、`GET /api/v1/memories/detail`、`GET /api/v1/memory-viewer/{scope,inventory,metrics,monitoring,tasks,admin/tree,admin/memories,admin/detail}`、`POST /api/v1/memory-viewer/{search,tasks/<task_id>/retry}` |
| **离线记忆迁移（Migration）** | `server/migration_server.py`（独立迁移进程） | `/memory-viewer/migration`、`POST /api/migration/{login,uploads,jobs}`、`GET /api/migration/{status,jobs/<job_id>,jobs/<job_id>/download}` |
| **memoryBot** | `memorybot/http.py` & `identity_routes.py`（`/bot`、`/api/v1/bot`） | `GET /bot`、`GET /api/v1/bot/{config,agents,templates,deliveries,memories,memory-sources,knowledge-bases,context}`、`POST /context-preview`、`GET/POST/PATCH /identities*`、`GET/POST/PATCH /sessions*`、`GET/POST /tasks*`（含 `cancel`/`confirm`/`events`）、`GET/POST /files*`（含 `content`）、`GET/POST/PATCH /schedules*`（含 `runs`）、`POST /memory-actions` |
| **通用方法分发** | `server/app.py` | `POST /api/v1/call/<method>`（禁止调用 `delete_session` 及代码记忆规范门面，命中时返回 `404`） |

### 最小 Python 客户端实现

```python
import requests

BASE = "http://127.0.0.1:8090"
IDENTITY = {
    "accountId": "acct-1",
    "userId": "user-1",
    "agentId": "agent-1",
    "sessionId": "session-1",
}

def post(path: str, payload: dict) -> dict:
    response = requests.post(
        BASE + path,
        json={**IDENTITY, **payload},
        headers={
            "X-API-Key": "<tenant-key>",
            "X-Account-ID": IDENTITY["accountId"],
            "X-User-ID": IDENTITY["userId"],
        },
        timeout=120,
    )
    response.raise_for_status()
    return response.json()

def before_model(user_text: str, messages: list[dict]) -> list[dict]:
    return post("/api/v1/compose", {
        "prompt": user_text,
        "messages": messages,
        "tokenBudget": 32000,
    })["messages"]

def after_model(user_text: str, assistant_text: str, request_id: str) -> dict:
    return post("/api/v1/after_turn", {
        "clientRequestId": request_id,
        "wait": False,
        "messages": [
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": assistant_text},
        ]
    })
```

若 `after_model` 抛出 `requests.HTTPError`，可在 `except requests.HTTPError as exc` 中用 `exc.response.json()` 读取错误体。响应缺失或无法解析时，按受理状态未知处理。

对 `after_turn` 按第 3.4 节判断是否重试。其他接口遇到 `408`、`429`、`5xx` 时使用有上限的指数退避。遇到 `400`、`401`、`403` 不自动重试。`compose`/写入失败时主对话应 fail-open。
