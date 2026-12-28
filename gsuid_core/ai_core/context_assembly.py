"""Agent 上下文装配共享层（§5.3 装配统一）：生产与评测共用 build_session_system_prompt 与 assemble_dynamic_context。"""

import time
import asyncio
from typing import TYPE_CHECKING, Dict, List, Tuple, Optional

from gsuid_core.bot import Bot
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.ai_core.kits.base import join_named_blocks
from gsuid_core.ai_core.relationship import RelationshipView

if TYPE_CHECKING:
    from gsuid_core.ai_core.hooks import AgentHookContext
    from gsuid_core.ai_core.interaction_scaffold import TurnGraph


async def _load_stable_journal_block(event: Event, persona_name: str) -> Tuple[str, float]:
    """读取生活手账稳定块与最新时间戳，供建会话固化进 system_prompt（§D2）。"""
    if not persona_name:
        return "", time.time()
    from gsuid_core.pool import to_thread
    from gsuid_core.ai_core.journal.manager import JOURNAL_SELF_RECORD_NOTE, read_journal_for_context

    group_id = event.group_id if event.user_type != "direct" else None
    journal_text, latest_ts = await to_thread(read_journal_for_context)(
        persona_name,
        current_group_id=group_id,
        current_user_id=event.user_id,
        since_ts=0.0,
    )
    ts = latest_ts if latest_ts > 0.0 else time.time()
    if not journal_text:
        return "", ts
    return f"【生活手账】\n{journal_text}\n{JOURNAL_SELF_RECORD_NOTE}", ts


async def build_stable_context(
    event: Event,
    persona_name: str = "",
    *,
    include_journal: bool = False,
) -> str:
    """建 session / TTL 刷新时组装固化进 system_prompt 的慢变上下文（§优化 O-3）。

    = self_model 自述块（bot/scope 级，**不含** per-user 关系行）+ 群画像/称呼映射 + 生活手账。
    这些会话期内基本不变，进稳定前缀可跨轮命中缓存；关系/情绪/记忆/历史仍每轮进 user 侧。
    """
    from gsuid_core.ai_core.memory.scope import scope_key_for_conversation

    scope_key = scope_key_for_conversation(event.group_id, str(event.user_id))
    parts: List[str] = []

    async def _self_model_block() -> str:
        from gsuid_core.ai_core.self_cognition import build_self_cognition_context

        # include_relationship=False：关系是 per-user，群 session 共享稳定前缀
        return await build_self_cognition_context(
            bot_id=event.bot_id, persona_name=persona_name, scope_key=scope_key, include_relationship=False
        )

    async def _group_profile_block() -> str:
        if not event.group_id:
            return ""
        from gsuid_core.ai_core.memory.group_profile import (
            collect_persona_surfaces,
            format_context_injection,
        )

        surfaces = collect_persona_surfaces(persona_name)
        return await format_context_injection(scope_key, persona_surfaces=surfaces)

    async def _journal_block() -> str:
        if not include_journal:
            return ""
        block, _ = await _load_stable_journal_block(event, persona_name)
        return block

    results = await asyncio.gather(
        _self_model_block(),
        _group_profile_block(),
        _journal_block(),
        return_exceptions=True,
    )
    for name, r in zip(("self_model 稳定块", "群画像稳定块", "生活手账稳定块"), results):
        if isinstance(r, BaseException):
            logger.debug(t("log.ai.contextassembly_name_injection", name=name, r=r))
        elif r:
            parts.append(r)

    return "\n\n".join(parts)


async def fire_stable_context_hooks(event: Event, persona_name: str = "") -> str:
    """建 session 时开火 H29，收集套件贡献的稳定块（self_model / 群画像）。

    这是**唯一**允许写 system 的点位；dispatcher 会硬拒非建 session 阶段的调用。
    运行中仍然禁止改 system（会打光 provider 前缀缓存）。
    """
    from gsuid_core.ai_core.hooks import AgentHookPoint, AgentHookContext, fire_hooks, should_fire

    if not should_fire(AgentHookPoint.ON_STABLE_CONTEXT):
        return ""
    ctx = AgentHookContext(
        point=AgentHookPoint.ON_STABLE_CONTEXT,
        ev=event,
        session_id=event.session_id,
        persona_name=persona_name or None,
        create_by="Chat",
    )
    await fire_hooks(AgentHookPoint.ON_STABLE_CONTEXT, ctx, stable_context_phase=True)
    from gsuid_core.ai_core.kits.base import STABLE_BLOCK_NAMES

    parts = [ctx.blocks[name] for name in sorted(STABLE_BLOCK_NAMES) if name in ctx.blocks and ctx.blocks[name]]
    return "\n\n".join(parts)


