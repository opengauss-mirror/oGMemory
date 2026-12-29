# oGMemory：面向 AI Agent 的上下文生命周期引擎

贯穿 Agent 循环的每一个阶段，管理什么**进入**上下文窗口、什么**被保留**、什么**被淘汰**、以及什么能够被**重新召回**。
用户记忆、Agent 记忆、团队记忆、场景记忆和多模态记忆。三级分层检索。一个虚拟文件系统。
降低 Token 消耗。保持信号密度。跨越会话边界。

[English](README.md) | 中文

[文档总览](docs/README_zh.md) · [快速开始](#快速开始) · [客户端接入](docs/integrations/README_zh.md)

---

## 问题：Token 预算是瓶颈

每个 AI Agent 都受到**上下文窗口和 Token 预算**的限制。上下文窗口既是最昂贵的，也是最稀缺的资源。

| 症状 | 根因 | 缺失的生命周期阶段 |
| ---- | ---- | ------------------- |
| Agent 会遗忘对话早期的内容 | 窗口占满后旧内容被淘汰，没有持久化 | ④ **afterTurn** — 缺少抽取 + 持久化 |
| 跨会话重复犯同样的错误 | 没有跨会话传递经验的机制 | ⑥ **session_end** 归档 + ② **compose** 加载历史上下文 |
| 简单查询也消耗大量 Token | 扁平检索加载整篇文档，摘要就够了 | ② **compose** — 缺少分层检索 |
| 多 Agent 协作失效 | Agent 之间看不到彼此的工作上下文 | ④ **afterTurn** 跨会话共享 + 多租户隔离 |
| 长会话中上下文不断膨胀 | 没有系统化压缩 | ⑤ **compact** — 缺少增量抽取 + 摘要链 |

这不是模型的问题。这是**基础设施问题**。oGMemory 提供的正是缺失的那层基础设施。

---

## 设计哲学

### 核心洞察：上下文有生命周期

基础向量 RAG 通常把检索当作单一操作 — 向量化查询、搜索向量库、返回结果。这忽略了一个基本事实：**Agent 系统中的上下文有完整的生命周期**，就像数据库中的数据一样。

```
  诞生           结构化            存储              索引             召回            压缩             归档
  (从对话中      (按类型分类,      (原子写入,        (向量化 +        (向量搜索,      (摘要化,         (会话结束,
   抽取)          按策略路由)      有顺序保证)       写入 L0/L1/L2    分层展开,       去重,            归档,
                                                  IndexRecords)    按预算加载)     压缩)            状态快照)
```

每个阶段有不同的约束。抽取必须增量。存储必须原子。索引必须异步。检索必须感知预算。压缩必须保留信号。只处理其中一两个阶段的系统把其余阶段留给了偶然。oGMemory 覆盖完整生命周期。

### 六个拦截点

Agent 循环不是黑盒。它有明确的执行阶段。关键设计选择：**在循环边界拦截，而不是在模型推理内部拦截。**

```
  ┌──────────────────────────────────────────────────────────────┐
  │                                                              │
  │   ① 消息到达 ──▶ ② 推理准备 ◀──▶ ③ 工具调用（按需）          │
  │        ▲              │                                      │
  │        │              │ 完成回答                             │
  │        │              ▼                                      │
  │        │ 下一轮  ④ 轮次结束 ─── 会话结束 ──▶ ⑥ 会话关闭      │
  │        └──────────────┘                                      │
  │                                                              │
  │   ⑤ 压缩管理在上下文接近上限时按需触发。                     │
  │                                                              │
  └──────────────────────────────────────────────────────────────┘
```

各客户端支持的生命周期阶段及具体能力见[客户端接入指南](docs/integrations/agents/README_zh.md)。

| 阶段 | 时机 | 做什么 |
| ---- | ---- | ------ |
| ① 消息到达 | Agent 推理前 | 意图识别 / 候选上下文预取 |
| ② 推理准备 | 组装上下文窗口 | 冷启动注入 / 主题跟踪 / 预算规划 / 分层加载 / 去重 |
| ③ 工具调用 | 工具执行前后 | 工具经验召回 / 执行轨迹采集 / 结果过滤与外置 |
| ④ 轮次结束 | Agent 完成一轮后 | 消息缓冲 / 增量抽取 / 关系构建 / 冲突解决 / 异步索引 |
| ⑤ 压缩管理 | 上下文窗口接近满时 | 增量抽取 / 摘要链 / 归档合并 / 压缩质量评估 |
| ⑥ 会话关闭 | 会话结束 | 剩余记忆抽取 / 会话归档 / 状态快照 / 资源释放 |

### 上下文类型不平等

以十类常见上下文为例，它们有根本不同的生命周期行为。这不是随意分类 — 由信息本身的语义决定。如果所有内容都只追加，就难以维护当前状态。如果全部覆盖写入，又会丢失历史记录。

#### 用户记忆

| 类型 | 为什么是这个生命周期？ | 写入策略 | URI 模式 |
| ---- | --------------------- | -------- | -------- |
| **Profile** | 用户状态会变化，例如从北京搬到东京 | 合并档案，更新已明确变化的事实，保留有日期的历史记录 | `.../memories/profile` |
| **Preference** | 同一用户对不同主题有不同偏好 | 按主体和主题归并 | `.../memories/preferences/{slug}` |
| **Entity** | 实体累积事实，但“项目 Alpha”仍然是“项目 Alpha” | 按实体身份归并 | `.../memories/entities/{slug}` |
| **Event** | 不同事件需要分别记录，同一事件的日期可能需要更正 | 默认追加，确认是同一事件后可根据证据更正 | `.../memories/events/{event_id}` |
| **Pattern** | 模式从反复观察中涌现并随时间演化 | 在同一范围内按主题归并 | `.../memories/patterns/{slug}` |
| **Fact** | 每条原子事实都需要追溯到原始证据 | 确定性抽取时校验来源，按事实 ID 去重 | `.../memories/facts/det_{fact_id}` |

#### Agent 记忆

| 类型 | 为什么是这个生命周期？ | 写入策略 | URI 模式 |
| ---- | --------------------- | -------- | -------- |
| **Case** | 解决问题的过程需要留档，后续可能发现新的证据 | 默认追加，确认是同一案例后可根据证据更正 | `.../memories/cases/{case_id}` |
| **Tool** | 同一工具的使用约束和失败原因会随实践积累 | 按工具归并使用知识，按版本更新轨迹证据 | `.../memories/tools/{routing_key}`（工具记忆）<br>`.../memories/tool_units/{routing_key}`（轨迹证据） |
| **Experience** | 不同任务的执行轨迹可以印证或修正同一条经验 | 按主题归并，按版本补充证据、修正或撤回经验条目 | `.../memories/experiences/{routing_key}` |
| **Skill** | 可复用的操作步骤会随实践更新 | 首次创建，后续合并更新 | `.../skills/{routing_key}` |

---

## 关键架构决策

### 为什么用 YAML 驱动 Schema？

**问题**：在 Python 中硬编码抽取 Schema，每新增一个上下文类型都要改代码。每次改动都要动抽取管线、策略路由、URI 解析三处。

**方案**：YAML Schema 声明式定义上下文类型。SchemaRegistry 在启动时加载所有 YAML 文件，PolicyRouter 和 URIResolver 根据注册信息自动适配。

**不用这个方案会怎样**：每次新增类型（比如"Decision"或"Handoff"）都是一次跨三个模块的代码变更，引入回归风险。如果新类型可以复用已有的抽取逻辑、写入策略和 URI 规则，就可以通过 YAML 配置扩展。

### 为什么用 Outbox 模式做异步索引？

**问题**：向量化 + 写入向量索引需要额外时间。如果在 `afterTurn` 中同步执行索引更新，就会阻塞当前轮次，增加 Agent 响应延迟。

**方案**：写入时登记 OutboxEvent，后台 Worker 消费事件、执行 embed + upsert。遇到可恢复的错误时，Worker 按指数退避策略重试，达到重试上限后移入死信队列。支持批量领取事件的 SQL 后端可通过 `FOR UPDATE SKIP LOCKED` 实现多进程并发消费。

**不用这个方案会怎样**：同步更新索引时，Agent 必须等索引写入完成才能继续。在交互式场景中这是不可接受的。或者干脆不做索引，那就没有后续的语义检索能力。

### 为什么 L0/L1/L2 三级检索？

**问题**：内容越长，向量相似度反而可能越低 — 而非越高。一个 5000 Token 的文档 embedding 必须表示其中**每一个**概念，导致任何单一主题的信号被稀释。查询"Alice 是做什么的？"时，一篇塞满 Go、Kubernetes、PostgreSQL、迁移策略细节的 L2 内容产生的向量是弥散的，"后端工程师"只是几十个信号中的一个。而一句聚焦的 L0 摘要（"Alice 是后端工程师"）产生的向量集中精准，直接匹配查询。

**方案**：上下文节点可以按三种粒度索引。以上面的文档为例，L0 摘要（~100 Token）产生聚焦向量 — 精准的主题路标。L1 概述（~500 Token）信号居中。L2 完整内容（~5000 Token）信息最全但向量弥散。启用分层展开时，检索引擎可以对三个层级做统一的向量搜索，然后把 L0/L1 命中作为**目录入口点**，递归展开树结构：当 L0 摘要匹配时，搜索器展开其子节点，发现扁平搜索会遗漏的 L2 内容。分数传播（`final = α·child + (1-α)·parent`）让强匹配父节点下的边缘 L2 结果获得加成。

```
  ┌─────────────┐    ┌─────────────┐    ┌──────────────┐
  │  L0 摘要     │    │  L1 概述     │    │  L2 完整内容  │
  │  ~100 Token  │    │  ~500 Token  │    │  ~5000 Token  │
  │  聚焦向量    │    │  平衡信号    │    │  信息全面     │
  │  → 路标定位  │    │  → 决策参考  │    │  但向量弥散   │
  └──────┬───────┘    └──────┬───────┘    └──────┬────────┘
         │                   │                    │
         ▼                   ▼                    ▼
    .abstract.md        .overview.md          content.md
```

**召回优势**：仅对 L2 做扁平向量搜索，会遗漏那些因细节稀释导致向量分数低于阈值的相关内容。L0/L1 路标引导搜索器定位到正确的目录，然后树展开发现其下的完整内容 — 包括原始向量分数不高但父主题强匹配的 chunk。

### 为什么用文件系统抽象？

**问题**：上下文操作需要原子性、并发控制、权限隔离、垃圾回收。每一样都是独立的工程挑战。

**方案**：复用文件系统数十年的成熟方案。上下文通过统一的 `ctx://` URI 组织，支持读写、移动、归档和目录遍历。ContextFS 为 SQL 和 AGFS 后端提供统一的访问接口，通过租户和所属空间校验限定读写范围。

**不用这个方案会怎样**：要么为每项能力自研解决方案（原子写入、并发锁、权限检查），要么放弃这些能力。文件系统隐喻让我们站在巨人的肩膀上。

### 为什么用乐观锁做并发写入？

**问题**：Profile 节点会被用户的所有会话同时写入。需要并发控制。

**方案**：乐观锁 — 读取当前版本，仅在版本未变时写入。版本校验无需独立的协调服务。发生冲突时，重新读取后重试或向调用方报告冲突。SQL 后端还会按操作需要使用条件更新和锁。

**不用这个方案会怎样**：引入 etcd 或 ZooKeeper 等协调服务来实现分布式锁，会增加运维复杂度。不加锁则可能出现"后写覆盖"导致数据丢失。

### 记忆抽取模式

未指定 `memory.extraction.mode` 时，服务端默认使用 `fast`。若启用来源记录核对、双遍抽取、节点处理或目录摘要中的任意一项，默认使用 `eager`。

`fast` 模式可在一次模型调用中生成新卡、已读取卡片的更新和会话摘要。抽取工具分批时，每批分别调用模型。服务端校验操作，并在写入前核对旧卡版本。

`memory.extraction.mode` 可设为 `eager`，预取已有记忆后执行原有抽取，或设为 `lazy`，通过有轮次上限的 ReAct 循环读取已有记忆并抽取。显式配置继续生效。确定性抽取引擎优先于这些 LLM 模式。[配置参考](docs/OGMEMORY_ENV.md#记忆与压缩)

```
  Lazy 第 1 轮  read(profile_uri) → "Alice, 后端工程师, 伦敦"
                → 无新信息，跳过

  Lazy 第 2 轮  read(entities/go) → "Go 专家，偏好错误处理模式 X"
                → 新增 "Alice 现在也在用 Rust 做副项目"
                → extract_entity(routing_key="rust", ...)
```

---

## 架构

### 总体架构

```
              原生 Agent 插件 / HTTP REST / MCP / Python API
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │                            MemoryService                            │
  │                 身份与权限 · 会话管理 · 上下文组装                  │
  └─────────────────────────────────────────────────────────────────────┘
                  ┌──────────────────┴──────────────────┐
                  ▼                                     ▼
  ┌───────────────────────────────┐     ┌───────────────────────────────┐
  │           写入链路            │     │           读取链路            │
  │      对话抽取 / 轨迹学习      │     │  查询规划 → 多路召回 → 排序   │
  └───────────────────────────────┘     └───────────────────────────────┘
                  └──────────────────┬──────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │                ContextFS · 内容、摘要、关系与元数据                 │
  │                         主存储 · SQL / AGFS                         │
  └─────────────────────────────────────────────────────────────────────┘

  ┌─────────────────────────────────────────────────────────────────────┐
  │    会话管理 · SessionManager / SessionTopicBuffer / SessionState    │
  │                    滚动压缩 · RollingCompressor                     │
  │           压缩与归档 · SessionCompressor / ArchiveMerger            │
  │                       异步索引 · OutboxWorker                       │
  └─────────────────────────────────────────────────────────────────────┘
```

HTTP REST 由 Flask 提供。Python 应用可以直接调用 `MemoryService`，也可以单独使用 `MemoryWriteAPI` 和 `ReadAPI`。

本地向导默认使用 openGauss 保存记忆和向量索引。主存储可选择 SQL（openGauss、PostgreSQL、MySQL）或 AGFS。向量索引可选 openGauss、PostgreSQL + pgvector、Chroma、Milvus 或内存索引。使用 MySQL 时需另配向量后端。

### 写入路径

`MemoryWriteAPI` 从对话中抽取记忆。启用轨迹学习后，还可以从工具调用中提炼经验。

```
  ┌───────────────────────────────┐     ┌───────────────────────────────┐
  │           对话消息            │     │       执行轨迹（可选）        │
  │      轮次结束 → 缓冲消息      │     │    记录工具调用与执行结果     │
  │      达到阈值或强制抽取       │     │     后台读取已提交的轨迹      │
  │    按配置抽取新记忆和更新     │     │    提炼工具知识和任务经验     │
  └───────────────────────────────┘     └───────────────────────────────┘
                  └──────────────────┬──────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │                     候选记忆 · CandidateMemory                      │
  │   ContextWriter 匹配已有记录，按需调用 PolicyRouter 选择写入策略    │
  └─────────────────────────────────────────────────────────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │    校验版本与写入条件 → 通过 ContextFS 持久化 → 登记 Outbox 事件    │
  └─────────────────────────────────────────────────────────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │              OutboxWorker 按配置更新向量索引、词法索引              │
  └─────────────────────────────────────────────────────────────────────┘
```

对话抽取和轨迹学习使用不同的写入策略。例如，用户档案合并更新，事件默认追加，工具经验可根据新的执行证据修正。启用技能沉淀后，系统还可以从轨迹中提炼可复用的技能。

### 读取路径

`ReadAPI` 负责检索记忆，`MemoryService` 按预算组装上下文。下图以向量检索为例。

```
  ┌─────────────────────────────────────────────────────────────────────┐
  │           用户查询 → QueryPlanner 规划查询，限定可见范围            │
  └─────────────────────────────────────────────────────────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │                     向量召回，可与词法检索融合                      │
  └─────────────────────────────────────────────────────────────────────┘
                  ┌──────────────────┴──────────────────┐
                  ▼                                     ▼
  ┌───────────────────────────────┐     ┌───────────────────────────────┐
  │         启用分层展开          │     │         关闭分层展开          │
  │     从 L0/L1 入口递归展开     │     │         跳过目录展开          │
  │    传播分数，合并 L2 结果     │     │       直接检索 L2 正文        │
  └───────────────────────────────┘     └───────────────────────────────┘
                  └──────────────────┬──────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │                 按配置补充关系图和场景中的相关记忆                  │
  │              合并、排序、去重，按调用者的权限回读记忆               │
  └─────────────────────────────────────────────────────────────────────┘
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │                  可选的决策模型重排与原文片段选择                   │
  │           按预算组装档案、会话状态与相关证据 → 返回 Agent           │
  └─────────────────────────────────────────────────────────────────────┘
```

分层检索时，L0/L1 命中为搜索提供目录入口，直接命中的 L2 内容也会参与排序。展开子节点时，按 `final = α·child + (1-α)·parent` 传播分数。

向量检索可以与 openGauss 原生 BM25 或 SQLite FTS 结合。AGFS 还支持 `retrieval.mode: vector_free`，该模式要求关闭团队空间、代码检索、场景记忆与技能沉淀。

**证据选择**　[决策模型](docs/integrations/backends/decision-models_zh.md)可参与抽取工具选型、候选重排和原文片段选择。三项功能分别开启，片段选择还要求模型支持相应协议。选中的片段仍受最终上下文预算限制。

**命名空间隔离**　服务按账户、用户、Agent 和共享授权确定可见范围，再读取允许访问的内容。详见[团队空间与权限](docs/guides/spaces-and-rbac.md)。

### ContextFS 虚拟文件系统

ContextFS 通过 `ctx://` URI 组织上下文。SQL 和 AGFS 后端提供统一的节点读写、目录遍历、移动和归档接口。服务根据请求身份校验租户和所属空间，限定读写范围。

L0、L1 和 L2 分别表示摘要、概述和正文。使用 AGFS 时，可通过 `RepairJob` 扫描和修复异常节点，也可以单独配置 [CacheFS](docs/integrations/backends/cachefs-redis.md)，通过 Redis 等后端缓存文件和目录读取结果。

---

## 数据流：端到端追踪

一条信息是如何从对话走向检索的？以 Alice 的职业信息为例，下面展示同一用户在两个会话中写入和召回记忆的过程。

```
  会话 1："我叫 Alice，是一名后端工程师，住在伦敦"
  ──────────────────────────────────────────────────────

    用户消息 ──────────▶ 阶段 ④ afterTurn → /api/v1/after_turn
                              │
                              ▼
                        消息缓冲 → 达到阈值或强制抽取
                        LLM 识别姓名、职业和居住地
                              │
                              ▼
                    CandidateMemory(category="profile")
                              │
                              ▼
                    ContextWriter → PolicyRouter → ProfilePolicy
                    首次创建档案，已有档案则校验版本并合并
                              │
                              ▼
                    ContextWriter → ContextFS
                    SQL  ── 在同一事务中写入节点和 Outbox 事件
                    AGFS ── 按顺序写入节点文件
                            ① content.md
                            ② .relations.json
                            ③ .abstract.md + .overview.md
                            ④ .meta.json (status=ACTIVE) ← 提交点
                              │
                              ▼
                    OutboxEvent → OutboxWorker 异步更新索引
                              │
                              ▼
                    build_index_records（以档案的向量索引为例）
                    L0: 摘要 → embed → upsert
                    L2: 正文 → embed → upsert（有正文时）


  会话 2："Alice 是做什么工作的？"
  ──────────────────────────────────────────────────────

    用户消息 ──────────▶ 阶段 ② assemble（OpenClaw）
                              │
                              ▼
                        按配置预取候选记忆（prefetch）
                        调用 /api/v1/compose
                              │
                              ▼
                        预算规划 → 分配 Token
                        加载用户档案
                        QueryPlanner 识别意图 → 检索相关记忆
                        分层检索时可从 L0 命中展开到 L2 正文
                        相关性排序 → 去重 → 组装上下文
                        → 注入 "Alice 是一名后端工程师"
                              │
                              ▼
                        Agent 响应: "Alice 是一名后端工程师"
```

短对话可能只进入缓冲区。下文“快速开始”中的示例通过 `forceExtract: true` 触发抽取，用 `wait: true` 等待写入完成。索引由后台异步更新，验证检索结果前还需确认索引就绪。

`compose` 可以直接加载获授权的用户档案，也可以通过检索补充相关证据。Agent 将组装好的上下文交给回答模型，生成最终答复。

---

## 与典型方案的区别

下表以文档切分、向量检索和提示词组装为例，说明基础向量 RAG 的处理流程。Mem0 的开源版（OSS）和托管版（Platform）在检索和写入方式上有所不同。

| 维度 | oGMemory | 基础向量 RAG | Mem0 |
| ---- | -------- | ------------ | ---- |
| **生命周期覆盖** | 抽取、结构化、存储、索引、召回、压缩、归档 | 文档入库、检索与生成 | 记忆抽取、存储、检索与管理 |
| **写入策略** | 按记忆类型选择合并、追加或版本化更新 | 文档切分后写入索引 | 从对话中抽取事实，去重后写入 |
| **检索粒度** | L0/L1/L2 分层检索，支持递归展开和分数传播 | 按向量相似度返回 Top-K 文档片段 | 融合多种信号召回记忆条目，Platform 支持图记忆 |
| **上下文类型** | 用户档案、偏好、事件、工具经验、技能等 | 文档片段与元数据 | 事实记忆，可按用户、Agent 或会话划分范围 |
| **多租户隔离** | 租户隔离、所属空间校验、RBAC 与授权共享 | 由应用和存储后端控制访问范围 | 按身份和元数据过滤，租户边界取决于部署与授权配置 |
| **并发写入安全** | 版本校验、条件更新及后端锁机制 | 取决于存储后端 | 取决于版本和存储实现 |
| **异步索引** | Outbox 异步更新索引，支持指数退避重试和死信处理 | 取决于索引管线 | Platform 的 `add` 默认异步处理 |
| **上下文组装** | 按 Token 预算加载档案和记忆，去重并选择证据 | 将检索结果与问题组合 | 返回相关记忆供应用组装 |
| **Agent 经验学习** | 采集执行轨迹，提炼工具知识、任务经验和可复用技能 | 由应用扩展 | 支持按 Agent 存储和召回记忆 |

**核心区别**：oGMemory 把上下文当作有生命周期的数据来管理，从对话中抽取记忆，按需召回，并将可复用的经验带到后续会话。

Mem0 的版本差异见[工作原理](https://docs.mem0.ai/core-concepts/how-it-works)和[新版记忆算法迁移指南](https://docs.mem0.ai/migration/oss-v2-to-v3)。相关研究见[参考文献](#参考文献)。

---

## oGMemory 评测效果

在 openEuler 24.03 LTS SP5 的 LoCoMo 长期记忆问答测试中，与使用原生 MemoryCore 的 OpenClaw 相比，接入 oGMemory 的方案多答对 143 题，**准确率从 81.10% 提高到 90.39%**，问答阶段 Token 用量减少 81.82%。

问答阶段的 Token 总用量（含缓存读取）从 285,394,226 降至 51,874,149，每题平均消耗从 185,321 Token 降至 33,685 Token。

本次测试使用 OpenClaw `2026.6.9` 和 oGMemory `64dd0bbe`。两组使用相同的数据集和模型，但执行器、提示词路径、记忆访问方式和工具权限有所不同。结果反映两套方案在本次测试中的整体差异。Token 对比仅覆盖问答阶段，历史注入、记忆侧模型调用、判分和向量化用量均不计入统计。

数据来源为 [openEuler QA PR !1611 的 oGMemory 特性测试报告](https://gitcode.com/openeuler/QA/pull/1611)，详见第 4.3.1 节和附录 6.1。

---

## 快速开始

### 前置条件

- **Python 3.11+**
- **数据库**　本地向导默认使用已启动的 openGauss，也可使用启用了 [pgvector](https://github.com/pgvector/pgvector) 的 PostgreSQL。
- **模型服务**　以下向量检索示例需要 LLM 与 Embedding 端点和凭据，向量维度应与模型输出匹配。
- **Docker**（可选，用于容器化部署）

### 安装

```bash
git clone --branch master https://gitcode.com/opengauss/oGMemory.git && cd oGMemory
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -e .
```

#### 方式 A：本地 openGauss 模式（默认）

```bash
ogmem onboard --mode local
# 仅在向导中跳过启动时执行
ogmem start local -d
ogmem status
```

请先单独启动 openGauss。向导会在写入配置前检查能否连接数据库。local 模式启动时会先检查
配置中的 SQL 数据库，再启动 ContextEngine。SQL 模式下启动和停止服务不会操作 AGFS。
使用自定义配置时，为 `ogmem start local` 传入 `-c /path/to/ogmem.yaml`；停止命令
会读取已验证的进程记录，无需再次传入配置路径。

如需使用 Chroma/AGFS 本地文件模式，先运行 `python -m pip install -e '.[chroma]'` 安装 Chroma 依赖，再为 `ogmem onboard` 指定 `--vector-db chroma --storage-backend agfs`。详见 [AGFS 与 CacheFS 配置](docs/OGMEMORY_ENV.md#agfs-与-cachefs-配置agfs)。

默认的 AGFS HTTP 模式需要本机已有 AGFS 服务（默认端口 `1833`），或可执行的 `agfs/build/agfs-server`。若未运行 AGFS，请先安装 Go 和 Make，在仓库根目录执行 `make -C agfs build`。CLI 会在启动时按需拉起服务。

Docker 模式会直接复用仓库中的 `deploy/user-quickstart/deploy.sh`，
包括 openGauss、oGMemory、MCP、持久化目录和 OpenClaw 的检查与启动流程。
当前 quickstart 镜像和宿主机脚本要求 ARM64 Linux、Docker、Bash、`ss` 和常用 GNU 命令行工具。

将 `EMBEDDING_DIMENSION` 设为所选模型实际输出的维度。例如，模型返回 1024 维向量时，执行 `export EMBEDDING_DIMENSION=1024`。示例使用宿主机端口 `18090`，避免与本地服务的 `8090` 冲突。若端口已占用，请将 `--port` 改为空闲端口。

```bash
ogmem onboard --non-interactive --mode docker --provider openai --api-key "$LLM_API_KEY" \
  --base-url "$LLM_BASE_URL" --model "$LLM_MODEL" \
  --embedding-provider openai --embedding-api-key "$EMBEDDING_API_KEY" \
  --embedding-base-url "$EMBEDDING_BASE_URL" \
  --embedding-model "$EMBEDDING_MODEL" --embedding-dimension "$EMBEDDING_DIMENSION" --port 18090
```

上面的非交互命令会在预检通过后启动容器。如需先生成配置、稍后启动，运行
`ogmem onboard --mode docker`，并在提示是否启动时选择否。
Docker 模式支持 OpenAI、Volcengine、DashScope 和智谱。DashScope/智谱 Embedding 使用
OpenAI 兼容适配器，会保留填写的地址和密钥。Mock provider 仅支持 local 模式。
智谱默认的 `embedding-3` 配置使用模型原生的 2048 维。配置中的维度必须与服务
返回的向量维度一致。仅修改该数值不会改变模型服务实际输出的维度。

##### 非交互模式（CI / 自动化）

```bash
python -m pip install -e '.[chroma]'
ogmem onboard --non-interactive --mode local \
  --provider openai --api-key "$LLM_API_KEY" \
  --base-url "$LLM_BASE_URL" --model "$LLM_MODEL" \
  --embedding-provider openai --embedding-api-key "$EMBEDDING_API_KEY" \
  --embedding-base-url "$EMBEDDING_BASE_URL" --embedding-model "$EMBEDDING_MODEL" \
  --embedding-dimension "$EMBEDDING_DIMENSION" --vector-db chroma \
  --storage-backend sql --sql-dialect opengauss \
  --db-connection "$DB_CONNECTION"
```

#### 方式 B：PostgreSQL 模式（直连 SQL 存储）

**1. 安装并配置 PostgreSQL**

```bash
# Ubuntu / Debian，扩展包版本须匹配本机 PostgreSQL
sudo apt-get install postgresql-16 postgresql-16-pgvector
sudo service postgresql start
sudo -u postgres createdb ogmemory
sudo -u postgres psql -d ogmemory -c "CREATE EXTENSION IF NOT EXISTS vector;"
```

macOS 可运行 `brew install postgresql@16 pgvector` 和 `brew services start postgresql@16` 完成安装与启动，再以本机数据库管理员身份建库并启用扩展。请先确认扩展与已安装的数据库版本匹配。

**2. 配置连接**

将 `DB_CONNECTION` 设为应用可用的 PostgreSQL 连接串。向导用 `opengauss` 标识兼容 pgvector 的向量后端，主存储方言选 `postgresql`。

```bash
ogmem onboard --mode local --storage-backend sql --sql-dialect postgresql \
  --vector-db opengauss --db-connection "$DB_CONNECTION" \
  --vector-db-connection "$DB_CONNECTION"
ogmem status
```

### 使用

#### HTTP 服务（推荐）

若向导未启动服务，请按配置执行 `ogmem start local -d`。SQL 模式会检查数据库连接，仅 AGFS 的 HTTP 传输模式会检查并按需启动 AGFS。

以下示例适用于未启用角色控制的本地开发环境。使用 Docker 部署或启用角色控制时，请参阅 [HTTP 接入指南](docs/integrations/apis/http-rest.md) 配置认证信息，并确保写入、回执查询和召回使用相同的身份。

```bash
curl -fsS http://localhost:8090/api/v1/health

# 写入短对话并触发抽取
curl -X POST http://localhost:8090/api/v1/after_turn \
  -H "Content-Type: application/json" \
  -d '{
    "userId": "user-1", "sessionId": "session-1",
    "clientRequestId": "alice-001", "forceExtract": true, "wait": true,
    "messages": [
      {"role": "user", "content": "我叫 Alice，是一名后端工程师，住在伦敦"},
      {"role": "assistant", "content": "你好 Alice！"}
    ]
  }'

```

`accumulating` 表示消息仍在缓冲区。即使 `wait: true` 返回 `completed`，索引也可能仍在更新。用相同身份、原会话 ID 和 `clientRequestId` 查询本次写入回执。每次新写入请更换请求 ID，并同步修改查询地址。

```bash
curl -fsS "http://localhost:8090/api/v1/sessions/session-1/write-requests/alice-001?userId=user-1"
```

若 `projection_status` 为 `PENDING`，稍后重新查询回执。确认 `request_status` 为 `SUCCEEDED`、`writes_completed` 大于 0 且 `projection_status` 为 `DONE` 后，使用同一身份和新的会话 ID 搜索记忆。

```bash
curl -X POST http://localhost:8090/api/v1/compose \
  -H "Content-Type: application/json" \
  -d '{"userId": "user-1", "sessionId": "session-2", "query": "Alice 是做什么工作的"}'
```

在返回的 `messages` 中查找 Alice 从事后端开发的证据。这些信息也可能来自用户档案，索引状态以回执为准。可在服务的 `/memory-viewer/` 页面查看记忆与后台任务。

#### Docker

首次部署时，在仓库根目录执行 `cp .env.example .env`。若已有 `.env`，请保留现有文件。按 [Docker Compose 部署指南](deploy/compose/README_zh.md) 填写根目录的 `.env`，然后在根目录启动服务。

```bash
bash deploy/compose/deploy.sh start
```

#### Python SDK

以下示例使用 `MemoryService`。如需直接调用 `MemoryWriteAPI` 或 `ReadAPI`，请参阅 [Python API 完整参考](docs/integrations/apis/python-api.md)。

```python
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService

memory = MemoryService(config=OgMemConfig.load("config/ogmem.yaml"))
try:
    result = memory.after_turn({
        "userId": "user-1",
        "sessionId": "sdk-demo",
        "messages": [
            {"role": "user", "content": "我叫 Alice，是一名后端工程师，住在伦敦。"},
            {"role": "assistant", "content": "你好 Alice！"},
        ],
        "forceExtract": True,
        "wait": True,
    })
    print(result["status"])
finally:
    memory.shutdown()
```

#### HTTP API 参考

| 端点 | 方法 | 说明 |
| ---- | ---- | ---- |
| `/api/v1/compose` | POST | 搜索记忆，返回当前轮次上下文 |
| `/api/v1/after_turn` | POST | 缓冲新消息，满足条件时抽取并写入 |
| `/api/v1/sessions/{id}/write-requests/{request_id}` | GET | 查询带请求 ID 的写入回执 |
| `/api/v1/ingest` | POST | 单条消息写入 |
| `/api/v1/ingest_batch` | POST | 批量消息写入 |
| `/api/v1/prefetch` | POST | 在 compose 前预取候选记忆并暂存到 SessionTopicBuffer |
| `/api/v1/prepare_compaction` | POST | 执行 compact 前增量抽取，返回一次性 `prepareToken` |
| `/api/v1/compact` | POST | 同步提交/归档会话并返回压缩上下文；支持 `prepareToken` |
| `/api/v1/bootstrap` | POST | 确认会话初始化请求，用户档案由 `compose` 加载 |
| `/api/v1/dispose` | POST | 处理剩余消息并按需释放会话资源，后台抽取可能在接口返回后完成 |
| `/api/v1/sessions/{id}/messages` | POST | 向会话缓冲区添加消息 |
| `/api/v1/sessions/{id}/commit` | POST | 提交会话 |
| `/api/v1/sessions/{id}` | GET | 获取会话状态 |
| `/api/v1/sessions/{id}/context` | GET | 获取组装后的会话上下文 |
| `/api/v1/session_working_set` | GET/POST | 查看按访问时间排序的活跃会话 |
| `/api/v1/evict_idle_sessions` | POST | 按 `maxIdleSeconds` 淘汰空闲会话 |
| `/api/v1/health` | GET | 健康检查 |
| `/api/v1/admin/*` | 多种方法 | 租户管理 |

### 配置

下表列出服务缺少配置时的回退值。参考 YAML、本地向导和容器模板可能另有设置。用 `ogmem config show` 查看当前配置，完整参考见 [docs/OGMEMORY_ENV.md](docs/OGMEMORY_ENV.md)。

| 变量 | 默认值 | 说明 |
| ---- | ------ | ---- |
| `OGMEM_API_KEY` | — | LLM API 密钥（OpenAI 兼容） |
| `OGMEM_BASE_URL` | — | 自定义 LLM API 基础 URL |
| `OGMEM_LLM_MODEL` | `gpt-4o-mini` | 抽取 + 分类使用的 LLM 模型 |
| `OGMEM_EMBEDDING_MODEL` | `text-embedding-ada-002` | 向量索引使用的嵌入模型 |
| `OGMEM_EMBEDDING_API_KEY` | — | 嵌入 API 独立密钥（缺省回退 `OGMEM_API_KEY`） |
| `VECTOR_DB_TYPE` | `chroma` | `memory` / `chroma` / `opengauss` / [milvus](docs/integrations/backends/milvus.md) |
| `STORAGE_BACKEND` | `agfs` | `agfs` 或 `sql`，本地向导默认选择 SQL |
| `SQL_DIALECT` | [方言选择规则](docs/OGMEMORY_ENV.md#sql-方言选择) | 手动新建 openGauss 库推荐 PG 模式，已有 A 库可继续使用。 |
| `STORAGE_DB_CONNECTION_STRING` | — | SQL 主存储连接串，兼容旧名 `SQL_CONNECTION_STRING` |
| `OGMEM_HTTP_PORT` | `8090` | HTTP 服务监听端口 |
| `OGMEM_CONFIG` | 项目 `config/ogmem.yaml` 或 `/etc/ogmem/config.yaml` | 服务配置路径 |
| `OGMEM_EXTRACTION_MODE` | 通常为 `fast` | 可显式指定 `fast`、`eager`、`lazy`，自动选择条件见[记忆抽取模式](#记忆抽取模式) |
| `OGMEM_AFTER_TURN_THRESHOLD` | `400` | 触发 after_turn 自动抽取的待处理 Token 阈值 |
| `OGMEM_ROLLING_COMPRESS_ENABLED` | `true` | 启用 Layer 2 滚动会话压缩 |
| `OGMEM_ROLLING_COMPRESS_FALLBACK_ENABLED` | `false` | LLM 压缩不可用时回退到基于规则的压缩 |
| `OGMEM_COMPACT_PREPARE_TOKEN_TTL` | `300` | `prepareToken` 有效期，单位秒 |
| `OGMEM_ARCHIVE_MAX_COUNT` | `10` | 归档合并后的目标数量 |
| `OGMEM_ARCHIVE_MERGE_THRESHOLD` | `10` | 触发归档合并的数量阈值 |
| `OGMEM_PREFETCH_ENABLED` | `false` | 允许服务端预取记忆。使用 OpenClaw 时，插件端也需开启 `prefetchEnabled` 或设置 `OGMEM_PREFETCH_ENABLED=true` |
| `OGMEM_PREFETCH_TOP_K` | `5` | 预取候选数量上限 |
| `OGMEM_SESSION_STATE_BRIDGE_ENABLED` | `true` | 将持久化 SessionState 同步到 SessionWindowState |
| `OGMEM_SESSION_STATE_SYNC_INTERVAL_TURNS` | `1` | SessionState 桥接同步的最小轮次间隔 |

### 仓库结构

[源码目录](docs/architecture/repository-layout.md) · [文档总览](docs/README.md) · [客户端接入](docs/integrations/README_zh.md)

---

## Agent 插件集成

oGMemory 可通过原生插件接入 Agent 的执行流程，在回答前自动召回相关记忆，在轮次结束后写回对话。支持 MCP 的客户端也可以通过通用插件按需调用记忆工具。

各插件对自动召回、写回、压缩接管、执行轨迹和技能的支持有所不同。

[插件能力与生命周期矩阵](docs/integrations/agents/README_zh.md#2-agent-能力与生命周期矩阵) · [Agent 接入配置生成](docs/integrations/agents/plugin-config.md) · [Deep Agents 中间件](docs/integrations/apis/deepagents.md) · [Deep Agents 交互示例](examples/deepagents_memory.py) · [插件源码](plugins/)

---

## 实现状态

### 基准测试结果（LoCoMo10）

**LoCoMo 基准测试：1,540 道题准确率 90.39%（答对 1,392 道）**（LLM：`deepseek-v4.1-flash-1214`，Embedding 模型：`BGE-M3`）。评测框架见 [`tests/e2e/`](tests/e2e/)。

### 已实现的能力

| 组件 | 核心能力 |
| ---- | -------- |
| 核心模型与接口 | 类型定义、URI 解析、请求身份与授权范围 |
| ContextFS | SQL 或 AGFS 主存储，按后端提供版本检查与并发控制 |
| 抽取管线 | Fast、Eager、Lazy、独立的确定性抽取引擎与 YAML SchemaRegistry |
| 写入链路 | 分类写入、持久化回执、重试与恢复 |
| 分层检索 | QueryPlanner、分层展开或直接 L2 检索，可选混合检索与决策模型 |
| 异步索引 | Outbox 事件处理、索引更新与修复 |
| 外部能力适配 | LLM、Embedding、独立决策模型及多种索引后端 |
| Service 层 | MemoryWriteAPI、ReadAPI、多租户隔离 |
| HTTP REST API | Flask 服务、认证/RBAC、会话管理 |
| 会话管理 | SessionManager、SessionTopicBuffer、RollingCompressor、SessionCompressor、SessionState 持久化、ArchiveMerger |
| 上下文压缩 | 两阶段 compact、`prepareToken` 有效期、滚动压缩、after_turn 后台归档 |
| [工具结果治理](features/tool_result_externalization/README.md) | 按需外置大型结果并回查原文，依赖宿主支持 |
| [经验与技能](docs/guides/skills-and-agent-memory.md) | 从已完结的执行轨迹学习工具经验、沉淀技能。两项分别启用，AGFS 技能沉淀要求单 worker |
| [图谱与场景](docs/guides/graph-and-scenes.md) | SQL 文本关系图、异构记忆图、场景聚合与检索。文本关系图需要 SQL 主存储 |
| [记忆维护](docs/architecture/dreaming.md) | 可选的 Dreaming 后台维护 |
| [团队空间](docs/guides/spaces-and-rbac.md) | 成员、来源和权限管理。要求 SQL 元数据连接、角色控制和特权密钥 |
| [代码与知识库](docs/guides/code-and-knowledge.md) | 在允许目录内同步、检索和编辑代码。外部文档管理依赖 RAGFlow、SQL 与角色控制 |
| [多模态与 M3](docs/guides/multimodal-and-m3.md) | 文档、图片、音视频算子与视频流水线。部分视觉算子默认使用模拟后端 |
| [工作台](docs/guides/workbench-and-memorybot.md) | Memory Viewer 查看记忆与任务。可选的 memoryBot 需要 SQL 连接和 AGFS 文件后端 |
| [计费与配额](docs/guides/billing-credits.md) | 可选的 Memory Credits 账本、用量统计与配额管理 |
| [迁移](docs/deployment/memory-migration.md) | 快照导出、预检、导入和恢复。在线迁移要求 ROOT，导入涉及维护窗口 |
| [测试](docs/testing/README_zh.md) | 契约、单元、集成与端到端测试 |

### 文档

| 文档 | 说明 |
| ---- | ---- |
| [docs/README\_zh.md](docs/README_zh.md) | 文档中心与角色导航 |
| [特性使用指南](docs/guides/README_zh.md) | 覆盖记忆生命周期、检索治理、技能沉淀、图谱与场景、代码与知识库、多模态、团队空间及工作台的专题操作手册 |
| [特性能力总览](docs/features.md) | 全特性能力速览与配置参考 |
| [docs/OGMEMORY\_ENV.md](docs/OGMEMORY_ENV.md) | YAML 与环境变量完整配置参考 |
| [快速开始](docs/QUICKSTART_zh.md) | 本地安装、启动与跨会话验证 |
| [客户端 Agent 对接指南](docs/integrations/README_zh.md) | REST、Python、MCP 与 Agent 插件接入汇总 |
| [部署指南](docs/deployment/deployment_operations_guide.md) | 生产环境部署 |
| [OpenClaw + oGMemory Context Engine 单机部署](docs/deployment/openclaw_context_engine_quickstart_zh.md) | 单机部署与验证 |
| [OpenClaw + oGMemory 双接入镜像部署](deploy/ogmem_opengauss_deploy.md) | 一键复用 Context Engine、独立配置 MCP 的验证教程 |
| [基准测试](tests/e2e/) | LoCoMo 评测框架 |

---

## 参考文献

### 基准测试与评估
- [LoCoMo: Evaluating Long-Context Conversational Memory](https://arxiv.org/abs/2402.10790) — Maharana et al., 2024 — 长上下文对话记忆基准

### LLM Agent 记忆架构
- [MemoryBank: Enhancing LLMs with Long-Term Memory](https://arxiv.org/abs/2305.10250) — Zhong et al., 2023 — 情感驱动的记忆处理机制
- [A-MEM: Agentic Memory for LLM Agents](https://arxiv.org/abs/2502.12110) — 2025 — 动态记忆组织与索引
- [Mem0: Production-Ready AI Agents with Scalable Long-Term Memory](https://arxiv.org/abs/2504.19413) — 2025 — user/session/agent 三级作用域记忆
- [SeCom: Memory Construction and Retrieval for Personalized Conversational Agents](https://arxiv.org/abs/2502.05589) — 2025 — 段级记忆库与对话分割

### 分层检索与多粒度
- [ReadAgent: Gist Memory of Very Long Contexts](https://arxiv.org/abs/2402.09727) — Lee et al., 2024 — gist 记忆，有效上下文长度提升 20 倍
- [MemoRAG: Memory-Augmented Retrieval](https://arxiv.org/abs/2409.05591) — Qian et al., 2024 — 双系统架构
- [LATTICE: LLM-guided Hierarchical Retrieval](https://arxiv.org/abs/2510.13217) — Gupta et al., 2025 — 层次化检索框架

### 上下文压缩
- [LLMLingua-2: Task-Agnostic Prompt Compression](https://arxiv.org/abs/2403.12968) — Pan et al., 2024 — 高效 prompt 压缩，最高 20 倍
- [LongLLMLingua: Question-Aware Compression for Long Context](https://aclanthology.org/2024.acl-long.91.pdf) — Jiang et al., 2024, ACL — 粗到细压缩策略
- [Prompt Compression for Large Language Models: A Survey](https://arxiv.org/abs/2410.12388) — 2024 — 综述

### 推理与行动
- [ReAct: Synergizing Reasoning and Acting in Language Models](https://arxiv.org/abs/2210.03629) — Yao et al., 2023, ICLR

### 多 Agent 与治理
- [Governed Memory](https://arxiv.org/abs/2603.17787) — Taheri, 2026 — 记忆治理与访问控制
- [Collaborative Memory](https://arxiv.org/abs/2505.18279) — 多用户记忆共享 + 动态 ACL
- [Multi-Agent Memory Systems for Production](https://mem0.ai/blog/multi-agent-memory-systems) — Mem0, 2026
- [Cemri et al.](https://arxiv.org/abs/2503.13657) — Multi-Agent 协调失败分析

### 基础设施
- oGMemory 支持通过 SQL 或 AGFS 持久化记忆与会话数据。
- [AI Agent Memory Architectures](https://zylos.ai/research/2026-03-09-multi-agent-memory-architectures-shared-isolated-hierarchical) — Zylos Research, 2026

## SWE-bench 测试参考

参见 [SWE-bench Lite 测试指导与脚本](benchmarks/swebench/README.md)，对比 baseline 与使用 openGauss SQL 后端的 oGMemory，包含单题验证、连续执行、官方评分和用量统计。

## 许可证

[木兰宽松许可证第 2 版](LICENSE)。当前 [Python 包元数据](pyproject.toml) 声明为 Apache-2.0，两处声明尚未统一。
