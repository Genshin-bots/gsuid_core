import time
import asyncio
from copy import deepcopy
from uuid import uuid4
from typing import Dict, List, Tuple, Optional

from msgspec import DecodeError, ValidationError, json as msgjson

from gsuid_core.sv import SL, SV
from gsuid_core.bot import Bot, _Bot
from gsuid_core.i18n import t
from gsuid_core.config import core_config
from gsuid_core.logger import logger
from gsuid_core.models import (
    NODE_MARK,
    Event,
    Message,
    TaskContext,
    TraceContext,
    MessageReceive,
    format_node_preview,
    normalize_node_items,
)
from gsuid_core.server import on_core_shutdown
from gsuid_core.trigger import Trigger, dispatch_sort_key
from gsuid_core.global_val import get_platform_val, mark_command_dirty
from gsuid_core.trigger_index import get_trigger_index
from gsuid_core.utils.cooldown import cooldown_tracker
from gsuid_core.message_history import (
    MessageRecord,
    segments_preview,
    meta_event_segment,
    get_history_manager,
    register_node_media,
    segments_from_event,
    node_items_to_history,
)
from gsuid_core.utils.database.models import CoreUser, CoreGroup, Subscribe
from gsuid_core.utils.resource_manager import RM
from gsuid_core.ai_core.followup_window import in_followup_window
from gsuid_core.utils.image.image_tools import normalize_image_for_history
from gsuid_core.ai_core.configs.ai_config import ai_config
from gsuid_core.utils.plugins_config.gs_config import (
    sp_config,
    log_config,
)
from gsuid_core.utils.database.global_val_models import DataType

# hooks / persona.config / approval / handle_ai / startup 都在 enable_ai 分支内导入。
# 提到模块顶层会让 import handler 在关 AI 时仍拉起工具注册与审批栈。

# 读循环不 await 这条。预算要长于写闸门排队，好让超时先变成失败而不是取消到一半。
_INBOUND_BUDGET_S = 30.0
_INBOUND_SLOT_WAIT_S = 1.0
_INBOUND_SLOTS = 32


def decode_inbound_frame(data: bytes, bot_id: str) -> MessageReceive | None:
    # 适配器帧不可信。解码失败只跳过这一帧，避免整条连接被 ASGI 堆栈拆掉。
    try:
        return msgjson.decode(data, type=MessageReceive)
    except (DecodeError, ValidationError) as exc:
        logger.warning(
            t(
                "log.core.ws_inbound_frame_skipped",
                bot_id=bot_id,
                reason=str(exc),
                size=len(data),
            )
        )
        return None


def _consume_inbound(task: asyncio.Task[object]) -> None:
    if task.cancelled():
        return
    task.exception()


def _slot_taken(task: asyncio.Task[bool]) -> bool:
    return task.done() and not task.cancelled() and task.exception() is None


async def _release_if_taken(slots: asyncio.Semaphore, task: asyncio.Task[bool]) -> None:
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    if _slot_taken(task):
        slots.release()


async def run_inbound_event(ws: _Bot, msg: MessageReceive, slots: asyncio.Semaphore) -> None:
    """在读循环之外处理一条入站消息。槽满或超时只丢掉这一条，不堵住后续读取。"""
    acquire_task: asyncio.Task[bool] = asyncio.create_task(slots.acquire())
    try:
        acquired, _pending = await asyncio.wait({acquire_task}, timeout=_INBOUND_SLOT_WAIT_S)
    except asyncio.CancelledError:
        await _release_if_taken(slots, acquire_task)
        raise
    if acquire_task not in acquired:
        await _release_if_taken(slots, acquire_task)
        logger.error(t("log.handler.inbound_busy"))
        return
    if not _slot_taken(acquire_task):
        return
    try:
        event_task: asyncio.Task[object] = asyncio.create_task(handle_event(ws, msg))
        try:
            finished, _pending = await asyncio.wait({event_task}, timeout=_INBOUND_BUDGET_S)
        except asyncio.CancelledError:
            if not event_task.done():
                event_task.cancel()
            await asyncio.gather(event_task, return_exceptions=True)
            raise
        if event_task not in finished:
            event_task.cancel()
            event_task.add_done_callback(_consume_inbound)
            logger.error(t("log.handler.inbound_timeout"))
        elif not event_task.cancelled():
            err = event_task.exception()
            if err is not None:
                logger.error(t("log.handler.inbound_fail", e=err))
    finally:
        slots.release()


command_start = core_config.get_config("command_start")
enable_empty = core_config.get_config("enable_empty_start")

_SEEN_WS_BRIDGES: Dict[Tuple[str, str], set[str]] = {}
_WARNED_WS_BRIDGES: set[Tuple[str, str]] = set()


def _warn_duplicate_ws_bridge(event: Event) -> None:
    """同一 bot_self_id + 群出现 ≥2 个 WS_BOT_ID 时告警（双适配器会拆 session）。"""
    if not event.group_id or not event.bot_self_id or not event.WS_BOT_ID:
        return
    key = (str(event.bot_self_id), str(event.group_id))
    seen = _SEEN_WS_BRIDGES.setdefault(key, set())
    seen.add(str(event.WS_BOT_ID))
    if len(seen) < 2 or key in _WARNED_WS_BRIDGES:
        return
    _WARNED_WS_BRIDGES.add(key)
    logger.warning(
        t(
            "log.handler.duplicate_ws_bridge",
            bot_self_id=event.bot_self_id,
            group_id=event.group_id,
            ws_ids=",".join(sorted(seen)),
        )
    )


_command_start: List[str]
if command_start and enable_empty:
    _command_start = [*command_start] + [""]
else:
    _command_start = command_start

IS_HANDDLE: bool = True


def set_handle(is_handle: bool):
    global IS_HANDDLE
    IS_HANDDLE = is_handle


# 入站只记一笔，真正写库在后台 60s 批量刷。写闸门被占死时不能挡住命令匹配和收发。
_USER_FLUSH_INTERVAL: float = 60.0

_user_buffer: Dict[Tuple[str, str], Tuple[Optional[str], Optional[str], Optional[str]]] = {}
_group_buffer: set[Tuple[str, str]] = set()
_user_flush_shutdown_event: asyncio.Event = asyncio.Event()
_user_flush_task: Optional[asyncio.Task[None]] = None
_bookkeeping_tasks: set[asyncio.Task[None]] = set()


async def _flush_user_group_buffer():
    """把缓冲区中的 CoreUser/CoreGroup 写入批量刷到数据库."""
    if not _user_buffer and not _group_buffer:
        return
    u_pending = dict(_user_buffer)
    _user_buffer.clear()
    g_pending = set(_group_buffer)
    _group_buffer.clear()

    for (rbi, uid), (gid, nick, avatar) in u_pending.items():
        try:
            await CoreUser.insert_user(rbi, uid, gid, nick, avatar)
        except Exception as e:
            logger.warning(t("log.handler.buffer_coreuser_fail", error=e))
    for rbi, gid in g_pending:
        try:
            await CoreGroup.insert_group(rbi, gid)
        except Exception as e:
            logger.warning(t("log.handler.buffer_coregroup_fail", error=e))


