"""
execute_scheduled_task 定时执行器

当 APScheduler 触发定时任务时，调用此函数执行。

执行模型（§3.3 改造后）：
- 不再把任务 prompt 当 user_message 喂给真用户主 session（否则会污染主
  session 的 ``self.history`` / ``message_history`` / ``session_logger``）。
- 改成派一个 SubAgent 形态的"执行体"——独立 ``session_id`` + ``is_subagent=True``
  + 任务对应 persona 的 system_prompt，任务 prompt 只在 SubAgent 内出现。
- 结果通过 ``emit_proactive_message(source="scheduled_task")`` 统一播报，
  由它一并完成 bot.send / message_history / 主 session 同步 / C8 网关登记。

支持两种任务类型：
- once: 一次性任务，执行后状态变为 executed
- interval: 循环任务，执行后检查是否达到最大执行次数，若未达到则更新下次执行时间
"""

from __future__ import annotations

import json
import time
import random
from typing import TYPE_CHECKING, Callable, Optional
from datetime import datetime, timedelta

from gsuid_core.bot import Bot
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.ai_core.gate import AIDisabledError
from gsuid_core.ai_core.time_display import display_tz
from gsuid_core.ai_core.configs.task_kinds import TASK_SCHEDULED
from gsuid_core.ai_core.persona_reset.guard import is_persona_frozen

from .models import AIScheduledTask
from ..base_prompts import join_framework_constraints

if TYPE_CHECKING:
    from gsuid_core.ai_core.gs_agent import GsCoreAIAgent


def _has_valid_mention_id(text: str) -> bool:
    """检查文本是否已包含可解析的 <@用户ID> 或 [CQ:at,qq=...] 标记。"""
    from gsuid_core.ai_core.outbound import (
        is_mention_id,
        iter_mentions,
        rewrite_cq_at,
        normalize_mention_token,
    )

    return any(is_mention_id(normalize_mention_token(m.group(1))) for m in iter_mentions(rewrite_cq_at(text)))


def _resolve_fallback_at(task: AIScheduledTask, text: str) -> str | None:
    """群内一次性任务正文未显式写出可解析 @ 时，兜底 @ 任务创建者。"""
    if task.task_type != "once" or not task.group_id or not task.user_id:
        return None
    if _has_valid_mention_id(text):
        return None
    return str(task.user_id).strip() or None


# 修复 B1「启动惊群」：已过期任务原先逐个立即执行会瞬时打满 provider（每个拉起子 agent）。
# 改为排进近未来「错峰 + 抖动」补偿窗口，把「立即全部执行」变成「限流补偿」。
_OVERDUE_BASE_DELAY = 20.0  # 秒：启动后先等这么久再补跑第一个（让 core 起稳）
_OVERDUE_SPACING = 8.0  # 秒：相邻补偿任务的基础错峰间隔
_OVERDUE_JITTER = 5.0  # 秒：叠加 [0, JITTER) 随机抖动，进一步打散
_OVERDUE_MAX_WINDOW = 1800.0  # 秒：补偿窗口上限（30 分钟内摊完，堆再多也不无限后延）


