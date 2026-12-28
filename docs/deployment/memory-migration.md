# 记忆导入导出操作说明

[部署与运维总览](README_zh.md) · [English](memory-migration_en.md) | 中文

通过统一迁移包在不同机器间迁移已持久化记忆，支持 AGFS 与 SQL 之间的四种存储转换（AGFS→AGFS、AGFS→SQL、SQL→AGFS、SQL→SQL）。目标按自身配置恢复数据，并重新生成向量及已启用的词法、关系索引。系统架构与数据边界见 [架构设计](../architecture/README_zh.md)，日常备份与升级见 [生产部署与运维指南](deployment_operations_guide.md)。

---

## 从正常服务导出

同一实例的 HTTP、MCP 和独立索引进程须使用相同的持久化 `storage.migration_workspace`。配置 ROOT 密钥；导出本地附件时配置 `storage.migration_asset_root`。在管理员环境中设置 `OGMEM_ROOT_API_KEY`，再执行：

```bash
ogmem migration --base-url http://127.0.0.1:8090 export --output ./ogmemory-snapshot.tar.gz
```

管理员可通过 `storage.migration_export_directory` 指定固定的服务端导出目录，默认使用迁移工作区的 `jobs` 子目录。目录须允许服务进程写入；容器部署请将该目录挂载到宿主机。页面显示服务端路径，浏览器仍可下载。源端快照默认最多暂停内容写入 300 秒。大实例可在业务低峰增大 `storage.migration_snapshot_timeout_seconds`，快照固定后即恢复写入。

导出只在固定副本时暂停持久化业务内容，正常读取继续。副本固定后会先恢复写入，再压缩和发布迁移包。若导出进程异常退出，仍在运行或随后重启的服务参与者会识别已中断的任务并自动恢复写入。使用 `ogmem migration status <任务 ID>` 查询任务。CLI 仅下载已完成且校验和匹配的迁移包。

如果源端还有需要处理的业务事件，例如待提取的 Agent 记忆，先让后台任务处理完成，再重新导出。
使用 AGFS 时，固定副本期间也会暂停会话状态落盘，以免读取到尚未写完的提取状态。

---

## 导入到正常运行的目标服务

在线导入支持空目标和已有数据的目标。普通记忆支持 AGFS 与 SQL 正文双向转换。持久向量后端可在 openGauss、Chroma、Milvus 之间切换，目标使用自己的模型重建索引。SQL 正文支持 PostgreSQL 与 openGauss 双向迁移，两端部署的 SQL 资源均须满足各自后端的约束。允许更换模型，目标使用自己的配置重建受影响的索引。缺少来源环境描述的迁移包需要重新导出。

共享空间只整批迁入空业务目标。目标须启用共享空间，两端正文后端、SQL 类型和目录结构须兼容，目标还须具备有效成员身份及来源授权。预检报告数量与跳过原因；资格变化须重新预检。跳过后普通记忆仍可迁入，但若其证据依赖被跳过的共享内容，则拒绝导入。迁入的活动规则会暂停。原有空目标离线流程见下一节。

在线预检和导入会拒绝启用独立 SQLite 词法投影的目标。AGFS 无向量检索的全文缓存可在导入后重建。

目标使用 Chroma 向量后端时，在线预检和导入要求目标服务安装 `chromadb>=1.5.2`，以便预检读取集合维度并在导入维护期间释放客户端缓存。从项目目录安装时可使用 `pip install ".[chroma-migration]"`。

在管理员环境设置 `OGMEM_ROOT_API_KEY`，使用目标服务的地址执行预检、导入或恢复。

```bash
ogmem migration --base-url http://target:8090 preflight memories.tar.gz
ogmem migration --base-url http://target:8090 import --preflight-id <预检任务ID> --yes
ogmem migration --base-url http://target:8090 status <导入任务ID>
ogmem migration --base-url http://target:8090 recover <中断的导入任务ID> --yes
```

预检报告新增、重复和冲突记录。导入会再次校验迁移包和目标状态，并在目标读写隔离期间完成备份、合并及索引校验。只有参与者刷新确认后，目标才恢复业务。等待超时或中断不会取消任务，可用原任务 ID 查询。恢复任务应使用原导入任务 ID；如果后端仍有结果未知的操作，目标会继续保持隔离。

使用 openGauss 向量后端时，迁移前应在目标环境验证 HNSW 余弦索引可写。已在不支持 AVX-512DQ/VL 的 x86 主机上复现 openGauss 7.0.0-RC3（`01b7e318`）和 7.0.0 Lite（`2397a86f`）写入该索引时触发非法指令。受影响的环境应先更换与目标 CPU 兼容的数据库构建或运行环境。

---

## 1. 迁移前准备

