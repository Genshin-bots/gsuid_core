"""AI 聊天入口薄编排器：生产 handle_inbox_turn 与评测共用 run_interactive_turn，动态内容仅进 user 侧。"""

import time
import asyncio
from typing import Literal, Optional
from dataclasses import dataclass

# 导入表情包模块以注册 on_core_shutdown 钩子和 @ai_tools
import gsuid_core.ai_core.meme.startup  # noqa: F401
import gsuid_core.ai_core.buildin_tools.meme_tools  # noqa: F401
from gsuid_core.bot import Bot, _Bot
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.ai_core.gate import AIDisabledError
from gsuid_core.ai_core.hooks import HookDecision, AgentHookPoint, AgentHookContext, fire_hooks
from gsuid_core.ai_core.startup import is_ai_core_ready, wait_ai_core_ready
from gsuid_core.message_history import MessageRecord, get_history_manager
from gsuid_core.ai_core.gs_agent import GsCoreAIAgent
from gsuid_core.ai_core.ai_router import get_ai_session
from gsuid_core.ai_core.inbox.turn import (
    InboxTurn,
    bind_turn,
    reset_turn,
    single_turn_from_event,
)
from gsuid_core.ai_core.inbox.state import WakeKind
from gsuid_core.ai_core.thread_view import render_delta
from gsuid_core.ai_core.relationship import RelationshipView, fetch_relationship, collect_priority_speakers
from gsuid_core.message_history.link import EventLink
from gsuid_core.ai_core.content_guard import GuardFlags, annotate_untrusted_message_ex
from gsuid_core.ai_core.protocol_text import is_silence_marker
from gsuid_core.ai_core.turn_pipeline import (
    evaluate_budget,
    check_budget_gate,
    deliver_run_result,
    stamp_current_time,
    apply_summary_guard,
    classify_run_result,
    prev_turn_used_tools,
    recent_report_titles,
    apply_absolute_length_guard,
)
from gsuid_core.ai_core.trigger_bridge import MockBot
from gsuid_core.ai_core.followup_window import (
    note_hard_trigger,
    record_soft_reply,
    record_gate_silence,
)
from gsuid_core.ai_core.inbox.scheduler import TurnOutcome, set_turn_runner, get_inbox_scheduler
from gsuid_core.ai_core.context_assembly import assemble_dynamic_context
from gsuid_core.ai_core.configs.ai_config import ai_config
from gsuid_core.ai_core.multimodal.payload import (
    prepare_media_payload,
    has_model_visible_content,
)
from gsuid_core.ai_core.control.angle_guard import strip_protocol_tags
from gsuid_core.ai_core.persona_reset.guard import is_persona_frozen
from gsuid_core.ai_core.relationship.engine import settle_turn
from gsuid_core.ai_core.interaction_scaffold import (
    admit_pre_router,
    build_turn_graph,
    allow_group_speak,
    has_recent_tool_call,
    recent_history_texts,
)

# AI并发控制配置
MAX_CONCURRENT_AI_CALLS = 10  # 全局最大并发AI调用数
_ai_semaphore = asyncio.Semaphore(MAX_CONCURRENT_AI_CALLS)  # AI并发信号量


def interactive_llm_in_use() -> bool:
    # Semaphore 没有公开的占用数。_value 是剩余许可，小于上限说明聊天还占着槽。
    return _ai_semaphore._value < MAX_CONCURRENT_AI_CALLS


@dataclass
class InteractiveTurnResult:
    """``run_interactive_turn`` 的一轮结果。评测入口据此组 HTTP，生产入口据此出站。"""

    result: str
    result_text: str
    is_silence: bool
    is_error: bool
    intent: str
    silenced_early: bool
    rel: Optional[RelationshipView]
    delivered_text: str = ""
    sent_media: bool = False


@dataclass
class PassiveChatResult:
    """``run_passive_interactive_chat`` 的早退/完成结果（H01 之前到 turn）。"""

    status: Literal["ok", "silence", "disabled", "not_ready", "budget"]
    turn: Optional[InteractiveTurnResult] = None


