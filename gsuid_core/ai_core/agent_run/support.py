"""Run-once 与 GsCoreAIAgent 共享的纯函数 / 常量（无循环依赖）。

测试可继续 ``from gsuid_core.ai_core.gs_agent import ...``（主模块 re-export）。
"""

from __future__ import annotations

import re
import json
from typing import TYPE_CHECKING, Dict, List, Tuple, Union, Literal, Optional, Protocol, Sequence
from collections.abc import Mapping, Awaitable

from pydantic_ai.messages import (
    ImageUrl,
    UserContent,
    ModelMessage,
    ModelRequest,
    ToolCallPart,
    BinaryContent,
    ToolReturnPart,
    UserPromptPart,
)

from gsuid_core.models import Event
from gsuid_core.ai_core.rag.tools import NON_SEARCHABLE_TOOL_CATEGORIES
from gsuid_core.ai_core.control.lines import (
    THRASH_FUSE_NUDGE as _THRASH_FUSE_NUDGE,  # noqa: F401
    STATUS_INQUIRY_HINT as _STATUS_INQUIRY_HINT,  # noqa: F401
    SCHED_TASK_NOUN_BASE,
    TOOLS_EXECUTION_GATED_DENY,
)
from gsuid_core.ai_core.session_logger import AISessionLogger
from gsuid_core.ai_core.agent_run.state import RunOnceState
from gsuid_core.ai_core.history_compact import _is_framework_prompt_content
from gsuid_core.ai_core.control.directive import CONTROL_ENVELOPE_TAG
from gsuid_core.ai_core.capability_agents.delegation_contracts import (
    tool_call_targets_render_agent as _tool_call_targets_render_agent_core,
)

if TYPE_CHECKING:
    from gsuid_core.bot import Bot
    from gsuid_core.ai_core.meme.database_model import AiMemeRecord

# 写入类日程/看板工具：PIN 拒绝或失败不算生效。list/evaluate 只读，不算。
_EFFECTUAL_WRITE_TOOLS: frozenset[str] = frozenset(
    {
        "schedule_task",
        "modify_scheduled_task",
        "cancel_scheduled_task",
        "pause_scheduled_task",
        "resume_scheduled_task",
        "register_kanban_task",
        "respawn_subtask",
        "fail_task_tree",
        "pause_my_kanban_tree",
        "resume_my_kanban_tree",
        "disarm_my_recurring_template",
    }
)


def absorb_run_image_delivered(st: RunOnceState) -> None:
    """泄漏句柄补发不走 send_message_by_ai，这里并回本轮出图事实。"""
    from gsuid_core.ai_core.outbound import take_run_image_delivered

    if take_run_image_delivered():
        st.image_sent_this_run = True


class _ChatSender(Protocol):
    def __call__(
        self,
        bot: "Bot",
        text: str,
        *,
        ev: Event | None = None,
        extra_metadata: Mapping[str, object] | None = None,
        ooc_check: bool = True,
        at_user_id: str | None = None,
        mention_names: dict[str, str] | None = None,
        preselected_meme: "AiMemeRecord | None" = None,
    ) -> Awaitable[object]: ...


async def deliver_and_record_main_text(
    bot: "Bot",
    text: str,
    *,
    st: RunOnceState,
    sent_texts: set[str],
    sent_order: list[str] | None,
    ev: Event | None = None,
    ooc_check: bool = True,
    at_user_id: str | None = None,
    mention_names: dict[str, str] | None = None,
    preselected_meme: "AiMemeRecord | None" = None,
    count_send: bool = True,
    sender: _ChatSender | None = None,
) -> bool:
    """下发主通道回复，送达后才记入已发集合与计数（返回 False 时跳过）。"""
    from gsuid_core.ai_core.delivery import send_chat_result

    target_ev = ev if ev is not None else st.ev
    send_fn = sender if sender is not None else send_chat_result
    delivered = await send_fn(
        bot,
        text,
        ev=target_ev,
        ooc_check=ooc_check,
        at_user_id=at_user_id,
        mention_names=mention_names,
        extra_metadata=turn_reply_metadata(target_ev),
        preselected_meme=preselected_meme,
    )
    absorb_run_image_delivered(st)
    if delivered is False:
        return False
    sent_texts.add(text)
    if sent_order is not None and text not in sent_order:
        sent_order.append(text)
    if count_send:
        st.main_channel_sends += 1
    return True


def _tool_return_is_effectual_write(name: str, content: str, *, failed: bool) -> bool:
    """日程写入是否真正改了世界。寻址门拒绝文案不算。"""
    return not failed and name in _EFFECTUAL_WRITE_TOOLS and TOOLS_EXECUTION_GATED_DENY not in content


