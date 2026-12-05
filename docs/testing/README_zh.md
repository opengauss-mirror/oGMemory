# oGMemory 端到端测试与记忆评测指南

[文档中心](../README_zh.md) · [English](README.md) | 中文

本文档统一说明如何运行 `tests/e2e/` 目录下的全部端到端（E2E）测试、烟雾验证、跨宿主记忆评测及浏览器 UI 验收脚本。所有命令默认在仓库根目录执行。

---

## 1. `tests/e2e/` 测试套件全景索引

| 类别 | 脚本 / 文件 | 依赖与目标 | 典型命令 |
| --- | --- | --- | --- |
| **HTTP 生命周期** | `test_session_lifecycle.py` | AGFS (`:1833`) + ContextEngine (`:8090`) | `PYTHONPATH=. python tests/e2e/test_session_lifecycle.py` |
| **千轮压测** | `test_stress_1000_turns.py` | ContextEngine (`:8090`)；可选 LoCoMo 数据集 | `PYTHONPATH=. python tests/e2e/test_stress_1000_turns.py --synthetic` |
| **并发性能** | `perf_locomo_concurrency.py` | 运行中的 HTTP 服务 + LoCoMo JSON | `python tests/e2e/perf_locomo_concurrency.py --base http://127.0.0.1:8090/api/v1 --workers 4` |
| **OpenClaw MCP 集成** | `test_openclaw_mcp_native.py` | `pytest`；实测需 `openclaw` CLI（`integration` 标记） | `pytest tests/e2e/test_openclaw_mcp_native.py -m integration -v` |
| **通用插件 Smoke** | `run_agent_plugin_smoke.py` | Node.js 22+、`OGMEM_AGENT_PLUGIN_CONFIG`、可写 MCP 服务 | `python tests/e2e/run_agent_plugin_smoke.py` |
| **Deep Agents Smoke** | `run_deepagents_smoke.py` | `.[deepagents]` + `langchain-openai` + 真实 LLM 与服务 | `python tests/e2e/run_deepagents_smoke.py --wait-seconds 300` |
| **外部知识库 / RAGFlow Smoke** | `run_resource_ragflow_smoke.py` | 开启角色控制 + `knowledge_base.mode: external` (`ragflow`) | `python tests/e2e/run_resource_ragflow_smoke.py` |
| **多宿主记忆评测总入口** | `eval.py`（共享库 `agent_plugin_locomo.py`） | 7 个原生宿主适配器 + MCP + Deep Agents（四阶段 `ingest→qa→judge→stat`） | `python tests/e2e/eval.py --help` |
| **7 个原生宿主评测适配器** | `run_{openclaw,opencode,claude_code,hermes,dsh,codex,qwenpaw}_plugin_locomo.py` | 对应真实 Agent 宿主 + 仓库插件（DSH 依赖锁定见 `environments/dsh/package.json`） | `python tests/e2e/eval.py ingest ... --agent <host> --transport plugin` |
| **MCP / Deep Agents 评测** | `run_mcp_locomo.py`、`run_deepagents_locomo.py` | Streamable HTTP MCP + OpenClaw Gateway，或 `--host-factory` | 见第 5 节 |
| **判分、审计与检索诊断** | `judge_parallel.py`、`evaluation_audit.py`、`evaluation_settlement.py`、`eval_retrieval.py` | 并行 LLM Judge、隔离账户只读落盘审计、直连检索诊断 | 见第 5.5 节 |
| **浏览器 UI E2E（团队空间与 memoryBot）** | `shared_spaces_browser.cjs`、`shared_spaces_live_browser.cjs`、`shared_spaces_permissions.cjs`、`memorybot_identity_browser.cjs` | Node.js `node --test` + Chrome + Puppeteer / Playwright（契约见 `shared_spaces_ux_contract.md`、`premium-ui.json`） | `node --test tests/e2e/shared_spaces_browser.cjs` · `node --test tests/e2e/memorybot_identity_browser.cjs` |
| **迁移查看器浏览器 E2E** | `migration_viewer_browser.cjs` | Node.js、Playwright、Chromium 和模拟迁移 API | `node --test tests/e2e/migration_viewer_browser.cjs` |

