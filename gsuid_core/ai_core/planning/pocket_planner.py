"""主人格条件触发的袖珍规划（仅复用近期评估摘要，零语义正则猜词）。"""

from __future__ import annotations

from gsuid_core.ai_core.control.lines import plan_hint_line


def should_plan_first(query: str, *, recent_eval: bool = False) -> bool:
    """仅当存在同目标近期评估结果时触发 plan_hint，不用关键词正则猜测复杂度。"""
    return bool(recent_eval and (query or "").strip())


def build_plan_hint(query: str, *, eval_summary: str = "") -> str:
    """结构计划一行。选路交给花名册，不按业务词或句式正则分支。"""
    from gsuid_core.ai_core.agent_node.registry import match_capability_node

    if eval_summary.strip():
        head = eval_summary.strip().split("\n", 1)[0][:40]
        return plan_hint_line(head, via="", wants_render=False)
    node = match_capability_node(query)
    if node:
        return plan_hint_line(f'create_subagent(agent_profile="{node}")', via="", wants_render=False)
    return plan_hint_line("find_tools 召回", via="", wants_render=False)


async def compose_plan_hint(query: str, user_id: str = "") -> str:
    """复用近期评估摘要；无评估时退回结构计划。不在装配路径另开 LLM。"""
    if user_id:
        from gsuid_core.ai_core.capability_agents.evaluator import get_recent_evaluation

        recent = get_recent_evaluation(user_id, query)
        if recent is not None:
            head = recent.summary.strip().split("\n", 1)[0][:40] if recent.summary.strip() else ""
            if not head:
                head = next((s.description[:40] for s in recent.suggested_subtasks if s.description), "")
            if head:
                return plan_hint_line(head, via="", wants_render=False)
    return build_plan_hint(query)
