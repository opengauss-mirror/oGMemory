# 可选 CacheRuntime PathLock 后端

`pathlock.backend` 只有等于 `cache` 时启用缓存系统中的锁状态；缺省、`filesystem` 以及其他值继续使用原文件锁协议。它不由 `cachefs.enabled` 决定。首版接入 `AGFSContextFS.resource_mutation_lock`，其 session recovery、tool output、memory identity、outbox processing 复用者随之接入。节点 update-lock、workspace binding mutex、SQL advisory lock 保留各自协议。

## 配置

在 oGMemory 的 `ogmem.yaml` 中选择：

```yaml
pathlock:
  backend: cache
agfs:
  transport: http
  base_url: http://127.0.0.1:1833
```

也可以用 `OGMEM_PATHLOCK_BACKEND=cache`；显式 YAML 优先于环境变量。AGFS 服务配置中启用同一能力：

```yaml
cache:
  provider: redis
  command_timeout_ms: 1000
  params:
    endpoints: [redis://127.0.0.1:6379/0]
pathlock:
  backend: cache
  namespace: production-memory
  lease_ms: 60000
```

`namespace` 必须为部署独占且非空的字母、数字、下划线或连字符串。租约缺省 60000ms，范围 1000–300000ms。HTTP 客户端通过 AGFS `/api/v1/pathlocks` 调用，不加载 Go native 库；native 客户端使用现有 `libagfsbinding` 的同一入口，并从 `agfs.native_config` 读取 AGFS 配置。HTTP 与 native 启动入口统一调用 `MountableFS.ConfigureCacheConsumers`，先验证两个消费者配置，再依次装配。缓存锁与 CacheFS 共用该 AGFS 进程的一份 Runtime、连接池和关闭 owner；仅启用锁时也可创建 Runtime，无需启用 CacheFS。

Redis 首版仅支持 standalone。启动时校验 `maxmemory-policy=noeviction`、`appendonly=yes`、`appendfsync=always`，需要读取这些配置的权限。生产 AOF 目录必须位于可靠的持久化存储。异步复制切主、历史数据回滚、人工删除锁记录及外部写入不在该协议保证范围内；不能把普通可淘汰、无持久化的文件缓存实例直接当作锁存储。

## 协调与恢复协议

公共 Runtime 新增可选的版本化原子程序调用，KV-only Provider 不受影响。调用只包含程序 ID、keys 和 args，RedisProvider 在内部按 ID 选择固定脚本，未知 ID 返回不支持；DynamicProvider 也只按 ID 分派，v1 ABI 的 source 槽位保留且传入 `{NULL, 0}`，未知 ID 返回 `UNSUPPORTED_OPERATION`，结构布局不变。Go consumer、Provider 注册和 Lua 响应的程序 ID 共用 provider 无关的契约常量。单条与批量续租共用记录校验、存活 owner 判断和续租转换，保持各自错误返回方式。`ogmemory.pathlock.exact.v1` 支持 probe、acquire、activate、owned、refresh、release，结果包含固定 contract、status 和 lease_ms。这里只提供当前业务需要的 exact 互斥，不开放 Tree 或跨路径批量锁。

Python 从当前 AGFSContextFS 显式携带 `mount_prefix`，exact 与批量续租按该前缀后的 `/accounts/{scope}/` 校验账号根，不从路径中猜测第一个或最后一个 `accounts` 目录。不同前缀的租约分别组批，字段计入请求字节预算。共享 JSON 编码直接使用 UTF-8，避免 Unicode 转义将前缀和完整路径重复放大；HTTP/native 单条调用发送前校验 15,000 字节预算，获取前用相同定位值检查单租约续租的最大报文。必须转义的控制字符等若使单条报文超限，则在获取前拒绝；调度器也隔离超限条目，继续处理其他租约。未携带字段的原调用保持既有解析规则；锁 key 仍按完整物理路径计算。该字段描述调用方文件系统布局，不替代应用层访问控制。

锁 key 独立于 CacheFS 的 key/epoch。记录包含 owner、服务端时间计算的到期点、active 和待清理的 retired owner。Redis Lua 原子执行所有状态转换；失败或超时表示所有权未确认，不能解释为冲突、空锁或成功，也不自动退回文件锁。

