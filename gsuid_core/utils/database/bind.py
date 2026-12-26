"""插件独立数据库绑定（DatabaseBind）与注册中心。

每个注册的插件库拥有独立的 AsyncEngine、async_sessionmaker、SqliteWriteGate、
只读信号量、嵌套写 ContextVar、MetaData 与 exec_list，与主库 GsData.db 物理隔离，
同时复用 GsCore 的 BaseIDModel 全系基类、@with_session/@with_read_session、
启动/热重载建表迁移与 WAL 在线热备还原能力。
"""

from __future__ import annotations

import os
import re
import time
import asyncio
import inspect
import sqlite3
import contextlib
import contextvars
from typing import TYPE_CHECKING, TypeVar, Callable, overload
from pathlib import Path
from collections.abc import Iterator, Sequence, Awaitable, AsyncIterator
from typing_extensions import ParamSpec, Concatenate

from sqlmodel import SQLModel
from sqlalchemy import MetaData, text, event
from sqlmodel.main import SQLModelMetaclass
from sqlalchemy.exc import SQLAlchemyError, OperationalError
from sqlalchemy.orm import registry
from sqlalchemy.pool import NullPool
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.utils.path_safety import is_under_root
from gsuid_core.utils.database.write_gate import SqliteWriteGate

if TYPE_CHECKING:
    from gsuid_core.utils.database.base_models import BaseIDModel

_P = ParamSpec("_P")
_R = TypeVar("_R")
_SelfT = TypeVar("_SelfT")
_BaseT = TypeVar("_BaseT", bound="BaseIDModel")

_BIND_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
_SQLITE_SIDECAR_SUFFIXES: tuple[str, ...] = ("-wal", "-shm", "-journal")
_SLOW_MIGRATION_WARN_SECONDS: float = 0.5


class WriteBinding:
    """单任务内的嵌套写会话锚点（按 DatabaseBind 独立隔离）。"""

    __slots__ = ("session", "owner")

    def __init__(self, session: AsyncSession, owner: object) -> None:
        self.session = session
        self.owner = owner


def infer_db_type(dsn: str) -> str:
    """从 SQLAlchemy 异步连接串推断后端类型（报错仅回显 scheme，不泄露凭据）。"""
    stripped = dsn.strip()
    lower = stripped.lower()
    if lower.startswith("sqlite"):
        return "sqlite"
    if lower.startswith(("postgresql", "postgres")):
        return "postgresql"
    if lower.startswith(("mysql", "mariadb")):
        return "mysql"
    raw_scheme = stripped.split(":", 1)[0] if ":" in stripped else "<missing-scheme>"
    safe_scheme = raw_scheme[:32] if raw_scheme else "<empty>"
    raise ValueError(f"无法从连接串识别数据库类型（scheme={safe_scheme!r}）")


def paths_equal(a: Path, b: Path) -> bool:
    """跨平台路径相等判断（Windows 大小写不敏感）。"""
    ra = str(a.resolve())
    rb = str(b.resolve())
    if os.name == "nt":
        return ra.casefold() == rb.casefold()
    return ra == rb


def is_sidecar_of(candidate: Path, db_path: Path) -> bool:
    """判断 candidate 是否为指定 SQLite 文件同目录下的 -wal/-shm/-journal 边车。"""
    if not paths_equal(candidate.parent, db_path.parent):
        return False
    cname = candidate.name.casefold() if os.name == "nt" else candidate.name
    base = db_path.name.casefold() if os.name == "nt" else db_path.name
    return any(cname == base + suffix for suffix in _SQLITE_SIDECAR_SUFFIXES)


def _module_belongs_to_plugin(module_name: str, plugin_name: str) -> bool:
    return (
        module_name == plugin_name
        or module_name.startswith(f"{plugin_name}.")
        or f".{plugin_name}." in module_name
        or module_name.endswith(f".{plugin_name}")
    )


def _ensure_extend_existing(cls: type) -> None:
    """为派生模型自动合并 extend_existing=True，确保插件热重载重导表模型不冲突。"""
    ns = cls.__dict__
    raw: object = ns["__table_args__"] if "__table_args__" in ns else None
    if raw is None:
        type.__setattr__(cls, "__table_args__", {"extend_existing": True})
        return
    if isinstance(raw, dict):
        if "extend_existing" not in raw:
            merged_dict: dict[str, object] = {str(k): v for k, v in raw.items()}
            merged_dict["extend_existing"] = True
            type.__setattr__(cls, "__table_args__", merged_dict)
        return
    if isinstance(raw, tuple):
        items: tuple[object, ...] = tuple(raw)
        if items and isinstance(items[-1], dict):
            tail = items[-1]
            if "extend_existing" not in tail:
                merged_tail: dict[str, object] = {str(k): v for k, v in tail.items()}
                merged_tail["extend_existing"] = True
                type.__setattr__(cls, "__table_args__", (*items[:-1], merged_tail))
        else:
            type.__setattr__(cls, "__table_args__", (*items, {"extend_existing": True}))


