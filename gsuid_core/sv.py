from __future__ import annotations

import uuid
import traceback
from copy import deepcopy
from typing import Dict, List, Tuple, Union, Literal, Callable, Optional
from pathlib import Path
from functools import wraps

from gsuid_core.bot import Bot
from gsuid_core.i18n import t
from gsuid_core.config import core_config, plugins_sample, plugin_config_store
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.trigger import Trigger, bump_registry_version


class SVList:
    def __init__(self):
        self.lst: Dict[str, SV] = {}
        self.plugins: Dict[str, Plugins] = {}
        self.detail_lst: Dict[Plugins, List[SV]] = {}

    @property
    def get_lst(self):
        return self.lst


SL = SVList()
config_sv = core_config.get_config("sv")
config_plugins = plugin_config_store.get_all()

# _check_file/_check_meta/_check_message 匹配时不读 prefix，
# 前缀展开只会产生 N 份等价副本，导致一次事件执行 N 次
_PREFIXLESS_TYPES = frozenset({"file", "meta", "message"})


def modify_func(func):
    @wraps(func)
    async def wrapper(bot: Bot, event: Event):
        try:
            result = await func(bot, event)
            return result
        except Exception as e:
            logger.error(t("log.sv.error_occurred_executing", p0=event.command))
            logger.exception(e)
        finally:
            instancess = Bot.get_instances()
            mutiply_instances = Bot.get_mutiply_instances()
            mutiply_map = Bot.get_mutiply_map()
            if bot.session_id in instancess and instancess[bot.session_id] is bot:
                instancess.pop(bot.session_id)
            if bot.session_id in mutiply_instances and bot.mutiply_tag and mutiply_instances[bot.session_id] is bot:
                mutiply_instances.pop(bot.session_id)
                mutiply_map.pop(bot.temp_gid)

    return wrapper


class Plugins:
    def __new__(cls, *args, **kwargs):
        # 判断sv是否已经被初始化
        if len(args) >= 1:
            name = args[0]
        else:
            name = kwargs.get("name")

        if name is None:
            raise ValueError("Plugins.name is None!")

        if name in SL.plugins and not kwargs.get("force"):
            return SL.plugins[name]
        else:
            _plugin = super().__new__(cls)
            _plugin.__init__(*args, **kwargs)
            SL.plugins[name] = _plugin
            return _plugin

    def __hash__(self) -> int:
        return hash(f"{self.name}{self.priority}{self.pm}{self.area}")

    def __eq__(self, other):
        if isinstance(other, Plugins):
            return (self.name, self.pm, self.priority) == (
                other.name,
                other.pm,
                other.priority,
            )
        return False

    def __init__(
        self,
        name: str = "",
        pm: int = 6,
        priority: int = 5,
        enabled: bool = True,
        area: Literal["GROUP", "DIRECT", "ALL", "SV"] = "SV",
        black_list: List = [],
        white_list: List = [],
        bot_white_list: List = [],
        bot_black_list: List = [],
        sv: Dict = {},
        prefix: Union[List[str], str] = [],
        force_prefix: List[str] = [],
        disable_force_prefix: bool = False,
        allow_empty_prefix: Optional[bool] = None,
        force: bool = False,
        alias: List[str] = [],
    ):
        if isinstance(prefix, str):
            prefix = [prefix]
        if allow_empty_prefix is None:
            _pf = prefix + force_prefix
            if "" in _pf:
                _pf.remove("")
            if _pf:
                allow_empty_prefix = False
            else:
                allow_empty_prefix = True

        self.name = name
        self.priority = priority
        self.enabled = enabled
        self.pm = pm
        self.black_list = black_list
        self.area = area
        self.white_list = white_list
        self.bot_white_list = bot_white_list
        self.bot_black_list = bot_black_list
        self.sv = {}
        self.prefix = prefix
        self.allow_empty_prefix = allow_empty_prefix
        self.force_prefix = force_prefix
        self.disable_force_prefix = disable_force_prefix
        self.alias = alias

    def set(self, is_lazy: bool = True, **kwargs):
        plugin_config = config_plugins[self.name]
        for var in kwargs:
            setattr(self, var, kwargs[var])
            plugin_config[var] = kwargs[var]
        if is_lazy:
            plugin_config_store.mark_dirty(self.name)
        else:
            plugin_config_store.save(self.name)


