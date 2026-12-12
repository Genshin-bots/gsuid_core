"""
HTML渲染工具模块

基于 pytakumi 库提供 HTML、Markdown、纯文本到图片的渲染功能。
对外保持 ``render_*_to_bytes`` 异步接口，内部用共享 Renderer 做字体/缓存复用。
"""

from __future__ import annotations

import re
import math
import asyncio
import hashlib
import threading
from typing import TYPE_CHECKING, Literal, NoReturn, Optional
from pathlib import Path
from dataclasses import dataclass
from collections.abc import Sequence

if TYPE_CHECKING:
    from pytakumi import Renderer as _TakumiRenderer

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.fonts.fonts import FONT_ORIGIN_PATH as _FONT_PATH

try:
    from pytakumi import (
        Renderer as _RendererCls,
        md_to_pic,
        html_to_pic,
        text_to_pic,
        set_glyph_cache_max_bytes,
    )

    _PYTAKUMI_AVAILABLE = True
except ImportError as e:  # pragma: no cover - 引导期依赖缺失
    _PYTAKUMI_AVAILABLE = False
    _IMPORT_ERROR = e
    _RendererCls = None
    # 引导期依赖缺失提示：早于 i18n 导入，保持纯中文
    print(f"缺少 pytakumi 库，请先安装：pip install pytakumi, {e}")

    def _missing_dependency(name: str):
        def _raise(*args: object, **kwargs: object) -> NoReturn:
            raise RuntimeError(f"html_render.{name} 调用失败: pytakumi 未安装。请先安装: pip install pytakumi")

        return _raise

    html_to_pic = _missing_dependency("html_to_pic")
    md_to_pic = _missing_dependency("md_to_pic")
    text_to_pic = _missing_dependency("text_to_pic")
    set_glyph_cache_max_bytes = _missing_dependency("set_glyph_cache_max_bytes")

# 中文主脸（与 PIL core_font 同源）。勿再挂静态 Bold 抢 700 档。
_DEFAULT_FONT_NAME = "MiSans"
_MONO_FONT_NAME = "Mono"
# COLR 回退（Twemoji Mozilla，CC-BY-4.0）。只进 font_families，禁止 subset_of。
_EMOJI_FONT_NAME = "Twemoji Mozilla"
_GLYPH_CACHE_BYTES = 64 * 1024 * 1024
_FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"
_BUNDLED_EMOJI_FONT = _FONTS_DIR / "TwemojiMozilla-colr.woff2"

FontStyle = Literal["normal", "italic", "oblique"]
_VALID_FONT_STYLES: frozenset[str] = frozenset({"normal", "italic", "oblique"})
_RESERVED_FONT_NAMES: frozenset[str] = frozenset(
    {
        _DEFAULT_FONT_NAME.lower(),
        _MONO_FONT_NAME.lower(),
        _EMOJI_FONT_NAME.lower(),
    }
)
_GENERIC_FONT_NAMES: frozenset[str] = frozenset({"sans-serif", "serif", "monospace"})


def _validate_font_name(name: str) -> None:
    lowered = name.lower()
    if lowered in _RESERVED_FONT_NAMES:
        raise ValueError(f"Font name '{name}' is reserved for built-in renderer fonts")
    if lowered in _GENERIC_FONT_NAMES:
        raise ValueError(f"Font name '{name}' is a CSS generic family and cannot be registered")


@dataclass(frozen=True, slots=True)
class RegisteredHtmlFont:
    """已注册的自定义 HTML 字体只读元数据。"""

    name: str | None
    weight: float | None
    style: FontStyle | None
    plugins: tuple[str, ...]
    sha256: str


@dataclass(frozen=True, slots=True)
class _CustomFontEntry:
    data: bytes
    name: str | None
    weight: float | None
    style: FontStyle | None
    sha256: str
    owners: frozenset[str | None]

    def to_public(self) -> RegisteredHtmlFont:
        named_plugins = tuple(sorted(owner for owner in self.owners if owner is not None))
        return RegisteredHtmlFont(
            name=self.name,
            weight=self.weight,
            style=self.style,
            plugins=named_plugins,
            sha256=self.sha256,
        )


_FontRegistryKey = tuple[str | None, str | None, float | None, FontStyle | None]

_renderer_lock = threading.RLock()
_renderer: _TakumiRenderer | None = None
_renderer_ready = False
_custom_fonts: dict[_FontRegistryKey, _CustomFontEntry] = {}


