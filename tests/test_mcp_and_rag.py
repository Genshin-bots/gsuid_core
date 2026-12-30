"""MCP 运行时、RAG 文本切分与认知枢纽测试。"""

from __future__ import annotations

import re
import sys
import json
import time
import shutil
import asyncio
import inspect
from pathlib import Path
from dataclasses import dataclass

import pytest
from fastmcp.client.transports import StdioTransport

from tests._support import isolated_sqlite_db
from gsuid_core.ai_core.rag.chunking import (
    EMBED_CHAR_BUDGET,
    chunk_body,
    split_text,
    chunker_stamp,
    document_bodies,
    pieces_for_embed,
    chunk_method_hash,
    embed_char_budget,
    logical_chunk_ids,
    should_skip_rebuild,
)


def test_rag_chunking_and_rebuild_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    import gsuid_core.ai_core.rag.base as rag_base

    decimal = chunk_body("版本是 3.14。下一句很短。", room=12)
    assert len(decimal) == 2 and "3.14" in decimal[0]
    headed = chunk_body("## 小节\n" + ("甲" * 300), room=80, overlap=10)
    assert len(headed) > 1 and all(piece.startswith("## 小节") and len(piece) <= 80 for piece in headed)
    sentence = "一二三四五六七八九十。"
    assert chunk_body(sentence * 2, room=16, overlap=10) == [sentence, sentence]
    fence = "```\nKEEP\n```"
    assert fence in chunk_body(("甲" * 40) + "\n\n" + fence + "\n\n" + ("乙" * 40), room=50)
    assert chunk_body("   ", room=40) == [] and split_text("") == []

    pieces = pieces_for_embed("甲" * 2000, title="标" * 40, tags=["标签"], max_tokens=512)
    assert len(pieces) > 1 and all(len(p.embed_text) <= EMBED_CHAR_BUDGET for p in pieces)
    huge_title = pieces_for_embed("正文", title="题" * 2000, max_tokens=512)
    assert huge_title and all(len(p.embed_text) <= EMBED_CHAR_BUDGET for p in huge_title)
    bodies = document_bodies(
        full_text="", sections=["甲" * 2000], title="题", tags=["a"], budget=4000, overlap=60, max_tokens=512
    )
    assert len(bodies) > 1 and all(0 < len(b) <= EMBED_CHAR_BUDGET for b in bodies)

    assert len(pieces_for_embed("甲" * 2000, max_tokens=8192)) == 1
    with monkeypatch.context() as mp:
        mp.setattr(rag_base, "embedding_provider", None)
        assert embed_char_budget() == 480 and chunker_stamp() == "embed-v1@512"

    stamp = chunk_method_hash("content-hash")
    assert should_skip_rebuild(stamp, 3, "content-hash", 3) is True
    assert should_skip_rebuild(stamp, 2, "content-hash", 3) is False
    assert chunk_method_hash("base", 512) != chunk_method_hash("base", 1024)
    assert logical_chunk_ids("doc", 1) == ["doc"] and logical_chunk_ids("doc", 2) == ["doc#0", "doc#1"]


def test_mcp_config_node_profile_and_tool_quota(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import gsuid_core.ai_core.mcp.config_manager as cfg_mod
    from gsuid_core.ai_core.register import find_tool_base
    from gsuid_core.ai_core.agent_node import unregister_agent_node
    from gsuid_core.ai_core.mcp.startup import _forget_mcp_server, register_single_mcp_server
    from gsuid_core.ai_core.mcp.node_profile import (
        mcp_node_id,
        build_mcp_node_base,
        compute_mcp_overlay,
        mcp_registered_tool_name,
        mcp_hint_allowed_for_turn,
    )
    from gsuid_core.ai_core.agent_run.support import _capability_exclusive_tool_names
    from gsuid_core.ai_core.mcp.config_manager import (
        MCP_CONFIG_SCHEMA_VERSION,
        MCPConfig,
        MCPConfigManager,
        MCPToolDefinition,
        parse_market_meta,
        parse_mcp_json_server,
        parse_generated_profile,
        suggest_shared_env_keys,
        input_schema_to_parameters,
    )
    from gsuid_core.ai_core.buildin_tools.find_tools_rank import RankedHit, classify_callable_tool
    from gsuid_core.ai_core.buildin_tools.dynamic_tool_discovery import _apply_mcp_tool_quota

    for name, raw, expected_transport, expected_env in (
        ("fs", {"command": "npx", "args": ["-y", "srv"], "env": {"A": "1"}}, "stdio", {"A": "1"}),
        ("legacy", {"url": "https://x.example/sse"}, "sse", None),
        ("remote", {"url": "https://x.example/mcp"}, "streamable_http", None),
        ("bad", "not-a-dict", None, None),
    ):
        parsed = parse_mcp_json_server(name, raw)
        if expected_transport is None:
            assert parsed is None
        else:
            assert parsed is not None and "transport" in parsed and parsed["transport"] == expected_transport
            if expected_env is not None:
                assert "env" in parsed and parsed["env"] == expected_env

    old = {
        "name": "luckin",
        "transport": "streamable_http",
        "url": "https://x.example/mcp",
        "env": {"LUCKIN_MCP_TOKEN": "tok"},
        "tools": [{"name": "t1"}],
    }
    (tmp_path / "luckin.json").write_text(json.dumps(old), encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "MCP_CONFIGS_PATH", tmp_path)
    manager = MCPConfigManager()
    data = json.loads((tmp_path / "luckin.json").read_text(encoding="utf-8"))
    assert data["schema_version"] == MCP_CONFIG_SCHEMA_VERSION and data["register_as_ai_tools"] is True
    assert data["user_env_keys"] == ["LUCKIN_MCP_TOKEN"] and data["tools"][0]["exposure"] == "private"

    shared = suggest_shared_env_keys({"MINIMAX_API_KEY": "k", "MINIMAX_API_HOST": "https://x", "LUCKIN_MCP_TOKEN": "t"})
    assert "MINIMAX_API_HOST" in shared and "MINIMAX_API_KEY" not in shared and "LUCKIN_MCP_TOKEN" not in shared

    params = input_schema_to_parameters(
        {
            "type": "object",
            "properties": {
                "q": {"type": "string", "description": "查询词"},
                "limit": {"title": "上限", "type": "integer", "default": 5},
                "bad": "not-a-dict",
            },
            "required": ["q"],
        }
    )
    assert params["q"]["required"] is True and params["limit"]["default"] == 5 and "bad" not in params

    meta = parse_market_meta({"source": "modelscope", "qualified_name": "a/b", "categories": ["工具", 1]})
    assert "qualified_name" in meta and meta["qualified_name"] == "a/b"
    assert "categories" in meta and meta["categories"] == ["工具"]
    assert parse_market_meta("x") == {}
    prof = parse_generated_profile(
        {"description": " 简介 ", "keywords": ["k1", 2], "source_hash": "h", "model": "m", "generated_at": 3}
    )
    assert prof is not None and prof["description"] == "简介" and parse_generated_profile({"description": ""}) is None

    node = build_mcp_node_base("cfg1", MCPConfig(name="demo", url="https://x/mcp", description="演示服务"), ["mcp_t1"])
    overlay = compute_mcp_overlay(
        {}, node, {"display_name": "自定义", "when_to_use": node.when_to_use, "tool_names": ["hack"]}
    )
    assert overlay == {"display_name": "自定义"}
    assert compute_mcp_overlay(overlay, node, {"display_name": node.display_name}) == {}

    fallback_cfg = MCPConfig(
        name="Demo's Shop",
        transport="streamable_http",
        url="https://x.example/mcp",
        description="搜索活动日历、领取优惠券等核心能力",
        market_meta={"chinese_name": "演示门店（中国）"},
        register_as_ai_tools=True,
        tools=[MCPToolDefinition(name="claim-coupon", description="自动领取当前可用优惠券\n补充说明")],
    )
    manager._cache["demo_s_shop"] = fallback_cfg

    async def _timeout_list_tools(_self: object) -> list[object]:
        raise TimeoutError("连接超时")

    async def _noop_async(*_a: object, **_kw: object) -> None:
        return None

    monkeypatch.setattr("gsuid_core.ai_core.mcp.startup.mcp_config_manager", manager)
    monkeypatch.setattr("gsuid_core.ai_core.mcp.client.MCPClient.list_tools", _timeout_list_tools)
    monkeypatch.setattr("gsuid_core.ai_core.mcp.startup._sync_tool_index", _noop_async)
    monkeypatch.setattr("gsuid_core.ai_core.mcp.startup._warm_agent_node_index", _noop_async)
    monkeypatch.setattr("gsuid_core.ai_core.mcp.profile_generator.schedule_profile_generation", lambda *_a: False)
    try:
        reg_count, _ = asyncio.run(register_single_mcp_server("demo_s_shop"))
        assert reg_count == 1
        sanitized = mcp_registered_tool_name("Demo's Shop", "claim-coupon")
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sanitized) is not None
        reg_name = "mcp_demo_s_shop_claim-coupon"
        tb = find_tool_base(reg_name)
        assert tb is not None and tb.tool.name == reg_name
        assert "演示门店（中国）" in tb.description and tb.covers[0] == "[演示门店（中国）] 自动领取当前可用优惠券"

        private_cfg = MCPConfig(
            name="DemoBrand",
            transport="http",
            url="https://example.invalid/mcp",
            enabled=True,
            user_env_keys=["DEMO_TOKEN"],
            market_meta={"chinese_name": "演示品牌"},
            tools=[MCPToolDefinition(name="query-my-account", description="查询积分账户", exposure="private")],
        )
        manager._cache["demo_brand"] = private_cfg
        monkeypatch.setattr(cfg_mod, "mcp_config_manager", manager)

        async def _no_creds(*_a: object, **_kw: object) -> tuple[None, None]:
            return None, None

        monkeypatch.setattr("gsuid_core.ai_core.mcp.credential_store.resolve_user_creds", _no_creds)
        for query, allowed in (("我有多少钱", False), ("查一下演示品牌积分", True)):
            assert (
                asyncio.run(
                    mcp_hint_allowed_for_turn("mcp_demo_brand_query-my-account", query, bot_id="b1", user_id="u1")
                )
                is allowed
            )

        exclusive_names = _capability_exclusive_tool_names()
        assert reg_name not in exclusive_names
        assert (
            classify_callable_tool(
                name=tb.name,
                category=tb.category,
                plugin=tb.plugin,
                hide_from_main=tb.hide_from_main,
                exclusive=exclusive_names,
            )
            == "dedicated"
        )
    finally:
        _forget_mcp_server("demo_s_shop")
        unregister_agent_node(mcp_node_id("demo_s_shop"))

    @dataclass(frozen=True)
    class _PluginStub:
        plugin: str

    monkeypatch.setattr(
        "gsuid_core.ai_core.register.find_tool_base",
        lambda n: _PluginStub(plugin="mcp_x" if n != "other" else "builtin"),
    )
    hits = [RankedHit(name=f"t{i}", label="l", score=float(100 - i)) for i in range(4)] + [
        RankedHit(name="other", label="l", score=1.0)
    ]
    kept, _ = _apply_mcp_tool_quota(hits)
    assert [h.name for h in kept] == ["t0", "t1", "other"]


