"""
AI 会话对象注册表

管理 AI 会话对象（GsCoreAIAgent）的生命周期，与通用消息历史存储解耦。
通用的消息输入/输出历史记录由 gsuid_core.message_history 负责，
本模块仅负责 AI 侧的会话对象注册、查找、清理。

空闲清理逻辑依赖 message_history 的 session 元数据判断 session 是否活跃：
当某个 session 的消息历史超过空闲阈值未活动时，移除其对应的 AI 会话对象。
"""

from __future__ import annotations

import time
import asyncio
from typing import TYPE_CHECKING, Dict, List, Optional, Protocol, Sequence
from threading import Lock

from gsuid_core.message_history import get_history_manager

if TYPE_CHECKING:
    from pydantic_ai.messages import ModelMessage

    # 仅在类型检查期导入以避免运行时循环引用，保持类型提示完整追踪。
    from gsuid_core.ai_core.gs_agent import GsCoreAIAgent


class AISessionRegistry:
    """
    AI 会话对象注册表

    管理 {session_id: GsCoreAIAgent} 的映射及其生命周期。

    清理任务：
    - 定期检查空闲 session，移除其 AI 会话对象
    - 支持裁剪超长的 AI 会话历史

    线程安全，支持并发访问。
    """

    CLEANUP_INTERVAL = 3600  # 清理检查间隔（秒）
    IDLE_THRESHOLD = 7200  # 空闲阈值（秒），默认 2 小时（群聊活跃周期以小时计）

    def __init__(self) -> None:
        # AI会话对象: {session_id: GsCoreAIAgent}
        self._ai_sessions: Dict[str, "GsCoreAIAgent"] = {}
        # 清理任务
        self._cleanup_task: Optional[asyncio.Task] = None
        self._cleanup_running: bool = False

    # ============== AI 会话对象管理 ==============

    def get_ai_session(self, session_id: str) -> Optional["GsCoreAIAgent"]:
        """
        获取指定session的AI会话对象

        Args:
            session_id: Session标识符

        Returns:
            GsCoreAIAgent实例，如果不存在则返回None
        """
        return self._ai_sessions.get(session_id)

    def set_ai_session(self, session_id: str, session: "GsCoreAIAgent") -> None:
        """
        设置指定session的AI会话对象

        Args:
            session_id: Session标识符
            session: GsCoreAIAgent实例
        """
        self._ai_sessions[session_id] = session

    def remove_ai_session(self, session_id: str) -> bool:
        """
        移除指定session的AI会话对象

        移除前会触发 session logger 的最终持久化。

        Args:
            session_id: Session标识符

        Returns:
            是否成功移除
        """
        if session_id not in self._ai_sessions:
            return False
        session = self._ai_sessions[session_id]
        # 触发 session logger 最终持久化；_session_logger 是 GsCoreAIAgent
        # 的已声明字段（Optional[AISessionLogger]），不需要 hasattr 守卫。
        if session._session_logger is not None:
            session._session_logger.close()
        del self._ai_sessions[session_id]
        return True

    async def aremove_ai_session(self, session_id: str) -> bool:
        """异步移除会话并在工作线程关闭 logger，避免阻塞事件循环。"""
        session = self._ai_sessions.pop(session_id, None)
        if session is None:
            return False
        if session._session_logger is not None:
            await asyncio.to_thread(session._session_logger.close)
        return True

    def has_ai_session(self, session_id: str) -> bool:
        """
        检查指定session是否有AI会话对象

        Args:
            session_id: Session标识符

        Returns:
            是否存在AI会话对象
        """
        return session_id in self._ai_sessions

    def get_all_ai_sessions(self) -> Dict[str, "GsCoreAIAgent"]:
        """
        获取所有AI会话对象

        Returns:
            {session_id: GsCoreAIAgent} 字典
        """
        return self._ai_sessions.copy()

    def cleanup_long_ai_history(self) -> int:
        """
        清理超过最大长度的AI会话历史

        Returns:
            清理的Session数量
        """
        cleaned = 0
        for session in self._ai_sessions.values():
            limit = session.max_history
            if limit > 0 and len(session.history) > limit:
                before = len(session.history)
                session.extract_history()
                if len(session.history) < before:
                    cleaned += 1
        return cleaned

    # ============== 清理任务管理 ==============

    async def start_cleanup_loop(self) -> None:
        """启动定期清理任务"""
        if self._cleanup_running:
            return

        self._cleanup_running = True
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    async def stop_cleanup_loop(self) -> None:
        """停止定期清理任务"""
        self._cleanup_running = False
        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            self._cleanup_task = None

    async def _cleanup_loop(self) -> None:
        """清理循环"""
        while self._cleanup_running:
            try:
                await asyncio.sleep(self.CLEANUP_INTERVAL)
                if not self._cleanup_running:
                    break
                await self.cleanup_idle_sessions()
            except asyncio.CancelledError:
                break
            except Exception:
                pass  # 忽略清理循环中的异常

    def flush_all_loggers(self) -> int:
        """对所有活跃 AI 会话执行一次"无清理的持久化"。

        与 `cleanup_idle_sessions` 不同，本方法只触发日志落盘、**不**关闭 logger、
        **不**从注册表移除会话；用于框架关闭等场合的兜底保护。

        Returns:
            实际触发持久化的会话数量
        """
        flushed: int = 0
        for session in list(self._ai_sessions.values()):
            # _session_logger 是 GsCoreAIAgent 的已声明字段，类型追踪完备。
            if session._session_logger is None:
                continue
            try:
                session._session_logger._persist_sync()
                flushed += 1
            except Exception:
                continue
        return flushed

    def shutdown_all(self) -> int:
        """关闭所有活跃 AI 会话的 logger，并清空注册表。

        在框架关闭路径调用，保证未落盘的会话日志全部写出。

        Returns:
            被关闭的会话数量
        """
        closed: int = 0
        for session_id in list(self._ai_sessions.keys()):
            if self.remove_ai_session(session_id):
                closed += 1
        return closed

    async def cleanup_idle_sessions(self, idle_threshold: Optional[int] = None) -> int:
        """
        清理超过阈值的未活跃Session的AI会话对象

        通过 message_history 的 session 元数据判断空闲：
        某个 session 的消息历史超过阈值未活动时，移除其 AI 会话对象。

        Args:
            idle_threshold: 空闲阈值秒数，None则使用默认值

        Returns:
            清理的Session数量
        """
        if idle_threshold is None:
            idle_threshold = self.IDLE_THRESHOLD

        history_manager = get_history_manager()
        all_sessions_info = history_manager.get_all_sessions_info()

        current_time = time.time()
        sessions_to_remove: List[str] = []

        for session_id, info in all_sessions_info.items():
            last_access = info["last_access"]
            if last_access is None:
                continue
            if current_time - last_access > idle_threshold:
                # 只清理有AI session的
                if session_id in self._ai_sessions:
                    sessions_to_remove.append(session_id)

        for session_id in sessions_to_remove:
            session = self._ai_sessions[session_id]
            await distill_idle_session(session)
            await self.aremove_ai_session(session_id)

        return len(sessions_to_remove)


