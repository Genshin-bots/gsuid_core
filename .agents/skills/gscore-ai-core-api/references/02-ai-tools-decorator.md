# 二、`@ai_tools` 装饰器

## 2.1 函数签名

```python
@overload
def ai_tools(func: F, /) -> F: ...

@overload
def ai_tools(
    func: None = None,
    /,
    *,
    category: str = "default",
    check_func: Optional[CheckFunc] = None,
    context_tags: Optional[List[str]] = None,
    capability_domain: Optional[str] = None,
    covers: Optional[List[str]] = None,
    aliases: Optional[List[str]] = None,
    visible_when: Optional[Callable[..., Union[bool, Awaitable[bool]]]] = None,
    timeout: Optional[float] = 60.0,
    background: bool = False,
    background_grace: float = 5.0,
    approval: Optional[str] = None,
    brief: str = "",
    code_callable: bool = True,
    track_health: bool = True,
    raw_passthrough: bool = False,
    hide_from_main: Optional[bool] = None,
    skip_persist: bool = False,
    **check_kwargs,
) -> Callable[[F], F]: ...
```

## 2.2 参数说明

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `category` | `str` | `"default"` | 工具分类，决定工具放入哪个分类字典。`"self"` 为主Agent核心工具，`"buildin"` 为内置工具，`"common"` 为通用工具，`"default"` 为子Agent工具。详见 [§3 工具分类系统](./03-tool-categories.md) |
| `check_func` | `Callable` | `None` | 可选的权限校验函数，签名为 `async def check(ev: Event) -> Tuple[bool, str]` |
| `context_tags` | `List[str]` | `None` | 语境标签。语境工具池已于 `27aa5780`（2026-09-24）移除，`context_tags` 目前不影响工具装配；参数保留只为兼容，不报错 |
| `capability_domain` | `str` | `None` | 能力域名称（如 `"原神数据"`）。声明后框架会按 domain 聚合成自然语言能力清单，注入 Bot 的自我认知；未声明时按 `category` 兜底。同时它也是一个可整族挂载的**工具能力族**名（AgentNode 的 `tool_packs` 可按此名整族装配） |
| `covers` | `List[str]` | `None` | **数据/能力覆盖面**（2026-08）。如 `["A股/港股/美股/指数/期货/现货贵金属/外汇的报价与K线"]`。拼进向量检索文本（`ToolBase.retrieval_text`），是跨措辞召回的关键面；能力节点 roster 的「数据覆盖」行也由本字段聚合。插件工具应如实声明能解析什么标的/数据域/时效 |
| `aliases` | `List[str]` | `None` | **领域内同义表述**（2026-08）。**必须带领域前缀**，如 `["原神·深渊阵容查询"]`；禁止裸写通用词（`"深渊查询"`），否则与同名能力的其它插件撞车。撞车时由语境标签 + 语义路由裁决 |
| `visible_when` | `Callable` | `None` | 可见性谓词：每 step 求值，返回 False 时该工具 schema 不下发给模型（源头减噪）。必须是廉价内存判定 |
| `timeout` | `float \| None` | `60.0` | 工具单次执行超时秒数；超时返回错误字符串，Agent 可继续。需长时间等待的工具应显式声明更大值或 `None`（如 `ask_user` 用 `None`；`web_search_tool` / `web_fetch_tool` 用 `100` 覆盖多源 failover；`run_command` 用 `600`） |
| `background` | `bool` | `False` | 长耗时工具是否支持「短宽限同步 → 超限转后台执行 → 完成后回灌主会话」。开启后自动将 `code_callable` 置为 `False`；需配合足够大的 `timeout`（如 `600.0` / `1800.0`） |
| `background_grace` | `float` | `5.0` | `background=True` 时的同步等待宽限秒数。宽限内完成（如参数校验、凭据失效或任务已完成）直接同步返回；超出宽限后不取消协程，转后台跑并立即释放主会话锁 |
| `approval` | `str` | `None` | **强制审批级别**（`"user"` / `"master"`）。声明后每次调用先过统一审批中心策略门：无有效放行时自动提交审批并拦截，批准后重新调用即执行——不依赖 LLM 自觉。`"user"` 级可被「完全访问」豁免（照常留审计记录）；`"master"` 级永不可豁免。与 `background=True` 组合时，批准后仍走完整的超时/后台执行与回灌链。详见 [§7.10 审批与授权](./07-builtin-tools.md#710-审批与授权统一审批中心) |
| `code_callable` | `bool` | `True` | 为 True 时，本轮 schema 里已经有的该工具可被 `run_code` 里的 Python `await`。默认打开，插件只读工具不必声明。发消息、写入、委派必须显式 `False`（`background=True` 时框架自动置为 `False`）。打开后多次调用仍走原工具的超时、审批和权限 |
| `skip_persist` | `bool` | `False` | 为 True 时表示工具返回已有本地真身或属工程瞬时输出，跳过 FileOS 落盘、Qdrant 索引、句柄卡折叠以及认知层短事实回流，防止代码/构建输出污染主人格记忆 |
| `**check_kwargs` | `Any` | — | 额外传递给 `check_func` 的参数 |

> **超时语义**：外层用 `asyncio.create_task` + `wait_for` 包装。工具内部（如 aiohttp / httpx）抛出的 `TimeoutError`（含 `background=True` 宽限期内）会记为「内部超时」并计入健康度，不会误报成「包装超时超过 N 秒」。
>
> **后台执行语义（`background=True`）**：
> - **仅在具备存活 WS 推送通道的交互式主会话转后台**；HTTP 同步入口、评测端点（`TEST` / `return_mode="return"`）、`mcp_server` 与子代理均保持同步等待至 `timeout`。
> - 按 `(tool_name, session_id, user_id, args_hash)` 去重防连点，不同参数或跨群/私聊调用互不吞噬。
> - 后台完成后的媒体返回值（`bytes` / `Image.Image` / `Message` / `ToolReturn`）只登记 RM 资源 ID、不提前 `bot.send()`，交由主会话回灌统一发图与播报，避免重复发图。

### 2.2.1 检索面：`retrieval_text` = name + docstring + covers + aliases

入库 / 精排文本不再只是 `name + description`：

```text
{name}
{description}          ← docstring
覆盖：{covers…}         ← 可选
又叫：{aliases…}        ← 可选
```

- **docstring** 写「函数行为 / 何时调用 / 参数」；
- **covers** 写「数据域 / 标的范围 / 时效」——解决「黄金 XAU 问不到股票工具」类跨措辞洞；
- **aliases** 写「用户常说的同义问法」，**必须带领域前缀**。

插件工具缺 `covers` 时注册期打 **debug** 审计（不阻塞注册）；缺 docstring 仍 **warning**。
`covers`/`aliases` 变更会进哈希并触发重嵌入（`rag/tools.sync_tools`）。

```python
@ai_tools(
    category="common",
    capability_domain="行情数据",
    covers=[
        "标的代码解析：A股/港股/美股/指数/期货/现货贵金属（黄金XAU）/外汇",
    ],
    aliases=["金融·标的解析"],
)
async def search_stock(ctx: RunContext[ToolContext], query: str) -> str:
    """按名称或代码解析标的规范代码与市场类型。"""
    ...
```

实时结构化读数建议在返回体带 **`[as_of=YYYY-MM-DD HH:MM|source=…]`** 或 JSON `"as_of"` 字段，
供时效账本识别（见 [gscore-development §7](../../gscore-development/references/07-tool-registry-and-agent.md)）。

> **语境工具池（已移除）**：语境工具池已于 `27aa5780`（2026-09-24）移除，`context_tags` 目前不影响工具装配。主会话工具快照不再随群画像标签变化，以保住前缀缓存；
> 群画像标签只在省略跟进时拼进检索 query。插件工具靠 docstring、`covers`、`aliases` 被向量检索召回。

## 2.3 被装饰函数要求

被装饰的函数**必须是异步函数**，第一个参数支持三种上下文模式：

| 上下文模式 | 函数签名示例 | 说明 |
|------------|-------------|------|
| RunContext | `async def tool(ctx: RunContext[ToolContext], ...)` | 推荐方式，通过 `ctx.deps.bot` 和 `ctx.deps.ev` 访问上下文 |
| ToolContext | `async def tool(ctx: ToolContext, ...)` | 直接使用上下文对象 |
| 无上下文 | `async def tool(param1: str, ...)` | 简单工具，不需要上下文 |

> **特殊注入**：函数参数如果类型注解为 `Bot` 或 `Event`，会被自动注入，**不会暴露给 LLM**。

```python
from pydantic_ai import RunContext
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools

# 模式一：RunContext（推荐）
@ai_tools(category="default")
async def my_tool_v1(ctx: RunContext[ToolContext], query: str) -> str:
    """工具描述，AI 会看到这段文档"""
    bot = ctx.deps.bot   # Bot 对象
    ev = ctx.deps.ev     # Event 对象
    return f"查询结果: {query}"

# 模式二：ToolContext
@ai_tools(category="default")
async def my_tool_v2(ctx: ToolContext, query: str) -> str:
    """工具描述"""
    return f"查询结果: {query}"

# 模式三：无上下文
@ai_tools(category="default")
async def my_tool_v3(query: str) -> str:
    """工具描述"""
    return f"查询结果: {query}"

# 模式四：自动注入 Bot/Event（不暴露给 LLM）
@ai_tools(category="default")
async def my_tool_v4(query: str, ev: Event) -> str:
    """工具描述"""
    return f"查询者: {ev.user_id}, 查询结果: {query}"
```

## 2.4 使用方式

支持两种调用方式：

```python
# 方式一：直接装饰（使用默认参数）
@ai_tools
async def my_tool(query: str) -> str:
    """工具描述"""
    return query

# 方式二：带参数装饰
@ai_tools(category="common", check_func=my_check_func)
async def my_tool(ctx: RunContext[ToolContext], query: str) -> str:
    """工具描述"""
    return query
```

## 2.5 `check_func` 权限校验

`check_func` 参数会根据类型注解**自动注入** `Bot`/`Event` 对象：

```python
from gsuid_core.models import Event
from gsuid_core.bot import Bot

# 同步 check_func
def check_admin(ev: Event) -> tuple[bool, str]:
    if ev.user_id in ADMIN_LIST:
        return True, ""
    return False, "⚠️ 权限不足：仅管理员可用"

# 异步 check_func
async def check_level(bot: Bot, ev: Event) -> tuple[bool, str]:
    level = await get_user_level(ev.user_id)
    if level >= 10:
        return True, ""
    return False, f"⚠️ 等级不足：需要10级，当前{level}级"

# 使用 check_func
@ai_tools(check_func=check_admin)
async def admin_tool(ctx: RunContext[ToolContext], uid: str) -> str:
    """管理员专用工具"""
    return f"查询用户: {uid}"
```

`CheckFunc` 类型定义见 [§10.7 `CheckFunc`](./10-registry-and-types.md)。

> **内置管理员/主人守卫自动联动召回过滤**：无需额外参数，若 `@ai_tools` 传入内置 `check_func=check_pm` / `check_high_risk_operator` 或 `visible_when=visible_to_admin` / `visible_to_master_operator`，框架会自动将该工具标为 `pm=0`，在召回与 `find_tools` 阶段对普通用户隐藏。

## 2.6 返回值类型

| 返回类型 | 处理方式 |
|----------|----------|
| `str` | 直接返回给 AI |
| `Message` | 调用 `bot.send()` 发送，并返回描述字符串 |
| `dict` | JSON 序列化后返回给 AI |
| `Image.Image` | 转换为图片并发送，返回资源ID |
| `bytes` | 作为资源发送 |
