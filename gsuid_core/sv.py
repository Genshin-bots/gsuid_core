from __future__ import annotations

import os
import uuid
from copy import deepcopy
from typing import Dict, List, Tuple, Union, Literal, Callable, Optional, Sequence
from functools import wraps

from gsuid_core.bot import Bot
from gsuid_core.i18n import t
from gsuid_core.config import core_config, plugins_sample, plugin_config_store
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.trigger import Trigger, bump_registry_version
from gsuid_core.service_channels import HTTP_AGENT_WS_BOT_ID, MCP_SERVER_BOT_SELF_ID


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
            bot.release_waiters()

    return wrapper


def _is_worker_env_active() -> bool:
    from gsuid_core.runtime_bridge.caller_resolve import WORKER_PLUGIN_ENV_KEY

    return WORKER_PLUGIN_ENV_KEY in os.environ and bool(os.environ[WORKER_PLUGIN_ENV_KEY])


def _is_host_plugin_isolated(plugin_name: str) -> bool:
    if not plugin_name or _is_worker_env_active():
        return False
    from gsuid_core.ai_core.gate import is_module_loaded

    if not is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        return False
    from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

    return get_plugin_supervisor().is_plugin_isolated(plugin_name)


class Plugins:
    _skip_reinit_once: bool = False

    def __new__(cls, *args, **kwargs):
        # 判断sv是否已经被初始化
        if len(args) >= 1:
            name = args[0]
        else:
            name = kwargs["name"] if "name" in kwargs else None

        if name is None:
            raise ValueError("Plugins.name is None!")

        force_flag = bool(kwargs["force"]) if "force" in kwargs else False
        if name in SL.plugins and not force_flag:
            existing = SL.plugins[name]
            if _is_host_plugin_isolated(str(name)):
                existing._skip_reinit_once = True
            return existing
        else:
            _plugin = super().__new__(cls)
            _plugin._skip_reinit_once = False
            _plugin.__init__(*args, **kwargs)
            if not _is_host_plugin_isolated(str(name)) or force_flag:
                SL.plugins[name] = _plugin
            return _plugin

    def __hash__(self) -> int:
        return hash(self.name)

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
        runtime_mode: Literal["in_process", "isolated"] = "in_process",
        worker_max_memory_mb: int = 0,
        worker_auto_restart: bool = True,
        worker_concurrency: int = 16,
    ):
        if "_skip_reinit_once" in self.__dict__ and self.__dict__["_skip_reinit_once"]:
            self.__dict__["_skip_reinit_once"] = False
            return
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
        self.runtime_mode = runtime_mode
        self.worker_max_memory_mb = worker_max_memory_mb
        self.worker_auto_restart = worker_auto_restart
        self.worker_concurrency = worker_concurrency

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
    self_plugin_name: str = ""

    def __new__(cls, *args, **kwargs):
        # 判断sv是否已经被初始化
        if len(args) >= 1:
            name = args[0]
        else:
            name = kwargs["name"] if "name" in kwargs else None

        if name is None:
            raise ValueError("SV.name is None!")

        raw_pname = kwargs["plugin_name"] if "plugin_name" in kwargs else None
        if isinstance(raw_pname, str) and raw_pname.strip():
            caller_plugin = raw_pname.strip()
        else:
            from gsuid_core.runtime_bridge.caller_resolve import resolve_caller_plugin_name

            resolved_name = resolve_caller_plugin_name(fallback_file_stem=True)
            caller_plugin = resolved_name if resolved_name else "unknown"

        # Host Library-Only Guard：独立插件在宿主被 import 时绝不命中或改写 SL.lst
        if _is_host_plugin_isolated(caller_plugin):
            _sv = super().__new__(cls)
            _sv.__dict__["_isolated_caller_plugin"] = caller_plugin
            return _sv

        if name in SL.lst:
            _sv = SL.lst[name]
            if "aside" in kwargs and kwargs["aside"] is not None:
                _sv.aside = kwargs["aside"]
            return _sv
        return super().__new__(cls)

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
        *,
        plugin_name: Optional[str] = None,
        plugins: Optional[Plugins] = None,
    ):
        if not self.is_initialized:
            logger.trace(t("log.sv.name_module_initializing", name=name))
            # sv名称，重复的sv名称将被并入一个sv里
            self.name: str = name
            # sv内包含的触发器
            self.TL: Dict[str, Dict[str, Trigger]] = {}
            self.aside = aside
            isolated_owner = self.__dict__.pop("_isolated_caller_plugin", None)
            if isinstance(isolated_owner, str) and isolated_owner:
                self.self_plugin_name = isolated_owner
                self.plugins = (
                    SL.plugins[isolated_owner] if isolated_owner in SL.plugins else Plugins(name=isolated_owner)
                )
                self.priority = priority
                self.enabled = enabled
                self.pm = pm
                self.black_list = list(black_list)
                self.area = area
                self.white_list = list(white_list)
                self.is_initialized = True
                return

            if plugin_name and plugin_name.strip():
                self.self_plugin_name = plugins_name = plugin_name.strip()
            else:
                from gsuid_core.runtime_bridge.caller_resolve import resolve_caller_plugin_name

                resolved_name = resolve_caller_plugin_name(fallback_file_stem=True)
                self.self_plugin_name = plugins_name = resolved_name if resolved_name else "unknown"

            # 初始化
            if plugins is None and plugins_name not in config_plugins:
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
            elif plugins is None:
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
                    existing_p = SL.plugins[plugins_name]
                    config_plugins[plugins_name]["force_prefix"] = existing_p.force_prefix
                    config_plugins[plugins_name]["alias"] = existing_p.alias
                    for rt_key in (
                        "runtime_mode",
                        "worker_max_memory_mb",
                        "worker_auto_restart",
                        "worker_concurrency",
                    ):
                        if rt_key not in config_plugins[plugins_name] and rt_key in existing_p.__dict__:
                            config_plugins[plugins_name][rt_key] = existing_p.__dict__[rt_key]

                for sample_k, sample_v in plugins_sample.items():
                    if sample_k not in config_plugins[plugins_name]:
                        config_plugins[plugins_name][sample_k] = deepcopy(sample_v)
                if not config_plugins[plugins_name]["name"]:
                    config_plugins[plugins_name]["name"] = plugins_name
                if not isinstance(config_plugins[plugins_name]["sv"], dict):
                    config_plugins[plugins_name]["sv"] = {}

                plugins = Plugins(
                    **config_plugins[plugins_name],
                )

                plugin_config_store.mark_dirty(plugins_name)
            else:
                if plugins_name not in config_plugins:
                    data = {}
                    for i in plugins_sample:
                        if i in plugins.__dict__:
                            data[i] = deepcopy(plugins.__dict__[i])
                    config_plugins[plugins_name] = data
                    plugin_config_store.mark_dirty(plugins_name)
                else:
                    # 合并管理员在控制台持久化的配置，防止主进程 SDK 插件重启丢失改写
                    saved_cfg = config_plugins[plugins_name]
                    for attr_name in (
                        "pm",
                        "priority",
                        "enabled",
                        "area",
                        "black_list",
                        "white_list",
                        "bot_white_list",
                        "bot_black_list",
                        "prefix",
                        "disable_force_prefix",
                        "allow_empty_prefix",
                        "runtime_mode",
                        "worker_max_memory_mb",
                        "worker_auto_restart",
                        "worker_concurrency",
                    ):
                        if attr_name in saved_cfg:
                            val = saved_cfg[attr_name]
                            if attr_name == "prefix" and isinstance(val, str):
                                val = [val] if val else []
                            plugins.__dict__[attr_name] = deepcopy(val)
                    saved_cfg["force_prefix"] = list(plugins.force_prefix)
                    saved_cfg["alias"] = list(plugins.alias)
                    if "sv" not in saved_cfg or not isinstance(saved_cfg["sv"], dict):
                        saved_cfg["sv"] = {}
                        plugin_config_store.mark_dirty(plugins_name)

            # SV指向唯一Plugins实例
            self.plugins = plugins

            # 判断sv是否已持久化
            if "sv" not in config_plugins[plugins_name] or not isinstance(config_plugins[plugins_name]["sv"], dict):
                config_plugins[plugins_name]["sv"] = {}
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

            # 初始化全部完成后再原子写入全局注册表，避免异常残留缺属性的半成品 SV
            if plugins_name not in SL.plugins:
                SL.plugins[plugins_name] = plugins
            if plugins not in SL.detail_lst:
                SL.detail_lst[plugins] = [self]
            elif self not in SL.detail_lst[plugins]:
                SL.detail_lst[plugins].append(self)
            SL.lst[name] = self
            self.is_initialized = True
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
        prefix: Union[bool, str] = True,
        to_ai: str = "",
        covers: list[str] | None = None,
        aliases: list[str] | None = None,
        aside: bool | None = None,
        timeout: float | None = 60.0,
        background: bool = False,
        background_grace: float = 5.0,
    ):
        def deco(func: Callable) -> Callable:
            in_worker = _is_worker_env_active()
            if in_worker:
                from gsuid_core.runtime_bridge.worker_shim import is_catalog_capture_suppressed

                if is_catalog_capture_suppressed():
                    return func
            elif _is_host_plugin_isolated(self.self_plugin_name):
                # Host Library-Only Guard：独立进程插件被宿主其他插件 import 时跳过宿主重复注册
                return func

            if isinstance(keyword, str):
                keyword_list = (keyword,)
            else:
                keyword_list = keyword

            if isinstance(prefix, str):
                _pp = [prefix]
                use_prefix_list = bool(type not in _PREFIXLESS_TYPES)
            else:
                _pp = deepcopy(self.plugins.prefix)
                if "" in _pp:
                    _pp.remove("")

                if not self.plugins.disable_force_prefix:
                    for _i in self.plugins.force_prefix:
                        _pp.append(_i)

                if self.plugins.allow_empty_prefix:
                    _pp.append("")

                _pp = list(dict.fromkeys(_pp))
                use_prefix_list = bool(prefix and _pp and type not in _PREFIXLESS_TYPES)

            attached_worker_meta = False
            worker_meta: dict[str, object] | None = (
                {
                    "to_ai_doc": to_ai.strip(),
                    "covers": list(covers or []),
                    "aliases": list(aliases or []),
                    "keywords": list(keyword_list),
                    "timeout": timeout,
                    "background": background,
                    "background_grace": background_grace,
                }
                if (in_worker and to_ai.strip())
                else None
            )

            for _k in keyword_list:
                if _k not in self.TL:
                    if type not in self.TL:
                        self.TL[type] = {}

                    if use_prefix_list:
                        for _p in _pp:
                            _pk = _p + _k
                            trig = Trigger(
                                type,
                                _k,
                                func if in_worker else modify_func(func),
                                _p,
                                block,
                                to_me,
                                aside=aside,
                                sv=self,
                            )
                            if worker_meta is not None and not attached_worker_meta:
                                trig.worker_to_ai_meta = worker_meta
                                attached_worker_meta = True
                            self.TL[type][_pk] = trig
                            logger.trace(t("log.sv.type_trigger_pk_load", type=type, _pk=_pk))
                    else:
                        trig = Trigger(
                            type,
                            _k,
                            func if in_worker else modify_func(func),
                            "",
                            block,
                            to_me,
                            aside=aside,
                            sv=self,
                        )
                        if worker_meta is not None and not attached_worker_meta:
                            trig.worker_to_ai_meta = worker_meta
                            attached_worker_meta = True
                        self.TL[type][_k] = trig
                        logger.trace(t("log.sv.type_trigger_k_load", type=type, _k=_k))

                    # 触发器集合变了，候选索引下次访问时据此重建
                    bump_registry_version()

            if in_worker:
                return func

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

        :param event_name: 事件名（不含 "meta-" 前缀）。标准事件仅五种：
            "user_join_group" / "user_exit_group" / "group_ban" / "group_recall" / "poke"
            （其他事件不做适配）；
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


