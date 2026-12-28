# 记忆关系图与场景记忆指南

[特性使用指南](README_zh.md) · [文档中心](../README_zh.md) · [关系图与场景运行时设计](../architecture/graph-and-scene.md)

本指南说明如何在 SQL 存储模式下启用 **SQL 语义关系图（`SemanticContextGraph`）** 与 **场景记忆（Scene Memory）**，通过关系边扩展与跨时间事件聚类提升复杂任务的证据召回完整度。

---

## 1. 适用场景与能力对比

oGMemory 内置两类图谱能力与一套场景聚类运行时，适用场景与存储前提如下：

| 能力模块 | 解决的问题 | 后端要求 | 核心入口 |
| --- | --- | --- | --- |
| **SQL 语义关系图（`SemanticContextGraph`）** | 在不改动主召回排序、零检索期 LLM 调用的前提下，沿有向语义边（依赖、归属、支持、冲突）执行 1 跳及受保护 2 跳扩展补充 | `storage.backend: sql` + 共享向量库 | `graph.backend: sql`（自动参与 `/compose` 与检索） |
| **异构图记忆（`MemoryGraph`）** | 管理 `RawNode → ExtractedNode → MemoryNode` 三层多模态实体与增量 PageRank 溯源 | `SQLGraphStore`（生产） / `MemoryGraphStore`（本地） | `GraphService`（实操见 [多模态抽取指南](multimodal-and-m3.md)） |
| **场景记忆（Scene Memory）** | 将同一项目、发布或活动分散在多轮对话与多条记忆中的事实聚合为带时间边界的结构化场景，支持自动聚类与手动编排 | SQL ContextFS（PostgreSQL / [openGauss](../OGMEMORY_ENV.md#opengauss-700-版本兼容性与空库验收)） | `/api/v1/scenes/*`、`/memory-viewer/#scenes` |

---

## 2. SQL 语义关系图（`SemanticContextGraph`）

### 2.1 配置启用

在 `storage.backend: sql` 环境下启用 `graph` 配置并重启服务（`backend` 默认为 `none`）：

```yaml
graph:
  backend: sql                       # none（默认关闭） / sql（需 storage.backend: sql）
  enable_expansion: true             # 开启检索期 1 跳扩展
  expand_top_k: 5                    # 扩展锚点上限（1–5）
  expand_limit: 3                    # 每锚点扩展补充上限（1–3）
  min_weight: 0.0
  edge_similarity_threshold: 0.35
  supplement_enabled: true           # 开启 /compose 请求级受保护 2 跳补充
```

### 2.2 写入、边投影与端到端体验

1. **写入与边投影机制**：新记忆落盘时附加 `update_activation` 连接描述符（以独立 L3 向量记录存储，不污染常规 L0/L1/L2 与 BM25 检索）；系统召回历史候选描述符并构建经校验的有向语义边，通过 `PROJECT_GRAPH` Outbox 事件异步写入边向量投影（源/目标节点修订、移动或删除时，数据库触发器自动使旧投影失效）。
2. **通过已对接 Agent 体验 1/2 跳扩展召回**：
   - 在已开启 `graph.backend: sql` 的环境中，通过已对接的 Agent 分轮记录存在上下游依赖的实体事实（例如：第 1 轮记录“`order-service` 发布依赖 `regression-report` 接口回归报告”，第 2 轮记录“`regression-report` 的通过标准由 `release-checklist` 发布核查清单定义”）。
   - 等待 Outbox 完成边投影（可在 Memory Viewer **任务中心** 确认异步任务已清空），新建会话向 Agent 提问“`order-service` 发布前需要核对哪些依据材料？”，验证 Agent 在不显式提及后续节点名称的前提下，自动沿依赖边补入 1 跳（`regression-report`）与受保护 2 跳（`release-checklist`）上下文。
   - 在 Memory Viewer **记忆** 与 **检索** 页面可核对各独立实体卡片与命中分数。

> **开发与验收环境回归验证**：如需在独立 openGauss 测试库上端到端核对 `graph.relation_persisted`、边投影 `edge_projection` 以及 `A → B → C` 两跳扩展轨迹（`trace.graph_expansion["two_hop_supplement"]["selected"]`），可在仓库根目录执行：
>
> ```bash
> export GRAPH_TEST_DIALECT=opengauss
> : "${GRAPH_TEST_DSN:?请先设置独立验收库连接串}"
> export GRAPH_TEST_DSN
> python -m pytest -q tests/integration/test_semantic_context_graph.py \
>   -k "sql_projection_outbox_and_live_retrieval or real_extraction_writer_and_index_pipeline_keeps_descriptors"
> ```

### 2.3 异构图记忆（`MemoryGraph`）模型概览

面向多模态抽取与长视频处理，`MemoryGraph` 由 `GraphService` 管理三类节点与四类有向边，并在 SQL 事务内增量更新 PageRank 与支撑可信度：

| 图元素 | 类型 | 含义 |
| --- | --- | --- |
| 节点（`GraphNodeType`） | `RawNode` / `ExtractedNode` / `MemoryNode` | 原始多模态材料（文档、图像、音频、视频、网页、文本） → 算子抽取结果 → 结构化记忆节点。 |
| 边（`GraphEdgeType`） | `extracted_from` / `supports` / `evolves` / `references` | 抽取来源、证据支撑、记忆演进与通用引用关系；通过 `get_supporting_chain()` 回溯完整证据链。 |

完整可运行的 Python 建图与溯源示例参见 [多模态抽取与 M3 长视频记忆指南](multimodal-and-m3.md#3-python-进程内文档入图与证据链回溯)。

---

## 3. 场景记忆（Scene Memory）

### 3.1 启用配置与后台聚类流程

场景记忆复用 SQL ContextFS 主连接池持久化场景快照、任务租约、通知去重键与配置历史：

```yaml
scene:
  enabled: true                      # 也可通过环境变量 OGMEM_SCENE_ENABLED=true 覆盖
  options:
    analysis_trigger_tokens: 4096    # 触发自动场景分析的累计 Token 阈值
    max_pending_nodes: 32            # 单批待处理证据节点上限
    max_llm_calls_per_batch: 3       # 单批 LLM 调用预算
    lexical_enabled: false           # true 时启用 openGauss 原生词法表 scene_lexical_v1（支持热更新）
```

**后台执行链路**：
1. 普通记忆完成向量投影后，Outbox 自动投递幂等场景通知。
2. 后台 Worker 按 `(account_id, owner_space)` 聚合有界证据窗口、领取并续租数据库租约，执行预检、聚类决策与质量审核；证据尚不充分时保持 `WAIT`，遇到上游限流 `429` 记录失败并停止当前 Worker。
3. 发布前统一校验租约、场景 `revision` 与成员规范版本。调用 `/api/v1/call/wait_until_idle` 时传入 `"waitScenes": true` 可触发并等待当前用户的场景队列排空。

### 3.2 管理接口与乐观并发控制（`revision`）

所有场景写操作与配置修改均遵循 API Key 鉴权与 `owner_space` 隔离，并强制校验当前 `revision`（并发冲突返回 HTTP `409`，重新读取最新 `revision` 后重试）：

| 方法与路径 | 用途说明 |
| --- | --- |
| `GET /api/v1/scenes?owner_space=user:bob&offset=0&limit=20` | 分页查询场景列表与当前快照 `revision`（`limit` 范围 `1–100`）。 |
| `POST /api/v1/scenes` | 手动创建自定义场景（`member_uris` 须为同租户、同 `owner_space` 下的已索引规范 `ctx://` 记忆，默认最多 64 条）。 |
| `PUT /api/v1/scenes/{scene_id}` | 更新场景标题、描述或成员列表，自动刷新场景向量并保留原有时间边界。 |
| `DELETE /api/v1/scenes/{scene_id}` | 携带 `owner_space` 与当前 `revision` 归档指定场景。 |
| `GET / PUT /api/v1/scenes/configuration` | 查询或**热更新**指定 `owner_space` 的场景参数（携带配置自身的 `revision`，无需重启服务）。 |
| `GET /api/v1/scenes/status` | 查询待处理节点队列深度、运行中任务与限流停止状态。 |
| `POST /api/v1/scenes/flush` | 立即触发待处理证据归并分析（传 `{}` 操作当前用户空间，或显式指定 `owner_space`）。 |

### 3.3 通过记忆前台、已对接 Agent 与 HTTP 体验场景记忆

- **记忆前台直接体验（`/memory-viewer/#scenes`）**：登录 Memory Viewer 后进入左侧 **场景记忆**，在顶部 **记忆范围** 下拉框切换当前用户或 Agent 空间，浏览自动沉淀与自定义场景列表；选中任一场景即可查看来源类型（`自动沉淀` / `自定义场景`）、时间脉络、版本号、场景摘要，并直接点击下方 **关联记忆** 条目跳转到对应原记忆详情。

![Memory Viewer 场景记忆视图：展示场景列表、时间脉络、版本号与关联记忆成员](images/viewer-scenes.png)

- **通过已对接 Agent 体验自动聚类与检索补充**：在同一身份的 Agent 会话中围绕同一项目或发布活动连续写入多条相关事件与实体，待后台聚类完成（或调用下文 `POST /api/v1/scenes/flush` 立即触发）后，在新会话围绕该活动提问，验证同场景下的关联成员被自动补入上下文。

- **通过 HTTP API 手动编排与参数热更新**：先从 Memory Viewer 详情页复制目标记忆的规范 `ctx://` 路径，再执行创建、配置热更新与主动归并：

```bash
# 1. 查询当前空间场景列表及快照 revision
curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/scenes?owner_space=user:bob&offset=0&limit=20"

# 2. 创建自定义场景（将 revision 替换为步骤 1 返回值）
curl -fsS -X POST "$BASE/api/v1/scenes" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "owner_space": "user:bob",
    "revision": 0,
    "title": "订单服务发布准备",
    "description": "汇总发布评审、接口回归与回滚演练记录。",
    "member_uris": ["ctx://acme/users/bob/memories/events/release-review"]
  }'

# 3. 查询配置 revision 并热更新分析触发阈值（无需重启服务）
curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/scenes/configuration?owner_space=user:bob"

curl -fsS -X PUT "$BASE/api/v1/scenes/configuration" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"owner_space":"user:bob","revision":0,"values":{"analysis_trigger_tokens":2048}}'

# 4. 主动触发待处理证据归并并检查队列状态
curl -fsS -X POST "$BASE/api/v1/scenes/flush" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"owner_space":"user:bob"}'

curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/scenes/status?owner_space=user:bob"
```

---

## 4. 效果验证与常见问题排查

### 验收要点

1. **语义图扩展**：验证带依赖关系的连续记忆在 Outbox 消费完毕后可沿 1 跳 / 2 跳补充进检索结果，且跨租户或未授权空间节点不会被扩展暴露。
2. **场景闭环**：在 `/memory-viewer/#scenes` 核对手动创建或自动聚类生成的场景标题、成员列表与版本号；对同一活动再提交查询时，确认同场景关联成员被补入召回。

### 常见问题排查

| 现象 | 根因与排查步骤 |
| --- | --- |
| 语义图无边生成或检索无扩展 | 依次排查：`storage.backend` 与 `graph.backend` 均为 `sql` → 写入时有足够历史候选描述符 → Outbox `PROJECT_GRAPH` 事件已消费 → 目标节点未被修改或删除导致投影失效 → Embedding 配置一致。 |
| 场景写入或配置更新返回 HTTP `409` | 乐观并发版本冲突；先分别调用 `GET /api/v1/scenes`（快照 `revision`）或 `GET /api/v1/scenes/configuration`（配置 `revision`）获取最新版本号后再提交。 |
| 写入多条相关记忆后未自动生成场景 | 调用 `GET /api/v1/scenes/status` 检查待处理节点数与是否触发上游 `429` 限流暂停；若未达到 `analysis_trigger_tokens`，可热调阈值或调用 `POST /api/v1/scenes/flush` 触发分析。 |
| 创建场景报成员无效 | 核对 `member_uris` 均为规范 `ctx://` URI（非 `ogmemory://`），且全部属于当前租户与指定 `owner_space` 下的已索引记忆节点。 |
