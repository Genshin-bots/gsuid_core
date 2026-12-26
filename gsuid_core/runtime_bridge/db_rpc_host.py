"""宿主跨进程数据库代理服务（HostDbRpcServer）：SQLite 原生 set_authorizer + 只读超时热池 + 单写闸租约。"""

from __future__ import annotations

import re
import json
import math
import time
import uuid
import base64
import asyncio
import sqlite3
import binascii
import datetime
from typing import Set, Dict, List, Tuple, Union, Optional, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from dataclasses import dataclass
from urllib.parse import quote as url_quote
from collections.abc import Callable

import aiosqlite

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gscore_sdk.wire.rpc_frames import (
    IPC_MAX_FRAME_BYTES,
    DbRpcResp,
    DbTxEndReq,
    DbTxExecReq,
    DbQueryRoReq,
)
from gsuid_core.utils.database.write_gate import WriteGateTimeout

_RO_POOL_SIZE = 8
_RO_MAX_PER_WORKER = 4
_RO_QUERY_TIMEOUT_S = 15.0
_SQLITE_BUSY_MS = 5000
_DEFAULT_TX_BUDGET_S = 10.0
_MIN_TX_BUDGET_S = 0.05
_MAX_TX_BUDGET_S = 18.0
_DRIVER_CLOSE_TIMEOUT_S = 2.0
_MAX_CONCURRENT_TX_PER_WORKER = 8
_FETCH_CHUNK_ROWS = 256
_MAX_RESULT_JSON_BYTES = IPC_MAX_FRAME_BYTES - 256 * 1024

# 宿主敏感鉴权/安全策略/AI 调度与审计/记忆与聊天缓存表：禁止独立插件经 DB RPC 读写或修改结构
_PROTECTED_HOST_TABLES = frozenset(
    {
        "webuser",
        "mcpusercredential",
        "coremessagecache",
        "coremessagecachesession",
        "aiapprovalrequest",
        "aibudgetrule",
        "aibudgetwhitelist",
        "aibudgetusagerecord",
        "aischeduledtask",
        "aiagenttask",
        "aiagenttasklog",
        "aiagentartifact",
        "aicommandaudit",
        "outboundaudit",
        "deliveryledger",
        "aipersistentstate",
        "aicognode",
        "aicogedge",
        "aicogattachment",
        "aiknowledgechunk",
        "aimemepisode",
        "aimementity",
        "aimemedge",
        "aimemthread",
        "aimempreference",
        "aitooloutputrecord",
        "aitooltrace",
        "aiautonomyactivity",
        "userfavorability",
        "aidailystatistics",
        "aigroupuseractivitystats",
        "aiheartbeatmetrics",
        "aihourlyperformance",
        "airagdocumentstatistics",
        "airagmissstatistics",
        "aitokenusagebymodel",
        "aitokenusagebytype",
        "aimemerecord",
        "aimemeknowledge",
        "aimemepack",
        "aimemepackitem",
        "aimemepackmigration",
        "aipersonamemebind",
    }
)

# 核心共享基础表：允许业务插件正常读写，但严禁通过 DB RPC 执行 DROP/ALTER 破坏表结构或索引
_CORE_SCHEMA_PROTECTED_TABLES = frozenset(
    {
        "coreuser",
        "coregroup",
        "coretag",
        "coretraffic",
        "coredatasummary",
        "coredataanalysis",
        "subscribe",
        "gsuser",
        "gsbind",
        "gsuid",
        "gscache",
        "gspush",
    }
)
_DENIED_SQL_FUNCTIONS = frozenset({"zeroblob", "randomblob", "load_extension"})

# 无参只读 PRAGMA（严禁带 arg2 修改配置，也不暴露 database_list/table_list 宿主结构）
_VALUE_FREE_READONLY_PRAGMAS = frozenset(
    {
        "compile_options",
        "encoding",
        "query_only",
        "read_uncommitted",
        "defer_foreign_keys",
        "case_sensitive_like",
    }
)
# ORM 反射所需的表只读 PRAGMA（arg2 为目标表名，禁止探测受保护宿主表与任意索引列）
_TABLE_REFLECTION_PRAGMAS = frozenset(
    {
        "table_info",
        "table_xinfo",
        "index_list",
        "foreign_key_list",
    }
)
_ALLOWED_READONLY_PRAGMAS = _VALUE_FREE_READONLY_PRAGMAS | _TABLE_REFLECTION_PRAGMAS

_RO_ALLOWED_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        sqlite3.SQLITE_RECURSIVE,
    }
)
_TABLE_PROTECTED_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_INSERT,
        sqlite3.SQLITE_UPDATE,
        sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_CREATE_TABLE,
        sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_DROP_TABLE,
        sqlite3.SQLITE_CREATE_VTABLE,
        sqlite3.SQLITE_DROP_VTABLE,
        sqlite3.SQLITE_CREATE_VIEW,
        sqlite3.SQLITE_DROP_VIEW,
        sqlite3.SQLITE_CREATE_INDEX,
        sqlite3.SQLITE_DROP_INDEX,
        sqlite3.SQLITE_CREATE_TRIGGER,
        sqlite3.SQLITE_DROP_TRIGGER,
        sqlite3.SQLITE_CREATE_TEMP_TABLE,
        sqlite3.SQLITE_DROP_TEMP_TABLE,
        sqlite3.SQLITE_CREATE_TEMP_VIEW,
        sqlite3.SQLITE_DROP_TEMP_VIEW,
        sqlite3.SQLITE_CREATE_TEMP_INDEX,
        sqlite3.SQLITE_DROP_TEMP_INDEX,
        sqlite3.SQLITE_CREATE_TEMP_TRIGGER,
        sqlite3.SQLITE_DROP_TEMP_TRIGGER,
    }
)

