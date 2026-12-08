# 多模态抽取与 M3 长视频记忆指南

[特性使用指南](README_zh.md) · [文档中心](../README_zh.md) · [多模态与 M3 设计](../architecture/multimodal-and-m3.md) · [独立 CV 服务配置](../../deploy/README.cv.md)

本指南说明如何使用 oGMemory 的 13 个内置多模态抽取算子、异构图证据链（`RawNode → ExtractedNode → MemoryNode`）、HTTP DAG 条件流水线，以及 M3 长视频情景记忆入库与 ReAct 问答流水线。

> [!NOTE]
> **体验入口说明**：多模态算子流水线与 M3 长视频处理当前面向**开发与批处理场景**，通过 Python SDK、HTTP 算子接口及 `m3` CLI 体验，暂无独立浏览器前端界面；服务整体健康与模型用量可在 Memory Viewer 监控与控制台页面观测。

---

## 1. 适用场景与架构概览

oGMemory 将非结构化多模态材料（文档、图像、音频、视频）解析为可追溯的异构记忆图，在检索和问答时精确定位到原始文件、画面或视频时间片段：

- **Python 进程内编排**：通过 `GraphService` + `OperatorService` 直接执行算子流水线并调用 `get_supporting_chain()` 回溯完整证据链。
- **HTTP DAG 算子服务**：通过 `/api/v1/operators/*` 暴露算子发现、单算子运行及支持 `parallel` 并行组、`alias` 与 `when` 条件表达式的同步/异步 DAG 流水线。
- **M3 长视频流水线**：结合 FFmpeg、OpenCV、多模态 LLM 及可选独立 CV / ASR 服务，完成视频切片、情景记忆抽取、向量索引构建与有界上下文 ReAct 问答。

---

## 2. 内置抽取算子清单

`extraction.operators.builtin.register_all_defaults()` 默认注册 13 个内置抽取算子（另内置 `episodic_memory_generator` 算子，由 M3 视频流水线驱动并结合多模态 LLM 生成带时间戳的情景记忆片段）：

| 适用模态 | 算子 ID（`operator_type`） | 默认能力与后端 |
| --- | --- | --- |
| 文本 / 通用 | `prompt_analyzer` | 基于已配置的 LLM 执行自定义提示词抽取。 |
| 文档（`document`） | `document_structure` | 纯 Python 章节与结构化内容解析。 |
| 图像（`image`） | `image_caption` | 图像语义描述（可接入外部视觉后端）。 |
| 图像（`image`） | `object_detection` | 目标检测与边界框标注。 |
| 图像（`image`） | `face_detection` | 人脸检测与定位。 |
| 图像（`image`） | `pose_detection` | 人体姿态关键点检测。 |
| 图像（`image`） | `ocr` | 图像文字识别。 |
| 视频（`video`） | `video_frame_extractor` | 基于 OpenCV 按时间间隔抽取关键帧。 |
| 视频（`video`） | `audio_extractor` | 基于 FFmpeg 提取视频音轨。 |
| 音频（`audio`） | `voice_segmentation` | 基于 RMS 能量的语音活动检测（VAD）分段。 |
| 音频（`audio`） | `voice_asr` | 语音转写（`faster-whisper` / `openai_http`）。 |
| 音频（`audio`） | `speaker_diarization` | 说话人分离（`pyannote.audio 3.1`）。 |
| 音频（`audio`） | `speaker_embedding` | 说话人声纹向量（`speechbrain` ECAPA-TDNN）。 |

---

## 3. Python 进程内文档入图与证据链回溯

在安装了项目依赖的 Python 环境中，从仓库根目录运行以下脚本，可完整验证 `RawNode` 创建、`document_structure` 算子抽取、`MemoryNode` 关联写入及 `get_supporting_chain()` 证据链回溯（本地演示使用 `MemoryGraphStore`，生产持久化替换为 `SQLGraphStore`）：

