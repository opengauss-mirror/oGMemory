# oGMemory 软件架构与设计文档总览

[文档中心](../README_zh.md) · [English](README.md) | 中文

本文档是 oGMemory 的统一系统架构与核心设计参考，覆盖多租户控制面、记忆写入与 Dreaming 维护、存储抽象与缓存/迁移、分层检索与上下文组装、工具输出治理、技能沉淀、关系图与场景运行时、代码理解与知识库、多模态长视频流水线，以及团队空间与 memoryBot 工作台。

---

## 软件详细设计文档目录

本目录集中维护 oGMemory 的软件架构总览与各子系统详细设计文档；面向产品用户的操作手册与界面指南见[特性与用户使用指南](../features.md)。

| 设计文档 | 覆盖范围 |
| --- | --- |
| [仓库目录结构与模块边界](repository-layout.md) | 全仓 30+ 源码与配置目录职责划分及模块依赖边界 |
| [记忆写入与异步索引设计](memory-pipeline.md) | 实体/偏好卡片格式、两阶段节点处理、写回执、Outbox 异步投影与 `DirectorySummarizer` 摘要流 |
| [Dreaming 后台整理与召回快照复用设计](dreaming.md) | 证据置信度与价值评分、等价/互补合并、时态压制与历史读取、冷热退役恢复与 `ContextReader` 批读复用 |
| [存储抽象、缓存运行时与离线迁移设计](storage-and-cache.md) | `ContextFS` 双存储、AGFS 目录规范 v1（4 步原子写序与 `RepairJob`）、`cache_runtime`/CacheFS 与离线迁移协调/恢复 |
| [检索、上下文编排与技能沉淀设计](context-and-skills.md) | L0/L1/L2 分层与原生 BM25 混合检索、8 槽位预算与两阶段压缩、工具结果外置化 v2、技能沉淀（Worked Examples IR）与 Agent 经验记忆 |
| [记忆关系图与场景运行时设计](graph-and-scene.md) | SQL 语义关系图（`SemanticContextGraph`）、异构图（`MemoryGraph` + 增量 PageRank）与场景记忆运行时（`Scene Runtime`） |
| [代码理解与知识库资源设计](knowledge-and-code.md) | 白名单代码工作区同步、四路融合检索（`full`/`candidate_local`）、精确编辑与知识库文档资源（`DocumentBackend`/RAGFlow/SQL CAS） |
| [多模态记忆、算子服务与 M3 流水线设计](multimodal-and-m3.md) | 多模态记忆分层架构、Operator Service（13 算子、DAG、`when` 表达式）与 M3 长视频流水线（续跑、语义整合、3 层有界 QA） |
| [团队共享空间与 memoryBot 架构设计](workspaces-and-spaces.md) | 团队共享空间控制面/脱敏/ACL/8 路并发读、Memory Viewer SPA、端口边界及 memoryBot 多实例架构与架构图 |

---

## 1. 总体架构、核心领域模型与仓库布局

### 1.1 端到端系统架构

oGMemory 将 AI Agent 的上下文视为具备完整生命周期的持久化数据资产，通过**统一的 `ctx://` 虚拟文件系统抽象**、**YAML 驱动的声明式 Schema 路由**、**可插拔存储与索引投影**以及**多入口服务编排**，在 Agent 循环的六个边界（消息到达、推理准备、工具调用、轮次结束、上下文压缩、会话关闭）提供长期记忆与上下文治理能力。

```mermaid
flowchart TB
    subgraph Clients["接入入口（Clients & Workbenches）"]
        A1["原生 Agent 插件<br/>OpenClaw / Claude Code / Codex / ZCode /<br/>OpenCode / DSH / Hermes / DeepAgents / QwenPaw"]
        A2["标准协议<br/>HTTP REST · MCP (stdio/SSE/Streamable HTTP) · Python SDK"]
        A3["Web 工作台与助手<br/>Memory Viewer (/memory-viewer/) · Team Spaces · memoryBot"]
    end

    subgraph Control["服务编排与安全控制面（server/ & service/）"]
        AUTH["AuthService & TenantAdmin<br/>Account → User [ROOT/ADMIN/MEMBER] → Agent"]
        SVC["MemoryService & Read/Write API<br/>会话生命周期 · 压缩 · 工具治理 · 团队空间 · 离线迁移"]
        BOT["BotService & BotWorker<br/>任务队列 · 租约恢复 · SSE 流 · 定时计划"]
        DOC["DocumentResourceRuntime<br/>知识库目录 · 成员 ACL · DocumentBackend"]
    end

    subgraph Pipelines["核心读写与智能子系统"]
        WR["写入与维护链路<br/>Fast/Eager/Lazy/Deterministic 抽取 → PolicyRouter → ContextWriter → Dreaming"]
        RD["检索与组装链路<br/>QueryPlanner → SeedRetriever (Vector+BM25 RRF) → HierarchicalSearcher → 4-Tier TokenBudget"]
        EXT["可选扩展子系统<br/>SemanticContextGraph · Scene Runtime · Skill Sedimentation · Code Search · Multimodal / M3"]
    end

    subgraph Storage["持久化存储、缓存与异步索引（fs/ & index/ & providers/ & cache_runtime/）"]
        CFS["ContextFS (ctx:// 虚拟文件系统)<br/>SQLContextFS (openGauss/PG + RLS)  |  AGFSContextFS (HTTP/Native)"]
        CACHE["Go cache_runtime + AGFS CacheFS<br/>RedisProvider / DynamicProvider (C ABI v1)"]
        OB["双端 Outbox 与后台 Worker<br/>SQL LISTEN/NOTIFY · AGFS .outbox/.processing · RepairJob"]
        IDX["多引擎检索引擎<br/>openGauss / pgvector / Chroma / Milvus · openGauss BM25 / SQLite FTS5 · SQLGraphStore"]
    end

    A1 & A2 & A3 --> AUTH --> SVC
    A3 --> BOT --> SVC
    A3 --> DOC
    SVC --> WR & RD & EXT
    WR --> CFS
    RD --> CFS & IDX
    EXT --> CFS & IDX
    CFS --> OB --> IDX
    CFS -. "AGFS 读缓存（单写者）" .-> CACHE
```

### 1.2 核心领域模型

核心运行时数据对象定义在 `core/models.py` 与 `scene/models.py` 中，采用轻量 dataclass 契约确保跨层零隐式耦合：

| 模型 | 所在模块 | 核心职责与关键字段 |
| --- | --- | --- |
| `RequestContext` | `core/models.py` | 全链路多租户执行上下文，携带不可伪造的 `account_id`、`user_id`、`agent_id`、`session_id`、`trace_id`、`role` 与 `visible_owner_spaces`。所有存储与检索调用均以此为鉴权依据。 |
| `ContextNode` | `core/models.py` | 权威记忆节点，包含 `uri`、`context_type`（`MEMORY`/`SKILL`/`RESOURCE`）、`category`、`level`、`owner_space`，以及三层内容 `abstract`（L0）、`overview`（L1）、`content`（L2）与 `metadata`。 |
| `RelationEdge` / `RelationNeighbor` | `core/models.py` | 有向语义关系边（`from_uri`、`to_uri`、`relation_type`、`weight`、`reason`）及带版本化边向量投影（`edge_projection`、`source_revision`、`target_revision`）的已授权邻居视图。 |
| `CandidateMemory` | `core/models.py` | 抽取阶段产出的结构化候选，携带 `category`、`owner_scope`、`routing_key`、时空/主体限定（`when`/`who`/`where`/`scope_ref`）、`provenance_ids`、`target_uri`、`expected_version` 与别名集合。 |
| `WritePlan` | `core/models.py` | `MergePolicy` 输出的写入计划（`action`: `create`/`merge`/`append`/`skip`、`target_uri`、`merged_fields`、`relation_edges`），由 `ContextWriter` 执行原子落盘。 |
| `IndexRecord` | `core/models.py` | 向量/词法投影记录，主键 `id = sha256(uri + ":" + str(level))[:16]` 天然支持幂等 Upsert；`filters` **必须**包含 `account_id` 与 `owner_space` 以防止跨租户泄露。 |
| `OutboxEvent` | `core/models.py` | 异步投影与维护事件（`UPSERT_CONTEXT`、`UPSERT_DIRECTORY`、`DELETE_CONTEXT`、`ARCHIVE_CONTEXT`、`MOVE_CONTEXT`、`UPSERT_RELATION`、`PROJECT_GRAPH`、`DREAM_MEMORY`），支持指数退避重试与死信队列（DLQ）。 |
| `TypedQuery` / `TokenBudget` / `ComposedContext` | `core/models.py` | 查询规划、四级优先级 Token 预算分配（`identity`/`session_state`/`archive`/`working_set`）与面向模型提示词槽位的组装结果。 |
| `SceneSnapshot` / `SceneRecord` | `scene/models.py` | 按 `(account_id, owner_space)` 维护的场景记忆快照，通过单调递增的 `revision` 实施乐观并发控制，记录 `SceneCluster` 质心、边界、时间跨度与 `SceneMember` 成员版本。 |