# 须与 capability_agents.runner.CAPABILITY_AGENT_ERROR_PREFIX 同前缀，供看板认失败。
_MAX_ITER_INTERNAL = "⚠️ 能力代理执行失败: 已达最大思考轮数，未能在限定步数内完成本任务。已收集的材料不够收成交付。"
_WALL_CLOCK_INTERNAL = "⚠️ 能力代理执行失败: 已达最大执行时长，未能在限定时间内完成本任务。已收集的材料不够收成交付。"
_TOKEN_BUDGET_INTERNAL = "⚠️ 能力代理执行失败: 已达累计 Token 预算上限，未能完成本任务。已收集的材料不够收成交付。"
_MAX_ITER_VISIBLE = (
    "⚠️ 已达最大思考轮数，未能在限定步数内完成本任务。"
    "中间产物（如已写入的文件 / artifact）已留在工作区，未回传以避免刷屏。"
)


def usage_limit_return_payload(
    *,
    create_by: str,
    is_subagent: bool,
    delegated_render: bool,
    image_sent: bool,
    wall_timed_out: bool = False,
    token_budget_exceeded: bool = False,
) -> str:
    """return 模式超轮数回给调用方。评测静音；能力代理必须是可识别失败。"""
    if delegated_render and not image_sent:
        return "<SILENCE>"
    if create_by in ("TEST", "EvalJudge"):
        return "<SILENCE>"
    if is_subagent or create_by in ("CapabilityAgent", "AutoPlanner"):
        if wall_timed_out:
            return _WALL_CLOCK_INTERNAL
        if token_budget_exceeded:
            return _TOKEN_BUDGET_INTERNAL
        return _MAX_ITER_INTERNAL
    return _MAX_ITER_VISIBLE


# 假完成闸——**结构判据**：受益人施动完成声明，或句首/第一人称完成声明+可工具化对象名词。
_FAKE_DONE_ACK_LEAD = r"(?:(?:好[的啦呀]?|嗯+|行[啦呀]?|ok|OK)[，,、\s]+)?"
_FAKE_DONE_RE = re.compile(
    r"(?:已经?(?:帮你|给你|为您?))[^，。！？,不没难查搜看]{0,6}?(设置|设好|改|修改|取消|删除|删掉|暂停|调整|安排)"
    r"|(帮你|给你|为你)[^，。！？查搜看]{0,6}(设|改|删|取消|暂停|安排|定|订)(?:好了|成|到|为|掉|了)"
    r"|^[^，。！？]{0,4}[，,]?\s*(改成|改到|改为|换成|定在)[^。！？]{0,16}(提醒|叫你|喊你|通知)"
)
# 无受益人锚点（如"已取消"/"我改好了"/"搞定了"）须同句含可工具化对象词，防误杀新闻分句与闲聊。
_FAKE_DONE_TASK_NOUN_RE = re.compile(rf"{SCHED_TASK_NOUN_BASE}|任务|预约|计划|通知")
_FAKE_DONE_SELF_MUTATE_RE = re.compile(
    rf"^{_FAKE_DONE_ACK_LEAD}(?:我\s*)?已经?[^，。！？,不没难查搜看]{{0,6}}?(设置|设好|改|修改|取消|删除|删掉|暂停|调整|安排)"
    r"|我\s*已经?[^，。！？,不没难查搜看]{0,6}?(设置|设好|改|修改|取消|删除|删掉|暂停|调整|安排)"
)
_FAKE_DONE_CASUAL_RE = re.compile(r"(我|已经?|帮你|给你)[^，。！？]{0,4}(搞定|办好|弄好|安排上)[^，。！？]{0,6}了")
# 疑问/揣测句排除：向用户提问（"你安排好了吗"）或不确定表述不是完成声明
_FAKE_DONE_QUESTION_RE = re.compile(
    r"[吗嘛么呢？?]|没有?$|不知道|不清楚|不确定|要不要|帮你查|我?查查|应该|大概|可能|好像"
)
# 第三人称/转述排除：闭类代词、既有角色词或引述动词（不含垂直行业名词）。
_FAKE_DONE_THIRD_SUBJ_RE = re.compile(
    r"(?:(?:他们|她们|他|她|它|人家|对方|你|大家|群主|管理员|老板|客服|官方|系统)"
    r"(?:\s*(?:刚才|刚刚|之前|早就|昨天|说|讲|表示|好像|应该)){0,2}|(?:说|讲|表示|称|回应|回复|通知))\s*$"
)


def _sent_claims_fake_done(sent: str) -> bool:
    if not sent or _FAKE_DONE_QUESTION_RE.search(sent):
        return False
    m = _FAKE_DONE_RE.search(sent)
    if m is None and _FAKE_DONE_TASK_NOUN_RE.search(sent):
        m = _FAKE_DONE_SELF_MUTATE_RE.search(sent) or _FAKE_DONE_CASUAL_RE.search(sent)
    if m is None or _FAKE_DONE_THIRD_SUBJ_RE.search(sent[: m.start()]):
        return False
    return True


def _claims_fake_done(text: str) -> bool:
    """按句判定"动作完成声明"：命中声明、且该句无疑问/揣测语气、且非第三人称转述才算。"""
    return any(_sent_claims_fake_done(sent) for sent in re.split(r"[。！!\n；;]", text))


def is_unbacked_fake_done(st: RunOnceState, text: str) -> bool:
    """有可用工具、本轮无实际写入或异步委派支撑时，判定是否存在假完成声明。"""
    if not st.tool_names or st.effectual_mutate or st.pending_async_delivery:
        return False
    return _claims_fake_done(text)


