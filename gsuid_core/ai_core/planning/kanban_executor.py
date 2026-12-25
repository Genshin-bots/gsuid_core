"""v2 · Agent Mesh Kanban · 任务树并发调度执行器。

设计稿见 docs/AGENT_MESH_COLLABORATION_PROPOSAL_20260521.md §6。

调度循环：``execute_ready_tasks(root_task_id)`` 扫描整棵任务树，把全部
"依赖已满足 / 时间已到 / 未越权" 的子任务并发派给 ``run_capability_agent``，
执行结果落 artifact、写状态、刷新根任务汇总状态。

并发安全：
- ``mark_subtask_running`` 用条件 SQL（WHERE status='pending'）防止两个调度回合
  同时把同一子任务派出去；
- 每个子任务还套一个 ``asyncio.Lock``（``get_task_node_lock``），防止主人格连续
  触发两次 ``execute_ready_tasks`` 时同一子任务被并发拉起；
- 根任务 status 由 ``refresh_root_status`` 在每次调度回合结束后汇总刷新。

失败处理：默认 ``notify_persona`` 策略——子任务失败时不级联整树失败，而是用人格
口吻把 ``failure_reason`` 转告主人格，由主人格调 ``respawn_subtask`` /
``fail_task_tree`` 二选一；超过重派上限会自动挂为 ``waiting_approval``。主人用
私聊确认码或审批中心批准。群里说「同意」不会通过。
"""

import re
import time
import asyncio
from typing import List, Tuple, Literal, Optional, Protocol, Sequence
from datetime import datetime
from contextlib import suppress, contextmanager
from dataclasses import field, dataclass
from collections.abc import Iterator, MutableMapping

from gsuid_core.bot import Bot
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.ai_core.gate import AIDisabledError
from gsuid_core.ai_core.proactive import emit_proactive_message
from gsuid_core.ai_core.control.lines import MEDIA_HANDLE_RE, extract_rm_image_ids_from_hint
from gsuid_core.ai_core.journal.sanitizer import NO_BROADCAST_TOKEN, is_silent_payload

from . import kanban
from .models import AIAgentTask, AIAgentTaskLog, AIAgentArtifact, RecurringStatus
from .runtime import (
    PlanRunContext,
    DeliveryWakePayload,
    bind_plan_context,
    bind_delivery_root,
    reset_plan_context,
    reset_delivery_root,
    current_delivery_root_id,
    bind_delivery_wake_payload,
    reset_delivery_wake_payload,
)
from .workspace import put_artifact, ensure_workspace

_VALID_USER_TYPES = ("group", "direct", "channel", "sub_channel")

_WORKSPACE_FILE_WRITE_TOOLS = frozenset(
    {
        "render_html_to_image",
        "render_chart_spec",
        "render_card",
        "render_markdown_to_image",
    }
)


def _node_tool_names(profile: Optional[str]) -> set[str]:
    """解析能力节点声明的全部工具名（packs + 显式名单）。"""
    if not profile:
        return set()
    from gsuid_core.ai_core.agent_node import get_node, resolve_pack_tool_names

    node = get_node(profile)
    if node is None:
        return set()
    return set(resolve_pack_tool_names(node.tool_packs)) | set(node.tool_names)


def _node_can_write_workspace(profile: Optional[str]) -> bool:
    """判断能力节点是否持有 Artifact Workspace 本地文件写入能力。"""
    if not profile:
        return False
    from gsuid_core.ai_core.agent_node import get_node

    node = get_node(profile)
    if node is not None and node.workspace_writable:
        return True
    return bool(_node_tool_names(profile) & _WORKSPACE_FILE_WRITE_TOOLS)


def _sanitize_fallback_spoken(text: str) -> str:
    """无主 session 后台兜底播报清洗：委托共享异步回灌内核。"""
    from gsuid_core.ai_core.async_delivery import sanitize_fallback_spoken

    return sanitize_fallback_spoken(text)


def _build_event(task: AIAgentTask) -> Event:
    from gsuid_core.ai_core.async_delivery import build_delivery_event

    # 还原派活时的权限等级，否则退回 Event 默认 6（非管理员）
    return build_delivery_event(
        bot_id=task.bot_id,
        user_id=task.owner_user_id,
        bot_self_id=task.bot_self_id,
        user_type=task.user_type,
        group_id=task.group_id,
        real_bot_id=task.bot_id,
        user_pm=task.user_pm,
        ws_bot_id=task.WS_BOT_ID,
    )


def _get_bot(task: AIAgentTask, ev: Event) -> Optional[Bot]:
    from gsuid_core.gss import gss

    if task.WS_BOT_ID and task.WS_BOT_ID in gss.active_bot:
        return Bot(gss.active_bot[task.WS_BOT_ID], ev)
    return None


def _persona_resource_hint(profile: Optional[str], persona_name: Optional[str]) -> str:
    """委派人人格资源提示：仅当画像持有 get_self_persona_info 时注入，
    避免给无该工具的节点留悬空指令；是否拉取由执行体按任务语义判断。"""
    if not profile or not persona_name or "get_self_persona_info" not in _node_tool_names(profile):
        return ""
    return (
        f"【委派人人格】{persona_name}\n"
        f"本任务由人格「{persona_name}」委派。若任务产物需要该角色**本人**的音色或形象"
        "（如用她的声音合成语音、生成/编辑她本人的图片），先调用：\n"
        f'- 音色：get_self_persona_info(info_type="audio", persona_name="{persona_name}")\n'
        f'- 立绘：get_self_persona_info(info_type="image", persona_name="{persona_name}")\n'
        f'- 头像：get_self_persona_info(info_type="avatar", persona_name="{persona_name}")\n'
        "返回的资源ID可直接作为 generate_speech 的 audio_id / edit_image 的 image_id。"
        "任务不涉及该角色本人时（如画风景、查资料）无需调用。"
    )


