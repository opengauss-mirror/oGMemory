# 记忆检索与上下文治理指南

[特性使用指南](README_zh.md) · [文档中心](../README_zh.md) · [检索与上下文设计](../architecture/context-and-skills.md)

本指南说明如何为不同业务场景选择检索模式（分层向量、混合 BM25、无向量）及可选的 JEV 重排与片段筛选，并结合两阶段会话压缩、大工具结果外置化与自适应输出过滤控制上下文窗口长度与 Token 成本。

---

## 1. 适用场景与检索路径选型

在固定预算内兼顾召回准确率与延迟，首先依据部署环境和查询特征选择检索模式：

| 检索模式 | 核心机制 | 适用场景 | 依赖条件 |
| --- | --- | --- | --- |
| **默认分层向量检索（`default`）** | 向量召回 + L0/L1 目录路标分层下钻至 L2 | 常规自然语言问答与跨会话语义召回 | 已配置 Embedding 与向量库 |
| **混合检索（`hybrid_enabled: true`）** | 向量召回 + 倒排词法（openGauss 原生 BM25 / SQLite FTS5）加权 RRF 融合 | 同时覆盖语义改写与精确标识符（项目代号、错误码、接口名） | API 与全部 Outbox Worker 保持一致的 `inverted_index` 配置 |
| **无向量模式（`vector_free`）** | 关闭向量库，直接基于 AGFS 词法/字面核验排序 | 无 Embedding 服务或轻量本地 AGFS 部署 | 需 `storage.backend: agfs`、`hybrid_enabled: false`，且关闭团队空间/代码检索/场景/技能沉淀 |
| **节点重排（`decision_rerank_enabled`）** | 对已有候选排序，指定版本还会过滤低分节点 | 相关记忆已召回但排序靠后 | 有效的 `decision` 配置 |
| **片段筛选（`passage_selection_enabled`）** | 在 Compose 中限制可用原文区间 | 长记忆中仅部分内容有用 | `jev-1.14.0` 或 `typesafe-ai/jev-1.14.0` |

---

## 2. 记忆检索接口与分层读取

### 2.1 四类检索入口对比

| 入口 | 协议 / 路径 | 用途与关键参数 |
| --- | --- | --- |
| 上下文组装 | `POST /api/v1/compose` | 面向对话主链路：按 `tokenBudget` 自动预取记忆并组装可直接送入 LLM 的 `messages`。 |
| 显式查询 | `POST /api/v1/memories/query` | 按自然语言返回命中列表（含 `uri`、`score`、`abstract`、`content_excerpt`），支持 `types`、`top_k`（`1–20`）、`score_threshold`。 |
| 分层读取 | `POST /api/v1/memories/read` | 按精确 `uri` 读取指定层级 `level`：`abstract`（L0）、`overview`（L1）、`content`（L2）或 `all`；`max_chars` 支持 `1–50000`。 |
| MCP 检索工具 | `ogm_query_memory` / `ogm_read_memory` | 协议客户端标准入口，使用 `agent_id`、`session_id` 限定范围；查询返回的 URI 原样传给读取工具。 |

### 2.2 端到端体验：记忆前台、已对接 Agent 与 HTTP 分层读取

#### 方式 A：通过记忆前台（Memory Viewer）直接体验检索

使用用户 API Key 登录 `/memory-viewer/` 后进入左侧 **检索** 视图，输入自然语言问题或精确关键词，可按**返回数量**、**范围**（全部可见记忆 / 指定用户或 Agent 空间）及**更多筛选**（记忆类型、最低分数、Session ID）实时查看语义/混合召回排序分数，并在右侧直接展开命中节点的 **L0 摘要**、**L1 概览** 与 **L2 正文**：

![Memory Viewer 检索视图：展示查询条件、相关度评分与右侧 L0/L1/L2 命中详情](images/viewer-retrieval.png)

#### 方式 B：通过已对接 Agent 体验精准召回与渐进式读取

1. 在已接入原生插件或 MCP 的 Agent 中，使用同一身份分别提交**精确标识符查询**（如服务名 `order-service`、错误码 `ERR-42`）与**同义改写查询**（如“调整到周五上线的核心服务发布前有哪些门禁？”），直观对比开启混合检索（BM25）与 JEV 重排前后的命中准确度。
2. 在接入 MCP 的客户端中，指示 Agent 先调用 `ogm_query_memory` 获取候选 URI 与 `L0` 摘要，再通过 `ogm_read_memory` 按 `abstract → overview → content` 渐进式展开最终需要引用的条目，控制单轮读入字符数。