def _non_empty_id_list(raw: Sequence[object]) -> List[str]:
    return [str(item) for item in raw if item is not None and str(item)]


def _is_service_event(event: Event) -> bool:
    return event.WS_BOT_ID == HTTP_AGENT_WS_BOT_ID or (
        not event.WS_BOT_ID and event.bot_self_id == MCP_SERVER_BOT_SELF_ID
    )


def _check_acl(
    enabled: bool,
    pm: int,
    black_list: Sequence[object],
    white_list: Sequence[object],
    area: str,
    event: Event,
    eff_pm: int,
    *,
    area_bypass: bool = False,
    service_event: bool = False,
) -> bool:
    if not enabled or eff_pm > pm:
        return False
    uid = str(event.user_id) if event.user_id is not None else ""
    gid = str(event.group_id) if event.group_id is not None else ""
    black = _non_empty_id_list(black_list)
    if (gid and gid in black) or (uid and uid in black):
        return False
    if not (
        area_bypass
        or service_event
        or area == "ALL"
        or (event.user_type == "group" and area == "GROUP")
        or (event.user_type == "direct" and area == "DIRECT")
    ):
        return False
    if service_event:
        return True
    white = _non_empty_id_list(white_list)
    return not white or bool((gid and gid in white) or (uid and uid in white))


