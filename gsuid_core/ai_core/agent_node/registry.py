"""AgentNode 统一注册表。

内存注册表持有全部**非 persona** 节点（builtin / plugin / user，进程启动时由
``profiles.register_builtin_nodes`` + 插件启动钩子 + ``persistence.load_user_nodes``
重建）；persona 节点由 ``persona_proj`` 按目录投影、随取随刷，不占注册表写路径。
两类节点经 ``get_node`` / ``list_nodes`` 对外呈现为同一张表。
"""

import re
import inspect
from typing import TYPE_CHECKING, Dict, List, Optional
from pathlib import Path

from gsuid_core.i18n import t
from gsuid_core.logger import logger

if TYPE_CHECKING:
    from gsuid_core.ai_core.rag.tools import CallerVisibility

from .models import AgentNode
from .tool_packs import TASK_BASICS_PACK, INTERNAL_DATA_PACK, resolve_pack_tool_names
from .persona_proj import get_persona_node, list_persona_nodes

# node_id -> AgentNode（保持插入序：resolve_node 的关键词命中顺序依赖它）
_NODES: Dict[str, AgentNode] = {}
# 被插件节点覆盖的内置或用户节点备份，供插件热重载卸载时恢复原节点
_SHADOWED_NODES: Dict[str, AgentNode] = {}

# 推断 plugin 时跳过注册栈自身帧（落到真实调用方）
_PLUGIN_INFER_SKIP_PREFIXES = (
    "gsuid_core.ai_core.agent_node",
    "gsuid_core.ai_core.capability_agents.registry",
    "gsuid_core.ai_core.capability_agents.persistence",
    "gsuid_core.ai_core.capability_agents.profiles",
    "gsuid_core.server",
)

# 插件磁盘根目录名（与 server.PLUGIN_PATH / BUILDIN_PLUGIN_PATH 一致）
_PLUGIN_DIR_MARKERS = frozenset({"plugins", "buildin_plugins"})


def _plugin_name_from_path(path: str) -> str:
    """从源码路径提取插件目录名，优先匹配 gsuid_core/plugins/<Name>，次取最内层段。"""
    if not path:
        return ""
    try:
        parts = Path(path).resolve().parts
    except OSError:
        parts = Path(path).parts
    for require_core_parent in (True, False):
        for i in range(len(parts) - 2, -1, -1):
            if parts[i] not in _PLUGIN_DIR_MARKERS:
                continue
            if require_core_parent and (i == 0 or parts[i - 1] != "gsuid_core"):
                continue
            name = parts[i + 1][:-3] if parts[i + 1].endswith(".py") else parts[i + 1]
            if name and not name.startswith("_") and name != "gsuid_core":
                return name
    return ""


def _plugin_name_from_module(mod: str) -> str:
    """仅当模块路径含 plugins/buildin_plugins 段时取插件名；绝不把 core 当插件。"""
    if not mod:
        return ""
    parts = mod.split(".")
    for marker in ("plugins", "buildin_plugins"):
        if marker not in parts:
            continue
        i = parts.index(marker)
        if i + 1 < len(parts) and parts[i + 1]:
            return parts[i + 1]
    return ""


def _infer_registering_plugin() -> str:
    """从调用栈推断注册方插件名。

    插件常以 ``SayuStock.xxx`` 顶层包名加载（sys.path 指到 plugins/ 父级），
    模块名不含 ``plugins`` 段；必须以 **源码路径** 中的 ``plugins/<Name>`` 为准，
    禁止用 ``_get_plugin_name_from_module`` 把任意 gsuid_core 帧判成 core。
    """
    for fr in inspect.stack()[1:24]:
        mod = str(fr.frame.f_globals["__name__"]) if "__name__" in fr.frame.f_globals else ""
        if mod and any(mod == p or mod.startswith(p + ".") for p in _PLUGIN_INFER_SKIP_PREFIXES):
            continue
        # 1) 路径优先（nest 插件 / 顶层包名加载都能命中）
        name = _plugin_name_from_path(getattr(fr, "filename", "") or "")
        if name:
            return name
        # 2) 模块路径含 plugins 段时
        name = _plugin_name_from_module(mod)
        if name:
            return name
    return ""


