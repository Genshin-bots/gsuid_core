"""
数据库管理 API
提供数据库表的增删改查功能
"""

import io
import csv
import json
import asyncio
import inspect
from types import SimpleNamespace
from typing import Any, Dict, List, Type, Tuple, Optional, Protocol, runtime_checkable
from datetime import datetime
from contextlib import asynccontextmanager
from dataclasses import dataclass
from collections.abc import AsyncIterator

from sqlmodel import SQLModel, or_, and_, func, select
from sqlalchemy import Table, String, cast
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.webconsole.mount_app import GsAdminModel, site
from gsuid_core.utils.database.base_models import (
    async_maker,
    _resolve_bind,
    sqlite_read_semaphore,
)

# 每批行数。encode 丢线程池、批间 sleep(0)，避免全表导出占住 Core 主循环。
CSV_EXPORT_BATCH = 200
CSV_BOM = b"\xef\xbb\xbf"


class ColumnInfo:
    """Column information for database table"""

    def __init__(self, name: str, title: str, col_type: str, nullable: bool, default: Any = None):
        self.name = name
        self.title = title
        self.col_type = col_type
        self.nullable = nullable
        self.default = default

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "type": self.col_type,
            "nullable": self.nullable,
            "default": self.default,
        }


class DatabaseTableInfo:
    """Database table information"""

    def __init__(
        self,
        table_name: str,
        table_title: str,
        columns: List[ColumnInfo],
        model_class: Type[SQLModel],
    ):
        self.table_name = table_name
        self.table_title = table_title
        self.columns = columns
        self.model_class = model_class

    def to_dict(self) -> Dict[str, Any]:
        # 尝试获取主键名
        pk_name = "id"
        if hasattr(self.model_class, "id"):
            pk_name = "id"
        elif self.columns:
            pk_name = self.columns[0].name

        return {
            "table_name": self.table_name,
            "label": self.table_title,
            "pk_name": pk_name,
            "columns": [col.to_dict() for col in self.columns],
        }


class PluginDatabaseInfo:
    """Plugin database information"""

    def __init__(self, plugin_id: str, plugin_name: str, tables: List[DatabaseTableInfo], icon: Optional[str] = None):
        self.plugin_id = plugin_id
        self.plugin_name = plugin_name
        self.tables = tables
        self.icon = icon

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "plugin_name": self.plugin_name,
            "tables": [table.to_dict() for table in self.tables],
            "icon": self.icon,
        }


class PaginatedData:
    """Paginated data response"""

    def __init__(self, items: List[Dict], total: int, page: int, per_page: int):
        self.items = items
        self.total = total
        self.page = page
        self.per_page = per_page

    def to_dict(self) -> Dict[str, Any]:
        return {
            "items": self.items,
            "total": self.total,
            "page": self.page,
            "per_page": self.per_page,
        }


def _get_python_type(col_type: Any) -> str:
    """Convert Python type to string representation"""
    type_name = str(col_type)
    if "str" in type_name or "String" in type_name:
        return "str"
    elif "int" in type_name or "Integer" in type_name:
        return "int"
    elif "float" in type_name or "Float" in type_name or "Decimal" in type_name:
        return "float"
    elif "bool" in type_name or "Boolean" in type_name:
        return "bool"
    elif "datetime" in type_name or "DateTime" in type_name:
        return "datetime"
    elif "date" in type_name or "Date" in type_name:
        return "date"
    elif "time" in type_name or "Time" in type_name:
        return "time"
    elif "JSON" in type_name or "dict" in type_name:
        return "json"
    else:
        return "str"