async def _user_flush_loop():
    """后台循环 60s 一次刷写, shutdown event 触发立即退出."""
    while not _user_flush_shutdown_event.is_set():
        try:
            await asyncio.wait_for(_user_flush_shutdown_event.wait(), timeout=_USER_FLUSH_INTERVAL)
            break
        except asyncio.TimeoutError:
            pass
        try:
            await _flush_user_group_buffer()
        except Exception as e:
            logger.warning(t("log.handler.buffer_flush_loop_fail", error=e))


def _track_bookkeeping(task: asyncio.Task[None]) -> None:
    _bookkeeping_tasks.add(task)
    task.add_done_callback(_bookkeeping_tasks.discard)


def _schedule_user_group_write(
    bot_id: str,
    user_id: str,
    group_id: Optional[str],
    user_name: Optional[str],
    user_icon: Optional[str],
) -> None:
    """消息路径上的用户/群记账。纯内存记账，调用方永不等待，也不碰 DB。"""
    key = (bot_id, user_id)
    if key in _user_buffer:
        old_gid, old_nick, old_avatar = _user_buffer[key]
        if not user_name:
            user_name = old_nick
        if not user_icon:
            user_icon = old_avatar
    _user_buffer[key] = (group_id, user_name, user_icon)
    if group_id:
        _group_buffer.add((bot_id, group_id))
    _ensure_flush_task_started()


async def _ensure_owner_subscribe(event: Event) -> None:
    try:
        await Subscribe.ensure_owner(event)
    except Exception as e:
        logger.warning(t("log.handler.owner_subscribe_fail", error=e))


def _schedule_owner_subscribe(event: Event) -> None:
    _track_bookkeeping(asyncio.create_task(_ensure_owner_subscribe(event)))


def _ensure_flush_task_started():
    """首次缓冲写入时懒启动后台 flush 任务."""
    global _user_flush_task
    if _user_flush_task is None or _user_flush_task.done():
        try:
            _user_flush_task = asyncio.get_event_loop().create_task(_user_flush_loop())
        except RuntimeError:
            _user_flush_task = None


@on_core_shutdown
async def _flush_user_buffer_on_shutdown():
    """退出前最后一次刷写, 防止丢数据."""
    if _bookkeeping_tasks:
        _done, pending = await asyncio.wait(set(_bookkeeping_tasks), timeout=2)
        for task in pending:
            task.cancel()
    logger.info(t("log.handler.buffer_stop"))
    _user_flush_shutdown_event.set()
    global _user_flush_task
    if _user_flush_task is not None:
        try:
            await asyncio.wait_for(_user_flush_task, timeout=30)
        except asyncio.TimeoutError:
            _user_flush_task.cancel()
    logger.info(t("log.handler.buffer_flushing"))
    await _flush_user_group_buffer()
    logger.info(t("log.handler.buffer_flushed"))


def _sv_authorized(_sv: SV, event: Event, user_pm: int) -> bool:
    """复刻命令循环中的 Plugins/SV 级联鉴权（pm / 黑白名单 / Bot 白名单 / area / enabled）。

    全局 BlackList 由调用方在循环外统一判断，这里只做 plugin/sv 级。
    命令路径与 meta 路径共用，保证两处鉴权口径一致、不漂移。
    """
    _plugins = _sv.plugins
    if not _plugins.enabled:
        return False
    if user_pm > _plugins.pm:
        return False
    if event.group_id in _plugins.black_list or event.user_id in _plugins.black_list:
        return False
    _plugins_area = _plugins.area
    if not (
        _plugins_area == "SV"
        or _plugins_area == "ALL"
        or (event.user_type == "group" and _plugins_area == "GROUP")
        or (event.user_type == "direct" and _plugins_area == "DIRECT")
    ):
        return False
    if _plugins.white_list and _plugins.white_list != [""]:
        if event.user_id not in _plugins.white_list and event.group_id not in _plugins.white_list:
            return False
    # 插件级 Bot 账号过滤：空项不生效，两个名单都填时黑名单优先
    bot_black = [b for b in _plugins.bot_black_list if b]
    if bot_black and event.bot_self_id in bot_black:
        return False
    bot_white = [b for b in _plugins.bot_white_list if b]
    if bot_white and event.bot_self_id not in bot_white:
        return False
    if not _sv.enabled:
        return False
    if user_pm > _sv.pm:
        return False
    if event.group_id in _sv.black_list or event.user_id in _sv.black_list:
        return False
    if not (
        _sv.area == "ALL"
        or _plugins_area == "ALL"
        or (event.user_type == "group" and _sv.area == "GROUP")
        or (event.user_type == "direct" and _sv.area == "DIRECT")
    ):
        return False
    if _sv.white_list and _sv.white_list != [""]:
        if event.user_id not in _sv.white_list and event.group_id not in _sv.white_list:
            return False
    return True


def _extract_meta_segment(msg: MessageReceive) -> Optional[Message]:
    """返回首个 type 以 'meta-' 开头的 content 段；无则 None。"""
    for seg in msg.content:
        if seg.type and seg.type.startswith("meta-"):
            return seg
    return None


async def handle_meta_event(ws: _Bot, msg: MessageReceive) -> None:
    """Meta 事件独立分发：鉴权口径与命令一致，不进文本 / AI / 记忆管道。"""
    show_receive: bool = log_config.get_config("ShowReceive").data

    # 1. MessageReceive → Event（meta 字段已在 msg_process 内填充并回填 user_id/group_id）
    event = await msg_process(msg)
    event.WS_BOT_ID = ws.bot_id
    if event.meta_event_type is None:
        # 理论不会发生（拦截已确认存在 meta 段）；防御性返回
        return
    if show_receive:
        logger.info(t("log.handler.meta_received"), event_payload=event)
    _record_meta_history(event)

    # 2. 权限
    event.user_pm = user_pm = await get_user_pml(event)

    # 3. 全局黑名单（与命令路径同口径）
    black_list: List[str] = sp_config.get_config("BlackList").data
    if event.group_id in black_list or event.user_id in black_list:
        return

    # 4. 鉴权级联 + 仅匹配 meta 触发器
    matched: Dict[Trigger, int] = {}
    for _sv_name in SL.lst:
        _sv = SL.lst[_sv_name]
        if "meta" not in _sv.TL:
            continue
        if not _sv_authorized(_sv, event, user_pm):
            continue
        for _trigger in _sv.TL["meta"].values():
            try:
                if _trigger.check_command(event):
                    matched[_trigger] = _sv.priority
            except Exception:
                logger.exception(t("log.handler.meta_check_fail", keyword=repr(_trigger.keyword)))

    if not matched:
        return

    # 5. 按优先级分发（与命令路径一致：deepcopy → Bot → TaskContext → 入队；支持 block）
    for trigger, _ in sorted(matched.items(), key=lambda x: x[1]):
        _event = deepcopy(event)
        _event.task_id = str(uuid4())
        _event.command = trigger.keyword  # 事件名，便于日志/追踪
        bot = Bot(ws, _event)
        logger.info(t("log.handler.meta_triggered"), meta=[trigger.keyword, event.meta_event_data])
        coro = trigger.func(bot, _event)
        func_name = getattr(coro, "__qualname__", str(coro))
        trace_ctx = TraceContext(
            trace_id=_event.task_id,
            short_id=_event.task_id[:8],
            command=f"meta:{trigger.keyword}",
            user_id=_event.user_id,
            group_id=_event.group_id,
            bot_id=_event.bot_id,
            session_id=_event.session_id,
            plugin=trigger.sv.plugins.name if trigger.sv is not None else "",
            start_time=time.perf_counter(),
            start_ts=time.time(),
        )
        task_ctx = TaskContext(coro=coro, name=func_name, priority=_event.user_pm, trace_context=trace_ctx)
        ws.queue.put_nowait(task_ctx)
        if trigger.block:
            break


