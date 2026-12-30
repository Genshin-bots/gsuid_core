"""图床 / 媒体托管策略与多账户 Profile 存储（两阶段全量校验原子写 + 0o600 密钥文件权限）。"""

from __future__ import annotations

import re
import time
import uuid
import hashlib
from copy import deepcopy
from pathlib import Path
from collections.abc import Mapping

import msgspec
from msgspec import json as msgjson
from boltons.fileutils import atomic_save

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.data_store import CONFIGS_PATH
from gsuid_core.utils.path_safety import confine_to_root, is_safe_filename
from gsuid_core.utils.secret_mask import unmask_against, is_secret_key_name
from gsuid_core.utils.plugins_config.models import (
    GSC,
    GsDivider,
    GsIntConfig,
    GsStrConfig,
    GsBoolConfig,
    GsListConfig,
    GsColorConfig,
    GsFloatConfig,
    GsButtonConfig,
    GsListStrConfig,
)
from gsuid_core.utils.plugins_config.gs_config import StringConfig, pic_upload_config

from .protocol import (
    DEFAULT_PROFILE_ID,
    UploadPurpose,
    RoutingStrategy,
    HostConfigScalar,
    FinalFallbackMode,
    parse_driver_key,
    parse_instance_id,
    format_instance_id,
    validate_profile_id,
)
from .registry import LEGACY_BUILTIN_ALIASES, MediaHostDriverEntry
from .circuit_breaker import CircuitConfig

_SAFE_DIR_CHAR_RE = re.compile(r"[^A-Za-z0-9_.-]")


class InstancePolicy(msgspec.Struct):
    enabled: bool = False
    priority: int = 100
    weight: int = 10
    auto_delete: bool = True


class RoutingPolicy(msgspec.Struct):
    strategy: RoutingStrategy = "priority"
    failover_enabled: bool = True
    max_attempts: int = 3
    timeout_sec: float = 20.0
    final_fallback: FinalFallbackMode = "base64"


class CircuitBreakerPolicy(msgspec.Struct):
    enabled: bool = True
    failure_threshold: int = 3
    cooldown_sec: int = 60


class CleanupPolicy(msgspec.Struct):
    """按上传用途配置的延迟删除时长（秒），0 表示不自动删。"""

    chat_delay_sec: int = 30
    # Markdown 图可能在渲染时才被拉取，默认保留更久
    markdown_delay_sec: int = 86400


CHAT_DELAY_MAX_SEC = 86400
MARKDOWN_DELAY_MAX_SEC = 30 * 86400


class MediaHostPolicyFile(msgspec.Struct):
    version: int = 1
    routing: RoutingPolicy = msgspec.field(default_factory=RoutingPolicy)
    circuit_breaker: CircuitBreakerPolicy = msgspec.field(default_factory=CircuitBreakerPolicy)
    cleanup: CleanupPolicy = msgspec.field(default_factory=CleanupPolicy)
    instances: dict[str, InstancePolicy] = msgspec.field(default_factory=dict)


class ProfileRecord(msgspec.Struct):
    profile_id: str
    driver_key: str
    label: str
    created_at: float
    updated_at: float
    values: dict[str, HostConfigScalar] = msgspec.field(default_factory=dict)