def _extract_columns_from_model(model_class: Type[SQLModel]) -> List[ColumnInfo]:
    """Extract column information from SQLModel class"""
    columns = []
    try:
        # 遍历模型的字段 - 使用 Pydantic v2 的 model_fields
        if hasattr(model_class, "model_fields"):
            for field_name, field in model_class.model_fields.items():
                # 获取字段标题 - 从 FieldInfo 的 title 获取
                title = field_name

                # Pydantic v2: FieldInfo 有 title 属性
                field_title = getattr(field, "title", None)
                if field_title:
                    title = field_title

                # 获取字段类型
                col_type = "str"
                annotation = getattr(field, "annotation", None)
                if annotation is not None:
                    col_type = _get_python_type(annotation)

                # 获取是否可为空
                nullable = not getattr(field, "required", True)

                # 获取默认值
                default = getattr(field, "default", None)
                # 如果 default 是 ModelField，需要获取其 default
                if default is not None and hasattr(default, "default"):
                    default = getattr(default, "default", None)

                columns.append(ColumnInfo(field_name, title, col_type, nullable, default))
    except Exception as e:
        logger.error(
            t(
                "log.db_admin.extract_columns_fail",
                model_name=model_class.__name__,
                error=e,
            )
        )
    return columns


def _get_plugin_id_from_model(model_class: Type[SQLModel]) -> Tuple[str, str]:
    """Get plugin ID and name from model class module"""
    try:
        module_name = model_class.__module__
        # 尝试从模块路径中提取插件名
        if "gsuid_core" in module_name:
            parts = module_name.split(".")
            for i, part in enumerate(parts):
                if part == "plugins" and i + 1 < len(parts):
                    plugin_id = parts[i + 1]
                    return plugin_id, plugin_id
        return "core", "核心功能"
    except Exception:
        return "core", "核心功能"


@dataclass(frozen=True)
class _AdminTableCandidate:
    plugin_id: str
    model_class: Type[SQLModel]
    raw_name: str
    bind_name: str
    is_core: bool
    explicit_title: str | None


@runtime_checkable
class _HasLabel(Protocol):
    label: object


def _extract_admin_title(admin_cls: type[GsAdminModel]) -> str | None:
    page_schema: object = admin_cls.page_schema
    if isinstance(page_schema, _HasLabel) and isinstance(page_schema.label, str):
        return page_schema.label
    return None