_FORBIDDEN_SQL_RE = re.compile(
    r"\b(?:ATTACH|DETACH|REINDEX|ANALYZE)\b|\bVACUUM\b[^;]*\bINTO\b"
    r"|\b(?:CREATE|DROP)\s+(?:TEMP\s+|TEMPORARY\s+)?(?:TRIGGER|VIEW)\b"
    r"|\bPRAGMA\s+(?:WRITABLE_SCHEMA|JOURNAL_MODE|LOCKING_MODE|DATABASE_LIST)\b",
    re.IGNORECASE,
)
_PROTECTED_TABLE_PATTERN = "|".join(sorted(_PROTECTED_HOST_TABLES))
_PROTECTED_TABLE_SQL_RE = re.compile(
    rf"\b(?:FROM|JOIN|INTO|ON|REFERENCES|UPDATE(?:\s+OR\s+\w+)?|"
    rf"(?:TABLE|VIEW)(?:\s+IF\s+(?:NOT\s+)?EXISTS)?)\s+"
    rf"(?:[a-zA-Z0-9_`\"'\[\]]+\s*\.\s*)?[`\"'\[]?\b(?:{_PROTECTED_TABLE_PATTERN})\b[`\"'\]]?",
    re.IGNORECASE,
)
_SAFE_MIGRATION_RE = re.compile(
    r"^\s*(?:CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS|CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS|"
    r"ALTER\s+TABLE\s+[`\"'\[]?[a-zA-Z_][a-zA-Z0-9_]*[`\"'\]]?\s+ADD(?:\s+COLUMN)?)\b",
    re.IGNORECASE,
)
_MIGRATION_CTAS_RE = re.compile(r"\bAS\s+(?:SELECT|WITH)\b", re.IGNORECASE)


def _strip_sql_comments_and_literals(sql: str) -> str:
    """单趟词法扫描：保留带引号标识符原样，剥离外部注释并将单引号字符串替换为 ''。"""
    out: List[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            nl = sql.find("\n", i + 2)
            if nl == -1:
                break
            out.append(" ")
            i = nl + 1
            continue
        if ch == "/" and nxt == "*":
            end = sql.find("*/", i + 2)
            if end == -1:
                break
            out.append(" ")
            i = end + 2
            continue
        if ch == "'":
            out.append("''")
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch in ('"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            while i < n:
                out.append(sql[i])
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        out.append(sql[i + 1])
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "[":
            out.append(ch)
            i += 1
            while i < n:
                out.append(sql[i])
                if sql[i] == "]":
                    i += 1
                    break
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _clamp_budget(raw_budget: float) -> float:
    if not math.isfinite(raw_budget) or raw_budget <= 0:
        return _DEFAULT_TX_BUDGET_S
    return min(max(float(raw_budget), _MIN_TX_BUDGET_S), _MAX_TX_BUDGET_S)


def validate_rpc_sql(sql: str) -> Optional[str]:
    """一阶 SQL 静态预检（与连接层 SQLite C 级 set_authorizer 双重纵深防御）。"""
    cleaned = _strip_sql_comments_and_literals(sql)
    if _FORBIDDEN_SQL_RE.search(cleaned):
        return "Forbidden SQL statement in DB RPC (ATTACH/DETACH/VACUUM INTO/unsafe PRAGMA denied)"
    if _PROTECTED_TABLE_SQL_RE.search(cleaned):
        return "Forbidden access to protected host security table"
    return None


def validate_migration_sql(sql: str) -> Optional[str]:
    """校验 Worker 迁移语句：仅放行单条幂等安全 DDL，且严禁触碰宿主敏感表或 CTAS。"""
    err = validate_rpc_sql(sql)
    if err is not None:
        return err
    cleaned = _strip_sql_comments_and_literals(sql).strip().rstrip(";").strip()
    if ";" in cleaned:
        return "Multi-statement SQL denied in migration RPC"
    if not _SAFE_MIGRATION_RE.match(cleaned):
        return "Only CREATE TABLE/INDEX IF NOT EXISTS or ALTER TABLE ADD COLUMN allowed in migration RPC"
    if _MIGRATION_CTAS_RE.search(cleaned):
        return "CREATE TABLE AS SELECT denied in migration RPC"
    return None


_DENIED_DDL_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_CREATE_TRIGGER,
        sqlite3.SQLITE_DROP_TRIGGER,
        sqlite3.SQLITE_CREATE_TEMP_TRIGGER,
        sqlite3.SQLITE_DROP_TEMP_TRIGGER,
        sqlite3.SQLITE_CREATE_VIEW,
        sqlite3.SQLITE_DROP_VIEW,
        sqlite3.SQLITE_CREATE_TEMP_VIEW,
        sqlite3.SQLITE_DROP_TEMP_VIEW,
        sqlite3.SQLITE_CREATE_VTABLE,
        sqlite3.SQLITE_DROP_VTABLE,
        sqlite3.SQLITE_ANALYZE,
    }
)
_DESTRUCTIVE_SCHEMA_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_DROP_TABLE,
        sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_DROP_INDEX,
    }
)