class SV:
    is_initialized = False
    aside: bool | None = None

    def __new__(cls, *args, **kwargs):
        # 判断sv是否已经被初始化
        if len(args) >= 1:
            name = args[0]
        else:
            name = kwargs.get("name")

        if name is None:
            raise ValueError("SV.name is None!")

        if name in SL.lst:
            _sv = SL.lst[name]
            if "aside" in kwargs and kwargs["aside"] is not None:
                _sv.aside = kwargs["aside"]
            return _sv
        else:
            _sv = super().__new__(cls)
            SL.lst[name] = _sv
            return _sv

    def __init__(
        self,
        name: str = "",
        pm: int = 6,
        priority: int = 5,
        enabled: bool = True,
        area: Literal["GROUP", "DIRECT", "ALL"] = "ALL",
        black_list: List = [],
        white_list: List = [],
        aside: bool | None = None,
    ):
        if not self.is_initialized:
            logger.trace(t("log.sv.name_module_initializing", name=name))
            # sv名称，重复的sv名称将被并入一个sv里
            self.name: str = name
            # sv内包含的触发器
            self.TL: Dict[str, Dict[str, Trigger]] = {}
            self.aside = aside
            self.is_initialized = True
            stack = traceback.extract_stack()
            file = stack[-2].filename
            path = Path(file)
            parts = path.parts
            if "plugins" in parts:
                i = parts.index("plugins")
                self.self_plugin_name = plugins_name = parts[i + 1]
            elif "buildin_plugins" in parts:
                i = parts.index("buildin_plugins")
                self.self_plugin_name = plugins_name = parts[i + 1]
            else:
                self.self_plugin_name = plugins_name = parts[-1].removesuffix(".py")

            # 初始化
            plugins = None
            if plugins_name not in config_plugins:
                if plugins_name in SL.plugins:
                    plugins = SL.plugins[plugins_name]
                    data = {}
                    for i in plugins_sample:
                        if i in plugins.__dict__:
                            data[i] = plugins.__dict__[i]
                    config_plugins[plugins_name] = data

                if not plugins:
                    _plugins_config = deepcopy(plugins_sample)
                    _plugins_config["name"] = plugins_name
                    config_plugins[plugins_name] = _plugins_config
                    plugins = Plugins(**_plugins_config)

                plugin_config_store.mark_dirty(plugins_name)
            else:
                if "prefix" not in config_plugins[plugins_name]:
                    if plugins_name in SL.plugins:
                        config_plugins[plugins_name]["prefix"] = SL.plugins[plugins_name].prefix
                    else:
                        config_plugins[plugins_name]["prefix"] = []
                elif isinstance(config_plugins[plugins_name]["prefix"], str):
                    if config_plugins[plugins_name]["prefix"] != "":
                        config_plugins[plugins_name]["prefix"] = [config_plugins[plugins_name]["prefix"]]
                    else:
                        config_plugins[plugins_name]["prefix"] = []

                if "allow_empty_prefix" not in config_plugins[plugins_name]:
                    if plugins_name in SL.plugins:
                        config_plugins[plugins_name]["allow_empty_prefix"] = SL.plugins[plugins_name].allow_empty_prefix
                    else:
                        config_plugins[plugins_name]["allow_empty_prefix"] = None

                if "disable_force_prefix" not in config_plugins[plugins_name]:
                    config_plugins[plugins_name]["disable_force_prefix"] = False

                # 老配置没有这个字段，补上空名单（空 = 全部 Bot 都响应）
                if "bot_white_list" not in config_plugins[plugins_name]:
                    if plugins_name in SL.plugins:
                        config_plugins[plugins_name]["bot_white_list"] = SL.plugins[plugins_name].bot_white_list
                    else:
                        config_plugins[plugins_name]["bot_white_list"] = []

                # 空 = 不排除任何 Bot
                if "bot_black_list" not in config_plugins[plugins_name]:
                    if plugins_name in SL.plugins:
                        config_plugins[plugins_name]["bot_black_list"] = SL.plugins[plugins_name].bot_black_list
                    else:
                        config_plugins[plugins_name]["bot_black_list"] = []

                if plugins_name in SL.plugins:
                    config_plugins[plugins_name]["force_prefix"] = SL.plugins[plugins_name].force_prefix
                    config_plugins[plugins_name]["alias"] = SL.plugins[plugins_name].alias

                plugins = Plugins(
                    **config_plugins[plugins_name],
                )

                plugin_config_store.mark_dirty(plugins_name)

            # SV指向唯一Plugins实例
            self.plugins = plugins

            # 将plugins实例添加到SL.plugins
            if plugins_name not in SL.plugins:
                SL.plugins[plugins_name] = plugins

            if plugins not in SL.detail_lst:
                SL.detail_lst[plugins] = [self]
            else:
                SL.detail_lst[plugins].append(self)

            # 判断sv是否已持久化
            plugin_sv_config = config_plugins[plugins_name]["sv"]

            if name in config_sv:
                self.priority = config_sv[name]["priority"]
                self.enabled = config_sv[name]["enabled"]
                self.pm = config_sv[name]["pm"]
                self.black_list = config_sv[name]["black_list"]
                self.area = config_sv[name]["area"]
                self.white_list = config_sv[name]["white_list"]
                del config_sv[name]
                core_config.lazy_set_config("sv", config_sv)
            elif name in plugin_sv_config:
                self.priority = plugin_sv_config[name]["priority"]
                self.enabled = plugin_sv_config[name]["enabled"]
                self.pm = plugin_sv_config[name]["pm"]
                self.black_list = plugin_sv_config[name]["black_list"]
                self.area = plugin_sv_config[name]["area"]
                self.white_list = plugin_sv_config[name]["white_list"]
            else:
                # sv优先级
                self.priority = priority
                # sv是否开启
                self.enabled = enabled
                # 黑名单群
                self.black_list = black_list
                # 权限 0=master，1=superuser，2=群主，3=群管理员，6=普通用户
                self.pm = pm
                # 作用范围
                self.area = area
                self.white_list = white_list

            # 写入
            self.set(
                priority=self.priority,
                enabled=self.enabled,
                pm=self.pm,
                black_list=self.black_list,
                area=self.area,
                white_list=self.white_list,
            )

            if name == "测试开关":
                self.pm = 6
                self.enabled = False
        elif aside is not None:
            self.aside = aside

    def set(self, is_lazy: bool = True, **kwargs):
        plugin_sv_config = config_plugins[self.self_plugin_name]["sv"]
        if self.name not in plugin_sv_config:
            plugin_sv_config[self.name] = {}
        for var in kwargs:
            setattr(self, var, kwargs[var])
            plugin_sv_config[self.name][var] = kwargs[var]
        if is_lazy:
            plugin_config_store.mark_dirty(self.self_plugin_name)
        else:
            plugin_config_store.save(self.self_plugin_name)

    def enable(self):
        self.set(enabled=True)

    def disable(self):
        self.set(enabled=False)

    def _on(
        self,
        type: Literal[
            "prefix",
            "suffix",
            "keyword",
            "fullmatch",
            "command",
            "file",
            "regex",
            "message",
            "meta",
        ],
        keyword: Union[str, Tuple[str, ...]],
        block: bool = False,
        to_me: bool = False,
        prefix: bool = True,
        to_ai: str = "",
        covers: list[str] | None = None,
        aliases: list[str] | None = None,
        aside: bool | None = None,
        timeout: float | None = 60.0,
        background: bool = False,
        background_grace: float = 5.0,
    ):
        def deco(func: Callable) -> Callable:
            if isinstance(keyword, str):
                keyword_list = (keyword,)
            else:
                keyword_list = keyword

            _pp = deepcopy(self.plugins.prefix)
            if "" in _pp:
                _pp.remove("")

            if not self.plugins.disable_force_prefix:
                for _i in self.plugins.force_prefix:
                    _pp.append(_i)

            if self.plugins.allow_empty_prefix:
                _pp.append("")

            # 去重
            _pp = list(set(_pp))

            for _k in keyword_list:
                if _k not in self.TL:
                    if type not in self.TL:
                        self.TL[type] = {}

                    if prefix and _pp and type not in _PREFIXLESS_TYPES:
                        for _p in _pp:
                            _pk = _p + _k
                            self.TL[type][_pk] = Trigger(
                                type,
                                _k,
                                modify_func(func),
                                _p,
                                block,
                                to_me,
                                aside=aside,
                                sv=self,
                            )
                            logger.trace(t("log.sv.type_trigger_pk_load", type=type, _pk=_pk))
                    else:
                        self.TL[type][_k] = Trigger(
                            type,
                            _k,
                            modify_func(func),
                            "",
                            block,
                            to_me,
                            aside=aside,
                            sv=self,
                        )
                        logger.trace(t("log.sv.type_trigger_k_load", type=type, _k=_k))

                    # 触发器集合变了，候选索引下次访问时据此重建
                    bump_registry_version()

            # 声明 to_ai 时注册为 AI 工具；timeout/background 仅对 AI 工具生效
            if to_ai.strip():
                from gsuid_core.ai_core.configs.ai_config import ai_config

                if ai_config.get_config("enable").data:
                    from gsuid_core.ai_core.trigger_bridge import (
                        _register_trigger_as_ai_tool,
                    )

                    _register_trigger_as_ai_tool(
                        func=func,
                        keyword=keyword,
                        to_ai_doc=to_ai.strip(),
                        sv=self,
                        trigger_type=type,
                        covers=covers,
                        aliases=aliases,
                        timeout=timeout,
                        background=background,
                        background_grace=background_grace,
                    )
            elif background or timeout != 60.0 or background_grace != 5.0:
                logger.warning(t("log.sv.ai_opts_ignored_without_to_ai", keyword=keyword))

            @wraps(func)
            async def wrapper(bot: Bot, msg) -> Optional[Callable]:
                result = await func(bot, msg)
                return result

            return wrapper

        return deco

    def on_fullmatch(
        self,
        keyword: Union[str, Tuple[str, ...]],
        block: bool = False,
        to_me: bool = False,
        prefix: bool = True,
        to_ai: str = "",
        covers: list[str] | None = None,
        aliases: list[str] | None = None,
        aside: bool | None = None,
        timeout: float | None = 60.0,
        background: bool = False,
        background_grace: float = 5.0,
    ) -> Callable:
        return self._on(
            "fullmatch",
            keyword,
            block,
            to_me,
            prefix,
            to_ai=to_ai,
            covers=covers,
            aliases=aliases,
            aside=aside,
            timeout=timeout,
            background=background,
            background_grace=background_grace,
        )

    def on_prefix(
        self,
        keyword: Union[str, Tuple[str, ...]],
        block: bool = False,
        to_me: bool = False,
        prefix: bool = True,
        to_ai: str = "",
        covers: list[str] | None = None,
        aliases: list[str] | None = None,
        aside: bool | None = None,
        timeout: float | None = 60.0,
        background: bool = False,
        background_grace: float = 5.0,
    ) -> Callable:
        return self._on(
            "prefix",
            keyword,
            block,
            to_me,
            prefix,
            to_ai=to_ai,
            covers=covers,
            aliases=aliases,
            aside=aside,
            timeout=timeout,
            background=background,
            background_grace=background_grace,
        )

    def on_suffix(
        self,
        keyword: Union[str, Tuple[str, ...]],
        block: bool = False,
        to_me: bool = False,
        prefix: bool = True,
        to_ai: str = "",
        covers: list[str] | None = None,
        aliases: list[str] | None = None,
        aside: bool | None = None,
        timeout: float | None = 60.0,
        background: bool = False,
        background_grace: float = 5.0,
    ) -> Callable:
        return self._on(
            "suffix",
            keyword,
            block,
            to_me,
            prefix,
            to_ai=to_ai,
            covers=covers,
            aliases=aliases,
            aside=aside,
            timeout=timeout,
            background=background,
            background_grace=background_grace,
        )

    def on_keyword(
        self,
        keyword: Union[str, Tuple[str, ...]],
        block: bool = False,
        to_me: bool = False,
        prefix: bool = True,
        to_ai: str = "",
        covers: list[str] | None = None,
        aliases: list[str] | None = None,
        aside: bool | None = None,
        timeout: float | None = 60.0,
        background: bool = False,
        background_grace: float = 5.0,
    ) -> Callable:
        return self._on(
            "keyword",
            keyword,
            block,
            to_me,
            prefix,
            to_ai=to_ai,
            covers=covers,
            aliases=aliases,
            aside=aside,
            timeout=timeout,
            background=background,
            background_grace=background_grace,
        )

    def on_command(
        self,
        keyword: Union[str, Tuple[str, ...]],
        block: bool = False,
        to_me: bool = False,
        prefix: bool = True,
        to_ai: str = "",
        covers: list[str] | None = None,
        aliases: list[str] | None = None,
        aside: bool | None = None,
        timeout: float | None = 60.0,
        background: bool = False,
        background_grace: float = 5.0,
    ) -> Callable:
        return self._on(
            "command",
            keyword,
            block,
            to_me,
            prefix,
            to_ai=to_ai,
            covers=covers,
            aliases=aliases,
            aside=aside,
            timeout=timeout,
            background=background,
            background_grace=background_grace,
        )

    def on_file(
        self,
        file_type: str,
        block: bool = False,
        to_me: bool = False,
        prefix: bool = True,
        to_ai: str = "",
        covers: list[str] | None = None,
        aliases: list[str] | None = None,
        aside: bool | None = None,
        timeout: float | None = 60.0,
        background: bool = False,
        background_grace: float = 5.0,
    ) -> Callable:
        return self._on(
            "file",
            file_type,
            block,
            to_me,
            prefix,
            to_ai=to_ai,
            covers=covers,
            aliases=aliases,
            aside=aside,
            timeout=timeout,
            background=background,
            background_grace=background_grace,
        )

    def on_regex(
        self,
        keyword: Union[str, Tuple[str, ...]],
        block: bool = False,
        to_me: bool = False,
        prefix: bool = True,
        to_ai: str = "",
        covers: list[str] | None = None,
        aliases: list[str] | None = None,
        aside: bool | None = None,
        timeout: float | None = 60.0,
        background: bool = False,
        background_grace: float = 5.0,
    ) -> Callable:
        return self._on(
            "regex",
            keyword,
            block,
            to_me,
            prefix,
            to_ai=to_ai,
            covers=covers,
            aliases=aliases,
            aside=aside,
            timeout=timeout,
            background=background,
            background_grace=background_grace,
        )

    def on_message(
        self,
        unique_id: Optional[str] = None,
        block: bool = False,
        to_me: bool = False,
        prefix: bool = True,
        to_ai: str = "",
        covers: list[str] | None = None,
        aliases: list[str] | None = None,
        aside: bool | None = None,
        timeout: float | None = 60.0,
        background: bool = False,
        background_grace: float = 5.0,
    ) -> Callable:
        if unique_id is None:
            unique_id = str(uuid.uuid4())
        return self._on(
            "message",
            unique_id,
            block,
            to_me,
            prefix,
            to_ai=to_ai,
            covers=covers,
            aliases=aliases,
            aside=aside,
            timeout=timeout,
            background=background,
            background_grace=background_grace,
        )

    def on_meta(
        self,
        event_name: Union[str, Tuple[str, ...]],
        block: bool = False,
        aside: bool | None = None,
    ) -> Callable:
        """注册 Meta 事件触发器（进群/退群/戳一戳等平台通知类事件）。

        :param event_name: 事件名（不含 "meta-" 前缀）。标准事件仅三种：
            "user_join_group" / "user_exit_group" / "poke"（其他事件不做适配）；
            可传元组批量订阅多个事件，如 ("user_join_group", "user_exit_group")。
        :param block: 命中后是否阻断同事件的后续（低优先级）触发器。
        """
        # prefix=False：meta 事件名不参与命令前缀展开；to_me=False：meta 无 @ 语义
        return self._on("meta", event_name, block=block, to_me=False, prefix=False, aside=aside)


