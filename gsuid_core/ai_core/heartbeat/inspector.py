"""
定时巡检核心逻辑 (Heartbeat)

使用 aps.py 定时器，根据每个 persona 的 inspect_interval 配置读取历史记录。
先加载 AI Session，利用隐形 Sub-Agent 决策是否发言，若决定发言则生成并发送。

优化:
- 使用信号量限制并发 LLM 调用数量
- 前置轻量级规则过滤，避免不必要的 LLM 调用
"""

from __future__ import annotations

import time
import asyncio
from typing import TYPE_CHECKING, List, Tuple, Optional
from datetime import datetime, timedelta

from gsuid_core.i18n import t

# 延迟导入避免循环依赖
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.message_history import get_history_manager
from gsuid_core.ai_core.statistics import statistics_manager
from gsuid_core.ai_core.persona.config import persona_config_manager
from gsuid_core.ai_core.proactive.policy import (
    ProactiveGateInput,
    is_session_busy,
    evaluate_proactive_gate,
    is_session_scope_banned,
    check_target_rate_and_gap,
    is_dm_reciprocity_blocked,
)
from gsuid_core.ai_core.heartbeat.decision import run_heartbeat
from gsuid_core.ai_core.persona_reset.guard import is_persona_frozen
from gsuid_core.ai_core.persona.config_rules import (
    read_autonomy_runtime,
    is_within_active_hours,
    persona_covers_session,
)
from gsuid_core.utils.plugins_config.gs_config import StringConfig

if TYPE_CHECKING:
    from gsuid_core.message_history.manager import MessageRecord

# 并发控制：最多同时进行 5 个 LLM 调用
MAX_CONCURRENT_LLM_CALLS = 5
# 冷场阈值：超过 1 小时不活跃的群不再巡检
INACTIVE_THRESHOLD_HOURS = 1
# 被动→主动冷却：最近一条 AI 消息（无论主动/被动）距今 < 此值（分钟）则不主动插话
RECENT_AI_COOLDOWN_MINUTES = 45
# 前置预筛窗口（秒）与极短单句字符阈值
HEARTBEAT_ACTIVITY_WINDOW_SECONDS = 30 * 60
HEARTBEAT_SHORT_SINGLE_MESSAGE_CHARS = 12


def has_meaningful_human_activity(
    history: List[MessageRecord],
    *,
    group_id: str,
) -> bool:
    """判断上次 AI 发言后（且在近 30 分钟窗口内）是否存在值得评估的有效人类消息。"""
    from gsuid_core.ai_core.autonomy.select import is_noise_group_line
    from gsuid_core.ai_core.memory.observer import is_external_bot_speaker
    from gsuid_core.ai_core.interaction_scaffold import extract_message_body

    if not history:
        return False

    last_ai_idx = -1
    for idx in range(len(history) - 1, -1, -1):
        if history[idx].role == "assistant":
            last_ai_idx = idx
            break

    cutoff = history[-1].timestamp - HEARTBEAT_ACTIVITY_WINDOW_SECONDS
    tail = history[last_ai_idx + 1 :] if last_ai_idx >= 0 else history
    meaningful_bodies: list[str] = []
    for rec in tail:
        if rec.role != "user":
            continue
        if rec.timestamp < cutoff:
            continue
        if rec.metadata and "command_hit" in rec.metadata and bool(rec.metadata["command_hit"]):
            continue
        uid = rec.user_id.strip() if isinstance(rec.user_id, str) else ""
        if uid and is_external_bot_speaker(uid, group_id or None):
            continue
        body = extract_message_body(rec.content).strip()
        if not body or is_noise_group_line(body):
            continue
        meaningful_bodies.append(body)

    if not meaningful_bodies:
        return False
    if len(meaningful_bodies) == 1:
        sole = meaningful_bodies[0]
        if len(sole) < HEARTBEAT_SHORT_SINGLE_MESSAGE_CHARS and "?" not in sole and "？" not in sole:
            return False
    return True


