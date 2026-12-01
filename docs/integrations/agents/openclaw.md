# OpenClaw 对接指南

[外部集成总览](../README_zh.md) · [Agent 插件目录](README_zh.md) · [English](openclaw_en.md) | 中文

oGMemory 通过原生 Context Engine 插件（ID：`og-memory-context-engine`，类型：`context-engine`）接入 OpenClaw，提供自动预取与召回、增量轮次写回、两阶段上下文压缩接管、超大工具结果外置化与全量 Trace 采集。

## 1. 前置条件与安装

- Node.js 18+ 与已安装的 OpenClaw
- **remote 模式**（推荐）：已部署并可访问的 oGMemory HTTP 服务
- **local 模式**：本机可运行 AGFS 与 oGMemory Python 服务

```bash
cd plugins/openclaw
openclaw plugins install --link .
openclaw gateway restart
```

亦可通过 `ogmem onboard --mode plugin --agent openclaw` 生成可合并的配置补丁，详见[接入配置生成](plugin-config.md)。

## 2. 连接与配置

### 2.1 Remote 模式配置

`~/.openclaw/openclaw.json`：

```jsonc
{
  "plugins": {
    "slots": {
      "contextEngine": "og-memory-context-engine"
    },
    "entries": {
      "og-memory-context-engine": {
        "enabled": true,
        "hooks": {
          "allowConversationAccess": true
        },
        "config": {
          "mode": "remote",
          "memoryApiBaseUrl": "https://ogmemory.example.com",
          "authApiKey": "<tenant-key>",
          "authAccountId": "acct-1",
          "accountId": "acct-1",
          "userId": "user-1",
          "agentId": "openclaw",
          "autoCapture": true,
          "autoRecall": true,
          "traceTimeoutMs": 3000,
          "traceCaptureContent": true,
          "prefetchEnabled": true,
          "prefetchTopK": 5,
          "compactTakeoverEnabled": true,
          "summaryMaxChars": 4000,
          "shortTermIndexMode": "sync"
        }
      }
    }
  }
}
```

> `memoryApiBaseUrl` 不含 `/api/v1`。非内置插件**必须**在与 `config` 同级位置配置 `"hooks": {"allowConversationAccess": true}`，否则 OpenClaw 会阻止 `before_agent_run` / `agent_end` 读取原始 prompt 与回复文本。

### 2.2 Local 模式配置

Local 模式由 OpenClaw Gateway 在启动时自动检查并拉起 AGFS（默认 `1833`）与 ContextEngine HTTP 服务（默认 `8090`）。插件配置中显式填写的 LLM / Embedding 字段优先于 `projectRoot/config/ogmem.yaml` 中的同名字段：

```jsonc
{
  "plugins": {
    "slots": { "contextEngine": "og-memory-context-engine" },
    "entries": {
      "og-memory-context-engine": {
        "enabled": true,
        "hooks": { "allowConversationAccess": true },
        "config": {
          "mode": "local",
          "projectRoot": "/absolute/path/oGMemory",
          "agfsServerDir": "/absolute/path/oGMemory/agfs",
          "agfsDataDir": "/absolute/path/ogmemory-data",
          "agfsPort": 1833,
          "contextEnginePort": 8090,
          "startupTimeoutMs": 60000,
          "accountId": "acct-1",
          "userId": "user-1",
          "agentId": "openclaw",
          "llmProvider": "openai",
          "llmApiKey": "<model-key>",
          "llmBaseUrl": "https://api.openai.com/v1",
          "llmModel": "gpt-4o-mini",
          "embeddingProvider": "openai",
          "embeddingApiKey": "<embedding-key>",
          "embeddingBaseUrl": "https://api.openai.com/v1",
          "embeddingModel": "text-embedding-ada-002"
        }
      }
    }
  }
}
```

### 2.3 配置参数总表（`plugins/openclaw/openclaw.plugin.json`）

