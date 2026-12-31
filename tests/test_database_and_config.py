"""数据库写者闸门、事务安全、任务模型路由与 OpenAI 协议自愈测试。"""

from __future__ import annotations

import json as _json
import asyncio
from types import SimpleNamespace
from pathlib import Path
from collections.abc import Mapping, Sequence

import pytest
from sqlmodel import SQLModel, col, select
from sqlalchemy import text, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

import gsuid_core.supervisor as supervisor_mod
import gsuid_core.utils.database.models as db_models
import gsuid_core.utils.database.base_models as base_models
import gsuid_core.buildin_plugins.core_command.core_restart.restart as restart_mod
from tests._support import isolated_sqlite_db, make_session_record
from gsuid_core.supervisor import RESTART_EXIT_CODE, Supervisor, dependency_sync_command
from gsuid_core.utils.database.models import CoreUser, CoreGroup
from gsuid_core.utils.database.write_gate import SqliteWriteGate
from gsuid_core.utils.database.base_models import with_session, with_read_session
from gsuid_core.utils.plugins_config.models import GSCData
from gsuid_core.utils.plugins_config.gs_config import ConfigSetManager
from gsuid_core.buildin_plugins.core_command.core_restart.restart import (
    RESTART_GUARD_MAX_IN_WINDOW,
    restart_genshinuid,
    sanitize_restart_env,
    record_restart_and_allow,
    build_restart_shell_command,
)


class _FakeChild:
    def __init__(self, code: int) -> None:
        self.code = code
        self.returncode: int | None = None

    def wait(self) -> int:
        self.returncode = self.code
        return self.code

    def send_signal(self, signum: int) -> None:
        return None


def test_sqlite_write_gate_reentry_and_priority() -> None:
    async def scenario() -> None:
        gate = SqliteWriteGate()

        async def _reenter() -> None:
            async with gate:
                async with gate.hold(core=False):
                    async with gate:
                        pass

        await asyncio.wait_for(_reenter(), 1.0)

        order: list[str] = []
        release = asyncio.Event()
        started = asyncio.Event()

        async def blocker() -> None:
            async with gate.hold(core=False):
                started.set()
                await release.wait()
                order.append("blocker")

        async def plugin() -> None:
            async with gate.hold(core=False):
                order.append("plugin")

        async def core() -> None:
            async with gate.hold(core=True):
                order.append("core")

        blocked = asyncio.create_task(blocker())
        await asyncio.wait_for(started.wait(), 2)
        queued_plugin = asyncio.create_task(plugin())
        await asyncio.sleep(0)
        queued_core = asyncio.create_task(core())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(blocked, queued_plugin, queued_core), 2)
        assert order == ["blocker", "core", "plugin"]

    asyncio.run(scenario())


def test_session_read_only_and_savepoint_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="session-test.db", tables=()) as (_engine, maker):

            class Probe:
                @classmethod
                @with_session
                async def prepare(cls, session: AsyncSession) -> None:
                    await session.execute(text("CREATE TABLE probe (n INTEGER)"))
                    await session.execute(text("INSERT INTO probe (n) VALUES (1)"))

                @classmethod
                @with_read_session
                async def bad_read_write(cls, session: AsyncSession) -> None:
                    await session.execute(text("INSERT INTO probe (n) VALUES (2)"))

                @classmethod
                @with_session
                async def inner_bad(cls, session: AsyncSession) -> None:
                    await session.execute(text("INSERT INTO no_such_table (n) VALUES (2)"))

                @classmethod
                @with_read_session
                async def read_count(cls, session: AsyncSession) -> int:
                    res = await session.execute(text("SELECT COUNT(*) FROM probe"))
                    return int(res.scalar_one())

                @classmethod
                @with_session
                async def outer_swallows(cls, session: AsyncSession) -> int:
                    await session.execute(text("INSERT INTO probe (n) VALUES (3)"))
                    assert await cls.read_count() == 2
                    try:
                        await cls.inner_bad()
                    except OperationalError:
                        pass
                    return await cls.read_count()

            await Probe.prepare()
            with pytest.raises(OperationalError):
                await Probe.bad_read_write()

            async def _reader() -> int:
                return await Probe.read_count()

            async with base_models.sqlite_write_gate.hold(core=True, label="test_hold"):
                # 另一任务纯读会话不占写闸门，写锁被占期间仍可直接完成
                assert await asyncio.create_task(_reader()) == 1
            assert await Probe.outer_swallows() == 2

            import gsuid_core.utils.database.startup as db_startup

            monkeypatch.setattr(db_startup, "async_maker", maker)
            monkeypatch.setattr(
                db_startup,
                "exec_list",
                [
                    "ALTER TABLE probe ADD COLUMN n INTEGER",
                    "ALTER TABLE probe ADD COLUMN tag TEXT DEFAULT ''",
                ],
            )
            await db_startup.trans_adapter()
            async with maker() as check_session:
                cols = (await check_session.execute(text("PRAGMA table_info(probe)"))).all()
            assert "tag" in {str(row[1]) for row in cols}

    asyncio.run(scenario())


def test_restart_env_guard_and_supervisor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cleaned = sanitize_restart_env(
        {
            "PATH": "/usr/bin",
            "UV_RUN_RECURSION_DEPTH": "101",
            "uv_internal__recursion_depth": "7",
            "GSUID_CORE_SUPERVISED": "1",
        }
    )
    assert cleaned == {"PATH": "/usr/bin"}
    for system, expected_cmd in (
        ("Windows", "taskkill /F /PID 4242 & timeout /t 2 /nobreak > NUL & uv run core"),
        ("Linux", "kill -9 4242 ; sleep 1 ; uv run core"),
        ("Darwin", "kill -9 4242 ; sleep 1 ; uv run core"),
    ):
        assert build_restart_shell_command(system, 4242, "uv run core") == expected_cmd, system

    guard = tmp_path / "core_restart_guard.json"
    for index in range(RESTART_GUARD_MAX_IN_WINDOW):
        assert record_restart_and_allow(guard, 5_000.0 + index) is True
    assert record_restart_and_allow(guard, 5_000.0 + RESTART_GUARD_MAX_IN_WINDOW) is False

    spawned: list[str] = []
    shutdowns: list[int] = []
    exits: list[int] = []

    async def _fake_shutdown() -> None:
        shutdowns.append(1)

    monkeypatch.setattr(restart_mod.subprocess, "Popen", lambda cmd, **kw: (spawned.append(cmd), SimpleNamespace())[1])
    monkeypatch.setattr(restart_mod, "core_shutdown_execute", _fake_shutdown)
    monkeypatch.setattr(restart_mod, "_schedule_restart_exit", lambda: exits.append(1))
    monkeypatch.setenv("GSUID_CORE_SUPERVISED", "1")
    monkeypatch.setattr(restart_mod, "is_custom_restart_enabled", lambda: False)
    monkeypatch.setattr(restart_mod, "restart_sh_path", tmp_path / "gs_restart.sh")
    monkeypatch.setattr(restart_mod, "restart_guard_path", lambda: tmp_path / "guard.json")
    asyncio.run(restart_genshinuid(event=None, is_send=False))
    assert shutdowns == [1] and exits == [1] and spawned == []

    uv = tmp_path / "uv.exe"
    assert dependency_sync_command({}) is None and dependency_sync_command({"UV": str(uv)}) is None
    uv.write_bytes(b"")
    sync = [str(uv), "sync", "--inexact", "--no-install-project"]
    assert dependency_sync_command({"UV": str(uv)}) == sync

    # 待补装依赖标记：有标记才放宽到 PATH 找 uv，sync 成功才清标记
    marker = tmp_path / "pending_dep_sync.json"
    monkeypatch.setattr(supervisor_mod, "pending_dep_sync_path", lambda: marker)
    assert supervisor_mod.has_pending_dep_sync() is False
    monkeypatch.setattr(supervisor_mod.shutil, "which", lambda _name: None)
    assert dependency_sync_command({}, force=True) is None
    monkeypatch.setattr(supervisor_mod.shutil, "which", lambda _name: str(uv))
    assert dependency_sync_command({}, force=True) == sync

    commands: list[list[str]] = []
    cwds: list[str | None] = []
    envs: list[dict[str, str]] = []
    codes = iter([RESTART_EXIT_CODE, 1, 0, RESTART_EXIT_CODE, 3])

    def _fake_popen(command: list[str], *, env: dict[str, str], cwd: str | None = None) -> _FakeChild:
        commands.append(command)
        cwds.append(cwd)
        envs.append(dict(env))
        return _FakeChild(next(codes))

    monkeypatch.setattr(supervisor_mod.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(supervisor_mod.time, "sleep", lambda _s: None)

    # 标记在构造之后才写下：每次重启都重新判定；sync 失败标记保留，cwd 必须是仓库根
    supervisor = Supervisor(["core"], {})
    supervisor_mod.mark_pending_dep_sync("core update")
    assert supervisor.run() == 0
    assert commands == [["core"], sync, ["core"]]
    assert cwds == [None, str(supervisor_mod.REPO_ROOT), None]
    assert supervisor_mod.has_pending_dep_sync() is True
    # 子进程被告知父进程已试过，避免启动里再跑一次
    assert envs[0][supervisor_mod.DEP_SYNC_TRIED_ENV_KEY] == "0"
    assert envs[2][supervisor_mod.DEP_SYNC_TRIED_ENV_KEY] == "1"

    # 标记已清：无关重启不再跑 sync
    supervisor_mod.clear_pending_dep_sync()
    commands.clear()
    assert Supervisor(["core"], {}).run() == 3
    assert commands == [["core"], ["core"]]

    # sync 成功：标记清掉
    supervisor_mod.mark_pending_dep_sync("core update")
    commands.clear()
    ok_codes = iter([RESTART_EXIT_CODE, 0, 0])
    monkeypatch.setattr(
        supervisor_mod.subprocess,
        "Popen",
        lambda command, *, env, cwd=None: (commands.append(command), _FakeChild(next(ok_codes)))[1],
    )
    assert Supervisor(["core"], {}).run() == 0
    assert commands == [["core"], sync, ["core"]]
    assert supervisor_mod.has_pending_dep_sync() is False

    # 启动前兜底：有标记才补装（cwd 仓库根），父进程试过就跳过
    import gsuid_core.core as core_mod

    flushed_cmds: list[list[str]] = []
    flushed_cwds: list[str | None] = []
    cleared: list[int] = []

    def _fake_run(command: list[str], *, cwd: str | None = None) -> SimpleNamespace:
        flushed_cmds.append(command)
        flushed_cwds.append(cwd)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(core_mod, "has_pending_dep_sync", lambda: True)
    monkeypatch.setattr(core_mod, "dependency_sync_command", lambda _env, *, force=False: ["uv", "sync"])
    monkeypatch.setattr(core_mod, "clear_pending_dep_sync", lambda: cleared.append(1))
    monkeypatch.setattr(core_mod.subprocess, "run", _fake_run)
    monkeypatch.delenv(supervisor_mod.DEP_SYNC_TRIED_ENV_KEY, raising=False)
    asyncio.run(core_mod._flush_pending_dep_sync())
    assert flushed_cmds == [["uv", "sync"]] and flushed_cwds == [str(supervisor_mod.REPO_ROOT)]
    assert cleared == [1]

    monkeypatch.setenv(supervisor_mod.DEP_SYNC_TRIED_ENV_KEY, "1")
    asyncio.run(core_mod._flush_pending_dep_sync())
    assert flushed_cmds == [["uv", "sync"]]

    # 补装失败不删标记；找不到 uv 或 --help 均安全跳过
    sync_rc = 1

    def _failing_run(command: list[str], *, cwd: str | None = None) -> SimpleNamespace:
        flushed_cmds.append(command)
        flushed_cwds.append(cwd)
        return SimpleNamespace(returncode=sync_rc)

    monkeypatch.delenv(supervisor_mod.DEP_SYNC_TRIED_ENV_KEY, raising=False)
    monkeypatch.setattr(core_mod.subprocess, "run", _failing_run)
    asyncio.run(core_mod._flush_pending_dep_sync())
    assert len(flushed_cmds) == 2 and cleared == [1]

    monkeypatch.setattr(core_mod.sys, "argv", ["core", "--help"])
    asyncio.run(core_mod._flush_pending_dep_sync())
    assert len(flushed_cmds) == 2

    monkeypatch.setattr(core_mod.sys, "argv", ["core"])
    monkeypatch.setattr(core_mod, "dependency_sync_command", lambda _env, *, force=False: None)
    asyncio.run(core_mod._flush_pending_dep_sync())
    assert len(flushed_cmds) == 2 and cleared == [1]

    # 生命周期钩子单点异常隔离：高优先级与无 __name__ 的 partial 抛错不得打断同组及后续钩子
    from functools import partial

    import gsuid_core.server as server_mod

    ran: list[str] = []
    logged_failures: list[str] = []

    async def _boom() -> None:
        ran.append("boom")
        raise RuntimeError("simulated db index failure")

    async def _same_priority() -> None:
        await asyncio.sleep(0)
        ran.append("same_priority")

    def _partial_boom(tag: str) -> None:
        ran.append(f"partial:{tag}")
        raise ValueError(f"partial fail {tag}")

    async def _after_async() -> None:
        ran.append("after_async")

    async def _after_awaitable_inner() -> None:
        ran.append("after_awaitable")

    def _after_sync() -> None:
        ran.append("after_sync")

    monkeypatch.setattr(server_mod.logger, "exception", lambda msg, *a, **kw: logged_failures.append(str(msg)))
    monkeypatch.setattr(
        server_mod,
        "core_start_before_def",
        {
            server_mod._DefHook(priority=-90, func=_boom),
            server_mod._DefHook(priority=-90, func=_same_priority),
            server_mod._DefHook(priority=-90, func=partial(_partial_boom, "p")),
            server_mod._DefHook(priority=0, func=_after_async),
            server_mod._DefHook(priority=10, func=lambda: _after_awaitable_inner()),
            server_mod._DefHook(priority=20, func=_after_sync),
        },
    )
    asyncio.run(server_mod.core_start_before_execute())
    assert set(ran[:3]) == {"boom", "same_priority", "partial:p"}
    assert ran[3:] == ["after_async", "after_awaitable", "after_sync"]
    assert len(logged_failures) == 2

    shutdown_ran: list[str] = []

    async def _shutdown_boom() -> None:
        shutdown_ran.append("sd_boom")
        raise RuntimeError("shutdown boom")

    async def _shutdown_after() -> None:
        shutdown_ran.append("sd_after")

    monkeypatch.setattr(
        server_mod,
        "core_shutdown_def",
        {
            server_mod._DefHook(priority=0, func=_shutdown_boom),
            server_mod._DefHook(priority=10, func=_shutdown_after),
        },
    )
    asyncio.run(server_mod.core_shutdown_execute())
    assert shutdown_ran == ["sd_boom", "sd_after"]
    assert len(logged_failures) == 3


class _StubConfigManager(ConfigSetManager):
    def __init__(self, names: set[str]) -> None:
        super().__init__(base_path=Path("."), config_template={})
        self.names = names

    def exists(self, config_name: str) -> bool:
        return config_name in self.names

    def get_config_dict(self, config_name: str) -> dict[str, GSCData]:
        return {"model_name": config_name} if config_name in self.names else {}


def _patch_task_model_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    openai_configs: set[str],
    high: str,
    low: str,
    high_2nd: str = "",
    low_2nd: str = "",
    overrides: Mapping[str, object] | None = None,
    graph: Mapping[str, object] | None = None,
) -> None:
    from gsuid_core.ai_core.configs import provider_config_manager
    from gsuid_core.ai_core.configs.ai_config import ai_config

    monkeypatch.setitem(
        provider_config_manager.PROVIDER_MANAGERS,
        "openai",
        _StubConfigManager(openai_configs),
    )
    values: dict[str, object] = {
        "high_level_provider_config_name": high,
        "low_level_provider_config_name": low,
        "high_level_2nd_provider_config_name": high_2nd,
        "low_level_2nd_provider_config_name": low_2nd,
        "task_model_overrides": {} if overrides is None else overrides,
        "task_model_graph": {} if graph is None else graph,
    }
    for key, value in values.items():
        monkeypatch.setattr(ai_config.get_config(key), "data", value)


def _install_save_cfg_stub(
    monkeypatch: pytest.MonkeyPatch,
    stored: dict[str, list[str]],
    stored_graph: dict[str, object],
) -> None:
    """把 ai_config.set_config 桩成内存写回：覆盖/图谱进给定 dict，四槽位就地 patching。"""
    from gsuid_core.ai_core.configs.ai_config import ai_config

    def _save_cfg(key: str, val: object) -> bool:
        if key == "task_model_overrides" and isinstance(val, dict):
            stored.clear()
            for tk_k, tk_v in val.items():
                if isinstance(tk_k, str) and isinstance(tk_v, list):
                    stored[tk_k] = [str(x) for x in tk_v]
            return True
        if key == "task_model_graph" and isinstance(val, dict):
            stored_graph.clear()
            stored_graph.update(val)
            return True
        if key in {
            "high_level_provider_config_name",
            "low_level_provider_config_name",
            "high_level_2nd_provider_config_name",
            "low_level_2nd_provider_config_name",
        }:
            monkeypatch.setattr(ai_config.get_config(key), "data", val)
            return True
        return False

    monkeypatch.setattr(ai_config, "set_config", _save_cfg)


def test_task_model_override_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    """按任务覆盖：改档、指定配置、层级回退（子代理→能力代理→默认档）与失效配置兜底。"""
    from gsuid_core.ai_core.configs import models
    from gsuid_core.ai_core.configs.ai_config import ai_config

    _patch_task_model_env(
        monkeypatch,
        openai_configs={"High", "Low", "Vision"},
        high="openai++High",
        low="openai++Low",
        high_2nd="openai++High2",
        overrides={
            "chat": ["@low", "openai++ignored"],
            "image_understand": ["openai++Vision", "openai++Gone"],
            "meme_tagger": ["openai++Deleted", ""],
            "capability_agent": ["@low", ""],
            "capability_agent:render_agent": ["openai++Vision", ""],
            "capability_agent:scheduler_assistant": ["openai++Deleted", ""],
            "broken": "not-a-list",
        },
    )

    route_cases: list[tuple[models.TaskLevel, str | None, tuple[str, str, str, str | None, str | None]]] = [
        ("high", "chat", ("openai++Low", "", "level", "low", None)),
        ("high", "image_understand", ("openai++Vision", "", "config", None, None)),
        ("low", "meme_tagger", ("openai++Low", "", "default", "low", None)),
        ("high", None, ("openai++High", "openai++High2", "default", "high", None)),
        # 层级回退：独立覆盖优先；未覆盖或覆盖失效时回退父级 capability_agent
        ("high", "capability_agent:render_agent", ("openai++Vision", "", "config", None, None)),
        ("high", "capability_agent:research_agent", ("openai++Low", "", "level", "low", "capability_agent")),
        ("high", "capability_agent:scheduler_assistant", ("openai++Low", "", "level", "low", "capability_agent")),
    ]
    for level, kind, expected in route_cases:
        route = models.resolve_task_route(level, kind)
        assert (route.primary, route.secondary, route.source, route.level, route.inherited_from) == expected, kind
    assert "broken" not in models.get_task_model_overrides()

    # 父级也失效时回退调用方默认档位
    monkeypatch.setattr(
        ai_config.get_config("task_model_overrides"), "data", {"capability_agent": ["openai++Deleted", ""]}
    )
    cap_fallback = models.resolve_task_route("high", "capability_agent:research_agent")
    assert (cap_fallback.primary, cap_fallback.source, cap_fallback.level, cap_fallback.inherited_from) == (
        "openai++High",
        "default",
        "high",
        None,
    )

    for cfg_name, expected_exists in [
        ("High", True),
        ("openai++High", True),
        ("", False),
        ("openai++", False),
        ("openai++../High", False),
        ("openai++a/High", False),
    ]:
        assert models.provider_config_exists(cfg_name) is expected_exists, cfg_name