def _find_mono_font() -> Optional[bytes]:
    """尽力查找一个等宽字体用于代码渲染（找不到返回 None，优雅降级）。

    pytakumi 只使用已注册的字体，系统字体不会自动生效，因此代码块若想要
    真正的等宽效果，必须显式注册一个等宽字体。这里按「项目内置优先、
    常见系统字体兜底」的顺序查找，跨 Windows / macOS / Linux。
    """
    candidates: list[Path] = []

    # 1) 项目内置（任何 *mono* 命名的 ttf/otf）
    if _FONTS_DIR.is_dir():
        candidates.extend(sorted(_FONTS_DIR.glob("*[Mm]ono*.ttf")))
        candidates.extend(sorted(_FONTS_DIR.glob("*[Mm]ono*.otf")))

    # 2) 常见系统等宽字体
    home = Path.home()
    candidates += [
        # Windows
        Path(r"C:\Windows\Fonts\consola.ttf"),  # Consolas
        Path(r"C:\Windows\Fonts\cascmono.ttf"),  # Cascadia Mono
        # macOS
        Path("/System/Library/Fonts/Menlo.ttc"),
        Path("/System/Library/Fonts/Monaco.ttf"),
        # Linux
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf"),
        Path("/usr/share/fonts/truetype/ubuntu/UbuntuMono-R.ttf"),
        home / ".local/share/fonts/DejaVuSansMono.ttf",
    ]

    for path in candidates:
        try:
            if path.is_file():
                return path.read_bytes()
        except OSError:
            continue
    return None


def _find_emoji_font() -> Optional[bytes]:
    """内置 Twemoji COLR；没有则探系统彩色脸。找不到返回 None。"""
    candidates: list[Path] = [_BUNDLED_EMOJI_FONT]
    home = Path.home()
    candidates += [
        Path(r"C:\Windows\Fonts\seguiemj.ttf"),
        Path("/System/Library/Fonts/Apple Color Emoji.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf"),
        home / ".local/share/fonts/NotoColorEmoji.ttf",
    ]
    for path in candidates:
        try:
            if path.is_file():
                return path.read_bytes()
        except OSError:
            continue
    return None


def _apply_custom_font(renderer: _TakumiRenderer, entry: _CustomFontEntry) -> bool:
    """将单条自定义字体挂载到指定 Renderer；解析外部二进制失败时记日志并返回 False。"""
    try:
        renderer.register_font(
            entry.data,
            name=entry.name,
            weight=entry.weight,
            style=entry.style,
        )
        return True
    except (ValueError, RuntimeError) as e:
        logger.exception(t("log.htmlrender.font_register_failed", e=e))
        return False


def _probe_embedded_families(
    data: bytes,
    *,
    weight: float | None,
    style: FontStyle | None,
) -> tuple[str, ...] | None:
    """用空 Renderer 探测 name=None 字体的内嵌家族名；损坏二进制返回 None。"""
    if _RendererCls is None:
        return None
    try:
        families = _RendererCls().register_font(data, name=None, weight=weight, style=style)
    except (ValueError, RuntimeError) as e:
        logger.exception(t("log.htmlrender.font_register_failed", e=e))
        return None
    names: list[str] = []
    for fam in families:
        fam_name = fam["name"].strip()
        if fam_name and fam_name not in names:
            names.append(fam_name)
    return tuple(names)