### 1.3 仓库顶层目录结构（30 个顶层目录）

| 分类 | 目录 | 职责说明 |
| --- | --- | --- |
| **核心引擎** | `core/` | 领域模型、协议接口、URI 解析、错误体系、校验与 Dreaming 证据/访问工具 |
| | `fs/` | `ContextFS` 实现：`sql_adapter/`（openGauss/PG + RLS）、`agfs_adapter/`（HTTP/Native、快照、Dreaming 与团队空间桥接） |
| | `extraction/` | YAML Schema 注册表、`fast`/`eager`/`lazy`/`deterministic` 抽取器、卡片校验、两阶段节点处理与多模态算子框架 |
| | `commit/` | 策略路由、4 种合并策略、原子写入器、写回执、双端 Outbox 与 Dreaming 后台整合引擎 |
| | `index/` | `IndexRecordBuilder`、多引擎 `OutboxWorker`、SQL `LISTEN/NOTIFY` 监听、目录 DAG 摘要与 `RepairJob` |
| | `retrieval/` | 查询规划、混合/分层/无向量检索、热度与有效事实排序、JEV 决策重排、语义图扩展、四路代码搜索与访问追踪 |
| | `providers/` | LLM、Embedding、Decision（JEV）、向量库（openGauss/Chroma/Milvus/Memory）、图存储、RAGFlow 与统一配置加载 |
| | `service/` | `MemoryWriteAPI`、`MemoryReadAPI`、代码资源与同步、工具输出过滤、团队空间生命周期、离线迁移协调与 `GraphService`/`OperatorService` |
| | `server/` | Flask HTTP API（`app.py`）、团队管理网关（`management_app.py`）、MCP 服务、认证与租户管理、知识库 API、离线迁移服务与 Memory Viewer 静态 SPA |
| | `session/` | 会话状态管理、Layer 2 滚动压缩、归档存储与合并、TopicBuffer 与压缩质量评估 |
| **业务与智能扩展** | `features/` | 工具结果外化 v2（Artifact Store + Stub）与 KV-Cache 延迟外化优化 |
| | `skills/` | Agent Skill 工件规范、Trace 脱敏压缩、自动技能沉淀 Worker 与 Worked Examples IR |
| | `scene/` | 场景记忆领域模型、SQL 持久化、异步聚类与检索增强 |
| | `memorybot/` | memoryBot 服务、多实例任务执行器、工具循环、模板注册表、AGFS/SQL 网关与备份校验 |
| | `m3/` | M3 长视频多模态流水线驱动、声明式编排器、有界上下文 ReAct QA 与评测工具 |
| **基础设施与客户端** | `agfs/` | Go 实现的 AGFS 服务、插件体系（`localfs`/`s3fs`/`sqlfs`/`queuefs`）、CacheFS 包装与 `libagfsbinding` 原生绑定 |
| | `cache_runtime/` | 独立 Go 缓存运行时模块：统一 KV 契约、内置 `RedisProvider` 与 C ABI v1 `DynamicProvider` |
| | `cli/` | `ogmem` 统一命令行（12 个子命令：部署向导、启停、MCP、Skill、Migration、Bot 等） |
| | `plugins/` | 9 个可独立安装的 Agent 宿主插件与通用包（`openclaw`、`claude-code`、`ogmemory`[Codex]、`zcode`、`opencode`、`deepseek-harness`、`hermes`、`qwenpaw`、`agent-plugins`） |
| | `integrations/` | 进程内 Python 框架集成（如 `integrations/deepagents/` LangChain Deep Agents 中间件） |
| **配置、部署与验证** | `config/` | 统一配置模板（`ogmem.reference.yaml`、`agfs/config.reference.yaml`、`operators.reference.yaml`、`m3/pipelines/*.yaml`） |
| | `deploy/` | Compose 栈、ARM64 一键部署脚本、openGauss 部署指南与独立升级脚本 |
| | `docker/` | 容器镜像构建文件（Compose / Standalone / CV）与入口脚本 |
| | `docs/` | 中英双语用户文档、架构设计、配置参考、运维手册、集成指南与评测文档 |
| | `examples/` | HTTP、Python SDK、Deep Agents 与索引服务可运行示例 |
| | `scripts/` | 本地 SQL 启动、部署检查、独立 `cv_service.py`、BEAM/LoCoMo/M3 评测与运维辅助脚本 |
| | `benchmarks/` | 基准评测清单与结果归档（如 `tau2-bench`） |
| | `perf/` | 离线性能采集与成本分析工具 |
| | `tests/` | 分层测试套件：`contract/`、`unit/`、`integration/`、`e2e/` |
| | `specs/` | 内部接口规格与协议参考 |

### 1.4 部署拓扑与进程不变量

- **本地单机模式（默认）**：`storage.backend: sql` + `vector_db.type: opengauss`（或 `chroma`），单进程通过 `ogmem start local -d` 启动 HTTP API 与 Memory Viewer，内嵌异步索引与恢复调度。
- **生产高可用拓扑**：多副本 Gunicorn HTTP 接入节点（必须通过 `-c python:server.gunicorn_config` 启动以在 worker fork 之后正确挂载恢复与调度钩子）+ 独立 MCP 服务（`ogmem mcp --transport streamable-http`）+ 共享 openGauss（7.0.0-RC3 / 7.0.0 LTS 支持原生 BM25）或外部 Milvus + 可选独立 AGFS（单写者挂载可开启 CacheFS）。
- **关键进程不变量**：
  - 数据库连接池、Native AGFS 句柄与 CacheRuntime 句柄严禁跨 `fork()` 复用，必须在子进程初始化后创建。
  - 配置为进程级单例，API 节点、MCP 服务与独立索引 Worker 必须加载一致的存储、向量、倒排与特性配置。

---

## 2. 多租户控制面、RBAC 与命名空间隔离

### 2.1 三层租户与角色模型

启用 `auth.role_control_enabled: true` 后，控制面（`server/auth.py`、`server/tenant_admin.py`）维护严格的三层主体体系：

```text
Account (租户)
 ├── User [ROOT | ADMIN | MEMBER]     ──▶ 持有独立用户 API Key（user_key），拥有 user:{user_id} 空间
 └── Agent (归属某一 User 或租户)      ──▶ 拥有 agent:{agent_id} 空间，经授权后可被用户会话调用
```

- **ROOT**：部署级管理员（`auth.root_api_key`），负责创建租户、首位租户管理员及跨租户管理操作。
- **ADMIN**：租户级管理员（`auth.admin_api_keys` 或控制面颁发），管理本租户内的用户、Agent、团队空间与共享知识库。
- **MEMBER**：普通用户，仅能访问本人空间（`user:{user_id}`）、显式授权的 Agent 空间、已加入的团队空间以及拥有读/写 ACL 的知识库。

### 2.2 `ctx://` 统一命名空间

所有上下文对象均以租户隔离的 `ctx://` URI 寻址：

