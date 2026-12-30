import sys
import json
import datetime
from abc import ABC
from copy import deepcopy
from typing import TYPE_CHECKING, Any, Dict, List, Union
from pathlib import Path

from msgspec import ValidationError, json as msgjson, to_builtins
from boltons.fileutils import atomic_save

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.data_store import RES, CONFIGS_PATH

from .models import (
    GSC,
    GSCData,
    GsDivider,
    ButtonState,
    GsIntConfig,
    GsStrConfig,
    GsBoolConfig,
    GsDateConfig,
    GsDictConfig,
    GsColorConfig,
    GsFloatConfig,
    GsTimeRConfig,
    GsButtonConfig,
    GsListStrConfig,
    GsTimeRangeConfig,
    GsRepeatGroupConfig,
)
from .sp_config import SP_CONIFG
from .log_config import LOG_CONFIG
from .backup_config import BACKUP_CONFIG
from .status_config import STATUS_CONIFG
from .config_default import CONIFG_DEFAULT
from .pic_gen_config import PIC_GEN_CONIFG
from .database_config import DATABASE_CONIFG
from .send_pic_config import SEND_PIC_CONIFG
from .dashboard_config import DASHBOARD_CONFIG
from .pic_server_config import PIC_UPLOAD_CONIFG
from .message_cache_config import MESSAGE_CACHE_CONIFG
from .buttons_and_markdown_config import BM_CONIFG_DEFAULT

_MIRRORED_AI_CONFIG_KEYS = frozenset(
    {
        ("GsCore AI AI配置", "enable"),
        ("GsCore AI WebFetch抓取配置", "proxy"),
    }
)


def _notify_worker_ai_state_if_needed(config_name: str, key: str) -> None:
    """AI 总开关或抓取代理在线修改时立即推送至运行中独立 Worker，不反向导入重模块。"""
    if (config_name, key) not in _MIRRORED_AI_CONFIG_KEYS:
        return
    if "gsuid_core.runtime_bridge.supervisor" not in sys.modules:
        return
    from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

    get_plugin_supervisor().schedule_ai_host_state_broadcast()


def reconcile_config(
    stored: Dict[str, GSC],
    default: Dict[str, GSC],
    *,
    config_name: str = "",
) -> Dict[str, GSC]:
    """把已存配置向默认模板对齐(递归)。非破坏: 缺项补默认、类型不符仅该项重置、
    孤儿键保留; GsRepeatGroupConfig 的每个 data 项再对 template 递归调和。"""
    result: Dict[str, GSC] = {}
    for key, dft in default.items():
        if key not in stored:
            result[key] = deepcopy(dft)
            continue
        cur = stored[key]
        if type(cur) is not type(dft):
            logger.warning(
                t(
                    "log.config.name_type_mismatch",
                    config_name=config_name,
                    key=key,
                    p0=type(cur).__name__,
                    p1=type(dft).__name__,
                )
            )
            result[key] = deepcopy(dft)
            continue
        # 同类型: 刷新代码侧元数据, 保留用户 data。整数下拉也跟代码走，否则改 options 后旧文件仍是旧档。
        if isinstance(cur, GsIntConfig) and isinstance(dft, GsIntConfig):
            cur.options = list(dft.options)
        elif isinstance(cur, (GsStrConfig, GsListStrConfig)) and isinstance(dft, (GsStrConfig, GsListStrConfig)):
            cur.options = dft.options
        cur.title = dft.title
        cur.desc = dft.desc
        # secret 字段并非所有类型都有 (GsDivider / GsColorConfig / GsButtonConfig 无)
        if not isinstance(cur, (GsDivider, GsColorConfig, GsButtonConfig)) and not isinstance(
            dft, (GsDivider, GsColorConfig, GsButtonConfig)
        ):
            cur.secret = dft.secret
        if isinstance(cur, GsButtonConfig) and isinstance(dft, GsButtonConfig):
            cur.endpoint = dft.endpoint
            cur.label = dft.label
            cur.level = dft.level
            cur.confirm = dft.confirm
            cur.status_fields = deepcopy(dft.status_fields)
            cur.show_progress = dft.show_progress
            cur.poll_ms = dft.poll_ms
        # 递归分支: 组模板由代码所有(覆盖), data 每项对 template 再调和
        if isinstance(cur, GsRepeatGroupConfig) and isinstance(dft, GsRepeatGroupConfig):
            cur.template = deepcopy(dft.template)
            cur.data = [reconcile_config(item, dft.template, config_name=config_name) for item in cur.data]
        result[key] = cur
    # 孤儿键(默认里没有)保留, 与旧行为一致, 不静默丢用户数据
    for key, val in stored.items():
        if key not in default:
            result[key] = val
    return result