class _BoundSQLModelMetaclass(SQLModelMetaclass):
    """派生插件库模型元类：在建表前自动合并 extend_existing=True 兼容热重载。"""

    def __init__(
        cls,
        classname: str,
        bases: tuple[type, ...],
        dict_: dict[str, object],
        **kw: object,
    ) -> None:
        _ensure_extend_existing(cls)
        super().__init__(classname, bases, dict_, **kw)


async def run_migration_statements(
    maker: async_sessionmaker[AsyncSession],
    statements: Sequence[str],
) -> None:
    """逐条幂等执行迁移 SQL 并记录慢语句告警（主库与插件独立库共用）。"""
    if not statements:
        return
    started_all = time.perf_counter()
    slow_count = 0
    async with maker() as session:
        for stmt in statements:
            started = time.perf_counter()
            try:
                await session.execute(text(stmt))
                await session.commit()
            except SQLAlchemyError:
                await session.rollback()
            elapsed = time.perf_counter() - started
            if elapsed >= _SLOW_MIGRATION_WARN_SECONDS:
                slow_count += 1
                sql_preview = " ".join(stmt.split())[:120]
                logger.warning(
                    i18n_t(
                        "log.database.slow_migration_sql",
                        elapsed=f"{elapsed:.2f}",
                        sql=sql_preview,
                    )
                )
    total_elapsed = time.perf_counter() - started_all
    if total_elapsed >= _SLOW_MIGRATION_WARN_SECONDS:
        logger.warning(
            i18n_t(
                "log.database.trans_adapter_slow",
                elapsed=f"{total_elapsed:.2f}",
                count=len(statements),
                slow_count=slow_count,
            )
        )