| 作用域 | 标准 URI 模板 | 说明 |
| --- | --- | --- |
| 用户长期记忆 | `ctx://{account}/users/{user}/memories/{category}/{slug}` | Profile 为固定单文件 `.../memories/profile` |
| Agent 记忆与经验 | `ctx://{account}/agents/{agent}/memories/{category}/{slug}` | 存放 `case`、`experience`、`tool` 等 Agent 专属记忆 |
| Agent 技能包 | `ctx://{account}/agents/{agent}/skills/{source}/{skill_name}` | `generated`（沉淀）或 `imported`（导入），含 `SKILL.md` 及附属文件 |
| 会话归档与状态 | `ctx://{account}/sessions/{session_id}/...` | 保存原文归档、滚动摘要与持久化会话状态 |
| 知识库文档资源 | `ctx://{account}/resources/doc-{resource_id.hex}` | 账号级稳定 URI，替换文档正文时保持 URI 不变 |

### 2.3 纵深隔离机制

1. **数据库行级安全（RLS）**：`SQLContextFS` 与 `SQLGraphStore` 在每次数据库事务入口执行 `bind_tenant`，向连接注入租户会话变量（GUC），确保 SQL 查询在存储引擎层强制按 `account_id` 过滤。
2. **索引前置过滤**：所有向量索引与倒排索引写入强制携带 `filters = {"account_id": ..., "owner_space": ...}`，检索查询在进入向量/BM25 召回前即绑定调用方的 `account_id` 与 `visible_owner_spaces`。
3. **权威存储二次水合（Fail-Closed Hydration）**：向量或图谱返回的候选 URI 在最终组装前必须回读权威 `ContextFS` 并校验当前 `RequestContext` 权限、节点 `ACTIVE` 状态及版本一致性，彻底杜绝过期索引或跨空间泄露。

---

## 3. 记忆写入、抽取与 Dreaming 维护生命周期

### 3.1 写入与后台整合全流程

```mermaid
flowchart LR
    TURN["after_turn / ingest / write"] --> BUF["会话缓冲与阈值判定<br/>(after_turn_threshold)"]
    BUF --> EXT{"抽取引擎与模式"}
    EXT -->|"engine=deterministic"| DET["spaCy NER + 规则引擎"]
    EXT -->|"mode=fast (默认)"| FAST["单次 LLM 调用<br/>新卡 + 旧卡更新 + 摘要"]
    EXT -->|"mode=eager"| EAGER["预取记忆 + 单/双轮抽取"]
    EXT -->|"mode=lazy"| LAZY["有界 ReAct 循环<br/>(原生 LLM 或 JEV 控制器)"]
    EAGER & LAZY -. "node_processing_enabled" .-> NP["两阶段节点处理<br/>Stage A Drafts → Stage B temp=0 合并"]
    DET & FAST & EAGER & LAZY & NP --> CARD{"卡片校验<br/>(card_format_enabled)"}
    CARD -->|"格式异常"| REC["持久化源恢复队列<br/>2 次生成重试 / 3 次瞬态重试 → 降级归档"]
    CARD -->|"通过"| PR["PolicyRouter<br/>4 种合并策略 + 乐观锁版本校验"]
    PR --> CW["ContextWriter 原子落盘 + 写回执"]
    CW --> OB["OutboxEvent 投影<br/>Vector + Lexical + Graph + Scene"]
    OB -->|"投影就绪 / UTC 每日巡检"| DRM["Dreaming 后台维护<br/>去重合并 · 延迟跨节点语义归并 ·<br/>有效事实/生命周期 · 佐证晋升/降级"]
```

### 3.2 抽取模式与引擎

- **`fast`（服务端默认）**：每个抽取批次仅发一次 LLM 请求，同时产出新记忆卡、已读取旧卡的更新操作和会话摘要。服务端校验操作合法性与旧卡版本，并使用本地规则生成归档摘要。未显式配置 `mode` 时，若启用了双轮抽取、两阶段节点处理、来源事件归并或目录摘要，系统自动回退为 `eager`。
- **`eager`**：预取相关已有记忆后执行原生单轮或双轮（`dual_pass_enabled`）抽取，支持按分片并发执行（`OGMEM_EXTRACT_MAX_WORKERS`）及超时保护（`OGMEM_EXTRACT_SPAN_TIMEOUT`）。
- **`lazy`**：通过有轮次上限的 ReAct 工具循环按需读取旧记忆再决定写入；当配置了 `decision` 块时自动切换为 JEV 决策控制器，以 `read_probability_threshold`（默认 `0.70`）在单轮中批量决定旧记忆读取与覆盖率检查。
- **`deterministic`**：基于 `spacy`（中英文模型）与确定性规则执行无 LLM 抽取，配置生效时优先于所有 LLM 模式。

### 3.3 13 个内置 YAML Schema 与 4 种合并策略

`SchemaRegistry` 在启动时加载 `extraction/schemas/definitions/` 下的 13 个核心 Schema（另含 `agent_definitions/` 中的 `agent_tool` 与 `agent_experience`），由 `PolicyRouter` 依据 `operation_mode`、`is_single_file` 与 `owner_scope` 自动路由到 4 种合并策略：

| 合并策略 | 路由规则 | 适用 Schema（13 核心类别） | 写入语义与并发保护 |
| --- | --- | --- | --- |
| `ProfilePolicy` | `upsert` + `is_single_file` | `profile` | 固定 URI 持续融合，校验 `expected_version` 乐观锁，无实质变更自动 `skip` |
| `AggregateTopicPolicy` | `upsert` + multi-file | `preference`、`entity`、`pattern`、`fact`、`relation` | 按归一化 `routing_key` 聚合演进，保留合并后的 `provenance_ids` 与别名元数据 |
| `AppendOnlyPolicy` | `add_only` | `event`、`case`、`session_archive`、`session_summary` | 不可变历史记录，每次分配独立事件/归档 ID 追加写入，不覆盖既有事实 |
| `SkillToolPolicy` | `agent` scope + `/skills/` 或工具经验 | `skill`、`tool`、`experience`（及 Trace 沉淀的 `agent_tool`、`agent_experience`） | 按技能/工具标识做幂等更新与版本演进 |

所有写入均生成持久化**写回执（Write Receipt）**，使重试或崩溃恢复在相同 `clientRequestId` / 操作标识下保持严格幂等。

### 3.4 记忆卡片格式与两阶段节点处理

- **记忆卡片格式（`card_format_enabled`）**：规范 `entity`（单行摘要、要点概览、单一 H1 标题 + 命名 H2 事实分区）与 `preference`（单一 H1 主题 + 偏好要点）的 Markdown 结构。校验位于候选接收前与落盘前两个关卡；格式失败时将原始对话块转入持久化源恢复任务（同步请求返回 `status=queued, reason=memory_card_format`），后台执行最多 2 次带错误提示的重新生成（外加 3 次瞬态模型错误退避重试）。若全部耗尽，基于已落盘原话生成确定性降级归档（`memory_extraction_degraded=true`），确保零原文丢失。服务重启时，SQL 通过无内容目录表 `extraction_work_accounts` 发现待恢复任务，AGFS 通过可续租存储锁接管。
- **两阶段主题节点处理（`node_processing_enabled`）**：Stage A（`eager` 单轮或 `lazy` 单次 ReAct）保留跨分片互补的 entity/preference 草稿及完整聚焦上下文并持久化；Stage B 在 `temperature=0` 下按 `(category, owner, scope, preference_holder)` 分区，结合分页目录、词法/精确匹配与向量预取构建候选快照，在单次有界响应中完成 `create`/`update`/`noop`/`defer` 决策并生成局部精确编辑。同 owner/category 通过身份栅栏（identity fence）串行化写操作，跨 owner 并发执行；写前版本冲突自动刷新快照并重建检查点重放。

### 3.5 Dreaming 后台整合、有效事实与延迟语义归并

Dreaming（`commit/dreaming.py`、`commit/dreaming_policy.py`、`commit/dreaming_facts.py`、`commit/dreaming_promotion.py`）是面向已提交记忆节点的异步后台维护引擎：

1. **周期与事件双触发调度**：
   - 节点完成向量投影后，`Dreaming.projection_ready()` 立即按 `(uri, version, created_at)` 幂等投递 `DREAM_MEMORY` Outbox 事件；
   - 后台调度器每日按 UTC 日期执行 `Dreaming.sweep()`，巡检所有符合条件的管理类别（`case`、`entity`、`event`、`experience`、`pattern`、`preference`、`profile`、`skill`、`tool`），避免重复评审同版本节点。