def _fill_plugin_if_empty(node: AgentNode) -> None:
    """补全 node.plugin：builtin→core；plugin→栈/路径推断；user/persona→空。"""
    if (node.plugin or "").strip():
        return
    if node.source == "builtin":
        node.plugin = "core"
        return
    if node.source == "plugin":
        inferred = _infer_registering_plugin()
        node.plugin = inferred if inferred else "unknown"
        return
    # user / persona：无宿主插件
    node.plugin = ""


def register_agent_node(node: AgentNode) -> None:
    """注册一个节点。同 node_id 后写覆盖前写（插件可覆盖内置）。"""
    if not node.node_id:
        logger.warning(t("log.ai.agentnode_node_id_empty_ignore"))
        return
    _fill_plugin_if_empty(node)
    if node.shared_tool_names:
        has_custom_packs = any(p not in (TASK_BASICS_PACK, INTERNAL_DATA_PACK) for p in node.tool_packs)
        if not has_custom_packs:
            mounted = set(resolve_pack_tool_names(node.tool_packs)) | set(node.tool_names)
            stray = [name for name in node.shared_tool_names if name not in mounted]
            if stray:
                logger.warning(
                    t(
                        "log.ai.agentnode_shared_tool_not_mounted",
                        p0=node.node_id,
                        p1=", ".join(stray),
                    )
                )
    if node.node_id in _NODES:
        prev = _NODES[node.node_id]
        if prev.source in ("builtin", "user") and node.source == "plugin":
            _SHADOWED_NODES[node.node_id] = prev
        elif node.source in ("builtin", "user"):
            _SHADOWED_NODES.pop(node.node_id, None)
    _NODES[node.node_id] = node
    logger.info(t("log.ai.agentnode_registered_node_source", p0=node.node_id, p1=node.display_name, p2=node.source))


def unregister_agent_node(node_id: str) -> bool:
    """移除一个非 persona 节点；若曾覆盖内置或用户节点则原地恢复以维持注册序。"""
    if node_id in _NODES:
        if node_id in _SHADOWED_NODES:
            _NODES[node_id] = _SHADOWED_NODES.pop(node_id)
            return True
        _NODES.pop(node_id)
        return True
    return False


def unregister_nodes_of_plugin(plugin_name: str) -> int:
    """移除指定插件注册的全部 AgentNode，并恢复其曾覆盖的内置或用户节点。"""
    target = (plugin_name or "").strip()
    if not target:
        return 0
    to_drop = [nid for nid, node in list(_NODES.items()) if node.source == "plugin" and node.plugin == target]
    for nid in to_drop:
        unregister_agent_node(nid)
    return len(to_drop)


def get_node(node_id: str) -> Optional[AgentNode]:
    """按 node_id 取节点：注册表优先，未命中回落 persona 投影。"""
    if node_id in _NODES:
        return _NODES[node_id]
    return get_persona_node(node_id)


def list_nodes(include_persona: bool = False) -> List[AgentNode]:
    """列出节点。默认只列注册表（委派 / webconsole 画像页语义）；
    ``include_persona=True`` 时并入 persona 投影节点（编排全景视图）。"""
    nodes = list(_NODES.values())
    if include_persona:
        persona_nodes = list_persona_nodes()
        seen = {n.node_id for n in nodes}
        nodes.extend(n for name, n in persona_nodes.items() if name not in seen)
    return nodes


def _delegable_capability_nodes() -> list[AgentNode]:
    return [n for n in list_nodes() if n.source != "persona" and n.node_id != "capability_evaluator"]