def test_task_model_api_and_agent_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """规范化主备重名校验、能力代理覆盖投影与 refresh_model_if_changed 真实指纹热替换。"""
    from pydantic_ai.models.test import TestModel

    import gsuid_core.ai_core.session_logger as slog_mod
    from gsuid_core.ai_core import gs_agent as gs_agent_mod
    from gsuid_core.ai_core.models import SessionLogEntry
    from gsuid_core.ai_core.configs import models
    from gsuid_core.ai_core.agent_node import AgentNode, get_node, register_agent_node, unregister_agent_node
    from gsuid_core.ai_core.session_logger import extract_session_usage
    from gsuid_core.ai_core.session_registry import get_ai_session_registry
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.configs.task_kinds import TASK_TURN_ROUTER
    from gsuid_core.webconsole.ai_task_models_api import (
        TaskGraphBody,
        TaskGraphPosIn,
        TaskGraphNodeIn,
        TaskOverrideBody,
        set_ai_task_model,
        get_ai_task_models,
        clear_ai_task_model,
        clear_all_ai_task_models,
        save_ai_task_model_graph,
    )
    from gsuid_core.ai_core.capability_agents.runner import reopen_capability_agent

    monkeypatch.setattr(slog_mod, "AI_SESSION_LOGS_PATH", tmp_path)

    stored: dict[str, list[str]] = {}
    stored_graph: dict[str, object] = {}
    _patch_task_model_env(
        monkeypatch,
        openai_configs={"MiniMAX", "Backup", "RenderCfg"},
        high="openai++MiniMAX",
        low="openai++MiniMAX",
        low_2nd="openai++Backup",
        overrides=stored,
        graph=stored_graph,
    )

    _install_save_cfg_stub(monkeypatch, stored, stored_graph)
    admin = make_session_record("admin")

    async def scenario() -> None:
        dup = await set_ai_task_model(
            "turn_router", TaskOverrideBody(primary="MiniMAX", secondary="openai++MiniMAX"), admin
        )
        assert dup["status"] == 1 and "不能与主配置相同" in dup["msg"]

        ok = await set_ai_task_model("turn_router", TaskOverrideBody(primary="MiniMAX", secondary="Backup"), admin)
        assert ok["status"] == 0 and stored["turn_router"] == ["openai++MiniMAX", "openai++Backup"]

        # 能力代理动态投影、单代理覆盖、父级继承与卸载后的孤儿识别
        node_a = AgentNode(
            node_id="test_cap_render",
            display_name="测试渲染代理",
            prompt="test",
            when_to_use="测试渲染",
            source="builtin",
            plugin="core",
        )
        node_b = AgentNode(
            node_id="test_cap_user",
            display_name="测试自定义代理",
            prompt="test",
            when_to_use="测试自定义",
            source="user",
        )
        node_eval = AgentNode(
            node_id="capability_evaluator",
            display_name="评估器",
            prompt="eval",
            source="builtin",
        )
        had_eval = get_node("capability_evaluator") is not None
        register_agent_node(node_a)
        register_agent_node(node_b)
        if not had_eval:
            register_agent_node(node_eval)
        try:
            bad_eval = await set_ai_task_model(
                "capability_agent:capability_evaluator", TaskOverrideBody(primary="RenderCfg"), admin
            )
            assert bad_eval["status"] == 1
            bad_missing = await set_ai_task_model(
                "capability_agent:missing_node", TaskOverrideBody(primary="RenderCfg"), admin
            )
            assert bad_missing["status"] == 1

            set_parent = await set_ai_task_model("capability_agent", TaskOverrideBody(primary="Backup"), admin)
            assert set_parent["status"] == 0
            set_child = await set_ai_task_model(
                "capability_agent:test_cap_render", TaskOverrideBody(primary="RenderCfg"), admin
            )
            assert set_child["status"] == 0 and set_child["data"] is not None
            by_id = {k["id"]: k for k in set_child["data"]["kinds"]}
            assert "capability_agent:capability_evaluator" not in by_id
            assert by_id["capability_agent:test_cap_render"]["parent_id"] == "capability_agent"
            assert by_id["capability_agent:test_cap_render"]["node_source"] == "builtin"
            assert by_id["capability_agent:test_cap_render"]["stats_keys"] == ["capability_agent:test_cap_render"]
            assert by_id["capability_agent:test_cap_render"]["effective"]["primary"] == "openai++RenderCfg"
            assert by_id["capability_agent:test_cap_render"]["effective"]["inherited_from"] is None
            assert by_id["capability_agent:test_cap_user"]["effective"]["primary"] == "openai++Backup"
            assert by_id["capability_agent:test_cap_user"]["effective"]["inherited_from"] == "capability_agent"

            built_models: list[str] = []

            def _fake_model(lvl: models.TaskLevel, kind: str | None = None) -> TestModel:
                full_name = models.get_config_name_for_task(lvl, kind)
                built_models.append(full_name)
                return TestModel(model_name=full_name)

            monkeypatch.setattr(gs_agent_mod, "get_model_for_task", _fake_model)

            # 验证 CapabilityAgent 实例化走独立 task_kind、节点标识与对应覆盖模型
            reopened = await reopen_capability_agent("test_cap_render", "capagent_test_cap_render_1", None)
            assert reopened is not None
            try:
                assert reopened.capability_node_id == "test_cap_render"
                assert reopened.task_kind == "capability_agent:test_cap_render"
                assert reopened.model_config_name == "openai++RenderCfg"
                assert isinstance(reopened.model, TestModel) and reopened.model.model_name == "openai++RenderCfg"
                assert built_models == ["openai++RenderCfg"]
            finally:
                get_ai_session_registry().remove_ai_session("capagent_test_cap_render_1")
                reopened._session_logger.close()

            built_models.clear()
            agent = gs_agent_mod.GsCoreAIAgent(task_level="low", task_kind=TASK_TURN_ROUTER, thinking=False)
            try:
                assert agent.model_config_name == "openai++MiniMAX"
                assert isinstance(agent.model, TestModel) and agent.model.model_name == "openai++MiniMAX"
                assert await agent.refresh_model_if_changed() is False

                stored["turn_router"] = ["openai++Backup", ""]
                assert await agent.refresh_model_if_changed() is True
                assert agent.model_config_name == "openai++Backup"
                assert isinstance(agent.model, TestModel) and agent.model.model_name == "openai++Backup"
                assert built_models == ["openai++MiniMAX", "openai++Backup"]
            finally:
                agent._session_logger.close()
        finally:
            unregister_agent_node("test_cap_render")
            unregister_agent_node("test_cap_user")
            if not had_eval:
                unregister_agent_node("capability_evaluator")

        # 卸载节点后旧覆盖落入 orphans，DELETE 可清理
        after_remove = await get_ai_task_models(admin)
        assert after_remove["data"] is not None
        assert "capability_agent:test_cap_render" in after_remove["data"]["orphans"]
        cleaned = await clear_ai_task_model("capability_agent:test_cap_render", admin)
        assert cleaned["data"] is not None
        assert "capability_agent:test_cap_render" not in cleaned["data"]["orphans"]

        # 存量同配置（high === low）默认合成仍保留 slot_high + slot_low 双星核
        reset_resp = await clear_all_ai_task_models(admin)
        assert reset_resp["data"] is not None
        synth_same = reset_resp["data"]["graph"]
        assert [n["id"] for n in synth_same["nodes"]] == ["slot_high", "slot_low"]
        assert synth_same["nodes"][0]["primary"] == "openai++MiniMAX"
        assert synth_same["nodes"][1]["primary"] == "openai++MiniMAX"
        assert synth_same["nodes"][1]["secondary"] == "openai++Backup"

        # 新增用户（high="" & low=""）合成两个未配置占位星核，连线已预置，但直接保存未选配置的连线会被拦截
        monkeypatch.setattr(ai_config.get_config("high_level_provider_config_name"), "data", "")
        monkeypatch.setattr(ai_config.get_config("low_level_provider_config_name"), "data", "")
        monkeypatch.setattr(ai_config.get_config("low_level_2nd_provider_config_name"), "data", "")
        new_user_resp = await get_ai_task_models(admin)
        assert new_user_resp["data"] is not None
        new_graph = new_user_resp["data"]["graph"]
        assert [n["primary"] for n in new_graph["nodes"]] == ["", ""]
        assert new_graph["edges"]["chat"] == "slot_high"
        assert new_graph["edges"]["turn_router"] == "slot_low"

        unconfigured_save = await save_ai_task_model_graph(
            TaskGraphBody(
                nodes=[
                    TaskGraphNodeIn(id="slot_high", primary="MiniMAX", role="high"),
                    TaskGraphNodeIn(id="slot_low", primary="", role="low"),
                ],
                edges={"chat": "slot_high", "turn_router": "slot_low"},
            ),
            admin,
        )
        assert unconfigured_save["status"] == 1 and "尚未选择模型配置" in unconfigured_save["msg"]

        # 星型图谱原子保存：3 星核 + 内建备用配置 + 独立路由同步高低档及引用保护
        saved_resp = await save_ai_task_model_graph(
            TaskGraphBody(
                nodes=[
                    TaskGraphNodeIn(
                        id="slot_high",
                        primary="MiniMAX",
                        secondary="Backup",
                        role="high",
                        pos=TaskGraphPosIn(x=-220.0, y=0.0),
                    ),
                    TaskGraphNodeIn(id="slot_low", primary="Backup", role="low"),
                    TaskGraphNodeIn(id="hub_autonomy", primary="RenderCfg", role="custom"),
                ],
                edges={"chat": "slot_high", "turn_router": "slot_low", "autonomy": "hub_autonomy"},
            ),
            admin,
        )
        assert saved_resp["status"] == 0 and saved_resp["data"] is not None
        assert ai_config.get_config("high_level_provider_config_name").data == "openai++MiniMAX"
        assert ai_config.get_config("high_level_2nd_provider_config_name").data == "openai++Backup"
        assert ai_config.get_config("low_level_provider_config_name").data == "openai++Backup"
        assert models.resolve_task_route("high", "autonomy").primary == "openai++RenderCfg"
        assert models.resolve_task_route("high", "chat").secondary == "openai++Backup"
        active_refs = models.list_active_provider_config_refs("RenderCfg")
        assert "autonomy" in active_refs and "图谱节点:hub_autonomy" in active_refs

        # 校验重复默认角色与非有限坐标拒绝
        dup_role_resp = await save_ai_task_model_graph(
            TaskGraphBody(
                nodes=[
                    TaskGraphNodeIn(id="h1", primary="MiniMAX", role="high"),
                    TaskGraphNodeIn(id="h2", primary="Backup", role="high"),
                ],
                edges={"chat": "h1", "turn_router": "h2"},
            ),
            admin,
        )
        assert dup_role_resp["status"] == 1 and "最多只能有一个" in dup_role_resp["msg"]

        nan_pos_resp = await save_ai_task_model_graph(
            TaskGraphBody(
                nodes=[
                    TaskGraphNodeIn(
                        id="slot_high",
                        primary="MiniMAX",
                        role="high",
                        pos=TaskGraphPosIn(x=float("nan"), y=0.0),
                    ),
                ],
                edges={"chat": "slot_high", "turn_router": "slot_high"},
            ),
            admin,
        )
        assert nan_pos_resp["status"] == 1 and "有限数值" in nan_pos_resp["msg"]

        # 单任务 PUT/DELETE 与已持久化图谱保持同步，后续再次保存图谱不会回滚单任务改动
        single_put = await set_ai_task_model("scheduled_task", TaskOverrideBody(primary="RenderCfg"), admin)
        assert single_put["status"] == 0 and single_put["data"] is not None
        assert single_put["data"]["graph"]["edges"]["scheduled_task"] == "hub_autonomy"
        single_del = await clear_ai_task_model("scheduled_task", admin)
        assert single_del["status"] == 0 and single_del["data"] is not None
        assert single_del["data"]["graph"]["edges"]["scheduled_task"] == "slot_high"

        # 保留插件临时卸载期间的 orphan 覆盖，且当 chat 离开 role=high 时晚注册任务对齐 chat 锚点
        stored["capability_agent:unloaded_plugin_agent"] = ["openai++RenderCfg", ""]
        reanchor_resp = await save_ai_task_model_graph(
            TaskGraphBody(
                nodes=[
                    TaskGraphNodeIn(id="slot_high", primary="MiniMAX", role="high"),
                    TaskGraphNodeIn(id="slot_low", primary="Backup", role="low"),
                    TaskGraphNodeIn(id="hub_chat", primary="RenderCfg", role="custom"),
                ],
                edges={"chat": "hub_chat", "turn_router": "slot_low", "autonomy": "slot_high"},
            ),
            admin,
        )
        assert reanchor_resp["status"] == 0 and reanchor_resp["data"] is not None
        assert "capability_agent:unloaded_plugin_agent" in reanchor_resp["data"]["orphans"]
        stored_edges = stored_graph["edges"]
        assert isinstance(stored_edges, dict)
        del stored_edges["scheduled_task"]
        late_check = await get_ai_task_models(admin)
        assert late_check["data"] is not None
        assert late_check["data"]["graph"]["edges"]["scheduled_task"] == "hub_chat"
        late_by_id = {k["id"]: k for k in late_check["data"]["kinds"]}
        assert late_by_id["scheduled_task"]["effective"]["primary"] == "openai++RenderCfg"

    asyncio.run(scenario())

    # 验证 TokenUsage.add 默认 request_count=0（聚合不虚增）且 record_token_usage 按真实请求数累加
    from gsuid_core.ai_core.statistics.manager import StatisticsManager
    from gsuid_core.ai_core.statistics.dataclass_models import BotState, TokenUsage

    agg_bucket = TokenUsage()
    agg_bucket.add(100, 20)
    agg_bucket.add(200, 40)
    assert agg_bucket.request_count == 0
    stats_mgr = StatisticsManager()
    prev_state = stats_mgr._bot_state
    stats_mgr._bot_state = BotState()
    try:
        stats_mgr.record_token_usage("gpt-4o", "CapabilityAgent", 1200, 300, request_count=6)
        assert stats_mgr._bot_state.token_by_type["capabilityagent"].request_count == 6
    finally:
        stats_mgr._bot_state = prev_state

    log_entries: list[SessionLogEntry] = [
        {
            "type": "step_usage",
            "timestamp": 1.0,
            "data": {"model_name": "m-pre", "input_tokens": 10, "output_tokens": 2},
        },
        {"type": "run_start", "timestamp": 2.0, "data": {}},
        {
            "type": "token_usage",
            "timestamp": 3.0,
            "data": {"model_name": "m-run", "input_tokens": 50, "output_tokens": 5},
        },
        {"type": "run_end", "timestamp": 4.0, "data": {}},
    ]
    usage = extract_session_usage(log_entries)
    by_model = {u["model"]: u["input_tokens"] for u in usage["models"]}
    assert by_model == {"m-pre": 10, "m-run": 50}


def test_task_model_graph_anchor_materialization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """连锚点物化为档位引用或不写覆盖；显式快照只连非锚点节点；旧槽位写入后档位引用不漂移。"""
    import gsuid_core.ai_core.session_logger as slog_mod
    from gsuid_core.ai_core.configs import models
    from gsuid_core.ai_core.agent_node import AgentNode, register_agent_node, unregister_agent_node
    from gsuid_core.webconsole.ai_task_models_api import (
        TaskGraphBody,
        TaskGraphNodeIn,
        TaskOverrideBody,
        set_ai_task_model,
        get_ai_task_models,
        save_ai_task_model_graph,
    )
    from gsuid_core.webconsole.provider_config_api import set_task_config

    monkeypatch.setattr(slog_mod, "AI_SESSION_LOGS_PATH", tmp_path)

    stored: dict[str, list[str]] = {}
    stored_graph: dict[str, object] = {}
    _patch_task_model_env(
        monkeypatch,
        openai_configs={"MiniMAX", "Backup", "RenderCfg", "Fast"},
        high="openai++MiniMAX",
        low="openai++Backup",
        overrides=stored,
        graph=stored_graph,
    )
    _install_save_cfg_stub(monkeypatch, stored, stored_graph)
    admin = make_session_record("admin")

    def _base_nodes() -> list[TaskGraphNodeIn]:
        return [
            TaskGraphNodeIn(id="slot_high", primary="MiniMAX", role="high"),
            TaskGraphNodeIn(id="slot_low", primary="Backup", role="low"),
            TaskGraphNodeIn(id="hub_x", primary="Fast", role="custom"),
        ]

    async def scenario() -> None:
        # 显式覆盖与高档配置同名时，合成仍冻结到独立 custom 节点而非连上 slot_high
        put_exp = await set_ai_task_model("subagent", TaskOverrideBody(primary="MiniMAX"), admin)
        assert put_exp["status"] == 0 and put_exp["data"] is not None
        synth_nodes = {n["id"]: n for n in put_exp["data"]["graph"]["nodes"]}
        sub_edge = put_exp["data"]["graph"]["edges"]["subagent"]
        assert sub_edge != "slot_high" and synth_nodes[sub_edge]["role"] == "custom"
        assert synth_nodes[sub_edge]["primary"] == "openai++MiniMAX"

        # 跨档连锚点物化为档位引用；连本档锚点不写覆盖；连 custom 节点写显式快照
        save1 = await save_ai_task_model_graph(
            TaskGraphBody(
                nodes=_base_nodes(),
                edges={
                    "chat": "slot_high",
                    "turn_router": "slot_low",
                    "subagent": "slot_low",
                    "eval_judge": "slot_high",
                    "autonomy": "slot_high",
                    "scheduled_task": "hub_x",
                },
            ),
            admin,
        )
        assert save1["status"] == 0
        assert stored["subagent"] == ["@low", ""]
        assert stored["eval_judge"] == ["@high", ""]
        assert "autonomy" not in stored
        assert stored["scheduled_task"] == ["openai++Fast", ""]

        # 旧槽位接口改低档配置：锚点节点就地同步，@low 覆盖跟随而非漂移
        legacy = await set_task_config("low", {"config_name": "openai++RenderCfg"}, {})
        assert legacy["status"] == 0
        assert models.resolve_task_route("high", "subagent").primary == "openai++RenderCfg"
        assert models.resolve_task_route("high", "eval_judge").primary == "openai++MiniMAX"
        graph_nodes = stored_graph["nodes"]
        assert isinstance(graph_nodes, list)
        slot_low_row = next(n for n in graph_nodes if isinstance(n, dict) and n["id"] == "slot_low")
        assert slot_low_row["primary"] == "openai++RenderCfg"
        # 连非锚点节点的显式快照不受档位写入影响
        assert models.resolve_task_route("high", "scheduled_task").primary == "openai++Fast"

        # 缺边任务按覆盖反推连线：删边后 GET 重建回 hub_x 而非默认锚点
        stored_edges = stored_graph["edges"]
        assert isinstance(stored_edges, dict) and "scheduled_task" in stored_edges
        del stored_edges["scheduled_task"]
        rebuild = await get_ai_task_models(admin)
        assert rebuild["data"] is not None
        assert rebuild["data"]["graph"]["edges"]["scheduled_task"] == "hub_x"

        # follows_caller 任务 PUT 拒绝；存量覆盖在图谱保存后保留
        rejected = await set_ai_task_model("image_understand", TaskOverrideBody(primary="RenderCfg"), admin)
        assert rejected["status"] == 1 and "跟随调用方" in rejected["msg"]
        stored["image_understand"] = ["openai++RenderCfg", ""]
        save2 = await save_ai_task_model_graph(
            TaskGraphBody(
                nodes=_base_nodes(),
                edges={"chat": "slot_high", "turn_router": "slot_low", "scheduled_task": "hub_x"},
            ),
            admin,
        )
        assert save2["status"] == 0
        assert stored["image_understand"] == ["openai++RenderCfg", ""]

        # 已拆分子代理连锚点物化为档位引用，连 custom 节点写快照
        node_sub = AgentNode(
            node_id="test_anchor_sub",
            display_name="测试锚点子代理",
            prompt="test",
            when_to_use="测试锚点",
            source="builtin",
            plugin="core",
        )
        node_snap = AgentNode(
            node_id="test_snap_sub",
            display_name="测试快照子代理",
            prompt="test",
            when_to_use="测试快照",
            source="builtin",
            plugin="core",
        )
        register_agent_node(node_sub)
        register_agent_node(node_snap)
        try:
            save3 = await save_ai_task_model_graph(
                TaskGraphBody(
                    nodes=_base_nodes(),
                    edges={
                        "chat": "slot_high",
                        "turn_router": "slot_low",
                        "scheduled_task": "hub_x",
                        "capability_agent:test_anchor_sub": "slot_low",
                        "capability_agent:test_snap_sub": "hub_x",
                    },
                    split_subagents=["capability_agent:test_anchor_sub", "capability_agent:test_snap_sub"],
                ),
                admin,
            )
            assert save3["status"] == 0
            assert stored["capability_agent:test_anchor_sub"] == ["@low", ""]
            assert stored["capability_agent:test_snap_sub"] == ["openai++Fast", ""]
        finally:
            unregister_agent_node("test_anchor_sub")
            unregister_agent_node("test_snap_sub")

    asyncio.run(scenario())


def test_model_http_proxy_pool_isolation_and_leak_guard() -> None:
    """httpcore2 代理隧道在 start_tls 失败时不泄漏池槽；主备配置分池隔离且支持 PoolTimeout 轮换。"""
    import httpx2

    from gsuid_core.ai_core.gs_agent import _is_pool_timeout_error
    from gsuid_core.ai_core.configs.models import (
        _SafeProxyAsyncClient,
        _shared_model_httpx2_client,
        reset_shared_model_http_client_by_full_name,
    )

    async def scenario() -> None:
        async def _fake_proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.read(4096)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            writer.close()

        srv = await asyncio.start_server(_fake_proxy, "127.0.0.1", 0)
        try:
            sock = srv.sockets[0]
            port = int(sock.getsockname()[1])
            hc = _SafeProxyAsyncClient(
                proxy=f"http://127.0.0.1:{port}",
                limits=httpx2.Limits(max_connections=2, max_keepalive_connections=2),
                timeout=httpx2.Timeout(connect=2.0, read=2.0, write=2.0, pool=0.5),
            )
            try:
                for _ in range(5):
                    try:
                        await hc.get("https://example.invalid/")
                    except httpx2.PoolTimeout:
                        raise AssertionError("proxy tunnel leaked pool slot after start_tls failure")
                    except httpx2.HTTPError:
                        pass
            finally:
                await hc.aclose()
        finally:
            srv.close()
            await srv.wait_closed()

        created: list[httpx2.AsyncClient] = []
        try:
            c1 = _shared_model_httpx2_client("openai", "test_primary_pool")
            c2 = _shared_model_httpx2_client("openai", "test_backup_pool")
            created.extend([c1, c2])
            assert c1 is not c2
            assert _shared_model_httpx2_client("openai", "test_primary_pool") is c1
            assert reset_shared_model_http_client_by_full_name("openai++test_primary_pool") is True
            c1_rebuilt = _shared_model_httpx2_client("openai", "test_primary_pool")
            created.append(c1_rebuilt)
            assert c1_rebuilt is not c1
            assert _shared_model_httpx2_client("openai", "test_backup_pool") is c2
        finally:
            reset_shared_model_http_client_by_full_name("openai++test_primary_pool")
            reset_shared_model_http_client_by_full_name("openai++test_backup_pool")
            for client in created:
                await client.aclose()

    asyncio.run(scenario())

    inner_pool_err = httpx2.PoolTimeout("pool exhausted")
    wrapped = RuntimeError("Request timed out.")
    wrapped.__cause__ = inner_pool_err
    assert _is_pool_timeout_error(wrapped) is True
    assert _is_pool_timeout_error(httpx2.ReadTimeout("read slow")) is False