2. **原生 SQL 与 AGFS 持久化合并及中断回执重放**：
   - 针对等价声明或同作用域重复节点，SQL 与 AGFS 各自提供原生持久化合并（`merge_dreaming_duplicate`）与崩溃续做（`resume_dreaming_merge`）。
   - 合并过程中通过 `dreaming_receipt_transfer` 将源节点的 `write_receipts`、`projection_receipts`、路由/对象别名及观测来源原子转移至规范代表节点（优先保留 `pinned` 或最早创建节点）。即使进程在合并中途崩溃，重放仍能沿转移回执安全续做并清理冗余索引。
3. **延迟跨节点语义合并与提取恢复保真**：
   - 跨节点的 LLM 语义等价/兼容判定（`equivalent` / `compatible` / `independent`，支持对 `entity`/`preference` 自动合并兼容的卡片分区并重新校验卡片结构）被刻意**延后至写入完成后的 Dreaming 后台阶段**执行，而非阻塞热写入路径。
   - 该设计完整保留了写入阶段的提取恢复状态、检查点贡献者映射与来源归并回执，且仅对包含 `provenance_ids` 且不带冲突时间边界的非 pinned 节点执行语义合流。
4. **生命周期温度、纠错闭环与佐证晋升/降级**：
   - 结合 `AccessTracker` 维护的 30 天 UTC 按日分桶访问统计（`hit_count_30d`、`last_accessed_at`）与热度衰减模型，推进节点温度（`hot`/`warm`/`cold`）与召回资格（`active` → 冷置满 90 天的低价值 `pattern`/`case`/`experience` 进入 `retiring` → 7 天后 `retired`）。带 `pinned`、存在关系边或证据待定的节点自动受保护；节点被显式恢复或重新命中时重置活跃状态。
   - 当新节点携带同作用域纠错事实时，Dreaming 自动定位历史同类节点，关闭旧事实的 `valid_to` 并同步发布 `ARCHIVE_CONTEXT` / 恢复索引事件以更新检索可见性。
   - **佐证晋升（Promotion）与撤回（Demotion）**：当至少两条独立观测来源无反驳地共同支撑同一声明时，Dreaming 自动将 `user:event` 晋升为 `pattern`、将 `agent:case` 晋升为 `experience`（目标路径 `dream_<sha256>`）；若上游支撑节点后续被归档或修正，自动触发撤回与重新对齐。
5. **时态有效事实读取**：
   - 检索与读取路径统一通过 `recall_eligible()`、`projection_hidden()` 与 `valid_at(valid_from, valid_to)` 过滤已退休或超出时效窗口的节点，并结合 `retrieval/current_fact_ranking.py` 的内存 FTS5 对当前有效正文进行排序。

---

## 4. 存储抽象（`ContextFS`）、双 Outbox、CacheFS 与离线迁移

### 4.1 双主存储后端：`SQLContextFS` vs `AGFSContextFS`

| 维度 | `SQLContextFS`（openGauss / PostgreSQL） | `AGFSContextFS`（HTTP / Native AGFS） |
| --- | --- | --- |
| **节点布局** | 关系表 `context_nodes`（按 `account_id` + `uri` 索引，支持 JSONB 元数据与版本列） | 每节点一个目录：`content.md`、`.relations.json`、`.abstract.md`、`.overview.md`、`.meta.json` |
| **并发与原子性** | 数据库事务 + 行级锁/Advisory Lock + 乐观版本号校验 + RLS 强制租户隔离 | 严格 **4 步原子写入顺序**（见下） + 节点更新锁/资源变更锁 + `_read_node_snapshot` 快照复核 |
| **异步通知** | 事务内写入 SQL Outbox 表 + `LISTEN/NOTIFY` 实时唤醒（PG 支持 `FOR UPDATE SKIP LOCKED`，openGauss 按方言能力无缝适配） | `.outbox/{event_id}.json` 持久化 + `.processing` 300s 软锁 + `OutboxScheduler` 定期扫描 |
| **故障修复** | 数据库 ACID 保证原子提交；死信队列与租约超时回收 | `RepairJob` 扫描 `/accounts/**/` 修复孤立 `content.md`、激活完整 `PENDING` 节点或标记 `BROKEN` |

**AGFS 4 步原子写入顺序（不可变更）：**

```text
① 写 content.md（最大载荷先行）
   ↓
② 写 .relations.json（出边关系）
   ↓
③ 并行写 .abstract.md（L0）与 .overview.md（L1）
   ↓
④ 写 .meta.json（status=ACTIVE）   ★ 唯一提交点（PENDING 对上层完全不可见）
   ↓
⑤ 注册 .outbox/{event_id}.json
```

### 4.2 自底向上 DAG 目录摘要

当启用 `memory.directory_summary_enabled: true` 时，`OutboxWorker` 将 `UPSERT_DIRECTORY` 事件交给 `DirectoryEventHandler`：
1. 递归遍历目录树并按子节点计数构建 DAG 依赖（`pending = len(children_dirs) + len(file_children)`）；
2. 叶子节点与子目录完成后自底向上递减父目录计数，`pending == 0` 时收集子节点摘要调用 `DirectorySummarizer`（受 `max_children=50`、`max_concurrent_llm=10` 限制）；
3. LLM 失败时自动切换确定性规则 fallback（按分类聚合统计与 Markdown 列表），写出目录级 `ContextNode` 并向量化发布 L0/L1 索引记录。

### 4.3 多引擎向量与词法索引投影

- **统一记录标识**：普通记忆叶子节点生成 L0 摘要与 L2 正文记录，目录摘要与特定类型节点补充 L1 概览记录；语义图启用时额外生成 L3 连接描述符（排除在常规 BM25 与普通检索之外）。每条记录使用 `sha256(uri:level)[:16]` 作为稳定幂等 ID。
- **向量引擎**：`OpenGaussVectorIndex`（HNSW，兼容 openGauss 原生 `vector(N)` 与 PostgreSQL `pgvector`）、`ChromaVectorIndex`（本地持久化）、`MilvusVectorIndex`（外接 Milvus 2.6）、`InMemoryVectorIndex`（开发测试）。
- **词法/倒排引擎**：`opengauss_native`（原生 BM25，要求 openGauss 7.0.0-RC3 / 7.0.0 LTS）、`sqlite_fts`（`default` 模式使用共享持久化 SQLite，`vector_free` 模式按访问范围构建进程内临时 FTS5）以及无索引字面扫描（`none`）。

### 4.4 统一 Go `cache_runtime/` 与 AGFS `CacheFS`

```mermaid
flowchart LR
    PY["Python ContextFS / Outbox"] -->|"pyagfs HTTP / libagfsbinding"| MFS["AGFS MountableFS"]
    MFS --> CFSW["CachedFileSystem<br/>Policy · Generation · Singleflight"]
    CFSW -->|"Miss / Bypass / Write"| BE["LocalFS / S3FS / SQLite SQLFS"]
    CFSW -->|"Get / Set / MGet / Del"| RT["Go cache_runtime/"]
    RT --> RD["RedisProvider<br/>(Standalone · GETRANGE/GET/SET/DEL)"]
    RT --> DY["DynamicProvider<br/>(C ABI v1: cache_provider_v1.h)"]
    DY --> EXT["外部第三方缓存 .so/.dylib"]
```

