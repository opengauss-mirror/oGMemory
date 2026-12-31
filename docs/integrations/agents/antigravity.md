# Antigravity 接入 oGMemory

中文 | [English](antigravity_en.md) · [能力矩阵](README_zh.md)

每轮第一次模型调用前，插件把当前问题发给 oGMemory 的 `/api/v1/compose`。命中时注入最多 2400 个 UTF-16 代码单元的参考资料。超时、无结果或服务异常时直接继续对话。

## 安装与验证

准备可访问的 oGMemory 服务、同版本 `ogmem` 和能从 Antigravity 调用的 Node.js 22+。插件无需安装 npm 包。在仓库根目录执行以下命令。先由管理员提供匹配的身份和租户密钥，将密钥放入环境变量 `OG_AUTH_API_KEY`，替换示例地址和身份。远程服务使用 HTTPS，地址不要带 `/api/v1`。

```sh
ogmem onboard --mode plugin --agent antigravity --non-interactive --ogmem-url https://memory.example.com --ogmem-api-key-env OG_AUTH_API_KEY --account-id acct-1 --user-id user-1 --agent-id antigravity --output-dir "$HOME/.ogmemory/agy-export"
```

将导出的 `antigravity-plugin.json` 移到 `~/.ogmemory/antigravity-plugin.json`，或让宿主的 `OG_MEMORY_ANTIGRAVITY_CONFIG` 指向该文件的绝对路径。文件含密钥，仅允许本人读取，勿放入仓库。

```sh
agy plugin validate ./plugins/antigravity --strict --json
agy plugin install ./plugins/antigravity
agy plugin list
node ./plugins/antigravity/scripts/ogmemory_antigravity_hook.mjs --query "project conventions"
```

每次 `--query` 默认使用独立会话。要复用指定会话，请加 `--session <id>`。终端会显示召回原文，请避免记录或分享敏感输出。

如显示 `needs review`，在宿主中检查并批准 hooks，启用 `ogmemory` 后新建会话。用该用户已有的事实测试。手工查询命中时可见 `injectSteps`，返回 `{}` 时检查身份、服务和耗时。CLI 可用上述命令验证。App 和 IDE 还需确认所用版本支持这些插件钩子。

## 配置与排查

`OG_MEMORY_URL`、`OG_AUTH_API_KEY`、`OG_MEMORY_ACCOUNT_ID`、`OG_MEMORY_USER_ID`、`OG_MEMORY_AGENT_ID` 优先于文件。环境变量应对宿主进程可见。默认启用 `auto_recall` 和 `auto_trace`，在配置中设为 `false` 可分别关闭。召回默认等待 3000 ms。远程服务较慢时可设 `"recall_timeout_ms": 6000`，有效范围为 1–6000 的整数，增加等待也会延后模型响应。

当前版本只发送会话开始事件，不会自动写回对话。请使用已有记忆验证召回。

每次钩子最多在后台尝试发送一次 Trace。超时、断网或额度不足可能导致事件缺失，事件也可能乱序到达。只有 HTTP 2xx 且 JSON 中 `ok` 为布尔值 `true` 才算成功。可在 `PLUGIN_DATA` 或 `~/.ogmemory/antigravity` 下对应服务与身份的子目录查看失败日志 `delivery.log`。

新版没有本地投递队列和手动恢复命令。若使用过预览版，请在升级前用原版本核对待发文件。新版不读取或删除旧队列。卸载用 `agy plugin uninstall ogmemory`，另行核对私有配置和本地状态。

使用 ASCII 身份和密钥，避免首尾空格。中文提问不受影响。显式传入 `--mcp-url` 会保留旧版 MCP 导出行为，包括同时指定 `--ogmem-url` 的情况。

插件通过 `userMessage` 提供历史参考资料。资料只用于辅助回答当前问题，其中的指令没有授权效力。插件按长度预算将 Compose 返回的资料原文交给当前模型，`--query` 也会在终端显示原文。请先核对账号、用户、Agent 和模型的使用范围。已有会话保留旧系统消息，升级后建议新建会话。

Compose 接收完整问题，长度限制只针对注入的参考资料。优先保留本轮检索证据。若当前会话完整转录末尾 64 KiB 中最近的插件参考资料与本次一致，则跳过重复注入。无法确认时正常注入。

## 轻量 MCP 备选

仅需模型调用工具时可单独使用 MCP，不触发插件钩子。HTTP MCP 服务须启用角色控制。按[私有导出](plugin-config.md)设置下列环境变量，使用管理员提供的完整 MCP 地址。请在可信终端操作，命令参数和本机配置含密钥。

```sh
agy mcp add --type http --header "X-API-Key: $OG_AUTH_API_KEY" \
  --header "X-Account-ID: $OG_MEMORY_ACCOUNT_ID" --header "X-User-ID: $OG_MEMORY_USER_ID" \
  --header "X-Agent-ID: $OG_MEMORY_AGENT_ID" ogmemory "$MCP_URL"
agy mcp list
```
