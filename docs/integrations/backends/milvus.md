# Milvus 向量索引

[接入总览](../README_zh.md) · [English](milvus_en.md) | 中文

Milvus 与 Chroma、openGauss 一样，通过 `VectorIndex` Provider 工厂接入。统一配置 `vector_db.type` 决定使用的向量后端；正文、会话和 Outbox 仍由现有存储与索引流程管理。

## 1. 安装与配置

在 oGMemory 运行环境中安装可选依赖：

```bash
uv sync --extra milvus
# 或 python -m pip install -e '.[milvus]'
```

在 `config/ogmem.yaml`（参见 `config/ogmem.reference.yaml`）中配置 `vector_db` 段：

```yaml
vector_db:
  type: milvus
  dimension: 1024  # 必须匹配实际 embedding 输出维度
  milvus_uri: http://127.0.0.1:19530
  milvus_collection: contextengine
  milvus_db_name: default
  milvus_timeout: 30
```

凭据通过 `MILVUS_TOKEN` 注入，不提交到配置文件。目标数据库须预先存在；集合与缺失的索引会在启动时自动创建。当前使用 HNSW / COSINE 索引，`account_id` 是 Partition Key，集合启用 `partitionkey.isolation`。启动时校验这些属性及字段类型、维度和 VARCHAR 字节容量。部署隔离版时使用符合该 Schema 的新集合，并从记忆原文重建索引。

CLI 的 local、headless 和 Docker 向导均支持 `--vector-db milvus`：

```bash
ogmem onboard --mode docker --vector-db milvus \
  --milvus-uri http://host.docker.internal:19530 --milvus-collection contextengine
```

| YAML 字段 | 环境变量 | 默认值 |
| --- | --- | --- |
| `vector_db.type` | `VECTOR_DB_TYPE` | `chroma` |
| `vector_db.dimension` | `VECTOR_DB_DIMENSION` | `1024` |
| `vector_db.milvus_uri` | `MILVUS_URI` | `http://localhost:19530` |
| `vector_db.milvus_collection` | `MILVUS_COLLECTION` | `contextengine` |
| `vector_db.milvus_db_name` | `MILVUS_DB_NAME` | `default` |
| `vector_db.milvus_timeout` | `MILVUS_TIMEOUT` | `30` 秒 |
| `vector_db.milvus_token` | `MILVUS_TOKEN` | 空 |

YAML 中显式配置的字段优先于环境变量。向量后端切换不会自动迁移历史 Chroma 索引，已有记忆须按索引重建流程重新索引。

## 2. Docker 与运维预检

- Docker quickstart 支持 openGauss 与外部 Milvus：openGauss 创建配套数据库，Milvus 连接外部服务。Milvus 默认通过 `docker/Dockerfile.standalone` 构建含所选依赖的镜像，也可在部署环境文件中设置 `OGMEM_IMAGE` 使用预构建镜像。切换已有实例的后端或集合须使用新实例并重建索引。
- Docker quickstart 在替换已有容器前，会使用正式运行网络和 Milvus 配置预检 schema/索引及写入、回读、检索、删除权限（探测记录使用 UUID 隔离账户，删除并确认不可读取后才报告成功；预检失败会保留现有容器）。`/api/v1/health` 持续执行带超时读取检查，断连或权限失效返回 `503`，恢复后返回 `200`。
- 存在 Docker HTTP 代理时，预检与正式容器默认将 Milvus URI 主机加入 `no_grpc_proxy`（避免依赖 gRPC 不支持的 `no_proxy=*`）；可通过 `MILVUS_NO_GRPC_PROXY` 指定其他主机列表，显式设为空字符串可继续走代理。
- 每项 HTTP 服务就绪等待默认上限 360 秒（单次连接 ≤ 3 秒、单次请求 ≤ 10 秒），可通过 `OGMEM_DEPLOY_WAIT_SECONDS` 调整（`1–86400` 秒）。
- 基础依赖与 Milvus SDK 安装均保持标准 HTTPS 证书校验；使用私有包源时应配置受信任 CA，不得跳过证书验证。
- 容器内的 `127.0.0.1` 指向容器自身，跨容器访问外部 Milvus 须使用可解析服务名或可达地址。