def _atomic_write_json(path: Path, obj: msgspec.Struct, *, perms: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = msgjson.format(msgjson.encode(obj), indent=2)
    with atomic_save(
        str(path),
        text_mode=False,
        overwrite=True,
        overwrite_part=True,
        file_perms=perms,
    ) as fp:
        if fp is not None:
            fp.write(payload)


def _driver_dir_name(driver_key: str) -> str:
    plugin_name, name = parse_driver_key(driver_key)
    digest = hashlib.sha256(driver_key.encode("utf-8")).hexdigest()[:8]
    safe_p = _SAFE_DIR_CHAR_RE.sub("_", plugin_name)[:24] or "plugin"
    safe_n = _SAFE_DIR_CHAR_RE.sub("_", name)[:24] or "host"
    return f"{safe_p}__{safe_n}__{digest}"


def _extract_scalar(item: GSC) -> HostConfigScalar:
    if isinstance(item, (GsDivider, GsButtonConfig)):
        return None
    val = item.data
    if isinstance(val, (str, int, float, bool)) or val is None:
        return val
    if isinstance(val, list):
        str_items = [v for v in val if isinstance(v, str)]
        if len(str_items) == len(val):
            return str_items
        int_items = [v for v in val if isinstance(v, int) and not isinstance(v, bool)]
        if len(int_items) == len(val):
            return int_items
    return str(val)


def _is_secret_field(key: str, field_def: GSC) -> bool:
    if is_secret_key_name(key):
        return True
    if isinstance(field_def, (GsDivider, GsColorConfig, GsButtonConfig)):
        return False
    return bool(field_def.secret)


def _assign_gsc_scalar(field_def: GSC, value: HostConfigScalar) -> None:
    if isinstance(field_def, GsBoolConfig) and isinstance(value, bool):
        field_def.data = value
    elif isinstance(field_def, GsIntConfig) and isinstance(value, int) and not isinstance(value, bool):
        field_def.data = value
    elif isinstance(field_def, GsFloatConfig) and isinstance(value, (int, float)) and not isinstance(value, bool):
        field_def.data = float(value)
    elif isinstance(field_def, GsStrConfig) and isinstance(value, str):
        field_def.data = value
    elif isinstance(field_def, GsListStrConfig) and isinstance(value, list):
        field_def.data = [str(v) for v in value]
    elif isinstance(field_def, GsListConfig) and isinstance(value, list):
        field_def.data = [int(v) for v in value if isinstance(v, int) and not isinstance(v, bool)]
    else:
        raise ValueError(f"字段 {field_def.title} 值类型与配置定义不匹配")


def _coerce_for_schema(key: str, field_def: GSC, raw: object, old_val: HostConfigScalar) -> HostConfigScalar:
    unmasked = unmask_against(raw, old_val) if _is_secret_field(key, field_def) else raw
    if isinstance(field_def, GsBoolConfig):
        if isinstance(unmasked, bool):
            return unmasked
        if isinstance(unmasked, str):
            low = unmasked.strip().lower()
            if low in ("true", "1", "yes", "on"):
                return True
            if low in ("false", "0", "no", "off"):
                return False
        raise ValueError(f"字段 {field_def.title} 需要布尔值")
    if isinstance(field_def, GsIntConfig):
        if isinstance(unmasked, bool):
            raise ValueError(f"字段 {field_def.title} 需要整数")
        if isinstance(unmasked, int):
            num = unmasked
        elif isinstance(unmasked, str):
            text = unmasked.strip()
            body = text[1:] if text.startswith("-") else text
            if not body or not body.isdigit():
                raise ValueError(f"字段 {field_def.title} 需要整数")
            num = int(text)
        else:
            raise ValueError(f"字段 {field_def.title} 需要整数")
        return min(num, field_def.max_value) if field_def.max_value is not None else num
    if isinstance(field_def, GsFloatConfig):
        if isinstance(unmasked, bool):
            raise ValueError(f"字段 {field_def.title} 需要数字")
        if isinstance(unmasked, (int, float)):
            fval = float(unmasked)
        elif isinstance(unmasked, str):
            fval = float(unmasked.strip())
        else:
            raise ValueError(f"字段 {field_def.title} 需要数字")
        if field_def.min_value is not None:
            fval = max(field_def.min_value, fval)
        if field_def.max_value is not None:
            fval = min(field_def.max_value, fval)
        return fval
    if isinstance(field_def, GsStrConfig):
        sval = "" if unmasked is None else str(unmasked)
        if field_def.options and sval and sval not in field_def.options:
            raise ValueError(f"字段 {field_def.title} 取值非法: {sval!r}")
        return sval
    if isinstance(field_def, GsListStrConfig):
        if isinstance(unmasked, list):
            return [str(v) for v in unmasked]
        if isinstance(unmasked, str):
            return [p.strip() for p in unmasked.split(",") if p.strip()]
        raise ValueError(f"字段 {field_def.title} 需要字符串列表")
    if isinstance(field_def, GsListConfig):
        if isinstance(unmasked, list):
            out: list[int] = []
            for v in unmasked:
                if isinstance(v, bool):
                    raise ValueError(f"字段 {field_def.title} 需要整数列表")
                out.append(int(str(v).strip()))
            return out
        raise ValueError(f"字段 {field_def.title} 需要整数列表")
    return old_val


class MediaHostStore:
    """管理 policy.json 与 profiles/*.json 的迁移、两阶段校验写入与内存快照。"""

    def __init__(self, base_dir: Path | None = None, *, legacy_config: StringConfig | None = None) -> None:
        self._base_dir = base_dir if base_dir is not None else (CONFIGS_PATH / "image_hosts")
        self._legacy_config = legacy_config if legacy_config is not None else pic_upload_config
        self._policy_path = self._base_dir / "policy.json"
        self._profiles_root = self._base_dir / "profiles"
        self._policy: MediaHostPolicyFile | None = None
        self._profiles_cache: dict[str, dict[str, ProfileRecord]] = {}
        self._version: int = 1

    @property
    def version(self) -> int:
        return self._version

    def _bump(self) -> None:
        self._version += 1

    def is_enabled(self) -> bool:
        return bool(self._legacy_config.get_config("EnablePicSrv").data)

    def set_enabled(self, enabled: bool) -> None:
        self._legacy_config.set_config("EnablePicSrv", bool(enabled))
        self._bump()

    def get_policy(self) -> MediaHostPolicyFile:
        if self._policy is None:
            self._policy = self._load_or_migrate_policy()
        return self._policy

    def _load_or_migrate_policy(self) -> MediaHostPolicyFile:
        if self._policy_path.exists():
            try:
                loaded = msgjson.decode(self._policy_path.read_bytes(), type=MediaHostPolicyFile)
                if loaded.version != 1:
                    loaded.version = 1
                return loaded
            except (OSError, msgspec.ValidationError, msgspec.DecodeError) as exc:
                logger.warning(t("log.upload.policy_load_fail", error=exc))
                backup = self._policy_path.with_name(f"policy.json.corrupt.{int(time.time())}")
                try:
                    self._policy_path.replace(backup)
                    logger.warning(t("log.upload.policy_corrupt_backed_up", backup=backup.name))
                except OSError:
                    pass
        migrated = MediaHostPolicyFile()
        if "AutoDelete" in self._legacy_config.config and not bool(self._legacy_config.get_config("AutoDelete").data):
            # 老用户显式关闭过全局 AutoDelete：首次迁移为按用途延迟 = 0，避免升级后误删图
            migrated.cleanup.chat_delay_sec = 0
            migrated.cleanup.markdown_delay_sec = 0
        raw_uploader = str(self._legacy_config.get_config("PicUploader").data or "local").strip().lower()
        migrated_any = False
        if raw_uploader in LEGACY_BUILTIN_ALIASES:
            should_enable = True
            if raw_uploader == "local":
                raw_srv = (
                    str(self._legacy_config.get_config("PicSrv").data or "").strip()
                    if "PicSrv" in self._legacy_config.config
                    else ""
                )
                should_enable = bool(self.is_enabled() or raw_srv)
            if should_enable:
                inst_id = format_instance_id(LEGACY_BUILTIN_ALIASES[raw_uploader], DEFAULT_PROFILE_ID)
                migrated.instances[inst_id] = InstancePolicy(enabled=True, priority=10, weight=50)
                migrated_any = True
                logger.info(t("log.upload.policy_migrated", uploader=raw_uploader, instance_id=inst_id))
        elif raw_uploader == "custom":
            logger.warning(t("log.upload.policy_legacy_custom_skipped"))
        # 未迁移出任何启用实例时暂不落盘空 policy.json，避免用户后续改旧配置时被空策略锁死
        if migrated_any:
            _atomic_write_json(self._policy_path, migrated, perms=0o644)
        return migrated

    def ensure_legacy_active_if_empty(self) -> None:
        """旧配置页开启 EnablePicSrv / 填写 PicSrv 且尚未配置任何实例时，自动补迁移默认源。"""
        pol = self.get_policy()
        if any(inst.enabled for inst in pol.instances.values()):
            return
        if not self.is_enabled():
            return
        raw_uploader = str(self._legacy_config.get_config("PicUploader").data or "local").strip().lower()
        if raw_uploader not in LEGACY_BUILTIN_ALIASES:
            return
        if raw_uploader == "local":
            raw_srv = (
                str(self._legacy_config.get_config("PicSrv").data or "").strip()
                if "PicSrv" in self._legacy_config.config
                else ""
            )
            if not raw_srv:
                return
        self.sync_legacy_pic_uploader(raw_uploader)

    def save_policy(self, policy: MediaHostPolicyFile) -> None:
        next_pol = deepcopy(policy)
        next_pol.routing.max_attempts = max(1, min(10, int(next_pol.routing.max_attempts)))
        next_pol.routing.timeout_sec = max(1.0, min(300.0, float(next_pol.routing.timeout_sec)))
        next_pol.circuit_breaker.failure_threshold = max(1, min(50, int(next_pol.circuit_breaker.failure_threshold)))
        next_pol.circuit_breaker.cooldown_sec = max(5, min(86400, int(next_pol.circuit_breaker.cooldown_sec)))
        next_pol.cleanup.chat_delay_sec = max(0, min(CHAT_DELAY_MAX_SEC, int(next_pol.cleanup.chat_delay_sec)))
        next_pol.cleanup.markdown_delay_sec = max(
            0, min(MARKDOWN_DELAY_MAX_SEC, int(next_pol.cleanup.markdown_delay_sec))
        )
        for inst_pol in next_pol.instances.values():
            inst_pol.priority = max(1, min(9999, int(inst_pol.priority)))
            inst_pol.weight = max(1, min(1000, int(inst_pol.weight)))
        _atomic_write_json(self._policy_path, next_pol, perms=0o644)
        self._policy = next_pol
        self._bump()

    def get_instance_policy(self, instance_id: str, entry: MediaHostDriverEntry) -> InstancePolicy:
        pol = self.get_policy()
        if instance_id in pol.instances:
            return pol.instances[instance_id]
        return InstancePolicy(enabled=False, priority=entry.default_priority, weight=entry.default_weight)

    def circuit_config(self) -> CircuitConfig:
        cb = self.get_policy().circuit_breaker
        return CircuitConfig(enabled=cb.enabled, failure_threshold=cb.failure_threshold, cooldown_sec=cb.cooldown_sec)

    def cleanup_delay_for(self, purpose: UploadPurpose) -> int:
        """返回该用途的默认延迟删除秒数，0 表示不自动删。"""
        if purpose == "health_check":
            return 0
        cleanup = self.get_policy().cleanup
        return cleanup.markdown_delay_sec if purpose == "markdown" else cleanup.chat_delay_sec

    def _driver_profiles_dir(self, driver_key: str) -> Path:
        self._profiles_root.mkdir(parents=True, exist_ok=True)
        return confine_to_root(_driver_dir_name(driver_key), self._profiles_root)

    def list_profiles(self, driver_key: str) -> list[ProfileRecord]:
        if driver_key in self._profiles_cache:
            return sorted(self._profiles_cache[driver_key].values(), key=lambda r: (r.created_at, r.profile_id))
        loaded: dict[str, ProfileRecord] = {}
        pdir = self._driver_profiles_dir(driver_key)
        if pdir.is_dir():
            for fp in sorted(pdir.glob("*.json")):
                try:
                    rec = msgjson.decode(fp.read_bytes(), type=ProfileRecord)
                    if rec.driver_key == driver_key:
                        loaded[rec.profile_id] = rec
                except (OSError, msgspec.ValidationError, msgspec.DecodeError) as exc:
                    logger.warning(t("log.upload.profile_load_fail", path=fp.name, error=exc))
        self._profiles_cache[driver_key] = loaded
        return sorted(loaded.values(), key=lambda r: (r.created_at, r.profile_id))

    def get_profile(self, driver_key: str, profile_id: str) -> ProfileRecord | None:
        self.list_profiles(driver_key)
        bucket = self._profiles_cache[driver_key]
        return bucket[profile_id] if profile_id in bucket else None

    def _profile_file_path(self, driver_key: str, profile_id: str) -> Path:
        fname = f"{validate_profile_id(profile_id)}.json"
        if not is_safe_filename(fname):
            raise ValueError(f"非法文件名: {fname!r}")
        return confine_to_root(fname, self._driver_profiles_dir(driver_key))

    def _default_schema_key_pairs(self, entry: MediaHostDriverEntry) -> list[tuple[str, str]]:
        source = entry.default_config_source
        if source is None:
            return []
        if entry.default_key_map:
            return [(logical, orig) for logical, orig in entry.default_key_map.items() if orig in source.config_default]
        allowed = (
            list(entry.default_config_keys)
            if entry.default_config_keys is not None
            else list(source.config_default.keys())
        )
        return [(k, k) for k in allowed if k in source.config_default]

    def resolve_instance_values(self, entry: MediaHostDriverEntry, profile_id: str) -> dict[str, HostConfigScalar]:
        if profile_id == DEFAULT_PROFILE_ID:
            values: dict[str, HostConfigScalar] = {
                k: _extract_scalar(f)
                for k, f in entry.config_schema.items()
                if not isinstance(f, (GsDivider, GsButtonConfig))
            }
            source = entry.default_config_source
            if source is not None:
                for logical_key, orig_key in self._default_schema_key_pairs(entry):
                    if orig_key in source.config:
                        values[logical_key] = _extract_scalar(source.get_config(orig_key))
            return values

        rec = self.get_profile(entry.driver_key, profile_id)
        return {
            k: (rec.values[k] if rec is not None and k in rec.values else _extract_scalar(f))
            for k, f in entry.config_schema.items()
            if not isinstance(f, (GsDivider, GsButtonConfig))
        }

    def create_profile(
        self,
        entry: MediaHostDriverEntry,
        *,
        label: str,
        incoming_values: Mapping[str, object],
        clone_from_profile_id: str | None = None,
        initial_policy: InstancePolicy | None = None,
    ) -> ProfileRecord:
        if not entry.supports_multi_profile:
            raise ValueError(f"图床源 {entry.driver_key} 不支持多账户配置")
        clean_label = label.strip()
        if not clean_label:
            raise ValueError("账户名称不能为空")

        if clone_from_profile_id is not None and clone_from_profile_id != DEFAULT_PROFILE_ID:
            if self.get_profile(entry.driver_key, clone_from_profile_id) is None:
                raise ValueError(f"被克隆的源账户 {entry.driver_key}#{clone_from_profile_id} 不存在")

        for raw_key in incoming_values:
            if raw_key not in entry.config_schema:
                raise ValueError(f"字段 {raw_key!r} 不在该图床配置模板内")

        base_values = (
            self.resolve_instance_values(entry, clone_from_profile_id)
            if clone_from_profile_id is not None
            else {
                k: _extract_scalar(f)
                for k, f in entry.config_schema.items()
                if not isinstance(f, (GsDivider, GsButtonConfig))
            }
        )
        merged: dict[str, HostConfigScalar] = {}
        for key, field_def in entry.config_schema.items():
            if isinstance(field_def, (GsDivider, GsButtonConfig)):
                continue
            old_val = base_values[key] if key in base_values else _extract_scalar(field_def)
            merged[key] = (
                _coerce_for_schema(key, field_def, incoming_values[key], old_val) if key in incoming_values else old_val
            )

        self.list_profiles(entry.driver_key)
        bucket = self._profiles_cache[entry.driver_key]
        profile_id = f"p_{uuid.uuid4().hex[:8]}"
        while profile_id in bucket or profile_id == DEFAULT_PROFILE_ID:
            profile_id = f"p_{uuid.uuid4().hex[:8]}"

        now = time.time()
        record = ProfileRecord(
            profile_id=profile_id,
            driver_key=entry.driver_key,
            label=clean_label,
            created_at=now,
            updated_at=now,
            values=merged,
        )
        profile_path = self._profile_file_path(entry.driver_key, profile_id)
        _atomic_write_json(profile_path, record, perms=0o600)

        inst_id = format_instance_id(entry.driver_key, profile_id)
        pol = deepcopy(self.get_policy())
        pol.instances[inst_id] = (
            initial_policy
            if initial_policy is not None
            else InstancePolicy(enabled=False, priority=entry.default_priority, weight=entry.default_weight)
        )
        try:
            self.save_policy(pol)
        except Exception:
            if profile_path.exists():
                profile_path.unlink(missing_ok=True)
            raise
        bucket[profile_id] = record
        return record

    def update_instance_config(
        self,
        entry: MediaHostDriverEntry,
        profile_id: str,
        *,
        incoming_values: Mapping[str, object],
        label: str | None = None,
    ) -> dict[str, HostConfigScalar]:
        """两阶段原子更新：先全量校验构建待写入快照，单次落盘失败自动回滚内存态。"""
        if profile_id == DEFAULT_PROFILE_ID:
            source = entry.default_config_source
            if source is None:
                raise ValueError(f"图床源 {entry.driver_key} 的默认实例没有可编辑配置")
            pairs = dict(self._default_schema_key_pairs(entry))
            orig_allowed = set(pairs.values())
            pending_default: list[tuple[str, HostConfigScalar, HostConfigScalar]] = []
            for raw_key, raw_val in incoming_values.items():
                if raw_key in pairs:
                    orig_key = pairs[raw_key]
                elif raw_key in orig_allowed:
                    orig_key = raw_key
                else:
                    raise ValueError(f"字段 {raw_key!r} 不在该图床配置白名单内")
                if orig_key not in source.config:
                    raise ValueError(f"配置项 {orig_key!r} 不存在")
                field_def = source.config[orig_key]
                if isinstance(field_def, (GsDivider, GsButtonConfig)):
                    continue
                prev_val = _extract_scalar(field_def)
                coerced = _coerce_for_schema(orig_key, field_def, raw_val, prev_val)
                if not isinstance(coerced, (str, list, bool, int, float)):
                    raise ValueError(f"配置项 {orig_key!r} 值类型不受支持")
                pending_default.append((orig_key, coerced, prev_val))
            if pending_default:
                for orig_key, final_val, _ in pending_default:
                    _assign_gsc_scalar(source.config[orig_key], final_val)
                try:
                    source.write_config()
                except Exception:
                    for orig_key, _, prev_val in pending_default:
                        _assign_gsc_scalar(source.config[orig_key], prev_val)
                    raise
            self._bump()
            return self.resolve_instance_values(entry, DEFAULT_PROFILE_ID)

        rec = self.get_profile(entry.driver_key, profile_id)
        if rec is None:
            raise ValueError(f"账户实例 {entry.driver_key}#{profile_id} 不存在")
        next_label = rec.label
        if label is not None:
            next_label = label.strip()
            if not next_label:
                raise ValueError("账户名称不能为空")

        next_values = dict(rec.values)
        for raw_key, raw_val in incoming_values.items():
            if raw_key not in entry.config_schema:
                raise ValueError(f"字段 {raw_key!r} 不在该图床配置模板内")
            field_def = entry.config_schema[raw_key]
            if isinstance(field_def, (GsDivider, GsButtonConfig)):
                continue
            old_val = next_values[raw_key] if raw_key in next_values else _extract_scalar(field_def)
            next_values[raw_key] = _coerce_for_schema(raw_key, field_def, raw_val, old_val)

        updated = ProfileRecord(
            profile_id=rec.profile_id,
            driver_key=rec.driver_key,
            label=next_label,
            created_at=rec.created_at,
            updated_at=time.time(),
            values=next_values,
        )
        _atomic_write_json(self._profile_file_path(entry.driver_key, profile_id), updated, perms=0o600)
        self._profiles_cache[entry.driver_key][profile_id] = updated
        self._bump()
        return self.resolve_instance_values(entry, profile_id)

    def delete_profile(self, entry: MediaHostDriverEntry | None, instance_id: str, profile_id: str) -> bool:
        if entry is not None and profile_id == DEFAULT_PROFILE_ID:
            raise ValueError("在线图床源的默认实例不可删除，请改为禁用")
        removed = False
        plugin_name, driver_name, parsed_pid = parse_instance_id(instance_id)
        driver_key = f"{plugin_name}/{driver_name}"
        if parsed_pid != DEFAULT_PROFILE_ID:
            if (
                driver_key in self._profiles_cache
                and self._profiles_cache[driver_key].pop(parsed_pid, None) is not None
            ):
                removed = True
            fp = self._profile_file_path(driver_key, parsed_pid)
            if fp.exists():
                fp.unlink()
                removed = True
        pol = deepcopy(self.get_policy())
        if instance_id in pol.instances:
            pol.instances.pop(instance_id, None)
            self.save_policy(pol)
            removed = True
        elif removed:
            self._bump()
        return removed

    def sync_legacy_pic_uploader(self, uploader: str) -> None:
        low = uploader.strip().lower()
        if low not in LEGACY_BUILTIN_ALIASES:
            return
        target = format_instance_id(LEGACY_BUILTIN_ALIASES[low], DEFAULT_PROFILE_ID)
        pol = deepcopy(self.get_policy())
        for dk in LEGACY_BUILTIN_ALIASES.values():
            iid = format_instance_id(dk, DEFAULT_PROFILE_ID)
            if iid in pol.instances:
                pol.instances[iid].enabled = iid == target
        pol.instances[target] = InstancePolicy(
            enabled=True,
            priority=pol.instances[target].priority if target in pol.instances else 10,
            weight=pol.instances[target].weight if target in pol.instances else 50,
            auto_delete=pol.instances[target].auto_delete if target in pol.instances else True,
        )
        self.save_policy(pol)
