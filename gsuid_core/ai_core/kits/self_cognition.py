"""``gscore.self_cognition``：慢变自述 + 口吻锚点。

self_model 块只在**建 session** 时贡献（H29），写入后冻结——运行中改 system 会打光
provider 前缀缓存。每轮变化的口吻锚点走 H06 的 ``voice_anchor`` 块（user 侧）。
"""

from gsuid_core.ai_core.hooks import AgentHookPoint, AgentHookContext, on_agent_hook
from gsuid_core.ai_core.kits.base import AgentKit
from gsuid_core.ai_core.kits.registry import register_agent_kit


class SelfCognitionKit(AgentKit):
    """自我认知：H29 稳定自述块 + H06 口吻锚点。"""

    def register(self) -> None:
        on_agent_hook(AgentHookPoint.ON_STABLE_CONTEXT, priority=110, kit_id=self.kit_id)(self.stable_block)
        on_agent_hook(AgentHookPoint.COMPOSE_CONTEXT, priority=130, kit_id=self.kit_id)(self.voice_anchor)

    async def stable_block(self, ctx: AgentHookContext) -> None:
        """建 session 时的 self_model 自述（**不含**关系行：关系是 per-user）。"""
        from gsuid_core.ai_core.memory.scope import scope_key_for_conversation
        from gsuid_core.ai_core.self_cognition import build_self_cognition_context

        if ctx.ev is None:
            return
        scope_key = scope_key_for_conversation(ctx.ev.group_id, ctx.user_id)
        text = await build_self_cognition_context(
            bot_id=ctx.bot_id,
            persona_name=ctx.persona_name or "",
            scope_key=scope_key,
            include_relationship=False,
        )
        if text:
            ctx.set_context_block("self_model", text)

    async def voice_anchor(self, ctx: AgentHookContext) -> None:
        """仅在检测到近几条复读时注入一行提醒；好感档位口气已在人设卡与关系行给定，不每轮重复。"""
        if not ctx.persona_name:
            return
        rep = self._repetition_hint(ctx)
        if rep:
            ctx.set_context_block("voice_anchor", rep)

    @staticmethod
    def _repetition_hint(ctx: AgentHookContext) -> str:
        # 独占首行：入史按行剥「（系统：」，同行拼上的口吻/身份会被一起剥掉
        if ctx.ev is None:
            return ""
        from gsuid_core.message_history import get_history_manager
        from gsuid_core.ai_core.persona.settings import get_master_title
        from gsuid_core.ai_core.memory.group_profile import collect_persona_surfaces
        from gsuid_core.ai_core.persona.self_repetition import self_repetition_hint

        return self_repetition_hint(
            get_history_manager().get_history(ctx.ev),
            query=ctx.query,
            exempt_terms=(*collect_persona_surfaces(ctx.persona_name), get_master_title(ctx.persona_name)),
        )


KIT = register_agent_kit(
    SelfCognitionKit(kit_id="gscore.self_cognition", slot="self_cognition", display_name="自我认知")
)
