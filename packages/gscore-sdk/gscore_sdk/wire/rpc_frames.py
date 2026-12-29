"""Host ↔ Worker 二进制多路复用 RPC 帧协议（msgspec Tagged Union，零 Any）。"""

from __future__ import annotations

from typing import Dict, List, Tuple, Union, Literal, Optional

import msgspec
from msgspec import Struct

from .catalog import (
    ToolSpec,
    AliasSpec,
    EntitySpec,
    SubHelpSpec,
    AgentNodeSpec,
    PluginCatalog,
    SkillMetaSpec,
    ImageEntitySpec,
)

# 协议版本：(major, minor)。major 不同拒绝握手；minor 新增帧须经 capabilities 协商门控。
PROTOCOL_VERSION: Tuple[int, int] = (1, 1)
ALL_CAPABILITIES: Tuple[str, ...] = (
    "ipc_spool_v1",
    "db_rpc_v1",
    "ai_bridge_v1",
    "extra_patch_v1",
    "aside_capture_v1",
    "web_proxy_v1",
    "meta_service_v1",
    "rm_async_v1",
    "ai_host_state_v1",
    "eval_visible_v1",
)
IPC_MAX_FRAME_BYTES: int = 16 * 1024 * 1024


class IpcBlobRef(Struct, frozen=True):
    spool_path: str
    byte_size: int
    media_kind: Literal["image", "audio", "video", "file", "raw"] = "image"
    image_size: Optional[Tuple[int, int]] = None
    file_name: Optional[str] = None
    is_text: bool = False
    media_type: Optional[str] = None


class TraceContextDTO(Struct, frozen=True):
    trace_id: str
    short_id: str
    command: str
    user_id: str
    group_id: Optional[str]
    bot_id: str
    session_id: str
    plugin: str
    start_ts: float


class EventWireDTO(Struct):
    bot_id: str = "Bot"
    bot_self_id: str = ""
    msg_id: str = ""
    user_type: Literal["group", "direct", "channel", "sub_channel"] = "group"
    group_id: Optional[str] = None
    user_id: str = ""
    sender_json: str = "{}"
    user_pm: int = 6
    content_json: str = "[]"
    ws_bot_id: Optional[str] = None
    task_id: str = ""
    real_bot_id: str = ""
    raw_text: str = ""
    command: str = ""
    text: str = ""
    image: Optional[str] = None
    image_list_json: str = "[]"
    image_id: Optional[str] = None
    image_id_list: List[str] = []
    reply_image_id_list: List[str] = []
    audio_id: Optional[str] = None
    audio_id_list: List[str] = []
    video_id: Optional[str] = None
    video_id_list: List[str] = []
    at: Optional[str] = None
    at_list_json: str = "[]"
    is_tome: bool = False
    at_bot: bool = False
    quote_auto_at: bool = False
    reply: Optional[str] = None
    reply_id: Optional[str] = None
    node_json: Optional[str] = None
    file_name: Optional[str] = None
    file: Optional[str] = None
    file_type: Optional[Literal["url", "base64"]] = None
    regex_group: List[Optional[str]] = []
    regex_dict: Dict[str, Optional[str]] = {}
    meta_event_type: Optional[str] = None
    meta_event_data_json: str = "{}"
    node_media_ids: Dict[int, str] = {}


class ToolContextDTO(Struct):
    ev: Optional[EventWireDTO] = None
    parent_session_id: Optional[str] = None
    allow_user_outbound: bool = True
    create_by: str = ""
    extra_json: str = "{}"
    plan_task_id: Optional[str] = None
    plan_root_task_id: Optional[str] = None
    plan_workspace: Optional[str] = None
    plan_owner_user_id: Optional[str] = None
    plan_scope_key: Optional[str] = None
    has_bot: bool = True
    plan_agent_profile: Optional[str] = None
    model_provider: str = ""
    model_supports_image: bool = False


class AiHostStateDTO(Struct, frozen=True):
    """宿主下发给 Worker 的只读 AI 状态快照（仅白名单字段；含账密的代理地址自动留空，严禁外泄凭据）。"""

    ai_enabled: bool = False
    ai_core_ready: bool = False
    ai_core_initializing: bool = False
    web_fetch_proxy: str = ""


class ToolReturnDTO(Struct, frozen=True):
    return_value_json: str
    content_parts_json: str = "[]"
    blobs: List[IpcBlobRef] = []
    metadata_json: Optional[str] = None


# ── 握手与生命周期帧 ──────────────────────────────────────────────────────────


class WorkerHello(Struct, tag="worker_hello"):
    plugin_name: str
    pid: int
    nonce: str
    auth_hmac: str
    protocol_version: Tuple[int, int] = PROTOCOL_VERSION
    capabilities: List[str] = msgspec.field(default_factory=lambda: list(ALL_CAPABILITIES))
    sdk_version: str = "0.1.4"


