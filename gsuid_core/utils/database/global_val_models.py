import re
import enum
import asyncio
from typing import Any, Dict, List, Tuple, Optional, Sequence, TypedDict
from datetime import date as ymddate, datetime, timedelta
from dataclasses import dataclass

from sqlmodel import Field, Index, col, func, delete, select, update
from sqlalchemy import UniqueConstraint, tuple_, distinct
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Select

from gsuid_core.utils.plugins_config.dashboard_config import DEFAULT_DATA_RETENTION_DAYS

from . import base_models as _base_models
from .base_models import BaseIDModel, with_session, with_read_session, with_session_budget


class CountVal(TypedDict):
    DAU: str
    MAU: str
    DAU_MAU: str
    NewUser: str
    OutUser: str
    DAG: str
    MAG: str
    DAG_MAG: str
    NewGroup: str
    OutGroup: str


class BotTraffic(TypedDict):
    req: int
    max_qps: float
    total_count: int
    total_time: float
    max_time: float
    max_runtime: float
    max_wait_time: float
    max_runtime_func: str


class DashboardTypeStats(TypedDict):
    dau_dag: float
    new: int
    mau: int
    stickiness: float
    out_rate: float


class DataType(enum.Enum):
    GROUP = "group"
    USER = "user"


# on_message() 默认 unique_id=uuid4()；落库 command_name 即该串
_UUID4_COMMAND_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
UUID4_COMMAND_LIKE = "________-____-____-____-____________"
_UUID4_DELETE_ID_CHUNK = 400
_OUTDATE_DELETE_CHUNK = 400
_UUID4_KEY_CHUNK = 100
_ANALYSIS_SNAPSHOT_BUDGET_S = 60.0
_ANALYSIS_CONFLICT_COLS = [
    "date",
    "data_type",
    "target_id",
    "command_name",
    "bot_id",
    "bot_self_id",
]

SummaryKey = Tuple[ymddate, str, str]


@dataclass(frozen=True)
class Uuid4CandidateRow:
    row_id: int
    command_name: str
    date: ymddate
    bot_id: str
    bot_self_id: str


@dataclass(frozen=True)
class AnalysisRemainRow:
    date: ymddate
    bot_id: str
    bot_self_id: str
    data_type: DataType
    target_id: str
    command_count: int


@dataclass(frozen=True)
class AnalysisTypeAgg:
    date: ymddate
    bot_id: str
    bot_self_id: str
    data_type: DataType
    command_sum: int
    distinct_targets: int


@dataclass(frozen=True)
class SummaryPatch:
    date: ymddate
    bot_id: str
    bot_self_id: str
    command: int
    user_count: int
    group_count: int


@dataclass(frozen=True)
class Uuid4CommandPurgeResult:
    deleted: int
    summaries_updated: int


def is_uuid4_command_name(command_name: str) -> bool:
    """on_message 默认 keyword 是 uuid4 标准串，真命令几乎不可能撞上。"""
    return _UUID4_COMMAND_RE.fullmatch(command_name) is not None


def collect_uuid4_analysis_ids(
    rows: Sequence[Uuid4CandidateRow],
) -> tuple[list[int], list[SummaryKey]]:
    ids: list[int] = []
    keys: list[SummaryKey] = []
    seen: set[SummaryKey] = set()
    for row in rows:
        if not is_uuid4_command_name(row.command_name):
            continue
        ids.append(row.row_id)
        key = (row.date, row.bot_id, row.bot_self_id)
        if key not in seen:
            seen.add(key)
            keys.append(key)
    return ids, keys


def aggregate_remain_rows(rows: Sequence[AnalysisRemainRow]) -> list[AnalysisTypeAgg]:
    command_sum: dict[tuple[SummaryKey, DataType], int] = {}
    targets: dict[tuple[SummaryKey, DataType], set[str]] = {}
    for row in rows:
        gk = ((row.date, row.bot_id, row.bot_self_id), row.data_type)
        if gk not in command_sum:
            command_sum[gk] = 0
            targets[gk] = set()
        command_sum[gk] += row.command_count
        targets[gk].add(row.target_id)
    aggs: list[AnalysisTypeAgg] = []
    for gk in command_sum:
        key, dtype = gk
        aggs.append(
            AnalysisTypeAgg(
                date=key[0],
                bot_id=key[1],
                bot_self_id=key[2],
                data_type=dtype,
                command_sum=command_sum[gk],
                distinct_targets=len(targets[gk]),
            )
        )
    return aggs