> **pytest 标记说明**：仓库 `pyproject.toml` 仅注册了一个 pytest marker：**`integration`**（用于需要 AGFS、OpenClaw CLI 或完整外部环境的集成用例）。请勿使用未注册的自定义 `-m` 标记。

---

## 2. 环境与依赖准备

评测与 E2E 脚本需要 Python 3.11+、Git 与 `curl`：

```bash
python3 -m venv .venv-e2e
source .venv-e2e/bin/activate
python -m pip install -e '.[dev,e2e]'
mkdir -p results tests/e2e/data
```

启动目标 oGMemory 服务见[快速开始](../QUICKSTART_zh.md)、[部署指南](../deployment/README_zh.md)与[配置参考](../OGMEMORY_ENV.md)，确认健康检查返回 `200`：

```bash
curl -fsS http://127.0.0.1:8090/api/v1/health
```

---

## 3. HTTP 生命周期、千轮压测与并发性能

### 3.1 会话生命周期 E2E（`test_session_lifecycle.py`）

验证 `/sessions/<sid>/messages`、`/after_turn` 阈值累积、`/commit`、`/compose` 与会话状态流转（默认连接 `http://localhost:8090/api/v1`，需关闭角色控制或按本地开发模式启动）：

```bash
PYTHONPATH=. python tests/e2e/test_session_lifecycle.py
```

### 3.2 千轮对话压测（`test_stress_1000_turns.py`）

默认读取 `tests/e2e/data/locomo10.json`，无数据集时可加 `--synthetic` 自动生成合成会话：

```bash
PYTHONPATH=. python tests/e2e/test_stress_1000_turns.py --synthetic --num-turns 1200 --threshold 500
```

### 3.3 多会话并发性能测试（`perf_locomo_concurrency.py`）

直连 HTTP `/after_turn` + `/compose`，触发 perf 阶段埋点并输出 JSON 汇总（默认基址读取 `OGMEM_BASE_URL_TEST`，缺省为 `http://127.0.0.1:8091/api/v1`）：

```bash
python tests/e2e/perf_locomo_concurrency.py \
  --base http://127.0.0.1:8090/api/v1 \
  --data tests/e2e/data/locomo10.json \
  --sample 0 --sessions 4 --turns 12 --workers 4 \
  --account acct-perfconc --user u-perfconc --agent main
```

可选参数：`--prefix`（会话前缀）、`--no-compose`（跳过 compose）、`--marker`（自定义 `run_id`）。

---

## 4. 协议、插件与外部知识库 Smoke 测试

### 4.1 OpenClaw 原生 MCP 发现测试（`test_openclaw_mcp_native.py`）

```bash
# 仅跑无外部依赖的过滤与解析测试
pytest tests/e2e/test_openclaw_mcp_native.py -m "not integration" -q

# 真实 OpenClaw CLI + Streamable HTTP MCP 端到端验证（未检测到 openclaw 时自动 skip）
OPENCLAW_BIN="$(command -v openclaw)" pytest tests/e2e/test_openclaw_mcp_native.py -m integration -v
```

### 4.2 通用 Agent Plugin 实测（`run_agent_plugin_smoke.py`）

通过真实 stdio 协议拉起 `plugins/agent-plugins/servers/mcp-proxy.mjs`，校验 3 工具暴露、带 `force_extract=true, wait=true` 的写入及独立新会话召回/读取。**会写入持久数据，务必使用隔离测试身份**（见[通用 Agent Plugin](../integrations/agents/agent-plugins.md)）：

