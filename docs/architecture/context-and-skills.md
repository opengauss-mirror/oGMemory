# 检索、上下文编排与技能沉淀设计

[架构设计总览](README_zh.md) · [文档中心](../README_zh.md)

本文描述 oGMemory 的分层混合检索管线、8 槽位上下文编排与两阶段压缩、大工具结果外置化 v2 与自适应输出过滤、Trace 驱动技能沉淀（Worked Examples IR）以及 Agent 工具/经验记忆架构。

---

## 1. 分层与混合检索架构

```mermaid
flowchart LR
    Q["Query + RequestContext"] --> QP["QueryPlanner<br/>查询分类与范围解析"]
    QP -->|"Vector Top-K"| Vec["VectorIndex<br/>(openGauss / Milvus / Chroma)"]
    QP -->|"Lexical Top-K"| Lex["InvertedIndex<br/>(openGauss BM25 / SQLite FTS5)"]
    Vec & Lex --> RRF["Weighted RRF 融合<br/>(vector_top_k / lexical_top_k / rrf_k)"]
    RRF --> Hier["HierarchicalSearcher<br/>L0 种子 → L1 目录导航 → L2 渐进展开"]
    Hier --> Rerank["可选 Jev 决策重排<br/>(decision_rerank_enabled)"]
    Rerank --> Read["ContextReader.read_many<br/>权限校验 + Dreaming 有效事实快照复用"]
    Read --> Out["已排序 RetrievedBlock 列表"]
```

### 核心设计要点

- **L0 / L1 / L2 渐进披露**：默认先召回 L0（`abstract`），结合目录级 L1（`overview`）做层级扩展（`retrieval.expand_hierarchy: true`），仅对高分候选加载 L2 正文，避免无效长文本挤占上下文窗口。
- **双模式检索**：
  - `default` 模式：支持纯向量检索，或在 `retrieval.hybrid_enabled: true` 下以 RRF 融合向量与词法倒排（`opengauss_native` / `sqlite_fts`）。
  - `vector_free` 模式：搭配 AGFS 存储运行，省略 Embedding 与向量库，直接基于 `sqlite_fts`（支持 `literal` 或 `sqlite_bm25` 排序）、`opengauss_native` 或 AGFS 字面扫描检索。
- **Jev 兼容决策重排**：启用 `retrieval.decision_rerank_enabled: true` 且配置 `decision` 块后，使用独立决策模型对候选证据重排并控制旧记忆读取阈值（`read_probability_threshold`），详见 [决策模型参考](../integrations/backends/decision-models_zh.md)。

---

## 2. 上下文组装与两阶段压缩

### 2.1 8 槽位预算编排（`POST /api/v1/compose`）

`compose` 按优先级与弹性配额将静态记忆、会话状态、动态证据与当前对话组装进 `tokenBudget`：

| 槽位优先级 | 预算分组 | 伸缩策略 | 注入内容 |
| :---: | --- | --- | --- |
| `1`–`2` | `identity_and_policy` | 固定保留 | 系统规则与稳定用户画像（`identityContext`） |
| `3`–`5` | `session_and_task` | 可控裁剪 | 当前会话摘要（`sessionContext`）、任务状态（`taskContext`）、待办闭环（`openLoops`）与不确定项（`uncertainties`） |
| `6`–`7` | `episodic_and_skills` | 按预算截断 | 情景记忆（`episodicContext`）与命中技能摘要 |
| `8`（弹性） | `working_set` | 可降级 / **可扩展** | `retrievedEvidence`（本轮动态检索证据与 `message_evidence`） |

所有注入的记忆消息均携带 `"_ogmem": true` 标记，客户端保持原始对话消息顺序并将其作为参考上下文提供给模型。

### 2.2 滚动压缩与两阶段压缩接管

长会话采用 **两阶段压缩协议** 保证边界前原话在裁剪前完成抽取与摘要：

1. **`POST /api/v1/prepare_compaction`**：接收待压缩消息前缀，执行同步增量抽取并签发进程内一次性 `prepareToken`（受 `compact_prepare_token_ttl` 约束，默认 300 s）。
2. **`POST /api/v1/compact`**：消费 `prepareToken`（单次有效，重放返回错误），返回压缩摘要与估算 Token 变化，同时更新会话归档游标。