def _format_subtask_prompt(
    root: AIAgentTask,
    child: AIAgentTask,
    upstream_artifacts: List[AIAgentArtifact],
) -> str:
    """拼装喂给能力代理的任务文本（含上游 artifact + 工作区约束）。

    ``root == child`` 时表示叶子根（``create_subagent`` 创建的单步自执行任务），
    省略冗余的"任务树根目标"行——根目标就是任务本身。
    """
    import json as _json

    is_leaf_root = root.id == child.id
    parts: List[str]
    # 叶子根常塞完整事实包（create_subagent）；过短上限会裁掉后半段字段
    _LEAF_GOAL_MAX = 100_000
    _CHILD_GOAL_MAX = 24_000
    _ROOT_GOAL_MAX = 4_000
    if is_leaf_root:
        goal = (
            child.goal
            if len(child.goal) <= _LEAF_GOAL_MAX
            else (child.goal[:_LEAF_GOAL_MAX] + "\n…[任务描述过长已截断；请 artifact_get 上游 res_ 取全文]")
        )
        parts = [
            "【Kanban 单步任务】你是被任务树调度器派来的专职执行体，请独立完成本任务。",
            f"任务描述：{goal}",
            f"分配画像：{child.agent_profile or '（未指定）'}",
        ]
    else:
        parts = [
            "【Kanban 子任务】你是被任务树调度器派来的专职执行体，请独立完成本节点。",
            f"任务树根目标：{root.goal[:_ROOT_GOAL_MAX]}",
            f"本子任务描述：{child.goal[:_CHILD_GOAL_MAX]}",
            f"分配画像：{child.agent_profile or '（未指定）'}",
        ]
    hint = _persona_resource_hint(child.agent_profile, child.persona_name or root.persona_name)
    if hint:
        parts.append(hint)
    if child.params_override:
        # JSON 而非 Python repr——避免 dict 渲染成 {'k': 'v'} 让 LLM 误以为是
        # Python 字面量；JSON 格式更接近代理实际要往 record_put / state_set 里塞
        try:
            params_json = _json.dumps(child.params_override, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            params_json = str(child.params_override)
        parts.append(f"【参数补充（JSON）】\n```json\n{params_json}\n```")
    if upstream_artifacts:
        parts.append("【上游产出（请阅读后再开始执行）】")
        for art in upstream_artifacts[:8]:
            preview = art.payload_inline or art.summary or ""
            preview = preview[:600]
            parts.append(f"- [{art.id}] kind={art.artifact_kind} from={art.from_profile or '-'} | {art.summary[:120]}")
            if preview:
                parts.append(f"  preview: {preview}")
    can_write_files = _node_can_write_workspace(child.agent_profile)
    if can_write_files:
        file_rule = (
            "\n- 真实文件落地产物（PNG / PDF / CSV / 二进制等）必须用"
            ' `artifact_put(file_path="workspace 内文件名", summary=...)` 登记；'
            '**不要**用 `artifact_put(payload=\'{"file": "..."}\')` 这种 JSON 元数据冒充文件——'
            "只有真实文件 artifact 才能被主人格经 `send_message_by_ai` 作为图片/文件发出"
            "（所有图片一律用 image_ids，仅非图片文件用 file_ids，单文件 ≤10MB）。"
        )
    else:
        file_rule = (
            "\n- 本节点无本地文件写入与 HTML 出图能力：**禁止**尝试生成 PNG/图片、"
            "探测本地目录路径或借网页抓取调外部截图接口；即使任务描述提及排版或信息图，"
            "也只负责采集/计算并用 `artifact_put(payload=...)` 交付纯文本/Markdown 事实包，出图由上游另派。"
        )
    parts.append(
        "【交付要求】" + file_rule + "\n- 媒体生成产物（调用工具直接返回的 img_ / aud_ / vid_ 资源 ID）："
        "内存已登记就绪，直接在返回值结论中附带该 ID（如 img_xxxxxxxx），"
        "由上游直接发送；无需也不强制用 artifact_put 登记文件。"
        '\n- 纯文本结论 / 报告正文：`artifact_put(payload="...", summary="...")`'
        + ("（严禁编造假图片文件路径，视觉渲染由上游另派）。" if child.agent_profile != "render_agent" else "。")
        + "\n- 持久化业务数据（签到名单、流水、任务条目等）：用 `record_put` / "
        "`record_append` / `record_update` 写入框架统一的 `record:<集合名>` 集合，"
        "**不要**只塞进 state_set 大 JSON 块或自己写文件——其它子任务读不到。"
        "\n- 返回值：一两句**事实结论摘要**（给上游编排用），禁止写「交给主人格/请转译/发图」"
        "等流程元话语，禁止对用户会话直发。"
        "\n- 若本轮确实没有值得向主人播报的新进展（如决策全为观望/无变化），请在返回"
        f"结论开头单独一行写 {KANBAN_NO_BROADCAST_MARK}——任务照常完成归档，但不推群打扰。"
    )
    if can_write_files:
        parts.append(
            "【工作区】你的唯一可写目录是框架绑定的 Artifact Workspace，"
            "禁止写入项目根目录、系统临时目录或其它任务目录。"
        )
    return "\n".join(parts)


async def _collect_upstream_artifacts(child: AIAgentTask) -> List[AIAgentArtifact]:
    """汇总上游产出：显式 ``input_artifact_ids`` + 依赖子任务登记的 artifact。

    叶子根（``create_subagent``）常在 goal 里带上游 ``res_``；建树时会写入
    ``input_artifact_ids``，此处一并注入提示，避免仅靠 agent 自觉 ``artifact_get``。
    """
    bag: List[AIAgentArtifact] = []
    seen: set = set()

    for rid in child.input_artifact_ids if isinstance(child.input_artifact_ids, list) else []:
        if not rid or rid in seen:
            continue
        art = await AIAgentArtifact.get_by_id(str(rid))
        if art is not None:
            bag.append(art)
            seen.add(art.id)

    deps = child.dependency_task_ids if isinstance(child.dependency_task_ids, list) else []
    for dep_id in deps:
        rows = await AIAgentArtifact.list_for_task(dep_id)
        for r in rows:
            if r.artifact_kind == "draft":
                continue
            if r.id not in seen:
                bag.append(r)
                seen.add(r.id)
    return bag


def select_delivery_artifacts(
    task: AIAgentTask,
    arts: Sequence[AIAgentArtifact],
) -> tuple[list[AIAgentArtifact], Optional[AIAgentArtifact]]:
    """过滤重渲草稿并选定主产物：render_agent 同任务只交付最后一张定稿图。"""
    from gsuid_core.ai_core.planning.tool_output_store import is_raster_image_mime

    if not arts:
        return [], None

    active = [a for a in arts if a.artifact_kind != "draft"]
    if not active:
        active = [arts[-1]]

    def _is_img(a: AIAgentArtifact) -> bool:
        return bool(a.payload_path) and is_raster_image_mime(a.mime or "")

    output_id = (task.output_artifact_id or "").strip()
    imgs = [a for a in active if _is_img(a)]
    primary_img: Optional[AIAgentArtifact] = None
    if imgs:
        if output_id:
            primary_img = next((a for a in imgs if a.id == output_id), None)
        if primary_img is None:
            # 同时间戳按出现先后取最后一份（list_for_task 按 created_at 升序）
            primary_img = max(enumerate(imgs), key=lambda pair: (pair[1].created_at, pair[0]))[1]

    if task.agent_profile == "render_agent" and primary_img is not None and len(imgs) > 1:
        selected = [a for a in active if not _is_img(a) or a.id == primary_img.id]
    else:
        selected = list(active)

    primary: Optional[AIAgentArtifact] = primary_img
    if primary is None:
        if output_id:
            primary = next((a for a in selected if a.id == output_id), None)
        if primary is None and selected:
            primary = max(enumerate(selected), key=lambda pair: (pair[1].created_at, pair[0]))[1]
    return selected, primary


async def _notify(
    task: AIAgentTask,
    message: str,
    trigger_reason: str,
    generator_log_files: Optional[List[str]] = None,
) -> bool:
    """通过统一主动消息出口把转译 / 失败播报送给主人，返回是否实际送出。

    替代旧 ``bot.send`` 直发的写法——经过 ``emit_proactive_message`` 后会自动：
    1. 在主用户 session 的 pydantic_ai history 里追加一条 assistant-only turn；
    2. 在主用户 session_logger 中写一条 ``proactive_emission``；
    3. 走 C8 网关（``source="kanban"`` 不被抑制，避免误杀关键播报）；
    4. message_history 单次落库且 metadata 含 ``proactive_source=kanban``。
    """
    ev = _build_event(task)
    sent = await emit_proactive_message(
        event=ev,
        message=message,
        source="kanban",
        trigger_reason=trigger_reason,
        generator_log_files=generator_log_files or [],
        suppress_when_heartbeat_recent=False,
    )
    if not sent:
        logger.warning(t("log.ai.kanban_fail_send_msg_task_failed", p0=task.ordinal))
    return bool(sent)


# 子任务播报静默信号：复用 journal.sanitizer.NO_BROADCAST_TOKEN 单一真源
KANBAN_NO_BROADCAST_MARK = NO_BROADCAST_TOKEN
# 只认行首位置（大小写不敏感）：正文中途提及该字面串不触发静默、也不被剥离
_NO_BROADCAST_PATTERN = re.compile(
    rf"^[ \t]*{re.escape(KANBAN_NO_BROADCAST_MARK)}[ \t]*",
    re.IGNORECASE | re.MULTILINE,
)


def _strip_no_broadcast(raw: str) -> Tuple[str, bool]:
    """剥离 ``<<NO_BROADCAST>>`` 静默标记，返回 ``(去标记后的文本, 是否静默)``。

    大小写不敏感，但只认**行首**位置的标记（单独成段或作某行前缀）——避免正文
    中途引用该字面串的合法产出（如解释本静默机制的任务）被误判静默、误洗归档文本。
    命中后子任务照常完成，去标记后的文本仍作 artifact 归档（剥离后为空时由调用方
    写占位说明留档），只是不走 relay/notify 推群。
    """
    if not raw or KANBAN_NO_BROADCAST_MARK.lower() not in raw.lower():
        return raw, False
    stripped, n = _NO_BROADCAST_PATTERN.subn("", raw)
    if n == 0:
        return raw, False
    return stripped.strip(), True


_DELIVERED_ROOT_TTL_SEC = 1800.0
_KANBAN_NODE_HARD_TIMEOUT_SEC = 900.0
_DELIVERY_COALESCE_SEC = 0.45
_DELIVERY_WAKE_WINDOW_SEC = 180.0
_DELIVERY_WAKE_MAX = 4
# 交互式一次性群聊任务超过此时长后静默归档，避免数小时后突兀打扰群聊
_STALE_INTERACTIVE_GROUP_DELIVERY_SEC = 1800.0


class _CancellableTask(Protocol):
    def done(self) -> bool: ...
    def cancelled(self) -> bool: ...
    def cancel(self, msg: object = None) -> bool: ...


@dataclass
class _KanbanRuntime:
    """进程内 Kanban 调度与回灌运行时态（单实例收口，取代分散全局集合）。"""

    interactive_relay_roots: set[str] = field(default_factory=set)
    deferred_delivery_roots: set[str] = field(default_factory=set)
    active_delivery_wakes: set[str] = field(default_factory=set)
    inline_claimed_roots: dict[str, float] = field(default_factory=dict)
    delivered_roots: dict[str, float] = field(default_factory=dict)
    running_node_tasks: dict[str, _CancellableTask] = field(default_factory=dict)
    root_running_nodes: dict[str, set[str]] = field(default_factory=dict)
    delivery_pending: dict[str, tuple[AIAgentTask, str]] = field(default_factory=dict)
    delivery_flush_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    delivery_wake_hits: dict[str, list[float]] = field(default_factory=dict)


_rt = _KanbanRuntime()


@contextmanager
def track_running_node(
    root_id: str,
    task_id: str,
    task: _CancellableTask | None = None,
) -> Iterator[None]:
    """登记在途任务节点协程，供暂停 / 取消 / 改派即时中断并在退出时自动清理。"""
    active: _CancellableTask | None = task if task is not None else asyncio.current_task()
    if root_id not in _rt.root_running_nodes:
        _rt.root_running_nodes[root_id] = set()
    _rt.root_running_nodes[root_id].add(task_id)
    if active is not None:
        _rt.running_node_tasks[task_id] = active
    try:
        yield
    finally:
        if active is not None and task_id in _rt.running_node_tasks and _rt.running_node_tasks[task_id] is active:
            _rt.running_node_tasks.pop(task_id, None)
        if root_id in _rt.root_running_nodes:
            _rt.root_running_nodes[root_id].discard(task_id)
            if not _rt.root_running_nodes[root_id]:
                _rt.root_running_nodes.pop(root_id, None)


def cancel_running_node(task_id: str) -> bool:
    """取消指定任务节点正在运行的能力代理协程。"""
    running = _rt.running_node_tasks.pop(task_id, None)
    if running is not None and not running.done():
        running.cancel()
        return True
    return False


def _cancel_queued_delivery_wake(root_task_id: str) -> bool:
    """取消尚未进入 session.run 的合并等待回灌，返回是否拦截到了排队项。"""
    suffix = f"|{root_task_id}"
    intercepted = False
    for key in [k for k in list(_rt.delivery_pending) if k.endswith(suffix)]:
        if key in _rt.delivery_pending:
            _rt.delivery_pending.pop(key, None)
            intercepted = True
        ft = _rt.delivery_flush_tasks.pop(key, None)
        if ft is not None and not ft.done():
            ft.cancel()
    return intercepted


def cancel_running_root(root_task_id: str, *, clear_delivery: bool = True) -> int:
    """取消整棵任务树下所有在途协程，并清理待回灌队列。"""
    node_ids = set(_rt.root_running_nodes.pop(root_task_id, set()))
    node_ids.add(root_task_id)
    cancelled = sum(1 for nid in node_ids if cancel_running_node(nid))
    if clear_delivery:
        discard_interactive_relay_root(root_task_id)
        _cancel_queued_delivery_wake(root_task_id)
    return cancelled


def has_pending_interactive_deliveries() -> bool:
    """进程内是否仍有等待回灌给主人格的交互式子任务。"""
    return bool(_rt.deferred_delivery_roots or _rt.delivery_pending or _rt.delivery_flush_tasks)


def discard_interactive_relay_root(root_id: str) -> None:
    """撤销 interactive + deferred 登记。"""
    _rt.interactive_relay_roots.discard(root_id)
    _rt.deferred_delivery_roots.discard(root_id)
    _rt.inline_claimed_roots.pop(root_id, None)


def mark_deferred_main_delivery(root_id: str) -> None:
    """超时后保持静默，完成后改走 ``_wake_main_agent_for_delivery``。"""
    _rt.interactive_relay_roots.add(root_id)
    _rt.deferred_delivery_roots.add(root_id)


def claim_inline_delivery(root_id: str, *, track_delivery: bool = True, now: float | None = None) -> bool:
    """内联/轮询原子认领终态交付权：拦截未触发或排队中的后台回灌，严防双发。"""
    rid = (root_id or "").strip()
    if not rid:
        return False
    claimed = False
    if rid in _rt.deferred_delivery_roots:
        _rt.deferred_delivery_roots.discard(rid)
        _cancel_queued_delivery_wake(rid)
        claimed = True
    elif _cancel_queued_delivery_wake(rid):
        claimed = True
    if claimed and track_delivery and rid not in _rt.delivered_roots:
        _rt.inline_claimed_roots[rid] = now if now is not None else time.time()
    return claimed


def release_inline_claim(root_id: str) -> None:
    """认领后查无任务行时回滚内联认领记号，避免长期滞留 completed_queued。"""
    rid = (root_id or "").strip()
    if rid:
        _rt.inline_claimed_roots.pop(rid, None)


def release_inline_claimed_roots(extra: MutableMapping[str, object]) -> None:
    """主通道异常中断或静默结束时清理本轮未送达的内联认领记号，防残留 completed_queued。"""
    raw = extra[_INLINE_CLAIMED_EXTRA_KEY] if _INLINE_CLAIMED_EXTRA_KEY in extra else None
    if not isinstance(raw, list):
        return
    for item in raw:
        if isinstance(item, str) and item.strip():
            release_inline_claim(item)
    raw.clear()


_INLINE_CLAIMED_EXTRA_KEY = "inline_claimed_roots"


def record_inline_claimed_root(extra: MutableMapping[str, object], root_id: str) -> None:
    """记录本轮内联认领但尚未确认发出的根任务，供收尾发送后统一打 delivered。"""
    rid = (root_id or "").strip()
    if not rid:
        return
    raw = extra[_INLINE_CLAIMED_EXTRA_KEY] if _INLINE_CLAIMED_EXTRA_KEY in extra else None
    if isinstance(raw, list):
        if rid not in raw:
            raw.append(rid)
        return
    extra[_INLINE_CLAIMED_EXTRA_KEY] = [rid]


def mark_inline_claimed_roots_delivered(extra: MutableMapping[str, object]) -> None:
    """主通道完成可见回复后，将本轮内联认领的根任务标为已送达。"""
    raw = extra[_INLINE_CLAIMED_EXTRA_KEY] if _INLINE_CLAIMED_EXTRA_KEY in extra else None
    if not isinstance(raw, list):
        return
    for item in raw:
        if isinstance(item, str) and item.strip():
            mark_root_delivered(item)
    raw.clear()


DeliveryPhase = Literal["running", "completed_queued", "delivered"]


def _prune_delivery_timestamps(ts_now: float) -> None:
    for store in (_rt.inline_claimed_roots, _rt.delivered_roots):
        for k in [k for k, ts in store.items() if ts_now - ts > _DELIVERED_ROOT_TTL_SEC]:
            store.pop(k, None)


def mark_root_delivered(root_id: str, *, now: float | None = None) -> None:
    """标记该根任务已实际通过主通道或兜底通道送达用户。"""
    rid = (root_id or "").strip()
    if not rid:
        return
    ts_now = now if now is not None else time.time()
    _prune_delivery_timestamps(ts_now)
    _rt.inline_claimed_roots.pop(rid, None)
    _rt.delivered_roots[rid] = ts_now


def get_delivery_phase(root_id: str, *, now: float | None = None) -> DeliveryPhase:
    """区分终态任务的真实出站阶段：running / completed_queued（待主通道发出）/ delivered（已送达）。"""
    rid = (root_id or "").strip()
    if not rid:
        return "running"
    ts_now = now if now is not None else time.time()
    _prune_delivery_timestamps(ts_now)
    if rid in _rt.delivered_roots:
        return "delivered"
    suffix = f"|{rid}"
    if (
        rid in _rt.active_delivery_wakes
        or rid in _rt.deferred_delivery_roots
        or rid in _rt.inline_claimed_roots
        or any(key.endswith(suffix) for key in _rt.delivery_pending)
    ):
        return "completed_queued"
    return "running"


def _consume_interactive_relay(root_id: str) -> bool:
    """读即弃：是否 interactive 静默。"""
    if root_id in _rt.interactive_relay_roots:
        _rt.interactive_relay_roots.discard(root_id)
        return True
    return False


def _consume_deferred_main_delivery(root_id: str) -> bool:
    """读即弃：是否需唤醒主人格。"""
    if root_id in _rt.deferred_delivery_roots:
        _rt.deferred_delivery_roots.discard(root_id)
        return True
    return False


_DELIVERY_CARD_LIMIT = 8


_INLINE_CLAIM_DELIVERY_NOTE = (
    "[delivery_state=completed_queued]（产物尚未发给用户，须由你本轮发出；未发出前严禁声称已送达）"
)


def _task_attribution_bits(task: AIAgentTask, owner: str) -> list[str]:
    bits: list[str] = []
    if owner:
        bits.append(f"发起人：`@{owner}`")
    if isinstance(task.created_at, datetime):
        bits.append(f"发起时间：{task.created_at.strftime('%H:%M:%S')}")
    goal_brief = " ".join((task.goal or "").split())[:40]
    if goal_brief:
        bits.append(f"原提问：{goal_brief}")
    return bits


def _build_delivery_for_main_agent(
    task: AIAgentTask,
    raw_result: str,
    arts: Sequence[AIAgentArtifact],
    *,
    allow_render: bool = True,
    recurring_root_hint: str = "",
) -> tuple[str, tuple[str, ...]]:
    """统一终态交付收据与结构化待发图片句柄（同步纯计算核心）。"""
    from gsuid_core.ai_core.planning.tool_output_store import (
        PersistedHandleCard,
        load_payload_text,
        is_raster_image_mime,
    )
    from gsuid_core.ai_core.planning.tool_output_helper import payload_is_long_structured

    owner = (task.owner_user_id or "").strip()
    attr_bits = _task_attribution_bits(task, owner)
    if task.status == "failed":
        reason = (task.failure_reason or raw_result or "执行受阻").strip()[:360]
        parts = [f"【子任务未完成】任务#{task.ordinal}「{task.display_name}」未能完成。"]
        if attr_bits:
            parts.append("｜".join(attr_bits) + "。")
        parts.append(f"内部受阻原因（仅供知情，勿对用户复述内部细节，禁止为此出图）: {reason}")
        return "\n".join(parts), ()

    selected_arts, primary_art = select_delivery_artifacts(task, arts)
    truncated_cards = len(selected_arts) > _DELIVERY_CARD_LIMIT
    if truncated_cards:
        # 超限时优先保留主产物与最新非日志产物，防止早期探针挤掉终稿
        ordered = sorted(
            enumerate(selected_arts),
            key=lambda pair: (
                0 if (primary_art is not None and pair[1].id == primary_art.id) else 1,
                1 if pair[1].artifact_kind == "log" else 0,
                -pair[0],
            ),
        )
        picked_arts = [a for _, a in ordered[:_DELIVERY_CARD_LIMIT]]
    else:
        picked_arts = selected_arts
    cards: List[str] = []
    seen_ids: set[str] = set()
    for a in picked_arts:
        seen_ids.add(a.id)
        mime = a.mime or "text/plain"
        is_img = bool(a.payload_path) and is_raster_image_mime(mime)
        body = ""
        if not is_img:
            loaded, err = load_payload_text(payload_inline=a.payload_inline, payload_path=a.payload_path or "")
            body = loaded if not err else (a.payload_inline or a.summary or "")
        size = len(body.encode("utf-8")) if body else 0
        is_long = (not is_img) and payload_is_long_structured(body)
        card = PersistedHandleCard(
            id=a.id,
            kind="image" if is_img else "artifact",
            mime=mime,
            summary=(a.summary or body[:200] or "")[:200],
            size_bytes=size,
            read_tool="read_handle",
            long_structured=is_long,
            speech_expand=False,
            render_allowed=allow_render and is_long,
        )
        cards.append(card.format())
    primary = primary_art.id if primary_art is not None else ""
    primary_is_image = (
        primary_art is not None and bool(primary_art.payload_path) and is_raster_image_mime(primary_art.mime or "")
    )
    direct_media = [
        m.group(0)
        for m in MEDIA_HANDLE_RE.finditer(raw_result or "")
        if not m.group(0).startswith("res_") and m.group(0) not in seen_ids
    ]
    image_ids: list[str] = []
    if task.status == "completed":
        if primary and primary_is_image:
            image_ids.append(primary)
        for token in extract_rm_image_ids_from_hint(raw_result or ""):
            if token not in image_ids:
                image_ids.append(token)

    if task.status == "waiting_approval":
        status_word = "等待审批"
    elif task.status == "cancelled":
        status_word = "已取消"
    else:
        status_word = "已完成"
    parts = [f"【子任务交付】任务#{task.ordinal}「{task.display_name}」{status_word}。"]
    if attr_bits:
        tail_rule = "。本帧产物只发给该发起人，禁止改 user_id，禁止发送其它任务的句柄。" if owner else "。"
        parts.append("｜".join(attr_bits) + tail_rule)
    if recurring_root_hint:
        parts.append(recurring_root_hint)
    if cards:
        parts.append("产物句柄卡：")
        parts.extend(cards)
        if primary and primary_is_image:
            parts.append(f"💡 主图：`{primary}` → send_message_by_ai(image_id=)。")
        if truncated_cards and raw_result.strip():
            parts.append(f"结论摘要: {raw_result.strip()[:400]}")
    elif raw_result.strip():
        parts.append(f"结论摘要: {raw_result.strip()[:400]}")
    if direct_media:
        uniq_media = ", ".join(list(dict.fromkeys(direct_media))[:4])
        parts.append(f"💡 媒体资源: {uniq_media} → send_message_by_ai 对应媒体参数发送（勿把句柄写入台词）。")
    return "\n".join(parts), tuple(image_ids)


def _format_delivery_for_main_agent(
    task: AIAgentTask,
    raw_result: str,
    arts: Sequence[AIAgentArtifact],
    *,
    allow_render: bool = True,
    recurring_root_hint: str = "",
) -> str:
    """兼容旧调用点的文本包装（直接复用 _build_delivery_for_main_agent）。"""
    receipt, _image_ids = _build_delivery_for_main_agent(
        task,
        raw_result,
        arts,
        allow_render=allow_render,
        recurring_root_hint=recurring_root_hint,
    )
    return receipt


async def _resolve_active_recurring_root_hint(task: AIAgentTask) -> str:
    """仅当本节点属于仍在 armed 的周期模板时，返回所属周期树提示行。"""
    from gsuid_core.ai_core.control.lines import recurring_delivery_root_line

    if task.template_subtask_id:
        tpl_sub = await AIAgentTask.get_by_id(task.template_subtask_id)
        if tpl_sub is None or tpl_sub.recurring_status != RecurringStatus.ARMED or tpl_sub.status == "paused":
            return ""
        root = await AIAgentTask.get_by_id(task.root_task_id) if task.root_task_id else None
        if root is None or root.status in ("failed", "cancelled", "completed", "paused"):
            return ""
        return recurring_delivery_root_line(root.ordinal, root.id)

    tpl_root_id = task.template_root_id or ""
    if not tpl_root_id and task.root_task_id and task.root_task_id != task.id:
        parent_root = await AIAgentTask.get_by_id(task.root_task_id)
        if parent_root is not None and parent_root.template_root_id:
            tpl_root_id = parent_root.template_root_id
    if tpl_root_id:
        tpl_root = await AIAgentTask.get_by_id(tpl_root_id)
        if (
            tpl_root is not None
            and tpl_root.recurring_status == RecurringStatus.ARMED
            and tpl_root.status not in ("failed", "cancelled", "completed", "paused")
        ):
            return recurring_delivery_root_line(tpl_root.ordinal, tpl_root.id)
    return ""


async def _build_task_delivery_payload(
    task: AIAgentTask,
    raw_result: str = "",
    arts: Optional[Sequence[AIAgentArtifact]] = None,
    *,
    allow_render: bool = True,
    inline_claimed: bool = False,
) -> tuple[str, tuple[str, ...]]:
    """统一终态交付收据与待发图片句柄（子节点按节点取产物防上游污染，根节点按整树汇总）。"""
    if task.status == "failed":
        resolved_arts: Sequence[AIAgentArtifact] = ()
    elif arts is not None:
        resolved_arts = arts
    elif task.parent_task_id:
        resolved_arts = await AIAgentArtifact.list_for_task(task.id)
    else:
        resolved_arts = await AIAgentArtifact.list_for_root(task.root_task_id or task.id)
    recurring_hint = "" if task.status == "failed" else await _resolve_active_recurring_root_hint(task)
    receipt, image_ids = _build_delivery_for_main_agent(
        task,
        raw_result,
        resolved_arts,
        allow_render=allow_render,
        recurring_root_hint=recurring_hint,
    )
    if inline_claimed and task.status == "completed":
        return f"{receipt}\n{_INLINE_CLAIM_DELIVERY_NOTE}", image_ids
    return receipt, image_ids


async def format_task_delivery_receipt(
    task: AIAgentTask,
    raw_result: str = "",
    arts: Optional[Sequence[AIAgentArtifact]] = None,
    *,
    allow_render: bool = True,
    inline_claimed: bool = False,
) -> str:
    """统一终态交付收据文本包装（保持外部签名兼容）。"""
    receipt, _image_ids = await _build_task_delivery_payload(
        task,
        raw_result,
        arts,
        allow_render=allow_render,
        inline_claimed=inline_claimed,
    )
    return receipt


# 回灌合并：payload 按 session|root 存最新，延迟 task 控唤醒合并节奏
def stale_interactive_group_minutes(task: AIAgentTask, *, now: Optional[datetime] = None) -> int:
    """一次性群聊交互子任务超时则返回已耗时分钟数，否则返回 0。"""
    if task.parent_task_id or task.recurring_trigger or task.template_root_id or task.template_subtask_id:
        return 0
    if (task.user_type if task.user_type in _VALID_USER_TYPES else "direct") == "direct":
        return 0
    created = task.created_at
    if not isinstance(created, datetime):
        return 0
    elapsed = ((now or datetime.now(tz=created.tzinfo)) - created).total_seconds()
    return max(1, int(elapsed // 60)) if elapsed >= _STALE_INTERACTIVE_GROUP_DELIVERY_SEC else 0


def _delivery_wake_key(session_id: str, root_id: str) -> str:
    return f"{session_id}|{root_id}"


def _prune_delivery_wake_hits(key: str, now: float) -> list[float]:
    hits = _rt.delivery_wake_hits[key] if key in _rt.delivery_wake_hits else []
    kept = [ts for ts in hits if now - ts <= _DELIVERY_WAKE_WINDOW_SEC]
    if kept:
        _rt.delivery_wake_hits[key] = kept
    elif key in _rt.delivery_wake_hits:
        del _rt.delivery_wake_hits[key]
    return kept


def record_delivery_wake(session_id: str, root_id: str, *, now: float | None = None) -> int:
    """记下这条任务根的一次回灌，返回窗口内次数。"""
    sid = (session_id or "").strip()
    rid = (root_id or "").strip()
    if not sid or not rid:
        return 0
    ts = now if now is not None else time.time()
    key = _delivery_wake_key(sid, rid)
    kept = _prune_delivery_wake_hits(key, ts)
    kept.append(ts)
    _rt.delivery_wake_hits[key] = kept
    return len(kept)


def should_block_nested_delegate(session_id: str, root_id: str, *, now: float | None = None) -> bool:
    """同一条任务根在短窗内第 N 次回灌禁止再委派。别的根不共享次数。"""
    sid = (session_id or "").strip()
    rid = (root_id or "").strip()
    if not sid or not rid:
        return False
    ts = now if now is not None else time.time()
    kept = _prune_delivery_wake_hits(_delivery_wake_key(sid, rid), ts)
    return len(kept) >= _DELIVERY_WAKE_MAX


def delivery_wake_blocks_new_delegate(session_id: str) -> bool:
    """本回灌帧是否已用完这条任务根的嵌套委派次数。"""
    return should_block_nested_delegate(session_id, current_delivery_root_id())


async def _wake_main_agent_for_delivery(task: AIAgentTask, raw_result: str) -> None:
    """能力代理完成后回灌主 session；同 root 短窗合并为一次。"""
    session_id = (task.session_id or "").strip()
    root_id = task.root_task_id or task.id
    key = f"{session_id}|{root_id}"
    # 同 root 二次完成：payload 覆盖为最新，避免 wake 用过期结果
    _rt.delivery_pending[key] = (task, raw_result)
    existing = _rt.delivery_flush_tasks[key] if key in _rt.delivery_flush_tasks else None
    if existing is not None and not existing.done():
        return

    async def _flush() -> None:
        try:
            await asyncio.sleep(_DELIVERY_COALESCE_SEC)
            _rt.delivery_flush_tasks.pop(key, None)
            item = _rt.delivery_pending.pop(key, None)
            if item is not None:
                await _wake_main_agent_for_delivery_now(item[0], item[1])
        except Exception as e:
            logger.warning(t("log.ai.delivery_coalesce_flush_skip", e=e))
            _rt.delivery_flush_tasks.pop(key, None)
            _rt.delivery_pending.pop(key, None)

    _rt.delivery_flush_tasks[key] = asyncio.create_task(_flush())


async def _wake_main_agent_for_delivery_now(task: AIAgentTask, raw_result: str) -> None:
    """实际唤醒主人格（合并后单次）。"""
    stale_mins = stale_interactive_group_minutes(task)
    if stale_mins > 0:
        logger.warning(t("log.ai.kanban_stale_delivery_suppressed", task=task.id[:8], mins=stale_mins))
        return
    is_failed = task.status == "failed"
    from gsuid_core.ai_core.agent_node.registry import persona_allows_capability_agent

    allow_render = (not is_failed) and persona_allows_capability_agent(task.persona_name, "render_agent")
    delivery, delivery_image_ids = await _build_task_delivery_payload(task, raw_result, allow_render=allow_render)
    ev = _build_event(task)
    bot = _get_bot(task, ev)

    from gsuid_core.ai_core.async_delivery import (
        build_delivery_hints,
        resolve_live_session,
        note_delivery_followup_if_sent,
    )

    session_id = (task.session_id or "").strip()
    session = await resolve_live_session(session_id, ev, bot)

    if session is None or bot is None:
        logger.warning(
            t(
                "log.ai.kanban_deferred_wake_fallback_relay",
                task=task.id[:8],
                reason=f"session={session is not None},bot={bot is not None}",
            )
        )
        if bot is not None and not is_failed:
            short = _sanitize_fallback_spoken(raw_result or "")
            if short and await _notify(
                task,
                short,
                trigger_reason=f"delivery_no_session:{task.display_name}",
            ):
                mark_root_delivered((task.root_task_id or task.id).strip())
        return

    root_id = (task.root_task_id or task.id).strip()
    owner = (task.owner_user_id or "").strip()
    _user_type = task.user_type if task.user_type in _VALID_USER_TYPES else "direct"
    is_group = _user_type != "direct"
    at_hint, title_ban = build_delivery_hints(
        owner=owner,
        is_group=is_group,
        persona_name=task.persona_name,
    )
    from gsuid_core.ai_core.control.lines import failure_wake_line, delivery_wake_line

    frame_text = (
        failure_wake_line(delivery, at_hint, title_ban)
        if is_failed
        else delivery_wake_line(delivery, at_hint, title_ban, allow_render=allow_render)
    )
    from gsuid_core.ai_core.inbox.turn import detached_turn_scope

    record_delivery_wake(session_id, root_id)
    root_token = bind_delivery_root(root_id)
    wake_token = bind_delivery_wake_payload(
        DeliveryWakePayload(
            image_ids=() if is_failed else delivery_image_ids,
            is_failed=is_failed,
        )
    )
    _rt.active_delivery_wakes.add(root_id)
    try:
        with detached_turn_scope():
            await session.run(
                user_message=frame_text,
                bot=bot,
                ev=ev,
                return_mode="by_bot",
                has_active_task=not is_failed,
                is_framework_injection=True,
            )
    except AIDisabledError as e:
        logger.info(t("log.ai.gate_disabled_capability", capability=e.capability or "agent_run"))
        return
    finally:
        _rt.active_delivery_wakes.discard(root_id)
        reset_delivery_wake_payload(wake_token)
        reset_delivery_root(root_token)
    expects_image = (not is_failed) and bool(delivery_image_ids)
    delivered_ok = (
        session.last_run_sent_image
        if expects_image
        else (session.last_run_sent_visible_reply or session.last_run_sent_image)
    )
    if delivered_ok:
        mark_root_delivered(root_id)
    note_delivery_followup_if_sent(
        session,
        session_id=session_id,
        ev=ev,
        owner=owner,
        is_group=is_group,
    )
    logger.info(t("log.ai.kanban_deferred_main_delivery_done", task=task.id[:8]))


async def _finish_capability_delivery(
    *,
    root: AIAgentTask,
    child: AIAgentTask,
    raw_result: str,
    bot: Optional[Bot],
    no_broadcast: bool = False,
    is_failure: bool = False,
    is_approval: bool = False,
) -> None:
    """能力代理终态统一出口：交互/有主 session → 回灌主人格；否则极简推群。"""
    interactive = _consume_interactive_relay(root.id)
    deferred = _consume_deferred_main_delivery(root.id)

    if no_broadcast and not deferred:
        # 交互同步等待中：主人格会自己收 tool_return；非交互无播报则静默
        return

    # 交互：仅 deferred 时唤醒（同步已完成则主人格已在 create_subagent 内拿到结果）
    if interactive:
        if deferred and bot is not None:
            await _wake_main_agent_for_delivery(child, raw_result)
        elif deferred and bot is None:
            logger.warning(t("log.ai.kanban_fail_send_msg_task_failed", p0=child.ordinal))
        return

    # 非交互但绑定了主 session：同样回灌主人格（像真人触发），不用 Relay
    sid = (child.session_id or root.session_id or "").strip()
    if sid and bot is not None and not no_broadcast:
        await _wake_main_agent_for_delivery(child, raw_result)
        return

    # 无主 session 的纯后台：失败/审批/结论走 notify，不跑 Kanban_Relay LLM
    if is_failure:
        if await _notify_failure(root, child, raw_result):
            mark_root_delivered(root.id)
        return
    if is_approval or (raw_result and not no_broadcast):
        short = _sanitize_fallback_spoken(raw_result)
        if short and await _notify(
            child,
            short,
            trigger_reason=(
                f"approval_request:{child.display_name}" if is_approval else f"subtask={child.display_name}"
            ),
        ):
            mark_root_delivered(root.id)


async def _run_one_task_node(root: AIAgentTask, child: AIAgentTask) -> None:
    """派活单个子任务节点。"""
    lock = kanban.get_task_node_lock(child.id)
    if lock.locked():
        active_cap = _rt.running_node_tasks[child.id] if child.id in _rt.running_node_tasks else None
        if active_cap is not None and not active_cap.done() and not active_cap.cancelled():
            return
    async with lock:
        # 再读一次最新状态防 race
        fresh = await AIAgentTask.get_by_id(child.id)
        if fresh is None or fresh.status != "pending":
            return

        # 派活前按主人名单拦截：user_pm 可被任务行伪造，只认 owner_user_id。
        from gsuid_core.ai_core.tool_risk import refuse_master_only_node
        from gsuid_core.ai_core.agent_node import get_node

        ev = _build_event(fresh)
        blocked = refuse_master_only_node(ev, get_node(fresh.agent_profile or ""))
        if blocked:
            await kanban.mark_subtask_failed(fresh, blocked)
            await _finish_capability_delivery(
                root=root,
                child=fresh,
                raw_result=blocked,
                bot=_get_bot(fresh, ev),
                is_failure=True,
            )
            return

        # 1) 条件 SQL 抢锁（同步回写 fresh.status）
        won = await kanban.mark_subtask_running(fresh)
        if not won:
            return

        # 2) 绑定工作区 + 上下文
        workspace = ensure_workspace(root.id, fresh.id, agent_profile=fresh.agent_profile)
        plan_ctx = PlanRunContext(
            task_id=fresh.id,
            step_id=None,
            root_task_id=root.id,
            artifact_workspace=workspace,
            allowed_write_roots=[workspace],
            agent_profile=fresh.agent_profile,
        )
        token = bind_plan_context(plan_ctx)

        ev = _build_event(fresh)
        bot = _get_bot(fresh, ev)
        upstream = await _collect_upstream_artifacts(fresh)
        prompt = _format_subtask_prompt(root, fresh, upstream)

        # 3) 让能力代理执行（登记在途协程供暂停/终结/改派即时中断）
        raw_result: str = ""
        cap_task: asyncio.Task[str] | None = None
        try:
            from gsuid_core.ai_core.capability_agents.runner import run_capability_agent

            profile_id = fresh.agent_profile or "research_agent"
            cap_task = asyncio.create_task(
                run_capability_agent(
                    profile_id=profile_id,
                    task=prompt,
                    ev=ev,
                    bot=bot,
                    session_id_suffix=f"kanban_{root.id[:6]}_{fresh.id[:6]}",
                    persona_name=fresh.persona_name or root.persona_name or "",
                )
            )
            with track_running_node(root.id, fresh.id, cap_task):
                async with asyncio.timeout(_KANBAN_NODE_HARD_TIMEOUT_SEC) as _hard_to:
                    raw_result = await cap_task
        except TimeoutError as e:
            if _hard_to.expired():
                if cap_task is not None:
                    if not cap_task.done():
                        cap_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await cap_task
                mins = max(1, int(_KANBAN_NODE_HARD_TIMEOUT_SEC // 60))
                reason = f"执行超时（超过 {mins} 分钟）"
                logger.warning(t("log.ai.kanban_node_hard_timeout", task=fresh.id[:8], mins=mins))
            else:
                logger.exception(t("log.ai.kanban_subtask_raised_fail", e=e))
                reason = f"{type(e).__name__}: {e}"
            await kanban.mark_subtask_failed(fresh, reason)
            await _finish_capability_delivery(
                root=root,
                child=fresh,
                raw_result=reason,
                bot=bot,
                is_failure=True,
            )
            return
        except asyncio.CancelledError:
            cur_node = await AIAgentTask.get_by_id(fresh.id)
            cur_root = await AIAgentTask.get_by_id(root.id) if root.id != fresh.id else cur_node
            if (cur_node is not None and cur_node.status != "running") or (
                cur_root is not None and cur_root.status in ("paused", "failed", "cancelled")
            ):
                return
            raise
        except Exception as e:
            logger.exception(t("log.ai.kanban_subtask_raised_fail", e=e))
            err_reason = f"{type(e).__name__}: {e}"
            await kanban.mark_subtask_failed(fresh, err_reason)
            await _finish_capability_delivery(
                root=root,
                child=fresh,
                raw_result=err_reason,
                bot=bot,
                is_failure=True,
            )
            return
        finally:
            reset_plan_context(token)

        # 3.5) 剥离静默标记：能力代理声明"本轮无值得播报"时，完成+归档但不推群
        raw_result, no_broadcast = _strip_no_broadcast(raw_result)
        if no_broadcast and not raw_result:
            # 纯标记输出也要留档，下游依赖本节点 artifact 时不至于拿到空上游
            raw_result = "（本轮无值得播报的进展）"

        # 4) 挂起、暂停、取消或已被重派重置为 pending 时：禁止反写 completed 或回灌发群。
        latest = await AIAgentTask.get_by_id(fresh.id)
        latest_root = await AIAgentTask.get_by_id(root.id) if root.id != fresh.id else latest
        if latest is None or latest.status != "running":
            return
        if latest_root is not None and latest_root.status in ("paused", "failed", "cancelled"):
            return
        from gsuid_core.ai_core.capability_agents.runner import is_capability_error_text

        if is_capability_error_text(raw_result or ""):
            err_body = (raw_result or "").strip()[:1000]
            await kanban.mark_subtask_failed(fresh, err_body)
            await _finish_capability_delivery(
                root=root,
                child=fresh,
                raw_result=err_body,
                bot=bot,
                no_broadcast=no_broadcast,
                is_failure=True,
            )
            return

        output_id = latest.output_artifact_id if latest and latest.output_artifact_id else ""
        if not output_id and raw_result:
            art = await put_artifact(
                payload=raw_result[:120000],
                summary=f"子任务自动留档：{fresh.display_name}"[:512],
                mime="text/plain",
                artifact_kind="output",
                plan_ctx=plan_ctx,
            )
            if art is not None:
                output_id = art.id
        from gsuid_core.ai_core.planning.tool_output_helper import persist_subagent_result

        try:
            await persist_subagent_result(
                profile=fresh.agent_profile or "",
                content=raw_result,
                task=fresh,
                res_handle=output_id or "",
                is_silent_check=no_broadcast and is_silent_payload(raw_result),
            )
        except Exception as _pe:
            logger.debug(t("log.ai.persist_subagent_result_skip", e=_pe))

        await kanban.mark_subtask_completed(fresh, output_artifact_id=output_id)
        if no_broadcast:
            logger.debug(
                t(
                    "log.ai.kanban_subtask_declared_silence",
                    p0=fresh.display_name,
                    KANBAN_NO_BROADCAST_MARK=KANBAN_NO_BROADCAST_MARK,
                )
            )
        await _finish_capability_delivery(
            root=root,
            child=fresh,
            raw_result=raw_result or "",
            bot=bot,
            no_broadcast=no_broadcast,
        )


async def _notify_failure(root: AIAgentTask, child: AIAgentTask, reason: str) -> bool:
    """子任务失败时按 failure_policy 通知主人格，返回是否实际送出。默认 notify_persona。

    §8.1 改造：失败播报同样走 ``emit_proactive_message``——否则主 session 不知道
    任务失败发生过，用户追问"刚那条警告是啥意思"时主人格会失忆。
    """
    policy = root.failure_policy or "notify_persona"
    if policy == "auto_abort":
        await kanban.fail_task_tree(root.id, f"子任务 {child.display_name} 失败：{reason[:200]}")
        return await _notify(
            child,
            f"⚠️ 任务「{root.display_name}」整树终止：{reason[:200]}",
            trigger_reason=f"failure_abort:{child.display_name}",
        )
    # notify_persona：把失败原因转告人格，让主人格走 respawn / fail 决策
    spoken = (
        f"⚠️ 子任务「{child.display_name}」失败：{reason[:300]}\n"
        f"请用 respawn_subtask 修参数重派（达上限会自动转 waiting_approval）；"
        f"或 fail_task_tree 终结整树。"
    )
    return await _notify(
        child,
        spoken,
        trigger_reason=f"failure:{child.display_name}",
    )


async def execute_ready_tasks(root_task_id: str) -> None:
    """Kanban 调度核心：扫描任务树，把所有可跑的子任务并发派活。

    三种调度形态：
    - **多步任务树**：根任务聚合 + N 子任务，按依赖 / not_before 并发派活；
    - **叶子根（单步自执行）**：根任务自身带 ``agent_profile`` 且无子任务，
      此时直接把根任务作为单一可执行节点派出，跳过子任务循环。这是
      ``create_subagent(agent_profile=...)`` 的承载形态，避免冗余的"根 + 1 子任务"
      双节点结构（实测会话 e05e495b 主人投诉点）。
    - **周期模板根**（``recurring_status='armed'`` 且 ``recurring_trigger`` 非空）：
      永远不在此处直接执行——它们只是被克隆的样板，由 ``recurring._fire_template``
      到点克隆出实例树后再走本函数推进实例。
    """
    from gsuid_core.ai_core.inbox.turn import detached_turn_scope

    # 后台任务树可能在前台对话内经 create_task 派发，必须在入口脱离前台轮次与出站绑定。
    with detached_turn_scope():
        await _execute_ready_tasks_detached(root_task_id)


async def _execute_ready_tasks_detached(root_task_id: str) -> None:
    root, children = await kanban.get_task_tree(root_task_id)
    if root is None:
        return
    if root.status in ("completed", "failed", "cancelled", "paused"):
        return
    if root.recurring_trigger and root.recurring_status == RecurringStatus.ARMED:
        logger.debug(
            t(
                "log.ai.kanban_skipping_direct_scheduling_skip",
                root_task_id=root_task_id,
            )
        )
        return

    # 叶子根：直接把 root 当作单一执行节点派出
    if kanban.is_leaf_root(root, len(children)):
        if root.status == "pending":
            logger.info(
                t(
                    "log.ai.kanban_scheduling_leaf_root_task",
                    root_task_id=root_task_id,
                    p0=root.agent_profile,
                )
            )
            await _run_one_task_node(root, root)
        # 叶子根状态由 _run_one_task_node 自己写完，不需要 refresh_root_status
        return

    # 先把"依赖已满足、可以 arm"的周期子任务模板挂到 APScheduler—— 这一步对一棵新树第一次 kick 时把 init
    await _maybe_arm_recurring_subtasks(root.id)

    ready = kanban.get_ready_child_tasks(children, root_status=root.status)
    if not ready:
        await kanban.refresh_root_status(root_task_id)
        return

    logger.info(t("log.ai.kanban_scheduling_root_task_id", root_task_id=root_task_id, p0=len(ready)))
    runners = [_run_one_task_node(root, c) for c in ready]
    await asyncio.gather(*runners, return_exceptions=True)
    await kanban.refresh_root_status(root_task_id)

    # 若仍有 pending 且依赖刚刚解锁，递归再跑一轮——但限制最多 4 层避免死循环
    await _schedule_continuation(root_task_id, depth=0)


async def _maybe_arm_recurring_subtasks(root_task_id: str) -> None:
    """持根刷新锁重读最新状态并 arm 依赖已满足的周期子任务模板，防与暂停竞态。"""
    async with kanban.get_root_refresh_lock(root_task_id):
        fresh_root, fresh_children = await kanban.get_task_tree(root_task_id)
        if fresh_root is None:
            return
        ready_templates = kanban.get_pending_recurring_templates_ready_to_arm(
            fresh_children,
            root_status=fresh_root.status,
        )
        for tpl in ready_templates:
            try:
                ok, msg = await kanban.arm_recurring_subtask(tpl, tpl.recurring_trigger or "")
                if not ok:
                    logger.warning(t("log.ai.kanban_arm_recurring_subtask_fail", p0=tpl.id, p1=fresh_root.id, msg=msg))
            except Exception as e:
                logger.exception(t("log.ai.kanban_arming_recurring_subtask_fail", p0=tpl.id, p1=fresh_root.id, e=e))


async def _schedule_continuation(root_task_id: str, depth: int) -> None:
    if depth >= 4:
        return
    root, children = await kanban.get_task_tree(root_task_id)
    if root is None or root.status in ("completed", "failed", "cancelled", "paused"):
        return
    # 上游子任务刚完成可能解锁周期子任务的依赖 → 再 arm 一遍
    await _maybe_arm_recurring_subtasks(root.id)
    new_ready = kanban.get_ready_child_tasks(children, root_status=root.status)
    if not new_ready:
        return
    runners = [_run_one_task_node(root, c) for c in new_ready]
    await asyncio.gather(*runners, return_exceptions=True)
    await kanban.refresh_root_status(root_task_id)
    await _schedule_continuation(root_task_id, depth=depth + 1)


async def kick_root(root_task_id: str) -> None:
    """立即触发一次调度（创建 / 恢复 / 重派后调用）。"""
    try:
        await execute_ready_tasks(root_task_id)
    except Exception as e:
        logger.exception(t("log.ai.kanban_kick_root_fail", e=e))
        await AIAgentTaskLog.add_log(root_task_id, "decision", f"调度异常：{type(e).__name__}: {e}")