def merge_type_aggs_to_patches(
    aggs: Sequence[AnalysisTypeAgg],
    affected: Sequence[SummaryKey],
) -> list[SummaryPatch]:
    command_by_key: dict[SummaryKey, int] = {}
    users_by_key: dict[SummaryKey, int] = {}
    groups_by_key: dict[SummaryKey, int] = {}
    for agg in aggs:
        key = (agg.date, agg.bot_id, agg.bot_self_id)
        if agg.data_type == DataType.USER:
            command_by_key[key] = agg.command_sum
            users_by_key[key] = agg.distinct_targets
        elif agg.data_type == DataType.GROUP:
            groups_by_key[key] = agg.distinct_targets
    patches: list[SummaryPatch] = []
    for key in affected:
        command = 0
        if key in command_by_key:
            command = command_by_key[key]
        user_count = 0
        if key in users_by_key:
            user_count = users_by_key[key]
        group_count = 0
        if key in groups_by_key:
            group_count = groups_by_key[key]
        patches.append(
            SummaryPatch(
                date=key[0],
                bot_id=key[1],
                bot_self_id=key[2],
                command=command,
                user_count=user_count,
                group_count=group_count,
            )
        )
    return patches


def _parse_data_type(value: object) -> DataType | None:
    if isinstance(value, DataType):
        return value
    if value == DataType.USER.value:
        return DataType.USER
    if value == DataType.GROUP.value:
        return DataType.GROUP
    return None


def _outdate_cutoff(days: int) -> ymddate | None:
    """计算过期清理的独占截止日；<=0 或超出 date.min 范围返回 None。"""
    if isinstance(days, bool) or days <= 0:
        return None
    today = datetime.now().date()
    if days >= (today - ymddate.min).days:
        return None
    return today - timedelta(days=days)


_DatedStatModel = type["CoreDataSummary"] | type["CoreDataAnalysis"]


@with_read_session
async def _select_outdate_id_batch(
    model: _DatedStatModel,
    session: AsyncSession,
    cutoff: ymddate,
    limit: int,
) -> list[int]:
    stmt = select(col(model.id)).where(col(model.date) < cutoff).limit(limit)
    raw_ids = (await session.execute(stmt)).scalars().all()
    return [row_id for row_id in raw_ids if isinstance(row_id, int) and not isinstance(row_id, bool)]


@with_session
async def _delete_outdate_id_batch(
    model: _DatedStatModel,
    session: AsyncSession,
    ids: Sequence[int],
) -> None:
    await session.execute(delete(model).where(col(model.id).in_(ids)))


async def _delete_outdate_rows(model: _DatedStatModel, days: int) -> None:
    cutoff = _outdate_cutoff(days)
    if cutoff is None:
        return
    while True:
        ids = await _select_outdate_id_batch(model, cutoff, _OUTDATE_DELETE_CHUNK)
        if not ids:
            break
        await _delete_outdate_id_batch(model, ids)
        if len(ids) < _OUTDATE_DELETE_CHUNK:
            break
        await asyncio.sleep(0)


class CoreTraffic(BaseIDModel, table=True):
    __table_args__ = (
        UniqueConstraint(
            "date",
            name="record_traffic",
        ),
        {"extend_existing": True},
    )

    max_qps: float = Field(title="最大QPS", default=0)
    total_count: int = Field(title="总请求次数", default=0)
    total_time: float = Field(title="总耗时", default=0.0)
    max_time: float = Field(title="最大耗时", default=0.0)
    max_runtime: float = Field(title="最大运行耗时", default=0.0)
    max_wait_time: float = Field(title="最大等待耗时", default=0.0)
    max_runtime_func: str = Field(title="最大运行耗时函数", default="")

    date: ymddate = Field(title="日期")


