"""
定时/循环任务 AI 工具模块

为主 Agent 提供预约定时/循环任务的能力，支持增删改查启停。
每个 action 类型对应一个独立的 AI 工具函数。

## 任务类型

1. **一次性任务 (once)**: 在指定时间点执行一次，适用于"明天叫我起床"、"周五提醒我交报告"等场景。
2. **循环任务 (interval)**: 按固定间隔重复执行，适用于"每半小时提醒我喝水"、"每天早上发天气预报"等场景。

## 安全限制

- 单用户最多 20 个待执行任务
- 循环任务最大执行次数为 150 次
- 循环任务最小间隔为 5 分钟
- 单轮对话内 `schedule_task(mode="once")` 调用上限：2 次（防"逐时间点枚举"工具误用）

## 状态说明

- pending: 待执行
- paused: 已暂停（仅循环任务支持）
- executed: 已执行完毕
- failed: 执行失败
- cancelled: 已取消
"""

import uuid
from typing import Dict, Tuple, Literal, Optional
from datetime import datetime, timedelta

from pydantic_ai import RunContext

from gsuid_core.aps import scheduler
from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.time_display import display_tz
from gsuid_core.ai_core.scheduled_task.models import AIScheduledTask

# 安全限制
MAX_PENDING_TASKS_PER_USER = 20
MAX_EXECUTION_LIMIT = 150

# list_scheduled_tasks 详列条数上限：活跃群全量任务会撑爆当轮上下文（评审修复 H5）
_LIST_TASKS_MAX_SHOWN = 20
MIN_INTERVAL_SECONDS = 300

# 单轮节流：防止主人格用 schedule_task(mode=once) 逐时间点枚举周期任务。
# Key: (session_id, turn_id) — turn_id 由 gs_agent._execute_run 写入
PER_TURN_ONCE_TASK_LIMIT = 2
_PER_TURN_ONCE_TASK_COUNT: Dict[Tuple[str, str], int] = {}


def _localize_display_time(value: datetime) -> datetime:
    return value.replace(tzinfo=display_tz())


def _get_turn_throttle_key(ctx: RunContext[ToolContext]) -> Optional[Tuple[str, str]]:
    """构造 (session_id, turn_id) 节流键；缺一不可（无 turn_id 时跳过节流）。"""
    tool_ctx: ToolContext = ctx.deps
    ev = tool_ctx.ev
    if ev is None:
        return None
    turn_id = tool_ctx.extra.get("turn_id") if tool_ctx.extra else None
    if not turn_id:
        return None
    return (str(ev.session_id), str(turn_id))


def clear_turn_throttle(session_id: str, turn_id: str) -> None:
    """回合结束时清理本轮的节流计数（由 gs_agent._execute_run finally 调用）。"""
    _PER_TURN_ONCE_TASK_COUNT.pop((str(session_id), str(turn_id)), None)


def _get_session_info(ev) -> tuple[Optional[str], Optional[str]]:
    """获取 session_id 和 persona_name"""
    session_id = ev.session_id
    persona_name = None
    try:
        from gsuid_core.ai_core.persona import persona_config_manager

        persona_name = persona_config_manager.get_persona_for_session(session_id)
    except Exception as e:
        logger.warning(i18n_t("log.ai.sched_get_persona_name", e=e))
    return session_id, persona_name


def _get_execute_scheduled_task():
    """延迟导入 executor"""
    from gsuid_core.ai_core.scheduled_task.executor import execute_scheduled_task

    return execute_scheduled_task


# ============ 添加任务 ============


@ai_tools(
    category="self",
    capability_domain="定时任务",
    covers=["定时提醒、一次性提醒、循环提醒、明天叫我、每隔N分钟/每天/每周/仅工作日提醒"],
    aliases=["定时任务", "设提醒", "闹钟", "循环提醒", "工作日提醒"],
    code_callable=False,
)
async def schedule_task(
    ctx: RunContext[ToolContext],
    mode: Literal["once", "interval"],
    task_prompt: str,
    run_time: str = "",
    start_time: str = "",
    interval_value: int = 0,
    interval_type: str = "minutes",
    max_executions: int = 10,
    weekdays_only: bool = False,
    source_seq: int = 0,
) -> str:
    """新建一次性或循环定时提醒（查/改/停先 find_tools；多步周期/复盘/调研走 register_kanban_task，勿塞本工具）。

    Args:
        ctx: 上下文
        mode: "once"(填 run_time) 或 "interval"(填 start_time、interval_value)
        task_prompt: 提醒内容（群内需 @ 某人时必须写 <@数字ID>，勿写昵称）
        run_time: once 触发时间 YYYY-MM-DD HH:MM:SS
        start_time: interval 首次时间 YYYY-MM-DD HH:MM:SS
        interval_value: interval 间隔值(≥5分钟)
        interval_type: minutes/hours/days
        max_executions: 最大次数(上限150)
        weekdays_only: interval 仅周一至周五执行（自动跳过周末）
        source_seq: 合批轮必填：触发消息序号
    """
    from gsuid_core.ai_core.buildin_tools.call_tool import bind_run_context_caller

    bound_ctx, bind_err = bind_run_context_caller(ctx, source_seq)
    if bound_ctx is None:
        return bind_err
    ctx = bound_ctx
    kind = (mode or "").strip().lower()
    if kind == "once":
        if weekdays_only:
            return (
                '⚠️ weekdays_only 仅支持循环任务（mode="interval"）。'
                '若需每个工作日提醒请改用 mode="interval"；'
                "一次性提醒请直接指定工作日 run_time 且不要开启 weekdays_only。"
            )
        return await _add_once_task_impl(ctx, run_time=run_time or start_time, task_prompt=task_prompt)
    if kind == "interval":
        return await _add_interval_task_impl(
            ctx,
            interval_value=interval_value,
            task_prompt=task_prompt,
            start_time=start_time or run_time,
            interval_type=interval_type,
            max_executions=max_executions,
            weekdays_only=weekdays_only,
        )
    return "⚠️ mode 仅支持 'once'（一次性）或 'interval'（循环）。"