def parse_capability_agent_spec(raw: list[str]) -> tuple[bool, frozenset[str], frozenset[str]]:
    """解析人格 config 的 capability_agents：``(allow_all, allow, deny)``。

    ``*`` / ``all`` 表示全部；``!node_id`` 禁用；无星号则只允许列出的 id。
    空列表表示不可委派。
    """
    items = [x.strip() for x in raw if x.strip()]
    allow: set[str] = set()
    deny: set[str] = set()
    star = False
    for it in items:
        if it in {"*", "all"}:
            star = True
            continue
        if it.startswith("!") and len(it) > 1:
            deny.add(it[1:])
            continue
        allow.add(it)
    if not items:
        return False, frozenset(), frozenset()
    if star:
        return True, frozenset(), frozenset(deny)
    return False, frozenset(allow), frozenset(deny)


def persona_capability_spec(persona_name: str | None) -> tuple[bool, frozenset[str], frozenset[str]]:
    if not persona_name:
        return True, frozenset(), frozenset()
    from gsuid_core.ai_core.persona.config import persona_config_manager

    cfg = persona_config_manager.get_config(persona_name)
    raw = cfg.get_config("capability_agents").data
    if not isinstance(raw, list):
        return False, frozenset(), frozenset()
    items: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            items.append(item.strip())
    return parse_capability_agent_spec(items)


def persona_allows_capability_agent(persona_name: str | None, node_id: str) -> bool:
    """当前主人格是否允许委派该 node_id。无名人格默认全开。"""
    nid = (node_id or "").strip()
    if not nid:
        return False
    star, allow, deny = persona_capability_spec(persona_name)
    if nid in deny:
        return False
    if star:
        return True
    return nid in allow


def node_allowed_for_visibility(node: AgentNode, visibility: Optional["CallerVisibility"] = None) -> bool:
    """插件注册的能力代理须受所属插件黑白名单/范围约束；内置/用户/人格节点不受插件名单限制。"""
    if node.source != "plugin" or visibility is None:
        return True
    return visibility.allows_plugin(node.plugin)


def list_persona_capability_nodes(
    persona_name: str | None,
    *,
    visibility: Optional["CallerVisibility"] = None,
) -> list[AgentNode]:
    return [
        n
        for n in _delegable_capability_nodes()
        if persona_allows_capability_agent(persona_name, n.node_id) and node_allowed_for_visibility(n, visibility)
    ]


_ROSTER_FILLER_PREFIX_RE = re.compile(r"^(?:用户命令「[^」]+」[：:]\s*|用户要(?:在)?|需要进行|需要把|需要为|需要|负责)")


def _summarize_node_for_roster(node: AgentNode) -> str:
    """提炼节点的一句话极简摘要：优先 display_name + 核心短句，去除套话前缀。"""
    disp = (node.display_name or "").strip()
    has_disp = bool(disp and disp != node.node_id)
    when = (node.when_to_use or "").strip()
    if not when:
        if has_disp:
            return disp
        from gsuid_core.logger import logger

        logger.warning(t("log.agent.capability_node_missing_when", node=node.node_id))
        return "专业任务"
    first_clause = re.split(r"[；;（(。\n]", when)[0].strip()
    cleaned = _ROSTER_FILLER_PREFIX_RE.sub("", first_clause).strip() or first_clause
    if has_disp and disp not in cleaned:
        return f"{disp}（{cleaned}）"
    return cleaned


_CAPABILITY_ROSTER_LINE_MAX: int = 45
_OFF_ROSTER_SUMMARY_MAX: int = 180
_OFF_ROSTER_LABELS_PER_GROUP: int = 3


BUILTIN_ROSTER_NODE_IDS: frozenset[str] = frozenset(
    {
        "research_agent",
        "render_agent",
        "scheduler_assistant",
    }
)


def is_builtin_roster_node(node: AgentNode) -> bool:
    """是否为直接逐行写入主人格 system_prompt 花名册的框架内置核心节点。"""
    return node.source == "builtin" and node.node_id in BUILTIN_ROSTER_NODE_IDS


