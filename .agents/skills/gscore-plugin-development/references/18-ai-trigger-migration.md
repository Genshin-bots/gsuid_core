# 十八、触发器 → AI 工具改造指南（`to_ai` 批量改造）

> 阅读本章前请先掌握 [十、`to_ai` 与 `ai_return`](./10-ai-to-ai-and-ai-return.md) 与 [十四、能力代理画像](./14-ai-capability-profile.md)。

## 18.1 改造目标与三层架构

将现有插件的 `@sv.on_xxx(...)` 触发器无损扩展为同时支持**用户直接发命令**（原逻辑零改动）与 **AI Tool Call 调用**。完整改造包含两到三层：

1. **触发器层（必做）**：在 `@sv.on_xxx(...)` 补充 `to_ai="..."`（必要时配 `covers` / `aliases` / `background=True`）。
2. **数据/渲染层（出图或直接 `return` 必做）**：下钻调用链，在**原始数据已拿到、图片尚未渲染前**调用 `_ai_return_xxx(raw_data)` 向 AI 注入结构化文本摘要。
3. **能力代理层（专业业务域必做）**：金融、游戏数据、天气、运维、多步研报等插件在启动入口调用 `register_agent_node(AgentNode(...))` 注册无人格专职代理，供 Kanban 任务树与 `create_subagent(agent_profile="...")` 调度。

---

## 18.2 核心机制速查

### 18.2.1 `to_ai`、`ai_return` 与 `MockBot` 协作关系

- **`to_ai`**：AI 看到的工具 docstring，决定何时调用及如何构造 `text` 参数（多关键词元组触发器还会自动暴露可选 `command: Literal[...]` 参数）。
- **`ai_return(text)`**（`from gsuid_core.ai_core.trigger_bridge import ai_return`）：AI 调用时收集文本并入工具返回值；用户直接发命令时为空操作，完全透明。
- **`MockBot` 自动代理 `bot.send`**：AI 调用时 `bot` 被替换为 `MockBot`，不直接向群内发消息，而是逐段收集返回给 AI，由 AI 决定是否调 `send_message_by_ai(image_ids=..., file_ids=...)` 出站。

| 触发器发送方式 | `MockBot` 自动行为 | 是否需要 `ai_return()` |
|----------------|-------------------|------------------------|
| `bot.send(str)` 纯文字 | 自动收集文字作为工具返回值 | ❌ 不需要（切勿重复注入） |
| `bot.send(bytes)` / `MessageSegment.image(...)` / `"base64://..."` / `"http(s)://..."` | `RM.register()` 登记并返回 `img_xxx` 资源 ID | ✅ **需要**（提取渲染所用的关键数值摘要给 AI 解读） |
| `bot.send(MessageSegment.file(path, name))` | ≤10MB 经 `RM.register_file()` 登记 `fil_xxx` ID（超限记提示） | ⚠️ 文件内容需 AI 概述时补充摘要 |
| `bot.send([text_seg, image_seg])` 多段混合列表 | **逐段收集**：媒体登记 `img_`/`fil_` ID，文字段拼合回传 AI | ⚠️ 若文字段仅为简短标题而核心数值在图内，仍需 `ai_return()` |
| 函数直接 `return "..."` 不经 `bot.send` | 不经过 `MockBot.send` | ✅ **需要** |

---

## 18.3 标准改造流程（Step 0 – Step 4）

### Step 0：全局盘点与前置准备

1. **批量扫描触发器**：正则搜索 `\.on_(command|prefix|suffix|keyword|fullmatch|regex|file|message)\(`，按模块分组改造。
2. **清理重复 `@ai_tools`**：搜索插件内已有 `@ai_tools`；若与触发器功能重叠，删除手动 `@ai_tools` 保留 `to_ai` 版本（一份代码双端复用）。
3. **确认插件真实前缀**：调用 `get_plugin_prefixs("插件名")` / `get_plugin_available_prefix("插件名")` 核实前缀（如 `"gs"` 或 `""`），`to_ai` 示例必须写真实前缀，禁止臆造 `/命令`。
4. **评估并注册 `AgentNode` 画像**：若插件包含一组需组合调用的专业工具（如行情+估值+云图+VIX），按 [§14](./14-ai-capability-profile.md) 在启动模块调 `register_agent_node(AgentNode(...))`（`prompt` 纯职能无人格、交付边界交框架自动叠加、`tool_names` 只列业务工具、主人格共用的只读工具加入 `shared_tool_names`）。仅含一两个独立查询或纯娱乐命令的小插件无需注册画像。

### Step 1：梳理各触发器输入契约

对每个触发器确认：命令词（单串或元组）、触发器类型、函数实际查询的数据及 `ev.text` / `ev.regex_dict` 的参数解析格式。

### Step 2：按触发器类型编写 `to_ai` docstring

**标准模板（建议 5–15 行）**：