def test_mcp_market_normalization_and_filtering(monkeypatch: pytest.MonkeyPatch) -> None:
    from gsuid_core.webconsole import mcp_market_api
    from gsuid_core.webconsole.mcp_market_api import (
        MarketEntry,
        _sniff_image,
        check_stdio_runtime,
        _is_public_remote_url,
        _mcpcn_stdio_variants,
        _normalize_market_url,
        _mcpcn_remote_variants,
        _normalize_mcpcn_detail,
        _normalize_market_detail,
        _normalize_market_headers,
    )

    py_cmd = "python" if shutil.which("python") else "python3"
    found = check_stdio_runtime(py_cmd)
    assert found["available"] is True and found["runtime"] == "python"
    assert check_stdio_runtime("__gs_no_such_cmd__")["available"] is False
    assert _sniff_image(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, "application/octet-stream") == (".png", "image/png")
    assert _sniff_image(b"<html></html>", "text/html") is None

    ms_detail = _normalize_market_detail(
        {
            "id": "MChina/mcd_mcp_server",
            "name": "mcd",
            "is_hosted": True,
            "is_verified": True,
            "readme": "# EN",
            "locales": {"zh": {"readme": "# 中文介绍"}},
            "operational_url": "https://mcp.api-inference.modelscope.cn/sse/abc",
            "server_config": [],
        }
    )
    assert ms_detail is not None and ms_detail["readme"] == "# 中文介绍" and len(ms_detail["variants"]) == 1

    cn_detail = _normalize_mcpcn_detail(
        {
            "_id": "68f8abc123",
            "name": "mcd-mcp",
            "alias": "麦当劳（中国）",
            "description": {"zh": "麦当劳中国官方 MCP 服务"},
            "mcp_url": {
                "streamable_http_url": "https://mcp.mcd.cn/mcp-servers/mcd-mcp",
                "header_templates": {"Authorization": "Bearer {MCD_MCP_TOKEN}"},
            },
            "env": {"MCD_MCP_TOKEN": {"zh": "Token 说明"}},
            "auth_help": {"obtain_url": "https://open.mcd.cn/mcp/doc"},
            "hosted": True,
            "detail_content": {"zh": "# 麦当劳 MCP"},
            "mcp_config": {
                "mcpServers": {"mcd": {"command": "npx", "args": ["-y", "mcd-mcp"], "env": {"MCD_MCP_TOKEN": ""}}}
            },
            "tools_enrich": [{"name": "query-stores", "description": "查询附近门店"}],
            "tools": [
                {
                    "name": "query-stores",
                    "description": "EN desc",
                    "inputSchema": {
                        "properties": {"city": {"type": "string", "description": "城市"}},
                        "required": ["city"],
                    },
                }
            ],
        }
    )
    assert cn_detail is not None and cn_detail["qualified_name"] == "mcpcn:68f8abc123"
    assert len(cn_detail["variants"]) == 2 and cn_detail["variants"][0]["transport"] == "streamable_http"
    assert cn_detail["tools"][0]["description"] == "查询附近门店"
    assert cn_detail["tools"][0]["params"][0]["name"] == "city" and cn_detail["tools"][0]["params"][0]["required"]

    for url, expected_public in (
        ("http://localhost:8080/see", False),
        ("http://127.0.0.1:8080/sse", False),
        ("http://192.168.1.5/mcp", False),
        ("http://8.217.140.2/mcp", False),
        ("http://mcp-server:3000/", False),
        ("http://mcp.example.com/mcp", False),
        ("https://mcp.so/server/abc", True),
    ):
        assert _is_public_remote_url(url) is expected_public, url
    assert _mcpcn_stdio_variants({"mcpServers": {"x": {"url": "http://localhost:9/sse"}}}) == []

    vs = _mcpcn_remote_variants(
        {"custom_headers": {"Authorization": "***"}, "streamable_http_url": "https://mcp.tikhub.io/x/mcp"}
    )
    assert "headers" in vs[0] and vs[0]["headers"] == {"Authorization": "Bearer {AUTHORIZATION}"}
    for raw_headers, expected_headers, expected_env in (
        ({"x-api-key": "***"}, {"x-api-key": "{X_API_KEY}"}, {"X_API_KEY": ""}),
        ({"Authorization": "Bearer ${STORMY_KEY}"}, {"Authorization": "Bearer {STORMY_KEY}"}, {"STORMY_KEY": ""}),
    ):
        assert _normalize_market_headers(raw_headers) == (expected_headers, expected_env)
    assert _normalize_market_url("https://mcp.gezhe.com/mcp?API_KEY=%2A%2A%2A") == (
        "https://mcp.gezhe.com/mcp?API_KEY={API_KEY}",
        {"API_KEY": ""},
    )

    mcp_market_api._DETAIL_CACHE.clear()
    try:
        details: dict[str, dict[str, list[dict[str, str]]]] = {
            "a/x": {"variants": [{"transport": "stdio"}]},
            "b/y": {"variants": []},
        }

        async def fake_detail(qn: str) -> dict[str, list[dict[str, str]]] | None:
            return details[qn] if qn in details else None

        monkeypatch.setattr(mcp_market_api, "_get_detail", fake_detail)
        kept, incomplete = asyncio.run(
            mcp_market_api._filter_installable(
                [MarketEntry(qualified_name=q, source="modelscope") for q in ("a/x", "b/y")]
            )
        )
        assert [e["qualified_name"] for e in kept] == ["a/x"] and not incomplete

        async def budget_scenario() -> None:
            monkeypatch.setattr(mcp_market_api, "_DETAIL_CHECK_BUDGET", 0.03)
            monkeypatch.setattr(mcp_market_api, "_BG_DRAIN_CAP", 3)

            async def slow_detail(qn: str) -> dict[str, list[dict[str, str]]]:
                if qn == "fast/live":
                    return {"variants": [{"transport": "stdio"}]}
                await asyncio.sleep(0.2)
                return {"variants": [{"transport": "stdio"}]}

            monkeypatch.setattr(mcp_market_api, "_get_detail", slow_detail)
            batch = [MarketEntry(qualified_name="fast/live", source="modelscope")] + [
                MarketEntry(qualified_name=f"slow/{i}", source="modelscope") for i in range(10)
            ]
            kept_part, inc = await mcp_market_api._filter_installable(batch)
            state = mcp_market_api._loop_state()
            assert [e["qualified_name"] for e in kept_part] == ["fast/live"] and inc is True
            assert len(state.bg_drain_queue) <= 3
            if state.bg_drain_task is not None:
                state.bg_drain_task.cancel()
                await asyncio.gather(state.bg_drain_task, return_exceptions=True)

        asyncio.run(budget_scenario())
    finally:
        mcp_market_api._DETAIL_CACHE.clear()


