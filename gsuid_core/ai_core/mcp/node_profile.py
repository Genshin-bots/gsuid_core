"""MCP 服务 → 能力代理节点（AgentNode, source="mcp"）的自动画像。

每个启用了 ``register_as_ai_tools`` 的 MCP 配置对应一个 ``mcp_<config_id>`` 节点：
- 工具名取**注册表真值**（实际挂上的 ``mcp_<server>_<tool>`` 名），不可被覆盖；
- 描述/关键词按优先级取：用户覆盖层 > 中文 description > generated_profile > 英文/拼接兜底；
- 用户编辑只落覆盖层（``capability_agents.persistence`` 的 mcp/ 子目录），节点本体不落盘；
- 节点不进人格常驻花名册（仅框架内置核心节点常驻），但可被语义路由 / find_tools / 委派命中。
"""

import re
import hashlib
from typing import Any, List, Literal, Optional

from gsuid_core.ai_core.agent_node import TASK_BASICS_PACK, AgentNode
from gsuid_core.ai_core.mcp.config_manager import MCPConfig, mcp_config_manager
from gsuid_core.ai_core.capability_agents.persistence import (
    MCPNodeOverlay,
    load_mcp_overlay,
)

MCP_NODE_PREFIX = "mcp_"

_MCP_NODE_PROMPT = """你是 {name} 服务的专职执行代理，擅长把自然语言任务翻译成该服务的 MCP 工具调用。

工作方式：
1. 先理解主人格交给你的任务目标，必要时复述确认理解（用交付摘要，不直接发消息）。
2. 只能使用本服务提供的 MCP 工具完成任务；缺参数时用工具描述里的说明补齐，或把缺口写进交付摘要让上游决定。
3. 多次独立只读调用可用 run_code 批量汇总，减少往返。
4. 工具报错不要反复重试同一参数；换参数或如实把错误带回去。"""

# 拆词时过滤的通用动词（命中它们对路由没有信息量）
_GENERIC_VERBS = frozenset(
    {
        "get",
        "list",
        "create",
        "update",
        "delete",
        "remove",
        "search",
        "query",
        "read",
        "write",
        "set",
        "fetch",
        "add",
        "new",
        "do",
        "run",
    }
)


def mcp_node_id(config_id: str) -> str:
    return f"{MCP_NODE_PREFIX}{config_id}"


def _safe_ident_part(raw: str) -> str:
    """将任意服务名或工具名收敛为合法的 ASCII 标识符片段。"""
    if re.fullmatch(r"[A-Za-z0-9_-]+", raw):
        return raw
    ascii_part = re.sub(r"[^A-Za-z0-9_-]+", "_", raw).strip("_-")
    if not ascii_part or any(ord(ch) > 127 for ch in raw):
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
        return f"{ascii_part}_{digest}" if ascii_part else digest
    return ascii_part


def mcp_registered_tool_name(server_key: str, tool_name: str) -> str:
    """生成符合模型函数调用规范（^[a-zA-Z0-9_-]{1,64}$）的注册工具名。"""
    server_part = _safe_ident_part(server_key)
    tool_part = _safe_ident_part(tool_name)
    full = f"mcp_{server_part}_{tool_part}"
    if len(full) > 64:
        digest = hashlib.sha1(full.encode("utf-8")).hexdigest()[:8]
        full = f"{full[:55].rstrip('_-')}_{digest}"
    return full


def mcp_plugin_name(config_id: str, server_name: str) -> str:
    """MCP 工具所属 plugin 标识，优先绑定稳定的 config_id。"""
    key = config_id.strip() or server_name.strip()
    return f"mcp_{key}"


def has_cjk(text: str) -> bool:
    """是否含至少 4 个 CJK 字符（判定"中文介绍可用"的阈值）。"""
    return sum(1 for ch in text if "一" <= ch <= "鿿") >= 4


def first_line(text: str) -> str:
    return (text or "").strip().split("\n", 1)[0].strip()


def first_sentence(text: str) -> str:
    """取首个完整分句；句内逗号/冒号归一为空格，保证可直接进花名册一行。"""
    t = (text or "").strip()
    if not t:
        return ""
    m = re.search(r"[。！？!?\n]", t)
    head = t[: m.start()] if m else t
    head = re.sub(r"[，,：:；;、]+", " ", head)
    return re.sub(r"\s+", " ", head).strip()