def find_plugin_by_name(plugin_name: str) -> Optional[Plugins]:
    """按目录名、插件名或别名查找已注册的 Plugins 对象。"""
    target = (plugin_name or "").strip()
    if not target:
        return None
    if target in SL.plugins:
        return SL.plugins[target]
    folded = target.casefold()
    for key, plugin in SL.plugins.items():
        if key.casefold() == folded or plugin.name.casefold() == folded:
            return plugin
    return next(
        (p for p in SL.plugins.values() if any(str(a).casefold() == folded for a in (p.alias or ()))),
        None,
    )


def is_plugin_authorized(
    plugin: Plugins,
    event: Event,
    user_pm: Optional[int] = None,
    *,
    service_exempt: bool = False,
) -> bool:
    """校验单个 Plugins 对象在当前会话下是否可用（启停 / pm / 黑白名单 / Bot 名单 / area）。"""
    eff_pm = event.user_pm if user_pm is None else user_pm
    service = service_exempt and _is_service_event(event)
    if not _check_acl(
        plugin.enabled,
        plugin.pm,
        plugin.black_list,
        plugin.white_list,
        plugin.area,
        event,
        eff_pm,
        area_bypass=plugin.area == "SV",
        service_event=service,
    ):
        return False
    if service:
        return True
    bot_self_id = str(event.bot_self_id) if event.bot_self_id is not None else ""
    bot_black = _non_empty_id_list(plugin.bot_black_list)
    if bot_black and bot_self_id in bot_black:
        return False
    bot_white = _non_empty_id_list(plugin.bot_white_list)
    return not bot_white or bot_self_id in bot_white


