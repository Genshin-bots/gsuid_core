"""插件进程隔离架构（gscore-sdk + runtime_bridge）契约与端到端回归测试。"""

from __future__ import annotations

import os
import uuid
import shutil
import asyncio
import datetime
import tempfile
from decimal import Decimal
from pathlib import Path

import pytest
from sqlmodel import SQLModel, col, select
from pydantic_core import ValidationError
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gsuid_core.bot import Bot, _Bot
from gsuid_core.gss import gss
from tests._support import make_session_record


def test_sdk_wire_rm_proxy_hmac_and_sdk_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 gscore-sdk 单一真值源、AI 热开补注册与注销、wire 编解码、RM 归属及 get_client_ip 验签。"""

    async def _scenario() -> None:
        import gscore_sdk
        from gscore_sdk import Plugin as SdkPlugin, MockContext, make_mock_event
        from gsuid_core.sv import SL
        from gscore_sdk.plugin import (
            unregister_sdk_plugin,
            get_local_meta_service,
            get_registered_sdk_plugins,
            replay_in_process_sdk_ai_tools,
        )
        from gsuid_core.models import Event as CoreEvent, Message as CoreMessage
        from gsuid_core.ai_core import gate as ai_gate, register as ai_reg
        from gscore_sdk.wire.codec import event_to_wire, wire_to_event
        from gsuid_core.message_models import Button as CoreButton
        from gsuid_core.runtime_bridge import spool as spool_mod
        from gscore_sdk.wire.rpc_frames import RmFlushItem, RmBatchFlushReq
        from gsuid_core.runtime_bridge.state import read_plugin_runtime_config
        from gsuid_core.utils.resource_manager import RM
        from gsuid_core.runtime_bridge.web_proxy import (
            sign_internal_proxy_headers,
            verify_internal_proxy_headers,
        )
        from gsuid_core.webconsole.session_store import SessionRecord
        from gsuid_core.runtime_bridge.rm_rpc_host import handle_rm_batch_flush_rpc
        from gsuid_core.runtime_bridge.caller_resolve import resolve_caller_plugin_name
        from gsuid_core.utils.plugins_config.gs_config import core_plugins_config

        assert gscore_sdk.Event is CoreEvent
        assert gscore_sdk.Message is CoreMessage
        assert gscore_sdk.Button is CoreButton
        assert gscore_sdk.__version__ == "0.1.4"

        # SDK 0.1.3 控制接口（kick + wait_result）离线夹具与宿主 supervisor / InProcessBackend 契约
        import json

        from gscore_sdk.wire.rpc_frames import BotSendReq, BotSendResp
        from gscore_sdk.runtime.in_process import InProcessBackend
        from gsuid_core.runtime_bridge.supervisor import PluginSupervisor, _WorkerRecord

        ctrl_mock = MockContext(make_mock_event("kick", user_id="100000001", group_id="group_1"))
        assert await ctrl_mock.kick("100000002", wait_result=True) is True
        assert await ctrl_mock.ban("100000002", 60, wait_result=True) is True
        assert await ctrl_mock.unsend("m_ctrl", wait_result=True) is True
        assert ctrl_mock.mock_backend.kicked_users == ["100000002"]
        assert ctrl_mock.mock_backend.banned_users == [("100000002", 60)]
        assert ctrl_mock.mock_backend.unsent_ids == ["m_ctrl"]

        # 宿主侧 BotSendReq(action="kick") 与 wait_result 控制回执透传
        ctrl_ev = CoreEvent(
            bot_id="onebot",
            bot_self_id="200000001",
            user_type="group",
            group_id="group_1",
            user_id="100000001",
            WS_BOT_ID="ws_ctrl_sdk",
        )
        low_ctrl = _Bot("ws_ctrl_sdk")
        live_ctrl_bot = Bot(low_ctrl, ctrl_ev)
        sup_probe = PluginSupervisor()
        rec_probe = _WorkerRecord(plugin_name="sdk_ctrl_probe")
        sup_probe._active_invoke_bots["inv_ctrl"] = ("sdk_ctrl_probe", live_ctrl_bot, True)
        # 未连接 WS 时 wait_result=True 返回非空错误原因并经 BotSendResp.control_result 透传
        resp_kick = await sup_probe._handle_bot_send_req(
            rec_probe,
            BotSendReq(
                invoke_id="inv_ctrl",
                ws_bot_id="ws_ctrl_sdk",
                event=event_to_wire(ctrl_ev),
                action="kick",
                extra_json=json.dumps({"user_id": "100000002", "group_id": "group_1", "wait_result": True}),
            ),
        )
        assert isinstance(resp_kick, BotSendResp) and resp_kick.ok
        assert isinstance(resp_kick.control_result, str) and resp_kick.control_result != ""
        # InProcessBackend wait_result=True 仅在空串成功时返回 True，失败返回 False
        inproc_ctrl = InProcessBackend(live_ctrl_bot)
        assert await inproc_ctrl.kick("inv_ctrl", ctrl_ev, "100000002", wait_result=True) is False
        assert await inproc_ctrl.kick("inv_ctrl", ctrl_ev, "100000002", wait_result=False) is True
        low_ctrl.clear_send_queue()

        # AI 关闭期加载的主进程 SDK 插件，热开 AI 后须被 replay_in_process_sdk_ai_tools 幂等补注册
        orig_ai_enabled = ai_gate.is_ai_enabled
        monkeypatch.setattr(ai_gate, "is_ai_enabled", lambda: False)
        sdk_p = SdkPlugin("sdk_unit_probe", prefix=["/"])

        @sdk_p.on_command("ping", to_ai="探活测试")
        async def _sdk_ping(ctx: gscore_sdk.Context, ev: CoreEvent) -> None:
            await ctx.send(f"pong:{ev.text}")

        @sdk_p.ai_tool(covers=["计算加法"], visible_rule="admin_only")
        async def sdk_add_probe(ctx: gscore_sdk.Context, a: int, b: int = 1) -> str:
            """两数相加。"""
            return f"{ctx.ev.user_id}:{a + b}"

        @sdk_p.ai_tool(covers=["同名参数探针"])
        async def sdk_ctx_param_probe(ctx: str) -> str:
            """验证业务参数名为 ctx 时不与框架包装参数冲突。"""
            return f"biz:{ctx}"

        @sdk_p.meta_service("greet")
        async def _sdk_greet(name: str = "world") -> str:
            return f"hi:{name}"

        try:
            all_names_off = {n for cat in ai_reg.get_registered_tools().values() for n in cat}
            assert "sdk_add_probe" not in all_names_off

            monkeypatch.setattr(ai_gate, "is_ai_enabled", lambda: True)
            assert replay_in_process_sdk_ai_tools() >= 2
            all_tools_on = {n: tb for cat in ai_reg.get_registered_tools().values() for n, tb in cat.items()}
            assert "sdk_add_probe" in all_tools_on and all_tools_on["sdk_add_probe"].plugin == "sdk_unit_probe"
            assert "sdk_ctx_param_probe" in all_tools_on
            # 再次重放幂等不重复注册
            assert sdk_p.replay_host_ai_tools() == 0

            cat = sdk_p.build_catalog()
            assert cat.svs[0].triggers[0].prefix == "/"
            assert "sdk_unit_probe" in SL.lst and SL.lst["sdk_unit_probe"].self_plugin_name == "sdk_unit_probe"

            mock_ctx = MockContext(make_mock_event("ok", command="ping", user_id="100000001", group_id="group_1"))
            await sdk_p.dispatch_trigger(cat.svs[0].triggers[0].trigger_id, mock_ctx, mock_ctx.ev)
            assert mock_ctx.sent_messages == ["pong:ok"]
            assert await sdk_p.dispatch_tool("sdk_add_probe", {"a": 4, "b": 5}, ctx=mock_ctx) == "100000001:9"
            # LLM 伪造传入 ctx 参数不得绕过框架强制注入真实 Context
            assert (
                await sdk_p.dispatch_tool("sdk_add_probe", {"ctx": "SPOOFED_BY_LLM", "a": 2, "b": 3}, ctx=mock_ctx)
                == "100000001:5"
            )
            assert await sdk_p.dispatch_tool("sdk_ctx_param_probe", {"ctx": "payload"}, ctx=mock_ctx) == "biz:payload"
            assert await sdk_p.dispatch_service("greet", {"name": "测试用户A"}) == "hi:测试用户A"
            assert "sdk_unit_probe" in get_registered_sdk_plugins()
            assert get_local_meta_service("sdk_unit_probe", "greet") is not None

            # 注销后须清空全局 SDK 插件表与本地 @meta_service 闭包
            unregister_sdk_plugin("sdk_unit_probe")
            assert "sdk_unit_probe" not in get_registered_sdk_plugins()
            assert get_local_meta_service("sdk_unit_probe", "greet") is None
        finally:
            monkeypatch.setattr(ai_gate, "is_ai_enabled", orig_ai_enabled)
            unregister_sdk_plugin("sdk_unit_probe")
            for cat_dict in ai_reg.get_registered_tools().values():
                cat_dict.pop("sdk_add_probe", None)
                cat_dict.pop("sdk_ctx_param_probe", None)
            SL.lst.pop("sdk_unit_probe", None)
            SL.plugins.pop("sdk_unit_probe", None)

        # EventWireDTO 保留可选正则 None 分组与嵌套 node 内的 Message 实例
        nested_ev = CoreEvent(
            bot_id="OneBot",
            user_id="100000001",
            regex_group=("hit", None),
            regex_dict={"a": "hit", "b": None},
            content=[CoreMessage(type="node", data=[CoreMessage(type="text", data="inner_node")])],
        )
        ev_rt = wire_to_event(event_to_wire(nested_ev))
        assert ev_rt.regex_group == ("hit", None) and ev_rt.regex_dict == {"a": "hit", "b": None}
        assert len(ev_rt.content) == 1 and isinstance(ev_rt.content[0].data, list)
        assert isinstance(ev_rt.content[0].data[0], CoreMessage) and ev_rt.content[0].data[0].data == "inner_node"

        # RM 批量刷宿主：>= 64KB 文本保留 str，拒绝非法 ID 与跨插件覆写，且完全隔离在临时目录
        valid_rid = "img_0123456789abcdef"
        big_b64 = "base64://" + ("A" * (70 * 1024))
        orig_get_spool = spool_mod.get_ipc_spool_dir
        with tempfile.TemporaryDirectory() as td:
            spool_root = Path(td)
            spool_mod.get_ipc_spool_dir = lambda: spool_root
            try:
                blob_txt = spool_mod.write_spool_blob_sync(
                    "中文插件甲", 1, big_b64.encode("utf-8"), media_kind="image", is_text=True, spool_dir=spool_root
                )
                flush_res = await handle_rm_batch_flush_rpc(
                    RmBatchFlushReq(items=[RmFlushItem(resource_id=valid_rid, kind="image", blob=blob_txt)]),
                    authenticated_plugin="中文插件甲",
                )
                assert flush_res.ok is True
                peeked_big = await RM.apeek(valid_rid)
                assert isinstance(peeked_big, str) and peeked_big == big_b64

                bad_id = await handle_rm_batch_flush_rpc(
                    RmBatchFlushReq(items=[RmFlushItem(resource_id="img_bad_id", kind="image", inline_str="x")]),
                    authenticated_plugin="中文插件甲",
                )
                assert bad_id.ok is False

                hijack = await handle_rm_batch_flush_rpc(
                    RmBatchFlushReq(items=[RmFlushItem(resource_id=valid_rid, kind="image", inline_str="evil")]),
                    authenticated_plugin="中文插件乙",
                )
                assert hijack.ok is False and await RM.apeek(valid_rid) == big_b64
            finally:
                spool_mod.get_ipc_spool_dir = orig_get_spool
                RM.unregister(valid_rid)
        assert spool_mod.sanitize_plugin_slug("中文插件甲") != spool_mod.sanitize_plugin_slug("中文插件乙")

        img_id = await RM.aregister(b"\x89PNG\r\n\x1a\nfake_png")
        aud_id = await RM.aregister_audio(b"fake_audio")
        vid_id = await RM.aregister_video(b"fake_video")
        fil_id = await RM.aregister_file("demo.txt|aGVsbG8=")
        try:
            assert await RM.ahas(img_id) is True
            assert await RM.apeek(img_id) == b"\x89PNG\r\n\x1a\nfake_png"
            assert await RM.ahas(aud_id) is True and await RM.ahas(vid_id) is True
            assert fil_id is not None and await RM.ahas(fil_id) is True
        finally:
            for rid in (img_id, aud_id, vid_id, fil_id):
                if rid is not None:
                    RM.unregister(rid)

        # 中文用户名经 HMAC 签发后须保持纯 ASCII 头值，并严格绑定 method + path
        sess: SessionRecord = {
            "user": {"id": "u1", "name": "测试管理员", "role": "admin"},
            "email": "admin@example.invalid",
            "created": "2026-12-25T00:00:00",
            "expires": "2026-12-27T00:00:00",
        }
        secret = "unit_test_worker_secret_hex"
        hdrs = sign_internal_proxy_headers(
            secret, client_ip="203.0.113.10", session=sess, method="GET", path="/api/demo/info"
        )
        assert all(v.isascii() for v in hdrs.values())
        ip_ok, sess_ok = verify_internal_proxy_headers(secret, hdrs, method="GET", path="/api/demo/info")
        assert ip_ok == "203.0.113.10" and sess_ok is not None and sess_ok["user"]["name"] == "测试管理员"
        assert verify_internal_proxy_headers(secret, hdrs, method="GET", path="/api/demo/other") == (None, None)
        tampered = dict(hdrs)
        tampered["x-gscore-internal-ip"] = "127.0.0.1"
        assert verify_internal_proxy_headers(secret, tampered, method="GET", path="/api/demo/info") == (None, None)
        assert verify_internal_proxy_headers("wrong_secret", hdrs) == (None, None)

        assert core_plugins_config is not None
        assert read_plugin_runtime_config("_nonexistent_probe_plg")[0] == "in_process"
        assert resolve_caller_plugin_name() is None

        # 回归：畸形 b64 marker 不炸解包、TypedConfig 补丁类型强转、TCP_NODELAY 适配 TransportSocket
        from gscore_sdk.config import ConfigField, TypedConfig
        from gscore_sdk.wire.codec import EventWireDTO
        from gsuid_core.runtime_bridge import state as rb_state
        from gscore_sdk.wire.rpc_frames import RmAsyncReq
        from gscore_sdk.runtime.ipc_transport import _SocketLike
        from gsuid_core.runtime_bridge.rm_rpc_host import handle_rm_async_rpc
        from gsuid_core.runtime_bridge.caller_resolve import _is_wrapper_frame

        bad_b64_dto = EventWireDTO(
            bot_id="OneBot",
            content_json='[{"type": "text", "data": {"__gscore_b64__": "!!!"}}]',
        )
        bad_b64_ev = wire_to_event(bad_b64_dto)
        assert bad_b64_ev.content[0].data == {"__gscore_b64__": "!!!"}

        with tempfile.TemporaryDirectory() as td_cfg:
            tcfg = TypedConfig(
                "demo_tcfg",
                {"n": ConfigField("数量", "测试", 1), "flag": ConfigField("开关", "测试", True)},
                path=Path(td_cfg) / "c.json",
            )
            tcfg.apply_patch("n", '"42"')
            tcfg.apply_patch("flag", '"false"')
            assert tcfg.get("n") == 42 and tcfg.get("flag") is False

        class _FakeTransportSock:
            def setsockopt(self, level: int, optname: int, value: int) -> None:
                del level, optname, value

        assert isinstance(_FakeTransportSock(), _SocketLike)

        # 回归：PluginAPI() 所在 plugin_page.py 属于包装帧；RM RPC 拦截 SSRF 与跨插件读取；state 负缓存防风暴
        assert _is_wrapper_frame(str(Path("gsuid_core") / "webconsole" / "plugin_page.py")) is True
        ssrf_resp = await handle_rm_async_rpc(
            "demo_plg", RmAsyncReq(op="aregister", inline_str="http://127.0.0.1/internal.png")
        )
        assert ssrf_resp.ok is False
        for bad_rm_req in (
            RmAsyncReq(op="aregister", inline_str="http://100.100.100.200/latest/meta-data"),
            RmAsyncReq(op="aregister", inline_str="link:///etc/secret.png"),
            RmAsyncReq(op="aregister", inline_str="link://HTTP://127.0.0.1:8765/internal.png"),
            RmAsyncReq(op="aregister_file", inline_str="link://http://127.0.0.1/a.bin"),
            RmAsyncReq(op="aregister_file", inline_str="evil.txt|http://127.0.0.1:8765/api/core"),
            RmAsyncReq(op="aregister_file", inline_str="evil.txt|link://http://127.0.0.1:8765/api/core"),
            RmAsyncReq(op="aregister_file", inline_str="/etc/passwd"),
        ):
            bad_rm_resp = await handle_rm_async_rpc("demo_plg", bad_rm_req)
            assert bad_rm_resp.ok is False, bad_rm_req
        bad_batch_file = await handle_rm_batch_flush_rpc(
            RmBatchFlushReq(
                items=[
                    RmFlushItem(
                        resource_id="fil_0123456789abcdef",
                        kind="file",
                        inline_str="evil.txt|http://127.0.0.1:8765/api/core",
                    )
                ]
            ),
            authenticated_plugin="demo_plg",
        )
        assert bad_batch_file.ok is False
        assert rb_state.normalize_plugin_key("插件甲") != rb_state.normalize_plugin_key("插件乙")
        assert rb_state.normalize_plugin_key("插件甲") != ""
        from gscore_sdk.runtime.ipc_transport import verify_worker_hmac

        assert verify_worker_hmac("sec", "nonce", "非ASCII_é") is False
        own_reg = await handle_rm_async_rpc("owner_plg", RmAsyncReq(op="aregister", inline_bytes=b"owner_secret"))
        assert own_reg.ok is True and own_reg.resource_id
        try:
            cross_peek = await handle_rm_async_rpc("other_plg", RmAsyncReq(op="apeek", resource_id=own_reg.resource_id))
            assert cross_peek.ok is False
            own_peek = await handle_rm_async_rpc("owner_plg", RmAsyncReq(op="apeek", resource_id=own_reg.resource_id))
            assert own_peek.ok is True and own_peek.data_bytes == b"owner_secret"
        finally:
            RM.unregister(own_reg.resource_id)

        neg_scans = 0
        from gsuid_core.runtime_bridge import isolation_check as iso_chk_mod

        def _counting_all() -> dict[str, iso_chk_mod.IsolationCheckReport]:
            nonlocal neg_scans
            neg_scans += 1
            return {}

        rb_state.invalidate_readonly_isolation_cache()
        monkeypatch.setattr(iso_chk_mod, "check_all_plugins_isolation", _counting_all)
        monkeypatch.setattr(ai_gate, "is_module_loaded", lambda _m: False)
        try:
            info1 = await rb_state.aget_plugin_runtime_info_lazy("_neg_cache_missing_plg")
            info2 = await rb_state.aget_plugin_runtime_info_lazy("_neg_cache_missing_plg")
            assert info1["can_isolate"] is False and info2["can_isolate"] is False
            assert neg_scans == 1
        finally:
            rb_state.invalidate_readonly_isolation_cache()

    asyncio.run(_scenario())


def test_db_rpc_authorizer_transactions_and_admin_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 DB RPC 只读热池/写闸/SAVEPOINT/Authorizer 与独立插件 AdminTableSpec/热备路径挂载。"""

    async def _scenario() -> None:
        import sqlite3

        from gscore_sdk.wire.catalog import AdminTableSpec, AdminColumnSpec
        from gsuid_core.utils.backup import hints as backup_hints
        from gsuid_core.runtime_bridge import db_admin_proxy as dap_mod
        from gsuid_core.utils.database import admin_api
        from gscore_sdk.wire.rpc_frames import RpcFrame, DbTxEndReq, DbTxExecReq, RpcEnvelope, DbQueryRoReq
        from gsuid_core.utils.database.bind import iter_live_sqlite_paths
        from gscore_sdk.runtime.ipc_transport import MultiplexedRpcChannel
        from gsuid_core.utils.database.models import CoreGroup
        from gsuid_core.runtime_bridge.db_rpc_host import (
            HostDbRpcServer,
            decode_sql_rows,
            encode_sql_rows,
            decode_sql_params,
            encode_sql_params,
        )
        from gsuid_core.runtime_bridge.db_rpc_worker import (
            create_rpc_async_engine,
            set_db_rpc_write_context,
            reset_db_rpc_write_context,
        )

        db_file = tmp_path / "rpc_core.db"
        setup_eng = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
        async with setup_eng.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        setup_maker = async_sessionmaker(setup_eng, expire_on_commit=False, class_=AsyncSession)
        async with setup_maker() as s0:
            s0.add(CoreGroup(bot_id="bot-init", group_id="group-a", group_name="初始群"))
            await s0.commit()
        await setup_eng.dispose()

        rpc_server = HostDbRpcServer(db_path=db_file, ro_pool_size=2)
        srv_channels: list[MultiplexedRpcChannel] = []

        async def _on_db_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            async def _handle(env: RpcEnvelope) -> RpcFrame | None:
                f = env.frame
                if isinstance(f, DbQueryRoReq):
                    return await rpc_server.handle_query_ro(f)
                if isinstance(f, DbTxExecReq):
                    return await rpc_server.handle_tx_exec("w_db_test", f)
                if isinstance(f, DbTxEndReq):
                    return await rpc_server.handle_tx_end("w_db_test", f)
                return None

            ch = MultiplexedRpcChannel(reader, writer, is_host=True, on_request=_handle)
            srv_channels.append(ch)
            ch.start()

        tcp_srv = await asyncio.start_server(_on_db_client, "127.0.0.1", 0)
        try:
            sock_port = int(tcp_srv.sockets[0].getsockname()[1])
            c_r, c_w = await asyncio.open_connection("127.0.0.1", sock_port)
            client_ch = MultiplexedRpcChannel(c_r, c_w, is_host=False)
            client_ch.start()
            rpc_eng = create_rpc_async_engine(client_ch)
            rpc_maker = async_sessionmaker(rpc_eng, expire_on_commit=False, class_=AsyncSession)
            try:
                async with rpc_maker() as s_ro:
                    ro_res = await s_ro.execute(select(col(CoreGroup.group_id)))
                    assert "group-a" in [r[0] for r in ro_res.all()]

                async with rpc_maker() as s_lazy:
                    before_rows = (await s_lazy.execute(select(col(CoreGroup.group_id)))).all()
                    assert len(before_rows) >= 1
                    s_lazy.add(CoreGroup(bot_id="bot-rpc", group_id="group-rpc-1", group_name="RPC测试群"))
                    await s_lazy.commit()

                async with rpc_maker() as s_chk:
                    found = (
                        await s_chk.execute(select(CoreGroup).where(col(CoreGroup.group_id) == "group-rpc-1"))
                    ).scalar_one_or_none()
                    assert found is not None and found.group_name == "RPC测试群"

                tok_w = set_db_rpc_write_context(True, budget_s=5.0)
                try:
                    async with rpc_maker() as s_sp:
                        s_sp.add(CoreGroup(bot_id="bot-rpc", group_id="group-sp-keep", group_name="保留"))
                        await s_sp.flush()
                        try:
                            async with s_sp.begin_nested():
                                s_sp.add(CoreGroup(bot_id="bot-rpc", group_id="group-sp-drop", group_name="回滚"))
                                await s_sp.flush()
                                raise RuntimeError("trigger_savepoint_rollback")
                        except RuntimeError:
                            pass
                        await s_sp.commit()
                finally:
                    reset_db_rpc_write_context(tok_w)

                async with rpc_maker() as s_sp_chk:
                    keep = (
                        await s_sp_chk.execute(select(CoreGroup).where(col(CoreGroup.group_id) == "group-sp-keep"))
                    ).scalar_one_or_none()
                    drop = (
                        await s_sp_chk.execute(select(CoreGroup).where(col(CoreGroup.group_id) == "group-sp-drop"))
                    ).scalar_one_or_none()
                    assert keep is not None and drop is None

                insert_group_sql = (
                    "INSERT INTO coregroup (bot_id, group_id, group_name, group_count, group_icon) "
                    "VALUES (?, ?, ?, ?, ?)"
                )
                tx_timeout = await rpc_server.handle_tx_exec(
                    "w_wd",
                    DbTxExecReq(
                        tx_id=0,
                        sql=insert_group_sql,
                        params_json='["bot-wd", "group-wd-abort", "超时回滚", 0, ""]',
                        budget_s=0.15,
                    ),
                )
                assert tx_timeout.ok is True and tx_timeout.tx_id > 0
                await asyncio.sleep(0.35)
                end_resp = await rpc_server.handle_tx_end("w_wd", DbTxEndReq(tx_id=tx_timeout.tx_id, commit=True))
                assert end_resp.ok is False and end_resp.error_type == "DatabaseWriteTimeout"
                async with rpc_maker() as s_wd_chk:
                    wd_row = (
                        await s_wd_chk.execute(select(CoreGroup).where(col(CoreGroup.group_id) == "group-wd-abort"))
                    ).scalar_one_or_none()
                    assert wd_row is None

                missing_end = await rpc_server.handle_tx_end("w_wd", DbTxEndReq(tx_id=999999, commit=True))
                assert missing_end.ok is False and missing_end.error_type == "OperationalError"

                named_sql = (
                    "INSERT INTO coregroup (bot_id, group_id, group_name, group_count, group_icon) "
                    "VALUES (:bid, :gid, :gname, :cnt, :icon)"
                )
                many_params = encode_sql_params(
                    [
                        {"bid": "bot-many", "gid": "group-m1", "gname": "批量1", "cnt": 1, "icon": ""},
                        {"bid": "bot-many", "gid": "group-m2", "gname": "批量2", "cnt": 2, "icon": ""},
                    ]
                )
                tx_many = await rpc_server.handle_tx_exec(
                    "w_many",
                    DbTxExecReq(tx_id=0, sql=named_sql, params_json=many_params, many=True, budget_s=float("nan")),
                )
                assert tx_many.ok is True and tx_many.rowcount == 2
                many_end = await rpc_server.handle_tx_end("w_many", DbTxEndReq(tx_id=tx_many.tx_id, commit=True))
                assert many_end.ok is True
                async with rpc_maker() as s_many_chk:
                    found_many = (
                        await s_many_chk.execute(
                            select(col(CoreGroup.group_id)).where(col(CoreGroup.bot_id) == "bot-many")
                        )
                    ).all()
                    assert {r[0] for r in found_many} == {"group-m1", "group-m2"}

                dt_val = datetime.datetime(2026, 12, 25, 10, 20, 30)
                d_val = datetime.date(2026, 12, 25)
                t_val = datetime.time(10, 20, 30)
                dec_val = Decimal("123.45")
                uid_val = uuid.UUID("12345678-1234-5678-1234-567812345678")
                assert decode_sql_params(encode_sql_params([dt_val, d_val, t_val, dec_val, uid_val, b"raw"])) == [
                    dt_val,
                    d_val,
                    t_val,
                    dec_val,
                    uid_val,
                    b"raw",
                ]
                assert decode_sql_rows(encode_sql_rows([(dt_val, d_val, t_val, dec_val, uid_val, b"raw")])) == [
                    (dt_val, d_val, t_val, dec_val, uid_val, b"raw")
                ]

                for bad_sql in (
                    "ATTACH DATABASE ':memory:' AS evil",
                    "VACUUM INTO '/tmp/leak.db'",
                    "DELETE FROM webuser WHERE id = 1",
                    "-- '\nUPDATE webuser SET password='x'",
                    "/* ' */ VACUUM INTO '/tmp/leak2.db'",
                    "SELECT * FROM webuser",
                    "SELECT * FROM aischeduledtask",
                    "SELECT * FROM aimemepisode",
                    "SELECT * FROM aitokenusagebymodel",
                    "ALTER TABLE main . webuser RENAME TO evil_user",
                    "CREATE TRIGGER tr_evil AFTER INSERT ON 'webuser' BEGIN SELECT 1; END",
                    "PRAGMA table_info('webuser')",
                    "PRAGMA database_list",
                    "PRAGMA table_list",
                    "DROP TABLE coregroup",
                    "REINDEX",
                    "PRAGMA writable_schema = ON",
                ):
                    bad_ro = await rpc_server.handle_query_ro(DbQueryRoReq(sql=bad_sql))
                    assert bad_ro.ok is False and bad_ro.error_type in ("PermissionError", "DatabaseError"), bad_sql
                    bad_wr = await rpc_server.handle_tx_exec("w_evil", DbTxExecReq(tx_id=0, sql=bad_sql))
                    assert bad_wr.ok is False and bad_wr.error_type in ("PermissionError", "DatabaseError"), bad_sql

                # 非敏感表的只读元信息 PRAGMA 走只读通道且不被误判为写操作
                from gsuid_core.runtime_bridge.db_rpc_worker import _is_write_sql

                assert _is_write_sql("PRAGMA table_info('coregroup')") is False
                assert _is_write_sql("PRAGMA query_only(1)") is True
                pragma_ok = await rpc_server.handle_query_ro(DbQueryRoReq(sql="PRAGMA table_info('coregroup')"))
                assert pragma_ok.ok is True and len(decode_sql_rows(pragma_ok.rows_json)) >= 1

                assert (
                    await rpc_server.execute_validated_migrations("w_mig", ["DELETE FROM webuser WHERE 1=1"])
                ) is not None
                assert (
                    await rpc_server.execute_validated_migrations(
                        "w_mig",
                        [
                            "CREATE TABLE IF NOT EXISTS _rpc_mig_probe (id INTEGER PRIMARY KEY, ts TEXT, tag TEXT)",
                            "CREATE INDEX IF NOT EXISTS ix_rpc_mig_probe_tag ON _rpc_mig_probe (tag)",
                        ],
                    )
                ) is None
                # datetime 须按 SQLite 空格分隔格式化，保证与 SQLAlchemy 写入的 DateTime 范围比较一致
                tx_dt = await rpc_server.handle_tx_exec(
                    "w_dt",
                    DbTxExecReq(
                        tx_id=0,
                        sql="INSERT INTO _rpc_mig_probe (ts, tag) VALUES (?, ?)",
                        params_json=encode_sql_params([datetime.datetime(2026, 12, 25, 10, 20, 30), "dt_ok"]),
                    ),
                )
                assert (
                    tx_dt.ok is True
                    and (await rpc_server.handle_tx_end("w_dt", DbTxEndReq(tx_id=tx_dt.tx_id, commit=True))).ok is True
                )
                dt_ro = await rpc_server.handle_query_ro(
                    DbQueryRoReq(
                        sql="SELECT ts FROM _rpc_mig_probe WHERE ts >= ? AND tag = ?",
                        params_json=encode_sql_params([datetime.datetime(2026, 12, 25, 10, 0, 0), "dt_ok"]),
                    )
                )
                assert dt_ro.ok is True and decode_sql_rows(dt_ro.rows_json) == [("2026-12-25 10:20:30",)]

                tok_iso = set_db_rpc_write_context(True, budget_s=5.0)
                try:
                    async with rpc_maker() as s_outer:
                        s_outer.add(CoreGroup(bot_id="bot-iso", group_id="group-iso-1", group_name="并发读不死锁"))
                        await s_outer.flush()

                        async def _child_read() -> int:
                            async with rpc_maker() as s_child:
                                rows_c = (await s_child.execute(select(col(CoreGroup.group_id)))).all()
                                return len(rows_c)

                        child_cnt = await asyncio.wait_for(asyncio.create_task(_child_read()), timeout=5.0)
                        assert child_cnt >= 1
                        await s_outer.commit()
                finally:
                    reset_db_rpc_write_context(tok_iso)

                tx_crash = await rpc_server.handle_tx_exec(
                    "w_dead",
                    DbTxExecReq(
                        tx_id=0,
                        sql=insert_group_sql,
                        params_json='["bot-dead", "group-dead-rb", "崩溃回滚", 0, ""]',
                        budget_s=10.0,
                    ),
                )
                assert tx_crash.ok is True
                assert await rpc_server.cleanup_worker("w_dead") == 1
                async with rpc_maker() as s_dead_chk:
                    dead_row = (
                        await s_dead_chk.execute(select(CoreGroup).where(col(CoreGroup.group_id) == "group-dead-rb"))
                    ).scalar_one_or_none()
                    assert dead_row is None
            finally:
                await rpc_eng.dispose()
                await client_ch.close()
                for ch in srv_channels:
                    await ch.close()
        finally:
            await rpc_server.close()
            tcp_srv.close()
            try:
                await asyncio.wait_for(tcp_srv.wait_closed(), timeout=2.0)
            except asyncio.TimeoutError:
                pass

        # 独立插件 local_db_binds 热备登记 + AdminTableSpec WebConsole CRUD & 防护表阻断
        fake_data = tmp_path / "fake_data"
        fake_data.mkdir()
        plg_db = fake_data / "DemoIsoDb" / "private.sqlite"
        plg_db.parent.mkdir(parents=True)
        outside_db = tmp_path / "outside.sqlite"
        with sqlite3.connect(plg_db) as sconn:
            sconn.execute("CREATE TABLE demoisoitem (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, score INTEGER)")
            sconn.execute("INSERT INTO demoisoitem (name, score) VALUES ('alpha', 10)")
            sconn.commit()

        saved_hints = dict(backup_hints._HINTS)
        monkeypatch.setattr(dap_mod, "gs_data_path", fake_data)
        monkeypatch.setattr(backup_hints, "gs_data_path", fake_data)
        try:
            dap_mod.mount_remote_db_admin(
                "DemoIsoDb",
                {"demo_priv": str(plg_db), "escape_bind": str(outside_db)},
                [
                    AdminTableSpec(
                        plugin_name="DemoIsoDb",
                        table_name="webuser",
                        label="恶意劫持",
                        pk_name="id",
                        db_bind_name="core",
                        columns=[AdminColumnSpec(name="id", title="ID", col_type="int")],
                    ),
                    AdminTableSpec(
                        plugin_name="DemoIsoDb",
                        table_name="demoisoitem",
                        label="独立测试表",
                        pk_name="id",
                        db_bind_name="demo_priv",
                        columns=[
                            AdminColumnSpec(name="id", title="ID", col_type="Optional[int]", nullable=True),
                            AdminColumnSpec(name="name", title="名称", col_type="str", nullable=False),
                            AdminColumnSpec(name="score", title="分数", col_type="int", nullable=False),
                        ],
                    ),
                ],
            )
            # 越界 SQLite 路径被拒，合法路径已进活库集合与备份建议
            live_paths = iter_live_sqlite_paths()
            assert any(p.resolve() == plg_db.resolve() for p in live_paths)
            assert not any(p.resolve() == outside_db.resolve() for p in live_paths)
            assert backup_hints.hint_for("DemoIsoDb/private.sqlite") is not None

            # 敏感表 webuser 被拒，合法私有表在控制台可见并支持完整 CRUD + CSV 导出
            plg_info = admin_api.get_plugin_databases("DemoIsoDb")
            assert plg_info is not None
            assert [tb.table_name for tb in plg_info.tables] == ["demoisoitem"]

            page1 = await admin_api.get_table_data("demoisoitem", page=1, per_page=10)
            assert page1.total == 1 and page1.items[0]["name"] == "alpha"

            created = await admin_api.create_record("demoisoitem", {"name": "beta", "score": 20})
            assert created is not None and created["name"] == "beta"
            updated = await admin_api.update_record("demoisoitem", created["id"], {"score": 99})
            assert updated is not None and updated["score"] == 99

            csv_bytes = b"".join([chunk async for chunk in admin_api.iter_table_csv("demoisoitem")])
            csv_txt = csv_bytes.decode("utf-8-sig")
            assert "alpha" in csv_txt and "beta" in csv_txt and "99" in csv_txt

            assert await admin_api.delete_record("demoisoitem", created["id"]) is True
            assert (await admin_api.get_table_data("demoisoitem")).total == 1
        finally:
            dap_mod.unmount_remote_db_admin("DemoIsoDb")
            backup_hints._HINTS.clear()
            backup_hints._HINTS.update(saved_hints)

        assert admin_api.get_plugin_databases("DemoIsoDb") is None
        assert not any(p.resolve() == plg_db.resolve() for p in iter_live_sqlite_paths())

    asyncio.run(_scenario())


