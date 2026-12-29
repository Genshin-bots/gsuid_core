"""AI 核心统一初始化入口。

历史上各 AI 子系统（RAG / Persona / Memory / Meme / MCP / 统计 / 定时任务）
各自通过 @on_core_start 注册启动钩子，并在同步插件加载阶段被 import，
导致 sklearn / sentence-transformers / buildin_tools 等重依赖在 WS 服务
启动前被同步加载，阻塞启动十余秒。

现改为：
- 各子系统的 startup 模块不再注册 on_core_start，仅提供普通的初始化函数；
- 由本模块注册唯一的 on_core_start 钩子 init_ai_core()，在 WS 服务启动后的
  后台阶段统一触发重依赖导入，并按依赖顺序调用各子系统的初始化函数。

这样既不阻塞 WS 启动，也让所有 AI 初始化逻辑集中在一处，便于维护：
新增 AI 子系统时，只需在 _INIT_STEPS 中追加一项即可。
"""

import time
import asyncio
from typing import Optional

# 必须在此导入关系温度表迁移模块，确保在 @on_core_start_before 阻塞阶段执行。
import gsuid_core.ai_core.relationship.migration  # noqa: F401
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.server import on_core_start, on_core_shutdown
from gsuid_core.ai_core.gate import is_ai_enabled, is_module_loaded


def _import_ai_heavy_deps():
    """同步触发 AI 重依赖导入（sklearn / sentence-transformers / buildin_tools 等）。

    这些 import 是 CPU 密集的同步操作，放在事件循环线程里会冻住 loop，
    导致 uvicorn 无法绑定 socket。由 init_ai_core 通过 to_thread 调用。
    """
    import gsuid_core.ai_core.handle_ai  # noqa: F401
    import gsuid_core.ai_core.buildin_tools  # noqa: F401


async def _init_rag():
    from gsuid_core.ai_core.rag.startup import init_all

    await init_all()


async def _init_persona():
    from gsuid_core.ai_core.persona.startup import init_default_personas

    await init_default_personas()


async def _init_persona_scope_migration():
    from gsuid_core.ai_core.migrations.persona_scope_v1 import migrate_legacy_persona_scopes

    await migrate_legacy_persona_scopes()


async def _init_cross_group_isolation_migration():
    from gsuid_core.ai_core.migrations.cross_group_isolation_v1 import migrate_cross_group_isolation

    await migrate_cross_group_isolation()


async def _init_scheduled_task():
    from gsuid_core.ai_core.scheduled_task.startup import init_scheduled_tasks

    await init_scheduled_tasks()


async def _init_approval():
    from gsuid_core.aps import scheduler
    from gsuid_core.ai_core.approval import expire_due, prime_pending, register_builtin_categories

    register_builtin_categories()
    await prime_pending()

    async def _expire_job() -> None:
        await expire_due()

    scheduler.add_job(
        func=_expire_job,
        trigger="interval",
        seconds=30,
        id="approval_expire_due",
        name="审批确认码过期",
        replace_existing=True,
    )


async def _init_planning():
    from gsuid_core.ai_core.planning.startup import init_planning

    await init_planning()


async def _init_memory():
    from gsuid_core.ai_core.memory.startup import init_memory_system

    await init_memory_system()


async def _init_mcp_tools():
    from gsuid_core.ai_core.mcp import bind_command as _mcp_bind_command  # noqa: F401
    from gsuid_core.ai_core.mcp.startup import init_mcp_tools

    await init_mcp_tools()


async def _init_meme():
    from gsuid_core.ai_core.meme.startup import init_meme_module

    await init_meme_module()


async def _init_statistics():
    from gsuid_core.ai_core.statistics.startup import init_ai_core_statistics

    await init_ai_core_statistics()


async def _init_autonomy() -> None:
    from gsuid_core.ai_core.autonomy.scheduler import init_autonomy

    await init_autonomy()


async def _init_journal() -> None:
    if not is_ai_enabled():
        return
    from gsuid_core.ai_core.journal.dream import init_journal_scheduler

    await init_journal_scheduler()


async def _init_mcp_server():
    if not is_ai_enabled():
        return
    from gsuid_core.ai_core.configs.ai_config import mcp_server_config

    if not mcp_server_config.get_config("enable_mcp_server").data:
        return
    from gsuid_core.ai_core.mcp.server import init_mcp_server

    await init_mcp_server()