def _ensure_renderer(
    *,
    extra_fonts: Optional[list[tuple[bytes, str]]] = None,
    force: bool = False,
) -> _TakumiRenderer:
    """懒加载共享 Renderer，注册 MiSans / Mono / emoji 及已登记的自定义字体。"""
    global _renderer, _renderer_ready

    if _RendererCls is None:
        raise RuntimeError("html_render 调用失败: pytakumi 未安装。请先安装: pip install pytakumi")

    with _renderer_lock:
        if _renderer_ready and _renderer is not None and not force:
            return _renderer

        try:
            set_glyph_cache_max_bytes(_GLYPH_CACHE_BYTES)
        except Exception:
            pass

        r = _RendererCls(cache_max_bytes=_GLYPH_CACHE_BYTES)
        registered: list[str] = []

        if _FONT_PATH.is_file():
            try:
                # 不要传 weight=：会把整张 VF 钉死在单一档，CSS font-weight 失效。
                r.register_font(_FONT_PATH.read_bytes(), name=_DEFAULT_FONT_NAME)
                registered.append(_DEFAULT_FONT_NAME)
            except Exception as e:
                logger.exception(t("log.htmlrender.font_register_failed", e=e))

        # 等宽字体（代码块渲染用）；找不到就跳过，代码回退到 MiSans
        mono_data = _find_mono_font()
        if mono_data is not None:
            try:
                r.register_font(mono_data, name=_MONO_FONT_NAME)
                registered.append(_MONO_FONT_NAME)
            except Exception as e:
                logger.exception(t("log.htmlrender.font_register_failed", e=e))

        # 不要 subset_of="MiSans"：会把 CJK 抢到 emoji 脸上变成豆腐。
        emoji_data = _find_emoji_font()
        if emoji_data is not None:
            try:
                r.register_font(emoji_data, name=_EMOJI_FONT_NAME)
                registered.append(_EMOJI_FONT_NAME)
            except Exception as e:
                logger.exception(t("log.htmlrender.font_register_failed", e=e))

        for key, entry in list(_custom_fonts.items()):
            if _apply_custom_font(r, entry):
                registered.append(entry.name or entry.sha256[:8])
            else:
                # 应用失败即二进制不可用，移出注册表避免长期谎报。
                del _custom_fonts[key]

        if extra_fonts:
            for data, name in extra_fonts:
                try:
                    r.register_font(data, name=name)
                    registered.append(name)
                except Exception as e:
                    logger.exception(t("log.htmlrender.font_register_failed", e=e))

        _renderer = r
        _renderer_ready = True
        logger.info(
            t(
                "log.htmlrender.renderer_initialized",
                fonts=", ".join(registered) if registered else "(none)",
            )
        )
        return _renderer


def register_html_font(
    font: bytes | str | Path,
    *,
    name: str | None = None,
    weight: float | None = None,
    style: FontStyle | None = None,
    plugin: str | None = None,
) -> bool:
    """向共享 HTML 渲染器增量注册自定义字体（支持 TTF / OTF / WOFF / WOFF2 / TTC）。

    - 多插件共存：同字同内容多归属共享；跨插件同 ``(name, weight, style)`` 异字节拒绝覆盖并告警。
    - 同族多字重/样式：可对同一 ``name`` 分别传入不同 ``weight`` / ``style``。
    - 幂等与重放：按大小写不敏感 ``(name, weight, style)`` 去重；渲染器重建时自动重放。
    - 生命周期：``plugin`` 须与 ``Plugins(name=...)`` 或插件目录名一致，热重载才可按名注销归属。
    - 返回 ``False`` 表示字体无法解析、跨插件撞键异字节或 pytakumi 缺失；非法参数抛 ``ValueError``。
    """
    if isinstance(font, bytes):
        data = font
    else:
        path = Path(font)
        if not path.is_file():
            raise FileNotFoundError(f"Font file not found: {path}")
        data = path.read_bytes()

    if not data:
        raise ValueError("Font data must not be empty")

    normalized_name: str | None = None
    if name is not None:
        normalized_name = name.strip()
        if not normalized_name:
            raise ValueError("Font name must not be empty")
        _validate_font_name(normalized_name)

    normalized_weight: float | None = None
    if weight is not None:
        if isinstance(weight, bool) or not math.isfinite(weight) or weight <= 0:
            raise ValueError(f"Font weight must be a positive finite number, got {weight!r}")
        normalized_weight = float(weight)

    if style is not None and style not in _VALID_FONT_STYLES:
        raise ValueError(f"Font style must be one of normal/italic/oblique, got {style!r}")

    normalized_plugin = (plugin.strip() or None) if plugin is not None else None

    if not _PYTAKUMI_AVAILABLE or _RendererCls is None:
        return False

    # name=None 时先探测内嵌家族名，防静态字体借 name 表覆盖内置保留字体。
    canonical_key_name: str | None = normalized_name.lower() if normalized_name is not None else None
    display_name: str | None = normalized_name
    already_probed = False
    if normalized_name is None:
        embedded = _probe_embedded_families(data, weight=normalized_weight, style=style)
        if embedded is None:
            return False
        already_probed = True
        for fam_name in embedded:
            _validate_font_name(fam_name)
        if len(embedded) == 1:
            canonical_key_name = embedded[0].lower()
            display_name = embedded[0]

    sha256 = hashlib.sha256(data).hexdigest()
    key: _FontRegistryKey = (
        (canonical_key_name, None, normalized_weight, style)
        if canonical_key_name is not None
        else (None, sha256, normalized_weight, style)
    )
    entry = _CustomFontEntry(
        data=data,
        name=normalized_name,
        weight=normalized_weight,
        style=style,
        sha256=sha256,
        owners=frozenset({normalized_plugin}),
    )

    with _renderer_lock:
        existing = _custom_fonts[key] if key in _custom_fonts else None
        if existing is not None:
            if existing.sha256 == sha256:
                if normalized_plugin not in existing.owners:
                    _custom_fonts[key] = _CustomFontEntry(
                        data=existing.data,
                        name=existing.name,
                        weight=existing.weight,
                        style=existing.style,
                        sha256=existing.sha256,
                        owners=existing.owners | {normalized_plugin},
                    )
                return True

            other_owners = existing.owners - {normalized_plugin}
            if other_owners:
                existing_label = ", ".join(
                    sorted(owner if owner is not None else "<anonymous>" for owner in other_owners)
                )
                logger.warning(
                    t(
                        "log.htmlrender.font_name_conflict",
                        name=display_name or existing.name or sha256[:8],
                        existing_plugins=existing_label,
                        plugin=normalized_plugin or "<anonymous>",
                    )
                )
                return False

        if _renderer_ready and _renderer is not None:
            if existing is None:
                if not _apply_custom_font(_renderer, entry):
                    return False
                _custom_fonts[key] = entry
            else:
                # 同归属热更新：先校验新字节再重建，避免损坏字体破坏既有渲染器。
                # 全量重建会清空 glyph cache，仅在同键换字节时发生。
                if not already_probed and not _apply_custom_font(_RendererCls(), entry):
                    return False
                _custom_fonts[key] = entry
                _ensure_renderer(force=True)
        else:
            # 渲染器尚未创建：先一次性解析校验，坏字体不进入注册表。
            if not already_probed and not _apply_custom_font(_RendererCls(), entry):
                return False
            _custom_fonts[key] = entry

        logger.debug(
            t(
                "log.htmlrender.custom_font_registered",
                name=display_name or sha256[:8],
                plugin=normalized_plugin or "-",
            )
        )
        return True