```text
<一句话功能描述，≤18字，不加句号，标明所属游戏或业务模块>

<适用场景：覆盖用户常见自然语言问法>

Args:
    text: <参数格式、可选前缀/分隔符及 2–3 个具体示例；无参写"无需参数，留空即可">
```

> 第一行摘要与第二段场景之间**必须留空行**。耗时超过 5 秒的查询建议同时在装饰器加 `background=True`，并补充 `covers=[...]` 与带领域前缀的 `aliases=[...]` 提升跨措辞召回。

**8 类触发器 `text` 参数差异**：

| 装饰器 | `ev.text` 语义 | `to_ai` 写法要点 |
|--------|----------------|------------------|
| `on_command` / `on_prefix` | 命令词/前缀**之后**的参数 | 说明后续参数格式与示例（如 `"日k 证券ETF"`、角色名） |
| `on_fullmatch` | 空串 | `Args: text` 写 `"无需参数，留空即可"` |
| `on_suffix` | 后缀词**之前**的内容 | 说明后缀前的对象名（如 `"怎么样"` 前的角色/装备名） |
| `on_keyword` | 整条原始消息（含关键字） | 说明完整消息格式，或注明无需额外参数留空 |
| `on_regex` | 整条匹配正则的消息 | 说明满足正则捕获组的完整格式示例（如 `"123456789的uid"`） |
| `on_file` / `on_message` | 文件事件 / 全局通配消息 | **通常不加 `to_ai`**（AI 无法构造文件输入；`on_message` 过于宽泛） |

### Step 3：逐层下钻调用链，定位数据层注入点（核心步骤）

> **⚠️ 严禁只看触发器表层函数**：触发器函数通常仅调用 `render_xxx()`，真正拉取 API 数据并送入绘图的逻辑往往在第 2–4 层子函数中。编码 Agent 必须逐层打开被调函数追踪到底，绝不能停在表层漏写 `ai_return()`。

```text
send_xxx(bot, ev)                 # 第 1 层：触发器入口（保持原样不改）
  └── render_xxx(code)            # 第 2 层：编排取数与绘图
        ├── raw = await fetch()   # 第 3 层：拿到原始业务数据
        ├── _ai_return_xxx(raw)   # ✅ 精确注入点：数据已就绪、绘图尚未执行
        └── build_chart(raw)      # 第 4 层：PIL / pytakumi / playwright 渲染成图
```

- **提取要素**：对照绘图函数实际消费的字段，提取名称、核心指标、涨跌/等级/命座/排行榜前 N 项及空数据错误提示（如 `ai_return("错误：未查到对应标的")`）。

### Step 4：编写 `_ai_return_xxx()` 辅助函数

`_ai_return_xxx()` 是 GsCore 插件规范中**唯一允许使用 `try/except` 兜底**的位置（观测性代码失败只打 `logger.warning`，绝不阻断正常出图）：

```python
from typing import TypedDict

from gsuid_core.ai_core.trigger_bridge import ai_return
from gsuid_core.logger import logger


class CharSummary(TypedDict, total=False):
    level: int
    constellation: int


def _ai_return_char(char_data: CharSummary, char_name: str) -> None:
    """提取角色核心数值返回给 AI 解读。"""
    try:
        level = char_data["level"] if "level" in char_data else "N/A"
        const = char_data["constellation"] if "constellation" in char_data else 0
        ai_return(f"【{char_name} 角色数据】等级: {level} | 命座: {const}命")
    except Exception as e:
        logger.warning(f"[MyGameUID] ai_return 提取失败: {e}")
```

---

## 18.4 完整改造示例

### 18.4.1 股票插件（触发器层 + 多分支渲染层注入）

```python
# 1. 触发器层（原函数体零修改）
@sv.on_command(
    ("大盘云图",),
    to_ai="""查看A股大盘板块涨跌云图

    当用户询问大盘行情、市场整体表现、行业板块涨跌分布或热力图时调用。

    Args:
        text: 可选板块筛选条件，留空显示全市场，例如 ""、"医药"、"科技"
    """,
)
async def send_cloudmap_img(bot: Bot, ev: Event):
    im = await render_html("大盘云图", ev.text.strip())
    await bot.send(im)


@sv.on_command(
    ("个股",),
    to_ai="""查询股票或ETF的K线图与分时图

    当用户询问某只股票/ETF走势、分时图、日K/周K/月K时调用，支持多标的对比。

    Args:
        text: "[周期前缀] 股票名称或代码"，无前缀默认分时图
              例如 "证券ETF"、"日k 证券ETF"、"周k 白酒ETF"、"证券ETF 白酒ETF"
    """,
)
async def send_stock_img(bot: Bot, ev: Event):
    content = ev.text.strip().lower()
    if not content:
        return await bot.send("请后跟股票代码使用，例如：个股 证券ETF")
    im = await render_html("A股", content)
    await bot.send(im)
```