def _collect_admin_models() -> Dict[str, List[DatabaseTableInfo]]:
    """Collect all registered admin models from site"""
    plugin_tables: Dict[str, List[DatabaseTableInfo]] = {}
    candidates: list[_AdminTableCandidate] = []
    seen_bind_tables: set[tuple[str, str]] = set()
    binds_by_raw_name: dict[str, set[str]] = {}

    def _add_candidate(plugin_id: str, admin_cls: object) -> None:
        if not isinstance(admin_cls, type) or not issubclass(admin_cls, GsAdminModel):
            return
        model_raw: object = admin_cls.model
        if not isinstance(model_raw, type) or not issubclass(model_raw, SQLModel):
            return
        raw_attr: object = model_raw.__tablename__
        raw_name = raw_attr if isinstance(raw_attr, str) else model_raw.__name__
        bind = _resolve_bind(model_raw)
        dedup_key = (bind.name, raw_name)
        if dedup_key in seen_bind_tables:
            return
        seen_bind_tables.add(dedup_key)
        if raw_name not in binds_by_raw_name:
            binds_by_raw_name[raw_name] = set()
        binds_by_raw_name[raw_name].add(bind.name)
        candidates.append(
            _AdminTableCandidate(
                plugin_id=plugin_id,
                model_class=model_raw,
                raw_name=raw_name,
                bind_name=bind.name,
                is_core=bind.is_core,
                explicit_title=_extract_admin_title(admin_cls),
            )
        )

    logger.debug(t("log.db_admin.collect_start"))

    found_admins: list[type[GsAdminModel]] = []

    # 尝试从 mount_app.py 模块中查找所有 GsAdminModel 子类
    try:
        from gsuid_core.webconsole import mount_app

        # 遍历 mount_app 模块的所有成员
        for name, obj in inspect.getmembers(mount_app):
            if inspect.isclass(obj) and issubclass(obj, GsAdminModel) and obj != GsAdminModel:
                model_raw: object = obj.model
                if isinstance(model_raw, type) and issubclass(model_raw, SQLModel):
                    found_admins.append(obj)
                    logger.trace(
                        t(
                            "log.db_admin.model_found",
                            admin_name=name,
                            model_name=model_raw.__name__,
                        )
                    )
    except Exception as e:
        logger.error(t("log.db_admin.import_mount_app_fail", error=e))
        import traceback

        traceback.print_exc()

    logger.debug(t("log.db_admin.admin_count", count=len(found_admins)))

    for admin_cls in found_admins:
        model_raw = admin_cls.model
        if not isinstance(model_raw, type) or not issubclass(model_raw, SQLModel):
            continue
        plugin_id, _plugin_name = _get_plugin_id_from_model(model_raw)
        _add_candidate(plugin_id, admin_cls)

    # 也检查 site.plugins_page（用于插件）
    try:
        logger.trace(
            t(
                "log.db_admin.plugins_page_start",
                plugin_count=len(site.plugins_page),
            )
        )
        for plugin_name, admin_list in site.plugins_page.items():
            logger.trace(
                t(
                    "log.db_admin.plugin_admins",
                    plugin_name=plugin_name,
                    admin_count=len(admin_list),
                )
            )
            for admin_cls in admin_list:
                _add_candidate(plugin_name, admin_cls)
    except Exception as e:
        logger.error(t("log.db_admin.plugins_page_fail", error=e))

    # 30 天向后兼容：未装 core_mihoyo 但旧表已存在于库中或已加载时，在核心组下保留原 4 张管理表。
    from gsuid_core.meta_plugins import import_api
    from gsuid_core.utils._mihoyo_compat import has_legacy_mihoyo_db_tables

    if (
        import_api("core_mihoyo") is None
        and has_legacy_mihoyo_db_tables()
        and ("core", "gsuser") not in seen_bind_tables
    ):
        from gsuid_core.webconsole.mount_app import get_legacy_mihoyo_admins

        for legacy_admin in get_legacy_mihoyo_admins().values():
            _add_candidate("core", legacy_admin)

    # 两遍收敛表键：单库独享拿裸名；跨库同名时主库占裸名，所有非主库表统一带库名前缀。
    for cand in candidates:
        collides = len(binds_by_raw_name[cand.raw_name]) > 1
        table_name = cand.raw_name if (not collides or cand.is_core) else f"{cand.bind_name}:{cand.raw_name}"
        page_title = cand.explicit_title if cand.explicit_title is not None else table_name
        columns = _extract_columns_from_model(cand.model_class)
        table_info = DatabaseTableInfo(
            table_name=table_name,
            table_title=page_title,
            columns=columns,
            model_class=cand.model_class,
        )
        logger.trace(
            t(
                "log.db_admin.adding_table_name_page_create",
                table_name=table_name,
                page_title=page_title,
                plugin_name=cand.plugin_id,
            )
        )
        if cand.plugin_id not in plugin_tables:
            plugin_tables[cand.plugin_id] = []
        plugin_tables[cand.plugin_id].append(table_info)

    return plugin_tables


def get_all_plugin_databases() -> List[PluginDatabaseInfo]:
    """Get all plugin databases with their tables"""
    plugin_tables = _collect_admin_models()

    result = []
    for plugin_id, tables in plugin_tables.items():
        # 根据插件 ID 设置更友好的名称
        if plugin_id == "core":
            plugin_name = "核心功能"
        else:
            plugin_name = plugin_id
        result.append(PluginDatabaseInfo(plugin_id, plugin_name, tables))

    return result


def get_plugin_databases(plugin_id: str) -> Optional[PluginDatabaseInfo]:
    """Get database info for a specific plugin"""
    all_plugins = get_all_plugin_databases()
    for plugin in all_plugins:
        if plugin.plugin_id == plugin_id:
            return plugin
    return None


def get_table_info(table_name: str) -> Optional[DatabaseTableInfo]:
    """Get table info by table name"""
    plugin_tables = _collect_admin_models()

    # 遍历所有插件的表来查找
    for tables in plugin_tables.values():
        for table in tables:
            if table.table_name == table_name:
                return table

    return None


def _sa_table(model_class: type[SQLModel]) -> Table | None:
    tables = model_class.metadata.tables
    raw_tn: object = model_class.__tablename__
    if isinstance(raw_tn, str) and raw_tn in tables:
        return tables[raw_tn]
    name = model_class.__name__.lower()
    if name not in tables:
        return None
    return tables[name]


