# openGauss 与 PostgreSQL 接入指南

[外部集成总览](../README_zh.md) · [数据库与外部后端](README_zh.md) · [English](opengauss-postgres_en.md) | 中文

openGauss（推荐）与 PostgreSQL 均可作为 oGMemory 的权威 SQL 存储、多租户控制面与向量索引后端；openGauss 7.0.0-RC3 / 7.0.0 LTS 还原生支持持久化 BM25 词法倒排索引，实现单库一体化混合检索。

---

## 1. 版本与能力兼容矩阵

| 数据库版本 | SQL 主存与控制面（`storage.backend: sql`） | 向量索引（`vector_db.type: opengauss`） | 原生 BM25 倒排（`opengauss_native`） | 说明 |
| --- | :---: | :---: | :---: | --- |
| **openGauss 7.0.0-RC3 / 7.0.0 LTS** | 支持 | 支持（`datavec` HNSW） | 支持 | 推荐生产配置，同时支持 SQL、向量与混合检索 |
| **openGauss 7.0.0-RC2** | 支持 | 支持（`datavec` HNSW） | 不支持 | 保持 `retrieval.hybrid_enabled: false` 且 `inverted_index.provider: none`（或改用 `sqlite_fts`）；团队共享空间与 `sql`/`agfs` 正文均正常工作 |
| **PostgreSQL 16+（`pgvector`）** | 支持（`dialect: postgresql`） | 支持（需安装 `vector` 扩展） | 不支持 | 词法混合检索可选 `sqlite_fts`；M3 专用向量索引可使用 `m3.vector_index.backend: pgvector` |

---

## 2. 安装 Python 驱动

```bash
pip install -e ".[opengauss]"
```

该 extra 会安装 PostgreSQL / openGauss 兼容驱动（`psycopg2-binary`）。目标数据库账号须对业务 schema 具备建表、建索引及 `LISTEN/NOTIFY` 权限。

---

## 3. 配置示例

### 3.1 一体化 openGauss（SQL 主存 + 向量 + 原生 BM25 混合检索）

```yaml
storage:
  backend: sql
  dialect: opengauss
  connection_string: "host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=${OGMEM_DB_PASSWORD}"
  pool_size: 10

vector_db:
  type: opengauss
  connection_string: "host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=${OGMEM_DB_PASSWORD}"
  dimension: 1024
  table_name: vector_index
  pool_size: 5

retrieval:
  mode: default
  hybrid_enabled: true
  vector_top_k: 100
  lexical_top_k: 50
  rrf_k: 60
  semantic_weight: 1.0
  lexical_weight: 1.0
  inverted_index:
    provider: opengauss_native
    options:
      connection_string: "host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=${OGMEM_DB_PASSWORD}"
      table_name: lexical_index_opengauss_native
```

### 3.2 PostgreSQL 16 + `pgvector`

在目标库启用扩展：

```sql
CREATE EXTENSION IF NOT EXISTS vector;
```

配置 `ogmem.yaml`：

```yaml
storage:
  backend: sql
  dialect: postgresql
  connection_string: "host=127.0.0.1 port=5432 dbname=ogmemory user=postgres password=${OGMEM_DB_PASSWORD}"
  pool_size: 10

vector_db:
  type: opengauss
  connection_string: "host=127.0.0.1 port=5432 dbname=ogmemory user=postgres password=${OGMEM_DB_PASSWORD}"
  dimension: 1024
  table_name: vector_index
  pool_size: 5

retrieval:
  mode: default
  hybrid_enabled: false
  inverted_index:
    provider: none
```

### 3.3 搭配 AGFS 正文使用 openGauss 向量 / 原生 BM25

当 `storage.backend: agfs` 时，仍可将 `vector_db.type: opengauss` 与 `retrieval.inverted_index.provider: opengauss_native` 指向 openGauss；若同时启用 memoryBot 或团队共享空间，通过 `storage.connection_string` 提供 SQL 控制面连接。

---

## 4. 关键运维约束

- **向量维度严格匹配**：`vector_db.dimension` 必须与 Embedding 模型实际输出维度一致；更换不同维度模型时须使用新表名或重建向量表。
- **异步索引与即时唤醒**：SQL 模式下 `IndexService` 通过 `SQLNotifyListener` 监听数据库 `LISTEN/NOTIFY` 实时消费 `outbox_events`，并配合定期巡检兜底。
- **连接池规划**：多 Worker 或高并发场景下，根据 `service.workers`、线程数与后台任务合理设置 `storage.pool_size`、`vector_db.pool_size` 及 `OGMEM_GRAPH_POOL_SIZE`（详见[配置参考](../../OGMEMORY_ENV.md)）。
- **验证连接健康**：启动服务后调用 `GET /api/v1/health` 确认存储与向量后端状态均返回 `ok`。容器化部署参考 [openGauss 容器部署说明](../../../deploy/ogmem_opengauss_deploy.md) 与 [部署与运维总览](../../deployment/README_zh.md)。