async def _wait_core_ready() -> bool:
    """AI 核心未就绪时等待迁移完成，避免迁移期间处理聊天触发旧向量查询。"""
    try:
        if is_ai_core_ready():
            return True
        logger.info(t("log.ai.gscore_init_done_migrate_msg_ai"))
        if not await wait_ai_core_ready(timeout=300.0):
            logger.warning(t("log.ai.gscore_core_initialization_wait"))
            return False
    except Exception as e:
        logger.warning(t("log.ai.gscore_check_core_init", e=e))
    return True


async def run_passive_interactive_chat(
    bot: Bot,
    event: Event,
    *,
    enqueue_ts: Optional[float] = None,
    soft_triggered: bool = False,
    budget_mode: Literal["gate", "decision", "skip"] = "gate",
    wall_clock_budget: Optional[float] = None,
    return_mode: Literal["always", "return", "by_bot"] = "by_bot",
    deliver: bool = True,
    settle: bool = True,
    outbound_stream: bool = False,
    stats_chat_type: Optional[str] = None,
    sync_delegation: bool = False,
    inbox_turn: Optional[InboxTurn] = None,
) -> PassiveChatResult:
    """适配器与 HTTP Agent 共用的被动聊天入口（不含 ``_ai_semaphore``）。

    顺序：enable / ready → 预算 → H01 → 长度 → 空内容门 → session → turn。
    HTTP 开流前已查预算时传 ``budget_mode="skip"``；墙钟仅 ``HTTP_AGENT:`` session。
    ``outbound_stream`` / ``stats_chat_type`` 由入口传入，loop 与用量记账读取。
    """
    if not ai_config.get_config("enable").data:
        logger.debug(t("log.ai.gscore_service_enabled_skipping"))
        return PassiveChatResult("disabled")
    if not await _wait_core_ready():
        return PassiveChatResult("not_ready")

    query = event.raw_text
    if budget_mode == "gate":
        if not await check_budget_gate(bot, event):
            return PassiveChatResult("budget")
    elif budget_mode == "decision":
        decision = await evaluate_budget(event)
        if decision is not None and not decision.allowed:
            return PassiveChatResult("budget")

    hook_ctx = AgentHookContext(
        point=AgentHookPoint.BEFORE_AI_CHAT,
        ev=event,
        bot=bot if isinstance(bot, Bot) else None,
        session_id=event.session_id,
        create_by="Chat",
        query=query,
        soft_triggered=soft_triggered,
    )
    if await fire_hooks(AgentHookPoint.BEFORE_AI_CHAT, hook_ctx) is not HookDecision.CONTINUE:
        return PassiveChatResult("silence")

    query = apply_absolute_length_guard(event, query)
    hook_ctx.query = query

    _is_at_me = bool(event.is_tome) or event.user_type == "direct"
    _has_visible = bool(query.strip()) or has_model_visible_content(event)
    if not _has_visible and inbox_turn is not None:
        _has_visible = any(
            bool((e.event.raw_text or "").strip()) or has_model_visible_content(e.event) for e in inbox_turn.entries
        )
    if not _has_visible and not _is_at_me:
        logger.info(t("log.ai.gscore_empty_content_visible"))
        return PassiveChatResult("silence")

    from gsuid_core.ai_core.persona.settings import persona_name_from_event

    if not event.group_id and event.user_id:
        from gsuid_core.ai_core.proactive.dm_lease import renew_dm_lease, maybe_switch_dm_lease

        # 私聊开头显式点名其他启用人格 → 租约平滑切换（在 renew 与建 session 之前）
        maybe_switch_dm_lease(
            event.user_id, event.bot_id or "", event.raw_text or "", persona_name_from_event(event) or ""
        )
        renew_dm_lease(user_id=event.user_id, bot_id=event.bot_id or "")

    # 重置期间该人格的会话直接早退，不新建或唤醒 AI 会话对象。
    # 放在租约切换之后：私聊显式换人格时以切换后的目标人格判定冻结。
    if is_persona_frozen(persona_name_from_event(event)):
        return PassiveChatResult("silence")

    session = await get_ai_session(event)
    if is_persona_frozen(session.persona_name):
        return PassiveChatResult("silence")

    from gsuid_core.ai_core.persona.speaking_ctx import set_speaking_persona, reset_speaking_persona

    _speaking_token = set_speaking_persona(session.persona_name or "")
    try:
        # 用户回了私聊 → 清零该人格的未回连击（互惠退避解除）
        if not event.group_id and event.user_id and session.persona_name:
            from gsuid_core.ai_core.database.models import UserFavorability

            await UserFavorability.reset_dm_unanswered(event.user_id, bot.bot_id, session.persona_name)

        if wall_clock_budget is not None and event.session_id.startswith("HTTP_AGENT:"):
            session.wall_clock_budget = wall_clock_budget
        hook_ctx.persona_name = session.persona_name
        turn = await run_interactive_turn(
            bot=bot,
            event=event,
            session=session,
            query=query,
            hook_ctx=hook_ctx,
            soft_triggered=soft_triggered,
            enqueue_ts=enqueue_ts,
            return_mode=return_mode,
            deliver=deliver,
            settle=settle,
            outbound_stream=outbound_stream,
            stats_chat_type=stats_chat_type,
            sync_delegation=sync_delegation,
            inbox_turn=inbox_turn,
        )
        if turn.is_silence:
            return PassiveChatResult("silence", turn=turn)
        return PassiveChatResult("ok", turn=turn)
    finally:
        reset_speaking_persona(_speaking_token)