```bash
export OGMEM_AGENT_PLUGIN_CONFIG="/absolute/path/private/test-agent-plugin.json"
python tests/e2e/run_agent_plugin_smoke.py
```

### 4.3 LangChain Deep Agents 实测（`run_deepagents_smoke.py`）

通过真实 `create_deep_agent` 与 `OGMemoryMiddleware` 完成同步/异步跨会话写回与召回验证，报告默认输出至 `.tmp/deepagents-e2e/`（详见[Deep Agents 对接](../integrations/apis/deepagents.md)）：

```bash
python -m pip install -e '.[deepagents]' 'langchain-openai>=1.1,<2'
export OGMEM_URL="http://127.0.0.1:8090"
export OGMEM_API_KEY="<test-tenant-key>"
export OGMEM_ACCOUNT_ID="acct-test"
export OGMEM_USER_ID="u-deepagents-smoke"
export OGMEM_AGENT_ID="deepagents-test"
export LLM_BASE_URL="https://provider.example/v1"
export LLM_MODEL="gpt-4o-mini"
export LLM_API_KEY="<llm-key>"

python tests/e2e/run_deepagents_smoke.py --wait-seconds 300
```

### 4.4 外部知识库 / RAGFlow 文档资源 Smoke（`run_resource_ragflow_smoke.py`）

端到端验证 `server/document_resource_api.py` 接入真实 RAGFlow 后端的完整生命周期：

1. `POST /api/v1/resources/documents` 上传唯一标记文本文件（预期 `201` 且返回 `id`、`uri`）；
2. 轮询 `GET /api/v1/resources/documents/<id>` 直至 `index_state == "ready"` 且 `chunk_count > 0`（上限 120 秒）；
3. `GET /api/v1/resources/documents/<id>/content` 校验原样字节下载；
4. `POST /api/v1/resources/documents/search` 校验命中目标 `uri`、`content`、`chunk_id` 与正整数 `rank`；
5. `PUT /api/v1/resources/documents/<id>` 原位替换文件并复验索引、下载与检索；
6. 连续两次 `DELETE /api/v1/resources/documents/<id>` 校验清理与幂等返回 `204`。

运行方式（要求服务端已开启 `role_control_enabled: true` 及 `knowledge_base.mode: external`、`provider: ragflow`）：

```bash
export OGMEM_BASE_URL="http://127.0.0.1:8090"
export OGMEM_API_KEY="<tenant-user-or-admin-key>"
python tests/e2e/run_resource_ragflow_smoke.py
```

成功退出码为 `0` 并输出包含 `resource_id`、`uploaded`、`replaced`、`delete_status: 204`、`repeat_delete_status: 204`、`total_seconds` 的 JSON 报告；缺少环境变量返回 `2`，任一阶段断言失败返回 `1`（且在 `finally` 中自动清理测试文档）。

---

## 5. 多宿主跨会话记忆评测（`eval.py` 四阶段流水线）

```mermaid
flowchart LR
    Data["LoCoMo 或自定义 memory JSON"] --> Eval["tests/e2e/eval.py"]
    Eval --> Plugins["7 个原生插件适配器<br/>openclaw / opencode / claude-code /<br/>hermes / dsh / codex / qwenpaw"]
    Eval --> MCP["run_mcp_locomo.py<br/>(mcp / gateway)"]
    Eval --> DA["run_deepagents_locomo.py<br/>(--host-factory)"]
    Plugins --> S["oGMemory HTTP / MCP"]
    MCP --> S
    DA --> S
```

所有评测入口均遵循统一的四阶段契约：`ingest`（注入会话并等待落盘/索引收尾）→ `qa`（每题独立逻辑会话，统一提问 `Answer the question directly: {question}`）→ `judge`（LLM 按 `locomo` 规则判为 `CORRECT` / `WRONG`）→ `stat`（输出准确率、分类统计与 token 汇总）。

### 5.1 接入矩阵

