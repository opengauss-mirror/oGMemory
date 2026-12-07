# 技能沉淀与 Agent 经验记忆指南

[特性使用指南](README_zh.md) · [文档中心](../README_zh.md) · [技能沉淀设计](../architecture/context-and-skills.md) · [Agent 记忆部署](../../deploy/agent-memory.md)

本指南说明如何在 oGMemory 中管理人工维护的 Agent Skill、启用基于执行轨迹的自动技能沉淀（Worked Examples IR），以及抽取和检索可迁移的 Agent 工具与经验记忆（`agent_memory`）。

---

## 1. 适用场景与能力区分

三类面向 Agent 能力复用的知识资产各有明确边界，可按需组合启用：

| 资产类型 | 存储位置 / 类型 | 来源方式 | 典型用途 |
| --- | --- | --- | --- |
| **人工技能（`imported`）** | `agents/{agent_id}/skills/imported/{name}` | 人工编写 `SKILL.md` 及附件，经 HTTP / MCP 校验上传 | 固化的发布检查清单、标准排障 SOP、团队共享脚本与模板。 |
| **自动沉淀技能（`generated`）** | `agents/{agent_id}/skills/generated/{name}` | 从高分执行轨迹自动提炼 Worked Examples IR 并渲染为 `SKILL.md` | 将重复出现的高质量多步操作沉淀为可同步到本地客户端的标准技能包。 |
| **工具与经验记忆（`agent_memory`）** | `tool_evidence` / `experience` | 从已定稿轨迹中抽取工具参数边界、分页约束与跨工具排障策略 | 细粒度知识单元（附 `unit_key`、`unit_revision` 与原始 `grounding`），在同类任务中精准召回。 |

---

## 2. 人工技能包的校验、上传与管理

技能包包含必填的 `SKILL.md`（含 YAML Frontmatter）以及可选的 `scripts/`、`assets/` 附属文件，支持 JSON 多文件对象或标准 ZIP 压缩包上传（单包上限 **20 MiB**）。本节使用租户管理员 alice 的 `ADMIN_KEY` 管理其名下的 `release-admin`。首次使用时，在 Memory Viewer 的「租户管理 → Agent → 注册 Agent」中填写 `release-admin`，归属用户选择 `alice`。

```bash
# 1. 构造并预校验 JSON 技能包
cat > release-skill.json <<'JSON'
{
  "data": {
    "files": [
      {
        "path": "SKILL.md",
        "content": "---\nname: release-checklist\ndescription: 执行发布前回归与安全核查\n---\n\n# 发布核查\n\n1. 执行接口回归测试。\n2. 核查服务健康状态与日志无异常。"
      },
      {
        "path": "assets/checks.json",
        "content": "{\"checks\":[\"regression\",\"health\"]}",
        "media_type": "application/json"
      }
    ]
  }
}
JSON

curl -fsS -X POST "$BASE/api/v1/skills/validate?agent_id=release-admin" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  --data-binary @release-skill.json

# 2. 安装技能（新建返回 action=create, version=1；更新改用 PUT /api/v1/skills/release-checklist）
curl -fsS -X POST "$BASE/api/v1/skills?agent_id=release-admin" \
  -H "X-API-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  --data-binary @release-skill.json

# 也可直接上传 ZIP 压缩包（<= 20 MiB）
curl -fsS -X POST "$BASE/api/v1/skills?agent_id=release-admin" \
  -H "X-API-Key: $ADMIN_KEY" -F "file=@release-checklist.zip"

# 3. 检索、读取正文与附件、删除
curl -fsS -H "X-API-Key: $ADMIN_KEY" \
  "$BASE/api/v1/skills?agent_id=release-admin&q=release&limit=10"
curl -fsS -H "X-API-Key: $ADMIN_KEY" \
  "$BASE/api/v1/skills/release-checklist?agent_id=release-admin&source=imported"
curl -fsS -H "X-API-Key: $ADMIN_KEY" \
  "$BASE/api/v1/skills/release-checklist/assets/checks.json?agent_id=release-admin"
curl -fsS -X DELETE -H "X-API-Key: $ADMIN_KEY" \
  "$BASE/api/v1/skills/release-checklist?agent_id=release-admin&source=imported"
```

