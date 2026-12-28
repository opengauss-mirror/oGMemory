# DeepSeek Harness 对接指南

[外部集成总览](../README_zh.md) · [Agent 插件目录](README_zh.md) · [English Hub](README.md)

oGMemory 插件为 DeepSeek Harness（DSH）提供自动记忆召回、对话写回、全量 Trace 采集与跨会话记忆能力。

在浏览器 Web UI 中使用插件请按第 1–3 节完成安装、配置与验证；在命令行运行一次性任务请参见 [Headless](#headless)。

## 1. 前置条件与安装

### 1.1 准备 oGMemory 服务

在服务器上按照 [oGMemory 一键部署与体验指南](../../../deploy/user-quickstart/README_zh.md) 完成部署，并通过 HTTPS 发布 HTTP API。

准备以下连接信息：

| 参数 | 示例 | 用途 |
| --- | --- | --- |
| oGMemory 地址 | `https://memory.example.com` | HTTP API 基址 |
| Tenant Key | `ogm_xxx` | API 鉴权 |
| Account ID | `customer-a` | 租户标识 |
| User ID | `alice` | 记忆归属 |
| Agent ID | `customer-a-api-agent` | oGMemory 中已注册的 Agent 身份 |

访问健康检查接口，确认响应中 `status` 为 `ok`：

```bash
curl -fsS https://memory.example.com/api/v1/health
```

### 1.2 安装 DSH 并初始化 Web UI

安装 Git、Node.js `22.19.0+` 或 `24.0.0+` 以及 pnpm。已有 DSH 环境可通过 `dsh --version` 查看版本，并在 1.3 节选择对应版本的插件。新安装 `0.1.5-rc.2` 的示例：

```bash
npm install -g pnpm
npm install -g @deepseek-ai/dsh@0.1.5-rc.2
git --version
pnpm --version
dsh --version
```

DSH CLI 和核心包 `0.1.5-rc.2` 对应插件 `0.1.1`，`0.2.1-rc.2` 对应插件 `0.2.1`。

启动 Web UI 完成基础模型提供方引导和一次普通对话，完成后按 `Ctrl+C` 结束进程：

```bash
dsh --profile web
```

### 1.3 安装 oGMemory 插件到 Web profile

DSH `0.1.5-rc.2` 直接从仓库安装插件 `0.1.1`：

```bash
dsh plugin --profile web add https://gitcode.com/opengauss/oGMemory.git#dev
```

DSH `0.2.1-rc.2` 使用插件 `0.2.1` 的安装包。在本地仓库中构建安装包并用目标 DSH CLI 安装：

```bash
cd plugins/deepseek-harness
node scripts/pack.mjs 0.2.1-rc.2
dsh plugin --profile web add ./dist/opengauss-ogmemory-dsh-plugin-0.2.1.tgz
```

查看 profile 配置，确认包含 `ogmemory-lifecycle`：

```bash
dsh --profile web --dump-config
```

```text
# == @opengauss/ogmemory-dsh-plugin
id: ogmemory-lifecycle
name: '@opengauss/ogmemory-dsh-plugin'
```

## 2. 连接与配置

### 2.1 连接环境变量与启动

在启动 DSH 的运行环境中设置连接变量并启动 Web UI（也可通过 `ogmem onboard --mode plugin --agent deepseek-harness` 导出，见[接入配置生成](plugin-config.md)）：

```bash
export OGMEM_URL='https://memory.example.com'
export OGMEM_DSH_API_KEY='ogm_xxx'
export OGMEM_ACCOUNT_ID='customer-a'
export OGMEM_USER_ID='alice'
export OGMEM_AGENT_ID='customer-a-api-agent'

dsh --profile web
```

Windows PowerShell：

```powershell
$env:OGMEM_URL='https://memory.example.com'
$env:OGMEM_DSH_API_KEY='ogm_xxx'
$env:OGMEM_ACCOUNT_ID='customer-a'
$env:OGMEM_USER_ID='alice'
$env:OGMEM_AGENT_ID='customer-a-api-agent'

dsh --profile web
```

长期运行时，将这些变量写入 DSH 启动服务的环境配置。同一用户在不同会话中使用相同的 Account ID 和 User ID；不同用户使用不同的 User ID。

### 2.2 自动记忆控制与 Trace 开关

若只需召回已有记忆（只读模式），退出当前 DSH 后设置以下变量并重新启动：

```bash
export OGMEM_AUTO_CAPTURE=false
export OGMEM_AUTO_RECALL=true
dsh --profile web
```

- `OGMEM_AUTO_CAPTURE` 与 `OGMEM_AUTO_RECALL` 默认均开启（配置字段为 `autoCapture`、`autoRecall`，环境变量优先；`1`/`true`/`yes` 忽略大小写与首尾空格为开启，其余显式值关闭；修改后须重启 DSH）。
- 关闭自动写入后不启动记忆队列，已有待写入文件保留但不后台重放，重新开启后恢复处理；原有 `writebackEnabled`、`composeEnabled`、`disposeEnabled` 仍生效，须对应开关同时开启才执行。
- Trace 与显式写入工具（由 `writeToolsEnabled` 控制）保持独立。

Trace 相关配置项：

| 配置 | 默认值 | 用途 |
| --- | --- | --- |
| `traceEnabled` / `OGMEM_DSH_TRACE` | `true` | Trace 采集开关 |
| `traceCaptureContent` / `OGMEM_DSH_TRACE_CAPTURE_CONTENT` | `true` | 关闭后采集事件结构和内容长度 |
| `traceTimeoutMs` | `3000` | 单次上报超时，单位毫秒 |

`captureToolResults` 控制工具文本进入记忆写回；Trace 工具事件由上述 Trace 配置控制。

## 3. 验证与跨会话体验

### 3.1 Web UI 跨会话体验

验证前确认自动采集与召回均开启（若关闭过采集，请重新设为 `true` 并重启 DSH）：

```bash
export OGMEM_AUTO_CAPTURE=true
export OGMEM_AUTO_RECALL=true
dsh --profile web
```

在 DSH 页面新建会话，发送：

```text
请记住：我的项目发布窗口是每周四 20:00。只回复“已记住”。
```

回复后保持 DSH 运行，等待 1–2 分钟（实际处理耗时取决于模型服务与索引速度）。保持相同的 Account ID、User ID 和 Agent ID，新建会话并发送：

```text
我的项目发布窗口是什么时候？只回复时间。
```

应回答 `每周四 20:00`。展开回复的过程区查看 `上下文注入 ogmemory-lifecycle`（英文界面为 `Context injection ogmemory-lifecycle`），或在 `Trajectory` 标签页查看注入的 `<ogmemory-context>` 内容。同时满足“新会话准确回答发布窗口”和“出现 oGMemory 上下文注入”，即表示跨会话记忆验证通过。重复测试时使用新的项目名称和发布窗口。

### Headless

以下 Bash 示例使用 DSH `0.2.1-rc.2` 和插件 `0.2.1`。先配置可用的模型提供方，并准备第 1 节所列的 oGMemory 地址、Tenant Key 和身份信息。使用 AgentBench 时，用同一安装目录的 `node_modules/.bin/dsh` 管理插件和查看配置，安装、验证和运行使用相同的 `DSH_HOME`。

**安装并检查配置**：在仓库根目录中构建安装包，再将其加入 `headless` profile：

```bash
node plugins/deepseek-harness/scripts/pack.mjs 0.2.1-rc.2
dsh plugin --profile headless add ./plugins/deepseek-harness/dist/opengauss-ogmemory-dsh-plugin-0.2.1.tgz
dsh --profile headless --dump-config | grep -F ogmemory-lifecycle
```

输出中应出现 `ogmemory-lifecycle`。如果使用 DSH `0.1.5-rc.2`，安装命令为 `dsh plugin --profile headless add https://gitcode.com/opengauss/oGMemory.git#dev`。

**配置连接**：在运行任务的同一终端中设置以下变量，按提示输入 Tenant Key：

```bash
export OGMEM_URL='https://memory.example.com'
export OGMEM_ACCOUNT_ID='customer-a'
export OGMEM_USER_ID='alice'
export OGMEM_AGENT_ID='customer-a-api-agent'
read -rsp 'oGMemory Tenant Key: ' OGMEM_DSH_API_KEY && echo
export OGMEM_DSH_API_KEY
export OGMEM_AUTO_CAPTURE=true OGMEM_AUTO_RECALL=true
```

**验证跨会话记忆**：第一次运行生成新的测试项目和随机口令，并请模型记住：

```bash
project=$(node -p "require('node:crypto').randomUUID()")
marker=$(node -p "require('node:crypto').randomUUID()")
dsh --profile headless "请记住：项目 ${project} 的验收口令是 ${marker}。只回复已记住。"
```

等 oGMemory 完成本轮写回、提取和索引，再运行第二条任务（两次独立启动均省略 `--session-id`，DSH 会创建两个不同会话）：

```bash
dsh --profile headless "项目 ${project} 的验收口令是什么？只回复口令。"
printf '预期口令：%s\n' "$marker"
```

第二次输出应包含本次生成的口令，且第二个会话轨迹中的 `<ogmemory-context>` 包含同一口令。

## 4. 生命周期与运行机制

### 4.1 插件运行流程

| DSH 阶段 | oGMemory 行为 |
| --- | --- |
| 回答问题前 | 自动召回并注入相关记忆 |
| 对话轮次完成 | 后台保存对话，提取记忆并建立索引 |
| 会话结束 | 完成待写入对话的提交并清理会话状态 |

### 4.2 Trace 采集与持久化队列

- 插件默认在 `turn/end` 后读取本轮持久化事件，按顺序上报到 `/api/v1/trace/events`：用户消息、助手消息、工具开始、工具成功或失败以及 `turn_end`；会话开始和结束分别上报 `session_start`、`session_end`。
- 工具调用通过 `tool_use_id` 关联；服务端在 `turn_end` 汇总本轮 Trace。
- Trace 采用独立持久化队列，保存在会话身份目录下的 `traces` 子目录，按会话顺序发送并重试，恢复后复用事件 ID；消息和工具内容上传前脱敏，每个内容字段最多保留 10,000 字符。

## 5. 故障排查与维护

- **新会话未召回**：确认 `OGMEM_AUTO_CAPTURE=true` 与 `OGMEM_AUTO_RECALL=true` 已在重启前生效，确认两次会话使用相同的 `OGMEM_ACCOUNT_ID`/`OGMEM_USER_ID`/`OGMEM_AGENT_ID`，并在后台索引完成后另建新会话提问。
- **插件版本与 DSH 版本不匹配**：核对 `dsh --version`（`0.1.5-rc.2` 对应插件 `0.1.1`，`0.2.1-rc.2` 对应 `0.2.1`）。
- **卸载插件**：使用与安装相同的 CLI 和 profile 执行卸载：

```bash
# Web profile
dsh plugin --profile web remove @opengauss/ogmemory-dsh-plugin

# Headless profile
dsh plugin --profile headless remove @opengauss/ogmemory-dsh-plugin
```