def _sender_snapshot(event: Event) -> Dict[str, str]:
    """入站发送者的最小快照，控制台拿它渲染昵称 / 头像 / 群身份。"""
    sender = event.sender or {}
    snapshot: Dict[str, str] = {"user_id": event.user_id or ""}
    for src, dst in (
        ("nickname", "nickname"),
        ("card", "card"),
        ("avatar", "avatar"),
        ("role", "role"),
        ("title", "title"),
        ("openid", "openid"),
        ("unionid", "unionid"),
        ("group_name", "group_name"),
        ("group_icon", "group_icon"),
    ):
        value = sender.get(src)
        if isinstance(value, str) and value:
            snapshot[dst] = value
    return snapshot


def _as_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return 0


def _format_ban_duration_zh(seconds: int) -> str:
    if seconds <= 0:
        return ""
    if seconds % 86400 == 0:
        return f"{seconds // 86400} 天"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} 小时"
    if seconds % 60 == 0:
        return f"{seconds // 60} 分钟"
    return f"{seconds} 秒"


def _meta_event_text(
    event_type: str,
    data: Dict[str, object],
    actor: str,
    bot_self_id: str,
    actor_id: str = "",
) -> str:
    """Meta 事件的纯文本摘要（会话列表预览 / 文本模式兜底）。"""
    if actor_id and bot_self_id and actor_id == bot_self_id:
        actor = "你"
    if event_type == "user_join_group":
        return f"{actor} 加入了群聊"
    if event_type == "user_exit_group":
        raw_kick = data["kick"] if "kick" in data else False
        raw_sub = data["sub_type"] if "sub_type" in data else ""
        sub_type = raw_sub.lower() if isinstance(raw_sub, str) else ""
        kicked = (
            raw_kick is True
            or (isinstance(raw_kick, str) and raw_kick.lower() == "true")
            or sub_type in ("kick", "kick_me")
        )
        if kicked:
            raw_operator = data["operator_id"] if "operator_id" in data else None
            operator = str(raw_operator) if raw_operator is not None else ""
            if operator and bot_self_id and operator == bot_self_id:
                return f"{actor} 被你踢出了群聊"
            if operator:
                return f"{actor} 被{operator}踢出了群聊"
            return f"{actor} 被踢出了群聊"
        return f"{actor} 退出了群聊"
    if event_type == "group_ban":
        raw_operator = data["operator_id"] if "operator_id" in data else None
        operator = str(raw_operator) if raw_operator is not None else ""
        if operator and bot_self_id and operator == bot_self_id:
            operator = "你"
        duration = _as_int(data["duration"]) if "duration" in data else 0
        if "duration" in data and duration <= 0:
            return f"{actor} 被{operator}解除禁言" if operator else f"{actor} 被解除禁言"
        dur_text = _format_ban_duration_zh(duration)
        suffix = f" {dur_text}" if dur_text else ""
        return f"{actor} 被{operator}禁言{suffix}" if operator else f"{actor} 被禁言{suffix}"
    if event_type == "group_recall":
        raw_operator = data["operator_id"] if "operator_id" in data else None
        operator = str(raw_operator) if raw_operator is not None else ""
        if not operator or operator == actor_id:
            return f"{actor} 撤回了一条消息"
        if bot_self_id and operator == bot_self_id:
            return f"{actor} 的消息被你撤回"
        return f"{actor} 的消息被{operator}撤回"
    if event_type == "poke":
        raw_action = data["action"] if "action" in data else ""
        action = raw_action if isinstance(raw_action, str) and raw_action and raw_action != "戳一戳" else "戳了戳"
        raw_target = data["target_id"] if "target_id" in data else None
        target = str(raw_target) if raw_target is not None else ""
        raw_is_you = data["is_you"] if "is_you" in data else False
        is_you = raw_is_you is True or (isinstance(raw_is_you, str) and raw_is_you.lower() == "true")
        if is_you or (target and bot_self_id and target == bot_self_id):
            return f"{actor} {action}你"
        if target:
            return f"{actor} {action} {target}"
        return f"{actor} {action}"
    return f"[{event_type}]"


# 只有这几种会在会话管理里显示成提示条
_META_HISTORY_EVENTS = frozenset({"user_join_group", "user_exit_group", "group_ban", "group_recall", "poke"})


def _record_meta_history(event: Event) -> Optional[MessageRecord]:
    """Meta 事件只写入控制台展示用的 system 记录，不占 A 轨序号、不进 AI 管道。"""
    event_type = event.meta_event_type
    if not event_type or event_type not in _META_HISTORY_EVENTS:
        return None
    raw_data = event.meta_event_data if isinstance(event.meta_event_data, dict) else {}
    data: Dict[str, object] = {str(key): value for key, value in raw_data.items()}
    sender = _sender_snapshot(event)
    actor_id = str(event.user_id or "")
    user_name = sender["card"] if "card" in sender else sender["nickname"] if "nickname" in sender else ""
    if not user_name:
        user_name = actor_id
    bot_self_id = str(event.bot_self_id or "")
    text = _meta_event_text(event_type, data, user_name or event_type, bot_self_id, actor_id)
    meta_event: Dict[str, object] = {
        "event": event_type,
        "data": data,
        "user_name": user_name,
        "bot_self_id": bot_self_id,
    }
    segment = meta_event_segment(
        event_type,
        data,
        text=text,
        user_name=user_name,
        bot_self_id=bot_self_id,
    )
    metadata: Dict[str, object] = {
        "meta_event": meta_event,
        "sender": sender,
        "bot_id": event.bot_id,
        "user_type": event.user_type,
        "msg_id": event.msg_id,
    }
    avatar = sender["avatar"] if "avatar" in sender else ""
    record = get_history_manager().add_message(
        event=event,
        role="system",
        content=text,
        user_name=user_name or None,
        user_avatar=avatar or None,
        metadata=metadata,
        segments=[segment],
    )
    if event_type == "group_recall":
        raw_mid = data["message_id"] if "message_id" in data else ""
        message_id = str(raw_mid).strip() if raw_mid is not None else ""
        if message_id:
            get_history_manager().mark_recalled(event, message_id, event.session_id)
    return record


