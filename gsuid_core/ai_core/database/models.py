"""
AI Core 数据库模型模块

定义 AI Agent 相关的数据模型，包括用户好感度等。
复用 gsuid_core 的数据库基础设施。
"""

import json
import time
from typing import Any, Set, Dict, List, Optional
from collections.abc import Sequence

from sqlmodel import Field, SQLModel, col, or_, and_, case, delete, select, update
from sqlalchemy import Text, Index, Column, UniqueConstraint, func, tuple_
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.utils.database.base_models import (
    BaseModel,
    BaseIDModel,
    escape_like,
    with_session,
    with_read_session,
)


class UserFavorability(BaseModel, table=True):
    """用户关系温度表（每用户 × 每 bot × 每人格，**不含 group_id**——关系是对人的，不是对房间的）。

    唯一写入口是 ``relationship.engine.settle_turn``（管理覆盖走 ``apply_admin_set``）。

    ``UniqueConstraint(user_id, bot_id, persona_name)``：物理主键是自增 id；
    历史上只有 (user_id,bot_id) 唯一约束，多人格共用一行会互相串味。
    ``persona_name=""`` 是迁移前的存量行，启动迁移归入默认人格（见
    ``ai_core/migrations/persona_scope_v1.py``）。

    ``tags`` / ``memory_count`` 为 **deprecated**：代码已停写停读，为兼容多后端不删列。
    """

    __table_args__ = (
        UniqueConstraint("user_id", "bot_id", "persona_name", name="ux_userfavorability_user_bot_persona"),
        Index("ix_userfavorability_persona_score", "persona_name", "favorability"),
        {"extend_existing": True},
    )

    persona_name: str = Field(default="", max_length=64, title="人格名称")
    user_name: Optional[str] = Field(default="", title="用户名")
    favorability: int = Field(default=0, title="好感度")
    interaction_count: int = Field(default=0, title="有效互动次数")
    last_interaction_time: int = Field(default=0, title="最后交互时间戳")
    memory_count: int = Field(default=0, title="记忆条数(deprecated)")
    tags: Optional[str] = Field(default="[]", title="用户标签(deprecated)")
    # ── 关系引擎：可解释性 + 预算 ──
    last_delta: int = Field(default=0, title="上次变更量")
    last_reason: str = Field(default="", max_length=32, title="上次变更原因码")
    last_eval_at: int = Field(default=0, title="上次结算时间戳")
    daily_gain: int = Field(default=0, title="当日已加")
    daily_loss: int = Field(default=0, title="当日已扣(绝对值)")
    daily_ymd: str = Field(default="", max_length=10, title="当日日期(YYYY-MM-DD)")
    last_positive_interact_at: int = Field(default=0, title="最近一次正向互动时间戳")
    # ── 双边相处契约与私聊互惠追踪 ──
    interaction_vibe: str = Field(default="", max_length=160, title="双边相处印象")
    shared_callbacks: str = Field(default="[]", sa_column=Column(Text, default="[]"))
    last_vibe_distill_count: int = Field(default=0, title="上次提炼相处印象时的互动次数")
    last_proactive_dm_at: int = Field(default=0, title="上次主动私聊时间戳")
    dm_unanswered_streak: int = Field(default=0, title="连续未获回复的主动私聊次数")

    @property
    def relationship_level(self) -> str:
        """关系等级中文名。**转调 ``relationship.zones``**，不再自划档。

        历史上这里、``self_cognition``、人设卡、README 各有一套区间，同一分数四种翻译。
        """
        from gsuid_core.ai_core.relationship.zones import level_name_of

        return level_name_of(self.favorability)

    @classmethod
    @with_read_session
    async def get_user_favorability(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
        persona_name: str,
    ) -> Optional["UserFavorability"]:
        """
        获取用户好感度信息

        Args:
            session: 数据库会话
            user_id: 用户ID
            bot_id: 机器人ID

        Returns:
            UserFavorability 对象，如果不存在则返回 None
        """
        stmt = select(cls).where(and_(cls.user_id == user_id, cls.bot_id == bot_id, cls.persona_name == persona_name))
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_read_session
    async def get_any_favorability(
        cls,
        session: AsyncSession,
        user_id: str,
        persona_name: str = "",
        bot_id: str = "",
    ) -> Optional["UserFavorability"]:
        """跨 bot 取该用户**最近有活动**的那行（控制台「bot_id 留空」入口）。

        ``persona_name`` 空串表示不筛人格（控制台场景）；非空则只看该人格的行。

        写侧以 (user_id, bot_id) 为键，同一个人会有多行。留空**不是**要取 ``bot_id=''``
        那行：实盘真实 bot_id 是 onebot / HTTP / web，按空串查必然落空。

        排序不能用 id 定新鲜度：闲置衰减是批量 UPDATE，只写 favorability / last_reason /
        last_delta，不碰 ``last_eval_at``，所以大量历史行 ``last_eval_at`` 恒为 0，
        而它们的 id 往往比真实 bot 的行大（只按 id 兜底会选到 ``bot_id=''`` 的陈旧行）。
        ``last_interaction_time`` 才是「谁在真的被结算」的旁证，三级并列才用 id 收口，
        保证同一查询重复调用返回同一行。
        """
        stmt = select(cls).where(col(cls.user_id) == user_id)
        if persona_name:
            stmt = stmt.where(col(cls.persona_name) == persona_name)
        if bot_id:
            stmt = stmt.where(col(cls.bot_id) == bot_id)
        stmt = stmt.order_by(
            col(cls.last_eval_at).desc(),
            col(cls.last_interaction_time).desc(),
            col(cls.id).desc(),
        )
        result = await session.execute(stmt)
        return result.scalars().first()

    @classmethod
    @with_read_session
    async def list_favorability(
        cls,
        session: AsyncSession,
        *,
        bot_id: str = "",
        persona_name: str = "",
        keyword: str = "",
        offset: int = 0,
        limit: int = 100,
    ) -> tuple[List["UserFavorability"], int]:
        """控制台花名册。分数从高到低，同分再按最近结算、再按 id。

        ``bot_id`` 与 ``keyword`` 空串表示不筛选。``keyword`` 只匹配
        ``user_id`` 和 ``user_name``，其中的 ``%`` / ``_`` 按字面量。
        """
        page_limit = limit if 1 <= limit <= 200 else 100
        page_offset = offset if offset > 0 else 0
        conds: List[ColumnElement[bool]] = []
        bot = bot_id.strip()
        if bot:
            conds.append(col(cls.bot_id) == bot)
        pname = persona_name.strip()
        if pname:
            conds.append(col(cls.persona_name) == pname)
        kw = keyword.strip()
        if kw:
            pattern = f"%{escape_like(kw)}%"
            conds.append(
                or_(
                    col(cls.user_id).like(pattern, escape="\\"),
                    col(cls.user_name).like(pattern, escape="\\"),
                )
            )
        count_stmt = select(func.count()).select_from(cls)
        list_stmt = select(cls)
        if conds:
            filt = and_(*conds)
            count_stmt = count_stmt.where(filt)
            list_stmt = list_stmt.where(filt)
        raw_total = (await session.execute(count_stmt)).scalar_one()
        total = raw_total if isinstance(raw_total, int) else 0
        list_stmt = (
            list_stmt.order_by(
                col(cls.favorability).desc(),
                col(cls.last_eval_at).desc(),
                col(cls.id).desc(),
            )
            .offset(page_offset)
            .limit(page_limit)
        )
        rows = (await session.execute(list_stmt)).scalars().all()
        return list(rows), total

    @classmethod
    @with_read_session
    async def list_at_least(
        cls,
        session: AsyncSession,
        min_score: int,
        *,
        persona_name: str,
        limit: int = 50,
    ) -> List["UserFavorability"]:
        """分数不低于 ``min_score`` 的行，高分在前。自主行动用它圈关心对象。"""
        page_limit = limit if 1 <= limit <= 200 else 50
        stmt = (
            select(cls)
            .where(and_(col(cls.favorability) >= min_score, col(cls.persona_name) == persona_name))
            .order_by(col(cls.favorability).desc(), col(cls.last_interaction_time).desc(), col(cls.id).desc())
            .limit(page_limit)
        )
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    @with_session
    async def create_user_favorability(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
        persona_name: str,
        user_name: str = "",
    ) -> int:
        """
        创建用户好感度记录

        Args:
            session: 数据库会话
            user_id: 用户ID
            bot_id: 机器人ID
            user_name: 用户名

        Returns:
            插入成功的行数
        """
        try:
            await session.merge(
                cls(
                    user_id=user_id,
                    bot_id=bot_id,
                    persona_name=persona_name,
                    user_name=user_name or user_id,
                    favorability=0,
                    interaction_count=0,
                    last_interaction_time=int(time.time()),
                )
            )
            await session.commit()
            logger.info(i18n_t("log.ai.userfavorability_created_user_favorability_creat", user_id=user_id))
            return 1
        except Exception as e:
            logger.exception(i18n_t("log.ai.userfavorability_create_user_favorability_fail", e=e))
            return 0

    @classmethod
    async def get_or_create_user_favorability(
        cls,
        user_id: str,
        bot_id: str,
        persona_name: str,
        user_name: str = "",
    ) -> "UserFavorability":
        """
        获取或创建用户好感度记录

        Args:
            user_id: 用户ID
            bot_id: 机器人ID
            user_name: 用户名

        Returns:
            UserFavorability 对象
        """
        existing = await cls.get_user_favorability(user_id, bot_id, persona_name)
        if existing:
            return existing

        # 创建新记录
        await cls.create_user_favorability(user_id, bot_id, persona_name, user_name)
        result = await cls.get_user_favorability(user_id, bot_id, persona_name)
        if result is None:
            raise ValueError(f"Failed to create user favorability record for {user_id}")
        return result

    @classmethod
    @with_read_session
    async def get_scores_for(
        cls,
        session: AsyncSession,
        user_ids: List[str],
        bot_id: str,
        persona_name: str,
    ) -> Dict[str, int]:
        """批量取一组用户的分数（``user_id -> favorability``）。

        装配层每轮要判「本 scope 内谁是高好感」，逐个查会打出 N 次往返。
        缺记录的用户不出现在返回值里（调用方按「未打分」处理）。
        """
        if not user_ids:
            return {}
        stmt = select(cls).where(
            and_(
                col(cls.user_id).in_(list(set(user_ids))),
                col(cls.bot_id) == bot_id,
                col(cls.persona_name) == persona_name,
            )
        )
        rows = (await session.execute(stmt)).scalars().all()
        # 同 (user_id,bot_id) 若存在历史重复行，取分数绝对值最大的那条（与去重迁移同口径）
        best: Dict[str, int] = {}
        for row in rows:
            uid = str(row.user_id)
            if uid not in best or abs(row.favorability) > abs(best[uid]):
                best[uid] = row.favorability
        return best

    @classmethod
    @with_read_session
    async def get_all_user_favorability(
        cls,
        session: AsyncSession,
        bot_id: str,
        persona_name: str,
    ) -> List["UserFavorability"]:
        """
        获取所有用户的好感度信息

        Args:
            session: 数据库会话
            bot_id: 机器人ID

        Returns:
            用户好感度列表
        """
        try:
            stmt = select(cls).where(and_(cls.bot_id == bot_id, cls.persona_name == persona_name))
            result = await session.execute(stmt)
            records = result.scalars().all()
            return list(records)
        except Exception as e:
            logger.exception(i18n_t("log.ai.userfavorability_get_user_favorability", e=e))
            return []

    @classmethod
    @with_read_session
    async def get_top_favorability_users(
        cls,
        session: AsyncSession,
        bot_id: str,
        persona_name: str,
        limit: int = 10,
    ) -> List["UserFavorability"]:
        """
        获取好感度最高的用户列表

        Args:
            session: 数据库会话
            bot_id: 机器人ID
            limit: 返回数量限制

        Returns:
            好感度最高的用户列表
        """
        try:
            stmt = (
                select(cls)
                .where(and_(cls.bot_id == bot_id, cls.persona_name == persona_name))
                .order_by(col(cls.favorability).desc())
                .limit(limit)
            )
            result = await session.execute(stmt)
            records = result.scalars().all()
            return list(records)
        except Exception as e:
            logger.exception(i18n_t("log.ai.userfavorability_get_high_favorability_fail", e=e))
            return []

    @classmethod
    @with_session
    async def decay_idle_toward_neutral(
        cls,
        session: AsyncSession,
        step: int,
        idle_before_ts: int,
    ) -> int:
        """让**闲置**用户的关系温度向中性(0)回归一个步长（每日 job 调用）。

        语义变更：旧实现每天打全表，活跃用户被「每轮 +1」立刻补回，等于只惩罚
        「聊完就走」的人，对天天水群的人没写。现在只衰减
        ``last_positive_interact_at < idle_before_ts`` 的行——活跃用户不衰减，
        也不会因水群而升档。

        正值降 step、负值升 step、跨 0 直接归 0；``step<=0`` 不衰减。
        返回受影响行数（近似，两条 UPDATE 之和）。
        """
        if step <= 0:
            return 0
        idle = col(cls.last_positive_interact_at) < idle_before_ts
        # 用 case 表达式（SQLite / PostgreSQL 均可移植；func.max/min 的 2 参标量形态在 PG 上是聚合，会报错）：
        # 正值 favor>step → favor-step，否则(0<favor≤step)归 0；负值对称。跨 0 直接落 0。
        dec = (
            update(cls)
            .where(and_(col(cls.favorability) > 0, idle))
            .values(
                favorability=case((col(cls.favorability) > step, col(cls.favorability) - step), else_=0),
                last_reason="decay.idle",
                last_delta=-step,
            )
        )
        inc = (
            update(cls)
            .where(and_(col(cls.favorability) < 0, idle))
            .values(
                favorability=case((col(cls.favorability) < -step, col(cls.favorability) + step), else_=0),
                last_reason="decay.idle",
                last_delta=step,
            )
        )
        r1 = await session.execute(dec)
        r2 = await session.execute(inc)
        n1 = r1.rowcount if isinstance(r1, CursorResult) else 0
        n2 = r2.rowcount if isinstance(r2, CursorResult) else 0
        return n1 + n2

    @property
    def shared_callbacks_list(self) -> List[str]:
        """``shared_callbacks`` 的 JSON 解析（坏 JSON 按空处理）。"""
        import json

        if not self.shared_callbacks:
            return []
        try:
            parsed = json.loads(self.shared_callbacks)
        except (json.JSONDecodeError, TypeError):
            return []
        return [str(x) for x in parsed] if isinstance(parsed, list) else []

    @classmethod
    @with_session
    async def update_dyadic_contract(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
        persona_name: str,
        *,
        vibe: Optional[str],
        callbacks: Optional[List[str]],
        distill_count: int,
    ) -> None:
        """蒸馏计数必写；vibe/callbacks 为 None 时保留原值。"""
        import json

        values: Dict[str, object] = {"last_vibe_distill_count": distill_count}
        if vibe is not None:
            values["interaction_vibe"] = vibe
        if callbacks is not None:
            values["shared_callbacks"] = json.dumps(callbacks, ensure_ascii=False)
        stmt = (
            update(cls)
            .where(
                and_(
                    col(cls.user_id) == user_id,
                    col(cls.bot_id) == bot_id,
                    col(cls.persona_name) == persona_name,
                )
            )
            .values(**values)
        )
        await session.execute(stmt)

    @classmethod
    @with_read_session
    async def list_by_persona(cls, session: AsyncSession, persona_name: str) -> List["UserFavorability"]:
        stmt = select(cls).where(col(cls.persona_name) == persona_name).order_by(col(cls.id))
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    @with_read_session
    async def count_by_persona(cls, session: AsyncSession, persona_name: str) -> int:
        stmt = select(func.count()).select_from(cls).where(col(cls.persona_name) == persona_name)
        raw = (await session.execute(stmt)).scalar_one()
        return raw if isinstance(raw, int) else 0

    @classmethod
    @with_session
    async def delete_by_persona(cls, session: AsyncSession, persona_name: str) -> int:
        """人格重置：删掉该人格对所有用户、所有 bot 的关系行（含相处契约）。"""
        result = await session.execute(delete(cls).where(col(cls.persona_name) == persona_name))
        await session.commit()
        return result.rowcount if isinstance(result, CursorResult) else 0

    @classmethod
    @with_session
    async def restore_rows(cls, session: AsyncSession, rows: List["UserFavorability"]) -> int:
        """还原备份行。自增 id 交给数据库重新分配，避免撞上其他人格新写入的行。"""
        fresh = [cls.model_validate(row.model_dump(exclude={"id"})) for row in rows]
        session.add_all(fresh)
        await session.commit()
        return len(fresh)

    @classmethod
    @with_session
    async def dedupe_user_bot_rows(cls, session: AsyncSession) -> int:
        """合并同 ``(user_id, bot_id, persona_name)`` 的历史重复行，返回删除的行数。

        保留策略：分数**绝对值最大**的那行（保住已积累的关系强度），
        其余删除。唯一约束创建前必须先跑，否则建索引会失败。
        """
        rows = (await session.execute(select(cls))).scalars().all()
        keep: Dict[tuple[str, str, str], "UserFavorability"] = {}
        victims: List[int] = []
        for row in rows:
            key = (str(row.user_id), str(row.bot_id), str(row.persona_name))
            if key not in keep:
                keep[key] = row
                continue
            best = keep[key]
            loser, winner = (best, row) if abs(row.favorability) > abs(best.favorability) else (row, best)
            keep[key] = winner
            if loser.id is not None:
                victims.append(loser.id)
        if not victims:
            return 0
        await session.execute(delete(cls).where(col(cls.id).in_(victims)))
        await session.commit()
        return len(victims)

    @classmethod
    @with_session
    async def apply_settlement(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
        persona_name: str,
        *,
        new_score: int,
        delta: int,
        reason: str,
        now_ts: int,
        daily_ymd: str,
        daily_gain: int,
        daily_loss: int,
        bump_interaction: bool,
        refresh_positive: bool,
        user_name: str = "",
    ) -> None:
        """把一次结算结果落库（引擎的唯一写路径，一次 UPDATE）。

        ``interaction_count`` 只在**有效互动**时 +1：管理侧 set 不再冒充互动，
        否则「衰减 / 管理设定」和「聊了一句」在计数上分不清。
        """
        record = await cls.get_or_create_user_favorability(user_id, bot_id, persona_name, user_name)
        values: Dict[str, Any] = {
            "favorability": new_score,
            "last_delta": delta,
            "last_reason": reason,
            "last_eval_at": now_ts,
            "daily_ymd": daily_ymd,
            "daily_gain": daily_gain,
            "daily_loss": daily_loss,
        }
        if bump_interaction:
            values["interaction_count"] = record.interaction_count + 1
            values["last_interaction_time"] = now_ts
        if refresh_positive:
            values["last_positive_interact_at"] = now_ts
        stmt = (
            update(cls)
            .where(
                and_(
                    col(cls.user_id) == user_id,
                    col(cls.bot_id) == bot_id,
                    col(cls.persona_name) == persona_name,
                )
            )
            .values(**values)
        )
        await session.execute(stmt)
        await session.commit()

    @classmethod
    @with_session
    async def record_proactive_dm_sent(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
        persona_name: str,
        now_ts: int,
    ) -> bool:
        """登记一次主动私聊发出：刷新时间戳并把未回连击 +1。

        只 UPDATE 既有行、绝不建行——建行会把未打分用户翻成「已打分 0 分」，
        语义从「没有依据」变成「陌生人」。
        """
        stmt = (
            update(cls)
            .where(
                and_(
                    col(cls.user_id) == user_id,
                    col(cls.bot_id) == bot_id,
                    col(cls.persona_name) == persona_name,
                )
            )
            .values(
                last_proactive_dm_at=now_ts,
                dm_unanswered_streak=col(cls.dm_unanswered_streak) + 1,
            )
        )
        result = await session.execute(stmt)
        return bool(isinstance(result, CursorResult) and result.rowcount > 0)

    @classmethod
    @with_session
    async def reset_dm_unanswered(
        cls,
        session: AsyncSession,
        user_id: str,
        bot_id: str,
        persona_name: str,
    ) -> None:
        """用户回了私聊 → 清零未回连击（互惠退避解除）。"""
        stmt = (
            update(cls)
            .where(
                and_(
                    col(cls.user_id) == user_id,
                    col(cls.bot_id) == bot_id,
                    col(cls.persona_name) == persona_name,
                    col(cls.dm_unanswered_streak) > 0,
                )
            )
            .values(dm_unanswered_streak=0)
        )
        await session.execute(stmt)

    @classmethod
    @with_read_session
    async def get_dm_unanswered_streaks(
        cls,
        session: AsyncSession,
        user_ids: List[str],
        persona_name: str,
    ) -> Dict[str, int]:
        """一组用户在该人格下的未回连击（跨 bot_id 取最大值）。"""
        if not user_ids:
            return {}
        stmt = (
            select(col(cls.user_id), func.max(col(cls.dm_unanswered_streak)))
            .where(
                and_(
                    col(cls.user_id).in_(list(set(user_ids))),
                    col(cls.persona_name) == persona_name,
                )
            )
            .group_by(col(cls.user_id))
        )
        result = await session.execute(stmt)
        out: Dict[str, int] = {}
        for row in result.all():
            uid = str(row[0])
            streak = int(row[1]) if row[1] is not None else 0
            out[uid] = streak
        return out

    @classmethod
    @with_session
    async def reassign_legacy_persona(cls, session: AsyncSession, default_persona: str) -> tuple[int, int]:
        """把 ``persona_name=""`` 的存量行归入默认人格。返回 ``(改名数, 冲突删除数)``。

        目标 (user_id, bot_id, default) 已有行时保留 ``|favorability|`` 大的一方：
        存量行更大则删已有行后把存量行改名，否则直接删存量行。
        """
        legacy = list((await session.execute(select(cls).where(col(cls.persona_name) == ""))).scalars().all())
        if not legacy:
            return 0, 0
        owned_rows = list(
            (await session.execute(select(cls).where(col(cls.persona_name) == default_persona))).scalars().all()
        )
        owned = {(str(r.user_id), str(r.bot_id)): r for r in owned_rows}
        updated = 0
        deleted = 0
        for row in legacy:
            key = (str(row.user_id), str(row.bot_id))
            existing = owned.get(key)
            if existing is None:
                row.persona_name = default_persona
                session.add(row)
                owned[key] = row
                updated += 1
                continue
            if abs(row.favorability) > abs(existing.favorability):
                if existing.id is not None:
                    await session.execute(delete(cls).where(col(cls.id) == existing.id))
                row.persona_name = default_persona
                session.add(row)
                owned[key] = row
            else:
                if row.id is not None:
                    await session.execute(delete(cls).where(col(cls.id) == row.id))
            deleted += 1
        await session.commit()
        return updated, deleted