def test_openai_wire_strict_and_reasoning_recovery() -> None:
    """OpenAI 协议自愈：reasoning_effort 学习、strict 误判防护、混传 strict 400 重试与跨实例失效。"""
    import httpx2
    from openai import AsyncOpenAI
    from pydantic_ai.tools import ToolDefinition
    from pydantic_ai.models import ModelRequestParameters
    from pydantic_ai.messages import TextPart, ModelMessage, ModelRequest, UserPromptPart
    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.profiles.openai import openai_model_profile
    from pydantic_ai.providers.openai import OpenAIProvider

    from gsuid_core.ai_core.configs.models import openai_user_thinking_profile
    from gsuid_core.ai_core.configs.openai_wire import (
        AutoUsageOpenAIChatModel,
        RecoveringOpenAIChatModel,
        RecoveringOpenAIResponsesModel,
        revise_openai_attempt,
        clear_openai_wire_facts,
        openai_profile_for_model,
    )

    clear_openai_wire_facts()
    try:
        base_prof = openai_user_thinking_profile("max")(openai_model_profile("MiniMax-M3.1-Flash"))
        assert "supports_thinking" in base_prof and base_prof["supports_thinking"] is True
        err_none = ModelHTTPError(
            status_code=400,
            model_name="MiniMax-M3.1-Flash",
            body={"error": {"message": "invalid reasoning_effort: none; expected low, medium, high, max"}},
        )
        rev1 = revise_openai_attempt(
            "https://api.minimaxi.com/v1",
            "MiniMax-M3.1-Flash",
            err_none,
            None,
            ModelRequestParameters(thinking=False),
        )
        assert rev1 is not None
        learned_prof = openai_profile_for_model("https://api.minimaxi.com/v1", "MiniMax-M3.1-Flash")(base_prof)
        assert "openai_reasoning_efforts" in learned_prof
        assert learned_prof["openai_reasoning_efforts"] == frozenset({"low", "medium", "high", "max"})

        err_strictly = ModelHTTPError(
            status_code=400,
            model_name="test/model-flash",
            body={"error": {"message": "temperature must be strictly positive"}},
        )
        assert (
            revise_openai_attempt(
                "https://gateway.invalid/v1",
                "test/model-flash",
                err_strictly,
                None,
                ModelRequestParameters(),
            )
            is None
        )

        sent_tools_strict: list[tuple[str, dict[str, bool]]] = []

        def _strict_handler(request: httpx2.Request) -> httpx2.Response:
            payload = _json.loads(request.content.decode("utf-8"))
            assert isinstance(payload, dict) and "tools" in payload and isinstance(payload["tools"], list)
            path = request.url.path
            flags: dict[str, bool] = {}
            for item in payload["tools"]:
                assert isinstance(item, dict)
                if path.endswith("/responses"):
                    assert isinstance(item["name"], str)
                    flags[item["name"]] = "strict" in item and bool(item["strict"])
                else:
                    assert "function" in item and isinstance(item["function"], dict)
                    fn = item["function"]
                    assert isinstance(fn["name"], str)
                    flags[fn["name"]] = "strict" in fn and bool(fn["strict"])
            sent_tools_strict.append((path, flags))
            if any(flags.values()) and not all(flags.values()):
                nested = _json.dumps(
                    {
                        "error": {
                            "message": (
                                'Prefill server error (400 Bad Request): {"object":"error",'
                                '"message":"Cannot use strict tool with non-strict tool in the same request",'
                                '"type":"BadRequest","param":null,"code":400}'
                            ),
                            "type": "invalid_request_error",
                        }
                    }
                )
                return httpx2.Response(400, json={"message": nested, "type": "invalid_request_error"})
            if path.endswith("/responses"):
                return httpx2.Response(
                    200,
                    json={
                        "id": "resp-test",
                        "object": "response",
                        "created_at": 1700000000,
                        "status": "completed",
                        "model": "test/model-flash",
                        "output": [
                            {
                                "id": "msg-test",
                                "type": "message",
                                "status": "completed",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "ok-resp", "annotations": []}],
                            }
                        ],
                        "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
                    },
                )
            if "stream" in payload and payload["stream"] is True:
                chunk = {
                    "id": "chatcmpl-stream",
                    "object": "chat.completion.chunk",
                    "created": 1700000000,
                    "model": "test/model-flash",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": "ok-stream"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
                }
                sse = f"data: {_json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode("utf-8")
                return httpx2.Response(200, content=sse, headers={"content-type": "text/event-stream"})
            return httpx2.Response(
                200,
                json={
                    "id": "chatcmpl-test",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": "test/model-flash",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
                },
            )

        gw_url = "https://gateway.invalid/v1"
        gw_model = "test/model-flash"
        wire_prof = openai_profile_for_model(gw_url, gw_model)

        async def _run_strict_recovery() -> None:
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(_strict_handler)) as hc:
                client = AsyncOpenAI(api_key="k", base_url=gw_url, max_retries=0, http_client=hc)
                provider = OpenAIProvider(openai_client=client)
                stream_m = AutoUsageOpenAIChatModel(gw_model, provider=provider, profile=wire_prof)
                sibling_m = RecoveringOpenAIChatModel(gw_model, provider=provider, profile=wire_prof)
                _ = sibling_m.profile
                resp_m = RecoveringOpenAIResponsesModel(gw_model, provider=provider, profile=wire_prof)
                _ = resp_m.profile

                mixed_tools = [
                    ToolDefinition(
                        name="all_required_tool",
                        description="all params required",
                        parameters_json_schema={
                            "type": "object",
                            "properties": {"q": {"type": "string"}},
                            "required": ["q"],
                        },
                    ),
                    ToolDefinition(
                        name="optional_param_tool",
                        description="has optional param",
                        parameters_json_schema={
                            "type": "object",
                            "properties": {"q": {"type": "string"}, "limit": {"type": "integer"}},
                            "required": ["q"],
                        },
                    ),
                ]
                req_params = ModelRequestParameters(function_tools=mixed_tools)
                msg: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content="hi")])]

                prepped_settings, prepped_params = stream_m.prepare_request(None, req_params)
                async with stream_m.request_stream(msg, prepped_settings, prepped_params) as stream:
                    async for _ in stream:
                        pass
                    streamed = stream.get()
                assert streamed.parts and isinstance(streamed.parts[0], TextPart)
                assert streamed.parts[0].content == "ok-stream"

                sib_settings, sib_params = sibling_m.prepare_request(None, req_params)
                sib_res = await sibling_m.request(msg, sib_settings, sib_params)
                assert sib_res.parts and isinstance(sib_res.parts[0], TextPart) and sib_res.parts[0].content == "ok"

                resp_settings, resp_params = resp_m.prepare_request(None, req_params)
                resp_res = await resp_m.request(msg, resp_settings, resp_params)
                assert resp_res.parts and isinstance(resp_res.parts[0], TextPart)
                assert resp_res.parts[0].content == "ok-resp"

        asyncio.run(_run_strict_recovery())
        assert sent_tools_strict == [
            ("/v1/chat/completions", {"all_required_tool": True, "optional_param_tool": False}),
            ("/v1/chat/completions", {"all_required_tool": False, "optional_param_tool": False}),
            ("/v1/chat/completions", {"all_required_tool": False, "optional_param_tool": False}),
            ("/v1/responses", {"all_required_tool": False, "optional_param_tool": False}),
        ]

        err_strict_again = ModelHTTPError(
            status_code=400,
            model_name=gw_model,
            body={"error": {"message": "Cannot use strict tool with non-strict tool in the same request"}},
        )
        assert revise_openai_attempt(gw_url, gw_model, err_strict_again, None, ModelRequestParameters()) is None
    finally:
        clear_openai_wire_facts()


def test_meme_pack_create_and_batch_upload_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """新建表情包支持首尾去空格；上传待打标图立即可见；已存在图上传至新包自动关联；待打标成员可移出、打标失败保留归属。"""
    import io

    from PIL import Image
    from fastapi import UploadFile
    from starlette.datastructures import Headers

    import gsuid_core.ai_core.meme.tagger as meme_tagger
    import gsuid_core.webconsole.meme_api as meme_api
    import gsuid_core.ai_core.meme.library as meme_library
    import gsuid_core.ai_core.persona.store as persona_store
    import gsuid_core.webconsole.meme_pack_api as meme_pack_api
    from gsuid_core.webconsole.meme_api import upload_meme
    from gsuid_core.ai_core.meme.library import MemeLibrary
    from gsuid_core.ai_core.meme.pack_model import PackStore
    from gsuid_core.webconsole.meme_pack_api import (
        PackNameBody,
        MemberIdsBody,
        create_meme_pack,
        remove_pack_members,
    )
    from gsuid_core.ai_core.meme.database_model import AiMemeRecord

    def _png_bytes(color: tuple[int, int, int]) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (16, 16), color).save(buf, format="PNG")
        return buf.getvalue()

    async def _upload(
        name: str,
        data: bytes,
        *,
        pack_id: str | None = None,
        auto_tag: bool = True,
    ) -> tuple[int, dict[str, object]]:
        file = UploadFile(file=io.BytesIO(data), filename=name, headers=Headers({"content-type": "image/png"}))
        res: object = await upload_meme(file=file, folder="common", auto_tag=auto_tag, pack_id=pack_id, _={})
        assert isinstance(res, dict)
        status = res["status"]
        payload = res["data"]
        assert isinstance(status, int)
        return status, payload if isinstance(payload, dict) else {}

    async def scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="meme-pack-test.db"):
            monkeypatch.setattr(meme_library, "get_memes_base_path", lambda: tmp_path / "memes")
            monkeypatch.setattr(meme_api, "get_memes_base_path", lambda: tmp_path / "memes")
            monkeypatch.setattr(persona_store, "is_repo_pack", lambda _name: False)

            enqueued: list[str] = []

            async def _fake_enqueue(meme_id: str) -> None:
                enqueued.append(meme_id)

            async def _fake_write_payloads(_ids: list[str] | None = None, *, strict: bool = True) -> None:
                return None

            monkeypatch.setattr(meme_tagger, "enqueue_tag", _fake_enqueue)
            monkeypatch.setattr(meme_library, "write_member_payloads", _fake_write_payloads)
            monkeypatch.setattr(meme_api, "write_member_payloads", _fake_write_payloads)
            monkeypatch.setattr(meme_pack_api, "write_member_payloads", _fake_write_payloads)

            fake_user = make_session_record("admin")

            # 1. 新建表情包并去除首尾空白
            res_a = await create_meme_pack(PackNameBody(name="  测试文件夹A  "), _user=fake_user)
            assert res_a["status"] == 0 and isinstance(res_a["data"], dict)
            pack_a_id = str(res_a["data"]["pack_id"])
            assert res_a["data"]["name"] == "测试文件夹A"

            # 2. 上传新图到新建表情包（auto_tag=True）：立即出现在包统计与待打标成员列表
            img1 = _png_bytes((220, 40, 40))
            st1, d1 = await _upload("a.png", img1, pack_id=pack_a_id)
            assert st1 == 0
            meme1_id = str(d1["meme_id"])
            assert enqueued == [meme1_id]

            summaries = {s.pack_id: s for s in await PackStore.list_summaries()}
            assert summaries[pack_a_id].member_count == 1 and summaries[pack_a_id].tagged_count == 0
            pending_rows, pending_total = await AiMemeRecord.list_pack_members(pack_a_id, status="pending")
            assert pending_total == 1 and [r.meme_id for r in pending_rows] == [meme1_id]

            # 3. 已打标图片再次上传至第二个新建表情包：直接关联而非报错失败
            await AiMemeRecord.update_record(meme1_id, {"status": "tagged"})
            await PackStore.apply_successful_tag(meme1_id)

            res_b = await create_meme_pack(PackNameBody(name="测试文件夹B"), _user=fake_user)
            assert res_b["status"] == 0 and isinstance(res_b["data"], dict)
            pack_b_id = str(res_b["data"]["pack_id"])

            st_dup, d_dup = await _upload("a-copy.png", img1, pack_id=pack_b_id)
            assert st_dup == 0 and d_dup["meme_id"] == meme1_id and d_dup["linked"] is True
            b_rows, b_total = await AiMemeRecord.list_pack_members(pack_b_id, status="tagged")
            assert b_total == 1 and [r.meme_id for r in b_rows] == [meme1_id]

            # 4. 已拒绝图片不会通过重复上传静默恢复
            img2 = _png_bytes((40, 220, 40))
            st2, d2 = await _upload("b.png", img2, auto_tag=False)
            assert st2 == 0
            meme2_id = str(d2["meme_id"])
            await AiMemeRecord.update_record(meme2_id, {"status": "rejected"})
            st_rej, _ = await _upload("b-copy.png", img2, pack_id=pack_b_id)
            assert st_rej == 1

            # 5. 待打标图重复上传：同包返回未新加入，跨包直接关联并出现在待打标成员中
            img3 = _png_bytes((40, 40, 220))
            st3, d3 = await _upload("c.png", img3, pack_id=pack_b_id)
            assert st3 == 0
            meme3_id = str(d3["meme_id"])

            st3_same, d3_same = await _upload("c-copy.png", img3, pack_id=pack_b_id)
            assert st3_same == 0 and d3_same["linked"] is False

            st3_other, d3_other = await _upload("c-copy2.png", img3, pack_id=pack_a_id)
            assert st3_other == 0 and d3_other["linked"] is True
            a_pending_rows, a_pending_total = await AiMemeRecord.list_pack_members(pack_a_id, status="pending")
            assert a_pending_total == 1 and [r.meme_id for r in a_pending_rows] == [meme3_id]

            # 6. 打标失败保留待定归属；移出时一并取消并计入 removed
            await MemeLibrary.mark_tag_failed(meme3_id)
            _, pm_total = await AiMemeRecord.list_pack_members(pack_b_id, status="pending_manual")
            assert pm_total == 1
            res_rm = await remove_pack_members(pack_b_id, MemberIdsBody(meme_ids=[meme3_id]), _user=fake_user)
            assert res_rm["status"] == 0 and isinstance(res_rm["data"], dict)
            assert res_rm["data"]["removed"] == [meme3_id]
            _, pm_total_after = await AiMemeRecord.list_pack_members(pack_b_id, status="pending_manual")
            assert pm_total_after == 0
            reloaded = await AiMemeRecord.get_by_meme_id(meme3_id)
            assert reloaded is not None and reloaded.pending_pack_id == ""

    asyncio.run(scenario())


def test_estimate_model_cost_endpoints() -> None:
    """费用估算接口契约：批量逐项与单估一致、合计为逐项之和、未知模型计 0。"""
    from gsuid_core.webconsole.ai_statistics_api import (
        CostEstimateItem,
        BatchCostEstimateRequest,
        estimate_model_cost,
        estimate_model_cost_batch,
    )

    res = asyncio.run(estimate_model_cost("minimax-m3.1-flash", 1_000_000, 1_000_000, 0, 0, _={}))
    assert res["status"] == 0 and res["data"] is not None
    single_cost = res["data"]["cost"]
    assert single_cost > 0 and res["data"]["currency"] == "USD"

    req = BatchCostEstimateRequest(
        items=[
            CostEstimateItem(model="minimax-m3.1-flash", input_tokens=1_000_000, output_tokens=1_000_000),
            CostEstimateItem(model="minimax-m3.1-flash", input_tokens=1_000_000, output_tokens=0),
            CostEstimateItem(model="unknown-model-xyz", input_tokens=1_000_000, output_tokens=1_000_000),
        ]
    )
    res_batch = asyncio.run(estimate_model_cost_batch(req, _={}))
    assert res_batch["status"] == 0 and res_batch["data"] is not None
    costs = res_batch["data"]["costs"]
    assert len(costs) == 3 and costs[0] == single_cost and costs[2] == 0
    assert res_batch["data"]["total_cost"] == pytest.approx(sum(costs), abs=1e-6)


def test_ai_model_session_decorator_flags() -> None:
    """抽查高频 AI 表方法的读写会话标记：纯读不占写闸门，写入必须进写闸门。

    钉的是 _session_wrapper 的 read_only 闭包标记——装饰器体系（§3.2）是框架稳定契约，
    热路径读方法误用 @with_session 会让全库读悄悄排到写闸门后面，行为测试不可见。
    """
    import inspect

    from gsuid_core.ai_core.budget.models import AIBudgetWhitelist
    from gsuid_core.ai_core.statistics.models import (
        AIHeartbeatMetrics,
        AIHourlyPerformance,
        AIRAGMissStatistics,
        AIGroupUserActivityStats,
    )
    from gsuid_core.ai_core.meme.database_model import AiMemeRecord
    from gsuid_core.ai_core.mcp.credential_store import MCPUserCredential
    from gsuid_core.ai_core.planning.tool_output_store import AIToolOutputRecord

    for fn in (
        AiMemeRecord.get_by_meme_id,
        AiMemeRecord.get_pending_records,
        MCPUserCredential.get_row,
        MCPUserCredential.list_rows_for_config,
        AIBudgetWhitelist.get_entry,
        AIToolOutputRecord.get_by_id,
        AIToolOutputRecord.search,
        AIToolOutputRecord.list_admin,
        AIToolOutputRecord.distinct_tool_names,
        AIHourlyPerformance.get_daily_data,
        AIHourlyPerformance.get_range_data,
        AIHeartbeatMetrics.get_daily_totals_between,
        AIHeartbeatMetrics.get_group_totals_between,
        AIGroupUserActivityStats.get_top_between,
        AIRAGMissStatistics.get_data_between,
    ):
        assert inspect.getclosurevars(fn).nonlocals.get("read_only") is True, fn.__qualname__
    for fn in (
        MCPUserCredential.upsert_row,
        MCPUserCredential.delete_rows_for_config,
        AiMemeRecord.record_usage,
        AIToolOutputRecord.batch_insert_data,
    ):
        assert inspect.getclosurevars(fn).nonlocals.get("read_only") is False, fn.__qualname__


