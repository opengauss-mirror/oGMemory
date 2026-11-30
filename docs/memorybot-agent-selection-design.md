# memoryBot 会话身份与读取范围设计

## 1. 概述

会话入口统一承载身份配置、读取范围确认和记忆问答。“查记忆”的查询能力通过对话及已有记忆界面承载，首次使用直接进入会话身份配置。

| 设计约定 | 行为 |
| --- | --- |
| 专用身份 | 首次为用户新注册 memoryBot 专用 Agent，归属明确的租户和用户 |
| 跨会话使用 | 后续会话沿用该用户的专用 Agent；需要独立身份时另建 |
| 读取范围 | 逐项选择用户记忆、指定 Agent 记忆及知识库；保存到会话，由服务端执行 |
| 身份与来源说明 | 设置中显示执行用户，记忆来源按用户记忆与 Agent 记忆分组；输入区按需说明发送阻塞原因 |
| 管理配置 | ROOT选择租户和用户；租户管理员在本租户内配置；普通用户配置自己的专用身份 |

身份未就绪时展示配置步骤与阻塞原因。来源目录与会话使用统一授权解析，选择后显示实际可读范围。

本方案使用oGMemory既有租户、用户、Agent和记忆归属。专用Agent为新增注册记录；用户事实、会话原文与摘要仍按原生规则归入用户空间，Agent经验按原生规则归入专用Agent空间。当前会话消息属于会话上下文；下述读取范围控制长期记忆和取材资料。

会话设置采用“会话身份、记忆来源、知识库”三个页签。用户记忆组显示当前租户、执行用户及主导航记忆页中的对应位置；Agent 记忆组区分当前专用 Agent 经验和其他只读来源。长期资料以知识库为选择单位，库内新增文档在索引完成后动态参与检索。每次执行重新核对知识库原生读取权限。消息附件按本条消息单独参与取材。

## 2. 组件功能清单

| 功能 | 组件 | 输入 → 输出 | 接口 / 用例 |
| --- | --- | --- | --- |
| F1 配置专用身份 | 会话身份配置表单 | 租户、用户、名称 → 专用Agent及配置记录 | I1、I2 / T1、T2 |
| F2 恢复默认身份 | 专用身份服务 | 当前执行用户 → 已就绪的默认专用身份 | I1 / T3 |
| F3 配置读取范围 | 读取范围表单 | 已授权来源 → 明确选定的记忆空间与资料 | I3、I4 / T4 |
| F4 创建及恢复会话 | 会话上下文控制器 | 专用身份、范围 → 固定身份及范围的会话 | I5 / T3、T5 |
| F5 执行身份解析 | 身份授权解析器 | 当前凭据、目标租户与用户 → 操作者、真实执行用户 | 全部Bot接口 / T1、T2 |
| F6 执行范围约束 | 统一读取策略 | 当前权限、会话选择、模板声明 → 有效读取集合 | I4、I6 / T4、T7 |
| F7 状态解释 | 会话设置与输入区状态 | 身份、范围、就绪条件 → 可见说明与恢复动作 | I4 / T6 |

Agent注册复用控制平面注册服务；配置记录和会话沿用Bot共享SQL存储。记忆正文可使用SQL或AGFS，身份注册表使用对应控制平面适配。身份与范围预览同步返回，任务沿用既有异步执行链路。

## 3. 交互与关键机制

### 3.1 首次配置与日常使用

| 页签 | 内容与操作 |
| --- | --- |
| 会话身份 | 执行用户、专用 Agent 选择；展开“新建 Agent”注册独立身份；管理员选择租户及执行用户 |
| 记忆来源 · 用户记忆 | 显示当前租户和执行用户；“我的记忆”对应记忆页 users 下该用户的事实、偏好与会话归档 |
| 记忆来源 · Agent 记忆 | 当前专用 Agent 的经验，以及其他已授权 Agent 的只读经验；对应记忆页 agents 下各 Agent 的记忆 |
| 知识库 | 按个人或共享知识库整库勾选 |
| 公共操作 | 取消；保存并用于新会话 |

普通用户的租户和用户由凭据确定。已配置过的用户通过“会话设置”选择专用身份及读取来源，并可展开“新建 Agent”注册独立身份。专用身份列表标明默认项；历史会话沿用创建时的身份。

