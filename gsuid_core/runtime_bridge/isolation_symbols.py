"""插件独立进程隔离单真值源符号表（与 worker_shim / worker_ai_shim / ai_bridge 共享）。"""

from __future__ import annotations

import sys
from typing import Dict, Optional, FrozenSet

SKIP_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        "tests",
        "test",
        "scripts",
        "skills",
        ".pytest_cache",
        "node_modules",
        "dist",
        "build",
        "e2e",
    }
)

# 与 WorkerShimMetaFinder 共享的唯一事实源：所有仅限宿主主进程使用的内部模块
HOST_INTERNAL_MODULES: Dict[str, str] = {
    "gsuid_core.ai_core.hooks": "插件挂载了 AI 主环内部 Hook 总线，需保持主进程运行",
    "gsuid_core.ai_core.kits": "插件占用或操作 AI 主环内核套件槽位，需保持主进程运行",
    "gsuid_core.ai_core.session_registry": "插件直接读写宿主内存会话注册表，需保持主进程运行",
    "gsuid_core.ai_core.inbox": "插件直接操作宿主收件箱调度对象，需保持主进程运行",
    "gsuid_core.ai_core.proactive": "插件直接操纵宿主主动发言调度器，需保持主进程运行",
    "gsuid_core.ai_core.handle_ai": "插件直接依赖宿主 AI 主对话入口，需保持主进程运行",
    "gsuid_core.ai_core.gs_agent": "插件直接构造宿主进程内 AI Agent，需保持主进程运行",
    "gsuid_core.ai_core.memory": "插件直接操作宿主内存/记忆图谱内核，需保持主进程运行",
    "gsuid_core.ai_core.persona": "插件直接操作宿主内嵌人设运行时，需保持主进程运行",
    "gsuid_core.ai_core.heartbeat": "插件直接操作宿主巡检心跳运行时，需保持主进程运行",
    "gsuid_core.ai_core.output_gate": "插件直接操作宿主输出闸门内核，需保持主进程运行",
    "gsuid_core.ai_core.approval": "插件直接操作宿主审批中心内存状态，需保持主进程运行",
    "gsuid_core.ai_core.budget": "插件直接操作宿主预算配额内核，需保持主进程运行",
    "gsuid_core.ai_core.rag.qlocal": "插件直接访问宿主本地 Qdrant 存储引擎，需保持主进程运行",
    "gsuid_core.ai_core.rag.embed": "插件直接加载宿主本地嵌入推理引擎，需保持主进程运行",
    "gsuid_core.ai_core.rag.image_rag": "插件直接访问宿主图片向量检索内部实现，需保持主进程运行",
    "gsuid_core.ai_core.planning.kanban_executor": "插件直接操纵宿主看板执行器内存循环，需保持主进程运行",
    "gsuid_core.ai_core.planning.recurring": "插件注册了宿主周期任务内存门控回调，需保持主进程运行",
    "gsuid_core.ai_core.planning.models": "插件直接读写宿主 AI 规划内部表模型，需保持主进程运行",
    "gsuid_core.ai_core.mcp.server": "插件直接接入宿主 MCP Server 内部同步钩子，需保持主进程运行",
    "gsuid_core.webconsole.session_store": "插件直接读写宿主控制台会话存储，需保持主进程运行",
    "gsuid_core.webconsole.auth_crypto": "插件直接访问宿主认证密钥环，需保持主进程运行",
    "gsuid_core.utils.database.write_gate": "插件直接操作宿主全局数据库写闸门，需保持主进程运行",
    "gsuid_core.utils.plugins_update.reload_plugin": "插件直接调用宿主热重载内核模块，需保持主进程运行",
    "gsuid_core.shutdown": "插件直接监听宿主底层关机信号（内置适配器特征），需保持主进程运行",
}