def unregister_html_fonts(plugin: str) -> int:
    """移除指定插件的字体归属；仅当某字体无剩余归属时注销并标记懒重建。

    框架在热重载分流阶段调用；卸载插件不会 unload 运行中的代码，重启后才随进程释放。
    """
    global _renderer, _renderer_ready

    normalized_plugin = plugin.strip()
    if not normalized_plugin:
        return 0

    detached = 0
    evicted = False
    with _renderer_lock:
        for key, entry in list(_custom_fonts.items()):
            if normalized_plugin not in entry.owners:
                continue
            detached += 1
            remaining = entry.owners - {normalized_plugin}
            if remaining:
                _custom_fonts[key] = _CustomFontEntry(
                    data=entry.data,
                    name=entry.name,
                    weight=entry.weight,
                    style=entry.style,
                    sha256=entry.sha256,
                    owners=remaining,
                )
            else:
                del _custom_fonts[key]
                evicted = True

        if evicted and _renderer_ready:
            _renderer = None
            _renderer_ready = False

    if detached:
        logger.debug(
            t(
                "log.htmlrender.custom_font_unregistered",
                plugin=normalized_plugin,
                count=detached,
            )
        )
    return detached


def get_registered_html_fonts() -> tuple[RegisteredHtmlFont, ...]:
    """返回当前已注册自定义字体的只读元数据快照（供诊断 / 管理端展示）。"""
    with _renderer_lock:
        return tuple(entry.to_public() for entry in _custom_fonts.values())


def init_html_fontconfig(
    fontconfig_path: Optional[str] = None,
    fontconfig_file: Optional[str] = None,
    fontconfig_sysroot: Optional[str] = None,
    fc_debug: Optional[str] = None,
    fc_lang: Optional[str] = None,
    fontconfig_use_mmap: Optional[str] = None,
    **_kwargs: object,
) -> bool:
    """兼容旧接口：初始化共享渲染器与内置字体。

    pytakumi 不再使用 fontconfig，参数保留仅为 API 兼容，均被忽略。
    """
    # 旧参数仅为兼容占位
    _ = (
        fontconfig_path,
        fontconfig_file,
        fontconfig_sysroot,
        fc_debug,
        fc_lang,
        fontconfig_use_mmap,
    )
    try:
        _ensure_renderer(force=True)
        return True
    except Exception as e:
        logger.exception(t("log.htmlrender.renderer_initialization", e=e))
        return False


_RenderFormat = Literal["png", "jpeg", "webp", "ico", "raw"]


def _resolve_format(image_format: str) -> _RenderFormat:
    fmt = (image_format or "png").lower()
    if fmt in {"jpg", "jpeg"}:
        return "jpeg"
    if fmt == "png":
        return "png"
    if fmt == "webp":
        return "webp"
    if fmt == "ico":
        return "ico"
    if fmt == "raw":
        return "raw"
    return "png"