def _description_rest(text: str) -> str:
    t = (text or "").strip()
    m = re.search(r"[。！？!?\n]", t)
    return t[m.end() :].strip() if m else ""


def effective_description(config: MCPConfig) -> str:
    """描述优先级：中文 description > generated_profile > 英文 description。"""
    desc = (config.description or "").strip()
    if has_cjk(desc):
        return desc
    profile = config.generated_profile
    if profile is not None and has_cjk(profile["description"]):
        return profile["description"].strip()
    return desc


def tools_hash(config: MCPConfig) -> str:
    """工具清单指纹：名字 + 首行描述。变化即触发重新生成。"""
    items = sorted((tool.name, first_line(tool.description)) for tool in config.tools)
    return hashlib.sha1(repr(items).encode("utf-8")).hexdigest()[:12]


def split_ident(name: str) -> List[str]:
    """把标识符（snake_case / kebab / 驼峰）拆成小写词，滤掉 <3 字符碎片。"""
    tokens = re.split(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])", name or "")
    return [t.lower() for t in tokens if len(t) >= 3]


def _market_chinese_name(config: MCPConfig) -> str:
    meta = config.market_meta
    raw = meta["chinese_name"] if "chinese_name" in meta else ""
    return raw.strip() if isinstance(raw, str) else ""


def gen_when_to_use(config: MCPConfig) -> str:
    """自动生成 when_to_use：能力短语 + 服务名 + 工具能力列表 + 描述余量。"""
    desc = effective_description(config)
    head = first_sentence(desc)
    if not head:
        cn_name = _market_chinese_name(config)
        head = f"{cn_name}相关能力" if cn_name else f"调用 {config.name} 的 MCP 工具"
    text = f"{head} · {config.name} MCP"
    if config.tools:
        text += "。能力：" + "、".join(tool.name for tool in config.tools[:8])
    rest = _description_rest(desc)
    if rest:
        text += "。" + rest
    return text[:300]


def gen_brand_keywords(config_id: str, config: MCPConfig) -> List[str]:
    """仅提取品牌/服务标识词（不含泛用类目或工具名拆词），供私有 MCP 预推门控使用。"""
    out: List[str] = []

    def push(keyword: str) -> None:
        kw = (keyword or "").strip()
        if len(kw) >= 2 and kw not in out:
            out.append(kw)

    push(config.name)
    push(_market_chinese_name(config))
    for token in split_ident(config.name) + split_ident(config_id):
        if token not in _GENERIC_VERBS and token not in {"mcp", "server", "api", "tool", "tools", "client"}:
            push(token)
    return out[:8]


def gen_match_keywords(config_id: str, config: MCPConfig) -> List[str]:
    """自动生成路由关键词：服务名/中文名/拆词/类目/生成关键词/工具名拆词。"""
    out: List[str] = []

    def push(keyword: str) -> None:
        kw = (keyword or "").strip()
        if len(kw) >= 2 and kw not in out:
            out.append(kw)

    push(config.name)
    push(_market_chinese_name(config))
    for token in split_ident(config.name) + split_ident(config_id):
        push(token)
    cats = config.market_meta["categories"] if "categories" in config.market_meta else []
    if isinstance(cats, list):
        for category in cats:
            if isinstance(category, str):
                push(category)
    profile = config.generated_profile
    if profile is not None:
        for keyword in profile["keywords"]:
            push(keyword)
    for tool in config.tools:
        for token in split_ident(tool.name):
            if token not in _GENERIC_VERBS:
                push(token)
    return out[:12]


def mcp_tool_covers(config: Optional[MCPConfig], tool_description: str) -> List[str]:
    """单个 MCP 工具的检索短语：强制前缀品牌/服务名，避免泛问跨品牌误召回。"""
    covers: List[str] = []
    prefix = ""
    if config is not None:
        display = (_market_chinese_name(config) or config.name or "").strip()
        if display:
            prefix = f"[{display}] "
    line = first_line(tool_description)[:40]
    if line:
        if prefix and prefix.strip("[] ") not in line:
            covers.append(f"{prefix}{line}"[:48])
        else:
            covers.append(line)
    if config is not None:
        server_phrases = 0
        for phrase in re.split(r"[，,、；;。\n]", effective_description(config)):
            p = phrase.strip()
            if len(p) >= 3 and p not in covers:
                covers.append(p)
                server_phrases += 1
            if server_phrases >= 3:
                break
    return covers


