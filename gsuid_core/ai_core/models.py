from typing import TYPE_CHECKING, Any, Set, Dict, List, Callable, Optional, TypedDict, NotRequired
from dataclasses import field, dataclass

from gsuid_core.bot import Bot
from gsuid_core.models import Event

if TYPE_CHECKING:
    from pydantic_ai.tools import Tool

    from gsuid_core.ai_core.agent_node.tool_scope import ToolScope


@dataclass
class ToolContext:
    """工具执行上下文

    ``parent_session_id``：当前 Agent 的 ``session_id``。工具内可借此找到调用
    自己的那一个 ``GsCoreAIAgent``，再调 ``append_proactive_assistant_turn``
    把"工具主动发出去的话"同步到该主 session 的 pydantic_ai 历史与 logger。
    见 plans/proactive_message_session_unification_20260529.md §8.1
    "send_message_by_ai 主 session 同步" 一节。
    """

    bot: Optional[Bot] = None
    ev: Optional[Event] = None
    extra: Dict[str, Any] = field(default_factory=dict)
    parent_session_id: Optional[str] = None
    # 渐进式工具暴露：find_tools 本轮命中的工具名集合，供 call_tool 与轮内守卫引用。
    dynamic_tool_names: Set[str] = field(default_factory=set)
    # 主人格交互轮：能力代理专属工具名。find_tools 默认不回灌。
    blocked_tool_names: Set[str] = field(default_factory=set)
    # 别名锁定且没有对口代理时，这些 exclusive 工具本轮可调用。
    alias_callable_tools: Set[str] = field(default_factory=set)
    # True：允许工具路径对用户会话出站（主人格）。能力代理 / 子 Agent 恒 False。
    allow_user_outbound: bool = True
    # 人格 enabled_tools 作用域快照。find_tools 检索时按它收放；None = 不限。
    tool_scope: Optional["ToolScope"] = None
    # 多说话人/多事件轮次映射：#seq -> 真实发言人 Event（供 call_tool 按 source_seq 精确切身份与权限）。
    events_by_seq: Dict[int, Event] = field(default_factory=dict)
    # 发起本次运行的 Agent 角色类型（如 Chat / ScheduledTask_Exec / Autonomy）。
    create_by: str = ""


class KnowledgeBase(TypedDict):
    """知识点基类"""

    id: str
    plugin: str
    title: str
    content: str
    tags: List[str]
    source: NotRequired[str]  # 知识来源: 由框架自动设置, "plugin" 或 "manual"
    entity: NotRequired[str]  # 这篇知识归属的正式名；挂载优先用，不靠标题切词


class KnowledgePoint(KnowledgeBase):
    """知识点类型"""

    _hash: NotRequired[str]  # 内容哈希: 由框架自动计算, 无需手动提供


class ManualKnowledgeBase(TypedDict):
    """手动添加的知识库类型 - 不会在启动时自动同步"""

    id: str
    plugin: str
    title: str
    content: str
    tags: List[str]
    source: str  # 固定为 "manual"
    entity: NotRequired[str]


class ManualKnowledgeUpdate(TypedDict, total=False):
    """``update_manual_knowledge`` 的增量更新字段（id/source 传入也会被丢弃）"""

    id: str
    plugin: str
    title: str
    content: str
    tags: List[str]
    source: str


class ImageEntity(TypedDict):
    """图片实体类型 - 用于RAG图片检索

    插件作者可以通过 ai_image() 注册图片，
    系统会根据描述文本(tags + content)进行向量化存储，
    支持通过语义搜索找到匹配的图片路径。
    """

    id: str  # 唯一标识符
    plugin: str  # 插件名称
    path: str  # 图片文件路径
    tags: List[str]  # 图片标签，用于描述图片内容
    content: str  # 详细描述文本
    source: str  # 来源: "plugin" 表示来自插件注册
    _hash: Optional[str]  # 内容哈希，用于增量更新检测


# AI 会话日志序列化结构
# 这三个 TypedDict 是 ``AISessionLogger`` 落盘格式的唯一类型来源


class SessionLogEntry(TypedDict):
    """单条会话日志条目（``AISessionLogger._add_entry`` 落盘结构）"""

    type: str  # 取值受 SESSION_ENTRY_TYPES 白名单约束
    timestamp: float
    data: Dict[str, Any]  # 各 entry 类型特定的 payload


class LinkedAgentRecord(TypedDict):
    """关联 Agent 记录（``AISessionLogger.link_agent`` 落盘结构）"""

    agent_type: str  # sub_agent / peer_agent / parent_agent / proactive_generator
    session_id: str
    session_uuid: str
    persona_name: Optional[str]
    create_by: Optional[str]
    log_file: Optional[str]
    linked_at: float


class SessionUsageModelUnit(TypedDict):
    """按模型归并的计价单元（同模型多次调用合并即可线性计价）"""

    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int


class SessionUsageStats(TypedDict):
    """单分段 / 整链的 token 用量聚合（``extract_session_usage`` 唯一产出）

    ``runs`` 为计量到的 run 数；``models`` 为按模型归并的计价单元，
    供 webconsole/前端做费用估算。
    """

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    runs: int
    models: List[SessionUsageModelUnit]