def _dpr_from_dpi(dpi: float | None) -> float | None:
    if dpi is None:
        return None
    try:
        dpr = float(dpi) / 96.0
    except (TypeError, ValueError):
        return None
    if abs(dpr - 1.0) < 1e-6:
        return None
    return dpr


def _font_families(
    font_name: str | None,
    extra_families: Sequence[str] | None = None,
) -> list[str]:
    """自定义字体栈优先；MiSans 保中文；emoji 脸放在后面做缺码位回退。"""
    names: list[str] = []
    candidates: list[str] = []
    if extra_families:
        candidates.extend(extra_families)
    if font_name:
        candidates.append(font_name)
    for raw in candidates:
        cleaned = raw.strip()
        if not cleaned or cleaned.lower() in _GENERIC_FONT_NAMES:
            continue
        if cleaned not in names:
            names.append(cleaned)
    if _DEFAULT_FONT_NAME not in names:
        names.append(_DEFAULT_FONT_NAME)
    if _EMOJI_FONT_NAME not in names:
        names.append(_EMOJI_FONT_NAME)
    return names


def _root_max_width_css(root_max_width: float | None) -> str:
    """生成根容器 max-width 约束规则。

    pytakumi 的 extract_styles_and_body 会把**设备像素**宽度写进
    ``.pytakumi-root`` 的内联 ``width``，而 Takumi 的 CSS 布局视口实际为
    ``width / device_pixel_ratio``。dpr>1 时根容器比可见区域宽 dpr 倍，
    flex 拉伸/右对齐内容被推进不可见的右半区而裁切。样式表 max-width
    可以约束内联 width，这里按 CSS 像素宽收口根容器。
    """
    if not root_max_width:
        return ""
    return f".pytakumi-root{{max-width:{float(root_max_width)}px;}}"