class HostWelcome(Struct, tag="host_welcome"):
    accepted: bool
    reject_reason: str = ""
    protocol_version: Tuple[int, int] = PROTOCOL_VERSION
    negotiated_capabilities: List[str] = []
    core_db_type: str = "sqlite"
    ai_enabled: bool = False
    active_ws_bot_ids: List[str] = []
    worker_concurrency: int = 16
    ai_state: AiHostStateDTO = msgspec.field(default_factory=AiHostStateDTO)


class WorkerReady(Struct, tag="worker_ready"):
    catalog: PluginCatalog


class WorkerReadyAck(Struct, tag="worker_ready_ack"):
    ok: bool = True
    error: str = ""


class WorkerStartPhaseReq(Struct, tag="worker_start_phase_req"):
    phase: Literal["before", "start", "ai_register", "shutdown"]


class WorkerStartPhaseResp(Struct, tag="worker_start_phase_resp"):
    ok: bool = True
    error: str = ""


class CatalogDeltaUpdate(Struct, tag="catalog_delta_update"):
    plugin_name: str
    tools: List[ToolSpec] = []
    entities: List[EntitySpec] = []
    image_entities: List[ImageEntitySpec] = []
    aliases: List[AliasSpec] = []
    agent_nodes: List[AgentNodeSpec] = []
    sub_helps: List[SubHelpSpec] = []
    skills: List[SkillMetaSpec] = []
    migration_sqls: List[str] = []
    tool_packs: Dict[str, List[str]] = {}


class DrainAndShutdownReq(Struct, tag="drain_and_shutdown_req"):
    timeout_s: float = 10.0


class DrainAndShutdownResp(Struct, tag="drain_and_shutdown_resp"):
    ok: bool = True
    remaining_tasks: int = 0


class HeartbeatPing(Struct, tag="heartbeat_ping"):
    ts: float


class HeartbeatPong(Struct, tag="heartbeat_pong"):
    ts: float
    in_flight: int = 0


# ── 触发器、Bot 出站与多步会话 ───────────────────────────────────────────────


class InvokeTriggerReq(Struct, tag="invoke_trigger_req"):
    invoke_id: str
    sv_name: str
    trigger_id: str
    event: EventWireDTO
    trace_ctx: Optional[TraceContextDTO] = None
    mode: Literal["command", "meta", "message", "ai_mock"] = "command"
    is_command: bool = True
    capture_aside: bool = False
    extra_json: str = "{}"


class InvokeTriggerDone(Struct, tag="invoke_trigger_done"):
    invoke_id: str
    ok: bool = True
    error: str = ""
    ai_texts: List[str] = []
    bot_messages: List[str] = []
    image_ids: List[str] = []
    audio_ids: List[str] = []
    video_ids: List[str] = []
    file_ids: List[str] = []
    extra_patch_json: str = "{}"


class BotSendReq(Struct, tag="bot_send_req"):
    invoke_id: str
    ws_bot_id: str
    event: EventWireDTO
    segments_json: str = "[]"
    blobs: Dict[str, IpcBlobRef] = {}
    at_sender: bool = False
    wait_recall: bool = False
    is_command: bool = True
    action: Literal["send", "reply", "send_option", "unsend", "ban", "kick"] = "send"
    extra_json: str = "{}"


class BotSendResp(Struct, tag="bot_send_resp"):
    ok: bool = True
    recall_ids: Optional[List[str]] = None
    control_result: Optional[str] = None
    error: str = ""


class TargetSendReq(Struct, tag="target_send_req"):
    ws_bot_id: str
    target_type: Literal["group", "direct", "channel", "sub_channel"]
    target_id: Optional[str]
    bot_id: str
    bot_self_id: str
    msg_id: str = ""
    at_sender: bool = False
    sender_id: Optional[str] = ""
    group_id: Optional[str] = None
    segments_json: str = "[]"
    blobs: Dict[str, IpcBlobRef] = {}
    wait_recall: bool = False


class TargetSendResp(Struct, tag="target_send_resp"):
    ok: bool = True
    recall_ids: Optional[List[str]] = None
    error: str = ""


class SessionWaitRegister(Struct, tag="session_wait_register"):
    invoke_id: str
    session_id: str
    group_key: str = ""
    mode: Literal["single", "mutiply"] = "single"
    timeout_s: float = 60.0


class SessionWaitRegisterResp(Struct, tag="session_wait_register_resp"):
    ok: bool = True
    error: str = ""


class SessionWaitDeliver(Struct, tag="session_wait_deliver"):
    invoke_id: str
    session_id: str
    event: EventWireDTO


class SessionWaitCancel(Struct, tag="session_wait_cancel"):
    invoke_id: str
    session_id: str
    reason: str = "cancelled"


