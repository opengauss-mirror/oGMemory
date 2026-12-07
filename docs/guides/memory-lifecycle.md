# 记忆生命周期管理指南：写入、抽取、Dreaming 与缓存

[特性使用指南](README_zh.md) · [文档中心](../README_zh.md) · [写入与索引设计](../architecture/memory-pipeline.md) · [Dreaming 设计](../architecture/dreaming.md)

本指南覆盖长期记忆从写入、结构化抽取、后台整合（Dreaming）、分页盘点与软归档遗忘，到 AGFS 读缓存加速的完整操作流程。

---

## 1. 适用场景与核心能力

oGMemory 将原始对话与业务输入提炼为分层长期记忆（`L0` 摘要、`L1` 概览、`L2` 正文），在保持来源证据与幂等回执的前提下持续演进事实：

| 生命周期阶段 | 核心能力 | 主要入口 / 机制 |
| --- | --- | --- |
| **写入与抽取** | 显式单条写入、轮次提交、批量接入与 4 种抽取方案（`fast` / `eager` / `lazy` / `deterministic`） | `POST /api/v1/memories/write`、`/api/v1/after_turn`、MCP `ogm_write_memory` |
| **后台整合（Dreaming）** | 同主题去重与互补合并、带日期事实更正、独立佐证晋升、低价值冷节点软退役与恢复 | `OGMEM_DREAMING_ENABLED=true`、`/api/v1/call/read_dreaming_memory`、`/api/v1/call/restore_dreaming_memory` |
| **盘点与遗忘** | 按类别游标分页遍历可见记忆，经确认后按软归档方式遗忘并保留审计记录 | `GET /api/v1/memories`、`POST /api/v1/memories/delete` |
| **读缓存加速（AGFS）** | 单写者 AGFS 挂载的 Redis / DynamicProvider 只读缓存与无损回滚 | `cachefs.enabled: true`、`GET /api/v1/cachefs/stats` |

---

## 2. 记忆写入与抽取配置

### 2.1 前置条件与写入入口