def _rebuild_group_item(raw: Dict[str, Any], template: Dict[str, GSC]) -> Dict[str, GSC]:
    """用前端回传的值 raw(字段名->值) + template 重建一组 Dict[str, GSC]。
    嵌套 GsRepeatGroupConfig 递归重建; 其余叶子把值写进 .data。"""
    out: Dict[str, GSC] = {}
    for key, field in template.items():
        proto = deepcopy(field)
        if isinstance(proto, GsRepeatGroupConfig) and isinstance(field, GsRepeatGroupConfig):
            sub_raw = raw[key] if key in raw and isinstance(raw[key], list) else []
            proto.data = [_rebuild_group_item(r, field.template) for r in sub_raw if isinstance(r, dict)]
        elif not isinstance(proto, GsDivider) and key in raw:
            proto.data = raw[key]
        out[key] = proto
    return out


class StringConfig:
    def __new__(cls, *args, **kwargs):
        # 判断sv是否已经被初始化
        if len(args) >= 1:
            name = args[0]
        else:
            name = kwargs.get("config_name")

        if name is None:
            raise ValueError("Config.name is None!")

        if name in all_config_list:
            return all_config_list[name]
        else:
            _config = super().__new__(cls)
            all_config_list[name] = _config
            return _config

    def __init__(
        self,
        config_name: str,
        CONFIG_PATH: Union[Path, List[Path]],
        config_list: Dict[str, GSC],
    ) -> None:
        """
        初始化配置文件管理器。

        Args:
            config_name: 配置名称，用于标识配置项。
            CONFIG_PATH: 配置文件路径，可以是单个路径或路径列表。
                         当为列表时，将按照以下逻辑处理：
                         1. 首先检查列表中除最后一个路径外的其他路径是否存在配置文件
                         2. 如果在 [0:-1] 范围内的任何路径找到配置文件，
                            会将其安全迁移到最后一个路径（index=-1）所指向的位置
                         3. 最终加载和使用的配置文件始终是 index=-1 指向的路径
                         4. 迁移过程中，原有配置文件会被读取后写入新位置，然后删除
                         5. 如果目标路径已存在配置文件，则不会进行迁移操作
            config_list: 配置项的默认字典，用于初始化或校验配置。

        Example:
            # 单路径方式
            CONFIG_PATH = Path("config.json")

            # 多路径方式 - 会从 path1 迁移到最终路径
            CONFIG_PATH = [Path("old_config.json"), Path("new_config.json")]
        """
        self.config_list = config_list
        self.config_default = config_list
        self.config_name = config_name
        self.CONFIG_PATH: Path = None  # type: ignore

        if isinstance(CONFIG_PATH, list):
            # 按照 [0:-1] 的顺序查找是否存在配置文件
            for old_path in CONFIG_PATH[:-1]:
                if old_path.exists():
                    final_path = CONFIG_PATH[-1]
                    # 安全迁移：将找到的配置文件迁移到最终路径
                    self._migrate_config(old_path, final_path)
                    break
            # 最终配置文件路径始终为列表的最后一个元素
            CONFIG_PATH = CONFIG_PATH[-1]

        if not CONFIG_PATH.exists():
            with open(CONFIG_PATH, "wb") as file:
                file.write(msgjson.encode(config_list))

        self.CONFIG_PATH = CONFIG_PATH
        self.config: Dict[str, GSC] = {}  # type: ignore
        # 获取调用者的插件名
        self.plugin_name = self._get_caller_plugin_name()
        self.update_config()

    def _migrate_config(self, old_path: Path, new_path: Path) -> None:
        """
        安全地将配置文件从旧路径迁移到新路径。

        只有当新路径不存在配置文件时，才会进行迁移操作。
        迁移过程：读取旧配置 -> 写入新路径 -> 删除旧文件

        Args:
            old_path: 旧的配置文件路径。
            new_path: 新的配置文件路径。
        """
        # 如果新路径已存在配置文件，则不进行迁移
        if new_path.exists():
            logger.info(t("log.config.target_configuration_file_exists_skip", p0=self.config_name, old_path=old_path))
            return

        # 确保目标目录存在
        new_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            # 读取旧配置文件内容
            with open(old_path, "r", encoding="UTF-8") as f:
                content = f.read()

            # 写入新路径
            with open(new_path, "w", encoding="UTF-8") as f:
                f.write(content)

            # 删除旧文件
            old_path.unlink()

            logger.info(
                t(
                    "log.config.configuration_file_migrated_path",
                    p0=self.config_name,
                    old_path=old_path,
                    new_path=new_path,
                )
            )
        except Exception as e:
            logger.error(t("log.config.configuration_file_migration_fail", p0=self.config_name, e=e))

    def _get_caller_plugin_name(self):
        from gsuid_core.runtime_bridge.caller_resolve import resolve_caller_plugin_name

        return resolve_caller_plugin_name()

    def __len__(self):
        return len(self.config)

    def __iter__(self):
        return iter(self.config)

    def __getitem__(self, key) -> GSC:
        return self.config[key]

    def get_raw_config(self) -> Dict:
        return to_builtins(self.config)

    def sort_config(self):
        _config = {}

        for i in self.config_list:
            if i in self.config:
                _config[i] = self.config[i]

        for i in self.config:
            if i not in _config:
                _config[i] = self.config[i]

        self.config = _config

        self.write_config()

    def write_config(self):
        import time

        payload = msgjson.format(msgjson.encode(self.config), indent=4)
        last_err: OSError | None = None
        for attempt in range(5):
            try:
                with atomic_save(
                    str(self.CONFIG_PATH),
                    text_mode=False,
                    overwrite=True,
                    overwrite_part=True,
                    file_perms=0o644,
                ) as file:
                    if file:
                        file.write(payload)
                        return
                    logger.error(t("log.config.write_fail"))
                    return
            except OSError as e:
                last_err = e
                time.sleep(0.25 * (attempt + 1))
        if last_err is not None:
            raise last_err

    def repair_config(self):
        with open(self.CONFIG_PATH, "r", encoding="UTF-8") as f:
            logger.warning(t("log.config.configuration_file_format_changed", p0=self.config_name))
            # 打开self.CONFIG_PATH，用json加载
            temp_config: Dict[str, Any] = json.load(f)

            for key in self.config_list:
                defalut_dict = to_builtins(self.config_list[key])
                if key not in temp_config:
                    continue
                stored = temp_config[key]
                # 容错：已知配置项的值若不是 dict（如被外部模块误写成字符串），
                # 直接当作"格式异常"重置为默认值，避免后续 .keys() 抛 AttributeError。
                if not isinstance(stored, dict):
                    temp_config[key] = defalut_dict
                    continue
                # key 集合一致不代表值类型合法; 不实测一次 decode 会陷入
                # repair <-> decode 死循环 (RecursionError), 故非法条目直接重置。
                try:
                    msgjson.decode(msgjson.encode(stored), type=GSC)
                except ValidationError:
                    temp_config[key] = defalut_dict
                    continue
                if list(stored.keys()) == list(defalut_dict.keys()):
                    continue
                else:
                    temp_config[key] = defalut_dict

            # 旁路字段清理: 非 GSC 结构 (非 dict, 或 dict 但 decode 失败) 一律移除,
            # 保证 repair 后必为合法 Dict[str, GSC]; 合法历史 GSC 条目仍保留待迁移。
            foreign_keys = [k for k in temp_config if k not in self.config_list]
            for k in foreign_keys:
                v = temp_config[k]
                if isinstance(v, dict):
                    try:
                        msgjson.decode(msgjson.encode(v), type=GSC)
                        continue
                    except ValidationError:
                        pass
                logger.warning(
                    t(
                        "log.config.removed_bypass_field_conform",
                        p0=self.config_name,
                        k=k,
                        p1=type(v).__name__,
                    )
                )
                temp_config.pop(k)

        with open(self.CONFIG_PATH, "w", encoding="UTF-8") as f:
            json.dump(temp_config, f, indent=4, ensure_ascii=False)

    def update_config(self):
        # 最多修复一次后重试 decode; repair_config 已保证收敛, 失败兜底重置默认,
        # 杜绝 update_config <-> repair_config 无限递归 (RecursionError)。
        for attempt in range(2):
            # 打开config.json
            try:
                with open(self.CONFIG_PATH, "r", encoding="UTF-8") as f:
                    d = f.read()
            except UnicodeDecodeError:
                with open(self.CONFIG_PATH, "r") as f:
                    d = f.read()

            try:
                self.config: Dict[str, GSC] = msgjson.decode(
                    d,
                    type=Dict[str, GSC],
                )
                break
            except ValidationError:
                if attempt == 0:
                    self.repair_config()
                else:
                    logger.error(t("log.config.configuration_file_cannot_parsed", p0=self.config_name))
                    self.config = dict(self.config_list)

        # 逐键调和: 补默认 / 类型不符重置 / 刷新元数据; GsRepeatGroupConfig 递归(见函数)
        self.config = reconcile_config(self.config, self.config_list, config_name=self.config_name)

        """
        # 对默认值没有的值，直接删除
        delete_keys = []
        for key in self.config:
            if key not in self.config_list:
                delete_keys.append(key)
        for key in delete_keys:
            self.config.pop(key)
        """

        # 重新写回
        self.sort_config()

    def get_config(self, key: str, default_value: Any = None) -> Any:
        if key in self.config:
            return self.config[key]
        elif key in self.config_list:
            logger.info(t("log.config.configuration_item_key_exist_update", p0=self.config_name, key=key))
            self.update_config()
            return self.config[key]
        else:
            logger.warning(t("log.config.configuration_item_key_exist", p0=self.config_name, key=key))
            if default_value is None:
                return GsBoolConfig("缺省值", "获取错误的配置项", False)

            if isinstance(default_value, str):
                return GsStrConfig("缺省值", "获取错误的配置项", default_value)
            elif isinstance(default_value, bool):
                return GsBoolConfig("缺省值", "获取错误的配置项", default_value)
            elif isinstance(default_value, List):
                return GsListStrConfig("缺省值", "获取错误的配置项", default_value)
            elif isinstance(default_value, Dict):
                return GsDictConfig("缺省值", "获取错误的配置项", default_value)
            else:
                return GsBoolConfig("缺省值", "获取错误的配置项", False)

    def set_config(self, key: str, value: Union[str, List, bool, Dict, int, float]) -> bool:
        if key in self.config_list:
            item = self.config[key]
            temp = item.data
            # 按钮状态只由回调写入。表单保存把整包配置回传时，跳过这项，避免冲掉进度。
            if isinstance(item, GsButtonConfig):
                return True
            # 组配置: 前端回传 List[{字段->值}], 用 template 重建成 List[Dict[str, GSC]]。
            # 必须先于下方通用 list==list 分支, 否则会把裸值直接塞进 data 破坏结构。
            if isinstance(item, GsRepeatGroupConfig) and isinstance(value, list):
                item.data = [_rebuild_group_item(r, item.template) for r in value if isinstance(r, dict)]
                self.write_config()
                return True
            if type(value) == type(temp):  # noqa: E721
                # 设置值
                self.config[key].data = value  # type: ignore
                # 重新写回
                self.write_config()
                _notify_worker_ai_state_if_needed(self.config_name, key)
                return True
            elif isinstance(item, GsTimeRConfig) and isinstance(value, list):
                # GsTimeRConfig 接受 list 类型并转换为 tuple
                self.config[key].data = tuple(value)  # type: ignore
                self.write_config()
                return True
            elif isinstance(item, GsTimeRangeConfig) and isinstance(value, (list, tuple)) and len(value) == 2:
                # GsTimeRangeConfig 前端/命令传入嵌套 list, 落库需转换为嵌套 tuple
                start, end = value
                try:
                    item.data = ((int(start[0]), int(start[1])), (int(end[0]), int(end[1])))
                except (ValueError, TypeError, IndexError):
                    logger.warning(
                        t(
                            "log.config.invalid_time_range_format",
                            p0=self.config_name,
                            key=key,
                            value=value,
                        )
                    )
                    return False
                self.write_config()
                return True
            elif isinstance(item, GsFloatConfig) and isinstance(value, int) and not isinstance(value, bool):
                # 前端可能以整数 JSON (如 10, 而非 10.0) 传入浮点配置, 归一化为 float
                item.data = float(value)
                self.write_config()
                return True
            elif isinstance(item, GsDateConfig) and isinstance(value, str):
                # GsDateConfig 前端/命令传入 ISO 日期字符串, 落库需转换为 datetime.date
                try:
                    item.data = datetime.date.fromisoformat(value)
                except ValueError:
                    logger.warning(
                        t(
                            "log.config.invalid_date_format_value",
                            p0=self.config_name,
                            key=key,
                            value=value,
                        )
                    )
                    return False
                self.write_config()
                return True
            else:
                logger.warning(t("log.config.incorrect_write_type_configuration", p0=self.config_name, key=key))
                return False
        else:
            return False

    def set_button_state(self, key: str, state: ButtonState) -> bool:
        """写入按钮回调的进度和结果，并落盘。"""
        if key not in self.config:
            return False
        item = self.config[key]
        if not isinstance(item, GsButtonConfig):
            return False
        item.data = state
        self.write_config()
        return True

    def migrate_from(self, old_configs: Union["StringConfig", List["StringConfig"]]):
        """
        自动从旧配置实例中吸取同名键的数据（仅迁移用户设定的 data 值，保留新配置的 title/desc）。
        完成后自动从旧文件中清理该键。
        """
        if not isinstance(old_configs, list):
            old_configs = [old_configs]

        changed = False

        for old_config in old_configs:
            old_changed = False

            # 遍历当前新配置合法的所有键
            for key in self.config_list:
                # 如果旧配置里有这个键
                if key in old_config.config:
                    # 仅转移最核心的 data 用户数据，这样就不会覆盖新配置的文本描述
                    self.config[key].data = old_config.config[key].data  # type: ignore
                    changed = True

                    # 既然转移成功了，就从旧配置里物理删除它
                    old_config.config.pop(key)
                    old_changed = True
                    logger.info(
                        t(
                            "log.config.config_migration_moved_configuration_item",
                            key=key,
                            p0=old_config.config_name,
                            p1=self.config_name,
                        )
                    )

            # 如果旧配置被掏空了某些键，保存旧配置
            if old_changed:
                old_config.sort_config()

        # 如果新配置吸收了数据，保存新配置
        if changed:
            self.sort_config()


