"""插件中间包 import 兜底与 cached_import 别名复用回归测试。"""

from __future__ import annotations

import sys
import importlib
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

    # cached_import：父包自替换、预导入/冷导入子包共享规范模块、不匹配父包安全回退
    import gsuid_core.server as server_mod
    from gsuid_core.gss import gss

    alias_root = tmp_path / "alias_root"
    alias_inner = alias_root / "alias_demo" / "alias_demo"
    counter_file = tmp_path / "exec_log.txt"
    counter_literal = repr(str(counter_file))
    _write(alias_root / "alias_demo" / "__init__.py", "")
    _write(
        alias_inner / "__init__.py",
        "import importlib, sys\n"
        "if __name__ != 'alias_demo.alias_demo':\n"
        "    sys.modules[__name__] = importlib.import_module('alias_demo.alias_demo')\n",
    )

    def _counter_code(tag: str) -> str:
        return (
            "from pathlib import Path\n"
            f"with Path({counter_literal}).open('a', encoding='utf-8') as f:\n"
            f"    f.write({tag!r} + '\\n')\n"
        )

    _write(alias_inner / "pre_sub" / "__init__.py", _counter_code("pre"))
    _write(alias_inner / "lazy_sub" / "__init__.py", _counter_code("lazy"))
    other_lazy = tmp_path / "other_pkg" / "lazy_sub" / "__init__.py"
    _write(other_lazy, "MARKER = 'other_file'\n")
    other_nonpkg_child = tmp_path / "other_pkg" / "nonpkg_child" / "__init__.py"
    _write(other_nonpkg_child, "MARKER = 'nonpkg_fallback'\n")
    monkeypatch.syspath_prepend(str(alias_root))

    monkeypatch.setattr(server_mod, "_module_cache", dict(server_mod._module_cache))
    monkeypatch.setattr(server_mod, "_import_durations", list(server_mod._import_durations))
    monkeypatch.setattr(server_mod, "_import_memory_mb", dict(server_mod._import_memory_mb))
    try:
        # 1) 父包执行期自替换 sys.modules[__name__] 时，_module_cache 与返回值须同步为规范包
        parent_loaded = gss.cached_import(
            "plugins.alias_demo.alias_demo",
            alias_inner / "__init__.py",
            "plugin",
        )
        canonical_parent = importlib.import_module("alias_demo.alias_demo")
        assert parent_loaded is canonical_parent
        assert server_mod._module_cache["plugins.alias_demo.alias_demo"] is canonical_parent

        # 2) 子包已被规范名预导入：cached_import 直接复用且不再执行、不重复记入耗时
        canonical_pre = importlib.import_module("alias_demo.alias_demo.pre_sub")
        dur_before_pre = len(server_mod._import_durations)
        loaded_pre = gss.cached_import(
            "plugins.alias_demo.alias_demo.pre_sub",
            alias_inner / "pre_sub" / "__init__.py",
            "module",
        )
        assert loaded_pre is canonical_pre
        assert sys.modules["plugins.alias_demo.alias_demo.pre_sub"] is canonical_pre
        assert len(server_mod._import_durations) == dur_before_pre

        # 3) 子包首次冷导入：经规范名加载一次并记录耗时，后续按规范名导入共享同一对象
        dur_before_lazy = len(server_mod._import_durations)
        loaded_lazy = gss.cached_import(
            "plugins.alias_demo.alias_demo.lazy_sub",
            alias_inner / "lazy_sub" / "__init__.py",
            "module",
        )
        canonical_lazy = importlib.import_module("alias_demo.alias_demo.lazy_sub")
        assert loaded_lazy is canonical_lazy
        assert sys.modules["plugins.alias_demo.alias_demo.lazy_sub"] is canonical_lazy
        assert len(server_mod._import_durations) == dur_before_lazy + 1
        assert counter_file.read_text(encoding="utf-8").splitlines() == ["pre", "lazy"]

        # 4) 目标文件与规范子包不一致，或父包非包模块时，安全回退到 spec_from_file_location
        sys.modules["plugins.alias_demo.other_parent"] = canonical_parent
        mismatched = gss.cached_import(
            "plugins.alias_demo.other_parent.lazy_sub",
            other_lazy,
            "module",
        )
        assert mismatched is not canonical_lazy and mismatched.MARKER == "other_file"

        non_pkg = ModuleType("alias_demo_non_pkg")
        sys.modules["alias_demo_non_pkg"] = non_pkg
        sys.modules["plugins.alias_demo.non_pkg_parent"] = non_pkg
        nonpkg_loaded = gss.cached_import(
            "plugins.alias_demo.non_pkg_parent.nonpkg_child",
            other_nonpkg_child,
            "module",
        )
        assert nonpkg_loaded.MARKER == "nonpkg_fallback"
    finally:
        for key in list(sys.modules):
            if key.startswith(("alias_demo", "plugins.alias_demo")):
                sys.modules.pop(key, None)