1. 在需要运行离线迁移服务的机器上，完成在途写入、归档及落盘，并停止所有业务 HTTP、MCP、管理网关和独立后台任务（包括 `IndexService` 与 `ogmem bot worker`）。离线导出需要停源端服务，离线导入需要停目标端服务。
2. 准备空目标业务存储和持久化向量库，配置目标模型。AGFS 目标的节点、归档路径每个组件最多 255 UTF-8 字节，预检及导入前会强制校验。已有向量表或 collection 的维度须与目标 Embedding 模型一致；`memory` 向量后端不能作为导入目标。
3. 配置目标端身份和访问权限。迁移保留账号、用户和 Agent 标识，不复制凭证或连接配置。
4. SQL 全实例迁移使用可绕过租户 RLS 的管理员账号：PostgreSQL `superuser` 或 openGauss `SYSADMIN`。目标库要求见[openGauss 版本矩阵](../OGMEMORY_ENV.md#opengauss-700-版本兼容性与空库验收)。

迁移包只包含生成快照时的数据。若需要完整切换业务，请在最终快照开始前停止源端业务写入，直到目标校验及客户端切换完成。

---

## 2. 启动离线迁移服务

在需要运行离线迁移服务的机器上，使用该机器的配置文件启动：

```bash
ogmem migration \
  --config /path/to/ogmem.yaml \
  --workspace /path/to/migration-work \
  --maintenance-confirmed
```

### 全部 CLI 参数

| 参数 | 默认值 | 必填 | 说明 |
| --- | --- | --- | --- |
| `--config` | — | **是** | 源端或目标端的 `ogmem.yaml` 配置文件路径 |
| `--workspace` | — | **是** | 独立私有工作目录（须位于业务数据目录之外，自动创建为 `0700` 并加进程文件锁 `process.lock`） |
| `--maintenance-confirmed` | `false` | **是** | 显式确认所有业务写入进程已停止（该参数不会自动停止其他进程） |
| `--asset-root` | 空 | 否 | 允许读取的源端本地附件根目录 / 目标端持久化附件恢复目录 |
| `--max-upload-mib` | `10240` | 否 | 上传迁移包大小上限（MiB，有效范围 `1`–`10240`） |
| `--host` | `127.0.0.1` | 否 | 监听地址（建议保持回环地址，远端经 SSH 隧道访问） |
| `--port` | `8091` | 否 | 监听端口（与 MCP、`server.management_app` 默认端口相同，务必先停业务或指定其他空闲端口） |

默认访问地址为 `http://127.0.0.1:8091`（页面路径 `/` 或 `/memory-viewer/migration`）。登录必须使用配置中的 `auth.root_api_key` 或环境变量 `OGMEM_MIGRATION_API_KEY`，**不允许匿名访问，账户 Admin Key 不能替代**，且非 GET 请求执行同源校验。

也可以使用官方 CLI。以下示例在同一台机器上用端口 8091 启动源端迁移服务，用 8092 启动空目标迁移服务。分别将对应服务的密钥设为 `OGMEM_ROOT_API_KEY`，或通过 `--api-key-env` 指定环境变量。

```bash
ogmem migration --offline --base-url http://127.0.0.1:8091 --maintenance-confirmed export --output memories.tar.gz
ogmem migration --offline --base-url http://127.0.0.1:8092 --maintenance-confirmed preflight memories.tar.gz
ogmem migration --offline --base-url http://127.0.0.1:8092 import --preflight-id <PREFLIGHT_ID> --yes
```

用预检 JSON 的 `id` 作为导入参数。离线任务 ID 由服务端分配，可用 `ogmem migration --offline --base-url ... status <任务ID>` 查询。离线模式仅支持空目标导入，`--request-id` 和 `recover` 适用于在线服务。

普通 Memory Viewer 的“导入导出”页面可直接使用 ROOT 密钥连接，即使目标正在维护也可从新会话接管任务。页面支持在线导出、上传预检、导入、任务查询和中断恢复。浏览器下载时，服务会在迁移任务目录临时保存并校验一份归档；每个并发下载需预留一份归档大小的磁盘空间。离线流程的启动说明可从该页打开。离线迁移模式刻意不加载 `MemoryService`，只开放迁移管理页面和 `/api/migration/*` 接口。

---

## 3. 导出、预检与导入步骤

1. **源端导出**：打开源端迁移页面点击“开始导出”，任务完成后下载 `.ogmem.tar.gz` 迁移包。
2. **目标端上传与预检**：打开目标端迁移页面选择迁移包，点击“上传并预检”，核对源端与目标端的模型、向量维度、内容存储与向量后端差异；按提示修正配置或数据问题。未通过预检的上传包无法发起导入。
3. **执行导入与索引重建**：点击“开始导入”。服务端重新校验迁移包、空目标与模型配置，恢复记忆正文并重建目标向量、词法及关系索引。迁移包中的来源描述不会覆盖目标配置；若更换了 Embedding 模型，检索排序可能发生变化。
4. **切流验证**：校验成功后停止迁移进程，以相同索引配置启动目标业务服务，确认读取、检索及附件访问均正常后再切换客户端。

页面关闭不会取消后台任务，刷新后可继续查看进度。任务失败时，可按任务 ID 在服务端日志中查看已脱敏的失败原因、执行阶段与调用栈。进程中断的任务会标记为 `failed`（`phase=interrupted`），不会自动续跑；若目标已有部分写入，由运维核实隔离范围并清理后重试。源端若恢复了写入，必须重新导出再迁移。

---

## 4. 本地附件迁移（`--asset-root`）

节点的 `source_path`、`blob_path`、`media_path`、`image_path`、`video_path`、`audio_path` 可声明本地附件。源端与目标端启动命令需分别追加：

```bash
--asset-root /path/to/persistent-assets
```

- 源端仅读取该目录内的普通文件，相对路径以此目录为基准解析。
- 附件按内容摘要去重；目标端恢复文件字节并更新节点声明的附件路径，正文中的历史路径文本保持原样。
- 目标附件目录必须持久化，且对正常业务服务可见（含容器卷挂载）。

---

## 5. 维护协调与目标备份恢复机制

> 以下协调门禁与目标备份恢复底座用于保障在线维护协调和导入失败后的状态回滚（协议细节见 [系统设计文档](../architecture/README_zh.md)）。

### 5.1 维护协调与写准入屏障

- **持久化维护状态**：在工作区 SQLite 中记录维护任务、在途业务操作以及各参与进程（`Participant`）的暂停、刷新与恢复状态。
- **源端导出写屏障**：导出快照阶段仅通过 `content_scope()` 暂停持久化迁移内容写入并排空在途写操作；普通读取（`scope()`）与运行态写入（`OperationKind.RUNTIME_WRITE`）不受阻断。
- **目标端全量隔离与参与者刷新**：目标导入或恢复期间阻止全部业务读写，调用 `wait_drained()` 确认在途操作排空且参与者确认暂停后再执行变更；仅当执行器确认写入或恢复完成、且所有参与者确认刷新后，才重新开放目标读写。

### 5.2 目标备份、校验与恢复边界

目标排空暂停后，执行器在 `execution_lock()` 内按显式范围采集 SQL 表、AGFS 目录、本地附件及向量索引的原状态备份（先写入同级暂存目录并持久化发布，再登记清单摘要）：

| 组件 / 平台 | 格式版本与约束说明 |
| --- | --- |
| **SQL 备份与 SQL 向量恢复** | 采用 **SQL COPY 格式 v3**，仅保存显式选定表自身的行；固定 COPY 日期格式、时区和浮点精度，校验数据库集群身份、连接端点、编码、表数据与序列状态。SQL 向量索引使用表级 COPY 保存实际物理列（含历史行空值）；旧版按逻辑记录生成的 SQL 向量备份会在预检阶段被拒绝。 |
| **Chroma 向量备份** | 采用 **Chroma 格式 v2**，采集时即验证原始文档、物理 URI 与元数据的可回放性；恢复预检会拒绝缺少该格式标记的旧备份。 |
| **AGFS 恢复（Linux `localfs`）** | 要求 Linux `localfs` 提供恢复根目录父级的真实路径、文件身份与权限读写能力；恢复时先写内容，再自子目录到根目录逐级还原并校验权限。**AGFS HTTP 恢复的单文件上限为 `8 MiB`**（Native AGFS 采用分块写入，适用备份总量限制）。本地附件与 Linux `localfs` 采集遇到 `setuid`、`setgid` 或 `sticky` 权限位时会直接拒绝。 |
| **Windows 平台限制** | **Windows 暂不支持备份集合的持久化发布与接管登记**。 |
| **中断与接管** | 恢复中断后，目标仍保持维护隔离状态；接管进程在同一 `execution_lock()` 内核对本次维护轮次的唯一标识与备份清单摘要，完成全组件预检后可从既有备份重新执行恢复（不同维护轮次的同 ID 备份不可互换接管）。 |

---

## 6. 使用限制与硬性配额

- **仅限空目标**：不合并或覆盖已有数据；运行中会话、队列、锁、旧请求回执及工作区同步状态不随迁移包恢复。
- **拒绝不兼容实体**：场景状态、异构图、技能候选及外部 trace/tool 证据依赖会被拒绝。SQL 目标要求关系端点与节点或归档 URI 完全一致（包含尾部斜杠）；启用 SQL 图索引时，端点还必须是节点记录（记忆的 provenance 归档引用不受此限制）。
- **包格式校验**：仅接受本工具生成的 gzip / USTAR 迁移包。损坏包、不支持的扩展头、缺失依赖与非空目标均报错。
- **硬性大小上限**：
  - 默认上传与解压总数据上限：**`10 GiB`**（可用 `--max-upload-mib` 调低上传上限）
  - 单个附件或单个 JSONL 数据集成员上限：**`8 GiB - 1` 字节**
  - 单条 JSONL 记录上限：**`16 MiB`**
  - AGFS 节点与归档路径单段组件上限：**`255` UTF-8 字节**
  - 请为工作目录预留迁移包、解压数据、清单及附件所需的充足磁盘空间。

---

## 相关文档

- [架构设计](../architecture/README_zh.md)
- [部署与运维总览](README_zh.md)
- [生产部署与运维指南](deployment_operations_guide.md)
- [系统设计文档（离线迁移与协调协议）](../architecture/README_zh.md)