执行写入前，确保目标服务已就绪并持有同一租户、用户与 Agent 的有效凭据（详见 [多租户权限与团队空间指南](spaces-and-rbac.md#2-启用角色控制与租户初始化)）。接入 Agent 客户端时，优先启用对应宿主插件或具备写权限的 MCP 工具集。

| 写入入口 | 协议 / 路径 | 适用场景与关键参数 |
| --- | --- | --- |
| 单条显式写入 | `POST /api/v1/memories/write` | 接收 `text`、`agentId`、`sessionId`、`client_request_id`、`force_extract`、`wait`。 |
| 轮次提交 | `POST /api/v1/after_turn` | Agent 完成一轮交互后提交有序 `messages`（含 `role` / `content`），支持 `forceExtract`、`wait`、`clientRequestId`。 |
| 批量接入 | `POST /api/v1/ingest_batch` | 批量写入历史消息，再配合 `/api/v1/after_turn` 或会话提交触发抽取。 |
| MCP 写入工具 | `ogm_write_memory` | 接收 `text` 或 `messages`，需开启 `mcp.enable_write_tools: true` 或 `mcp.default_toolset: read-write`。 |
| 写入回执查询 | `GET /api/v1/sessions/{session_id}/write-requests[/{client_request_id}]` | 按 `client_request_id` 追踪落盘进度；重放相同请求返回 `status: duplicate` 防止重复写入。 |

### 2.2 抽取模式与高级处理配置

根据吞吐延迟、召回深度与确定性要求，在 `ogmem.yaml` 的 `memory.extraction` 段选择抽取方案（修改后重启服务生效）：

| 方案 | 配置方式 | 核心机制与适用场景 |
| --- | --- | --- |
| **`fast`（服务端默认）** | `memory.extraction.mode: fast` | 单批次合并执行卡片抽取与更新决策（1 次核心调用），兼顾吞吐、延迟与结构质量，适合绝大多数在线对话。 |
| **`eager`（单轮 / 双轮抽取）** | `memory.extraction.mode: eager`<br>`dual_pass_enabled: false \| true` | 先完整抽取候选再执行合并决策；启用 `dual_pass_enabled: true` 对同一文本段执行两轮原生抽取，提升长对话与多事实场景的召回率。 |
| **`lazy`（原生 LLM ReAct）** | `memory.extraction.mode: lazy` | LLM 在限定轮数内通过原生 ReAct 工具循环按需读取已有记忆，再决定增量编辑或追加，适合强依赖历史上下文的增量更新。 |
| **`deterministic`（确定性抽取）** | `memory.extraction.engine: deterministic` | 不依赖 LLM 自由生成，结合 spaCy（`en_core_web_sm` / `zh_core_web_sm`）与规则引擎抽取结构化记忆，以原始消息片段（source span）为权威依据；需安装 `.[deterministic]` 可选依赖。 |

```yaml
memory:
  extraction:
    mode: fast                       # fast（默认） / eager / lazy
    dual_pass_enabled: false         # eager 模式下开启双轮抽取
    card_format_enabled: false       # 校验 entity/preference 卡片结构并在后台自动修复畸形输出
    node_processing_enabled: false   # 在 eager / lazy 抽取后增加两阶段主题节点归并处理
    # 切换确定性抽取引擎（需安装 deterministic 扩展与对应 spaCy 模型）：
    # engine: deterministic
    # deterministic:
    #   spacy_model_en: en_core_web_sm
    #   spacy_model_zh: zh_core_web_sm
    #   on_model_missing: error      # error（默认严格检查） / rules_only
```

- **卡片格式校验（`card_format_enabled: true`）**：对 `entity` 和 `preference` 强制执行结构化 Markdown 卡片契约；输出畸形时进入后台源恢复重试，避免长期迭代破坏节点结构。
- **两阶段节点处理（`node_processing_enabled: true`）**：仅配合 `eager` 或 `lazy` 使用，在抽取后增加独立主题分区合并阶段，适合多主题长对话的精细整理。

### 2.3 YAML Schema 分类体系

抽取规则由 `extraction/schemas/definitions/*.yaml` 与 `agent_definitions/*.yaml` 声明驱动，按归属空间自动路由存放：

| 归属空间 | 记忆类别（`category`） | 典型内容 |
| --- | --- | --- |
| 用户空间（`users/{user_id}`） | `profile`、`preference`、`entity`、`event`、`fact`、`pattern`、`relation`、`session_summary`、`session_archive` | 身份背景、工作偏好、项目/系统实体、时间事件、通用事实、可复用规律模式、会话摘要与原文归档。 |
| Agent 空间（`agents/{agent_id}`） | `case`、`tool`、`experience`、`skill` | 问题排查案例、工具使用约束、任务经验与 Agent Skill。 |

### 2.4 端到端体验与操作流程

#### 方式 A：通过已对接 Agent 与记忆前台直接体验

1. **在已对接 Agent 中完成跨会话写入与召回**：
   - 按 [AI Agent 接入总览](../integrations/agents/README_zh.md) 配置任意原生插件（OpenClaw、Claude Code、Codex、OpenCode、DeepSeek Harness、Hermes、QwenPaw、DeepAgents）或具备写权限的 MCP 客户端。
   - 在会话 1 向 Agent 说明明确事实（例如：“自 2026-11-01 起，`order-service` 采用 Python 与 openGauss，每周四 20:00 发布，发布前须完成接口回归与安全扫描”）；使用 MCP 客户端时可指示调用 `ogm_write_memory`。
   - 等待本轮结束与后台索引完成，以同一身份新建独立会话 2，询问 `order-service` 的技术栈、发布窗口与上线前检查要求，确认 Agent 自动召回准确依据。
2. **在 Memory Viewer 前台核对分层节点与元数据**：
   - 使用相同用户 API Key 打开 `/memory-viewer/`，进入左侧 **记忆** 视图，展开 `ctx://{account}/users/{user}/memories/entities` 目录并点击目标卡片，逐层核对 **L0 · 摘要**、**L1 · 概览**、**L2 · 正文** 及底部 **元数据**（可在此复制规范 `ctx://` URI，供后续 Dreaming 时态查询或场景编排使用）。

![Memory Viewer 记忆目录树与 L0/L1/L2 节点详情视图](images/viewer-memory-tree.png)

#### 方式 B：通过 HTTP API 写入与查询幂等回执

以下命令演示显式写入一条带生效日期的发布规范、查询幂等回执并等待后台 Outbox 索引完成：

```bash
# 1. 显式写入并同步等待抽取落盘
curl -fsS -X POST "$BASE/api/v1/memories/write" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "agentId": "ops-agent",
    "sessionId": "release-s1",
    "text": "自 2026-11-01 起，订单服务（order-service）采用 Python 与 openGauss，每周四 20:00 发布，发布前须完成接口回归与安全扫描。",
    "client_request_id": "req-release-001",
    "force_extract": true,
    "wait": true
  }'

# 2. 查询幂等写入回执
curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/sessions/release-s1/write-requests/req-release-001?agentId=ops-agent"

# 3. 等待 Outbox 异步向量/词法投影完成
curl -fsS -X POST "$BASE/api/v1/call/wait_until_idle" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","sessionId":"release-s1","timeoutSeconds":30,"drainOutbox":false,"waitOutbox":true}'
```

索引完成后，在同一身份的新会话（或 Memory Viewer **检索** / **记忆** 目录）中检索 `order-service`，核对抽取出的 `L0` 摘要、`L2` 正文以及详情页中的规范 `ctx://` 路径。

---

## 3. 后台整理（Dreaming）与时态事实管理

### 3.1 启用方式与整理机制

在服务进程环境中设置 `OGMEM_DREAMING_ENABLED=true` 并重启服务即可启用 Dreaming（兼容 SQL 与 AGFS 存储后端）。节点完成向量投影后自动入队执行整理，并按 UTC 日周期巡检存量节点：

| 整理能力 | 触发条件 | 可观察结果 |
| --- | --- | --- |
| **等价去重与互补合并** | 同一授权空间与范围内写入语义等价或互补节点 | 保留唯一规范代表节点，合并来源与条目，旧 URI 保留别名映射。 |
| **带日期事实更正** | 后续写入包含明确生效时间与来源依据的更正记录 | 关闭旧事实有效区间（`valid_to`），常规检索返回最新事实，同时保留卡片内其他未失效条款。 |
| **多源佐证晋升** | 至少两份独立授权来源共同支撑同一规律或经验 | 独立 `event` 自动晋升为 `pattern`，独立 `case` 自动晋升为 Agent `experience`。 |
| **低价值节点软退役与恢复** | 日巡检综合近 30 天访问热度与价值评分，且满足保护与宽限期 | 节点进入退役态不再干扰主召回，但仍归所有者保留，可随时按原 URI 恢复。 |

### 3.2 端到端体验：事实更正、时态回溯与退役恢复

1. **通过已对接 Agent 与前台验证自动更正与合并**：
   - 在已启用 `OGMEM_DREAMING_ENABLED=true` 的环境中，先经 Agent 或写入接口记录旧规则（“自 2026-11-01 起 `order-service` 每周四 20:00 发布，发布前须完成接口回归与安全扫描”），待索引完成后，再写入带明确生效日期的新记录（“自 2026-12-01 起 `order-service` 发布窗口调整为每周五 20:00，接口回归与安全扫描要求不变”）。
   - 等待后台整理完成后，在新会话向 Agent 提问发布窗口与检查项，确认回答已切换为“每周五 20:00”且保留“接口回归与安全扫描”；同时在 Memory Viewer **记忆** 详情的 **元数据** 中可查看 `dreaming_review`（含 `temperature`、`eligibility`、`merged_sources`）。
   - 如需验证佐证晋升，可分别在独立会话中提交至少两条同规律的真实 `event` 或 `case`，观察后台生成带来源依据的 `pattern` / `experience`。

2. **通过 HTTP API 按时间点回溯历史事实**：
   从 Memory Viewer 详情页复制目标卡片的规范 `ctx://` 路径并赋给 `CARD_URI`，分别查询变更日期前后的有效原子事实：

```bash
export CARD_URI="ctx://acme/users/bob/memories/entities/order-service"

# 分别查询变更前后的有效原子事实
for when in 2026-11-15T12:00:00Z 2026-12-02T12:00:00Z; do
  jq -n --arg uri "$CARD_URI" --arg when "$when" \
    '{agentId:"ops-agent",uri:$uri,as_of:$when}' |
    curl -fsS "$BASE/api/v1/call/read_dreaming_memory" \
      -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
      --data-binary @- | jq '{uri,version,as_of,facts}'
done
```

如需恢复后台已退役的记忆节点，须以该节点归属空间（用户或对应 Agent）的身份调用 `restore_dreaming_memory`：

```bash
export RETIRED_URI="ctx://acme/users/bob/memories/patterns/paging-rule"

jq -n --arg uri "$RETIRED_URI" '{agentId:"ops-agent",uri:$uri}' |
  curl -fsS "$BASE/api/v1/call/restore_dreaming_memory" \
    -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
    --data-binary @-
```

响应返回 `status: "queued"` 及 `event_id` 表示恢复事件已入队（若节点未退役则直接返回 `status: "active"`）。待 Outbox 处理完成后，即可按常规检索与读取接口重新获取正文。

---

## 4. 分页盘点与软归档遗忘

支持三种体验方式，均以软归档（保留审计记录、屏蔽后续自动召回与整理）方式处理：

- **记忆前台直接维护**：打开 **memoryBot → 记忆** 页面（详见 [Memory Viewer 与 memoryBot 操作指南](workbench-and-memorybot.md#33-前台全流程操作)），按关键字筛选记录并直接执行 **更正**、**遗忘** 或 **重新记住**。
- **通过已对接 Agent（MCP）盘点与遗忘**：开启 `mcp.enable_delete_tools: true` 后，可在接入 MCP 的 Agent 中通过 `ogm_list_memories` 分页列出记忆，经确认后调用 `ogm_delete_memory` 软归档指定条目。
- **通过 HTTP API 游标分页与删除**：

> [!NOTE]
> `POST /api/v1/memories/delete`（以及 MCP `ogm_delete_memory`）要求服务端开启 `mcp.enable_delete_tools: true`（或 `mcp.default_toolset: all`），入参必须为单条 `ogmemory://memories/{type}/{id}` 格式 URI，且不支持删除 `skill` 类型节点（技能删除请使用 `DELETE /api/v1/skills/{name}`）。

```bash
# 1. 分页列出偏好类记忆（响应 truncated=true 时携带 &cursor=<next_cursor> 翻页）
curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/memories?type=preference&limit=20"

# 2. 核对目标内容后执行软归档遗忘
curl -fsS -X POST "$BASE/api/v1/memories/delete" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "agentId": "ops-agent",
    "sessionId": "manage-s1",
    "uri": "ogmemory://memories/preference/<目标记忆 ID>",
    "reason": "业务策略已废止"
  }'
```

---

## 5. 可选 AGFS CacheFS 读加速

使用 AGFS 存储后端时，可在 AGFS 配置文件（模板见 `config/agfs/config.reference.yaml`）中启用 **CacheFS**，为热点小文件完整读取（`Read(0, -1)`）与目录列表提供分布式读缓存。

- **一致性前提**：目标 LocalFS、S3FS 或 SQLite SQLFS 挂载必须由**单个 AGFS 服务实例独占写入**（多个 Python HTTP 客户端可共享该 AGFS 服务；禁止旁路直接修改底层文件或另起嵌入式 AGFS 指向同一目录）。
- **自动回源与容错**：锁文件、租约/声明文件、暂存状态、可写句柄存续期及显式 `fresh=true` 目录读自动 bypass；包装 S3FS / SQLFS 时自动关闭插件内部缓存；Redis 故障时自动降级直读后端，恢复探测通过后通过新 epoch 恢复缓存（无需 `FLUSHDB`）。

在传给 `agfs-server -c` 的配置文件中追加 `cache` 与 `cachefs` 配置段（支持 `redis` 或遵循 `cache_runtime/include/cache_provider_v1.h` C ABI v1 的 `dynamic` 适配器，完整参数见 [Redis 与 DynamicProvider 接入指南](../integrations/backends/cachefs-redis.md)）：

```yaml
cache:
  provider: redis                    # 或 dynamic（在 params 中提供 library 与 endpoint）
  command_timeout_ms: 50
  max_inflight: 32
  params:
    mode: standalone
    endpoints: ["redis://127.0.0.1:6379"]   # 跨主机建议使用 rediss://，最小 ACL：GETRANGE/GET/SET/DEL/PING
    pool_size: 32
    connect_timeout_ms: 1000
    # password_env: OGMEM_CACHE_REDIS_PASSWORD

cachefs:
  enabled: true
  observe_timing: false              # 开启后在统计端点附带延迟观测
  namespace: ogmemory-prod           # 多部署键空间隔离
  mounts: [/local]                   # 支持 localfs、s3fs、SQLite sqlfs
  max_file_size_bytes: 1048576       # 默认 1 MiB，上限 16 MiB
  max_dir_entries: 4096
  max_dir_encoded_bytes: 4194304
  file_ttl_seconds: 300              # 上限 86400 秒
  dir_ttl_seconds: 30
  traversal_mode: backend            # backend / cached_traversal
  bypass_prefixes: []
```

**运行时观测与无损回滚**：

```bash
# 查看按挂载聚合的 Hits / Misses / Bypasses / Failures / Fills / Coalesced / Epochs
curl -fsS http://127.0.0.1:1833/api/v1/cachefs/stats
```

回滚时仅需将 `cachefs.enabled` 设为 `false` 并重启 AGFS 服务，底层持久化文件格式不受影响，无需清理共享 Redis。

---

## 6. 效果验证与常见问题排查

### 验收要点

1. **跨会话持久化**：写入完成后通过 `write-requests` 确认回执状态，等待 `wait_until_idle` 返回 `idle: true`，在同身份新会话或 Viewer **检索** 中召回目标事实并核对 `L2` 正文。
2. **Dreaming 演进**：分别调用 `read_dreaming_memory` 传入变更前后的 `as_of`，验证旧事实区间已闭合、新事实生效且未变更条款保持可见；退役节点调用 `restore_dreaming_memory` 后在 Outbox 消费完毕即可重新检索。
3. **CacheFS 命中**：重复读取同一小文件或目录后查询 `/api/v1/cachefs/stats`，确认 `Hits` 递增且 `Failures` 为 0。

### 常见问题排查

| 现象 | 根因与排查步骤 |
| --- | --- |
| 写入后检索不到新记忆 | 按 `session_id` 和 `client_request_id` 查询 `/api/v1/sessions/{session_id}/write-requests/{id}` 确认写入状态，再调用 `/api/v1/call/wait_until_idle` 检查 Outbox 是否存在积压或失败任务。 |
| 记忆正文已更新，但时态事实未更正 | 核对服务进程是否已设置 `OGMEM_DREAMING_ENABLED=true` 并重启；确认更正原话包含明确的生效日期与独立来源，且前后记录位于同一授权归属空间。 |
| `restore_dreaming_memory` 报错 | 确认已启用 Dreaming、传入的是规范 `ctx://` URI（非 `ogmemory://`），且调用方与节点 `owner_space` 匹配。 |
| `POST /api/v1/memories/delete` 返回权限或 URI 错误 | 核对服务端已开启 `mcp.enable_delete_tools: true`，且入参为单条 `ogmemory://memories/{type}/{id}` URI（不可用于删除 `skill`）。 |
| 抽取结果结构不规范或遗漏事实 | 在隔离测试会话中对比 `fast` / `eager`（含 `dual_pass_enabled: true`）/ `lazy` 的抽取输出；需要严格 Markdown 卡片结构时开启 `card_format_enabled: true`，多话题长对话可配合 `eager` 或 `lazy` 开启 `node_processing_enabled: true`。 |
