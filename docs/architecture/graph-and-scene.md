# 记忆关系图与场景运行时设计

[架构设计总览](README_zh.md) · [文档中心](../README_zh.md)

本文描述 oGMemory 的三套结构化关联子系统：面向文本记忆检索扩展的 **SQL 语义关系图（`SemanticContextGraph`）**、面向多模态与跨层级证据溯源的 **异构图记忆（`MemoryGraph`）**，以及面向高阶活动聚合的 **场景记忆运行时（`Scene Runtime`）**。

---

## 1. SQL 语义关系图（`SemanticContextGraph`）

`SemanticContextGraph` 是可选的 SQL 关系扩展层，在不引入检索期 LLM 调用的前提下，为相关记忆提供有界图谱邻居扩展。

### 1.1 数据与隔离模型

- **节点与有向边**：基于已有 `ContextNode` URI 维护类型化关系边（`from_uri`、`to_uri`、`relation_type`、`weight`、`reason`），严格附带 `account_id` 与 `owner_space` 边界。
- **异步写入**：记忆抽取产出关系边后，通过 Outbox `UPSERT_RELATION` 事件异步落库；源节点归档或删除时级联屏蔽失效边。

### 1.2 检索期有界扩展

- **一跳扩展**：对种子检索命中的高置信记忆沿出边/入边拉取授权邻居节点，并受邻居数量与分数下限约束。
- **受保护两跳扩展**：在严格预算与去重保护下允许二跳桥接，同时为直接检索命中的证据保留独立配额，防止图扩展淹没直接匹配结果。
- **在线一致性**：图邻居进入结果组装前统一经过 `ContextReader.read_many` 权限与 Dreaming 有效事实校验，已退役或跨权限邻居自动过滤。

---

## 2. 异构图记忆（`MemoryGraph`）

`MemoryGraph`（`providers/graph/`、`SQLGraphStore`）面向文本与多模态记忆构建完整可追溯的三层证据图谱：

```mermaid
flowchart LR
    Raw["RawNode<br/>PROMPT / IMAGE / VIDEO /<br/>DOCUMENT / WEBPAGE / AUDIO"] -->|EXTRACTED_FROM| Ext["ExtractedNode<br/>算子结构化产出与状态机"]
    Ext -->|SUPPORTS| Mem["MemoryNode<br/>聚合记忆节点"]
    Mem -->|EVOLVES| Mem2["MemoryNode (v2)<br/>演进链"]
    Raw -->|REFERENCES| Raw2["Child RawNode<br/>采样帧 / 提取音轨"]
```

### 2.1 节点、边与幂等性

- **三层节点**：
  - `RawNode`：承载原始输入及媒体切片（`PROMPT` / `IMAGE` / `VIDEO` / `DOCUMENT` / `WEBPAGE` / `AUDIO`）。
  - `ExtractedNode`：记录算子结构化输出、置信度与处理状态。
  - `MemoryNode`：承载整合后的长期记忆与版本演进链。
- **四类有向边**：`EXTRACTED_FROM`、`SUPPORTS`、`EVOLVES`、`REFERENCES`。
- **确定性 ID**：全部节点 ID 由 `sha1(typed_seed)[:32]` 按租户作用域派生，确保多轮重跑与断点恢复严格幂等。

### 2.2 增量 PageRank 与证据溯源链

- **事务内增量 PageRank**：新建边时在 SQL 事务内调用 `calculate_pagerank_incremental()` 增量更新受影响节点及其一跳邻居的 PageRank 分值。
- **置信度派生**：`confidence = min(1.0, len(supporting_node_ids) * 0.1 + pagerank * 0.5)`。
- **受限溯源查询**：`get_supporting_chain()` 使用深度上限为 5 的递归 CTE 输出完整 `Memory → Extracted → Raw` 证据链，防止环路查询放大。

### 2.3 图租户隔离与存量归属迁移

图节点按账号和所有者授权，读写图关系需要同时具备两个端点的可见权限。
SQL 算子与主服务共用连接池。配置 `storage.schema_connection_string` 后，图表及共库向量索引由 schema 所有者初始化，
算子请求使用 `storage.connection_string` 中的应用角色。
对历史节点，管理员可以依据可信的业务记录恢复归属。等待确认归属的节点由该账号的管理员处理。

#### 切换数据库对象所有者

旧版由应用角色建表时，在启用独立 schema 连接前停写，备份数据库，并由数据库管理员核对应用 schema 中各业务对象的现有所有者。
将主服务负责初始化的存量对象交接给新 schema 所有者。以下是图对象的交接，示例中的 schema 和角色须替换为实际名称。

