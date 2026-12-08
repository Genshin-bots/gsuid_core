# 四、触发器 → AI 工具桥接（`to_ai`）

## 4.1 概述

`to_ai` 参数允许插件开发者将现有的触发器函数自动注册为 AI 工具，无需编写重复的 `@ai_tools` 函数。AI 调用时使用 `MockBot` 拦截 `bot.send()`，将图片/消息内容收集而非真正发送，由 AI 决定是否真正发给用户。

> **⚠️ `to_ai` 与 `@ai_tools` 二选一**：同一函数不可同时使用。命令也允许用户直接触发 → `to_ai`（一份代码服务用户命令 + AI 调用）；纯 AI 内部工具 → `@ai_tools`。详见 [`gscore-plugin-development` SKILL §十、§十一](../gscore-plugin-development/SKILL.md)。

**核心模块**：[`gsuid_core/ai_core/trigger_bridge.py`](../../../gsuid_core/ai_core/trigger_bridge.py:1)

## 4.2 `to_ai` 与长耗时后台参数

在所有 `on_xxx` 装饰器（`on_meta` 除外）上支持以下 AI 工具参数（仅在 `to_ai` 非空时生效；未声明 `to_ai` 却传入 `background=True` 或非默认 `timeout` 时框架会打印警告并忽略）：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `to_ai` | `str` | `""` | 非空字符串时作为 AI 工具 docstring，自动注册到 `_TOOL_REGISTRY["by_trigger"]` |
| `covers` | `list[str] \| None` | `None` | 数据/能力覆盖面，拼入 `retrieval_text` 提升跨措辞召回 |
| `aliases` | `list[str] \| None` | `None` | 带领域前缀的同义问法，拼入 `retrieval_text` |
| `timeout` | `float \| None` | `60.0` | AI 调用该触发器的最大执行秒数（`None` 不限时）；普通用户直接发命令不受影响 |
| `background` | `bool` | `False` | 长耗时命令（如每日社区任务、全员重签、资源下载）开启后：交互主会话超 `background_grace` 自动转后台继续执行、立即释放群聊会话锁，完成后回灌主会话播报；同时自动设 `code_callable=False` |
| `background_grace` | `float` | `5.0` | `background=True` 时的同步宽限秒数；宽限内完成（如未绑定/凭据失效快速报错、任务已完成）直接同步返回给 AI |

```python
from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.models import Event

sv = SV("股票插件")

@sv.on_command(
    "个股",
    to_ai="""
    查询指定股票或ETF的K线图或分时图。
    当用户询问某只股票/ETF今天走势、分时图、日K、周K、月K时调用。

    Args:
        text: 查询内容，格式为 "[周期前缀] 股票名称或代码"
              - 无前缀：默认显示分时图，例如 "证券ETF"
              - "日k": 日K线，例如 "日k 证券ETF"
              - 多个标的以空格分隔，例如 "证券ETF 白酒ETF"
    """,
)
async def send_stock_img(bot: Bot, ev: Event):
    content = ev.text.strip().lower()
    if not content:
        return await bot.send("请后跟股票代码使用")
    # ... 原有逻辑完全不变 ...
    await bot.send(im)


# 长耗时命令示例（耗时超过 60s 的任务务必声明 background=True + timeout）
@sv.on_fullmatch(
    "开始获取米游币",
    to_ai="""自动执行每日社区签到/浏览点赞分享任务。
    Args:
        text: 无需参数，留空即可
    """,
    timeout=600.0,
    background=True,
)
async def send_daily_coin(bot: Bot, ev: Event):
    ...
```

## 4.3 `ai_return()` — 向 AI 返回中间文本

在触发器函数内调用，向 AI 返回纯文本中间结果（如错误提示、进度信息）。

```python
from gsuid_core.ai_core.trigger_bridge import ai_return

@sv.on_command("个股", to_ai="查询股票走势...")
async def send_stock_img(bot: Bot, ev: Event):
    content = ev.text.strip()
    if not content:
        ai_return("错误：未提供股票代码")
        return await bot.send("请后跟股票代码使用")
    # ...
```

| 调用场景 | 行为 |
|----------|------|
| 真实用户触发 | 静默忽略，不影响触发器正常执行 |
| AI 工具调用 | 文本被收集，最终作为工具返回值返回给 AI |

## 4.4 `MockBot` — AI 调用时的消息拦截

AI 调用触发器时，包装函数使用 `MockBot` 代理真实 Bot：