```python
from core.graph_enums import RawDataType
from core.models import RequestContext
from extraction.operators import OperatorRegistry
from extraction.operators.builtin import register_all_defaults
from providers.graph_store.memory_graph_store import MemoryGraphStore
from service.graph_service import GraphService
from service.operator_service import OperatorService

ctx = RequestContext("acme", "bob", "ops-agent", "release", "doc-demo")
graph = GraphService(MemoryGraphStore())
registry = OperatorRegistry()
register_all_defaults(registry)
operators = OperatorService(graph_service=graph, registry=registry)

raw = graph.create_raw_node(RawDataType.DOCUMENT, "# 发布条件\n接口回归与安全扫描通过后放行。", ctx)
result = operators.run_pipeline(raw.node_id, {"steps": [{"operator": "document_structure"}]}, ctx)
extracted_id = result["created_nodes"][0]["extracted_node_id"]
memory = graph.create_memory_node("订单服务发布放行条件", ctx, supporting_node_ids=[extracted_id])

chain = graph.get_supporting_chain(memory.node_id, ctx)
print("RawNode:", raw.node_id, "ExtractedNode:", extracted_id, "MemoryNode:", memory.node_id)
print("Supporting raw content:", chain.raw_nodes[0].content)
```

---

## 4. HTTP DAG 算子流水线（同步 / 异步 / 并行条件）

### 4.1 发现算子与创建同库 RawNode

通过 HTTP 调用 `/api/v1/operators/pipelines/run` 时，输入的 `raw_node_id` 必须已写入**与服务端相同的 SQL 图数据库和同一租户**（`MemoryGraphStore` 仅当前进程可见，无法跨 HTTP 进程访问）：

```bash
# 1. 发现已注册算子（支持按 raw_type 过滤：document / image / audio / video）
curl -fsS -H "X-API-Key: $USER_KEY" "$BASE/api/v1/operators?raw_type=image"

# 2. 在服务端同一 SQL 环境中创建 RawNode，并通过 HTTP 运行文档结构抽取流水线
export ACCOUNT_ID="acme" USER_ID="bob" AGENT_ID="ops-agent"

RAW_ID=$(python - <<'PY'
import os
from core.graph_enums import RawDataType
from core.models import RequestContext
from providers.graph_store import SQLGraphStore
from providers.unified_config import get_config
from service.graph_service import GraphService

cfg = get_config()
ctx = RequestContext(
    os.environ["ACCOUNT_ID"],
    os.environ["USER_ID"],
    os.environ["AGENT_ID"],
    "doc-demo",
    "create-doc",
)
graph = GraphService(SQLGraphStore(connection_string=cfg.sql_connection_string))
print(graph.create_raw_node(RawDataType.DOCUMENT, "# 发布条件\n接口回归通过后放行。", ctx).node_id)
PY
)

jq -n --arg raw "$RAW_ID" --arg agent "$AGENT_ID" \
  '{agentId:$agent,raw_node_id:$raw,write_to_graph:true,pipeline:{steps:[{operator:"document_structure"}]}}' |
  curl -fsS "$BASE/api/v1/operators/pipelines/run" \
    -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" --data-binary @-
```

响应中的 `created_nodes[].extracted_node_id` 即已落图的抽取节点 ID。耗时流水线改发 `POST /api/v1/operators/pipelines/run_async`，再通过返回的 `task_id` 轮询 `GET /api/v1/operators/tasks/{task_id}`。

### 4.2 并行组与条件分支 DAG 示例（图像）

处理图像 `RawNode` 时，可将请求体中的 `pipeline` 定义为支持 `parallel` 并行组、`alias` 别名与 `when` 条件表达式（支持 `results.<alias>.ok` / `confidence` / `skipped` 与 `and` / `or` / `not` 比较运算）的 DAG：

```json
{
  "steps": [
    {
      "parallel": [
        {"operator": "object_detection", "alias": "detect"},
        {"operator": "image_caption", "alias": "caption"}
      ]
    },
    {
      "operator": "ocr",
      "alias": "text_ocr",
      "when": "results.detect.ok and results.detect.confidence >= 0.7"
    }
  ]
}
```

> 默认内置的图像演示后端适合验证 DAG 调度与入图链路；生产图像识别请在算子配置中接入真实视觉推理后端。

---

## 5. M3 长视频情景记忆入库与 ReAct 问答

### 5.1 前置依赖与可选独立 CV 服务

