# 记忆计费与配额指南（Memory Credits）

[特性使用指南](README_zh.md) · [文档中心](../README_zh.md) · [特性能力总览](../features.md#计费与配额memory-credits) · [配置说明](../OGMEMORY_ENV.md)

本指南介绍 oGMemory 内置的 **Memory Credits** 多租户计量计费与配额体系，涵盖双账本设计、配置启用、默认费率卡、Memory Viewer 计费入口、HTTP / CLI 操作、渐进式配额与 Webhook 集成以及对账运维。

---

## 1. 计费模型与双账本边界

oGMemory 采用 **对外统一 Memory Credits + 对内成本暗账（Dark Ledger）** 的双账本架构，均使用定点整数防浮点漂移：

- **客户侧账本（Memory Credits）**：统一以 **`1 Credit = 1,000 milli_credits`** 计量业务操作（写入、检索、压缩、读取、轨迹上报、技能沉淀）与小时级长期存储占用（记忆节点、向量索引、轨迹存储）。对外接口与账单导出经严格字段脱敏，**仅返回客户账单字段**。
- **平台侧成本暗账（Internal Cost Dark Ledger，仅 `ROOT` 可见）**：以 **`1 USD = 1,000,000 micros`** 记录受支持的 LLM（含 Prompt Cache 读写）、Embedding 等上游调用 Token 与成本，按归属分摊至多租户 Outbox 批处理，并结合 `credit_price_micros` 计算分租户 / 分阶段 / 分模型的估算毛利率。

### 三级角色可见性矩阵

| 角色 | 账单汇总与趋势 | 明细流水与导出 | 租户存储计量 | 配额状态 | 成本毛利 / 发布费率卡 / 管理套餐钱包 / 对账 |
| --- | --- | --- | --- | --- | --- |
| **普通成员（`MEMBER`）** | 仅本人（强制按自身 `user_id` 过滤） | 仅本人 | 无权限（`403`） | 本租户简要状态 | 无权限（`403`） |
| **租户管理员（`ADMIN`）** | 本租户全量（支持按 `user_id` 筛选） | 本租户全量 | 本租户全量 | 本租户只读 | 无权限（`403`） |
| **部署管理员（`ROOT`）** | 任意租户 | 任意租户 | 任意租户 | 任意租户 | 全量可读可写（含内部 Token 与采购成本） |

---

## 2. 启用与基础配置

计费能力默认关闭（`billing.enabled: false`）。启用计费的服务须开启角色控制。请先按[多租户权限指南](spaces-and-rbac.md)准备部署级和已注册的租户密钥。计量事件异步写入账本，待写入事件可通过配置的本地 JSONL WAL 保留并在后端恢复时重放。

### 2.1 `ogmem.yaml` 推荐配置

使用参考配置时，把 `billing.enabled: false` 改为 `true`。仅当 YAML 省略 `billing.enabled` 时，才读取 `OGMEM_BILLING_ENABLED`。

```yaml
auth:
  role_control_enabled: true           # 启用计费时须开启三角色权限

billing:
  enabled: true
  storage_backend: "auto"              # "auto" | "sql" | "agfs"（见下表）
  # rate_card_path: "./custom_rate_cards.yaml"   # 可选自定义费率卡路径
  flush_interval_ms: 1000              # 异步刷盘周期（毫秒）
  flush_batch_size: 200                # 单批最大写入条数
  queue_max_size: 50000                # 内存队列上限
  wal_fallback_dir: "./billing_wal"    # 后端短暂故障时的本地 WAL 兜底目录
  storage_snapshot_enabled: true       # 开启小时级长期存储快照计量
  storage_snapshot_interval_sec: 3600
  quota_enforcement_mode: "shadow"     # "shadow"（仅观测告警，不拦截）| "enforce"（超额降级/拦截）
  quota_cache_ttl_sec: 15              # 配额判定缓存 TTL（秒）
  webhook_url: ""                      # 可选：配额预警、超额降级或拦截的回调 URL
  webhook_secret: ""                   # 设置回调 URL 时同时配置签名密钥
```

### 2.2 存储后端行为

| `billing.storage_backend` | 账本 | 存储计量 |
| --- | --- | --- |
| `sql` | 使用 [openGauss](../OGMEMORY_ENV.md#opengauss-700-版本兼容性与空库验收)或 PostgreSQL 的 `billing_*` 表。客户侧账本由服务绑定 `app.account_id` 执行行级隔离。 | 根据实际 SQL、AGFS 或混合存储扫描。 |
| `agfs` | 需要 AGFS 的 LocalFS 挂载。账本和配置写入 `<mount>/.ogmemory/billing-store`，租户目录名由账户标识派生。 | 根据实际存储扫描。 |
| `auto`（默认） | 纯 SQL 存储使用 openGauss/PostgreSQL 驱动时选择 SQL 账本。纯 AGFS、混合存储或 MySQL 使用 AGFS 账本，仍需 LocalFS 挂载。 | 混合部署扫描 SQL 记忆数据和 AGFS 轨迹。 |

为每个服务实例配置可写、可持久化的 `billing.wal_fallback_dir`。读取接口返回 `refresh_pending: true` 时，当前结果可能仍有待入账数据。

---

## 3. 声明式 YAML 策略与计费公式

默认策略随 Python 包发布，位于 `billing/billing.policy.yaml`。可在启动配置中用 `billing.rate_card_path` 或 `OGMEM_BILLING_RATE_CARD_PATH` 指向自定义文件，旧格式的 `billing/default_rate_cards.yaml` 仍可使用。

- 策略支持 `calls`、`chars`、`bytes`、`files`、`items`、`events` 和 `duration_ms`。已有入口继续提交原有单位。写入和压缩按字符计量，轨迹按事件计量，存储保留自身单位。
- 配置专用时长费率时，同一规则填写 `sub_operation: "metric:duration_ms"` 和 `metric: duration_ms`。接入方需提供实际有效耗时，并显式选择该子操作，或通过生效的阶段、传输方式及计费模式规则匹配。自动匹配使用事件发生时的模式和费率窗口。有效耗时可以排除失败尝试与退避等待。
- 同一子操作可按阶段和入口配置不同费率。Viewer 显示对应的阶段和入口。通过 ROOT 接口发布精确覆盖时，沿用费率目录返回的完整子操作选择器。
- YAML 为首次初始化提供默认费率，并添加尚未存在的默认套餐。已发布的费率按生效区间和租户订阅优先选用。要切换线上计价，请经 ROOT 接口发布版本。
- 计费视图使用 YAML 的能力名称和单位，并以当前租户费率目录的生效规则绘制价格。明细可展示接入方记录的有效耗时和排除的重试耗时。

默认通配费率对 `managed` 采用 100%，对 `byok` 采用 40%。模式专用规则采用显式费率。

- **操作类计费**：`base_milli_credits + ceil(input_units / unit_step) * step_milli_credits`
- **存储类计费（按小时采样）**：`(quantity_units * step_milli_credits) / (unit_step * 24)`

| 计费项（`meter_key`） | 子操作 / 资源 | 默认费率（Memory Credits） | 触发入口示例 |
| --- | --- | --- | --- |
| `op.memory.write` | `*` | `2.0 + ceil(字符数 / 1000) × 3.0` | `/api/v1/memories/write`、`/api/v1/after_turn`、MCP `ogm_write_memory` |
| `op.memory.compact` | `*` | `2.0 + ceil(字符数 / 2000) × 2.0` | `/api/v1/compact` 成功提交压缩时计费。准备阶段 `/api/v1/prepare_compaction` 检查配额。 |
| `op.memory.search` | `*` / `prefetch` | `1.0` / 次（`prefetch` 为 `0.5` / 次） | `/api/v1/compose`、`/api/v1/memories/query`、`/api/v1/prefetch`、MCP 检索工具 |
| `op.memory.read` | `*` | `0.1` / 次 | `/api/v1/memories/read`、`/api/v1/bootstrap`、MCP `ogm_read_memory` |
| `op.memory.delete` | `*` | **免费（`0`）** | `/api/v1/memories/delete`、MCP `ogm_delete_memory`（并可在超额时执行） |
| `op.trace.ingest` | `*` | `ceil(事件数 / 100) × 1.0` | `/api/v1/trace/events` |
| `op.skill.sediment` | `assess` / `publish` | 评估 `3.0` / 发布 `20.0` | 技能沉淀 Worker 评估与发布 |
| `storage.memory` | 记忆节点、关系、归档与技能 | `5.0 / 100 MiB / 天`（按小时摊销） | 小时级 `StorageMeteringJob` |
| `storage.vector` | 向量索引 | `1.0 / 1,000 向量 / 天`（按小时摊销） | 小时级 `StorageMeteringJob` |
| `storage.trace` | 轨迹存储 | `2.0 / 100 MiB / 天`（按小时摊销） | 小时级 `StorageMeteringJob` |

轨迹批量按小时累计计费。重放采用事件发生时的订阅模式、费率卡和已生效的版本，并按轨迹事件标识去重。

---

## 4. 从 Memory Viewer 查看计费

Memory Viewer 入口为 `/memory-viewer/`。在提供计费视图的部署中，可使用当前角色的 API Key 连接，打开计费与配额入口（`#billing`）。MEMBER 可在 Viewer 查看个人用量、配额状态和生效费率，通过 HTTP API 或 CLI 导出本人账单。ADMIN 可在 Viewer 查看本租户账本和导出账单。ROOT 选择目标租户后，还可在“额度与充值”中入账。网络中断后，恢复同一笔草稿并重新提交可复用原幂等键。

---

## 5. HTTP API 与 `ogmem billing` CLI 速查

### 5.1 环境变量与 CLI 常用命令

命令依次使用 `OGMEM_HTTP_BASE_URL`、`OGMEM_SERVER_URL` 和默认地址 `http://127.0.0.1:8090`。密钥优先使用 `OGMEM_MCP_API_KEY`，其次使用 `OG_AUTH_API_KEY`。可通过 `--base-url` 与 `--api-key` 显式指定。调用者身份使用 `--account-id` / `--user-id`，查询目标使用子命令的 `--account` / `--user`；目标参数受角色权限约束。

```bash
export OGMEM_HTTP_BASE_URL="http://127.0.0.1:8090"
export OGMEM_MCP_API_KEY="$ADMIN_KEY"

# 1. 查询账单汇总与按维度构成（group-by: meter | stage | user | agent | session）
ogmem billing summary --group-by meter --from 2026-01-01T00:00:00Z

# 2. 查询日/小时趋势或原始流水（granularity: hour | day | raw）
ogmem billing usage --granularity day
ogmem billing usage --granularity raw --meter op.memory.write --limit 20

# 3. 查询租户存储快照、配额状态与导出账单
ogmem billing storage
ogmem billing quota
ogmem billing export --format csv -o ./acme-billing.csv

# 4. ROOT 查看成本毛利和费率卡，并触发对账
ogmem billing --api-key "$ROOT_KEY" cost-margin --group-by model
ogmem billing --api-key "$ROOT_KEY" rate-cards --active-only
ogmem billing --api-key "$ROOT_KEY" reconcile --account acme
```

### 5.2 HTTP API

| 端点 | 方法 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/api/v1/billing/summary` | `GET` | `MEMBER` / `ADMIN` / `ROOT` | 周期 Credits 总量与分组构成（`group_by`），按会话分组仅统计操作费用 |
| `/api/v1/billing/usage` | `GET` | `MEMBER` / `ADMIN` / `ROOT` | 小时/日趋势序列或游标分页原始流水（`granularity`） |
| `/api/v1/billing/storage` | `GET` | `ADMIN` / `ROOT` | 存储快照现状与小时级历史 |
| `/api/v1/billing/quota` | `GET` | `MEMBER` / `ADMIN` / `ROOT` | MEMBER 查看简要状态。ADMIN 和 ROOT 可读取所辖租户的额度、使用、余额和订阅字段 |
| `/api/v1/billing/pricing` | `GET` | `MEMBER` / `ADMIN` / `ROOT` | 按租户计费模式返回生效费率和费率卡版本 |
| `/api/v1/billing/ledger` | `GET` | `ADMIN` / `ROOT` | 本租户套餐订阅、配额策略与不可变额度变动账本 |
| `/api/v1/billing/export` | `GET` | `MEMBER` / `ADMIN` / `ROOT` | 导出脱敏对账单（`format=csv\|json`） |
| `/api/v1/admin/billing/cost-margin` | `GET` | **仅 `ROOT`** | 平台暗账成本、底层 Token 与毛利率分析 |
| `/api/v1/admin/billing/rate-cards` | `GET` / `POST` | **仅 `ROOT`** | 查询或发布新版本费率卡（发布提交后或在指定未来时间生效） |
| `/api/v1/admin/billing/reconcile` | `POST` | **仅 `ROOT`** | Flush 队列、补采存储快照并重算 Rollup |
| `/api/v1/admin/billing/plans` | `GET` / `POST` | **仅 `ROOT`** | 查询或创建/更新计费套餐（`monthly_credits`） |
| `/api/v1/admin/billing/accounts/{id}/subscription` | `GET` / `PUT` | **仅 `ROOT`** | 查询或绑定租户套餐、告警阈值与 Webhook URL |
| `/api/v1/admin/billing/accounts/{id}/credits` | `POST` | **仅 `ROOT`** | 钱包充值/赠送/调账（重复请求复用相同的 `idempotency_key`） |
| `/api/v1/admin/billing/accounts/{id}/ledger` | `GET` | **仅 `ROOT`** | 查询租户不可变积分流水账本 |

---

## 6. 渐进式配额治理与 Webhook 集成

### 6.1 配置套餐、绑定订阅与切换强制模式

令 `BASE` 指向主业务 HTTP 服务，`ROOT_KEY` 使用部署管理员凭据。先确认目标租户 `acme` 已注册。如启用示例回调，先配置签名密钥。

```bash
# 1. ROOT 创建套餐（月额度 10,000 Credits，超额动作支持 degrade 或 reject）
curl -fsS -X POST "$BASE/api/v1/admin/billing/plans" \
  -H "X-API-Key: $ROOT_KEY" -H "Content-Type: application/json" \
  -d '{"plan_id":"pro-10k","name":"Pro 10K","monthly_credits":10000,"quota_policy":{"overage_action":"degrade"}}'

# 2. 为租户 acme 绑定套餐并配置 80% 告警阈值与 Webhook
curl -fsS -X PUT "$BASE/api/v1/admin/billing/accounts/acme/subscription" \
  -H "X-API-Key: $ROOT_KEY" -H "Content-Type: application/json" \
  -d '{"plan_id":"pro-10k","status":"active","billing_mode":"managed","alert_threshold_pct":80,"webhook_url":"https://ops.example.com/hooks/billing"}'

# 3. 为租户钱包充值 5,000 Credits（幂等键防重放）
curl -fsS -X POST "$BASE/api/v1/admin/billing/accounts/acme/credits" \
  -H "X-API-Key: $ROOT_KEY" -H "Content-Type: application/json" \
  -d '{"entry_type":"topup","delta_credits":5000,"idempotency_key":"order-2026-001","note":"Initial top-up"}'
```

用量累计与钱包余额分别记账。租户钱包通过充值、赠送、调账等变动记录更新。

- **`shadow` 模式（默认）**：评估配额并记录预警，业务请求继续放行。
- **`enforce` 模式**：
  - 使用率低于配置的预警阈值且额度可用时放行。默认阈值为 80%。
  - 达到预警阈值且尚未超额时放行，配置 Webhook 后可接收去重的 `billing.quota.warning` 事件。
  - 达到月额度上限或钱包额度耗尽时：按有效配额策略的 `overage_action` 进入 **降级（`degrade`）**（对已接入的高成本操作应用降级标志）或 **拒绝（`reject`）**（HTTP 返回 `402` / `429` + `QUOTA_EXCEEDED`，MCP 返回结构化错误）。订阅暂停时高成本操作返回 `402`。`op.memory.delete`、健康检查与计费查询继续可用。

### 6.2 Webhook HMAC-SHA256 验签

配置回调 URL 时设置非空 `billing.webhook_secret`。租户订阅可覆盖回调 URL，使用部署配置的密钥。

| 请求头 | 内容 |
| --- | --- |
| `X-OGMem-Event` | `billing.quota.warning`、`billing.quota.degraded` 或 `billing.quota.exceeded` |
| `X-OGMem-Idempotency-Key` | 投递幂等键，接收端可据此去重 |
| `X-OGMem-Signature` | `sha256=<hex>`，使用 UTF-8 密钥对接收到的原始请求体字节计算 HMAC-SHA256 |

接收端应对原始请求体计算签名并以恒定时间比较，验证后再解析 JSON。

---

## 7. 运维排查速查

| 现象 | 排查与处理建议 |
| --- | --- |
| 接口返回 `503 BILLING_DISABLED` 或前台显示未启用 | 在 `ogmem.yaml` 中设置 `billing.enabled: true`，或省略该字段后设置 `OGMEM_BILLING_ENABLED=true`，再重启主业务 HTTP 服务。 |
| 刚执行的写入未立即出现在趋势图中 | 趋势图基于小时/日 Rollup；根据 `refresh_pending` 状态稍后重试。后端恢复后，可由 `ROOT` 调用 `POST /api/v1/admin/billing/reconcile` 刷盘、采集快照并重建汇总。 |
| `ADMIN` 或 `MEMBER` 访问成本毛利接口返回 `403` | 符合设计预期：内部 Token 与采购成本暗账严格限制为 `ROOT` 可见。 |
| 后端数据库短暂抖动后担心计费丢失 | 检查 `billing.wal_fallback_dir` 下是否存在 `.jsonl` WAL 文件；保留 WAL 目录供后续刷盘重放，并在后端正常后查询账本确认。 |
| SQL 模式下跨租户查询结果为空 | 检查数据库会话是否正确设置 `SET LOCAL app.account_id`（`SQLBillingStore` 已自动管理）。部署管理员的聚合由服务按租户范围读取。 |