def test_session_logs_task_kind_filter_and_categories(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """会话日志 task_kind 落盘、旧日志兼容推断、能力代理父子筛选及全量人格/兜底来源统计。"""
    import json

    import gsuid_core.ai_core.session_logger as slog_mod
    import gsuid_core.webconsole.ai_session_logs_api as logs_api
    from gsuid_core.ai_core.session_logger import AISessionLogger

    main_dir = tmp_path / "main"
    sub_dir = tmp_path / "subagents"
    main_dir.mkdir()
    sub_dir.mkdir()

    monkeypatch.setattr(slog_mod, "AI_SESSION_LOGS_PATH", main_dir)
    monkeypatch.setattr(slog_mod, "AI_SUBAGENT_LOGS_PATH", sub_dir)
    monkeypatch.setattr(logs_api, "AI_SESSION_LOGS_PATH", main_dir)
    monkeypatch.setattr(logs_api, "AI_SUBAGENT_LOGS_PATH", sub_dir)
    monkeypatch.setattr(logs_api, "_PERSIST_CACHE_PATH", tmp_path / "summary_cache.json")
    monkeypatch.setattr(logs_api, "_BASE_SUMMARY_CACHE", {})
    monkeypatch.setattr(logs_api, "_cache_loaded", True)
    monkeypatch.setattr(logs_api, "_cache_dirty", False)
    monkeypatch.setattr(logs_api, "_unified_cache", None)
    monkeypatch.setattr(logs_api, "_categories_cache", None)
    monkeypatch.setattr(logs_api, "_index_cache", None)
    monkeypatch.setattr(logs_api, "_last_persist_save", 0.0)

    # 1. 新格式日志：AISessionLogger 落盘带 task_kind 的头部
    chat_logger = AISessionLogger(
        session_id="ws:onebot:10001:group:100000001",
        persona_name="测试人格A",
        create_by="Chat",
        task_kind="chat",
    )
    chat_logger.log_user_input("测试消息")
    chat_logger.close()

    cap_logger = AISessionLogger(
        session_id="capagent_render_agent_present_ab12cd",
        create_by="CapabilityAgent",
        is_subagent=True,
        task_kind="capability_agent:render_agent",
    )
    cap_logger.log_user_input("渲染测试卡片")
    cap_logger.close()

    # 同 create_by 下显式带 task_kind 的新日志（用于验证 unmapped_only 口径）
    plugin_chat_logger = AISessionLogger(
        session_id="custom_plugin_session_2",
        create_by="CustomPluginChat",
        task_kind="chat",
    )
    plugin_chat_logger.log_user_input("插件主对话")
    plugin_chat_logger.close()

    # 2. 旧格式磁盘日志（无 task_kind 字段）：验证能力代理后缀剥离、stats_keys 反查与未登记兜底
    def _write_legacy(
        directory: Path,
        name: str,
        *,
        session_id: str,
        create_by: str,
        persona_name: str | None = None,
        is_subagent: bool = False,
        created_at: float = 1700000000.0,
        updated_at: float | None = None,
    ) -> None:
        resolved_updated = created_at + 1 if updated_at is None else updated_at
        payload = {
            "session_id": session_id,
            "session_uuid": name,
            "persona_name": persona_name,
            "create_by": create_by,
            "is_subagent": is_subagent,
            "chain_id": name,
            "segment_index": 0,
            "prev_segment": None,
            "created_at": created_at,
            "updated_at": resolved_updated,
            "ended_at": max(created_at, resolved_updated) + 1,
            "entry_count": 1,
            "type_counts": {"session_created": 1},
            "linked_agents": [],
            "linked_agent_count": 0,
            "entries": [{"type": "session_created", "timestamp": created_at, "data": {}}],
        }
        (directory / f"{name}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    _write_legacy(
        sub_dir,
        "legacy_cap_dev",
        session_id="capagent_custom_worker_agent_kanban_a1b2c3_d4e5f6",
        create_by="CapabilityAgent",
        is_subagent=True,
        created_at=1700000010.0,
    )
    # 名称含 _present_ 关键字的节点：验证正则不会提前贪婪截断
    _write_legacy(
        sub_dir,
        "legacy_cap_present_name",
        session_id="capagent_my_present_agent_adhoc",
        create_by="CapabilityAgent",
        is_subagent=True,
        created_at=1700000015.0,
    )
    _write_legacy(
        sub_dir,
        "legacy_mem_alg",
        session_id="auto_MemAlgebra_group-100000001_deadbeef",
        create_by="MemAlgebra",
        persona_name=" 测试人格B ",
        is_subagent=True,
        created_at=1700000020.0,
    )
    # 创建早但最近活跃（updated_at 最新），用于验证列表按 updated_at 倒序而非 created_at
    _write_legacy(
        main_dir,
        "legacy_proactive",
        session_id="ws:onebot:10001:group:100000002",
        create_by="Proactive_heartbeat",
        persona_name="测试人格A",
        created_at=1700000005.0,
        updated_at=1700000100.0,
    )
    _write_legacy(
        main_dir,
        "legacy_plugin_custom",
        session_id="custom_plugin_session_1",
        create_by="CustomPluginChat",
        created_at=1700000040.0,
    )
    # updated_at=0 验证缺失/零值回退 created_at，不沉底
    _write_legacy(
        main_dir,
        "legacy_unknown_cb",
        session_id="orphan_no_cb_1",
        create_by="",
        created_at=1700000045.0,
        updated_at=0.0,
    )

    async def scenario() -> None:
        cat_resp = await logs_api.get_session_log_categories(_={})
        assert cat_resp["status"] == 0 and cat_resp["data"] is not None
        # 目录、活跃会话与注册表未变时直接命中分类缓存
        cat_resp2 = await logs_api.get_session_log_categories(_={})
        assert cat_resp2["data"] is cat_resp["data"]

        data = cat_resp["data"]
        tk_stats = data["task_kinds"]
        assert tk_stats["chat"]["count"] == 2
        assert tk_stats["capability_agent:render_agent"]["count"] == 1
        assert tk_stats["capability_agent:custom_worker_agent"]["count"] == 1
        assert tk_stats["capability_agent:my_present_agent"]["count"] == 1
        assert tk_stats["memory_algebra"]["count"] == 1

        unmapped_cbs = {item["create_by"]: item["count"] for item in data["unmapped"]}
        assert unmapped_cbs == {"Proactive_heartbeat": 1, "CustomPluginChat": 1, "Unknown": 1}

        persona_counts = {item["persona_name"]: item["count"] for item in data["personas"]}
        assert persona_counts == {"测试人格A": 2, "测试人格B": 1}

        # sidecar 缓存仅存文件原生 task_kind（旧日志保持 None，不固化动态推断结果）
        legacy_mem_key = str(sub_dir / "legacy_mem_alg.json")
        cached_summary = logs_api._BASE_SUMMARY_CACHE[legacy_mem_key][1]
        assert "task_kind" in cached_summary and cached_summary["task_kind"] is None

        # task_kind 筛选：主对话 / 能力代理父项（覆盖全部子代理）/ 单个能力代理
        chat_only = await logs_api.list_session_logs(task_kind="chat", _={})
        assert chat_only["status"] == 0
        assert {i["session_id"] for i in chat_only["data"]["items"]} == {
            "ws:onebot:10001:group:100000001",
            "custom_plugin_session_2",
        }

        all_caps = await logs_api.list_session_logs(task_kind="capability_agent", _={})
        assert {i["task_kind"] for i in all_caps["data"]["items"]} == {
            "capability_agent:render_agent",
            "capability_agent:custom_worker_agent",
            "capability_agent:my_present_agent",
        }

        only_render = await logs_api.list_session_logs(task_kind="capability_agent:render_agent", _={})
        assert [i["session_id"] for i in only_render["data"]["items"]] == ["capagent_render_agent_present_ab12cd"]

        only_dev = await logs_api.list_session_logs(task_kind="capability_agent:custom_worker_agent", _={})
        assert [i["session_id"] for i in only_dev["data"]["items"]] == [
            "capagent_custom_worker_agent_kanban_a1b2c3_d4e5f6"
        ]

        only_present = await logs_api.list_session_logs(task_kind="capability_agent:my_present_agent", _={})
        assert [i["session_id"] for i in only_present["data"]["items"]] == ["capagent_my_present_agent_adhoc"]

        # unmapped_only=True 精确对齐 unmapped 计数；未加时返回该 create_by 全量
        unmapped_plugin = await logs_api.list_session_logs(create_by="CustomPluginChat", unmapped_only=True, _={})
        assert [i["session_id"] for i in unmapped_plugin["data"]["items"]] == ["custom_plugin_session_1"]
        all_plugin = await logs_api.list_session_logs(create_by="CustomPluginChat", _={})
        assert {i["session_id"] for i in all_plugin["data"]["items"]} == {
            "custom_plugin_session_1",
            "custom_plugin_session_2",
        }

        # Unknown 来源、带首尾空格的人格筛选、以及按 task_kind 关键词搜索
        unknown_only = await logs_api.list_session_logs(create_by="Unknown", unmapped_only=True, _={})
        assert [i["session_id"] for i in unknown_only["data"]["items"]] == ["orphan_no_cb_1"]

        persona_b = await logs_api.list_session_logs(persona_name="测试人格B", _={})
        assert [i["session_id"] for i in persona_b["data"]["items"]] == ["auto_MemAlgebra_group-100000001_deadbeef"]

        by_search = await logs_api.list_session_logs(search="memory_algebra", _={})
        assert [i["session_id"] for i in by_search["data"]["items"]] == ["auto_MemAlgebra_group-100000001_deadbeef"]

        # 列表按 updated_at 倒序：创建更早但更新更新的会话靠前，updated_at=0 回退 created_at
        all_resp = await logs_api.list_session_logs(_={})
        all_items = all_resp["data"]["items"]
        sort_keys = [item["updated_at"] or item["created_at"] for item in all_items]
        assert sort_keys == sorted(sort_keys, reverse=True)
        order = [item["session_id"] for item in all_items]
        assert order.index("ws:onebot:10001:group:100000002") < order.index("orphan_no_cb_1")
        assert order.index("orphan_no_cb_1") < order.index("custom_plugin_session_1")
        orphan_item = next(i for i in all_items if i["session_id"] == "orphan_no_cb_1")
        assert orphan_item["updated_at"] == 1700000045.0
        assert orphan_item["updated_at_str"] is not None

        # 产出物与工具落盘：生成时间筛选、摘要/正文 FTS5 检索、详情命中片段与回滚孤儿清理
        from datetime import datetime as _dt

        from sqlalchemy import delete as _sql_delete

        import gsuid_core.webconsole.artifacts_api as art_api
        import gsuid_core.webconsole.tool_outputs_api as to_api
        import gsuid_core.ai_core.planning.outputs_fts as outputs_fts_mod
        from gsuid_core.ai_core.planning.models import AIAgentTask, AIAgentArtifact
        from gsuid_core.ai_core.planning.tool_output_store import AIToolOutputRecord

        art_root = tmp_path / "artifacts_root"
        art_root.mkdir()
        fts_store = outputs_fts_mod.OutputsFtsStore(tmp_path / "outputs_fts.db")
        monkeypatch.setattr(outputs_fts_mod, "ARTIFACT_ROOT", art_root)
        monkeypatch.setattr(outputs_fts_mod, "_DEFAULT_STORE", fts_store)
        monkeypatch.setattr(art_api, "ARTIFACT_ROOT", art_root)
        monkeypatch.setattr(to_api, "ARTIFACT_ROOT", art_root)

        disk_art = art_root / "art_report.md"
        disk_art.write_text("前置背景\n正文隐藏暗号 alpha777 落盘内容\n尾部总结", encoding="utf-8")
        disk_img = art_root / "render.png"
        disk_img.write_bytes(b"\x89PNG\r\n\x1a\nfakeimgpayload")
        disk_nomime_img = art_root / "legacy_nomime.bin"
        disk_nomime_img.write_bytes(b"\x89PNG\r\n\x1a\n\x00nomimebinarysecret")
        disk_hot = art_root / "hot_kana.md"
        hot_kana_text = "熱書きテスト ツールテスト ひらがな検索 本文"
        disk_hot.write_text(hot_kana_text, encoding="utf-8")
        disk_to = art_root / "to_search.md"
        disk_to.write_text("工具落盘正文：命中信号 beta888 与策略复核", encoding="utf-8")

        try:
            async with isolated_sqlite_db(
                tmp_path,
                monkeypatch,
                db_name="outputs-fts-api.db",
                tables=[
                    SQLModel.metadata.tables["aiagenttask"],
                    SQLModel.metadata.tables["aiagentartifact"],
                    SQLModel.metadata.tables["aitooloutputrecord"],
                ],
            ) as (_fts_eng, fts_maker):
                async with fts_maker() as s:
                    s.add_all(
                        [
                            AIAgentTask(
                                id="root_1001",
                                root_task_id="root_1001",
                                goal="测试任务",
                                owner_user_id="100000001",
                                scope_key="group:100000001",
                                bot_id="onebot",
                            ),
                            AIAgentArtifact(
                                id="res_fts_0001",
                                root_task_id="root_1001",
                                task_id="task_1001",
                                from_profile="report_agent",
                                artifact_kind="report",
                                mime="text/markdown",
                                summary="测试日报甲 100%",
                                payload_path=str(disk_art),
                                size_bytes=disk_art.stat().st_size,
                                created_at=_dt(2026, 12, 20, 10, 0, 0),
                                expires_at=_dt(2099, 1, 1, 0, 0, 0),
                            ),
                            AIAgentArtifact(
                                id="res_fts_0002",
                                root_task_id="root_1001",
                                task_id="task_1002",
                                from_profile="render_agent",
                                artifact_kind="output",
                                mime="image/png",
                                summary="测试图片产物",
                                payload_path=str(disk_img),
                                size_bytes=disk_img.stat().st_size,
                                created_at=_dt(2026, 12, 24, 14, 0, 0),
                                expires_at=_dt(2099, 1, 1, 0, 0, 0),
                            ),
                            AIAgentArtifact(
                                id="res_fts_0003",
                                root_task_id="root_1001",
                                task_id="task_1003",
                                from_profile="report_agent",
                                artifact_kind="log",
                                mime="text/plain",
                                summary="测试过期日志",
                                payload_inline="过期日志内容",
                                size_bytes=18,
                                created_at=_dt(2026, 12, 24, 16, 0, 0),
                                expires_at=_dt(2020, 1, 1, 0, 0, 0),
                            ),
                            AIToolOutputRecord(
                                id="to_fts_0001",
                                root_task_id="root_1001",
                                task_id="task_1001",
                                session_id="sess_1",
                                owner_user_id="100000001",
                                scope_key="group_1",
                                tool_name="web_search",
                                summary="工具摘要乙",
                                date_str="2026-12-22",
                                payload_path=str(disk_to),
                                size_bytes=disk_to.stat().st_size,
                                created_at=_dt(2026, 12, 22, 9, 0, 0),
                                expires_at=_dt(2099, 1, 1, 0, 0, 0),
                            ),
                            AIToolOutputRecord(
                                id="to_fts_0002",
                                root_task_id="root_1001",
                                task_id="task_1002",
                                session_id="sess_2",
                                owner_user_id="100000001",
                                scope_key="group_1",
                                tool_name="fetch_doc",
                                summary="工具摘要丙",
                                date_str="2026-12-24",
                                payload_inline="内联正文信号 gamma999",
                                size_bytes=30,
                                created_at=_dt(2026, 12, 24, 18, 0, 0),
                                expires_at=_dt(2099, 1, 1, 0, 0, 0),
                            ),
                        ]
                    )
                    await s.commit()

                admin = make_session_record()
                # 1) 回填未就绪时：摘要搜索自动回退 SQL（且转义 %）+ 生成时间与类型筛选生效
                sql_kw = await art_api.list_artifacts(
                    _=admin,
                    scope="all",
                    keyword="100%",
                    search_body=False,
                    include_expired=False,
                    limit=50,
                    offset=0,
                )
                assert sql_kw["data"]["search_engine"] == "sql"
                assert [i["id"] for i in sql_kw["data"]["items"]] == ["res_fts_0001"]

                day_art = await art_api.list_artifacts(
                    _=admin,
                    scope="all",
                    created_from="2026-12-24",
                    created_to="2026-12-24",
                    search_body=False,
                    include_expired=False,
                    limit=50,
                    offset=0,
                )
                assert [i["id"] for i in day_art["data"]["items"]] == ["res_fts_0002"]

                exp_log = await art_api.list_artifacts(
                    _=admin,
                    scope="all",
                    artifact_kind="log",
                    created_from="2026-12-24",
                    created_to="2026-12-24",
                    search_body=False,
                    include_expired=True,
                    limit=50,
                    offset=0,
                )
                assert [i["id"] for i in exp_log["data"]["items"]] == ["res_fts_0003"]

                fp_meta = await art_api.list_artifact_from_profiles(_=admin, include_expired=False)
                assert "report" in fp_meta["data"]["artifact_kinds"]
                assert "output" in fp_meta["data"]["artifact_kinds"]

                # 2) 对账后：search_body=False 保持 SQL（保留子串与 %/_ 字面量），search_body=True 走 FTS5 正文检索
                upserted, pruned = await outputs_fts_mod.reconcile_outputs_fts_from_sql(store=fts_store)
                assert upserted == 5 and pruned == 0 and fts_store.status()["ready"] is True

                art_meta_only = await art_api.list_artifacts(
                    _=admin,
                    scope="all",
                    keyword="alpha777",
                    search_body=False,
                    include_expired=False,
                    limit=50,
                    offset=0,
                )
                assert art_meta_only["data"]["search_engine"] == "sql" and art_meta_only["data"]["total"] == 0

                art_mid_substr = await art_api.list_artifacts(
                    _=admin,
                    scope="all",
                    keyword="fts_0001",
                    search_body=False,
                    include_expired=False,
                    limit=50,
                    offset=0,
                )
                assert art_mid_substr["data"]["search_engine"] == "sql"
                assert [i["id"] for i in art_mid_substr["data"]["items"]] == ["res_fts_0001"]

                art_pct_after = await art_api.list_artifacts(
                    _=admin, scope="all", keyword="100%", search_body=False, include_expired=False, limit=50, offset=0
                )
                assert art_pct_after["data"]["search_engine"] == "sql"
                assert [i["id"] for i in art_pct_after["data"]["items"]] == ["res_fts_0001"]

                art_full = await art_api.list_artifacts(
                    _=admin,
                    scope="all",
                    keyword="alpha777",
                    search_body=True,
                    include_expired=False,
                    limit=50,
                    offset=0,
                )
                assert art_full["data"]["search_engine"] == "fts"
                assert [i["id"] for i in art_full["data"]["items"]] == ["res_fts_0001"]
                art_det = await art_api.get_artifact_detail("res_fts_0001", _=admin, keyword="alpha777")
                assert any("alpha777" in snip for snip in art_det["data"]["match_snippets"])

                # 二进制图片不索引正文，但仍可按摘要检索
                img_body = await art_api.list_artifacts(
                    _=admin,
                    scope="all",
                    keyword="fakeimgpayload",
                    search_body=True,
                    include_expired=False,
                    limit=50,
                    offset=0,
                )
                assert img_body["data"]["total"] == 0

                # 工具落盘：search_body=False 保持 SQL，search_body=True 走 FTS5 + 详情命中片段
                to_meta = await to_api.list_tool_outputs(
                    _={}, keyword="beta888", search_body=False, include_expired=False, limit=50, offset=0
                )
                assert to_meta["data"]["search_engine"] == "sql" and to_meta["data"]["total"] == 0
                to_full = await to_api.list_tool_outputs(
                    _={}, keyword="beta888", search_body=True, include_expired=False, limit=50, offset=0
                )
                assert to_full["data"]["search_engine"] == "fts"
                assert [i["id"] for i in to_full["data"]["items"]] == ["to_fts_0001"]
                to_det = await to_api.get_tool_output_detail(
                    "to_fts_0001", _={}, preview_chars=12000, keyword="beta888"
                )
                assert any("beta888" in snip for snip in to_det["data"]["match_snippets"])

                to_day = await to_api.list_tool_outputs(
                    _={},
                    created_from="2026-12-23",
                    created_to="2026-12-24",
                    search_body=False,
                    include_expired=False,
                    limit=50,
                    offset=0,
                )
                assert [i["id"] for i in to_day["data"]["items"]] == ["to_fts_0002"]

                # 2.5) demote_prior_image_outputs 只降级同任务 output 图片，不得误改 report 等其他产物
                async with fts_maker() as s:
                    s.add_all(
                        [
                            AIAgentArtifact(
                                id="res_demote_img_old",
                                root_task_id="root_1001",
                                task_id="task_demote_1",
                                from_profile="render_agent",
                                artifact_kind="output",
                                mime="image/png",
                                summary="旧渲染图 demotetag",
                                payload_path="",
                                size_bytes=10,
                                created_at=_dt(2026, 12, 24, 10, 0, 0),
                                expires_at=_dt(2099, 1, 1, 0, 0, 0),
                            ),
                            AIAgentArtifact(
                                id="res_demote_img_new",
                                root_task_id="root_1001",
                                task_id="task_demote_1",
                                from_profile="render_agent",
                                artifact_kind="output",
                                mime="image/png",
                                summary="新渲染图 demotetag",
                                payload_path="",
                                size_bytes=10,
                                created_at=_dt(2026, 12, 24, 11, 0, 0),
                                expires_at=_dt(2099, 1, 1, 0, 0, 0),
                            ),
                            AIAgentArtifact(
                                id="res_demote_rep",
                                root_task_id="root_1001",
                                task_id="task_demote_1",
                                from_profile="report_agent",
                                artifact_kind="report",
                                mime="text/markdown",
                                summary="同任务报告 demotetag",
                                payload_inline="同任务报告正文 demotebody",
                                size_bytes=28,
                                created_at=_dt(2026, 12, 24, 10, 30, 0),
                                expires_at=_dt(2099, 1, 1, 0, 0, 0),
                            ),
                        ]
                    )
                    await s.commit()
                await outputs_fts_mod.reconcile_outputs_fts_from_sql(store=fts_store)
                demoted = await AIAgentArtifact.demote_prior_image_outputs("task_demote_1", "res_demote_img_new")
                assert demoted == 1
                rep_check = await art_api.list_artifacts(
                    _=admin,
                    scope="all",
                    artifact_kind="report",
                    keyword="demotebody",
                    search_body=True,
                    include_expired=False,
                    limit=50,
                    offset=0,
                )
                assert [i["id"] for i in rep_check["data"]["items"]] == ["res_demote_rep"]
                draft_check = await art_api.list_artifacts(
                    _=admin,
                    scope="all",
                    artifact_kind="draft",
                    keyword="demotetag",
                    search_body=True,
                    include_expired=False,
                    limit=50,
                    offset=0,
                )
                assert [i["id"] for i in draft_check["data"]["items"]] == ["res_demote_img_old"]

                # 2.6) 延长 TTL 后对账只同步 expires_at，不重读盘重索引正文
                await art_api.extend_artifact_ttl("res_fts_0001", _=admin, days=90)
                up_ttl, pr_ttl = await outputs_fts_mod.reconcile_outputs_fts_from_sql(store=fts_store)
                assert up_ttl == 0 and pr_ttl == 0

                # 2.7) 热写落盘文档用 body_text_hint，签名与 SQL 一致且支持日文假名检索
                hot_dt = _dt(2026, 12, 24, 19, 0, 0)
                hot_exp = _dt(2099, 1, 1, 0, 0, 0)
                async with fts_maker() as s:
                    s.add_all(
                        [
                            AIAgentArtifact(
                                id="res_hot_kana",
                                root_task_id="root_1001",
                                task_id="task_hot_1",
                                from_profile="report_agent",
                                artifact_kind="report",
                                mime="text/markdown",
                                summary="假名热写回归",
                                payload_inline=None,
                                payload_path=str(disk_hot),
                                size_bytes=disk_hot.stat().st_size,
                                created_at=hot_dt,
                                expires_at=hot_exp,
                            ),
                            AIAgentArtifact(
                                id="res_nomime_bin",
                                root_task_id="root_1001",
                                task_id="task_nomime_1",
                                from_profile="render_agent",
                                artifact_kind="output",
                                mime="",
                                summary="无MIME历史二进制",
                                payload_inline=None,
                                payload_path=str(disk_nomime_img),
                                size_bytes=disk_nomime_img.stat().st_size,
                                created_at=hot_dt,
                                expires_at=hot_exp,
                            ),
                        ]
                    )
                    await s.commit()
                await outputs_fts_mod._index_artifact_snapshots(
                    [
                        outputs_fts_mod.ArtifactFtsSnapshot(
                            doc_id="res_hot_kana",
                            root_task_id="root_1001",
                            task_id="task_hot_1",
                            from_profile="report_agent",
                            artifact_kind="report",
                            mime="text/markdown",
                            summary="假名热写回归",
                            payload_inline=None,
                            payload_path=str(disk_hot),
                            size_bytes=disk_hot.stat().st_size,
                            created_at=hot_dt,
                            expires_at=hot_exp,
                            body_text_hint=hot_kana_text,
                        )
                    ],
                    store=fts_store,
                )
                # 对账仅补录 res_nomime_bin（1 条），不得把已热写的 res_hot_kana 误判为签名失配而重读盘
                up_hot, pr_hot = await outputs_fts_mod.reconcile_outputs_fts_from_sql(store=fts_store)
                assert up_hot == 1 and pr_hot == 0
                kana_hit = await art_api.list_artifacts(
                    _=admin,
                    scope="all",
                    keyword="ツールテスト",
                    search_body=True,
                    include_expired=False,
                    limit=50,
                    offset=0,
                )
                assert kana_hit["data"]["search_engine"] == "fts"
                assert [i["id"] for i in kana_hit["data"]["items"]] == ["res_hot_kana"]
                # 无 MIME 的 PNG 二进制正文被魔数/NUL 拦截，详情自动识别为图片而非 UTF-8 乱码
                nomime_hit = await art_api.list_artifacts(
                    _=admin,
                    scope="all",
                    keyword="nomimebinarysecret",
                    search_body=True,
                    include_expired=False,
                    limit=50,
                    offset=0,
                )
                assert nomime_hit["data"]["total"] == 0
                nomime_det = await art_api.get_artifact_detail("res_nomime_bin", _=admin)
                assert nomime_det["data"]["payload_kind"] == "image"
                assert nomime_det["data"]["mime"] == "image/png"
                assert nomime_det["data"]["payload_preview"] is None

                # 无 MIME 的 PDF 等非图片二进制文件在详情中标记 binary，不产出乱码预览
                disk_pdf = art_root / "legacy_nomime.pdf"
                disk_pdf.write_bytes(b"%PDF-1.7\n\x00pdfsecretbody")
                async with fts_maker() as s:
                    s.add(
                        AIAgentArtifact(
                            id="res_nomime_pdf",
                            root_task_id="root_1001",
                            task_id="task_nomime_2",
                            from_profile="render_agent",
                            artifact_kind="output",
                            mime="",
                            summary="无MIME历史PDF",
                            payload_inline=None,
                            payload_path=str(disk_pdf),
                            size_bytes=disk_pdf.stat().st_size,
                            created_at=hot_dt,
                            expires_at=hot_exp,
                        )
                    )
                    await s.commit()
                pdf_det = await art_api.get_artifact_detail("res_nomime_pdf", _=admin, keyword="pdfsecretbody")
                assert pdf_det["data"]["payload_kind"] == "binary"
                assert pdf_det["data"]["payload_preview"] is None
                assert pdf_det["data"]["match_snippets"] == []

                # 2.8) 对账期在线删除/更新防旧快照回写 + FTS 不可用时对账短路 + 查询词元上限防护
                fts_store.begin_reconcile()
                try:
                    fts_store.delete_docs("artifact", ["res_race_del"])
                    fts_store.update_expires_batch("artifact", [("res_hot_kana", "2099-06-01T00:00:00.000000")])
                    race_entry = outputs_fts_mod.build_artifact_entry(
                        doc_id="res_race_del",
                        root_task_id="root_1001",
                        task_id="task_race",
                        from_profile="report_agent",
                        artifact_kind="report",
                        mime="text/plain",
                        summary="竞态删除测试",
                        payload_inline="竞态复活正文 racedelbody",
                        payload_path="",
                        size_bytes=32,
                        created_at=hot_dt,
                        expires_at=hot_exp,
                    )
                    assert fts_store.upsert_batch([race_entry], skip_reconcile_mutated=True) == 0
                    assert (
                        fts_store.update_expires_batch(
                            "artifact",
                            [("res_hot_kana", "2020-01-01T00:00:00.000000")],
                            skip_reconcile_mutated=True,
                        )
                        == 0
                    )
                finally:
                    fts_store.end_reconcile()
                race_res = fts_store.search(kind="artifact", keyword="racedelbody", include_body=True)
                assert race_res is not None and race_res["total"] == 0
                assert fts_store.list_meta_state("artifact")["res_hot_kana"].expires_at == "2099-06-01T00:00:00.000000"

                disabled_store = outputs_fts_mod.OutputsFtsStore(tmp_path / "disabled_fts.db")
                disabled_store._initialized = True
                disabled_store._fts_available = False
                assert await outputs_fts_mod.reconcile_outputs_fts_from_sql(store=disabled_store) == (0, 0)
                assert disabled_store.status()["ready"] is False and disabled_store.status()["indexing"] is False

                # 2.9) 跨 SQLite 3.43 旧 schema 版本自动重建，避免无 contentless_delete 表 DELETE 崩溃
                import sqlite3 as _sqlite3

                legacy_db = tmp_path / "legacy_schema_fts.db"
                with _sqlite3.connect(str(legacy_db)) as lc:
                    lc.executescript(
                        "CREATE TABLE meta_kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);"
                        "INSERT INTO meta_kv(k, v) VALUES ('schema_version', '3');"
                        "CREATE TABLE doc_meta (rowid INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, "
                        "doc_id TEXT NOT NULL, UNIQUE (kind, doc_id));"
                        "CREATE VIRTUAL TABLE doc_fts USING fts5(meta_text, body_text, content='', detail=column);"
                    )
                migrated_store = outputs_fts_mod.OutputsFtsStore(legacy_db)
                try:
                    migrated_entry = outputs_fts_mod.build_artifact_entry(
                        doc_id="res_mig_1",
                        root_task_id="root_1001",
                        task_id="task_mig",
                        from_profile="report_agent",
                        artifact_kind="report",
                        mime="text/plain",
                        summary="升级迁移回归",
                        payload_inline="迁移正文 migtoken123",
                        payload_path="",
                        size_bytes=24,
                        created_at=hot_dt,
                        expires_at=hot_exp,
                    )
                    assert migrated_store.upsert_batch([migrated_entry]) == 1
                    assert migrated_store.delete_docs("artifact", ["res_mig_1"]) == 1
                finally:
                    migrated_store.close()

                # 2.10) 写事务异常自动回滚，不留脏 transaction；轻量状态接口纯内存返回
                broken_store = outputs_fts_mod.OutputsFtsStore(tmp_path / "rollback_fts.db")
                try:
                    broken_store.ensure_initialized()
                    assert broken_store._write_conn is not None
                    broken_store._write_conn.execute(
                        "CREATE TRIGGER tr_abort_rb BEFORE INSERT ON doc_meta "
                        "WHEN NEW.doc_id = 'res_rb_bad' "
                        "BEGIN SELECT RAISE(ABORT, 'boom'); END;"
                    )
                    broken_store._write_conn.commit()
                    raised = False
                    try:
                        broken_store.upsert_batch(
                            [
                                outputs_fts_mod.FtsDocEntry(
                                    kind="artifact",
                                    doc_id="res_rb_ok",
                                    root_task_id="r",
                                    task_id="t",
                                    owner_user_id="",
                                    scope_key="",
                                    session_id="",
                                    source_name="s",
                                    artifact_kind="output",
                                    created_at="2026-12-24T00:00:00.000000",
                                    expires_at=None,
                                    content_sig="sig",
                                    meta_text="ok",
                                    body_text="ok",
                                ),
                                outputs_fts_mod.FtsDocEntry(
                                    kind="artifact",
                                    doc_id="res_rb_bad",
                                    root_task_id="r",
                                    task_id="t",
                                    owner_user_id="",
                                    scope_key="",
                                    session_id="",
                                    source_name="s",
                                    artifact_kind="output",
                                    created_at="2026-12-24T00:00:00.000000",
                                    expires_at=None,
                                    content_sig="sig",
                                    meta_text="bad",
                                    body_text="bad",
                                ),
                            ]
                        )
                    except _sqlite3.IntegrityError:
                        raised = True
                    assert raised is True
                    assert broken_store._write_conn.in_transaction is False
                    assert broken_store.list_meta_state("artifact") == {}
                finally:
                    broken_store.close()

                status_resp = await art_api.get_outputs_index_status(_=admin)
                assert status_resp["status"] == 0 and "failed" in status_resp["data"]

                # 2.11) 手动重试对账同步返回 indexing=True/failed=False；显式非文本 MIME 与多语种 NFKC 回归
                fts_store.set_progress(indexing=False, failed=True)
                reconcile_resp = await art_api.trigger_outputs_index_reconcile(_=admin)
                assert reconcile_resp["status"] == 0
                assert reconcile_resp["data"]["indexing"] is True
                assert reconcile_resp["data"]["failed"] is False
                if outputs_fts_mod._RECONCILE_TASK is not None:
                    await outputs_fts_mod._RECONCILE_TASK

                disk_audio = art_root / "voice_clip.mp3"
                disk_audio.write_bytes(b"ID3test-non-nul-audio-header")
                async with fts_maker() as s:
                    s.add(
                        AIAgentArtifact(
                            id="res_audio_bin",
                            root_task_id="root_1001",
                            task_id="task_audio_1",
                            from_profile="render_agent",
                            artifact_kind="output",
                            mime="audio/mpeg",
                            summary="显式音频二进制产物",
                            payload_inline=None,
                            payload_path=str(disk_audio),
                            size_bytes=disk_audio.stat().st_size,
                            created_at=hot_dt,
                            expires_at=hot_exp,
                        )
                    )
                    await s.commit()
                audio_det = await art_api.get_artifact_detail("res_audio_bin", _=admin, keyword="ID3test")
                assert audio_det["data"]["payload_kind"] == "binary"
                assert audio_det["data"]["payload_preview"] is None
                assert audio_det["data"]["match_snippets"] == []

                assert "café" in outputs_fts_mod.tokenize_fts_text("ＣＡＦÉ café 안녕하세요")
                assert "안녕하세요" in outputs_fts_mod.tokenize_fts_text("ＣＡＦÉ café 안녕하세요")
                assert outputs_fts_mod.build_fts_query("ＣＡＦÉ 안녕하세요", include_body=True) != ""

                # 对账窗口内在线新增/更新的记录不得被 skip_reconcile_mutated 孤儿清理误删
                fts_store.begin_reconcile()
                try:
                    live_re_entry = outputs_fts_mod.build_artifact_entry(
                        doc_id="res_re_keep",
                        root_task_id="root_1001",
                        task_id="task_keep",
                        from_profile="report_agent",
                        artifact_kind="report",
                        mime="text/plain",
                        summary="对账期在线写入防误删",
                        payload_inline="keepme999",
                        payload_path="",
                        size_bytes=16,
                        created_at=hot_dt,
                        expires_at=hot_exp,
                    )
                    assert fts_store.upsert_batch([live_re_entry]) == 1
                    assert fts_store.delete_docs("artifact", ["res_re_keep"], skip_reconcile_mutated=True) == 0
                finally:
                    fts_store.end_reconcile()
                assert "res_re_keep" in fts_store.list_meta_state("artifact")
                fts_store.delete_docs("artifact", ["res_re_keep"])

                long_fts_q = outputs_fts_mod.build_fts_query("中文长查询防护" * 80, include_body=True)
                assert long_fts_q != "" and long_fts_q.count(" AND ") < 32
                assert outputs_fts_mod.extract_match_snippets(
                    "前置 alpha 后置", "alpha " + " ".join(f"w{i}" for i in range(40))
                )

                # 3) 模拟主库回滚删除记录后二次对账：自动清理侧库孤儿，不留幽灵命中
                await outputs_fts_mod.reconcile_outputs_fts_from_sql(store=fts_store)
                async with fts_maker() as s:
                    await s.execute(_sql_delete(AIAgentArtifact).where(col(AIAgentArtifact.id) == "res_fts_0001"))
                    await s.commit()
                up2, pr2 = await outputs_fts_mod.reconcile_outputs_fts_from_sql(store=fts_store)
                assert up2 == 0 and pr2 == 1
                after_prune = await art_api.list_artifacts(
                    _=admin,
                    scope="all",
                    keyword="alpha777",
                    search_body=True,
                    include_expired=False,
                    limit=50,
                    offset=0,
                )
                assert after_prune["data"]["total"] == 0
        finally:
            if outputs_fts_mod._RECONCILE_TASK is not None and not outputs_fts_mod._RECONCILE_TASK.done():
                outputs_fts_mod._RECONCILE_TASK.cancel()
                await asyncio.gather(outputs_fts_mod._RECONCILE_TASK, return_exceptions=True)
            outputs_fts_mod._RECONCILE_TASK = None
            fts_store.close()

    asyncio.run(scenario())


def test_meme_dual_scale_collection_and_admin_contracts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """双轨缩放(400px不放大/128px出站缓存)、群聊采集归包、强制补全与批量启停契约。"""
    import io

    from PIL import Image

    import gsuid_core.ai_core.meme.tagger as meme_tagger
    import gsuid_core.webconsole.meme_api as meme_api
    import gsuid_core.ai_core.meme.library as meme_library
    import gsuid_core.ai_core.persona.store as persona_store
    from gsuid_core.models import Event
    from gsuid_core.segment import Message
    from gsuid_core.ai_core.meme.filter import MemeFilter
    from gsuid_core.ai_core.meme.tagger import (
        MemeTagResult,
        _merge_complete_missing,
        _strip_negative_usage_clauses,
    )
    from gsuid_core.webconsole.meme_api import (
        MemeUpdateRequest,
        MemeBatchRetagRequest,
        MemeBatchUpdateRequest,
        retag_meme,
        update_meme,
        batch_update_memes,
        batch_retag_pending,
    )
    from gsuid_core.ai_core.meme.observer import (
        _MAX_BASE64_SOURCE_CHARS,
        _source_dedupe_key,
        _extract_image_urls,
    )
    from gsuid_core.ai_core.meme.normalize import (
        prepare_meme_image,
        is_known_outbound_meme,
        record_outbound_variant,
        clear_outbound_meme_cache,
        evict_outbound_meme_cache,
        prepare_outbound_meme_bytes,
    )
    from gsuid_core.ai_core.meme.pack_model import COLLECTED_PACK_ID, PackStore
    from gsuid_core.ai_core.meme.database_model import AiMemeRecord

    def _make_png(w: int, h: int, color: tuple[int, int, int]) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (w, h), color).save(buf, format="PNG")
        return buf.getvalue()

    # 1. 双轨缩放：小图不放大，大图短边缩至 400px，出站缓存短边缩至 128px
    small_png = _make_png(200, 240, (80, 120, 200))
    prep_small = prepare_meme_image(small_png, "image/png")
    assert (prep_small.width, prep_small.height) == (200, 240)

    large_png = _make_png(800, 600, (200, 80, 80))
    prep_large = prepare_meme_image(large_png, "image/png")
    assert min(prep_large.width, prep_large.height) == 400
    assert (prep_large.width, prep_large.height) == (533, 400)

    clear_outbound_meme_cache()
    out_bytes = prepare_outbound_meme_bytes("cache_m1", prep_large.data, prep_large.mime)
    with Image.open(io.BytesIO(out_bytes)) as out_im:
        assert min(out_im.size) == 128
        out_w, out_h = out_im.size
    assert prepare_outbound_meme_bytes("cache_m1", b"ignored_on_cache_hit", "image/png") == out_bytes
    # 未发送（未登记）时不误判；发送成功登记后精确字节与平台重压 JPEG 均识别为已发出副本
    assert is_known_outbound_meme(out_bytes, out_w, out_h) is False
    record_outbound_variant("cache_m1", out_bytes)
    assert is_known_outbound_meme(out_bytes, out_w, out_h) is True
    other_128 = _make_png(128, 128, (10, 200, 30))
    assert is_known_outbound_meme(other_128, 128, 128) is False
    evict_outbound_meme_cache("cache_m1")
    assert is_known_outbound_meme(out_bytes, out_w, out_h) is False

    grad_im = Image.new("RGB", (400, 400))
    grad_im.putdata([((x * 3) % 256, (y * 5) % 256, ((x + y) * 2) % 256) for y in range(400) for x in range(400)])
    grad_buf = io.BytesIO()
    grad_im.save(grad_buf, format="PNG")
    grad_out = prepare_outbound_meme_bytes("cache_grad", grad_buf.getvalue(), "image/png")
    record_outbound_variant("cache_grad", grad_out)
    rejpg_buf = io.BytesIO()
    with Image.open(io.BytesIO(grad_out)) as grad_128:
        gw, gh = grad_128.size
        grad_128.convert("RGB").save(rejpg_buf, format="JPEG", quality=75)
    assert is_known_outbound_meme(rejpg_buf.getvalue(), gw, gh) is True
    evict_outbound_meme_cache("cache_grad")

    # base64 超限直拒与 O(1) 采样指纹区分
    oversized_b64 = "base64://" + ("A" * (_MAX_BASE64_SOURCE_CHARS + 10))
    ev_b64 = Event("OneBot", "900000001", "m_b64", "group", "group_1", "100000001", {}, 6)
    ev_b64.content = [Message("image", oversized_b64), Message("image", "base64://abcd")]
    assert _extract_image_urls(ev_b64) == ["base64://abcd"]
    big_a = "base64://" + ("A" * 8000) + "XXXX" + ("A" * 8000)
    big_b = "base64://" + ("A" * 8000) + "YYYY" + ("A" * 8000)
    assert _source_dedupe_key(big_a) != _source_dedupe_key(big_b)

    # 2. 负向适用句清洗与 complete_missing 手填保护
    assert _strip_negative_usage_clauses("适合用于轻松吐槽，不适合用于严肃道歉。") == "适合用于轻松吐槽"
    existing_rec = AiMemeRecord(
        meme_id="m_keep",
        file_path="common/m_keep.png",
        title="手写标题",
        description="旧短描述",
        ocr_text="",
        custom_tags=["手填标签"],
        emotion_tags=[],
        usage_hint="",
        status="manual",
        enabled=True,
    )
    vlm_tag = MemeTagResult(
        is_meme=True,
        title="模型新标题",
        description="这是一段超过二十五字的详细客观画面描写，用来验证旧短描述会被平滑升级补全。",
        ocr_text="图中配字",
        custom_tags=["模型标签"],
        emotion_tags=["吐槽", "无语"],
        usage_hint="适合用于群聊调侃与轻松吐槽",
        nsfw_score=0.0,
    )
    m_title, m_desc, m_ocr, m_custom, m_emo, m_usage = _merge_complete_missing(existing_rec, vlm_tag)
    assert m_title == "手写标题"
    assert m_custom == ["手填标签"]
    assert m_ocr == "图中配字" and m_emo == ["吐槽", "无语"] and "吐槽" in m_usage
    assert len(m_desc) >= 25

    async def _scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="meme-v2-admin.db"):
            monkeypatch.setattr(meme_library, "get_memes_base_path", lambda: tmp_path / "memes")
            monkeypatch.setattr(meme_api, "get_memes_base_path", lambda: tmp_path / "memes")
            monkeypatch.setattr(persona_store, "is_repo_pack", lambda name: name == "市场只读包")

            enqueued_jobs: list[tuple[str, str]] = []

            async def _fake_enqueue(
                meme_id: str,
                *,
                mode: str = "auto",
            ) -> bool:
                enqueued_jobs.append((meme_id, mode))
                return True

            async def _noop_sync(_rec: AiMemeRecord) -> None:
                return None

            async def _noop_payloads(_ids: list[str] | None = None, *, strict: bool = True) -> None:
                return None

            monkeypatch.setattr(meme_tagger, "enqueue_tag", _fake_enqueue)
            monkeypatch.setattr(meme_library.MemeLibrary, "sync_to_qdrant", staticmethod(_noop_sync))
            monkeypatch.setattr(meme_library, "write_member_payloads", _noop_payloads)
            monkeypatch.setattr(meme_api, "write_member_payloads", _noop_payloads)

            # 3. 群聊采集自动归入「群聊采集」包并立即触发入队
            MemeFilter._daily_counts.clear()
            MemeFilter._rejected_ids.clear()
            await MemeFilter.enqueue(small_png, "image/png", 200, 240, "group_1", "100000001", "")
            assert len(enqueued_jobs) == 1
            col_id = enqueued_jobs[0][0]
            col_rec = await AiMemeRecord.get_by_meme_id(col_id)
            assert col_rec is not None and col_rec.pending_pack_id == COLLECTED_PACK_ID

            # 4. 补齐语义并上线，验证在线 retag 不降级为 pending 且走强制模式
            await PackStore.apply_successful_tag(col_id)
            pack_user = await PackStore.create_pack("自建包")
            pack_repo = await PackStore.create_pack("市场只读包")
            upd_res = await update_meme(
                col_id,
                MemeUpdateRequest(
                    title="测试标题",
                    ocr_text="配字测试",
                    usage_hint="适合用于日常调侃",
                    description="短",
                    status="tagged",
                    pack_ids=[pack_user.pack_id],
                ),
                _={},
            )
            assert upd_res["status"] == 0
            assert await PackStore.pack_ids_of_meme(col_id) == [pack_user.pack_id]

            # 市场只读包修改受阻
            fake_admin = make_session_record("admin")
            repo_err = await batch_update_memes(
                MemeBatchUpdateRequest(meme_ids=[col_id], add_pack_id=pack_repo.pack_id),
                _user=fake_admin,
            )
            assert repo_err["status"] == 1

            # 静态路由 /api/meme/stats 必须注册在 /api/meme/{meme_id} 之前，避免被路径参数吞掉
            from fastapi.routing import APIRoute
            from qdrant_client.http import models as qm

            from gsuid_core.ai_core.rag.qlocal import _match as qlocal_match
            from gsuid_core.webconsole.app_app import app as web_app
            from gsuid_core.ai_core.rag.qmodels import MatchValue as LocalMatchValue

            meme_get_paths = [
                r.path
                for r in web_app.routes
                if isinstance(r, APIRoute)
                and r.methods is not None
                and "GET" in r.methods
                and r.path.startswith("/api/meme/")
            ]
            assert meme_get_paths.index("/api/meme/stats") < meme_get_paths.index("/api/meme/{meme_id}")
            # 本地 Qdrant 布尔匹配必须保留 bool，避免 enabled=False 被误转为整数 0
            bool_matched = qlocal_match(LocalMatchValue(value=False))
            assert isinstance(bool_matched, qm.MatchValue) and bool_matched.value is False

            # 批量停用与强制重识别（在线记录不降级）
            dis_res = await batch_update_memes(
                MemeBatchUpdateRequest(meme_ids=[col_id], enabled=False),
                _user=fake_admin,
            )
            assert dis_res["status"] == 0
            after_dis = await AiMemeRecord.get_by_meme_id(col_id)
            assert after_dis is not None and after_dis.enabled is False

            enqueued_jobs.clear()
            retag_res = await retag_meme(col_id, _={})
            assert retag_res["status"] == 0
            assert enqueued_jobs == [(col_id, "retag_overwrite")]
            still_online = await AiMemeRecord.get_by_meme_id(col_id)
            assert still_online is not None and still_online.status == "tagged"

            # 已填齐 title 与 usage_hint 的精简记录不再误标为待补全；缺 usage_hint 时才入队补全
            assert await AiMemeRecord.list_incomplete_records() == []
            await AiMemeRecord.update_record(col_id, {"usage_hint": ""})
            enqueued_jobs.clear()
            batch_res = await batch_retag_pending(MemeBatchRetagRequest(mode="incomplete"), _={})
            assert batch_res["status"] == 0
            assert enqueued_jobs == [(col_id, "complete_missing")]

    asyncio.run(_scenario())


