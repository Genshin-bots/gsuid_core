"""Kanban 任务上下文注入

每轮对话由 handle_ai 调用，把"当前用户的活跃根任务摘要"作为动态上下文注入，
让用户无需知道任何 ID 就能追问进度（"那个周报任务怎么样了"），主人格也不会
对自己正在跑的任务树"失明"。注入内容只含用户可见短序号，绝不含 UUID。

每个活跃根任务下附**子任务粒度摘要**：让主人格区分"任务已派出去等运行"与
"任务还没动 / 等依赖 / 全部完成 / 个别失败"，避免在子任务还在跑时盲目
fail_task_tree 重建（参见 docs/AI_AGENT_ARCHITECTURE.md §3.5 持久化产物交付判据）。
"""

from typing import Optional
from datetime import datetime, timedelta

from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger

from . import kanban as kanban_manager
from .models import AIAgentTask, RecurringStatus

# 每轮最多注入的根任务条数
_MAX_INJECT = 5

# 任务可能出现的状态 → 中文。status 字段值域受 TASK_STATUSES 约束
# （见 models.py），越界即按原文显示。
_STATUS_CN: dict[str, str] = {
    "pending": "待启动",
    "running": "运行中",
    "paused": "已暂停",
    "waiting_approval": "等待审批",
    "completed": "已完成",
    "skipped": "已跳过",
    "failed": "失败",
    "cancelled": "已取消",
}


def _status_cn(s: str) -> str:
    return _STATUS_CN[s] if s in _STATUS_CN else s


_ZOMBIE_TASK_HOURS = 24


def _is_zombie_task(t: AIAgentTask, now: datetime) -> bool:
    if t.recurring_trigger:
        return False
    if not t.updated_at:
        return False
    upd = t.updated_at
    if upd.tzinfo is not None and now.tzinfo is None:
        now = now.replace(tzinfo=upd.tzinfo)
    elif upd.tzinfo is None and now.tzinfo is not None:
        upd = upd.replace(tzinfo=now.tzinfo)
    return (now - upd) > timedelta(hours=_ZOMBIE_TASK_HOURS)