def _append_user_text(message: Union[str, List["UserContent"]], text: str) -> Union[str, List["UserContent"]]:
    """向 user message（str 或 content 列表）尾部追加一段文本（拷贝后追加，不改原对象）。"""
    if isinstance(message, str):
        return message + text
    out = list(message)
    out.append(text)
    return out


InnerOsInjectWhere = Literal["history", "current", "already", "skipped"]
_INNER_OS_NEEDLE = "【角色沉浸要求】"
UserPromptContent = Union[str, Sequence[UserContent]]
UserTurnText = Union[str, List[UserContent]]


def _user_content_contains(content: UserPromptContent, needle: str) -> bool:
    if isinstance(content, str):
        return needle in content
    return any(isinstance(item, str) and needle in item for item in content)


def _user_prompt_is_framework(content: UserPromptContent) -> bool:
    if isinstance(content, str):
        return _is_framework_prompt_content(content)
    texts = [item for item in content if isinstance(item, str)]
    return bool(texts) and all(_is_framework_prompt_content(item) for item in texts)


def _first_real_user_prompt_part(history: Sequence[ModelMessage]) -> Optional[UserPromptPart]:
    for msg in history:
        if not isinstance(msg, ModelRequest):
            continue
        for part in msg.parts:
            if not isinstance(part, UserPromptPart):
                continue
            if _user_prompt_is_framework(part.content):
                continue
            return part
    return None


def _ensure_session_anchor_on_first_user(
    history: Sequence[ModelMessage],
    current: UserTurnText,
    lean: UserTurnText,
    *,
    persona_name: str = "",
    group_id: Optional[str] = None,
    user_id: Optional[str] = None,
    marker: str = "",
    is_framework: bool = False,
    force_reanchor: bool = False,
) -> Tuple[UserTurnText, UserTurnText, InnerOsInjectWhere, float]:
    """会话首轮角色沉浸锚点（仅在 enable_deepseek_rp 时挂 INNER_OS_MARKER）；生活手账已迁入 system_prompt。"""
    del persona_name, group_id, user_id
    if is_framework or not marker:
        return current, lean, "skipped", 0.0

    first = _first_real_user_prompt_part(history)
    if first is not None and not force_reanchor:
        return current, lean, "already", 0.0

    if _user_content_contains(current, _INNER_OS_NEEDLE):
        return current, lean, "already", 0.0

    new_current = _append_user_text(current, marker)
    new_lean = _append_user_text(lean, marker) if lean else lean
    return new_current, new_lean, "current", 0.0


# 交互式主 Agent 的 create_by 集合（交互脚手架/墙钟软预算适用范围；TEST=本地评测端点）
_INTERACTIVE_CREATE_BY = ("Chat", "Agent", "TEST", "CapabilityAgent")
# 工具空转/连败熔断适用范围：覆盖交互主会话与后台长任务执行体，防止死链/坏工具无限重试。
_CIRCUIT_BREAKER_CREATE_BY = frozenset({*_INTERACTIVE_CREATE_BY, "Autonomy", "ScheduledTask_Exec", "AutoPlanner"})
# 后台/任务执行体连败熔断时允许按工具名硬拦截（保留落盘与状态工具）。
_HARD_BLOCK_FAIL_CREATE_BY = frozenset({"CapabilityAgent", "Autonomy", "ScheduledTask_Exec", "AutoPlanner"})
# 思考轮数收口只给要交交付物的代理。主人格走强制总结，不插这句。
_ITER_WRAP_CREATE_BY = frozenset({"CapabilityAgent", "AutoPlanner"})
# 主会话才折叠 JSON；CapabilityAgent 必须看完整工具返回
_MAIN_PERSONA_CREATE_BY = frozenset({"Chat", "Agent", "Plan"})

# on_trace 轨迹事件类型：模型推理段 / 工具调用（见 GsCoreAIAgent._emit_trace）
TraceKind = Literal["thinking", "thinking_delta", "tool", "tool_result"]

_INFLIGHT_PROMISE_RE = re.compile(
    r"(?:落好|搭好|挂好|建好|弄好|办好|做好|查好|画好|渲好|跑完|算完|写完)之后.{0,10}(?:跟你说|叫你|喊你|唤你|告诉你|发你|给你)"
    r"|我还在(?:跑|查|搭|挂|算|画|弄|改).{0,12}(?:弄好|跑完|算完|画完|查完|好了|完了|完成)再(?:跟你说|告诉你|发你|给你)"
    r"|(?:一会儿|回头|稍后|等下).{0,10}(?:弄好|跑完|做好|查完).{0,6}再?(?:发你|给你|告诉你|跟你说)"
)


def _claims_inflight_without_backend(text: str) -> bool:
    """对用户许下后台在途/完成后通知的承诺（无后台任务支撑时拦截）。"""
    body = (text or "").strip()
    if not body or _FAKE_DONE_QUESTION_RE.search(body):
        return False
    return bool(_INFLIGHT_PROMISE_RE.search(body))


