"""沙箱里跑模型写的 Python。已暴露且 code_callable=True 的工具按名 await，出站发消息与出图不在命名空间里。"""

from pydantic_ai import RunContext

from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools

_BRIEF = (
    "沙箱执行 Python 批量编排（可 await 已暴露 code_callable=True 工具；"
    "asyncio.gather(a, b) 仅支持位置参数，禁传 return_exceptions 等关键字参数；"
    "发消息/出图/委派/find_tools 在外调；返回末行表达式与 print）。"
)


# 装饰器默认 60s 会在宿主搜索（上限 100s）还没结束时掐掉整段脚本。
# 墙钟在 execute_script：两轮最慢宿主超时加余量，不让串行循环挂住整轮。
@ai_tools(
    category="buildin",
    brief=_BRIEF,
    covers=["批量调用", "筛选对齐", "汇总计算", "运行代码", "Python计算", "run_code"],
    aliases=["代码·批量汇总"],
    timeout=None,
    code_callable=False,
)
async def run_code(ctx: RunContext[ToolContext], code: str, source_seq: int = 0) -> str:
    """沙箱执行 Python 批量编排工具、筛选对齐或汇总计算，返回末行表达式。

    Args:
        ctx: 上下文
        code: Python 源码
        source_seq: 合批轮必填：触发消息序号
    """
    from gsuid_core.ai_core.monty_exec import execute_script
    from gsuid_core.ai_core.buildin_tools.call_tool import bind_run_context_caller

    bound_ctx, bind_err = bind_run_context_caller(ctx, source_seq)
    if bound_ctx is None:
        return bind_err
    return await execute_script(bound_ctx, code)
