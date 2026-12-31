# 存储抽象、缓存运行时与离线迁移设计

[架构设计总览](README_zh.md) · [文档中心](../README_zh.md)

本文描述 oGMemory 的 `ContextFS` 双存储抽象、AGFS 目录规范 v1（含节点写序、提交点与 `RepairJob` 恢复契约）、统一 `cache_runtime` 与 AGFS CacheFS 缓存设计，以及离线记忆迁移与目标备份恢复架构。

---

## 1. `ContextFS` 统一虚拟文件系统抽象

上层业务、检索、压缩与服务网关均面向统一的 `ctx://` URI 操作，底层通过 `ContextFS` 接口支持两种权威存储后端：

| 后端 | 实现类 | 适用特征 |
| --- | --- | --- |
| **SQL（`storage.backend: sql`）** | `SQLContextFS`（openGauss / PostgreSQL） | 支持多 Worker 与多实例水平扩展、事务一致性、数据库级 RLS 隔离与 `LISTEN/NOTIFY` 异步索引唤醒 |
| **AGFS（`storage.backend: agfs`）** | `AGFSContextFS`（Native C 共享库 / HTTP `:1833`） | 直观的文件树目录布局，支持 LocalFS / S3FS / SQLFS 挂载、Dreaming 后台整理与可选 CacheFS 读缓存加速 |

### URI 到物理路径映射与多租户隔离

```text
ctx://{account}/users/{user}/memories/{category}/{slug}
  → /accounts/{account}/users/{user}/memories/{category}/{slug}/

ctx://{account}/agents/{agent}/memories/{category}/{slug}
  → /accounts/{account}/agents/{agent}/memories/{category}/{slug}/

ctx://{account}/agents/{agent}/skills/{skill_name}
  → /accounts/{account}/agents/{agent}/skills/{skill_name}/
```

- 顶层路径强制按 `/accounts/{account}/` 物理隔离；所有读写、列举操作均校验 `RequestContext.account_id == account`，跨租户访问直接拒绝。

SQL Outbox 工作者每批按租户轮转取任务，并保留同一资源内的事件顺序。`index.per_tenant_cap` 或 `OGMEM_OUTBOX_PER_TENANT_CAP` 设置每租户每批的上限，默认 4。`OGMEM_TENANT_SCOPE` 支持 `all`、`allow:租户列表` 和 `deny:租户列表`，列表以逗号分隔。

OpenAI 文本嵌入和 JSON 响应的本地缓存按租户分区。混合租户的嵌入批次使用每条输入的租户标识。

---

## 2. AGFS 目录规范 v1 与原子写序契约

每个 `ContextNode` 在 AGFS 中对应一个目录，包含 L2 正文、L0/L1 摘要、关系边、节点元数据与 Outbox 事件目录：

```text
/accounts/{account}/users/{user}/memories/{category}/{slug}/
├── content.md          # L2：完整原文（Markdown）
├── .relations.json     # 出边关系列表（JSON Array）
├── .abstract.md        # L0：≤100 字符摘要（供向量/词法召回）
├── .overview.md        # L1：结构化概览
├── .meta.json          # 元数据与 NodeStatus
└── .outbox/            # 待投影 Outbox 事件
    ├── {event_id}.json
    └── dlq/            # 超最大重试死信队列
```

### `.meta.json` 与 `NodeStatus` 状态机

```json
{
  "uri": "ctx://acme/users/alice/memories/profile",
  "context_type": "MEMORY",
  "category": "profile",
  "level": 3,
  "owner_space": "user:alice",
  "status": "ACTIVE",
  "created_at": "2026-01-15T10:00:00Z",
  "updated_at": "2026-01-15T11:30:00Z",
  "version": 3,
  "tags": ["user-profile", "verified"]
}
```

| `status` | 含义 | 检索可见 |
| --- | --- | :---: |
| `PENDING` | 写入尚未完成（步骤 ①–③ 已落盘，步骤 ④ 未提交） | 否 |
| `ACTIVE` | 正式路径下的节点可读，索引异步更新 | 索引更新后 |
| `BROKEN` | `RepairJob` 检测到残缺损坏，需人工介入 | 否 |

> **可见性不变式**：`ContextFS.exists()` 仅在 `.meta.json` 存在且 `status == "ACTIVE"` 时返回 `True`；`PENDING` 与 `BROKEN` 节点不对上层暴露。

### 节点写序、提交点与 `RepairJob` 恢复分支

写入必须严格遵守以下顺序（`index/repair_job.py` 与 `tests/contract/test_agfs_write_order.py` 依赖该契约）：

