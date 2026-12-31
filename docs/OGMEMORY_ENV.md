# oGMemory 配置参考

[English](OGMEMORY_ENV_en.md) | 中文

> oGMemory 统一采用 **YAML 配置文件**与 `OGMEM_` 前缀环境变量（不读取 `OPENAI_` 前缀变量）。完整注释模板见 [`config/ogmem.reference.yaml`](../config/ogmem.reference.yaml)。

---

## 配置加载与优先级

### 配置文件查找顺序

源码或容器运行时，程序按以下顺序自动定位配置文件：

1. 环境变量 `OGMEM_CONFIG` 指定的 YAML 路径
2. 项目根目录下的 `config/ogmem.yaml`
3. 容器内默认路径 `/etc/ogmem/config.yaml`

若项目根目录下存在 `config/.env`，启动时会自动加载其中尚未设置的环境变量。本地开发推荐执行 `ogmem onboard --mode local` 或 `ogmem config init` 生成 `config/ogmem.yaml`。

### 生效优先级

```text
YAML 文件值  >  环境变量  >  代码默认值
```

- YAML 中省略或为 `null` 的字段自动回退到对应环境变量，再回退到代码默认值。
- 配置为进程级单例，修改 YAML 或环境变量后需重启服务进程生效（支持管理接口热更新的场景选项除外）。
- 启动器可通过 JSON 格式的 `OGMEM_MODEL_CONFIG_OVERRIDES` 覆盖 `llm` / `embedding` 的基础模型字段（不包含凭据展开日志）。

### Python 可选依赖（`pyproject.toml` Extras）

基础安装 `pip install -e .` 已内置 `psycopg2-binary`、`pyagfs`、`openai`、`flask`、`gunicorn`、`mcp` 等核心依赖。按部署需求选择安装以下可选扩展：

| Extra | 适用场景 | 核心依赖 |
| --- | --- | --- |
| `opengauss` | openGauss / PostgreSQL SQL 存储与向量索引（兼容别名，`psycopg2-binary` 已内置） | — |
| `chroma` | 本地持久化向量索引（ChromaDB） | `chromadb` |
| `milvus` | 外接 Milvus 2.6 向量数据库 | `pymilvus` |
| `bot` | 启用 memoryBot 定时计划的 IANA 时区数据 | `tzdata` |
| `deterministic` | 确定性抽取引擎（spaCy NER / 规则） | `spacy` |
| `deepagents` | LangChain Deep Agents 进程内中间件 | `deepagents` |
| `sentence-transformers` | 本地 Sentence-Transformers 向量模型（`embedding.st_model`） | `sentence-transformers` |
| `cv` | 本地高精度人脸/目标检测后端 | `insightface`, `onnxruntime` |
| `asr` | 语音转写、说话人分离与声纹提取（含 PyTorch） | `faster-whisper`, `pyannote.audio`, `speechbrain`, `torch`, `torchaudio` |
| `m3-budget` | M3 有界上下文模式的本地 tokenizer 精确计数 | `tokenizers` |
| `e2e` | 端到端评测绘图与统计 | `matplotlib`, `numpy` |
| `dev` | 单元测试、Lint、类型检查与本地 `cv_service` | `pytest`, `ruff`, `mypy`, `opencv-python-headless`, `fastapi`, `uvicorn` |
| `all` | 聚合安装 `opengauss,chroma,milvus,sentence-transformers,cv,asr` | 上述全部 |

---

## 核心配置结构一览

```yaml
llm:
  provider: openai                      # mock / openai / openai-cached
  api_key: "your-api-key"
  base_url: "https://api.openai.com/v1"
  model: "gpt-4o-mini"
  temperature: 0.7
  max_tokens: 4096

embedding:
  model: "text-embedding-v4"
  base_url: "https://api.openai.com/v1"
  api_key: null                         # 省略时回退 llm.api_key
  multimodal: false

storage:
  backend: sql                          # sql / agfs
  dialect: opengauss                    # opengauss / postgresql
  connection_string: "host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=CHANGE_ME"
  pool_size: 5
  trace_max_turn_events: 128

vector_db:
  type: opengauss                       # opengauss / chroma / milvus / memory
  connection_string: "host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=CHANGE_ME"
  dimension: 1024
  table_name: vector_index
  pool_size: 5

service:
  http_port: 8090
  workers: 2

mcp:
  enabled: true
  host: "127.0.0.1"
  port: 8091
  path: "/mcp"
  default_toolset: "read-only"

identity:
  account_id: "acct-demo"
  user_id: "u-alice"
  agent_id: "main"

memory:
  extraction:
    mode: fast                          # fast / eager / lazy
  after_turn_threshold: 400
  rolling_compress_enabled: true

cache:
  enabled: true
  max_size: 1000
```

---

## 分模块配置详解

### LLM 配置（`llm`）

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `llm.provider` | `CONTEXTENGINE_PROVIDER` | `mock`（代码）/ `openai`（模板与镜像） | Provider 类型：`mock` / `openai` / `openai-cached` |
| `llm.api_key` | `OGMEM_API_KEY` | 无 | LLM API 密钥（`openai` 模式必填，除非使用 `api_key_command`） |
| `llm.api_key_command` | `OGMEM_API_KEY_CMD` / `OGMEM_API_KEY_COMMAND` | 无 | 惰性执行凭据命令并读取 stdout 作为密钥。须使用绝对路径且命中源码内置 `ALLOWED_SECRET_HELPERS` 白名单（默认空，需显式审计加入） |
| `llm.base_url` | `OGMEM_BASE_URL` | 无 | OpenAI 兼容端点地址；未以 `/v1`~`/v4` 结尾时自动追加 `/v1` |
| `llm.model` | `OGMEM_LLM_MODEL` | `gpt-4o-mini` | 生成与抽取模型名称 |
| `llm.temperature` | `LLM_TEMPERATURE` | `0.7` | 采样温度 |
| `llm.max_tokens` | `LLM_MAX_TOKENS` | `4096` | 最大输出 token 数。`fast` 模式在单次调用中同时生成记忆卡和会话摘要；长批次出现截断时建议调至模型支持的 `8192` |
| `llm.request_timeout_seconds` | `LLM_REQUEST_TIMEOUT_SECONDS` | `120.0` | 单次 LLM 请求超时（秒）；同时作为 `m3.*_llm` 默认继承值 |
| `llm.json_mode` | `LLM_JSON_MODE` | `false` | 是否启用 JSON Object 输出模式 |
| `llm.is_reasoning_model` | `LLM_IS_REASONING_MODEL` | `null`（自动探测） | 显式声明是否为推理模型 |
| `llm.reasoning_effort` | `LLM_REASONING_EFFORT` | 无 | 推理强度控制（例如 OpenAI GPT-5.1 设为 `"none"` 关闭思考） |
| `llm.extra_body` | `LLM_EXTRA_BODY`（JSON 对象） | `{}` | 透传厂商扩展参数，用于关闭思考模式，如火山方舟/DeepSeek 设 `thinking: {type: disabled}`，阿里云百炼 Qwen 设 `enable_thinking: false` |

### 决策模型配置（`decision`）

