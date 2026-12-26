"""插件中间包 import 兜底：嵌套布局下 ``from ..`` 不再依赖顶层 plugins 包。"""

from __future__ import annotations

import sys
import importlib.util
from types import ModuleType
from pathlib import Path
from collections.abc import Iterator

import pytest


def _write(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _exec_module(module_name: str, filepath: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(module_name, filepath)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def plugin_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    from gsuid_core import plugin_package_finder as finder_mod

    plugins = tmp_path / "plugins"
    buildin = tmp_path / "buildin_plugins"
    plugins.mkdir()
    buildin.mkdir()

    saved = {name: mod for name, mod in sys.modules.items() if name == "plugins" or name.startswith("plugins.")}
    for name in saved:
        sys.modules.pop(name)
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    monkeypatch.setattr(finder_mod, "_ROOTS", dict(finder_mod._ROOTS))

    finder_mod.install_plugin_package_finder({"plugins": plugins, "buildin_plugins": buildin})
    yield plugins

    for name in [n for n in sys.modules if n == "plugins" or n.startswith("plugins.")]:
        sys.modules.pop(name)
    sys.modules.update(saved)


def test_plugin_package_finder_nested_and_normal_lookup(
    plugin_roots: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 内层没有 __init__.py：from ..shared 需要未注册的内层包
    demo_outer = plugin_roots / "Demo"
    demo_inner = demo_outer / "Demo"
    _write(demo_outer / "__init__.py")
    _write(demo_outer / "__nest__.py")
    _write(demo_inner / "shared.py", "VALUE = 42\n")
    _write(demo_inner / "feature" / "__init__.py", "from ..shared import VALUE\n")

    feature = _exec_module("plugins.Demo.Demo.feature", demo_inner / "feature" / "__init__.py")
    assert feature.VALUE == 42
    assert getattr(sys.modules["plugins.Demo"], "__path__") == [str(demo_outer)]

    # 清理上一场景在 sys.modules 中注册的 plugins.* 中间包，保持各子场景独立
    for name in [n for n in sys.modules if n == "plugins" or n.startswith("plugins.")]:
        sys.modules.pop(name, None)

    # 跨到外层包与同目录 .py 兄弟模块
    waifu_outer = plugin_roots / "Waifu"
    waifu_inner = waifu_outer / "Waifu"
    _write(waifu_outer / "__init__.py", 'MARK = "outer"\n')
    _write(waifu_outer / "__nest__.py")
    _write(waifu_outer / "gallery.py", "BASE = 'https://example.com'\n")
    _write(waifu_inner / "__init__.py", "from . import constants\n")
    _write(waifu_inner / "constants.py", "from ..gallery import BASE\n")

    _exec_module("plugins.Waifu.Waifu", waifu_inner / "__init__.py")
    assert sys.modules["plugins.Waifu"].MARK == "outer"
    assert sys.modules["plugins.Waifu.Waifu.constants"].BASE == "https://example.com"

    _write(plugin_roots / "Real" / "__init__.py")
    assert importlib.util.find_spec("plugins.Missing") is None
    real_spec = importlib.util.find_spec("plugins.Real")
    assert real_spec is not None and real_spec.origin == str(plugin_roots / "Real" / "__init__.py")

    # sys.path 上已有的同名包优先，兜底不遮蔽正常解析
    for name in [n for n in sys.modules if n == "plugins" or n.startswith("plugins.")]:
        sys.modules.pop(name, None)
    external = tmp_path / "external"
    _write(external / "plugins" / "__init__.py")
    _write(external / "plugins" / "Only.py", "VALUE = 1\n")
    monkeypatch.syspath_prepend(str(external))

    external_spec = importlib.util.find_spec("plugins.Only")
    assert external_spec is not None
    assert external_spec.origin == str(external / "plugins" / "Only.py")
