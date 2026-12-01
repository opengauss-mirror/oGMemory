# 仓库目录结构与模块边界

[架构设计总览](README_zh.md) · [文档中心](../README_zh.md)

本说明描述 oGMemory 代码仓库的顶层目录布局、模块职责划分与依赖方向。

---

## 1. 核心运行时模块

| 目录 | 职责说明 |
| --- | --- |
| `core/` | 领域模型（`ContextNode`、`RequestContext`、`RelationEdge`、`OutboxEvent`）、统一接口、异常类型与 Dreaming 证据校验等核心协议 |
| `fs/` | 虚拟文件系统 `ContextFS` 实现：`SQLContextFS`（openGauss / PostgreSQL + RLS）、`AGFSContextFS`（Native / HTTP）、团队空间桥接（`space_bridge.py`）与访问控制 |
| `extraction/` | YAML 声明式 Schema 解析、提示词模板、LLM/确定性记忆候选抽取以及多模态算子（`extraction/operators/`） |
| `commit/` | 候选合并、两阶段节点处理、实体/偏好卡片校验、原子写入、写回执、Outbox 事件登记与 Dreaming 后台整理 |
| `index/` | 索引记录投影、向量与词法倒排异步更新、`IndexService`、`SQLNotifyListener`、`DirectorySummarizer` 与 `RepairJob` |
| `retrieval/` | 查询规划（`QueryPlanner`）、向量 + BM25 混合召回、L0/L1/L2 分层检索、代码四路融合检索、`ContextReader` 快照复用与结果排序 |
| `providers/` | 外部模型与存储适配层：LLM、Embedding、Jev 决策模型、向量库（openGauss / Milvus / Chroma）、词法倒排、SQL 图存储与外部知识库（RAGFlow） |
| `service/` | 业务服务编排层：`MemoryService`、读写 API、团队空间生命周期、代码资源与工作区同步、精确代码编辑及离线迁移服务 |
| `server/` | HTTP API 网关（`app.py`）、管理网关（`management_app.py`）、MCP 服务端（`mcp_server.py`）、文档资源运行时、场景接口、离线迁移控制台与 Memory Viewer 静态工作台 |
| `session/` | 会话状态管理、滚动压缩、两阶段上下文压缩与原话归档 |
| `agfs/` | Go 实现的 AGFS 服务（`cmd/server`）、原生绑定（`cmd/pybinding`）、CacheFS 包装层及 LocalFS / S3FS / SQLFS 插件 |
| `cache_runtime/` | 统一 Go 缓存运行时（`RedisProvider` 与 C ABI v1 `DynamicProvider` 接口头文件） |
| `cli/` | 统一运维命令行 `ogmem`（安装向导、本地服务启停、插件配置导出、技能同步、离线迁移与 memoryBot 管理） |

---

## 2. 功能扩展与业务子系统

| 目录 | 职责说明 |
| --- | --- |
| `features/` | 可选上下文治理扩展（如大工具结果外置化 v2 与自适应输出过滤） |
| `scene/` | 场景记忆契约、Outbox 租约聚类、乐观 `revision` CAS 持久化与检索增强 |
| `skills/` | Trace 驱动技能沉淀（Worked Examples IR）、包校验、审批与本地同步 |
| `m3/` | M3 长视频多模态情景记忆流水线、断点续跑、幂等语义整合与 3 层有界上下文 ReAct QA |
| `memorybot/` | memoryBot 长期记忆助手运行时、多实例租约 Worker、持久 SSE、任务模板、定时计划与备份校验 |

---

## 3. 客户端插件与框架集成

| 目录 | 说明 |
| --- | --- |
| `plugins/agent-plugins/` | 通用跨客户端 Agent Plugins 1.0（零依赖 Node.js stdio MCP 代理、内置 Skill 与打包脚本） |
| `plugins/openclaw/` | OpenClaw Context Engine 原生插件 |
| `plugins/claude-code/` | Claude Code 原生 Hooks 插件 |
| `plugins/ogmemory/` | Codex 11 阶段原生 Hooks 插件 |
| `plugins/zcode/` | ZCode 原生 Hooks 插件与本地 SQLite 投递队列 |
| `plugins/opencode/` | OpenCode 生命周期 Hooks 插件 |
| `plugins/deepseek-harness/` | DeepSeek Harness 插件（支持 `0.1.5-rc.2` 与 `0.2.1-rc.2`） |
| `plugins/hermes/` | Hermes Agent 原生 `MemoryProvider` |
| `plugins/qwenpaw/` | QwenPaw `PluginApi` 与 AgentScope 中间件插件 |
| `integrations/deepagents/` | LangChain Deep Agents 进程内 Python 中间件（导入路径 `integrations.deepagents`） |

> `plugins/` 存放可独立分发的客户端宿主插件；`integrations/` 存放进程内 Python 框架中间件。各客户端安装与接入详见[外部集成总览](../integrations/README_zh.md)。

---

## 4. 部署、配置、工具与测试

| 目录 | 职责说明 |
| --- | --- |
| `config/` | 统一 YAML 配置参考模板（`ogmem.reference.yaml`）、AGFS 参考配置、Schema 与 M3 流水线配置 |
| `deploy/` | 生产 Compose、多 Profile 开发 Compose、ARM64 一键体验与单机 openGauss 部署脚本 |
| `docker/` | 独立镜像（`Dockerfile.standalone`）、Compose 镜像与 OpenClaw 镜像定义及启动入口 |
| `scripts/` | 本地启动、健康自检、独立 CV 服务、BEAM/M3 评测与日常维护脚本 |
| `examples/` | 可运行的端到端调用示例 |
| `tests/` | `contract/`、`unit/`、`integration/`、`e2e/` 测试与记忆评测套件 |
| `benchmarks/` & `perf/` | 基准评测与性能压测脚本 |
| `specs/` | 内部接口与协议规范定义 |
| `docs/` | 产品与工程文档中心：`architecture/`（软件架构设计）、`deployment/`（部署运维）、`integrations/`（外部集成：`agents/`、`apis/`、`backends/`）、`testing/`（E2E 测试） |
