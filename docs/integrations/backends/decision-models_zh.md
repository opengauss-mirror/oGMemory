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
- 仅对通过 ACL 校验并完成正文水合的普通记忆候选重新排序；原生分数、代码检索位置、候选准入和上下文注入预算保持不变。
- 供应商异常时保持原生顺序；操作截止时间错误与用量持久化错误会向上传播。大输入仍可能超出供应商上下文限制，失败时在 `decision_rerank` 统计中记录安全 HTTP 状态码。

### 用量统计

- 从响应中读取非负整数 `usage.input_tokens` 与 `usage.output_tokens`，其和计入已知 token 总量，独立于生成式 LLM 用量。
- 缺失或非法字段标记为 missing usage；有效字段按实保留，不做估算。
- 供应商/协议失败记录为一次失败调用；因开关关闭或候选数不足而跳过的请求不计调用。无 `usage` 字段不代表零消耗。
- 持久化与内存模型指标暴露独立的 `decision` 分类（含调用次数、失败次数与缺失用量次数），不会额外推算缓存 token。

## 决策驱动的 Lazy 抽取

在 `memory.extraction.mode: lazy` 模式下，存在合法 `decision` 配置块时自动选用 JEV 控制器；省略或设为 `null` 时使用原生 LLM 控制器。

```yaml
memory:
  extraction:
    mode: lazy
    read_probability_threshold: 0.70
decision:
  provider: jev
  base_url: https://decision.example.internal
  model: multilingual
  timeout_seconds: 30
```

- JEV 负责决策下一步是读取旧记忆、生成记忆操作还是结束循环，并在单次请求内独立评估所有已授权未读候选。
- Lazy 抽取在单轮工具调用中读取所有概率 ≥ `read_probability_threshold` 的候选。该阈值接受 `(0, 1]` 区间内的有限实数，默认 `0.70`，建议结合代表性抽取样本校准。
- 记忆构造阶段由 LLM 结合预选类别、原始消息、已读快照和已记录进度生成原生操作批次；原生执行层校验目标 URI 与版本号，并将执行反馈回传给 JEV。
- 循环需要输出最终 JSON 时，先执行原生安全校验，再由 JEV 检查已记录与待提交操作是否完整覆盖源消息；覆盖不完整时进入原生全源恢复流程。
- 模型传输错误与用量持久化错误向调用方传播；输出格式与覆盖率失败走原生恢复。每次物理模型请求均写入现有用量账本，成本对比同时计入 Decision 调用与恢复调用。

## 相关文档

- [配置参考 (ZH)](../../OGMEMORY_ENV.md) · [Configuration Reference (EN)](../../OGMEMORY_ENV_en.md)
- [系统架构设计 (ZH)](../../architecture/README_zh.md) · [System Architecture & Design (EN)](../../architecture/README.md)
- [特性与用户使用指南 (ZH)](../../features.md) · [Features & Usage Guide (EN)](../../features_en.md)
