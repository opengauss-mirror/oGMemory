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

## Optional Retrieval Reranking

Configuring `decision` alone does not enable retrieval reranking. Enable it explicitly:

```yaml
retrieval:
  decision_rerank_enabled: true
```

- The switch defaults to `false` and requires a valid `decision` block when enabled.
- YAML takes precedence over `OGMEM_RETRIEVAL_DECISION_RERANK_ENABLED`.
- It applies independently of `fast`/`eager`/`lazy` extraction mode.
- Generic models (including `typesafe-ai/jev` and `multilingual`) retain the original single-request protocol, ranking without elimination. For `jev-1.14.0` and `typesafe-ai/jev-1.14.0`, only ACL-hydrated ordinary memories and summaries with nonblank bodies are scored; code, skills, graph neighbors and scene expansions are excluded. Fewer than two eligible candidates means no request.
- Each independent Noul question sends the title and body, plus current authorized `when` and `who` when nonempty (single line, up to 256 characters each); the query is shared in `state`. Use an endpoint authorized to process these data.
- Bodies up to 8,192 raw UTF-8 bytes are sent whole when the request fits. Otherwise, character-safe head/tail excerpts include `\n...\n` within that byte limit and retain at least one character at each end. All candidates are prepared and encoding-checked before any request. An impossible minimum excerpt or invalid input encoding falls back with zero requests. This only protects new reranker requests; it does not repair end-to-end Compose encoding or HTTP serialization.
- Capacity-checked batches use globally unique candidate keys. Each batch sends one request without automatic retries; each actual call is accounted independently.
- After all batches succeed, candidates are stably sorted by probability, retaining all scores >= 0.35 and at least the top three scored candidates (or all when fewer). Unscored items retain traversal order; native scores and admission/rendering budgets are preserved. Fixed-capacity models skip SQL graph, vector-free, hybrid lexical-only, and actual empty-query-vector retrieval before constructing a client. Generic models retain their previous behavior.
- Any batch failure returns the complete input list; operation deadline and usage persistence errors propagate. `timeout_seconds` remains a per-request timeout, so batching may increase total latency, cost and calls beyond one request. Authorized metadata replaces stale indexed `when`/`who`, including deletion. Removed stale time is also absent from rendered headings when reranking is disabled.

### Usage Accounting

- Decision usage reads non-negative integer `usage.input_tokens` and `usage.output_tokens` from the provider response. Their sum contributes to the known-token total, independently of generative LLM usage.
- Missing or invalid fields are marked as missing usage; available valid fields are retained without estimation.
- Provider/protocol failures record a failed call, and requests skipped by the switch or candidate count record no call. Responses without usage are not evidence of zero consumption.
- Persistent and in-memory model metrics expose a separate `decision` category with calls, failures, and missing-usage counts. No additional cache tokens are inferred or added.

## Extraction Modes

JEV tool selection on Eager and Lazy requires valid `decision` configuration and explicit `memory.extraction.decision_tool_selection_enabled: true` (or `OGMEM_EXTRACTION_DECISION_TOOL_SELECTION_ENABLED=true`), default `false`. On migration, existing decision or retrieval-only deployments retain native extraction without sending extraction context; deployments needing selection must explicitly enable it, independently of `retrieval.decision_rerank_enabled`. Fast, deterministic and graph-activation paths remain unchanged.

Tool selection sends formatted conversation source text (including nearby context when used, or the current input batch for some profile extraction), the current user ID, tool usage statistics, and tool names, descriptions and type rules to the configured `decision` endpoint. Use an endpoint authorized to process these data.

The former `memory.extraction.read_probability_threshold` setting is unused and can be removed.

## Related Documentation

- [Configuration Reference (EN)](../../OGMEMORY_ENV_en.md) · [配置参考 (ZH)](../../OGMEMORY_ENV.md)
- [System Architecture & Design (EN)](../../architecture/README.md) · [系统架构设计 (ZH)](../../architecture/README_zh.md)
- [Features & Usage Guide (EN)](../../features_en.md) · [特性与用户使用指南 (ZH)](../../features.md)
