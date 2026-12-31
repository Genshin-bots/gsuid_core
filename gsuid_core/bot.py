import time
import asyncio
import inspect
from enum import StrEnum
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Tuple,
    Union,
    Literal,
    Mapping,
    Optional,
    Protocol,
    Coroutine,
    runtime_checkable,
)

if TYPE_CHECKING:
    from gsuid_core.message_history import MessageRecord

from fastapi import WebSocket
from msgspec import json as msgjson
from starlette.websockets import WebSocketState

import gsuid_core.i18n as i18n
from gsuid_core.i18n import t
from gsuid_core.logger import logger, trace_collector, bind_trace_context, clear_trace_context
from gsuid_core.models import (
    Event,
    Message,
    MessageSend,
    TaskContext,
    MessageReceive,
    format_node_preview,
    normalize_node_items,
)
from gsuid_core.segment import (
    MessageSegment,
    to_markdown,
    convert_message,
    check_same_buttons,
    has_markdown_templates,
    markdown_to_template_markdown,
)
from gsuid_core.gs_logger import GsLogger
from gsuid_core.global_val import bot_traffic, get_global_val
from gsuid_core.load_template import (
    parse_button,
    custom_buttons,
    button_templates,
)
from gsuid_core.message_models import Button, ButtonType
from gsuid_core.message_history import get_history_manager, register_node_media, node_items_to_history
from gsuid_core.ai_core.outbound import get_outbound_image_label
from gsuid_core.utils.image.image_tools import normalize_image_for_history
from gsuid_core.utils.plugins_config.models import GsIntConfig, GsStrConfig, GsBoolConfig, GsListStrConfig
from gsuid_core.ai_core.command_aside.capture import (
    note_outbound,
    current_command_key,
)
from gsuid_core.utils.plugins_config.gs_config import (
    bm_config,
    sp_config,
)

at_sender_pos: str = sp_config.get_config("AtSenderPos").data

_REPLY_SEGMENT_TYPES: frozenset[str] = frozenset({"reply", "reply_id"})
_DECORATE_META_TYPES: frozenset[str] = frozenset({"group", "image_size"})
_DECORATABLE_SEGMENT_TYPES: frozenset[str] = frozenset({"text", "image", "at", "reply", "reply_id"})


def _sp_bool(key: str) -> bool:
    item: object = sp_config.get_config(key)
    return isinstance(item, GsBoolConfig) and item.data


def _sp_str(key: str, default: str) -> str:
    item: object = sp_config.get_config(key)
    return item.data if isinstance(item, GsStrConfig) else default


def _can_decorate_frame(frame: List[Message]) -> bool:
    body = [seg for seg in frame if seg.type not in _DECORATE_META_TYPES]
    return bool(body) and all(seg.type in _DECORATABLE_SEGMENT_TYPES for seg in body)


def _decorate_reply_frame(
    frame: List[Message],
    *,
    mention_user_id: str,
    quote_msg_id: str,
    mention_pos: str,
) -> None:
    """原地装饰命令回复帧，不修改调用方传入的 Message 对象。"""
    if mention_user_id:
        has_at = any(seg.type == "at" and str(seg.data) == mention_user_id for seg in frame)
        if not has_at:
            if mention_pos == "消息最后":
                frame.append(MessageSegment.at(mention_user_id))
            else:
                at_index = 0
                while at_index < len(frame) and frame[at_index].type in _REPLY_SEGMENT_TYPES:
                    at_index += 1
                frame.insert(at_index, MessageSegment.at(mention_user_id))
                if at_index + 1 < len(frame) and frame[at_index + 1].type == "text":
                    text_seg = frame[at_index + 1]
                    if isinstance(text_seg.data, str) and text_seg.data and not text_seg.data[0].isspace():
                        frame[at_index + 1] = Message("text", "\n" + text_seg.data)

    if quote_msg_id:
        frame.insert(0, Message("reply", quote_msg_id))


def _bm_bool(key: str) -> bool:
    item: object = bm_config.get_config(key)
    return isinstance(item, GsBoolConfig) and item.data


def _bm_int(key: str, default: int) -> int:
    item: object = bm_config.get_config(key)
    return item.data if isinstance(item, GsIntConfig) else default


def _bm_list(key: str) -> List[str]:
    item: object = bm_config.get_config(key)
    return item.data if isinstance(item, GsListStrConfig) else []


def _build_option_buttons(option_list: ButtonType, row_size: int) -> List[List[Button]]:
    rows: List[List[Button]] = []
    flat: List[Button] = []
    for option in option_list:
        if isinstance(option, list):
            rows.append([op if isinstance(op, Button) else Button(op, op, op) for op in option])
        else:
            flat.append(option if isinstance(option, Button) else Button(option, option, option))
    if flat:
        return [flat[i : i + row_size] for i in range(0, len(flat), row_size)]
    return rows


def _flatten_option_data(option_list: ButtonType) -> List[str]:
    options: List[str] = []
    for option in option_list:
        if isinstance(option, list):
            for op in option:
                options.append(op.data if isinstance(op, Button) else op)
        elif isinstance(option, Button):
            options.append(option.data)
        else:
            options.append(option)
    return options


def _replace_button_segment(messages: List[Message], button_msg: Message) -> List[Message]:
    replaced = [m for m in messages if m.type not in ("buttons", "template_buttons")]
    replaced.append(button_msg)
    return replaced


async def _match_template_buttons(
    command: Optional[str],
    buttons: List[List[Button]],
) -> Optional[Message]:
    if command and custom_buttons and command in custom_buttons:
        return custom_buttons[command]
    if not button_templates:
        return None
    fake_buttons = parse_button(buttons)
    for custom_template_id, template_buttons in button_templates.items():
        parsed = parse_button(template_buttons)
        if await check_same_buttons(parsed, fake_buttons):
            return MessageSegment.template_buttons(custom_template_id)
    return None


button_row_num: int = _bm_int("ButtonRow", 2)
ism: List[str] = _bm_list("SendMDPlatform")
isb: List[str] = _bm_list("SendButtonsPlatform")
isc: List[str] = _bm_list("SendTemplatePlatform")
istry: bool = _bm_bool("TryTemplateForQQ")

enable_forward: str = sp_config.get_config("EnableForwardMessage").data
command_semaphore: int = sp_config.get_config("CommandSemaphore").data

enable_buttons_platform = isb
enable_markdown_platform = ism
enable_Template_platform = isc

# recall_message_id 回执等待上限（秒）。仅在 wait_recall=True 时生效；多帧共享同一窗口。
# 响应正常的 adapter 一个 RTT 内即返回，此值只是缺失回执时的兜底超时。
RECALL_WAIT_TIMEOUT: float = 10.0
# 连续 N 次「整次调用一帧都没回执」后，将该连接标记为"不支持回执"，后续 wait_recall=True
# 直接返回空结果不再等待；任意一帧成功回执即清零。避免旧 adapter 反复吃满超时。
RECALL_DISABLE_AFTER_TIMEOUTS: int = 3
# 控制包（禁言/踢人/撤回）等待平台回执的上限（秒），仅 wait_result=True 时生效。
CONTROL_WAIT_TIMEOUT: float = 6.0
# 适配器把平台错误塞在回执 id 位时使用的前缀。
_SEND_ERROR_PREFIX: str = "__send_error__:"


def _normalize_bot_id(bot_id: str) -> str:
    """与 Event.bot_id 同口径：含冒号的 real_bot_id 只取平台前缀。"""
    if ":" in bot_id:
        return bot_id.split(":", 1)[0]
    return bot_id


def _extract_valid_msg_ids(raw: object) -> List[str]:
    """从回执 id 字段提取合法平台消息 ID（跳过空值与 __send_error__ 前缀）。"""
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else [raw]
    valid: List[str] = []
    for item in items:
        if item is None:
            continue
        text = str(item).strip()
        if not text or text.startswith(_SEND_ERROR_PREFIX):
            continue
        valid.append(text)
    return valid


BOT_RETAIN_TIMEOUT: float = 300.0


class BotConnectionState(StrEnum):
    CONNECTED = "connected"
    RETAINED = "retained"
    EXPIRED = "expired"


class RecallCapabilityState(StrEnum):
    PROBING = "probing"
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"


