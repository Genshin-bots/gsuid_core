"""兼容模块：动态读取当前聊天媒体自动清理状态，保留旧符号 is_auto_delete 避免插件导入崩溃。"""

from __future__ import annotations

from .manager import get_media_host_manager


def is_auto_delete_enabled() -> bool:
    return get_media_host_manager().store.get_policy().cleanup.chat_delay_sec > 0


def __getattr__(name: str) -> object:
    if name == "is_auto_delete":
        return is_auto_delete_enabled()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