def _correction_nudge_markers() -> tuple[str, ...]:
    """纠正指令在 history 里的识别锚点，持久落盘前剥除（防污染前缀缓存）。"""
    return (f"<{CONTROL_ENVELOPE_TAG}",)


_RENDER_TOOL_NAMES = frozenset({"render_html_to_image", "render_card", "render_markdown_to_image"})
# 搜索/拉取类返回「够长+多行」即视为可出图材料（不靠业务词）
_SEARCHISH_TOOL_HINTS = ("search", "web_", "fetch", "knowledge")
# 工具名和参数都相同，连续超过此次数才算空转。换参数（如逐题点击）不累计。
_THRASH_SAME_TOOL_LIMIT = 10


def thrash_limit_for(tool_name: str) -> int:
    """同一调用连续超过这个次数才熔断。不看工具名本身。"""
    _ = tool_name
    return _THRASH_SAME_TOOL_LIMIT


def canonical_tool_call(tool_name: str, args: object) -> str:
    """工具名加规范化参数。键顺序和空白不同仍算同一次调用。"""
    name = (tool_name or "").strip()
    return f"{name}\n{_canonical_tool_args(args)}"


def _canonical_tool_args(args: object) -> str:
    if isinstance(args, str):
        text = args.strip()
        if text[:1] in "{[":
            try:
                parsed: object = json.loads(text)
            except json.JSONDecodeError:
                return text
            if isinstance(parsed, (dict, list, str, int, float, bool)) or parsed is None:
                return _canonical_tool_args(parsed)
            return text
        return text
    if isinstance(args, dict):
        parts: list[str] = []
        for key in sorted(k for k in args if isinstance(k, str)):
            parts.append(json.dumps(key, ensure_ascii=False) + ":" + _canonical_tool_args(args[key]))
        return "{" + ",".join(parts) + "}"
    if isinstance(args, list):
        return "[" + ",".join(_canonical_tool_args(item) for item in args) + "]"
    if args is None or isinstance(args, (str, int, float, bool)):
        return json.dumps(args, ensure_ascii=False)
    return json.dumps(str(args), ensure_ascii=False)


_UNFINISHED_CAPABILITY_BANNER = "【未写成结论】执行体停在中途。下面是最后一次工具返回，不是最终结果。"


def result_silence_reason(text: str, *, existing: str, blocked: str) -> str | None:
    """空正文和沉默标签分开记。模型没打沉默标签时，不写成自己选择沉默。"""
    from gsuid_core.ai_core.protocol_text import is_silence_marker

    body = text.strip()
    if is_silence_marker(body):
        return existing or "model_voluntary"
    if not body:
        return existing or blocked or "empty_output"
    return None


def _update_thrash_streak_for_response(
    calls: Sequence[str],
    *,
    prev_signature: str,
    prev_streak: int,
) -> tuple[str, int]:
    """按「工具名 + 参数」更新空转计数。纯文本轮不重置。

    本响应只有一种调用（含并行多次相同参数）才 +1。参数不同或混用多种工具则重置。
    """
    if not calls:
        return prev_signature, prev_streak
    unique = {call for call in calls if call}
    if len(unique) != 1:
        return "", 0
    signature = next(iter(unique))
    if signature == prev_signature:
        return signature, prev_streak + 1
    return signature, 1


def _matched_delegation_only_profile(query: str) -> str:
    """用户意图是否命中某个"工具对主人格隐藏、只能委派"的能力代理画像。

    返回命中的 ``profile_id``；无命中返回 ``""``。判定：画像的 ``match_keywords`` /
    ``profile_id`` 命中 ``query``，且该画像 ``tool_names`` 引用了
    ``NON_SEARCHABLE_TOOL_CATEGORIES`` 分类里的工具——这些工具既不在保底池
    (self/buildin)、也永不被向量检索召回（见 ``rag.tools``），即主人格自己根本
    够不到。命中时调用方会给主人格补 ``create_subagent`` 作为委派入口——否则会
    复现实测问题：主人格想干"写插件"这类活，却既没有对应工具、又没有委派入口，
    只能放弃或拿碎片工具硬拼。
    """
    h = (query or "").strip().lower()
    if not h:
        return ""

    from gsuid_core.ai_core.register import get_registered_tools
    from gsuid_core.ai_core.agent_node import list_nodes

    registered = get_registered_tools()
    hidden_names: set[str] = set()
    for cat in NON_SEARCHABLE_TOOL_CATEGORIES:
        if cat in registered:
            hidden_names.update(registered[cat].keys())
    if not hidden_names:
        return ""

    for node in list_nodes():
        matched = node.node_id.lower() in h or any(kw.lower() in h for kw in node.match_keywords)
        if matched and any(tn in hidden_names for tn in node.tool_names):
            return node.node_id
    return ""


