import os
import sys
import signal
import asyncio
import secrets
import argparse
import subprocess
from typing import Dict
from asyncio import CancelledError
from pathlib import Path
from dataclasses import dataclass

from gsuid_core.supervisor import (
    REPO_ROOT,
    DEP_SYNC_TRIED_ENV_KEY,
    is_supervised,
    run_supervisor,
    has_pending_dep_sync,
    clear_pending_dep_sync,
    dependency_sync_command,
)

sys.path.append(str(Path(__file__).resolve().parent))
sys.path.append(str(Path(__file__).resolve().parents[1]))

# from gsuid_core.utils.database.startup import exec_list  # noqa: E402

# 启动横幅：gscore 大号等宽块状字（Unicode block，常见终端可显示）
ASCII_FONT = r"""
   ██████╗ ███████╗ ██████╗ ██████╗ ██████╗ ███████╗
  ██╔════╝ ██╔════╝██╔════╝██╔═══██╗██╔══██╗██╔════╝
  ██║  ███╗███████╗██║     ██║   ██║██████╔╝█████╗
  ██║   ██║╚════██║██║     ██║   ██║██╔══██╗██╔══╝
  ╚██████╔╝███████║╚██████╗╚██████╔╝██║  ██║███████╗
   ╚═════╝ ╚══════╝ ╚═════╝ ╚═════╝ ╚═╝  ╚═╝╚══════╝
"""


@dataclass
class IPStatus:
    failed_count: int = 0
    ban_until: float = 0


async def _flush_pending_dep_sync() -> None:
    """启动前补装上次更新没装上的依赖；此刻本进程还没加载任何第三方 C 扩展。"""
    if not await asyncio.to_thread(has_pending_dep_sync):
        return
    # 守护父进程刚试过：失败就留到下次重启，别在启动里再付一次 uv 开销
    if os.getenv(DEP_SYNC_TRIED_ENV_KEY) == "1":
        return
    if "-h" in sys.argv or "--help" in sys.argv:
        return
    command = await asyncio.to_thread(dependency_sync_command, os.environ, force=True)
    if command is None:
        print("检测到待补装依赖，但未找到 uv，请手动执行 uv sync", flush=True)
        return
    print("检测到待补装依赖，正在补装...", flush=True)
    # cwd 必须是仓库根，否则 uv 可能找不到项目或同步到当前目录里的别的项目
    if (await asyncio.to_thread(subprocess.run, command, cwd=str(REPO_ROOT))).returncode == 0:
        await asyncio.to_thread(clear_pending_dep_sync)
    else:
        print("依赖补装失败，标记保留，下次启动重试", flush=True)