def _build_where_clause(
    model_class: Type[SQLModel],
    table_info: DatabaseTableInfo,
    search: str = "",
    search_columns: str = "",
    filter_columns: str = "",
    filter_values: str = "",
) -> ColumnElement[bool] | None:
    """Build the same WHERE clause used by paginated list and CSV export."""
    table = _sa_table(model_class)
    if table is None:
        return None
    conditions: list[ColumnElement[bool]] = []
    valid_names = {col.name for col in table_info.columns}
    col_type_by_name = {col.name: col.col_type for col in table_info.columns}

    if search:
        search_term = f"%{search}%"
        search_conditions: list[ColumnElement[bool]] = []
        if search_columns:
            search_col_list = [col.strip() for col in search_columns.split(",") if col.strip()]
        else:
            search_col_list = [col.name for col in table_info.columns]
        for col_name in search_col_list:
            if col_name not in valid_names or col_name not in table.c:
                continue
            col_attr = table.c[col_name]
            col_type = col_type_by_name[col_name] if col_name in col_type_by_name else "str"
            if col_type in ("str", "text", "json"):
                search_conditions.append(col_attr.ilike(search_term))
            elif col_type in ("int", "float", "datetime", "date", "time"):
                search_conditions.append(cast(col_attr, String).ilike(search_term))
        if search_conditions:
            conditions.append(or_(*search_conditions))

    if filter_columns and filter_values:
        filter_col_list = [col.strip() for col in filter_columns.split(",")]
        filter_val_list = [val.strip() for val in filter_values.split(",")]
        min_len = min(len(filter_col_list), len(filter_val_list))
        for i in range(min_len):
            col_name = filter_col_list[i]
            filter_val = filter_val_list[i]
            if col_name not in valid_names or col_name not in table.c:
                continue
            col_attr = table.c[col_name]
            col_type = col_type_by_name[col_name] if col_name in col_type_by_name else "str"
            if col_type in ("str", "text", "json"):
                conditions.append(col_attr.ilike(f"%{filter_val}%"))
            else:
                conditions.append(col_attr == filter_val)

    if conditions:
        return and_(*conditions)
    return None


def _serialize_cell(value: object, col_type: str) -> object:
    """Serialize a cell the same way the paginated list API does (minus wrapping in dict)."""
    if value is None:
        return None
    if col_type == "datetime":
        if isinstance(value, datetime):
            return value.isoformat()
        return str(value)
    if col_type == "json":
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError, OverflowError):
            return str(value)
    return value


def _excel_neutralize(text: str) -> str:
    if not text:
        return text
    head = text[0]
    if head in ("=", "@", "\t", "\r"):
        return f"'{text}"
    if head in ("+", "-") and (len(text) == 1 or not text[1].isdigit()):
        return f"'{text}"
    return text


