# Python API 对接参考

[接入总览](../README_zh.md) · [English](python-api_en.md) | 中文

## 1. 安装与配置

`psycopg2-binary` 已包含在核心依赖中，安装基础包即可同时使用 AGFS 与 SQL（openGauss / PostgreSQL）存储：

```bash
pip install -e .
cp config/ogmem.reference.yaml config/ogmem.yaml
```

按需安装可选依赖（例如 `.[chroma]`、`.[milvus]`、`.[deterministic]`、`.[deepagents]`、`.[e2e]`）：

```yaml
storage:
  backend: sql
  dialect: opengauss  # opengauss 或 postgresql
  connection_string: "host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=CHANGE_ME"

llm:
  provider: openai
  model: gpt-4o-mini
```

LLM、Embedding 与存储参数也可通过环境变量覆盖，见[配置参考](../../OGMEMORY_ENV.md)。

Python 提供两层入口：

- `MemoryService`：自动根据 `OgMemConfig` 组装存储、LLM、Embedding、索引、Outbox 与 SessionManager；**生产优先使用**。
- `MemoryWriteAPI`、`ReadAPI`：依赖注入式底层 API；适合自定义组件编排。

---

## 2. `RequestContext`

所有底层读写均须传入 `RequestContext`：

```python
from core.models import RequestContext, Role

ctx = RequestContext(
    account_id="acct-1",
    user_id="user-1",
    agent_id="agent-1",
    session_id="session-1",
    trace_id="trace-1",
    role=Role.MEMBER,
    visible_owner_spaces=("user:user-1", "agent:agent-1"),
)
```

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `account_id` | string | 是 | 租户边界 |
| `user_id` | string | 是 | 用户作用域 |
| `agent_id` | string | 是 | Agent 作用域 |
| `session_id` | string | 是 | 会话 ID |
| `trace_id` | string | 是 | 调用链 ID |
| `role` | `Role` / string | 否 | 默认 `Role.MEMBER` |
| `visible_owner_spaces` | tuple | 否 | 允许检索的 `user:` / `agent:` 空间 |

不要跨用户复用 `RequestContext`。

---

## 3. 高层入口：`MemoryService`

### 3.1 初始化与上下文构造

```python
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService

config = OgMemConfig.load("config/ogmem.yaml")
memory = MemoryService(config=config)

params = {
    "accountId": "acct-1",
    "userId": "user-1",
    "agentId": "agent-1",
    "sessionId": "session-1",
}
ctx = memory.build_context(params)
```

- `MemoryService` 延迟初始化依赖，首次读写时建立存储、索引与模型连接。
- `build_context(params, identity=None) -> RequestContext`：`sessionId` 缺省为 `unknown`，其余身份字段缺省取配置值；传入 `ResolvedIdentity` 时执行角色与 Agent 可见性检查。

### 3.2 `compose`、`after_turn`、两阶段 `compact` 与 `dispose`

```python
# 1. 检索并组装本轮上下文（参数与响应字段同 HTTP POST /api/v1/compose）
composed = memory.compose({
    **params,
    "_ctx": ctx,
    "prompt": "用户偏好的开发语言是什么？",
    "messages": [{"role": "user", "content": "用户偏好的开发语言是什么？"}],
    "tokenBudget": 32000,
})
model_messages = composed["messages"]

# 2. 轮次写回（状态：accumulating / processing / completed / no_new_messages）
write_res = memory.after_turn({
    **params,
    "_ctx": ctx,
    "messages": [
        {"role": "user", "content": "以后 Python 项目统一使用 uv。"},
        {"role": "assistant", "content": "收到。"},
    ],
    "forceExtract": True,
})

# 3. 两阶段压缩（prepareToken 仅可消费一次，重复使用抛 ValueError）
prepared = memory.prepare_compaction({**params, "_ctx": ctx})
compacted = memory.compact({
    **params,
    "_ctx": ctx,
    "prepareToken": prepared["prepareToken"],
    "tokenBudget": 32000,
    "summaryMaxChars": 4000,
    "shortTermIndexMode": "sync",
})

# 4. 会话结束与优雅关闭
memory.dispose({**params, "_ctx": ctx})
memory.wait_until_idle({**params, "_ctx": ctx})
memory.shutdown()
```

`_ctx` 仅在 Python 进程内使用，不序列化到 HTTP。`dispose()` 非阻塞；退出进程前应先调用 `wait_until_idle()` 等待待处理记忆落盘，再调用 `shutdown()` 释放线程池、连接池与后台 worker。

### 3.3 反馈提交与受控宿主运行（`submit_feedback` / `feedback_run`）

在 SQL 存储且开启 `memory_evolution.feedback_observation_enabled: true`（等效环境变量 `OGMEM_FEEDBACK_OBSERVATION_ENABLED=true`，见[配置参考](../../OGMEMORY_ENV.md)）时，`MemoryService` 提供两个反馈入口：

- `memory.submit_feedback({"_ctx": ctx, "assessment": ...})`：提交用户评估（服务端强制写入 `source_tier="user"`），返回 `{"ok": True, "assessment_id": "..."}`。
- `memory.feedback_run(ctx, registration, next_sequence, snapshot=None)`（封装 `server.feedback.controlled_run`）：受控宿主上下文管理器，用于冻结任务运行注册并绑定进程内宿主作用域；`receipt`（注入回执）**仅允许在该上下文内提交**，普通调用提交 `receipt` 会抛出 `AccessDeniedError`。
- `compose(..., include_feedback_ids=True)` 返回的 `retrieval_id` 与 `items[].item_id` 均为可选字段（仅在清单持久化成功且存在可评价条目时附加）；无标识或无可评价条目时应跳过提交，不要视作调用失败。
- 每次新建评价须生成唯一的 `event_id`；仅重试同一笔提交时保留原 `event_id` 与载荷（同键异载荷会抛 `ValueError`）。

