"""30 天米哈游向后兼容层统一助手（日落清理期满后整文件删除）。"""

from __future__ import annotations

import sys
import sqlite3
import warnings
from types import ModuleType
from collections.abc import Callable

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.meta_plugins import import_api

MIHOYO_DEPRECATION_DEADLINE = "2027-01-15"
_LEGACY_MODELS_MOD = "gsuid_core.utils.database._legacy_mihoyo_models"
_LEGACY_TABLE_NAMES = ("gsbind", "gsuser", "gscache", "gspush", "gsuid")

# 单真值源：转发至 core_mihoyo.api 的 30 天兼容模块与符号表，供隔离预检复用、到期随本文件一并清理
MIHOYO_COMPAT_MODULE_PREFIXES: tuple[str, ...] = (
    "gsuid_core.utils.api.mys",
    "gsuid_core.utils.api.mys_api",
    "gsuid_core.utils.api.enka",
    "gsuid_core.utils.api.minigg",
    "gsuid_core.utils.api.ambr",
    "gsuid_core.utils.api.hakush",
    "gsuid_core.utils.api.hhw",
    "gsuid_core.utils.api.akashadata",
    "gsuid_core.utils.cookie_manager",
    "gsuid_core.utils.sign",
    "gsuid_core.utils.image.mys",
    "gsuid_core.utils.database.utils",
)
MIHOYO_COMPAT_SYMBOLS: dict[str, frozenset[str]] = {
    "gsuid_core.utils.database.models": frozenset({"GsBind", "GsUser", "GsCache", "GsPush", "GsUID"}),
    "gsuid_core.utils.plugins_config.gs_config": frozenset({"pass_config"}),
    "gsuid_core.webconsole.mount_app": frozenset({"CKAdmin", "PushAdmin", "CacheAdmin", "BindAdmin"}),
}

_WARNED_KEYS: set[tuple[str, str, str]] = set()
_legacy_tables_ensured: bool = False


def reset_mihoyo_compat_warnings() -> None:
    """清空兼容告警去重缓存（供离线单测复用）。"""
    _WARNED_KEYS.clear()


def get_core_mihoyo_api() -> ModuleType | None:
    """若 core_mihoyo 元插件已加载，返回其公开门面 core_mihoyo.api；否则 None。"""
    if "core_mihoyo.api" in sys.modules:
        mod = sys.modules["core_mihoyo.api"]
        if isinstance(mod, ModuleType):
            return mod
    return import_api("core_mihoyo")


def get_legacy_conflict_provides() -> frozenset[str]:
    """返回因旧兼容模型已在进程内加载、需延后至重启生效的元插件 provides 集合。"""
    if _LEGACY_MODELS_MOD in sys.modules:
        return frozenset({"core_mihoyo"})
    return frozenset()


def has_legacy_mihoyo_db_tables() -> bool:
    """检测当前进程或已有 SQLite 主库中是否存在历史米哈游表。"""
    if _LEGACY_MODELS_MOD in sys.modules:
        return True
    from gsuid_core.utils.database.base_models import DB_PATH, is_sqlite_backend

    if not is_sqlite_backend() or not DB_PATH.is_file():
        return False
    try:
        conn = sqlite3.connect(f"{DB_PATH.as_uri()}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('gsbind', 'gsuser', 'gscache', 'gspush', 'gsuid') LIMIT 1"
            ).fetchall()
            return bool(rows)
        finally:
            conn.close()
    except (sqlite3.Error, ValueError):
        return False


def legacy_pass_config_exists() -> bool:
    """检测旧版 data/configs/pass_config.json 是否已落盘。"""
    from gsuid_core.utils.plugins_config.gs_config import CONFIGS_PATH

    return (CONFIGS_PATH / "pass_config.json").is_file()


def register_legacy_mihoyo_compat_on_startup() -> None:
    """同步启动检测（SQLite 与旧验证配置）：未装 core_mihoyo 时为存量用户恢复旧管理表与验证配置。"""
    if get_core_mihoyo_api() is not None:
        return
    if legacy_pass_config_exists():
        from gsuid_core.utils.plugins_config.gs_config import _get_legacy_pass_config

        _get_legacy_pass_config()
    if has_legacy_mihoyo_db_tables():
        import importlib

        importlib.import_module(_LEGACY_MODELS_MOD)