def _pool_overlaps_capability_agent(tool_names_in_pool: set[str]) -> str:
    """当前工具池是否包含某个已注册能力代理（非 persona）覆盖的专业域工具。

    返回命中的 ``node_id``；无命中返回 ``""``。

    背景（OOC 分析 RC-0）：插件注册的专业工具若直接在主人格工具池中可调用，但
    TOOL_ORCHESTRATION_CONSTRAINTS §3.1 要求 B 类查询（需要分析/推荐/评估）必须
    委派给 create_subagent(agent_profile=...)。旧逻辑只在
    NON_SEARCHABLE_TOOL_CATEGORIES 命中时注入 create_subagent，导致专业域工具
    在池中但委派入口缺失——模型被迫直调，结构化长数据污染主人格上下文 → OOC。

    本函数扩展委派保障：只要池中有能力代理覆盖的工具，就注入 create_subagent，
    让模型可以按 §3.1 自主决定直接调还是委派。代价仅 +1 个工具 schema。
    """
    if not tool_names_in_pool:
        return ""

    from gsuid_core.ai_core.agent_node import list_nodes, resolve_pack_tool_names

    for node in list_nodes():
        # 跳过 persona 投影和内部评估器——它们不是可委派的能力代理
        if node.source == "persona" or node.node_id == "capability_evaluator":
            continue
        # 该能力代理的工具集（packs 展开 + 显式白名单）
        agent_tool_names = set(resolve_pack_tool_names(node.tool_packs) + node.tool_names)
        if not agent_tool_names:
            continue
        overlap = agent_tool_names & tool_names_in_pool
        if overlap:
            return node.node_id
    return ""


def _capability_exclusive_tool_names() -> set[str]:
    """能力代理**专属**工具名（不含主人格保底/日常基建与显式共享工具）。

    仅剥离节点显式声明的非共享 ``tool_names``，以及 ``tool_packs`` 中整族声明的域工具；
    不再按单工具的 ``capability_domain`` 连坐封杀同域未列出的只读工具。
    """
    from gsuid_core.ai_core.register import (
        get_registered_tools,
        get_tools_by_capability_domain,
    )
    from gsuid_core.ai_core.agent_node import (
        DYNAMIC_PACK,
        TASK_BASICS_PACK,
        INTERNAL_DATA_PACK,
        list_nodes,
        resolve_pack_tool_names,
    )

    shared: set[str] = set(resolve_pack_tool_names([TASK_BASICS_PACK, INTERNAL_DATA_PACK]))
    registered = get_registered_tools()
    # 保底分类永不独占剥离；common 只保留日常基建（有域白名单 / 无域=通用基建）
    for cat in ("self", "buildin", "meta"):
        if cat in registered:
            shared.update(registered[cat].keys())
    _daily_common_domains = frozenset({"定时任务", "审批交互", "表情", "用户档案"})
    if "common" in registered:
        for _name, _tb in registered["common"].items():
            _dom = _tb.capability_domain or ""
            if not _dom or _dom in _daily_common_domains:
                shared.add(_name)

    skip_packs = frozenset({DYNAMIC_PACK, TASK_BASICS_PACK, INTERNAL_DATA_PACK})
    exclusive: set[str] = set()
    for node in list_nodes():
        if node.source in ("persona", "mcp") or node.node_id == "capability_evaluator":
            continue
        node_shared = shared | set(node.shared_tool_names)
        owned = set(resolve_pack_tool_names(node.tool_packs) + list(node.tool_names))
        exclusive |= owned - node_shared
        for pack in node.tool_packs:
            if pack in skip_packs or pack in _daily_common_domains:
                continue
            for tb in get_tools_by_capability_domain(pack):
                if tb.name not in node_shared:
                    exclusive.add(tb.name)
    return exclusive


def _format_capability_roster(persona_name: str | None = None) -> str:
    """兼容旧调用点；实现已迁到 agent_node.registry.format_capability_roster。"""
    from gsuid_core.ai_core.agent_node.registry import format_capability_roster

    return format_capability_roster(persona_name)


# 工具返回后的输出契约：事件驱动（本轮出现过 ToolReturn），不认业务关键词
# 契约常量见 capability_agents.delegation_contracts


def _tool_call_targets_render_agent(part: ToolCallPart) -> bool:
    """create_subagent 的 agent_profile 是否解析到 render_agent。"""
    return _tool_call_targets_render_agent_core(
        tool_name=part.tool_name,
        args=part.args_as_dict(),
        args_json=part.args_as_json_str(),
    )


def tool_output_is_error(content: object) -> bool:
    """结构判据：识别全框架统一的 ❌ / ⚠️ 工具报错回执。不扫业务词。"""
    if not isinstance(content, str):
        return False
    return content.lstrip().startswith(("❌", "⚠️"))


def tool_return_is_hard_error(part: ToolReturnPart) -> bool:
    """工具调用本身报错（非正常空数据集）：用于单轮连错熔断与子代理全败守卫。"""
    return part.outcome != "success" or tool_output_is_error(part.content)


def _tool_return_looks_failed(part: ToolReturnPart) -> bool:
    """结构判据：outcome 非 success、❌/⚠️ 报错前缀、或内容为空/空容器。不扫正文业务词。"""
    if tool_return_is_hard_error(part):
        return True
    content = part.content
    if content is None:
        return True
    if isinstance(content, str):
        s = content.strip()
        if not s or s in ("[]", "{}", "null", "None", "none"):
            return True
    if isinstance(content, (list, tuple, set, dict)) and len(content) == 0:
        return True
    if isinstance(content, bytes) and len(content) == 0:
        return True
    return False