| 参数 | 模式 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `mode` | 全部 | — | `remote` | `local` 或 `remote` |
| `memoryApiBaseUrl` | remote | `OGMEM_API_URL` | `http://127.0.0.1:8090` | HTTP API 基址（不含 `/api/v1`） |
| `authApiKey` / `authAccountId` | remote | `OG_AUTH_API_KEY` / `OG_AUTH_ACCOUNT_ID` | 空 | 租户 API Key 与鉴权账户 |
| `accountId` / `userId` / `agentId` | 全部 | — | 配置值 | 默认租户、用户（可被消息 tag 覆盖）、Agent |
| `autoCapture` / `autoRecall` | 全部 | `OGMEM_AUTO_CAPTURE` / `OGMEM_AUTO_RECALL` | `true` | 独立控制 `ingest`/`afterTurn` 自动写入与 `assemble` 自动召回（不影响显式 `compact`、Trace 或工具结果外置化） |
| `prefetchEnabled` / `prefetchTopK` | 全部 | — | `false` / `5` | `compose` 前调用 `/prefetch` 预取候选 |
| `compactTakeoverEnabled` | 全部 | — | `true` | 是否由 oGMemory 接管最终压缩结果 |
| `summaryMaxChars` / `shortTermIndexMode` | 全部 | — | `4000` / `sync` | 压缩摘要上限与短时索引模式（`sync`/`async`/`off`） |
| `toolResultExternalizationEnabled` | 全部 | — | `false` | 启用超大工具结果外置化生命周期与重试（须与服务端保持一致） |
| `toolResultFirstViewExternalizationEnabled` | 全部 | `OGMEM_TOOL_RESULT_FIRST_VIEW_ENABLED` | `true` | 外置化开启时，在首次送入模型前改写符合条件的超大工具结果 |
| `toolResultFirstViewMinChars` | 全部 | `OGMEM_TOOL_RESULT_FIRST_VIEW_MIN_CHARS` | `20000` | 本地预过滤阈值（与服务端 `single_result_chars` 对齐） |
| `toolResultFirstViewStateDir` | 全部 | `OGMEM_TOOL_RESULT_FIRST_VIEW_STATE_DIR` | `OPENCLAW_STATE_DIR` 下 | 私有 `0700` 目录，用于保存跨插件加载周期的 HMAC Turn 租约 |
| `semanticTurnMode` | 全部 | — | `user_message` | 工具结果外置化生命周期模式 |
| `traceTimeoutMs` / `traceCaptureContent` | 全部 | — | `3000` / `true` | Trace 单次上报超时及是否包含脱敏内容 |
| `commitTokenThreshold` | 全部 | — | `20000` | 兼容字段；服务端抽取阈值实际由 `OGMEM_AFTER_TURN_THRESHOLD` 控制 |
| `agfsServerDir` / `agfsPort` / `agfsDataDir` | local | `AGFS_*` | `1833` | 本地 AGFS 源码、端口与数据目录 |
| `projectRoot` / `contextEnginePort` / `startupTimeoutMs` | local | `CONTEXTENGINE_*` | `8090` / `60000` | 本地 ContextEngine 路径、端口与启动超时 |
| `llmProvider` / `llmApiKey` / `llmBaseUrl` / `llmModel` | local | `CONTEXTENGINE_PROVIDER` / `OGMEM_*` | `mock` / `gpt-4o-mini` | 本地抽取模型配置（另支持 `llmReasoningEffort`、`llmIsReasoningModel`、`llmExtraBody`） |
| `embeddingProvider` / `embeddingApiKey` / `embeddingBaseUrl` / `embeddingModel` | local | `EMBEDDING_PROVIDER` / `OGMEM_EMBEDDING_*` | 继承 LLM | 本地向量模型配置 |

## 3. 验证与跨会话体验

运行插件自检、单元测试与服务端健康检查：

```bash
openclaw doctor
npm test --prefix plugins/openclaw
curl -fsS http://127.0.0.1:8090/api/v1/health
```

跨会话与压缩验收流程：

1. 第一轮对话中声明一条偏好并确认服务端 `/after_turn` 收到对话。
2. 新建会话提问同一主题，确认 `/compose` 返回 `retrievedEvidence` 或 `_ogmem` 消息。
3. 触发上下文压缩，确认 `prepareToken` 被消费且本地 compaction boundary 持久化成功。

