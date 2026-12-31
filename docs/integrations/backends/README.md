# Databases & External Backends

[Integrations Hub](../README.md) · English | [中文](README_zh.md)

Configure oGMemory with external databases, vector stores, lexical search engines, knowledge bases, distributed caches, and decision model services.

---

## 1. Backend Integration Catalog

| Category | Backend | Guide | Role in oGMemory |
| --- | --- | --- | --- |
| **Relational, Vector & Lexical DB** | **openGauss & PostgreSQL** | [EN](opengauss-postgres_en.md) · [中文](opengauss-postgres.md) | Canonical SQL memory & multi-tenant control plane (`storage.backend: sql`), HNSW vector search (`vector_db.type: opengauss`), and persistent openGauss native BM25 (`retrieval.inverted_index.provider: opengauss_native`) |
| **External Vector DB** | **Milvus 2.6** | [EN](milvus_en.md) · [中文](milvus.md) | Dedicated external vector index (`vector_db.type: milvus`) via `pymilvus` for decoupled vector scaling |
| **Local vector index** | **FAISS** | [EN](faiss_en.md) · [中文](faiss.md) | CPU vector search with SQLite persistence for local and headless deployments |
| **External Knowledge Base** | **RAGFlow** | [EN](ragflow_en.md) · [中文](ragflow.md) | Managed document parsing, chunking, and retrieval (`knowledge_base.mode: external`, `provider: ragflow`) with per-KB datasets and member ACLs |
| **Cache & Distributed Locking** | **Redis, CacheFS & Cache PathLock** | [EN](cachefs-redis_en.md) · [中文](cachefs-redis.md) | Opt-in read caching for single-writer AGFS mounts (Redis / C ABI v1 DynamicProvider) and optional cache-backed PathLock (`pathlock.backend: cache`) with batched lease renewal |
| **Decision Model Service** | **Jev-Compatible Endpoints** | [EN](decision-models.md) · [中文](decision-models_zh.md) | Node reranking, passage selection and extraction tool selection |

---

## 2. Storage × Vector × Lexical Matrix

| Canonical Store (`storage.backend`) | Vector Backend (`vector_db.type`) | Lexical / Inverted Index (`retrieval.inverted_index.provider`) | Typical Usage |
| --- | --- | --- | --- |
| `sql` (`dialect: opengauss`) | `opengauss` (`datavec`) | `opengauss_native` (7.0.0-RC3 / LTS) or `none` (7.0.0-RC2) | Recommended single-database production deployment |
| `sql` (`dialect: postgresql`) | `opengauss` (`pgvector` compatible) or `milvus` | `sqlite_fts` or `none` | PostgreSQL 16+ deployments |
| `agfs` (`native` or `http`) | `opengauss` / `milvus` / `chroma` / `faiss` | `opengauss_native` / `sqlite_fts` / `none` | File-tree storage with Dreaming & optional AGFS CacheFS |
| `agfs` (`retrieval.mode: vector_free`) | *(omitted)* | `sqlite_fts` (ephemeral FTS5) / `opengauss_native` / `none` | Zero-embedding / zero-vector-DB lexical mode |

---

## 3. Vector-Free Retrieval Configuration (`retrieval.mode: vector_free`)

When running without an embedding model or vector database, keep `storage.backend: agfs` and `llm` (for extraction), omit `embedding` and `vector_db`, and choose an inverted-index provider:

- **Built-in SQLite FTS5** (`provider: sqlite_fts`, default when omitted): builds a process-local ephemeral FTS5 index over accessible spaces covering L0/L1/L2 and metadata (`agfs_fts_ranker: literal` or `sqlite_bm25`).
- **openGauss Native BM25** (`provider: opengauss_native`): persists inverted postings in openGauss while verifying hits against AGFS; see [openGauss & PostgreSQL Integration](opengauss-postgres_en.md).
- **Direct AGFS Literal Scan** (`provider: none`): scans AGFS directly without creating an inverted index.

> Keep `retrieval.hybrid_enabled: false` in `vector_free` mode, and ensure the API server and Outbox Worker share identical `retrieval` settings. See [Configuration Reference](../../OGMEMORY_ENV_en.md) and [Deployment & Operations Hub](../../deployment/README.md).