- **模块分层**：`cache_runtime/` 是独立 Go module，提供通用字节 KV、批量访问、能力校验（`Require`）、连接复用、超时与并发上限控制及 `OPEN → CLOSING → CLOSED` 优雅关闭状态机。第三方缓存均通过版本化 C ABI v1（`cache_provider_v1.h` + `OV_CACHE_PROVIDER_EXPORT_ENTRY` + Host Allocator）由 `DynamicProvider` 加载，核心仓库不耦合特定商业 SDK。
- **CacheFS 装配与单写者前提**：配置于 AGFS 自身的 `config/agfs/config.reference.yaml`（默认关闭）。包装 `localfs`、`s3fs` 与 SQLite `sqlfs` 挂载，并自动禁用 S3FS/SQLFS 内部缓存以避免双层陈旧数据。要求**单个 AGFS 实例独占目标存储挂载写入**，多 Python 客户端可并发经由该 AGFS 读写。
- **Key 与二进制信封**：使用 `ogmem:cachefs:v1:<deployment>:<mount-id>:<epoch>:{file|dir}:<path-hash>` 隔离部署、挂载与代次，信封头为 `OGCF\x01` + JSON（含规范路径碰撞校验、逻辑过期与完整 `FileInfo`）。
- **准入与三类策略**：默认缓存完整小文件 `Read(0, -1)`（默认 ≤ 1 MiB）与原始 `ReadDir`（≤ 4096 项）；Stat、范围读、大文件与 NotFound 直达后端。
  - **强制 Bypass**：所有 `.lock`/`.lck`/`.path.ovlock`、AGFS 资源/节点更新锁子树、trace-store `candidates`/`candidate_claims` 租约状态、带副作用读（`queuefs`）及权限相关读取。
  - **默认不缓存（Bypass）**：创建暂存目录、`.meta.update-*` 发布临时文件、`.outbox/*.processing`、工具结果 `_writing.json` 等短命瞬态文件。
  - **活跃写入流保护**：打开可写 stream/handle（`OpenWrite` / `OpenHandle`）期间整个挂载进入 bypass 并切换 epoch，待最后一个可写句柄安全关闭后再切新 epoch 恢复缓存。
- **失效与 Fail-Open 恢复**：进程内权威 generation 表跟踪路径与子树版本，变更操作（含 Rename、RemoveAll 与失败的保守变更）在锁内同步失效或切 epoch；Redis/外部 Provider 不可用时自动降级直读后端，每秒执行有界探活并在恢复后切换新 epoch，不依赖 `FLUSHDB` 也不牺牲写后一致性。观测端点为 `GET /api/v1/cachefs/stats`（暴露 Hits/Misses/Bypasses/Failures/Fills/Coalesced/Epochs）。

### 4.5 离线迁移与维护协调

- **统一迁移包契约（v1）**：单个 gzip/USTAR 归档（UID/GID 0、单成员 < 8 GiB，拒绝 PAX/GNU 长名/稀疏文件与非零尾随字节），包含：
  - `manifest.json`（格式版本、非敏感来源环境描述、文件清单与 SHA-256 校验值）；
  - `entities/*.jsonl`（规范化节点、关系与历史归档，排除锁/队列/临时运行态）；
  - `blobs/sha256/*`（按内容摘要去重的声明式本地附件）。
- **四向转换与索引重建**：支持 `AGFS↔AGFS`、`AGFS↔SQL`、`SQL↔SQL` 全量实例迁移。导入阶段先预检目标为空与模型维度约束（`check_migration_target()`、`validate_records()`），恢复逻辑记录与附件路径后使用目标模型全量重建向量、词法与关系索引，最后回读对账。
- **维护协调基础（`service/migration/`）**：通过工作区 SQLite 持久化维护任务与参与者状态，业务进程向 `Participant` 注册暂停/刷新/恢复回调，并经 `Participant.admission` 区分读许可（`scope()`）、运行态写入（`RUNTIME_WRITE`）与持久化内容写入屏障（`content_scope()`）。导出仅排空内容写入而保留业务读；目标导入则通过 `wait_drained()` 排空全部读写并支持 `mark_write_uncertain()` 保留结果不明的写许可，待全部参与者刷新确认后才重新放行。
- **目标备份、校验与恢复**：在 `execution_lock()` 保护下为目标固定备份集，涵盖显式选定的 SQL 表、AGFS 目录、本地附件与向量索引：
  - **SQL COPY 格式 v3**：仅保存目标表自身物理行（含历史空列），固定日期格式、时区与浮点精度，并绑定数据库集群身份与序列状态；
  - **Chroma 格式 v2**：采集时核验原始文档、物理 URI 与元数据可回放性，预检拒绝缺少格式标记的旧备份；
  - **Linux `localfs` 恢复**：校验恢复根目录的父级真实路径与文件身份，拒绝 setuid/setgid/sticky 特殊权限位，先写数据再自底向上恢复并校验目录权限；AGFS HTTP 恢复单文件上限 8 MiB，Native AGFS 支持分块写入。恢复中断时由接管进程核对维护轮次唯一标识后从已发布的备份清单安全续跑。

---

## 5. 记忆检索与上下文组装（`compose`）

### 5.1 检索与组装流水线

```mermaid
flowchart LR
    Q["用户查询 / Prompt + RequestContext"] --> QP["QueryPlanner<br/>意图识别 · 类别推断 · 目录过滤"]
    QP --> SR["SeedRetriever<br/>Vector + 可选 BM25 (加权 RRF)<br/>或 vector_free (FTS5 / 字面)"]
    SR -->|"L0/L1 目录路标"| HS["HierarchicalSearcher<br/>树展开至 L2 · 分数传播<br/>α·child + (1-α)·parent"]
    SR -->|"L2 直接命中"| RK
    HS --> RK["排序与时态过滤<br/>热度衰减 · 有效事实 valid_at ·<br/>current_fact_ranking"]
    RK --> OPT["可选增强通道<br/>Scene 场景补充 · SemanticContextGraph (1/2-hop) ·<br/>JEV Decision 重排"]
    OPT --> HYD["ContextReader 权威 ACL 水合<br/>+ AccessTracker 访问记账"]
    HYD --> BUD["4-Tier TokenBudget 分配与组装<br/>稳定槽位在前（KV-Cache 友好）"]
```

### 5.2 分层检索与排序机制

1. **查询规划（`QueryPlanner`）**：根据查询语义识别意图（Memory / Skill / Resource），推导候选类别与目录过滤条件，并强制注入调用方的 `account_id` 与授权 `owner_space` 列表。
2. **混合与无向量召回（`SeedRetriever`）**：`default` 模式下支持纯向量检索，或在 `retrieval.hybrid_enabled: true` 时并行查询向量库与倒排索引（`opengauss_native` BM25 / `sqlite_fts`）并按加权 RRF（`rrf_k=60`）融合；`vector_free` 模式直接走 AGFS + SQLite FTS5 或字面扫描。
3. **L0/L1 → L2 分层展开（`HierarchicalSearcher`）**：利用聚焦的 L0 摘要与 L1 概述作为目录路标递归展开子节点，通过分数传播公式将强匹配父主题的信号传递给其下 L2 正文，解决长文档向量信号被稀释的召回盲区。配置 `retrieval.expand_hierarchy: false` 可关闭展开直查 L2。
4. **热度与有效事实过滤**：结合 `hotness_score`（默认半衰期 7 天、`hotness_alpha=0.2`）、Dreaming `recall_eligible()` 时效判定及 `current_fact_ranking` 排序，优先返回当前有效、高信噪比证据。
5. **可选增强与重排**：按部署配置依次叠加场景记忆补充、语义关系图一/二跳邻居（零检索期 LLM）及 JEV 决策重排（`retrieval.decision_rerank_enabled: true`，仅重排已水合普通记忆候选，不改变准入与预算）。

### 5.3 四级优先级 Token 预算与 KV-Cache 友好排布

`TokenBudget.allocate()` 按三阶段（保障非降级下限 → 按优先级分配至上限 → 剩余预算扩展弹性层）将总窗口（默认 128,000 tokens）分配到 `ComposedContext` 的语义槽位，且按**稳定度从高到低**排布以最大化 LLM Prompt Prefix Cache 命中率：

| 优先级 | 预算层（`BudgetTier`） | 默认下限 / 上限 | 降级 / 扩展 | 对应 `ComposedContext` 槽位 |
| --- | --- | --- | --- | --- |
| `0`（最高） | `identity` | `500` / `5,000` | 不可降级 / 不扩展 | `identity_context`（Layer 1a：Profile 与稳定偏好） |
| `1` | `session_state` | `1,000` / `10,000` | 不可降级 / 不扩展 | `session_context`（Layer 2：活跃任务、约束与未决项） |
| `5` | `archive` | `500` / `40,000` | 可降级（L2→L1→L0） | `episodic_context`（Layer 1b：会话历史归档链） |
| `8`（弹性） | `working_set` | `0` / `20,000` | 可降级 / **可扩展** | `retrieved_evidence`（Layer 3：本轮动态检索证据） |

