# 代码理解与知识库文档指南

[特性使用指南](README_zh.md) · [文档中心](../README_zh.md) · [代码理解与知识库设计](../architecture/knowledge-and-code.md) · [RAGFlow 接入指南](../integrations/backends/ragflow.md)

本指南说明如何接入受白名单保护的代码工作区（四路融合检索与 MCP 精确编辑），以及如何基于外部 RAGFlow 后端管理个人与租户共享文档知识库。

---

## 1. 适用场景与能力边界

| 能力域 | 核心用途 | 前置与边界条件 |
| --- | --- | --- |
| **代码理解与精确编辑** | 将受控本地源码目录纳入同步索引，结合语义、BM25、符号与依赖图四路融合检索定位代码片段，并通过 MCP 执行精确编辑 | 必须显式配置 `features.code_workspace_allowed_roots`（Fail-Closed，不允许 `/`）；代码同步注册需账户 Admin Key。 |
| **知识库与文档资源** | 面向租户与个人的文档上传、异步解析、版本替换（保留原 URI）及权限隔离语义检索 | 必须启用 `auth.role_control_enabled: true` 并配置外部知识库 `knowledge_base.mode: external`（当前支持 RAGFlow）；默认 `local` 模式暂未开放文档操作，调用返回 **HTTP 503**。 |

---

## 2. 代码工作区同步、检索与精确编辑

### 2.1 白名单与检索模式配置

工作区路径注册遵循 **Fail-Closed 白名单** 原则：`code_workspace_allowed_roots` 为空时拒绝一切路径注册，禁止配置根目录 `/`。按使用频率选择两种检索模式：

- **`full`**：依赖持久化多路索引，适合常驻多仓库高频检索与编辑。
- **`candidate_local`**：面向单个以 `manual` 注册且关闭文件监听的工作区，在单次请求内按需计算候选向量，适合低运维成本的临时代码库分析。

```yaml
features:
  code_resources_enabled: true
  code_workspace_allowed_roots: ["/srv/workspaces/payment-service"]
  code_sync_enabled: true
  code_retrieval_enabled: true
  code_retrieval:
    mode: full                       # full（持久化索引）或 candidate_local（单工作区请求内候选向量）
    fusion_mode: weighted_rrf        # semantic(0.33) + bm25(0.17) + symbolic(0.17) + graph(0.33)
    result_limit: 5
    snippet_chars: 1200
    batch_chars: 8000

mcp:
  enable_code_edit_tools: true       # 开启常规 MCP 的 ogm_edit_file 编辑工具
  candidate_search_default_deadline_ms: 90000   # candidate_local 经 MCP 检索的默认超时（须小于客户端超时）
```

### 2.2 端到端体验：已对接 Coding Agent（MCP）与 HTTP 接口

#### 方式 A：通过已对接 MCP 的 Coding Agent 直接体验检索与编辑

管理员完成白名单配置与首次工作区注册（见下方步骤 1）后，在已接入 oGMemory MCP 的 Coding Agent（如 Claude Code、Codex、OpenClaw 等，详见 [MCP 服务端对接参考](../integrations/apis/mcp.md)）中即可直接通过自然语言指令体验：

1. **四路融合代码定位**：向 Agent 下达指令（如“在 `payment-svc` 仓库定位 `calculate_total` 的计费实现与调用位置”），Agent 调用 `ogm_search_code` 返回带文件路径、行号与上下文的代码片段。
2. **精确源码编辑（`ogm_edit_file`）**：
   - **常规 MCP 工具集**（需开启 `mcp.enable_code_edit_tools: true`）：Agent 将检索命中项的 `edit_target.locator` 原样传入 `ogm_edit_file`，配合唯一的 `old_string`、`new_string` 与可选 `replace_all` 执行精确替换。
   - **专用 `search-edit` 工具集**（`mcp.default_toolset: search-edit`，默认包含编辑能力）：Agent 向 `ogm_edit_file` 传入检索返回的相对 `path`（不含前导 `/` 与行号）与工作区 `root` slug，并支持批量 `edits`。
3. **编辑后索引刷新**：修改完成后在目标仓库通过 `git diff` 核对变更，调用 `/api/v1/resources/code/sync`（或依赖 `hybrid` 文件监听）刷新索引并再次检索确认。

#### 方式 B：通过 HTTP API 注册、同步与检索工作区