# ── AI 工具与反向服务 RPC ────────────────────────────────────────────────────


class CheckToolPermReq(Struct, tag="check_tool_perm_req"):
    tool_name: str
    tool_ctx: ToolContextDTO


class CheckToolPermResp(Struct, tag="check_tool_perm_resp"):
    passed: bool
    message: str = ""


class EvalToolVisibleReq(Struct, tag="eval_tool_visible_req"):
    tool_name: str
    tool_ctx: ToolContextDTO


class EvalToolVisibleResp(Struct, tag="eval_tool_visible_resp"):
    visible: bool = True


class AiHostStatePush(Struct, tag="ai_host_state_push"):
    state: AiHostStateDTO


class InvokeToolReq(Struct, tag="invoke_tool_req"):
    invoke_id: str
    tool_name: str
    kwargs_json: str
    tool_ctx: ToolContextDTO
    trace_ctx: Optional[TraceContextDTO] = None


class InvokeToolDone(Struct, tag="invoke_tool_done"):
    invoke_id: str
    ok: bool = True
    error: str = ""
    result_kind: Literal["none", "str", "bytes", "blob", "tool_return", "message"] = "str"
    result_text: str = ""
    result_bytes: Optional[bytes] = None
    result_blob: Optional[IpcBlobRef] = None
    tool_return: Optional[ToolReturnDTO] = None
    extra_patch_json: str = "{}"
    result_message_json: str = ""
    result_message_blobs: Dict[str, IpcBlobRef] = {}


class HostAiServiceReq(Struct, tag="host_ai_service_req"):
    service: Literal[
        "understand_image",
        "query_knowledge",
        "put_artifact",
        "reload_skills",
        "read_artifact",
    ]
    payload_json: str = "{}"
    blobs: Dict[str, IpcBlobRef] = {}
    invoke_id: str = ""


class HostAiServiceResp(Struct, tag="host_ai_service_resp"):
    ok: bool = True
    result_json: str = "null"
    error: str = ""


class SyncKnowledgeReq(Struct, tag="sync_knowledge_req"):
    plugin_name: str
    entities: List[EntitySpec] = []
    image_entities: List[ImageEntitySpec] = []
    sync_vectors: bool = True


class SyncKnowledgeResp(Struct, tag="sync_knowledge_resp"):
    ok: bool = True
    error: str = ""


# ── 异步 RM 资源代理与延迟刷写 ──────────────────────────────────────────────


class RmFlushItem(Struct, frozen=True):
    resource_id: str
    kind: Literal["image", "audio", "video", "file"]
    inline_bytes: Optional[bytes] = None
    inline_str: Optional[str] = None
    blob: Optional[IpcBlobRef] = None


class RmBatchFlushReq(Struct, tag="rm_batch_flush_req"):
    items: List[RmFlushItem]


class RmBatchFlushResp(Struct, tag="rm_batch_flush_resp"):
    ok: bool = True
    registered_ids: List[str] = []
    error: str = ""


class RmAsyncReq(Struct, tag="rm_async_req"):
    op: Literal["get", "apeek", "ahas", "aregister", "aregister_audio", "aregister_video", "aregister_file", "pin"]
    resource_id: str = ""
    group_id: str = ""
    inline_bytes: Optional[bytes] = None
    inline_str: Optional[str] = None
    blob: Optional[IpcBlobRef] = None


class RmAsyncResp(Struct, tag="rm_async_resp"):
    ok: bool = True
    found: bool = False
    resource_id: str = ""
    data_bytes: Optional[bytes] = None
    data_str: Optional[str] = None
    blob: Optional[IpcBlobRef] = None
    error: str = ""


# ── 数据库游标级 RPC ────────────────────────────────────────────────────────


class DbQueryRoReq(Struct, tag="db_query_ro_req"):
    sql: str
    params_json: str = "[]"
    many: bool = False


class DbTxExecReq(Struct, tag="db_tx_exec_req"):
    tx_id: int
    sql: str
    params_json: str = "[]"
    many: bool = False
    budget_s: float = 10.0
    client_tx_key: str = ""


class DbTxEndReq(Struct, tag="db_tx_end_req"):
    tx_id: int
    commit: bool = True
    client_tx_key: str = ""


class DbRpcResp(Struct, tag="db_rpc_resp"):
    ok: bool = True
    tx_id: int = 0
    columns: List[str] = []
    rows_json: str = "[]"
    rowcount: int = -1
    lastrowid: Optional[int] = None
    error_type: str = ""
    error_msg: str = ""


class ExecSqlMigrationReq(Struct, tag="exec_sql_migration_req"):
    statements: List[str]


class ExecSqlMigrationResp(Struct, tag="exec_sql_migration_resp"):
    ok: bool = True
    error: str = ""