---

## 6. 上下文管理与工具输出治理

1. **Layer 2 滚动会话压缩与状态桥接（`session/`）**：
   - `RollingCompressor` 在长对话演进中持续滚动摘要历史消息，并将持久化 `SessionState` 通过 `SessionStateBridge` 按轮次间隔同步到活动窗口状态；模型不可用时可选开启规则降级（`rolling_compress_fallback_enabled`）。
   - `ArchiveMerger` 在会话归档数量达到 `archive_merge_threshold` 时自动归并历史归档至 `archive_max_count`，可选记录压缩质量指标。
2. **两阶段压缩协议（`prepare_compaction` → `compact`）**：
   - 阶段一 `POST /api/v1/prepare_compaction` 在压缩前完成增量记忆抽取，返回带 TTL（默认 300s）的一次性 `prepareToken`；
   - 阶段二 `POST /api/v1/compact` 凭该 token 执行会话提交归档并返回压缩上下文，避免重复抽取并保障原子状态交接。
3. **大工具结果外化 v2 与 Artifact Store（`features/tool_result_externalization/`）**：
   - 当单条工具输出超过 `single_result_chars`（默认 20,000 字符）时，原始字节被持久化至按会话隔离的 Artifact Store（支持 SQL / AGFS / Local 存储），上下文内替换为紧凑 Stub（含确定性摘要、关键事实、受保护关键记录与覆盖说明，受单条 2,000 字符与单轮 12,000 字符总预算约束）。
   - 在支持后置工具/前置模型钩子的宿主中，`first_view_enabled: true` 允许在模型首次看到超大输出前即完成外化。模型后续可通过分块搜索（16 KiB 块 + 1 KiB 重叠）与分页读取（默认 32 KiB）按需回查原始 Artifact。
4. **KV-Cache 延迟外化优化（`features/tool_result_optimization/cache_delay.py`）**：
   - 启用 `tool_result_optimization.cache_delay.enabled: true` 后，对介于 `delayed_result_chars`（2,000）与 `single_result_chars` 之间的结果暂缓替换直至空闲 TTL（默认 300s）过期，避免破坏热会话的 Prompt KV-Cache 前缀。
5. **自适应 `Read` / `Bash` 工具输出过滤（`service/tool_output_filtering.py`）**：
   - 针对超出字符/行数阈值的代码阅读与命令行输出，自动识别测试报告（`test`）、代码差异（`diff`）、错误堆栈（`error`）与通用日志（`generic`），按分类行数上限保留高信号片段，且对源码读取结果避免按日志规则误裁。

---

## 7. 技能学习与工具经验记忆

1. **规范 Trace 采集与脱敏**：原生 Agent 钩子在设置 `OGMEM_TRACE_CAPTURE_CONTENT=1` 后记录每轮用户意图、助手回复、工具调用与权限/失败事件（受 `storage.trace_max_turn_events` 约束），写入前经 `skills/trace_redaction_rules.json` 与 `sanitizer.py` 剥离敏感信息。
2. **自动技能沉淀（`skills/sedimentation.py`）**：
   - `SkillSedimentationWorker` 定期扫描已完成的高分轮次（默认 `turn_score_threshold: 0.85`、`publish_score_threshold: 0.90`），积累跨会话证据后生成标准化 `SKILL.md` 及附属工件，按语义相似度阈值（`0.92` 更新既有技能 / `0.80` 挂起待审）维护技能库。
   - SQL 模式支持多实例租约协作；AGFS 模式当前限定单 worker 进程（`service.workers: 1`）。已发布技能可通过 `ogmem skill sync` 同步到本地 Agent Skills 目录（如 `~/.agents/skills`）。
3. **Worked Examples IR（`worked_examples_enabled`）**：开启后从首个高质量成功 Trace 提炼结构化示例中间表示（Example IR）并嵌入生成的 `SKILL.md`，为后续任务提供具体可复用的操作范例。
4. **Agent 工具与经验记忆（`agent_memory.enabled`）**：从已定稿 Trace 中抽取 `agent_tool`（工具参数约束、常见陷阱）与 `agent_experience`（排障路径、任务策略），沉淀到 `agent:{agent_id}` 命名空间，在后续同类任务检索时自动注入。

---

## 8. 记忆关系网络

oGMemory 内置两套职责清晰的图结构，彼此独立且不互相干扰：

### 8.1 SQL 语义上下文图（`SemanticContextGraph`）

通过 `graph.backend: sql`（需 `storage.backend: sql`）显式启用，**零外部图数据库依赖、零检索期 LLM 调用**：
- **写入期**：抽取器在每条新记忆上附加单行 `update_activation` 连接描述符，以独立的 **L3 索引记录**写入共享向量库（不污染 L0/L1/L2 检索与 BM25）。写入成功后，`RelationCandidateService` 检索历史描述符（每新记忆最多 5 个、整批最多 20 个，相似度 ≥ 0.40），通过一次额外 LLM 调用生成经端点与来源校验的有向边，与投影任务、`PROJECT_GRAPH` Outbox 唤醒在同一 SQL 事务提交。后台 Worker 将**关系类型 + 目标记忆**编码为版本化边向量（`relation-target-v2` / `relation-target-factorized-full-v1`）；源或目标节点发生修订、移动或删除时，数据库触发器自动使旧投影失效并清理租约。
- **检索期**：
  - **原生一跳扩展**：取前 5 个经权威水合且状态有效的普通记忆锚点，每锚点沿最多 3 条出边比对查询向量与存储边向量（余弦 ≥ 0.35，得分 = 余弦 × 权重），结果追加在常规 Top-K 之后而不挤占原生排名。
  - **Compose 请求级二跳补充**：从前 15 个预图候选中选取最多 5 个连通锚点，双向遍历至多 2 跳（最多展开 30 节点、每邻接最多检查 128 目标，二跳衰减系数 `0.8`），交错选取语义 Top-3 与正向 IDF BM25 Top-3，严格校验路径各节点修订号与可见性，仅利用剩余预算整条追加（上限 15 条）。

### 8.2 异构多模态记忆图（`MemoryGraph`）

定义于 `core/graph_models.py`、`providers/graph_store/` 与 `service/graph_service.py`（支持 `MemoryGraphStore` 与 `SQLGraphStore`），面向多模态证据溯源：
- **三层节点**：`RawNode`（`PROMPT`/`IMAGE`/`VIDEO`/`DOCUMENT`/`WEBPAGE`/`AUDIO`）→ `ExtractedNode`（算子结构化产出与状态机）→ `MemoryNode`（聚合记忆与演进链）。
- **四类有向边**：`EXTRACTED_FROM`、`SUPPORTS`、`EVOLVES`、`REFERENCES`，所有节点 ID 采用确定性 `sha1(typed_seed)[:32]` 保证重跑幂等。
- **可信度与溯源**：新建边时在 SQL 事务内调用 `calculate_pagerank_incremental()` 增量更新受影响节点及一跳邻居的 PageRank；记忆置信度由支撑节点数与 PageRank 派生（`min(1.0, len(supporting_node_ids) * 0.1 + pagerank * 0.5)`）；`get_supporting_chain()` 通过深度上限 5 的递归 CTE 输出完整 `Memory → Extracted → Raw` 证据链。

---

## 9. 场景记忆运行时（Scene Runtime）

场景记忆（`scene/`）用于将同一活动或项目分散在多轮对话、多条记忆中的事实聚合为高阶结构化场景：
1. **Outbox 租约驱动聚类**：当普通记忆完成向量投影后，Outbox 投递幂等场景通知；后台 Worker 按 `(account_id, owner_space)` 聚合有界证据窗口（`analysis_trigger_tokens`、`max_pending_nodes`），领取数据库租约并续租，依次执行预检（可补查同范围节点与原话）、聚类决策与质量审核。若证据尚不充分则进入 `WAIT` 等待新证据；遇上游 HTTP 429 立即记账并停止当前 Worker 避免雪崩。
2. **乐观 `revision` CAS 与热更新**：`SceneSnapshot` 按 owner 维护全局递增 `revision`，无论是后台聚类发布还是通过 `/api/v1/scenes*` 手动创建/编辑/归档场景，均校验任务租约、场景 `revision` 与成员记忆版本（冲突返回 HTTP 409）。每个 owner 的运行时参数（含是否开启原生 BM25 表 `scene_lexical_v1`）支持通过管理接口热更新并保留配置历史。
3. **检索增强与可视化**：查询时综合场景语义、可选词法及直接命中成员入口，补充同场景关联节点同时保护直接检索证据配额；前台在 `/memory-viewer/#scenes` 提供分页浏览与成员跳转。