class DatabaseBind:
    """单个数据库绑定实例（主库 GsData.db 或插件独立库）。"""

    def __init__(
        self,
        name: str,
        *,
        db_type: str,
        db_path: Path | None = None,
        dsn: str = "",
        metadata: MetaData | None = None,
        exec_list: list[str] | None = None,
        write_gate: SqliteWriteGate | None = None,
        write_session_var: contextvars.ContextVar[WriteBinding | None] | None = None,
        read_concurrency: int = 24,
        pool_size: int | None = None,
        pool_recycle: int | None = None,
        echo: bool = False,
        is_core: bool = False,
        owner_module: str = "",
    ) -> None:
        self.name = name
        self.is_core = is_core
        self.owner_module = owner_module
        self._db_type = db_type.lower()
        self._db_path = db_path.resolve() if db_path is not None else None
        self._dsn = dsn
        self._metadata = metadata if metadata is not None else MetaData()
        self._orm_registry = registry(metadata=self._metadata)
        self._exec_list = exec_list if exec_list is not None else []
        self._write_gate = write_gate if write_gate is not None else SqliteWriteGate()
        self._write_session_var: contextvars.ContextVar[WriteBinding | None] = (
            write_session_var
            if write_session_var is not None
            else contextvars.ContextVar(f"gsuid_db_write_session_{name}", default=None)
        )
        self._read_concurrency = max(1, read_concurrency)
        self._pool_size = pool_size
        self._pool_recycle = pool_recycle
        self._echo = echo
        self._engine: AsyncEngine | None = None
        self._async_maker: async_sessionmaker[AsyncSession] | None = None
        self._read_semaphore: asyncio.Semaphore | None = None
        self._init_lock = asyncio.Lock()
        self._initialized = False
        self._backup_hint_registered = False
        self._created_tables: set[str] = set()
        self._applied_migrations: set[str] = set()
        self._cached_base_models: dict[type[BaseIDModel], type[BaseIDModel]] = {}

    @property
    def db_type(self) -> str:
        return self._db_type

    @property
    def db_path(self) -> Path | None:
        return self._db_path

    @property
    def dsn(self) -> str:
        return self._dsn

    @property
    def metadata(self) -> MetaData:
        return self._metadata

    @property
    def exec_list(self) -> list[str]:
        return self._exec_list

    @property
    def write_gate(self) -> SqliteWriteGate:
        return self._write_gate

    @property
    def write_session_var(self) -> contextvars.ContextVar[WriteBinding | None]:
        return self._write_session_var

    @property
    def engine(self) -> AsyncEngine | None:
        return self._engine

    @property
    def async_maker(self) -> async_sessionmaker[AsyncSession] | None:
        return self._async_maker

    @property
    def read_semaphore(self) -> asyncio.Semaphore | None:
        return self._read_semaphore

    @property
    def initialized(self) -> bool:
        return self._initialized

    def has_pending_tables(self) -> bool:
        """是否存在尚未执行过 create_all 的新注册表模型。"""
        return bool(set(self.metadata.tables.keys()) - self._created_tables)

    def has_pending_migrations(self) -> bool:
        """是否存在尚未在本引擎生命周期内执行过的迁移 SQL。"""
        return any(stmt not in self._applied_migrations for stmt in self.exec_list)

    def needs_setup(self) -> bool:
        """运行期热安装/热重载后是否需要补跑初始化、建表或增量迁移。"""
        return (not self.initialized) or self.has_pending_tables() or self.has_pending_migrations()

    def belongs_to_plugin(self, plugin_name: str) -> bool:
        """判断本插件库是否由指定插件模块注册。"""
        return bool(self.owner_module) and _module_belongs_to_plugin(self.owner_module, plugin_name)

    def unregister_backup_hint(self) -> None:
        """清理本插件库向备份建议表登记的条目。"""
        if not self._backup_hint_registered:
            return
        from gsuid_core.utils.backup import hints as backup_hints

        backup_hints.unregister_backup_paths(self.name)
        self._backup_hint_registered = False

    def owned_write_session(self) -> AsyncSession | None:
        """当前协程任务正持有本库写会话时返回它，子任务不共享父会话。"""
        active = self.write_session_var.get()
        if active is None:
            return None
        if asyncio.current_task() is not active.owner:
            return None
        return active.session

    async def init(self) -> None:
        """幂等初始化本库连接引擎（SQLite 自动执行延迟还原 + WAL + NullPool）。"""
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            from gsuid_core.utils.database import base_models

            if self._db_type == "sqlite":
                if self._db_path is None:
                    raise ValueError(f"SQLite DatabaseBind({self.name}) 缺少 db_path")
                self._db_path.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(
                    base_models.apply_pending_db_restore,
                    self._db_path,
                    archive_tag=self.name,
                )
                await asyncio.to_thread(base_models._enable_sqlite_wal, str(self._db_path))
                url = self._dsn or f"sqlite+aiosqlite:///{self._db_path.as_posix()}"
                eng = create_async_engine(
                    url,
                    echo=self._echo,
                    poolclass=NullPool,
                    connect_args={
                        "check_same_thread": False,
                        "timeout": base_models._SQLITE_TIMEOUT_S,
                    },
                )
                event.listens_for(eng.sync_engine, "connect")(base_models._set_sqlite_connect_pragmas)
                self._read_semaphore = asyncio.Semaphore(self._read_concurrency)
            else:
                if not self._dsn:
                    raise ValueError(f"DatabaseBind({self.name}) 缺少 dsn")
                pool_sz = self._pool_size if self._pool_size is not None else base_models.db_pool_size
                pool_rec = self._pool_recycle if self._pool_recycle is not None else base_models.db_pool_recycle
                if pool_sz is not None:
                    eng = create_async_engine(
                        self._dsn,
                        echo=self._echo,
                        pool_size=pool_sz,
                        max_overflow=10,
                        pool_timeout=30,
                        pool_recycle=pool_rec,
                    )
                else:
                    eng = create_async_engine(
                        self._dsn,
                        echo=self._echo,
                        max_overflow=10,
                        pool_timeout=30,
                        pool_recycle=pool_rec,
                    )
                self._read_semaphore = None

            self._engine = eng
            self._async_maker = async_sessionmaker(
                eng,
                expire_on_commit=False,
                close_resets_only=False,
                class_=AsyncSession,
            )
            self._created_tables.clear()
            self._applied_migrations.clear()
            self._initialized = True

    async def create_tables(self) -> None:
        """在独立引擎上创建绑定到本库 MetaData 的所有表。"""
        eng = self.engine
        if eng is None:
            raise RuntimeError(f"DatabaseBind({self.name}) 尚未初始化，无法建表")
        table_names = set(self.metadata.tables.keys())
        if not table_names:
            return
        async with eng.begin() as conn:
            await conn.run_sync(self.metadata.create_all)
        self._created_tables.update(table_names)

    async def run_migrations(self) -> None:
        """对本库 exec_list 去重并幂等执行尚未应用的迁移语句。"""
        stmts = self.exec_list
        if not stmts:
            return
        deduped = list(dict.fromkeys(stmts))
        stmts[:] = deduped
        pending = [stmt for stmt in deduped if stmt not in self._applied_migrations]
        if not pending:
            return
        maker = self.async_maker
        if maker is None:
            raise RuntimeError(f"DatabaseBind({self.name}) 尚未初始化，无法执行迁移")
        await run_migration_statements(maker, pending)
        self._applied_migrations.update(pending)

    async def dispose(self) -> None:
        """释放本库引擎并复位初始化与建表迁移状态。"""
        eng = self._engine
        self._engine = None
        self._async_maker = None
        self._read_semaphore = None
        self._initialized = False
        self._created_tables.clear()
        self._applied_migrations.clear()
        if eng is not None:
            await eng.dispose()

    @overload
    def make_base_model(self) -> type[BaseIDModel]: ...

    @overload
    def make_base_model(self, base: type[_BaseT]) -> type[_BaseT]: ...

    def make_base_model(self, base: type[BaseIDModel] | None = None) -> type[BaseIDModel]:
        """返回绑定到本库独立 MetaData 的模型基类（支持 BaseIDModel 全系非表基类并按类缓存）。"""
        from gsuid_core.utils.database.base_models import BaseIDModel

        target_base: type[BaseIDModel] = BaseIDModel if base is None else base
        if not isinstance(target_base, type) or not issubclass(target_base, BaseIDModel):
            raise TypeError("make_base_model 仅支持 BaseIDModel 及其非表子类")
        if "__table__" in target_base.__dict__:
            raise TypeError(f"make_base_model 不能以实体表模型 {target_base.__name__} 作为基类")

        if target_base in self._cached_base_models:
            return self._cached_base_models[target_base]

        meta_cls: type[type] = _BoundSQLModelMetaclass
        bound_raw: object = meta_cls(
            f"{self.name}_{target_base.__name__}",
            (target_base,),
            {
                "__db_bind__": self,
                "metadata": self.metadata,
            },
            registry=self._orm_registry,
        )
        assert isinstance(bound_raw, type) and issubclass(bound_raw, BaseIDModel)
        self._cached_base_models[target_base] = bound_raw
        return bound_raw

    def with_session(
        self,
        func: Callable[Concatenate[_SelfT, AsyncSession, _P], Awaitable[_R]],
    ) -> Callable[Concatenate[_SelfT, _P], Awaitable[_R]]:
        from gsuid_core.utils.database import base_models

        return base_models._session_wrapper(func, read_only=False, bind=self)

    def with_session_budget(
        self,
        budget_s: float,
    ) -> Callable[
        [Callable[Concatenate[_SelfT, AsyncSession, _P], Awaitable[_R]]],
        Callable[Concatenate[_SelfT, _P], Awaitable[_R]],
    ]:
        from gsuid_core.utils.database import base_models

        def deco(
            func: Callable[Concatenate[_SelfT, AsyncSession, _P], Awaitable[_R]],
        ) -> Callable[Concatenate[_SelfT, _P], Awaitable[_R]]:
            return base_models._session_wrapper(func, read_only=False, budget_s=budget_s, bind=self)

        return deco

    def with_read_session(
        self,
        func: Callable[Concatenate[_SelfT, AsyncSession, _P], Awaitable[_R]],
    ) -> Callable[Concatenate[_SelfT, _P], Awaitable[_R]]:
        from gsuid_core.utils.database import base_models

        return base_models._session_wrapper(func, read_only=True, bind=self)

    @contextlib.asynccontextmanager
    async def write_session(
        self,
        *,
        label: str = "write_session",
        budget_s: float | None = None,
        immediate: bool = False,
    ) -> AsyncIterator[AsyncSession]:
        """受控写会话：正常退出自动 commit（嵌套释放 savepoint），异常自动回滚。

        调用方在块内仅按需 ``await session.flush()``，勿手动 ``commit()``。
        SQLite 下占独立写闸门并启用超时看门狗，保留外部任务取消语义；
        非 SQLite 后端不加 SQLite 写闸门与 10s 写预算。
        """
        from gsuid_core.utils.database import base_models

        active = self.owned_write_session()
        if active is not None:
            async with active.begin_nested():
                yield active
            return

        maker = self.async_maker
        if maker is None:
            raise RuntimeError(f"DatabaseBind({self.name}) 尚未初始化")

        if self.db_type != "sqlite":
            async with maker() as session:
                token: contextvars.Token[WriteBinding | None] | None = None
                current = asyncio.current_task()
                if current is not None:
                    token = self.write_session_var.set(WriteBinding(session, current))
                try:
                    yield session
                    await session.commit()
                except BaseException:
                    await session.rollback()
                    raise
                finally:
                    if token is not None:
                        self.write_session_var.reset(token)
            return

        write_budget = base_models._WRITE_BUDGET_S if budget_s is None else budget_s

        if self.is_core and base_models._core_db_uses_rpc:
            from gsuid_core.runtime_bridge.db_rpc_worker import (
                set_db_rpc_write_context,
                reset_db_rpc_write_context,
            )

            rpc_tok = set_db_rpc_write_context(True, write_budget)
            try:
                async with maker() as session:
                    token = None
                    current = asyncio.current_task()
                    if current is not None:
                        token = self.write_session_var.set(WriteBinding(session, current))
                    try:
                        yield session
                        await session.commit()
                    except BaseException:
                        await session.rollback()
                        raise
                    finally:
                        if token is not None:
                            self.write_session_var.reset(token)
            finally:
                reset_db_rpc_write_context(rpc_tok)
            return

        async with self.write_gate.hold(core=self.is_core, label=label):
            lease = base_models._SqliteDriverLease()
            session = maker()
            token = None
            current = asyncio.current_task()
            base_cancels = current.cancelling() if current is not None else 0
            if current is not None:
                token = self.write_session_var.set(WriteBinding(session, current))
            timed_out = False
            committed = False
            hung_interrupt: asyncio.Task[None] | None = None
            watchdog: asyncio.Task[None] | None = None

            try:
                async with asyncio.timeout(None) as deadline_cm:

                    async def _watchdog() -> None:
                        nonlocal timed_out, hung_interrupt
                        await asyncio.sleep(write_budget)
                        if committed:
                            return
                        timed_out = True
                        driver = lease.connection
                        if driver is not None:
                            # 先中断阻塞在工作线程的 C 层 SQL，避免后续 close 永久挂死。
                            hung_interrupt = await base_models._run_driver_op(
                                "interrupt",
                                base_models._interrupt_driver(driver),
                            )
                        if not committed:
                            deadline_cm.reschedule(asyncio.get_running_loop().time())

                    watchdog = asyncio.create_task(_watchdog(), name=f"db-write-watchdog:{label}")

                    async def _prepare_sqlite_tx() -> None:
                        await base_models._capture_sqlite_driver(session, lease)
                        if immediate:
                            await session.execute(text("BEGIN IMMEDIATE"))

                    try:
                        await base_models._retry_db(_prepare_sqlite_tx)
                        yield session
                        await session.commit()
                        committed = True
                    finally:
                        if not watchdog.done():
                            watchdog.cancel()
                await asyncio.gather(watchdog, return_exceptions=True)
            except BaseException as exc:
                if watchdog is not None:
                    await asyncio.gather(watchdog, return_exceptions=True)
                externally_cancelled = (
                    isinstance(exc, asyncio.CancelledError)
                    and current is not None
                    and current.cancelling() > base_cancels
                )
                is_timeout_exc = isinstance(exc, (TimeoutError, asyncio.CancelledError)) or (
                    isinstance(exc, (OperationalError, sqlite3.OperationalError)) and "interrupted" in str(exc).lower()
                )
                if timed_out and not committed and not externally_cancelled and is_timeout_exc:
                    message = i18n_t(
                        "log.database.write_timeout",
                        budget=base_models._budget_label(write_budget),
                        operation=label,
                    )
                    logger.error(message)
                    raise base_models.DatabaseWriteTimeout(message) from None
                if hung_interrupt is None or hung_interrupt.done():
                    await base_models._run_driver_op("rollback", session.rollback())
                raise
            finally:
                if token is not None:
                    self.write_session_var.reset(token)
                interrupt_hung = hung_interrupt is not None and not hung_interrupt.done()
                if not interrupt_hung:
                    if timed_out and not committed:
                        driver = lease.connection
                        if driver is not None:
                            await base_models._close_driver_bounded(driver)
                    await base_models._run_driver_op("close", session.close())

    @contextlib.asynccontextmanager
    async def read_session(self) -> AsyncIterator[AsyncSession]:
        """显式只读会话：不占写闸门，SQLite 自动设 query_only=ON 并在退出时复位。"""
        active = self.owned_write_session()
        if active is not None:
            yield active
            return

        maker = self.async_maker
        if maker is None:
            raise RuntimeError(f"DatabaseBind({self.name}) 尚未初始化")

        is_sqlite = self.db_type == "sqlite"
        sem = self.read_semaphore

        @contextlib.asynccontextmanager
        async def _read_ctx() -> AsyncIterator[None]:
            if is_sqlite and sem is not None:
                async with sem:
                    yield
            else:
                yield

        async with _read_ctx():
            async with maker() as session:
                marked_read = False
                try:
                    if is_sqlite:
                        await session.execute(text("PRAGMA query_only=ON"))
                        marked_read = True
                    yield session
                finally:
                    if marked_read:
                        await session.execute(text("PRAGMA query_only=OFF"))

    @contextlib.contextmanager
    def override_for_test(
        self,
        engine: AsyncEngine,
        *,
        db_type: str = "sqlite",
        db_path: Path | None = None,
    ) -> Iterator[None]:
        """单测隔离覆写本库引擎（退出自动还原，不影响主库或其他插件库）。"""
        prev_engine = self._engine
        prev_maker = self._async_maker
        prev_type = self._db_type
        prev_path = self._db_path
        prev_sem = self._read_semaphore
        prev_init = self._initialized
        prev_created = set(self._created_tables)
        prev_applied = set(self._applied_migrations)

        self._engine = engine
        self._async_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            close_resets_only=False,
            class_=AsyncSession,
        )
        self._db_type = db_type.lower()
        self._db_path = db_path.resolve() if db_path is not None else None
        self._read_semaphore = None
        self._created_tables.clear()
        self._applied_migrations.clear()
        self._initialized = True
        try:
            yield
        finally:
            self._engine = prev_engine
            self._async_maker = prev_maker
            self._db_type = prev_type
            self._db_path = prev_path
            self._read_semaphore = prev_sem
            self._created_tables = prev_created
            self._applied_migrations = prev_applied
            self._initialized = prev_init