```bash
# 1. 注册工作区并等待索引可见（使用账户 Admin Key；持续监听可设 trigger_mode=hybrid, watch_enabled=true）
curl -fsS -X POST "$BASE/api/v1/resources/code/sync/registrations" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{
    "path": "/srv/workspaces/payment-service",
    "name": "payment-svc",
    "trigger_mode": "manual",
    "watch_enabled": false,
    "wait_mode": "index_visible"
  }'

# 2. 代码变更后手动触发同步（将 root_id 替换为步骤 1 返回值）
curl -fsS -X POST "$BASE/api/v1/resources/code/sync" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"root_id":"<root_id>","wait_mode":"index_visible"}'

# 3. 四路融合检索（支持按 scope.root_slugs / paths / glob_patterns / grep_terms 缩小范围）
curl -fsS -X POST "$BASE/api/v1/resources/code/search" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{
    "query": "calculate_total",
    "scope": {"root_slugs": ["payment-svc"]},
    "budget": {"result_limit": 5, "snippet_chars": 1200, "batch_chars": 3600},
    "agentId": "ops-agent"
  }'

# 4. 读取命中代码片段
curl -fsS -X POST "$BASE/api/v1/resources/code/snippet" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"uri":"<命中证据的 uri>","max_chars":1200,"agentId":"ops-agent"}'
```

**路径冲突与多副本部署约束**：
- 注册校验基于解析符号链接与 `..` 后的规范路径；新增路径不得与任意租户已有注册目录相同或互为父子目录（冲突返回 **HTTP 409** 且不暴露冲突方信息），独立兄弟目录可分别注册。
- HTTP AGFS 模式下，同一次注册请求须路由到同一持锁 AGFS 实例；跨版本升级期间应暂停注册入口并先巡检存量登记记录。

---

## 3. 知识库与文档资源管理（RAGFlow）

> [!IMPORTANT]
> 默认 `knowledge_base.mode: local` 的文档操作接口当前尚未启用，调用返回 **HTTP 503**（`Local knowledge base document operations are unavailable`）。生产与测试使用文档知识库前，须启用 RBAC 并接入外部 RAGFlow 服务。

### 3.1 外部 RAGFlow 配置

```yaml
auth:
  role_control_enabled: true

knowledge_base:
  mode: external                     # 也可通过 OGMEM_KNOWLEDGE_BASE_MODE=external 设置
  external:
    provider: ragflow                # OGMEM_KNOWLEDGE_BASE_EXTERNAL_PROVIDER
    base_url: "https://ragflow.example.com"  # OGMEM_KNOWLEDGE_BASE_EXTERNAL_BASE_URL
    # 外部 API Token 通过环境变量 OGMEM_KNOWLEDGE_BASE_EXTERNAL_API_KEY 提供
    account_namespaces:              # 可选：为租户绑定默认共享知识库的 RAGFlow dataset_id
      acme: "private-dataset-id"
```

### 3.2 目录、成员 ACL 与文档接口速查

| 方法与路径 | 权限与用途 |
| --- | --- |
| `GET /api/v1/knowledge-bases` | 列出当前身份有读权限的个人库（`private`）与账户共享库（`shared`）及权限摘要。 |
| `POST /api/v1/knowledge-bases` | 创建知识库：`visibility: "private"` 需已注册用户 Key；`visibility: "shared"` 需账户管理员或 ROOT。 |
| `PATCH / DELETE /api/v1/knowledge-bases/{knowledge_base_id}` | 有管理权限时重命名、更新成员或删除**空且非默认**的知识库。 |
| `GET /api/v1/knowledge-bases/{id}/members?q=...` | 查询共享库已授权成员与当前租户待选用户。 |
| `PUT / DELETE /api/v1/knowledge-bases/{id}/members/{user_id}` | 授予/变更共享库成员权限（`{"permission": "read" \| "write"}`）或撤销权限。 |
| `GET /api/v1/resources/documents/scope` | 查询当前密钥可访问的知识库租户范围（ROOT 可跨租户切换）。 |
| `GET / POST /api/v1/resources/documents?knowledge_base_id={id}` | 分页列出文档（`page`、`page_size` `1–100`）或通过 `multipart/form-data`（字段 `file`）上传文档并异步解析。 |
| `GET / PUT / DELETE /api/v1/resources/documents/{resource_id}?knowledge_base_id={id}` | 查询文档解析状态与分片数（`index_state`、`chunk_count`）、替换原文（保留原 `uri`）或删除文档。 |
| `GET /api/v1/resources/documents/{resource_id}/content?knowledge_base_id={id}` | 下载文档原始文件。 |
| `POST /api/v1/resources/documents/search?knowledge_base_id={id}` | 在指定知识库内检索（`query` 长度 `1–2000`，`limit` `1–100`），返回命中片段与文档来源。 |