def test_meme_semantic_retrieval_and_selector_contracts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """二元词面防误召、exact title/ocr 穿透、停用隔离、相对分差截断与小包防死锁。"""
    import gsuid_core.ai_core.meme.library as meme_library
    import gsuid_core.ai_core.meme.selector as meme_selector
    from gsuid_core.ai_core.meme.library import (
        ScoredMeme,
        MemeLibrary,
        compute_lexical_score,
        extract_lexical_terms,
    )
    from gsuid_core.ai_core.meme.selector import pick, commit_pick, select_from_scored
    from gsuid_core.ai_core.meme.pack_model import PackStore
    from gsuid_core.ai_core.meme.database_model import AiMemeRecord

    # 1. 严格二元词以上：禁止单字拆词误命中（「害羞」不命中「害怕」）
    assert extract_lexical_terms("害羞")[1] == ["害羞"]
    rec_fear = AiMemeRecord(
        meme_id="m_fear",
        file_path="common/f.png",
        title="害怕发抖",
        emotion_tags=["害怕", "日常", "卖萌"],
        status="tagged",
        enabled=True,
    )
    assert compute_lexical_score("害羞", rec_fear) == 0.0
    # 泛化老标签仅作极小 tie-breaker（<=0.03），不能单独凑分穿透
    assert compute_lexical_score("日常 卖萌", rec_fear) <= 0.03
    # title 精确命中获得高词面分（>=0.55）
    assert compute_lexical_score("害怕发抖", rec_fear) >= 0.55

    # 2. 相对分差 0.78 截断 + 小包防死锁（不因 1 张/2 张包被全部排除而 PICK_EXHAUSTED）
    rec_hi = AiMemeRecord(meme_id="m_hi", file_path="common/hi.png", title="高分表情", status="tagged")
    rec_lo = AiMemeRecord(meme_id="m_lo", file_path="common/lo.png", title="低分噪声", status="tagged")
    meme_selector._recent_sent.clear()
    meme_selector._send_cooldowns.clear()
    chosen, reason = select_from_scored(
        [ScoredMeme(rec_hi, 0.90, 0.90, 0.0), ScoredMeme(rec_lo, 0.55, 0.55, 0.0)],
        [],
        threshold=0.45,
    )
    assert chosen is not None and chosen.meme_id == "m_hi" and reason == "ok"
    assert "sess_sel_1" not in meme_selector._send_cooldowns

    # 单张候选在纯表情模式下允许连续复用（不死锁）
    commit_pick("sess_sel_1", "m_hi")
    chosen_pure, _ = select_from_scored(
        [ScoredMeme(rec_hi, 0.90, 0.90, 0.0)],
        ["m_hi"],
        threshold=0.45,
        allow_immediate_repeat=True,
    )
    assert chosen_pure is not None and chosen_pure.meme_id == "m_hi"

    async def _scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="meme-v2-search.db"):

            async def _no_embed(_text: str) -> list[float] | None:
                return None

            monkeypatch.setattr(meme_library, "_embed_text", _no_embed)

            pack = await PackStore.create_pack("测试检索包")
            await PackStore.replace_binds("测试人格", [pack.pack_id])
            rec_on = AiMemeRecord(
                meme_id="m_ocr_on",
                file_path="common/on.png",
                title="先吃饭吧",
                ocr_text="事已至此先吃饭吧",
                description="卡通角色端着饭碗淡定摆手",
                emotion_tags=["摆烂", "淡定"],
                usage_hint="适合用于聊不下去了顺势转移到吃饭",
                status="tagged",
                enabled=True,
            )
            rec_off = AiMemeRecord(
                meme_id="m_ocr_off",
                file_path="common/off.png",
                title="先吃饭吧停用版",
                ocr_text="事已至此先吃饭吧",
                status="tagged",
                enabled=False,
            )
            await AiMemeRecord.insert_record(rec_on)
            await AiMemeRecord.insert_record(rec_off)
            await PackStore.add_member(pack.pack_id, rec_on.meme_id)
            await PackStore.add_member(pack.pack_id, rec_off.meme_id)

            # exact ocr_text 穿透（即使向量模型离线），且停用表情严格被排除
            hits = await MemeLibrary.search_scored(
                "事已至此先吃饭吧",
                pack_ids=(pack.pack_id,),
                top_k=5,
                score_threshold=0.45,
                include_disabled=False,
            )
            assert [h.record.meme_id for h in hits] == ["m_ocr_on"]

            # 管理端 include_disabled=True 可查到停用项
            admin_hits = await MemeLibrary.search_scored(
                "事已至此先吃饭吧",
                pack_ids=(pack.pack_id,),
                top_k=5,
                score_threshold=0.45,
                include_disabled=True,
            )
            assert {h.record.meme_id for h in admin_hits} == {"m_ocr_on", "m_ocr_off"}

            # pick(commit=False) 命中但不消费冷却
            meme_selector._send_cooldowns.clear()
            meme_selector._recent_sent.clear()
            picked, pick_reason = await pick(
                "事已至此先吃饭吧",
                persona="测试人格",
                session_id="sess_pick_1",
                commit=False,
            )
            assert picked is not None and picked.meme_id == "m_ocr_on" and pick_reason == "ok"
            assert "sess_pick_1" not in meme_selector._send_cooldowns

    asyncio.run(_scenario())