def is_off_roster_capability_node(node: AgentNode) -> bool:
    """判断节点是否为未常驻花名册的可委派能力代理（排除人格投影与内部评测节点）。"""
    return not is_builtin_roster_node(node) and node.source != "persona" and node.node_id != "capability_evaluator"


def _short_display_label(node: AgentNode) -> str:
    """提取极短能力名用于 1 行插件摘要（去冗余尾缀，不写死业务词）。"""
    label = (node.display_name or node.node_id).strip()
    label = re.sub(r"（[^）]*）|\([^)]*\)", "", label).strip()
    for suffix in ("能力代理", "专职代理", "代理", "助手"):
        if len(label) > len(suffix) + 1 and label.endswith(suffix):
            label = label[: -len(suffix)]
            break
    return label[:10] or node.node_id[:16]


def _format_off_roster_summary(nodes: list[AgentNode]) -> str:
    """把未常驻花名册的非 MCP 代理按插件聚合成 1 行紧凑目录，防模型误判无能力。"""
    grouped: dict[str, list[str]] = {}
    counts: dict[str, int] = {}
    for node in nodes:
        if not is_off_roster_capability_node(node) or node.source == "mcp":
            continue
        group_key = (node.plugin or "").strip()
        if not group_key or group_key == "core":
            group_key = "扩展"
        counts[group_key] = (counts[group_key] if group_key in counts else 0) + 1
        labels = grouped.setdefault(group_key, [])
        short = _short_display_label(node)
        if short and short not in labels and len(labels) < _OFF_ROSTER_LABELS_PER_GROUP:
            labels.append(short)
    if not grouped:
        return ""
    segments: list[str] = []
    for key in sorted(grouped):
        labels = grouped[key]
        total = counts[key]
        suffix = f"等{total}项" if total > len(labels) else ""
        segments.append(f"{key}[{'/'.join(labels)}{suffix}]")
    body = "、".join(segments)
    if len(body) > _OFF_ROSTER_SUMMARY_MAX:
        body = body[: _OFF_ROSTER_SUMMARY_MAX - 1] + "…"
    return f"- 其他专职代理（需时先调 `find_tools` 获取 node_id）：{body}"


def format_capability_roster(
    persona_name: str | None = None,
    *,
    visibility: Optional["CallerVisibility"] = None,
) -> str:
    """可委派短花名册：内置核心节点逐行展示 + 非花名册节点 1 行插件聚合摘要。"""
    allowed = list_persona_capability_nodes(persona_name, visibility=visibility)
    pinned: list[AgentNode] = [n for n in allowed if is_builtin_roster_node(n)]
    cap = _CAPABILITY_ROSTER_LINE_MAX
    lines: list[str] = []
    for node in pinned:
        summary = _summarize_node_for_roster(node)
        prefix = f"- `{node.node_id}`："
        line = prefix + summary
        if cap > 0 and len(line) > cap:
            line = prefix if len(prefix) >= cap else line[: cap - 1] + "…"
        lines.append(line)
    extra_line = _format_off_roster_summary(allowed)
    if extra_line:
        lines.append(extra_line)
    if not lines:
        return ""
    from gsuid_core.ai_core.prompt_group.store import render_prompt

    return render_prompt(persona_name, "roster_wrap", lines="\n".join(lines))


