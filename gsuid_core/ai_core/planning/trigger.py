"""Kanban 任务触发来源（审计用）。

任务树创建时把"谁/什么机制触发了这棵树"固化到 ``aiagenttask`` 三列，
看板 / 详情直接读列，历史任务留空（不臆造）。
"""

from typing import Dict, Optional
from dataclasses import dataclass

TRIGGER_SOURCES = (
    "chat",  # 交互对话
    "autonomy",  # 自主行动
    "proactive",  # 心跳 / 自主发言等主动播报子 Agent
    "scheduled_task",  # 旧版定时任务执行体
    "subagent",  # AutoPlanner / create_subagent 派生
    "kanban",  # 由其它看板任务执行体派生
    "webconsole",  # 管理端手动建树
    "recurring",  # 周期模板到点克隆出的实例
    "other",
)

# ToolContext.create_by → 审计枚举。只保留实际会跑 Agent 的生产者；
# 未知值统一落 other，避免把内部代号泄漏到 UI。
_CREATE_BY_MAP = {
    "Chat": "chat",
    "Autonomy": "autonomy",
    "Autonomy_Output": "proactive",
    "Heartbeat_Output": "proactive",
    "ScheduledTask_Exec": "scheduled_task",
    "AutoPlanner": "subagent",
    "CapabilityAgent": "kanban",
}


def normalize_trigger_source(create_by: Optional[str]) -> str:
    """把 Agent 运行的 ``create_by`` 归一化为审计枚举。"""
    raw = (create_by or "").strip()
    if not raw:
        return ""
    if raw.startswith("Proactive_"):
        return "proactive"
    return _CREATE_BY_MAP.get(raw, "other")


@dataclass(frozen=True)
class TriggerMeta:
    """一棵任务树的触发来源快照；克隆实例时重写为 recurring。"""

    source: str = ""
    actor: str = ""
    # 审计指针：交互 session / 定时执行 session / 父任务 / 周期模板 id
    ref: str = ""

    def as_fields(self) -> Dict[str, str]:
        return {
            "trigger_source": self.source,
            "trigger_actor": self.actor,
            "trigger_ref": self.ref,
        }
