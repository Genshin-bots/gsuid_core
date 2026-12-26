"""宿主侧独立插件数据库代理（AdminTableSpec 动态管理模型 + local_db_binds 热备协调）。

将独立子进程上报的 ``local_db_binds`` 纳入宿主活 SQLite 路径与备份建议表，
并为 ``AdminTableSpec`` 合成独立 MetaData 的 SQLModel/GsAdminModel 注册到 WebConsole。
"""

from __future__ import annotations

import re
import json
import asyncio
import keyword
import datetime
from typing import Dict, List, Tuple, Optional
from pathlib import Path

from sqlmodel import Field, SQLModel
from sqlalchemy import JSON as SA_JSON, Column, MetaData, event
from sqlmodel.main import SQLModelMetaclass
from sqlalchemy.orm import registry as sa_registry
from sqlalchemy.pool import NullPool
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.data_store import gs_data_path
from gscore_sdk.wire.catalog import AdminTableSpec, AdminColumnSpec
from gsuid_core.utils.path_safety import is_under_root
from gsuid_core.utils.database.bind import (
    DatabaseBind,
    core_db,
    paths_equal,
    register_live_sqlite_path,
    unregister_live_sqlite_path,
)
from gsuid_core.runtime_bridge.state import normalize_plugin_key as _norm_plugin_key
from gsuid_core.runtime_bridge.db_rpc_host import _PROTECTED_HOST_TABLES

_SAFE_IDENT_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,127}$")
_SAFE_BIND_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
_RESERVED_MODEL_ATTRS = frozenset(
    {
        "metadata",
        "registry",
        "model_fields",
        "model_config",
        "model_computed_fields",
        "model_extra",
        "model_fields_set",
    }
)

_REMOTE_LOCAL_BINDS: Dict[str, Dict[str, _WorkerLocalSqliteBind]] = {}
_REMOTE_LIVE_KEYS: Dict[str, List[str]] = {}
_REMOTE_ADMIN_CLASSES: Dict[str, List[type]] = {}


class _WorkerLocalSqliteBind(DatabaseBind):
    """宿主按需访问独立子进程私有 SQLite 的无池代理绑定（NullPool，零常驻文件句柄）。"""

    def __init__(self, bind_label: str, db_path: Path) -> None:
        super().__init__(
            bind_label,
            db_type="sqlite",
            db_path=db_path,
            dsn=f"sqlite+aiosqlite:///{db_path.as_posix()}",
            is_core=False,
        )

    def _ensure_lazy_engine(self) -> async_sessionmaker[AsyncSession]:
        if self._async_maker is not None:
            return self._async_maker
        from gsuid_core.utils.database import base_models

        assert self._db_path is not None
        eng = create_async_engine(
            self._dsn,
            echo=False,
            poolclass=NullPool,
            connect_args={
                "check_same_thread": False,
                "timeout": base_models._SQLITE_TIMEOUT_S,
            },
        )
        event.listens_for(eng.sync_engine, "connect")(base_models._set_sqlite_connect_pragmas)
        self._engine = eng
        self._async_maker = async_sessionmaker(
            eng,
            expire_on_commit=False,
            close_resets_only=False,
            class_=AsyncSession,
        )
        self._read_semaphore = asyncio.Semaphore(8)
        self._initialized = True
        return self._async_maker

    @property
    def engine(self) -> AsyncEngine | None:
        if self._engine is None:
            self._ensure_lazy_engine()
        return self._engine

    @property
    def async_maker(self) -> async_sessionmaker[AsyncSession] | None:
        return self._ensure_lazy_engine()

    def dispose_sync(self) -> None:
        eng = self._engine
        self._engine = None
        self._async_maker = None
        self._read_semaphore = None
        self._initialized = False
        if eng is not None:
            eng.sync_engine.dispose()


_PROTECTED_SQLITE_SUBDIRS = frozenset(
    {
        "ai_core",
        "runtime_bridge",
        "webconsole",
        "gscore_backup_path",
        "logs",
        "image_temp",
        "plugins_configs",
    }
)
_ALLOWED_SQLITE_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})


def _validate_worker_sqlite_path(raw_path: str, *, plugin_name: Optional[str] = None) -> Optional[Path]:
    from gsuid_core.utils.database import base_models

    if not raw_path or not raw_path.strip():
        return None
    try:
        resolved = Path(raw_path).resolve()
    except OSError:
        return None
    data_root = gs_data_path.resolve()
    if not is_under_root(resolved, data_root) or paths_equal(resolved, data_root):
        return None
    if paths_equal(resolved, base_models.DB_PATH):
        return None
    if resolved.suffix.lower() not in _ALLOWED_SQLITE_SUFFIXES:
        return None
    rel = resolved.relative_to(data_root)
    if len(rel.parts) < 2:
        return None
    top = rel.parts[0].lower()
    if top in _PROTECTED_SQLITE_SUBDIRS:
        return None
    if plugin_name:
        p_low = plugin_name.strip().lower()
        p_norm = _norm_plugin_key(plugin_name)
        if top == "plugins":
            if len(rel.parts) < 3 or _norm_plugin_key(rel.parts[1]) != p_norm:
                return None
        elif top != p_low and _norm_plugin_key(top) != p_norm:
            return None
    return resolved


