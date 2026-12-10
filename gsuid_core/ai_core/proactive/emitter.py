"""统一主动消息发送闭包。

详细设计 / 决策依据：``plans/proactive_message_session_unification_20260529.md`` §3.1。

核心入口 ``emit_proactive_message`` 是**所有"框架在 LLM run 之外注入到用户
会话"的主动输出**唯一出口（Heartbeat 决策播报 / ScheduledTask 任务结果 /
Kanban 子任务转译 / Kanban 失败播报 / 工具主动发送等）。它在内部按序完成：

1. **C8 防撞车**：调 ``UnifiedProactiveDispatcher.should_suppress_heartbeat``。
   语义保留为 "Heartbeat 会被任何其它来源抑制"——其它来源之间不互相抑制，
   避免误杀 ScheduledTask / Kanban 的关键播报。
2. **bot.send**：单次发送；``message_history`` 由 ``_Bot.target_send`` 内部
   写入，metadata 中含 ``proactive=True / proactive_source / trigger_reason``。
   旧 Heartbeat 里"手动再写一次 ``history_manager.add_message``" 的分支
   必须删掉（否则同一条消息会落 message_history 两次）。
3. **主 session 同步**：在用户绑定 ``GsCoreAIAgent`` 中追加一条 assistant-only
   ``ModelMessage``，并在 ``AISessionLogger`` 写一条 ``proactive_emission``
   entry。session 不存在时不做强制创建——主动消息可以"不进 LLM 历史"，
   但日志/网关仍要登记。
4. **C8 网关登记**：``register_send(target_key, source, summary)``——
   旧 Heartbeat / ScheduledTask 是各自手动调，本入口统一调用一次。
"""

from __future__ import annotations

import re
import time
from typing import Dict, List, Literal, Optional
from pathlib import Path

from gsuid_core.bot import Bot, _Bot
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.ai_core.delivery import send_chat_result
from gsuid_core.ai_core.protocol_text import is_silence_marker
from gsuid_core.ai_core.session_logger import ProactiveSource
from gsuid_core.ai_core.proactive.policy import (
    ProactiveChannel,
    ProactiveGateInput,
    evaluate_proactive_gate,
    is_session_scope_banned,
)

# 主动消息统一网关（proactive/dispatcher.py），本模块直接复用其单例，
# 不重复实现"防撞车 + 合并语境"语义。
from gsuid_core.ai_core.proactive.dispatcher import get_dispatcher, make_target_key
from gsuid_core.ai_core.agent_run.speech_policy import SpeechContext

# 旧 dispatcher.register_send 兼容字面量集合。
LegacyDispatcherSource = Literal["heartbeat", "task", "autonomy"]

_ANGLE_AT_UID_RE = re.compile(r"<@([^<>\s]+)>")


def build_proactive_speech_context(
    event: Event,
    message: str,
    *,
    source: str,
    persona_name: str | None,
    at_user_id: str | None = None,
) -> SpeechContext:
    """为主动/定时播报构造 SpeechContext：目标含非主人或公开群发时禁称主人称呼。"""
    from gsuid_core.ai_core.utils import _is_master_user
    from gsuid_core.ai_core.persona.settings import get_master_title

    title = get_master_title(persona_name).strip()
    if not title:
        return SpeechContext(policy="free", forbid_title="")

    mentioned: list[str] = [m.group(1).strip() for m in _ANGLE_AT_UID_RE.finditer(message or "") if m.group(1).strip()]
    if at_user_id and at_user_id.strip():
        mentioned.append(at_user_id.strip())
    if mentioned:
        if any(not _is_master_user(uid) for uid in mentioned):
            return SpeechContext(policy="free", forbid_title=title)
        return SpeechContext(policy="free", forbid_title="")

    if not event.group_id:
        uid = str(event.user_id or "").strip()
        if not uid or not _is_master_user(uid):
            return SpeechContext(policy="free", forbid_title=title)
        return SpeechContext(policy="free", forbid_title="")

    return SpeechContext(policy="free", forbid_title=title)


def _channel_of_source(source: ProactiveSource) -> ProactiveChannel:
    if source == "heartbeat":
        return "heartbeat"
    if source == "autonomy":
        return "autonomy_send"
    if source == "scheduled_task":
        return "scheduled_task"
    if source == "kanban":
        return "kanban"
    return "tool"


def _resolve_active_bot(event: Event) -> Optional["_Bot"]:
    """只按 ``event.WS_BOT_ID`` 解析底层 ``_Bot``；缺失则返回 None。"""
    from gsuid_core.gss import gss

    if event.WS_BOT_ID and event.WS_BOT_ID in gss.active_bot:
        return gss.active_bot[event.WS_BOT_ID]
    return None