#### 方式 C：通过 HTTP API 执行分层检索与读取

以下命令演示先查询定位候选摘要，再按命中 URI 精确读取正文：

```bash
# 1. 检索候选实体记忆，获取 uri、score 与 L0 摘要
curl -fsS -X POST "$BASE/api/v1/memories/query" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "agentId": "ops-agent",
    "query": "订单服务的技术栈和发布前检查要求",
    "types": ["entity"],
    "top_k": 5
  }'

# 2. 按命中 URI 读取 L1 概览或 L2 正文（将 URI 替换为步骤 1 返回值）
curl -fsS -X POST "$BASE/api/v1/memories/read" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "agentId": "ops-agent",
    "uri": "<步骤 1 返回的 uri>",
    "level": "content",
    "max_chars": 12000
  }'
```

### 2.3 确定性证据片段与 `case` 归属消歧

- **`deterministic` `message_evidence`**：使用确定性抽取引擎时，检索与上下文组装可附带受预算约束的 `message_evidence`，直接引用原始消息片段，便于核对原话依据而非仅依赖摘要。
- **`owner_scope` / `owner_agent_id` 消歧**：读取共享短 URI 或跨多个可见 Agent 空间的 `case` 节点时，在 `POST /api/v1/memories/read` 请求体中显式传入 `"owner_scope": "user"` 或 `"owner_agent_id": "<agent_id>"`（或使用带明确空间前缀的规范 URI），避免多 Agent 同名案例产生归属歧义。

---

## 3. 检索模式配置

`retrieval.expand_hierarchy`（默认 `true`）控制是否沿 L0/L1 目录节点分层下钻；设为 `false` 时仅检索 L2 叶子节点，可减少检索步骤但可能漏掉依赖目录摘要命中的长文档（实例级配置，修改后须重启全部 Worker）。

### 3.1 混合检索（向量 + openGauss 原生 BM25 / SQLite FTS5）

API 服务与所有 Outbox Worker 必须配置相同的 `inverted_index`：

```yaml
retrieval:
  mode: default
  hybrid_enabled: true
  expand_hierarchy: true
  vector_top_k: 100
  lexical_top_k: 50
  rrf_k: 60
  semantic_weight: 1.0
  lexical_weight: 1.0
  inverted_index:
    provider: opengauss_native       # openGauss 7.0.0-RC3/LTS 原生 BM25；或改用 sqlite_fts
    options:
      connection_string: "host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=CHANGE_ME"
      table_name: lexical_index_opengauss_native
      # provider 为 sqlite_fts 时改配：
      # path: /data/ogmemory/lexical.db
```

### 3.2 无向量模式（`vector_free`）

```yaml
retrieval:
  mode: vector_free
  hybrid_enabled: false
  agfs_fts_ranker: literal           # literal（核验文本匹配排序）或 sqlite_bm25（FTS5 BM25 排序）
  inverted_index:
    provider: sqlite_fts             # sqlite_fts（进程内临时 FTS5）或 none（直接扫描 AGFS）
```

### 3.3 节点重排与片段筛选

先按[决策模型参考](../integrations/backends/decision-models_zh.md)配置模型和服务凭据。在已有重排部署上，先检查模型名是否支持筛选。若只希望减少长记忆中的无关正文，可单开筛选。

```yaml
retrieval:
  decision_rerank_enabled: false
  passage_selection_enabled: true
```

用同一身份、问题和预算对比原生与开启后的 Compose 上下文，检查目标事实和补充线索是否保留。分别记录回答模型输入、决策调用用量及耗时。若关键记忆从未进入候选集，先检查召回范围与权限。详见[设计与失败行为](../architecture/decision-retrieval_zh.md)。

---

## 4. 会话上下文管理与两阶段压缩

### 4.1 生命周期链路与滚动压缩配置

标准对话接入链路为：**`POST /api/v1/prefetch`（可选预热） → `POST /api/v1/compose`（按 `tokenBudget` 组装 `messages`） → 调用业务 LLM → `POST /api/v1/after_turn`（提交轮次） → `POST /api/v1/dispose`（会话结束释放状态）**。