def owning_nodes_of_tools(tool_names: List[str]) -> Dict[str, List[str]]:
    """工具名 → 持有它的节点 node_id 列表（含 tool_names 与专用 tool_packs 展开）。

    exclusive 剥离后 find_tools 与当轮动态提示用它回答「该去委派谁」，
    避免只查 tool_names 漏掉经能力族声明工具的插件节点。
    """
    from .tool_packs import DYNAMIC_PACK

    wanted = {n for n in tool_names if n}
    owners: Dict[str, List[str]] = {}
    if not wanted:
        return owners
    generic_packs = frozenset({DYNAMIC_PACK, TASK_BASICS_PACK, INTERNAL_DATA_PACK})
    for node in _NODES.values():
        if node.source == "persona" or node.node_id == "capability_evaluator":
            continue
        owned: set[str] = set(node.tool_names)
        dedicated_packs = [p for p in node.tool_packs if p not in generic_packs]
        if dedicated_packs:
            owned.update(resolve_pack_tool_names(dedicated_packs))
        hit = wanted.intersection(owned)
        for tool_name in hit:
            owners.setdefault(tool_name, []).append(node.node_id)
    return owners


_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_ASCII_TOKEN_RE = re.compile(r"^[a-z0-9 _-]+$")


def _keyword_hits(kw: str, text: str) -> bool:
    if _ASCII_TOKEN_RE.fullmatch(kw):
        # ASCII 词/短语要求前后词边界，防止 "code" 误命中 "unicode" / "decode"。
        return re.search(rf"(?<![a-z0-9_]){re.escape(kw)}(?![a-z0-9_])", text) is not None
    return kw in text


def match_capability_node(hint: str) -> str:
    """自然语言 hint → node_id；无命中返回空串（不回退默认画像）。

    只做高置信精确匹配：1. 精确 node_id / persona；2. 去 URL 后的显式 match_keywords 或
    完整 display_name（最长优先）。不再扫 when_to_use 任意子串，模糊语义交 semantic_routing。
    """
    h = (hint or "").strip().lower()
    if not h:
        return ""
    if h in _NODES:
        return h
    if get_persona_node(h) is not None:
        return h
    h_no_url = _URL_RE.sub(" ", h)
    best_id = ""
    best_score = 0
    for node in _NODES.values():
        if node.source == "persona" or node.node_id == "capability_evaluator":
            continue
        dn = (node.display_name or "").strip().lower()
        # 仅 ≥4 字的完整 display_name 参与命中，防止短泛词（如「分析」）误触发。
        candidates = (*node.match_keywords, dn) if len(dn) >= 4 else tuple(node.match_keywords)
        for kw in candidates:
            k = (kw or "").strip().lower()
            if not k or not _keyword_hits(k, h_no_url):
                continue
            score = len(k)
            if score > best_score:
                best_score = score
                best_id = node.node_id
    return best_id


def match_off_roster_capability_nodes(hint: str, *, cap: int = 2) -> list[str]:
    """仅在非花名册能力节点内按关键词/全名精确匹配，防常驻核心代理泛词遮蔽插件代理。"""
    h = (hint or "").strip().lower()
    if not h or cap <= 0:
        return []
    h_no_url = _URL_RE.sub(" ", h)
    scored: list[tuple[int, int, str]] = []
    for idx, node in enumerate(_NODES.values()):
        if not is_off_roster_capability_node(node):
            continue
        dn = (node.display_name or "").strip().lower()
        candidates = (*node.match_keywords, dn) if len(dn) >= 4 else tuple(node.match_keywords)
        best = 0
        for kw in candidates:
            k = (kw or "").strip().lower()
            if k and _keyword_hits(k, h_no_url):
                best = max(best, len(k))
        if best > 0:
            scored.append((-best, idx, node.node_id))
    scored.sort()
    return [nid for _, _, nid in scored[:cap]]


def resolve_node(hint: str, default: str = "") -> str:
    """自然语言 hint → node_id。非空未知不静默落到某个专职节点。

    1. hint 就是已注册 node_id（含 persona 投影）→ 直接返回；
    2. 命中 match_keywords → 最长关键词优先；
    3. 空 hint → default（若已注册）；非空未命中 → 空串。
    """
    matched = match_capability_node(hint)
    if matched:
        return matched
    h = (hint or "").strip()
    if not h:
        if default and default in _NODES:
            return default
        return ""
    return ""
