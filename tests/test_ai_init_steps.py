"""AI 启动序、总开关、插件兼容导出与核心状态机契约测试。"""

from __future__ import annotations

import sys
import asyncio
import importlib
import subprocess
from pathlib import Path
from dataclasses import dataclass

import pytest

import gsuid_core.ai_core.startup as st
from gsuid_core.ai_core import followup_window
from gsuid_core.ai_core.startup import _INIT_STEPS, init_ai_core
from gsuid_core.utils.database.startup import (
    AI_DATABASE_MODEL_MODULES,
    CORE_DATABASE_MODEL_MODULES,
    import_database_models,
)
from gsuid_core.ai_core.followup_window import (
    FollowupWindowState,
    note_hard_trigger,
    record_soft_reply,
    record_gate_silence,
    note_delivery_followup,
    get_followup_window_state,
)
from gsuid_core.ai_core.planning.models import AIAgentTask, TaskNodeRole, classify_task_node_role
from gsuid_core.ai_core.configs.ai_config import ai_config


@dataclass(frozen=True)
class _Flag:
    data: bool


def test_init_steps_and_master_switch_gating(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import httpx

    from gsuid_core.server import _plugin_owner_name
    from gsuid_core.ai_core import register as ai_reg
    from gsuid_core.utils.download_resource.download_file import download

    # 启动拓扑不变量：按步骤函数引用校验（避免耦合中文日志标签）
    step_fns = [fn for _name, fn in _INIT_STEPS]
    assert step_fns[0] is st._init_agent_kits
    assert step_fns.index(st._init_plugin_ai_registers) < step_fns.index(st._init_rag)
    assert step_fns.index(st._init_persona) < step_fns.index(st._init_persona_scope_migration)
    bm25_idx = step_fns.index(st._init_sparse_bm25_migration)
    for dep_fn in (st._init_rag, st._init_memory, st._init_meme):
        assert step_fns.index(dep_fn) < bm25_idx

    monkeypatch.setattr(st, "_AI_CORE_READY", False)
    monkeypatch.setattr(st, "_AI_CORE_INITIALIZING", False)
    monkeypatch.setattr(ai_config, "get_config", lambda _key: _Flag(False))
    called: list[str] = []

    async def _boom() -> None:
        called.append("step")

    monkeypatch.setattr("gsuid_core.ai_core.startup._INIT_STEPS", [("should_not_run", _boom)])
    asyncio.run(init_ai_core())
    assert called == [] and st.is_ai_core_ready() is True

    # @on_ai_register：AI 关闭时不执行；开启后按序执行、失败可重试、成功后幂等、热重载可注销重跑
    reg_hits: list[str] = []
    flaky_calls: list[int] = []
    monkeypatch.setattr(ai_reg, "_AI_REGISTER_HOOKS", [])
    monkeypatch.setattr(ai_reg, "_EXECUTED_AI_REGISTER_HOOKS", [])

    @ai_reg.on_ai_register
    def _sync_hook() -> None:
        reg_hits.append("sync")

    @ai_reg.on_ai_register
    async def _async_hook() -> None:
        reg_hits.append("async")

    @ai_reg.on_ai_register
    def _flaky_hook() -> None:
        flaky_calls.append(1)
        if len(flaky_calls) == 1:
            raise RuntimeError("transient")
        reg_hits.append("flaky_ok")

    assert asyncio.run(ai_reg.run_ai_register_hooks()) == 0 and reg_hits == []

    monkeypatch.setattr(ai_config, "get_config", lambda _key: _Flag(True))
    assert asyncio.run(ai_reg.run_ai_register_hooks()) == 2 and reg_hits == ["sync", "async"]
    assert asyncio.run(ai_reg.run_ai_register_hooks()) == 1 and reg_hits == ["sync", "async", "flaky_ok"]
    assert asyncio.run(ai_reg.run_ai_register_hooks()) == 0

    def _reload_v1() -> None:
        reg_hits.append("reload_v1")

    _reload_v1.__module__ = "gsuid_core.plugins.DemoReload.mod"
    ai_reg.on_ai_register(_reload_v1)
    assert ai_reg.has_pending_ai_register_hooks("DemoReload") is True
    assert asyncio.run(ai_reg.run_ai_register_hooks("DemoReload")) == 1
    assert ai_reg.has_pending_ai_register_hooks("DemoReload") is False
    assert ai_reg.unregister_ai_register_hooks_of_plugin("DemoReload") == 1

    def _reload_v2() -> None:
        reg_hits.append("reload_v2")

    _reload_v2.__module__ = "gsuid_core.plugins.DemoReload.mod"
    ai_reg.on_ai_register(_reload_v2)
    assert ai_reg.has_pending_ai_register_hooks("DemoReload") is True
    assert asyncio.run(ai_reg.run_ai_register_hooks("DemoReload")) == 1
    assert reg_hits[-2:] == ["reload_v1", "reload_v2"]

    # 子进程契约：导入轻量入口与 bot 模块时不拉起重型第三方库或 AI 交付链路
    lazy_import_probes: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
        (
            (
                "gsuid_core.ai_core.gate",
                "gsuid_core.ai_core.configs.ai_config",
                "gsuid_core.utils.image.image_io",
                "gsuid_core.ai_core.register",
                "gsuid_core.ai_core.mcp.transport",
                "gsuid_core.ai_core.session_logger",
                "gsuid_core.ai_core.web_search.date_utils",
                "gsuid_core.ai_core.rag.sparse",
                "gsuid_core.ai_core.control.directive",
                "gsuid_core.ai_core.control.lines",
                "gsuid_core.ai_core.protocol_text",
                "gsuid_core.ai_core.thinking",
                "gsuid_core.utils.download_resource.download_file",
            ),
            (
                "pydantic_ai",
                "fastembed",
                "onnxruntime",
                "jieba",
                "fastmcp",
                "tavily",
                "exa_py",
                "firecrawl",
                "openai",
                "anthropic",
                "httpx",
            ),
        ),
        (
            ("gsuid_core.bot",),
            (
                "pydantic_ai",
                "fastembed",
                "onnxruntime",
                "gsuid_core.ai_core.utils",
                "gsuid_core.ai_core.delivery",
                "gsuid_core.ai_core.delivery_present",
            ),
        ),
        # 独立 i18n CI 仅安装 pytest，conftest.py 顶层绝不能拉起重依赖
        (
            ("tests.conftest",),
            ("sqlmodel", "sqlalchemy", "pydantic_ai", "msgspec", "fastapi", "loguru"),
        ),
    )
    for targets, forbidden in lazy_import_probes:
        probe = (
            f"import sys, importlib; "
            f"[importlib.import_module(m) for m in {targets!r}]; "
            f"leaked = [m for m in {forbidden!r} if m in sys.modules]; "
            f"assert not leaked, f'leaked: {{leaked}}'"
        )
        proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr or proc.stdout

    _assert_ai_off_subprocess_lifecycle()

    # 插件兼容公共重导出契约：外部插件依赖且未被其他单测直接覆盖的 ai_core 公开入口符号
    plugin_compat_exports: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("gsuid_core.ai_core.agent_node", ("compose_plain_session_prompt", "resolve_pack_tool_names")),
        ("gsuid_core.ai_core.agent_run.budget_ctx", ("reset_budget_scope_context", "set_budget_scope_context")),
        (
            "gsuid_core.ai_core.approval",
            (
                "AIApprovalRequest",
                "expire_stale",
                "register_approval_category",
                "resolve",
                "resolve_row",
                "set_full_access_resolver",
                "submit",
            ),
        ),
        ("gsuid_core.ai_core.approval.center", ("ApprovalPayload",)),
        ("gsuid_core.ai_core.buildin_tools.approval_tools", ("ask_user", "ask_user_form")),
        (
            "gsuid_core.ai_core.configs.attribution",
            (
                "AttributionRequest",
                "CallAttribution",
                "default_end_user_id",
                "register_attribution_resolver",
                "resolve_attribution_headers",
                "resolve_attribution_settings",
            ),
        ),
        ("gsuid_core.ai_core.content_guard", ("annotate_untrusted_message_ex",)),
        ("gsuid_core.ai_core.control.lines", ("MSG_SECTION_HEAD",)),
        ("gsuid_core.ai_core.http_agent.capture_bot", ("CaptureBot", "CaptureItem")),
        ("gsuid_core.ai_core.http_agent.config", ("load_http_agent_settings",)),
        ("gsuid_core.ai_core.http_agent.protocol", ("SSE_HEADERS", "encode_comment")),
        (
            "gsuid_core.ai_core.mcp",
            ("register_mcp_event_enricher", "register_mcp_export_filter", "register_mcp_token_verifier"),
        ),
        ("gsuid_core.ai_core.models", ("KnowledgePoint",)),
        ("gsuid_core.ai_core.planning.runtime", ("get_plan_context",)),
        ("gsuid_core.ai_core.register", ("ToolFunc", "ai_entity")),
        ("gsuid_core.ai_core.schema_brief", ("brief_looks_thin", "make_schema_brief")),
        ("gsuid_core.ai_core.trigger_bridge", ("ai_return",)),
        (
            "gsuid_core.ai_core.utils",
            ("SILENCE_MARKERS", "prepare_media_payload", "sanitize_error_for_user", "send_chat_result"),
        ),
        ("gsuid_core.ai_core.wall_clock", ("pause_wall_clock",)),
    )
    for mod_path, attrs in plugin_compat_exports:
        mod = importlib.import_module(mod_path)
        for sym in attrs:
            assert hasattr(mod, sym), f"{mod_path}.{sym}"

    assert _plugin_owner_name("plugins.DemoUID.sub.mod", Path("a/b.py"), "module") == "DemoUID"
    assert _plugin_owner_name("buildin_plugins.core_command.cmd", Path("a/b.py"), "module") == "core_command"
    assert _plugin_owner_name("single_mod", Path("x/demo.py"), "single") == "demo"

    async def _download_with_httpx_v1() -> int | None:
        transport = httpx.MockTransport(lambda _req: httpx.Response(200, content=b"ok-v1"))
        async with httpx.AsyncClient(transport=transport) as v1_client:
            return await download("https://example.invalid/a.bin", tmp_path, "a.bin", sess=v1_client)

    assert asyncio.run(_download_with_httpx_v1()) == 200
    assert (tmp_path / "a.bin").read_bytes() == b"ok-v1"

    from gsuid_core.ai_core.configs import attribution as attr_mod
    from gsuid_core.ai_core.configs.models import normalize_gemini_base_url

    assert normalize_gemini_base_url("https://generativelanguage.googleapis.com") == ""
    assert normalize_gemini_base_url("https://generativelanguage.googleapis.com/v1beta/models") == ""
    assert normalize_gemini_base_url("https://proxy.example/gw/v1beta/models/") == "https://proxy.example/gw"
    assert normalize_gemini_base_url("https://proxy.example/gw/v1beta") == "https://proxy.example/gw"
    assert normalize_gemini_base_url("https://proxy.example/gw/") == "https://proxy.example/gw"

    monkeypatch.setattr(attr_mod, "read_forward_config", lambda _name, _prov="openai": ("raw", ""))
    prev_resolver = attr_mod.get_attribution_resolver()
    attr_mod.register_attribution_resolver(
        lambda req: attr_mod.CallAttribution(
            end_user_id=req.user_id,
            extra_headers={"Authorization": f"Bearer tok-{req.user_id}"},
        )
    )
    try:
        g_settings = attr_mod.resolve_attribution_settings(
            config_full_name="gemini++DemoGemini",
            task_level="high",
            scope=("group_1", "100000001", "bot_1"),
            session_id="sess_1",
            create_by="Test",
        )
        assert g_settings is not None
        assert "openai_user" not in g_settings
        assert "extra_headers" in g_settings
        assert g_settings["extra_headers"] == {"Authorization": "Bearer tok-100000001"}
        assert attr_mod.resolve_attribution_headers(
            config_full_name="gemini++DemoGemini",
            task_level="high",
            scope=("group_1", "100000001", "bot_1"),
            session_id="sess_1",
            create_by="Test",
        ) == {"Authorization": "Bearer tok-100000001"}

        # 请求头组装契约：默认 UA、Google 单一小写 UA、真实配置读写、保留头拦截与实例级亲和 ID 轮换
        from google.genai import _api_client as genai_api_client

        from gsuid_core.ai_core import gs_agent as gs_agent_mod, session_logger as sl_mod
        from gsuid_core.version import __version__ as core_version
        from gsuid_core.ai_core.configs import request_headers as rh_mod
        from gsuid_core.ai_core.agent_run.settle import _build_toolless_fallback_agent
        from gsuid_core.utils.plugins_config.gs_config import ConfigSetManager
        from gsuid_core.ai_core.configs.provider_config_manager import OPENAI_CONFIG_TEMPLATE

        assert rh_mod.CLIENT_USER_AGENT == f"GsCore/{core_version}"
        assert rh_mod.is_valid_session_header_name("CommandCode-Session-Id")
        assert not rh_mod.is_valid_session_header_name("Bad Header\r\n")
        assert not rh_mod.is_valid_session_header_name("CommandCode-Session-Id\r\n")
        assert rh_mod.validate_session_id_header("CommandCode-Session-Id\r\n") is not None
        assert rh_mod.validate_session_id_header("\tx-opencode-session") is not None
        assert rh_mod.validate_session_id_header("  x-opencode-session  ") is None
        assert not rh_mod.is_valid_session_header_name("Authorization")
        assert not rh_mod.is_valid_session_header_name("user-agent")
        assert not rh_mod.is_valid_session_header_name("x-goog-api-key")
        assert not rh_mod.is_valid_session_header_name("x-cmd-zdr")
        assert not rh_mod.is_valid_session_header_name("x-goog-user-project")
        # 漏传亲和 ID 时必须生成随机 ID，而非无盐 hash
        gen1 = rh_mod.format_session_header_value("")
        gen2 = rh_mod.format_session_header_value("")
        assert gen1.startswith("ses_") and len(gen1) == 36 and gen1 != gen2

        # 1) Google GenAI 归一化：折叠大小写 User-Agent 为单一小写 user-agent，防 SDK 双头重复
        g_hdrs = rh_mod.normalize_google_genai_headers({"User-Agent": rh_mod.CLIENT_USER_AGENT, "X-Trace": "t1"})
        assert g_hdrs == {"user-agent": rh_mod.CLIENT_USER_AGENT, "X-Trace": "t1"}
        genai_api_client.append_library_version_headers(g_hdrs)
        ua_keys = [k for k in g_hdrs if k.lower() == "user-agent"]
        assert ua_keys == ["user-agent"] and rh_mod.CLIENT_USER_AGENT in g_hdrs["user-agent"]

        from google import genai as genai_mod
        from google.genai.types import HttpOptions, UploadFileConfig

        from gsuid_core.ai_core.multimodal.gemini_files import upload_media_to_gemini

        seen_genai_headers: list[dict[str, str] | None] = []

        class _StubGenaiUploaded:
            name: str = "files/demo1"
            state: str = "ACTIVE"
            uri: str = "https://generativelanguage.googleapis.com/v1beta/files/demo1"

        class _StubGenaiFiles:
            async def upload(self, *, file: object, config: UploadFileConfig) -> _StubGenaiUploaded:
                _ = file
                http_opts = config.http_options
                hdrs = http_opts.headers if http_opts is not None else None
                seen_genai_headers.append(dict(hdrs) if hdrs is not None else None)
                return _StubGenaiUploaded()

        class _StubGenaiAio:
            files: _StubGenaiFiles = _StubGenaiFiles()

        class _StubGenaiClient:
            def __init__(self, *, api_key: str, http_options: HttpOptions | None = None) -> None:
                _ = api_key
                hdrs = http_options.headers if http_options is not None else None
                seen_genai_headers.append(dict(hdrs) if hdrs is not None else None)
                self.aio: _StubGenaiAio = _StubGenaiAio()

        monkeypatch.setattr(genai_mod, "Client", _StubGenaiClient)
        uri = asyncio.run(
            upload_media_to_gemini(
                b"demo",
                "video/mp4",
                api_key="AIzaDemo",
                headers={"User-Agent": rh_mod.CLIENT_USER_AGENT, "X-Test": "1"},
            )
        )
        assert uri.endswith("/files/demo1") and len(seen_genai_headers) == 2
        for captured in seen_genai_headers:
            assert captured == {"user-agent": rh_mod.CLIENT_USER_AGENT, "X-Test": "1"}

        # 直调 upload_media_to_gemini 未传 headers 时也默认携带 GsCore/<version>
        seen_genai_headers.clear()
        uri2 = asyncio.run(upload_media_to_gemini(b"demo", "video/mp4", api_key="AIzaDemo"))
        assert uri2.endswith("/files/demo1") and len(seen_genai_headers) == 2
        for captured in seen_genai_headers:
            assert captured == {"user-agent": rh_mod.CLIENT_USER_AGENT}

        # 2) 真实 ConfigSetManager 路径：读取合法头、忽略空/非法/保留头、缺配置不落盘
        cfg_dir = tmp_path / "provider_cfgs"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        real_mgr = ConfigSetManager(base_path=cfg_dir, config_template=OPENAI_CONFIG_TEMPLATE, name_suffix="Test")
        real_mgr.get_config("OkCfg").set_config("session_id_header", "x-opencode-session")
        real_mgr.get_config("EmptyCfg").set_config("session_id_header", "")
        real_mgr.get_config("SpacesCfg").set_config("session_id_header", "   ")
        real_mgr.get_config("BadCfg").set_config("session_id_header", "CommandCode-Session-Id:")
        real_mgr.get_config("CtrlCfg").set_config("session_id_header", "x-opencode-session\r\n")
        real_mgr.get_config("ReservedCfg").set_config("session_id_header", "Authorization")
        monkeypatch.setattr(rh_mod, "provider_manager", lambda _p: real_mgr)
        assert rh_mod.read_session_id_header("OkCfg", "openai") == "x-opencode-session"
        assert rh_mod.read_session_id_header("EmptyCfg", "openai") == ""
        assert rh_mod.read_session_id_header("SpacesCfg", "openai") == ""
        assert rh_mod.read_session_id_header("BadCfg", "openai") == ""
        assert rh_mod.read_session_id_header("CtrlCfg", "openai") == ""
        assert rh_mod.read_session_id_header("ReservedCfg", "openai") == ""
        assert rh_mod.read_session_id_header("MissingCfg", "openai") == ""
        assert not (cfg_dir / "MissingCfg.json").exists()

        # 3) forward_end_user_id=off 时仍发 GsCore/<version>；配了 session_id_header 独立发送亲和头
        monkeypatch.setattr(attr_mod, "read_forward_config", lambda _n, _p="openai": ("off", ""))
        plain_settings = rh_mod.resolve_model_request_settings(
            config_full_name="openai++EmptyCfg",
            task_level="high",
            scope=("group_1", "100000001", "bot_1"),
            session_id="bot:onebot:100000001:group:group_1",
            create_by="Chat",
        )
        assert "extra_headers" in plain_settings
        assert plain_settings["extra_headers"] == {"User-Agent": rh_mod.CLIENT_USER_AGENT}

        unicode_sid = "测试机器人:测试群:" + ("测试内容" * 40)
        s_a1 = rh_mod.resolve_model_request_settings(
            config_full_name="openai++OkCfg",
            task_level="high",
            scope=None,
            session_id=unicode_sid,
            create_by="Chat",
            session_affinity_id="ses_0123456789abcdef0123456789abcdef",
        )
        assert "extra_headers" in s_a1
        hdrs_a1 = s_a1["extra_headers"]
        assert hdrs_a1["User-Agent"] == rh_mod.CLIENT_USER_AGENT
        assert hdrs_a1["x-opencode-session"] == "ses_0123456789abcdef0123456789abcdef"

        # 4) 同时启用 session_id_header + 归属解析器：深合并保留双头并按大小写无关覆写 User-Agent
        real_mgr.get_config("CmdCfg").set_config("session_id_header", "CommandCode-Session-Id")
        monkeypatch.setattr(attr_mod, "read_forward_config", lambda _n, _p="openai": ("raw", ""))
        attr_mod.register_attribution_resolver(
            lambda req: attr_mod.CallAttribution(
                end_user_id=req.user_id,
                extra_headers={"Authorization": f"Bearer tok-{req.user_id}", "user-agent": "HostGW/2.0"},
            )
        )
        merged_settings = rh_mod.resolve_model_request_settings(
            config_full_name="openai++CmdCfg",
            task_level="high",
            scope=("group_1", "100000001", "bot_1"),
            session_id="sess_1",
            create_by="Chat",
            session_affinity_id="ses_abcdef0123456789abcdef0123456789",
        )
        assert "extra_headers" in merged_settings
        merged_hdrs = merged_settings["extra_headers"]
        assert merged_hdrs["Authorization"] == "Bearer tok-100000001"
        assert merged_hdrs["user-agent"] == "HostGW/2.0"
        assert "User-Agent" not in merged_hdrs
        assert merged_hdrs["CommandCode-Session-Id"] == "ses_abcdef0123456789abcdef0123456789"
        assert ("openai_user", "100000001") in merged_settings.items()

        # 5) 真实 GsCoreAIAgent 实例生命周期：1h 内重建/清历史立即换新亲和 ID，且兜底收口 Agent 同带双头
        monkeypatch.setattr(attr_mod, "read_forward_config", lambda _n, _p="openai": ("off", ""))
        monkeypatch.setattr(sl_mod, "AI_SESSION_LOGS_PATH", tmp_path / "sess_logs")
        monkeypatch.setattr(sl_mod, "AI_SUBAGENT_LOGS_PATH", tmp_path / "sub_logs")
        monkeypatch.setattr(gs_agent_mod, "get_model_for_task", lambda _lvl, _tk=None: None)
        monkeypatch.setattr(gs_agent_mod, "get_config_name_for_task", lambda _lvl, _tk=None: "openai++CmdCfg")
        monkeypatch.setattr(gs_agent_mod, "get_model_fingerprint_for_task", lambda _lvl, _tk=None: "fp")

        shared_sid = "bot:onebot:100000001:group:group_1"
        agent1 = gs_agent_mod.GsCoreAIAgent(session_id=shared_sid, create_by="Chat")
        try:
            aff1 = agent1._session_affinity_id_for("openai++CmdCfg")
            aff_backup = agent1._session_affinity_id_for("anthropic++BackupCfg")
            assert aff1.startswith("ses_") and aff1.isascii() and len(aff1) == 36
            assert aff_backup.startswith("ses_") and aff_backup != aff1
            assert agent1._session_affinity_id_for("openai++CmdCfg") == aff1
            fb_agent = _build_toolless_fallback_agent(agent1)
            fb_settings = fb_agent.model_settings
            assert isinstance(fb_settings, dict) and "extra_headers" in fb_settings
            fb_hdrs = fb_settings["extra_headers"]
            assert fb_hdrs["User-Agent"] == rh_mod.CLIENT_USER_AGENT
            assert fb_hdrs["CommandCode-Session-Id"] == aff1

            rotated = agent1.rotate_session_affinity_id()
            assert rotated != aff1 and rotated.startswith("ses_")
            assert agent1._session_affinity_id_for("anthropic++BackupCfg") != aff_backup
        finally:
            agent1._session_logger.close()

        # 模拟 1 小时内 coreclear/切人格后重建同 session_id 的新实例：日志可续写但亲和 ID 必换新
        agent2 = gs_agent_mod.GsCoreAIAgent(session_id=shared_sid, create_by="Chat")
        try:
            assert agent2._session_affinity_id_for("openai++CmdCfg") != aff1
            assert agent2._session_affinity_id_for("openai++CmdCfg") != rotated
        finally:
            agent2._session_logger.close()
    finally:
        if prev_resolver is None:
            attr_mod.unregister_attribution_resolver()
        else:
            attr_mod.register_attribution_resolver(prev_resolver)

    for ai_enabled in (False, True):
        imported: list[str] = []

        def _fake_flag(_key: str, _v: bool = ai_enabled) -> _Flag:
            return _Flag(_v)

        def _fake_import(name: str, _acc: list[str] = imported) -> object:
            _acc.append(name)
            return object()

        with monkeypatch.context() as mp_db:
            mp_db.setattr(ai_config, "get_config", _fake_flag)
            mp_db.setattr(importlib, "import_module", _fake_import)
            import_database_models()
        assert imported[: len(CORE_DATABASE_MODEL_MODULES)] == list(CORE_DATABASE_MODEL_MODULES)
        if ai_enabled:
            assert set(AI_DATABASE_MODEL_MODULES).issubset(imported)
        else:
            assert imported == list(CORE_DATABASE_MODEL_MODULES)
            assert not any(m in imported for m in AI_DATABASE_MODEL_MODULES)

    _assert_ai_off_hard_gates(monkeypatch, tmp_path)


