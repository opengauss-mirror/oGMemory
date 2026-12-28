# MCP 协议版本兼容性

[接入总览](../README_zh.md) · [MCP 接入](mcp.md) · [English](mcp-protocol-compatibility.md) | 中文

oGMemory 使用 MCP Python SDK 2.x（`mcp[cli]>=2.0.0,<3`），同时兼容两个时期的 MCP 协议规范。

| 协议版本 | 协议代际 | stdio | Streamable HTTP |
| --- | --- | --- | --- |
| `2024-11-05` | 旧版握手会话 | 支持 | 使用旧版 HTTP+SSE 端点 |
| `2025-03-26` | 旧版握手会话 | 支持 | 支持 |
| `2025-06-18` | 旧版握手会话 | 支持 | 支持 |
| `2025-11-25` | 旧版握手会话 | 支持 | 支持 |
| `2026-07-28` | 逐请求元数据（无状态） | 支持 | 支持 |

SDK 会根据客户端请求自动协商协议行为：新版请求在每次调用时携带 `2026-07-28` 元数据；旧版客户端继续使用 `initialize` 握手和协议会话。oGMemory 同时保留独立的 SSE 传输，用于兼容仍在使用已弃用 `2024-11-05` HTTP+SSE 绑定的客户端。

旧版 Streamable HTTP 会话保存在服务进程内存中，因此多 worker 部署必须为旧版客户端配置粘性路由（sticky routing）；`2026-07-28` 协议为无状态交互，不要求粘性路由。

运行协议兼容性测试：

```bash
pytest tests/unit/server/test_mcp_server.py tests/unit/server/test_mcp_security.py -q
```

参考上游规范：[MCP 版本与兼容性规范](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning)与 SDK [兼容旧版客户端指南](https://py.sdk.modelcontextprotocol.io/run/legacy-clients/)。
