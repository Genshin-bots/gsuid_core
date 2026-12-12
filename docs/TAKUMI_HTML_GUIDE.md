# TAKUMI_HTML_GUIDE

> 面向 agent 的 Takumi / pytakumi HTML 写作指南。
>
> 目标：让 agent 生成的 HTML 能被本项目稳定渲染成适合 IM 发送的图片。
>
> 最后验证：2026-08-23，项目内置 `MiSansVF.ttf`（wght 150–700）+ `TwemojiMozilla-colr.woff2`（emoji 回退）。

---

## 1. 心智模型：Takumi 不是浏览器

Takumi / pytakumi 是一个「HTML/CSS → 位图」的离线渲染引擎，适合把结构化内容渲染成图片发送到 IM。

它不是 Chromium / WebView：

- 没有 JavaScript。
- 没有浏览器扩展 CSSOM。
- 不能指望完整浏览器排版行为。
- 不会自动使用系统字体；只有显式注册到 `Renderer` 的字体可用。
- 渲染结果受已注册字体、已验证 CSS 能力、项目封装参数影响。

因此，写 HTML 时要把它当成一个「支持 Flexbox 的静态海报排版引擎」，而不是浏览器。

---

## 2. 项目渲染入口：优先使用封装，不要裸调 pytakumi

项目中已有共享渲染器，会注册：

- `MiSans`：中文主字体，来自 `gsuid_core/utils/fonts/MiSansVF.ttf`（可变字体；**不要**再注册静态 Bold 同名抢档）。
- `Twemoji Mozilla`：emoji COLR 回退脸（`TwemojiMozilla-colr.woff2`）。引擎 `font_families` 为 MiSans 再 emoji；**不要** `subset_of` 挂到 MiSans。
- `Mono`：等宽字体，自动查找 Consolas / Cascadia Mono / Menlo / DejaVu Sans Mono 等；找不到时回退 MiSans。

所以中文内容必须走项目封装，否则可能出现中文豆腐块、缺字或代码不等宽。

### 2.1 常用 API

```python
from gsuid_core.utils.html_render import (
    register_html_font,
    render_html_to_bytes,
    render_md_to_bytes,
    render_text_to_bytes,
)
```

#### HTML → 图片

```python
img: bytes = await render_html_to_bytes(
    html,
    max_width=720,          # IM 卡片推荐 640~800
    dpi=96,                 # 需要更清晰可用 192，相当于 2x
    default_font_size=14,   # 裸 HTML 片段建议 14+
    allow_refit=True,       # 高度随内容自适应
    image_format="png",
    lang="zh",
)
```

#### Markdown → 图片

```python
img = await render_md_to_bytes(md, max_width=720)
```

#### 纯文本 → 图片

```python
img = await render_text_to_bytes(text, max_width=720)
```

---

## 3. 优先使用 IM 模板

如果内容属于常见卡片类型，优先使用：

```python
from gsuid_core.utils.html_render import im_templates
```

可用模板：

| 模板 | 适合场景 |
|---|---|
| `summary_card` | 总结、复盘、要点列表 |
| `ranking_card` | 排行榜、Top N |
| `comparison_card` | 方案对比、功能对比 |
| `quote_card` | 引用、评价、金句 |
| `metrics_card` | 指标面板、数据统计 |
| `notice_card` | 公告、通知、风险提示 |
| `steps_card` | 步骤、流程、操作指引 |
| `code_card` | 代码片段、日志片段 |

示例：

```python
from gsuid_core.utils.html_render.im_templates import render_summary_card

img = await render_summary_card(
    title="今日要点",
    points=[
        "完成 pytakumi 迁移",
        "回归测试全部通过",
    ],
    footer="Mavis · 2026-07-28",
)
```

只有当现有模板不能表达内容时，再手写 HTML。

---

## 4. 推荐 HTML 骨架

手写 HTML 时，使用完整文档结构 + `<style>`：

```html
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      width: 100%;
      background: linear-gradient(180deg, #101828 0%, #141d30 100%);
      font-family: "MiSans", "PingFang SC", "Microsoft YaHei", "Noto Sans SC", sans-serif;
      color: #e9eef7;
    }
    /* 暗底标题必须显式浅色，勿只写字号靠继承 */
    h1, h2, .title, .headline, .section-title {
      color: #edf4ff;
      font-weight: 630;
    }
    .card {
      width: 100%;
      padding: 32px;
    }
  </style>
</head>
<body>
  <div class="card">
    内容
  </div>
</body>
</html>
```