# ── 配置同步、状态、调度、后台 CRUD、备份与跨插件 RPC ───────────────────────


class ConfigPatchPush(Struct, tag="config_patch_push"):
    config_name: str
    key: str
    value_json: str


class SvStatePatchPush(Struct, tag="sv_state_patch_push"):
    plugin_name: str
    plugin_enabled: Optional[bool] = None
    sv_name: Optional[str] = None
    sv_enabled: Optional[bool] = None
    active_ws_bot_ids: Optional[List[str]] = None


class StatusCollectReq(Struct, tag="status_collect_req"):
    plugin_name: str


class StatusCollectResp(Struct, tag="status_collect_resp"):
    ok: bool = True
    metrics: Dict[str, str] = {}
    error: str = ""


class SchedulerJobDTO(Struct, frozen=True):
    id: str
    name: str
    description: str
    next_run_time: Optional[str]
    trigger: str
    trigger_description: str
    paused: bool
    plugin_name: str = ""


class SchedulerListReq(Struct, tag="scheduler_list_req"):
    pass


class SchedulerListResp(Struct, tag="scheduler_list_resp"):
    jobs: List[SchedulerJobDTO] = []


class SchedulerActionReq(Struct, tag="scheduler_action_req"):
    job_id: str
    action: Literal["run", "pause", "resume", "delete"]


class SchedulerActionResp(Struct, tag="scheduler_action_resp"):
    result: Literal["ok", "missing", "error"] = "ok"
    error: str = ""


class CallPluginServiceReq(Struct, tag="call_plugin_service_req"):
    target_plugin: str
    service_name: str
    payload_json: str = "{}"


class CallPluginServiceResp(Struct, tag="call_plugin_service_resp"):
    ok: bool = True
    result_json: str = "null"
    error: str = ""


class CoreRestartReq(Struct, tag="core_restart_req"):
    scope: Literal["worker", "host"] = "worker"
    reason: str = ""


class CoreRestartResp(Struct, tag="core_restart_resp"):
    ok: bool = True
    error: str = ""


class LogRecordDTO(Struct, frozen=True):
    ts: float
    level: str
    message: str
    plugin_name: str = ""
    trace_id: str = ""


class LogBatchPush(Struct, tag="log_batch_push"):
    records: List[LogRecordDTO]


class RpcErrorResp(Struct, tag="rpc_error_resp"):
    error_type: str
    error_msg: str


RpcFrame = Union[
    WorkerHello,
    HostWelcome,
    WorkerReady,
    WorkerReadyAck,
    WorkerStartPhaseReq,
    WorkerStartPhaseResp,
    CatalogDeltaUpdate,
    DrainAndShutdownReq,
    DrainAndShutdownResp,
    HeartbeatPing,
    HeartbeatPong,
    InvokeTriggerReq,
    InvokeTriggerDone,
    BotSendReq,
    BotSendResp,
    TargetSendReq,
    TargetSendResp,
    SessionWaitRegister,
    SessionWaitRegisterResp,
    SessionWaitDeliver,
    SessionWaitCancel,
    CheckToolPermReq,
    CheckToolPermResp,
    EvalToolVisibleReq,
    EvalToolVisibleResp,
    AiHostStatePush,
    InvokeToolReq,
    InvokeToolDone,
    HostAiServiceReq,
    HostAiServiceResp,
    SyncKnowledgeReq,
    SyncKnowledgeResp,
    RmBatchFlushReq,
    RmBatchFlushResp,
    RmAsyncReq,
    RmAsyncResp,
    DbQueryRoReq,
    DbTxExecReq,
    DbTxEndReq,
    DbRpcResp,
    ExecSqlMigrationReq,
    ExecSqlMigrationResp,
    ConfigPatchPush,
    SvStatePatchPush,
    StatusCollectReq,
    StatusCollectResp,
    SchedulerListReq,
    SchedulerListResp,
    SchedulerActionReq,
    SchedulerActionResp,
    CallPluginServiceReq,
    CallPluginServiceResp,
    CoreRestartReq,
    CoreRestartResp,
    LogBatchPush,
    RpcErrorResp,
]


class RpcEnvelope(Struct):
    req_id: int
    kind: Literal["req", "resp", "push"]
    frame: RpcFrame


_ENCODER = msgspec.msgpack.Encoder()
_DECODER = msgspec.msgpack.Decoder(RpcEnvelope)


def encode_envelope(envelope: RpcEnvelope) -> bytes:
    payload = _ENCODER.encode(envelope)
    if len(payload) > IPC_MAX_FRAME_BYTES:
        raise ValueError(f"IPC frame exceeds max limit ({len(payload)} > {IPC_MAX_FRAME_BYTES})")
    return payload


def decode_envelope(raw: bytes) -> RpcEnvelope:
    return _DECODER.decode(raw)