class HeartbeatInspector:
    """AI 定时主动发言巡检器"""

    def __init__(self):
        self._running = False
        self._history_manager = get_history_manager()
        self._scheduled_jobs: dict[str, str] = {}  # persona_name -> job_id
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_LLM_CALLS)
        self._last_decision_human_sig: dict[str, str] = {}

    @property
    def is_running(self) -> bool:
        return self._running

    def start_for_persona(self, persona_name: str) -> bool:
        """为指定 persona 启动巡检任务"""
        if persona_name in self._scheduled_jobs:
            return True

        try:
            # 延迟导入避免循环依赖
            from gsuid_core.aps import scheduler

            # 获取该 persona 的巡检间隔配置
            config = persona_config_manager.get_config(persona_name)
            ai_mode = config.get_config("ai_mode").data
            inspect_interval = config.get_config("inspect_interval").data

            # 检查是否启用了定时巡检模式
            if "定时巡检" not in ai_mode:
                logger.debug(t("log.ai.heartbeat_persona_name_enabled", persona_name=persona_name))
                return False

            job_id = f"ai_heartbeat_inspector_{persona_name}"
            scheduler.add_job(
                func=self._inspect_all_sessions_for_persona,
                trigger="interval",
                minutes=inspect_interval,
                id=job_id,
                name=f"AI 定时巡检任务 - {persona_name}",
                replace_existing=True,
                kwargs={"persona_name": persona_name},
            )
            self._scheduled_jobs[persona_name] = job_id
            logger.info(
                t(
                    "log.ai.heartbeat_persona_name_periodic_start",
                    persona_name=persona_name,
                    inspect_interval=inspect_interval,
                )
            )
            return True
        except Exception as e:
            logger.exception(t("log.ai.heartbeat_start_inspector_persona_fail", persona_name=persona_name, e=e))
            return False

    def stop_for_persona(self, persona_name: str) -> bool:
        """为指定 persona 停止巡检任务"""
        if persona_name not in self._scheduled_jobs:
            return True

        try:
            # 延迟导入避免循环依赖
            from gsuid_core.aps import scheduler

            job_id = self._scheduled_jobs[persona_name]
            scheduler.remove_job(job_id)
            del self._scheduled_jobs[persona_name]
            logger.info(t("log.ai.heartbeat_persona_name_periodic", persona_name=persona_name))
            return True
        except Exception as e:
            logger.exception(t("log.ai.heartbeat_stop_inspector_persona_fail", persona_name=persona_name, e=e))
            return False

    def start_all(self) -> bool:
        """启动所有启用了定时巡检的 persona 的巡检任务"""
        if self._running:
            return True

        # 检查AI总开关
        from gsuid_core.ai_core.configs.ai_config import ai_config

        if not ai_config.get_config("enable").data:
            logger.info(t("log.ai.heartbeat_master_switch_skipping"))
            return False

        # 获取所有启用了定时巡检的 persona
        all_configs = persona_config_manager.get_all_configs()
        for persona_name in all_configs:
            self.start_for_persona(persona_name)

        self._running = True
        return True

    def stop(self) -> bool:
        """停止所有巡检任务"""
        if not self._running:
            return True

        for persona_name in list(self._scheduled_jobs.keys()):
            self.stop_for_persona(persona_name)

        self._running = False
        logger.info(t("log.ai.heartbeat_periodic_inspections_stopped"))
        return True

    async def _inspect_all_sessions_for_persona(self, persona_name: str) -> None:
        """巡检所有与指定 persona 相关的会话"""
        from gsuid_core.ai_core.configs.ai_config import ai_config

        if not ai_config.get_config("enable").data or is_persona_frozen(persona_name):
            return
        config = persona_config_manager.get_config(persona_name)
        runtime = read_autonomy_runtime(config)
        if not is_within_active_hours(list(runtime.active_hours), runtime.timezone):
            logger.info(t("log.ai.active_hours_skip", persona_name=persona_name, kind="定时巡检"))
            return

        logger.info(t("log.ai.heartbeat_persona_name_periodic_start_2", persona_name=persona_name))

        # 获取所有活跃的会话
        sessions = self._history_manager.list_sessions()

        if not sessions:
            logger.debug(t("log.ai.heartbeat_persona_name_active_skip", persona_name=persona_name))
            return

        logger.info(t("log.ai.heartbeat_persona_name_found", persona_name=persona_name, p0=len(sessions)))

        # 使用信号量控制并发 LLM 调用数量
        tasks = []
        for session_key in sessions:
            # 根据双通道启用范围检查是否应该巡检该会话
            if not self._should_inspect_session(session_key, config):
                continue

            # 前置规则过滤：快速判断是否需要巡检
            should_check, skip_reason = self._pre_check_session(session_key, persona_name)
            if not should_check:
                logger.debug(
                    t(
                        "log.ai.heartbeat_skipping_session_key_skip",
                        session_key=session_key,
                        skip_reason=skip_reason,
                    )
                )
                continue

            # 创建带信号量限制的任务
            task = asyncio.create_task(self._inspect_session_with_semaphore(session_key, persona_name))
            tasks.append(task)

        # 等待所有任务完成，带超时保护
        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=300,  # 5分钟超时
                )
            except asyncio.TimeoutError:
                logger.warning(t("log.ai.heartbeat_persona_name_inspection_fail", persona_name=persona_name))

        logger.info(t("log.ai.heartbeat_persona_name_periodic_ok", persona_name=persona_name))

    async def _inspect_session_with_semaphore(self, event: Event, persona_name: str) -> None:
        """带信号量控制的会话巡检"""
        async with self._semaphore:
            try:
                await self._inspect_session(event, persona_name)
                # 防并发风暴：每次检查完一个群，稍微歇息1秒
                await asyncio.sleep(1)
            except Exception as e:
                logger.exception(
                    t(
                        "log.ai.heartbeat_persona_name_inspected_fail",
                        persona_name=persona_name,
                        event=event,
                        e=e,
                    )
                )

    def _pre_check_session(self, event: Event, persona_name: str = "") -> Tuple[bool, str]:
        """
        前置轻量级规则过滤，快速判断是否需要巡检。
        避免对每个会话都调用 LLM，节省 Token 消耗。

        Returns:
            (是否需要巡检, 跳过原因)
        """
        history = self._get_history(event)
        if not history:
            return False, "无历史记录"

        last_message = history[-1]

        # 检查最后一条消息是否来自 AI（如果是，说明 AI 刚发过言）
        if last_message.role == "assistant":
            return False, "最后消息来自 AI，不继续发言"

        # 检查最后一条消息的时间
        last_time = _timestamp_to_datetime(last_message.timestamp)
        time_diff = datetime.now() - last_time
        if time_diff > timedelta(hours=INACTIVE_THRESHOLD_HOURS):
            return False, f"群已 {INACTIVE_THRESHOLD_HOURS} 小时不活跃"

        from gsuid_core.ai_core.proactive.dispatcher import get_dispatcher

        dispatcher = get_dispatcher()
        target_key = self._target_key(event, history)
        session_persona = persona_config_manager.get_persona_for_session(event.session_id) or persona_name
        gap_blocked, rate_blocked = check_target_rate_and_gap(dispatcher, target_key, persona_name=session_persona)
        decision = evaluate_proactive_gate(
            ProactiveGateInput(
                channel="heartbeat",
                persona_name=session_persona,
                target_key=target_key,
                is_direct=event.user_type == "direct",
                scope_banned=is_session_scope_banned(event.session_id),
                session_busy=self._is_session_busy(event),
                last_ai_age_sec=self._last_ai_age_sec(history),
                ai_cooldown_sec=float(RECENT_AI_COOLDOWN_MINUTES * 60),
                check_c8_gap=True,
                c8_gap_blocked=gap_blocked,
                check_rate=True,
                rate_blocked=rate_blocked,
            )
        )
        if not decision.allowed:
            return False, decision.reason

        return True, ""

    def _target_key(self, event: Event, history: List[MessageRecord]) -> str:
        """统一主动网关的目标标识：群聊用群号，私聊用用户号。

        与 emitter / decision 共用 ``make_target_key`` 口径（登记/限流/计数必须同键）。
        仅当 event 未带 user_id 时，才退回最后一条消息的发送者兜底。
        """
        from gsuid_core.ai_core.proactive.dispatcher import make_target_key

        key = make_target_key(event.group_id, event.user_id)
        if key:
            return key
        if history and history[-1].user_id:
            return str(history[-1].user_id)
        return ""

    def _should_inspect_session(
        self,
        event: Event,
        config: StringConfig,
    ) -> bool:
        """检查是否应该巡检该会话"""
        group_id = event.group_id if event.user_type != "direct" else None
        return persona_covers_session(
            config,
            group_id=group_id,
            user_id=event.user_id,
        )

    async def _inspect_session(self, event: Event, persona_name: str) -> None:
        """处理单个会话的核心逻辑流水线"""
        if is_session_scope_banned(event.session_id):
            logger.debug(t("log.ai.heartbeat_session_muted_skipping", p0=event.session_id))
            return

        # 1. 获取历史记录（使用 history 模块的全部消息，不再限制时间窗口）
        history = self._get_history(event)
        if not history:
            return

        last_message = history[-1]
        user_id = last_message.user_id
        group_id: Optional[str] = event.group_id

        if self._has_recent_ai_response(history):
            statistics_manager.record_heartbeat_decision(
                group_id=group_id or "",
                should_speak=False,
            )
            return

        if not user_id:
            return

        # 直接读取 persona 配置，避免无条件创建主 GsCoreAIAgent 产生空壳会话日志。
        session_id: str = event.session_id
        session_persona_name: Optional[str] = persona_config_manager.get_persona_for_session(session_id)
        if not session_persona_name:
            logger.debug(t("log.ai.heartbeat_session_event_persona", event=event))
            return

        if event.user_type == "direct" and await is_dm_reciprocity_blocked(str(user_id), session_persona_name):
            logger.debug(
                t(
                    "log.ai.heartbeat_skipping_session_key_skip",
                    session_key=event,
                    skip_reason="私聊互惠退避（对方连续两次未回复主动私聊）",
                )
            )
            statistics_manager.record_heartbeat_decision(group_id="", should_speak=False)
            return

        from gsuid_core.ai_core.persona.presence import refresh_persona_state
        from gsuid_core.ai_core.persona.homeostasis import heartbeat_should_skip

        _homeo_state, _ribbon = await refresh_persona_state(session_persona_name, time.time())
        if heartbeat_should_skip(_homeo_state):
            statistics_manager.record_heartbeat_decision(event.group_id or "", should_speak=False)
            logger.debug(t("log.ai.heartbeat_homeostasis_skip", persona_name=session_persona_name))
            return

        # 决策阶段：从网关取近期定时任务摘要合并进决策语境。
        from gsuid_core.ai_core.proactive.dispatcher import get_dispatcher

        dispatcher = get_dispatcher()
        target_key = self._target_key(event, history)
        merge_ctx = dispatcher.peek_merge_context(target_key)
        staged_arc = dispatcher.peek_staged(target_key, source="autonomy", persona_name=session_persona_name)

        # 确定性前置：若无新人类发言且无待合并事件，跳过 LLM 决策
        last_human = next((r for r in reversed(history) if r.role == "user"), None)
        if last_human is None:
            statistics_manager.record_heartbeat_decision(
                group_id=group_id or "",
                should_speak=False,
            )
            return

        human_sig = f"{last_human.timestamp}:{last_human.user_id}:{len(history)}"
        prev_sig = self._last_decision_human_sig[target_key] if target_key in self._last_decision_human_sig else None
        if prev_sig == human_sig and not merge_ctx and not staged_arc:
            logger.debug(t("log.ai.heartbeat_session_history_unchanged_skip", target_key=target_key))
            statistics_manager.record_heartbeat_decision(
                group_id=group_id or "",
                should_speak=False,
            )
            return
        self._last_decision_human_sig[target_key] = human_sig

        if not merge_ctx and not staged_arc and not has_meaningful_human_activity(history, group_id=group_id or ""):
            logger.debug(
                t(
                    "log.ai.heartbeat_skipping_session_key_skip",
                    session_key=event,
                    skip_reason="有效人类活动不足（仅噪声或极短单句）",
                )
            )
            statistics_manager.record_heartbeat_decision(
                group_id=group_id or "",
                should_speak=False,
            )
            return

        meta = await run_heartbeat(
            event,
            history,
            session_persona_name,
            extra_context=merge_ctx,
            staged_arc=staged_arc,
        )
        if not meta:
            logger.debug(t("log.ai.heartbeat_session_event_generated_send", event=event))
            return
        mood, message, generator_log_files = meta

        # 发送前二次复核：避免 run_heartbeat 耗时期间会话已进入被动回复或已发出应答
        if self._is_session_busy(event):
            logger.debug(
                t(
                    "log.ai.heartbeat_skipping_session_key_skip",
                    session_key=event,
                    skip_reason="发送前复核：会话已进入活跃处理",
                )
            )
            return
        latest_history = self._get_history(event)
        if not latest_history or latest_history[-1].role == "assistant" or self._has_recent_ai_response(latest_history):
            logger.debug(
                t(
                    "log.ai.heartbeat_skipping_session_key_skip",
                    session_key=event,
                    skip_reason="发送前复核：会话刚有新回复",
                )
            )
            return

        # 6. 发送阶段：走统一 emitter，由它一并完成 bot.send / message_history
        #    / 主 session 历史同步 / proactive_emission entry / C8 网关登记。
        from gsuid_core.ai_core.proactive import emit_proactive_message

        sent = await emit_proactive_message(
            event=event,
            message=message,
            source="heartbeat",
            trigger_reason=mood,
            generator_log_files=generator_log_files,
            persona_name=session_persona_name,
        )
        if sent:
            dispatcher.consume_merge_context(target_key)

            # 弧带出的结算：模型这句真的提到弧内容才算 hit，否则留着下轮再带
            if staged_arc:
                from gsuid_core.ai_core.autonomy.micro_arc import (
                    ready_arcs_for,
                    load_micro_arcs,
                    save_micro_arcs,
                    topic_mentioned,
                    consolidate_for_target,
                )
                from gsuid_core.ai_core.proactive.dispatcher import ngram_jaccard

                _gid = str(event.group_id or "")
                _uid = str(event.user_id or "") if event.user_type == "direct" else ""
                _arcs = await load_micro_arcs(session_persona_name)
                _ready = ready_arcs_for(_arcs, _gid, _uid, time.time())
                _hit = (
                    any(topic_mentioned(a["topic_key"], message) for a in _ready)
                    or ngram_jaccard(staged_arc, message, 2) >= 0.12
                )
                if _hit:
                    dispatcher.consume_staged(target_key, source="autonomy", persona_name=session_persona_name)
                    consolidate_for_target(_arcs, _gid, _uid)
                    await save_micro_arcs(session_persona_name, _arcs)

    def _is_session_busy(self, event: Event) -> bool:
        """会话正在执行 run、或收件箱处于待收敛/运行中时返回 True。"""
        return is_session_busy(event.session_id)

    def _get_history(self, event: Event) -> List[MessageRecord]:
        """获取会话的全部历史记录"""
        histories = self._history_manager._histories
        return list(histories[event]) if event in histories else []

    def _last_ai_age_sec(self, history: List[MessageRecord]) -> float | None:
        now_ts = time.time()
        for record in reversed(history):
            if record.role != "assistant":
                continue
            return max(0.0, now_ts - _timestamp_to_seconds(record.timestamp))
        return None

    def _has_recent_ai_response(self, history: List[MessageRecord]) -> bool:
        """最近一条 AI 消息（主动或被动）若在冷却窗口内，就不再主动发言。"""
        age = self._last_ai_age_sec(history)
        return age is not None and age < float(RECENT_AI_COOLDOWN_MINUTES * 60)


def _timestamp_to_datetime(ts: float | int | datetime) -> datetime:
    return ts if isinstance(ts, datetime) else datetime.fromtimestamp(float(ts))


def _timestamp_to_seconds(ts: float | int | datetime) -> float:
    return ts.timestamp() if isinstance(ts, datetime) else float(ts)


_inspector = HeartbeatInspector()


def get_inspector() -> HeartbeatInspector:
    return _inspector


def start_heartbeat_inspector() -> bool:
    """启动所有启用了定时巡检的 persona"""
    return _inspector.start_all()


def stop_heartbeat_inspector() -> bool:
    """停止所有巡检任务"""
    return _inspector.stop()


def is_heartbeat_running() -> bool:
    """检查是否有任何巡检任务在运行"""
    return _inspector.is_running