_RICH_SEGMENT_TYPES = frozenset(
    {
        "card",
        "ark",
        "buttons",
        "template_buttons",
        "markdown",
        "template_markdown",
        "record",
        "video",
        "file",
        "face",
    }
)


def _norm_node_media_key(data: object) -> str | bytes | None:
    if isinstance(data, str):
        norm = data.strip().removeprefix("link://")
        return norm if norm else None
    if isinstance(data, bytes) and data:
        return data
    return None


def _dedup_quoted_node_top_images(
    event: Event,
    reply_candidate_ids: set[str],
    image_content_indices: List[int],
) -> None:
    """兼容旧式适配器：引用转发时若把 node 内图同时报为顶层 image，去重避免重复登记与归属错乱。"""
    if not event.node or not event.image_id_list:
        return
    node_img_counts: Dict[str | bytes, int] = {}
    for item in event.node:
        if item.type != "image":
            continue
        key = _norm_node_media_key(item.data)
        if key is not None:
            node_img_counts[key] = (node_img_counts[key] + 1) if key in node_img_counts else 1
    if not node_img_counts:
        return

    drop_img_indices: set[int] = set()

    def _try_drop(idx: int) -> None:
        if idx in drop_img_indices or idx >= len(event.image_list):
            return
        key = _norm_node_media_key(event.image_list[idx])
        if key is not None and key in node_img_counts and node_img_counts[key] > 0:
            node_img_counts[key] -= 1
            drop_img_indices.add(idx)

    # 先扣减 reply 之后的候选图，再仅在引用转发语义下兜底前置重复图
    for i, rid in enumerate(event.image_id_list):
        if rid in reply_candidate_ids:
            _try_drop(i)
    if not event.reply or NODE_MARK in str(event.reply):
        for i in range(len(event.image_id_list)):
            _try_drop(i)
    if not drop_img_indices:
        return

    dropped_rids: set[str] = set()
    dropped_content_indices: set[int] = set()
    for i in drop_img_indices:
        rid = event.image_id_list[i]
        dropped_rids.add(rid)
        RM.unregister(rid)
        if i < len(image_content_indices):
            dropped_content_indices.add(image_content_indices[i])
    event.image_list = [img for i, img in enumerate(event.image_list) if i not in drop_img_indices]
    event.image_id_list = [rid for i, rid in enumerate(event.image_id_list) if i not in drop_img_indices]
    event.reply_image_id_list = [rid for rid in event.reply_image_id_list if rid not in dropped_rids]
    event.image = event.image_list[-1] if event.image_list else None
    event.image_id = event.image_id_list[-1] if event.image_id_list else None
    if dropped_content_indices and event.content:
        event.content = [seg for idx, seg in enumerate(event.content) if idx not in dropped_content_indices]


def _reuse_quoted_node_media_ids(event: Event, quoted: MessageRecord) -> None:
    """引用历史合并转发时，对同源媒体复用已有 RM 句柄，避免同一批媒体出现两套 ID。"""
    if not event.node or not event.node_media_ids:
        return
    q_meta = quoted.metadata
    q_node = q_meta["node"] if "node" in q_meta else None
    if not isinstance(q_node, list):
        return
    gid = str(event.group_id or "")
    pools: Dict[Tuple[str, str | bytes], List[str]] = {}
    for q_item in q_node:
        if not isinstance(q_item, dict):
            continue
        q_type = q_item["type"] if "type" in q_item else None
        q_data = q_item["data"] if "data" in q_item else None
        q_rid = q_item["resource_id"] if "resource_id" in q_item else None
        if not (isinstance(q_type, str) and isinstance(q_data, str) and isinstance(q_rid, str) and q_rid):
            continue
        if not RM.has(q_rid, group_id=gid):
            continue
        match_val: str | bytes | None = _norm_node_media_key(q_data)
        if q_data.startswith("/api/history/resource/") and RM.has(q_rid):
            peeked = _norm_node_media_key(RM.peek(q_rid))
            if peeked is not None:
                match_val = peeked
        if match_val is not None:
            pools.setdefault((q_type, match_val), []).append(q_rid)
    if not pools:
        return
    replaced: Dict[str, str] = {}
    for idx, new_rid in list(event.node_media_ids.items()):
        if idx >= len(event.node):
            continue
        item = event.node[idx]
        if not item.type:
            continue
        raw = _norm_node_media_key(item.data)
        if raw is None:
            continue
        key = (item.type, raw)
        if key not in pools or not pools[key]:
            continue
        old_rid = pools[key].pop(0)
        if old_rid != new_rid:
            event.node_media_ids[idx] = old_rid
            RM.unregister(new_rid)
            replaced[new_rid] = old_rid
    if replaced and isinstance(event.reply, str):
        updated_reply = event.reply
        for old_tmp, kept_id in replaced.items():
            updated_reply = updated_reply.replace(old_tmp, kept_id)
        event.reply = updated_reply


