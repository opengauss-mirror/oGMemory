# 数据库租户隔离

在线请求通过 API Key 确定账户与用户。SQL 事务绑定账户、授权 owner、角色、用户代次；数据库行级安全策略（RLS）执行租户与用户范围约束。

## 部署

准备三个数据库登录角色：

| 角色 | 用途 |
| --- | --- |
| `ogmem_owner` | 建表、策略和触发器初始化，向运行角色授予表与序列权限 |
| `ogmem_app` | HTTP、MCP、Viewer 与资源业务连接 |
| `ogmem_worker` | 队列认领、后台维护与持久化注销任务 |

使用独立密码。运行角色采用普通用户权限。启动检查超级用户、BYPASSRLS、openGauss SYSADMIN 及表所有权。

以下示例为独立角色建库，兼容模式见[openGauss 版本矩阵](../OGMEMORY_ENV.md#opengauss-700-版本兼容性与空库验收)。

```sql
CREATE USER ogmem_owner PASSWORD '<owner-password>';
CREATE USER ogmem_app PASSWORD '<app-password>';
CREATE USER ogmem_worker PASSWORD '<worker-password>';
CREATE DATABASE ogmemory OWNER ogmem_owner ENCODING 'UTF8' DBCOMPATIBILITY 'PG';
```

连接新建的 `ogmemory` 数据库，由建库管理员执行：

```sql
CREATE SCHEMA ogmemory AUTHORIZATION ogmem_owner;
GRANT USAGE ON SCHEMA ogmemory TO ogmem_app, ogmem_worker;
```

三个连接串统一设置 `options='-c search_path=ogmemory'`，由普通 owner 在自有 schema 内初始化表、策略与触发器。

PostgreSQL 建库使用 `CREATE DATABASE ogmemory OWNER ogmem_owner`。

```yaml
deployment:
  mode: production
tenancy:
  enforce_db_isolation: true
auth:
  role_control_enabled: true
  root_api_key: '<root-key>'
storage:
  backend: sql
  dialect: opengauss
  connection_string: "host=db port=5432 dbname=ogmemory user=ogmem_app password=<app-password> options='-c search_path=ogmemory'"
  schema_connection_string: "host=db port=5432 dbname=ogmemory user=ogmem_owner password=<owner-password> options='-c search_path=ogmemory'"
  worker_connection_string: "host=db port=5432 dbname=ogmemory user=ogmem_worker password=<worker-password> options='-c search_path=ogmemory'"
index:
  per_tenant_cap: 4
```

连接串也可通过 `STORAGE_DB_CONNECTION_STRING`、`STORAGE_SCHEMA_CONNECTION_STRING`、`STORAGE_WORKER_CONNECTION_STRING` 注入。`OGMEM_DEPLOYMENT_MODE=production` 默认启用数据库角色校验；生产模式同时要求角色鉴权。

MemoryBot API 与独立 Worker 复用这三个角色配置：初始化通过 owner 连接执行，业务事务使用普通运行角色。

ROOT 创建账户、账户 ADMIN 创建用户及 Agent；日常客户端使用对应用户的 API Key。

## 隔离范围

- 正文、轨迹、工具原文、图节点、场景、SQL 向量及词法投影执行账户与 owner 双层 RLS。
- 关联边、归档、团队空间元数据和工作区注册执行账户级 RLS。
- 普通用户可读自身、授权 Agent、团队空间及租户共享代码资源。代码 owner 固定为 `resource:{account_id}`。
- 个人知识库按用户 ID 与注册代次授权；共享库按成员权限或账户管理员角色授权。文档绑定通过知识库外键与数据库策略继承权限。
- openGauss 采用读策略与写守卫；需要关联授权查询的资源写入使用数据库触发器。
- owner 列表通过 PostgreSQL 数组字面量绑定，支持现有中文、邮件地址等标识。每次提交或回滚后事务设置自动清除。

## Milvus

沿用 [Milvus 配置](../integrations/backends/milvus.md)，新集合以 `account_id` 为 Partition Key，启用 Partition Key Isolation。向量搜索携带单个账户和授权 owner；删除墓碑保留账户，版本扫描限定该账户。

SQL 词法与向量索引使用相同授权作用域。租户共享代码资源与个人记忆、知识库资源分别使用各自 owner。

## 后台任务与缓存

`index.per_tenant_cap` 限制单批每租户认领数量。PostgreSQL 批量认领按租户轮次排序；openGauss 轮询每账户同样使用该上限。

`OGMEM_TENANT_SCOPE` 为工作进程选择账户：

```text
all
allow:team-a,team-b
deny:team-c
```

会话管理器按账户保存独立缓冲区；相同会话 ID 可在不同账户使用。LLM 与 Embedding 本地缓存键包含账户及模型，支持按账户清理。

## 冻结与注销

以下接口使用 ROOT 密钥：

```http
POST /api/v1/admin/accounts/{account_id}/suspend
DELETE /api/v1/admin/accounts/{account_id}
GET /api/v1/admin/accounts/{account_id}/purge
```

冻结持久化账户状态与授权版本，随后鉴权及 SQL 事务读取最新状态。

注销要求 SQL 计费存储。`billing.storage_backend: agfs` 部署须先迁移计费数据，再启用注销。

DELETE 返回 `202` 与持久化任务。后台依次处理队列、外部知识库、索引、SQL 数据、缓存和审计回执；每阶段保存进度，服务重启后继续。账户数据处理持账户级独占锁，与普通数据库事务及索引、资源操作的共享锁协调。完成后账户状态为 `deleted`，保留注销任务与审计回执。

外部阶段同时清理 MemoryBot 文件的全部已发布版本及 `parsed.json`，成功后再删除 SQL 引用。使用部署中的 `bot.files` 配置定位 AGFS。启用 MemoryBot、配置专用文件挂载，或存在文件、待上传、垃圾回收、发布记录时执行文件清理。删除中断或遇到备份保护标记时保留阶段与引用，恢复后重试。

## 旧库升级

初始化在同一事务中更新读取策略与 openGauss 写守卫。已有图节点从 `metadata.owner_space` 或 `properties.owner_space` 恢复归属；其余旧节点保留为空归属，由租户管理员核对后补齐。

## 正常路径验收

使用独立数据库及三个角色，运行：

```bash
python -m pytest tests/unit/fs/test_tenant_scope.py tests/unit/server/test_tenant_runtime.py -q

TEST_TENANT_APP_DSN='...' TEST_TENANT_OWNER_DSN='...' \
TEST_TENANT_WORKER_DSN='...' TEST_TENANT_SQL_DIALECT=opengauss \
python -m pytest tests/integration/test_tenant_outbox_runtime.py -q

TEST_RESOURCE_RUNTIME_DSN='...' TEST_RESOURCE_SCHEMA_DSN='...' \
TEST_RESOURCE_SQL_DIALECT=opengauss \
python -m pytest tests/integration/test_resource_tenant_scope.py -q
```

通过 API 创建两个账户及各自用户，分别写入和读取记忆；在一个账户创建个人库与共享库，按 owner、共享成员完成文档生命周期；查询队列批次和注销任务回执。
