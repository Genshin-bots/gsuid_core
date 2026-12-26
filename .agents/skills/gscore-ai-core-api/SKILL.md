---
name: gscore-ai-core-api
description: >-
  早柚核心AI插件API速查手册。插件对接 gsuid_core.ai_core 接口、查签名/参数/返回值时优先读取（API 参考手册；插件开发流程见 gscore-plugin-development）。
  覆盖：import 速查、@ai_tools 签名与检索面（covers/aliases/visible_when/background/approval）、工具分类与 MAIN_AGENT_CORE_TOOLS 永冻核 + find_tools/call_tool、
  to_ai/ai_return/MockBot/RM 资源句柄（img_/fil_/res_）与 send_message_by_ai、create_agent、ai_entity/add_manual_knowledge/ai_alias/ai_image、
  内置工具与 Kanban/AgentNode 能力代理/self_model/审批中心、Persona/Memory/AIScheduledTask、注册表反射与 ToolContext 类型、
  MCP 客户端与 Server 三钩子（token_verifier/event_enricher/export_filter）、图片理解/Web Search/Web Fetch/Meme、register_embedding_provider。
---

# GsCore AI Core 插件 API 速查手册

> **职责边界**：本手册提供 `gsuid_core.ai_core.*` 面向插件作者的精确接口签名、参数与类型速查；插件接 AI 的工程流程见 [`gscore-plugin-development`](../gscore-plugin-development/SKILL.md)，框架内部实现见 [`gscore-development`](../gscore-development/SKILL.md)。按需读取下方 `references/` 子文档（运行时调 `read_skill_resource`），勿一次性全量载入。

## 章节导航与查阅路径

| 章节 | 核心接口与类型 | 参考文档 |
|------|----------------|----------|
| 一 | 模块导入速查：工具注册、触发器桥接、Agent、MCP、嵌入、Persona、Memory、RAG 完整 `import` 块 | [01-import-cheatsheet.md](./references/01-import-cheatsheet.md) |
| 二 | `@ai_tools` 装饰器：完整签名、`covers`/`aliases` 检索面、函数签名注入、`check_func`、`background`、`approval` | [02-ai-tools-decorator.md](./references/02-ai-tools-decorator.md) |
| 三 | 工具分类系统：`_TOOL_REGISTRY` 结构、永冻通道核与按需调用架构、插件分类选择 | [03-tool-categories.md](./references/03-tool-categories.md) |
| 四 | 触发器桥接：`to_ai`、`ai_return`、`MockBot`、`send_message_by_ai`、`RM` 资源句柄与权限校验 | [04-trigger-bridge.md](./references/04-trigger-bridge.md) |
| 五 | `create_agent` 与运行参数：`create_agent`、`GsCoreAIAgent.run()`、`get_main_agent_tools`、`handle_inbox_turn` | [05-create-agent.md](./references/05-create-agent.md) |
| 六 | 知识库、别名与图库：`ai_entity`、`add_manual_knowledge`、`ai_alias`（含 `scope`）、`ai_image` | [06-knowledge-and-alias.md](./references/06-knowledge-and-alias.md) |
| 七 | 内置工具与编排：`search_cognition`、`read_handle`、`attach_article`、`render_chart_spec`、Kanban、`AgentNode`、`self_model`、审批中心 | [07-builtin-tools.md](./references/07-builtin-tools.md) |
| 八 | Persona 与记忆系统：`Persona`、`build_persona_prompt`、`memory_config`、`dual_route_retrieve`、`observe` | [08-persona-and-memory.md](./references/08-persona-and-memory.md) |
| 九 | 定时任务数据模型：`AIScheduledTask` 字段与查询接口 | [09-scheduled-tasks.md](./references/09-scheduled-tasks.md) |
| 十 | 注册表反射与类型：`get_registered_tools`、`get_all_tools`、`ToolBase`、`ToolContext`、`KnowledgeBase`/`KnowledgePoint`、`ImageEntity`、`CheckFunc` | [10-registry-and-types.md](./references/10-registry-and-types.md) |
| 十一 | 外部集成与多模态：MCP（含 Server 三钩子）、图片理解、Web Search（AnySearch 默认 + 多源）、Web Fetch（Jina 默认）、Meme | [11-mcp-image-search-and-meme.md](./references/11-mcp-image-search-and-meme.md) |
| 十二 | 嵌入 Provider 注册表：`register_embedding_provider`、`EmbeddingProviderEntry`、懒 import 工厂与自动降级 | [12-embedding-provider.md](./references/12-embedding-provider.md) |
| 十三 | 端到端示例与 FAQ：工具注册、结构化输出 Agent、插件入口组织及 6 条高频答疑 | [13-full-examples-and-faq.md](./references/13-full-examples-and-faq.md) |

- **查阅直达**：首次接入复制导入 `01`；注册工具 `02 + 03`（已有用户命令改 AI 优先走 `04`）；子任务与能力代理 `05 + 07 §7.8`；知识/别名/图库/嵌入后端 `06 + 12`；MCP 扩展与联网多模态 `11`；查类型与反射 `10`。

## 核心 API 契约速查