def _record_inbound_history(event: Event) -> Optional["MessageRecord"]:
    """入站写入 HistoryManager。无配文纯图也记，后面的轮次才能看见上一张。"""
    has_text = bool(event.raw_text and event.raw_text.strip())
    has_image = bool(event.image_id or event.image_id_list)
    has_node = event.node is not None
    has_rich = any(isinstance(item, Message) and item.type in _RICH_SEGMENT_TYPES for item in (event.content or []))
    if not (has_text or event.at_list or has_image or has_node or has_rich or event.is_tome):
        return None

    user_name = None
    if event.sender and "nickname" in event.sender:
        user_name = event.sender["nickname"]
    user_avatar = None
    if event.sender and "avatar" in event.sender:
        user_avatar = event.sender["avatar"]

    segments = segments_from_event(event)
    metadata: dict[str, object] = {
        "msg_id": event.msg_id,
        "bot_id": event.bot_id,
        "user_type": event.user_type,
        "sender": _sender_snapshot(event),
    }
    had_post_reply_imgs = bool(
        event.reply_image_id_list
        and event.image_id_list
        and event.reply_image_id_list == event.image_id_list[-len(event.reply_image_id_list) :]
        and event.reply_image_id_list != event.image_id_list[: len(event.reply_image_id_list)]
    )
    quoted: Optional[MessageRecord] = None
    if event.reply_id and (event.image_id_list or event.node is not None):
        hm = get_history_manager()
        quoted = hm.find_by_msg_id(hm._get_storage_event(event), str(event.reply_id))
    if quoted is not None and event.node and event.node_media_ids:
        _reuse_quoted_node_media_ids(event, quoted)
    if quoted is not None and event.image_id_list:
        q_meta = quoted.metadata
        if "image_id_list" in q_meta and isinstance(q_meta["image_id_list"], list):
            q_count = len(q_meta["image_id_list"])
        elif "images" in q_meta and isinstance(q_meta["images"], list):
            q_count = len(q_meta["images"])
        elif quoted.role == "assistant" and "[图片" in quoted.content:
            q_count = 1
        else:
            q_count = 0
        if q_count <= 0:
            event.reply_image_id_list = []
        elif len(event.image_id_list) <= q_count:
            event.reply_image_id_list = list(event.image_id_list)
        elif had_post_reply_imgs:
            event.reply_image_id_list = list(event.image_id_list[-q_count:])
        else:
            event.reply_image_id_list = list(event.image_id_list[:q_count])

    own_image_ids = [i for i in event.image_id_list if i not in event.reply_image_id_list]
    if own_image_ids:
        metadata["image_id_list"] = own_image_ids
    elif event.image_id and event.image_id not in event.reply_image_id_list:
        metadata["image_id"] = event.image_id
    if event.reply_image_id_list:
        metadata["reply_image_id_list"] = list(event.reply_image_id_list)

    # 提取当前发言人自己上传的图片直链（排除被引用历史图片，防二次引用链污染）
    inbound_images: list[str] = []
    if event.image_list:
        for idx, img in enumerate(event.image_list):
            if img:
                try:
                    res_id = event.image_id_list[idx] if idx < len(event.image_id_list) else event.image_id
                    if res_id and res_id in event.reply_image_id_list:
                        continue
                    norm = normalize_image_for_history(img, res_id)
                    if norm:
                        inbound_images.append(norm)
                except Exception:
                    pass
    elif event.image and event.image_id not in event.reply_image_id_list:
        try:
            norm = normalize_image_for_history(event.image, event.image_id)
            if norm:
                inbound_images.append(norm)
        except Exception:
            pass

    if inbound_images:
        metadata["images"] = inbound_images

    if event.at_list:
        metadata["at_list"] = event.at_list
    if event.at_bot:
        metadata["at_bot"] = True
    if event.quote_auto_at:
        metadata["quote_auto_at"] = True
    if event.reply_id:
        metadata["reply_id"] = event.reply_id
    if event.reply:
        metadata["reply_preview"] = str(event.reply)[:120]
    if event.audio_id_list:
        metadata["audio_id_list"] = event.audio_id_list
    elif event.audio_id:
        metadata["audio_id_list"] = [event.audio_id]
    if event.video_id_list:
        metadata["video_id_list"] = event.video_id_list
    elif event.video_id:
        metadata["video_id_list"] = [event.video_id]
    if event.file:
        file_desc = str(event.file)
        if "|" in file_desc:
            file_desc = file_desc.split("|", 1)[0]
        metadata["file_id"] = file_desc

    content = event.raw_text.strip()
    if event.node is not None:
        metadata["node"] = node_items_to_history(event.node, media_ids=event.node_media_ids)
        # 无论真假均落库 node_from_quote，避免「回复普通消息+自发转发+正文」退回旧启发式误判
        node_from_quote = bool(event.reply_id) and not (quoted is not None and "node" not in quoted.metadata)
        metadata["node_from_quote"] = node_from_quote
        if node_from_quote:
            if not content:
                content = segments_preview(segments)
        elif not content:
            content = format_node_preview(event.node, media_ids=event.node_media_ids or None)
    elif not content:
        # 纯图 / 纯 at / 纯表情也没有 raw_text，不兜底摘要的话内存里 record.content
        # 是空串，控制台从内存还原时只能显示「空消息」
        content = segments_preview(segments)

    return get_history_manager().add_message(
        event=event,
        role="user",
        content=content,
        user_name=user_name if isinstance(user_name, str) else None,
        user_avatar=user_avatar if isinstance(user_avatar, str) else None,
        metadata=metadata,
        segments=segments,
    )