async def _add_once_task_impl(
    ctx: RunContext[ToolContext],
    run_time: str,
    task_prompt: str,
) -> str:
    tool_ctx: ToolContext = ctx.deps
    ev = tool_ctx.ev
    if ev is None:
        return "⚠️ 无法获取事件信息，操作失败"

    session_id, persona_name = _get_session_info(ev)
    execute_scheduled_task = _get_execute_scheduled_task()

    # 验证参数
    if not task_prompt:
        return "⚠️ 添加任务失败：缺少 task_prompt（任务描述）"

    if not run_time:
        return "⚠️ 添加任务失败：缺少 run_time"

    # 单轮节流：本轮已调过 N 次 schedule_task(mode=once) 即拒绝，强提示走周期模板。
    # 这是反"逐时间点枚举"误用的硬约束——见模块顶端注释。
    throttle_key = _get_turn_throttle_key(ctx)
    if throttle_key is not None:
        count = _PER_TURN_ONCE_TASK_COUNT.get(throttle_key, 0)
        if count >= PER_TURN_ONCE_TASK_LIMIT:
            return (
                f"⚠️ 单轮对话内已调用一次性提醒 {PER_TURN_ONCE_TASK_LIMIT} 次。\n"
                "如果你正在为多个时间点逐一注册任务，这是**工具选错**的信号。\n"
                '→ 单步周期请改用 schedule_task(mode="interval")\n'
                "→ 多步周期（含决策/复盘/账本）请改用 "
                'register_kanban_task(recurring_trigger="cron:..." 或 "interval:N")\n'
                "本次调用已被拒绝。"
            )

    # 解析时间（统一使用显示时区）
    try:
        trigger_time = datetime.strptime(run_time, "%Y-%m-%d %H:%M:%S")
        trigger_time = _localize_display_time(trigger_time)
    except ValueError:
        return "⚠️ 时间格式错误，请使用 YYYY-MM-DD HH:MM:SS 格式"

    now_display = datetime.now(display_tz())
    if trigger_time <= now_display:
        return f"⚠️ 预约时间必须在未来，当前时间: {now_display.strftime('%Y-%m-%d %H:%M:%S')}"

    # 安全检查
    existing_tasks = await AIScheduledTask.select_rows(user_id=ev.user_id)
    user_pending_count = sum(1 for t in existing_tasks if t.status == "pending")
    if user_pending_count >= MAX_PENDING_TASKS_PER_USER:
        return (
            f"⚠️ 您已有 {MAX_PENDING_TASKS_PER_USER} 个待执行任务。\n"
            "→ 如果这是「周期性多步任务」（如长期追踪/复盘/记账），"
            "请改用 register_kanban_task(recurring_trigger=...) ——它不走该上限，"
            "也能由 Kanban 统一编排。\n"
            "→ 否则请先取消已有任务后重试。"
        )

    # 生成任务ID
    task_id = f"scheduled_task_{uuid.uuid4().hex[:12]}"

    try:
        await AIScheduledTask.full_insert_data(
            task_id=task_id,
            bot_id=ev.bot_id,
            user_id=ev.user_id,
            group_id=ev.group_id,
            bot_self_id=ev.bot_self_id or "",
            user_type=ev.user_type or "direct",
            WS_BOT_ID=ev.WS_BOT_ID,
            persona_name=persona_name,
            session_id=session_id,
            task_type="once",
            trigger_time=trigger_time,
            task_prompt=task_prompt,
            status="pending",
            next_run_time=trigger_time,
        )

        scheduler.add_job(
            func=execute_scheduled_task,
            trigger="date",
            run_date=trigger_time,
            args=[task_id],
            id=task_id,
            replace_existing=True,
        )

        # 任务成功落库后再计入单轮节流计数（失败的不算）。
        if throttle_key is not None:
            _PER_TURN_ONCE_TASK_COUNT[throttle_key] = _PER_TURN_ONCE_TASK_COUNT.get(throttle_key, 0) + 1

        return f"✅ 一次性任务添加成功！\n📋 任务ID：{task_id}\n📅 执行时间：{run_time}\n📝 任务内容：{task_prompt}"

    except Exception as e:
        logger.error(i18n_t("log.ai.sched_add_task", e=e))
        return f"⚠️ 添加任务失败: {str(e)}"