async def build_task_context(user_id: str, current_group_id: Optional[str] = None) -> str:
    """构造当前用户活跃根任务的注入文本块（含每个根下子任务状态摘要）。

    §24 跨群脱敏：任务按 user 维度归属，但 A 群的任务详情（群号/任务名）注入
    B 群上下文后可能被模型复述外泄。传入 ``current_group_id`` 时，非本群任务
    只汇总为一行脱敏计数，不展开细节。
    """
    try:
        tasks = await AIAgentTask.list_for_owner(str(user_id), only_active=True, root_only=True)
    except Exception as e:
        logger.debug(i18n_t("log.ai.kanban_inject_task_context", e=e))
        return ""
    if not tasks:
        return ""

    other_scope_count = 0
    now = datetime.now()
    tasks = [t for t in tasks if not _is_zombie_task(t, now)]
    if not tasks:
        return ""

    if current_group_id is not None:
        visible: list[AIAgentTask] = []
        for t in tasks:
            # 私聊任务（group_id 空）对群同样是"其他会话"：详情不进群上下文（评审修复 F12）
            if str(t.group_id or "") != str(current_group_id):
                other_scope_count += 1
            else:
                visible.append(t)
        tasks = visible
    if not tasks:
        return ""

    lines = ["【你正在为对方推进的事项（可被追问进度；句柄仅进工具参数，对用户只说人话，勿念编号/句柄/节点名）】"]
    if other_scope_count:
        lines.append(f"（另有 {other_scope_count} 个任务在其他会话推进中——细节不属于本群，被问到也只说这一句）")
    for t in tasks[:_MAX_INJECT]:
        upd = t.updated_at.strftime("%m-%d %H:%M") if t.updated_at else ""
        status_cn = _status_cn(t.status)
        # 周期模板：显式标注运行态/暂停态——主人格看到运行模板不要 fail 重建
        is_template = bool(t.recurring_trigger)
        template_paused = is_template and (t.recurring_status != RecurringStatus.ARMED or t.status == "paused")
        if is_template:
            kind_label = "周期模板（已暂停）" if template_paused else "周期模板（等 cron 触发）"
        else:
            kind_label = "一次性任务"
        # display_name 可能含内部描述：截断且不暴露 profile
        _title = (t.display_name or t.goal or "进行中事项")[:40]
        lines.append(f"事项#{t.ordinal} (dlg_{t.id})｜{_title}｜{status_cn}｜{kind_label}｜更新于{upd}")
        # 用户安全摘要（聊天通道转述用）
        if template_paused or t.status == "paused":
            lines.append("  └ 对外可说：已经先停着了")
        elif t.status in ("running", "pending"):
            lines.append("  └ 对外可说：还在弄、还没好（勿提内部节点）")
        elif t.status == "waiting_approval":
            lines.append("  └ 对外可说：卡在等你确认/点一下")
        elif t.status == "failed":
            lines.append("  └ 对外可说：这趟没成/翻砸了（勿念堆栈）")

        # 子任务摘要——只取活跃 + 最近完成 + 最近失败各几条，避免太长
        try:
            _, children = await kanban_manager.get_task_tree(t.id)
        except Exception as e:
            logger.debug(i18n_t("log.ai.kanban_fetch_subtask_summaries_fail", p0=t.id, e=e))
            children = []
        if not children:
            continue
        # 按 ordinal 排序，给出每个子任务一行
        bucket: dict[str, int] = {}
        for ch in children:
            bucket[ch.status] = bucket.get(ch.status, 0) + 1
        if bucket:
            buckets_text = "、".join(f"{_status_cn(k)}×{v}" for k, v in bucket.items())
            lines.append(f"  └ 子步骤 {len(children)} 个：{buckets_text}")
        # 不注入 agent_profile，避免主人格复述 render_agent 等
        salient = [ch for ch in children if ch.status in ("running", "waiting_approval", "failed")][:4]
        for ch in salient:
            short = (ch.display_name or ch.goal or "步骤")[:30]
            lines.append(f"     · 步骤#{ch.ordinal} {short}｜{_status_cn(ch.status)}")
    return "\n".join(lines)


_LIVE_CHILD_STATUSES = ("running", "waiting_approval")


def _root_has_live_work(root: AIAgentTask, child_counts: dict[str, int]) -> bool:
    """根任务此刻是否有在跑、等审批或刚暂停待恢复/终结的一次性工作。"""
    if root.status == "waiting_approval":
        return True
    if root.status == "paused" and not root.recurring_trigger:
        return True
    if root.status == "pending" and not root.recurring_trigger and not child_counts:
        return True
    if root.status != "running":
        return False
    if not child_counts:
        return True
    return any(s in child_counts for s in _LIVE_CHILD_STATUSES)


async def has_actionable_task(user_id: str, current_group_id: Optional[str] = None) -> bool:
    """判断用户是否有需要主人格即时介入的 Kanban 任务。

    与 ``build_task_context`` 的"只要活跃就注入"不同，本函数只关心此刻
    真有子步骤 ``running`` / ``waiting_approval`` 的根——这时主人格随时
    可能需要 fail_task_tree。审批不由模型转达。
    ``pending`` / ``paused``（如十几天后的周期模板）和两轮之间空转的周期托管根
    不触发，避免闲聊时无谓挂载 planning 工具、把每一轮都当成任务轮。

    传入 ``current_group_id`` 时只统计当前群的任务：他群/私聊任务不在本群
    触发 kanban 工具族挂载，防经工具通道旁路 §24 脱敏（评审修复 E15）。
    """
    try:
        tasks = await AIAgentTask.list_for_owner(str(user_id), only_active=True, root_only=True)
        now = datetime.now()
        tasks = [t for t in tasks if not _is_zombie_task(t, now)]
        if current_group_id is not None:
            tasks = [t for t in tasks if str(t.group_id or "") == str(current_group_id)]
        counts = await AIAgentTask.child_status_counts([t.id for t in tasks if t.status == "running"])
    except Exception:
        return False
    return any(_root_has_live_work(t, counts[t.id] if t.id in counts else {}) for t in tasks)