def turn_reply_metadata(ev: Optional[Event]) -> Dict[str, str]:
    """本轮群聊回复的收件人，落进出站历史供群转录渲染成 ``AI→收件人``。

    缺了它，群里读不出"机器人上一条在跟谁说话"，`history_format._make_speaker`
    永远只出 ``AI:``——模型只能靠语义猜线程归属，繁忙群里必然串线。
    私聊不需要（天然 1:1），无 Event 的后台入口也不臆造收件人。
    """
    if ev is None or not ev.group_id or ev.user_id is None:
        return {}
    meta: Dict[str, str] = {
        "reply_to_user_id": str(ev.user_id),
        "speech_channel": "persona",
    }
    if "nickname" in ev.sender:
        nick = ev.sender["nickname"]
        if isinstance(nick, str) and nick.strip():
            meta["reply_to_user_name"] = nick.strip()
    return meta


#: 本轮工具回执正文的取材预算（超轮数兜底总结只拿得到这些 + 既有历史）
RUN_TOOL_OUTPUT_BUDGET = 16_000
_RUN_TOOL_OUTPUT_ITEM_CAP = 2_000
#: 本轮 thinking 的取材预算。走这条路的按定义是最长那批 run（撞的是
#: ``multi_agent_lenth`` 上限），裸拼会与完整 message_history 一起撑爆兜底 prompt。
RUN_THINKING_BUDGET = 2000


def collect_run_thinking(segments: Sequence[str]) -> str:
    """本轮推理线索，超预算取**尾段**（结论在推理末尾，开头是重复的盘算）。"""
    body = "\n".join(s for s in segments if s and s.strip())
    if len(body) <= RUN_THINKING_BUDGET:
        return body
    return "…[前略]" + body[-RUN_THINKING_BUDGET:]


#: 墙钟软预算到期后留给模型收口的宽限上限（秒）与最多额外请求轮数。
WALL_CLOCK_HARD_GRACE_SEC = 180.0
WALL_CLOCK_POST_NUDGE_MAX_REQUESTS = 2
#: 能力代理单次任务累计 Token 硬护栏（防高速推理绕过墙钟持续烧钱）。
CAPABILITY_MAX_INPUT_TOKENS = 4_000_000
CAPABILITY_MAX_OUTPUT_TOKENS = 200_000


def request_limit_for(create_by: str, max_iterations: int | None = None) -> int:
    """思考轮上限按 create_by 分档；传入正整数 max_iterations 时仅收紧上限（不放宽）。"""
    from gsuid_core.ai_core.const import (
        SHORT_RUN_CREATE_BY,
        TASK_TURN_CREATE_BY,
        SHORT_RUN_MAX_ITERATIONS,
    )
    from gsuid_core.ai_core.configs.ai_config import ai_config

    if create_by in TASK_TURN_CREATE_BY:
        base_limit: int = ai_config.get_config("task_max_iterations").data
    elif create_by in SHORT_RUN_CREATE_BY:
        base_limit = SHORT_RUN_MAX_ITERATIONS
    else:
        base_limit = ai_config.get_config("multi_agent_lenth").data
    if max_iterations is not None and max_iterations > 0:
        return min(base_limit, max_iterations)
    return base_limit


def wall_clock_budget_action(
    *,
    wall_clock_budget: float | None,
    elapsed_sec: float,
    requests_started: int,
    nudge_request: int,
    create_by: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
) -> Literal["ok", "nudge", "hard_stop", "token_nudge", "token_hard_stop"]:
    """墙钟 / 能力代理累计 Token 门控：超阈先软收口，宽限用尽硬截断。

    两套预算共用一个 ``nudge_request`` 宽限窗：任一先触发收口提示后不二次催促，
    宽限耗尽时若墙钟已超时则按 ``hard_stop`` 归因。
    """
    wall_over = wall_clock_budget is not None and wall_clock_budget > 0 and elapsed_sec >= wall_clock_budget
    token_over = create_by == "CapabilityAgent" and (
        input_tokens >= CAPABILITY_MAX_INPUT_TOKENS or output_tokens >= CAPABILITY_MAX_OUTPUT_TOKENS
    )
    if not wall_over and not token_over:
        return "ok"
    if nudge_request <= 0:
        return "nudge" if wall_over else "token_nudge"
    if requests_started - nudge_request >= WALL_CLOCK_POST_NUDGE_MAX_REQUESTS or (
        wall_over and wall_clock_budget is not None and elapsed_sec >= wall_clock_budget + WALL_CLOCK_HARD_GRACE_SEC
    ):
        return "hard_stop" if wall_over else "token_hard_stop"
    return "ok"


_STALE_TOOL_FOLD_MARK = "…[前轮长输出已折叠"
_STALE_IMAGE_PRUNE_MARK = "[前轮图片已省略]"
_STALE_CHAT_IMAGE_PRUNE_MARK = "[前轮图片已省略，如需复查请调 read_image]"


def _is_inline_image_item(item: object) -> bool:
    if isinstance(item, ImageUrl):
        return True
    return isinstance(item, BinaryContent) and str(item.media_type or "").startswith("image/")


