"""``gscore.scaffold``：交互脚手架的**注入侧**（C-1/C-2 + 风格短句）。

留在内核的三件（迁移时最容易一起搬走，务必分清）：
1. ``TurnGraph`` 构建——门与装配共用的权威结构源；
2. C-3 寻址门的**零工具硬约束**（``addr_gated`` 时不打 ASSEMBLE_TOOLS）；
3. 群聊二段策略门（``allow_group_speak``）的判定调用点——它决定「进不进主 loop」，是编排而非产品。

本套件只负责把结构结论**渲染成 user 侧提示**。
"""

from gsuid_core.ai_core.hooks import AgentHookPoint, AgentHookContext, on_agent_hook
from gsuid_core.ai_core.kits.base import AgentKit
from gsuid_core.ai_core.kits.registry import register_agent_kit


class ScaffoldKit(AgentKit):
    def register(self) -> None:
        on_agent_hook(AgentHookPoint.COMPOSE_CONTEXT, priority=170, kit_id=self.kit_id)(self.inject_style)

    async def inject_style(self, ctx: AgentHookContext) -> None:
        """注入上一轮资料图标题（口癖配额与字数规则已在人格卡 system_prompt 声明，不每轮复读）。"""
        if ctx.recent_report_titles:
            titles = "、".join(ctx.recent_report_titles[-3:])
            ctx.set_context_block("report_titles", f"（上一轮资料图：{titles}）")


KIT = register_agent_kit(ScaffoldKit(kit_id="gscore.scaffold", slot="scaffold", display_name="交互脚手架"))