class _CoreDatabaseBind(DatabaseBind):
    """主库 GsData.db 的动态代理绑定：保持对 base_models 全局变量与单测 monkeypatch 100% 兼容。"""

    def __init__(self) -> None:
        super().__init__(
            "core",
            db_type="sqlite",
            metadata=SQLModel.metadata,
            is_core=True,
        )

    @property
    def db_type(self) -> str:
        from gsuid_core.utils.database import base_models

        return base_models._db_type

    @property
    def db_path(self) -> Path | None:
        from gsuid_core.utils.database import base_models

        if base_models._db_type != "sqlite":
            return None
        return base_models.DB_PATH

    @property
    def dsn(self) -> str:
        from gsuid_core.utils.database import base_models

        return base_models.finally_url

    @property
    def exec_list(self) -> list[str]:
        from gsuid_core.utils.database import startup

        return startup.exec_list

    @property
    def engine(self) -> AsyncEngine | None:
        from gsuid_core.utils.database import base_models

        eng: object = base_models.engine
        return eng if isinstance(eng, AsyncEngine) else None

    @property
    def async_maker(self) -> async_sessionmaker[AsyncSession] | None:
        from gsuid_core.utils.database import base_models

        return base_models.async_maker

    @property
    def write_gate(self) -> SqliteWriteGate:
        from gsuid_core.utils.database import base_models

        return base_models.sqlite_write_gate

    @property
    def read_semaphore(self) -> asyncio.Semaphore | None:
        from gsuid_core.utils.database import base_models

        return base_models.sqlite_read_semaphore

    @property
    def write_session_var(self) -> contextvars.ContextVar[WriteBinding | None]:
        from gsuid_core.utils.database import base_models

        return base_models._write_session

    @property
    def initialized(self) -> bool:
        from gsuid_core.utils.database import base_models

        return base_models._db_initialized

    async def init(self) -> None:
        from gsuid_core.utils.database import base_models

        await base_models.init_database()

    async def dispose(self) -> None:
        from gsuid_core.utils.database import base_models

        eng: object = base_models.engine
        base_models.engine = ""
        base_models.sqlite_read_semaphore = None
        base_models._db_initialized = False
        self._created_tables.clear()
        self._applied_migrations.clear()
        if isinstance(eng, AsyncEngine):
            await eng.dispose()

    @contextlib.contextmanager
    def override_for_test(
        self,
        engine: AsyncEngine,
        *,
        db_type: str = "sqlite",
        db_path: Path | None = None,
    ) -> Iterator[None]:
        from gsuid_core.utils.database import base_models

        prev_engine: object = base_models.engine
        prev_maker = base_models.async_maker
        prev_type = base_models._db_type
        prev_path = base_models.DB_PATH
        prev_sem = base_models.sqlite_read_semaphore
        prev_init = base_models._db_initialized
        prev_created = set(self._created_tables)
        prev_applied = set(self._applied_migrations)

        base_models.engine = engine
        base_models.async_maker = async_sessionmaker(
            engine,
            expire_on_commit=False,
            close_resets_only=False,
            class_=AsyncSession,
        )
        base_models._db_type = db_type.lower()
        if db_path is not None:
            base_models.DB_PATH = db_path.resolve()
        base_models.sqlite_read_semaphore = None
        self._created_tables.clear()
        self._applied_migrations.clear()
        base_models._db_initialized = True
        try:
            yield
        finally:
            base_models.engine = prev_engine
            base_models.async_maker = prev_maker
            base_models._db_type = prev_type
            base_models.DB_PATH = prev_path
            base_models.sqlite_read_semaphore = prev_sem
            self._created_tables = prev_created
            self._applied_migrations = prev_applied
            base_models._db_initialized = prev_init


