# CacheFS 使用与验证

CacheFS 默认关闭。适用于由一个 AGFS 实例独占写入的 LocalFS、S3FS、SQLite 版 SQLFS 挂载；多个 Python HTTP 客户端可共享该 AGFS 服务。所有修改必须经过该服务，不能另起 embedded AGFS 或直接修改同一存储。程序拒绝已识别的重叠存储别名。两个 LocalFS 挂载可能通过符号链接或硬链接写入同一对象，共存时该 AGFS 实例的 LocalFS 缓存会停止使用，直至重建实例。MySQL/TiDB 版 SQLFS 保留现有直连用法，启用 CacheFS 前需要验证数据库排序规则。

## 启用

在实际传给 `agfs-server -c` 的配置文件中加入以下内容，同时保留原有 `server` 和 `plugins`：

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
  namespace: ogmemory-dev
  mounts: [/local]
  max_file_size_bytes: 1048576
  max_dir_entries: 4096
  max_dir_encoded_bytes: 4194304
  file_ttl_seconds: 300
  dir_ttl_seconds: 30
  traversal_mode: backend
  bypass_prefixes: []
```

配置完整示例位于 `config/agfs/config.reference.yaml`。独立 AGFS 读取自己的配置；本次尚未增加 Python `ogmem.yaml` 的 cache 配置自动渲染。未开启 CacheFS 时不会创建缓存连接池。

`namespace` 用于部署隔离，`mounts` 是 AGFS 绝对挂载路径。每次挂载及故障恢复都会生成新 epoch，旧 key 等待 TTL 回收，无需 FLUSHDB。单文件配置上限 16 MiB，目录编码上限 32 MiB / 65536 项，TTL 最大 86400 秒。默认只缓存完整文件 `Read(0,-1)` 与原始 ReadDir；Stat、范围读取和流式读取保持回源。`cached_traversal` 会关闭本地 ripgrep 快速路径，使普通遍历经过包装 FS，尚未实现批量预取。

锁、lease/claim 等协调文件和默认不缓存的暂存/工作状态直接 bypass，其余对象按通用大小和操作条件缓存。自定义 bypass 只能追加，使用 AGFS 绝对路径和分量边界。bypass 对象的修改仍使相关目录失效。可写 stream/handle 存续期间整个挂载 bypass，关闭成功后通过新 epoch 恢复缓存。若关闭报错且写入结果不确定，挂载继续回源，排空资源后可卸载重挂。

S3FS/SQLFS 被包装时自动关闭插件内部缓存。Redis 不可用时返回真实 backend 结果，进入 bypass；每秒有界探测成功后换 epoch 恢复。DynamicProvider 在成功创建实例后适用相同恢复流程，动态库加载/ABI/create 失败则拒绝启动。

显式请求 `fresh=true` 的目录读取直接回源。创建 workspace 注册锁和锁数据库期间，受影响的挂载暂时回源，会话关闭后切换 epoch。SQLite SQLFS 继续使用原有路径匹配规则，遇到匹配范围不确定的递归变更时切换整个挂载的 epoch。

Redis CacheFS 读取使用有长度上限的 `GETRANGE`。若配置 Redis ACL，缓存账号要有专用 key 范围的 `GETRANGE`、`GET`、`SET`、`DEL`、`PING` 权限。缓存值包含文件原文，跨主机连接应使用受信任的 `rediss://` 服务，并按业务信任边界隔离缓存访问权限。namespace 用于键空间区分。

## DynamicProvider

将 `cache` 替换为：

```yaml
cache:
  provider: dynamic
  command_timeout_ms: 50
  max_inflight: 32
  params:
    library: /opt/ogmem/providers/libcache_adapter.so
    endpoint: 127.0.0.1:31501
```

adapter 必须遵循 `cache_runtime/include/cache_provider_v1.h`，通过 `OV_CACHE_PROVIDER_EXPORT_ENTRY` 导出 v1 兼容入口，并实现 create/ping/close/get/set/del。library 之外的 params 原样传给 create。回调必须支持并发，返回内存使用 host allocator；基础 KV 的成功写删需对后续读取可见。首版不调用可选原子程序或列表/集合接口，不提供专门的 Yuanrong/Mooncake Provider。

