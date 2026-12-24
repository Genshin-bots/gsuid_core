"""Agent Mesh Kanban · 数据模型

两张表共同承载一棵"可持久化、可并发推进"的多代理任务树：

- ``AIAgentTask``     : 任务节点表——根任务 + N 子任务节点，靠 ``node_kind``
  区分；状态 / 归属 / 依赖关系 / 失败原因 / 工作区策略全部在此。
- ``AIAgentTaskLog``  : 任务事件日志表——崩溃恢复 / 审批轨迹 / 越界告警的
  幂等依据；前端审计窗口也走这里。
- ``AIAgentArtifact`` : 任务节点产出登记表——上游 ``artifact_put`` 写 inline /
  落盘，下游被调度时由 executor 注入提示词。

UUID 主键，不复用 BaseIDModel 的自增 int 主键，因此通过下方 ``_PlanCRUD``
混入提供通用增改方法。
"""

import uuid
import asyncio
from enum import StrEnum
from typing import Dict, List, Optional, Sequence, TypedDict
from pathlib import Path
from datetime import datetime

from sqlmodel import Field, SQLModel, col, select, update
from sqlalchemy import Text, Index, Column, or_, and_, func
from sqlalchemy.orm import defer
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.dialects.postgresql import JSON

from gsuid_core.i18n import t
from gsuid_core.utils.database.base_models import escape_like, with_session, _mapped_column, with_read_session


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TaskNodeKind(StrEnum):
    ROOT = "root"
    SUBTASK = "subtask"


class RecurringStatus(StrEnum):
    NONE = ""
    ARMED = "armed"
    PAUSED = "paused"
    DISARMED = "disarmed"


class KanbanColumn(StrEnum):
    TARGET = "target"
    PROGRESS = "progress"
    DONE = "Done"
    BLOCKED = "Blocked"
    FAILED = "failed"


class TaskNodeRole(StrEnum):
    AGGREGATE_ROOT = "aggregate_root"
    LEAF_ROOT = "leaf_root"
    RECURRING_ROOT_TEMPLATE = "recurring_root_template"
    RECURRING_SUBTASK_TEMPLATE = "recurring_subtask_template"
    EXECUTABLE_SUBTASK = "executable_subtask"


# 任务状态：``waiting_approval`` 用于把"审批挂起"与"主人手动暂停"区分开， 避免同一个 paused 同时表示两种语义
TASK_STATUSES = (
    TaskStatus.PENDING.value,
    TaskStatus.RUNNING.value,
    TaskStatus.PAUSED.value,
    TaskStatus.WAITING_APPROVAL.value,
    TaskStatus.COMPLETED.value,
    TaskStatus.SKIPPED.value,
    TaskStatus.FAILED.value,
    TaskStatus.CANCELLED.value,
)
# 任务节点类型：根任务 / 子任务
NODE_KINDS = (TaskNodeKind.ROOT.value, TaskNodeKind.SUBTASK.value)
# 失败处理策略：默认通知主人格定夺，不自动级联整树失败
FAILURE_POLICIES = ("notify_persona", "auto_abort")
# 工作区策略：默认仅允许操作 Artifact Workspace 内文件
WORKSPACE_POLICIES = ("artifact_only", "unrestricted")
# 看板列与任务状态映射
KANBAN_COLUMNS = (
    KanbanColumn.TARGET.value,
    KanbanColumn.PROGRESS.value,
    KanbanColumn.DONE.value,
    KanbanColumn.BLOCKED.value,
    KanbanColumn.FAILED.value,
)


def _uuid() -> str:
    return str(uuid.uuid4())


# 同步删落盘 payload 并尝试清空目录壳：async 侧只能经 asyncio.to_thread 调它
def _purge_artifact_payload(payload_path: str) -> None:
    payload_file = Path(payload_path)
    if payload_file.exists():
        payload_file.unlink(missing_ok=True)
    # 仅清空目录壳（workspace 内还有其它代理产物 / 未过期 artifact 时不删）
    parent = payload_file.parent
    try:
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass


class _PlanCRUD:
    """Kanban 表共用的通用增改方法（UUID 主键，故不复用 BaseIDModel）。"""

    @classmethod
    @with_session
    async def update_data_by_data(
        cls,
        session: AsyncSession,
        select_data: dict,
        update_data: dict,
    ) -> int:
        """按 select_data 条件更新 update_data 字段。"""
        stmt = update(cls)  # type: ignore[arg-type]
        for k, v in select_data.items():
            stmt = stmt.where(col(getattr(cls, k)) == v)
        await session.execute(stmt.values(**update_data))
        return 0

    @classmethod
    @with_session
    async def batch_insert_data(cls, session: AsyncSession, rows: list) -> None:
        """批量插入若干 ORM 行。"""
        if rows:
            session.add_all(rows)