def parse_session_scope(session_id: str) -> tuple[str, str, str]:
    """``{ws}:{bot_id}:{bot_self_id}:group|private:{id}`` → (bot_self_id, kind, id)。"""
    parts = session_id.split(":")
    if len(parts) >= 5 and parts[3] in ("group", "private"):
        return parts[2], parts[3], parts[4]
    return "", "", ""


def _split_non_proactive_history(history: Sequence["ModelMessage"]) -> tuple[list["ModelMessage"], bool]:
    """剥离 append_proactive_assistant_turn 追加的独立主动播报，防空闲 GC 回灌记忆。"""
    from pydantic_ai.messages import ModelRequest, ModelResponse, UserPromptPart, SystemPromptPart

    kept: list[ModelMessage] = []
    prev_is_active_request = False
    has_user_turn = False
    saw_proactive = False
    for msg in history:
        if isinstance(msg, ModelRequest):
            non_sys = any(not isinstance(p, SystemPromptPart) for p in msg.parts)
            if any(isinstance(p, UserPromptPart) for p in msg.parts):
                has_user_turn = True
            prev_is_active_request = non_sys
            kept.append(msg)
        elif isinstance(msg, ModelResponse):
            if not prev_is_active_request:
                saw_proactive = True
                continue
            prev_is_active_request = False
            kept.append(msg)
    return kept, saw_proactive and not has_user_turn