class CoreDataSummary(BaseIDModel, table=True):
    __table_args__ = (
        UniqueConstraint(
            "date",
            "bot_id",
            "bot_self_id",
            name="record_summary",
        ),
        {"extend_existing": True},
    )

    receive: int = Field(title="接收次数", default=0)
    send: int = Field(title="发送次数", default=0)
    command: int = Field(title="指令调用次数", default=0)
    image: int = Field(title="图片生成次数", default=0)
    user_count: int = Field(title="用户数量", default=0)
    group_count: int = Field(title="群聊数量", default=0)
    bot_id: str = Field(title="机器人平台", max_length=64)
    bot_self_id: str = Field(title="机器人自身ID", max_length=64)
    date: ymddate = Field(title="日期")

    @classmethod
    async def delete_outdate(
        cls,
        days: int = DEFAULT_DATA_RETENTION_DAYS,
    ) -> None:
        """按批删除早于 days 天前的统计数据；days <= 0 永久保留。"""
        await _delete_outdate_rows(cls, days)

    @classmethod
    @with_read_session
    async def get_day_trends(
        cls,
        session: AsyncSession,
        bot_id: Optional[str] = None,
        bot_self_id: Optional[str] = None,
    ) -> Dict[str, List[int]]:
        """
        获取最近 46 天（45 天前 ~ 今天）的数据趋势。

        返回一个字典，包含：
        - 全平台 6 列 (receive/send/user_count/group_count/image/command)
        - 指定机器人 6 列（仅当传入了 bot_id 或 bot_self_id）

        优化：原实现跑两次查询（全平台聚合 + 指定机器人全量行），
        合并为一次按 (date, bot_id, bot_self_id) 分组的聚合查询，
        DB 往返从 2 次降到 1 次。
        """
        today = datetime.now().date()
        thirty_days_ago = today - timedelta(days=45)
        date_list = [thirty_days_ago + timedelta(days=i) for i in range(46)]

        # 单次查询：按 (date, bot_id, bot_self_id) 聚合
        # SQLAlchemy 2.0 select() 静态只给 1..10 列 overload, 9 列恰好匹配;
        query: Select = (
            select(
                col(cls.date),
                col(cls.bot_id),
                col(cls.bot_self_id),
            )
            .add_columns(
                func.coalesce(func.sum(cls.receive), 0),
                func.coalesce(func.sum(cls.send), 0),
                func.coalesce(func.sum(cls.user_count), 0),
                func.coalesce(func.sum(cls.group_count), 0),
                func.coalesce(func.sum(cls.image), 0),
                func.coalesce(func.sum(cls.command), 0),
            )
            .where(col(cls.date) >= thirty_days_ago)
            # 含今天。46 天窗口若写成 < today，末日恒为 0，仪表盘最新值和趋势图会掉底。
            # 当日行已由 dirty flush upsert；半天偏低可以留，末日恒 0 不行。
            .where(col(cls.date) <= today)
            .group_by(col(cls.date), col(cls.bot_id), col(cls.bot_self_id))
            .order_by(col(cls.date))
        )
        rows = (await session.execute(query)).all()

        # 在 Python 里按日期分桶：全平台累加 + 单 bot 各自保留
        total_by_date: Dict[Any, List[int]] = {}
        bot_by_date: Dict[Any, List[int]] = {}

        for date_val, row_bot_id, row_bot_self_id, recv, send, ucnt, gcnt, img, cmd in rows:
            # 全平台汇总
            bucket = total_by_date.setdefault(
                date_val,
                [0, 0, 0, 0, 0, 0],
            )
            bucket[0] += recv or 0
            bucket[1] += send or 0
            bucket[2] += ucnt or 0
            bucket[3] += gcnt or 0
            bucket[4] += img or 0
            bucket[5] += cmd or 0

            # 指定机器人命中
            if (bot_id is None or row_bot_id == bot_id) and (bot_self_id is None or row_bot_self_id == bot_self_id):
                bot_by_date[date_val] = [
                    recv or 0,
                    send or 0,
                    ucnt or 0,
                    gcnt or 0,
                    img or 0,
                    cmd or 0,
                ]

        def fill(values_by_date: Dict[Any, List[int]], idx: int) -> List[int]:
            return [(values_by_date[d][idx] if d in values_by_date else 0) for d in date_list]

        result = {
            "all_bots_receive": fill(total_by_date, 0),
            "all_bots_send": fill(total_by_date, 1),
            "all_bots_user_count": fill(total_by_date, 2),
            "all_bots_group_count": fill(total_by_date, 3),
            "all_bots_image": fill(total_by_date, 4),
            "all_bots_command": fill(total_by_date, 5),
        }

        if bot_id is None and bot_self_id is None:
            return result

        result.update(
            {
                "bot_receive": fill(bot_by_date, 0),
                "bot_send": fill(bot_by_date, 1),
                "bot_user_count": fill(bot_by_date, 2),
                "bot_group_count": fill(bot_by_date, 3),
                "bot_image": fill(bot_by_date, 4),
                "bot_command": fill(bot_by_date, 5),
            }
        )
        return result

    @classmethod
    @with_read_session
    async def get_recently_data(
        cls,
        session: AsyncSession,
        recently_day_ago: ymddate,
    ):
        result = select(cls).where(
            cls.date >= recently_day_ago,
        )
        r = await session.execute(result)
        return r.scalars().all()

    @classmethod
    @with_read_session
    async def get_yesterday_data(
        cls,
        session: AsyncSession,
        bot_id: Optional[str] = None,
        bot_self_id: Optional[str] = None,
    ):
        yesterday = datetime.now() - timedelta(days=1)
        result = select(cls).where(
            cls.date == yesterday,
        )
        if bot_id:
            result = result.where(cls.bot_id == bot_id)
        if bot_self_id:
            result = result.where(cls.bot_self_id == bot_self_id)

        r = await session.execute(result)
        return r.scalars().one_or_none()

    @classmethod
    @with_read_session
    async def get_distinct_date_data(
        cls,
        session: AsyncSession,
    ):
        result = select(col(cls.date)).distinct().order_by(col(cls.date).desc())
        r = await session.execute(result)
        return r.scalars().all()

    @classmethod
    @with_read_session
    async def get_all_bots(
        cls,
        session: AsyncSession,
    ):
        """
        获取数据库中所有独立的bot（bot_id - bot_self_id对）
        返回格式: [{"bot_id": "xxx", "bot_self_id": "yyy"}, ...]
        """
        result = (
            select(col(cls.bot_id), col(cls.bot_self_id)).distinct().order_by(col(cls.bot_id), col(cls.bot_self_id))
        )
        r = await session.execute(result)
        rows = r.all()
        return [{"bot_id": row[0], "bot_self_id": row[1]} for row in rows]


