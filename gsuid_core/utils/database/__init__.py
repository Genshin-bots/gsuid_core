"""GsCore 数据库子包公开入口（含插件独立数据库注册 API）。"""

from .bind import (
    DatabaseBind,
    core_db,
    get_database_bind,
    iter_database_binds,
    iter_live_sqlite_paths,
    register_plugin_database,
    unregister_plugin_database,
)

__all__ = [
    "DatabaseBind",
    "core_db",
    "get_database_bind",
    "iter_database_binds",
    "iter_live_sqlite_paths",
    "register_plugin_database",
    "unregister_plugin_database",
]