core_db: DatabaseBind = _CoreDatabaseBind()
_PLUGIN_BINDS: dict[str, DatabaseBind] = {}
_AUX_LIVE_SQLITE_PATHS: dict[str, Path] = {}


def _resolve_sqlite_path_from_dsn(clean_name: str, clean_dsn: str) -> Path:
    url = make_url(clean_dsn)
    db_file = url.database
    is_mem_query = False
    for key, val in url.query.items():
        if key.lower() != "mode":
            continue
        if isinstance(val, tuple):
            if any(item.lower() == "memory" for item in val):
                is_mem_query = True
        elif val.lower() == "memory":
            is_mem_query = True
    if not db_file or db_file == ":memory:" or db_file.lower().startswith("file::memory:") or is_mem_query:
        raise ValueError(f"register_plugin_database({clean_name!r}) 的 SQLite dsn 必须指向持久化文件路径")
    if db_file.lower().startswith("file:"):
        raise ValueError(
            f"register_plugin_database({clean_name!r}) 不支持 SQLite file: URI，请改传 sqlite_path 或普通文件路径 dsn"
        )
    return Path(db_file).resolve()


def _sqlite_dsn_matches(dsn_a: str, dsn_b: str) -> bool:
    url_a = make_url(dsn_a)
    url_b = make_url(dsn_b)
    return url_a.drivername.lower() == url_b.drivername.lower() and url_a.query == url_b.query