创建身份与开始会话分两步：注册成功后返回真实Agent ID，再编辑具体读取来源。关闭配置表单后，已注册身份可在下次继续使用。反复连接、刷新和新建会话沿用同一默认身份。

| 场景 | 默认行为 |
| --- | --- |
| 首次配置 | 新注册专用Agent；默认读取本人用户记忆及该Agent记忆 |
| 后续新会话 | 沿用用户明确选定的专用身份，复制该身份保存的默认范围；首次进入使用用户默认身份 |
| 另建专用Agent | 注册另一专用身份；默认仅读取新Agent记忆，可显式加入其他来源 |
| 打开历史会话 | 使用原会话绑定的Agent及范围 |
| 刷新页面 | 按执行用户恢复所打开的会话；新草稿恢复有效的已选身份，缺少选择时使用默认项 |
| 修改默认范围 | 作用于随后创建的会话；已有会话保留自己的范围 |

另建身份分开保存Agent经验，完成后成为当前选择；用户可在配置中切回默认项或其他专用身份。查看历史保持新会话的身份选择。记忆来源分组说明用户事实与归档归执行用户，Agent 经验归对应 Agent，用户记忆可跨专用身份复用。

### 3.2 读取与写入边界

| 来源 | 可选择条件 | 会话行为 |
| --- | --- | --- |
| 当前用户记忆 | 真实执行用户的本人空间 | 按选定范围读取，包含有效归档和摘要 |
| 专用Agent记忆 | 注册归属为该执行用户 | 读取该Agent已有经验，后续Agent经验归该身份 |
| 其他Agent记忆 | 当前用户自有或已获共享授权 | 逐项加入只读来源 |
| 知识库 | 当前用户可读的个人或共享知识库 | 会话固定库选择，检索时读取库内已索引文档并核对权限 |
| 消息附件 | 当前用户可读取的消息所选资料 | 按本条消息核对访问权并参与取材 |

来源目录列出实际使用权限；选中来源形成固定白名单。有效读取集合为：

```text
当前执行用户的读取授权 ∩ 会话选择的记忆空间 ∩ 模板声明范围
```

自由对话使用前两项；模板声明进一步收窄范围。用户后续获得新的授权时，可在配置中主动加入来源。知识库按整库选择和原生访问控制核对，消息附件按本条消息选择。团队记忆使用既有团队空间检索入口。

新增公开字段 `Scope.memory_owners` 复用既有内部空间标识，如 `user:alice`、`agent:mb_a1`。显式空数组表示长期记忆读取集合为空；当前会话消息仍参与对话。存量请求省略此字段时保持既有范围语义，新配置始终保存明确数组。

检索、上下文组装、SQL与AGFS目录枚举、按URI读取、工具调用、资料加载共用同一策略。模板计算保留与 `memory_owners` 的交集，读取策略在内容进入回答上下文前生效。

Bot写入目标限定在当前用户及专用Agent空间，并继续受原生操作权限约束。作为资料来源的其他Agent提供只读取材；记忆更正、遗忘及后台写入均核对写入目标。

### 3.3 管理员配置与真实执行用户

| 当前连接 | 配置范围 | 执行规则 |
| --- | --- | --- |
| ROOT | 有权管理的租户及其用户 | 主动选择目标用户，以该用户实际权限执行 |
| 租户ADMIN | 当前租户用户 | 默认使用已登记的本人；为其他用户配置时明确选择目标 |
| MEMBER | 当前用户 | 服务端固定租户及用户，仅创建本人专用Agent |

管理员为目标用户配置并发起Bot会话属于新增委托执行能力。Bot请求用 `X-Bot-Account-ID`、`X-Bot-User-ID` 传递已选择的目标；服务端每次验证操作者管理权限、用户有效状态及Agent归属，再通过目标用户有效凭据构造真实执行上下文。操作者与执行用户分别审计。

身份授权解析位于Bot请求入口：当前凭据解析为 `g.bot_actor`，经授权的真实执行用户形成 `g.bot_ctx`。事务、列表、会话及任务接口均使用执行用户上下文；已有会话从持久化记录确定Agent和范围。尚未选择目标的管理连接返回待配置状态。

