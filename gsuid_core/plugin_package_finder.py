"""嵌套插件中间包的 import 兜底。

框架用 ``spec_from_file_location`` 直接导入插件子模块，``plugins`` /
``plugins.<目录>`` 这类中间包不会进入 ``sys.modules``；插件内部的
``from ..xxx`` 需要它们，一旦无法从 ``sys.path`` 解析就会报
``No module named 'plugins.<目录>'``。这里按磁盘目录补出这些包。
"""

from __future__ import annotations

import sys
import importlib.abc
import importlib.util
import importlib.machinery
from types import ModuleType
from pathlib import Path
from collections.abc import Mapping, Sequence

_ROOTS: dict[str, Path] = {}


def _package_spec(fullname: str, directory: Path) -> importlib.machinery.ModuleSpec | None:
    """按目录给出包 spec：有 ``__init__.py`` 走真实包，否则按命名空间包。"""
    if not directory.is_dir():
        return None
    init_path = directory / "__init__.py"
    if init_path.is_file():
        return importlib.util.spec_from_file_location(
            fullname,
            init_path,
            submodule_search_locations=[str(directory)],
        )
    # 与 FileFinder 一致：同名 .py 优先于无 __init__.py 的目录
    if (directory.parent / f"{directory.name}.py").is_file():
        return None
    spec = importlib.machinery.ModuleSpec(fullname, None, is_package=True)
    spec.submodule_search_locations = [str(directory)]
    return spec


class _PluginPackageFinder(importlib.abc.MetaPathFinder):
    """把 ``<root>.<目录>[.<目录>...]`` 映射到插件根目录下的同名路径。

    正常路径解析优先：只有 ``sys.path`` / 父包 ``__path__`` 找不到该包时
    才按插件根目录兜底，避免遮蔽已有的同名包。
    """

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None = None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        del target
        head, _dot, tail = fullname.partition(".")
        root = _ROOTS.get(head)
        if root is None:
            return None
        if importlib.machinery.PathFinder.find_spec(fullname, path) is not None:
            return None
        if not tail:
            return _package_spec(fullname, root)
        parts = tail.split(".")
        if any(not part or "/" in part or "\\" in part for part in parts):
            return None
        return _package_spec(fullname, root.joinpath(*parts))


_FINDER = _PluginPackageFinder()


def install_plugin_package_finder(roots: Mapping[str, Path]) -> None:
    """登记插件根目录并安装查找器（幂等）。"""
    for name, root in roots.items():
        _ROOTS[name] = Path(root)
    if _FINDER not in sys.meta_path:
        sys.meta_path.insert(0, _FINDER)
