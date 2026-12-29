# 一、模块导入速查

> **核心模块路径**：`gsuid_core/ai_core/`
>
> 本章把 AI Core 给插件暴露的所有 public API 按模块归类，**复制即用**。
> 大多数插件只需要 import 极少量符号；这里列全是为方便查阅。

## 1.1 工具注册装饰器

```python
from gsuid_core.ai_core.register import (
    ai_tools,                # 工具注册装饰器
    ai_entity,               # 知识库注册
    ai_alias,                # 别名注册
    ai_image,                # 图片实体注册
    add_manual_knowledge,    # 手动知识添加
    update_manual_knowledge, # 手动知识更新
    delete_manual_knowledge, # 手动知识删除
    get_manual_entities,     # 获取所有手动知识
    get_manual_entity,       # 获取指定手动知识
    get_registered_tools,    # 获取所有已注册工具（按分类）
    get_all_tools,           # 获取所有已注册工具（平铺结构）
)
```

详见 [§6 知识库与别名](./06-knowledge-and-alias.md)、[§10 注册表 + 类型](./10-registry-and-types.md)。

## 1.2 触发器 → AI 工具桥接

```python
from gsuid_core.ai_core.trigger_bridge import (
    ai_return,               # 在触发器函数内向 AI 返回纯文本中间结果
)
```

详见 [§4 触发器桥接](./04-trigger-bridge.md)。

## 1.3 Agent 创建

```python
from gsuid_core.ai_core.gs_agent import (
    create_agent,           # 创建临时 Agent
)

from gsuid_core.ai_core.rag.tools import (
    get_main_agent_tools,   # 获取主Agent工具列表
)
```

详见 [§5 `create_agent` 与 Agent 架构](./05-create-agent.md)。

## 1.4 AI 聊天入口

```python
from gsuid_core.ai_core.handle_ai import handle_inbox_turn
```

详见 [§5.4 `handle_inbox_turn`](./05-create-agent.md)。

## 1.5 工具上下文与 PydanticAI

```python
from gsuid_core.ai_core.models import ToolContext

from pydantic_ai import RunContext
```

详见 [§10.1 `ToolContext`](./10-registry-and-types.md)、[§2.3 函数签名模式](./02-ai-tools-decorator.md)。

## 1.6 数据模型

```python
from gsuid_core.ai_core.models import (
    KnowledgeBase,       # 知识库基类
    KnowledgePoint,      # 知识点（插件注册）
    ManualKnowledgeBase, # 手动知识
    ImageEntity,         # 图片实体
    ToolBase,            # 工具元数据
)
```

详见 [§10.2–10.6 类型定义](./10-registry-and-types.md)。

## 1.7 MCP 工具集成

```python
from gsuid_core.ai_core.mcp import (
    MCPClient,               # MCP 客户端
    MCPToolInfo,             # MCP 工具信息
    MCPToolResult,           # MCP 工具调用结果
    MCPConfig,               # MCP 配置数据类
    MCPToolDefinition,       # MCP 工具定义
    MCPConfigManager,        # MCP 配置管理器
    mcp_config_manager,      # 全局 MCP 配置管理器单例
    MCP_PRESETS,             # MCP 预设配置列表
    parse_mcp_tool_id,       # 解析 MCP 工具 ID
    format_mcp_tool_id,      # 格式化 MCP 工具 ID
    register_all_mcp_tools,  # 注册所有 MCP 工具
    register_single_mcp_server,  # 注册单个 MCP 服务器
    unregister_mcp_server,   # 注销 MCP 服务器
    get_mcp_server,          # 获取 MCP Server 实例
    get_mcp_trigger_count,   # 获取 MCP 触发器注册数量
    get_mcp_exported_tool_count,     # MCP Server 已导出工具数
    register_mcp_token_verifier,     # MCP Server：Bearer 校验
    unregister_mcp_token_verifier,
    register_mcp_event_enricher,     # MCP Server：Event 会话补全
    unregister_mcp_event_enricher,
    register_mcp_export_filter,      # MCP Server：工具导出过滤
    unregister_mcp_export_filter,
)

from gsuid_core.ai_core.mcp.mcp_tool_caller import (
    call_mcp_tool,           # 通用 MCP 工具调用
)

from gsuid_core.ai_core.mcp.mcp_tools_config import (
    mcp_tools_config,        # MCP 工具配置（websearch/image_understand）
)
```