async def handle_inbox_turn(turn: InboxTurn, ws: _Bot) -> TurnOutcome:
    """收件箱轮次入口：边界内一切异常归一为 TurnOutcome(error=True)。"""
    primary = turn.primary
    bot = Bot(ws, primary.event)
    has_hard = any(e.item.strength == "hard" for e in turn.entries)
    async with _ai_semaphore:
        token = bind_turn(turn)
        from gsuid_core.ai_core.inbox.receipt import (
            is_turn_superseded,
            receipt_tool_policy,
            settle_receipt_entries,
        )
        from gsuid_core.ai_core.command_aside.policy import bind_tool_policy, restore_tool_policy

        # 回执批一律绑工具策略：allow_tools=False 的成功回执整轮禁工具；
        # 失败回执或混有 hard 项时放行工具并按需挂插件只读源码工具。
        pol_tokens = None
        try:
            if any(e.receipt is not None for e in turn.entries):
                if is_turn_superseded(turn, primary.event):
                    return TurnOutcome(reached_model=False, error=False, answered=frozenset())
                _pol_allow, _pol_extra = receipt_tool_policy(turn)
                pol_tokens = bind_tool_policy(_pol_allow or has_hard, _pol_extra)
            result = await run_passive_interactive_chat(
                bot,
                primary.event,
                soft_triggered=not has_hard,
                inbox_turn=turn,
            )
            inner = result.turn
            sent_via_tool = turn.tool_delivered or bool(inner is not None and inner.sent_media)
            if inner is not None and not inner.is_error and (inner.delivered_text or sent_via_tool):
                settle_receipt_entries(
                    turn,
                    inner.delivered_text,
                    turn.persona_name,
                    sent_via_tool=sent_via_tool,
                )
            return TurnOutcome(
                reached_model=turn.reached_model,
                error=bool(inner.is_error) if inner is not None else False,
                answered=frozenset(turn.answered),
            )
        except AIDisabledError as e:
            logger.info(t("log.ai.gate_disabled_capability", capability=e.capability or "agent_run"))
            return TurnOutcome(
                reached_model=turn.reached_model,
                error=False,
                answered=frozenset(turn.answered),
            )
        except Exception as e:
            logger.exception(t("log.inbox.turn_failed", session_id=turn.session_id, error=str(e)))
            return TurnOutcome(
                reached_model=turn.reached_model,
                error=True,
                answered=frozenset(turn.answered),
            )
        finally:
            reset_turn(token)
            if pol_tokens is not None:
                restore_tool_policy(pol_tokens)