def _ensure_aware(dt: datetime | None) -> datetime | None:
    """按显示时区补齐数据库读出的 naive 时间，供 aware 时间安全比较。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=display_tz())
    return dt.astimezone(display_tz())


def next_weekday_dt(dt: datetime) -> datetime:
    """若日期落在周六/周日，顺延至下周一同一时刻（保持时分秒不变）。"""
    wd = dt.weekday()
    if wd == 5:
        return dt + timedelta(days=2)
    if wd == 6:
        return dt + timedelta(days=1)
    return dt


def advance_interval_run_time(
    anchor: datetime | None,
    now: datetime,
    interval_sec: int,
    *,
    weekdays_only: bool = False,
) -> datetime:
    """推进循环任务下次触发时刻；`weekdays_only=True` 时自动跳过周末。"""
    next_run = (anchor or now) + timedelta(seconds=interval_sec)
    while interval_sec > 0 and next_run <= now:
        next_run += timedelta(seconds=interval_sec)
    if weekdays_only:
        next_run = next_weekday_dt(next_run)
        while interval_sec > 0 and next_run <= now:
            next_run = next_weekday_dt(next_run + timedelta(seconds=interval_sec))
    return next_run


def _reschedule_interval_job(task_id: str, interval_sec: int, next_run: datetime) -> None:
    from gsuid_core.aps import scheduler

    if scheduler.get_job(task_id):
        scheduler.remove_job(task_id)
    scheduler.add_job(
        func=execute_scheduled_task,
        trigger="interval",
        seconds=interval_sec,
        start_date=next_run,
        args=[task_id],
        id=task_id,
        replace_existing=True,
    )


async def _gate_scheduled_output(
    raw_result: str,
    *,
    task: AIScheduledTask,
    ev: Event,
    sub_agent: GsCoreAIAgent,
    bot_instance: Bot | None,
) -> str:
    """定时任务关会话前统一过出站闸门；命中 REWRITE/defer_ooc 允许 1 次无工具重写并复检。"""
    from gsuid_core.ai_core.agent_errors import NO_RESULT_TEXT, ERROR_RESULT_PREFIX
    from gsuid_core.ai_core.protocol_text import SILENCE_MARKERS, is_silence_marker

    def _is_bypass(text: str) -> bool:
        return (
            not text
            or is_silence_marker(text)
            or any(m in text for m in SILENCE_MARKERS)
            or text.startswith(ERROR_RESULT_PREFIX)
            or text == NO_RESULT_TEXT
        )

    cand = raw_result.strip()
    if _is_bypass(cand):
        return raw_result
    from gsuid_core.ai_core.outbound import rewrite_cq_at
    from gsuid_core.ai_core.output_gate import pre_send_gate
    from gsuid_core.ai_core.control.lines import TOOL_NAME_LEAK_NUDGE
    from gsuid_core.ai_core.control.directive import GateResult, GateDecision
    from gsuid_core.ai_core.proactive.emitter import build_proactive_speech_context
    from gsuid_core.ai_core.control.policy_ring import master_title_directive
    from gsuid_core.ai_core.agent_run.speech_policy import SpeechContext
    from gsuid_core.ai_core.control.outbound_detectors import EXPOSED_TOOLS_EXTRA_KEY, build_ooc_warning

    exposed = tuple(dict.fromkeys([*_SCHED_EXEC_TOOL_NAMES, *sub_agent._last_attempt_tool_calls]))

    def _eval(text: str) -> tuple[str, SpeechContext, GateResult]:
        rewritten_at = rewrite_cq_at(text)
        speech_ctx = build_proactive_speech_context(
            ev,
            rewritten_at,
            source="scheduled_task",
            persona_name=task.persona_name,
            at_user_id=_resolve_fallback_at(task, rewritten_at),
        )
        extra: dict[str, object] = {EXPOSED_TOOLS_EXTRA_KEY: exposed}
        if task.persona_name:
            extra["persona_name"] = task.persona_name
        gr = pre_send_gate(
            rewritten_at,
            extra,
            user_text=task.task_prompt or "",
            channel="main",
            is_group=bool(ev.group_id),
            speech_ctx=speech_ctx,
        )
        return rewritten_at, speech_ctx, gr

    rewritten_at, speech_ctx, gr = _eval(cand)
    if gr.decision is GateDecision.FUSE or (gr.decision is GateDecision.FALLBACK and not (gr.send_text or "").strip()):
        return "<SILENCE>"
    if gr.decision is GateDecision.REWRITE or (gr.defer_ooc and gr.ooc_hit is not None):
        if gr.policy == "speech_policy" and gr.detail == "master_title" and speech_ctx.forbid_title:
            retry_hint = master_title_directive(speech_ctx.forbid_title).observation
        elif gr.ooc_hit is not None:
            retry_hint = build_ooc_warning(gr.ooc_hit)
        else:
            retry_hint = gr.feedback or TOOL_NAME_LEAK_NUDGE
        prev_dynamic = sub_agent.dynamic_tools
        sub_agent.dynamic_tools = False
        try:
            rewritten_raw = await sub_agent.run(
                user_message=retry_hint,
                bot=bot_instance,
                ev=ev,
                tools=[],
                return_mode="return",
                budget_gate=True,
                is_framework_injection=True,
            )
        finally:
            sub_agent.dynamic_tools = prev_dynamic
        rewritten = str(rewritten_raw).strip() if rewritten_raw else ""
        if _is_bypass(rewritten):
            return str(rewritten_raw) if rewritten_raw else "<SILENCE>"
        rewritten_at2, _, gr2 = _eval(rewritten)
        if (
            gr2.decision is GateDecision.FUSE
            or gr2.decision is GateDecision.REWRITE
            or (gr2.defer_ooc and gr2.ooc_hit is not None)
            or (gr2.decision is GateDecision.FALLBACK and not (gr2.send_text or "").strip())
        ):
            logger.warning(
                t(
                    "log.ai.firewall_result_hit_ooc_red",
                    p0=(gr2.ooc_hit.category if gr2.ooc_hit is not None else gr2.policy),
                    p1=(gr2.ooc_hit.matched if gr2.ooc_hit is not None else gr2.detail),
                )
            )
            return "<SILENCE>"
        return gr2.send_text or rewritten_at2
    return gr.send_text or rewritten_at


# 安全限制：最大循环执行次数
MAX_EXECUTION_LIMIT = 150

# 中性执行者 prompt：任务执行体不注入 persona。生产事故（plans/prod_session_review §4）：
# persona 的"想说就说"压过任务里的静默条款，条件未满足时仍向群里播报闲聊。
SCHEDULED_TASK_EXECUTOR_PROMPT = (
    "你是定时任务执行器（不是角色扮演）。你收到的任务指令来自用户先前的预约。\n"
    "执行规则（优先级最高，覆盖任何风格要求）：\n"
    "1. 任务指令中的发送条件/静默条款是硬约束：条件不满足时只输出 <SILENCE>，"
    "不输出任何其他内容。\n"
    "2. 需要发送时，你的输出就是将直接发给用户的消息本体：中性、简洁、信息完整，"
    "不扮演角色、不加语气词。\n"
    "3. 循环任务跨次比对状态统一用 state_set / state_get 读写任务消息里给出的固定 state_key，"
    "严禁猜测其他键名、翻找聊天记忆或扫描文件系统；抓取网页/RSS 原文直接调 web_fetch_tool。"
)

# 定时任务专用核心工具：直挂抓取与持久状态，剔除 Chat 社交核工具（record_meme/read_life_journal 等）。
_SCHED_EXEC_TOOL_NAMES: tuple[str, ...] = (
    "web_fetch_tool",
    "web_search_tool",
    "state_get",
    "state_set",
    "state_list",
    "find_tools",
    "call_tool",
    "create_subagent",
    "read_handle",
    "search_cognition",
    "read_image",
    "load_skill",
    "run_code",
)


def scheduled_task_state_key(task_id: str) -> str:
    """循环定时任务的确定性状态键，避免每次无状态执行盲猜不同键名。"""
    return f"sched:{task_id}"


async def execute_scheduled_task(task_id: str) -> None:
    """
    执行定时 AI 任务

    这是被 APScheduler 调用的统一执行器。当时间到达时，
    此函数会：
    1. 从数据库读取任务信息
    2. 构建 Event 对象
    3. 派 SubAgent 执行体（独立 session、独立日志、不污染主 session）
    4. 通过 emit_proactive_message 把结果以"主动消息"形式播报给用户，同时
       同步进主 session 的 pydantic_ai 历史与 session_logger
    5. 对于循环任务，更新下次执行时间或标记为已完成

    Args:
        task_id: 任务ID，从 APScheduler 传递
    """
    from gsuid_core.aps import scheduler
    from gsuid_core.gss import gss
    from gsuid_core.ai_core.configs.ai_config import ai_config

    # 检查AI总开关
    if not ai_config.get_config("enable").data:
        logger.info(t("log.scheduler.skip_task_master_ai_switch_off", task_id=task_id))
        return

    logger.info(t("log.scheduler.sched_scheduled_task_id", task_id=task_id))

    # 1. 从数据库读取任务信息
    tasks = await AIScheduledTask.select_rows(task_id=task_id)

    if not tasks:
        logger.error(t("log.scheduler.sched_task_exist_id", task_id=task_id))
        return

    task = tasks[0]
    if not isinstance(task, AIScheduledTask):
        task = AIScheduledTask(**task)

    if task.status not in ("pending", "paused"):
        logger.warning(
            t(
                "log.scheduler.sched_task_status_pending_paused",
                task_id=task_id,
                p0=task.status,
            )
        )
        return

    # 人格重置/还原期间不点火：interval job 还在就跳过本拍；补偿用的 date job 已被消费，
    # 不顺延的话循环任务会一直丢到下次重启。
    if is_persona_frozen(task.persona_name):
        logger.info(t("log.scheduler.sched_task_persona_frozen", task_id=task_id, persona=task.persona_name))
        if task.task_type == "interval" and scheduler.get_job(task_id) is not None:
            return
        _schedule_overdue_job(task.task_id, "循环任务" if task.task_type == "interval" else "一次性任务", 0)
        return

    # 仅工作日循环任务落在周末时零消耗跳过，不计入已执行次数并顺延至下个工作日。
    if task.task_type == "interval" and task.weekdays_only:
        now_display = datetime.now(display_tz())
        if now_display.weekday() >= 5:
            interval_sec = task.interval_seconds or 0
            next_run = advance_interval_run_time(
                _ensure_aware(task.next_run_time), now_display, interval_sec, weekdays_only=True
            )
            if task.status == "pending" and interval_sec > 0:
                _reschedule_interval_job(task_id, interval_sec, next_run)
            await AIScheduledTask.update_data_by_data(
                select_data={"task_id": task_id},
                update_data={"next_run_time": next_run},
            )
            logger.info(t("log.scheduler.skip_weekend_task", task_id=task_id, next_run=next_run))
            return

    from gsuid_core.message_history import get_history_manager
    from gsuid_core.ai_core.proactive import resolve_event_session_identity

    resolved_ws, matched_ws = get_history_manager().pick_active_ws_bot_id(
        ws_bot_id=task.WS_BOT_ID,
        bot_id=task.bot_id,
        bot_self_id=task.bot_self_id,
        target_type=task.user_type,
        target_id=task.group_id if task.user_type != "direct" else task.user_id,
        active_bots=gss.active_bot,
    )
    if task.WS_BOT_ID and not matched_ws:
        resolved_ws = ""
    u_type = task.user_type if task.user_type in ("group", "direct", "channel", "sub_channel") else "group"
    ev = Event(
        bot_id=task.bot_id,
        user_id=task.user_id,
        bot_self_id=task.bot_self_id,
        user_type=u_type,
        group_id=task.group_id,
        real_bot_id=task.bot_id,
        msg_id="",
        WS_BOT_ID=resolved_ws or None,
    )
    resolve_event_session_identity(ev)

    bot_instance: Optional[Bot] = None
    if resolved_ws and resolved_ws in gss.active_bot:
        BOT = gss.active_bot[resolved_ws]
        ev.WS_BOT_ID = BOT.bot_id
        bot_instance = Bot(BOT, ev)
    elif task.WS_BOT_ID:
        logger.error(t("log.scheduler.not_found", p0=task.WS_BOT_ID))

    # 4. 派发 SubAgent 执行体完成任务，避免任务指令作为伪 user_input 污染用户主会话。
    try:
        from gsuid_core.ai_core.gs_agent import create_agent
        from gsuid_core.ai_core.proactive import emit_proactive_message
        from gsuid_core.ai_core.agent_errors import NO_RESULT_TEXT, ERROR_RESULT_PREFIX
        from gsuid_core.ai_core.protocol_text import SILENCE_MARKERS, is_silence_marker
        from gsuid_core.ai_core.statistics.manager import statistics_manager

        logger.info(
            t(
                "log.scheduler.sched_scheduled_task_subagent_start",
                p0=task.session_id,
                p1=task.persona_name,
            )
        )

        # 记录触发方式为 scheduled
        statistics_manager.record_trigger(trigger_type="scheduled")

        # 构建任务消息（含结构化上下文、上次有效摘要与循环任务固定持久状态）
        context_block = ""
        if task.structured_context:
            context_block += f"\n\n【结构化上下文】\n{task.structured_context}"
        if task.last_result_summary and not is_silence_marker(task.last_result_summary.strip()):
            context_block += f"\n\n【上次有效执行摘要】\n{task.last_result_summary}"
        if task.task_type == "interval":
            from gsuid_core.ai_core.state_store import state_get_value
            from gsuid_core.ai_core.state_store.tools import resolve_state_scope

            exec_no = (task.current_executions or 0) + 1
            state_scope = resolve_state_scope(task.group_id, task.user_id)
            state_key = scheduled_task_state_key(task.task_id)
            prev_state = await state_get_value(state_scope, state_key)
            if prev_state is not None:
                raw_state_json = json.dumps(prev_state, ensure_ascii=False)
                if len(raw_state_json) > 1500:
                    state_preview = raw_state_json[:1500] + "\n…[状态预览已截断，写回前请先调 state_get 读取完整内容]"
                else:
                    state_preview = raw_state_json
                context_block += (
                    f"\n\n【本任务持久状态（固定键: {state_key}，scope={state_scope}）】\n"
                    f"{state_preview}\n"
                    f'（比对后如需更新基线，直接调用 state_set(key="{state_key}", value=...)，禁止猜其他键名）'
                )
            else:
                context_block += (
                    f"\n\n【本任务持久状态（固定键: {state_key}，scope={state_scope}）】\n"
                    f'（尚未写入基线；如需记录本次条目供下次比对，直接调用 state_set(key="{state_key}", value=...)，'
                    "禁止猜其他键名）"
                )
            context_block += f"\n\n【执行信息】这是第 {exec_no} 次执行"
        task_message = (
            "【定时任务执行】请完成以下任务，直接输出结果（不要有多余的解释）："
            f"\n\n任务内容：{task.task_prompt}{context_block}"
        )
        from gsuid_core.ai_core.control.lines import master_title_ban_line
        from gsuid_core.ai_core.proactive.emitter import build_proactive_speech_context

        _ban_title = build_proactive_speech_context(
            ev,
            "",
            source="scheduled_task",
            persona_name=task.persona_name,
            at_user_id=_resolve_fallback_at(task, ""),
        ).forbid_title
        if _ban_title:
            task_message += f"\n\n{master_title_ban_line(_ban_title)}"

        # 中性执行体：不注入 persona（"发不发"的判定必须在无人格上下文中做，
        # 见 plans/prod_session_review §4）。session_id 独立于真用户 session。
        exec_session_id = f"sched_task_{task.task_id}_{int(time.time())}"

        from gsuid_core.ai_core.agent_run.tools import tools_by_names
        from gsuid_core.ai_core.prompt_group.store import render_prompt

        exec_prompt = join_framework_constraints(
            task.persona_name,
            render_prompt(task.persona_name, "scheduled_executor"),
        )
        sched_tools = tools_by_names(_SCHED_EXEC_TOOL_NAMES, [])

        sub_agent: GsCoreAIAgent = create_agent(
            system_prompt=exec_prompt,
            persona_name=None,
            create_by="ScheduledTask_Exec",
            task_kind=TASK_SCHEDULED,
            session_id=exec_session_id,
            is_subagent=True,
            dynamic_tools=True,
            max_iterations=16,
            wall_clock_budget=180.0,
        )
        sub_agent_logger = sub_agent._session_logger
        sub_agent_log_files: list[str] = []

        # 通过 SubAgent 执行任务（return_mode="return" 拿到文本），先过统一闸门并允许 1 次重写。
        # finally 块确保关闭 SubAgent logger。
        try:
            result: str = await sub_agent.run(
                user_message=task_message,
                bot=bot_instance,
                ev=ev,
                tools=sched_tools if sched_tools else None,
                return_mode="return",
                # 定时任务亦属自主花费：超额硬拦截（决策：autonomous 硬上限），ev 已带 scope。
                budget_gate=True,
            )
            result = await _gate_scheduled_output(
                str(result) if result else "",
                task=task,
                ev=ev,
                sub_agent=sub_agent,
                bot_instance=bot_instance,
            )
        finally:
            if sub_agent_logger is not None:
                sub_agent_log_files.append(str(sub_agent_logger._file_path))
                sub_agent_logger.close()

        # 静默结果不覆写上次有效执行摘要，避免后续轮次丢掉上次真实播报记录。
        result_stripped = str(result).strip() if result else ""
        is_silent_result = bool(
            result_stripped
            and (is_silence_marker(result_stripped) or any(m in result_stripped for m in SILENCE_MARKERS))
        )
        if is_silent_result:
            prev_summary = (task.last_result_summary or "").strip()
            result_summary: Optional[str] = (
                prev_summary
                if (
                    prev_summary
                    and not is_silence_marker(prev_summary)
                    and not prev_summary.startswith("[上次执行失败]")
                )
                else None
            )
        else:
            result_summary = result_stripped[:200] if result_stripped else None

        # 5. 根据任务类型处理
        if task.task_type == "interval":
            # 循环任务处理
            current_exec = (task.current_executions or 0) + 1
            max_exec = task.max_executions or MAX_EXECUTION_LIMIT

            if current_exec >= max_exec:
                # 达到最大执行次数，任务结束；job 统一在 shutdown 时清理以避免异步残留。

                await AIScheduledTask.update_data_by_data(
                    select_data={"task_id": task_id},
                    update_data={
                        "status": "executed",
                        "executed_at": datetime.now(display_tz()),
                        "current_executions": current_exec,
                        "result": result,
                        "last_result_summary": result_summary,
                    },
                )
                logger.info(
                    t(
                        "log.scheduler.sched_task_id_exec",
                        task_id=task_id,
                        current_exec=current_exec,
                    )
                )
            else:
                # 基于原计划触发锚点步进，消除每日执行耗时漂移与 start_date=now 自撞车告警
                interval_sec = task.interval_seconds or 0
                now_display = datetime.now(display_tz())
                anchor = _ensure_aware(task.next_run_time)
                next_run = advance_interval_run_time(
                    anchor,
                    now_display,
                    interval_sec,
                    weekdays_only=bool(task.weekdays_only),
                )

                # 如果任务处于 paused 状态，不要重新注册
                if task.status == "pending":
                    _reschedule_interval_job(task_id, interval_sec, next_run)

                await AIScheduledTask.update_data_by_data(
                    select_data={"task_id": task_id},
                    update_data={
                        "current_executions": current_exec,
                        "next_run_time": next_run,
                        "result": result,
                        "last_result_summary": result_summary,
                    },
                )
                logger.info(
                    t(
                        "log.scheduler.ok_task_id_current_exec_max",
                        task_id=task_id,
                        current_exec=current_exec,
                        max_exec=max_exec,
                        next_run=next_run,
                    )
                )
        else:
            # 一次性任务
            await AIScheduledTask.update_data_by_data(
                select_data={"task_id": task_id},
                update_data={
                    "status": "executed",
                    "executed_at": datetime.now(display_tz()),
                    "result": result,
                    "last_result_summary": result_summary,
                },
            )

        # 6. 推送结果给用户：由统一 emitter 完成发送、历史登记与主动会话同步。
        # 静默闸用包含判定：弱模型常给 <SILENCE> 加附言，整串精确匹配会被穿透（评审修复 E1）
        if is_silent_result:
            logger.info(t("log.scheduler.sched_task_determined_silent", task_id=task_id))
        elif result_stripped.startswith(ERROR_RESULT_PREFIX) or result_stripped == NO_RESULT_TEXT:
            # 失败结果不得原样播报（原始串含 provider body 等内部细节，评审修复 F5）
            logger.warning(
                t(
                    "log.scheduler.sched_task_announcing_sanitized_fail",
                    task_id=task_id,
                    r=result_stripped[:200],
                )
            )
            fail_text = "这次的定时任务没能执行成功，稍后再让我试试吧"
            await emit_proactive_message(
                event=ev,
                message=fail_text,
                source="scheduled_task",
                trigger_reason=f"task_id={task_id}",
                generator_log_files=sub_agent_log_files,
                bot=bot_instance,
                suppress_when_heartbeat_recent=False,
            )
        elif result_stripped:
            fallback_at = _resolve_fallback_at(task, result_stripped)
            sent = await emit_proactive_message(
                event=ev,
                message=result_stripped,
                source="scheduled_task",
                trigger_reason=f"task_id={task_id}",
                generator_log_files=sub_agent_log_files,
                bot=bot_instance,
                suppress_when_heartbeat_recent=False,
                at_user_id=fallback_at,
                persona_name=task.persona_name,
                user_text=task.task_prompt or "",
            )
            if sent:
                logger.info(t("log.scheduler.sched_task_result_pushed_id", task_id=task_id))
            else:
                logger.warning(t("log.scheduler.sched_task_result_suppressed_bot", task_id=task_id))
        else:
            logger.warning(t("log.scheduler.sched_task_result_empty_pushed", task_id=task_id))

    except AIDisabledError as e:
        logger.info(t("log.ai.gate_disabled_capability", capability=e.capability or "agent_run"))
        return

    except Exception as e:
        logger.error(t("log.scheduler.sched_task_id_fail", task_id=task_id, e=e))

        # 更新任务状态为失败；同时把失败信息写入 last_result_summary，
        # 否则循环任务下次执行会读到上一次"成功"的过期摘要，无从得知上次已失败。
        await AIScheduledTask.update_data_by_data(
            select_data={"task_id": task_id},
            update_data={
                "status": "failed",
                "executed_at": datetime.now(display_tz()),
                "error_message": str(e),
                "last_result_summary": f"[上次执行失败] {str(e)[:150]}",
            },
        )


async def reload_pending_tasks() -> int:
    """
    重新加载所有待执行的定时任务到 APScheduler

    在系统启动时调用，确保重启前的待执行任务仍然有效。

    Returns:
        加载的任务数量
    """
    # 查询所有 pending 状态的任务
    tasks = await AIScheduledTask.select_rows(status="pending")

    count = 0
    overdue_idx = 0  # 已过期任务的补偿序号——用于错峰排期，防启动惊群（B1）

    def _schedule_overdue(task_id: str, kind: str) -> None:
        nonlocal overdue_idx, count
        _schedule_overdue_job(task_id, kind, overdue_idx)
        overdue_idx += 1
        count += 1

    for task_data in tasks:
        task = task_data if isinstance(task_data, AIScheduledTask) else AIScheduledTask(**task_data)
        if _register_pending_task(task, _schedule_overdue):
            count += 1

    logger.info(
        t(
            "log.scheduler.sched_reloaded_pending_tasks_load",
            count=count,
            overdue_idx=overdue_idx,
        )
    )
    return count


def _schedule_overdue_job(task_id: str, kind: str, overdue_idx: int) -> None:
    """把一个已过期任务排进近未来的错峰 + 抖动补偿窗口（不再立即执行）。"""
    from gsuid_core.aps import scheduler

    # 超出窗口的序号取模回卷——min 截断会把 idx≥222 的任务全钉在 1800s 同一时刻重造惊群
    spread = (overdue_idx * _OVERDUE_SPACING) % (_OVERDUE_MAX_WINDOW - _OVERDUE_BASE_DELAY)
    delay = _OVERDUE_BASE_DELAY + spread + random.uniform(0, _OVERDUE_JITTER)
    run_date = datetime.now(display_tz()) + timedelta(seconds=delay)
    scheduler.add_job(
        func=execute_scheduled_task,
        trigger="date",
        run_date=run_date,
        args=[task_id],
        id=task_id,
        replace_existing=True,
        # 全局默认 misfire_grace_time=90s：启动卡顿>90s 会静默丢弃补偿 job（任务永滞 pending）
        misfire_grace_time=None,
    )
    logger.info(t("log.scheduler.sched_overdue_kind_queued", kind=kind, task_id=task_id, delay=delay))


def register_restored_task(task: AIScheduledTask, overdue_idx: int) -> None:
    """还原人格备份后把一条 pending 任务重新挂回调度器（已过期的排进补偿窗口）。"""
    _register_pending_task(task, lambda tid, kind: _schedule_overdue_job(tid, kind, overdue_idx))


def _register_pending_task(task: AIScheduledTask, schedule_overdue: Callable[[str, str], None]) -> bool:
    """按任务类型挂 APScheduler job；返回是否按原计划时间直接挂上（过期的走 ``schedule_overdue``）。"""
    from gsuid_core.aps import scheduler

    if task.task_type == "interval":
        next_run = _ensure_aware(task.next_run_time)
        if next_run and task.weekdays_only and next_run.weekday() >= 5:
            next_run = next_weekday_dt(next_run)
        if next_run and next_run > datetime.now(display_tz()):
            scheduler.add_job(
                func=execute_scheduled_task,
                trigger="interval",
                seconds=task.interval_seconds or 0,
                start_date=next_run,
                args=[task.task_id],
                id=task.task_id,
                replace_existing=True,
            )
            logger.info(
                t(
                    "log.scheduler.sched_reloaded_recurring_task_load",
                    p0=task.task_id,
                    p1=next_run,
                )
            )
            return True
        # 已到执行时间或未设置：排进错峰补偿窗口（而非立即执行，防惊群 B1）
        schedule_overdue(task.task_id, "循环任务")
        return False

    trigger = _ensure_aware(task.trigger_time)
    if trigger and trigger <= datetime.now(display_tz()):
        schedule_overdue(task.task_id, "一次性任务")
        return False
    if trigger:
        scheduler.add_job(
            func=execute_scheduled_task,
            trigger="date",
            run_date=trigger,
            args=[task.task_id],
            id=task.task_id,
            replace_existing=True,
        )
        logger.info(
            t(
                "log.scheduler.sched_reloaded_one_time_task",
                p0=task.task_id,
                p1=task.trigger_time,
            )
        )
        return True
    return False


async def cleanup_completed_tasks() -> int:
    """
    清理所有已完成任务的 APScheduler job

    在系统关闭前调用，移除所有非 pending 状态任务的 APScheduler job，
    避免重启后重复触发已完成的任务。

    Returns:
        清理的任务数量
    """
    from gsuid_core.aps import scheduler

    # 查询所有非 pending 状态的任务
    all_tasks = await AIScheduledTask.select_rows()

    cleaned_count = 0
    for task_data in all_tasks:
        task = task_data if isinstance(task_data, AIScheduledTask) else AIScheduledTask(**task_data)

        # 只处理非 pending 状态的任务
        if task.status != "pending":
            if scheduler.get_job(task.task_id):
                scheduler.remove_job(task.task_id)
                cleaned_count += 1
                logger.info(t("log.scheduler.sched_cleaning_task_status", p0=task.task_id, p1=task.status))

    logger.info(t("log.scheduler.sched_cleaned_apscheduler_job_ok", cleaned_count=cleaned_count))
    return cleaned_count