async def handle_event(ws: _Bot, msg: MessageReceive, is_http: bool = False):
    if not IS_HANDDLE:
        return

    # ── Meta 事件最优先拦截：早于黑名单与一切常规处理，走独立分发路径 ──
    if _extract_meta_segment(msg) is not None:
        return await handle_meta_event(ws, msg)

    black_list: List[str] = sp_config.get_config("BlackList").data
    shield_list = sp_config.get_config("ShieldQQBot").data
    show_receive: bool = log_config.get_config("ShowReceive").data
    same_user_cd: int = sp_config.get_config("SameUserEventCD").data

    enable_ai: bool = ai_config.get_config("enable").data

    # 获取用户权限，越小越高
    msg.user_pm = user_pm = await get_user_pml(msg)
    event = await msg_process(msg)
    event.WS_BOT_ID = ws.bot_id
    _warn_duplicate_ws_bridge(event)
    if show_receive:
        logger.info(t("log.handler.event_received"), event_payload=event)

    ai_scope_banned = False
    if enable_ai:
        from gsuid_core.buildin_plugins.core_command.core_ai_control.state import is_scope_banned

        ai_scope_banned = is_scope_banned(event.session_id)

    # 先入 A 轨历史生成 EventLink，再派 H00 观察与后续链路共享单一事实源。
    inbound_record = _record_inbound_history(event)

    # ====== H00 入站观察扇出（记忆 / 表情 / 图片记忆）======
    # 只观察，**不挡**命令/AI 分流；要拦 AI 走 H01。失败 fail-open。
    if enable_ai and not ai_scope_banned:
        from gsuid_core.ai_core.memory.config import memory_config as _mem_cfg

        # 群黑名单在入口先拦一层：observer._gate 也拦，双保险防被动感知漏网。
        if event.group_id and str(event.group_id) in _mem_cfg.observer_blacklist:
            inbound_allowed = False
        else:
            inbound_allowed = True
        from gsuid_core.ai_core.hooks import AgentHookPoint, AgentHookContext, fire_hooks, should_fire

        if inbound_allowed and should_fire(AgentHookPoint.ON_INBOUND):
            from gsuid_core.ai_core.persona.settings import persona_name_from_event

            inbound_ctx = AgentHookContext(
                point=AgentHookPoint.ON_INBOUND,
                ev=event,
                session_id=event.session_id,
                persona_name=persona_name_from_event(event),
                create_by="Chat",
                inbound_link=inbound_record.link if inbound_record is not None else None,
                query=event.raw_text or "",
            )
            ws._add_bg_task(asyncio.create_task(fire_hooks(AgentHookPoint.ON_INBOUND, inbound_ctx)))

    # 记忆 / 表情 / 图片记忆的入站观察已迁至 H00（``kits/memory``、``kits/meme``）：
    # 关 memory 槽就该不观察，观察与检索不该分处两地各判一次开关。

    if event.user_pm == 0:
        _schedule_owner_subscribe(event)

    local_val = get_platform_val(event.real_bot_id, event.bot_self_id)
    local_val["receive"] += 1

    sender_nickname = None
    sender_avater = None
    if event.sender and "nickname" in event.sender:
        sender_nickname = event.sender["nickname"]
    if event.sender and "avatar" in event.sender:
        sender_avater = event.sender["avatar"]

    _schedule_user_group_write(
        event.real_bot_id,
        event.user_id,
        event.group_id,
        sender_nickname,
        sender_avater,
    )

    bid = event.bot_id if event.bot_id else "0"
    uid = event.user_id if event.user_id else "0"

    if event.user_type != "direct":
        temp_gid = event.group_id if event.group_id else "0"
    else:
        temp_gid = uid

    session_id = f"{bid}%%%{temp_gid}%%%{uid}"

    # 确认码先于问答等待器。AI 关闭时不导入审批模块、不查 AI 表。
    if enable_ai and event.user_type == "direct" and event.raw_text:
        from gsuid_core.ai_core.approval import match_confirm_message

        if await match_confirm_message(event):
            return

    instances = Bot.get_instances()
    mutiply_instances = Bot.get_mutiply_instances()
    mutiply_map = Bot.get_mutiply_map()

    if session_id in instances and instances[session_id].receive_tag:
        instances[session_id].resp.append(event)
        instances[session_id].set_event()
        return

    if (
        temp_gid in mutiply_map
        and mutiply_map[temp_gid] in mutiply_instances
        and mutiply_instances[mutiply_map[temp_gid]].mutiply_tag
    ):
        mutiply_instances[mutiply_map[temp_gid]].mutiply_resp.append(event)
        mutiply_instances[mutiply_map[temp_gid]].set_mutiply_event()
        if session_id == mutiply_instances[mutiply_map[temp_gid]].session_id:
            return

    # 是否启用相同消息CD
    if same_user_cd != 0 and cooldown_tracker.is_on_cooldown(
        msg.user_id,
        same_user_cd,
    ):
        logger.trace(t("log.handler.same_msg_cd", user_id=msg.user_id))
        return

    is_start = False
    if _command_start and event.raw_text:
        for start in _command_start:
            if event.raw_text.strip().startswith(start):
                event.raw_text = event.raw_text.replace(start, "", 1)
                is_start = True
                # 命中首个前缀即中断，避免多前缀配置下被连续剥除。
                break
        else:
            if not is_start:
                return

    valid_event: Dict[Trigger, int] = {}
    if msg.group_id not in black_list and msg.user_id not in black_list:
        # 先算鉴权通过的 SV（空的直接跳过，省掉无用的属性读），再用候选索引收窄。
        # 索引只给「不漏」的超集，真正的判定仍然是 check_command。
        authorized: Dict[SV, int] = {}
        for _sv in SL.lst.values():
            if not _sv.TL:
                continue
            if not _sv_authorized(_sv, event, user_pm):
                continue
            authorized[_sv] = _sv.priority

        if authorized:
            _index = get_trigger_index()
            for _trigger in _index.candidates(event):
                _sv = _index.owner_of(_trigger)
                _priority = authorized.get(_sv) if _sv is not None else None
                if _priority is None:
                    continue
                try:
                    if _trigger.check_command(event):
                        valid_event[_trigger] = _priority
                except Exception:
                    logger.exception(
                        t(
                            "log.handler.check_command_fail",
                            type=_trigger.type,
                            keyword=repr(_trigger.keyword),
                        )
                    )

    command_triggers = {t: p for t, p in valid_event.items() if t.type != "message"}
    message_triggers = {t: p for t, p in valid_event.items() if t.type == "message"}

    # 仅真·命令形态（command/fullmatch/prefix 或整句匹配）记为命令调用，避免 keyword 误伤闲聊
    is_feature_invocation = any(
        t.type in ("command", "fullmatch", "prefix") or (bool(event.text) and event.text.strip() in (t.head, t.keyword))
        for t in command_triggers
    )
    if is_feature_invocation:
        get_history_manager().mark_command_hit(event, str(event.msg_id) if event.msg_id else None)

    for trigger in message_triggers:
        _event = deepcopy(event)
        message = await trigger.get_command(_event)
        _event.task_id = str(uuid4())
        bot = Bot(ws, _event)
        # on_message 被动监听，不记命令统计（keyword 常为 uuid4，会污染看板）
        logger.trace(t("log.handler.cmd_on_message"), command=message)
        coro = trigger.func(bot, message)
        func_name = getattr(coro, "__qualname__", str(coro))
        # on_message 被动监听每条消息必触发，挂 trace 会刷屏 [TraceStart]/[TraceEnd]
        # 与 JSONL 归档，故仅命令触发器进追踪体系（#228）。
        task_ctx = TaskContext(coro=coro, name=func_name, priority=_event.user_pm)
        ws.queue.put_nowait(task_ctx)

    if len(command_triggers) >= 1:
        if event.at:
            for shield_id in shield_list:
                if event.at.startswith(shield_id):
                    logger.warning(t("log.handler.at_bot_shield"))
                    return

        # 同优先级：类型更具体的先跑，同类型再按命令字从长到短
        sorted_event = sorted(
            command_triggers.items(),
            key=lambda x: dispatch_sort_key(x[0], x[1]),
        )

        for trigger, _ in sorted_event:
            _event = deepcopy(event)
            message = await trigger.get_command(_event)
            _event.task_id = str(uuid4())

            if is_http:
                _event.task_event = asyncio.Event()

            bot = Bot(ws, _event, is_command=True)

            await count_data(event, trigger)

            logger.info(
                t("log.handler.cmd_triggered"),
                trigger=[_event.raw_text, trigger.type, trigger.keyword],
            )
            logger.info(t("log.handler.cmd_triggered"), command=message)

            from gsuid_core.ai_core.command_aside.capture import trigger_command_key, run_with_command_key

            cmd_key = trigger_command_key(trigger)
            if inbound_record is not None:
                meta = inbound_record.metadata
                raw_keys = meta["command_keys"] if "command_keys" in meta else None
                cmd_keys: list[str] = raw_keys if isinstance(raw_keys, list) else []
                if cmd_key not in cmd_keys:
                    cmd_keys.append(cmd_key)
                meta["command_keys"] = cmd_keys
            if enable_ai:
                from gsuid_core.ai_core.command_aside.runner import command_with_aside

                coro = command_with_aside(trigger.func(bot, message), bot, _event, trigger)
            else:
                coro = run_with_command_key(trigger.func(bot, message), cmd_key)
            func_name = getattr(coro, "__qualname__", str(coro))
            trace_ctx = TraceContext(
                trace_id=_event.task_id,
                short_id=_event.task_id[:8],
                command=_event.command or trigger.keyword or "",
                user_id=_event.user_id,
                group_id=_event.group_id,
                bot_id=_event.bot_id,
                session_id=_event.session_id,
                plugin=trigger.sv.plugins.name if trigger.sv is not None else "",
                start_time=time.perf_counter(),
                start_ts=time.time(),
            )
            task_ctx = TaskContext(coro=coro, name=func_name, priority=_event.user_pm, trace_context=trace_ctx)
            ws.queue.put_nowait(task_ctx)
            if _event.task_event:
                return await ws.wait_task(_event.task_id, _event.task_event)

            if trigger.block:
                break
    else:
        # 检查AI是否启用
        if not enable_ai:
            return
        if ai_scope_banned:
            return

        # 初始化黑名单和白名单
        ai_black_list: List[str] = ai_config.get_config("black_list").data
        ai_white_list: List[str] = ai_config.get_config("white_list").data

        if "" in ai_black_list:
            ai_black_list.remove("")
        if "" in ai_white_list:
            ai_white_list.remove("")

        ai_black_list = list(set(ai_black_list))
        ai_white_list = list(set(ai_white_list))

        # 检查用户或群组是否在黑名单中
        user_in_black_list = event.user_id in ai_black_list
        group_in_black_list = event.group_id is not None and event.group_id in ai_black_list
        if ai_black_list and (user_in_black_list or group_in_black_list):
            return

        # 检查用户或群组是否在白名单中
        user_in_white_list = event.user_id in ai_white_list
        group_in_white_list = event.group_id is not None and event.group_id in ai_white_list
        if ai_white_list and not (user_in_white_list or group_in_white_list):
            return

        from gsuid_core.ai_core.persona.config import persona_config_manager

        # 使用 Event.session_id 属性获取标准格式的 session_id
        session_id = event.session_id
        persona_name = persona_config_manager.get_persona_for_session(session_id)

        # 如果没有匹配的 persona 配置，直接返回，不执行 AI 处理
        if persona_name is None:
            return

        # 获取该 persona 的 ai_mode 配置
        persona_config = persona_config_manager.get_config(persona_name)
        ai_mode = persona_config.get_config("ai_mode").data
        keywords = persona_config.get_config("keywords").data

        if "提及应答" in ai_mode:
            from gsuid_core.ai_core.startup import is_ai_core_ready, is_ai_core_initializing
            from gsuid_core.ai_core.statistics import statistics_manager
            from gsuid_core.ai_core.inbox.state import (
                WAKE_STRENGTH,
                WakeItem,
                PendingEntry,
                classify_wake,
            )
            from gsuid_core.ai_core.inbox.scheduler import get_inbox_scheduler

            if not is_ai_core_ready():
                if is_ai_core_initializing():
                    logger.info(t("log.handler.ai_initializing"))
                else:
                    logger.warning(t("log.handler.ai_init_incomplete"))
                return

            link = inbound_record.link if inbound_record is not None else None
            if link is None:
                return
            _speaker_uid = str(event.user_id or "")
            _gid_str = str(event.group_id or "")
            from gsuid_core.ai_core.peer_bot import is_dyadic_soft_cooled, observe_group_message
            from gsuid_core.ai_core.memory.observer import is_external_bot_speaker

            if _gid_str:
                observe_group_message(
                    _gid_str,
                    _speaker_uid,
                    bot_self_id=str(event.bot_self_id or ""),
                    explicit_at=link.at_self,
                )
                # 同群外部机器人发言仅留作短期历史背景，不入收件箱唤醒本 Bot。
                if is_external_bot_speaker(_speaker_uid, _gid_str):
                    return
            aliases = core_config.get_config("framework_aliases")
            alias_list = [str(a) for a in aliases] if isinstance(aliases, list) else []
            wake_names = [persona_name, *[str(k) for k in keywords], *alias_list]
            _fw = ai_config.get_config("follow_up_window").data
            _fmax = ai_config.get_config("follow_up_max_total").data
            _fmax_rep = (
                ai_config.get_config("follow_up_max_replies").data if "follow_up_max_replies" in ai_config.config else 2
            )
            _busy_rpm = 12  # 高活跃群抑制无 @ 续聊软唤醒阈值（条/分）
            has_at_others = any(uid != str(event.bot_self_id) for uid in link.at_targets)
            # 群聊纯图/纯系统表情不触发免唤醒续聊（防日常表情包误唤醒）；同批补图仍走 in_settle_continuation
            _has_followup_payload = bool(
                (event.raw_text or "").strip()
                or event.audio_id
                or event.audio_id_list
                or event.video_id_list
                or event.file
                or event.node
            )
            in_followup = bool(
                _fw
                and event.group_id
                and not event.at_list
                and _has_followup_payload
                and in_followup_window(session_id, event.user_id, _fw, _fmax, max_replies=_fmax_rep)
            )
            if in_followup and _busy_rpm > 0:
                from gsuid_core.ai_core.followup_window import group_is_too_busy_for_followup

                if group_is_too_busy_for_followup(
                    get_history_manager().get_history(event),
                    speaker_uid=str(event.user_id or ""),
                    now=time.time(),
                    busy_per_min=_busy_rpm,
                ):
                    in_followup = False
            scheduler = get_inbox_scheduler()
            in_settle_continuation = bool(
                event.group_id
                and not has_at_others
                and scheduler.is_awaiting_speaker(session_id, persona_name, str(event.user_id or ""))
            )
            kind = classify_wake(
                user_type=event.user_type or "group",
                at_self=link.at_self,
                reply_to_author=link.reply_to_author,
                raw_text=event.raw_text or "",
                wake_names=wake_names,
                in_followup=in_followup or in_settle_continuation,
                has_at_others=has_at_others,
            )
            if kind is None:
                return
            if _gid_str and kind in ("followup", "quote_self") and is_dyadic_soft_cooled(_gid_str, _speaker_uid):
                return
            if not (kind == "followup" and in_settle_continuation and not in_followup):
                statistics_manager.record_trigger(trigger_type=kind)
            scheduler.submit(
                ws,
                PendingEntry(
                    item=WakeItem(
                        seq=link.seq,
                        user_id=str(event.user_id),
                        kind=kind,
                        strength=WAKE_STRENGTH[kind],
                        created_at=time.time(),
                    ),
                    event=event,
                    persona_name=persona_name,
                ),
            )


