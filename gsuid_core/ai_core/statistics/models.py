"""
AI Core Statistics 数据库模型

定义 AI 模块统计数据的数据模型，包括：
- Token 消耗统计（按模型、按维度）
- API 费用估算
- Session 内存占用
- Persona 排行榜
- 触发方式占比
- 用户/群组活跃榜
- 响应延迟统计
- 意图分布统计
- 失败率/错误码统计
- Heartbeat 决策统计
- RAG 知识库效果统计
"""

import time
from typing import List, Optional
from datetime import datetime
from dataclasses import dataclass

from sqlmodel import Field, col, and_, select
from sqlalchemy import Index, UniqueConstraint, func, select as sa_select, distinct
from sqlalchemy.ext.asyncio import AsyncSession

from gsuid_core.utils.database.base_models import BaseIDModel, with_session, with_read_session


class AIDailyStatistics(BaseIDModel, table=True):
    """
    每日 AI 统计数据表

    存储每日聚合的 AI 统计数据，包括 Token 消耗、费用、延迟等。

    Attributes:
        date: 统计日期 (YYYY-MM-DD)
        total_input_tokens: 总输入 Token 数
        total_output_tokens: 总输出 Token 数
        user_turn_count / agent_run_count: 用户回合数 / 代理运行数（效率分母）
        user_turn_*_tokens: 挂在用户回合树内的 token（含同步嵌套）
        avg_latency: 平均响应延迟 (秒)
        p95_latency: P95 响应延迟 (秒)
        latency_sample_count: 当日延迟样本数（区间平均延迟按它加权，见 get_stats_between）
        intent_chat_count: 闲聊意图次数
        intent_tool_count: 工具意图次数
        intent_qa_count: 问答意图次数
        api_timeout_count: API 超时次数
        api_rate_limit_count: Rate Limit 次数
        api_529_count: API 负载过高次数
        api_network_error_count: 网络错误次数
        active_session_count: 活跃 Session 数
        avg_messages_per_session: 平均每 Session 消息数
        trigger_mention_count: @机器人触发次数
        trigger_keyword_count: 关键词触发次数
        trigger_heartbeat_count: 主动巡检触发次数

        memory_observations: 记忆观察入队总数
        memory_ingestions: 摄入完成总数
        memory_ingestion_errors: 摄入失败总数
        memory_retrievals: 检索请求总数
        memory_entities_created: 新建 Entity 总数
        memory_edges_created: 新建 Edge 总数
        memory_episodes_created: 新建 Episode 总数
    """

    __table_args__ = (
        # 概览、延迟/错误率、RAG 命中率都按 date 取当天或 BETWEEN 一段。SQLModel
        # create_all 只建新表，老库要靠 startup.exec_list 补同名索引。
        Index("idx_aidailystatistics_date", "date"),
        {"extend_existing": True},
    )

    date: str = Field(default="", title="统计日期")
    total_input_tokens: int = Field(default=0, title="总输入Token")
    total_output_tokens: int = Field(default=0, title="总输出Token")
    total_cache_read_tokens: int = Field(default=0, title="总缓存读取Token")
    total_cache_write_tokens: int = Field(default=0, title="总缓存写入Token")
    # 效率：User Turn / Agent Run
    user_turn_count: int = Field(default=0, title="用户回合数")
    agent_run_count: int = Field(default=0, title="代理运行数")
    root_agent_run_count: int = Field(default=0, title="Root代理运行数")
    nested_agent_run_count: int = Field(default=0, title="嵌套代理运行数")
    user_turn_agent_run_count: int = Field(default=0, title="用户回合内代理运行数")
    user_turn_input_tokens: int = Field(default=0, title="用户回合输入Token")
    user_turn_output_tokens: int = Field(default=0, title="用户回合输出Token")
    user_turn_cache_read_tokens: int = Field(default=0, title="用户回合缓存读取Token")
    user_turn_cache_write_tokens: int = Field(default=0, title="用户回合缓存写入Token")
    avg_latency: float = Field(default=0.0, title="平均延迟(秒)")
    p95_latency: float = Field(default=0.0, title="P95延迟(秒)")
    latency_sample_count: int = Field(default=0, title="延迟样本数")
    intent_chat_count: int = Field(default=0, title="闲聊次数")
    intent_tool_count: int = Field(default=0, title="工具次数")
    intent_qa_count: int = Field(default=0, title="问答次数")
    api_timeout_count: int = Field(default=0, title="API超时次数")
    api_rate_limit_count: int = Field(default=0, title="RateLimit次数")
    api_529_count: int = Field(default=0, title="API负载过高次数")
    api_network_error_count: int = Field(default=0, title="网络错误次数")
    api_usage_limit_count: int = Field(default=0, title="使用限制次数")
    api_agent_error_count: int = Field(default=0, title="Agent执行错误次数")
    active_session_count: int = Field(default=0, title="活跃Session数")
    avg_messages_per_session: float = Field(default=0.0, title="平均每Session消息数")
    trigger_mention_count: int = Field(default=0, title="@触发次数")
    trigger_keyword_count: int = Field(default=0, title="关键词触发次数")
    trigger_heartbeat_count: int = Field(default=0, title="主动巡检触发次数")
    trigger_scheduled_count: int = Field(default=0, title="定时任务触发次数")
    # 记忆系统统计
    memory_observations: int = Field(default=0, title="记忆观察入队数")
    memory_ingestions: int = Field(default=0, title="记忆摄入完成数")
    memory_ingestion_errors: int = Field(default=0, title="记忆摄入失败数")
    memory_extraction_errors: int = Field(default=0, title="记忆提取失败数")
    memory_retrievals: int = Field(default=0, title="记忆检索请求数")
    memory_entities_created: int = Field(default=0, title="新建Entity数")
    memory_edges_created: int = Field(default=0, title="新建Edge数")
    memory_episodes_created: int = Field(default=0, title="新建Episode数")
    created_at: int = Field(default=0, title="创建时间戳")
    updated_at: int = Field(default=0, title="更新时间戳")

    @classmethod
    def get_today_date(cls) -> str:
        """获取今天的日期字符串"""
        return datetime.now().strftime("%Y-%m-%d")

    @classmethod
    @with_read_session
    async def get_daily_stats(
        cls,
        session: AsyncSession,
        date: str,
    ) -> Optional["AIDailyStatistics"]:
        """获取指定日期的统计数据"""
        stmt = select(cls).where(col(cls.date) == date)
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_read_session
    async def get_stats_between(
        cls,
        session: AsyncSession,
        start_date: str,
        end_date: str,
    ) -> List["AIDailyStatistics"]:
        """闭区间 [start_date, end_date] 内全部日聚合行（按 date 升序）。

        Why 这次 BETWEEN 值一个 date 索引: 除了看板要把整段拉出来做跨天聚合，
        延迟也要按 `latency_sample_count` 加权算区间平均 —— 没有样本数列就只能拿
        每日均值再取算术平均，而每天的样本量能差两个数量级（实测 439 vs 3339），
        那样算出来的数会被小样本日拉偏。索引让 BETWEEN + ORDER BY 都不再排序。

        老库的索引和列由 `startup.exec_list` 补（create_all 只建新表）。
        """
        stmt = select(cls).where(and_(col(cls.date) >= start_date, col(cls.date) <= end_date)).order_by(col(cls.date))
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def upsert_daily_stats(
        cls,
        session: AsyncSession,
        date: str,
        **kwargs: int | float | str | datetime | None,
    ) -> bool:
        """创建或更新每日统计数据（同 session 直接读写，异常交由 @with_session 回滚与重试）。"""
        stmt = select(cls).where(col(cls.date) == date)
        existing = (await session.execute(stmt)).scalars().first()
        now = int(time.time())
        if existing is not None:
            for field_name, field_val in kwargs.items():
                if field_name in cls.model_fields:
                    setattr(existing, field_name, field_val)
            existing.updated_at = now
            session.add(existing)
        else:
            row = cls(date=date, created_at=now, updated_at=now)
            for field_name, field_val in kwargs.items():
                if field_name in cls.model_fields:
                    setattr(row, field_name, field_val)
            session.add(row)
        await session.flush()
        return True


