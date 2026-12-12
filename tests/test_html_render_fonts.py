"""html_render 自定义字体注册：公开契约、共享生命周期与真实渲染冒烟。"""

import asyncio
from pathlib import Path

import pytest

from gsuid_core.utils import html_render
from gsuid_core.utils.fonts.fonts import FONT_ORIGIN_PATH

_EMOJI_FONT_PATH = Path(html_render.__file__).resolve().parent.parent / "fonts" / "TwemojiMozilla-colr.woff2"


def test_custom_font_registration_lifecycle_and_render(monkeypatch: pytest.MonkeyPatch) -> None:
    """校验保留名/通用族名/坏字体，字重共存、跨插件共享与冲突，注销后真实渲染通过。"""
    assert _EMOJI_FONT_PATH.is_file()

    with monkeypatch.context() as mp:
        mp.setattr(html_render, "_renderer", None)
        mp.setattr(html_render, "_renderer_ready", False)
        mp.setattr(html_render, "_custom_fonts", {})

        with pytest.raises(FileNotFoundError):
            html_render.register_html_font(Path("missing-font.ttf"), name="TestFont")
        with pytest.raises(ValueError):
            html_render.register_html_font(b"", name="TestFont")
        with pytest.raises(ValueError):
            html_render.register_html_font(b"DATA", name="   ")
        with pytest.raises(ValueError):
            html_render.register_html_font(b"DATA", name="MiSans")
        with pytest.raises(ValueError):
            html_render.register_html_font(b"DATA", name="sans-serif")
        with pytest.raises(ValueError):
            html_render.register_html_font(b"DATA", name="TestFont", weight=0)
        with pytest.raises(ValueError):
            html_render.register_html_font(b"DATA", name="TestFont", weight=float("nan"))
        with pytest.raises(ValueError):
            html_render.register_html_font(b"DATA", name="TestFont", weight=True)

        # 渲染器未创建时也要拒绝坏字体，且不写进注册表
        assert html_render.register_html_font(b"CORRUPT", name="BadFont", plugin="test_font_a") is False
        assert html_render.get_registered_html_fonts() == ()

        # 同插件同族多字重共存；另一插件登记同键同字节时共享归属
        assert html_render.register_html_font(FONT_ORIGIN_PATH, name="TestShared", weight=400, plugin="test_font_a")
        assert html_render.register_html_font(FONT_ORIGIN_PATH, name="TestShared", weight=700, plugin="test_font_a")
        assert html_render.register_html_font(FONT_ORIGIN_PATH, name="testshared", weight=400, plugin="test_font_b")
        shared = [m for m in html_render.get_registered_html_fonts() if m.name == "TestShared" and m.weight == 400]
        assert len(shared) == 1 and shared[0].plugins == ("test_font_a", "test_font_b")

        # 同一 (name, weight, style) 下跨插件换字体会被拒绝，同族不同字重不受影响
        assert (
            html_render.register_html_font(_EMOJI_FONT_PATH, name="TestShared", weight=700, plugin="test_font_b")
            is False
        )

        # 注销只移除本插件归属；最后一个归属消失后才真正清理
        assert html_render.unregister_html_fonts("test_font_a") == 2
        assert [(m.name, m.weight, m.plugins) for m in html_render.get_registered_html_fonts()] == [
            ("TestShared", 400.0, ("test_font_b",))
        ]
        assert html_render.unregister_html_fonts("test_font_b") == 1
        assert html_render.get_registered_html_fonts() == ()

        # 真实 pytakumi 渲染冒烟：注册后按家族名出 PNG，注销后注册表清空
        assert html_render.register_html_font(
            FONT_ORIGIN_PATH, name="TestSmokeFamily", weight=700, style="italic", plugin="test_font_smoke"
        )
        png = asyncio.run(
            html_render.render_html_to_bytes(
                '<div style="font-family:TestSmokeFamily;font-weight:700;font-style:italic">测试标题 123</div>',
                max_width=240,
                font_families=["TestSmokeFamily"],
            )
        )
        assert png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 100
        assert html_render.unregister_html_fonts("test_font_smoke") == 1
        assert html_render.get_registered_html_fonts() == ()