- **`to_ai` 与 `@ai_tools` 互斥**：同一函数严禁混用。支持用户命令直发的功能一律在 `@sv.on_xxx` 填 `to_ai` 并在数据层调 `ai_return()`；仅纯 AI 内部工具用 `@ai_tools`（必须 `async def`，`RunContext[ToolContext]` / `Bot` / `Event` 自动注入不暴露给 LLM，见 [§02](./references/02-ai-tools-decorator.md)、[§04](./references/04-trigger-bridge.md)）。
- **永冻通道核与唯一召回面**：主会话 `tools[]` 首轮拍定后跨轮永冻 `MAIN_AGENT_CORE_TOOLS`（12 项，以 `interaction_scaffold.py` 为准，含 `find_tools` / `call_tool` / `send_message_by_ai` / `schedule_task` / `load_skill` 等）。插件工具不直接进 `tools[]`，由向量/BM25 命中注入当轮种子提示，或经 `find_tools` 查契约后由 `call_tool(tool_name, arguments_json)` 统一鉴权执行。`context_tags` 已废弃无效，**`name + docstring + covers + 带领域前缀的 aliases` 是唯一召回面**（[§02](./references/02-ai-tools-decorator.md)、[§03](./references/03-tool-categories.md)）。
- **`category` 归属与隔离**：`self` / `buildin` / `meta` 为框架特权类（插件声明会自动降级为 `common`）；`media`（`render_*` / `find_images`）由 `render_agent` 白名单独占，对交互主人格剥离；`default` 供能力节点在 `tool_names` 挂载（[§03](./references/03-tool-categories.md)、[§07](./references/07-builtin-tools.md)）。
- **`MockBot` 逐段拦截与 `RM` 句柄**：AI 调触发器时 `MockBot` 代理 `bot.send`——纯文字自动收集回传 AI；图片/音视频经 `RM.register*` 登记返回 `img_` / `aud_` / `vid_`；`Message(type="file")`（≤10MB）登记 `fil_`；图文混合列表逐段登记媒体并收集文字。`RM` 提供异步接口 `aregister` / `aregister_audio` / `aregister_video` / `aregister_file` / `apeek` / `ahas`，兼容主进程与独立子进程（独立子进程内同步 `RM.peek`/`RM.has` 对宿主侧资源会报错）。AI 据此决定是否调 `send_message_by_ai(image_ids=..., file_ids=...)` 出站（出站文本强制过 `pre_send_gate(channel="tool")`，见 [§04](./references/04-trigger-bridge.md)、[§07](./references/07-builtin-tools.md)）。
- **`create_agent`、Kanban 与 `AgentNode` 能力代理**：`create_agent` 应在模块级初始化一次后复用 `.run(user_message=...)`（支持 `output_type=BaseModel`）；多数据点出图委派 `create_subagent(agent_profile="render_agent")`；复杂多步业务由插件 `register_agent_node(AgentNode(...))` 注册无人格节点，供 `evaluate_agent_mesh_capability` → `register_kanban_task` 或 `create_subagent` 调度（真实 `task_id` 由框架代管，不暴露给 LLM，见 [§05](./references/05-create-agent.md)、[§07](./references/07-builtin-tools.md)）。
- **知识、别名与 `self_model` 分离注入**：`ai_entity` 启动时按 `_hash` 自动增量同步向量库，`add_manual_knowledge` 需手动调向量库 API；`ai_alias(..., scope="...")` 同时服务记忆抽取实体对齐与检索消歧（[§06](./references/06-knowledge-and-alias.md)）。`self_model` 四字段慢变块由 `build_self_cognition_context(..., include_relationship=False)` 在建会话时固化进 `system_prompt` 前缀，单用户关系行由 `build_relationship_context` 每轮注入 user 侧（[§07 §7.9](./references/07-builtin-tools.md)）。
- **MCP、搜索抓取与嵌入扩展**：MCP 工具 ID 格式为 `{mcp_id} - {tool_name}`（`parse_mcp_tool_id` / `format_mcp_tool_id`）；插件可在 `__init__.py` 顶层注册 `register_mcp_token_verifier`（须含 `user_id`）、`register_mcp_event_enricher`、`register_mcp_export_filter` 定制 MCP Server。`web_search()` 默认 `AnySearch`（可匿名）+ `error_switch` 多源热切；`fetch_webpage_as_markdown` 默认 `Jina Reader`（[§11](./references/11-mcp-image-search-and-meme.md)）。`register_embedding_provider` 重依赖须放在 `factory` 内懒 import，不可用时自动降级 `local`（[§12](./references/12-embedding-provider.md)）。

## 关联资源

- **同仓规范与专题**：代码红线 [`AGENTS.md`](../../../AGENTS.md) · 消息完整生命周期 [`docs/AI_AGENT_LIFECYCLE_SEQUENCE.md`](../../../docs/AI_AGENT_LIFECYCLE_SEQUENCE.md) · 记忆系统 [`docs/MEMORY_SYSTEM.md`](../../../docs/MEMORY_SYSTEM.md) · HTML 出图规范 [`docs/TAKUMI_HTML_GUIDE.md`](../../../docs/TAKUMI_HTML_GUIDE.md)。
- **关联技能**：插件开发工作流 [`gscore-plugin-development`](../gscore-plugin-development/SKILL.md) · 框架内部实现 [`gscore-development`](../gscore-development/SKILL.md) · 适配器协议 [`gscore-adapter-development`](../gscore-adapter-development/SKILL.md)。
