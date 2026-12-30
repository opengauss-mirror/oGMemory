# Feature Usage Guides

[中文](README_zh.md) · [Documentation Hub](../README.md) · [Feature Overview](../features_en.md)

This directory contains domain-focused operational guides covering configuration, end-to-end workflows, verification criteria, and troubleshooting across oGMemory's feature set. Before following a guide, start an oGMemory instance per the [Quickstart Guide](../QUICKSTART.md) and connect your client via the [AI Agent Integrations Hub](../integrations/agents/README.md).

## Capability Guide Index

| Domain | Scope | English Reference | Chinese Operational Guide |
| --- | --- | --- | --- |
| **Memory Lifecycle & Caching** | Explicit/turn writes, 4 extraction engines, Dreaming consolidation & temporal queries, pagination/soft-delete, AGFS CacheFS | [Memory Write & Management](../features_en.md#memory-write) | [记忆生命周期管理指南](memory-lifecycle.md) |
| **Retrieval & Context Governance** | L0/L1/L2 hierarchical reads, hybrid BM25/FTS5, `vector_free`, JEV reranking and passage selection, two-stage compaction, tool-result externalization v2, adaptive output filtering | [Retrieval & Context](../features_en.md#memory-retrieval) | [记忆检索与上下文治理指南](retrieval-and-context.md) |
| **Skills & Agent Memory** | Skill validation & upload (JSON/ZIP), trace sedimentation (Worked Examples IR), `ogmem skill sync`, `agent_memory` tool/experience units | [Skill Learning & Agent Memory](../features_en.md#skill-learning--reuse) | [技能沉淀与 Agent 经验记忆指南](skills-and-agent-memory.md) |
| **Relation Graphs & Scene Memory** | SQL `SemanticContextGraph` (1/2-hop expansion), heterogeneous `MemoryGraph`, Scene Memory auto-clustering, `revision` CAS & hot reload | [Graphs & Scenes](../features_en.md#memory-relationship-network) | [记忆关系图与场景记忆指南](graph-and-scenes.md) |
| **Code Understanding & Knowledge Bases** | Allowlisted code workspace sync, 4-way fused search (`full`/`candidate_local`), MCP `ogm_edit_file`, external RAGFlow KB & member ACLs | [Code & Knowledge Bases](../features_en.md#code-understanding--editing) | [代码理解与知识库文档指南](code-and-knowledge.md) |
| **Multimodal & M3 Video Memory** | 13 built-in operators, Python provenance chain, HTTP parallel/conditional DAG pipelines, standalone CV service, M3 long-video ReAct QA | [Multimodal Memory](../features_en.md#multimodal-memory) | [多模态抽取与 M3 长视频记忆指南](multimodal-and-m3.md) |
| **RBAC, Agent Sharing & Team Spaces** | Tenant/user/agent bootstrap, Agent sharing, Team Shared Spaces 6-step UI workflow, permission matrix, optimistic concurrency & privacy redaction | [Sharing & Access Control](../features_en.md#memory-sharing--access-control) | [多租户权限、Agent 共享与团队空间指南](spaces-and-rbac.md) |
| **Billing & Quotas (Memory Credits)** | Dual-ledger Memory Credits metering, versioned rate cards, 3-role RBAC statements & exports, progressive `QuotaGuard` & HMAC webhooks, ROOT cost-margin & reconciliation | [Billing & Quotas](../features_en.md#billing--quotas-memory-credits) | [记忆计费与配额指南（Memory Credits）](billing-credits.md) |
| **Memory Viewer & memoryBot** | Service port boundaries, Memory Viewer views, tenant administration, memoryBot deployment, templates, schedules, SSE resumption & backup verification | [Interactive Workspaces](../features_en.md#interactive-workspaces-memory-viewer--memorybot) | [Memory Viewer 与 memoryBot 操作指南](workbench-and-memorybot.md) |