```yaml
memory:
  prefetch_enabled: true
  prefetch_top_k: 5
  rolling_compress_enabled: true
  compact_prepare_token_ttl: 300
```

### 4.2 两阶段压缩操作流程

不同宿主插件在压缩 Hook 中实际执行的后端操作存在差异（详见 [AI Agent 能力矩阵](../integrations/agents/README_zh.md)）：

| 宿主插件 | 触发 Hook / 入口 | 实际调用的 oGMemory 操作 | 压缩行为 |
| --- | --- | --- | --- |
| **OpenClaw** | Context Engine `compact()` | `POST /api/v1/prepare_compaction` →（接管开启时）`POST /api/v1/compact`（携带 `prepareToken`） | **两阶段接管**：默认 `compactTakeoverEnabled: true` 时由 oGMemory 生成摘要并持久化本地压缩边界；设为 `false` 时仅准备抽取，最终压缩交回 OpenClaw runtime。 |
| **Codex** | `PreCompact` + `PostCompact` | `PreCompact` 调用 `/api/v1/prepare_compaction` 缓存令牌；`PostCompact` 携 `prepareToken` 调用 `/api/v1/compact` | **两阶段同步**：按两阶段协议完成抽取准备与压缩提交，上下文裁剪由宿主执行。 |
| **QwenPaw** | 自动压缩中间件与手动 `/compact` 钩子 | 补交待写入 `/api/v1/after_turn` 后直接调用 `POST /api/v1/compact` | **直接压缩**：不经过 `prepare_compaction`，本地裁剪沿用 QwenPaw 原生策略。 |
| **Hermes Agent** | `on_pre_compress` | 等待写入与索引空闲（`/api/v1/call/wait_until_idle`）后直接调用 `POST /api/v1/compact` 与 `/api/v1/dispose` | **直接压缩**：不经过 `prepare_compaction`，压缩后提交并释放会话。 |
| **Claude Code** / **OpenCode** | `PreCompact` / `experimental.session.compacting` | 同步刷新未落盘对话至 `POST /api/v1/after_turn` 并上报 `pre_compact` Trace | **仅压缩前写回**：不调用 `prepare_compaction` 或 `compact`，压缩由宿主完成。 |

- **验证两阶段流程的路径**：如需验证 `prepare_compaction → compact`（含一次性 `prepareToken` 消费），请使用 **OpenClaw**（完整两阶段接管）、**Codex**（`PreCompact` + `PostCompact`）或下方 **HTTP API**；压缩完成后继续追问会话中的未决待办，验证任务上下文连续保留。
- **通过 HTTP API 手动执行两阶段压缩**：长会话接近窗口上限时，按顺序调用 `prepare_compaction` → `compact` 在确保增量抽取不丢失的前提下生成摘要并回收历史 Token（两步须保持同一 `agentId`、`sessionId` 与摘要参数）：

```bash
# 阶段 1：准备压缩并获取一次性 prepareToken
TOKEN=$(curl -fsS -X POST "$BASE/api/v1/prepare_compaction" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","sessionId":"release-s1","summaryMaxChars":2000,"shortTermIndexMode":"sync"}' \
  | jq -er '.prepareToken')

# 阶段 2：凭令牌执行压缩并返回压缩后上下文
curl -fsS -X POST "$BASE/api/v1/compact" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d "{\"agentId\":\"ops-agent\",\"sessionId\":\"release-s1\",\"prepareToken\":\"$TOKEN\",\"tokenBudget\":8000,\"summaryMaxChars\":2000,\"shortTermIndexMode\":\"sync\"}"
```

---

## 5. 大工具结果治理与输出优化

### 5.1 大工具结果外置化 v2 与 Artifact 精确召回

启用后，超过 `single_result_chars`（默认 `20000`）的工具输出在送入模型前外置为会话级持久化 Artifact，上下文中仅注入有界摘要与关键存根；需要细节时再按关键词检索或按字节范围精确回查原文（设计细节见 [大工具结果外置化说明](../../features/tool_result_externalization/README.md)）。

- **通过已对接 Agent 体验**：在支持首次视图治理的宿主插件（如 OpenClaw Context Engine）中开启下方配置，让 Agent 执行返回超长测试或构建日志的命令（字符数 > `20000`），再追问日志尾部的具体报错行，观察上下文未因超长日志膨胀且 Agent 能经由 Artifact 召回准确引用原始报错。
- **服务端配置与 HTTP 调试接口**：