```python
# 2. 渲染/数据层（多分支共享入口，按分支注入对应摘要）
from typing import TypedDict

from gsuid_core.ai_core.trigger_bridge import ai_return


class StockRow(TypedDict, total=False):
    f3: float | str
    f14: str


class CloudmapPayload(TypedDict, total=False):
    diff: list[StockRow]


class MarketResponse(TypedDict, total=False):
    data: CloudmapPayload


async def render_html(market: str, sector: str):
    raw_data = await get_market_data(market, sector)
    if sector == "single-stock":
        _ai_return_single_stock(raw_data)
        fig = await to_single_fig(raw_data)
    elif sector.startswith("single-stock-kline"):
        _ai_return_kline(raw_data, sector)
        fig = await to_single_fig_kline(raw_data)
    else:
        _ai_return_cloudmap(raw_data, market)
        fig = await to_fig(raw_data, market, sector)
    return await render_fig_bytes(fig)


def _ai_return_cloudmap(raw_data: MarketResponse, market: str) -> None:
    try:
        data = raw_data["data"] if "data" in raw_data else {}
        diff = data["diff"] if "diff" in data else []
        valid = [i for i in diff if "f3" in i and i["f3"] != "-" and "f14" in i]
        if not valid:
            return
        valid.sort(key=lambda x: float(x["f3"]), reverse=True)
        top = "、".join(f"{i['f14']}({i['f3']}%)" for i in valid[:5])
        bot_5 = "、".join(f"{i['f14']}({i['f3']}%)" for i in valid[-5:])
        up = sum(1 for i in valid if float(i["f3"]) > 0)
        dn = sum(1 for i in valid if float(i["f3"]) < 0)
        ai_return(f"【{market}涨跌分布】领涨: {top} | 领跌: {bot_5} | 上涨{up}/下跌{dn}/平盘{len(valid) - up - dn}")
    except Exception as e:
        logger.warning(f"[SayuStock] ai_return 云图提取失败: {e}")
```

### 18.4.2 纯文本写操作（绑定/设置类，无需 `ai_return`）

```python
@sv.on_command(
    ("绑定", "bind"),
    to_ai="""绑定游戏UID到当前账号

    当用户说"帮我绑定UID"、"我的uid是xxx"时调用。

    Args:
        text: 纯数字游戏 UID，例如 "123456789"
    """,
)
async def bind_uid(bot: Bot, ev: Event):
    uid = ev.text.strip()
    if not uid.isdigit():
        return await bot.send("UID 格式不正确，请输入纯数字")
    await GameDB.bind_uid(ev.user_id, uid)
    await bot.send(f"✅ 已成功绑定 UID: {uid}")  # MockBot 自动拦截回传 AI，无需 ai_return
```

---

## 18.5 不应添加 `to_ai` 的触发器

| 触发器类型 | 不改造原因 |
|------------|------------|
| 管理员/主人运维命令（重载、清缓存、更新） | 危险操作且普通用户调用必报权限不足（框架在召回与执行双层实时校验 `min(sv.pm, plugin.pm)`） |
| 依赖 `bot.receive_resp()` 多轮交互的命令 | AI 上下文中 `receive_resp` 恒返回 `None`，会话流程无法推进 |
| `on_file` 文件上传接收器 / 宽泛 `on_message` | AI 无法构造文件事件；全局通配器不具备明确工具语义 |

---

## 18.6 验收检查清单

- [ ] **去重与前缀**：已移除与 `to_ai` 功能重复的手动 `@ai_tools`；`to_ai` 内命令示例与 `get_plugin_prefixs()` 真实前缀一致。
- [ ] **能力代理配套**：多步专业业务插件已用 `register_agent_node(AgentNode(...))` 注册无人格节点，共用只读工具已列入 `shared_tool_names`。
- [ ] **Docstring 质量**：首行 ≤18 字无句号且带业务域名称，次行空行，各触发器类型（`fullmatch` 留空、`suffix` 前置词、`regex` 完整串）参数说明准确。
- [ ] **调用链深层注入**：已追踪至第 2–4 层取数完成、渲染之前的精确位置注入 `_ai_return_xxx()`；辅助函数包裹 `try/except` 仅记 `logger.warning`；纯文字 `bot.send(str)` 未重复调 `ai_return()`；原触发器函数签名与主逻辑零破坏。

---

## 18.7 常见问题速答

- **前置校验报错（如未绑定 UID）需要特殊适配吗？** 不需要，`await bot.send("请先绑定UID")` 会被 `MockBot` 自动收集告知 AI。
- **多个触发器共用同一渲染函数怎么办？** 只需在该渲染函数内按分支调用对应 `_ai_return_xxx()`，所有上游触发器自动生效；若存在图片缓存命中提前返回分支，应在缓存返回前或缓存元数据旁一并补齐摘要。
- **为什么有了 `to_ai` 还要注册 `AgentNode`？** `to_ai` 仅暴露单步工具；复杂多步任务由 Kanban 的 `evaluate_agent_mesh_capability` 评估专域覆盖，未注册专业节点时高风险专业域会触发诚实底线拒绝给出建议。