说明：

- `body { width: 100%; }` 会占满 `render_html_to_bytes(max_width=...)` 指定的宽度。
- `allow_refit=True` 时高度按内容自适应，适合 IM 长图。
- 用户内容必须 HTML 转义：

```python
import html
safe = html.escape(user_text, quote=True)
```

---

## 5. 已验证支持的 CSS 能力

以下能力在 `pytakumi==0.1.0` 下经过实际渲染验证。

### 5.1 布局

推荐程度：`flexbox > grid > inline-block`。

| 能力 | 状态 | 建议 |
|---|---:|---|
| `display:flex` | ✅ | 首选布局方式 |
| `flex-direction:row/column` | ✅ | 行、列都可以 |
| `justify-content` | ✅ | 主轴对齐 |
| `align-items` | ✅ | 交叉轴对齐 |
| `flex:1` | ✅ | 自适应剩余空间 |
| `gap` | ✅ | 推荐代替 margin 做间距 |
| `flex-wrap` | ✅ | 可用于标签流 |
| `display:grid` | ✅ | 基础 `grid-template-columns` 可用，但卡片仍建议 flex |
| `display:inline-block` | ✅ | 可用于行内块 |
| `position:relative` | ✅ | 常用 |
| `position:absolute` | ✅ | 可用于角标、装饰 |
| `display:none` | ✅ | 可隐藏元素 |

### 5.2 尺寸

| 能力 | 状态 |
|---|---:|
| `width` / `height` | ✅ |
| 百分比宽度，如 `width:50%` | ✅ |
| `min-width` / `max-width` | ✅ |
| `min-height` / `max-height` | ✅ |
| `box-sizing:border-box` | ✅，强烈建议全局设置 |

### 5.3 间距、边框、圆角、裁剪

| 能力 | 状态 |
|---|---:|
| `padding` | ✅ |
| `margin` | ✅ |
| `border` | ✅ |
| `border-bottom` 等单边边框 | ✅ |
| `border-style:dashed` | ✅ |
| `border-radius` | ✅ |
| `overflow:hidden` | ⚠️ 容器有 `border-radius`（≥1px）时才裁切；没有圆角，子元素会画到容器外 |

### 5.4 背景与视觉效果

| 能力 | 状态 |
|---|---:|
| 纯色背景 | ✅ |
| `linear-gradient` | ✅ |
| `radial-gradient` | ✅ |
| `box-shadow` | ✅ |
| `text-shadow` | ✅ |
| `opacity` | ✅ |
| `transform:rotate(...)` | ✅ |

### 5.5 文字排版

| 能力 | 状态 |
|---|---:|
| `font-family` | ✅，但只能使用已注册字体 |
| `font-size` | ✅ |
| `font-weight` | ✅，驱动 VF `wght` 轴（本项目 MiSans 轴 150–700，800/900 不会更粗） |
| `font-variation-settings` | ✅，如 `"wght" 330` |
| `line-height` | ✅ |
| `letter-spacing` | ✅ |
| `text-transform:uppercase` | ✅ |
| `text-align:left/center/right` | ✅ |
| `text-decoration:underline` | ✅ |
| `text-decoration:line-through` | ✅ |
| `white-space:pre-wrap` | ✅，代码块必备 |
| `word-break:break-word` | ✅ |
| `overflow-wrap:anywhere` | ✅ |

### 5.6 其他元素

| 能力 | 状态 |
|---|---:|
| `<img src="data:image/png;base64,...">` | ✅ |
| `object-fit:cover` | ✅，居中裁切；`object-position` 不支持 |
| `aspect-ratio` | ✅ |
| `<br>` | ✅ |
| `<hr>` | ✅ |
| `<style>` 标签 | ✅ |
| CSS variables，如 `var(--accent)` | ✅ |

---

## 6. 不支持或不要用的能力

### 6.1 表格：写原生 `<table>` / GFM 表，不要手写 `display:table`

布局引擎本身**没有** CSS table 模型（`display:table` / `table-row` / `table-cell` 不会形成真正列对齐）。

但 **pytakumi 支持表格内容**：

- Markdown：`md_to_pic` / GFM `| ... |` 表会经 `rewrite_tables_for_takumi` 改成 `.md-table` flex 网格
- HTML：`render_html_to_image` 对原生 `<table>` 同样改写并注入最小 flex 样式