注册用户凭据也可能具有ADMIN角色。默认目标依据“是否为已登记用户”判断；跨用户执行依据明确的管理授权判断。后台继续使用目标用户的 `credential_ref`，同时保存操作者凭据引用、用户创建时间、专用身份及范围快照。管理凭据保存在既有连接机制中，目标用户凭据由服务端解析。

### 3.4 就绪状态与操作反馈



| 状态 | 输入区说明与动作 |
| --- | --- |
| 等待配置 | “请选择会话所属租户和用户，创建专用身份。” → 打开配置 |
| 注册中 | “正在为 tenant-a / Alice 注册专用Agent…” |
| 需要处理 | 显示具体字段与原因 → 重试注册、调整来源或重新选择执行用户 |
| 载入会话 | “正在打开会话并核对读取范围…”；就绪后恢复发送 |
| 任务执行中 | 显示当前执行过程及停止入口 |
| 输入为空 | “输入消息，或选择资料、模板后发送。” |
| 就绪 | 恢复发送；身份与来源通过“会话设置”查看和调整 |

前台分离身份配置、草稿和历史会话状态。请求序号与身份、范围、模板、附件组成查询键，只有最新响应可以提交上下文。正文编辑更新本地输入校验和待发送快照。模板独立加载，历史内容及所属身份保持可读。

当前绑定及会话指针按执行租户、用户分区保存。切换执行目标时停止原事件流，清理旧列表、草稿、附件、请求及幂等状态，再恢复目标用户上下文。

同一“身份配置”表单服务于对话与新建计划会话。已有计划显示所属会话身份及范围；上传资料、记忆操作显示执行用户。界面保持黑白灰，复用现有表单、dialog、焦点与状态提示；记忆来源选择支持搜索与分页，用户和 Agent 来源分别编排。

### 3.5 注册幂等与恢复

先持久化专用身份预留记录，再注册固定Agent ID，最后将配置标记就绪。Agent注册与Bot存储采用分步持久化，记录操作号和请求摘要。重复请求核对同一操作及归属后恢复到下一步；响应丢失后继续使用预留Agent ID。

默认身份按租户、用户及用户创建时间唯一。另建身份使用独立幂等键和预留记录。Bot配置使用SQL唯一约束及短事务锁；Agent注册采用控制平面SQL事务或AGFS身份变更锁。进程恢复时核对Agent注册结果及归属，再完成配置。创建会话为另一个幂等动作，复用已就绪专用身份。

## 4. 数据模型

### 4.1 专用身份配置 `bot_identity`

该表通过既有Bot共享SQL存储维护，独立于记忆正文使用SQL还是AGFS。

| 字段 | 类型与约束 | 含义 |
| --- | --- | --- |
| `account_id` | VARCHAR(128)，必填 | 所属租户 |
| `binding_id` | VARCHAR(64)，必填；与租户构成主键 | 专用身份配置记录ID |
| `user_id`、`user_created_at` | VARCHAR(128)、TIMESTAMPTZ，必填 | 真实执行用户及其创建时间 |
| `agent_id` | VARCHAR(128)，必填；租户内唯一 | 新注册的专用Agent |
| `is_default` | BOOLEAN，默认false | 是否为该用户默认专用身份 |
| `state` | VARCHAR(24)，必填 | `provisioning/ready/action_required` |
| `default_scope` | JSONB，必填 | 新会话默认读取范围 |
| `operation_id`、`request_digest` | VARCHAR(64)，必填 | 注册幂等操作号及规范请求摘要 |
| `configured_by` | JSONB，必填 | 配置操作者身份及审计引用 |
| `revision` | BIGINT，默认1，≥1 | 配置并发更新校验值 |
| `created_at`、`updated_at` | TIMESTAMPTZ，默认当前时间 | 生命周期时间 |