## 3. 行为与兼容性

- 支持幂等 upsert、向量检索、子节点检索、embedding 复用、记录读取与账户/owner 范围删除。
- 租户、owner、URI、层级、目录和资源类型在 Milvus 侧过滤后再执行 top-k。
- 向量检索携带单个 `account_id` 等值条件；普通用户同时使用授权 `owner_space`。Partition Key 定位分区，HNSW Partition Key Isolation 按键选择索引，标量条件限定租户和 owner 范围。机制与限制见 [Milvus 2.6 Partition Key 文档](https://milvus.io/docs/v2.6.x/use-partition-key.md)。
- 读取采用 Strong consistency，直接使用带超时的 query 和主键游标分页，避开 SDK `QueryIterator` 的无超时初始化 RPC 且不受 offset 上限约束；启动支持索引缺失恢复与并发创建。
- 自动为 `account_id`、`owner_space`、`level`、`parent_uri`、`uri` 补建标量 AUTOINDEX，保留已有标量索引。
- embedding 转换为实际存储的 `FLOAT32` 后校验有限且非零（拒绝平方范数溢出或非正规数）；写入前检查 UTF-8 字节上限，正文按 UTF-8 边界拆入 5 个 VARCHAR 字段以覆盖 256 KiB Skill 容量，读取和校验时完整拼回，超出总容量明确报错不静默截断。范围删除不将全部 ID 拉回应用内存。
- `get_record` 通过 `filters` 恢复持久化范围字段；`metadata` 保留原始 JSON 而不重复补入范围列。AGFS/SQL 存储仍由 `storage` 段独立决定，Milvus 仅负责向量索引。
- **版本要求**：当前实现要求 Milvus 2.6 系列及 `pymilvus >=2.6.17,<2.7`（实测组合：Milvus 2.6.13 + pymilvus 2.6.17，ARM64 Standalone）。升级时先停止访问同一集合的旧版服务和 worker，再统一启动新版；启动需 schema/index 权限，写入需服务端分配时间戳权限。
- **逻辑 ID 与物理版本主键**：适配器将原记录 ID 保存在可空的 `logical_id` 列，每次写入使用带版本的物理主键；查询按最新可见版本返回，删除标记拦截迟到的旧写入。回退旧版时应从记忆原文重建独立的旧格式索引。

### 租户范围与删除

索引调用透传经过认证的租户身份；按 ID 读取、删除和版本解析同样使用该身份：

```python
filters = {"account_id": "acme", "owner_space": "user:alice"}
hits = index.search_by_vector(query_vector, filters, top_k=10)
record = index.get_record(record_id, account_id="acme")
index.delete([record_id], account_id="acme")
```

`get_record`、`count`、`iter_records` 可继承当前租户 scope，普通用户同时继承可见 owner 范围。独立运维程序使用 `count(management=True)` 或 `iter_records(management=True)` 盘点集合；已有租户 scope 持续限定实际范围。

版本主键包含租户身份，版本解析和清理按租户路由。记录墓碑及范围墓碑保留 `account_id`，按 owner 清理时保留 owner。普通删除通过墓碑抑制迟到写入；租户注销持有账户独占 fence，等待在途任务结束后调用 `purge_account_data(account_id)` 清理实体和墓碑，再保存回执。

## 4. 自动化测试

- 单元测试：`pytest tests/unit/providers/test_milvus_adapter.py -q`
- 真实服务测试：设置 `OGMEM_TEST_MILVUS_URI` 后运行 `pytest tests/integration/test_milvus_vector_index.py -q`（测试仅清理自行创建的 UUID 集合，覆盖隔离、分页读取、范围删除、索引恢复与并发启动）。
