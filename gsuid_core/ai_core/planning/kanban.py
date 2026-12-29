"""Agent Mesh Kanban · 任务树 manager。

模块边界：本文件只负责"任务树状态机 + 依赖判定 + 状态汇总 + 失败 / 重派 /
审批 / 暂停恢复"。并发调度由 ``kanban_executor`` 调用 ``get_ready_child_tasks``
拿到可跑的子任务，再用 ``asyncio.gather`` 并发派活。
"""

import shutil
import asyncio
from typing import Any, Dict, List, Tuple, Mapping, Optional
from pathlib import Path
from datetime import datetime, timedelta
from dataclasses import dataclass

from sqlmodel import col, select, update
from sqlalchemy import delete
from sqlalchemy.engine import CursorResult

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.database.base_models import async_maker

from .models import (
    AIAgentTask,
    KanbanColumn,
    TaskNodeRole,
    AIAgentTaskLog,
    AIAgentArtifact,
    RecurringStatus,
    classify_task_node_role,
)
from .trigger import TriggerMeta

# 子任务级别的 asyncio.Lock，防止同一子任务并发被多次派活
_TASK_NODE_LOCKS: Dict[str, asyncio.Lock] = {}
# 根任务级别的状态刷新锁，避免并发刷写脏读
_ROOT_REFRESH_LOCKS: Dict[str, asyncio.Lock] = {}

# 默认重派上限：达到该次数后强制 waiting_approval
DEFAULT_RESPAWN_LIMIT = 3
# 默认每棵任务树最多子任务数（防 LLM 拆爆）
DEFAULT_MAX_SUBTASKS = 20
_DELETE_STAT_KEYS: tuple[str, ...] = (
    "tasks_deleted",
    "logs_deleted",
    "artifacts_deleted",
    "files_deleted",
    "dirs_deleted",
    "unscheduled_jobs",
)


@dataclass(frozen=True, slots=True)
class _TaskRouting:
    """任务节点共享的属主与路由上下文（建树 / 克隆共用，防字段漂移）。"""

    owner_user_id: str
    scope_key: str
    bot_id: str
    bot_self_id: str
    group_id: Optional[str]
    user_type: str
    WS_BOT_ID: Optional[str]
    session_id: str
    user_pm: int
    persona_name: Optional[str]

    @classmethod
    def from_task(cls, task: AIAgentTask) -> "_TaskRouting":
        return cls(
            owner_user_id=task.owner_user_id,
            scope_key=task.scope_key,
            bot_id=task.bot_id,
            bot_self_id=task.bot_self_id,
            group_id=task.group_id,
            user_type=task.user_type,
            WS_BOT_ID=task.WS_BOT_ID,
            session_id=task.session_id,
            user_pm=task.user_pm,
            persona_name=task.persona_name,
        )


def _spec_str(spec: Mapping[str, object], key: str) -> str:
    val = spec[key] if key in spec else None
    return str(val) if val else ""


async def _patch_task(task_id: str, **fields: object) -> None:
    await AIAgentTask.update_data_by_data(select_data={"id": task_id}, update_data=fields)


def _parse_optional_datetime(raw: object) -> Optional[datetime]:
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None
    return None


async def _create_task_node(
    routing: _TaskRouting,
    *,
    goal: str,
    display_name: str,
    node_kind: str,
    agent_profile: str = "",
    broadcast_targets: Optional[List[str]] = None,
    interval_seconds: int = 0,
    parent_task_id: Optional[str] = None,
    root_task_id: Optional[str] = None,
    params_override: Optional[Dict[str, object]] = None,
    dependency_task_ids: Optional[List[str]] = None,
    not_before: Optional[datetime] = None,
    template_root_id: Optional[str] = None,
    template_subtask_id: Optional[str] = None,
    recurring_trigger: Optional[str] = None,
    recurring_until: Optional[datetime] = None,
    recurring_status: str = RecurringStatus.NONE,
    trigger: Optional[TriggerMeta] = None,
) -> AIAgentTask:
    extra: Dict[str, object] = {
        "bot_self_id": routing.bot_self_id,
        "group_id": routing.group_id,
        "user_type": routing.user_type,
        "WS_BOT_ID": routing.WS_BOT_ID,
        "session_id": routing.session_id,
        "user_pm": routing.user_pm,
        "persona_name": routing.persona_name,
        "broadcast_targets": broadcast_targets or [],
        "display_name": display_name,
        "interval_seconds": interval_seconds,
        "agent_profile": agent_profile,
        "status": "pending",
        "node_kind": node_kind,
        "parent_task_id": parent_task_id,
        "recurring_trigger": recurring_trigger,
        "recurring_status": recurring_status,
    }
    if trigger is not None:
        extra.update(trigger.as_fields())
    optionals: Dict[str, object] = {
        "root_task_id": root_task_id,
        "params_override": params_override,
        "dependency_task_ids": dependency_task_ids,
        "not_before": not_before,
        "template_root_id": template_root_id,
        "template_subtask_id": template_subtask_id,
        "recurring_until": recurring_until,
    }
    extra.update({k: v for k, v in optionals.items() if v is not None})
    task = await AIAgentTask.create_task(
        goal=goal,
        owner_user_id=routing.owner_user_id,
        scope_key=routing.scope_key,
        bot_id=routing.bot_id,
        **extra,
    )
    if node_kind == "root":
        await _patch_task(task.id, root_task_id=task.id)
        task.root_task_id = task.id
    return task


def _get_or_create_lock(registry: Dict[str, asyncio.Lock], key: str) -> asyncio.Lock:
    if key not in registry:
        registry[key] = asyncio.Lock()
    return registry[key]


def get_task_node_lock(task_id: str) -> asyncio.Lock:
    """取该子任务节点的执行锁；不存在则懒建。"""
    return _get_or_create_lock(_TASK_NODE_LOCKS, task_id)


def get_root_refresh_lock(root_task_id: str) -> asyncio.Lock:
    return _get_or_create_lock(_ROOT_REFRESH_LOCKS, root_task_id)


# 创建：任务树