all_config_list: Dict[str, StringConfig] = {}


def unregister_configs_of_plugin(plugin_name: str) -> int:
    """注销插件登记到 all_config_list 的配置实例（不删除磁盘文件，重载后自动重读）。"""
    target = plugin_name.strip().lower()
    if not target:
        return 0
    matched = [
        cfg_key
        for cfg_key, cfg_obj in list(all_config_list.items())
        if isinstance(cfg_obj.plugin_name, str) and cfg_obj.plugin_name.strip().lower() == target
    ]
    for cfg_key in matched:
        all_config_list.pop(cfg_key, None)
    return len(matched)


core_plugins_config = StringConfig(
    "GsCore",
    [
        RES / "core_config.json",
        CONFIGS_PATH / "core_config.json",
    ],
    CONIFG_DEFAULT,
)

pic_upload_config = StringConfig(
    "GsCore图片上传",
    [
        RES / "pic_upload_config.json",
        CONFIGS_PATH / "pic_upload_config.json",
    ],
    PIC_UPLOAD_CONIFG,
)

send_pic_config = StringConfig(
    "GsCore发送图片",
    [
        RES / "send_pic_config.json",
        CONFIGS_PATH / "send_pic_config.json",
    ],
    SEND_PIC_CONIFG,
)

log_config = StringConfig(
    "GsCore日志配置",
    [
        RES / "log_config.json",
        CONFIGS_PATH / "log_config.json",
    ],
    LOG_CONFIG,
)

