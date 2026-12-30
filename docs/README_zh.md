# oGMemory 文档中心

[English](README.md) | 中文

**oGMemory** 是面向 AI Agent 的上下文生命周期与长期记忆基础设施，涵盖 Schema 驱动抽取、Dreaming 后台整合、L0/L1/L2 分层与原生 BM25 混合检索、多租户 RBAC、技能沉淀、代码与知识库资源、团队共享空间、Memory Viewer 可视化管理台及 memoryBot 长期记忆助手。

```mermaid
flowchart LR
    START["1. 快速开始与配置<br/>Quickstart · YAML/环境变量"] --> GUIDE["2. 特性使用指南<br/>9 大专题操作手册 · 特性总览"]
    START --> ARCH["3. 软件架构设计<br/>13 域总览 · 10 篇详细设计"]
    START --> DEPLOY["4. 部署与运维<br/>本地 · Compose · ARM64 · 运维"]
    DEPLOY --> INTEG["5. 外部集成<br/>Agent · 数据库与后端 · API/MCP"]
    INTEG --> TEST["6. 端到端测试与评测<br/>E2E 套件 · 记忆评测 · 基准报告"]
```

---

## 按角色快速导航

| 你的角色 | 推荐阅读路径 |
| --- | --- |
| **Agent / 应用开发者** | [快速开始](QUICKSTART_zh.md) → [特性使用指南](guides/README_zh.md) → [AI Agent 接入总览](integrations/agents/README_zh.md) → [API 与标准协议](integrations/apis/README_zh.md) |
| **平台 / 运维工程师** | [部署与运维总览](deployment/README_zh.md) → [数据库与外部后端](integrations/backends/README_zh.md) → [配置参考](OGMEMORY_ENV.md) → [部署运维指南](deployment/deployment_operations_guide.md) |
| **团队管理员 / 业务用户** | [特性使用指南](guides/README_zh.md) → [多租户权限与团队空间](guides/spaces-and-rbac.md) → [Memory Viewer 与 memoryBot](guides/workbench-and-memorybot.md) |
| **架构师 / 贡献者** | [软件架构与设计文档总览](architecture/README_zh.md) → [仓库目录结构](architecture/repository-layout.md) → [端到端测试与评测指南](testing/README_zh.md) |

---

## 1. 快速开始与配置

覆盖本地安装诊断、首次启动验证、全量 YAML/环境变量配置以及参考模板说明。

| 文档 | 说明 |
| --- | --- |
| [快速开始](QUICKSTART_zh.md) · [English](QUICKSTART.md) | 通过 `ogmem onboard` 本地启动、端到端 `after_turn` → `compose` 跨会话验证、Memory Viewer 访问与 `ogmem` CLI 子命令速查。 |
| [配置参考](OGMEMORY_ENV.md) · [English](OGMEMORY_ENV_en.md) | 完整 YAML 与 `OGMEM_*` 环境变量对照表、`pyproject.toml` 可选扩展、openGauss 7.0.0-RC2/RC3/LTS 版本兼容矩阵、AGFS CacheFS/PathLock 与并发调优参数。 |
| [`config/ogmem.reference.yaml`](../config/ogmem.reference.yaml) | 本地与容器部署共用的完整注释 YAML 配置模板。 |
| [配置目录说明](../config/README.md) | 配置文件结构、分层检索展开优先级与 AGFS/算子参考模板。 |

---

## 2. 特性使用指南（`guides/`）

面向开发者、管理员与业务用户的分域操作手册，按“适用场景与选型 → 前置配置 → 端到端操作流程 → 效果验证 → 常见问题排查”组织：

| 文档 | 说明 |
| --- | --- |
| [特性使用指南总览](guides/README_zh.md) · [English](guides/README.md) | 9 大特性域选型导航、通用环境变量与 URI 约定、客户端接入及 MCP 权限速查。 |
| [记忆生命周期管理指南](guides/memory-lifecycle.md) | 显式与轮次写入、4 种抽取引擎选型、Dreaming 后台整理与时态读写、分页遗忘与 AGFS CacheFS 读加速。 |
| [记忆检索与上下文治理指南](guides/retrieval-and-context.md) | L0/L1/L2 分层读取、混合检索（BM25 / FTS5）、无向量模式、JEV 重排与片段筛选、两阶段压缩、大工具结果外置化与输出过滤。 |
| [技能沉淀与 Agent 经验记忆指南](guides/skills-and-agent-memory.md) | Agent Skill 校验与上传（JSON / ZIP）、轨迹自动沉淀（Worked Examples IR）、`ogmem skill sync` 与 `agent_memory` 工具/经验单元读取。 |
| [记忆关系图与场景记忆指南](guides/graph-and-scenes.md) | SQL 语义关系图（1/2 跳扩展）、异构图模型、场景记忆自动聚类、乐观并发控制（`revision`）与热更新运维。 |
| [代码理解与知识库文档指南](guides/code-and-knowledge.md) | 代码工作区 Fail-Closed 白名单同步、四路融合检索（`full`/`candidate_local`）、MCP 精确编辑与外部 RAGFlow 知识库 ACL 管理。 |
| [多模态抽取与 M3 长视频记忆指南](guides/multimodal-and-m3.md) | 13 个内置算子、Python 进程内证据链回溯、HTTP 并行/条件 DAG 流水线、独立 CV 人脸服务与 M3 长视频 ReAct 问答。 |
| [多租户权限、Agent 共享与团队空间指南](guides/spaces-and-rbac.md) | RBAC 租户初始化、Agent 共享配置、团队共享空间前台六步流程、三层权限模型、幂等/乐观锁接口与隐私脱敏。 |
| [记忆计费与配额指南（Memory Credits）](guides/billing-credits.md) | Memory Credits 双账本计量、默认/自定义费率卡、三角色账单与存储计量、渐进式配额与 Webhook 及 ROOT 成本毛利对账。 |
| [Memory Viewer 与 memoryBot 操作指南](guides/workbench-and-memorybot.md) | 服务端口速查、Memory Viewer 全视图与租户管理、memoryBot 单机/多实例部署、模板/计划/引用问答、SSE 断点续传与备份校验。 |
| [特性能力总览](features.md) · [English](features_en.md) | 单页版全特性速览与中英对照参考。 |