def _validate_sqlite_path_exclusive(clean_name: str, resolved_path: Path) -> None:
    """禁止插件绑定占用主库 GsData.db 或与其他插件绑定共享同一物理 SQLite 文件。"""
    from gsuid_core.utils.database import base_models

    if paths_equal(resolved_path, base_models.DB_PATH):
        raise ValueError(f"register_plugin_database({clean_name!r}) 不能指向主库路径 {base_models.DB_PATH}")
    for other_name, other_bind in _PLUGIN_BINDS.items():
        if other_name == clean_name:
            continue
        if other_bind.db_type == "sqlite" and other_bind.db_path is not None:
            if paths_equal(other_bind.db_path, resolved_path):
                raise ValueError(
                    f"register_plugin_database({clean_name!r}) 的 SQLite 路径已被 {other_name!r} 占用，"
                    "禁止多绑定共享同一物理文件"
                )
    for aux_name, aux_path in _AUX_LIVE_SQLITE_PATHS.items():
        if paths_equal(aux_path, resolved_path):
            raise ValueError(
                f"register_plugin_database({clean_name!r}) 的 SQLite 路径已被核心索引库 {aux_name!r} 占用，"
                "禁止多绑定共享同一物理文件"
            )


def _ensure_backup_hint(
    bind: DatabaseBind,
    *,
    register_backup: bool,
    backup_desc: str,
) -> None:
    if bind.db_type != "sqlite" or bind.db_path is None:
        return
    if not register_backup:
        bind.unregister_backup_hint()
        return
    from gsuid_core.utils.backup import hints as backup_hints

    if is_under_root(bind.db_path, backup_hints.gs_data_path) and not paths_equal(
        bind.db_path, backup_hints.gs_data_path
    ):
        backup_hints.register_backup_path(
            bind.name,
            bind.db_path,
            "user_data",
            backup_desc or f"{bind.name} 插件独立数据库",
        )
        bind._backup_hint_registered = True