1. acquire 预留一个 pending 租约；其他 owner 在到期前只能得到 conflict。`timeout_seconds=0` 仍立即尝试一次，空闲时获取、冲突时抛 `TimeoutError`，保留 Outbox 非阻塞 claim 的原语义；负数和非有限超时拒绝执行。
2. 接管过期 owner 时，先清除它的 token 绑定发布源和暂存目录，再 activate。pending 预留成功即注册续租，长时间清理不会因没有保活而自行过期；pending 续租保持未激活状态及 retired 链。清理或续租失败禁止进入业务代码。恢复者再次崩溃时，下一任仍继承恢复依据。
3. pending 与活动租约按每次派发开始时间加三分之一租期安排下次续租，成功响应的处理耗时不累加到周期中；续租和提交前检查均校验 owner，失败即停止受保护操作。每个进程对每个 AGFS authority 使用一个共享调度线程，按 account 与租期分组；同一 authority 的不同客户端可合并请求。每个 authority 最多并行 4 个在途批次，慢 account 或拆分批次不会串行阻塞其他到期批次；不建立无界任务队列。容量耗尽时未派发租约仍按本地有效期失效，不能保证故障或过载时保有全部锁。
4. 释放前注销续租并等待已在途的续租结束，清除本 owner 暂存目录，再按 owner 原子释放。旧 owner 不能续租或删除新 owner 的锁。清理失败时不释放记录，由过期恢复继续处理；最终清理或释放异常记录 warning，不覆盖业务异常或把已完成的业务提交改报失败。进入业务及退出业务前的所有权检查仍失败关闭，不因最终清理容错而忽略失去所有权。
5. 记录不设置 Redis TTL：过期只失去所有权，恢复依据仍保留。恢复者崩溃后，下一任会继承整个 retired 链，清理完成后才能发布。连续未完成恢复超过 64 任时失败关闭，需要运维处理。

`ogmemory.pathlock.refresh_batch.v1` 提供独立版本化批量续租程序，启用缓存锁时同时探测 exact 和 batch 两个程序。每批最多 64 条，仅包含同一 account 的路径及各自 owner；所有输入先校验，再执行脚本。结果按输入顺序逐项返回 `pending/acquired/lost/error`，过期租约不会复活，坏记录或错误 owner 不影响其他路径续租。Python 的拆批、实际调度和 HTTP 发送复用同一 lease 转换、请求构造及 JSON 字节编码入口，计入超时字段后保持请求不超过 15000 字节，单条条目同样受限。续租调用预算取剩余有效期和三分之一租期的较小值；HTTP 使用该传输超时，HTTP/native 均向 Go consumer 传递 `timeout_ms`，并与已有 context deadline 取更早者。晚到的成功响应不能恢复本地所有权；注销仍等待已在途调用返回，以保护客户端生命周期。租约全部注销后，共享续租线程退出；fork 后清空调度器，旧客户端仍拒绝复用。

Redis 执行程序优先使用 `EVALSHA`。首次调用或脚本缓存清空后，仅在明确收到 `NOSCRIPT` 时回退 `EVAL` 并缓存脚本；网络超时、结果未知和其他脚本错误均不重试，避免重复执行变更。这里缓存的是脚本，不是锁状态。

两种锁后端复用 AGFSContextFS 的发布源撤销方法；不存在条目可忽略，其他清理失败仍由各自恢复协议处理。暂存目录仍在 AGFS，作为可撤销的发布源；锁 owner 和续租状态存储于 CacheRuntime，不再写 transaction/lease 锁文件。暂存目录沿用既有 mandatory bypass 规则。发布点继续使用 `_ResourceMutationLease.ensure_owned` 与 token 绑定源文件保护，不能用“拿到了缓存锁”代替发布协议。

DynamicProvider 复用现有 v1 ABI 的 `execute_script` 槽位；当前程序结果使用最多 8192 字节的 JSON byte scalar。只有 callback 存在不等于支持锁：外部库必须实现上述程序及恢复、持久化和不淘汰契约，并通过 probe 和同等故障验收。KV-only 或仅实现其他脚本的库会拒绝启用。尚未用真实第三方协调库完成验收。

## 切换与验证

同一存储的所有参与者必须统一选择 backend、namespace、路径映射与协调实例。切换前停止并排空所有业务写者，处理遗留租约后统一重启；运行中不允许一部分使用文件锁、一部分使用 cache。关闭 cache PathLock 不会自动迁移在途锁。

回归入口：

```sh
cd cache_runtime && go test -race ./...
cd ../agfs && go test ./...
```

Linux 端到端测试需要真实 Redis、AGFS server 和同版本 native 库：

```sh
OGMEM_TEST_REDIS_SERVER=/path/to/redis-server \
OGMEM_TEST_AGFS_BINARY=/path/to/agfs-server \
AGFS_NATIVE_LIBRARY=/path/to/libagfsbinding.so \
python -m pytest -q tests/integration/test_cache_pathlock.py
```

native 可选 PathLock 符号的 ctypes 参数和返回类型在符号存在时始终声明，与 backend 是否启用无关；配置不匹配时能力探测返回错误，不通过默认整数返回类型解引用指针。PathLock HTTP 错误沿用 AGFS JSON `error` 响应及现有状态码。

测试自行启动隔离的 Redis 和临时 AGFS，不修改已有 Redis 配置或数据。覆盖 HTTP/native 多进程互斥、零超时 Outbox projection/agent claim、长时间 pending 恢复、恢复崩溃后接续清理、释放响应丢失、共享批量续租与逐项失败、坏 JSON/错误 Redis 类型，以及非 cache backend 的原协议。Go 回归另验证脚本缓存清空后的恢复、变更已执行但响应丢失时不重试。CacheFS 的多写者一致性限制不因业务锁改变。