只加载可信 native adapter；ABI 校验无法隔离任意 C 代码崩溃。adapter 自身不得再嵌入 Go c-shared runtime。调用超时不会强行终止 native 回调；在途槽位和库保持存活直到回调结束，避免卸载仍在执行的代码。

## 构建与 native 使用

以下命令从仓库根目录执行，使用满足依赖要求的 Go 工具链和 C 编译器（已验证 Go 1.25.4）：

```sh
go -C agfs build -o /tmp/agfs-server ./cmd/server
go -C agfs build -buildmode=c-shared -o /tmp/libagfsbinding.so ./cmd/pybinding
```

macOS 可将输出命名为 `libagfsbinding.dylib`。`agfs/go.mod` 使用 `replace ../cache_runtime`，构建时必须包含两个相邻目录；两个主 Dockerfile 已包含该目录。

HTTP pyagfs 调用方不需要加载动态库。native 调用方继续使用同一份 `libagfsbinding`，在任何 mount 前调用 `AGFS_ConfigureCache(config_json)`，JSON 顶层为上述 `cache` 与 `cachefs`。成功返回 NULL，失败返回需用 `AGFS_FreeString` 释放的错误字符串。`AGFS_CacheStats()` 返回同样需释放的 JSON。进程 owner 最后调用 `AGFS_Shutdown()`，返回值约定与 ConfigureCache 相同；不在单个 client 释放时关闭共享 Runtime。

oGMemory 的 native 客户端从 `agfs.native_config` 读取这些配置，在 `cachefs.enabled: true` 或 `pathlock.backend: cache` 时自动于 mount 前装配；两者独立启用。仅启用 CacheFS 不要求 `AGFS_PathLock` 符号，也不启用缓存锁；相同配置的多个客户端复用首次装配，显式冲突配置报错。不声明 `cache`、`cachefs`、`pathlock` 的普通客户端不重配置已有消费者，也不表示关闭进程级缓存。

本次没有交付独立 `libogmemory_cache_runtime`，也没有实现 Python 公共 KV 薄绑定。公共 Go Runtime 可直接导入，应用使用 `UseCache` 注入时保留其关闭所有权。

## 观察与回滚

```sh
curl http://127.0.0.1:1833/api/v1/cachefs/stats
```

按 mount 返回 Hits、Misses、Bypasses、Failures、Fills、Coalesced、Epochs。连续读取同一普通小文件应增加 Hits；锁文件应增加 Bypasses；故障时 Failures/Epochs 增加，恢复后可重新命中。这些计数不等同于延迟或性能验收结果。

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

将 `cachefs.enabled` 改回 false 后重启 AGFS 即回滚。持久化格式不变，不清空共享 Redis；若有其他 Go consumer，共享 Runtime 仍由其应用 owner 管理。

## 性能工具与组件实验记录（2026-11-30）

以下原始数据尚未发布到团队可访问的持久制品库，当前仅能定位实验服务器的临时留存目录；这些数值暂不作为可复核的回归验收基线。共享归档补齐后，才能按逐请求数据复核分位数及运行配置。

本轮使用独立实验驱动，通过实际 MountableFS/LocalFS 和 Redis 运行文件、目录、writer、挂载拓扑及公共 KV 批读场景，不经过 HTTP、MemoryService 或模型。驱动源码暂不纳入仓库。实验只使用新建临时目录和独占 namespace，不执行 FLUSHDB；公共 KV 测试键按自己的前缀删除，CacheFS 键按 TTL 回收。

输出包括 `run_config.json`、`request_events.jsonl` 和 `summary.json`。逐请求行携带唯一 `request_id`、API 耗时、Runtime/后端调用耗时及未归因余量；校验返回内容、实际回源次数与 Provider 错误。实验分别关闭和开启 CacheFS 聚合 Ns，驱动的逐请求 trace 始终记录。公共 MGet 不伪造内部 stage，其内部耗时全部标记为未归因。原始结果保留失败请求；一旦错误或预期回源次数不符，该轮不作为成功基准。