```python
from uuid import uuid4

composed = memory.compose({
    **params, "_ctx": ctx, "prompt": "导出报表步骤",
    "messages": [{"role": "user", "content": "导出报表步骤"}],
    "include_feedback_ids": True,
})
retrieval_id = composed.get("retrieval_id")
items = composed.get("items") or []
item_id = items[0].get("item_id") if items else None
if retrieval_id and item_id:
    event_id = f"fb-{uuid4().hex}"  # 仅在重试同一笔提交时复用原 event_id 与载荷
    memory.submit_feedback({
        "_ctx": ctx,
        "assessment": {
            "event_id": event_id, "subject_type": "item", "subject_id": item_id,
            "retrieval_id": retrieval_id, "item_id": item_id, "verdict": "useful",
        },
    })
```

---

## 4. `MemoryWriteAPI`

生产环境优先通过 `write_api = memory.get_write_api()` 获取已装配 Outbox、索引和 Embedder 的实例；自定义组件时可直接构造：

```python
from fs.sql_adapter import SQLContextFS
from providers.config import ProviderConfig
from service.api import MemoryWriteAPI

provider = ProviderConfig.from_env()
fs = SQLContextFS(
    connection_string="host=127.0.0.1 port=5432 dbname=ogmemory user=postgres password=postgres"
)
write_api = MemoryWriteAPI(
    fs=fs,
    llm=provider.create_llm(),
    outbox_store=None,
    schema_registry=None,
    vector_index=None,
    embedder=None,
    uri_resolver=None,
    internal_tool_usage_tracker=None,
    extraction_mode="eager",  # 直接构造默认 eager；服务端部署默认 fast
)
```

### 核心方法

| 方法 | 说明 |
| --- | --- |
| `commit_session(messages, ctx, confidence_threshold=0.5, wait=True, session_time=None, session_summary="", tool_stats_text="", archive_id=None)` | 抽取候选、过滤并落盘，返回 `archive_id`、`candidates_extracted`、`writes_completed`、`plans` 等 |
| `commit_session_async(messages, ctx, confidence_threshold=0.5)` / `get_task_status(task_id)` | 后台提交会话并轮询 `processing` / `completed` / `failed` 状态 |
| `write_memory(candidate, ctx)` / `write_memories(candidates, ctx, parallel=True)` | 直接写入结构化 `CandidateMemory`（必填：`category`、`owner_scope`[`user`/`agent`]、`routing_key`、`abstract`、`overview`、`content`、`confidence`[`0.0–1.0`]），跳过 LLM 抽取 |
| `write_raw_chunk(messages, ctx, chunk_index=0, session_id=..., session_time=...)` | 将原始对话片段写入 `session_archive`，返回 `{"action": "create\|merge\|skip", "target_uri": "..."}` |

---

## 5. `ReadAPI`

生产环境通过 `read_api = memory.get_read_api()` 获取：

### 5.1 `search_memory`

```python
result = read_api.search_memory(
    query="Python 包管理偏好",
    ctx=ctx,
    top_k=5,
    categories=["preference", "pattern"],
    target_uri=None,
    session_archive=None,
    score_threshold=0.2,
    include_debug=False,
    mode="QUICK",  # QUICK 或 THINKING
    fill_content_for_top_k=3,
)

for hit in result.hits:
    print(hit.uri, hit.score, hit.abstract, hit.content_excerpt)
```

- `SearchMemoryResult` 包含 `request_id`、`query`、`typed_queries`、`hits`、`trace` 及可选 `message_evidence`。
- 当服务端配置 `memory.extraction.engine: deterministic` 时，通过 `memory.get_read_api()` 执行的非定向查询可在 `result.message_evidence` 中读取原始消息证据与已核验事实；常规 `memory.compose(params)` 会将同一证据检索路径按预算并入 `retrievedEvidence`。
- 每个 `RetrievedBlock` 包含 `uri`、`score`、`ranking_score`、`category`、`owner_space`、`abstract`、`overview`、`content_excerpt`、`relations`、`metadata`。

### 5.2 `read_memory` 与 `read_memories`

```python
block = read_api.read_memory(uri=result.hits[0].uri, ctx=ctx)
print(block.content_excerpt)
```

`ReadAPI` 使用内部 `ctx://` URI；面向外部客户端的 `ogmemory://` 转换由 HTTP/MCP 层负责。

---

## 6. 完整进程内 Agent 示例

```python
from providers.unified_config import OgMemConfig
from server.memory_service import MemoryService

memory = MemoryService(OgMemConfig.load("config/ogmem.yaml"))
identity = {
    "accountId": "acct-1",
    "userId": "user-1",
    "agentId": "agent-1",
    "sessionId": "session-1",
}
ctx = memory.build_context(identity)

def before_model(prompt: str, history: list[dict]) -> list[dict]:
    return memory.compose({
        **identity,
        "_ctx": ctx,
        "prompt": prompt,
        "messages": history + [{"role": "user", "content": prompt}],
    })["messages"]

def after_model(prompt: str, answer: str) -> dict:
    return memory.after_turn({
        **identity,
        "_ctx": ctx,
        "messages": [
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": answer},
        ],
    })

try:
    messages_for_model = before_model("继续昨天的任务", [])
    answer = "..."  # 替换为模型调用
    after_model("继续昨天的任务", answer)
finally:
    memory.dispose({**identity, "_ctx": ctx})
    memory.wait_until_idle({**identity, "_ctx": ctx})
    memory.shutdown()
```
