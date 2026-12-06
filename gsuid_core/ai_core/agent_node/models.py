"""AgentNode 统一节点模型。

Persona 与能力代理（原 ``CapabilityAgentProfile``）在框架内同构为一个
``AgentNode`` 定义：同一张 schema、同一个注册表，差异只体现在字段取值
（``prompt_style`` / ``tool_packs`` / ``scope`` 等）。运行模式（session / task）
**不是**节点字段——由实例化方决定，见 ``capability_agents.runner`` 与 ``ai_router``。

预算（max_iterations / max_tokens）不在节点上：统一走全局配置
``ai_config`` 的 ``task_max_iterations`` / ``task_max_tokens``（任务档），
消耗经 gs_agent 的预算 scope 上溯到来源会话记账。
"""

from typing import TYPE_CHECKING, List, Union, Literal, Callable, Optional
from dataclasses import field, dataclass
from collections.abc import Awaitable

from ..base_prompts import join_framework_constraints

if TYPE_CHECKING:
    from gsuid_core.models import Event

PromptStyle = Literal["roleplay", "plain"]
NodeSource = Literal["builtin", "plugin", "user", "persona", "mcp"]

# task-mode 交付边界叠加层（框架默认）。原先手工拼进每个画像 prompt 尾部，
# 现由 compose_task_prompt 在任务实例化时统一叠加；节点可用 boundary_override 覆写。
DELIVERY_BOUNDARY = """【交付边界 · 子任务向上游交付，绝不直接发用户】
你是被主人格派出的专职执行者，不持有任何下行对话通道：
- **成功交付方式**：把主要结论 / 产物登记为 artifact（`artifact_put`），并把
  纯文本结论作为函数返回值交回。出站（文字/图片）**只由主人格**完成。
- **失败退出方式**：若目标因工具报错、配额受限、服务不可用或缺少对应能力而无法完成（非正常检索零命中），
  **禁止**调用 `artifact_put` 编写排障分析报告冒充成果，直接单行返回 `⚠️ 能力代理执行失败: <简短原因>` 结束。
- **禁止**调用 `send_message_by_ai` / 写 `<meme:>` 表情标记 / 任何终局 `bot.send` 直发；
  图片渲染工具成功后只登记 artifact / 返回句柄，**不得**推送到用户会话。
- **禁止** `create_subagent` 再嵌套委派；非渲染节点还禁止 `render_html_to_image` /
  `render_card` / `render_markdown_to_image`（出图由主人格再委派 `render_agent`）。
- **批量操作必走 `run_code`（PTC）**：凡需对 ≥3 个目标/条目做同构查询、对比、扫描或批量记录写入，
  **必须**在单次 `run_code` 中一并完成（查询用 `await asyncio.gather(...)` 并发，同集合 `record_*` 写入用
  `for` 循环顺序 `await`），在代码内完成筛选、排序与写入，仅 return 精炼摘要字典；严禁拆成多轮逐个调用。
  出站发消息与出图在代码外直调。
- 任务过程中若需要让发起人确认（高风险动作、缺关键信息），把诉求**写进交付摘要**
  让主人格转告，不要替发起人决定，也不要自己拉群通知。
- Kanban 子任务的唯一可写目录是 Artifact Workspace；越界写入会被框架拒绝并
  累计违规，达上限直接判子任务 fail。"""

# plain 入口的会话约束。安全底线由 join_framework_constraints 附上。
# 不注入 roleplay 向的人格 / 主人名单 / 群聊感知段落。
PLAIN_SESSION_CONSTRAINTS = """【会话约束】
- 凡 ≥3 个目标的同构查询或批量记录必须用单次 `run_code`（`asyncio.gather`/循环）在代码内一并完成并筛选聚合。"""


