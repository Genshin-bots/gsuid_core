import time
from typing import (
    Any,
    Dict as Dict,
    List,
    Tuple as Tuple,
    Literal,
    Optional,
    Awaitable,
    TypedDict,
    NotRequired,
)
from dataclasses import dataclass

from gscore_sdk.wire.messages import (
    NODE_MARK as NODE_MARK,
    NODE_MAX_DEPTH as NODE_MAX_DEPTH,
    NODE_MAX_MEDIA as NODE_MAX_MEDIA,
    Event as Event,
    Message as Message,
    MessageSend as MessageSend,
    MessageReceive as MessageReceive,
    format_node_preview as format_node_preview,
    normalize_node_items as normalize_node_items,
)


@dataclass
class TraceContext:
    """追踪上下文，以单次命令调用为维度记录日志。"""

    trace_id: str  # 唯一追踪 ID（复用 task_id）
    short_id: str  # 短码（前 8 位，用于控制台显示）
    command: str  # 触发的命令关键词
    user_id: str  # 用户 ID
    group_id: Optional[str]  # 群组 ID
    bot_id: str  # Bot ID
    session_id: str  # 会话 ID
    plugin: str  # 触发命令所属插件名（无则为空串）
    start_time: float  # 命令开始时间（perf_counter，单调时钟）——仅用于算 duration/存活时长
    start_ts: float  # 命令开始的墙钟时间戳（time.time()，Unix 秒）——对外展示/排序用


HttpTraceLife = Literal["running", "completed"]


@dataclass
class HttpTraceContext:
    """追踪上下文，以单次 HTTP `/api` 请求为维度记录日志。"""

    trace_id: str
    short_id: str
    method: str
    path: str
    client_ip: str
    user_id: Optional[str]
    user_name: Optional[str]
    start_time: float
    start_ts: float
    content_length: Optional[int]
    query_redacted: str
    client_request_id: Optional[str]
    response_content_type: Optional[str] = None
    response_preview: Optional[str] = None


class HttpTraceListItem(TypedDict):
    trace_id: str
    method: str
    path: str
    query_redacted: str
    client_ip: str
    user_id: Optional[str]
    user_name: Optional[str]
    start_time: float
    duration_ms: Optional[int]
    log_count: int
    error_count: int
    status_code: Optional[int]
    status: HttpTraceLife


class HttpTraceLogLine(TypedDict):
    timestamp: str
    level: str
    event: str
    plugin: str


class HttpTraceDetail(HttpTraceListItem):
    client_request_id: Optional[str]
    content_length: Optional[int]
    response_content_type: Optional[str]
    response_preview: Optional[str]
    logs: List[HttpTraceLogLine]


class HttpTraceJsonlRecord(TypedDict):
    trace_id: str
    method: str
    path: str
    query_redacted: str
    client_ip: str
    user_id: Optional[str]
    user_name: Optional[str]
    client_request_id: Optional[str]
    content_length: Optional[int]
    start_time: float
    status: HttpTraceLife
    log_count: int
    duration_ms: NotRequired[int]
    status_code: NotRequired[int]
    error_count: NotRequired[int]
    response_content_type: NotRequired[str]
    response_preview: NotRequired[str]


@dataclass
class TaskContext:
    coro: Awaitable[Any]
    name: str
    create_time: float = 0.0
    priority: int = 2
    trace_context: Optional[TraceContext] = None

    def __post_init__(self):
        self.create_time = time.perf_counter()

    def __lt__(self, other: "TaskContext") -> bool:
        return self.priority < other.priority
