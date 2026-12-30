"""统一审批中心（ApprovalCenter）。

全框架只有两个审批动词：``submit``（提交请求）与 ``resolve``（裁决）。裁决入口
是私聊确认码和 webconsole（含 Kanban 看板兼容端点）。批准之后干什么由 category
的 ``on_resolve`` 承担。带确认码的新票批准后回灌调用会话；没有哈希的旧票仍走
原来的回调（含 kick_root），不回灌。

三种审批 =（interaction × audience）三个合法组合：
- ``question × user``   ：ask_user 澄清（超时走默认，无权限语义）；
- ``approval × user``   ：花用户自己的资源（可被「完全访问」豁免，仍留 auto 记录）；
- ``approval × master`` ：敏感权限（装插件 / 执行命令 / 花主人的钱），**永不可豁免**。
"""

import hmac
import json
import time
import uuid as _uuid
import asyncio
import hashlib
import secrets
from typing import Dict, List, Tuple, Callable, Optional, Awaitable, TypedDict
from dataclasses import dataclass

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.runtime_bridge.caller_resolve import (
    PluginOwner,
    capture_plugin_owner,
    resolve_callable_module,
)

from .models import (
    APPROVAL_HOLD_MARK,
    DEFAULT_APPROVAL_TTL,
    AIApprovalRequest,
    halt_line,
    action_failed,
    session_has_pending,
    note_pending_session,
    clear_pending_session,
    current_caller_session_id,
)

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_LEN = 6


def looks_like_confirm_code(text: str) -> bool:
    """整句去掉空白后是否像一枚确认码。多一个字、包在句子里，都不算。"""
    body = text.strip()
    if len(body) != _CODE_LEN:
        return False
    upper = body.upper()
    if any(ch not in _ALPHABET for ch in upper):
        return False
    return any(ch.isalpha() for ch in upper) and any(ch.isdigit() for ch in upper)


def draw_confirm_code() -> str:
    """抽一枚至少含 1 个字母和 1 个数字的确认码。"""
    while True:
        code = "".join(secrets.choice(_ALPHABET) for _ in range(_CODE_LEN))
        if any(ch.isalpha() for ch in code) and any(ch.isdigit() for ch in code):
            return code


def hash_confirm_code(code: str) -> str:
    """先转大写再 SHA-256。比对只拿这个十六进制串。"""
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


def hashes_equal(left: str, right: str) -> bool:
    if len(left) != len(right) or not left:
        return False
    return hmac.compare_digest(left, right)


# 裁决后领域动作回调：(row, approved, note) -> 面向调用方的结果文本
ResolveHandler = Callable[[AIApprovalRequest, bool, str], Awaitable[str]]


@dataclass
class ApprovalCategory:
    """一个审批领域：名字 + 裁决回调 + TTL。"""

    name: str
    on_resolve: ResolveHandler
    ttl_seconds: int = 1800


_BUILTIN_CATEGORIES: frozenset[str] = frozenset({"tool_call", "agent_request", "command_exec", "kanban_subtask"})
_CATEGORIES: Dict[str, ApprovalCategory] = {}
_CATEGORY_OWNERS: Dict[str, PluginOwner] = {}

# 内存待审批标记（visible_when 谓词的廉价内存判定；允许略微过可见）
_PENDING_OPERATORS: set[str] = set()

# 「完全访问」豁免名单：user 级 approval 直接放行（master 级永不豁免）。
# 运行时状态，由前端 / 插件经 set_full_access 维护。
_FULL_ACCESS_USERS: set[str] = set()

# 「完全访问」可插拔解析器：插件可按会话上下文提供更细粒度的判定
# （如按 user × 会话键存储授权模式）。返回 None = 不表态，回落默认名单。
_FULL_ACCESS_RESOLVER: Optional[Callable[[str, Optional[Event]], Optional[bool]]] = None
_FULL_ACCESS_RESOLVER_OWNER: Optional[PluginOwner] = None


class ApprovalPayload(TypedDict, total=False):
    """提交时冻结的快照。只收审批链路会读的键。"""

    parent_session_id: str
    ws_bot_id: str
    args: str
    raw: str
    argv: list[str]
    risk: str
    reason: str
    task_id: str
    root_task_id: str
    adhoc_task_id: str
    adhoc_root_task_id: str
    agent_profile: str
    # 领域扩展字段（如画布业务审批）
    canvas_id: str
    node_ids: list[str]
    account_id: int
    chat_session: str
    point_cost: int


# tool_call 策略门的一次性放行：(user_id, tool_name, args_repr) -> expires_at，隔离并发任务。
_TOOL_GRANTS: Dict[Tuple[str, str, str], float] = {}
_TOOL_GRANT_TTL = 600.0