| 选择参数 | 底层脚本 | 调用方式 |
| --- | --- | --- |
| `--agent openclaw --transport plugin` | `run_openclaw_plugin_locomo.py` | 托管 OpenClaw Context Engine 插件 |
| `--agent opencode --transport plugin` | `run_opencode_plugin_locomo.py` | OpenCode 原生插件（`--disable-host-tools`） |
| `--agent claude-code --transport plugin` | `run_claude_code_plugin_locomo.py` | Claude Code 原生 Hooks（Anthropic 端点） |
| `--agent hermes --transport plugin` | `run_hermes_plugin_locomo.py` | Hermes 原生 `MemoryProvider` |
| `--agent dsh --transport plugin` | `run_dsh_plugin_locomo.py` | DeepSeek Harness 插件（依赖见 `tests/e2e/environments/dsh/package.json`） |
| `--agent codex --transport plugin` | `run_codex_plugin_locomo.py` | Codex 原生 Hooks（Responses API） |
| `--agent qwenpaw --transport plugin` | `run_qwenpaw_plugin_locomo.py` | QwenPaw 官方中间件与 Console API |
| `--agent openclaw --transport mcp` | `run_mcp_locomo.py` | 托管 OpenClaw Gateway 通过 Streamable HTTP MCP 读写记忆 |
| `--agent openclaw --transport ce` | `run_openclaw_plugin_locomo.py` | 连接已有 OpenClaw CE Gateway（`--base-url`） |
| `--agent openclaw --transport gateway` | `run_mcp_locomo.py` | 连接已有 MCP Gateway（`--base-url` + `--gateway-state-dir`） |
| 独立入口 | `run_deepagents_locomo.py` | 通过 `--host-factory module:fn` 接入已挂载 `OGMemoryMiddleware` 的应用 |

### 5.2 准备数据集

**方式 A：下载 LoCoMo 数据集（CC BY-NC 4.0）**

```bash
curl -fL https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json \
  -o tests/e2e/data/locomo10.json
```

- 单样本快速验证：`--sample 0 --sessions 1-4 --count 35`（或完整 `sample 0` 共 19 段 / 152 题）
- 全量 10 样本：`--all-samples`（共 272 段、1540 道 category 1–4 题；自动排除 category 5）

**方式 B：自定义通用记忆 JSON（`--dataset-format memory`）**

```json
[
  {
    "sample_id": "release-window",
    "sessions": [
      {
        "session_id": "planning-1",
        "message": "Alice: Atlas 的代码冻结时间为每周三 18:00。",
        "date_time": "2026-10-19 10:00"
      }
    ],
    "questions": [
      {
        "question": "Atlas 的代码冻结时间是什么时候？",
        "answer": "每周三 18:00",
        "category": "release",
        "evidence": ["planning-1"]
      }
    ]
  }
]
```

`--dataset-format auto`（默认）可自动识别 LoCoMo 与通用 `memory` 格式。

### 5.3 四阶段标准执行示例

为每次评测使用独立的用户与 Agent 身份（避免跨轮记忆污染），推荐启用 `--verify-writes`（核验写入回执、后台 idle、outbox 排空与 `dispose` 收尾）与 `--read-only-qa`（拦截 QA 阶段写入）：

