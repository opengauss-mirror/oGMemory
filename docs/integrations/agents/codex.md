# Codex 接入 oGMemory

[外部集成总览](../README_zh.md) · [Agent 插件目录](README_zh.md) · [English](codex_en.md) | 中文

Codex 原生插件（`plugins/codex/`）通过全部 11 个 Codex 生命周期 Hooks 对接远端或本机 oGMemory HTTP 服务。

## 1. 前置条件与安装

- 支持插件与 Hooks 的 Codex Desktop App 或 Codex CLI
- Python 3.11+（用于运行插件 Hook 脚本）
- 可访问的 oGMemory HTTP 服务（远端 HTTPS 或本机/WSL2 服务）

Windows Codex App 用户按以下顺序操作：准备可访问的 oGMemory 服务 → 安装插件 → 在 Windows 用户目录创建配置文件 → 完全退出并重开 App → 信任 `/hooks` 并验证跨会话记忆。

> 插件通过 HTTP 连接服务。Windows App 可连接远端服务，也可连接 WSL2 中的本机服务。本机服务部署命令在 Linux、WSL2 或 macOS 执行；Windows 与 WSL2 的用户主目录相互独立，配置文件应创建在运行 Codex App 的 Windows 用户目录中。

### 1.1 部署本机服务（可选，Linux / WSL2 / macOS）

若尚未部署远端服务，可先在本机启动 headless 服务：

```bash
git clone -b dev https://gitcode.com/opengauss/oGMemory.git
cd oGMemory
python -m pip install -e .
ogmem onboard --mode headless
ogmem start headless -d
ogmem status
```

### 1.2 安装插件

通用安装命令：

```bash
codex plugin marketplace add https://gitcode.com/opengauss/oGMemory.git --ref dev --sparse .agents/plugins --sparse plugins/codex
codex plugin add ogmemory@ogmemory
codex plugin list
```

预期列表包含 `ogmemory@ogmemory`。重启 Codex 后打开 `/hooks`，检查并信任 `ogmemory` 的 **11 个生命周期 Hook**。

> **从旧路径（`plugins/ogmemory`）升级的用户**：Codex 升级 marketplace 时会沿用最初保存的 `--sparse` 路径，不会自动检出重命名后的 `plugins/codex`。请先移除旧插件和旧 marketplace，再按新路径重新添加（该操作不会覆盖 `~/.ogmemory/codex-plugin.json`）：
>
> ```bash
> codex plugin remove ogmemory@ogmemory
> codex plugin marketplace remove ogmemory
> codex plugin marketplace add https://gitcode.com/opengauss/oGMemory.git --ref dev --sparse .agents/plugins --sparse plugins/codex
> codex plugin add ogmemory@ogmemory
> codex plugin list
> ```
>
> 完成后重启 Codex，并在 `/hooks` 中重新确认信任 11 个 Hook。

若 Windows PowerShell 提示找不到 `codex`，可使用 App 随附的 `codex.exe` 安装（CLI 与 App 须共用同一 Windows 用户及 `CODEX_HOME`，默认 `%USERPROFILE%\.codex`；若曾按旧路径 `plugins/ogmemory` 安装，先对 `$codexExe` 执行 `plugin remove ogmemory@ogmemory` 和 `plugin marketplace remove ogmemory`）：

```powershell
$codexBinRoot = Join-Path $env:LOCALAPPDATA 'OpenAI\Codex\bin'
$codexExe = Get-ChildItem -LiteralPath $codexBinRoot -Filter codex.exe -Recurse -ErrorAction SilentlyContinue |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1 -ExpandProperty FullName
if (-not $codexExe) { throw '未找到 App 随附的 codex.exe，请安装 Codex CLI。' }
& $codexExe plugin marketplace add https://gitcode.com/opengauss/oGMemory.git --ref dev --sparse .agents/plugins --sparse plugins/codex
& $codexExe plugin add ogmemory@ogmemory
& $codexExe plugin list
```

安装完成后完全退出并重新启动 Codex App，再在新任务中执行 `/hooks`。

## 2. 连接与配置

### 2.1 配置文件与环境变量

在用户主目录创建 `~/.ogmemory/codex-plugin.json`（或使用 `ogmem onboard --mode plugin --agent codex` 生成，见[接入配置生成](plugin-config.md)）：

```json
{
  "url": "https://memory.example.com",
  "api_key": "<tenant-key>",
  "account_id": "<account-id>",
  "user_id": "<user-id>",
  "agent_id": "codex"
}
```

- 远程 `url` 使用 HTTPS，末尾不含 `/api/v1`；未启用鉴权时，`api_key` 使用空字符串。
- 可通过 `OG_MEMORY_CODEX_CONFIG` 指定自定义配置文件路径；切勿提交含密钥的配置文件。
- 本机默认服务可省略配置文件，插件默认连接 `http://127.0.0.1:8090`（`account_id: "acct-demo"`、`user_id: "u-codex"`、`agent_id: "codex"`）。