def _session_scope_event(event: Event) -> Event:
    """建群会话前缀时剥离单人身份，仅按群/Bot/区域过滤插件可见性，避免首条发言人名单污染共享前缀。"""
    if not event.group_id:
        return event
    return Event(
        bot_id=event.bot_id,
        bot_self_id=event.bot_self_id,
        user_id="",
        user_pm=6,
        user_type=event.user_type,
        group_id=event.group_id,
        WS_BOT_ID=event.WS_BOT_ID,
    )


async def build_session_system_prompt_with_meta(
    event: Event,
    persona_name: str,
    *,
    clock_date: str | None = None,
) -> Tuple[str, float]:
    """session 级 system prompt 唯一装配点，并返回手账基线时间戳（供 session._anchor_journal_ts 初始化）。"""
    from gsuid_core.ai_core.persona import build_persona_prompt
    from gsuid_core.ai_core.persona.group_context import get_group_context

    group_description = ""
    if event.group_id:
        group_description = await get_group_context(group_id=event.group_id)
    # 套件（self_cognition / group_profile）走 H29 贡献稳定块；无套件时回落内核实现（保 2 参兼容）
    stable_core = await fire_stable_context_hooks(event, persona_name)
    if not stable_core:
        stable_core = await build_stable_context(event, persona_name)
    journal_block, journal_ts = await _load_stable_journal_block(event, persona_name)
    if journal_block and "【生活手账】" not in stable_core:
        extra_stable_context = "\n\n".join(part for part in (stable_core, journal_block) if part)
    else:
        extra_stable_context = stable_core
    from gsuid_core.ai_core.rag.tools import CallerVisibility

    session_visibility = CallerVisibility.from_events(_session_scope_event(event))
    prompt = await build_persona_prompt(
        persona_name,
        group_description=group_description or None,
        extra_stable_context=extra_stable_context or None,
        clock_date=clock_date,
        visibility=session_visibility,
    )
    # 线程视图群聊阅读协议仅在群聊/频道会话注入；私聊无群时间线，跳过省 ~600 字。
    if event.group_id:
        from gsuid_core.ai_core.base_prompts import INBOX_READING_PROTOCOL

        if INBOX_READING_PROTOCOL not in prompt:
            prompt = f"{prompt}\n\n{INBOX_READING_PROTOCOL}"
    return prompt, journal_ts


async def build_session_system_prompt(event: Event, persona_name: str, *, clock_date: str | None = None) -> str:
    """session 级 system prompt 唯一装配点：persona + 群简介 + 稳定前缀（不含动态 mood，保前缀缓存）。"""
    prompt, _ = await build_session_system_prompt_with_meta(event, persona_name, clock_date=clock_date)
    return prompt


def history_line_is_assistant(line: str) -> bool:
    """线程视图助手行：发言以〔已发〕结尾，回执行含 [回执]。"""
    from gsuid_core.ai_core.control.lines import THREAD_SENT_MARK

    stripped = line.rstrip()
    return stripped.endswith(THREAD_SENT_MARK) or "[回执]" in stripped


async def assemble_dynamic_context(
    *,
    query: str,
    user_id: str,
    bot_id: str,
    persona_name: Optional[str],
    mood_key: str,
    group_id: Optional[str] = None,
    rel: Optional[RelationshipView] = None,
    history_context: str = "",
    memory_context_text: str = "",
    soft_triggered: bool = False,
    intent: str = "",
    recent_report_titles: Tuple[str, ...] = (),
    prev_turn_used_tools: bool = False,
    event: Optional[Event] = None,
    bot: Optional[object] = None,
    hook_ctx: Optional["AgentHookContext"] = None,
) -> Tuple[str, bool]:
    """每轮 user 侧动态注入的唯一入口（块名与顺序由 CONTEXT_BLOCK_ORDER 单源定义）。"""
    from gsuid_core.ai_core.hooks import AgentHookPoint, AgentHookContext
    from gsuid_core.ai_core.kits.compose import compose_dynamic_context

    ctx = hook_ctx if hook_ctx is not None else AgentHookContext(point=AgentHookPoint.COMPOSE_CONTEXT)
    ctx.point = AgentHookPoint.COMPOSE_CONTEXT
    if ctx.ev is None and event is not None:
        ctx.ev = event
    if isinstance(bot, Bot):
        ctx.bot = bot
    ctx.query = query
    ctx.persona_name = persona_name
    ctx.mood_key = mood_key
    ctx.intent = intent or None
    ctx.relationship = rel
    ctx.soft_triggered = soft_triggered
    ctx.prev_turn_used_tools = prev_turn_used_tools
    ctx.recent_report_titles = recent_report_titles

    # 内核填的两块：history 是消息基础设施；memory 文本由 ⑧ 已检索好（或套件 H05 暂存）
    if history_context:
        ctx.blocks["history"] = history_context
    if memory_context_text and "memory" not in ctx.retrieved:
        ctx.retrieved["memory"] = memory_context_text.strip()

    _, has_actionable = await compose_dynamic_context(ctx, join=False)
    # 内核补齐无人认领的自有块，然后重拼。**不能**只在结果为空时兜底：
    # 总线关闭 / 槽位 off 时调用方传进来的记忆文本会被静默丢掉。
    _ensure_kernel_blocks(ctx)
    memory_text = ctx.blocks["memory"] if "memory" in ctx.blocks else ""
    await _populate_tail_blocks(
        ctx,
        query=query,
        user_id=user_id,
        bot_id=bot_id,
        persona_name=persona_name,
        group_id=group_id,
        history_context=history_context,
        intent=intent,
        memory_text=memory_text,
        event=event,
    )
    _apply_suffix_block_policy(ctx)
    _inject_master_title_hint(ctx)
    text = join_named_blocks(ctx.blocks)
    return text, has_actionable