def _truncate_for_log(obj: Any, max_str_len: int = 100) -> Any:
    """
    递归截断对象中的长字符串，用于日志输出。

    - base64:// 开头的字符串显示为 base64://...(长度)
    - 普通字符串超过 max_str_len 时截断
    - bytes 显示为 <bytes: 长度>
    - list/dict 递归处理
    """
    if isinstance(obj, str):
        if obj.startswith("base64://") and len(obj) > 100:
            return f"base64://...({len(obj)} chars)"
        elif obj.startswith("link://") or obj.startswith("file://"):
            return obj
        elif len(obj) > max_str_len:
            return obj[:max_str_len] + f"...({len(obj)} chars)"
        return obj

    if isinstance(obj, (bytes, bytearray)):
        return f"<bytes: {len(obj)} bytes>"

    if isinstance(obj, list):
        return [_truncate_for_log(item, max_str_len) for item in obj]

    if isinstance(obj, dict):
        return {k: _truncate_for_log(v, max_str_len) for k, v in obj.items()}

    # Message 对象特殊处理
    if isinstance(obj, Message):
        return {"type": obj.type, "data": _truncate_for_log(obj.data, max_str_len)}

    return obj


_DIRECT_AT_DEPTH = 8


def _without_direct_at(messages: list[Message], depth: int = 0) -> tuple[list[Message], int]:
    """去掉 at 段。私聊协议不接受 at，嵌在合并转发里的也去掉。"""
    kept: list[Message] = []
    dropped = 0
    for msg in messages:
        if msg.type == "at":
            dropped += 1
            continue
        raw_items = msg.data
        if msg.type != "node" or not isinstance(raw_items, list) or depth >= _DIRECT_AT_DEPTH:
            kept.append(msg)
            continue
        inner: list[Message] = []
        opaque = False
        for item in raw_items:
            if not isinstance(item, Message):
                opaque = True
                break
            inner.append(item)
        if opaque:
            kept.append(msg)
            continue
        cleaned, nested_dropped = _without_direct_at(inner, depth + 1)
        dropped += nested_dropped
        if not cleaned:
            continue
        kept.append(Message(type="node", data=cleaned) if nested_dropped else msg)
    return kept, dropped


def message_list_to_str(messages: list[Message]) -> str:
    """将 Message 列表转为字符串"""
    s: list[str] = []
    for m in messages:
        if m.type == "text":
            s.append(str(m.data))
        elif m.type == "image":
            pass
        elif m.type == "record":
            s.append("[语音]")
        elif m.type == "video":
            s.append("[视频]")
        elif m.type == "file":
            fname = m.data.split("|", 1)[0] if isinstance(m.data, str) else ""
            s.append(f"[文件 {fname}]" if fname else "[文件]")
        elif m.type == "node":
            s.append("[合并转发]")
    return "\n".join(s)