本次在 openGauss237（Linux arm64、Go 1.24.2、256 CPU，共享主机）使用真实 Redis Unix socket，比较 `573863d0` 与本次修改。同一驱动比较旧版、新版默认计数（timing off）、新版开启计时三种模式；三轮顺序为旧→off→on、on→旧→off、off→on→旧，`GOMAXPROCS=4`。每轮每个普通场景 500 次，先预热 20 次。慢读为每轮 50 对并发读写，其余为单请求串行；文件 4 KiB，目录 129 项。这里的 cold 只指 CacheFS 被写入失效，未清空 OS page cache。

73,800 个请求全部成功，无重复 ID、负的归因余量或父子耗时不匹配。55,800 个文件/目录请求有 Runtime/后端分解，18,000 个 MGet 请求只有公共 API 耗时。进程 CPU、分配、RSS 和 PMU 原始数据同时保留；CPU/内存包含驱动与造冷写入，RSS 是进程生命周期高水位，同一并发读写阶段的资源数据不重复相加。

### 公共 Runtime 批读

RedisProvider 对多个 key 使用流水线发送 GET，单 key 直接调用 Get，减少逐 key 等待响应的往返；四 key 契约测试观察到网络 Write 从 4 次变为 1 次。大批次可能分多次 socket Write，不承诺任意批次只有一次 Write。选择 GET 流水线是为了保留错误类型 key 的报错，原生 Redis MGET 会把它当作空值。其他 Provider 仍按同一个总 deadline 顺序回退，没有增加连接池、受控并发回退或 Dynamic ABI。

Redis 批读按输入顺序拆分，每个 pipeline 最多 1024 个 key，GET 请求的 RESP 编码总量最多 1 MiB；所有批次共享原调用的总 deadline。单键编码已超过该预算时沿用单次 Get，不新增 key 大小限制。逐命令按 key 顺序保留已收到的错误，后续断连不能覆盖先前已确认的 WRONGTYPE；失败不返回部分结果，也不重试整批。

以下为每种模式三轮共 1,500 个请求的分位数，新版使用默认 timing off；单位均为微秒，每个 key 的值为 128 B：

| key 数 | 旧 p50 / p95 / p99 | 新 p50 / p95 / p99 | p50 变化 |
| --- | --- | --- | --- |
| 1 | 65.585 / 81.627 / 100.018 | 60.135 / 81.067 / 94.537 | 降低 8.3% |
| 8 | 314.014 / 393.360 / 460.254 | 84.607 / 107.998 / 145.161 | 降低 73.1% |
| 32 | 1064.750 / 1361.343 / 1556.327 | 114.598 / 161.402 / 288.762 | 降低 89.2% |
| 128 | 3628.102 / 5147.866 / 5932.275 | 255.089 / 349.686 / 671.191 | 降低 93.0% |

单 key 没有批处理收益；另三轮同一新版在 timing on 模式下测得 76.776µs，尽管该标志不参与独立 KV 调用，也出现了明显波动，因此不据此宣称单 key 加速。多 key 的提升在三轮中均可观察到。

这只证明公共 Go KV 批读的收益。当前 CacheFS 不调用 MGet，因此不能把该表解释成文件读取或 oGMemory 端到端提速。

资源成本同样按 1,500 次请求汇总；以下 CPU 与分配均含基准驱动，不等同于库内净开销：

| 场景 | 旧版 CPU µs/请求 → 新版默认 | 旧版分配 B/请求 → 新版默认 |
| --- | --- | --- |
| warm 文件 | 106.56 → 117.15 | 14,252 → 14,253 |
| 128 key MGet | 2726.90 → 249.25 | 52,037 → 52,668 |

三轮进程 RSS 高水位最大值：旧版 14.04 MiB、新版默认 12.19 MiB、新版 timing on 14.27 MiB；该值受先前阶段与 GC 影响，不能据此宣称常驻内存降低。