```text
Step ①: 写 content.md（体积最大，最先落盘）
   ↓
Step ②: 写 .relations.json
   ↓
Step ③: 写 .abstract.md + .overview.md（可并行）
   ↓
Step ④: 写 .meta.json（status=ACTIVE）
```

对于无 `write_operation_id`、未要求严格登记的普通 AGFS 记忆写入，提交点取决于操作类型。

- **新建**（`_expected_version == 0`）在暂存目录中完成四步写入，再写入 `.outbox/{event_id}.json`。启用词法跟踪时，在移动目录前登记词法队列条目，防止过早报告索引就绪。只有将暂存目录移动到正式路径后，正文和待处理事件才同时可见。暂存目录内的 `ACTIVE` 不能证明新建已提交。
- **合并**通过原子替换正式路径的 `.meta.json` 提交新版本，随后登记索引事件。遇到明确可重试的暂时故障时，仅在请求未过期时使用原事件 ID 最多补偿一次。

普通新建事件用 `payload.staged_memory_create` 标记。暂存节点的 `.meta.json` 保存原事件 ID（`_memory_create_event_id`），后续版本合并保留该值。节点事件缺失时，词法对账在 URI 租约内核对正式节点的创建事件 ID，仅匹配时补登记。这样即使索引记录为空，或同一 URI 重建时沿用相同的创建时间，也不会重放上一次新建的事件。旧条目仍按 `staged_memory_created_at` 或旧索引记录核对。

下表描述 `RepairJob` 对正式节点目录的处理。

| 故障中断点 | `RepairJob` 检测条件 | 自动恢复动作 |
| --- | --- | --- |
| 步骤 ① 之前 | 无 `.meta.json` 且无 `content.md` | 跳过（`skipped`，步骤 ① 未完成），不写磁盘，不补发 Outbox 事件 |
| 步骤 ① 后、③ 完成前 | 无 `.meta.json`，存在 `content.md`，但 `.relations.json` / `.abstract.md` / `.overview.md` 存在缺失（如仅有正文或正文与关系文件） | 写入 `status=PENDING` 的 `.meta.json`（`marked_pending`），节点保持 `PENDING` 等待写入管线续写，**不标记 `ACTIVE`，也不补发 Outbox 事件** |
| 步骤 ③ 后、④ 前（无 `.meta.json`） | 无 `.meta.json`，且步骤 ①–③ 全部 4 个文件（`content.md`、`.relations.json`、`.abstract.md`、`.overview.md`）均齐全 | 重建 `status=ACTIVE` 的 `.meta.json`（`repaired`），并补发 `UPSERT_CONTEXT` Outbox 事件 |
| 步骤 ③ 后、④ 前（已有 `PENDING` `.meta.json`） | `.meta.json` 为 `PENDING` 且全部 5 个必选文件齐全 / 存在必选文件缺失 | 文件齐全时改写 `.meta.json` 为 `ACTIVE`（`activated`）并补发 `UPSERT_CONTEXT` Outbox 事件；存在必选文件缺失时改写 `.meta.json` 为 `BROKEN`（`marked_broken`）并记录告警，不补发 Outbox 事件 |
| `.meta.json` 元数据异常 | `.meta.json` 存在但内容为空/不可读、含非法 JSON 或未知 `status` | **仅返回 `marked_broken` 报告并记录错误告警，不改写磁盘上的 `.meta.json`**，不补发 Outbox 事件 |
| 步骤 ④ 之后 / 豁免节点 | `.meta.json` 为 `ACTIVE` / `ARCHIVED` / `BROKEN`，或存在 `.delete_tombstone.json`、`indexing_disabled: true`、`/memories/tool_outputs/` 路径 | 正常跳过（`skipped` / `already_broken`），不写磁盘，不补发 Outbox 事件 |

---

## 3. 统一 `cache_runtime` 与 AGFS CacheFS 设计

`cache_runtime/`（Go 模块）为 AGFS 提供可插拔、低耦合的缓存基础设施，AGFS 通过 `pkg/cachefs` 包装单写者挂载（LocalFS / S3FS / SQLite 版 SQLFS）：

```mermaid
flowchart LR
    Client["Python HTTP / Native 客户端"] --> AGFS["AGFS MountableFS"]
    AGFS --> CFS["CacheFS Wrapper<br/>(Epoch · Singleflight · Bypass)"]
    CFS -->|"Miss / Write / Bypass"| Backend["LocalFS / S3FS / SQLFS"]
    CFS -->|"Get / Set / Del"| RT["cache_runtime (Go)"]
    RT --> Redis["RedisProvider<br/>(GETRANGE/GET/SET/DEL/PING)"]
    RT --> Dyn["DynamicProvider<br/>(C ABI v1 .so/.dylib)"]
```

