# 记忆写入与异步索引设计

[架构设计总览](README_zh.md) · [Dreaming 设计](dreaming.md) · [文档中心](../README_zh.md)

本文描述 oGMemory 的记忆抽取、实体与偏好卡片规范、两阶段节点处理、持久写回执、Outbox 异步索引同步及 `DirectorySummarizer` 目录摘要流水线设计。后台跨节点整理、时态事实与召回快照复用见 [Dreaming 设计](dreaming.md)。

---

## 1. 端到端写入管线

```mermaid
flowchart LR
    In["对话轮次 / 显式写入<br/>(/after_turn · /memories/write)"] --> Src["1. 原文持久化与写回执登记<br/>(Archive + Receipt)"]
    Src --> Ext["2. 抽取引擎<br/>fast / eager / lazy / deterministic"]
    Ext --> Card["3. 卡片校验与两阶段节点处理<br/>(card_format / node_processing)"]
    Card --> Route["4. PolicyRouter 作用域路由<br/>(user:* / agent:*)"]
    Route --> Commit["5. ContextWriter 原子落盘<br/>(SQL / AGFS 4 步写序)"]
    Commit --> Outbox["6. Outbox 事件登记<br/>(UPSERT / DELETE / MOVE / DREAM_MEMORY)"]
    Outbox --> Idx["7. IndexService 异步投影<br/>(Vector + BM25 + DirectorySummarizer)"]
```

### 抽取模式分工

| 模式（`memory.extraction.mode` / `engine`） | 执行机制 | 适用场景 |
| --- | --- | --- |
| **`fast`（默认）** | 单次 LLM 调用同时产出新记忆卡片、已读卡片更新决策与会话摘要 | 生产环境低延迟、低 Token 成本默认路径 |
| **`eager`** | 预取相关记忆后执行全量结构化抽取 | 注重高召回完整度的批量写入 |
| **`lazy`** | 有界轮次 ReAct 循环按需调用内部只读工具查阅旧记忆后再抽取 | 复杂实体演进与精确增量更新 |
| **`deterministic`（`engine: deterministic`）** | 基于规则与 spaCy 词法管线提取结构化记忆与原文 `message_evidence` | 无 LLM 依赖、可完全复现的确定性场景 |

---

## 2. 实体与偏好卡片规范（`card_format_enabled`）

启用 `memory.extraction.card_format_enabled: true`（或 `OGMEM_CARD_FORMAT_ENABLED=true`）后，写入前强制校验实体与偏好卡片结构：

- **统一分层格式**：
  - `abstract`（L0）：单行紧凑摘要，用于向量/词法召回。
  - `overview`（L1）：结构化要点，每条核心事实占一个 `- ` 列表项。
  - `content`（L2）：
    - **实体卡（`entity`）**：一个 `# H1` 展示名 + 可选导语 + 具名 `## H2` 分区及其事实列表项。
    - **偏好卡（`preference`）**：一个 `# H1` 主题 + 偏好事实列表项。
- **双阶段校验与降级恢复**：
  - 校验分别在候选筛选后（checkpoint 确认前）与节点构建完成（落盘前）执行。
  - 若格式不合法，原始对话切片已预先落盘；任务进入持久化抽取恢复队列（同步轮次返回 `ok=true, status=queued, reason=memory_card_format`）。
  - 恢复器复用原请求标识与源批次，最多执行 2 次带校验错误反馈的重生成重试（与模型瞬态错误 3 次退避重试独立计数）；重试耗尽后基于原始对话生成带 `memory_extraction_degraded=true` 标记的确定性归档，保证源内容零丢失。
  - 服务启动时自动扫描未完成源批次并恢复执行（自定义宿主可通过 `MemoryService.start_extraction_recovery()` 接入）。

---

## 3. 两阶段主题节点处理（`node_processing_enabled`）

在 `eager` 或 `lazy` 模式下启用 `memory.extraction.node_processing_enabled: true` 后，抽取与节点归并拆分为两阶段：

