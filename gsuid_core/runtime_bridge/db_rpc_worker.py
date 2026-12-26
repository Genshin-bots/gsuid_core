"""Worker 侧 SQLAlchemy 2.0 DBAPI 游标级 RPC 适配器（Task 绑定写上下文 + 惰性升格 + 取消防孤儿）。"""

from __future__ import annotations

import re
import uuid
import asyncio
import sqlite3
import contextvars
from typing import List, Tuple, Optional, Sequence
from collections.abc import Generator

from sqlalchemy.pool import NullPool
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from gscore_sdk.wire.rpc_frames import DbRpcResp, DbTxEndReq, DbTxExecReq, DbQueryRoReq
from gscore_sdk.runtime.ipc_transport import MultiplexedRpcChannel
from gsuid_core.runtime_bridge.db_rpc_host import (
    _TABLE_REFLECTION_PRAGMAS,
    decode_sql_rows,
    encode_sql_params,
)

# 写事务上下文按 asyncio.Task 归属隔离，防止父任务 @with_session 内 gather 子任务继承导致自锁。
_WRITE_CTX_VAR: contextvars.ContextVar[Optional[Tuple[Optional[asyncio.Task[object]], bool, float]]] = (
    contextvars.ContextVar("_gscore_db_rpc_write_ctx", default=None)
)

_READ_ONLY_PREFIXES = ("SELECT", "WITH", "EXPLAIN", "PRAGMA")
_WRITE_PREFIXES = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "CREATE",
    "ALTER",
    "DROP",
    "VACUUM",
    "REINDEX",
    "ATTACH",
    "DETACH",
    "SAVEPOINT",
    "RELEASE",
    "ROLLBACK TO",
    "BEGIN IMMEDIATE",
    "BEGIN EXCLUSIVE",
)
_CTE_WRITE_RE = re.compile(r"\b(?:INSERT|UPDATE|DELETE|REPLACE|MERGE)\b", re.IGNORECASE)
_PRAGMA_HEAD_RE = re.compile(r"^PRAGMA\s+(?:[a-zA-Z0-9_]+\s*\.\s*)?([a-zA-Z0-9_]+)\s*(.*)$", re.IGNORECASE)


def _current_task_or_none() -> Optional[asyncio.Task[object]]:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def set_db_rpc_write_context(
    force_write: bool,
    budget_s: float = 10.0,
) -> contextvars.Token[Optional[Tuple[Optional[asyncio.Task[object]], bool, float]]]:
    owner = _current_task_or_none()
    return _WRITE_CTX_VAR.set((owner, force_write, budget_s))


def reset_db_rpc_write_context(
    token: contextvars.Token[Optional[Tuple[Optional[asyncio.Task[object]], bool, float]]],
) -> None:
    _WRITE_CTX_VAR.reset(token)


def _current_write_ctx() -> Tuple[bool, float]:
    val = _WRITE_CTX_VAR.get()
    if val is None:
        return False, 10.0
    owner, force_write, budget_s = val
    cur = _current_task_or_none()
    if owner is not None and cur is not None and owner is not cur:
        return False, 10.0
    return force_write, budget_s


def _strip_leading_comments(sql: str) -> str:
    s = sql.lstrip()
    while True:
        if s.startswith("--"):
            nl = s.find("\n")
            if nl == -1:
                return ""
            s = s[nl + 1 :].lstrip()
            continue
        if s.startswith("/*"):
            end = s.find("*/")
            if end == -1:
                return ""
            s = s[end + 2 :].lstrip()
            continue
        return s


def _is_write_sql(sql: str) -> bool:
    stripped = _strip_leading_comments(sql)
    if not stripped:
        return False
    upper = stripped.upper()
    if upper.startswith("PRAGMA"):
        m = _PRAGMA_HEAD_RE.match(stripped)
        if m is None:
            return True
        pname = m.group(1).lower()
        tail = m.group(2).strip()
        if pname in _TABLE_REFLECTION_PRAGMAS and not tail.startswith("="):
            return False
        return tail.startswith(("=", "("))
    for prefix in _WRITE_PREFIXES:
        if upper.startswith(prefix):
            return True
    if upper.startswith("WITH"):
        return bool(_CTE_WRITE_RE.search(stripped))
    return not upper.startswith(_READ_ONLY_PREFIXES)