def _caller_module_name() -> str:
    frame = inspect.currentframe()
    try:
        caller = frame.f_back.f_back if frame is not None and frame.f_back is not None else None
        if caller is None:
            return ""
        name: object = caller.f_globals["__name__"] if "__name__" in caller.f_globals else ""
        return name if isinstance(name, str) else ""
    finally:
        del frame


def register_plugin_database(
    name: str,
    *,
    sqlite_path: Path | None = None,
    dsn: str = "",
    read_concurrency: int = 24,
    pool_size: int | None = None,
    pool_recycle: int | None = None,
    echo: bool = False,
    register_backup: bool = True,
    backup_desc: str = "",
) -> DatabaseBind:
    """为插件注册一个独立的数据库绑定实例（同名同配置幂等返回）。"""
    clean_name = name.strip()
    if clean_name == "core" or not _BIND_NAME_RE.fullmatch(clean_name):
        raise ValueError(f"非法的插件数据库名称 {name!r}（需匹配 ^[a-z][a-z0-9_-]{{1,63}}$ 且不能为 'core'）")

    clean_dsn = dsn.strip()
    resolved_path: Path | None = None
    if clean_dsn:
        resolved_type = infer_db_type(clean_dsn)
        if resolved_type == "sqlite":
            dsn_path = _resolve_sqlite_path_from_dsn(clean_name, clean_dsn)
            if sqlite_path is not None:
                explicit_path = sqlite_path.resolve()
                if not paths_equal(explicit_path, dsn_path):
                    raise ValueError(
                        f"register_plugin_database({clean_name!r}) 的 sqlite_path 与 dsn 指向不同文件: "
                        f"{explicit_path} != {dsn_path}"
                    )
                resolved_path = explicit_path
            else:
                resolved_path = dsn_path
        elif sqlite_path is not None:
            raise ValueError(
                f"register_plugin_database({clean_name!r}) 传入非 SQLite dsn（{resolved_type}）时"
                "不能同时指定 sqlite_path"
            )
    else:
        if sqlite_path is None:
            raise ValueError(f"register_plugin_database({clean_name!r}) 必须提供 sqlite_path 或 dsn")
        resolved_type = "sqlite"
        resolved_path = sqlite_path.resolve()
        clean_dsn = f"sqlite+aiosqlite:///{resolved_path.as_posix()}"

    if resolved_type == "sqlite" and resolved_path is not None:
        _validate_sqlite_path_exclusive(clean_name, resolved_path)

    caller_mod = _caller_module_name()
    existing = _PLUGIN_BINDS[clean_name] if clean_name in _PLUGIN_BINDS else None
    if existing is not None:
        same_path = (existing.db_path is None and resolved_path is None) or (
            existing.db_path is not None and resolved_path is not None and paths_equal(existing.db_path, resolved_path)
        )
        same_dsn = (
            _sqlite_dsn_matches(existing.dsn, clean_dsn)
            if resolved_type == "sqlite" and existing.db_type == "sqlite"
            else existing.dsn == clean_dsn
        )
        if existing.db_type == resolved_type and same_dsn and same_path:
            if caller_mod:
                existing.owner_module = caller_mod
            # 热重载时旧 backup hint 可能已被清理，幂等命中时同步最新注册开关。
            _ensure_backup_hint(existing, register_backup=register_backup, backup_desc=backup_desc)
            return existing
        raise ValueError(f"插件数据库 {clean_name!r} 已以不同配置注册，禁止静默覆盖")

    bind = DatabaseBind(
        clean_name,
        db_type=resolved_type,
        db_path=resolved_path,
        dsn=clean_dsn,
        read_concurrency=read_concurrency,
        pool_size=pool_size,
        pool_recycle=pool_recycle,
        echo=echo,
        is_core=False,
        owner_module=caller_mod,
    )
    _PLUGIN_BINDS[clean_name] = bind
    _ensure_backup_hint(bind, register_backup=register_backup, backup_desc=backup_desc)
    return bind