async def _add_interval_task_impl(
    ctx: RunContext[ToolContext],
    interval_value: int,
    task_prompt: str,
    start_time: str,
    interval_type: str = "minutes",
    max_executions: int = 10,
    weekdays_only: bool = False,
) -> str:
    tool_ctx: ToolContext = ctx.deps
    ev = tool_ctx.ev
    if ev is None:
        return "⚠️ 无法获取事件信息，操作失败"

    session_id, persona_name = _get_session_info(ev)
    execute_scheduled_task = _get_execute_scheduled_task()

    # 验证参数
    if not task_prompt:
        return "⚠️ 添加任务失败：缺少 task_prompt（任务描述）"

    if interval_value <= 0:
        return "⚠️ 间隔值必须大于 0"

    # 解析 start_time (YYYY-MM-DD HH:MM:SS 格式)
    start_datetime_value: Optional[datetime] = None

    if start_time:
        try:
            start_datetime_value = datetime.strptime(start_time, "%Y-%m-%d %H:%M:%S")
            start_datetime_value = _localize_display_time(start_datetime_value)
        except ValueError:
            return "⚠️ start_time 格式错误，请使用 'YYYY-MM-DD HH:MM:SS' 格式"

    # 转换为秒
    if interval_type == "minutes":
        interval_seconds = interval_value * 60
    elif interval_type == "hours":
        interval_seconds = interval_value * 3600
    elif interval_type == "days":
        interval_seconds = interval_value * 86400
    else:
        return f"⚠️ 未知间隔类型: {interval_type}"

    # 安全检查
    if interval_seconds < MIN_INTERVAL_SECONDS:
        return f"⚠️ 循环任务最小间隔为 {MIN_INTERVAL_SECONDS // 60} 分钟"

    if max_executions > MAX_EXECUTION_LIMIT:
        max_executions = MAX_EXECUTION_LIMIT
    if max_executions <= 0:
        return "⚠️ 最大执行次数必须大于 0"

    # 安全检查：用户任务数
    existing_tasks = await AIScheduledTask.select_rows(user_id=ev.user_id)
    user_pending_count = sum(1 for t in existing_tasks if t.status == "pending")
    if user_pending_count >= MAX_PENDING_TASKS_PER_USER:
        return (
            f"⚠️ 您已有 {MAX_PENDING_TASKS_PER_USER} 个待执行任务。\n"
            "→ 如果这是「周期性多步任务」（含决策/复盘/账本），"
            "请改用 register_kanban_task(recurring_trigger=...) ——它不走该上限。\n"
            "→ 否则请先取消已有任务后重试。"
        )

    # 生成任务ID
    task_id = f"scheduled_task_{uuid.uuid4().hex[:12]}"

    try:
        now_display = datetime.now(display_tz())

        # 计算下次执行时间
        from gsuid_core.ai_core.scheduled_task.executor import next_weekday_dt

        if start_datetime_value is not None:
            # 用户指定了开始时间 (YYYY-MM-DD HH:MM:SS 格式)
            # 从指定时间开始按间隔执行
            if start_datetime_value <= now_display:
                return f"⚠️ 开始时间必须在未来，当前时间: {now_display.strftime('%Y-%m-%d %H:%M:%S')}"
            next_run = next_weekday_dt(start_datetime_value) if weekdays_only else start_datetime_value
            trigger = None
            start_date_for_interval = next_run
            start_time_display = f"从 {next_run.strftime('%Y-%m-%d %H:%M')} 开始"
        else:
            # 使用 interval trigger，从当前时间开始
            raw_next = now_display + timedelta(seconds=interval_seconds)
            next_run = next_weekday_dt(raw_next) if weekdays_only else raw_next
            trigger = None
            start_date_for_interval = next_run if weekdays_only and next_run != raw_next else now_display
            start_time_display = None

        await AIScheduledTask.full_insert_data(
            task_id=task_id,
            bot_id=ev.bot_id,
            user_id=ev.user_id,
            group_id=ev.group_id,
            bot_self_id=ev.bot_self_id or "",
            user_type=ev.user_type or "direct",
            WS_BOT_ID=ev.WS_BOT_ID,
            persona_name=persona_name,
            session_id=session_id,
            task_type="interval",
            task_prompt=task_prompt,
            status="pending",
            interval_seconds=interval_seconds,
            max_executions=max_executions,
            current_executions=0,
            start_time=now_display,
            next_run_time=next_run,
            weekdays_only=bool(weekdays_only),
        )

        # 添加调度任务
        if trigger:
            # 使用 cron trigger（每天固定时间执行）
            scheduler.add_job(
                func=execute_scheduled_task,
                trigger=trigger,
                args=[task_id],
                id=task_id,
                replace_existing=True,
            )
        else:
            # 使用 interval trigger（固定间隔执行）
            scheduler.add_job(
                func=execute_scheduled_task,
                trigger="interval",
                seconds=interval_seconds,
                start_date=start_date_for_interval,
                args=[task_id],
                id=task_id,
                replace_existing=True,
            )

        weekday_line = "\n📅 执行日：仅工作日（自动跳过周末）" if weekdays_only else ""
        if start_time_display:
            return (
                f"✅ 循环任务添加成功！\n"
                f"📋 任务ID：{task_id}\n"
                f"⏰ 执行时间：{start_time_display}{weekday_line}\n"
                f"🔒 最大执行次数：{max_executions}\n"
                f"📝 任务内容：{task_prompt}"
            )
        else:
            interval_unit = {"minutes": "分钟", "hours": "小时", "days": "天"}.get(interval_type, interval_type)
            return (
                f"✅ 循环任务添加成功！\n"
                f"📋 任务ID：{task_id}\n"
                f"⏰ 执行间隔：每 {interval_value} {interval_unit}{weekday_line}\n"
                f"🔒 最大执行次数：{max_executions}\n"
                f"📝 任务内容：{task_prompt}"
            )

    except Exception as e:
        logger.error(i18n_t("log.ai.sched_add_task", e=e))
        return f"⚠️ 添加任务失败: {str(e)}"


