# Memory Viewer 与 memoryBot 操作指南

[特性使用指南](README_zh.md) · [文档中心](../README_zh.md) · [工作台与 memoryBot 架构](../architecture/workspaces-and-spaces.md)

本指南说明 oGMemory 内置浏览器工作台的使用方式，包括面向管理、检索与诊断的 **Memory Viewer**，以及面向资料问答、模板撰写、计划调度与显式记忆维护的长期记忆助手 **memoryBot**。

---

## 1. 服务端口与访问入口速查

在浏览器连接工作台前，先核对各服务进程的默认端口与路由边界：

| 服务进程 | 默认端口 | 主要路径与用途 |
| --- | --- | --- |
| 主业务 HTTP 服务（`server.app` / `ogmem start`） | `8090`（`service.http_port`） | `/memory-viewer/`（主页）、`#knowledge`（资源管理）、`#scenes`（场景记忆）、`#bot`（嵌入式 memoryBot）、`/bot`（独立 memoryBot 页）及 `/api/v1/*`。 |
| 团队空间管理服务（`server.management_app`） | `8091` | 同源提供 `/memory-viewer/`、`/management/spaces` 与 `/api/spaces/search`。 |
| MCP 服务（`mcp.port`） | `8091` | `/mcp`（Streamable HTTP / SSE）；若与 `management_app` 同机并行运行，须分配不同端口。 |

服务端仅监听回环地址时，推荐通过 SSH 端口转发安全访问：

```bash
# SSH_TARGET 为部署机地址，例如 ops@memory.example.com
ssh -N -L 18090:127.0.0.1:8090 "$SSH_TARGET"
# 本地浏览器访问 http://127.0.0.1:18090/memory-viewer/
```

---

## 2. Memory Viewer 管理台操作指南

### 2.1 连接身份与角色权限

打开 `/memory-viewer/`，点击左侧 **身份与 API Key**，填入由管理员签发的 oGMemory API Key（仅保存在当前浏览器会话存储中，非 LLM/Embedding 密钥）并点击 **连接**，在右上角 **账户** 确认当前租户与身份范围：

| 身份角色 | 可见与管理范围 |
| --- | --- |
| **Root（部署管理员）** | 可切换查看所有租户，通过 **租户管理** 创建租户和首位管理员，进入任意租户管理用户与 Agent。 |
| **租户管理员（ADMIN）** | 管理本租户的用户、Agent、用户 Key、共享知识库与本租户所有空间。 |
| **普通用户（MEMBER）** | 访问本人空间及已获授权的 Agent、共享知识库与团队空间。 |

### 2.2 租户管理

启用 `auth.role_control_enabled: true` 后，部署管理员与租户管理员可在左侧 **租户管理** 完成主体全生命周期管理：

1. **创建租户与导出接入配置**：部署管理员点击「创建租户」，填写租户标识与首位管理员用户名；创建后可直接「复制 API Key」或「复制接入配置」JSON，并点击「进入租户」继续配置。

![租户管理的租户目录和创建入口](../images/tenant-management/01-tenant-catalog.png)

2. **用户管理与密钥签发 / 轮换**：在「租户管理 → 用户」点击「创建用户」并指定角色，签发后立即复制用户 API Key；标识冲突时以红字精准提示。支持「更多 → 查看 API Key」（记录审计日志）与「轮换 Key」（旧 Key 立即失效）；每个租户至少保留一名管理员，删除用户前须先转交其名下 Agent。

![租户管理员的用户列表](../images/tenant-management/02-tenant-users.png)

![创建用户后复制 API Key，截图中的 Key 已遮蔽](../images/tenant-management/05-key-issued.png)

![创建重复用户时的红色提示](../images/tenant-management/04-duplicate-user.png)

3. **注册 Agent 与归属变更**：在「Agent」页点击「注册 Agent」，支持按关键字筛选归属用户或留空，后续可随时通过「变更归属」完成绑定、转交或解绑。

![注册 Agent 时选择归属用户](../images/tenant-management/03-register-agent.png)