def _prune_inline_images_in_parts(
    parts: Sequence[UserPromptPart],
    *,
    marker: str,
) -> int:
    pruned = 0
    for part in parts:
        if isinstance(part.content, str):
            continue
        if not any(_is_inline_image_item(item) for item in part.content):
            continue
        new_items: list[UserContent] = []
        marked = False
        for item in part.content:
            if _is_inline_image_item(item):
                if not marked:
                    new_items.append(marker)
                    marked = True
                pruned += 1
            else:
                new_items.append(item)
        part.content = new_items
    return pruned


def _split_history_turns(messages: Sequence[ModelMessage]) -> list[list[ModelMessage]]:
    """按新用户轮次（不含 ToolReturnPart 的 ModelRequest）把历史切分为轮次列表。"""
    turns: list[list[ModelMessage]] = []
    for msg in messages:
        starts_turn = isinstance(msg, ModelRequest) and not any(isinstance(p, ToolReturnPart) for p in msg.parts)
        if starts_turn or not turns:
            turns.append([msg])
        else:
            turns[-1].append(msg)
    return turns


def _is_framework_notice_turn(turn_msgs: Sequence[ModelMessage]) -> bool:
    """后台任务完成等框架注入轮不计入人类追问轮次，避免提前剪掉用户刚发的图。"""
    from gsuid_core.ai_core.control.lines import FRAMEWORK_NOTICE_PREFIX

    if not turn_msgs or not isinstance(turn_msgs[0], ModelRequest):
        return False
    texts = [
        p.content.strip()
        for p in turn_msgs[0].parts
        if isinstance(p, UserPromptPart) and isinstance(p.content, str) and p.content.strip()
    ]
    return bool(texts) and all(t.startswith(FRAMEWORK_NOTICE_PREFIX) for t in texts)


def prune_stale_chat_images(
    messages: Sequence[ModelMessage],
    *,
    keep_recent_turns: int = 1,
    max_inline_images: int = 4,
    immediate_prune_image_threshold: int = 4,
) -> int:
    """Chat 主会话视觉高水位剪枝（§1.7 显式豁免）：内联图超水位才成批剥离。

    历史内联图总数未超 ``max_inline_images`` 时不改写任何历史消息，保全 KV 前缀缓存；
    超水位（多图刷屏/多段动图）或单轮超 ``immediate_prune_image_threshold`` 时成批剥离旧轮。
    """
    turns = _split_history_turns(messages)
    if not turns:
        return 0
    turn_imgs: list[tuple[int, list[UserPromptPart], int]] = []
    total_images = 0
    for idx, turn_msgs in enumerate(turns):
        img_parts: list[UserPromptPart] = []
        img_count = 0
        for msg in turn_msgs:
            if not isinstance(msg, ModelRequest):
                continue
            for part in msg.parts:
                if isinstance(part, UserPromptPart) and not isinstance(part.content, str):
                    cnt = sum(1 for item in part.content if _is_inline_image_item(item))
                    if cnt > 0:
                        img_parts.append(part)
                        img_count += cnt
        if img_parts:
            turn_imgs.append((idx, img_parts, img_count))
            total_images += img_count
    if total_images <= max(0, max_inline_images):
        return 0
    keep_n = max(0, keep_recent_turns)
    human_idxs = [i for i, t in enumerate(turns) if not _is_framework_notice_turn(t)]
    protected = set(human_idxs[-keep_n:]) if keep_n > 0 else set()
    pruned = 0
    for idx, img_parts, img_count in turn_imgs:
        if idx not in protected or img_count > immediate_prune_image_threshold:
            pruned += _prune_inline_images_in_parts(img_parts, marker=_STALE_CHAT_IMAGE_PRUNE_MARK)
    return pruned


def prune_stale_capability_images(
    messages: Sequence[ModelMessage],
    *,
    max_groups: int = 3,
    keep_first: int = 1,
    keep_recent: int = 1,
) -> int:
    """能力代理视觉长跑护栏：历史内联图按注入分组超 ``max_groups`` 组时成批剪枝。"""
    keep_first = max(0, keep_first)
    keep_recent = max(0, keep_recent)
    max_groups = max(keep_first + keep_recent, max_groups)
    image_parts: list[UserPromptPart] = []
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            continue
        for part in msg.parts:
            if isinstance(part, UserPromptPart) and not isinstance(part.content, str):
                if any(_is_inline_image_item(item) for item in part.content):
                    image_parts.append(part)
    if len(image_parts) <= max_groups:
        return 0
    tail_parts = image_parts[-keep_recent:] if keep_recent > 0 else []
    protected_ids = {id(p) for p in image_parts[:keep_first] + tail_parts}
    victims = [p for p in image_parts if id(p) not in protected_ids]
    return _prune_inline_images_in_parts(victims, marker=_STALE_IMAGE_PRUNE_MARK)