def test_ai_statistics_range_and_detail_contracts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AI 统计区间聚合与按需明细契约：DB 历史与今日内存合并无重复计数，小时性能含样本数。"""
    from gsuid_core.ai_core.statistics.models import (
        AIDailyStatistics,
        AIHeartbeatMetrics,
        AITokenUsageByType,
        AIHourlyPerformance,
        AIRAGMissStatistics,
        AITokenUsageByModel,
        AIGroupUserActivityStats,
    )
    from gsuid_core.ai_core.statistics.manager import StatisticsManager
    from gsuid_core.ai_core.statistics.dataclass_models import BotState, HourlyPerformanceEntry

    async def _scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="stats-detail.db"):
            day1 = "2026-11-01"
            day2 = "2026-11-02"

            await AIDailyStatistics.upsert_daily_stats(
                date=day1,
                total_input_tokens=1000,
                total_output_tokens=200,
                total_cache_read_tokens=400,
                user_turn_count=5,
                agent_run_count=10,
                root_agent_run_count=6,
                nested_agent_run_count=4,
                user_turn_agent_run_count=9,
                user_turn_input_tokens=900,
                user_turn_output_tokens=180,
                avg_latency=2.0,
                p95_latency=5.0,
                latency_sample_count=10,
                intent_chat_count=3,
                intent_tool_count=2,
                trigger_mention_count=4,
                trigger_heartbeat_count=1,
                api_timeout_count=1,
                memory_observations=12,
                memory_ingestions=10,
                memory_retrievals=7,
            )
            await AITokenUsageByModel.upsert_token_usage(day1, "model-a", 1000, 200, 400, 0)
            await AITokenUsageByType.upsert_token_usage(day1, "chat", 1000, 200, 400, 0, request_count=8)
            await AIRAGMissStatistics.upsert_rag_stats(day1, hit_count=6, miss_count=4)
            await AIHeartbeatMetrics.upsert_heartbeat_decision(day1, "group_1", True)
            await AIHeartbeatMetrics.upsert_heartbeat_decision(day1, "group_1", False)
            # 模拟今日已落库过一次，验证内存态合并时不会与 DB 今日行双重累加
            await AIHeartbeatMetrics.upsert_heartbeat_decision(day2, "group_1", True)
            await AIGroupUserActivityStats.upsert_activity(day1, "group_1", "100000001", 3, 20)
            await AIGroupUserActivityStats.upsert_activity(day2, "group_1", "100000001", 99, 999)
            await AIHourlyPerformance.upsert_performance(
                date=day1,
                hour=9,
                provider="openai",
                model_name="model-a",
                request_count=4,
                ttft_min_ms=100.0,
                ttft_max_ms=300.0,
                ttft_sum_ms=800.0,
                ttft_sample_count=4,
                tps_min=20.0,
                tps_max=40.0,
                tps_sum=120.0,
                tps_sample_count=4,
                input_tokens=1000,
                output_tokens=200,
                tool_call_count=2,
            )

            mgr = object.__new__(StatisticsManager)
            mgr._initialized = True
            mgr._today = day2
            mgr._bot_state = BotState()
            mgr._rag = {"hit": 4, "miss": 1, "documents": {}}
            mgr._hourly_perf = {}
            mgr.record_token_usage("model-a", "chat", 500, 100, 200, 0, request_count=3)
            mgr.record_token_usage("model-b", "sub_agent", 300, 50, 0, 0, request_count=2)
            mgr.record_agent_run(
                owns_user_turn=True,
                under_user_turn=True,
                is_nested=False,
                input_tokens=500,
                output_tokens=100,
            )
            mgr.record_agent_run(
                owns_user_turn=False,
                under_user_turn=True,
                is_nested=True,
                input_tokens=300,
                output_tokens=50,
            )
            mgr.record_latency(4.0)
            mgr.record_intent("chat")
            mgr.record_trigger("mention")
            mgr.record_heartbeat_decision("group_1", True)
            mgr.record_heartbeat_decision("group_2", False)
            mgr.record_activity("group_1", "100000001", 2, 10)
            mgr.record_memory_observation(5)
            live_perf = HourlyPerformanceEntry()
            live_perf.update(ttft_ms=500.0, tps=50.0, input_tokens=500, output_tokens=100, tool_call_count=1)
            mgr._hourly_perf[(day2, 10, "openai", "model-a")] = live_perf

            rng = await mgr.get_token_usage_by_range(day1, day2)
            assert rng["efficiency"]["root_agent_run_count"] == 7
            assert rng["efficiency"]["nested_agent_run_count"] == 5
            assert rng["intent_distribution"]["chat"]["count"] == 4
            assert rng["trigger_distribution"]["mention"]["count"] == 5
            assert rng["rag"]["hit_count"] == 10 and rng["rag"]["miss_count"] == 5
            assert rng["heartbeat"]["should_speak_true"] == 2
            assert rng["heartbeat"]["should_speak_false"] == 2
            assert rng["memory"]["observations"] == 17
            assert rng["daily"][0]["avg_latency"] == 2.0 and rng["daily"][0]["error_total"] == 1
            assert rng["daily"][1]["rag_hit_count"] == 4 and rng["daily"][1]["heartbeat_should_speak_true"] == 1

            perf_rows = await mgr.get_hourly_performance_by_range(day1, day2)
            assert len(perf_rows) == 2
            assert perf_rows[0]["ttft_sample_count"] == 4 and perf_rows[1]["date"] == day2
            assert perf_rows[1]["tps_sample_count"] == 1

            by_model_trend = await mgr.get_token_trend_breakdown(day1, day2, "model")
            assert by_model_trend["dates"] == [day1, day2]
            assert by_model_trend["series"][0]["name"] == "model-a"
            assert by_model_trend["series"][0]["daily_tokens"] == [1200, 600]

            by_type_trend = await mgr.get_token_trend_breakdown(day1, day2, "type")
            assert by_type_trend["series"][0]["name"] == "chat"
            assert by_type_trend["series"][0]["daily_requests"] == [8, 3]

            hb_groups = await mgr.get_heartbeat_groups_by_range(day1, day2)
            g1 = next(item for item in hb_groups if item["group_id"] == "group_1")
            # day1(1 true, 1 false) + day2 live(1 true, 0 false)，跳过 DB 中 day2 的重复行
            assert g1["should_speak_true"] == 2 and g1["should_speak_false"] == 1

            users = await mgr.get_active_users_by_range(day1, day2, limit=10)
            # day1(3, 20) + day2 live(2, 10)，跳过 DB 中 day2(99, 999) 的重复行
            assert users == [{"group_id": "group_1", "user_id": "100000001", "ai_interaction": 5, "message_count": 30}]

    asyncio.run(_scenario())


def test_global_val_restart_persistence_and_load_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """核心统计重启回载：无明细 Summary 不归零、三态加载闸门与自愈合并、并发快照、日切与旧文件归档。"""
    import logging
    import datetime
    from copy import deepcopy

    import gsuid_core.global_val as gv
    import gsuid_core.utils.database.startup as db_startup
    import gsuid_core.buildin_plugins.core_command.core_backup as core_backup_mod
    import gsuid_core.buildin_plugins.core_command.core_status as core_status_mod
    from gsuid_core.aps import scheduler
    from gsuid_core.bot import Bot, _Bot
    from gsuid_core.models import Event, Message
    from gsuid_core.handler import count_data
    from gsuid_core.trigger import Trigger
    from gsuid_core.utils.plugins_config.models import GsIntConfig
    from gsuid_core.utils.plugins_config.gs_config import StringConfig, all_config_list, dashboard_config
    from gsuid_core.utils.database.global_val_models import (
        DataType,
        CoreTraffic,
        CoreDataSummary,
        CoreDataAnalysis,
    )
    from gsuid_core.utils.plugins_config.dashboard_config import (
        DASHBOARD_CONFIG,
        MAX_DATA_RETENTION_DAYS,
        DEFAULT_DATA_RETENTION_DAYS,
    )
    from gsuid_core.buildin_plugins.core_command.core_config_cmd._setter import parse_val

    class _CaptureBot(Bot):
        def __init__(self, ev: Event) -> None:
            super().__init__(_Bot("onebot"), ev)
            self.sent: list[str] = []

        async def send(
            self,
            message: Message | list[Message] | str | bytes | list[str],
            at_sender: bool = False,
            extra_metadata: Mapping[str, object] | None = None,
            wait_recall: bool = False,
        ) -> list[str] | None:
            del at_sender, extra_metadata, wait_recall
            self.sent.append(str(message))
            return None

    def _reset_gv_state() -> None:
        gv.clear_runtime_global_val()
        gv._load_ok = False
        gv._traffic_load_ok = False
        gv._traffic_load_fail_logged = False
        gv._traffic_skip_warned = False
        gv._traffic_saved = None
        gv.bot_traffic.update(gv._empty_bot_traffic())

    async def _scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="global-val-persist.db"):
            today = datetime.date.today()
            yesterday = today - datetime.timedelta(days=1)

            # 1. Summary 存在但 CoreDataAnalysis 为空（纯聊天/无命令日）：重启回载必须保留计数与用户/群下界
            _reset_gv_state()
            await CoreDataSummary.batch_insert_data_with_update(
                [
                    CoreDataSummary(
                        receive=50,
                        send=20,
                        command=10,
                        image=3,
                        user_count=8,
                        group_count=2,
                        date=today,
                        bot_id="onebot",
                        bot_self_id="900000001",
                    )
                ],
                ["receive", "send", "command", "image", "user_count", "group_count"],
                ["date", "bot_id", "bot_self_id"],
            )
            assert await gv.load_all_global_val() is True
            loaded_pv = gv.get_platform_val("onebot", "900000001")
            assert (loaded_pv["receive"], loaded_pv["send"], loaded_pv["command"], loaded_pv["image"]) == (
                50,
                20,
                10,
                3,
            )
            assert (loaded_pv["user_count"], loaded_pv["group_count"]) == (8, 2)

            sp_only = await gv.get_sp_val("onebot", "900000001", today)
            assert sp_only["receive"] == 50 and sp_only["user_count"] == 8
            all_only = await gv.get_global_val(None, None, 0)
            assert all_only["receive"] == 50 and all_only["group_count"] == 2

            # 触发一次命令后：user_count/group_count 保持下界不倒退，写库后单调增长
            loaded_pv["receive"] += 1
            ev = Event("onebot", "900000001", "m1", "group", "group_1", "100000001", {}, 6, real_bot_id="onebot")

            async def _noop_cmd(_bot: Bot, _ev: Event) -> None:
                return None

            trig = Trigger("command", "测试命令", _noop_cmd)
            await count_data(ev, trig)
            await gv.save_all_global_val(0)
            row = await CoreDataSummary.base_select_data(date=today, bot_id="onebot", bot_self_id="900000001")
            assert row is not None
            assert (row.receive, row.send, row.command, row.image, row.user_count, row.group_count) == (
                51,
                20,
                11,
                3,
                8,
                2,
            )

            # 2. 读库失败时闸门拦截写库（防 0 覆盖）；恢复后自动重试并合并加载前增量
            _reset_gv_state()
            orig_summary_select = CoreDataSummary.select_rows

            async def _fail_summary(**_kw: object) -> Sequence[CoreDataSummary]:
                raise OperationalError("SELECT", {}, Exception("db down"))

            monkeypatch.setattr(CoreDataSummary, "select_rows", classmethod(lambda cls, **kw: _fail_summary(**kw)))
            assert await gv.load_all_global_val() is False
            gv.get_platform_val("onebot", "900000001")["receive"] += 3
            await gv.save_all_global_val(0)
            monkeypatch.setattr(CoreDataSummary, "select_rows", orig_summary_select)

            still_safe = await CoreDataSummary.base_select_data(date=today, bot_id="onebot", bot_self_id="900000001")
            assert still_safe is not None and still_safe.receive == 51

            # DB 恢复后再保存：合并 51 + 3 = 54，不丢增量也不归零
            await gv.save_all_global_val(0)
            merged_row = await CoreDataSummary.base_select_data(date=today, bot_id="onebot", bot_self_id="900000001")
            assert merged_row is not None and merged_row.receive == 54

            # 新 Bot 首发写入不受闸门误杀
            gv.get_platform_val("onebot", "900000002")["receive"] += 7
            await gv.save_all_global_val(0)
            new_bot_row = await CoreDataSummary.base_select_data(date=today, bot_id="onebot", bot_self_id="900000002")
            assert new_bot_row is not None and new_bot_row.receive == 7

            # 3. 单 Bot 明细加载失败只阻塞该 Bot，其余 Bot 照常保存；重复失败降级 debug 不刷屏
            _reset_gv_state()
            orig_analysis_select = CoreDataAnalysis.select_rows

            async def _fail_bot1_analysis(distinct: bool = False, **kw: object) -> Sequence[CoreDataAnalysis]:
                if "bot_self_id" in kw and kw["bot_self_id"] == "900000001":
                    raise OperationalError("SELECT", {}, Exception("bot1 locked"))
                return await orig_analysis_select(distinct=distinct, **kw)

            def _info_levels() -> list[str]:
                return [r.levelname for r in caplog.records if r.name == "GsCore" and r.levelno >= logging.INFO]

            with caplog.at_level(logging.INFO, logger="GsCore"):
                caplog.clear()
                monkeypatch.setattr(
                    CoreDataAnalysis, "select_rows", classmethod(lambda cls, **kw: _fail_bot1_analysis(**kw))
                )
                assert await gv.load_all_global_val() is False
                assert ("onebot", "900000001") in gv.bot_load_failed
                assert ("onebot", "900000002") in gv.bot_loaded
                levels_first = _info_levels()
                assert "ERROR" in levels_first and "SUCCESS" not in levels_first

                gv.get_platform_val("onebot", "900000001")["receive"] += 2
                gv.get_platform_val("onebot", "900000002")["receive"] += 4
                caplog.clear()
                await gv.save_all_global_val(0)
                # 首次跳过写库打一次 WARNING，之后同 Bot 持续失败全部降级为 DEBUG
                assert _info_levels() == ["WARNING"]

                caplog.clear()
                await gv.save_all_global_val(0)
                assert _info_levels() == []

                b1 = await CoreDataSummary.base_select_data(date=today, bot_id="onebot", bot_self_id="900000001")
                b2 = await CoreDataSummary.base_select_data(date=today, bot_id="onebot", bot_self_id="900000002")
                assert b1 is not None and b1.receive == 54
                assert b2 is not None and b2.receive == 11

                monkeypatch.setattr(CoreDataAnalysis, "select_rows", orig_analysis_select)
                caplog.clear()
                await gv.save_all_global_val(0)
                assert _info_levels() == ["SUCCESS"]
                b1_recovered = await CoreDataSummary.base_select_data(
                    date=today, bot_id="onebot", bot_self_id="900000001"
                )
                assert b1_recovered is not None and b1_recovered.receive == 56

            # 脏集合写失败回补 + 遍历期间并发新增 Bot 不抛 RuntimeError
            gv.mark_command_dirty("onebot", "900000001", DataType.USER, "100000001", "测试命令")
            orig_upsert = CoreDataAnalysis.upsert_command_counts

            async def _fail_upsert(_rows: Sequence[CoreDataAnalysis]) -> None:
                gv.get_platform_val("onebot", "900000099")["receive"] += 1
                raise OperationalError("INSERT", {}, Exception("write busy"))

            monkeypatch.setattr(
                CoreDataAnalysis, "upsert_command_counts", classmethod(lambda cls, rows: _fail_upsert(rows))
            )
            await gv.save_all_global_val(0)
            assert (DataType.USER, "100000001", "测试命令") in gv.bot_dirty["onebot"]["900000001"]
            monkeypatch.setattr(CoreDataAnalysis, "upsert_command_counts", orig_upsert)

            # 4. CoreTraffic 加载闸门 + 日切写入昨日日期并清空运行态
            gv._traffic_load_ok = False
            gv._traffic_saved = None
            gv.bot_traffic.update(gv._empty_bot_traffic())
            await CoreTraffic.batch_insert_data_with_update(
                [CoreTraffic(max_qps=12.5, total_count=40, total_time=8.0, date=today)],
                ["max_qps", "total_count", "total_time"],
                ["date"],
            )
            assert await gv.load_bot_max_qps() is True
            gv.bot_traffic["total_count"] += 5
            await gv.rollover_global_val()
            assert gv.bot_val == {} and gv.bot_dirty == {} and gv.bot_summary_saved == {}
            assert gv.bot_loaded == set() and gv.bot_load_failed == set() and gv._load_ok is True
            assert gv.bot_traffic["total_count"] == 0 and gv._traffic_load_ok is True
            y_summary = await CoreDataSummary.base_select_data(date=yesterday, bot_id="onebot", bot_self_id="900000001")
            y_traffic = await CoreTraffic.base_select_data(date=yesterday)
            assert y_summary is not None and y_summary.receive == 56
            assert y_traffic is not None and y_traffic.total_count == 45

            # 5. move_database 归档旧版 JSON 而不是删除
            fake_global_dir = tmp_path / "legacy_global"
            fake_global_dir.mkdir()
            legacy_file = fake_global_dir / "old_stats.json"
            legacy_file.write_text('{"receive": 9}', encoding="utf-8")
            monkeypatch.setattr(db_startup, "global_val_path", fake_global_dir)
            monkeypatch.setattr(db_startup, "get_res_path", lambda: tmp_path / "data" / "res")
            await db_startup.move_database()
            assert not legacy_file.exists()
            archived = fake_global_dir / "_legacy_backup" / "old_stats.json"
            assert archived.is_file() and archived.read_text(encoding="utf-8") == '{"receive": 9}'

            # 6. 定时任务覆盖 0 点（不再 hour=1-23）且按每 2 分钟同步
            sync_job = next(j for j in scheduler.get_jobs() if j.func is core_status_mod._scheduled_save_global_val_all)
            fields = {f.name: str(f) for f in sync_job.trigger.fields}
            assert fields["hour"] == "*" and fields["minute"] == "*/2"

            # 7a. 日切重试合并：昨日加载失败但在 00:00 前恢复的 Bot 与流量可救回全天增量
            gv.bot_load_failed.add(("onebot", "900000001"))
            gv.get_platform_val("onebot", "900000001")["receive"] += 9
            gv._traffic_load_ok = False
            gv._traffic_saved = None
            gv.bot_traffic["total_count"] += 100
            await gv.rollover_global_val()
            y_summary2 = await CoreDataSummary.base_select_data(
                date=yesterday, bot_id="onebot", bot_self_id="900000001"
            )
            y_traffic2 = await CoreTraffic.base_select_data(date=yesterday)
            assert y_summary2 is not None and y_summary2.receive == 65
            assert y_traffic2 is not None and y_traffic2.total_count == 145

            # 7b. 日切时 DB 仍故障：跳过覆盖昨日基线，但仍清理运行态并解锁新日
            orig_traffic_select = CoreTraffic.select_rows

            async def _fail_traffic(**_kw: object) -> Sequence[CoreTraffic]:
                raise OperationalError("SELECT", {}, Exception("traffic locked"))

            monkeypatch.setattr(
                CoreDataAnalysis, "select_rows", classmethod(lambda cls, **kw: _fail_bot1_analysis(**kw))
            )
            monkeypatch.setattr(CoreTraffic, "select_rows", classmethod(lambda cls, **kw: _fail_traffic(**kw)))
            gv.bot_load_failed.add(("onebot", "900000001"))
            gv.get_platform_val("onebot", "900000001")["receive"] += 3
            gv._traffic_load_ok = False
            gv._traffic_saved = None
            gv.bot_traffic["total_count"] += 7
            await gv.rollover_global_val()
            monkeypatch.setattr(CoreDataAnalysis, "select_rows", orig_analysis_select)
            monkeypatch.setattr(CoreTraffic, "select_rows", orig_traffic_select)
            y_summary3 = await CoreDataSummary.base_select_data(
                date=yesterday, bot_id="onebot", bot_self_id="900000001"
            )
            y_traffic3 = await CoreTraffic.base_select_data(date=yesterday)
            assert y_summary3 is not None and y_summary3.receive == 65
            assert y_traffic3 is not None and y_traffic3.total_count == 145
            assert gv._load_ok is True and gv._traffic_load_ok is True

            # 8. 状态命令：群聊只统计本群调用（无记录归 0 不串到用户桶），私聊无记录不报错
            from typing import Literal

            pv_status = gv.get_platform_val("onebot", "900000001")
            pv_status["group"]["group_1"] = {"cmd_a": 2, "cmd_b": 1}
            pv_status["group"]["group_2"] = {"cmd_a": 5}
            pv_status["user"]["100000001"] = {"cmd_a": 8}

            status_cases: tuple[tuple[Literal["group", "direct"], str | None, str, int], ...] = (
                ("group", "group_1", "100000001", 3),
                ("group", "group_3", "100000001", 0),
                ("direct", None, "100000001", 8),
                ("direct", None, "100000002", 0),
            )
            for user_type, group_id, user_id, expected_session_calls in status_cases:
                status_ev = Event(
                    "onebot",
                    "900000001",
                    "m_status",
                    user_type,
                    group_id,
                    user_id,
                    {},
                    0,
                    real_bot_id="onebot",
                )
                cap_bot = _CaptureBot(status_ev)
                await core_status_mod.send_core_status_msg(cap_bot, status_ev)
                assert len(cap_bot.sent) == 1
                assert cap_bot.sent[0].endswith(f"当前会话调用：{expected_session_calls}")

            # 9. 数据看板保留期：默认 1000 天、边界日保留、<=0/超大值不删不溢出、跨批删除及 clear_cache 接线
            retention_item = DASHBOARD_CONFIG["DataRetentionDays"]
            assert dashboard_config.config_name == "GsCore数据看板配置"
            assert isinstance(retention_item, GsIntConfig)
            assert retention_item.data == DEFAULT_DATA_RETENTION_DAYS == 1000
            assert retention_item.max_value == MAX_DATA_RETENTION_DAYS == 36500
            assert retention_item.options == []
            assert parse_val(retention_item, "730") == 730
            assert parse_val(retention_item, str(MAX_DATA_RETENTION_DAYS + 1)) is None

            expired_day = today - datetime.timedelta(days=1200)
            boundary_day = today - datetime.timedelta(days=1000)
            mid_day = today - datetime.timedelta(days=100)
            recent_day = today - datetime.timedelta(days=30)
            await CoreDataSummary.batch_insert_data_with_update(
                [
                    CoreDataSummary(receive=1, date=day, bot_id="onebot", bot_self_id="900000003")
                    for day in (expired_day, boundary_day, mid_day, recent_day)
                ],
                ["receive"],
                ["date", "bot_id", "bot_self_id"],
            )
            # 写入 405 条过期明细覆盖跨 400 行分块删除循环，另留边界/近期明细验证精确截断
            batch_expired_rows = [
                CoreDataAnalysis(
                    data_type=DataType.USER,
                    target_id=f"10000{idx:04d}",
                    command_name="测试命令",
                    command_count=1,
                    date=expired_day,
                    bot_id="onebot",
                    bot_self_id="900000003",
                )
                for idx in range(405)
            ]
            retained_rows = [
                CoreDataAnalysis(
                    data_type=DataType.USER,
                    target_id="100000001",
                    command_name="测试命令",
                    command_count=1,
                    date=day,
                    bot_id="onebot",
                    bot_self_id="900000003",
                )
                for day in (boundary_day, mid_day, recent_day)
            ]
            await CoreDataAnalysis.batch_insert_data_with_update(
                [*batch_expired_rows, *retained_rows],
                ["command_count"],
                ["date", "data_type", "target_id", "command_name", "bot_id", "bot_self_id"],
            )

            async def _summary_row(day: datetime.date) -> CoreDataSummary | None:
                return await CoreDataSummary.base_select_data(date=day, bot_id="onebot", bot_self_id="900000003")

            for safe_days in (0, -5, 10**9):
                await CoreDataSummary.delete_outdate(safe_days)
                await CoreDataAnalysis.delete_outdate(safe_days)
            assert await _summary_row(expired_day) is not None
            assert len(await CoreDataAnalysis.get_sp_data(expired_day, "onebot", "900000003")) == 405

            await CoreDataSummary.delete_outdate()
            await CoreDataAnalysis.delete_outdate()
            assert await _summary_row(expired_day) is None
            assert len(await CoreDataAnalysis.get_sp_data(expired_day, "onebot", "900000003")) == 0
            assert await _summary_row(boundary_day) is not None
            assert len(await CoreDataAnalysis.get_sp_data(boundary_day, "onebot", "900000003")) == 1

            tmp_cfg_name = "GsCore数据看板配置测试临时"
            tmp_dashboard_cfg = StringConfig(
                tmp_cfg_name,
                tmp_path / "dashboard_config.json",
                deepcopy(DASHBOARD_CONFIG),
            )
            try:
                monkeypatch.setattr(core_backup_mod, "dashboard_config", tmp_dashboard_cfg)
                assert tmp_dashboard_cfg.set_config("DataRetentionDays", 0) is True
                await core_backup_mod.clear_cache()
                assert await _summary_row(boundary_day) is not None
                assert await _summary_row(mid_day) is not None

                assert tmp_dashboard_cfg.set_config("DataRetentionDays", 60) is True
                await core_backup_mod.clear_cache()
                assert await _summary_row(boundary_day) is None
                assert await _summary_row(mid_day) is None
                assert len(await CoreDataAnalysis.get_sp_data(mid_day, "onebot", "900000003")) == 0
                assert await _summary_row(recent_day) is not None
                assert len(await CoreDataAnalysis.get_sp_data(recent_day, "onebot", "900000003")) == 1
            finally:
                all_config_list.pop(tmp_cfg_name, None)

            # 10. 每日命令接口：已注册命令带插件名，未注册命令给空串
            await CoreDataAnalysis.batch_insert_data_with_update(
                [
                    CoreDataAnalysis(
                        data_type=DataType.USER,
                        target_id="100000099",
                        command_name="看板注册命令",
                        command_count=3,
                        date=today,
                        bot_id="onebot",
                        bot_self_id="900000099",
                    ),
                    CoreDataAnalysis(
                        data_type=DataType.USER,
                        target_id="100000099",
                        command_name="看板未注册命令",
                        command_count=2,
                        date=today,
                        bot_id="onebot",
                        bot_self_id="900000099",
                    ),
                ],
                ["command_count"],
                ["date", "data_type", "target_id", "command_name", "bot_id", "bot_self_id"],
            )
            from starlette.requests import Request as StarletteRequest

            import gsuid_core.webconsole.dashboard_api as dashboard_api_mod

            monkeypatch.setattr(
                dashboard_api_mod,
                "keyword_plugin_map",
                lambda: {"看板注册命令": "TestPlugin"},
            )
            request = StarletteRequest(
                {"type": "http", "method": "GET", "path": "/api/dashboard/daily/commands", "headers": []}
            )
            response = await dashboard_api_mod.get_daily_commands(
                request,
                today.isoformat(),
                "900000099:onebot",
                {"user": "tester"},
            )
            assert response["status"] == 0
            rows = {str(item["command"]): item for item in response["data"]}
            assert rows["看板注册命令"]["plugin"] == "TestPlugin"
            assert rows["看板未注册命令"]["plugin"] == ""

        _reset_gv_state()

    asyncio.run(_scenario())


def test_ai_statistics_reload_retry_latency_and_rollover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AI 统计重启保真：延迟加权回载、原子防半截污染、失败重试合并、缺表自愈与日切解锁。"""
    import datetime

    import gsuid_core.ai_core.statistics.manager as stats_mod
    from gsuid_core.aps import scheduler
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.statistics.models import (
        AIDailyStatistics,
        AIHeartbeatMetrics,
        AIRAGMissStatistics,
    )
    from gsuid_core.ai_core.statistics.manager import StatisticsManager

    def _new_mgr(day: str) -> StatisticsManager:
        mgr = object.__new__(StatisticsManager)
        mgr._initialized = True
        mgr._today = day
        mgr._bot_state = stats_mod.BotState()
        mgr._rag = {"hit": 0, "miss": 0, "documents": {}}
        mgr._loaded = False
        mgr._persist_lock = None
        mgr._persist_lock_loop = None
        mgr._hourly_perf = {}
        return mgr

    async def _scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="ai-stats-persist.db") as (test_engine, _maker):
            # 与 manager 的 _today 同源：未加载时 persist_all_stats 会把 _today 刷成真实当天
            day = datetime.datetime.now().strftime("%Y-%m-%d")
            mgr1 = _new_mgr(day)
            mgr1._loaded = True
            mgr1.record_token_usage("model-a", "chat", 1000, 200, request_count=20)
            for _ in range(19):
                mgr1.record_latency(1.0)
            mgr1.record_latency(5.0)
            mgr1.record_rag_hit("doc1", "guide")
            mgr1.record_rag_miss()
            assert await mgr1.persist_all_stats() is True

            # 空闲周期（dirty=False）不再重复写 DB
            write_hits: list[int] = []
            orig_daily_upsert = AIDailyStatistics.upsert_daily_stats

            async def _spy_upsert(
                date: str,
                **kwargs: int | float | str | datetime.datetime | None,
            ) -> bool:
                write_hits.append(1)
                return await orig_daily_upsert(date=date, **kwargs)

            monkeypatch.setattr(
                AIDailyStatistics, "upsert_daily_stats", classmethod(lambda cls, date, **kw: _spy_upsert(date, **kw))
            )
            assert await mgr1.persist_all_stats() is True
            assert write_hits == []
            monkeypatch.setattr(AIDailyStatistics, "upsert_daily_stats", orig_daily_upsert)

            # 1. 重启回载延迟分布不失真：sample_count=20, avg=1.2, p95=5.0；新加 1 条样本不剧烈偏移
            mgr2 = _new_mgr(day)
            assert await mgr2.load_today_data_from_db() is True
            assert mgr2._bot_state.latencies.count == 20
            assert mgr2._bot_state.latencies.avg == pytest.approx(1.2)
            assert mgr2._bot_state.latencies.p95 == pytest.approx(5.0)
            mgr2.record_latency(3.0)
            assert mgr2._bot_state.latencies.count == 21
            assert mgr2._bot_state.latencies.avg == pytest.approx((1.2 * 20 + 3.0) / 21)
            # 21 样本的 95 分位下标为 19（[1.0]*19 + [3.0, 5.0] -> 3.0）；再加 1 个 20.0 异常值仍保持 5.0
            assert mgr2._bot_state.latencies.p95 == pytest.approx(3.0)
            mgr2.record_latency(20.0)
            assert mgr2._bot_state.latencies.count == 22
            assert mgr2._bot_state.latencies.p95 == pytest.approx(5.0)
            # 幂等保护：已加载后再调用 load_today_data_from_db 不重复计数
            assert await mgr2.load_today_data_from_db() is True
            assert mgr2._bot_state.total_tokens["input"] == 1000

            # 2. 半截加载失败不污染内存、跳过写库；恢复后重试合并加载前增量且不重复计数
            mgr3 = _new_mgr(day)
            orig_hb_get = AIHeartbeatMetrics.get_daily_data

            async def _fail_hb(date: str) -> list[AIHeartbeatMetrics]:
                del date
                raise OperationalError("SELECT", {}, Exception("hb table locked"))

            monkeypatch.setattr(AIHeartbeatMetrics, "get_daily_data", classmethod(lambda cls, date: _fail_hb(date)))
            assert await mgr3.load_today_data_from_db() is False
            assert mgr3._loaded is False
            assert mgr3._bot_state.total_tokens["input"] == 0

            mgr3.record_token_usage("model-a", "chat", 250, 50, request_count=1)
            assert await mgr3.persist_all_stats() is False
            db_before = await AIDailyStatistics.get_daily_stats(day)
            assert db_before is not None and db_before.total_input_tokens == 1000

            monkeypatch.setattr(AIHeartbeatMetrics, "get_daily_data", orig_hb_get)
            # 保持测试日期而非系统当前日期
            assert await mgr3.load_today_data_from_db(update_today=False) is True
            assert mgr3._bot_state.total_tokens["input"] == 1250
            assert mgr3._bot_state.dirty is True
            assert await mgr3.persist_all_stats() is True
            db_after = await AIDailyStatistics.get_daily_stats(day)
            assert db_after is not None and db_after.total_input_tokens == 1250

            # 3. 运行期中途开启 AI 时若表缺失，自动补建表并恢复回载与落库
            async with test_engine.begin() as conn:
                await conn.execute(text("DROP TABLE aidailystatistics"))

            import gsuid_core.utils.database.startup as db_startup

            created_calls: list[int] = []

            async def _recreate_tables() -> None:
                created_calls.append(1)
                async with test_engine.begin() as conn:
                    await conn.run_sync(AIDailyStatistics.metadata.create_all)

            monkeypatch.setattr(ai_config.get_config("enable"), "data", True)
            monkeypatch.setattr(db_startup, "ensure_core_database_tables", _recreate_tables)
            mgr4 = _new_mgr(day)
            mgr4.record_token_usage("model-a", "chat", 88, 12, request_count=1)
            assert await mgr4.load_today_data_from_db(update_today=False) is True
            assert created_calls == [1] and mgr4._loaded is True
            assert await mgr4.persist_all_stats() is True
            recreated = await AIDailyStatistics.get_daily_stats(day)
            assert recreated is not None and recreated.total_input_tokens == 88

            # 4. 日切：即使前一日未加载也重置每日计数（含 RAG）并解锁新日 _loaded=True
            mgr5 = _new_mgr(day)
            mgr5.record_rag_hit("doc1", "guide")
            mgr5.record_rag_miss()
            monkeypatch.setattr(AIHeartbeatMetrics, "get_daily_data", classmethod(lambda cls, date: _fail_hb(date)))
            await mgr5.persist_and_reset_daily()
            monkeypatch.setattr(AIHeartbeatMetrics, "get_daily_data", orig_hb_get)
            assert mgr5._loaded is True
            assert mgr5._rag["hit"] == 0 and mgr5._rag["miss"] == 0
            rag_still_safe = await AIRAGMissStatistics.get_daily_data(day)
            assert rag_still_safe is not None and rag_still_safe.hit_count == 1

            # 5. BudgetManager 公开 is_loaded / ensure_loaded 幂等语义 + 定时持久化每 5 分钟
            from gsuid_core.ai_core.budget.manager import BudgetManager

            bm = object.__new__(BudgetManager)
            bm._init()
            assert bm.is_loaded is False
            assert await bm.ensure_loaded() is True
            assert bm.is_loaded is True
            assert await bm.ensure_loaded() is True

            ai_job = next(j for j in scheduler.get_jobs() if j.func is stats_mod._persist_loop)
            ai_fields = {f.name: str(f) for f in ai_job.trigger.fields}
            assert ai_fields["minute"] == "*/5"

    asyncio.run(_scenario())


