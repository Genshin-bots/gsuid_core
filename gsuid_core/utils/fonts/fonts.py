import sys
import ctypes
from pathlib import Path

from PIL import ImageFont

# MiSans 可变字体（wght 150–700）。CSS 字重由 pytakumi 驱动；PIL 无 CSS。
FONT_ORIGIN_PATH = Path(__file__).parent / "MiSansVF.ttf"
# 官方实例 Bold=630（轴顶 Heavy=700）。默认贴近旧静态 MiSans-Bold 观感。
_CORE_FONT_WGHT = 630.0
_CORE_FONT_WGHT_MIN = 150.0
_CORE_FONT_WGHT_MAX = 700.0
_cached_font_path: tuple[str, str] | None = None


def _windows_short_path(path_str: str) -> str:
    # Windows 非 ASCII 路径会让 Pillow 全量读入字体字节；若卷启用 8.3 短名则回退直读路径。
    if sys.platform != "win32" or path_str.isascii():
        return path_str
    kernel32 = ctypes.WinDLL("kernel32")
    get_short = kernel32.GetShortPathNameW
    get_short.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
    get_short.restype = ctypes.c_uint32
    buf_len = int(get_short(path_str, None, 0))
    if buf_len <= 0:
        return path_str
    buf = ctypes.create_unicode_buffer(buf_len)
    written = int(get_short(path_str, buf, buf_len))
    return buf.value if 0 < written < buf_len and buf.value.isascii() else path_str


def _resolve_font_open_path(path: Path) -> str:
    global _cached_font_path
    raw = str(path)
    if _cached_font_path is not None and _cached_font_path[0] == raw:
        return _cached_font_path[1]
    resolved = _windows_short_path(raw)
    _cached_font_path = (raw, resolved)
    return resolved


def core_font(size: int, weight: float = _CORE_FONT_WGHT) -> ImageFont.FreeTypeFont:
    wght = min(_CORE_FONT_WGHT_MAX, max(_CORE_FONT_WGHT_MIN, float(weight)))
    font = ImageFont.truetype(_resolve_font_open_path(FONT_ORIGIN_PATH), size=size)
    font.set_variation_by_axes([wght])
    return font