def _make_sqlite_authorizer(
    *, readonly: bool
) -> Callable[[int, Optional[str], Optional[str], Optional[str], Optional[str]], int]:
    """构造 SQLite C 层语法树授权回调，校验 arg1/arg2 免疫引号、空格、触发器与重命名绕过。"""

    def _authorizer(
        action: int,
        arg1: Optional[str],
        arg2: Optional[str],
        dbname: Optional[str],
        source: Optional[str],
    ) -> int:
        del dbname, source
        if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_TRANSACTION):
            return sqlite3.SQLITE_DENY
        if action in _DENIED_DDL_ACTIONS:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION:
            fname = (arg2 or "").lower()
            if fname in _DENIED_SQL_FUNCTIONS:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_REINDEX:
            # CREATE INDEX 内部会触发 SQLITE_REINDEX(arg1=index_name)；独立 REINDEX 已在 validate_rpc_sql 拒绝
            if readonly:
                return sqlite3.SQLITE_DENY
            target = (arg1 or "").lower()
            if not target or target in _PROTECTED_HOST_TABLES or target in _CORE_SCHEMA_PROTECTED_TABLES:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA:
            pname = (arg1 or "").lower()
            if pname in _VALUE_FREE_READONLY_PRAGMAS and arg2 is None:
                return sqlite3.SQLITE_OK
            if pname in _TABLE_REFLECTION_PRAGMAS:
                target = (arg2 or "").lower()
                if not target or target not in _PROTECTED_HOST_TABLES:
                    return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        if action in _TABLE_PROTECTED_ACTIONS:
            t1 = (arg1 or "").lower()
            t2 = (arg2 or "").lower()
            if t1 in _PROTECTED_HOST_TABLES or t2 in _PROTECTED_HOST_TABLES:
                return sqlite3.SQLITE_DENY
            if action in _DESTRUCTIVE_SCHEMA_ACTIONS and (
                t1 in _CORE_SCHEMA_PROTECTED_TABLES or t2 in _CORE_SCHEMA_PROTECTED_TABLES
            ):
                return sqlite3.SQLITE_DENY
        if readonly:
            return sqlite3.SQLITE_OK if action in _RO_ALLOWED_ACTIONS else sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    return _authorizer


def _pack_sql_value(val: object) -> object:
    if isinstance(val, (bytes, bytearray, memoryview)):
        return {"__gscore_b64__": base64.b64encode(bytes(val)).decode("ascii")}
    if isinstance(val, datetime.datetime):
        return {"__gscore_dt__": val.isoformat()}
    if isinstance(val, datetime.date):
        return {"__gscore_date__": val.isoformat()}
    if isinstance(val, datetime.time):
        return {"__gscore_time__": val.isoformat()}
    if isinstance(val, Decimal):
        return {"__gscore_dec__": str(val)}
    if isinstance(val, uuid.UUID):
        return {"__gscore_uuid__": str(val)}
    if isinstance(val, tuple):
        return [_pack_sql_value(v) for v in val]
    if isinstance(val, list):
        return [_pack_sql_value(v) for v in val]
    if isinstance(val, dict):
        return {str(k): _pack_sql_value(v) for k, v in val.items()}
    return val


def _unpack_sql_value(val: object) -> object:
    if isinstance(val, dict):
        if len(val) == 1:
            if "__gscore_b64__" in val and isinstance(val["__gscore_b64__"], str):
                return base64.b64decode(val["__gscore_b64__"])
            if "__gscore_dt__" in val and isinstance(val["__gscore_dt__"], str):
                return datetime.datetime.fromisoformat(val["__gscore_dt__"])
            if "__gscore_date__" in val and isinstance(val["__gscore_date__"], str):
                return datetime.date.fromisoformat(val["__gscore_date__"])
            if "__gscore_time__" in val and isinstance(val["__gscore_time__"], str):
                return datetime.time.fromisoformat(val["__gscore_time__"])
            if "__gscore_dec__" in val and isinstance(val["__gscore_dec__"], str):
                return Decimal(val["__gscore_dec__"])
            if "__gscore_uuid__" in val and isinstance(val["__gscore_uuid__"], str):
                return uuid.UUID(val["__gscore_uuid__"])
        return {str(k): _unpack_sql_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_unpack_sql_value(v) for v in val]
    return val


def encode_sql_params(params: object) -> str:
    """将 SQL 绑定参数（支持 bytes/datetime/date/time/Decimal/UUID）序列化为 JSON 字符串。"""
    return json.dumps(_pack_sql_value(params), ensure_ascii=False)


def decode_sql_params(raw_json: str) -> Union[List[object], Dict[str, object]]:
    """还原 SQL 绑定参数。"""
    parsed: object = json.loads(raw_json) if raw_json else []
    unpacked = _unpack_sql_value(parsed)
    if isinstance(unpacked, (list, dict)):
        return unpacked
    return []


def _coerce_sqlite_param(val: object) -> object:
    if isinstance(val, Decimal):
        return str(val)
    if isinstance(val, uuid.UUID):
        return str(val)
    if isinstance(val, datetime.datetime):
        # 与 SQLAlchemy SQLite DateTime 存储格式（空格分隔）一致，防范围比较出错
        return val.isoformat(sep=" ")
    if isinstance(val, (datetime.date, datetime.time)):
        return val.isoformat()
    return val


def _coerce_sqlite_params(
    params: Union[List[object], Dict[str, object]],
) -> Union[List[object], Dict[str, object]]:
    if isinstance(params, dict):
        return {k: _coerce_sqlite_param(v) for k, v in params.items()}
    return [_coerce_sqlite_param(v) for v in params]