```sql
CREATE TABLE IF NOT EXISTS bot_identity (
 account_id VARCHAR(128) NOT NULL, binding_id VARCHAR(64) NOT NULL,
 user_id VARCHAR(128) NOT NULL, user_created_at TIMESTAMPTZ NOT NULL,
 agent_id VARCHAR(128) NOT NULL, is_default BOOLEAN NOT NULL DEFAULT FALSE,
 state VARCHAR(24) NOT NULL, default_scope JSONB NOT NULL,
 operation_id VARCHAR(64) NOT NULL, request_digest VARCHAR(64) NOT NULL,
 configured_by JSONB NOT NULL, revision BIGINT NOT NULL DEFAULT 1,
 created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
 updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY(account_id,binding_id), UNIQUE(account_id,agent_id),
 CHECK(state IN ('provisioning','ready','action_required')), CHECK(revision>=1)
);
CREATE UNIQUE INDEX IF NOT EXISTS bot_identity_default
 ON bot_identity(account_id,user_id,user_created_at) WHERE is_default;
```

默认身份的发现及预留在短SQL事务中完成，跨实例得到同一默认绑定；Agent注册在该事务提交后执行，完成后再提交就绪状态。配置按 `binding_id` 定位。

### 4.2 既有注册表与会话扩展

| 对象 | 字段与约束 |
| --- | --- |
| Agent注册表 | 增加 `purpose="memorybot"`、`provisioning_operation_id`、可选 `display_name`（≤64字符）、`description`（≤240字符）；归属仍用 `owner_user_id` |
| `bot_session` | 增加 `binding_id`（可空，兼容存量）；既有 `agent_id` 保存专用Agent；`scope` 保存读取快照，创建后固定 |
| `Scope` | `{memory_scope:"user"|"authorized",memory_owners:string[]或省略,knowledge_base_ids:string[],resource_ids:string[]}`；记忆空间与知识库各最多100项；知识库内容动态读取，resource_ids保留原有接口兼容 |
| 任务授权快照 | 沿用 `credential_ref`；附操作者引用、目标用户创建时间、`binding_id`、身份配置修订号及范围摘要 |

```sql
ALTER TABLE cp_agents ADD COLUMN IF NOT EXISTS purpose VARCHAR(32) NOT NULL DEFAULT '';
ALTER TABLE cp_agents ADD COLUMN IF NOT EXISTS provisioning_operation_id VARCHAR(64) NOT NULL DEFAULT '';
ALTER TABLE cp_agents ADD COLUMN IF NOT EXISTS display_name VARCHAR(64) NOT NULL DEFAULT '';
ALTER TABLE cp_agents ADD COLUMN IF NOT EXISTS description VARCHAR(240) NOT NULL DEFAULT '';
ALTER TABLE bot_session ADD COLUMN IF NOT EXISTS binding_id VARCHAR(64);
```

AGFS控制文件复用 `accounts/{account_id}/_system/agents.json`，每个Agent保存相同元数据；SQL读写投影、分页和管理详情同步扩展。新字段默认值兼容原有记录。存量会话保持原Agent绑定；新配置通过注册流程建立专用身份。

## 5. 接口与回显

以下为方案新增或扩展契约。Bot接口使用 `X-API-Key` 或既有Bearer凭据，成功返回 `{request_id,data}`；写请求使用 `Idempotency-Key`。管理员选择的目标通过Bot专用请求头传递，所有接口重新核对授权。

| 接口 | 调用方式 | 输入与输出 |
| --- | --- | --- |
| I1 专用身份目录与详情 | `GET /api/v1/bot/identities`；`GET /api/v1/bot/identities/{binding_id}` | 返回该用户专用身份目录及默认项；详情返回状态、修订号、范围和阻塞原因 |
| I2 注册专用身份 | `POST /api/v1/bot/identities` | `mode=default/isolated`、名称；返回 `binding_id`、新Agent、状态、默认范围；默认身份已就绪时返回该配置 |
| I3 保存默认范围 | `PATCH /api/v1/bot/identities/{binding_id}` | `expected_revision`、`default_scope`；返回更新后的配置 |
| I4 上下文与来源核对 | `GET /api/v1/bot/context`；`POST /api/v1/bot/context-preview` | GET按 `binding_id` 或 `session_id` 读取摘要；POST核对完整草稿 |
| I5 创建与读取会话 | `POST /api/v1/bot/sessions`；`GET /api/v1/bot/sessions/{id}` | 创建使用 `binding_id`、标题、可选scope；省略scope时复制默认值 |
| I6 对话任务 | `POST /api/v1/bot/sessions/{id}/tasks` | 沿用正文、附件、模板、输出格式；返回202及任务查询入口 |
| I7 读取来源目录 | `GET /api/v1/bot/memory-sources?q=…&limit=30&after=…` | 当前执行用户可读的用户/Agent空间；`items`、`next_after`；选中项独立回显 |
| 知识库目录 | `GET /api/v1/bot/knowledge-bases` | 当前执行用户可读的个人及共享库；返回 `available`、`items`，按库ID保存选择 |