- **基础依赖**：FFmpeg、`opencv-python-headless`、`numpy`。
- **可选扩展**：如需联合音频转写与 CV 人脸检测，安装 `.[cv,asr]` 并选用 `config/m3/pipelines/video_episodic_full.yaml`；使用火山引擎多模态 Embedding 需额外安装 `volcengine-python-sdk[ark]`。
- **启动独立 CV 人脸检测服务（可选）**：当流水线包含人脸检测阶段时，先启动独立 CV 容器并配置 `OGMEM_CV_SERVICE_URL`（跨容器访问填写容器可达地址，详见 [独立 CV 服务配置](../../deploy/README.cv.md)）：

```bash
docker compose -f deploy/docker-compose.cv.yml up -d --build --wait cv
export OGMEM_CV_SERVICE_URL=http://127.0.0.1:8081
curl -fsS "$OGMEM_CV_SERVICE_URL/health"
```

### 5.2 准备 M3 配置与问答输入

创建 `m3.yaml`：

```yaml
m3:
  episodic_llm:
    provider: openai
    model: "${OGMEM_VISION_MODEL}"
    base_url: "${OGMEM_VISION_BASE_URL}"
    api_key: "${OGMEM_VISION_API_KEY}"
  qa_llm:
    provider: openai
    model: "${OGMEM_QA_MODEL}"
    base_url: "${OGMEM_QA_BASE_URL}"
    api_key: "${OGMEM_QA_API_KEY}"
  embedding:
    provider: openai                 # openai / st / volcengine
    model: "${OGMEM_M3_EMBEDDING_MODEL}"
    base_url: "${OGMEM_M3_EMBEDDING_BASE_URL}"
    api_key: "${OGMEM_M3_EMBEDDING_API_KEY}"
    dimension: 1024
  graph_store:
    connection_string: "${OGMEM_GRAPH_CONNECTION_STRING}"
  vector_index:
    backend: opengauss               # opengauss 或 pgvector
    table_name: m3_episodic_vectors
vector_db:
  connection_string: "${OGMEM_M3_VECTOR_CONNECTION_STRING}"
```

创建问答标注文件 `questions.json`（按 `video_id` 组织 `qa_list`）：

```json
{
  "demo-001": {
    "qa_list": [
      {"question_id": "q1", "question": "视频前十秒画面中展示了哪些核心内容？"}
    ]
  }
}
```

### 5.3 执行视频入库与 ReAct 问答

入库与问答阶段须保持一致的 `video_id`、`account-id`、`graph-store` 与模型配置：

```bash
# 1. 视频切片、情景记忆抽取与向量索引构建（纯视频模式可用 --no-audio --disable-stage extract_audio）
python -m m3.run_video_pipeline \
  --video /path/to/demo.mp4 --video-id demo-001 \
  --seconds 30 --clip-seconds 10 --work-dir ./m3-work \
  --pipeline config/m3/pipelines/video_episodic.yaml \
  --config ./m3.yaml --graph-store sql --account-id acme \
  --no-audio --disable-stage extract_audio --build-index

# 2. 基于构建完成的记忆图执行有界上下文 ReAct 问答
python -c 'from m3.qa import main_react_qa; raise SystemExit(main_react_qa())' \
  --annotations ./questions.json --video demo-001 \
  --config ./m3.yaml --graph-store sql --account-id acme \
  --output-jsonl ./qa-results.jsonl
```

输出的 `qa-results.jsonl` 包含 `predicted_answer`、实际检索轮次 `search_rounds` 以及可回溯到具体片段与时间戳的 `search_history`。

### 5.4 升级后重建旧版 M3 向量索引

启用向量表行级隔离后，旧版缺少 `owner_space` 的 M3 向量需要重建。保留旧表，用原账户、原始 `episodic_memory.jsonl` 和原 Embedding 模型及维度写入一张新表。`m3-build.yaml` 的 `vector_db.connection_string` 使用维护角色。`m3-query.yaml` 使用普通查询角色，需有目标 schema 的 `USAGE` 权限和新表的 `SELECT` 权限。两份配置使用相同的向量库和 Embedding 设置。