### 三项保守策略的成本

| 场景 | 观测结果 |
| --- | --- |
| 慢回源阻塞同 mount 的其他写入 | 回源前人为阻塞 20ms 时，默认 timing off 下开启缓存的写 p50 为 20.662ms（p99 24.288ms），关闭时为 0.024ms（p99 0.080ms）；独立 timing on 三轮的 150 对请求累计变更锁获取耗时 3.072s，约 20.48ms/对 |
| 可写 stream 存续 | 1,500 次其他文件读取全部回源，`BypassWriterActive=1500`，不访问读缓存；关闭后的测量阶段 1,500 次均命中、零回源 |
| 第二个 LocalFS 挂载 | 两个根目录互不重叠时，1,500 次读取全部回源，`BypassDisabled=1500`；卸载第二个挂载后仍全部回源，符合实例重建前不恢复的现有策略 |

20ms 的阻塞在 LocalFS 自身读锁之前注入，目的是隔离 CacheFS 增加的串行等待，不能把它当作真实磁盘或 S3 延迟。LocalFS 自身也有读写锁，移除 CacheFS 的全局操作锁不等于消除了实际后端的锁竞争。

### 热 LocalFS 的适用性

候选版默认 timing off 的文件 p50：关闭缓存 6.170µs、cold 165.242µs、warm 106.838µs；目录分别为 223.207µs、613.816µs、447.153µs。warm 阶段均为零回源，但这个热 LocalFS 工作集的 Redis 往返、路径校验和 envelope 处理成本大于直接读取。writer/拓扑 bypass 虽增加后端调用，在这组本地数据上反而降低了读取延迟；不能仅凭命中率下降判定端到端变慢。

观测本身也有成本。旧版、默认 timing off、timing on 的 Redis warm 文件 p50 分别为 99.428/106.838/110.028µs，warm 目录为 424.872/447.153/469.775µs。共享主机上的单 key KV 对照也有波动，不能把全部差值归因于观测。

另用真实 LocalFS 路径校验、内存 Provider 的固定工作集微基准排除 Redis 干扰：早期始终计时版在固定 CPU、5 次交替 2 秒测量中，`GOMAXPROCS=1/4` 的 warm 文件中位耗时增加约 7.97%/7.59%。因此耗时时钟改为显式启用，默认只保留计数。最终同一二进制 off/on 的短测没有稳定的开关差异趋势，仍不能宣称默认计数零开销；微基准的两版均为 39 allocs/op。

这轮不放宽三项一致性策略，也不增加目录预取。热 LocalFS 应继续按 mount 选择关闭缓存；真实 S3/SQLFS、更多并发、HTTP/native 端到端和读写混合容量仍需各自验收。本结果仅为组件实验记录，不表示 P5 全部完成。

已核实的最终原始归档位于实验服务器 `openGauss237` 的 `/tmp/ogmemory-cache-perf-20261130-PANtxX/cachefs-performance-result-raw.tar.gz`，SHA256：`b75bb03b850b0f0aeb926abba343cc1ed5d350849e1ffdcad46740aabb98537e`。这是临时留存位置，不保证长期保留，也不是团队共享制品地址。候选 Go 源文件清单指纹为 `1f365547f084b1ca1f6ea3c2950fa8718a9eafb4caebe847912b8494c48215f4`；性能对照版本为 `573863d0`，其后 `edef63bc` 仅调整既有 Python 测试代码组织。归档包含各轮配置、逐请求数据、Redis INFO、PMU、环境、二进制和源码校验和；试运行和修改前的测量不在最终归档中。观测成本微基准的 `optin-evidence.tar.gz` 尚未核实留存位置与校验和，相关数值不作为回归验收依据。待确定持久制品库后，需补齐可访问的链接及两份归档各自的校验和。

## 回归命令