def is_sv_authorized(
    sv: SV,
    event: Event,
    user_pm: Optional[int] = None,
    *,
    service_exempt: bool = False,
) -> bool:
    """级联校验 Plugins 与 SV 在当前会话下是否可用（命令 / meta / 帮助 / AI 共用单源真值）。"""
    eff_pm = event.user_pm if user_pm is None else user_pm
    service = service_exempt and _is_service_event(event)
    plugin = sv.plugins if "plugins" in sv.__dict__ else None
    if plugin is not None and not is_plugin_authorized(plugin, event, eff_pm, service_exempt=service_exempt):
        return False
    plugin_area = plugin.area if plugin is not None else "SV"
    return _check_acl(
        sv.enabled,
        sv.pm,
        sv.black_list,
        sv.white_list,
        sv.area,
        event,
        eff_pm,
        area_bypass=plugin_area == "ALL",
        service_event=service,
    )


def is_plugin_available_for_event(
    plugin: Plugins,
    event: Event,
    user_pm: Optional[int] = None,
    *,
    require_any_sv: bool = False,
    service_exempt: bool = False,
) -> bool:
    """校验插件在当前会话下是否可用；require_any_sv=True 且存在 SV 时要求至少一个 SV 可用。"""
    eff_pm = event.user_pm if user_pm is None else user_pm
    if not is_plugin_authorized(plugin, event, eff_pm, service_exempt=service_exempt):
        return False
    if not require_any_sv or plugin not in SL.detail_lst or not SL.detail_lst[plugin]:
        return True
    return any(is_sv_authorized(sv, event, eff_pm, service_exempt=service_exempt) for sv in SL.detail_lst[plugin])


_UNSCOPED_PLUGIN_NAMES = frozenset({"", "core", "unknown", "ephemeral"})


def is_plugin_name_authorized(
    plugin_name: str,
    event: Optional[Event],
    user_pm: Optional[int] = None,
    *,
    require_any_sv: bool = False,
) -> bool:
    """按插件名校验当前会话授权；非插件归属或无 Plugins 配置对象时放行。"""
    cleaned = (plugin_name or "").strip()
    if event is None or cleaned in _UNSCOPED_PLUGIN_NAMES:
        return True
    eff_pm = event.user_pm if user_pm is None else user_pm
    if event.WS_BOT_ID and not _is_service_event(event):
        # 定时任务重建事件默认 pm=6；按 masters/superusers 还原身份上限，不反写事件。
        uid = str(event.user_id)
        masters = core_config.get_config("masters")
        superusers = core_config.get_config("superusers")
        if uid in {str(item) for item in masters}:
            eff_pm = min(eff_pm, 0)
        elif uid in {str(item) for item in superusers}:
            eff_pm = min(eff_pm, 1)
    plugin = find_plugin_by_name(cleaned)
    return plugin is None or is_plugin_available_for_event(
        plugin,
        event,
        eff_pm,
        require_any_sv=require_any_sv,
        service_exempt=True,
    )