def test_statistics_upsert_no_nested_write_lock_deadlock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A1: 统计模型 upsert_* 在单层 @with_session 内直接读写，绝不嵌套写锁死锁。"""
    from gsuid_core.ai_core.statistics.models import (
        AIDailyStatistics,
        AIRAGDocumentStatistics,
    )

    async def _scenario() -> None:
        async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="stats_a1.db"):
            # 覆盖新增 + 更新双路径，确保不在持有写锁时二次进入 @with_session
            assert await asyncio.wait_for(
                AIRAGDocumentStatistics.upsert_rag_hit_count("doc_test_1", 3),
                timeout=3.0,
            )
            assert await asyncio.wait_for(
                AIRAGDocumentStatistics.upsert_rag_hit_count("doc_test_1", 7),
                timeout=3.0,
            )
            assert await asyncio.wait_for(
                AIRAGDocumentStatistics.upsert_rag_hit("doc_test_2"),
                timeout=3.0,
            )
            doc1 = await AIRAGDocumentStatistics.get_by_document("doc_test_1")
            doc2 = await AIRAGDocumentStatistics.get_by_document("doc_test_2")
            assert doc1 is not None and doc1.hit_count == 7
            assert doc2 is not None and doc2.hit_count == 1

            assert await asyncio.wait_for(
                AIDailyStatistics.upsert_daily_stats("2026-12-07", total_input_tokens=500, user_turn_count=2),
                timeout=3.0,
            )
            assert await asyncio.wait_for(
                AIDailyStatistics.upsert_daily_stats("2026-12-07", total_input_tokens=900, user_turn_count=4),
                timeout=3.0,
            )
            daily = await AIDailyStatistics.get_daily_stats("2026-12-07")
            assert daily is not None and daily.total_input_tokens == 900 and daily.user_turn_count == 4

            # P2: 嵌套 @with_session 内调用 upsert_* 不得提前 commit 破坏外层事务回滚

            from gsuid_core.utils.database.base_models import with_session

            class _OuterTxHarness:
                @classmethod
                @with_session
                async def outer_abort(cls, session: AsyncSession) -> None:
                    session.add(AIRAGDocumentStatistics(document_name="doc_outer_abort", hit_count=1))
                    await session.flush()
                    assert await AIRAGDocumentStatistics.upsert_rag_hit_count("doc_nested_rollback", 99) is True
                    raise RuntimeError("abort_outer")

            with pytest.raises(RuntimeError, match="abort_outer"):
                await _OuterTxHarness.outer_abort()
            assert await AIRAGDocumentStatistics.get_by_document("doc_outer_abort") is None
            assert await AIRAGDocumentStatistics.get_by_document("doc_nested_rollback") is None

    asyncio.run(_scenario())


def test_scheduled_task_weekdays_only_rollforward_and_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    """WP3: AIScheduledTask.weekdays_only 自动顺延周末到周一，非工作日不扣次数。"""
    import datetime
    from zoneinfo import ZoneInfo

    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.scheduled_task.executor import (
        _ensure_aware,
        next_weekday_dt,
        advance_interval_run_time,
    )

    display_tz_cfg = ai_config.get_config("display_timezone")
    naive_wall = datetime.datetime(2026, 12, 4, 9, 30, 0)
    monkeypatch.setattr(display_tz_cfg, "data", "UTC")
    ensured_utc = _ensure_aware(naive_wall)
    assert ensured_utc is not None
    assert ensured_utc.strftime("%Y-%m-%d %H:%M:%S%z") == "2026-12-04 09:30:00+0000"
    monkeypatch.setattr(display_tz_cfg, "data", "Asia/Shanghai")
    ensured_shanghai = _ensure_aware(naive_wall)
    assert ensured_shanghai is not None
    assert ensured_shanghai.strftime("%Y-%m-%d %H:%M:%S%z") == "2026-12-04 09:30:00+0800"
    aware_utc = naive_wall.replace(tzinfo=datetime.timezone.utc)
    converted_shanghai = _ensure_aware(aware_utc)
    assert converted_shanghai is not None
    assert converted_shanghai.strftime("%Y-%m-%d %H:%M:%S%z") == "2026-12-04 17:30:00+0800"

    shanghai = ZoneInfo("Asia/Shanghai")
    fri = datetime.datetime(2026, 12, 4, 9, 30, 0, tzinfo=shanghai)  # 周五
    sat = datetime.datetime(2026, 12, 5, 9, 30, 0, tzinfo=shanghai)  # 周六
    sun = datetime.datetime(2026, 12, 6, 9, 30, 0, tzinfo=shanghai)  # 周日
    mon = datetime.datetime(2026, 12, 7, 9, 30, 0, tzinfo=shanghai)  # 周一
    wed = datetime.datetime(2026, 12, 9, 9, 30, 0, tzinfo=shanghai)  # 周三
    thu = datetime.datetime(2026, 12, 10, 9, 30, 0, tzinfo=shanghai)  # 周四

    assert next_weekday_dt(fri) == fri
    assert next_weekday_dt(sat) == mon
    assert next_weekday_dt(sun) == mon

    # 周五触发后推进 1 天循环：weekdays_only=True 跳至下周一，False 落周六
    assert advance_interval_run_time(fri, fri, 86400, weekdays_only=True) == mon
    assert advance_interval_run_time(fri, fri, 86400, weekdays_only=False) == sat
    # 周三推进 1 天保持周四
    assert advance_interval_run_time(wed, wed, 86400, weekdays_only=True) == thu
    # 停机跨周末补推进仍落在工作日
    assert advance_interval_run_time(fri, sat, 86400, weekdays_only=True) == mon

    # mode="once" 误传 weekdays_only=True 明确提示，不静默建错一次性任务
    from pydantic_ai import RunContext
    from pydantic_ai.usage import RunUsage
    from pydantic_ai.models.test import TestModel

    from gsuid_core.models import Event
    from gsuid_core.ai_core.models import ToolContext
    from gsuid_core.ai_core.buildin_tools.scheduler import schedule_task

    ev = Event("OneBot", "900000001", "m_wk", "direct", None, "100000001", {}, 6, raw_text="工作日提醒我")
    ctx = RunContext(deps=ToolContext(bot=None, ev=ev), model=TestModel(), usage=RunUsage())
    once_warn = asyncio.run(
        schedule_task(
            ctx,
            mode="once",
            task_prompt="早会提醒",
            run_time="2026-12-08 09:00:00",
            weekdays_only=True,
        )
    )
    assert "weekdays_only 仅支持循环任务" in once_warn


def test_plugin_database_bind_isolation_and_base_model_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """插件独立 DatabaseBind：路径/DSN 校验、全系基类、热安装/热重载、控制台同名表与 CSV 导入隔离。"""
    import sys

    from sqlmodel import Field, SQLModel
    from sqlalchemy import UniqueConstraint
    from sqlalchemy.pool import StaticPool
    from sqlalchemy.ext.asyncio import create_async_engine

    import gsuid_core.server as server_mod
    import gsuid_core.utils.database.startup as db_startup
    import gsuid_core.utils.database.admin_api as admin_api
    import gsuid_core.utils.database.csv_import as csv_import
    from gsuid_core.sv import SL
    from gsuid_core.utils.backup import hints
    from gsuid_core.utils.database import (
        core_db,
        get_database_bind,
        register_plugin_database,
        unregister_plugin_database,
    )
    from gsuid_core.webconsole.mount_app import PageSchema, GsAdminModel, site
    from gsuid_core.utils.database.base_models import Bind, Push, User, Cache, BaseModel, BaseIDModel
    from gsuid_core.utils.plugins_update.reload_plugin import reload_plugin_async

    async def _scenario() -> None:
        # 校验关停钩子优先级：插件库引擎释放必须排在普通插件关停钩子(0)与 Qdrant(100)之后
        dispose_hooks = [h for h in server_mod.core_shutdown_def if h.func is db_startup.dispose_plugin_databases]
        assert len(dispose_hooks) == 1 and dispose_hooks[0].priority > 100

        with pytest.raises(ValueError):
            register_plugin_database("core", sqlite_path=tmp_path / "bad.db")
        with pytest.raises(ValueError):
            register_plugin_database("BadName!", sqlite_path=tmp_path / "bad.db")
        with pytest.raises(ValueError):
            register_plugin_database("mem_bad", dsn="sqlite+aiosqlite:///:memory:", register_backup=False)
        with pytest.raises(ValueError):
            register_plugin_database(
                "mem_uri_bad",
                dsn="sqlite+aiosqlite:///file:memdb1?mode=memory&cache=shared",
                register_backup=False,
            )
        with pytest.raises(ValueError):
            register_plugin_database(
                "mem_uri_upper_bad",
                dsn="sqlite+aiosqlite:///file:memdb2?MODE=MEMORY",
                register_backup=False,
            )
        with pytest.raises(ValueError):
            register_plugin_database(
                "file_uri_bad",
                dsn="sqlite+aiosqlite:///file:relative.db?uri=true",
                register_backup=False,
            )
        with pytest.raises(ValueError):
            register_plugin_database(
                "non_sqlite_with_path",
                sqlite_path=tmp_path / "x.db",
                dsn="postgresql+asyncpg://u:p@db.example.invalid:5432/prod",
                register_backup=False,
            )
        # 禁止直接绑定主库 DB_PATH
        with pytest.raises(ValueError):
            register_plugin_database("hijack_core", sqlite_path=base_models.DB_PATH, register_backup=False)
        # 禁止 sqlite_path 与 SQLite dsn 指向不同文件
        with pytest.raises(ValueError):
            register_plugin_database(
                "mismatch_paths",
                sqlite_path=tmp_path / "a.db",
                dsn=f"sqlite+aiosqlite:///{(tmp_path / 'b.db').as_posix()}",
                register_backup=False,
            )
        # 非法 DSN scheme 报错必须脱敏，严禁泄露明文密码
        with pytest.raises(ValueError) as bad_dsn_exc:
            register_plugin_database(
                "bad_scheme_db",
                dsn="postgre://db_admin:SuperSecretPwd99@db.example.invalid:5432/prod",
                register_backup=False,
            )
        assert "SuperSecretPwd99" not in str(bad_dsn_exc.value)

        # 仅传 SQLite dsn（不传 sqlite_path）可自动反解 db_path 并成功 init
        dsn_db_path = tmp_path / "plugin_dsn" / "only_dsn.db"
        dsn_db = register_plugin_database(
            "test_plugin_dsn",
            dsn=f"sqlite+aiosqlite:///{dsn_db_path.as_posix()}",
            register_backup=False,
        )
        assert dsn_db.db_path == dsn_db_path.resolve()
        # 禁止另一个不同名的插件绑定指向同一个物理 SQLite 文件
        with pytest.raises(ValueError):
            register_plugin_database("dup_file_bind", sqlite_path=dsn_db_path, register_backup=False)

        # 构造一个初始化必失败的坏插件库，验证单库异常隔离不会阻断主库或健康插件库
        broken_db = register_plugin_database(
            "test_plugin_broken",
            sqlite_path=tmp_path / "broken" / "broken.db",
            register_backup=False,
        )
        broken_init_calls = 0

        async def _broken_init() -> None:
            nonlocal broken_init_calls
            broken_init_calls += 1
            raise OSError("simulated broken plugin db")

        monkeypatch.setattr(broken_db, "init", _broken_init)

        plugin_path = tmp_path / "PluginCaseDir" / "plugin_a.db"
        plugin_db = register_plugin_database(
            "test_plugin_iso",
            sqlite_path=plugin_path,
            register_backup=False,
        )
        try:
            # 同名同配置幂等返回（Windows 未建目录大小写不同仍判同路），异配置拒绝覆盖
            same_path_variant = tmp_path / "plugincasedir" / "plugin_a.db" if sys.platform == "win32" else plugin_path
            assert (
                register_plugin_database(
                    "test_plugin_iso",
                    sqlite_path=same_path_variant,
                    register_backup=False,
                )
                is plugin_db
            )
            with pytest.raises(ValueError):
                register_plugin_database(
                    "test_plugin_iso",
                    sqlite_path=tmp_path / "PluginCaseDir" / "other.db",
                    register_backup=False,
                )
            assert get_database_bind("core") is core_db
            assert get_database_bind("test_plugin_iso") is plugin_db

            # make_base_model 按基类缓存且支持 BaseIDModel 全系非表基类
            PluginBase = plugin_db.make_base_model()
            assert plugin_db.make_base_model() is PluginBase
            PluginBotBase = plugin_db.make_base_model(BaseModel)
            assert plugin_db.make_base_model(BaseModel) is PluginBotBase
            for extra_base in (Bind, User, Push, Cache):
                derived = plugin_db.make_base_model(extra_base)
                assert issubclass(derived, extra_base)
                assert plugin_db.make_base_model(extra_base) is derived

            class PluginIsoItem(PluginBase, table=True):
                item_key: str = Field(unique=True, index=True)
                label: str = Field(default="")

            with pytest.raises(TypeError):
                plugin_db.make_base_model(PluginIsoItem)

            # 同名表带 tuple __table_args__（无显式 extend_existing）重复声明不崩（热重载场景）
            def _define_reloadable_v1() -> type[BaseModel]:
                class PluginIsoBotRow(PluginBotBase, table=True):
                    __table_args__ = (UniqueConstraint("note", name="uq_plugin_bot_note"),)
                    note: str = Field(default="")

                return PluginIsoBotRow

            def _define_reloadable_v2() -> type[BaseModel]:
                class PluginIsoBotRow(PluginBotBase, table=True):
                    __table_args__ = (UniqueConstraint("note", name="uq_plugin_bot_note"),)
                    note: str = Field(default="")
                    v2_tag: str = Field(default="v2")

                return PluginIsoBotRow

            _define_reloadable_v1()
            ReloadedBotRow = _define_reloadable_v2()
            assert "v2_tag" in plugin_db.metadata.tables["pluginisobotrow"].c
            assert ReloadedBotRow.__db_bind__ is plugin_db

            # 元数据严格隔离：绝不注册进全局 SQLModel.metadata
            assert "pluginisoitem" in plugin_db.metadata.tables
            assert "pluginisobotrow" in plugin_db.metadata.tables
            assert "pluginisoitem" not in SQLModel.metadata.tables
            assert "pluginisobotrow" not in SQLModel.metadata.tables

            plugin_db.exec_list.append("ALTER TABLE pluginisoitem ADD COLUMN extra TEXT DEFAULT ''")

            async with isolated_sqlite_db(tmp_path, monkeypatch, db_name="core-iso.db", tables=()) as (
                core_engine,
                core_maker,
            ):
                await db_startup.init_plugin_databases()
                assert broken_db.initialized is False
                assert dsn_db.initialized is True
                assert plugin_db.initialized is True
                await plugin_db.create_tables()
                await plugin_db.run_migrations()

                # 主库没有插件表，插件库有表且已跑完迁移列
                async with core_maker() as cs:
                    core_tables = (
                        (await cs.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))).scalars().all()
                    )
                assert "pluginisoitem" not in core_tables

                async with plugin_db.read_session() as ps:
                    cols = (await ps.execute(text("PRAGMA table_info(pluginisoitem)"))).all()
                    assert "extra" in {str(r[1]) for r in cols}
                    with pytest.raises(OperationalError):
                        await ps.execute(text("INSERT INTO pluginisoitem (item_key, label) VALUES ('ro', 'x')"))

                # BaseIDModel 全部常用基类方法自动路由到插件库
                assert await PluginIsoItem.full_insert_data(item_key="k1", label="v1") == 0
                await PluginIsoItem.batch_insert_data([PluginIsoItem(item_key="k2", label="v2")])
                await PluginIsoItem.batch_insert_data_with_update(
                    [PluginIsoItem(item_key="k1", label="v1_upd")],
                    update_key=["label"],
                    index_elements=["item_key"],
                )
                rows = await PluginIsoItem.select_rows(item_key="k1")
                assert len(rows) == 1 and rows[0].label == "v1_upd"
                assert await PluginIsoItem.update_data_by_data({"item_key": "k2"}, {"label": "v2_upd"}) == 0
                assert await PluginIsoItem.delete_row(item_key="k2") == 1
                assert len(await PluginIsoItem.select_rows()) == 1

                # 双库写闸门隔离 + write_session 自动 commit（无需手动 commit）
                async with base_models.sqlite_write_gate.hold(core=True, label="core_busy"):
                    async with plugin_db.write_session(label="plugin_imm", immediate=True) as ws:
                        await ws.execute(text("INSERT INTO pluginisoitem (item_key, label) VALUES ('k3', 'v3')"))
                assert len(await PluginIsoItem.select_rows(item_key="k3")) == 1

                # 同库嵌套 write_session 自动释放 savepoint；外层抛错时内外层一同回滚
                with pytest.raises(RuntimeError, match="outer_abort"):
                    async with plugin_db.write_session(label="outer_ws") as ows:
                        await ows.execute(text("INSERT INTO pluginisoitem (item_key, label) VALUES ('k_out', 'o')"))
                        async with plugin_db.write_session(label="inner_ws") as iws:
                            await iws.execute(text("INSERT INTO pluginisoitem (item_key, label) VALUES ('k_in', 'i')"))
                            await iws.flush()
                        raise RuntimeError("outer_abort")
                assert len(await PluginIsoItem.select_rows(item_key="k_out")) == 0
                assert len(await PluginIsoItem.select_rows(item_key="k_in")) == 0

                # 跨库嵌套不串会话：外层主库写事务回滚，不影响内层已提交的插件库写事务
                async with core_maker() as init_cs:
                    await init_cs.execute(text("CREATE TABLE core_probe (v TEXT)"))
                    await init_cs.commit()

                class CoreProbe:
                    @classmethod
                    @with_session
                    async def write_and_fail(cls, session: AsyncSession) -> None:
                        await session.execute(text("INSERT INTO core_probe (v) VALUES ('rolled_back')"))
                        assert await PluginIsoItem.full_insert_data(item_key="k4", label="kept") == 0
                        raise RuntimeError("core_boom")

                with pytest.raises(RuntimeError, match="core_boom"):
                    await CoreProbe.write_and_fail()
                async with core_maker() as verify_cs:
                    core_cnt = (await verify_cs.execute(text("SELECT COUNT(*) FROM core_probe"))).scalar_one()
                assert int(core_cnt) == 0
                assert len(await PluginIsoItem.select_rows(item_key="k4")) == 1

                # 真实 site.plugins_page + _collect_admin_models + CSV 导入隔离：
                # 故意让插件独立库同名表排在主库同名表之前，验证主库仍拿裸名、插件库拿前缀名，且覆盖导入不伤主库
                def _make_plugin_same_table() -> type[BaseIDModel]:
                    class SameCollisionRow(PluginBase, table=True):
                        code: str = Field(default="")

                    return SameCollisionRow

                def _make_core_same_table() -> type[BaseIDModel]:
                    class SameCollisionRow(BaseIDModel, table=True):
                        code: str = Field(default="")

                    return SameCollisionRow

                PluginSameRow = _make_plugin_same_table()
                CoreSameRow = _make_core_same_table()
                try:
                    await plugin_db.create_tables()
                    async with core_engine.begin() as cconn:
                        await cconn.run_sync(
                            SQLModel.metadata.create_all,
                            tables=[SQLModel.metadata.tables["samecollisionrow"]],
                        )
                    assert await CoreSameRow.full_insert_data(code="core_safe") == 0
                    assert await PluginSameRow.full_insert_data(code="plugin_old") == 0

                    class PluginIsoItemAdmin(GsAdminModel):
                        pk_name = "id"
                        page_schema = PageSchema(label="插件隔离项", icon="fa fa-table")
                        model = PluginIsoItem

                    class PluginSameAdmin(GsAdminModel):
                        pk_name = "id"
                        model = PluginSameRow

                    class CoreSameAdmin(GsAdminModel):
                        pk_name = "id"
                        model = CoreSameRow

                    DsnBase = dsn_db.make_base_model()

                    def _make_dual_row(base_cls: type[BaseIDModel]) -> type[BaseIDModel]:
                        class DualPluginRow(base_cls, table=True):
                            tag: str = Field(default="")

                        return DualPluginRow

                    PluginIsoDualRow = _make_dual_row(PluginBase)
                    PluginDsnDualRow = _make_dual_row(DsnBase)

                    class PluginIsoDualAdmin(GsAdminModel):
                        pk_name = "id"
                        model = PluginIsoDualRow

                    class PluginDsnDualAdmin(GsAdminModel):
                        pk_name = "id"
                        model = PluginDsnDualRow

                    saved_pages = dict(site.plugins_page)
                    site.plugins_page = {
                        "00_first_plugin_bind": [PluginSameAdmin, PluginIsoItemAdmin, PluginIsoDualAdmin],
                        "50_second_plugin_bind": [PluginDsnDualAdmin],
                        "99_later_core_plugin": [CoreSameAdmin],
                    }
                    try:
                        core_tinfo = admin_api.get_table_info("samecollisionrow")
                        plg_tinfo = admin_api.get_table_info("test_plugin_iso:samecollisionrow")
                        assert core_tinfo is not None and core_tinfo.model_class is CoreSameRow
                        assert plg_tinfo is not None and plg_tinfo.model_class is PluginSameRow

                        # 双插件独立库同名表（无主库冲突）：无论遍历先后均统一带库名前缀
                        for page_order in (
                            {
                                "00_first_plugin_bind": [PluginSameAdmin, PluginIsoItemAdmin, PluginIsoDualAdmin],
                                "50_second_plugin_bind": [PluginDsnDualAdmin],
                                "99_later_core_plugin": [CoreSameAdmin],
                            },
                            {
                                "50_second_plugin_bind": [PluginDsnDualAdmin],
                                "00_first_plugin_bind": [PluginSameAdmin, PluginIsoItemAdmin, PluginIsoDualAdmin],
                                "99_later_core_plugin": [CoreSameAdmin],
                            },
                        ):
                            site.plugins_page = page_order
                            assert admin_api.get_table_info("dualpluginrow") is None
                            iso_dual = admin_api.get_table_info("test_plugin_iso:dualpluginrow")
                            dsn_dual = admin_api.get_table_info("test_plugin_dsn:dualpluginrow")
                            assert iso_dual is not None and iso_dual.model_class is PluginIsoDualRow
                            assert dsn_dual is not None and dsn_dual.model_class is PluginDsnDualRow

                        created = await admin_api.create_record(
                            "pluginisoitem", {"item_key": "adm1", "label": "from_admin"}
                        )
                        assert created is not None and created["item_key"] == "adm1"
                        page = await admin_api.get_table_data("pluginisoitem", page=1, per_page=20)
                        assert page.total == 4
                        csv_chunks = [chunk async for chunk in admin_api.iter_table_csv("pluginisoitem")]
                        assert "from_admin" in b"".join(csv_chunks).decode("utf-8-sig")
                        assert await admin_api.delete_record("pluginisoitem", created["id"]) is True

                        # 对插件独立库同名表执行 replace CSV 导入，严禁清空主库同名表
                        replace_csv = "id,code\n10,plugin_from_csv\n".encode("utf-8")
                        imp_counts = await csv_import.import_table_csv(
                            "test_plugin_iso:samecollisionrow",
                            replace_csv,
                            "replace",
                            "test_plugin_iso:samecollisionrow",
                        )
                        assert imp_counts.inserted == 1 and imp_counts.deleted == 1
                        core_after = await CoreSameRow.select_rows()
                        plg_after = await PluginSameRow.select_rows()
                        assert len(core_after) == 1 and core_after[0].code == "core_safe"
                        assert len(plg_after) == 1 and plg_after[0].code == "plugin_from_csv"
                    finally:
                        site.plugins_page = saved_pages
                finally:
                    if "samecollisionrow" in SQLModel.metadata.tables:
                        SQLModel.metadata.remove(SQLModel.metadata.tables["samecollisionrow"])

                # 运行期热安装与热重载闭环：半导入失败回滚 -> 首次热安装即初始化 -> 热更列迁移与 backup hint 保活
                fake_data = tmp_path / "hot_data"
                fake_plugins = tmp_path / "hot_plugins"
                fake_data.mkdir(parents=True, exist_ok=True)
                fake_plugins.mkdir(parents=True, exist_ok=True)
                saved_hints = dict(hints._HINTS)
                monkeypatch.setattr(hints, "gs_data_path", fake_data)
                monkeypatch.setattr(server_mod, "PLUGIN_PATH", fake_plugins)
                monkeypatch.setattr(sys, "dont_write_bytecode", True)
                hot_file = fake_plugins / "hotdb_plg.py"
                hot_db_file = fake_data / "hotdb_plg" / "hot.db"
                try:
                    # 0) 半导入异常时自动回滚未初始化的 DatabaseBind 与 backup hint
                    hot_file.write_text(
                        "from pathlib import Path\n"
                        "from gsuid_core.utils.database import register_plugin_database\n"
                        f"register_plugin_database('hotdb_plg_db', sqlite_path=Path({str(hot_db_file)!r}))\n"
                        "raise RuntimeError('half_import_boom')\n",
                        encoding="utf-8",
                    )
                    assert (await reload_plugin_async("hotdb_plg")).startswith("❌")
                    assert get_database_bind("hotdb_plg_db") is None
                    assert hints.hint_for("hotdb_plg/hot.db") is None

                    # 1) 首次在线热安装（库名与插件名不同）立即可读写
                    hot_file.write_text(
                        "from pathlib import Path\n"
                        "from sqlmodel import Field\n"
                        "from sqlalchemy import UniqueConstraint\n"
                        "from gsuid_core.sv import SV\n"
                        "from gsuid_core.utils.database import register_plugin_database\n"
                        "sv = SV('hotdb_plg_sv')\n"
                        f"hot_db = register_plugin_database('hotdb_plg_db', sqlite_path=Path({str(hot_db_file)!r}))\n"
                        "HotBase = hot_db.make_base_model()\n"
                        "class HotEntry(HotBase, table=True):\n"
                        "    __table_args__ = (UniqueConstraint('slug', name='uq_hot_slug'),)\n"
                        "    slug: str = Field(default='')\n"
                        "hot_db.exec_list.append(\"ALTER TABLE hotentry ADD COLUMN v1_note TEXT DEFAULT 'n1'\")\n",
                        encoding="utf-8",
                    )
                    assert (await reload_plugin_async("hotdb_plg")).startswith("✨")
                    hot_bind = get_database_bind("hotdb_plg_db")
                    assert hot_bind is not None and hot_bind.initialized is True
                    assert hints.hint_for("hotdb_plg/hot.db") is not None

                    # 2) 热重载新增表字段与迁移 SQL（验证异名库 hint 保活、去重与坏库隔离）
                    hot_file.write_text(
                        "from pathlib import Path\n"
                        "from sqlmodel import Field\n"
                        "from sqlalchemy import UniqueConstraint\n"
                        "from gsuid_core.sv import SV\n"
                        "from gsuid_core.utils.database import register_plugin_database\n"
                        "sv = SV('hotdb_plg_sv')\n"
                        f"hot_db = register_plugin_database('hotdb_plg_db', sqlite_path=Path({str(hot_db_file)!r}))\n"
                        "HotBase = hot_db.make_base_model()\n"
                        "class HotEntry(HotBase, table=True):\n"
                        "    __table_args__ = (UniqueConstraint('slug', name='uq_hot_slug'),)\n"
                        "    slug: str = Field(default='')\n"
                        "    v2_score: int = Field(default=9)\n"
                        "hot_db.exec_list.append(\"ALTER TABLE hotentry ADD COLUMN v1_note TEXT DEFAULT 'n1'\")\n"
                        'hot_db.exec_list.append("ALTER TABLE hotentry ADD COLUMN v2_score INTEGER DEFAULT 9")\n',
                        encoding="utf-8",
                    )
                    assert (await reload_plugin_async("hotdb_plg")).startswith("✨")
                    assert hints.hint_for("hotdb_plg/hot.db") is not None
                    assert len(hot_bind.exec_list) == 2
                    async with hot_bind.read_session() as hs:
                        hcols = {str(r[1]) for r in (await hs.execute(text("PRAGMA table_info(hotentry)"))).all()}
                    assert {"v1_note", "v2_score"}.issubset(hcols)
                    # 重载无关插件绝不重复触发其他坏库的 init 重试
                    assert broken_init_calls == 1

                    # 3) 幂等重注册把 register_backup 改为 False 时自动注销旧 backup hint
                    assert (
                        register_plugin_database(
                            "hotdb_plg_db",
                            sqlite_path=hot_db_file,
                            register_backup=False,
                        )
                        is hot_bind
                    )
                    assert hints.hint_for("hotdb_plg/hot.db") is None
                finally:
                    hot_bind_cleanup = get_database_bind("hotdb_plg_db")
                    if hot_bind_cleanup is not None:
                        await hot_bind_cleanup.dispose()
                    unregister_plugin_database("hotdb_plg_db")
                    sv_obj = SL.lst.pop("hotdb_plg_sv", None)
                    if sv_obj is not None:
                        SL.detail_lst.pop(sv_obj.plugins, None)
                    SL.plugins.pop("hotdb_plg", None)
                    for mod_key in [k for k in sys.modules if "hotdb_plg" in k]:
                        sys.modules.pop(mod_key, None)
                    for cache_key in [k for k in list(server_mod._module_cache) if "hotdb_plg" in k]:
                        server_mod._module_cache.pop(cache_key, None)
                    server_mod._import_memory_mb.pop("hotdb_plg", None)
                    server_mod._added_paths.discard(str(fake_plugins))
                    while str(fake_plugins) in sys.path:
                        sys.path.remove(str(fake_plugins))
                    hints._HINTS.clear()
                    hints._HINTS.update(saved_hints)

                # override_for_test 仅切插件库（及 core_db）到内存引擎，退出后完整还原
                assert core_db.exec_list is db_startup.exec_list
                mem_engine = create_async_engine(
                    "sqlite+aiosqlite://",
                    connect_args={"check_same_thread": False},
                    poolclass=StaticPool,
                )
                core_mem_engine = create_async_engine(
                    "sqlite+aiosqlite://",
                    connect_args={"check_same_thread": False},
                    poolclass=StaticPool,
                )
                try:
                    with plugin_db.override_for_test(mem_engine):
                        await plugin_db.create_tables()
                        assert await PluginIsoItem.full_insert_data(item_key="mem1", label="m") == 0
                        assert len(await PluginIsoItem.select_rows()) == 1
                    with core_db.override_for_test(core_mem_engine):
                        assert core_db.engine is core_mem_engine
                finally:
                    await mem_engine.dispose()
                    await core_mem_engine.dispose()
                assert len(await PluginIsoItem.select_rows(item_key="mem1")) == 0
                assert len(await PluginIsoItem.select_rows(item_key="k1")) == 1
                assert core_engine is base_models.engine
        finally:
            await db_startup.dispose_plugin_databases()
            unregister_plugin_database("test_plugin_iso")
            unregister_plugin_database("test_plugin_dsn")
            unregister_plugin_database("test_plugin_broken")

    asyncio.run(_scenario())


def test_plugin_database_write_session_timeout_releases_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DatabaseBind.write_session 在真实慢 SQL 与协程阻塞下均可靠中断并释放独立写闸门。"""
    import time
    from collections.abc import Coroutine

    from gsuid_core.utils.database import register_plugin_database, unregister_plugin_database
    from gsuid_core.utils.database.base_models import DatabaseWriteTimeout

    async def _scenario() -> None:
        plugin_db = register_plugin_database(
            "test_plugin_to",
            sqlite_path=tmp_path / "to.db",
            register_backup=False,
        )
        try:
            await plugin_db.init()
            async with plugin_db.write_session(label="init_to_tbl") as session:
                await session.execute(text("CREATE TABLE to_probe (v INT)"))

            # 1) 真实 SQLite C 线程慢查询阻塞：watchdog 先 driver.interrupt() 立即打断，不挂死 close
            t0 = time.monotonic()
            with pytest.raises(DatabaseWriteTimeout):
                async with plugin_db.write_session(label="slow_sql", budget_s=0.05) as session:
                    await session.execute(
                        text(
                            "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 50000000) "
                            "SELECT SUM(x) FROM cnt"
                        )
                    )
            assert time.monotonic() - t0 < 2.0

            # 2) Python 协程阻塞同样触发 DatabaseWriteTimeout
            with pytest.raises(DatabaseWriteTimeout):
                async with plugin_db.write_session(label="slow_sleep", budget_s=0.05) as session:
                    await session.execute(text("SELECT 1"))
                    await asyncio.sleep(0.25)

            # 3) 外部任务主动取消时必须透传 CancelledError（不被吞成 DatabaseWriteTimeout）且正常释放写闸门
            entered = asyncio.Event()

            async def _external_cancel_victim() -> None:
                async with plugin_db.write_session(label="ext_cancel", budget_s=0.05) as session:
                    await session.execute(text("SELECT 1"))
                    entered.set()
                    await asyncio.sleep(5.0)

            victim_task = asyncio.create_task(_external_cancel_victim())
            await entered.wait()
            victim_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await victim_task

            # 4) 超时后块内清理抛出真实业务异常时不得被吞成 DatabaseWriteTimeout，且回滚已写行
            with pytest.raises(ValueError, match="real_biz_err"):
                async with plugin_db.write_session(label="biz_after_to", budget_s=0.05) as session:
                    await session.execute(text("INSERT INTO to_probe (v) VALUES (7)"))
                    try:
                        await asyncio.sleep(0.25)
                    except asyncio.CancelledError:
                        raise ValueError("real_biz_err") from None
            async with plugin_db.read_session() as rs:
                assert (await rs.execute(text("SELECT v FROM to_probe"))).scalars().all() == []

            # 5) interrupt 仍挂起时禁止对同一连接追加 close/rollback
            orig_run_driver_op = base_models._run_driver_op
            close_or_rollback_seen: list[str] = []
            release_hung = asyncio.Event()
            hung_tasks: list[asyncio.Task[None]] = []
            leaked_sessions: list[AsyncSession] = []

            async def _fake_run_driver_op(
                label: str,
                op: Coroutine[object, object, None],
            ) -> asyncio.Task[None] | None:
                if label == "interrupt":
                    op.close()

                    async def _hung() -> None:
                        await release_hung.wait()

                    task = asyncio.create_task(_hung())
                    hung_tasks.append(task)
                    return task
                if label in ("close", "rollback"):
                    close_or_rollback_seen.append(label)
                return await orig_run_driver_op(label, op)

            monkeypatch.setattr(base_models, "_run_driver_op", _fake_run_driver_op)
            try:
                with pytest.raises(DatabaseWriteTimeout):
                    async with plugin_db.write_session(label="hung_int", budget_s=0.05) as session:
                        leaked_sessions.append(session)
                        await session.execute(text("SELECT 1"))
                        await asyncio.sleep(0.25)
                assert close_or_rollback_seen == []
            finally:
                release_hung.set()
                if hung_tasks:
                    await asyncio.gather(*hung_tasks, return_exceptions=True)
                monkeypatch.setattr(base_models, "_run_driver_op", orig_run_driver_op)
                for s in leaked_sessions:
                    await s.close()

            # 异常退出后独立写闸门均已释放，下一笔写入正常成功
            async with plugin_db.write_session(label="after_to", budget_s=2.0) as session:
                val = (await session.execute(text("SELECT 42"))).scalar_one()
            assert int(val) == 42
        finally:
            await plugin_db.dispose()
            unregister_plugin_database("test_plugin_to")

    asyncio.run(_scenario())


