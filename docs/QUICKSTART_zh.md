# 快速开始

[English](QUICKSTART.md) | 中文

几分钟内完成 oGMemory 本地安装与启动，通过 HTTP 验证跨会话记忆召回，在 Memory Viewer 中可视化浏览记忆，并掌握 `ogmem` 统一命令行。完整配置字段与环境变量见 [配置参考](OGMEMORY_ENV.md)。

---

## 1. 环境准备

- **Python 3.11+**
- **数据库**：
  - **openGauss**（默认推荐）：提前创建 PG 兼容模式、UTF-8 编码数据库（`CREATE DATABASE ogmemory TEMPLATE template0 ENCODING 'UTF8' DBCOMPATIBILITY 'PG';`）。使用 **7.0.0-RC3 / 7.0.0 LTS** 可同时开启原生 BM25 混合检索，版本兼容性见 [openGauss 版本矩阵](OGMEMORY_ENV.md#opengauss-700-版本兼容性与空库验收)。
  - 或 **PostgreSQL 15+** 并启用 `pgvector` 扩展（`CREATE EXTENSION IF NOT EXISTS vector;`）。
- **模型接口**：OpenAI 兼容的 LLM 与 Embedding 端点（注意 `vector_db.dimension` 必须与 Embedding 模型实际输出维度一致）。
- **可选**：Docker（容器化部署）或独立 AGFS 服务（当使用 `storage.backend: agfs` 时）。

---

## 2. 安装与环境自检

```bash
git clone https://gitcode.com/opengauss/oGMemory.git
cd oGMemory
python3 -m venv .venv && source .venv/bin/activate

# 安装核心运行时、openGauss 支持与开发测试工具
python -m pip install -e ".[dev,opengauss]"

# 检查 Python 版本、依赖、端口与本机环境
ogmem check
```

> 按场景安装可选扩展：`.[chroma]`（本地 Chroma 向量库）、`.[milvus]`（外接 Milvus 2.6）、`.[bot]`（memoryBot 时区数据）、`.[deterministic]`（spaCy 确定性抽取）、`.[deepagents]`（LangChain Deep Agents 中间件）。完整列表见 [Python 可选依赖](OGMEMORY_ENV.md#python-可选依赖pyprojecttoml-extras)。

---

## 3. 配置与本地启动

执行交互式配置向导。本地向导默认使用 openGauss 承载 SQL 主存储与向量检索，自动生成 `config/ogmem.yaml`；若探测到数据库支持原生 BM25 且当前角色拥有建表权限，向导会自动配置 `opengauss_native` 倒排索引并开启混合检索：

```bash
ogmem onboard --mode local
```

如在向导中未选择立即启动，可通过以下命令管理本地服务：

```bash
# 后台启动本地服务（默认读取 config/ogmem.yaml）
ogmem start local -d

# 查看运行状态、PID 与端口健康情况
ogmem status

# 实时跟踪服务日志
ogmem logs --service ogmem -f
```

停止本地托管服务：

```bash
ogmem stop local
```

> **说明：**
> - 本地运行数据与日志默认存放在 `.ogmem_data/`。
> - 默认 SQL 模式下 `ogmem start local` 仅启动 ContextEngine，不额外启动 AGFS 或独立 IndexService。如需 AGFS，请参考 [`agfs/README.md`](../agfs/README.md)；如需独立索引进程，运行 `ogmem start index -d`。
> - 使用 **PostgreSQL + pgvector** 时，可在 `ogmem onboard --mode local` 中追加 `--storage-backend sql --sql-dialect postgresql --vector-db opengauss --db-connection "$DB_CONNECTION" --vector-db-connection "$DB_CONNECTION"`。
> - 仅做本地 SQL 链路最小烟测时，见 [SQL 直连最小本地启动](OGMEMORY_ENV.md#sql-直连最小本地启动)。

---

## 4. 端到端闭环验证

服务在 `http://127.0.0.1:8090` 启动后，可按以下步骤验证跨会话记忆写入、召回与可视化查看（若已开启 `auth.role_control_enabled: true`，按 [HTTP REST 对接指南](integrations/apis/http-rest.md) 携带 `-H "X-API-Key: $OG_AUTH_API_KEY"` 及身份请求头）：

### 第一步：健康检查

```bash
curl -fsS http://127.0.0.1:8090/api/v1/health
```

### 第二步：写入并强制抽取记忆（`POST /api/v1/after_turn`）

传入 `forceExtract: true` 与 `wait: true`，使短对话跳过 `after_turn_threshold` 缓冲阈值并同步等待抽取与索引就绪：

```bash
curl -fsS http://127.0.0.1:8090/api/v1/after_turn \
  -H "Content-Type: application/json" \
  -d '{
    "userId": "user-1",
    "sessionId": "quickstart-write",
    "forceExtract": true,
    "wait": true,
    "messages": [
      {"role": "user", "content": "我是 Alice，在伦敦从事后端开发，主要负责 openGauss 相关工作。"},
      {"role": "assistant", "content": "很高兴认识你，Alice！我会记住这些信息。"}
    ]
  }'
```

### 第三步：在新会话中验证跨会话召回（`POST /api/v1/compose`）

更换全新的 `sessionId` 发起检索组装请求：

```bash
curl -fsS http://127.0.0.1:8090/api/v1/compose \
  -H "Content-Type: application/json" \
  -d '{
    "userId": "user-1",
    "sessionId": "quickstart-read",
    "prompt": "Alice 是做什么工作的？常驻哪里？",
    "messages": [
      {"role": "user", "content": "Alice 是做什么工作的？常驻哪里？"}
    ]
  }'
```

检查返回结果中的组装上下文，确认已召回在 `quickstart-write` 会话中抽取的 Alice 档案与事实记忆。

### 第四步：在 Memory Viewer 中可视化查看

在浏览器打开同源管理界面：

```text
http://127.0.0.1:8090/memory-viewer/
```

展开 `ctx://<account>/users/user-1/memories/` 即可查看记忆的 L0 摘要、L1 概览、L2 正文、元数据、后台任务状态与模型用量。远程 SSH 隧道及多租户连接步骤见 [交互工作台：Memory Viewer 与 memoryBot](features.md#交互工作台memory-viewer-与-memorybot)。

---

## 5. `ogmem` CLI 完整命令参考（12 个子命令）

任意子命令均支持 `ogmem <command> --help` 查看完整参数：

| 子命令 | 职责说明 | 常用示例 |
| --- | --- | --- |
| `onboard` | 交互式或非交互式配置向导（`local` / `docker` / `plugin` / `headless`） | `ogmem onboard --mode local`<br/>`ogmem onboard --mode plugin --agent openclaw` |
| `start` | 启动托管服务（`local` / `headless` / `index`） | `ogmem start local -d --config config/ogmem.yaml` |
| `stop` | 停止托管服务（`local` / `headless`） | `ogmem stop local` |
| `status` | 查看运行进程状态、端口与健康状态 | `ogmem status` |
| `check` | 检查 Python、可选依赖、数据库与环境就绪度 | `ogmem check` |
| `logs` | 查看或跟踪服务日志（`agfs` / `ogmem` / `openclaw`） | `ogmem logs --service ogmem -f` |
| `config` | 生成初始 YAML 模板或脱敏打印当前生效配置 | `ogmem config init`<br/>`ogmem config show` |
| `mcp` | 启动 MCP 服务（`stdio` / `sse` / `streamable-http`） | `ogmem mcp --transport streamable-http --port 8091` |
| `skill` | 查看已发布/候选 Agent Skills 并同步到本地技能目录 | `ogmem skill list`<br/>`ogmem skill sync --target-dir ~/.agents/skills` |
| `bot` | 操作 memoryBot（会话、对话、任务、文件、模板、计划、记忆维护、回执、`backup`、`worker`） | `ogmem bot worker -c config/ogmem.yaml`<br/>`ogmem bot session list` |
| `migration` | 启动维护窗口专用的离线迁移 GUI / API | `ogmem migration --config config/ogmem.yaml --workspace ./mig-work --maintenance-confirmed` |
| `eval` | 执行 LoCoMo 评测流水线（`ingest` / `qa` / `judge` / `stat`） | `ogmem eval qa input.json -o results.csv` |

---

## 6. 其他部署方式

| 部署场景 | 对应指南 |
| --- | --- |
| **部署与运维总览** | [部署与运维总览](deployment/README_zh.md) · [部署入口](deployment.md) |
| **Docker Compose**（openGauss + oGMemory HTTP/MCP + AGFS） | [Compose 部署指南](../deploy/compose/README_zh.md) · [配置目录说明](../config/README.md) |
| **ARM64 一键部署** | [用户一键部署与体验指南](../deploy/user-quickstart/README_zh.md) |
| **Docker 镜像构建与容器运行** | [Docker 部署说明](deployment/docker_deployment_guide.md) |
| **OpenClaw 源码部署** | [OpenClaw Context Engine 源码部署教程](deployment/openclaw_context_engine_quickstart_zh.md) |

---

## 7. 下一步

- **运行基础单测**：`python -m pytest tests/unit -q`
- **接入 Agent 或应用**：查看 [外部集成总览](integrations/README_zh.md)（HTTP REST、Python SDK、MCP、LangChain Deep Agents 中间件，以及 OpenClaw、Claude Code、Codex、ZCode、OpenCode、DeepSeek Harness、Hermes、QwenPaw 共 8 款原生 Agent 宿主插件）
- **体验进阶特性**：[特性与用户使用指南](features.md)（含 Memory Viewer、memoryBot、团队空间、场景记忆、技能沉淀、代码搜索、知识库与多模态记忆）
- **深入系统架构**：[系统架构与设计文档](architecture/README_zh.md)
- **评测与质量验证**：[端到端测试与评测总览](testing/README_zh.md) · [脚本与测试指南](../scripts/README.md)