def _raise_db_error(resp: DbRpcResp) -> None:
    et = resp.error_type
    msg = resp.error_msg
    if et == "IntegrityError":
        raise sqlite3.IntegrityError(msg)
    if et == "ProgrammingError":
        raise sqlite3.ProgrammingError(msg)
    if et == "InterfaceError":
        raise sqlite3.InterfaceError(msg)
    if et == "DataError":
        raise sqlite3.DataError(msg)
    if et == "WriteGateTimeout":
        from gsuid_core.utils.database.write_gate import WriteGateTimeout

        raise WriteGateTimeout(msg)
    if et == "DatabaseWriteTimeout":
        from gsuid_core.utils.database.base_models import DatabaseWriteTimeout

        raise DatabaseWriteTimeout(msg)
    if et == "OperationalError":
        raise sqlite3.OperationalError(msg)
    raise sqlite3.DatabaseError(f"{et}: {msg}")


class RpcAiosqliteCursor:
    """模拟 aiosqlite.Cursor，数据在 execute() 时一次性跨进程拉回，fetch 阶段零 IPC。"""

    def __init__(self, conn: "RpcAiosqliteConnection") -> None:
        self._conn = conn
        self.description: Optional[Tuple[Tuple[str, None, None, None, None, None, None], ...]] = None
        self.rowcount: int = -1
        self.lastrowid: Optional[int] = None
        self.arraysize: int = 1
        self._rows: List[Tuple[object, ...]] = []
        self._pos: int = 0

    def _apply_resp(self, resp: DbRpcResp) -> None:
        if not resp.ok:
            _raise_db_error(resp)
        if resp.columns:
            self.description = tuple((c, None, None, None, None, None, None) for c in resp.columns)
            self._rows = decode_sql_rows(resp.rows_json)
        else:
            self.description = None
            self._rows = []
        self._pos = 0
        self.rowcount = resp.rowcount
        self.lastrowid = resp.lastrowid

    async def execute(self, sql: str, parameters: object = ()) -> "RpcAiosqliteCursor":
        resp = await self._conn._exec_sql(sql, parameters, many=False)
        self._apply_resp(resp)
        return self

    async def executemany(self, sql: str, seq_of_parameters: Sequence[object]) -> "RpcAiosqliteCursor":
        resp = await self._conn._exec_sql(sql, list(seq_of_parameters), many=True)
        self._apply_resp(resp)
        return self

    async def fetchone(self) -> Optional[Tuple[object, ...]]:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    async def fetchmany(self, size: Optional[int] = None) -> List[Tuple[object, ...]]:
        n = self.arraysize if size is None else size
        if n <= 0:
            return []
        chunk = self._rows[self._pos : self._pos + n]
        self._pos += len(chunk)
        return chunk

    async def fetchall(self) -> List[Tuple[object, ...]]:
        chunk = self._rows[self._pos :]
        self._pos = len(self._rows)
        return chunk

    async def close(self) -> None:
        self._rows.clear()


