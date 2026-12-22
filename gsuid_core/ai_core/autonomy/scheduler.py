"""每 5 分钟最多跑一个到期人格，并把结果交给交付。"""

import re
import time
import random
import asyncio

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.persona.config import persona_config_manager
from gsuid_core.ai_core.autonomy.models import (
    FactPack,
    DriveKind,
    DeliveryPin,
    DeliveryPlan,
    DeliveryDecision,
    AutonomyStepTrace,
    ObservationDigest,
    dump_fact,
    dump_steps,
    dump_str_list,
)
from gsuid_core.ai_core.autonomy.runner import (
    FAIL_BACKOFF_SECONDS,
    FIRST_DELAY_MAX_SECONDS,
    FIRST_DELAY_MIN_SECONDS,
    gate_reason,
    autonomy_is_due,
    should_skip_model,
    run_autonomy_agent,
    parse_step_args_json,
    extract_step_group_ids,
)
from gsuid_core.ai_core.autonomy.select import render_digest, pins_from_digest
from gsuid_core.ai_core.database.models import AIAutonomyActivity
from gsuid_core.ai_core.persona.persona import Persona
from gsuid_core.ai_core.proactive.policy import check_target_rate_and_gap
from gsuid_core.ai_core.autonomy.delivery import (
    STAGE_TTL_SECONDS,
    stage_text,
    fact_summary,
    parse_footer,
    extract_facts,
    route_delivery,
    output_is_failed,
    take_is_grounded,
    output_is_skipped,
)
from gsuid_core.ai_core.autonomy.observer import build_observation
from gsuid_core.ai_core.configs.ai_config import ai_config
from gsuid_core.ai_core.prompt_group.store import render_prompt
from gsuid_core.ai_core.persona_reset.guard import is_persona_frozen
from gsuid_core.ai_core.persona.config_rules import (
    AUTONOMY_MODE,
    is_persona_enabled,
    normalize_ai_modes,
    read_autonomy_runtime,
    is_within_active_hours,
)
from gsuid_core.ai_core.proactive.dispatcher import get_dispatcher, make_target_key

_JOB_ID = "ai_autonomy_tick"
# 主动发言额度不进人格页，和巡检共用同一条频率账。
PROACTIVE_MAX_PER_HOUR = 2
PROACTIVE_MAX_PER_DAY = 8