async def _populate_tail_blocks(
    ctx: "AgentHookContext",
    *,
    query: str,
    user_id: str,
    bot_id: str,
    persona_name: Optional[str],
    group_id: Optional[str],
    history_context: str,
    intent: str,
    memory_text: str,
    event: Optional[Event],
) -> None:
    """将说话人偏好、别名绑定与群提及统一写入命名块，走单源预算与顺序表。"""
    from gsuid_core.ai_core.inbox.turn import current_turn
    from gsuid_core.ai_core.entity_index import strip_surfaces, format_alias_bindings
    from gsuid_core.ai_core.self_cognition import load_speaker_preference_tail
    from gsuid_core.ai_core.memory.group_profile import collect_persona_surfaces

    turn = current_turn()
    if turn is None or len(turn.distinct_speaker_ids) <= 1:
        tail = await load_speaker_preference_tail(
            bot_id,
            persona_name or "",
            user_id,
            existing_text=memory_text,
            query=query,
            active_domains=ctx.assembled_domains,
        )
        if tail:
            ctx.blocks["speaker_preference"] = tail

    persona_surfaces = collect_persona_surfaces(persona_name)
    alias_note = format_alias_bindings(strip_surfaces(query, persona_surfaces))
    if (
        not alias_note
        and history_context
        and (
            len(strip_surfaces(query, persona_surfaces).strip()) <= 24
            or (ctx.turn_graph is not None and bool(ctx.turn_graph.ellipsis_followup))
        )
    ):
        recent_user_lines: list[str] = []
        for line in reversed(history_context.splitlines()):
            stripped_line = line.strip()
            if not stripped_line or history_line_is_assistant(stripped_line):
                continue
            if user_id and f"用户ID:{user_id}" not in stripped_line:
                continue
            recent_user_lines.append(stripped_line)
            if len(recent_user_lines) >= 2:
                break
        if recent_user_lines:
            alias_note = format_alias_bindings(strip_surfaces("\n".join(reversed(recent_user_lines)), persona_surfaces))
    if alias_note:
        ctx.blocks["alias_binding"] = alias_note
        logger.debug(t("log.entity_index.alias_binding_injected", note=alias_note))

    if group_id:
        from gsuid_core.ai_core.mention_resolver import resolve_mentioned_users

        mention_hint = await resolve_mentioned_users(
            query,
            group_id=group_id,
            current_user_id=user_id,
            persona_name=persona_name,
            bot_self_id=str(event.bot_self_id) if event is not None else "",
        )
        if mention_hint:
            ctx.blocks["mention_hint"] = mention_hint


def _ensure_kernel_blocks(ctx: "AgentHookContext") -> None:
    """补齐内核自有块（身份锚 / 记忆正文），已有套件贡献则不覆盖。

    身份锚是密封块（关不掉）；记忆正文由调用方或 H05 提供，渲染成块的格式在这里兜底，
    保证「总闸关 / memory 槽 off」时不丢调用方已经拿到的文本。
    """
    if ctx.persona_name and "identity" not in ctx.blocks and ctx.ev is not None and not ctx.ev.group_id:
        ctx.blocks["identity"] = (
            f"（身份：你是「{ctx.persona_name}」。自我指称只按角色卡；"
            "他人绰号不等于你的身份，禁止改物种/性别/名字去迎合。）"
        )
    if ctx.relationship is not None and "relationship" not in ctx.blocks:
        from gsuid_core.ai_core.self_cognition import build_relationship_context

        ctx.blocks["relationship"] = build_relationship_context(ctx.relationship)
    mem = ctx.retrieved["memory"] if "memory" in ctx.retrieved else ""
    if mem and "memory" not in ctx.blocks:
        ctx.blocks["memory"] = f"[长期记忆]\n{mem}"