```bash
export MEMORY_URL="http://127.0.0.1:8090"
export MEMORY_ACCOUNT="locomo-eval"
export RUN_ID="opencode-$(date +%Y%m%d-%H%M%S)"
export MEMORY_USER="eval-$RUN_ID"
export MEMORY_AGENT="agent-$RUN_ID"
export DATA="$PWD/tests/e2e/data/locomo10.json"
export OUT="$PWD/results/$RUN_ID"
mkdir -p "$OUT"

# OGMEM_API_KEY（宿主与 Judge 模型密钥）与 OGMEM_LOCOMO_OGMEMORY_API_KEY（记忆服务密钥）提前导出
COMMON=(
  --agent opencode --transport plugin
  --user "$MEMORY_USER" --account-id "$MEMORY_ACCOUNT" --memory-agent-id "$MEMORY_AGENT"
  --run-id "$RUN_ID" --ogmemory-url "$MEMORY_URL"
  --ogmemory-api-key-env OGMEM_LOCOMO_OGMEMORY_API_KEY
  --llm-api-key-env OGMEM_API_KEY --llm-base-url "$MODEL_BASE" --llm-model "$MODEL_NAME"
  --sample 0 --sessions 1-4 --verify-writes --parallel 2
  --opencode-command "$(command -v opencode)" --disable-host-tools
)

# 0. 预检（检查配置、插件加载与宿主连通）
python tests/e2e/eval.py ingest "$DATA" "${COMMON[@]}" --runtime-root "$OUT/pre" --output-dir "$OUT/preflight" --preflight-only

# 1. Ingest
python tests/e2e/eval.py ingest "$DATA" "${COMMON[@]}" \
  --runtime-root "$OUT/runtime" --output-dir "$OUT/artifacts" \
  --ingest-record "$OUT/ingest-record.json" --output "$OUT/ingest.txt"

# 2. QA（只读模式）
python tests/e2e/eval.py qa "$DATA" "${COMMON[@]}" --read-only-qa --count 35 \
  --runtime-root "$OUT/runtime" --output-dir "$OUT/artifacts" --output "$OUT/qa"

# 3. Judge
python tests/e2e/eval.py judge "$OUT/qa.csv" \
  --judge-api-key-env OGMEM_API_KEY --api-base "$MODEL_BASE" --judge-model "$MODEL_NAME" \
  --judge-profile locomo --judge-api-mode chat --judge-parallel 1 \
  --output-dir "$OUT/artifacts" --output "$OUT/qa_judged.csv"

# 4. Stat
python tests/e2e/eval.py stat "$OUT/qa_judged.csv" \
  --output-dir "$OUT/artifacts" --output "$OUT/summary.json"
```

- **MCP 评测**：先启动可写 Streamable HTTP MCP 服务（`ogmem mcp --transport streamable-http --port 8091 --path /mcp`），导出 `OGMEMORY_MCP_URL`、`OGMEMORY_MCP_API_KEY`、`OGMEMORY_MCP_ACCOUNT_ID` 与 `LOCOMO_OPENCLAW_CONFIG`，再将 `--agent openclaw --transport mcp --openclaw-port 18792` 传给 `eval.py`。
- **Deep Agents 评测**：`python tests/e2e/run_deepagents_locomo.py ingest "$DATA" --host-factory my_app.eval_host:create_host --run-id "$RUN_ID" --sample 0 --verify-writes`（详见[Deep Agents 对接](../integrations/apis/deepagents.md)）。
- **一键部署启动器**：已使用 [ARM64 一键部署](../../deploy/user-quickstart/README_zh.md) 时，可直接调用 `bash deploy/user-quickstart/test-locomo.sh --config ./locomo.env --sample 0`（全量传 `--all`）。

### 5.4 常用参数与产物

| 参数 / 产物 | 说明 |
| --- | --- |
| `--verify-writes` / `--write-wait-timeout` | 严格核对来源原文指纹、idle、outbox 完成与 `dispose` 收尾（默认等待上限 `1200s`） |
| `--read-only-qa` | QA 阶段拦截插件写回，或在托管 MCP 中仅开放 query/read 工具 |
| `--judge-api-mode chat\|responses` / `--judge-disable-thinking` | 选择 Judge 协议并按需关闭 reasoning thinking |
| `--force-ingest` / `--clear-ingest-record` / `--resume` | 控制续跑与重注入行为 |
| `summary.json`、`qa.csv`、`qa_judged.csv` | 覆盖率、总准确率（`CORRECT / 全部题数`）、分类准确率、耗时与宿主 token 汇总 |
| `artifacts/source-completion.json`、`artifacts/*-write-observations.json`、`artifacts/*-tool-receipts.json` | 写入核验、QA 写拦截与 MCP 原生工具回执审计证据 |

