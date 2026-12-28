# 多模态记忆、算子服务与 M3 流水线设计

[架构设计总览](README_zh.md) · [文档中心](../README_zh.md)

本文描述 oGMemory 的多模态记忆分层架构、可编排算子服务（`OperatorService`）以及面向长视频情景记忆的 M3 流水线设计。异构三层图存储与增量 PageRank 细节见 [记忆关系图与场景运行时设计](graph-and-scene.md)。

---

## 1. 多模态记忆分层架构

```mermaid
flowchart TB
    Input["多模态原始输入<br/>Text · Image · Audio · Video · Document · Webpage"] --> Raw["RawNode 落盘与去重<br/>(确定性 sha1 节点 ID)"]
    Raw --> Op["OperatorService & DAG Pipeline<br/>13 类内置纯算子 + 可插拔 CVBackend / Multimodal LLM"]
    Op --> Mat["MaterializationPolicy 扇出物化<br/>子 RawNode (REFERENCES) / ExtractedNode (EXTRACTED_FROM)"]
    Mat --> Graph["SQLGraphStore (MemoryGraph)<br/>增量 PageRank + 证据链"]
    Mat --> M3["M3 长视频流水线 (m3/)<br/>情景合成 → 专有向量索引 → 幂等语义整合 → 3 层有界 ReAct QA"]
```

---

## 2. Operator Service 与算子编排设计

多模态抽取通过三层职责解耦确保算子可测试、可扩展且隔离外部依赖：

1. **纯算子层（`extraction/operators/`）**：算子只接收标准化输入并返回结构化结果，不直接访问图存储、文件系统或环境变量。
2. **编排门面层（`OperatorService`）**：负责读取输入、驱动算子执行、按物化策略写入 `ExtractedNode` / 子 `RawNode`，并结合 `TaskStore` 通过 `/api/v1/operators/*` 提供异步任务管理。
3. **可插拔推理后端**：
   - `CVBackend`：支持 `MockBackend`（单测）、`OpenCVBackend`（本地）与 `HTTPBackend`（对接独立 FastAPI 服务 `scripts/cv_service.py`）。
   - 多模态 LLM：通过 `LLM.complete_multimodal` 接入视觉/音频联合理解。

### 2.1 13 类内置算子与物化策略

| 模态分类 | 内置算子 | 输入模态 |
| --- | --- | --- |
| **文本与文档** | `prompt_extractor`、`document_structure` | `PROMPT`、`DOCUMENT` |
| **视觉分析** | `image_caption`、`object_detection`、`face_detection`、`pose_detection`、`ocr` | `IMAGE` |
| **音视频拆解** | `video_frame_extractor`（OpenCV）、`audio_extractor`（ffmpeg） | `VIDEO` |
| **语音与说话人** | `voice_segmentation`（VAD）、`voice_asr`（faster-whisper / OpenAI HTTP）、`speaker_diarization`（pyannote 3.1）、`speaker_embedding`（ECAPA-TDNN） | `AUDIO` |
| **情景合成** | `episodic_memory_generator`（LLM 注入） | 帧 + 音频 + 转写联合输入 |

- **`MaterializationPolicy`**：将算子的多项输出按声明规则扇出物化为子 `RawNode`（建立 `REFERENCES` 边，如视频采样帧）或子 `ExtractedNode`（建立 `EXTRACTED_FROM` 边，如人脸检测框）。

### 2.2 DAG `OperatorPipeline` 与安全 `when` 表达式

- 支持顺序、并行（`ThreadPoolExecutor`）及条件分支执行步骤。
- 条件字段 `when` 采用**受限递归下降解析器**求值，仅允许访问 `results.<alias>.{ok | confidence | skipped}` 与基础布尔/比较运算，彻底杜绝任意代码执行风险。

---

## 3. M3 长视频情景记忆流水线（`m3/`）

M3 流水线通过声明式配置（`config/m3/pipelines/*.yaml`）组织长视频处理全链路，阶段间以 JSONL 清单解耦：

```text
preprocess → load_clips → extract_frames / extract_audio
  → detect_faces / voice_asr / speaker_*
  → episodic_memory → index_episodic → semantic_consolidation → qa
```

### 3.1 智能断点续跑与容错恢复

- **输入指纹校验**：工作目录持久化 `input_provenance.json`（记录源视频与关键参数 SHA-256 摘要）；续跑时先校验指纹一致性，防止混用不兼容中间产物。
- **定向失败恢复（`--retry-failed`）**：针对 30 秒视频片段的情景合成校验有效非空 WAV 音轨（过滤仅有文件头的空 WAV），对 HTTP `408 / 429 / 5xx / 529` 实施有界指数退避重试，支持仅重跑失败片段而不重算成功切片。
- **并发与容忍参数**：由 `OGMEM_M3_MAX_WORKERS`、`OGMEM_M3_FACE_WORKERS`、`OGMEM_GRAPH_POOL_SIZE`、`OGMEM_ASR_FAIL_RATIO` 控制并发与单视频 ASR 容错率。

### 3.2 幂等语义整合

- 将同一视频下跨片段情景记忆聚合为视频级 `MemoryNode`；按租户作用域确定性 ID 原地更新，并在重跑时干净对账 `SUPPORTS` 与 `EVOLVES` 边，无重复节点与悬挂边。

### 3.3 专有向量索引与 `ClipScope` SQL 下推

- `m3.index_episodic` 将片段向量写入独立表 `m3_episodic_vectors`（复用顶层 `vector_db.connection_string`，支持 `backend: opengauss` 或 `pgvector`）。
- 结合 HNSW 索引与组合部分索引，将 `(account_id, video_id, extractor_type, before_clip <= N)` 过滤条件直接下推至 SQL 执行，避免全表 JSONB 扫描。

### 3.4 三层有界上下文 ReAct QA（`m3.qa_context`）

问答阶段通过三层护栏防止长视频多跳检索超出模型上下文上限：

1. **服务端硬上限**：限制 `max_top_k`、`max_candidates`、`max_result_nodes`、`max_neighbor_clips`、`max_search_calls`。
2. **上下文去重与压缩**：按内容版本去重，保留叙事连贯性，并将已缓存检索结果压缩为紧凑引用。
3. **全请求预算校验**：按 UTF-8 字节数或本地固定分词器（`.[m3-budget]`）核验最终请求体积后再提交 LLM。