**推荐**（让库改写）：

```html
<table>
  <tr><th>名称</th><th>涨跌</th></tr>
  <tr><td>长江电力</td><td>+5.48%</td></tr>
</table>
```

**不要**手写 CSS table 布局：

```html
<div style="display:table">
  <div style="display:table-row">
    <div style="display:table-cell">A</div>
  </div>
</div>
```

若自己用 flex 画表也可以，与库改写二选一即可。

### 6.2 不要用 float

`float` 实测不会产生文字环绕，可能导致重叠。

不要用：

```html
<div style="float:left;width:70px;height:70px"></div>
<p>文字环绕</p>
```

应该用 flex：

```html
<div style="display:flex;gap:12px;align-items:flex-start">
  <div style="width:70px;height:70px;flex:none"></div>
  <div>文字内容</div>
</div>
```

### 6.3 不要依赖原生列表标记

`<ul>` / `<ol>` 的 bullet 和数字标记实测不会渲染，只有缩进。

不要依赖：

```html
<ul>
  <li>项目 A</li>
  <li>项目 B</li>
</ul>
```

应该自己画 bullet：

```html
<div style="display:flex;flex-direction:column;gap:10px">
  <div style="display:flex;gap:10px;align-items:flex-start">
    <div style="color:#3ec9a7;line-height:1.5">●</div>
    <div>项目 A</div>
  </div>
  <div style="display:flex;gap:10px;align-items:flex-start">
    <div style="color:#3ec9a7;line-height:1.5">●</div>
    <div>项目 B</div>
  </div>
</div>
```

### 6.4 不要依赖伪元素排版

`::before` / `::after` 的 `content` 可能渲染，但顺序和排版不稳定。需要前缀、角标、装饰时，用真实 DOM 节点 + flex / absolute。

### 6.5 不要使用外部资源（脚本 / 样式）

不要依赖：

- `<script>`
- `<link rel="stylesheet">`
- `@import`
- 浏览器插件能力

样式写在内联 `style` 属性或 `<style>` 标签中。

**图片例外（AI 出图路径）**：经 `render_html_to_image` 时，引擎会在渲染前把
`<img src>` / CSS `url(...)` 中的 `https://`、`icon:prefix/name`、`img_`、`res_` **自动嵌成
data URI**，agent **一次写完 HTML 即可**，不必先手动转 data URI。裸调 `render_html_to_bytes`
（插件代码路径）仍需自行提供 data URI。

---

## 7. 字体与字符

### 7.1 中文字体

正文必须使用包含 `MiSans` 的字体栈：

```css
font-family: "MiSans", "PingFang SC", "Microsoft YaHei", "Noto Sans SC", sans-serif;
```

项目封装会自动把 `MiSans` 加入 `font_families`，但 CSS 里也建议显式写上。

共享 Renderer 的中文主脸**只**注册这一张 VF，且 **不传** `weight=`（否则整张钉死）。
不要同时注册 `MiSans-Bold.ttf` 为 `"MiSans"`，否则 700 档会被静态面短路。
插件自定义字体不影响内置脸，注册方式见 §7.5。

### 7.2 字重表（MiSans VF）

轴范围 **150–700**（不是 CSS 标准 100–900）。官方实例：Regular=330，Semibold=520，Bold=630，Heavy=700。

| 角色 | `font-weight` | 说明 |
|---|---|---|
| 正文 | 330 或 400 | 400 介于 Medium 与 Demibold，比官方 Regular 略粗 |
| 小节 / badge | 520 | Semibold |
| 标题 h1/h2 | 630 | 官方 Bold |
| 超大数字 / 强调 | 700 | 轴顶 Heavy |

`font-weight: 800` / `900` 会被夹到 700，**不会更黑**。精确打官方实例可用：

```css
font-variation-settings: "wght" 330;
```

### 7.3 等宽字体

代码块使用项目注册的 `Mono`：

```css
font-family: "Mono", "JetBrains Mono", Consolas, Menlo, monospace;
white-space: pre-wrap;
```

示例：

```html
<pre style="
  font-family:'Mono',Consolas,Menlo,monospace;
  white-space:pre-wrap;
  background:#0f1626;
  border:1px solid #2b3850;
  border-radius:12px;
  padding:16px;
  color:#dbe4f5;
  font-size:13px;
  line-height:1.55;
">print("hello")</pre>
```