# ============ 查询任务 ============


_STATUS_EMOJI: Dict[str, str] = {
    "pending": "⏳",
    "paused": "⏸️",
    "executed": "✅",
    "failed": "❌",
    "cancelled": "🚫",
}


def _format_task_entry(task: AIScheduledTask, current_group_id: str) -> list[str]:
    emoji = _STATUS_EMOJI[task.status] if task.status in _STATUS_EMOJI else "❓"
    lines = [
        f"\n{emoji} 任务ID: {task.task_id}",
        # @形态而非裸号：出口的 @数字→at 转换能接住，防裸 QQ 号直出群聊（评审修复 E7）
        f"   发起用户: @{task.user_id}",
    ]
    if current_group_id and str(task.group_id or "") != current_group_id:
        lines.append("   （在其他会话设置）")
    lines.append(f"   类型: {'🔄 循环' if task.task_type == 'interval' else '⏰ 一次性'}")
    lines.append(f"   状态: {task.status}")
    if task.task_type == "interval":
        mins = (task.interval_seconds or 0) // 60
        if mins >= 60:
            hrs, rem = divmod(mins, 60)
            interval_str = f"{hrs}小时{rem}分钟" if rem > 0 else f"{hrs}小时"
        else:
            interval_str = f"{mins}分钟"
        lines.append(f"   间隔: 每 {interval_str}{'（仅工作日）' if task.weekdays_only else ''}")
        if task.next_run_time:
            lines.append(f"   下次执行: {task.next_run_time.strftime('%Y-%m-%d %H:%M:%S')}")
        lines.append(f"   执行: {task.current_executions or 0}/{task.max_executions or MAX_EXECUTION_LIMIT} 次")
    elif task.trigger_time:
        lines.append(f"   执行时间: {task.trigger_time.strftime('%Y-%m-%d %H:%M:%S')}")
    prompt = task.task_prompt or ""
    if len(prompt) > 30:
        prompt = prompt[:30] + "..."
    lines.append(f"   内容: {prompt}")
    return lines


async def _load_mutable_task(ev: Event, task_id: str) -> Tuple[Optional[AIScheduledTask], str]:
    """加载待变更任务并校验权限：仅发起人、Bot 主人/超管（pm<=1）或本群群主/群管（pm<=3）可操作。"""
    task = await AIScheduledTask.get_by_task_id(task_id)
    if task is None:
        return None, f"⚠️ 任务 {task_id} 不存在"
    same_group = bool(ev.group_id and task.group_id and str(task.group_id) == str(ev.group_id))
    can_manage = task.user_id == ev.user_id or ev.user_pm <= 1 or (same_group and ev.user_pm <= 3)
    if not can_manage:
        next_dt = task.next_run_time or task.trigger_time
        next_str = next_dt.strftime("%Y-%m-%d %H:%M:%S") if next_dt else "未定"
        return (
            None,
            f"⚠️ 权限不足，无法操作任务 {task_id}：该任务由 @{task.user_id} 创建（下次执行：{next_str}），"
            f"仅发起人 @{task.user_id} 或管理员可修改/取消/暂停/恢复；请告知对方由 @{task.user_id} 或管理员来操作。",
        )
    return task, ""