def test_core_group_update_group_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with isolated_sqlite_db(
            tmp_path,
            monkeypatch,
            db_name="group-counts.db",
            tables=[SQLModel.metadata.tables["coreuser"], SQLModel.metadata.tables["coregroup"]],
        ) as (engine, maker):
            async with maker() as session:
                session.add_all(
                    [
                        CoreUser(user_id="user-a1", bot_id="bot-a", group_id="group-a"),
                        CoreUser(user_id="user-a2", bot_id="bot-b", group_id="group-a"),
                        CoreUser(user_id="user-c1", bot_id="bot-a", group_id="group-unchanged"),
                        CoreUser(user_id="user-invalid", bot_id="bot-a", group_id="1"),
                        CoreUser(user_id="user-empty", bot_id="bot-a", group_id=""),
                        CoreUser(user_id="user-none", bot_id="bot-a", group_id=None),
                        CoreGroup(
                            bot_id="bot-a",
                            group_id="group-a",
                            group_name="Group A",
                            group_count=99,
                        ),
                        CoreGroup(
                            bot_id="bot-b",
                            group_id="group-a",
                            group_name="Group A Mirror",
                            group_count=5,
                        ),
                        CoreGroup(
                            bot_id="bot-a",
                            group_id="group-empty-users",
                            group_name="Group B",
                            group_count=99,
                        ),
                        CoreGroup(
                            bot_id="bot-a",
                            group_id="group-unchanged",
                            group_name="Group C",
                            group_count=1,
                        ),
                        CoreGroup(
                            bot_id="bot-a",
                            group_id="1",
                            group_name="Placeholder",
                            group_count=99,
                        ),
                        CoreGroup(
                            bot_id="bot-a",
                            group_id="",
                            group_name="Empty",
                            group_count=99,
                        ),
                    ]
                )
                await session.commit()

            update_sqls: list[str] = []

            def _record_sql(
                _conn: object,
                _cursor: object,
                statement: str,
                _parameters: object,
                _context: object,
                _executemany: bool,
            ) -> None:
                if statement.lstrip().upper().startswith("UPDATE"):
                    update_sqls.append(statement)

            event.listen(engine.sync_engine, "before_cursor_execute", _record_sql)
            monkeypatch.setattr(db_models, "_GROUP_COUNT_UPDATE_CHUNK", 2)
            try:
                await CoreGroup.update_group_counts()
                assert len(update_sqls) == 2

                async with maker() as session:
                    result = await session.execute(
                        select(
                            col(CoreGroup.bot_id),
                            col(CoreGroup.group_id),
                            col(CoreGroup.group_count),
                        )
                    )
                    counts: dict[tuple[str, str], int] = {
                        (bot_id, group_id): group_count for bot_id, group_id, group_count in result.all()
                    }
                assert counts == {
                    ("bot-a", "group-a"): 2,
                    ("bot-b", "group-a"): 2,
                    ("bot-a", "group-empty-users"): 0,
                    ("bot-a", "group-unchanged"): 1,
                    ("bot-a", "1"): 99,
                    ("bot-a", ""): 99,
                }

                # 数据无变更时不再触发任何写语句
                update_sqls.clear()
                await CoreGroup.update_group_counts()
                assert update_sqls == []
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", _record_sql)

    asyncio.run(scenario())
