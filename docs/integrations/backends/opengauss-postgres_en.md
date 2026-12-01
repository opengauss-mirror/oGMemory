# openGauss & PostgreSQL Integration Guide

[Integrations Hub](../README.md) · [Databases & Backends](README.md) · English | [中文](opengauss-postgres.md)

Both openGauss (recommended) and PostgreSQL can serve as oGMemory's canonical SQL store, multi-tenant control plane, and vector index. openGauss 7.0.0-RC3 and 7.0.0 LTS additionally provide persistent native BM25 lexical indexing for single-database hybrid retrieval.

---

## 1. Version & Capability Compatibility

| Database Version | Canonical SQL & Control Plane (`storage.backend: sql`) | Vector Index (`vector_db.type: opengauss`) | Native BM25 (`opengauss_native`) | Notes |
| --- | :---: | :---: | :---: | --- |
| **openGauss 7.0.0-RC3 / 7.0.0 LTS** | Supported | Supported (`datavec` HNSW) | Supported | Recommended all-in-one production deployment with hybrid retrieval |
| **openGauss 7.0.0-RC2** | Supported | Supported (`datavec` HNSW) | Not supported | Keep `retrieval.hybrid_enabled: false` and `inverted_index.provider: none` (or `sqlite_fts`); Team Shared Spaces and SQL/AGFS bodies work normally |
| **PostgreSQL 16+ (`pgvector`)** | Supported (`dialect: postgresql`) | Supported (requires `vector` extension) | Not supported | Use `sqlite_fts` for optional lexical search; M3 vector index supports `m3.vector_index.backend: pgvector` |

---

## 2. Install Database Driver

```bash
pip install -e ".[opengauss]"
```

This extra installs the openGauss/PostgreSQL-compatible driver (`psycopg2-binary`). The database user requires table/index creation and `LISTEN/NOTIFY` privileges on the target database.

---

## 3. Configuration Examples

### 3.1 All-in-One openGauss (SQL + Vector + Native BM25 Hybrid)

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

Enable the extension in the target database:

```sql
CREATE EXTENSION IF NOT EXISTS vector;
```

Configure `ogmem.yaml`:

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

### 3.3 Pairing openGauss Vector / Native BM25 with AGFS Bodies

With `storage.backend: agfs`, you can still point `vector_db.type: opengauss` and `retrieval.inverted_index.provider: opengauss_native` to openGauss. If Team Shared Spaces or memoryBot are enabled, supply the SQL control-plane connection via `storage.connection_string`.

---

## 4. Operational Guidelines

- **Embedding Dimension Consistency**: `vector_db.dimension` must exactly match the embedding model output dimension; switching to a model with a different dimension requires a new `table_name` or recreating the vector table.
- **Event-Driven Indexing**: In SQL mode, `IndexService` uses `SQLNotifyListener` (`LISTEN/NOTIFY`) to wake immediately on `outbox_events`, backed by periodic polling.
- **Connection Pools**: Size `storage.pool_size`, `vector_db.pool_size`, and `OGMEM_GRAPH_POOL_SIZE` according to worker and thread concurrency (see [Configuration Reference](../../OGMEMORY_ENV_en.md)).
- **Health Check**: Verify `GET /api/v1/health` reports `ok` for both storage and vector backends. See [Deployment & Operations Hub](../../deployment/README.md) for containerized topologies.
