# MCP (Model Context Protocol) 模块

> 目录: `gsuid_core/ai_core/mcp/`

本模块实现了框架对 [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) 的完整支持，包括客户端连接、工具调用、服务端暴露、配置管理和启动注册等功能。

## 架构概览

```
┌──────────────────────────────────────────────────────────┐
│                    业务模块 (调用方)                        │
│  web_search / image_understand / asr / document / video │
└──────────────────────┬───────────────────────────────────┘
                       │  调用复用函数
                       ▼
┌──────────────────────────────────────────────────────────┐
│                    utils.py (复用层)                       │
│  get_mcp_tool_id / call_mcp_tool_checked / save_binary   │
│  cleanup_tempfile / parse_binary_result / is_mcp_provider │
└──────────────────────┬───────────────────────────────────┘
                       │  内部调用
                       ▼
┌──────────────────────────────────────────────────────────┐
│               mcp_tool_caller.py (工具调用层)              │
│               call_mcp_tool()                            │
└──────────────────────┬───────────────────────────────────┘
                       │  构建客户端
                       ▼
┌──────────────────────────────────────────────────────────┐
│               client.py (MCP 客户端核心)                   │
│               MCPClient / MCPToolResult / MCPToolInfo     │
└──────────────────────┬───────────────────────────────────┘
                       │  读取配置
                       ▼
┌──────────────────────────────────────────────────────────┐
│             config_manager.py (配置管理)                   │
│             MCPConfig / MCPConfigManager / parse_mcp_tool_id │
└──────────────────────────────────────────────────────────┘
```

## 文件说明

### `__init__.py` — 模块入口

统一导出所有公共 API，外部代码只需 `from gsuid_core.ai_core.mcp import ...` 即可使用。

**导出的核心类:**
- `MCPClient` — MCP 客户端
- `MCPToolInfo` — MCP 工具信息
- `MCPToolResult` — MCP 工具调用结果

**导出的配置类:**
- `MCPConfig` / `MCPConfigManager` — 配置数据类与管理器
- `MCPToolDefinition` — 工具定义
- `mcp_config_manager` — 全局配置管理器实例
- `parse_mcp_tool_id` / `format_mcp_tool_id` — 工具 ID 解析/格式化

**导出的复用函数 (来自 utils.py):**
- `get_mcp_tool_id` — 获取并校验 MCP 工具 ID
- `call_mcp_tool_checked` — 调用 MCP 工具并自动校验错误
- `save_binary_to_tempfile` — 二进制数据保存为临时文件
- `cleanup_tempfile` — 安全删除临时文件
- `parse_binary_result` — 解析 MCP 返回的二进制数据
- `save_data_uri_to_tempfile` — DataURI 保存为临时文件
- `prepare_source_for_mcp` — 准备 MCP 所需的文件来源
- `is_mcp_provider` — 判断提供方是否为 MCP
- `MCP_PROVIDER` — MCP 提供方常量 `"MCP"`

---

### `client.py` — MCP 客户端核心

