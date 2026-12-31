<div align="center">

# oGMemory：面向 AI Agent 的 <br> 上下文生命周期引擎

贯穿 Agent 循环的每一个阶段，<br>
管理什么**进入**上下文窗口、什么**被保留**、什么**被淘汰**、以及什么能够被**重新召回**。<br>
用户记忆、Agent 记忆、团队记忆、场景记忆和多模态记忆。<br>
三级分层检索。一个虚拟文件系统。<br>
降低 Token 消耗。保持信号密度。跨越会话边界。

[English](README.md) · 中文

[文档总览](docs/README_zh.md) · [快速开始](#快速开始) · [客户端接入](docs/integrations/README_zh.md) · [部署指南](docs/deployment/deployment_operations_guide.md) · [评测结果](#ogmemory-评测效果)

</div>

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

| 阶段 | 操作 |
| --- | --- |
| 诞生 | 从对话中抽取信息 |
| 结构化 | 按类型分类，按策略路由 |
| 存储 | 按顺序原子写入 |
| 索引 | 向量化，写入 L0/L1/L2 的 IndexRecords |
| 召回 | 向量搜索，分层展开，按预算加载 |
| 压缩 | 生成摘要、去重、压缩上下文 |
| 归档 | 会话结束时归档并保存状态快照 |

每个阶段有不同的约束。抽取必须增量。存储必须原子。索引必须异步。检索必须感知预算。压缩必须保留信号。只处理其中一两个阶段的系统把其余阶段留给了偶然。oGMemory 覆盖完整生命周期。

### 六个拦截点

Agent 循环不是黑盒。它有明确的执行阶段。关键设计选择：**在循环边界拦截，而不是在模型推理内部拦截。**

**每轮对话**　① 消息到达 → ② 推理准备 → ④ 轮次结束。下一轮回到 ①，会话结束时进入 ⑥ 会话关闭。

**按需触发**　推理时可调用 ③ 工具并将结果带回 ②。上下文接近上限时触发 ⑤ 压缩管理。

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

| 层级 | 约略 Token 数 | 用途 | 文件 |
| --- | --- | --- | --- |
| L0 摘要 | 100 | 聚焦主题，定位目录 | `.abstract.md` |
| L1 概述 | 500 | 平衡信息量与聚焦度，判断相关性 | `.overview.md` |
| L2 完整内容 | 5,000 | 阅读完整细节，向量信号较分散 | `content.md` |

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

| 组件 | 职责 |
| --- | --- |
| 接入层 | 原生 Agent 插件、HTTP REST、MCP 和 Python API 调用 `MemoryService` |
| 服务层 | `MemoryService` 校验身份与权限，管理会话，组装上下文 |
| 写入链路 | 从对话中抽取记忆，从执行轨迹中学习经验 |
| 读取链路 | 查询规划 → 多路召回 → 排序 |
| `ContextFS` | 为读写链路提供内容、摘要、关系与元数据访问，主存储为 SQL 或 AGFS |
| 会话管理 | `SessionManager`、`SessionTopicBuffer`、`SessionState` |
| 滚动压缩 | `RollingCompressor` |
| 压缩与归档 | `SessionCompressor`、`ArchiveMerger` |
| 异步索引 | `OutboxWorker` |

HTTP REST 由 Flask 提供。Python 应用可以直接调用 `MemoryService`，也可以单独使用 `MemoryWriteAPI` 和 `ReadAPI`。

本地向导默认使用 openGauss 保存记忆和向量索引。主存储可选择 SQL（openGauss、PostgreSQL、MySQL）或 AGFS。向量索引可选 openGauss、PostgreSQL + pgvector、Chroma、FAISS、Milvus 或内存索引。使用 MySQL 时需另配向量后端。

### 写入路径

`MemoryWriteAPI` 从对话中抽取记忆。启用轨迹学习后，还可以从工具调用中提炼经验。

两类输入都生成候选记忆（`CandidateMemory`）。

- **对话消息**。轮次结束后缓冲消息。达到阈值或强制抽取时，按配置抽取新记忆或更新已有记忆。
- **执行轨迹（可选）**。记录工具调用与结果，后台读取已提交的轨迹，提炼工具知识和任务经验。

候选记忆按以下顺序写入。

1. `ContextWriter` 匹配已有记录，按需调用 `PolicyRouter` 选择写入策略。
2. 校验版本与写入条件，通过 `ContextFS` 持久化并登记 Outbox 事件。
3. `OutboxWorker` 按配置更新向量索引和词法索引。

对话抽取和轨迹学习使用不同的写入策略。例如，用户档案合并更新，事件默认追加，工具经验可根据新的执行证据修正。启用技能沉淀后，系统还可以从轨迹中提炼可复用的技能。

### 读取路径

`ReadAPI` 负责检索记忆，`MemoryService` 按预算组装上下文。以下步骤以向量检索为例。

1. `QueryPlanner` 根据用户查询规划检索，限定可见范围。
2. 执行向量召回，可与词法检索融合。
3. 按配置选择检索路径。
   - **启用分层展开**。从 L0/L1 入口递归展开，传播分数并合并 L2 结果。
   - **关闭分层展开**。跳过目录展开，直接检索 L2 正文。
4. 按配置补充关系图和场景中的相关记忆，合并、排序、去重后，按调用者权限读取记忆。
5. 可选用决策模型重排并选择原文片段。
6. 按预算组装档案、会话状态与相关证据，返回给 Agent。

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

在 openEuler 24.03 LTS SP5 上，OpenClaw 接入 oGMemory 后，在 1,540 道 LoCoMo 长期记忆问答题中多答对 143 道，**准确率从 81.10% 提高到 90.39%**，问答阶段 Token 用量减少 **81.82%**。

| 指标 | OpenClaw + 原生 MemoryCore | OpenClaw + oGMemory |
| --- | ---: | ---: |
| 答对题数 | 1,249 | 1,392 |
| 问答阶段 Token 总量（含缓存读取） | 285,394,226 | 51,874,149 |
| 每题平均 Token 用量 | 185,321 | 33,685 |

本次测试使用 OpenClaw `2026.6.9`、oGMemory `64dd0bbe`、语言模型 `deepseek-v4.1-flash-1214` 和嵌入模型 `BGE-M3`。两组使用相同的数据集和模型，但执行器、提示词路径、记忆访问方式和工具权限有所不同。结果反映两套方案在本次测试中的整体差异。Token 对比仅覆盖问答阶段，历史注入、记忆侧模型调用、判分和向量化用量均不计入统计。

数据来源为 [openEuler QA PR !1611 的 oGMemory 特性测试报告](https://gitcode.com/openeuler/QA/pull/1611)，详见第 4.3.1 节和附录 6.1。

---

## 快速开始

在本地写入 Alice 的职业信息，再用新会话验证能否召回。请准备 Python 3.11+、已启动且可连接的 openGauss 数据库，以及语言模型和嵌入模型的服务地址与密钥。建库步骤和 PostgreSQL 配置见[本地安装指南](docs/QUICKSTART_zh.md)，容器部署见 [Docker 快速启动](docs/deployment/docker_deployment_guide.md#docker-快速启动)。

### 1. 安装并启动服务

在 Bash 中执行以下命令。向导中保留默认的 openGauss 存储和向量检索选项，填写数据库连接及模型信息。向量维度须与嵌入模型输出一致。首次使用空库时确认初始化表，然后选择启动服务。

```bash
git clone --branch master https://gitcode.com/opengauss/oGMemory.git && cd oGMemory
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -e .
ogmem onboard --mode local
ogmem status
```

如需用 AGFS 保存正文并使用[本地 FAISS 索引](docs/integrations/backends/faiss.md)，请先配置 [AGFS](agfs/README.md)，再将上面的向导命令替换为 `ogmem onboard --mode local --vector-db faiss --storage-backend agfs`。

若跳过启动，请运行 `ogmem start local -d`。以下命令使用默认端口，适用于未启用角色控制的本地环境。启用角色控制后，请按 [HTTP 接入指南](docs/integrations/apis/http-rest.md) 为所有请求添加认证和身份信息。

### 2. 写入对话并检查回执

```bash
curl -fsS http://localhost:8090/api/v1/health
curl -fsS -X POST http://localhost:8090/api/v1/after_turn \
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

即使写入返回 `completed`，索引也可能仍在更新。用原会话和请求 ID 查询回执。再次写入时请更换 `clientRequestId`，并同步修改查询地址。

```bash
curl -fsS "http://localhost:8090/api/v1/sessions/session-1/write-requests/alice-001?userId=user-1"
```

若 `projection_status` 为 `PENDING`，请稍后重复查询。确认 `request_status` 为 `SUCCEEDED`、`writes_completed` 大于 0 且 `projection_status` 为 `DONE` 后继续。

### 3. 在新会话中召回记忆

保持 `userId` 不变，将 `sessionId` 换为 `session-2`。

```bash
curl -fsS -X POST http://localhost:8090/api/v1/compose \
  -H "Content-Type: application/json" \
  -d '{"userId": "user-1", "sessionId": "session-2", "query": "Alice 是做什么工作的"}'
```

检查返回的 `messages` 中是否提到 Alice 从事后端开发。也可以打开 [Memory Viewer](http://localhost:8090/memory-viewer/) 查看记忆和后台任务。

---

## 核心特性

| 使用场景 | oGMemory 如何处理 |
| --- | --- |
| 跨会话记忆 | 从对话中提取偏好和事实，记录写入状态，在后续会话中按需召回。 |
| 长对话与工具调用 | 分层检索摘要和原文，滚动压缩历史。宿主支持时可外置大型工具结果，按需取回。 |
| 经验与技能 | 从已完成的任务中学习工具用法、提炼可复用技能。两项可分别启用。 |
| 团队协作 | 按团队空间管理成员、共享来源和访问权限，需要 SQL 元数据连接、角色控制和特权密钥。 |
| 图谱与多模态记忆 | 按关系和场景组织记忆，处理文档、图片、音频和视频。部分视觉算子默认使用模拟后端。 |
| 运维与迁移 | 在 Memory Viewer 查看记忆与任务，通过快照迁移数据。可选配用量统计与配额管理。 |

[特性总览](docs/features.md) · [配置与使用指南](docs/guides/README_zh.md)

---

## Agent 插件集成

oGMemory 可通过原生插件接入 Agent 的执行流程，在回答前自动召回相关记忆，在轮次结束后写回对话。支持 MCP 的客户端也可以通过通用插件按需调用记忆工具。

各插件对自动召回、写回、压缩接管、执行轨迹和技能的支持有所不同。

[插件能力与生命周期矩阵](docs/integrations/agents/README_zh.md#2-agent-能力与生命周期矩阵) · [Agent 接入配置生成](docs/integrations/agents/plugin-config.md) · [Deep Agents 中间件](docs/integrations/apis/deepagents.md) · [Deep Agents 交互示例](examples/deepagents_memory.py) · [插件源码](plugins/)

---

## 文档

| 任务 | 相关文档 |
| --- | --- |
| 安装与配置 | [本地安装](docs/QUICKSTART_zh.md) · [配置参考](docs/OGMEMORY_ENV.md) · [Docker Compose](deploy/compose/README_zh.md) |
| 接入应用 | [客户端接入](docs/integrations/README_zh.md) · [HTTP API](docs/integrations/apis/http-rest.md) · [Python SDK](docs/integrations/apis/python-api.md) |
| 部署 OpenClaw | [单机部署](docs/deployment/openclaw_context_engine_quickstart_zh.md) · [Context Engine 与 MCP 双接入](deploy/ogmem_opengauss_deploy.md) |
| 部署与迁移 | [部署指南](docs/deployment/deployment_operations_guide.md) · [记忆迁移](docs/deployment/memory-migration.md) |
| 开发与评测 | [源码目录](docs/architecture/repository-layout.md) · [测试指南](docs/testing/README_zh.md) · [LoCoMo 评测框架](tests/e2e/) · [SWE-bench Lite 指南与脚本](benchmarks/swebench/README.md) |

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

## 许可证

- oGMemory 主项目采用[木兰宽松许可证第 2 版（MulanPSL-2.0）](LICENSE)。
- AGFS 文件存储组件采用 [Apache License 2.0](agfs/README.md#license)。