---

## 3. 软件架构设计（`architecture/`）

`docs/architecture/` 集中维护系统总体架构与各子系统软件详细设计文档。

| 文档 | 说明 |
| --- | --- |
| [软件架构与设计文档总览](architecture/README_zh.md) · [English](architecture/README.md) | 13 域系统全景设计及子系统详细设计索引：[仓库目录结构](architecture/repository-layout.md)、[记忆写入与异步索引](architecture/memory-pipeline.md)、[Dreaming 设计](architecture/dreaming.md)、[存储与缓存/迁移](architecture/storage-and-cache.md)、[数据库租户隔离](architecture/tenant-isolation.md)、[检索与技能沉淀](architecture/context-and-skills.md)、[关系图与场景运行时](architecture/graph-and-scene.md)、[代码理解与知识库](architecture/knowledge-and-code.md)、[多模态与 M3 流水线](architecture/multimodal-and-m3.md)、[团队空间与 memoryBot](architecture/workspaces-and-spaces.md)。 |

---

## 4. 部署与运维（`deployment/`）

涵盖标准 Compose 栈、ARM64 一键体验、Docker 镜像构建、OpenClaw 源码部署与日常运维。

| 文档 | 说明 |
| --- | --- |
| [部署与运维总览](deployment/README_zh.md) · [English](deployment/README.md) | 运行拓扑、存储 × 向量 × 词法兼容矩阵、端口规划（`:8090` / `:8091`）与多租户 RBAC 初始化步骤。 |
| [部署入口](deployment.md) | Compose、ARM64、源码与镜像部署方式快速选型。 |
| [Docker 部署说明](deployment/docker_deployment_guide.md) · [English](deployment/docker_deployment_guide_en.md) | 多目标 Dockerfile 构建参数、容器架构与故障排查。 |
| [部署运维指南](deployment/deployment_operations_guide.md) · [English](deployment/deployment_operations_guide_en.md) | 健康检查、日志观测、AGFS CacheFS 监控与回滚、安全加固、升级及故障恢复。 |
| [OpenClaw Context Engine 源码部署](deployment/openclaw_context_engine_quickstart_zh.md) · [English](deployment/openclaw_context_engine_quickstart.md) | 在 Linux 服务器上不使用 Docker 直接运行 OpenClaw 与 oGMemory。 |
| [生产 Compose 部署指南](../deploy/compose/README_zh.md) | openGauss、oGMemory HTTP/MCP 与 AGFS 的容器编排部署。 |
| [ARM64 一键部署与体验指南](../deploy/user-quickstart/README_zh.md) | ARM64 Linux 四容器一键部署（含 OpenClaw CE 与 MCP）。 |
| [openGauss 容器部署指南](../deploy/ogmem_opengauss_deploy.md) | openGauss + oGMemory 分步部署手册。 |
| [Agent 工具与经验记忆部署](../deploy/agent-memory.md) | 启用与运维基于 Trace 的 Agent Memory（`agent_memory.enabled`）。 |

---

## 5. 外部集成（`integrations/`）

前往 [外部集成总览](integrations/README_zh.md)（[English](integrations/README.md)），按三类集成清晰分区：

### 5.1 对接 AI Agent 客户端与宿主插件（`integrations/agents/`）