pic_gen_config = StringConfig(
    "GsCore图片生成",
    [
        RES / "pic_gen_config.json",
        CONFIGS_PATH / "pic_gen_config.json",
    ],
    PIC_GEN_CONIFG,
)

sp_config = StringConfig(
    "GsCore杂项配置",
    [
        RES / "sp_config.json",
        CONFIGS_PATH / "sp_config.json",
    ],
    SP_CONIFG,
)

database_config = StringConfig(
    "GsCore数据库配置",
    [
        RES / "database_config.json",
        CONFIGS_PATH / "database_config.json",
    ],
    DATABASE_CONIFG,
)

message_cache_config = StringConfig(
    "GsCore消息缓存",
    [
        RES / "message_cache_config.json",
        CONFIGS_PATH / "message_cache_config.json",
    ],
    MESSAGE_CACHE_CONIFG,
)

status_config = StringConfig(
    "GsCore状态配置",
    [
        RES / "status_config.json",
        CONFIGS_PATH / "status_config.json",
    ],
    STATUS_CONIFG,
)

backup_config = StringConfig(
    "GsCore备份配置",
    [
        RES / "backup_config.json",
        CONFIGS_PATH / "backup_config.json",
    ],
    BACKUP_CONFIG,
)

bm_config = StringConfig(
    "GsCore按钮和MD配置",
    CONFIGS_PATH / "bm_config.json",
    BM_CONIFG_DEFAULT,
)

