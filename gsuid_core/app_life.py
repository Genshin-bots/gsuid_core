import os
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from gsuid_core.aps import start_scheduler, shutdown_scheduler
from gsuid_core.i18n import t
from gsuid_core.logger import logger, clean_trace_collector
from gsuid_core.server import core_start_execute, core_shutdown_execute, core_start_before_execute
from gsuid_core.shutdown import shutdown_event


@asynccontextmanager
async def lifespan(app: FastAPI):
    from gsuid_core.utils.playwright_autofix import ensure_chromium
    from gsuid_core.webconsole.setup_frontend import setup_frontend_b
    from gsuid_core.utils.download_resource.download_core import check_speed

    # 先执行启动前钩子（数据库迁移、全局变量加载等），阻塞式
    await core_start_before_execute()
    from gsuid_core.ai_core.gate import is_module_loaded

    if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

        await get_plugin_supervisor().run_all_workers_phase("before")

    # 会话页的实时推送要把消息从任意线程投回主循环，先把循环交给 hub
    from gsuid_core.message_history.hub import get_history_hub
    from gsuid_core.message_history.cache import bind_loop as bind_cache_loop

    get_history_hub().bind_loop(asyncio.get_running_loop())
    # 消息缓存的后台写入协程也要挂在这个循环上（未开启缓存时它只是空转）
    bind_cache_loop(asyncio.get_running_loop())

    asyncio.create_task(check_speed())
    asyncio.create_task(core_start_execute())
    if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

        asyncio.create_task(get_plugin_supervisor().run_all_workers_phase("start"))

    # playwright 的 chromium 绑死自身版本的 revision，升级后后台补齐；失败只告警
    asyncio.create_task(ensure_chromium())

    async def _bgsetup_frontend_b():
        try:
            await setup_frontend_b()
        except Exception as e:
            logger.exception(t("log.core.web_console_background_initialization_fail", e=e))

    asyncio.create_task(_bgsetup_frontend_b())

    await start_scheduler()

    # 图床延迟删除巡检：台账落库，重启后继续删上次没删完的文件
    from gsuid_core.utils.upload.manager import start_media_host_cleanup

    start_media_host_cleanup()

    # 日志缓冲不再需要周期性清空：内存已由 LOG_HISTORY_MAXLEN + LOG_HISTORY_MAX_CHARS
    # 在 append 时按需淘汰保证有界；清空只会抹掉网页控制台的回放积压（见 logger.clean_log）
    asyncio.create_task(clean_trace_collector())

    yield

    logger.info(t("log.core.gscore_shutdown_process_setting_start"))
    shutdown_event.set()

    await shutdown_scheduler()
    if is_module_loaded("gsuid_core.utils.upload.manager"):
        from gsuid_core.utils.upload.manager import stop_media_host_cleanup

        await stop_media_host_cleanup()
    if is_module_loaded("gsuid_core.runtime_bridge.supervisor"):
        from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

        await get_plugin_supervisor().shutdown_all()
    await core_shutdown_execute()


_ENABLE_OPENAPI = os.getenv("GSUID_ENABLE_OPENAPI", "").lower() in ("1", "true", "yes")
app = FastAPI(
    lifespan=lifespan,
    docs_url="/docs" if _ENABLE_OPENAPI else None,
    redoc_url="/redoc" if _ENABLE_OPENAPI else None,
    openapi_url="/openapi.json" if _ENABLE_OPENAPI else None,
)

from starlette.middleware.gzip import GZipMiddleware  # noqa: E402

from gsuid_core.http_trace_middleware import HttpTraceMiddleware  # noqa: E402

app.add_middleware(HttpTraceMiddleware)
# 动态 gzip 中间件兜底未压缩文本，自动跳过 text/event-stream 保证 SSE 实时推流。
app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=6)

from gsuid_core.web_cors_middleware import WebCorsMiddleware  # noqa: E402

# 最外层：预检在进 gzip / trace 之前应答。名单为空时请求原样放行。
app.add_middleware(WebCorsMiddleware)

from gsuid_core.ai_core.gate import is_ai_enabled  # noqa: E402

if is_ai_enabled():
    from gsuid_core.ai_core.http_agent.runtime import register_http_agent_routes

    register_http_agent_routes(app)
else:
    logger.info(t("log.ai.http_agent_skip_ai_disabled"))