async def serve():
    await _flush_pending_dep_sync()
    # 重依赖放到这里导入：守护父进程也会 import 本模块，但它不需要这些
    import uvicorn
    from fastapi import Header, WebSocket, HTTPException, WebSocketDisconnect
    from msgspec import json as msgjson, to_builtins

    from gsuid_core.version import __version__
    from gsuid_core.shutdown import shutdown_event
    from gsuid_core.startup_info import core_startup_info

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--dev",
        default=False,
        action="store_true",
        help="启用开发模式",
    )
    parser.add_argument(
        "--port",
        default=None,
        type=str,
        help="监听端口（默认: 8765）",
    )
    parser.add_argument(
        "--host",
        default=None,
        type=str,
        help="监听地址 (0.0.0.0 = 监听全部地址，默认: localhost = 只允许本地访问)",
    )
    parser.add_argument(
        "--force-in-process",
        default=False,
        action="store_true",
        help="紧急回滚：强制全部插件以主进程模式加载，忽略独立进程配置",
    )
    args = parser.parse_args()

    import time

    start_time = time.time()

    from gsuid_core.i18n import t
    from gsuid_core.logger import logger
    from gsuid_core.utils.database.base_models import init_database

    await init_database()

    from gsuid_core.gss import gss, load_gss  # noqa: E402

    if args.force_in_process:
        from gsuid_core.runtime_bridge.state import set_force_in_process

        set_force_in_process(True)

    await load_gss(args.dev)

    # 注册 AI 核心后台初始化钩子（init_ai_core）。该模块本身很轻量，
    # 重依赖（buildin_tools 等）的导入推迟到 WS 启动后的后台阶段执行。
    import gsuid_core.ai_core.startup  # noqa: F401
    from gsuid_core.bot import _Bot
    from gsuid_core.config import core_config
    from gsuid_core.models import MessageReceive
    from gsuid_core.handler import _INBOUND_SLOTS, handle_event, run_inbound_event, decode_inbound_frame
    from gsuid_core.security_manager import sec_manager
    from gsuid_core.utils.database.startup import (  # noqa: F401
        trans_adapter as ta,
    )

    if args.port:
        core_config.set_config("PORT", args.port)
    if args.host:
        core_config.set_config("HOST", args.host)

    HOST = core_config.get_config("HOST").lower()
    PORT = int(core_config.get_config("PORT"))
    ENABLE_HTTP = core_config.get_config("ENABLE_HTTP")
    WS_SECRET_TOKEN = core_config.get_config("WS_TOKEN") or ""

    if HOST == "all" or HOST == "none" or HOST == "dual" or not HOST:
        HOST = None

    from gsuid_core.webconsole.web_api import LIVECHAT_WS_BOT_ID, livechat_ws_authorized

    from .app_life import app

    @app.websocket("/ws/{bot_id}")
    async def websocket_endpoint(websocket: WebSocket, bot_id: str):
        if not websocket.client:
            return

        client_host = websocket.client.host
        token = websocket.query_params.get("token")

        if sec_manager.is_banned(client_host):
            logger.warning(t("log.core.reject_banned_ip", client_host=client_host))
            await websocket.close(code=1008)  # Policy Violation
            return

        if bot_id == LIVECHAT_WS_BOT_ID:
            if not livechat_ws_authorized(token):
                if not sec_manager.is_trusted(client_host):
                    sec_manager.record_failure(client_host)
                logger.warning(t("log.core.illegal_access", client_host=client_host, bot_id=bot_id))
                await websocket.close(code=1008)
                return
        elif not sec_manager.is_trusted(client_host):
            if not WS_SECRET_TOKEN:
                logger.warning(t("log.core.no_ws_token"))
                await websocket.close(code=1008)
                return

            if not token or not secrets.compare_digest(token, WS_SECRET_TOKEN):
                sec_manager.record_failure(client_host)
                logger.warning(t("log.core.illegal_access", client_host=client_host, bot_id=bot_id))
                count = sec_manager.status[client_host].failed_count
                logger.warning(t("log.core.token_error", remaining=5 - count))
                await websocket.close(code=1008)
                return
            else:
                sec_manager.record_success(client_host)

        try:
            bot = await gss.connect(websocket, bot_id)
            inbound_slots = asyncio.Semaphore(_INBOUND_SLOTS)

            async def start():
                try:
                    while not shutdown_event.is_set():
                        try:
                            # 使用 wait_for 添加超时，以便定期检查 shutdown_event
                            data = await asyncio.wait_for(websocket.receive_bytes(), timeout=1.0)
                            msg = decode_inbound_frame(data, bot_id)
                            if msg is None:
                                continue
                            # 优先拦截 recall_message_id 回执，避免其进入正常消息管道
                            if bot.resolve_recall(msg):
                                continue
                            bot._add_bg_task(asyncio.create_task(run_inbound_event(bot, msg, inbound_slots)))
                        except asyncio.TimeoutError:
                            continue
                        except WebSocketDisconnect:
                            break
                        except (ConnectionResetError, ConnectionAbortedError):
                            # Windows ProactorEventLoop: 客户端异常断开时抛出
                            # [WinError 995] 由于线程退出或应用程序请求，已中止 I/O 操作
                            logger.debug(t("log.core.gscore_websocket_connection_reset", bot_id=bot_id))
                            break
                except CancelledError:
                    pass
                finally:
                    await gss.disconnect(bot_id, websocket)

            async def process():
                try:
                    await bot._process(shutdown_event)
                except CancelledError:
                    pass

            logger.info(t("log.core.ws_starting"))
            # 任一结束(通常是 start 断连返回)即取消另一个, 避免 _process 残留消费同一队列
            process_task = asyncio.create_task(process())
            start_task = asyncio.create_task(start())
            try:
                await asyncio.wait(
                    {process_task, start_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for _t in (process_task, start_task):
                    if not _t.done():
                        _t.cancel()
                # 取回两个子任务结果, 避免 "exception never retrieved" 告警
                _results = await asyncio.gather(process_task, start_task, return_exceptions=True)
            # 子任务有真实异常(非取消)则向上抛; 放在 finally 外, 不吞外层取消
            for _r in _results:
                if isinstance(_r, BaseException) and not isinstance(_r, CancelledError):
                    raise _r
        finally:
            await gss.disconnect(bot_id, websocket)

    if ENABLE_HTTP:
        _bot = _Bot("HTTP")

        @app.post("/api/send_msg")
        async def sendMsg(
            msg: Dict,
            x_ws_token: str | None = Header(default=None, alias="X-WS-Token"),
            authorization: str | None = Header(default=None),
        ):
            provided = x_ws_token
            if not provided and authorization and authorization.startswith("Bearer "):
                provided = authorization[7:]
            if not WS_SECRET_TOKEN:
                raise HTTPException(status_code=401, detail="WS_TOKEN 未配置，拒绝 /api/send_msg")
            if not provided or not secrets.compare_digest(provided, WS_SECRET_TOKEN):
                raise HTTPException(status_code=401, detail="未授权")
            data = msgjson.encode(msg)
            MR = msgjson.Decoder(MessageReceive).decode(data)
            result = await handle_event(_bot, MR, True)
            if result:
                return {"status_code": 200, "data": to_builtins(result)}
            else:
                return {"status_code": -100, "data": None}

    config = uvicorn.Config(
        app,
        host=HOST,  # type: ignore
        port=PORT,
        log_config=None,
        loop="asyncio",
    )

    # 设置信号处理，在收到 SIGINT/SIGTERM 时设置 shutdown_event
    # 注意：uvicorn 也会处理这些信号，这里主要是为了通知所有任务
    loop = asyncio.get_event_loop()

    def set_shutdown_event():
        logger.info(t("log.core.shutdown_signal"))
        shutdown_event.set()

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, set_shutdown_event)
    except NotImplementedError:
        # Windows 不支持 add_signal_handler，仅依赖 uvicorn 的信号处理
        logger.debug(t("log.core.no_signal_handler"))

    server = uvicorn.Server(config)
    end_time = time.time()
    logger.success(t("log.core.startup_banner", ascii_font=ASCII_FONT, version=__version__))
    duration = round(end_time - start_time, 2)
    core_startup_info.duration = duration

    from gsuid_core.sv import SL

    trigger_count = sum(len(sv.TL) for sv in SL.lst.values())
    plugin_count = len(SL.plugins)
    sv_count = len(SL.lst)
    logger.success(t("log.core.startup_done", duration=duration, version=__version__))
    logger.success(
        t(
            "log.core.startup_counts",
            plugin_count=plugin_count,
            sv_count=sv_count,
            trigger_count=trigger_count,
        )
    )

    # AI 核心统计（仅在 AI 功能启用时显示）
    try:
        from gsuid_core.ai_core.configs.ai_config import ai_config

        if ai_config.get_config("enable").data:
            from gsuid_core.ai_core.register import _TOOL_REGISTRY, get_all_tools
            from gsuid_core.ai_core.configs.models import SUPPORTED_PROVIDERS
            from gsuid_core.ai_core.persona.resource import list_available_personas
            from gsuid_core.ai_core.configs.provider_config_manager import (
                list_available_provider_configs,
            )

            ai_tool_count = len(get_all_tools())
            trigger_ai_tool_count = len(_TOOL_REGISTRY["by_trigger"]) if "by_trigger" in _TOOL_REGISTRY else 0
            persona_count = len(list_available_personas())
            config_count = sum(len(list_available_provider_configs(p)) for p in SUPPORTED_PROVIDERS)

            logger.success(
                t(
                    "log.core.ai_counts",
                    ai_tool_count=ai_tool_count,
                    trigger_ai_tool_count=trigger_ai_tool_count,
                    persona_count=persona_count,
                    config_count=config_count,
                )
            )
    except Exception as e:
        logger.debug(t("log.core.ai_stats_fail", error=e))

    await server.serve()


def main() -> int:
    """`core` 命令入口：没被守护时自己当守护父进程，被守护的子进程才真正起服务。"""
    if not is_supervised():
        return run_supervisor(sys.argv[1:])
    try:
        asyncio.run(serve())
    except (ConnectionResetError, ConnectionAbortedError):
        # Windows ProactorEventLoop: 客户端异常断开时可能逃逸到顶层
        pass
    except asyncio.InvalidStateError:
        # Windows ProactorEventLoop 已知问题: 连接重置时 set_exception
        # 可能被调用在已终态的 Future 上，导致 InvalidStateError 逃逸
        pass
    except KeyboardInterrupt:
        # uvicorn 关完服务会把捕获的 SIGINT 重新抛出，这里收掉免得刷一屏 traceback
        return 130
    return 0


# spawn 出来的子进程会以 __mp_main__ 重新 import 本模块，不能在 import 时启动服务
if __name__ == "__main__":
    sys.exit(main())