Windows Codex App 配置文件创建与 WSL2 连通性测试：

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.ogmemory" | Out-Null
notepad "$env:USERPROFILE\.ogmemory\codex-plugin.json"
```

若服务部署在本机 WSL2，`url` 填写 Windows 可访问的 HTTP 地址（如 `http://127.0.0.1:8090`），先测试端口连通性：

```powershell
Test-NetConnection 127.0.0.1 -Port 8090
```

也可通过环境变量覆盖配置文件字段：

| 环境变量 | 配置字段 |
| --- | --- |
| `OG_MEMORY_URL` | `url` |
| `OG_AUTH_API_KEY` | `api_key` |
| `OG_MEMORY_ACCOUNT_ID` | `account_id` |
| `OG_MEMORY_USER_ID` | `user_id` |
| `OG_MEMORY_AGENT_ID` | `agent_id` |

### 2.2 自动记忆控制

`OGMEM_AUTO_CAPTURE` 与 `OGMEM_AUTO_RECALL` 默认均为 `true`，也可在 `codex-plugin.json` 中配置 `"auto_capture": false` / `"auto_recall": true`（环境变量优先；`1`/`true`/`yes` 为开启，修改后重启 Codex）。

- 关闭自动写入后，不缓存新提示词、不写入完成轮次，也不调用 `bootstrap`、压缩、子代理写入与 `dispose`；自动召回与 Trace 上报继续运行。
- 从开始菜单启动 Windows Codex App 时，建议将开关写入 `codex-plugin.json` 并完全重启 App。

## 3. 验证与跨会话体验

在第一个 Codex 任务中输入：

```text
请记住：Codex 插件验收码是 OG-CODEX-2026。只回复“已记录”。
```

该轮完成后新建 Codex 任务并输入：

```text
Codex 插件验收码是什么？只回复验收码。
```

预期回复 `OG-CODEX-2026`。

## 4. 生命周期与运行机制

插件通过 [`plugins/codex/hooks/hooks.json`](../../../plugins/codex/hooks/hooks.json) 接入全部 **11 个生命周期阶段**：

| Codex Hook | oGMemory 接口 | 超时 / 上下文上限 | 用途 |
| --- | --- | --- | --- |
| `SessionStart` | `/bootstrap`、`/compose` | 30s / 2500 字符 | 初始化会话并注入相关记忆 |
| `UserPromptSubmit` | `/compose` | 15s / 2500 字符 | 记录用户输入并召回当前任务记忆 |
| `PreToolUse` | `/compose` | 15s / 1800 字符 | 记录工具意图并召回相关约束 |
| `PermissionRequest` | `/trace/events` | 8s | 记录权限申请上下文 |
| `PostToolUse` | `/trace/events` | 8s | 记录有界的工具输入与输出 |
| `PreCompact` | `/prepare_compaction` | 15s | 准备提取与压缩状态 |
| `PostCompact` | `/compact` | 15s | 提交压缩状态 |
| `SubagentStart` | `/prepare_subagent_spawn`、`/compose` | 30s / 2500 字符 | 初始化子代理并注入相关记忆 |
| `SubagentStop` | `/on_subagent_ended` | 15s | 记录子代理结果并结束生命周期 |
| `Stop` | `/after_turn` | 15s | 持久化完整用户与助手轮次 |
| `SessionEnd` | `/dispose` | 3s | 刷新待处理记忆并释放会话 |

所有 11 个阶段均同步脱敏上报 `/api/v1/trace/events`。Hook 失败时 fail-open 不阻塞 Codex；注入记忆按不可信参考上下文处理。

## 5. 故障排查与维护

- **跨会话未召回**：依次检查 `/hooks` 中 11 个 Hook 是否均已信任、配置文件路径（Windows 侧为 `%USERPROFILE%\.ogmemory\codex-plugin.json`）、服务日志（`ogmem logs --service ogmem`）以及 `account_id`/`user_id`/`agent_id` 身份字段是否一致。
- **Windows App 修改配置未生效**：确认未使用仅存在于当前终端的环境变量，将开关写入 `codex-plugin.json` 后**完全退出并重开** Codex App。
- **升级 marketplace 后找不到 `ogmemory@ogmemory` 或提示缺少插件清单**：旧版本保存的 sparse 路径为 `plugins/ogmemory`，直接执行 `codex plugin marketplace upgrade` 不会检出 `plugins/codex`。请按第 1.2 节先执行 `codex plugin remove ogmemory@ogmemory` 和 `codex plugin marketplace remove ogmemory`，再以 `--sparse plugins/codex` 重新添加 marketplace 并安装插件。
- **服务不可达**：在 Windows 侧使用 `Test-NetConnection 127.0.0.1 -Port 8090` 或 `curl -fsS <url>/api/v1/health` 确认端口与 HTTPS 证书可访问。