def _task_id_from_reason(trigger_reason: str) -> str:
    return trigger_reason.removeprefix("task_id=").strip() if trigger_reason.startswith("task_id=") else ""


def _target_key(event: Event) -> str:
    """C8 网关目标标识：群聊用 group_id，私聊用 user_id（与 decision/inspector 同口径）。"""
    return make_target_key(event.group_id, event.user_id)


async def _sync_to_main_session(
    event: Event,
    message: str,
    source: ProactiveSource,
    trigger_reason: str,
    generator_log_files: List[str],
) -> None:
    """把这条主动消息同步进用户绑定的 ``GsCoreAIAgent`` 历史 + session_logger。

    两条路径：
    1. **活跃 session**：主 session 在内存注册表中 → 追加 assistant-only turn +
       proactive_emission entry + link_agent，并立即持久化（避免巡检间隔内
       session 被空闲清理导致 entry 丢失）。
    2. **磁盘回退**：主 session 不在注册表（已被空闲清理 / 用户从未与 AI 说过话）
       → 调 ``AISessionLogger.log_standalone_proactive`` 用临时 logger 走统一的
       会话窗口续写 + _build_data 写盘，格式与活跃 session 一致；窗口内续写既有
       文件，超时 / 从未对话过则新建，保证主动消息不丢失。
    """
    from gsuid_core.ai_core.gs_agent import GsCoreAIAgent
    from gsuid_core.ai_core.session_logger import AISessionLogger
    from gsuid_core.ai_core.session_registry import get_ai_session_registry

    session_id: str = event.session_id
    if not session_id:
        return
    registry = get_ai_session_registry()
    session: Optional[GsCoreAIAgent] = registry.get_ai_session(session_id)

    if session is None:
        try:
            from gsuid_core.ai_core.ai_router import get_ai_session

            session = await get_ai_session(event)
        except Exception:
            session = None

    if session is None:
        # 主 session 无法创建时走磁盘回退路径，使用临时 logger 续写对应窗口日志。
        AISessionLogger.log_standalone_proactive(
            session_id=session_id,
            source=source,
            content=message,
            trigger_reason=trigger_reason,
            generator_log_files=generator_log_files,
        )
        return

    # 将生成子 Agent（决策/转译/执行体）登记到主 session 的 linked_agents。
    # 使用日志文件的 stem 作为回溯标识。
    for log_file in generator_log_files:
        session._session_logger.link_agent(
            agent_session_id=Path(log_file).stem,
            agent_session_uuid="",
            agent_type="proactive_generator",
            persona_name=session.persona_name,
            create_by=f"Proactive_{source}",
            log_file=log_file,
        )
    # 追加 assistant-only turn + 写 proactive_emission entry
    tid = _task_id_from_reason(trigger_reason)
    sync_content = (
        f"[定时任务 {tid} · 由@{event.user_id}创建]\n{message}"
        if source == "scheduled_task" and event.user_id and tid
        else message
    )
    session.append_proactive_assistant_turn(
        content=sync_content,
        source=source,
        trigger_reason=trigger_reason,
        generator_log_files=generator_log_files,
    )
    # 主动消息写入后立即落盘，避免会话被空闲清理时丢失。
    session._session_logger._persist_sync()


def resolve_event_session_identity(event: Event) -> None:
    """补齐事件缺失或为 ``0`` 的 ``bot_self_id`` 与 ``bot_id``，避免会话查找落空。"""
    if event.bot_self_id and event.bot_self_id != "0":
        return
    from gsuid_core.message_history import get_history_manager

    res_bid, res_self = get_history_manager().resolve_session_identity(
        ws_bot_id=event.WS_BOT_ID,
        bot_id=event.bot_id,
        target_type=event.user_type,
        target_id=event.group_id if event.user_type != "direct" else event.user_id,
    )
    if res_self:
        event.bot_self_id = res_self
        if not event.bot_id or event.bot_id == "Bot" or event.bot_id == event.WS_BOT_ID:
            event.bot_id = res_bid
        if not event.real_bot_id or event.real_bot_id == "Bot" or event.real_bot_id == event.WS_BOT_ID:
            event.real_bot_id = event.bot_id