async def _init_favor_decay():
    """注册关系温度**闲置**衰减 job：每日 04:20 只衰减久未正向互动的用户。

    语义变更：旧实现每天打全表，活跃用户被「每轮 +1」立刻补回，等于只惩罚
    「聊完就走」的人。现在活跃用户不衰减，也不会因水群而升档。
    """
    import time as _time

    from gsuid_core.aps import scheduler
    from gsuid_core.ai_core.database import UserFavorability
    from gsuid_core.ai_core.relationship.engine import FAVOR_IDLE_DAYS, FAVOR_DAILY_DECAY

    async def _job() -> None:
        if not is_ai_enabled():
            return
        step = FAVOR_DAILY_DECAY
        if step <= 0:
            return
        idle_before = int(_time.time()) - FAVOR_IDLE_DAYS * 86400
        n = await UserFavorability.decay_idle_toward_neutral(step, idle_before)
        if n:
            logger.info(t("log.ai.userfavorability_daily_favorability_decay", n=n, step=step))

    scheduler.add_job(
        func=_job,
        trigger="cron",
        hour=4,
        minute=20,
        id="ai_favorability_daily_decay",
        name="关系温度闲置衰减",
        replace_existing=True,
    )
    logger.info(t("log.ai.userfavorability_daily_favorability_decay_regist"))


async def _init_agent_kits():
    """按 ``kit_slots.*`` 配置装载 Agent 套件。

    排在**最前**：``AgentKit.register`` 只是挂 hook（纯函数注册，重依赖都在 hook 体内
    懒导入），却决定了整条 agent loop 有没有情绪 / 关系 / 记忆 / 工具装配。放在末尾时，
    任何一个前置步骤卡住就会让 hook 总线在整个启动窗口内保持空转——实测 Meme 的一次性
    向量迁移占用 337 秒，期间基准 24 例全部零工具、零记忆注入。
    """
    from gsuid_core.ai_core.kits import load_enabled_kits

    await load_enabled_kits()


async def _init_command_exec():
    from gsuid_core.ai_core.command_exec import init_command_exec

    await init_command_exec()


_AI_CORE_READY = False
_AI_CORE_INITIALIZING = False
_AI_CORE_READY_EVENT: Optional[asyncio.Event] = None


def _get_ready_event() -> asyncio.Event:
    global _AI_CORE_READY_EVENT
    if _AI_CORE_READY_EVENT is None:
        _AI_CORE_READY_EVENT = asyncio.Event()
    return _AI_CORE_READY_EVENT


def is_ai_core_ready() -> bool:
    """AI 核心是否已完成启动初始化。"""
    return _AI_CORE_READY


def is_ai_core_initializing() -> bool:
    """AI 核心是否仍在启动初始化/迁移中。"""
    return _AI_CORE_INITIALIZING


async def wait_ai_core_ready(timeout: float = 300.0) -> bool:
    """等待 AI 核心启动初始化完成，避免迁移期间处理聊天触发旧向量查询。"""
    if _AI_CORE_READY:
        return True
    if not _AI_CORE_INITIALIZING:
        return False
    try:
        await asyncio.wait_for(_get_ready_event().wait(), timeout=timeout)
        return _AI_CORE_READY
    except asyncio.TimeoutError:
        return False


async def _broadcast_ai_state_to_workers() -> None:
    """就绪状态变化时立即同步给独立进程插件，免得它们在心跳间隔内误判「未初始化」。"""
    if not is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        return
    from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

    await get_plugin_supervisor().broadcast_ai_host_state()


async def _init_sparse_bm25_migration() -> None:
    from gsuid_core.ai_core.migrations.sparse_bm25_v1 import migrate_sparse_bm25_vectors

    await migrate_sparse_bm25_vectors()


async def _init_plugin_ai_registers() -> None:
    from gsuid_core.ai_core.skills import register_builtin_core_skills
    from gsuid_core.ai_core.register import run_ai_register_hooks

    register_builtin_core_skills()
    await run_ai_register_hooks()
    if is_module_loaded("gscore_sdk.plugin"):
        from gscore_sdk.plugin import replay_in_process_sdk_ai_tools

        replay_in_process_sdk_ai_tools()
    if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

        sup = get_plugin_supervisor()
        sup.replay_pending_ai_if_enabled()
        await sup.run_all_workers_phase("ai_register")