安装或自动沉淀完成后，可在 Memory Viewer 左侧 **Agent Skill** 页面切换至对应 Agent，同时展开 `generated`（自动沉淀）与 `imported`（人工导入）目录，在线核对摘要、触发条件、`SKILL.md` 完整正文以及沉淀评分等元数据：

![Memory Viewer Agent Skill 视图：展示 generated 与 imported 技能目录及 SKILL.md 正文](images/viewer-skills.png)

---

## 3. 基于执行轨迹的自动技能沉淀（Worked Examples IR）

### 3.1 前置条件与服务端配置

1. **客户端轨迹上报**：在接入的原生 Agent 插件中开启完整轨迹内容采集（例如设置 `OGMEM_TRACE_CAPTURE_CONTENT=1`），确保 `tool_start`、`tool_success`、`assistant_reasoning`、`turn_end` 事件通过 `POST /api/v1/trace/events` 完整上报（演示验证建议使用脱敏或非敏感任务数据）。
2. **存储与进程约束**：多实例协同沉淀需使用 SQL 存储后端；AGFS 后端启用时须将 `service.workers` 设为 `1`。

```yaml
skills:
  sedimentation:
    enabled: true
    worked_examples_enabled: true    # 从首个成功轨迹提炼 Worked Examples IR 并渲染至 SKILL.md
    min_evidence_turns: 1
    min_distinct_sessions: 1
    turn_score_threshold: 0.85
    publish_score_threshold: 0.90
    # sync_target: ~/.agents/skills  # 可选：ogmem skill sync 默认本地同步目录
```

### 3.2 端到端体验：Agent 轨迹沉淀、同步与跨会话复用

以下步骤使用 bob 的 `USER_KEY` 与归属 bob 的 `ops-agent`。先在运行 CLI 的终端设置连接参数：

```bash
export OGMEM_HTTP_BASE_URL="$BASE"
export OGMEM_MCP_API_KEY="$USER_KEY"
export OGMEM_AGENT_ID=ops-agent
```

1. **在已对接 Agent 中完成可执行轨迹任务**：在开启 `OGMEM_TRACE_CAPTURE_CONTENT=1` 的 Agent（如 OpenClaw、Claude Code、Codex、OpenCode、DeepAgents）中执行一次包含实际工具调用的规范化任务（例如按发布核查清单读取测试报告并输出结论），正常结束该轮对话。
2. **核查候选并确认发布**：通过 `/api/v1/skill-candidates` 或 `ogmem skill candidates` 核对评分与证据轮次；达到发布阈值后，在 Memory Viewer **Agent Skill → generated** 中即可查看生成的 `SKILL.md`（见上图）。
3. **同步至本地并在新会话复用**：先执行 `ogmem skill sync --target-dir ~/.agents/skills --dry-run` 预览写入清单，确认无误后正式同步，随后在支持本地技能目录的 Agent 客户端中开启新会话执行同类任务，观察 Agent 自动加载并遵循沉淀步骤。

### 3.3 候选查询、本地同步 CLI 与 MCP 技能工具

后台 Worker 定期扫描已完成的高分轮次并生成候选技能，可通过 HTTP、CLI 或 MCP 管理：

```bash
# 查看当前 Agent 的技能候选（含证据轮次数与评估理由）
curl -fsS -H "X-API-Key: $USER_KEY" \
  "$BASE/api/v1/skill-candidates?agent_id=ops-agent"

# 使用 ogmem skill CLI 列出已发布技能（可加 --query <关键词> 检索），取返回中 source=generated 条目的 name 查看正文
ogmem skill list --limit 20
ogmem skill show "<list 返回的 generated 技能 name>" --source generated --raw
ogmem skill candidates
ogmem skill sync --target-dir ~/.agents/skills --dry-run
ogmem skill sync --target-dir ~/.agents/skills
```

- **托管清单保护**：`ogmem skill sync` 通过目标目录下的 `.ogmemory-managed-skills.json` 记录托管范围，仅同步服务端下发技能，不覆盖本地手工维护的其他技能（加 `--prune` 可清理服务端已撤回的托管技能）。
- **MCP 技能工具**：`ogm_list_skills`、`ogm_search_skills`、`ogm_read_skill`、`ogm_list_skill_candidates` 默认可用；`ogm_install_skill`、`ogm_update_skill` 需 `mcp.enable_write_tools: true`；`ogm_delete_skill` 需 `mcp.enable_delete_tools: true`。