def _settle_followup_windows(
    turn: InboxTurn,
    session: Optional[GsCoreAIAgent] = None,
) -> None:
    """按说话人独立结算续聊窗口，避免 followup 被 note_hard_trigger 清零或误算沉默。"""
    delivered_uids = {str(e.item.user_id) for e in turn.entries if e.item.seq in turn.answered and e.item.user_id}
    if not delivered_uids and session is not None and len(turn.distinct_speaker_ids) == 1:
        if session.last_run_sent_visible_reply or session.last_run_sent_image:
            delivered_uids.add(turn.distinct_speaker_ids[0])

    kinds_by_uid: dict[str, set[WakeKind]] = {}
    for e in turn.entries:
        if e.item.user_id:
            kinds_by_uid.setdefault(str(e.item.user_id), set()).add(e.item.kind)

    fw = int(ai_config.get_config("follow_up_window").data or 0)
    fmax = int(ai_config.get_config("follow_up_max_total").data or 0)
    fmax_rep = int(ai_config.get_config("follow_up_max_replies").data or 0)
    scheduler = get_inbox_scheduler()

    for uid, kinds in kinds_by_uid.items():
        delivered = uid in delivered_uids
        if kinds & {"private", "mention", "name", "quote_self"}:
            if delivered:
                note_hard_trigger(turn.session_id, uid, fw, fmax)
        elif "followup" in kinds:
            closed = (
                record_soft_reply(turn.session_id, uid, max_replies=fmax_rep)
                if delivered
                else record_gate_silence(turn.session_id, uid)
            )
            if closed:
                scheduler.dismiss_pending_followups(turn.session_id, turn.persona_name, uid)