I7：`q`可选，≤240字符；`limit`为1—100，默认30；`after`为上一页末项的规范空间标识。项目结构为 `{owner_space,display_name,kind,account_id}`，`kind=user/agent`。可重复传 `selected_owner_space`（≤100项），响应另附 `selected` 展示已选且有效来源，独立于搜索和分页；`unavailable` 返回当前已选来源中需要处理的 `{owner_space,message}`，用于配置调整。

知识库目录复用原生权限。响应示例：

```json
{"request_id":"catalog-alice-001","data":{"available":true,"items":[{"id":"ab6abece-6f35-4ac0-a4db-d0034c601504","name":"发布资料","visibility":"private","owner_user_id":"alice","is_default":false,"members":[],"permissions":{"read":true,"write":true,"manage":true}}]}}
```

将返回的ID加入 `default_scope.knowledge_base_ids`，保存后创建会话。模板目录支持重复查询参数 `knowledge_base_id`，与会话选择一致；消息附件仍通过 `file_ids` 传入。

### 注册与配置

```http
POST /api/v1/bot/identities HTTP/1.1
X-API-Key: <当前连接凭据>
X-Bot-Account-ID: tenant-a
X-Bot-User-ID: alice
Idempotency-Key: setup-alice-001
Content-Type: application/json

{"mode":"default","display_name":"Alice 的 memoryBot"}

HTTP/1.1 201 Created
Content-Type: application/json

{"request_id":"setup-alice-001","data":{"binding_id":"bi_a1","account_id":"tenant-a","user_id":"alice","agent_id":"mb_a1","display_name":"Alice 的 memoryBot","is_default":true,"state":"ready","revision":1,"default_scope":{"memory_scope":"authorized","memory_owners":["user:alice","agent:mb_a1"],"knowledge_base_ids":[],"resource_ids":[]}}}
```

注册中返回202，`Location: /api/v1/bot/identities/{binding_id}`，响应 `data` 包含 `binding_id`、`agent_id`、`state:"provisioning"`、`revision`、`blocking_reasons` 及 `retry_after_seconds:2`。前台查询该详情，最长30秒；详情为 `ready` 时进入范围确认，为 `action_required` 时显示原因及恢复入口。继续注册沿用原幂等键和请求体。已存在的默认配置返回200。

普通用户可省略目标请求头，服务端固定本人。Agent ID由服务端生成；自助注册入口约束为本人专用身份，复用底层注册逻辑。

```http
PATCH /api/v1/bot/identities/bi_a1 HTTP/1.1
X-API-Key: <当前连接凭据>
X-Bot-Account-ID: tenant-a
X-Bot-User-ID: alice
Idempotency-Key: scope-alice-001
Content-Type: application/json

{"expected_revision":1,"default_scope":{"memory_scope":"authorized","memory_owners":["user:alice","agent:mb_a1","agent:delivery"],"knowledge_base_ids":["ab6abece-6f35-4ac0-a4db-d0034c601504"],"resource_ids":[]}}
```

成功返回200，`revision=2` 及保存的完整 `default_scope`。保存后用于新会话，设置中保留各组来源勾选。

### 创建会话与发送