> 因会话缓冲与 `prepareToken` 存放在服务进程内存中，多实例部署须按 `sessionId` 配置粘性路由。

---

## 3. 大工具结果外置化 v2 与自适应输出过滤

### 3.1 大工具结果外置化（`tool_result_externalization`）

为防止超大命令行输出、日志或文件内容撑爆上下文窗口，系统在 **First-View（工具返回后、首次送入模型前）** 与 **`after_turn`** 双边界执行外置治理：

- **外置触发与存储**：单条工具结果超过 `single_result_chars`（默认 `20,000`）时，将原始字节持久化为受租户与会话隔离的 Artifact，并替换为有界结构化存根（包含 `synopsis`、`key_facts`、`selected_evidence`、`retained_records`、`coverage` 与 `artifact_id`）。
- **两级字符预算**：单条存根共享 `synopsis_max_chars`（默认 `2,000`），同语义轮次（`semantic_turn_mode: user_message`）内全部存根共享 `stub_summary_turn_chars`（默认 `12,000`）。
- **按需精确召回**：模型后续可通过分块搜索（`search_chunk_bytes` / `search_overlap_bytes` / `search_deadline_ms`）与字节区间读取（`read_default_bytes`）按需拉取原始片段，避免重复执行工具。

### 3.2 TTL 缓存延迟与自适应 `Read`/`Bash` 过滤

- **Cache Delay（`tool_result_optimization.cache_delay`）**：在 Prompt Cache 有效窗口（`idle_ttl_seconds`）内延迟裁剪超过 `delayed_result_chars` 的结果，最大化 KV-Cache 命中率。
- **自适应输出过滤（`features.tool_output_filter`）**：按输出类型（测试日志 `test_max_lines`、差异 `diff_max_lines`、错误堆栈 `error_max_lines`、通用输出 `generic_max_lines`）保留首尾与关键诊断行，控制单次输出不超 `output_max_chars`。

---

## 4. Trace 驱动技能沉淀与 Agent 经验记忆

### 4.1 技能沉淀（`skills.sedimentation`）

```mermaid
flowchart LR
    Hooks["Agent 宿主 Hooks<br/>(/trace/events · traceMessages)"] --> Trace["Canonical Trace<br/>(脱敏 + turn_end / session_end)"]
    Trace --> Score["质量评分器<br/>(turn_score_threshold)"]
    Score --> IR["Worked Examples IR<br/>(首条成功轨迹结构化抽取)"]
    IR --> Dedup["语义查重与演进<br/>(semantic_update / semantic_hold)"]
    Dedup --> Review["审核与发布状态机<br/>(draft → pending → published)"]
    Review --> Sync["MCP 技能工具 & ogmem skill 同步"]
```

- **内容准入**：Trace 钩子须开启 `OGMEM_TRACE_CAPTURE_CONTENT=1`；缺少非空用户与助手内容的轮次在调用 LLM 前直接拒绝。
- **并发与租约**：SQL 存储支持多实例租约协作（`lease_seconds`、`account_workers`）；AGFS 存储启用技能沉淀时须保持 `service.workers: 1`。
- **包上传与校验**：支持 JSON 与 ≤ 20 MiB ZIP 技能包导入校验，发布后可通过 7 个 MCP 技能工具或 `ogmem skill` CLI 同步至本地 `~/.agents/skills`。

### 4.2 Agent 工具与经验记忆（`agent_memory`）

启用 `agent_memory.enabled: true`（或 `OGMEM_AGENT_MEMORY_ENABLED=true`）后，系统从已完成的执行轨迹中异步提炼两类 Agent 空间长期记忆：

- **工具记忆（`tool_memory` / `tool_evidence`）**：记录特定工具的参数约束、权限边界、常见失败模式与成功调用范式。
- **任务经验（`experience`）**：提炼跨会话可迁移的问题排查与解决策略。
- **精确溯源（`unit_key`）**：每条结构化记录保留独立 `unit_key` 与 Trace grounding 原文引用，支持 Dreaming 按 unit 粒度复核置信度、去重并在召回时通过 `ContextReader.read_many` 共享节点快照。