async def register_legacy_mihoyo_compat_on_startup_async() -> None:
    """异步启动检测（兼容 SQLite / MySQL / PostgreSQL 存量库表探测）。"""
    register_legacy_mihoyo_compat_on_startup()
    if get_core_mihoyo_api() is not None or _LEGACY_MODELS_MOD in sys.modules:
        return
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.exc import SQLAlchemyError

    from gsuid_core.utils.database.base_models import engine, is_sqlite_backend

    if is_sqlite_backend():
        return
    try:
        async with engine.connect() as conn:
            found = await conn.run_sync(
                lambda sync_conn: any(sa_inspect(sync_conn).has_table(tbl) for tbl in _LEGACY_TABLE_NAMES)
            )
    except (SQLAlchemyError, OSError):
        return
    if found:
        import importlib

        importlib.import_module(_LEGACY_MODELS_MOD)


async def ensure_legacy_mihoyo_tables() -> None:
    """全新库未装 core_mihoyo 且首次执行内置登录指令时，仅对 5 张兼容表做幂等建表。"""
    global _legacy_tables_ensured
    if _legacy_tables_ensured or get_core_mihoyo_api() is not None:
        return
    import importlib

    from sqlmodel import SQLModel

    importlib.import_module(_LEGACY_MODELS_MOD)
    from gsuid_core.utils.database import base_models as db_base

    legacy_tables = [SQLModel.metadata.tables[name] for name in _LEGACY_TABLE_NAMES if name in SQLModel.metadata.tables]
    if legacy_tables:
        async with db_base.async_maker() as session:
            conn = await session.connection()
            await conn.run_sync(lambda sync_conn: SQLModel.metadata.create_all(sync_conn, tables=legacy_tables))
            await session.commit()
    _legacy_tables_ensured = True


def _detect_caller_module(legacy_module: str) -> str:
    """定位发起旧路径导入的外部调用模块名（跳过本兼容层、代理自身与 importlib 帧）。"""
    try:
        frame = sys._getframe(2)
    except ValueError:
        return "<unknown>"
    while frame is not None:
        mod_name = frame.f_globals["__name__"] if "__name__" in frame.f_globals else ""
        if (
            isinstance(mod_name, str)
            and mod_name
            and not mod_name.startswith("importlib")
            and mod_name != __name__
            and mod_name != legacy_module
            and not mod_name.startswith("gsuid_core.utils._mihoyo_compat")
        ):
            return mod_name
        frame = frame.f_back
    return "<unknown>"


def warn_mihoyo_compat(legacy_module: str, symbol: str, replacement: str) -> None:
    """仅向终端发一次限频 DeprecationWarning 与静态 i18n 日志（遵循 D8）。"""
    caller = _detect_caller_module(legacy_module)
    # 框架内部兜底模块（含内置 core_command/user_login）不向终端误报开发者迁移告警。
    if caller.startswith("gsuid_core."):
        return
    dedup_key = (caller, legacy_module, symbol)
    if dedup_key in _WARNED_KEYS:
        return
    _WARNED_KEYS.add(dedup_key)
    msg = (
        f"[{caller}] 正在从已废弃路径 '{legacy_module}.{symbol}' 导入米哈游能力，"
        f"请迁移至 '{replacement}'（计划于 {MIHOYO_DEPRECATION_DEADLINE} 移除兼容）。"
    )
    warnings.warn(msg, DeprecationWarning, stacklevel=3)
    logger.warning(
        t(
            "log.core.mihoyo_compat_deprecated",
            caller=caller,
            legacy=f"{legacy_module}.{symbol}",
            replacement=replacement,
            deadline=MIHOYO_DEPRECATION_DEADLINE,
        )
    )


def resolve_mihoyo_symbol(
    legacy_module: str,
    symbol: str,
    replacement: str,
    fallback_loader: Callable[[], object],
) -> object:
    """单真值源解析：优先返回 core_mihoyo.api 权威符号，未装时执行惰性回落。"""
    warn_mihoyo_compat(legacy_module, symbol, replacement)
    api = get_core_mihoyo_api()
    if api is not None and symbol in api.__dict__:
        return api.__dict__[symbol]
    return fallback_loader()


def resolve_mihoyo_sub_symbol(
    legacy_module: str,
    api_sub_name: str,
    symbol: str,
    replacement: str,
    fallback_loader: Callable[[], object],
) -> object:
    """单真值源解析子模块符号（支持单层或点分路径，如 enka / mys.models）。"""
    warn_mihoyo_compat(legacy_module, symbol, replacement)
    api = get_core_mihoyo_api()
    if api is not None:
        cur: object = api
        for part in api_sub_name.split("."):
            if isinstance(cur, ModuleType) and part in cur.__dict__:
                cur = cur.__dict__[part]
            else:
                cur = None
                break
        if isinstance(cur, ModuleType) and symbol in cur.__dict__:
            return cur.__dict__[symbol]
    return fallback_loader()