def unregister_plugin_database(name: str) -> DatabaseBind | None:
    """移除已注册的插件数据库绑定并清理对应 backup hint（不可移除 core）。"""
    if name == "core":
        raise ValueError("不能移除核心数据库绑定 'core'")
    removed = _PLUGIN_BINDS.pop(name, None)
    if removed is not None:
        removed.unregister_backup_hint()
    return removed


def get_database_bind(name: str) -> DatabaseBind | None:
    """按名称查询数据库绑定（'core' 返回主库绑定）。"""
    if name == "core":
        return core_db
    return _PLUGIN_BINDS[name] if name in _PLUGIN_BINDS else None


def iter_database_binds(*, include_core: bool = True) -> tuple[DatabaseBind, ...]:
    """返回所有已注册的数据库绑定快照。"""
    if include_core:
        return (core_db, *_PLUGIN_BINDS.values())
    return tuple(_PLUGIN_BINDS.values())


def register_live_sqlite_path(name: str, db_path: Path) -> None:
    """登记非 SQLModel 的活跃 SQLite 文件（如 FTS 侧库），纳入热备快照与延迟还原。"""
    clean = name.strip()
    if not clean:
        raise ValueError("live sqlite 名称不能为空")
    _AUX_LIVE_SQLITE_PATHS[clean] = db_path.resolve()


def unregister_live_sqlite_path(name: str) -> None:
    """注销已登记的辅助活跃 SQLite 路径。"""
    _AUX_LIVE_SQLITE_PATHS.pop(name.strip(), None)


def iter_live_sqlite_paths() -> tuple[Path, ...]:
    """返回所有当前处于 SQLite 模式的活跃数据库路径（主库、插件独立库及登记侧库）。"""
    paths: list[Path] = []
    for bind in iter_database_binds(include_core=True):
        if bind.db_type == "sqlite" and bind.db_path is not None and (bind.is_core or bind.initialized):
            paths.append(bind.db_path)
    for aux_path in _AUX_LIVE_SQLITE_PATHS.values():
        if not any(paths_equal(existing, aux_path) for existing in paths):
            paths.append(aux_path)
    return tuple(paths)


def is_registered_live_sqlite(path: Path) -> bool:
    """判断路径是否为任意已注册的活 SQLite 数据库（主库或插件独立库）。"""
    return any(paths_equal(path, live) for live in iter_live_sqlite_paths())


def is_registered_live_sqlite_sidecar(path: Path) -> bool:
    """判断路径是否为任意已注册活 SQLite 的同目录 -wal/-shm/-journal 边车。"""
    return any(is_sidecar_of(path, live) for live in iter_live_sqlite_paths())