class SessionLogFileData(TypedDict):
    """AI 会话日志文件的磁盘 JSON 结构（``AISessionLogger._build_data`` 唯一来源）

    字段顺序即落盘顺序：``entries`` 始终在最后，``type_counts`` 与 ``usage`` 在
    entries 之前预先持久化，使 webconsole 能只读 entries 之前的元数据头构建摘要
    （见 ``ai_session_logs_api._read_log_header``）。``type_counts`` / ``usage``
    标记为 ``NotRequired`` 仅为兼容历史（升级前落盘）文件——新写入恒包含这两个字段。
    """

    session_id: str
    session_uuid: str
    persona_name: Optional[str]
    create_by: str
    task_kind: NotRequired[Optional[str]]
    is_subagent: bool
    # 逻辑会话链三元组（同链多分段共享 chain_id）。标记 NotRequired 仅为兼容历史（升级前
    # 落盘）文件——新写入恒包含；读取旧文件缺失时以其 session_uuid 兜底为独立一条链。
    chain_id: NotRequired[str]
    segment_index: NotRequired[int]
    prev_segment: NotRequired[Optional[str]]
    created_at: float
    updated_at: float
    ended_at: Optional[float]
    entry_count: int
    type_counts: NotRequired[Dict[str, int]]
    usage: NotRequired[SessionUsageStats]
    linked_agents: List[LinkedAgentRecord]
    linked_agent_count: int
    entries: List[SessionLogEntry]


class ToolBase:
    """RAG工具类型 - 包含工具对象和元数据"""

    name: str
    description: str
    plugin: str  # 插件名称，core表示核心模块
    tool: "Tool[ToolContext]"
    check_func: Any  # 可选的权限检查函数
    context_tags: List[str]  # 语境工具池已移除，仅为兼容保留
    capability_domain: Optional[str]  # C3-d 能力域，用于聚合成自然语言能力清单
    covers: List[str]  # 数据/能力覆盖面陈述，进向量检索文本，供召回与 roster 聚合
    aliases: List[str]  # 领域内同义表述（须带领域前缀，如「领域A·能力X」）
    schema_brief: str  # 下发 schema 用简述；检索仍用 description 全文
    category: str  # 注册分类；花名册按此跳过主人格调不到的族
    hide_from_main: bool  # visible_to_capability_only：主人格花名册/速览不列
    code_callable: bool  # 模型写的 Python 可否按名 await 本工具
    check_in_wrapper: bool  # True 表示 wrapper 内部已执行 check_func，call_tool 无需重复执行
    skip_persist: bool  # True 表示内容已有本地真身，不落 FileOS、不折叠、不回流认知层
    pm: int  # 所需最低权限值（0=主人/超管，2=管理员，6=普通用户，越小权限越高）
    pm_resolver: Optional[Callable[[], int]]  # 运行期动态读取所需最低 pm，支持热更
    access_resolver: Optional[Callable[[Event, Optional[int]], bool]]  # 触发器工具的 SV 级访问判定

    def __init__(
        self,
        name: str,
        description: str,
        plugin: str,
        tool: "Tool[ToolContext]",
        check_func: Any = None,
        context_tags: Optional[List[str]] = None,
        capability_domain: Optional[str] = None,
        covers: Optional[List[str]] = None,
        aliases: Optional[List[str]] = None,
        schema_brief: str = "",
        category: str = "",
        hide_from_main: bool = False,
        code_callable: bool = True,
        check_in_wrapper: bool = False,
        skip_persist: bool = False,
        pm: int = 6,
        pm_resolver: Optional[Callable[[], int]] = None,
        access_resolver: Optional[Callable[[Event, Optional[int]], bool]] = None,
    ):
        self.name = name
        self.description = description
        self.plugin = plugin
        self.tool = tool
        self.check_func = check_func
        self.context_tags = context_tags or []
        self.capability_domain = capability_domain
        self.covers = covers or []
        self.aliases = aliases or []
        self.schema_brief = schema_brief or description
        self.category = category
        self.hide_from_main = hide_from_main
        self.code_callable = code_callable
        self.check_in_wrapper = check_in_wrapper
        self.skip_persist = skip_persist
        self.pm = pm
        self.pm_resolver = pm_resolver
        self.access_resolver = access_resolver

    def allowed_for_event(self, event: Event, user_pm: Optional[int] = None) -> bool:
        """按服务归属校验当前事件是否可访问本工具；不叠加工具自身 pm。"""
        eff_pm = event.user_pm if user_pm is None else user_pm
        if self.access_resolver is not None:
            return self.access_resolver(event, eff_pm)
        from gsuid_core.sv import is_plugin_name_authorized

        return is_plugin_name_authorized(self.plugin, event, eff_pm)

    def effective_pm(self) -> int:
        """返回当前生效的最低权限值，支持运行时权限热更。"""
        if self.pm_resolver is not None:
            return self.pm_resolver()
        return self.pm

    @property
    def retrieval_text(self) -> str:
        """向量检索入库文本：name + description + covers + aliases。

        docstring 只是「函数行为」，covers/aliases 才承载「数据域 / 同义问法」，
        四者拼接才是完整检索面（见 plans 2026-08-11 方案一）。
        """
        parts: List[str] = [self.name, self.description]
        if self.covers:
            parts.append("覆盖：" + "、".join(self.covers))
        if self.aliases:
            parts.append("又叫：" + "、".join(self.aliases))
        return "\n".join(p for p in parts if p.strip())