class RpcAiosqliteConnection:
    """SQLAlchemy `sqlite+aiosqlite` 方言兼容连接对象（零本地文件锁，纯 IPC 转发）。"""

    daemon: bool = True

    def __init__(self, channel: MultiplexedRpcChannel) -> None:
        self._channel = channel
        self._tx_id: int = 0
        self._client_tx_key: str = uuid.uuid4().hex[:16]
        self._tx_started: bool = False
        self._query_only: bool = False
        self._closed: bool = False
        self.isolation_level: Optional[str] = None
        self.row_factory: Optional[object] = None
        self.total_changes: int = 0

    @property
    def in_transaction(self) -> bool:
        return self._tx_id > 0

    def __await__(self) -> Generator[object, None, "RpcAiosqliteConnection"]:
        async def _ready() -> "RpcAiosqliteConnection":
            return self

        return _ready().__await__()

    async def cursor(self) -> RpcAiosqliteCursor:
        return RpcAiosqliteCursor(self)

    async def create_function(self, *args: object, **kwargs: object) -> None:
        del args, kwargs

    async def _exec_sql(self, sql: str, params: object, *, many: bool) -> DbRpcResp:
        stripped = _strip_leading_comments(sql).strip()
        normalized = " ".join(stripped.rstrip(";").upper().split())
        if normalized.startswith("PRAGMA QUERY_ONLY") and ("=" in normalized or "(" in normalized):
            if "=" in normalized:
                rhs = normalized.split("=", 1)[-1].strip().strip("()")
            else:
                rhs = normalized.split("(", 1)[-1].strip().rstrip(")")
            self._query_only = rhs in ("ON", "1", "TRUE")
            return DbRpcResp(ok=True, tx_id=self._tx_id, rowcount=-1)
        if normalized.startswith(("PRAGMA BUSY_TIMEOUT", "PRAGMA SYNCHRONOUS", "PRAGMA CACHE_SIZE")):
            return DbRpcResp(ok=True, tx_id=self._tx_id, rowcount=-1)
        if normalized.startswith("PRAGMA READ_UNCOMMITTED") and "=" in normalized:
            return DbRpcResp(ok=True, tx_id=self._tx_id, rowcount=-1)
        if normalized in ("BEGIN", "BEGIN TRANSACTION", "BEGIN DEFERRED", "BEGIN DEFERRED TRANSACTION"):
            return DbRpcResp(ok=True, tx_id=self._tx_id, rowcount=-1)
        if normalized in ("COMMIT", "COMMIT TRANSACTION", "END", "END TRANSACTION"):
            await self.commit()
            return DbRpcResp(ok=True, tx_id=0, rowcount=-1)
        if normalized in ("ROLLBACK", "ROLLBACK TRANSACTION"):
            await self.rollback()
            return DbRpcResp(ok=True, tx_id=0, rowcount=-1)

        force_write, budget_s = _current_write_ctx()
        is_write = _is_write_sql(stripped) or many
        if self._query_only and is_write:
            raise sqlite3.OperationalError("attempt to write a readonly database")

        params_json = encode_sql_params(params if params is not None else [])
        # 路径 A：无活跃写事务且非写操作 → 1-RTT 宿主只读热池
        if self._tx_id == 0 and not force_write and not is_write:
            resp = await self._channel.request(DbQueryRoReq(sql=stripped, params_json=params_json, many=False))
            if not isinstance(resp, DbRpcResp):
                raise sqlite3.InterfaceError("Unexpected DB RPC response frame")
            return resp

        # 路径 B：写事务（RPC 超时大于 write_gate 20s + budget_s，防提前断连产生孤儿锁）
        self._tx_started = True
        rpc_timeout = max(60.0, budget_s + 25.0)
        resp = await self._channel.request(
            DbTxExecReq(
                tx_id=self._tx_id,
                sql=stripped,
                params_json=params_json,
                many=many,
                budget_s=budget_s,
                client_tx_key=self._client_tx_key,
            ),
            timeout=rpc_timeout,
        )
        if not isinstance(resp, DbRpcResp):
            raise sqlite3.InterfaceError("Unexpected DB RPC tx response frame")
        if resp.error_type == "DatabaseWriteTimeout":
            self._tx_id = 0
            self._tx_started = False
        elif resp.tx_id > 0:
            self._tx_id = resp.tx_id
        elif not resp.ok and self._tx_id == 0:
            self._tx_started = False
        return resp

    async def commit(self) -> None:
        if self._tx_id == 0 and not self._tx_started:
            return
        tid = self._tx_id
        ckey = self._client_tx_key
        resp = await self._channel.request(DbTxEndReq(tx_id=tid, commit=True, client_tx_key=ckey))
        self._tx_id = 0
        self._tx_started = False
        self._client_tx_key = uuid.uuid4().hex[:16]
        if isinstance(resp, DbRpcResp) and not resp.ok:
            _raise_db_error(resp)

    async def rollback(self) -> None:
        if self._tx_id == 0 and not self._tx_started:
            return
        tid = self._tx_id
        ckey = self._client_tx_key
        resp = await self._channel.request(DbTxEndReq(tx_id=tid, commit=False, client_tx_key=ckey))
        self._tx_id = 0
        self._tx_started = False
        self._client_tx_key = uuid.uuid4().hex[:16]
        if isinstance(resp, DbRpcResp) and not resp.ok:
            _raise_db_error(resp)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._tx_id > 0 or self._tx_started:
            try:
                await self.rollback()
            except (sqlite3.Error, ConnectionError, OSError):
                return


def create_rpc_async_engine(channel: MultiplexedRpcChannel) -> AsyncEngine:
    """构造挂载 RpcAiosqliteConnection 的 SQLAlchemy 2.0 异步引擎。"""

    async def _async_creator() -> RpcAiosqliteConnection:
        return RpcAiosqliteConnection(channel)

    return create_async_engine(
        "sqlite+aiosqlite:///",
        async_creator=_async_creator,
        poolclass=NullPool,
    )


def install_worker_core_db_rpc(channel: MultiplexedRpcChannel) -> async_sessionmaker[AsyncSession]:
    """将 Worker 进程内的 base_models 全局引擎透明切换为 DB RPC 代理（core_db 属性同步反映）。"""
    import gsuid_core.utils.database.base_models as bm

    rpc_engine = create_rpc_async_engine(channel)
    rpc_maker = async_sessionmaker(
        rpc_engine,
        expire_on_commit=False,
        close_resets_only=False,
        class_=AsyncSession,
    )
    bm.engine = rpc_engine
    bm.async_maker = rpc_maker
    bm._db_initialized = True
    bm._core_db_uses_rpc = True
    return rpc_maker