# 与 worker_ai_shim.py 单源对齐：独立 Worker 实际提供的 ai_core 模块及其可用符号（None = 真实模块）
_AGENT_NODE_SYMBOLS = frozenset(
    {
        "AgentNode",
        "register_agent_node",
        "register_tool_pack",
        "DYNAMIC_PACK",
        "TASK_BASICS_PACK",
        "INTERNAL_DATA_PACK",
        "DELIVERY_BOUNDARY",
    }
)
_AGENT_NODE_PKG_SYMBOLS = _AGENT_NODE_SYMBOLS | {"models", "registry", "tool_packs"}
_KNOWLEDGE_SYMBOLS = frozenset({"query_knowledge", "sync_knowledge"})
AI_CORE_TOP_SYMBOLS = frozenset(
    {
        "register",
        "models",
        "rag",
        "trigger_bridge",
        "image_understand",
        "planning",
        "agent_node",
        "tool_risk",
        "buildin_tools",
        "gate",
        "configs",
        "startup",
        "control",
        "resource",
        "skills",
        "ai_tools",
        "ai_entity",
        "ai_image",
        "ai_alias",
        "ai_skill",
        "on_ai_register",
        "ai_return",
        "query_knowledge",
        "sync_knowledge",
        "understand_image",
    }
)
ALLOWED_BUILDIN_TOOL_NAMES = frozenset({"visibility"})
_IMAGE_UNDERSTAND_SYMBOLS = frozenset({"understand_image", "get_current_model_capabilities", "ModelVisionCapabilities"})

WORKER_AI_SYMBOLS: Dict[str, Optional[FrozenSet[str]]] = {
    "gsuid_core.ai_core": AI_CORE_TOP_SYMBOLS,
    "gsuid_core.ai_core.gate": None,
    "gsuid_core.ai_core.models": frozenset(
        {"ToolContext", "KnowledgeBase", "KnowledgePoint", "ManualKnowledgeBase", "ImageEntity"}
    ),
    "gsuid_core.ai_core.register": frozenset(
        {
            "_ENTITIES",
            "_IMAGE_ENTITIES",
            "_TOOL_REGISTRY",
            "ai_tools",
            "ai_entity",
            "ai_image",
            "ai_alias",
            "ai_skill",
            "on_ai_register",
            "sync_knowledge",
            "unregister_entities_of_plugin",
        }
    ),
    "gsuid_core.ai_core.trigger_bridge": frozenset({"ai_return", "MockBot"}),
    "gsuid_core.ai_core.tool_risk": frozenset({"visible_to_master_operator", "check_pm", "check_high_risk_operator"}),
    "gsuid_core.ai_core.buildin_tools": ALLOWED_BUILDIN_TOOL_NAMES,
    "gsuid_core.ai_core.buildin_tools.visibility": frozenset(
        {
            "visible_to_admin",
            "visible_to_capability_only",
            "context_has_image",
            "context_has_video",
            "context_has_url",
            "visible_when_timeline_query",
        }
    ),
    "gsuid_core.ai_core.rag": _KNOWLEDGE_SYMBOLS | {"knowledge", "query"},
    "gsuid_core.ai_core.rag.knowledge": _KNOWLEDGE_SYMBOLS,
    "gsuid_core.ai_core.rag.query": _KNOWLEDGE_SYMBOLS,
    "gsuid_core.ai_core.image_understand": _IMAGE_UNDERSTAND_SYMBOLS | {"understand"},
    "gsuid_core.ai_core.image_understand.understand": _IMAGE_UNDERSTAND_SYMBOLS,
    "gsuid_core.ai_core.planning": frozenset({"runtime", "workspace"}),
    "gsuid_core.ai_core.planning.runtime": frozenset(
        {"PlanRunContext", "get_plan_context", "bind_plan_context", "reset_plan_context"}
    ),
    "gsuid_core.ai_core.planning.workspace": frozenset({"put_artifact", "read_artifact", "ArtifactSnapshot"}),
    "gsuid_core.ai_core.agent_node": _AGENT_NODE_PKG_SYMBOLS,
    "gsuid_core.ai_core.agent_node.models": _AGENT_NODE_SYMBOLS,
    "gsuid_core.ai_core.agent_node.registry": _AGENT_NODE_SYMBOLS,
    "gsuid_core.ai_core.agent_node.tool_packs": _AGENT_NODE_SYMBOLS,
    "gsuid_core.ai_core.configs": frozenset({"ai_config"}),
    "gsuid_core.ai_core.configs.ai_config": frozenset({"ai_config", "web_fetch_config"}),
    "gsuid_core.ai_core.startup": frozenset({"is_ai_core_ready", "is_ai_core_initializing", "wait_ai_core_ready"}),
    "gsuid_core.ai_core.control": frozenset({"lines"}),
    "gsuid_core.ai_core.control.lines": None,
    "gsuid_core.ai_core.resource": frozenset({"SKILLS_PATH"}),
    "gsuid_core.ai_core.skills": frozenset({"operations"}),
    "gsuid_core.ai_core.skills.operations": frozenset({"_rebuild_skills"}),
}
ALLOWED_WORKER_AI_MODULES = frozenset(WORKER_AI_SYMBOLS)

