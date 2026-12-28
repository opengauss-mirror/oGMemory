# Milvus Vector Index Integration

[Integrations Hub](../README.md) · English | [中文](milvus.md)

Milvus integrates through the `VectorIndex` provider factory alongside openGauss and Chroma. `vector_db.type` selects the vector index backend while canonical memory bodies, sessions, and outbox events remain managed by the configured `storage` backend (SQL or AGFS).

## 1. Installation & Configuration

Install the optional Milvus extra in the oGMemory environment:

```bash
uv sync --extra milvus
# or: python -m pip install -e '.[milvus]'
```

Update the `vector_db` section in `config/ogmem.yaml` (see `config/ogmem.reference.yaml`):

```yaml
vector_db:
  type: milvus
  dimension: 1024  # Must match your embedding model output dimension
  milvus_uri: http://127.0.0.1:19530
  milvus_collection: contextengine
  milvus_db_name: default
  milvus_timeout: 30
```

Supply credentials via `MILVUS_TOKEN` rather than committing tokens to YAML. The target database must already exist; missing collections and indexes are created on startup (HNSW / COSINE). `account_id` is the Partition Key and the collection enables `partitionkey.isolation`. Startup validates these properties, field types, vector dimensions, and VARCHAR byte capacities. Deploy tenant isolation with a collection matching this schema and rebuild its index from canonical memory text.

The local, headless, and Docker CLI onboarding flows all support `--vector-db milvus`:

```bash
ogmem onboard --mode docker --vector-db milvus \
  --milvus-uri http://host.docker.internal:19530 --milvus-collection contextengine
```

| YAML Key | Environment Variable | Default |
| --- | --- | --- |
| `vector_db.type` | `VECTOR_DB_TYPE` | `chroma` |
| `vector_db.dimension` | `VECTOR_DB_DIMENSION` | `1024` |
| `vector_db.milvus_uri` | `MILVUS_URI` | `http://localhost:19530` |
| `vector_db.milvus_collection` | `MILVUS_COLLECTION` | `contextengine` |
| `vector_db.milvus_db_name` | `MILVUS_DB_NAME` | `default` |
| `vector_db.milvus_timeout` | `MILVUS_TIMEOUT` | `30` s |
| `vector_db.milvus_token` | `MILVUS_TOKEN` | Empty |

Explicit YAML values override environment variables. Switching vector backends does not auto-migrate existing Chroma indexes; rebuild indexes for existing memories.

## 2. Docker & Operational Preflight

- Docker quickstart supports openGauss alongside an external Milvus service (building via `docker/Dockerfile.standalone` or reusing `OGMEM_IMAGE`). Switching backends or collections requires a fresh instance and index rebuild.
- Before replacing an existing container, Docker quickstart validates schema/index readiness plus write, readback, search, and delete permissions using an isolated UUID probe account (preserving existing containers if preflight fails). `/api/v1/health` runs bounded Milvus read checks and returns `503` on disconnect or revoked permissions (`200` on recovery).
- When Docker HTTP proxies are active, preflight and runtime containers automatically add the Milvus host to `no_grpc_proxy` (since gRPC ignores wildcard `no_proxy=*`). Override with `MILVUS_NO_GRPC_PROXY` (or set to `""` to keep proxying).
- Service readiness waits default to 360 s (connect ≤ 3 s, request ≤ 10 s), tunable via `OGMEM_DEPLOY_WAIT_SECONDS` (`1–86400` s).
- Standard HTTPS certificate verification remains enabled during dependency installs; configure trusted CAs for private package mirrors.
- Inside containers, `127.0.0.1` refers to the container itself—use a routable hostname or service name for external Milvus.

## 3. Behavior & Version Compatibility

- Supports idempotent upserts, vector search, child-node search, embedding reuse, direct reads, and tenant/owner-scoped deletions.
- Tenant, owner, URI, level, directory, and resource-type predicates are filtered inside Milvus before top-k ranking.
- Vector searches carry one `account_id` equality predicate and the authorized `owner_space` for ordinary users. The Partition Key selects a partition, HNSW Partition Key Isolation selects its index, and scalar predicates enforce tenant and owner scope. See the [Milvus 2.6 Partition Key documentation](https://milvus.io/docs/v2.6.x/use-partition-key.md).
- Reads use Strong consistency with timed queries and primary-key cursor pagination (avoiding SDK `QueryIterator` untimed init RPCs and offset caps), with startup index recovery and concurrent creation safety.
- Ensures scalar `AUTOINDEX` on `account_id`, `owner_space`, `level`, `parent_uri`, and `uri` without dropping existing scalar indexes.
- Validates `FLOAT32` embeddings as finite and non-zero (rejecting squared-norm overflow or subnormal vectors), checks UTF-8 byte limits, and splits large bodies across 5 VARCHAR columns to cover the 256 KiB Skill limit without silent truncation.
- **Version requirements**: Requires Milvus 2.6.x and `pymilvus >=2.6.17,<2.7` (verified on Milvus 2.6.13 + pymilvus 2.6.17, ARM64 Standalone). Stop older server/worker processes before rolling out upgrades. Startup requires schema/index privileges; writes require server timestamp allocation privileges.
- **Logical IDs & versioned physical primary keys**: Stores original IDs in nullable `logical_id` with versioned physical primary keys so reads always serve the latest visible version and tombstones block stale delayed writes. Rolling back to older versions requires rebuilding a separate legacy-format index from canonical memory text.

### Tenant Scope and Deletion

Pass the authenticated tenant identity to ID reads, deletion, and version resolution:

```python
filters = {"account_id": "acme", "owner_space": "user:alice"}
hits = index.search_by_vector(query_vector, filters, top_k=10)
record = index.get_record(record_id, account_id="acme")
index.delete([record_id], account_id="acme")
```

`get_record`, `count`, and `iter_records` can inherit the current tenant scope, including visible owners for ordinary users. Offline administration can use `count(management=True)` or `iter_records(management=True)` to inventory a collection; an existing tenant scope still limits the operation.

Versioned primary keys include tenant identity. Version resolution and cleanup route by tenant; record and range tombstones retain `account_id`, and owner cleanup retains its owner. Ordinary deletion suppresses delayed writes through tombstones. Tenant purge holds an exclusive account fence, waits for in-flight work, calls `purge_account_data(account_id)` to remove records and tombstones, and saves its receipt.

## 4. Automated Tests

- Unit tests: `pytest tests/unit/providers/test_milvus_adapter.py -q`
- Live Milvus integration tests: set `OGMEM_TEST_MILVUS_URI` and run `pytest tests/integration/test_milvus_vector_index.py -q` (creates and cleans up isolated UUID collections covering tenant isolation, pagination, scoped deletion, index recovery, and concurrent startup).