async def get_user_pml(msg: MessageReceive) -> int:
    config_masters: List[str] = core_config.get_config("masters")
    config_superusers = core_config.get_config("superusers")

    if msg.user_id in config_masters:
        return 0
    elif msg.user_id in config_superusers:
        return 1
    else:
        return msg.user_pm if msg.user_pm >= 1 else 2


async def msg_process(msg: MessageReceive) -> Event:
    if ":" in msg.bot_id:
        bot_id = msg.bot_id.split(":")[0]
    else:
        bot_id = msg.bot_id

    event = Event(
        bot_id,
        msg.bot_self_id,
        msg.msg_id,
        msg.user_type,
        msg.group_id,
        msg.user_id,
        msg.sender,
        msg.user_pm,
        real_bot_id=msg.bot_id,
    )
    _content: List[Message] = []
    if msg.user_type == "direct":
        event.is_tome = True

    saw_body = False
    saw_text = False
    saw_reply = False
    at_bot_count = 0
    at_bot_after_text = False
    pre_body_reply_imgs: List[str] = []
    post_reply_imgs: List[str] = []
    image_content_indices: List[int] = []
    for _msg in msg.content:
        if _msg.type == "text":
            if not _msg.data:
                continue
            text_part = str(_msg.data).strip()
            if text_part:
                saw_body = True
                saw_text = True
            event.raw_text += text_part  # type:ignore
            event.text += text_part  # type:ignore
            """
            # 如果用户说的话以bot的名字开头，认为这是在说话给bot听的
            if event.text.startswith(bot_name_list):
                event.is_tome = True
            """
        elif _msg.type == "at":
            saw_body = True
            # str 归一化：适配器可能给 int 型 at 目标，不归一会让 @Bot 落进 at_list，
            # 下游"@的不是你"标注（history_format/utils）就会反向压制真正的 @Bot 消息
            if str(_msg.data) == str(event.bot_self_id):
                event.is_tome = True
                event.at_bot = True
                at_bot_count += 1
                if saw_text:
                    at_bot_after_text = True
                continue
            else:
                event.at = str(_msg.data)
                event.at_list.append(str(_msg.data))
        elif _msg.type == "image":
            event.image = _msg.data
            if _msg.data:
                image_content_indices.append(len(_content))
                event.image_list.append(_msg.data)
                event.image_id = RM.register(_msg.data)
                event.image_id_list.append(event.image_id)
                if saw_body and saw_reply:
                    post_reply_imgs.append(event.image_id)
                elif saw_reply and not saw_body:
                    pre_body_reply_imgs.append(event.image_id)
                else:
                    saw_body = True
        elif _msg.type == "record":
            saw_body = True
            if _msg.data:
                event.audio_id = RM.register_audio(_msg.data)
                event.audio_id_list.append(event.audio_id)
        elif _msg.type == "video":
            saw_body = True
            if _msg.data:
                event.video_id = RM.register_video(_msg.data)
                event.video_id_list.append(event.video_id)
        elif _msg.type == "reply":
            saw_reply = True
            event.reply = _msg.data
        elif _msg.type == "reply_id" and _msg.data is not None:
            saw_reply = True
            event.reply_id = str(_msg.data)
        elif _msg.type == "node":
            if event.node and event.node_media_ids:
                for prev_idx, prev_rid in event.node_media_ids.items():
                    prev_data = event.node[prev_idx].data if prev_idx < len(event.node) else None
                    if not (isinstance(prev_data, str) and prev_data.strip() == prev_rid):
                        RM.unregister(prev_rid)
            event.node = normalize_node_items(_msg.data)
            event.node_media_ids = register_node_media(event.node, group_id=str(event.group_id or ""))
        elif _msg.type == "file" and _msg.data:
            data = _msg.data.split("|")
            event.file_name = data[0]
            event.file = data[1]
            if str(event.file).startswith(("http", "https")):
                event.file_type = "url"
            else:
                event.file_type = "base64"
        elif _msg.type and _msg.type.startswith("meta-"):
            event.meta_event_type = _msg.type[len("meta-") :]
            if isinstance(_msg.data, dict):
                event.meta_event_data = _msg.data
                # 顶层未提供 user_id/group_id 时，从 data 回填，保证权限/黑白名单/area 可用
                if not event.user_id and "user_id" in _msg.data and _msg.data["user_id"] is not None:
                    event.user_id = str(_msg.data["user_id"])
                if not event.group_id and "group_id" in _msg.data and _msg.data["group_id"] is not None:
                    event.group_id = str(_msg.data["group_id"])
        _content.append(_msg)
    event.content = _content
    # 引用附带单次前置 @Bot 且未 @ 他人时，标记为疑似引用自动 @，供下游消歧
    event.quote_auto_at = bool(
        event.at_bot
        and (event.reply_id or event.reply)
        and at_bot_count == 1
        and not at_bot_after_text
        and not event.at_list
    )
    if post_reply_imgs:
        event.reply_image_id_list = post_reply_imgs
    elif pre_body_reply_imgs and saw_body:
        event.reply_image_id_list = pre_body_reply_imgs
    if event.node is not None and (event.reply is not None or event.reply_id):
        _dedup_quoted_node_top_images(event, set(post_reply_imgs) | set(pre_body_reply_imgs), image_content_indices)
        preview = format_node_preview(event.node, media_ids=event.node_media_ids or None)
        if not event.reply:
            event.reply = preview
        elif NODE_MARK not in str(event.reply):
            event.reply = f"{NODE_MARK}\n{event.reply}"
    return event