# AI 各子系统按依赖拓扑顺序初始化（先跑插件 AI 延迟注册，再同步 RAG，MCP Server 靠后）。
_INIT_STEPS = [
    # 套件最先装：只挂 hook，却决定整条 loop 有没有情绪/关系/记忆/工具装配
    ("Agent 套件", _init_agent_kits),
    ("插件 AI 延迟注册", _init_plugin_ai_registers),
    ("RAG", _init_rag),
    ("Persona", _init_persona),
    ("多人格隔离迁移", _init_persona_scope_migration),
    ("跨群隐私隔离无损迁移", _init_cross_group_isolation_migration),
    ("审批中心", _init_approval),
    ("定时任务", _init_scheduled_task),
    ("长任务编排", _init_planning),
    ("Memory", _init_memory),
    ("MCP 工具", _init_mcp_tools),
    ("Meme", _init_meme),
    ("BM25 稀疏向量迁移", _init_sparse_bm25_migration),
    ("统计", _init_statistics),
    ("自主行动", _init_autonomy),
    ("生活手账", _init_journal),
    ("MCP Server", _init_mcp_server),
    ("命令执行", _init_command_exec),
]


@on_core_start
async def init_ai_core():
    """AI 核心统一初始化（后台执行，不阻塞 WS 启动）。"""
    global _AI_CORE_READY, _AI_CORE_INITIALIZING

    # 防并发初始化：状态判断与 _AI_CORE_INITIALIZING 之间无 await，保证原子置位。
    # 避免双流水线并发写 Qdrant 产生文件锁冲突。
    if _AI_CORE_READY or _AI_CORE_INITIALIZING:
        logger.debug(t("log.ai.ai_core_init_running_skipping_ok"))
        return

    if not is_ai_enabled():
        _AI_CORE_READY = True
        _AI_CORE_INITIALIZING = False
        _get_ready_event().set()
        logger.info(t("log.ai.core_init_skip_import_ai_master"))
        await _broadcast_ai_state_to_workers()
        return

    _AI_CORE_READY = False
    _AI_CORE_INITIALIZING = True
    _get_ready_event().clear()
    await _broadcast_ai_state_to_workers()
    start = time.time()
    logger.info(t("log.ai.ai_core_background_initialization_start"))

    # 触发 AI 重依赖导入（sklearn / sentence-transformers / buildin_tools 等）。
    # 放到独立线程执行，避免同步 import 冻住事件循环、阻塞 WS 服务启动。
    import_start = time.time()
    try:
        await asyncio.to_thread(_import_ai_heavy_deps)
    except Exception as e:
        logger.exception(t("log.ai.core_init_fail_import_ai_heavy", e=e))
        _AI_CORE_INITIALIZING = False
        _get_ready_event().set()
        await _broadcast_ai_state_to_workers()
        return

    logger.debug(t("log.ai.ai_core_heavy_dependency_import", p0=time.time() - import_start))

    # 按依赖顺序依次初始化，单步失败仅降级不阻断，保证初始化完成后 ready 事件置位。
    vector_init_fns = frozenset({_init_rag, _init_planning, _init_memory, _init_meme})
    failed_step_fns: set[object] = set()
    try:
        for name, step in _INIT_STEPS:
            step_start = time.time()
            try:
                logger.info(t("log.ai.ai_core_name_start_initializing", name=name))
                step_task = asyncio.create_task(step())
                while not step_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(step_task), timeout=60.0)
                    except asyncio.TimeoutError:
                        logger.warning(
                            t(
                                "log.ai.ai_core_name_initializing_elapsed",
                                name=name,
                                p0=time.time() - step_start,
                            )
                        )
                await step_task
                logger.info(t("log.ai.core_init_done_name_took", name=name, p0=time.time() - step_start))
            except Exception as e:
                failed_step_fns.add(step)
                logger.exception(t("log.ai.ai_core_name_fail_init_failed", name=name, e=e))

        if vector_init_fns.isdisjoint(failed_step_fns):
            from gsuid_core.ai_core.rag.embedding_migration import record_active_embedding_fingerprint

            record_active_embedding_fingerprint()

        if failed_step_fns:
            logger.warning(
                t(
                    "log.ai.core_init_fail_session_ai",
                    p0=time.time() - start,
                )
            )
        else:
            logger.success(t("log.ai.ai_core_initialization_total_ok", p0=time.time() - start))
    finally:
        _AI_CORE_READY = True
        _AI_CORE_INITIALIZING = False
        _get_ready_event().set()
        await _broadcast_ai_state_to_workers()
        # 挂载不进 _INIT_STEPS：READY 之后后台跑，失败不得把就绪改回 false。
        try:
            from gsuid_core.ai_core.cognition.hub import spawn_cognition_mount

            spawn_cognition_mount()
        except Exception as e:
            logger.warning(t("log.ai.cognition_mount_fail", e=e))