class AITokenUsageByType(BaseIDModel, table=True):
    """
    按使用类型分组的 Token 消耗统计
    """

    __table_args__ = (
        UniqueConstraint("date", "chat_type", name="aitokenusagebytype_date"),
        {"extend_existing": True},
    )

    date: str = Field(default="", title="统计日期")
    chat_type: str = Field(default="", title="消耗类型")
    input_tokens: int = Field(default=0, title="输入Token")
    output_tokens: int = Field(default=0, title="输出Token")
    cache_read_tokens: int = Field(default=0, title="缓存读取Token")
    cache_write_tokens: int = Field(default=0, title="缓存写入Token")
    request_count: int = Field(default=0, title="请求次数")

    @classmethod
    @with_read_session
    async def get_daily_data(
        cls,
        session: AsyncSession,
        date: str,
    ) -> list["AITokenUsageByType"]:
        """获取指定日期的统计数据"""
        stmt = select(cls).where(col(cls.date) == date)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_read_session
    async def get_by_type(
        cls,
        session: AsyncSession,
        date: str,
        chat_type: str,
    ) -> Optional["AITokenUsageByType"]:
        """获取指定类型在某日的统计"""
        stmt = select(cls).where(
            and_(
                col(cls.date) == date,
                col(cls.chat_type) == chat_type,
            )
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_read_session
    async def get_data_between(
        cls,
        session: AsyncSession,
        start_date: str,
        end_date: str,
    ) -> List["AITokenUsageByType"]:
        """闭区间 [start_date, end_date] 内全部按类型聚合行（按 date、chat_type 升序）。

        Why: 区间看板要在一次请求里同时拿到「按类型」和「按模型」两份分布。
        逐日调 get_daily_data 是 N 次往返，90 天就是 90 次 —— 这里一次查完，
        由调用方按 date 分组。date 上有 (date, chat_type) 唯一约束（自带索引），
        字符串日期的字典序即时间序，BETWEEN 直接走索引。
        """
        stmt = select(cls).where(and_(col(cls.date) >= start_date, col(cls.date) <= end_date)).order_by(col(cls.date))
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def upsert_token_usage(
        cls,
        session: AsyncSession,
        date: str,
        chat_type: str,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        request_count: int = 1,
    ) -> bool:
        """创建或更新 Token 使用统计（同 session 直接读写）。"""
        stmt = select(cls).where(and_(col(cls.date) == date, col(cls.chat_type) == chat_type))
        existing = (await session.execute(stmt)).scalars().first()
        if existing is not None:
            existing.input_tokens += input_tokens
            existing.output_tokens += output_tokens
            existing.cache_read_tokens += cache_read_tokens
            existing.cache_write_tokens += cache_write_tokens
            existing.request_count = (existing.request_count or 0) + request_count
            session.add(existing)
        else:
            session.add(
                cls(
                    date=date,
                    chat_type=chat_type,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_tokens=cache_read_tokens,
                    cache_write_tokens=cache_write_tokens,
                    request_count=request_count,
                )
            )
        await session.flush()
        return True


class AITokenUsageByModel(BaseIDModel, table=True):
    """
    按模型分组的 Token 消耗统计
    """

    __table_args__ = (
        UniqueConstraint("date", "model_name", name="aitokenusagebydate_model"),
        {"extend_existing": True},
    )

    date: str = Field(default="", title="统计日期")
    model_name: str = Field(default="", title="模型名称")
    input_tokens: int = Field(default=0, title="输入Token")
    output_tokens: int = Field(default=0, title="输出Token")
    cache_read_tokens: int = Field(default=0, title="缓存读取Token")
    cache_write_tokens: int = Field(default=0, title="缓存写入Token")

    @classmethod
    @with_read_session
    async def get_daily_data(
        cls,
        session: AsyncSession,
        date: str,
    ) -> list["AITokenUsageByModel"]:
        """获取指定日期的统计数据"""
        stmt = select(cls).where(col(cls.date) == date)
        result = await session.execute(stmt)
        return list(result.scalars().all()) or []

    @classmethod
    @with_read_session
    async def get_data_between(
        cls,
        session: AsyncSession,
        start_date: str,
        end_date: str,
    ) -> List["AITokenUsageByModel"]:
        """闭区间 [start_date, end_date] 内全部按模型聚合行（按 date、model_name 升序）。

        Why: 同 AITokenUsageByType.get_data_between —— 区间看板一次查完，调用方按 date 分组。
        """
        stmt = select(cls).where(and_(col(cls.date) >= start_date, col(cls.date) <= end_date)).order_by(col(cls.date))
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_read_session
    async def get_by_model(
        cls,
        session: AsyncSession,
        date: str,
        model_name: str,
    ) -> Optional["AITokenUsageByModel"]:
        """获取指定模型在某日的统计"""
        stmt = select(cls).where(and_(col(cls.date) == date, col(cls.model_name) == model_name))
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_session
    async def upsert_token_usage(
        cls,
        session: AsyncSession,
        date: str,
        model_name: str,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> bool:
        """创建或更新 Token 使用统计（同 session 直接读写）。"""
        stmt = select(cls).where(and_(col(cls.date) == date, col(cls.model_name) == model_name))
        existing = (await session.execute(stmt)).scalars().first()
        if existing is not None:
            existing.input_tokens += input_tokens
            existing.output_tokens += output_tokens
            existing.cache_read_tokens += cache_read_tokens
            existing.cache_write_tokens += cache_write_tokens
            session.add(existing)
        else:
            session.add(
                cls(
                    date=date,
                    model_name=model_name,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_tokens=cache_read_tokens,
                    cache_write_tokens=cache_write_tokens,
                )
            )
        await session.flush()
        return True


@dataclass(frozen=True)
class ActivityPeriodSummary:
    """时间窗内的群组或个人活跃聚合结果（纯 SQL 汇总）。"""

    min_date: str
    max_date: str
    active_days: int
    active_users: int
    total_messages: int
    total_ai_interactions: int
    monthly_totals: list[tuple[str, int, int]]
    top_users: list[tuple[str, int, int]]


class AIGroupUserActivityStats(BaseIDModel, table=True):
    """
    群组/用户活跃统计
    """

    __table_args__ = (
        UniqueConstraint("date", "group_id", "user_id", name="aiactivitybydate_group_user"),
        {"extend_existing": True},
    )

    date: str = Field(default="", title="统计日期")
    group_id: str = Field(default="", title="群组ID")
    user_id: str = Field(default="", title="用户ID")
    ai_interaction_count: int = Field(default=0, title="AI互动次数")
    message_count: int = Field(default=0, title="消息总数")

    @classmethod
    @with_read_session
    async def get_by_user(
        cls,
        session: AsyncSession,
        date: str,
        group_id: str,
        user_id: str,
    ) -> Optional["AIGroupUserActivityStats"]:
        """获取指定用户在某日的统计"""
        stmt = select(cls).where(
            and_(
                col(cls.date) == date,
                col(cls.group_id) == group_id,
                col(cls.user_id) == user_id,
            )
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_read_session
    async def get_daily_data(
        cls,
        session: AsyncSession,
        date: str,
    ) -> list["AIGroupUserActivityStats"]:
        """获取指定日期的所有活跃统计数据"""
        stmt = select(cls).where(col(cls.date) == date)
        result = await session.execute(stmt)
        return list(result.scalars().all()) or []

    @classmethod
    @with_read_session
    async def get_top_between(
        cls,
        session: AsyncSession,
        start_date: str,
        end_date: str,
        limit: int = 50,
        exclude_date: str | None = None,
    ) -> list[tuple[str, str, int, int]]:
        """闭区间内按群组/用户聚合活跃排行（SQL GROUP BY，避免全表回传）。"""
        ai_sum = func.sum(col(cls.ai_interaction_count))
        msg_sum = func.sum(col(cls.message_count))
        conditions = [col(cls.date) >= start_date, col(cls.date) <= end_date]
        if exclude_date is not None:
            conditions.append(col(cls.date) != exclude_date)
        stmt = (
            select(col(cls.group_id), col(cls.user_id), ai_sum, msg_sum)
            .where(and_(*conditions))
            .group_by(col(cls.group_id), col(cls.user_id))
            .order_by(ai_sum.desc(), msg_sum.desc())
            .limit(max(1, limit))
        )
        result = await session.execute(stmt)
        rows: list[tuple[str, str, int, int]] = []
        for group_id, user_id, ai_cnt, msg_cnt in result.all():
            rows.append((str(group_id or ""), str(user_id or ""), int(ai_cnt or 0), int(msg_cnt or 0)))
        return rows

    @classmethod
    @with_read_session
    async def get_period_summary(
        cls,
        session: AsyncSession,
        start_date: str,
        end_date: str,
        *,
        group_id: str = "",
        user_id: str = "",
        top_n: int = 10,
    ) -> ActivityPeriodSummary:
        """闭区间内按群组或个人做纯 SQL 周期汇总（覆盖区间、按月趋势与活跃榜）。"""
        if not group_id and not user_id:
            return ActivityPeriodSummary("", "", 0, 0, 0, 0, [], [])
        conds = [col(cls.date) >= start_date, col(cls.date) <= end_date]
        if group_id:
            conds.append(col(cls.group_id) == group_id)
        if user_id:
            conds.append(col(cls.user_id) == user_id)

        tot_stmt = sa_select(
            func.min(col(cls.date)),
            func.max(col(cls.date)),
            func.count(distinct(col(cls.date))),
            func.count(distinct(col(cls.user_id))),
            func.coalesce(func.sum(col(cls.message_count)), 0),
            func.coalesce(func.sum(col(cls.ai_interaction_count)), 0),
        ).where(and_(*conds))
        tot_row = (await session.execute(tot_stmt)).first()
        if tot_row is None or not tot_row[0]:
            return ActivityPeriodSummary("", "", 0, 0, 0, 0, [], [])

        month_col = func.substr(col(cls.date), 1, 7)
        month_stmt = (
            select(
                month_col,
                func.coalesce(func.sum(col(cls.message_count)), 0),
                func.coalesce(func.sum(col(cls.ai_interaction_count)), 0),
            )
            .where(and_(*conds))
            .group_by(month_col)
            .order_by(month_col.asc())
        )
        monthly: list[tuple[str, int, int]] = [
            (str(m or ""), int(mc or 0), int(ac or 0)) for m, mc, ac in (await session.execute(month_stmt)).all() if m
        ]

        top_users: list[tuple[str, int, int]] = []
        if group_id and not user_id and top_n > 0:
            msg_sum = func.coalesce(func.sum(col(cls.message_count)), 0)
            ai_sum = func.coalesce(func.sum(col(cls.ai_interaction_count)), 0)
            top_stmt = (
                select(col(cls.user_id), msg_sum, ai_sum)
                .where(and_(*conds))
                .group_by(col(cls.user_id))
                .order_by(msg_sum.desc(), ai_sum.desc())
                .limit(top_n)
            )
            top_users = [
                (str(uid or ""), int(mc or 0), int(ac or 0))
                for uid, mc, ac in (await session.execute(top_stmt)).all()
                if uid
            ]

        return ActivityPeriodSummary(
            min_date=str(tot_row[0] or ""),
            max_date=str(tot_row[1] or ""),
            active_days=int(tot_row[2] or 0),
            active_users=int(tot_row[3] or 0),
            total_messages=int(tot_row[4] or 0),
            total_ai_interactions=int(tot_row[5] or 0),
            monthly_totals=monthly,
            top_users=top_users,
        )

    @classmethod
    @with_session
    async def upsert_activity(
        cls,
        session: AsyncSession,
        date: str,
        group_id: str,
        user_id: str,
        ai_interaction_count: int = 0,
        message_count: int = 0,
    ) -> bool:
        """创建或更新活跃统计（同 session 直接读写）。"""
        stmt = select(cls).where(
            and_(col(cls.date) == date, col(cls.group_id) == group_id, col(cls.user_id) == user_id)
        )
        existing = (await session.execute(stmt)).scalars().first()
        if existing is not None:
            existing.ai_interaction_count += ai_interaction_count
            existing.message_count += message_count
            session.add(existing)
        else:
            session.add(
                cls(
                    date=date,
                    group_id=group_id,
                    user_id=user_id,
                    ai_interaction_count=ai_interaction_count,
                    message_count=message_count,
                )
            )
        await session.flush()
        return True


class AIHeartbeatMetrics(BaseIDModel, table=True):
    """
    Heartbeat 巡检详细指标
    """

    __table_args__ = (
        UniqueConstraint("date", "group_id", name="aiheartbeatbydate_group"),
        {"extend_existing": True},
    )

    date: str = Field(default="", title="统计日期")
    group_id: str = Field(default="", title="群组ID")
    should_speak_count: int = Field(default=0, title="应该发言次数")
    should_not_speak_count: int = Field(default=0, title="不应该发言次数")

    @classmethod
    @with_read_session
    async def get_by_group(
        cls,
        session: AsyncSession,
        date: str,
        group_id: str,
    ) -> Optional["AIHeartbeatMetrics"]:
        """获取指定群组在某日的统计"""
        stmt = select(cls).where(and_(col(cls.date) == date, col(cls.group_id) == group_id))
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_read_session
    async def get_daily_data(
        cls,
        session: AsyncSession,
        date: str,
    ) -> list["AIHeartbeatMetrics"]:
        """获取指定日期的所有 Heartbeat 统计数据"""
        stmt = select(cls).where(col(cls.date) == date)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_read_session
    async def get_daily_totals_between(
        cls,
        session: AsyncSession,
        start_date: str,
        end_date: str,
    ) -> list[tuple[str, int, int]]:
        """闭区间内按日聚合 Heartbeat 发言/静默次数（每日至多一行）。"""
        stmt = (
            select(
                col(cls.date),
                func.sum(col(cls.should_speak_count)),
                func.sum(col(cls.should_not_speak_count)),
            )
            .where(and_(col(cls.date) >= start_date, col(cls.date) <= end_date))
            .group_by(col(cls.date))
            .order_by(col(cls.date).asc())
        )
        result = await session.execute(stmt)
        return [(str(d or ""), int(s or 0), int(ns or 0)) for d, s, ns in result.all()]

    @classmethod
    @with_read_session
    async def get_group_totals_between(
        cls,
        session: AsyncSession,
        start_date: str,
        end_date: str,
        exclude_date: str | None = None,
    ) -> list[tuple[str, int, int]]:
        """闭区间内按群组聚合 Heartbeat 巡检计数。"""
        speak_sum = func.sum(col(cls.should_speak_count))
        quiet_sum = func.sum(col(cls.should_not_speak_count))
        conditions = [col(cls.date) >= start_date, col(cls.date) <= end_date]
        if exclude_date is not None:
            conditions.append(col(cls.date) != exclude_date)
        stmt = (
            select(col(cls.group_id), speak_sum, quiet_sum)
            .where(and_(*conditions))
            .group_by(col(cls.group_id))
            .order_by((speak_sum + quiet_sum).desc())
        )
        result = await session.execute(stmt)
        return [(str(g or ""), int(s or 0), int(ns or 0)) for g, s, ns in result.all()]

    @classmethod
    @with_session
    async def upsert_heartbeat_decision(
        cls,
        session: AsyncSession,
        date: str,
        group_id: str,
        should_speak: bool,
    ) -> bool:
        """创建或更新 Heartbeat 决策统计（同 session 直接读写）。"""
        stmt = select(cls).where(and_(col(cls.date) == date, col(cls.group_id) == group_id))
        existing = (await session.execute(stmt)).scalars().first()
        if existing is not None:
            if should_speak:
                existing.should_speak_count += 1
            else:
                existing.should_not_speak_count += 1
            session.add(existing)
        else:
            session.add(
                cls(
                    date=date,
                    group_id=group_id,
                    should_speak_count=1 if should_speak else 0,
                    should_not_speak_count=1 if not should_speak else 0,
                )
            )
        await session.flush()
        return True


class AIRAGMissStatistics(BaseIDModel, table=True):
    """
    RAG 未命中统计（简单计数）
    """

    __table_args__ = (
        # RAG 命中率的区间查询按 date BETWEEN；与 AIDailyStatistics 同理走 date 索引。
        Index("idx_airagmissstatistics_date", "date"),
        {"extend_existing": True},
    )

    date: str = Field(default="", title="统计日期")
    hit_count: int = Field(default=0, title="命中次数")
    miss_count: int = Field(default=0, title="未命中次数")

    @classmethod
    @with_read_session
    async def get_daily_data(cls, session: AsyncSession, date: str) -> Optional["AIRAGMissStatistics"]:
        """获取指定日期的统计"""
        stmt = select(cls).where(col(cls.date) == date)
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_read_session
    async def get_data_between(
        cls,
        session: AsyncSession,
        start_date: str,
        end_date: str,
    ) -> list["AIRAGMissStatistics"]:
        """闭区间内按日 RAG 命中/未命中统计（走 idx_airagmissstatistics_date）。"""
        stmt = (
            select(cls)
            .where(and_(col(cls.date) >= start_date, col(cls.date) <= end_date))
            .order_by(col(cls.date).asc())
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def upsert_rag_miss(cls, session: AsyncSession, date: str) -> bool:
        """创建或更新 RAG 未命中统计（同 session 直接读写）。"""
        stmt = select(cls).where(col(cls.date) == date)
        existing = (await session.execute(stmt)).scalars().first()
        if existing is not None:
            existing.miss_count += 1
            session.add(existing)
        else:
            session.add(cls(date=date, miss_count=1))
        await session.flush()
        return True

    @classmethod
    @with_session
    async def upsert_rag_stats(cls, session: AsyncSession, date: str, hit_count: int, miss_count: int) -> bool:
        """创建或更新 RAG 统计数据（同 session 直接读写）。"""
        stmt = select(cls).where(col(cls.date) == date)
        existing = (await session.execute(stmt)).scalars().first()
        if existing is not None:
            existing.hit_count = hit_count
            existing.miss_count = miss_count
            session.add(existing)
        else:
            session.add(cls(date=date, hit_count=hit_count, miss_count=miss_count))
        await session.flush()
        return True


class AIRAGDocumentStatistics(BaseIDModel, table=True):
    """
    RAG 文档命中统计（按文档名统计）
    """

    __table_args__ = {"extend_existing": True}

    document_name: str = Field(default="", title="文档名称")
    hit_count: int = Field(default=0, title="命中次数")

    @classmethod
    @with_read_session
    async def get_by_document(cls, session: AsyncSession, document_name: str) -> Optional["AIRAGDocumentStatistics"]:
        """获取指定文档的统计"""
        stmt = select(cls).where(col(cls.document_name) == document_name)
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_read_session
    async def get_all_data(cls, session: AsyncSession) -> list["AIRAGDocumentStatistics"]:
        """获取所有文档统计"""
        stmt = select(cls)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def upsert_rag_hit(cls, session: AsyncSession, document_name: str) -> bool:
        """创建或更新 RAG 命中统计（同 session 直接读写，避免嵌套写锁死锁）。"""
        stmt = select(cls).where(col(cls.document_name) == document_name)
        existing = (await session.execute(stmt)).scalars().first()
        if existing is not None:
            existing.hit_count += 1
            session.add(existing)
        else:
            session.add(cls(document_name=document_name, hit_count=1))
        await session.flush()
        return True

    @classmethod
    @with_session
    async def upsert_rag_hit_count(cls, session: AsyncSession, document_name: str, hit_count: int) -> bool:
        """创建或更新 RAG 命中统计绝对值（同 session 直接读写，避免嵌套写锁死锁）。"""
        stmt = select(cls).where(col(cls.document_name) == document_name)
        existing = (await session.execute(stmt)).scalars().first()
        if existing is not None:
            existing.hit_count = hit_count
            session.add(existing)
        else:
            session.add(cls(document_name=document_name, hit_count=hit_count))
        await session.flush()
        return True


class AIHourlyPerformance(BaseIDModel, table=True):
    """
    按小时分组的 AI 性能与 Token 消耗统计
    用于流式请求下的 TTFT、TPS、Token 消耗、工具调用次数等小时级聚合。
    """

    __table_args__ = (
        UniqueConstraint("date", "hour", "provider", "model_name", name="aihourlyperf_date_hour_provider_model"),
        {"extend_existing": True},
    )

    date: str = Field(default="", title="统计日期")
    hour: int = Field(default=0, title="小时(0-23)")
    provider: str = Field(default="", title="模型提供商")
    model_name: str = Field(default="", title="模型名称")

    # TTFT/TPS 统计（极值 + 总和/有效样本数，便于跨批次合并后仍能算均值）
    # sample_count 只统计 >0 的有效样本；min/max 以 sample_count == 0 作为未赋值判据
    request_count: int = Field(default=0, title="请求次数")
    ttft_min_ms: float = Field(default=0.0, title="TTFT最小值(ms)")
    ttft_max_ms: float = Field(default=0.0, title="TTFT最大值(ms)")
    ttft_sum_ms: float = Field(default=0.0, title="TTFT总和(ms)")
    ttft_sample_count: int = Field(default=0, title="TTFT有效样本数")
    tps_min: float = Field(default=0.0, title="TPS最小值(tokens/s)")
    tps_max: float = Field(default=0.0, title="TPS最大值(tokens/s)")
    tps_sum: float = Field(default=0.0, title="TPS总和(tokens/s)")
    tps_sample_count: int = Field(default=0, title="TPS有效样本数")

    # Token 消耗
    input_tokens: int = Field(default=0, title="输入Token")
    output_tokens: int = Field(default=0, title="输出Token")
    cache_read_tokens: int = Field(default=0, title="缓存读取Token")
    cache_write_tokens: int = Field(default=0, title="缓存写入Token")

    # 工具调用
    tool_call_count: int = Field(default=0, title="工具调用次数")

    created_at: int = Field(default=0, title="创建时间戳")
    updated_at: int = Field(default=0, title="更新时间戳")

    @classmethod
    @with_read_session
    async def get_hourly_data(
        cls,
        session: AsyncSession,
        date: str,
        hour: int,
        provider: str,
        model_name: str,
    ) -> Optional["AIHourlyPerformance"]:
        """获取指定日期-小时-提供商-模型的统计"""
        stmt = select(cls).where(
            and_(
                col(cls.date) == date,
                col(cls.hour) == hour,
                col(cls.provider) == provider,
                col(cls.model_name) == model_name,
            )
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_read_session
    async def get_daily_data(
        cls,
        session: AsyncSession,
        date: str,
    ) -> list["AIHourlyPerformance"]:
        """获取指定日期的所有小时统计数据"""
        stmt = select(cls).where(col(cls.date) == date).order_by(col(cls.hour).asc())
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_read_session
    async def get_range_data(
        cls,
        session: AsyncSession,
        start_date: str,
        end_date: str,
    ) -> list["AIHourlyPerformance"]:
        """获取指定日期范围的所有小时统计数据"""
        stmt = (
            select(cls)
            .where(
                and_(
                    col(cls.date) >= start_date,
                    col(cls.date) <= end_date,
                )
            )
            .order_by(col(cls.date).asc(), col(cls.hour).asc())
        )
        result = await session.execute(stmt)
        return list(result.scalars().all())

    @classmethod
    @with_session
    async def upsert_performance(
        cls,
        session: AsyncSession,
        date: str,
        hour: int,
        provider: str,
        model_name: str,
        request_count: int = 0,
        ttft_min_ms: float = 0.0,
        ttft_max_ms: float = 0.0,
        ttft_sum_ms: float = 0.0,
        ttft_sample_count: int = 0,
        tps_min: float = 0.0,
        tps_max: float = 0.0,
        tps_sum: float = 0.0,
        tps_sample_count: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        tool_call_count: int = 0,
    ) -> bool:
        """创建或更新小时性能统计

        入参为一批增量聚合（来自内存缓冲），与已有行做合并：
        计数与总和累加，min/max 取两侧极值。调用方负责在成功后清空对应增量，
        否则增量语义会重复累加。
        """
        stmt = select(cls).where(
            and_(
                col(cls.date) == date,
                col(cls.hour) == hour,
                col(cls.provider) == provider,
                col(cls.model_name) == model_name,
            )
        )
        existing = (await session.execute(stmt)).scalars().first()
        now = int(time.time())
        if existing is not None:
            existing.request_count += request_count
            existing.input_tokens += input_tokens
            existing.output_tokens += output_tokens
            existing.cache_read_tokens += cache_read_tokens
            existing.cache_write_tokens += cache_write_tokens
            existing.tool_call_count += tool_call_count
            existing.updated_at = now
            if ttft_sample_count > 0:
                existing.ttft_min_ms = (
                    ttft_min_ms if existing.ttft_sample_count == 0 else min(existing.ttft_min_ms, ttft_min_ms)
                )
                existing.ttft_max_ms = max(existing.ttft_max_ms, ttft_max_ms)
                existing.ttft_sum_ms += ttft_sum_ms
                existing.ttft_sample_count += ttft_sample_count
            if tps_sample_count > 0:
                existing.tps_min = tps_min if existing.tps_sample_count == 0 else min(existing.tps_min, tps_min)
                existing.tps_max = max(existing.tps_max, tps_max)
                existing.tps_sum += tps_sum
                existing.tps_sample_count += tps_sample_count
            session.add(existing)
        else:
            session.add(
                cls(
                    date=date,
                    hour=hour,
                    provider=provider,
                    model_name=model_name,
                    request_count=request_count,
                    ttft_min_ms=ttft_min_ms,
                    ttft_max_ms=ttft_max_ms,
                    ttft_sum_ms=ttft_sum_ms,
                    ttft_sample_count=ttft_sample_count,
                    tps_min=tps_min,
                    tps_max=tps_max,
                    tps_sum=tps_sum,
                    tps_sample_count=tps_sample_count,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_tokens=cache_read_tokens,
                    cache_write_tokens=cache_write_tokens,
                    tool_call_count=tool_call_count,
                    created_at=now,
                    updated_at=now,
                )
            )
        await session.flush()
        return True