async def mcp_hint_allowed_for_turn(
    tool_name: str,
    query: str,
    *,
    bot_id: str,
    user_id: str,
) -> bool:
    """私有 MCP 预推门控：未绑凭据且当前句未提品牌关键词时，不主动推入 turn_seed_hint。"""
    from gsuid_core.ai_core.mcp.config_manager import mcp_config_manager
    from gsuid_core.ai_core.mcp.credential_store import resolve_user_creds

    matched_cid = ""
    matched_cfg: Optional[MCPConfig] = None
    matched_tool_def = None
    for cid, cfg in mcp_config_manager.list_config_items():
        for td in cfg.tools:
            if mcp_registered_tool_name(cid, td.name) == tool_name or f"mcp_{cid}_{td.name}" == tool_name:
                matched_cid = cid
                matched_cfg = cfg
                matched_tool_def = td
                break
        if matched_cfg is not None:
            break

    if matched_cfg is None:
        return True
    is_private_tool = bool(
        (matched_tool_def is not None and matched_tool_def.exposure == "private") or matched_cfg.user_env_keys
    )
    if not is_private_tool:
        return True

    # 1. 若句子本身显式提及了该 MCP 的纯品牌/服务标识词，允许预推（方便引导私聊绑定）
    q_low = (query or "").lower()
    brand_terms = gen_brand_keywords(matched_cid, matched_cfg)
    for kw in brand_terms:
        k = kw.strip().lower()
        if len(k) >= 2 and k in q_low:
            return True

    # 2. 否则仅当该用户已绑定该 MCP 所需凭据时才允许预推
    if not user_id:
        return False
    creds, _row = await resolve_user_creds(matched_cid, bot_id, user_id)
    if not creds:
        return False
    if matched_cfg.user_env_keys:
        return all(bool(creds[k]) for k in matched_cfg.user_env_keys if k in creds) and all(
            k in creds for k in matched_cfg.user_env_keys
        )
    return True


def build_mcp_node_base(config_id: str, config: MCPConfig, registered_names: List[str]) -> AgentNode:
    """不含用户覆盖层的自动生成节点。"""
    cn_name = config.market_meta["chinese_name"] if "chinese_name" in config.market_meta else ""
    display = cn_name or config.name
    return AgentNode(
        node_id=mcp_node_id(config_id),
        display_name=display,
        prompt=_MCP_NODE_PROMPT.format(name=display),
        prompt_style="plain",
        when_to_use=gen_when_to_use(config),
        match_keywords=gen_match_keywords(config_id, config),
        tool_packs=[TASK_BASICS_PACK],
        tool_names=list(registered_names),
        master_only=any(config.get_tool_required_pm(t.name) <= 1 for t in config.tools),
        source="mcp",
        plugin="",
    )


def apply_mcp_overlay(node: AgentNode, overlay: MCPNodeOverlay) -> AgentNode:
    """把用户覆盖层合到自动生成节点上（tool_names / source 不可覆盖）。"""
    if "display_name" in overlay:
        node.display_name = overlay["display_name"]
    if "when_to_use" in overlay:
        node.when_to_use = overlay["when_to_use"]
    if "match_keywords" in overlay:
        node.match_keywords = list(overlay["match_keywords"])
    if "prompt" in overlay:
        node.prompt = overlay["prompt"]
    if "boundary_override" in overlay:
        node.boundary_override = overlay["boundary_override"]
    if "workspace_writable" in overlay:
        node.workspace_writable = overlay["workspace_writable"]
    if "allow_task_backfill" in overlay:
        node.allow_task_backfill = overlay["allow_task_backfill"]
    if "master_only" in overlay:
        node.master_only = overlay["master_only"]
    if "wall_clock_budget" in overlay:
        node.wall_clock_budget = overlay["wall_clock_budget"]
    if "tool_fold_chars" in overlay:
        node.tool_fold_chars = overlay["tool_fold_chars"]
    if "tool_packs" in overlay:
        node.tool_packs = list(overlay["tool_packs"])
    return node