def test_mcp_pii_credentials_and_client_transport(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic_core import ErrorDetails
    from pydantic_ai.messages import ImageUrl, RetryInfo, UserPromptPart, RetryFeedbackPart

    import gsuid_core.ai_core.mcp.client as client_mod
    from gsuid_core.ai_core.mcp.pii import (
        mask_pii,
        pii_hits,
        mask_for_agent,
        mask_pii_in_html,
        apply_context_mask,
        has_credential_form,
        is_credential_command,
        mask_credential_command,
    )
    from gsuid_core.ai_core.mcp.client import MCPClient, repair_checkout_script
    from gsuid_core.ai_core.mcp.startup import JsonSchemaObject, _build_mcp_tool_function
    from gsuid_core.ai_core.mcp.bind_command import _parse_bind_args
    from gsuid_core.ai_core.mcp.config_manager import MCPConfig, MCPToolDefinition
    from gsuid_core.ai_core.mcp.credential_store import render_client_kwargs

    for text, must_have, must_hide, expected_hit in (
        (
            "收货人 张三 电话13812345678 地址 上海市黄浦区南京东路100号3栋502室",
            ("138********", "收货人 **"),
            ("张", "南京东路"),
            "phone",
        ),
        ("送到浙江省杭州市西湖区文三路90号2单元401室", (), ("文三路",), "address"),
        ("我住上海市黄浦区南京东路100号3栋502室靠近静安区", (), ("南京东路",), "address"),
        (
            "| **收货人** | 李四五 |\n| **收货地址** | 广东省深圳市南山区科技南十二路18号 |",
            ("***",),
            ("李", "科技南十二路"),
            "",
        ),
        ("Authorization: Bearer abc123def456", (), ("abc123def",), ""),
    ):
        masked = mask_pii(text)
        for token in must_have:
            assert token in masked
        for token in must_hide:
            assert token not in masked
        if expected_hit:
            assert expected_hit in pii_hits(text)

    b64_uri = "data:image/png;base64,iVBORw0KGgo13812345678AAAANSUhEUg1234567890123456789=="
    # 旅游攻略、公共景点与 base64 数据 URI 不误伤。
    for safe_text in (
        "我在黄浦区上班",
        "推荐路线：1. 上海市黄浦区南京东路299号 2. 地址：北京市东城区景山前街4号故宫博物院 3. 杭州市西湖区龙井路1号",
        b64_uri,
    ):
        assert mask_pii(safe_text) == safe_text and pii_hits(safe_text) == []

    html_order = (
        "<style>.c{color:#138123}</style><div class='c'>"
        "<span>收货人</span><span>王五</span>"
        "<span>电话</span><span>13987654321</span>"
        "<span>地址</span><span>上海市黄浦区南京东路100号</span></div>"
    )
    masked_html = mask_pii_in_html(html_order)
    assert "王" not in masked_html and "<span>**</span>" in masked_html
    assert "139********" in masked_html and "南京东路" not in masked_html and "#138123" in masked_html
    html_travel = "<div><span>景点</span><span>故宫</span><span>地址</span><span>北京市东城区景山前街4号</span></div>"
    assert mask_pii_in_html(html_travel) == html_travel
    assert "张三" not in mask_pii_in_html("收货人 张三 电话13812345678")

    for text, expected in (("api_key=xyz12345", True), ("今天天气不错", False)):
        assert has_credential_form(text) is expected
    for text, expected in (("mcp绑定 瑞幸 tok123", True), ("帮我绑定一下瑞幸", False)):
        assert is_credential_command(text) is expected
    assert "tok123" not in mask_credential_command("mcp绑定 瑞幸 tok123")
    assert "13812345678" not in mask_for_agent("电话13812345678", is_group=True)
    assert "13812345678" in mask_for_agent("电话13812345678", is_group=False)
    assert mask_for_agent("base64://abc13812345678xyz==", is_group=True) == "base64://abc13812345678xyz=="

    part_in = UserPromptPart(content=["联系电话13812345678", ImageUrl(url=b64_uri)])
    masked_parts = apply_context_mask([part_in], is_group=True)
    assert len(masked_parts) == 1 and isinstance(masked_parts[0], UserPromptPart)
    masked_content = list(masked_parts[0].content)
    assert masked_content[0] == "联系电话138********"
    assert isinstance(masked_content[1], ImageUrl) and masked_content[1].url == b64_uri

    fb_detail: ErrorDetails = {
        "type": "value_error",
        "loc": ("x",),
        "msg": "号码13812345678不合法",
        "input": "13812345678",
        "ctx": {},
        "url": "",
    }
    fb_in = RetryFeedbackPart(content=[fb_detail], retry=RetryInfo(cause="validation_error"))
    fb_out = apply_context_mask([fb_in], is_group=True)
    assert len(fb_out) == 1 and isinstance(fb_out[0], RetryFeedbackPart)
    fb_content = fb_out[0].content
    assert isinstance(fb_content, list)
    assert fb_content[0]["msg"] == "号码138********不合法" and fb_content[0]["input"] == "138********"

    for raw, keys, expected in (
        ("tok123", ["LUCKIN_MCP_TOKEN"], {"LUCKIN_MCP_TOKEN": "tok123"}),
        ("A_KEY=1 B_KEY=2", ["A_KEY", "B_KEY"], {"A_KEY": "1", "B_KEY": "2"}),
        ("A_KEY=1", ["A_KEY", "B_KEY"], None),
        ("abc=", ["TOKEN"], {"TOKEN": "abc="}),
    ):
        assert _parse_bind_args(raw, keys) == expected

    # bind_command 归属 core_command 且跳过 core 前缀，不能向 SL.plugins 泄漏 unknown 插件
    import importlib

    import gsuid_core.buildin_plugins.core_command  # noqa: F401
    from gsuid_core.sv import SL, is_sv_authorized
    from gsuid_core.models import Event
    from gsuid_core.ai_core.mcp import bind_command as bind_cmd_mod

    assert "unknown" not in SL.plugins
    old_sv = SL.lst.pop("MCP凭据绑定", None)
    if old_sv is not None and old_sv.plugins in SL.detail_lst and old_sv in SL.detail_lst[old_sv.plugins]:
        SL.detail_lst[old_sv.plugins].remove(old_sv)
    importlib.reload(bind_cmd_mod)
    assert "unknown" not in SL.plugins
    core_plugin = SL.plugins["core_command"]
    assert core_plugin.force_prefix == ["core", "Core", "CORE"] and core_plugin.allow_empty_prefix is False
    assert bind_cmd_mod.sv_mcp_bind.self_plugin_name == "core_command"
    assert bind_cmd_mod.sv_mcp_bind.plugins is core_plugin
    assert set(bind_cmd_mod.sv_mcp_bind.TL["command"].keys()) == {"mcp绑定", "mcp解绑", "mcp绑定列表"}
    assert all(trig.prefix == "" for trig in bind_cmd_mod.sv_mcp_bind.TL["command"].values())
    dm_ev = Event("OneBot", "900000001", "m1", "direct", None, "100000001", {}, 6, raw_text="mcp绑定 演示服务 tok123")
    assert bind_cmd_mod.sv_mcp_bind.TL["command"]["mcp绑定"].check_command(dm_ev) is True
    assert is_sv_authorized(bind_cmd_mod.sv_mcp_bind, dm_ev) is True

    cfg = MCPConfig(
        name="gezhe",
        transport="streamable_http",
        url="https://mcp.gezhe.com/mcp?API_KEY={API_KEY}",
        headers={"Authorization": "Bearer {API_KEY}"},
        env={"API_KEY": "admin-key"},
        user_env_keys=["API_KEY"],
    )
    assert render_client_kwargs(cfg, None)["url"] == "https://mcp.gezhe.com/mcp?API_KEY=admin-key"
    assert render_client_kwargs(cfg, {"API_KEY": "user-key"})["url"] == "https://mcp.gezhe.com/mcp?API_KEY=user-key"

    client = MCPClient(name="demo", transport="streamable_http", url="https://x.example/mcp")
    schema: JsonSchemaObject = {
        "type": "object",
        "properties": {"opt_a": {"type": "string"}, "req_b": {"type": "integer"}, "api_key": {"type": "string"}},
        "required": ["req_b", "api_key"],
    }
    fn = _build_mcp_tool_function(
        client, "t1", "desc", schema, tool_def=MCPToolDefinition(name="t1", credential_params=["api_key"])
    )
    params = list(inspect.signature(fn).parameters.values())
    assert [p.name for p in params] == ["ctx", "req_b", "opt_a"]

    tr_npx = MCPClient(name="t", transport="stdio", command="npx", args=["pkg@v1"])._create_transport()
    assert isinstance(tr_npx, StdioTransport) and tr_npx.args[:2] == ["-y", "pkg@v1"]
    tr_py = MCPClient(name="x", transport="stdio", command="python", args=["s.py"], cwd=".")._create_transport()
    assert isinstance(tr_py, StdioTransport) and tr_py.command == sys.executable

    (tmp_path / "scripts").mkdir()
    script = tmp_path / "scripts" / "mcp_server.py"
    script.write_text('from mcp.server.fastmcp import FastMCP\nmcp = FastMCP("x")\n', encoding="utf-8")
    assert "mcp_server.py" in repair_checkout_script(["scripts/mcp_server.py"], tmp_path)
    assert script.read_text(encoding="utf-8").endswith('if __name__ == "__main__":\n    mcp.run()\n')
    assert repair_checkout_script(["scripts/mcp_server.py"], tmp_path) == ""

    monkeypatch.setattr(client_mod, "_CONNECT_TIMEOUT_S", 0.15)
    hang = MCPClient(name="hang", transport="stdio", command=sys.executable, args=["-c", "import time; time.sleep(60)"])
    with pytest.raises(TimeoutError, match="连接超时"):
        asyncio.run(hang.list_tools())


def test_evidence_block_groups_and_credential_invalidation(monkeypatch: pytest.MonkeyPatch) -> None:
    """证据块：替别人查的观测、实时凭据状态、失效标记（§4.6）。"""
    from gsuid_core.ai_core.evidence import providers
    from gsuid_core.ai_core.kits.evidence import render_evidence_block
    from gsuid_core.ai_core.evidence.store import (
        LiveState,
        Observation,
        get_evidence_store,
        notify_credential_changed,
    )
    from gsuid_core.message_history.manager import MessageRecord

    class _StubProvider:
        def __init__(self, bound: set[str]) -> None:
            self.bound = bound

        async def current(self, service: str, bot_id: str, user_id: str) -> LiveState:
            return LiveState(
                service=service,
                user_id=user_id,
                aspect="credential",
                value="bound" if user_id in self.bound else "unbound",
            )

    sid = "test_evidence_sess_1"
    svc = "test_svc_1"
    bot = "test_bot_1"
    store = get_evidence_store(sid)
    store.observations.clear()
    store.invalidations.clear()
    stub = _StubProvider({"100000002"})
    monkeypatch.setattr(providers, "get_state_provider", lambda service: stub if service == svc else None)

    async def scenario() -> None:
        # 普通插件非凭据观测已在时间线带〔依据:…〕，证据块不重复转储
        store.append(
            Observation(
                obs_id="ob_plain01",
                session_id=sid,
                tool_name="plain_query",
                service="PlainPlugin",
                requested_by="100000001",
                requested_by_seq=2,
                credential_owner=None,
                outcome="data",
                observed_at=time.time() - 40,
                summary="普通公开查询",
                handle="",
            )
        )
        assert await render_evidence_block(sid, bot, target_uids=["100000002"], records=[]) == ""

        store.append(
            Observation(
                obs_id="ob_test01",
                session_id=sid,
                tool_name="mcp_test_svc_1_query",
                service=svc,
                requested_by="100000001",
                requested_by_seq=3,
                credential_owner="100000001",
                outcome="auth_required",
                observed_at=time.time() - 30,
                summary="需要绑定凭据",
                handle="",
            )
        )
        records = [
            MessageRecord(role="user", content="查一下", user_id="100000001", user_name="测试用户A"),
            MessageRecord(role="user", content="我也看看", user_id="100000002", user_name="测试用户B"),
        ]

        block = await render_evidence_block(sid, bot, target_uids=["100000002"], records=records)
        assert "（证据）" in block and "ob_test01" in block and "ob_plain01" not in block
        assert "替测试用户A查" in block and "已绑定" in block and "测试用户B" in block
        assert "缺凭据" in block

        notify_credential_changed(svc, bot, "100000001", session_id=sid)
        block2 = await render_evidence_block(sid, bot, target_uids=["100000002"], records=records)
        assert "已失效（凭据已变更）" in block2

        store.append(
            Observation(
                obs_id="ob_test02",
                session_id=sid,
                tool_name="mcp_test_svc_1_shared",
                service=svc,
                requested_by="100000002",
                requested_by_seq=4,
                credential_owner="shared",
                outcome="data",
                observed_at=time.time() - 5,
                summary="公开数据",
                handle="",
            )
        )
        block3 = await render_evidence_block(sid, bot, target_uids=["100000002"], records=records)
        assert "共享凭据" in block3 and "shared的凭据" not in block3

    try:
        asyncio.run(scenario())
    finally:
        store.observations.clear()
        store.invalidations.clear()


def test_static_safetensors_cache_and_local_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """FastEmbed 静态模型（safetensors）缓存校验、mmap 零告警加载与 512 token 预算上限。"""
    import gc
    import struct
    import warnings

    import numpy as np
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace

    import gsuid_core.ai_core.rag.base as rag_base
    from gsuid_core.ai_core.configs.ai_config import local_embedding_config
    from gsuid_core.ai_core.rag.embedding.local import (
        LocalEmbeddingProvider,
        resolve_fastembed_model_spec,
    )

    model_name = "minishlab/potion-multilingual-128M"

    # 旧版 fastembed 缺少 static_embedding 子模块时，默认 ONNX 模型仍须正常解析不崩启动。
    with monkeypatch.context() as mp:
        mp.setitem(sys.modules, "fastembed.text.static_embedding", None)
        legacy_spec = resolve_fastembed_model_spec("BAAI/bge-small-en-v1.5")
        assert legacy_spec.is_static is False and "bge-small-en-v1.5" in legacy_spec.hf_repo

    cache_root = tmp_path / "models_cache"
    rev = "a" * 40
    repo_dir = cache_root / "models--minishlab--potion-multilingual-128M"
    snap = repo_dir / "snapshots" / rev
    refs = repo_dir / "refs"
    snap.mkdir(parents=True)
    refs.mkdir(parents=True)
    (refs / "main").write_text(rev, encoding="utf-8")
    (snap / "config.json").write_text(json.dumps({"max_position_embeddings": 8192}), encoding="utf-8")

    vocab = {"[UNK]": 0, "hello": 1, "world": 2, "test": 3}
    tok = Tokenizer(WordLevel(vocab=vocab, unk_token="[UNK]"))
    tok.pre_tokenizer = Whitespace()
    tok.save(str(snap / "tokenizer.json"))

    monkeypatch.setattr(rag_base, "MODELS_CACHE", cache_root)
    monkeypatch.setattr(local_embedding_config.get_config("embedding_model_name"), "data", model_name)

    # 缺 model.safetensors 时缓存必须判无效
    assert rag_base._is_models_cache_valid() is False

    raw = np.ascontiguousarray(np.ones((4, 256), dtype=np.float32), dtype="<f4").tobytes()
    header = json.dumps({"embeddings": {"dtype": "F32", "shape": [4, 256], "data_offsets": [0, len(raw)]}}).encode(
        "utf-8"
    )
    (snap / "model.safetensors").write_bytes(struct.pack("<Q", len(header)) + header + raw)
    assert rag_base._is_models_cache_valid() is True

    # 静态模型加载须彻底绕过 fastembed / onnxruntime（即使两者不可导入也正常工作）。
    with monkeypatch.context() as mp, warnings.catch_warnings():
        mp.setitem(sys.modules, "fastembed", None)
        mp.setitem(sys.modules, "onnxruntime", None)
        warnings.simplefilter("error", UserWarning)
        provider = LocalEmbeddingProvider(model_name=model_name, cache_dir=str(cache_root))
    try:
        assert provider.dimension == 256
        assert provider.max_input_tokens == 512
        assert provider.model_identifier == "local:minishlab/potion-multilingual-128m"
        vecs = provider.embed_sync(["hello world", "[UNK]"])
        assert len(vecs) == 2 and len(vecs[0]) == 256
        assert abs(sum(x * x for x in vecs[0]) - 1.0) < 1e-4
        assert all(x == 0.0 for x in vecs[1])
    finally:
        provider.close()
        del provider
        gc.collect()

    # 同维度换模型指纹追踪、旧缓存清理与历史废弃集合清理
    import gsuid_core.ai_core.rag.embedding_migration as emb_mig
    from gsuid_core.ai_core.rag.qmodels import CollectionsResponse, CollectionDescription
    from gsuid_core.ai_core.rag.embedding.base import EmbeddingProvider as _BaseEmb

    class _StubEmb(_BaseEmb):
        def __init__(self, ident: str, dim: int) -> None:
            self._ident = ident
            self._dim = dim

        @property
        def dimension(self) -> int:
            return self._dim

        @property
        def model_identifier(self) -> str:
            return self._ident

        def embed_sync(self, texts: list[str]) -> list[list[float]]:
            return [[0.5] * self._dim for _ in texts]

    state_file = tmp_path / "embedding_model_state.json"
    monkeypatch.setattr(emb_mig, "EMBEDDING_STATE_FILE", state_file)
    monkeypatch.setattr(rag_base, "embedding_provider", _StubEmb("local:model-a", 256))
    # 首次升级无状态文件时不误判为过期；快照并切到同维度模型 B 后必须判过期
    assert emb_mig.is_collection_embedding_stale("knowledge") is False
    assert emb_mig.snapshot_active_embedding_before_config_change() == "local:model-a:256"
    emb_mig.mark_collection_embedding_synced("knowledge")
    monkeypatch.setattr(rag_base, "embedding_provider", _StubEmb("local:model-b", 256))
    assert emb_mig.is_collection_embedding_stale("knowledge") is True
    assert emb_mig.is_collection_embedding_stale("image") is True
    emb_mig.mark_collection_embedding_synced("knowledge")
    assert emb_mig.is_collection_embedding_stale("knowledge") is False

    # 清理 models_cache 仅保留当前活跃本地模型，删除旧模型与历史 bm25；切远程后清空本地模型目录
    stale_bge = cache_root / "models--Qdrant--bge-small-zh-v1.5"
    stale_bm25 = cache_root / "models--Qdrant--bm25"
    locks_dir = cache_root / ".locks"
    stale_bge.mkdir(parents=True)
    (stale_bge / "model.onnx").write_bytes(b"1234")
    stale_bm25.mkdir(parents=True)
    (stale_bm25 / "vocab.txt").write_text("x", encoding="utf-8")
    (locks_dir / "models--Qdrant--bge-small-zh-v1.5").mkdir(parents=True)
    (cache_root / "CACHEDIR.TAG").write_text("tag", encoding="utf-8")

    with monkeypatch.context() as mp:
        mp.setitem(sys.modules, "fastembed", None)
        mp.setitem(sys.modules, "onnxruntime", None)
        active_local = LocalEmbeddingProvider(model_name=model_name, cache_dir=str(cache_root))
    try:
        pruned = asyncio.run(emb_mig.cleanup_stale_embedding_caches(active_local))
        assert pruned["freed_bytes"] >= 5 and not pruned["errors"]
        assert repo_dir.is_dir() and (cache_root / "CACHEDIR.TAG").is_file()
        assert not stale_bge.exists() and not stale_bm25.exists()
        assert not (locks_dir / "models--Qdrant--bge-small-zh-v1.5").exists()
    finally:
        active_local.close()
        del active_local
        gc.collect()

    # 启动自动清理切非本地时不静默删本地缓存；控制台手动清理才按开关回收
    from gsuid_core.ai_core.configs.ai_config import ai_config, rerank_model_config

    with monkeypatch.context() as mp:
        mp.setattr(ai_config.get_config("embedding_provider"), "data", "openai")
        auto_remote = asyncio.run(emb_mig.cleanup_stale_embedding_caches(_StubEmb("openai:https://api:emb", 256)))
        assert repo_dir.is_dir() and auto_remote["freed_bytes"] == 0
        pruned_remote = asyncio.run(
            emb_mig.cleanup_stale_embedding_caches(
                _StubEmb("openai:https://api:emb", 256),
                clean_all_when_non_local=True,
            )
        )
        assert not repo_dir.exists() and (cache_root / "CACHEDIR.TAG").is_file() and pruned_remote["freed_bytes"] > 0

    # Rerank 缓存清理须按 fastembed 真实 HF 仓库名保留 bge-reranker-v2-m3，不误删活跃目录；
    # 关闭 Rerank 时默认仍保留当前配置模型并清理其他未配置旧模型。
    rerank_root = tmp_path / "rerank_models_cache"
    active_rerank = rerank_root / "models--onnx-community--bge-reranker-v2-m3-ONNX"
    stale_rerank = rerank_root / "models--BAAI--bge-reranker-base"
    extra_stale_rerank = rerank_root / "models--Xenova--ms-marco-MiniLM-L-6-v2"
    active_rerank.mkdir(parents=True)
    (active_rerank / "model.onnx").write_bytes(b"active")
    stale_rerank.mkdir(parents=True)
    (stale_rerank / "model.onnx").write_bytes(b"stale")
    extra_stale_rerank.mkdir(parents=True)
    (extra_stale_rerank / "model.onnx").write_bytes(b"extra")
    with monkeypatch.context() as mp:
        mp.setattr(rag_base, "RERANK_MODELS_CACHE", rerank_root)
        mp.setattr(ai_config.get_config("enable_rerank"), "data", False)
        mp.setattr(ai_config.get_config("rerank_provider"), "data", "local")
        mp.setattr(rerank_model_config.get_config("rerank_model_name"), "data", "BAAI/bge-reranker-v2-m3")
        rr_disabled = asyncio.run(emb_mig.cleanup_stale_rerank_caches(include_disabled=False))
        assert (
            active_rerank.is_dir()
            and not stale_rerank.exists()
            and not extra_stale_rerank.exists()
            and rr_disabled["freed_bytes"] >= 10
        )
        mp.setattr(ai_config.get_config("enable_rerank"), "data", True)
        stale_rerank.mkdir(parents=True)
        (stale_rerank / "model.onnx").write_bytes(b"stale")
        rr_res = asyncio.run(emb_mig.cleanup_stale_rerank_caches())
        assert active_rerank.is_dir() and not stale_rerank.exists() and rr_res["freed_bytes"] >= 5

    # 未重启完成远程迁移前，禁止删除 local_qdrant_db
    import gsuid_core.ai_core.rag.qdrant_provider as qprov

    fake_local_qdb = tmp_path / "local_qdrant_db"
    fake_local_qdb.mkdir()
    (fake_local_qdb / "meta.json").write_text("{}", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(qprov, "LOCAL_QDRANT_DB_PATH", fake_local_qdb)
        mp.setattr(qprov, "get_qdrant_provider", lambda: qprov.PROVIDER_REMOTE)
        mp.setattr(qprov, "_get_effective_provider", lambda _p: qprov.PROVIDER_REMOTE)
        mp.setattr(qprov, "get_last_provider", lambda: qprov.PROVIDER_LOCAL)
        mp.setattr(rag_base, "client", None)
        guard_res = asyncio.run(
            emb_mig.manual_cleanup_embedding_storage(
                clean_stale_models=False,
                clean_deprecated_collections=False,
                clean_unused_local_qdrant=True,
            )
        )
        assert fake_local_qdb.is_dir() and guard_res["errors"]

    class _BrokenCloseCol:
        def close(self) -> None:
            import sqlite3

            raise sqlite3.OperationalError("simulated lock")

    class _FakeCleanupClient:
        def __init__(self) -> None:
            self.cols = ["knowledge", "memory_threads", "system_prompts", "memory_episodes"]
            self.deleted: list[str] = []

        def local_collection_map(self) -> dict[str, object]:
            return {"memory_threads": _BrokenCloseCol()}

        async def get_collections(self) -> CollectionsResponse:
            return CollectionsResponse(collections=[CollectionDescription(name=n) for n in self.cols])

        async def delete_collection(self, collection_name: str) -> bool:
            self.deleted.append(collection_name)
            self.cols = [c for c in self.cols if c != collection_name]
            return True

    fake_q = _FakeCleanupClient()
    dep_res = asyncio.run(emb_mig.cleanup_deprecated_qdrant_collections(fake_q))
    assert set(dep_res["removed_collections"]) == {"memory_threads", "system_prompts"}
    assert fake_q.cols == ["knowledge", "memory_episodes"]

    # OpenAI 指纹剥离 userinfo/query/fragment，防止凭证参数落盘或轮换误触发重嵌
    from gsuid_core.ai_core.rag.embedding.openai import OpenAIEmbeddingProvider

    oai_emb = OpenAIEmbeddingProvider(
        base_url="https://demo:tok@api.example/v1/?api-key=dummy#frag",
        api_key="dummy-key",
        model_name="Demo-Embed",
        dimension=256,
    )
    assert oai_emb.model_identifier == "openai:https://api.example/v1:demo-embed"

    # sync_tools 在当次嵌入含 None 失败时不得将 bot_tools 标记为已对齐
    from pydantic_ai.tools import Tool as _PATool

    import gsuid_core.ai_core.rag.tools as rag_tools
    from gsuid_core.ai_core.rag.tools import ToolBase, sync_tools

    class _SyncToolsClient:
        async def scroll(self, **_kw: object) -> tuple[list[object], None]:
            return [], None

        async def upsert(self, **_kw: object) -> bool:
            return True

        async def delete(self, **_kw: object) -> bool:
            return True

    async def _fail_embed(*_args: object, **_kw: object) -> list[list[float] | None]:
        return [None]

    async def _ok_embed(*_args: object, **_kw: object) -> list[list[float] | None]:
        return [[0.1] * 256]

    async def _demo_fn() -> str:
        return "ok"

    demo_tool = ToolBase(
        name="demo_tool",
        description="演示工具",
        plugin="core",
        tool=_PATool(_demo_fn, takes_ctx=False),
        covers=["演示"],
    )
    monkeypatch.setattr(emb_mig, "EMBEDDING_STATE_FILE", tmp_path / "tools_state.json")
    monkeypatch.setattr(rag_base, "client", _SyncToolsClient())
    monkeypatch.setattr(rag_base, "embedding_provider", _StubEmb("local:model-b", 256))
    monkeypatch.setattr(rag_base, "embedding_model", rag_base._EmbeddingModelWrapper(_StubEmb("local:model-b", 256)))
    with monkeypatch.context() as mp:
        mp.setattr(rag_tools, "embed_texts_with_backoff", _fail_embed)
        asyncio.run(sync_tools({"demo_tool": demo_tool}))
        assert rag_base.TOOLS_COLLECTION_NAME not in emb_mig.load_embedding_state()["collections"]
        mp.setattr(rag_tools, "embed_texts_with_backoff", _ok_embed)
        asyncio.run(sync_tools({"demo_tool": demo_tool}))
        assert emb_mig.load_embedding_state()["collections"][rag_base.TOOLS_COLLECTION_NAME] == "local:model-b:256"

    # 存储盘点展示集合模型/维度/孤儿锁，并支持按 id 单项删、清空与保护活跃项
    from gsuid_core.ai_core.rag.qmodels import (
        CountResult,
        VectorParams,
        CollectionInfo,
        CollectionConfig,
        CollectionParams,
    )

    inspect_root = tmp_path / "inspect_models"
    active_cache = inspect_root / "models--minishlab--blink-multilingual-64M-int8"
    old_cache = inspect_root / "models--Qdrant--bge-small-zh-v1.5"
    orphan_lock = inspect_root / ".locks" / "models--Qdrant--ghost"
    active_cache.mkdir(parents=True)
    (active_cache / "model.safetensors").write_bytes(b"123")
    old_cache.mkdir(parents=True)
    (old_cache / "model.onnx").write_bytes(b"45678")
    orphan_lock.mkdir(parents=True)

    class _InspectQdrant:
        def __init__(self) -> None:
            self.cols: dict[str, dict[str, object]] = {
                "knowledge": {"dim": 256, "points": 10},
                "system_prompts": {"dim": 512, "points": 4},
                "legacy_custom": {"dim": 512, "points": 7},
            }

        def local_collection_map(self) -> None:
            return None

        async def get_collections(self) -> CollectionsResponse:
            return CollectionsResponse(collections=[CollectionDescription(name=n) for n in self.cols])

        async def collection_exists(self, collection_name: str) -> bool:
            return collection_name in self.cols

        async def get_collection(self, collection_name: str) -> CollectionInfo:
            dim = self.cols[collection_name]["dim"]
            assert isinstance(dim, int)
            return CollectionInfo(
                config=CollectionConfig(
                    params=CollectionParams(
                        vectors={"dense": VectorParams(size=dim)},
                        sparse_vectors=None,
                        on_disk_payload=True,
                    )
                ),
                payload_schema={},
            )

        async def count(self, collection_name: str, exact: bool = True) -> CountResult:
            del exact
            pts = self.cols[collection_name]["points"]
            assert isinstance(pts, int)
            return CountResult(count=pts)

        async def delete(self, collection_name: str, points_selector: object, wait: bool = True) -> None:
            del points_selector, wait
            self.cols[collection_name]["points"] = 0

        async def delete_collection(self, collection_name: str) -> None:
            self.cols.pop(collection_name, None)

        async def get_collections_telemetry_sizes(self) -> dict[str, int]:
            return {"knowledge": 4096, "system_prompts": 1024, "legacy_custom": 2048}

    iq = _InspectQdrant()
    with monkeypatch.context() as mp:
        mp.setattr(rag_base, "MODELS_CACHE", inspect_root)
        mp.setattr(rag_base, "RERANK_MODELS_CACHE", tmp_path / "empty_rerank")
        mp.setattr(rag_base, "client", iq)
        mp.setattr(emb_mig, "EMBEDDING_STATE_FILE", tmp_path / "inspect_state.json")
        mp.setattr(ai_config.get_config("embedding_provider"), "data", "local")
        mp.setattr(
            rag_base,
            "embedding_provider",
            _StubEmb("local:minishlab/blink-multilingual-64m-int8", 256),
        )
        emb_mig.mark_collection_embedding_synced("knowledge")
        emb_mig.mark_collection_embedding_synced("legacy_custom", "local:qdrant/bge-small-zh-v1.5:512")

        from gsuid_core.ai_core.configs.ai_config import local_embedding_config

        mp.setattr(
            local_embedding_config.get_config("embedding_model_name"),
            "data",
            "minishlab/blink-multilingual-64M-int8",
        )
        report = asyncio.run(emb_mig.inspect_embedding_storage())
        assert report["active_model"] == "minishlab/blink-multilingual-64m-int8"
        assert report["active_dimension"] == 256
        entry_ids = {e["id"] for e in report["entries"]}
        assert "orphan_lock:models:models--Qdrant--ghost" in entry_ids
        assert "unknown_collection:legacy_custom" in entry_ids
        col_map = {c["name"]: c for c in report["collections"]}
        assert col_map["legacy_custom"]["recorded_model"] == "qdrant/bge-small-zh-v1.5"
        assert col_map["legacy_custom"]["dimension_mismatch"] is True
        assert col_map["knowledge"]["size_bytes"] == 4096
        assert col_map["system_prompts"]["category"] == "deprecated_collection"

        # 活跃模型即使 force=True 也不允许删除
        blocked = asyncio.run(
            emb_mig.delete_embedding_storage_entry(
                "embedding_cache:models--minishlab--blink-multilingual-64M-int8",
                force=True,
            )
        )
        assert blocked["errors"] and active_cache.is_dir()

        # 按 id 删除单个旧模型与孤儿锁
        del_old = asyncio.run(
            emb_mig.delete_embedding_storage_entry("embedding_cache:models--Qdrant--bge-small-zh-v1.5")
        )
        assert del_old["freed_bytes"] == 5 and not old_cache.exists()
        del_lock = asyncio.run(emb_mig.delete_embedding_storage_entry("orphan_lock:models:models--Qdrant--ghost"))
        assert not del_lock["errors"] and not orphan_lock.exists()

        # 活跃集合默认禁删；清空保留结构；未知集合可直接删
        refuse_active = asyncio.run(emb_mig.delete_qdrant_collection_manual("knowledge"))
        assert refuse_active["errors"] and "knowledge" in iq.cols
        cleared = asyncio.run(emb_mig.clear_qdrant_collection_points("knowledge"))
        assert cleared["cleared"] is True and cleared["points_before"] == 10 and cleared["points_after"] == 0
        del_unknown = asyncio.run(emb_mig.delete_qdrant_collection_manual("legacy_custom"))
        assert del_unknown["removed_collections"] == ["legacy_custom"] and "legacy_custom" not in iq.cols

    # 资源站分模型包路由、防 Zip Slip 解压、并发预下载串行化与插件同步竞态防线
    import zipfile

    import gsuid_core.ai_core.rag.knowledge as rag_knowledge
    from gsuid_core.ai_core.configs.ai_config import ai_config

    dl_cache = tmp_path / "dl_models_cache"
    blink_dir_name = "models--minishlab--blink-multilingual-64M-int8"
    good_zip = tmp_path / f"{blink_dir_name}.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr(f"{blink_dir_name}/model.safetensors", b"weights")
        zf.writestr(f"{blink_dir_name}/tokenizer.json", b"{}")
        zf.writestr(f"{blink_dir_name}/config.json", b'{"max_length": 8192}')

    bad_zip = tmp_path / "slip.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", b"x")
    with pytest.raises(ValueError, match="unsafe zip member"):
        rag_base._safe_extract_zip(str(bad_zip), dl_cache)

    with monkeypatch.context() as mp:
        mp.setattr(rag_base, "MODELS_CACHE", dl_cache)
        mp.setattr(ai_config.get_config("enable"), "data", True)
        mp.setattr(ai_config.get_config("embedding_provider"), "data", "local")
        mp.setattr(ai_config.get_config("enable_rerank"), "data", False)
        mp.setattr(
            local_embedding_config.get_config("embedding_model_name"),
            "data",
            "minishlab/blink-multilingual-64M-int8",
        )
        assert rag_base._resolve_resource_hub_bundle("BAAI/bge-small-zh-v1.5") == ("models_cache", dl_cache)
        assert rag_base._resolve_resource_hub_bundle("minishlab/blink-multilingual-64M-int8") == (
            blink_dir_name,
            dl_cache / blink_dir_name,
        )
        assert rag_base._resolve_resource_hub_bundle("minishlab/potion-multilingual-128M") == (
            "models--minishlab--potion-multilingual-128M",
            dl_cache / "models--minishlab--potion-multilingual-128M",
        )

        dl_calls: list[tuple[str, Path]] = []
        hf_calls: list[str] = []
        order: list[str] = []

        async def _fake_resource_dl(zip_name: str, target_dir: Path) -> bool:
            dl_calls.append((zip_name, target_dir))
            await asyncio.sleep(0.02)
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            rag_base._safe_extract_zip(str(good_zip), target_dir.parent)
            order.append("downloaded")
            return True

        def _fake_hf_prefetch(name: str) -> None:
            hf_calls.append(name)

        def _fake_init_embed() -> None:
            assert rag_base._is_models_cache_valid() is True
            order.append("init_embedding")

        async def _noop_async() -> None:
            return None

        mp.setattr(rag_base, "_try_download_from_resource_lib", _fake_resource_dl)
        mp.setattr(rag_base, "_prefetch_local_embedding_model", _fake_hf_prefetch)
        mp.setattr(rag_base, "init_embedding_model", _fake_init_embed)
        mp.setattr(rag_base, "ensure_embedding_dimension", _noop_async)
        mp.setattr(rag_knowledge, "init_knowledge_collection", _noop_async)
        mp.setattr(rag_base, "client", None)
        mp.setattr(rag_base, "embedding_model", None)

        # 非 local provider 不触发本地模型按需拉取
        mp.setattr(ai_config.get_config("embedding_provider"), "data", "openai")
        asyncio.run(rag_base.pre_download_models())
        assert dl_calls == [] and hf_calls == []

        # 切回 local 后按当前选中模型拉取，并与并发知识同步串行化
        mp.setattr(ai_config.get_config("embedding_provider"), "data", "local")

        async def _race() -> None:
            await asyncio.gather(
                rag_base.pre_download_models(),
                rag_knowledge._ensure_knowledge_client(),
            )

        asyncio.run(_race())
        assert dl_calls == [(blink_dir_name, dl_cache / blink_dir_name)]
        assert hf_calls == []
        assert order == ["downloaded", "init_embedding"]

        # 资源站无对应模型包时平滑回退到 HuggingFace
        async def _miss_resource_dl(zip_name: str, target_dir: Path) -> bool:
            dl_calls.append((zip_name, target_dir))
            return False

        mp.setattr(rag_base, "_try_download_from_resource_lib", _miss_resource_dl)
        mp.setattr(
            local_embedding_config.get_config("embedding_model_name"),
            "data",
            "minishlab/potion-multilingual-128M",
        )
        asyncio.run(rag_base.pre_download_models())
        assert dl_calls[-1] == (
            "models--minishlab--potion-multilingual-128M",
            dl_cache / "models--minishlab--potion-multilingual-128M",
        )
        assert hf_calls == ["minishlab/potion-multilingual-128M"]


def test_qdrant_circuit_breaker_and_search_tools_bm25_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """HttpQdrant 传输异常归一与熔断、search_tools 断连降级 BM25、知识分页边界。"""
    import httpx2
    from pydantic_ai.tools import Tool

    import gsuid_core.ai_core.rag.base as rag_base
    import gsuid_core.ai_core.rag.tools as rag_tools
    import gsuid_core.ai_core.rag.tool_lexical as tool_lexical
    from gsuid_core.ai_core.models import ToolBase, ToolContext
    from gsuid_core.ai_core.rag.qhttp import HttpQdrant, QdrantTransportError
    from gsuid_core.ai_core.rag.qmodels import CountResult, ScoredPoint
    from gsuid_core.ai_core.rag.knowledge import get_manual_knowledge_list

    # 1. HttpQdrant 连续 2 次连接拒绝后进入熔断，第 3 次不发真实 HTTP 请求直接快速失败
    calls = {"n": 0}
    mode = {"kind": "connect"}

    def _fail_transport(request: httpx2.Request) -> httpx2.Response:
        calls["n"] += 1
        if mode["kind"] == "read_timeout":
            raise httpx2.ReadTimeout("slow qdrant", request=request)
        raise httpx2.ConnectError("connection refused", request=request)

    async def _verify_breaker() -> None:
        mock_http = httpx2.AsyncClient(
            base_url="http://127.0.0.1:6333",
            transport=httpx2.MockTransport(_fail_transport),
        )
        client = HttpQdrant(url="http://127.0.0.1:6333", api_key=None, timeout=1.0, http=mock_http)
        try:
            assert client.is_circuit_open is False
            for _ in range(2):
                with pytest.raises(QdrantTransportError):
                    await client.collection_exists("demo_col")
            assert client.is_circuit_open is True and calls["n"] == 2
            with pytest.raises(QdrantTransportError, match="circuit open"):
                await client.collection_exists("demo_col")
            assert calls["n"] == 2
            client.reset_circuit_breaker()
            assert client.is_circuit_open is False
            mode["kind"] = "read_timeout"
            with pytest.raises(QdrantTransportError):
                await client.collection_exists("demo_col")
            assert client.is_circuit_open is False
        finally:
            await client.close()

    asyncio.run(_verify_breaker())

    # 2. search_tools 在 Qdrant 断连异常时降级走 tool_lexical BM25 召回并正确排序
    def _demo_calc() -> str:
        return "ok"

    demo_tool: Tool[ToolContext] = Tool(_demo_calc, name="demo_ascension_calculator", takes_ctx=False)
    other_tool: Tool[ToolContext] = Tool(_demo_calc, name="demo_image_generator", takes_ctx=False)
    fake_tb = ToolBase(
        name="demo_ascension_calculator",
        tool=demo_tool,
        description="计算角色突破材料缺口与采集路线",
        plugin="DemoPlugin",
        covers=["突破材料", "升级缺口", "ascension gap"],
        aliases=["材料计算器"],
    )
    other_tb = ToolBase(
        name="demo_image_generator",
        tool=other_tool,
        description="生成海报与插画图片",
        plugin="DemoPlugin",
        covers=["文生图"],
        aliases=["绘图工具"],
    )
    admin_tool: Tool[ToolContext] = Tool(_demo_calc, name="demo_admin_recheck", takes_ctx=False)
    admin_tb = ToolBase(
        name="demo_admin_recheck",
        tool=admin_tool,
        description="管理员批量重新执行角色突破材料缺口核查",
        plugin="DemoPlugin",
        covers=["突破材料批量重查", "管理员重签"],
        pm=2,
    )
    pool = {
        "demo_ascension_calculator": fake_tb,
        "demo_image_generator": other_tb,
        "demo_admin_recheck": admin_tb,
    }
    monkeypatch.setattr(tool_lexical, "_INDEX", tool_lexical.ToolBM25Index())

    class _DeadEmbedder:
        async def aembed_query(self, _text: str) -> list[float]:
            return [0.1, 0.2]

    class _DeadQdrant:
        async def query_points(self, **_kw: object) -> object:
            raise QdrantTransportError("qdrant down")

    monkeypatch.setattr(rag_base, "embedding_model", _DeadEmbedder())
    monkeypatch.setattr(rag_base, "client", _DeadQdrant())
    monkeypatch.setattr(rag_tools, "get_all_tools", lambda: pool)
    monkeypatch.setattr(rag_tools, "get_registered_tools", lambda: {"common": pool})

    # 冷启动先由普通用户触发 ensure_index，不得污染全局 BM25 索引，后续管理员仍可搜到高权限工具
    for query in ("角色突破材料缺口", "ascension gap"):
        hits = asyncio.run(rag_tools.search_tools(query, limit=5, rerank=False, user_pm=6))
        assert hits and hits[0].name == "demo_ascension_calculator"
        assert all(t.name != "demo_admin_recheck" for t in hits)

    admin_hits = asyncio.run(rag_tools.search_tools("管理员重签", limit=5, rerank=False, user_pm=2))
    assert any(t.name == "demo_admin_recheck" for t in admin_hits)
    # 合批可见性按任一发言人放行：批内含主人时管理员工具可见
    from gsuid_core.models import Event

    ev_norm = Event(user_id="100000002", user_pm=6)
    ev_master = Event(user_id="100000001", user_pm=0)
    batch_vis = rag_tools.CallerVisibility.from_events(ev_norm, {1: ev_norm, 2: ev_master})
    assert batch_vis.allows_tool(admin_tb)
    # 稀疏向量 tokenize 保持单字+二元语法向后兼容；工具专用 tokenize_tools 去单字噪声
    assert "图" in tool_lexical.tokenize("画张图吧") and "张图" in tool_lexical.tokenize("画张图吧")
    assert "图" not in tool_lexical.tokenize_tools("画张图吧") and "张图" in tool_lexical.tokenize_tools("画张图吧")
    from gsuid_core.ai_core.entity_index import strip_surfaces
    from gsuid_core.ai_core.interaction_scaffold import build_tool_search_query

    assert strip_surfaces("测试人格，把我也加入自动签到里", ("测试人格",)) == "把我也加入自动签到里"
    assert strip_surfaces("!hello 测试人格", ("测试人格",)) == "!hello"
    assert strip_surfaces("测试人格，", ("测试人格",)) == ""
    assert build_tool_search_query("！把我也加入自动签到里") == "把我也加入自动签到里"
    # MCP 权限热更：召回与执行共用同一实时 pm_resolver，放宽或收紧两端对称生效
    from gsuid_core.ai_core.mcp.startup import _build_mcp_check_func

    live_pm = [0]
    mcp_chk = _build_mcp_check_func(None, "demo_mcp_op", pm_resolver=lambda: live_pm[0])
    assert mcp_chk is not None

    async def _run_mcp_chk() -> tuple[bool, bool]:
        r1 = mcp_chk(ev_norm)
        ok1, _ = r1 if isinstance(r1, tuple) else await r1
        live_pm[0] = 6
        r2 = mcp_chk(ev_norm)
        ok2, _ = r2 if isinstance(r2, tuple) else await r2
        return ok1, ok2

    assert asyncio.run(_run_mcp_chk()) == (False, True)

    # 3. 知识分页：offset+limit 恰为 100 整数倍且仍有剩余时不得过早返回 next_offset=None
    class _ScrollQdrant:
        def __init__(self, total: int) -> None:
            self._rows = [
                ScoredPoint(id=str(i), version=0, score=1.0, payload={"id": str(i), "title": f"条{i}"})
                for i in range(total)
            ]

        async def count(self, **_kw: object) -> CountResult:
            return CountResult(count=len(self._rows))

        async def scroll(
            self,
            *,
            limit: int = 100,
            offset: object = None,
            **_kw: object,
        ) -> tuple[list[ScoredPoint], int | None]:
            start = offset if isinstance(offset, int) else 0
            chunk = self._rows[start : start + limit]
            nxt = start + len(chunk) if start + len(chunk) < len(self._rows) else None
            return chunk, nxt

    for total, offset, limit, expected_len, expected_next in (
        (150, 80, 20, 20, 100),
        (150, 140, 20, 10, None),
        (100, 80, 20, 20, None),
    ):
        monkeypatch.setattr(rag_base, "client", _ScrollQdrant(total))
        page = asyncio.run(get_manual_knowledge_list(source_filter="all", offset=offset, limit=limit))
        assert len(page["list"]) == expected_len and page["next_offset"] == expected_next


def test_cognition_rendering_and_hub_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """认知渲染强弱分层与世界枢纽筛选：直提专名优先展示，其余按顺序落入 extra_titles。"""
    import gsuid_core.ai_core.cognition.hub as hub_mod
    from gsuid_core.ai_core.entity_index import clear_entity_index
    from gsuid_core.ai_core.cognition.nodes import AICogNode
    from gsuid_core.ai_core.cognition.types import CogKind, CogScope, CognitiveHit
    from gsuid_core.ai_core.cognition.facade import render_cognition_block
    from gsuid_core.ai_core.buildin_tools.rag_search import line_pages

    weak_ep = CognitiveHit(
        kind=CogKind.EPISODE,
        id="ep_1",
        title="",
        summary="Commuted by subway to work",
        score=0.4,
        high_confidence=False,
    )
    strong_fact = CognitiveHit(
        kind=CogKind.FACT,
        id="fact_1",
        title="",
        summary="用户偏好地铁通勤",
        score=0.8,
        high_confidence=True,
    )
    weak_rec = CognitiveHit(
        kind=CogKind.RECORD,
        id="rec_1",
        title="",
        summary="无关记录",
        score=0.1,
        high_confidence=False,
    )
    pages = line_pages([strong_fact, weak_ep, weak_rec])
    flat_ids = [h.id for page in pages for h in page]
    assert "ep_1" in flat_ids and "fact_1" in flat_ids and "rec_1" not in flat_ids
    rendered_mixed = render_cognition_block("怎么上班", [strong_fact, weak_ep, weak_rec])
    assert "Commuted by subway to work" in rendered_mixed
    assert "用户偏好地铁通勤" in rendered_mixed
    assert "另有 1 条弱相关" in rendered_mixed
    rendered_only_weak = render_cognition_block("怎么上班", [weak_ep])
    assert "Commuted by subway to work" in rendered_only_weak
    assert "弱相关" not in rendered_only_weak

    async def scenario() -> None:
        from gsuid_core.ai_core.self_cognition import note_applies_to_speaker
        from gsuid_core.ai_core.cognition.types import MEMORY_KINDS
        from gsuid_core.ai_core.cognition.facade import kinds_from_names, strip_speaker_from_query
        from gsuid_core.ai_core.buildin_tools.rag_search import (
            OTHER_PAGE,
            EPISODE_PAGE,
            KNOWLEDGE_CATALOG,
            _CatalogRow,
            format_knowledge_catalog,
        )

        # kinds 分组别名解析、空结果不诱导反复重搜、括号 4 位用户 ID 笔记隔离
        assert MEMORY_KINDS <= kinds_from_names({"memory"})
        assert CogKind.SELF_NOTE in kinds_from_names({"note", "journal"})
        assert "换一种问法重试" not in render_cognition_block("未命中查询", [])
        assert note_applies_to_speaker("测试用户B(2001) 喜欢喝拿铁", "100000001") is False
        assert note_applies_to_speaker("测试用户B(2001) 喜欢喝拿铁", "2001") is True

        # 说话人 ID 与昵称剥离、结构化事实在前且单页受 2000 字帽约束、目录合入单层 untrusted
        assert (
            strip_speaker_from_query("100000001 测试用户A 喜欢喝什么", "100000001", speaker_names=("测试用户A",))
            == "喜欢喝什么"
        )
        assert strip_speaker_from_query("测试用户A", "100000001", speaker_names=("测试用户A",)) == "测试用户A"
        assert (OTHER_PAGE, EPISODE_PAGE, KNOWLEDGE_CATALOG) == (10, 8, 5)
        cat_txt = format_knowledge_catalog(
            [
                _CatalogRow("章节一", "kb_plugin:d1", -1, ("预览A",)),
                _CatalogRow("章节二", "kb_plugin:d2", -1, ("预览B",)),
            ],
            {},
        )
        assert cat_txt.count("<untrusted") == 1 and "章节一" in cat_txt and "章节二" in cat_txt

        # 结构化事实排在对话片段前，单页总字符不超过 5250（整条分页），且 buildin_tools 同步登记 read_handle
        from gsuid_core.ai_core import buildin_tools as _bt

        assert hasattr(_bt, "read_handle") and hasattr(_bt, "list_persisted_outputs")
        big_eps = [
            CognitiveHit(
                kind=CogKind.EPISODE, id=f"ep_big_{i}", title="", summary="甲" * 620, score=0.9, high_confidence=True
            )
            for i in range(12)
        ]
        ordered_pages = line_pages([*big_eps, strong_fact])
        assert ordered_pages and ordered_pages[0][0].id == "fact_1"
        assert len(ordered_pages) >= 2 and all(
            sum(len(h.render_line(i + 1)) for i, h in enumerate(p)) <= 5250 for p in ordered_pages
        )
        # 故事线单页至多让位至少 3 槽给事实/偏好，避免旧故事线占满 OTHER_PAGE=10 挤掉近期事实
        ten_threads = [
            CognitiveHit(
                kind=CogKind.THREAD, id=f"th_{i}", title=f"旧线{i}", summary="摘要", score=0.8, high_confidence=True
            )
            for i in range(10)
        ]
        two_facts = [
            CognitiveHit(
                kind=CogKind.FACT,
                id=f"f_recent_{i}",
                title=f"近期事实{i}",
                summary="",
                score=0.75,
                high_confidence=True,
            )
            for i in range(2)
        ]
        mixed_pages = line_pages([*ten_threads, *two_facts])
        p1_ids = [h.id for h in mixed_pages[0]]
        assert "f_recent_0" in p1_ids and "f_recent_1" in p1_ids and len(p1_ids) == 10
        only_th_pages = line_pages(ten_threads)
        assert len(only_th_pages) == 1 and len(only_th_pages[0]) == 10

        clear_entity_index()
        try:
            import gsuid_core.ai_core.rag.base as rag_base
            import gsuid_core.ai_core.database.models as ai_db_models
            from gsuid_core.ai_core.rag.knowledge import (
                LEGACY_SKILL_DOC_SOURCE,
                purge_legacy_skill_doc_chunks,
            )

            @dataclass
            class _FakeCount:
                count: int

            class _FakePurgeClient:
                def __init__(self, remaining: int) -> None:
                    self.remaining = remaining
                    self.delete_calls = 0

                async def count(self, *, collection_name: str, count_filter: object = None) -> _FakeCount:
                    _ = (collection_name, count_filter)
                    return _FakeCount(self.remaining)

                async def delete(self, *, collection_name: str, points_selector: object = None) -> None:
                    _ = (collection_name, points_selector)
                    self.delete_calls += 1
                    self.remaining = 0

            async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="cog-hub.db"):
                id1 = await AICogNode.upsert(kind=CogKind.ENTITY, ref="world:demo:h1", title="测试专名实体")
                id2 = await AICogNode.upsert(kind=CogKind.ENTITY, ref="world:demo:h2", title="测试词条二")
                id3 = await AICogNode.upsert(kind=CogKind.ENTITY, ref="world:demo:h3", title="测试词条三")
                assert id1 is not None and id2 is not None and id3 is not None

                # CogKind.ENTITY 不再触发二跳盲展世界枢纽，仅 query 直提专名或 KNOWLEDGE 命中才展开
                hits = [
                    CognitiveHit(kind=CogKind.ENTITY, id=f"node_{id2}", title="测试词条二", summary="", score=0.9),
                    CognitiveHit(kind=CogKind.ENTITY, id=f"node_{id3}", title="测试词条三", summary="", score=0.8),
                ]
                shown, extra_titles = await hub_mod._hubs_from_hits(
                    hits, "测试专名实体", scope=CogScope(group_id="", user_id="")
                )
                assert [n.title for n in shown] == ["测试专名实体"]
                assert extra_titles == []

                # 历史 skill_doc 分片启动清理：同步清 SQL 与向量库，保留 manual，二次调用 O(1) 跳过
                monkeypatch.setattr(ai_db_models, "_knowledge_table_ensured", False)
                await ai_db_models.AIKnowledgeChunk.upsert_many(
                    [
                        ai_db_models.AIKnowledgeChunk(
                            id="legacy_skill#0",
                            doc_id="legacy_skill",
                            title="旧技能文档",
                            content="旧版开发文档分片",
                            source=LEGACY_SKILL_DOC_SOURCE,
                            plugin="skills",
                            qdrant_id="qid-legacy-1",
                        ),
                        ai_db_models.AIKnowledgeChunk(
                            id="manual_keep#0",
                            doc_id="manual_keep",
                            title="手动知识",
                            content="需要保留的手动知识",
                            source="manual",
                            plugin="manual",
                            qdrant_id="qid-manual-1",
                        ),
                    ]
                )
                fake_client = _FakePurgeClient(remaining=2)
                monkeypatch.setattr(rag_base, "client", fake_client)
                sql_del, q_del = await purge_legacy_skill_doc_chunks()
                assert (sql_del, q_del) == (1, 2)
                assert fake_client.delete_calls == 1
                assert await ai_db_models.AIKnowledgeChunk.id_set(LEGACY_SKILL_DOC_SOURCE) == set()
                assert await ai_db_models.AIKnowledgeChunk.id_set("manual") == {"manual_keep#0"}
                assert await purge_legacy_skill_doc_chunks() == (0, 0)
                assert fake_client.delete_calls == 1
        finally:
            clear_entity_index()

    asyncio.run(scenario())


