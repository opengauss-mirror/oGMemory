# ZCode 原生 Hook 接入指南

[外部集成总览](../README_zh.md) · [Agent 插件目录](README_zh.md) · [English](zcode_en.md) | 中文

oGMemory 原生 ZCode 插件（`plugins/zcode/`）通过 7 个 ZCode 生命周期 Hooks 提供自动记忆与已发布 Skill 召回、Stop 轮次写回、全量 Trace 采集（含工具、权限请求与失败事件）以及基于本地 SQLite 的可靠异步投递队列。如需从轨迹中抽取 Agent Memory，须在服务端显式启用，参见 [Agent Memory 部署说明](../../../deploy/agent-memory.md)。

## 1. 前置条件与安装

1. 部署 [oGMemory HTTP 服务](../apis/http-rest.md)，准备已授权的租户、用户和 Agent。开启角色控制时，使用有权访问该 Agent 的成员密钥。**非 loopback 远端地址强制使用 HTTPS**（本地 SSH 转发可使用 `127.0.0.1`/`localhost`/`::1` HTTP）。
2. 确认 ZCode 可执行 `python`（Python 3.10+ 且内置 `sqlite3`）。若系统解释器名称为 `python3` 或其他路径，请将 `plugins/zcode/hooks/hooks.json` 中的 `command` 改为该解释器的绝对路径。
3. 将以下插件与 Hooks 配置合并到 `~/.zcode/cli/config.json`（保留已有插件目录与设置），完成后启动新任务生效：

```json
{
  "plugins": {
    "enabled": true,
    "dirs": ["/absolute/path/to/oGMemory/plugins/zcode"]
  },
  "hooks": {
    "enabled": true
  }
}
```

## 2. 连接与配置

### 2.1 导出配置文件与环境变量

通过 CLI 导出私有配置文件（见[接入配置生成](plugin-config.md)）：

```bash
ogmem onboard --mode plugin --agent zcode --non-interactive \
  --ogmem-url https://memory.example.com \
  --ogmem-api-key-env OG_AUTH_API_KEY \
  --account-id acct-1 --user-id u-zcode --agent-id zcode
```

将生成的 `zcode-plugin.json` 放到 `~/.ogmemory/zcode-plugin.json`，或通过 `OG_MEMORY_ZCODE_CONFIG` 指定私有路径（`OG_MEMORY_URL`、`OG_AUTH_API_KEY`、`OG_MEMORY_ACCOUNT_ID`、`OG_MEMORY_USER_ID`、`OG_MEMORY_AGENT_ID` 环境变量优先于 JSON）。

### 2.2 功能开关与队列参数

| 环境变量（JSON 同名字段） | 默认值 | 说明 |
| --- | --- | --- |
| `OGMEM_AUTO_RECALL`（`auto_recall`） | `true` | 开启记忆与已发布 Skill 自动召回 |
| `OGMEM_AUTO_CAPTURE`（`auto_capture`） | `true` | 开启 `Stop` 对话写回 |
| `OGMEM_AUTO_TRACE`（`auto_trace`） | `true` | 开启 canonical Trace 采集 |
| `OGMEM_TRACE_CAPTURE_CONTENT`（`trace_capture_content`） | `true` | 开启脱敏后的 Trace 正文（单字段截断 12,000 字节，单包上限 63,000 字节） |
| `OGMEM_FORCE_EXTRACT_ON_STOP`（`force_extract_on_stop`） | `false` | 关闭每次 Stop 强制抽取；显式记忆请求关键词仍可触发强制抽取 |
| `OGMEM_ZCODE_QUEUE_LIMIT` | `10000` | 每个服务身份在本地队列中最多保留的待送记录数 |
| `OGMEM_ZCODE_RETENTION_DAYS` | `7` | 本地已完成记录与轮次关联的保留天数 |
| `ZCODE_PLUGIN_DATA` | `~/.ogmemory/zcode` | SQLite 队列文件（`state.sqlite`）与 `delivery.log` 存放目录 |

## 3. 验证与跨会话体验

命令行快速验证召回连通性：

```bash
python plugins/zcode/scripts/ogmemory_zcode_hook.py --query "查询关键词" --session zcode-test
```

端到端跨会话验收：

1. 在一个 ZCode 会话中让 Agent 调用工具并记住一条带唯一标识的事实。
2. 检查服务端工具事件、轮次归档与抽取状态，等待索引完成后在独立新会话中提问验证跨会话召回。
3. 若已启用 Agent Memory，核对已完成 Trace 对应的 Agent 经验提取结果。

## 4. 生命周期与运行机制

### 4.1 7 个 Hook 映射（`plugins/zcode/hooks/hooks.json`）

所有 Hook 统一调用 `${ZCODE_PLUGIN_ROOT}/scripts/ogmemory_zcode_hook.py`（单次超时 `7500 ms`）：

| ZCode Hook | 自动召回 | Trace `event_type` | 对话写回行为 |
| --- | --- | --- | --- |
| `SessionStart` | 调用 `/compose` 注入会话起始上下文 | `session_start` | 清理超期队列记录 |
| `UserPromptSubmit` | 调用 `/compose` + `/skills?q=...`（若最高分 `>= 0.20` 同步读取正文，上限 2400 字符 / 9600 字节） | `user_message` | 在本地队列暂存当前轮次 `prompt` |
| `PreToolUse` | — | `tool_start` | — |
| `PermissionRequest` | — | `permission_request` | — |
| `PostToolUse` | — | `tool_success` | — |
| `PostToolUseFailure` | — | `tool_failure` | — |
| `Stop` | — | `turn_end` | 将本轮用户与助手消息入队提交 `/after_turn`（同轮次多次 Stop 时用户消息仅随首次提交；命中 `remember`/`记住`/`记下`/`保存到记忆` 时自动置 `forceExtract: true`） |

### 4.2 本地 SQLite 双通道异步队列

- 写回与 Trace 在 `state.sqlite` 中分通道排队，并由分离的后台 `--drain` worker 异步发送，避免阻塞 ZCode 主交互。
- 网络或服务端瞬时故障后，后续任意 Hook 会自动拉起 worker 重试。

## 5. 故障排查与维护

- **因配置或权限错误导致投递暂停**：修正 `zcode-plugin.json` 或密钥后，使用同一环境与 `ZCODE_PLUGIN_DATA` 执行手动恢复：
  ```bash
  python plugins/zcode/scripts/ogmemory_zcode_hook.py --resume-delivery
  ```
- **查看投递日志**：检查 `<ZCODE_PLUGIN_DATA>/delivery.log`（默认 `~/.ogmemory/zcode/delivery.log`）。
- **Hook 执行失败**：确认 `plugins/zcode/hooks/hooks.json` 中的 Python 路径指向带 `sqlite3` 的 Python 3.10+ 解释器，且非 loopback 地址已配置为 HTTPS。
