"""
AIScheduledTask 数据库模型

存储定时 AI 任务的持久化模型，确保任务在系统重启后不丢失。

参考 Subscribe 模型的设计，使用 Event 字段来管理发送所需的上下文信息。

支持两种任务类型：
- once: 一次性任务，在指定时间执行一次
- interval: 循环任务，按固定间隔重复执行
"""

from typing import List, Optional
from datetime import datetime

from sqlmodel import Field, col, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from gsuid_core.utils.database.base_models import BaseBotIDModel, with_session, with_read_session


class AIScheduledTask(BaseBotIDModel, table=True):
    """
    定时 AI 任务模型

    用于存储用户预约的 AI 任务，当时间到达时由子 Agent 执行。

    字段说明：
    - task_id: 唯一任务ID，用于 APScheduler 关联
    - task_type: 任务类型，once=一次性，interval=循环任务
    - trigger_time: 触发时间（一次性任务）
    - task_prompt: 任务描述，包含需要查询的实体和返回格式
    - status: 任务状态，pending=待执行, executed=已执行, failed=执行失败, cancelled=已取消, paused=已暂停
    - created_at: 创建时间
    - executed_at: 执行时间（完成后记录）
    - result: 执行结果（完成后记录）
    - error_message: 错误信息（失败时记录）

    循环任务相关字段（task_type=interval 时使用）：
    - interval_seconds: 间隔秒数
    - max_executions: 最大执行次数（安全限制，默认10）
    - current_executions: 当前已执行次数
    - start_time: 任务开始时间
    - next_run_time: 下次执行时间

    Event 相关字段（用于执行时发送消息）：
    - user_id: 用户ID
    - group_id: 群ID（私聊则为空）
    - bot_self_id: 机器人自身ID
    - user_type: 用户类型 (group/direct)
    - WS_BOT_ID: WS机器人ID

    Persona 相关字段（用于执行时加载 persona）：
    - persona_name: 当时记录的 persona 名称
    - session_id: 当时记录的 session_id
    """

    task_id: str = Field(title="任务ID", index=True)

    # 任务类型
    task_type: str = Field(
        title="任务类型",
        default="once",  # once=一次性任务, interval=循环任务
    )

    # Event 相关字段
    user_id: str = Field(title="用户ID", index=True)
    group_id: Optional[str] = Field(title="群ID", default=None, index=True)
    bot_self_id: str = Field(title="机器人自身ID", default="")
    user_type: str = Field(title="用户类型", default="direct")
    WS_BOT_ID: Optional[str] = Field(title="WS机器人ID", default=None)

    # Persona 相关字段
    persona_name: Optional[str] = Field(title="Persona名称", default=None)
    session_id: str = Field(title="Session ID", default="")

    # 一次性任务字段
    trigger_time: Optional[datetime] = Field(title="触发时间", default=None, index=True)

    # 任务相关字段
    task_prompt: str = Field(title="任务描述")

    # 结构化上下文：创建任务的 Agent 填写的 JSON 字符串，
    # SubAgent 执行时优先从此字段读取上下文，而非解析 task_prompt
    structured_context: Optional[str] = Field(title="结构化上下文", default=None)
    # 上次执行的结果摘要，让循环任务的下一次执行了解历史
    last_result_summary: Optional[str] = Field(title="上次执行结果摘要", default=None)

    status: str = Field(
        title="状态",
        default="pending",
        index=True,
    )  # pending / executed / failed / cancelled / paused

    created_at: datetime = Field(title="创建时间", default_factory=datetime.now)
    executed_at: Optional[datetime] = Field(title="执行时间", default=None)

    result: Optional[str] = Field(title="执行结果", default=None)
    error_message: Optional[str] = Field(title="错误信息", default=None)

    # 循环任务字段
    interval_seconds: Optional[int] = Field(title="间隔秒数", default=None)
    max_executions: Optional[int] = Field(title="最大执行次数", default=10)
    current_executions: Optional[int] = Field(title="当前执行次数", default=0)
    start_time: Optional[datetime] = Field(title="开始时间", default=None)
    next_run_time: Optional[datetime] = Field(title="下次执行时间", default=None, index=True)
    weekdays_only: bool = Field(title="仅工作日执行", default=False)

    @classmethod
    @with_read_session
    async def list_live_by_persona(cls, session: AsyncSession, persona_name: str) -> List["AIScheduledTask"]:
        """该人格创建、仍会执行的任务（待执行 / 已暂停）。"""
        stmt = select(cls).where(
            col(cls.persona_name) == persona_name,
            col(cls.status).in_(LIVE_TASK_STATUSES),
        )
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    @with_read_session
    async def list_live_by_group(cls, session: AsyncSession, group_id: str) -> List["AIScheduledTask"]:
        """指定群聊内仍在运行或已暂停的群级公开定时任务。"""
        stmt = select(cls).where(
            col(cls.group_id) == group_id,
            col(cls.status).in_(LIVE_TASK_STATUSES),
        )
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    @with_read_session
    async def get_by_task_id(cls, session: AsyncSession, task_id: str) -> Optional["AIScheduledTask"]:
        stmt = select(cls).where(col(cls.task_id) == task_id)
        return (await session.execute(stmt)).scalars().first()

    @classmethod
    @with_session
    async def set_status(cls, session: AsyncSession, task_id: str, status: str) -> None:
        await session.execute(update(cls).where(col(cls.task_id) == task_id).values(status=status))
        await session.commit()


LIVE_TASK_STATUSES: tuple[str, ...] = ("pending", "paused")
