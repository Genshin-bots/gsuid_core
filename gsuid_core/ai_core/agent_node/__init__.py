"""AgentNode 统一节点层：Persona 与能力代理的同构定义。

- ``models``       : ``AgentNode`` dataclass + 交付边界 / 提示词叠加层。
- ``registry``     : 统一注册表 + ``resolve_node``（自然语言 → node_id）。
- ``tool_packs``   : 工具能力族注册 / 解析（``dynamic`` / ``task_basics`` / 域族）。
- ``persona_proj`` : persona 目录 → 只读投影节点（磁盘布局零迁移）。

运行模式不进 schema：session-mode（入口，多轮 + 记忆 + 巡检）与 task-mode
（被派活，一次循环 + 交付边界）由实例化方决定。
"""

from .models import (
    DELIVERY_BOUNDARY,
    AgentNode,
    compose_task_prompt,
    compose_plain_session_prompt,
)
from .registry import (
    BUILTIN_ROSTER_NODE_IDS,
    get_node,
    list_nodes,
    resolve_node,
    register_agent_node,
    match_capability_node,
    unregister_agent_node,
    is_builtin_roster_node,
    persona_capability_spec,
    format_capability_roster,
    unregister_nodes_of_plugin,
    parse_capability_agent_spec,
    list_persona_capability_nodes,
    persona_allows_capability_agent,
)
from .tool_packs import (
    DYNAMIC_PACK,
    TASK_BASICS_PACK,
    INTERNAL_DATA_PACK,
    has_dynamic_pack,
    list_static_packs,
    register_tool_pack,
    list_capability_domains,
    resolve_pack_tool_names,
    unregister_tool_packs_of_plugin,
)
from .tool_scope import (
    NEUTRAL_PLUGINS,
    ENABLED_TOOLS_KEY,
    ToolScope,
    tool_catalog,
    get_tool_scope,
    list_known_plugins,
    parse_enabled_tools_spec,
)
from .persona_proj import get_persona_node, list_persona_nodes

__all__ = [
    "AgentNode",
    "DELIVERY_BOUNDARY",
    "compose_task_prompt",
    "compose_plain_session_prompt",
    "register_agent_node",
    "unregister_agent_node",
    "unregister_nodes_of_plugin",
    "get_node",
    "list_nodes",
    "BUILTIN_ROSTER_NODE_IDS",
    "is_builtin_roster_node",
    "match_capability_node",
    "resolve_node",
    "format_capability_roster",
    "parse_capability_agent_spec",
    "persona_capability_spec",
    "list_persona_capability_nodes",
    "persona_allows_capability_agent",
    "get_persona_node",
    "list_persona_nodes",
    "DYNAMIC_PACK",
    "TASK_BASICS_PACK",
    "INTERNAL_DATA_PACK",
    "register_tool_pack",
    "unregister_tool_packs_of_plugin",
    "resolve_pack_tool_names",
    "has_dynamic_pack",
    "list_static_packs",
    "list_capability_domains",
    "ENABLED_TOOLS_KEY",
    "NEUTRAL_PLUGINS",
    "ToolScope",
    "get_tool_scope",
    "list_known_plugins",
    "parse_enabled_tools_spec",
    "tool_catalog",
]
