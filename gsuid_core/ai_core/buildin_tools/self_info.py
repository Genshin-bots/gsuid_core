"""
自我信息工具模块

提供AI获取自身Persona信息的能力，包括配置、立绘、音频、头像等。
"""

import sys
import json
import time
import asyncio
import platform
from typing import TYPE_CHECKING, Literal
from pathlib import Path

from pydantic_ai import RunContext

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.utils.resource_manager import RM
from gsuid_core.ai_core.persona.persona import Persona

if TYPE_CHECKING:
    from gsuid_core.sv import SV, Plugins
    from gsuid_core.ai_core.rag.tools import CallerVisibility

_PROCESS_START_TS = time.time()


async def read_persona_card(persona_name: str) -> str:
    """按人格 ID 读 persona.md。资料不存在时返回说明，不抛异常。"""
    persona = Persona(persona_name)
    if persona_name != "智能助手" and not persona.exists():
        return f"⚠️ 角色卡不存在: {persona_name}"
    card = (await persona.load_content()).strip()
    if not card:
        return f"⚠️ 角色卡是空的: {persona_name}"
    return card


def _read_text(path: Path) -> str:
    """同步读文本；必须经 asyncio.to_thread 调用，否则阻塞事件循环。"""
    with path.open("r", encoding="utf-8") as f:
        return f.read()


