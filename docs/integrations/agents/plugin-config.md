# Agent 接入配置生成

[接入总览](../README_zh.md) · [English](plugin-config_en.md) | 中文

`ogmem onboard --mode plugin` 为已安装的 Agent 生成可直接合并的 oGMemory 接入配置。oGMemory 服务由本地或容器部署独立提供；配置导出工具仅依赖 Python 标准库，不要求本机安装目标 Agent、数据库驱动或后端模型依赖，也不访问网络。

## 1. 使用示例

```bash
# OG_AUTH_API_KEY 应预先设置为服务管理员提供的 oGMemory 租户密钥
ogmem onboard --mode plugin --agent openclaw --non-interactive \
  --ogmem-url https://memory.example.com \
  --ogmem-api-key-env OG_AUTH_API_KEY \
  --account-id acct-1 --user-id user-1 --agent-id openclaw

# 导出 ZCode 原生 Hook 插件配置
ogmem onboard --mode plugin --agent zcode --non-interactive \
  --ogmem-url https://memory.example.com \
  --ogmem-api-key-env OG_AUTH_API_KEY \
  --account-id acct-1 --user-id user-1 --agent-id zcode

# 已有 Agent 没有原生适配器时，生成 Streamable HTTP MCP 配置
ogmem onboard --mode plugin --agent my-agent --non-interactive \
  --mcp-url https://memory.example.com:18091/mcp \
  --ogmem-api-key-env OG_AUTH_API_KEY \
  --account-id acct-1 --user-id user-1 --agent-id my-agent
```

不传 `--non-interactive` 时进入交互向导。显式 `--mode`、`--agent` 和连接参数优先，仅询问缺失项。未指定 Agent 的非交互 plugin 模式默认使用 `openclaw`。

## 2. 支持范围与导出产物

| `--agent`（含别名） | 产物 | 在 Agent 机器上的应用位置 |
| --- | --- | --- |
| `openclaw` | `openclaw.config.patch.json` | 合并到当前 profile 的 `openclaw.json`，仅包含 `plugins` 字段；见 [OpenClaw](openclaw.md) |
| `claude-code` / `claude` / `claude_hooks` | `claude.settings.patch.json` | 合并 `env` 字段到项目或用户的 Claude settings；见 [Claude Code](claude-code.md) |
| `codex` | `codex-plugin.json` | `~/.ogmemory/codex-plugin.json` 或 `OG_MEMORY_CODEX_CONFIG`；见 [Codex](codex.md) |
| `zcode` | `zcode-plugin.json` | `~/.ogmemory/zcode-plugin.json` 或 `OG_MEMORY_ZCODE_CONFIG`，搭配原生 Hook 插件；见 [ZCode](zcode.md) |
| `antigravity` | `antigravity-plugin.json` | `~/.ogmemory/antigravity-plugin.json` 或 `OG_MEMORY_ANTIGRAVITY_CONFIG` · [Antigravity](antigravity.md) |
| `opencode` | `opencode.config.patch.json`、`ogmemory-config.json` | 追加插件声明，并配置 `~/.config/opencode/ogmemory-config.json`；见 [OpenCode](opencode.md) |
| `deepseek-harness` / `dsh` | `ogmemory.env.sh`、`ogmemory.env.ps1` | 在启动对应 DSH profile 的进程环境加载；见 [DSH](deepseek-harness.md) |
| `hermes` | `hermes.config.patch.yaml`、`ogmemory.env.sh`、`ogmemory.env.ps1` | 合并 `memory.provider` 配置并加载环境变量；见 [Hermes](hermes.md) |
| `deepagents` / `deepagent` | `ogmemory_deepagents.py`、`ogmemory.env.sh`、`ogmemory.env.ps1` | 传给 `create_deep_agent(middleware=[...])`；见 [Deep Agents](../apis/deepagents.md) |
| `agent-plugins` | `agent-plugin.json` | `~/.ogmemory/agent-plugin.json` 或 `OGMEM_AGENT_PLUGIN_CONFIG`，搭配通用插件包；见 [通用 Agent Plugin](agent-plugins.md) |
| `mcp` 或任意未适配名称 | `mcp.config.json` | 支持 Streamable HTTP MCP 和自定义 Headers 的客户端设置；见 [MCP 接入](../apis/mcp.md) |

> 注：QwenPaw 插件通过 `qwenpaw plugin install` 与 `data/config.json` 直接配置，步骤见 [QwenPaw 对接](qwenpaw.md)。

每份导出均附带 `README.md`，说明插件获取、配置合并与验证步骤。原生插件代码必须已安装或按说明加载，JSON 配置本身不能代替插件代码。MCP 与通用插件仅提供模型按需工具，不承诺自动召回、轮次写回或压缩接管。

## 3. 参数、地址与安全约束

- `--ogmem-url`：Agent 可访问的 HTTP API 基址，**不含 `/api/v1`**。默认 `http://127.0.0.1:8090`；`--port` 可调整默认端口。
- `--mcp-url`：完整的 Streamable HTTP MCP 地址（含端口与路径）。非交互的 `mcp` / `agent-plugins` 导出必须显式提供，不从 REST 地址推断。
- `--ogmem-api-key` / `--ogmem-api-key-env`：服务鉴权二选一（`--api-key` 是后端模型密钥，不用于插件接入）。
- `--account-id`、`--user-id`、`--agent-id`：使用服务端授权的身份（未指定时默认 `acct-demo`、`u-alice`、适配器名，仅用于本地开发）。
- `--output-dir`：默认 `./ogmem-client-config/<adapter>/`。重复导出相同内容可直接复用；已有不同内容时拒绝覆盖以防误删。
- **HTTPS 强制检查**：`opencode`、`deepseek-harness`、`antigravity`、`zcode` 和 `agent-plugins` 要求非 loopback 远端地址必须使用 HTTPS，生成器会在导出时直接校验。
- 导出文件在 POSIX 下以 `0600` 权限创建（目录 `0700`），默认导出目录已加入 `.gitignore`。HTTP MCP 须开启角色控制并提供租户密钥，未提供时会写入 `<OGMEM_TENANT_API_KEY>` 占位符。

## 4. 应用与验证

导出成功仅表示配置文件已生成；安装、激活和连通状态均须在 Agent 机器侧核验：

1. 在 Agent 机器安装/加载对应插件，按导出 `README.md` 合并配置并保留现有模型、网关和其他插件设置。
2. OpenClaw 的 `contextEngine` 槽位与 Hermes 的 `memory.provider` 均为独占归属，应用前请核对现有值。
3. 按现有方式重载 Agent（Plugin 模式无专用 `ogmem start/stop`，不会修改 `config/ogmem.yaml`）。
4. 原生插件须检查 `/api/v1/health` 和召回。支持写回的插件还须验证跨会话写入与召回。MCP 须验证初始化、鉴权、工具列表与一次实际查询。