async def run_interactive_turn(
    *,
    bot: Bot,
    event: Event,
    session: GsCoreAIAgent,
    query: str,
    hook_ctx: AgentHookContext,
    soft_triggered: bool = False,
    enqueue_ts: Optional[float] = None,
    return_mode: Literal["always", "return", "by_bot"] = "by_bot",
    deliver: bool = True,
    settle: bool = True,
    history_context: Optional[str] = None,
    outbound_stream: bool = False,
    stats_chat_type: Optional[str] = None,
    sync_delegation: bool = False,
    inbox_turn: Optional[InboxTurn] = None,
) -> InteractiveTurnResult:
    """生产与评测共用的一轮编排（H01 之后的分类 / 检索 / 装配 / 结算）。

    调用方只负责建 Event / Session / hook_ctx。分类、检索、群策略门、结算
    必须走这里，否则评测会变成第三套语义。
    """

    turn = inbox_turn if inbox_turn is not None else single_turn_from_event(event, session.persona_name or "")

    history = get_history_manager()
    # 评测 / HTTP：事件未入 A 轨时合成瞬时记录供线程视图渲染（不落库）。
    render_records: list[MessageRecord] = list(history.get_history(event))
    for entry in turn.entries:
        if history.find_by_seq(event, entry.item.seq) is None:
            seq = history.head_seq(event) + 1
            entry.item.seq = seq
            render_records.append(
                MessageRecord(
                    role="user",
                    content=entry.event.raw_text or "",
                    user_id=str(entry.event.user_id or ""),
                    link=EventLink(seq=seq, msg_id=str(entry.event.msg_id or "")),
                )
            )

    # query：单条取原文；同说话人连发多条按行拼接供路由/工具检索完整读取。
    if len(turn.entries) > 1:
        query = "\n".join(e.event.raw_text or "" for e in turn.entries if (e.event.raw_text or "").strip())
        if not query:
            query = turn.primary.event.raw_text or ""
    else:
        query = turn.primary.event.raw_text or ""
    if not query.strip() and turn.primary.receipt is not None:
        query = turn.primary.receipt.user_command or turn.primary.receipt.receipt_text

    bot_id = bot.bot_id if bot is not None else ""
    hook_ctx.persona_name = session.persona_name
    hook_ctx.mood_key = str(event.group_id) if event.group_id else str(event.user_id)
    hook_ctx.query = query
    hook_ctx.soft_triggered = soft_triggered

    _primary_link = next(
        (r.link for r in render_records if r.link is not None and r.link.seq == turn.primary.item.seq), None
    )
    if hook_ctx.inbound_link is None and _primary_link is not None:
        hook_ctx.inbound_link = _primary_link

    from gsuid_core.ai_core.outbound import inspect_quote_relation

    is_rep_bot, is_bystander_q, is_stale_q, quoted_channel = inspect_quote_relation(
        event, records=render_records, primary_link=_primary_link
    )

    # is_tome 仅认协议级定向（私聊 / 真 @Bot）；文本呼名交由 TurnGraph 语言学边界判定。
    _recent_tool = has_recent_tool_call(session.history)
    _is_protocol_tome = (
        (event.user_type == "direct" or any(e.item.kind in ("private", "mention") for e in turn.entries))
        if inbox_turn is not None
        else (bool(event.is_tome) or event.user_type == "direct")
    )
    _pending_seqs = {e.item.seq for e in turn.entries}
    _excluded_seqs = _pending_seqs | {
        e.receipt.command_seq for e in turn.entries if e.receipt is not None and e.receipt.command_seq > 0
    }
    _recent_user_bodies: list[tuple[str, str]] | None = None
    if inbox_turn is not None:
        _recent_user_bodies = [
            (str(r.user_id or ""), r.content)
            for r in render_records
            if r.role == "user" and (r.link is None or r.link.seq not in _excluded_seqs)
        ][-20:]
    _has_at_other = bool(
        event.group_id
        and all(
            e.receipt is None
            and not e.event.at_bot
            and any(str(uid) != str(e.event.bot_self_id) for uid in e.event.at_list)
            for e in turn.entries
        )
    )
    _pure_followup_turn = (soft_triggered and bool(turn.soft_seqs)) if inbox_turn is not None else soft_triggered
    turn_graph = build_turn_graph(
        query,
        persona_name=session.persona_name or "",
        is_tome=_is_protocol_tome,
        user_type=str(event.user_type or ("group" if event.group_id else "direct")),
        primary_speaker=str(event.user_id or ""),
        recent=recent_history_texts(session.history),
        recent_user_bodies=_recent_user_bodies,
        soft_triggered=_pure_followup_turn,
        recent_tool_call=_recent_tool,
        has_reply=bool(event.reply or event.reply_id),
        at_bot=bool(_primary_link and _primary_link.at_self),
        has_at_other=_has_at_other,
        is_reply_to_bot=is_rep_bot,
        is_bystander_quote=is_bystander_q,
        is_stale_quote=is_stale_q,
        quoted_channel=quoted_channel,
    )
    hook_ctx.turn_graph = turn_graph
    # 一段入站门（零 DB / 零 LLM）：寻址门（含协议 @他人）、多人无呼叫互聊与复读刷屏直接拦下。
    if not admit_pre_router(turn_graph):
        logger.info(t("log.ai.gscore_group_open_gate_silence"))
        _settle_followup_windows(turn)
        return InteractiveTurnResult("", "<SILENCE>", True, False, "", True, hook_ctx.relationship)

    await fire_hooks(AgentHookPoint.AFTER_SESSION, hook_ctx)
    rel = hook_ctx.relationship
    if rel is None:
        rel = await fetch_relationship(str(event.user_id), bot_id, session.persona_name or "")
        hook_ctx.relationship = rel

    hist_records = render_records[-30:]
    if not hook_ctx.gate_history and hist_records:
        hook_ctx.gate_history = hist_records[-15:]
    hook_ctx.prev_turn_used_tools = prev_turn_used_tools(session.history, current_user_id=str(event.user_id or ""))
    _reveal_cmd_seqs = tuple(
        e.receipt.command_seq for e in turn.entries if e.receipt is not None and e.receipt.command_seq > 0
    )
    delta_text = render_delta(
        render_records,
        from_seq=turn.from_seq,
        head_seq=turn.head_seq,
        backfill=turn.backfill,
        pending_seqs=tuple(e.item.seq for e in turn.entries),
        persona_name=session.persona_name,
        private=not bool(event.group_id),
        session_id=turn.session_id,
        bot_id=bot_id,
        group_id=str(event.group_id or ""),
        soft_seqs=turn.soft_seqs,
        reveal_command_seqs=_reveal_cmd_seqs,
    )
    hook_ctx.wake_kind = turn.primary.item.kind
    await fire_hooks(AgentHookPoint.CLASSIFY, hook_ctx)
    intent = hook_ctx.intent or ""

    _has_active = hook_ctx.has_actionable or _recent_tool or bool(hook_ctx.prev_turn_used_tools)
    if not allow_group_speak(turn_graph, has_active_task=_has_active, rel=rel):
        logger.info(t("log.ai.gscore_group_open_gate_silence"))
        if settle:
            await _settle_silent_turn(event, bot_id, query, intent, rel, hook_ctx.persona_name or "")
        _settle_followup_windows(turn)
        return InteractiveTurnResult("", "<SILENCE>", True, False, intent, True, rel)
    logger.info(t("log.ai.gscore_ai_intent_mode", intent=intent or "-"))
    if soft_triggered and enqueue_ts is not None:
        enqueue_ts = time.time()

    await session.refresh_model_if_changed()
    user_messages, guard_flags = await prepare_media_payload(
        [(e.item.seq, e.event) for e in turn.entries],
        delta_text,
        session.task_level,
        task_kind=session.task_kind,
    )
    await apply_summary_guard(event, user_messages)
    stamp_current_time(user_messages, now=hook_ctx.clock_at)

    hook_ctx.thread_view_text = delta_text or (history_context or "")
    hook_ctx.assembled_domains = session.get_assembled_capability_domains()
    hook_ctx.priority_speakers = await collect_priority_speakers(
        bot_id=bot_id,
        group_id=str(event.group_id) if event.group_id else None,
        history=hist_records,
        current_user_id=str(event.user_id) if event.user_id else None,
        query=query,
        persona_name=session.persona_name,
    )
    await fire_hooks(AgentHookPoint.RETRIEVE_CONTEXT, hook_ctx)
    # 检索结束后重新计时：ledger dedicated 最长 120s，默认 15s。
    if enqueue_ts is not None:
        enqueue_ts = time.time()

    hook_ctx.recent_report_titles = recent_report_titles(session.history)
    # 群聊与私聊冷启动增量均已在 B 轨线程视图里，仅评测显式传入时透传 history_context。
    hist_block = history_context if history_context is not None else ""
    full_context, has_actionable = await assemble_dynamic_context(
        query=query,
        user_id=str(event.user_id),
        bot_id=bot_id,
        persona_name=session.persona_name,
        mood_key=hook_ctx.mood_key,
        group_id=str(event.group_id) if event.group_id else None,
        rel=rel,
        history_context=hist_block,
        soft_triggered=soft_triggered,
        intent=intent,
        recent_report_titles=hook_ctx.recent_report_titles,
        prev_turn_used_tools=hook_ctx.prev_turn_used_tools,
        event=event,
        bot=bot,
        hook_ctx=hook_ctx,
    )

    from gsuid_core.ai_core.autonomy.delivery import ack_autonomy_merge, peek_autonomy_merge

    merge_line = peek_autonomy_merge(event, session.persona_name or "")
    if merge_line:
        user_messages = [*user_messages, merge_line]

    if turn.backfill:
        session.thread_backfill_due = False
    turn.reached_model = True
    chat_result = await session.run(
        user_message=user_messages,
        bot=bot,
        ev=event,
        rag_context=full_context,
        return_mode=return_mode,
        enqueue_ts=enqueue_ts,
        intent=intent,
        has_active_task=has_actionable,
        turn_graph=turn_graph,
        outbound_stream=outbound_stream,
        stats_chat_type=stats_chat_type,
        sync_delegation=sync_delegation,
    )

    result_text, is_silence, is_error = classify_run_result(chat_result)
    if (
        turn.superseded
        and not session.last_run_sent_visible_reply
        and not session.last_run_sent_image
        and not turn.tool_delivered
    ):
        result_text = "<SILENCE>"
        is_silence = True
        is_error = False
    if merge_line and not is_silence and not is_error:
        ack_autonomy_merge(event, session.persona_name or "")
        from gsuid_core.ai_core.autonomy.micro_arc import load_micro_arcs, save_micro_arcs, consolidate_for_target

        _pn = session.persona_name or ""
        if _pn:
            _arcs = await load_micro_arcs(_pn)
            consolidate_for_target(_arcs, event.group_id or "", event.user_id or "")
            await save_micro_arcs(_pn, _arcs)

    if deliver:
        await deliver_run_result(
            bot,
            event,
            chat_result,
            result_text=result_text,
            is_silence=is_silence,
            is_error=is_error,
            intent=intent,
        )
    if not is_error:
        _settle_followup_windows(turn, session)
        if event.group_id:
            from gsuid_core.ai_core.peer_bot import note_self_reply, record_agent_engaged

            _gid_pb = str(event.group_id)
            _uid_pb = str(event.user_id or "")
            _spoke = session.last_run_sent_visible_reply or (bool(result_text) and not is_silence)
            if _spoke:
                note_self_reply(_gid_pb)
                if _uid_pb:
                    record_agent_engaged(_gid_pb, _uid_pb)

    delivered_parts: list[str] = []
    if not is_error:
        for sent in session._run_sent_order:
            s_clean = sent.strip()
            if s_clean and not is_silence_marker(s_clean) and s_clean not in delivered_parts:
                delivered_parts.append(s_clean)
        if result_text and not is_silence:
            r_clean = result_text.strip()
            if r_clean and r_clean not in delivered_parts:
                delivered_parts.append(r_clean)
    delivered_text = "\n".join(delivered_parts)
    if settle and session.persona_name:
        hook_ctx.tool_names_called = tuple(session._last_attempt_tool_calls)
        # 入档/蒸馏用的是剥签台词；<reply #n> 只留给出站路由。
        from gsuid_core.ai_core.const import THINKING_TEXT_MAX

        hook_ctx.result_text = strip_protocol_tags(result_text).strip()[:200]
        hook_ctx.delivered_text = strip_protocol_tags(delivered_text).strip() if delivered_text else ""
        _think = session._last_attempt_thinking or ""
        hook_ctx.thinking_text = _think[-THINKING_TEXT_MAX:] if _think else ""
        await _settle_and_fire_after_run(
            bot=bot,
            event=event,
            turn=turn,
            hook_ctx=hook_ctx,
            bot_id=bot_id,
            query=query,
            intent=intent,
            rel=rel,
            guard_flags=guard_flags,
            effective=not is_error and (session.last_run_sent_visible_reply or (bool(result_text) and not is_silence)),
            is_silence=is_silence,
            is_error=is_error,
            persona_name=session.persona_name or "",
        )
    return InteractiveTurnResult(
        chat_result,
        result_text,
        is_silence,
        is_error,
        intent,
        False,
        rel,
        delivered_text=delivered_text,
        sent_media=bool(not is_error and session.last_run_sent_image),
    )