def get_plugin_prefixs(plugin_name: str) -> List[str]:
    plugin = SL.plugins.get(plugin_name)
    if plugin is None:
        raise ValueError(t("插件{plugin_name}不存在!", plugin_name=plugin_name))
    return plugin.prefix


def get_plugin_prefix(plugin_name: str) -> str:
    return get_plugin_prefixs(plugin_name)[0]


def get_plugin_force_prefixs(plugin_name: str) -> List[str]:
    plugin = SL.plugins.get(plugin_name)
    if plugin is None:
        raise ValueError(t("插件{plugin_name}不存在!", plugin_name=plugin_name))
    return plugin.force_prefix


def get_plugin_force_prefix(plugin_name: str) -> str:
    return get_plugin_force_prefixs(plugin_name)[0]


def get_plugin_available_prefix(plugin_name: str) -> str:
    plugin = SL.plugins.get(plugin_name)
    if plugin is None:
        raise ValueError(t("插件{plugin_name}不存在!", plugin_name=plugin_name))
    if not plugin.disable_force_prefix and plugin.force_prefix:
        return plugin.force_prefix[0]
    elif plugin.disable_force_prefix and plugin.prefix:
        return plugin.prefix[0]
    elif plugin.allow_empty_prefix:
        return ""
    else:
        return ""