# 只读 AI 配置镜像的字段白名单，与 worker_ai_shim._WorkerReadOnlyConfig 及 AiHostStateDTO 对齐
WORKER_AI_CONFIG_KEYS: Dict[str, FrozenSet[str]] = {
    "gsuid_core.ai_core.configs.ai_config.ai_config": frozenset({"enable"}),
    "gsuid_core.ai_core.configs.ai_config.web_fetch_config": frozenset({"proxy"}),
}
ALLOWED_BUILDIN_TOOL_SUBMODULES = frozenset(
    f"gsuid_core.ai_core.buildin_tools.{name}" for name in ALLOWED_BUILDIN_TOOL_NAMES
)
KNOWN_VISIBLE_WHEN_NAMES = frozenset(
    {
        "visible_to_admin",
        "visible_to_master_operator",
        "visible_to_capability_only",
        "context_has_image",
        "context_has_video",
        "context_has_url",
        "visible_when_timeline_query",
    }
)

SYNC_HOOK_CALLS: Dict[str, str] = {
    "register_mcp_token_verifier": "注册了宿主同步 MCP Token 校验器，需保持主进程运行",
    "register_mcp_export_filter": "注册了宿主同步 MCP 导出过滤器，需保持主进程运行",
    "register_mcp_event_enricher": "注册了宿主同步 MCP 事件补全器，需保持主进程运行",
    "register_attribution_resolver": "注册了宿主同步计费归因解析器，需保持主进程运行",
    "register_embedding_provider": "注册了宿主本地 Embedding 提供方，需保持主进程运行",
    "register_image_host": "注册了宿主标准图床驱动，需保持主进程运行",
    "register_media_host": "注册了宿主标准媒体托管驱动，需保持主进程运行",
    "register_bot_platform": "注册了宿主全局 Bot 平台策略，需保持主进程运行",
}

GLOBAL_PATCH_MODULES = frozenset({"segment", "handler", "gss", "data_store"})
STDLIB_NAMES = sys.stdlib_module_names

# Worker 里自定义 visible_when 只拿得到 ctx.deps 的这些字段（WorkerToolContext）
WORKER_DEPS_FIELDS = frozenset({"bot", "ev", "extra", "parent_session_id", "allow_user_outbound", "create_by"})
# 与 ai_bridge 共享的 deps.extra 透传白名单，避免工具与 visible_when 读未透传键静默失效
FORWARDED_EXTRA_KEYS = frozenset(
    {
        "source",
        "act_as_user_id",
        "mcp_image_ids",
        "direct_user_sent",
        "run_sent_texts",
        "async_dispatch_uids",
        "disable_direct_image_injection",
    }
)
REAL_WORKER_PREDICATES = frozenset({"visible_to_admin", "visible_to_master_operator"})
REAL_WORKER_PREDICATE_FQNS = frozenset(
    {
        "gsuid_core.ai_core.buildin_tools.visibility.visible_to_admin",
        "gsuid_core.ai_core.tool_risk.visible_to_master_operator",
    }
)
STUB_WORKER_PREDICATES = KNOWN_VISIBLE_WHEN_NAMES - REAL_WORKER_PREDICATES
IMPORT_ERROR_NAMES = frozenset({"ImportError", "ModuleNotFoundError", "Exception", "BaseException"})
MIHOYO_PROVIDES = "core_mihoyo"