class CoreDataAnalysis(BaseIDModel, table=True):
    __table_args__ = (
        UniqueConstraint(
            "date",
            "data_type",
            "target_id",
            "command_name",
            "bot_id",
            "bot_self_id",
            name="record_analysis",
        ),
        Index("ix_query_stats", "data_type", "bot_id", "bot_self_id", "date"),
        {"extend_existing": True},
    )

    data_type: DataType = Field(title="数据类型", default=DataType.USER, index=True, max_length=64)  # user or group
    target_id: str = Field(title="数据ID", index=True, max_length=64)
    command_name: str = Field(title="指令名称", max_length=100)
    command_count: int = Field(title="指令调用次数", default=0)
    date: ymddate = Field(title="日期", index=True)
    bot_id: str = Field(title="机器人平台", index=True, max_length=64)
    bot_self_id: str = Field(title="机器人自身ID", index=True, max_length=64)

    @classmethod
    async def upsert_command_counts(
        cls,
        datas: Sequence["CoreDataAnalysis"],
    ) -> None:
        """按唯一键写入脏格子的 command_count。空列表不写库。"""
        if not datas:
            return
        await cls._upsert_command_counts(datas)

    @classmethod
    @with_session_budget(_ANALYSIS_SNAPSHOT_BUDGET_S)
    async def _upsert_command_counts(
        cls,
        session: AsyncSession,
        datas: Sequence["CoreDataAnalysis"],
    ) -> None:
        del session
        rows = list(datas)
        chunk = _base_models._UPSERT_CHUNK
        for start in range(0, len(rows), chunk):
            await cls._upsert_chunk(
                rows[start : start + chunk],
                ["command_count"],
                _ANALYSIS_CONFLICT_COLS,
            )

    @classmethod
    async def delete_outdate(
        cls,
        days: int = DEFAULT_DATA_RETENTION_DAYS,
    ) -> None:
        """按批删除早于 days 天前的统计数据；days <= 0 永久保留。"""
        await _delete_outdate_rows(cls, days)

    @classmethod
    @with_read_session
    async def get_recently_data(
        cls,
        session: AsyncSession,
        recently_day_ago: ymddate,
    ):
        result = select(cls).where(
            cls.date >= recently_day_ago,
        )
        r = await session.execute(result)
        return r.scalars().all()

    @classmethod
    @with_read_session
    async def get_sp_data(
        cls,
        session: AsyncSession,
        recently_day_ago: ymddate,
        bot_id: Optional[str] = None,
        bot_self_id: Optional[str] = None,
    ):
        result = select(cls).where(
            cls.date == recently_day_ago,
        )
        if bot_id:
            result = result.where(cls.bot_id == bot_id)
        if bot_self_id:
            result = result.where(cls.bot_self_id == bot_self_id)

        r = await session.execute(result)
        return r.scalars().all()

    @classmethod
    @with_read_session
    async def get_daily_command_totals(
        cls,
        session: AsyncSession,
        start_date: ymddate,
        end_date: ymddate,
        bot_id: Optional[str] = None,
        bot_self_id: Optional[str] = None,
    ) -> Dict[str, int]:
        """按日汇总 USER 指令次数（与 /daily/commands 图表口径一致，避免 group 双计）。

        Returns:
            ``{"YYYY-MM-DD": total_count, ...}``，仅含库中有记录的日期。
        """
        query = (
            select(col(cls.date), func.coalesce(func.sum(cls.command_count), 0))
            .where(
                cls.date >= start_date,
                cls.date <= end_date,
                cls.data_type == DataType.USER,
            )
            .group_by(col(cls.date))
        )
        if bot_id:
            query = query.where(cls.bot_id == bot_id)
        if bot_self_id:
            query = query.where(cls.bot_self_id == bot_self_id)

        rows = (await session.execute(query)).all()
        out: Dict[str, int] = {}
        for d, total in rows:
            if isinstance(d, ymddate):
                key = d.strftime("%Y-%m-%d")
            else:
                key = str(d)[:10]
            out[key] = int(total or 0)
        return out

    @classmethod
    @with_read_session
    async def sum_user_commands_between(
        cls,
        session: AsyncSession,
        start_date: ymddate,
        end_date_exclusive: ymddate,
    ) -> Dict[str, int]:
        """按 command_name 汇总 USER 次数。不含 end 当天（当天走内存，避免和落库快照重复加）。

        只返回分组结果，不把用户/群明细拉回进程。
        """
        query = (
            select(col(cls.command_name), func.coalesce(func.sum(cls.command_count), 0))
            .where(
                cls.data_type == DataType.USER,
                cls.date >= start_date,
                cls.date < end_date_exclusive,
            )
            .group_by(col(cls.command_name))
        )
        rows = (await session.execute(query)).all()
        return {str(name): int(total or 0) for name, total in rows if name}

    @classmethod
    @with_read_session
    async def get_target_period_commands(
        cls,
        session: AsyncSession,
        data_type: DataType,
        target_id: str,
        start_date: ymddate,
        end_date: ymddate,
        limit: int = 10,
    ) -> Tuple[str, str, int, List[Tuple[str, int]]]:
        """按群或个人汇总区间内高频插件指令及实际覆盖起止日期。"""
        tid = (target_id or "").strip()
        if not tid or limit <= 0:
            return "", "", 0, []
        conds = (
            col(cls.data_type) == data_type,
            col(cls.target_id) == tid,
            col(cls.date) >= start_date,
            col(cls.date) <= end_date,
        )
        span_row = (
            await session.execute(
                select(
                    func.min(col(cls.date)),
                    func.max(col(cls.date)),
                    func.coalesce(func.sum(col(cls.command_count)), 0),
                ).where(*conds)
            )
        ).first()
        if span_row is None or span_row[0] is None:
            return "", "", 0, []
        min_d = span_row[0].strftime("%Y-%m-%d") if isinstance(span_row[0], ymddate) else str(span_row[0])[:10]
        max_d = span_row[1].strftime("%Y-%m-%d") if isinstance(span_row[1], ymddate) else str(span_row[1])[:10]
        total_cnt = int(span_row[2] or 0)
        cmd_sum = func.coalesce(func.sum(col(cls.command_count)), 0)
        top_stmt = (
            select(col(cls.command_name), cmd_sum)
            .where(*conds)
            .group_by(col(cls.command_name))
            .order_by(cmd_sum.desc())
            .limit(limit)
        )
        top_cmds: List[Tuple[str, int]] = [
            (str(name), int(cnt or 0)) for name, cnt in (await session.execute(top_stmt)).all() if name
        ]
        return min_d, max_d, total_cnt, top_cmds

    @classmethod
    @with_session
    async def purge_uuid4_command_names(
        cls,
        session: AsyncSession,
    ) -> Uuid4CommandPurgeResult:
        """删除 on_message uuid4 伪命令行，并按剩余 USER 维回写 Summary.command。"""
        candidate_stmt = select(cls).where(
            func.length(col(cls.command_name)) == 36,
            col(cls.command_name).like(UUID4_COMMAND_LIKE),
        )
        raw_candidates = (await session.execute(candidate_stmt)).scalars().all()
        candidates: list[Uuid4CandidateRow] = []
        for row in raw_candidates:
            row_id = row.id
            if isinstance(row_id, bool) or not isinstance(row_id, int):
                continue
            candidates.append(
                Uuid4CandidateRow(
                    row_id=row_id,
                    command_name=row.command_name,
                    date=row.date,
                    bot_id=row.bot_id,
                    bot_self_id=row.bot_self_id,
                )
            )
        ids, affected = collect_uuid4_analysis_ids(candidates)
        if not ids:
            return Uuid4CommandPurgeResult(deleted=0, summaries_updated=0)

        deleted = 0
        for offset in range(0, len(ids), _UUID4_DELETE_ID_CHUNK):
            chunk = ids[offset : offset + _UUID4_DELETE_ID_CHUNK]
            result = await session.execute(delete(cls).where(col(cls.id).in_(chunk)))
            deleted += result.rowcount if isinstance(result, CursorResult) else 0

        remain_rows: list[AnalysisRemainRow] = []
        for offset in range(0, len(affected), _UUID4_KEY_CHUNK):
            key_chunk = affected[offset : offset + _UUID4_KEY_CHUNK]
            remain_stmt = select(cls).where(tuple_(col(cls.date), col(cls.bot_id), col(cls.bot_self_id)).in_(key_chunk))
            for row in (await session.execute(remain_stmt)).scalars().all():
                parsed_type = _parse_data_type(row.data_type)
                if parsed_type is None:
                    continue
                remain_rows.append(
                    AnalysisRemainRow(
                        date=row.date,
                        bot_id=row.bot_id,
                        bot_self_id=row.bot_self_id,
                        data_type=parsed_type,
                        target_id=row.target_id,
                        command_count=row.command_count,
                    )
                )

        aggs = aggregate_remain_rows(remain_rows)
        patches = merge_type_aggs_to_patches(aggs, affected)
        updated = 0
        for patch in patches:
            result = await session.execute(
                update(CoreDataSummary)
                .where(
                    col(CoreDataSummary.date) == patch.date,
                    col(CoreDataSummary.bot_id) == patch.bot_id,
                    col(CoreDataSummary.bot_self_id) == patch.bot_self_id,
                )
                .values(
                    command=patch.command,
                    user_count=patch.user_count,
                    group_count=patch.group_count,
                )
            )
            updated += result.rowcount if isinstance(result, CursorResult) else 0
        return Uuid4CommandPurgeResult(deleted=deleted, summaries_updated=updated)

    @classmethod
    @with_read_session
    async def _get_stats_for_type(
        cls,
        session: AsyncSession,
        data_type: DataType,
        today: ymddate,
        thirty_days_ago: ymddate,
        seven_days_ago: ymddate,
        bot_id: Optional[str] = None,
        bot_self_id: Optional[str] = None,
    ) -> DashboardTypeStats:
        # --- DAU/DAG Calculation (This part was correct) ---
        dau_query = select(
            col(cls.date),
            func.count(distinct(col(cls.target_id))).label("daily_count"),
        )
        dau_query = dau_query.where(
            cls.data_type == data_type,
            cls.date >= thirty_days_ago,
            cls.date < today,
        )
        if bot_id:
            dau_query = dau_query.where(cls.bot_id == bot_id)
        if bot_self_id:
            dau_query = dau_query.where(cls.bot_self_id == bot_self_id)

        daily_active_subquery = dau_query.group_by(col(cls.date)).subquery()
        avg_daily_query = select(func.avg(daily_active_subquery.c.daily_count))
        avg_raw = (await session.execute(avg_daily_query)).scalar_one_or_none()
        dau_dag = float(avg_raw) if isinstance(avg_raw, (int, float)) and not isinstance(avg_raw, bool) else 0.0

        twenty_nine_days_ago = today - timedelta(days=29)

        past_targets_query = (
            select(cls.target_id)
            .where(
                cls.data_type == data_type,
                cls.date >= twenty_nine_days_ago,
                cls.date < today,
            )
            .distinct()
        )
        if bot_id:
            past_targets_query = past_targets_query.where(
                cls.bot_id == bot_id,
            )
        if bot_self_id:
            past_targets_query = past_targets_query.where(cls.bot_self_id == bot_self_id)

        new_targets_query = select(func.count(distinct(col(cls.target_id)))).where(
            cls.data_type == data_type,
            cls.date == today,
            col(cls.target_id).not_in(past_targets_query),  # type: ignore
        )
        if bot_id:
            new_targets_query = new_targets_query.where(cls.bot_id == bot_id)
        if bot_self_id:
            new_targets_query = new_targets_query.where(cls.bot_self_id == bot_self_id)

        new_raw = (await session.execute(new_targets_query)).scalar_one()
        new_count = int(new_raw) if isinstance(new_raw, int) and not isinstance(new_raw, bool) else 0

        # --- OU/OG Calculation (Corrected Logic) ---
        recent_active_subquery = (
            select(col(cls.target_id))
            .where(
                cls.data_type == data_type,
                cls.date >= seven_days_ago,
                cls.date < today,
            )
            .distinct()
        )

        if bot_id:
            recent_active_subquery = recent_active_subquery.where(cls.bot_id == bot_id)
        if bot_self_id:
            recent_active_subquery = recent_active_subquery.where(cls.bot_self_id == bot_self_id)

        out_targets_query = select(func.count(distinct(col(cls.target_id)))).where(
            cls.data_type == data_type,
            cls.date >= thirty_days_ago,
            cls.date < today,
            col(cls.target_id).not_in(recent_active_subquery),
        )

        if bot_id:
            out_targets_query = out_targets_query.where(cls.bot_id == bot_id)
        if bot_self_id:
            out_targets_query = out_targets_query.where(cls.bot_self_id == bot_self_id)

        out_raw = (await session.execute(out_targets_query)).scalar_one()
        out_count = int(out_raw) if isinstance(out_raw, int) and not isinstance(out_raw, bool) else 0

        # The denominator query for the rate calculation
        total_targets_in_30_days_query = select(func.count(distinct(col(cls.target_id)))).where(
            cls.data_type == data_type,
            cls.date >= thirty_days_ago,
            cls.date < today,
        )
        if bot_id:
            total_targets_in_30_days_query = total_targets_in_30_days_query.where(cls.bot_id == bot_id)
        if bot_self_id:
            total_targets_in_30_days_query = total_targets_in_30_days_query.where(cls.bot_self_id == bot_self_id)

        mau_raw = (await session.execute(total_targets_in_30_days_query)).scalar_one()
        mau = int(mau_raw) if isinstance(mau_raw, int) and not isinstance(mau_raw, bool) else 0

        stickiness = (dau_dag / mau) * 100 if mau > 0 else 0.0
        out_rate = (out_count / mau * 100) if mau > 0 else 0.0
        return {
            "dau_dag": dau_dag,
            "new": new_count,
            "mau": mau,
            "stickiness": stickiness,
            "out_rate": out_rate,
        }

    @classmethod
    async def calculate_dashboard_metrics(
        cls,
        bot_id: Optional[str] = None,
        bot_self_id: Optional[str] = None,
    ) -> CountVal:
        today = ymddate.today()
        thirty_days_ago = today - timedelta(days=30)
        seven_days_ago = today - timedelta(days=7)

        user_stats = await cls._get_stats_for_type(
            DataType.USER,
            today,
            thirty_days_ago,
            seven_days_ago,
            bot_id,
            bot_self_id,
        )

        # 计算群组相关指标
        group_stats = await cls._get_stats_for_type(
            DataType.GROUP,
            today,
            thirty_days_ago,
            seven_days_ago,
            bot_id,
            bot_self_id,
        )

        # 格式化并返回最终结果
        result_data: CountVal = {
            # 用户侧
            "DAU": f"{user_stats['dau_dag']:.2f}",
            "MAU": str(user_stats["mau"]),
            "DAU_MAU": f"{user_stats['stickiness']:.2f}%",
            "NewUser": str(user_stats["new"]),
            "OutUser": f"{user_stats['out_rate']:.2f}%",
            # 群组侧
            "DAG": f"{group_stats['dau_dag']:.2f}",
            "MAG": str(group_stats["mau"]),
            "DAG_MAG": f"{group_stats['stickiness']:.2f}%",
            "NewGroup": str(group_stats["new"]),
            "OutGroup": f"{group_stats['out_rate']:.2f}%",
        }

        return result_data