class AIAgentTask(_PlanCRUD, SQLModel, table=True):
    """Kanban 任务节点表。表名自动推导为 ``aiagenttask``。

    根任务（``node_kind="root"``）与子任务（``node_kind="subtask"``）共表，
    通过 ``parent_task_id`` / ``root_task_id`` 建立树形结构；子任务靠
    ``dependency_task_ids`` 建立兄弟依赖边。
    """

    id: str = Field(default_factory=_uuid, primary_key=True, max_length=36)
    # 用户可见的短序号（按 owner 递增，非主键，可变）——给 LLM / 用户的句柄
    ordinal: int = Field(default=0, index=True)
    goal: str = Field(sa_column=Column(Text, nullable=False))
    display_name: str = Field(default="", max_length=128)
    task_alias: Optional[str] = Field(default=None, max_length=128)
    status: str = Field(default="pending", index=True, max_length=16)

    # 归属与作用域
    scope_key: str = Field(default="", index=True, max_length=128)
    owner_user_id: str = Field(default="", index=True, max_length=64)
    persona_name: Optional[str] = Field(default=None, max_length=64)
    # 由哪类能力代理推进本节点（capability_agents 的 profile_id）。
    # 根任务不分配画像（只负责状态聚合）；子任务必须分配。
    agent_profile: str = Field(default="", max_length=64)

    # 重建 Event 所需的上下文
    bot_id: str = Field(default="", max_length=64)
    bot_self_id: str = Field(default="", max_length=64)
    group_id: Optional[str] = Field(default=None, max_length=64)
    user_type: str = Field(default="direct", max_length=16)
    WS_BOT_ID: Optional[str] = Field(default=None, max_length=64)
    session_id: str = Field(default="", max_length=256)
    # 派活时的用户权限等级（与 Event.user_pm 对齐，越小权限越高，0=主人）。
    # 必须随任务持久化：Kanban 执行体由 _build_event 重建 Event 后，pm 门控工具
    user_pm: int = Field(default=6)

    # 触发来源审计（创建时固化；历史任务为空，绝不回填猜测）
    # source: chat / autonomy / proactive / scheduled_task / subagent / kanban / webconsole / recurring / other
    trigger_source: str = Field(default="", max_length=32)
    trigger_actor: str = Field(default="", max_length=128)
    trigger_ref: str = Field(default="", max_length=128)

    # 授权播报白名单（群号 / 用户号列表）；空表示仅回送 owner
    broadcast_targets: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    # 复盘累积区（任务树终结后由调用方追加）
    review_notes: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))

    # 根任务的兜底心跳间隔（秒）；默认 0 = 不挂任何定时器。
    # 当前 Kanban 调度入口完全由 ``kick_root`` 驱动；该字段仅保留给 webconsole
    interval_seconds: int = Field(default=0)

    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    # 心跳时间，崩溃恢复判定僵尸任务的依据（``recover_zombie_subtasks``）
    last_heartbeat_at: Optional[datetime] = Field(default=None)

    # Kanban 任务树字段
    # 根任务：parent_task_id=None / root_task_id=自身 id / node_kind="root"

    parent_task_id: Optional[str] = Field(default=None, index=True, max_length=36)
    root_task_id: str = Field(default="", index=True, max_length=36)
    node_kind: str = Field(default="root", index=True, max_length=16)
    # 当前子任务依赖的兄弟子任务 id 列表；为空表示无前置依赖
    dependency_task_ids: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    # 最近一次失败原因（自然语言），给主人格做 respawn / fail / 审批决策的依据
    failure_reason: Optional[str] = Field(default=None, sa_column=Column(Text))
    # 已被主人格重派次数；达到上限（默认 3）后强制走 waiting_approval
    respawn_count: int = Field(default=0)
    # 主人格 / 审批后修正的参数；调度时拼进任务文本
    params_override: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    # 上游产出的 artifact id 列表；调度时由 executor 注入到任务提示词
    input_artifact_ids: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    # 本节点最终输出的主 artifact id；为空表示尚未交付
    output_artifact_id: Optional[str] = Field(default=None, max_length=36)
    # 失败策略：notify_persona（默认） 或 auto_abort
    failure_policy: str = Field(default="notify_persona", max_length=32)
    # 工作区策略：artifact_only（默认） 或 unrestricted
    workspace_policy: str = Field(default="artifact_only", max_length=32)
    # 子任务级别"最早可执行时间"——绝对时间。
    # 到点后下一次 ``kick_root``
    not_before: Optional[datetime] = Field(default=None)

    # 周期触发字段
    # 必须拆"三棵树"的笨拙折中。
    recurring_trigger: Optional[str] = Field(default=None, max_length=128)
    # 周期任务的失效时间；为空表示永远生效，直到主人手动 disarm。
    recurring_until: Optional[datetime] = Field(default=None)
    # template_root_id：指向"模板根任务"。模板自身值=None；克隆出的实例值=模板根 id。
    # 仅根任务级周期使用；子任务级周期走 template_subtask_id。
    template_root_id: Optional[str] = Field(default=None, max_length=36, index=True)
    # template_subtask_id：与 template_root_id 对称——指向"模板子任务"。
    # 模板子任务 (recurring_trigger 非空 + node_kind="subtask") 自身值=None；
    template_subtask_id: Optional[str] = Field(default=None, max_length=36, index=True)
    # 周期状态：armed=已挂上 APScheduler；paused=人工暂停可恢复；disarmed=永久停用/到期；
    # 空=非周期任务或尚未首次 arm。执行实例子任务此字段保持空。
    recurring_status: str = Field(default="", max_length=16)
    # 模板被开火的次数（每次克隆 +1，用于做"最多触发 N 次"上限）
    fire_count: int = Field(default=0)

    @classmethod
    @with_session
    async def create_task(
        cls,
        session: AsyncSession,
        goal: str,
        owner_user_id: str,
        scope_key: str,
        bot_id: str,
        **kwargs,
    ) -> "AIAgentTask":
        """创建任务节点，并自动分配 owner 维度的短序号 ``ordinal``。"""
        result = await session.execute(
            select(AIAgentTask.ordinal)
            .where(col(AIAgentTask.owner_user_id) == owner_user_id)
            .order_by(col(AIAgentTask.ordinal).desc())
            .limit(1)
        )
        last_ordinal = result.scalar_one_or_none() or 0
        task = cls(
            goal=goal,
            owner_user_id=owner_user_id,
            scope_key=scope_key,
            bot_id=bot_id,
            ordinal=last_ordinal + 1,
            display_name=kwargs.pop("display_name", "") or goal[:32],
            **kwargs,
        )
        session.add(task)
        return task

    @classmethod
    @with_read_session
    async def get_by_id(cls, session: AsyncSession, task_id: str) -> Optional["AIAgentTask"]:
        result = await session.execute(select(cls).where(col(cls.id) == task_id))
        return result.scalar_one_or_none()

    @classmethod
    @with_read_session
    async def get_root_by_ordinal(
        cls,
        session: AsyncSession,
        ordinal: int,
        *,
        owner_user_id: str = "",
        session_id: str = "",
    ) -> Optional["AIAgentTask"]:
        stmt = select(cls).where(col(cls.node_kind) == "root", col(cls.ordinal) == ordinal)
        if owner_user_id:
            stmt = stmt.where(col(cls.owner_user_id) == owner_user_id)
        elif session_id:
            stmt = stmt.where(col(cls.session_id) == session_id)
        else:
            return None
        stmt = stmt.order_by(col(cls.updated_at).desc()).limit(1)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    @classmethod
    @with_read_session
    async def list_for_owner(
        cls,
        session: AsyncSession,
        owner_user_id: str,
        only_active: bool = False,
        root_only: bool = True,
    ) -> List["AIAgentTask"]:
        """按 owner 倒序列出任务。

        Args:
            only_active: 仅含未结束状态（pending / running / paused / waiting_approval）。
            root_only: 仅含根任务（默认）——避免 Kanban 子任务被当成顶层任务展示。
        """
        stmt = select(cls).where(col(cls.owner_user_id) == owner_user_id)
        if root_only:
            stmt = stmt.where(col(cls.node_kind) == "root")
        if only_active:
            stmt = stmt.where(col(cls.status).in_(("pending", "running", "paused", "waiting_approval")))
        stmt = stmt.order_by(col(cls.updated_at).desc())
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_read_session
    async def list_by_status(cls, session: AsyncSession, *statuses: str) -> List["AIAgentTask"]:
        result = await session.execute(select(cls).where(col(cls.status).in_(statuses)))
        return list(result.scalars().all())

    @classmethod
    @with_read_session
    async def child_status_counts(
        cls,
        session: AsyncSession,
        root_ids: Sequence[str],
    ) -> Dict[str, Dict[str, int]]:
        """各根任务下子节点按状态计数。没有子节点的根不出现在结果里。"""
        if not root_ids:
            return {}
        stmt = (
            select(col(cls.root_task_id), col(cls.status), func.count())
            .where(col(cls.root_task_id).in_(list(root_ids)), col(cls.node_kind) != "root")
            .group_by(col(cls.root_task_id), col(cls.status))
        )
        result = await session.execute(stmt)
        counts: Dict[str, Dict[str, int]] = {}
        for root_id, status, n in result.all():
            bucket = counts[root_id] if root_id in counts else {}
            bucket[status] = n
            counts[root_id] = bucket
        return counts

    @classmethod
    @with_read_session
    async def list_recurring_triggers_for_roots(
        cls,
        session: AsyncSession,
        root_ids: Sequence[str],
    ) -> Dict[str, List[tuple[str, str]]]:
        """批量查询根任务下的周期子任务模板（root_id -> [(trigger, recurring_status)]）。"""
        ids = [rid for rid in root_ids if rid]
        if not ids:
            return {}
        stmt = (
            select(
                col(cls.root_task_id),
                col(cls.recurring_trigger),
                col(cls.recurring_status),
            )
            .where(col(cls.node_kind) == "subtask")
            .where(col(cls.root_task_id).in_(ids))
            .where(col(cls.recurring_trigger).is_not(None))
            .where(col(cls.template_subtask_id).is_(None))
            .order_by(col(cls.created_at).asc())
        )
        rows = (await session.execute(stmt)).all()
        grouped: Dict[str, List[tuple[str, str]]] = {}
        for rid, trig, status in rows:
            if isinstance(rid, str) and isinstance(trig, str) and trig:
                st = status if isinstance(status, str) else ""
                grouped.setdefault(rid, []).append((trig, st))
        return grouped

    @classmethod
    def root_filter_clauses(
        cls,
        *,
        scope_key: Optional[str] = None,
        bot_id: Optional[str] = None,
        group_id: Optional[str] = None,
        owner_user_id: Optional[str] = None,
        status: Optional[str] = None,
        trigger_source: Optional[str] = None,
    ) -> List[ColumnElement[bool]]:
        """看板 / 批量删除共用的根任务筛选。空字符串与 None 都不约束该列。"""
        clauses: List[ColumnElement[bool]] = [col(cls.node_kind) == "root"]
        if scope_key:
            clauses.append(col(cls.scope_key) == scope_key)
        if bot_id:
            clauses.append(col(cls.bot_id) == bot_id)
        if group_id:
            clauses.append(col(cls.group_id) == group_id)
        if owner_user_id:
            clauses.append(col(cls.owner_user_id) == owner_user_id)
        if status:
            clauses.append(col(cls.status) == status)
        if trigger_source:
            clauses.append(col(cls.trigger_source) == trigger_source)
        return clauses

    @classmethod
    @with_read_session
    async def load_board_nodes(
        cls,
        session: AsyncSession,
        *,
        scope_key: Optional[str] = None,
        bot_id: Optional[str] = None,
        group_id: Optional[str] = None,
        owner_user_id: Optional[str] = None,
        status: Optional[str] = None,
        trigger_source: Optional[str] = None,
        include_children: bool = True,
    ) -> tuple[Sequence["AIAgentTask"], Dict[str, List["AIAgentTask"]]]:
        """一次读出看板的根任务和子任务。筛选只作用在根任务上。

        按根循环 ``get_task_tree`` 会逐次占用写闸门，根任务上千时要几十秒。
        """

        def clauses() -> List[ColumnElement[bool]]:
            return cls.root_filter_clauses(
                scope_key=scope_key,
                bot_id=bot_id,
                group_id=group_id,
                owner_user_id=owner_user_id,
                status=status,
                trigger_source=trigger_source,
            )

        root_result = await session.execute(select(cls).where(*clauses()).order_by(col(cls.updated_at).desc()))
        roots = list(root_result.scalars().all())
        grouped: Dict[str, List[AIAgentTask]] = {}
        if not include_children or not roots:
            return roots, grouped
        child_stmt = (
            select(cls)
            .where(col(cls.node_kind) == "subtask")
            .where(col(cls.root_task_id).in_(select(cls.id).where(*clauses())))
            .order_by(col(cls.created_at).asc())
        )
        child_result = await session.execute(child_stmt)
        for child in child_result.scalars().all():
            grouped.setdefault(child.root_task_id, []).append(child)
        return roots, grouped