dashboard_config = StringConfig(
    "GsCore数据看板配置",
    CONFIGS_PATH / "dashboard_config.json",
    DASHBOARD_CONFIG,
)


pic_upload_config.migrate_from(core_plugins_config)
bm_config.migrate_from([core_plugins_config, sp_config])
sp_config.migrate_from(core_plugins_config)

_legacy_pass_config: StringConfig | None = None


def _get_legacy_pass_config() -> StringConfig:
    global _legacy_pass_config
    if _legacy_pass_config is None:
        from .pass_config import PASS_CONIFG_DEFAULT

        _legacy_pass_config = StringConfig(
            "GsCore验证配置",
            CONFIGS_PATH / "pass_config.json",
            PASS_CONIFG_DEFAULT,
        )
        _legacy_pass_config.plugin_name = None
        _legacy_pass_config.migrate_from(core_plugins_config)
    return _legacy_pass_config


if TYPE_CHECKING:
    pass_config: StringConfig


def __getattr__(name: str) -> object:
    if name != "pass_config":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from gsuid_core.utils._mihoyo_compat import resolve_mihoyo_symbol

    return resolve_mihoyo_symbol(
        __name__,
        "pass_config",
        "core_mihoyo.api.pass_config",
        _get_legacy_pass_config,
    )


