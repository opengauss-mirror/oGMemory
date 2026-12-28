# RAGFlow 外部知识库接入指南

[外部集成总览](../README_zh.md) · [数据库与外部后端](README_zh.md) · [English](ragflow_en.md) | 中文

oGMemory 通过统一的 `DocumentBackend` 抽象对接外部 **RAGFlow** 服务，提供租户隔离的个人知识库与共享知识库、成员读写 ACL、文档上传/替换/下载及片段检索，并在服务端托管外部凭据。

---

## 1. 配置 `knowledge_base`

在 `config/ogmem.yaml` 中启用 `external` 模式并指定 `ragflow` 提供方：

```yaml
knowledge_base:
  mode: external
  external:
    provider: ragflow
    base_url: "https://ragflow.example.com"
    # 可选：为指定租户绑定既有 RAGFlow 私有数据集 ID
    # account_namespaces:
    #   acme: "private-dataset-id"
```

通过环境变量注入敏感凭据与可选覆盖项（不将 API Key 写入仓库配置文件）：

| 环境变量 | 必填 | 说明 |
| --- | :---: | --- |
| `OGMEM_KNOWLEDGE_BASE_MODE` | 否 | 设为 `external` 启用外部知识库（默认 `local`，当前返回 HTTP `503`） |
| `OGMEM_KNOWLEDGE_BASE_EXTERNAL_PROVIDER` | 否 | 外部知识库提供方，支持 `ragflow` |
| `OGMEM_KNOWLEDGE_BASE_EXTERNAL_BASE_URL` | 是 | RAGFlow 服务基址（生产建议使用 HTTPS） |
| `OGMEM_KNOWLEDGE_BASE_EXTERNAL_REQUEST_TIMEOUT_SECONDS` | 否 | 单次外部 HTTP 请求超时（秒，默认 `10.0`） |
| `OGMEM_KNOWLEDGE_BASE_EXTERNAL_API_KEY` | 是 | RAGFlow 服务端 API Key |
| `OGMEM_KNOWLEDGE_BASE_EXTERNAL_ACCOUNT_NAMESPACES` | 否 | JSON 映射，按 `account_id` 指定数据集命名空间 |

> **运行边界**：`knowledge_base.mode` 为整套部署选定唯一文档后端；`local` 模式当前返回 HTTP `503`，生产文档管理请配置为 `external`。

---

## 2. 权限模型与生命周期

- **个人库（`private`）与共享库（`shared`）**：
  - 个人库归属单个用户，仅本人可读写管理。
  - 共享库归属租户，通过 `knowledge_base_members` 记录显式 `read` / `write` 成员授权，并绑定用户 `user_generation`（用户删除重建后自动失效，需重新授权）。
- **稳定资源 URI 与无感替换**：
  - 每份文档分配稳定标识 `ctx://{account_id}/resources/doc-{resource_id.hex}`。
  - 通过 `PUT /api/v1/resources/documents/{id}` 替换文档时保持 URI 不变：服务端先向 RAGFlow 上传并触发新文件解析，再通过 SQL CAS 原子切换活动绑定，并异步清理旧远端文档。

---

## 3. 核心 HTTP 接口

所有接口遵循 oGMemory 多租户鉴权头规范（详见 [HTTP REST API 参考](../apis/http-rest.md)）：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` / `POST` | `/api/v1/knowledge-bases` | 列出可见知识库 / 创建个人或共享知识库 |
| `PATCH` / `DELETE` | `/api/v1/knowledge-bases/{kb_id}` | 重命名或删除空知识库 |
| `GET` / `PUT` / `DELETE` | `/api/v1/knowledge-bases/{kb_id}/members` | 查询、授予或撤销共享库成员 `read`/`write` 权限 |
| `GET` / `POST` | `/api/v1/resources/documents` | 分页列举文档（可选 `?knowledge_base_id=<uuid>`）/ 上传文档 |
| `GET` / `PUT` / `DELETE` | `/api/v1/resources/documents/{id}` | 查询文档状态 / 原地 CAS 替换 / 删除文档 |
| `GET` | `/api/v1/resources/documents/{id}/download` | 经服务端鉴权代理下载原文 |
| `POST` | `/api/v1/resources/documents/search` | 按授权知识库范围检索并返回带 `DocumentResource.uri` 的片段 |

可视化管理入口位于 Memory Viewer 的 **`/memory-viewer/#knowledge`**（详见 [特性与用户使用指南](../../features.md)）。

---

## 4. 联调烟雾验证

使用仓库自带端到端脚本验证真实 RAGFlow 上传、解析轮询、替换、下载与检索链路：

```bash
python tests/e2e/run_resource_ragflow_smoke.py
```

详细参数与前置环境变量见 [端到端测试与记忆评测指南](../../testing/README_zh.md)，内部状态机与清理设计见 [代码理解与知识库资源设计](../../architecture/knowledge-and-code.md)。
