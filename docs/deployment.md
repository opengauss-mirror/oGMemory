# oGMemory Deployment Guide

[English](#deployment-entry) | [中文](#部署入口)

---

## Deployment Entry

Start here to choose a deployment path for oGMemory, or jump directly to the [Deployment & Operations Hub](deployment/README.md) ([中文总览](deployment/README_zh.md)) for the runtime topology, backend compatibility matrix, openGauss version support, port plan, and RBAC tenant bootstrap.

### Choose a Deployment Path

| Scenario | Recommended Guide | Summary |
| --- | --- | --- |
| **Deployment Hub & Architecture** | [Deployment & Operations Hub](deployment/README.md) | Runtime topology, Storage × Vector × Lexical compatibility, openGauss 7.0.0-RC2/RC3/LTS notes, port `:8091` collision map, and 5-step RBAC bootstrap. |
| **Local CLI (Single Machine)** | [Quickstart](QUICKSTART.md) | Interactive setup wizard (`ogmem onboard --mode local`), local openGauss/PostgreSQL or Chroma + AGFS, and `ogmem start local -d`. |
| **Standard Production Compose** | [Production Compose Guide (ZH)](../deploy/compose/README_zh.md) | Turnkey ARM64 / Apple Silicon stack (openGauss + oGMemory HTTP/MCP + AGFS) managed via `deploy/compose/deploy.sh` with per-instance `secrets.env`. |
| **Dev Multi-Profile Compose** | [`deploy/docker-compose.yml`](../deploy/docker-compose.yml) | Composable profiles (`with-db`, `with-og`, `with-pg`, `with-m3`, `with-openclaw`, `with-cv`, `with-m3runner`) for development and benchmarks. |
| **ARM64 One-Click & Bare-Metal openGauss** | [ARM64 User Quickstart (ZH)](../deploy/user-quickstart/README_zh.md) · [openGauss Container Guide (ZH)](../deploy/ogmem_opengauss_deploy.md) | Four-container ARM64 experience (openGauss, oGMemory, OpenClaw CE, OpenClaw MCP) or step-by-step ARM64 container deployment. |
| **Custom Docker Images & Containers** | [Docker Build & Deployment Guide](deployment/docker_deployment_guide_en.md) | Build `Dockerfile.standalone` (`standalone-no-agfs` default vs `--target standalone-agfs`, `VECTOR_DB_EXTRA=opengauss\|milvus`), `Dockerfile.compose`, and `Dockerfile.openclaw`. |
| **OpenClaw Source Deployment (No Docker)** | [OpenClaw Context Engine Quickstart](deployment/openclaw_context_engine_quickstart.md) | Run OpenClaw `2026.6.9`, source-built AGFS, oGMemory, and Chroma directly on a Linux server without Docker. |
| **Day-2 Production Operations** | [Production Operations Guide](deployment/deployment_operations_guide_en.md) | Unified `ogmem` CLI, health/observability, AGFS CacheFS monitoring & rollback, RBAC security hardening, backup/restore, upgrades, and troubleshooting. |
| **Offline Memory Migration** | [Memory Import & Export Guide](deployment/memory-migration_en.md) | Cross-machine / cross-backend migration (`ogmem migration`), maintenance coordination, and target backup/recovery. |

> **Default Extraction Mode**: Server deployments default to **Fast** extraction (`memory.extraction.mode: fast`), completing new memory cards, updates to read cards, and session summaries in one LLM call per batch. See [Configuration Reference — Memory & Compression](OGMEMORY_ENV_en.md#memory--compression-memory) for switching to `eager`/`lazy` or raising `llm.max_tokens`.

Related references: [Configuration Reference](OGMEMORY_ENV_en.md) · [Feature Guide](features_en.md) · [System Design](architecture/README.md) · [Client Integrations](integrations/README.md)

---

## 部署入口

从本页选择适合当前场景的 oGMemory 部署路径；如需查看运行时拓扑、存储与检索兼容矩阵、openGauss 版本说明、端口规划及 RBAC 租户初始化，请先阅读 [部署与运维总览](deployment/README_zh.md)（[English Hub](deployment/README.md)）。

### 选择部署方式

| 使用场景 | 推荐文档 | 说明 |
| --- | --- | --- |
| **部署架构与选型总览** | [部署与运维总览](deployment/README_zh.md) | 运行时拓扑、存储 × 向量 × 倒排兼容矩阵、openGauss 7.0.0-RC2/RC3/LTS 兼容说明、`8091` 端口规划与 5 步 RBAC 初始化。 |
| **本地单机 CLI 部署** | [快速开始](QUICKSTART_zh.md) | 使用 `ogmem onboard --mode local` 向导初始化本地 openGauss/PostgreSQL 或 Chroma + AGFS，并通过 `ogmem start local -d` 启停。 |
| **标准生产 Compose 部署** | [Compose 部署指南](../deploy/compose/README_zh.md) | 面向 ARM64 Linux / Apple Silicon 的开箱即用方案，通过 `deploy/compose/deploy.sh` 启动 openGauss、oGMemory HTTP/MCP 与 AGFS。 |
| **多 Profile 开发 Compose** | [`deploy/docker-compose.yml`](../deploy/docker-compose.yml) | 按需组合 `with-db`、`with-og`、`with-pg`、`with-m3`、`with-openclaw`、`with-cv`、`with-m3runner` 等 Profile。 |
| **ARM64 一键体验与手动容器** | [用户一键部署与体验](../deploy/user-quickstart/README_zh.md) · [openGauss 容器部署说明](../deploy/ogmem_opengauss_deploy.md) | ARM64 独立四容器体验（openGauss、oGMemory、OpenClaw CE、OpenClaw MCP）或手动分步部署。 |
| **自定义 Docker 镜像与运行** | [Docker 镜像构建与部署指南](deployment/docker_deployment_guide.md) | 构建 `Dockerfile.standalone`（默认 `standalone-no-agfs` 与 `--target standalone-agfs`、`VECTOR_DB_EXTRA=opengauss\|milvus`）、`Dockerfile.compose` 与 `Dockerfile.openclaw`。 |
| **OpenClaw 源码部署（无 Docker）** | [OpenClaw Context Engine 源码部署教程](deployment/openclaw_context_engine_quickstart_zh.md) | 在 Linux 主机直接源码编译 AGFS 并运行 OpenClaw `2026.6.9`、oGMemory 与 Chroma。 |
| **生产日常运维（Day-2）** | [生产部署与运维指南](deployment/deployment_operations_guide.md) | 统一 `ogmem` CLI、健康检查与可观测性、AGFS CacheFS 监控回滚、安全加固、备份恢复、升级迁移与故障排查。 |
| **离线记忆导入导出** | [记忆导入导出操作说明](deployment/memory-migration.md) | 使用 `ogmem migration` 在维护窗口内跨机器、跨存储后端全量迁移，含维护协调与目标备份恢复机制。 |

> **默认抽取模式说明**：服务端默认使用 **Fast** 抽取模式（`memory.extraction.mode: fast`），每批通过一次 LLM 调用完成新卡生成、已读取卡片更新和会话摘要。切换 `eager`/`lazy` 模式或调整输出上限见 [配置参考 — 记忆与压缩](OGMEMORY_ENV.md#记忆与压缩)。

相关文档：[配置参考](OGMEMORY_ENV.md) · [特性能力指南](features.md) · [架构设计](architecture/README_zh.md) · [客户端接入总览](integrations/README_zh.md)