> 对应 HTTP 管理接口参见 [多租户权限与团队空间指南](spaces-and-rbac.md#2-启用角色控制与租户初始化)；用户与 Agent 列表均支持 `limit`、`after`、`q` 分页检索，角色变更、Key 轮换/查看、Agent 归属变更分别对应 `PATCH /api/v1/admin/accounts/{account}/users/{user}/role`、`POST .../key`、`POST .../key/reveal` 与 `PATCH /api/v1/admin/accounts/{account}/agents/{agent}`。

### 2.3 核心业务与运维视图速查

| 左侧导航入口 | 路径 / 锚点 | 核心操作能力 |
| --- | --- | --- |
| **资源管理（知识库）** | `/memory-viewer/#knowledge` | 切换个人库或账户共享库；新建、重命名、删除空库；管理共享库成员权限；上传、替换（保留 URI）、下载与检索文档。 |
| **记忆** | `/memory-viewer/` | 按 ContextFS 目录树（`ctx://{account}/users/{user}/memories/*` 与 `agents/{agent}/memories/*`）分页浏览，查看 **L0 · 摘要**、**L1 · 概览**、**L2 · 正文** 及元数据，支持「定位当前文件」。 |
| **检索** | `/memory-viewer/` | 按查询文本、范围、返回数量、类别、最低分数或 Session ID 执行语义/混合检索并预览命中正文。 |
| **Agent Skill** | `/memory-viewer/` | 浏览各 Agent 下 `generated` 与 `imported` 技能摘要、概览及 `SKILL.md` 完整正文。 |
| **场景记忆** | `/memory-viewer/#scenes` | 切换用户/Agent 空间，分页浏览场景标题、时间边界、版本号并点击成员查看原记忆详情。 |
| **计费与配额** | `/memory-viewer/#billing` | 提供计费视图时，通过登记的身份连接。界面角色与 HTTP 查询权限参见[记忆计费与配额指南](billing-credits.md)。 |
| **控制台 / 监控 / 任务中心** | `/memory-viewer/` | 控制台展示记忆统计与模型调用/Token 趋势（`GET /api/v1/token_stats`、`GET /api/v1/stats/tool-usage`）；监控展示服务、存储、模型、索引与队列健康状态；任务中心支持按类型/状态筛选失败任务并一键 **重新触发**。 |

**控制台与任务中心实景示例**（记忆目录、检索、Agent Skill、场景记忆、资源管理与团队空间的前台实景截图分别见对应专题指南）：

![Memory Viewer 控制台：展示账户记忆/Skill 总览、LLM/Embedding/Decision 用量卡片与 14 天 Token 趋势图](images/viewer-dashboard.png)

![Memory Viewer 任务中心：点击失败任务查看错误诊断、处理建议并一键重新触发](images/viewer-tasks.png)

> 管理员/ROOT 在「检索 → 全部可见记忆」中执行账户级检索时，SQL 与 AGFS 均以所选账户已登记用户及其合法归属的 Agent 为范围。未绑定 Agent 或归属用户不存在的 Agent 不参与账户级检索；绑定、解绑或重新绑定后，下一次检索按当前归属计算。因权限范围排除的记忆不视为超时或部分结果。普通成员通过自身身份使用已配置共享 Agent 的授权规则保持不变。

> 控制台库存统计与检索权限范围分开：管理员/ROOT 的账户库存总览仅按账户内登记对象统计数量，Agent 解绑不影响库存统计；这不代表未绑定 Agent 的记忆可被检索。

### 2.4 Memory Viewer 常见问题排查

| 现象 | 根因与排查步骤 |
| --- | --- |
| 浏览器无法打开页面 | 在服务器本机执行 `curl -i http://127.0.0.1:8090/api/v1/health` 与 `/memory-viewer/`；本机通而远程不通时检查监听地址、防火墙或改用 SSH 隧道。 |
| 访问返回 `404` | 确认端口为 HTTP 服务端口 `8090`（切勿误连纯 MCP 端口 `8091`），且路径含完整 `/memory-viewer/`；反向代理须同时转发 `/memory-viewer/` 与 `/api/v1/`。 |
| 提示认证失败或无权限 | 在 **身份与 API Key** 确认填写的是当前 oGMemory 服务的有效 Key；Key 轮换后需以新 Key 重新连接。 |
| 刚写入的记忆未显示 | 核对右上角账户与展开的 `users`/`agents` 路径，刷新并在 **任务中心** 检查索引任务是否仍在处理或失败。 |
| 页面提示 `is not valid JSON` | 通常为反向代理路由误将 `/api/v1/` 转发至 HTML 页面；检查浏览器 Network 面板与服务端日志（`docker logs --tail 100 ogmem`）。 |

---

## 3. memoryBot 长期记忆助手操作指南

**memoryBot** 是内置于 oGMemory 的长期记忆工作台，支持跨会话记忆召回、多资料与网页问答、内置/自定义模板成果撰写与修订、CSV 高精度分组统计、一次性/周期性计划调度、显式记忆维护（记住/更正/遗忘）以及多实例故障接续。前台、HTTP（`/api/v1/bot`）与 CLI（`ogmem bot`）共用同一用户身份与会话数据。

### 3.1 存储后端兼容性

memoryBot 同时兼容 `storage.backend: sql` 与 `storage.backend: agfs` 两种部署架构，并通过 `bot.files` 指定的 AGFS HTTP 挂载统一存放上传原件（单文件上限 **50 MiB**）、解析文本与生成成果：

| 记忆后端模式 | 记忆正文 | 检索索引 | Bot 会话、计划与任务状态 | Bot 上传与成果文件 |
| --- | --- | --- | --- | --- |
| `storage.backend: sql` | [openGauss](../OGMEMORY_ENV.md#opengauss-700-版本兼容性与空库验收) | 同库 openGauss | 同库 SQL 表 | `bot.files` 指定的 AGFS HTTP 挂载 |
| `storage.backend: agfs` | 沿用现有 AGFS 挂载 | 沿用 `vector_db`（Chroma / Milvus / openGauss 等） | `storage.connection_string` 指定的 SQL 表 | `bot.files` 指定的 AGFS HTTP 挂载 |

> `bot.files` 底层支持 `localfs`（持久化目录或共享卷）与 `s3fs`（对象存储，各 AGFS 实例指向同一桶/前缀并设 `cache_enabled: false`）。即使核心记忆采用 Native AGFS，memoryBot 工作文件仍统一经由 `bot.files.base_url` 的 HTTP 接口读写。

### 3.2 安装、配置与启动

```bash
# 安装 memoryBot 可选依赖
uv sync --extra bot
```

在 `ogmem.yaml` 中启用 `bot` 配置段（须同时启用 `auth.role_control_enabled: true`，并确保 `storage.connection_string` 指向具备建表权限的 SQL 数据库）：

```yaml
bot:
  enabled: true
  worker_concurrency: 4              # 单 Worker 并发数
  cluster_concurrency: 16            # 集群总并发上限
  tenant_concurrency: 8              # 单租户并发上限
  max_file_bytes: 52428800           # 单文件上传上限（50 MiB）
  allowed_web_hosts:                 # 可选：允许「收录网页」抓取的公开域名白名单
    - "docs.example.com"
  files:
    backend: agfs
    base_url: "http://127.0.0.1:1833"
    mount_prefix: /memorybot
```

按部署规模选择单机或多实例启动（多实例模式下所有节点共享同一 SQL 数据库、向量库与 AGFS 挂载；任一 Worker 退出后，租约到期由其他实例无缝接续同一任务，计划触发严格去重）：

```bash
# 单机模式（同一份 ogmem.yaml，分两个终端运行）
uv run ogmem start local -d -c ./ogmem.yaml     # HTTP 服务与前台（/memory-viewer/#bot 与 /bot）
uv run ogmem bot worker -c ./ogmem.yaml         # 后台任务与定时计划执行器

# 多实例生产模式
# 接入节点：
OGMEM_CONFIG=/etc/ogmemory/ogmem.yaml uv run gunicorn -c python:server.gunicorn_config -w 2 --threads 16 -b 0.0.0.0:8090 server.app:app
# 执行节点（可水平扩展多实例）：
uv run ogmem bot worker -c /etc/ogmemory/ogmem.yaml
```

### 3.3 前台全流程操作

1. **连接与配置专用会话身份**：打开 `/memory-viewer/`（或独立页 `/bot`），填入用户 API Key 连接并进入 **memoryBot**。首次使用点击 **会话设置 → 会话身份 → 新建 Agent** 注册归属当前执行用户的专用 Agent（`POST /api/v1/bot/identities`）；后续新建会话默认沿用该身份。ROOT 操作者可先选择目标租户与执行用户，租户管理员可选择本租户用户，普通用户固定为本人。

![oGMemory 连接弹窗，输入 API Key 后点击连接](../assets/memorybot/usage/connect.png)

![会话设置包含会话身份、记忆来源与知识库三个页签](../assets/memorybot/session-settings.jpg)

2. **配置记忆来源与知识库范围**：在 **会话设置 → 记忆来源** 按 **用户记忆**（`users/`）与 **Agent 记忆**（`agents/`）勾选可见范围（`memory_owners`）；在 **知识库** 页签整库勾选可读的个人或共享知识库（`knowledge_base_ids`，库内新增已索引文档自动生效）。点击 **保存并用于新会话**；历史会话保持创建时的身份与范围不变。

![用户记忆与 Agent 记忆来源分组勾选](../assets/memorybot/session-memory-sources.jpg)

![会话设置中按整库勾选个人或共享知识库](../assets/memorybot/session-settings-knowledge.jpg)

3. **上传资料与收录网页**：在 **资料** 页上传 TXT / Markdown / CSV（≤ 50 MiB），或通过 **收录网页** 抓取 `allowed_web_hosts` 白名单内的公开网页；状态变为 **可用** 后点击 **用于对话**，即可作为本条消息附件参与检索与引用。

![资料与成果页面展示上传文档、生成稿件及用于对话/下载/处理记录入口](../assets/memorybot/usage/files.png)

4. **跨会话问答、流式回复与原文引用**：对话支持增量流式 Markdown 渲染与中途 **停止生成**；展开回复下方的 **执行过程** 可追踪各步骤状态与记忆落盘进度，展开 **N 项来源** 可按 `[S1]`、`[S2]`、`[S3]` 核对引用原句并下载原件。

![连续流式回复、来源归属与执行过程展示](../assets/memorybot/session-reply.jpg)

![对话回复展示按检查项生成的核对结论及检索、读档、生成执行步骤](../assets/memorybot/usage/chat-evidence.png)

![展开来源列表后展示文件名、引用原文片段及下载入口](../assets/memorybot/usage/chat-citations.png)

5. **使用内置模板、成果修订与自定义 Skill 模板**：在 **生成设置** 中可直接选用 5 类内置模板并指定输出格式（Markdown / CSV）；选中历史成果再次发起对话将通过 `previous_file_id` 自动关联原稿生成修订版。管理员也可在 `SKILL.md` Frontmatter 中声明 `memorybot_template` 并发布为 Agent Skill，实现前台、HTTP 与 CLI 跨端共享业务模板。

| 内置模板 ID | 名称 | 默认输出格式 | 适用场景 |
| --- | --- | --- | --- |
| `weekly_report` | 周报 | `markdown` | 按已完成、待办、风险与下周计划汇总，保留负责人与日期。 |
| `handover` | 交接稿 | `markdown` | 整理背景、已完成、待办、风险与资料入口，显式标明待确认项。 |
| `handbook` | 多资料手册 | `markdown` | 逐份资料分段检查点生成独立章节，并汇总目录与跨资料结论。 |
| `release_check` | 发布检查 | `markdown`、`csv` | 按清单逐项核对证据，输出完成/待办/待确认状态与来源引用。 |
| `csv_summary` | CSV 分组统计 | `csv`、`markdown` | 按第一列分组并对第二列数值执行确定性高精度求和（含负数冲销与总计）。 |

![输入框已附加多份资料并在生成设置中选择发布检查模板与 CSV 输出格式](../assets/memorybot/usage/compose-template.png)

6. **配置一次性与周期性计划**：在 **计划 → 新建计划** 绑定目标会话、模板与资料，支持 **一次提醒**（`--at`）、**固定间隔**（`--interval` ≥ 60 秒）与 **按周重复**（`--weekdays` + `--local-time` + `--timezone`）。触发结果自动回写到目标会话，并在计划列表中记录完整执行历史。

![新建计划表单配置计划名称、归属会话、任务内容与触发时间](../assets/memorybot/usage/plan-dialog.png)

![计划列表展示各计划状态与执行记录入口](../assets/memorybot/usage/plans.png)

7. **显式记忆维护**：在 **记忆** 页选择 **我的记忆** 或 **会话可读记忆** 检索记录，可直接执行 **记住信息**（`remember`）、**更正**（`correct`）、**遗忘**（`forget`，保留原始资料但屏蔽后续问答与自动整理）或凭原 URI **重新记住**。

![记忆管理页面支持切换范围、检索记录并执行更正或遗忘](../assets/memorybot/usage/memories.png)

### 3.4 持久 SSE、任务确认与备份校验

- **持久 SSE 与断点续传**：`GET /api/v1/bot/tasks/{task_id}/events` 持续推送任务与记忆落盘进度；断线重连携带 `Last-Event-ID: {task_id}:{event_seq}`（或 `?after=<seq>`）。若游标超出保留期（默认 `event_retention_days: 7`），服务端返回 **HTTP `410 EVENT_CURSOR_EXPIRED`** 及 `snapshot_url`、`last_event_seq`，客户端拉取 `GET /api/v1/bot/tasks/{task_id}` 快照即可恢复。
- **取消与待确认核对**：运行中任务可调用 `POST /api/v1/bot/tasks/{task_id}/cancel` 终止；当外部操作结果不确定进入 `waiting_confirmation`（或会话存在 `pending_memory_confirmations`）时，调用 `POST /api/v1/bot/tasks/{task_id}/confirm` 提交 `{"operation_id": "<编号>", "decision": "recheck" | "cancel"}` 完成核对或取消。
- **备份与恢复校验**：在停写窗口内导出租户文件清单并同步备份 SQL 与 AGFS 卷，恢复后执行完整性校验：

```bash
uv run ogmem bot backup export  -c ./ogmem.yaml    --account-id acme --backup-id bk-001 --manifest ./bot-files.json
uv run ogmem bot backup verify  -c ./restored.yaml --manifest ./bot-files.json
uv run ogmem bot backup release -c ./ogmem.yaml    --manifest ./bot-files.json   # 保留期结束后释放保护
```

### 3.5 `ogmem bot` CLI 与 `/api/v1/bot/*` 接口速查

设置环境变量 `OGMEM_HTTP_BASE_URL` 与 `OGMEM_BOT_API_KEY` 后，可通过 `ogmem bot` 或 HTTP 接口操作全部能力（写请求支持 `Idempotency-Key` 幂等重放，文件下载支持 `Range` 断点续传）：

| 能力域 | `ogmem bot` CLI 命令 | 对应 HTTP 接口（`/api/v1/bot` 前缀） |
| --- | --- | --- |
| 专用身份与来源范围 | —（经前台或 HTTP 配置；管理员可附 `X-Bot-Account-ID` / `X-Bot-User-ID`） | `GET/POST /identities`、`GET/PATCH /identities/{binding_id}`<br>`GET /memory-sources`、`GET /knowledge-bases`、`GET /context`、`POST /context-preview` |
| 服务与 Agent | `config`、`agent list` | `GET /config`、`GET /agents` |
| 会话管理 | `session create \| list \| show \| rename \| archive \| restore` | `POST/GET /sessions`、`GET/PATCH /sessions/{id}` |
| 对话与任务 | `chat <sid> <text> [--template-id ...] [--file-id ...] --follow`<br>`task show \| events \| cancel \| confirm` | `POST /sessions/{id}/tasks`、`GET /tasks/{id}`<br>`GET /tasks/{id}/events`、`POST /tasks/{id}/cancel \| confirm` |
| 资料与成果 | `file upload \| add-url \| list \| show \| download` | `POST/GET /files`、`GET /files/{id}`、`GET /files/{id}/content` |
| 模板发现 | `template list [--query ...] [--output-format csv\|markdown]` | `GET /templates` |
| 定时计划 | `schedule create \| list \| show \| update \| pause \| resume \| cancel \| runs` | `POST/GET /schedules`、`GET/PATCH /schedules/{id}`、`GET /schedules/{id}/runs` |
| 显式记忆与回执 | `memory list \| remember \| correct \| forget`、`delivery list` | `GET /memories`、`POST /memory-actions`、`GET /deliveries` |
| 后台与备份 | `worker -c ...`、`backup export \| verify \| release` | —（本地运维进程） |

### 3.6 memoryBot 常见问题排查

| 现象 | 根因与排查步骤 |
| --- | --- |
| 新建会话提示未配置身份或无可用 Agent | 进入 **会话设置 → 会话身份** 为当前执行用户注册或绑定专用 Agent，点击「保存并用于新会话」。 |
| 资料已上传但回答缺少引用来源 | 确认资料状态为 **可用** 并已通过「用于对话」附入当前消息，或核对当前会话在 **会话设置 → 知识库** 中已勾选目标库且文档解析完成。 |
| 对话或定时计划一直处于排队状态 | 确认已启动 `ogmem bot worker -c ./ogmem.yaml` 且与 HTTP 服务共用同一 SQL 数据库和 AGFS 挂载；在 Memory Viewer **监控** 与 **任务中心** 检查 Worker 与上游模型服务状态。 |
| 计划编辑时提示引用资料失效 | 失效资料不会阻断计划编辑，在计划表单中重新选择有效资料或移除失效附件后保存即可。 |
