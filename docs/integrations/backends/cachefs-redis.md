# Redis 与 DynamicProvider（AGFS CacheFS）接入指南

[外部集成总览](../README_zh.md) · [数据库与外部后端](README_zh.md) · [English](cachefs-redis_en.md) | 中文

AGFS CacheFS 是基于统一 `cache_runtime` 的可选只读缓存层（默认关闭），通过 **Redis** 或遵循 C ABI v1 的 **DynamicProvider** 动态库为单写者 AGFS 挂载（LocalFS、S3FS、SQLite 版 SQLFS）提供文件与目录读加速。

---

## 1. 适用前提与一致性约束

- **单写者约束**：目标挂载必须由**单个 AGFS 服务实例独占写入**；多个 Python HTTP 客户端可共享该 AGFS 服务，但不可另起嵌入式 AGFS 或绕过服务直接修改底层存储目录。
- **自动 Bypass 保护**：锁文件、lease/claim 协调文件、可写流存续期以及显式 `fresh=true` 的目录读取均自动回源；Redis 故障时自动退回真实后端读取，恢复探测通过后通过新 epoch 恢复缓存，无需执行 `FLUSHDB`。
- **S3FS / SQLFS 内部缓存**：被 CacheFS 包装时自动关闭插件自带内存缓存，避免双层过期视图。

---

## 2. 接入 Redis 后端

在传给 `agfs-server -c` 的配置文件（完整模板见 [`config/agfs/config.reference.yaml`](../../../config/agfs/config.reference.yaml)）中增加 `cache` 与 `cachefs` 配置段（保留原有 `server` 与 `plugins`）：

```yaml
cache:
  provider: redis
  command_timeout_ms: 50
  max_inflight: 32
  params:
    mode: standalone
    endpoints: ["redis://127.0.0.1:6379"]
    pool_size: 32
    connect_timeout_ms: 1000
    # password_env: OGMEM_CACHE_REDIS_PASSWORD

cachefs:
  enabled: true
  observe_timing: false
  namespace: ogmemory-prod
  mounts: [/local]
  max_file_size_bytes: 1048576     # 上限 16 MiB
  max_dir_entries: 4096            # 上限 65536
  max_dir_encoded_bytes: 4194304   # 上限 32 MiB
  file_ttl_seconds: 300            # 上限 86400
  dir_ttl_seconds: 30              # 上限 86400
  traversal_mode: backend          # backend / cached_traversal
  bypass_prefixes: []
```

### Redis 安全与 ACL 权限

- 缓存值包含文件原文，跨主机连接必须使用 `rediss://` 并按租户或环境使用独立的 `namespace`。
- 若启用 Redis ACL，缓存账号仅需在专用 key 空间内拥有 `GETRANGE`、`GET`、`SET`、`DEL`、`PING` 权限（读取使用有界 `GETRANGE`）。

---

## 3. 接入自定义 DynamicProvider（C ABI v1）

将 `cache` 配置段替换为 `dynamic`：

```yaml
cache:
  provider: dynamic
  command_timeout_ms: 50
  max_inflight: 32
  params:
    library: /opt/ogmem/providers/libcache_adapter.so
    endpoint: 127.0.0.1:31501
```

适配器要求：
- 严格遵循 `cache_runtime/include/cache_provider_v1.h`，通过 `OV_CACHE_PROVIDER_EXPORT_ENTRY` 导出 v1 入口并实现 `create` / `ping` / `close` / `get` / `set` / `del`。
- `library` 之外的 `params` 键值对原样传给 `create`；回调必须线程安全并使用宿主分配器返回内存，且不得在适配器内再嵌入 Go `c-shared` 运行时。
- 动态库加载、ABI 校验或 `create` 失败时服务拒绝启动（fail-closed）；仅加载可信动态库。

---

## 4. 构建与原生绑定调用

从仓库根目录构建 `agfs-server` 或原生共享库（`agfs/go.mod` 通过 `replace ../cache_runtime` 引用相邻目录）：

```bash
go -C agfs build -o /tmp/agfs-server ./cmd/server
go -C agfs build -buildmode=c-shared -o /tmp/libagfsbinding.so ./cmd/pybinding
```

- **HTTP 客户端**直接连接已启用 CacheFS 的 `agfs-server`，无需额外加载动态库。
- **Native 绑定调用方**在任何 mount 前调用 `AGFS_ConfigureCache(config_json)`（顶层含 `cache`、`cachefs`、`pathlock`），通过 `AGFS_CacheStats()` 获取统计 JSON，进程退出前由唯一 owner 调用 `AGFS_Shutdown()`；返回字符串由 `AGFS_FreeString` 释放。
- **oGMemory Native 客户端自动装配**：从 `agfs.native_config` 读取配置，在 `cachefs.enabled: true` 或 `pathlock.backend: cache` 时于 mount 前自动完成装配，两者相互独立。仅启用 CacheFS 时不要求 `AGFS_PathLock` 符号，也不会启用缓存锁；相同配置的多个客户端复用首次装配，显式冲突配置直接报错；未声明 `cache`、`cachefs`、`pathlock` 的普通客户端既不会重配置已有消费者，也不代表关闭进程级缓存。