### 7.4 安全符号

MiSans 对部分符号覆盖不完整。优先：

```text
✓ ✕ × → ← ↑ ↓ ● ○ ◆ ★ · — ｜
```

`✗` / `✘` / `▸` 在 MiSans 里没有字形；模板层会把 `✗` / `✘` 归一化成 `✕`。
emoji（☔⚠📌 等）走 `Twemoji Mozilla` 回退脸；图标仍优先 `icon:mdi`。

### 7.5 插件注册自定义字体

插件需要专用字体时，调用 `register_html_font` 向共享渲染器增量注册，不要裸调 `pytakumi` 或私有 `_ensure_renderer`。该接口是新增能力，需要兼容旧 Core 时先 `try/except ImportError` 探测。

```python
from pathlib import Path
from gsuid_core.utils.html_render import register_html_font, render_html_to_bytes

FONT_DIR = Path(__file__).resolve().parent / "assets"
register_html_font(FONT_DIR / "Brand-Regular.ttf", name="MyPlugin-BrandSans", weight=400, style="normal", plugin="MyPlugin")
register_html_font(FONT_DIR / "Brand-Bold.ttf", name="MyPlugin-BrandSans", weight=700, style="normal", plugin="MyPlugin")

img = await render_html_to_bytes(
    html,
    max_width=800,
    font_families=["MyPlugin-BrandSans"],
)
```

约束：

- 不可用保留名 `MiSans`、`Mono`、`Twemoji Mozilla`，也不能用 CSS 通用族名 `sans-serif` / `serif` / `monospace`；`name=None` 时会校验字体内嵌家族名。
- `plugin` 必须与 `Plugins(name=...)` 或插件目录名一致，否则热重载无法按名注销；建议为自定义 `name` 加插件前缀（如 `MyPlugin-Sans`）。
- 不同插件在同一 `(name, weight, style)` 下注册不同字体文件时，框架会拒绝覆盖既有字体并打 warning；同族不同字重/样式可以共存。
- 多个插件共用同一字体文件时应各自调用 `register_html_font(..., plugin=...)`，不要隐式依赖其他插件；框架按引用计数共享一份注册，仅最后一方热重载后清理。
- 热重载会自动清理本插件归属；卸载插件不会 unload 运行中的代码，字体随进程重启释放。
- 返回 `False` 表示字体无法解析、与其他插件撞键异字节或 pytakumi 缺失；保留名、通用族名与非法参数抛 `ValueError`。
- `font_families` 同样适用于 `render_md_to_bytes` / `render_text_to_bytes`。
- `get_registered_html_fonts()` 可查看当前注册表；通常不需要手动调 `unregister_html_fonts()`，热重载会按 `plugin` 自动注销。
- 字体文件随插件包分发（放插件目录，不要放 `data/` 或临时目录）。
- 静态拆分字重按同一 `name` 分别传 `weight` 与 `style`（`normal` / `italic` / `oblique`）；可变字体不传 `weight`。
- 多个自定义字体叠加时通过 `font_families=[...]` 指定回退顺序，末尾仍自动保底 `MiSans` 与 `Twemoji Mozilla`。

---

## 8. 常见坑

### 8.1 空 HTML + 自适应高度会报错

如果 HTML 实际高度为 0，pytakumi 可能抛：

```text
RuntimeError: Invalid viewport: width or height cannot be 0
```

解决：

- 不要渲染空内容。
- 给根容器 `min-height`。
- 渲染前检查内容是否为空。

### 8.2 不要直接 `from pytakumi import html_to_pic`

业务代码直接裸调 pytakumi 会绕过项目共享 Renderer，导致：

- 中文没有注册 MiSans。
- 代码块没有注册 Mono。
- 字体缓存无法复用。

测试或探针脚本可以裸调，但项目业务路径应使用：

```python
from gsuid_core.utils.html_render import render_html_to_bytes
```

### 8.3 不要假设安装了 dev 版功能

例如 `rewrite_tables_for_takumi` 可能只存在于 pytakumi 源码仓库，不一定存在于已安装的 `pytakumi==0.1.0`。

代码中如使用可选功能，必须做能力探测或 try/except 降级。

### 8.3.1 照片要放进带圆角的容器，并让 img 绝对铺满

下面三条在 Takumi 里都会出问题：