async def create_kanban_tree(
    *,
    goal: str,
    owner_user_id: str,
    scope_key: str,
    bot_id: str,
    persona_name: Optional[str],
    bot_self_id: str = "",
    group_id: Optional[str] = None,
    user_type: str = "direct",
    WS_BOT_ID: Optional[str] = None,
    session_id: str = "",
    user_pm: int = 6,
    broadcast_targets: Optional[List[str]] = None,
    display_name: str = "",
    interval_seconds: int = 0,
    subtasks: Optional[List[Dict[str, Any]]] = None,
    recurring_trigger: Optional[str] = None,
    recurring_until: Optional[datetime] = None,
    root_agent_profile: str = "",
    trigger: Optional[TriggerMeta] = None,
) -> Tuple[AIAgentTask, List[AIAgentTask]]:
    """创建一棵 Kanban 任务树。两种形态：

    1. **多步任务树**：``subtasks`` 非空 + ``root_agent_profile`` 为空——
       创建 1 个根任务（聚合节点，不执行）+ N 个子任务节点。
    2. **叶子根（单步自执行任务）**：``subtasks`` 为空 + ``root_agent_profile``
       非空——只创建 1 个根任务，该根任务自身带 ``agent_profile``，被
       ``kanban_executor`` 当作单一可执行节点派出。**用于
       `create_subagent(agent_profile=...)` 这种"一句话委派单个专业代理"**，
       避免冗余的"根 + 1 子任务"双节点结构（实测会话 e05e495b 主人投诉点）。

    Args:
        subtasks: 描述子任务的列表，每项形如::

            {
                "description": str,
                "agent_profile": str,
                "depends_on": [int],          # 引用本数组下标（0-based）
                "params_hint": dict,
            }

            为空时配合 ``root_agent_profile`` 走"叶子根"路径。
        root_agent_profile: 叶子根模式下根任务自身的 ``agent_profile``；与
            ``subtasks`` 不能同时非空。
        recurring_trigger: 周期触发规则字符串，留空创建一次性任务树。详见
            ``planning/recurring.py`` 的 ``parse_trigger_spec``。
        recurring_until: 周期模式失效时间；None 表示不过期。

    Returns:
        (root_task, list[subtask])。叶子根模式下 list[subtask] 为空。
        周期模式下 root 是**模板**，永不直接执行；每次到点由
        ``recurring._fire_template`` 克隆实例树执行。
    """
    subtasks = subtasks or []
    # 插件公开 API 建树不传 trigger 时也要留痕：新树落 other，历史空白仍表示「升级前未记录」
    trigger = trigger or TriggerMeta(source="other")
    if subtasks and root_agent_profile:
        raise ValueError(t("create_kanban_tree: subtasks 与 root_agent_profile 不能同时非空"))
    if len(subtasks) > DEFAULT_MAX_SUBTASKS:
        raise ValueError(t("子任务数量超过上限 {DEFAULT_MAX_SUBTASKS}", DEFAULT_MAX_SUBTASKS=DEFAULT_MAX_SUBTASKS))

    is_template = bool(recurring_trigger)
    if is_template and root_agent_profile:
        raise ValueError(t("create_kanban_tree: 周期模板不支持叶子根（请显式建子任务）"))

    # 子任务级周期触发的依赖关系硬约束：禁止任何子任务 depends_on 周期子任务。
    # 周期子任务永不"完成"（armed 持续到 recurring_until 才 disarm），下游若依赖会死锁。
    recurring_indexes = {i for i, spec in enumerate(subtasks) if _spec_str(spec, "recurring_trigger").strip()}
    if recurring_indexes:
        for spec in subtasks:
            raw_deps = spec["depends_on"] if "depends_on" in spec else None
            for dep in raw_deps or []:
                if isinstance(dep, int) and dep in recurring_indexes:
                    raise ValueError(
                        t(
                            "create_kanban_tree: 子任务依赖周期子任务会死锁——周期子任务持续 armed，"
                            "下游永远等不到 completed。请用 not_before 给下游设定开始时间错开。"
                        )
                    )

    routing = _TaskRouting(
        owner_user_id=owner_user_id,
        scope_key=scope_key,
        bot_id=bot_id,
        bot_self_id=bot_self_id,
        group_id=group_id,
        user_type=user_type,
        WS_BOT_ID=WS_BOT_ID,
        session_id=session_id,
        user_pm=user_pm,
        persona_name=persona_name,
    )

    # 1) 根任务（模板状态/普通状态均为 pending；叶子根带 agent_profile）
    root = await _create_task_node(
        routing,
        goal=goal,
        display_name=display_name,
        node_kind="root",
        agent_profile=root_agent_profile,
        broadcast_targets=broadcast_targets or [],
        interval_seconds=interval_seconds,
        recurring_trigger=recurring_trigger,
        recurring_until=recurring_until,
        recurring_status=RecurringStatus.ARMED if is_template else RecurringStatus.NONE,
        trigger=trigger,
    )

    # 2) 子任务（先批量插入，再回填 dependency 的实际 id）
    child_ids: List[str] = []
    children: List[AIAgentTask] = []
    for spec in subtasks:
        raw_desc = _spec_str(spec, "description")
        raw_trig = _spec_str(spec, "recurring_trigger").strip() or None
        raw_profile = _spec_str(spec, "agent_profile").strip()
        raw_params = spec["params_hint"] if "params_hint" in spec and isinstance(spec["params_hint"], dict) else {}
        child = await _create_task_node(
            routing,
            goal=raw_desc.strip() or goal,
            display_name=raw_desc[:64] or display_name,
            node_kind="subtask",
            agent_profile=raw_profile,
            parent_task_id=root.id,
            root_task_id=root.id,
            params_override=raw_params,
            not_before=_parse_optional_datetime(spec["not_before"] if "not_before" in spec else None),
            recurring_trigger=raw_trig,
            recurring_until=_parse_optional_datetime(spec["recurring_until"] if "recurring_until" in spec else None),
            trigger=trigger,
        )
        child_ids.append(child.id)
        children.append(child)

    # 3) 把 depends_on 的 0-based 下标转为兄弟子任务 id
    for child, spec in zip(children, subtasks):
        raw_deps = spec["depends_on"] if "depends_on" in spec else None
        dep_ids = [
            child_ids[i]
            for i in (raw_deps or [])
            if isinstance(i, int) and 0 <= i < len(child_ids) and child_ids[i] != child.id
        ]
        if dep_ids:
            child.dependency_task_ids = dep_ids
            await _patch_task(child.id, dependency_task_ids=dep_ids)

    await AIAgentTaskLog.add_log(
        root.id,
        "plan_created",
        f"Kanban 任务树创建：1 根 + {len(children)} 子任务 | 目标: {goal[:200]}",
    )
    if trigger is not None and trigger.source:
        await AIAgentTaskLog.add_log(
            root.id,
            "trigger",
            f"触发来源: {trigger.source} | actor={trigger.actor or '-'} | ref={trigger.ref or '-'}",
        )
    logger.info(
        t(
            "log.ai.kanban_created_task_tree_root",
            p0=root.ordinal,
            p1=root.display_name,
            p2=len(children),
        )
    )
    return root, children


# 周期触发：模板克隆


async def clone_tree_for_fire(
    template_root: AIAgentTask,
) -> Tuple[AIAgentTask, List[AIAgentTask]]:
    """从一棵模板任务树克隆出"本次开火"的实例树。

    模板根（``recurring_trigger`` 非空）自身永远不参与执行；它只是个样板，
    每次 ``fire_recurring`` 到点时调用本函数复制出一棵全新的"实例树"（新 id /
    新 ordinal / pending 状态），实例树跑完即完结，不影响模板。

    实例树根的 ``template_root_id`` 反向指向模板，便于 webconsole 把"近 N 次
    开火实例"挂到模板下展示。
    """
    template_children = await _query_children(template_root.id)
    instance_trigger = TriggerMeta(
        source="recurring",
        actor=template_root.persona_name or "",
        ref=template_root.id,
    )
    instance_root = await _create_task_node(
        _TaskRouting.from_task(template_root),
        goal=template_root.goal,
        display_name=f"{template_root.display_name} #{template_root.fire_count + 1}"[:64],
        node_kind="root",
        broadcast_targets=list(template_root.broadcast_targets or []),
        template_root_id=template_root.id,
        trigger=instance_trigger,
    )

    # 模板子任务的旧 id → 新实例子任务的 id 映射，用于重映射 dependency_task_ids
    id_map: Dict[str, str] = {}
    instance_children: List[AIAgentTask] = []
    for tpl_child in template_children:
        # 模板上的 not_before 是绝对时间，克隆实例不沿用；开火时机由模板 cron 控制
        new_child = await _create_task_node(
            _TaskRouting.from_task(tpl_child),
            goal=tpl_child.goal,
            display_name=tpl_child.display_name,
            node_kind="subtask",
            agent_profile=tpl_child.agent_profile,
            parent_task_id=instance_root.id,
            root_task_id=instance_root.id,
            params_override=dict(tpl_child.params_override or {}),
            trigger=instance_trigger,
        )
        id_map[tpl_child.id] = new_child.id
        instance_children.append(new_child)

    # 把 dependency_task_ids 从模板子任务 id 重映射为实例子任务 id
    for tpl_child, new_child in zip(template_children, instance_children):
        old_deps = tpl_child.dependency_task_ids if isinstance(tpl_child.dependency_task_ids, list) else []
        new_deps = [id_map[d] for d in old_deps if d in id_map]
        if new_deps:
            new_child.dependency_task_ids = new_deps
            await _patch_task(new_child.id, dependency_task_ids=new_deps)

    # 模板的 fire_count +1
    await _patch_task(template_root.id, fire_count=template_root.fire_count + 1)
    await AIAgentTaskLog.add_log(
        template_root.id,
        "decision",
        f"周期触发 #{template_root.fire_count + 1} 开火 → 克隆实例 root={instance_root.id}",
    )
    await AIAgentTaskLog.add_log(
        instance_root.id,
        "plan_created",
        f"周期任务实例创建（模板 root={template_root.id} 第 {template_root.fire_count + 1} 次开火）",
    )
    logger.info(
        t(
            "log.ai.kanban_recurring_trigger_template_2",
            p0=template_root.id,
            p1=template_root.fire_count + 1,
            p2=instance_root.id,
        )
    )
    return instance_root, instance_children