| 方法 | 行为 |
|------|------|
| `send(str)` | 纯文字存入 `bot_messages`；`base64://`/`http://` 等图片字符串通过 `RM.register()` 注册，返回资源 ID |
| `send(bytes)` | 通过 `RM.register()` 注册，返回资源 ID |
| `send(Message(type="image"/"record"/"video"))` | 逐段提取媒体数据经 `RM.register*()` 注册，返回资源 ID |
| `send(Message(type="file"))` | `RM.register_file()` 登记 `"名|payload"`，返回 `fil_` 资源 ID（>10MB 或空载荷不登记，改记提示文字） |
| `send([多段混合列表])` | **逐段处理**：每类段按上表各自登记/收集，文字段拼成一条返回给 AI（图片不再吞掉同列表的文字） |
| `reply()` | 同 `send()` |
| `send_option(reply, buttons)` | reply 走 `send()` 拦截，buttons 忽略 |
| `receive_resp(reply, ...)` | reply 走 `send()` 拦截，返回 `None`（AI 不支持交互式等待） |
| 其他属性 | 代理到真实 Bot（如 `bot_self_id`） |

### 4.4.1 权限检查与多前缀动作参数

AI 召回与调用触发器工具时，会动态读取与用户直接触发一致的权限配置（控制台修改后实时生效，非注册时快照）：

- **召回前置过滤**：`search_tools` / `find_tools` / 首轮提示种子按 `min(sv.pm, plugins.pm)` 过滤，普通用户不会召回高权限管理命令（群聊多说话人合批取批内最高权限作召回上界，执行期仍按发言人逐条严审）。
- **执行期校验**：`plugins.enabled`、`sv.enabled`、`user_pm <= plugins.pm`、`user_pm <= sv.pm`，不足时返回错误文本给 AI。
- **多前缀触发器**：`@sv.on_prefix(("开启", "关闭"), to_ai=...)`（适用于 `command` / `prefix` / `fullmatch` 元组）会自动在参数末尾暴露 `command: Literal["开启", "关闭", ""] = ""`。AI 可显式传 `command="关闭"`，也可留空在 `text` 开头带前缀（如 `"关闭自动签到"`）；非法非空 `command` 会直接校验报错，不会静默执行首项。

## 4.5 `send_message_by_ai` 工具发送图片

位于 `gsuid_core.ai_core.buildin_tools.message_sender`，`self` 分类。
AI 通过资源 ID 将图片发送给用户：

```python
# AI 工具返回值示例：
# "[已生成 1 张图片，资源ID: img_a1b2c3d4。请调用 send_message_by_ai 工具传入 image_id 将图片发送给用户]"
```

AI 可以：
- 调用 `send_message_by_ai(image_id="img_a1b2c3d4")` → 通过 `RM.get()` 取回图片并发送
- 不调用 → 图片保留在 RM 中（用户只收到 AI 的文字回复）

资源 ID 通过 `RM.register()` 生成，格式为 `img_xxxxxxxx`，在 RM 中持久存储，支持跨轮次使用。

**文件**：`send(Message(type="file"))` 产出 `fil_xxxxxxxx` 句柄（`RM.register_file`，≤10MB），
AI 用 `send_message_by_ai(file_ids=[...])` 发出；`file_ids` 也接受 Kanban `res_` 落盘文件
artifact。每个文件单独一条 `bot.send(Message(type="file"))` 发出，历史里显示 `[文件 名字]`。

## 4.6 交互流程对比

| 场景 | bot 对象 | bot.send 行为 |
|------|---------|--------------|
| 用户直接触发 | 真实 Bot | 立即发送给用户 |
| AI 调用，AI 决定发 | MockBot | `RM.register()` → 返回资源 ID → AI 调用 `send_message_by_ai(image_id=...)` → 发出 |
| AI 调用，AI 决定不发 | MockBot | `RM.register()` → 返回资源 ID → AI 不调用 → 图片保留在 RM 中 |

## 4.7 注册时序

```
插件加载阶段 (cached_import)
    │
    ├── 执行 @sv.on_command("个股", to_ai="...")
    │       │
    │       └── _on() 检测 to_ai 非空
    │               │
    │               └── _register_trigger_as_ai_tool(func, keyword, to_ai_doc, sv, trigger_type)
    │                       │
    │                       └── 写入 _TOOL_REGISTRY["by_trigger"]["send_stock_img"]
    │
    └── 插件加载完成
```

## 4.8 端到端改造指南

`to_ai` 的批量改造工作流（背景、Step 0 到 Step 4、完整股票/游戏示例、质量检查清单、Q&A）见 [`gscore-plugin-development` SKILL §十八、触发器 → AI 工具改造指南](../gscore-plugin-development/references/18-ai-trigger-migration.md)。
