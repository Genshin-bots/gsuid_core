"""gscore-sdk 顶层公共导出（核心必装依赖仅 msgspec）。"""

from .config import ConfigField, TypedConfig
from .plugin import Plugin, meta_service
from .context import Context
from .testing import MockBackend, MockContext, MockRmBackend, make_mock_event
from .wire.messages import (
    Event,
    Button,
    Message,
    ButtonList,
    ButtonType,
    MessageSend,
    MessageReceive,
    MessageSegment,
)

__version__ = "0.1.2"

__all__ = [
    "Button",
    "ButtonList",
    "ButtonType",
    "ConfigField",
    "Context",
    "Event",
    "Message",
    "MessageReceive",
    "MessageSegment",
    "MessageSend",
    "MockBackend",
    "MockContext",
    "MockRmBackend",
    "Plugin",
    "TypedConfig",
    "__version__",
    "make_mock_event",
    "meta_service",
]