async def list_armed_templates() -> List[AIAgentTask]:
    """列出所有已挂上 APScheduler 的模板根任务（启动期恢复用）。"""
    async with async_maker() as session:
        stmt = (
            select(AIAgentTask)
            .where(col(AIAgentTask.node_kind) == "root")
            .where(col(AIAgentTask.recurring_trigger).is_not(None))
            .where(col(AIAgentTask.recurring_status) == RecurringStatus.ARMED)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def list_armed_subtask_templates() -> List[AIAgentTask]:
    """列出所有已 armed 的周期子任务模板（启动期恢复用）。"""
    async with async_maker() as session:
        stmt = (
            select(AIAgentTask)
            .where(col(AIAgentTask.node_kind) == "subtask")
            .where(col(AIAgentTask.recurring_trigger).is_not(None))
            .where(col(AIAgentTask.recurring_status) == RecurringStatus.ARMED)
            .where(col(AIAgentTask.template_subtask_id).is_(None))
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def clone_subtask_for_fire(template: AIAgentTask) -> Optional[AIAgentTask]:
    """周期子任务模板到点开火：在同一棵任务树下克隆出一个"执行实例子任务"。

    与根任务级 ``clone_tree_for_fire`` 的差别：

    - 不克隆整棵树，只新建一个子任务行；
    - 执行实例的 ``template_subtask_id`` 反向指向模板自身；
    - 实例的 ``dependency_task_ids`` 故意留空——模板的依赖已经在首次 arm 时
      被框架确认满足，每次 fire 都是独立任务；
    - 实例自己**不**带 recurring_trigger / recurring_status，跑完即完结；
    - 实例保留模板的 ``params_override`` / ``agent_profile`` / ``goal``，让代理拿到
      跟首次相同的指令。

    并发安全：fire 流程仍走 APScheduler 单线程回调，模板 ``fire_count`` 累加
    用条件 UPDATE 保证乐观一致。

    Returns:
        新建的执行实例子任务行；模板 disarmed / cancelled / 过期时返回 None。
    """
    if not template.root_task_id:
        return None
    async with get_root_refresh_lock(template.root_task_id):
        # 状态合法性校验：持根刷新锁与 pause_task_tree 串行，防暂停间隙落入孤儿实例
        fresh = await AIAgentTask.get_by_id(template.id)
        if fresh is None:
            return None
        if fresh.recurring_status != RecurringStatus.ARMED:
            return None
        if fresh.recurring_until is not None and fresh.recurring_until < datetime.now():
            # 模板已过期，自动 disarm
            await disarm_subtask_template(fresh.id)
            return None
        # 整树是否仍活跃
        root_task = await AIAgentTask.get_by_id(fresh.root_task_id) if fresh.root_task_id else None
        if root_task is None or root_task.status in ("failed", "cancelled", "completed"):
            # 根任务已终结，被动 disarm 不再 fire
            await disarm_subtask_template(fresh.id)
            return None
        if root_task.status == "paused" or fresh.status == "paused":
            # 人工暂停态仅跳过本次触发，保留模板以便 resume 恢复
            return None

        new_child = await _create_task_node(
            _TaskRouting.from_task(fresh),
            goal=fresh.goal,
            display_name=f"{fresh.display_name} #{fresh.fire_count + 1}"[:64],
            node_kind="subtask",
            agent_profile=fresh.agent_profile,
            parent_task_id=fresh.root_task_id,
            root_task_id=fresh.root_task_id,
            params_override=dict(fresh.params_override or {}),
            # 实例不挂依赖、反向指向模板；每次 fire 独立
            dependency_task_ids=[],
            template_subtask_id=fresh.id,
            trigger=TriggerMeta(
                source="recurring",
                actor=fresh.persona_name or "",
                ref=fresh.id,
            ),
        )

        # 模板 fire_count +1（条件 UPDATE）
        await _patch_task(fresh.id, fire_count=fresh.fire_count + 1)
    await AIAgentTaskLog.add_log(
        fresh.id,
        "decision",
        f"周期子任务触发 #{fresh.fire_count + 1} 开火 → 执行实例 subtask={new_child.id}",
    )
    await AIAgentTaskLog.add_log(
        new_child.id,
        "plan_created",
        f"周期子任务实例创建（模板 subtask={fresh.id} 第 {fresh.fire_count + 1} 次开火）",
    )
    logger.info(
        t(
            "log.ai.kanban_recurring_subtask_template",
            p0=fresh.id,
            p1=fresh.fire_count + 1,
            p2=new_child.id,
            p3=fresh.root_task_id,
        )
    )
    return new_child


async def arm_recurring_subtask(template: AIAgentTask, trigger_spec: str) -> Tuple[bool, str]:
    """把一个周期子任务模板挂到 APScheduler 并写库 armed 状态。

    - 解析 trigger_spec 失败 → 把模板直接 disarmed（避免阻塞下游），返回错误描述；
    - APScheduler add_job 失败 → 同样 disarmed；
    - 成功 → 模板 status 保持 pending（"不直接执行"语义），``recurring_status='armed'``。

    Returns:
        (success, message)。message 在失败时含详细原因。
    """
    from .recurring import schedule_subtask_template

    end_date_iso = template.recurring_until.isoformat() if template.recurring_until else None
    ok = schedule_subtask_template(
        template.id,
        template.root_task_id,
        trigger_spec,
        end_date=end_date_iso,
    )
    if not ok:
        await _patch_task(template.id, recurring_status=RecurringStatus.DISARMED)
        await AIAgentTaskLog.add_log(
            template.id,
            "step_failed",
            f"周期子任务 arm 失败：trigger_spec={trigger_spec!r}，已转 disarmed",
        )
        return False, f"周期子任务 arm 失败：trigger_spec={trigger_spec!r}"
    await _patch_task(template.id, recurring_status=RecurringStatus.ARMED)
    await AIAgentTaskLog.add_log(template.id, "decision", f"周期子任务 armed: trigger={trigger_spec}")
    logger.info(t("log.ai.kanban_recurring_subtask_armed_2", p0=template.id, trigger_spec=trigger_spec))
    return True, "armed"


async def disarm_subtask_template(subtask_id: str) -> bool:
    """主人手动停止 / recurring_until 到期：把周期子任务模板 disarm，摘除 APScheduler。

    模板自身保留为 ``status="pending"``（避免 completed 把 fire_count 之类历史抹掉），
    ``recurring_status="disarmed"`` 后下次 ``has_active_recurring_subtask`` 返回 False，
    根任务汇总状态才能正常推进到 completed。
    """
    task = await AIAgentTask.get_by_id(subtask_id)
    if task is None or not task.recurring_trigger:
        return False
    await _patch_task(subtask_id, recurring_status=RecurringStatus.DISARMED)
    await AIAgentTaskLog.add_log(subtask_id, "decision", "周期子任务已 disarm")
    _drop_subtask_recurring_job(subtask_id)
    return True


async def arm_template(template_root: AIAgentTask, trigger_spec: str) -> Tuple[bool, str]:
    """把一个根任务级周期模板重新挂回 APScheduler 并写库 armed 状态。"""
    from .recurring import schedule_template

    end_date_iso = template_root.recurring_until.isoformat() if template_root.recurring_until else None
    ok = schedule_template(template_root.id, trigger_spec, end_date=end_date_iso)
    now = datetime.now()
    if not ok:
        await _patch_task(template_root.id, recurring_status=RecurringStatus.DISARMED, updated_at=now)
        await AIAgentTaskLog.add_log(
            template_root.id,
            "step_failed",
            f"周期模板 arm 失败：trigger_spec={trigger_spec!r}，保持 disarmed",
        )
        return False, f"周期模板 arm 失败：trigger_spec={trigger_spec!r}"
    await _patch_task(
        template_root.id,
        status="pending",
        recurring_status=RecurringStatus.ARMED,
        failure_reason="",
        updated_at=now,
    )
    await AIAgentTaskLog.add_log(template_root.id, "decision", f"周期模板已 armed: trigger={trigger_spec}")
    return True, "armed"


async def disarm_template(template_root_id: str) -> bool:
    """主人手动停止一个周期模板（不删除模板，仅 disarm 不再触发）。"""
    task = await AIAgentTask.get_by_id(template_root_id)
    if task is None or not task.recurring_trigger:
        return False
    await _patch_task(template_root_id, recurring_status=RecurringStatus.DISARMED)
    await AIAgentTaskLog.add_log(template_root_id, "decision", "周期模板已 disarm")
    from .recurring import unschedule_template

    unschedule_template(template_root_id)
    return True


# 查询：任务树


async def _query_children(root_task_id: str) -> List[AIAgentTask]:
    """取一棵任务树下的全部子任务节点。

    模块级函数不能直接用 ``@with_session``——该装饰器对调用方签名硬编码了
    ``self`` 占位（见 ``utils/database/base_models.py::with_session``），
    只支持 classmethod / 实例方法。这里直接用 ``async_maker()`` 管 session。
    """
    async with async_maker() as session:
        stmt = (
            select(AIAgentTask)
            .where(col(AIAgentTask.root_task_id) == root_task_id)
            .where(col(AIAgentTask.node_kind) == "subtask")
            .order_by(col(AIAgentTask.created_at).asc())
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def get_task_tree(
    root_task_id: str,
) -> Tuple[Optional[AIAgentTask], List[AIAgentTask]]:
    """读取整棵任务树：根任务 + 全部子任务。"""
    root = await AIAgentTask.get_by_id(root_task_id)
    if root is None or root.node_kind != "root":
        return None, []
    children = await _query_children(root_task_id)
    return root, children


def is_recurring_subtask_template(task: AIAgentTask) -> bool:
    """判定一个子任务是否为"周期子任务模板"（非克隆出来的执行实例）。

    判据：``node_kind=="subtask"`` + ``recurring_trigger`` 非空 + ``template_subtask_id``
    为空（执行实例的 template_subtask_id 反向指向模板自身）。
    """
    return classify_task_node_role(task) == TaskNodeRole.RECURRING_SUBTASK_TEMPLATE


def has_active_recurring_subtask(children: List[AIAgentTask]) -> bool:
    """任务树内是否还有 ``armed`` 周期子任务模板——根任务汇总状态用。

    armed 模板表示"持续工作中，未来还要 fire"，等同于 running 的延伸；
    所有 armed 子任务全部 disarmed/cancelled 之前根任务不允许 completed。
    """
    return any(c.recurring_status == RecurringStatus.ARMED for c in children if is_recurring_subtask_template(c))


def deps_satisfied_for(task: AIAgentTask, children: List[AIAgentTask]) -> bool:
    """判断某子任务的依赖是否已全部满足（completed/skipped）。

    依赖被周期模板满足的判定：模板**armed** 之后即视为"持续生产中"，等同于
    completed——下游可以并发跑。这是子任务级 recurring 的关键语义：
    主流程「init → recurring → final」中 final 必须用 not_before 错开时间，
    不能 depends_on recurring（``create_kanban_tree`` 已硬拦该错误编排）。
    """
    if not task.dependency_task_ids:
        return True
    accepted_ids = {
        c.id
        for c in children
        if c.status in ("completed", "skipped")
        or (is_recurring_subtask_template(c) and c.recurring_status == RecurringStatus.ARMED)
    }
    return all(d in accepted_ids for d in task.dependency_task_ids)


def get_ready_child_tasks(
    children: List[AIAgentTask],
    *,
    root_status: str = "running",
    now: Optional[datetime] = None,
) -> List[AIAgentTask]:
    """从子任务列表里挑出"可进入 progress 列"的节点。

    条件：
    1. status == pending；
    2. dependency_task_ids 全部为 completed / skipped（或依赖项是已 armed 的周期模板，
       见 ``deps_satisfied_for``）；
    3. 根任务不在 paused / failed / cancelled / waiting_approval；
    4. ``not_before`` 字段为空或 ≤ ``now``——支持"等上班 / 等下班"等延后语义；
    5. 当前子任务的 task_node_lock 未被占（执行器层自行加锁防并发）。
    6. **排除周期子任务模板本身**（``recurring_trigger`` 非空且 ``template_subtask_id``
       为空——模板不直接派活，由调度器单独走 arm 路径挂 APScheduler）。
    """
    if root_status in ("paused", "failed", "cancelled", "waiting_approval"):
        return []
    now = now or datetime.now()
    ready: List[AIAgentTask] = []
    for c in children:
        if c.status != "pending":
            continue
        if is_recurring_subtask_template(c):
            # 周期子任务模板：依赖未满足时仍在 pending；依赖刚满足时也不进 ready
            # 由 ``kanban_executor._maybe_arm_recurring_subtasks`` 转 armed 挂 APScheduler。
            continue
        if not deps_satisfied_for(c, children):
            continue
        if c.not_before is not None and c.not_before > now:
            continue
        ready.append(c)
    return ready


def get_pending_recurring_templates_ready_to_arm(
    children: List[AIAgentTask],
    *,
    root_status: str = "running",
) -> List[AIAgentTask]:
    """挑出"依赖已满足、可以 arm 的周期子任务模板"。

    判据：``recurring_trigger`` 非空 + ``template_subtask_id`` 为空 + 状态仍是
    ``pending`` 且 ``recurring_status`` 为空（首次 arm） + 依赖全部 completed。
    """
    if root_status in ("paused", "failed", "cancelled", "waiting_approval"):
        return []
    out: List[AIAgentTask] = []
    for c in children:
        if c.status != "pending" or not is_recurring_subtask_template(c):
            continue
        if c.recurring_status:
            continue
        if not deps_satisfied_for(c, children):
            continue
        out.append(c)
    return out


def compute_kanban_column(task: AIAgentTask, deps_satisfied: bool = True) -> str:
    """Kanban 列映射。"""
    if task.status in ("completed", "skipped"):
        return KanbanColumn.DONE.value
    if task.status in ("failed", "cancelled"):
        return KanbanColumn.FAILED.value
    if task.status in ("paused", "waiting_approval"):
        return KanbanColumn.BLOCKED.value
    if task.status == "running":
        return KanbanColumn.PROGRESS.value
    # pending：依赖未满足 -> target，依赖满足 -> progress（即将调度）
    if task.status == "pending":
        return KanbanColumn.PROGRESS.value if deps_satisfied else KanbanColumn.TARGET.value
    return KanbanColumn.TARGET.value


# 状态机：mark_subtask_running / completed / failed


async def mark_subtask_running(task: AIAgentTask) -> bool:
    """把子任务从 pending 转 running；用条件 SQL 防止并发派活。

    Returns:
        True  -> 转移成功（当前执行体已"赢得"该子任务）；
        False -> 已被其它派活占用，本次跳过。
    """
    now = datetime.now()
    async with async_maker() as session:
        stmt = (
            update(AIAgentTask)
            .where(col(AIAgentTask.id) == task.id)
            .where(col(AIAgentTask.status) == "pending")
            .values(status="running", last_heartbeat_at=now, updated_at=now)
        )
        result = await session.execute(stmt)
        await session.commit()
        won = (result.rowcount if isinstance(result, CursorResult) else 0) > 0
        if won:
            task.status = "running"
            task.last_heartbeat_at = now
            task.updated_at = now
        return won


async def mark_subtask_completed(task: AIAgentTask, output_artifact_id: str = "") -> None:
    now = datetime.now()
    update_data: Dict[str, object] = {
        "status": "completed",
        "failure_reason": None,
        "updated_at": now,
        "last_heartbeat_at": now,
    }
    if output_artifact_id:
        update_data["output_artifact_id"] = output_artifact_id
        task.output_artifact_id = output_artifact_id
    await _patch_task(task.id, **update_data)
    task.status = "completed"
    task.failure_reason = None
    task.updated_at = now
    task.last_heartbeat_at = now
    await AIAgentTaskLog.add_log(task.id, "step_done", f"子任务完成 | output_artifact={output_artifact_id or '-'}")
    _drop_not_before_job(task.id)
    if task.root_task_id:
        await refresh_root_status(task.root_task_id)


async def mark_subtask_failed(task: AIAgentTask, reason: str) -> None:
    now = datetime.now()
    trimmed = reason[:4000]
    await _patch_task(task.id, status="failed", failure_reason=trimmed, updated_at=now)
    task.status = "failed"
    task.failure_reason = trimmed
    task.updated_at = now
    await AIAgentTaskLog.add_log(task.id, "step_failed", f"子任务失败：{reason[:400]}")
    _drop_not_before_job(task.id)
    if task.root_task_id:
        await refresh_root_status(task.root_task_id)


def _drop_not_before_job(subtask_id: str) -> None:
    """子任务进入终态 / 被重派时，把 not_before APScheduler job 摘掉——避免日后
    无效唤醒重复 kick。导入晚绑定避免与 recurring 模块循环依赖。"""
    try:
        from .recurring import unschedule_not_before_wakeup

        unschedule_not_before_wakeup(subtask_id)
    except Exception:
        pass


def _drop_subtask_recurring_job(subtask_id: str) -> None:
    """周期子任务模板终结（disarm / cancel / fail_task_tree）时摘除其 APScheduler job。

    与 ``_drop_not_before_job`` 同样的延迟导入策略避免循环依赖。
    """
    try:
        from .recurring import unschedule_subtask_template

        unschedule_subtask_template(subtask_id)
    except Exception:
        pass


# 根任务状态汇总


def is_leaf_root(root: AIAgentTask, children_count: int) -> bool:
    """根任务是否为"叶子根"——自身带 agent_profile 且没有子任务，被
    ``kanban_executor`` 直接派出执行。

    判定：``node_kind == "root"`` + ``agent_profile != ""`` + ``children_count == 0``。
    """
    return classify_task_node_role(root, children_count) == TaskNodeRole.LEAF_ROOT


async def refresh_root_status(root_task_id: str) -> Optional[str]:
    """根据子任务状态汇总刷新根任务 status；返回新状态。

    汇总规则：
    - 全部 completed / skipped → completed
    - 任一 waiting_approval → waiting_approval
    - 任一 pending / running → running（单子节点 paused 不自动升格为整树 paused）
    - 根任务被人工 paused / failed / cancelled 时不被覆盖
    - **叶子根**（``agent_profile`` 非空、无子任务）→ 状态由 ``_run_one_task_node``
      直接维护（pending → running → completed / failed），本函数不动它。
    """
    async with get_root_refresh_lock(root_task_id):
        root, children = await get_task_tree(root_task_id)
        if root is None:
            return None
        # 人工终结/暂停状态保留，不被汇总覆盖
        if root.status in ("failed", "cancelled", "paused"):
            return root.status
        # 叶子根的 status 由执行器直接维护，不在此处汇总
        if is_leaf_root(root, len(children)):
            return root.status

        effective_children = [
            c
            for c in children
            if not (is_recurring_subtask_template(c) and c.recurring_status == RecurringStatus.DISARMED)
            and not (c.template_subtask_id and c.status == "cancelled")
        ]
        statuses = [c.status for c in effective_children]
        has_armed_recurring = has_active_recurring_subtask(children)
        new_status: str
        if not children:
            new_status = root.status
        elif not statuses:
            new_status = "running" if has_armed_recurring else "completed"
        elif has_armed_recurring and any(s in ("pending", "running", "waiting_approval", "paused") for s in statuses):
            # 周期子任务模板存在且还有正在跑/等待的兄弟节点 → 保持 running
            # 注意：周期模板自身 status 永远是 pending，不计入"全 completed"判断。
            new_status = "running"
        elif all(s in ("completed", "skipped") for s in statuses):
            # 非周期子任务全完成 + 周期模板仍 armed → 任务持续运行中
            new_status = "running" if has_armed_recurring else "completed"
        elif any(s == "waiting_approval" for s in statuses):
            new_status = "waiting_approval"
        elif any(s in ("pending", "running") for s in statuses):
            new_status = "running"
        elif all(s == "failed" for s in statuses):
            # 全部子任务失败但主人格未明确终结时，仍保留为 running 让主人格决定
            # 是否 fail_task_tree——这条路径主要用于"全失败 + 长时间不处理"的告警源
            new_status = "running"
        else:
            new_status = root.status

        if new_status != root.status:
            await _patch_task(root.id, status=new_status, updated_at=datetime.now())
            await AIAgentTaskLog.add_log(root.id, "decision", f"根任务状态汇总：{root.status} -> {new_status}")
            if new_status in ("completed", "failed"):
                await _distill_root_terminal(root, children, new_status)
        return new_status


async def _distill_root_terminal(
    root: AIAgentTask,
    children: List[AIAgentTask],
    status: str,
) -> None:
    """根任务终态回流认知层：目标 + 结论摘要 → episode(+fact)，挂 artifact 溯源边。

    动机：能力代理产出的结论过去只在 artifact 表里、30 天 TTL 到期即删，记忆与知识库
    完全感知不到；用户一个月后追问「上次那个思路」只能靠会话碎片。这里只回流**结论**，
    整棵任务日志不回流（那是流水，不是认知）。失败只丢节点，不影响任务状态。
    """
    try:
        from gsuid_core.ai_core.planning.models import AIAgentArtifact
        from gsuid_core.ai_core.cognition.distill import distill_task_terminal

        artifacts = await AIAgentArtifact.list_for_root(root.id)
        conclusion = " / ".join(a.summary for a in artifacts if a.summary)[:400]
        if not conclusion:
            done = [c.display_name or c.goal for c in children if c.status == "completed"]
            conclusion = "；".join(done)[:400]
        await distill_task_terminal(
            root_task_id=root.id,
            goal=root.goal,
            status=status,
            conclusion=conclusion,
            scope_key=root.scope_key,
            # 属主必传：scope_key 是 group:{gid}，只按它过滤会让同群任何人
            # 都能从 search_cognition 召回别人的任务结论与产物摘要
            owner_user_id=root.owner_user_id or "",
            artifact_ids=[a.id for a in artifacts],
            as_of=datetime.now().strftime("%Y-%m-%d"),
        )
    except Exception as e:
        logger.debug(t("log.ai.cognition_distill_task_fail", task=root.id, e=e))


# 任务级状态操作：暂停 / 恢复 / 终止（webconsole 与主人格句柄都走这里）


@dataclass(frozen=True, slots=True)
class TreeStateActionResult:
    """整树暂停 / 恢复的结构化结果，供工具与控制台统一消费。"""

    ok: bool
    is_recurring: bool
    is_leaf: bool = False
    detail: str = ""


def _rearm_not_before_job(subtask_id: str, root_task_id: str, not_before: Optional[datetime], now: datetime) -> None:
    """恢复暂停子任务时，若延后时刻未到则重新挂回 APScheduler 单次唤醒。"""
    if not_before is None or not_before <= now:
        return
    from .recurring import schedule_not_before_wakeup

    schedule_not_before_wakeup(subtask_id, root_task_id, not_before)


async def _pause_tree_nodes_atomic(
    root_task_id: str,
    reason: str,
    armed_tpl_ids: List[str],
    now: datetime,
) -> None:
    """在单事务内落盘整树暂停：根与待跑普通节点置 paused，活跃周期模板置 PAUSED，在途周期实例置 cancelled。"""
    async with async_maker() as session:
        await session.execute(
            update(AIAgentTask)
            .where(col(AIAgentTask.id) == root_task_id)
            .values(
                status="paused",
                failure_reason=reason or "paused by owner",
                updated_at=now,
            )
        )
        if armed_tpl_ids:
            await session.execute(
                update(AIAgentTask)
                .where(col(AIAgentTask.id).in_(armed_tpl_ids))
                .values(
                    status="paused",
                    recurring_status=RecurringStatus.PAUSED,
                    updated_at=now,
                )
            )
        # 暂停时中断的周期克隆实例直接 cancelled，避免数小时后恢复整树时误补跑过期轮次
        await session.execute(
            update(AIAgentTask)
            .where(col(AIAgentTask.root_task_id) == root_task_id)
            .where(col(AIAgentTask.node_kind) == "subtask")
            .where(col(AIAgentTask.template_subtask_id).is_not(None))
            .where(col(AIAgentTask.status).in_(("pending", "running")))
            .values(status="cancelled", updated_at=now)
        )
        # 普通子节点与尚未首次 arm 的周期模板置 paused；已永久 disarmed 模板不触碰，防恢复误复活
        await session.execute(
            update(AIAgentTask)
            .where(col(AIAgentTask.root_task_id) == root_task_id)
            .where(col(AIAgentTask.node_kind) == "subtask")
            .where(col(AIAgentTask.template_subtask_id).is_(None))
            .where(
                (col(AIAgentTask.recurring_status).is_(None))
                | (col(AIAgentTask.recurring_status) != RecurringStatus.DISARMED)
            )
            .where(col(AIAgentTask.status).in_(("pending", "running")))
            .values(status="paused", updated_at=now)
        )
        await session.commit()


async def _resume_subtask_locked(
    child: AIAgentTask,
    root_task_id: str,
    siblings: List[AIAgentTask],
    now: datetime,
) -> Optional[str]:
    """在持根锁状态下恢复单个已暂停子节点，并按需重挂 not_before 与 PAUSED 周期模板。"""
    await _patch_task(child.id, status="pending", updated_at=now)
    child.status = "pending"
    _rearm_not_before_job(child.id, root_task_id, child.not_before, now)
    # 仅重挂 PAUSED 模板；早已永久 DISARMED 的模板绝不复活
    if not is_recurring_subtask_template(child) or child.recurring_status != RecurringStatus.PAUSED:
        return None
    if child.recurring_until is not None and child.recurring_until < now:
        await _patch_task(child.id, recurring_status=RecurringStatus.DISARMED, updated_at=now)
        child.recurring_status = RecurringStatus.DISARMED
        return f"子任务#{child.ordinal}已过期未重挂"
    if deps_satisfied_for(child, siblings):
        ok_sub, msg_sub = await arm_recurring_subtask(child, child.recurring_trigger or "")
        if ok_sub:
            child.recurring_status = RecurringStatus.ARMED
            return None
        child.recurring_status = RecurringStatus.DISARMED
        return msg_sub
    await _patch_task(child.id, recurring_status=RecurringStatus.NONE, updated_at=now)
    child.recurring_status = RecurringStatus.NONE
    return None


async def pause_task_tree(root_task_id: str, *, reason: str = "") -> TreeStateActionResult:
    """暂停整棵任务树：持根刷新锁完成状态校验、摘除定时/延后 job 与在途取消。"""
    async with get_root_refresh_lock(root_task_id):
        root, children = await get_task_tree(root_task_id)
        if root is None:
            return TreeStateActionResult(ok=False, is_recurring=False, detail="任务不存在")
        if root.status in ("completed", "failed", "cancelled"):
            return TreeStateActionResult(ok=False, is_recurring=False, detail=f"任务已处于终态 {root.status}")
        if root.status == "waiting_approval":
            return TreeStateActionResult(ok=False, is_recurring=False, detail="任务等待审批，不可直接暂停")

        now = datetime.now()
        if root.recurring_trigger:
            if root.recurring_status != RecurringStatus.ARMED:
                return TreeStateActionResult(ok=False, is_recurring=True, detail="周期模板未处于运行态")
            from .recurring import unschedule_template

            await _patch_task(
                root.id,
                status="paused",
                recurring_status=RecurringStatus.PAUSED,
                failure_reason=reason or "paused by owner",
                updated_at=now,
            )
            unschedule_template(root.id)
            await AIAgentTaskLog.add_log(root.id, "decision", f"周期模板已暂停：{reason or 'paused by owner'}")
            logger.info(t("log.ai.kanban_task_id_paused", task_id=root.id))
            return TreeStateActionResult(ok=True, is_recurring=True)

        can_pause = root.status in ("pending", "running") or (
            root.status == "paused" and has_active_recurring_subtask(children)
        )
        if not can_pause:
            return TreeStateActionResult(ok=False, is_recurring=False, detail=f"任务当前状态 {root.status} 不可暂停")

        has_recurring = any(
            is_recurring_subtask_template(c) and c.recurring_status != RecurringStatus.DISARMED for c in children
        )
        armed_tpl_ids = [
            child.id
            for child in children
            if is_recurring_subtask_template(child) and child.recurring_status == RecurringStatus.ARMED
        ]
        await _pause_tree_nodes_atomic(root.id, reason, armed_tpl_ids, now)
        for tpl_id in armed_tpl_ids:
            _drop_subtask_recurring_job(tpl_id)
            await AIAgentTaskLog.add_log(tpl_id, "decision", "周期子任务随整树暂停")
        for child in children:
            if child.not_before is not None and child.status in ("pending", "running"):
                _drop_not_before_job(child.id)

        from .kanban_executor import cancel_running_root

        cancel_running_root(root.id, clear_delivery=True)
        await AIAgentTaskLog.add_log(root.id, "decision", f"任务树已被暂停：{reason or 'paused by owner'}")
        logger.info(t("log.ai.kanban_task_id_paused", task_id=root.id))
        return TreeStateActionResult(ok=True, is_recurring=has_recurring)


async def resume_task_tree(root_task_id: str) -> TreeStateActionResult:
    """恢复整棵暂停任务树：持根刷新锁校验前置状态，重挂 PAUSED 周期与 not_before job。"""
    async with get_root_refresh_lock(root_task_id):
        root, children = await get_task_tree(root_task_id)
        if root is None:
            return TreeStateActionResult(ok=False, is_recurring=False, detail="任务不存在")
        if root.status in ("completed", "failed", "cancelled"):
            return TreeStateActionResult(
                ok=False,
                is_recurring=bool(root.recurring_trigger),
                detail=f"任务已处于终态 {root.status}，不可恢复",
            )
        if root.status == "waiting_approval":
            return TreeStateActionResult(
                ok=False,
                is_recurring=bool(root.recurring_trigger),
                detail="任务等待审批，需主人批准后才能继续",
            )

        now = datetime.now()
        if root.recurring_trigger:
            can_resume_tpl = (
                root.recurring_status in (RecurringStatus.PAUSED, RecurringStatus.DISARMED) or root.status == "paused"
            )
            if not can_resume_tpl:
                return TreeStateActionResult(ok=False, is_recurring=True, detail="周期模板已在运行中")
            if root.recurring_until is not None and root.recurring_until < now:
                return TreeStateActionResult(ok=False, is_recurring=True, detail="周期模板已过期，无法恢复")
            ok, msg = await arm_template(root, root.recurring_trigger)
            return TreeStateActionResult(ok=ok, is_recurring=True, detail="" if ok else msg)

        if root.status != "paused":
            return TreeStateActionResult(
                ok=False,
                is_recurring=any(
                    is_recurring_subtask_template(c) and c.recurring_status != RecurringStatus.DISARMED
                    for c in children
                ),
                detail=f"任务当前状态 {root.status} 不在已暂停状态",
            )

        leaf = is_leaf_root(root, len(children))
        await _patch_task(
            root.id,
            status="pending" if leaf else "running",
            failure_reason="",
            updated_at=now,
        )
        has_recurring = False
        rearm_notes: List[str] = []
        # 先恢复普通暂停节点并重挂未到期 not_before，避免周期模板依赖判定读到旧状态
        for child in children:
            if not is_recurring_subtask_template(child) and child.status == "paused":
                await _resume_subtask_locked(child, root.id, children, now)
        for child in children:
            if not is_recurring_subtask_template(child):
                continue
            if child.recurring_status != RecurringStatus.DISARMED:
                has_recurring = True
            if child.status != "paused":
                continue
            note = await _resume_subtask_locked(child, root.id, children, now)
            if note:
                rearm_notes.append(note)

        await AIAgentTaskLog.add_log(root.id, "decision", "任务树已被恢复")
        logger.info(t("log.ai.kanban_task_id_resumed", task_id=root.id))
        return TreeStateActionResult(ok=True, is_recurring=has_recurring, is_leaf=leaf, detail="；".join(rearm_notes))


async def pause_task(task_id: str) -> bool:
    """暂停一个任务（保留进度，可后续 ``resume_task`` 继续）。

    根节点透传至 ``pause_task_tree``；子节点持根锁暂停自身并摘除周期与 not_before job。
    """
    task = await AIAgentTask.get_by_id(task_id)
    if not task:
        return False
    if task.node_kind == "root":
        res = await pause_task_tree(task.id)
        return res.ok
    if not task.root_task_id:
        return False
    async with get_root_refresh_lock(task.root_task_id):
        fresh = await AIAgentTask.get_by_id(task_id)
        if fresh is None or fresh.status not in ("pending", "running"):
            return False
        root = await AIAgentTask.get_by_id(fresh.root_task_id) if fresh.root_task_id else None
        if root is None or root.status in ("failed", "cancelled", "completed"):
            return False
        # 已永久 disarmed 的周期模板不再改写成 paused，避免后续 resume 误复活
        if is_recurring_subtask_template(fresh) and fresh.recurring_status == RecurringStatus.DISARMED:
            return False
        now = datetime.now()
        if is_recurring_subtask_template(fresh) and fresh.recurring_status == RecurringStatus.ARMED:
            await _patch_task(
                task_id,
                status="paused",
                recurring_status=RecurringStatus.PAUSED,
                updated_at=now,
            )
            _drop_subtask_recurring_job(task_id)
        else:
            await _patch_task(task_id, status="paused", updated_at=now)
        if fresh.not_before is not None:
            _drop_not_before_job(task_id)
        from .kanban_executor import cancel_running_node

        cancel_running_node(task_id)
    await AIAgentTaskLog.add_log(task_id, "decision", "任务已被主人暂停")
    logger.info(t("log.ai.kanban_task_id_paused", task_id=task_id))
    return True


async def resume_task(task_id: str) -> bool:
    """恢复一个先前暂停的任务（整树已暂停/终结时拒绝单子节点恢复）。"""
    task = await AIAgentTask.get_by_id(task_id)
    if not task:
        return False
    if task.node_kind == "root":
        res = await resume_task_tree(task.id)
        return res.ok
    if not task.root_task_id:
        return False
    async with get_root_refresh_lock(task.root_task_id):
        fresh = await AIAgentTask.get_by_id(task_id)
        if fresh is None or fresh.status != "paused":
            return False
        root = await AIAgentTask.get_by_id(fresh.root_task_id) if fresh.root_task_id else None
        if root is None or root.status in ("paused", "failed", "cancelled", "completed"):
            return False
        siblings = (
            await _query_children(fresh.root_task_id)
            if fresh.root_task_id
            and is_recurring_subtask_template(fresh)
            and fresh.recurring_status == RecurringStatus.PAUSED
            else []
        )
        await _resume_subtask_locked(fresh, fresh.root_task_id, siblings, datetime.now())
    await AIAgentTaskLog.add_log(task_id, "decision", "任务已被主人恢复")
    logger.info(t("log.ai.kanban_task_id_resumed", task_id=task_id))
    return True


async def abort_task(task_id: str, reason: str) -> None:
    """终止单个任务（不级联）；未完成子任务的级联终结请走 ``fail_task_tree``。"""
    await _patch_task(task_id, status="cancelled", updated_at=datetime.now())
    await AIAgentTaskLog.add_log(task_id, "decision", f"任务终止：{reason}")
    _drop_not_before_job(task_id)
    _drop_subtask_recurring_job(task_id)
    logger.info(t("log.ai.kanban_task_id_terminated_reason", task_id=task_id, reason=reason))


# 失败处理：重派 / 审批 / 整树失败


async def respawn_child_task(
    task: AIAgentTask,
    *,
    new_description: Optional[str] = None,
    new_params: Optional[Dict[str, object]] = None,
    new_agent_profile: Optional[str] = None,
    respawn_limit: int = DEFAULT_RESPAWN_LIMIT,
) -> Tuple[bool, str]:
    """重派 failed/waiting_approval 任务，或热修改 running/paused/pending 任务。"""
    if task.node_kind == "root":
        children = await _query_children(task.id)
        if not is_leaf_root(task, len(children)):
            return False, "多步骤根任务不可直接重派，请指定具体子步骤（如 #sub2）"
    if task.status not in ("failed", "waiting_approval", "running", "paused", "pending"):
        return False, f"子任务当前状态 {task.status} 不可重派或修改"

    was_failed = task.status in ("failed", "waiting_approval")
    if was_failed and task.respawn_count >= respawn_limit:
        # 达上限后开中心票据。确认只认私聊确认码或审批中心。
        await request_subtask_approval(
            task,
            f"重派次数达上限 {respawn_limit}，需主人裁决是否继续重试。"
            f"最近失败原因：{(task.failure_reason or '（无记录）')[:300]}",
        )
        return False, f"重派次数达上限 {respawn_limit}，已转待审批"

    now = datetime.now()
    next_count = task.respawn_count + 1 if was_failed else task.respawn_count
    update_data: Dict[str, object] = {
        "status": "pending",
        "respawn_count": next_count,
        "failure_reason": None,
        "updated_at": now,
    }
    if new_description:
        update_data["goal"] = new_description[:2000]
        update_data["display_name"] = new_description[:64]
    if new_params is not None:
        update_data["params_override"] = new_params
    if new_agent_profile:
        update_data["agent_profile"] = new_agent_profile

    await _patch_task(task.id, **update_data)
    from .kanban_executor import cancel_running_node

    cancel_running_node(task.id)
    if task.root_task_id and task.root_task_id != task.id:
        root = await AIAgentTask.get_by_id(task.root_task_id)
        if root is not None and root.status in ("paused", "failed"):
            await _patch_task(root.id, status="running", failure_reason=None, updated_at=now)
    await AIAgentTaskLog.add_log(task.id, "decision", f"任务被修改/重派: {new_description or '（原描述）'}")
    # 重派之后旧的 not_before（如有）已经无效，摘掉避免到点又触发
    _drop_not_before_job(task.id)
    return True, "已更新并重新派发任务" if not was_failed else f"已重派子任务（第 {next_count} 次）"


async def request_subtask_approval(
    task: AIAgentTask,
    approval_prompt: str,
    *,
    dedupe_key: str = "",
    effect: str = "",
) -> None:
    """把子任务挂为 waiting_approval，并向统一审批中心提交一条 master 级请求。

    调用会话记当前 agent（capagent_…），群会话放进 payload，只给停机通知用。
    """
    await _patch_task(
        task.id,
        status="waiting_approval",
        failure_reason=approval_prompt[:4000],
        updated_at=datetime.now(),
    )
    await AIAgentTaskLog.add_log(task.id, "approval", f"请求审批：{approval_prompt[:400]}")
    from gsuid_core.ai_core import approval as approval_center
    from gsuid_core.ai_core.approval.center import ApprovalPayload
    from gsuid_core.ai_core.approval.models import current_caller_session_id

    caller = current_caller_session_id()
    payload: ApprovalPayload = {
        "task_id": task.id,
        "root_task_id": task.root_task_id or "",
        "agent_profile": task.agent_profile or "",
        "ws_bot_id": task.WS_BOT_ID or "",
    }
    existing = None
    if dedupe_key:
        existing = await approval_center.AIApprovalRequest.get_pending_by_dedupe(dedupe_key)
    if existing is None:
        existing_rows = await approval_center.AIApprovalRequest.list_pending(category="kanban_subtask", ref_key=task.id)
        existing = existing_rows[0] if existing_rows else None
    if existing is None:
        await approval_center.submit(
            category="kanban_subtask",
            title=f"任务#{task.ordinal}｜{task.display_name}：{approval_prompt[:400]}",
            audience="master",
            ref_key=task.id,
            operator_user_id=task.owner_user_id,
            operator_user_pm=task.user_pm,
            origin_session_id=caller,
            parent_session_id=task.session_id or "",
            dedupe_key=dedupe_key,
            effect=effect or approval_prompt[:200],
            payload=payload,
            bot_id=task.bot_id,
            bot_self_id=task.bot_self_id,
            user_type=task.user_type,
            group_id=task.group_id,
        )
    else:
        approval_center.note_submit_reused(existing.request_id)
    if task.root_task_id:
        await refresh_root_status(task.root_task_id)


async def approve_subtask(task: AIAgentTask, approved: bool, note: str = "") -> Tuple[bool, str]:
    """主人格 / 主人对一个 waiting_approval 子任务的审批结果落库。"""
    if task.status != "waiting_approval":
        return False, f"子任务状态 {task.status} 不在待审批"
    now = datetime.now()
    if approved:
        await _patch_task(task.id, status="pending", failure_reason=None, updated_at=now)
        task.failure_reason = None
        log_msg, reply = f"主人批准：{note}", "已批准，子任务进入 pending 等待调度"
    else:
        await _patch_task(task.id, status="failed", failure_reason=f"主人拒绝：{note}"[:4000], updated_at=now)
        log_msg, reply = f"主人拒绝：{note}", "已拒绝，子任务标记 failed"
    await AIAgentTaskLog.add_log(task.id, "approval", log_msg)
    if task.root_task_id:
        await refresh_root_status(task.root_task_id)
    return True, reply


async def fail_task_tree(root_task_id: str, reason: str) -> bool:
    """明确终结整棵任务树：持根刷新锁将根与未完成子任务级联 failed，并取消在途协程。"""
    async with get_root_refresh_lock(root_task_id):
        root, children = await get_task_tree(root_task_id)
        if root is None:
            return False
        now = datetime.now()
        root_update: Dict[str, object] = {
            "status": "failed",
            "failure_reason": reason[:4000],
            "updated_at": now,
        }
        if root.recurring_trigger and root.recurring_status in (RecurringStatus.ARMED, RecurringStatus.PAUSED):
            root_update["recurring_status"] = RecurringStatus.DISARMED
            from .recurring import unschedule_template

            unschedule_template(root.id)
        await _patch_task(root.id, **root_update)
        from .kanban_executor import cancel_running_root

        cancel_running_root(root.id, clear_delivery=True)
        cascaded = 0
        for c in children:
            live_tpl = is_recurring_subtask_template(c) and c.recurring_status in (
                RecurringStatus.ARMED,
                RecurringStatus.PAUSED,
            )
            if c.status in ("completed", "skipped", "failed", "cancelled"):
                if live_tpl:
                    await _patch_task(c.id, recurring_status=RecurringStatus.DISARMED)
                    _drop_subtask_recurring_job(c.id)
                continue
            child_update: Dict[str, object] = {
                "status": "failed",
                "failure_reason": f"根任务被终结：{reason}"[:4000],
                "updated_at": now,
            }
            if live_tpl:
                child_update["recurring_status"] = RecurringStatus.DISARMED
            await _patch_task(c.id, **child_update)
            cascaded += 1
            _drop_not_before_job(c.id)
            if is_recurring_subtask_template(c):
                _drop_subtask_recurring_job(c.id)
    await AIAgentTaskLog.add_log(root.id, "decision", f"整棵任务树被终结：{reason} | 级联失败 {cascaded} 子任务")
    logger.info(t("log.ai.kanban_entire_tree_root_task", root_task_id=root_task_id, cascaded=cascaded))
    return True


# 同步删单个 artifact：async 侧只能经 asyncio.to_thread 调它，越界/异常一律静默跳过
def _unlink_artifact_file(raw_path: str, artifact_root: Path) -> bool:
    try:
        root = artifact_root.resolve()
        p = Path(raw_path).resolve()
        if p.is_relative_to(root) and p.exists() and p.is_file():
            p.unlink()
            return True
    except OSError:
        pass
    return False


async def hard_delete_task_tree(
    task_id: str,
    *,
    delete_files: bool = True,
    include_instances: bool = False,
) -> Tuple[bool, str, Dict[str, Any]]:
    """硬删除指定任务所在的整棵 Kanban 树及关联内容。

    与 ``fail_task_tree`` 的软终结不同，本函数会直接删除数据库行：
    ``AIAgentTask`` / ``AIAgentTaskLog`` / ``AIAgentArtifact``。当
    ``delete_files=True`` 时，还会删除 ``data/ai_core/artifacts/<root_id>/``
    下的 workspace / artifact payload 文件。

    如果传入子任务 id，会解析到它所属的根任务，并删除整棵树，避免留下断裂的
    依赖边。周期模板会先从 APScheduler 摘除；``include_instances=True`` 时，
    会同时删除该模板已克隆出的历史实例树。
    """
    task = await AIAgentTask.get_by_id(task_id)
    if task is None:
        return False, "任务不存在", {}

    root_id = task.id if task.node_kind == "root" else task.root_task_id
    if not root_id:
        return False, "任务缺少 root_task_id，无法安全硬删除", {}

    root = task if task.id == root_id and task.node_kind == "root" else await AIAgentTask.get_by_id(root_id)
    if root is None:
        return False, "根任务不存在，无法安全硬删除", {}

    roots: List[AIAgentTask] = [root]
    if include_instances:
        async with async_maker() as session:
            result = await session.execute(
                select(AIAgentTask)
                .where(col(AIAgentTask.node_kind) == "root")
                .where(col(AIAgentTask.template_root_id) == root.id)
            )
            roots.extend(list(result.scalars().all()))

    root_ids = list(dict.fromkeys(r.id for r in roots))

    stats: Dict[str, Any] = {
        "requested_task_id": task_id,
        "root_task_id": root.id,
        "root_task_ids": root_ids,
        **{k: 0 for k in _DELETE_STAT_KEYS},
    }

    try:
        from .recurring import unschedule_template

        for r in roots:
            if r.recurring_trigger or r.recurring_status:
                if unschedule_template(r.id):
                    stats["unscheduled_jobs"] += 1
    except Exception as e:
        logger.warning(t("log.ai.kanban_remove_recurring_job_hard", task_id=task_id, e=e))

    # 删除前把所有子任务的 not_before + 周期子任务 APScheduler job 也摘掉
    try:
        from .recurring import unschedule_subtask_template, unschedule_not_before_wakeup

        async with async_maker() as session:
            sub_result = await session.execute(
                select(AIAgentTask.id)
                .where(col(AIAgentTask.node_kind) == "subtask")
                .where(col(AIAgentTask.root_task_id).in_(root_ids))
            )
            for sub_id in sub_result.scalars().all():
                unschedule_not_before_wakeup(sub_id)
                unschedule_subtask_template(sub_id)
    except Exception as e:
        logger.warning(
            t(
                "log.ai.kanban_remove_subtask_recurring_fail",
                task_id=task_id,
                e=e,
            )
        )

    all_task_ids: List[str] = []
    artifact_paths: List[str] = []
    async with async_maker() as session:
        task_result = await session.execute(
            select(AIAgentTask.id).where(
                (col(AIAgentTask.id).in_(root_ids)) | (col(AIAgentTask.root_task_id).in_(root_ids))
            )
        )
        all_task_ids = list(task_result.scalars().all())
        if not all_task_ids:
            return False, "未找到需要删除的任务节点", stats

        artifact_result = await session.execute(
            select(AIAgentArtifact).where(col(AIAgentArtifact.root_task_id).in_(root_ids))
        )
        artifacts = list(artifact_result.scalars().all())
        artifact_paths = [a.payload_path for a in artifacts if a.payload_path]
        stats["artifacts_deleted"] = len(artifacts)

        log_count_result = await session.execute(
            select(AIAgentTaskLog.id).where(col(AIAgentTaskLog.task_id).in_(all_task_ids))
        )
        stats["logs_deleted"] = len(list(log_count_result.scalars().all()))
        stats["tasks_deleted"] = len(all_task_ids)

        await session.execute(delete(AIAgentArtifact).where(col(AIAgentArtifact.root_task_id).in_(root_ids)))
        await session.execute(delete(AIAgentTaskLog).where(col(AIAgentTaskLog.task_id).in_(all_task_ids)))
        await session.execute(delete(AIAgentTask).where(col(AIAgentTask.id).in_(all_task_ids)))
        await session.commit()

    # FileOS 级联：按 root 删 SQL/payload，并清理 Qdrant 悬空点与 FTS 侧库
    try:
        from .outputs_fts import sync_delete_docs
        from .tool_output_store import AIToolOutputRecord, delete_tool_output_index

        if artifacts:
            await sync_delete_docs("artifact", [a.id for a in artifacts])
        _n_fileos, _paths_fileos, fileos_ids = await AIToolOutputRecord.delete_by_root_task_ids(root_ids)
        stats["fileos_deleted"] = _n_fileos
        if fileos_ids:
            await delete_tool_output_index(fileos_ids)
            await sync_delete_docs("tool_output", fileos_ids)
    except Exception as e:
        logger.warning(t("log.ai.kanban_hard_delete_task_files", task_id=task_id, e=e))

    if delete_files:
        try:
            from .workspace import ARTIFACT_ROOT

            artifact_root = ARTIFACT_ROOT.resolve()
            for raw_path in artifact_paths:
                if await asyncio.to_thread(_unlink_artifact_file, raw_path, artifact_root):
                    stats["files_deleted"] += 1
            for rid in root_ids:
                if not rid or "/" in rid or "\\" in rid:
                    continue
                try:
                    root_dir = (ARTIFACT_ROOT / rid).resolve()
                    if (
                        root_dir != artifact_root
                        and root_dir.is_relative_to(artifact_root)
                        and root_dir.exists()
                        and root_dir.is_dir()
                    ):
                        shutil.rmtree(root_dir, ignore_errors=True)
                        stats["dirs_deleted"] += 1
                except OSError:
                    pass
        except Exception as e:
            logger.warning(t("log.ai.kanban_hard_delete_task_files", task_id=task_id, e=e))

    for tid in all_task_ids:
        _TASK_NODE_LOCKS.pop(tid, None)
    for rid in root_ids:
        _ROOT_REFRESH_LOCKS.pop(rid, None)

    logger.info(
        t("log.ai.kanban_hard_deleted_task_tree"),
        root.id,
        task_id,
        stats["tasks_deleted"],
        stats["logs_deleted"],
        stats["artifacts_deleted"],
        stats["dirs_deleted"],
    )
    return True, "ok", stats


async def bulk_delete_task_trees(
    *,
    scope_key: Optional[str] = None,
    bot_id: Optional[str] = None,
    group_id: Optional[str] = None,
    owner_user_id: Optional[str] = None,
    status: Optional[str] = None,
    trigger_source: Optional[str] = None,
    delete_files: bool = True,
    include_instances: bool = False,
) -> Tuple[int, int, Dict[str, Any]]:
    """批量删除符合条件的 Kanban 任务树。

    先通过 ``list_root_tasks`` 筛选出目标根任务，再逐棵调用
    ``hard_delete_task_tree`` 进行硬删除。返回汇总统计。

    Returns:
        (deleted_count, failed_count, stats_dict)
    """
    roots = await list_root_tasks(
        scope_key=scope_key,
        bot_id=bot_id,
        group_id=group_id,
        owner_user_id=owner_user_id,
        status=status,
        trigger_source=trigger_source,
    )
    deleted = 0
    failed = 0
    total_stats: Dict[str, Any] = {
        **{k: 0 for k in _DELETE_STAT_KEYS},
        "root_ids": [],
        "failed_root_ids": [],
    }

    for root in roots:
        ok, _msg, stats = await hard_delete_task_tree(
            root.id,
            delete_files=delete_files,
            include_instances=include_instances,
        )
        if ok:
            deleted += 1
            for key in _DELETE_STAT_KEYS:
                if key in stats:
                    total_stats[key] += stats[key]
            total_stats["root_ids"].append(root.id)
        else:
            failed += 1
            total_stats["failed_root_ids"].append(root.id)

    logger.info(
        t("log.ai.kanban_batch_deletion_matched_fail"),
        len(roots),
        deleted,
        failed,
        total_stats["tasks_deleted"],
        total_stats["logs_deleted"],
        total_stats["artifacts_deleted"],
        total_stats["dirs_deleted"],
    )
    return deleted, failed, total_stats


# 崩溃恢复


async def recover_zombie_subtasks(stale_minutes: int = 15) -> int:
    """启动时把因进程崩溃滞留在 ``running`` 的子任务**和叶子根**复活为 ``pending``。

    依据 ``last_heartbeat_at`` 判定僵尸——超过 ``stale_minutes`` 视为无心跳。
    重置 + 写日志后由 startup 末尾对 ``running`` / ``pending`` 根任务统一发一次
    ``kick_root``，重新走调度。叶子根（``node_kind=="root"`` + ``agent_profile``
    非空）和普通子任务一样可能崩溃在 running 状态，需要同样的复活路径。

    返回处理的任务数量（子任务 + 叶子根合计）。

    注意：周期子任务模板 (recurring_status='armed') 自身永远停留在 pending，不会
    进入 running——因此它们不会被本函数误判为僵尸；执行实例子任务（fire 出来的）
    跟普通子任务一样跟着复活。
    """
    cutoff = datetime.now() - timedelta(minutes=stale_minutes)
    async with async_maker() as session:
        stmt = (
            select(AIAgentTask)
            .where(col(AIAgentTask.status) == "running")
            .where((col(AIAgentTask.last_heartbeat_at).is_(None)) | (col(AIAgentTask.last_heartbeat_at) < cutoff))
            .where(
                (col(AIAgentTask.node_kind) == "subtask")
                | ((col(AIAgentTask.node_kind) == "root") & (col(AIAgentTask.agent_profile) != ""))
            )
        )
        result = await session.execute(stmt)
        zombies = list(result.scalars().all())
        if not zombies:
            return 0
        now = datetime.now()
        for z in zombies:
            await session.execute(
                update(AIAgentTask)
                .where(col(AIAgentTask.id) == z.id)
                .where(col(AIAgentTask.status) == "running")
                .values(status="pending", updated_at=now)
            )
        await session.commit()
    # 日志走 AIAgentTaskLog.add_log（自带 @with_session classmethod），出 session 外写
    for z in zombies:
        kind_label = "叶子根" if z.node_kind == "root" else "子任务"
        await AIAgentTaskLog.add_log(
            z.id,
            "decision",
            f"崩溃恢复：running {kind_label}已重置为 pending（心跳超时）",
        )
    logger.info(t("log.ai.kanban_crash_recovery_revived", p0=len(zombies)))
    return len(zombies)


async def get_task_status(task_id: str) -> Optional[str]:
    """按任务 ID 查询当前状态字符串（任务不存在时返回 None），免除插件直引底层 ORM。"""
    tid = task_id.strip()
    if not tid:
        return None
    task = await AIAgentTask.get_by_id(tid)
    return task.status if task is not None else None


# 查询辅助：列出全部根任务（看板视图）


async def list_root_tasks(
    *,
    scope_key: Optional[str] = None,
    bot_id: Optional[str] = None,
    group_id: Optional[str] = None,
    owner_user_id: Optional[str] = None,
    status: Optional[str] = None,
    trigger_source: Optional[str] = None,
) -> List[AIAgentTask]:
    stmt = (
        select(AIAgentTask)
        .where(
            *AIAgentTask.root_filter_clauses(
                scope_key=scope_key,
                bot_id=bot_id,
                group_id=group_id,
                owner_user_id=owner_user_id,
                status=status,
                trigger_source=trigger_source,
            )
        )
        .order_by(col(AIAgentTask.updated_at).desc())
    )
    async with async_maker() as session:
        result = await session.execute(stmt)
        return list(result.scalars().all())
