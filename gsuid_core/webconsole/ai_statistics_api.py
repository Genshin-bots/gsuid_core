"""
AI Statistics APIs
提供 AI 模块统计数据相关的 RESTful APIs

包括 Token 消耗、费用估算、延迟统计、意图分布、Heartbeat 决策等。
"""

from typing import Any, Dict, List, Literal, Optional, TypedDict
from datetime import datetime, timedelta

from fastapi import Depends
from pydantic import Field, BaseModel

from gsuid_core.ai_core.statistics import statistics_manager
from gsuid_core.webconsole.app_app import app
from gsuid_core.webconsole.web_api import require_auth
from gsuid_core.ai_core.statistics.price import calculate_model_cost
from gsuid_core.webconsole.session_store import SessionRecord
from gsuid_core.ai_core.statistics.manager import (
    HeartbeatGroupRow,
    TokenTrendBreakdownData,
)

from ._api_tags import AI_STATS


@app.get("/api/ai/statistics/summary", summary="获取统计数据摘要", tags=AI_STATS)
async def get_ai_statistics_summary(
    date: Optional[str] = None,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取 AI 统计数据摘要

    返回 AI 模块的核心统计数据，包括 Token 消耗、费用、延迟、意图分布等。

    Args:
        date: 日期字符串，格式为 "YYYY-MM-DD"，默认为今天

    Returns:
        status: 0成功，1失败
        data: 统计摘要数据
    """
    try:
        # 如果指定了日期
        if date:
            # 如果是今天，优先从内存获取实时数据
            if date == statistics_manager._today:
                result = statistics_manager.get_summary()
                if result:
                    return {"status": 0, "msg": "ok", "data": result}

            # 如果内存没有，从数据库查询
            result = await statistics_manager.get_summary_by_date(date)
            if result:
                return {"status": 0, "msg": "ok", "data": result}
            return {
                "status": 1,
                "msg": f"未找到 {date} 日期的统计数据",
                "data": None,
            }

        # 没有指定日期时，返回今日内存中的数据
        result = statistics_manager.get_summary()
        if result:
            return {"status": 0, "msg": "ok", "data": result}

        return {
            "status": 1,
            "msg": "未找到统计数据",
            "data": None,
        }
    except Exception as e:
        return {
            "status": 1,
            "msg": f"获取统计数据失败: {str(e)}",
            "data": None,
        }


@app.get("/api/ai/statistics/token-by-model", summary="获取按模型分组的 Token 消耗", tags=AI_STATS)
async def get_token_usage_by_model(
    date: Optional[str] = None,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取按模型分组的 Token 消耗统计

    Args:
        date: 日期字符串，格式为 "YYYY-MM-DD"，默认为今天

    Returns:
        status: 0成功，1失败
        data: 按模型分组的 Token 消耗列表
    """
    try:
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        # 如果是今天，优先从内存获取实时数据
        if date == statistics_manager._today:
            summary = statistics_manager.get_summary()
            return {"status": 0, "msg": "ok", "data": summary.get("token_usage", {}).get("by_model", [])}

        # 如果不是今天，从数据库查询
        summary = await statistics_manager.get_summary_by_date(date)
        if summary:
            return {"status": 0, "msg": "ok", "data": summary.get("token_usage", {}).get("by_model", [])}
        return {"status": 1, "msg": f"未找到 {date} 日期的统计数据", "data": None}
    except Exception as e:
        return {"status": 1, "msg": f"获取 Token 消耗失败: {str(e)}", "data": None}


@app.get(
    "/api/ai/statistics/daily-token-counts",
    summary="近 N 天每日 Token 数（日历）",
    tags=AI_STATS,
)
async def get_daily_token_counts(
    days: int = 60,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """近 N 天每日 input/output token 汇总——供 AI 统计页日期选择器展示。

    Query:
    - ``days``: 回溯天数，默认 60，夹取到 [1, 366]

    ``data`` 为按日期升序列表，每项::

        {date, input_tokens, output_tokens, total_tokens}

    ``input_tokens == 0`` 表示当天无 AI 用量，日历上可禁用。今日读内存实时值。
    """
    try:
        days = max(1, min(int(days or 60), 366))
        data = await statistics_manager.get_daily_token_counts(days)
        return {"status": 0, "msg": "ok", "data": data}
    except Exception as e:
        return {
            "status": 1,
            "msg": f"获取每日 Token 统计失败: {str(e)}",
            "data": [],
        }


@app.get("/api/ai/statistics/token-by-range", summary="获取时间段 Token 消耗统计", tags=AI_STATS)
async def get_token_usage_by_range(
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取指定时间段的 Token 消耗统计

    对 [start_date, end_date] 闭区间逐日聚合，返回时间段总量、按天趋势
    以及跨天的按模型 / 按类型分布。今日数据取内存实时值，历史数据从数据库读取，
    区间内无数据的日期以 0 补齐，保证 daily 序列连续。

    三张表各发一次区间查询（BETWEEN 走 date 索引），回程行在 Python 侧按日期分组，
    往返数与区间长度无关 —— 旧实现逐日查库，90 天档要 180 次往返。

    延迟与错误也在同一份区间里返回：它们原先只存在于 /summary 的「选中日」口径，
    看板切到 7/30 天档时会出现 Token 变了、错误率还停在某一天。latency.avg 按
    latency_sample_count 加权，latency.p95 是区间内各日 P95 的最大值（跨日无法
    合并成真 P95，前端按「区间内峰值」标注）。

    Args:
        start_date: 开始日期，格式为 "YYYY-MM-DD"，默认为 6 天前（即默认近 7 天）
        end_date: 结束日期，格式为 "YYYY-MM-DD"，默认为今天

    Returns:
        status: 0成功，1失败
        data: 包含 total（总量）、daily（按天趋势）、by_model（按模型分布）、
              by_type（按类型分布）、latency（区间延迟）、errors（区间错误计数）
    """
    try:
        now = datetime.now()
        if end_date is None:
            end_date = now.strftime("%Y-%m-%d")
        if start_date is None:
            start_date = (now - timedelta(days=6)).strftime("%Y-%m-%d")

        # 校验日期格式，非法时返回友好错误
        try:
            datetime.strptime(start_date, "%Y-%m-%d")
            datetime.strptime(end_date, "%Y-%m-%d")
        except ValueError:
            return {
                "status": 1,
                "msg": "日期格式错误，应为 YYYY-MM-DD",
                "data": None,
            }

        result = await statistics_manager.get_token_usage_by_range(start_date, end_date)
        return {"status": 0, "msg": "ok", "data": result}
    except Exception as e:
        return {"status": 1, "msg": f"获取时间段 Token 统计失败: {str(e)}", "data": None}


@app.get("/api/ai/statistics/active-users", summary="获取活跃用户/群组排行", tags=AI_STATS)
async def get_active_users(
    date: Optional[str] = None,
    limit: int = 20,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    _: SessionRecord = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取活跃用户/群组排行（支持单日 date 或闭区间 start_date/end_date）。
    """
    try:
        if start_date is not None or end_date is not None:
            now_str = datetime.now().strftime("%Y-%m-%d")
            s_str = start_date or end_date or now_str
            e_str = end_date or start_date or now_str
            try:
                datetime.strptime(s_str, "%Y-%m-%d")
                datetime.strptime(e_str, "%Y-%m-%d")
            except ValueError:
                return {"status": 1, "msg": "日期格式错误，应为 YYYY-MM-DD", "data": None}
            rows = await statistics_manager.get_active_users_by_range(s_str, e_str, limit=limit)
            return {"status": 0, "msg": "ok", "data": rows}

        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        # 如果是今天，优先从内存获取实时数据
        if date == statistics_manager._today:
            summary = statistics_manager.get_summary()
            return {"status": 0, "msg": "ok", "data": summary.get("active_users", [])[:limit]}

        # 如果不是今天，从数据库查询
        summary = await statistics_manager.get_summary_by_date(date)
        if summary:
            return {"status": 0, "msg": "ok", "data": summary.get("active_users", [])[:limit]}
        return {"status": 1, "msg": f"未找到 {date} 日期的统计数据", "data": None}
    except Exception as e:
        return {"status": 1, "msg": f"获取活跃用户失败: {str(e)}", "data": None}


class TokenTrendBreakdownResponse(TypedDict):
    status: int
    msg: str
    data: TokenTrendBreakdownData | None


class HeartbeatGroupsResponse(TypedDict):
    status: int
    msg: str
    data: list[HeartbeatGroupRow] | None


@app.get(
    "/api/ai/statistics/token-trend-breakdown",
    summary="按模型或类型获取区间每日 Token 趋势",
    tags=AI_STATS,
)
async def get_token_trend_breakdown(
    start_date: str | None = None,
    end_date: str | None = None,
    group_by: Literal["model", "type"] = "model",
    _: SessionRecord = Depends(require_auth),
) -> TokenTrendBreakdownResponse:
    """按需懒加载单表按日序列（供模型/类型详情弹窗展示分日趋势）。"""
    now = datetime.now()
    e_str = end_date or now.strftime("%Y-%m-%d")
    s_str = start_date or (now - timedelta(days=6)).strftime("%Y-%m-%d")
    try:
        datetime.strptime(s_str, "%Y-%m-%d")
        datetime.strptime(e_str, "%Y-%m-%d")
    except ValueError:
        return {"status": 1, "msg": "日期格式错误，应为 YYYY-MM-DD", "data": None}
    data = await statistics_manager.get_token_trend_breakdown(s_str, e_str, group_by)
    return {"status": 0, "msg": "ok", "data": data}


@app.get(
    "/api/ai/statistics/heartbeat/groups",
    summary="获取区间内各群组 Heartbeat 巡检明细",
    tags=AI_STATS,
)
async def get_heartbeat_groups(
    start_date: str | None = None,
    end_date: str | None = None,
    _: SessionRecord = Depends(require_auth),
) -> HeartbeatGroupsResponse:
    """按需按群组聚合 Heartbeat 发言/静默统计（SQL GROUP BY + 今日内存合并）。"""
    now = datetime.now()
    e_str = end_date or now.strftime("%Y-%m-%d")
    s_str = start_date or e_str
    try:
        datetime.strptime(s_str, "%Y-%m-%d")
        datetime.strptime(e_str, "%Y-%m-%d")
    except ValueError:
        return {"status": 1, "msg": "日期格式错误，应为 YYYY-MM-DD", "data": None}
    rows = await statistics_manager.get_heartbeat_groups_by_range(s_str, e_str)
    return {"status": 0, "msg": "ok", "data": rows}


@app.get("/api/ai/statistics/trigger-distribution", summary="获取触发方式占比", tags=AI_STATS)
async def get_trigger_distribution(
    date: Optional[str] = None,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取触发方式占比

    Args:
        date: 日期字符串，格式为 "YYYY-MM-DD"，默认为今天

    Returns:
        status: 0成功，1失败
        data: 触发方式分布
    """
    try:
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        # 如果是今天，优先从内存获取实时数据
        if date == statistics_manager._today:
            summary = statistics_manager.get_summary()
            return {"status": 0, "msg": "ok", "data": summary.get("trigger_distribution", {})}

        # 如果不是今天，从数据库查询
        summary = await statistics_manager.get_summary_by_date(date)
        if summary:
            return {"status": 0, "msg": "ok", "data": summary.get("trigger_distribution", {})}
        return {"status": 1, "msg": f"未找到 {date} 日期的统计数据", "data": None}
    except Exception as e:
        return {"status": 1, "msg": f"获取触发方式失败: {str(e)}", "data": None}


@app.get("/api/ai/statistics/intent-distribution", summary="获取意图分布统计", tags=AI_STATS)
async def get_intent_distribution(
    date: Optional[str] = None,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取意图分布统计

    Args:
        date: 日期字符串，格式为 "YYYY-MM-DD"，默认为今天

    Returns:
        status: 0成功，1失败
        data: 意图分布
    """
    try:
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        # 如果是今天，优先从内存获取实时数据
        if date == statistics_manager._today:
            summary = statistics_manager.get_summary()
            return {"status": 0, "msg": "ok", "data": summary.get("intent_distribution", {})}

        # 如果不是今天，从数据库查询
        summary = await statistics_manager.get_summary_by_date(date)
        if summary:
            return {"status": 0, "msg": "ok", "data": summary.get("intent_distribution", {})}
        return {"status": 1, "msg": f"未找到 {date} 日期的统计数据", "data": None}
    except Exception as e:
        return {"status": 1, "msg": f"获取意图分布失败: {str(e)}", "data": None}


@app.get("/api/ai/statistics/errors", summary="获取错误统计", tags=AI_STATS)
async def get_error_stats(
    date: Optional[str] = None,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取错误统计

    Args:
        date: 日期字符串，格式为 "YYYY-MM-DD"，默认为今天

    Returns:
        status: 0成功，1失败
        data: 错误统计
    """
    try:
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        # 如果是今天，优先从内存获取实时数据
        if date == statistics_manager._today:
            summary = statistics_manager.get_summary()
            return {"status": 0, "msg": "ok", "data": summary.get("errors", {})}

        # 如果不是今天，从数据库查询
        summary = await statistics_manager.get_summary_by_date(date)
        if summary:
            return {"status": 0, "msg": "ok", "data": summary.get("errors", {})}
        return {"status": 1, "msg": f"未找到 {date} 日期的统计数据", "data": None}
    except Exception as e:
        return {"status": 1, "msg": f"获取错误统计失败: {str(e)}", "data": None}


@app.get("/api/ai/statistics/error-events", summary="获取错误事件", tags=AI_STATS)
async def get_error_events(
    start_date: str,
    end_date: str,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """闭区间内的逐次错误。只有类型和消息，没有堆栈。"""
    try:
        from gsuid_core.ai_core.statistics.error_events import read_error_events

        if not start_date or not end_date or start_date > end_date:
            return {"status": 1, "msg": "日期范围无效", "data": []}
        return {
            "status": 0,
            "msg": "ok",
            "data": read_error_events(start_date, end_date),
        }
    except Exception as e:
        return {"status": 1, "msg": f"获取错误事件失败: {str(e)}", "data": []}


@app.get("/api/ai/statistics/heartbeat", summary="获取 Heartbeat 巡检统计", tags=AI_STATS)
async def get_heartbeat_stats(
    date: Optional[str] = None,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取 Heartbeat 巡检统计

    Args:
        date: 日期字符串，格式为 "YYYY-MM-DD"，默认为今天

    Returns:
        status: 0成功，1失败
        data: Heartbeat 统计
    """
    try:
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        # 如果是今天，优先从内存获取实时数据
        if date == statistics_manager._today:
            summary = statistics_manager.get_summary()
            return {"status": 0, "msg": "ok", "data": summary.get("heartbeat", {})}

        # 如果不是今天，从数据库查询
        summary = await statistics_manager.get_summary_by_date(date)
        if summary:
            return {"status": 0, "msg": "ok", "data": summary.get("heartbeat", {})}
        return {"status": 1, "msg": f"未找到 {date} 日期的统计数据", "data": None}
    except Exception as e:
        return {"status": 1, "msg": f"获取 Heartbeat 统计失败: {str(e)}", "data": None}


@app.get("/api/ai/statistics/rag", summary="获取 RAG 知识库效果统计", tags=AI_STATS)
async def get_rag_stats(
    date: Optional[str] = None,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取 RAG 知识库效果统计

    RAG 统计是全局数据，不区分 bot_id。

    Args:
        date: 日期字符串，格式为 "YYYY-MM-DD"，默认为今天

    Returns:
        status: 0成功，1失败
        data: RAG 统计
    """
    try:
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        # 如果是今天，优先从内存获取实时数据
        if date == statistics_manager._today:
            summary = statistics_manager.get_summary()
            return {"status": 0, "msg": "ok", "data": summary.get("rag", {})}

        # 如果不是今天，从数据库查询
        summary = await statistics_manager.get_summary_by_date(date)
        if summary:
            return {"status": 0, "msg": "ok", "data": summary.get("rag", {})}
        return {"status": 1, "msg": f"未找到 {date} 日期的统计数据", "data": None}
    except Exception as e:
        return {"status": 1, "msg": f"获取 RAG 统计失败: {str(e)}", "data": None}


@app.get("/api/ai/statistics/rag/documents", summary="获取 RAG 文档命中统计", tags=AI_STATS)
async def get_rag_document_stats(
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取 RAG 文档命中统计

    注意：此接口返回的是累计数据，不区分日期。

    Returns:
        status: 0成功，1失败
        data: 文档命中统计列表
    """
    try:
        doc_stats = statistics_manager.get_rag_document_stats()
        return {"status": 0, "msg": "ok", "data": doc_stats}
    except Exception as e:
        return {"status": 1, "msg": f"获取 RAG 文档统计失败: {str(e)}", "data": None}


@app.get("/api/ai/statistics/efficiency", summary="获取 User Turn / Agent Run 效率指标", tags=AI_STATS)
async def get_ai_statistics_efficiency(
    date: Optional[str] = None,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """获取 Token 效率指标（用户回合 / 代理运行计数与均值）。

    口径：
    - **User Turn（用户回合）**：主人格交互 root 一次完整 ``agent.run``（含同步嵌套子代理）
    - **Agent Run（代理运行）**：任意一次 settle 的 ``agent.run``（主 / sub / capability）
    - ``avg_tokens_per_user_turn``：用户回合树内 input+output 之和 / 用户回合数
      （含同步委派，排除无 user_turn_id 的纯后台 run）
    - ``avg_tokens_per_agent_run``：全日 input+output / agent_run 数
    - ``avg_agent_runs_per_user_turn``：用户回合树内 run 数 / 用户回合数

    Query:
    - ``date``: YYYY-MM-DD，默认今日（内存实时）

    ``data`` 字段见 webconsole docs 20-ai-statistics.md §efficiency。
    """
    try:
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")
        result = await statistics_manager.get_efficiency(date)
        if result is None:
            return {
                "status": 1,
                "msg": f"未找到 {date} 日期的效率统计",
                "data": None,
            }
        return {"status": 0, "msg": "ok", "data": {**result, "date": date}}
    except Exception as e:
        return {
            "status": 1,
            "msg": f"获取效率统计失败: {str(e)}",
            "data": None,
        }


@app.get("/api/ai/statistics/history", summary="获取历史统计数据", tags=AI_STATS)
async def get_statistics_history(
    days: int = 7,
    _: Dict[str, Any] = Depends(require_auth),
) -> Dict[str, Any]:
    """
    获取历史统计数据

    Args:
        days: 查询天数，默认为 7

    Returns:
        status: 0成功，1失败
        data: 历史统计数据列表
    """
    try:
        result = []
        now = datetime.now()

        for i in range(days - 1, -1, -1):
            date = (now - timedelta(days=i)).strftime("%Y-%m-%d")

            # 今天是最后一天，使用内存数据
            if i == 0:
                summary = statistics_manager.get_summary()
                day_data = {"date": date, "data": summary}
            else:
                # 历史数据从数据库读取
                summary = await statistics_manager.get_summary_by_date(date)
                day_data = {"date": date, "data": summary}

            result.append(day_data)

        return {"status": 0, "msg": "ok", "data": result}
    except Exception as e:
        return {"status": 1, "msg": f"获取历史统计失败: {str(e)}", "data": None}


class SingleCostEstimateData(TypedDict):
    cost: float
    currency: str


class SingleCostEstimateResponse(TypedDict):
    status: int
    msg: str
    data: Optional[SingleCostEstimateData]


class CostEstimateItem(BaseModel):
    model: str
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)


class BatchCostEstimateRequest(BaseModel):
    items: List[CostEstimateItem] = Field(default_factory=list)


class BatchCostEstimateData(TypedDict):
    total_cost: float
    costs: List[float]
    currency: str


class BatchCostEstimateResponse(TypedDict):
    status: int
    msg: str
    data: Optional[BatchCostEstimateData]


@app.get("/api/ai/statistics/estimate-cost", summary="估算单次模型调用费用", tags=AI_STATS)
async def estimate_model_cost(
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    _: Dict[str, Any] = Depends(require_auth),
) -> SingleCostEstimateResponse:
    """按价格表（genai-prices + 补充价目）估算一次模型调用费用。

    ``data`` 为 ``{cost, currency}``，cost 单位 USD；模型查不到价目时 cost 为 0。
    """
    try:
        cost = calculate_model_cost(
            model,
            max(0, input_tokens),
            max(0, output_tokens),
            max(0, cache_read_tokens),
            max(0, cache_write_tokens),
        )
        return {"status": 0, "msg": "ok", "data": {"cost": cost, "currency": "USD"}}
    except Exception as e:
        return {"status": 1, "msg": f"估算费用失败: {str(e)}", "data": None}


@app.post("/api/ai/statistics/estimate-cost-batch", summary="批量估算模型调用费用", tags=AI_STATS)
async def estimate_model_cost_batch(
    req: BatchCostEstimateRequest,
    _: Dict[str, Any] = Depends(require_auth),
) -> BatchCostEstimateResponse:
    """按价格表批量估算模型调用费用，返回逐项费用与合计总费用。"""
    try:
        costs: List[float] = []
        total_cost: float = 0.0
        for item in req.items:
            c = calculate_model_cost(
                item.model,
                max(0, item.input_tokens),
                max(0, item.output_tokens),
                max(0, item.cache_read_tokens),
                max(0, item.cache_write_tokens),
            )
            costs.append(c)
            total_cost += c
        return {
            "status": 0,
            "msg": "ok",
            "data": {
                "total_cost": round(total_cost, 6),
                "costs": costs,
                "currency": "USD",
            },
        }
    except Exception as e:
        return {"status": 1, "msg": f"批量估算费用失败: {str(e)}", "data": None}