def _assert_ai_off_subprocess_lifecycle() -> None:
    """子进程契约：AI 关闸冷启（含 init_ai_core）+ 热路径 + 关机零重依赖、零 AI 表、零 AI 任务。"""
    ai_off_lifecycle_probe = """
import asyncio, base64, sys
from gsuid_core.ai_core.configs.ai_config import ai_config
orig_get = ai_config.get_config
class _Off:
    data = False
ai_config.get_config = lambda k, *a, **kw: _Off() if k == "enable" else orig_get(k, *a, **kw)
from gsuid_core.ai_core.heavy_import_gate import install_ai_off_heavy_gate
install_ai_off_heavy_gate()
from gsuid_core.bot import Bot, _Bot
from gsuid_core.server import GsServer, core_shutdown_execute
from gsuid_core.ai_core.startup import init_ai_core
from gsuid_core.ai_core.relationship.migration import migrate_user_favorability
from gsuid_core.handler import handle_event
from gsuid_core.utils.database.startup import trans_adapter, import_database_models
from gsuid_core.app_life import app
from gsuid_core.webconsole.setup_frontend import _import_webconsole_apis
_import_webconsole_apis()
gss = GsServer()
for name in ("core_command", "gs_test"):
    p = gss.resolve_plugin_path(name)
    if p is not None:
        mods = gss.load_plugin(p, False)
        if isinstance(mods, list):
            gss._import_module_list(mods)
from gsuid_core.http_trace_middleware import is_http_trace_excluded
assert is_http_trace_excluded("/api/auth/me", "GET") is True
assert is_http_trace_excluded("/api/mcp", "POST") is True
from gsuid_core.ai_core.command_aside.capture import (
    current_command_key,
    run_with_command_key,
    trigger_command_key,
)
from gsuid_core.ai_core.history_format import outbound_history_fields
from gsuid_core.ai_core.persona.speaking_ctx import get_speaking_persona
from gsuid_core.ai_core.proactive.dm_lease import revoke_dm_lease
from gsuid_core.ai_core.session_logger import clean_old_session_logs
assert clean_old_session_logs(0) == 0
from gsuid_core.models import Event, MessageReceive
from gsuid_core.segment import MessageSegment
from gsuid_core.sv import SV
from gsuid_core.utils.plugins_update.reload_plugin import _clean_plugin_agent_state
from gsuid_core.buildin_plugins.core_command.core_ai_control import (
    _reset_target_ai_sessions,
    clear_ai_session,
)
ev_off = Event(
    bot_id="onebot", bot_self_id="100000000", user_id="100000001",
    group_id="group_1", user_type="group", WS_BOT_ID="ws_off",
)
off_sent: list[str] = []
class _OffBot(Bot):
    async def send(self, message: object, *args: object, **kwargs: object) -> None:
        _ = args, kwargs
        off_sent.append(str(message))
    async def t(self, text: str, **kwargs: object) -> str:
        return text.format(**kwargs) if kwargs else text
seen_cmd_keys: list[str] = []
sv_off = SV("AiOffCmdProbe")
@sv_off.on_fullmatch("ai_off_probe_cmd", block=True)
async def _probe_cmd(bot: Bot, ev: Event) -> None:
    _ = bot, ev
    seen_cmd_keys.append(current_command_key())
_png_1x1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgAAAAAgAB4iG8MwAAAABJRU5ErkJggg=="
)
async def _check_cmd_key() -> str:
    return current_command_key()
async def _main() -> None:
    await migrate_user_favorability()
    await init_ai_core()
    assert await run_with_command_key(_check_cmd_key(), "demo:cmd#1") == "demo:cmd#1"
    assert current_command_key() == ""
    await clear_ai_session(_OffBot(_Bot("ws_off"), ev_off), ev_off)
    assert off_sent == ["✅ [Core AI控制] 已清空当前会话历史。"]
    _reset_target_ai_sessions(ev_off.session_id, "group_1", is_private=False, persona_name="DemoPersona")
    ws_off = _Bot("ws_off")
    msg = MessageReceive(
        bot_id="onebot", bot_self_id="100000000", msg_id="m_off_1",
        user_type="group", group_id="group_1", user_id="100000001",
        content=[MessageSegment.text("ai_off_probe_cmd")],
    )
    await handle_event(ws_off, msg)
    task_ctx = ws_off.queue.get_nowait()
    await task_ctx.coro
    assert len(seen_cmd_keys) == 1 and "_probe_cmd#" in seen_cmd_keys[0]
    assert current_command_key() == ""
    await ws_off.target_send(
        MessageSegment.image(_png_1x1), "group", "group_1", "onebot", "100000000", "",
        extra_metadata={"speech_channel": "plugin_broadcast"},
    )
    while not ws_off.queue.empty():
        ws_off.queue.get_nowait().coro.close()
    _clean_plugin_agent_state("DemoReloadOff")
    await core_shutdown_execute()
asyncio.run(_main())
from sqlmodel import SQLModel
import_database_models()
forbidden_3rd = (
    "pydantic_ai", "openai", "anthropic", "google.genai", "fastembed", "onnxruntime",
    "qdrant_client", "sklearn", "jieba", "fastmcp", "mcp", "tavily", "exa_py",
    "firecrawl", "genai_prices", "pydantic_monty", "json_repair", "markdownify", "httpx",
)
leaked_3rd = [m for m in forbidden_3rd if m in sys.modules]
assert not leaked_3rd, f"leaked_3rd: {leaked_3rd}"
forbidden_ai = (
    "gsuid_core.ai_core.handle_ai", "gsuid_core.ai_core.gs_agent",
    "gsuid_core.ai_core.buildin_tools", "gsuid_core.ai_core.mcp.server",
    "gsuid_core.ai_core.command_aside.runner", "gsuid_core.ai_core.http_agent.runtime",
    "gsuid_core.ai_core.session_registry", "gsuid_core.ai_core.rag.base",
    "gsuid_core.ai_core.memory.ingestion.multimodal",
)
leaked_ai = [m for m in forbidden_ai if m in sys.modules]
assert not leaked_ai, f"leaked_ai: {leaked_ai}"
ai_tables = sorted(t for t in SQLModel.metadata.tables if t.startswith("ai") or t == "userfavorability")
assert not ai_tables, f"leaked_ai_tables: {ai_tables}"
from gsuid_core.aps import scheduler
ai_jobs = [f"{j.func.__module__}.{j.func.__qualname__}" for j in scheduler.get_jobs() if "ai_core" in j.func.__module__]
assert not ai_jobs, f"leaked_ai_jobs: {ai_jobs}"
"""
    off_proc = subprocess.run(
        [sys.executable, "-c", ai_off_lifecycle_probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert off_proc.returncode == 0, f"{off_proc.stdout}\n{off_proc.stderr}"


def _assert_ai_off_hard_gates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """AI 总开关硬闸与热关防逃逸回归：出站钩子、重试透传、故障切换、多模态与 Vertex 探测分离。"""
    from dataclasses import dataclass

    import httpx2
    import pydantic_ai.providers.google_cloud as gc_mod
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    from gsuid_core.bot import Bot, _Bot
    from gsuid_core.models import Event
    from gsuid_core.ai_core import (
        gs_agent as gs_agent_mod2,
        web_fetch as web_fetch_mod,
        session_logger as session_logger_mod,
        image_understand as img_understand_pkg,
        session_registry as session_registry_mod,
    )
    from gsuid_core.ai_core.gate import AIDisabledError, is_ai_enabled, is_module_loaded, require_ai_enabled
    from gsuid_core.ai_core.configs import models as models_mod
    from gsuid_core.ai_core.web_fetch import fetch_webpage_as_markdown
    from gsuid_core.ai_core.mcp.client import MCPClient
    from gsuid_core.ai_core.statistics import statistics_manager
    from gsuid_core.ai_core.web_search import search as web_search_mod
    from gsuid_core.ai_core.rag.reranker import RemoteRerankerProvider, get_reranker
    from gsuid_core.ai_core.rag.embedding import factory as emb_factory
    from gsuid_core.utils.resource_manager import RM
    from gsuid_core.ai_core.mcp.bind_command import _verify_and_store
    from gsuid_core.ai_core.memory.ingestion import multimodal as mm_mod
    from gsuid_core.ai_core.web_search.search import web_search, web_search_with_context
    from gsuid_core.ai_core.mcp.config_manager import MCPConfig
    from gsuid_core.ai_core.mcp.mcp_tool_caller import call_mcp_tool
    from gsuid_core.ai_core.rag.embedding.openai import OpenAIEmbeddingProvider
    from gsuid_core.ai_core.image_understand.understand import understand_image
    from gsuid_core.buildin_plugins.core_command.core_ai_control import (
        clear_ai_session,
        run_ephemeral_agent,
    )

    assert is_module_loaded("gsuid_core.ai_core.gate") is True
    assert is_module_loaded("gsuid_core.ai_core._definitely_missing_mod") is False

    with monkeypatch.context() as mp_off:
        mp_off.setitem(sys.modules, "gsuid_core.ai_core._neg_cache_mod", None)
        assert is_module_loaded("gsuid_core.ai_core._neg_cache_mod") is False
        mp_off.setattr(ai_config, "get_config", lambda _key: _Flag(False))
        assert is_ai_enabled() is False
        with pytest.raises(AIDisabledError) as cap_exc:
            require_ai_enabled("demo_cap")
        assert cap_exc.value.capability == "demo_cap" and isinstance(cap_exc.value, RuntimeError)

        for model_call in (
            lambda: models_mod.get_model_by_full_name("openai++DemoCfg"),
            lambda: models_mod.get_model_for_task("high"),
            lambda: models_mod.get_openai_model_by_name("DemoCfg"),
            lambda: models_mod.get_anthropic_chat_model_by_name("DemoCfg"),
            lambda: models_mod.get_gemini_model_by_name("DemoCfg"),
            lambda: models_mod.get_vertex_model_by_name("DemoCfg"),
        ):
            with pytest.raises(AIDisabledError):
                model_call()

        # Vertex 模型探测走一次性客户端，在 AI 关闭时可用且不污染全局推理池
        @dataclass
        class _VtxItem:
            name: str

        class _VtxPager:
            page: list[_VtxItem] = [_VtxItem(name="publishers/google/models/gemini-2.5-flash")]

            async def next_page(self) -> None:
                raise IndexError

        class _VtxModels:
            async def list(self, **_kw: object) -> _VtxPager:
                return _VtxPager()

        class _VtxAio:
            models: _VtxModels = _VtxModels()

        class _VtxClient:
            aio: _VtxAio = _VtxAio()

        probe_clients: list[object] = []

        class _StubGCProvider:
            def __init__(self, **kwargs: object) -> None:
                probe_clients.append(kwargs["http_client"] if "http_client" in kwargs else None)
                self.client: _VtxClient = _VtxClient()

        mp_off.setattr(gc_mod, "GoogleCloudProvider", _StubGCProvider)
        models_mod.reset_shared_model_http_client("vertex", "__probe__")
        assert asyncio.run(models_mod.list_vertex_models(auth_mode="api_key", api_key="vx-off")) == ["gemini-2.5-flash"]
        assert ("vertex", "__probe__") not in models_mod._MODEL_HTTPX2_CLIENTS
        assert isinstance(probe_clients[-1], httpx2.AsyncClient)

        # 共享 LLM HTTP 连接池请求钩子必须在发包前拦截（即使已持有旧模型实例）
        llm_v2_client = models_mod._shared_model_httpx2_client("openai", "_off_hook_probe")
        llm_v1_client = models_mod._shared_model_http_client("gemini", "_off_hook_probe")
        try:
            with pytest.raises(AIDisabledError):
                models_mod.make_anthropic_model(
                    "claude-test",
                    None,
                    api_key="ak-off",
                    base_url="https://api.example.invalid",
                    http_client=llm_v2_client,
                )
            with pytest.raises(AIDisabledError):
                asyncio.run(
                    llm_v2_client.post("https://api.example.invalid/v1/chat/completions", json={"messages": []})
                )
            with pytest.raises(AIDisabledError):
                asyncio.run(llm_v1_client.post("https://api.example.invalid/v1beta/models", json={"contents": []}))
        finally:
            models_mod.reset_shared_model_http_client("openai", "_off_hook_probe")
            models_mod.reset_shared_model_http_client("gemini", "_off_hook_probe")

        mp_off.setattr(emb_factory, "_provider", object())
        with pytest.raises(AIDisabledError):
            emb_factory.get_embedding_provider()
        cached_oai_emb = OpenAIEmbeddingProvider("https://api.example.invalid/v1", "sk-off", "text-embedding-3-small")
        with pytest.raises(AIDisabledError):
            cached_oai_emb.embed_sync(["测试文本"])
        with pytest.raises(AIDisabledError):
            asyncio.run(cached_oai_emb.embed(["测试文本"]))
        with pytest.raises(AIDisabledError):
            cached_oai_emb.embed_image_sync([b"img"])
        with pytest.raises(AIDisabledError):
            asyncio.run(cached_oai_emb.embed_image([b"img"]))

        assert get_reranker() is None
        cached_rr = RemoteRerankerProvider("https://api.example.invalid/v1", "sk-off", "rerank-v1")
        with pytest.raises(AIDisabledError):
            cached_rr.rerank("测试查询", ["文档1"])

        with pytest.raises(AIDisabledError):
            asyncio.run(understand_image("https://example.com/demo.png"))
        with pytest.raises(AIDisabledError):
            asyncio.run(web_search("测试查询"))
        with pytest.raises(AIDisabledError):
            asyncio.run(web_search_with_context("测试查询"))
        with pytest.raises(AIDisabledError):
            asyncio.run(fetch_webpage_as_markdown("https://example.com/page"))
        with pytest.raises(AIDisabledError):
            asyncio.run(call_mcp_tool("demo - tool", {}))
        cached_mcp = MCPClient(name="demo", transport="streamable_http", url="https://mcp.example.invalid/mcp")
        with pytest.raises(AIDisabledError):
            asyncio.run(cached_mcp.call_tool("demo_tool", {}))

        # 已存在的 Agent 在热关总开关后不得发起推理、单次重试或重写调用
        mp_off.setattr(session_logger_mod, "AI_SESSION_LOGS_PATH", tmp_path / "off_sess")
        mp_off.setattr(session_logger_mod, "AI_SUBAGENT_LOGS_PATH", tmp_path / "off_sub")
        existing_agent = gs_agent_mod2.GsCoreAIAgent(
            openai_chat_model=OpenAIChatModel("test-offline", provider=OpenAIProvider(api_key="test")),
            session_id="ws:onebot:100000000:group:group_1",
            create_by="Chat",
        )
        try:
            with pytest.raises(AIDisabledError):
                asyncio.run(existing_agent.run("测试消息"))
            with pytest.raises(AIDisabledError):
                asyncio.run(existing_agent._execute_run_once("测试单次消息"))
            with pytest.raises(AIDisabledError):
                asyncio.run(existing_agent._lightweight_text_rewrite("重写请求"))
        finally:
            existing_agent._session_logger.close()

        # 广播读图与多模态 Worker 在 AI 关闭时不得启动，且 _process 首行拦截（含 known_desc）
        mp_off.setattr(mm_mod, "_worker", None)
        mm_mod.start_multimodal_worker()
        assert mm_mod.get_multimodal_worker() is None
        assert (
            mm_mod.enqueue_read_image_digest(
                session_id="ws:onebot:100000000:group:group_1",
                group_id="group_1",
                speaker_id="100000000",
                bot_self_id="100000000",
                image_id="img_abcdef01",
                image_url="https://example.com/broadcast.png",
            )
            is False
        )
        assert mm_mod.get_multimodal_worker() is None
        assert (
            mm_mod.submit_image_observation(
                ["https://example.com/msg.png"],
                speaker_id="100000001",
                group_id="group_1",
                bot_self_id="100000000",
                observer_blacklist=[],
            )
            == 0
        )
        understand_calls = 0
        pin_calls = 0

        async def _spy_understand(*_args: object, **_kwargs: object) -> str:
            nonlocal understand_calls
            understand_calls += 1
            return "should_not_be_called"

        async def _spy_pin(*_args: object, **_kwargs: object) -> bool:
            nonlocal pin_calls
            pin_calls += 1
            return True

        mp_off.setattr(img_understand_pkg, "understand_image", _spy_understand)
        mp_off.setattr(RM, "pin_group_image", _spy_pin)
        mm_worker = mm_mod.ImageUnderstandWorker()
        asyncio.run(
            mm_worker._process(
                mm_mod.MultimodalRecord(
                    image_url="https://example.com/queued.png",
                    speaker_id="100000001",
                    group_id="group_1",
                    bot_self_id="100000000",
                    message_type="group_msg",
                    observer_blacklist=[],
                    session_id="ws:onebot:100000000:group:group_1",
                    image_id="img_abcdef01",
                    raw_bytes=b"png-bytes",
                    known_desc="一段足够长的已知图片摘要用于验证不会绕过关闸落盘或入记忆",
                )
            )
        )
        assert understand_calls == 0 and pin_calls == 0

        # 热关后 corebtw 拒绝临时 Agent、mcp绑定 拒绝验活，coreclear 仍能清掉已驻留会话
        sent_msgs: list[str] = []

        class _StubControlBot(Bot):
            async def send(self, message: object, *args: object, **kwargs: object) -> None:
                _ = args, kwargs
                sent_msgs.append(str(message))

            async def t(self, text: str, **kwargs: object) -> str:
                return text.format(**kwargs) if kwargs else text

        ev_ctrl = Event(
            bot_id="onebot",
            bot_self_id="100000000",
            user_id="100000001",
            group_id="group_1",
            user_type="group",
            WS_BOT_ID="ws_test",
            text="帮我总结一下",
        )
        ctrl_bot = _StubControlBot(_Bot("ws_test"), ev_ctrl)
        asyncio.run(run_ephemeral_agent(ctrl_bot, ev_ctrl))
        assert len(sent_msgs) == 1 and "AI 总开关已关闭" in sent_msgs[0]

        reset_reasons: list[str] = []
        reg = session_registry_mod.get_ai_session_registry()
        hot_agent = gs_agent_mod2.GsCoreAIAgent(
            openai_chat_model=OpenAIChatModel("test-offline", provider=OpenAIProvider(api_key="test")),
            session_id=ev_ctrl.session_id,
            create_by="Chat",
        )
        orig_reset = hot_agent._session_logger.log_history_reset

        def _spy_reset(
            reason: session_logger_mod.HistoryResetReason,
            extra: dict[str, object] | None = None,
        ) -> None:
            reset_reasons.append(reason)
            orig_reset(reason, extra)

        mp_off.setattr(hot_agent._session_logger, "log_history_reset", _spy_reset)
        reg.set_ai_session(ev_ctrl.session_id, hot_agent)
        try:
            asyncio.run(clear_ai_session(ctrl_bot, ev_ctrl))
            assert reset_reasons == ["user_clear"]
            assert reg.get_ai_session(ev_ctrl.session_id) is None
            assert len(sent_msgs) == 2 and "并重置当前 AI Session" in sent_msgs[1]
        finally:
            reg.remove_ai_session(ev_ctrl.session_id)

        mcp_list_calls = 0

        async def _spy_list_tools(self: MCPClient) -> list[object]:
            _ = self
            nonlocal mcp_list_calls
            mcp_list_calls += 1
            return []

        mp_off.setattr(MCPClient, "list_tools", _spy_list_tools)
        asyncio.run(
            _verify_and_store(
                ctrl_bot,
                ev_ctrl,
                MCPConfig(name="DemoMCP", transport="streamable_http", url="https://mcp.example.invalid/mcp"),
                "demo_mcp",
                {"TOKEN": "dummy"},
            )
        )
        assert mcp_list_calls == 0 and len(sent_msgs) == 3 and "AI 总开关已关闭" in sent_msgs[2]

    # 回合中途热关：_execute_run 不得吞异常重试/记错；web_search/web_fetch 不得切下一付费源
    @dataclass
    class _LiveFlag:
        data: bool

    with monkeypatch.context() as mp_hot:
        live_flag = _LiveFlag(True)
        orig_ai_get = ai_config.get_config
        mp_hot.setattr(ai_config, "get_config", lambda k: live_flag if k == "enable" else orig_ai_get(k))
        mp_hot.setattr(session_logger_mod, "AI_SESSION_LOGS_PATH", tmp_path / "hot_sess")
        mp_hot.setattr(session_logger_mod, "AI_SUBAGENT_LOGS_PATH", tmp_path / "hot_sub")

        mid_agent = gs_agent_mod2.GsCoreAIAgent(
            openai_chat_model=OpenAIChatModel("test-offline", provider=OpenAIProvider(api_key="test")),
            session_id="ws:onebot:100000000:group:group_hot",
            create_by="Chat",
        )
        run_attempts = 0
        err_records: list[str] = []
        emit_start = False

        async def _raise_disabled_mid_run(*_args: object, **_kwargs: object) -> object:
            nonlocal run_attempts
            run_attempts += 1
            if emit_start:
                mid_agent._session_logger.log_run_start()
            live_flag.data = False
            raise AIDisabledError("llm_request")

        def _spy_record_err(*_args: object, **kwargs: object) -> None:
            err_records.append(str(kwargs["error_type"] if "error_type" in kwargs else "err"))

        def _run_end_entries() -> int:
            return sum(1 for entry in mid_agent._session_logger.entries if entry["type"] == "run_end")

        mp_hot.setattr(mid_agent, "_execute_run_once", _raise_disabled_mid_run)
        mp_hot.setattr(statistics_manager, "record_error", _spy_record_err)
        try:
            # 未写 run_start 前即被热关（如重试间隔内关闭）：不得写孤立 run_end
            with pytest.raises(AIDisabledError):
                asyncio.run(mid_agent._execute_run("开跑前热关测试"))
            assert run_attempts == 1 and not err_records and _run_end_entries() == 0

            # 已写 run_start 后中途热关：仅闭合一次 run_end 且不重试/不记错
            live_flag.data = True
            emit_start = True
            with pytest.raises(AIDisabledError):
                asyncio.run(mid_agent._execute_run("中途热关测试"))
            assert run_attempts == 2 and not err_records and _run_end_entries() == 1
            mid_agent._session_logger.log_run_end()
            assert _run_end_entries() == 1
        finally:
            mid_agent._session_logger.close()

        # web_search / web_search_with_context / web_fetch 源 1 失败后热关，绝不切到源 2
        for search_fn in (web_search, web_search_with_context):
            live_flag.data = True
            seen_search_providers: list[str] = []

            async def _fail_first_then_off(provider: str, _q: str, _mr: int | None, *, with_context: bool) -> object:
                _ = with_context
                seen_search_providers.append(provider)
                live_flag.data = False
                raise RuntimeError("provider1 failed")

            mp_hot.setattr(web_search_mod, "_get_lb_strategy", lambda: "error_switch")
            mp_hot.setattr(web_search_mod, "_build_provider_chain", lambda: ["AnySearch", "Tavily"])
            mp_hot.setattr(web_search_mod, "_prioritize_healthy", lambda c: list(c))
            mp_hot.setattr(web_search_mod, "_invoke_provider", _fail_first_then_off)
            with pytest.raises(AIDisabledError):
                asyncio.run(search_fn("热关切换测试"))
            assert seen_search_providers == ["AnySearch"]

        live_flag.data = True
        seen_fetch_providers: list[str] = []

        async def _fail_fetch_then_off(provider: str, _url: str, _to: object, _ml: object, _mmd: object) -> str:
            seen_fetch_providers.append(provider)
            live_flag.data = False
            raise ValueError("provider1 fetch failed")

        mp_hot.setattr(web_fetch_mod, "_webfetch_lb_strategy", lambda: "error_switch")
        mp_hot.setattr(web_fetch_mod, "_build_fetch_chain", lambda: ["Jina", "local"])
        mp_hot.setattr(web_fetch_mod, "_invoke_fetch_provider", _fail_fetch_then_off)
        with pytest.raises(AIDisabledError):
            asyncio.run(fetch_webpage_as_markdown("https://example.com/hot-off"))
        assert seen_fetch_providers == ["Jina"]


def test_state_machine_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kanban 节点角色与续聊窗口状态机契约。"""
    root_node = AIAgentTask(goal="测试根任务", node_kind="root")
    assert classify_task_node_role(root_node, children_count=2) == TaskNodeRole.AGGREGATE_ROOT
    leaf_node = AIAgentTask(goal="测试叶子根", node_kind="root", agent_profile="research_agent")
    assert classify_task_node_role(leaf_node, children_count=0) == TaskNodeRole.LEAF_ROOT
    rec_sub = AIAgentTask(goal="测试周期子任务", node_kind="subtask", recurring_trigger="every 1h")
    assert classify_task_node_role(rec_sub) == TaskNodeRole.RECURRING_SUBTASK_TEMPLATE

    now = 100.0
    monkeypatch.setattr(followup_window.time, "time", lambda: now)
    fw_sid = "ws:onebot:100000000:group:group_1"
    fw_uid = "100000001"

    def _clear_window() -> None:
        for _ in range(followup_window.FOLLOWUP_SILENCE_CLOSE_LIMIT):
            record_gate_silence(fw_sid, fw_uid)

    _clear_window()
    try:
        note_hard_trigger(fw_sid, fw_uid, 30, 120)
        now = 105.0
        assert get_followup_window_state(fw_sid, fw_uid, 30, 120, max_replies=2) == FollowupWindowState.ACTIVE
        # 软回复推进空闲窗但不重置 soft_replies，达上限返回 True
        now = 125.0
        assert record_soft_reply(fw_sid, fw_uid, max_replies=2) is False
        now = 150.0
        assert get_followup_window_state(fw_sid, fw_uid, 30, 120, max_replies=2) == FollowupWindowState.ACTIVE
        assert record_soft_reply(fw_sid, fw_uid, max_replies=2) is True
        assert (
            get_followup_window_state(fw_sid, fw_uid, 30, 120, max_replies=2) == FollowupWindowState.REPLY_CAP_REACHED
        )

        # 连续 3 次静默关窗（前 2 次不关，第 3 次关窗返回 True）
        note_hard_trigger(fw_sid, fw_uid, 30, 120)
        assert record_gate_silence(fw_sid, fw_uid) is False
        assert record_gate_silence(fw_sid, fw_uid) is False
        assert get_followup_window_state(fw_sid, fw_uid, 30, 120) == FollowupWindowState.ACTIVE
        assert record_gate_silence(fw_sid, fw_uid) is True
        assert get_followup_window_state(fw_sid, fw_uid, 30, 120) == FollowupWindowState.MISSING

        _clear_window()
        now = 200.0
        note_delivery_followup(fw_sid, fw_uid, 0, 300)
        assert get_followup_window_state(fw_sid, fw_uid, 60, 300) == FollowupWindowState.MISSING

        note_delivery_followup(fw_sid, fw_uid, 60, 300)
        now = 268.0
        assert get_followup_window_state(fw_sid, fw_uid, 60, 300) == FollowupWindowState.ACTIVE

        now = 205.0
        note_hard_trigger(fw_sid, fw_uid, 60, 300)
        now = 300.0
        assert get_followup_window_state(fw_sid, fw_uid, 60, 300) == FollowupWindowState.ACTIVE
        now = 385.0
        assert get_followup_window_state(fw_sid, fw_uid, 60, 300) == FollowupWindowState.WINDOW_EXPIRED

        # 超天花板后再次硬触发应重置 burst_start（避免立即 ceiling_expired）
        now = 500.0
        note_delivery_followup(fw_sid, fw_uid, 60, 120)
        now = 619.0
        assert get_followup_window_state(fw_sid, fw_uid, 60, 120) == FollowupWindowState.ACTIVE
        now = 621.0
        assert get_followup_window_state(fw_sid, fw_uid, 60, 300) == FollowupWindowState.WINDOW_EXPIRED
        note_hard_trigger(fw_sid, fw_uid, 60, 120)
        assert get_followup_window_state(fw_sid, fw_uid, 60, 120) == FollowupWindowState.ACTIVE
    finally:
        _clear_window()