# ==================== ConfigSetManager 基类 ====================


class ConfigSetManager(ABC):
    """
    配置集管理器抽象基类

    使用 StringConfig 对象进行配置管理。

    Attributes:
        _base_path: 配置文件存储的基础路径
        _config_template: 配置项模板
        _cache: StringConfig 实例缓存
    """

    def __init__(
        self,
        base_path: Path,
        config_template: Dict[str, GSC],
        name_suffix: str = "",
    ):
        """
        初始化配置管理器

        Args:
            base_path: 配置文件存储的基础路径
            config_template: 配置项模板字典
            name_suffix: StringConfig 名称后缀，区分不同管理器实例
        """
        self._base_path = base_path
        self._config_template = config_template
        self._name_suffix = name_suffix
        self._cache: Dict[str, StringConfig] = {}
        from gsuid_core.runtime_bridge.caller_resolve import resolve_caller_plugin_name

        # 在管理器构造期锁定归属，防止内核 ConfigSetManager 被插件首次懒查时误归属插件
        self._owner_plugin: str | None = resolve_caller_plugin_name()

    def _get_config_path(self, config_name: str) -> Path:
        """
        获取配置文件的完整路径

        默认实现：直接用 base_path 拼接 config_name（扁平结构）

        子类如需特殊结构（如 persona 的目录结构），可覆盖此方法

        Args:
            config_name: 配置名（不含扩展名）

        Returns:
            配置文件路径
        """
        return self._base_path / f"{config_name}.json"

    def _list_configs(self) -> List[str]:
        """
        列出所有配置文件

        Returns:
            配置名列表
        """
        if not self._base_path.exists():
            return []

        configs = []
        for file in self._base_path.iterdir():
            if file.is_file() and file.suffix == ".json":
                configs.append(file.stem)
        return sorted(configs)

    def _create_string_config(self, config_name: str) -> StringConfig:
        """
        创建 StringConfig 实例

        Args:
            config_name: 配置名

        Returns:
            StringConfig 实例
        """
        config_path = self._get_config_path(config_name)
        # 确保父目录存在
        config_path.parent.mkdir(parents=True, exist_ok=True)
        cfg = StringConfig(
            f"{self.__class__.__name__}{self._name_suffix}_{config_name}",
            config_path,
            self._config_template.copy(),
        )
        cfg.plugin_name = self._owner_plugin
        return cfg

    def get_config(self, config_name: str) -> StringConfig:
        """
        获取指定配置实例（带缓存）

        Args:
            config_name: 配置名

        Returns:
            StringConfig 实例
        """
        if config_name not in self._cache:
            self._cache[config_name] = self._create_string_config(config_name)
        return self._cache[config_name]

    def list_available(self) -> List[str]:
        """
        列出所有可用的配置名

        Returns:
            配置名列表
        """
        return self._list_configs()

    def get_all_configs(self) -> Dict[str, StringConfig]:
        """
        获取所有配置实例

        Returns:
            配置字典，key 为配置名，value 为 StringConfig 实例
        """
        result = {}
        for name in self.list_available():
            result[name] = self.get_config(name)
        return result

    def get_config_dict(self, config_name: str) -> Dict[str, GSCData]:
        """获取指定配置名的键值字典"""
        config = self.get_config(config_name)
        return {key: config.get_config(key).data for key in self._config_template}

    def exists(self, config_name: str) -> bool:
        """
        检查配置是否存在

        Args:
            config_name: 配置名

        Returns:
            是否存在
        """
        return self._get_config_path(config_name).exists()

    def copy(self, source_name: str, new_name: str) -> str | None:
        """
        把已有配置文件原样复制成新文件。

        必须直接拷贝磁盘上的 JSON，不能走 ``get_config``：后者在文件不存在时
        会写出一份空模板，密钥也会在读取接口里被打码。

        Returns:
            None 表示成功；否则是给调用方展示的错误文案。
        """
        source_name = (source_name or "").strip()
        new_name = (new_name or "").strip()
        if not new_name:
            return "名称不能为空"
        if "+" in new_name:
            return "配置文件名称不允许包含 '+' 字符"
        if not source_name or source_name == new_name:
            return "新名称与原配置相同"
        src = self._get_config_path(source_name)
        if not src.is_file():
            return f"配置文件 '{source_name}' 不存在"
        dst = self._get_config_path(new_name)
        if dst.exists():
            return f"配置文件 '{new_name}' 已存在"
        import shutil

        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        self._cache.pop(new_name, None)
        return None

    def create_default(self, config_name: str) -> bool:
        """
        创建默认配置

        Args:
            config_name: 配置名

        Returns:
            是否创建成功（如果已存在则返回 False）
        """
        if config_name in self.list_available():
            return False

        self.get_config(config_name)
        # 初始化默认配置会创建文件
        logger.info(t("log.config.config_name_create", config_name=config_name))
        return True

    def delete(self, config_name: str) -> bool:
        """
        删除配置

        Args:
            config_name: 配置名

        Returns:
            是否删除成功
        """
        config_path = self._get_config_path(config_name)
        if not config_path.exists():
            return False

        try:
            if config_path.is_dir():
                import shutil

                shutil.rmtree(config_path)
            else:
                config_path.unlink()

            if config_name in self._cache:
                del self._cache[config_name]
            logger.info(t("log.config.config_name_delete", config_name=config_name))
            return True
        except Exception as e:
            logger.error(t("log.config.config_name_delete_fail", config_name=config_name, e=e))
            return False

    def drop_cache(self, config_name: str) -> None:
        """丢弃单个配置的缓存实例，下次 get_config 时从磁盘重读。"""
        self._cache.pop(config_name, None)

    def clear_cache(self) -> None:
        """清除配置缓存"""
        self._cache.clear()