### 5.5 并行判分、只读落盘审计与检索诊断

- **`judge_parallel.py`**：`eval.py judge` 的底层实现，可独立重跑任意 `qa.csv`（按 `(sample_id, qi, question, expected, response)` 与 judge 签名自动断点续判，支持 `--judge-parallel N`、`--rate-limit-retry-delay`、`--stop-on-rate-limit`）。
- **`evaluation_audit.py` 与 `evaluation_settlement.py`**：面向隔离单用例服务的只读源存储与投影校验模块，通过 `NODE_AUDIT_ACCOUNT_ROOT` 扫描账户目录，核验 `expected_user_texts` 哈希、`completed_request_ids`、Outbox/DLQ 排空及向量维度/有限性。
- **`eval_retrieval.py`**：直连检索关键词覆盖率诊断脚本（注意：该历史脚本请求 `/api/v1/assemble` 端点，默认读取 `CONTEXTENGINE_URL=http://localhost:8090`）。

---

## 6. 团队共享空间浏览器 UI 与权限验收（Node.js）

`tests/e2e/` 包含基于 Node.js 内置测试运行器（`node --test`）的团队空间前端自动化测试，配套契约与门禁定义见 [`tests/e2e/shared_spaces_ux_contract.md`](../../tests/e2e/shared_spaces_ux_contract.md) 与 [`tests/e2e/premium-ui.json`](../../tests/e2e/premium-ui.json)：

| 检查项 | 命令 | 所需环境 |
| --- | --- | --- |
| JS 语法检查 | `node --check server/memory_viewer_static/spaces.js` | Node.js 20+ |
| Mock 后端全流程与布局回归 | `NODE_PATH=<puppeteer-dir> CHROME_PATH=<chrome> node --test tests/e2e/shared_spaces_browser.cjs` | Chrome/Chromium + `puppeteer`（可选 `SPACE_UI_SCREENSHOT`） |
| 真实服务浏览器端到端 | `SPACE_QA_CONFIG=/path/qa.json NODE_PATH=<puppeteer-dir> CHROME_PATH=<chrome> node --test tests/e2e/shared_spaces_live_browser.cjs` | 已部署 openGauss + AGFS；`qa.json` 含 `{url, alice_key, bob_key}`（未设置自动跳过） |
| 多用户真实权限浏览器验收 | `SPACE_QA_CONFIG=/path/qa.json CHROME_PATH=<chrome> node --test tests/e2e/shared_spaces_permissions.cjs` | `playwright-core` + Chrome；`qa.json` 含 `{url, alice_key, bob_key, carol_key, other_key}`（可选 `SPACE_QA_REPORT`） |
| memoryBot 专用身份与范围 UI 回归 | `NODE_PATH=<puppeteer-dir> CHROME_PATH=<chrome> node --test tests/e2e/memorybot_identity_browser.cjs` | Chrome/Chromium + `puppeteer`；覆盖 `MEMBER` / `ADMIN` / `ROOT` 专用身份注册、来源/知识库选择、对话与计划 |

### 迁移查看器浏览器回归

在独立目录安装 Playwright 及其 Chromium，然后从仓库根目录执行。若 Node.js 已能找到 Playwright，可省略 `NODE_PATH`。若使用现有 Chromium，可跳过浏览器安装，并将 `CHROME_PATH` 设为可执行文件的绝对路径。

```bash
browser_deps=$(mktemp -d)
npm install --prefix "$browser_deps" playwright
"$browser_deps/node_modules/.bin/playwright" install chromium
NODE_PATH="$browser_deps/node_modules" node --test tests/e2e/migration_viewer_browser.cjs
```