- `background-image` 放照片：即使容器有圆角和 `overflow:hidden`，图也会画出容器外。
- 裸 `<img>` 写 `margin` 或固定 `height`：margin 被忽略，或留下空白。
- 容器里有绝对定位的兄弟元素（遮罩、角标）时，文档流里 img 的 `height:100%` 不生效，
  图按原始比例排版，下方露出底色。

照片槽位写法：

```css
.cover{position:relative;height:250px;overflow:hidden;border-radius:12px;}
.cover img{position:absolute;left:0;top:0;width:100%;height:100%;object-fit:cover;}
```

`render_html_to_image` 用到 `gs-` 类时注入的组件库（`render_kit.py`）已经按这个写法处理，
包括 `gs-split-media`、`gs-thumb sm`、`gs-avatar lg` 这些照片槽位。
离线检查 8 种版式的效果：`uv run python eval/manual/render_layout_gallery.py`。
flex 行里 `flex:1` 的文字列要写 `min-width:0`，否则图片的原始宽度会把这一列撑出卡片。

### 8.4 IM 场景不要写太小的字

聊天窗口（QQ）会按气泡宽度缩小整图。2x 栅格已经够清，糊通常是字相对画布太小。

- 逻辑宽 **800～1000**（`render_html_to_image` 硬上限 1000）。不要开 1240。
- 正文 ≥ 16px。
- 标题 ≥ 22px。
- 辅助文字 / badge ≥ 13px。
- 需要高清保持 `dpi=192`（dpr=2）即可，不要靠再加宽。
- badge 不要写 `box-sizing:border-box` + 极窄 padding（Takumi 会把字画出色块）。

### 8.5 真图表用 `render_chart_spec`，不要 CSS 色条冒充

渲染引擎无 JS。要画对比/走势/占比，先调 `render_chart_spec` 拿 `<svg>` 再嵌进 HTML。
pytakumi **丢弃 SVG `<text>`**；框架在 `render_html_to_image` 前把标注提升为 HTML 覆盖层
（`rewrite_svg_charts_for_takumi`），并去掉固定 px 宽高、按卡片栏宽 `width:100%` 缩放，
避免 2 栏布局里 640/680 宽图撑破白框。手写 SVG 同样适用。

```python
# 多实体对比：每个实体一个 series.name，不要把身份写进单柱 label
svg = await render_chart_spec(
    ctx,
    type="bar",
    signed=True,          # 仅当值有正负含义
    legend=True,
    title="阶段对比",
    series=[
        {"name": "对象甲", "data": [{"label": "近30日", "value": 2.9}, {"label": "近3月", "value": -4.2}]},
        {"name": "对象乙", "data": [{"label": "近30日", "value": 1.7}, {"label": "近3月", "value": -1.5}]},
    ],
)
```

硬规则：

- 系列身份色 ≠ 升/降色。`signed` 打开时红/绿只表示符号，图例画 `+/−`。
- 缺测点断线，禁止补 0 造成假下跌。
- 禁止把两个来源的分歧画成两根未标注的柱；源数据是点值就画点值。
- 禁止用 `.track` 扁条 / 纯 CSS 色条冒充折线或柱图。
- 类目名由工具保留（约 18 字），不要在 HTML 里再截成 8 字。

回归：`tests/test_chart_encoding_and_inflight.py`、`tests/test_svg_chart_rewrite.py`。

### 8.5.1 Mermaid

`render_html_to_bytes` 和 `render_md_to_bytes` 在交给 pytakumi 之前，把
`class="mermaid"`、`language-mermaid` 和 Markdown 的 mermaid 代码块换成 mermaid.ink 返回的 SVG。
pytakumi 不跑页面里的 mermaid.js。

mermaid.ink 连不上、超时或返回 5xx 时，这一块变成黑底红字「服务不可用」。同一页的其他内容照常出图。
语法不被接受时，红字是「这张图无法渲染」。

回归：`tests/test_mermaid_ink_render.py`。

### 8.6 修饰色被基类盖掉（class 优先级）

```css
/* 错：.item .value 特异性更高，.up/.down 永不生效 */
.item .value { color:#edf4ff; }
.up { color:#6ee7b7; }
/* 对 */
.item .value.up { color:#6ee7b7; }
.item .value.down { color:#fca5a5; }
```

### 8.7 语义色不要一页多套

同一页先定 3～4 个语义角色色并贯彻；暗底强调用浅 tint（`#fca5a5` `#6ee7b7` `#fde68a`）。
正文 / 底栏 / pill 不要各用一套互不相关的红绿金。