def _resolve_col_kind(col_type_str: str) -> str:
    low = col_type_str.strip().lower()
    outer = re.sub(r"^(?:typing\.|collections\.abc\.|builtins\.)*", "", low)
    for _ in range(3):
        next_outer = re.sub(r"^(?:optional|annotated|union)\s*\[", "", outer)
        next_outer = re.sub(r"^(?:typing\.|collections\.abc\.|builtins\.)*", "", next_outer)
        if next_outer == outer:
            break
        outer = next_outer
    if outer.startswith(("dict", "mapping", "list", "sequence", "set", "tuple", "json", "sa_json")):
        return "json"
    if "json" in low:
        return "json"
    if "datetime" in low:
        return "datetime"
    if "date" in low and "update" not in low:
        return "date"
    if "time" in low:
        return "time"
    if "bool" in low:
        return "bool"
    if "int" in low:
        return "int"
    if "float" in low or "decimal" in low:
        return "float"
    return "str"


def _parse_default_value(col: AdminColumnSpec, kind: str) -> Tuple[bool, object]:
    if col.default_json is None:
        return False, None
    try:
        val: object = json.loads(col.default_json)
    except ValueError:
        return False, None
    if val is None:
        return True, None
    if kind == "bool" and isinstance(val, bool):
        return True, val
    if kind == "int" and isinstance(val, int) and not isinstance(val, bool):
        return True, val
    if kind == "float" and isinstance(val, (int, float)) and not isinstance(val, bool):
        return True, float(val)
    if kind == "str" and isinstance(val, str):
        return True, val
    if kind == "json" and isinstance(val, (dict, list)):
        return True, val
    return False, None


def _python_type_for_kind(kind: str, *, optional: bool) -> object:
    base_map: Dict[str, type] = {
        "int": int,
        "float": float,
        "bool": bool,
        "datetime": datetime.datetime,
        "date": datetime.date,
        "time": datetime.time,
        "json": dict,
        "str": str,
    }
    base_t = base_map[kind] if kind in base_map else str
    return Optional[base_t] if optional else base_t


def _synthesize_admin_model(
    plugin_name: str,
    spec: AdminTableSpec,
    target_bind: DatabaseBind,
) -> Optional[type]:
    tname = spec.table_name.strip()
    if (
        not _SAFE_IDENT_RE.fullmatch(tname)
        or keyword.iskeyword(tname)
        or tname.lower().startswith("sqlite_")
        or tname.lower() in _PROTECTED_HOST_TABLES
    ):
        logger.warning(
            t(
                "log.runtime.worker_trigger_error",
                plugin=plugin_name,
                error=f"Rejected unsafe remote AdminTableSpec: {tname}",
            )
        )
        return None
    if not spec.columns:
        return None

    local_md = MetaData()
    local_reg = sa_registry()
    meta_cls: type[type] = SQLModelMetaclass
    base_raw: object = meta_cls(
        f"_RemoteBase_{tname}",
        (SQLModel,),
        {
            "__db_bind__": target_bind,
            "metadata": local_md,
        },
        registry=local_reg,
    )
    assert isinstance(base_raw, type) and issubclass(base_raw, SQLModel)

    annotations: Dict[str, object] = {}
    namespace: Dict[str, object] = {
        "__tablename__": tname,
        "__table_args__": {"extend_existing": True},
        "__annotations__": annotations,
    }

    pk_name = spec.pk_name.strip() if spec.pk_name and spec.pk_name.strip() else "id"
    has_pk = any(c.name == pk_name for c in spec.columns)
    if not has_pk:
        pk_name = spec.columns[0].name

    valid_col_count = 0
    for col in spec.columns:
        cname = col.name.strip()
        if not _SAFE_IDENT_RE.fullmatch(cname) or keyword.iskeyword(cname) or cname in _RESERVED_MODEL_ATTRS:
            continue
        valid_col_count += 1
        kind = _resolve_col_kind(col.col_type)
        is_pk = cname == pk_name
        has_def, def_val = _parse_default_value(col, kind)
        optional = col.nullable or is_pk or (has_def and def_val is None)
        annotations[cname] = _python_type_for_kind(kind, optional=optional)
        title = col.title or cname

        if kind == "json":
            sa_col = Column(SA_JSON, nullable=col.nullable, primary_key=is_pk)
            if has_def:
                namespace[cname] = Field(default=def_val, title=title, sa_column=sa_col)
            elif optional:
                namespace[cname] = Field(default=None, title=title, sa_column=sa_col)
            else:
                namespace[cname] = Field(default_factory=dict, title=title, sa_column=sa_col)
        elif is_pk:
            namespace[cname] = Field(default=None, primary_key=True, title=title)
        elif has_def:
            namespace[cname] = Field(default=def_val, title=title)
        elif optional:
            namespace[cname] = Field(default=None, title=title)
        else:
            namespace[cname] = Field(title=title)

    if valid_col_count == 0:
        return None

    model_raw: object = meta_cls(tname, (base_raw,), namespace, table=True)
    if not isinstance(model_raw, type) or not issubclass(model_raw, SQLModel):
        return None

    from gsuid_core.webconsole.mount_app import PageSchema, GsAdminModel

    admin_cls = type(
        f"RemoteAdmin_{plugin_name}_{tname}",
        (GsAdminModel,),
        {
            "pk_name": pk_name,
            "page_schema": PageSchema(label=spec.label or tname, icon=""),
            "model": model_raw,
        },
    )
    return admin_cls


