"""AI 总开关统一门控与已加载模块检查（零重依赖叶子模块）。

所有可触发外部计费 / AI 推理的底层入口统一调用 ``require_ai_enabled()``，
非 AI 路径与关机/热重载钩子通过 ``is_ai_enabled()`` / ``is_module_loaded()``
避免在关闸状态下反向拉起 AI 重栈。
"""

from __future__ import annotations

import sys

from gsuid_core.i18n import t


class AIDisabledError(RuntimeError):
    """AI 总开关关闭时拒绝调用外部/计费 AI 能力的统一异常。"""

    def __init__(self, capability: str = "") -> None:
        self.capability = capability
        detail = (
            t("log.ai.gate_disabled_capability", capability=capability) if capability else t("log.ai.gate_disabled")
        )
        super().__init__(detail)


def is_ai_enabled() -> bool:
    """动态读取 AI 总开关，不缓存，兼容控制台热切换。"""
    from gsuid_core.ai_core.configs.ai_config import ai_config

    return bool(ai_config.get_config("enable").data)


def require_ai_enabled(capability: str) -> None:
    """外部/计费 AI 能力统一硬闸；关闭时抛 ``AIDisabledError``。"""
    if not is_ai_enabled():
        raise AIDisabledError(capability)


def is_module_loaded(module_name: str) -> bool:
    """判断模块是否已在当前进程加载，供关机/清理钩子避免反向导入。"""
    return module_name in sys.modules and sys.modules[module_name] is not None
