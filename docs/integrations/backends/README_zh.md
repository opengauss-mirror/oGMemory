# 数据库与外部后端集成总览

[外部集成总览](../README_zh.md) · [English](README.md) | 中文

将 oGMemory 对接外部关系型数据库、向量数据库、全文词法索引、外部文档知识库、分布式缓存与决策模型服务。

---

## 1. 外部后端集成清单

| 分类 | 外部系统 / 后端 | 文档 | 在 oGMemory 中的职责 |
| --- | --- | --- | --- |
| **关系型 / 向量 / 倒排数据库** | **openGauss 与 PostgreSQL** | [中文](opengauss-postgres.md) · [EN](opengauss-postgres_en.md) | SQL 主存储与多租户控制面（`storage.backend: sql`）、HNSW 向量索引（`vector_db.type: opengauss`）与 openGauss 原生 BM25 倒排索引（`retrieval.inverted_index.provider: opengauss_native`） |
| **独立向量数据库** | **Milvus 2.6** | [中文](milvus.md) · [EN](milvus_en.md) | 通过 `pymilvus` 对接外部 Milvus 2.6 集群（`vector_db.type: milvus`），实现向量检索独立扩容 |
| **本地向量索引** | **FAISS** | [中文](faiss.md) · [EN](faiss_en.md) | 在 local 和 headless 模式下使用 CPU 检索向量，SQLite 保存索引数据 |
| **外部文档知识库** | **RAGFlow** | [中文](ragflow.md) · [EN](ragflow_en.md) | 外部文档解析、分块与检索（`knowledge_base.mode: external`、`provider: ragflow`），支持个人/共享库与成员 ACL |
| **缓存加速与分布式锁** | **Redis、CacheFS 与 Cache PathLock** | [中文](cachefs-redis.md) · [EN](cachefs-redis_en.md) | 单写者 AGFS 挂载可选只读缓存（Redis / C ABI v1 DynamicProvider），以及可选的缓存后端 PathLock（`pathlock.backend: cache`）与批量租约续期 |
| **外部决策模型** | **Jev 兼容决策模型** | [中文](decision-models_zh.md) · [EN](decision-models.md) | 节点重排、片段筛选与抽取工具选型 |

---

## 2. 存储 × 向量 × 词法后端组合矩阵

| 权威存储（`storage.backend`） | 向量后端（`vector_db.type`） | 词法倒排后端（`retrieval.inverted_index.provider`） | 典型场景 |
| --- | --- | --- | --- |
| `sql`（`dialect: opengauss`） | `opengauss`（`datavec`） | `opengauss_native`（7.0.0-RC3 / LTS）或 `none`（7.0.0-RC2） | 推荐的生产一体化数据库部署 |
| `sql`（`dialect: postgresql`） | `opengauss`（兼容 `pgvector`）或 `milvus` | `sqlite_fts` 或 `none` | PostgreSQL 16+ 生产部署 |
| `agfs`（`native` 或 `http`） | `opengauss` / `milvus` / `chroma` / `faiss` | `opengauss_native` / `sqlite_fts` / `none` | 文件树存储、Dreaming 后台整理与可选 CacheFS |
| `agfs`（`retrieval.mode: vector_free`） | *（可省略）* | `sqlite_fts`（进程内临时 FTS5）/ `opengauss_native` / `none` | 零向量库、零 Embedding 模型的纯词法模式 |

---

## 3. 无向量模式（`retrieval.mode: vector_free`）选型

若不部署 Embedding 模型与向量数据库，可保持 `storage.backend: agfs` 与抽取用 `llm`，省略 `embedding` 与 `vector_db`，并任选一种倒排提供方：

- **内置 SQLite FTS5**（`provider: sqlite_fts`，省略时的默认选项）：按访问范围在进程内构建临时 FTS5 索引，覆盖 L0/L1/L2 与节点元数据，支持 `agfs_fts_ranker: literal`（默认）或 `sqlite_bm25`。
- **openGauss 原生 BM25**（`provider: opengauss_native`）：将倒排索引持久化在 openGauss 中，命中后回源 AGFS 校验权限与读取正文；详见 [openGauss 与 PostgreSQL 接入](opengauss-postgres.md)。
- **直接扫描 AGFS**（`provider: none`）：不建倒排索引，查询直接扫描 AGFS 原文。

> 无向量模式下保持 `retrieval.hybrid_enabled: false`，且 API 服务与 Outbox Worker 须加载完全一致的 `retrieval` 配置并在修改后同步重启。完整配置项见 [配置参考](../../OGMEMORY_ENV.md) 与 [部署与运维总览](../../deployment/README_zh.md)。