### 核心一致性机制

- **Epoch 版本隔离**：每次挂载、写流关闭或故障恢复后递增挂载 `epoch` 并拼入缓存键前缀（含 `namespace`），旧键自然按 TTL 过期，无需执行 `FLUSHDB`。
- **细粒度 Bypass 规则**：
  - 锁文件、lease/claim 协调文件与自定义 `bypass_prefixes` 强制直连后端（其写删操作仍使父目录缓存失效）。
  - 存在打开的可写流/句柄期间整挂载 bypass，关闭成功后切换新 `epoch` 恢复缓存；若关闭结果不确定则维持 bypass 直至重挂。
  - 显式 `fresh=true` 目录读直接回源；检测到两个 LocalFS 挂载可能通过软/硬链接重叠写入时自动停用 LocalFS 缓存。
- **单请求保护与故障退避**：默认仅缓存整文件读 `Read(0, -1)`（单文件上限 16 MiB）与原始 `ReadDir`（上限 65,536 项 / 32 MiB），受 `command_timeout_ms` 与 `max_inflight` 保护；后端不可用时回退权威存储并每秒有界探测，恢复后切新 `epoch`。
- **DynamicProvider C ABI v1**：通过 `cache_runtime/include/cache_provider_v1.h` 约定的 `OV_CACHE_PROVIDER_EXPORT_ENTRY` 加载外部动态库（fail-closed）；调用超时不强行卸载在途库，防止野指针崩溃。运维接入见 [Redis 与 DynamicProvider 接入指南](../integrations/backends/cachefs-redis.md)。
- **Native 客户端独立装配**：`NativeAGFSClient` 从 `agfs.native_config` 读取配置，在 `cachefs.enabled: true` 或 `pathlock.backend: cache` 时于 mount 前调用 `AGFS_ConfigureCache` 自动装配，两者独立启用；仅启用 CacheFS 不要求 `AGFS_PathLock` 符号且不启用缓存锁。同进程相同配置的客户端复用首次装配，显式冲突配置直接报错，未声明 `cache`/`cachefs`/`pathlock` 的普通客户端不重配置或关闭已有进程级缓存。

### 3.1 可选缓存路径锁（PathLock Cache Backend）

当 `ogmem.yaml`（`pathlock.backend: cache` 或 `OGMEM_PATHLOCK_BACKEND=cache`）与 AGFS 配置（`pathlock.backend: cache`、`namespace`、`lease_ms: 1000–300000`）均启用时，`AGFSContextFS.resource_mutation_lock` 及其复用者（session recovery、tool output、memory identity、outbox processing）通过 `cache_runtime` 协调锁状态（节点 update-lock、workspace binding mutex、SQL advisory lock 保持原有协议）。启动时由 `MountableFS.ConfigureCacheConsumers` 校验并统一装配，与 CacheFS 共享同一 AGFS 进程内的 Runtime 与连接池（不依赖启用 CacheFS）。

- **版本化原子程序**：
  - `ogmemory.pathlock.exact.v1`：支持 `probe` / `acquire` / `activate` / `owned` / `refresh` / `release`，执行 exact 路径互斥；锁 key 独立于 CacheFS key/epoch。
  - `ogmemory.pathlock.refresh_batch.v1`：单批最多 64 条同 `account`、`mount_prefix` 与租期的独立 owner 续租，按 UTF-8 JSON 报文上限 **15,000 字节**自动拆批并按序返回逐项状态（`pending` / `acquired` / `lost` / `error`），坏记录不影响其他路径。
- **状态机与恢复链**：`acquire` 先预留 `pending` 租约并立即注册续租（`timeout_seconds=0` 保持立即尝试一次的非阻塞语义）；接管过期 owner 时先清理其 token 绑定发布源与 AGFS 暂存目录再 `activate`。记录不设 Redis TTL，过期仅失去所有权而保留 `retired` 恢复链供下一任接续清理（连续未完成恢复超 64 任时 fail-closed）；任何网络错误或超时均视为所有权未确认，绝不自动回退文件锁。
- **共享批量续租调度**：Python 每进程按 AGFS authority 维护共享调度线程（每 authority 最多 4 个并行在途批次，无界队列禁止），以“派发开始时间 + 1/3 租期”排程，续租预算取 `min(剩余有效期, 租期/3)` 并同步透传至 HTTP 与 Go consumer `timeout_ms`；晚到响应不恢复本地所有权，进程 `fork` 后自动清空调度器。
- **后端持久与脚本契约**：Redis 仅支持 standalone 并强制启动校验 `maxmemory-policy=noeviction`、`appendonly=yes`、`appendfsync=always`，通过 `EVALSHA`（仅在明确 `NOSCRIPT` 时回退 `EVAL`）执行内置脚本；DynamicProvider 复用 v1 ABI `execute_script` 槽位（返回 ≤ 8192 字节 JSON 标量，须通过 `probe` 能力校验）。