详见 [§11.1 MCP 工具集成](./11-mcp-image-search-and-meme.md)。

## 1.8 Image Understand 图片理解与模型识图能力

```python
from gsuid_core.ai_core.image_understand import (
    understand_image,                # 统一图片理解接口（纯文本模型降级转述）
    get_current_model_capabilities,  # 查询当前模型 provider 与是否支持原生识图
    ModelVisionCapabilities,         # 返回值只读快照（provider, supports_image）
)
```

详见 [§11.2 Image Understand](./11-mcp-image-search-and-meme.md)。

## 1.8b Planning 任务产物与状态门面

```python
from gsuid_core.ai_core.planning.workspace import (
    put_artifact,        # 登记任务产物（set_as_output=True 时同时绑定当前任务输出）
    read_artifact,       # 按 res_ 句柄读取产物（传 ctx 时内置跨树鉴权，越权抛 PermissionError）
    ArtifactSnapshot,    # 产物只读快照（主进程与独立子进程通用，勿直连 planning.models ORM）
)
from gsuid_core.ai_core.planning.kanban import (
    get_task_status,     # 按 task_id 查询任务状态字符串（不存在返回 None）
)
```

详见 [§7.7 Kanban 任务编排工具](./07-builtin-tools.md)。

## 1.9 Web Search / Web Fetch

```python
from gsuid_core.ai_core.web_search.search import (
    web_search,              # 统一搜索接口（AnySearch 默认 + 多源策略）
    web_search_with_context, # 带上下文的搜索接口
)

from gsuid_core.ai_core.web_fetch import (
    fetch_webpage_as_markdown,  # 统一抓取（Jina 默认；可选 DeepSeek / Exa / AnySearch / Keenable / local）
)
```

详见 [§11.3 Web Search](./11-mcp-image-search-and-meme.md)、[§11.3b Web Fetch](./11-mcp-image-search-and-meme.md)。

## 1.10 内置工具（按 category 分类）

```python
from gsuid_core.ai_core.buildin_tools import (
    # --- Self 工具 (category="self") --- 保底池，无条件全部加载
    # 只有主Agent能调用，用于核心操作；self 白名单再收敛到发送/定时创建
    send_message_by_ai,         # 发送消息给用户
    schedule_task,              # 定时任务统一创建入口（mode="once"/"interval"）

    # --- Buildin 工具 (category="buildin") --- 保底池，无条件全部加载
    search_cognition,           # 回想（记忆/偏好/知识/落盘/产物）
    # read_handle 在 planning.tool_output_tools，启动随 planning 注册（非本模块导出）
    web_search_tool,            # Web搜索
    web_fetch_tool,             # 网页抓取（转Markdown）
    get_self_info,              # 获取完整自我认知（身份/能力边界/主人）
    state_get, state_set, state_delete, state_list, state_append,
    render_html_to_image,       # media；主路径经 create_subagent(render_agent)

    # --- Common 工具 (category="common") --- 向量检索按需
    get_period_overview, lookup_person_memory,
    remember_user_alias, forget_user_alias, list_group_members,
    search_image, get_self_persona_info, set_user_favorability, create_subagent,
    collect_meme, search_meme,
    list_scheduled_tasks, query_scheduled_task, modify_scheduled_task,
    cancel_scheduled_task, pause_scheduled_task, resume_scheduled_task,
    create_persistent_agent_tool, send_agent_task_tool, list_agents_tool, stop_agent_tool,

    # --- Media 工具 (category="media") --- 出图（render_agent 白名单；主人格 exclusive 剥离）
    render_card,                # 固定 JSON 布局卡片
    render_markdown_to_image,   # Markdown 出图
    render_chart_spec,          # 声明式图表 → 内联 SVG（line/bar/hbar/pie；series+图例+signed）

    # --- Default 工具 (category="default") ---
    get_current_date,           # 获取当前日期时间
    _get_current_date,          # 能力代理用当前日期时间
)
```

