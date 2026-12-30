# oGMemory Configuration Reference

English | [中文](OGMEMORY_ENV.md)

> oGMemory uses a unified **YAML configuration file** with `OGMEM_`-prefixed environment variables (`OPENAI_`-prefixed variables are not read). See the fully commented reference template in [`config/ogmem.reference.yaml`](../config/ogmem.reference.yaml).

---

## Configuration Loading & Precedence

### Config File Discovery Order

When running from source or inside a container, oGMemory locates its configuration file in the following order:

1. Path set in the `OGMEM_CONFIG` environment variable
2. `config/ogmem.yaml` under the repository root
3. `/etc/ogmem/config.yaml` (container default)

If `config/.env` exists under the project root, unset environment variables are loaded automatically on startup. For local development, run `ogmem onboard --mode local` or `ogmem config init` to generate `config/ogmem.yaml`.

### Precedence

```text
YAML file value  >  Environment variable  >  Code default
```

- Any key omitted or set to `null` in YAML falls back to its environment variable, then to the code default.
- Configuration is cached as a process-wide singleton; restart the service processes after changing YAML or environment variables (except hot-reloadable Scene options updated via the management API).
- Launchers may pass JSON via `OGMEM_MODEL_CONFIG_OVERRIDES` to override basic `llm` / `embedding` model fields without logging secrets.

### Optional Python Extras (`pyproject.toml`)

The base install (`pip install -e .`) already includes `psycopg2-binary`, `pyagfs`, `openai`, `flask`, `gunicorn`, and `mcp`. Install optional extras according to your deployment:

| Extra | Use Case | Key Dependencies |
| --- | --- | --- |
| `opengauss` | openGauss / PostgreSQL SQL storage & vector index (compatibility alias; `psycopg2-binary` is already in core deps) | — |
| `chroma` | Local persistent vector store (ChromaDB) | `chromadb` |
| `milvus` | External Milvus 2.6 vector store | `pymilvus` |
| `bot` | IANA timezone data for memoryBot schedules | `tzdata` |
| `deterministic` | Deterministic extraction engine (spaCy NER + rules) | `spacy` |
| `deepagents` | LangChain Deep Agents in-process middleware | `deepagents` |
| `sentence-transformers` | Local Sentence-Transformers embeddings (`embedding.st_model`) | `sentence-transformers` |
| `cv` | Local high-accuracy face/object detection backend | `insightface`, `onnxruntime` |
| `asr` | Speech ASR, diarization, and speaker embeddings (includes PyTorch) | `faster-whisper`, `pyannote.audio`, `speechbrain`, `torch`, `torchaudio` |
| `m3-budget` | Local tokenizer accounting for M3 bounded QA context | `tokenizers` |
| `e2e` | End-to-end evaluation plotting and metrics | `matplotlib`, `numpy` |
| `dev` | Unit tests, linting, type checking, and local `cv_service` | `pytest`, `ruff`, `mypy`, `opencv-python-headless`, `fastapi`, `uvicorn` |
| `all` | Bundle of `opengauss,chroma,milvus,sentence-transformers,cv,asr` | All of the above |

---

## Core YAML Structure Overview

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
  api_key: null                         # Falls back to llm.api_key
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

## Section-by-Section Reference

### LLM (`llm`)

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `llm.provider` | `CONTEXTENGINE_PROVIDER` | `mock` (code) / `openai` (template & Docker) | Provider type: `mock`, `openai`, or `openai-cached` |
| `llm.api_key` | `OGMEM_API_KEY` | None | API key for generative LLM (required for `openai` unless using `api_key_command`) |
| `llm.api_key_command` | `OGMEM_API_KEY_CMD` / `OGMEM_API_KEY_COMMAND` | None | Lazily executes an allowlisted secret helper binary and reads stdout as the API key. Must use an absolute path present in `ALLOWED_SECRET_HELPERS` (empty by default until explicitly audited in code) |
| `llm.base_url` | `OGMEM_BASE_URL` | None | OpenAI-compatible base URL; `/v1` is appended automatically if it does not end in `/v1`–`/v4` |
| `llm.model` | `OGMEM_LLM_MODEL` | `gpt-4o-mini` | Model identifier for extraction, summarization, and classification |
| `llm.temperature` | `LLM_TEMPERATURE` | `0.7` | Sampling temperature |
| `llm.max_tokens` | `LLM_MAX_TOKENS` | `4096` | Maximum output tokens. `fast` mode produces memory cards and a session summary in one call; raise to `8192` (when supported) if long batches truncate |
| `llm.request_timeout_seconds` | `LLM_REQUEST_TIMEOUT_SECONDS` | `120.0` | Per-request LLM timeout in seconds (also inherited by `m3.*_llm`) |
| `llm.json_mode` | `LLM_JSON_MODE` | `false` | Enables JSON-object response mode |
| `llm.is_reasoning_model` | `LLM_IS_REASONING_MODEL` | `null` (auto-detect) | Explicit override for reasoning-model handling |
| `llm.reasoning_effort` | `LLM_REASONING_EFFORT` | None | Reasoning effort knob (e.g. `"none"` for OpenAI GPT-5.1 to disable thinking) |
| `llm.extra_body` | `LLM_EXTRA_BODY` (JSON object) | `{}` | Vendor-specific request body fields, e.g. `thinking: {type: disabled}` (Volcengine Ark / DeepSeek) or `enable_thinking: false` (DashScope Qwen) |

### Decision Model (`decision`)