## 4. 生命周期与运行机制

### 4.1 HTTP 鉴权与 Context Engine 生命周期

请求头自动附带 `X-API-Key`（配置时）、`X-Account-ID`（配置时）与 `X-User-ID`（存在时）。HTTP 超时：`after_turn` 为 300 秒，其余 Context Engine 接口为 120 秒，Trace 为 `traceTimeoutMs`。

| Context Engine 方法 | oGMemory HTTP 接口 | 行为与容错 |
| --- | --- | --- |
| `ingest(params)` | `POST /api/v1/ingest` | 原样追加消息到会话缓冲（受 `autoCapture` 控制） |
| `assemble(params)` | 可选 `POST /api/v1/prefetch` → `POST /api/v1/compose` | 按预算拼装记忆消息；服务不可用时 fail-open 返回原 `params.messages`（`estimatedTokens: 0`） |
| `afterTurn(params)` | `POST /api/v1/after_turn` | 增量缓冲与阈值抽取（受 `autoCapture` 控制） |
| `compact(params)` | `POST /api/v1/prepare_compaction` →（若接管）`POST /api/v1/compact` | 先抽取未处理消息并签发一次性 `prepareToken`；`compactTakeoverEnabled=true` 时由 oGMemory 生成摘要并写入 OpenClaw 本地 compaction boundary；`false` 时将最终压缩委托给 OpenClaw runtime |
| `dispose()` | `POST /api/v1/dispose` | 释放当前 session 资源并派发未处理消息的后台刷新 |

### 4.2 压缩失败显式上报机制

- `prepare_compaction` 与 `compact` 调用启用 `structuredFailures: true`：当服务端返回 `HTTP >= 400`、错误字段或 `status: "transport_error"` 时，插件不再静默吞错，而是抛出包含具体原因的错误。
- 在接管模式下（`compactTakeoverEnabled=true`），后端 `/compact` 成功后，插件会通过宿主 `openclaw/plugin-sdk/agent-sessions`（或兼容包 `@mariozechner/pi-coding-agent`）的 `SessionManager` 将 `summary`、`tokensBefore` 与 `firstKeptEntryId` 持久化到本地会话边界。
- 若本地 compaction boundary 持久化失败（例如缺少 `sessionFile`/`tokensBefore`、`SessionManager` 不可用、会话无活跃 leaf 或未确认 `firstKeptEntryId`/`compactionEntryId`），插件会记录错误日志并显式返回：
  ```json
  {
    "ok": false,
    "compacted": false,
    "reason": "oGMemory backend compact completed; local compaction boundary failed: <error>"
  }
  ```
  从而确保 OpenClaw 不会把未落盘的本地压缩边界误判为压缩成功。

### 4.3 Trace Hook 映射

| OpenClaw Hook | Canonical `event_type` |
| --- | --- |
| `session_start` | `session_start` |
| `before_agent_run` | `user_message` |
| `before_tool_call` | `tool_start` |
| `after_tool_call`（成功 / 失败） | `tool_success` / `tool_failure` |
| `agent_end` | `turn_end` |
| `before_compaction` | `pre_compact` |
| `session_end` | `session_end` |

Trace 非阻塞上报到 `POST /api/v1/trace/events`，每事件最多尝试 2 次，内容上传前脱敏，失败仅记日志不阻塞主对话。

## 5. 故障排查与维护

- **Hook 未收到原始对话文本**：确认 `plugins.entries.og-memory-context-engine.hooks.allowConversationAccess` 已设为 `true` 并重启 Gateway。
- **工具结果外置化未生效**：核对客户端 `toolResultExternalizationEnabled` 与服务端配置开关一致，且 `toolResultFirstViewMinChars` 与服务端 `single_result_chars` 对齐。
- **本地压缩边界失败**：查看返回对象中的 `reason` 字段与 OpenClaw 日志，确认 `sessionFile`、`tokensBefore` 与宿主 `SessionManager` 均可用。
- **切回默认 Context Engine**：从 `plugins.slots.contextEngine` 移除 `og-memory-context-engine`，禁用该 entry 后重启 OpenClaw。