def csv_cell(value: object, col_type: str = "str") -> str:
    """Normalize a DB value to a CSV cell string (empty for NULL)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    serialized = _serialize_cell(value, col_type)
    if serialized is None:
        return ""
    return _excel_neutralize(str(serialized))


def encode_csv_rows(rows: List[List[str]]) -> bytes:
    """Encode rows as UTF-8 CSV. CPU-bound; call via asyncio.to_thread."""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8")


def _row_mapping(item: object) -> dict[str, object]:
    if isinstance(item, SQLModel):
        return dict(item.model_dump())
    if isinstance(item, SimpleNamespace):
        return dict(vars(item))
    return {}


def _row_cells(item: object, columns: List[ColumnInfo]) -> List[str]:
    data = _row_mapping(item)
    cells: List[str] = []
    for column in columns:
        value = data[column.name] if column.name in data else None
        cells.append(csv_cell(value, column.col_type))
    return cells


def _pk_column(model_class: type[SQLModel]) -> ColumnElement[str] | None:
    table = _sa_table(model_class)
    if table is None or "id" not in table.c:
        return None
    pk = table.c.id
    assert isinstance(pk, ColumnElement)
    return pk


@asynccontextmanager
async def _model_read_session(model_class: object) -> AsyncIterator[AsyncSession]:
    bind = _resolve_bind(model_class)
    if bind.is_core:
        sem = sqlite_read_semaphore
        if sem is not None:
            async with sem:
                async with async_maker() as session:
                    yield session
            return
        async with async_maker() as session:
            yield session
        return
    async with bind.read_session() as session:
        yield session


@asynccontextmanager
async def _model_write_session(model_class: object, label: str) -> AsyncIterator[AsyncSession]:
    bind = _resolve_bind(model_class)
    if bind.is_core:
        async with async_maker() as session:
            yield session
        return
    maker = bind.async_maker
    if maker is None:
        raise RuntimeError(f"DatabaseBind({bind.name}) 尚未初始化")
    if bind.db_type == "sqlite":
        async with bind.write_gate.hold(core=False, label=label):
            async with maker() as session:
                yield session
        return
    async with maker() as session:
        yield session


@asynccontextmanager
async def _csv_db_session(model_class: object = None) -> AsyncIterator[AsyncSession]:
    async with _model_read_session(model_class) as session:
        yield session


async def iter_table_csv(
    table_name: str,
    search: str = "",
    search_columns: str = "",
    filter_columns: str = "",
    filter_values: str = "",
) -> AsyncIterator[bytes]:
    """Stream a full-table (or filtered) CSV in small batches.

    Must not block the Core event loop: each batch is an awaited DB fetch,
    CSV encoding runs in a thread, and we ``sleep(0)`` between batches so
    bot WS / scheduler / other HTTP can run.
    """
    table_info = get_table_info(table_name)
    if not table_info:
        return

    columns = table_info.columns
    header = [col.name for col in columns]
    yield CSV_BOM + encode_csv_rows([header])
    await asyncio.sleep(0)

    model_class = table_info.model_class
    where_clause = _build_where_clause(
        model_class,
        table_info,
        search=search,
        search_columns=search_columns,
        filter_columns=filter_columns,
        filter_values=filter_values,
    )
    pk_col = _pk_column(model_class) if isinstance(model_class, type) and issubclass(model_class, SQLModel) else None

    try:
        async with _csv_db_session(model_class) as session:
            last_pk: str | int | None = None
            offset = 0
            while True:
                query = select(model_class)
                if where_clause is not None:
                    query = query.where(where_clause)
                if pk_col is not None:
                    query = query.order_by(pk_col)
                    if last_pk is not None:
                        query = query.where(pk_col > last_pk)
                    query = query.limit(CSV_EXPORT_BATCH)
                else:
                    query = query.offset(offset).limit(CSV_EXPORT_BATCH)

                result = await session.execute(query)
                items = result.scalars().all()
                if not items:
                    break

                rows = [_row_cells(item, columns) for item in items]
                chunk = await asyncio.to_thread(encode_csv_rows, rows)
                yield chunk

                if pk_col is not None:
                    mapping = _row_mapping(items[-1])
                    pk_val = mapping["id"] if "id" in mapping else None
                    if isinstance(pk_val, bool) or not isinstance(pk_val, (str, int)):
                        raise RuntimeError("csv export keyset requires str|int id")
                    last_pk = pk_val
                else:
                    offset += len(items)
                if len(items) < CSV_EXPORT_BATCH:
                    break
                await asyncio.sleep(0)
    except Exception as e:
        logger.error(t("log.db_admin.get_table_data_fail", error=e))
        raise


async def get_table_data(
    table_name: str,
    page: int = 1,
    per_page: int = 20,
    search: str = "",
    search_columns: str = "",
    filter_columns: str = "",
    filter_values: str = "",
) -> PaginatedData:
    """Get paginated data from a table with optional search and filter"""
    page = max(1, page)
    per_page = max(1, min(per_page, 500))

    table_info = get_table_info(table_name)
    if not table_info:
        return PaginatedData([], 0, page, per_page)

    model_class = table_info.model_class
    where_clause = _build_where_clause(
        model_class,
        table_info,
        search=search,
        search_columns=search_columns,
        filter_columns=filter_columns,
        filter_values=filter_values,
    )

    try:
        async with _model_read_session(model_class) as session:
            if where_clause is not None:
                count_query = select(func.count()).select_from(model_class).where(where_clause)
            else:
                count_query = select(func.count()).select_from(model_class)
            count_result = await session.execute(count_query)
            total = count_result.scalar() or 0

            offset = (page - 1) * per_page
            if where_clause is not None:
                query = select(model_class).where(where_clause).offset(offset).limit(per_page)
            else:
                query = select(model_class).offset(offset).limit(per_page)

            result = await session.execute(query)
            items = result.scalars().all()

            dict_items = []
            for item in items:
                item_dict = {}
                for column in table_info.columns:
                    if hasattr(item, column.name):
                        item_dict[column.name] = _serialize_cell(getattr(item, column.name), column.col_type)
                dict_items.append(item_dict)

            return PaginatedData(dict_items, total, page, per_page)
    except Exception as e:
        logger.error(t("log.db_admin.get_table_data_fail", error=e))
        return PaginatedData([], 0, page, per_page)


async def create_record(table_name: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Create a new record in the table"""
    table_info = get_table_info(table_name)
    if not table_info:
        return None

    model_class = table_info.model_class

    try:
        async with _model_write_session(model_class, f"admin.create:{table_name}") as session:
            # 创建新记录
            record = model_class(**data)
            session.add(record)
            await session.commit()
            await session.refresh(record)

            # 转换为字典
            result_dict = {}
            for column in table_info.columns:
                if hasattr(record, column.name):
                    value = getattr(record, column.name)
                    if value is not None:
                        if column.col_type == "datetime":
                            value = value.isoformat()
                        elif column.col_type == "json":
                            import json

                            try:
                                value = json.dumps(value, ensure_ascii=False)
                            except Exception:
                                value = str(value)
                    result_dict[column.name] = value

            return result_dict
    except Exception as e:
        logger.error(t("log.db_admin.create_record_fail", error=e))
        return None