@on_core_shutdown(priority=100)
async def close_qdrant_client_on_shutdown() -> None:
    """框架关闭时优雅关闭全局 Qdrant client，释放本地嵌入式 Qdrant 的目录文件锁。

    本地 Qdrant 的文件锁默认只在进程退出时由 OS 释放；显式 close() 让“重启”在
    core_shutdown_execute() 阶段(taskkill 之前)就释放锁，缩短新进程因旧锁未释放而
    迁移/初始化失败的窗口。用最大优先级(最后执行)，确保 Memory/MCP 等仍可能写
    Qdrant 的关机钩子先完成。
    """
    if not is_module_loaded("gsuid_core.ai_core.rag.base"):
        return
    try:
        from gsuid_core.ai_core.rag import base as rag_base

        client = rag_base.client
        if client is None:
            return
        await client.close()
        rag_base.client = None
        logger.info(t("log.ai.ai_core_closed_qdrant_client"))
    except Exception as e:
        logger.debug(t("log.ai.ai_core_close_qdrant_client_fail", e=e))


@on_core_shutdown
async def close_monty_pool_on_shutdown() -> None:
    """关掉代码沙箱的 worker 进程。没人用过 ``run_code`` 时池子不存在。"""
    if not is_module_loaded("gsuid_core.ai_core.monty_exec"):
        return
    from gsuid_core.ai_core.monty_exec import close_monty_pool

    await close_monty_pool()


@on_core_shutdown(priority=-10)
async def cancel_background_tools_on_shutdown() -> None:
    """框架关闭时先于会话落盘取消在途后台长耗时工具与审批续作，避免关机挂起或孤儿协程。"""
    if is_module_loaded("gsuid_core.ai_core.background_tools"):
        from gsuid_core.ai_core.background_tools import shutdown_background_tools

        await shutdown_background_tools()
    if is_module_loaded("gsuid_core.ai_core.approval.center"):
        from gsuid_core.ai_core.approval.center import shutdown_approval_tasks

        await shutdown_approval_tasks()


@on_core_shutdown
async def flush_ai_sessions_on_shutdown() -> None:
    """框架关闭时，强制把所有活跃 AI 会话的日志落盘。

    依赖 `AISessionRegistry.shutdown_all()` 逐个调用 logger.close()，
    确保未达到 10 分钟兜底间隔的会话也能保留完整日志。
    """
    if not is_module_loaded("gsuid_core.ai_core.session_registry"):
        return
    try:
        from gsuid_core.ai_core.session_registry import get_ai_session_registry

        registry = get_ai_session_registry()
        await registry.stop_cleanup_loop()
        closed = registry.shutdown_all()
        if closed:
            logger.info(t("log.ai.aisessionlogger_shutdown_persisted_closed", closed=closed))
    except Exception as e:  # noqa: BLE001
        logger.exception(t("log.ai.aisessionlogger_shutdown_persistence", e=e))


@on_core_shutdown
async def stop_journal_scheduler_on_shutdown() -> None:
    """框架关闭时停止生活手账每小时定时整理任务。"""
    if not is_module_loaded("gsuid_core.ai_core.journal.dream"):
        return
    try:
        from gsuid_core.ai_core.journal.dream import stop_journal_scheduler

        await stop_journal_scheduler()
    except Exception as e:  # noqa: BLE001
        logger.debug(t("log.ai.journal_compact_fail", persona_name="system", e=e))


@on_core_shutdown
async def drain_artifact_index_tasks_on_shutdown() -> None:
    """关闭前收敛在途产物索引与混合集合回填任务；须在 priority=100 的 Qdrant close 之前跑完。"""
    if is_module_loaded("gsuid_core.ai_core.planning.tool_output_store"):
        try:
            from gsuid_core.ai_core.planning.tool_output_store import stop_hybrid_collection_tasks

            await stop_hybrid_collection_tasks()
        except Exception as e:  # noqa: BLE001
            logger.debug(t("log.ai.artifact_index_drain_fail", e=e))
    if is_module_loaded("gsuid_core.ai_core.planning.workspace"):
        try:
            from gsuid_core.ai_core.planning.workspace import drain_pending_index_tasks

            await drain_pending_index_tasks()
        except Exception as e:  # noqa: BLE001
            logger.debug(t("log.ai.artifact_index_drain_fail", e=e))
    if is_module_loaded("gsuid_core.ai_core.planning.outputs_fts"):
        try:
            from gsuid_core.ai_core.planning.outputs_fts import shutdown_outputs_fts

            await shutdown_outputs_fts()
        except Exception as e:  # noqa: BLE001
            logger.debug(t("log.ai.outputs_fts_op_fail", e=e))
