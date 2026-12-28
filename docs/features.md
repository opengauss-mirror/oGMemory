# oGMemory 特性与用户使用指南

[English](features_en.md) | 中文

oGMemory 是面向 AI Agent 与企业应用的多租户长期记忆与上下文管理引擎，帮助系统持久化长期记忆、在长会话中治理上下文、从执行轨迹中沉淀经验与技能，并统一接入代码仓库、外部知识库、多模态内容、团队共享空间以及可视化工作台（Memory Viewer 与 memoryBot）。

> 本文档聚焦**面向产品用户的能力说明、配置片段、HTTP / CLI 用法与界面操作流程**；底层系统架构与协议细节请参阅 [架构与设计文档](architecture/README_zh.md)，完整部署与环境变量请参阅 [快速开始](QUICKSTART_zh.md) 与 [配置说明](OGMEMORY_ENV.md)。

---

## 特性总览

| 特性模块 | 核心能力与使用效果 | 设计参考 |
| --- | --- | --- |
| [使用准备](#使用准备) | 多租户层级（`ROOT` → 租户 → 用户 → Agent）、API Key 鉴权与请求头规范。 | [架构与设计](architecture/README_zh.md) |
| [记忆写入](#记忆写入) | 单条/轮次/批量写入与回执去重；YAML 分类体系；4 种抽取模式（`fast`/`eager`/`lazy`/`deterministic`）；卡片格式、两阶段节点处理与 Dreaming 后台维护。 | [架构与设计](architecture/README_zh.md) |
| [记忆检索](#记忆检索) | `compose`/`query`/`read` 与 MCP 检索；`deterministic` 证据片段与 `owner_scope` 消歧；L0/L1/L2 分层读取；openGauss 原生 BM25 / SQLite FTS5 混合 RRF、`vector_free` 与 JEV 重排。 | [决策模型](integrations/backends/decision-models_zh.md) |
| [记忆管理与缓存加速](#记忆管理与缓存加速) | 记忆分页盘点、软归档遗忘，以及可选的 AGFS CacheFS（Redis / DynamicProvider）读加速。 | [CacheFS 接入](integrations/backends/cachefs-redis.md) |
| [上下文管理](#上下文管理) | 滚动压缩、两阶段压缩、大工具结果外置化 v2 与 Artifact 字节级召回、TTL 缓存延迟与自适应 `Read`/`Bash` 过滤。 | [工具结果外置](../features/tool_result_externalization/README.md) |
| [技能学习与复用](#技能学习与复用) | 轨迹沉淀与 Worked Examples IR、JSON / 20 MiB ZIP 校验与上传、MCP 技能工具与 `ogmem skill` CLI 同步。 | [架构与设计](architecture/README_zh.md) |
| [工具与经验记忆](#工具与经验记忆) | 从完整执行轨迹中学习工具约束（`tool_memory`/`tool_evidence`）与可迁移任务经验（`experience`），支持按 `unit_key` 精准溯源。 | [Agent 记忆部署](../deploy/agent-memory.md) |
| [记忆关系网络](#记忆关系网络) | SQL 语义关系图（`SemanticContextGraph` 一跳/受保护两跳扩展）与异构图记忆（`MemoryGraph` 溯源链与 PageRank）。 | [架构与设计](architecture/README_zh.md) |
| [场景记忆](#场景记忆) | 自动或手动关联同一活动的多条记忆，支持 `revision` 乐观并发、热更新配置、`flush` 触发与 `/memory-viewer/#scenes` 视图。 | [架构与设计](architecture/README_zh.md) |
| [代码理解与编辑](#代码理解与编辑) | 白名单工作区同步、四路融合检索（`full` / `candidate_local`）与 MCP `ogm_edit_file` 精确源码编辑。 | [MCP 接入](integrations/apis/mcp.md) |
| [知识库与文档资源](#知识库与文档资源) | 外部知识库（RAGFlow）集成，支持个人库与账户共享库、成员读写 ACL、文档上传/替换/下载与检索。 | [配置说明](OGMEMORY_ENV.md) |
| [多模态记忆](#多模态记忆) | 13 个内置多模态抽取算子、支持 `when` 条件与并行的 DAG 流水线，以及 M3 长视频情景记忆与问答流水线。 | [架构与设计](architecture/README_zh.md) |
| [记忆共享与权限管理](#记忆共享与权限管理) | Agent 共享名单与完整的团队共享空间（成员管理、来源贡献、自由文本规则、单条 ACL 与后台隐私脱敏）。 | [架构与设计](architecture/README_zh.md) |
| [交互工作台：Memory Viewer 与 memoryBot](#交互工作台memory-viewer-与-memorybot) | 浏览器可视化管理界面（租户、资源库、目录树、监控、任务中心与计费配额）与内置长期记忆助手 memoryBot（资料问答、模板、计划与多实例接续）。 | [部署与运维](deployment/deployment_operations_guide.md) |
| [计费与配额（Memory Credits）](#计费与配额memory-credits) | 面向多租户的统一 Memory Credits 双账本计量、默认/自定义费率卡、小时级存储快照、渐进式配额与 Webhook、Memory Viewer `#billing` 视图及 ROOT 成本毛利分析。 | [计费与配额指南](guides/billing-credits.md) |
| [接入方式与客户端生态](#接入方式与客户端生态) | HTTP REST、Python SDK、MCP 与主流 Coding / Agent 客户端（OpenClaw、Claude Code、Codex、OpenCode、Hermes 等）一键配置。 | [接入总览](integrations/README_zh.md) |

---

## 使用准备

在开始使用各项特性前，先完成服务部署并确认 HTTP 服务（默认 `8090`）、持久化存储、LLM 与 Embedding 均已就绪（参见 [快速开始](QUICKSTART_zh.md) 与 [配置说明](OGMEMORY_ENV.md)）。YAML 配置变更在合并后重启服务生效；支持热更新的场景配置可通过管理接口实时修改。

### 启用角色控制与初始化租户

独立 openGauss 向量库可用 `vector_db.schema_connection_string`（环境变量 `VECTOR_DB_SCHEMA_CONNECTION_STRING`）指定向量库的建表角色连接，检索和投影使用 `vector_db.connection_string` 指定的运行连接。

生产与多用户场景应开启 `auth.role_control_enabled`，形成 **`ROOT`（部署管理员） → `accounts`（租户） → `users`（用户） → `agents`（Agent）** 的隔离边界：

```yaml
auth:
  role_control_enabled: true
  root_api_key: "<服务端 Root Key>"   # 也可通过环境变量 OG_ROOT_API_KEY 提供
```

使用 `ROOT_KEY` 初始化租户与首位管理员，再由租户管理员创建普通用户并注册 Agent（也可在 [Memory Viewer 租户管理](#租户管理) 中可视化完成）：

```bash
export BASE="http://127.0.0.1:8090"
export ROOT_KEY="<服务端 Root Key>"

# 1. 创建租户与首位租户管理员（响应返回该管理员的 user_key）
curl -fsS -X POST "$BASE/api/v1/admin/accounts" \
  -H "X-API-Key: $ROOT_KEY" -H "Content-Type: application/json" \
  -d '{"account_id":"acme","admin_user_id":"alice"}'

export ADMIN_KEY="<响应中 alice 的 user_key>"

# 2. 注册普通用户（role 支持 ADMIN / MEMBER；响应返回 bob 的 user_key）
curl -fsS -X POST "$BASE/api/v1/admin/accounts/acme/users" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"user_id":"bob","role":"MEMBER"}'

# 3. 注册 Agent 并绑定归属用户（省略 owner_user_id 可保留未绑定状态）
curl -fsS -X POST "$BASE/api/v1/admin/accounts/acme/agents" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"agent_id":"ops-agent","owner_user_id":"bob"}'
```

### 客户端认证与常用请求头

| 请求头 / 参数 | 用途说明 |
| --- | --- |
| `X-API-Key` 或 `Authorization: Bearer <key>` | 认证当前调用者；oGMemory API Key 与上游 LLM / Embedding 密钥独立配置。 |
| `X-Account-ID` / `X-User-ID` / `X-Agent-ID` | 标识租户、用户与 Agent 空间范围（角色控制开启后，租户与用户以密钥绑定身份为准）。 |
| `sessionId` / `session_id` | 关联同一连续会话中的对话、压缩、工具产物与写入回执。 |

> 验证服务与当前身份范围：`curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/health"` 与 `GET /api/v1/memory-viewer/scope`。

---

## 记忆写入

oGMemory 将用户原话、对话轮次和业务交互提炼为分层长期记忆（`L0` 摘要、`L1` 概览、`L2` 正文），自动归类并持续更新事实，同时保留来源证据与幂等写入回执。

### 写入入口与幂等回执

| 入口 | 协议 / 路径 | 适用场景与关键参数 |
| --- | --- | --- |
| 单条显式写入 | `POST /api/v1/memories/write` | 接收 `text`、`agentId`、`sessionId`、`client_request_id`、`force_extract`、`wait`。 |
| 轮次提交 | `POST /api/v1/after_turn` | Agent 完成一轮交互后提交有序 `messages`（含 `role`/`content`），支持 `forceExtract`、`wait`、`clientRequestId`。 |
| 批量接入 | `POST /api/v1/ingest_batch` | 批量写入历史消息，再配合 `/after_turn` 或会话提交触发抽取。 |
| MCP 写入工具 | `ogm_write_memory` | 接收 `text` 或 `messages`，需开启 `mcp.enable_write_tools: true` 或 `mcp.default_toolset: read-write`。 |
| 写入回执查询 | `GET /api/v1/sessions/{session_id}/write-requests[/{client_request_id}]` | 按 `client_request_id` 追踪写入进度；相同请求重放返回 `status: duplicate` 避免重复落盘。 |

```bash
# 显式写入并等待完成
curl -fsS -X POST "$BASE/api/v1/memories/write" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "agentId": "ops-agent",
    "sessionId": "release-s1",
    "text": "请记住：订单服务使用 Python 和 openGauss，每周四 20:00 发布，发布前必须完成接口回归和安全扫描。",
    "client_request_id": "req-release-001",
    "force_extract": true,
    "wait": true
  }'

# 等待后台索引与 Outbox 处理完成
curl -fsS -X POST "$BASE/api/v1/call/wait_until_idle" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","sessionId":"release-s1","timeoutSeconds":30,"waitOutbox":true}'
```

### YAML Schema 记忆分类体系

抽取规则由 `extraction/schemas/definitions/*.yaml` 与 `agent_definitions/*.yaml` 驱动，按归属空间自动分目录存放：

| 归属空间 | 记忆类别（`category`） | 典型内容 |
| --- | --- | --- |
| 用户空间（`users/{user_id}`） | `profile`、`preference`、`entity`、`event`、`fact`、`pattern`、`relation`、`session_summary`、`session_archive` | 身份背景、工作偏好、项目/系统实体、时间事件、通用事实、可复用规律模式、会话摘要与原文归档。 |
| Agent 空间（`agents/{agent_id}`） | `case`、`tool`、`experience`、`skill` | 问题排查案例、工具使用约束、任务经验与 Agent Skill。 |

### 四种记忆抽取选项

根据成本、延迟与精度需求，可在 `memory.extraction` 下选择 4 种抽取方案：

| 选项 | 配置方式 | 核心机制与适用场景 |
| --- | --- | --- |
| **`fast`（服务端默认）** | `memory.extraction.mode: fast` | 单批次合并执行卡片抽取与更新决策（1 次核心调用），兼顾吞吐、延迟与结构质量，适合绝大多数在线对话服务。 |
| **`eager`（单轮 / 双轮抽取）** | `memory.extraction.mode: eager`<br>`dual_pass_enabled: false \| true` | 先完整抽取候选再执行合并决策；将 `dual_pass_enabled` 设为 `true` 时对同一文本段执行两轮原生抽取，提升长对话与多事实场景的召回率。 |
| **`lazy`（原生 LLM ReAct）** | `memory.extraction.mode: lazy` | 由 LLM 在有轮次上限的 ReAct 循环中按需读取旧记忆，再决定增量编辑或追加。配置有效 `decision` 且显式启用 `memory.extraction.decision_tool_selection_enabled`（默认关闭）后，适用路径在循环前使用 JEV 选工具。 |
| **`deterministic`（确定性抽取）** | `memory.extraction.engine: deterministic` | 不依赖 LLM 自由生成，结合 spaCy（`en_core_web_sm` / `zh_core_web_sm`）与规则引擎抽取结构化记忆，并以**原始消息片段（source span）为权威依据**；需安装 `deterministic` 可选依赖，`on_model_missing` 支持 `error`（默认严格检查）或 `rules_only`。 |

```yaml
memory:
  extraction:
    mode: fast                       # fast（默认） / eager / lazy
    dual_pass_enabled: false         # eager 模式下开启双轮抽取
    card_format_enabled: false       # 校验 entity/preference 卡片格式并在后台修复畸形输出
    node_processing_enabled: false   # 在 eager / lazy 抽取后启用两阶段主题节点处理
    # 切换确定性抽取引擎（需安装 deterministic 扩展与对应 spaCy 模型）：
    # engine: deterministic
    # deterministic:
    #   spacy_model_en: en_core_web_sm
    #   spacy_model_zh: zh_core_web_sm
    #   on_model_missing: error      # error / rules_only
```

### 卡片格式与两阶段节点处理

- **卡片格式校验（`card_format_enabled: true`）**：对 `entity` 和 `preference` 节点强制执行结构化 Markdown 卡片契约，输出畸形时在后台自动修复，避免长期更新破坏节点结构。
- **两阶段节点处理（`node_processing_enabled: true`）**：在 `eager` 或 `lazy` 抽取阶段之后增加独立的主题节点归并处理，适合多话题长对话的精细整理。

### 记忆后台整理 Dreaming

在服务进程设置 `OGMEM_DREAMING_ENABLED=true` 并重启后启用。节点投影完成后自动进入后台整理，并按 UTC 日定期巡检存量记忆（支持 SQL 与 AGFS 存储后端，详细算法与快照复用设计见 [Dreaming 设计](architecture/dreaming.md)）：

| 可观察效果 | 触发条件 |
| --- | --- |
| 同一主题的等价内容保留唯一代表项，互补卡片合并来源与条目（旧 URI 留别名） | 写入同一授权空间和范围，后台复核确认等价或互补 |
| 当前检索返回最新事实，同一卡片内其余有效偏好继续可见 | 有来源支持的明确带日期更正（关闭旧事实区间） |
| 多次独立 `event` 晋升为 `pattern`，多次独立 `case` 晋升为 Agent `experience` | 至少两份独立授权来源共同支持同一事实 |
| 冷记忆仍可搜索，满足保护与宽限条件的低价值节点软退役，所有者可随时恢复 | 后台日巡检结合近 30 天热度与价值评分 |

例如先保存住址苏州与饮品偏好，再保存自某日迁居杭州的明确记录；后台整理完成后，常规检索返回杭州且保留原有效偏好，也可按指定 ISO 时间点读取历史有效事实或恢复已退役节点：

```bash
# 按指定时间点读取有效原子事实
curl -fsS -X POST "$BASE/api/v1/call/read_dreaming_memory" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","uri":"ctx://acme/users/bob/memories/entities/order-svc","as_of":"2026-01-15T00:00:00Z"}'

# 恢复归属空间内已退役的记忆节点
curl -fsS -X POST "$BASE/api/v1/call/restore_dreaming_memory" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","uri":"ctx://acme/users/bob/memories/patterns/paging-rule"}'
```

---

## 记忆检索

oGMemory 提供语义、词法混合、无向量与决策重排等多种检索路径，并通过 `L0` 摘要 / `L1` 概览 / `L2` 正文分层控制召回成本。

### 检索入口对比

| 入口 | 协议 / 路径 | 用途说明 |
| --- | --- | --- |
| 上下文组装 | `POST /api/v1/compose` | 面向对话主链路：按 `tokenBudget` 自动预取相关记忆、拼接系统提示与历史消息，直接输出可送入 LLM 的 `messages`。 |
| 显式查询 | `POST /api/v1/memories/query` | 按自然语言返回命中列表（含 `uri`、`score`、`abstract`、`content_excerpt`），支持 `types`、`top_k`（`1–20`）、`score_threshold`。 |
| 分层读取 | `POST /api/v1/memories/read` | 按精确 `uri` 读取 `level`: `abstract`（L0）、`overview`（L1）、`content`（L2）或 `all`；`max_chars` 支持 `1–50000`。 |
| MCP 检索工具 | `ogm_query_memory` / `ogm_read_memory` | 协议客户端标准检索入口，使用 `agent_id`、`session_id` 标识范围；查询返回的 URI 原样用于详情读取。 |

```bash
# 1. 检索相关实体记忆
curl -fsS -X POST "$BASE/api/v1/memories/query" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","query":"订单服务使用什么技术栈，发布前有哪些检查？","types":["entity"],"top_k":5}'

# 2. 按命中 URI 分层读取正文
curl -fsS -X POST "$BASE/api/v1/memories/read" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","uri":"<命中返回的 uri>","level":"content","max_chars":12000}'
```

### 确定性证据片段与 `case` 归属消歧

- **`deterministic` `message_evidence`**：开启确定性抽取后，检索与上下文渲染可附带受预算约束的 `message_evidence` 结构，按查询词提取基于原话引用的片段，便于核对来源消息而非仅看模型改写摘要。
- **`owner_scope` / `owner_agent_id` 消歧**：读取共享短 URI 或跨可见 Agent 空间的 `case` 节点时，可在 `POST /api/v1/memories/read` 请求体中显式传入 `"owner_scope": "user"` 或 `"owner_agent_id": "<agent_id>"`（或使用带明确空间前缀的规范 URI），避免多个可见 Agent 存在同名案例时产生歧义。

### 分层展开与检索模式配置

`retrieval.expand_hierarchy`（默认 `true`）控制是否沿 L0/L1 目录节点分层下钻；设为 `false` 时仅检索 L2 叶子节点，可减少检索轮次但可能跳过依赖目录摘要命中的条目（实例级配置，修改后需重启所有 Worker）。

#### 1. 混合检索（向量 + openGauss 原生 BM25 / SQLite FTS5 RRF）

适合同时兼顾语义改写与精确术语（项目代号、错误码、接口名）。API 服务与所有 Outbox Worker 必须保持相同 `inverted_index` 配置：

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
    provider: opengauss_native       # openGauss RC3/LTS 原生 BM25；或改用 sqlite_fts
    options:
      connection_string: "host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=CHANGE_ME"
      table_name: lexical_index_opengauss_native
      # provider 为 sqlite_fts 时改配：
      # path: /data/ogmemory/lexical.db
```

#### 2. 无向量模式（`vector_free`）

在无 Embedding 服务或轻量本地 AGFS 环境中，可关闭向量索引并直接基于词法与 AGFS 正文核验检索（需 `storage.backend: agfs`，保持 `hybrid_enabled: false`，并关闭团队空间、代码检索、场景记忆与技能沉淀）：

```yaml
retrieval:
  mode: vector_free
  hybrid_enabled: false
  agfs_fts_ranker: literal           # literal（核验文本匹配排序）或 sqlite_bm25（FTS5 BM25 排序）
  inverted_index:
    provider: sqlite_fts             # sqlite_fts（进程内临时 FTS5）或 none（直接扫描 AGFS）
```

#### 3. JEV 决策模型重排

对高准确率问答场景，可配置 JEV 兼容协议决策模型（官方 Jev、Vercel 网关或自托管 Laya）执行证据重排，详细接入参见 [决策模型配置参考](integrations/backends/decision-models_zh.md)：

```yaml
decision:
  provider: jev
  base_url: "https://ai-gateway.vercel.sh/typesafe"
  model: "typesafe-ai/jev"           # 密钥通过 OGMEM_DECISION_API_KEY 提供
  timeout_seconds: 30

retrieval:
  decision_rerank_enabled: true
```

---

## 记忆管理与缓存加速

### 分页浏览与软归档遗忘

应用可按类型和游标分页盘点当前身份可见的记忆，并在确认精确 URI 后按软归档（`mode: archive`）方式遗忘，同时保留审计记录：

```bash
# 分页列出用户偏好记忆（MCP 对应 ogm_list_memories）
curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/memories?type=preference&limit=20"
# 若响应 truncated=true，携带 &cursor=<next_cursor> 继续翻页

# 确认内容后执行软归档遗忘（MCP 对应 ogm_delete_memory，需 mcp.enable_delete_tools: true）
curl -fsS -X POST "$BASE/api/v1/memories/delete" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "agentId": "ops-agent",
    "sessionId": "manage-s1",
    "uri": "<已确认的精确记忆 URI>",
    "reason": "用户要求撤销该偏好"
  }'
```

### 可选 AGFS CacheFS 读加速

使用 AGFS 存储后端时，可在 AGFS 服务配置（参考 `config/agfs/config.reference.yaml`）中启用 **CacheFS** 为热点小文件完整读取（`Read(0, -1)`）与目录列表提供分布式缓存加速。

- **适用前提**：必须由**单个 AGFS 实例独占写入**对应的 LocalFS、S3FS 或 SQLite 版 SQLFS 挂载（多个 Python HTTP 客户端可共享该 AGFS 实例；禁止旁路直接修改底层文件或另起嵌入式 AGFS 指向同一存储）。
- **安全隔离与自动回源**：锁文件、租约/声明文件、暂存状态以及可写句柄存续期间自动 bypass；显式请求 `fresh=true` 的目录读取直接回源；包装 S3FS / SQLFS 时自动关闭插件内部缓存；Redis 故障时自动降级回源并在每秒有界探测恢复后切换新 epoch（无需 `FLUSHDB`）。

在传给 `agfs-server -c` 的配置文件中追加以下片段（支持 `redis` 或遵循 `cache_runtime/include/cache_provider_v1.h` C ABI 的可信 `dynamic` 适配器）：

```yaml
cache:
  provider: redis                    # 或 dynamic（在 params 中提供 library 与 endpoint）
  command_timeout_ms: 50
  max_inflight: 32
  params:
    mode: standalone
    endpoints: ["redis://127.0.0.1:6379"]   # 跨主机建议使用 rediss:// 并配置最小 ACL（GETRANGE/GET/SET/DEL/PING）
    pool_size: 32
    connect_timeout_ms: 1000
    # password_env: OGMEM_CACHE_REDIS_PASSWORD

cachefs:
  enabled: true
  namespace: ogmemory-prod           # 多部署键空间隔离
  mounts: [/local]                   # 支持 localfs、s3fs、SQLite sqlfs
  max_file_size_bytes: 1048576       # 默认 1 MiB，配置上限 16 MiB
  max_dir_entries: 4096
  max_dir_encoded_bytes: 4194304
  file_ttl_seconds: 300              # 上限 86400 秒
  dir_ttl_seconds: 30
  traversal_mode: backend
  bypass_prefixes: []
```

**观测与无损回滚**：

```bash
# 查看按挂载聚合的 Hits / Misses / Bypasses / Failures / Fills / Coalesced / Epochs
curl -fsS http://127.0.0.1:1833/api/v1/cachefs/stats
```

如需回滚，只需将 `cachefs.enabled` 改为 `false` 并重启 AGFS 服务即可；持久化文件格式完全不变，无需清空共享 Redis。

---

## 上下文管理

上下文管理覆盖从单轮预取组装到长对话压缩与超大工具输出治理的完整生命周期，确保 Agent 在有限上下文窗口内保持高信噪比。

### 会话生命周期与滚动压缩

```yaml
memory:
  prefetch_enabled: true
  prefetch_top_k: 5
  rolling_compress_enabled: true
  compact_prepare_token_ttl: 300
```

标准接入链路为 **`/api/v1/prefetch`（可选预热） → `/api/v1/compose`（按 `tokenBudget` 组装 `messages`） → 调用业务 LLM → `/api/v1/after_turn`（提交轮次） → `/api/v1/dispose`（会话结束释放状态）**。

当单会话对话变长时，使用**两阶段压缩（Two-Stage Compaction）**安全生成摘要并回收历史 Token，避免并发写入丢失：

```bash
# 阶段 1：准备压缩并获取一次性 prepareToken
TOKEN=$(curl -fsS -X POST "$BASE/api/v1/prepare_compaction" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","sessionId":"release-s1","summaryMaxChars":2000,"shortTermIndexMode":"sync"}' \
  | jq -er '.prepareToken')

# 阶段 2：凭令牌执行压缩
curl -fsS -X POST "$BASE/api/v1/compact" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d "{\"agentId\":\"ops-agent\",\"sessionId\":\"release-s1\",\"prepareToken\":\"$TOKEN\",\"tokenBudget\":8000,\"summaryMaxChars\":2000,\"shortTermIndexMode\":\"sync\"}"
```

### 大工具结果外置化 v2 与 Artifact 字节级召回

开启后，超过 `single_result_chars`（默认 `20000`）的工具输出会在送入模型前外置为持久化 Artifact，向模型返回有界摘要与关键证据存根，需要细节时再按字节区间或关键词精准回查原文（详参见 [大工具结果外置化说明](../features/tool_result_externalization/README.md)）：

```yaml
tool_result_externalization:
  enabled: true
  first_view_enabled: true           # 工具返回后、首次请求模型前即刻治理
  single_result_chars: 20000
  synopsis_max_chars: 2000
  stub_summary_turn_chars: 12000
  read_default_bytes: 32768
```

```bash
# 1. 首次视图治理（适配器在工具返回后、调用 LLM 前执行）
curl -fsS -X POST "$BASE/api/v1/govern_first_view_tool_result" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","sessionId":"s1","adapterId":"cli-host","turnId":"t1","toolCallId":"c1","toolName":"run_tests","content":"<超大日志文本>"}'

# 2. 列举会话 Artifact、按关键词检索或按字节范围精确召回原文
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/sessions/s1/tool-results?agentId=ops-agent"
curl -fsS -X POST "$BASE/api/v1/sessions/s1/tool-results/search" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","query":"AssertionError","top_k":5}'
curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/sessions/s1/tool-results/<artifact_id>?agentId=ops-agent&offset_bytes=0&length_bytes=32768"
```

### TTL 缓存延迟与自适应 `Read` / `Bash` 输出过滤

- **TTL 缓存延迟（Cache-Delay）**：在 Prompt Prefix 缓存尚未过期的空闲窗口内延迟压缩中等体积工具结果，避免破坏上游 LLM KV-Cache 命中率（详见 [工具结果优化说明](../features/tool_result_optimization/README.md)）：

```yaml
tool_result_optimization:
  cache_delay:
    enabled: true
    delayed_result_chars: 2000
    idle_ttl_seconds: 300
```

- **自适应 `Read` / `Bash` 输出过滤**：针对源码读取、测试报告、Git Diff 和报错日志自动裁剪冗余行，同时将完整原文存入可恢复的 `memory_uri`：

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

对应接口为 `POST /api/v1/filter_read`（传入 `relative_path`、`content`）、`POST /api/v1/filter_bash`（传入 `command`、`output`、`exit_code`），以及通过返回的 `memory_uri` 恢复完整原文的 `POST /api/v1/tool_output_original`。

---

## 技能学习与复用

oGMemory 支持将稳定的业务方法与脚本打包为 **Agent Skill**（包含 `SKILL.md` 及可选 `scripts/`、`assets/` 附件），既支持人工校验上传（存放在 `imported` 目录），也支持从高质量执行轨迹自动学习沉淀（存放在 `generated` 目录）。两类技能共用统一的发现、检索和读取入口。

### 技能包校验、上传与更新（JSON / 20 MiB ZIP）

技能包支持 JSON 多文件对象或标准 ZIP 压缩包上传（单包上限 **20 MiB**）。写入与更新需使用账户 Admin Key 或具备技能发布权限的凭据：

```bash
# 1. 预校验 JSON 技能包
curl -fsS -X POST "$BASE/api/v1/skills/validate?agent_id=ops-agent" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{
    "data": {
      "files": [
        {"path": "SKILL.md", "content": "---\nname: release-checklist\ndescription: 执行发布前回归与安全核查\n---\n\n# 发布核查\n\n1. 执行接口回归。\n2. 核查服务健康状态。"},
        {"path": "assets/checks.json", "content": "{\"checks\":[\"regression\",\"health\"]}", "media_type": "application/json"}
      ]
    }
  }'

# 2. 安装技能（创建返回 action=create, version=1；更新使用 PUT /api/v1/skills/release-checklist）
curl -fsS -X POST "$BASE/api/v1/skills?agent_id=ops-agent" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '<同上 JSON 包>'

# 也可直接上传 ZIP 压缩包（<= 20 MiB）
curl -fsS -X POST "$BASE/api/v1/skills?agent_id=ops-agent" \
  -H "X-API-Key: $ADMIN_KEY" -F "file=@release-checklist.zip"

# 3. 检索、读取正文与附件、删除
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/skills?agent_id=ops-agent&q=release&limit=10"
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/skills/release-checklist?agent_id=ops-agent&source=imported"
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/skills/release-checklist/assets/checks.json?agent_id=ops-agent"
curl -fsS -X DELETE -H "X-API-Key: $ADMIN_KEY" "$BASE/api/v1/skills/release-checklist?agent_id=ops-agent&source=imported"
```

### 轨迹沉淀与 Worked Examples IR

开启自动技能沉淀后，服务会持续扫描通过 `POST /api/v1/trace/events` 上报的完整成功执行轨迹（客户端 Hook 需设置 `OGMEM_TRACE_CAPTURE_CONTENT=1`），生成结构化 **Worked Examples IR** 并渲染为标准 `SKILL.md`，经质量打分与审核后发布到 `generated` 目录。

> 多实例协同沉淀需使用 SQL 存储后端；AGFS 后端启用时需将 `service.workers` 设为 `1`。

```yaml
skills:
  sedimentation:
    enabled: true
    worked_examples_enabled: true    # 从首个成功轨迹生成 Worked Examples IR 并渲染至 SKILL.md
    min_evidence_turns: 1
    min_distinct_sessions: 1
    turn_score_threshold: 0.85
    publish_score_threshold: 0.90
    # sync_target: ~/.agents/skills  # 可选：ogmem skill sync 默认本地同步目录
```

可通过 `GET /api/v1/skill-candidates?agent_id=ops-agent` 查看待审/已通过的候选摘要、证据轮次数及评估理由。

### MCP 技能工具与 `ogmem skill` CLI

- **MCP 工具**：`ogm_list_skills`、`ogm_search_skills`、`ogm_read_skill`（只读默认可用）；`ogm_install_skill`、`ogm_update_skill`（需 `mcp.enable_write_tools: true`）；`ogm_delete_skill`（需 `mcp.enable_delete_tools: true`）。
- **CLI 命令**：使用 `ogmem skill` 在本地查看候选并将服务端 `generated` 技能安全同步到 Agent 本地目录（由清单文件 `.ogmemory-managed-skills.json` 保护，不覆盖未托管技能）：

```bash
ogmem skill list --query release --limit 20
ogmem skill show release-checklist --source generated --raw
ogmem skill candidates --state pending
ogmem skill sync --target-dir ~/.agents/skills --dry-run
ogmem skill sync --target-dir ~/.agents/skills --prune
```

---

## 工具与经验记忆

启用 Agent 轨迹学习后，oGMemory 会从完整的 `tool_start` / `tool_success` / `assistant_reasoning` / `turn_end` 执行事件中自动提炼两类可迁移知识：

- **`tool_memory` / `tool_evidence`**：记录工具参数约束、返回结构、分页游标规则与错误边界，每条知识单元附带 `unit_key`、`unit_revision` 与原始工具调用 `grounding`。
- **`experience`**：提炼跨工具、跨任务的处理策略与排障方法。

```yaml
agent_memory:
  enabled: true                      # 也可通过环境变量 OGMEM_AGENT_MEMORY_ENABLED=true 启用
```

上游客户端通过 `POST /api/v1/trace/events` 上报执行轨迹；检索时在 `/api/v1/memories/query` 指定 `types: ["tool_evidence"]` 或 `["experience"]`。当命中结果携带 `unit_key` 时，将其原样传给 `POST /api/v1/memories/read`（或 MCP `ogm_read_memory`）即可精确读取该知识单元及其来源依据：

```bash
curl -fsS -X POST "$BASE/api/v1/memories/read" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","uri":"<命中 URI>","unit_key":"<命中 unit_key>","level":"content","max_chars":10000}'
```

更多端到端接入配置见 [Agent 记忆部署说明](../deploy/agent-memory.md)。

---

## 记忆关系网络

oGMemory 提供两种互补的图谱能力，分别服务于长期对话记忆的语义关联扩展和多模态材料的全链路溯源：

### 1. SQL 语义关系图（`SemanticContextGraph`）

在 `storage.backend: sql` 模式下启用，针对规范 `ContextNode` 持久化有向语义边（如依赖、归属、支持、冲突）并由 Outbox 维护边向量投影（`PROJECT_GRAPH`）。检索时在不改变原生主召回排序的前提下，沿高质量语义边执行**一跳及受保护两跳扩展**，并严格复用调用方的租户、目录和类别权限：

```yaml
graph:
  backend: sql                       # none（默认关闭） / sql（需 storage.backend: sql）
  enable_expansion: true
  expand_top_k: 5                    # 锚点上限（1–5）
  expand_limit: 3                    # 扩展补充上限（1–3）
  min_weight: 0.0
  edge_similarity_threshold: 0.35
  supplement_enabled: true
```

### 2. 异构图记忆（`MemoryGraph`）

面向多模态抽取与长视频处理，由 `GraphService` 与 `SQLGraphStore`（生产）/ `MemoryGraphStore`（本地测试）构成，统一管理三种节点与四种边，并通过增量 PageRank 计算支撑可信度：

| 图元素 | 类型 | 含义 |
| --- | --- | --- |
| 节点（`GraphNodeType`） | `RawNode` / `ExtractedNode` / `MemoryNode` | 原始多模态材料（文档、图像、音频、视频、网页、文本） → 算子抽取结果 → 结构化记忆节点。 |
| 边（`GraphEdgeType`） | `extracted_from` / `supports` / `evolves` / `references` | 抽取来源、证据支撑、记忆演进与通用引用关系；可通过 `get_supporting_chain()` 回溯完整证据链。 |

---

## 场景记忆

场景记忆（Scene Memory）把同一活动、项目或任务中分散在不同来源、不同时间点的多条记忆关联为完整场景（含标题、描述、时间边界、版本与成员列表），支持综合检索与手动编排。

### 启用与运行机制

场景记忆基于 SQL ContextFS（支持 PostgreSQL 与 [openGauss](OGMEMORY_ENV.md#opengauss-700-版本兼容性与空库验收)），复用主连接池持久化场景快照、任务租约、通知去重键和配置历史：

```yaml
scene:
  enabled: true                      # 也可通过环境变量 OGMEM_SCENE_ENABLED=true 覆盖
  options:
    analysis_trigger_tokens: 4096    # 触发场景分析的累计 Token 阈值
    max_pending_nodes: 32            # 单批待处理证据节点上限
    max_llm_calls_per_batch: 3       # 单批 LLM 调用预算
    lexical_enabled: false           # true 时使用 openGauss 原生词法表 scene_lexical_v1（可热更新）
```

**后台执行与检索流程**：

1. 普通记忆完成向量索引后，Outbox 投递幂等场景通知。
2. 后台按 `owner_space` 聚合有界证据窗口、领取租约并续租，执行预检补查、聚类决策与质量审核。
3. 发布前同时校验任务租约、场景 `revision` 与成员规范版本；证据不足返回 `WAIT` 等待新证据，遇到限流 `429` 记录失败并停止当前 Worker。
4. 检索综合语义、词法与直接命中成员，补充同场景关联节点，并保留直接证据配额。调用 `/api/v1/call/wait_until_idle` 时传入 `"waitScenes": true` 可同步等待场景队列并查看 `scenes` 状态。

### 管理接口与乐观并发控制

所有场景写操作均复用 API Key 鉴权与 `owner_space` 授权，并要求携带当前 `revision`（版本冲突返回 HTTP `409`，重新读取后重试）：

| 方法与路径 | 用途说明 |
| --- | --- |
| `GET /api/v1/scenes?owner_space=user:alice&offset=0&limit=20` | 分页获取场景列表与当前 `revision`（`limit` 范围 `1–100`）。 |
| `POST /api/v1/scenes` | 创建自定义场景（成员须为同一租户与 `owner_space` 下的已索引规范记忆，默认最多 64 个）。 |
| `PUT /api/v1/scenes/{scene_id}` | 更新标题、描述或成员列表，自动刷新场景向量并保留原有时间边界。 |
| `DELETE /api/v1/scenes/{scene_id}` | 携带 `owner_space` 与当前 `revision` 归档指定场景。 |
| `GET / PUT /api/v1/scenes/configuration` | 查询或**热更新**指定 `owner_space` 的场景参数（携带配置自身的 `revision`）。 |
| `GET /api/v1/scenes/status` | 查询队列深度、运行中任务与限流停止状态。 |
| `POST /api/v1/scenes/flush` | 立即触发待处理证据分析（发送 `{}` 操作当前用户范围，或指定 `owner_space`）。 |

```bash
# 创建自定义场景
curl -fsS -X POST "$BASE/api/v1/scenes" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "owner_space": "user:bob",
    "revision": 0,
    "title": "订单服务发布准备",
    "description": "汇总发布评审、接口回归与回滚演练记录。",
    "member_uris": ["ctx://acme/users/bob/memories/events/release-review"]
  }'

# 热更新场景触发阈值（无需重启服务）
curl -fsS -X PUT "$BASE/api/v1/scenes/configuration" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"owner_space":"user:bob","revision":0,"values":{"analysis_trigger_tokens":2048}}'

# 主动触发待处理证据归并
curl -fsS -X POST "$BASE/api/v1/scenes/flush" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"owner_space":"user:bob"}'
```

在浏览器中访问 **`/memory-viewer/#scenes`** 可按用户或 Agent 切换空间，分页浏览场景标题、时间、版本并直接点击成员查看原记忆详情。

---

## 代码理解与编辑

将代码工作区接入 oGMemory 后，Agent 可通过四路融合检索定位代码实现、读取带文件路径与行号的源码片段，并通过 MCP 执行精确编辑与索引同步。

### 白名单同步配置

工作区路径采用 **Fail-Closed 白名单** 机制（`code_workspace_allowed_roots` 为空时拒绝一切本地路径注册，禁止配置 `/`）：

```yaml
features:
  code_resources_enabled: true
  code_workspace_allowed_roots: ["/srv/workspaces/payment-service"]
  code_sync_enabled: true
  code_retrieval_enabled: true
  code_retrieval:
    mode: full                       # full（持久化索引）或 candidate_local（单工作区请求内候选向量）
    fusion_mode: weighted_rrf        # semantic(0.33) + bm25(0.17) + symbolic(0.17) + graph(0.33)
    result_limit: 5
    snippet_chars: 1200
    batch_chars: 8000
mcp:
  enable_code_edit_tools: true       # 开启 MCP ogm_edit_file 编辑工具
  candidate_search_default_deadline_ms: 90000   # candidate_local 经 MCP 检索的默认超时（须小于客户端超时）
```

### 注册、四路融合检索与精确编辑

```bash
# 1. 注册工作区并等待索引可见（使用账户 Admin Key；持续监听可设 trigger_mode=hybrid, watch_enabled=true）
curl -fsS -X POST "$BASE/api/v1/resources/code/sync/registrations" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"path":"/srv/workspaces/payment-service","name":"payment-svc","trigger_mode":"manual","watch_enabled":false,"wait_mode":"index_visible","agentId":"ops-agent"}'

# 2. 手动触发同步
curl -fsS -X POST "$BASE/api/v1/resources/code/sync" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"root_id":"<注册返回的 root_id>","wait_mode":"index_visible","agentId":"ops-agent"}'

# 3. 四路融合检索（支持 scope.root_slugs / paths / glob_patterns / grep_terms）
curl -fsS -X POST "$BASE/api/v1/resources/code/search" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"query":"calculate_total","scope":{"root_slugs":["payment-svc"]},"budget":{"result_limit":5,"snippet_chars":1200,"batch_chars":3600},"agentId":"ops-agent"}'

# 4. 读取命中片段
curl -fsS -X POST "$BASE/api/v1/resources/code/snippet" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"uri":"<命中证据的 uri>","max_chars":1200,"agentId":"ops-agent"}'
```

- **两种检索模式**：`full` 依赖持久化多路索引，适合常规多仓库查询；`candidate_local` 针对单个以 `manual` 注册且关闭监听的工作区在请求内动态计算候选向量，适合低维护成本的临时代码库分析。
- **MCP 精确编辑（`ogm_edit_file`）**：将 `/resources/code/search` 返回的 `locator` 原样传入 MCP 工具 `ogm_edit_file`，配合 `old_string`、`new_string`、`replace_all` 执行精确替换；修改后通过 `/resources/code/sync`（或 `hybrid` 监听）更新索引。
- **路径冲突与多副本约束**：注册以解析符号链接与 `..` 后的规范路径为准；新增目录不得与任意租户已有注册目录相同或互为父子目录（冲突返回 HTTP `409` 且不泄露冲突方信息），独立兄弟目录可分别注册。HTTP AGFS 模式下，同一次注册请求须路由到同一持锁 AGFS 实例；跨版本升级期间应暂停工作区注册入口并先巡检存量登记记录。

---

## 知识库与文档资源

oGMemory 提供面向租户和个人的文档知识库管理与语义检索能力，当前已交付 **外部知识库模式（`knowledge_base.mode: external`，支持 RAGFlow）**。

> [!IMPORTANT]
> 默认模式 `knowledge_base.mode: local` 的文档操作接口当前尚未启用，调用会返回 **HTTP 503**（`Local knowledge base document operations are unavailable`）。使用文档知识库前须启用 `auth.role_control_enabled: true` 并配置外部 RAGFlow 后端。

### 外部知识库配置（RAGFlow）

```yaml
auth:
  role_control_enabled: true

knowledge_base:
  mode: external                     # 也可设置 OGMEM_KNOWLEDGE_BASE_MODE=external
  external:
    provider: ragflow                # OGMEM_KNOWLEDGE_BASE_EXTERNAL_PROVIDER
    base_url: "https://ragflow.example.com"  # OGMEM_KNOWLEDGE_BASE_EXTERNAL_BASE_URL
    # 外部 API Token 请通过环境变量 OGMEM_KNOWLEDGE_BASE_EXTERNAL_API_KEY 提供
    account_namespaces:              # 可选：为租户绑定默认共享知识库的 RAGFlow dataset_id
      acme: "private-dataset-id"
```

### 知识库目录、成员 ACL 与文档接口

| 方法与路径 | 权限与用途 |
| --- | --- |
| `GET /api/v1/knowledge-bases` | 列出当前身份有读权限的个人库（`private`）与账户共享库（`shared`）及权限摘要。 |
| `POST /api/v1/knowledge-bases` | 创建知识库：`visibility: "private"` 需已注册用户 Key；`visibility: "shared"` 需账户管理员或 ROOT。 |
| `PATCH / DELETE /api/v1/knowledge-bases/{knowledge_base_id}` | 有管理权限时重命名、更新成员或删除**空且非默认**的知识库。 |
| `GET /api/v1/knowledge-bases/{id}/members?q=...` | 查询共享库已授权成员与当前租户待选用户。 |
| `PUT / DELETE /api/v1/knowledge-bases/{id}/members/{user_id}` | 授予/变更共享库成员权限（`{"permission": "read" | "write"}`）或撤销权限。 |
| `GET /api/v1/resources/documents/scope` | 查询当前密钥可访问的知识库租户范围（ROOT 可跨租户切换）。 |
| `GET / POST /api/v1/resources/documents?knowledge_base_id={id}` | 分页列出文档（`page`、`page_size` `1–100`）或通过 `multipart/form-data`（字段名 `file`）上传文档并异步解析。 |
| `GET / PUT / DELETE /api/v1/resources/documents/{resource_id}?knowledge_base_id={id}` | 查询文档解析状态与片段数（`index_state`、`chunk_count`）、替换原文（保留原 `uri`）或删除文档。 |
| `GET /api/v1/resources/documents/{resource_id}/content?knowledge_base_id={id}` | 下载文档原始文件。 |
| `POST /api/v1/resources/documents/search?knowledge_base_id={id}` | 在指定知识库内检索（`query` 长度 `1–2000`，`limit` `1–100`），返回命中片段与来源。 |

```bash
# 创建个人知识库并上传、检索文档
KB_ID=$(curl -fsS -X POST "$BASE/api/v1/knowledge-bases" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"name":"研发设计文档","visibility":"private"}' | jq -er '.id')

curl -fsS -X POST "$BASE/api/v1/resources/documents?knowledge_base_id=$KB_ID" \
  -H "X-API-Key: $USER_KEY" -F "file=@architecture.pdf"

curl -fsS -X POST "$BASE/api/v1/resources/documents/search?knowledge_base_id=$KB_ID" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"query":"容灾切换步骤","limit":5}'
```

可视化管理可直接在浏览器打开 **`/memory-viewer/#knowledge`**（左侧 **资源管理**）。

---

## 多模态记忆

oGMemory 通过可组合的抽取算子流水线将文档、图像、音频和视频转为可检索的异构记忆图，并在问答时精准追溯到原始文件、画面或时间片段。

### 13 个内置抽取算子

| 适用模态 | 算子 ID（`operator_type`） | 默认后端与抽取能力 |
| --- | --- | --- |
| 文本 / 通用 | `prompt_analyzer` | 基于配置的 LLM 执行自定义提示词抽取。 |
| 文档（`document`） | `document_structure` | 纯 Python 章节与结构化内容解析。 |
| 图像（`image`） | `image_caption` | 图像语义描述（可接入视觉后端）。 |
| 图像（`image`） | `object_detection` | 目标检测与边界框标注。 |
| 图像（`image`） | `face_detection` | 人脸检测与定位。 |
| 图像（`image`） | `pose_detection` | 人体姿态关键点检测。 |
| 图像（`image`） | `ocr` | 图像文字识别。 |
| 视频（`video`） | `video_frame_extractor` | 基于 OpenCV 按时间间隔抽取关键帧。 |
| 视频（`video`） | `audio_extractor` | 基于 FFmpeg 提取视频音轨。 |
| 音频（`audio`） | `voice_segmentation` | 基于 RMS 能量的语音活动检测（VAD）分段。 |
| 音频（`audio`） | `voice_asr` | 语音转写（`faster-whisper` / `openai_http`）。 |
| 音频（`audio`） | `speaker_diarization` | 说话人分离（`pyannote.audio 3.1`）。 |
| 音频（`audio`） | `speaker_embedding` | 说话人声纹向量（`speechbrain` ECAPA-TDNN）。 |

> 另内置 `episodic_memory_generator` 算子，由视频流水线驱动并结合多模态 LLM 生成带时间戳的情景记忆片段。

### 算子 HTTP 接口与 DAG 条件流水线

服务通过 `/api/v1/operators` 暴露算子发现、单算子执行及支持 **`parallel` 并行组**、**`alias` 别名** 与 **`when` 条件表达式**（支持 `results.<alias>.ok` / `confidence` / `skipped` 与 `and`/`or`/`not` 比较运算）的同步/异步 DAG 流水线：

```bash
# 发现已注册算子（可按 raw_type 过滤）
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/operators?raw_type=image"

# 执行带并行组与 when 条件的 DAG 流水线（耗时任务改用 /api/v1/operators/pipelines/run_async 并轮询 /api/v1/operators/tasks/{task_id}）
curl -fsS -X POST "$BASE/api/v1/operators/pipelines/run" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "raw_node_id": "<已创建的 RawNode ID>",
    "write_to_graph": true,
    "pipeline": {
      "steps": [
        {
          "parallel": [
            {"operator": "object_detection", "alias": "detect"},
            {"operator": "image_caption", "alias": "caption"}
          ]
        },
        {
          "operator": "ocr",
          "alias": "text_ocr",
          "when": "results.detect.ok and results.detect.confidence >= 0.7"
        }
      ]
    }
  }'
```

### M3 长视频情景记忆与问答流水线

长视频处理依赖 FFmpeg 与 `opencv-python-headless`、`numpy`；如需联合音频与 CV 识别，可额外安装 `cv`、`asr` 扩展，并使用 `config/m3/pipelines/video_episodic_full.yaml`。M3 Embedding 支持 `openai`、`st` 及 `volcengine`（火山引擎多模态 Embedding 需安装 `volcengine-python-sdk[ark]`）。

准备 M3 配置文件 `m3.yaml`：

```yaml
m3:
  episodic_llm:
    provider: openai
    model: "${OGMEM_VISION_MODEL}"
    base_url: "${OGMEM_VISION_BASE_URL}"
    api_key: "${OGMEM_VISION_API_KEY}"
  qa_llm:
    provider: openai
    model: "${OGMEM_QA_MODEL}"
    base_url: "${OGMEM_QA_BASE_URL}"
    api_key: "${OGMEM_QA_API_KEY}"
  embedding:
    provider: openai                 # openai / st / volcengine
    model: "${OGMEM_M3_EMBEDDING_MODEL}"
    base_url: "${OGMEM_M3_EMBEDDING_BASE_URL}"
    api_key: "${OGMEM_M3_EMBEDDING_API_KEY}"
    dimension: 1024
  graph_store:
    connection_string: "${OGMEM_GRAPH_CONNECTION_STRING}"
  vector_index:
    backend: opengauss               # opengauss 或 pgvector
    table_name: m3_episodic_vectors
vector_db:
  connection_string: "${OGMEM_M3_VECTOR_CONNECTION_STRING}"
```

运行视频情景入库与 ReAct 跨片段问答：

```bash
# 1. 视频切片、情景记忆抽取与向量索引构建（纯视频可用 --no-audio --disable-stage extract_audio）
python -m m3.run_video_pipeline \
  --video /path/to/demo.mp4 --video-id demo-001 \
  --seconds 30 --clip-seconds 10 --work-dir ./m3-work \
  --pipeline config/m3/pipelines/video_episodic.yaml \
  --config ./m3.yaml --graph-store sql --account-id acme \
  --no-audio --disable-stage extract_audio --build-index

# 2. 基于构建的记忆图执行 ReAct 问答（questions.json 包含 video_id -> qa_list）
python -c 'from m3.qa import main_react_qa; raise SystemExit(main_react_qa())' \
  --annotations ./questions.json --video demo-001 \
  --config ./m3.yaml --graph-store sql --account-id acme \
  --output-jsonl ./qa-results.jsonl
```

结果 JSONL 中包含 `predicted_answer`、实际检索轮次 `search_rounds` 与可回溯的 `search_history` 证据节点。

---

## 记忆共享与权限管理

oGMemory 以租户为严格隔离边界，提供两种互补的共享机制：

| 共享方式 | 共享内容 | 配置与管理入口 | 权限模型与读取方式 |
| --- | --- | --- | --- |
| **团队共享空间（Team Shared Spaces）** | 系统从已授权成员来源按自由文本规则生成的团队记忆 | Memory Viewer「团队空间」或 `/management/spaces` | 成员关系 + 来源贡献授权 + 单条记忆 ACL；`POST /api/spaces/search` 或 MCP `search_shared_memory` |
| **Agent 共享** | 指定共享 Agent 空间下已有的技能、工具知识与经验 | `sharing.agent_shared_mode` + `sharing.agent_shared_list` | 租户内所有用户共享读取指定 Agent 空间；复用既有记忆与技能接口 |

### Agent 共享配置

在服务 YAML 中将团队公用 Agent 加入共享名单并重启服务，租户内各用户即可凭各自 `user_key` 读取该 Agent 下的技能与经验，同时保持个人记忆严格私有：

```yaml
auth:
  role_control_enabled: true
sharing:
  agent_shared_mode: "user"          # off（默认） / user
  agent_shared_list:
    - "agent-shared-ops"
    - "agent-shared-release"
```

可通过 `GET /api/v1/admin/config/agent-sharing` 查看当前共享配置，通过 `GET /api/v1/admin/accounts/{account_id}/audit-logs` 核对用户、Agent 与管理操作审计记录。

### 团队共享空间（Team Shared Spaces）

团队共享空间遵循三层职责分离：**「成员管理」**决定谁能加入团队；**「来源贡献」**决定哪些原始记忆允许参与整理（加入团队不会自动暴露成员原始记忆）；**「团队记忆 → 读取权限」**决定谁可阅读最终生成的团队记忆。

#### 1. 配置与启动管理服务

团队空间支持 openGauss + AGFS（openGauss 存控制面目录、权限、任务与向量索引，AGFS 存正文版本）或纯 SQL 后端。多副本部署须配置相同的 `OGMEM_SPACE_CURSOR_SECRET` 用于签名分页游标：

```yaml
shared_spaces:
  enabled: true
storage:
  backend: agfs                      # agfs 或 sql
  dialect: opengauss
  pool_size: 5
agfs:
  base_url: http://127.0.0.1:1833
  mount_prefix: /local/plugin
vector_db:
  type: opengauss
  dimension: 1024
  table_name: vector_index
auth:
  role_control_enabled: true
```

```bash
export OGMEM_CONFIG=./ogmem.yaml
export STORAGE_DB_CONNECTION_STRING='host=127.0.0.1 port=5432 dbname=ogmemory user=ogmemory password=YOUR_PASSWORD'
export VECTOR_DB_CONNECTION_STRING="$STORAGE_DB_CONNECTION_STRING"
export OG_ROOT_API_KEY='YOUR_ROOT_KEY'
python -m server.management_app      # 默认监听 127.0.0.1:8091，同源提供前台、/management/spaces 与 /api/spaces/search
```

#### 2. 前台六步体验流程

访问 `http://127.0.0.1:8091/memory-viewer/`，使用当前租户已注册用户的 API Key 连接后进入左侧 **团队空间**：

**步骤 1：创建团队空间** — 点击「创建团队空间」，填写标识（最长 64 字符）与租户内唯一名称（最长 128 字符），创建者自动成为所有者。

![创建团队空间](images/team-spaces/01-create.png)

**步骤 2：成员管理** — 在右侧「添加已注册成员」按关键字或身份类型筛选本租户已注册用户与 Agent（勾选跨页保留），在「当前成员」中为用户指定 **`团队成员`** 或 **`团队管理员`** 角色（Agent 作为成员加入），点击「保存成员」生效。

![已注册成员选择与管理](images/team-spaces/02-members.png)

**步骤 3：来源贡献** — 点击「增加来源贡献」，选择已授权成员及来源实际存在的记忆类别（原生用户记忆常用 `case, event, entity`，原生 Agent 经验常用 `experience`），设为「启用」并保存。成员可授权自己的记忆及归属自己的 Agent 记忆，租户管理员可代为授权。

![配置来源贡献](images/team-spaces/03-sources.png)

**步骤 4：配置自由文本规则** — 进入「规则」点击「新增规则」，用自然语言描述希望沉淀的经验、适用范围与 Markdown 整理要求，启用并保存。成员与来源变更会自动刷新输入，规则本身仅在显式保存时更新修订。

![自由文本规则](images/team-spaces/04-rule.png)

**步骤 5：检索团队记忆** — 已授权来源的新记忆写入后，后台按规则自动生成、更新和索引团队记忆。在「团队记忆」中支持 **关键词检索**（全文与中文子串）、**语义检索**（Embedding 相似度）和 **混合检索**（排名融合），点击「查看详情」阅读正文。

![团队记忆和检索](images/team-spaces/05-memories.png)

**步骤 6：单条记忆读取权限（ACL）与移出删除** — 打开详情后，有管理权限者可在「读取权限」选择 **继承团队权限** 或 **指定成员读取**（勾选允许读取的成员）。手工设置的读取权限随对应记忆更新继承；成员移出后其来源贡献自动暂停，系统按剩余有效来源重算更新团队记忆。

![团队记忆读取权限](images/team-spaces/06-permissions.png)

#### 3. 团队空间权限矩阵

| 操作 | 允许执行的身份 |
| --- | --- |
| 读取「继承团队权限」的团队记忆 | 当前有效成员、团队所有者、团队管理员、租户管理员 |
| 读取「指定成员读取」的团队记忆 | 指定读者中的有效成员、团队所有者、团队管理员、租户管理员 |
| 管理成员、规则、单条读取权限与团队名称 | 团队所有者、团队管理员、租户管理员 |
| 授权或编辑来源贡献 | 来源用户本人、Agent 所有者、租户管理员 |
| 删除来源贡献 | 来源所有者、团队所有者、团队管理员、租户管理员 |
| 归档、转移所有者、删除团队空间 | 团队所有者、租户管理员 |

> 受托 Agent 检索（请求携带 `X-Agent-Id`）时，调用用户与该 Agent 均须同时满足团队关系和单条读取权限。

#### 4. HTTP / MCP 接口与并发控制规范

| 操作 | 方法与路径 | 修订来源与必需请求头 |
| --- | --- | --- |
| 创建团队空间 | `POST /management/spaces` | `Idempotency-Key` |
| 新建来源贡献 / 规则 | `PUT /management/spaces/{space_id}/sources/{binding_id}`<br>`PUT /management/spaces/{space_id}/rules/{rule_id}` | `Idempotency-Key`、`If-None-Match: *` |
| 更新成员 / 团队配置 / 读取权限 / 删除团队 | `PUT .../members`、`PUT .../acl`、`DELETE /management/spaces/{space_id}` | `Idempotency-Key`、`If-Match: "<authz_rev>"` |
| 更新 / 删除规则 | `PUT / DELETE /management/spaces/{space_id}/rules/{rule_id}` | `Idempotency-Key`、`If-Match: "<rule_rev>"` |
| 更新 / 删除来源 | `PUT / DELETE /management/spaces/{space_id}/sources/{binding_id}` | `Idempotency-Key`、`If-Match: "<grant_rev>"` |
| 查看任务、条目与权限 | `GET .../jobs`、`GET .../items`、`GET .../permissions?item_id=...` | `X-API-Key` |
| 外部检索 / MCP 检索 | `POST /api/spaces/search`（MCP：`search_shared_memory`） | `X-API-Key`（受托 Agent 另附 `X-Agent-Id`） |

```bash
# 创建空间并执行混合检索示例
curl -fsS -X POST "http://127.0.0.1:8091/management/spaces" \
  -H "X-API-Key: $ALICE_KEY" -H "Content-Type: application/json" \
  -H "Idempotency-Key: create-db-ops-001" \
  -d '{"space_id":"database-ops","name":"数据库运维团队"}'

curl -fsS -X POST "http://127.0.0.1:8091/api/spaces/search" \
  -H "X-API-Key: $BOB_KEY" -H "Content-Type: application/json" \
  -d '{"query":"连接池耗尽怎么排查","space_ids":["database-ops"],"kind":"experience","mode":"hybrid","top_k":100,"limit":20,"max_context_tokens":8192}'
```

#### 5. 后台隐私脱敏与生命周期

生成前的来源摘录以及发布后的标题、摘要与正文均经过自动脱敏，默认遮蔽邮箱、中国大陆手机号和 18 位身份证号。管理员还可在规则 `spec` 中追加自定义业务敏感词（前台展示与检索均自动应用）：

```json
{
  "privacy_policy": {
    "redact_terms": ["示例客户公司", "张某（客户联系人）"]
  }
}
```

后台任务采用数据库租约防重与异步分页处理（LLM 调用位于数据库事务之外）；检索先批量核验授权与版本，再并发回源读取正文并在返回前二次复核权限。

---

## 交互工作台：Memory Viewer 与 memoryBot

oGMemory 内置面向运维与终端用户的浏览器工作台，包括用于全景管理与诊断的 **Memory Viewer**，以及用于文档问答、成果撰写与计划提醒的长期记忆助手 **memoryBot**。

### 端口与访问入口速查

| 服务进程 | 默认端口 | 主要路径与用途 |
| --- | --- | --- |
| 主业务 HTTP 服务（`server.app` / `ogmem start`） | `8090`（`service.http_port`） | `/memory-viewer/`（主页）、`#knowledge`（资源管理）、`#scenes`（场景记忆）、`#bot`（嵌入式 memoryBot）、`/bot`（独立 memoryBot 页面）与 `/api/v1/*`。 |
| 团队空间管理服务（`server.management_app`） | `8091` | 同源提供 `/memory-viewer/`、`/management/spaces` 与 `/api/spaces/search`。 |
| MCP 服务（`mcp.port`） | `8091` | `/mcp`（Streamable HTTP / SSE）；若与 `management_app` 同机并行运行，请为两者分配不同端口。 |

远程服务器仅监听本机回环地址时，建议通过 SSH 隧道安全访问：

```bash
ssh -N -L 18090:127.0.0.1:8090 <用户名>@<服务器IP>
# 然后在本地浏览器打开 http://127.0.0.1:18090/memory-viewer/
```

---

### Memory Viewer 使用指南

#### 身份与 API Key

打开 `/memory-viewer/`，点击左侧 **身份与 API Key**，填入 oGMemory API Key（保存在浏览器会话存储中，非 LLM/Embedding 密钥）并点击 **连接**，在右上角 **账户** 确认当前范围：

| 身份 | 可见与管理范围 |
| --- | --- |
| **Root（部署管理员）** | 可切换查看所有租户，通过 **租户管理** 创建租户和首位管理员，进入任意租户管理用户和 Agent。 |
| **租户管理员** | 管理本租户的用户、Agent、用户 Key、共享知识库与本租户所有空间。 |
| **普通用户** | 访问本人空间及已获授权的 Agent、共享知识库和团队空间。 |

#### 租户管理

启用 `auth.role_control_enabled: true` 后，部署管理员与租户管理员可直接在左侧 **租户管理** 中完成全生命周期身份操作：

1. **创建租户与复制 Key**：部署管理员点击「创建租户」，填写租户标识与首位管理员用户名；创建后即可一键「复制 API Key」或「复制接入配置」JSON，也可点击「进入租户」直接管理。

![租户管理的租户目录和创建入口](images/tenant-management/01-tenant-catalog.png)

2. **管理用户与签发 / 轮换 Key**：进入「租户管理 → 用户」点击「创建用户」并选择租户角色，签发后立即复制用户 API Key；标识重复时会以红字定位提示。支持「更多 → 查看 API Key」（带审计记录）与「轮换 Key」（旧 Key 立即失效）；每个租户至少保留一名管理员，移除用户前须先转交其归属 Agent。

![租户管理员的用户列表](images/tenant-management/02-tenant-users.png)

![创建用户后复制 API Key，截图中的 Key 已遮蔽](images/tenant-management/05-key-issued.png)

![创建重复用户时的红色提示](images/tenant-management/04-duplicate-user.png)

3. **注册 Agent 与变更归属**：在「Agent」页点击「注册 Agent」，可按部分标识检索已注册归属用户或留空，后续可随时「变更归属」完成绑定、转交或解绑。

![注册 Agent 时选择归属用户](images/tenant-management/03-register-agent.png)

> 对应 HTTP 管理接口详见前文 [使用准备](#使用准备)；用户与 Agent 列表均支持 `limit`、`after`、`q` 分页检索，角色变更使用 `PATCH /api/v1/admin/accounts/{account}/users/{user}/role`，Key 轮换/查看分别使用 `POST .../key` 与 `POST .../key/reveal`，Agent 变更归属使用 `PATCH /api/v1/admin/accounts/{account}/agents/{agent}`。

#### 资源管理（知识库）、记忆浏览、检索与运维视图

| 左侧导航入口 | 路径 / 锚点 | 主要能力 |
| --- | --- | --- |
| **资源管理（知识库）** | `/memory-viewer/#knowledge` | 切换个人库或账户共享库；新建、重命名、删除空库；共享库成员权限授予与撤销；上传、替换（保留 URI）、下载与检索文档。 |
| **记忆** | `/memory-viewer/` | 按 ContextFS 目录树（`ctx://{account}/users/{user}/memories/*` 与 `agents/{agent}/memories/*`）分页浏览，查看 **L0 · 摘要**、**L1 · 概览**、**L2 · 正文** 及元数据，支持「定位当前文件」。 |
| **检索** | `/memory-viewer/` | 输入自然语言或关键词，按范围、返回数量、记忆类型、最低分数或 Session ID 执行语义/混合检索并预览正文。 |
| **Agent Skill** | `/memory-viewer/` | 查看各 Agent 下的 `generated` 与 `imported` 技能摘要、概览与 `SKILL.md` 正文。 |
| **场景记忆** | `/memory-viewer/#scenes` | 切换用户/Agent 空间，分页浏览场景标题、时间边界、版本及关联成员详情。 |
| **控制台 / 监控 / 任务中心** | `/memory-viewer/` | 控制台展示记忆概况与模型调用/Token 趋势（对应 `GET /api/v1/token_stats`、`GET /api/v1/stats/tool-usage`）；监控展示服务、存储、模型、索引与队列健康状态；任务中心支持按类型/状态筛选、定位失败原因并一键 **重新触发**。 |

#### 常见故障排查

| 现象 | 排查要点 |
| --- | --- |
| 浏览器打不开页面 | 在服务器本机执行 `curl -i http://127.0.0.1:8090/api/v1/health` 与 `/memory-viewer/`；若本机通而远程不通，检查监听地址、安全组或改用 SSH 隧道。 |
| 访问返回 `404` | 核对端口是否为 HTTP 端口 `8090`（切勿误访问纯 MCP 端口 `8091`），且路径含完整 `/memory-viewer/`；反向代理需同步转发 `/memory-viewer/` 与 `/api/v1/`。 |
| 提示认证失败或无权限 | 在 **身份与 API Key** 确认填写的是当前 oGMemory 服务的有效 Key；Key 轮换后需使用新 Key 重新连接。 |
| 看不到刚写入的记忆 | 核对右上角账户与展开的 `users`/`agents` 目录、当前 Key 权限，点击刷新并在 **任务中心** 检查索引/处理任务状态。 |
| 数据加载提示 `is not valid JSON` | 通常为反代路由错误导致 API 返回了 HTML 页面；查看浏览器 Network 响应并执行 `docker logs --tail 100 ogmem` 定位。 |

---

### memoryBot 长期记忆助手

**memoryBot** 是内置于 oGMemory 的长期记忆工作台，支持跨会话决策召回、多资料与网页问答、内置/自定义模板成果撰写与修订、CSV 精确分组统计、一次性/周期性计划调度、显式记忆维护（记住/更正/遗忘）以及多实例故障接续。前台、HTTP（`/api/v1/bot`）和 CLI（`ogmem bot`）共用同一用户身份与会话数据。

在对话中可以直接询问「我有多少条记忆？分别列出用户和 Agent 的数量」，或要求「概括所选来源的全部记忆」。前者按当前授权范围精确计数，后者分页读取摘要。按主题加工时可要求「根据青禾项目的记忆撰写交接建议，区分已确认事项和推论」。机器人可检索相关记录并读取原文；知识库资料单独检索，记忆统计只计记忆节点。

#### 架构与存储兼容性

memoryBot 同时支持 **`storage.backend: sql`** 与 **`storage.backend: agfs` + 向量数据库** 两种 oGMemory 核心部署模式，并通过 `bot.files` 指定的 AGFS HTTP 挂载统一存放上传原件（单文件上限 **50 MiB**）、解析文本与生成成果：

| 记忆后端模式 | 记忆正文 | 检索索引 | Bot 会话、计划与任务状态 | Bot 上传与成果文件 |
| --- | --- | --- | --- | --- |
| `storage.backend: sql` | [openGauss](OGMEMORY_ENV.md#opengauss-700-版本兼容性与空库验收) | 同库 openGauss | 同库 SQL 表 | `bot.files` 指定的 AGFS HTTP 挂载 |
| `storage.backend: agfs` | 沿用现有 AGFS 挂载 | 沿用 `vector_db`（Chroma / Milvus / openGauss 等） | `storage.connection_string` 指定的 SQL 表 | `bot.files` 指定的 AGFS HTTP 挂载 |

> AGFS 挂载文件支持 `plugins.localfs`（持久目录或共享卷）或 `plugins.s3fs`（对象存储，各 AGFS 实例指向同一桶/前缀并设置 `cache_enabled: false`）。即使核心记忆使用原生 AGFS 模式，memoryBot 工作文件仍通过 `bot.files.base_url` 的 HTTP 地址读写。

#### 安装、配置与启动

```bash
# 1. 安装 memoryBot 可选依赖
uv sync --extra bot
```

在 `ogmem.yaml` 中合并以下配置（确保 `auth.role_control_enabled: true` 且 `storage.connection_string` 指向具备建表权限的 SQL 数据库）：

```yaml
bot:
  enabled: true
  worker_concurrency: 4              # 单 Worker 并发数
  cluster_concurrency: 16            # 集群总并发上限
  tenant_concurrency: 8              # 单租户并发上限
  max_file_bytes: 52428800           # 单文件上传上限（50 MiB）
  allowed_web_hosts:                 # 可选：允许「收录网页」访问的公开域名白名单
    - "docs.example.com"
  files:
    backend: agfs
    base_url: "http://127.0.0.1:1833"
    mount_prefix: /memorybot
```

**单机 / 多实例启动**：

```bash
# 单机模式（两个终端使用同一份 ogmem.yaml）
uv run ogmem start local -d -c ./ogmem.yaml     # HTTP 服务 + 前台（/memory-viewer/#bot 与独立 /bot）
uv run ogmem bot worker -c ./ogmem.yaml         # 后台执行任务与定时计划

# 多实例生产模式（各接入节点与执行节点共享同一数据库、向量库和 AGFS 挂载）
# 接入节点：
OGMEM_CONFIG=/etc/ogmemory/ogmem.yaml uv run gunicorn -c python:server.gunicorn_config -w 2 --threads 16 -b 0.0.0.0:8090 server.app:app
# 执行节点（任意节点退出后，租约到期即由其他实例无缝接续同一任务，计划触发严格去重）：
uv run ogmem bot worker -c /etc/ogmemory/ogmem.yaml
```

#### 可视化操作体验

1. **连接与专用会话身份配置**：打开 `/memory-viewer/`（或直接访问 `/bot`），输入管理员分配的用户 API Key 连接后进入左侧 **memoryBot**。首次使用时点击 **会话设置**，在 **会话身份 → 新建 Agent** 中注册归属当前执行用户的专用 Agent（`POST /api/v1/bot/identities`）；后续新会话自动复用已选专用身份，需隔离 Agent 经验时可另建独立身份。ROOT 操作者可先选择目标租户与执行用户，租户管理员可选择本租户执行用户，普通用户固定为本人。

![oGMemory 连接弹窗，密钥输入框下方是连接按钮](assets/memorybot/usage/connect.png)

![会话设置包含会话身份、记忆来源与知识库三个页签](assets/memorybot/session-settings.jpg)

2. **记忆来源与知识库整库选择**：在 **会话设置 → 记忆来源** 中按 **用户记忆**（当前租户与执行用户空间，对应主导航 `users/`）与 **Agent 记忆**（当前专用 Agent 与其他只读已授权 Agent，对应 `agents/`）逐项勾选（`memory_owners`）；在 **知识库** 页签勾选执行用户可读的个人或共享知识库（`knowledge_base_ids`），库内新增文档在索引完成后动态参与检索。点击 **保存并用于新会话**；历史会话固定保留创建时的身份与范围。

![用户记忆与 Agent 记忆来源分组选择](assets/memorybot/session-memory-sources.jpg)

![会话设置中按整库勾选个人或共享知识库](assets/memorybot/session-settings-knowledge.jpg)

3. **上传资料与网页收录**：在 **资料** 页上传 TXT / Markdown / CSV（≤ 50 MiB）或通过 **收录网页** 抓取 `allowed_web_hosts` 白名单内的公开网页；状态变为 **可用** 后点击 **用于对话**，作为本条消息附件独立参与取材。

![资料与成果页面显示三份发布依据及手册稿件，每行有用于对话、下载和处理记录](assets/memorybot/usage/files.png)

4. **跨会话问答、流式回复与原文引用**：对话支持增量流式 Markdown 渲染（稳定保留已完成段落、表格与代码块，向上阅读时可点击 **最新消息** 返回底部，执行中支持 **停止生成**）。展开回复下方的 **执行过程** 可查看每步状态与记忆落盘进度，展开 **N 项来源** 可按 `[S1]`、`[S2]`、`[S3]` 核对原文归属并下载原件。

![连续流式回复、来源归属与执行过程](assets/memorybot/session-reply.jpg)

![对话显示青禾放行核对结果和检索记忆、读取资料、生成回复的执行步骤](assets/memorybot/usage/chat-evidence.png)

![来源列表展开后显示文件名、引用原文和下载来源](assets/memorybot/usage/chat-citations.png)

5. **内置 5 类模板、成果修订与自定义 Skill 模板**：在 **生成设置** 中可直接选用 5 个内置模板，支持输出 Markdown 或 CSV；选中历史成果再次发起对话即可生成修订版（自动通过 `previous_file_id` 关联原稿）。管理员也可在 `SKILL.md` 的 YAML Frontmatter 中声明 `memorybot_template` 并发布为 Agent Skill，使获授权用户在前台、HTTP 和 CLI 共享同一业务模板。

| 内置模板 ID | 名称 | 默认输出格式 | 核心用途 |
| --- | --- | --- | --- |
| `weekly_report` | 周报 | `markdown` | 按已完成、待办、风险与下周计划整理，保留负责人与日期。 |
| `handover` | 交接稿 | `markdown` | 整理背景、已完成、待办、风险与资料入口，标明未知项。 |
| `handbook` | 多资料手册 | `markdown` | 逐份资料分段检查点生成独立章节，并汇总目录与跨资料结论。 |
| `release_check` | 发布检查 | `markdown`、`csv` | 按清单逐项核对证据，输出完成/待办/待确认状态与来源引用。 |
| `csv_summary` | CSV 分组统计 | `csv`、`markdown` | 按第一列分组并对第二列数值执行确定性高精度求和（含负数冲销与总计）。 |

![输入框列出三项附件，生成设置中选择发布检查及 CSV 成果格式](assets/memorybot/usage/compose-template.png)

6. **一次性与周期性计划**：在 **计划 → 新建计划** 中绑定归属会话、模板与资料，支持 **一次提醒**（`--at`）、**固定间隔**（`--interval` ≥ 60 秒）和 **按周重复**（`--weekdays` + `--local-time` + `--timezone`）。到点后结果自动进入目标会话，多实例部署下同一计划触发时间严格去重。

![新建计划表单已填写计划名称、归属会话、任务内容和一次提醒时间](assets/memorybot/usage/plan-dialog.png)

![计划列表按行展示周报和提醒的状态以及执行记录入口](assets/memorybot/usage/plans.png)

7. **显式记忆维护**：在 **记忆** 页选择 **我的记忆** 或 **会话可读记忆** 检索记录，可直接执行 **记住信息**（`remember`）、**更正**（`correct`）、**遗忘**（`forget`，保留原始资料但屏蔽后续问答与自动整理）或凭原 URI **重新记住**。

![记忆页面可选择浏览范围、查询晚班交接，并在匹配条目上更正或遗忘](assets/memorybot/usage/memories.png)

#### 流式事件（SSE）、待确认处理与备份恢复

- **持久 SSE 与断点续传**：`GET /api/v1/bot/tasks/{task_id}/events` 流式推送任务进度与记忆整理状态；断线重连携带 `Last-Event-ID: {task_id}:{event_seq}`（或 `?after=<seq>`）。若旧事件已超过保留窗口（默认 `event_retention_days: 7`），服务返回 **HTTP `410 EVENT_CURSOR_EXPIRED`** 及 `snapshot_url`、`last_event_seq`，客户端拉取 `GET /api/v1/bot/tasks/{task_id}` 快照即可无缝恢复。
- **任务取消与待确认核对**：运行中任务可通过 `POST /api/v1/bot/tasks/{task_id}/cancel` 停止；若外部操作结果不确定进入 `waiting_confirmation`（或会话存在 `pending_memory_confirmations`），通过 `POST /api/v1/bot/tasks/{task_id}/confirm` 提交 `{"operation_id": "<原编号>", "decision": "recheck" | "cancel"}` 核对或取消。
- **数据备份与校验**：停写窗口内导出租户文件清单并同步备份 SQL 与 AGFS 卷，恢复后执行完整性校验：

```bash
uv run ogmem bot backup export  -c ./ogmem.yaml    --account-id acme --backup-id bk-001 --manifest ./bot-files.json
uv run ogmem bot backup verify  -c ./restored.yaml --manifest ./bot-files.json
uv run ogmem bot backup release -c ./ogmem.yaml    --manifest ./bot-files.json   # 保留期结束后释放保护
```

#### memoryBot CLI 与 `/api/v1/bot/*` 接口速查

设置环境变量 `OGMEM_HTTP_BASE_URL` 与 `OGMEM_BOT_API_KEY` 后，可通过 `ogmem bot` 或直接调用 HTTP 接口操作全部能力（写请求支持 `Idempotency-Key` 幂等重放，文件下载支持 `Range` 断点续传）：

| 能力域 | `ogmem bot` CLI 命令 | 对应 HTTP 接口（`/api/v1/bot` 前缀） |
| --- | --- | --- |
| 专用身份与来源范围 | —（通过 HTTP 或前台配置；管理员可带 `X-Bot-Account-ID` / `X-Bot-User-ID`） | `GET/POST /identities`、`GET/PATCH /identities/{binding_id}`<br>`GET /memory-sources`、`GET /knowledge-bases`、`GET /context`、`POST /context-preview` |
| 服务与 Agent | `config`、`agent list` | `GET /config`、`GET /agents` |
| 会话管理 | `session create \| list \| show \| rename \| archive \| restore` | `POST/GET /sessions`、`GET/PATCH /sessions/{id}` |
| 对话与任务 | `chat <sid> <text> [--template-id ...] [--file-id ...] --follow`<br>`task show \| events \| cancel \| confirm` | `POST /sessions/{id}/tasks`、`GET /tasks/{id}`<br>`GET /tasks/{id}/events`、`POST /tasks/{id}/cancel \| confirm` |
| 资料与成果 | `file upload \| add-url \| list \| show \| download` | `POST/GET /files`、`GET /files/{id}`、`GET /files/{id}/content` |
| 模板发现 | `template list [--query ...] [--output-format csv\|markdown]` | `GET /templates` |
| 定时计划 | `schedule create \| list \| show \| update \| pause \| resume \| cancel \| runs` | `POST/GET /schedules`、`GET/PATCH /schedules/{id}`、`GET /schedules/{id}/runs` |
| 显式记忆与回执 | `memory list \| remember \| correct \| forget`、`delivery list` | `GET /memories`、`POST /memory-actions`、`GET /deliveries` |
| 后台与备份 | `worker -c ...`、`backup export \| verify \| release` | —（本地运维进程） |

---

## 计费与配额（Memory Credits）

oGMemory 内置面向多租户的 **Memory Credits** 双账本计费与配额治理能力（完整操作与运维排查见 [记忆计费与配额指南](guides/billing-credits.md)）：

- **双账本与严格角色隔离**：对外以 **`1 Credit = 1,000 milli_credits`** 计量业务操作（写入、压缩、检索、读取、轨迹上报、技能沉淀）与小时级存储快照（记忆、向量索引、轨迹），所有对外接口与导出账单均脱敏，不暴露底层模型名称、Token 数与采购成本；对内以 **`1 USD = 1,000,000 micros`** 记录上游 LLM / Embedding / Decision 采购成本暗账，**仅 `ROOT` 角色可见**。
- **SQL 与 AGFS 账本**：`billing.storage_backend: auto` 对纯 openGauss/PostgreSQL 存储选择 SQL，其他模式使用 AGFS LocalFS。计量事件异步刷盘，可从本地 WAL 恢复。
- **渐进式配额治理（`QuotaGuard`）**：`shadow` 模式观测用量，`enforce` 模式执行配置的降级或拒绝策略。默认预警阈值为 80%。Webhook 使用 HMAC-SHA256 签名，记忆删除保持免费。

### 快速启用与配置

```yaml
auth:
  role_control_enabled: true

billing:
  enabled: true                        # 省略此字段时读取 OGMEM_BILLING_ENABLED
  storage_backend: "auto"              # auto | sql | agfs
  storage_snapshot_enabled: true       # 小时级存储计量（记忆/向量/轨迹）
  quota_enforcement_mode: "shadow"     # shadow（仅观测）| enforce（超额降级或拦截）
  webhook_url: ""                      # 可选：配额预警与超额事件回调地址
  webhook_secret: ""                   # 启用 Webhook 投递时必填
```

### Memory Viewer 计费入口

在提供计费视图的部署中，可用已注册的身份访问 `/memory-viewer/#billing`。成员可读本人账单和租户简要配额状态，管理员可查询本租户账单。部署级操作使用已鉴权的管理接口。

### HTTP 接口与 `ogmem billing` CLI 速查

```bash
export OGMEM_HTTP_BASE_URL="http://127.0.0.1:8090"
export OGMEM_MCP_API_KEY="$ADMIN_KEY"

ogmem billing summary --group-by meter            # 汇总与按维度构成（GET /api/v1/billing/summary）
ogmem billing usage --granularity day             # 日/小时趋势或 raw 明细（GET /api/v1/billing/usage）
ogmem billing storage                             # 租户存储快照（GET /api/v1/billing/storage）
ogmem billing quota                               # 配额状态（GET /api/v1/billing/quota）
ogmem billing export --format csv -o bill.csv     # 导出脱敏对账单（GET /api/v1/billing/export）

# ROOT 专属管理命令
ogmem billing --api-key "$ROOT_KEY" cost-margin --group-by model   # GET /api/v1/admin/billing/cost-margin
ogmem billing --api-key "$ROOT_KEY" rate-cards --active-only       # GET /api/v1/admin/billing/rate-cards
ogmem billing --api-key "$ROOT_KEY" reconcile --account acme       # POST /api/v1/admin/billing/reconcile
```

---

## 接入方式与客户端生态

各客户端共用同一套租户、用户、Agent 身份与 API Key，在不同端无缝延续同一份长期记忆：

| 接入方式 | 入口 / 协议 | 详细文档 |
| --- | --- | --- |
| HTTP REST | `/api/v1/memories/*`、会话与管理接口 | [HTTP API 接入指南](integrations/apis/http-rest.md) |
| Python SDK | `MemoryService`、`MemoryWriteAPI`、`ReadAPI` | [Python API 接入指南](integrations/apis/python-api.md) |
| MCP Server | stdio、Streamable HTTP、SSE（`ogmemory://types`、`ogmemory://status`） | [MCP 接入指南](integrations/apis/mcp.md) |
| Python 框架中间件 | LangChain Deep Agents（`OGMemoryMiddleware`） | [Deep Agents 对接指南](integrations/apis/deepagents.md) |
| 主流 Agent 宿主插件 | OpenClaw、Claude Code、Codex、ZCode、OpenCode、DeepSeek Harness、Hermes、QwenPaw、通用 Agent Plugin | [OpenClaw](integrations/agents/openclaw.md) · [Claude Code](integrations/agents/claude-code.md) · [Codex](integrations/agents/codex.md) · [ZCode](integrations/agents/zcode.md) · [OpenCode](integrations/agents/opencode.md) · [DeepSeek Harness](integrations/agents/deepseek-harness.md) · [Hermes](integrations/agents/hermes.md) · [QwenPaw](integrations/agents/qwenpaw.md) · [通用插件](integrations/agents/agent-plugins.md) |

### 一键生成客户端配置与开启 MCP 读写

```bash
# 为 MCP 或指定 Agent 自动生成连接配置与安装说明（--agent 支持 mcp / openclaw / claude-code / codex / zcode / opencode / deepseek-harness / hermes / deepagents / agent-plugins）
python -m cli.main onboard --mode plugin --agent mcp --non-interactive \
  --ogmem-url "http://127.0.0.1:8090" \
  --mcp-url "http://127.0.0.1:8091/mcp" \
  --ogmem-api-key-env OG_AUTH_API_KEY \
  --account-id acme --user-id bob --agent-id ops-agent \
  --output-dir ./client-config
```

MCP 服务端默认开放只读工具集；如需允许客户端直接写入记忆、删除记忆或编辑代码，可在 `ogmem.yaml` 中显式配置（远程访问同时配置 `allowed_hosts`）：

```yaml
mcp:
  enabled: true
  default_toolset: read-write        # read-only / read-write / all
  enable_write_tools: true
  enable_delete_tools: false         # 按需开启 ogm_delete_memory / ogm_delete_skill
  enable_code_edit_tools: false      # 按需开启 ogm_edit_file
  allowed_hosts: ["127.0.0.1", "localhost"]
```
