# 九、图片渲染范式

GsCore 中**首选 PIL 直接绘图**——可控、轻量、无外部依赖、跨平台稳定。仅当 PIL 表达能力
不够（复杂表格 / 富文本 / 图表）时才升级到 HTML 渲染。

## 9.1 三档渲染方案（优先级从高到低）

| 档位 | 库 | 适用场景 | 主要缺点 |
|------|----|---------|---------|
| **① PIL（首选）** | `Pillow` + `gsuid_core.utils.image.image_tools` | 角色面板 / 卡片 / 排行榜 / 半结构化展示 | 排版手写、长文本麻烦 |
| **② pytakumi（推荐）** | `gsuid_core.utils.html_render.render_html_to_bytes / render_md_to_bytes`；自定义字体用 `register_html_font`（§9.3.1） | Markdown 报告 / 表格 / 简单 HTML | 不能跑 JS、非完整浏览器 CSS |
| **③ playwright（兜底）** | `playwright.async_api.async_playwright` | 需要 JS / Plotly / ECharts / 图表交互的复杂可视化 | 启动重、依赖 chromium、首次需 `playwright install` |

> **决策口诀**：
> - 能用 PIL 拼出来的，就不要走 HTML。
> - 能用 pytakumi 渲染纯 HTML / Markdown 的，就不要拉 playwright。
> - 只有"非 JS 引擎渲染不出来"的图（K线、云图、3D Plotly）才上 playwright，并显式声明
>   `playwright>=1.49.0` 依赖、写明用户需手动 `playwright install`。

`render_html_to_bytes` / `render_md_to_bytes` 会先把 Mermaid（`class="mermaid"`、
`language-mermaid`、Markdown mermaid 代码块）换成 mermaid.ink 的 SVG。服务连不上时，
这一块变成黑底红字提示，其余 HTML 照常出图。页面里不要再引 mermaid.js。

## 9.2 PIL 范式（首选）

利用 `gsuid_core.utils.image.image_tools` 提供的**复用度极高**的工具函数：

```python
from PIL import Image, ImageDraw

from gsuid_core.utils.fonts.fonts import core_font
from gsuid_core.utils.image.image_tools import (
    get_color_bg,        # 自动从图库 + 主色 mask 生成背景
    crop_center_img,     # 居中裁切到指定尺寸
    easy_paste,          # 按 lt/lm/rb/center 等方向贴图
    easy_alpha_composite,
    draw_pic_with_ring,  # 头像加圆环（异步）
    CustomizeImage,      # 从自定义背景目录随机取图 + 提取主色
)
from gsuid_core.utils.image.convert import convert_img


async def render_role_card(uid: str, name: str, data: dict) -> bytes:
    # 1. 背景（自动主色 mask；bg_path 可指向插件的 CU_BG_PATH）
    img = await get_color_bg(based_w=950, based_h=1400)

    # 2. 文字
    draw = ImageDraw.Draw(img)
    draw.text((48, 60), f"角色: {name}", font=core_font(48), fill="white")
    draw.text((48, 120), f"UID: {uid}", font=core_font(32), fill=(200, 200, 200))

    # 3. 头像加圆环
    avatar = Image.open("xxx.png")
    ring_avatar = await draw_pic_with_ring(avatar, 200)
    easy_paste(img, ring_avatar, (380, 200), direction="center")

    # 4. 转字节并返回（convert_img 会按当前框架配置做缩放 / base64 等处理）
    return await convert_img(img)
```

**用 `core_font(size)` 拿字体**（自动选用框架预置的中英文兜底字体），不要 hardcode 字体路径。

## 9.3 pytakumi 范式（推荐）