```sh
go -C cache_runtime test -race ./...
go -C agfs test -race ./pkg/cachefs ./pkg/mountablefs ./pkg/handlers ./pkg/config ./pkg/plugins/localfs ./pkg/plugins/sqlfs ./pkg/plugins/s3fs ./cmd/server ./cmd/pybinding
go -C agfs test ./...
CGO_ENABLED=0 go -C cache_runtime test ./...
python agfs/tests/cachefs_native_smoke.py /tmp/libagfsbinding.so redis://127.0.0.1:6379
```

Go Redis 契约和 HTTP 故障测试使用 miniredis；DynamicProvider 使用本地编译的 C fixture。它们不能代替真实 Redis 拓扑、真实第三方 SDK、S3/MySQL 或生产性能验收。原生 smoke 使用一次性 LocalFS 目录及独立 epoch，可对测试 Redis 执行。

多进程快照测试可在缓存开关两种模式运行：设置 `OGMEM_TEST_AGFS_BINARY` 指向编译好的 server；额外设置 `OGMEM_TEST_CACHE_REDIS_URL` 时，`tests/integration/test_agfs_node_snapshot_reads.py` 的一次性服务会启用 CacheFS。session 恢复、回执、目录分页等现有测试使用 `OGMEM_AGFS_TEST_URL` 指向一次性 AGFS 服务。

## 性能改动验证记录（2026-11-30）

- openGauss237，Linux arm64、Go 1.24.2：Runtime 全量 race 测试，CacheFS/挂载/HTTP handler/基准工具定向 race 测试，AGFS `go test ./...` 通过；server 与 c-shared 原生库重新构建成功。
- 使用最新构建运行 native/HTTP CacheFS、PathLock、独立配置与 timing 开关、快照、Outbox、FS/server/write-contract 等相关 Python 回归：1,295 passed，2 skipped；跳过项不计为通过。
- Runtime 的 `CGO_ENABLED=0` 回归通过；新增测试覆盖多 key 单次网络写、空值/二进制/miss/重复顺序/WRONGTYPE、共享预算及关闭所有权，观测默认关闭和显式启用；独立实验驱动另验证了错误保留和耗时归因。
- Python 全仓测试此前在未修改的 M3 QA 用例因缺少 `opencv-python-headless`/`numpy` 停止，基线亦可复现；上述相关回归通过不代表全仓测试通过。真实 S3/MySQL、第三方 adapter 和业务端到端性能尚未验收。

远端本轮隔离目录为 `/tmp/ogmemory-cache-perf-20261130-PANtxX`，测试与基准使用独立临时目录/Redis；不覆盖部署目录。

## 本次验证记录（2026-11-19）

- macOS arm64：Runtime 及 CacheFS/挂载/HTTP 定向 race 测试通过；Runtime 的 `CGO_ENABLED=0` 测试通过。
- openGauss237（Linux arm64，Go 1.25.4）：Runtime 及相关 AGFS 包的 race 测试通过，AGFS `go test ./...` 通过；server 与 c-shared 原生库构建成功。
- 原生库 smoke：通过同一 `libagfsbinding.so` 配置 CacheFS、挂载、读写二进制/空值、锁文件 bypass 和重复 shutdown；观察到 Hits=3、Bypasses=2、Failures=0。
- Python/HTTP：关闭缓存的旧卷重启及多进程快照测试 2 项通过；开启缓存的快照、回执、session 恢复、窄状态写入、目录分页及并发 Outbox 测试 40 项通过。共享测试服务记录 Hits=396、Bypasses=1867、Failures=0；这只是功能证据，不是性能基准。Redis 服务使用 miniredis。
- 全量 `go test -race ./...` 在本机发现未改动的 `gptfs_test.go:32/82` 对测试变量的并发读写；未在此变更中修改 GPTFS。
- Linux ASan 尝试因环境缺少 `libasan` 链接失败，不能声称通过原生 sanitizer/泄漏检查。真实第三方 adapter、S3/MySQL、容器镜像及 Linux amd64 尚未实机验证。

远端测试副本、工具链与产物位于 `/tmp/ogmemory-cachefs-validation-20261119`；未覆盖服务器上的现有项目目录，测试服务已退出。
