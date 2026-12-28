"""通用消息历史管理器：按群聊/私聊维护最近 12 小时滚动消息记录（与 AI 开关解耦）。"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any, Dict, List, Tuple, Literal, Mapping, Optional, Sequence
from itertools import islice
from threading import Lock
from collections import deque
from dataclasses import field, replace, dataclass

from gsuid_core.models import NODE_MAX_MEDIA, Event, Message
from gsuid_core.message_history.link import EventLink, current_outbound

if TYPE_CHECKING:
    from gsuid_core.bot import _Bot


_NODE_FALLBACK_LABELS: Dict[str, str] = {"image": "[图片]", "record": "[语音]", "video": "[视频]"}


def _matches_rm_handle(msg_type: str, value: str) -> bool:
    from gsuid_core.utils.resource_manager import _AUD_ID_RE, _IMG_ID_RE, _VID_ID_RE

    if msg_type == "image":
        return bool(_IMG_ID_RE.match(value))
    if msg_type == "video":
        return bool(_VID_ID_RE.match(value))
    if msg_type == "record":
        return bool(_AUD_ID_RE.match(value))
    return False


def register_node_media(
    items: Sequence[Message],
    *,
    max_items: int = NODE_MAX_MEDIA,
    group_id: str = "",
) -> Dict[int, str]:
    """将展平后的 node 媒体子项登记到 RM，返回 {子项索引: resource_id}。"""
    from gsuid_core.utils.resource_manager import RM

    registered: Dict[int, str] = {}
    count = 0
    for idx, item in enumerate(items):
        if count >= max_items:
            break
        msg_type = item.type or ""
        if msg_type not in _NODE_FALLBACK_LABELS:
            continue
        data = item.data
        payload: str | bytes
        if isinstance(data, str):
            stripped = data.strip()
            if not stripped:
                continue
            if _matches_rm_handle(msg_type, stripped):
                # 复用已存在的 RM 句柄；若句柄已过期则跳过，绝不把 ID 字符串二次包装成坏句柄
                if RM.has(stripped, group_id=group_id if msg_type == "image" else ""):
                    registered[idx] = stripped
                    count += 1
                continue
            payload = stripped
        elif isinstance(data, bytes):
            if not data:
                continue
            payload = data
        else:
            continue
        if msg_type == "image":
            registered[idx] = RM.register(payload)
            count += 1
        elif msg_type == "video":
            registered[idx] = RM.register_video(payload)
            count += 1
        elif msg_type == "record":
            registered[idx] = RM.register_audio(payload)
            count += 1
    return registered


def _find_node_resource(meta: Mapping[str, object], resource_id: str) -> tuple[bool, Optional[str]]:
    node_list = meta["node"] if "node" in meta else None
    if not isinstance(node_list, list):
        return False, None
    for node_item in node_list:
        if isinstance(node_item, dict) and "resource_id" in node_item and node_item["resource_id"] == resource_id:
            cand = node_item["data"] if "data" in node_item else None
            url = cand if isinstance(cand, str) and cand.startswith(("http://", "https://")) else None
            return True, url
    return False, None


def node_items_to_history(
    items: List[Message],
    *,
    register_media: bool = True,
    media_ids: Optional[Dict[int, str]] = None,
) -> List[Dict[str, object]]:
    """node 子项序列化为可 JSON 化的 [{type, data, resource_id?}]，供 metadata 存回放。

    优先保留 http(s) 直链与本地路径；已登记 RM 的媒体同时落 resource_id 供 AI 与回查复用。
    """
    from gsuid_core.utils.image.image_tools import normalize_image_for_history

    resolved_ids = media_ids if media_ids is not None else (register_node_media(items) if register_media else {})
    result: List[Dict[str, object]] = []
    for idx, item in enumerate(items):
        msg_type = item.type or "unknown"
        data = item.data
        if msg_type in _NODE_FALLBACK_LABELS:
            raw = data.strip().removeprefix("link://") if isinstance(data, str) else ""
            rid = resolved_ids[idx] if idx in resolved_ids else ""
            url = normalize_image_for_history(raw)
            entry: Dict[str, object]
            if url:
                entry = {"type": msg_type, "data": url}
            elif (
                msg_type == "image"
                and raw
                and not raw.startswith(("base64://", "data:"))
                and not _matches_rm_handle(msg_type, raw)
            ):
                entry = {"type": "image", "data": raw}
            elif rid:
                entry = {"type": msg_type, "data": f"/api/history/resource/{rid}"}
            else:
                entry = {"type": "text", "data": _NODE_FALLBACK_LABELS[msg_type]}
            if rid:
                entry["resource_id"] = rid
            result.append(entry)
        elif msg_type == "node":
            # normalize_node_items 已把内层 node 展开，残留的只剩超深占位
            continue
        else:
            result.append({"type": msg_type, "data": "" if data is None else str(data)})
    return result


def _estimate_tokens(text: str) -> int:
    """按字符比例快速估算文本 Token 数量（无需 tiktoken）。"""
    if not text:
        return 0

    # 统计中文字符数
    chinese_chars = len(re.findall(r"[一-鿿㐀-䶿]", text))
    # 统计英文单词数（连续的字母数字序列）
    english_words = len(re.findall(r"[a-zA-Z]+", text))
    # 其他字符（标点、数字、空格等）
    other_chars = len(text) - chinese_chars - sum(len(w) for w in re.findall(r"[a-zA-Z]+", text))

    # 估算：中文字符 * 2 + 英文单词 * 1.3 + 其他字符 * 0.5
    estimated = int(chinese_chars * 2 + english_words * 1.3 + other_chars * 0.5)
    return max(estimated, 1)  # 至少 1 token


@dataclass
class MessageRecord:
    """单条消息记录"""

    role: Literal["user", "assistant", "system"]
    content: str
    user_id: str  # 发送者用户ID
    user_name: Optional[str] = None  # 发送者昵称
    user_avatar: Optional[str] = None  # 发送者头像URL
    timestamp: float = field(default_factory=time.time)
    metadata: Dict[str, Any] = field(default_factory=dict)
    link: Optional[EventLink] = None  # 会话内序号与引用/@边，skip_ai_history 不分配

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式"""
        return {
            "role": self.role,
            "content": self.content,
            "user_id": self.user_id,
            "user_name": self.user_name,
            "user_avatar": self.user_avatar,
            "timestamp": self.timestamp,
            "metadata": self.metadata,
            "link": self.link.to_dict() if self.link is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> MessageRecord:
        """从字典创建实例"""
        link_raw: object = data["link"] if "link" in data else None
        link = EventLink.from_dict(link_raw) if isinstance(link_raw, dict) else None
        return cls(
            role=data["role"],
            content=data["content"],
            user_id=data.get("user_id", ""),
            user_name=data.get("user_name"),
            user_avatar=data.get("user_avatar"),
            timestamp=data.get("timestamp", time.time()),
            metadata=data.get("metadata", {}),
            link=link,
        )


class HistoryManager:
    """
    通用消息历史管理器

    为每个 session 滚动保留最近 12 小时的消息。
    - 群聊：整个群共享历史记录（不区分用户）
    - 私聊：单独维护用户历史记录

    不按日历日清空，也不按 token 提前丢掉。

    线程安全，支持并发访问。
    """

    RETAIN_SECONDS = 12 * 60 * 60

    def __init__(self) -> None:
        """为每个 session 滚动保留最近 12 小时。不按条数、不按 token 截断。"""
        # 存储结构: {Event: deque[MessageRecord]}，Event 的哈希基于 session 标识字段
        self._histories: Dict["Event", deque] = {}
        # session 元数据: {Event: {created_at, last_access, history_length,
        # user_id, group_id, bot_id, bot_self_id, WS_BOT_ID, user_type}}
        self._session_metadata: Dict["Event", Dict[str, Any]] = {}
        # Token 计数: {Event: int} 每个 session 的当前 Token 总量
        self._session_tokens: Dict["Event", int] = {}
        self._msg_id_cache: Dict[Tuple["Event", str], Optional[MessageRecord]] = {}
        self._command_hit_msg_ids: set[str] = set()
        self._command_hit_queue: deque[str] = deque(maxlen=5000)
        # 每会话单调事件序号，锁内分配；进程重启从 1 起（内存历史本就为空）
        self._session_seq: Dict["Event", int] = {}
        self._lock = Lock()

    def _get_storage_event(self, event: "Event") -> "Event":
        """获取用于内部存储/查询的 Event key。

        群聊历史按 WS_BOT_ID + bot_id + bot_self_id + group_id 共享，不按 user_id 区分；
        私聊历史按 WS_BOT_ID + bot_id + bot_self_id + user_id 区分。
        """
        if event.user_type != "direct" and event.user_id:
            return Event(
                bot_id=event.bot_id,
                bot_self_id=event.bot_self_id,
                user_id="",
                group_id=event.group_id,
                user_type=event.user_type,
                WS_BOT_ID=event.WS_BOT_ID,
                real_bot_id=event.real_bot_id,
            )
        return event

    def add_message(
        self,
        event: Event,
        role: Literal["user", "assistant", "system"],
        content: str,
        user_name: Optional[str] = None,
        user_avatar: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        segments: Optional[List[Dict[str, Any]]] = None,
    ) -> MessageRecord:
        """
        添加一条消息到历史记录

        写入后丢掉超过 12 小时的旧消息。Token 计数只做统计，不提前删。

        Args:
            event: Event 事件对象（包含 bot_id/bot_self_id/group_id/user_id/user_type，WS_BOT_ID 用于发送）
            role: 消息角色 (user/assistant/system)
            content: 消息内容
            user_name: 发送者昵称（可选）
            user_avatar: 发送者头像URL（可选）
            metadata: 可选的元数据
            segments: 消息段数组。**不进内存**，只随广播和缓存落库，
                控制台要还原按钮 / 卡片靠它

        Returns:
            创建的消息记录
        """
        meta = metadata or {}
        if "skip_ai_history" in meta and bool(meta["skip_ai_history"]):
            return MessageRecord(
                role=role,
                content=content,
                user_id=event.user_id,
                user_name=user_name,
                user_avatar=user_avatar,
                metadata=meta,
            )
        # 群聊 user_id 不参与会话标识，存储 key 统一置空；通过 WS_BOT_ID 与 bot_self_id 隔离。
        storage_event = self._get_storage_event(event)

        # 引用边在锁外先查（find_by_msg_id 自取同一把锁，不能嵌套）
        reply_to_seq: Optional[int] = None
        reply_to_author: Optional[str] = None
        reply_id_str = ""
        if role == "user":
            reply_id = meta["reply_id"] if "reply_id" in meta else None
            if reply_id is not None and str(reply_id).strip():
                reply_id_str = str(reply_id).strip()
                quoted = self.find_by_msg_id(storage_event, reply_id_str)
                if quoted is not None:
                    if quoted.link is not None:
                        reply_to_seq = quoted.link.seq
                    if quoted.role == "assistant" or str(quoted.user_id) == str(event.bot_self_id):
                        reply_to_author = "self"
                    else:
                        reply_to_author = str(quoted.user_id)
        at_targets: Tuple[str, ...] = ()
        if role == "user" and "at_list" in meta and isinstance(meta["at_list"], list):
            seen_targets: set[str] = set()
            normalized: List[str] = []
            for item in meta["at_list"]:
                key = str(item)
                if key and key not in seen_targets:
                    seen_targets.add(key)
                    normalized.append(key)
            at_targets = tuple(normalized)
        quote_auto_at = bool(meta["quote_auto_at"]) if "quote_auto_at" in meta else False
        # 引用出窗时单次前置 @Bot 按 quote_self 降级过 TurnRouter（有意取舍：偶发手打单 @ 仍会由路由判答）
        if role == "user" and reply_to_author is None and reply_id_str and quote_auto_at and not at_targets:
            reply_to_author = "self"
        at_self = bool(meta["at_bot"] if "at_bot" in meta else False) and reply_to_author != "self"
        binding = current_outbound() if role == "assistant" else None
        # 控制台展示的系统提示（meta 事件）不占 A 轨序号，AI 侧按 link is None 跳过
        allocate_seq = role != "system"

        # 估算新消息的 Token 数（控制台展示用 system 记录不计入对话 Token 预算）
        new_tokens = _estimate_tokens(content) if allocate_seq else 0

        with self._lock:
            seq: Optional[int] = None
            if allocate_seq:
                seq = (self._session_seq[storage_event] if storage_event in self._session_seq else 0) + 1
                self._session_seq[storage_event] = seq
            link = (
                EventLink(
                    seq=seq,
                    msg_id=str(meta["msg_id"]) if "msg_id" in meta and meta["msg_id"] is not None else "",
                    reply_to_seq=reply_to_seq,
                    reply_to_author=reply_to_author,
                    at_targets=at_targets,
                    at_self=at_self,
                    seen_seq=binding.seen_seq if binding is not None else None,
                    in_reply_to_seqs=binding.in_reply_to_seqs if binding is not None else (),
                    evidence=binding.evidence if binding is not None else (),
                )
                if seq is not None
                else None
            )
            record = MessageRecord(
                role=role,
                content=content,
                user_id=event.user_id,
                user_name=user_name,
                user_avatar=user_avatar,
                metadata=meta,
                link=link,
            )
            if storage_event not in self._histories:
                self._histories[storage_event] = deque()
                self._session_tokens[storage_event] = 0

            history = self._histories[storage_event]
            history.append(record)

            # 更新 Token 计数
            previous = self._session_tokens[storage_event] if storage_event in self._session_tokens else 0
            self._session_tokens[storage_event] = previous + new_tokens
            evicted_dialogue = self._retain_rolling(storage_event)

            # 更新 session 元数据（system 展示条不刷新 last_access，避免阻止 AI 会话空闲回收）
            now = time.time()
            if storage_event not in self._session_metadata:
                self._session_metadata[storage_event] = {
                    "created_at": now,
                    "last_access": now,
                    "history_length": 1 if allocate_seq else 0,
                    "user_id": event.user_id,  # 保留原始 user_id
                    "group_id": event.group_id,
                    "bot_id": event.bot_id,
                    "bot_self_id": event.bot_self_id,
                    "WS_BOT_ID": event.WS_BOT_ID,
                    "user_type": event.user_type,
                }
            elif allocate_seq:
                self._session_metadata[storage_event]["last_access"] = now
                prev_len = int(self._session_metadata[storage_event]["history_length"])
                self._session_metadata[storage_event]["history_length"] = max(0, prev_len - evicted_dialogue + 1)
            elif evicted_dialogue:
                prev_len = int(self._session_metadata[storage_event]["history_length"])
                self._session_metadata[storage_event]["history_length"] = max(0, prev_len - evicted_dialogue)

        # 控制台会话页靠这条实时推送增量，不用轮询
        try:
            from gsuid_core.message_history.hub import get_history_hub
            from gsuid_core.message_history.segments import segments_preview, chat_message_from_record

            message = chat_message_from_record(record, segments)
            # 列表里那行摘要由后端算，前端不用再写一份（两边口径容易走偏）
            message["preview"] = segments_preview(message.get("segments") or [])
            get_history_hub().publish(
                {
                    "type": "message",
                    "session_id": storage_event.session_id,
                    "message": message,
                }
            )
        except Exception:
            pass

        # 开了「消息缓存」才落库，只是投递，不阻塞这里
        try:
            from gsuid_core.message_history.cache import enqueue, payload_from_record

            enqueue(payload_from_record(storage_event, record, segments))
        except Exception:
            pass

        return record

    def _retain_rolling(self, storage_event: "Event") -> int:
        """只留最近 12 小时。队头早于窗口的丢掉，返回被淘汰的非 system 消息条数。"""
        if storage_event not in self._histories:
            return 0
        history = self._histories[storage_event]
        if not history:
            return 0
        cutoff = history[-1].timestamp - self.RETAIN_SECONDS
        current = self._session_tokens[storage_event] if storage_event in self._session_tokens else 0
        evicted_dialogue = 0
        while history and history[0].timestamp < cutoff:
            oldest = history.popleft()
            if oldest.role != "system":
                current -= _estimate_tokens(oldest.content)
                evicted_dialogue += 1
        self._session_tokens[storage_event] = current if current > 0 else 0
        return evicted_dialogue

    def get_history(
        self,
        event: "Event",
        limit: Optional[int] = None,
        *,
        include_system: bool = False,
    ) -> List[MessageRecord]:
        """获取指定 session 的历史消息列表（时间正序）。

        默认过滤 ``role == "system"``（Meta 事件展示条），确保 AI / 巡检 / 记忆隐私
        读到的始终是纯对话流；控制台查看原始全量时显式传 ``include_system=True``。
        """
        storage_event = self._get_storage_event(event)
        with self._lock:
            history = self._histories[storage_event] if storage_event in self._histories else None
            if history is None:
                return []
            if include_system:
                records = list(history)
            else:
                records = [rec for rec in history if rec.role != "system"]

        if limit and limit > 0:
            records = records[-limit:]

        return records

    def get_tail(self, event: "Event", limit: int) -> List[MessageRecord]:
        """只取最近 N 条，不复制整份 deque。"""
        if limit <= 0:
            return []
        storage_event = self._get_storage_event(event)
        with self._lock:
            history = self._histories.get(storage_event)
            if not history:
                return []
            total = len(history)
            start = max(0, total - limit)
            return list(islice(history, start, total))

    def get_before(self, event: "Event", before: float, limit: int) -> List[MessageRecord]:
        """取比 ``before`` 更早的最近 ``limit`` 条（时间正序）。

        控制台往上翻页用：从队尾倒着扫，扫够就停，不用把整份历史复制出来再过滤。
        ``before <= 0`` 表示不限，等价于 ``get_tail``。

        **同一时间戳的一批必须整批返回**：游标只带时间戳，切开的话下一页用
        ``timestamp < 游标`` 会把剩下的那几条直接跳过（机器人连发时时间戳会相同）。
        """
        if limit <= 0:
            return []
        storage_event = self._get_storage_event(event)
        with self._lock:
            history = self._histories.get(storage_event)
            if not history:
                return []
            picked: List[MessageRecord] = []
            for record in reversed(history):
                if before > 0 and record.timestamp >= before:
                    continue
                if len(picked) >= limit and record.timestamp != picked[-1].timestamp:
                    break
                picked.append(record)
        picked.reverse()
        return picked

    def search_recent_for_cognition(
        self,
        *,
        group_id: Optional[str],
        user_id: str,
        bot_id: str = "",
        query: str,
        limit: int = 8,
    ) -> List[tuple[MessageRecord, float]]:
        """按群/私聊投影近窗，关键词打分。不合并 B/C 轨。"""
        q = (query or "").strip().lower()
        if not q:
            return []
        tokens = [tok for tok in re.findall(r"[^\s，。！？、；：,.!?;:]{2,}", q)]
        picked: List[tuple[MessageRecord, float]] = []
        from gsuid_core.ai_core.memory.privacy import filter_records_for_user

        # 锁内仅拷贝快照，O(N) 过滤与打分移到锁外避免阻塞并发写路径
        snapshots: List[tuple[bool, str, List[MessageRecord]]] = []
        with self._lock:
            for ev, meta in self._session_metadata.items():
                bot_meta = str(meta["bot_id"]) if "bot_id" in meta else ev.bot_id
                if bot_id and bot_meta != bot_id:
                    continue
                gid_meta = meta["group_id"] if "group_id" in meta else ev.group_id
                is_group_session = bool(gid_meta or ev.group_id)
                if group_id:
                    if str(gid_meta or "") != str(group_id):
                        continue
                else:
                    if not is_group_session:
                        uid_meta = str(meta["user_id"]) if "user_id" in meta else ev.user_id
                        if uid_meta != user_id:
                            continue
                history = self._histories.get(ev)
                if history is None:
                    continue
                gid_str = str(gid_meta or ev.group_id or "")
                snapshots.append((is_group_session, gid_str, list(history)))

        for is_group_session, gid_str, records_list in snapshots:
            visible = (
                filter_records_for_user(records_list, user_id) if (not group_id and is_group_session) else records_list
            )
            for rec in visible:
                if rec.role == "system":
                    continue
                body = (rec.content or "").lower()
                if not body:
                    continue
                if q in body:
                    score = 1.0
                elif tokens:
                    score = sum(1 for tok in tokens if tok in body) / len(tokens)
                else:
                    score = 0.0
                if score <= 0:
                    continue
                if not group_id and is_group_session and gid_str:
                    picked.append((replace(rec, content=f"[群:{gid_str}] {rec.content}"), score))
                else:
                    picked.append((rec, score))
        picked.sort(key=lambda item: item[1], reverse=True)
        return picked[: max(1, limit)]

    def get_history_count(self, event: "Event", *, include_system: bool = False) -> int:
        """获取指定session的历史消息数量（默认不含 system 展示条）。"""
        storage_event = self._get_storage_event(event)
        with self._lock:
            history = self._histories[storage_event] if storage_event in self._histories else None
            if not history:
                return 0
            if include_system:
                return len(history)
            return sum(1 for rec in history if rec.role != "system")

    def head_seq(self, event: "Event") -> int:
        """会话 A 轨当前已分配的最大 seq；无记录为 0。"""
        storage_event = self._get_storage_event(event)
        with self._lock:
            return self._session_seq[storage_event] if storage_event in self._session_seq else 0

    def records_after(self, event: "Event", seq: int) -> List[MessageRecord]:
        """取 seq 之后的全部记录（无 link 的旧记录不在其内）。"""
        storage_event = self._get_storage_event(event)
        with self._lock:
            if storage_event not in self._histories:
                return []
            history = self._histories[storage_event]
            return [r for r in history if r.link is not None and r.link.seq > seq]

    def find_by_seq(self, event: "Event", seq: int) -> Optional[MessageRecord]:
        """按 seq 反查单条记录。"""
        storage_event = self._get_storage_event(event)
        with self._lock:
            if storage_event not in self._histories:
                return None
            for record in self._histories[storage_event]:
                if record.link is not None and record.link.seq == seq:
                    return record
            return None

    def find_by_msg_id(self, event: "Event", msg_id: str) -> Optional[MessageRecord]:
        """按平台消息 ID 在当前会话滑动窗口中倒序反查单条消息。"""
        if not msg_id:
            return None
        storage_event = self._get_storage_event(event)
        target_id = str(msg_id).strip()
        with self._lock:
            cache_key = (storage_event, target_id)
            if cache_key in self._msg_id_cache:
                return self._msg_id_cache[cache_key]
            history = self._histories.get(storage_event)
            if not history:
                return None
            for record in reversed(history):
                if record.metadata:
                    matched = False
                    if "msg_id" in record.metadata:
                        val = record.metadata["msg_id"]
                        if val is not None and str(val).strip() == target_id:
                            matched = True
                    if not matched and "msg_id_list" in record.metadata:
                        m_list = record.metadata["msg_id_list"]
                        if isinstance(m_list, list) and target_id in m_list:
                            matched = True
                    if matched:
                        if len(self._msg_id_cache) >= 1000:
                            for k in list(self._msg_id_cache.keys())[:200]:
                                self._msg_id_cache.pop(k, None)
                        self._msg_id_cache[cache_key] = record
                        return record
            if len(self._msg_id_cache) >= 1000:
                for k in list(self._msg_id_cache.keys())[:200]:
                    self._msg_id_cache.pop(k, None)
            self._msg_id_cache[cache_key] = None
        return None

    def attach_msg_id(self, record: MessageRecord, msg_id: str, session_id: Optional[str] = None) -> None:
        """回写出站记录的平台 msg_id，并清掉 _msg_id_cache 中同 ID 的负缓存。"""
        clean_id = str(msg_id).strip()
        if not clean_id or clean_id.startswith("__send_error__:"):
            return
        published_primary = False
        with self._lock:
            if record.metadata is not None:
                existing_primary = (
                    str(record.metadata["msg_id"]).strip()
                    if "msg_id" in record.metadata and record.metadata["msg_id"] is not None
                    else ""
                )
                if "msg_id_list" not in record.metadata or not isinstance(record.metadata["msg_id_list"], list):
                    record.metadata["msg_id_list"] = []
                m_list = record.metadata["msg_id_list"]
                if not existing_primary:
                    record.metadata["msg_id"] = clean_id
                    published_primary = True
                if clean_id not in m_list:
                    m_list.append(clean_id)
            if record.link is not None and not record.link.msg_id:
                record.link = replace(record.link, msg_id=clean_id)
            stale_keys = [k for k, v in self._msg_id_cache.items() if k[1] == clean_id and v is None]
            for k in stale_keys:
                del self._msg_id_cache[k]
        # 仅主 msg_id 首次落定时补推与回写缓存（前端/DB 只存单列 msg_id）
        if session_id and published_primary:
            self._publish_msg_id(record, clean_id, session_id)

    def _publish_msg_id(self, record: MessageRecord, msg_id: str, session_id: str) -> None:
        """出站消息的 msg_id 晚于入队才拿到：补推前端并回写缓存行。"""
        from gsuid_core.message_history.hub import get_history_hub
        from gsuid_core.message_history.cache import enqueue_msg_id_patch

        get_history_hub().publish(
            {
                "type": "message_patch",
                "session_id": session_id,
                "message": {
                    "role": record.role,
                    "content": record.content or "",
                    "timestamp": record.timestamp,
                    "msg_id": msg_id,
                },
            }
        )
        enqueue_msg_id_patch(session_id, record.timestamp, record.role, record.content or "", msg_id)

    def mark_recalled(self, event: "Event", msg_id: str, session_id: Optional[str] = None) -> bool:
        """把会话里的某条消息标记为已撤回：内存记录打标、推前端并回写缓存行。"""
        clean_id = str(msg_id).strip()
        if not clean_id:
            return False
        storage_event = self._get_storage_event(event)
        target: Optional[MessageRecord] = None
        already_recalled = False
        publish_mid = clean_id
        with self._lock:
            history = self._histories[storage_event] if storage_event in self._histories else None
            if history:
                for record in reversed(history):
                    meta = record.metadata if isinstance(record.metadata, dict) else {}
                    raw_mid = meta["msg_id"] if "msg_id" in meta else None
                    hit = raw_mid is not None and str(raw_mid).strip() == clean_id
                    if not hit and "msg_id_list" in meta:
                        m_list = meta["msg_id_list"]
                        hit = isinstance(m_list, list) and clean_id in [str(x) for x in m_list]
                    if not hit and record.link is not None and record.link.msg_id == clean_id:
                        hit = True
                    if hit:
                        if isinstance(record.metadata, dict):
                            already_recalled = "recalled" in record.metadata and bool(record.metadata["recalled"])
                            record.metadata["recalled"] = True
                            # 多气泡撤回非首帧时按主 msg_id 推送与落库，避免重载丢失撤回态
                            raw_primary = record.metadata["msg_id"] if "msg_id" in record.metadata else None
                            if raw_primary is not None and str(raw_primary).strip():
                                publish_mid = str(raw_primary).strip()
                        target = record
                        break
        if session_id and not already_recalled:
            self._publish_recalled(target, publish_mid, session_id)
        return target is not None

    def _publish_recalled(
        self,
        record: Optional[MessageRecord],
        msg_id: str,
        session_id: str,
    ) -> None:
        """撤回后推前端并回写缓存行；内存里已被挤出的消息只靠 msg_id 匹配。"""
        from gsuid_core.message_history.hub import get_history_hub
        from gsuid_core.message_history.cache import enqueue_recalled_patch

        payload: Dict[str, object] = {"msg_id": msg_id, "recalled": True}
        if record is not None:
            payload["role"] = record.role
            payload["content"] = record.content or ""
            payload["timestamp"] = record.timestamp
        get_history_hub().publish(
            {
                "type": "message_patch",
                "session_id": session_id,
                "message": payload,
            }
        )
        enqueue_recalled_patch(session_id, msg_id)

    @staticmethod
    def _matches_target(ev_key: "Event", target_type: str, target_id: str) -> bool:
        if target_type == "direct":
            return ev_key.user_type == "direct" and str(ev_key.user_id or "") == target_id
        return ev_key.user_type != "direct" and str(ev_key.group_id or "") == target_id

    @staticmethod
    def _meta_last_access(meta: Dict[str, object]) -> float:
        raw = meta["last_access"] if "last_access" in meta else 0.0
        return float(raw) if isinstance(raw, (int, float)) else 0.0

    def resolve_session_identity(
        self,
        *,
        ws_bot_id: Optional[str],
        bot_id: str,
        target_type: str,
        target_id: Optional[str],
    ) -> Tuple[str, str]:
        """出站缺少 bot_self_id 时，从活跃会话反查真实 (bot_id, bot_self_id)。"""
        if not target_id:
            return bot_id, ""
        tid = str(target_id)
        best_rank, best_pair = (-1, -1.0), (bot_id, "")
        with self._lock:
            for ev_key, meta in self._session_metadata.items():
                cand_self = str(ev_key.bot_self_id or "").strip()
                if not cand_self or cand_self == "0" or not self._matches_target(ev_key, target_type, tid):
                    continue
                ws_hit = 1 if (ws_bot_id and ev_key.WS_BOT_ID == ws_bot_id) else 0
                bid_hit = 1 if (bot_id and ev_key.bot_id == bot_id) else 0
                rank = (ws_hit * 2 + bid_hit, self._meta_last_access(meta))
                if rank > best_rank:
                    best_rank, best_pair = rank, (ev_key.bot_id or bot_id, cand_self)
        return best_pair

    def resolve_ws_bot_id(
        self,
        *,
        bot_id: str,
        bot_self_id: str,
        target_type: str,
        target_id: Optional[str],
        active_ws_ids: Optional[set[str]] = None,
    ) -> str:
        """缺少或失效 WS_BOT_ID 时，从活跃会话反查真实适配器连接 WS_BOT_ID。"""
        if not target_id:
            return ""
        tid = str(target_id)
        best_rank, best_ws = (-1, -1.0), ""
        with self._lock:
            for ev_key, meta in self._session_metadata.items():
                ws_cand = str(ev_key.WS_BOT_ID or "").strip()
                if not ws_cand or (active_ws_ids is not None and ws_cand not in active_ws_ids):
                    continue
                if not self._matches_target(ev_key, target_type, tid):
                    continue
                self_hit = 1 if (bot_self_id and str(ev_key.bot_self_id or "") == bot_self_id) else 0
                bid_hit = 1 if (bot_id and str(ev_key.bot_id or "") == bot_id) else 0
                rank = (self_hit * 2 + bid_hit, self._meta_last_access(meta))
                if rank > best_rank:
                    best_rank, best_ws = rank, ws_cand
        return best_ws

    def pick_active_ws_bot_id(
        self,
        *,
        ws_bot_id: Optional[str],
        bot_id: str,
        bot_self_id: str,
        target_type: str,
        target_id: Optional[str],
        active_bots: Dict[str, "_Bot"],
    ) -> Tuple[str, bool]:
        """解析可用 WS_BOT_ID：优先已有连接→会话反查→同平台 bot_id→首个活跃连接。"""
        if not active_bots:
            return "", False
        if ws_bot_id and ws_bot_id in active_bots:
            return ws_bot_id, True
        cand = self.resolve_ws_bot_id(
            bot_id=bot_id,
            bot_self_id=bot_self_id,
            target_type=target_type,
            target_id=target_id,
            active_ws_ids=set(active_bots.keys()),
        )
        if cand and cand in active_bots:
            return cand, True
        if bot_id:
            by_bid = next((wid for wid, b in active_bots.items() if b.bot_id == bot_id), "")
            if by_bid:
                return by_bid, True
        return next(iter(active_bots)), False

    def resolve_resource_fallback(self, resource_id: str) -> Tuple[Optional[str], str]:
        """线程安全反查淘汰后的资源直链或所属群号（严禁跨群读取）。"""
        with self._lock:
            for ev_key, hist in self._histories.items():
                gid = str(ev_key.group_id or "")
                for msg in hist:
                    meta = msg.metadata
                    raw_ids = meta["image_id_list"] if "image_id_list" in meta else None
                    ids = list(raw_ids) if isinstance(raw_ids, list) else []
                    if "image_id" in meta and meta["image_id"]:
                        ids.append(str(meta["image_id"]))
                    if resource_id in ids:
                        raw_imgs = meta["images"] if "images" in meta else None
                        idx = ids.index(resource_id)
                        cand = raw_imgs[idx] if isinstance(raw_imgs, list) and idx < len(raw_imgs) else None
                        if isinstance(cand, str) and cand.startswith(("http://", "https://")):
                            return cand, gid
                        if gid:
                            return None, gid
                    node_found, node_url = _find_node_resource(meta, resource_id)
                    if node_found:
                        if node_url is not None:
                            return node_url, gid
                        if gid:
                            return None, gid
        return None, ""

    def attach_visual_digest(self, session_id: str, image_id: str, digest: str) -> bool:
        """将视觉摘要写回对应消息记录（单事实源供线程视图与记忆摄入共用）。"""
        clean_id, clean_digest = image_id.strip(), " ".join(digest.split()).strip()[:80]
        if not clean_id or not clean_digest:
            return False
        matched = False
        with self._lock:
            for ev_key, history in self._histories.items():
                if session_id and ev_key.session_id != session_id:
                    continue
                for rec in reversed(history):
                    meta = rec.metadata
                    imgs = meta["image_id_list"] if "image_id_list" in meta else None
                    single = meta["image_id"] if "image_id" in meta else None
                    if (
                        (isinstance(imgs, list) and clean_id in imgs)
                        or single == clean_id
                        or _find_node_resource(meta, clean_id)[0]
                    ):
                        if "visual_digests" not in meta or not isinstance(meta["visual_digests"], dict):
                            meta["visual_digests"] = {}
                        meta["visual_digests"][clean_id] = clean_digest
                        matched = True
        return matched

    def lookup_visual_digests(self, *, group_id: Optional[str], user_id: str, image_ids: List[str]) -> Dict[str, str]:
        """按群/私聊作用域读取指定 image_ids 已落定的视觉摘要。"""
        wanted = {iid for iid in image_ids if iid}
        if not wanted:
            return {}
        found: Dict[str, str] = {}
        t_type, t_id = ("group", str(group_id)) if group_id else ("direct", user_id)
        with self._lock:
            for ev_key, history in self._histories.items():
                if not self._matches_target(ev_key, t_type, t_id):
                    continue
                for rec in reversed(history):
                    digs = rec.metadata["visual_digests"] if "visual_digests" in rec.metadata else None
                    if not isinstance(digs, dict):
                        continue
                    for iid in wanted - found.keys():
                        if iid in digs and isinstance(digs[iid], str) and digs[iid]:
                            found[iid] = digs[iid]
                    if len(found) == len(wanted):
                        return found
        return found

    def mark_command_hit(self, session: Event | str, msg_id: Optional[str] = None) -> bool:
        """标记一条消息命中命令触发器（command_hit=True）。

        供下游（记忆观察丢弃、底片脱敏为 [用户调用了 bot 功能]、主会话历史脱敏）统一消费。
        """
        with self._lock:
            history = None
            if isinstance(session, Event):
                storage_event = self._get_storage_event(session)
                history = self._histories.get(storage_event)
            else:
                target_sid = str(session)
                for storage_ev, deque_records in self._histories.items():
                    if storage_ev.session_id == target_sid:
                        history = deque_records
                        break

            if not history:
                return False

            target_id = str(msg_id).strip() if msg_id else None
            matched_record: Optional[MessageRecord] = None
            if target_id:
                for record in reversed(history):
                    if record.metadata:
                        val = record.metadata.get("msg_id")
                        if val is not None and str(val).strip() == target_id:
                            matched_record = record
                            break
                        m_list = record.metadata.get("msg_id_list")
                        if isinstance(m_list, list) and target_id in m_list:
                            matched_record = record
                            break

            if matched_record is None and target_id is None:
                now = time.time()
                for record in reversed(history):
                    if record.role == "user":
                        if isinstance(session, Event):
                            if session.user_id and record.user_id != session.user_id:
                                continue
                            if now - record.timestamp > 30.0:
                                continue
                        matched_record = record
                        break

            if matched_record is not None:
                matched_record.metadata["command_hit"] = True
                ids_to_record: list[str] = []
                if target_id:
                    ids_to_record.append(target_id)
                mid = matched_record.metadata.get("msg_id")
                if mid:
                    ids_to_record.append(str(mid).strip())
                m_list = matched_record.metadata.get("msg_id_list")
                if isinstance(m_list, list):
                    for item in m_list:
                        if item:
                            ids_to_record.append(str(item).strip())

                for s_mid in ids_to_record:
                    if s_mid and s_mid not in self._command_hit_msg_ids:
                        if len(self._command_hit_queue) >= 5000:
                            old = self._command_hit_queue.popleft()
                            self._command_hit_msg_ids.discard(old)
                        self._command_hit_queue.append(s_mid)
                        self._command_hit_msg_ids.add(s_mid)
                return True

            return False

    def is_command_hit(self, msg_id: Optional[str]) -> bool:
        """检查指定平台消息 ID 是否命中过命令触发器。"""
        if not msg_id:
            return False
        with self._lock:
            return str(msg_id).strip() in self._command_hit_msg_ids

    def get_last_user_message(self, event: "Event") -> Optional[Dict[str, Any]]:
        """倒序获取指定 session 最后一条用户消息摘要。"""
        storage_event = self._get_storage_event(event)
        with self._lock:
            history = self._histories.get(storage_event, deque())
            if not history:
                return None
            # 倒序遍历，找到最后一条 role="user" 的消息
            for record in reversed(history):
                if record.role == "user":
                    return {
                        "user_id": record.user_id,
                        "user_name": record.user_name,
                        "user_avatar": record.user_avatar,
                        "message": record.content,
                    }
        return None

    def clear_history(self, event: "Event") -> bool:
        """清空指定session的历史记录"""
        storage_event = self._get_storage_event(event)
        with self._lock:
            if storage_event in self._histories:
                self._histories[storage_event].clear()
            self._session_seq.pop(storage_event, None)
            keys_to_del = [k for k in self._msg_id_cache if k[0] == storage_event]
            for k in keys_to_del:
                del self._msg_id_cache[k]
            existed = storage_event in self._histories
        from gsuid_core.ai_core.inbox.scheduler import _scheduler as _inbox_sched

        if _inbox_sched is not None:
            _inbox_sched.reset_session(storage_event.session_id)
        self._publish_session_event("cleared", storage_event.session_id)
        return existed

    def delete_session(self, event: "Event") -> bool:
        """删除整个session的历史记录（释放内存）

        仅删除消息历史与元数据，不涉及 AI 会话对象。
        """
        storage_event = self._get_storage_event(event)
        with self._lock:
            deleted = False
            if storage_event in self._histories:
                del self._histories[storage_event]
                deleted = True
            if storage_event in self._session_metadata:
                del self._session_metadata[storage_event]
            if storage_event in self._session_tokens:
                del self._session_tokens[storage_event]
            self._session_seq.pop(storage_event, None)

        if deleted:
            self._publish_session_event("deleted", storage_event.session_id)
        return deleted

    def _publish_session_event(self, kind: str, session_id: str) -> None:
        """会话级变化（清空 / 删除）也推给控制台，省得它自己轮询。"""
        try:
            from gsuid_core.message_history.hub import get_history_hub

            get_history_hub().publish({"type": kind, "session_id": session_id})
        except Exception:
            pass

    def list_sessions(self) -> List["Event"]:
        """列出所有活跃的session（返回 Event 列表）"""
        with self._lock:
            return list(self._histories.keys())

    def merge_session(self, source_event: "Event", target_event: "Event") -> bool:
        """将 source session 的历史与元数据合并到 target session，并删除 source。

        用于在 Session ID 补齐 bot_self_id 后，把旧的空 bot_self_id 会话迁移到真实
        bot_self_id 会话，避免 /api/history/send 后出现两个 session。
        """
        source_key = self._get_storage_event(source_event)
        target_key = self._get_storage_event(target_event)
        if source_key == target_key:
            return False

        with self._lock:
            source_history = self._histories.get(source_key)
            if not source_history:
                return False

            target_history = self._histories.setdefault(target_key, deque())
            merged_records = list(target_history) + list(source_history)
            merged_records.sort(key=lambda rec: rec.timestamp)
            target_history.clear()
            target_history.extend(merged_records)
            self._session_tokens.pop(source_key, None)
            self._session_tokens[target_key] = sum(
                _estimate_tokens(rec.content) for rec in target_history if rec.role != "system"
            )
            self._session_seq.pop(source_key, None)
            self._session_seq[target_key] = max(
                (rec.link.seq for rec in target_history if rec.link is not None),
                default=0,
            )
            self._retain_rolling(target_key)

            now = time.time()
            source_metadata = self._session_metadata.pop(source_key, {})
            target_metadata = self._session_metadata.get(target_key, {})
            self._session_metadata[target_key] = {
                "created_at": min(
                    target_metadata.get("created_at", now),
                    source_metadata.get("created_at", now),
                ),
                "last_access": max(
                    target_metadata.get("last_access", 0),
                    source_metadata.get("last_access", 0),
                    now,
                ),
                "history_length": sum(1 for rec in target_history if rec.role != "system"),
                "user_id": target_event.user_id,
                "group_id": target_event.group_id,
                "bot_id": target_event.bot_id,
                "bot_self_id": target_event.bot_self_id,
                "WS_BOT_ID": target_event.WS_BOT_ID,
                "user_type": target_event.user_type,
            }

            del self._histories[source_key]
            return True

    def get_all_sessions_info(self) -> Dict[str, Dict[str, Any]]:
        """获取所有session的信息"""
        result = {}
        with self._lock:
            for ev, metadata in self._session_metadata.items():
                result[ev.session_id] = {
                    "session_id": ev.session_id,
                    "created_at": metadata.get("created_at"),
                    "last_access": metadata.get("last_access"),
                    "history_length": metadata.get("history_length", 0),
                    "user_id": ev.user_id,
                    "group_id": ev.group_id,
                    "bot_id": ev.bot_id,
                    "bot_self_id": ev.bot_self_id,
                    "WS_BOT_ID": ev.WS_BOT_ID,
                    "user_type": ev.user_type,
                }
        return result

    def update_session_access(self, event: "Event") -> None:
        """更新session的最后访问时间"""
        storage_event = self._get_storage_event(event)
        with self._lock:
            if storage_event in self._session_metadata:
                self._session_metadata[storage_event]["last_access"] = time.time()

    def get_stats(self) -> Dict[str, Any]:
        """
        获取统计信息

        Returns:
            统计信息字典
        """
        with self._lock:
            total_sessions = len(self._histories)
            total_messages = sum(len(h) for h in self._histories.values())

            group_sessions = sum(1 for k in self._histories.keys() if k.group_id is not None)

        return {
            "total_sessions": total_sessions,
            "total_messages": total_messages,
            "group_sessions": group_sessions,
        }


# 全局单例实例
_history_manager_instance: Optional[HistoryManager] = None
_history_manager_lock = Lock()


def get_history_manager() -> HistoryManager:
    """获取全局历史管理器实例（单例模式）。"""
    global _history_manager_instance

    with _history_manager_lock:
        if _history_manager_instance is None:
            _history_manager_instance = HistoryManager()
        return _history_manager_instance