```bash
NEW_TABLE=m3_episodic_vectors_v2
ACCOUNT_ID=acme                    # 替换为原入库账户
VIDEO_ID=demo-001                  # 替换为原视频编号

python -m m3.index_episodic --config ./m3-build.yaml --account-id "$ACCOUNT_ID" \
  --episodic-jsonl ./m3-work/episodic_memory.jsonl \
  --vector-index-table-name "$NEW_TABLE" --output-index ./episodic_index_v2.jsonl

python -m m3.search --config ./m3-query.yaml --account-id "$ACCOUNT_ID" \
  --vector-index-table-name "$NEW_TABLE" --video "$VIDEO_ID" \
  --query '能定位到原有片段的问题' --top-k 5 --json
```

原索引包含语音转写时，重建命令同时传入 `--asr-manifest` 和原 `voice_asr.jsonl` 路径。缺少原抽取清单时，可在新工作目录按 5.3 节用原视频、账户与流水线设置重新入库，并将该次运行的 `m3.vector_index.table_name` 指向新表。

逐个账户重建原有清单。确认原视频的 `video_id`、`clip_id` 能在新表命中，并用部署的查询角色验证召回。验证通过后，将问答、检索和后续入库配置的 `m3.vector_index.table_name` 切到新表。

#### Chroma 持久化索引

旧版 Chroma 向量缺少归属信息时，也需用原清单重新入库。先停止使用该索引的进程，在原 M3 进程的工作目录备份 `.ogmem_data/chroma/m3`。M3 CLI 在此目录打开 `m3_episodic_vectors` 集合，重建和验证均在同一工作目录执行。

```bash
BACKUP_DIR=$(mktemp -d .ogmem_data/chroma/m3-before-upgrade.XXXXXX)
cp -a .ogmem_data/chroma/m3 "$BACKUP_DIR/"

ACCOUNT_ID=acme                    # 替换为原入库账户
python -m m3.index_episodic --config ./m3.yaml --account-id "$ACCOUNT_ID" \
  --vector-index-backend chroma --episodic-jsonl ./m3-work/episodic_memory.jsonl \
  --output-index ./m3-work/episodic_index_chroma_v2.jsonl

python -m m3.search --config ./m3.yaml --account-id "$ACCOUNT_ID" \
  --vector-index-backend chroma --query '能定位到原有片段的问题' --top-k 5 --json
```

逐账户处理原入库清单，沿用原 Embedding 模型和维度。有原转写清单时，重建命令同时传入 `--asr-manifest`。重跑相同账户、视频和片段会更新同一条向量。查询结果用 `uri` 中的账户、`videos/<视频>` 和 `clips/<片段>` 核对召回。完成各账户验证后恢复服务。

---

## 6. 效果验证与常见问题排查

### 验收要点

1. **三层图溯源**：Python 示例打印非空的 `RawNode`、`ExtractedNode`、`MemoryNode` ID，且 `chain.raw_nodes[0].content` 与输入原文一致。
2. **HTTP DAG 入图**：`/api/v1/operators/pipelines/run` 返回非空 `created_nodes`，并行与条件步骤状态符合 `when` 预期。
3. **M3 片段可核查**：检查 `qa-results.jsonl` 中的 `predicted_answer` 与 `search_history`，按命中时间区间回放原视频核对画面或对白依据。

### 常见问题排查

| 现象 | 根因与排查步骤 |
| --- | --- |
| HTTP 流水线报找不到 `raw_node_id` | 确认 `RawNode` 已写入与 HTTP 服务相同的 `SQLGraphStore` 数据库，且 `ACCOUNT_ID` 与请求 API Key 所属租户一致（不能使用仅内存可见的 `MemoryGraphStore`）。 |
| `created_nodes` 为空 | 检查响应中 `steps` 每一步的错误详情、`write_to_graph` 是否为 `true`，以及 `when` 表达式是否导致后续步骤被跳过。 |
| 独立 CV 服务健康但视频流水线未触发人脸检测 | 确认选用包含 `detect_faces` 阶段的流水线配置（如 `video_episodic_full.yaml`）、同一终端或容器已设置可达的 `OGMEM_CV_SERVICE_URL`，并排查 `--work-dir` 缓存复用。 |
| M3 ReAct 问答检索不到已入库视频 | 确认问答与入库使用相同的 `--video-id`、`--account-id`、`--config`（图库与向量表名一致），且入库命令已携带 `--build-index`。 |