async def _settle_and_fire_after_run(
    *,
    bot: Bot,
    event: Event,
    turn: InboxTurn,
    hook_ctx: AgentHookContext,
    bot_id: str,
    query: str,
    intent: str,
    rel: RelationshipView,
    guard_flags: GuardFlags | None,
    effective: bool,
    is_silence: bool,
    is_error: bool,
    persona_name: str = "",
) -> None:
    """⑩ 按说话人独立结算关系温度 + H08 收尾套件（防多人合批张冠李戴扣错分）。"""
    from gsuid_core.ai_core.utils import _is_master_user
    from gsuid_core.ai_core.relationship.dyadic_distill import maybe_schedule_dyadic_distill

    grouped: dict[str, list[Event]] = {}
    answered_uids = {str(e.item.user_id) for e in turn.entries if e.item.seq in turn.answered and e.item.user_id}
    for entry in turn.entries:
        uid = str(entry.item.user_id or entry.event.user_id or "")
        if uid:
            grouped.setdefault(uid, []).append(entry.event)
    if not grouped and event.user_id:
        grouped[str(event.user_id)] = [event]

    primary_uid = str(event.user_id or "")
    primary_outcome = None
    check_guard = bool(ai_config.get_config("content_guard_enable").data)
    multi = len(grouped) > 1
    for uid, ev_list in grouped.items():
        if not multi:
            spk_text = query
            spk_guard = guard_flags
            spk_master = rel.is_master
            spk_eff = effective
        else:
            spk_text = "\n".join(ev.raw_text or "" for ev in ev_list if (ev.raw_text or "").strip())
            hf_tool = hf_sys = hf_enc = False
            if check_guard:
                for ev in ev_list:
                    body = (ev.text or "").strip()
                    if body:
                        _, _fg = annotate_untrusted_message_ex(body)
                        hf_tool = hf_tool or _fg.fake_tool_result
                        hf_sys = hf_sys or _fg.fake_system_hint
                        hf_enc = hf_enc or _fg.encoded_injection
            spk_guard = GuardFlags(fake_tool_result=hf_tool, fake_system_hint=hf_sys, encoded_injection=hf_enc)
            spk_master = rel.is_master if uid == primary_uid else _is_master_user(uid)
            spk_eff = effective and (uid in answered_uids or not answered_uids)
        outcome = await settle_turn(
            user_id=uid,
            bot_id=bot_id,
            user_text=spk_text,
            intent=intent,
            effective=spk_eff,
            silenced=is_silence,
            error=is_error,
            reached_model=True,
            is_master=spk_master,
            guard_flags=spk_guard,
            persona_name=persona_name,
        )
        if primary_outcome is None or uid == primary_uid:
            primary_outcome = outcome
        if persona_name:
            await maybe_schedule_dyadic_distill(
                event=ev_list[0],
                bot=bot,
                user_id=uid,
                bot_id=bot_id,
                persona_name=persona_name,
                score_after=outcome.score_after,
            )
    if primary_outcome is None:
        return
    hook_ctx.point = AgentHookPoint.AFTER_RUN
    hook_ctx.signals = primary_outcome.signals
    hook_ctx.settle_outcome = primary_outcome
    hook_ctx.result_text = query if not hook_ctx.result_text else hook_ctx.result_text
    task = asyncio.create_task(fire_hooks(AgentHookPoint.AFTER_RUN, hook_ctx))

    underlying = _underlying_bot(bot)
    if underlying is not None:
        underlying._add_bg_task(task)
    else:
        logger.warning(t("log.ai.gscore_unable_obtain_bot"))