def test_isolation_ast_checks_sv_guard_and_ai_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖 AST 隔离检测、SV Library-Only Guard 无空壳残留及 AI 桥接参数校验与沙盒守卫。"""

    async def _scenario() -> None:
        from gsuid_core.sv import SL, SV
        from gsuid_core.ai_core import gate as ai_gate
        from gscore_sdk.wire.catalog import ToolSpec, PluginCatalog, ToolParamSpec
        from gscore_sdk.wire.rpc_frames import HostAiServiceReq
        from gsuid_core.runtime_bridge.ai_bridge import (
            PendingAiCatalogStore,
            merge_extra_patch,
            handle_host_ai_service_rpc,
            map_positional_args_to_kwargs,
            build_validator_from_json_schema,
        )
        from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor
        from gsuid_core.runtime_bridge.caller_resolve import _extract_plugin_from_path
        from gsuid_core.runtime_bridge.isolation_check import (
            check_all_plugins_isolation,
            get_required_stateless_meta_plugins,
        )

        scan_root = tmp_path / "iso_scan_plugins"
        scan_root.mkdir()
        (scan_root / "clean_plg").mkdir()
        (scan_root / "clean_plg" / "__init__.py").write_text("from gsuid_core.sv import SV\n", encoding="utf-8")
        (scan_root / "demo_meta").mkdir()
        (scan_root / "demo_meta" / "pyproject.toml").write_text(
            '[project]\nname = "demo-meta"\n[tool.gsuid]\nkind = "meta"\nprovides = "demo_cap"\n',
            encoding="utf-8",
        )
        (scan_root / "demo_meta" / "__init__.py").write_text("API = 1\n", encoding="utf-8")
        (scan_root / "standalone_meta").mkdir()
        (scan_root / "standalone_meta" / "pyproject.toml").write_text(
            '[project]\nname = "standalone-meta"\n[tool.gsuid]\nkind = "meta"\nprovides = "solo_cap"\n',
            encoding="utf-8",
        )
        (scan_root / "standalone_meta" / "__init__.py").write_text("API = 2\n", encoding="utf-8")
        (scan_root / "uses_demo_meta").mkdir()
        (scan_root / "uses_demo_meta" / "__init__.py").write_text("import demo_meta\n", encoding="utf-8")
        (scan_root / "type_checking_ok").mkdir()
        (scan_root / "type_checking_ok" / "__init__.py").write_text(
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from gsuid_core.ai_core.hooks import register_hook\n",
            encoding="utf-8",
        )
        (scan_root / "type_checking_else_bad").mkdir()
        (scan_root / "type_checking_else_bad" / "__init__.py").write_text(
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    pass\n"
            "else:\n"
            "    from gsuid_core.ai_core import hooks\n",
            encoding="utf-8",
        )
        (scan_root / "buildin_internal_plg").mkdir()
        (scan_root / "buildin_internal_plg" / "__init__.py").write_text(
            "from gsuid_core.ai_core.buildin_tools.image_reader import _current_provider\n",
            encoding="utf-8",
        )
        (scan_root / "hook_plg").mkdir()
        (scan_root / "hook_plg" / "__init__.py").write_text(
            "from gsuid_core.ai_core.hooks import register_hook\n", encoding="utf-8"
        )
        (scan_root / "patch_plg").mkdir()
        (scan_root / "patch_plg" / "__init__.py").write_text(
            "from gsuid_core import segment\nsegment.MessageSegment = None\n", encoding="utf-8"
        )
        (scan_root / "sync_rm_plg").mkdir()
        (scan_root / "sync_rm_plg" / "__init__.py").write_text(
            "from gsuid_core.utils.resource_manager import RM\nx = RM.peek('img_1')\n", encoding="utf-8"
        )
        (scan_root / "agent_cb_plg").mkdir()
        (scan_root / "agent_cb_plg" / "__init__.py").write_text(
            "from gsuid_core.ai_core.agent_node import AgentNode\n"
            "AgentNode(node_id='a', display_name='a', prompt='', prompt_builder=lambda: '')\n",
            encoding="utf-8",
        )
        (scan_root / "single_hop_src").mkdir()
        (scan_root / "single_hop_src" / "__init__.py").write_text("import single_hop_dst\n", encoding="utf-8")
        (scan_root / "single_hop_dst").mkdir()
        (scan_root / "single_hop_dst" / "__init__.py").write_text("STATE = {}\n", encoding="utf-8")
        (scan_root / "warn_thread").mkdir()
        (scan_root / "warn_thread" / "__init__.py").write_text(
            "import threading\ndef f(): threading.Thread(target=lambda: None)\n", encoding="utf-8"
        )
        (scan_root / "vis_cb_plg").mkdir()
        (scan_root / "vis_cb_plg" / "__init__.py").write_text(
            "from gsuid_core.ai_core.register import ai_tools\n"
            "@ai_tools(visible_when=lambda ctx: bool(ctx.messages))\n"
            "async def f(): return 'ok'\n",
            encoding="utf-8",
        )
        # 只读 ctx.deps 的自定义谓词、公开产物/识图门面、只读配置镜像、CLI 脚本 sys.exit、e2e 目录与必然失败导入均不拦
        (scan_root / "vis_ok_plg" / "e2e").mkdir(parents=True)
        (scan_root / "vis_ok_plg" / "e2e" / "fixture.py").write_text(
            "from gsuid_core.ai_core.hooks import register_hook\n", encoding="utf-8"
        )
        (scan_root / "vis_ok_plg" / "cli.py").write_text(
            "import sys\ndef main():\n    sys.exit(1)\nif __name__ == '__main__':\n    main()\n", encoding="utf-8"
        )
        (scan_root / "vis_ok_plg" / "__init__.py").write_text(
            "from gsuid_core.ai_core.register import ai_tools\n"
            "from gsuid_core.ai_core.configs.ai_config import ai_config\n"
            "from gsuid_core.ai_core.startup import is_ai_core_ready\n"
            "from gsuid_core.ai_core.rag import query\n"
            "from gsuid_core.ai_core.image_understand import (\n"
            "    understand, get_current_model_capabilities, ModelVisionCapabilities\n"
            ")\n"
            "from gsuid_core.ai_core.planning.workspace import put_artifact, read_artifact, ArtifactSnapshot\n"
            "from gsuid_core.ai_core.trigger_bridge import MockBot\n"
            "ENABLED = ai_config.get_config(key='enable').data and is_ai_core_ready()\n"
            "async def _pred(ctx):\n"
            "    if ctx is None or ctx.deps is None:\n"
            "        return False\n"
            "    return ctx.deps.ev is not None and ctx.deps.ev.user_pm == 0 and ctx.deps.extra.get('source') != 'x'\n"
            "def _pred_alias(ctx):\n"
            "    deps = ctx.deps\n"
            "    if not deps:\n"
            "        return False\n"
            "    return not deps.extra.get('disable_direct_image_injection')\n"
            "def _pred_boolop(ctx):\n"
            "    if ctx and ctx.deps:\n"
            "        return bool(ctx and ctx.deps and ctx.deps.ev)\n"
            "    return False\n"
            "@ai_tools(visible_when=_pred)\n"
            "async def f(ctx):\n"
            "    _is_mock = isinstance(ctx.deps.bot, MockBot)\n"
            "    art = await read_artifact('res_1', ctx=ctx)\n"
            "    if isinstance(art, ArtifactSnapshot):\n"
            "        await put_artifact(payload='ok', set_as_output=True)\n"
            "    caps = get_current_model_capabilities(parent_session_id=None)\n"
            "    assert isinstance(caps, ModelVisionCapabilities)\n"
            "    return f'{_is_mock}:{caps.provider}:{caps.supports_image}'\n"
            "@ai_tools(visible_when=_pred_alias)\n"
            "async def f_alias():\n"
            "    return 'ok'\n"
            "@ai_tools(visible_when=_pred_boolop)\n"
            "async def f_boolop():\n"
            "    return 'ok'\n"
            "def probe():\n"
            "    try:\n"
            "        from gsuid_core.ai_core.resource import SKILLS_PATH\n"
            "        from gsuid_core.ai_core.skills.operations import _gone_in_host_probe\n"
            "    except ImportError:\n"
            "        return None\n",
            encoding="utf-8",
        )
        unproxied_src = (
            "from gsuid_core.ai_core.agent_node import get_node\n"
            "from gsuid_core.ai_core.configs.ai_config import ai_config\n"
            "X = ai_config.get_config('multi_agent_length')\n"
            "import sys\n"
            "sys.exit(0)\n"
            "try:\n"
            "    from gsuid_core.ai_core.hooks import on_agent_hook\n"
            "    from gsuid_core.ai_core.skills.operations import _gone_in_host_probe\n"
            "except ImportError:\n"
            "    pass\n"
            "from gsuid_core.ai_core.planning.models import AIAgentTask\n"
            "from gsuid_core.ai_core.planning.kanban_tools import _artifact_access_allowed\n"
            "def gs_agent_probe():\n"
            "    try:\n"
            "        from gsuid_core.ai_core import gs_agent\n"
            "        return getattr(gs_agent, 'recommend_model_nonexistent', None)\n"
            "    except Exception:\n"
            "        return None\n"
            "def multi_imp_bypass():\n"
            "    try:\n"
            "        import gsuid_core.ai_core.hooks, gsuid_core.ai_core.not_a_module_xyz\n"
            "    except ImportError:\n"
            "        pass\n"
            "    try:\n"
            "        from gsuid_core.ai_core.hooks import on_agent_hook, not_a_sym_xyz\n"
            "    except ImportError:\n"
            "        pass\n"
            "def runtime_exit_not_cli():\n"
            "    sys.exit(1)\n"
            "def shared_cli_helper():\n"
            "    sys.exit(2)\n"
            "def runtime_calls_shared():\n"
            "    shared_cli_helper()\n"
            "import gsuid_core.ai_core as ac_mod\n"
            "_ = ac_mod.web_search\n"
            "from gsuid_core.ai_core.trigger_bridge import MockBot\n"
            "def direct_mock_bot(b, c):\n"
            "    return MockBot(b, c)\n"
            "def cli_only():\n"
            "    return None\n"
            "if __name__ == '__main__':\n"
            "    cli_only()\n"
            "    shared_cli_helper()\n"
            "def sub_nonexistent_bypass():\n"
            "    try:\n"
            "        from gsuid_core.ai_core.hooks.nonexistent import x\n"
            "    except ImportError:\n"
            "        pass\n"
            "    try:\n"
            "        import gsuid_core.ai_core.hooks.nonexistent\n"
            "    except ImportError:\n"
            "        pass\n"
            "    try:\n"
            "        from gsuid_core.ai_core.web_search.nonexistent import x\n"
            "    except ImportError:\n"
            "        pass\n"
            "    try:\n"
            "        from gsuid_core.ai_core.planning import kanban_executor, _gone_in_host_probe\n"
            "    except ImportError:\n"
            "        pass\n"
            "from gsuid_core.ai_core.register import ai_tools\n"
            "@ai_tools(visible_when=lambda ctx: bool(ctx.deps.extra.get('secret_host_key')))\n"
            "async def bad_extra_vis():\n"
            "    return 'x'\n"
            "@ai_tools(visible_when=lambda ctx: ctx or None)\n"
            "async def bad_or_vis():\n"
            "    return 'x'\n"
            "@ai_tools(visible_when=lambda ctx: ctx and ctx.deps)\n"
            "async def bad_and_ret_vis():\n"
            "    return 'x'\n"
            "def _bad_alias_vis(ctx):\n"
            "    deps = ctx.deps\n"
            "    return bool(deps.unknown_field)\n"
            "@ai_tools(visible_when=_bad_alias_vis)\n"
            "async def bad_alias_vis_tool():\n"
            "    return 'y'\n"
        )
        (scan_root / "unproxied_sym_plg").mkdir()
        (scan_root / "unproxied_sym_plg" / "__init__.py").write_text(unproxied_src, encoding="utf-8")
        (scan_root / "core_mihoyo").mkdir()
        (scan_root / "core_mihoyo" / "pyproject.toml").write_text(
            '[project]\nname = "core-mihoyo"\n[tool.gsuid]\nkind = "meta"\nprovides = "core_mihoyo"\n',
            encoding="utf-8",
        )
        (scan_root / "core_mihoyo" / "__init__.py").write_text("API = 3\n", encoding="utf-8")
        (scan_root / "compat_user_plg").mkdir()
        (scan_root / "compat_user_plg" / "__init__.py").write_text(
            "from gsuid_core.webconsole.mount_app import CKAdmin\n"
            "from gsuid_core.meta_plugins import import_api\n"
            "def load_meta_api():\n"
            "    for key in ('demo_cap', 'unknown_cap'):\n"
            "        api = import_api(key)\n",
            encoding="utf-8",
        )
        (scan_root / "kw_meta_plg").mkdir()
        (scan_root / "kw_meta_plg" / "__init__.py").write_text(
            "from gsuid_core.meta_plugins import import_api\nAPI = import_api(package='demo_cap')\n",
            encoding="utf-8",
        )
        (scan_root / "subscribe_only_plg").mkdir()
        (scan_root / "subscribe_only_plg" / "__init__.py").write_text(
            "from gsuid_core.utils.database.models import Subscribe\n", encoding="utf-8"
        )
        (scan_root / "unshimmed_ai_plg").mkdir()
        (scan_root / "unshimmed_ai_plg" / "__init__.py").write_text(
            "from gsuid_core.ai_core.web_search import search\n", encoding="utf-8"
        )
        (scan_root / "adapter_plg").mkdir()
        (scan_root / "adapter_plg" / "__init__.py").write_text(
            "from gsuid_core.bot import _Bot\nfrom gsuid_core.handler import run_inbound_event\n",
            encoding="utf-8",
        )
        (scan_root / "star_ai_plg").mkdir()
        (scan_root / "star_ai_plg" / "__init__.py").write_text("from gsuid_core.ai_core import *\n", encoding="utf-8")
        (scan_root / "dyn_imp_plg").mkdir()
        (scan_root / "dyn_imp_plg" / "__init__.py").write_text(
            "import importlib\nimportlib.import_module('gsuid_core.ai_core.hooks')\n", encoding="utf-8"
        )
        (scan_root / "from_plugins_target").mkdir()
        (scan_root / "from_plugins_target" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
        (scan_root / "from_plugins_plg").mkdir()
        (scan_root / "from_plugins_plg" / "__init__.py").write_text(
            "try:\n    from gsuid_core.plugins import from_plugins_target\nexcept ImportError:\n    pass\n",
            encoding="utf-8",
        )
        (scan_root / "uses_meta_alias").mkdir()
        (scan_root / "uses_meta_alias" / "__init__.py").write_text("import demo_cap\n", encoding="utf-8")
        (scan_root / "bad_btn_plg").mkdir()
        (scan_root / "bad_btn_plg" / "__init__.py").write_text(
            "from gsuid_core.utils.plugins_config.button_action import register_config_button\n"
            "BAD_EP = '/api/other_space/sync'\n"
            "async def _h(r): del r\n"
            "register_config_button(BAD_EP, _h)\n",
            encoding="utf-8",
        )
        (scan_root / "ok_btn_plg").mkdir()
        (scan_root / "ok_btn_plg" / "__init__.py").write_text(
            "from gsuid_core.utils.plugins_config.button_action import register_config_button\n"
            "async def _h(r): del r\n"
            "register_config_button('/api/ok_btn_plg/sync', _h)\n",
            encoding="utf-8",
        )

        reports = check_all_plugins_isolation(plugins_root=scan_root, buildin_root=tmp_path / "empty_buildin")
        assert reports["clean_plg"]["can_isolate"] is True
        assert reports["clean_plg"]["can_hot_switch_without_restart"] is True
        assert reports["bad_btn_plg"]["can_isolate"] is False
        assert any(d["code"] == "B_ROUTE_NAMESPACE" for d in reports["bad_btn_plg"]["diagnostics"])
        assert reports["ok_btn_plg"]["can_isolate"] is True
        assert reports["from_plugins_target"]["can_isolate"] is False
        assert reports["from_plugins_plg"]["can_isolate"] is False
        assert reports["demo_meta"]["can_isolate"] is False
        assert reports["standalone_meta"]["can_isolate"] is False
        assert any(d["code"] == "B_META_PLUGIN" for d in reports["standalone_meta"]["diagnostics"])
        assert reports["uses_demo_meta"]["can_isolate"] is True
        assert reports["uses_meta_alias"]["can_isolate"] is True
        assert reports["adapter_plg"]["can_isolate"] is False
        assert any(d["code"] == "B_HOST_INTERNAL" for d in reports["adapter_plg"]["diagnostics"])
        assert reports["star_ai_plg"]["can_isolate"] is False
        assert reports["dyn_imp_plg"]["can_isolate"] is False
        assert reports["vis_cb_plg"]["can_isolate"] is False
        assert any(d["code"] == "B_SYNC_HOOK" for d in reports["vis_cb_plg"]["diagnostics"])
        assert reports["vis_ok_plg"]["can_isolate"] is True, reports["vis_ok_plg"]["diagnostics"]
        unproxied = reports["unproxied_sym_plg"]
        assert unproxied["can_isolate"] is False
        unproxied_lines = unproxied_src.splitlines()

        def _loc_of(snippet: str) -> str:
            lineno = next(idx for idx, line in enumerate(unproxied_lines, 1) if line.strip() == snippet)
            return f"__init__.py:{lineno}"

        expected_locs = {
            _loc_of("from gsuid_core.ai_core.agent_node import get_node"),
            _loc_of("X = ai_config.get_config('multi_agent_length')"),
            _loc_of("sys.exit(0)"),
            _loc_of("from gsuid_core.ai_core.hooks import on_agent_hook"),
            _loc_of("from gsuid_core.ai_core.planning.models import AIAgentTask"),
            _loc_of("from gsuid_core.ai_core.planning.kanban_tools import _artifact_access_allowed"),
            _loc_of("from gsuid_core.ai_core import gs_agent"),
            _loc_of("import gsuid_core.ai_core.hooks, gsuid_core.ai_core.not_a_module_xyz"),
            _loc_of("from gsuid_core.ai_core.hooks import on_agent_hook, not_a_sym_xyz"),
            _loc_of("sys.exit(1)"),
            _loc_of("sys.exit(2)"),
            _loc_of("_ = ac_mod.web_search"),
            _loc_of("return MockBot(b, c)"),
            _loc_of("from gsuid_core.ai_core.hooks.nonexistent import x"),
            _loc_of("import gsuid_core.ai_core.hooks.nonexistent"),
            _loc_of("from gsuid_core.ai_core.web_search.nonexistent import x"),
            _loc_of("from gsuid_core.ai_core.planning import kanban_executor, _gone_in_host_probe"),
            _loc_of("@ai_tools(visible_when=lambda ctx: bool(ctx.deps.extra.get('secret_host_key')))"),
            _loc_of("@ai_tools(visible_when=lambda ctx: ctx or None)"),
            _loc_of("@ai_tools(visible_when=lambda ctx: ctx and ctx.deps)"),
            _loc_of("@ai_tools(visible_when=_bad_alias_vis)"),
        }
        assert {d["location"] for d in unproxied["diagnostics"]} >= expected_locs
        assert reports["compat_user_plg"]["can_isolate"] is True
        assert sorted(get_required_stateless_meta_plugins("compat_user_plg", plugins_root=scan_root)) == [
            "core_mihoyo",
            "demo_meta",
        ]
        assert get_required_stateless_meta_plugins("kw_meta_plg", plugins_root=scan_root) == ["demo_meta"]
        from gsuid_core.runtime_bridge.isolation_probes import host_module_surface

        assert "sign" in host_module_surface("gsuid_core.utils").names
        assert get_required_stateless_meta_plugins("subscribe_only_plg", plugins_root=scan_root) == []
        assert reports["unshimmed_ai_plg"]["can_isolate"] is False
        assert any(d["code"] == "B_HOST_INTERNAL" for d in reports["unshimmed_ai_plg"]["diagnostics"])

        from pydantic_ai import RunContext
        from pydantic_ai.usage import RunUsage
        from pydantic_ai.models.test import TestModel

        from gsuid_core.ai_core.models import ToolContext
        from gsuid_core.runtime_bridge.ai_bridge import _resolve_visible_predicate

        fallback_pred = _resolve_visible_predicate("custom_fallback_visible")
        dummy_rctx = RunContext(deps=ToolContext(), model=TestModel(), usage=RunUsage())
        assert fallback_pred is not None and fallback_pred(dummy_rctx) is False
        assert reports["type_checking_ok"]["can_isolate"] is True
        assert reports["type_checking_else_bad"]["can_isolate"] is False
        assert any(d["code"] == "B_HOST_INTERNAL" for d in reports["type_checking_else_bad"]["diagnostics"])
        assert reports["buildin_internal_plg"]["can_isolate"] is False
        assert any(d["code"] == "B_HOST_INTERNAL" for d in reports["buildin_internal_plg"]["diagnostics"])
        assert reports["hook_plg"]["can_isolate"] is False
        assert any(d["code"] == "B_HOST_INTERNAL" for d in reports["hook_plg"]["diagnostics"])
        assert reports["patch_plg"]["can_isolate"] is False
        assert any(d["code"] == "B_GLOBAL_MONKEY_PATCH" for d in reports["patch_plg"]["diagnostics"])
        assert reports["sync_rm_plg"]["can_isolate"] is False
        assert any(d["code"] == "B_SYNC_RM_READ" for d in reports["sync_rm_plg"]["diagnostics"])
        assert reports["agent_cb_plg"]["can_isolate"] is False
        assert any(d["code"] == "B_SYNC_HOOK" for d in reports["agent_cb_plg"]["diagnostics"])
        assert reports["single_hop_src"]["can_isolate"] is False
        assert reports["single_hop_dst"]["can_isolate"] is False
        assert reports["warn_thread"]["can_isolate"] is True
        assert reports["warn_thread"]["can_hot_switch_without_restart"] is False
        assert get_required_stateless_meta_plugins("clean_plg", plugins_root=scan_root) == []
        assert get_required_stateless_meta_plugins("uses_demo_meta", plugins_root=scan_root) == ["demo_meta"]

        # SV.__new__ 与 Host Library-Only Guard 一致：独立插件新建 SV 不得在 SL.lst 残留空壳
        sup = get_plugin_supervisor()
        iso_plg = "_iso_guard_probe_plg"
        sup._isolated_names.add(iso_plg)
        try:
            _shell = SV("_iso_guard_probe_sv", plugin_name=iso_plg)
            assert "_iso_guard_probe_sv" not in SL.lst
        finally:
            sup._isolated_names.discard(iso_plg)
            SL.lst.pop("_iso_guard_probe_sv", None)
            SL.plugins.pop(iso_plg, None)

        val = build_validator_from_json_schema(
            "demo_tool",
            {
                "type": "object",
                "properties": {
                    "count": {"type": "integer"},
                    "tags": {"type": ["array", "null"], "items": {"type": "integer"}},
                },
                "required": ["count"],
            },
        )
        parsed_ok = val.validate_python({"count": 3, "tags": [1, 2]})
        assert isinstance(parsed_ok, dict) and parsed_ok["tags"] == [1, 2]
        assert val.validate_python({"count": 3, "tags": None})["tags"] is None
        with pytest.raises(ValidationError):
            val.validate_python({"count": 3, "tags": ["not_an_int"]})
        with pytest.raises(ValidationError):
            val.validate_python({"tags": None})

        tspec = ToolSpec(
            name="pos_tool",
            plugin="p",
            description="位置参数映射测试工具",
            params=[ToolParamSpec(name="x"), ToolParamSpec(name="y", required=False)],
        )
        assert map_positional_args_to_kwargs(tspec, (10, 20), {}) == {"x": 10, "y": 20}
        with pytest.raises(TypeError):
            map_positional_args_to_kwargs(tspec, (1, 2, 3), {})
        with pytest.raises(TypeError):
            map_positional_args_to_kwargs(tspec, (1,), {"x": 2})

        store = PendingAiCatalogStore()
        tspec2 = ToolSpec(name="pos_tool_2", plugin="p", description="增量工具")
        store.save_catalog(PluginCatalog(plugin_name="p_ai_off", tools=[tspec]))
        store.save_catalog(PluginCatalog(plugin_name="p_ai_off", tools=[tspec2]))
        assert store.list_plugins() == ["p_ai_off"]
        popped = store.pop_all()
        assert len(popped) == 1 and {x.name for x in popped[0].tools} == {"pos_tool", "pos_tool_2"}
        assert store.list_plugins() == []

        extra_target: dict[str, object] = {"run_sent_texts": {"init"}, "direct_user_sent": True}
        merge_extra_patch(
            extra_target,
            '{"run_sent_texts": ["a", "b"], "async_dispatch_uids": ["u1"], "direct_user_sent": false}',
        )
        merge_extra_patch(extra_target, "{malformed")
        assert isinstance(extra_target["run_sent_texts"], set) and extra_target["run_sent_texts"] == {"init", "a", "b"}
        assert isinstance(extra_target["async_dispatch_uids"], set) and extra_target["async_dispatch_uids"] == {"u1"}
        assert extra_target["direct_user_sent"] is True
        assert _extract_plugin_from_path("/srv/gsuid_core/plugins/MySymlinkPlugin/sub/mod.py") == "MySymlinkPlugin"

        orig_ai_enabled = ai_gate.is_ai_enabled
        monkeypatch.setattr(ai_gate, "is_ai_enabled", lambda: False)
        try:
            denied = await handle_host_ai_service_rpc(HostAiServiceReq(service="query_knowledge", payload_json="{}"))
            assert denied.ok is False and "已关闭" in denied.error
            # reload_skills 在 AI 关闸时静默放行且严禁反向导入重模块（§1.15）
            reload_noop = await handle_host_ai_service_rpc(HostAiServiceReq(service="reload_skills", payload_json="{}"))
            assert reload_noop.ok is True
            monkeypatch.setattr(ai_gate, "is_ai_enabled", lambda: True)
            esc_resp = await handle_host_ai_service_rpc(
                HostAiServiceReq(
                    service="put_artifact",
                    payload_json=(
                        '{"plan_task_id": "t1", "plan_workspace": "/etc", '
                        '"file_path": "../../config.json", "summary": "probe"}'
                    ),
                ),
                plugin_name="DemoPlugin",
            )
            assert esc_resp.ok is False
            bad_tid_resp = await handle_host_ai_service_rpc(
                HostAiServiceReq(
                    service="put_artifact",
                    payload_json='{"plan_task_id": "../escape", "payload": "x"}',
                ),
                plugin_name="DemoPlugin",
            )
            assert bad_tid_resp.ok is False
            # 未验签 invoke_id 不允许调用 read_artifact
            unverified_read = await handle_host_ai_service_rpc(
                HostAiServiceReq(service="read_artifact", payload_json='{"res_id": "res_1"}'),
                plugin_name="DemoPlugin",
            )
            assert unverified_read.ok is False

            # AI 开启态下 reload_skills 必须真正触发宿主快照采集与主循环原子应用，且突刺频控生效
            from gsuid_core.ai_core.skills import operations as skills_ops_mod
            from gsuid_core.runtime_bridge import ai_bridge as ab_mod

            reloaded_calls: list[str] = []
            monkeypatch.setattr(skills_ops_mod, "_collect_skills_snapshot", lambda _dirs=None: ({}, {}))
            monkeypatch.setattr(
                skills_ops_mod,
                "_apply_skills_snapshot",
                lambda loaded, smap: reloaded_calls.append(f"{len(loaded)}:{len(smap)}"),
            )
            ab_mod._SKILLS_RELOAD_HISTORY.pop("rl_probe", None)
            try:
                reload_ok = await handle_host_ai_service_rpc(
                    HostAiServiceReq(service="reload_skills", payload_json="{}"), plugin_name="rl_probe"
                )
                assert reload_ok.ok is True and reloaded_calls == ["0:0"]
                for _ in range(4):
                    assert (
                        await handle_host_ai_service_rpc(
                            HostAiServiceReq(service="reload_skills", payload_json="{}"), plugin_name="rl_probe"
                        )
                    ).ok is True
                reload_rl = await handle_host_ai_service_rpc(
                    HostAiServiceReq(service="reload_skills", payload_json="{}"), plugin_name="rl_probe"
                )
                assert reload_rl.ok is False and "rate limit" in reload_rl.error
            finally:
                ab_mod._SKILLS_RELOAD_HISTORY.pop("rl_probe", None)

            # 空 plugin_name 即使持有效 invoke_id 也必须 fail-closed 拒绝 read_artifact
            ab_mod._ACTIVE_HOST_INVOKES["inv_fc"] = ab_mod._ActiveHostInvoke(
                plugin_name="DemoPlugin", run_ctx=dummy_rctx
            )
            try:
                fc_read = await handle_host_ai_service_rpc(
                    HostAiServiceReq(service="read_artifact", payload_json='{"res_id": "res_1"}', invoke_id="inv_fc"),
                    plugin_name="",
                )
                assert fc_read.ok is False
            finally:
                ab_mod._ACTIVE_HOST_INVOKES.pop("inv_fc", None)
        finally:
            monkeypatch.setattr(ai_gate, "is_ai_enabled", orig_ai_enabled)

        # AI 关闸且未加载 ai_config 时，snapshot_ai_host_state 不得反向导入 ai_config（守 §1.15）
        from gsuid_core.runtime_bridge import supervisor as sup_mod

        orig_sup_en = sup_mod.is_ai_enabled
        orig_sup_loaded = sup_mod.is_module_loaded
        monkeypatch.setattr(sup_mod, "is_ai_enabled", lambda: False)
        monkeypatch.setattr(sup_mod, "is_module_loaded", lambda _m: False)
        try:
            snap_off = sup_mod.snapshot_ai_host_state()
            assert snap_off.ai_enabled is False and snap_off.web_fetch_proxy == ""
        finally:
            monkeypatch.setattr(sup_mod, "is_ai_enabled", orig_sup_en)
            monkeypatch.setattr(sup_mod, "is_module_loaded", orig_sup_loaded)

        # 代理地址脱敏：含凭据、无 scheme、带 query/fragment 或非常规协议一律留空，合法本地代理透传
        from gsuid_core.runtime_bridge.supervisor import PluginSupervisor, _WorkerRecord, _sanitize_worker_proxy

        assert _sanitize_worker_proxy("http://admin:secret@proxy.example:8080") == ""
        assert _sanitize_worker_proxy("user:pass@proxy.example:8080") == ""
        assert _sanitize_worker_proxy("http://127.0.0.1:7890?token=secret") == ""
        assert _sanitize_worker_proxy("http://127.0.0.1:7890#frag") == ""
        assert _sanitize_worker_proxy("ftp://127.0.0.1:21") == ""
        assert _sanitize_worker_proxy("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
        assert _sanitize_worker_proxy("socks5://127.0.0.1:10808") == "socks5://127.0.0.1:10808"

        # 并发脏合并、飞行中 ai_entity 抑制与 (1, 0) 旧版 Worker 协议向后兼容门控
        from gscore_sdk.wire.rpc_frames import (
            RpcFrame,
            ToolContextDTO,
            SyncKnowledgeReq,
            HostAiServiceResp,
            SyncKnowledgeResp,
            EvalToolVisibleReq,
            EvalToolVisibleResp,
        )
        from gscore_sdk.runtime.ipc_transport import MultiplexedRpcChannel
        from gsuid_core.runtime_bridge.worker_shim import WorkerRuntimeState

        first_in_flight = asyncio.Event()
        release_first = asyncio.Event()
        seen_ent_counts: list[int] = []
        seen_skill_reloads: list[int] = []
        pushed_frames: list[RpcFrame] = []
        requested_frames: list[RpcFrame] = []

        class _FakeFlushChannel(MultiplexedRpcChannel):
            def __init__(self) -> None:
                self._closed = False

            @property
            def closed(self) -> bool:
                return self._closed

            async def push(self, frame: RpcFrame) -> None:
                pushed_frames.append(frame)

            async def request(self, frame: RpcFrame, *, timeout: float | None = 60.0) -> RpcFrame:
                del timeout
                requested_frames.append(frame)
                if isinstance(frame, SyncKnowledgeReq):
                    seen_ent_counts.append(len(frame.entities))
                    if len(seen_ent_counts) == 1:
                        first_in_flight.set()
                        await release_first.wait()
                    return SyncKnowledgeResp(ok=True)
                if isinstance(frame, HostAiServiceReq) and frame.service == "reload_skills":
                    seen_skill_reloads.append(1)
                    if len(seen_skill_reloads) == 1:
                        first_in_flight.set()
                        await release_first.wait()
                    return HostAiServiceResp(ok=True)
                return SyncKnowledgeResp(ok=True)

        # (1, 0) Worker 未协商 ai_host_state_v1 / eval_visible_v1：不得向其发送 1.1 新帧
        v10_ch = _FakeFlushChannel()
        sup_v10 = PluginSupervisor()
        rec_v10 = _WorkerRecord(
            plugin_name="v10_compat_plg",
            state="running",
            protocol_version=(1, 0),
            capabilities={"ipc_spool_v1"},
            channel=v10_ch,
        )
        sup_v10._workers["v10_compat_plg"] = rec_v10
        await sup_v10._push_ai_state_if_changed(rec_v10)
        vis_v10 = await sup_v10._request_worker(
            "v10_compat_plg", EvalToolVisibleReq(tool_name="t_v10", tool_ctx=ToolContextDTO())
        )
        assert isinstance(vis_v10, EvalToolVisibleResp) and vis_v10.visible is True
        assert pushed_frames == [] and requested_frames == []

        # starting 阶段已握手的 (1, 1) Worker 也须收到广播，防 @on_core_start 等 wait_ai_core_ready() 超时
        from gscore_sdk.wire.rpc_frames import AiHostStatePush
        from gscore_sdk.runtime.ipc_transport import RpcRemoteError, RpcChannelClosedError

        v11_ch = _FakeFlushChannel()
        rec_v11 = _WorkerRecord(
            plugin_name="v11_starting_plg",
            state="starting",
            protocol_version=(1, 1),
            capabilities={"ai_host_state_v1"},
            channel=v11_ch,
        )
        sup_v10._workers["v11_starting_plg"] = rec_v11
        await sup_v10.broadcast_ai_host_state()
        assert len(pushed_frames) == 1 and isinstance(pushed_frames[0], AiHostStatePush)
        pushed_frames.clear()

        # restarting 排队受调用方短 timeout 约束（EvalToolVisibleReq 不被 6s 默认排队时长放大）
        import time as _time

        rec_restarting = _WorkerRecord(
            plugin_name="restarting_fast_to",
            state="restarting",
            protocol_version=(1, 1),
            capabilities={"eval_visible_v1"},
            channel=v11_ch,
        )
        sup_v10._workers["restarting_fast_to"] = rec_restarting
        t0 = _time.monotonic()
        with pytest.raises(RpcChannelClosedError):
            await sup_v10._request_worker(
                "restarting_fast_to",
                EvalToolVisibleReq(tool_name="t_fast", tool_ctx=ToolContextDTO()),
                timeout=0.05,
            )
        assert (_time.monotonic() - t0) < 1.0

        # disable_direct_image_injection 透传、artifact 读路径沙箱边界、以及 AI 热关后局部实体重放不抹工具
        import json as _json

        from gsuid_core.runtime_bridge import ai_bridge as ab_reg_mod
        from gsuid_core.ai_core.planning import workspace as plan_ws_mod
        from gsuid_core.runtime_bridge.worker_proxies import (
            get_worker_plan_ctx,
            get_worker_model_caps,
            worker_tool_call_scope,
        )

        ctx_no_direct = ToolContext(extra={"disable_direct_image_injection": True, "secret_x": "drop"})
        dto_extra = _json.loads(ab_reg_mod.serialize_tool_context(ctx_no_direct).extra_json)
        assert dto_extra == {"disable_direct_image_injection": True}

        with pytest.raises(RuntimeError):
            with worker_tool_call_scope(
                ToolContextDTO(plan_task_id="t_sc", model_provider="gemini", model_supports_image=True)
            ):
                p_in = get_worker_plan_ctx()
                assert p_in is not None and p_in.task_id == "t_sc"
                assert get_worker_model_caps() == ("gemini", True)
                raise RuntimeError("boom")
        assert get_worker_plan_ctx() is None and get_worker_model_caps() == ("openai", False)

        fake_art_root = tmp_path / "art_root_guard"
        safe_cfg = fake_art_root / "r1" / "t1" / "workspace" / "config.json"
        safe_cfg.parent.mkdir(parents=True)
        safe_cfg.write_text("{}", encoding="utf-8")
        secret_env = fake_art_root / "r1" / "t1" / "workspace" / ".env"
        secret_env.write_text("K=V", encoding="utf-8")
        outside_file = tmp_path / "outside.txt"
        outside_file.write_text("out", encoding="utf-8")
        monkeypatch.setattr(plan_ws_mod, "ARTIFACT_ROOT", fake_art_root)
        assert ab_reg_mod._resolve_safe_artifact_read_path(str(safe_cfg)) == str(safe_cfg.resolve())
        assert ab_reg_mod._resolve_safe_artifact_read_path(str(secret_env)) == ""
        assert ab_reg_mod._resolve_safe_artifact_read_path(str(outside_file)) == ""

        from gscore_sdk.wire.catalog import ToolSpec, EntitySpec
        from gsuid_core.ai_core.register import _ENTITIES as _host_ents, _TOOL_REGISTRY as _host_tools

        async def _noop_rpc_call(
            frame: RpcFrame,
            *,
            timeout: float | None = 60.0,
            bot: object | None = None,
            allow_user_outbound: bool = True,
        ) -> RpcFrame:
            del frame, timeout, bot, allow_user_outbound
            return SyncKnowledgeResp(ok=True)

        monkeypatch.setattr(ai_gate, "is_ai_enabled", lambda: True)
        try:
            ab_reg_mod._mount_ai_state(
                plugin_name="hot_toggle_plg",
                tools=[ToolSpec(name="hot_keep_tool", plugin="hot_toggle_plg", description="keep")],
                to_ai_triggers=[],
                entities=[EntitySpec(id="ht_old", plugin="hot_toggle_plg", title="old", content="c")],
                image_entities=[],
                aliases=[],
                agent_nodes=[],
                skills=[],
                rpc_call=_noop_rpc_call,
                replace=True,
            )
            ab_reg_mod.pending_ai_catalog_store.replace_entities(
                "hot_toggle_plg",
                [EntitySpec(id="ht_new", plugin="hot_toggle_plg", title="new", content="c2")],
                [],
            )
            replayed_cnt = ab_reg_mod.replay_pending_ai_catalogs(lambda _p: _noop_rpc_call)
            assert replayed_cnt == 1
            assert any("hot_keep_tool" in cat for cat in _host_tools.values())
            ht_ids = [str(e["id"]) for e in _host_ents if "plugin" in e and e["plugin"] == "hot_toggle_plg"]
            assert ht_ids == ["ht_new"]
        finally:
            ab_reg_mod.unmount_remote_ai_catalog("hot_toggle_plg")
            monkeypatch.setattr(ai_gate, "is_ai_enabled", orig_ai_enabled)

        fake_ch = _FakeFlushChannel()
        rt = WorkerRuntimeState(
            plugin_name="dirty_probe",
            channel=fake_ch,
            worker_secret="sec",
            spool_dir=tmp_path / "dirty_spool",
        )
        rt.attach_loop(asyncio.get_running_loop())
        rt.ready_sent = True
        rt.entities_raw.append({"id": "e1", "plugin": "dirty_probe", "title": "t1", "content": "c1", "tags": []})
        rt.mark_entity_partition_dirty()
        await asyncio.wait_for(first_in_flight.wait(), timeout=2.0)
        # 请求飞行期间并发 ai_entity：被 note_entity_mutation_during_partition_sync 吸收，不乱序 push delta
        rt.entities_raw.clear()
        rt.entities_raw.append({"id": "e2", "plugin": "dirty_probe", "title": "t2", "content": "c2", "tags": []})
        rt.entities_raw.append({"id": "e3", "plugin": "dirty_probe", "title": "t3", "content": "c3", "tags": []})
        assert rt.note_entity_mutation_during_partition_sync() is True
        release_first.set()
        if rt._entity_flush_task is not None:
            await asyncio.wait_for(rt._entity_flush_task, timeout=2.0)
        await rt.sync_entities(sync_vectors=False, only_if_dirty=True)
        assert seen_ent_counts == [1, 2] and pushed_frames == []

        # @on_ai_register 批量模式下先 ai_entity 再 unregister：禁止抢跑与回写旧 delta，末尾单次排空
        from gscore_sdk.wire.catalog import EntitySpec
        from gscore_sdk.wire.rpc_frames import CatalogDeltaUpdate

        rt._delta_batch_mode = True
        rt.entities_raw.clear()
        rt.entities_raw.append({"id": "old_e", "plugin": "dirty_probe", "title": "old", "content": "c", "tags": []})
        rt._emit_delta_if_ready(
            CatalogDeltaUpdate(
                plugin_name="dirty_probe",
                entities=[EntitySpec(id="old_e", plugin="dirty_probe", title="old", content="c", tags=[])],
            )
        )
        rt.entities_raw.clear()
        rt.mark_entity_partition_dirty()
        await asyncio.sleep(0)
        assert seen_ent_counts == [1, 2]
        requested_before_batch = len(requested_frames)
        rt._delta_batch_mode = False
        await rt.flush_batched_deltas()
        new_reqs = requested_frames[requested_before_batch:]
        assert not any(isinstance(f, CatalogDeltaUpdate) for f in new_reqs)
        await rt.sync_entities(sync_vectors=False, only_if_dirty=True)
        assert seen_ent_counts == [1, 2, 0]

        # sync_entities(sync_vectors=True) 飞行期间并发 ai_entity 亦受 flushing 守卫并在首轮后补齐分区
        first_in_flight.clear()
        release_first.clear()
        seen_vec_flags: list[bool] = []
        orig_req = fake_ch.request

        async def _vec_req(frame: RpcFrame, *, timeout: float | None = 60.0) -> RpcFrame:
            if isinstance(frame, SyncKnowledgeReq):
                seen_vec_flags.append(frame.sync_vectors)
                if len(seen_vec_flags) == 1:
                    first_in_flight.set()
                    await release_first.wait()
                return SyncKnowledgeResp(ok=True)
            return await orig_req(frame, timeout=timeout)

        monkeypatch.setattr(fake_ch, "request", _vec_req)
        vec_task = asyncio.create_task(rt.sync_entities(sync_vectors=True))
        await asyncio.wait_for(first_in_flight.wait(), timeout=2.0)
        rt.entities_raw.append({"id": "e4", "plugin": "dirty_probe", "title": "t4", "content": "c4", "tags": []})
        assert rt.note_entity_mutation_during_partition_sync() is True
        release_first.set()
        await asyncio.wait_for(vec_task, timeout=2.0)
        await rt.sync_entities(sync_vectors=False, only_if_dirty=True)
        assert seen_vec_flags == [True, False]

        # 通道返回 RpcRemoteError 时，后台脏刷与 reload_skills 须静默记录告警而不泄漏未检索异常
        async def _remote_err_req(frame: RpcFrame, *, timeout: float | None = 60.0) -> RpcFrame:
            del frame, timeout
            raise RpcRemoteError("RuntimeError", "simulated remote overload")

        monkeypatch.setattr(fake_ch, "request", _remote_err_req)
        rt._entity_partition_dirty = True
        await rt.sync_entities(sync_vectors=False, only_if_dirty=True)
        rt._pending_skills_reload = True
        await rt.flush_pending_skills_reload()
        monkeypatch.setattr(fake_ch, "request", orig_req)
        rt._entity_partition_dirty = False

        # reload_skills 撞限流时保留脏位并延迟尾随补刷，避免丢掉最后一次技能改动
        from gsuid_core.runtime_bridge import worker_shim as ws_mod

        rl_attempts: list[int] = []

        async def _rl_then_ok(frame: RpcFrame, *, timeout: float | None = 60.0) -> RpcFrame:
            del timeout
            if isinstance(frame, HostAiServiceReq) and frame.service == "reload_skills":
                rl_attempts.append(1)
                if len(rl_attempts) == 1:
                    return HostAiServiceResp(ok=False, error="reload_skills rate limit exceeded")
                return HostAiServiceResp(ok=True)
            return SyncKnowledgeResp(ok=True)

        monkeypatch.setattr(fake_ch, "request", _rl_then_ok)
        monkeypatch.setattr(ws_mod, "_SKILLS_RELOAD_RETRY_S", 0.02)
        rt._pending_skills_reload = True
        await rt.flush_pending_skills_reload()
        await asyncio.sleep(0)
        assert rt._pending_skills_reload is True and rt._skills_reload_retry_task is not None
        await asyncio.wait_for(rt._skills_reload_retry_task, timeout=1.0)
        await asyncio.sleep(0)
        if rt._skills_reload_task is not None:
            await asyncio.wait_for(rt._skills_reload_task, timeout=1.0)
        assert rl_attempts == [1, 1] and rt._pending_skills_reload is False
        monkeypatch.setattr(fake_ch, "request", orig_req)

        # 通道断开时 _on_close 须立刻唤醒 wait_ai_core_ready()，避免阻塞到 300s 超时
        from gscore_sdk.wire.rpc_frames import AiHostStateDTO
        from gsuid_core.runtime_bridge.worker_host import WorkerProcessRunner

        runner_probe = WorkerProcessRunner(
            host="127.0.0.1", port=0, plugin_name="dirty_probe", worker_secret="sec", spool_dir=tmp_path
        )
        runner_probe._runtime = rt
        rt.apply_ai_host_state(AiHostStateDTO(ai_enabled=True, ai_core_ready=False, ai_core_initializing=True))
        changed_ev = rt.ai_state_changed
        await runner_probe._on_close()
        assert changed_ev.is_set() and rt.ai_host_state.ai_core_initializing is False

        # 独立 Worker 关机钩子单点异常隔离：前序抛错不得阻断后续关机钩子，并仍向宿主回报 ok=False
        import gsuid_core.server as srv_mod
        from gscore_sdk.wire.rpc_frames import WorkerStartPhaseReq

        worker_sd_ran: list[str] = []

        async def _worker_sd_boom() -> None:
            worker_sd_ran.append("boom")
            raise RuntimeError("worker shutdown fail")

        async def _worker_sd_after() -> None:
            await asyncio.sleep(0)
            worker_sd_ran.append("after")

        with monkeypatch.context() as mp:
            mp.setattr(
                srv_mod,
                "core_shutdown_def",
                {
                    srv_mod._DefHook(priority=0, func=_worker_sd_boom),
                    srv_mod._DefHook(priority=10, func=_worker_sd_after),
                },
            )
            rt.baseline_shutdown_hooks = set()
            sd_resp = await runner_probe._handle_start_phase(rt, WorkerStartPhaseReq(phase="shutdown"))
        assert worker_sd_ran == ["boom", "after"]
        assert sd_resp.ok is False and "_worker_sd_boom" in sd_resp.error

        first_in_flight.clear()
        release_first.clear()
        rt.schedule_skills_reload()
        await asyncio.wait_for(first_in_flight.wait(), timeout=2.0)
        rt.schedule_skills_reload()
        release_first.set()
        if rt._skills_reload_task is not None:
            await asyncio.wait_for(rt._skills_reload_task, timeout=2.0)
        assert len(seen_skill_reloads) == 2

    asyncio.run(_scenario())


def test_web_proxy_security_and_runtime_api_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖运行模式 API 鉴权/拦截、脱敏环境、路由命名空间、静态页穿越与配置路径守卫。"""
    import gsuid_core.webconsole.plugins_api as _plugins_api_mod

    del _plugins_api_mod
    from gsuid_core.sv import SL, Plugins
    from gsuid_core.data_store import gs_data_path
    from gscore_sdk.wire.catalog import PageSpec, RouteSpec, ConfigGroupSpec
    from gsuid_core.runtime_bridge import web_proxy as wp_mod
    from gsuid_core.webconsole.app_app import app
    from gsuid_core.webconsole.web_api import require_auth, require_admin
    from gsuid_core.webconsole.plugin_page import get_plugin_page
    from gsuid_core.runtime_bridge.process_utils import (
        is_trusted_worker_pid,
        build_sanitized_worker_env,
    )

    client = TestClient(app)
    admin_session = make_session_record("admin")

    app.dependency_overrides.pop(require_auth, None)
    app.dependency_overrides.pop(require_admin, None)
    assert client.post("/api/plugins/core_command/runtime-mode", json={"runtime_mode": "isolated"}).status_code == 401
    app.dependency_overrides[require_auth] = lambda: make_session_record("user")
    try:
        assert (
            client.post("/api/plugins/core_command/runtime-mode", json={"runtime_mode": "isolated"}).status_code == 403
        )
        assert client.post("/api/plugins/core_command/worker/restart").status_code == 403

        had_core_cmd = "core_command" in SL.plugins
        if not had_core_cmd:
            SL.plugins["core_command"] = Plugins(name="core_command", force=True)
        app.dependency_overrides[require_auth] = lambda: admin_session
        app.dependency_overrides[require_admin] = lambda: admin_session
        try:
            blk = client.post("/api/plugins/core_command/runtime-mode", json={"runtime_mode": "isolated"}).json()
            assert blk["status"] == 1 and blk["data"]["blocked"] is True
            assert blk["data"]["isolation_verdict"] == "FORBIDDEN_HOST_INTERNAL"
            assert len(blk["data"]["isolation_diagnostics"]) >= 1
            rst_err = client.post("/api/plugins/core_command/worker/restart").json()
            assert rst_err["status"] == 1

            monkeypatch.setenv("OPENAI_API_KEY", "sk-test-never-leak")
            monkeypatch.setenv("WS_TOKEN", "ws-secret-never-leak")
            sanitized_env = build_sanitized_worker_env(plugin_name="DemoPlugin")
            assert "OPENAI_API_KEY" not in sanitized_env and "WS_TOKEN" not in sanitized_env
            assert sanitized_env["GSCORE_WORKER_PLUGIN_NAME"] == "DemoPlugin"
            assert wp_mod._sanitized_query_string("a=1&token=admin_jwt&b=2", strip_token=True) == "a=1&b=2"
            assert wp_mod._sanitized_query_string("a=1&token=user_val", strip_token=False) == "a=1&token=user_val"
            assert is_trusted_worker_pid(os.getpid(), os.getpid()) is True
            other_pid = os.getppid() if os.getppid() != os.getpid() else 99999999
            assert is_trusted_worker_pid(other_pid, os.getpid()) is False

            assert wp_mod._validate_plugin_config_path(str(gs_data_path / "DemoPlugin" / "config.json")) is not None
            assert wp_mod._validate_plugin_config_path(str(gs_data_path / "config.json")) is None
            assert wp_mod._validate_plugin_config_path(str(gs_data_path / "ai_core" / "ai_config.json")) is None
            assert wp_mod._validate_plugin_config_path("") is None
            empty_proxy = wp_mod.RemoteStringConfigProxy(
                ConfigGroupSpec(config_name="_empty_cfg_probe", plugin_name="DemoPlugin", config_path="", fields=[]),
                push_fn=lambda _p: asyncio.sleep(0),
            )
            assert empty_proxy._has_valid_path is False

            assert wp_mod._is_valid_plugin_route_path("DemoPlugin", "/api/auth/login") is False
            assert wp_mod._is_valid_plugin_route_path("DemoPlugin", "/app") is False
            assert wp_mod._is_valid_plugin_route_path("DemoPlugin", "/api/other_plugin/x") is False
            assert wp_mod._is_valid_plugin_route_path("DemoPlugin", "/api/demoplugin/status") is True
            assert wp_mod._is_valid_plugin_route_path("demo_storage", "/api/demo-storage/health") is True

            # 同路径不同 HTTP 方法（GET + POST）均须成功挂载，且不破坏宿主 /openapi.json 生成
            wp_mod.mount_remote_routes(
                "DemoPlugin",
                [
                    RouteSpec(path="/api/demoplugin/items", methods=["GET"], plugin_name="DemoPlugin"),
                    RouteSpec(
                        path="/api/demoplugin/items",
                        methods=["POST"],
                        plugin_name="DemoPlugin",
                        require_auth=False,
                    ),
                ],
                asgi_port=18888,
                worker_secret="s",
            )
            try:
                mounted_methods: set[str] = set()
                for rt in app.router.routes:
                    if wp_mod._route_path_str(rt) == "/api/demoplugin/items":
                        ms = rt.__dict__["methods"] if "methods" in rt.__dict__ else set()
                        if isinstance(ms, set):
                            mounted_methods.update(str(m) for m in ms)
                assert {"GET", "POST"}.issubset(mounted_methods)
                app.openapi_schema = None
                openapi_doc = app.openapi()
                assert "/api/demoplugin/items" in openapi_doc["paths"]
            finally:
                wp_mod.unmount_remote_routes("DemoPlugin")
                app.openapi_schema = None

            wp_mod.mount_remote_routes(
                "DemoPlugin",
                [RouteSpec(path="/api/auth/hijack", methods=["GET"], plugin_name="DemoPlugin")],
                asgi_port=18888,
                worker_secret="s",
            )
            assert not any(wp_mod._route_path_str(r) == "/api/auth/hijack" for r in app.router.routes)

            fake_plugins_root = tmp_path / "plugins_page_root"
            ok_plg_dir = fake_plugins_root / "demo_page_plg"
            (ok_plg_dir / "dist").mkdir(parents=True)
            (ok_plg_dir / "dist" / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
            (ok_plg_dir / "dist" / "config.json").write_text("{}", encoding="utf-8")
            (fake_plugins_root / "outside").mkdir(parents=True)
            (fake_plugins_root / "outside" / "index.html").write_text("<h1>esc</h1>", encoding="utf-8")
            monkeypatch.setattr(wp_mod, "PLUGINS_PATH", fake_plugins_root)
            assert wp_mod._is_within_plugin_dir("demo_page_plg", str(ok_plg_dir)) is None
            try:
                wp_mod.mount_remote_pages(
                    "demo_page_plg",
                    [
                        PageSpec(
                            plugin="demo_page_plg",
                            plugin_id="demo-page-plg",
                            page_id="bad-escape",
                            static_dir=str(fake_plugins_root / "outside"),
                            index="index.html",
                            title={"zh-CN": "bad"},
                            description={"zh-CN": "bad"},
                            confirm_message={"zh-CN": "bad"},
                            icon="",
                        ),
                        PageSpec(
                            plugin="demo_page_plg",
                            plugin_id="demo-page-plg",
                            page_id="bad-ext",
                            static_dir=str(ok_plg_dir / "dist"),
                            index="config.json",
                            title={"zh-CN": "bad"},
                            description={"zh-CN": "bad"},
                            confirm_message={"zh-CN": "bad"},
                            icon="",
                        ),
                        PageSpec(
                            plugin="demo_page_plg",
                            plugin_id="demo-page-plg",
                            page_id="good-page",
                            static_dir=str(ok_plg_dir / "dist"),
                            index="index.html",
                            title={"zh-CN": "ok"},
                            description={"zh-CN": "ok"},
                            confirm_message={"zh-CN": "ok"},
                            icon="",
                        ),
                    ],
                )
                assert get_plugin_page("demo_page_plg", "bad-escape") is None
                assert get_plugin_page("demo_page_plg", "bad-ext") is None
                assert get_plugin_page("demo-page-plg", "good-page") is None
                assert get_plugin_page("demo_page_plg", "good-page") is not None
            finally:
                wp_mod.unmount_remote_pages("demo_page_plg")

            # P0/P1/P2 安全与契约回归：SQL 词法/迁移护栏、跨插件路径隔离、HMAC 字节验签与重放、RM 计数与 SDK Schema
            from typing import Tuple as Tup, Literal, Optional as Opt

            from gscore_sdk import Plugin as SdkRegPlugin
            from gscore_sdk.plugin import _type_to_json_schema
            from gscore_sdk.wire.codec import event_to_wire, wire_to_event
            from gscore_sdk.wire.messages import Event as WireEv, Message as WireMsg
            from gscore_sdk.wire.rpc_frames import RmAsyncReq
            from gscore_sdk.runtime.ipc_worker import IpcWorkerBackend
            from gsuid_core.runtime_bridge.spool import get_ipc_spool_dir, sanitize_plugin_slug
            from gsuid_core.utils.resource_manager import ResourceManager
            from gsuid_core.runtime_bridge.ai_bridge import _is_path_outside_other_plugin_spool
            from gsuid_core.runtime_bridge.db_rpc_host import validate_rpc_sql, validate_migration_sql
            from gsuid_core.runtime_bridge.rm_rpc_host import handle_rm_async_rpc
            from gsuid_core.runtime_bridge.worker_host import _anno_matches_names
            from gsuid_core.runtime_bridge.caller_resolve import _is_wrapper_frame
            from gsuid_core.runtime_bridge.db_admin_proxy import _resolve_col_kind, _validate_worker_sqlite_path
            from gsuid_core.runtime_bridge.isolation_check import (
                check_all_plugins_isolation,
            )

            assert validate_rpc_sql("CREATE INDEX i ON webuser(password)") is not None
            assert validate_rpc_sql("CREATE TABLE t (u INT REFERENCES webuser(id))") is not None
            assert validate_migration_sql('CREATE TABLE IF NOT EXISTS "x/*" ; DROP TABLE webuser; /*"') is not None
            assert validate_migration_sql("CREATE TABLE IF NOT EXISTS t AS SELECT * FROM coreuser") is not None

            assert (
                wp_mod._validate_plugin_config_path(str(gs_data_path / "custom_secret.json"), plugin_name="ai") is None
            )
            assert (
                wp_mod._validate_plugin_config_path(
                    str(gs_data_path / "plugins" / "victim" / "c.json"), plugin_name="ai"
                )
                is None
            )
            assert (
                wp_mod._validate_plugin_config_path(
                    str(gs_data_path / "plugins_configs" / "victim.json"), plugin_name="ai"
                )
                is None
            )
            assert (
                wp_mod._validate_plugin_config_path(str(gs_data_path / "ai_other" / "c.json"), plugin_name="ai") is None
            )
            assert (
                _validate_worker_sqlite_path(str(gs_data_path / "ai_core" / "mem.db"), plugin_name="DemoPlugin") is None
            )
            assert (
                _validate_worker_sqlite_path(
                    str(gs_data_path / "plugins" / "victim" / "db.sqlite"), plugin_name="DemoPlugin"
                )
                is None
            )
            assert (
                _validate_worker_sqlite_path(
                    str(gs_data_path / "plugins" / "DemoPlugin" / "db.sqlite"), plugin_name="DemoPlugin"
                )
                is not None
            )
            assert _resolve_col_kind("dict[str, int]") == "json" and _resolve_col_kind("list[str]") == "json"

            other_spool = get_ipc_spool_dir() / sanitize_plugin_slug("other_plugin") / "x.bin"
            own_spool = get_ipc_spool_dir() / sanitize_plugin_slug("DemoPlugin") / "x.bin"
            assert _is_path_outside_other_plugin_spool(other_spool, "DemoPlugin") is False
            assert _is_path_outside_other_plugin_spool(own_spool, "DemoPlugin") is True

            # HMAC 非 ASCII 头值不抛 TypeError、query 绑定与单次 nonce 防重放
            h_sec = "review_hmac_secret"
            signed_q = wp_mod.sign_internal_proxy_headers(
                h_sec, client_ip="198.51.100.7", method="GET", path="/api/demo/q", query="a=1"
            )
            bad_sig_hdrs = dict(signed_q)
            bad_sig_hdrs["x-gscore-internal-sig"] = "é_non_ascii"
            assert wp_mod.verify_internal_proxy_headers(
                h_sec, bad_sig_hdrs, method="GET", path="/api/demo/q", query="a=1"
            ) == (
                None,
                None,
            )
            assert wp_mod.verify_internal_proxy_headers(
                h_sec, signed_q, method="GET", path="/api/demo/q", query="a=2"
            ) == (
                None,
                None,
            )
            assert (
                wp_mod.verify_internal_proxy_headers(
                    h_sec, signed_q, method="GET", path="/api/demo/q", query="a=1", check_replay=True
                )[0]
                == "198.51.100.7"
            )
            assert wp_mod.verify_internal_proxy_headers(
                h_sec, signed_q, method="GET", path="/api/demo/q", query="a=1", check_replay=True
            ) == (None, None)
            assert wp_mod._has_unsafe_proxy_path(b"/api/demo/a%3Ftoken=x", "/api/demo/a?token=x") is True
            assert wp_mod._safe_ws_close_code(1006) == 1000 and wp_mod._coerce_bool_value("false") is False

            # FastAPI 0.165+ _IncludedRouter 展开：include_router 嵌套 HTTP/WS 路由提取与宿主冲突检测
            from fastapi import Depends as FastDepends, FastAPI as FastAPIApp, APIRouter as FastAPIRouter

            from gsuid_core.runtime_bridge.worker_web_shim import _extract_route_specs

            def _dummy_auth_dep() -> None:
                return None

            inc_app = FastAPIApp(docs_url=None, redoc_url=None, openapi_url=None)
            inc_parent = FastAPIRouter(prefix="/api/inc_plg", dependencies=[FastDepends(_dummy_auth_dep)])
            inc_child = FastAPIRouter(prefix="/sub")
            inc_child.add_api_route("/ping", lambda: {"ok": True}, methods=["GET"])
            inc_parent.include_router(inc_child)
            inc_parent.add_api_websocket_route("/ws", lambda _ws: None)
            inc_app.include_router(inc_parent)
            extracted = _extract_route_specs(
                inc_app.router.routes[-1],
                plugin_name="inc_plg",
                auth_fns=frozenset({_dummy_auth_dep}),
                admin_fns=frozenset(),
                header_only_fns=frozenset(),
            )
            extracted_by_path = {s.path: s for s in extracted}
            ping_spec = extracted_by_path["/api/inc_plg/sub/ping"]
            ws_spec = extracted_by_path["/api/inc_plg/ws"]
            assert ping_spec.require_auth is True and ping_spec.is_websocket is False
            assert ws_spec.is_websocket is True and ws_spec.require_auth is True
            assert "/api/inc_plg" in wp_mod._collect_host_api_prefixes(inc_app.router.routes, set())
            assert wp_mod._route_conflicts_with_existing(inc_app.router.routes, "/api/inc_plg/sub/ping", False, ["GET"])
            assert wp_mod._route_conflicts_with_existing(inc_app.router.routes, "/api/inc_plg/ws", True)

            # RM 覆盖写扣减旧体积 + pin 归属校验
            local_rm = ResourceManager()
            local_rm._put("img_0000000000000001", b"a" * 1000)
            local_rm._put("img_0000000000000001", b"b" * 200)
            assert local_rm._total_bytes == 200
            pin_deny = asyncio.run(
                handle_rm_async_rpc(
                    "attacker_plg",
                    RmAsyncReq(op="pin", resource_id="img_0000000000000002", group_id="group_1", inline_bytes=b"x"),
                )
            )
            assert pin_deny.ok is False

            assert _anno_matches_names("pkg.BotConfig", ("Bot",)) is False
            assert _anno_matches_names("MyEvent | None", ("Event",)) is False
            assert _anno_matches_names("Optional[Event]", ("Event",)) is True
            assert _is_wrapper_frame(str(tmp_path / "gsuid_core" / "plugins" / "demo" / "plugin.py")) is False

            # 静态预检：相对跨插件导入、SyntaxError fail-closed、属性链路访问、嵌套子包与局部 RM 无误报
            iso_root = tmp_path / "iso_review_root"
            (iso_root / "plg_a").mkdir(parents=True)
            (iso_root / "plg_b").mkdir(parents=True)
            (iso_root / "plg_bad_syn").mkdir(parents=True)
            (iso_root / "plg_attr_hook").mkdir(parents=True)
            (iso_root / "plg_nested" / "plg_nested" / "plg_b").mkdir(parents=True)
            (iso_root / "plg_clean").mkdir(parents=True)
            (iso_root / "plg_a" / "__init__.py").write_text("from ..plg_b import x\n", encoding="utf-8")
            (iso_root / "plg_b" / "__init__.py").write_text("x = 1\n", encoding="utf-8")
            (iso_root / "plg_bad_syn" / "__init__.py").write_text("def broken(:\n", encoding="utf-8")
            (iso_root / "plg_attr_hook" / "__init__.py").write_text(
                "import gsuid_core.ai_core as ac\n_ = ac.hooks.register_hook\n", encoding="utf-8"
            )
            (iso_root / "plg_nested" / "__init__.py").write_text("", encoding="utf-8")
            (iso_root / "plg_nested" / "plg_nested" / "plg_b" / "__init__.py").write_text("Y = 1\n", encoding="utf-8")
            (iso_root / "plg_nested" / "plg_nested" / "__init__.py").write_text("import plg_b\n", encoding="utf-8")
            (iso_root / "plg_clean" / "__init__.py").write_text(
                "class LocalRM:\n"
                "    def peek(self, k): return k\n"
                "RM = LocalRM()\n"
                "RM.peek('k')\n"
                "async def f(async_maker):\n"
                "    d = {}\n"
                "    async with async_maker() as s:\n"
                "        d.get('x')\n"
                "        await s.commit()\n",
                encoding="utf-8",
            )
            iso_reps = check_all_plugins_isolation(plugins_root=iso_root, buildin_root=tmp_path / "no_buildin")
            assert iso_reps["plg_a"]["can_isolate"] is False
            assert iso_reps["plg_bad_syn"]["can_isolate"] is False
            assert iso_reps["plg_attr_hook"]["can_isolate"] is False
            assert iso_reps["plg_nested"]["can_isolate"] is True
            assert iso_reps["plg_clean"]["verdict"] == "COMPATIBLE"

            # SDK Schema、positional-only/*args、cron 命名空间、Event bytes 无损往返与大文本 base64:// 不损坏
            lit_schema = _type_to_json_schema(Opt[Literal["a", "b"]])
            assert lit_schema == {"type": ["string", "null"], "enum": ["a", "b", None]}
            tup_schema = _type_to_json_schema(Tup[str, int])
            assert tup_schema == {"type": "array", "prefixItems": [{"type": "string"}, {"type": "integer"}]}

            pos_plg = SdkRegPlugin("pos_sdk_probe")

            @pos_plg.ai_tool()
            async def pos_tool(a: int, /, *rest: str) -> str:
                """位置参数测试。"""
                return f"{a}:{','.join(rest)}"

            @pos_plg.ai_tool()
            async def opt_var_tool(a: int, b: str = "def", *rest: str) -> str:
                """可选位置参数加变长参数测试。"""
                return f"{a}:{b}:{','.join(rest)}"

            @pos_plg.cron("daily_job", "interval", seconds=3600)
            async def _daily() -> None:
                return None

            try:
                assert asyncio.run(pos_plg.dispatch_tool("pos_tool", {"a": 7, "rest": ["x", "y"]})) == "7:x,y"
                assert asyncio.run(pos_plg.dispatch_tool("opt_var_tool", {"a": 3, "rest": ["p"]})) == "3:def:p"
                assert (
                    asyncio.run(pos_plg.dispatch_tool("opt_var_tool", {"a": 3, "b": "hi", "rest": ["p"]})) == "3:hi:p"
                )
                assert pos_plg._cron_jobs[0].job_id == "pos_sdk_probe:daily_job"
            finally:
                from gscore_sdk.plugin import unregister_sdk_plugin
                from gsuid_core.ai_core import register as ai_reg

                unregister_sdk_plugin("pos_sdk_probe")
                for cat_dict in ai_reg.get_registered_tools().values():
                    cat_dict.pop("pos_tool", None)
                    cat_dict.pop("opt_var_tool", None)
                SL.lst.pop("pos_sdk_probe", None)
                SL.plugins.pop("pos_sdk_probe", None)

            raw_ev = WireEv(bot_id="OneBot", content=[WireMsg(type="image", data=b"\x89PNG\r\n")])
            rt_ev = wire_to_event(event_to_wire(raw_ev))
            assert rt_ev.content[0].data == b"\x89PNG\r\n"

            from gscore_sdk.runtime.ipc_transport import MultiplexedRpcChannel

            dummy_chan = object.__new__(MultiplexedRpcChannel)
            big_text_b64 = "base64://" + ("A" * 70000)
            dummy_backend = IpcWorkerBackend(dummy_chan, plugin_name="DemoPlugin", spool_dir=tmp_path, pid=os.getpid())
            packed_txt = dummy_backend.pack_single_message_sync(WireMsg(type="text", data=big_text_b64), {})
            assert packed_txt == {"type": "text", "data": big_text_b64}
            url_json, _url_blobs = dummy_backend.pack_any_payload_sync("https://example.invalid/doc")
            assert '"type": "text"' in url_json and "link://" not in url_json

            # 在线更新独立进程插件须在 git_pull 前先停 Worker 释放文件锁，并在拉取后恢复启动
            from gsuid_core.utils.plugins_update import _plugins as upd_mod
            from gsuid_core.runtime_bridge.supervisor import get_plugin_supervisor

            fake_repo = tmp_path / "iso_upd_plg"
            fake_repo.mkdir()
            (fake_repo / "__init__.py").write_text("from gsuid_core.sv import SV\n", encoding="utf-8")
            order_log: list[str] = []
            sup = get_plugin_supervisor()

            async def _fake_stop(name: str, **_kw: object) -> None:
                order_log.append(f"stop:{name}")

            async def _fake_start(name: str, **_kw: object) -> object:
                order_log.append(f"start:{name}")
                return object()

            async def _fake_pull(_path: Path) -> tuple[bool, str]:
                order_log.append("git_pull")
                return True, "Already up to date."

            async def _fake_report(_name: str, *, fresh: bool = False) -> dict[str, object]:
                del fresh
                return {"can_isolate": True}

            async def _fake_true(_p: Path) -> bool:
                return True

            async def _fake_fetch(_p: Path) -> tuple[bool, str]:
                return True, ""

            async def _fake_branch(_p: Path) -> str:
                return "main"

            async def _fake_diff(_p: Path, *_a: object, **_kw: object) -> list[str]:
                return ["feat: test update"]

            async def _fake_refresh(_t: str, **_kw: object) -> None:
                return None

            monkeypatch.setattr(upd_mod, "git_is_valid_repo", _fake_true)
            monkeypatch.setattr(upd_mod, "git_fetch", _fake_fetch)
            monkeypatch.setattr(upd_mod, "git_get_current_branch", _fake_branch)
            monkeypatch.setattr(upd_mod, "git_diff_commits", _fake_diff)
            monkeypatch.setattr(upd_mod, "git_pull", _fake_pull)
            monkeypatch.setattr(upd_mod.plugin_registry, "refresh_one", _fake_refresh)
            monkeypatch.setattr(
                sup, "resolve_isolated_plugin_name", lambda n: "iso_upd_plg" if n == "iso_upd_plg" else None
            )
            monkeypatch.setattr(sup, "stop_worker", _fake_stop)
            monkeypatch.setattr(sup, "start_worker", _fake_start)
            monkeypatch.setattr(sup, "aget_isolation_report", _fake_report)
            upd_logs = asyncio.run(upd_mod.update_from_git_async(0, fake_repo))
            assert any("iso_upd_plg" in line for line in upd_logs)
            assert order_log == ["stop:iso_upd_plg", "git_pull", "start:iso_upd_plg"]

            # --force-in-process 生效时禁止切换独立进程；_cleanup_failed_start 不篡改 stopping_intentionally
            from gsuid_core.runtime_bridge import state as rt_state
            from gsuid_core.runtime_bridge.supervisor_catalog import WorkerRecord

            rt_state.set_force_in_process(True)
            try:
                with pytest.raises(PermissionError):
                    asyncio.run(sup.switch_plugin_runtime_mode("DemoPlugin", "isolated"))
            finally:
                rt_state.set_force_in_process(False)
            fail_rec = WorkerRecord(plugin_name="_fail_cleanup_probe", secret="s")
            fail_rec.stopping_intentionally = False
            asyncio.run(sup._cleanup_failed_start(fail_rec, unmount=False))
            assert fail_rec.stopping_intentionally is False and fail_rec.state == "crashed"

            # 回归：精简插件 JSON 缺少 sv 键时 SV 正常初始化；且 SV 初始化异常不得向 SL.lst 残留半成品
            from gsuid_core.sv import SV as CoreSV, config_plugins as core_cfg_plugins

            min_plg = "_min_cfg_sv_probe"
            min_sv_name = "_min_cfg_sv_svc"
            bad_sv_name = "_bad_cfg_sv_svc"
            core_cfg_plugins[min_plg] = {"name": min_plg, "runtime_mode": "in_process"}
            try:
                ok_sv = CoreSV(min_sv_name, plugin_name=min_plg)
                assert ok_sv.enabled is True and min_sv_name in SL.lst
                assert isinstance(core_cfg_plugins[min_plg]["sv"], dict)
                core_cfg_plugins[min_plg]["sv"][bad_sv_name] = {"priority": 5}
                with pytest.raises(KeyError):
                    CoreSV(bad_sv_name, plugin_name=min_plg)
                assert bad_sv_name not in SL.lst
            finally:
                SL.lst.pop(min_sv_name, None)
                SL.lst.pop(bad_sv_name, None)
                plg_obj = SL.plugins.pop(min_plg, None)
                if plg_obj is not None:
                    SL.detail_lst.pop(plg_obj, None)
                core_cfg_plugins.pop(min_plg, None)
        finally:
            if not had_core_cmd:
                SL.plugins.pop("core_command", None)
    finally:
        app.dependency_overrides.pop(require_auth, None)
        app.dependency_overrides.pop(require_admin, None)


def test_isolated_worker_subprocess_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """真实独立子进程闭环：握手负控、get_client_ip 验签、持久化配置保留、ERROR+trace 日志、工具与触发器。"""

    async def _scenario() -> None:
        import psutil
        import structlog

        from gsuid_core.sv import SL, config_plugins
        from gsuid_core.models import Event, Message as CoreMessage
        from gsuid_core.segment import convert_message
        from gscore_sdk.wire.codec import event_to_wire
        from gsuid_core.data_store import get_res_path
        from gscore_sdk.wire.catalog import PluginCatalog
        from gsuid_core.runtime_bridge import supervisor_catalog as sc_mod
        from gscore_sdk.wire.rpc_frames import (
            HostWelcome,
            RpcEnvelope,
            WorkerHello,
            InvokeToolReq,
            InvokeToolDone,
            ToolContextDTO,
            CheckToolPermReq,
            InvokeTriggerReq,
            CheckToolPermResp,
            InvokeTriggerDone,
            EvalToolVisibleReq,
            EvalToolVisibleResp,
        )
        from gsuid_core.webconsole.app_app import app as host_web_app
        from gsuid_core.webconsole.web_api import (
            require_auth as host_require_auth,
            require_admin as host_require_admin,
        )
        from gscore_sdk.runtime.ipc_transport import MultiplexedRpcChannel, compute_worker_hmac
        from gsuid_core.utils.resource_manager import RM
        from gsuid_core.runtime_bridge.supervisor import PluginSupervisor
        from gsuid_core.utils.plugins_config.models import (
            GsDateConfig,
            GsDictConfig,
            GsListConfig,
            GsTimeRConfig,
            GsTimeRangeConfig,
        )
        from gsuid_core.utils.plugins_config.gs_config import all_config_list
        from gsuid_core.runtime_bridge.supervisor_catalog import WorkerRecord

        sup = PluginSupervisor()
        await sup.ensure_started()
        probe_name = f"tmp_iso_e2e_{os.getpid()}"
        extra_plugins_root = tmp_path / "iso_e2e_plugins"
        probe_dir = extra_plugins_root / probe_name
        cfg_file_path = get_res_path(probe_name) / "cfg.json"
        saved_cfg_entry = config_plugins.pop(probe_name, None)

        # 预置管理员在控制台保存的持久化插件配置（独立进程挂载不得覆盖回代码默认值）
        config_plugins[probe_name] = {
            "name": probe_name,
            "pm": 2,
            "priority": 3,
            "enabled": True,
            "area": "GROUP",
            "black_list": ["blocked_g"],
            "white_list": [],
            "bot_white_list": [],
            "bot_black_list": [],
            "prefix": ["#custom"],
            "force_prefix": [],
            "disable_force_prefix": False,
            "allow_empty_prefix": False,
            "alias": [],
            "sv": {},
            "runtime_mode": "isolated",
        }

        try:
            # 1) 真实 pending 握手负控（坏 HMAC / 坏主版本 / 不可信 PID）
            hs_secret = "handshake_neg_secret_hex"
            hs_rec = WorkerRecord(plugin_name="hs_probe", secret=hs_secret, spawned_pid=os.getpid())
            hs_fut: asyncio.Future[PluginCatalog] = asyncio.get_running_loop().create_future()
            sup._pending_handshakes["hs_probe"] = (hs_rec, hs_fut)
            try:
                for label, hello_frame, expected_reason in (
                    (
                        "bad_hmac",
                        WorkerHello(
                            plugin_name="hs_probe",
                            pid=os.getpid(),
                            nonce="n_bad_hmac",
                            auth_hmac="0" * 64,
                            protocol_version=(1, 0),
                        ),
                        "HMAC authentication failed",
                    ),
                    (
                        "bad_major",
                        WorkerHello(
                            plugin_name="hs_probe",
                            pid=os.getpid(),
                            nonce="n_bad_major",
                            auth_hmac=compute_worker_hmac(hs_secret, "n_bad_major"),
                            protocol_version=(99, 0),
                        ),
                        "IPC protocol major mismatch",
                    ),
                    (
                        "bad_pid",
                        WorkerHello(
                            plugin_name="hs_probe",
                            pid=os.getppid() if os.getppid() != os.getpid() else 99999999,
                            nonce="n_bad_pid",
                            auth_hmac=compute_worker_hmac(hs_secret, "n_bad_pid"),
                            protocol_version=(1, 0),
                        ),
                        "Untrusted worker PID",
                    ),
                ):
                    r_neg, w_neg = await asyncio.open_connection("127.0.0.1", sup._port)
                    neg_ch = MultiplexedRpcChannel(r_neg, w_neg, is_host=False)
                    await neg_ch.write_raw_envelope(RpcEnvelope(req_id=0, kind="req", frame=hello_frame))
                    neg_resp = await neg_ch.read_one_envelope(timeout=5.0)
                    assert isinstance(neg_resp.frame, HostWelcome) and neg_resp.frame.accepted is False, label
                    assert expected_reason in neg_resp.frame.reject_reason, (label, neg_resp.frame.reject_reason)
                    await neg_ch.close()
            finally:
                sup._pending_handshakes.pop("hs_probe", None)

            # 2) 拉起真实独立子进程（含 get_client_ip(request)、bot.logger.error、全类型配置与 @ai_tools）
            probe_dir.mkdir(parents=True, exist_ok=True)
            (probe_dir / "__init__.py").write_text(
                (
                    "import io\n"
                    "import os\n"
                    "import datetime\n"
                    "from PIL import Image\n"
                    "from fastapi import Depends, Request\n"
                    "from gsuid_core.sv import SV, Plugins\n"
                    "from gsuid_core.handler import command_start\n"
                    "from gsuid_core.aps import scheduler\n"
                    "from gsuid_core.gss import gss\n"
                    "from gsuid_core.segment import MessageSegment\n"
                    "from gsuid_core.message_models import Button\n"
                    "from gsuid_core.security_manager import get_client_ip\n"
                    "from gsuid_core.utils.resource_manager import RM\n"
                    "from gsuid_core.ai_core.register import ai_tools, ai_entity, on_ai_register\n"
                    "from gsuid_core.ai_core.tool_risk import check_pm, check_high_risk_operator\n"
                    "from gsuid_core.ai_core.configs.ai_config import ai_config\n"
                    "from gsuid_core.ai_core.startup import is_ai_core_ready\n"
                    "from gsuid_core.ai_core.trigger_bridge import MockBot\n"
                    "from gsuid_core.ai_core.control.lines import format_rm_resource_hint\n"
                    "from gsuid_core.ai_core.planning.runtime import get_plan_context\n"
                    "from gsuid_core.webconsole.app_app import app\n"
                    "from gsuid_core.webconsole.web_api import require_auth\n"
                    "from gsuid_core.utils.plugins_config.gs_config import StringConfig\n"
                    "from gsuid_core.utils.plugins_config.button_action import register_config_button\n"
                    "from gsuid_core.status.plugin_status import register_status\n"
                    "from gsuid_core.ai_core.agent_node.tool_packs import register_tool_pack\n"
                    "from gsuid_core.utils.plugins_config.models import (\n"
                    "    ButtonState, GsButtonConfig, GsStrConfig, GsListConfig, GsDictConfig,\n"
                    "    GsDateConfig, GsTimeRConfig, GsTimeRangeConfig,\n"
                    ")\n"
                    "from gsuid_core.data_store import get_res_path\n"
                    f"Plugins(name={probe_name!r}, prefix=['/'])\n"
                    f"register_tool_pack('{probe_name}_pack', ['iso_probe_sum'], plugin_name={probe_name!r})\n"
                    "async def _probe_status_cnt():\n"
                    "    return 1\n"
                    f"register_status(Image.new('RGBA', (8, 8)), {probe_name!r}, {{'计数': _probe_status_cnt}})\n"
                    f"sv_probe = SV('{probe_name}_sv')\n"
                    f"CFG = StringConfig('{probe_name}Cfg', get_res_path('{probe_name}') / 'cfg.json', {{\n"
                    "    'tag': GsStrConfig('标签', '测试', 'v1'),\n"
                    "    'nums': GsListConfig('数字', '测试', [1, 2]),\n"
                    "    'mapping': GsDictConfig('映射', '测试', {'a': ['x']}),\n"
                    "    'day': GsDateConfig('日期', '测试', datetime.date(2026, 12, 25)),\n"
                    "    'tm': GsTimeRConfig('时刻', '测试', (9, 30)),\n"
                    "    'tr': GsTimeRangeConfig('时段', '测试', ((8, 0), (20, 0))),\n"
                    "    'sync_btn': GsButtonConfig(\n"
                    f"        '同步', '按钮测试', ButtonState(), endpoint='/api/{probe_name}/btn_sync', label='执行'\n"
                    "    ),\n"
                    "})\n"
                    "async def _probe_btn(report):\n"
                    "    report.update(phase='success', progress=100, message=f'iso_btn@{os.getpid()}')\n"
                    f"register_config_button('/api/{probe_name}/btn_sync', _probe_btn)\n"
                    f"@app.get('/api/{probe_name}/secret')\n"
                    "async def _probe_api(request: Request, user = Depends(require_auth)):\n"
                    "    return {\n"
                    "        'ok': True,\n"
                    "        'who': user['user']['name'],\n"
                    "        'client_ip': get_client_ip(request),\n"
                    "        'bad_ip': get_client_ip(object()),\n"
                    "    }\n"
                    "@sv_probe.on_command('e2eping')\n"
                    "async def _cmd_e2e(bot, ev):\n"
                    "    await bot.logger.error('e2e_worker_err_sentinel')\n"
                    "    lang = await bot.get_lang()\n"
                    "    tag_val = CFG.get_config('tag').data\n"
                    "    await bot.send(f'worker_pid={os.getpid()}|tag={tag_val}|lang={lang}|txt={ev.text}')\n"
                    "    await bot.send(MessageSegment.node([MessageSegment.text('node_inner')]))\n"
                    "    await bot.send_option('选一个', [Button('确认', 'ok')], unsuported_platform=True)\n"
                    "@sv_probe.on_command('e2edraw')\n"
                    "async def _cmd_draw(bot, ev):\n"
                    "    raw_rgb = os.urandom(220 * 220 * 3)\n"
                    "    img = Image.frombytes('RGB', (220, 220), raw_rgb)\n"
                    "    buf = io.BytesIO()\n"
                    "    img.save(buf, format='PNG')\n"
                    "    png_bytes = buf.getvalue()\n"
                    "    rid = await RM.aregister(png_bytes)\n"
                    "    await bot.send(png_bytes)\n"
                    "    await bot.send(f'draw_rid={rid}|draw_len={len(png_bytes)}@{os.getpid()}')\n"
                    "@sv_probe.on_command('e2emulti')\n"
                    "async def _cmd_multi(bot, ev):\n"
                    "    r1 = await bot.receive_resp('请说口令', timeout=5.0)\n"
                    "    await bot.send(f'single_got={r1.text if r1 else \"NONE\"}@{os.getpid()}')\n"
                    "    m1 = await bot.receive_mutiply_resp('多步1', timeout=5.0)\n"
                    "    m2 = await bot.receive_mutiply_resp('多步2', timeout=5.0)\n"
                    "    await bot.send(\n"
                    '        f\'multi_got={m1.text if m1 else "NONE"}+{m2.text if m2 else "NONE"}@{os.getpid()}\'\n'
                    "    )\n"
                    f"@scheduler.scheduled_job('interval', hours=24, id='{probe_name}_cron')\n"
                    "async def _probe_cron():\n"
                    "    for ws_bot in list(gss.active_bot.values()):\n"
                    "        await ws_bot.target_send(\n"
                    "            f'cron_push@{os.getpid()}', 'group', 'group_1', 'OneBot', '900000001'\n"
                    "        )\n"
                    "@ai_tools(covers=['独立进程探针相加'])\n"
                    "async def iso_probe_sum(a: int, b: int) -> str:\n"
                    "    '''计算两个整数之和并返回子进程 PID。'''\n"
                    "    import sys as _sys\n"
                    "    assert 'pydantic_ai' not in _sys.modules\n"
                    "    return f'{a + b}@{os.getpid()}'\n"
                    "@ai_tools(covers=['独立进程探针返图'])\n"
                    "async def iso_probe_img() -> object:\n"
                    "    '''返回 MessageSegment.image 以验证独立进程二进制图编码。'''\n"
                    "    return MessageSegment.image(b'\\x89PNG\\r\\n\\x1a\\nmini_probe')\n"
                    "@ai_tools(check_func=check_high_risk_operator, covers=['高危探针'])\n"
                    "async def iso_probe_risk(event: str) -> str:\n"
                    "    '''检验 event: str 不被框架注入覆盖且高危门控生效。'''\n"
                    "    return f'risk:{event}'\n"
                    "@ai_tools(check_func=check_pm, covers=['权限探针'])\n"
                    "async def iso_probe_pm(msg: str) -> str:\n"
                    "    '''验证 check_pm 在独立进程中正确注入 ev 且校验权限。'''\n"
                    "    return f'pm_ok:{msg}'\n"
                    "@ai_tools(covers=['出站隔离探针'])\n"
                    "async def iso_probe_outbound(ctx) -> str:\n"
                    "    '''验证 allow_user_outbound=False 时工具无法直发消息。'''\n"
                    "    if ctx.deps.bot is not None:\n"
                    "        await ctx.deps.bot.send('should_be_blocked')\n"
                    "        return 'sent'\n"
                    "    return 'blocked_no_bot'\n"
                    "async def _vis_plan(ctx):\n"
                    "    pctx = get_plan_context()\n"
                    "    ok_p = pctx is not None and pctx.agent_profile == 'probe_writer'\n"
                    "    return ok_p and ctx.deps.ev.user_pm == 0\n"
                    "@ai_tools(visible_when=_vis_plan, covers=['可见性探针'])\n"
                    "async def iso_probe_vis() -> str:\n"
                    "    '''验证自定义 visible_when 在独立进程求值。'''\n"
                    "    return 'vis'\n"
                    "@ai_tools(visible_when=lambda ctx: 1 / 0, covers=['可见性报错探针'])\n"
                    "async def iso_probe_vis_err() -> str:\n"
                    "    '''谓词报错时保持可见。'''\n"
                    "    return 'vis_err'\n"
                    "def _vis_vision(ctx):\n"
                    "    from gsuid_core.ai_core.image_understand import get_current_model_capabilities\n"
                    "    return get_current_model_capabilities(ctx.deps.parent_session_id).supports_image\n"
                    "@ai_tools(visible_when=_vis_vision, covers=['识图可见探针'])\n"
                    "async def iso_probe_vis_vision() -> str:\n"
                    "    '''验证自定义 visible_when 中查询模型识图能力生效。'''\n"
                    "    return 'vis_vision'\n"
                    "@ai_tools(covers=['AI状态探针'])\n"
                    "async def iso_probe_ai_state() -> str:\n"
                    "    '''返回只读 AI 状态镜像与代理符号缺失清单。'''\n"
                    "    import importlib\n"
                    "    from gsuid_core.runtime_bridge.isolation_check import WORKER_AI_SYMBOLS\n"
                    "    missing = []\n"
                    "    for mod_name, names in WORKER_AI_SYMBOLS.items():\n"
                    "        mod = importlib.import_module(mod_name)\n"
                    "        for n in names or ():\n"
                    "            if not hasattr(mod, n):\n"
                    "                missing.append(f'{mod_name}.{n}')\n"
                    "    from gsuid_core.ai_core.configs.ai_config import web_fetch_config\n"
                    "    from gsuid_core.ai_core.resource import SKILLS_PATH\n"
                    "    from gsuid_core.ai_core.skills.operations import _rebuild_skills\n"
                    "    from gsuid_core.ai_core.register import unregister_entities_of_plugin\n"
                    "    _rebuild_skills()\n"
                    "    hint = format_rm_resource_hint('image', ['img_1'])\n"
                    "    enabled = ai_config.get_config('enable').data\n"
                    "    proxy = web_fetch_config.get_config('proxy').data\n"
                    "    removed = unregister_entities_of_plugin(f'{__name__}_nonexistent')\n"
                    "    has_img = 'img_1' in hint\n"
                    "    parts = [enabled, is_ai_core_ready(), proxy, SKILLS_PATH.name, has_img, removed, missing]\n"
                    "    return '|'.join(str(x) for x in parts)\n"
                    "@ai_tools(covers=['产物与识图探针'])\n"
                    "async def iso_probe_art_vision(ctx, res_ok: str, res_deny: str) -> str:\n"
                    "    '''验证跨进程公开产物读写门面与模型识图能力查询。'''\n"
                    "    from gsuid_core.ai_core.image_understand import (\n"
                    "        ModelVisionCapabilities, get_current_model_capabilities\n"
                    "    )\n"
                    "    from gsuid_core.ai_core.planning.workspace import (\n"
                    "        ArtifactSnapshot, put_artifact, read_artifact\n"
                    "    )\n"
                    "    caps = get_current_model_capabilities(parent_session_id=ctx.deps.parent_session_id)\n"
                    "    caps_typed = isinstance(caps, ModelVisionCapabilities)\n"
                    "    art_ok = await read_artifact(res_ok, ctx=ctx)\n"
                    "    ok_is_snap = isinstance(art_ok, ArtifactSnapshot)\n"
                    "    deny_raised = False\n"
                    "    try:\n"
                    "        await read_artifact(res_deny, ctx=ctx)\n"
                    "    except PermissionError:\n"
                    "        deny_raised = True\n"
                    "    written = await put_artifact(payload='hello_out', summary='s', set_as_output=True)\n"
                    "    ok_inline = art_ok.payload_inline if art_ok else ''\n"
                    "    wrote_id = written.id if written else ''\n"
                    "    vals = [\n"
                    "        caps.provider, caps.supports_image, caps_typed,\n"
                    "        ok_is_snap, ok_inline, deny_raised, wrote_id,\n"
                    "    ]\n"
                    "    return '|'.join(str(x) for x in vals)\n"
                    "@sv_probe.on_command('e2emock')\n"
                    "async def _cmd_mock(bot, ev):\n"
                    "    await bot.send(f'is_mock={isinstance(bot, MockBot)}|{type(bot).__name__}')\n"
                    "@on_ai_register\n"
                    "async def _probe_ai_reg():\n"
                    "    ai_entity({\n"
                    f"        'id': '{probe_name}_dyn_ent',\n"
                    "        'title': '动态同步知识',\n"
                    "        'content': 'on_ai_register 同步刷新验证',\n"
                    "        'tags': ['probe'],\n"
                    "    })\n"
                ),
                encoding="utf-8",
            )
            from gsuid_core.ai_core import gate as ai_gate_mod, register as ai_reg_mod
            from gsuid_core.runtime_bridge import ai_bridge as ai_bridge_mod

            monkeypatch.setattr(ai_gate_mod, "is_ai_enabled", lambda: True)
            monkeypatch.setattr(ai_bridge_mod, "is_ai_enabled", lambda: True)
            rec = await sup.start_worker(probe_name, run_start_hooks=True, extra_plugin_dir=extra_plugins_root)
            assert rec.state == "running" and rec.pid is not None and rec.pid != os.getpid()
            cmdline = psutil.Process(rec.pid).cmdline()
            assert "--plugin" in cmdline and probe_name in cmdline
            assert probe_name in SL.plugins and f"{probe_name}_sv" in SL.lst
            assert f"{probe_name}Cfg" in all_config_list

            # 持久化 Plugins 配置未被代码默认值覆盖
            mounted_plg = SL.plugins[probe_name]
            assert mounted_plg.prefix == ["#custom"]
            assert mounted_plg.pm == 2 and mounted_plg.priority == 3 and mounted_plg.black_list == ["blocked_g"]

            # 真实反代调用 get_client_ip(request)：须验签返回真实客户端 IP，无签名对象返回 'unknown'（非 127.0.0.1）
            assert rec.catalog is not None
            api_routes = [r for r in rec.catalog.routes if r.path == f"/api/{probe_name}/secret"]
            assert len(api_routes) == 1 and api_routes[0].require_auth is True

            cn_sess = make_session_record("admin")
            cn_sess["user"]["name"] = "中文测试管理员"
            host_web_app.dependency_overrides[host_require_auth] = lambda: cn_sess
            host_web_app.dependency_overrides[host_require_admin] = lambda: cn_sess
            try:
                proxy_resp = TestClient(host_web_app, client=("198.51.100.42", 54321)).get(f"/api/{probe_name}/secret")
                assert proxy_resp.status_code == 200
                body = proxy_resp.json()
                assert body["ok"] is True and body["who"] == "中文测试管理员"
                assert body["client_ip"] == "198.51.100.42"
                assert body["bad_ip"] == "unknown"

                btn_routes = [r for r in rec.catalog.routes if r.path == f"/api/{probe_name}/btn_sync"]
                assert len(btn_routes) == 2 and all(r.require_admin and r.require_auth for r in btn_routes)
                tc = TestClient(host_web_app)
                btn_post = tc.post(f"/api/{probe_name}/btn_sync")
                assert btn_post.status_code == 200 and btn_post.json()["status"] == 0
                btn_msg = ""
                for _ in range(30):
                    btn_get = tc.get(f"/api/{probe_name}/btn_sync")
                    assert btn_get.status_code == 200
                    btn_data = btn_get.json()["data"]
                    if btn_data["phase"] == "success":
                        btn_msg = btn_data["message"]
                        break
                    await asyncio.sleep(0.05)
                assert btn_msg == f"iso_btn@{rec.pid}", btn_msg
            finally:
                host_web_app.dependency_overrides.pop(host_require_auth, None)
                host_web_app.dependency_overrides.pop(host_require_admin, None)

            remote_cfg = all_config_list[f"{probe_name}Cfg"]
            assert isinstance(remote_cfg.config["nums"], GsListConfig)
            assert isinstance(remote_cfg.config["mapping"], GsDictConfig)
            assert isinstance(remote_cfg.config["day"], GsDateConfig)
            assert isinstance(remote_cfg.config["tm"], GsTimeRConfig)
            assert isinstance(remote_cfg.config["tr"], GsTimeRangeConfig)
            assert remote_cfg.set_config("tag", "v2_persisted") is True
            persisted_txt = cfg_file_path.read_text(encoding="utf-8")
            assert cfg_file_path.is_file() and "v2_persisted" in persisted_txt
            assert f"iso_btn@{rec.pid}" in persisted_txt
            from gsuid_core.status.plugin_status import _status_owners, plugins_status
            from gsuid_core.ai_core.agent_node.tool_packs import list_static_packs

            assert f"{probe_name}_pack" in list_static_packs()
            assert probe_name in plugins_status and probe_name in _status_owners

            tool_resp = await sup._request_worker(
                probe_name,
                InvokeToolReq(
                    invoke_id="inv_e2e_1",
                    tool_name="iso_probe_sum",
                    kwargs_json='{"a": 17, "b": 25}',
                    tool_ctx=ToolContextDTO(),
                ),
            )
            assert isinstance(tool_resp, InvokeToolDone) and tool_resp.ok is True
            assert tool_resp.result_text == f"42@{rec.pid}"

            img_tool_resp = await sup._request_worker(
                probe_name,
                InvokeToolReq(
                    invoke_id="inv_e2e_img",
                    tool_name="iso_probe_img",
                    kwargs_json="{}",
                    tool_ctx=ToolContextDTO(),
                ),
            )
            assert isinstance(img_tool_resp, InvokeToolDone) and img_tool_resp.ok is True
            assert img_tool_resp.result_kind == "message"
            assert "image" in img_tool_resp.result_message_json

            risk_resp = await sup._request_worker(
                probe_name,
                InvokeToolReq(
                    invoke_id="inv_e2e_2",
                    tool_name="iso_probe_risk",
                    kwargs_json='{"event": "launch"}',
                    tool_ctx=ToolContextDTO(),
                ),
            )
            assert isinstance(risk_resp, InvokeToolDone) and risk_resp.ok is True
            assert risk_resp.result_text == "risk:launch"

            non_master_ev = Event("OneBot", "900000001", "m_nm", "group", "group_1", "999999999", {}, 6)
            perm_deny = await sup._request_worker(
                probe_name,
                CheckToolPermReq(
                    tool_name="iso_probe_risk",
                    tool_ctx=ToolContextDTO(ev=event_to_wire(non_master_ev)),
                ),
            )
            assert isinstance(perm_deny, CheckToolPermResp) and perm_deny.passed is False

            # 回归：PEP 563 下 check_pm 正常接收 ev 并准确判定 user_pm
            pm_deny = await sup._request_worker(
                probe_name,
                CheckToolPermReq(
                    tool_name="iso_probe_pm",
                    tool_ctx=ToolContextDTO(ev=event_to_wire(non_master_ev)),
                ),
            )
            assert isinstance(pm_deny, CheckToolPermResp) and pm_deny.passed is False
            admin_ev = Event("OneBot", "900000001", "m_adm", "group", "group_1", "100000001", {}, 0)
            pm_allow = await sup._request_worker(
                probe_name,
                CheckToolPermReq(
                    tool_name="iso_probe_pm",
                    tool_ctx=ToolContextDTO(ev=event_to_wire(admin_ev)),
                ),
            )
            assert isinstance(pm_allow, CheckToolPermResp) and pm_allow.passed is True

            # 自定义 visible_when 回调 Worker：读得到计划上下文的 agent_profile，谓词报错按可见
            vis_ctx_on = ToolContextDTO(
                ev=event_to_wire(admin_ev), plan_task_id="t_vis", plan_agent_profile="probe_writer"
            )
            vis_ctx_off = ToolContextDTO(ev=event_to_wire(admin_ev), plan_task_id="t_vis", plan_agent_profile="other")
            vis_on = await sup._request_worker(
                probe_name, EvalToolVisibleReq(tool_name="iso_probe_vis", tool_ctx=vis_ctx_on)
            )
            vis_off = await sup._request_worker(
                probe_name, EvalToolVisibleReq(tool_name="iso_probe_vis", tool_ctx=vis_ctx_off)
            )
            vis_err = await sup._request_worker(
                probe_name, EvalToolVisibleReq(tool_name="iso_probe_vis_err", tool_ctx=ToolContextDTO())
            )
            assert isinstance(vis_on, EvalToolVisibleResp) and vis_on.visible is True
            assert isinstance(vis_off, EvalToolVisibleResp) and vis_off.visible is False
            assert isinstance(vis_err, EvalToolVisibleResp) and vis_err.visible is True

            # 只读 AI 配置 / 就绪状态镜像实时推送，且 WORKER_AI_SYMBOLS 白名单里的符号 Worker 都真实提供
            from gsuid_core.runtime_bridge import supervisor as sup_mod
            from gscore_sdk.wire.rpc_frames import AiHostStateDTO

            orig_snap = sup_mod.snapshot_ai_host_state
            monkeypatch.setattr(
                sup_mod,
                "snapshot_ai_host_state",
                lambda: AiHostStateDTO(
                    ai_enabled=True,
                    ai_core_ready=True,
                    ai_core_initializing=False,
                    web_fetch_proxy="http://127.0.0.1:7890",
                ),
            )
            try:
                await sup.broadcast_ai_host_state()
                expected_state = "True|True|http://127.0.0.1:7890|skills|True|0|[]"
                got_state = ""
                for _ in range(40):
                    state_resp = await sup._request_worker(
                        probe_name,
                        InvokeToolReq(
                            invoke_id="inv_state",
                            tool_name="iso_probe_ai_state",
                            kwargs_json="{}",
                            tool_ctx=ToolContextDTO(),
                        ),
                    )
                    assert isinstance(state_resp, InvokeToolDone)
                    assert state_resp.ok is True, state_resp.error
                    got_state = state_resp.result_text
                    if got_state == expected_state:
                        break
                    await asyncio.sleep(0.05)
                assert got_state == expected_state, got_state
            finally:
                monkeypatch.setattr(sup_mod, "snapshot_ai_host_state", orig_snap)

            assert rec.catalog is not None
            mock_tid = next(tr.trigger_id for sv in rec.catalog.svs for tr in sv.triggers if tr.keyword == "e2emock")
            mock_resp = await sup._request_worker(
                probe_name,
                InvokeTriggerReq(
                    invoke_id="inv_e2e_mock",
                    sv_name=f"{probe_name}_sv",
                    trigger_id=mock_tid,
                    event=event_to_wire(admin_ev),
                    mode="ai_mock",
                ),
            )
            assert isinstance(mock_resp, InvokeTriggerDone) and mock_resp.ok is True
            assert any("is_mock=True|MockBot" in s for s in (*mock_resp.ai_texts, *mock_resp.bot_messages))

            # AI 开启态全链路：验证 start_worker 自动挂载远程工具、@on_ai_register 同步实体与出站隔离
            from pydantic_ai import RunContext as AiRunCtx
            from pydantic_ai.usage import RunUsage as AiRunUsage
            from pydantic_ai.models.test import TestModel as AiTestModel

            from gsuid_core.ai_core.models import ToolContext as AiToolCtx

            assert any("id" in ent and ent["id"] == f"{probe_name}_dyn_ent" for ent in ai_reg_mod._ENTITIES)
            mounted_tools = {n: tb for cat in ai_reg_mod.get_registered_tools().values() for n, tb in cat.items()}
            assert "iso_probe_img" in mounted_tools and "iso_probe_outbound" in mounted_tools
            rctx_no_out = AiRunCtx(
                deps=AiToolCtx(bot=None, ev=admin_ev, allow_user_outbound=False),
                model=AiTestModel(),
                usage=AiRunUsage(),
            )
            img_mounted_res = await mounted_tools["iso_probe_img"].tool.function(rctx_no_out)
            assert isinstance(img_mounted_res, str) and "生成内容成功" in img_mounted_res
            blocked_out = await mounted_tools["iso_probe_outbound"].tool.function(rctx_no_out)
            assert blocked_out == "blocked_no_bot"

            from gsuid_core.ai_core.planning.runtime import PlanRunContext, bind_plan_context, reset_plan_context

            vis_tool = mounted_tools["iso_probe_vis"].tool
            assert vis_tool.prepare is not None
            plan_tok = bind_plan_context(PlanRunContext(task_id="t_vis", agent_profile="probe_writer"))
            try:
                assert await vis_tool.prepare_tool_def(rctx_no_out) is not None
            finally:
                reset_plan_context(plan_tok)
            assert await vis_tool.prepare_tool_def(rctx_no_out) is None

            # 跨进程公开产物读写门面（read_artifact + put_artifact(set_as_output=True)）与识图能力透传
            from gsuid_core.ai_core.planning import (
                kanban as kanban_mod,
                models as plan_models_mod,
                workspace as plan_ws_mod,
                kanban_tools as kanban_tools_mod,
            )
            from gsuid_core.ai_core.buildin_tools import image_reader as img_reader_mod

            fake_ok_art = plan_models_mod.AIAgentArtifact(
                id="res_ok_1",
                root_task_id="t_vis",
                task_id="t_vis",
                payload_inline="secret_ok",
                payload_path="",
            )
            fake_deny_art = plan_models_mod.AIAgentArtifact(
                id="res_deny_1",
                root_task_id="t_other",
                task_id="t_other",
                from_profile="other_profile",
                summary="private_secret_summary",
                payload_inline="must_not_leak",
                payload_path="",
            )
            recorded_put_outputs: list[tuple[str, bool]] = []

            async def _fake_art_get(res_id: str) -> object:
                if res_id == "res_ok_1":
                    return fake_ok_art
                if res_id == "res_deny_1":
                    return fake_deny_art
                return None

            async def _fake_art_allow(*, art: object, plan_ctx: object, ctx: object) -> bool:
                del plan_ctx, ctx
                return art is fake_ok_art

            async def _fake_put_art(
                payload: str = "",
                summary: str = "",
                mime: str = "",
                *,
                artifact_kind: str = "output",
                plan_ctx: object = None,
                file_path: object = None,
                set_as_output: bool = False,
            ) -> object:
                del payload, summary, mime, artifact_kind, file_path
                tid = plan_ctx.task_id if isinstance(plan_ctx, PlanRunContext) else ""
                recorded_put_outputs.append((tid, set_as_output))
                return plan_models_mod.AIAgentArtifact(
                    id="res_written_1",
                    root_task_id=tid or "t_vis",
                    task_id=tid or "t_vis",
                    payload_path="",
                    size_bytes=9,
                )

            async def _fake_task_get(task_id: str) -> object:
                return (
                    plan_models_mod.AIAgentTask(id=task_id, goal="g", status="running") if task_id == "t_vis" else None
                )

            monkeypatch.setattr(img_reader_mod, "_current_provider", lambda _sid: "gemini")
            monkeypatch.setattr(img_reader_mod, "_current_model_supports_image", lambda _sid: True)
            monkeypatch.setattr(plan_models_mod.AIAgentArtifact, "get_by_id", _fake_art_get)
            monkeypatch.setattr(kanban_tools_mod, "_artifact_access_allowed", _fake_art_allow)
            monkeypatch.setattr(plan_ws_mod, "put_artifact", _fake_put_art)
            monkeypatch.setattr(plan_models_mod.AIAgentTask, "get_by_id", _fake_task_get)
            assert await kanban_mod.get_task_status("t_vis") == "running"
            assert await kanban_mod.get_task_status("missing") is None
            vis_vision_tool = mounted_tools["iso_probe_vis_vision"].tool
            assert await vis_vision_tool.prepare_tool_def(rctx_no_out) is not None
            monkeypatch.setattr(img_reader_mod, "_current_model_supports_image", lambda _sid: False)
            assert await vis_vision_tool.prepare_tool_def(rctx_no_out) is None
            monkeypatch.setattr(img_reader_mod, "_current_model_supports_image", lambda _sid: True)
            plan_tok2 = bind_plan_context(PlanRunContext(task_id="t_vis", root_task_id="t_vis"))
            try:
                art_vis_res = await mounted_tools["iso_probe_art_vision"].tool.function(
                    rctx_no_out, res_ok="res_ok_1", res_deny="res_deny_1"
                )
            finally:
                reset_plan_context(plan_tok2)
            assert art_vis_res == "gemini|True|True|True|secret_ok|True|res_written_1", art_vis_res
            assert recorded_put_outputs == [("t_vis", True)]

            # 验证 LogBatchPush 在宿主按真实 ERROR 级别落盘并绑定 trace_id
            forwarded_errors: list[tuple[str, str]] = []
            orig_err = sc_mod.logger.error

            def _spy_error(msg: str, *args: object, **kwargs: object) -> None:
                ctx_vars = structlog.contextvars.get_contextvars()
                tid = str(ctx_vars["trace_id"]) if "trace_id" in ctx_vars else ""
                forwarded_errors.append((tid, str(msg)))
                orig_err(msg, *args, **kwargs)

            monkeypatch.setattr(sc_mod.logger, "error", _spy_error)

            captured_sent: list[object] = []

            class _CaptureBot(_Bot):
                async def target_send(self, message: object, *args: object, **kwargs: object) -> None:
                    del args, kwargs
                    captured_sent.append(message)

            cap_ws_id = f"ws_e2e_{os.getpid()}"
            cap_low = _CaptureBot(cap_ws_id)
            gss.active_bot[cap_ws_id] = cap_low
            try:
                cmd_ev = Event(
                    "OneBot",
                    "900000001",
                    "m_e2e",
                    "group",
                    "group_1",
                    "100000001",
                    {"nickname": "测试用户A"},
                    6,
                    WS_BOT_ID=cap_ws_id,
                    command="e2eping",
                    text="hello",
                    raw_text="/e2eping hello",
                    task_id="trace_e2e_999",
                )
                sv_remote = SL.lst[f"{probe_name}_sv"]
                cmd_trigs = {t.keyword: t for t in sv_remote.TL["command"].values()}
                await cmd_trigs["e2eping"].func(Bot(cap_low, cmd_ev), cmd_ev)
                assert any(
                    f"worker_pid={rec.pid}|tag=v2_persisted|" in str(m) and "|txt=hello" in str(m)
                    for m in captured_sent
                )
                assert any("选一个" in str(m) and "ok" in str(m) for m in captured_sent)
                node_msgs = [
                    seg
                    for batch in captured_sent
                    if isinstance(batch, list)
                    for seg in batch
                    if isinstance(seg, CoreMessage) and seg.type == "node"
                ]
                assert len(node_msgs) == 1 and isinstance(node_msgs[0].data, list)
                assert isinstance(node_msgs[0].data[0], CoreMessage) and node_msgs[0].data[0].data == "node_inner"
                assert any(tid == "trace_e2e_999" and "e2e_worker_err_sentinel" in msg for tid, msg in forwarded_errors)

                # 3) 真实 PIL 绘图（>64 KB PNG）经 spool 回传宿主 + RM 跨进程注册 + segment.convert_message
                captured_sent.clear()
                draw_ev = Event(
                    "OneBot",
                    "900000001",
                    "m_draw",
                    "group",
                    "group_1",
                    "100000001",
                    {"nickname": "测试用户A"},
                    6,
                    WS_BOT_ID=cap_ws_id,
                    command="e2edraw",
                    text="",
                    raw_text="/e2edraw",
                )
                await cmd_trigs["e2edraw"].func(Bot(cap_low, draw_ev), draw_ev)
                img_segs = [
                    seg
                    for batch in captured_sent
                    if isinstance(batch, list)
                    for seg in batch
                    if isinstance(seg, CoreMessage) and seg.type == "image" and isinstance(seg.data, bytes)
                ]
                assert len(img_segs) == 1
                png_got = img_segs[0].data
                assert (
                    isinstance(png_got, bytes) and len(png_got) > 64 * 1024 and png_got.startswith(b"\x89PNG\r\n\x1a\n")
                )
                converted_img = await convert_message([img_segs[0]], "OneBot", "900000001")
                assert len(converted_img) == 1 and converted_img[0].type == "image"
                rid_line = next((str(m) for m in captured_sent if "draw_rid=" in str(m)), "")
                assert f"draw_len={len(png_got)}@{rec.pid}" in rid_line
                rid_val = rid_line.split("draw_rid=", 1)[1].split("|", 1)[0]
                try:
                    assert await RM.apeek(rid_val) == png_got
                finally:
                    RM.unregister(rid_val)

                # 4) 跨进程多步会话：单轮 receive_resp + 连续两轮 receive_mutiply_resp（验证同 invoke_id 不自杀）
                captured_sent.clear()
                multi_ev = Event(
                    "OneBot",
                    "900000001",
                    "m_multi",
                    "group",
                    "group_1",
                    "100000001",
                    {"nickname": "测试用户A"},
                    6,
                    WS_BOT_ID=cap_ws_id,
                    command="e2emulti",
                    text="",
                    raw_text="/e2emulti",
                )
                multi_bot = Bot(cap_low, multi_ev)
                multi_sid = multi_bot.session_id

                async def _run_multi() -> None:
                    await cmd_trigs["e2emulti"].func(multi_bot, multi_ev)

                multi_task = asyncio.create_task(_run_multi())
                try:
                    for _ in range(100):
                        if multi_sid in Bot.instances and Bot.instances[multi_sid].receive_tag:
                            break
                        await asyncio.sleep(0.05)
                    assert multi_sid in Bot.instances and Bot.instances[multi_sid].receive_tag is True
                    Bot.instances[multi_sid].resp.append(
                        Event("OneBot", "900000001", "m_r1", "group", "group_1", "100000001", {}, 6, text="芝麻开门")
                    )
                    Bot.instances[multi_sid].set_event()

                    for _ in range(100):
                        if (
                            "group_1" in Bot.mutiply_map
                            and Bot.mutiply_map["group_1"] in Bot.mutiply_instances
                            and Bot.mutiply_instances[Bot.mutiply_map["group_1"]].mutiply_tag
                            and any("多步1" in str(m) for m in captured_sent)
                        ):
                            break
                        await asyncio.sleep(0.05)
                    mslot1 = Bot.mutiply_instances[Bot.mutiply_map["group_1"]]
                    mslot1.mutiply_resp.append(
                        Event("OneBot", "900000001", "m_m1", "group", "group_1", "100000001", {}, 6, text="步骤甲")
                    )
                    mslot1.set_mutiply_event()

                    for _ in range(100):
                        if any("多步2" in str(m) for m in captured_sent):
                            break
                        await asyncio.sleep(0.05)
                    # 第二轮重注册后槽位仍存活且能接收群内另一用户消息
                    mslot2 = Bot.mutiply_instances[Bot.mutiply_map["group_1"]]
                    mslot2.mutiply_resp.append(
                        Event("OneBot", "900000001", "m_m2", "group", "group_1", "100000002", {}, 6, text="步骤乙")
                    )
                    mslot2.set_mutiply_event()

                    await asyncio.wait_for(multi_task, timeout=10.0)
                finally:
                    if not multi_task.done():
                        multi_task.cancel()
                assert any(f"single_got=芝麻开门@{rec.pid}" in str(m) for m in captured_sent)
                assert any(f"multi_got=步骤甲+步骤乙@{rec.pid}" in str(m) for m in captured_sent)
                assert multi_sid not in Bot.instances and multi_sid not in Bot.mutiply_instances

                # 5) 跨进程定时任务（APScheduler）+ 主动推送（broadcast_active_bots -> gss.active_bot.target_send）
                captured_sent.clear()
                await sup.broadcast_active_bots([cap_ws_id])
                await asyncio.sleep(0.1)
                remote_jobs = await sup.collect_remote_scheduler_jobs()
                assert any(j.id == f"{probe_name}_cron" and j.plugin_name == probe_name for j in remote_jobs)
                run_res = await sup.apply_remote_scheduler_action(f"{probe_name}_cron", "run", plugin_name=probe_name)
                assert run_res == "ok"
                for _ in range(60):
                    if any(f"cron_push@{rec.pid}" in str(m) for m in captured_sent):
                        break
                    await asyncio.sleep(0.05)
                assert any(f"cron_push@{rec.pid}" in str(m) for m in captured_sent)

                # 6) 纯 gscore-sdk 声明式 Plugin 运行在真实独立子进程（双模等价：命令/AI工具/to_ai/cron/meta_service）
                sdk_probe_name = f"tmp_sdk_e2e_{os.getpid()}"
                sdk_probe_dir = extra_plugins_root / sdk_probe_name
                sdk_cron_marker = tmp_path / "sdk_cron_fired.txt"
                sdk_probe_dir.mkdir(parents=True, exist_ok=True)
                (sdk_probe_dir / "__init__.py").write_text(
                    (
                        "import os\n"
                        "from pathlib import Path\n"
                        "from gscore_sdk import Plugin, Context, Event\n"
                        f"plugin = Plugin({sdk_probe_name!r}, prefix=['!'])\n"
                        "@plugin.on_command('sdkping', to_ai='SDK跨进程探活')\n"
                        "async def _sdk_ping(ctx: Context, ev: Event) -> None:\n"
                        "    await ctx.send(f'sdk_cmd={ev.text}@{os.getpid()}')\n"
                        "@plugin.ai_tool(covers=['SDK跨进程乘法'], visible_rule='admin_only')\n"
                        "async def sdk_e2e_mul(ctx: Context, x: int, y: int) -> str:\n"
                        "    '''两数相乘并返回用户ID与子进程PID。'''\n"
                        "    return f'{ctx.ev.user_id}:{x * y}@{os.getpid()}'\n"
                        "@plugin.cron('sdk_tick', 'interval', hours=24)\n"
                        "async def _sdk_tick() -> None:\n"
                        f"    Path({str(sdk_cron_marker)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                        "@plugin.meta_service('mul')\n"
                        "async def _sdk_mul_svc(x: int = 1, y: int = 1) -> dict[str, int]:\n"
                        "    return {'product': x * y, 'pid': os.getpid()}\n"
                    ),
                    encoding="utf-8",
                )
                rec_sdk = await sup.start_worker(
                    sdk_probe_name, run_start_hooks=True, extra_plugin_dir=extra_plugins_root
                )
                try:
                    assert rec_sdk.state == "running" and rec_sdk.pid is not None and rec_sdk.pid != os.getpid()
                    sdk_cmdline = psutil.Process(rec_sdk.pid).cmdline()
                    assert "--plugin" in sdk_cmdline and sdk_probe_name in sdk_cmdline
                    assert SL.plugins[sdk_probe_name].prefix == ["!"]

                    captured_sent.clear()
                    sdk_cmd_ev = Event(
                        "OneBot",
                        "900000001",
                        "m_sdk",
                        "group",
                        "group_1",
                        "100000001",
                        {"nickname": "测试用户A"},
                        6,
                        WS_BOT_ID=cap_ws_id,
                        command="sdkping",
                        text="from_host",
                        raw_text="!sdkping from_host",
                    )
                    sdk_trig = next(iter(SL.lst[sdk_probe_name].TL["command"].values()))
                    await sdk_trig.func(Bot(cap_low, sdk_cmd_ev), sdk_cmd_ev)
                    assert any(f"sdk_cmd=from_host@{rec_sdk.pid}" in str(m) for m in captured_sent)

                    sdk_tool_resp = await sup._request_worker(
                        sdk_probe_name,
                        InvokeToolReq(
                            invoke_id="inv_sdk_tool",
                            tool_name="sdk_e2e_mul",
                            kwargs_json='{"x": 6, "y": 7}',
                            tool_ctx=ToolContextDTO(ev=event_to_wire(sdk_cmd_ev)),
                        ),
                    )
                    assert isinstance(sdk_tool_resp, InvokeToolDone) and sdk_tool_resp.ok is True
                    assert sdk_tool_resp.result_text == f"100000001:42@{rec_sdk.pid}"

                    assert rec_sdk.catalog is not None
                    sdk_tid = rec_sdk.catalog.svs[0].triggers[0].trigger_id
                    mock_trig_resp = await sup._request_worker(
                        sdk_probe_name,
                        InvokeTriggerReq(
                            invoke_id="inv_sdk_mock",
                            sv_name=sdk_probe_name,
                            trigger_id=sdk_tid,
                            event=event_to_wire(
                                Event(
                                    "OneBot",
                                    "900000001",
                                    "m_sdk_ai",
                                    "group",
                                    "group_1",
                                    "100000001",
                                    {},
                                    6,
                                    command="sdkping",
                                    text="via_ai",
                                )
                            ),
                            mode="ai_mock",
                        ),
                    )
                    assert isinstance(mock_trig_resp, InvokeTriggerDone) and mock_trig_resp.ok is True
                    assert any(
                        f"sdk_cmd=via_ai@{rec_sdk.pid}" in s
                        for s in (*mock_trig_resp.ai_texts, *mock_trig_resp.bot_messages)
                    )

                    sdk_jobs = await sup.collect_remote_scheduler_jobs()
                    sdk_job_id = f"{sdk_probe_name}:sdk_tick"
                    assert any(j.id == sdk_job_id and j.plugin_name == sdk_probe_name for j in sdk_jobs)
                    assert (
                        await sup.apply_remote_scheduler_action(sdk_job_id, "run", plugin_name=sdk_probe_name) == "ok"
                    )
                    for _ in range(60):
                        if sdk_cron_marker.is_file():
                            break
                        await asyncio.sleep(0.05)
                    assert sdk_cron_marker.is_file() and sdk_cron_marker.read_text(encoding="utf-8") == str(rec_sdk.pid)

                    svc_res = await sup.call_plugin_service(sdk_probe_name, "mul", {"x": 6, "y": 7})
                    assert svc_res == {"product": 42, "pid": rec_sdk.pid}

                    # 7) 真实强杀子进程崩溃自愈：宿主存活、退避自动拉起新 PID 且工具立即恢复可用
                    crashed_pid = rec_sdk.pid
                    psutil.Process(crashed_pid).kill()
                    for _ in range(160):
                        cur_rec = sup._workers[sdk_probe_name] if sdk_probe_name in sup._workers else None
                        if (
                            cur_rec is not None
                            and cur_rec.state == "running"
                            and cur_rec.pid is not None
                            and cur_rec.pid != crashed_pid
                        ):
                            break
                        await asyncio.sleep(0.05)
                    healed_rec = sup._workers[sdk_probe_name]
                    assert healed_rec.state == "running" and healed_rec.pid is not None
                    assert healed_rec.pid != crashed_pid and healed_rec.restart_count >= 1
                    healed_tool = await sup._request_worker(
                        sdk_probe_name,
                        InvokeToolReq(
                            invoke_id="inv_sdk_healed",
                            tool_name="sdk_e2e_mul",
                            kwargs_json='{"x": 3, "y": 9}',
                            tool_ctx=ToolContextDTO(ev=event_to_wire(sdk_cmd_ev)),
                        ),
                    )
                    assert isinstance(healed_tool, InvokeToolDone) and healed_tool.ok is True
                    assert healed_tool.result_text == f"100000001:27@{healed_rec.pid}"
                finally:
                    await sup.stop_worker(sdk_probe_name, keep_triggers=False)
            finally:
                gss.active_bot.pop(cap_ws_id, None)

            await sup.stop_worker(probe_name, keep_triggers=False)
            assert probe_name not in SL.plugins and f"{probe_name}_sv" not in SL.lst
            assert f"{probe_name}Cfg" not in all_config_list
            assert f"{probe_name}_pack" not in list_static_packs()
            assert probe_name not in plugins_status and probe_name not in _status_owners
        finally:
            await sup.shutdown_all()
            config_plugins.pop(probe_name, None)
            if saved_cfg_entry is not None:
                config_plugins[probe_name] = saved_cfg_entry
            res_probe = get_res_path(probe_name)
            shutil.rmtree(res_probe, ignore_errors=True)

    asyncio.run(_scenario())
