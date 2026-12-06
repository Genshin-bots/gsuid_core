"""
AI Core Statistics Manager
AI 模块统计管理器

负责收集、聚合和持久化 AI 模块的各类统计数据。
支持每日数据持久化（启动/关闭/零点重置）。
"""

import asyncio
from typing import Any, Dict, List, Literal, Optional, Sequence, TypedDict, NotRequired
from datetime import datetime, timedelta
from collections import Counter, defaultdict
from dataclasses import dataclass

from sqlalchemy.exc import OperationalError, ProgrammingError

from gsuid_core.aps import scheduler
from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.ai_core.statistics.models import (
    AIDailyStatistics,
    AIHeartbeatMetrics,
    AITokenUsageByType,
    AIHourlyPerformance,
    AIRAGMissStatistics,
    AITokenUsageByModel,
    AIRAGDocumentStatistics,
    AIGroupUserActivityStats,
)

from .price import calculate_model_cost
from .dataclass_models import BotState, TokenUsage, HourlyPerformanceEntry

# 小时级性能统计的内存缓冲 key: (date, hour, provider, model_name)
HourlyPerfKey = tuple[str, int, str, str]
_TokenSliceRow = tuple[str, int, int, int, int]
_TypeSliceRow = tuple[str, int, int, int, int, int]
_ERROR_KEYS: tuple[str, ...] = (
    "timeout",
    "rate_limit",
    "network_error",
    "usage_limit",
    "agent_error",
    "api_529_error",
)


class _ModelUsageRow(TypedDict):
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    total_tokens: NotRequired[int]
    cost: float


class _TypeUsageRow(TypedDict):
    type: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    request_count: int
    total_tokens: NotRequired[int]


class _RagState(TypedDict):
    hit: int
    miss: int
    documents: Dict[str, str]


class HourlyPerfRangeRow(TypedDict):
    date: str
    hour: int
    provider: str
    model: str
    request_count: int
    ttft_min_ms: float
    ttft_max_ms: float
    ttft_avg_ms: float
    ttft_sample_count: int
    tps_min: float
    tps_max: float
    tps_avg: float
    tps_sample_count: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    tool_call_count: int


class HeartbeatGroupRow(TypedDict):
    group_id: str
    should_speak_true: int
    should_speak_false: int
    total: int
    conversion_rate: float


class ActiveUserRow(TypedDict):
    group_id: str
    user_id: str
    ai_interaction: int
    message_count: int


class TokenTrendSeriesItem(TypedDict):
    name: str
    total_tokens: int
    total_cost: float
    total_requests: int
    daily_tokens: list[int]
    daily_cost: list[float]
    daily_requests: list[int]


class TokenTrendBreakdownData(TypedDict):
    start_date: str
    end_date: str
    group_by: Literal["model", "type"]
    dates: list[str]
    series: list[TokenTrendSeriesItem]


def _normalize_date_range(
    start_date: str,
    end_date: str,
    max_days: int = 366,
) -> tuple[datetime, datetime, str, str]:
    start = datetime.strptime(start_date, "%Y-%m-%d")
    end = datetime.strptime(end_date, "%Y-%m-%d")
    if start > end:
        start, end = end, start
    if (end - start).days + 1 > max_days:
        start = end - timedelta(days=max_days - 1)
    return start, end, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")


@dataclass(frozen=True, slots=True)
class _DayStatSlice:
    """单日聚合切片，统一承载内存实时态（今日）与数据库历史行。"""

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    user_turn_count: int
    agent_run_count: int
    root_agent_run_count: int
    nested_agent_run_count: int
    user_turn_agent_run_count: int
    user_turn_input_tokens: int
    user_turn_output_tokens: int
    user_turn_cache_read_tokens: int
    user_turn_cache_write_tokens: int
    models: tuple[_TokenSliceRow, ...]
    types: tuple[_TypeSliceRow, ...]
    latency_avg: float
    latency_p95: float
    latency_samples: int
    errors: dict[str, int]
    intents: tuple[int, int, int] = (0, 0, 0)
    triggers: tuple[int, int, int, int] = (0, 0, 0, 0)
    memory: tuple[int, int, int, int, int, int, int, int] = (0, 0, 0, 0, 0, 0, 0, 0)
    rag_hit: int = 0
    rag_miss: int = 0
    heartbeat_true: int = 0
    heartbeat_false: int = 0


def _safe_avg(numerator: float, denominator: int) -> float:
    return round(float(numerator) / float(denominator), 2) if denominator > 0 else 0.0


def _is_missing_table_error(err: BaseException) -> bool:
    """判断异常是否由 AI 表尚未创建引起（如运行期中途开启 AI 总开关）。"""
    if not isinstance(err, (OperationalError, ProgrammingError)):
        return False
    msg = str(err).lower()
    return "no such table" in msg or "does not exist" in msg or "doesn't exist" in msg


async def _try_create_missing_ai_tables() -> bool:
    """AI 总开关已开且遇缺表异常时补建核心/AI 表，失败返回 False。"""
    from gsuid_core.ai_core.configs.ai_config import ai_config

    if not ai_config.get_config("enable").data:
        return False
    logger.warning(i18n_t("log.ai.statisticsmanager_missing_table_create"))
    try:
        from gsuid_core.utils.database.startup import ensure_core_database_tables

        await ensure_core_database_tables()
        return True
    except Exception as create_err:
        logger.exception(i18n_t("log.ai.statisticsmanager_missing_table_create_fail", e=create_err))
        return False


def _errors_from_state(state: BotState) -> dict[str, int]:
    return {key: state.errors[key] for key in _ERROR_KEYS}


def _errors_from_daily_stats(stats: Optional[AIDailyStatistics]) -> dict[str, int]:
    if stats is None:
        return {key: 0 for key in _ERROR_KEYS}
    return {
        "timeout": stats.api_timeout_count or 0,
        "rate_limit": stats.api_rate_limit_count or 0,
        "network_error": stats.api_network_error_count or 0,
        "usage_limit": stats.api_usage_limit_count or 0,
        "agent_error": stats.api_agent_error_count or 0,
        "api_529_error": stats.api_529_count or 0,
    }


def _heartbeat_dict(hb_true: int, hb_false: int) -> dict[str, int | float]:
    total = hb_true + hb_false
    return {
        "should_speak_true": hb_true,
        "should_speak_false": hb_false,
        "conversion_rate": hb_true / total * 100 if total > 0 else 0,
    }


def _memory_stats_dict(src: BotState | AIDailyStatistics) -> dict[str, int]:
    return {
        "observations": src.memory_observations or 0,
        "ingestions": src.memory_ingestions or 0,
        "ingestion_errors": src.memory_ingestion_errors or 0,
        "extraction_errors": src.memory_extraction_errors or 0,
        "retrievals": src.memory_retrievals or 0,
        "entities_created": src.memory_entities_created or 0,
        "edges_created": src.memory_edges_created or 0,
        "episodes_created": src.memory_episodes_created or 0,
    }


def _distribution_dict(
    counts: Sequence[tuple[str, int]],
    *,
    total: Optional[int] = None,
) -> dict[str, dict[str, int | float]]:
    denom = (total if total is not None else sum(v for _, v in counts)) or 1
    return {k: {"count": v, "percentage": v / denom * 100} for k, v in counts}


def _model_usage_row(
    model: str,
    inp: int,
    outp: int,
    cr: int,
    cw: int,
    *,
    include_total: bool = False,
) -> _ModelUsageRow:
    row: _ModelUsageRow = {
        "model": model,
        "input_tokens": inp,
        "output_tokens": outp,
        "cache_read_tokens": cr,
        "cache_write_tokens": cw,
        "cost": calculate_model_cost(model, inp, outp, cr, cw),
    }
    if include_total:
        row["total_tokens"] = inp + outp
    return row


def _type_usage_row(
    chat_type: str,
    inp: int,
    outp: int,
    cr: int,
    cw: int,
    req_count: int = 0,
    *,
    include_total: bool = False,
) -> _TypeUsageRow:
    row: _TypeUsageRow = {
        "type": chat_type,
        "input_tokens": inp,
        "output_tokens": outp,
        "cache_read_tokens": cr,
        "cache_write_tokens": cw,
        "request_count": req_count,
    }
    if include_total:
        row["total_tokens"] = inp + outp
    return row


def _efficiency_dict(src: BotState | AIDailyStatistics) -> dict[str, int | float]:
    if isinstance(src, BotState):
        ut_in = int(src.user_turn_tokens.input_tokens or 0)
        ut_out = int(src.user_turn_tokens.output_tokens or 0)
        ut_cr = int(src.user_turn_tokens.cache_read_tokens or 0)
        ut_cw = int(src.user_turn_tokens.cache_write_tokens or 0)
        total_in = int(src.total_tokens["input"] or 0)
        total_out = int(src.total_tokens["output"] or 0)
    else:
        ut_in = int(src.user_turn_input_tokens or 0)
        ut_out = int(src.user_turn_output_tokens or 0)
        ut_cr = int(src.user_turn_cache_read_tokens or 0)
        ut_cw = int(src.user_turn_cache_write_tokens or 0)
        total_in = int(src.total_input_tokens or 0)
        total_out = int(src.total_output_tokens or 0)
    ut = int(src.user_turn_count or 0)
    ar = int(src.agent_run_count or 0)
    ut_ar = int(src.user_turn_agent_run_count or 0)
    # 回合均耗：用户回合树内 input+output（缓存另计，避免与 input 双重叠加）
    return {
        "user_turn_count": ut,
        "agent_run_count": ar,
        "root_agent_run_count": int(src.root_agent_run_count or 0),
        "nested_agent_run_count": int(src.nested_agent_run_count or 0),
        "user_turn_agent_run_count": ut_ar,
        "user_turn_input_tokens": ut_in,
        "user_turn_output_tokens": ut_out,
        "user_turn_cache_read_tokens": ut_cr,
        "user_turn_cache_write_tokens": ut_cw,
        "avg_tokens_per_user_turn": _safe_avg(ut_in + ut_out, ut),
        "avg_input_tokens_per_user_turn": _safe_avg(ut_in, ut),
        "avg_output_tokens_per_user_turn": _safe_avg(ut_out, ut),
        "avg_tokens_per_agent_run": _safe_avg(total_in + total_out, ar),
        "avg_input_tokens_per_agent_run": _safe_avg(total_in, ar),
        "avg_output_tokens_per_agent_run": _safe_avg(total_out, ar),
        "avg_agent_runs_per_user_turn": _safe_avg(ut_ar, ut),
    }