```sql
BEGIN;
ALTER TABLE ogmemory.graph_nodes OWNER TO ogmemory_schema_owner;
ALTER TABLE ogmemory.graph_edges OWNER TO ogmemory_schema_owner;
ALTER FUNCTION ogmemory.update_graph_node_timestamp()
    OWNER TO ogmemory_schema_owner;
ALTER FUNCTION ogmemory.calculate_pagerank_incremental(uuid, double precision, integer)
    OWNER TO ogmemory_schema_owner;
ALTER FUNCTION ogmemory.get_node_neighbors(uuid, text[])
    OWNER TO ogmemory_schema_owner;
ALTER FUNCTION ogmemory.get_supporting_chain(uuid)
    OWNER TO ogmemory_schema_owner;
COMMIT;
```

若旧应用角色已创建过 `graph_edge_endpoints_visible(text, uuid, uuid)`，同样用
`ALTER FUNCTION ogmemory.graph_edge_endpoints_visible(text, uuid, uuid) OWNER TO ogmemory_schema_owner`
完成交接。配置独立 schema 连接后启动服务，确认初始化完成，再用应用角色执行图读写。

#### 恢复历史节点归属

升级后，用 schema 所有者连接应用所在的数据库和 schema。将示例中的账号、节点 UUID 和归属替换为已核实的值。每个事务仅处理一个账号。

```sql
BEGIN;
SELECT set_config('app.account_id', 'account-a', true);
SELECT set_config('app.scope_mode', 'tenant_admin', true);

SELECT node_id FROM graph_nodes
WHERE account_id = 'account-a' AND owner_space = '';

UPDATE graph_nodes SET owner_space = 'user:alice'
WHERE account_id = 'account-a' AND owner_space = ''
  AND node_id = '11111111-1111-4111-8111-111111111111'
RETURNING node_id, owner_space;
COMMIT;
```

提交后以该所有者的应用身份读取已迁移节点及两个端点都已归属的关系，确认结果与登记的业务记录一致。

---

## 3. 场景记忆运行时（`Scene Runtime`）

场景记忆（`scene/`）用于将同一项目、事件或连续活动分散在多轮对话与多条原子记忆中的碎片信息，自动或手动聚合为高阶结构化场景快照（`SceneSnapshot`）。

### 3.1 存储与配置边界

- 复用 `SQLContextFS` 连接池（支持 PostgreSQL 及 [openGauss](../OGMEMORY_ENV.md#opengauss-700-版本兼容性与空库验收)），持久化场景快照、聚合任务、通知去重键与每 owner 配置历史。
- 可选启用场景词法索引（`scene.options.lexical_enabled: true`），复用已配置的 openGauss 原生 BM25 provider，独立表名为 `scene_lexical_v1`，且支持按 `(account_id, owner_space)` 运行时热更新。

### 3.2 Outbox 租约驱动聚类流水线

```mermaid
flowchart TD
    Proj["普通记忆完成向量投影"] --> Notify["Outbox 投递幂等场景通知"]
    Notify --> Win["按 (account_id, owner_space) 聚合待分析窗口<br/>(analysis_trigger_tokens · max_pending_nodes)"]
    Win --> Lease["领取数据库任务租约并定期续租"]
    Lease --> Pre["预检：补查同范围节点与原文证据"]
    Pre --> Decide{"证据是否充分？"}
    Decide -->|不充分| Wait["进入 WAIT 状态等待后续证据"]
    Decide -->|充分| Cluster["受 max_llm_calls_per_batch 约束执行聚类与质量审核"]
    Cluster --> CAS["乐观 revision CAS 发布 SceneSnapshot"]
```

- **限流熔断**：上游模型返回 HTTP `429` 时立即记账并停止当前 Worker 批次，避免重试雪崩。
- **进程恢复**：服务重启后从持久化任务表、去重键与配置历史恢复未完成分析窗口。

### 3.3 乐观 `revision` CAS 与检索增强

- **并发控制**：每个 `owner_space` 维护全局单调递增的 `revision`；无论是后台聚类发布，还是通过 `/api/v1/scenes*` 手动创建/编辑/归档场景，均校验任务租约、场景 `revision` 与成员记忆版本，并发冲突返回 HTTP `409`。
- **检索融合**：查询时综合场景语义向量、可选 `scene_lexical_v1` 词法命中及直接成员反查，补充同场景关联节点的同时保护直接召回证据配额；前台在 Memory Viewer 的 `/memory-viewer/#scenes` 提供分页浏览与成员详情跳转。
