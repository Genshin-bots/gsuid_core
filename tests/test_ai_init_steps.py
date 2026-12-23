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
                "gsuid_core.ai_core.configs.ai_config",
                "gsuid_core.utils.image.image_io",
                "gsuid_core.ai_core.register",
                "gsuid_core.ai_core.mcp.transport",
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

        monkeypatch.setattr(ai_config, "get_config", _fake_flag)
        monkeypatch.setattr(importlib, "import_module", _fake_import)
        import_database_models()
        assert imported[: len(CORE_DATABASE_MODEL_MODULES)] == list(CORE_DATABASE_MODEL_MODULES)
        if ai_enabled:
            assert set(AI_DATABASE_MODEL_MODULES).issubset(imported)
        else:
            assert imported == list(CORE_DATABASE_MODEL_MODULES)
            assert not any(m in imported for m in AI_DATABASE_MODEL_MODULES)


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