def _underlying_bot(bot: Bot | _Bot | MockBot) -> _Bot | None:
    """取可挂后台任务的底层 ``_Bot``。先判 ``Bot``，避免 ``Bot`` 继承 ``_Bot`` 时走错支。"""
    if isinstance(bot, Bot):
        return bot.bot
    if isinstance(bot, _Bot):
        return bot
    if isinstance(bot, MockBot) and isinstance(bot._real_bot, Bot):
        return bot._real_bot.bot
    return None


async def _settle_silent_turn(
    event: Event,
    bot_id: str,
    query: str,
    intent: str,
    rel: RelationshipView,
    persona_name: str = "",
) -> None:
    """群策略门静音早退路径结算（reached_model=False：只放行负信号，防冷区吸收态）。"""
    guard = GuardFlags()
    if ai_config.get_config("content_guard_enable").data and event.text:
        _, guard = annotate_untrusted_message_ex(event.text.strip())
    await settle_turn(
        user_id=str(event.user_id),
        bot_id=bot_id,
        user_text=query,
        intent=intent,
        effective=False,
        silenced=True,
        error=False,
        reached_model=False,
        is_master=rel.is_master,
        guard_flags=guard,
        persona_name=persona_name,
    )


# 情绪更新已迁至 ``kits/mood.py``（H08）：六张关键词表在 relationship/signals.py，
# mood 与关系温度一次扫描两用，结论不会再各说各话。

# 模块加载即登记，保证首个 WS 事件到达前 runner 已就位。
set_turn_runner(handle_inbox_turn)