def _slice_from_live_state(
    b: BotState,
    *,
    rag_hit: int = 0,
    rag_miss: int = 0,
) -> _DayStatSlice:
    hb_true = sum(int(h["should_speak_true"]) for h in b.heartbeats.values())
    hb_false = sum(int(h["should_speak_false"]) for h in b.heartbeats.values())
    return _DayStatSlice(
        input_tokens=b.total_tokens["input"],
        output_tokens=b.total_tokens["output"],
        cache_read_tokens=b.total_tokens["cache_read"],
        cache_write_tokens=b.total_tokens["cache_write"],
        user_turn_count=int(b.user_turn_count or 0),
        agent_run_count=int(b.agent_run_count or 0),
        root_agent_run_count=int(b.root_agent_run_count or 0),
        nested_agent_run_count=int(b.nested_agent_run_count or 0),
        user_turn_agent_run_count=int(b.user_turn_agent_run_count or 0),
        user_turn_input_tokens=int(b.user_turn_tokens.input_tokens or 0),
        user_turn_output_tokens=int(b.user_turn_tokens.output_tokens or 0),
        user_turn_cache_read_tokens=int(b.user_turn_tokens.cache_read_tokens or 0),
        user_turn_cache_write_tokens=int(b.user_turn_tokens.cache_write_tokens or 0),
        models=tuple(
            (m, u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens)
            for m, u in b.token_by_model.items()
        ),
        types=tuple(
            (t, u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens, u.request_count)
            for t, u in b.token_by_type.items()
        ),
        latency_avg=b.latencies.avg,
        latency_p95=b.latencies.p95,
        latency_samples=b.latencies.count,
        errors=_errors_from_state(b),
        intents=(int(b.intents["chat"]), int(b.intents["tool"]), int(b.intents["qa"])),
        triggers=(
            int(b.triggers["mention"]),
            int(b.triggers["keyword"]),
            int(b.triggers["heartbeat"]),
            int(b.triggers["scheduled"]),
        ),
        memory=(
            int(b.memory_observations or 0),
            int(b.memory_ingestions or 0),
            int(b.memory_ingestion_errors or 0),
            int(b.memory_extraction_errors or 0),
            int(b.memory_retrievals or 0),
            int(b.memory_entities_created or 0),
            int(b.memory_edges_created or 0),
            int(b.memory_episodes_created or 0),
        ),
        rag_hit=rag_hit,
        rag_miss=rag_miss,
        heartbeat_true=hb_true,
        heartbeat_false=hb_false,
    )


def _slice_from_db_rows(
    stats: Optional[AIDailyStatistics],
    model_rows: Sequence[AITokenUsageByModel],
    type_rows: Sequence[AITokenUsageByType],
    *,
    rag_row: Optional[AIRAGMissStatistics] = None,
    hb_counts: tuple[int, int] = (0, 0),
) -> _DayStatSlice:
    return _DayStatSlice(
        input_tokens=(stats.total_input_tokens or 0) if stats else 0,
        output_tokens=(stats.total_output_tokens or 0) if stats else 0,
        cache_read_tokens=(stats.total_cache_read_tokens or 0) if stats else 0,
        cache_write_tokens=(stats.total_cache_write_tokens or 0) if stats else 0,
        user_turn_count=int(stats.user_turn_count or 0) if stats else 0,
        agent_run_count=int(stats.agent_run_count or 0) if stats else 0,
        root_agent_run_count=int(stats.root_agent_run_count or 0) if stats else 0,
        nested_agent_run_count=int(stats.nested_agent_run_count or 0) if stats else 0,
        user_turn_agent_run_count=int(stats.user_turn_agent_run_count or 0) if stats else 0,
        user_turn_input_tokens=int(stats.user_turn_input_tokens or 0) if stats else 0,
        user_turn_output_tokens=int(stats.user_turn_output_tokens or 0) if stats else 0,
        user_turn_cache_read_tokens=int(stats.user_turn_cache_read_tokens or 0) if stats else 0,
        user_turn_cache_write_tokens=int(stats.user_turn_cache_write_tokens or 0) if stats else 0,
        models=tuple(
            (
                row.model_name,
                row.input_tokens or 0,
                row.output_tokens or 0,
                row.cache_read_tokens or 0,
                row.cache_write_tokens or 0,
            )
            for row in model_rows
        ),
        types=tuple(
            (
                row.chat_type,
                row.input_tokens or 0,
                row.output_tokens or 0,
                row.cache_read_tokens or 0,
                row.cache_write_tokens or 0,
                row.request_count or 0,
            )
            for row in type_rows
        ),
        latency_avg=(stats.avg_latency or 0.0) if stats else 0.0,
        latency_p95=(stats.p95_latency or 0.0) if stats else 0.0,
        latency_samples=int(stats.latency_sample_count or 0) if stats else 0,
        errors=_errors_from_daily_stats(stats),
        intents=(
            int(stats.intent_chat_count or 0) if stats else 0,
            int(stats.intent_tool_count or 0) if stats else 0,
            int(stats.intent_qa_count or 0) if stats else 0,
        ),
        triggers=(
            int(stats.trigger_mention_count or 0) if stats else 0,
            int(stats.trigger_keyword_count or 0) if stats else 0,
            int(stats.trigger_heartbeat_count or 0) if stats else 0,
            int(stats.trigger_scheduled_count or 0) if stats else 0,
        ),
        memory=(
            int(stats.memory_observations or 0) if stats else 0,
            int(stats.memory_ingestions or 0) if stats else 0,
            int(stats.memory_ingestion_errors or 0) if stats else 0,
            int(stats.memory_extraction_errors or 0) if stats else 0,
            int(stats.memory_retrievals or 0) if stats else 0,
            int(stats.memory_entities_created or 0) if stats else 0,
            int(stats.memory_edges_created or 0) if stats else 0,
            int(stats.memory_episodes_created or 0) if stats else 0,
        ),
        rag_hit=int(rag_row.hit_count or 0) if rag_row else 0,
        rag_miss=int(rag_row.miss_count or 0) if rag_row else 0,
        heartbeat_true=hb_counts[0],
        heartbeat_false=hb_counts[1],
    )


def _day_slice_row(date_str: str, sl: _DayStatSlice, *, include_cache: bool) -> dict[str, object]:
    d_cost = round(sum(calculate_model_cost(m, inp, outp, cr, cw) for m, inp, outp, cr, cw in sl.models), 6)
    row: dict[str, object] = {
        "date": date_str,
        "input_tokens": sl.input_tokens,
        "output_tokens": sl.output_tokens,
    }
    if include_cache:
        row["cache_read_tokens"] = sl.cache_read_tokens
        row["cache_write_tokens"] = sl.cache_write_tokens
    row.update(
        {
            "total_tokens": sl.input_tokens + sl.output_tokens,
            "total_cost": d_cost,
            "user_turn_count": sl.user_turn_count,
            "agent_run_count": sl.agent_run_count,
            "user_turn_agent_run_count": sl.user_turn_agent_run_count,
            "avg_tokens_per_user_turn": _safe_avg(
                sl.user_turn_input_tokens + sl.user_turn_output_tokens, sl.user_turn_count
            ),
            "avg_tokens_per_agent_run": _safe_avg(sl.input_tokens + sl.output_tokens, sl.agent_run_count),
            "avg_agent_runs_per_user_turn": _safe_avg(sl.user_turn_agent_run_count, sl.user_turn_count),
        }
    )
    if include_cache:
        row.update(
            {
                "root_agent_run_count": sl.root_agent_run_count,
                "nested_agent_run_count": sl.nested_agent_run_count,
                "avg_latency": round(sl.latency_avg, 3),
                "p95_latency": round(sl.latency_p95, 3),
                "latency_samples": sl.latency_samples,
                "error_total": sum(sl.errors.values()),
                "intent_chat": sl.intents[0],
                "intent_tool": sl.intents[1],
                "intent_qa": sl.intents[2],
                "trigger_mention": sl.triggers[0],
                "trigger_keyword": sl.triggers[1],
                "trigger_heartbeat": sl.triggers[2],
                "trigger_scheduled": sl.triggers[3],
                "rag_hit_count": sl.rag_hit,
                "rag_miss_count": sl.rag_miss,
                "heartbeat_should_speak_true": sl.heartbeat_true,
                "heartbeat_should_speak_false": sl.heartbeat_false,
                "memory_observations": sl.memory[0],
                "memory_ingestions": sl.memory[1],
                "memory_ingestion_errors": sl.memory[2],
                "memory_extraction_errors": sl.memory[3],
                "memory_retrievals": sl.memory[4],
                "memory_entities_created": sl.memory[5],
                "memory_edges_created": sl.memory[6],
                "memory_episodes_created": sl.memory[7],
            }
        )
    return row