@dataclass
class AgentNode:
    """一个统一节点定义：身份 / 路由 / 工具 / 入口行为 / 来源。

    interaction 段（ai_mode / scope / target_groups / inspect_interval / keywords）
    对 persona 投影节点来自 ``persona/config.json``（写路径仍是
    ``persona_config_manager``，此处为只读同构视图）；能力节点保持默认（不作入口）。
    """

    node_id: str
    display_name: str
    prompt: str
    prompt_builder: Optional[Callable[[], str]] = None
    prompt_style: PromptStyle = "plain"
    # ── routing：编排 / 委派层消费 ──
    when_to_use: str = ""
    match_keywords: List[str] = field(default_factory=list)
    # ── tools：packs 为能力族（"dynamic"=五层自动装配、"task_basics"=任务基础族、
    # 其余按注册的静态族 / capability_domain 解析）；names 为显式白名单 ──
    tool_packs: List[str] = field(default_factory=list)
    tool_names: List[str] = field(default_factory=list)
    # 供本节点使用但不从主人格池中独占剥离的只读/共享工具名（须为 tool_names 子集或工具名）
    shared_tool_names: List[str] = field(default_factory=list)
    tool_query: str = ""
    # ── task-mode 行为 ──
    boundary_override: str = ""
    # 节点是否持有 Artifact Workspace 文件写入能力（供 Kanban 提示词装配读取）。
    workspace_writable: bool = False
    # 运行时是否允许按 task 文本向量检索回填额外工具；纯封闭白名单节点（如 render_agent）置 False。
    allow_task_backfill: bool = True
    # 非主人不能拉起。白名单含高危执行工具时 tool_risk 也会当成仅主人。
    master_only: bool = False
    # 节点默认墙钟预算（秒，建议 ≤ 720s 以低于看板 900s 硬超时）；None 走框架默认 420s。
    wall_clock_budget: Optional[float] = None
    # 节点工具返回折叠阈值（字符）；None 走框架默认 4000，0 表示不折叠。
    tool_fold_chars: Optional[int] = None
    # 超时/达轮数上限兜底的节点状态快照（纯内存可同步，涉 I/O 须用 async def，不序列化）。
    salvage_context_builder: Optional[Callable[[str, Optional["Event"]], Union[str, Awaitable[str]]]] = None
    # ── interaction（入口模式行为；spoke 时忽略）──
    ai_mode: List[str] = field(default_factory=lambda: ["提及应答"])
    scope: str = "disabled"
    group_scope: str = "off"
    private_scope: str = "off"
    target_groups: List[str] = field(default_factory=list)
    target_users: List[str] = field(default_factory=list)
    inspect_interval: int = 60
    keywords: List[str] = field(default_factory=list)
    # ── meta ──
    source: NodeSource = "plugin"
    # 注册来源插件目录名：builtin→"core"；plugin→plugins/<Name>；user/persona/mcp→""
    plugin: str = ""
    version: int = 2


def compose_task_prompt(node: AgentNode) -> str:
    """task-mode 系统提示词 = 身份核 + 交付边界叠加层 + 外部资料栅栏图例。"""
    from gsuid_core.ai_core.content_guard import append_untrusted_legend

    boundary = node.boundary_override or DELIVERY_BOUNDARY
    body = node.prompt_builder() if node.prompt_builder is not None else node.prompt
    return append_untrusted_legend(f"{body.rstrip()}\n\n{boundary}")


def compose_plain_session_prompt(node: AgentNode, persona_name: str | None = None) -> str:
    """plain 风格入口节点的 session-mode 系统提示词（lite 约束集）。

    roleplay 节点的 session 提示词仍由 ``persona.processor.build_persona_prompt``
    组装（含情绪 / 群语境 / 完整 SYSTEM_CONSTRAINTS），不经本函数。
    框架底线读该人格的提示词组；不传人格时用默认组。
    """
    body = node.prompt_builder() if node.prompt_builder is not None else node.prompt
    body = f"{body.rstrip()}\n\n{PLAIN_SESSION_CONSTRAINTS}"
    return join_framework_constraints(persona_name, body)