def register_approval_category(
    name: str,
    on_resolve: ResolveHandler,
    ttl_seconds: int = 1800,
    *,
    plugin_name: Optional[str] = None,
) -> None:
    """注册一个审批领域（同名后写覆盖）。"""
    _CATEGORIES[name] = ApprovalCategory(name=name, on_resolve=on_resolve, ttl_seconds=ttl_seconds)
    _CATEGORY_OWNERS[name] = capture_plugin_owner(
        plugin_name,
        fallback_callable=on_resolve,
        is_core=(name in _BUILTIN_CATEGORIES),
    )
    logger.debug(t("log.ai.approval_registered_domain_name", name=name, ttl_seconds=ttl_seconds))


def is_master(user_id: str) -> bool:
    """是否为机器人主人（委托全框架唯一实现 ``ai_core.utils._is_master_user``）。"""
    from gsuid_core.ai_core.utils import _is_master_user

    return _is_master_user(user_id)


def set_full_access(user_id: str, enabled: bool) -> None:
    """设置某用户的「完全访问」豁免（仅作用于 user 级 approval）。"""
    if enabled:
        _FULL_ACCESS_USERS.add(str(user_id))
    else:
        _FULL_ACCESS_USERS.discard(str(user_id))


def set_full_access_resolver(
    fn: Optional[Callable[[str, Optional[Event]], Optional[bool]]],
    *,
    plugin_name: Optional[str] = None,
) -> None:
    """注册「完全访问」解析器（同步、廉价内存判定；返回 None 回落默认名单）。

    供需要比"全局按用户"更细粒度的调用方使用——例如插件按
    user × 会话键（ev.group_id）存储授权模式。传 None 可注销。
    """
    global _FULL_ACCESS_RESOLVER, _FULL_ACCESS_RESOLVER_OWNER
    _FULL_ACCESS_RESOLVER = fn
    _FULL_ACCESS_RESOLVER_OWNER = None if fn is None else capture_plugin_owner(plugin_name, fallback_callable=fn)


def unregister_approval_of_plugin(plugin_name: str) -> int:
    """注销插件注册的审批领域与完全访问解析器（不移除框架内置领域，热重载用）。"""
    global _FULL_ACCESS_RESOLVER, _FULL_ACCESS_RESOLVER_OWNER
    removed = 0
    for cat_name, cat in list(_CATEGORIES.items()):
        if cat_name in _BUILTIN_CATEGORIES:
            continue
        owner = (
            _CATEGORY_OWNERS[cat_name]
            if cat_name in _CATEGORY_OWNERS
            else PluginOwner(fallback_module=resolve_callable_module(cat.on_resolve))
        )
        if owner.matches(plugin_name):
            _CATEGORIES.pop(cat_name, None)
            _CATEGORY_OWNERS.pop(cat_name, None)
            removed += 1
    if _FULL_ACCESS_RESOLVER is not None:
        r_owner = (
            _FULL_ACCESS_RESOLVER_OWNER
            if _FULL_ACCESS_RESOLVER_OWNER is not None
            else PluginOwner(fallback_module=resolve_callable_module(_FULL_ACCESS_RESOLVER))
        )
        if r_owner.matches(plugin_name):
            _FULL_ACCESS_RESOLVER = None
            _FULL_ACCESS_RESOLVER_OWNER = None
            removed += 1
    return removed


def is_full_access(user_id: str, ev: Optional[Event] = None) -> bool:
    if _FULL_ACCESS_RESOLVER is not None:
        try:
            verdict = _FULL_ACCESS_RESOLVER(str(user_id), ev)
        except Exception as e:  # noqa: BLE001
            logger.debug(t("log.ai.approval_full_access_resolver_fail", e=e))
            verdict = None
        if verdict is not None:
            return verdict
    return str(user_id) in _FULL_ACCESS_USERS


def has_pending(user_id: str) -> bool:
    """该用户名下（或其可裁决范围内）是否可能有待审批项——内存快判，宽松无害。"""
    return str(user_id) in _PENDING_OPERATORS or (bool(_PENDING_OPERATORS) and is_master(user_id))


@dataclass
class _SubmitMeta:
    delivered: bool
    reused: bool


_SUBMIT_META: Dict[str, _SubmitMeta] = {}
_TOOL_BODIES: Dict[str, Callable[[], Awaitable[object]]] = {}
_BG_RESOLVE_TASKS: set[asyncio.Task[None]] = set()


def _on_bg_resolve_done(task: asyncio.Task[None]) -> None:
    _BG_RESOLVE_TASKS.discard(task)
    if not task.cancelled():
        err = task.exception()
        if err is not None:
            logger.error(t("log.ai.approval_resume_fail", p0="bg", e=err))