```yaml
tool_result_externalization:
  enabled: true
  first_view_enabled: true           # 工具返回后、模型首次可见前即执行外置治理
  single_result_chars: 20000
  synopsis_max_chars: 2000
  stub_summary_turn_chars: 12000
  read_default_bytes: 32768
```

```bash
# 1. 首次视图治理（宿主适配器在工具返回后、下次调用 LLM 前执行）
jq -n '{agentId:"ops-agent", sessionId:"s1", adapterId:"cli-host", turnId:"t1",
  toolCallId:"c1", toolName:"run_tests",
  content:[{type:"text",text:(("test passed\n" * 3000) + "AssertionError: ERR-42")}]}' |
  curl -fsS "$BASE/api/v1/govern_first_view_tool_result" \
    -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" --data-binary @-

# 2. 列举该会话的 Artifact、按关键词定位及按字节范围读取原文
curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/sessions/s1/tool-results?agentId=ops-agent"

curl -fsS -X POST "$BASE/api/v1/sessions/s1/tool-results/search" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","query":"AssertionError","top_k":5}'

curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/sessions/s1/tool-results/<artifact_id>?agentId=ops-agent&offset_bytes=0&length_bytes=32768"
```

### 5.2 TTL 缓存延迟与自适应 `Read` / `Bash` 输出过滤

- **TTL 缓存延迟（Cache-Delay）**：在 Prompt Prefix 缓存空闲窗口（`idle_ttl_seconds`）内延迟压缩中等体积工具结果，保护上游 LLM KV-Cache 命中率（详见 [工具结果优化说明](../../features/tool_result_optimization/README.md)）：

```yaml
tool_result_optimization:
  cache_delay:
    enabled: true
    delayed_result_chars: 2000
    idle_ttl_seconds: 300
```

- **自适应 `Read` / `Bash` 输出过滤**：自动识别测试报告、Git Diff、错误堆栈与通用日志并按类别裁剪冗余行，同时保留可回查完整原文的 `memory_uri`：

```yaml
features:
  tool_output_filter:
    enabled: true
    read_enabled: true
    bash_enabled: true
    adaptive_enabled: true
    read_min_chars: 8000
    bash_min_chars: 8000
```

对应接口为 `POST /api/v1/filter_read`（`relative_path`、`content`）、`POST /api/v1/filter_bash`（`command`、`output`、`exit_code`），以及按返回的 `memory_uri` 恢复完整原文的 `POST /api/v1/tool_output_original`。

---

## 6. 效果验证与常见问题排查

### 验收要点

1. **检索对比基准**：固定数据集、身份与 `top_k`，分别使用精确标识符查询和同义改写查询，记录目标 URI 排名、读入字符数及引用原句；在 Memory Viewer **检索** 页以相同范围交叉核对。
2. **压缩连续性**：通过 OpenClaw、Codex 或 HTTP API 执行两阶段压缩后继续追问会话中的未决待办，验证核心任务约束与状态未丢失。
3. **Artifact 保真**：对触发外置化的长日志执行 `/tool-results/search` 与字节区间读取，核对摘要省略的尾部错误行可完整还原。

### 常见问题排查

| 现象 | 根因与排查步骤 |
| --- | --- |
| 精确关键词或错误码漏召回 | 检查是否开启 `retrieval.hybrid_enabled: true`，并确认 API 服务与所有 Outbox Worker 加载了相同的 `inverted_index` 配置；存量数据需确认已重建或补齐词法索引。 |
| `vector_free` 启动报错或结果为空 | 确认 `storage.backend: agfs`、`retrieval.hybrid_enabled: false`，且已关闭团队空间、代码检索、场景记忆与技能沉淀等依赖向量库的扩展模块。 |
| 超长工具日志仍全量进入模型上下文 | 核对 `tool_result_externalization.enabled` 与 `first_view_enabled` 均为 `true`，输出长度超过 `single_result_chars`，且宿主适配器在工具返回与下次模型调用之间正确调用了 `/api/v1/govern_first_view_tool_result`。 |
| 两阶段压缩 `compact` 返回令牌失效 | `prepareToken` 为一次性令牌且受 `compact_prepare_token_ttl`（默认 300 秒）限制；超时或参数不一致需重新调用 `/api/v1/prepare_compaction` 获取新令牌。 |
