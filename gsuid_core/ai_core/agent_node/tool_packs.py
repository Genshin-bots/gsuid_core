"""工具能力族（tool packs）注册与解析。

一个 pack = 一组可整体挂载到 AgentNode 的工具。三类来源：

- ``dynamic``：**标记族**——运行时分层自动装配（保底池 + 状态池 + 驻留池 +
  向量检索 + find_tools 渐进暴露），由 gs_agent 逐轮执行，不在此解析。
- 静态族：``register_tool_pack`` 显式注册的名单（框架内置 ``task_basics``）。
- capability_domain 族：pack 名命中某 ``@ai_tools(capability_domain=...)`` 时
  整族解析（如 "定时任务"）。
"""

from typing import Dict, List

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.runtime_bridge.caller_resolve import PluginOwner, capture_plugin_owner

DYNAMIC_PACK = "dynamic"
TASK_BASICS_PACK = "task_basics"
INTERNAL_DATA_PACK = "internal_data"

# 内部只读数据族：仅框架内部库查询与产物留档，不含 run_code / web_search / web_fetch。
_INTERNAL_DATA_TOOLS: List[str] = [
    "artifact_put",
    "artifact_get",
    "artifact_list",
    "state_get",
    "state_list",
    "record_get",
    "record_list",
    "record_summary",
    "search_cognition",
    "get_period_overview",
    "lookup_person_memory",
    "list_group_members",
    "search_turns",
    "read_session",
    "read_handle",
    "list_persisted_outputs",
]

# 任务基础族：能力代理 task-mode 的常备工具（原 runner._ALWAYS_TOOLS）。
# 刻意不含破坏性的 record_delete——需要删行的节点在 tool_names 显式声明。
_TASK_BASICS_TOOLS: List[str] = [
    "artifact_put",
    "artifact_get",
    "artifact_list",
    "state_set",
    "state_get",
    "state_append",
    "state_list",
    "record_put",
    "record_get",
    "record_list",
    "record_append",
    "record_update",
    "record_summary",
    "search_cognition",
    "web_search_tool",
    "web_fetch_tool",
    "read_handle",
    "load_skill",
    "list_skills",
    "read_skill_resource",
    "run_skill_script",
    "run_code",
    "list_persisted_outputs",
]

_STATIC_PACKS: Dict[str, List[str]] = {
    TASK_BASICS_PACK: list(_TASK_BASICS_TOOLS),
    INTERNAL_DATA_PACK: list(_INTERNAL_DATA_TOOLS),
}


_BUILTIN_STATIC_PACKS: frozenset[str] = frozenset({TASK_BASICS_PACK, INTERNAL_DATA_PACK})
_STATIC_PACK_OWNERS: Dict[str, PluginOwner] = {}


def is_builtin_tool_pack(pack_name: str) -> bool:
    return pack_name in _BUILTIN_STATIC_PACKS


def tool_pack_owner_plugin(pack_name: str) -> str | None:
    if pack_name not in _STATIC_PACK_OWNERS:
        return None
    return _STATIC_PACK_OWNERS[pack_name].plugin


def register_tool_pack(
    pack_name: str,
    tool_names: List[str],
    *,
    plugin_name: str | None = None,
) -> None:
    """注册 / 覆盖一个静态能力族（插件可注册自己的族，同名后写覆盖）。"""
    if not pack_name or pack_name == DYNAMIC_PACK:
        logger.warning(t("log.ai.toolpack_invalid_capability_pack_skip", pack_name=repr(pack_name)))
        return
    _STATIC_PACKS[pack_name] = list(tool_names)
    owner = capture_plugin_owner(plugin_name, is_core=(pack_name in _BUILTIN_STATIC_PACKS))
    if not owner.is_core and owner.plugin:
        _STATIC_PACK_OWNERS[pack_name] = owner
    else:
        _STATIC_PACK_OWNERS.pop(pack_name, None)
    logger.info(t("log.ai.toolpack_registered_capability_pack_register", pack_name=pack_name, p0=len(tool_names)))


def unregister_tool_packs_of_plugin(plugin_name: str) -> int:
    """注销插件注册的静态能力族（不移除内置族，热重载用）。"""
    matched = [
        pack_name
        for pack_name, owner in list(_STATIC_PACK_OWNERS.items())
        if pack_name not in _BUILTIN_STATIC_PACKS and owner.matches(plugin_name)
    ]
    for pack_name in matched:
        _STATIC_PACK_OWNERS.pop(pack_name, None)
        _STATIC_PACKS.pop(pack_name, None)
    return len(matched)


def list_static_packs() -> Dict[str, List[str]]:
    """已注册的静态能力族快照（族名 → 工具名列表），供 webconsole 渲染多选。"""
    return {name: list(tools) for name, tools in sorted(_STATIC_PACKS.items())}


def list_capability_domains() -> List[str]:
    """当前注册表里出现过的 capability_domain 族名（去重排序）。

    与静态族一起构成前端「工具能力族」的全部可选项。
    """
    from gsuid_core.ai_core.register import get_all_tools

    return sorted({tb.capability_domain for tb in get_all_tools().values() if tb.capability_domain})


def has_dynamic_pack(packs: List[str]) -> bool:
    """节点是否声明了 ``dynamic``（五层自动装配）能力族。"""
    return DYNAMIC_PACK in packs


def resolve_pack_tool_names(packs: List[str]) -> List[str]:
    """把静态能力族解析为去重后的工具名列表（``dynamic`` 跳过，由 gs_agent 处理）。

    解析顺序：静态注册族 > capability_domain 族；未命中的 pack 记 warning 并跳过。
    """
    from gsuid_core.ai_core.register import get_tools_by_capability_domain

    names: List[str] = []
    for pack in packs:
        if pack == DYNAMIC_PACK:
            continue
        if pack in _STATIC_PACKS:
            names.extend(_STATIC_PACKS[pack])
            continue
        domain_tools = get_tools_by_capability_domain(pack)
        if domain_tools:
            names.extend(tb.name for tb in domain_tools)
            continue
        logger.warning(t("log.ai.toolpack_capability_pack_neither", pack=repr(pack)))
    return list(dict.fromkeys(names))