---

## 5. 监控与无损回滚

查看按挂载聚合的实时统计（`Hits`、`Misses`、`Bypasses`、`Failures`、`Fills`、`Coalesced`、`Epochs`）：

```bash
curl -fsS http://127.0.0.1:1833/api/v1/cachefs/stats
```

新增的聚合观测沿用该 HTTP/native JSON 入口，不记录路径、租户或文件原文：

| 字段 | 含义 |
| --- | --- |
| `TimingEnabled` | 是否启用耗时采集；默认 false，此时 Ns 字段为零，不表示没有锁等待或回源耗时 |
| `BypassWriterActive` | 可写 stream/handle 存续期间的整挂载 bypass |
| `BypassDisabled` | 已停用缓存，例如多个 LocalFS 挂载造成的保守停用 |
| `BypassUnavailable` | Provider 故障或写入结果不确定期间的 bypass |
| `BypassPolicyMandatory` / `BypassPolicyDefault` / `BypassUser` | 两类内置策略、用户规则或显式 fresh 目录读取 |
| `BypassIneligible` | 路径、能力、别名或 in-flight 容量不满足准入 |
| `ReadLockCalls` / `ReadLockWaitNs` | Read、ReadDir、ReadDirFresh 的操作锁尝试次数与累计获取耗时，包含范围读 |
| `MutationLockCalls` / `MutationLockWaitNs` | 变更及 writer/handle 激活的操作锁尝试次数与累计获取耗时 |
| `BackendReadCalls` / `BackendReadNs` | 完整文件及目录的实际回源次数与累计耗时，包含错误、fresh 读取及不能共享的 follower 回源；不含范围读、Stat 和流内容读取 |

各 bypass 原因互斥，优先级为停用、活跃 writer、故障状态、路径准入、策略、能力/别名及容量限制，合计对应既有 `Bypasses`。超限对象读后未回填、范围读和 Stat 等沿用原计数语义，并非都计作一次 bypass。计数始终采集；需要耗时诊断时在 AGFS 配置设置 `cachefs.observe_timing: true` 并重启，`TimingEnabled=true` 后才采集 `Ns`。`Ns` 为单调时钟纳秒累计值，包含锁获取自身的开销；排空调用后可对计数做差分计算均值，不能从累计值推导 p95/p99。计数分别原子读取，快照不是一个事务；关闭和恢复线程的内部锁不计入这些锁指标。

**回滚方式**：将 `cachefs.enabled` 设为 `false` 并重启 AGFS 服务即可关闭缓存。持久化数据格式完全不变，无需清空共享 Redis。

---

## 6. 可选缓存路径锁（`pathlock.backend: cache`）

AGFS 业务路径锁（`resource_mutation_lock` 及其复用者）默认使用文件锁（`filesystem`），也可独立于 CacheFS 启用基于 `cache_runtime` 的路径锁后端（HTTP 经 `/api/v1/pathlocks` 调用，Native 复用 `libagfsbinding`）：

1. 在 `config/ogmem.yaml` 中配置 `pathlock.backend: cache`（或环境变量 `OGMEM_PATHLOCK_BACKEND=cache`）。
2. 在 AGFS 配置文件（`config/agfs/config.reference.yaml`）中增加 `pathlock` 段（复用同一 `cache` 段与连接池）：

```yaml
pathlock:
  backend: cache
  namespace: ogmemory-prod   # 部署独占，仅限字母/数字/下划线/连字符
  lease_ms: 60000            # 默认 60000，允许范围 1000–300000
```

- **Redis 持久化硬要求**：仅支持 standalone 模式；启动时强制校验 `maxmemory-policy=noeviction`、`appendonly=yes`、`appendfsync=always`，不可复用可淘汰、无持久化的纯缓存实例。
- **DynamicProvider 要求**：须实现 v1 ABI `execute_script` 槽位及 `ogmemory.pathlock.exact.v1` / `ogmemory.pathlock.refresh_batch.v1` 原子契约并通过启动 `probe`。
- **统一切换约束**：同一存储的全部业务写者必须使用相同的 `backend`、`namespace` 与协调实例；切换前须停写并排空所有写者，禁止混合使用文件锁与缓存锁。

详细协议、批量续租调度与恢复机制见 [存储抽象、缓存运行时与离线迁移设计](../../architecture/storage-and-cache.md)。