# 收件箱结构块永远放行且不占产品帽：待回应列表与证据各有自身尺寸上限。
_ALWAYS_SUFFIX_BLOCKS: frozenset[str] = frozenset({"inbox_pending", "evidence", "alias_binding", "mention_hint"})
_ADDRESSED_FULL_BLOCKS: frozenset[str] = frozenset(
    {
        "voice_anchor",
        "relationship",
        "task",
        "presence",
        "memory",
        "history",
        "plugin_hints",
        "speaker_preference",
    }
    | _ALWAYS_SUFFIX_BLOCKS
)
# 点名 suffix 产品块合计帽。history、独立预算的 memory 及精准尾块在帽外。
_SUFFIX_PRODUCT_CAP = 300
_SUFFIX_EXEMPT_BLOCKS: frozenset[str] = frozenset({"voice_anchor", "history", "speaker_preference"})
_CAP_EXEMPT_BLOCKS: frozenset[str] = (
    frozenset({"voice_anchor", "history", "memory", "speaker_preference"}) | _ALWAYS_SUFFIX_BLOCKS
)
_SUFFIX_KEEP_ORDER: tuple[str, ...] = (
    "task",
    "relationship",
    "presence",
    "plugin_hints",
)


def turn_allows_full_context(tg: Optional["TurnGraph"]) -> bool:
    """私聊、失败回执或群聊点名/跟进/任务/引用轮次允许完整上下文与记忆预取，纯旁听跳过。"""
    if tg is None or not tg.is_group:
        return True
    if tg.call_to_self or tg.ellipsis_followup or tg.task_management or tg.quoted_tome:
        return True
    from gsuid_core.ai_core.inbox.turn import current_turn

    turn = current_turn()
    return turn is not None and turn.has_failure_receipt


def suffix_allowed_blocks(ctx: "AgentHookContext") -> frozenset[str] | None:
    """群聊 suffix 允许的产品块。None = 不过滤（私聊 / 无 TurnGraph）。

    未寻址轮只保留 :data:`_SUFFIX_EXEMPT_BLOCKS`（口吻锚 + 群转录）+ 收件箱结构块
    （``inbox_pending`` / ``evidence``）——寻址与否都得让模型看到谁在找它与依据。
    """
    tg = ctx.turn_graph
    if tg is None or not tg.is_group:
        return None
    if not turn_allows_full_context(tg):
        return _SUFFIX_EXEMPT_BLOCKS | _ALWAYS_SUFFIX_BLOCKS
    return _ADDRESSED_FULL_BLOCKS


def _cap_group_suffix_blocks(blocks: Dict[str, str], cap: int) -> None:
    kept: Dict[str, str] = {}
    for name in _CAP_EXEMPT_BLOCKS:
        if name not in blocks:
            continue
        text = blocks[name].strip()
        if text:
            kept[name] = text
    used = 0
    for name in _SUFFIX_KEEP_ORDER:
        if name not in blocks:
            continue
        text = blocks[name].strip()
        if not text:
            continue
        room = cap - used
        if room <= 0:
            break
        if len(text) > room:
            text = text[: max(0, room - 1)] + "…"
        kept[name] = text
        used += len(text)
    for name in list(blocks):
        if name in kept:
            blocks[name] = kept[name]
        else:
            del blocks[name]


def _apply_suffix_block_policy(ctx: "AgentHookContext") -> None:
    allowed = suffix_allowed_blocks(ctx)
    if allowed is None:
        return
    for name in list(ctx.blocks):
        if name not in allowed:
            del ctx.blocks[name]
    if allowed:
        _cap_group_suffix_blocks(ctx.blocks, _SUFFIX_PRODUCT_CAP)


def master_title_turn_hint(ctx: "AgentHookContext") -> str:
    """含非主人的群聊轮：可剥的禁止 TITLE hint。纯主人轮不写。"""
    if ctx.ev is None or not ctx.ev.group_id:
        return ""
    from gsuid_core.ai_core.utils import _is_master_user
    from gsuid_core.ai_core.inbox.turn import current_turn

    turn = current_turn()
    rel = ctx.relationship
    if turn is not None and len(turn.distinct_speaker_ids) > 1:
        if all(_is_master_user(u) for u in turn.distinct_speaker_ids):
            return ""
    elif rel is None or rel.is_master:
        return ""
    from gsuid_core.ai_core.persona.settings import get_master_title

    title = get_master_title(ctx.persona_name)
    if not title:
        return ""
    from gsuid_core.ai_core.control.lines import master_title_ban_line

    return master_title_ban_line(title)


def _inject_master_title_hint(ctx: "AgentHookContext") -> None:
    hint = master_title_turn_hint(ctx)
    if not hint:
        return
    existing = ctx.blocks["relationship"] if "relationship" in ctx.blocks else ""
    ctx.blocks["relationship"] = f"{existing}\n{hint}".strip() if existing else hint
