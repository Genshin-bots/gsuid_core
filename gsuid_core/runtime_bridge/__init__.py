"""GsCore 独立进程运行时桥接层（惰性导出，避免与数据库/配置模块产生循环导入）。"""

from .caller_resolve import WORKER_PLUGIN_ENV_KEY, resolve_caller_plugin_name

__all__ = [
    "WORKER_PLUGIN_ENV_KEY",
    "resolve_caller_plugin_name",
]