### 3.2 Redis 批读与 CacheFS 观测

公共 Runtime 的 `MGet` 可选择 Provider 的批读能力。Redis 使用 GET 流水线保留空值、miss、输入顺序、重复项及 WRONGTYPE 错误；每个 pipeline 最多 1024 个 key，GET 请求的 RESP 编码总量最多 1 MiB，所有批次共享原调用的总 deadline 和关闭所有权。单键编码超过预算时沿用单次 Get；按 key 顺序保留已收到的错误，后续断连不能覆盖先前已确认的 WRONGTYPE，失败不返回部分结果，也不重试整批。其他 Provider 保留顺序回退，不承诺原子快照。当前 CacheFS 不调用 MGet，该优化不代表文件读路径提速。

CacheFS 沿用 HTTP/native 的 CacheStats JSON，增加低基数 bypass 原因、读/变更锁获取耗时和完整文件/目录回源耗时，不增加生产逐请求日志。计数始终采集，`observe_timing` 默认 false，只有显式启用才读取时钟和更新 Ns；`TimingEnabled` 区分未采集与零耗时。配置和字段含义见 [Redis 与 DynamicProvider 接入指南](../integrations/backends/cachefs-redis.md)。

CacheFS 继续使用每挂载的操作读写锁保证失效顺序，写操作会等待同挂载的在途回源；保留现有 writer bypass、LocalFS 别名保护策略，不增加目录预取。真实远端 backend 和业务端到端性能仍需各自验收。

---

## 4. 离线记忆迁移与目标备份恢复架构

离线迁移（`ogmem migration`）在维护窗口内实现 AGFS 与 SQL 之间的四向实例级全量迁移（AGFS→AGFS、AGFS→SQL、SQL→AGFS、SQL→SQL），流程为：**导出逻辑数据 → 传输迁移包 → 空目标预检与恢复 → 重建目标索引 → 回读对账**。

### 4.1 迁移包格式（USTAR v1）

单个 `gzip` 压缩的 USTAR 归档包（UID/GID 0、空属主名，单成员 < 8 GiB），严禁 PAX / GNU 长名 / 稀疏文件与尾随脏数据：

| 成员 | 内容 |
| --- | --- |
| `manifest.json` | 格式版本、软件版本、非敏感来源描述（Embedding/存储/向量类型与维度，不含凭据/DSN）、文件清单与摘要 |
| `entities/*.jsonl` | 规范化的记忆节点（含已归档）、关系边与历史会话归档（剔除会话窗口、队列、锁、回执等运行态） |
| `blobs/sha256/*` | 操作员白名单目录内的本地附件，按 SHA-256 去重存储 |

### 4.2 维护协调与状态机

维护协调组件以工作区 SQLite 跟踪维护任务、在途操作与参与进程（`Participant`）：

```text
导出：空闲 → 暂停并排空内容写入 (content_scope) → 固定快照 → 开放写入（普通读与运行态写不中断）
导入：空闲 → 排空读写并暂停全部参与者 → 执行导入或恢复 → 全部参与者刷新确认 → 开放读写
```

- 进程异常退出后，清理其纯读许可但保留未确认的写许可（`mark_write_uncertain()`），防止带脏数据放行。

### 4.3 目标备份与恢复契约

目标排空后在 `execution_lock()` 内先落盘同级暂存备份并登记清单摘要，支持中断接管与安全回滚：

- **SQL 备份（COPY 格式 v3）**：绑定集群标识、连接端点与表身份，固定日期/时区/浮点精度并仅保存显式选定表行（含向量表物理列与序列状态）。
- **Chroma 备份（格式 v2）**：记录原始文档、物理 URI 与元数据可回放性标记；预检拒绝旧格式 SQL/Chroma 备份。
- **AGFS 与本地附件恢复**：
  - Linux `localfs` 校验恢复根目录父级真实路径与文件身份，拒绝 `setuid` / `setgid` / `sticky` 特殊权限位，先写文件再自底向上恢复并核验目录权限。
  - AGFS HTTP 恢复单文件上限 **8 MiB**；Native AGFS 支持分块写入。
- **中断接管**：恢复中断后目标维持维护隔离；接管进程在同一 `execution_lock()` 内核对本次维护轮次唯一标识与备份清单摘要（不同维护轮次的同 ID 备份不可互换），全组件预检通过后可从既有备份重新执行恢复。操作步骤见 [记忆导入导出操作说明](../deployment/memory-migration.md)。