基于 [fastmcp](https://github.com/PrefectHQ/fastmcp) 实现的 MCP 客户端，支持 **stdio**、**sse** 和 **Streamable HTTP** 三种传输方式连接 MCP 服务器。

**设计原则:**
- **无状态模式**: 每次操作独立建立连接，完成后自动断开
- **完全异步**: 兼容项目的 async 架构
- **三传输模式**: 显式 `transport` 优先；否则按 url / command 推断
  （路径以 `/sse` 结尾 → sse，其它 http(s) URL → streamable_http，否则 → stdio）
- **支持三种内容类型**: TextContent / ImageContent / EmbeddedResource

**核心类:**

| 类 | 说明 |
|---|------|
| `MCPClient` | MCP 客户端：stdio（`command`+`args`+`env`）、sse / streamable_http（`url`+`headers`） |
| `MCPToolInfo` | 工具信息（name / description / input_schema） |
| `MCPToolResult` | 调用结果（content 列表 + is_error 标志 + `.text` 属性） |

**使用示例 (stdio):**
```python
client = MCPClient(
    name="MiniMax",
    command="uvx",
    args=["minimax-coding-plan-mcp"],
    env={"MINIMAX_API_KEY": "your_key"},
)
tools = await client.list_tools()
result = await client.call_tool("web_search", {"query": "Python"})
```

**使用示例 (streamable_http):**
```python
client = MCPClient(
    name="Example",
    transport="streamable_http",
    url="https://example.com/mcp",
    headers={"Authorization": "Bearer your_access_secret"},
)
tools = await client.list_tools()
result = await client.call_tool("search", {"query": "RAG"})
```

---

### `mcp_tool_caller.py` — 通用工具调用层

封装 `MCPClient` 的创建和调用流程，提供更简洁的调用接口。

**核心函数:**

| 函数 | 说明 |
|---|------|
| `call_mcp_tool(mcp_tool_id, arguments)` | 通过工具 ID 调用 MCP 工具，自动解析 ID、获取配置、构建客户端 |

**工具 ID 格式:** `"{mcp_id} - {tool_name}"`，例如 `"minimax - web_search"`

---

### `utils.py` — 复用函数模块 🆕

**解决的问题:** 各业务模块（web_search / image_understand / asr / document / video）中都存在大量重复的 MCP 模式代码，例如:
- 获取 & 校验 MCP 工具 ID
- 调用 MCP 工具 & 检查错误
- 保存二进制数据到临时文件
- 清理临时文件
- 解析 MCP 返回的二进制数据

此模块将这些重复模式统一抽象为可复用函数，减少样板代码。

**核心函数:**

| 函数 | 说明 | 替代的旧模式 |
|---|------|-------------|
| `is_mcp_provider(provider)` | 判断提供方是否为 MCP | `if provider == "MCP"` |
| `get_mcp_tool_id(config_key, feature_name)` | 获取并校验 MCP 工具 ID | `mcp_tools_config.get_config(...).data` + 判空 |
| `get_mcp_tool_details(config_key)` | 获取 details 参数映射 | — |
| `build_mcp_arguments(config_key, internal_params)` | 根据 details 映射构建 MCP 工具参数 | 手工拼接 `arguments` 字典 |
| `call_mcp_tool_checked(mcp_tool_id, arguments, feature_name)` | 调用 MCP 工具并自动校验错误 | `await call_mcp_tool(...)` + `if result.is_error` |
| `save_binary_to_tempfile(data, suffix, log_prefix)` | 二进制数据保存为临时文件 | 各模块的 `_save_xxx_to_tempfile` |
| `cleanup_tempfile(path, log_prefix)` | 安全删除临时文件 | `finally` 块中的 `os.unlink` + 异常处理 |
| `parse_binary_result(result_text, media_type)` | 解析 MCP 返回的二进制数据 | 各模块的 `_parse_xxx_result` |
| `save_data_uri_to_tempfile(data_uri, log_prefix)` | DataURI → 临时文件 | `_prepare_image_for_mcp` 中的 DataURI 分支 |
| `prepare_source_for_mcp(source, log_prefix)` | URL/路径/DataURI → 文件路径 | `_prepare_image_for_mcp` 完整函数 |

**使用示例:**
```python
from gsuid_core.ai_core.mcp.utils import (
    is_mcp_provider,
    get_mcp_tool_id,
    build_mcp_arguments,
    call_mcp_tool_checked,
    save_binary_to_tempfile,
    cleanup_tempfile,
)

# ASR 模块重构前:
if provider == "MCP":
    mcp_tool_id = mcp_tools_config.get_config("asr_mcp_tool_id").data
    if not mcp_tool_id:
        raise RuntimeError("ASR MCP 工具未配置...")
    audio_path = await _prepare_audio_for_mcp(audio_data, audio_format)
    try:
        result = await call_mcp_tool(mcp_tool_id=mcp_tool_id, arguments=arguments)
        if result.is_error:
            raise RuntimeError(f"ASR MCP 调用失败: {result.text}")
        return result.text
    finally:
        if os.path.exists(audio_path):
            try:
                os.unlink(audio_path)
            except Exception as e:
                logger.warning(...)

# ASR 模块重构后:
if is_mcp_provider(provider):
    mcp_tool_id = get_mcp_tool_id("asr_mcp_tool_id", "ASR")
    audio_path = await save_binary_to_tempfile(audio_data, f".{audio_format}", "🎤 [ASR]")
    arguments = build_mcp_arguments(
        "asr_mcp_tool_id",
        {"audio_source": audio_path, "language": language},
    )
    try:
        result = await call_mcp_tool_checked(mcp_tool_id, arguments, "ASR")
        return result.text
    finally:
        cleanup_tempfile(audio_path, "🎤 [ASR]")
```

---

### `mcp_tools_config.py` — 工具配置模块

管理各业务模块使用的 MCP 工具 ID 配置和 **details 参数映射**。每个配置项存储：

- `data`: MCP 工具 ID，格式为 `"{mcp_id} - {tool_name}"`
- `details`: 参数映射字典，将内部函数参数名映射为 MCP 工具期望的参数名

**配置键一览:**

| 配置键 | 业务模块 | 说明 | 默认 details 映射 |
|---|--------|------|------|
| `websearch_mcp_tool_id` | web_search | Web 搜索 MCP 工具 | `{"query": "params - query", "max_results": "params - max_results"}` |
| `image_understand_mcp_tool_id` | image_understand | 图片理解 MCP 工具 | `{"image_source": "params - image_source", "prompt": "params - prompt"}` |
| `asr_mcp_tool_id` | multimodal/asr | 语音转文字 MCP 工具 | `{"audio_source": "params - audio_source", "language": "params - language"}` |
| `document_extract_mcp_tool_id` | multimodal/document | 文档提取 MCP 工具 | `{"file_source": "params - file_source", "page_range": "params - page_range"}` |
| `video_extract_mcp_tool_id` | multimodal/video | 视频帧提取 MCP 工具 | `{"video_source": "params - video_source", "max_frames": "params - max_frames", ...}` |
| `video_understand_mcp_tool_id` | multimodal/video | 视频理解 MCP 工具 | `{"video_source": "params - video_source", "prompt": "params - prompt"}` |

**details 参数映射格式:**

| 值的格式 | 含义 | 示例 |
|----------|------|------|
| `"params - <内部参数名>"` | 从内部函数的参数中取值 | `"params - query"` → 取内部 `query` 参数的值 |
| 字面量 (str/int/float/bool) | 固定值，每次调用都传入 | `"custom"` / `6` / `true` |
| `null` | 跳过该参数，不传给 MCP 工具 | |

**配置文件示例** (`mcp_tools_config.json`):
```json
{
    "websearch_mcp_tool_id": {
        "type": "GsStrConfig",
        "title": "Web Search MCP 工具",
        "desc": "...",
        "data": "minimax - web_search",
        "details": {
            "query": "params - query",
            "max_results": "params - max_results",
            "search_model": "custom",
            "max": 6
        }
    }
}
```

**存储位置:** `data/ai_core/mcp_tools_config.json`

**前端 API:** 通过 `/api/ai/mcp-tools-config/` 系列接口管理

---

### `config_manager.py` — MCP 服务器配置管理器

管理用户自定义的 MCP 服务器配置（增删改查），每个配置以独立 JSON 文件存储在 `data/ai_core/mcp_configs/` 目录下。

**核心类与函数:**

| 名称 | 说明 |
|---|------|
| `MCPConfig` | MCP 服务器配置数据类（name / transport / command / args / env / url / headers / enabled / tools / tool_permissions） |
| `MCPConfigManager` | 配置管理器，提供 `add_config` / `remove_config` / `get_config` / `list_configs` 等 |
| `MCPToolDefinition` | 工具定义（name / description / parameters） |
| `parse_mcp_tool_id(tool_id)` | 解析 `"{mcp_id} - {tool_name}"` 为元组 |
| `format_mcp_tool_id(mcp_id, tool_name)` | 格式化为工具 ID 字符串 |
| `mcp_config_manager` | 全局配置管理器单例 |

**配置文件格式:**
```json
{
    "name": "MiniMax",
    "command": "uvx",
    "args": ["minimax-coding-plan-mcp"],
    "env": {"MINIMAX_API_KEY": "your_key"},
    "enabled": true,
    "register_as_ai_tools": false,
    "tools": [
        {"name": "web_search", "description": "Web search tool"}
    ],
    "tool_permissions": {"send_email": 0, "query_data": 6}
}
```

---

### `startup.py` — 启动注册模块

框架启动时，读取所有启用的 MCP 配置，连接 MCP 服务器获取工具列表，并将每个 MCP 工具动态注册为 AI 工具（ai_tools），使 AI 可以自由调用。

**注册流程:**
1. 从 `mcp_config_manager` 获取所有 `enabled` 的配置
2. 对每个配置，创建 `MCPClient` 并获取工具列表
3. 为每个 MCP 工具动态创建包装函数并注册到 `_TOOL_REGISTRY`

**核心函数:**

| 函数 | 说明 |
|---|------|
| `register_all_mcp_tools()` | 注册所有启用的 MCP 工具为 AI Tools |
| `register_single_mcp_server(mcp_id)` | 注册单个 MCP 服务器的工具 |
| `unregister_mcp_server(mcp_id)` | 取消注册指定 MCP 服务器的工具 |

---

### `server.py` — MCP Server 模块

将框架 **`_TOOL_REGISTRY` 整库**（全部 `@ai_tools`）对外暴露为 MCP 服务。

**传输（通用，无业务域耦合）:**
- **`http`（默认）**：挂载到主 FastAPI **同端口**（默认 8765）的
  `mcp_server_path`（默认 **`/api/mcp`**），Streamable HTTP。
- **`stdio`**：进程 stdin/stdout（本地子进程）。
- 旧配置 `sse` 视为 `http`。

**HTTP 健壮性（`McpHttpGuard` 与常驻生命周期任务）:**
- 挂载点是 `McpHttpGuard`，内层应用由常驻任务持有。子应用跑在
  `anyio.CancelScope(shield=True)` 内。HTTP `send` 失败（客户端断开）不回灌 SDK，
  本次请求不重放。子应用正常返回时不重建会话
- 每一代 lifespan 由同一个常驻任务进入和退出。重建不更换挂载点。关闭时先停这个任务，
  再拿重建锁并卸挂载。该任务使用空的 `contextvars.Context()`，不继承当前请求的上下文
- 状态码还没写给客户端时（没写 start，或 start 仍被护栏扣住），子应用就返回或抛错：
  护栏让常驻任务重建会话，并把同一次请求直接交给新的内层应用。重放写出完整响应时，
  客户端只看到这次结果。重放仍没有完整响应时回 **503 + JSON-RPC error**。冷却 5 秒。
  `http_app()` 失败时旧会话仍在。新会话进入失败时，旧会话已由同一任务退出，挂载还在，
  本次回 503
- 正文已经写给客户端、但没有 `more_body=false` 就返回时：状态码不能改。护栏补一个空结束块并重建，本次不重放
- 线上形态：`stateless_http` 把每请求任务 spawn 进终身 task group。任一子任务以
  非 `CancelledError` 退出时，anyio 取消这个 group。若进入 lifespan 的任务已经返回，
  取消到不了那个任务，lifespan 就停在 `yield`，group 保持 entered。之后 `start()`
  仍能成功；`started()` 把新任务挂进已取消的 scope，下一检查点就被取消，`connect()`
  关掉读流。`writer.send` → `BrokenResourceError` → SDK 记 `SSE response error` 后吞掉，
  常常已写 start。外层 `BaseHTTPMiddleware` 等不到结束块，抛 `No response returned.`，
  访问日志为 `POST /api/mcp/` 500。2026-10-20 的日志里该状态从 00:00 持续到 08:22。
  常驻任务停在 lifespan 里。scope 取消会打到它；它清掉取消计数并退出这一代，
  同一次重建由这个任务进入新会话。状态码还没写给客户端的请求会重放

**鉴权（框架零插件依赖；方向永远是插件 → 框架）:**
- `Authorization: Bearer <token>`（HTTP 入口由框架自控 ASGI 中间件 `_McpBearerAuthMiddleware` 统一校验，不依赖 FastMCP 强拦截缺失头的 `RequireAuthMiddleware`）
- 静态 `mcp_server_api_key`（框架内建）
- 插件经 ``register_mcp_token_verifier(async fn)`` 注入校验（动态生效）
- **key 或校验器任一存在即强制鉴权**（缺头回 401 `WWW-Authenticate: Bearer`，错令牌回 401 `invalid_token`）；均不存在时为开发用开放模式（不带 `Authorization` 头即可匿名连接）
- claims 须含 ``user_id``；缺 ``user_pm`` 时按最低权限 ``6`` 写入 Event
- 静态 key 成功时服务身份 ``user_pm=0``
- `api_key` / 开放模式下可委托调用方 ``user_id``（见文末「外部客户端 → 框架 MCP Server」）；
  插件校验器 claims 中的 ``auth`` 是保留字段，取值 ``api_key``/``none``/``anonymous``
  会启用委托语义，不要占用

**配置项（`MCP_SERVER_CONFIG` → `data/ai_core/mcp_server_config.json`）:**
- `enable_mcp_server` — 默认 False
- `mcp_server_transport` — `http` | `stdio`（兼容 `sse`→http）
- `mcp_server_path` — 默认 `/api/mcp`
- `mcp_server_api_key` — 可选静态服务钥

**导出规则:**
- 数据源：启动时刻 `get_registered_tools()` **快照**（热注册不会自动进 MCP 列表）
- schema：`Tool.function_schema.json_schema`
- 调用：`RunContext[ToolContext]` + `tool.function`；claims 写入 Event / extra

**核心函数:** `get_mcp_server` / `get_mcp_exported_tool_count` / `get_mcp_trigger_count`
  / `register_mcp_token_verifier` / `register_mcp_event_enricher` / `register_mcp_export_filter`
  （插件扩展点签名见 `gscore-ai-core-api` §11.1.7）

---

### `mcp_presets.py` — 预设配置

提供常见 MCP 服务提供方的预设配置，方便用户通过 WebConsole 快速添加。

**预设列表（部分）:**

| 名称 | 功能 | 启动命令 |
|---|------|---------|
| Tavily | AI 搜索 | `uvx tavily-mcp` |
| Brave Search | 隐私搜索 | `uvx brave-search-mcp` |
| Exa | 语义搜索 | `uvx exa-mcp` |
| MiniMax | 搜索 + 图片理解 | `uvx minimax-coding-plan-mcp` |
| Firecrawl | 网页抓取 | `uvx firecrawl-mcp` |
| GitHub | 代码仓库管理 | `npx @modelcontextprotocol/server-github` |
| ... | ... | ... |

---

## 调用链路

### 业务模块 → MCP 工具调用

```
业务模块 (asr/document/video/search/understand)
  │
  ├─ is_mcp_provider(provider)         # 判断是否走 MCP
  ├─ get_mcp_tool_id(config_key, name) # 获取工具 ID
  ├─ save_binary_to_tempfile(...)       # 保存临时文件 (如需)
  ├─ call_mcp_tool_checked(...)         # 调用 MCP 工具
  │     └─ call_mcp_tool(...)
  │           └─ MCPClient.call_tool(...)
  │                 └─ fastmcp.Client → MCP Server (stdio)
  ├─ parse_binary_result(...)          # 解析返回数据 (如需)
  └─ cleanup_tempfile(...)              # 清理临时文件 (finally)
```

### 外部客户端 → 框架 MCP Server

```
Claude Desktop / Cursor / 其他 MCP 客户端
  │  Authorization: Bearer <token 或 api_key>
  └─ HTTP  http://host:8765/api/mcp   （或 stdio）
        └─ FastMCP（挂载主 app）
              └─ _TOOL_REGISTRY 启动快照
                    └─ tool.function(**args)
```

**HTTP 客户端配置示例:**

```toml
[mcp_servers.gscore]
url = "http://127.0.0.1:8765/api/mcp"
http_headers = { Authorization = "Bearer <token>" }
```

用户态身份（JWT 等）由**插件**通过 `register_mcp_token_verifier` 注入；
可选会话头：`X-MCP-Group-Id` / `X-MCP-Bot-Id` / `X-MCP-User-Id`（写入 Event，无业务语义）。

**调用方 `user_id` 委托（共享连接报谁在说）:**

共享身份凭证（静态 `api_key`、开放模式）下一条连接被多人共用，
框架按以下顺序确定 `Event.user_id`：

```
工具参数 user_id > X-MCP-User-Id 请求头 > token 自身 claims
```

- `X-MCP-User-Id` 只应由**可信网关**（Bot 适配器）断言，**不能转发终端用户自报的值**：
  网关断言的 user_id 会查 `config.json` 的 `masters` / `superusers`，映射 `0 / 1 / 6` 权限
- 工具参数 `user_id` 由外部大模型填写、可被提示词诱导，与请求头不一致时固定 `user_pm=6`，不查表
- 插件专属 token（`plugin` 模式）始终锁定 claims 中的 `user_id`，两个通道都不生效
- 开放模式无鉴权：任何能访问端点的客户端都可自称任意 `user_id` 读取 `pm<=6` 的用户数据，
  不要把 `/api/mcp` 直接暴露给不可信网络

**工具侧 opt-in（docstring 声明）:**

只有工具 docstring（或 `to_ai` 桥接的触发器文档）的 `Args:` 块里写了 `user_id:` 一行，
MCP 导出 Schema 才会注入可选 `user_id` 参数；该行的文字即参数描述。
调用前框架把它从参数中弹出写入 `ev.user_id`，不透传给插件函数。
函数签名本身带 `user_id` 形参的工具视为查询目标参数，原样透传，不当作调用者身份。

## 扩展指南

### 添加新的 MCP 业务模块

1. 在 `mcp_tools_config.py` 的 `MCP_TOOLS_CONFIG` 中添加新的配置键
2. 在业务模块中导入 `utils.py` 的复用函数：
   ```python
   from gsuid_core.ai_core.mcp.utils import (
       is_mcp_provider,
       get_mcp_tool_id,
       call_mcp_tool_checked,
       save_binary_to_tempfile,
       cleanup_tempfile,
   )
   ```
3. 使用复用函数编写 MCP 分支逻辑，**不要**重复实现临时文件保存/清理/错误检查等

### 添加新的 MCP 预设

在 `mcp_presets.py` 的 `MCP_PRESETS` 列表中添加新的预设字典即可，格式参见已有预设。
