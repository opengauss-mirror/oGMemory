# Jev 兼容决策模型参考

[外部集成总览](../README_zh.md) · [数据库与外部后端](README_zh.md) · [English](decision-models.md) | 中文

`decision` 独立于生成式 `llm` 配置。省略该段或设为 `null` 时保持原生行为；仅设置 `OGMEM_DECISION_API_KEY` 不会启用决策模型。配置该块时必须提供非空的 `model` 与 HTTP(S) `base_url`；空配置或未知字段将被拒绝。

## 配置方式

```yaml
decision:
  provider: jev
  base_url: https://ai-gateway.vercel.sh/typesafe
  model: typesafe-ai/jev
  # 省略 api_key 时从环境变量 OGMEM_DECISION_API_KEY 读取。
  timeout_seconds: 30
```

| 字段 | 环境变量回退 | 必填 | 说明 |
| --- | --- | --- | --- |
| `decision.provider` | — | 是 | 固定为 `jev`，表示协议类型而非单一托管厂商。 |
| `decision.base_url` | — | 是 | HTTP(S) 服务地址（主机根地址、`/v1` 或 `/v1/systemone` 均可）。 |
| `decision.model` | — | 是 | 模型名称（如 `typesafe-ai/jev` 或自托管 Laya 的 `multilingual`）。 |
| `decision.api_key` | `OGMEM_DECISION_API_KEY` | 否 | 显式非空值优先；显式空字符串 `""` 禁用认证；省略时回退环境变量。绝不从 `llm` 继承。 |
| `decision.timeout_seconds` | — | 否 | 单次请求 I/O 超时（秒），默认 `30`。 |

### 协议与客户端行为

- `provider: jev` 选择的是协议而非特定托管模型。直连 TypeSafe 可使用 `https://api.typesafe.ai` 及对应模型名；自托管 Laya 服务可使用其 HTTP 基地址与 `model: multilingual`。
- 省略 `api_key` 时自动读取 `OGMEM_DECISION_API_KEY`。显式配置的密钥优先，显式空字符串禁用认证。加载器**不会**展开 YAML 中的 `${...}` 占位符。非空密钥作为 Bearer Token 发送，且永不继承 `llm.api_key`。请将密钥放在环境变量中而非提交到 YAML。
- `/v1/systemone`、`/v1` 基路径及主机根路径均受支持，端点后缀仅追加一次。
- 请求仅发送 `model`、`state` 与 `questions`，不依赖 Laya 私有 `max_len`/`head_max_len` 字段，也不做 Vercel 专属响应校验。同时校验 Noul 相关性概率与 Choice 动作分布；缺失、非法、非有限值或明确截断的响应均判为失败。兼容额外响应元数据（含 Laya `laya-rl-agent` 包装模型及 `routing.model`）。
- 客户端每次调用仅发出一次请求，重试与恢复由调用方负责。请直接配置最终服务地址：自动 HTTP 重定向（含同源重定向）会直接以 `DecisionError` 失败，不跟随请求也不转发认证头。
- `timeout_seconds` 为单次请求 I/O 超时。在已有操作截止时间（deadline）内，网络超时会自动截断至剩余时间；到期按截止时间错误而非供应商错误上报，且不会创建新的全局流水线预算。
- `DecisionBatch` 返回耗时与供应商响应（含用量元数据）用于诊断。传输错误仅暴露安全错误类与 HTTP 状态码；每次实际请求记录一条独立 Decision 用量事件，并按当前账户/owner 持久化，与 LLM 和 Embedding 用量分账统计。

## 可选检索重排

仅配置 `decision` 不会自动开启检索重排，需显式启用：

```yaml
retrieval:
  decision_rerank_enabled: true
```

- 默认值为 `false`，启用时要求存在合法的 `decision` 配置块。
- YAML 优先级高于环境变量 `OGMEM_RETRIEVAL_DECISION_RERANK_ENABLED`。
- 与抽取模式（`fast`/`eager`/`lazy`）相互独立。
- 通用模型（包括 `typesafe-ai/jev`、`multilingual`）保留原有单请求协议，只排序，不淘汰。 `jev-1.14.0` 和 `typesafe-ai/jev-1.14.0` 仅评分授权读取后正文非空白的普通记忆与摘要，排除代码、技能、图邻居及场景扩展；合格候选不足两条时不发请求。
- 每个独立 Noul 问题发送标题、正文及本次授权读取所得的非空 `when`、`who`（分别整理为单行、最多 256 字符），查询放在共享 `state`。端点必须获准处理这些数据。
- 原始 UTF-8 正文不超过 8,192 字节且请求容量允许时全文发送；否则按字符边界保留头尾，`\n...\n` 计入字节上限，首尾各至少保留一个字符。 首次请求前准备并检查全部候选编码；最小头尾摘录仍超容或编码非法时，零请求回退。这仅保护重排新增请求，不解决整个 Compose 的编码恢复或 HTTP 序列化。
- 按容量分批，候选编号跨批唯一；每批仅发送一次请求，不自动重试，每次真实调用独立记账。
- 全批成功后按概率稳定降序，保留所有分数 >= 0.35 的候选，并保底前三条有分候选（不足三条则全留）。未评分项保持遍历顺序，原生分数、准入与渲染预算沿用。 固定容量模型在 SQL 图检索、无向量、混合检索纯词法以及本次查询向量实际为空时跳过，先判断再构造客户端；通用模型维持既有行为。
- 任一批失败均返回完整输入列表；操作截止时间与用量持久化错误原样传播。`timeout_seconds` 仍为单次请求超时，单次 Compose 分批会增加总耗时、调用数与成本。 授权元数据覆盖或删除索引残留 `when`、`who`；关闭重排时，已删除的旧时间也不再显示在标题中。

### 用量统计

- 从响应中读取非负整数 `usage.input_tokens` 与 `usage.output_tokens`，其和计入已知 token 总量，独立于生成式 LLM 用量。
- 缺失或非法字段标记为 missing usage；有效字段按实保留，不做估算。
- 供应商/协议失败记录为一次失败调用；因开关关闭或候选数不足而跳过的请求不计调用。无 `usage` 字段不代表零消耗。
- 持久化与内存模型指标暴露独立的 `decision` 分类（含调用次数、失败次数与缺失用量次数），不会额外推算缓存 token。

## 抽取模式

Eager 和 Lazy 的 JEV 前置选型需有效 `decision` 并显式设置 `memory.extraction.decision_tool_selection_enabled: true`（或 `OGMEM_EXTRACTION_DECISION_TOOL_SELECTION_ENABLED=true`），默认 `false`。迁移时，已有 `decision` 或仅检索重排部署保持原生抽取，不发送抽取上下文；需要选型的部署须显式开启，独立于 `retrieval.decision_rerank_enabled`。Fast、deterministic 和图激活路径不受影响。

选型请求向配置的决策端点发送格式化对话原文（使用邻近上下文时包含该上下文，部分 profile 抽取场景包含当前输入批次）、当前用户 ID、工具使用统计，以及工具名称、描述和类型规则。请将 `decision` 指向获准处理这些数据的端点。

原 `memory.extraction.read_probability_threshold` 配置已不再使用，可以删除。

## 相关文档

- [配置参考 (ZH)](../../OGMEMORY_ENV.md) · [Configuration Reference (EN)](../../OGMEMORY_ENV_en.md)
- [系统架构设计 (ZH)](../../architecture/README_zh.md) · [System Architecture & Design (EN)](../../architecture/README.md)
- [特性与用户使用指南 (ZH)](../../features.md) · [Features & Usage Guide (EN)](../../features_en.md)