async def count_data(event: Event, trigger: Trigger):
    # on_message 每条消息必触发；计入命令会污染看板 / core信息
    if trigger.type == "message":
        return
    local_val = get_platform_val(event.real_bot_id, event.bot_self_id)
    local_val["command"] += 1
    if event.group_id:
        if event.group_id not in local_val["group"]:
            local_val["group"][event.group_id] = {}

        if trigger.keyword not in local_val["group"][event.group_id]:
            local_val["group"][event.group_id][trigger.keyword] = 1
        else:
            local_val["group"][event.group_id][trigger.keyword] += 1
        local_val["group_count"] = max(local_val["group_count"], len(local_val["group"]))

    if event.user_id:
        if event.user_id not in local_val["user"]:
            local_val["user"][event.user_id] = {}
        if trigger.keyword not in local_val["user"][event.user_id]:
            local_val["user"][event.user_id][trigger.keyword] = 1
        else:
            local_val["user"][event.user_id][trigger.keyword] += 1

        local_val["user_count"] = max(local_val["user_count"], len(local_val["user"]))

    bot_id = event.real_bot_id
    bot_self_id = event.bot_self_id
    if bot_id is not None and bot_self_id is not None:
        if event.group_id:
            mark_command_dirty(bot_id, bot_self_id, DataType.GROUP, event.group_id, trigger.keyword)
        if event.user_id:
            mark_command_dirty(bot_id, bot_self_id, DataType.USER, event.user_id, trigger.keyword)


async def _check_command(
    trigger: Trigger,
    priority: int,
    message: Event,
    valid_event: Dict[Trigger, int],
):
    if trigger.check_command(message):
        valid_event[trigger] = priority