class AutonomyScheduler:
    """全局一个任务。人格之间不并行。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._first_due: dict[str, float] = {}
        self._backoff: dict[str, float] = {}
        self._jitter: dict[str, float] = {}

    async def start(self) -> None:
        from gsuid_core.aps import scheduler

        scheduler.add_job(
            func=self.tick,
            trigger="interval",
            minutes=5,
            id=_JOB_ID,
            replace_existing=True,
            name="自主行动",
        )
        logger.info(t("log.ai.autonomy_scheduler_start"))

    async def stop(self) -> None:
        from gsuid_core.aps import scheduler

        job = scheduler.get_job(_JOB_ID)
        if job is not None:
            scheduler.remove_job(_JOB_ID)
        logger.info(t("log.ai.autonomy_scheduler_stop"))

    async def tick(self) -> None:
        if self._lock.locked():
            return
        async with self._lock:
            name = await self.pick_persona()
            if name is None:
                return
            try:
                await self.run_persona(name, force=False)
            except Exception as exc:
                self._backoff[name] = time.time() + FAIL_BACKOFF_SECONDS
                logger.exception(t("log.ai.autonomy_run_fail", persona_name=name, e=exc))

    async def trigger_once(self, persona_name: str) -> str:
        async with self._lock:
            return await self.run_persona(persona_name, force=True)

    async def pick_persona(self) -> str | None:
        """单次只挑最早到期的一个。聊天或子任务回灌占着时整轮让路。"""
        from gsuid_core.ai_core.handle_ai import interactive_llm_in_use
        from gsuid_core.ai_core.planning.kanban_executor import has_pending_interactive_deliveries

        if interactive_llm_in_use() or has_pending_interactive_deliveries():
            return None
        ranked: list[tuple[float, str]] = []
        for name in persona_config_manager.get_all_configs():
            due_at = await self.due_at(name)
            if due_at is None:
                continue
            if await self._blocked(name, force=False) != "":
                continue
            ranked.append((due_at, name))
        if not ranked:
            return None
        ranked.sort()
        return ranked[0][1]

    async def due_at(self, persona_name: str) -> float | None:
        runtime = read_autonomy_runtime(persona_config_manager.get_config(persona_name))
        jitter = self._jitter[persona_name] if persona_name in self._jitter else self._reshuffle(persona_name)
        cooldown = runtime.interval_minutes * 60 * jitter
        last = await AIAutonomyActivity.latest_created_at(persona_name)
        now = time.time()
        if last is None and persona_name not in self._first_due:
            self._first_due[persona_name] = now + random.uniform(
                FIRST_DELAY_MIN_SECONDS,
                FIRST_DELAY_MAX_SECONDS,
            )
        first = self._first_due[persona_name] if persona_name in self._first_due else None
        backoff = self._backoff[persona_name] if persona_name in self._backoff else None
        if not autonomy_is_due(
            last,
            now=now,
            cooldown_seconds=cooldown,
            first_due_at=first,
            backoff_until=backoff,
        ):
            return None
        if last is not None:
            return last + cooldown
        return first

    async def run_persona(self, persona_name: str, *, force: bool) -> str:
        if is_persona_frozen(persona_name):
            return "resetting"
        reason = await self._blocked(persona_name, force=force)
        if reason:
            logger.info(t("log.ai.autonomy_tick_skip", persona_name=persona_name, reason=reason))
            return reason
        digest = await build_observation(persona_name)
        now = time.time()
        if should_skip_model(digest):
            await _store(
                digest,
                drive="rest",
                mode="silent_only",
                summary="观察范围内没有可行动的对象",
                facts=_empty_facts(),
                steps=[],
                trails=[],
                plugins=[],
                pin=None,
                duration_ms=0,
                session_id="",
                created_at=now,
            )
            self._advance(persona_name)
            return "rest"
        logger.info(t("log.ai.autonomy_run_start", persona_name=persona_name))
        card = await Persona(persona_name).load_content()
        role = render_prompt(persona_name, "role_playing_start").strip()
        guide = render_prompt(persona_name, "autonomy_system_guide")
        persona_block = f"{role}\n{card}" if role else card
        # 规划轮需输出 6 行尾块，不附 framework_core 避免其 <SILENCE> 指令冲突。
        autonomy_system = f"{persona_block}\n\n{guide}"
        report = await run_autonomy_agent(
            digest,
            system_prompt=autonomy_system,
            user_prompt=render_digest(digest, now=now),
        )
        parsed = parse_footer(report.text)
        facts = extract_facts(report.steps)
        from gsuid_core.ai_core.persona.presence import record_offscreen
        from gsuid_core.ai_core.autonomy.micro_arc import (
            prune_arcs,
            advance_arc,
            strip_markup,
            load_micro_arcs,
            save_micro_arcs,
            normalize_topic_key,
        )
        from gsuid_core.ai_core.persona.homeostasis import touch_topic, load_homeostasis, save_homeostasis
        from gsuid_core.ai_core.interaction_scaffold import is_persistent_style_rule
        from gsuid_core.ai_core.persona.config_rules import read_drive_traits

        decision = route_delivery(
            _plan(
                digest,
                drive=parsed.drive,
                target=parsed.target,
                summary=parsed.summary,
                substantive=facts.has_substantive_outcome,
                force=force,
                now=now,
                hour_cap=PROACTIVE_MAX_PER_HOUR,
                day_cap=PROACTIVE_MAX_PER_DAY,
            )
        )
        mode = decision.mode
        pin = decision.pin
        tool_sent = report.sent_count > 0 or any(
            step.tool_name == "send_message_by_ai"
            and not step.is_error
            and not output_is_failed(step.output_text)
            and not output_is_skipped(step.output_text)
            and step.output_text.strip().startswith("已成功向")
            for step in report.steps
        )
        if tool_sent:
            mode = "immediate_push"
            sent_pin = _pin_for_tool_send(digest, report.last_sent_user_id, report.last_sent_group_id)
            if sent_pin is not None:
                pin = sent_pin
                decision = DeliveryDecision(decision.drive, "immediate_push", pin, decision.summary)
        else:
            if mode == "immediate_push":
                mode = "staged_merge"
        if not tool_sent and mode == "staged_merge" and pin is not None:
            text = stage_text(decision.summary, facts)
            if text:
                get_dispatcher().stage_merge_context(
                    make_target_key(pin.group_id, pin.user_id or None),
                    text,
                    ttl_seconds=STAGE_TTL_SECONDS,
                    source="autonomy",
                    persona_name=persona_name,
                )
            else:
                mode = "silent_only"
                pin = None
        traits = read_drive_traits(persona_config_manager.get_config(persona_name))
        topic_key = normalize_topic_key(parsed.topic)
        if topic_key:
            _hs = await load_homeostasis(persona_name)
            touch_topic(_hs, topic_key, now)
            await save_homeostasis(persona_name, _hs)
        arcs = await load_micro_arcs(persona_name)
        take = parsed.take if not is_persistent_style_rule(parsed.take) else ""
        arcs, arc = advance_arc(
            arcs,
            topic_key=parsed.topic,
            intent=parsed.summary,
            origin=parsed.drive,
            outcome=parsed.outcome,
            fact=parsed.fact,
            take=take,
            target_group_id=pin.group_id if pin and pin.group_id else "",
            target_user_id=pin.user_id if pin and pin.user_id else "",
            max_hops=traits.arc_persistence,
            now=now,
            arc_id=report.session_id[-12:],
        )
        arcs = prune_arcs(arcs, now)
        await save_micro_arcs(persona_name, arcs)
        _arc_ready = arc is not None and arc["stage"] == "ready_to_share" and take_is_grounded(parsed, report.steps)
        if _arc_ready:
            if parsed.drive == "care_user":
                from gsuid_core.ai_core.control.lines import OFFSCREEN_CARE_GENERIC

                care_scope = f"private:{pin.user_id}" if (pin is not None and pin.user_id) else "self"
                care_uid = pin.user_id if pin is not None else ""
                await record_offscreen(persona_name, OFFSCREEN_CARE_GENERIC, now, scope=care_scope, user_id=care_uid)
            elif take or parsed.fact:
                off_scope = "self"
                off_uid = ""
                if pin is not None and pin.group_id:
                    off_scope = str(pin.group_id)
                    off_uid = pin.user_id or ""
                elif pin is not None and pin.user_id:
                    off_scope = f"private:{pin.user_id}"
                    off_uid = pin.user_id
                await record_offscreen(
                    persona_name,
                    (take or parsed.fact)[:45],
                    now,
                    scope=off_scope,
                    user_id=off_uid,
                )
            if mode == "staged_merge" and pin is not None and (parsed.fact or take):
                get_dispatcher().stage_merge_context(
                    make_target_key(pin.group_id, pin.user_id or None),
                    strip_markup(f"{parsed.fact}；{take}"),
                    ttl_seconds=STAGE_TTL_SECONDS,
                    source="autonomy",
                    persona_name=persona_name,
                )
        plugins = [step.tool_name for step in report.steps if step.tool_name]
        activity_id = await _store(
            digest,
            drive=decision.drive,
            mode=mode,
            summary=decision.summary,
            facts=facts,
            steps=report.steps,
            trails=parsed.trails,
            plugins=plugins,
            pin=pin,
            duration_ms=report.duration_ms,
            session_id=report.session_id,
            created_at=time.time(),
        )
        if facts.has_substantive_outcome and decision.drive != "rest":
            memo = f"{take}（{parsed.fact[:120]}）" if (_arc_ready and take) else decision.summary
            await _remember(persona_name, digest, pin, memo, facts, activity_id)
        await _record_autonomy_journal(
            persona_name=persona_name,
            raw_text=report.text,
            steps=report.steps,
            spoken_text=parsed.spoken_text,
            topic=parsed.topic,
            fact=parsed.fact,
            take=take,
            decision=decision,
            facts=facts,
            pin=pin,
            mode=mode,
            tool_sent=tool_sent,
            last_sent_group_id=report.last_sent_group_id,
            last_sent_user_id=report.last_sent_user_id,
        )
        self._advance(persona_name)
        logger.info(
            t(
                "log.ai.autonomy_run_done",
                persona_name=persona_name,
                drive=decision.drive,
                delivery=mode,
            )
        )
        return mode

    async def _blocked(self, persona_name: str, *, force: bool) -> str:
        from gsuid_core.ai_core.handle_ai import interactive_llm_in_use
        from gsuid_core.ai_core.planning.kanban_executor import has_pending_interactive_deliveries

        config = persona_config_manager.get_config(persona_name)
        runtime = read_autonomy_runtime(config)
        modes = config.get_config("ai_mode").data
        mode_list = (
            normalize_ai_modes([item for item in modes if isinstance(item, str)]) if isinstance(modes, list) else []
        )
        within = is_within_active_hours(list(runtime.active_hours), runtime.timezone)
        due = force or await self.due_at(persona_name) is not None
        enabled = ai_config.get_config("enable").data
        return gate_reason(
            ai_enabled=bool(enabled) if isinstance(enabled, bool) else False,
            mode_on=AUTONOMY_MODE in mode_list,
            scope_enabled=is_persona_enabled(config),
            within_hours=within,
            chat_busy=interactive_llm_in_use() or has_pending_interactive_deliveries(),
            due=due,
            budget_ok=await _budget_ok(persona_name),
            force=force,
        )

    def _reshuffle(self, persona_name: str) -> float:
        value = random.uniform(0.8, 1.2)
        self._jitter[persona_name] = value
        return value

    def _advance(self, persona_name: str) -> None:
        self._reshuffle(persona_name)
        if persona_name in self._first_due:
            del self._first_due[persona_name]
        if persona_name in self._backoff:
            del self._backoff[persona_name]


autonomy_scheduler = AutonomyScheduler()


def _plan(
    digest: ObservationDigest,
    *,
    drive: DriveKind,
    target: str,
    summary: str,
    substantive: bool,
    force: bool,
    now: float,
    hour_cap: int,
    day_cap: int,
) -> DeliveryPlan:
    care, groups = pins_from_digest(digest)
    dispatcher = get_dispatcher()
    quota: set[str] = set()
    gap: set[str] = set()
    for key in _keys(care, groups):
        gap_blocked, rate_blocked = check_target_rate_and_gap(
            dispatcher,
            key,
            persona_name=digest.persona_name,
            max_per_hour=hour_cap,
            max_per_day=day_cap,
        )
        if not rate_blocked:
            quota.add(key)
        if gap_blocked:
            gap.add(key)
    runtime = read_autonomy_runtime(persona_config_manager.get_config(digest.persona_name))
    within = is_within_active_hours(list(runtime.active_hours), runtime.timezone)
    return DeliveryPlan(
        drive=drive,
        target=target,
        summary=summary,
        substantive=substantive,
        within_hours=within or force,
        hours_waived=force,
        now=now,
        care=care,
        groups=groups,
        served_user_ids=frozenset(),
        quota_ok_keys=frozenset(quota),
        gap_blocked_keys=frozenset(gap),
    )


def _keys(care: list[DeliveryPin], groups: list[DeliveryPin]) -> list[str]:
    found: list[str] = []
    for pin in care + groups:
        key = make_target_key(pin.group_id, pin.user_id or None)
        if key and key not in found:
            found.append(key)
    return found


async def _budget_ok(persona_name: str) -> bool:
    from gsuid_core.ai_core.budget.manager import budget_manager

    decision = await budget_manager.check_scope("", f"autonomy:{persona_name}", "core", f"autonomy:{persona_name}")
    return decision.allowed


def _pin_for_tool_send(digest: ObservationDigest, user_id: str, group_id: str) -> DeliveryPin | None:
    """审计钉记实际发出的会话。私聊不沿用关心对象最近待过的群。"""
    care, groups = pins_from_digest(digest)
    user_pin = next((item for item in care if item.user_id == user_id), None) if user_id else None
    group_pin = next((item for item in groups if item.group_id == group_id), None) if group_id else None
    if group_id:
        if group_pin is None:
            return None
        if user_pin is None:
            return group_pin
        return DeliveryPin(
            user_id=user_pin.user_id,
            group_id=group_id,
            is_master=user_pin.is_master,
            zone_value=user_pin.zone_value,
            bot_id=group_pin.bot_id or user_pin.bot_id,
            bot_self_id=group_pin.bot_self_id or user_pin.bot_self_id,
            ws_bot_id=group_pin.ws_bot_id or user_pin.ws_bot_id,
            session_key=f"group:{group_id}",
            last_human_ts=group_pin.last_human_ts,
            last_assistant_ts=group_pin.last_assistant_ts,
            preferences=user_pin.preferences,
        )
    if user_pin is None:
        return None
    return DeliveryPin(
        user_id=user_pin.user_id,
        group_id=None,
        is_master=user_pin.is_master,
        zone_value=user_pin.zone_value,
        bot_id=user_pin.bot_id,
        bot_self_id=user_pin.bot_self_id,
        ws_bot_id=user_pin.ws_bot_id,
        session_key=f"private:{user_pin.user_id}",
        last_human_ts=user_pin.last_human_ts,
        last_assistant_ts=user_pin.last_assistant_ts,
        preferences=user_pin.preferences,
    )


_shutdown_registered = False


async def stop_autonomy() -> None:
    await autonomy_scheduler.stop()


async def init_autonomy() -> None:
    """启动自主行动调度器、登记关闭钩子并同步已有磁盘笔记。"""
    global _shutdown_registered
    from gsuid_core.server import on_core_shutdown
    from gsuid_core.ai_core.autonomy.tools import sync_persona_artifacts

    if not _shutdown_registered:
        on_core_shutdown(stop_autonomy)
        _shutdown_registered = True
    await autonomy_scheduler.start()
    for persona_name in persona_config_manager.get_all_configs():
        await sync_persona_artifacts(persona_name)


async def _remember(
    persona_name: str,
    digest: ObservationDigest,
    pin: DeliveryPin | None,
    decision_summary: str,
    facts: FactPack,
    activity_id: int,
) -> None:
    from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key, self_scope_key
    from gsuid_core.ai_core.cognition.types import CogKind
    from gsuid_core.ai_core.cognition.remember import MemoryWrite, remember

    bot_self = pin.bot_self_id if pin is not None and pin.bot_self_id else digest.bot_self_id
    if not bot_self:
        bot_self = "core"
    obs = fact_summary(facts)
    if decision_summary.strip():
        summary = f"{decision_summary.strip()}；{obs}"[:500] if obs else decision_summary.strip()[:500]
    else:
        summary = obs[:500]
    if not summary:
        return
    if pin is not None and pin.group_id:
        note_scope = make_scope_key(ScopeType.GROUP, str(pin.group_id))
        note_owner = pin.user_id or ""
    elif pin is not None and pin.user_id:
        note_scope = make_scope_key(ScopeType.USER_GLOBAL, str(pin.user_id))
        note_owner = str(pin.user_id)
    else:
        note_scope = self_scope_key(bot_self, persona_name)
        note_owner = ""
    ref = f"autonomy:{activity_id}" if activity_id else f"autonomy:{persona_name}:{int(time.time())}"
    await remember(
        MemoryWrite(
            kind=CogKind.SELF_NOTE,
            ref=ref,
            scope_key=note_scope,
            owner_user_id=note_owner,
            title=f"{persona_name} 自主行动",
            summary=summary,
            source="autonomy",
        )
    )


async def _store(
    digest: ObservationDigest,
    *,
    drive: str,
    mode: str,
    summary: str,
    facts: FactPack,
    steps: list[AutonomyStepTrace],
    trails: list[str],
    plugins: list[str],
    pin: DeliveryPin | None,
    duration_ms: int,
    session_id: str,
    created_at: float,
) -> int:
    typed_steps = steps
    return await AIAutonomyActivity.insert_activity(
        persona_name=digest.persona_name,
        bot_id=pin.bot_id if pin is not None and pin.bot_id else digest.bot_id,
        bot_self_id=pin.bot_self_id if pin is not None and pin.bot_self_id else digest.bot_self_id,
        drive_kind=drive,
        target_user_id=pin.user_id if pin is not None else "",
        target_session_key=pin.session_key if pin is not None else "",
        plugins_used_json=dump_str_list(plugins),
        steps_json=dump_steps(typed_steps),
        fact_pack_json=dump_fact(facts),
        summary=summary,
        open_trails_json=dump_str_list(trails),
        delivery_mode=mode,
        step_count=len(typed_steps),
        duration_ms=duration_ms,
        session_id=session_id,
        created_at=created_at,
    )


def _empty_facts() -> FactPack:
    return FactPack([], [], [], False)


def _extract_note_handles_from_steps(persona_name: str, steps: list[AutonomyStepTrace]) -> list[str]:
    """提取本轮自主行动成功调用 artifact_put 产出的全部 note: 句柄（去重保序，最新在前）。"""
    from gsuid_core.ai_core.autonomy.tools import safe_filename

    out_handle_re = re.compile(r"(?:句柄\s*[:：]\s*)(note:[^\s）)]+)")
    found: list[str] = []
    for step in reversed(steps):
        if step.tool_name != "artifact_put" or step.is_error or output_is_failed(step.output_text):
            continue
        m_out = out_handle_re.search(step.output_text or "")
        if m_out is not None:
            hid = m_out.group(1).strip()
            if hid and hid not in found:
                found.append(hid)
            continue
        parsed_args = parse_step_args_json(step.args_summary)
        if parsed_args is not None:
            title_val = ""
            if "title" in parsed_args and isinstance(parsed_args["title"], str) and parsed_args["title"].strip():
                title_val = parsed_args["title"].strip()
            elif (
                "summary" in parsed_args and isinstance(parsed_args["summary"], str) and parsed_args["summary"].strip()
            ):
                title_val = parsed_args["summary"].strip()
            if title_val:
                stem = safe_filename(title_val).removesuffix(".txt")
                if stem:
                    hid = f"note:{persona_name}:{stem}"
                    if hid not in found:
                        found.append(hid)
    return found


def _step_group_ids_from_autonomy_run(steps: list[AutonomyStepTrace]) -> set[str]:
    """收集本轮自主行动步骤结构化参数中涉及的全部群号。"""
    step_gids: set[str] = set()
    for step in steps:
        gids = step.target_group_ids or extract_step_group_ids(step.tool_name, step.args_summary)
        step_gids.update(gids)
    return step_gids


def _infer_group_id_from_autonomy_run(steps: list[AutonomyStepTrace]) -> str:
    """从本轮步骤结构化参数推断唯一归属群号，避免单群探索落入全局 self.md。"""
    step_gids = _step_group_ids_from_autonomy_run(steps)
    if len(step_gids) == 1:
        return next(iter(step_gids))
    return ""


async def _record_autonomy_journal(
    *,
    persona_name: str,
    raw_text: str,
    steps: list[AutonomyStepTrace],
    spoken_text: str,
    topic: str,
    fact: str,
    take: str,
    decision: DeliveryDecision,
    facts: FactPack,
    pin: DeliveryPin | None,
    mode: str,
    tool_sent: bool,
    last_sent_group_id: str,
    last_sent_user_id: str = "",
) -> None:
    """在 parse_footer 之后写入干净的自主探索手账，杜绝 DRIVE: 协议行、429 报错与私聊/跨群泄漏。"""
    from datetime import datetime as _dt

    from gsuid_core.ai_core.agent_errors import is_agent_error_text
    from gsuid_core.ai_core.journal.manager import record_journal_entry
    from gsuid_core.ai_core.journal.storage import JournalEntry
    from gsuid_core.ai_core.journal.sanitizer import is_rejected_journal_body, sanitize_journal_summary

    if not raw_text or not raw_text.strip() or is_agent_error_text(raw_text):
        return
    if decision.drive == "rest" and not facts.has_substantive_outcome and not tool_sent:
        return

    gid = ""
    if tool_sent and last_sent_group_id:
        gid = last_sent_group_id
    elif pin is not None and pin.group_id:
        # 无论最终是推送还是静默留存，只要已钉到单群就严格归属该群分片，严禁落入全局 self.md。
        gid = pin.group_id

    target_uid = last_sent_user_id or (pin.user_id if pin is not None and pin.user_id else "")

    # 私聊主动关怀强制落盘到 users/{uid}.md；无明确 uid 时拒绝写手账，严禁落入 self.md
    is_private_care = (
        (tool_sent and not last_sent_group_id and bool(last_sent_user_id))
        or (pin is not None and bool(pin.user_id) and not pin.group_id)
        or (decision.drive == "care_user" and not gid)
    )
    clean_uid = target_uid.strip()
    if is_private_care:
        if not clean_uid:
            return
        gid = ""

    candidates: list[str] = []
    if spoken_text and not is_rejected_journal_body(spoken_text):
        candidates.append(spoken_text)
    if fact:
        prefix = f"关注「{topic}」：{fact}" if topic and topic not in fact else fact
        combined = f"{prefix}；{take}" if take and take not in prefix else prefix
        candidates.append(combined)
    elif take:
        candidates.append(take)
    if decision.summary:
        candidates.append(decision.summary)

    if not gid and not is_private_care:
        step_gids = _step_group_ids_from_autonomy_run(steps)
        if len(step_gids) == 1:
            gid = next(iter(step_gids))
        elif len(step_gids) > 1:
            # 本轮混合触达多个群且未钉到单群，拒绝落盘至全局 self.md 防跨群泄露。
            return

    note_hids = _extract_note_handles_from_steps(persona_name, steps)
    note_hid = note_hids[0] if note_hids else ""

    # 无论群聊还是私聊关怀，先把本轮所有笔记回写至准确 scope，绝不滞留在 self:*
    if note_hids and (gid or clean_uid):
        from gsuid_core.pool import to_thread
        from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key
        from gsuid_core.ai_core.autonomy.tools import stamp_note_scope_header
        from gsuid_core.ai_core.cognition.nodes import AICogNode
        from gsuid_core.ai_core.cognition.types import CogKind

        re_scope = make_scope_key(ScopeType.GROUP, gid) if gid else make_scope_key(ScopeType.USER_GLOBAL, clean_uid)
        for nhid in note_hids:
            parts = nhid.split(":", 2)
            if len(parts) == 3 and parts[0] == "note":
                note_ref = f"autonomy_note:{parts[1]}:{parts[2]}"
                await to_thread(stamp_note_scope_header)(parts[1], parts[2], re_scope, clean_uid)
                await AICogNode.upsert(
                    kind=CogKind.SELF_NOTE,
                    ref=note_ref,
                    scope_key=re_scope,
                    owner_user_id=clean_uid,
                )

    clean_summary = ""
    for cand in candidates:
        if is_rejected_journal_body(cand):
            continue
        cleaned = sanitize_journal_summary(cand, max_chars=110)
        if cleaned:
            clean_summary = cleaned
            break
    if not clean_summary:
        return

    entry_requested_by = clean_uid if (is_private_care or (gid and clean_uid)) else ""
    now_dt = _dt.now()
    entry = JournalEntry(
        timestamp=now_dt.timestamp(),
        date_str=now_dt.strftime("%Y-%m-%d"),
        time_str=now_dt.strftime("%H:%M"),
        tag="自主探索",
        summary=clean_summary,
        handle_id=note_hid,
        group_id=gid,
        requested_by=entry_requested_by,
    )
    await record_journal_entry(entry, target_personas=[persona_name])