def fold_stale_capability_tool_returns(
    messages: Sequence[ModelMessage],
    *,
    keep_tail: int = 6,
    trigger_chars: int = 160_000,
    item_cap: int = 1200,
) -> int:
    """能力代理长跑的 §1.7 显式豁免：仅统计可折叠旧段，达高水位时成批折叠防雪球。

    只计 ``messages[:-keep_tail]`` 中未折叠且超 ``item_cap`` 的 ``ToolReturnPart``；
    ``keep_tail`` 不计入触发水位，折叠后可折叠总量为 0，避免每轮重建缓存。
    """
    if len(messages) <= keep_tail:
        return 0
    head = messages[:-keep_tail]
    foldable_parts: list[ToolReturnPart] = []
    foldable_total = 0
    for msg in head:
        if not isinstance(msg, ModelRequest):
            continue
        for part in msg.parts:
            if type(part) is not ToolReturnPart or not isinstance(part.content, str):
                continue
            raw = part.content
            if len(raw) <= item_cap or _STALE_TOOL_FOLD_MARK in raw:
                continue
            foldable_parts.append(part)
            foldable_total += len(raw)
    if foldable_total <= trigger_chars:
        return 0
    for part in foldable_parts:
        raw = str(part.content)
        part.content = f"{raw[:500]}\n{_STALE_TOOL_FOLD_MARK}，原长 {len(raw)} 字符]…\n{raw[-200:]}"
    return len(foldable_parts)


def iter_wrap_due(
    *,
    requests_started: int,
    request_limit: int | None,
    return_mode: str,
    create_by: str,
    already_nudged: bool,
) -> bool:
    """倒数第二次模型请求才收口：这一轮落盘，下一轮写句柄。"""
    if already_nudged or return_mode != "return":
        return False
    if create_by not in _ITER_WRAP_CREATE_BY:
        return False
    if request_limit is None or request_limit < 4:
        return False
    return requests_started == request_limit - 1


def add_response_usage(
    st: RunOnceState,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    response_model: str | None,
) -> None:
    """按单次模型响应累加。超轮数没有 result.usage，会话日志靠这份合计。"""
    st.usage_requests += 1
    st.usage_input_tokens += input_tokens
    st.usage_output_tokens += output_tokens
    st.usage_cache_read_tokens += cache_read_tokens
    st.usage_cache_write_tokens += cache_write_tokens
    if response_model and st.model_name in ("", "unknown"):
        st.model_name = response_model


def log_output_block_on_session(
    session_id: str,
    reason: str,
    content: str,
    *,
    policy: str = "",
    tool_call_id: str = "",
) -> None:
    """工具路径没有 RunOnceState 时，按 session 记下被吞的台词。"""
    sid = session_id.strip()
    why = reason.strip()
    body = content.strip()
    if not sid or not why or not body:
        return
    from gsuid_core.ai_core.session_registry import get_ai_session_registry

    sess = get_ai_session_registry().get_ai_session(sid)
    if sess is None or sess._session_logger is None:
        return
    sess._session_logger.log_output_block(why, body, policy=policy, tool_call_id=tool_call_id)


def record_output_block(st: RunOnceState, logger: AISessionLogger, reason: str, content: str) -> None:
    """拦截当时把原因码和原文写入会话日志。同一 run 相同原因与原文只记一次。"""
    body = (content or "").strip()
    why = (reason or "").strip()
    if not body or not why:
        return
    key = (why, body)
    if key in st.output_block_seen:
        return
    st.output_block_seen.add(key)
    logger.log_output_block(why, body, policy=st.speech_policy)


def format_salvage_tool_entry(tool_name: str, body: str, *, cap: int = _RUN_TOOL_OUTPUT_ITEM_CAP) -> str:
    """格式化挽救材料单条工具回执；超限时保留头尾（保住首错与末尾退出码/汇总）。"""
    raw = f"[{tool_name}] {body}"
    if len(raw) <= cap:
        return raw
    placeholder_len = len(f"\n…[已省略 {len(raw)} 字符]…\n")
    budget = max(20, cap - placeholder_len)
    head_n = budget // 2
    tail_n = budget - head_n
    omitted = len(raw) - budget
    return f"{raw[:head_n]}\n…[已省略 {omitted} 字符]…\n{raw[-tail_n:]}"


def record_run_tool_output(outputs: List[str], tool_name: str, content: Optional[str]) -> None:
    """按滚动尾窗累计本轮工具回执，供超轮数兜底总结保住最新写/改/校验事实。

    折叠会改写 ``part.content``，所以必须传折叠前那份；超预算时淘汰最早条目。
    """
    if not content:
        return
    body = content.strip()
    if not body:
        return
    outputs.append(format_salvage_tool_entry(tool_name, body, cap=_RUN_TOOL_OUTPUT_ITEM_CAP))
    total = sum(len(x) for x in outputs)
    while len(outputs) > 1 and total > RUN_TOOL_OUTPUT_BUDGET:
        total -= len(outputs.pop(0))


def _tool_return_is_async_pending(part: ToolReturnPart) -> bool:
    """异步子任务 ack：非终态，不得触发出图/事实包契约。"""
    content = part.content
    if not isinstance(content, str):
        return False
    body = content
    return "后台执行" in body or "自动回灌" in body or "仍在执行" in body
