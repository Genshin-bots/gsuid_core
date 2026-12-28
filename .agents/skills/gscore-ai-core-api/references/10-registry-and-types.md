# 十、工具注册表查询 API + 全部类型定义

## 10.1 `get_registered_tools` / `get_all_tools`

```python
from gsuid_core.ai_core.register import get_registered_tools, get_all_tools

# 获取按分类组织的工具字典，返回: Dict[str, Dict[str, ToolBase]]
all_by_category = get_registered_tools()
# 结构示例: {"self": {"send_message_by_ai": ToolBase(...)}, "buildin": {...}}

# 查看某分类的工具
self_tools = all_by_category.get("self", {})
for name, tool_base in self_tools.items():
    print(f"{name}: {tool_base.description}")

# 获取平铺结构（所有分类合并）
# 返回: Dict[str, ToolBase]
all_flat = get_all_tools()
for name, tool_base in all_flat.items():
    print(f"{name} (plugin={tool_base.plugin})")
```

## 10.2 `ToolBase` 属性

| 属性 | 类型 | 说明 |
|------|------|------|
| `name` | `str` | 工具函数名 |
| `description` | `str` | 工具描述（来自函数 `__doc__`） |
| `plugin` | `str` | 工具来源（在 `plugins/` 下自动推断，核心工具为 `"core"`） |
| `tool` | `Tool[ToolContext]` | PydanticAI Tool 对象 |
| `access_resolver` | `Callable[[Event, int \| None], bool] \| None` | 仅 `to_ai` 触发器桥接设置的 SV 级访问判定 |

---

## 10.3 `ToolContext`

```python
@dataclass
class ToolContext:
    """工具执行上下文"""
    bot: Optional[Bot] = None   # Bot 实例，用于发送消息
    ev: Optional[Event] = None  # 事件实例，包含用户ID、群组ID等
    extra: Dict[str, Any] = field(default_factory=dict)  # 工具间临时传递状态
```

**访问方式**：

```python
# 通过 RunContext
async def my_tool(ctx: RunContext[ToolContext], ...) -> str:
    bot = ctx.deps.bot
    ev = ctx.deps.ev
    user_id = ev.user_id if ev else None
    group_id = ev.group_id if ev else None

# 通过 ToolContext
async def my_tool(ctx: ToolContext, ...) -> str:
    bot = ctx.bot
    ev = ctx.ev
```

## 10.4 `KnowledgeBase`

```python
class KnowledgeBase(TypedDict):
    id: str
    plugin: str
    title: str
    content: str
    tags: List[str]
    source: str  # "plugin" 或 "manual"
    entity: str  # 可选，这篇知识归属的正式名
```

## 10.5 `KnowledgePoint`

```python
class KnowledgePoint(KnowledgeBase):
    _hash: str  # 自动计算的内容哈希
```

## 10.6 `ManualKnowledgeBase`

```python
class ManualKnowledgeBase(TypedDict):
    id: str
    plugin: str
    title: str
    content: str
    tags: List[str]
    source: str  # 固定为 "manual"
    entity: str  # 可选
```

## 10.7 `ImageEntity`

```python
class ImageEntity(TypedDict):
    id: str               # 唯一标识符
    plugin: str           # 插件名称
    path: str             # 图片文件路径
    tags: List[str]       # 描述标签
    content: str          # 详细描述文本
    source: str           # "plugin"
    _hash: Optional[str]  # 内容哈希
```

## 10.8 `ToolBase`

```python
class ToolBase:
    name: str                    # 工具名
    description: str             # 工具描述
    plugin: str                  # 所属插件（"core" 或插件名）
    tool: Tool[ToolContext]       # PydanticAI Tool 对象
    access_resolver: Callable[[Event, Optional[int]], bool] | None
```

`allowed_for_event(event, user_pm=None)` 是服务归属统一判定：触发器工具走 `access_resolver` 精确到 SV，普通工具按 `plugin` 名称走插件 ACL；它不叠加 `ToolBase.pm` 本身的权限过滤。

## 10.9 `CheckFunc` 类型

```python
# 支持同步和异步
CheckFunc = Callable[..., Union[
    Tuple[bool, str],
    Awaitable[Tuple[bool, str]],
]]

# 返回值: (True, "") 校验通过；(False, "原因") 校验失败并反馈给 AI
```

`check_func` 的使用模式（同步/异步、自动注入 `Bot`/`Event`）见 [§2.5 `check_func` 权限校验](./02-ai-tools-decorator.md)。
