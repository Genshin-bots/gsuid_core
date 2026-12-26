"""gscore-sdk 声明式扁平 JSON 配置容器（供新 SDK 插件离线测试与双模运行使用）。"""

from __future__ import annotations

import os
import json
import time
import uuid
from copy import deepcopy
from typing import Dict, List, Generic, TypeVar, Optional
from pathlib import Path
from dataclasses import dataclass

from gscore_sdk.wire.catalog import ConfigFieldSpec, ConfigGroupSpec

T = TypeVar("T")


def _coerce_typed_value(default: object, raw: object) -> object:
    """按字段默认值类型强制归一化配置值，防止 WebConsole 字符串补丁污染字段类型。"""
    if isinstance(default, bool):
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return raw != 0
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low in ("", "0", "false", "no", "off", "null", "none"):
                return False
            if low in ("1", "true", "yes", "on"):
                return True
        return bool(raw)
    if isinstance(default, int):
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            return default
        try:
            return int(raw)
        except ValueError:
            return default
    if isinstance(default, float):
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            return default
        try:
            return float(raw)
        except ValueError:
            return default
    if isinstance(default, list):
        if not isinstance(raw, list):
            return [str(raw)] if raw is not None else []
        is_int_list = bool(default) and all(isinstance(x, int) and not isinstance(x, bool) for x in default)
        if is_int_list:
            out_ints: List[int] = []
            for item in raw:
                if isinstance(item, bool) or not isinstance(item, (int, float, str)):
                    continue
                try:
                    out_ints.append(int(item))
                except ValueError:
                    continue
            return out_ints
        return [str(x) for x in raw]
    if isinstance(default, dict):
        return {str(k): v for k, v in raw.items()} if isinstance(raw, dict) else deepcopy(default)
    if isinstance(default, str):
        return str(raw) if raw is not None else ""
    return raw


@dataclass
class ConfigField(Generic[T]):
    title: str
    desc: str
    default: T
    secret: bool = False
    options: Optional[List[T]] = None


class TypedConfig:
    """轻量扁平 JSON 配置容器（离线测试与双模运行时均独立可用，并可导出至 WebConsole）。"""

    def __init__(
        self,
        plugin_name: str,
        fields: Dict[str, ConfigField[object]],
        *,
        path: Optional[Path] = None,
        config_name: Optional[str] = None,
    ) -> None:
        self.plugin_name = plugin_name
        self.config_name = config_name or plugin_name
        self.fields = dict(fields)
        self.path = path
        self._values: Dict[str, object] = {k: deepcopy(f.default) for k, f in self.fields.items()}
        if self.path is not None and self.path.is_file():
            self.reload()

    def get(self, key: str) -> object:
        if key not in self._values:
            raise KeyError(f"Unknown config key: {key}")
        return self._values[key]

    def set(self, key: str, value: object, *, persist: bool = True) -> None:
        if key not in self.fields:
            raise KeyError(f"Unknown config key: {key}")
        self._values[key] = _coerce_typed_value(self.fields[key].default, value)
        if persist and self.path is not None:
            self.save()

    def apply_patch(self, key: str, value_json: str, *, persist: bool = False) -> None:
        """应用宿主推送的热更新（宿主代理已完成原子落盘，默认仅更新内存避免双端竞争写）。"""
        if key not in self.fields:
            return
        try:
            parsed: object = json.loads(value_json)
        except json.JSONDecodeError:
            return
        self._values[key] = _coerce_typed_value(self.fields[key].default, parsed)
        if persist and self.path is not None:
            self.save()

    def reload(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            raw: object = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(raw, dict):
            for key, field in self.fields.items():
                if key in raw:
                    val = raw[key]
                    # 兼容 WebConsole StringConfig 风格写入（{"data": ..., "title": ...}）
                    if isinstance(val, dict) and "data" in val and "title" in val:
                        val = val["data"]
                    self._values[key] = _coerce_typed_value(field.default, val)

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        existing: Dict[str, object] = {}
        try:
            loaded: object = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = {str(k): v for k, v in loaded.items()}
        except (FileNotFoundError, json.JSONDecodeError):
            existing = {}

        out: Dict[str, object] = dict(existing)
        for key, val in self._values.items():
            prev = existing[key] if key in existing else None
            if isinstance(prev, dict) and "data" in prev and "title" in prev:
                updated = dict(prev)
                updated["data"] = val
                out[key] = updated
            else:
                out[key] = val

        tmp = self.path.with_name(f"{self.path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
            for attempt in range(3):
                try:
                    os.replace(tmp, self.path)
                    break
                except PermissionError:
                    if attempt >= 2:
                        raise
                    time.sleep(0.05)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def to_catalog_spec(self) -> ConfigGroupSpec:
        """导出为 PluginCatalog 的 ConfigGroupSpec，供宿主 WebConsole 渲染与热更新。"""
        out_fields: List[ConfigFieldSpec] = []
        for key, f in self.fields.items():
            val = self._values[key] if key in self._values else deepcopy(f.default)
            if isinstance(f.default, bool):
                ftype = "GsBool"
            elif isinstance(f.default, int):
                ftype = "GsInt"
            elif isinstance(f.default, float):
                ftype = "GsFloat"
            elif isinstance(f.default, list):
                is_int_list = bool(f.default) and all(isinstance(x, int) and not isinstance(x, bool) for x in f.default)
                ftype = "GsList" if is_int_list else "GsListStr"
            elif isinstance(f.default, dict):
                ftype = "GsDict"
            else:
                ftype = "GsStr"
            opts_json = json.dumps(f.options, ensure_ascii=False) if f.options else None
            out_fields.append(
                ConfigFieldSpec(
                    key=key,
                    field_type=ftype,
                    title=f.title,
                    desc=f.desc,
                    value_json=json.dumps(val, ensure_ascii=False, default=str),
                    default_json=json.dumps(f.default, ensure_ascii=False, default=str),
                    secret=f.secret,
                    options_json=opts_json,
                )
            )
        return ConfigGroupSpec(
            config_name=self.config_name,
            plugin_name=self.plugin_name,
            config_path=str(self.path) if self.path is not None else "",
            fields=out_fields,
        )
