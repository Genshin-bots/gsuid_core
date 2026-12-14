"""主人格出站话术策略：单表面 + 策略解析 + render 候选门。

纯无状态文本检测器已收敛至 ``control.outbound_detectors``，本模块保留对话状态相关
的 ``SpeechPolicy`` / ``SpeechContext``、候选判断与策略环转发。
"""

from __future__ import annotations

from typing import Literal
from dataclasses import dataclass
from collections.abc import Mapping, MutableMapping

from gsuid_core.ai_core.content_guard import is_observation_untrusted
from gsuid_core.ai_core.control.lines import RES_HANDLE_RE, APPROVAL_RESUME_PREFIX
from gsuid_core.ai_core.capability_agents.delegation_contracts import (
    is_timeless_aggregate as _is_timeless_aggregate,
    fact_pack_is_multi_point as _fact_lines_multi_point,
    tool_return_is_delegation_refusal as _tool_return_is_delegation_refusal,
)

SpeechPolicy = Literal[
    "free",
    "status_ok",
    "framework_nudge",
    "framework_deliver",
]

# 单轮主通道可见台词上限
MAIN_CHANNEL_VISIBLE_LIMIT = 2


def resolve_speech_policy(
    *,
    is_framework: bool,
    fake_done_retry: bool,
    is_status_inquiry: bool,
    has_active_task: bool,
    user_text: str,
) -> SpeechPolicy:
    """根据本轮入口解析话术策略。"""
    if is_framework:
        # 任务完成/审批续作回灌 vs 纠正 nudge：非纠正交付帧允许回复
        low = (user_text or "").lstrip()
        if low.startswith("（系统校验"):
            return "framework_nudge"
        if "任务完成" in low or "子任务交付" in low or "产物句柄" in low:
            return "framework_deliver"
        if low.startswith(("[框架·", APPROVAL_RESUME_PREFIX)):
            return "framework_deliver"
        return "framework_nudge"
    if fake_done_retry:
        return "framework_nudge"
    if is_status_inquiry and has_active_task:
        return "status_ok"
    return "free"


def non_master_title(user_id: str, persona_name: str | None) -> str:
    """接收人含非主人时返回该人格的主人称呼，否则空串。"""
    from gsuid_core.ai_core.utils import _is_master_user
    from gsuid_core.ai_core.inbox.turn import current_turn
    from gsuid_core.ai_core.persona.settings import get_master_title

    turn = current_turn()
    if turn is not None and len(turn.distinct_speaker_ids) > 1:
        if any(not _is_master_user(u) for u in turn.distinct_speaker_ids):
            return get_master_title(persona_name).strip()
        return ""
    uid = (user_id or "").strip()
    if not uid or _is_master_user(uid):
        return ""
    return get_master_title(persona_name).strip()


SENT_USER_IDS_KEY = "sent_user_ids"
ASYNC_DISPATCH_UIDS_KEY = "async_dispatch_uids"
_DEFAULT_UID_BUCKET = "_default_"


def _norm_uid(user_id: str | None) -> str:
    s = str(user_id or "").strip()
    return s if s else _DEFAULT_UID_BUCKET


def _ensure_uid_set(extra: MutableMapping[str, object], key: str) -> set[str]:
    raw = extra[key] if key in extra else None
    if isinstance(raw, set):
        cleaned = {x for x in raw if isinstance(x, str) and x}
        extra[key] = cleaned
        return cleaned
    fresh: set[str] = set()
    extra[key] = fresh
    return fresh


def note_user_replied(extra: MutableMapping[str, object], user_id: str | None) -> set[str]:
    """登记本轮已收到可见文本回复的用户 ID，供并发与合批后台派发判重。"""
    bucket = _ensure_uid_set(extra, SENT_USER_IDS_KEY)
    bucket.add(_norm_uid(user_id))
    return bucket


def note_async_dispatch_user(extra: MutableMapping[str, object], user_id: str | None) -> None:
    """登记本轮触发后台任务的用户 ID。"""
    _ensure_uid_set(extra, ASYNC_DISPATCH_UIDS_KEY).add(_norm_uid(user_id))


