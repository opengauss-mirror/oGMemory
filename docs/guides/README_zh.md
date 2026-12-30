# 特性使用指南

[English](README.md) · [文档中心](../README_zh.md) · [特性能力总览](../features.md)

本目录按核心能力域提供端到端操作指南，涵盖选型对比、服务配置、HTTP/MCP/CLI 与前台操作流程、验收标准及常见故障排查。首次部署请先完成 [快速开始](../QUICKSTART_zh.md)，启用多租户鉴权请先按 [多租户权限、Agent 共享与团队空间指南](spaces-and-rbac.md#2-启用角色控制与租户初始化) 初始化租户并签发 API Key。

---

## 专题指南与体验方式导航

oGMemory 的全部特性可通过三类入口体验：**已对接的 Agent 客户端**（OpenClaw、Claude Code、Codex、OpenCode、DeepSeek Harness、Hermes、QwenPaw、DeepAgents 或 MCP 客户端）、**记忆前台**（Memory Viewer `/memory-viewer/` 与 memoryBot `/bot`），以及面向底层运维与多模态流水线的 **CLI / HTTP / SDK**：

| 能力域 | 推荐体验入口 | 覆盖能力与主要观测点 |
| --- | --- | --- |
| [记忆生命周期管理指南](memory-lifecycle.md) | **已对接 Agent** + **记忆前台** + CLI/API | Agent 跨会话写入与事实更正、Memory Viewer 目录树（L0/L1/L2）与 Dreaming 元数据核对、memoryBot/MCP 遗忘、AGFS CacheFS 读加速观测 |
| [记忆检索与上下文治理指南](retrieval-and-context.md) | **已对接 Agent** + **记忆前台** + API | Memory Viewer 语义/混合检索预览、Agent 分层召回（L0→L1→L2）、混合 BM25 / 无向量 / JEV 重排与片段筛选、宿主压缩 Hook / 两阶段压缩与超长工具结果外置化 |
| [技能沉淀与 Agent 经验记忆指南](skills-and-agent-memory.md) | **已对接 Agent** + **记忆前台** + CLI | Viewer **Agent Skill** 浏览 `imported`/`generated` 技能、Agent 执行轨迹自动沉淀与 `ogmem skill sync` 同步复用、Agent 工具与经验记忆（`tool_evidence` / `experience`）召回 |
| [记忆关系图与场景记忆指南](graph-and-scenes.md) | **已对接 Agent** + **记忆前台** + API | Agent 依赖链跨轮次写入与 1/2 跳扩展召回、Memory Viewer **场景记忆（`#scenes`）**浏览时间脉络与关联成员、场景热更新与自动聚类 |
| [代码理解与知识库文档指南](code-and-knowledge.md) | **已对接 Coding Agent（MCP）** + **记忆前台** | Coding Agent 经 MCP 调用 `ogm_search_code` / `ogm_edit_file` 完成源码定位与精确编辑；Viewer **资源管理（`#knowledge`）**与 memoryBot 可视化管理知识库、权限与文档检索 |
| [多模态抽取与 M3 长视频记忆指南](multimodal-and-m3.md) | **Python SDK / HTTP / CLI** | 13 个内置多模态算子、进程内三层图证据链回溯、HTTP 并行/条件 DAG 流水线、独立 CV 人脸检测服务与 M3 长视频 ReAct 问答（当前无独立浏览器前端） |
| [多租户权限、Agent 共享与团队空间指南](spaces-and-rbac.md) | **记忆前台** + **已对接 Agent** | Viewer 租户管理与团队空间六步可视化配置（成员/来源/规则/检索/ACL）；成员在各自 Agent 中通过 MCP `search_shared_memory` 或共享 Agent 名单跨会话共享经验 |
| [记忆计费与配额指南（Memory Credits）](billing-credits.md) | **CLI / HTTP** | Memory Credits 双账本计量、默认费率卡、三角色账单与存储计量、渐进式配额与 HMAC Webhook、ROOT 成本毛利分析与对账重建 |
| [Memory Viewer 与 memoryBot 操作指南](workbench-and-memorybot.md) | **记忆前台（浏览器直接体验）** | Memory Viewer 控制台/监控/任务中心/租户管理等主要视图；memoryBot 资料问答、原文引用、5 类模板、定时计划与显式记忆维护 |

---

## 通用前置约定

### 1. 环境变量与凭据

各专题指南中的 Shell 示例默认采用以下环境变量，实际执行时替换为目标环境地址与已签发密钥：

```bash
export BASE="http://127.0.0.1:8090"     # 主业务 HTTP 服务基址（不含 /api/v1）
export USER_KEY="<普通用户或成员 API Key>"
export ADMIN_KEY="<租户管理员 API Key>"  # 仅租户管理、代码同步、技能发布、共享库管理需要
export ROOT_KEY="<部署管理员 Root Key>"  # 仅部署管理员创建租户与全局管理需要
```

- 解析 JSON 响应的示例依赖 `jq`。
- 修改 `ogmem.yaml` 后需重启对应服务进程生效；支持热更新的参数（如 `PUT /api/v1/scenes/configuration`）会在文中单独标明。

### 2. 两类 URI 格式区分

oGMemory 在不同接口层使用两类 URI，调用时请按接口返回原样传递，切勿混用：

| URI 格式 | 典型示例 | 适用接口 |
| --- | --- | --- |
| **`ogmemory://` 逻辑 URI** | `ogmemory://memories/preference/pref-001` | `GET /api/v1/memories`、`POST /api/v1/memories/query`、`/memories/read`、`/memories/delete` 及对应 MCP 工具 |
| **`ctx://` 规范存储 URI** | `ctx://acme/users/bob/memories/entities/order-svc` | ContextFS 目录树、Memory Viewer 详情、Dreaming 时态读/恢复（`/api/v1/call/*`）、场景 `member_uris` |

---

## 客户端接入与 MCP 权限速查

各客户端共用同一套租户、用户、Agent 身份与 API Key，在不同终端间无缝共享长期记忆：

| 接入方式 | 协议 / 入口 | 详细文档 |
| --- | --- | --- |
| HTTP REST | `/api/v1/*` 生命周期、检索与管理接口 | [HTTP REST API 参考](../integrations/apis/http-rest.md) |
| Python SDK | `MemoryService`、`MemoryWriteAPI`、`ReadAPI` | [Python API 参考](../integrations/apis/python-api.md) |
| MCP Server | stdio、Streamable HTTP（`/mcp`）、SSE | [MCP 服务端对接参考](../integrations/apis/mcp.md) |
| Python 框架中间件 | LangChain Deep Agents（`plugins.deepagents.OGMemoryMiddleware`） | [Deep Agents 对接指南](../integrations/apis/deepagents.md) |
| 原生 Agent 插件 | OpenClaw、Claude Code、Codex、ZCode、OpenCode、DeepSeek Harness、Hermes、QwenPaw、通用 Agent Plugin | [AI Agent 接入总览](../integrations/agents/README_zh.md) |

### 导出客户端配置与配置 MCP 权限

可通过统一命令行导出指定客户端的连接配置与安装说明（`--agent` 支持 `mcp`、`openclaw`、`claude-code`、`codex`、`zcode`、`opencode`、`deepseek-harness`、`hermes`、`deepagents`、`agent-plugins`）：

```bash
ogmem onboard --mode plugin --agent mcp --non-interactive \
  --ogmem-url "http://127.0.0.1:8090" \
  --mcp-url "http://127.0.0.1:8091/mcp" \
  --ogmem-api-key-env OG_AUTH_API_KEY \
  --account-id acme --user-id bob --agent-id ops-agent \
  --output-dir ./client-config
```

MCP 服务端默认开放只读工具集；如需允许客户端写入记忆、软归档删除或编辑代码，须在 `ogmem.yaml` 中显式启用（跨主机访问时同步配置 `allowed_hosts`）：

```yaml
mcp:
  enabled: true
  default_toolset: read-write        # read-only / read-write / all / search-edit
  enable_write_tools: true
  enable_delete_tools: false         # 按需开启 ogm_delete_memory / ogm_delete_skill
  enable_code_edit_tools: false      # 按需开启 ogm_edit_file
  allowed_hosts: ["127.0.0.1", "localhost"]
```