# 进程级建表标记：与全局 create_all 的启动时序解耦（RAG 初始化在后台线程，
# 可能早于/晚于 create_all，故首次读写前自建表，参考 state_store._ensure_table）。
_knowledge_table_ensured = False


class AIKnowledgeChunk(SQLModel, table=True):
    """手动知识库的 **SQL 真值源**（分片粒度，1 行 = 1 个 Qdrant point）。

    背景：控制台手动知识历史上**只存在于 Qdrant**，无磁盘/SQL 真值源——换嵌入模型、
    本地向量库目录损坏或迁移中断都可能永久丢数据；列表分页又因 Qdrant local 不支持
    offset 而退化为 O(n) 全量 scroll。本表把手动知识的结构化内容沉到 SQL：

    - **持久性**：向量库丢失后可从本表全量重嵌（见 ``rag/knowledge.reconcile_manual_knowledge``）。
    - **分页**：列表/检索走 SQL 原生 offset/limit（治 P5）。
    - **文档维度**：``doc_id`` 把一篇长文切出的多个分片聚合，支持整篇删除/导出（治 P3）。

    插件知识（``source="plugin"``）的真值源是插件代码 + ``_ENTITIES``，不入本表。
    """

    __table_args__ = {"extend_existing": True}

    # 逻辑 ID：文档分片为 ``{doc_id}#{chunk_index}``，单条手动知识为 uuid4。
    # 与 Qdrant payload["id"] 一致；Qdrant point id = get_point_id(逻辑ID)（UUID5）。
    id: str = Field(primary_key=True, max_length=160, title="逻辑ID")
    doc_id: str = Field(default="", index=True, max_length=128, title="文档ID")
    chunk_index: int = Field(default=0, title="分片序号")
    title: str = Field(default="", max_length=512, title="标题")
    content: str = Field(sa_column=Column(Text, nullable=False), title="正文")
    tags: str = Field(default="[]", title="标签(JSON 字符串)")
    source: str = Field(default="manual", index=True, max_length=32, title="来源")
    plugin: str = Field(default="manual", max_length=64, title="所属插件/分组")
    qdrant_id: str = Field(default="", index=True, max_length=64, title="向量点ID")
    content_hash: str = Field(default="", max_length=64, title="内容哈希")
    # 切法变更要能重切，chunk 0 留原文。旧库由 startup.exec_list 补列。
    origin: str = Field(default="", sa_column=Column(Text, nullable=False), title="原文")
    chunker_id: str = Field(default="", max_length=32, title="切法")
    created_at: int = Field(default_factory=lambda: int(time.time()), title="创建时间戳")
    updated_at: int = Field(default_factory=lambda: int(time.time()), title="更新时间戳")

    # ───────── 序列化助手 ─────────
    def tags_list(self) -> List[str]:
        try:
            v = json.loads(self.tags)
            return [str(t) for t in v] if isinstance(v, list) else []
        except Exception:
            return []

    def to_dict(self) -> Dict[str, Any]:
        """API / 导出输出形状（兼容旧手动知识字段，附带 doc_id/chunk_index 扩展）。"""
        return {
            "id": self.id,
            "doc_id": self.doc_id,
            "chunk_index": self.chunk_index,
            "plugin": self.plugin,
            "title": self.title,
            "content": self.content,
            "tags": self.tags_list(),
            "source": self.source,
        }

    # ───────── 建表（与启动时序解耦） ─────────
    @classmethod
    async def ensure_table(cls) -> None:
        global _knowledge_table_ensured
        if _knowledge_table_ensured:
            return
        try:
            from gsuid_core.utils.database.base_models import engine

            async with engine.begin() as conn:
                # 表名是类名小写。写错键会 KeyError，except 仍把已确保标记设成真。
                await conn.run_sync(
                    cls.metadata.create_all,
                    tables=[cls.metadata.tables["aiknowledgechunk"]],
                    checkfirst=True,
                )
            _knowledge_table_ensured = True
        except Exception as e:
            logger.warning(i18n_t("log.ai.kb_aiknowledgechunk_table_check_fail", e=e))
            _knowledge_table_ensured = True

    # ───────── CRUD ─────────
    @classmethod
    async def upsert_many(cls, rows: List["AIKnowledgeChunk"]) -> int:
        """按主键幂等 upsert（merge）一批分片，返回写入行数。"""
        if not rows:
            return 0
        await cls.ensure_table()
        from gsuid_core.utils.database.base_models import _UPSERT_CHUNK

        step = _UPSERT_CHUNK
        for start in range(0, len(rows), step):
            await cls._merge_chunk(rows[start : start + step])
        return len(rows)

    @classmethod
    @with_session
    async def _merge_chunk(cls, session: AsyncSession, rows: List["AIKnowledgeChunk"]) -> None:
        for row in rows:
            await session.merge(row)

    @classmethod
    async def get_by_id(cls, entity_id: str) -> Optional["AIKnowledgeChunk"]:
        await cls.ensure_table()
        from gsuid_core.utils.database.base_models import async_maker

        async with async_maker() as session:
            result = await session.execute(select(cls).where(cls.id == entity_id))
            return result.scalars().first()

    @classmethod
    async def list_by_doc(cls, doc_id: str) -> List["AIKnowledgeChunk"]:
        """一篇文档的全部分片，按序号排列。"""
        await cls.ensure_table()
        from gsuid_core.utils.database.base_models import async_maker

        async with async_maker() as session:
            stmt = select(cls).where(col(cls.doc_id) == doc_id).order_by(col(cls.chunk_index), col(cls.id))
            return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def list_page(
        cls,
        source: str = "manual",
        doc_id: Optional[str] = None,
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[Sequence["AIKnowledgeChunk"], int]:
        """SQL 原生分页（治 P5 的 O(n) scroll）。``source="all"`` 不限来源。"""
        await cls.ensure_table()
        from sqlalchemy import func

        from gsuid_core.utils.database.base_models import async_maker

        conds: List[Any] = []
        if source and source != "all":
            conds.append(cls.source == source)
        if doc_id:
            conds.append(cls.doc_id == doc_id)

        async with async_maker() as session:
            count_stmt = select(func.count()).select_from(cls)
            list_stmt = select(cls)
            for c in conds:
                count_stmt = count_stmt.where(c)
                list_stmt = list_stmt.where(c)
            total = (await session.execute(count_stmt)).scalar() or 0
            list_stmt = list_stmt.order_by(col(cls.doc_id), col(cls.chunk_index)).offset(offset).limit(limit)
            rows = list((await session.execute(list_stmt)).scalars().all())
            return rows, int(total)

    @classmethod
    async def iter_all(cls, source: str = "manual") -> List["AIKnowledgeChunk"]:
        """取全部行（导出/对账用）。``source="all"`` 不限来源。"""
        await cls.ensure_table()
        from gsuid_core.utils.database.base_models import async_maker

        async with async_maker() as session:
            stmt = select(cls)
            if source and source != "all":
                stmt = stmt.where(cls.source == source)
            return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def id_set(cls, source: str = "manual") -> Set[str]:
        """取全部逻辑 ID 集合（对账：判断 Qdrant 里哪些点尚未沉到 SQL）。"""
        await cls.ensure_table()
        from gsuid_core.utils.database.base_models import async_maker

        async with async_maker() as session:
            stmt = select(cls.id)
            if source and source != "all":
                stmt = stmt.where(cls.source == source)
            return {row[0] for row in (await session.execute(stmt)).all()}

    @classmethod
    async def delete_ids(cls, ids: List[str]) -> int:
        if not ids:
            return 0
        await cls.ensure_table()
        from gsuid_core.utils.database.base_models import _UPSERT_CHUNK

        step = _UPSERT_CHUNK
        for start in range(0, len(ids), step):
            await cls._delete_id_chunk(ids[start : start + step])
        return len(ids)

    @classmethod
    @with_session
    async def _delete_id_chunk(cls, session: AsyncSession, ids: List[str]) -> None:
        await session.execute(delete(cls).where(col(cls.id).in_(ids)))

    @classmethod
    async def delete_doc(cls, doc_id: str) -> List[str]:
        """删除整篇文档的全部分片，返回被删分片的 qdrant_id 列表（供清理向量）。"""
        await cls.ensure_table()
        return await cls._delete_doc(doc_id)

    @classmethod
    @with_session
    async def _delete_doc(cls, session: AsyncSession, doc_id: str) -> List[str]:
        rows = (await session.execute(select(cls).where(cls.doc_id == doc_id))).scalars().all()
        qids = [r.qdrant_id for r in rows if r.qdrant_id]
        if rows:
            # delete().where 只收 ColumnElement，裸比较在这里是 bool。
            await session.execute(delete(cls).where(col(cls.doc_id) == doc_id))
        return qids

    @classmethod
    async def delete_by_source(cls, source: str) -> tuple[int, list[str]]:
        """按来源批量删除分片，返回 (删除行数, 非空 qdrant_id 列表)。"""
        await cls.ensure_table()
        return await cls._delete_by_source(source)

    @classmethod
    @with_session
    async def _delete_by_source(cls, session: AsyncSession, source: str) -> tuple[int, list[str]]:
        rows = (await session.execute(select(cls).where(col(cls.source) == source))).scalars().all()
        qids = [r.qdrant_id for r in rows if r.qdrant_id]
        if rows:
            await session.execute(delete(cls).where(col(cls.source) == source))
        return len(rows), qids


class AIAutonomyActivity(BaseIDModel, table=True):
    """自主行动审计。表名 ``aiautonomyactivity``。

    一行是一次实际跑过的行动（含休息和失败）。作息外跳过不写行。
    """

    __table_args__ = (
        Index("ix_aiautonomyactivity_persona_created", "persona_name", "created_at"),
        Index(
            "ix_aiautonomyactivity_care",
            "persona_name",
            "drive_kind",
            "target_user_id",
            "created_at",
        ),
    )

    persona_name: str = Field(default="", index=True, max_length=128)
    bot_id: str = Field(default="", max_length=64)
    bot_self_id: str = Field(default="", max_length=64)
    drive_kind: str = Field(default="rest", max_length=32)
    target_user_id: str = Field(default="", max_length=64)
    target_session_key: str = Field(default="", max_length=256)
    plugins_used_json: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    steps_json: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    fact_pack_json: str = Field(default="{}", sa_column=Column(Text, nullable=False))
    summary: str = Field(default="", sa_column=Column(Text, nullable=False))
    open_trails_json: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    delivery_mode: str = Field(default="silent_only", max_length=32)
    step_count: int = Field(default=0)
    duration_ms: int = Field(default=0)
    # 空串表示没有可跳转的会话日志（休息，或这条记录更早）。
    session_id: str = Field(default="", max_length=256)
    created_at: float = Field(default=0.0, index=True)

    @classmethod
    @with_session
    async def insert_activity(
        cls,
        session: AsyncSession,
        *,
        persona_name: str,
        bot_id: str,
        bot_self_id: str,
        drive_kind: str,
        target_user_id: str,
        target_session_key: str,
        plugins_used_json: str,
        steps_json: str,
        fact_pack_json: str,
        summary: str,
        open_trails_json: str,
        delivery_mode: str,
        step_count: int,
        duration_ms: int,
        session_id: str,
        created_at: float,
    ) -> int:
        row = cls(
            persona_name=persona_name[:128],
            bot_id=bot_id[:64],
            bot_self_id=bot_self_id[:64],
            drive_kind=drive_kind[:32],
            target_user_id=target_user_id[:64],
            target_session_key=target_session_key[:256],
            plugins_used_json=plugins_used_json,
            steps_json=steps_json,
            fact_pack_json=fact_pack_json,
            summary=summary[:2000],
            open_trails_json=open_trails_json,
            delivery_mode=delivery_mode[:32],
            step_count=step_count,
            duration_ms=duration_ms,
            session_id=session_id[:256],
            created_at=created_at,
        )
        session.add(row)
        await session.flush()
        row_id = row.id
        return row_id if isinstance(row_id, int) else 0

    @classmethod
    @with_read_session
    async def list_recent_by_persona(
        cls,
        session: AsyncSession,
        persona_name: str,
        *,
        limit: int = 20,
    ) -> List["AIAutonomyActivity"]:
        page = limit if 1 <= limit <= 100 else 20
        stmt = (
            select(cls)
            .where(col(cls.persona_name) == persona_name)
            .order_by(col(cls.created_at).desc(), col(cls.id).desc())
            .limit(page)
        )
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    @with_read_session
    async def user_ids_cared_since(
        cls,
        session: AsyncSession,
        persona_name: str,
        since: float,
    ) -> List[str]:
        stmt = (
            select(col(cls.target_user_id))
            .where(
                col(cls.persona_name) == persona_name,
                col(cls.drive_kind) == "care_user",
                col(cls.created_at) >= since,
            )
            .distinct()
        )
        found: List[str] = []
        for raw in (await session.execute(stmt)).scalars().all():
            if isinstance(raw, str) and raw.strip():
                found.append(raw.strip())
        return found

    @classmethod
    @with_read_session
    async def group_topic_stats_since(
        cls,
        session: AsyncSession,
        persona_name: str,
        since: float,
    ) -> dict[str, tuple[float, int]]:
        """返回各群在 ``since`` 之后 ``group_topic`` 的 (最近时间戳, 次数)。"""
        stmt = select(col(cls.target_session_key), col(cls.created_at)).where(
            col(cls.persona_name) == persona_name,
            col(cls.drive_kind) == "group_topic",
            col(cls.created_at) >= since,
        )
        stats: dict[str, tuple[float, int]] = {}
        for raw_key, raw_ts in (await session.execute(stmt)).all():
            if not isinstance(raw_key, str) or not raw_key.startswith("group:"):
                continue
            gid = raw_key[len("group:") :].strip()
            if not gid or isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
                continue
            ts = float(raw_ts)
            if gid in stats:
                prev_ts, prev_cnt = stats[gid]
                stats[gid] = (ts if ts > prev_ts else prev_ts, prev_cnt + 1)
            else:
                stats[gid] = (ts, 1)
        return stats

    @classmethod
    @with_read_session
    async def latest_created_at(
        cls,
        session: AsyncSession,
        persona_name: str,
    ) -> Optional[float]:
        stmt = select(func.max(col(cls.created_at))).where(col(cls.persona_name) == persona_name)
        value = (await session.execute(stmt)).scalar_one_or_none()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    @classmethod
    @with_read_session
    async def read_feed(
        cls,
        session: AsyncSession,
        *,
        persona_name: str,
        limit: int,
        offset: int,
    ) -> tuple[Sequence["AIAutonomyActivity"], int, Sequence["AIAutonomyActivity"], List[str]]:
        """跨人格的最近行动。``latest`` 每人一行；``names`` 不受筛选影响。"""
        page = limit if 1 <= limit <= 100 else 30
        skip = offset if offset > 0 else 0
        name = persona_name.strip()
        conds: List[ColumnElement[bool]] = []
        if name:
            conds.append(col(cls.persona_name) == name)
        count_stmt = select(func.count()).select_from(cls)
        list_stmt = select(cls)
        if conds:
            filt = and_(*conds)
            count_stmt = count_stmt.where(filt)
            list_stmt = list_stmt.where(filt)
        raw_total = (await session.execute(count_stmt)).scalar_one()
        total = raw_total if isinstance(raw_total, int) else 0
        list_stmt = list_stmt.order_by(col(cls.created_at).desc(), col(cls.id).desc()).offset(skip).limit(page)
        items = list((await session.execute(list_stmt)).scalars().all())
        latest = await _latest_activity_rows(session, name)
        names = await _activity_persona_names(session)
        return items, total, latest, names

    @classmethod
    @with_read_session
    async def list_by_persona(cls, session: AsyncSession, persona_name: str) -> List["AIAutonomyActivity"]:
        stmt = select(cls).where(col(cls.persona_name) == persona_name).order_by(col(cls.id))
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    @with_read_session
    async def count_by_persona(cls, session: AsyncSession, persona_name: str) -> int:
        stmt = select(func.count()).select_from(cls).where(col(cls.persona_name) == persona_name)
        raw = (await session.execute(stmt)).scalar_one()
        return raw if isinstance(raw, int) else 0

    @classmethod
    @with_session
    async def delete_by_persona(cls, session: AsyncSession, persona_name: str) -> int:
        result = await session.execute(delete(cls).where(col(cls.persona_name) == persona_name))
        await session.commit()
        return result.rowcount if isinstance(result, CursorResult) else 0

    @classmethod
    @with_session
    async def restore_rows(cls, session: AsyncSession, rows: List["AIAutonomyActivity"]) -> int:
        """还原备份行。自增 id 交给数据库重新分配，避免撞上重置后新写入的行。"""
        fresh = [cls.model_validate(row.model_dump(exclude={"id"})) for row in rows]
        session.add_all(fresh)
        await session.commit()
        return len(fresh)


def first_row_per_persona(rows: Sequence[AIAutonomyActivity]) -> List[AIAutonomyActivity]:
    """同一人格只留第一行。调用方须已按时间、id 倒序。"""
    seen: Set[str] = set()
    found: List[AIAutonomyActivity] = []
    for row in rows:
        if row.persona_name in seen:
            continue
        seen.add(row.persona_name)
        found.append(row)
    return found


async def _activity_persona_names(session: AsyncSession) -> List[str]:
    stmt = select(col(AIAutonomyActivity.persona_name)).distinct().order_by(col(AIAutonomyActivity.persona_name))
    found: List[str] = []
    for raw in (await session.execute(stmt)).scalars().all():
        if isinstance(raw, str) and raw.strip():
            found.append(raw.strip())
    return found


async def _latest_activity_rows(session: AsyncSession, persona_name: str) -> List[AIAutonomyActivity]:
    # 同一秒可能有两行。倒序后 first_row_per_persona 只留 id 更大的那行。
    if persona_name:
        stmt = (
            select(AIAutonomyActivity)
            .where(col(AIAutonomyActivity.persona_name) == persona_name)
            .order_by(col(AIAutonomyActivity.created_at).desc(), col(AIAutonomyActivity.id).desc())
            .limit(1)
        )
        return list((await session.execute(stmt)).scalars().all())
    pair_stmt = select(col(AIAutonomyActivity.persona_name), func.max(col(AIAutonomyActivity.created_at))).group_by(
        col(AIAutonomyActivity.persona_name)
    )
    pairs: List[tuple[str, float]] = []
    for raw in (await session.execute(pair_stmt)).all():
        persona = raw[0]
        stamp = raw[1]
        if isinstance(persona, str) and persona and isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
            pairs.append((persona, float(stamp)))
    if not pairs:
        return []
    matched = (
        select(AIAutonomyActivity)
        .where(tuple_(col(AIAutonomyActivity.persona_name), col(AIAutonomyActivity.created_at)).in_(pairs))
        .order_by(col(AIAutonomyActivity.created_at).desc(), col(AIAutonomyActivity.id).desc())
    )
    return first_row_per_persona(list((await session.execute(matched)).scalars().all()))