| 文档 | 说明 |
| --- | --- |
| [AI Agent 接入总览](integrations/agents/README_zh.md) · [English](integrations/agents/README.md) | 完整能力与生命周期矩阵、宿主适配器选型。 |
| [Agent 接入配置生成](integrations/agents/plugin-config.md) · [English](integrations/agents/plugin-config_en.md) | 使用 `ogmem onboard --mode plugin` 为已有 Agent 导出接入配置。 |
| [通用 Agent Plugin](integrations/agents/agent-plugins.md) · [English](integrations/agents/agent-plugins_en.md) | 跨客户端 Agent Plugins 1.0 stdio 代理与内置记忆技能。 |
| **8 大原生客户端插件** | [OpenClaw](integrations/agents/openclaw.md)（[EN](integrations/agents/openclaw_en.md)） · [Claude Code](integrations/agents/claude-code.md)（[EN](integrations/agents/claude-code_en.md)） · [Codex](integrations/agents/codex.md)（[EN](integrations/agents/codex_en.md)） · [ZCode](integrations/agents/zcode.md)（[EN](integrations/agents/zcode_en.md)） · [OpenCode](integrations/agents/opencode.md) · [DeepSeek Harness](integrations/agents/deepseek-harness.md) · [Hermes Agent](integrations/agents/hermes.md) · [QwenPaw](integrations/agents/qwenpaw.md) |

### 5.2 对接数据库、外部后端与决策模型（`integrations/backends/`）

| 文档 | 说明 |
| --- | --- |
| [数据库与外部后端总览](integrations/backends/README_zh.md) · [English](integrations/backends/README.md) | 存储 × 向量 × 词法兼容矩阵与无向量检索选型。 |
| [openGauss 与 PostgreSQL](integrations/backends/opengauss-postgres.md) · [English](integrations/backends/opengauss-postgres_en.md) | SQL 主存、HNSW 向量索引与 openGauss 原生 BM25（7.0.0-RC2 / RC3 / LTS）。 |
| [Milvus 2.6 外部向量数据库](integrations/backends/milvus.md) · [English](integrations/backends/milvus_en.md) | 通过 `pymilvus` 对接外部 Milvus 2.6 集群。 |
| [RAGFlow 外部知识库](integrations/backends/ragflow.md) · [English](integrations/backends/ragflow_en.md) | 外部文档解析、个人/共享知识库 ACL 与 SQL CAS 文档替换。 |
| [Redis 与 DynamicProvider（CacheFS / PathLock）](integrations/backends/cachefs-redis.md) · [English](integrations/backends/cachefs-redis_en.md) | 基于 Redis 或 C ABI v1 动态库的 AGFS 只读缓存与可选缓存路径锁。 |
| [Jev 兼容决策模型](integrations/backends/decision-models_zh.md) · [English](integrations/backends/decision-models.md) | 接入协议、开关与排查，参见[节点重排与片段筛选设计](architecture/decision-retrieval_zh.md)。 |

### 5.3 对接 API、标准协议与 Python 框架（`integrations/apis/`）

| 文档 | 说明 |
| --- | --- |
| [API、协议与开发框架总览](integrations/apis/README_zh.md) · [English](integrations/apis/README.md) | HTTP REST、MCP 服务端、Python SDK 与 LangChain Deep Agents 中间件选型对比。 |
| [HTTP REST API 参考](integrations/apis/http-rest.md) · [English](integrations/apis/http-rest_en.md) | 80+ 服务端接口契约（`/compose`、`/after_turn`、`/compact`、`/memories/*`、`/knowledge-bases`、`/scenes`、`/bot`、`/admin`）。 |
| [MCP 服务端对接参考](integrations/apis/mcp.md) · [English](integrations/apis/mcp_en.md) | stdio、Streamable HTTP（`/mcp`）与 SSE 传输、19 个工具与 10 类资源 URI。 |
| [MCP 协议兼容性](integrations/apis/mcp-protocol-compatibility_zh.md) · [English](integrations/apis/mcp-protocol-compatibility.md) | MCP Python SDK 2.x 双代际协议兼容说明（`2024-11-05` – `2026-07-28`）。 |
| [Python API 参考](integrations/apis/python-api.md) · [English](integrations/apis/python-api_en.md) | 进程内调用 `MemoryService`、`MemoryWriteAPI` 与 `ReadAPI`。 |
| [LangChain Deep Agents 中间件](integrations/apis/deepagents.md) | 面向 `create_deep_agent` 的进程内 Python 中间件 `OGMemoryMiddleware`。 |

---

## 6. 端到端测试与评测（`testing/`）

端到端测试套件、多宿主记忆评测（`ingest → qa → judge → stat`）、浏览器 UI 验收与仓库运维脚本。

| 文档 | 说明 |
| --- | --- |
| [端到端测试与记忆评测指南](testing/README_zh.md) · [English](testing/README.md) | `tests/e2e/` 全量套件索引与运行手册：HTTP 生命周期、千轮压测、并发性能、插件/RAGFlow 联调烟测、多宿主 LoCoMo 与自备数据评测及团队空间浏览器验收。 |
| [tau2-bench 评测报告与运行清单](benchmarks/tau2-bench/README.md) | OpenClaw CE 配对评测报告、[results.json](benchmarks/tau2-bench/results.json) 与 [manifest.json](benchmarks/tau2-bench/manifest.json)。 |
| [脚本与测试指南](../scripts/README.md) | 开发启动、部署检查、独立 CV 服务、BEAM/M3 与维护脚本参考。 |