每个工具的**完整签名**见 [§7 内置工具大全](./07-builtin-tools.md)。

## 1.11 RAG / 向量检索

```python
from gsuid_core.ai_core.rag import (
    init_embedding_model,
    sync_knowledge,
    query_knowledge,
    sync_images,
    search_images,
    search_and_load_image,
    init_knowledge_collection,
    init_image_collection,
    get_reranker,
    rerank_results,
)
```

> 嵌入 Provider 扩展点见 [§12 嵌入 Provider 注册表](./12-embedding-provider.md)。

## 1.12 Persona 角色系统

```python
from gsuid_core.ai_core.persona import (
    Persona,
    PersonaMetadata,
    PersonaFiles,
    build_persona_prompt,
    load_persona,
    save_persona,
    list_available_personas,
    get_persona_metadata,
    get_persona_image_path,
    get_persona_avatar_path,
    get_persona_audio_path,
    persona_config_manager,
)
```

详见 [§8.1 Persona 角色系统](./08-persona-and-memory.md)。

## 1.13 Memory 记忆系统

```python
from gsuid_core.ai_core.memory import (
    memory_config,
    ScopeType,
    make_scope_key,
    observe,
    get_observation_queue,
    ObservationRecord,
    dual_route_retrieve,
    MemoryContext,
    get_ingestion_worker,
)
```

详见 [§8.2 Memory 记忆系统](./08-persona-and-memory.md)。

## 1.14 Statistics 统计系统

```python
from gsuid_core.ai_core.statistics import (
    statistics_manager,         # 统计管理器单例，所有 record_* 方法都在此对象上
)
```

## 1.15 Scheduled Task 模型

```python
from gsuid_core.ai_core.scheduled_task import AIScheduledTask
```

详见 [§9 Scheduled Task 定时任务](./09-scheduled-tasks.md)。

## 1.11 AgentNode 统一节点层（能力代理 / 编排）

```python
from gsuid_core.ai_core.agent_node import (
    AgentNode,                  # 统一节点数据类（persona 与能力代理同构）
    register_agent_node,        # 注册节点（插件业务节点入口）
    unregister_agent_node,      # 移除节点
    get_node,                   # 按 node_id 查（含 persona 投影回落）
    list_nodes,                 # 列出节点（include_persona=True 并入 persona 投影）
    resolve_node,               # 自然语言 hint → node_id
    TASK_BASICS_PACK,           # "task_basics" 工具能力族名（建议业务节点必挂）
    DYNAMIC_PACK,               # "dynamic" 五层自动装配族名
    register_tool_pack,         # 注册自定义静态工具能力族
)

# task-mode 运行入口（Kanban 调度器调用；插件一般不直接调）
from gsuid_core.ai_core.capability_agents import run_capability_agent

# 旧 API 兼容层（已废弃，下个大版本移除，勿在新代码使用）
from gsuid_core.ai_core.capability_agents import (
    CapabilityAgentProfile,     # 【废弃】旧画像 dataclass（自动转 AgentNode）
    register_capability_agent,  # 【废弃】兼容注册入口
)
```

> 新代码请统一用 `AgentNode` + `register_agent_node`。

## 1.12 统一审批中心

```python
from gsuid_core.ai_core.approval import (
    submit,                     # 提交审批 / 交互请求
    resolve,                    # 裁决（定位 + 权限校验 + 领域回调）
    register_approval_category, # 注册自定义审批领域（on_resolve 回调）
    set_full_access,            # 「完全访问」豁免开关（仅 user 级 approval）
    is_full_access,
    has_pending,                # 内存快判（visible_when 谓词用）
    AIApprovalRequest,          # 审批请求表模型
)
```

LLM 侧配套工具（`buildin_tools/approval_tools.py`，随框架注册）：
`check_approval` / `list_pending_approvals`（查状态 / 列表；不批准）、
`ask_user` / `request_user_approval` / `request_master_approval`（审批交互能力族）。
工具强制审批用 `@ai_tools(approval="user"|"master")` 声明，见 [§2](./02-ai-tools-decorator.md)。