---

## 10. 代码理解与精确编辑

1. **受控工作区与增量同步（`service/code_resource_lifecycle.py`、`code_workspace_sync.py`）**：
   - 服务器本地工作区注册严格遵守 **Fail-Closed 白名单**（`features.code_workspace_allowed_roots` 默认空，禁止配置 `/`），并受单工作区最大文件数约束。
   - 代码同步独立于单次读写开关（`code_sync_enabled`），支持 `hybrid`（文件监听 + 定期对账）、`manual` 与 `external_event` 触发，提供 `accepted` / `filesystem_complete` / `index_visible` 三级等待语义。
2. **四路融合检索与双运行模式（`retrieval/code_retrieval.py`、`code_candidate_local.py`）**：
   - 并行融合 **语义（semantic）**、**BM25**、**符号（symbolic）** 与 **依赖图（graph）** 四路候选（默认 `weighted_rrf`，权重 `0.33 / 0.17 / 0.17 / 0.33`）。
   - 支持两种进程静态模式：`full`（基于已导入的持久化代码索引，低延迟）与 `candidate_local`（面向单一注册工作区，在请求内完成文件发现、源码分块与有界按需向量化，无需预先全量建索引）。
3. **召回精度与片段展示优化**：
   - 大类按成员拆分并复用类图信息避免重复扫描；模块签名按顶层 AST 顺序提取。
   - 统一 `full` 与 `candidate_local` 的完整源码过滤（同文件字面 AND + 块内完整词命中），并在候选发现阶段提前应用文件/目录/通配符范围以防预算耗尽；自动去重 Git 冲突索引中的重复路径。
   - 优先保留符号定义与点名模块，显式检索测试目录时提升同名测试模块中目标标识符的排名（排除整行注释与配置赋值误加分），支持驼峰拆分保护。
   - 片段渲染保留缩进、符号边界、装饰器与缺失行范围标记，并向 MCP 提供 `search-edit` 工具集（紧凑工作区相对路径头部、同会话未变更命中去重与 `edits` 批量精确编辑）。
4. **精确代码编辑（`service/code_file_edit.py`）**：
   - 通过 `mcp.enable_code_edit_tools: true` 显式启用 `ogm_edit_file`，基于已授权工作区与精确锚点定位执行修改，隔离编辑定位符与行号/符号说明，并返回可重试的结构化错误反馈。

---

## 11. 知识库与文档资源

1. **独立运行时与数据模型（`server/document_resource_runtime.py`、`knowledge_base_repository.py`）**：
   - `DocumentResourceRuntime` 复用 `AuthService` 与租户控制面，独立于 `MemoryService` 运行。
   - `KnowledgeBase` 支持用户**个人库（`private`）**与租户**共享库（`shared`）**；`knowledge_base_members` 记录共享库成员的 `read` / `write` 显式授权（同时绑定用户注册时间 `user_generation`，删号重建须重新授权）。文档继承所属库的读/写/管理权限，稳定 URI 为 `ctx://{account_id}/resources/doc-{resource_id.hex}`。
2. **统一后端协议与 RAGFlow 适配**：
   - `DocumentBackend` 抽象 `ingest`、`status`、`download`、`delete`、`search` 操作，由 `knowledge_base.mode` 为整个部署选定唯一后端。
   - 当前已交付 **`external` 模式（`RagFlowDocumentBackend`）**：为每个知识库绑定私有 RAGFlow 数据集，保留凭据在服务端，按库内活动文档引用调用检索并将命中片段投影为带 `DocumentResource.uri` 的 `ResourceChunk`。
3. **CAS 文档替换与可靠清理**：
   - `document_resource_bindings` 表记录当前活动 `document_id`、至多一个待清理旧 `retired_document_id` 及逻辑删除标记 `deleted`。
   - 替换文档（`PUT /api/v1/resources/documents/{id}`）保持 URI 不变，先上传并触发新文档解析，再通过 SQL CAS 原子切换活动引用并登记旧文档 ID，随后异步清理远端旧文档（失败时保留 `retired_document_id` 供下次操作补偿）。
4. **运行边界**：
   - **`local` 模式当前返回 HTTP 503**：生产文档管理请配置 `knowledge_base.mode: external`（RAGFlow）。
   - **跨源统一检索（Context Search，`POST /api/v1/context/search`）** 与 **记忆审阅沉淀至知识库** 属于后续演进规划，当前记忆检索（`/api/v1/memories/query`）与知识文档检索（`/api/v1/resources/documents/search`）各自独立提供服务。

---

## 12. 多模态记忆与 M3 长视频流水线

### 12.1 算子服务架构与 13 个内置算子

多模态抽取严格分层为**纯算子抽象**（`extraction/operators/`，零 I/O 与环境变量访问）→ **编排门面**（`OperatorService` 连接图谱写入与 `TaskStore` 异步任务，暴露 `/api/v1/operators/*`）→ **可插拔基础设施**（`CVBackend`: `MockBackend`/`OpenCVBackend`/`HTTPBackend` 对接独立 FastAPI `scripts/cv_service.py`；多模态 LLM `complete_multimodal`）。

- **`MaterializationPolicy`**：声明算子多产出项如何展开落图——`child_node_kind="raw"`（如视频抽帧生成 `IMAGE` `RawNode` + `REFERENCES` 边）或 `child_node_kind="extracted"`（如人脸检测生成 `ExtractedNode` + `EXTRACTED_FROM` 边）。
- **13 个内置算子**（`extraction/operators/builtin/` + `PromptExtractor`）：
  1. 文本/文档：`prompt_extractor`（`PROMPT`）、`document_structure`（`DOCUMENT`）
  2. 图像视觉：`image_caption`、`object_detection`、`face_detection`、`pose_detection`、`ocr`（`IMAGE`）
  3. 视频音轨：`video_frame_extractor`（OpenCV 抽帧）、`audio_extractor`（ffmpeg 抽音）（`VIDEO`）
  4. 语音声纹：`voice_segmentation`（VAD）、`voice_asr`（faster-whisper / OpenAI HTTP）、`speaker_diarization`（pyannote 3.1）、`speaker_embedding`（ECAPA-TDNN）（`AUDIO`）
  - 另提供按需注入多模态 LLM 的 **`episodic_memory_generator`** 算子。
- **DAG 编排与安全 `when` 表达式（`OperatorPipeline`）**：支持顺序、并行（`ThreadPoolExecutor`）与条件分支；`when` 条件由独立词法分析器与递归下降解析器求值，仅允许引用 `results.<alias>.{ok|confidence|skipped}` 与基本比较/布尔运算，杜绝代码注入。

### 12.2 M3 长视频情景记忆与有界上下文 QA