def mount_remote_db_admin(
    plugin_name: str,
    local_db_binds: Dict[str, str],
    admin_tables: List[AdminTableSpec],
) -> None:
    """挂载独立插件上报的 local_db_binds（纳入热备）与 AdminTableSpec（接入控制台表管理）。"""
    unmount_remote_db_admin(plugin_name)

    from gsuid_core.utils.backup.hints import register_backup_path

    proxy_binds: Dict[str, _WorkerLocalSqliteBind] = {}
    live_keys: List[str] = []

    for bind_name, raw_path in local_db_binds.items():
        clean_bind = bind_name.strip()
        if clean_bind == "core" or not _SAFE_BIND_NAME_RE.fullmatch(clean_bind):
            continue
        resolved = _validate_worker_sqlite_path(raw_path, plugin_name=plugin_name)
        if resolved is None:
            logger.warning(
                t(
                    "log.runtime.worker_trigger_error",
                    plugin=plugin_name,
                    error=f"Rejected out-of-root local_db_bind {clean_bind}: {raw_path}",
                )
            )
            continue
        live_key = f"worker:{plugin_name}:{clean_bind}"
        register_live_sqlite_path(live_key, resolved)
        live_keys.append(live_key)
        register_backup_path(
            f"worker:{plugin_name}",
            resolved,
            "user_data",
            f"{plugin_name} 插件独立数据库 ({clean_bind})",
        )
        scoped_bind_label = f"{plugin_name}:{clean_bind}"
        proxy_binds[clean_bind] = _WorkerLocalSqliteBind(scoped_bind_label, resolved)

    if proxy_binds:
        _REMOTE_LOCAL_BINDS[plugin_name] = proxy_binds
    if live_keys:
        _REMOTE_LIVE_KEYS[plugin_name] = live_keys

    if not admin_tables:
        return

    from gsuid_core.webconsole.mount_app import site

    registered_admins: List[type] = []
    for spec in admin_tables:
        bind_name = spec.db_bind_name.strip() if spec.db_bind_name else "core"
        if bind_name == "core":
            target_bind: DatabaseBind = core_db
        elif bind_name in proxy_binds:
            target_bind = proxy_binds[bind_name]
        else:
            logger.warning(
                t(
                    "log.runtime.worker_trigger_error",
                    plugin=plugin_name,
                    error=f"Unknown db_bind_name={bind_name} for AdminTableSpec {spec.table_name}",
                )
            )
            continue

        admin_cls = _synthesize_admin_model(plugin_name, spec, target_bind)
        if admin_cls is None:
            continue
        if plugin_name not in site.plugins_page:
            site.plugins_page[plugin_name] = []
        site.plugins_page[plugin_name].append(admin_cls)
        registered_admins.append(admin_cls)

    if registered_admins:
        _REMOTE_ADMIN_CLASSES[plugin_name] = registered_admins


def unmount_remote_db_admin(plugin_name: str) -> None:
    """卸载独立插件在宿主登记的 AdminTableSpec、活 SQLite 路径、备份建议与代理引擎。"""
    old_admins = _REMOTE_ADMIN_CLASSES.pop(plugin_name, [])
    if old_admins:
        import sys

        if "gsuid_core.webconsole.mount_app" in sys.modules:
            from gsuid_core.webconsole.mount_app import site

            old_set = set(old_admins)
            site.unregister_plugin_admins(plugin_name, lambda cls: cls in old_set)

    for live_key in _REMOTE_LIVE_KEYS.pop(plugin_name, []):
        unregister_live_sqlite_path(live_key)

    from gsuid_core.utils.backup.hints import unregister_backup_paths

    unregister_backup_paths(f"worker:{plugin_name}")

    for proxy_bind in _REMOTE_LOCAL_BINDS.pop(plugin_name, {}).values():
        proxy_bind.dispose_sync()