适合一次性、不需要交互的 Markdown 报告 / 简单 HTML 卡片。**框架已封装**，直接 import 用
（底层是 [pytakumi](https://pypi.org/project/pytakumi/)，无 headless 浏览器）。

> **AI Agent 出图**：主人格保底工具 `render_html_to_image` 默认**自由 HTML**（完整文档或
> 自带 `<style>` 的片段，不套框架暗色设计壳）；原生 `<table>` 会改写为 `.md-table` flex；
> `<img src>` / CSS `url(...)` 的外链、`icon:`、`img_`/`res_` 在渲染前**自动嵌 data URI**
> （无独立嵌图工具、无业务域特判）。约束见 [`docs/TAKUMI_HTML_GUIDE.md`](../../../../docs/TAKUMI_HTML_GUIDE.md)。
> 插件侧直接调 `render_html_to_bytes` 时仍需自行 data URI（自动嵌仅在 AI 工具路径）。

```python
from gsuid_core.utils.html_render import (
    render_html_to_bytes,
    render_md_to_bytes,
    render_text_to_bytes,
)

async def render_report(stats: dict) -> bytes:
    md = f"""
# 今日早报

- 在线用户：**{stats['users']}**
- 今日查询：{stats['queries']}
- 错误数：{stats['errors']}
"""
    return await render_md_to_bytes(md=md, max_width=720)


async def render_dashboard(html: str) -> bytes:
    return await render_html_to_bytes(
        html,
        max_width=800,
        dpi=96,
        default_font_size=14,
        font_name="sans-serif",
        image_format="png",
        lang="zh",
    )
```

`pyproject.toml` 中显式声明依赖：
```toml
dependencies = ["pytakumi>=0.1.0"]
```

框架会自动注册内置 `MiSans` 中文字体；一般插件无需再管 fontconfig。

#### 9.3.1 注册自定义字体

`pytakumi` 不读取系统字体与 CSS `@font-face`。插件需使用自定义字体（TTF / OTF / WOFF / WOFF2 / TTC）时，调用公开接口 `register_html_font` 增量挂载到共享渲染器，**严禁**调用私有 `_ensure_renderer` 或绕过封装裸调 `pytakumi.html_to_pic`。该接口是新增能力，需要兼容旧 Core 时先 `try/except ImportError` 探测。

```python
from pathlib import Path
from gsuid_core.utils.html_render import register_html_font, render_html_to_bytes

FONT_DIR = Path(__file__).resolve().parent / "assets"

# 静态多字重字体：同一 name 按 weight / style 分别注册；可变字体不要传 weight
register_html_font(FONT_DIR / "Card-Regular.ttf", name="MyPlugin-CardFont", weight=400, style="normal", plugin="MyPlugin")
register_html_font(FONT_DIR / "Card-Bold.ttf", name="MyPlugin-CardFont", weight=700, style="normal", plugin="MyPlugin")

async def render_card(html: str) -> bytes:
    return await render_html_to_bytes(
        html,
        max_width=800,
        font_families=["MyPlugin-CardFont"],  # 末尾自动保底 MiSans 与 Twemoji Mozilla
    )
```

注意事项：
- `plugin` 必须与 `Plugins(name=...)` 或插件目录名一致，否则热重载无法按名注销；建议为自定义 `name` 加插件前缀。
- 同键同字节由多插件重复注册时共享一份注册；跨插件同一 `(name, weight, style)` 下字节不同会拒绝覆盖并记 warning，同族不同字重/样式可以共存。
- 传入 `plugin` 后，热重载仅移除本插件归属，最后一个持有者清理后才重建；卸载插件不会 unload 运行中的代码，字体随进程重启释放。多插件共用同一字体时应各自登记，不要跨插件隐式依赖。
- 禁止使用框架保留名 `MiSans`、`Mono`、`Twemoji Mozilla`，也不能用 CSS 通用族名 `sans-serif` / `serif` / `monospace`（`name=None` 时同样校验内嵌家族名）。
- 返回 `False` 表示字体无法解析、与其他插件撞键异字节或 pytakumi 缺失；保留名、通用族名与非法参数抛 `ValueError`。
- `font_families` 同样适用于 `render_md_to_bytes` / `render_text_to_bytes`；`get_registered_html_fonts()` 可查看当前注册表。
- 字体文件随插件包分发（放插件目录，不要放 `data/` 或临时目录）；通常无需手动 `unregister_html_fonts()`，热重载会按 `plugin` 自动注销。

## 9.4 playwright 范式（兜底）

只在 PIL / pytakumi 都不够用时才上 playwright（K 线 / 云图 / Plotly / ECharts 等）。
参考 `SayuStock/SayuStock/utils/image.py`：

```python
from pathlib import Path
from playwright.async_api import async_playwright
from gsuid_core.utils.image.convert import convert_img

async def render_image_by_pw(html_path: Path, w: int = 1920, h: int = 1080, scale: int = 2) -> bytes:
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={"width": w, "height": h},
            device_scale_factor=scale,
        )
        page = await context.new_page()
        await page.goto(html_path.absolute().as_uri())
        await page.wait_for_selector(".plot-container")     # 等关键元素就绪
        png_bytes = await page.screenshot(type="png")
        await browser.close()
        return await convert_img(png_bytes)
```

`pyproject.toml`：
```toml
dependencies = ["playwright>=1.49.0"]
```

**README 中必须显式说明**：
```
首次使用需运行：playwright install chromium
否则 launch() 会报"找不到 chromium"。
```

## 9.5 `convert_img`：所有发图前的最后一步

无论用哪种渲染方式，**最终发送给 `bot.send()` 的字节流都应过一次 `convert_img`**：

```python
from gsuid_core.utils.image.convert import convert_img

result = await convert_img(pil_image)   # PIL.Image / bytes / Path 都可以
await bot.send(result)
```

`convert_img` 会按框架配置做"是否转 base64""是否压缩""是否上传 RM"等统一处理，避免不同
平台适配器对裸 bytes 的兼容问题。

## 9.6 AI 出图路径：`render_chart_spec` + 自由 HTML

插件面板仍走上面的 PIL / pytakumi / playwright 三档。**主人格资料图**不走插件绘图函数，
而是 `create_subagent(render_agent)` → `render_chart_spec`（声明式 SVG）嵌进
`render_html_to_image`。渲染引擎无 JS，不要在插件里为「AI 信息图」拉 playwright
只为画柱状图。

编码约定（与业务域无关）：

- 多实体对比用 `series=[{name, data}]` + 图例，不要把身份写进单柱 label。
- 有正负含义才 `signed`；升/降色不得同时当系列身份。
- 缺测点断线，禁止补 0。

详见 [`docs/TAKUMI_HTML_GUIDE.md`](../../../../docs/TAKUMI_HTML_GUIDE.md) §8.5、
[`.agents/skills/gscore-ai-core-api/references/07-builtin-tools.md`](../../gscore-ai-core-api/references/07-builtin-tools.md) `render_chart_spec`。