async def update_record(
    table_name: str,
    record_id: Any,
    data: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Update a record in the table"""
    table_info = get_table_info(table_name)
    if not table_info:
        return None

    model_class = table_info.model_class

    try:
        async with _model_write_session(model_class, f"admin.update:{table_name}") as session:
            # 获取记录
            # 假设主键是 id 字段
            if hasattr(model_class, "id"):
                id_field = getattr(model_class, "id")
                query = select(model_class).where(id_field == record_id)
            else:
                # 尝试第一个列作为主键
                first_column = table_info.columns[0].name if table_info.columns else "id"
                id_field = getattr(model_class, first_column, None)
                if id_field is None:
                    return None
                query = select(model_class).where(id_field == record_id)

            result = await session.execute(query)
            record = result.scalar_one_or_none()

            if not record:
                return None

            # 更新字段
            for key, value in data.items():
                if hasattr(record, key):
                    setattr(record, key, value)

            await session.commit()
            await session.refresh(record)

            # 转换为字典
            result_dict = {}
            for column in table_info.columns:
                if hasattr(record, column.name):
                    value = getattr(record, column.name)
                    if value is not None:
                        if column.col_type == "datetime":
                            value = value.isoformat()
                        elif column.col_type == "json":
                            import json

                            try:
                                value = json.dumps(value, ensure_ascii=False)
                            except Exception:
                                value = str(value)
                    result_dict[column.name] = value

            return result_dict
    except Exception as e:
        logger.error(t("log.db_admin.update_record_fail", error=e))
        return None


async def delete_record(table_name: str, record_id: Any) -> bool:
    """Delete a record from the table"""
    table_info = get_table_info(table_name)
    if not table_info:
        return False

    model_class = table_info.model_class

    try:
        async with _model_write_session(model_class, f"admin.delete:{table_name}") as session:
            # 获取记录
            if hasattr(model_class, "id"):
                id_field = getattr(model_class, "id")
                query = select(model_class).where(id_field == record_id)
            else:
                first_column = table_info.columns[0].name if table_info.columns else "id"
                id_field = getattr(model_class, first_column, None)
                if id_field is None:
                    return False
                query = select(model_class).where(id_field == record_id)

            result = await session.execute(query)
            record = result.scalar_one_or_none()

            if not record:
                return False

            await session.delete(record)
            await session.commit()
            return True
    except Exception as e:
        logger.error(t("log.db_admin.delete_record_fail", error=e))
        return False