@ai_tools(
    category="self",
    capability_domain="定时任务",
    covers=[
        "列出/查看/管理当前说话人的定时任务、定时提醒、循环任务清单与本群活跃公开定时任务",
    ],
    aliases=[
        "定时任务·列出",
        "定时任务管理",
        "查看定时任务",
        "定时任务清单",
        "定时任务·我设了哪些",
        "定时任务·本群提醒",
    ],
)
async def list_scheduled_tasks(
    ctx: RunContext[ToolContext],
) -> str:
    """
    列出当前说话人的定时任务；群聊中同时只读附带本群活跃公开定时任务

    当用户想查看自己的定时任务/提醒，或核对本群正在运行的群定时任务时调用此工具。
    不包含其他群或私聊里他人的私有提醒（他人打听别处私有提醒时严禁调用，直接婉拒）。

    Returns:
        提问者自己的活跃任务与本群活跃公开任务（含 ID、发起人、状态、下次执行时间）
    """
    tool_ctx: ToolContext = ctx.deps
    ev = tool_ctx.ev
    if ev is None:
        return "⚠️ 无法获取事件信息"

    try:
        own_tasks = await AIScheduledTask.select_rows(user_id=ev.user_id)
        merged: dict[str, AIScheduledTask] = {}
        for task_data in own_tasks or []:
            task = task_data if isinstance(task_data, AIScheduledTask) else AIScheduledTask(**task_data)
            merged[task.task_id] = task

        gid = str(ev.group_id or "")
        group_others: list[AIScheduledTask] = []
        if gid:
            live_in_group = await AIScheduledTask.list_live_by_group(gid)
            group_others = [tk for tk in live_in_group if tk.user_id != ev.user_id]

        if not merged and not group_others:
            return f"📋 说话人 @{ev.user_id} 名下还没有任何定时任务（不含他人私有提醒）"

        # 只详列活跃任务、加条数上限：长期活跃群的全量历史任务会把当轮上下文撑爆
        # （工具返回入史截断救不了当轮，评审修复 H5）。
        all_tasks = list(merged.values())
        active = [tk for tk in all_tasks if tk.status in ("pending", "paused")]
        inactive_count = len(all_tasks) - len(active)
        shown = active[:_LIST_TASKS_MAX_SHOWN]

        lines = ["📋 定时任务列表：\n", "=" * 50]
        if shown:
            for task in shown:
                lines.extend(_format_task_entry(task, gid))
        else:
            lines.append(f"\n（当前说话人 @{ev.user_id} 名下暂无活跃定时任务）")

        if len(active) > len(shown):
            lines.append(f"\n（另有 {len(active) - len(shown)} 个活跃任务未展开）")
        if inactive_count:
            lines.append(f"\n（另有 {inactive_count} 个已结束/已取消任务，可凭任务 ID 用 query_scheduled_task 查询）")

        if group_others:
            shown_group = group_others[:_LIST_TASKS_MAX_SHOWN]
            lines.append("\n\n【本群其他成员设定的活跃群定时任务（只读，修改需发起人或管理员）】")
            for task in shown_group:
                lines.extend(_format_task_entry(task, gid))
            if len(group_others) > len(shown_group):
                lines.append(f"\n（另有 {len(group_others) - len(shown_group)} 个本群活跃任务未展开）")

        lines.append("\n" + "=" * 50)
        return "\n".join(lines)

    except Exception as e:
        logger.error(i18n_t("log.ai.sched_query_task_list", e=e))
        return f"⚠️ 查询任务列表失败: {str(e)}"