def build_mcp_node(config_id: str, config: MCPConfig, registered_names: List[str]) -> AgentNode:
    """自动生成 + 覆盖层合并后的最终节点。"""
    node = build_mcp_node_base(config_id, config, registered_names)
    return apply_mcp_overlay(node, load_mcp_overlay(node.node_id))


def _overlay_str_field(
    out: MCPNodeOverlay,
    key: "Literal['display_name', 'when_to_use', 'prompt', 'boundary_override']",
    base_value: str,
    provided: dict[str, Any],
) -> None:
    if key not in provided:
        return
    value = provided[key]
    if isinstance(value, str) and value != base_value:
        out[key] = value
    elif key in out:
        del out[key]


def _overlay_list_field(
    out: MCPNodeOverlay,
    key: "Literal['match_keywords', 'tool_packs']",
    base_value: List[str],
    provided: dict[str, Any],
) -> None:
    if key not in provided:
        return
    value = provided[key]
    items = [str(x) for x in value] if isinstance(value, list) else None
    if items is not None and items != list(base_value):
        out[key] = items
    elif key in out:
        del out[key]


def _overlay_bool_field(
    out: MCPNodeOverlay,
    key: "Literal['master_only', 'workspace_writable', 'allow_task_backfill']",
    base_value: bool,
    provided: dict[str, Any],
) -> None:
    if key not in provided:
        return
    value = provided[key]
    if isinstance(value, bool) and value != base_value:
        out[key] = value
    elif key in out:
        del out[key]


def compute_mcp_overlay(
    current: MCPNodeOverlay,
    base: AgentNode,
    provided: dict[str, Any],
) -> MCPNodeOverlay:
    """合并覆盖层：已提供字段与自动生成基线做差，未提供字段保留旧覆盖。

    与基线一致的值从覆盖层剔除；tool_names / source 不可覆盖。
    """
    out = MCPNodeOverlay(current)
    _overlay_str_field(out, "display_name", base.display_name, provided)
    _overlay_str_field(out, "when_to_use", base.when_to_use, provided)
    _overlay_str_field(out, "prompt", base.prompt, provided)
    _overlay_str_field(out, "boundary_override", base.boundary_override, provided)
    _overlay_list_field(out, "match_keywords", base.match_keywords, provided)
    _overlay_list_field(out, "tool_packs", base.tool_packs, provided)
    _overlay_bool_field(out, "master_only", base.master_only, provided)
    _overlay_bool_field(out, "workspace_writable", base.workspace_writable, provided)
    _overlay_bool_field(out, "allow_task_backfill", base.allow_task_backfill, provided)
    if "wall_clock_budget" in provided:
        wb = provided["wall_clock_budget"]
        if (
            isinstance(wb, (int, float))
            and not isinstance(wb, bool)
            and 0 < float(wb) <= 720.0
            and float(wb) != base.wall_clock_budget
        ):
            out["wall_clock_budget"] = float(wb)
        elif "wall_clock_budget" in out:
            del out["wall_clock_budget"]
    if "tool_fold_chars" in provided:
        tf = provided["tool_fold_chars"]
        if isinstance(tf, int) and not isinstance(tf, bool) and tf >= 0 and tf != base.tool_fold_chars:
            out["tool_fold_chars"] = tf
        elif "tool_fold_chars" in out:
            del out["tool_fold_chars"]
    return out


def mcp_desc_origin(node_id: str) -> str:
    """when_to_use 文案来源标注：user > market > generated > auto。"""
    overlay = load_mcp_overlay(node_id)
    if "when_to_use" in overlay:
        return "user"
    config_id = node_id[len(MCP_NODE_PREFIX) :] if node_id.startswith(MCP_NODE_PREFIX) else node_id
    config = mcp_config_manager.get_config(config_id)
    if config is None:
        return "auto"
    if config.market_meta:
        return "market"
    if config.generated_profile is not None and has_cjk(config.generated_profile["description"]):
        return "generated"
    if config.description.strip():
        return "user"
    return "auto"
