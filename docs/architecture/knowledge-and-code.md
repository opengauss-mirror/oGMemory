# 代码理解与知识库资源设计

[架构设计总览](README_zh.md) · [文档中心](../README_zh.md)

本文描述 oGMemory 的两类外部内容理解子系统：**代码理解与精确编辑（`service/code_*`、`retrieval/code_*`）**，以及**知识库与文档资源管理（`server/document_resource_*`、`providers/resource_store/`）**。

---

## 1. 代码理解与精确编辑架构

### 1.1 受控工作区注册与增量同步

- **Fail-Closed 路径白名单**：`service/code_resource_lifecycle.py` 强制校验本地工作区路径必须位于 `features.code_workspace_allowed_roots` 规范前缀之下；配置为空时默认拒绝所有本地注册，且禁止配置系统根目录 `/`。单工作区文件数受 `features.code_resources_max_files`（默认 `5000`）约束。
- **独立同步子系统（`code_workspace_sync.py`）**：由 `features.code_sync_enabled` 独立控制（依赖 `code_resources_enabled: true`），支持三种触发模式与三级等待语义：
  - 触发模式：`hybrid`（定时监听 + 周期对账）、`manual`、`external_event`。
  - 等待语义：`accepted`（入队即返回）、`filesystem_complete`（文件扫描落盘完成）、`index_visible`（检索投影可见）。
  - 保护参数：`code_sync_debounce_seconds`、`code_sync_failure_backoff_seconds`、`code_sync_max_pending_roots`、`code_sync_run_timeout_seconds`。

### 1.2 四路融合检索与双运行模式

```mermaid
flowchart LR
    Q["代码检索查询 + scope<br/>(paths / glob_patterns / grep_terms)"] --> Mode{"code_retrieval.mode"}
    Mode -->|"full（持久化代码索引）"| F["4 路并行召回<br/>Semantic (0.33) · BM25 (0.17)<br/>Symbolic (0.17) · Graph (0.33)"]
    Mode -->|"candidate_local（请求内按需检索）"| CL["单工作区文件发现 → 源码分块<br/>→ 有界按需向量化与 4 路召回"]
    F & CL --> Fuse["Weighted RRF 融合<br/>(weighted_rrf / weighted_sum / sum)"]
    Fuse --> Render["片段渲染<br/>保留缩进 · 符号边界 · 装饰器 · 缺失行标记"]
```

- **进程静态模式**：`features.code_retrieval.mode` 在进程启动期生效（修改后需重启）：
  - `full`：面向已导入的持久化代码索引，查询延迟低。
  - `candidate_local`：面向单一注册工作区，在单次请求预算内（`candidate_discovery_deadline_ms`、`candidate_embedding_deadline_ms`、`candidate_request_deadline_ms`，MCP 默认上限 `mcp.candidate_search_default_deadline_ms: 90000`）动态发现文件、分块并执行有界向量化，无需预先全量建索引。
- **召回精度优化**：
  - 大类按成员切分并复用类图信息避免重复扫描；模块签名按顶层 AST 顺序提取。
  - `full` 与 `candidate_local` 统一完整源码过滤语义（同文件字面 AND + 块内完整词命中），在候选发现阶段提前应用路径与通配符范围过滤防止读取预算耗尽，并自动去重 Git 冲突索引中的重复路径。
  - 优先保留符号定义与显式点名模块；显式检索测试目录时提升同名测试模块内目标标识符排序（排除整行注释与配置赋值误加分），并保护驼峰标识符不被误拆分。
- **独立 MCP `search-edit` 工具集**：向 MCP 提供 `search-edit` 工具集，以紧凑单行头部与工作区相对路径输出命中，支持同会话未变更片段去重（`(unchanged, shown earlier)`，可通过 `include_seen: true` 复看），并自动启用支持 `edits` 批量修改与 LF/CRLF 适配的 `ogm_edit_file`。

