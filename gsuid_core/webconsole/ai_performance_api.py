"""
AI Performance APIs
提供 AI 模块小时级性能统计相关的 RESTful APIs

包括 TTFT、TPS、Token 消耗、工具调用次数等按小时聚合的统计。
"""

from typing import Any, Dict, Optional, TypedDict
from datetime import datetime, timedelta

from fastapi import Depends

from gsuid_core.ai_core.statistics import statistics_manager
from gsuid_core.webconsole.app_app import app
from gsuid_core.webconsole.web_api import require_auth
from gsuid_core.webconsole.session_store import SessionRecord
from gsuid_core.ai_core.statistics.manager import HourlyPerfRangeRow

from ._api_tags import AI_PERF


class HourlyPerfRangeResponse(TypedDict):
    status: int
    msg: str
    data: list[HourlyPerfRangeRow] | None


@app.get("/api/ai/performance/hourly", summary="获取单日小时级性能统计", tags=AI_PERF)
async def get_hourly_performance(
    date: Optional[str] = None,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取按小时分组的 AI 性能统计

    返回指定日期各小时段的 TTFT、TPS、Token 消耗、工具调用次数等。
    按提供商和模型名称分组，DB 基线数据与内存未持久化增量自动合并。

    Args:
        date: 日期字符串，格式为 "YYYY-MM-DD"，默认为今天

    Returns:
        status: 0成功，1失败
        data: 按小时分组的性能统计列表
    """
    try:
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        result = await statistics_manager.get_hourly_performance_by_date(date)
        return {"status": 0, "msg": "ok", "data": result}
    except Exception as e:
        return {
            "status": 1,
            "msg": f"获取小时性能统计失败: {str(e)}",
            "data": None,
        }


@app.get("/api/ai/performance/hourly/range", summary="获取日期范围小时级性能统计", tags=AI_PERF)
async def get_hourly_performance_range(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    _: SessionRecord = Depends(require_auth),
) -> HourlyPerfRangeResponse:
    """获取指定日期范围的小时级性能统计（DB 基线 + 内存未持久化增量合并，含样本数）。"""
    now = datetime.now()
    e_str = end_date or now.strftime("%Y-%m-%d")
    s_str = start_date or (now - timedelta(days=7)).strftime("%Y-%m-%d")
    try:
        datetime.strptime(s_str, "%Y-%m-%d")
        datetime.strptime(e_str, "%Y-%m-%d")
    except ValueError:
        return {"status": 1, "msg": "日期格式错误，应为 YYYY-MM-DD", "data": None}
    rows = await statistics_manager.get_hourly_performance_by_range(s_str, e_str)
    return {"status": 0, "msg": "ok", "data": rows}


@app.get("/api/ai/performance/prefix_breaks", summary="前缀缓存失配原因计数", tags=AI_PERF)
async def get_prefix_break_stats(
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    from gsuid_core.ai_core.prefix_probe import get_prefix_break_counts

    counts = get_prefix_break_counts()
    return {"status": 0, "msg": "ok", "data": counts}