```http
POST /api/v1/bot/sessions HTTP/1.1
X-API-Key: <当前连接凭据>
X-Bot-Account-ID: tenant-a
X-Bot-User-ID: alice
Idempotency-Key: session-alice-001
Content-Type: application/json

{"title":"发布交接","binding_id":"bi_a1"}

HTTP/1.1 201 Created
Content-Type: application/json

{"request_id":"session-alice-001","data":{"session_id":"s_a1","title":"发布交接","binding_id":"bi_a1","agent_id":"mb_a1","scope":{"memory_scope":"authorized","memory_owners":["user:alice","agent:mb_a1","agent:delivery"],"knowledge_base_ids":["ab6abece-6f35-4ac0-a4db-d0034c601504"],"resource_ids":[]},"session_generation":1,"next_seq":1,"revision":1,"archived":false,"created_at":"2026-11-28T00:00:00Z","updated_at":"2026-11-28T00:00:00Z"}}
```

I6请求体示例为 `{"text":"结合已记录的发布经验整理交接事项","file_ids":[],"template_id":null,"output_format":"markdown","delivery":{"channel":"web"}}`。返回202后，通过既有任务查询与流式事件显示回复、来源和记忆保存状态。

### 身份、范围及发送原因

I4返回 `actor`、`execution_identity`、`binding_id`、`agent`、`memory`、`conversation_ready`、`blocking_reasons`。其中 `memory` 包含已授权集合、本次有效集合、资料数量和写入归属；原因项为 `{code,message,action:{type,label}}`。

```json
{
  "request_id":"req_context",
  "data":{
    "actor":{"role":"ROOT","user_id":"root"},
    "execution_identity":{"account_id":"tenant-a","user_id":"alice","role":"MEMBER"},
    "binding_id":"bi_a1",
    "agent":{"agent_id":"mb_a1","owner_user_id":"alice","display_name":"Alice 的 memoryBot"},
    "memory":{"authorized_owner_spaces":["user:alice","agent:mb_a1","agent:delivery"],"effective_owner_spaces":["user:alice","agent:mb_a1"],"selected_resource_count":0,"selected_knowledge_base_count":1,"write_owner_spaces":["user:alice","agent:mb_a1"]},
    "conversation_ready":true,
    "blocking_reasons":[]
  }
}
```

预览输入包含 `binding_id`、`scope` 和任务输入字段，使用独立的预览模型允许空草稿；正文必填等完整性由前台按模板声明校验，正式受理再完整检查。`conversation_ready` 与前台输入、会话载入、任务状态共同决定发送门槛。

| 状态 / 回显 | 页面动作 |
| --- | --- |
| 配置未就绪，`IDENTITY_SETUP_REQUIRED` | 显示“为当前用户配置专用Agent” |
| 来源需调整 | 指明记忆空间或资料，保留草稿与有效选择 |
| 401 `UNAUTHENTICATED` | 更新当前连接 |
| 403 `PERMISSION_DENIED` | 核对操作者管理权、执行用户或来源授权 |
| 409 配置修订冲突 | 展示当前配置，保留待保存内容供核对 |
| 注册或依赖处理中 | 显示已完成阶段及重试入口，沿用同一幂等键 |

业务错误沿用 `{request_id,error:{code,message,details}}`；就绪原因属于上下文响应。所有原因与配置对象关联，输入区按需显示阻塞原因与恢复动作。

## 6. 上下文图

```mermaid
flowchart LR
    U[用户或管理员] -->|配置与对话| UI[会话设置]
    subgraph Bot[memoryBot]
        UI -->|HTTP| A[身份授权解析器]
        A --> P[专用身份服务]
        A --> S[会话与任务服务]
        S --> R[统一读取策略]
    end
    P -->|新注册Agent| C[oGMemory身份注册表]
    P -->|配置与恢复记录| D[既有Bot存储]
    S -->|绑定与任务| D
    A -->|有效用户与当前授权| C
    R -->|受限读取| M[用户记忆 Agent记忆 已选资料]
    S -->|核对目标后写入| M
```

客户端明确选择执行用户；服务端保留操作者审计，以执行用户的实际权限完成业务。注册表与Bot存储均使用现有部署选择。

## 7. 调用与状态流程

### 首次配置到对话