### 1.3 精确源码编辑（`service/code_file_edit.py`）

- 默认关闭，需在配置中显式开启 `mcp.enable_code_edit_tools: true` 暴露 `ogm_edit_file`。
- 仅允许操作已授权注册工作区内的文件；基于精确内容锚点定位修改区域，严格隔离编辑定位符与行号/符号展示文本，定位冲突或边界不匹配时返回结构化可重试错误反馈。

---

## 2. 知识库与文档资源架构

### 2.1 独立运行时与权限模型

- **运行时解耦**：`DocumentResourceRuntime`（`server/document_resource_runtime.py`）复用 `AuthService` 与多租户账号控制面，独立于 `MemoryService` 运行。
- **两类知识库与成员 ACL（`knowledge_base_repository.py`）**：
  - **个人库（`private`）**：归属单一用户，仅所有者具备读、写与管理权限。
  - **共享库（`shared`）**：归属租户，通过 `knowledge_base_members` 表记录显式 `read` / `write` 成员授权，并绑定用户注册代际 `user_generation`（用户删号重建后旧授权自动失效，须重新授予）。
- **稳定文档 URI**：所有文档继承所属知识库权限，分配不可变资源 URI `ctx://{account_id}/resources/doc-{resource_id.hex}`。
- **数据库隔离**：知识库、成员授权、文档绑定和待清理上传在 SQL 层按账号及知识库权限约束。
  升级时通过账号、后端及数据集标识重建存量文档和待清理上传的知识库绑定。已配置的账号与数据集映射可用于恢复默认库。
  待核对的旧记录保留原后端、数据集和对象标识，管理员可以按账号找到 `knowledge_base_id` 为空的行。
  系统工作器在核对数据集后可按原绑定重试清理，成功后删除待清理记录。
  切换独立 schema 所有者前，由数据库管理员交接以上存量表的所有权，再启动服务执行升级。
  设置 `tenancy.enforce_db_isolation` 或 `OGMEM_ENFORCE_DB_ISOLATION` 为 `true` 后，文档资源运行时会检查连接是否使用普通应用角色。

### 2.2 统一 `DocumentBackend` 协议与 RAGFlow 适配

`DocumentBackend` 抽象 5 个核心原语：`ingest`、`status`、`download`、`delete`、`search`，由 `knowledge_base.mode` 为整套部署选定唯一后端：

| 模式 | 状态 | 机制说明 |
| --- | --- | --- |
| **`external`（`RagFlowDocumentBackend`）** | 可用 | 为每个知识库绑定独立 RAGFlow 私有数据集，凭据托管于服务端；检索按库内当前活动文档引用执行，并将命中片段投影为带 `DocumentResource.uri` 的 `ResourceChunk` |
| **`local`** | 返回 HTTP `503` | 当前未启用本地 AGFS 文档后端，生产文档管理请配置 `knowledge_base.mode: external` |

### 2.3 SQL CAS 文档替换与可靠异步清理

`document_resource_bindings` 表跟踪每份逻辑文档的当前活动远端引用 `document_id`、至多一个待清理旧引用 `retired_document_id` 及逻辑删除标记 `deleted`：

```mermaid
sequenceDiagram
    participant C as 客户端
    participant API as document_resource_api
    participant DB as SQL Bindings
    participant RF as RAGFlow Backend
    C->>API: PUT /api/v1/resources/documents/{id}
    API->>RF: 1. 上传新文件并触发解析（获取 new_doc_id）
    API->>DB: 2. SQL CAS 原子切换 active=new_doc_id, retired=old_doc_id（URI 不变）
    API-->>C: 3. 返回更新后文档资源状态
    API->>RF: 4. 异步清理 retired_document_id（失败则保留记录供后续操作补偿）
```

完整配置参数与 HTTP 接口清单见 [RAGFlow 外部知识库接入指南](../integrations/backends/ragflow.md) 与 [HTTP REST API 参考](../integrations/apis/http-rest.md)。
