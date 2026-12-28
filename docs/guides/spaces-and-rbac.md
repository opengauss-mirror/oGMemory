# 多租户权限、Agent 共享与团队空间指南

[特性使用指南](README_zh.md) · [文档中心](../README_zh.md) · [团队共享空间设计](../architecture/workspaces-and-spaces.md)

本指南说明如何启用 oGMemory 多租户角色控制（RBAC）、完成租户与身份初始化，以及按业务场景配置 **Agent 共享** 或 **团队共享空间（Team Shared Spaces）**。

---

## 1. 身份模型与共享机制选型

oGMemory 以租户（Account）为严格隔离边界，内部维护 **`ROOT`（部署管理员） → `Account`（租户） → `User`（`ADMIN` / `MEMBER`） → `Agent`** 的四层主体结构，并在租户内提供两种互补的共享机制：

| 共享机制 | 共享内容 | 配置与管理入口 | 权限模型与读取方式 |
| --- | --- | --- | --- |
| **Agent 共享** | 指定共享 Agent 空间下已有的技能、工具知识与经验 | `sharing.agent_shared_mode` + `sharing.agent_shared_list` | 租户内全部已注册用户共享读取指定 Agent 空间，个人记忆保持严格私有；直接复用常规记忆与技能接口。 |
| **团队共享空间（Team Shared Spaces）** | 系统从已授权成员来源按自由文本规则自动汇总并脱敏生成的团队记忆 | Memory Viewer「团队空间」或 `/management/spaces` | 成员管理 + 来源贡献授权 + 单条记忆 ACL 三层隔离；通过 `POST /api/spaces/search` 或 MCP `search_shared_memory` 检索。 |

---

## 2. 启用角色控制与租户初始化

### 2.1 开启 RBAC 并初始化主体

生产及多用户环境应启用 `auth.role_control_enabled` 并配置部署级 `root_api_key`（修改 `ogmem.yaml` 后重启服务生效）：

```yaml
auth:
  role_control_enabled: true
  root_api_key: "<服务端 Root Key>"   # 也可通过环境变量 OG_ROOT_API_KEY 提供
```