```mermaid
sequenceDiagram
    actor U as 用户或管理员
    participant UI as 会话配置
    participant P as 专用身份服务
    participant C as 身份注册表
    participant S as 会话与任务服务
    U->>UI: 确定租户和执行用户
    UI->>P: I1 获取默认专用身份
    alt 首次配置
        UI->>P: I2 创建专用身份
        P->>P: 持久化固定Agent ID与操作号
        P->>C: 注册Agent并绑定执行用户
        C-->>P: 注册结果
        P->>P: 标记ready
    end
    P-->>UI: 专用Agent与默认范围
    U->>UI: 核对具体读取来源
    UI->>P: I3 保存范围，I4预览
    P-->>UI: 实际读取集合与就绪状态
    UI->>S: I5 创建绑定会话
    S-->>UI: session_id与范围快照
    U->>UI: 发送消息
    UI->>S: I6 提交任务
    S->>S: 重验操作者 执行用户及读取策略
    S-->>UI: 回复 来源 记忆回执
```

### 配置恢复

```mermaid
flowchart TD
    A[进入对话] --> B[解析目标租户与用户]
    B --> C{默认专用身份状态}
    C -->|首次| D[预留配置及固定Agent ID]
    D --> E[注册Agent]
    C -->|provisioning| F[核对预留操作与注册结果]
    F --> E
    E --> G[标记ready]
    C -->|ready| H[展示归属及默认范围]
    G --> H
    H --> I[用户确认读取来源]
    I --> J[创建会话并冻结身份及范围]
    J --> K[上下文就绪后发送]
    F -->|需要处理| L[显示原因与恢复入口]
    L --> F
```

### 逻辑对象职责

```mermaid
classDiagram
    class BotIdentityService {
        resolveTarget(actor, target)
        ensureDefault(target, requestId)
        createIsolated(target, requestId)
        saveScope(bindingId, revision, scope)
    }
    class BotReadPolicy {
        resolve(nativeGrants, sessionScope, template)
        authorizeMemory(ownerSpace)
        authorizeResource(uri)
    }
    class ConversationContextController {
        configureIdentity()
        previewContext()
        openSession(sessionId)
        sendReadySnapshot()
    }
    ConversationContextController --> BotIdentityService
    ConversationContextController --> BotReadPolicy
```

以上为逻辑拆分：注册复用现有身份存储；原生权限继续由oGMemory校验；Bot读取策略在现有模板、上下文组装及工具读取路径共同使用。

## 8. 质量与部署设计

| 目标 | 机制与观测 | 验收 |
| --- | --- | --- |
| 注册可靠性 | 固定预留Agent ID、请求摘要和分阶段状态；Bot配置SQL唯一约束，控制平面按SQL或AGFS适配锁；恢复沿用操作号 | T1、T8 |
| 多实例一致 | 默认身份和范围配置存共享后端；两个实例按同一执行用户查到相同绑定 | T3、T8 |
| 读取范围一致 | 所有读取入口执行同一交集，范围进入任务快照及检索缓存键；显式空集合按空处理 | T4、T7 |
| 身份安全 | 每请求验证操作者和目标；后台重验用户创建时间、凭据有效性及委托授权；写前核对目标 | T2、T7 |
| 委托撤权 | 保存操作者服务端凭据引用；核对当前管理凭据或注册用户角色及代次。失去授权的待执行/周期任务显示需重新配置，运行任务在下一操作前重验 | T7 |
| 响应时延 | 设计目标：1000项来源、20并发下，目录和预览服务端p95≤500ms；分页30项，搜索300ms延迟，支持输入法 | T9 |
| 页面可理解性 | 显示执行归属、读写范围、发送原因；375px和桌面保持可操作；状态变化可播报 | T6、T9 |
| 发布恢复 | 先迁移字段和存储映射，再发布注册与读取策略，最后接入配置界面；存量会话保留绑定及缺省范围语义 | T8 |

日志关联 `request_id`、操作者、执行用户、专用身份、注册阶段和范围摘要。运行指标区分注册耗时、目录耗时、预览耗时和具体阻塞原因。凭据引用为服务端受保护记录，审计日志保留身份标识。

## 9. 验收用例

准备租户tenant-a、有效用户Alice和Bob；Alice具有可读的业务Agent delivery。通过前台 `/memory-viewer/#bot` 或上述公开接口执行。以下为待执行用例。

