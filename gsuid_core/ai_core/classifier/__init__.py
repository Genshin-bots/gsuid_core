"""Classifier 模块 —— 零 LLM 确定性结构路由器（供诊断接口复用）。"""

from gsuid_core.ai_core.classifier.turn_router import (
    TurnIntent,
    MemoryIntent,
    TurnRouteDecision,
    structural_route,
)

__all__ = [
    "MemoryIntent",
    "TurnIntent",
    "TurnRouteDecision",
    "structural_route",
]