_TAKUMI_GLYPH_TABLE = str.maketrans(
    {
        "⇒": "→",
        "➜": "→",
        "➔": "→",
        "➝": "→",
        "➞": "→",
        "⟶": "→",
        "⟹": "→",
        "⇐": "←",
        "⟵": "←",
        "⟸": "←",
        "⇔": "↔",
        "⇌": "↔",
        "▸": "▶",
        "▹": "▶",
        "▷": "▶",
        "◁": "◀",
        "✗": "✕",
        "✘": "✕",
    }
)
_GRADIENT_BG_RE = re.compile(
    r"(?<![-\w])background\s*:\s*([^;{}<>\"']*(?:linear|radial|conic)-gradient\([^;{}<>\"']*\)(?:[^;{}<>\"']*))",
    re.IGNORECASE,
)
_STYLE_BLOCK_RE = re.compile(r"(<style\b[^>]*>)(.*?)(</style>)", re.IGNORECASE | re.DOTALL)
_TAKUMI_NTH_RE = re.compile(r":nth-(?:child|of-type)\(\s*(?:even|odd|\d*n[^)]*)\s*\)", re.IGNORECASE)
_RAW_BLOCK_RE = re.compile(
    r"<!--.*?-->|<(style|script|svg|pre)\b[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_INLINE_OPEN_TAG_RE = re.compile(r"^<(?:span|b|strong|em|i|code)\b", re.IGNORECASE)
_CJK_PUNCT_NUM_RE = re.compile(r"([、，；])(?=[-+~0-9A-Za-z])")
_DIGIT_TILDE_RE = re.compile(r"(?<=\d)~(?=\d)")


def _inject_cjk_wrap_opportunities(html: str) -> str:
    """在顿号/逗号后紧跟行内数字标签处补零宽断行点，防 Takumi 整串不折行导致右缘裁切。"""
    kept: list[str] = []

    def _stash(m: re.Match[str]) -> str:
        kept.append(m.group(0))
        return f"\x00TAKUMI_BLK_{len(kept) - 1}\x00"

    masked = _RAW_BLOCK_RE.sub(_stash, html)
    tokens = re.split(r"(<[^>]+>)", masked)
    for idx in range(0, len(tokens), 2):
        txt = tokens[idx]
        if not txt:
            continue
        txt = _CJK_PUNCT_NUM_RE.sub("\\1\u200b", txt)
        txt = _DIGIT_TILDE_RE.sub("~\u200b", txt)
        if txt[-1] in "、，；" and idx + 1 < len(tokens) and _INLINE_OPEN_TAG_RE.match(tokens[idx + 1]):
            txt = f"{txt}\u200b"
        tokens[idx] = txt
    rebuilt = "".join(tokens)
    for idx, block in enumerate(kept):
        rebuilt = rebuilt.replace(f"\x00TAKUMI_BLK_{idx}\x00", block)
    return rebuilt


def _sanitize_for_takumi_engine(html: str) -> str:
    """替换缺字箭头、补中文标点断行点、屏蔽空白节点 nth-child 斑马纹并补渐变 no-repeat。"""
    if not html:
        return html
    out = html.replace("&hArr;", "↔").replace("&rArr;", "→").replace("&lArr;", "←").translate(_TAKUMI_GLYPH_TABLE)
    out = _inject_cjk_wrap_opportunities(out)
    out = _STYLE_BLOCK_RE.sub(
        lambda m: f"{m.group(1)}{_TAKUMI_NTH_RE.sub(':__takumi_zebra_noop__', m.group(2))}{m.group(3)}",
        out,
    )

    def _add_no_repeat(m: re.Match[str]) -> str:
        val = m.group(1)
        if "no-repeat" in val.lower():
            return m.group(0)
        return f"{m.group(0)};background-repeat:no-repeat"

    return _GRADIENT_BG_RE.sub(_add_no_repeat, out)


def _html_to_pic_stepdown(
    html: str,
    *,
    width: int,
    height: int | None,
    fmt: _RenderFormat,
    quality: int | None,
    css: str | None = None,
    stylesheets: list[str] | None = None,
    renderer: "_TakumiRenderer | None",
    dpr: float | None,
    font_families: list[str],
    lang: str | None,
) -> bytes:
    """超长图触发 pytakumi 64MP 视口上限时自动降档 DPR 重试，保证一次出图。"""
    logical_w = width / dpr if (dpr is not None and dpr > 1.0) else float(width)
    candidates: list[float | None] = [dpr]
    if dpr is not None and dpr > 1.0:
        for step in (1.5, 1.25, 1.0):
            if step < dpr:
                candidates.append(None if step == 1.0 else step)

    last_err: Exception | None = None
    for idx, cur_dpr in enumerate(candidates):
        scale = cur_dpr if cur_dpr is not None else 1.0
        cur_w = width if idx == 0 else max(1, round(logical_w * scale))
        try:
            return html_to_pic(
                html,
                width=cur_w,
                height=height,
                format=fmt,
                quality=quality,
                css=css,
                stylesheets=stylesheets,
                renderer=renderer,
                device_pixel_ratio=cur_dpr,
                font_families=font_families,
                lang=lang,
            )
        except (ValueError, RuntimeError) as e:
            last_err = e
            if "Invalid viewport dimensions" not in str(e) or idx == len(candidates) - 1:
                raise
    assert last_err is not None
    raise last_err


def _sync_render_html(
    html: str,
    *,
    max_width: float,
    dpi: float,
    device_height: float,
    default_font_size: float,
    font_name: str,
    font_families: Sequence[str] | None,
    allow_refit: bool,
    image_format: str,
    jpeg_quality: int,
    lang: str,
    root_max_width: float | None = None,
) -> bytes:
    renderer = _ensure_renderer()
    width = max(1, int(max_width))
    height: int | None
    if allow_refit:
        height = None
    else:
        height = max(1, int(device_height))

    # 给片段补一点默认字号，避免裸 HTML 字太小
    css_parts: list[str] = []
    if default_font_size:
        css_parts.append(f"body{{font-size:{float(default_font_size)}px;}}")
    css_parts.append(_root_max_width_css(root_max_width))
    css = "".join(css_parts) or None
    fmt = _resolve_format(image_format)
    quality = int(jpeg_quality) if fmt == "jpeg" else None

    from gsuid_core.utils.html_render.mermaid_ink import expand_mermaid_in_html
    from gsuid_core.utils.html_render.svg_chart_rewrite import rewrite_svg_charts_for_takumi

    # 先改图表 SVG，再嵌入 mermaid，最后修正引擎渐变与缺字码位
    html = _sanitize_for_takumi_engine(expand_mermaid_in_html(rewrite_svg_charts_for_takumi(html)))
    return _html_to_pic_stepdown(
        html,
        width=width,
        height=height,
        fmt=fmt,
        quality=quality,
        css=css,
        renderer=renderer,
        dpr=_dpr_from_dpi(dpi),
        font_families=_font_families(font_name, font_families),
        lang=lang or None,
    )


def _sync_render_md(
    md: str,
    *,
    css: str | None,
    max_width: int,
    dpi: float,
    allow_refit: bool,
    image_format: str,
    jpeg_quality: int,
    dark: bool = False,
    root_max_width: float | None = None,
    font_families: Sequence[str] | None = None,
) -> bytes:
    """Markdown → 图片。

    不直接依赖旧版 ``md_to_pic`` 的表格行为：先 ``markdown_to_html``，再
    ``rewrite_tables_for_takumi``（新 pytakumi 或框架内置），最后 ``html_to_pic``。
    这样 GFM 表在旧版 pytakumi 上也不会塌成一行字。
    """
    from gsuid_core.utils.html_render.table_rewrite import rewrite_tables_for_takumi

    renderer = _ensure_renderer()
    width = max(1, int(max_width))
    fmt = _resolve_format(image_format)
    quality = int(jpeg_quality) if fmt == "jpeg" else None
    resolved_families = _font_families(None, font_families)

    root_css = _root_max_width_css(root_max_width)
    if root_css:
        css = f"{css or ''}{root_css}"

    # pytakumi 高度默认按内容自适应；allow_refit 仅保留兼容语义
    _ = allow_refit

    # 优先：markdown_to_html → rewrite tables → html_to_pic（新旧 pytakumi 表都可画）
    try:
        from pytakumi._util import load_template
        from pytakumi.markdown import markdown_to_html, wrap_markdown_html
    except ImportError:
        return md_to_pic(
            md,
            width=width,
            height=None,
            format=fmt,
            quality=quality,
            dark=dark,
            css=css,
            renderer=renderer,
            device_pixel_ratio=_dpr_from_dpi(dpi),
            font_families=resolved_families,
            lang="zh",
        )

    from gsuid_core.utils.html_render.mermaid_ink import expand_mermaid_in_html
    from gsuid_core.utils.html_render.svg_chart_rewrite import rewrite_svg_charts_for_takumi

    body_html = expand_mermaid_in_html(rewrite_svg_charts_for_takumi(rewrite_tables_for_takumi(markdown_to_html(md))))
    html = _sanitize_for_takumi_engine(wrap_markdown_html(body_html))
    gh_css = load_template("github-markdown-dark.css" if dark else "github-markdown.css")
    sheets: list[str] = [gh_css]
    if "md-table" in body_html and ".md-table" not in gh_css:
        from gsuid_core.utils.html_render.table_rewrite import md_table_flex_css

        # 与 dark 参数对齐，避免亮/暗主题表底与字色反了
        sheets.append(md_table_flex_css(markdown_body=True, theme="dark" if dark else "light"))
    if css:
        sheets.append(css)
    return _html_to_pic_stepdown(
        html,
        width=width,
        height=None,
        fmt=fmt,
        quality=quality,
        stylesheets=sheets,
        renderer=renderer,
        dpr=_dpr_from_dpi(dpi),
        font_families=resolved_families,
        lang="zh",
    )


def _sync_render_text(
    text: str,
    *,
    css: str | None,
    max_width: int,
    dpi: float,
    allow_refit: bool,
    image_format: str,
    jpeg_quality: int,
    font_families: Sequence[str] | None = None,
) -> bytes:
    renderer = _ensure_renderer()
    width = max(1, int(max_width))
    fmt = _resolve_format(image_format)
    quality = int(jpeg_quality) if fmt == "jpeg" else None

    # allow_refit 时让卡片高度随内容；否则给一个固定下限
    height: int | None = None if allow_refit else max(360, 200 + text.count("\n") * 28)

    return text_to_pic(
        text,
        width=width,
        height=height,
        format=fmt,
        quality=quality,
        css=css,
        renderer=renderer,
        device_pixel_ratio=_dpr_from_dpi(dpi),
        font_families=_font_families(None, font_families),
        lang="zh",
    )


async def render_html_to_bytes(
    html: str,
    *,
    max_width: float = 800.0,
    dpi: float = 96.0,
    device_height: float = 600.0,
    default_font_size: float = 12.0,
    font_name: str = "sans-serif",
    font_families: Sequence[str] | None = None,
    allow_refit: bool = True,
    image_format: str = "png",
    jpeg_quality: int = 100,
    lang: str = "zh",
    root_max_width: float | None = None,
) -> bytes:
    """
    将 HTML 渲染为图片字节数据

    Args:
        html: HTML 字符串内容
        max_width: 最大宽度（**设备像素**，dpi>96 时 CSS 布局宽 = max_width/(dpi/96)），默认 800.0
        dpi: 打印分辨率，默认 96.0（映射为 device_pixel_ratio = dpi/96）
        device_height: 设备高度，默认 600.0（allow_refit=False 时生效）
        default_font_size: 默认字体大小，默认 12.0
        font_name: 首选字体名称，默认 "sans-serif"（会额外兜底 MiSans）
        font_families: 自定义字体回退栈（优先于 font_name，末尾仍自动保底 MiSans 与 emoji）
        allow_refit: 是否允许按内容自适应高度，默认 True
        image_format: 图片格式，"png" 或 "jpeg"，默认 "png"
        jpeg_quality: JPEG 质量，默认 100
        lang: 语言代码，默认 "zh"
        root_max_width: 根容器 CSS 宽度上限。dpr>1 时必须传（一般等于 CSS 布局宽），
            否则 pytakumi 会把设备像素宽写进根容器内联 width，右侧内容被裁切

    Returns:
        PNG 或 JPEG 格式的图片字节数据
    """
    return await asyncio.to_thread(
        _sync_render_html,
        html,
        max_width=max_width,
        dpi=dpi,
        device_height=device_height,
        default_font_size=default_font_size,
        font_name=font_name,
        font_families=font_families,
        allow_refit=allow_refit,
        image_format=image_format,
        jpeg_quality=jpeg_quality,
        lang=lang,
        root_max_width=root_max_width,
    )


async def render_md_to_bytes(
    md: str = "",
    *,
    md_path: str = "",
    css_path: str = "",
    max_width: int = 500,
    dpi: float = 96.0,
    allow_refit: bool = True,
    image_format: str = "png",
    jpeg_quality: int = 100,
    dark: bool = False,
    root_max_width: float | None = None,
    font_families: Sequence[str] | None = None,
) -> bytes:
    """
    将 Markdown 渲染为图片字节数据

    Args:
        md: Markdown 字符串内容
        md_path: Markdown 文件路径（与 md 二选一）
        css_path: CSS 文件路径
        max_width: 最大宽度（**设备像素**，dpi>96 时 CSS 布局宽 = max_width/(dpi/96)），默认 500
        dpi: 打印分辨率，默认 96.0
        allow_refit: 是否允许自适应，默认 True
        image_format: 图片格式，"png" 或 "jpeg"，默认 "png"
        jpeg_quality: JPEG 质量，默认 100
        dark: 是否使用暗色基底主题，默认 False
        root_max_width: 根容器 CSS 宽度上限。dpr>1 时必须传（一般等于 CSS 布局宽），
            否则 pytakumi 会把设备像素宽写进根容器内联 width，右侧内容被裁切
        font_families: 自定义字体回退栈（末尾仍自动保底 MiSans 与 emoji）

    Returns:
        PNG 或 JPEG 格式的图片字节数据
    """
    content = md
    if not content and md_path:
        content = await asyncio.to_thread(Path(md_path).read_text, encoding="utf-8")

    css: str | None = None
    if css_path:
        css = await asyncio.to_thread(Path(css_path).read_text, encoding="utf-8")

    return await asyncio.to_thread(
        _sync_render_md,
        content,
        css=css,
        max_width=max_width,
        dpi=dpi,
        allow_refit=allow_refit,
        image_format=image_format,
        jpeg_quality=jpeg_quality,
        dark=dark,
        root_max_width=root_max_width,
        font_families=font_families,
    )


async def render_text_to_bytes(
    text: str,
    *,
    css_path: str = "",
    max_width: int = 500,
    dpi: float = 96.0,
    allow_refit: bool = True,
    image_format: str = "png",
    jpeg_quality: int = 100,
    font_families: Sequence[str] | None = None,
) -> bytes:
    """
    将纯文本渲染为图片字节数据

    Args:
        text: 纯文本内容
        css_path: CSS 文件路径
        max_width: 最大宽度，默认 500
        dpi: 打印分辨率，默认 96.0
        allow_refit: 是否允许自适应，默认 True
        image_format: 图片格式，"png" 或 "jpeg"，默认 "png"
        jpeg_quality: JPEG 质量，默认 100
        font_families: 自定义字体回退栈（末尾仍自动保底 MiSans 与 emoji）

    Returns:
        PNG 或 JPEG 格式的图片字节数据
    """
    css: str | None = None
    if css_path:
        css = await asyncio.to_thread(Path(css_path).read_text, encoding="utf-8")

    return await asyncio.to_thread(
        _sync_render_text,
        text,
        css=css,
        max_width=max_width,
        dpi=dpi,
        allow_refit=allow_refit,
        image_format=image_format,
        jpeg_quality=jpeg_quality,
        font_families=font_families,
    )