| 用例与证明能力 | 操作 | 预期结果与核验 |
| --- | --- | --- |
| T1 首次创建专用身份 | ①管理员选择tenant-a/Alice；②创建专用Agent；③核对范围；④开始会话并发送；⑤查询配置、注册表及任务 | 新Agent的owner为Alice；配置ready；任务真实用户为Alice，Agent与会话绑定一致 |
| T2 普通用户完成自助配置 | ①Alice用户凭据进入对话；②核对只读租户/用户；③首次创建并发送 | 通过受限注册能力完成本人专用身份；操作者、执行用户、注册归属均为Alice |
| T3 默认身份跨会话沿用 | ①刷新页面；②新建两会话；③从另一实例再打开；④查询绑定及注册记录 | 同一默认binding和Agent；各会话ID不同，范围为各自创建时的快照 |
| T4 选定来源形成实际取材范围 | ①本人及专用Agent中准备可辨识事实；②勾选两个空间并提问；③再建立加入delivery来源的会话并提问；④核对任务范围、引用owner和上下文 | 有效来源与保存白名单对应；新增选定来源可参与回答；模板结果与三者交集一致 |
| T5 另建身份与历史绑定明确 | ①另建专用Agent；②核对默认仅读取该Agent的配置；③发送；④分别重开默认身份和另建身份的历史会话 | Agent、身份配置分别保存；历史会话保持绑定；用户记忆读写归属说明清楚 |
| T6 发送条件可解释 | ①初次进入；②完成身份配置；③通过会话设置核对执行用户和各组来源；④输入消息发送；⑤在正常网络节流下切换历史会话 | 每阶段说明与发送门槛一致；目标就绪后任务发送到所显示会话；读写范围与I4一致 |
| T7 全部执行路径使用同一范围 | ①使用已选来源完成普通问答、模板、按URI读取、资料问答及记忆操作；②分别以SQL和AGFS后端执行；③查询任务、工具步骤、引用和写入回执 | 各路径范围来自同一策略；写入归属符合用户及专用Agent目标与原生权限；actor和目标用户可追溯 |
| T8 注册与会话分步恢复 | ①两个实例同时为同用户提交默认配置；②恢复已保存预留记录的注册流程；③沿相同幂等键再次请求；④创建多个会话 | 一个默认绑定和对应Agent；已就绪注册可继续建会话；SQL和AGFS分别核对数据一致性 |
| T9 来源选择与性能达标 | ①准备1000项来源；②桌面、375px搜索/翻页/清除并核对长来源名称与归属；③20并发各请求目录及预览100次；④核对采样耗时 | 选择状态跨页保留，中文输入及键盘操作正常；处理时间p95达到设计目标 |

注册、上下文和来源回执核对关联请求ID；任务查询最长等待120秒或按计划指定时间核对。

## 10. 业界参考与取舍

检索日期：2026-11-28。参考用于机制选型，业务归属采用oGMemory自身规则。

| 参考 | 实际机制 | 本方案取舍 | 来源 |
| --- | --- | --- | --- |
| Letta | 持久Agent身份及可共享记忆，记忆可关联到Agent | 首次注册持久专用身份；后续会话沿用；读取对象明确配置 | [Stateful agents](https://docs.letta.com/concepts/stateful-agents)、[Shared memory](https://docs.letta.com/concepts/shared-memory) |
| LangGraph | 会话历史按thread保存，长期记忆按用户或应用namespace跨会话使用 | 区分会话ID、专用Agent身份及用户记忆空间，保留跨会话用户记忆 | [Memory overview](https://docs.langchain.com/oss/python/concepts/memory) |
| LibreChat | 名称、描述、来源详情辅助识别Agent，并可开启会话 | 采用可理解的专用身份展示和会话入口，配置重点为用户归属及读写范围 | [Agents](https://www.librechat.ai/docs/features/agents) |
| W3C 交互说明 | 文字识别问题对象，动态状态可由辅助技术感知 | 输入区按需显示阻塞原因与恢复动作，表单和选择沿用可访问交互 | [Combobox](https://www.w3.org/WAI/ARIA/apg/patterns/combobox/)、[Error Identification](https://w3c.github.io/wcag/understanding/error-identification.html) |

实现顺序：专用注册与默认配置持久化 → 操作者/执行用户解析 → 统一读取与写入边界 → 会话配置及发送说明 → 计划、资料和记忆入口贯通。