class DistillableSession(Protocol):
    @property
    def session_id(self) -> str: ...

    @property
    def persona_name(self) -> Optional[str]: ...

    @property
    def history(self) -> Sequence["ModelMessage"]: ...


async def distill_idle_session(session: DistillableSession) -> None:
    """GC 前把 B 轨中段抽成摘要写入记忆；失败只 warning，不挡回收。"""
    from gsuid_core.i18n import t
    from gsuid_core.logger import logger
    from gsuid_core.ai_core.cognition.types import CogKind
    from gsuid_core.ai_core.history_compact import _extractive_middle_summary
    from gsuid_core.ai_core.memory.observer import observe
    from gsuid_core.ai_core.cognition.remember import MemoryWrite, remember

    if not session.history:
        return
    filtered_history, is_proactive_only = _split_non_proactive_history(session.history)
    bot_self_id, _kind, _sid = parse_session_scope(session.session_id)
    bid = bot_self_id or "default"
    from gsuid_core.ai_core.memory.scope import ScopeType, make_scope_key

    if _kind == "group" and _sid:
        scope_key = make_scope_key(ScopeType.GROUP, _sid)
        owner_uid = ""
        obs_gid: Optional[str] = _sid
        obs_msg_type = "group_msg"
        obs_targets: tuple[str, ...] = ()
    elif _kind == "private" and _sid:
        scope_key = make_scope_key(ScopeType.USER_GLOBAL, _sid)
        owner_uid = _sid
        obs_gid = None
        obs_msg_type = "private_msg"
        obs_targets = (_sid,)
    else:
        return
    if is_proactive_only:
        await observe(
            content="",
            speaker_id=f"__assistant_{bid}__",
            group_id=obs_gid,
            bot_self_id=bid,
            persona_name=session.persona_name or "",
            observer_blacklist=[],
            message_type=obs_msg_type,
            at_targets=obs_targets,
            is_proactive_broadcast=True,
        )
        return
    summary = _extractive_middle_summary(filtered_history)
    if not summary:
        return
    try:
        await remember(
            MemoryWrite(
                kind=CogKind.EPISODE,
                ref=f"gc_{hash(session.session_id) & 0xFFFFFFFF:x}",
                scope_key=scope_key,
                owner_user_id=owner_uid,
                title="会话空闲回收摘要",
                summary=summary[:300],
                source="session_gc",
            )
        )
    except Exception as e:
        logger.warning(t("log.ai.session_gc_distill_fail", e=e))
        return
    try:
        await observe(
            content=f"[会话摘要] {summary[:400]}",
            speaker_id=f"__assistant_{bid}__",
            group_id=obs_gid,
            bot_self_id=bid,
            persona_name=session.persona_name or "",
            observer_blacklist=[],
            message_type=obs_msg_type,
            at_targets=obs_targets,
            is_proactive_broadcast=False,
        )
    except Exception as e:
        logger.debug(t("log.ai.session_gc_observe_fail", e=e))


# 全局单例实例
_ai_session_registry_instance: Optional[AISessionRegistry] = None
_ai_session_registry_lock = Lock()


def get_ai_session_registry() -> AISessionRegistry:
    """
    获取全局 AI 会话注册表实例（单例模式）

    Returns:
        AISessionRegistry实例
    """
    global _ai_session_registry_instance

    with _ai_session_registry_lock:
        if _ai_session_registry_instance is None:
            _ai_session_registry_instance = AISessionRegistry()
        return _ai_session_registry_instance