def encode_sql_rows(rows: Sequence[Sequence[object]]) -> str:
    packed = [[_pack_sql_value(c) for c in row] for row in rows]
    encoded = json.dumps(packed, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > _MAX_RESULT_JSON_BYTES:
        raise ValueError(f"DbRpcPayloadTooLargeError: result exceeds {_MAX_RESULT_JSON_BYTES} bytes")
    return encoded


def decode_sql_rows(raw_json: str) -> List[Tuple[object, ...]]:
    parsed: object = json.loads(raw_json) if raw_json else []
    if not isinstance(parsed, list):
        return []
    out: List[Tuple[object, ...]] = []
    for row in parsed:
        if not isinstance(row, list):
            continue
        out.append(tuple(_unpack_sql_value(cell) for cell in row))
    return out


async def _fetch_rows_bounded_json(cursor: aiosqlite.Cursor) -> str:
    """分块拉取游标行并实时统计 JSON 字节上限，避免大表 SELECT * 在编码前 OOM。"""
    parts: List[str] = ["["]
    total_bytes = 2
    first = True
    while True:
        chunk = await cursor.fetchmany(_FETCH_CHUNK_ROWS)
        if not chunk:
            break
        for row in chunk:
            row_json = json.dumps([_pack_sql_value(c) for c in row], ensure_ascii=False)
            add_bytes = len(row_json.encode("utf-8")) + (0 if first else 1)
            total_bytes += add_bytes
            if total_bytes > _MAX_RESULT_JSON_BYTES:
                raise ValueError(f"DbRpcPayloadTooLargeError: result exceeds {_MAX_RESULT_JSON_BYTES} bytes")
            if not first:
                parts.append(",")
            parts.append(row_json)
            first = False
    parts.append("]")
    return "".join(parts)


async def _safe_conn_op(conn: aiosqlite.Connection, op: str) -> None:
    try:
        if op == "interrupt":
            await asyncio.wait_for(conn.interrupt(), timeout=_DRIVER_CLOSE_TIMEOUT_S)
        elif op == "rollback":
            await asyncio.wait_for(conn.rollback(), timeout=_DRIVER_CLOSE_TIMEOUT_S)
        elif op == "close":
            await asyncio.wait_for(conn.close(), timeout=_DRIVER_CLOSE_TIMEOUT_S)
    except (sqlite3.Error, ValueError, RuntimeError, asyncio.TimeoutError) as exc:
        logger.debug(t("log.runtime.db_rpc_cleanup_error", stage=op, error=exc))


def _sqlite_ro_uri(db_path: Path) -> str:
    encoded = url_quote(db_path.resolve().as_posix(), safe="/:")
    return f"file:{encoded}?mode=ro"


@dataclass
class _RoConnSlot:
    conn: aiosqlite.Connection
    deadline_box: List[float]


@dataclass
class _TxExecCmd:
    sql: str
    params: Union[List[object], Dict[str, object]]
    many: bool
    fut: asyncio.Future[DbRpcResp]


@dataclass
class _TxEndCmd:
    commit: bool
    fut: asyncio.Future[DbRpcResp]


_TxCmd = Union[_TxExecCmd, _TxEndCmd]


@dataclass
class _ActiveWriteTx:
    tx_id: int
    worker_id: str
    queue: asyncio.Queue[_TxCmd]
    client_tx_key: str = ""
    owner_task: Optional[asyncio.Task[None]] = None
    conn: Optional[aiosqlite.Connection] = None
    watchdog_task: Optional[asyncio.Task[None]] = None
    aborted_reason: str = ""
    closed: bool = False


class HostDbRpcServer:
    """主进程 DB RPC 服务端：所有 isolated Worker 访问 SQLite core_db 的唯一受控出口。"""

    def __init__(self, *, db_path: Optional[Path] = None, ro_pool_size: int = _RO_POOL_SIZE) -> None:
        self._explicit_db_path = db_path
        self._ro_pool_size = max(1, ro_pool_size)
        self._ro_queue: asyncio.Queue[_RoConnSlot] = asyncio.Queue()
        self._ro_all: List[_RoConnSlot] = []
        self._ro_init_lock = asyncio.Lock()
        self._ro_ready = False
        self._worker_ro_sems: Dict[str, asyncio.Semaphore] = {}

        self._tx_seq = 0
        self._txs: Dict[int, _ActiveWriteTx] = {}
        self._client_key_to_tx: Dict[Tuple[str, str], int] = {}
        self._tombstone_keys: Dict[Tuple[str, str], float] = {}
        self._worker_txs: Dict[str, Set[int]] = {}
        self._aborted_txs: Dict[Tuple[str, int], str] = {}

    def _resolve_db_path(self) -> Path:
        if self._explicit_db_path is not None:
            return self._explicit_db_path
        from gsuid_core.utils.database.base_models import DB_PATH

        return DB_PATH

    @property
    def db_type(self) -> str:
        if self._explicit_db_path is not None:
            return "sqlite"
        from gsuid_core.utils.database.bind import core_db

        return core_db.db_type

    async def _create_ro_slot(self, uri: str) -> _RoConnSlot:
        conn = await aiosqlite.connect(uri, uri=True, timeout=5.0, isolation_level=None)
        deadline_box: List[float] = [0.0]

        def _progress() -> int:
            dl = deadline_box[0]
            return 1 if (dl > 0.0 and time.monotonic() > dl) else 0

        await conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_MS}")
        await conn.execute("PRAGMA query_only=ON")
        await conn.set_authorizer(_make_sqlite_authorizer(readonly=True))
        await conn.set_progress_handler(_progress, 10000)
        return _RoConnSlot(conn=conn, deadline_box=deadline_box)

    async def _ensure_ro_pool(self) -> None:
        if self._ro_ready:
            return
        async with self._ro_init_lock:
            if self._ro_ready:
                return
            uri = _sqlite_ro_uri(self._resolve_db_path())
            created: List[_RoConnSlot] = []
            try:
                for _ in range(self._ro_pool_size):
                    created.append(await self._create_ro_slot(uri))
            except BaseException:
                for slot in created:
                    await _safe_conn_op(slot.conn, "close")
                raise
            for slot in created:
                self._ro_all.append(slot)
                self._ro_queue.put_nowait(slot)
            self._ro_ready = True

    async def close(self) -> None:
        for worker_id in list(self._worker_txs):
            await self.cleanup_worker(worker_id)
        while not self._ro_queue.empty():
            try:
                self._ro_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        for slot in self._ro_all:
            await _safe_conn_op(slot.conn, "close")
        self._ro_all.clear()
        self._ro_ready = False

    def _get_worker_ro_sem(self, worker_id: str) -> asyncio.Semaphore:
        key = worker_id or "_anon"
        if key not in self._worker_ro_sems:
            self._worker_ro_sems[key] = asyncio.Semaphore(min(_RO_MAX_PER_WORKER, self._ro_pool_size))
        return self._worker_ro_sems[key]

    async def handle_query_ro(self, req: DbQueryRoReq, *, worker_id: str = "") -> DbRpcResp:
        if self.db_type != "sqlite":
            return DbRpcResp(
                ok=False,
                error_type="NotImplementedError",
                error_msg="DB RPC isolation currently supports SQLite core_db only",
            )
        guard_err = validate_rpc_sql(req.sql)
        if guard_err is not None:
            return DbRpcResp(ok=False, error_type="PermissionError", error_msg=guard_err)
        try:
            params = _coerce_sqlite_params(decode_sql_params(req.params_json))
        except (ValueError, TypeError, json.JSONDecodeError, InvalidOperation, binascii.Error) as exc:
            return DbRpcResp(ok=False, error_type="DataError", error_msg=str(exc))

        try:
            await self._ensure_ro_pool()
            ro_sem = self._get_worker_ro_sem(worker_id)
            async with ro_sem:
                slot = await self._ro_queue.get()
                slot.deadline_box[0] = time.monotonic() + _RO_QUERY_TIMEOUT_S
                slot_broken = False
                try:
                    cursor = await slot.conn.execute(req.sql, params)
                    try:
                        cols = [str(d[0]) for d in cursor.description] if cursor.description else []
                        rows_json = await _fetch_rows_bounded_json(cursor) if cols else "[]"
                        return DbRpcResp(
                            ok=True,
                            tx_id=0,
                            columns=cols,
                            rows_json=rows_json,
                            rowcount=cursor.rowcount,
                        )
                    finally:
                        await cursor.close()
                except asyncio.CancelledError:
                    slot_broken = True
                    await _safe_conn_op(slot.conn, "interrupt")
                    raise
                finally:
                    slot.deadline_box[0] = 0.0
                    if slot_broken:
                        await _safe_conn_op(slot.conn, "close")
                        if slot in self._ro_all:
                            self._ro_all.remove(slot)
                        try:
                            fresh = await self._create_ro_slot(_sqlite_ro_uri(self._resolve_db_path()))
                            self._ro_all.append(fresh)
                            self._ro_queue.put_nowait(fresh)
                        except (sqlite3.Error, OSError):
                            pass
                    else:
                        self._ro_queue.put_nowait(slot)
        except (sqlite3.Error, OverflowError, TypeError) as exc:
            et = "PermissionError" if "not authorized" in str(exc).lower() else type(exc).__name__
            return DbRpcResp(ok=False, error_type=et, error_msg=str(exc))
        except ValueError as exc:
            return DbRpcResp(ok=False, error_type="DbRpcPayloadTooLargeError", error_msg=str(exc))

    def _record_aborted(self, worker_id: str, tx_id: int, reason: str) -> None:
        self._aborted_txs[(worker_id, tx_id)] = reason
        if len(self._aborted_txs) > 256:
            oldest = next(iter(self._aborted_txs))
            self._aborted_txs.pop(oldest, None)

    def _unregister_tx(self, tx: _ActiveWriteTx) -> None:
        self._txs.pop(tx.tx_id, None)
        if tx.worker_id in self._worker_txs:
            self._worker_txs[tx.worker_id].discard(tx.tx_id)
        if tx.client_tx_key:
            self._client_key_to_tx.pop((tx.worker_id, tx.client_tx_key), None)

    async def _watchdog_abort(self, tx: _ActiveWriteTx, budget_s: float) -> None:
        try:
            await asyncio.sleep(budget_s)
        except asyncio.CancelledError:
            return
        if tx.closed:
            return
        tx.aborted_reason = f"ABORTED_TIMEOUT: write tx {tx.tx_id} exceeded budget {budget_s:.1f}s"
        self._record_aborted(tx.worker_id, tx.tx_id, tx.aborted_reason)
        logger.warning(
            t(
                "log.runtime.db_tx_timeout_abort",
                worker=tx.worker_id,
                tx_id=tx.tx_id,
                budget_s=f"{budget_s:.1f}",
            )
        )
        if tx.conn is not None:
            await _safe_conn_op(tx.conn, "interrupt")
        if tx.owner_task is not None and not tx.owner_task.done():
            tx.owner_task.cancel()

    async def _run_tx_sql(self, conn: aiosqlite.Connection, tx_id: int, cmd: _TxExecCmd) -> DbRpcResp:
        try:
            if cmd.many:
                if not isinstance(cmd.params, list):
                    return DbRpcResp(
                        ok=False, tx_id=tx_id, error_type="ValueError", error_msg="executemany expects list"
                    )
                many_rows: List[Union[Sequence[object], Dict[str, object]]] = []
                for row in cmd.params:
                    if isinstance(row, dict):
                        many_rows.append({str(k): _coerce_sqlite_param(v) for k, v in row.items()})
                    elif isinstance(row, (list, tuple)):
                        many_rows.append([_coerce_sqlite_param(v) for v in row])
                    else:
                        return DbRpcResp(
                            ok=False,
                            tx_id=tx_id,
                            error_type="TypeError",
                            error_msg=f"Invalid executemany row type: {type(row).__name__}",
                        )
                cursor = await conn.executemany(cmd.sql, many_rows)
            else:
                cursor = await conn.execute(cmd.sql, _coerce_sqlite_params(cmd.params))
            try:
                cols = [str(d[0]) for d in cursor.description] if cursor.description else []
                rows_json = await _fetch_rows_bounded_json(cursor) if cols else "[]"
                return DbRpcResp(
                    ok=True,
                    tx_id=tx_id,
                    columns=cols,
                    rows_json=rows_json,
                    rowcount=cursor.rowcount,
                    lastrowid=cursor.lastrowid,
                )
            finally:
                await cursor.close()
        except (sqlite3.Error, OverflowError, TypeError) as exc:
            et = "PermissionError" if "not authorized" in str(exc).lower() else type(exc).__name__
            return DbRpcResp(ok=False, tx_id=tx_id, error_type=et, error_msg=str(exc))
        except ValueError as exc:
            return DbRpcResp(ok=False, tx_id=tx_id, error_type="DbRpcPayloadTooLargeError", error_msg=str(exc))

    def _fail_pending_tx_cmds(self, tx: _ActiveWriteTx, active_cmd: Optional[_TxCmd]) -> None:
        err_type = "DatabaseWriteTimeout" if tx.aborted_reason else "OperationalError"
        err_msg = tx.aborted_reason or "Transaction closed"
        if active_cmd is not None and not active_cmd.fut.done():
            active_cmd.fut.set_result(DbRpcResp(ok=False, tx_id=tx.tx_id, error_type=err_type, error_msg=err_msg))
        while not tx.queue.empty():
            try:
                pending_cmd = tx.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not pending_cmd.fut.done():
                pending_cmd.fut.set_result(DbRpcResp(ok=False, tx_id=tx.tx_id, error_type=err_type, error_msg=err_msg))

    async def _tx_owner_loop(
        self,
        tx: _ActiveWriteTx,
        ready_fut: asyncio.Future[None],
        budget_s: float,
    ) -> None:
        """单一专属 Task 持有 SqliteWriteGate 与隔离写连接，并挂 C 层 set_authorizer。"""
        from gsuid_core.utils.database.bind import core_db

        active_cmd: Optional[_TxCmd] = None
        try:
            async with core_db.write_gate.hold(core=False, label=f"db_rpc:{tx.worker_id}"):
                conn = await aiosqlite.connect(str(self._resolve_db_path()), timeout=5.0, isolation_level=None)
                tx.conn = conn
                try:
                    await conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_MS}")
                    await conn.execute("PRAGMA synchronous=NORMAL")
                    await conn.execute("BEGIN IMMEDIATE")
                    await conn.set_authorizer(_make_sqlite_authorizer(readonly=False))
                except BaseException:
                    await _safe_conn_op(conn, "close")
                    tx.conn = None
                    raise
                if not ready_fut.done():
                    ready_fut.set_result(None)
                tx.watchdog_task = asyncio.create_task(
                    self._watchdog_abort(tx, budget_s),
                    name=f"db-tx-wd-{tx.tx_id}",
                )
                committed = False
                try:
                    while True:
                        cmd = await tx.queue.get()
                        active_cmd = cmd
                        if isinstance(cmd, _TxEndCmd):
                            if tx.aborted_reason:
                                if not cmd.fut.done():
                                    if not cmd.commit:
                                        cmd.fut.set_result(DbRpcResp(ok=True, tx_id=tx.tx_id))
                                    else:
                                        cmd.fut.set_result(
                                            DbRpcResp(
                                                ok=False,
                                                tx_id=tx.tx_id,
                                                error_type="DatabaseWriteTimeout",
                                                error_msg=tx.aborted_reason,
                                            )
                                        )
                                active_cmd = None
                                break
                            if tx.watchdog_task is not None and not tx.watchdog_task.done():
                                tx.watchdog_task.cancel()
                            try:
                                await conn.set_authorizer(None)
                                if cmd.commit:
                                    await conn.execute("COMMIT")
                                    committed = True
                                else:
                                    await conn.execute("ROLLBACK")
                                if not cmd.fut.done():
                                    cmd.fut.set_result(DbRpcResp(ok=True, tx_id=tx.tx_id))
                            except sqlite3.Error as exc:
                                if not cmd.fut.done():
                                    cmd.fut.set_result(
                                        DbRpcResp(
                                            ok=False,
                                            tx_id=tx.tx_id,
                                            error_type=type(exc).__name__,
                                            error_msg=str(exc),
                                        )
                                    )
                            active_cmd = None
                            break
                        if tx.aborted_reason:
                            if not cmd.fut.done():
                                cmd.fut.set_result(
                                    DbRpcResp(
                                        ok=False,
                                        tx_id=tx.tx_id,
                                        error_type="DatabaseWriteTimeout",
                                        error_msg=tx.aborted_reason,
                                    )
                                )
                            active_cmd = None
                            break
                        resp = await self._run_tx_sql(conn, tx.tx_id, cmd)
                        if not cmd.fut.done():
                            cmd.fut.set_result(resp)
                        active_cmd = None
                except asyncio.CancelledError:
                    await _safe_conn_op(conn, "interrupt")
                finally:
                    tx.closed = True
                    if tx.watchdog_task is not None and not tx.watchdog_task.done():
                        tx.watchdog_task.cancel()
                    self._unregister_tx(tx)
                    if not committed:
                        try:
                            await conn.set_authorizer(None)
                            await asyncio.wait_for(conn.execute("ROLLBACK"), timeout=_DRIVER_CLOSE_TIMEOUT_S)
                        except (sqlite3.Error, ValueError, RuntimeError, asyncio.TimeoutError):
                            await _safe_conn_op(conn, "rollback")
                    await _safe_conn_op(conn, "close")
                    tx.conn = None
                    self._fail_pending_tx_cmds(tx, active_cmd)
        except BaseException as exc:
            tx.closed = True
            self._unregister_tx(tx)
            self._fail_pending_tx_cmds(tx, active_cmd)
            if not ready_fut.done():
                ready_fut.set_exception(exc)

    async def _open_tx(self, worker_id: str, budget_s: float, client_tx_key: str = "") -> _ActiveWriteTx:
        active_cnt = len(self._worker_txs[worker_id]) if worker_id in self._worker_txs else 0
        if active_cnt >= _MAX_CONCURRENT_TX_PER_WORKER:
            raise WriteGateTimeout(
                f"Worker {worker_id} exceeded max concurrent write transactions ({_MAX_CONCURRENT_TX_PER_WORKER})"
            )
        self._tx_seq += 1
        tx_id = self._tx_seq
        eff_budget = _clamp_budget(budget_s)
        loop = asyncio.get_running_loop()
        ready_fut: asyncio.Future[None] = loop.create_future()
        tx = _ActiveWriteTx(
            tx_id=tx_id,
            worker_id=worker_id,
            queue=asyncio.Queue(),
            client_tx_key=client_tx_key,
        )
        self._txs[tx_id] = tx
        if worker_id not in self._worker_txs:
            self._worker_txs[worker_id] = set()
        self._worker_txs[worker_id].add(tx_id)
        if client_tx_key:
            self._client_key_to_tx[(worker_id, client_tx_key)] = tx_id
        tx.owner_task = asyncio.create_task(
            self._tx_owner_loop(tx, ready_fut, eff_budget),
            name=f"db-tx-owner-{tx_id}",
        )
        try:
            await ready_fut
        except BaseException:
            if not tx.owner_task.done():
                tx.owner_task.cancel()
                await asyncio.gather(tx.owner_task, return_exceptions=True)
            raise
        return tx

    async def handle_tx_exec(self, worker_id: str, req: DbTxExecReq) -> DbRpcResp:
        if self.db_type != "sqlite":
            return DbRpcResp(
                ok=False,
                tx_id=req.tx_id,
                error_type="NotImplementedError",
                error_msg="DB RPC isolation currently supports SQLite core_db only",
            )
        guard_err = validate_rpc_sql(req.sql)
        if guard_err is not None:
            return DbRpcResp(ok=False, tx_id=req.tx_id, error_type="PermissionError", error_msg=guard_err)
        try:
            params = decode_sql_params(req.params_json)
        except (ValueError, TypeError, json.JSONDecodeError, InvalidOperation, binascii.Error) as exc:
            return DbRpcResp(ok=False, tx_id=req.tx_id, error_type="DataError", error_msg=str(exc))

        tx: Optional[_ActiveWriteTx] = None
        if req.tx_id == 0:
            if req.client_tx_key:
                tkey = (worker_id, req.client_tx_key)
                if tkey in self._tombstone_keys:
                    self._tombstone_keys.pop(tkey, None)
                    return DbRpcResp(
                        ok=False,
                        error_type="OperationalError",
                        error_msg="Transaction already rolled back before open",
                    )
            if req.client_tx_key and (worker_id, req.client_tx_key) in self._client_key_to_tx:
                existing_tid = self._client_key_to_tx[(worker_id, req.client_tx_key)]
                tx = self._txs[existing_tid] if existing_tid in self._txs else None
            if tx is None:
                try:
                    tx = await self._open_tx(worker_id, req.budget_s, client_tx_key=req.client_tx_key)
                except WriteGateTimeout as exc:
                    return DbRpcResp(ok=False, error_type="WriteGateTimeout", error_msg=str(exc))
                except (sqlite3.Error, RuntimeError) as exc:
                    return DbRpcResp(ok=False, error_type=type(exc).__name__, error_msg=str(exc))
        else:
            tx = self._txs[req.tx_id] if req.tx_id in self._txs else None
            if tx is None:
                abort_key = (worker_id, req.tx_id)
                if abort_key in self._aborted_txs:
                    return DbRpcResp(
                        ok=False,
                        tx_id=req.tx_id,
                        error_type="DatabaseWriteTimeout",
                        error_msg=self._aborted_txs[abort_key],
                    )
                return DbRpcResp(
                    ok=False,
                    tx_id=req.tx_id,
                    error_type="OperationalError",
                    error_msg=f"Transaction {req.tx_id} not found or already aborted",
                )
            if tx.worker_id != worker_id:
                return DbRpcResp(
                    ok=False,
                    tx_id=req.tx_id,
                    error_type="OperationalError",
                    error_msg=f"Transaction {req.tx_id} not found or already aborted",
                )

        if tx.closed or tx.aborted_reason or tx.owner_task is None or tx.owner_task.done():
            return DbRpcResp(
                ok=False,
                tx_id=tx.tx_id,
                error_type="DatabaseWriteTimeout",
                error_msg=tx.aborted_reason or "Transaction closed",
            )

        sql_upper = " ".join(req.sql.strip().rstrip(";").upper().split())
        if sql_upper in (
            "BEGIN",
            "BEGIN TRANSACTION",
            "BEGIN DEFERRED",
            "BEGIN DEFERRED TRANSACTION",
            "BEGIN IMMEDIATE",
            "BEGIN IMMEDIATE TRANSACTION",
            "BEGIN EXCLUSIVE",
            "BEGIN EXCLUSIVE TRANSACTION",
        ):
            return DbRpcResp(ok=True, tx_id=tx.tx_id, rowcount=-1)

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[DbRpcResp] = loop.create_future()
        tx.queue.put_nowait(_TxExecCmd(sql=req.sql, params=params, many=req.many, fut=fut))
        return await fut

    async def handle_tx_end(self, worker_id: str, req: DbTxEndReq) -> DbRpcResp:
        resolved_tid = req.tx_id
        if resolved_tid == 0 and req.client_tx_key and (worker_id, req.client_tx_key) in self._client_key_to_tx:
            resolved_tid = self._client_key_to_tx[(worker_id, req.client_tx_key)]
        if resolved_tid == 0:
            if not req.commit and req.client_tx_key:
                self._tombstone_keys[(worker_id, req.client_tx_key)] = time.monotonic()
                if len(self._tombstone_keys) > 256:
                    oldest = next(iter(self._tombstone_keys))
                    self._tombstone_keys.pop(oldest, None)
            return DbRpcResp(ok=True, tx_id=0)
        tx = self._txs[resolved_tid] if resolved_tid in self._txs else None
        if tx is None:
            abort_key = (worker_id, resolved_tid)
            if not req.commit:
                self._aborted_txs.pop(abort_key, None)
                return DbRpcResp(ok=True, tx_id=resolved_tid)
            if abort_key in self._aborted_txs:
                reason = self._aborted_txs.pop(abort_key)
                return DbRpcResp(ok=False, tx_id=resolved_tid, error_type="DatabaseWriteTimeout", error_msg=reason)
            return DbRpcResp(
                ok=False,
                tx_id=resolved_tid,
                error_type="OperationalError",
                error_msg=f"Transaction {resolved_tid} not found or already closed",
            )
        if tx.worker_id != worker_id:
            return DbRpcResp(
                ok=False, tx_id=resolved_tid, error_type="PermissionError", error_msg="Cross-worker tx access denied"
            )
        if tx.closed or tx.owner_task is None or tx.owner_task.done():
            abort_key = (worker_id, tx.tx_id)
            if not req.commit:
                self._aborted_txs.pop(abort_key, None)
                return DbRpcResp(ok=True, tx_id=resolved_tid)
            if tx.aborted_reason:
                self._aborted_txs.pop(abort_key, None)
                return DbRpcResp(
                    ok=False, tx_id=resolved_tid, error_type="DatabaseWriteTimeout", error_msg=tx.aborted_reason
                )
            return DbRpcResp(
                ok=False,
                tx_id=resolved_tid,
                error_type="OperationalError",
                error_msg=f"Transaction {resolved_tid} already closed",
            )

        if not req.commit and tx.conn is None and tx.owner_task is not None and not tx.owner_task.done():
            tx.aborted_reason = "Transaction rolled back while awaiting write gate"
            tx.owner_task.cancel()
            await asyncio.gather(tx.owner_task, return_exceptions=True)
            return DbRpcResp(ok=True, tx_id=resolved_tid)

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[DbRpcResp] = loop.create_future()
        tx.queue.put_nowait(_TxEndCmd(commit=req.commit, fut=fut))
        resp = await fut
        if tx.owner_task is not None and not tx.owner_task.done():
            await asyncio.gather(tx.owner_task, return_exceptions=True)
        return resp

    async def execute_validated_migrations(self, worker_id: str, statements: Sequence[str]) -> Optional[str]:
        """在 SQLite 写闸门与 C 级 set_authorizer 保护下逐条校验并执行安全 DDL 迁移语句。"""
        if not statements:
            return None
        for stmt in statements:
            err = validate_migration_sql(stmt)
            if err is not None:
                return f"Migration rejected for {worker_id}: {err}"
        from gsuid_core.utils.database.bind import run_migration_statements
        from gsuid_core.utils.database.base_models import core_db

        if self.db_type == "sqlite":
            db_path = self._resolve_db_path()
            async with core_db.write_gate.hold(core=False, label=f"db_migration:{worker_id}"):
                conn = await aiosqlite.connect(str(db_path), isolation_level=None)
                try:
                    await conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_MS}")
                    await conn.execute("BEGIN IMMEDIATE")
                    await conn.set_authorizer(_make_sqlite_authorizer(readonly=False))
                    try:
                        for stmt in statements:
                            try:
                                await conn.execute(stmt)
                            except sqlite3.OperationalError as exc:
                                if "duplicate column name" not in str(exc).lower():
                                    raise
                        await conn.set_authorizer(None)
                        await conn.execute("COMMIT")
                    except Exception:
                        await conn.set_authorizer(None)
                        await _safe_conn_op(conn, "rollback")
                        raise
                finally:
                    await _safe_conn_op(conn, "close")
            return None

        if core_db.async_maker is None:
            return None
        await run_migration_statements(core_db.async_maker, statements)
        return None

    async def cleanup_worker(self, worker_id: str) -> int:
        tx_ids = list(self._worker_txs.pop(worker_id, set()))
        tasks: List[asyncio.Task[None]] = []
        cleaned = 0
        for tid in tx_ids:
            tx = self._txs[tid] if tid in self._txs else None
            if tx is not None:
                tx.aborted_reason = tx.aborted_reason or f"Worker {worker_id} disconnected"
                if tx.conn is not None:
                    await _safe_conn_op(tx.conn, "interrupt")
                if tx.owner_task is not None and not tx.owner_task.done():
                    tx.owner_task.cancel()
                    tasks.append(tx.owner_task)
                cleaned += 1
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return cleaned