class _Bot:
    def __init__(self, _id: str, ws: Optional[WebSocket] = None):
        self.bot_id = _id
        self.bot = ws
        self.logger = GsLogger(self.bot_id, ws)
        self.queue = asyncio.queues.PriorityQueue()
        self.send_dict = {}
        self.bg_tasks: set[asyncio.Task] = set()
        self.sem = asyncio.Semaphore(command_semaphore)
        self._shutdown_event: Optional[asyncio.Event] = None
        # 独立发送队列：所有 WebSocket 发送操作通过此队列串行化执行
        # 元素恒为待发送协程，标注类型实参以便 clear_send_queue 直接 close()（见 AGENTS.md §1.4）
        self._send_queue: asyncio.queues.Queue[Coroutine[Any, Any, None]] = asyncio.queues.Queue()
        self._send_task: Optional[asyncio.Task] = None
        # 记录断连时间，用于重连时判断是否复用旧实例（避免内存泄漏）
        self._disconnected_at: Optional[float] = None
        # ── recall_message_id 回执机制 ──
        # echo -> Future[Optional[str]]，按连接隔离的等待登记表（逐帧登记）
        self._recall_waiters: Dict[str, asyncio.Future] = {}
        # 控制包（禁言/踢人/撤回）回执等待表：echo -> Future[Optional[str]]
        self._control_waiters: Dict[str, asyncio.Future[Optional[str]]] = {}
        # 连接内单调自增的 echo 计数器（逐帧自增；连接内唯一即足够，比 uuid4 更省）
        self._echo_seq: int = 0
        # 能力探测缓存：None=未知 / True=支持 / False=已确认不支持
        self._supports_recall: Optional[bool] = None
        # 连续「整次调用零回执」计数，达到阈值后将 _supports_recall 置 False
        self._recall_timeout_streak: int = 0
        # echo -> (MessageRecord, session_id)：出站消息记录关联表（回执异步回写平台 msg_id）
        # session_id 取自入库事件，不能依赖回执帧字段（部分适配器回执不带会话目标）
        self._echo_records: Dict[str, Tuple["MessageRecord", str]] = {}

    def get_connection_state(
        self,
        now: Optional[float] = None,
        timeout: float = BOT_RETAIN_TIMEOUT,
    ) -> BotConnectionState:
        """返回当前连接生命周期状态：connected / retained / expired。"""
        if self.bot is not None:
            return BotConnectionState.CONNECTED
        ts = time.time() if now is None else now
        if self._disconnected_at is None or (ts - self._disconnected_at) > timeout:
            return BotConnectionState.EXPIRED
        return BotConnectionState.RETAINED

    @property
    def connection_state(self) -> BotConnectionState:
        return self.get_connection_state()

    @property
    def recall_capability_state(self) -> RecallCapabilityState:
        """返回回执能力三态：probing / supported / unsupported。"""
        if self._supports_recall is True:
            return RecallCapabilityState.SUPPORTED
        if self._supports_recall is False:
            return RecallCapabilityState.UNSUPPORTED
        return RecallCapabilityState.PROBING

    def _register_echo_record(self, echo: str, record: "MessageRecord", session_id: str) -> None:
        if len(self._echo_records) >= 1000:
            for k in list(self._echo_records.keys())[:200]:
                self._echo_records.pop(k, None)
        self._echo_records[echo] = (record, session_id)

    def _session_id_of(self, msg: MessageReceive) -> str:
        """按 Event.session_id 的规则拼会话号，回执里只有消息级字段。"""
        ws_bid = self.bot_id or msg.bot_id or "0"
        bid = _normalize_bot_id(msg.bot_id) if msg.bot_id else "0"
        bself = msg.bot_self_id or "0"
        if msg.user_type == "direct":
            return f"{ws_bid}:{bid}:{bself}:private:{msg.user_id or '0'}"
        return f"{ws_bid}:{bid}:{bself}:group:{msg.group_id or '0'}"

    def _outbound_session_id(
        self,
        bot_id: str,
        bot_self_id: str,
        target_type: str,
        target_id: Optional[str],
    ) -> str:
        ws_bid = self.bot_id or "0"
        bid = _normalize_bot_id(bot_id) if bot_id else "0"
        bself = bot_self_id or "0"
        if target_type == "direct":
            return f"{ws_bid}:{bid}:{bself}:private:{target_id or '0'}"
        return f"{ws_bid}:{bid}:{bself}:group:{target_id or '0'}"

    def cancel_pending_waiters(self) -> None:
        """WS 断连时统一唤醒并清空在途回执等待器，避免调用方空等超时。"""
        for fut in list(self._recall_waiters.values()):
            if not fut.done():
                fut.set_result(None)
        self._recall_waiters.clear()
        for fut in list(self._control_waiters.values()):
            if not fut.done():
                fut.set_result(None)
        self._control_waiters.clear()
        self._echo_records.clear()
        self._recall_timeout_streak = 0

    def _add_bg_task(self, task: asyncio.Task) -> None:
        """将后台任务加入 bg_tasks，并注册完成时自动移除的回调。

        防止 Task 完成后仍被 bg_tasks 强引用，导致 set 持续增长。
        """
        self.bg_tasks.add(task)
        task.add_done_callback(self.bg_tasks.discard)

    def set_shutdown_event(self, event: asyncio.Event):
        """设置 shutdown 事件，用于优雅关闭"""
        self._shutdown_event = event

    async def _send_worker(self):
        """独立的发送 worker，从发送队列中取出消息并串行发送。

        保证同一 Bot 的消息按序发送，避免多个任务同时竞争 WebSocket 发送权限。
        断连时消息放回队列等待重连，不丢失。
        """
        while True:
            try:
                # 从队列中取出发送任务（协程）
                coro = await asyncio.wait_for(self._send_queue.get(), timeout=1.0)
                try:
                    # 发送前检查 WebSocket 是否仍处于 CONNECTED 状态
                    if self.bot is not None and self.bot.application_state == WebSocketState.CONNECTED:
                        await coro
                        self._send_queue.task_done()
                    else:
                        # ws 断了，先 task_done 抵消本次 get，再 put 重新入队
                        logger.warning(t("log.bot.ws_not_connected_pending"))
                        self._send_queue.task_done()
                        await self._send_queue.put(coro)
                        await asyncio.sleep(2.0)
                except Exception as e:
                    logger.exception(t("log.bot.send_task_fail", error=e))
                    self._send_queue.task_done()
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.exception(t("log.bot.send_worker_fail", error=e))

    def clear_send_queue(self) -> int:
        """清空发送队列中所有待发送的任务，返回丢弃的条数。

        在实例确实超时被丢弃时调用，防止旧连接积压的协程被新连接的 worker
        取出执行（闭包中捕获的是旧 ws 对象）。

        被丢弃的协程必须显式 ``close()``：它们从未被 await，直接扔掉会让
        CPython 抛 ``RuntimeWarning: coroutine ... was never awaited``，
        并在真正丢消息时不留任何可查痕迹。
        """
        dropped = 0
        while not self._send_queue.empty():
            try:
                coro = self._send_queue.get_nowait()
                self._send_queue.task_done()
                coro.close()
                dropped += 1
            except asyncio.QueueEmpty:
                break
        if dropped:
            logger.debug(t("log.bot.send_queue_cleared", count=dropped))
        return dropped

    def resolve_recall(self, msg: MessageReceive) -> bool:
        """若 msg 是 recall_message_id 回执则消费它并唤醒对应 future。

        返回 True 表示这是回执控制消息（调用方应跳过正常消息处理）。
        无论 echo 是否命中，只要 type 匹配就返回 True，防止回执误入消息管道。
        """
        content = msg.content
        if not content or len(content) != 1:
            return False
        seg = content[0]
        if seg.type != "recall_message_id":
            return False
        data = seg.data
        if isinstance(data, dict) and "echo" in data and data["echo"] is not None:
            echo_key = str(data["echo"])
            fut = self._recall_waiters.pop(echo_key, None)
            control_fut = self._control_waiters.pop(echo_key, None)
            rec_entry = self._echo_records.pop(echo_key, None)
            _mid = data["id"] if "id" in data else None
            if rec_entry is not None and rec_entry[0].metadata is not None:
                valid_ids = _extract_valid_msg_ids(_mid)
                if valid_ids:
                    rec, rec_sid = rec_entry
                    sid = rec_sid or self._session_id_of(msg)
                    hm = get_history_manager()
                    for idx, valid_id in enumerate(valid_ids):
                        hm.attach_msg_id(rec, valid_id, sid if idx == 0 else None)
            if control_fut is not None and not control_fut.done():
                if _mid is None:
                    control_fut.set_result(None)
                elif isinstance(_mid, list):
                    control_fut.set_result(str(_mid[0]) if _mid else None)
                else:
                    control_fut.set_result(str(_mid))
            elif fut is not None and not fut.done():
                # 消息 ID 统一规范化为 str，多条发送返回的 list 在外层扁平化处理。
                if _mid is None:
                    fut.set_result(None)
                elif isinstance(_mid, list):
                    fut.set_result([str(x) for x in _mid])
                else:
                    fut.set_result(str(_mid))
        return True

    def start_send_worker(self):
        """启动独立的发送 worker。

        应该在 WebSocket 连接建立后调用。
        """
        if self._send_task is None or self._send_task.done():
            self._send_task = asyncio.create_task(self._send_worker())
            logger.debug(t("log.bot.send_worker_started", bot_id=self.bot_id))

    async def _enqueue_send(self, coro: Coroutine[Any, Any, None]) -> None:
        """将发送任务加入发送队列。

        Args:
            coro: 发送协程
        """
        await self._send_queue.put(coro)

    async def target_send(
        self,
        message: Union[Message, List[Message], List[str], str, bytes],
        target_type: Literal["group", "direct", "channel", "sub_channel"],
        target_id: Optional[str],
        bot_id: str,
        bot_self_id: str,
        msg_id: str = "",
        at_sender: bool = False,
        sender_id: Optional[str] = "",
        group_id: Optional[str] = None,
        task_id: str = "",
        task_event: Optional[asyncio.Event] = None,
        extra_metadata: Optional[Mapping[str, object]] = None,
        wait_recall: bool = False,
        quote_msg_id: str = "",
        auto_decorate: bool = False,
    ) -> Optional[List[str]]:
        try:
            # core_command 包初始化会 import SV，SV 再 import Bot。
            from gsuid_core.buildin_plugins.core_command.core_ai_control.state import (
                is_scope_banned,
                get_target_scope_key,
            )

            scope_key = get_target_scope_key(
                ws_bot_id=self.bot_id,
                bot_id=bot_id,
                bot_self_id=bot_self_id,
                target_type=target_type,
                target_id=target_id,
            )
            if scope_key and is_scope_banned(scope_key):
                logger.debug(t("log.bot.scope_muted", scope_key=scope_key))
                return
        except Exception as e:
            logger.debug(t("log.bot.mute_check_fail", error=e))

        # 记录 bot 回复到历史记录
        # 真正的 add_message 挪到转换之后：控制台要看的是最终发出去的那条
        _record: Optional["MessageRecord"] = None
        _record_session_id: str = ""
        _hist_pending: Optional[Tuple[Event, str, Dict[str, Any]]] = None
        try:
            # 确定 group_id 和 user_id；缺 bot_self_id 时从历史活跃会话补齐，避免落幽灵桶
            _hist_bot_id = bot_id
            _hist_bot_self_id = bot_self_id
            if (not _hist_bot_self_id or _hist_bot_self_id == "0") and target_id:
                _res_bid, _res_self = get_history_manager().resolve_session_identity(
                    ws_bot_id=self.bot_id,
                    bot_id=bot_id,
                    target_type=target_type,
                    target_id=target_id,
                )
                if _res_self:
                    _hist_bot_id = _res_bid
                    _hist_bot_self_id = _res_self

            if target_type == "direct":
                _hist_group_id = None
                _hist_user_id = target_id if target_id else _hist_bot_self_id
            else:
                # 群聊场景：优先使用 bot_self_id，回退到 bot_id
                _hist_group_id = target_id
                _hist_user_id = _hist_bot_self_id or _hist_bot_id or self.bot_id

            # 提取消息内容与出站图片句柄（供 WebConsole 回放与 AI read_image 共用）
            content: str = ""
            metadata: Dict[str, object] = {}
            out_images: List[str] = []
            out_image_ids: List[str] = []

            def _track_outbound_image(raw_img: object) -> bool:
                from gsuid_core.utils.resource_manager import RM, _IMG_ID_RE

                if isinstance(raw_img, str):
                    s = raw_img.strip()
                    if _IMG_ID_RE.match(s) and RM.has(
                        s, group_id=str(target_id or "") if target_type != "direct" else ""
                    ):
                        out_image_ids.append(s)
                        out_images.append(f"/api/history/resource/{s}")
                        return True
                payload: bytes | str | None = None
                if isinstance(raw_img, (bytes, bytearray)):
                    payload = bytes(raw_img)
                elif isinstance(raw_img, str) and raw_img.strip():
                    payload = raw_img.strip()
                if payload is None:
                    return False
                rid = RM.register(payload)
                out_image_ids.append(rid)
                norm = normalize_image_for_history(payload, rid)
                if norm:
                    out_images.append(norm)
                return True

            def _serialize_outbound_node(raw_data: object) -> tuple[List[Dict[str, object]], str]:
                flat_node = normalize_node_items(raw_data)
                node_gid = str(target_id or "") if target_type != "direct" else ""
                node_media = register_node_media(flat_node, group_id=node_gid)
                return (
                    node_items_to_history(flat_node, media_ids=node_media),
                    format_node_preview(flat_node, media_ids=node_media or None),
                )

            if isinstance(message, str):
                if message.startswith(("base64://", "link://")):
                    _track_outbound_image(message)
                    content = get_outbound_image_label() or "[图片]"
                    metadata["type"] = "base64_image"
                else:
                    content = message
            elif isinstance(message, bytes):
                _track_outbound_image(message)
                content = get_outbound_image_label() or "[图片]"
                metadata["type"] = "bytes"
            elif isinstance(message, list):
                text_parts: List[str] = []
                image_count = 0
                node_items: List[Dict[str, object]] = []
                for msg in message:
                    if isinstance(msg, Message):
                        if msg.type == "text":
                            text_parts.append(str(msg.data))
                        elif msg.type == "node":
                            hist_items, preview_text = _serialize_outbound_node(msg.data)
                            node_items.extend(hist_items)
                            text_parts.append(preview_text)
                        elif msg.type == "image":
                            image_count += 1
                            if msg.data is not None:
                                _track_outbound_image(msg.data)
                        elif msg.type == "at":
                            text_parts.append(f"@{msg.data}")
                        elif msg.type == "file":
                            fname = msg.data.split("|", 1)[0] if isinstance(msg.data, str) else ""
                            text_parts.append(f"[文件 {fname}]" if fname else "[文件]")
                        else:
                            text_parts.append(f"[{msg.type}]")
                    elif isinstance(msg, (bytes, bytearray)):
                        image_count += 1
                        _track_outbound_image(msg)
                    elif isinstance(msg, str):
                        if msg.startswith(("base64://", "link://")):
                            image_count += 1
                            _track_outbound_image(msg)
                        else:
                            text_parts.append(msg)
                content = " ".join(text_parts)
                if node_items:
                    metadata["node"] = node_items
                if image_count > 0:
                    metadata["image_count"] = image_count
                    label = get_outbound_image_label()
                    if label:
                        content = f"{content} {label}".strip() if content else label
                    elif not content:
                        content = "[图片]"
            elif isinstance(message, Message):
                if message.type == "text":
                    content = str(message.data)
                elif message.type == "node":
                    metadata["node"], content = _serialize_outbound_node(message.data)
                elif message.type == "image":
                    content = get_outbound_image_label() or "[图片]"
                    metadata["type"] = "image"
                    if message.data is not None:
                        _track_outbound_image(message.data)
                elif message.type == "file":
                    fname = message.data.split("|", 1)[0] if isinstance(message.data, str) else ""
                    content = f"[文件 {fname}]" if fname else "[文件]"
                    metadata["type"] = "file"
                else:
                    content = f"[{message.type}]"

            if out_images:
                metadata["images"] = out_images
            if out_image_ids:
                metadata["image_id_list"] = out_image_ids

            # 构造 Event 对象用于记录历史（WS_BOT_ID 即 self.bot_id）
            if content and _hist_user_id:
                from gsuid_core.ai_core.protocol_text import is_silence_marker

                if not is_silence_marker(content):
                    ev = Event(
                        bot_id=_hist_bot_id,
                        bot_self_id=_hist_bot_self_id,
                        user_type=target_type,
                        group_id=_hist_group_id,
                        user_id=_hist_user_id,
                        WS_BOT_ID=self.bot_id,
                    )
                    # 显式 merge：调用方传入的 extra_metadata 覆盖默认推断的 type/image_count
                    if extra_metadata:
                        metadata.update(extra_metadata)
                    digest = metadata.pop("outbound_visual_digest", None)
                    if out_image_ids and isinstance(digest, str) and digest.strip():
                        metadata["visual_digests"] = {rid: digest.strip() for rid in out_image_ids}
                    # history_format -> ai_core.models 顶层 import Bot，不能提到模块顶。
                    from gsuid_core.ai_core.history_format import outbound_history_fields

                    sender = sender_id.strip() if isinstance(sender_id, str) else ""
                    metadata.update(
                        outbound_history_fields(
                            set(metadata),
                            target_type=target_type,
                            sender_id=sender,
                        )
                    )
                    if "speech_channel" in metadata and metadata["speech_channel"] == "command":
                        if "command_key" not in metadata:
                            _cmd_key = current_command_key()
                            if _cmd_key:
                                metadata["command_key"] = _cmd_key
                    _hist_pending = (ev, content, metadata)
        except Exception as e:
            logger.debug(t("log.bot.record_history_fail", error=e))

        _message = await convert_message(
            message,
            bot_id,
            bot_self_id,
        )

        if bot_id in _bm_list("SendMDPlatform"):
            _message = await to_markdown(
                _message,
                None,
                bot_id,
            )

        # 控制台「会话管理」要还原的是**最终发出去的那条**：转换、markdown 之后，
        # 连 text2pic、node 拆帧都算完的形态。所以入库与广播都放在这里。
        if _hist_pending is not None:
            try:
                from gsuid_core.message_history import segments_from_messages

                _hist_ev, _hist_content, _hist_meta = _hist_pending
                # add_message 存的是 event.user_id（提问的人），机器人自己发的那条
                # 得单独记一份身份，控制台才显示得出头像和昵称
                _hist_meta["sender"] = {
                    "user_id": bot_self_id or bot_id,
                    "nickname": bot_self_id or bot_id or "机器人",
                }
                from gsuid_core.ai_core.persona.speaking_ctx import get_speaking_persona

                # 多人格：给 assistant 历史打上「谁在说」，dyadic/回放按人格归因
                _speaking = get_speaking_persona()
                if _speaking:
                    _hist_meta["persona_name"] = _speaking
                _record = get_history_manager().add_message(
                    event=_hist_ev,
                    role="assistant",
                    content=_hist_content,
                    user_name="AI",
                    metadata=_hist_meta,
                    segments=segments_from_messages(_message),
                )
                _record_session_id = _hist_ev.session_id
                if (
                    "speech_channel" in _hist_meta
                    and _hist_meta["speech_channel"] == "plugin_broadcast"
                    and _hist_group_id
                    and out_image_ids
                ):
                    from gsuid_core.ai_core.gate import is_ai_enabled

                    if is_ai_enabled():
                        from gsuid_core.ai_core.memory.ingestion.multimodal import enqueue_read_image_digest

                        for idx, iid in enumerate(out_image_ids):
                            uri = out_images[idx] if idx < len(out_images) else ""
                            enqueue_read_image_digest(
                                session_id=_hist_ev.session_id,
                                group_id=_hist_group_id,
                                speaker_id=str(bot_self_id or bot_id or "AI"),
                                bot_self_id=str(bot_self_id or ""),
                                image_id=iid,
                                image_url=uri,
                            )
            except Exception as e:
                logger.debug(t("log.bot.record_history_fail", error=e))

        _message_result = []
        message_result: List[List[Message]] = []

        split_button = _bm_bool("SplitMDAndButtons")
        _t = []
        for _m in _message:
            if (
                _m.type
                in [
                    "markdown",
                    "template_markdown",
                ]
                and split_button
                and _m.data
                and _m.data.strip()
            ):
                _message_result.append([_m])
            else:
                _t.append(_m)
        _message_result.append(_t)

        for mr in _message_result:
            _temp_mr = []
            for _m in mr:
                if _m.type == "node":
                    if enable_forward == "禁止(不发送任何消息)":
                        continue
                    elif enable_forward == "允许":
                        _temp_mr.append(_m)
                    elif enable_forward == "全部拆成单独消息":
                        for forward_m in _m.data:
                            if forward_m.type != "image_size":
                                message_result.append([forward_m])
                    elif enable_forward == "合并为一条消息":
                        _add = []
                        for index, forward_m in enumerate(_m.data):
                            _add.append(forward_m)
                            if index < len(_m.data) - 1:
                                _add.append(MessageSegment.text("\n"))
                        _temp_mr.extend(_add)

                    elif enable_forward.isdigit():
                        for forward_m in _m.data[: int(enable_forward)]:
                            if forward_m.type != "image_size":
                                message_result.append([forward_m])
                else:
                    _temp_mr.append(_m)
            if _temp_mr:
                message_result.append(_temp_mr)

        # ── 是否启用本次调用的 recall 回执 ──
        # _recall_requested：用户确实请求 + WS 模式（非 HTTP）。决定返回 list 还是 None。
        _recall_requested: bool = wait_recall and task_event is None
        # _use_recall：在请求基础上，还要确有可发送帧 + 该连接未被判定为不支持，才真正登记 future。
        _use_recall: bool = _recall_requested and bool(message_result) and self._supports_recall is not False
        # 是否跟踪 echo 关联以回写出站 msg_id（有历史记录待回写且连接未被判定为不支持）
        _track_echo: bool = (
            (_record is not None or _use_recall) and bool(message_result) and self._supports_recall is not False
        )
        # 按帧登记，保持帧序（用于最终按序收集）
        _recall_echos: List[str] = []
        _recall_futs: List[asyncio.Future] = []

        explicit_at = bool(at_sender and sender_id)
        mention_target = sender_id.strip() if isinstance(sender_id, str) else ""
        quote_id = quote_msg_id.strip() if auto_decorate and target_type == "group" else ""
        auto_mention = (
            auto_decorate
            and target_type == "group"
            and not explicit_at
            and bool(mention_target)
            and _sp_bool("ReplyWithMention")
        )
        auto_quote = (
            bool(quote_id)
            and _sp_bool("ReplyWithQuote")
            and not any(seg.type in _REPLY_SEGMENT_TYPES for frame in message_result for seg in frame)
        )
        need_decorate = auto_mention or auto_quote
        mention_pos = _sp_str("AtSenderPos", at_sender_pos) if (explicit_at or auto_mention) else at_sender_pos
        decorated = False

        try:
            for mr in message_result:
                logger.trace(t("log.bot.about_to_send"), messages=_truncate_for_log(mr))
                if explicit_at and sender_id:
                    if mention_pos == "消息最后":
                        mr.append(MessageSegment.at(sender_id))
                    else:
                        mr.insert(0, MessageSegment.at(sender_id))

                if need_decorate and not decorated and _can_decorate_frame(mr):
                    _decorate_reply_frame(
                        mr,
                        mention_user_id=mention_target if auto_mention else "",
                        quote_msg_id=quote_id if auto_quote else "",
                        mention_pos=mention_pos,
                    )
                    decorated = True

                if group_id:
                    mr.append(Message("group", group_id))

                # QQ 私聊收到 at 段会整包解析失败，合并转发内部的 at 一并去掉
                if target_type == "direct":
                    mr, dropped_at = _without_direct_at(mr)
                    if dropped_at:
                        logger.debug(t("log.bot.drop_direct_at", count=dropped_at))
                    if not any(seg.type != "group" for seg in mr):
                        continue

                # 本帧 echo：每帧各一，发前登记，避免回执先于登记到达的竞态
                _echo: Optional[str] = None
                if _track_echo:
                    self._echo_seq += 1
                    _echo = str(self._echo_seq)
                    if _use_recall:
                        _fut: asyncio.Future = asyncio.get_running_loop().create_future()
                        self._recall_waiters[_echo] = _fut
                        _recall_echos.append(_echo)
                        _recall_futs.append(_fut)
                    if _record is not None:
                        self._register_echo_record(_echo, _record, _record_session_id)

                send = MessageSend(
                    content=mr,
                    bot_id=bot_id,
                    bot_self_id=bot_self_id,
                    target_type=target_type,
                    target_id=target_id,
                    msg_id=msg_id,
                    echo=_echo,
                )

                local_val = await get_global_val(bot_id, bot_self_id)

                local_val["send"] += 1

                logger.info(
                    t(
                        "log.bot.sendmsgto_id_target_type_send",
                        bot_id=bot_id,
                        target_type=target_type,
                        target_id=target_id,
                    )
                )
                body = msgjson.encode(send)
                # 通过发送队列串行化 WebSocket 发送，避免多任务并发写入
                # 闭包不捕获 ws，执行时动态读取 self.bot，重连后自动使用新 ws

                async def _do_send(body: bytes = body):
                    if self.bot is not None:
                        await self.bot.send_bytes(body)
                    else:
                        logger.warning(t("log.bot.ws_not_connected_drop"))

                if task_event:
                    # HTTP 模式：仍走 send_dict
                    self.send_dict[task_id] = send
                    task_event.set()
                else:
                    # WS 模式：无论连没连都入队，worker 会等重连
                    await self._enqueue_send(_do_send())

            # ── 等待回执（所有帧共享一个超时窗口）──
            if not _recall_futs:
                # 没登记任何 future：非 recall 路径、空消息、或连接已 latch 不支持。
                # opt-in 时恒返回 list（此处为空），否则返回 None（与现状逐字节一致）。
                return [] if _recall_requested else None

            _, pending = await asyncio.wait(_recall_futs, timeout=RECALL_WAIT_TIMEOUT)
            for _f in pending:
                _f.cancel()

            # ── 按帧序收集已到达的 id（过滤掉未回执 / 断连唤醒的 None 帧）──
            ids: List[str] = []
            for _f in _recall_futs:
                if _f.done() and not _f.cancelled():
                    _v = _f.result()
                    # 一帧可能回多 id（list，平台把 node 展开为多条消息）；flatten 进扁平结果
                    if isinstance(_v, list):
                        ids.extend(_v)
                    elif _v is not None:
                        ids.append(_v)

            # 能力探测：拿到任意真实 id 才算"支持回执"。断连会 set_result(None)，
            # 不能据此误判为支持——否则 _supports_recall 永远停在 True，无法再 latch 为不支持。
            valid_ids = [mid for mid in ids if mid and not mid.startswith(_SEND_ERROR_PREFIX)]
            if _record is not None and valid_ids and _record.metadata is not None:
                existing_mid = _record.metadata["msg_id"] if "msg_id" in _record.metadata else ""
                if not existing_mid:
                    get_history_manager().attach_msg_id(
                        _record,
                        valid_ids[0],
                        _record_session_id or self._outbound_session_id(bot_id, bot_self_id, target_type, target_id),
                    )
            if ids:
                self._supports_recall = True
                self._recall_timeout_streak = 0
            else:
                self._recall_timeout_streak += 1
                if self._supports_recall is None and self._recall_timeout_streak >= RECALL_DISABLE_AFTER_TIMEOUTS:
                    self._supports_recall = False
                    logger.debug(
                        t(
                            "log.bot.recall_disabled",
                            bot_id=self.bot_id,
                            streak=self._recall_timeout_streak,
                        )
                    )
            return ids
        finally:
            # 任何路径都清掉本次登记项，杜绝泄漏
            for _e in _recall_echos:
                self._recall_waiters.pop(_e, None)

    def _register_control(self) -> Tuple[str, asyncio.Future[Optional[str]]]:
        self._echo_seq += 1
        echo = str(self._echo_seq)
        fut: asyncio.Future[Optional[str]] = asyncio.get_running_loop().create_future()
        self._control_waiters[echo] = fut
        return echo, fut

    async def _wait_controls(
        self,
        pairs: List[Tuple[str, asyncio.Future[Optional[str]]]],
    ) -> Optional[str]:
        """等待控制包回执：空串=成功、非空=失败原因、None=未收到回执（结果未知）。"""
        if not pairs:
            return None
        futs = [fut for _, fut in pairs]
        try:
            done, pending = await asyncio.wait(futs, timeout=CONTROL_WAIT_TIMEOUT)
            for fut in pending:
                fut.cancel()
            # 优先透出已收到的明确平台错误，避免被同批其他帧超时掩盖
            unknown = bool(pending)
            for fut in futs:
                if fut not in done or fut.cancelled():
                    continue
                result = fut.result()
                if result is None:
                    unknown = True
                elif result.startswith(_SEND_ERROR_PREFIX):
                    return result[len(_SEND_ERROR_PREFIX) :] or t("log.bot.control_failed_default")
            return None if unknown else ""
        finally:
            for echo, _ in pairs:
                self._control_waiters.pop(echo, None)

    def _is_ws_connected(self) -> bool:
        return self.bot is not None and self.bot.application_state == WebSocketState.CONNECTED

    async def _send_control(
        self,
        msg_type: str,
        data: Dict[str, object],
        target_type: Literal["group", "direct", "channel", "sub_channel"],
        target_id: Optional[str],
        bot_id: str,
        bot_self_id: str,
        echo: Optional[str] = None,
        deadline: Optional[float] = None,
    ) -> bool:
        """控制包与普通消息共用发送队列；带 deadline 时断连即拒发、超时不补发。"""
        if deadline is not None and not self._is_ws_connected():
            logger.warning(t("log.bot.ws_not_connected_drop"))
            return False
        send = MessageSend(
            content=[Message(type=msg_type, data=data)],
            bot_id=bot_id,
            bot_self_id=bot_self_id,
            target_type=target_type,
            target_id=target_id,
            echo=echo,
        )
        body = msgjson.encode(send)

        async def _do_send(body: bytes = body, send_deadline: Optional[float] = deadline):
            if send_deadline is not None and time.monotonic() > send_deadline:
                logger.warning(t("log.bot.control_expired_drop", msg_type=msg_type))
                return
            if self.bot is not None:
                await self.bot.send_bytes(body)
            else:
                logger.warning(t("log.bot.ws_not_connected_drop"))

        await self._enqueue_send(_do_send())
        return True

    async def _dispatch_single_control(
        self,
        msg_type: str,
        data: Dict[str, object],
        target_type: Literal["group", "direct", "channel", "sub_channel"],
        target_id: Optional[str],
        bot_id: str,
        bot_self_id: str,
        wait_result: bool,
    ) -> Optional[str]:
        echo: Optional[str] = None
        fut: Optional[asyncio.Future[Optional[str]]] = None
        deadline: Optional[float] = None
        if wait_result:
            echo, fut = self._register_control()
            deadline = time.monotonic() + CONTROL_WAIT_TIMEOUT
        enqueued = await self._send_control(
            msg_type,
            data,
            target_type,
            target_id,
            bot_id,
            bot_self_id,
            echo,
            deadline=deadline,
        )
        if not enqueued:
            if echo is not None:
                self._control_waiters.pop(echo, None)
            return t("log.bot.control_ws_disconnected") if wait_result else None
        if wait_result and echo is not None and fut is not None:
            return await self._wait_controls([(echo, fut)])
        return None

    async def ban(
        self,
        user_id: Union[str, int],
        group_id: Union[str, int],
        duration: Union[int, str],
        target_type: Literal["group", "direct", "channel", "sub_channel"],
        target_id: Optional[str],
        bot_id: str,
        bot_self_id: str,
        wait_result: bool = False,
    ) -> Optional[str]:
        """请求 adapter 在群聊中禁言指定用户。

        content 为单个 Message(type="excute_ban_user",
        data={"user_id": str, "group_id": str, "duration": int|str})。
        duration 原样下发给适配器校验；与普通消息共用发送队列，保证与在途消息的相对顺序。
        ``wait_result=True`` 时等待平台回执：空串=成功、非空=失败原因、``None``=未收到回执。
        """
        logger.info(
            t(
                "log.bot.banuserto_id_target_type",
                bot_id=bot_id,
                target_type=target_type,
                target_id=target_id,
                group_id=group_id,
                user_id=user_id,
                duration=duration,
            )
        )
        return await self._dispatch_single_control(
            "excute_ban_user",
            {"user_id": str(user_id), "group_id": str(group_id), "duration": duration},
            target_type,
            target_id,
            bot_id,
            bot_self_id,
            wait_result,
        )

    async def kick(
        self,
        user_id: Union[str, int],
        group_id: Union[str, int],
        target_type: Literal["group", "direct", "channel", "sub_channel"],
        target_id: Optional[str],
        bot_id: str,
        bot_self_id: str,
        wait_result: bool = False,
    ) -> Optional[str]:
        """请求 adapter 将指定用户踢出群聊。

        content 为单个 Message(type="excute_kick_user",
        data={"user_id": str, "group_id": str})，与普通消息共用发送队列，
        保证与在途消息的相对顺序。``wait_result`` 语义同 ``ban``。
        """
        logger.info(
            t(
                "log.bot.kickuser_to",
                bot_id=bot_id,
                target_type=target_type,
                target_id=target_id,
                group_id=group_id,
                user_id=user_id,
            )
        )
        return await self._dispatch_single_control(
            "excute_kick_user",
            {"user_id": str(user_id), "group_id": str(group_id)},
            target_type,
            target_id,
            bot_id,
            bot_self_id,
            wait_result,
        )

    async def unsend(
        self,
        message_id: Union[str, int, List[Union[str, int]]],
        target_type: Literal["group", "direct", "channel", "sub_channel"],
        target_id: Optional[str],
        bot_id: str,
        bot_self_id: str,
        wait_result: bool = False,
    ) -> Optional[str]:
        """请求 adapter 撤回已发出的消息。

        每个 id 单独成包：content 为单个 Message(type="excute_delete_message",
        data={"message_id": "<id>"})。
        id 在 core 侧 str() 归一；与普通消息共用发送队列，保证与在途消息的相对顺序。
        ``wait_result`` 语义同 ``ban``（多 id 时全部回执成功才算成功）。
        """
        mids = message_id if isinstance(message_id, list) else [message_id]
        if not mids:
            return None
        deadline: Optional[float] = time.monotonic() + CONTROL_WAIT_TIMEOUT if wait_result else None
        pairs: List[Tuple[str, asyncio.Future[Optional[str]]]] = []
        for mid in mids:
            echo: Optional[str] = None
            fut: Optional[asyncio.Future[Optional[str]]] = None
            if wait_result:
                echo, fut = self._register_control()
            logger.info(t("log.bot.recall_to", bot_id=bot_id, target_type=target_type, target_id=target_id, mid=mid))
            enqueued = await self._send_control(
                "excute_delete_message",
                {"message_id": str(mid)},
                target_type,
                target_id,
                bot_id,
                bot_self_id,
                echo,
                deadline=deadline,
            )
            if not enqueued:
                if echo is not None:
                    self._control_waiters.pop(echo, None)
                for prev_echo, _ in pairs:
                    self._control_waiters.pop(prev_echo, None)
                return t("log.bot.control_ws_disconnected") if wait_result else None
            if echo is not None and fut is not None:
                pairs.append((echo, fut))
        if pairs:
            return await self._wait_controls(pairs)
        return None

    async def wait_task(
        self,
        task_id: str,
        task_event: asyncio.Event,
    ) -> Optional[MessageSend]:
        await asyncio.wait_for(task_event.wait(), timeout=20)
        result = self.send_dict[task_id]
        del self.send_dict[task_id]
        return result

    async def _safe_run(self, ctx: TaskContext):
        start_exec_time = time.perf_counter()
        wait_time = start_exec_time - ctx.create_time

        if wait_time > 5.0:
            logger.warning(t("log.bot.queue_wait", name=ctx.name, wait_time=wait_time))

        # ── 启动追踪并绑定上下文 ──
        trace_ctx = getattr(ctx, "trace_context", None)
        if trace_ctx is not None:
            trace_collector.start_trace(trace_ctx)
            bind_trace_context(trace_ctx)

        try:
            bot_traffic["req"] += 1
            bot_traffic["max_qps"] = max(bot_traffic["max_qps"], bot_traffic["req"])
            func_name = getattr(ctx, "name")
            logger.trace(t("log.bot.exec_start", func_name=func_name))
            await ctx.coro
        except Exception:
            logger.exception(t("log.bot.exec_fail", func_name=func_name))
        finally:
            # ── 清除追踪上下文并完成追踪 ──
            if trace_ctx is not None:
                clear_trace_context()
                trace_collector.finalize_trace(trace_ctx.trace_id)

            end_time = time.perf_counter()
            run_duration = end_time - start_exec_time
            total_duration = end_time - ctx.create_time

            bot_traffic["total_count"] += 1
            bot_traffic["total_time"] += total_duration
            bot_traffic["max_runtime"] = max(bot_traffic["max_runtime"], run_duration)
            bot_traffic["max_wait_time"] = max(bot_traffic["max_wait_time"], wait_time)
            bot_traffic["max_time"] = max(bot_traffic["max_time"], total_duration)
            bot_traffic["max_runtime_func"] = func_name

            bot_traffic["req"] -= 1
            self.sem.release()
            self.queue.task_done()

    async def _process(self, shutdown_event: Optional[asyncio.Event] = None):
        """处理队列中的任务，支持通过 shutdown_event 优雅关闭"""
        while True:
            # 如果提供了 shutdown_event，检查是否已设置
            if shutdown_event is not None and shutdown_event.is_set():
                break
            try:
                # 使用 wait_for 添加超时，以便定期检查 shutdown_event
                ctx: TaskContext = await asyncio.wait_for(self.queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            await self.sem.acquire()
            asyncio.create_task(self._safe_run(ctx))


@runtime_checkable
class SessionWaiterProtocol(Protocol):
    """宿主多步会话等待器协议（供本地 Bot 与跨进程 _RemoteWaiterSlot 共用）。"""

    bot_id: str
    session_id: str
    receive_tag: bool
    mutiply_tag: bool
    resp: List[Event]
    mutiply_resp: List[Event]

    def set_event(self) -> None: ...
    def set_mutiply_event(self) -> None: ...


class Bot:
    instances: Dict[str, Union["Bot", SessionWaiterProtocol]] = {}
    mutiply_instances: Dict[str, Union["Bot", SessionWaiterProtocol]] = {}
    mutiply_map: Dict[str, str] = {}

    def __init__(self, bot: _Bot, ev: Event, *, is_command: bool = False):
        self.uid = ev.user_id if ev.user_id else "0"
        if ev.user_type != "direct":
            self.temp_gid = ev.group_id if ev.group_id else "0"
        else:
            self.temp_gid = self.uid

        self.bid = ev.bot_id if ev.bot_id else "0"
        self.session_id = f"{self.bid}%%%{self.temp_gid}%%%{self.uid}"

        self.bot = bot
        self.ev = ev
        self.bot_id = ev.bot_id
        self.bot_self_id = ev.bot_self_id
        self._is_command: bool = is_command
        self.resp: List[Event] = []
        self.receive_tag = False
        self.mutiply_tag = False
        self.mutiply_resp: List[Event] = []
        self.event: asyncio.Event = asyncio.Event()
        self.mutiply_event: asyncio.Event = asyncio.Event()
        # 当前用户语言缓存（懒解析，一次事件内复用），见 get_lang()
        self._lang: Optional[str] = None

    @property
    def logger(self) -> GsLogger:
        # 重连会新建 GsLogger。每次读取 _Bot.logger，避免留着旧对象。
        return self.bot.logger

    def reset_text_stream(self) -> None:
        """出站流式：新模型请求前清对齐缓冲。默认无缓冲。"""
        return

    def enqueue_text_delta(self, piece: str) -> None:
        """出站流式：可见文本增量。默认丢弃，等完整 TextPart。"""
        return

    async def flush_text_delta(self) -> None:
        """出站流式：把合批残余推出去。默认无操作。"""
        return

    def take_unsent_suffix(self, text: str) -> str | None:
        """闸门通过后：None=已全部出站；否则未出站后缀或全文。默认返回全文。"""
        return text

    def discard_streamed_preview(self, text: str = "") -> None:
        """闸门拒绝：丢掉已推预览的对齐缓冲。默认无缓冲。"""
        return

    async def commit_streamed_history(
        self,
        text: str,
        extra_metadata: Optional[Mapping[str, object]] = None,
    ) -> None:
        """增量已出站：只记 history，不再 send。默认无操作。"""
        return

    async def get_lang(self) -> str:
        """当前用户语言：用户自定义 > 全局 LANGUAGE；结果缓存到本 Bot 实例。"""
        if self._lang is None:
            # database.models 顶层 import Bot，提到模块顶会成环。
            from gsuid_core.utils.database.models import CoreUser

            self._lang = await CoreUser.get_user_lang(self.ev.user_id)
        return self._lang

    async def t(self, key: str, /, **params: Any) -> str:
        """按当前用户语言翻译「发给用户看」的文案（用户自定义 > 全局 LANGUAGE）。"""
        return i18n.t(key, lang=await self.get_lang(), **params)

    @classmethod
    def get_instances(cls):
        return cls.instances

    @classmethod
    def get_mutiply_instances(cls):
        return cls.mutiply_instances

    @classmethod
    def get_mutiply_map(cls):
        return cls.mutiply_map

    def release_single_waiter(self) -> None:
        """释放本实例登记的单轮等待器，不误伤同会话其他实例。"""
        self.receive_tag = False
        if self.session_id in self.instances and self.instances[self.session_id] is self:
            self.instances.pop(self.session_id, None)

    def release_mutiply_waiter(self) -> None:
        """释放本实例登记的多轮等待器及群映射，不误伤同群或同会话其他实例。"""
        self.mutiply_tag = False
        self.mutiply_resp.clear()
        if self.session_id in self.mutiply_instances and self.mutiply_instances[self.session_id] is self:
            self.mutiply_instances.pop(self.session_id, None)
            if self.temp_gid in self.mutiply_map and self.mutiply_map[self.temp_gid] == self.session_id:
                self.mutiply_map.pop(self.temp_gid, None)

    def release_waiters(self) -> None:
        """释放本实例登记的所有交互等待器（单轮与多轮）。"""
        self.release_single_waiter()
        self.release_mutiply_waiter()

    async def wait_for_key(self, timeout: float) -> Optional[Event]:
        try:
            await asyncio.wait_for(self.event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(t("log.bot.wait_reply_timeout", event=self.event, timeout=timeout))
            return None

        self.receive_tag = False
        if self.resp:
            reply = self.resp[-1]
            self.resp.clear()
            self.event = asyncio.Event()
            self.ev = reply
            return reply

    def set_event(self):
        self.event.set()

    def set_mutiply_event(self):
        self.mutiply_event.set()

    async def receive_mutiply_resp(
        self,
        reply: Optional[Union[Message, List[Message], List[str], str, bytes]] = None,
        option_list: Optional[ButtonType] = None,
        unsuported_platform: bool = False,
        timeout: float = 60,
        sep: str = "\n",
        command_tips: str = "请输入以下命令之一:",
        command_start_text: str = "",
    ):
        return await self.receive_resp(
            reply,
            option_list,
            unsuported_platform,
            True,
            True,
            timeout,
            sep=sep,
            command_tips=command_tips,
            command_start_text=command_start_text,
        )

    async def send_option(
        self,
        reply: Optional[Union[Message, List[Message], List[str], str, bytes]] = None,
        option_list: Optional[ButtonType] = None,
        unsuported_platform: bool = False,
        sep: str = "\n",
        command_tips: str = "请输入以下命令之一:",
        command_start_text: str = "",
        at_sender: bool = False,
    ):
        return await self.receive_resp(
            reply,
            option_list,
            unsuported_platform,
            False,
            False,
            sep=sep,
            command_tips=command_tips,
            command_start_text=command_start_text,
            at_sender=at_sender,
        )

    async def receive_resp(
        self,
        reply: Optional[Union[Message, List[Message], List[str], str, bytes]] = None,
        option_list: Optional[ButtonType] = None,
        unsuported_platform: bool = False,
        is_mutiply: bool = False,
        is_recive: bool = True,
        timeout: float = 60,
        sep: str = "\n",
        command_tips: str = "请输入以下命令之一:",
        command_start_text: str = "",
        at_sender: bool = False,
    ) -> Optional[Event]:
        if option_list:
            if reply is None:
                reply = f"请在{timeout}秒内做出选择..."

            _reply = await convert_message(
                reply,
                self.bot_id,
                self.bot_self_id,
            )
            success = False

            platform_id = self.ev.real_bot_id
            in_btn = platform_id in _bm_list("SendButtonsPlatform")
            in_md = platform_id in _bm_list("SendMDPlatform")
            in_tpl = _bm_bool("TryTemplateForQQ") and platform_id in _bm_list("SendTemplatePlatform")

            if in_btn or in_tpl:
                row_size = max(1, _bm_int("ButtonRow", 2))
                _buttons = _build_option_buttons(option_list, row_size)
                has_md_tpl = in_tpl and has_markdown_templates(self.bot_self_id)
                matched_tpl_btn = await _match_template_buttons(self.ev.command, _buttons) if in_tpl else None
                try_tpl = in_tpl and (matched_tpl_btn is not None or (has_md_tpl and in_btn))
                md = await to_markdown(_reply, _buttons, self.bot_id) if (in_md or try_tpl) else []

                # 已配置模板时优先匹配模板，避免默认启用原生 MD/按钮架空已有模板
                if try_tpl:
                    tpl_md = await markdown_to_template_markdown(md, self.bot_self_id) if has_md_tpl else list(md)
                    md_matched = any(m.type == "template_markdown" for m in tpl_md)
                    if matched_tpl_btn is not None:
                        await self.send(_replace_button_segment(tpl_md, matched_tpl_btn), at_sender)
                        success = True
                    elif md_matched and in_btn:
                        await self.send(tpl_md, at_sender)
                        success = True

                if not success and in_md:
                    await self.send(md, at_sender)
                    success = True

                if not success and in_btn:
                    _reply.append(MessageSegment.buttons(_buttons))
                    await self.send(_reply, at_sender)
                    success = True

            if not success and unsuported_platform:
                _options = _flatten_option_data(option_list)
                _reply.append(
                    MessageSegment.text(
                        f"\n{command_tips}\n" + sep.join([f"{command_start_text}{op}" for op in _options])
                    )
                )
                await self.send(_reply, at_sender)
                success = True

            if not success:
                await self.send(_reply, at_sender)

        elif reply:
            await self.send(reply, at_sender)

        if is_mutiply:
            # 标注uuid
            self.mutiply_tag = True
            if self.session_id not in self.mutiply_instances:
                self.mutiply_instances[self.session_id] = self
                # 标注临时群ID
                # 如果消息类型为群则为群号, 如消息类型为私聊则为QQ号
                if self.temp_gid not in self.mutiply_map:
                    self.mutiply_map[self.temp_gid] = self.session_id

                self.mutiply_event = asyncio.Event()

            while self.mutiply_resp == []:
                await asyncio.wait_for(self.mutiply_event.wait(), timeout)

            self.mutiply_event = asyncio.Event()
            return self.mutiply_resp.pop(0)
        elif is_recive:
            self.receive_tag = True
            self.instances[self.session_id] = self
            self.event = asyncio.Event()
            try:
                result = await self.wait_for_key(timeout)
            finally:
                # 无论正常返回还是超时异常，都仅清理自己登记的单轮交互引用
                self.release_single_waiter()
            return result

    def _should_auto_decorate(self, extra_metadata: Optional[Mapping[str, object]]) -> bool:
        """仅在命令触发器回复通道启用自动 @ / 引用，排除主动播报与非命令通道。"""
        if not self._is_command:
            return False
        if extra_metadata is None:
            return True
        if "proactive" in extra_metadata and extra_metadata["proactive"] is True:
            return False
        if "speech_channel" in extra_metadata and extra_metadata["speech_channel"] != "command":
            return False
        return True

    async def send(
        self,
        message: Union[Message, List[Message], str, bytes, List[str]],
        at_sender: bool = False,
        extra_metadata: Optional[Mapping[str, object]] = None,
        wait_recall: bool = False,
    ) -> Optional[List[str]]:
        note_outbound(message)
        auto_decorate = self._should_auto_decorate(extra_metadata)
        return await self.bot.target_send(
            message,
            self.ev.user_type,
            (self.ev.user_id if self.ev.user_type == "direct" else self.ev.group_id),
            self.ev.real_bot_id,
            self.bot_self_id,
            self.ev.msg_id,
            at_sender,
            self.ev.user_id,
            self.ev.group_id,
            self.ev.task_id,
            self.ev.task_event,
            extra_metadata=extra_metadata,
            wait_recall=wait_recall,
            quote_msg_id=self.ev.msg_id if auto_decorate else "",
            auto_decorate=auto_decorate,
        )

    async def ban(
        self,
        user_id: Union[str, int],
        group_id: Union[str, int],
        duration: Union[int, str],
        target_type: Optional[Literal["group", "direct", "channel", "sub_channel"]] = None,
        target_id: Optional[str] = None,
        wait_result: bool = False,
    ) -> Optional[str]:
        """请求 adapter 在群聊中禁言指定用户。

        :param user_id: 被禁言的用户 id。
        :param group_id: 禁言发生的群 id。
        :param duration: 禁言时长（秒），int 或纯数字字符串。
        :param target_type: 会话类型；缺省为当前事件所在会话。
        :param target_id: 会话 id；仅在显式传入 ``target_type`` 时使用。
        :param wait_result: 是否等待平台回执；为 True 时返回空串（成功）、
            非空错误文案（失败）或 ``None``（未收到回执，结果未知）。
        """
        if self.ev.task_event is not None:
            logger.debug(t("log.bot.ban_http_unsupported"))
            return None
        if target_type is None:
            target_type = self.ev.user_type
        return await self.bot.ban(
            user_id,
            group_id,
            duration,
            target_type,
            target_id if target_id is not None else str(group_id),
            self.ev.real_bot_id,
            self.bot_self_id,
            wait_result=wait_result,
        )

    async def kick(
        self,
        user_id: Union[str, int],
        group_id: Union[str, int],
        target_type: Optional[Literal["group", "direct", "channel", "sub_channel"]] = None,
        target_id: Optional[str] = None,
        wait_result: bool = False,
    ) -> Optional[str]:
        """请求 adapter 将指定用户踢出群聊。

        :param user_id: 被踢出的用户 id。
        :param group_id: 踢人发生的群 id。
        :param target_type: 会话类型；缺省为当前事件所在会话。
        :param target_id: 会话 id；仅在显式传入 ``target_type`` 时使用。
        :param wait_result: 同 ``ban``，等待平台回执并返回结果。
        """
        if self.ev.task_event is not None:
            logger.debug(t("log.bot.kick_http_unsupported"))
            return None
        if target_type is None:
            target_type = self.ev.user_type
        return await self.bot.kick(
            user_id,
            group_id,
            target_type,
            target_id if target_id is not None else str(group_id),
            self.ev.real_bot_id,
            self.bot_self_id,
            wait_result=wait_result,
        )

    async def unsend(
        self,
        message_id: Union[str, int, List[Union[str, int]], None],
        target_type: Optional[Literal["group", "direct", "channel", "sub_channel"]] = None,
        target_id: Optional[str] = None,
        wait_result: bool = False,
    ) -> Optional[str]:
        """撤回 bot 已发出的消息。

        :param message_id: 出站消息 id（或 id 列表），即 ``send(..., wait_recall=True)``
            的返回值；传 ``None`` / 空列表时静默忽略，可直接透传 ``wait_recall`` 的结果。
        :param target_type: 消息所在会话类型；缺省为当前事件所在会话。
            撤回 ``target_send`` 发往其他会话的消息时需连同 ``target_id`` 一起显式传入。
        :param target_id: 消息所在会话 id；仅在显式传入 ``target_type`` 时使用。
        :param wait_result: 同 ``ban``，等待平台回执并返回结果。
        """
        if message_id is None:
            return None
        if self.ev.task_event is not None:
            # HTTP 模式（/api/send_msg）无 adapter WS 连接，撤回请求无处投递
            logger.debug(t("log.bot.unsend_http_unsupported"))
            return None
        if target_type is None:
            target_type = self.ev.user_type
            target_id = self.ev.user_id if self.ev.user_type == "direct" else self.ev.group_id
        return await self.bot.unsend(
            message_id,
            target_type,
            target_id,
            self.ev.real_bot_id,
            self.bot_self_id,
            wait_result=wait_result,
        )

    async def target_send(
        self,
        message: Union[Message, List[Message], str, bytes, List[str]],
        target_type: Literal["group", "direct", "channel", "sub_channel"],
        target_id: Optional[str],
        at_sender: bool = False,
        sender_id: str = "",
        send_source_group: Optional[str] = None,
        wait_recall: bool = False,
    ) -> Optional[List[str]]:
        note_outbound(message)
        return await self.bot.target_send(
            message,
            target_type,
            target_id,
            self.ev.real_bot_id,
            self.ev.bot_self_id,
            self.ev.msg_id,
            at_sender,
            sender_id,
            send_source_group,
            wait_recall=wait_recall,
        )


def call_bot():
    frame = inspect.currentframe()

    while frame:
        args, _, _, values = inspect.getargvalues(frame)
        for arg in args:
            value = values[arg]
            if isinstance(value, Bot):
                return value
        frame = frame.f_back

    raise ValueError(t("[GsCore] 当前Session中未找到可用Bot实例..."))