async def emit_proactive_message(
    event: Event,
    message: str,
    *,
    source: ProactiveSource,
    trigger_reason: str,
    generator_log_files: Optional[List[str]] = None,
    bot: Optional[Bot] = None,
    suppress_when_heartbeat_recent: bool = True,
    at_user_id: Optional[str] = None,
    persona_name: Optional[str] = None,
    source_group_id: str = "",
    user_text: str = "",
) -> bool:
    """统一主动消息出口（经过主动策略门与防撞车检查；沉默信号或无连接返回 False）。"""
    if not message or not message.strip() or is_silence_marker(message.strip()):
        return False
    files: List[str] = list(generator_log_files or [])
    resolve_event_session_identity(event)
    target_key: str = _target_key(event)
    dispatcher = get_dispatcher()

    # 1) 统一主动策略门：禁言拦截（heartbeat/autonomy；放行 scheduled_task/kanban）与 C8 防撞车。
    gate = evaluate_proactive_gate(
        ProactiveGateInput(
            channel=_channel_of_source(source),
            persona_name=persona_name or "",
            target_key=target_key,
            is_direct=not event.group_id,
            scope_banned=is_session_scope_banned(event.session_id),
            check_c8_gap=suppress_when_heartbeat_recent,
            c8_gap_blocked=suppress_when_heartbeat_recent and dispatcher.should_suppress_heartbeat(target_key),
        )
    )
    if not gate.allowed:
        if gate.code == "scope_banned":
            logger.debug(t("log.ai.heartbeat_session_muted_skipping", p0=event.session_id))
        else:
            logger.debug(
                t(
                    "log.ai.proactiveemitter_c8_suppressed_source",
                    source=source,
                    target_key=target_key,
                )
            )
        return False

    # 2) 解析 Bot 实例；若调用方提前构造了缺身份的 Bot，同步补齐后的身份字段。
    if bot is None:
        _bot = _resolve_active_bot(event)
        if _bot is None:
            logger.warning(
                t(
                    "log.ai.proactiveemitter_available_bot_proactive_fail",
                    source=source,
                    target_key=target_key,
                )
            )
            return False
        bot = Bot(_bot, event)
    else:
        if event.bot_self_id and (not bot.bot_self_id or bot.bot_self_id == "0"):
            bot.bot_self_id = event.bot_self_id
        if event.bot_id and (not bot.bot_id or bot.bot_id == "Bot" or bot.bot_id == event.WS_BOT_ID):
            bot.bot_id = event.bot_id

    # 3) 实际发送；外层调用入口已处理异常上下文，此层依 §1.1 不做额外兜底。
    extra_metadata: dict[str, object] = {
        "proactive": True,
        "proactive_source": source,
        "trigger_reason": trigger_reason,
    }
    if source == "scheduled_task":
        extra_metadata["speech_channel"] = "scheduled_task"
        if event.user_id:
            extra_metadata["task_creator_id"] = str(event.user_id)
        if tid := _task_id_from_reason(trigger_reason):
            extra_metadata["source_label"] = tid
    from gsuid_core.ai_core.outbound import rewrite_cq_at, record_outbound, proactive_directed_target
    from gsuid_core.ai_core.output_gate import pre_send_gate
    from gsuid_core.ai_core.persona.settings import persona_name_from_event
    from gsuid_core.ai_core.control.directive import GateDecision

    pname = persona_name or persona_name_from_event(event)
    out_msg = rewrite_cq_at(message)
    if not out_msg or not out_msg.strip() or is_silence_marker(out_msg.strip()):
        return False
    if out_msg:
        _bag: Dict[str, object] = {}
        if pname:
            _bag["persona_name"] = pname
        _speech_ctx = build_proactive_speech_context(
            event,
            out_msg,
            source=source,
            persona_name=pname,
            at_user_id=at_user_id,
        )
        _gr = pre_send_gate(
            out_msg,
            _bag,
            user_text=user_text,
            channel="main",
            is_group=bool(event.group_id),
            speech_ctx=_speech_ctx,
        )
        if _gr.decision is GateDecision.FUSE:
            logger.warning(t("log.ai.firewall_result_hit_ooc_red", p0="fuse", p1="proactive"))
            return False
        if _gr.decision is GateDecision.REWRITE or (_gr.defer_ooc and _gr.ooc_hit is not None):
            # 主动播报没有 run 可让人格重说，也不发罐头：不播报（§1.9）
            logger.warning(
                t(
                    "log.ai.firewall_result_hit_ooc_red",
                    p0=(_gr.ooc_hit.category if _gr.ooc_hit is not None else _gr.policy),
                    p1=(_gr.ooc_hit.matched if _gr.ooc_hit is not None else _gr.detail),
                )
            )
            return False
        if _gr.decision is GateDecision.FALLBACK:
            out_msg = _gr.send_text
            if not out_msg:
                return False
        elif _gr.send_text:
            out_msg = _gr.send_text
    from gsuid_core.ai_core.inbox.turn import detached_turn_scope
    from gsuid_core.ai_core.persona.speaking_ctx import set_speaking_persona, reset_speaking_persona

    _speaking_token = set_speaking_persona(pname or "")
    try:
        with detached_turn_scope():
            delivered = await send_chat_result(
                bot,
                out_msg,
                ev=event,
                extra_metadata=extra_metadata,
                ooc_check=False,
                at_user_id=at_user_id,
            )
    finally:
        reset_speaking_persona(_speaking_token)

    if delivered is False:
        return False

    await record_outbound(
        ev=event,
        session_id=event.session_id or "",
        text=out_msg,
        image_id="",
        topic="",
        target_user=at_user_id or proactive_directed_target(event, out_msg),
        target_name="",
    )

    # 4) 同步到用户主 session（pydantic_ai 历史 + session_logger）
    if not event.group_id and event.user_id and pname:
        from gsuid_core.ai_core.database.models import UserFavorability
        from gsuid_core.ai_core.proactive.dm_lease import grant_dm_lease

        grant_dm_lease(
            user_id=event.user_id,
            persona_name=pname,
            bot_id=event.bot_id or "",
            source_group_id=source_group_id,
        )
        # 互惠退避记账：只 UPDATE 既有行，不建行
        await UserFavorability.record_proactive_dm_sent(event.user_id, event.bot_id or "", pname, int(time.time()))

    await _sync_to_main_session(
        event=event,
        message=out_msg,
        source=source,
        trigger_reason=trigger_reason,
        generator_log_files=files,
    )

    # 5) 网关登记发送记录，用于抑制 Heartbeat 频次及收集合并语境。
    if source == "heartbeat":
        legacy_source: LegacyDispatcherSource = "heartbeat"
    elif source == "autonomy":
        legacy_source = "autonomy"
    else:
        legacy_source = "task"
    summary: str = out_msg if source in ("scheduled_task", "heartbeat", "autonomy") else ""
    dispatcher.register_send(target_key, legacy_source, summary, persona_name=pname or "")

    # 存在感：记录主动发信回响 + 本轮发言耗能（按人格分桶）。
    # echo 只记 heartbeat/autonomy——定时任务与 Kanban 播报是通知而非搭话，
    # 没人回复不该喂冷肩冲击。
    if pname:
        from gsuid_core.ai_core.persona.config import persona_config_manager as _pcm
        from gsuid_core.ai_core.persona.presence import record_echo
        from gsuid_core.ai_core.persona.homeostasis import apply_turn_shock, load_homeostasis, save_homeostasis
        from gsuid_core.ai_core.persona.config_rules import read_drive_traits

        if source in ("heartbeat", "autonomy"):
            _is_priv = event.user_type == "direct"
            _tkey = f"private:{event.user_id}" if _is_priv else str(event.group_id or "")
            await record_echo(pname, _tkey, _is_priv, out_msg[:36], time.time())
        _traits = read_drive_traits(_pcm.get_config(pname))
        _hs = await load_homeostasis(pname)
        apply_turn_shock(_hs, _traits, time.time())
        await save_homeostasis(pname, _hs)

        _proactive_journal_tags: Dict[str, str] = {
            "heartbeat": "主动搭话",
            "scheduled_task": "定时提醒",
            "tool": "行动播报",
        }
        if source in _proactive_journal_tags:
            _is_priv_j = event.user_type == "direct" or not event.group_id
            _j_gid = "" if _is_priv_j else str(event.group_id).strip()
            _j_uid = str(event.user_id or "").strip() if _is_priv_j else ""
            if _j_gid or _j_uid:
                import asyncio as _asyncio
                from datetime import datetime as _dt

                from gsuid_core.ai_core.control.lines import SCHEDULED_TASK_FOOTER_PREFIX
                from gsuid_core.ai_core.journal.manager import record_journal_entry
                from gsuid_core.ai_core.journal.storage import JournalEntry
                from gsuid_core.ai_core.journal.sanitizer import is_rejected_journal_body, sanitize_journal_summary

                _body_no_foot = out_msg.split(SCHEDULED_TASK_FOOTER_PREFIX, 1)[0].strip()
                if _body_no_foot and not is_rejected_journal_body(_body_no_foot):
                    _j_summary = sanitize_journal_summary(_body_no_foot, max_chars=110)
                    if _j_summary:
                        _now_dt = _dt.now()
                        _p_entry = JournalEntry(
                            timestamp=_now_dt.timestamp(),
                            date_str=_now_dt.strftime("%Y-%m-%d"),
                            time_str=_now_dt.strftime("%H:%M"),
                            tag=_proactive_journal_tags[source],
                            summary=_j_summary,
                            group_id=_j_gid,
                            requested_by=_j_uid,
                        )
                        _asyncio.create_task(record_journal_entry(_p_entry, target_personas=[pname]))

    logger.info(
        t(
            "log.ai.proactiveemitter_source_target_key_send",
            source=source,
            target_key=target_key,
            trigger_reason=repr(trigger_reason),
        )
    )
    return True
