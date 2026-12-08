import sys
from typing import Any, Dict, List, Type
from pathlib import Path
from collections.abc import Callable

from pydantic import BaseModel

from gsuid_core.utils.database.models import (
    CoreUser,
    CoreGroup,
    Subscribe,
)
from gsuid_core.utils.database.global_val_models import CoreTraffic, CoreDataSummary, CoreDataAnalysis


def get_caller_plugin_name():
    try:
        frame = sys._getframe(2)
        parts = Path(frame.f_code.co_filename).resolve().parts

        # 从后往前查找 gsuid_core/plugins
        for i in range(len(parts) - 2, 0, -1):
            if parts[i - 1] == "gsuid_core" and parts[i] == "plugins":
                # 返回 plugins 的下一级目录名
                return parts[i + 1] if i + 1 < len(parts) else None

    except ValueError:
        # 栈层级不够，getframe(2)失败
        return None


class PageSchema(BaseModel):
    label: str
    icon: str


class GsAdminModel:
    # 类型注解，用于静态分析工具识别 model 属性
    model: Any = None
    pk_name: str = "id"
    page_schema: Any = None


class Site:
    def __init__(
        self,
    ):
        self.plugins_page: Dict[str, List] = {}
        self._registered: Dict = {}
        self.is_start = False

    def register_admin(self, *admin_cls: Type[GsAdminModel], _ADD: bool = False) -> Type[GsAdminModel]:
        plugin_name = get_caller_plugin_name()
        if plugin_name and not _ADD:
            if plugin_name not in self.plugins_page:
                self.plugins_page[plugin_name] = []
            self.plugins_page[plugin_name].extend(admin_cls)
        else:
            [self._registered.update({cls: None}) for cls in admin_cls if cls]
            if hasattr(self, "plugins_page"):
                keys_to_move_last_set = set(self.plugins_page)  # 转换为集合加速查找
                front = {k: v for k, v in self._registered.items() if k not in keys_to_move_last_set}
                back = {k: v for k, v in self._registered.items() if k in keys_to_move_last_set}
                self._registered = {**front, **back}

        return admin_cls[0]

    def unregister_plugin_admins(
        self,
        plugin_name: str,
        belongs_fn: Callable[[object], bool],
    ) -> int:
        removed_count = 0
        for page_key in (plugin_name, f"{plugin_name}.py"):
            removed_admins = self.plugins_page.pop(page_key, None)
            if removed_admins:
                removed_count += len(removed_admins)
        for key in list(self.plugins_page):
            entries = self.plugins_page[key]
            kept = [cls for cls in entries if not belongs_fn(cls)]
            diff = len(entries) - len(kept)
            if diff:
                removed_count += diff
                if kept:
                    self.plugins_page[key] = kept
                else:
                    self.plugins_page.pop(key, None)
        stale_registered = [cls for cls in self._registered if belongs_fn(cls)]
        for cls in stale_registered:
            self._registered.pop(cls, None)
        removed_count += len(stale_registered)
        return removed_count


class SubscribeAdmin(GsAdminModel):
    pk_name = "id"
    page_schema = PageSchema(
        label="订阅管理",
        icon="fa fa-rss",
    )  # type: ignore

    # 配置管理模型
    model = Subscribe


class CoreTrafficAdmin(GsAdminModel):
    pk_name = "id"
    page_schema = PageSchema(
        label="流量数据管理",
        icon="fa fa-chart-line",
    )  # type: ignore

    # 配置管理模型
    model = CoreTraffic


class CoreDataSummaryAdmin(GsAdminModel):
    pk_name = "id"
    page_schema = PageSchema(
        label="数据摘要管理",
        icon="fa fa-chart-line",
    )  # type: ignore

    # 配置管理模型
    model = CoreDataSummary


class CoreDataAnalysisAdmin(GsAdminModel):
    pk_name = "id"
    page_schema = PageSchema(
        label="数据分析管理",
        icon="fa fa-chart-line",
    )  # type: ignore

    # 配置管理模型
    model = CoreDataAnalysis


class UserDatabase(GsAdminModel):
    pk_name = "id"
    page_schema = PageSchema(
        label="用户数据库",
        icon="fa fa-user",
    )  # type: ignore

    # 配置管理模型
    model = CoreUser


class GroupDatabase(GsAdminModel):
    pk_name = "id"
    page_schema = PageSchema(
        label="群组数据库",
        icon="fa fa-group",
    )  # type: ignore

    # 配置管理模型
    model = CoreGroup


# 创建site实例 - 用于插件注册管理类
site = Site()

_LEGACY_MIHOYO_ADMINS: dict[str, type[GsAdminModel]] | None = None
_MIHOYO_ADMIN_NAMES = frozenset({"CKAdmin", "PushAdmin", "CacheAdmin", "BindAdmin"})


def get_legacy_mihoyo_admins() -> dict[str, type[GsAdminModel]]:
    """惰性构造 30 天兼容期米哈游 Admin 类，避免启动期急切导入米家表模型。"""
    global _LEGACY_MIHOYO_ADMINS
    if _LEGACY_MIHOYO_ADMINS is None:
        from gsuid_core.utils.database._legacy_mihoyo_models import (
            GsBind,
            GsPush,
            GsUser,
            GsCache,
        )

        class _CKAdmin(GsAdminModel):
            pk_name = "id"
            page_schema = PageSchema(label="CK管理", icon="fa fa-database")
            model = GsUser

        class _PushAdmin(GsAdminModel):
            pk_name = "id"
            page_schema = PageSchema(label="推送管理", icon="fa fa-bullhorn")
            model = GsPush

        class _CacheAdmin(GsAdminModel):
            pk_name = "id"
            page_schema = PageSchema(label="缓存管理", icon="fa fa-recycle")
            model = GsCache

        class _BindAdmin(GsAdminModel):
            pk_name = "id"
            page_schema = PageSchema(label="绑定管理", icon="fa fa-users")
            model = GsBind

        _LEGACY_MIHOYO_ADMINS = {
            "CKAdmin": _CKAdmin,
            "PushAdmin": _PushAdmin,
            "CacheAdmin": _CacheAdmin,
            "BindAdmin": _BindAdmin,
        }
    return _LEGACY_MIHOYO_ADMINS


def __getattr__(name: str) -> object:
    if name not in _MIHOYO_ADMIN_NAMES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_symbol

    return resolve_mihoyo_symbol(
        __name__,
        name,
        f"core_mihoyo.api.{name}",
        lambda: get_legacy_mihoyo_admins()[name],
    )
