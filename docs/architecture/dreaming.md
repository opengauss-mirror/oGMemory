# oGMemory Dreaming 设计方案

使用入口见[特性能力与使用指南](../features.md#记忆后台整理-dreaming)。

## 1. 概述

**Dreaming 管理已写入的用户和 agent 记忆节点。** 抽取负责保存观察与来源，后台负责跨节点整理，召回按查询时刻交付仍然有效的内容。会话归档提供原始证据。

**图 1 · 一条住址纠正如何影响三种读取**

```mermaid
flowchart LR
  A["旧卡：住址苏州、喜欢茶"] --> D["后台按事实复核"]
  B["新记录：自 9 月 1 日搬到杭州"] --> D
  D --> T["苏州有效期截止 9 月 1 日"]
  D --> N["杭州自 9 月 1 日生效"]
  D --> P["饮品偏好继续有效"]
  T --> H["按旧节点 URI 查 8 月：苏州"]
  N --> Q["当前召回：杭州"]
  P --> R["当前召回饮品：茶"]
```

| 决策 | 当前实现 |
|---|---|
| 谁管理哪些节点 | 按 account、owner space、节点类型管理。CE（Context Engine）、MCP 和服务读取复用节点语义。类型范围见第 2 章 |
| 如何压制过时记忆 | 后台关闭事实有效期或退役节点，在线检查节点资格与当前事实。部分过期的卡片只返回有效条目 |
| 如何影响排序 | 沿用检索器已有相关性排序。Dreaming 的置信度、维护价值、冷热等级用于后台决策，未引入召回分数乘数 |
| 实测部署 | Linux 内 openGauss 向量索引，AGFS 服务经本机回环 HTTP 访问 localfs 挂载。本文数字对应 HTTP 传输 |

## 2. 服务与组件功能清单

| 功能 | 触发与输入 | 写入或读取结果 | 实现与验收 |
|---|---|---|---|
| F1 证据与价值复核 | 节点投影完成或日巡检，回读已授权来源 | 事实置信度、节点价值及原因 | `dreaming_facts.assess_facts` · T1 |
| F2 等价与互补合并 | 新观察与同目录、同类型、同范围候选 | 一个代表节点，合并来源，旧 URI 留下别名 | `Dreaming.process`、AGFS `merge` · T2 |
| F3 原子拆分 | 结构化卡片、画像列表、工具或经验单元 | 在原节点内产生可独立读取的事实或复用现有 unit key | `assess_facts`、`project_memory_unit` · T1、T3 |
| F4 更正与时态压制 | 已定位的新值、明确纠正及生效日期 | 关闭旧事实区间，当前与历史读取各选对应内容 | `correction_plan`、`visible_facts` · T3 |
| F5 归纳提升与降级 | 两个独立来源支持相同事实，或派生依据发生变化 | user event → pattern，agent case → experience，失去依据的派生项退出召回并异步归档 | `reconcile_promotion` · T4 |
| F6 冷热、退役与恢复 | 日巡检的使用信号、维护价值、保护条件或所有者恢复请求 | 冷热状态、召回资格及索引变更 | `advance_lifecycle`、`restore_dreaming_memory` · T5 |

| 节点类型 | 值得保留的内容与证据 | 实际复核粒度 / 专属动作 |
|---|---|---|
| 用户画像 `profile` | 用户明确自述的属性，定位本人原句 | 全部为列表项时逐项拆分，可按槽位纠正 |
| 偏好 `preference`、实体 `entity` | 带范围的偏好、对象的稳定属性，引用原始陈述 | 合法卡片按条目拆分，保留续行；同范围等价或互补卡片可合并 |
| 事件 `event`、案例 `case` | 一次发生的主体、时间、结果及发生标识。case 是已有案例类型，可作为 agent 经验的来源 | 按次保留。合并须确认同一次发生，跨次印证才可归纳 |
| 规律 `pattern` | 带适用范围的重复观察，引用独立原始记录 | 可作为用户事件的派生结果，也可参与同类整理 |
| 工具 `tool`、经验 `experience` | 工具调用约束、执行结果、适用条件，定位 unit 的 grounding 原文 | 结构化记录复用 unit key；其他格式按整节点复核。已有 agent 价值审核可直接提供保留理由 |
| 技能 `skill` | 已写入的操作步骤、适用条件和来源 | 整节点复核；自动归纳的目标类型限定在 pattern、experience |
| 归档、模板 | 会话归档承载证据，发布模板由模板注册表维护 | 九种受管节点由 `MANAGED_CATEGORIES` 枚举 |

## 3. 关键机制与设计目标

### 3.1 置信度、维护价值与热度

| 信号 / 用途 | 输入与计算 | 可观察结果 |
|---|---|---|
| 事实置信度 · 原文支持强度 | 按 `occurrence_id` 分组。每组取最高支持权重减最高反证权重。`L = clamp(-2 + Σ组差值, -8, 8)`，`confidence = 1 / (1 + 2^(-L))` | ≥0.80 为 high，≥0.50 为 medium，其余 low。缺少有效证据为 null。它是规则分，尚待标注集校准 |
| 权重 · 来源怎样计数 | 当前用户断言与 agent grounding 经来源、修订和原文校验后权重为 4。反证按极性扣除 | 一次支持为 0.80；同一发生的三个副本仍为 0.80；两次独立支持约为 0.985。保留引文、来源与极性 |
| 节点置信度 · 多事实汇总 | 当前事实和 unit 都有分才取最小值，任一缺证返回 null | 防止一条强证据替整张卡片背书 |
| 维护价值 · 决定哪些内容值得长期保留 | 明确保存、截止、纠正、持续约束或已核实 agent keep 为 high；全部观察均为 transient 时为 low；多源印证为 high；其后采用有观察支持的声明值 | 普通观察或待补证兜底 medium。结果保存为 `value_band/value_reason`。首次写入沿用抽取链路 |
| 使用热度 · 驱动冷热转换 | `f = ln(1 + 近30天命中数)`，`heat = f / (1 + f) × 2^(-距上次访问天数 / 7)` | Dreaming 访问计数按 UTC 日保存到 AGFS `dreaming_access_v1`，绑定节点创建标识，保留 30 天；实例间与重启后共享。未访问取 0 |

### 3.2 从观察到合并或提升

```mermaid
flowchart TD
  W["新节点完成索引投影"] --> J["投递 DREAM_MEMORY，绑定 URI 与节点修订"]
  J --> S{"允许合并且有同范围候选？"}
  S -->|有| E{"确定性等价？"}
  E -->|是| M["锁内复查两个节点，合并来源并登记别名"]
  E -->|待判| L["后台模型判等价、互补或独立"]
  L -->|等价或可完整容纳的互补内容| M
  S -->|转入复核| F["定位来源，拆分事实，评分"]
  L -->|独立或未形成合并| F
  F --> C["明确的带日期纠正：关闭同槽位旧事实"]
  F --> P["独立来源支持同一事实：检查提升条件"]
  F --> H["更新冷热与召回资格"]
  M --> I["Outbox 刷新索引投影"]
  C --> I
  P --> I
  H --> I
```

| 判定边界 | 实现约束 |
|---|---|
| 前台与后台分工 | AGFS 开启 Dreaming、支持候选查找且图写入关闭时，推迟跨节点语义判断。前台完成同次发生、主体、范围与主题身份匹配，以及回执重放、显式目标授权和修订检查；后台再确认等价或互补关系 |
| 何时巡检 | worker 按 UTC 日扫描已知账号。普通投影按节点修订触发。日任务通常仅复核；旧的未复核节点可补初始任务 |
| 如何选代表项 | 依次按固定标记、创建时间、URI 选代表项。互补卡片合并条目和续行，校验格式与容量。被合并节点带固定标记或有关联保护时保留 |
| 什么算纠正 | 来源结构化断言提供主体、稳定槽位、完整值、原句和生效日期。跨节点要求同 owner、类型、范围、路由键及主体。新旧事实均 high，新值唯一且明确纠正，有效日落在旧区间内；城市与街道地址可用不同槽位表达 |
| 什么能提升 | 两个不同父节点、不同发生标识、不同可回读来源，范围、主体、地点与规范化事实内容一致。派生节点记录两份见证。读取派生项时核对父节点、原始来源和各自修订 |

### 3.3 来源校验与事实时间线

用户断言绑定原始归档、消息标识、主体与范围。复核逐条验证支持或反证关系、原句引用和源消息正文的 SHA-256 修订；同一归档消息在一次复核内复用读取。agent unit 则回读授权 Trace，核对事件归属、来源标识、正文哈希和资源修订。同一次工具调用或同一回答的重复记录归入同一发生标识。

| 时间线对象 | 保存与读取规则 |
|---|---|
| 来源有效期 | 支持断言可带单侧或双侧时间边界；事实与节点有效期取交集，区间左闭右开 |
| 撤回与续期 | 明确带日期的 refutes/revocation 关闭对应支持期；后来独立生效的支持形成新的有效期 |
| 评分切片 | 同一有效期内，证据随日期变化可产生多个评分切片。`episode_valid_from` 将切片归属同一来源有效期，纠正按来源有效期判断 |
| 明确纠正 | supports/correction 必须同时带槽位、值和生效日期。根据来源断言定位具体事实，按有效日关闭被替代内容 |
| 历史审计 | 保存 `source_valid_to` 与 `supersession_evidence`；正文整理后，历史事实通过 `retained_history` 回读来源再评估。外部纠正同时校验纠正节点创建标识 |

无日期的一般支持保留溯源与价值信息；有明确时段的事实按该时段内的证据评分。来源复核、有效期评估和当前投影分别见 [dreaming_evidence](../../core/dreaming_evidence.py)、[dreaming_facts](../../commit/dreaming_facts.py) 和 [ContextReader](../../retrieval/context_reader.py)。

### 3.4 温度与召回资格是两个状态

```mermaid
flowchart LR
  W["warm · 新节点"] -->|"heat ≥ 0.45"| H["hot"]
  H -->|"次日 heat < 0.45"| W
  W -->|"连续两个 UTC 日 heat < 0.15，节点至少 7 天"| C["cold · 仍可召回"]
  C -->|"heat ≥ 0.45"| H
  C -->|"冷满 90 天，低价值且通过保护检查"| G["retiring · 7 天宽限，仍可召回"]
  G -->|"条件持续满足"| R["retired · 退出当前召回"]
  G -->|"价值或保护条件改变"| A["active"]
  R -->|"所有者恢复，后台重新投影"| W
```

自动退役仅适用于低价值 `pattern/case/experience`。固定项和节点自身带关系的记录受保护。退役保存原文与证据，冷数据仍保存在同一 AGFS 挂载。

## 4. 数据模型

```mermaid
erDiagram
  NODE ||--o| REVIEW : carries
  REVIEW ||--o{ FACT : contains
  REVIEW ||--o{ UNIT : assesses
  FACT ||--o{ PROOF : cites
  UNIT ||--o{ PROOF : cites
  DERIVED_NODE ||--|{ WITNESS : requires
  WITNESS }o--|| NODE : identifies_parent
  MAINTENANCE_EVENT }o--|| NODE : targets
```

| 存储位置 / 键 | 字段与类型 | 读取约束或用途 |
|---|---|---|
| AGFS 节点 `.meta.json` | `version:int`、`created_at:str`、`status:str`、`provenance_ids:list[str]`、`dreaming_review:object` | URI 标识租户与 owner。复核绑定内容修订与节点创建标识，匹配当前节点才采用 |
| `dreaming_review` | `facts/units:map`、`confidence:float或null`、`unit_confidence:map`、`value_band/value_reason/recommendation:str`、`valid_from/valid_to:时间或null`、`lifecycle:object` | 一次复核可在同一内容修订上更新有效期或资格。节点修订单独相等不足以判定缓存仍新鲜 |
| `facts[key]` | 首段 key 为内容 SHA-256 前 20 位；后续时段 key 同时包含起止时刻。值含摘要、内容、槽位、值、有效期、证据、分数和支持状态 | 有效区间左闭右开；评分切片保留 `episode_valid_from`。被替代时追加 `superseded_by/supersession_evidence`。结构化 agent 采用已有 `units[key]` |
| `evidence[]` | `source_ref/occurrence_id/quote/source_revision:str`、`weight:int`、`supports:bool` | 遍历全部已绑定断言，按唯一授权归档与消息复用读取；`source_revision` 为原始正文 SHA-256 |
| `dreaming_access_v1` | 节点创建标识、UTC 日期桶、命中数、最近访问时间 | 身份锁内合并共享访问状态；最近访问取较新值，重建同 URI 节点使用新的计数身份 |
| `lifecycle` | `tier/eligibility:str`、`cold_since/retiring_since:时间或null`、`last_heat_day:日期或null`、`low_windows:int` | 日粒度推进，同日重复复核复用窗口 |
| `dreaming_promotion.parents[]` | 两项，各含父 URI、父修订、事实 key、来源 URI、来源修订、发生标识和权重 | 支持撤回时可定位派生项的失效依据 |
| 合并来源 / 别名 | 代表项记录已合并 URI 与修订；归档来源保存 `dreaming_canonical_uri` | 支持旧标识查找和合并中断续作 |
| Outbox → openGauss | `event_id/event_type/uri/status`，`payload.version/review_only/restore`；索引沿用现有向量记录 | AGFS 保存权威正文与状态，openGauss 保存搜索投影。复用现有存储结构，无新增业务表 DDL |

## 5. 接口、输入与回显

| 接口 | 调用方 → 提供方 | 输入 | 输出 |
|---|---|---|---|
| I1 投递复核 | 投影完成 / 巡检 / 恢复 → Outbox | URI、内容修订、可选 UTC 日和恢复标记 | `DREAM_MEMORY`。事件 ID 取 URI、修订、触发标识的确定性哈希 |
| I2 当前召回 | 检索管线 → `ContextReader.read_many` | `[(uri, unit_key或None)]`、服务端 `RequestContext` | 每键返回授权 `RetrievedBlock` 或读取异常。ranker 从有效结果补足 Top-K，并向调用方传播存储连接等故障 |
| I3 历史事实 | 已授权内部调用方 → `MemoryService.read_dreaming_memory` | `uri:str`、`as_of:ISO时间`、认证上下文 | `uri/version/as_of/facts`。按指定 URI 读当时有效的事实 |
| I4 恢复退役节点 | 所有者 → `MemoryService.restore_dreaming_memory` | `uri:str`、认证上下文 | 已退役返回 `queued` 与事件 ID，其他可用节点返回 `active` |

**内部 Python 调用示例**。`service` 为已启动的 MemoryService，`ctx` 为认证后的请求上下文，URI 取自能力验收记录。

```python
old_address = f"ctx://{ctx.account_id}/users/{ctx.user_id}/memories/entities/address-original"
past = service.read_dreaming_memory({
    "_ctx": ctx, "uri": old_address, "as_of": "2026-11-06T00:00:00Z",
})
print(past["as_of"], [fact["abstract"] for fact in past["facts"].values()])
# 2026-11-06T00:00:00+00:00 ['Address: Suzhou']

old_case = f"ctx://{ctx.account_id}/agents/{ctx.agent_id}/memories/cases/obsolete-tip"
receipt = service.restore_dreaming_memory({"_ctx": ctx, "uri": old_case})
print(receipt["status"])  # queued
```

I3 的 URI 或时间无效抛 `ValueError`。I4 通过 owner space 校验，权限不足抛 `AuthorizationError`。`queued` 表示恢复请求已持久化，索引可见性随 worker 完成更新。以上为内部方法签名。

## 6. 系统上下文

```mermaid
flowchart LR
  U["用户或 agent"] --> CE["OpenClaw CE / 其他服务入口"]
  subgraph OG["oGMemory · 按账号和 owner 授权"]
    W["写入服务"]
    O["Outbox 与 Dreaming worker"]
    R["检索管线与 ContextReader"]
  end
  CE -->|提交会话| W
  CE -->|召回| R
  W -->|写节点、来源及回执| FS["本机 AGFS · HTTP / localfs"]
  O <-->|读证据、写复核与别名| FS
  O -->|发布或撤下向量记录| DB["openGauss 向量索引"]
  O -->|候选语义分类| L["LLM"]
  R -->|检索候选| DB
  R -->|读授权快照| FS
  R -->|查询向量| E["Embedding"]
```

## 7. 召回决策与快照复用

**图 7A · 普通向量 Top-K 的组装时序**

```mermaid
sequenceDiagram
  participant C as 调用方
  participant R as 检索管线与 ResultRanker
  participant I as openGauss
  participant F as ContextReader 与 AGFS
  C->>R: query、授权上下文、Top-K、摘录预算
  R->>I: 按查询向量召回
  I-->>R: 候选 URI、索引片段、相关性
  R->>R: 沿用已有排序
  loop 直到有效结果达到 K 或候选用尽
    R->>F: read_many，按剩余数量读取 URI 和 unit key
    F->>F: 校验权限与节点状态，检查派生依据、当前有效事实
    F-->>R: 已授权并投影的结果块或不可用项
  end
  R->>R: 复用同一结果块填摘要、概览及预算内摘录
  R-->>C: 保持相关性顺序的有效记忆
```

| 候选状态 | 在线决策 | 用户看到什么 |
|---|---|---|
| 普通节点，复核适用且全部事实有效 | 采用授权正文，沿用已有排序分 | 当前内容 |
| 旧复核对应其他内容修订 | 跳过旧复核，按当前授权节点读取 | 新写入的观察可立即参与召回 |
| 一张卡部分过期 | 重建摘要与正文，仅拼有效条目，清空原概览 | 周五发布继续可见，已失效的周一发布退出当前卡片 |
| 全部事实过期、节点退役或派生依据失效 | 跳过该候选，继续取后续候选 | 索引有短暂滞后时仍返回当前有效内容 |
| 合并前取得的旧 URI 命中 | 批读识别已归档来源，经授权别名解析核对代表项创建标识，再投影当前事实与指定 unit | 向量、图和场景结果返回代表项的当前内容 |
| 检索有摘录预算、图邻居或直证保留配额 | 摘录按预算填充；图邻居独立校验，直证配额从完整授权候选池选择 | 快照复用保留原检索约束 |

**图 7B · 三个实现对象的分工**

```mermaid
classDiagram
  class Dreaming {
    +projection_ready()
    +sweep()
    +process()
  }
  class ContextReader {
    +read_many()
  }
  class ResultRanker {
    +assemble()
    -_read_visible_prefix()
  }
  class AGFSContextFS {
    +read_node()
    +record_dreaming_review()
  }
  Dreaming --> AGFSContextFS : 写复核结果
  ContextReader --> AGFSContextFS : 取已提交节点
  ResultRanker --> ContextReader : 批读后复用
```

[worker](../../commit/dreaming.py) · [事实投影](../../retrieval/context_reader.py) · [结果组装](../../retrieval/result_ranker.py)

`read_many` 将同批请求按节点 URI 去重，多个 unit 从同一节点快照投影。`ResultRanker` 复用返回块完成有效性筛选与结果填充；仅有摘要预算时仍更新当前摘要与元数据，正文按摘录预算交付。授权别名读取复用现有 `read_authorized` 路径。

## 8. 可靠性、时延、扩展性与隔离

| 维度 | 实现及边界 | 核验方式 |
|---|---|---|
| 并发与恢复 | 分类在锁外；合并取同目录身份锁，重读双方修订和 owner，校验任务归属，先持久化计划，再发布代表项、归档来源和刷新索引。重投按已完成步骤续作 | 比对来源修订、别名、代表项来源与投影事件 |
| 读一致性 | 读已提交 AGFS 快照，节点状态、事实有效性与授权在同一次读取裁决。派生节点另核对原始依据。复核元数据可在相同内容修订上变化 | 同时检查返回文本、事实范围和结果顺序 |
| 负载 | 合并候选默认最多 8 个，目录扫描最多 4 页，带有效期节点在占用候选名额前过滤；提升与跨节点纠正按每页 32 个遍历同目录节点。组装按剩余名额分批回读 | 记录候选数、读次数、合并次数、后台积压和端到端 P95 |
| 访问隔离 | 节点 URI、account、owner 和来源归属共同限定读取与维护。恢复只接受所有者上下文 | 在独立 account、user 和 agent 下核对原文、来源和结果 |

**历史实测 A · 2026-11-21，OpenClaw CE，LoCoMo sample0，19 个来源、152 道题。** 两组使用 DeepSeek Flash、BGE-M3 和 openGauss + AGFS HTTP/localfs。19 个来源均归档，18 个来源在两组都完成语义写入。模型外耗时按请求墙钟扣除模型调用时段的并集，重叠时段只扣一次。

| 指标 | 原流程 | Dreaming，快照优化前 |
|---|---:|---:|
| 写入至后台结算，均值 / P95 | 44.05 / 73.44 s | 37.51 / 60.79 s |
| 写入模型外耗时，均值区间 | 5.87–6.12 s | 7.86–8.08 s |
| 写入窗口 LLM 次数 / 单次均值 | 191 / 2.76 s | 135 / 3.48 s |
| 写入窗口 Embedding 次数 / 单次均值 | 88 / 6.25 s | 72 / 4.36 s |
| 写入窗口 LLM 输入 / 输出 token | 1,131,197 / 102,457 | 506,092 / 102,396 |
| CE 召回，均值 / P95 | 696 / 1,058 ms | 1,145 / 1,982 ms |
| 召回模型外耗时，均值 | 630 ms | 1,076 ms |
| 召回 LLM / Embedding 次数 | 0 / 152 | 0 / 152 |
| 召回 Embedding 单次均值 | 65.8 ms | 68.5 ms |
| QA 判对数 / 准确率 | 143/152 · 94.08% | 143/152 · 94.08% |

**历史实测 B · 2026-11-21，固定同一批 15 个 LoCoMo 候选，只计结果组装。** 当时原实现先逐项读完整快照判断可见，再回读组装。`read_many` 返回的同一份快照同时用于判断与填充。每种实现单并发 10 次，四并发 40 次。

| 指标 | Dreaming 优化前 | 快照复用后 | 变化 |
|---|---:|---:|---:|
| 每请求 AGFS SDK read | 270 | 135 | −50.0% |
| 单并发组装均值 | 232.1 ms | 121.5 ms | −47.7% |
| 四并发组装均值 | 859.9 ms | 385.0 ms | −55.2% |
| 完整结果块摘要值 | 同一 SHA-256 | 同一 SHA-256 | 输出一致 |

**当前基线对比 · 2026-11-30。** 基于 `d7ee0f63`，在 openGauss + AGFS HTTP/localfs 中写入一个含两个 unit 的工具节点，再通过真实 `ContextReader` 组装两个命中。正文填充数分别为 0、2，两种请求均返回两个对应 unit。基线各读取节点 2 次，批快照路径各读取 1 次。该指标计 `ContextFS.read_node` 调用；历史表 B 计底层 AGFS SDK read。


## 9. 验收用例与结果

| 用例 | 输入与操作 | 验收结果 |
|---|---|---|
| T1 价值与拆分 | 保存带“请记住”的发布卡片，复核后读取每个条目 | 实测 high / explicit、0.80；每条事实可回溯来源 |
| T2 合并 | 同范围写入两条同义规律，再写入两张描述同一实体不同属性的卡片 | 实测代表 URI 可读、旧 URI 可解析、来源合并，互补卡片同时保留发布日期和负责人 |
| T3 时态 | 写苏州住址，再提交明确生效日的杭州住址。当前召回并用 I3 读取生效前日期 | 实测旧 / 新住址当前索引 0 / 1，历史返回苏州；混合卡片当前读只含有效条目 |
| T4 升降级 | 分别写入两个独立 event、两个独立 case；完成复核后撤回一份派生依据 | 实测生成 pattern 和 experience；撤回来源的派生 pattern 索引从 1 变为 0 |
| T5 退役恢复 | 在测试时钟推进低热窗口、冷期和宽限，再用 I4 恢复 | 实测同一节点索引可见数 1 → 0 → 1，恢复状态为 warm / active |
| T6 快照复用与合并后召回 | 同一工具节点取两个 unit；再实际写入两条来源独立的偏好，取得命中后让 worker 合并，用旧 URI 组装向量、图和场景结果 | 两个 unit 共用一次节点读取；三种召回各返回一个含完整互补事实的结果 |
| T7 存储连接与恢复 | 正常读取后停止独立 AGFS 测试进程，以同一请求读取，再重启原配置 | 向量、图及场景的断连请求传播 `AGFSClientError`；健康与恢复阶段均返回当前正文 |

能力与存储验证使用确定性测试向量。152 题 CE 使用 BGE-M3。单元回归入口为 `python -m pytest tests/unit/dreaming tests/unit/retrieval/test_result_visibility.py tests/unit/index/test_outbox_worker.py`。完整评测按[记忆评测教程](../testing/memory-evaluation-guide-zh.md)配置 OpenClaw 与独立身份。

## 10. 业界机制与取舍

| 系统 / 论文 | 后台产物 | 召回时如何干预 | oGMemory 取舍 |
|---|---|---|---|
| Claude Code Auto Memory | 维护项目记忆索引与主题文件 | 会话启动时载入 `MEMORY.md` 前 200 行或 25 KB，以先到者为准；按需读取细节 | 借鉴“整理结果可直接消费”；多租户当前事实通过授权节点读取。[Claude Code](https://code.claude.com/docs/en/memory#how-it-works) |
| Claude Managed Agents Dreams | 从记忆库与会话异步整理出独立输出库 | 调用方选用输出库，使整理结果影响后续会话 | 共享空间采用按节点提交和更新索引。[Dreams](https://platform.claude.com/docs/en/managed-agents/dreams) |
| Codex | 两阶段提取与整合；第二阶段按使用次数及最近使用筛选原料 | 启动时把有预算的摘要注入开发者指令，需要细节时再读记录 | 使用频次可服务后台整理；在线保留查询相关性排序。[后台选择](https://github.com/openai/codex/blob/main/codex-rs/memories/README.md#phase-2-global-consolidation) · [摘要注入](https://github.com/openai/codex/blob/main/codex-rs/ext/memories/src/prompts.rs) |
| OpenClaw Memory Core | 整理候选、提升长期条目并写入重要度 | 混合相关性 × 时间衰减 × 重要度，再按多样性重排 | 这是可独立评测的软降权方案；当前 oGMemory 先保证过期事实和退役节点的可见性。[Dreaming](https://docs.openclaw.ai/concepts/dreaming) · [排序公式](https://docs.openclaw.ai/concepts/memory-search#how-search-works) |
| Zep / Graphiti | 将旧事实的失效时间写入时态图 | 查询按有效时间筛选事实边 | oGMemory 在节点内保存事实有效区间，I3 按 URI 和日期读取。[Zep 论文](https://arxiv.org/abs/2501.13956) · [时间过滤](https://help.getzep.com/v4/searching-the-graph#datetime-filtering) |
| Hindsight | 将多个原始事实归纳为带来源的 observation | 可选优先归纳项，抑制已被覆盖的原始事实，再补入后续结果 | oGMemory 校验派生依据，保留原始来源。[Recall](https://hindsight.vectorize.io/1.0/developer/api/recall#prefer_observations) |
| LightMem | 将长期记忆更新移至离线阶段 | 检索消费已经整理的长期记忆 | 将跨节点模型判定移出在线召回，分开测写入、后台任务和检索成本。[LightMem 论文](https://arxiv.org/abs/2510.18866) |

资料核对日期 2026-11-30。
