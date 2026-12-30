# Jev-Compatible Decision Model Reference

[Integrations Hub](../README.md) · [Databases & Backends](README.md) · English | [中文](decision-models_zh.md)

`decision` is independent of the generative `llm`. Omit it or set it to `null` to retain native behavior. Setting `OGMEM_DECISION_API_KEY` alone does not enable it. A configured block requires a non-empty model and HTTP(S) base URL; empty or unknown configuration is rejected.

## Configuration

```yaml
decision:
  provider: jev
  base_url: https://ai-gateway.vercel.sh/typesafe
  model: typesafe-ai/jev
  # Omit api_key to read OGMEM_DECISION_API_KEY from the environment.
  timeout_seconds: 30
```

| Field | Env Fallback | Required | Notes |
| --- | --- | --- | --- |
| `decision.provider` | — | Yes | Must be `jev`. Selects the protocol, not a single vendor. |
| `decision.base_url` | — | Yes | HTTP(S) base URL (host/protocol base, `/v1`, or `/v1/systemone`). |
| `decision.model` | — | Yes | Model identifier (e.g. `typesafe-ai/jev` or self-hosted Laya `multilingual`). |
| `decision.api_key` | `OGMEM_DECISION_API_KEY` | No | Explicit non-empty value takes precedence; explicit `""` disables auth; omitted falls back to env. Never inherited from `llm`. |
| `decision.timeout_seconds` | — | No | Per-request I/O timeout in seconds (default `30`). |

### Protocol & Client Behavior

- `provider: jev` selects the protocol, not a particular hosted model. TypeSafe direct access can use `https://api.typesafe.ai` with its model name, and a self-hosted Laya service can use its HTTP base URL with `model: multilingual`.
- Omit `api_key` to read `OGMEM_DECISION_API_KEY` from the environment. An explicitly configured key takes precedence; an explicit empty string disables authentication. YAML `${...}` placeholders are not expanded by this loader. A non-empty key is sent as a Bearer token and is never inherited from `llm`. Keep keys in environment variables rather than committed YAML.
- `/v1/systemone`, a `/v1` base, and a host/protocol base are all accepted; the endpoint suffix is appended once.
- Only `model`, `state`, and `questions` are sent. There are no mandatory Laya `max_len`/`head_max_len` fields or Vercel-only response checks. Both Noul relevance probabilities and Choice action distributions are validated. Missing, invalid, non-finite, and explicitly truncated answers fail. Extra response metadata is tolerated, including Laya's `laya-rl-agent` wrapper model and `routing.model`.
- The client makes one request per invocation; the caller owns retries/recovery. Configure the final service URL directly: automatic HTTP redirects (including same-origin redirects) fail as `DecisionError` without a follow-up request or forwarding authentication.
- `timeout_seconds` is the configured per-request I/O timeout. Inside an existing operation deadline, the network timeout is capped by the remaining time; expiry is reported as a deadline error rather than a provider error. This does not create a new overall pipeline budget.
- `DecisionBatch` returns elapsed time and the provider response (including any usage metadata) for diagnostics. Transport errors expose safe error classes and HTTP status; the client records one Decision usage event per actual request. Service binding persists that event under the current account/owner, separately from LLM and embedding usage.

<a id="optional-retrieval-reranking"></a>

## Optional retrieval reranking and passage selection

Both switches default to `false` and operate independently of `fast`, `eager`, `lazy` and extraction tool selection. Either switch requires valid `decision` configuration. To enable both, merge the fields below into the corresponding YAML sections and set `OGMEM_DECISION_API_KEY` in the service environment. Production processes cache configuration. Restart all affected service processes after changing YAML or environment variables for the changes to take effect. Confirm that the endpoint may process queries, memory text and related metadata.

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

| `retrieval.decision_rerank_enabled` | `retrieval.passage_selection_enabled` | Compose behavior |
|---|---|---|
| false | false | Native delivery with no decision requests from these stages |
| true | false | Rerank candidate nodes only |
| false | true | Select passages from the native working set |
| true | true | Rerank first, then select passages independently from the current set |

Explicit YAML values override `OGMEM_RETRIEVAL_DECISION_RERANK_ENABLED` and `OGMEM_RETRIEVAL_PASSAGE_SELECTION_ENABLED`. To restore native retrieval, turn both switches off and restart all affected service processes. You can keep the existing extraction tool settings.

### Check the result

- **No passage request.** Check the exact model ID. Only `jev-1.14.0` and `typesafe-ai/jev-1.14.0` qualify. Generic names such as `typesafe-ai/jev` and `multilingual` can rerank but skip passage selection. Empty inputs also skip scoring.
- **A retained node contributes no text.** Where available, check `request_count` and `fallback` under `decision_rerank` and `passage_selection` in Compose retrieval statistics, then inspect the delivered context. The three-node floor does not apply to passages. All units may be rejected or the budget may trim selected text.
- **Slow or failed requests.** Multiple batches add calls and latency. Ordinary reranking failures restore the original order. Ordinary selection failures keep the current order without range restrictions. See [design, eligibility and fallback](../../architecture/decision-retrieval.md).

### Usage Accounting

- Decision usage reads non-negative integer `usage.input_tokens` and `usage.output_tokens` from the provider response. Their sum contributes to the known-token total, independently of generative LLM usage.
- Missing or invalid fields are marked as missing usage; available valid fields are retained without estimation.
- Provider/protocol failures record a failed call, and requests skipped by the switch or candidate count record no call. Responses without usage are not evidence of zero consumption.
- Persistent and in-memory model metrics expose a separate `decision` category with calls, failures, and missing-usage counts. No additional cache tokens are inferred or added.

## Extraction Modes

JEV tool selection on Eager and Lazy requires valid `decision` configuration and explicit `memory.extraction.decision_tool_selection_enabled: true` (or `OGMEM_EXTRACTION_DECISION_TOOL_SELECTION_ENABLED=true`), default `false`. On migration, existing decision or retrieval-only deployments retain native extraction without sending extraction context; deployments needing selection must explicitly enable it, independently of reranking and passage selection. Fast, deterministic and graph-activation paths remain unchanged.

Tool selection sends formatted conversation source text (including nearby context when used, or the current input batch for some profile extraction), the current user ID, tool usage statistics, and tool names, descriptions and type rules to the configured `decision` endpoint. Use an endpoint authorized to process these data.

The former `memory.extraction.read_probability_threshold` setting is unused and can be removed.

## Related Documentation

- [Configuration Reference (EN)](../../OGMEMORY_ENV_en.md) · [配置参考 (ZH)](../../OGMEMORY_ENV.md)
- [System Architecture & Design (EN)](../../architecture/README.md) · [系统架构设计 (ZH)](../../architecture/README_zh.md)
- [Features & Usage Guide (EN)](../../features_en.md) · [特性与用户使用指南 (ZH)](../../features.md)