def classify_task_node_role(task: AIAgentTask, children_count: int = 0) -> TaskNodeRole:
    """识别 AIAgentTask 节点在 Kanban 树中的显式角色。"""
    if task.node_kind == TaskNodeKind.ROOT:
        if task.recurring_trigger and not task.template_root_id:
            return TaskNodeRole.RECURRING_ROOT_TEMPLATE
        if task.agent_profile and children_count == 0:
            return TaskNodeRole.LEAF_ROOT
        return TaskNodeRole.AGGREGATE_ROOT
    if task.node_kind == TaskNodeKind.SUBTASK and task.recurring_trigger and not task.template_subtask_id:
        return TaskNodeRole.RECURRING_SUBTASK_TEMPLATE
    return TaskNodeRole.EXECUTABLE_SUBTASK


class AIAgentTaskLog(_PlanCRUD, SQLModel, table=True):
    """任务事件日志表。表名自动推导为 ``aiagenttasklog``。

    event_type 取值：plan_created / trigger / step_started / step_done / step_failed /
    decision / broadcast / review / approval / workspace_violation。
    """

    id: str = Field(default_factory=_uuid, primary_key=True, max_length=36)
    task_id: str = Field(index=True, max_length=36)
    step_id: Optional[str] = Field(default=None, max_length=36)
    timestamp: datetime = Field(default_factory=datetime.now)
    event_type: str = Field(default="decision", max_length=24)
    content: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))

    @classmethod
    @with_session
    async def add_log(
        cls,
        session: AsyncSession,
        task_id: str,
        event_type: str,
        content: str,
        step_id: Optional[str] = None,
    ) -> None:
        session.add(cls(task_id=task_id, event_type=event_type, content=content[:4000], step_id=step_id))

    @classmethod
    @with_read_session
    async def get_for_task(
        cls,
        session: AsyncSession,
        task_id: str,
        limit: int = 100,
    ) -> List["AIAgentTaskLog"]:
        result = await session.execute(
            select(cls).where(col(cls.task_id) == task_id).order_by(col(cls.timestamp).asc()).limit(limit)
        )
        return list(result.scalars().all())

    @classmethod
    @with_read_session
    async def count_by_event(
        cls,
        session: AsyncSession,
        task_id: str,
        event_type: str,
    ) -> int:
        stmt = (
            select(func.count())
            .select_from(cls)
            .where(col(cls.task_id) == task_id)
            .where(col(cls.event_type) == event_type)
        )
        row = await session.execute(stmt)
        return int(row.scalar_one() or 0)