使用 `ROOT_KEY` 创建租户与首位租户管理员，再由租户管理员注册普通用户及 Agent（也可在 [Memory Viewer 租户管理](workbench-and-memorybot.md#22-租户管理) 中通过界面操作）：

```bash
export BASE="http://127.0.0.1:8090"
export ROOT_KEY="<服务端 Root Key>"

# 1. 创建租户与首位租户管理员（响应返回 alice 的 user_key）
curl -fsS -X POST "$BASE/api/v1/admin/accounts" \
  -H "X-API-Key: $ROOT_KEY" -H "Content-Type: application/json" \
  -d '{"account_id":"acme","admin_user_id":"alice"}'

export ADMIN_KEY="<响应中 alice 的 user_key>"

# 2. 注册普通用户（role 支持 ADMIN / MEMBER；响应返回 bob 的 user_key）
curl -fsS -X POST "$BASE/api/v1/admin/accounts/acme/users" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"user_id":"bob","role":"MEMBER"}'

# 3. 注册 Agent 并绑定归属用户（省略 owner_user_id 可保持未绑定）
curl -fsS -X POST "$BASE/api/v1/admin/accounts/acme/agents" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"agent_id":"ops-agent","owner_user_id":"bob"}'
```

### 2.2 客户端认证与范围校验

| 请求头 / 参数 | 用途说明 |
| --- | --- |
| `X-API-Key` 或 `Authorization: Bearer <key>` | 认证调用方身份；oGMemory API Key 与上游 LLM / Embedding 密钥独立配置。 |
| `X-Account-ID` / `X-User-ID` / `X-Agent-ID` | 指定租户、用户与 Agent 空间范围（启用 RBAC 后，租户与用户强制以密钥绑定身份为准）。 |
| `sessionId` / `session_id` | 关联同一连续会话的轮次对话、压缩状态、工具产物与写入回执。 |

验证服务连通性与当前密钥可见范围：

```bash
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/health"
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/memory-viewer/scope"
```

---

## 3. Agent 共享配置

只需向租户内所有用户共享若干公共 Agent 的既有技能与经验时，可在 `ogmem.yaml` 中配置 `sharing` 白名单并重启服务：

```yaml
auth:
  role_control_enabled: true
sharing:
  agent_shared_mode: "user"          # off（默认关闭） / user
  agent_shared_list:
    - "agent-shared-ops"
    - "agent-shared-release"
```

可通过 `GET /api/v1/admin/config/agent-sharing` 查询生效配置，并通过 `GET /api/v1/admin/accounts/{account_id}/audit-logs` 核查租户内的用户、Agent 及权限审计记录。

**通过已对接 Agent 体验 Agent 共享**：配置生效后，租户内不同用户分别在各自接入的 Agent（或 Memory Viewer）中使用本人 `user_key` 连接并指向共享 Agent（如 `agent-shared-ops`），即可直接召回该 Agent 已沉淀的技能与排障经验，同时各自的用户空间记忆仍保持隔离不可见。

---

## 4. 团队共享空间（Team Shared Spaces）

团队共享空间遵循严格的三层职责分离：**「成员管理」**控制团队准入；**「来源贡献」**显式授权哪些成员的哪类原始记忆参与汇总（加入团队不会自动暴露成员私有记忆）；**「读取权限（ACL）」**控制最终生成的团队记忆对谁可见。

### 4.1 后端配置与管理服务启动

团队空间支持 openGauss + AGFS（openGauss 存控制面目录、权限、任务与向量索引，AGFS 存正文版本）或纯 SQL 后端。多副本部署必须配置相同的 `OGMEM_SPACE_CURSOR_SECRET` 用于签名分页游标：

```yaml
shared_spaces:
  enabled: true
storage:
  backend: agfs                      # agfs 或 sql
  dialect: opengauss
  pool_size: 5
agfs:
  base_url: http://127.0.0.1:1833
  mount_prefix: /local/plugin
vector_db:
  type: opengauss
  dimension: 1024
  table_name: vector_index
auth:
  role_control_enabled: true
```

启动团队空间管理服务（默认监听 `127.0.0.1:8091`，同源提供 Memory Viewer、`/management/spaces` 与 `/api/spaces/search`）：

```bash
export OGMEM_CONFIG=./ogmem.yaml
export STORAGE_DB_CONNECTION_STRING='host=127.0.0.1 port=5432 dbname=ogmemory user=ogmemory password=YOUR_PASSWORD'
export VECTOR_DB_CONNECTION_STRING="$STORAGE_DB_CONNECTION_STRING"
export OG_ROOT_API_KEY='YOUR_ROOT_KEY'
python -m server.management_app
```

### 4.2 前台六步操作流程

打开 `http://127.0.0.1:8091/memory-viewer/`，使用本租户已注册用户 API Key 连接后进入左侧 **团队空间**：

1. **创建团队空间**：点击「创建团队空间」，填写空间标识（≤ 64 字符）与租户内唯一名称（≤ 128 字符），创建者自动成为团队所有者。

![创建团队空间](../images/team-spaces/01-create.png)

2. **成员管理**：在右侧「添加已注册成员」按关键字或身份类型筛选本租户用户与 Agent（勾选跨页保留），在「当前成员」中为用户分配 **`团队成员`** 或 **`团队管理员`** 角色（Agent 以成员身份加入），点击「保存成员」生效。

![已注册成员选择与管理](../images/team-spaces/02-members.png)

3. **来源贡献授权**：点击「增加来源贡献」，选择已授权成员及该来源实际存在的记忆类别（用户记忆常用 `case`、`event`、`entity`，Agent 经验常用 `experience`），设为「启用」并保存。成员仅可授权本人记忆及归属本人的 Agent 记忆，租户管理员可代为授权。

![配置来源贡献](../images/team-spaces/03-sources.png)

4. **配置自由文本整理规则**：进入「规则」页签点击「新增规则」，用自然语言定义需要沉淀的经验范围、字段要求与 Markdown 格式，启用并保存。成员或来源变动会自动刷新待处理输入，规则修订仅在显式保存时更新。

![自由文本规则](../images/team-spaces/04-rule.png)

5. **检索与浏览团队记忆**：已授权来源写入新记忆后，后台任务按规则自动生成、更新并索引团队记忆。在「团队记忆」中支持 **关键词检索**（全文与中文子串）、**语义检索**（Embedding 相似度）与 **混合检索**（排名融合），点击「查看详情」阅读正文与来源记录。

![团队记忆和检索](../images/team-spaces/05-memories.png)

6. **单条读取权限（ACL）与成员移出**：在条目详情页，具备管理权限者可将「读取权限」设为 **继承团队权限** 或 **指定成员读取**。手工指定的 ACL 随对应团队记忆后续更新自动继承；成员移出团队后其来源贡献自动暂停，系统基于剩余有效来源重算更新团队记忆。

![团队记忆读取权限](../images/team-spaces/06-permissions.png)

> **通过已对接 Agent 体验团队记忆**：完成上述六步配置后，在接入 MCP 的 Agent 客户端中启用 `search_shared_memory` 工具（并配置对应成员 API Key），团队成员在日常对话中即可由 Agent 直接检索已授权的团队记忆；受托 Agent 携带 `X-Agent-Id` 调用时会自动校验用户与 Agent 双重权限。

### 4.3 团队空间权限矩阵

| 操作 | 允许执行的身份 |
| --- | --- |
| 读取「继承团队权限」的团队记忆 | 当前有效成员、团队所有者、团队管理员、租户管理员 |
| 读取「指定成员读取」的团队记忆 | 指定读者名单内的有效成员、团队所有者、团队管理员、租户管理员 |
| 管理成员、规则、单条读取权限与团队名称 | 团队所有者、团队管理员、租户管理员 |
| 授权或编辑来源贡献 | 来源用户本人、Agent 归属所有者、租户管理员 |
| 删除来源贡献 | 来源所有者、团队所有者、团队管理员、租户管理员 |
| 归档、转移所有者、删除团队空间 | 团队所有者、租户管理员 |

> 受托 Agent 检索（请求携带 `X-Agent-Id`）时，调用用户与该 Agent 必须**同时满足**团队成员关系与单条读取权限。

### 4.4 HTTP / MCP 接口与乐观并发规范

所有团队空间写接口要求幂等请求头 `Idempotency-Key`，更新与删除操作须携带对应修订号 `If-Match`（冲突返回 HTTP `409` / `412`，重新读取后重试）：

| 操作 | 方法与路径 | 必需请求头 |
| --- | --- | --- |
| 创建团队空间 | `POST /management/spaces` | `Idempotency-Key` |
| 新建来源贡献 / 规则 | `PUT /management/spaces/{space_id}/sources/{binding_id}`<br>`PUT /management/spaces/{space_id}/rules/{rule_id}` | `Idempotency-Key`、`If-None-Match: *` |
| 更新成员 / 配置 / 读取权限 / 删除团队 | `PUT .../members`、`PUT .../acl`、`DELETE /management/spaces/{space_id}` | `Idempotency-Key`、`If-Match: "<authz_rev>"` |
| 更新 / 删除规则 | `PUT / DELETE /management/spaces/{space_id}/rules/{rule_id}` | `Idempotency-Key`、`If-Match: "<rule_rev>"` |
| 更新 / 删除来源 | `PUT / DELETE /management/spaces/{space_id}/sources/{binding_id}` | `Idempotency-Key`、`If-Match: "<grant_rev>"` |
| 查看任务、条目与权限 | `GET .../jobs`、`GET .../items`、`GET .../permissions?item_id=...` | `X-API-Key` |
| 外部检索 / MCP 检索 | `POST /api/spaces/search`（MCP：`search_shared_memory`） | `X-API-Key`（受托 Agent 另附 `X-Agent-Id`） |

```bash
# 创建团队空间并执行混合检索
curl -fsS -X POST "http://127.0.0.1:8091/management/spaces" \
  -H "X-API-Key: $ALICE_KEY" -H "Content-Type: application/json" \
  -H "Idempotency-Key: create-db-ops-001" \
  -d '{"space_id":"database-ops","name":"数据库运维团队"}'

curl -fsS -X POST "http://127.0.0.1:8091/api/spaces/search" \
  -H "X-API-Key: $BOB_KEY" -H "Content-Type: application/json" \
  -d '{"query":"连接池耗尽排查步骤","space_ids":["database-ops"],"kind":"experience","mode":"hybrid","top_k":100,"limit":20,"max_context_tokens":8192}'
```

### 4.5 后台隐私脱敏与并发执行机制

整理前的来源摘录以及生成后的标题、摘要与正文均经过自动脱敏，默认遮蔽邮箱、中国大陆手机号与 18 位身份证号。管理员可在规则 `spec` 中追加自定义业务脱敏词（对前台展示与检索结果同步生效）：

```json
{
  "privacy_policy": {
    "redact_terms": ["示例客户公司", "张某（客户联系人）"]
  }
}
```

后台整理任务通过数据库租约防重并异步分页执行（LLM 调用位于数据库事务之外）；检索路径先批量校验成员授权与版本号，再并发回源读取正文并在返回前二次复核权限。

---

## 5. 效果验证与常见问题排查

### 验收要点

1. **权限边界验证**：分别以团队成员与非成员用户 Key 调用 `POST /api/spaces/search`，确认成员可检索到按规则生成的脱敏正文，非成员返回空或无权访问；修改单条条目为「指定成员读取」后，未在读者名单内的普通成员无法读取该条目。
2. **来源贡献闭环**：来源 Agent 写入匹配类别的新记忆后，在 `GET /management/spaces/{space_id}/jobs` 确认后台整理任务完成，在「团队记忆」中核对条目 ID、来源类别与脱敏结果。

### 常见问题排查

| 现象 | 根因与排查步骤 |
| --- | --- |
| 成员已加入团队但检索不到团队记忆 | 依次核对：来源贡献已开启且所选类别与来源实际记忆类别一致 → 规则处于启用状态 → `GET .../jobs` 无失败或积压任务 → 目标条目单条 ACL 允许当前成员读取（带 `X-Agent-Id` 时需用户与 Agent 双重满足权限）。 |
| 管理接口更新成员/规则/来源失败 | 检查是否提供唯一 `Idempotency-Key`，且 `If-Match` 携带的是最新修订号（`authz_rev` / `rule_rev` / `grant_rev`）；发生并发冲突时重新拉取最新状态再提交。 |
| 多副本环境下团队分页游标校验失败 | 确认所有 `server.management_app` 副本配置了相同的 `OGMEM_SPACE_CURSOR_SECRET`。 |
| 个人用户无法通过 `/api/v1/admin/*` 注册主体 | 确认服务端已开启 `auth.role_control_enabled: true`；创建租户必须使用 `ROOT_KEY`，创建用户/Agent 需使用租户管理员 `ADMIN_KEY`。 |
