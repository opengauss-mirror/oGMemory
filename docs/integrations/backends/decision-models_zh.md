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

<a id="可选检索重排"></a>

## 可选检索重排与片段筛选

两个开关默认均为 `false`，独立于 `fast`、`eager`、`lazy` 抽取模式和抽取工具选型。启用任一项都需要有效的 `decision` 配置。以下示例同时开启两项。将字段合入现有 YAML 的对应段，在服务进程中设置 `OGMEM_DECISION_API_KEY`。生产环境按进程缓存配置。更改 YAML 或环境变量后，须重启所有相关服务进程才能生效。请先确认端点有权处理查询、记忆正文和相关元数据。

```yaml
decision:
  provider: jev
  base_url: https://ai-gateway.vercel.sh/typesafe
  model: typesafe-ai/jev-1.14.0
  timeout_seconds: 30
retrieval:
  decision_rerank_enabled: true
  passage_selection_enabled: true
```

| `retrieval.decision_rerank_enabled` | `retrieval.passage_selection_enabled` | Compose 行为 |
|---|---|---|
| false | false | 原生交付，两项均不请求决策服务 |
| true | false | 只重排候选节点 |
| false | true | 在原生工作集内筛选原文 |
| true | true | 先重排，再对当前工作集独立筛选 |

YAML 显式值优先于 `OGMEM_RETRIEVAL_DECISION_RERANK_ENABLED` 和 `OGMEM_RETRIEVAL_PASSAGE_SELECTION_ENABLED`。要恢复原生检索，请关闭两项并重启所有相关服务进程。抽取工具选型可保留原配置。

### 核对运行效果

- **没有片段请求**。核对模型名是否精确为 `jev-1.14.0` 或 `typesafe-ai/jev-1.14.0`。通用别名 `typesafe-ai/jev` 和 `multilingual` 仍可重排，但会跳过片段筛选。没有可评分正文时也会跳过。
- **节点保留但没有正文**。检查 Compose 的检索统计（如有）中 `decision_rerank` 和 `passage_selection` 的 `request_count`、`fallback`，再核对实际交付。重排的前三保底不适用于片段，所有片段都可能落选。预算也可能裁掉已选内容。
- **请求慢或失败**。分批会增加调用次数与累计等待时间。重排普通失败恢复原顺序，筛选普通失败保留当前排序并解除区间限制。详见[设计、准入规则与回退边界](../../architecture/decision-retrieval_zh.md)。

### 用量统计

- 从响应中读取非负整数 `usage.input_tokens` 与 `usage.output_tokens`，其和计入已知 token 总量，独立于生成式 LLM 用量。
- 缺失或非法字段标记为 missing usage；有效字段按实保留，不做估算。
- 供应商/协议失败记录为一次失败调用；因开关关闭或候选数不足而跳过的请求不计调用。无 `usage` 字段不代表零消耗。
- 持久化与内存模型指标暴露独立的 `decision` 分类（含调用次数、失败次数与缺失用量次数），不会额外推算缓存 token。

## 抽取模式

Eager 和 Lazy 的 JEV 前置选型需有效 `decision` 并显式设置 `memory.extraction.decision_tool_selection_enabled: true`（或 `OGMEM_EXTRACTION_DECISION_TOOL_SELECTION_ENABLED=true`），默认 `false`。迁移时，已有 `decision` 或仅检索重排部署保持原生抽取，不发送抽取上下文；需要选型的部署须显式开启，独立于节点重排与片段筛选。Fast、deterministic 和图激活路径不受影响。

选型请求向配置的决策端点发送格式化对话原文（使用邻近上下文时包含该上下文，部分 profile 抽取场景包含当前输入批次）、当前用户 ID、工具使用统计，以及工具名称、描述和类型规则。请将 `decision` 指向获准处理这些数据的端点。

原 `memory.extraction.read_probability_threshold` 配置已不再使用，可以删除。

## 相关文档

- [配置参考 (ZH)](../../OGMEMORY_ENV.md) · [Configuration Reference (EN)](../../OGMEMORY_ENV_en.md)
- [系统架构设计 (ZH)](../../architecture/README_zh.md) · [System Architecture & Design (EN)](../../architecture/README.md)
- [特性与用户使用指南 (ZH)](../../features.md) · [Features & Usage Guide (EN)](../../features_en.md)