async def shutdown_approval_tasks() -> None:
    """框架关闭时取消并回收在途的审批后续任务。"""
    pending = [task for task in _BG_RESOLVE_TASKS if not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def submit_meta(request_id: str) -> Tuple[bool, bool]:
    """(私聊是否发出, 是否复用了已有 pending)。"""
    meta = _SUBMIT_META[request_id] if request_id in _SUBMIT_META else None
    if meta is None:
        return False, False
    return meta.delivered, meta.reused


def note_submit_reused(request_id: str) -> None:
    """调用方自己命中了旧票、没有再走 submit 时，记下「复用」。"""
    if request_id:
        _SUBMIT_META[request_id] = _SubmitMeta(False, True)


def remember_tool_body(request_id: str, body: Callable[[], Awaitable[object]]) -> None:
    _TOOL_BODIES[request_id] = body


async def prime_pending() -> None:
    """重启后回填内存待审批标记，供 check_approval 的可见性使用。"""
    for uid in await AIApprovalRequest.pending_operator_ids():
        _PENDING_OPERATORS.add(str(uid))
    for sid in await AIApprovalRequest.pending_origin_session_ids():
        note_pending_session(sid)


def _merge_payload(
    payload: Optional[ApprovalPayload],
    ev: Optional[Event],
    parent_session_id: str,
) -> ApprovalPayload:
    body: ApprovalPayload = {}
    if payload is not None:
        body.update(payload)
    parent = parent_session_id or (ev.session_id if ev is not None else "")
    if parent and "parent_session_id" not in body:
        body["parent_session_id"] = parent
    ws = ev.WS_BOT_ID if ev is not None and ev.WS_BOT_ID else ""
    if ws and "ws_bot_id" not in body:
        body["ws_bot_id"] = ws
    return body


def _operator_pm(ev: Optional[Event], operator_user_pm: Optional[int]) -> int:
    if operator_user_pm is not None:
        return operator_user_pm
    if ev is not None:
        return ev.user_pm
    return 6


async def _fresh_short_id() -> str:
    """8 位十六进制。撞上已有短号就重抽。"""
    for _ in range(8):
        sid = secrets.token_hex(4)
        if await AIApprovalRequest.get_by_short_id(sid) is None:
            return sid
    return secrets.token_hex(4)


async def _fresh_code_hash() -> Tuple[str, str]:
    code = draw_confirm_code()
    digest = hash_confirm_code(code)
    for _ in range(8):
        taken = await AIApprovalRequest.get_by_code_hash(digest)
        if taken is None:
            return code, digest
        code = draw_confirm_code()
        digest = hash_confirm_code(code)
    return code, digest


async def submit(
    category: str,
    title: str,
    ev: Optional[Event] = None,
    audience: str = "master",
    interaction: str = "approval",
    ref_key: str = "",
    payload: Optional[ApprovalPayload] = None,
    operator_user_id: str = "",
    operator_user_pm: Optional[int] = None,
    origin_session_id: str = "",
    allow_full_access_exempt: bool = False,
    dedupe_key: str = "",
    effect: str = "",
    ttl_seconds: Optional[int] = None,
    parent_session_id: str = "",
    bot_id: str = "",
    bot_self_id: str = "",
    user_type: str = "",
    group_id: Optional[str] = None,
) -> AIApprovalRequest:
    """提交一条审批请求。新票默认 600 秒，并私聊确认码。

    同一 dedupe_key 已有 pending 时返回旧行，不发第二条私聊。
    「完全访问」豁免只对 audience="user" 且调用方显式允许时生效。
    调用会话优先用 origin_session_id，否则用当前 agent 会话，最后才是 Event。
    """
    operator = operator_user_id or (str(ev.user_id) if ev is not None else "")
    caller = origin_session_id or current_caller_session_id()
    if not caller and ev is not None:
        caller = ev.session_id
    status = "pending"
    if allow_full_access_exempt and audience == "user" and interaction == "approval" and is_full_access(operator, ev):
        status = "auto_approved"
    if status == "pending" and dedupe_key:
        existing = await AIApprovalRequest.get_pending_by_dedupe(dedupe_key)
        if existing is not None:
            _SUBMIT_META[existing.request_id] = _SubmitMeta(False, True)
            note_pending_session(existing.origin_session_id)
            return existing
    code = ""
    digest = ""
    expires_at = 0
    if status == "pending" and interaction == "approval":
        code, digest = await _fresh_code_hash()
        ttl = ttl_seconds if ttl_seconds is not None and ttl_seconds > 0 else DEFAULT_APPROVAL_TTL
        expires_at = int(time.time()) + ttl
    body = _merge_payload(payload, ev, parent_session_id)
    row = await AIApprovalRequest.add(
        request_id=_uuid.uuid4().hex,
        short_id=await _fresh_short_id(),
        interaction=interaction,
        audience=audience,
        category=category,
        ref_key=ref_key,
        origin_session_id=caller,
        operator_user_id=operator,
        operator_user_pm=_operator_pm(ev, operator_user_pm),
        bot_id=ev.bot_id if ev is not None else bot_id,
        bot_self_id=ev.bot_self_id if ev is not None else bot_self_id,
        user_type=ev.user_type if ev is not None else (user_type or "direct"),
        group_id=ev.group_id if ev is not None else group_id,
        title=title[:2000],
        payload_json=json.dumps(body, ensure_ascii=False),
        status=status,
        confirm_code_hash=digest,
        dedupe_key=dedupe_key[:512],
        effect=effect[:2000],
        expires_at=expires_at,
    )
    if status == "pending" and operator:
        _PENDING_OPERATORS.add(operator)
    delivered = False
    if status == "pending" and code:
        from .delivery import send_confirm_dm

        delivered = await send_confirm_dm(row, code)
        note_pending_session(caller)
    _SUBMIT_META[row.request_id] = _SubmitMeta(delivered, False)
    logger.info(
        t(
            "log.ai.approval_submitted_request_category",
            p0=row.short_id,
            category=category,
            audience=audience,
            status=status,
        )
    )
    return row


async def log_question(
    ev: Optional[Event],
    question: str,
    answer: str,
    answered: bool,
    category: str = "ask_user",
) -> None:
    """把一次澄清问答落账本（``interaction="question"``，提交即终态，无裁决语义）。

    answered=True 落 ``approved``（resolved_note=用户回答）；超时落 ``expired``
    （resolved_note=默认值或空）。让 ask_user 与审批共用同一条审计链。
    """
    operator = str(ev.user_id) if ev is not None else ""
    await AIApprovalRequest.add(
        request_id=_uuid.uuid4().hex,
        short_id=await _fresh_short_id(),
        interaction="question",
        audience="user",
        category=category,
        origin_session_id=ev.session_id if ev is not None else "",
        operator_user_id=operator,
        bot_id=ev.bot_id if ev is not None else "",
        bot_self_id=ev.bot_self_id if ev is not None else "",
        user_type=ev.user_type if ev is not None else "direct",
        group_id=ev.group_id if ev is not None else None,
        title=question[:2000],
        status="approved" if answered else "expired",
        resolved_by=operator if answered else "",
        resolved_note=answer[:2000],
        resolved_via="chat",
        resolved_at=int(time.time()),
    )


async def _refresh_pending(operator: str) -> None:
    rows = await AIApprovalRequest.list_pending(operator_user_id=operator)
    if rows:
        _PENDING_OPERATORS.add(operator)
    else:
        _PENDING_OPERATORS.discard(operator)


async def _drop_session_if_clear(origin_session_id: str) -> None:
    if not origin_session_id:
        return
    left = await AIApprovalRequest.list_pending_for_origin(origin_session_id)
    if not left:
        clear_pending_session(origin_session_id)


async def _linked_task_is_active(row: AIApprovalRequest) -> bool:
    """检查审批行关联的 Kanban 任务当前是否处于非终态。"""
    from .delivery import _linked_task_id

    linked_id = _linked_task_id(row)
    if not linked_id or linked_id.startswith("adhoc_"):
        return False
    from gsuid_core.ai_core.planning.models import AIAgentTask

    task = await AIAgentTask.get_by_id(linked_id)
    return task is not None and task.status not in ("failed", "completed", "cancelled")


async def _fail_linked_task(
    row: AIApprovalRequest,
    reason: str,
    *,
    rejected: bool = True,
    notify_already_failed: bool = False,
) -> None:
    """把还挂着的 Kanban 任务标失败，收尾能力代理会话，并向父会话回灌失败通知。"""
    from .delivery import _linked_task_id, teardown_suspended_capability, notify_capability_approval_closed

    # 同会话尚有其它 pending 票时延后收尾，避免误杀并发待决审批
    if rejected and session_has_pending(row.origin_session_id):
        return
    linked_id = _linked_task_id(row)
    failed_task = None
    if linked_id and not linked_id.startswith("adhoc_"):
        from gsuid_core.ai_core.planning import kanban
        from gsuid_core.ai_core.planning.models import AIAgentTask

        task = await AIAgentTask.get_by_id(linked_id)
        if task is not None and task.status not in ("failed", "completed", "cancelled"):
            if rejected and task.status == "waiting_approval":
                await kanban.approve_subtask(task, False, reason)
            else:
                await kanban.mark_subtask_failed(task, reason[:1000])
            task.status = "failed"
            task.failure_reason = reason[:1000]
            failed_task = task
        elif notify_already_failed and task is not None and task.status == "failed":
            failed_task = task
    await teardown_suspended_capability(row, reason)
    if failed_task is not None and (row.origin_session_id or "").strip().startswith("capagent_"):
        await notify_capability_approval_closed(row, failed_task, reason)


async def _expire_one(row: AIApprovalRequest) -> bool:
    if row.id is None:
        return False
    claimed = await AIApprovalRequest.claim_status(row.id, "expired", note="超时", via="timer")
    if not claimed:
        return False
    row.status = "expired"
    await _refresh_pending(row.operator_user_id)
    await _drop_session_if_clear(row.origin_session_id)
    _TOOL_BODIES.pop(row.request_id, None)
    if row.confirm_code_hash:
        await _fail_linked_task(row, "超时")
        from .delivery import notify_closed

        await notify_closed(row, expired=True)
    logger.info(t("log.ai.approval_category_expired_entries_cleanup", p0=row.category, n=1))
    return True


def _row_is_due(row: AIApprovalRequest, now: int) -> bool:
    """这一行现在就该过期。新票看 expires_at，旧票看 category TTL。"""
    if row.status != "pending":
        return False
    if row.expires_at > 0:
        return row.expires_at <= now
    return _legacy_is_due(row, now)


def _legacy_is_due(row: AIApprovalRequest, now: int) -> bool:
    """旧票 expires_at 为空，沿用该 category 原来的 TTL。"""
    if row.expires_at > 0 or row.created_at <= 0:
        return False
    cat = _CATEGORIES.get(row.category)
    ttl = cat.ttl_seconds if cat is not None else 0
    if ttl <= 0:
        return False
    return now - row.created_at >= ttl


async def expire_due() -> int:
    """30 秒扫描和 list/resolve 共用这一条过期路径。"""
    now = int(time.time())
    n = 0
    for row in await AIApprovalRequest.list_due_coded(now):
        if await _expire_one(row):
            n += 1
    for row in await AIApprovalRequest.list_legacy_pending():
        if _legacy_is_due(row, now) and await _expire_one(row):
            n += 1
    return n


async def expire_stale() -> None:
    """list / resolve 前调用。新票看 expires_at，旧票看 category TTL。"""
    await expire_due()


# webconsole 裁决身份：已过控制台登录认证，等同主人权限
CONSOLE_RESOLVER = "webconsole"


def _can_resolve(row: AIApprovalRequest, resolver_user_id: str) -> Tuple[bool, str]:
    """裁决权校验：master 级只认主人；user 级认 operator 本人或主人代裁。"""
    if resolver_user_id == CONSOLE_RESOLVER:
        return True, ""
    if row.audience == "master":
        if not is_master(resolver_user_id):
            return False, "⛔ 该请求需要主人（PM=0）裁决。"
        return True, ""
    if resolver_user_id == row.operator_user_id or is_master(resolver_user_id):
        return True, ""
    return False, "⛔ 该请求只能由发起用户本人（或主人）裁决。"


async def list_pending_for_resolver(resolver_user_id: str) -> List[AIApprovalRequest]:
    """列出某裁决者可见的全部 pending：本人 user 级 + （主人时）所有 master/user 级。"""
    await expire_stale()
    if is_master(resolver_user_id):
        return await AIApprovalRequest.list_pending()
    return await AIApprovalRequest.list_pending(operator_user_id=resolver_user_id, audience="user")


async def locate(resolver_user_id: str, request_ref: str) -> Tuple[Optional[AIApprovalRequest], str]:
    """按 ref 定位待裁决请求；ref 空时名下唯一 pending 直接命中，多条要求指名。"""
    ref = request_ref.strip().lstrip("#")
    if ref:
        row = await AIApprovalRequest.get_by_request_id(ref)
        if row is None:
            row = await AIApprovalRequest.get_pending_by_short_id(ref)
        if row is None:
            row = await AIApprovalRequest.get_by_short_id(ref)
        if row is None or row.status != "pending":
            return None, f"ℹ️ 未找到编号 #{ref} 的待审批请求（可能已处理或失效）。"
        return row, ""
    rows = await list_pending_for_resolver(resolver_user_id)
    if not rows:
        return None, "ℹ️ 当前没有等待你裁决的请求。"
    if len(rows) > 1:
        listing = "、".join(f"#{r.short_id} [{r.category}] {r.title[:40]}" for r in rows[:5])
        return None, f"❓ 存在多个待审批请求（{listing}），请指明编号（如 #{rows[0].short_id}）。"
    return rows[0], ""


async def resolve(
    request_ref: str,
    approved: bool,
    resolver_user_id: str,
    note: str = "",
    via: str = "chat",
) -> str:
    """裁决一条请求：定位 → 权限校验 → 落状态 → 触发 category 领域回调。"""
    await expire_stale()
    row, err = await locate(resolver_user_id, request_ref)
    if err:
        return err
    assert row is not None
    return await resolve_row(row, approved, resolver_user_id, note, via)


async def _run_approved_followup(
    row: AIApprovalRequest,
    cat: Optional[ApprovalCategory],
    note: str,
) -> None:
    """后台执行已批准动作与会话续作，避免阻塞入站 30s 预算或控制台请求。"""
    from .delivery import notify_approver, reinject_approved

    if cat is None:
        logger.warning(t("log.ai.approval_request_domain_registered_register", p0=row.short_id, p1=row.category))
        text = f"✅ 已批准 #{row.short_id}（该领域无后续动作）。"
    else:
        try:
            text = await cat.on_resolve(row, True, note)
        except asyncio.CancelledError:
            await _fail_linked_task(row, "审批动作执行被取消", rejected=False)
            raise
        except Exception as e:
            logger.exception(t("log.ai.approval_domain_callback_fail", p0=row.category, e=e))
            await _fail_linked_task(row, f"{type(e).__name__}: {e}", rejected=False)
            await notify_approver(row, f"⚠️ 已批准 #{row.short_id}，但后续动作执行失败：{e}")
            return
    if action_failed(text):
        await _fail_linked_task(row, text, rejected=False)
        await notify_approver(row, text)
        return
    if text.startswith(APPROVAL_HOLD_MARK):
        return
    await reinject_approved(row, text)


def _spawn_approved_followup(
    row: AIApprovalRequest,
    cat: Optional[ApprovalCategory],
    note: str,
) -> None:
    task: asyncio.Task[None] = asyncio.create_task(_run_approved_followup(row, cat, note))
    _BG_RESOLVE_TASKS.add(task)
    task.add_done_callback(_on_bg_resolve_done)


async def resolve_row(
    row: AIApprovalRequest,
    approved: bool,
    resolver_user_id: str,
    note: str = "",
    via: str = "webconsole",
) -> str:
    """对已定位的行执行裁决。带确认码的批准转入后台执行并回灌；拒绝和旧票同步完成。"""
    if row.status != "pending":
        return f"ℹ️ 请求 #{row.short_id} 已是 {row.status}，无需重复裁决。"
    allowed, deny_msg = _can_resolve(row, resolver_user_id)
    if not allowed:
        return deny_msg
    if row.id is None:
        return "⚠️ 请求行缺主键，无法裁决。"
    if _row_is_due(row, int(time.time())):
        await _expire_one(row)
        return f"ℹ️ #{row.short_id} 已超时，未执行。"
    new_status = "approved" if approved else "rejected"
    claimed = await AIApprovalRequest.claim_status(row.id, new_status, resolved_by=resolver_user_id, note=note, via=via)
    if not claimed:
        return f"ℹ️ 请求 #{row.short_id} 已裁决。"
    row.status = new_status
    await _refresh_pending(row.operator_user_id)
    await _drop_session_if_clear(row.origin_session_id)
    cat = _CATEGORIES.get(row.category)
    if approved and row.confirm_code_hash:
        _spawn_approved_followup(row, cat, note)
        return f"已确认 #{row.short_id}，后台继续执行。"
    was_active_task = (not approved) and await _linked_task_is_active(row)
    text = ""
    if cat is None:
        logger.warning(t("log.ai.approval_request_domain_registered_register", p0=row.short_id, p1=row.category))
        text = f"{'✅ 已批准' if approved else '🚫 已拒绝'} #{row.short_id}（该领域无后续动作）。"
    else:
        try:
            text = await cat.on_resolve(row, approved, note)
        except Exception as e:
            logger.exception(t("log.ai.approval_domain_callback_fail", p0=row.category, e=e))
            await _fail_linked_task(
                row, f"{type(e).__name__}: {e}", rejected=False, notify_already_failed=was_active_task
            )
            return f"⚠️ 裁决已记录（#{row.short_id} {'批准' if approved else '拒绝'}），但后续动作执行失败：{e}"
    if not approved:
        await _fail_linked_task(row, note or "拒绝", notify_already_failed=was_active_task)
        if row.confirm_code_hash:
            from .delivery import notify_closed

            await notify_closed(row, expired=False)
    return text


# --- tool_call 策略门（@ai_tools(approval=...) 的运行时拦截） ---


def grant_tool_call(user_id: str, tool_name: str, args_repr: str = "") -> None:
    """发放一次性工具放行。只认批准时冻结的那份参数，按参数隔离防并发覆盖。"""
    now = time.time()
    for stale_key in [k for k, exp in _TOOL_GRANTS.items() if exp <= now]:
        del _TOOL_GRANTS[stale_key]
    _TOOL_GRANTS[(str(user_id), tool_name, args_repr)] = now + _TOOL_GRANT_TTL


def consume_tool_grant(user_id: str, tool_name: str, args_repr: str = "") -> bool:
    key = (str(user_id), tool_name, args_repr)
    if key not in _TOOL_GRANTS:
        return False
    expires_at = _TOOL_GRANTS.pop(key)
    return expires_at > time.time()


# 进程重启后 _TOOL_BODIES 丢失时的固定放行提示（供 delivery._card 识别并切换续作指引）
RESTART_RECALL_HINT = "原来的调用不在这个进程里了。用相同参数再调用一次该工具会放行。"


async def _on_resolve_tool_call(row: AIApprovalRequest, approved: bool, note: str) -> str:
    """tool_call：批准则执行提交时冻住的那一次函数体。"""
    body = _TOOL_BODIES.pop(row.request_id, None)
    if not approved:
        return f"已拒绝 #{row.short_id}（{row.ref_key}）。{note}".strip()
    if body is None:
        from .delivery import _payload_str

        grant_tool_call(row.operator_user_id, row.ref_key, _payload_str(row.payload_json, "args"))
        return f"已批准 #{row.short_id}。{RESTART_RECALL_HINT}"
    result = await body()
    if isinstance(result, str):
        return result
    return f"已执行 {row.ref_key}。"


async def _on_resolve_agent_request(row: AIApprovalRequest, approved: bool, note: str) -> str:
    """agent_request：结论交给回灌，不在这里再跑一轮计划。"""
    verdict = "已批准" if approved else "已拒绝"
    extra = f"。{note}" if note else ""
    return f"{verdict} #{row.short_id}：{row.title[:80]}{extra}"


def _sender_may_confirm(row: AIApprovalRequest, user_id: str) -> bool:
    if row.audience == "master":
        return is_master(user_id)
    return user_id == row.operator_user_id


async def match_confirm_message(ev: Event) -> bool:
    """私聊整句等于某条确认码时裁决并返回 True。群消息和普通句子返回 False。"""
    from gsuid_core.ai_core.configs.ai_config import ai_config

    if not ai_config.get_config("enable").data:
        return False
    if ev.user_type != "direct":
        return False
    body = (ev.raw_text or "").strip()
    if not looks_like_confirm_code(body):
        return False
    digest = hash_confirm_code(body)
    row = await AIApprovalRequest.get_by_code_hash(digest)
    if row is None or not hashes_equal(row.confirm_code_hash, digest):
        return False
    if not _sender_may_confirm(row, str(ev.user_id)):
        return False
    from .delivery import ack_direct

    ws = ev.WS_BOT_ID or ""
    if row.status != "pending":
        await ack_direct(ev.bot_id, ev.bot_self_id or "", str(ev.user_id), ws, f"#{row.short_id} 已是 {row.status}。")
        return True
    msg = await resolve_row(row, True, str(ev.user_id), note="确认码", via="chat")
    ack = msg if msg.startswith(("ℹ️", "⛔", "⚠️", "❌", "🚫", "安装失败")) else f"已确认 #{row.short_id}。"
    await ack_direct(ev.bot_id, ev.bot_self_id or "", str(ev.user_id), ws, ack)
    return True


async def hold_kanban_task_waiting(
    task_id: str,
    root_task_id: Optional[str] = None,
    *,
    pending_note: str = "",
) -> None:
    """将关联的非 adhoc 看板任务置为 waiting_approval 并刷新根状态，不复活已终结任务。"""
    if not task_id or task_id.startswith("adhoc_"):
        return
    from datetime import datetime as _dt

    from gsuid_core.ai_core.planning import kanban
    from gsuid_core.ai_core.planning.models import AIAgentTask, AIAgentTaskLog

    task = await AIAgentTask.get_by_id(task_id)
    if task is None or task.status in ("completed", "failed", "cancelled"):
        return
    was_waiting = task.status == "waiting_approval"
    update_fields = (
        {"status": "waiting_approval", "failure_reason": pending_note[:4000], "updated_at": _dt.now()}
        if pending_note
        else {"status": "waiting_approval", "updated_at": _dt.now()}
    )
    await AIAgentTask.update_data_by_data(select_data={"id": task_id}, update_data=update_fields)
    if pending_note and not was_waiting:
        await AIAgentTaskLog.add_log(task_id, "approval", f"工具审批挂起：{pending_note[:400]}")
    eff_root = root_task_id if root_task_id is not None else task.root_task_id
    if eff_root and not eff_root.startswith("adhoc_"):
        await kanban.refresh_root_status(eff_root)


async def tool_call_gate(
    ev: Optional[Event],
    tool_name: str,
    tier: str,
    args_repr: str,
    run_body: Optional[Callable[[], Awaitable[object]]] = None,
    *,
    title: str = "",
    effect: str = "",
    dedupe_key: str = "",
) -> Optional[str]:
    """工具执行前的审批闸。返回 None=放行；返回字符串=挂起，运行器应结束本轮。"""
    if ev is None:
        if tier == "master":
            return "🚫 缺少会话身份上下文，拒绝执行需主人审批的操作。"
        logger.debug(t("log.ai.approval_name_ev_context_policy", tool_name=tool_name))
        return None
    operator = str(ev.user_id)
    args_key = args_repr[:2000]
    if tier == "user" and is_full_access(operator, ev):
        await submit(
            category="tool_call",
            title=f"完全访问自动放行: {tool_name}",
            ev=ev,
            audience="user",
            ref_key=tool_name,
            payload={"args": args_key},
            allow_full_access_exempt=True,
        )
        return None
    if consume_tool_grant(operator, tool_name, args_key):
        return None

    from gsuid_core.ai_core.planning.runtime import get_plan_context

    plan_ctx = get_plan_context()
    raw_tid = plan_ctx.task_id if plan_ctx is not None and plan_ctx.task_id else ""
    # adhoc_* 仅提供临时工作区目录，无 AIAgentTask 库表行，不写任务表状态
    linked_task_id = raw_tid if not raw_tid.startswith("adhoc_") else ""
    root_tid = (plan_ctx.root_task_id or "") if plan_ctx is not None and linked_task_id else ""

    if dedupe_key:
        # 按 raw_tid（含 Kanban task_id 与 adhoc_*）隔离去重键，避免并发会话挂靠他人票据卡死或泄漏
        dedupe = f"{dedupe_key}:{raw_tid}" if (raw_tid and raw_tid not in dedupe_key) else dedupe_key
    else:
        dedupe = f"tool:{tool_name}:{operator}:{raw_tid}" if raw_tid else f"tool:{tool_name}:{operator}"
    existing = await AIApprovalRequest.get_pending_by_dedupe(dedupe)
    if existing is not None and _row_is_due(existing, int(time.time())):
        await _expire_one(existing)
        existing = None
    if existing is not None:
        caller = current_caller_session_id()
        if caller:
            note_pending_session(caller)
        if linked_task_id:
            await hold_kanban_task_waiting(linked_task_id, root_tid, pending_note=existing.title)
        return halt_line(existing.short_id, delivered=False, reused=True)

    payload: ApprovalPayload = {"args": args_key}
    parent_sid = ""
    if plan_ctx is not None and plan_ctx.agent_profile:
        payload["agent_profile"] = plan_ctx.agent_profile
    if plan_ctx is not None and raw_tid.startswith("adhoc_"):
        payload["adhoc_task_id"] = raw_tid
        if plan_ctx.root_task_id:
            payload["adhoc_root_task_id"] = plan_ctx.root_task_id
    if plan_ctx is not None and linked_task_id:
        payload["task_id"] = linked_task_id
        payload["root_task_id"] = root_tid
        from gsuid_core.ai_core.planning.models import AIAgentTask

        linked_task = await AIAgentTask.get_by_id(linked_task_id)
        if linked_task is not None:
            parent_sid = linked_task.session_id or ""

    eff_title = title or f"工具调用请求: {tool_name}（{args_repr[:120]}）"
    eff_effect = effect or f"调用工具 {tool_name}"
    row = await submit(
        category="tool_call",
        title=eff_title,
        ev=ev,
        audience="master" if tier == "master" else "user",
        ref_key=tool_name,
        payload=payload,
        dedupe_key=dedupe,
        effect=eff_effect,
        parent_session_id=parent_sid,
    )
    if row.status != "pending":
        return None
    if linked_task_id:
        await hold_kanban_task_waiting(linked_task_id, root_tid, pending_note=eff_title)
    if run_body is not None:
        remember_tool_body(row.request_id, run_body)
    delivered, reused = submit_meta(row.request_id)
    return halt_line(row.short_id, delivered=delivered, reused=reused)


def register_builtin_categories() -> None:
    """注册框架内置的通用审批领域（tool_call / agent_request）。"""
    register_approval_category("tool_call", _on_resolve_tool_call, ttl_seconds=1800)
    register_approval_category("agent_request", _on_resolve_agent_request, ttl_seconds=3600)