---

## 9. 可复制的最小卡片模板

```python
from gsuid_core.utils.html_render import render_html_to_bytes
import html

def build_card(title: str, lines: list[str]) -> str:
    safe_title = html.escape(title, quote=True)
    items = "".join(
        f'''
        <div style="display:flex;gap:10px;align-items:flex-start">
          <div style="color:#3ec9a7;line-height:1.5">●</div>
          <div style="flex:1;font-size:15px;line-height:1.55">{html.escape(line, quote=True)}</div>
        </div>
        '''
        for line in lines
    )

    return f'''
<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
* {{ box-sizing:border-box; margin:0; padding:0; }}
body {{
  width:100%;
  background:linear-gradient(180deg,#101828 0%,#141d30 100%);
  font-family:"MiSans","PingFang SC","Microsoft YaHei","Noto Sans SC",sans-serif;
  color:#e9eef7;
}}
.card {{
  width:100%;
  padding:32px;
}}
.title {{
  font-size:28px;
  font-weight:630;
  line-height:1.3;
  margin-bottom:18px;
}}
.list {{
  display:flex;
  flex-direction:column;
  gap:12px;
}}
.footer {{
  margin-top:24px;
  padding-top:14px;
  border-top:1px solid #2b3850;
  color:#6b7890;
  font-size:13px;
}}
</style>
</head>
<body>
  <div class="card">
    <div class="title">{safe_title}</div>
    <div class="list">{items}</div>
    <div class="footer">Generated by gsuid_core</div>
  </div>
</body>
</html>
'''

async def render_card(title: str, lines: list[str]) -> bytes:
    return await render_html_to_bytes(
        build_card(title, lines),
        max_width=720,
        default_font_size=15,
    )
```

---

## 10. Agent 写 HTML 前检查清单

- [ ] 是否通过 `render_html_to_bytes` / `render_html_to_image` 渲染，而不是裸调 pytakumi？
- [ ] 中文字体栈是否包含 `MiSans`，字重落在 `150–700`（正文 400、小标题 600、主标题/大数字 700；勿写 800/900）？
- [ ] 使用自定义字体时，是否在插件加载阶段 `register_html_font(..., plugin=插件名)`，并在渲染时通过 `font_families` 指定回退栈？
- [ ] 是否**禁用**了 Takumi 不支持的 `:first-child` / `:last-child`，改用 `gap` 或相邻兄弟选择器 `+`？
- [ ] 横排 flex 行中，左侧键名/标签/图标外框是否显式写了 `flex: none; white-space: nowrap`（防中文两字竖排挤压）？
- [ ] 卡片内部是否有 `padding: 20px 22px`，纵向堆叠容器是否设了 `display: flex; flex-direction: column; gap: 16px`？
- [ ] 是否避免了 `display:table`、`float`、原生 `<ul>` marker、照片用 `background-image`？
- [ ] 彩色语义图标是否使用 `icon:mdi/<name>?color=<hex>`（十六进制不带 `#`）？
- [ ] ≥3 个可比数值是否按形态选对 `render_chart_spec`（`benchmark` 胶囊对标、`levels` 非零锚定关键位阶梯、`bar`/`hbar` 正负比例柱、`line` 趋势、`donut` 环形图），且 `dark` 参数与卡片底色一致？
- [ ] 状态转移 / 架构流程图是否使用 `<pre class="mermaid">`（服务端经 `mermaid_ink` 转自适应矢量图）或结构化卡片？

---

## 11. 相关代码与测试

- 渲染封装：`gsuid_core/utils/html_render/__init__.py`
- 自定义字体注册与渲染冒烟：`tests/test_html_render_fonts.py`
- SVG 图表缩放与文字提升：`gsuid_core/utils/html_render/svg_chart_rewrite.py`
- Mermaid 矢量转换：`gsuid_core/utils/html_render/mermaid_ink.py`
- 声明式图表原语：`gsuid_core/ai_core/buildin_tools/chart_svg.py`
- 组件库与 HTML 出图工具：`gsuid_core/ai_core/buildin_tools/render_kit.py`、`gsuid_core/ai_core/buildin_tools/html_render_tools.py`
- 版式画廊实测脚本：`eval/manual/render_layout_gallery.py`
- 单元防线：`tests/test_tool_registry.py`

运行验证：

```powershell
uv run --dev pytest tests/test_tool_registry.py -q
```