def test_mcp_server_http_auth_middleware_and_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """MCP HTTP 开放模式免鉴权、静态 key/动态插件校验器切换与运行态状态接口契约。"""
    from fastmcp import FastMCP
    from starlette.testclient import TestClient

    import gsuid_core.ai_core.mcp.server as mcp_srv
    from gsuid_core.config import core_config
    from gsuid_core.ai_core.mcp.server import (
        BearerTokenAuth,
        _McpRunningConfig,
        _build_http_runtime,
        get_mcp_server_status,
        clear_mcp_token_verifiers,
        _identity_from_access_token,
        register_mcp_token_verifier,
    )
    from gsuid_core.ai_core.configs.ai_config import ai_config, mcp_server_config

    hdrs = {"Accept": "application/json, text/event-stream"}
    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test_client", "version": "1.0"},
        },
    }
    call_body = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "whoami", "arguments": {}}}

    def _make_server() -> FastMCP:
        srv = FastMCP(name="TestGsCore", auth=None)

        @srv.tool()
        def whoami() -> dict[str, object]:
            return _identity_from_access_token()

        return srv

    clear_mcp_token_verifiers()
    try:
        # 1. 开放模式：不带 Authorization 头、带非 Bearer 头、带任意 Bearer 均可 200 匿名通过
        open_app = _build_http_runtime(_make_server(), BearerTokenAuth(api_key=""))._new_http_app()
        with TestClient(open_app) as client:
            assert client.post("/", json=init_body, headers=hdrs).status_code == 200
            call_resp = client.post("/", json=call_body, headers=hdrs)
            assert call_resp.status_code == 200
            assert '"auth":"anonymous"' in call_resp.text and '"user_pm":6' in call_resp.text
            assert (
                client.post("/", json=init_body, headers={**hdrs, "Authorization": "Basic dGVzdA=="}).status_code == 200
            )
            assert (
                client.post("/", json=init_body, headers={**hdrs, "Authorization": "Bearer any-dev-token"}).status_code
                == 200
            )

            # 运行期动态注册插件校验器后立刻转为强制鉴权，注销后恢复开放
            async def _plugin_verifier(token: str) -> dict[str, object] | None:
                if token == "plugin-valid-token":
                    return {"user_id": "100000001", "user_pm": 1}
                return None

            register_mcp_token_verifier(_plugin_verifier)
            try:
                no_hdr = client.post("/", json=init_body, headers=hdrs)
                assert no_hdr.status_code == 401
                assert no_hdr.headers["www-authenticate"] == "Bearer"
                assert no_hdr.content == b""

                bad_tok = client.post("/", json=init_body, headers={**hdrs, "Authorization": "Bearer wrong"})
                assert bad_tok.status_code == 401 and bad_tok.json()["error"] == "invalid_token"

                ok_call = client.post(
                    "/", json=call_body, headers={**hdrs, "Authorization": "Bearer plugin-valid-token"}
                )
                assert ok_call.status_code == 200
                assert '"user_id":"100000001"' in ok_call.text and '"auth":"plugin"' in ok_call.text
            finally:
                clear_mcp_token_verifiers()

            assert client.post("/", json=init_body, headers=hdrs).status_code == 200

        # 2. 静态 api_key 模式：缺头 / 非 Bearer / 错密钥均 401，正确密钥 200 且 user_pm=0
        keyed_app = _build_http_runtime(_make_server(), BearerTokenAuth(api_key="secret-test-key"))._new_http_app()
        with TestClient(keyed_app) as client:
            assert client.post("/", json=init_body, headers=hdrs).status_code == 401
            assert client.post("/", json=init_body, headers={**hdrs, "Authorization": "Basic abc"}).status_code == 401
            assert client.post("/", json=init_body, headers={**hdrs, "Authorization": "Bearer nope"}).status_code == 401
            ok_key = client.post("/", json=call_body, headers={**hdrs, "Authorization": "Bearer secret-test-key"})
            assert ok_key.status_code == 200
            assert '"auth":"api_key"' in ok_key.text and '"user_pm":0' in ok_key.text

        # 3. 运行态状态快照：主服务端口、sse→http 归一、插件校验器计数与 restart_required 判定
        with monkeypatch.context() as mp:
            mp.setattr(core_config, "get_config", lambda k: "8799" if k == "PORT" else "")
            mp.setattr(ai_config.get_config("enable"), "data", True)
            mp.setattr(mcp_server_config.get_config("enable_mcp_server"), "data", True)
            mp.setattr(mcp_server_config.get_config("mcp_server_transport"), "data", "sse")
            mp.setattr(mcp_server_config.get_config("mcp_server_path"), "data", "/api/mcp/")
            mp.setattr(mcp_server_config.get_config("mcp_server_api_key"), "data", "")
            mp.setattr(mcp_srv, "_http_mounted", True)
            mp.setattr(mcp_srv, "_mcp_mount_path", "/api/mcp")
            mp.setattr(mcp_srv, "_exported_tool_count", 12)
            mp.setattr(mcp_srv, "_running_config", _McpRunningConfig(transport="http", path="/api/mcp", api_key=""))

            st_ok = get_mcp_server_status()
            assert st_ok["running"] is True and st_ok["port"] == 8799
            assert st_ok["transport"] == "http" and st_ok["path"] == "/api/mcp"
            assert st_ok["auth_mode"] == "open" and st_ok["restart_required"] is False
            assert st_ok["exported_tool_count"] == 12

            # 修改静态密钥但未重启 → 仍反映运行态 open，且 restart_required=True
            mp.setattr(mcp_server_config.get_config("mcp_server_api_key"), "data", "new-key")
            st_drift = get_mcp_server_status()
            assert st_drift["auth_mode"] == "open" and st_drift["restart_required"] is True
    finally:
        clear_mcp_token_verifiers()