M3 流水线（`m3/` + `config/m3/pipelines/*.yaml`）以声明式阶段拓扑驱动长视频处理（`preprocess → load_clips → extract_frames / extract_audio → detect_faces / voice_asr / speaker_* → episodic_memory → index_episodic → semantic_consolidation → qa`），各阶段通过 JSONL 清单交接并通过 `input_provenance.json`（源文件 SHA-256 与切分参数）保障安全续跑：
- **情景记忆生成与鲁棒性**：逐 30 秒片段联合抽样帧、音频（自动检测并跳过仅含 WAV 头的空音轨）与 ASR 文本生成情景描述、人物、事件与实体，内置对 HTTP 408/429/5xx/529 的有界指数退避与按失败清单定向重试（`--retry-failed`）。
- **幂等语义整合（Semantic Consolidation）**：跨片段聚合并原位更新视频级 `MemoryNode` 与 `EVOLVES` / `SUPPORTS` 关系，支持自定义账户隔离的确定性节点 ID，避免重跑产生重复边。
- **专用向量索引与 `ClipScope` SQL 下推**：`m3.index_episodic` 将片段情景文本写入独立表 `m3_episodic_vectors`（继承顶层 `vector_db.connection_string`），借助 HNSW 索引与 `(account_id, video_id, extractor_type, before_clip)` 部分索引将时间边界过滤（`before_clip <= N`）直接下推至 SQL，彻底取代 JSONB 全表扫描。
- **三层有界上下文 ReAct QA（`m3.qa_context`）**：开启后实施（1）服务端 `max_top_k`、`max_candidates`、`max_result_nodes`、`max_neighbor_clips` 与 `max_search_calls` 硬上限；（2）按内容版本哈希去重、保留连贯叙述与重复检索引用化；（3）基于 UTF-8 字节或本地 pinned tokenizer（`.[m3-budget]`）的全请求输入计数校验，防止多轮检索撑爆模型上下文窗口。

---

## 13. 记忆共享、团队空间与 Web 工作台

### 13.1 Agent 共享与团队空间（Team Shared Spaces）

- **轻量 Agent 共享**：通过 `sharing.agent_shared_mode: user` 与 `agent_shared_list` 允许指定用户的多个 Agent 共享记忆读取视图。
- **团队空间架构（`service/space_lifecycle.py`、`server/space_*`、`fs/agfs_adapter/space_bridge.py`）**：
  - **SQL 控制面 + 双正文后端**：openGauss/PG 保存团队目录、成员角色（所有者/管理员/成员）、来源贡献范围（身份 + 记忆类别）、自由文本整理规则、后台合成任务队列、分页游标与单条团队记忆 ACL；记忆正文支持保存在 SQL 或 AGFS 中。
  - **事务外规则合成与确定性隐私脱敏**：已授权来源的新增记忆经 Outbox/事件触发后台合成作业，LLM 规则合成**在数据库事务外执行**以避免长事务持锁。生成内容经 `server/space_privacy.py` 执行确定性隐私遮蔽——内置正则替换邮箱（`[邮箱]`）、手机号（`[手机号]`）、身份证号（`[身份证号]`）并叠加团队自定义 `redact_terms`（`[已遮蔽]`）——再写入版本化正文与索引。
  - **细粒度读取 ACL 与 8 路并发授权读**：每条团队记忆支持“继承团队成员权限”或“仅指定成员可读”。在 AGFS 正文模式下，`space_bridge.py` 使用 `ThreadPoolExecutor(max_workers=8)` 对通过 ACL 校验的命中结果执行 **8 路并发正文读取**，兼顾权限隔离与低延迟检索。检索支持关键词、语义及混合模式，多副本部署共享 `OGMEM_SPACE_CURSOR_SECRET` 签名游标。

### 13.2 Memory Viewer 与端口边界

Memory Viewer 是零外部构建依赖的内置静态 SPA（`server/memory_viewer_static/`），由 Flask 蓝图直接提供于 `/memory-viewer/`，涵盖记忆树浏览（L0/L1/L2）、语义检索、租户与用户管理、资源/知识库管理、团队空间、场景记忆、后台任务、模型用量及 memoryBot 工作台。各服务入口端口边界如下：

| 入口进程 | 默认端口 | 承载路由与安全定位 |
| --- | --- | --- |
| `server/app.py`（主业务 HTTP 服务） | `8090`（`service.http_port`） | `/api/v1/*` 业务接口、`/memory-viewer/` 静态 SPA、`/api/v1/bot/*` |
| `server/management_app.py`（管理网关） | `8091` | 通过 `DispatcherMiddleware` 同源挂载主应用与 `/management/*`（团队空间管理），建议仅暴露于管理网络或反代 |
| `ogmem mcp --transport streamable-http` | `8091`（`mcp.port`） | 独立 MCP Streamable HTTP / SSE 端点（`/mcp`）；与管理网关同机部署时请错开端口 |
| `ogmem migration`（离线迁移台） | `8091` | 维护窗口专用的离线导入导出 GUI/API，不启动业务 Worker，须在业务停写期间独占运行 |

### 13.3 memoryBot 架构与多实例执行

memoryBot（`memorybot/`）将 oGMemory 的长期记忆、资源、技能模板与多租户鉴权组织为可持久化、可多实例水平扩展的工作助手，提供 Web（`/memory-viewer/#bot`）、HTTP（`/api/v1/bot/*`）与 CLI（`ogmem bot`）三个统一入口。

![memoryBot 用户工作流程](../assets/memorybot/user-flow.svg)

#### 双存储兼容与组件协作

memoryBot **同时支持 `storage.backend: sql` 与 `storage.backend: agfs` + 向量数据库（openGauss / Chroma / Milvus）** 两种核心记忆部署：
- **Bot 业务状态始终持久化于 SQL**（复用 `storage.connection_string`）：`bot_session`、`bot_task`、`bot_step`、`bot_event`、`bot_file`、`bot_schedule`、`bot_delivery`、`bot_forget`、`bot_request` 9 张表统一承载幂等受理、会话顺序锁、任务租约、步骤检查点、SSE 增量事件与定时计划。
- **核心记忆读写自适应网关**：`MemoryGateway`（SQL 记忆模式）与 `AGFSMemoryGateway`（AGFS 记忆模式，支持基于 `archive_receipts` 的遗忘/更正回执校验与异步 Outbox 投影跟踪）对上层暴露一致的检索、取材、更正、遗忘与来源引用契约。
- **共享文件存储**：所有上传资料原件、抓取网页副本与生成成果（Markdown/CSV/多资料手册）均通过 `bot.files` 指定的 AGFS HTTP 网关（底层挂载 `s3fs` 或共享卷 `localfs`）统一读写，单文件上限 50 MiB，支持 `ogmem bot backup export/verify/release` 清单级备份校验。

![memoryBot 软件组件与调用关系](../assets/memorybot/software-architecture.svg)

#### 意图路由、Agent 执行循环与检查点恢复

- **三层意图与工具治理**：显式模板路由（支持内置 CSV 确定性统计、多资料分段手册及管理员通过已发布 Agent Skill `memorybot_template` 定义的业务模板）+ 动作词候选门控（按需向模型开放 `create_schedule`、`update_schedule`、`memory_action`）+ 服务端权限与修订号复核。只读工具固定提供 `search_memory`、`read_memory` 与 `list_schedules`。
- **可恢复的 Agent 循环**：单次 `chat` 任务支持多轮模型调用与单轮多工具并发/顺序执行（默认上限 8 次模型调用、12 次工具调用、120s 对话超时 / 900s 文件超时）。每一步的冻结输入、输出与外部回执按 `step_no` 写入 `bot_step`，正文流式增量通过 `bot_event` 按递增 `event_seq` 推送 SSE（支持 `Last-Event-ID` 断点续订与 `410 EVENT_CURSOR_EXPIRED` 快照兜底，进入工具回合前通过 `answer.reset` 切换草稿）。

![memoryBot Agent 执行循环](../assets/memorybot/agent-loop.svg)

#### 多实例高可用与故障接续

接入服务（HTTP API）与执行服务（`ogmem bot worker`）职责分离、各自水平扩展：
- **会话顺序与数据库租约**：同一会话的 `chat` 任务在领取时锁定 `bot_session` 并严格按 `seq` 串行执行，跨会话全集群并发（受 `worker_concurrency` / `cluster_concurrency` / `tenant_concurrency` 控制）。Worker 默认持有 30s 租约、每 10s 续期；节点宕机后，其他执行实例在租约到期后递增 `attempt` 接管任务，直接复用已提交的 `bot_step` 结果与稳定 `operation_id` 续跑。
- **幂等与待确认状态机**：外部记忆写入结果不明时步骤进入 `waiting_confirmation`，允许服务端或用户触发 `recheck` 查验原操作回执而不产生重复写入；定时计划通过 `(account_id, schedule_id, scheduled_at)` 唯一约束确保多实例下每个触发点仅生成一次执行任务。

![memoryBot 多实例部署](../assets/memorybot/deployment.svg)