def turn_needs_async_ack(extra: Mapping[str, object], *, fallback_user_id: str | None = None) -> bool:
    """判断本轮后台任务发起人是否尚未收到回复（支持并发工具屏障与多人合批隔离）。"""
    if "parent_create_by" in extra and extra["parent_create_by"] not in ("Chat", "Agent", "TEST"):
        return False
    if "is_framework" in extra and extra["is_framework"] is True:
        return False
    raw_sent = extra[SENT_USER_IDS_KEY] if SENT_USER_IDS_KEY in extra else None
    sent_uids = {x for x in raw_sent if isinstance(x, str)} if isinstance(raw_sent, set) else set()
    raw_async = extra[ASYNC_DISPATCH_UIDS_KEY] if ASYNC_DISPATCH_UIDS_KEY in extra else None
    async_uids = {x for x in raw_async if isinstance(x, str)} if isinstance(raw_async, set) else set()
    if async_uids:
        if SENT_USER_IDS_KEY in extra or sent_uids:
            return bool(async_uids - sent_uids)
    elif _norm_uid(fallback_user_id) in sent_uids:
        return False
    if "direct_user_sent" in extra and extra["direct_user_sent"] is True:
        return False
    sent_order = extra["run_sent_order"] if "run_sent_order" in extra else None
    return not (isinstance(sent_order, list) and len(sent_order) > 0)


@dataclass(frozen=True, slots=True)
class SpeechContext:
    """话术策略判定上下文：供轮中门闩与工具发信共用。"""

    policy: SpeechPolicy = "free"
    forbid_title: str = ""


def normalize_speech_policy(policy: str) -> SpeechPolicy:
    if policy == "status_ok":
        return "status_ok"
    if policy == "framework_nudge":
        return "framework_nudge"
    if policy == "framework_deliver":
        return "framework_deliver"
    return "free"


def evaluate_speech_policy(ctx: SpeechContext, text: str) -> tuple[bool, str]:
    """委托统一策略环判定本段可见文本是否拦截。返回 (block, reason)。"""
    from gsuid_core.ai_core.control.policy_ring import evaluate_speech_ring

    return evaluate_speech_ring(ctx, text)


def content_is_render_candidate(
    *,
    tool_name: str,
    content: str,
    fileos_folded: bool,
) -> bool:
    """是否可作为「待出图事实包」候选（体积折叠 ≠ 可出图）。"""
    body = (content or "").strip()
    if not body:
        return False
    if is_observation_untrusted(body):
        return False
    if body.startswith("⚠️") or body.startswith("❌"):
        return False
    if "没有找到与" in body[:80] and "工具" in body[:80]:
        return False
    if "抓取失败" in body[:40] or "执行失败" in body[:40]:
        return False
    # 异步 ack 不是终态材料
    if "后台执行" in body or "自动回灌" in body or "仍在执行" in body:
        return False

    tn = (tool_name or "").lower()
    if tn == "create_subagent":
        # 「委派原问」导语会挡住 ⚠️ 前缀：软拒绝不是事实包
        if _tool_return_is_delegation_refusal(body):
            return False
        if "事实包" in body or "artifact" in body.lower() or RES_HANDLE_RE.search(body):
            return len(body) >= 80
        return len(body) >= 200 and ("|" in body or body.count("\n") >= 6)

    if RES_HANDLE_RE.search(body) and len(body) >= 40:
        return True

    # 无时点聚合（气候/月均/历史均值）：不武装出图，防把常年均值渲成实况答案。
    if _is_timeless_aggregate(body):
        return False

    # 检索/抓取类：单点问答可短回，只有多点结构才值得出图
    _searchish = any(h in tn for h in ("search", "web_", "fetch", "knowledge"))
    if _searchish and not _fact_lines_multi_point(body):
        return False

    # 真表。长散文不得单独武装（观测说明文误报）。
    if "|" in body and body.count("\n") >= 3:
        return True

    # FileOS 折叠：用原文形态判定。多点事实行已在上面过门，折叠后仍要武装出图。
    if fileos_folded:
        if _fact_lines_multi_point(body) and len(body) >= 80:
            return True
        if "事实包" in body and len(body) >= 80:
            return True
        if "|" in body and body.count("\n") >= 3 and len(body) >= 200:
            return True
        if body.count("\n\n") >= 3 and len(body) >= 600:
            return True
        return False

    if _searchish:
        if "|" in body and body.count("\n") >= 4 and len(body) >= 600:
            return True
        if body.count("\n\n") >= 3 and len(body) >= 1200:
            return True
        # 多点逐行观测：形态达标即武装，不卡绝对长度
        if len(body) >= 80:
            return True
        return False
    return False


def is_status_tool_name(name: str) -> bool:
    n = (name or "").lower()
    return (
        n
        in {
            "list_my_kanban_tasks",
            "artifact_get_recent",
            "artifact_list",
            "artifact_get",
            "list_persisted_outputs",
            "grep_persisted_outputs",
            "search_cognition",
            "read_handle",
            "list_my_tasks",
        }
        or "kanban" in n
    )