Extraction tool selection requires valid `decision` configuration and explicit `memory.extraction.decision_tool_selection_enabled` (`OGMEM_EXTRACTION_DECISION_TOOL_SELECTION_ENABLED`, default `false`), independently of retrieval reranking. See [data sent to the provider](integrations/backends/decision-models.md#extraction-modes).

`decision` is explicitly opt-in and independent of `llm` (setting the env var alone does not activate it). Supports Jev-compatible endpoints (TypeSafe, Vercel AI Gateway, or self-hosted Laya). See the [Jev-Compatible Decision Model Reference](integrations/backends/decision-models.md) for protocol, reranking, passage selection and extraction tool selection.

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `decision.provider` | — | None (required) | Must be `jev` |
| `decision.base_url` | — | None (required) | HTTP(S) base URL (redirects are not followed) |
| `decision.model` | — | None (required) | Model identifier (e.g. `typesafe-ai/jev` or self-hosted `multilingual`) |
| `decision.api_key` | `OGMEM_DECISION_API_KEY` | `""` | Separate Bearer token; never inherited from `llm.api_key`. Explicit `""` disables auth |
| `decision.timeout_seconds` | — | `30` | Per-request I/O timeout in seconds |

### Embedding (`embedding`)

Active when `retrieval.mode: default`. May be omitted entirely in `retrieval.mode: vector_free`.

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `embedding.provider` | `EMBEDDING_PROVIDER` | Falls back to `llm.provider` | Optional override: `openai`, `volcengine`, `st`, or `mock` |
| `embedding.model` | `OGMEM_EMBEDDING_MODEL` | `text-embedding-ada-002` | Embedding model name (output dimension must match `vector_db.dimension`) |
| `embedding.base_url` | `OGMEM_EMBEDDING_BASE_URL` | Falls back to `llm.base_url` | Embedding API base URL |
| `embedding.api_key` | `OGMEM_EMBEDDING_API_KEY` | Falls back to `llm.api_key` | Embedding API key |
| `embedding.api_key_command` | `OGMEM_EMBEDDING_API_KEY_CMD` / `OGMEM_EMBEDDING_API_KEY_COMMAND` | Falls back to `llm.api_key` | Lazy secret helper command (must be allowlisted) |
| `embedding.multimodal` | `OGMEM_EMBEDDING_MULTIMODAL` | `false` | Uses `/embeddings/multimodal` (e.g. Volcengine Doubao multimodal embeddings) |
| `embedding.st_model` | `ST_MODEL` | `BAAI/bge-m3` | Local Sentence-Transformers model (requires `.[sentence-transformers]`) |
| `embedding.max_input_chars` | `OGMEM_EMBEDDING_MAX_INPUT_CHARS` | `30000` | Maximum input characters per text sent to the embedder |
| `embedding.batch_size` | `OGMEM_EMBEDDING_BATCH_SIZE` | `2048` | Maximum texts per embedding batch (`1..2048`) |

### Vector Database (`vector_db`)

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `vector_db.type` | `VECTOR_DB_TYPE` | `chroma` (code) / `opengauss` (wizard & production) | `opengauss` (also supports PostgreSQL + pgvector), `chroma`, [`milvus`](integrations/backends/milvus_en.md), or `memory` |
| `vector_db.dialect` | `VECTOR_DB_DIALECT` | Inherited or `opengauss` | SQL vector dialect: `opengauss` or `postgresql` |
| `vector_db.connection_string` | `VECTOR_DB_CONNECTION_STRING` (legacy `OPENGAUSS_CONNECTION_STRING`) | None | libpq DSN for `opengauss` / pgvector |
| `vector_db.dimension` | `VECTOR_DB_DIMENSION` (legacy `OPENGAUSS_DIMENSION`) | `1024` | Vector dimension; must match the embedding model |
| `vector_db.table_name` | `VECTOR_DB_TABLE_NAME` (legacy `OPENGAUSS_TABLE_NAME`) | `vector_index` | SQL vector table name |
| `vector_db.pool_size` | `VECTOR_DB_POOL_SIZE` (legacy `OPENGAUSS_POOL_SIZE`) | `5` | Vector DB connection pool size |
| `vector_db.chroma_persist_dir` | `CHROMA_PERSIST_DIR` | `.chroma_data` (template `.ogmem_data/chroma`) | Local Chroma persistence directory (requires `.[chroma]`) |
| `vector_db.chroma_collection` | `CHROMA_COLLECTION` | `contextengine` | Chroma collection name |
| `vector_db.milvus_uri` | `MILVUS_URI` | `http://localhost:19530` | External Milvus 2.6 URI (requires `.[milvus]`; see [Milvus Integration](integrations/backends/milvus_en.md)) |
| `vector_db.milvus_token` | `MILVUS_TOKEN` | `""` | Milvus auth token; supply via env var instead of committed YAML |
| `vector_db.milvus_collection` | `MILVUS_COLLECTION` | `contextengine` | Milvus collection name |
| `vector_db.milvus_db_name` | `MILVUS_DB_NAME` | `default` | Milvus database name |
| `vector_db.milvus_timeout` | `MILVUS_TIMEOUT` | `30.0` | Milvus RPC timeout in seconds |

### Canonical Storage (`storage`) & openGauss Compatibility

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `storage.backend` | `STORAGE_BACKEND` | `sql` (reference YAML & wizard) / `agfs` (no-config fallback) | Canonical memory store: `sql` or `agfs` |
| `storage.dialect` | `SQL_DIALECT` | [Depends on connection and backend](#sql-dialect-selection) | Set explicitly to `opengauss`, `postgresql`, `mysql` or `auto` |
| `storage.connection_string` | `STORAGE_DB_CONNECTION_STRING` (legacy `SQL_CONNECTION_STRING`) | None | Canonical SQL libpq DSN (can reuse a compatible `vector_db.connection_string` if omitted). Also used by memoryBot for Bot SQL state |
| `storage.pool_size` | `STORAGE_DB_POOL_SIZE` (legacy `SQL_POOL_SIZE`) | `5` | SQL storage connection pool size |
| `storage.trace_max_turn_events` | `OGMEM_TRACE_MAX_TURN_EVENTS` | `128` | Retained trace events per finalized turn (`2..1024`; preserves first + newest) |

#### SQL dialect selection

When the dialect is omitted, the application resolves the connection string, including any fallback from the vector configuration, then applies the first matching rule.

1. MySQL-family URIs select `mysql`.
2. A connection shared with `vector_db.type: opengauss` uses `auto` to identify the engine at startup.
3. With `storage.backend: sql`, `postgres://` and `postgresql://` select `postgresql`. Other connections default to `opengauss`. Set `storage.dialect: postgresql` explicitly for PostgreSQL connections using `host=... dbname=...`.
4. With `storage.backend: agfs`, a separate SQL metadata connection such as the memoryBot state database defaults to `postgresql`.

#### openGauss 7.0.0 Version Matrix & Empty-DB Acceptance

The local wizard connects to an existing A or PG database without creating it or changing its mode. SWE-bench explicitly creates and verifies a temporary PG database. For automated deployments such as container images, run `SHOW sql_compatibility;` on the target database to check its actual mode.

For manual openGauss setup, we recommend UTF8 encoding and PG mode. Set `storage.dialect: opengauss` in the application configuration.

```sql
CREATE DATABASE ogmemory TEMPLATE template0 ENCODING 'UTF8' DBCOMPATIBILITY 'PG';
```

| openGauss Version | First-Time Team Shared Spaces | Native BM25 Inverted Index (`opengauss_native`) |
| --- | --- | --- |
| **7.0.0-RC2** | Supported with `backend: sql`, or SQL control plane + AGFS body (example below) | Rebuild commits carry an instance crash risk; initialization fails fast with a minimum-version error (keep native BM25 disabled) |
| **7.0.0-RC3 / 7.0.0 LTS** | Supported with both storage layouts | Full support for insert, update, scoped rebuild, and post-rebuild search |

**7.0.0-RC2 Team Shared Spaces snippet** (keeps native BM25 off; switch `backend: sql` to store bodies in SQL as well):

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

> `retrieval.mode: vector_free` is mutually exclusive with Team Shared Spaces. On RC3 / 7.0.0 LTS, enable `opengauss_native` as shown under **Retrieval** below.

**Empty-DB acceptance commands** (run against a dedicated empty PG/UTF8 database and writable HTTP AGFS instance; tests initialize tables and clean up test records):

```bash
# 1. Shared Spaces empty-DB acceptance (RC2 / RC3 / 7.0.0 LTS)
export OGMEM_SPACE_TEST_DSN='host=127.0.0.1 port=5432 dbname=ogmemory_test user=gaussdb password=CHANGE_ME'
export TEST_OPENGAUSS_CONNECTION_STRING="$OGMEM_SPACE_TEST_DSN"
export OGMEM_SPACE_TEST_CONFIG='/tmp/ogmemory-space-test.json'
printf '%s\n' '{"agfs_url":"http://127.0.0.1:1833","agfs_mount_prefix":"/local"}' > "$OGMEM_SPACE_TEST_CONFIG"
python -m pytest -q -s \
  tests/integration/test_shared_space_lifecycle.py \
  tests/integration/test_space_control_plane.py \
  tests/integration/test_space_job_review.py \
  tests/integration/test_space_queue_compat.py

# 2. Native BM25 acceptance (RC3 / 7.0.0 LTS; RC2 returns the expected minimum-version error while remaining healthy)
python -m pytest -q -s tests/integration/test_native_sql_lexical_index.py
```

### AGFS & CacheFS (`agfs`)

Used when `storage.backend: agfs`:

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `agfs.transport` | `AGFS_TRANSPORT` | `http` | `http` (HTTP client to standalone AGFS server) or `native` (in-process `libagfsbinding.so`) |
| `agfs.base_url` | `AGFS_BASE_URL` | `http://127.0.0.1:1833` | AGFS HTTP endpoint |
| `agfs.mount_prefix` | `AGFS_MOUNT_PREFIX` | `/local` (template `/local/plugin`) | AGFS mount prefix |
| `agfs.native_library` | `AGFS_NATIVE_LIBRARY` | `/opt/agfs/libagfsbinding.so` | Shared library path for `native` transport |
| `agfs.native_config` | `AGFS_NATIVE_CONFIG` | `/opt/agfs/config.yaml` | AGFS mount config file for `native` transport |
| `pathlock.backend` | `OGMEM_PATHLOCK_BACKEND` | `filesystem` | AGFS resource mutation lock backend: only `cache` enables `cache_runtime` PathLock (requires matching AGFS `pathlock.backend: cache`); all other values keep filesystem locks |

> **Where AGFS CacheFS is configured:**  
> AGFS read caching (`cache` + `cachefs`, powered by the Go `cache_runtime` with built-in `redis` or C ABI v1 `dynamic` adapters) is disabled by default and **configured in AGFS's own server config [`config/agfs/config.reference.yaml`](../config/agfs/config.reference.yaml), NOT in Python `ogmem.yaml`**. CacheFS requires a single AGFS writer per backend mount (`localfs`, `s3fs`, or SQLite `sqlfs`), automatically bypasses locks/leases/active write handles, rotates mount epochs on restart or failover recovery, and exposes stats at `GET http://<agfs>:1833/api/v1/cachefs/stats`. See [Redis & DynamicProvider (CacheFS) Integration](integrations/backends/cachefs-redis_en.md) and [Storage, CacheRuntime & Migration Architecture (ZH)](architecture/storage-and-cache.md).

### Retrieval (`retrieval`)

Configured on the server and shared by HTTP, MCP, and all Agent adapters:

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `retrieval.mode` | `OGMEM_RETRIEVAL_MODE` | `default` | `default` (vectors + optional inverted index) or `vector_free` (requires `storage.backend: agfs`; skips embedding/vector DB; requires disabling shared spaces, code retrieval, Scene, and skill sedimentation) |
| `retrieval.expand_hierarchy` | `OGMEM_RETRIEVAL_EXPAND_HIERARCHY` | `true` | Enables L0/L1 → L2 hierarchical expansion; set `false` for direct L2 search |
| `retrieval.hybrid_enabled` | `OGMEM_RETRIEVAL_HYBRID_ENABLED` | `false` | In `default` mode, fuses vector + inverted index via weighted RRF; keep `false` in `vector_free` |
| `retrieval.inverted_index.provider` | `OGMEM_RETRIEVAL_INVERTED_INDEX_PROVIDER` | Mode-derived | `none`, `sqlite_fts`, or `opengauss_native`. When explicitly set, lexical indexing runs on writes regardless of `hybrid_enabled` |
| `retrieval.inverted_index.options.path` | — | None | Required for `default` + `sqlite_fts`: shared persistent SQLite file readable/writable by API and index workers |
| `retrieval.inverted_index.options.connection_string` | — | Falls back to `vector_db` / `storage` DSN | Target openGauss RC3 / 7.0.0 LTS connection for `opengauss_native` |
| `retrieval.inverted_index.options.table_name` | — | `lexical_index_opengauss_native` | Native BM25 table name |
| `retrieval.agfs_fts_ranker` | `OGMEM_RETRIEVAL_AGFS_FTS_RANKER` | `literal` | `vector_free` + `sqlite_fts` only: `literal` or `sqlite_bm25` |
| `retrieval.decision_rerank_enabled` | `OGMEM_RETRIEVAL_DECISION_RERANK_ENABLED` | `false` | Enables Jev decision reranking over ACL-hydrated ordinary memories (requires valid `decision` block) |
| `retrieval.passage_selection_enabled` | `OGMEM_RETRIEVAL_PASSAGE_SELECTION_ENABLED` | `false` | Select source spans in Compose independently of reranking. Requires valid `decision` and either `jev-1.14.0` or `typesafe-ai/jev-1.14.0`. |
| `retrieval.vector_top_k` / `lexical_top_k` | `OGMEM_RETRIEVAL_VECTOR_TOP_K` / `LEXICAL_TOP_K` | `100` / `50` | Per-branch candidate limits |
| `retrieval.rrf_k` / `semantic_weight` / `lexical_weight` | `OGMEM_RETRIEVAL_RRF_K` / `SEMANTIC_WEIGHT` / `LEXICAL_WEIGHT` | `60` / `1.0` / `1.0` | Weighted RRF smoothing constant and branch weights |
| `retrieval.max_top_k` / `default_top_k` / `global_search_topk` | `OGMEM_RETRIEVAL_MAX_TOP_K` / `DEFAULT_TOP_K` / `GLOBAL_SEARCH_TOPK` | `50` / `10` / `30` | Query `top_k` ceiling, default, and global seed limit |
| `retrieval.backfill_page_size` | `OGMEM_RETRIEVAL_BACKFILL_PAGE_SIZE` | `500` | Lexical backfill batch size (`1..10000`) |

**Common retrieval snippets:**

```yaml
# 1) Default + Hybrid openGauss Native BM25 (recommended on RC3 / 7.0.0 LTS)
retrieval:
  mode: default
  hybrid_enabled: true
  inverted_index:
    provider: opengauss_native
    options:
      table_name: lexical_index_opengauss_native

# 2) Default + Persistent SQLite FTS5 Hybrid
retrieval:
  mode: default
  hybrid_enabled: true
  inverted_index:
    provider: sqlite_fts
    options:
      path: /data/ogmemory/lexical.db

# 3) AGFS Vector-Free + In-Process SQLite FTS5 (no embedding / vector_db needed)
retrieval:
  mode: vector_free
  hybrid_enabled: false
  inverted_index:
    provider: sqlite_fts
  agfs_fts_ranker: literal
```

### Service, Index, Identity, Auth, Sharing & Cache

| Section | YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- | --- |
| `service` | `service.http_port` | `OGMEM_HTTP_PORT` | `8090` | HTTP API & Memory Viewer listen port |
| `service` | `service.workers` / `service.threads` | `OGMEM_WORKERS` / `OGMEM_THREADS` | `2` / `2` | Gunicorn worker processes and threads per worker |
| `service` | `service.http_ip_allowlist` | `OG_HTTP_IP_ALLOWLIST` | `[]` | Allowed client IPs/CIDRs (comma-separated) |
| `service` | `service.http_ip_allowlist_trust_proxy` | `OG_HTTP_IP_ALLOWLIST_TRUST_PROXY` | `false` | Trust reverse-proxy forwarding headers |
| `service` | `service.http_trusted_proxies` | `OG_HTTP_TRUSTED_PROXIES` | `[]` | Proxy IPs/CIDRs trusted for `X-Forwarded-For` / `X-Real-IP` |
| `index` | `index.interval` / `index.workers` | `INDEX_INTERVAL` / `INDEX_WORKERS` | `30` (template `15`) / `1` | Async index worker polling interval (seconds) and worker count |
| `paths` | `paths.data_root` | — | `.ogmem_data` | Local runtime data root (`chroma/`, `agfs/`, `logs/`) |
| `identity` | `identity.account_id` / `user_id` / `agent_id` | `OG_ACCOUNT_ID` / `OG_USER_ID` / `OG_AGENT_ID` | `acct-demo` / `u-alice` / `main` | Default tenant/user/agent when role control is disabled |
| `auth` | `auth.role_control_enabled` | `OG_ROLE_CONTROL_ENABLED` | `false` | Enables multi-tenant RBAC (required for production, Shared Spaces, and memoryBot) |
| `auth` | `auth.root_api_key` | `OG_ROOT_API_KEY` | None | Deployment-wide ROOT key |
| `auth` | `auth.admin_api_keys` | `OG_ADMIN_API_KEYS` | `[]` | Per-account admin keys (`account_id:secret`) |
| `sharing` | `sharing.agent_shared_mode` | `OG_AGENT_SHARED_MODE` | `off` | Agent memory sharing mode: `off` or `user` |
| `sharing` | `sharing.agent_shared_list` | `OG_AGENT_SHARED_LIST` | `[]` | Shared agent IDs |
| `shared_spaces` | `shared_spaces.enabled` | `OGMEM_SHARED_SPACES_ENABLED` | `false` | Enables Team Shared Spaces (requires `role_control_enabled`, privileged keys, and `storage.connection_string`; set a shared `OGMEM_SPACE_CURSOR_SECRET` across replicas) |
| `cache` | `cache.enabled` / `cache.max_size` | `OGMEM_CACHE_ENABLED` / `OGMEM_CACHE_MAX_SIZE` | `true` / `1000` | In-process embedder/LLM cache switch and max entries |

### Knowledge Base (`knowledge_base`)

`knowledge_base.mode` selects one backend for both document resource writes and search (restart after changes):

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `knowledge_base.mode` | `OGMEM_KNOWLEDGE_BASE_MODE` | `local` | `local` or `external`. **Note: in the current release, `local` mode document APIs return HTTP 503**; use `external` for document management and search |
| `knowledge_base.external.provider` | `OGMEM_KNOWLEDGE_BASE_EXTERNAL_PROVIDER` | None | External provider (currently `ragflow`) |
| `knowledge_base.external.base_url` | `OGMEM_KNOWLEDGE_BASE_EXTERNAL_BASE_URL` | None | External HTTP(S) base URL without credentials, query, or fragment |
| `knowledge_base.external.request_timeout_seconds` | `OGMEM_KNOWLEDGE_BASE_EXTERNAL_REQUEST_TIMEOUT_SECONDS` | `10.0` | Positive HTTP request timeout in seconds for external knowledge-base calls |
| `knowledge_base.external.api_key` | `OGMEM_KNOWLEDGE_BASE_EXTERNAL_API_KEY` | None | External provider credential; supply via environment variable |
| `knowledge_base.external.account_namespaces` | `OGMEM_KNOWLEDGE_BASE_EXTERNAL_ACCOUNT_NAMESPACES` | `{}` | One-to-one mapping from account ID to default shared knowledge-base dataset ID (JSON object in env var) |

### MCP Server (`mcp`)

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `mcp.enabled` | `OGMEM_MCP_ENABLED` | `true` | Enables MCP server |
| `mcp.host` / `mcp.port` / `mcp.path` | `OGMEM_MCP_HOST` / `OGMEM_MCP_PORT` / `OGMEM_MCP_PATH` | `127.0.0.1` / `8091` / `/mcp` | Streamable HTTP / SSE bind host, port, and path |
| `mcp.default_toolset` | `OGMEM_MCP_DEFAULT_TOOLSET` | `read-only` | Default exposed toolset (`read-only`, `search-only`, etc.) |
| `mcp.enable_write_tools` | `OGMEM_MCP_ENABLE_WRITE_TOOLS` | `false` | Enables explicit memory write tools (also gates `/api/v1/memories/write`) |
| `mcp.enable_delete_tools` | `OGMEM_MCP_ENABLE_DELETE_TOOLS` | `false` | Enables delete/archive tools |
| `mcp.enable_runtime_tools` | `OGMEM_MCP_ENABLE_RUNTIME_TOOLS` | `false` | Enables session runtime and tool-result recovery tools |
| `mcp.enable_diagnostic_tools` | `OGMEM_MCP_ENABLE_DIAGNOSTIC_TOOLS` | `false` | Enables diagnostic/status tools |
| `mcp.enable_code_edit_tools` | `OGMEM_MCP_ENABLE_CODE_EDIT_TOOLS` | `false` | Enables exact code editing tool `ogm_edit_file` |
| `mcp.candidate_search_default_deadline_ms` | `OGMEM_MCP_CANDIDATE_SEARCH_DEFAULT_DEADLINE_MS` | `null` (template recommends `90000`) | Default deadline (ms, `1..360000`) for `candidate_local` code search over MCP; keep below client timeout |
| `mcp.max_request_bytes` / `max_response_chars` | `OGMEM_MCP_MAX_REQUEST_BYTES` / `MAX_RESPONSE_CHARS` | `1048576` / `50000` | Max request size (bytes) and max response length (chars) |
| `mcp.max_sse_connections` / `collection_limit` | `OGMEM_MCP_MAX_SSE_CONNECTIONS` / `COLLECTION_LIMIT` | `64` / `50` | Max concurrent SSE sessions and collection page cap |
| `mcp.allowed_hosts` / `allowed_origins` | `OGMEM_MCP_ALLOWED_HOSTS` / `ALLOWED_ORIGINS` | `["127.0.0.1", "localhost"]` / `[]` | DNS-rebinding Host allowlist and CORS Origin allowlist |

### Memory & Compression (`memory`)

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `memory.extraction.engine` | `OGMEM_EXTRACTION_ENGINE` | `llm` | `llm` or `deterministic` (takes precedence over LLM mode; `deterministic` requires `.[deterministic]` and spaCy models) |
| `memory.extraction.deterministic.spacy_model_en` / `spacy_model_zh` | `OGMEM_DETERMINISTIC_SPACY_MODEL_EN` / `ZH` | `en_core_web_sm` / `zh_core_web_sm` | spaCy models for deterministic extraction |
| `memory.extraction.deterministic.on_model_missing` | `OGMEM_DETERMINISTIC_ON_MODEL_MISSING` | `error` | Missing-model behavior: `error` or `rules_only` |
| `memory.extraction.mode` | `OGMEM_EXTRACTION_MODE` | `fast` (server default) | LLM extraction mode: `fast`, `eager`, or `lazy`. When omitted, configurations enabling `dual_pass_enabled`, `node_processing_enabled`, `source_occurrence_reconciliation_enabled`, or `directory_summary_enabled` stay on `eager` |
| `memory.extraction.card_format_enabled` | `OGMEM_CARD_FORMAT_ENABLED` | `false` | Validates entity/preference Markdown card layout with bounded background recovery |
| `memory.extraction.node_processing_enabled` | `OGMEM_NODE_PROCESSING_ENABLED` | `false` | Enables two-stage topic node processing after `eager` or `lazy` extraction |
| `memory.extraction.dual_pass_enabled` | `OGMEM_DUAL_PASS_ENABLED` | `false` | Runs two native extraction passes per span |
| `memory.extraction.source_occurrence_reconciliation_enabled` | `OGMEM_SOURCE_OCCURRENCE_RECONCILIATION_ENABLED` | `false` | Eager-mode source occurrence reconciliation |
| `memory.extraction.agent_turn_workers` | `OGMEM_AGENT_TURN_WORKERS` | `10` | Active agent extraction batches per scheduler process |
| `memory.after_turn_threshold` | `OGMEM_AFTER_TURN_THRESHOLD` | `400` | Pending token threshold triggering automatic `after_turn` extraction |
| `memory.rolling_compress_enabled` | `OGMEM_ROLLING_COMPRESS_ENABLED` | `true` | Enables Layer 2 rolling session compression |
| `memory.rolling_compress_fallback_enabled` | `OGMEM_ROLLING_COMPRESS_FALLBACK_ENABLED` | `false` | Rule-based fallback when LLM compression is unavailable |
| `memory.compact_prepare_token_ttl` | `OGMEM_COMPACT_PREPARE_TOKEN_TTL` | `300` | One-time `prepare_compaction` token TTL (seconds) |
| `memory.directory_summary_enabled` | `OGMEM_DIRECTORY_SUMMARY_ENABLED` | `false` | Enables bottom-up DAG directory summarization (L1) |
| `memory.summary_max_chars` | `OGMEM_SUMMARY_MAX_CHARS` | `4000` | Max characters for compact summaries |
| `memory.archive_max_count` / `archive_merge_threshold` | `OGMEM_ARCHIVE_MAX_COUNT` / `ARCHIVE_MERGE_THRESHOLD` | `10` / `10` | Target archive count and merge threshold |
| `memory.prefetch_enabled` / `prefetch_top_k` | `OGMEM_PREFETCH_ENABLED` / `PREFETCH_TOP_K` | `false` / `5` | Enables `/api/v1/prefetch` candidate staging and top-K limit |
| `memory.session_state_bridge_enabled` / `session_state_sync_interval_turns` | `OGMEM_SESSION_STATE_BRIDGE_ENABLED` / `SESSION_STATE_SYNC_INTERVAL_TURNS` | `true` / `1` | Syncs durable `SessionState` into `SessionWindowState` and minimum turn interval |
| `memory.topic_detection_enabled` | `OGMEM_TOPIC_DETECTION_ENABLED` | `false` | Experimental topic-boundary detection |
| `memory.compression_quality_enabled` / `compression_quality_persist_metadata` | `OGMEM_COMPRESSION_QUALITY_ENABLED` / `COMPRESSION_QUALITY_PERSIST_METADATA` | `false` / `false` | Computes and persists archive compression quality metrics |

**Extraction mode summary:**
- **`fast` (default)**: One LLM call per batch produces new cards, updates to read cards, and a session summary; server validates operations and existing versions and builds archive summaries locally. Raise `llm.max_tokens` from `4096` to `8192` if long batches truncate.
- **`eager`**: Prefetches relevant memories before single- or dual-pass extraction; supports directory summaries and two-stage node processing.
- **`lazy`**: Reads memories in a bounded native LLM ReAct loop; explicitly enabling extraction tool selection uses JEV to select tools before the loop.

### Tool-Result Externalization & Cache Delay (`tool_result_externalization` / `tool_result_optimization`)

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `tool_result_externalization.enabled` | `OGMEM_TOOL_RESULT_EXTERNALIZATION_ENABLED` | `false` | Externalizes large tool outputs into Artifact Store with compact stubs |
| `tool_result_externalization.first_view_enabled` | `OGMEM_TOOL_RESULT_FIRST_VIEW_ENABLED` | `true` | Replaces qualifying results before first model view on hosts with post-tool/pre-model hooks |
| `tool_result_externalization.semantic_turn_mode` | `OGMEM_TOOL_RESULT_SEMANTIC_TURN_MODE` | `user_message` | Semantic turn boundary (currently only `user_message`) |
| `tool_result_externalization.single_result_chars` | `OGMEM_TOOL_RESULT_SINGLE_CHARS` | `20000` | Character threshold for externalization |
| `tool_result_externalization.synopsis_max_chars` / `stub_summary_turn_chars` | `OGMEM_TOOL_RESULT_SYNOPSIS_MAX_CHARS` / `STUB_SUMMARY_TURN_CHARS` | `2000` / `12000` | Per-stub synopsis cap and combined per-turn stub budget |
| `tool_result_externalization.write_timeout_ms` / `retry_attempts` | `OGMEM_TOOL_RESULT_WRITE_TIMEOUT_MS` / `RETRY_ATTEMPTS` | `3000` / `2` | Artifact write timeout and retry budget |
| `tool_result_externalization.search_*` | `OGMEM_TOOL_RESULT_SEARCH_*` | `16384B` / `1024B` / `5` / `20` / `2000ms` | Chunk size, overlap, top-K, max artifacts, and search deadline |
| `tool_result_externalization.read_default_bytes` / `artifact_temp_grace_seconds` / `http_max_response_chars` | `OGMEM_TOOL_RESULT_READ_DEFAULT_BYTES` / `TEMP_GRACE_SECONDS` / `HTTP_MAX_RESPONSE_CHARS` | `32768` / `600` / `100000` | Default read slice, temporary artifact grace window, and HTTP cap |
| `tool_result_optimization.cache_delay.enabled` | `OGMEM_TOOL_RESULT_CACHE_DELAY_ENABLED` | `false` | KV-cache-friendly delayed externalization (requires externalization enabled) |
| `tool_result_optimization.cache_delay.delayed_result_chars` / `idle_ttl_seconds` / `cache_hit_price_ratio` | `OGMEM_TOOL_RESULT_CACHE_DELAY_*` | `2000` / `300` / `0.1` | Delay char threshold (`2 <= v < single_result_chars`), idle TTL, and hit cost ratio |

### Code Memory & Tool Output Filtering (`features`)

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `features.code_resources_enabled` / `code_resources_max_files` | `OGMEM_CODE_RESOURCES_ENABLED` / `MAX_FILES` | `false` / `5000` | Enables code resources and max indexed files per workspace (`<= 100000`) |
| `features.code_workspace_allowed_roots` | `OGMEM_CODE_WORKSPACE_ALLOWED_ROOTS` | `[]` | Allowed server-local workspace roots (**empty fails closed; never use `/`**) |
| `features.code_sync_enabled` | `OGMEM_CODE_SYNC_ENABLED` | `false` | Enables workspace sync (requires `code_resources_enabled: true`) |
| `features.code_sync_default_trigger_mode` / `default_wait_mode` | `OGMEM_CODE_SYNC_DEFAULT_TRIGGER_MODE` / `WAIT_MODE` | `hybrid` / `accepted` | Trigger mode (`hybrid`/`manual`/`external_event`) and wait mode (`accepted`/`filesystem_complete`/`index_visible`) |
| `features.code_sync_{reconcile,watch,run_timeout,failure_backoff,debounce}_seconds` / `max_pending_roots` | `OGMEM_CODE_SYNC_*` | `300` / `5` / `60` / `30` / `2` / `100` | Reconcile, watch, timeout, backoff, debounce, and queue limits |
| `features.code_retrieval_enabled` | `OGMEM_CODE_RETRIEVAL_ENABLED` | `false` | Enables 4-way fused code search |
| `features.code_retrieval.mode` | `OGMEM_CODE_RETRIEVAL_MODE` | `full` | Process-static mode (restart required): `full` (persisted code index) or `candidate_local` (request-local discovery & embedding over one registered root) |
| `features.code_retrieval_{semantic,bm25,symbolic,graph}_enabled` | `OGMEM_CODE_RETRIEVAL_*_ENABLED` | All `true` | Per-route switches |
| `features.code_retrieval.fusion_mode` / `*_weight` | `OGMEM_CODE_RETRIEVAL_FUSION_MODE` / `*_WEIGHT` | `weighted_rrf` / `0.33, 0.17, 0.17, 0.33` | Fusion mode (`weighted_rrf`/`weighted_sum`/`sum`) and route weights |
| `features.code_retrieval.{candidate_limit,result_limit,snippet_chars,batch_chars,graph_neighbor_limit,route_deadline_ms}` | `OGMEM_CODE_RETRIEVAL_*` | `50` / `5` / `1200` / `8000` / `24` / `500` | Retrieval, snippet, batch, graph, and route-deadline budgets |
| `features.code_retrieval.candidate_*` | `OGMEM_CODE_RETRIEVAL_CANDIDATE_*` | See reference YAML | Hard ceilings for `candidate_local`: discovery pool `300`, files `80`, snippets `500`, semantic `16`, stage/request deadlines `15s / 330s / 360s` |
| `features.tool_output_filter.enabled` | `OGMEM_TOOL_OUTPUT_FILTER_ENABLED` | `false` | Enables adaptive `Read` / `Bash` tool-output filtering |
| `features.tool_output_filter.{read_enabled,bash_enabled,adaptive_enabled}` | `OGMEM_TOOL_OUTPUT_FILTER_*` | All `true` | Per-tool and adaptive trimming flags |
| `features.tool_output_filter.{read_min_chars,read_max_lines,bash_min_chars,bash_min_lines,test_max_lines,diff_max_lines,error_max_lines,generic_max_lines,output_max_chars,recovery_max_chars}` | `OGMEM_TOOL_OUTPUT_FILTER_*` | `8000/60/8000/100/120/100/100/80/50000/50000` | Trigger thresholds, category line caps, and char caps |

### Skill Sedimentation & Agent Memory (`skills.sedimentation` / `agent_memory`)

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `skills.sedimentation.enabled` | `OGMEM_SKILL_SEDIMENTATION_ENABLED` | `false` | Automatic skill sedimentation from finalized traces (SQL supports multi-instance coordination; AGFS requires `service.workers: 1`; trace hooks must set `OGMEM_TRACE_CAPTURE_CONTENT=1`) |
| `skills.sedimentation.worked_examples_enabled` | `OGMEM_SKILL_WORKED_EXAMPLES_ENABLED` | `false` | Builds structured Example IR from the first successful trace and renders it into `SKILL.md` |
| `skills.sedimentation.min_evidence_turns` / `min_distinct_sessions` | `OGMEM_SKILL_MIN_EVIDENCE_TURNS` / `MIN_DISTINCT_SESSIONS` | `1` / `1` | Minimum evidence turns and distinct sessions |
| `skills.sedimentation.{turn_score,publish_score,semantic_update,semantic_hold}_threshold` | `OGMEM_SKILL_*_THRESHOLD` | `0.85` / `0.90` / `0.92` / `0.80` | Quality, publish, and semantic merge/hold thresholds |
| `skills.sedimentation.{scan_interval,lease,retry_base,retry_cap}_seconds` / `max_attempts` / `batch_size` / `account_workers` | `OGMEM_SKILL_*` | `60` / `300` / `30` / `3600` / `5` / `20` / `2` | Worker scan interval, lease (`>= 180s` when enabled), retry backoff, and concurrency |
| `skills.sedimentation.{reviewer_provider,reviewer_model,sync_target}` | `OGMEM_SKILL_*` | None | Optional reviewer model override and local Agent Skills sync directory (e.g. `~/.agents/skills`) |
| `memory_evolution.feedback_observation_enabled` | `OGMEM_FEEDBACK_OBSERVATION_ENABLED` | `false` | SQL recall feedback observation and assessment ingestion |
| `memory_evolution.utility_reranking_enabled` | `OGMEM_UTILITY_RERANKING_ENABLED` | `false` | Experience utility reranking (reserved) |
| `memory_evolution.step_hints_enabled` | `OGMEM_STEP_HINTS_ENABLED` | `false` | Step hints (reserved) |
| `memory_evolution.memory_confidence_enabled` | `OGMEM_MEMORY_CONFIDENCE_ENABLED` | `false` | Correctness confidence (reserved) |
| `memory_evolution.content_revision_enabled` | `OGMEM_CONTENT_REVISION_ENABLED` | `false` | Content revision (reserved) |
| `agent_memory.enabled` | `OGMEM_AGENT_MEMORY_ENABLED` | `false` | Learns agent-scoped Tools and Experiences from finalized traces |

### Scene Runtime & Semantic Context Graph (`scene` / `graph`)

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `scene.enabled` | `OGMEM_SCENE_ENABLED` | `false` | Enables scenario memory runtime (requires SQL `ContextFS`; see [Scene Memory](features_en.md#scene-memory)) |
| `scene.generation_enabled` / `retrieval_enabled` | `OGMEM_SCENE_GENERATION_ENABLED` / `RETRIEVAL_ENABLED` | `true` / `true` | Background scene clustering and retrieval augmentation switches |
| `scene.options` | — | `{}` | Hot-reloadable per-owner options (`analysis_trigger_tokens`, `max_pending_nodes`, `max_llm_calls_per_batch`, `lexical_enabled`) |
| `graph.backend` | `GRAPH_BACKEND` | `none` | `none` or `sql` (requires `storage.backend: sql`; builds ContextNode semantic relation graph + L3 descriptors) |
| `graph.enable_expansion` / `supplement_enabled` | `ENABLE_GRAPH_EXPANSION` / `GRAPH_SUPPLEMENT_ENABLED` | `true` / `true` | Native 1-hop and compose 2-hop graph supplementation (zero retrieval-time LLM) |
| `graph.expand_top_k` / `expand_limit` | `GRAPH_EXPAND_TOP_K` / `GRAPH_EXPAND_LIMIT` | `5` / `3` | Anchors (`1..5`) and outgoing edges per anchor (`1..3`) |
| `graph.min_weight` / `edge_similarity_threshold` | `GRAPH_MIN_WEIGHT` / `GRAPH_EDGE_SIMILARITY_THRESHOLD` | `0.0` / `0.35` | Minimum edge weight and cosine threshold |
| `graph.edge_embedding_profile` / `projection_representation` | `GRAPH_EDGE_EMBEDDING_PROFILE` / `GRAPH_PROJECTION_REPRESENTATION` | `shared-node-embedding-v1` / `relation-target-v2` | Edge embedding profile and representation (`relation-target-factorized-full-v1` also supported) |

### memoryBot (`bot`)

memoryBot supports **both `storage.backend: sql` and `storage.backend: agfs` + vector databases (openGauss / Chroma / Milvus)**:
- **Bot operational state** (sessions, task queue, leases, steps, SSE events, schedules, forget records) always lives in the SQL database configured by `storage.connection_string`;
- **Uploaded sources & generated artifacts** always go through the AGFS HTTP endpoint in `bot.files` (even when core memory uses native AGFS);
- Prerequisites: `auth.role_control_enabled: true` with admin keys configured, plus `pip install -e ".[bot]"` for IANA timezones.

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `bot.enabled` | `OGMEM_BOT_ENABLED` | `false` | Enables memoryBot HTTP routes, background worker, and `/memory-viewer/#bot` UI |
| `bot.pool_size` | — | `10` | Bot SQL connection pool size |
| `bot.worker_concurrency` / `cluster_concurrency` / `tenant_concurrency` | — | `4` / `16` / `8` | Per-worker, cluster-wide, and per-tenant concurrency limits |
| `bot.max_pending` / `max_user_pending` | — | `10000` / `200` | Global and per-user queued task ceilings |
| `bot.lease_seconds` / `renew_seconds` / `poll_seconds` | — | `30` / `10` / `1` | Task lease duration, renewal interval (`< lease_seconds`), and poll period |
| `bot.max_model_calls` / `handbook_max_model_calls_per_file` / `max_tool_calls` | — | `8` / `8` / `12` | Per-task model call, handbook per-file model call, and tool call budgets |
| `bot.max_input_tokens` / `max_output_tokens` | — | `60000` / `8000` | Per-turn model token caps |
| `bot.task_timeout_seconds` / `file_timeout_seconds` / `http_timeout_seconds` | — | `120` / `900` / `30` | Chat task, file/handbook task, and outbound HTTP timeouts (seconds) |
| `bot.max_file_bytes` | — | `52428800` (50 MiB) | Max uploaded file size (hard ceiling 50 MiB) |
| `bot.event_retention_days` / `retention_days` | — | `7` / `90` | SSE event and historical record retention (days) |
| `bot.allowed_web_hosts` | — | `[]` | Public web hostname allowlist for URL ingestion |
| `bot.files.backend` / `base_url` / `mount_prefix` | — | `agfs` / `http://127.0.0.1:1833` / `/memorybot` | Shared file gateway settings (`backend` must be `agfs`; `mount_prefix` must be absolute) |

### Multimodal M3 Long-Video Pipeline (`m3`)

Configures the M3 episodic-memory and QA pipeline. Unset model keys inherit from top-level `llm` / `embedding`, and `m3.vector_index` inherits `vector_db.connection_string` directly (there is no separate `m3.vector_index.connection_string` key):

| YAML Path | Default | Description |
| --- | --- | --- |
| `m3.embedding.{provider,model,base_url,api_key,dimension}` | `openai` / `BAAI/bge-large-zh-v1.5` / inherited / `1024` | Embedding override for M3 episodic retrieval |
| `m3.vector_index.backend` | `opengauss` | Recommended production target `opengauss`; `pgvector` alias available for single-DB PostgreSQL dev |
| `m3.vector_index.table_name` / `pool_size` | `m3_episodic_vectors` / `5` | Dedicated HNSW vector table and pool size |
| `m3.episodic_llm` / `m3.qa_llm` / `m3.judge_llm` | Inherited from `llm` | Per-stage overrides for multimodal extraction, ReAct QA, judge, and `request_timeout_seconds` |
| `m3.qa_context.enabled` | `false` | Enables 3-layer bounded QA context control (`context_window`, `max_input_tokens`, `max_top_k`, `max_neighbor_clips`, optional `.[m3-budget]` local tokenizer) |

### Billing & Credits Metering (`billing`)

Billing is disabled by default. Set `auth.role_control_enabled: true` when enabling billing. Configuration precedence is **YAML > environment variable (`OGMEM_BILLING_*`) > default**. See [Billing & Quotas](features_en.md#billing--quotas-memory-credits):

| YAML Path | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `billing.enabled` | `OGMEM_BILLING_ENABLED` | `false` | Enables dual-ledger Memory Credits metering, `QuotaGuard`, `/api/v1/billing/*` and scoped billing exports. The environment variable applies when the YAML field is omitted. |
| `billing.storage_backend` | `OGMEM_BILLING_STORAGE_BACKEND` | `auto` | Billing ledger backend. `auto` selects SQL for pure openGauss/PostgreSQL storage and AGFS LocalFS otherwise. |
| `billing.rate_card_path` | `OGMEM_BILLING_RATE_CARD_PATH` | `billing/billing.policy.yaml` | Declarative billing policy for metering units, capability labels, and initial plans. Legacy rate cards are supported. |
| `billing.flush_interval_ms` / `flush_batch_size` / `queue_max_size` | `OGMEM_BILLING_FLUSH_INTERVAL_MS` / `OGMEM_BILLING_FLUSH_BATCH_SIZE` / `OGMEM_BILLING_QUEUE_MAX_SIZE` | `1000` / `200` / `50000` | Async batch flush cadence (ms), max batch size, and in-memory buffer limit |
| `billing.wal_fallback_dir` | `OGMEM_BILLING_WAL_FALLBACK_DIR` | `./billing_wal` | Local JSONL WAL directory used during store outages (auto-replayed idempotently on recovery) |
| `billing.storage_snapshot_enabled` / `storage_snapshot_interval_sec` | `OGMEM_BILLING_STORAGE_SNAPSHOT_ENABLED` / `OGMEM_BILLING_STORAGE_SNAPSHOT_INTERVAL_SEC` | `true` / `3600` | Hourly long-term storage snapshot metering toggle and interval (seconds) |
| `billing.quota_enforcement_mode` / `quota_cache_ttl_sec` | `OGMEM_BILLING_QUOTA_ENFORCEMENT_MODE` / `OGMEM_BILLING_QUOTA_CACHE_TTL_SEC` | `shadow` / `15` | Quota mode (`shadow` observe-only vs `enforce` degrade/reject) and decision cache TTL |
| `billing.webhook_url` / `webhook_secret` | `OGMEM_BILLING_WEBHOOK_URL` / `OGMEM_BILLING_WEBHOOK_SECRET` | Empty | Optional quota callback URL. Delivery requires the HMAC-SHA256 signing key. |

---

## Parallelism & Reliability Environment Variables

Control concurrency, connection pooling, retry budgets, and bounded degradation under resource or provider rate limits:

| Environment Variable | Default | Scope | Purpose |
| --- | --- | --- | --- |
| `OGMEM_M3_MAX_WORKERS` | `8` | `m3/_parallel.env_max_workers` | Per-clip and per-question thread pool size (drivers, QA, judge) |
| `OGMEM_M3_FACE_WORKERS` | `4` | `m3/_parallel.face_max_workers` | Per-frame face-detection fan-out cap (matches serialized `cv_service`) |
| `OGMEM_GRAPH_POOL_SIZE` | `32` | `m3/load_clips`, `m3/resume` | SQL graph-store pool size (keep ≥ `OGMEM_M3_MAX_WORKERS`) |
| `OGMEM_VECTOR_POOL_SIZE` | `5` (or YAML) | `m3/config.load_m3_runtime_config` | M3 vector-index connection pool size |
| `OGMEM_EMBED_MAX_CONCURRENCY` | `8` | `providers/embedder/openai_embedder` | Caps in-flight concurrent embedding calls |
| `OGMEM_EMBED_RETRIES` / `OGMEM_EMBED_BASE_DELAY` | `2` / `1.0` | Embedder | Jittered backoff retry count and base delay (seconds) for transient errors |
| `OGMEM_EXTRACT_MAX_WORKERS` | `4` | `extraction/tools` | Parallel dual-pass span extraction concurrency |
| `OGMEM_EXTRACT_SPAN_TIMEOUT` | `180` | `extraction/tools` | Wait budget (seconds) for a parallel span batch; resets whenever any span finishes, dropping a stalled outlier only when no span completes for this duration |
| `OGMEM_EXTRACT_SPAN_RETRIES` | `1` | `extraction/tools` | Extra retries before dropping a failing span |
| `OGMEM_LLM_TIMEOUT` | `120` | `providers/llm/openai_llm` | OpenAI-compatible client read/connect timeout (seconds) |
| `OGMEM_ASR_FAIL_RATIO` | `0.15` | `m3/voice_asr`, `m3/pipeline/stages` | Per-video tolerated ASR clip failure ratio |
| `ORTSESSION_INTRA_OP_THREADS` | `8` | `scripts/cv_service` | ONNX Runtime intra-op thread cap (prevents high-core thread thrashing) |
| `OMP_NUM_THREADS` | `8` | Audio/voice runtime | PyTorch / pyannote intra-op thread count |

> **Tuning tips:** When your **Embedding service** is saturated or returning HTTP 429/timeouts, lower `OGMEM_EMBED_MAX_CONCURRENCY` (e.g. `4`). With slow LLM endpoints, raise `OGMEM_EXTRACT_SPAN_TIMEOUT` to `300–600`. Keep `OGMEM_GRAPH_POOL_SIZE >= OGMEM_M3_MAX_WORKERS` to avoid pool starvation.

---

## Launch Examples

### Docker with Mounted YAML (Recommended)

```bash
docker run -d --name ogmemory --network host \
  -v ./ogmemory.yaml:/etc/ogmem/config.yaml \
  ogmemory:latest
```

### Docker with Environment Variables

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

### Minimal Local Direct-SQL Launch

To verify the `storage.backend: sql` path locally with minimal external dependencies:

```bash
pip install -e ".[dev,opengauss]"
cp config/ogmem.reference.yaml config/ogmem.yaml

# Edit storage.connection_string in config/ogmem.yaml (optionally set vector_db.type: memory and llm.provider: mock)
./scripts/start_sql.sh
```

Notes:
- Prepare a reachable [openGauss](OGMEMORY_ENV_en.md#opengauss-700-version-matrix--empty-db-acceptance) or PostgreSQL database first.
- `./scripts/start_sql.sh` loads `config/ogmem.yaml` automatically without extra exported variables.
- For offline smoke testing, set `vector_db.type: memory` and `llm.provider: mock`.

---

## Core HTTP API Endpoint Summary

| Endpoint | Method | Description |
| --- | --- | --- |
| `/api/v1/health` | GET | Service and backend dependency health check |
| `/api/v1/compose` | POST | Retrieve scoped memories and assemble turn context under token budget |
| `/api/v1/prefetch` | POST | Best-effort pre-compose candidate staging into session TopicBuffer |
| `/api/v1/after_turn` | POST | Turn-end buffering, incremental extraction, and async projection |
| `/api/v1/ingest` / `/api/v1/ingest_batch` | POST | Single or batch message ingestion |
| `/api/v1/prepare_compaction` | POST | Pre-compaction extraction returning a single-use `prepareToken` |
| `/api/v1/compact` | POST | Commit/archive session and return compacted context (accepts `prepareToken`) |
| `/api/v1/bootstrap` / `/api/v1/dispose` | POST | Session cold-start and graceful session state persistence/disposal |
| `/api/v1/memories/write` / `/query` / `/read` | POST | Direct memory write (requires `mcp.enable_write_tools`), search, and read |
| `/api/v1/call/wait_until_idle` | POST | Wait for extraction, recovery tasks, Outbox, or Scene queues to settle |
| `/api/v1/knowledge-bases` / `/api/v1/resources/documents` | GET/POST/PUT/PATCH/DELETE | Knowledge-base catalog, member ACLs, and document resource lifecycle |
| `/api/v1/scenes` | GET/POST/PUT/DELETE | Scenario memory query, manual CRUD, hot-reload config, and flush |
| `/api/v1/bot/*` | GET/POST/PATCH | memoryBot sessions, tasks, SSE event stream, files, and schedules |
| `/api/v1/billing/*` | GET | Tenant/member Memory Credits summaries, usage trends, storage snapshots, quota status, and CSV/JSON exports |
| `/api/v1/admin/billing/*` | GET/POST/PUT | ROOT-only dark-ledger cost-margin, rate-card publishing, plans/subscriptions, credit wallet, and rollup reconciliation |
| `/api/v1/admin/*` | GET/POST/PATCH/DELETE | Multi-tenant control plane (accounts, users, roles, and agents) |
| `/memory-viewer/` | GET | Built-in static SPA Memory Viewer (same origin & port as HTTP API) |

> **Operations note:** `prepare_compaction` performs incremental extraction synchronously inside the HTTP worker before returning the token. Configure adequate gateway timeouts and `service.workers` for large sessions, and prefer the two-stage prepare/compact protocol so `compact` avoids repeating extraction. See [HTTP REST Integration](integrations/apis/http-rest_en.md) for full request/response contracts.