---

## 4. Agent 工具与经验记忆（`agent_memory`）

启用 `agent_memory` 后，oGMemory 从已定稿执行轨迹自动抽取两类细粒度知识并存入对应 `agent:{agent_id}` 空间：

- **`tool_evidence`（`tool_memory`）**：记录工具参数约束、返回结构、分页游标规则与错误边界，每条知识单元携带 `unit_key`、`unit_revision` 与原始工具调用 `grounding`。
- **`experience`**：提炼跨工具、跨任务的处理策略与排障路径。

```yaml
agent_memory:
  enabled: true                      # 也可通过环境变量 OGMEM_AGENT_MEMORY_ENABLED=true 启用
```

**端到端体验方式**：
- **通过已对接 Agent 体验**：在开启轨迹上报的 Agent 中完成一次工具调用排障或带参数约束的接口操作后，待后台抽取完成，在同一 Agent 的新会话中遇到同类工具问题时，系统将自动召回相关 `tool_evidence` / `experience`；使用 MCP 客户端时也可显式调用 `ogm_query_memory`（指定 `types: ["tool_evidence"]` 或 `["experience"]`）并按返回的 `unit_key` 调用 `ogm_read_memory` 查看来源依据。
- **通过记忆前台查看**：登录 `/memory-viewer/` 进入 **记忆** 视图，展开 `ctx://{account}/agents/{agent_id}/memories/` 目录，可直接浏览 **Tools**（`tool_evidence`）与 **Experiences**（`experience`）下的知识单元正文与元数据。

**通过 HTTP API 检索并按 `unit_key` 精确读取**：

```bash
# 1. 按类型检索工具证据或任务经验
curl -fsS -X POST "$BASE/api/v1/memories/query" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","query":"分页接口游标续读约束","types":["tool_evidence"],"top_k":5}'

# 2. 按命中 URI 与 unit_key 精确读取知识单元及 grounding
curl -fsS -X POST "$BASE/api/v1/memories/read" \
  -H "X-API-Key: $USER_KEY" -H "Content-Type: application/json" \
  -d '{"agentId":"ops-agent","uri":"<命中 URI>","unit_key":"<命中 unit_key>","level":"content","max_chars":10000}'
```

完整部署拓扑与运维参数详见 [Agent 工具与经验记忆部署](../../deploy/agent-memory.md)。

---

## 5. 效果验证与常见问题排查

### 验收要点

1. **人工技能闭环**：`/api/v1/skills/validate` 通过 → 安装返回 `action: create, version: 1` → 在 Viewer **Agent Skill** 可见并能读取附件。
2. **自动沉淀与同步**：完成带工具调用的成功任务后，在 `/api/v1/skill-candidates` 核对评分与证据轮次；发布后执行 `ogmem skill sync --dry-run` 与正式同步，确认本地目标目录生成 `SKILL.md` 并在新会话中被客户端发现。
3. **工具证据溯源**：按 `unit_key` 读回 `tool_evidence` 单元，核对 `unit_revision` 及 `grounding` 与原始工具参数/返回一致。

### 常见问题排查

| 现象 | 根因与排查步骤 |
| --- | --- |
| 已上报轨迹但无技能候选生成 | 检查客户端是否已开启 `OGMEM_TRACE_CAPTURE_CONTENT=1` 并完整上报工具成功结果与 `turn_end` 事件；核对 `skills.sedimentation.enabled`、`min_evidence_turns`、`min_distinct_sessions` 与 `turn_score_threshold`。 |
| 技能已发布到 `generated`，但本地客户端未生效 | 确认已执行 `ogmem skill sync` 且 `--target-dir` 与目标客户端的技能发现路径一致（如 `~/.agents/skills`），并重启或刷新客户端技能列表。 |
| AGFS 模式下沉淀任务冲突或异常 | AGFS 后端启用自动沉淀时必须设置 `service.workers: 1`；多实例部署需切换至 SQL 存储后端。 |
| `ogm_install_skill` 或 `ogm_delete_skill` 不可用 | 检查 `ogmem.yaml` 中 `mcp.enable_write_tools` 与 `mcp.enable_delete_tools` 开关状态及调用方权限。 |