1. **阶段 A（按抽取温度生成草稿）**：保留跨分片的互补实体/偏好草稿及完整聚焦窗口（含相邻轮次与源时间锚点），并将草稿持久化至 checkpoint。
2. **阶段 B（temperature = 0 确定性主题归并）**：
   - 按 `(category, owner, scope, preference_holder)` 分区。
   - 读取分页身份目录，优先执行精确/词法匹配，大目录辅以向量预取，读取候选完整快照；超出预算的草稿批次按共享工作快照顺序执行。
   - 单次有界工具调用将草稿归类为 `create / update / noop / defer`：已有节点通过局部精确编辑与整卡重摘要更新，新建节点在批次内使用临时标识并在最终落盘时分配唯一存储 URI；已确认别名写入路由与对象别名元数据。
   - 同 `(owner, category)` 持有身份写屏障（不同 owner 可并发），遇到写入前版本冲突时创建新 checkpoint 修订、刷新节点快照并重跑阶段 B。

---

## 4. 持久化写回执与幂等语义

- 每次写入请求（携带 `client_request_id` 或服务端生成的请求标识）在落盘前生成持久化回执记录（AGFS 位于 `memories/.write_operations/`，SQL 位于对应回执表）。
- 相同 `client_request_id` 重试直接重放已有状态（`ACCEPTED` / `BUFFERED` / `COMPLETED`），不重复产生记忆卡片与重复索引事件。
- 业务调用方以最终态及 `wait_until_idle` / 恢复任务状态判断写入结算，不将异步受理视为已完成落盘。

---

## 5. Outbox 异步索引同步

为解耦在线写入延迟与向量/词法索引更新，所有节点变更采用 **Transactional / File-Based Outbox** 模式：

```mermaid
flowchart LR
    Writer["ContextWriter"] -->|"1. 提交节点正文与状态"| Store["SQL / AGFS"]
    Writer -->|"2. 登记 OutboxEvent"| OB["outbox_events / .outbox/"]
    Store -.->|"SQL LISTEN/NOTIFY"| Listener["SQLNotifyListener"]
    Listener --> Worker["IndexService Worker"]
    OB -->|"定时轮询 / 抢占租约"| Worker
    Worker -->|"3. 向量化 & 倒排写入"| Engines["VectorIndex + InvertedIndex"]
    Worker -->|"4. 触发目录摘要"| DS["DirectorySummarizer"]
    Worker -->|"5. 触发后台整理"| DR["Dreaming (DREAM_MEMORY)"]
    Worker -->|"超最大重试转入"| DLQ["DLQ 死信队列"]
```

### 事件类型与载荷契约

| `event_type` | `payload` 关键字段 | 消费行为 |
| --- | --- | --- |
| `UPSERT_CONTEXT` | `records`（序列化 L0/L1/L2 `IndexRecord` 列表） | 计算 Embedding 并幂等写入向量库与词法倒排索引；必要时触发 `DirectorySummarizer` 与 `DREAM_MEMORY` |
| `DELETE_CONTEXT` | `{}` | 按 URI 删除向量与词法投影 |
| `MOVE_CONTEXT` | `{"new_uri": "ctx://..."}` | 迁移索引条目至新 URI 并清理旧条目 |
| `UPSERT_RELATION` | `{"edges": [...]}` | 增量同步语义关系边 |
| `DREAM_MEMORY` | `{"version", "review_only", "restore"}` | 交由 Dreaming Worker 执行复核、等价/互补合并、时态与生命周期维护 |

### 消费可靠性保障

- **即时唤醒 + 巡检兜底**：SQL 存储下由 `SQLNotifyListener` 监听数据库 `LISTEN/NOTIFY` 实现亚秒级唤醒；AGFS 存储下由 Worker 按 `index.interval` 轮询 `.outbox/`。
- **幂等投影与死信隔离**：`IndexRecord.id` 为确定性哈希，重复消费覆盖写无副作用；超过 `MAX_RETRY` 的坏事件迁入 `.outbox/dlq/`（或 SQL `FAILED` 状态）并记录原因，不阻塞队列头部。

---

## 6. `DirectorySummarizer` 分层目录摘要流

当目录内子节点新增、更新或归档并完成索引投影后，`DirectorySummarizer` 自底向上维护目录级 L0（`.abstract.md`）与 L1（`.overview.md`）：

1. **脏目录聚合**：收集同一父目录下的子节点变更并去抖合并，避免批量写入期间重复摘要。
2. **摘要合成与回写**：汇总活跃子节点的 L0/L1，生成父目录摘要与概览并写回 `ContextFS`，随后登记父目录级 `UPSERT_CONTEXT` 事件供分层检索（`HierarchicalSearcher`）使用。
3. **异常隔离**：摘要生成失败仅记录告警并等待下一次巡检补偿，不影响底层 L2 节点可用性。
