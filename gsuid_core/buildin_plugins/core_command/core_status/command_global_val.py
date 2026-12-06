from gsuid_core.server import on_core_shutdown, on_core_start_before
from gsuid_core.global_val import load_bot_max_qps, save_bot_max_qps, load_all_global_val, save_all_global_val


# 默认 priority=0，自动晚于 DB 迁移与 purge_uuid4_command_stats(-60)
@on_core_start_before
async def load_global_val() -> None:
    await load_all_global_val()
    await load_bot_max_qps()


@on_core_shutdown
async def save_global_val() -> None:
    await save_all_global_val()
    await save_bot_max_qps()