# Artifact 类型；workspace_file 由工作区写入/上传登记；draft 为重渲作废草稿
ARTIFACT_KINDS = ("output", "workspace_file", "log", "report", "patch", "draft")


class ArtifactListItemDict(TypedDict):
    id: str
    root_task_id: str
    task_id: str
    parent_task_id: Optional[str]
    from_profile: str
    artifact_kind: str
    mime: str
    summary: str
    size_bytes: int
    has_inline: bool
    has_payload_path: bool
    payload_path: str
    created_at: Optional[str]
    expires_at: Optional[str]


class AIAgentArtifact(_PlanCRUD, SQLModel, table=True):
    """Kanban 任务节点产出登记表（表名 aiagentartifact）。

    任务节点之间通过 Artifact Hub 传递结构化产出：上游 ``artifact_put`` 留下
    ``res_id``，下游被调度时由 executor 收集 ``dependency_task_ids`` 对应的
    artifact 注入到提示词。

    访问边界：同 ``root_task_id`` 内自由互读；跨树仅当同 owner+session（或
    scope）且/或当前任务 goal、``input_artifact_ids`` 显式引用该 ``res_``——
    防止泄漏给其它用户，同时允许 ``create_subagent`` 叶子根之间的调研→渲染接力。
    """

    __table_args__ = (
        Index("ix_aiagentartifact_created_id", "created_at", "id"),
        Index("ix_aiagentartifact_from_created", "from_profile", "created_at"),
        Index("ix_aiagentartifact_kind_created", "artifact_kind", "created_at"),
    )

    id: str = Field(
        default_factory=lambda: f"res_{uuid.uuid4().hex[:12]}",
        primary_key=True,
        max_length=64,
    )
    root_task_id: str = Field(index=True, max_length=36)
    task_id: str = Field(index=True, max_length=36)  # 产生它的任务节点
    parent_task_id: Optional[str] = Field(default=None, index=True, max_length=36)
    from_profile: str = Field(default="", max_length=64)
    artifact_kind: str = Field(default="output", max_length=32)
    mime: str = Field(default="application/json", max_length=64)
    summary: str = Field(default="", max_length=512)
    # 小工件（≤4KB 文本）直接 inline；超过的走 payload_path 落盘
    payload_inline: Optional[str] = Field(default=None, sa_column=Column(Text))
    payload_path: str = Field(default="", max_length=512)
    size_bytes: int = Field(default=0)
    created_at: datetime = Field(default_factory=datetime.now)
    expires_at: Optional[datetime] = Field(default=None, index=True)

    @classmethod
    @with_read_session
    async def get_by_id(cls, session: AsyncSession, res_id: str) -> Optional["AIAgentArtifact"]:
        result = await session.execute(select(cls).where(col(cls.id) == res_id))
        return result.scalar_one_or_none()

    @classmethod
    @with_read_session
    async def list_for_root(
        cls,
        session: AsyncSession,
        root_task_id: str,
        *,
        include_drafts: bool = False,
    ) -> List["AIAgentArtifact"]:
        stmt = select(cls).where(col(cls.root_task_id) == root_task_id)
        if not include_drafts:
            stmt = stmt.where(col(cls.artifact_kind) != "draft")
        result = await session.execute(stmt.order_by(col(cls.created_at).asc()))
        return list(result.scalars().all())

    @classmethod
    @with_read_session
    async def list_for_task(
        cls,
        session: AsyncSession,
        task_id: str,
        *,
        include_drafts: bool = False,
    ) -> List["AIAgentArtifact"]:
        stmt = select(cls).where(col(cls.task_id) == task_id)
        if not include_drafts:
            stmt = stmt.where(col(cls.artifact_kind) != "draft")
        result = await session.execute(stmt.order_by(col(cls.created_at).asc()))
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def _demote_prior_image_outputs_tx(cls, session: AsyncSession, task_id: str, keep_id: str) -> list[str]:
        match_stmt = select(col(cls.id)).where(
            col(cls.task_id) == task_id,
            col(cls.id) != keep_id,
            col(cls.artifact_kind) == "output",
            col(cls.mime).like("image/%"),
        )
        matched_ids = [str(row[0]) for row in (await session.execute(match_stmt)).all() if row[0]]
        if not matched_ids:
            return []
        stmt = update(cls).where(col(cls.id).in_(matched_ids)).values(artifact_kind="draft")
        await session.execute(stmt)
        return matched_ids

    @classmethod
    async def demote_prior_image_outputs(cls, task_id: str, keep_id: str) -> int:
        """同任务重渲出图时，把先前 output 图片降级为 draft（保留落盘供复核，不参与交付）。"""
        if not task_id or not keep_id:
            return 0
        matched_ids = await cls._demote_prior_image_outputs_tx(task_id, keep_id)
        if matched_ids:
            from gsuid_core.ai_core.planning.outputs_fts import sync_refresh_artifact_ids

            await sync_refresh_artifact_ids(matched_ids)
        return len(matched_ids)

    @classmethod
    def _build_list_filters(
        cls,
        *,
        task_id: str | None = None,
        root_task_id: str | None = None,
        from_profile: str | None = None,
        artifact_kind: str | None = None,
        keyword: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        include_expired: bool = False,
    ) -> list[ColumnElement[bool]]:
        now = datetime.now()
        filters: list[ColumnElement[bool]] = []
        if task_id:
            filters.append(col(cls.task_id) == task_id)
        elif root_task_id:
            filters.append(col(cls.root_task_id) == root_task_id)
        if from_profile:
            filters.append(col(cls.from_profile) == from_profile)
        if artifact_kind:
            filters.append(col(cls.artifact_kind) == artifact_kind)
        if created_from is not None:
            filters.append(col(cls.created_at) >= created_from)
        if created_to is not None:
            filters.append(col(cls.created_at) <= created_to)
        if keyword and keyword.strip():
            for term in keyword.strip().split()[:6]:
                like = f"%{escape_like(term)}%"
                filters.append(
                    or_(
                        col(cls.summary).like(like, escape="\\"),
                        col(cls.id).like(like, escape="\\"),
                        col(cls.root_task_id).like(like, escape="\\"),
                        col(cls.task_id).like(like, escape="\\"),
                        col(cls.from_profile).like(like, escape="\\"),
                    )
                )
        if not include_expired:
            filters.append(or_(col(cls.expires_at).is_(None), col(cls.expires_at) >= now))
        return filters

    @classmethod
    @with_read_session
    async def list_page(
        cls,
        session: AsyncSession,
        *,
        task_id: str | None = None,
        root_task_id: str | None = None,
        from_profile: str | None = None,
        artifact_kind: str | None = None,
        keyword: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        include_expired: bool = False,
        limit: int = 500,
        offset: int = 0,
    ) -> tuple[list["AIAgentArtifact"], int]:
        """控制台列表。按 created_at 倒序分页，返回 (本页, 匹配总数)。"""
        filters = cls._build_list_filters(
            task_id=task_id,
            root_task_id=root_task_id,
            from_profile=from_profile,
            artifact_kind=artifact_kind,
            keyword=keyword,
            created_from=created_from,
            created_to=created_to,
            include_expired=include_expired,
        )
        count_stmt = select(func.count()).select_from(cls)
        list_stmt = select(cls)
        for cond in filters:
            count_stmt = count_stmt.where(cond)
            list_stmt = list_stmt.where(cond)
        total = int((await session.execute(count_stmt)).scalar_one() or 0)
        list_stmt = (
            list_stmt.order_by(col(cls.created_at).desc(), col(cls.id).desc()).offset(max(0, offset)).limit(limit)
        )
        result = await session.execute(list_stmt)
        return list(result.scalars().all()), total

    def to_list_dict(self, *, has_inline: bool | None = None) -> ArtifactListItemDict:
        """单源 DTO 构造，供列表（defer 大字段）与详情接口复用。"""
        inline_flag = bool(self.payload_inline) if has_inline is None else bool(has_inline)
        return {
            "id": self.id,
            "root_task_id": self.root_task_id,
            "task_id": self.task_id,
            "parent_task_id": self.parent_task_id,
            "from_profile": self.from_profile,
            "artifact_kind": self.artifact_kind,
            "mime": self.mime,
            "summary": self.summary,
            "size_bytes": int(self.size_bytes or 0),
            "has_inline": inline_flag,
            "has_payload_path": bool(self.payload_path),
            "payload_path": self.payload_path or "",
            "created_at": self.created_at.isoformat() if isinstance(self.created_at, datetime) else None,
            "expires_at": self.expires_at.isoformat() if isinstance(self.expires_at, datetime) else None,
        }

    @classmethod
    @with_read_session
    async def list_page_dicts(
        cls,
        session: AsyncSession,
        *,
        task_id: str | None = None,
        root_task_id: str | None = None,
        from_profile: str | None = None,
        artifact_kind: str | None = None,
        keyword: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        include_expired: bool = False,
        limit: int = 500,
        offset: int = 0,
    ) -> tuple[list[ArtifactListItemDict], int]:
        """跳过 payload_inline 大字段的列表分页查询，降低万级扫描 I/O。"""
        filters = cls._build_list_filters(
            task_id=task_id,
            root_task_id=root_task_id,
            from_profile=from_profile,
            artifact_kind=artifact_kind,
            keyword=keyword,
            created_from=created_from,
            created_to=created_to,
            include_expired=include_expired,
        )
        count_stmt = select(func.count()).select_from(cls)
        has_inline_expr = and_(col(cls.payload_inline).is_not(None), col(cls.payload_inline) != "")
        list_stmt = select(cls, has_inline_expr).options(defer(_mapped_column(cls, "payload_inline")))
        for cond in filters:
            count_stmt = count_stmt.where(cond)
            list_stmt = list_stmt.where(cond)
        total = int((await session.execute(count_stmt)).scalar_one() or 0)
        if total == 0:
            return [], 0
        list_stmt = (
            list_stmt.order_by(col(cls.created_at).desc(), col(cls.id).desc()).offset(max(0, offset)).limit(limit)
        )
        rows = (await session.execute(list_stmt)).all()
        items: list[ArtifactListItemDict] = [art.to_list_dict(has_inline=bool(has_inline)) for art, has_inline in rows]
        return items, total

    @classmethod
    @with_read_session
    async def list_dicts_by_ids(
        cls,
        session: AsyncSession,
        doc_ids: Sequence[str],
    ) -> list[ArtifactListItemDict]:
        """按给定主键顺序批量回读列表字典（不读 payload_inline 大字段）。"""
        ids = [d for d in doc_ids if d]
        if not ids:
            return []
        has_inline_expr = and_(col(cls.payload_inline).is_not(None), col(cls.payload_inline) != "")
        stmt = (
            select(cls, has_inline_expr)
            .options(defer(_mapped_column(cls, "payload_inline")))
            .where(col(cls.id).in_(ids))
        )
        rows = (await session.execute(stmt)).all()
        by_id: dict[str, ArtifactListItemDict] = {}
        for art, has_inline in rows:
            item = art.to_list_dict(has_inline=bool(has_inline))
            by_id[item["id"]] = item
        return [by_id[doc_id] for doc_id in ids if doc_id in by_id]

    @classmethod
    @with_read_session
    async def list_artifact_kinds(
        cls,
        session: AsyncSession,
        *,
        include_expired: bool = False,
    ) -> List[str]:
        """返回出现过的 artifact_kind（含内置顺序优先），供控制台类型筛选。"""
        now = datetime.now()
        stmt = select(col(cls.artifact_kind)).where(col(cls.artifact_kind) != "")
        if not include_expired:
            stmt = stmt.where(or_(col(cls.expires_at).is_(None), col(cls.expires_at) >= now))
        stmt = stmt.distinct()
        rows = await session.execute(stmt)
        found = {str(r[0]) for r in rows.all() if r[0]}
        ordered = [k for k in ARTIFACT_KINDS if k in found]
        extras = sorted(k for k in found if k not in ARTIFACT_KINDS)
        return ordered + extras

    @classmethod
    @with_read_session
    async def list_from_profiles(
        cls,
        session: AsyncSession,
        *,
        include_expired: bool = False,
    ) -> List[tuple[str, int]]:
        """产出物的 From 去重列表（附条数），供控制台筛选下拉。"""
        now = datetime.now()
        stmt = select(col(cls.from_profile), func.count())
        if not include_expired:
            stmt = stmt.where(or_(col(cls.expires_at).is_(None), col(cls.expires_at) >= now))
        stmt = stmt.group_by(col(cls.from_profile))
        rows = await session.execute(stmt)
        return sorted(
            ((str(profile or ""), int(count)) for profile, count in rows.all()),
            key=lambda item: (-item[1], item[0]),
        )

    @classmethod
    @with_read_session
    async def list_recent_for_root(
        cls,
        session: AsyncSession,
        root_task_id: str,
        limit: int = 1,
        *,
        include_drafts: bool = False,
    ) -> List["AIAgentArtifact"]:
        """按 created_at 倒序拉最近 N 条 artifact——给主人格"追问溯源"用。"""
        stmt = select(cls).where(col(cls.root_task_id) == root_task_id)
        if not include_drafts:
            stmt = stmt.where(col(cls.artifact_kind) != "draft")
        result = await session.execute(stmt.order_by(col(cls.created_at).desc()).limit(limit))
        return list(result.scalars().all())

    @classmethod
    @with_read_session
    async def search_recent_for_owner(
        cls,
        session: AsyncSession,
        owner_user_id: str,
        group_id: Optional[str] = None,
        keyword: str = "",
        limit: int = 8,
    ) -> List["AIAgentArtifact"]:
        """按 owner（可选同群）检索近期产物摘要，供认知层联邦检索。

        artifact 表本身没有 owner 列，归属靠 ``root_task_id`` 关联 ``AIAgentTask``——
        **过滤下推到 SQL join**，不做「先取全表再内存筛」。无 owner 时返回空
        （fail-closed，防跨用户泄漏）。
        """
        if not owner_user_id:
            return []
        owner_tasks = select(col(AIAgentTask.root_task_id)).where(col(AIAgentTask.owner_user_id) == owner_user_id)
        if group_id:
            owner_tasks = owner_tasks.where(col(AIAgentTask.group_id) == group_id)
        stmt = select(cls).where(col(cls.root_task_id).in_(owner_tasks), col(cls.artifact_kind) != "draft")
        kw = keyword.strip()
        if kw:
            stmt = stmt.where(col(cls.summary).contains(kw))
        stmt = stmt.order_by(col(cls.created_at).desc()).limit(limit)
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    @with_session
    async def _delete_expired_tx(
        cls,
        session: AsyncSession,
        now: Optional[datetime] = None,
    ) -> list[str]:
        cut = now or datetime.now()
        stmt = select(cls).where(col(cls.expires_at).is_not(None)).where(col(cls.expires_at) < cut)
        result = await session.execute(stmt)
        expired = list(result.scalars().all())
        if not expired:
            return []

        seen_paths: set[str] = set()
        for art in expired:
            if not art.payload_path or art.payload_path in seen_paths:
                continue
            seen_paths.add(art.payload_path)
            await asyncio.to_thread(_purge_artifact_payload, art.payload_path)

        from sqlmodel import delete as sql_delete

        del_stmt = sql_delete(cls).where(col(cls.expires_at).is_not(None)).where(col(cls.expires_at) < cut)
        await session.execute(del_stmt)
        return [art.id for art in expired]

    @classmethod
    async def delete_expired(
        cls,
        now: Optional[datetime] = None,
    ) -> int:
        """删除所有已过期（``expires_at < now``）的 artifact 行 + 它们的落盘文件。

        由 ``planning/startup.init_planning`` 注册的每日 APScheduler job 触发，
        默认 TTL 30 天（``workspace.DEFAULT_TTL_DAYS``）。``expires_at IS NULL``
        视为"永久保留"，不删。

        Returns:
            实际删除的 artifact 行数（不含静默忽略的落盘清理错误）。
        """
        deleted_ids = await cls._delete_expired_tx(now=now)
        if not deleted_ids:
            return 0
        from gsuid_core.logger import logger as _logger
        from gsuid_core.ai_core.planning.outputs_fts import sync_delete_docs

        await sync_delete_docs("artifact", deleted_ids)
        _logger.info(t("log.ai.kanban_artifact_ttl_cleanup_delete", p0=len(deleted_ids)))
        return len(deleted_ids)