class StatisticsManager:
    """
    AI 模块统计管理器
    负责收集、聚合和持久化 AI 模块的各类统计数据。
    """

    _instance: Optional["StatisticsManager"] = None
    INTENT_MAP = {"闲聊": "chat", "工具": "tool", "问答": "qa"}

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        self._initialized = True
        self._bot_state: BotState = BotState()  # 全局统计状态
        self._today: str = datetime.now().strftime("%Y-%m-%d")
        self._rag: _RagState = {"hit": 0, "miss": 0, "documents": {}}
        # Why: 启动期 _persist_loop 可能在 load_today_data_from_db 完成前抢先 fire,
        # 未加载前必须先完成回载再写库, 避免空状态覆盖当日历史数据。
        self._loaded: bool = False
        # Why: _persist_loop 与日切 _scheduled_ai_core_reset 共享锁并按事件循环懒绑定
        self._persist_lock: Optional[asyncio.Lock] = None
        self._persist_lock_loop: Optional[asyncio.AbstractEventLoop] = None
        # 小时级性能统计（内存缓冲, 只保留尚未持久化的增量）
        # key: (date, hour, provider, model_name)
        self._hourly_perf: Dict[HourlyPerfKey, HourlyPerformanceEntry] = defaultdict(HourlyPerformanceEntry)

    def _get_persist_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._persist_lock is None or self._persist_lock_loop is not loop:
            self._persist_lock = asyncio.Lock()
            self._persist_lock_loop = loop
        return self._persist_lock

    def _reset_daily_counters(self) -> None:
        """重置每日计数器"""
        self._bot_state = BotState()
        self._rag["hit"] = 0
        self._rag["miss"] = 0
        # _hourly_perf 不在此清空: key 自带日期维度, persist 成功即出队,
        # 此刻仍残留的只可能是落库失败的增量, 保留到下一轮 persist 重试即可。

    def record_hourly_performance(
        self,
        provider: str,
        model_name: str,
        ttft_ms: float = 0.0,
        tps: float = 0.0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        tool_call_count: int = 0,
    ) -> None:
        """记录一次模型请求的小时级性能统计

        Args:
            provider: 模型提供商标识（如 openai、anthropic）
            model_name: 模型名称
            ttft_ms: 首字延迟（毫秒），0 表示本次无有效样本
            tps: 每秒生成 Token 数，0 表示本次无有效样本
            input_tokens: 输入 Token 数
            output_tokens: 输出 Token 数
            cache_read_tokens: 缓存读取 Token 数
            cache_write_tokens: 缓存写入 Token 数
            tool_call_count: 本次请求中的工具调用次数
        """
        now = datetime.now()
        key: HourlyPerfKey = (now.strftime("%Y-%m-%d"), now.hour, provider, model_name)
        self._hourly_perf[key].update(
            ttft_ms=ttft_ms,
            tps=tps,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            tool_call_count=tool_call_count,
        )

    @staticmethod
    def _hourly_entry_to_dict(provider: str, model: str, entry: HourlyPerformanceEntry) -> Dict[str, Any]:
        """将一条小时级聚合转换为 API 返回的 provider 维度字典"""
        return {
            "provider": provider,
            "model": model,
            "request_count": entry.request_count,
            "ttft_min_ms": entry.ttft_ms_min,
            "ttft_max_ms": entry.ttft_ms_max,
            "ttft_avg_ms": entry.ttft_ms_avg,
            "ttft_sample_count": entry.ttft_sample_count,
            "tps_min": entry.tps_min,
            "tps_max": entry.tps_max,
            "tps_avg": entry.tps_avg,
            "tps_sample_count": entry.tps_sample_count,
            "input_tokens": entry.input_tokens,
            "output_tokens": entry.output_tokens,
            "cache_read_tokens": entry.cache_read_tokens,
            "cache_write_tokens": entry.cache_write_tokens,
            "tool_call_count": entry.tool_call_count,
        }

    @staticmethod
    def _hourly_row_to_entry(row: AIHourlyPerformance) -> HourlyPerformanceEntry:
        """将 DB 行还原为内存聚合结构，便于与内存增量复用同一套合并逻辑"""
        return HourlyPerformanceEntry(
            request_count=row.request_count,
            ttft_ms_min=row.ttft_min_ms,
            ttft_ms_max=row.ttft_max_ms,
            ttft_ms_sum=row.ttft_sum_ms,
            ttft_sample_count=row.ttft_sample_count,
            tps_min=row.tps_min,
            tps_max=row.tps_max,
            tps_sum=row.tps_sum,
            tps_sample_count=row.tps_sample_count,
            input_tokens=row.input_tokens,
            output_tokens=row.output_tokens,
            cache_read_tokens=row.cache_read_tokens,
            cache_write_tokens=row.cache_write_tokens,
            tool_call_count=row.tool_call_count,
        )

    def record_token_usage(
        self,
        model_name: str,
        chat_type: str,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        request_count: int = 1,
    ) -> None:
        """记录 Token 使用量与真实模型请求数"""
        req_n = max(0, request_count)
        self._bot_state.token_by_model[model_name.lower()].add(
            input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, req_n
        )
        self._bot_state.token_by_type[chat_type.lower()].add(
            input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, req_n
        )
        self._bot_state.total_tokens.update(
            input=input_tokens,
            output=output_tokens,
            cache_read=cache_read_tokens,
            cache_write=cache_write_tokens,
        )
        self._bot_state.dirty = True

    def record_agent_run(
        self,
        *,
        owns_user_turn: bool,
        under_user_turn: bool,
        is_nested: bool,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> None:
        """记录一次 Agent Run 的效率计数，并按需归入 User Turn 树。

        Args:
            owns_user_turn: 本 run 是否为用户回合 root（主人格交互新建 user_turn_id）
            under_user_turn: 是否挂在某用户回合树下（含 root 自身与同步嵌套）
            is_nested: 是否为嵌套 run（subagent / capability 等）
            input_tokens / output_tokens / cache_*: 本 run 自身 usage（不含子 run）
        """
        s = self._bot_state
        s.agent_run_count += 1
        if is_nested:
            s.nested_agent_run_count += 1
        else:
            s.root_agent_run_count += 1
        if owns_user_turn:
            s.user_turn_count += 1
        if under_user_turn:
            s.user_turn_agent_run_count += 1
            s.user_turn_tokens.add(input_tokens, output_tokens, cache_read_tokens, cache_write_tokens)
        s.dirty = True

    @staticmethod
    def _safe_avg(numerator: float, denominator: int) -> float:
        return _safe_avg(numerator, denominator)

    def _efficiency_from_state(self, s: BotState) -> Dict[str, Any]:
        """从内存 BotState 组装 efficiency 块。"""
        return _efficiency_dict(s)

    def _efficiency_from_daily_stats(self, stats: AIDailyStatistics) -> Dict[str, Any]:
        """从日聚合行组装 efficiency 块。"""
        return _efficiency_dict(stats)

    def record_latency(self, latency: float):
        """记录响应延迟"""
        self._bot_state.latencies.add(latency)
        self._bot_state.dirty = True

    def record_intent(self, intent: str):
        """记录意图"""
        mapped_intent = self.INTENT_MAP[intent] if intent in self.INTENT_MAP else intent
        self._bot_state.intents[mapped_intent] += 1
        self._bot_state.dirty = True

    def record_error(self, error_type: str, message: str = ""):
        """记录错误。message 只进按日事件文件，计数器仍只按类型累加。"""
        self._bot_state.errors[error_type] += 1
        self._bot_state.dirty = True
        try:
            from gsuid_core.ai_core.statistics.error_events import append_error_event

            append_error_event(self._today, error_type, message)
        except Exception as e:
            logger.exception(i18n_t("log.ai.statisticsmanager_append_error_event_fail", e=e))

    def record_trigger(self, trigger_type: str):
        """记录触发方式"""
        self._bot_state.triggers[trigger_type] += 1
        self._bot_state.dirty = True

    def record_heartbeat_decision(self, group_id: str, should_speak: bool):
        """记录 Heartbeat 决策"""
        key = "should_speak_true" if should_speak else "should_speak_false"
        self._bot_state.heartbeats[group_id][key] += 1
        self._bot_state.dirty = True

    def record_activity(
        self,
        group_id: str,
        user_id: Optional[str],
        ai_interaction_count: int,
        message_count: int,
    ):
        """记录用户活动"""
        key = f"{group_id}:{user_id}"
        self._bot_state.activities[key].update(ai_interaction=ai_interaction_count, message=message_count)
        self._bot_state.dirty = True

    def record_rag_hit(self, document_id: str, document_name: str):
        """记录 RAG 命中"""
        self._rag["documents"][document_id] = document_name
        self._rag["hit"] += 1
        self._bot_state.dirty = True

    def record_rag_miss(self):
        """记录 RAG 未命中"""
        self._rag["miss"] += 1
        self._bot_state.dirty = True

    # ==================== 记忆系统统计 ====================

    def record_memory_observation(self, count: int = 1):
        """记录记忆观察入队"""
        self._bot_state.memory_observations += count
        self._bot_state.dirty = True

    def record_memory_ingestion(self, count: int = 1):
        """记录记忆摄入完成"""
        self._bot_state.memory_ingestions += count
        self._bot_state.dirty = True

    def record_memory_ingestion_error(self, count: int = 1):
        """记录记忆摄入失败"""
        self._bot_state.memory_ingestion_errors += count
        self._bot_state.dirty = True

    def record_memory_retrieval(self, count: int = 1):
        """记录记忆检索请求"""
        self._bot_state.memory_retrievals += count
        self._bot_state.dirty = True

    def record_memory_entity_created(self, count: int = 1):
        """记录新建 Entity"""
        self._bot_state.memory_entities_created += count
        self._bot_state.dirty = True

    def record_memory_edge_created(self, count: int = 1):
        """记录新建 Edge"""
        self._bot_state.memory_edges_created += count
        self._bot_state.dirty = True

    def record_memory_episode_created(self, count: int = 1):
        """记录新建 Episode"""
        self._bot_state.memory_episodes_created += count
        self._bot_state.dirty = True

    def record_memory_extraction_error(self, count: int = 1):
        """记录记忆提取失败"""
        self._bot_state.memory_extraction_errors += count
        self._bot_state.dirty = True

    # ==================== 数据查询与聚合 ====================

    def get_summary(self) -> Dict[str, Any]:
        """获取统计摘要"""
        b = self._bot_state
        agg_heartbeats: Counter[str] = Counter()
        for h in b.heartbeats.values():
            agg_heartbeats.update(h)

        active_users = sorted(
            [
                {
                    "group_id": k.split(":")[0],
                    "user_id": k.split(":")[1],
                    "ai_interaction": v["ai_interaction"],
                    "message_count": v["message"],
                }
                for k, v in b.activities.items()
            ],
            key=lambda x: x["ai_interaction"],
            reverse=True,
        )[:20]

        by_model = [
            _model_usage_row(m, u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens)
            for m, u in b.token_by_model.items()
        ]
        by_type = [
            _type_usage_row(
                t,
                u.input_tokens,
                u.output_tokens,
                u.cache_read_tokens,
                u.cache_write_tokens,
                u.request_count,
            )
            for t, u in b.token_by_type.items()
        ]
        rag_hit = self._rag["hit"]
        rag_miss = self._rag["miss"]

        return {
            "date": self._today,
            "token_usage": {
                "total_input_tokens": b.total_tokens["input"],
                "total_output_tokens": b.total_tokens["output"],
                "total_cache_read_tokens": b.total_tokens["cache_read"],
                "total_cache_write_tokens": b.total_tokens["cache_write"],
                "total_cost": round(sum(item["cost"] for item in by_model), 6),
                "by_model": by_model,
                "by_type": by_type,
            },
            "latency": {"avg": b.latencies.avg, "p95": b.latencies.p95},
            "intent_distribution": _distribution_dict(
                [(k, b.intents[k]) for k in ("chat", "tool", "qa")],
                total=sum(b.intents.values()),
            ),
            "errors": {**_errors_from_state(b), "total": sum(b.errors.values())},
            "heartbeat": _heartbeat_dict(agg_heartbeats["should_speak_true"], agg_heartbeats["should_speak_false"]),
            "trigger_distribution": _distribution_dict(
                sorted(b.triggers.items(), key=lambda kv: kv[1], reverse=True),
            ),
            "rag": {
                "hit_count": rag_hit,
                "miss_count": rag_miss,
                "hit_rate": rag_hit / (rag_hit + rag_miss or 1) * 100,
            },
            "memory": _memory_stats_dict(b),
            "efficiency": self._efficiency_from_state(b),
            "active_users": active_users,
        }

    # ==================== 数据库持久化 ====================

    async def _load_today_data_unlocked(
        self,
        *,
        update_today: bool = False,
        allow_create_tables: bool = True,
    ) -> bool:
        """原子加载今日统计：全部读入临时对象成功后再合并内存增量并置 _loaded=True。"""
        if self._loaded:
            return True
        if update_today:
            self._today = datetime.now().strftime("%Y-%m-%d")

        today = self._today
        try:
            logger.info(i18n_t("log.ai.statisticsmanager_statistics_today_database_load", today=today))
            db_state = BotState()
            db_rag_hit = 0
            db_rag_miss = 0

            # 1. 加载 AIDailyStatistics
            stats = await AIDailyStatistics.get_daily_stats(today)
            if stats:
                db_state.total_tokens.update(
                    input=stats.total_input_tokens or 0,
                    output=stats.total_output_tokens or 0,
                    cache_read=stats.total_cache_read_tokens or 0,
                    cache_write=stats.total_cache_write_tokens or 0,
                )
                db_state.latencies.hydrate(
                    stats.avg_latency or 0.0,
                    stats.p95_latency or 0.0,
                    stats.latency_sample_count or 0,
                )
                db_state.intents.update(
                    chat=stats.intent_chat_count or 0,
                    tool=stats.intent_tool_count or 0,
                    qa=stats.intent_qa_count or 0,
                )
                db_state.errors.update(
                    timeout=stats.api_timeout_count or 0,
                    rate_limit=stats.api_rate_limit_count or 0,
                    api_529_error=stats.api_529_count or 0,
                    network_error=stats.api_network_error_count or 0,
                    usage_limit=stats.api_usage_limit_count or 0,
                    agent_error=stats.api_agent_error_count or 0,
                )
                db_state.triggers.update(
                    mention=stats.trigger_mention_count or 0,
                    keyword=stats.trigger_keyword_count or 0,
                    heartbeat=stats.trigger_heartbeat_count or 0,
                    scheduled=stats.trigger_scheduled_count or 0,
                )
                db_state.memory_observations = stats.memory_observations or 0
                db_state.memory_ingestions = stats.memory_ingestions or 0
                db_state.memory_ingestion_errors = stats.memory_ingestion_errors or 0
                db_state.memory_extraction_errors = stats.memory_extraction_errors or 0
                db_state.memory_retrievals = stats.memory_retrievals or 0
                db_state.memory_entities_created = stats.memory_entities_created or 0
                db_state.memory_edges_created = stats.memory_edges_created or 0
                db_state.memory_episodes_created = stats.memory_episodes_created or 0
                db_state.user_turn_count = stats.user_turn_count or 0
                db_state.agent_run_count = stats.agent_run_count or 0
                db_state.root_agent_run_count = stats.root_agent_run_count or 0
                db_state.nested_agent_run_count = stats.nested_agent_run_count or 0
                db_state.user_turn_agent_run_count = stats.user_turn_agent_run_count or 0
                db_state.user_turn_tokens.add(
                    stats.user_turn_input_tokens or 0,
                    stats.user_turn_output_tokens or 0,
                    stats.user_turn_cache_read_tokens or 0,
                    stats.user_turn_cache_write_tokens or 0,
                )

            # 2. 加载 AITokenUsageByModel / AITokenUsageByType
            for model_row in await AITokenUsageByModel.get_daily_data(date=today):
                db_state.token_by_model[model_row.model_name.lower()].add(
                    model_row.input_tokens or 0,
                    model_row.output_tokens or 0,
                    model_row.cache_read_tokens or 0,
                    model_row.cache_write_tokens or 0,
                )

            for type_row in await AITokenUsageByType.get_daily_data(date=today):
                db_state.token_by_type[type_row.chat_type.lower()].add(
                    type_row.input_tokens or 0,
                    type_row.output_tokens or 0,
                    type_row.cache_read_tokens or 0,
                    type_row.cache_write_tokens or 0,
                    type_row.request_count or 0,
                )

            # 3. 加载 AIHeartbeatMetrics
            for hb_row in await AIHeartbeatMetrics.get_daily_data(date=today):
                db_state.heartbeats[hb_row.group_id].update(
                    should_speak_true=hb_row.should_speak_count or 0,
                    should_speak_false=hb_row.should_not_speak_count or 0,
                )

            # 4. 加载 AIGroupUserActivityStats
            for act_row in await AIGroupUserActivityStats.get_daily_data(date=today):
                db_state.activities[f"{act_row.group_id}:{act_row.user_id}"].update(
                    ai_interaction=act_row.ai_interaction_count or 0,
                    message=act_row.message_count or 0,
                )

            # 5. 加载 RAG 统计数据
            rag_data = await AIRAGMissStatistics.get_daily_data(today)
            if rag_data:
                db_rag_hit = rag_data.hit_count or 0
                db_rag_miss = rag_data.miss_count or 0

            # 全部读库成功后再并入加载前已产生的内存增量，杜绝半截污染与重复计数
            db_state.merge(self._bot_state)
            self._bot_state = db_state
            self._rag["hit"] = db_rag_hit + self._rag["hit"]
            self._rag["miss"] = db_rag_miss + self._rag["miss"]
            self._loaded = True
            logger.info(i18n_t("log.ai.statisticsmanager_today_statistics"))
            return True
        except Exception as e:
            if allow_create_tables and _is_missing_table_error(e):
                if await _try_create_missing_ai_tables():
                    return await self._load_today_data_unlocked(update_today=False, allow_create_tables=False)
                return False
            logger.exception(i18n_t("log.ai.statisticsmanager_load_today_data", e=e))
            return False

    async def load_today_data_from_db(
        self,
        *,
        update_today: bool = False,
        allow_create_tables: bool = True,
    ) -> bool:
        """从数据库加载今日数据（幂等，未成功前不污染内存状态）。"""
        async with self._get_persist_lock():
            return await self._load_today_data_unlocked(
                update_today=update_today,
                allow_create_tables=allow_create_tables,
            )

    async def persist_all_stats(self) -> bool:
        """将所有统计数据持久化到数据库。

        - 未完成首次加载前会先重试回载；仍失败则跳过写入以防 0 值覆盖 DB。
        - 无新增增量时跳过空闲写库；失败时恢复 dirty 标记待下轮重试。
        """
        async with self._get_persist_lock():
            if not self._loaded:
                # 运行期中途开 AI 需刷新冻结的 _today；00:00 跳过 + 与日切共锁保证不跨日写串
                if not await self._load_today_data_unlocked(update_today=True):
                    logger.warning(i18n_t("log.ai.statisticsmanager_today_data_skipping_ok"))
                    return False

            has_daily_delta = self._bot_state.dirty
            has_hourly_delta = bool(self._hourly_perf)
            if not has_daily_delta and not has_hourly_delta:
                return True

            if has_daily_delta:
                self._bot_state.dirty = False
                stats_ok = await self._persist_stats()
                rag_ok = await self._persist_rag_stats()
                if not (stats_ok and rag_ok):
                    self._bot_state.dirty = True
                    return False
                return True

            await self._persist_hourly_performance()
            return True

    async def persist_and_reset_daily(self) -> None:
        """日切原子操作: 持久化今日 → 重置内存 → 切换日期并开启新日基线。"""
        async with self._get_persist_lock():
            if not self._loaded:
                await self._load_today_data_unlocked(update_today=False)
            if self._loaded:
                if self._bot_state.dirty:
                    await self._persist_stats()
                    await self._persist_rag_stats()
                elif self._hourly_perf:
                    await self._persist_hourly_performance()
            else:
                logger.warning(i18n_t("log.ai.statisticsmanager_day_rollover_skipping_ok"))
            self._reset_daily_counters()
            self._today = datetime.now().strftime("%Y-%m-%d")
            self._loaded = True

    def _rag_doc_counter(self) -> Counter[str]:
        return Counter(self._rag["documents"].values())

    async def _persist_rag_stats(self) -> bool:
        """持久化 RAG 统计数据到数据库"""
        try:
            today = self._today
            hit = self._rag["hit"]
            miss = self._rag["miss"]
            ok = await AIRAGMissStatistics.upsert_rag_stats(today, hit, miss)

            for doc_name, count in self._rag_doc_counter().items():
                doc_ok = await AIRAGDocumentStatistics.upsert_rag_hit_count(doc_name, count)
                ok = ok and doc_ok
            return ok
        except Exception as e:
            logger.exception(i18n_t("log.ai.statisticsmanager_persist_rag_statistics", e=e))
            return False

    def get_rag_document_stats(self) -> List[Dict[str, Any]]:
        """获取 RAG 文档命中统计"""
        return [{"document_name": name, "hit_count": count} for name, count in self._rag_doc_counter().most_common()]

    async def _persist_stats(self) -> bool:
        """持久化全局统计数据"""
        try:
            s = self._bot_state
            today = self._today

            # 基础统计
            daily_ok = await AIDailyStatistics.upsert_daily_stats(
                date=today,
                total_input_tokens=s.total_tokens["input"],
                total_output_tokens=s.total_tokens["output"],
                total_cache_read_tokens=s.total_tokens["cache_read"],
                total_cache_write_tokens=s.total_tokens["cache_write"],
                avg_latency=s.latencies.avg,
                p95_latency=s.latencies.p95,
                # 样本数一起落库：区间平均延迟按它加权，否则只能拿每日均值取算术平均
                latency_sample_count=s.latencies.count,
                intent_chat_count=s.intents["chat"],
                intent_tool_count=s.intents["tool"],
                intent_qa_count=s.intents["qa"],
                api_timeout_count=s.errors["timeout"],
                api_rate_limit_count=s.errors["rate_limit"],
                api_529_count=s.errors["api_529_error"],
                api_network_error_count=s.errors["network_error"],
                api_usage_limit_count=s.errors["usage_limit"],
                api_agent_error_count=s.errors["agent_error"],
                active_session_count=0,
                avg_messages_per_session=0.0,
                trigger_mention_count=s.triggers["mention"],
                trigger_keyword_count=s.triggers["keyword"],
                trigger_heartbeat_count=s.triggers["heartbeat"],
                trigger_scheduled_count=s.triggers["scheduled"],
                memory_observations=s.memory_observations,
                memory_ingestions=s.memory_ingestions,
                memory_ingestion_errors=s.memory_ingestion_errors,
                memory_extraction_errors=s.memory_extraction_errors,
                memory_retrievals=s.memory_retrievals,
                memory_entities_created=s.memory_entities_created,
                memory_edges_created=s.memory_edges_created,
                memory_episodes_created=s.memory_episodes_created,
                user_turn_count=s.user_turn_count,
                agent_run_count=s.agent_run_count,
                root_agent_run_count=s.root_agent_run_count,
                nested_agent_run_count=s.nested_agent_run_count,
                user_turn_agent_run_count=s.user_turn_agent_run_count,
                user_turn_input_tokens=s.user_turn_tokens.input_tokens,
                user_turn_output_tokens=s.user_turn_tokens.output_tokens,
                user_turn_cache_read_tokens=s.user_turn_tokens.cache_read_tokens,
                user_turn_cache_write_tokens=s.user_turn_tokens.cache_write_tokens,
            )

            # Token 按模型统计 - 批量插入
            token_data = [
                AITokenUsageByModel(
                    date=today,
                    model_name=model_name,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cache_read_tokens=usage.cache_read_tokens,
                    cache_write_tokens=usage.cache_write_tokens,
                )
                for model_name, usage in s.token_by_model.items()
            ]
            if token_data:
                await AITokenUsageByModel.batch_insert_data_with_update(
                    datas=token_data,
                    update_key=["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"],
                    index_elements=["date", "model_name"],
                )

            token_type_data = [
                AITokenUsageByType(
                    date=today,
                    chat_type=chat_type,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cache_read_tokens=usage.cache_read_tokens,
                    cache_write_tokens=usage.cache_write_tokens,
                    request_count=usage.request_count,
                )
                for chat_type, usage in s.token_by_type.items()
            ]
            if token_type_data:
                await AITokenUsageByType.batch_insert_data_with_update(
                    datas=token_type_data,
                    update_key=[
                        "input_tokens",
                        "output_tokens",
                        "cache_read_tokens",
                        "cache_write_tokens",
                        "request_count",
                    ],
                    index_elements=["date", "chat_type"],
                )

            # 活跃统计 - 批量插入
            activity_data = [
                AIGroupUserActivityStats(
                    date=today,
                    group_id=key.split(":", 1)[0] if ":" in key else "",
                    user_id=key.split(":", 1)[1] if ":" in key else key,
                    ai_interaction_count=astats["ai_interaction"],
                    message_count=astats["message"],
                )
                for key, astats in s.activities.items()
            ]
            if activity_data:
                await AIGroupUserActivityStats.batch_insert_data_with_update(
                    datas=activity_data,
                    update_key=["ai_interaction_count", "message_count"],
                    index_elements=["date", "group_id", "user_id"],
                )

            # Heartbeat 指标 - 批量插入
            heartbeat_data = [
                AIHeartbeatMetrics(
                    date=today,
                    group_id=group_id,
                    should_speak_count=hstats["should_speak_true"],
                    should_not_speak_count=hstats["should_speak_false"],
                )
                for group_id, hstats in s.heartbeats.items()
                if hstats["should_speak_true"] or hstats["should_speak_false"]
            ]
            if heartbeat_data:
                await AIHeartbeatMetrics.batch_insert_data_with_update(
                    datas=heartbeat_data,
                    update_key=["should_speak_count", "should_not_speak_count"],
                    index_elements=["date", "group_id"],
                )

            # 小时级性能统计持久化
            await self._persist_hourly_performance()
            return daily_ok

        except Exception as e:
            logger.exception(i18n_t("log.ai.statisticsmanager_persist_statistics", e=e))
            return False

    async def _persist_hourly_performance(self):
        """持久化小时级性能统计到数据库

        upsert 是增量累加语义, 因此成功落库的 key 必须立即出队, 否则下一轮
        定时持久化会把同一份累计值重复累加进 DB（数据成倍膨胀）。
        先 pop 再 await: upsert 期间新到的请求会写入新建的 entry, 不会丢增量;
        落库失败则把增量 merge 回缓冲, 等下一轮重试。
        本方法仅在 _persist_lock 内被调用, 不存在并发的出队/清空。
        """
        for key in list(self._hourly_perf.keys()):
            entry = self._hourly_perf.pop(key)
            date, hour, provider, model_name = key
            try:
                ok = await AIHourlyPerformance.upsert_performance(
                    date=date,
                    hour=hour,
                    provider=provider,
                    model_name=model_name,
                    request_count=entry.request_count,
                    ttft_min_ms=entry.ttft_ms_min,
                    ttft_max_ms=entry.ttft_ms_max,
                    ttft_sum_ms=entry.ttft_ms_sum,
                    ttft_sample_count=entry.ttft_sample_count,
                    tps_min=entry.tps_min,
                    tps_max=entry.tps_max,
                    tps_sum=entry.tps_sum,
                    tps_sample_count=entry.tps_sample_count,
                    input_tokens=entry.input_tokens,
                    output_tokens=entry.output_tokens,
                    cache_read_tokens=entry.cache_read_tokens,
                    cache_write_tokens=entry.cache_write_tokens,
                    tool_call_count=entry.tool_call_count,
                )
            except Exception as e:
                ok = False
                logger.exception(i18n_t("log.ai.aihourlyperformance_update_hourly_performance_fa", e=e))
            if not ok:
                self._hourly_perf[key].merge(entry)
                logger.warning(i18n_t("log.ai.statisticsmanager_write_hourly_performance_fail", key=key))

    async def get_hourly_performance_by_date(self, date: str) -> List[Dict[str, Any]]:
        """获取指定日期的小时级性能统计（DB 基线 + 内存未持久化增量合并）"""
        try:
            merged: Dict[tuple[int, str, str], HourlyPerformanceEntry] = {}
            for row in await AIHourlyPerformance.get_daily_data(date):
                merged[(row.hour, row.provider, row.model_name)] = self._hourly_row_to_entry(row)
            # 内存缓冲只保留尚未持久化的增量, 叠加到 DB 基线上,
            # 既覆盖"今日未到持久化周期"也覆盖"重启后当日 DB 数据"两种场景
            for (d, hour, provider, model), entry in list(self._hourly_perf.items()):
                if d != date:
                    continue
                base = merged.get((hour, provider, model))
                if base is None:
                    base = HourlyPerformanceEntry()
                    merged[(hour, provider, model)] = base
                base.merge(entry)

            result: Dict[int, Dict[str, Any]] = {}
            for (hour, provider, model), entry in merged.items():
                if hour not in result:
                    result[hour] = {"hour": hour, "providers": []}
                result[hour]["providers"].append(self._hourly_entry_to_dict(provider, model, entry))
            for item in result.values():
                item["providers"].sort(key=lambda p: (p["provider"], p["model"]))
            return sorted(result.values(), key=lambda x: x["hour"])
        except Exception as e:
            logger.warning(i18n_t("log.ai.statisticsmanager_query_hourly_performance_fail", e=e))
            return []

    async def get_hourly_performance_by_range(
        self,
        start_date: str,
        end_date: str,
        max_days: int = 366,
    ) -> list[HourlyPerfRangeRow]:
        """闭区间小时级性能统计（DB 基线 + 内存未持久化增量合并，含样本数）。"""
        _, _, start_str, end_str = _normalize_date_range(start_date, end_date, max_days)
        merged: dict[HourlyPerfKey, HourlyPerformanceEntry] = {}
        for row in await AIHourlyPerformance.get_range_data(start_str, end_str):
            merged[(row.date, row.hour, row.provider, row.model_name)] = self._hourly_row_to_entry(row)
        for key, entry in list(self._hourly_perf.items()):
            d, hour, provider, model = key
            if d < start_str or d > end_str:
                continue
            if key in merged:
                merged[key].merge(entry)
            else:
                fresh = HourlyPerformanceEntry()
                fresh.merge(entry)
                merged[key] = fresh

        rows: list[HourlyPerfRangeRow] = []
        for (d, hour, provider, model), entry in sorted(merged.items()):
            rows.append(
                {
                    "date": d,
                    "hour": hour,
                    "provider": provider,
                    "model": model,
                    "request_count": entry.request_count,
                    "ttft_min_ms": entry.ttft_ms_min,
                    "ttft_max_ms": entry.ttft_ms_max,
                    "ttft_avg_ms": entry.ttft_ms_avg,
                    "ttft_sample_count": entry.ttft_sample_count,
                    "tps_min": entry.tps_min,
                    "tps_max": entry.tps_max,
                    "tps_avg": entry.tps_avg,
                    "tps_sample_count": entry.tps_sample_count,
                    "input_tokens": entry.input_tokens,
                    "output_tokens": entry.output_tokens,
                    "cache_read_tokens": entry.cache_read_tokens,
                    "cache_write_tokens": entry.cache_write_tokens,
                    "tool_call_count": entry.tool_call_count,
                }
            )
        return rows

    async def get_daily_token_counts(self, days: int = 60) -> List[Dict[str, Any]]:
        """近 N 天每日 input/output token 汇总，供日历选择器展示。

        返回按日期升序的每日汇总序列，无数据的日期补 0；今日优先读内存实时值。
        """
        days = max(1, min(int(days or 60), 366))
        today = datetime.now().date()
        start = today - timedelta(days=days - 1)
        start_s = start.strftime("%Y-%m-%d")
        end_s = today.strftime("%Y-%m-%d")

        stats_by_date: Dict[str, AIDailyStatistics] = {}
        model_by_date: Dict[str, List[AITokenUsageByModel]] = defaultdict(list)
        try:
            daily_rows, model_rows = await asyncio.gather(
                AIDailyStatistics.get_stats_between(start_s, end_s),
                AITokenUsageByModel.get_data_between(start_s, end_s),
            )
            for row in daily_rows:
                stats_by_date[str(row.date)[:10]] = row
            for m_row in model_rows:
                model_by_date[str(m_row.date)[:10]].append(m_row)
        except Exception:
            # DB 不可用时仍返回连续 0 序列
            pass

        result: List[Dict[str, Any]] = []
        for offset in range(days - 1, -1, -1):
            key = (today - timedelta(days=offset)).strftime("%Y-%m-%d")
            sl = (
                _slice_from_live_state(self._bot_state)
                if self._today and key == self._today
                else _slice_from_db_rows(
                    stats_by_date[key] if key in stats_by_date else None,
                    model_by_date[key],
                    (),
                )
            )
            result.append(_day_slice_row(key, sl, include_cache=False))
        return result

    async def get_summary_by_date(self, date: str) -> Optional[Dict[str, Any]]:
        """从数据库获取指定日期的统计摘要"""
        try:
            rag_data = await AIRAGMissStatistics.get_daily_data(date)
            hit_count = rag_data.hit_count if rag_data else 0
            miss_count = rag_data.miss_count if rag_data else 0
            total = hit_count + miss_count
            hit_rate = (hit_count / total * 100) if total > 0 else 0.0

            stats = await AIDailyStatistics.get_daily_stats(date)
            if not stats:
                return None

            token_by_model_data = await AITokenUsageByModel.get_daily_data(date)
            by_model: List[_ModelUsageRow] = [
                _model_usage_row(
                    t.model_name,
                    t.input_tokens,
                    t.output_tokens,
                    t.cache_read_tokens or 0,
                    t.cache_write_tokens or 0,
                )
                for t in token_by_model_data
            ]

            # 避免前端 AIStatisticsPage.tsx 的 TokenByType 接口拿到 `chat_type` 时回落成 "Unknown"。
            token_by_type_data = await AITokenUsageByType.get_daily_data(date)
            by_type: List[_TypeUsageRow] = [
                _type_usage_row(
                    t.chat_type,
                    t.input_tokens,
                    t.output_tokens,
                    t.cache_read_tokens or 0,
                    t.cache_write_tokens or 0,
                    t.request_count or 0,
                )
                for t in token_by_type_data
            ]

            activity_data = await AIGroupUserActivityStats.get_daily_data(date)
            active_users = [
                {
                    "group_id": a.group_id,
                    "user_id": a.user_id,
                    "ai_interaction": a.ai_interaction_count,
                    "message_count": a.message_count,
                }
                for a in activity_data
            ]

            heartbeat_data = await AIHeartbeatMetrics.get_daily_data(date)
            heartbeat = _heartbeat_dict(
                sum(h.should_speak_count or 0 for h in heartbeat_data),
                sum(h.should_not_speak_count or 0 for h in heartbeat_data),
            )

            return self._daily_stats_to_dict(
                stats,
                hit_count,
                miss_count,
                hit_rate,
                by_model,
                by_type,
                active_users,
                heartbeat,
            )
        except Exception as e:
            logger.warning(i18n_t("log.ai.statisticsmanager_query_historical_statistics_fa", e=e))
            return None

    async def get_token_usage_by_range(
        self,
        start_date: str,
        end_date: str,
        max_days: int = 366,
    ) -> Dict[str, Any]:
        """获取指定时间段（闭区间）的 Token 消耗、效率、延迟、错误与调用/记忆统计。

        返回字段：``start_date`` / ``end_date`` / ``days`` / ``total`` / ``efficiency`` /
        ``daily`` / ``by_model`` / ``by_type`` / ``latency`` / ``errors`` /
        ``intent_distribution`` / ``trigger_distribution`` / ``rag`` / ``heartbeat`` /
        ``memory``。今日走内存实时态、历史走 DB、无数据日补 0。
        """
        start, end, start_str, end_str = _normalize_date_range(start_date, end_date, max_days)

        daily_stats_rows, model_rows, type_rows, rag_rows, hb_rows = await asyncio.gather(
            AIDailyStatistics.get_stats_between(start_str, end_str),
            AITokenUsageByModel.get_data_between(start_str, end_str),
            AITokenUsageByType.get_data_between(start_str, end_str),
            AIRAGMissStatistics.get_data_between(start_str, end_str),
            AIHeartbeatMetrics.get_daily_totals_between(start_str, end_str),
        )

        stats_by_date = {row.date: row for row in daily_stats_rows}
        rag_by_date = {row.date: row for row in rag_rows}
        hb_by_date = {d: (s, ns) for d, s, ns in hb_rows}
        model_by_date: Dict[str, List[AITokenUsageByModel]] = defaultdict(list)
        for row in model_rows:
            model_by_date[row.date].append(row)
        type_by_date: Dict[str, List[AITokenUsageByType]] = defaultdict(list)
        for row in type_rows:
            type_by_date[row.date].append(row)

        daily: List[Dict[str, Any]] = []
        model_acc: Dict[str, TokenUsage] = defaultdict(TokenUsage)
        type_acc: Dict[str, TokenUsage] = defaultdict(TokenUsage)
        total = TokenUsage()
        sum_user_turns = 0
        sum_agent_runs = 0
        sum_root_runs = 0
        sum_nested_runs = 0
        sum_ut_agent_runs = 0
        sum_ut_in = 0
        sum_ut_out = 0
        sum_ut_cr = 0
        sum_ut_cw = 0
        lat_weight_sum = 0.0
        lat_weight_n = 0
        lat_peak = 0.0
        lat_day_avg_sum = 0.0
        lat_day_count = 0
        err_acc: Dict[str, int] = {key: 0 for key in _ERROR_KEYS}
        intent_acc = [0, 0, 0]
        trigger_acc = [0, 0, 0, 0]
        mem_acc = [0, 0, 0, 0, 0, 0, 0, 0]
        sum_rag_hit = 0
        sum_rag_miss = 0
        sum_hb_true = 0
        sum_hb_false = 0

        cur = start
        while cur <= end:
            date_str = cur.strftime("%Y-%m-%d")
            cur += timedelta(days=1)

            sl = (
                _slice_from_live_state(
                    self._bot_state,
                    rag_hit=self._rag["hit"],
                    rag_miss=self._rag["miss"],
                )
                if date_str == self._today
                else _slice_from_db_rows(
                    stats_by_date[date_str] if date_str in stats_by_date else None,
                    model_by_date[date_str],
                    type_by_date[date_str],
                    rag_row=rag_by_date[date_str] if date_str in rag_by_date else None,
                    hb_counts=hb_by_date[date_str] if date_str in hb_by_date else (0, 0),
                )
            )
            daily.append(_day_slice_row(date_str, sl, include_cache=True))
            total.add(sl.input_tokens, sl.output_tokens, sl.cache_read_tokens, sl.cache_write_tokens)
            sum_user_turns += sl.user_turn_count
            sum_agent_runs += sl.agent_run_count
            sum_root_runs += sl.root_agent_run_count
            sum_nested_runs += sl.nested_agent_run_count
            sum_ut_agent_runs += sl.user_turn_agent_run_count
            sum_ut_in += sl.user_turn_input_tokens
            sum_ut_out += sl.user_turn_output_tokens
            sum_ut_cr += sl.user_turn_cache_read_tokens
            sum_ut_cw += sl.user_turn_cache_write_tokens
            if sl.latency_samples > 0:
                lat_weight_sum += sl.latency_avg * sl.latency_samples
                lat_weight_n += sl.latency_samples
            if sl.latency_avg > 0:
                lat_day_avg_sum += sl.latency_avg
                lat_day_count += 1
            lat_peak = max(lat_peak, sl.latency_p95)
            for err_k, err_v in sl.errors.items():
                err_acc[err_k] += err_v
            for idx in range(3):
                intent_acc[idx] += sl.intents[idx]
            for idx in range(4):
                trigger_acc[idx] += sl.triggers[idx]
            for idx in range(8):
                mem_acc[idx] += sl.memory[idx]
            sum_rag_hit += sl.rag_hit
            sum_rag_miss += sl.rag_miss
            sum_hb_true += sl.heartbeat_true
            sum_hb_false += sl.heartbeat_false
            for model_name, m_in, m_out, m_cr, m_cw in sl.models:
                model_acc[model_name].add(m_in, m_out, m_cr, m_cw)
            for type_name, t_in, t_out, t_cr, t_cw, t_req in sl.types:
                type_acc[type_name].add(t_in, t_out, t_cr, t_cw, t_req)

        by_model = [
            _model_usage_row(
                model_name,
                u.input_tokens,
                u.output_tokens,
                u.cache_read_tokens,
                u.cache_write_tokens,
                include_total=True,
            )
            for model_name, u in sorted(
                model_acc.items(),
                key=lambda kv: kv[1].input_tokens + kv[1].output_tokens,
                reverse=True,
            )
        ]
        by_type = [
            _type_usage_row(
                type_name,
                u.input_tokens,
                u.output_tokens,
                u.cache_read_tokens,
                u.cache_write_tokens,
                u.request_count,
                include_total=True,
            )
            for type_name, u in sorted(
                type_acc.items(),
                key=lambda kv: kv[1].input_tokens + kv[1].output_tokens,
                reverse=True,
            )
        ]
        rag_total = sum_rag_hit + sum_rag_miss

        return {
            "start_date": start_str,
            "end_date": end_str,
            "days": len(daily),
            "total": {
                "input_tokens": total.input_tokens,
                "output_tokens": total.output_tokens,
                "cache_read_tokens": total.cache_read_tokens,
                "cache_write_tokens": total.cache_write_tokens,
                "total_tokens": total.input_tokens + total.output_tokens,
                "total_cost": round(sum(item["cost"] for item in by_model), 6),
            },
            "efficiency": {
                "user_turn_count": sum_user_turns,
                "agent_run_count": sum_agent_runs,
                "root_agent_run_count": sum_root_runs,
                "nested_agent_run_count": sum_nested_runs,
                "user_turn_agent_run_count": sum_ut_agent_runs,
                "user_turn_input_tokens": sum_ut_in,
                "user_turn_output_tokens": sum_ut_out,
                "user_turn_cache_read_tokens": sum_ut_cr,
                "user_turn_cache_write_tokens": sum_ut_cw,
                "avg_tokens_per_user_turn": _safe_avg(sum_ut_in + sum_ut_out, sum_user_turns),
                "avg_input_tokens_per_user_turn": _safe_avg(sum_ut_in, sum_user_turns),
                "avg_output_tokens_per_user_turn": _safe_avg(sum_ut_out, sum_user_turns),
                "avg_tokens_per_agent_run": _safe_avg(total.input_tokens + total.output_tokens, sum_agent_runs),
                "avg_input_tokens_per_agent_run": _safe_avg(total.input_tokens, sum_agent_runs),
                "avg_output_tokens_per_agent_run": _safe_avg(total.output_tokens, sum_agent_runs),
                "avg_agent_runs_per_user_turn": _safe_avg(sum_ut_agent_runs, sum_user_turns),
            },
            "daily": daily,
            "by_model": by_model,
            "by_type": by_type,
            "latency": {
                "avg": (
                    _safe_avg(lat_weight_sum, lat_weight_n)
                    if lat_weight_n > 0
                    else _safe_avg(lat_day_avg_sum, lat_day_count)
                ),
                "p95": lat_peak,
                # 0 = 区间内全是迁移前的历史行，avg 是按日均估算的
                "samples": lat_weight_n,
            },
            "errors": {**err_acc, "total": sum(err_acc.values())},
            "intent_distribution": _distribution_dict(
                [("chat", intent_acc[0]), ("tool", intent_acc[1]), ("qa", intent_acc[2])]
            ),
            "trigger_distribution": _distribution_dict(
                [
                    ("mention", trigger_acc[0]),
                    ("keyword", trigger_acc[1]),
                    ("heartbeat", trigger_acc[2]),
                    ("scheduled", trigger_acc[3]),
                ]
            ),
            "rag": {
                "hit_count": sum_rag_hit,
                "miss_count": sum_rag_miss,
                "hit_rate": round(sum_rag_hit / rag_total * 100, 2) if rag_total > 0 else 0.0,
            },
            "heartbeat": _heartbeat_dict(sum_hb_true, sum_hb_false),
            "memory": {
                "observations": mem_acc[0],
                "ingestions": mem_acc[1],
                "ingestion_errors": mem_acc[2],
                "extraction_errors": mem_acc[3],
                "retrievals": mem_acc[4],
                "entities_created": mem_acc[5],
                "edges_created": mem_acc[6],
                "episodes_created": mem_acc[7],
            },
        }

    async def get_token_trend_breakdown(
        self,
        start_date: str,
        end_date: str,
        group_by: Literal["model", "type"],
        max_days: int = 366,
    ) -> TokenTrendBreakdownData:
        """按模型或类型返回区间每日 Token/费用/请求趋势（按需懒加载，单表 BETWEEN）。"""
        start, end, start_str, end_str = _normalize_date_range(start_date, end_date, max_days)
        dates: list[str] = []
        cur = start
        while cur <= end:
            dates.append(cur.strftime("%Y-%m-%d"))
            cur += timedelta(days=1)
        date_index = {d: idx for idx, d in enumerate(dates)}
        n_days = len(dates)

        tokens_by_name: dict[str, list[int]] = {}
        cost_by_name: dict[str, list[float]] = {}
        req_by_name: dict[str, list[int]] = {}

        def _ensure(name: str) -> None:
            if name not in tokens_by_name:
                tokens_by_name[name] = [0] * n_days
                cost_by_name[name] = [0.0] * n_days
                req_by_name[name] = [0] * n_days

        if group_by == "model":
            db_rows = await AITokenUsageByModel.get_data_between(start_str, end_str)
            for row in db_rows:
                if row.date == self._today or row.date not in date_index:
                    continue
                idx = date_index[row.date]
                name = row.model_name
                _ensure(name)
                inp = row.input_tokens or 0
                outp = row.output_tokens or 0
                cr = row.cache_read_tokens or 0
                cw = row.cache_write_tokens or 0
                tokens_by_name[name][idx] += inp + outp
                cost_by_name[name][idx] = round(
                    cost_by_name[name][idx] + calculate_model_cost(name, inp, outp, cr, cw),
                    6,
                )
            if self._today in date_index:
                idx = date_index[self._today]
                for name, u in self._bot_state.token_by_model.items():
                    _ensure(name)
                    tokens_by_name[name][idx] += u.input_tokens + u.output_tokens
                    cost_by_name[name][idx] = round(
                        cost_by_name[name][idx]
                        + calculate_model_cost(
                            name, u.input_tokens, u.output_tokens, u.cache_read_tokens, u.cache_write_tokens
                        ),
                        6,
                    )
        else:
            db_type_rows = await AITokenUsageByType.get_data_between(start_str, end_str)
            for row in db_type_rows:
                if row.date == self._today or row.date not in date_index:
                    continue
                idx = date_index[row.date]
                name = row.chat_type
                _ensure(name)
                tokens_by_name[name][idx] += (row.input_tokens or 0) + (row.output_tokens or 0)
                req_by_name[name][idx] += row.request_count or 0
            if self._today in date_index:
                idx = date_index[self._today]
                for name, u in self._bot_state.token_by_type.items():
                    _ensure(name)
                    tokens_by_name[name][idx] += u.input_tokens + u.output_tokens
                    req_by_name[name][idx] += u.request_count

        series: list[TokenTrendSeriesItem] = [
            {
                "name": name,
                "total_tokens": sum(daily_tok),
                "total_cost": round(sum(cost_by_name[name]), 6),
                "total_requests": sum(req_by_name[name]),
                "daily_tokens": daily_tok,
                "daily_cost": cost_by_name[name],
                "daily_requests": req_by_name[name],
            }
            for name, daily_tok in tokens_by_name.items()
        ]
        series.sort(key=lambda item: item["total_tokens"], reverse=True)
        return {
            "start_date": start_str,
            "end_date": end_str,
            "group_by": group_by,
            "dates": dates,
            "series": series,
        }

    async def get_heartbeat_groups_by_range(
        self,
        start_date: str,
        end_date: str,
        max_days: int = 366,
    ) -> list[HeartbeatGroupRow]:
        """按群组聚合闭区间内 Heartbeat 巡检次数（今日走内存避免与 DB 重复）。"""
        _, _, start_str, end_str = _normalize_date_range(start_date, end_date, max_days)
        today_in_range = start_str <= self._today <= end_str
        db_rows = await AIHeartbeatMetrics.get_group_totals_between(
            start_str,
            end_str,
            exclude_date=self._today if today_in_range else None,
        )
        acc: dict[str, list[int]] = {}
        for group_id, speak_cnt, quiet_cnt in db_rows:
            acc[group_id] = [speak_cnt, quiet_cnt]
        if today_in_range:
            for group_id, counts in self._bot_state.heartbeats.items():
                speak_cnt = int(counts["should_speak_true"])
                quiet_cnt = int(counts["should_speak_false"])
                if speak_cnt == 0 and quiet_cnt == 0:
                    continue
                if group_id in acc:
                    acc[group_id][0] += speak_cnt
                    acc[group_id][1] += quiet_cnt
                else:
                    acc[group_id] = [speak_cnt, quiet_cnt]

        rows: list[HeartbeatGroupRow] = []
        for group_id, (speak_cnt, quiet_cnt) in acc.items():
            total = speak_cnt + quiet_cnt
            rows.append(
                {
                    "group_id": group_id,
                    "should_speak_true": speak_cnt,
                    "should_speak_false": quiet_cnt,
                    "total": total,
                    "conversion_rate": round(speak_cnt / total * 100, 2) if total > 0 else 0.0,
                }
            )
        rows.sort(key=lambda item: (item["total"], item["should_speak_true"]), reverse=True)
        return rows

    async def get_active_users_by_range(
        self,
        start_date: str,
        end_date: str,
        limit: int = 50,
        max_days: int = 366,
    ) -> list[ActiveUserRow]:
        """闭区间内按群组/用户聚合活跃排行（SQL 聚合 + 今日内存合并）。"""
        _, _, start_str, end_str = _normalize_date_range(start_date, end_date, max_days)
        safe_limit = max(1, min(limit, 200))
        today_in_range = start_str <= self._today <= end_str
        db_rows = await AIGroupUserActivityStats.get_top_between(
            start_str,
            end_str,
            limit=max(safe_limit * 3, 200),
            exclude_date=self._today if today_in_range else None,
        )
        acc: dict[tuple[str, str], list[int]] = {}
        for group_id, user_id, ai_cnt, msg_cnt in db_rows:
            acc[(group_id, user_id)] = [ai_cnt, msg_cnt]
        if today_in_range:
            for key, astats in self._bot_state.activities.items():
                if ":" in key:
                    group_id, user_id = key.split(":", 1)
                else:
                    group_id, user_id = "", key
                ai_cnt = int(astats["ai_interaction"])
                msg_cnt = int(astats["message"])
                pair = (group_id, user_id)
                if pair in acc:
                    acc[pair][0] += ai_cnt
                    acc[pair][1] += msg_cnt
                else:
                    acc[pair] = [ai_cnt, msg_cnt]

        rows: list[ActiveUserRow] = [
            {
                "group_id": group_id,
                "user_id": user_id,
                "ai_interaction": counts[0],
                "message_count": counts[1],
            }
            for (group_id, user_id), counts in acc.items()
        ]
        rows.sort(key=lambda item: (item["ai_interaction"], item["message_count"]), reverse=True)
        return rows[:safe_limit]

    async def get_efficiency(self, date: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """获取指定日的效率指标；date 为空或今日走内存，历史走 DB。"""
        if date is None or date == self._today:
            return self._efficiency_from_state(self._bot_state)
        stats = await AIDailyStatistics.get_daily_stats(date)
        if not stats:
            return None
        return self._efficiency_from_daily_stats(stats)

    def _daily_stats_to_dict(
        self,
        stats: AIDailyStatistics,
        rag_hit: int = 0,
        rag_miss: int = 0,
        rag_hit_rate: float = 0.0,
        by_model: Optional[Sequence[_ModelUsageRow]] = None,
        by_type: Optional[Sequence[_TypeUsageRow]] = None,
        active_users: Optional[List[Dict[str, Any]]] = None,
        heartbeat: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """将 AIDailyStatistics 转换为字典格式"""
        errors = _errors_from_daily_stats(stats)
        return {
            "date": stats.date,
            "token_usage": {
                "total_input_tokens": stats.total_input_tokens or 0,
                "total_output_tokens": stats.total_output_tokens or 0,
                "total_cache_read_tokens": stats.total_cache_read_tokens or 0,
                "total_cache_write_tokens": stats.total_cache_write_tokens or 0,
                "total_cost": round(sum(item["cost"] for item in (by_model or ())), 6),
                "by_model": list(by_model or ()),
                "by_type": list(by_type or ()),
            },
            "latency": {"avg": stats.avg_latency or 0.0, "p95": stats.p95_latency or 0.0},
            "intent_distribution": _distribution_dict(
                [
                    ("chat", stats.intent_chat_count or 0),
                    ("tool", stats.intent_tool_count or 0),
                    ("qa", stats.intent_qa_count or 0),
                ]
            ),
            "errors": {**errors, "total": sum(errors.values())},
            "trigger_distribution": _distribution_dict(
                [
                    ("mention", stats.trigger_mention_count or 0),
                    ("keyword", stats.trigger_keyword_count or 0),
                    ("heartbeat", stats.trigger_heartbeat_count or 0),
                    ("scheduled", stats.trigger_scheduled_count or 0),
                ]
            ),
            "rag": {"hit_count": rag_hit, "miss_count": rag_miss, "hit_rate": rag_hit_rate},
            "memory": _memory_stats_dict(stats),
            "efficiency": self._efficiency_from_daily_stats(stats),
            "heartbeat": heartbeat or _heartbeat_dict(0, 0),
            "active_users": active_users or [],
        }


# 全局单例
_statistics_manager: Optional[StatisticsManager] = None


def get_statistics_manager() -> StatisticsManager:
    global _statistics_manager
    if _statistics_manager is None:
        _statistics_manager = StatisticsManager()
    return _statistics_manager


statistics_manager = get_statistics_manager()


async def flush_ai_statistics_and_budget() -> None:
    """持久化 AI 统计与预算账本；运行期中途开启 AI 时按需补载基线。"""
    await statistics_manager.persist_all_stats()

    from gsuid_core.ai_core.budget import budget_manager

    if not budget_manager.is_loaded:
        try:
            await budget_manager.ensure_loaded()
        except Exception as e:
            if not (_is_missing_table_error(e) and await _try_create_missing_ai_tables()):
                logger.warning(i18n_t("log.ai.statisticsmanager_budget_load_fail", e=e))
                return
            try:
                await budget_manager.ensure_loaded()
            except Exception as retry_err:
                logger.warning(i18n_t("log.ai.statisticsmanager_budget_load_fail", e=retry_err))
                return
    await budget_manager.flush()


@scheduler.scheduled_job("cron", minute="*/5")
async def _persist_loop():
    """每5分钟将 AI 统计与预算增量持久化，避开 00:00 日切时刻。"""
    from gsuid_core.ai_core.configs.ai_config import ai_config

    if not ai_config.get_config("enable").data:
        return
    now = datetime.now()
    if now.hour == 0 and now.minute == 0:
        return

    await flush_ai_statistics_and_budget()
    logger.debug(i18n_t("log.ai.statisticsmanager_scheduled_persistence_minutes"))