@ai_tools(
    category="self",
    capability_domain="定时任务",
    covers=["查看某条定时任务或定时提醒的详情、状态、下次执行时间、这是谁设的"],
    aliases=["定时任务·查询详情", "查看提醒详情", "定时任务详情"],
)
async def query_scheduled_task(
    ctx: RunContext[ToolContext],
    task_id: str,
) -> str:
    """
    查看某个定时任务的详细信息（含发起用户，可回答"这是谁设的"）

    当用户想了解某个具体任务的完整情况时调用此工具，触发场景如
    "这个任务什么时候执行""任务 xxx 的详情""那个提醒还在吗"
    "这条提醒是谁设置的"（群消息尾注里的 任务ID 可直接传入）。

    Args:
        ctx: 工具执行上下文
        task_id: 任务 ID，从 list_scheduled_tasks 的结果或创建任务时的返回值中获取

    Returns:
        该任务的创建时间、执行时间、状态、已执行次数、上次结果等详细信息
    """
    tool_ctx: ToolContext = ctx.deps
    ev = tool_ctx.ev
    if ev is None:
        return "⚠️ 无法获取事件信息"

    tasks = await AIScheduledTask.select_rows(task_id=task_id)
    if not tasks:
        return f"⚠️ 任务 {task_id} 不存在"

    task = tasks[0]
    if not isinstance(task, AIScheduledTask):
        task = AIScheduledTask(**task)

    # 同群成员可读（回答"这提醒是谁的"），写操作仍只允许任务发起人（见 modify/cancel 等）
    same_group = bool(ev.group_id) and task.group_id == ev.group_id
    if task.user_id != ev.user_id and not same_group:
        return "⚠️ 无权操作此任务"

    status_emoji = {
        "pending": "⏳",
        "paused": "⏸️",
        "executed": "✅",
        "failed": "❌",
        "cancelled": "🚫",
    }.get(task.status, "❓")

    lines = [
        f"{status_emoji} 任务详情",
        "=" * 50,
        f"📋 任务ID: {task.task_id}",
        f"👤 发起用户: @{task.user_id}",
        f"🔖 类型: {'🔄 循环任务' if task.task_type == 'interval' else '⏰ 一次性任务'}",
        f"📊 状态: {task.status}",
        f"📝 任务内容: {task.task_prompt}",
    ]

    if task.task_type == "interval":
        interval_minutes = (task.interval_seconds or 0) // 60
        lines.append(f"⏰ 执行间隔: {interval_minutes} 分钟")
        if task.weekdays_only:
            lines.append("📅 仅工作日: 是（自动跳过周末）")
        lines.append(f"🔒 最大执行次数: {task.max_executions or MAX_EXECUTION_LIMIT}")
        lines.append(f"📈 已执行次数: {task.current_executions or 0}")
        if task.start_time:
            lines.append(f"🕐 开始时间: {task.start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    else:
        if task.trigger_time:
            lines.append(f"🕐 执行时间: {task.trigger_time.strftime('%Y-%m-%d %H:%M:%S')}")

    if task.next_run_time:
        lines.append(f"▶️ 下次执行: {task.next_run_time.strftime('%Y-%m-%d %H:%M:%S')}")

    if task.executed_at:
        lines.append(f"✅ 最后执行: {task.executed_at.strftime('%Y-%m-%d %H:%M:%S')}")

    if task.result:
        lines.append(
            f"📌 上次结果: {task.result[:100]}..." if len(task.result) > 100 else f"📌 上次结果: {task.result}"
        )

    if task.error_message:
        lines.append(f"⚠️ 错误信息: {task.error_message}")

    lines.append(f"🕐 创建时间: {task.created_at.strftime('%Y-%m-%d %H:%M:%S')}")

    return "\n".join(lines)


# ============ 修改任务 ============


@ai_tools(
    category="self",
    capability_domain="定时任务",
    covers=["修改/调整定时任务或提醒的时间、内容、执行次数、仅工作日开关"],
    aliases=["定时任务·改时间", "定时任务·修改提醒", "修改定时任务", "编辑定时任务"],
    code_callable=False,
)
async def modify_scheduled_task(
    ctx: RunContext[ToolContext],
    task_id: str,
    task_prompt: Optional[str] = None,
    run_time: Optional[str] = None,
    max_executions: Optional[int] = None,
    weekdays_only: Optional[bool] = None,
) -> str:
    """
    修改一个定时任务（描述 / 执行时间 / 最大执行次数 / 仅工作日）

    当用户想调整已设置的定时任务时调用此工具，触发场景如
    "把那个任务改成…""定时任务的内容换一下""把时间改到后天""改成明晚8点""改成仅工作日执行"。
    只能修改 pending 或 paused 状态的任务。

    重要：task_id 不能凭记忆猜测，须来自 list_scheduled_tasks 返回结果或群时间线中明确的
    定时任务 ID（不明确归属时可先调 query_scheduled_task 核实）。仅发起人本人或管理员可修改。

    Args:
        ctx: 工具执行上下文
        task_id: 任务 ID（来自 list_scheduled_tasks 或群时间线定时任务标识）
        task_prompt: 新的任务描述，不修改则不传
        run_time: 新的执行时间，格式 "YYYY-MM-DD HH:MM:SS"，不修改则不传。必须是未来时间。
            一次性任务=新的触发时间；循环任务=下一次执行的时间（执行间隔保持不变）。
        max_executions: 新的最大执行次数，仅循环任务有效，不修改则不传
        weekdays_only: 是否仅工作日执行（仅循环任务有效），不修改则不传

    Returns:
        操作结果信息
    """
    tool_ctx: ToolContext = ctx.deps
    ev = tool_ctx.ev
    if ev is None:
        return "⚠️ 无法获取事件信息"

    task, err = await _load_mutable_task(ev, task_id)
    if task is None:
        return err

    if task.status not in ("pending", "paused"):
        return f"⚠️ 任务状态为 {task.status}，无法修改"

    update_data = {}
    new_trigger_dt: Optional[datetime] = None

    if task_prompt is not None:
        update_data["task_prompt"] = task_prompt

    if run_time is not None:
        try:
            new_trigger_dt = datetime.strptime(run_time, "%Y-%m-%d %H:%M:%S")
            new_trigger_dt = _localize_display_time(new_trigger_dt)
        except ValueError:
            return "⚠️ 时间格式错误，请使用 YYYY-MM-DD HH:MM:SS 格式"
        now_display = datetime.now(display_tz())
        if new_trigger_dt <= now_display:
            return f"⚠️ 新的执行时间必须在未来，当前时间: {now_display.strftime('%Y-%m-%d %H:%M:%S')}"
        update_data["next_run_time"] = new_trigger_dt
        # 一次性任务的触发时间字段也要同步；循环任务仅改下次执行时间，间隔不变
        if task.task_type == "once":
            update_data["trigger_time"] = new_trigger_dt

    if max_executions is not None:
        if max_executions > MAX_EXECUTION_LIMIT:
            max_executions = MAX_EXECUTION_LIMIT
        if max_executions <= 0:
            return "⚠️ 最大执行次数必须大于 0"
        update_data["max_executions"] = max_executions

    if weekdays_only is not None and task.task_type != "interval":
        return "⚠️ weekdays_only 仅支持循环任务，一次性任务无法设置仅工作日执行。"

    if task.task_type == "interval":
        eff_weekdays = bool(weekdays_only) if weekdays_only is not None else bool(task.weekdays_only)
        if weekdays_only is not None:
            update_data["weekdays_only"] = eff_weekdays
        if eff_weekdays:
            from gsuid_core.ai_core.scheduled_task.executor import _ensure_aware, next_weekday_dt

            base_dt = new_trigger_dt or (_ensure_aware(task.next_run_time) if weekdays_only is not None else None)
            if base_dt is not None and base_dt.weekday() >= 5:
                new_trigger_dt = next_weekday_dt(base_dt)
                update_data["next_run_time"] = new_trigger_dt

    if not update_data:
        return "⚠️ 未提供任何需要修改的内容"

    try:
        await AIScheduledTask.update_data_by_data(
            select_data={"task_id": task_id},
            update_data=update_data,
        )

        # 时间变更需同步重排 APScheduler 调度（暂停态仅更新库内计划时间，不复活 job）
        if new_trigger_dt is not None and task.status == "pending":
            _reschedule_job_run_time(task, new_trigger_dt)

        changes = []
        if task_prompt is not None:
            changes.append("任务描述")
        if new_trigger_dt is not None:
            changes.append(f"执行时间→{new_trigger_dt.strftime('%Y-%m-%d %H:%M:%S')}")
        if max_executions is not None:
            changes.append(f"最大执行次数→{update_data['max_executions']}")
        if weekdays_only is not None and task.task_type == "interval":
            changes.append(f"仅工作日→{'是' if weekdays_only else '否'}")
        return f"✅ 任务已修改！\n📋 任务ID：{task_id}\n📝 更新内容：{', '.join(changes)}"

    except Exception as e:
        logger.error(i18n_t("log.ai.sched_modify_task", e=e))
        return f"⚠️ 修改任务失败: {str(e)}"


def _reschedule_job_run_time(task: AIScheduledTask, new_dt: datetime) -> None:
    """把某任务在 APScheduler 中的下次执行时间重排到 new_dt。

    优先用 modify_job 调整 next_run_time（once/interval 通用，循环任务的间隔保持不变）；
    若调度器中找不到该 job（如重启后尚未重建），则按任务类型重新 add_job 兜底。
    """
    from apscheduler.jobstores.base import JobLookupError

    task_id = task.task_id
    try:
        scheduler.modify_job(job_id=task_id, next_run_time=new_dt)
        return
    except JobLookupError:
        pass

    execute_scheduled_task = _get_execute_scheduled_task()
    # interval_seconds 为 AIScheduledTask 已声明字段（Optional[int]）
    interval_seconds = task.interval_seconds
    if task.task_type == "interval" and interval_seconds:
        scheduler.add_job(
            func=execute_scheduled_task,
            trigger="interval",
            seconds=int(interval_seconds),
            start_date=new_dt,
            args=[task_id],
            id=task_id,
            replace_existing=True,
        )
    else:
        scheduler.add_job(
            func=execute_scheduled_task,
            trigger="date",
            run_date=new_dt,
            args=[task_id],
            id=task_id,
            replace_existing=True,
        )


# ============ 删除/取消任务 ============


@ai_tools(
    category="self",
    capability_domain="定时任务",
    covers=["取消/删掉/停止已有的定时任务、循环任务或提醒"],
    aliases=["定时任务·取消", "定时任务·删掉提醒", "取消定时任务", "删除定时任务"],
    code_callable=False,
)
async def cancel_scheduled_task(
    ctx: RunContext[ToolContext],
    task_id: str,
) -> str:
    """
    取消（删除）一个定时任务

    当用户想停掉、删除、不再需要某个定时任务或提醒时调用此工具，触发场景如
    "取消那个任务""别再提醒我了""删掉定时任务 xxx"。取消后任务不再执行。

    重要：task_id 不能凭记忆猜测，须来自 list_scheduled_tasks 返回结果或群时间线定时任务标识。
    多条任务中只取消用户指定的那一条，其余保留；仅发起人本人或管理员可取消。

    Args:
        ctx: 工具执行上下文
        task_id: 任务 ID（来自 list_scheduled_tasks 或群时间线定时任务标识）

    Returns:
        操作结果信息
    """
    tool_ctx: ToolContext = ctx.deps
    ev = tool_ctx.ev
    if ev is None:
        return "⚠️ 无法获取事件信息"

    task, err = await _load_mutable_task(ev, task_id)
    if task is None:
        return err

    if task.status != "pending":
        return f"⚠️ 任务状态为 {task.status}，无法取消"

    try:
        if scheduler.get_job(task_id):
            scheduler.remove_job(task_id)

        await AIScheduledTask.update_data_by_data(
            select_data={"task_id": task_id},
            update_data={"status": "cancelled"},
        )

        return f"✅ 任务已取消！\n📋 任务ID：{task_id}"

    except Exception as e:
        logger.error(i18n_t("log.ai.sched_fail_cancel_task_failed", e=e))
        return f"⚠️ 取消任务失败: {str(e)}"


# ============ 暂停/恢复任务 ============


@ai_tools(
    category="self",
    capability_domain="定时任务",
    covers=["暂停循环定时任务或提醒、先别响、别删"],
    aliases=["定时任务·暂停", "暂停定时任务"],
    code_callable=False,
)
async def pause_scheduled_task(
    ctx: RunContext[ToolContext],
    task_id: str,
) -> str:
    """
    暂停一个循环任务（之后可恢复；勿用 cancel_scheduled_task 代替暂停）

    当用户想暂时停止、但不彻底删除某个循环任务时调用此工具，触发场景如
    "先暂停那个任务""这阵子别执行了""暂停循环提醒"。
    仅循环任务支持暂停，一次性任务不支持。

    重要：task_id 不能凭记忆猜测，须来自 list_scheduled_tasks 返回结果或群时间线定时任务标识。
    仅发起人本人或管理员可暂停。

    Args:
        ctx: 工具执行上下文
        task_id: 任务 ID（来自 list_scheduled_tasks 或群时间线定时任务标识）

    Returns:
        操作结果信息
    """
    tool_ctx: ToolContext = ctx.deps
    ev = tool_ctx.ev
    if ev is None:
        return "⚠️ 无法获取事件信息"

    task, err = await _load_mutable_task(ev, task_id)
    if task is None:
        return err

    if task.status != "pending":
        return f"⚠️ 任务状态为 {task.status}，无法暂停"

    if task.task_type != "interval":
        return "⚠️ 只有循环任务可以暂停"

    try:
        if scheduler.get_job(task_id):
            scheduler.pause_job(task_id)

        await AIScheduledTask.update_data_by_data(
            select_data={"task_id": task_id},
            update_data={"status": "paused"},
        )

        return f"✅ 任务已暂停！\n📋 任务ID：{task_id}"

    except Exception as e:
        logger.error(i18n_t("log.ai.sched_fail_pause_task_failed", e=e))
        return f"⚠️ 暂停任务失败: {str(e)}"


@ai_tools(
    category="self",
    capability_domain="定时任务",
    covers=["恢复已暂停的循环定时任务或提醒"],
    aliases=["定时任务·恢复", "恢复定时任务"],
    code_callable=False,
)
async def resume_scheduled_task(
    ctx: RunContext[ToolContext],
    task_id: str,
) -> str:
    """
    恢复一个已暂停的循环任务

    当用户想让之前暂停的循环任务继续执行时调用此工具，触发场景如
    "恢复那个任务""继续之前的循环提醒""把暂停的任务开起来"。

    重要：task_id 不能凭记忆猜测，须来自 list_scheduled_tasks 返回结果或群时间线定时任务标识。
    仅发起人本人或管理员可恢复。

    Args:
        ctx: 工具执行上下文
        task_id: 任务 ID（来自 list_scheduled_tasks 或群时间线定时任务标识）

    Returns:
        操作结果信息
    """
    tool_ctx: ToolContext = ctx.deps
    ev = tool_ctx.ev
    if ev is None:
        return "⚠️ 无法获取事件信息"

    task, err = await _load_mutable_task(ev, task_id)
    if task is None:
        return err

    if task.status != "paused":
        return f"⚠️ 任务状态为 {task.status}，无法恢复"

    try:
        from gsuid_core.ai_core.scheduled_task.executor import next_weekday_dt

        execute_scheduled_task = _get_execute_scheduled_task()
        next_run = datetime.now(display_tz()) + timedelta(seconds=task.interval_seconds or 0)
        if task.weekdays_only:
            next_run = next_weekday_dt(next_run)

        if scheduler.get_job(task_id):
            scheduler.remove_job(task_id)

        scheduler.add_job(
            func=execute_scheduled_task,
            trigger="interval",
            seconds=task.interval_seconds,
            start_date=next_run,
            args=[task_id],
            id=task_id,
            replace_existing=True,
        )

        await AIScheduledTask.update_data_by_data(
            select_data={"task_id": task_id},
            update_data={
                "status": "pending",
                "next_run_time": next_run,
            },
        )

        return f"✅ 任务已恢复！\n📋 任务ID：{task_id}"

    except Exception as e:
        logger.error(i18n_t("log.ai.sched_fail_resume_task_failed", e=e))
        return f"⚠️ 恢复任务失败: {str(e)}"