### 3.3 端到端体验：记忆前台可视化管理、memoryBot 问答与 HTTP API

#### 方式 A：通过 Memory Viewer（`/memory-viewer/#knowledge`）与 memoryBot 直接体验

1. **在 Memory Viewer 管理知识库与检索片段**：打开 `/memory-viewer/#knowledge`（左侧 **资源管理**），点击「新建知识库」创建个人库或（管理员权限）账户共享库，在共享库中通过「成员管理」授予其他用户只读或读写权限；点击「上传文档」提交 PDF / Markdown 等文件，待右侧索引状态变为 **可检索** 且片段数大于 0 后，在顶部检索框输入关键词即可直接预览命中片段、下载原文、**替换原文**（保留原 `ctx://` URI）或删除文档。

![Memory Viewer 资源管理视图：展示共享知识库、片段检索结果及文档状态管理](images/viewer-knowledge.png)

2. **在 memoryBot 中开展带原文引用的文档问答**：进入 **memoryBot → 会话设置 → 知识库** 勾选目标个人库或共享库，保存并新建会话后提问，即可在流式回复下方的来源列表中直接核对文档名与引用原句（操作截图见 [Memory Viewer 与 memoryBot 操作指南](workbench-and-memorybot.md#33-前台全流程操作)）。

#### 方式 B：通过 HTTP API 创建知识库、上传与检索

```bash
# 1. 创建个人知识库并获取 knowledge_base_id
KB_ID=$(curl -fsS -X POST "$BASE/api/v1/knowledge-bases" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"name":"研发设计规范","visibility":"private"}' | jq -er '.id')

# 2. 上传文档并异步解析
curl -fsS -X POST "$BASE/api/v1/resources/documents?knowledge_base_id=$KB_ID" \
  -H "X-API-Key: $USER_KEY" -F "file=@release-spec.pdf"

# 3. 检查文档列表及 index_state / chunk_count 就绪后执行检索
curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/resources/documents?knowledge_base_id=$KB_ID&page=1&page_size=20"

curl -fsS -X POST "$BASE/api/v1/resources/documents/search?knowledge_base_id=$KB_ID" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"query":"容灾切换与放行条件","limit":5}'
```

---

## 4. 效果验证与常见问题排查

### 验收要点

1. **代码定位与编辑**：注册并同步至 `index_visible` 后检索目标符号，核对返回的文件路径、行号与代码片段；通过 `ogm_edit_file` 修改后查看工作区 `git diff`，重新同步并再次读取确认索引已更新。
2. **知识库检索与替换**：上传文档待解析完成且 `chunk_count > 0` 后，通过 `/resources/documents/search` 或 memoryBot 对话核对来源文档名与原句；使用 `PUT /api/v1/resources/documents/{resource_id}` 替换正文后，确认返回 `uri` 保持不变且检索返回新版内容。

### 常见问题排查

| 现象 | 根因与排查步骤 |
| --- | --- |
| 注册代码工作区被拒绝或返回 HTTP `409` | 核对目标规范路径（解析软链后）位于 `features.code_workspace_allowed_roots` 内；若报 `409`，检查该目录是否与已有注册目录相同或互为父子目录。 |
| 代码搜索无结果或超时 | 确认 `wait_mode=index_visible` 同步已完成，并通过 `scope.root_slugs` 限定实际注册的仓库名；`candidate_local` 模式下核对 `mcp.candidate_search_default_deadline_ms` 小于客户端 MCP 超时时间。 |
| 知识库接口返回 HTTP `503` | 确认 `ogmem.yaml` 已配置 `knowledge_base.mode: external`、外部 RAGFlow `base_url` 与环境变量 `OGMEM_KNOWLEDGE_BASE_EXTERNAL_API_KEY` 并已重启服务。 |
| 文档上传成功但检索为空 | 调用 `GET /api/v1/resources/documents?knowledge_base_id=...` 检查 `index_state` 与 `chunk_count`；在 memoryBot 中还需确认执行用户具备该库读权限且当前会话已勾选对应知识库。 |