@ai_tools(category="buildin")
async def get_self_persona_info(
    ctx: RunContext[ToolContext],
    info_type: Literal["config", "image", "avatar", "audio", "card"],
    persona_name: str,
) -> str:
    """
    获取AI自身Persona的信息

    根据info_type参数返回不同类型的Persona资源信息。
    此工具用于让AI了解自身的基本信息和可用的资源。
    ``card`` 返回 persona.md 全文。能力代理只在要替这个人做选择、填表或答题时读取。

    Args:
        ctx: 工具执行上下文（包含bot和ev对象）
        info_type: 信息类型，可选值：
            - "config": 返回config.json配置内容（不含介绍）
            - "image": 读取立绘图片并注册到资源管理器，返回可直接用于 edit_image 的资源ID
            - "avatar": 读取头像图片并注册到资源管理器，返回可直接用于 edit_image 的资源ID
            - "audio": 读取音频并注册到资源管理器，返回资源ID
            - "card": 返回 persona.md 全文
        persona_name: Persona名称，用于指定要查询的 persona

    Returns:
        - "config": JSON字符串
        - "image"/"avatar"/"audio": 资源ID（格式 img_xxxxxxxx），可直接作为
          image_id 传给 edit_image 或 send_message_by_ai

    """
    persona = Persona(persona_name)

    if info_type == "config":
        # 返回 config.json 配置内容
        config_path = persona.files.persona_dir / "config.json"
        if not config_path.exists():
            return f"⚠️ Persona配置不存在: {config_path}"

        try:
            config_data = json.loads(await asyncio.to_thread(_read_text, config_path))
            # 不返回 introduction 字段（那是 persona.md 的内容）
            if "introduction" in config_data:
                del config_data["introduction"]
            return json.dumps(config_data, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(t("log.ai.selfinfo_read_config_json", e=e))
            return f"⚠️ 读取配置失败: {str(e)}"

    elif info_type == "image":
        image_path = persona.files.image_path
        if not image_path.exists():
            return f"⚠️ 立绘图片不存在: {image_path}"
        try:
            data = image_path.read_bytes()
            resource_id = RM.register(data)
            logger.debug(t("log.ai.selfinfo_standee_registered_rm_register", resource_id=resource_id))
            return f"{resource_id}（立绘图片，可直接作为 image_id 传给 edit_image）"
        except Exception as e:
            logger.error(t("log.ai.selfinfo_register_standee_rm", e=e))
            return f"⚠️ 立绘读取失败: {e}"

    elif info_type == "avatar":
        avatar_path = persona.files.avatar_path
        if not avatar_path.exists():
            return f"⚠️ 头像图片不存在: {avatar_path}"
        try:
            data = avatar_path.read_bytes()
            resource_id = RM.register(data)
            logger.debug(t("log.ai.selfinfo_avatar_registered_rm_register", resource_id=resource_id))
            return f"{resource_id}（头像图片，可直接作为 image_id 传给 edit_image）"
        except Exception as e:
            logger.error(t("log.ai.selfinfo_register_avatar_rm", e=e))
            return f"⚠️ 头像读取失败: {e}"

    elif info_type == "audio":
        audio_path = persona.files.get_audio_path()
        if not audio_path or not audio_path.exists():
            return "⚠️ 音频文件不存在"
        try:
            data = audio_path.read_bytes()
            resource_id = RM.register(data)
            logger.debug(t("log.ai.selfinfo_audio_registered_rm_register", resource_id=resource_id))
            return f"{resource_id}（音频文件）"
        except Exception as e:
            logger.error(t("log.ai.selfinfo_register_audio_rm", e=e))
            return f"⚠️ 音频读取失败: {e}"

    elif info_type == "card":
        return await read_persona_card(persona_name)

    else:
        return f"⚠️ 不支持的信息类型: {info_type}，可选值: config, image, avatar, audio, card"


@ai_tools(category="buildin")
async def get_self_info(ctx: RunContext[ToolContext]) -> str:
    """
    获取自身的完整自我认知信息。

    当用户问"你是谁"、"你能做什么"、"你的主人是谁"，
    或你需要判断某个任务是否在自己能力范围内时，调用此工具。
    返回身份、运行框架、能力边界（可用工具）、主人、当前会话语境等信息。

    Returns:
        结构化的自我认知档案文本
    """
    from gsuid_core.config import core_config
    from gsuid_core.version import __version__
    from gsuid_core.ai_core.register import format_capability_family_overview
    from gsuid_core.ai_core.rag.tools import CallerVisibility
    from gsuid_core.ai_core.agent_node.registry import format_capability_roster

    ev = ctx.deps.ev
    vis = CallerVisibility.from_deps(ctx.deps)
    session_id = ev.session_id if ev else ""

    persona_name = "未知"
    try:
        if ctx.deps is not None and ctx.deps.parent_session_id:
            from gsuid_core.ai_core.session_registry import get_ai_session_registry

            agent = get_ai_session_registry().get_ai_session(ctx.deps.parent_session_id)
            if agent is not None and agent.persona_name:
                persona_name = str(agent.persona_name)
        if persona_name == "未知":
            from gsuid_core.ai_core.persona import persona_config_manager

            if session_id:
                pn = persona_config_manager.get_persona_for_session(session_id)
                if pn:
                    persona_name = pn
    except Exception:
        pass

    roster_persona = persona_name if persona_name != "未知" else None
    roster = format_capability_roster(roster_persona, visibility=vis) or "（无能力代理）"
    families = format_capability_family_overview(max_families=8, max_chars=600, visibility=vis) or "（无工具族）"
    capability_lines = [
        roster,
        families,
        "详情用 find_tools 检索（可按需调用 capability_map）。",
    ]

    # 主人
    masters = core_config.get_config("masters") or []
    masters_text = "、".join(str(m) for m in masters) if masters else "（未配置）"

    # 当前会话语境
    group_id = ev.group_id if ev else None
    scope_desc = f"群聊 {group_id}" if group_id else "私聊"
    context_tags_text = ""
    try:
        if group_id:
            from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key
            from gsuid_core.ai_core.memory.group_profile import get_context_tags

            tags = await get_context_tags(make_scope_key(ScopeType.GROUP, str(group_id)))
            if tags:
                context_tags_text = "、".join(tags)
    except Exception:
        pass

    from gsuid_core.ai_core.skills import get_enabled_skills

    visible_plugins = _visible_plugins(vis)
    total_plugins = len(visible_plugins)
    enabled_plugins = sum(1 for p in visible_plugins if p.enabled)
    enabled_skills_count = len(get_enabled_skills(vis))

    lines = [
        "【自我认知档案】",
        "",
        "身份基本信息:",
        f"  Persona名称: {persona_name}",
        f"  运行框架: GsCore v{__version__}（已加载插件 {enabled_plugins}/{total_plugins} 个，"
        f"已启用技能 {enabled_skills_count} 个）",
        "  动态运行详情: 查询版本、已装插件、技能与模块开关可调用 get_core_runtime_info",
        f"  会话ID: {session_id or '未知'}",
        "",
        "能力花名册与工具族:",
        *capability_lines,
        "",
        "我不能做到的事（诚实边界）:",
        "  - 只能调用已注册的工具，无法直接控制外部系统",
        "  - 无法保证实时信息 100% 准确",
        "",
        f"我的主人（最高权限用户）: {masters_text}",
        "",
        "当前会话:",
        f"  所在场景: {scope_desc}",
    ]
    if context_tags_text:
        lines.append(f"  群组语境: {context_tags_text}")

    return "\n".join(lines)


@ai_tools(category="common", capability_domain="自我认知", code_callable=False)
async def update_self_note(
    ctx: RunContext[ToolContext],
    content: str,
    note_type: Literal["preference", "commitment", "reflection"] = "preference",
) -> str:
    """记录一条关于你自己的长期信息（写入自我认知演化层）。

    当用户明确表达了对你的称呼偏好、禁忌或长期约束（如"从现在起叫我老板"），
    或你对自己作出了某个承诺、复盘出某个反思时，调用此工具持久化记录。
    从下一轮对话起，这条信息会自动出现在你的自我认知里，无需再次记忆。
    注意：不要为玩笑、临时或不确定的内容调用此工具。

    Args:
        ctx: 工具执行上下文
        content: 要记录的内容，简短一句话即可
        note_type: 记录类型——
            "preference"=学到的偏好（称呼/禁忌等），
            "commitment"=对用户作出的承诺，
            "reflection"=自我复盘反思

    Returns:
        记录结果说明
    """
    from gsuid_core.ai_core.memory.scope import scope_key_for_conversation
    from gsuid_core.ai_core.self_cognition import add_self_note
    from gsuid_core.ai_core.persona.settings import persona_name_from_event

    caller_kind = (ctx.deps.create_by or "").strip()
    sid = (ctx.deps.parent_session_id or "").strip()
    if caller_kind in ("ScheduledTask_Exec", "Autonomy") or sid.startswith(("sched_task_", "autonomy:")):
        return (
            "🚫 定时任务与自主行动禁止写入自我认知（self_model）。"
            "任务状态请改用 state_set，探索笔记请改用 artifact_put。"
        )

    field_map = {
        "preference": "preferences_learned",
        "commitment": "commitments",
        "reflection": "self_notes",
    }
    # Bot.bot_id 是已声明字段；deps.bot 为 None 时退化为空串走 default scope
    bot_id = ctx.deps.bot.bot_id if ctx.deps.bot is not None else ""
    ev = ctx.deps.ev
    note_scope = ""
    owner_uid = ""
    if ev is not None:
        owner_uid = str(ev.user_id or "").strip()
        if ev.group_id or owner_uid:
            note_scope = scope_key_for_conversation(ev.group_id, owner_uid)

    ok = await add_self_note(
        bot_id,
        persona_name_from_event(ev) or "",
        content,
        field_map[note_type],
        scope_key=note_scope,
        owner_user_id=owner_uid,
    )
    return "✅ 已记入我的自我认知" if ok else "⚠️ 自我认知记录失败"


@ai_tools(category="buildin", capability_domain="自我认知")
async def query_self_episodes(
    ctx: RunContext[ToolContext],
    limit: int = 5,
) -> str:
    """查询你自己之前说过、做过的事（自我情景记忆）。

    什么时候用：
    - 用户回指你曾经的言行（"你之前说的""你上次答应我的""你不是说…吗"）。
    - 你需要确认自己之前是否承诺/提到过某件事。
    - 当前上下文里找不到答案，但你隐约记得自己之前有过相关言行。

    和 search_cognition 的区别：search_cognition 按 query 联邦检索（含本群记忆）；
    本工具按时间倒序翻 **你自己** 的言行记录（SELF scope 情景片段）。

    Args:
        ctx: 工具执行上下文
        limit: 返回的最近条目数，默认 5

    Returns:
        你最近的言行记录；无记录时会说明。
    """
    from gsuid_core.ai_core.self_cognition import retrieve_self_episodes
    from gsuid_core.ai_core.persona.settings import persona_name_from_event

    ev = ctx.deps.ev
    bot_self_id = ""
    if ev is not None and ev.bot_self_id:
        bot_self_id = str(ev.bot_self_id)
    elif ctx.deps.bot is not None:
        bot_self_id = str(ctx.deps.bot.bot_self_id or "")
    text = await retrieve_self_episodes(bot_self_id, persona_name_from_event(ev) or "", limit=max(1, min(limit, 10)))
    if not text:
        return "（没有找到我之前的言行记录——可能是还没沉淀，或者确实没说过。）"
    return text


def _format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    parts.append(f"{minutes}分钟")
    return "".join(parts)


def _visible_plugins(visibility: "CallerVisibility") -> list["Plugins"]:
    from gsuid_core.sv import SL

    raw = sorted(SL.plugins.values(), key=lambda p: p.name.lower())
    return [p for p in raw if visibility.allows_plugin_object(p, require_any_sv=True)]


def _visible_svs(plugin: "Plugins", visibility: "CallerVisibility") -> list["SV"]:
    from gsuid_core.sv import SL

    raw = SL.detail_lst[plugin] if plugin in SL.detail_lst else []
    return [sv for sv in raw if visibility.allows_sv(sv)]


def _format_plugins_section(plugin_filter: str, visibility: "CallerVisibility") -> str:
    needle = plugin_filter.strip().lower()
    all_plugins = _visible_plugins(visibility)
    if not all_plugins:
        return "【已加载插件】当前会话无可用插件。"

    if needle:
        matched = [
            p for p in all_plugins if needle in p.name.lower() or any(needle in str(a).lower() for a in (p.alias or []))
        ]
        if not matched:
            return f"【已加载插件】未找到匹配 `{plugin_filter}` 的可用插件（当前可用 {len(all_plugins)} 个）。"
        lines: list[str] = [f"【插件详情（匹配 {plugin_filter}，共 {len(matched)} 个）】"]
        for p in matched[:10]:
            state = "已启用" if p.enabled else "已停用"
            prefixes = [str(x) for x in [*(p.force_prefix or []), *(p.prefix or [])] if str(x)]
            prefix_txt = f" | 前缀: {', '.join(prefixes[:6])}" if prefixes else ""
            sv_list = _visible_svs(p, visibility)
            lines.append(f"- {p.name}（{state}，{len(sv_list)} 个服务{prefix_txt}）")
            for sv in sv_list[:15]:
                sv_state = "启用" if sv.enabled else "停用"
                cmds: list[str] = []
                for kind in ("command", "prefix", "fullmatch", "keyword"):
                    if kind in sv.TL:
                        cmds.extend(sv.TL[kind].keys())
                cmd_preview = f"：{', '.join(cmds[:8])}" if cmds else ""
                lines.append(f"  * {sv.name}（{sv_state}）{cmd_preview}")
        return "\n".join(lines)

    enabled_list = [p for p in all_plugins if p.enabled]
    disabled_list = [p for p in all_plugins if not p.enabled]
    lines = [f"【已加载插件】共 {len(all_plugins)} 个（启用 {len(enabled_list)} / 停用 {len(disabled_list)}）"]
    for p in enabled_list[:40]:
        sv_count = len(_visible_svs(p, visibility))
        prefixes = [str(x) for x in [*(p.force_prefix or []), *(p.prefix or [])] if str(x)]
        extra = f"，前缀: {'/'.join(prefixes[:3])}" if prefixes else ""
        lines.append(f"- {p.name}（{sv_count} 服务{extra}）")
    if len(enabled_list) > 40:
        lines.append(f"…其余 {len(enabled_list) - 40} 个已启用插件省略，可传 plugin_filter 精确查询。")
    if disabled_list:
        names = "、".join(p.name for p in disabled_list[:20])
        suffix = f" 等 {len(disabled_list)} 个" if len(disabled_list) > 20 else ""
        lines.append(f"已停用插件：{names}{suffix}")
    return "\n".join(lines)


def _format_skills_section(visibility: "CallerVisibility") -> str:
    from gsuid_core.ai_core.skills import skills, get_skill_source, get_enabled_skills

    enabled_map = get_enabled_skills(visibility)
    scoped = bool(visibility.events)
    disabled_count = max(0, len(skills) - len(enabled_map)) if not scoped else 0
    if not enabled_map and scoped:
        return "【AI 技能】当前会话未启用任何技能。"
    if not skills:
        return "【AI 技能】当前未加载任何技能。"
    source_label = {"builtin": "框架内置", "plugin": "插件", "data": "本地"}
    header = (
        f"【AI 技能】当前可用 {len(enabled_map)} 个"
        if scoped
        else f"【AI 技能】共 {len(skills)} 个（启用 {len(enabled_map)} / 停用 {disabled_count}）"
    )
    lines = [header]
    for name in sorted(enabled_map)[:30]:
        src, owner = get_skill_source(name)
        tag = source_label[src] if src in source_label else src
        if src == "plugin" and owner:
            tag = f"插件:{owner}"
        lines.append(f"- `{name}`（{tag}）")
    if len(enabled_map) > 30:
        lines.append(f"…另有 {len(enabled_map) - 30} 个已启用技能，可调 list_skills 查看。")
    return "\n".join(lines)


def _format_subsystems_section(visibility: "CallerVisibility") -> str:
    from gsuid_core.gss import gss
    from gsuid_core.ai_core.register import get_all_tools
    from gsuid_core.ai_core.configs.ai_config import ai_config, mcp_server_config
    from gsuid_core.ai_core.agent_node.registry import list_nodes

    ai_on = bool(ai_config.get_config("enable").data)
    mem_on = bool(ai_config.get_config("enable_memory").data)
    rerank_on = bool(ai_config.get_config("enable_rerank").data)
    mcp_srv_on = bool(mcp_server_config.get_config("enable_mcp_server").data)
    tool_count = sum(1 for tb in get_all_tools().values() if visibility.allows_tool_access(tb))
    cap_nodes = [
        n
        for n in list_nodes()
        if n.source != "persona"
        and n.node_id != "capability_evaluator"
        and (n.source != "plugin" or visibility.allows_plugin(n.plugin))
    ]
    # 仅汇总已连入的适配器通道数量与去重前缀，绝不泄露 bot_self_id / IP / Token
    bot_ids = sorted(gss.active_bot.keys())
    adapter_summary = f"{len(bot_ids)} 个在线连接" if bot_ids else "暂无在线连接"

    lines = [
        "【核心模块状态】（不含任何密钥、模型厂商或宿主机路径）",
        f"- AI 核心: {'启用' if ai_on else '关闭'}",
        f"- 记忆系统: {'启用' if mem_on else '关闭'}",
        f"- RAG 重排（Rerank）: {'启用' if rerank_on else '关闭'}",
        f"- MCP Server 导出: {'启用' if mcp_srv_on else '关闭'}",
        f"- 已注册 AI 工具: {tool_count} 个",
        f"- 可用能力代理: {len(cap_nodes)} 个（{', '.join(n.node_id for n in cap_nodes[:12]) or '无'}）",
        f"- Bot 适配器连接: {adapter_summary}",
    ]
    return "\n".join(lines)


@ai_tools(
    category="common",
    capability_domain="框架运行信息",
    covers=[
        "查询早柚核心版本与运行状态",
        "查看当前已安装插件与命令前缀",
        "查看已启用AI技能与子系统开关",
    ],
    code_callable=True,
)
async def get_core_runtime_info(
    ctx: RunContext[ToolContext],
    section: Literal["overview", "plugins", "skills", "subsystems"] = "overview",
    plugin_filter: str = "",
) -> str:
    """查询当前早柚核心（GsCore）实例的实时只读运行信息。

    返回当前版本号、运行环境、已加载插件与服务、已启用技能、Bot 连接数与功能开关状态。
    严格脱敏：绝不返回密钥、Token、注册码、底层模型/厂商名或宿主机本地路径。

    Args:
        ctx: 工具执行上下文
        section: 查询范围——
            "overview"=综合概览（版本/运行时间/插件数/技能数/模块摘要），
            "plugins"=已加载插件清单（配合 plugin_filter 可展开某插件的服务与命令），
            "skills"=当前已启用 AI 技能清单与来源，
            "subsystems"=AI 核心子系统开关与代理/工具统计
        plugin_filter: 可选，section="plugins" 时按插件名或别名筛选并展开服务列表

    Returns:
        结构化的实时框架运行状态文本
    """
    from gsuid_core.version import __version__
    from gsuid_core.ai_core.skills import get_enabled_skills
    from gsuid_core.ai_core.rag.tools import CallerVisibility

    vis = CallerVisibility.from_deps(ctx.deps)
    if section == "plugins":
        return _format_plugins_section(plugin_filter, vis)
    if section == "skills":
        return _format_skills_section(vis)
    if section == "subsystems":
        return _format_subsystems_section(vis)

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    os_name = platform.system() or "Unknown"
    uptime = _format_uptime(time.time() - _PROCESS_START_TS)
    visible_plugins = _visible_plugins(vis)
    total_plugins = len(visible_plugins)
    enabled_plugins = sum(1 for p in visible_plugins if p.enabled)
    enabled_skills = get_enabled_skills(vis)

    parts = [
        "【早柚核心（GsCore）实时运行概览】",
        f"- 框架版本: v{__version__}",
        f"- 运行环境: Python {py_ver} / {os_name}",
        f"- 已运行时长: {uptime}",
        f"- 插件状态: 启用 {enabled_plugins} / 共 {total_plugins} 个（详情调 section='plugins'）",
        f"- AI 技能: 可用 {len(enabled_skills)} 个（详情调 section='skills'）",
        "",
        _format_subsystems_section(vis),
    ]
    return "\n".join(parts)