抽取选型需有效 `decision` 并显式启用 `memory.extraction.decision_tool_selection_enabled`（环境变量 `OGMEM_EXTRACTION_DECISION_TOOL_SELECTION_ENABLED`，默认 `false`），独立于检索重排。发送的数据见 [决策模型参考](integrations/backends/decision-models_zh.md#抽取模式)。

`decision` 独立于生成式 `llm`，采用显式 opt-in 机制（仅设置环境变量不会启用）。适用于 Jev 协议兼容服务（TypeSafe / Vercel AI Gateway / 自托管 Laya）。详细协议、重排、片段筛选与抽取选型说明见 [Jev 兼容决策模型参考](integrations/backends/decision-models_zh.md)。

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `decision.provider` | — | 无（必填） | 固定为 `jev` |
| `decision.base_url` | — | 无（必填） | HTTP(S) 服务地址（不跟随重定向） |
| `decision.model` | — | 无（必填） | 决策模型名（如 `typesafe-ai/jev` 或自托管 `multilingual`） |
| `decision.api_key` | `OGMEM_DECISION_API_KEY` | `""` | 独立 Bearer 凭据，绝不继承 `llm.api_key`；显式 `""` 表示免认证 |
| `decision.timeout_seconds` | — | `30` | 单次决策请求 I/O 超时（秒） |

### Embedding 配置（`embedding`）

`retrieval.mode: default` 时启用；`retrieval.mode: vector_free` 可整体省略。

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `embedding.provider` | `EMBEDDING_PROVIDER` | 回退 `llm.provider` | 可独立指定：`openai` / `volcengine` / `st` / `mock` |
| `embedding.model` | `OGMEM_EMBEDDING_MODEL` | `text-embedding-ada-002` | Embedding 模型名（须与 `vector_db.dimension` 匹配） |
| `embedding.base_url` | `OGMEM_EMBEDDING_BASE_URL` | 回退 `llm.base_url` | Embedding API 地址 |
| `embedding.api_key` | `OGMEM_EMBEDDING_API_KEY` | 回退 `llm.api_key` | Embedding API 密钥 |
| `embedding.api_key_command` | `OGMEM_EMBEDDING_API_KEY_CMD` / `OGMEM_EMBEDDING_API_KEY_COMMAND` | 回退 `llm.api_key` | 惰性命令凭据（须命中内置白名单） |
| `embedding.multimodal` | `OGMEM_EMBEDDING_MULTIMODAL` | `false` | 火山引擎等多模态 `/embeddings/multimodal` 端点开关 |
| `embedding.st_model` | `ST_MODEL` | `BAAI/bge-m3` | 本地 Sentence-Transformers 模型（需安装 `.[sentence-transformers]`） |
| `embedding.max_input_chars` | `OGMEM_EMBEDDING_MAX_INPUT_CHARS` | `30000` | 单条文本送入向量化前的最大字符上限 |
| `embedding.batch_size` | `OGMEM_EMBEDDING_BATCH_SIZE` | `2048` | 单次批量向量化条目上限（`1..2048`） |

### 向量数据库（`vector_db`）

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `vector_db.type` | `VECTOR_DB_TYPE` | `chroma`（代码）/ `opengauss`（向导与生产推荐） | 可选 `opengauss`（同时支持 PostgreSQL+pgvector）、`chroma`、[`milvus`](integrations/backends/milvus.md)、`memory` |
| `vector_db.dialect` | `VECTOR_DB_DIALECT` | 自动继承或 `opengauss` | SQL 向量库方言：`opengauss` / `postgresql` |
| `vector_db.connection_string` | `VECTOR_DB_CONNECTION_STRING`（旧别名 `OPENGAUSS_CONNECTION_STRING`） | 无 | `opengauss` / pgvector 连接串（libpq DSN） |
| `vector_db.dimension` | `VECTOR_DB_DIMENSION`（旧别名 `OPENGAUSS_DIMENSION`） | `1024` | 向量维度，必须与 Embedding 模型实际输出维度一致 |
| `vector_db.table_name` | `VECTOR_DB_TABLE_NAME`（旧别名 `OPENGAUSS_TABLE_NAME`） | `vector_index` | SQL 向量表名 |
| `vector_db.pool_size` | `VECTOR_DB_POOL_SIZE`（旧别名 `OPENGAUSS_POOL_SIZE`） | `5` | 向量数据库连接池大小 |
| `vector_db.chroma_persist_dir` | `CHROMA_PERSIST_DIR` | `.chroma_data`（模板 `.ogmem_data/chroma`） | Chroma 持久化目录（需安装 `.[chroma]`） |
| `vector_db.chroma_collection` | `CHROMA_COLLECTION` | `contextengine` | Chroma 集合名 |
| `vector_db.milvus_uri` | `MILVUS_URI` | `http://localhost:19530` | 外接 Milvus 2.6 地址（需安装 `.[milvus]`，详见 [Milvus 集成指南](integrations/backends/milvus.md)） |
| `vector_db.milvus_token` | `MILVUS_TOKEN` | `""` | Milvus 鉴权 Token，建议仅通过环境变量注入 |
| `vector_db.milvus_collection` | `MILVUS_COLLECTION` | `contextengine` | Milvus Collection 名称 |
| `vector_db.milvus_db_name` | `MILVUS_DB_NAME` | `default` | Milvus 数据库名称 |
| `vector_db.milvus_timeout` | `MILVUS_TIMEOUT` | `30.0` | Milvus RPC 超时（秒） |

### 主存储后端（`storage`）与 openGauss 版本兼容

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `storage.backend` | `STORAGE_BACKEND` | `sql`（参考配置与向导）/ `agfs`（无配置文件回退） | 权威记忆正文存储：`sql` 或 `agfs` |
| `storage.dialect` | `SQL_DIALECT` | [按连接和后端选择](#sql-方言选择) | 可显式指定 `opengauss`、`postgresql`、`mysql` 或 `auto` |
| `storage.connection_string` | `STORAGE_DB_CONNECTION_STRING`（旧别名 `SQL_CONNECTION_STRING`） | 无 | SQL 主存储 libpq DSN（省略时可复用兼容的 `vector_db.connection_string`）；memoryBot 状态库同样复用此连接 |
| `storage.pool_size` | `STORAGE_DB_POOL_SIZE`（旧别名 `SQL_POOL_SIZE`） | `5` | SQL 存储连接池大小 |
| `storage.trace_max_turn_events` | `OGMEM_TRACE_MAX_TURN_EVENTS` | `128` | 每个已完成轮次保留的 Trace 事件上限（`2..1024`，保留首条与最新事件） |

#### SQL 方言选择

省略方言时，先解析实际连接串（包括从向量配置回退的连接串），再按以下顺序选择：

1. MySQL 系列 URI 使用 `mysql`。
2. 与 `vector_db.type: opengauss` 共用连接时使用 `auto`，启动时识别数据库引擎。
3. `storage.backend: sql` 下，`postgres://` 和 `postgresql://` 使用 `postgresql`，其余连接默认使用 `opengauss`。使用 `host=... dbname=...` 连接 PostgreSQL 时，请显式配置 `storage.dialect: postgresql`。
4. `storage.backend: agfs` 下，独立 SQL 元数据连接（如 memoryBot 状态库）默认使用 `postgresql`。

#### openGauss 7.0.0 版本兼容性与空库验收

本地向导连接已有库，支持 A 和 PG 模式，不会建库或切换兼容模式。SWE-bench 显式创建并验证 PG 模式的临时库。使用容器镜像等自动部署方式时，请连接目标库执行 `SHOW sql_compatibility;` 确认实际模式。

手动新建 openGauss 库时，建议使用 UTF8 编码和 PG 模式，并配置 `storage.dialect: opengauss`。

```sql
CREATE DATABASE ogmemory TEMPLATE template0 ENCODING 'UTF8' DBCOMPATIBILITY 'PG';
```

| openGauss 版本 | 团队记忆首次部署 | 原生 BM25 倒排索引（`opengauss_native`） |
| --- | --- | --- |
| **7.0.0-RC2** | 支持 `backend: sql`，或 SQL 元数据 + AGFS 正文（见下方配置） | 重建提交存在实例崩溃风险，初始化时主动返回最低版本错误（需关闭原生 BM25） |
| **7.0.0-RC3 / 7.0.0 LTS** | 支持上述两种存储模式 | 完整支持写入、更新、作用域重建与重建后检索 |

**7.0.0-RC2 部署团队记忆示例**（关闭原生 BM25，保留已有 LLM / Embedding / 向量库配置；若正文也存 SQL 则改为 `backend: sql`）：

```yaml
storage:
  backend: agfs
  dialect: opengauss
  connection_string: "host=127.0.0.1 port=5432 dbname=ogmemory user=gaussdb password=CHANGE_ME"
agfs:
  transport: http
  base_url: "http://127.0.0.1:1833"
  mount_prefix: "/local"
auth:
  role_control_enabled: true
  root_api_key: "CHANGE_ME"
shared_spaces:
  enabled: true
retrieval:
  mode: default
  hybrid_enabled: false
  inverted_index:
    provider: none
```

> `retrieval.mode: vector_free` 与团队空间互斥。在 RC3 / 7.0.0 LTS 上启用原生 BM25 时，按下方“向量 + 倒排混合检索”配置 `opengauss_native`。

**空库团队记忆与原生 BM25 验收命令**（需专用空库和可写 HTTP AGFS 实例；测试会自动建表并清理测试数据）：

```bash
# 1. 团队记忆空库验收（适用于 RC2 / RC3 / 7.0.0 LTS）
export OGMEM_SPACE_TEST_DSN='host=127.0.0.1 port=5432 dbname=ogmemory_test user=gaussdb password=CHANGE_ME'
export TEST_OPENGAUSS_CONNECTION_STRING="$OGMEM_SPACE_TEST_DSN"
export OGMEM_SPACE_TEST_CONFIG='/tmp/ogmemory-space-test.json'
printf '%s\n' '{"agfs_url":"http://127.0.0.1:1833","agfs_mount_prefix":"/local"}' > "$OGMEM_SPACE_TEST_CONFIG"
python -m pytest -q -s \
  tests/integration/test_shared_space_lifecycle.py \
  tests/integration/test_space_control_plane.py \
  tests/integration/test_space_job_review.py \
  tests/integration/test_space_queue_compat.py

# 2. 原生 BM25 验收（适用于 RC3 / 7.0.0 LTS；RC2 会预期返回最低版本错误并保持实例可用）
python -m pytest -q -s tests/integration/test_native_sql_lexical_index.py
```

### AGFS 与 CacheFS 配置（`agfs`）

当 `storage.backend: agfs` 时生效：

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `agfs.transport` | `AGFS_TRANSPORT` | `http` | 传输方式：`http`（通过 HTTP 连接独立 AGFS 服务）或 `native`（进程内加载 `libagfsbinding.so`） |
| `agfs.base_url` | `AGFS_BASE_URL` | `http://127.0.0.1:1833` | HTTP 模式下的 AGFS 服务地址 |
| `agfs.mount_prefix` | `AGFS_MOUNT_PREFIX` | `/local`（模板 `/local/plugin`） | AGFS 业务挂载前缀 |
| `agfs.native_library` | `AGFS_NATIVE_LIBRARY` | `/opt/agfs/libagfsbinding.so` | Native 模式动态库路径 |
| `agfs.native_config` | `AGFS_NATIVE_CONFIG` | `/opt/agfs/config.yaml` | Native 模式 AGFS 挂载配置文件路径 |
| `pathlock.backend` | `OGMEM_PATHLOCK_BACKEND` | `filesystem` | AGFS 业务路径锁后端：仅 `cache` 启用 `cache_runtime` 路径锁（需 AGFS 同步配置 `pathlock.backend: cache`）；其他值保留文件锁 |

> **AGFS 统一缓存（CacheFS）配置位置说明：**  
> AGFS 服务端的小文件与原始目录缓存（`cache` + `cachefs` 段，支持内置 `redis` Provider 或基于 C ABI v1 的第三方 `dynamic` 动态库 Provider）默认关闭，**配置在 AGFS 自身的配置文件 [`config/agfs/config.reference.yaml`](../config/agfs/config.reference.yaml) 中，而非 Python `ogmem.yaml`**。CacheFS 要求单 AGFS 实例独占写入目标挂载（支持 `localfs`、`s3fs`、SQLite `sqlfs`），对锁/租约/活跃写入流自动 bypass，并在启动或故障恢复时切换 mount epoch；运行观测端点为 `GET http://<agfs>:1833/api/v1/cachefs/stats`。接入配置见 [Redis 与 DynamicProvider（CacheFS）接入指南](integrations/backends/cachefs-redis.md)，架构设计见 [存储抽象、缓存运行时与离线迁移设计](architecture/storage-and-cache.md)。

### 记忆检索模式（`retrieval`）

在服务端的 `config/ogmem.yaml` 配置，HTTP、MCP 和各 Agent 插件共享该设置：

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `retrieval.mode` | `OGMEM_RETRIEVAL_MODE` | `default` | `default`：向量写入与检索；`vector_free`：仅限 `storage.backend: agfs`，跳过 Embedding 与向量库（须关闭团队空间、代码检索、场景记忆与技能沉淀） |
| `retrieval.expand_hierarchy` | `OGMEM_RETRIEVAL_EXPAND_HIERARCHY` | `true` | 是否启用 L0/L1 → L2 分层展开；设为 `false` 时直查 L2 正文 |
| `retrieval.hybrid_enabled` | `OGMEM_RETRIEVAL_HYBRID_ENABLED` | `false` | `default` 模式下设为 `true` 融合向量与倒排索引（RRF）；`vector_free` 下保持 `false` |
| `retrieval.inverted_index.provider` | `OGMEM_RETRIEVAL_INVERTED_INDEX_PROVIDER` | 按模式推导 | 可选 `none`、`sqlite_fts`、`opengauss_native`。显式配置后即使关闭 `hybrid_enabled` 也会随写入持续维护倒排索引 |
| `retrieval.inverted_index.options.path` | — | 无 | `default` + `sqlite_fts` 时必填：API 与索引 Worker 共享的持久化 SQLite 路径 |
| `retrieval.inverted_index.options.connection_string` | — | 回退 `vector_db` / `storage` DSN | `opengauss_native` 目标数据库连接串（须为支持原生 BM25 的 RC3 / 7.0.0 LTS） |
| `retrieval.inverted_index.options.table_name` | — | `lexical_index_opengauss_native` | `opengauss_native` 倒排索引表名 |
| `retrieval.agfs_fts_ranker` | `OGMEM_RETRIEVAL_AGFS_FTS_RANKER` | `literal` | 仅用于 `vector_free` + `sqlite_fts`：`literal`（回读字面打分）或 `sqlite_bm25` |
| `retrieval.decision_rerank_enabled` | `OGMEM_RETRIEVAL_DECISION_RERANK_ENABLED` | `false` | 启用 Jev 决策模型对已授权普通记忆候选重排（需有效 `decision` 配置） |
| `retrieval.passage_selection_enabled` | `OGMEM_RETRIEVAL_PASSAGE_SELECTION_ENABLED` | `false` | 在 Compose 中筛选原文区间，需有效 `decision`，仅支持 `jev-1.14.0` 和 `typesafe-ai/jev-1.14.0`，可独立于重排开启。 |
| `retrieval.vector_top_k` / `lexical_top_k` | `OGMEM_RETRIEVAL_VECTOR_TOP_K` / `LEXICAL_TOP_K` | `100` / `50` | 向量路与倒排路初始召回上限 |
| `retrieval.rrf_k` / `semantic_weight` / `lexical_weight` | `OGMEM_RETRIEVAL_RRF_K` / `SEMANTIC_WEIGHT` / `LEXICAL_WEIGHT` | `60` / `1.0` / `1.0` | 加权 RRF 融合平滑常数与双路权重 |
| `retrieval.max_top_k` / `default_top_k` / `global_search_topk` | `OGMEM_RETRIEVAL_MAX_TOP_K` / `DEFAULT_TOP_K` / `GLOBAL_SEARCH_TOPK` | `50` / `10` / `30` | 查询返回上限、默认 `top_k` 与全局初筛条数 |
| `retrieval.backfill_page_size` | `OGMEM_RETRIEVAL_BACKFILL_PAGE_SIZE` | `500` | 倒排索引历史回填分页大小（`1..10000`） |

**常见检索模式配置模板：**

```yaml
# 1) 默认模式 + 混合检索（openGauss 原生 BM25，推荐 RC3 / 7.0.0 LTS）
retrieval:
  mode: default
  hybrid_enabled: true
  inverted_index:
    provider: opengauss_native
    options:
      table_name: lexical_index_opengauss_native

# 2) 默认模式 + SQLite FTS5 混合检索（共享持久化 SQLite 文件）
retrieval:
  mode: default
  hybrid_enabled: true
  inverted_index:
    provider: sqlite_fts
    options:
      path: /data/ogmemory/lexical.db

# 3) AGFS 无向量模式 + 进程内临时 SQLite FTS5（无需 embedding / vector_db）
retrieval:
  mode: vector_free
  hybrid_enabled: false
  inverted_index:
    provider: sqlite_fts
  agfs_fts_ranker: literal
```

### HTTP 服务、索引、身份、鉴权与缓存

| 段落 | YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `service` | `service.http_port` | `OGMEM_HTTP_PORT` | `8090` | HTTP API 与 Memory Viewer 监听端口 |
| `service` | `service.workers` / `service.threads` | `OGMEM_WORKERS` / `OGMEM_THREADS` | `2` / `2` | Gunicorn worker 进程数与单 worker 线程数 |
| `service` | `service.http_ip_allowlist` | `OG_HTTP_IP_ALLOWLIST` | `[]` | HTTP IP / CIDR 访问白名单（逗号分隔） |
| `service` | `service.http_ip_allowlist_trust_proxy` | `OG_HTTP_IP_ALLOWLIST_TRUST_PROXY` | `false` | 是否信任反代转发头 |
| `service` | `service.http_trusted_proxies` | `OG_HTTP_TRUSTED_PROXIES` | `[]` | 仅当 `REMOTE_ADDR` 命中此列表时才信任 `X-Forwarded-For` / `X-Real-IP` |
| `index` | `index.interval` / `index.workers` | `INDEX_INTERVAL` / `INDEX_WORKERS` | `30`（模板 `15`）/ `1` | 异步索引 Worker 轮询间隔（秒）与并发线程数 |
| `paths` | `paths.data_root` | — | `.ogmem_data` | 本地模式运行数据根目录（`chroma/`、`agfs/`、`logs/`） |
| `identity` | `identity.account_id` / `user_id` / `agent_id` | `OG_ACCOUNT_ID` / `OG_USER_ID` / `OG_AGENT_ID` | `acct-demo` / `u-alice` / `main` | 非鉴权模式下的默认租户、用户与 Agent 身份 |
| `auth` | `auth.role_control_enabled` | `OG_ROLE_CONTROL_ENABLED` | `false` | 开启多租户 RBAC 角色控制（生产、团队空间、memoryBot 必填 `true`） |
| `auth` | `auth.root_api_key` | `OG_ROOT_API_KEY` | 无 | 部署级 ROOT 管理密钥 |
| `auth` | `auth.admin_api_keys` | `OG_ADMIN_API_KEYS` | `[]` | 账户级 Admin 密钥列表（格式 `account_id:secret`） |
| `sharing` | `sharing.agent_shared_mode` | `OG_AGENT_SHARED_MODE` | `off` | Agent 记忆共享模式：`off` / `user` |
| `sharing` | `sharing.agent_shared_list` | `OG_AGENT_SHARED_LIST` | `[]` | 允许共享的 Agent ID 列表 |
| `shared_spaces` | `shared_spaces.enabled` | `OGMEM_SHARED_SPACES_ENABLED` | `false` | 启用团队空间（要求开启 `role_control_enabled`、配置管理密钥及 `storage.connection_string`；多副本部署需设置相同 `OGMEM_SPACE_CURSOR_SECRET`） |
| `cache` | `cache.enabled` / `cache.max_size` | `OGMEM_CACHE_ENABLED` / `OGMEM_CACHE_MAX_SIZE` | `true` / `1000` | 进程内 Embedder / LLM 响应缓存开关与最大条目数 |

### 知识库与文档资源（`knowledge_base`）

`knowledge_base.mode` 为整个部署选择唯一的文档资源读写与检索后端（修改后需重启服务）：

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `knowledge_base.mode` | `OGMEM_KNOWLEDGE_BASE_MODE` | `local` | 可选 `local` 或 `external`。**注意：当前版本 `local` 模式的文档接口返回 HTTP 503**，实际文档上传/管理/检索请使用 `external` |
| `knowledge_base.external.provider` | `OGMEM_KNOWLEDGE_BASE_EXTERNAL_PROVIDER` | 无 | 外部知识库提供方，当前支持 `ragflow` |
| `knowledge_base.external.base_url` | `OGMEM_KNOWLEDGE_BASE_EXTERNAL_BASE_URL` | 无 | 外部服务 HTTP(S) 基地址（不含凭据、查询串与片段） |
| `knowledge_base.external.request_timeout_seconds` | `OGMEM_KNOWLEDGE_BASE_EXTERNAL_REQUEST_TIMEOUT_SECONDS` | `10.0` | 外部知识库单次 HTTP 请求超时（正浮点数，秒） |
| `knowledge_base.external.api_key` | `OGMEM_KNOWLEDGE_BASE_EXTERNAL_API_KEY` | 无 | 外部服务认证密钥，推荐仅通过环境变量注入 |
| `knowledge_base.external.account_namespaces` | `OGMEM_KNOWLEDGE_BASE_EXTERNAL_ACCOUNT_NAMESPACES` | `{}` | 租户账号到默认共享库数据集 ID 的一对一映射（环境变量传 JSON 对象） |

### MCP 服务配置（`mcp`）

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `mcp.enabled` | `OGMEM_MCP_ENABLED` | `true` | 启用 MCP 服务 |
| `mcp.host` / `mcp.port` / `mcp.path` | `OGMEM_MCP_HOST` / `OGMEM_MCP_PORT` / `OGMEM_MCP_PATH` | `127.0.0.1` / `8091` / `/mcp` | Streamable HTTP / SSE 监听地址、端口与路径 |
| `mcp.default_toolset` | `OGMEM_MCP_DEFAULT_TOOLSET` | `read-only` | 默认暴露的工具集（支持 `read-only`、`search-only` 等） |
| `mcp.enable_write_tools` | `OGMEM_MCP_ENABLE_WRITE_TOOLS` | `false` | 开放显式记忆写入工具（同时控制 `/api/v1/memories/write` 直接写接口） |
| `mcp.enable_delete_tools` | `OGMEM_MCP_ENABLE_DELETE_TOOLS` | `false` | 开放删除/归档工具 |
| `mcp.enable_runtime_tools` | `OGMEM_MCP_ENABLE_RUNTIME_TOOLS` | `false` | 开放运行时会话/工具结果恢复类工具 |
| `mcp.enable_diagnostic_tools` | `OGMEM_MCP_ENABLE_DIAGNOSTIC_TOOLS` | `false` | 开放诊断与状态检查工具 |
| `mcp.enable_code_edit_tools` | `OGMEM_MCP_ENABLE_CODE_EDIT_TOOLS` | `false` | 开放代码精确编辑工具 `ogm_edit_file` |
| `mcp.candidate_search_default_deadline_ms` | `OGMEM_MCP_CANDIDATE_SEARCH_DEFAULT_DEADLINE_MS` | `null`（模板推荐 `90000`） | MCP 侧 `candidate_local` 代码搜索默认时限（毫秒，`1..360000`），应低于客户端调用超时 |
| `mcp.max_request_bytes` / `max_response_chars` | `OGMEM_MCP_MAX_REQUEST_BYTES` / `MAX_RESPONSE_CHARS` | `1048576` / `50000` | 单请求字节上限与单响应字符上限 |
| `mcp.max_sse_connections` / `collection_limit` | `OGMEM_MCP_MAX_SSE_CONNECTIONS` / `COLLECTION_LIMIT` | `64` / `50` | 并发 SSE 连接上限与集合列表上限 |
| `mcp.allowed_hosts` / `allowed_origins` | `OGMEM_MCP_ALLOWED_HOSTS` / `ALLOWED_ORIGINS` | `["127.0.0.1", "localhost"]` / `[]` | DNS 重绑定防护的允许 Host 与 CORS Origin 白名单 |

### 记忆与压缩

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `memory.extraction.engine` | `OGMEM_EXTRACTION_ENGINE` | `llm` | 抽取引擎：`llm` 或 `deterministic`（确定性引擎优先于 LLM 抽取模式；`deterministic` 需安装 `.[deterministic]` 及对应 spaCy 模型） |
| `memory.extraction.deterministic.spacy_model_en` / `spacy_model_zh` | `OGMEM_DETERMINISTIC_SPACY_MODEL_EN` / `ZH` | `en_core_web_sm` / `zh_core_web_sm` | 确定性引擎使用的中英文 spaCy 模型 |
| `memory.extraction.deterministic.on_model_missing` | `OGMEM_DETERMINISTIC_ON_MODEL_MISSING` | `error` | 缺模型时行为：`error`（启动报错）或 `rules_only`（纯规则降级） |
| `memory.extraction.mode` | `OGMEM_EXTRACTION_MODE` | `fast`（服务端默认） | LLM 抽取模式：`fast`、`eager` 或 `lazy`。未显式指定时，若开启了 `dual_pass_enabled`、`node_processing_enabled`、`source_occurrence_reconciliation_enabled` 或 `directory_summary_enabled`，自动沿用 `eager` |
| `memory.extraction.card_format_enabled` | `OGMEM_CARD_FORMAT_ENABLED` | `false` | 启用 entity / preference 记忆卡片 Markdown 结构校验与后台有界恢复 |
| `memory.extraction.node_processing_enabled` | `OGMEM_NODE_PROCESSING_ENABLED` | `false` | 在 `eager` 或 `lazy` 抽取后启用两阶段主题节点处理（draft 落盘 + temperature=0 合并决策） |
| `memory.extraction.dual_pass_enabled` | `OGMEM_DUAL_PASS_ENABLED` | `false` | 启用原生单分片双轮抽取 |
| `memory.extraction.source_occurrence_reconciliation_enabled` | `OGMEM_SOURCE_OCCURRENCE_RECONCILIATION_ENABLED` | `false` | 启用来源事件归并（eager 专用） |
| `memory.extraction.agent_turn_workers` | `OGMEM_AGENT_TURN_WORKERS` | `10` | 每个调度进程并发处理的 Agent 抽取批次上限 |
| `memory.after_turn_threshold` | `OGMEM_AFTER_TURN_THRESHOLD` | `400` | 会话缓冲区待处理 token 达到该阈值后自动触发 `after_turn` 增量抽取 |
| `memory.rolling_compress_enabled` | `OGMEM_ROLLING_COMPRESS_ENABLED` | `true` | 启用 Layer 2 滚动会话压缩 |
| `memory.rolling_compress_fallback_enabled` | `OGMEM_ROLLING_COMPRESS_FALLBACK_ENABLED` | `false` | LLM 压缩不可用时启用规则降级 |
| `memory.compact_prepare_token_ttl` | `OGMEM_COMPACT_PREPARE_TOKEN_TTL` | `300` | 两阶段压缩 `prepare_compaction` 一次性 token 有效期（秒） |
| `memory.directory_summary_enabled` | `OGMEM_DIRECTORY_SUMMARY_ENABLED` | `false` | 启用自底向上 DAG 目录摘要生成（L1） |
| `memory.summary_max_chars` | `OGMEM_SUMMARY_MAX_CHARS` | `4000` | `compact` 返回摘要的最大字符数 |
| `memory.archive_max_count` / `archive_merge_threshold` | `OGMEM_ARCHIVE_MAX_COUNT` / `ARCHIVE_MERGE_THRESHOLD` | `10` / `10` | 会话归档合并触发阈值与合并后目标保留数量 |
| `memory.prefetch_enabled` / `prefetch_top_k` | `OGMEM_PREFETCH_ENABLED` / `PREFETCH_TOP_K` | `false` / `5` | 启用 `/api/v1/prefetch` 预取暂存及候选上限 |
| `memory.session_state_bridge_enabled` / `session_state_sync_interval_turns` | `OGMEM_SESSION_STATE_BRIDGE_ENABLED` / `SESSION_STATE_SYNC_INTERVAL_TURNS` | `true` / `1` | 将持久化 `SessionState` 桥接同步到 `SessionWindowState` 及最小轮次间隔 |
| `memory.topic_detection_enabled` | `OGMEM_TOPIC_DETECTION_ENABLED` | `false` | 启用实验性话题边界检测 |
| `memory.compression_quality_enabled` / `compression_quality_persist_metadata` | `OGMEM_COMPRESSION_QUALITY_ENABLED` / `COMPRESSION_QUALITY_PERSIST_METADATA` | `false` / `false` | 计算并持久化归档压缩质量指标 |

**抽取模式行为说明：**
- **`fast`（默认）**：每批单次 LLM 调用同时生成新记忆卡、已读取旧卡更新及会话摘要，服务端校验操作与旧卡版本，并按本地规则写归档摘要。支持已注册的 profile、entity、preference、event、pattern、case、tool、skill、fact 等类型。若长批次出现截断，可将 `llm.max_tokens` 从 `4096` 调至模型支持的 `8192`。
- **`eager`**：预取已有相关记忆后执行原生单轮或双轮抽取，兼容目录摘要与两阶段节点处理。
- **`lazy`**：通过有轮次上限的原生 LLM ReAct 循环按需读取旧记忆；显式启用抽取选型开关后，在循环前使用 JEV 选工具。

### 工具结果外化与缓存延迟优化（`tool_result_externalization` / `tool_result_optimization`）

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `tool_result_externalization.enabled` | `OGMEM_TOOL_RESULT_EXTERNALIZATION_ENABLED` | `false` | 启用大工具输出外化（Artifact Store + 紧凑 Stub 替换） |
| `tool_result_externalization.first_view_enabled` | `OGMEM_TOOL_RESULT_FIRST_VIEW_ENABLED` | `true` | 在支持后置工具/前置模型中间件的宿主中，于首次送模前即完成替换 |
| `tool_result_externalization.semantic_turn_mode` | `OGMEM_TOOL_RESULT_SEMANTIC_TURN_MODE` | `user_message` | 语义轮次边界模式（当前仅支持 `user_message`） |
| `tool_result_externalization.single_result_chars` | `OGMEM_TOOL_RESULT_SINGLE_CHARS` | `20000` | 触发外化的单条工具输出字符阈值 |
| `tool_result_externalization.synopsis_max_chars` / `stub_summary_turn_chars` | `OGMEM_TOOL_RESULT_SYNOPSIS_MAX_CHARS` / `STUB_SUMMARY_TURN_CHARS` | `2000` / `12000` | 单 Stub 摘要上限与单轮所有 Stub 共享摘要总预算 |
| `tool_result_externalization.write_timeout_ms` / `retry_attempts` | `OGMEM_TOOL_RESULT_WRITE_TIMEOUT_MS` / `RETRY_ATTEMPTS` | `3000` / `2` | Artifact 写入超时与重试次数 |
| `tool_result_externalization.search_chunk_bytes` / `search_overlap_bytes` / `search_top_k` / `search_max_artifacts` / `search_deadline_ms` | `OGMEM_TOOL_RESULT_SEARCH_*` | `16384` / `1024` / `5` / `20` / `2000` | Artifact 按需检索分块、重叠、条数与时限控制 |
| `tool_result_externalization.read_default_bytes` / `artifact_temp_grace_seconds` / `http_max_response_chars` | `OGMEM_TOOL_RESULT_READ_DEFAULT_BYTES` / `TEMP_GRACE_SECONDS` / `HTTP_MAX_RESPONSE_CHARS` | `32768` / `600` / `100000` | 分段回读默认字节数、临时写入宽限期与 HTTP 返回字符上限 |
| `tool_result_optimization.cache_delay.enabled` | `OGMEM_TOOL_RESULT_CACHE_DELAY_ENABLED` | `false` | 启用 KV-Cache 友好的延迟外化优化（要求先开启外化） |
| `tool_result_optimization.cache_delay.delayed_result_chars` | `OGMEM_TOOL_RESULT_CACHE_DELAY_CHARS` | `2000` | 延迟外化触发字符阈值（须介于 `2` 与 `single_result_chars` 之间） |
| `tool_result_optimization.cache_delay.idle_ttl_seconds` / `cache_hit_price_ratio` | `OGMEM_TOOL_RESULT_CACHE_DELAY_IDLE_TTL_SECONDS` / `CACHE_HIT_PRICE_RATIO` | `300` / `0.1` | 延迟窗口 TTL（秒）与缓存命中成本估算系数 |

### 代码记忆与工具输出过滤（`features`）

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `features.code_resources_enabled` / `code_resources_max_files` | `OGMEM_CODE_RESOURCES_ENABLED` / `MAX_FILES` | `false` / `5000` | 启用代码资源索引与单工作区最大文件数（上限 `100000`） |
| `features.code_workspace_allowed_roots` | `OGMEM_CODE_WORKSPACE_ALLOWED_ROOTS` | `[]` | 允许注册的服务器本地工作区根目录白名单（**默认空且 fail-closed，禁止配置 `/`**） |
| `features.code_sync_enabled` | `OGMEM_CODE_SYNC_ENABLED` | `false` | 启用工作区自动同步（依赖 `code_resources_enabled: true`） |
| `features.code_sync_default_trigger_mode` / `default_wait_mode` | `OGMEM_CODE_SYNC_DEFAULT_TRIGGER_MODE` / `WAIT_MODE` | `hybrid` / `accepted` | 同步触发模式（`hybrid`/`manual`/`external_event`）与默认等待级别（`accepted`/`filesystem_complete`/`index_visible`） |
| `features.code_sync_{reconcile,watch,run_timeout,failure_backoff,debounce}_seconds` / `max_pending_roots` | `OGMEM_CODE_SYNC_*` | `300` / `5` / `60` / `30` / `2` / `100` | 对账、监听、超时、退避、防抖与队列上限 |
| `features.code_retrieval_enabled` | `OGMEM_CODE_RETRIEVAL_ENABLED` | `false` | 启用四路代码检索 |
| `features.code_retrieval.mode` | `OGMEM_CODE_RETRIEVAL_MODE` | `full` | 进程静态模式（修改后需重启）：`full`（持久化代码索引）或 `candidate_local`（单工作区请求内候选发现与按需向量化） |
| `features.code_retrieval_{semantic,bm25,symbolic,graph}_enabled` | `OGMEM_CODE_RETRIEVAL_*_ENABLED` | 全部 `true` | 语义、BM25、符号与依赖图四路独立开关 |
| `features.code_retrieval.fusion_mode` / `{semantic,bm25,symbolic,graph}_weight` | `OGMEM_CODE_RETRIEVAL_FUSION_MODE` / `*_WEIGHT` | `weighted_rrf` / `0.33, 0.17, 0.17, 0.33` | 融合模式（`weighted_rrf`/`weighted_sum`/`sum`）与四路权重 |
| `features.code_retrieval.{candidate_limit,result_limit,snippet_chars,batch_chars,graph_neighbor_limit,route_deadline_ms}` | `OGMEM_CODE_RETRIEVAL_*` | `50` / `5` / `1200` / `8000` / `24` / `500` | 检索候选、返回条数、片段字符、批次字符、图邻居数与单路时限 |
| `features.code_retrieval.candidate_*` | `OGMEM_CODE_RETRIEVAL_CANDIDATE_*` | 见参考模板 | `candidate_local` 模式硬上限：文件池 `300`、候选文件 `80`、片段 `500`、语义重排 `16`、发现/向量/总时限 `15s / 330s / 360s` |
| `features.tool_output_filter.enabled` | `OGMEM_TOOL_OUTPUT_FILTER_ENABLED` | `false` | 启用 `Read` / `Bash` 自适应工具输出过滤 |
| `features.tool_output_filter.{read_enabled,bash_enabled,adaptive_enabled}` | `OGMEM_TOOL_OUTPUT_FILTER_*` | 全部 `true` | 按工具类型启用过滤及自适应裁剪 |
| `features.tool_output_filter.{read_min_chars,read_max_lines,bash_min_chars,bash_min_lines,test_max_lines,diff_max_lines,error_max_lines,generic_max_lines,output_max_chars,recovery_max_chars}` | `OGMEM_TOOL_OUTPUT_FILTER_*` | `8000/60/8000/100/120/100/100/80/50000/50000` | 过滤触发阈值与分类最大保留行数及字符上限 |

### 技能沉淀与 Agent 经验（`skills.sedimentation` / `agent_memory`）

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `skills.sedimentation.enabled` | `OGMEM_SKILL_SEDIMENTATION_ENABLED` | `false` | 启用基于 Trace 的自动技能沉淀（支持 SQL 多实例协作；AGFS 模式下强制要求 `service.workers: 1`；客户端采集需设置 `OGMEM_TRACE_CAPTURE_CONTENT=1`） |
| `skills.sedimentation.worked_examples_enabled` | `OGMEM_SKILL_WORKED_EXAMPLES_ENABLED` | `false` | 从首个成功 Trace 生成结构化 Example IR 并渲染进 `SKILL.md` |
| `skills.sedimentation.min_evidence_turns` / `min_distinct_sessions` | `OGMEM_SKILL_MIN_EVIDENCE_TURNS` / `MIN_DISTINCT_SESSIONS` | `1` / `1` | 触发沉淀的最小高质量轮次与独立会话数 |
| `skills.sedimentation.{turn_score,publish_score,semantic_update,semantic_hold}_threshold` | `OGMEM_SKILL_*_THRESHOLD` | `0.85` / `0.90` / `0.92` / `0.80` | 轮次评分、发布门槛与语义合并/挂起阈值 |
| `skills.sedimentation.{scan_interval,lease,retry_base,retry_cap}_seconds` / `max_attempts` / `batch_size` / `account_workers` | `OGMEM_SKILL_*` | `60` / `300` / `30` / `3600` / `5` / `20` / `2` | 后台 Worker 扫描周期、租约（启用时 ≥180s）、退避与并发度 |
| `skills.sedimentation.{reviewer_provider,reviewer_model,sync_target}` | `OGMEM_SKILL_*` | 无 | 可选独立评审模型及本地 Agent Skills 同步目录（如 `~/.agents/skills`） |
| `memory_evolution.feedback_observation_enabled` | `OGMEM_FEEDBACK_OBSERVATION_ENABLED` | `false` | SQL 反馈观测和评价写入 |
| `memory_evolution.utility_reranking_enabled` | `OGMEM_UTILITY_RERANKING_ENABLED` | `false` | 经验效用重排（预留） |
| `memory_evolution.step_hints_enabled` | `OGMEM_STEP_HINTS_ENABLED` | `false` | 步骤提示（预留） |
| `memory_evolution.memory_confidence_enabled` | `OGMEM_MEMORY_CONFIDENCE_ENABLED` | `false` | 正确性置信度（预留） |
| `memory_evolution.content_revision_enabled` | `OGMEM_CONTENT_REVISION_ENABLED` | `false` | 内容修订（预留） |
| `agent_memory.enabled` | `OGMEM_AGENT_MEMORY_ENABLED` | `false` | 从已完成 Trace 中沉淀 Agent 专属工具（Tools）与经验（Experiences）记忆 |

### 场景记忆与语义关系图（`scene` / `graph`）

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `scene.enabled` | `OGMEM_SCENE_ENABLED` | `false` | 启用场景记忆运行时（需 SQL `ContextFS`，详见 [场景记忆使用指南](features.md#场景记忆)） |
| `scene.generation_enabled` / `retrieval_enabled` | `OGMEM_SCENE_GENERATION_ENABLED` / `RETRIEVAL_ENABLED` | `true` / `true` | 场景后台聚类生成开关与检索补充开关 |
| `scene.options` | — | `{}` | 场景选项映射（如 `analysis_trigger_tokens`、`max_pending_nodes`、`max_llm_calls_per_batch`、`lexical_enabled`，支持按 owner 热更新） |
| `graph.backend` | `GRAPH_BACKEND` | `none` | 可选 `none` 或 `sql`（须配合 `storage.backend: sql`；构建 ContextNode 语义关系图与 L3 连接描述符） |
| `graph.enable_expansion` / `supplement_enabled` | `ENABLE_GRAPH_EXPANSION` / `GRAPH_SUPPLEMENT_ENABLED` | `true` / `true` | 原生一跳扩展与 compose 请求级二跳补充开关（零检索期 LLM） |
| `graph.expand_top_k` / `expand_limit` | `GRAPH_EXPAND_TOP_K` / `GRAPH_EXPAND_LIMIT` | `5` / `3` | 锚点数（`1..5`）与每锚点出边数（`1..3`） |
| `graph.min_weight` / `edge_similarity_threshold` | `GRAPH_MIN_WEIGHT` / `GRAPH_EDGE_SIMILARITY_THRESHOLD` | `0.0` / `0.35` | 关系最小权重与边向量余弦相似度门槛 |
| `graph.edge_embedding_profile` / `projection_representation` | `GRAPH_EDGE_EMBEDDING_PROFILE` / `GRAPH_PROJECTION_REPRESENTATION` | `shared-node-embedding-v1` / `relation-target-v2` | 边向量配置标识与编码格式（另支持 `relation-target-factorized-full-v1`） |

### memoryBot 配置（`bot`）

memoryBot 同时支持 **`storage.backend: sql`** 和 **`storage.backend: agfs` + 向量数据库（openGauss / Chroma / Milvus）** 两种记忆存储模式：
- **Bot 业务状态**（会话、任务队列、租约、步骤、事件、计划、遗忘记录）始终存入 `storage.connection_string` 指定的 SQL 数据库；
- **上传资料与生成成果文件**始终通过 `bot.files` 指定的 AGFS HTTP 服务读写（即使核心记忆采用 native AGFS 模式亦然）；
- 前置要求：`auth.role_control_enabled: true` 并配置管理凭据，安装 `.[bot]` 获取 IANA 时区支持。

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `bot.enabled` | `OGMEM_BOT_ENABLED` | `false` | 启用 memoryBot HTTP 接口、后台 Worker 与 `/memory-viewer/#bot` 前台 |
| `bot.pool_size` | — | `10` | Bot SQL 连接池大小 |
| `bot.worker_concurrency` / `cluster_concurrency` / `tenant_concurrency` | — | `4` / `16` / `8` | 单 Worker、全集群及单租户最大并发任务数 |
| `bot.max_pending` / `max_user_pending` | — | `10000` / `200` | 全局与单用户排队任务上限 |
| `bot.lease_seconds` / `renew_seconds` / `poll_seconds` | — | `30` / `10` / `1` | 任务执行租约时长、续期间隔（须 `< lease_seconds`）与轮询间隔 |
| `bot.max_model_calls` / `handbook_max_model_calls_per_file` / `max_tool_calls` | — | `8` / `8` / `12` | 单任务模型调用、多资料手册单文件调用及工具调用预算上限 |
| `bot.max_input_tokens` / `max_output_tokens` | — | `60000` / `8000` | 单次模型输入/输出 token 上限 |
| `bot.task_timeout_seconds` / `file_timeout_seconds` / `http_timeout_seconds` | — | `120` / `900` / `30` | 对话任务、文件/手册任务与外部 HTTP 请求超时（秒） |
| `bot.max_file_bytes` | — | `52428800`（50 MiB） | 单文件上传上限（硬上限 50 MiB） |
| `bot.event_retention_days` / `retention_days` | — | `7` / `90` | SSE 事件保留天数与历史记录保留天数 |
| `bot.allowed_web_hosts` | — | `[]` | 允许抓取的公网域名白名单 |
| `bot.files.backend` / `base_url` / `mount_prefix` | — | `agfs` / `http://127.0.0.1:1833` / `/memorybot` | 共享文件存储配置（`backend` 固定为 `agfs`，`mount_prefix` 须为绝对路径） |

### 多模态 M3 长视频流水线配置（`m3`）

`m3` 块服务于长视频情景记忆与 QA 评测流水线；未设置的模型凭据自动继承顶层 `llm` / `embedding`，`m3.vector_index` 直接复用顶层 `vector_db.connection_string`（无独立连接串字段）：

| YAML 路径 | 默认值 | 说明 |
| --- | --- | --- |
| `m3.embedding.{provider,model,base_url,api_key,dimension}` | `openai` / `BAAI/bge-large-zh-v1.5` / 继承 / `1024` | M3 情景检索专用 Embedding 覆盖配置 |
| `m3.vector_index.backend` | `opengauss` | 生产推荐 `opengauss`；单库开发可使用 `pgvector` 别名 |
| `m3.vector_index.table_name` / `pool_size` | `m3_episodic_vectors` / `5` | 情景记忆专用 HNSW 向量表与连接池大小 |
| `m3.episodic_llm` / `m3.qa_llm` / `m3.judge_llm` | 继承顶层 `llm` | 分阶段覆盖多模态抽取、ReAct QA 与评委模型及 `request_timeout_seconds` |
| `m3.qa_context.enabled` | `false` | 启用 ReAct QA 三层有界上下文控制（配合 `context_window`、`max_input_tokens`、`max_top_k`、`max_neighbor_clips` 及 `.[m3-budget]` 本地 tokenizer） |

### 计费与配额配置（`billing`）

计费默认关闭。启用时须设置 `auth.role_control_enabled: true`。配置优先级为 **YAML > 环境变量（`OGMEM_BILLING_*`）> 默认值**，详见 [记忆计费与配额指南](guides/billing-credits.md)：

| YAML 路径 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `billing.enabled` | `OGMEM_BILLING_ENABLED` | `false` | 启用 Memory Credits 双账本计费、配额、HTTP `/api/v1/billing/*` 与按角色授权的账单导出。环境变量仅在 YAML 省略该字段时生效。 |
| `billing.storage_backend` | `OGMEM_BILLING_STORAGE_BACKEND` | `auto` | 计费账本后端。`auto` 对纯 openGauss/PostgreSQL 存储使用 SQL，其他模式使用 AGFS LocalFS。 |
| `billing.rate_card_path` | `OGMEM_BILLING_RATE_CARD_PATH` | `billing/billing.policy.yaml` | 声明式计费策略，提供计量单位、能力标签和默认套餐。兼容旧版费率卡。 |
| `billing.flush_interval_ms` / `flush_batch_size` / `queue_max_size` | `OGMEM_BILLING_FLUSH_INTERVAL_MS` / `OGMEM_BILLING_FLUSH_BATCH_SIZE` / `OGMEM_BILLING_QUEUE_MAX_SIZE` | `1000` / `200` / `50000` | 异步批量刷盘周期（ms）、单批条数与内存缓冲队列上限 |
| `billing.wal_fallback_dir` | `OGMEM_BILLING_WAL_FALLBACK_DIR` | `./billing_wal` | 计费后端故障时的本地 JSONL WAL 兜底目录（恢复后自动幂等重放） |
| `billing.storage_snapshot_enabled` / `storage_snapshot_interval_sec` | `OGMEM_BILLING_STORAGE_SNAPSHOT_ENABLED` / `OGMEM_BILLING_STORAGE_SNAPSHOT_INTERVAL_SEC` | `true` / `3600` | 小时级长期存储快照计量开关与采样周期（秒） |
| `billing.quota_enforcement_mode` / `quota_cache_ttl_sec` | `OGMEM_BILLING_QUOTA_ENFORCEMENT_MODE` / `OGMEM_BILLING_QUOTA_CACHE_TTL_SEC` | `shadow` / `15` | 配额模式（`shadow` 仅观测 / `enforce` 超额降级或拦截）与判定缓存 TTL |
| `billing.webhook_url` / `webhook_secret` | `OGMEM_BILLING_WEBHOOK_URL` / `OGMEM_BILLING_WEBHOOK_SECRET` | 空 | 配额回调 URL 与投递所需的 HMAC-SHA256 签名密钥 |

---

## 并行与可靠性环境变量

用于在受限算力或限流模型服务下控制并发度、连接池、重试与降级边界：

| 环境变量 | 默认值 | 作用模块 | 用途 |
| --- | --- | --- | --- |
| `OGMEM_M3_MAX_WORKERS` | `8` | `m3/_parallel.env_max_workers` | M3 片段与问答线程池并发度 |
| `OGMEM_M3_FACE_WORKERS` | `4` | `m3/_parallel.face_max_workers` | 每帧人脸检测并发扇出上限（适配服务端串行检测） |
| `OGMEM_GRAPH_POOL_SIZE` | `32` | `m3/load_clips`、`m3/resume` | SQL 图存储连接池大小（建议 ≥ `OGMEM_M3_MAX_WORKERS`） |
| `OGMEM_VECTOR_POOL_SIZE` | `5`（或 YAML） | `m3/config.load_m3_runtime_config` | M3 向量索引连接池大小 |
| `OGMEM_EMBED_MAX_CONCURRENCY` | `8` | `providers/embedder/openai_embedder` | 限制在途并发向量化请求数 |
| `OGMEM_EMBED_RETRIES` / `OGMEM_EMBED_BASE_DELAY` | `2` / `1.0` | Embedder | 瞬态失败的指数抖动退避重试次数与基础延迟（秒） |
| `OGMEM_EXTRACT_MAX_WORKERS` | `4` | `extraction/tools` | 双轮分片抽取并行度 |
| `OGMEM_EXTRACT_SPAN_TIMEOUT` | `180` | `extraction/tools` | 并行分片块等待预算（秒）；每完成一个分片重置计时，仅当所有在途分片持续超该时长无进展时才丢弃极端慢分片 |
| `OGMEM_EXTRACT_SPAN_RETRIES` | `1` | `extraction/tools` | 丢弃异常分片前的额外重试次数 |
| `OGMEM_LLM_TIMEOUT` | `120` | `providers/llm/openai_llm` | OpenAI 兼容客户端单次读/连接超时（秒） |
| `OGMEM_ASR_FAIL_RATIO` | `0.15` | `m3/voice_asr`、`m3/pipeline/stages` | 单视频 ASR 片段失败容忍比率上限 |
| `ORTSESSION_INTRA_OP_THREADS` | `8` | `scripts/cv_service` | ONNX Runtime intra-op 线程上限（避免多核主机线程抖动） |
| `OMP_NUM_THREADS` | `8` | 音频/语音运行环境 | PyTorch / pyannote intra-op 线程数 |

> **调参建议：** 向量化服务（Embedding 服务）出现限流或超时时，优先调低 `OGMEM_EMBED_MAX_CONCURRENCY`（如 `4`）；响应较慢的 LLM 可将 `OGMEM_EXTRACT_SPAN_TIMEOUT` 调至 `300–600`；`OGMEM_GRAPH_POOL_SIZE` 保持不小于 `OGMEM_M3_MAX_WORKERS` 以防连接饥饿。

---

## 启动示例

### Docker YAML 方式（推荐）

```bash
docker run -d --name ogmemory --network host \
  -v ./ogmemory.yaml:/etc/ogmem/config.yaml \
  ogmemory:latest
```

### Docker 环境变量方式

```bash
docker run -d --name ogmemory --network host \
  -e OGMEM_API_KEY=your-api-key \
  -e OGMEM_BASE_URL=https://api.openai.com/v1 \
  -e OGMEM_LLM_MODEL=gpt-4o-mini \
  -e OGMEM_EMBEDDING_MODEL=text-embedding-v4 \
  -e VECTOR_DB_TYPE=opengauss \
  -e VECTOR_DB_DIMENSION=1024 \
  -e STORAGE_BACKEND=sql \
  -e SQL_DIALECT=opengauss \
  -e STORAGE_DB_CONNECTION_STRING="host=127.0.0.1 port=15432 dbname=ogmemory user=gaussdb password=CHANGE_ME" \
  ogmemory:latest
```

### SQL 直连最小本地启动

快速验证 `storage.backend: sql` 路径时，可使用最小依赖组合启动：

```bash
pip install -e ".[dev,opengauss]"
cp config/ogmem.reference.yaml config/ogmem.yaml

# 编辑 config/ogmem.yaml 中的 storage.connection_string（以及按需设置 vector_db.type: memory、llm.provider: mock）
./scripts/start_sql.sh
```

说明：
- 先准备可连接的 [openGauss](OGMEMORY_ENV.md#opengauss-700-版本兼容性与空库验收)或 PostgreSQL 数据库。
- `./scripts/start_sql.sh` 自动优先加载 `config/ogmem.yaml`，无需重复导出环境变量。
- 开发烟测可将 `vector_db.type` 设为 `memory`、`llm.provider` 设为 `mock`，消除外部模型与向量扩展依赖。

---

## 核心 HTTP API 端点速查

| 端点 | 方法 | 说明 |
| --- | --- | --- |
| `/api/v1/health` | GET | 服务与后端依赖健康检查 |
| `/api/v1/compose` | POST | 检索并按 Token 预算组装当前轮次上下文 |
| `/api/v1/prefetch` | POST | 在 compose 前最佳努力预取候选并暂存到 TopicBuffer |
| `/api/v1/after_turn` | POST | 轮次结束后消息缓冲、抽取与异步投影 |
| `/api/v1/ingest` / `/api/v1/ingest_batch` | POST | 单条与批量消息摄入 |
| `/api/v1/prepare_compaction` | POST | 压缩前增量抽取并返回一次性 `prepareToken` |
| `/api/v1/compact` | POST | 提交归档会话并返回压缩上下文（支持 `prepareToken`） |
| `/api/v1/bootstrap` / `/api/v1/dispose` | POST | 会话冷启动与会话资源释放/落盘 |
| `/api/v1/memories/write` / `/query` / `/read` | POST | 显式记忆写入（需 `mcp.enable_write_tools`）、查询与读取 |
| `/api/v1/call/wait_until_idle` | POST | 等待会话抽取、恢复任务、Outbox 或场景队列完成 |
| `/api/v1/knowledge-bases` / `/api/v1/resources/documents` | GET/POST/PUT/PATCH/DELETE | 知识库目录、成员 ACL 与文档资源操作 |
| `/api/v1/scenes` | GET/POST/PUT/DELETE | 场景记忆查询、自定义管理、热更新配置与 flush |
| `/api/v1/bot/*` | GET/POST/PATCH | memoryBot 会话、任务、SSE 事件、文件与计划接口 |
| `/api/v1/billing/*` | GET | 租户/个人 Memory Credits 账单汇总、趋势流水、存储快照、配额与 CSV/JSON 导出 |
| `/api/v1/admin/billing/*` | GET/POST/PUT | ROOT 专属成本毛利暗账、费率卡发布、套餐订阅、积分钱包与对账重建 |
| `/api/v1/admin/*` | GET/POST/PATCH/DELETE | 多租户控制面（账户、用户、角色与 Agent 管理） |
| `/memory-viewer/` | GET | 内置可视化管理台 SPA（同源复用 HTTP 端口） |

> **运维注意：** `prepare_compaction` 在返回 token 前于 HTTP worker 内同步执行增量抽取；大上下文或慢模型场景下请适当提高网关超时与 `service.workers`，并优先采用两阶段压缩避免在 `compact` 阶段重复抽取。完整 API 契约见 [HTTP REST 对接指南](integrations/apis/http-rest.md)。
