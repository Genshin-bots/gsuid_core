"""消息处理与触发器索引测试：最长匹配、权限过滤、IME 空格、索引构建、收件箱与热重载。"""

from __future__ import annotations

import sys
import time
import asyncio
from typing import Literal, Iterator
from pathlib import Path
from dataclasses import dataclass

import pytest

from gsuid_core.sv import SL, SV, Plugins, is_sv_authorized
from gsuid_core.bot import _Bot
from tests._support import isolated_history
from gsuid_core.models import Event, Message, MessageReceive
from gsuid_core.handler import dispatch_sort_key
from gsuid_core.trigger_index import get_trigger_index, reset_trigger_index
from gsuid_core.ai_core.inbox.turn import InboxTurn
from gsuid_core.ai_core.inbox.state import Strength, WakeItem, WakeKind, PendingEntry, ReceiptContext
from gsuid_core.ai_core.inbox.scheduler import TurnOutcome, InboxScheduler

_CHAR_PANEL_RE = r"^(?:yh|异环)?(?P<char_name>[\u4e00-\u9fa5A-Za-z0-9·]{1,16})(?:面板|信息)$"


def _make_event(raw: str, pm: int = 6, bot_self_id: str = "") -> Event:
    ev = Event("OneBot", "123", "m1", "group", "999", "456", {}, pm)
    ev.raw_text = raw
    ev.text = raw
    ev.bot_self_id = bot_self_id
    return ev


def _make_recv(
    msg_id: str,
    content: list[Message],
    *,
    uid: str = "100000002",
    group_id: str = "70009",
    nickname: str = "",
) -> MessageReceive:
    sender: dict[str, str] = {"nickname": nickname} if nickname else {}
    return MessageReceive(
        bot_id="OneBot",
        bot_self_id="900000001",
        msg_id=msg_id,
        user_type="group",
        group_id=group_id,
        user_id=uid,
        sender=sender,
        user_pm=6,
        content=content,
    )


class _InboxRig:
    """假时钟 InboxScheduler 测试底座，用公开 submit/drain 驱动状态机。"""

    def __init__(
        self,
        *,
        start: float = 1000.0,
        ws_id: str = "test_ws",
        group_id: str = "70009",
        persona: str = "测试人格",
        manual_outcomes: bool = False,
    ) -> None:
        self.now = start
        self.group_id = group_id
        self.persona = persona
        self.ws = _Bot(ws_id)
        self.sleeps: list[float] = []
        self.batches: list[InboxTurn] = []
        self.turn_times: list[float] = []
        self.manual_outcomes = manual_outcomes
        self.outcomes: asyncio.Queue[TurnOutcome] = asyncio.Queue()
        self.in_flight = asyncio.Event()
        self.release_turn = asyncio.Event()
        self.release_turn.set()
        self._sleep_gate = asyncio.Event()
        self._sleep_gate.set()
        self.hold_next_turn = False
        self.answer_all = True
        self.emit_tool_obs = False
        self.sched = InboxScheduler(clock=lambda: self.now, sleep=self._sleep, runner=self._runner)

    async def _sleep(self, seconds: float) -> None:
        target = self.now + seconds
        self.sleeps.append(seconds)
        await self._sleep_gate.wait()
        self.now = max(self.now, target)

    async def _runner(self, turn: InboxTurn, _ws: _Bot) -> TurnOutcome:
        self.batches.append(turn)
        self.turn_times.append(self.now)
        if self.emit_tool_obs:
            turn.observations.append("ob_test0001")
        self.in_flight.set()
        if self.manual_outcomes:
            return await self.outcomes.get()
        if self.hold_next_turn:
            self.hold_next_turn = False
            await self.release_turn.wait()
        ans = frozenset(e.item.seq for e in turn.entries) if self.answer_all else frozenset()
        return TurnOutcome(reached_model=True, error=False, answered=ans)

    def pause_sleep(self) -> None:
        self._sleep_gate.clear()

    def release_sleep(self) -> None:
        self._sleep_gate.set()

    def hold_turn(self) -> None:
        self.in_flight.clear()
        self.release_turn.clear()
        self.hold_next_turn = True

    async def pump(self, ticks: int = 12) -> None:
        for _ in range(ticks):
            await asyncio.sleep(0)

    def make_event(
        self,
        msg_id: str,
        *,
        uid: str = "100000001",
        raw_text: str = "",
        user_type: Literal["group", "direct"] = "group",
        group_id: str | None = "",
        at_bot: bool = False,
        at_list: list[str] | None = None,
        image_id: str | None = None,
    ) -> Event:
        gid = None if user_type == "direct" else (self.group_id if group_id == "" else group_id)
        ev = Event("OneBot", "900000001", msg_id, user_type, gid, uid, {}, 6, raw_text=raw_text, at_bot=at_bot)
        if at_list:
            ev.at = at_list[0]
            ev.at_list = list(at_list)
        if image_id:
            ev.image_id = image_id
            ev.image_id_list = [image_id]
        return ev

    def submit(
        self,
        seq: int,
        *,
        uid: str = "100000001",
        kind: WakeKind = "name",
        strength: Strength = "hard",
        created_at: float | None = None,
        raw_text: str = "",
        event: Event | None = None,
        receipt: ReceiptContext | None = None,
        at_bot: bool = False,
        at_list: list[str] | None = None,
        image_id: str | None = None,
    ) -> PendingEntry:
        ev = (
            event
            if event is not None
            else self.make_event(
                f"m{seq}", uid=uid, raw_text=raw_text, at_bot=at_bot, at_list=at_list, image_id=image_id
            )
        )
        ts = self.now if created_at is None else created_at
        entry = PendingEntry(WakeItem(seq, uid, kind, strength, ts), ev, receipt=receipt, persona_name=self.persona)
        self.sched.submit(self.ws, entry)
        return entry

    async def start_next(self) -> asyncio.Task[None]:
        self.in_flight.clear()
        await self.pump()
        ctx = self.ws.queue.get_nowait()

        async def _run() -> None:
            await ctx.coro

        task: asyncio.Task[None] = asyncio.create_task(_run())
        await self.in_flight.wait()
        return task

    async def drain_next(self, outcome: TurnOutcome | None = None) -> InboxTurn:
        if outcome is not None:
            task = await self.start_next()
            self.outcomes.put_nowait(outcome)
            await task
            await self.pump()
            return self.batches[-1]
        await self.pump()
        await self.ws.queue.get_nowait().coro
        await self.pump()
        return self.batches[-1]


@dataclass(frozen=True)
class _CfgVal:
    data: object


class _StubCfg:
    def __init__(self, values: dict[str, object]) -> None:
        self.config = values

    def get_config(self, key: str) -> _CfgVal:
        return _CfgVal(self.config[key])


class _StubPersonaMgr:
    def __init__(self) -> None:
        self._cfg = _StubCfg({"ai_mode": ["提及应答"], "keywords": []})

    def get_persona_for_session(self, _sid: str) -> str:
        return "测试人格"

    def get_config(self, _name: str) -> _StubCfg:
        return self._cfg


@pytest.fixture()
def sample_sv() -> Iterator[SV]:
    name = "TestTriggerUID"
    sv = SV.__new__(SV, name)
    sv.name = name
    sv.priority = 5
    sv.pm = 3
    sv.area = "ALL"
    sv.enabled = True
    sv.black_list = []
    sv.white_list = []
    sv.TL = {}
    sv.plugins = Plugins(
        name=name,
        prefix=["测", "test"],
        force_prefix=["force"],
        allow_empty_prefix=False,
        force=False,
    )
    SL.lst[name] = sv
    try:
        yield sv
    finally:
        SL.lst.pop(name, None)
        SL.plugins.pop(name, None)
        reset_trigger_index()


def test_sv_authorization_and_bot_lists(sample_sv: SV, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    @sample_sv.on_fullmatch("帮助")
    async def help_handler(bot, ev):
        pass

    assert not is_sv_authorized(sample_sv, _make_event("测帮助", pm=6), 6)
    ev_ok = _make_event("测帮助", pm=0)
    assert is_sv_authorized(sample_sv, ev_ok, 0)
    assert any(t.check_command(ev_ok) for td in sample_sv.TL.values() for t in td.values())

    for white, black, bot_self_id, expected in (
        (["bot1"], [], "bot1", True),
        (["bot1"], [], "bot2", False),
        (["bot1"], [], "", False),
        (["bot1", "bot2"], ["bot1"], "bot1", False),
        (["bot1", "bot2"], ["bot1"], "bot2", True),
    ):
        sample_sv.plugins.bot_white_list = white
        sample_sv.plugins.bot_black_list = black
        assert is_sv_authorized(sample_sv, _make_event("测帮助", pm=1, bot_self_id=bot_self_id), 1) is expected

    # Plugins 以稳定 name 入哈希：注册后热改 pm 仍能从 SL.detail_lst 命中，黑名单 SV 不失联
    SL.detail_lst[sample_sv.plugins] = [sample_sv]
    sample_sv.plugins.pm = 1
    sample_sv.black_list = ["user_ban"]
    ev_hash = _make_event("测帮助", pm=0)
    ev_hash.user_id = "user_ban"
    assert sample_sv.plugins in SL.detail_lst
    assert not is_sv_authorized(sample_sv, ev_hash, 0)

    # MCP / HTTP Agent 服务事件跳过 white_list、area 与 Bot 名单，但不跳过 black_list / enabled / pm
    sample_sv.black_list = []
    sample_sv.white_list = ["group_allow"]
    sample_sv.area = "GROUP"
    sample_sv.plugins.white_list = ["group_allow"]
    sample_sv.plugins.area = "GROUP"
    sample_sv.plugins.bot_white_list = ["bot1"]
    ev_service = _make_event("测帮助", pm=0, bot_self_id="bot_other")
    ev_service.group_id = "group_other"
    ev_service.WS_BOT_ID = "HTTP_AGENT"
    assert is_sv_authorized(sample_sv, ev_service, 0, service_exempt=True)
    assert not is_sv_authorized(sample_sv, ev_service, 0)
    ev_service.WS_BOT_ID = None
    ev_service.bot_self_id = "MCP_Server"
    assert is_sv_authorized(sample_sv, ev_service, 0, service_exempt=True)
    ev_service.user_id = "user_ban"
    sample_sv.black_list = ["user_ban"]
    assert not is_sv_authorized(sample_sv, ev_service, 0, service_exempt=True)
    sample_sv.black_list = []
    sample_sv.enabled = False
    assert not is_sv_authorized(sample_sv, ev_service, 0, service_exempt=True)
    sample_sv.enabled = True
    sample_sv.white_list = []
    sample_sv.area = "ALL"
    sample_sv.plugins.white_list = []
    sample_sv.plugins.area = "SV"
    sample_sv.plugins.bot_white_list = []

    # 定时任务重建事件的 pm=6： masters/superusers 仅在名称路径还原身份，不反写事件；MCP 不按主人放宽
    from gsuid_core.sv import is_plugin_name_authorized
    from gsuid_core.config import core_config

    sample_sv.plugins.pm = 1
    sample_sv.pm = 1
    real_get_config = core_config.get_config
    monkeypatch.setattr(
        core_config, "get_config", lambda key: ["100000001"] if key == "masters" else real_get_config(key)
    )
    ev_sched = _make_event("测帮助", pm=6)
    ev_sched.user_id = "100000001"
    ev_sched.WS_BOT_ID = "adapter_ws"
    assert is_plugin_name_authorized(sample_sv.plugins.name, ev_sched)
    assert ev_sched.user_pm == 6
    ev_mcp_same = _make_event("测帮助", pm=6)
    ev_mcp_same.user_id = "100000001"
    ev_mcp_same.bot_self_id = "MCP_Server"
    assert not is_plugin_name_authorized(sample_sv.plugins.name, ev_mcp_same)
    SL.detail_lst.pop(sample_sv.plugins, None)

    # Core 帮助「插件帮助一览」须按当前会话的插件黑白名单、area 与 Bot 名单过滤且不串缓存
    from pathlib import Path

    import gsuid_core.data_store as data_store
    import gsuid_core.help.draw_new_plugin_help as new_help
    from gsuid_core.help import utils as help_utils
    from gsuid_core.help.draw_core_help import draw_core_help, filter_plugins_help_for_event
    from gsuid_core.help.draw_new_plugin_help import cache as new_help_cache

    def _tmp_res_path(path: object = None) -> Path:
        target = tmp_path if path is None else (path if isinstance(path, Path) else tmp_path / str(path))
        target.mkdir(parents=True, exist_ok=True)
        return target

    monkeypatch.setattr(data_store, "get_res_path", _tmp_res_path)
    monkeypatch.setattr(new_help, "get_res_path", _tmp_res_path)

    sample_sv.plugins.bot_white_list = []
    sample_sv.plugins.bot_black_list = []
    sample_sv.plugins.pm = 6
    sample_sv.pm = 6
    sample_sv.plugins.white_list = ["group_allow"]
    sample_sv.plugins.black_list = ["user_ban"]
    plugin_key = sample_sv.plugins.name
    entry_label = f"{plugin_key}_别名帮助"
    saved_help_items = list(help_utils.plugins_help["插件帮助一览"]["data"])
    # 模拟真实进程内插件不传 plugin_name 调用 register_help，验证 caller_resolve 穿过 help/utils.py
    fake_plugin_file = str(Path(help_utils.__file__).resolve().parents[1] / "plugins" / plugin_key / "help_mod.py")
    exec(
        compile("register_help(entry_label, '测帮助', None)", fake_plugin_file, "exec"),
        {"register_help": help_utils.register_help, "entry_label": entry_label},
    )
    assert help_utils.get_help_plugin_owner(entry_label) == plugin_key
    help_disk_file = tmp_path / "help" / "GsCore_6.jpg"
    help_disk_file.unlink(missing_ok=True)
    new_help_cache.pop("GsCore", None)
    had_core_cmd = "core_command" in SL.plugins
    if not had_core_cmd:
        Plugins(name="core_command", force=True)
    try:
        ev_allow = Event(raw_text="帮助", text="帮助", user_pm=6, group_id="group_allow", user_id="user_ok")
        ev_other_group = Event(raw_text="帮助", text="帮助", user_pm=6, group_id="group_other", user_id="user_ok")
        ev_black_user = Event(raw_text="帮助", text="帮助", user_pm=6, group_id="group_allow", user_id="user_ban")
        ev_direct = Event(raw_text="帮助", text="帮助", user_pm=6, user_type="direct", group_id=None, user_id="user_ok")

        _, names_allow = filter_plugins_help_for_event(ev_allow, 6)
        _, names_other = filter_plugins_help_for_event(ev_other_group, 6)
        _, names_black = filter_plugins_help_for_event(ev_black_user, 6)
        assert entry_label in names_allow
        assert entry_label not in names_other
        assert entry_label not in names_black

        # 带 ev 渲染不得写脏全局磁盘缓存或置位全局 cache["GsCore"]
        rendered = asyncio.run(draw_core_help(6, ev_allow))
        assert isinstance(rendered, bytes) and len(rendered) > 0
        assert not help_disk_file.exists()
        assert "GsCore" not in new_help_cache

        # 单条帮助移除不牵连同插件兄弟条目；插件自定义帮助桶进入 Core 帮助数据
        sibling_label = f"{plugin_key}_兄弟帮助"
        help_utils.register_help(sibling_label, "测兄弟", None, plugin_name=plugin_key)
        help_utils.clean_help_entry(entry_label)
        overview_names = {str(item["name"]) for item in help_utils.plugins_help["插件帮助一览"]["data"]}
        assert entry_label not in overview_names and sibling_label in overview_names
        from gsuid_core.help.model import PluginHelp

        custom_bucket: PluginHelp = {"desc": "自定义测试桶", "data": []}
        help_utils.plugins_help["自定义测试桶"] = custom_bucket
        import gsuid_core.help.draw_core_help as core_help_mod

        captured: set[str] = set()

        async def _fake_new_help(**kwargs: object) -> bytes:
            plugin_help = kwargs["plugin_help"]
            if isinstance(plugin_help, dict):
                captured.update(str(key) for key in plugin_help)
            return b"fake"

        monkeypatch.setattr(core_help_mod, "get_new_help", _fake_new_help)
        assert asyncio.run(draw_core_help(6)) == b"fake"
        assert "自定义测试桶" in captured and "插件帮助一览" in captured
        help_utils.plugins_help.pop("自定义测试桶", None)

        sample_sv.plugins.white_list = []
        sample_sv.plugins.area = "GROUP"
        _, names_direct = filter_plugins_help_for_event(ev_direct, 6)
        assert entry_label not in names_direct
    finally:
        if not had_core_cmd:
            from gsuid_core.sv import config_plugins

            SL.plugins.pop("core_command", None)
            config_plugins.pop("core_command", None)
        help_utils.clean_plugin_help(plugin_key)
        help_utils.plugins_help["插件帮助一览"]["data"][:] = saved_help_items


def test_dispatch_sort_and_longest_match(sample_sv: SV) -> None:
    async def _test() -> None:
        @sample_sv.on_command(("绑定", "绑定uid", "绑定UID"))
        async def _dummy(bot, ev):
            return None

        @sample_sv.on_fullmatch(("刷新面板", "面板"), block=True)
        async def _refresh(bot, ev):
            return None

        @sample_sv.on_regex(_CHAR_PANEL_RE, block=True)
        async def _detail(bot, ev):
            return None

        reset_trigger_index()
        index = get_trigger_index()
        cases: list[tuple[str, str, str, str | None]] = [
            ("测绑定uid123", "command", "绑定uid", "123"),
            ("测绑定123", "command", "绑定", "123"),
            ("测刷新面板", "fullmatch", "刷新面板", None),
        ]
        for raw, expected_type, expected_kw, expected_arg in cases:
            ev = _make_event(raw, pm=0)
            ranked = sorted(
                [t for t in index.candidates(ev) if t.check_command(ev)],
                key=lambda t: dispatch_sort_key(t, sample_sv.priority),
            )
            assert ranked[0].type == expected_type and ranked[0].keyword == expected_kw
            if expected_arg is not None:
                assert (await ranked[0].get_command(ev)).text == expected_arg

    asyncio.run(_test())


def test_prefix_gap_cjk_space_and_ascii_boundary(sample_sv: SV) -> None:
    @sample_sv.on_command("绑定")
    async def _cmd(bot, ev):
        pass

    @sample_sv.on_fullmatch("状态")
    async def _fm(bot, ev):
        pass

    @sample_sv.on_command("help")
    async def _h(bot, ev):
        pass

    cmd_trig = next(t for t in sample_sv.TL["command"].values() if t.prefix == "测" and t.keyword == "绑定")
    fm_trig = next(t for t in sample_sv.TL["fullmatch"].values() if t.prefix == "测")
    ascii_trig = next(t for t in sample_sv.TL["command"].values() if t.prefix == "test" and t.keyword == "help")

    for trig, raw, expected in (
        (cmd_trig, "测 绑定 123", True),
        (fm_trig, "测状态", True),
        (fm_trig, "测 状态", True),
        (fm_trig, "测状态 额外参数", False),
        (ascii_trig, "testhelp", True),
        (ascii_trig, "test help", True),
        (ascii_trig, "testhell", False),
    ):
        assert trig.check_command(_make_event(raw, pm=0)) is expected, raw

    ev_arg = _make_event("测绑定 123 456", pm=0)
    assert cmd_trig.check_command(ev_arg) is True
    assert asyncio.run(cmd_trig.get_command(ev_arg)).text == "123 456"


def test_trigger_index_rebuild_and_owner(sample_sv: SV) -> None:
    before = get_trigger_index().version

    @sample_sv.on_command("新动态命令")
    async def _dyn(bot, ev):
        pass

    second = get_trigger_index()
    assert second.version > before
    ev = _make_event("测新动态命令", pm=0)
    candidates = list(second.candidates(ev))
    assert any(t.keyword == "新动态命令" for t in candidates)
    for trigger in candidates:
        owner = second.owner_of(trigger)
        assert owner is not None and owner.name == sample_sv.name

    # 无真实 Bot 的子代理上下文调用 to_ai 触发器不得抛 AssertionError
    from gsuid_core.bot import Bot
    from tests._support import make_run_ctx
    from gsuid_core.ai_core.register import find_tool_base, unregister_tool
    from gsuid_core.ai_core.trigger_bridge import _register_trigger_as_ai_tool

    async def _probe_headless_trigger(bot: Bot, ev_inner: Event) -> None:
        await bot.send(f"ok:{ev_inner.text}")

    _probe_headless_trigger.__name__ = "_probe_headless_trigger_r2"
    _sv = SV("_test_headless_r2", pm=6)
    _register_trigger_as_ai_tool(_probe_headless_trigger, "无头测试", "无头触发器测试", _sv, "command")
    try:
        tb = find_tool_base("_probe_headless_trigger_r2")
        assert tb is not None
        rctx = make_run_ctx(ev=ev, bot=None, allow_user_outbound=False)
        res_headless = asyncio.run(tb.tool.function(rctx, text="ping"))
        assert "ok:ping" in res_headless
    finally:
        unregister_tool("_probe_headless_trigger_r2")


def test_inbox_scheduler_settle_and_one_time_settlement(monkeypatch: pytest.MonkeyPatch) -> None:
    """收件箱调度：并批、不复活、read_seq 推进、TTL、错误重试与静默窗。"""
    from gsuid_core.ai_core.inbox.state import classify_wake

    async def main() -> None:
        rig = _InboxRig(start=1000.0, group_id="70001", manual_outcomes=True)
        sid = rig.make_event("probe", uid="100000002").session_id

        # 1) settle 首轮；运行中到达 3 项并入单轮；清空后无活跃会话
        rig.submit(1, uid="100000002", kind="mention")
        t1 = await rig.start_next()
        for seq in (2, 3, 4):
            rig.submit(seq, uid="100000003", kind="mention")
        rig.outcomes.put_nowait(TurnOutcome(reached_model=True, error=False, answered=frozenset({1})))
        await t1
        t2 = await rig.start_next()
        assert [e.item.seq for e in rig.batches[0].entries] == [1]
        assert [e.item.seq for e in rig.batches[1].entries] == [2, 3, 4]
        rig.outcomes.put_nowait(TurnOutcome(reached_model=True, error=False, answered=frozenset({2})))
        await t2
        await rig.pump()
        assert rig.ws.queue.empty() and not rig.sched.has_active_session(sid)

        # 2) 已落定项不复活；TTL 过期项直接 expired 不成批
        for seq in (10, 11):
            rig.submit(seq, uid="100000003", kind="mention")
        turn3 = await rig.drain_next(TurnOutcome(reached_model=True, error=False, answered=frozenset()))
        assert [e.item.seq for e in turn3.entries] == [10, 11]
        assert rig.ws.queue.empty() and not rig.sched.has_active_session(sid)

        stale = rig.submit(8, uid="100000002", kind="mention", created_at=rig.now - 1000.0)
        await rig.pump()
        assert stale.item.state == "expired" and rig.ws.queue.empty() and not rig.sched.has_active_session(sid)

        # 3) runner 报错：模型前异常重试一次后过期；已达模型故障不重试直接过期
        e9 = rig.submit(9, uid="100000002", kind="mention")
        fail_pre = TurnOutcome(reached_model=False, error=True, answered=frozenset())
        await rig.drain_next(fail_pre)
        await rig.drain_next(fail_pre)
        assert e9.item.state == "expired" and e9.item.retries == 2
        assert rig.ws.queue.empty() and not rig.sched.has_active_session(sid)

        e19 = rig.submit(19, uid="100000002", kind="mention")
        await rig.drain_next(TurnOutcome(reached_model=True, error=True, answered=frozenset()))
        assert e19.item.state == "expired" and e19.item.retries == 0
        assert rig.ws.queue.empty() and not rig.sched.has_active_session(sid)

        # 4) 跨清空保留 last_read_seq；reached_model=False 不推进游标；清史回绕归 0
        base_ev = Event("OneBot", "900000001", "g0", "group", "70002", "100000002", {}, 6)
        with isolated_history(base_ev) as hm:
            hm.add_message(base_ev, role="user", content="消息1", metadata={"msg_id": "g1"})
            rec2 = hm.add_message(base_ev, role="user", content="@机器人 消息2", metadata={"msg_id": "g2"})
            assert rec2.link is not None
            rig.submit(rec2.link.seq, uid="100000002", kind="mention", event=base_ev)
            await rig.drain_next(TurnOutcome(reached_model=True, error=False, answered=frozenset({rec2.link.seq})))
            assert not rig.sched.has_active_session(base_ev.session_id)

            hm.add_message(base_ev, role="user", content="中间静默消息3", metadata={"msg_id": "g3"})
            rec4 = hm.add_message(base_ev, role="user", content="@机器人 消息4", metadata={"msg_id": "g4"})
            assert rec4.link is not None
            e_miss = rig.submit(rec4.link.seq, uid="100000002", kind="mention", event=base_ev)
            await rig.drain_next(TurnOutcome(reached_model=False, error=False, answered=frozenset()))
            assert e_miss.item.state == "dismissed" and not rig.sched.has_active_session(base_ev.session_id)

            rec5 = hm.add_message(base_ev, role="user", content="@机器人 消息5", metadata={"msg_id": "g5"})
            assert rec5.link is not None
            rig.submit(rec5.link.seq, uid="100000002", kind="mention", event=base_ev)
            turn_after_miss = await rig.drain_next(
                TurnOutcome(reached_model=True, error=False, answered=frozenset({rec5.link.seq}))
            )
            assert turn_after_miss.from_seq == rec2.link.seq

            hm.clear_history(base_ev)
            rec_new = hm.add_message(base_ev, role="user", content="清史后消息1", metadata={"msg_id": "g_new1"})
            assert rec_new.link is not None and rec_new.link.seq == 1
            rig.submit(rec_new.link.seq, uid="100000002", kind="mention", event=base_ev)
            turn_wrapped = await rig.drain_next(TurnOutcome(reached_model=True, error=False, answered=frozenset({1})))
            assert turn_wrapped.from_seq == 0

        # 5) 关窗撤回排队纯 followup：不误跑漏网软项，不伤同人新硬唤醒或他人项
        rig_d = _InboxRig(start=2000.0, group_id="70003", manual_outcomes=True)
        sid_d = rig_d.make_event("d0", uid="100000002").session_id
        rig_d.submit(1, uid="100000002", kind="followup", strength="soft")
        td1 = await rig_d.start_next()
        e_queued = rig_d.submit(2, uid="100000002", kind="followup", strength="soft")
        assert rig_d.sched.dismiss_pending_followups(sid_d, "测试人格", "100000002") == 1
        assert e_queued.item.state == "dismissed"
        rig_d.outcomes.put_nowait(TurnOutcome(reached_model=True, error=False, answered=frozenset()))
        await td1
        await rig_d.pump()
        assert len(rig_d.batches) == 1 and not rig_d.sched.has_active_session(sid_d)

        rig_d.submit(3, uid="100000002", kind="followup", strength="soft")
        td2 = await rig_d.start_next()
        e_soft = rig_d.submit(4, uid="100000002", kind="followup", strength="soft")
        e_hard = rig_d.submit(5, uid="100000002", kind="mention", strength="hard")
        assert rig_d.sched.dismiss_pending_followups(sid_d, "测试人格", "100000002") == 0
        assert e_soft.item.state == "pending" and e_hard.item.state == "pending"
        rig_d.outcomes.put_nowait(TurnOutcome(reached_model=True, error=False, answered=frozenset()))
        await td2
        td3 = await rig_d.start_next()
        assert [e.item.seq for e in rig_d.batches[-1].entries] == [4, 5]
        rig_d.outcomes.put_nowait(TurnOutcome(reached_model=True, error=False, answered=frozenset({5})))
        await td3
        await rig_d.pump()

        # 6) 静默窗时长表驱动：通过公开 submit + 记录的 sleeps 验证首窗策略
        settle_cases: list[tuple[Literal["group", "direct"], WakeKind, Strength, str, bool, float]] = [
            ("direct", "private", "hard", "你好", False, 4.0),
            ("group", "mention", "hard", "今日指标如何？", False, 4.0),
            ("group", "mention", "hard", "", True, 8.0),
            ("group", "mention", "hard", "你好", True, 4.0),
            ("group", "name", "hard", "测试人格", False, 8.0),
            ("group", "name", "hard", "测试人格早安", False, 4.0),
            ("group", "name", "hard", "测试别名", False, 8.0),
            ("group", "followup", "soft", "顺带一提", False, 8.0),
        ]
        with monkeypatch.context() as mp:
            mp.setattr("gsuid_core.ai_core.memory.group_profile.collect_persona_surfaces", lambda _n: ("测试别名",))
            for idx, (user_type, kind, strength, raw_text, at_bot, expected_s) in enumerate(settle_cases, start=100):
                rig_s = _InboxRig(start=4000.0, group_id=f"709{idx}")
                ev_s = rig_s.make_event(f"sw_{idx}", user_type=user_type, raw_text=raw_text, at_bot=at_bot)
                rig_s.submit(idx, kind=kind, strength=strength, event=ev_s)
                await rig_s.drain_next()
                assert rig_s.sleeps == [expected_s], (user_type, kind, raw_text)

    asyncio.run(main())

    wake_cases: list[tuple[str, str | None, str, WakeKind]] = [
        ("group", "self", "哈哈哈", "quote_self"),
        ("group", "self", "测试人格 你看看这个", "name"),
        ("direct", None, "", "private"),
    ]
    for user_type, reply_to_author, raw_text, expected_kind in wake_cases:
        assert (
            classify_wake(
                user_type=user_type,
                at_self=False,
                reply_to_author=reply_to_author,
                raw_text=raw_text,
                wake_names=["测试人格"],
                in_followup=False,
                has_at_others=False,
            )
            == expected_kind
        )


def test_quoted_image_attribution_and_unread_image_filtering(monkeypatch: pytest.MonkeyPatch) -> None:
    """引用图拆入 reply_image_id_list、时间线行内图片句柄收口与按群隔离图片落盘。"""
    import io

    from PIL import Image

    import gsuid_core.utils.resource_manager as rm_mod
    from gsuid_core.handler import msg_process, _record_inbound_history
    from gsuid_core.message_history import MessageRecord
    from gsuid_core.ai_core.thread_view import render_delta
    from gsuid_core.utils.resource_manager import ResourceManager
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.multimodal.payload import prepare_media_payload

    monkeypatch.setattr(ai_config.get_config("lazy_image_read"), "data", True)

    async def scenario() -> None:
        base_ev = Event("OneBot", "900000001", "m0", "group", "70009", "100000001", {}, 6)

        async def _ingest(
            msg_id: str, content: list[Message], *, uid: str = "100000002", nickname: str = ""
        ) -> tuple[Event, MessageRecord | None]:
            ev = await msg_process(_make_recv(msg_id, content, uid=uid, nickname=nickname))
            return ev, _record_inbound_history(ev)

        with isolated_history(base_ev) as hm:
            hm.add_message(
                base_ev,
                role="assistant",
                content="[图片/文件]",
                metadata={"msg_id": "bot_card_1", "speech_channel": "command"},
            )
            ev_quote, rec_q = await _ingest(
                "u_quote_1",
                [
                    Message("text", "测试人格，注意防潮"),
                    Message("reply_id", "bot_card_1"),
                    Message("image", "https://example.invalid/bot_card.png"),
                    Message("reply", ""),
                ],
                nickname="测试用户B",
            )
            assert len(ev_quote.image_id_list) == 1 and ev_quote.reply_image_id_list == ev_quote.image_id_list
            assert rec_q is not None and "image_id_list" not in rec_q.metadata and "images" not in rec_q.metadata
            assert rec_q.metadata["reply_image_id_list"] == ev_quote.reply_image_id_list

            ev_auto, rec_auto = await _ingest(
                "u_auto_at_1",
                [
                    Message("reply_id", "out_of_window_bot_msg"),
                    Message("reply", "测试播报正文"),
                    Message("at", "900000001"),
                    Message("text", "这"),
                ],
                nickname="测试用户B",
            )
            assert ev_auto.at_bot is True and ev_auto.quote_auto_at is True
            assert rec_auto is not None and rec_auto.link is not None
            assert rec_auto.link.at_self is False and rec_auto.link.reply_to_author == "self"

            ev_explicit, rec_exp = await _ingest(
                "u_explicit_at_2",
                [
                    Message("reply_id", "out_of_window_bot_msg"),
                    Message("reply", "测试播报正文"),
                    Message("at", "900000001"),
                    Message("at", "900000001"),
                    Message("text", "帮我看看"),
                ],
                nickname="测试用户B",
            )
            assert ev_explicit.at_bot is True and ev_explicit.quote_auto_at is False
            assert rec_exp is not None and rec_exp.link is not None and rec_exp.link.at_self is True

            q_delta = render_delta(
                hm.get_history(base_ev),
                from_seq=0,
                head_seq=hm.head_seq(base_ev),
                backfill=False,
                pending_seqs=frozenset({rec_q.link.seq if rec_q.link else 2}),
                persona_name="测试人格",
                private=False,
            )
            assert f"[引用图 {ev_quote.reply_image_id_list[0]}]" in q_delta
            payload, _ = await prepare_media_payload([(2, ev_quote)], q_delta)
            assert len(payload) == 1 and payload[0] == q_delta

            # 非线程视图路径（text 未内联图片ID）在 lazy_image_read=True 下仍必须补发惰性图片句柄
            plain_payload, _ = await prepare_media_payload([(2, ev_quote)], "帮我看这张图")
            assert len(plain_payload) == 2
            assert isinstance(plain_payload[1], str) and ev_quote.reply_image_id_list[0] in plain_payload[1]
            ev_own_plain = Event("OneBot", "900000001", "m_own_p", "direct", None, "100000001", {}, 6)
            ev_own_plain.image_id_list = ["img_0000000000000001"]
            own_payload, _ = await prepare_media_payload([(1, ev_own_plain)], "这是什么图")
            assert len(own_payload) == 2 and isinstance(own_payload[1], str)
            assert "img_0000000000000001" in own_payload[1] and "read_image" in own_payload[1]

            ev_chain, rec_chain = await _ingest(
                "u_chain_own_img",
                [
                    Message("reply_id", "u_quote_1"),
                    Message("reply", "测试人格，注意防潮"),
                    Message("image", "https://example.invalid/user_c_own.png"),
                    Message("text", "帮我看下这张新图"),
                ],
                uid="100000005",
                nickname="测试用户C",
            )
            assert ev_chain.reply_image_id_list == []
            assert rec_chain is not None and rec_chain.metadata["image_id_list"] == ev_chain.image_id_list
            c_delta = render_delta(
                hm.get_history(base_ev),
                from_seq=0,
                head_seq=hm.head_seq(base_ev),
                backfill=False,
                pending_seqs=frozenset({rec_chain.link.seq if rec_chain.link else 5}),
                persona_name="测试人格",
                private=False,
            )
            assert f"[图片 {ev_chain.image_id_list[0]}]" in c_delta

            _, rec_split_img = await _ingest(
                "u_split_1", [Message("image", "https://example.invalid/doc.png")], uid="100000004"
            )
            _, rec_split_q = await _ingest("u_split_2", [Message("text", "测试人格帮我看下这张图")], uid="100000004")
            assert rec_split_img is not None and rec_split_q is not None and rec_split_q.link is not None
            split_delta = render_delta(
                hm.get_history(base_ev),
                from_seq=0,
                head_seq=hm.head_seq(base_ev),
                backfill=False,
                pending_seqs=frozenset({rec_split_q.link.seq}),
                persona_name="测试人格",
                private=False,
            )
            split_iid = rec_split_img.metadata["image_id_list"][0]
            assert f"[图片 {split_iid}]" in split_delta

            # 合并转发内图片/视频/语音登记到 RM（与顶层 image_id_list 隔离）、引用复用与时间线截断兜底
            import base64

            from gsuid_core.models import NODE_MAX_MEDIA, format_node_preview
            from gsuid_core.segment import MessageSegment
            from gsuid_core.ai_core.models import ToolContext
            from gsuid_core.utils.resource_manager import RM as global_rm
            from gsuid_core.ai_core.interaction_scaffold import message_has_media_handles
            from gsuid_core.ai_core.buildin_tools.visibility import (
                context_has_image,
                context_has_video,
            )

            @dataclass(frozen=True)
            class _ScanCtx:
                deps: ToolContext | None
                messages: tuple[object, ...] = ()

            sample_buf = io.BytesIO()
            Image.new("RGB", (8, 8), (10, 20, 30)).save(sample_buf, format="PNG")
            raw_png = sample_buf.getvalue()
            b64_img = "base64://" + base64.b64encode(raw_png).decode()
            data_uri_img = "data:image/png;base64," + base64.b64encode(raw_png).decode()
            tracked_rids: list[str] = []

            try:
                fwd_items: list[Message] = [Message("text", "测试转发人:"), Message("image", b64_img)]
                for i in range(12):
                    fwd_items.append(Message("image", f"https://example.invalid/fwd_{i}.png"))
                fwd_items.append(Message("text", "测试配文"))
                fwd_items.append(Message("video", "https://example.invalid/fwd_clip.mp4"))
                fwd_items.append(Message("record", "https://example.invalid/fwd_voice.amr"))

                ev_fwd, rec_fwd = await _ingest(
                    "u_fwd_1",
                    [Message("node", fwd_items)],
                    uid="100000006",
                    nickname="测试用户D",
                )
                tracked_rids.extend(ev_fwd.node_media_ids.values())
                assert ev_fwd.image_id_list == [] and ev_fwd.image_list == [] and ev_fwd.video_id_list == []
                fwd_img_ids = [rid for rid in ev_fwd.node_media_ids.values() if rid.startswith("img_")]
                fwd_vid_ids = [rid for rid in ev_fwd.node_media_ids.values() if rid.startswith("vid_")]
                fwd_aud_ids = [rid for rid in ev_fwd.node_media_ids.values() if rid.startswith("aud_")]
                assert len(fwd_img_ids) == 13 and len(fwd_vid_ids) == 1 and len(fwd_aud_ids) == 1
                assert all(global_rm.has(rid) for rid in fwd_img_ids)
                assert rec_fwd is not None and rec_fwd.link is not None
                assert isinstance(rec_fwd.metadata["node"], list)
                assert sum(1 for it in rec_fwd.metadata["node"] if isinstance(it, dict) and "resource_id" in it) == 15
                b64_entry = rec_fwd.metadata["node"][1]
                assert isinstance(b64_entry, dict) and b64_entry["data"] == f"/api/history/resource/{fwd_img_ids[0]}"

                # 即使顶层 image_id_list 为空，合并转发含图/视频也会放行 read_image / read_video 且感知 has_media
                fwd_scan = _ScanCtx(deps=ToolContext(bot=None, ev=ev_fwd))
                assert context_has_image(fwd_scan) is True and context_has_video(fwd_scan) is True
                assert message_has_media_handles("", node_media_ids=ev_fwd.node_media_ids) is True
                assert message_has_media_handles("", video_id_list=fwd_vid_ids) is True

                # 引用窗口内合并转发：复用同一组 img_xxx 句柄（含 base64），时间线不重复堆叠，payload 完整内联全部句柄
                ev_fwd_q, rec_fwd_q = await _ingest(
                    "u_fwd_q_1",
                    [
                        Message("reply_id", "u_fwd_1"),
                        Message("reply", "[合并转发]\n测试转发人:\n[图片]"),
                        Message("node", fwd_items),
                        Message("text", "测试人格汇总一下这些图"),
                    ],
                    uid="100000006",
                    nickname="测试用户D",
                )
                assert ev_fwd_q.node_media_ids == ev_fwd.node_media_ids
                assert rec_fwd_q is not None and rec_fwd_q.link is not None
                assert rec_fwd_q.metadata["node_from_quote"] is True
                fwd_delta = render_delta(
                    hm.get_history(base_ev),
                    from_seq=0,
                    head_seq=hm.head_seq(base_ev),
                    backfill=False,
                    pending_seqs=frozenset({rec_fwd_q.link.seq}),
                    persona_name="测试人格",
                    private=False,
                )
                for rid in fwd_img_ids:
                    assert f"[图片 {rid}]" in fwd_delta
                    assert f"[引用图 {rid}]" not in fwd_delta

                fwd_payload, _ = await prepare_media_payload([(rec_fwd_q.link.seq, ev_fwd_q)], fwd_delta)
                assert len(fwd_payload) >= 2 and isinstance(fwd_payload[1], str)
                assert "--- 合并转发 ---" in fwd_payload[1]
                assert all(f"[图片 {rid}]" in fwd_payload[1] for rid in fwd_img_ids)
                assert f"[视频 {fwd_vid_ids[0]}]" in fwd_payload[1]
                assert f"[语音 {fwd_aud_ids[0]}]" in fwd_payload[1]
                assert any(isinstance(p, str) and "合并转发包含视频" in p for p in fwd_payload[2:])

                # bytes 与 data:image/... 载荷同样支持入站资源路由与引用复用（不把原始 DataURI 落库）
                bin_items = [Message("image", raw_png), Message("image", data_uri_img)]
                ev_bin, rec_bin = await _ingest("u_fwd_bin", [Message("node", bin_items)], uid="100000006")
                tracked_rids.extend(ev_bin.node_media_ids.values())
                assert rec_bin is not None and isinstance(rec_bin.metadata["node"], list)
                bin_rids = [ev_bin.node_media_ids[0], ev_bin.node_media_ids[1]]
                assert rec_bin.metadata["node"][0]["data"] == f"/api/history/resource/{bin_rids[0]}"
                assert rec_bin.metadata["node"][1]["data"] == f"/api/history/resource/{bin_rids[1]}"
                ev_bin_q, _ = await _ingest(
                    "u_fwd_bin_q",
                    [Message("reply_id", "u_fwd_bin"), Message("node", bin_items), Message("text", "再看下这两张")],
                    uid="100000006",
                )
                tracked_rids.extend(ev_bin_q.node_media_ids.values())
                assert ev_bin_q.node_media_ids == ev_bin.node_media_ids

                # 回复合并转发且仅 @Bot（无正文）：归属为引用转发，不把原转发正文复写进本条 content
                ev_at_only, rec_at_only = await _ingest(
                    "u_fwd_at_only",
                    [
                        Message("reply_id", "u_fwd_1"),
                        Message("reply", "[合并转发]\n测试转发人:\n[图片]"),
                        Message("node", fwd_items),
                        Message("at", "900000001"),
                    ],
                    uid="100000006",
                    nickname="测试用户D",
                )
                tracked_rids.extend(ev_at_only.node_media_ids.values())
                assert rec_at_only is not None and rec_at_only.metadata["node_from_quote"] is True
                assert fwd_img_ids[0] not in rec_at_only.content

                # 旧式适配器兼容：引用转发时若把 node 内图也报作顶层 image，去重回收且保留发言人自有图
                own_top_url = "https://example.invalid/own_top.png"
                ev_legacy_q, rec_legacy_q = await _ingest(
                    "u_fwd_legacy_dup",
                    [
                        Message("image", own_top_url),
                        Message("text", "对比下转发里的图"),
                        Message("reply_id", "u_fwd_1"),
                        Message("reply", "[合并转发]\n测试转发人:\n[图片]"),
                        Message("node", fwd_items),
                        Message("image", "https://example.invalid/fwd_0.png"),
                        Message("image", b64_img),
                    ],
                    uid="100000006",
                    nickname="测试用户D",
                )
                assert rec_legacy_q is not None
                assert ev_legacy_q.image_list == [own_top_url]
                assert len(ev_legacy_q.image_id_list) == 1
                assert ev_legacy_q.reply_image_id_list == []
                assert rec_legacy_q.metadata["image_id_list"] == ev_legacy_q.image_id_list
                assert rec_legacy_q.metadata["node_from_quote"] is True
                assert [v for v in ev_legacy_q.node_media_ids.values() if v.startswith("img_")] == fwd_img_ids
                tracked_rids.extend(ev_legacy_q.image_id_list)

                # 引用普通消息 + 自己发合并转发且附正文：node_from_quote=False 显式落库，按自发图展示而非引用图
                _, _ = await _ingest(
                    "u_plain_ref",
                    [Message("text", "发个清单看看")],
                    uid="100000005",
                    nickname="测试用户C",
                )
                ev_own_node, rec_own_node = await _ingest(
                    "u_own_node_with_reply",
                    [
                        Message("text", "给你打包好了"),
                        Message("reply_id", "u_plain_ref"),
                        Message("reply", "发个清单看看"),
                        Message("node", [Message("image", "https://example.invalid/own_fwd.png")]),
                    ],
                    uid="100000006",
                    nickname="测试用户D",
                )
                tracked_rids.extend(ev_own_node.node_media_ids.values())
                assert rec_own_node is not None and rec_own_node.link is not None
                assert rec_own_node.metadata["node_from_quote"] is False
                own_node_rid = next(iter(ev_own_node.node_media_ids.values()))
                own_node_delta = render_delta(
                    hm.get_history(base_ev),
                    from_seq=0,
                    head_seq=hm.head_seq(base_ev),
                    backfill=False,
                    pending_seqs=frozenset({rec_own_node.link.seq}),
                    persona_name="测试人格",
                    private=False,
                )
                assert f"[图片 {own_node_rid}]" in own_node_delta
                assert f"[引用图 {own_node_rid}]" not in own_node_delta

                # 引用普通消息 + 空 node 同样显式落库 node_from_quote=False
                _, rec_empty_node = await _ingest(
                    "u_empty_node_reply",
                    [Message("reply_id", "u_plain_ref"), Message("text", "空转发"), Message("node", [])],
                    uid="100000006",
                )
                assert rec_empty_node is not None and rec_empty_node.metadata["node_from_quote"] is False

                # 引用窗口外合并转发（含仅 @Bot 无正文）：时间线以 [引用图 img_xxx] 挂出，不误标成发言人自发图
                ev_oow_q, rec_oow_q = await _ingest(
                    "u_fwd_oow_1",
                    [
                        Message("reply_id", "expired_fwd_msg"),
                        Message("reply", "[合并转发]\n旧内容"),
                        Message("node", [Message("image", "https://example.invalid/oow_0.png")]),
                        Message("at", "900000001"),
                    ],
                    uid="100000006",
                    nickname="测试用户D",
                )
                tracked_rids.extend(ev_oow_q.node_media_ids.values())
                assert rec_oow_q is not None and rec_oow_q.link is not None
                assert rec_oow_q.metadata["node_from_quote"] is True
                oow_rid = next(iter(ev_oow_q.node_media_ids.values()))
                oow_delta = render_delta(
                    hm.get_history(base_ev),
                    from_seq=0,
                    head_seq=hm.head_seq(base_ev),
                    backfill=False,
                    pending_seqs=frozenset({rec_oow_q.link.seq}),
                    persona_name="测试人格",
                    private=False,
                )
                assert f"[引用图 {oow_rid}]" in oow_delta
                assert f"[图片 {oow_rid}]" not in oow_delta

                # resolve_resource_fallback 与 attach_visual_digest 覆盖 metadata["node"]
                fb_url, fb_gid = hm.resolve_resource_fallback(fwd_img_ids[1])
                assert fb_url == "https://example.invalid/fwd_0.png" and fb_gid == "70009"
                assert hm.attach_visual_digest(ev_fwd.session_id, fwd_img_ids[1], "示例数值截图") is True
                dig_delta = render_delta(
                    hm.get_history(base_ev),
                    from_seq=0,
                    head_seq=hm.head_seq(base_ev),
                    backfill=False,
                    pending_seqs=frozenset({rec_fwd_q.link.seq}),
                    persona_name="测试人格",
                    private=False,
                )
                assert f"[图片 {fwd_img_ids[1]}: 示例数值截图]" in dig_delta

                # 出站 MessageSegment.node 也会登记媒体句柄并落 metadata["node"][i]["resource_id"]
                out_bot = _Bot("OneBot")
                out_ev = Event("OneBot", "900000001", "m_out", "group", "70009", "900000001", {}, 6, WS_BOT_ID="OneBot")
                out_node = MessageSegment.node([Message("text", "公告汇总"), Message("image", b64_img)])
                with isolated_history(out_ev):
                    await out_bot.target_send(out_node, "group", "70009", "OneBot", "900000001")
                    while not out_bot._send_queue.empty():
                        await out_bot._send_queue.get_nowait()
                    out_rec = hm.get_history(out_ev)[-1]
                out_node_meta = out_rec.metadata["node"]
                assert isinstance(out_node_meta, list) and len(out_node_meta) == 2
                out_rid = out_node_meta[1]["resource_id"]
                assert (
                    isinstance(out_rid, str) and out_rid.startswith("img_") and f"[图片 {out_rid}]" in out_rec.content
                )
                assert out_node_meta[1]["data"] == f"/api/history/resource/{out_rid}"
                tracked_rids.append(out_rid)

                # 已有 RM 句柄直接复用、不二次包装成坏句柄；过期句柄跳过不注册；重复出现句柄均带视觉摘要
                from gsuid_core.message_history import register_node_media, node_items_to_history

                stale_rid = "img_00000000deadbeef"
                reused_items = [Message("image", out_rid), Message("image", stale_rid)]
                reused_map = register_node_media(reused_items, group_id="70009")
                assert reused_map == {0: out_rid}
                reused_hist = node_items_to_history(reused_items, media_ids=reused_map)
                assert reused_hist[0] == {
                    "type": "image",
                    "data": f"/api/history/resource/{out_rid}",
                    "resource_id": out_rid,
                }
                assert reused_hist[1] == {"type": "text", "data": "[图片]"}
                ev_dup_rid, rec_dup_rid = await _ingest(
                    "u_fwd_dup_rid",
                    [Message("node", [Message("image", out_rid), Message("image", out_rid)])],
                    uid="100000006",
                )
                assert rec_dup_rid is not None and rec_dup_rid.link is not None
                assert hm.attach_visual_digest(ev_dup_rid.session_id, out_rid, "重复图摘要") is True
                dup_rid_delta = render_delta(
                    hm.get_history(base_ev),
                    from_seq=0,
                    head_seq=hm.head_seq(base_ev),
                    backfill=False,
                    pending_seqs=frozenset({rec_dup_rid.link.seq}),
                    persona_name="测试人格",
                    private=False,
                )
                assert dup_rid_delta.count(f"[图片 {out_rid}: 重复图摘要]") >= 2

                # 上限保护与向后兼容：超 NODE_MAX_MEDIA 截断注册，不传 media_ids 保持原样 [图片]
                many_imgs = [
                    Message("image", f"https://example.invalid/cap_{i}.png") for i in range(NODE_MAX_MEDIA + 5)
                ]
                ev_cap, _ = await _ingest("u_fwd_cap", [Message("node", many_imgs)], uid="100000006")
                tracked_rids.extend(ev_cap.node_media_ids.values())
                assert len(ev_cap.node_media_ids) == NODE_MAX_MEDIA
                assert format_node_preview([Message("image", "https://example.invalid/x.png")]) == "[合并转发]\n[图片]"
            finally:
                for rid in tracked_rids:
                    global_rm.unregister(rid)

        rm_local = ResourceManager()
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), (120, 160, 200)).save(buf, format="PNG")
        png_bytes = buf.getvalue()
        rid = rm_local.register(png_bytes)
        tmp_group_dir = rm_mod.get_res_path(["ai_core", "group_media", "test_iso_g1"])
        try:
            assert await rm_local.pin_group_image(rid, "test_iso_g1", png_bytes) is True
            rm_local._store.clear()
            assert rm_local.has(rid, group_id="test_iso_g1") is True
            assert rm_local.has(rid, group_id="test_iso_g2") is False
            assert rm_local.has(rid) is False
            restored = await rm_local.get(rid, group_id="test_iso_g1")
            assert len(restored) > 0
            with pytest.raises(ValueError):
                await rm_local.get(rid, group_id="test_iso_g2")
            with pytest.raises(ValueError):
                await rm_local.get(rid)
        finally:
            if tmp_group_dir.is_dir():
                for f in tmp_group_dir.glob("*"):
                    f.unlink(missing_ok=True)
                tmp_group_dir.rmdir()

    asyncio.run(scenario())


def test_group_multi_speaker_coalesce_dedup_and_handle_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """群聊同人连发聚批、去重维度、settling 续发封顶、handle_event 端到端与速率门控。"""
    import gsuid_core.handler as handler_mod
    import gsuid_core.ai_core.hooks as hooks_mod
    import gsuid_core.ai_core.startup as startup_mod
    import gsuid_core.ai_core.persona.config as persona_cfg_mod
    import gsuid_core.ai_core.inbox.scheduler as inbox_sched_mod
    import gsuid_core.buildin_plugins.core_command.core_ai_control.state as ai_ctrl_mod
    from gsuid_core.message_history import MessageRecord
    from gsuid_core.ai_core.followup_window import group_is_too_busy_for_followup

    async def scenario() -> None:
        from gsuid_core.bot import Bot
        from gsuid_core.ai_core.models import ToolContext
        from gsuid_core.ai_core.buildin_tools.call_tool import _bind_caller_deps

        # 1) 同说话人连发顺延；结算窗口内的多说话人合并进同一 InboxTurn（不顺延他人计时），保留各自 Event
        rig_c = _InboxRig(start=2000.0, ws_id="coalesce_ws")
        rig_c.submit(21, uid="100000001", raw_text="在吗")
        rig_c.now = 2000.3
        rig_c.submit(22, uid="100000001", raw_text="帮我查个东西")
        rig_c.now = 2000.5
        rig_c.submit(23, uid="100000002", raw_text="我也问一下")
        first_turn = await rig_c.drain_next()
        assert rig_c.turn_times[0] == pytest.approx(2004.8)
        assert [e.item.seq for e in first_turn.entries] == [21, 22, 23]
        assert first_turn.distinct_speaker_ids == ("100000001", "100000002")
        assert set(first_turn.events_by_seq) == {21, 22, 23}

        # 2) call_tool 按 source_seq 切调用者 Event，支持公开代查 at_user_id 与仅主人 act_as_user_id
        ev_u1 = first_turn.events_by_seq[21]
        ev_u2 = first_turn.events_by_seq[23]
        ev_u1.user_pm = 0
        ev_u1.sender = {"nickname": "测试主人", "avatar": "https://example.invalid/master.png"}
        ev_u2.user_pm = 6
        multi_deps = ToolContext(bot=Bot(rig_c.ws, ev_u1), ev=ev_u1, events_by_seq=first_turn.events_by_seq)
        bad_deps, _, _, _, err_missing = _bind_caller_deps(multi_deps, source_seq=0, at_user_id="", act_as_user_id="")
        assert bad_deps is None and "source_seq" in err_missing

        u2_deps, eff_at, c_uid2, c_seq2, err_ok = _bind_caller_deps(
            multi_deps, source_seq=23, at_user_id="<@100000009>", act_as_user_id=""
        )
        assert err_ok == "" and u2_deps is not None and u2_deps.ev is not None
        assert u2_deps.ev.user_id == "100000002" and u2_deps.ev.at == "100000009" and eff_at == "100000009"
        assert c_uid2 == "100000002" and c_seq2 == 23

        deny_deps, _, _, _, err_deny = _bind_caller_deps(
            multi_deps, source_seq=23, at_user_id="", act_as_user_id="100000009"
        )
        assert deny_deps is None and "权限不足" in err_deny

        master_deps, _, c_uid_m, c_seq_m, err_master = _bind_caller_deps(
            multi_deps, source_seq=21, at_user_id="", act_as_user_id="100000009"
        )
        assert err_master == "" and master_deps is not None and master_deps.ev is not None
        assert master_deps.ev.user_id == "100000009" and master_deps.ev.sender == {}
        assert c_uid_m == "100000001" and c_seq_m == 21

        # 3) 同批内仅折叠同一说话人的全等重复句，不同说话人或带图消息全部保留交由主 Agent 自主判断
        rig_d = _InboxRig(start=2100.0, ws_id="dedup_ws")
        rig_d.submit(41, uid="100000001", raw_text="测试人格，领每日奖励")
        rig_d.submit(42, uid="100000001", raw_text="测试人格，领每日奖励", created_at=rig_d.now + 0.1)
        rig_d.submit(43, uid="100000002", raw_text="测试人格，领每日奖励", created_at=rig_d.now + 0.2)
        rig_d.submit(
            44, uid="100000001", raw_text="测试人格，领每日奖励", created_at=rig_d.now + 0.3, image_id="img_own_1"
        )
        merged_turn = await rig_d.drain_next()
        assert [e.item.seq for e in merged_turn.entries] == [41, 43, 44]

        # 4) 同说话人 settling 续发：is_awaiting_speaker、4s 滑动、12s 封顶、soft+hard 保序与回执隔离
        rig_k = _InboxRig(start=3000.0, ws_id="cont_ws")
        sid_c = rig_k.make_event("probe_c").session_id
        assert rig_k.sched.is_awaiting_speaker(sid_c, "测试人格", "100000001") is False
        rig_k.submit(71, uid="100000001", kind="mention", raw_text="帮我看看", at_bot=True)
        assert rig_k.sched.is_awaiting_speaker(sid_c, "测试人格", "100000001") is True
        assert rig_k.sched.is_awaiting_speaker(sid_c, "测试人格", "100000002") is False
        rig_k.now = 3002.5
        rig_k.submit(72, uid="100000001", kind="followup", strength="soft", raw_text="刚才报错了")
        turn_slide = await rig_k.drain_next()
        assert rig_k.turn_times[-1] == pytest.approx(3006.5)
        assert [e.item.seq for e in turn_slide.entries] == [71, 72] and turn_slide.primary.item.seq == 71

        rig_k.now = 3100.0
        rig_k.submit(710, uid="100000001", kind="mention", raw_text="帮我看看", at_bot=True)
        rig_k.now = 3102.5
        rig_k.submit(720, uid="100000001", kind="followup", strength="soft", raw_text="刚才报错了")
        rig_k.now = 3110.0
        rig_k.submit(730, uid="100000001", kind="mention", raw_text="急用", at_bot=True)
        turn_cap = await rig_k.drain_next()
        assert rig_k.turn_times[-1] == pytest.approx(3112.0)
        assert [e.item.seq for e in turn_cap.entries] == [710, 720, 730] and turn_cap.primary.item.seq == 710

        rig_k.submit(74, uid="100000001", kind="followup", strength="soft", raw_text="等等")
        rig_k.submit(75, uid="100000001", kind="mention", raw_text="查一下", at_bot=True)
        turn_sh = await rig_k.drain_next()
        assert [e.item.seq for e in turn_sh.entries] == [74, 75] and turn_sh.primary.item.seq == 75

        rig_k.hold_turn()
        rig_k.submit(76, uid="100000001", kind="mention", raw_text="第一轮", at_bot=True)
        t_in_flight = await rig_k.start_next()
        assert rig_k.sched.is_awaiting_speaker(sid_c, "测试人格", "100000001") is False
        rig_k.submit(77, uid="100000002", kind="mention", raw_text="排队句1", at_bot=True)
        assert rig_k.sched.is_awaiting_speaker(sid_c, "测试人格", "100000002") is True
        rig_k.submit(78, uid="100000002", kind="followup", strength="soft", raw_text="排队句2")
        rig_k.release_turn.set()
        await t_in_flight
        assert [e.item.seq for e in (await rig_k.drain_next()).entries] == [77, 78]

        rig_k.submit(
            79,
            uid="100000003",
            kind="receipt",
            strength="soft",
            raw_text="/签到",
            receipt=ReceiptContext(None, "测试插件", "test", "签到成功"),
        )
        assert rig_k.sched.is_awaiting_speaker(sid_c, "测试人格", "100000003") is False
        await rig_k.drain_next()

        # 失败回执用 2s 快捷落定窗，普通回执保持 8s；并验证失败判定、概率门、同命令重跑取消与异常防错锚
        from gsuid_core.message_history.link import EventLink
        from gsuid_core.ai_core.inbox.receipt import receipt_turn_superseded
        from gsuid_core.ai_core.command_aside.runner import (
            AsideSettings,
            apply_aside,
            comment_this_time,
            trigger_command_key,
            _is_failure_or_usage_receipt,
        )
        from gsuid_core.ai_core.command_aside.capture import SentPiece

        t_before_fail = rig_k.now
        rig_k.submit(
            80,
            uid="100000003",
            kind="receipt",
            strength="soft",
            raw_text="测试查询 错误参数A",
            receipt=ReceiptContext(
                None,
                "测试插件",
                "test.py",
                "未找到对象「错误参数A」，请参考示例",
                user_command="测试查询 错误参数A",
                command_args="错误参数A",
                command_seq=79,
                is_failure=True,
            ),
        )
        fail_turn = await rig_k.drain_next()
        assert rig_k.turn_times[-1] == pytest.approx(t_before_fail + 2.0)

        assert _is_failure_or_usage_receipt("未找到对象「错误参数A」，请参考示例") is True
        assert _is_failure_or_usage_receipt("✅ 添加成功! 可发送[列表]查看") is False
        assert _is_failure_or_usage_receipt("未能成功查询，请稍后重试") is True
        assert _is_failure_or_usage_receipt("参数错误，部分加载成功") is True
        assert _is_failure_or_usage_receipt("0个错误 ✅ 成功") is False
        assert _is_failure_or_usage_receipt("无异常，查询成功") is False
        assert _is_failure_or_usage_receipt("", failed=True) is True

        aside_cfg = AsideSettings(image_probability=0.2, text_probability=0.2, mixed_probability=0.2, allow_tools=False)
        aside_off = AsideSettings(image_probability=0.0, text_probability=0.0, mixed_probability=0.0, allow_tools=False)
        assert comment_this_time("text", aside_cfg, 0.99, is_failure=True) is True
        assert comment_this_time("text", aside_cfg, 0.99, is_failure=False) is False
        assert comment_this_time("text", aside_off, 0.0, is_failure=True) is False

        fail_rec = MessageRecord(
            role="assistant",
            content="未找到对象「错误参数A」",
            user_id="900000001",
            timestamp=t_before_fail,
            link=EventLink(seq=80, msg_id="m80"),
            metadata={"speech_channel": "command", "reply_to_user_id": "100000003"},
        )
        other_ok_rec = MessageRecord(
            role="assistant",
            content="[图片]",
            user_id="900000001",
            timestamp=t_before_fail + 1.0,
            link=EventLink(seq=81, msg_id="m81"),
            metadata={"speech_channel": "command", "reply_to_user_id": "100000002"},
        )
        unrelated_cmd_user = MessageRecord(
            role="user",
            content="签到",
            user_id="100000003",
            timestamp=t_before_fail + 1.2,
            link=EventLink(seq=82, msg_id="m82"),
            metadata={"command_hit": True},
        )
        unrelated_ok_rec = MessageRecord(
            role="assistant",
            content="签到成功",
            user_id="900000001",
            timestamp=t_before_fail + 1.3,
            link=EventLink(seq=83, msg_id="m83"),
            metadata={"speech_channel": "command", "reply_to_user_id": "100000003"},
        )
        ai_tool_rec = MessageRecord(
            role="assistant",
            content="[图片]",
            user_id="900000001",
            timestamp=t_before_fail + 1.8,
            link=EventLink(seq=84, msg_id="m84"),
            metadata={"speech_channel": "tool_delivery", "reply_to_user_id": "100000003"},
        )
        retry_cmd_user = MessageRecord(
            role="user",
            content="测试查询 正确参数B",
            user_id="100000003",
            timestamp=t_before_fail + 1.9,
            link=EventLink(seq=85, msg_id="m85"),
            metadata={"command_hit": True},
        )
        same_ok_rec = MessageRecord(
            role="assistant",
            content="[图片]",
            user_id="900000001",
            timestamp=t_before_fail + 2.0,
            link=EventLink(seq=86, msg_id="m86"),
            metadata={"speech_channel": "command", "reply_to_user_id": "100000003"},
        )
        # 无关成功命令、并发先发慢命令回执与 AI 代查 tool_delivery 均不误取消；仅同命令重跑成功才取消
        assert (
            receipt_turn_superseded(
                fail_turn, [fail_rec, other_ok_rec, unrelated_cmd_user, unrelated_ok_rec, ai_tool_rec]
            )
            is False
        )
        assert receipt_turn_superseded(fail_turn, [fail_rec, same_ok_rec]) is False
        assert receipt_turn_superseded(fail_turn, [fail_rec, retry_cmd_user, same_ok_rec]) is True

        # delivery.send_chat_result 出站前再次校验过时：返回 False、拦截发送且不标 answered
        from gsuid_core.ai_core.delivery import send_chat_result
        from gsuid_core.ai_core.inbox.turn import bind_turn, reset_turn

        sup_ev = fail_turn.primary.event
        with isolated_history(sup_ev) as hm_sup:
            hm_sup.add_message(
                sup_ev,
                role="user",
                content="测试查询 错误参数A",
                metadata={"msg_id": "sup_u1", "command_hit": True},
            )
            fail_m = hm_sup.add_message(
                sup_ev,
                role="assistant",
                content="未找到对象「错误参数A」",
                metadata={"speech_channel": "command", "reply_to_user_id": "100000003"},
            )
            hm_sup.add_message(
                sup_ev,
                role="user",
                content="测试查询 正确参数B",
                metadata={"msg_id": "sup_u2", "command_hit": True},
            )
            hm_sup.add_message(
                sup_ev,
                role="assistant",
                content="[图片]",
                metadata={"speech_channel": "command", "reply_to_user_id": "100000003"},
            )
            assert fail_m.link is not None
            fail_turn.primary.item.seq = fail_m.link.seq
            fail_turn.primary.receipt = ReceiptContext(
                None,
                "测试插件",
                "test.py",
                "未找到对象「错误参数A」",
                user_command="测试查询 错误参数A",
                command_args="错误参数A",
                command_seq=fail_m.link.seq - 1,
                is_failure=True,
            )
            sent_texts: list[object] = []

            bot_sup = Bot(rig_k.ws, sup_ev)

            async def _rec_send(message: object, **_kwargs: object) -> None:
                sent_texts.append(message)

            monkeypatch.setattr(bot_sup, "send", _rec_send)
            tok_sup = bind_turn(fail_turn)
            try:
                assert await send_chat_result(bot_sup, "过时的错误补评", ev=sup_ev) is False
            finally:
                reset_turn(tok_sup)
            assert sent_texts == [] and not fail_turn.answered

            # 命令抛未捕获异常且未出站时，apply_aside 不得错锚到历史旧回复
            crash_ev = Event(
                "OneBot", "900000001", "crash_m9", "group", "70009", "100000003", {}, 6, raw_text="测试崩溃"
            )
            hm_sup.add_message(
                crash_ev, role="user", content="测试崩溃", metadata={"msg_id": "crash_m9", "command_hit": True}
            )
            crashed_commented = await apply_aside(
                None,
                Bot(rig_k.ws, crash_ev),
                crash_ev,
                [SentPiece(kind="text", text="命令执行失败：RuntimeError: boom")],
                aside_cfg,
                None,
                "测试插件",
                0.0,
                "测试人格",
                failed=True,
            )
            assert crashed_commented is False

            # 多别名与 regex 触发器共用稳定 command_key；command_with_aside 异常仅记类型名不泄内部信息
            from gsuid_core.ai_core.command_aside.runner import command_with_aside as _cmd_aside
            from gsuid_core.ai_core.command_aside.capture import note_outbound as _note_ob

            sv_multi = SV("aside_multi_cmd", pm=6)

            async def _alias_target(bot_arg: Bot, ev_arg: Event) -> None:
                _ = ev_arg
                await bot_arg.send("处理成功")

            sv_multi.on_command(("别名查A", "别名查B"))(_alias_target)
            sv_multi.on_regex(r"^查询(?P<item>\S+)$")(_alias_target)
            try:
                trig_a = sv_multi.TL["command"]["别名查A"]
                trig_b = sv_multi.TL["command"]["别名查B"]
                trig_rx = sv_multi.TL["regex"][r"^查询(?P<item>\S+)$"]
                ckey_a = trigger_command_key(trig_a)
                assert ckey_a == trigger_command_key(trig_b)
                assert ckey_a == trigger_command_key(trig_rx)

                rx_u1 = hm_sup.add_message(
                    sup_ev,
                    role="user",
                    content="查询错误参数",
                    metadata={"msg_id": "rx_u1", "command_keys": [ckey_a]},
                )
                rx_f1 = hm_sup.add_message(
                    sup_ev,
                    role="assistant",
                    content="未找到对象",
                    metadata={"speech_channel": "command", "reply_to_user_id": "100000003", "command_key": ckey_a},
                )
                hm_sup.add_message(
                    sup_ev,
                    role="user",
                    content="别名查B 正确参数",
                    metadata={"msg_id": "rx_u2", "command_keys": [ckey_a]},
                )
                hm_sup.add_message(
                    sup_ev,
                    role="assistant",
                    content="[图片]",
                    metadata={"speech_channel": "command", "reply_to_user_id": "100000003", "command_key": ckey_a},
                )
                assert rx_u1.link is not None and rx_f1.link is not None
                rx_ev = Event(
                    "OneBot", "900000001", "rx_u1", "group", "70009", "100000003", {}, 6, raw_text="查询错误参数"
                )
                rx_ev.command = "错误参数"
                rx_turn = InboxTurn(
                    session_id=sup_ev.session_id,
                    persona_name="测试人格",
                    entries=(
                        PendingEntry(
                            WakeItem(rx_f1.link.seq, "100000003", "receipt", "soft", 1.0),
                            rx_ev,
                            receipt=ReceiptContext(
                                None,
                                "插件",
                                "p.py",
                                "未找到对象",
                                user_command="查询错误参数",
                                command_seq=rx_u1.link.seq,
                                is_failure=True,
                                command_key=ckey_a,
                            ),
                            persona_name="测试人格",
                        ),
                    ),
                    from_seq=rx_u1.link.seq - 1,
                    head_seq=rx_f1.link.seq,
                )
                assert receipt_turn_superseded(rx_turn, hm_sup.get_history(sup_ev)) is True

                leaked_pieces: list[str] = []

                async def _boom_coro() -> None:
                    _note_ob("前置提示")
                    raise ValueError("secret_internal_token_leak")

                async def _capture_settle(
                    _bot: Bot,
                    _ev: Event,
                    _trig: object,
                    pieces: list[SentPiece],
                    *,
                    failed: bool = False,
                    command_key: str = "",
                ) -> None:
                    del _bot, _ev, _trig, failed, command_key
                    leaked_pieces.extend(p.text for p in pieces if p.text)

                monkeypatch.setattr("gsuid_core.ai_core.command_aside.runner._settle", _capture_settle)
                with pytest.raises(ValueError):
                    await _cmd_aside(_boom_coro(), bot_sup, crash_ev, trig_a)
                assert leaked_pieces == ["前置提示", "命令执行失败：ValueError"]

                # _try_send_gated / _settle_history_and_output_gate / message_sender 过时取消联动（无副作用不落史）
                from pydantic_ai.messages import TextPart as _TextPart, ModelResponse

                import gsuid_core.ai_core.agent_run.loop as run_loop_mod
                import gsuid_core.ai_core.session_logger as sess_log_mod
                import gsuid_core.ai_core.agent_run.settle as run_settle_mod
                from tests._support import make_run_ctx, make_run_state
                from gsuid_core.ai_core.gs_agent import GsCoreAIAgent
                from gsuid_core.ai_core.agent_run.speech_policy import SENT_USER_IDS_KEY
                from gsuid_core.ai_core.buildin_tools.message_sender import send_message_by_ai

                monkeypatch.setattr(sess_log_mod, "AI_SESSION_LOGS_PATH", tmp_path)
                sup_agent = GsCoreAIAgent(
                    system_prompt="测试角色。",
                    persona_name="测试人格",
                    session_id=f"sup_{sup_ev.session_id}",
                    create_by="Chat",
                    dynamic_tools=False,
                )
                st_sup = make_run_state("测试查询 错误参数A", bot=bot_sup, ev=sup_ev)
                st_sup.outbound_stream = False
                fail_turn.superseded = False
                assert fail_turn.answered == set()
                tok_loop = bind_turn(fail_turn)
                try:
                    sent_gated = await run_loop_mod._try_send_gated(
                        sup_agent, st_sup, "应被取消的补评", at_user_id=None
                    )
                    assert sent_gated is False and fail_turn.superseded is True
                    assert st_sup.main_channel_sends == 0
                    assert not sup_agent._run_sent_texts and not sup_agent._run_sent_order
                    assert st_sup.context is not None and SENT_USER_IDS_KEY not in st_sup.context.extra

                    class _FakeRes:
                        output = "未发出应略过落史"

                        def new_messages(self) -> list[ModelResponse]:
                            return [ModelResponse(parts=[_TextPart(content="未发出应略过落史")])]

                    await run_settle_mod._settle_history_and_output_gate(sup_agent, st_sup, _FakeRes())
                    assert sup_agent.history == [] and st_sup.silence_reason == "receipt_superseded"
                    settled_txt = await run_settle_mod._finalize_settle_text(
                        sup_agent,
                        st_sup,
                        _FakeRes().output,
                        ring_host=run_settle_mod._SettleRingBridge(sup_agent),
                    )
                    assert settled_txt == ""

                    ctx_msg = make_run_ctx(ev=sup_ev, bot=bot_sup, extra=st_sup.run_extra)
                    abort_note = await send_message_by_ai(ctx_msg, user_id="100000003", text="过时工具直发")
                    assert "已取消" in abort_note and fail_turn.tool_delivered is False
                finally:
                    reset_turn(tok_loop)
                    sup_agent._session_logger.close()
            finally:
                SL.lst.pop("aside_multi_cmd", None)

        # 5) handle_event 真实入口：follow_up_window=0 下先 @Bot 再无 @ 续发仍合并
        e2e_t0 = time.time()
        rig_e2e = _InboxRig(start=e2e_t0, ws_id="e2e_ws", group_id="70019")
        rig_e2e.pause_sleep()
        stub_ai_cfg = _StubCfg(
            {
                "enable": True,
                "black_list": [],
                "white_list": [],
                "follow_up_window": 0,
                "follow_up_max_total": 300,
                "follow_up_max_replies": 2,
            }
        )
        monkeypatch.setattr(handler_mod, "ai_config", stub_ai_cfg)
        monkeypatch.setattr(handler_mod, "_schedule_user_group_write", lambda *_args: None)
        monkeypatch.setattr(hooks_mod, "should_fire", lambda _point: False)
        monkeypatch.setattr(ai_ctrl_mod, "is_scope_banned", lambda _sid: False)
        monkeypatch.setattr(startup_mod, "is_ai_core_ready", lambda: True)
        monkeypatch.setattr(persona_cfg_mod, "persona_config_manager", _StubPersonaMgr())
        monkeypatch.setattr(inbox_sched_mod, "_scheduler", rig_e2e.sched)

        async def _e2e(msg_id: str, content: list[Message], uid: str, nickname: str) -> None:
            await handler_mod.handle_event(
                rig_e2e.ws, _make_recv(msg_id, content, uid=uid, group_id="70019", nickname=nickname)
            )

        e2e_base = Event("OneBot", "900000001", "e2e_0", "group", "70019", "100000001", {}, 6)
        e2e_base.WS_BOT_ID = "e2e_ws"
        with isolated_history(e2e_base) as hm_e2e:
            await _e2e("e2e_1", [Message("at", "900000001"), Message("text", "帮我看看")], "100000001", "测试用户A")
            rig_e2e.now = e2e_t0 + 2.0
            await _e2e("e2e_2", [Message("text", "刚才报了个错")], "100000001", "测试用户A")
            rig_e2e.now = e2e_t0 + 2.5
            await _e2e("e2e_3", [Message("at", "100000009"), Message("text", "你先吃")], "100000001", "测试用户A")
            await _e2e("e2e_4", [Message("text", "路过打个招呼")], "100000002", "测试用户B")
            rig_e2e.release_sleep()
            await rig_e2e.drain_next()
            assert len(rig_e2e.batches) == 1
            assert [e.event.msg_id for e in rig_e2e.batches[0].entries] == ["e2e_1", "e2e_2"]
            assert rig_e2e.batches[0].primary.event.msg_id == "e2e_1"
            assert rig_e2e.ws.queue.empty() and rig_e2e.turn_times == [pytest.approx(e2e_t0 + 6.0)]

            # 群聊纯图/表情包不触发免唤醒续聊（仍记入 A 轨），但同批补图与显式 @Bot 照常生效
            from gsuid_core.ai_core.followup_window import note_hard_trigger

            stub_ai_cfg.config["follow_up_window"] = 60
            note_hard_trigger(e2e_base.session_id, "100000001", 60, 300)
            await _e2e("e2e_img_only", [Message("image", "https://example.invalid/meme.gif")], "100000001", "测试用户A")
            assert len(rig_e2e.batches) == 1 and rig_e2e.ws.queue.empty()
            assert hm_e2e.find_by_msg_id(e2e_base, "e2e_img_only") is not None
            rig_e2e.pause_sleep()
            await _e2e("e2e_ask", [Message("at", "900000001"), Message("text", "帮我看报错")], "100000001", "测试用户A")
            rig_e2e.now = e2e_t0 + 8.0
            await _e2e("e2e_shot", [Message("image", "https://example.invalid/shot.png")], "100000001", "测试用户A")
            rig_e2e.release_sleep()
            await rig_e2e.drain_next()
            assert [e.event.msg_id for e in rig_e2e.batches[1].entries] == ["e2e_ask", "e2e_shot"]

            # Meta 事件（戳一戳）写入控制台历史：system 角色、不占 A 轨序号，且默认 get_history 不透出
            seq_before = hm_e2e.head_seq(e2e_base)
            dialogue_before = len(hm_e2e.get_history(e2e_base))
            await _e2e(
                "",
                [Message("meta-poke", {"user_id": "100000002", "group_id": "70019", "target_id": "900000001"})],
                "100000002",
                "测试用户B",
            )
            assert len(hm_e2e.get_history(e2e_base)) == dialogue_before
            meta_rec = hm_e2e.get_history(e2e_base, include_system=True)[-1]
            assert meta_rec.role == "system" and meta_rec.link is None
            assert hm_e2e.head_seq(e2e_base) == seq_before
            from gsuid_core.message_history.segments import chat_message_from_record

            meta_payload = chat_message_from_record(meta_rec)
            assert meta_payload["is_system"] is True
            assert meta_payload["meta_event"]["event"] == "poke"
            assert meta_payload["meta_event"]["data"]["target_id"] == "900000001"
            assert "戳了戳" in str(meta_payload["content"])

            # 不在展示白名单里的 meta 不写会话历史（避免好友申请/频道事件等刷屏）
            count_before = len(hm_e2e.get_history(e2e_base, include_system=True))
            await _e2e(
                "",
                [Message("meta-group_msg_emoji_like", {"user_id": "100000002", "group_id": "70019"})],
                "100000002",
                "测试用户B",
            )
            assert len(hm_e2e.get_history(e2e_base, include_system=True)) == count_before

            # 全局黑名单用户的 meta 事件不得写入控制台历史
            from gsuid_core.utils.plugins_config.models import GsListStrConfig
            from gsuid_core.utils.plugins_config.gs_config import sp_config

            bl_cfg = sp_config.get_config("BlackList")
            assert isinstance(bl_cfg, GsListStrConfig)
            old_bl = list(bl_cfg.data)
            bl_cfg.data = [*old_bl, "100000099"]
            try:
                await _e2e(
                    "",
                    [Message("meta-poke", {"user_id": "100000099", "group_id": "70019", "target_id": "900000001"})],
                    "100000099",
                    "测试黑名单用户",
                )
            finally:
                bl_cfg.data = old_bl
            assert len(hm_e2e.get_history(e2e_base, include_system=True)) == count_before

            # 群成员撤回消息：写提示条并把被撤回的原消息标为已撤回
            recall_target = hm_e2e.add_message(
                e2e_base,
                "user",
                "这条会被撤回",
                user_name="测试用户B",
                metadata={"msg_id": "e2e_recall_target"},
            )
            await _e2e(
                "",
                [
                    Message(
                        "meta-group_recall",
                        {
                            "user_id": "100000002",
                            "group_id": "70019",
                            "operator_id": "100000002",
                            "message_id": "e2e_recall_target",
                        },
                    )
                ],
                "100000002",
                "测试用户B",
            )
            recall_meta = hm_e2e.get_history(e2e_base, include_system=True)[-1]
            assert recall_meta.role == "system" and "撤回了一条消息" in recall_meta.content
            assert "recalled" in recall_target.metadata and recall_target.metadata["recalled"] is True
            # 管理员撤回他人消息：提示里带操作者（机器人自己显示「你」）
            await _e2e(
                "",
                [
                    Message(
                        "meta-group_recall",
                        {
                            "user_id": "100000002",
                            "group_id": "70019",
                            "operator_id": "900000001",
                            "message_id": "e2e_recall_target",
                        },
                    )
                ],
                "100000002",
                "测试用户B",
            )
            admin_meta = hm_e2e.get_history(e2e_base, include_system=True)[-1]
            assert "被你撤回" in admin_meta.content

        # 6) 活跃大群速率门控
        busy_recs = [
            MessageRecord(
                role="user", content=f"消息{k}", user_id=f"10000010{k % 5}", user_name="群友", timestamp=1000.0 - k * 2
            )
            for k in range(12)
        ]
        assert group_is_too_busy_for_followup(busy_recs, speaker_uid="100000001", now=1000.0, busy_per_min=12) is True
        assert (
            group_is_too_busy_for_followup(busy_recs[:3], speaker_uid="100000001", now=1000.0, busy_per_min=12) is False
        )
        sched_push_rec = MessageRecord(
            role="assistant",
            content="定时播报",
            user_id="900000001",
            timestamp=900.0,
            metadata={"speech_channel": "scheduled_task", "reply_to_user_id": "100000001"},
        )
        assert (
            group_is_too_busy_for_followup(
                [sched_push_rec, *busy_recs[:5]], speaker_uid="100000001", now=1000.0, busy_per_min=12
            )
            is False
        )

    asyncio.run(scenario())


class _ReloadPluginHarness:
    """隔离构建与清理临时热重载插件的测试脚手架。"""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str) -> None:
        import gsuid_core.server as server_mod

        self.plugin_name = f"TestReloadPlugin{suffix}"
        self.meta_plugin_name = f"TestReloadMetaPlugin{suffix}"
        self.sv_name = f"TestReloadSV{suffix}"
        self.plugins_dir = tmp_path / "plugins"
        self.plugin_dir = self.plugins_dir / self.plugin_name
        self.sub_dir = self.plugin_dir / "main"
        self.sub_dir.mkdir(parents=True)
        (self.plugin_dir / "__init__.py").write_text("", encoding="utf-8")
        (self.plugin_dir / "__full__.py").write_text("", encoding="utf-8")
        self.init_file = self.sub_dir / "__init__.py"
        self.state_file = self.plugin_dir / "state.py"
        self.events_file = tmp_path / f"events_{suffix}.log"
        self.sync_gate = tmp_path / f"sync_gate_{suffix}"
        self.orphan_gate = tmp_path / f"orphan_gate_{suffix}"

        self.meta_dir = self.plugins_dir / self.meta_plugin_name
        self.meta_sub = self.meta_dir / "main"
        self.meta_api_dir = self.meta_dir / "api"
        self.meta_marker = self.meta_dir / "__meta_plugin__.py"
        self.meta_api_file = self.meta_api_dir / "__init__.py"
        self.meta_init_file = self.meta_sub / "__init__.py"
        self._extra_registered_admins: list[type] = []

        monkeypatch.setattr(server_mod, "PLUGIN_PATH", self.plugins_dir)
        monkeypatch.setattr(sys, "dont_write_bytecode", True)

    def _log_helper_lines(self) -> list[str]:
        return [
            f"_LOG = Path({str(self.events_file)!r})",
            "def _log(msg):",
            '    with _LOG.open("a", encoding="utf-8") as f: f.write(msg + "\\n")',
        ]

    def write_plugin(
        self,
        version: int,
        command: str,
        *,
        fail: bool = False,
        shutdown_delay: float = 0.01,
        sync_shutdown_gated: bool = False,
        multi_priority_gated: bool = False,
        slow_start: bool = False,
        with_hooks: bool = True,
        button_endpoint: str | None = None,
        extra_registrations: bool = False,
    ) -> None:
        self.state_file.write_text(f"VERSION = {version}\n", encoding="utf-8")
        if extra_registrations:
            import json as _json

            loc_dir = self.plugin_dir / "locales" / "zh-cn"
            loc_dir.mkdir(parents=True, exist_ok=True)
            loc_payload = {
                f"reload_probe.v{version}": f"版本{version}",
                "reload_probe.shared": f"共享v{version}",
            }
            (loc_dir / "reload_probe.json").write_text(
                _json.dumps(loc_payload, ensure_ascii=False),
                encoding="utf-8",
            )
        if fail:
            half_body = [
                "from pathlib import Path",
                "from gsuid_core.sv import SV",
                "from gsuid_core.server import on_core_shutdown",
                *self._log_helper_lines(),
                f"sv = SV({self.sv_name!r})",
                f"@sv.on_fullmatch({command + '半残'!r})",
                "async def _half_cmd(bot, ev): return None",
                "@on_core_shutdown",
                f'async def _half_stop(): _log("shutdown:{version}:half")',
            ]
            if button_endpoint is not None:
                half_body.extend(
                    [
                        "from gsuid_core.utils.plugins_config.button_action import register_config_button",
                        "async def _half_btn(report): return None",
                        f"register_config_button({button_endpoint!r}, _half_btn)",
                    ]
                )
            if extra_registrations:
                half_body.extend(
                    [
                        "from PIL import Image",
                        "from gsuid_core.status.plugin_status import register_status",
                        "from gsuid_core.utils.plugins_config.gs_config import StringConfig",
                        "from gsuid_core.utils.plugins_config.models import GsStrConfig",
                        f"StringConfig({f'{self.plugin_name}OwnedCfgV{version}'!r}, "
                        f"Path({str(self.plugin_dir / f'owned_v{version}.json')!r}), "
                        "{'k': GsStrConfig('键', '测', 'v')})",
                        "async def _half_st(): return 1",
                        f"register_status(Image.new('RGBA', (8, 8)), {f'展示状态v{version}'!r}, {{'项': _half_st}})",
                    ]
                )
            half_body.append('raise RuntimeError("reload_boom")')
            self.init_file.write_text("\n".join(half_body) + "\n", encoding="utf-8")
            return
        body = [
            "import time, asyncio",
            "from pathlib import Path",
            "from gsuid_core.sv import SV",
            "from gsuid_core.server import on_core_start, on_core_shutdown",
            *self._log_helper_lines(),
            f'_log("import:{version}")',
            f"sv = SV({self.sv_name!r})",
            f"@sv.on_fullmatch({command!r})",
            "async def _cmd(bot, ev): return None",
        ]
        if button_endpoint is not None:
            body.extend(
                [
                    "from gsuid_core.utils.plugins_config.button_action import register_config_button",
                    f"async def _btn_v{version}(report):",
                    f'    report.update(phase="success", progress=100, message="v{version}")',
                    f"register_config_button({button_endpoint!r}, _btn_v{version})",
                ]
            )
        if extra_registrations:
            body.extend(
                [
                    "from PIL import Image",
                    "from gsuid_core.status.plugin_status import register_status",
                    "from gsuid_core.utils.plugins_config.gs_config import StringConfig",
                    "from gsuid_core.utils.plugins_config.models import ButtonState, GsButtonConfig, GsStrConfig",
                    "from gsuid_core.ai_core.configs.provider_config_manager import provider_manager",
                    "from gsuid_core.ai_core.mcp.server import (",
                    "    register_mcp_token_verifier,",
                    "    register_mcp_event_enricher,",
                    "    register_mcp_export_filter,",
                    ")",
                    "from gsuid_core.ai_core.configs.attribution import register_attribution_resolver",
                    "from gsuid_core.ai_core.configs.task_kinds import AITaskKind, register_ai_task_kind",
                    "from gsuid_core.ai_core.planning.recurring import register_recurring_gate",
                    "from gsuid_core.ai_core.approval.center import (",
                    "    register_approval_category,",
                    "    set_full_access_resolver,",
                    ")",
                    "from gsuid_core.ai_core.agent_node.tool_packs import register_tool_pack",
                    "from gsuid_core.ai_core.kits.base import AgentKit",
                    "from gsuid_core.ai_core.kits.registry import register_agent_kit",
                    "from gsuid_core.ai_core.rag.embedding_registry import (",
                    "    EmbeddingProviderEntry,",
                    "    register_embedding_provider,",
                    ")",
                    "provider_manager('openai').get_config('reload_probe_core_cfg')",
                    f"StringConfig({f'{self.plugin_name}OwnedCfgV{version}'!r}, "
                    f"Path({str(self.plugin_dir / f'owned_v{version}.json')!r}), "
                    "{'k': GsStrConfig('键', '测', 'v'), "
                    + (
                        "'act': GsButtonConfig('动作', '测', ButtonState(), "
                        f"endpoint={button_endpoint!r}, label='执行')"
                        if button_endpoint is not None
                        else ""
                    )
                    + "})",
                    f"async def _st_v{version}(): return {version}",
                    f"register_status(Image.new('RGBA', (8, 8)), {f'展示状态v{version}'!r}, {{'项': _st_v{version}}})",
                    f"async def _mcp_ver_v{version}(tok):",
                    f"    return {{'user_id': 'u{version}'}} if tok == 't{version}' else None",
                    f"def _mcp_enr_v{version}(ev): del ev",
                    f"def _mcp_flt_v{version}(name, cat, tb): return True",
                    f"register_mcp_token_verifier(_mcp_ver_v{version})",
                    f"register_mcp_event_enricher(_mcp_enr_v{version})",
                    f"register_mcp_export_filter(_mcp_flt_v{version})",
                    f"def _attr_v{version}(req): return None",
                    f"register_attribution_resolver(_attr_v{version})",
                    f"register_ai_task_kind(AITaskKind('reload_tk_v{version}', '测任务', '测', 'plugin', 'low'))",
                    f"register_recurring_gate('reload_prof_v{version}', lambda: True)",
                    f"async def _appr_v{version}(req, approved, note): return 'ok'",
                    f"register_approval_category('reload_cat_v{version}', _appr_v{version})",
                    "set_full_access_resolver(lambda uid, ev: None)",
                    f"register_tool_pack('reload_pack_v{version}', ['dummy_tool'])",
                    "class _ProbeKit(AgentKit):",
                    "    def register(self): pass",
                    "    def unregister(self): pass",
                    f"register_agent_kit(_ProbeKit(kit_id='reload_kit_v{version}', slot='mood', display_name='测'))",
                    "register_embedding_provider(EmbeddingProviderEntry(",
                    f"    name='reload_emb_v{version}', factory=lambda: object(), kind='remote', display_name='测'",
                    "))",
                ]
            )
        if with_hooks:
            if slow_start:
                body.extend(
                    [
                        "@on_core_start",
                        "async def _start():",
                        f'    _log("start:{version}:begin")',
                        "    try:",
                        "        await asyncio.sleep(5)",
                        "    except asyncio.CancelledError:",
                        f'        _log("start:{version}:cancelled")',
                        "        raise",
                    ]
                )
            elif sync_shutdown_gated:
                body.extend(
                    [
                        f"_GATE = Path({str(self.sync_gate)!r})",
                        "@on_core_start",
                        f'async def _start(): _log("start:{version}:sync")',
                        "@on_core_shutdown",
                        "def _stop_sync():",
                        f'    _log("shutdown:{version}:sync:begin")',
                        "    deadline = time.monotonic() + 5.0",
                        "    while not _GATE.exists() and time.monotonic() < deadline:",
                        "        time.sleep(0.01)",
                        f'    _log("shutdown:{version}:sync:done")',
                    ]
                )
            elif multi_priority_gated:
                body.extend(
                    [
                        f"_GATE = Path({str(self.orphan_gate)!r})",
                        "@on_core_start",
                        f'async def _start(): _log("start:{version}:mp")',
                        "@on_core_shutdown(priority=0)",
                        "async def _stop_p0():",
                        f'    _log("shutdown:{version}:p0:begin")',
                        "    try:",
                        "        await asyncio.sleep(5.0)",
                        "    finally:",
                        "        deadline = time.monotonic() + 5.0",
                        "        while not _GATE.exists() and time.monotonic() < deadline:",
                        "            await asyncio.sleep(0.01)",
                        f'        _log("shutdown:{version}:p0:finally_done")',
                        "@on_core_shutdown(priority=1)",
                        "async def _stop_p1():",
                        f'    _log("shutdown:{version}:p1:begin")',
                        "    await asyncio.sleep(5.0)",
                    ]
                )
            else:
                body.extend(
                    [
                        "@on_core_start",
                        "async def _start():",
                        f"    from {self.plugin_name} import state",
                        f'    _log(f"start:{version}:state={{state.VERSION}}")',
                        "@on_core_shutdown",
                        "async def _stop():",
                        f"    from {self.plugin_name} import state",
                        f'    _log(f"shutdown:{version}:state={{state.VERSION}}:begin")',
                        f"    await asyncio.sleep({shutdown_delay})",
                        f'    _log(f"shutdown:{version}:state={{state.VERSION}}:done")',
                    ]
                )
        self.init_file.write_text("\n".join(body) + "\n", encoding="utf-8")

    def write_meta_plugin(self, version: int, *, is_meta: bool = True) -> None:
        self.meta_sub.mkdir(parents=True, exist_ok=True)
        self.meta_api_dir.mkdir(parents=True, exist_ok=True)
        (self.meta_dir / "__init__.py").write_text("", encoding="utf-8")
        (self.meta_dir / "__full__.py").write_text("", encoding="utf-8")
        if is_meta:
            self.meta_marker.write_text("", encoding="utf-8")
        elif self.meta_marker.exists():
            self.meta_marker.unlink()
        self.meta_api_file.write_text(f"API_VERSION = {version}\n", encoding="utf-8")
        meta_body = [
            "from pathlib import Path",
            "from gsuid_core import meta_plugins",
            "from gsuid_core.server import on_core_shutdown",
            *self._log_helper_lines(),
            f'_log("meta_import:{version}")',
            "@on_core_shutdown",
            "async def _meta_stop():",
            f"    from {self.meta_plugin_name}.api import API_VERSION",
            f"    req = meta_plugins.require({self.meta_plugin_name!r})",
            f'    _log(f"meta_shutdown:{version}:api={{API_VERSION}}:req={{req.API_VERSION}}")',
        ]
        self.meta_init_file.write_text("\n".join(meta_body) + "\n", encoding="utf-8")

    async def await_start(self) -> None:
        from gsuid_core.utils.plugins_update import reload_plugin as reload_mod

        state = reload_mod._get_loop_state(asyncio.get_running_loop())
        await state.start_tasks[self.plugin_name]

    async def reload_and_await_start(
        self,
        version: int,
        command: str,
        *,
        shutdown_delay: float = 0.01,
        sync_shutdown_gated: bool = False,
        multi_priority_gated: bool = False,
        with_hooks: bool = True,
        button_endpoint: str | None = None,
        extra_registrations: bool = False,
    ) -> str:
        from gsuid_core.utils.plugins_update import reload_plugin as reload_mod

        self.write_plugin(
            version,
            command,
            shutdown_delay=shutdown_delay,
            sync_shutdown_gated=sync_shutdown_gated,
            multi_priority_gated=multi_priority_gated,
            with_hooks=with_hooks,
            button_endpoint=button_endpoint,
            extra_registrations=extra_registrations,
        )
        res = await reload_mod.reload_plugin_async(self.plugin_name)
        assert res.startswith("✨"), res
        if with_hooks:
            await self.await_start()
        return res

    def read_events(self) -> list[str]:
        if not self.events_file.exists():
            return []
        return self.events_file.read_text(encoding="utf-8").splitlines()

    async def wait_for_event(self, marker: str) -> None:
        for _ in range(200):
            if marker in self.read_events():
                return
            await asyncio.sleep(0.005)
        raise AssertionError(f"Timed out waiting for event {marker!r}; got {self.read_events()}")

    def matches_command(self, cmd: str) -> bool:
        ev = _make_event(cmd, pm=6)
        idx = get_trigger_index()
        return any(
            (owner := idx.owner_of(trig)) is not None and owner.name == self.sv_name and trig.check_command(ev)
            for trig in idx.candidates(ev)
        )

    async def cleanup(self) -> None:
        import gsuid_core.server as server_mod
        from gsuid_core import meta_plugins
        from gsuid_core.sv import config_plugins
        from gsuid_core.config import plugin_config_store
        from gsuid_core.utils.plugins_update import reload_plugin as reload_mod
        from gsuid_core.webconsole.mount_app import site

        self.sync_gate.write_text("release", encoding="utf-8")
        self.orphan_gate.write_text("release", encoding="utf-8")
        state = reload_mod._get_loop_state(asyncio.get_running_loop())
        if state.active_reload_tasks:
            await asyncio.gather(*list(state.active_reload_tasks), return_exceptions=True)
        if state.orphaned_shutdown_tasks:
            await asyncio.gather(*list(state.orphaned_shutdown_tasks), return_exceptions=True)
        for pname in (self.plugin_name, self.meta_plugin_name):
            for task_map in (state.start_tasks, state.shutdown_tasks):
                pending_task = task_map.pop(pname, None)
                if pending_task is not None and not pending_task.done():
                    pending_task.cancel()
                    await asyncio.gather(pending_task, return_exceptions=True)
            state.pending_shutdown_hooks.pop(pname, None)
            meta_plugins.unregister_meta_plugin(pname)
            SL.plugins.pop(pname, None)
            config_plugins.pop(pname, None)
            plugin_config_store._dirty.discard(pname)
            server_mod._import_memory_mb.pop(pname, None)
            site.unregister_plugin_admins(pname, lambda obj, p=pname: reload_mod._belongs_to_plugin(obj.__module__, p))
            reload_mod._clean_plugin_global_state(pname)
            for mod_key in [k for k in sys.modules if reload_mod._belongs_to_plugin(k, pname)]:
                sys.modules.pop(mod_key, None)
            for cache_key in [k for k in list(server_mod._module_cache) if pname in k]:
                server_mod._module_cache.pop(cache_key, None)
            for hook_set in (server_mod.core_start_def, server_mod.core_start_before_def, server_mod.core_shutdown_def):
                stale = {
                    h for h in hook_set if reload_mod._belongs_to_plugin(reload_mod._resolve_func_module(h.func), pname)
                }
                hook_set -= stale
        for admin_cls in self._extra_registered_admins:
            site._registered.pop(admin_cls, None)
        sv_obj = SL.lst.pop(self.sv_name, None)
        if sv_obj is not None:
            SL.detail_lst.pop(sv_obj.plugins, None)
        for added in (str(self.plugins_dir), str(self.plugin_dir), str(self.meta_dir)):
            server_mod._added_paths.discard(added)
            while added in sys.path:
                sys.path.remove(added)
        reset_trigger_index()


def test_reload_plugin_lifecycle_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证热重载基本生命周期：旧模块存活期跑 shutdown、清理管理模型、半导入回滚与 Meta 插件。"""
    from gsuid_core import meta_plugins
    from gsuid_core.utils.plugins_update import reload_plugin as reload_mod
    from gsuid_core.webconsole.mount_app import GsAdminModel, site

    harness = _ReloadPluginHarness(tmp_path, monkeypatch, "Lifecycle")

    class _DummyAdmin(GsAdminModel):
        pass

    class _DummyRegisteredAdmin(GsAdminModel):
        pass

    _DummyRegisteredAdmin.__module__ = f"plugins.{harness.plugin_name}.models"
    harness._extra_registered_admins.append(_DummyRegisteredAdmin)

    class _DummyExternalSingleFileAdmin(GsAdminModel):
        pass

    _DummyExternalSingleFileAdmin.__module__ = "external_pkg.shared_admin"

    async def scenario() -> None:
        from fastapi.routing import APIRoute

        from gsuid_core.i18n import (
            t as i18n_t,
            register_plugin_locales,
            unregister_plugin_locales,
        )
        from gsuid_core.web_app import app as web_app
        from gsuid_core.ai_core.mcp import server as mcp_srv
        from gsuid_core.ai_core.rag import embedding_registry as emb_reg
        from gsuid_core.ai_core.kits import registry as kits_reg
        from gsuid_core.ai_core.configs import (
            ai_config as ai_cfg_mod,
            task_kinds as tk_mod,
            attribution as attr_mod,
        )
        from gsuid_core.ai_core.approval import center as appr_mod
        from gsuid_core.ai_core.planning import recurring as rec_mod
        from gsuid_core.ai_core.agent_node import tool_packs as tp_mod
        from gsuid_core.status.plugin_status import plugins_status
        from gsuid_core.utils.plugins_config import button_action
        from gsuid_core.utils.plugins_config.models import ButtonState, GsButtonConfig
        from gsuid_core.runtime_bridge.caller_resolve import module_belongs_to_plugin
        from gsuid_core.utils.plugins_config.gs_config import StringConfig, all_config_list
        from gsuid_core.ai_core.configs.provider_config_manager import provider_manager

        oai_mgr = provider_manager("openai")
        monkeypatch.setattr(oai_mgr, "_base_path", tmp_path / "oai_probe")
        core_probe_cfg_key = "ConfigSetManagerOpenAI_reload_probe_core_cfg"

        base_mcp_verifiers = len(mcp_srv._mcp_token_verifiers)
        base_mcp_verifier_owners = len(mcp_srv._mcp_verifier_owners)
        base_mcp_enrichers = len(mcp_srv._mcp_event_enrichers)
        base_mcp_filters = len(mcp_srv._mcp_export_filters)
        prev_attr_resolver = attr_mod.get_attribution_resolver()
        prev_full_access_resolver = appr_mod._FULL_ACCESS_RESOLVER

        # 回归：同名插件不得误匹配内核模块或删除内核内置审批领域；绑定方法注销不留孤儿归属
        assert module_belongs_to_plugin("gsuid_core.ai_core.approval.center", "approval") is False
        assert module_belongs_to_plugin("gsuid_core.runtime_bridge.supervisor_catalog", "supervisor_catalog") is False
        appr_mod.register_builtin_categories()
        assert appr_mod.unregister_approval_of_plugin("approval") == 0
        assert appr_mod.unregister_approval_of_plugin("center") == 0
        assert "tool_call" in appr_mod._CATEGORIES and "agent_request" in appr_mod._CATEGORIES

        class _BoundMcpVerifier:
            async def verify(self, tok: str) -> dict[str, object] | None:
                del tok
                return None

        bv = _BoundMcpVerifier()
        mcp_srv.register_mcp_token_verifier(bv.verify)
        assert len(mcp_srv._mcp_verifier_owners) == base_mcp_verifier_owners + 1
        mcp_srv.unregister_mcp_token_verifier(bv.verify)
        assert len(mcp_srv._mcp_token_verifiers) == base_mcp_verifiers
        assert len(mcp_srv._mcp_verifier_owners) == base_mcp_verifier_owners

        # 回归：register_plugin_locales(..., reload=True) 对插件名大小写不敏感
        case_loc_dir = tmp_path / "case_locales"
        (case_loc_dir / "zh-cn").mkdir(parents=True, exist_ok=True)
        (case_loc_dir / "zh-cn" / "c.json").write_text('{"case_probe.k1": "甲"}', encoding="utf-8")
        register_plugin_locales("ReloadCasePlg", case_loc_dir, reload=True)
        assert i18n_t("case_probe.k1", lang="zh-CN") == "甲"
        (case_loc_dir / "zh-cn" / "c.json").write_text('{"case_probe.k2": "乙"}', encoding="utf-8")
        register_plugin_locales("reloadcaseplg", case_loc_dir, reload=True)
        assert i18n_t("case_probe.k1", lang="zh-CN") == "case_probe.k1"
        assert i18n_t("case_probe.k2", lang="zh-CN") == "乙"
        unregister_plugin_locales("RELOADCASEPLG")
        assert i18n_t("case_probe.k2", lang="zh-CN") == "case_probe.k2"

        btn_endpoint = "/api/test_reload_lifecycle/action"
        other_btn_endpoint = "/api/test_reload_lifecycle/other_action"
        other_plugin_name = f"{harness.plugin_name}Other"
        btn_cfg_name = f"{harness.plugin_name}BtnCfg"
        StringConfig(
            btn_cfg_name,
            tmp_path / f"{btn_cfg_name}.json",
            {
                "other": GsButtonConfig("其他", "测试", ButtonState(), endpoint=other_btn_endpoint, label="执行"),
            },
        )

        def _button_routes(ep: str = btn_endpoint) -> list[APIRoute]:
            return [r for r in web_app.router.routes if isinstance(r, APIRoute) and r.path == ep]

        def _route_indices(ep: str) -> list[int]:
            return [i for i, r in enumerate(web_app.router.routes) if isinstance(r, APIRoute) and r.path == ep]

        async def _wait_button_idle(ep: str) -> None:
            task = button_action.running_task(ep)
            if task is not None:
                await task

        async def _conflict_handler(report: button_action.ButtonReport) -> None:
            del report

        async def _shared_other_handler(report: button_action.ButtonReport) -> None:
            del report
            await asyncio.sleep(5)

        _shared_other_handler.__module__ = f"plugins.{harness.plugin_name}.shared"

        catchall_path = "/api/test_reload_lifecycle/{rest:path}"
        before_catchall = len(web_app.router.routes)
        catchall_routes: list[object] = []

        try:
            await harness.reload_and_await_start(
                1,
                "测重指令一",
                button_endpoint=btn_endpoint,
                extra_registrations=True,
            )
            assert harness.read_events() == ["import:1", "start:1:state=1"]
            assert harness.matches_command("测重指令一") is True
            assert len(_button_routes()) == 2
            assert i18n_t("reload_probe.v1", lang="zh-CN") == "版本1"
            assert i18n_t("reload_probe.shared", lang="zh-CN") == "共享v1"
            assert f"{harness.plugin_name}OwnedCfgV1" in all_config_list
            assert core_probe_cfg_key in all_config_list and all_config_list[core_probe_cfg_key].plugin_name is None
            assert "展示状态v1" in plugins_status
            assert len(mcp_srv._mcp_token_verifiers) == base_mcp_verifiers + 1
            assert len(mcp_srv._mcp_event_enrichers) == base_mcp_enrichers + 1
            assert len(mcp_srv._mcp_export_filters) == base_mcp_filters + 1
            assert attr_mod.get_attribution_resolver() is not None
            assert tk_mod.get_ai_task_kind("reload_tk_v1") is not None
            assert "reload_prof_v1" in rec_mod._RECURRING_GATES
            assert "reload_cat_v1" in appr_mod._CATEGORIES
            assert appr_mod._FULL_ACCESS_RESOLVER is not None
            assert "reload_pack_v1" in tp_mod.list_static_packs()
            assert kits_reg.get_kit("reload_kit_v1") is not None
            assert emb_reg.get_external_provider("reload_emb_v1") is not None
            assert "reload_emb_v1" in ai_cfg_mod.ai_config.get_config("embedding_provider").options
            res_v1 = await button_action.start_button(btn_endpoint)
            assert res_v1["status"] == 0
            await _wait_button_idle(btn_endpoint)
            read_v1 = await button_action.read_button(btn_endpoint)
            assert "data" in read_v1 and read_v1["data"]["message"] == "v1"
            with pytest.raises(ValueError, match="按钮回调地址已注册"):
                button_action.register_config_button(btn_endpoint, _conflict_handler)

            # 在按钮路由后挂载 catch-all 路由，并注册显式归属另一插件但复用本插件模块回调的按钮
            before_catchall = len(web_app.router.routes)

            @web_app.get(catchall_path)
            async def _dummy_catchall(rest: str) -> dict[str, str]:
                return {"rest": rest}

            catchall_routes = list(web_app.router.routes[before_catchall:])
            button_action.register_config_button(
                other_btn_endpoint,
                _shared_other_handler,
                plugin_name=other_plugin_name,
            )
            other_start = await button_action.start_button(other_btn_endpoint)
            assert other_start["status"] == 0
            other_task = button_action.running_task(other_btn_endpoint)
            assert other_task is not None

            site.plugins_page[harness.plugin_name] = [_DummyAdmin]
            site.plugins_page[f"{harness.plugin_name}.py"] = [_DummyExternalSingleFileAdmin]
            site.register_admin(_DummyRegisteredAdmin, _ADD=True)
            harness.write_plugin(
                2,
                "测重指令二",
                shutdown_delay=0.03,
                button_endpoint=btn_endpoint,
                extra_registrations=True,
            )
            # 回归：_prepare_reload 预检不得提前污染运行中的全局 locales 词典
            prep_v2 = reload_mod._prepare_reload(harness.plugin_name)
            assert not isinstance(prep_v2, str)
            assert i18n_t("reload_probe.v1", lang="zh-CN") == "版本1"
            assert i18n_t("reload_probe.v2", lang="zh-CN") == "reload_probe.v2"
            assert (await reload_mod.reload_plugin_async(harness.plugin_name)).startswith("✨")
            assert harness.plugin_name not in site.plugins_page
            assert f"{harness.plugin_name}.py" not in site.plugins_page
            assert _DummyRegisteredAdmin not in site._registered
            assert len(_button_routes()) == 2
            catchall_indices = _route_indices(catchall_path)
            assert catchall_indices and max(_route_indices(btn_endpoint)) < catchall_indices[0]
            # 验证 v1 状态/配置/i18n/MCP/AI 扩展全部清旧换新，无累积残留
            assert i18n_t("reload_probe.v1", lang="zh-CN") == "reload_probe.v1"
            assert i18n_t("reload_probe.v2", lang="zh-CN") == "版本2"
            assert i18n_t("reload_probe.shared", lang="zh-CN") == "共享v2"
            assert f"{harness.plugin_name}OwnedCfgV1" not in all_config_list
            assert f"{harness.plugin_name}OwnedCfgV2" in all_config_list
            assert core_probe_cfg_key in all_config_list
            assert "展示状态v1" not in plugins_status and "展示状态v2" in plugins_status
            assert len(mcp_srv._mcp_token_verifiers) == base_mcp_verifiers + 1
            assert len(mcp_srv._mcp_event_enrichers) == base_mcp_enrichers + 1
            assert len(mcp_srv._mcp_export_filters) == base_mcp_filters + 1
            assert (
                tk_mod.get_ai_task_kind("reload_tk_v1") is None and tk_mod.get_ai_task_kind("reload_tk_v2") is not None
            )
            assert tk_mod.get_ai_task_kind("chat") is not None
            assert "reload_prof_v1" not in rec_mod._RECURRING_GATES and "reload_prof_v2" in rec_mod._RECURRING_GATES
            assert "reload_cat_v1" not in appr_mod._CATEGORIES and "reload_cat_v2" in appr_mod._CATEGORIES
            assert "reload_pack_v1" not in tp_mod.list_static_packs() and "reload_pack_v2" in tp_mod.list_static_packs()
            assert tp_mod.TASK_BASICS_PACK in tp_mod.list_static_packs()
            assert kits_reg.get_kit("reload_kit_v1") is None and kits_reg.get_kit("reload_kit_v2") is not None
            assert emb_reg.get_external_provider("reload_emb_v1") is None
            assert emb_reg.get_external_provider("reload_emb_v2") is not None
            emb_opts_v2 = ai_cfg_mod.ai_config.get_config("embedding_provider").options
            assert "reload_emb_v1" not in emb_opts_v2 and "reload_emb_v2" in emb_opts_v2
            res_v2 = await button_action.start_button(btn_endpoint)
            assert res_v2["status"] == 0
            await _wait_button_idle(btn_endpoint)
            read_v2 = await button_action.read_button(btn_endpoint)
            assert "data" in read_v2 and read_v2["data"]["message"] == "v2"
            # 重载本插件不得误删显式归属其他插件的按钮与其在途任务
            assert len(_button_routes(other_btn_endpoint)) == 2
            assert button_action.running_task(other_btn_endpoint) is other_task
            assert button_action.unregister_config_buttons_of_plugin(other_plugin_name) == 1
            await asyncio.sleep(0)
            assert other_task.cancelled()
            assert _button_routes(other_btn_endpoint) == []
            assert (await button_action.start_button(other_btn_endpoint))["status"] == 1
            await harness.await_start()
            assert harness.read_events() == [
                "import:1",
                "start:1:state=1",
                "shutdown:1:state=1:begin",
                "shutdown:1:state=1:done",
                "import:2",
                "start:2:state=2",
            ]
            assert harness.matches_command("测重指令一") is False and harness.matches_command("测重指令二") is True

            before_fail = len(harness.read_events())
            harness.write_plugin(
                3,
                "测重指令三",
                fail=True,
                button_endpoint=btn_endpoint,
                extra_registrations=True,
            )
            assert (await reload_mod.reload_plugin_async(harness.plugin_name)).startswith("❌")
            assert harness.matches_command("测重指令二") is False and harness.matches_command("测重指令三半残") is False
            assert (await button_action.start_button(btn_endpoint))["status"] == 1
            assert _button_routes() == []
            assert i18n_t("reload_probe.v2", lang="zh-CN") == "reload_probe.v2"
            assert i18n_t("reload_probe.shared", lang="zh-CN") == "reload_probe.shared"
            assert f"{harness.plugin_name}OwnedCfgV2" not in all_config_list
            assert f"{harness.plugin_name}OwnedCfgV3" not in all_config_list
            assert "展示状态v2" not in plugins_status and "展示状态v3" not in plugins_status
            assert len(mcp_srv._mcp_token_verifiers) == base_mcp_verifiers
            assert len(mcp_srv._mcp_event_enrichers) == base_mcp_enrichers
            assert len(mcp_srv._mcp_export_filters) == base_mcp_filters
            assert attr_mod.get_attribution_resolver() is None
            assert tk_mod.get_ai_task_kind("reload_tk_v2") is None
            assert "reload_prof_v2" not in rec_mod._RECURRING_GATES
            assert "reload_cat_v2" not in appr_mod._CATEGORIES
            assert appr_mod._FULL_ACCESS_RESOLVER is None
            assert "reload_pack_v2" not in tp_mod.list_static_packs()
            assert kits_reg.get_kit("reload_kit_v2") is None
            assert emb_reg.get_external_provider("reload_emb_v2") is None
            assert "reload_emb_v2" not in ai_cfg_mod.ai_config.get_config("embedding_provider").options
            assert harness.read_events()[before_fail:] == ["shutdown:2:state=2:begin", "shutdown:2:state=2:done"]

            before_meta = len(harness.read_events())
            harness.write_meta_plugin(1, is_meta=True)
            assert (await reload_mod.reload_plugin_async(harness.meta_plugin_name)).startswith("✨")
            assert meta_plugins.provides_of(harness.meta_plugin_name) == harness.meta_plugin_name
            assert meta_plugins.require(harness.meta_plugin_name).API_VERSION == 1

            harness.write_meta_plugin(2, is_meta=True)
            assert (await reload_mod.reload_plugin_async(harness.meta_plugin_name)).startswith("✨")
            assert meta_plugins.require(harness.meta_plugin_name).API_VERSION == 2

            harness.write_meta_plugin(3, is_meta=False)
            assert (await reload_mod.reload_plugin_async(harness.meta_plugin_name)).startswith("✨")
            assert meta_plugins.provides_of(harness.meta_plugin_name) is None
            assert f"{harness.meta_plugin_name}.api" not in sys.modules
            assert harness.read_events()[before_meta:] == [
                "meta_import:1",
                "meta_shutdown:1:api=1:req=1",
                "meta_import:2",
                "meta_shutdown:2:api=2:req=2",
                "meta_import:3",
            ]

            # 验证子帮助挂载到父插件、同名不覆写、前缀覆写、缓存失效与清理还原
            from io import BytesIO

            from PIL import Image

            from gsuid_core import data_store
            from gsuid_core.help import utils as help_utils, draw_new_plugin_help as new_help
            from gsuid_core.help.model import PluginHelp

            parent_name = "TestHelpParent"
            child_name = "TestHelpChild"
            help_dir = tmp_path / "help_cache"
            help_dir.mkdir(exist_ok=True)
            saved_overview = list(help_utils.plugins_help["插件帮助一览"]["data"])
            saved_subs = dict(help_utils.sub_helps)
            saved_new_cache = dict(new_help.cache)
            icon_img = Image.new("RGBA", (64, 64), (100, 140, 220, 255))
            parent_help: dict[str, PluginHelp] = {
                "主功能": {
                    "desc": "父插件主分类",
                    "data": [
                        {
                            "name": "查询",
                            "desc": "查询说明",
                            "eg": "查询",
                            "highlight": 6,
                            "need_ck": False,
                            "need_sk": False,
                            "need_admin": False,
                        }
                    ],
                }
            }
            child_help: dict[str, PluginHelp] = {
                "主功能": {
                    "desc": "不应覆盖父分类",
                    "data": [],
                },
                "子插件扩展": {
                    "desc": "子分类说明",
                    "data": [
                        {
                            "name": "子命令",
                            "desc": "子命令说明",
                            "eg": "子命令",
                            "highlight": 6,
                            "need_ck": False,
                            "need_sk": False,
                            "need_admin": False,
                        }
                    ],
                },
            }
            orig_get_res_path = data_store.get_res_path

            def _fake_res_path(_path: str | list[str] | Path | None = None) -> Path:
                return help_dir if _path == "help" else orig_get_res_path(_path)

            monkeypatch.setattr(data_store, "get_res_path", _fake_res_path)
            monkeypatch.setattr(new_help, "get_res_path", _fake_res_path)
            try:
                base_bytes = await new_help.get_new_help(
                    plugin_name=parent_name,
                    plugin_info={"v1.0": ""},
                    plugin_icon=icon_img,
                    plugin_help=parent_help,
                    plugin_prefix="tp",
                    enable_cache=True,
                )
                assert isinstance(base_bytes, bytes)
                with Image.open(BytesIO(base_bytes)) as base_im:
                    base_h = base_im.height
                assert new_help.cache[parent_name] == 1
                assert (help_dir / f"{parent_name}_6.jpg").is_file()

                with pytest.raises(ValueError):
                    help_utils.register_help(child_name, "ch帮助", icon_img, parent=child_name, sub_help=child_help)

                help_utils.register_help(
                    child_name,
                    "ch帮助",
                    icon_img,
                    parent=parent_name,
                    sub_help=child_help,
                    prefix="ch",
                )
                assert parent_name not in new_help.cache
                assert not (help_dir / f"{parent_name}_6.jpg").exists()

                merged, prefix_map = help_utils.merge_sub_help(parent_name, parent_help)
                assert "子插件扩展" not in parent_help
                assert merged["主功能"]["desc"] == "父插件主分类"
                assert "子插件扩展" in merged and prefix_map == {"子插件扩展": "ch"}

                merged_bytes = await new_help.get_new_help(
                    plugin_name=parent_name,
                    plugin_info={"v1.0": ""},
                    plugin_icon=icon_img,
                    plugin_help=parent_help,
                    plugin_prefix="tp",
                    enable_cache=True,
                )
                assert isinstance(merged_bytes, bytes)
                with Image.open(BytesIO(merged_bytes)) as merged_im:
                    assert merged_im.height > base_h

                assert help_utils.unregister_sub_help(child_name, parent=parent_name) == [parent_name]
                assert parent_name not in help_utils.sub_helps
                assert parent_name not in new_help.cache

                help_utils.register_help(
                    child_name,
                    "ch帮助",
                    icon_img,
                    parent=parent_name,
                    sub_help=child_help,
                    prefix="ch",
                )
                help_utils.clean_plugin_help(child_name)
                assert parent_name not in help_utils.sub_helps
                assert parent_name not in new_help.cache
                assert all(item["name"] != child_name for item in help_utils.plugins_help["插件帮助一览"]["data"])
                restored_bytes = await new_help.get_new_help(
                    plugin_name=parent_name,
                    plugin_info={"v1.0": ""},
                    plugin_icon=icon_img,
                    plugin_help=parent_help,
                    plugin_prefix="tp",
                    enable_cache=True,
                )
                assert isinstance(restored_bytes, bytes)
                with Image.open(BytesIO(restored_bytes)) as restored_im:
                    assert restored_im.height == base_h
            finally:
                help_utils.plugins_help["插件帮助一览"]["data"][:] = saved_overview
                help_utils.sub_helps.clear()
                help_utils.sub_helps.update(saved_subs)
                new_help.cache.clear()
                new_help.cache.update(saved_new_cache)
        finally:
            button_action.unregister_config_buttons_of_plugin(other_plugin_name)
            if catchall_routes:
                stale_ca = {id(r) for r in catchall_routes}
                web_app.router.routes[:] = [r for r in web_app.router.routes if id(r) not in stale_ca]
            all_config_list.pop(btn_cfg_name, None)
            all_config_list.pop(core_probe_cfg_key, None)
            oai_mgr._cache.pop("reload_probe_core_cfg", None)
            await harness.cleanup()
            if prev_attr_resolver is not None:
                attr_mod.register_attribution_resolver(prev_attr_resolver)
            if prev_full_access_resolver is not None:
                appr_mod.set_full_access_resolver(prev_full_access_resolver)

    asyncio.run(scenario())


def test_reload_plugin_concurrency_cancellation_and_timeouts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证热重载并发串行、取消隔离、同步兼容队列与超时预算。"""
    from gsuid_core.utils.plugins_update import reload_plugin as reload_mod

    harness = _ReloadPluginHarness(tmp_path, monkeypatch, "Concurrency")

    async def scenario() -> None:
        state = reload_mod._get_loop_state(asyncio.get_running_loop())
        try:
            await harness.reload_and_await_start(1, "并发指令一", shutdown_delay=0.04)
            before_step1 = len(harness.read_events())
            harness.write_plugin(2, "并发指令二", shutdown_delay=0.04)
            t1 = asyncio.create_task(reload_mod.reload_plugin_async(harness.plugin_name))
            await harness.wait_for_event("shutdown:1:state=1:begin")
            t2 = asyncio.create_task(reload_mod.reload_plugin_async(harness.plugin_name))
            r1, r2 = await asyncio.gather(t1, t2)
            assert r1.startswith("✨") and r2.startswith("✨")
            await harness.await_start()
            assert harness.read_events()[before_step1:] == [
                "shutdown:1:state=1:begin",
                "shutdown:1:state=1:done",
                "import:2",
                "import:2",
                "start:2:state=2",
            ]
            assert harness.matches_command("并发指令二") is True

            before_step2 = len(harness.read_events())
            harness.write_plugin(3, "并发指令三")
            assert reload_mod.reload_plugin(harness.plugin_name).startswith("✨")
            await harness.wait_for_event("shutdown:2:state=3:begin")
            harness.write_plugin(4, "并发指令四")
            assert reload_mod.reload_plugin(harness.plugin_name).startswith("✨")
            await harness.await_start()
            step2_events = harness.read_events()[before_step2:]
            assert "shutdown:2:state=3:done" in step2_events
            assert step2_events.index("shutdown:2:state=3:done") < step2_events.index("start:4:state=4")
            assert not any(ev.startswith("shutdown:3:") for ev in step2_events)

            before_step3 = len(harness.read_events())
            harness.write_plugin(5, "并发指令五", slow_start=True)
            assert (await reload_mod.reload_plugin_async(harness.plugin_name)).startswith("✨")
            await harness.wait_for_event("start:5:begin")
            await harness.reload_and_await_start(6, "并发指令六", with_hooks=False)
            assert harness.read_events()[before_step3:] == [
                "shutdown:4:state=4:begin",
                "shutdown:4:state=4:done",
                "import:5",
                "start:5:begin",
                "start:5:cancelled",
                "import:6",
            ]

            await harness.reload_and_await_start(7, "并发指令七", shutdown_delay=0.04)
            before_step4 = len(harness.read_events())
            harness.write_plugin(8, "并发指令八", shutdown_delay=0.04)
            t_cancel = asyncio.create_task(reload_mod.reload_plugin_async(harness.plugin_name))
            await harness.wait_for_event("shutdown:7:state=7:begin")
            t_cancel.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t_cancel
            await harness.wait_for_event("import:8")
            await harness.await_start()
            step4_events = harness.read_events()[before_step4:]
            assert "shutdown:7:state=7:done" in step4_events and "start:8:state=8" in step4_events
            assert harness.matches_command("并发指令八") is True

            await harness.reload_and_await_start(9, "并发指令九", sync_shutdown_gated=True)
            before_step5 = len(harness.read_events())
            with monkeypatch.context() as mp:
                mp.setattr(reload_mod, "_RELOAD_SHUTDOWN_TIMEOUT", 0.06)
                t0 = time.monotonic()
                await harness.reload_and_await_start(10, "并发指令十", with_hooks=False)
                elapsed = time.monotonic() - t0
            assert elapsed < 1.5 and harness.matches_command("并发指令十") is True
            harness.sync_gate.write_text("go", encoding="utf-8")
            await harness.wait_for_event("shutdown:9:sync:done")
            assert "shutdown:9:sync:begin" in harness.read_events()[before_step5:]

            await harness.reload_and_await_start(11, "并发指令十一", multi_priority_gated=True)
            before_step6 = len(harness.read_events())
            with monkeypatch.context() as mp:
                mp.setattr(reload_mod, "_RELOAD_SHUTDOWN_TIMEOUT", 0.06)
                harness.write_plugin(12, "并发指令十二", shutdown_delay=0.04)
                t0 = time.monotonic()
                res12 = await reload_mod.reload_plugin_async(harness.plugin_name)
                elapsed_mp = time.monotonic() - t0
            assert res12.startswith("✨") and elapsed_mp < 1.5 and len(state.orphaned_shutdown_tasks) == 1
            await harness.await_start()
            harness.orphan_gate.write_text("go", encoding="utf-8")
            await harness.wait_for_event("shutdown:11:p0:finally_done")
            await asyncio.gather(*list(state.orphaned_shutdown_tasks), return_exceptions=True)
            await asyncio.sleep(0)
            assert not state.orphaned_shutdown_tasks
            step6_events = harness.read_events()[before_step6:]
            assert "shutdown:11:p0:begin" in step6_events and "shutdown:11:p1:begin" not in step6_events

            before_step7 = len(harness.read_events())
            harness.write_plugin(13, "并发指令十三")
            t13 = asyncio.create_task(reload_mod.reload_plugin_async(harness.plugin_name))
            await asyncio.sleep(0)
            assert reload_mod.reload_plugin(harness.plugin_name).startswith("❌")
            await harness.wait_for_event("shutdown:12:state=12:begin")
            assert reload_mod.reload_plugin(harness.plugin_name).startswith("❌")
            assert (await t13).startswith("✨")
            await harness.await_start()
            assert harness.read_events()[before_step7:] == [
                "shutdown:12:state=12:begin",
                "shutdown:12:state=12:done",
                "import:13",
                "start:13:state=13",
            ]
        finally:
            await harness.cleanup()

    asyncio.run(scenario())


def test_extract_update_failure_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """update_from_git_async / git_update 重载失败检测与 uv 延后补装登记行为。"""
    from typing import TypeVar
    from collections.abc import Callable, Coroutine

    from gsuid_core.utils.plugins_update import _plugins as plugins_mod

    _T = TypeVar("_T")

    def _async_const(value: _T) -> Callable[..., Coroutine[None, None, _T]]:
        async def _fn(*_args: object, **_kwargs: object) -> _T:
            return value

        return _fn

    # 1) 提取侧：准确识别各类失败行，含 ❌ 的正常提交记录不误判
    git_err = [
        "❌ 更新插件 DemoPlugin 失败",
        "📋 原因：本地代码与远程代码存在合并冲突",
        "💡 解决：使用「强制更新」覆盖本地修改",
    ]
    reload_err = f"{plugins_mod.AUTO_RELOAD_FAIL_PREFIX}[DemoPlugin] 重载失败: boom"
    failure_cases: list[tuple[list[str] | str, str | None]] = [
        (["✅本次插件 DemoPlugin , 更新内容如下：", "❌ 移除废弃指令"], None),
        (["✅本次插件 DemoPlugin , 更新内容如下：", reload_err], reload_err),
        (git_err, "\n".join(git_err)),
        (["更新失败, 不存在该插件!"], "更新失败, 不存在该插件!"),
        ([], "插件更新失败"),
        ("请后跟有效的插件名称！", "请后跟有效的插件名称！"),
    ]
    for logs, expected in failure_cases:
        assert plugins_mod.extract_update_failure(logs) == expected

    # 2) 生产侧：pull 成功后重载失败必须在更新日志末尾追加失败行
    repo_dir = tmp_path / "DemoPlugin"
    repo_dir.mkdir()
    monkeypatch.setattr(plugins_mod, "is_reload", True)
    monkeypatch.setattr(plugins_mod, "git_is_valid_repo", _async_const(True))
    monkeypatch.setattr(plugins_mod, "git_fetch", _async_const((True, "")))
    monkeypatch.setattr(plugins_mod, "git_get_current_branch", _async_const("main"))
    monkeypatch.setattr(plugins_mod, "git_diff_commits", _async_const(["❌ 清理旧配置项"]))
    monkeypatch.setattr(plugins_mod, "git_pull", _async_const((True, "Updated")))

    async def scenario() -> None:
        monkeypatch.setattr(plugins_mod, "reload_plugin_async", _async_const("❌ 重载失败: boom"))
        fail_logs = await plugins_mod.update_from_git_async(0, repo_dir)
        assert fail_logs[-1] == reload_err
        assert plugins_mod.extract_update_failure(fail_logs) == reload_err

        monkeypatch.setattr(plugins_mod, "reload_plugin_async", _async_const("✨ 已重载插件 DemoPlugin!"))
        ok_logs = await plugins_mod.update_from_git_async(0, repo_dir)
        assert "❌ 清理旧配置项" in ok_logs
        assert plugins_mod.extract_update_failure(ok_logs) is None

    asyncio.run(scenario())

    # 3) 装依赖：uv 撞文件锁登记到重启补装；成功退出不误判；非 uv 不登记
    marked: list[str] = []
    monkeypatch.setattr(plugins_mod, "mark_pending_dep_sync", marked.append)
    monkeypatch.setattr(plugins_mod, "check_start_tool", lambda: "uv")
    locked = plugins_mod.InstallResult(2, "", "error: failed to remove file `_rust.pyd`: 拒绝访问。 (os error 5)")
    assert plugins_mod.is_locked_install_failure(locked) is True
    assert "重启" in plugins_mod.handle_install_result(locked)
    assert marked == ["locked files"]
    # 成功退出即使 stderr 有告警也不能登记；os error 50 不能被 os error 5 的子串误伤
    assert plugins_mod.is_locked_install_failure(plugins_mod.InstallResult(0, "", "warn (os error 5)")) is False
    assert plugins_mod.is_locked_install_failure(plugins_mod.InstallResult(2, "", "x (os error 50)")) is False
    assert plugins_mod.is_locked_install_failure(plugins_mod.InstallResult(2, "", "x (os error 32)")) is True
    network = plugins_mod.InstallResult(1, "", "error: Failed to fetch")
    assert plugins_mod.is_locked_install_failure(network) is False
    assert plugins_mod.handle_install_result(network) == "更新失败, 错误码1"
    assert plugins_mod.handle_install_result(plugins_mod.InstallResult(0, "", "")) == "新增/更新依赖成功!"
    monkeypatch.setattr(plugins_mod, "check_start_tool", lambda: "poetry")
    assert plugins_mod.handle_install_result(locked) == "更新失败, 错误码2"
    assert marked == ["locked files"]

    # 4) core 本体更新：uv 只登记待补装依赖、不再运行中 sync；无新提交不登记；非 uv 保持旧的运行中安装
    fake_plugins_core = tmp_path / "PluginsCoreRepo"
    fake_plugins_core.mkdir()
    core_marked: list[str] = []
    installed: list[str] = []
    monkeypatch.setattr(plugins_mod, "CORE_PATH", fake_plugins_core)
    monkeypatch.setattr(plugins_mod, "is_install_dep", True)
    monkeypatch.setattr(plugins_mod, "mark_pending_dep_sync", core_marked.append)
    monkeypatch.setattr(plugins_mod, "check_start_tool", lambda: "uv")
    monkeypatch.setattr(
        plugins_mod,
        "run_install",
        lambda _path=None: (installed.append("run"), plugins_mod.InstallResult(0, "", ""))[1],
    )
    monkeypatch.setattr(plugins_mod, "git_reset_hard", _async_const((True, "")))
    monkeypatch.setattr(plugins_mod, "git_clean_xdf", _async_const((True, "")))
    monkeypatch.setattr(plugins_mod.plugin_registry, "refresh_one", _async_const(None))
    monkeypatch.setattr(plugins_mod, "git_diff_commits", _async_const(["feat: 新依赖"]))

    async def core_scenario() -> None:
        logs = await plugins_mod.update_from_git_async(0)
        assert core_marked == ["core update"] and installed == []
        assert any("重启" in line for line in logs)

        core_marked.clear()
        monkeypatch.setattr(plugins_mod, "git_diff_commits", _async_const([]))
        logs = await plugins_mod.update_from_git_async(0)
        assert core_marked == [] and installed == []
        assert any("本次无更新内容" in line for line in logs)

        logs = await plugins_mod.update_from_git_async(1)
        assert core_marked == ["core update"] and installed == []
        assert any("重启" in line for line in logs)

        core_marked.clear()
        monkeypatch.setattr(plugins_mod, "check_start_tool", lambda: "poetry")
        monkeypatch.setattr(plugins_mod, "git_diff_commits", _async_const(["feat: 新依赖"]))
        logs = await plugins_mod.update_from_git_async(0)
        assert core_marked == [] and installed == ["run"]
        assert any("新增/更新依赖成功" in line for line in logs)

    asyncio.run(core_scenario())

    # 5) git_update WebConsole 路径：仅 core + uv + AutoInstallDep 且有新提交/强制更新/回退时登记
    import gsuid_core.utils.plugins_update.git_update as git_update_mod

    fake_core = tmp_path / "CoreRepo"
    fake_plugin = tmp_path / "OtherPlugin"
    (fake_core / ".git").mkdir(parents=True)
    (fake_plugin / ".git").mkdir(parents=True)

    @dataclass(frozen=True)
    class _CfgBool:
        data: bool

    class _FakeDepCfg:
        def __init__(self, enabled: bool) -> None:
            self.enabled = enabled

        def get_config(self, _key: str) -> _CfgBool:
            return _CfgBool(self.enabled)

    gu_marked: list[str] = []
    commit_seq: list[str] = ["aaaaaaa1", "aaaaaaa1", "aaaaaaa1", "aaaaaaa1", "bbbbbbb2"]

    def _make_commit(h: str) -> git_update_mod.CommitInfo:
        return {
            "hash": h,
            "short_hash": h[:7],
            "author": "tester",
            "date": "2026-12-07",
            "message": "chore: test",
        }

    async def _next_commit(_repo: Path) -> git_update_mod.CommitInfo:
        return _make_commit(commit_seq.pop(0))

    monkeypatch.setattr(git_update_mod, "CORE_PATH", fake_core)
    monkeypatch.setattr(git_update_mod, "mark_pending_dep_sync", gu_marked.append)
    monkeypatch.setattr(git_update_mod, "check_start_tool", lambda: "uv")
    monkeypatch.setattr(git_update_mod, "core_plugins_config", _FakeDepCfg(True))
    monkeypatch.setattr(git_update_mod, "git_fetch", _async_const((True, "")))
    monkeypatch.setattr(git_update_mod, "git_pull", _async_const((True, "")))
    monkeypatch.setattr(git_update_mod, "git_reset_hard", _async_const((True, "")))
    monkeypatch.setattr(git_update_mod, "git_get_current_branch", _async_const("main"))
    monkeypatch.setattr(git_update_mod, "run_git", _async_const((0, "commit", "")))
    monkeypatch.setattr(git_update_mod, "get_current_commit", _next_commit)
    monkeypatch.setattr(git_update_mod.plugin_registry, "refresh_one", _async_const(None))

    async def git_update_scenario() -> None:
        ok, _ = await git_update_mod.update(fake_plugin)
        assert ok is True and gu_marked == []

        ok, msg_same = await git_update_mod.update(fake_core)
        assert ok is True and gu_marked == [] and "重启" not in msg_same

        ok, msg_new = await git_update_mod.update(fake_core)
        assert ok is True and gu_marked == ["core update"] and "重启" in msg_new

        gu_marked.clear()
        commit_seq.append("bbbbbbb2")
        ok, msg_force = await git_update_mod.force_update(fake_core)
        assert ok is True and gu_marked == ["core update"] and "重启" in msg_force

        gu_marked.clear()
        ok, msg_checkout = await git_update_mod.checkout_commit(fake_core, "1234567")
        assert ok is True and gu_marked == ["core update"] and "重启" in msg_checkout

        gu_marked.clear()
        monkeypatch.setattr(git_update_mod, "check_start_tool", lambda: "poetry")
        commit_seq.append("bbbbbbb2")
        ok, msg_poetry = await git_update_mod.force_update(fake_core)
        assert ok is True and gu_marked == [] and "重启" not in msg_poetry

        monkeypatch.setattr(git_update_mod, "check_start_tool", lambda: "uv")
        monkeypatch.setattr(git_update_mod, "core_plugins_config", _FakeDepCfg(False))
        commit_seq.append("bbbbbbb2")
        ok, msg_disabled = await git_update_mod.force_update(fake_core)
        assert ok is True and gu_marked == [] and "重启" not in msg_disabled

    asyncio.run(git_update_scenario())


def test_peer_bot_zero_regex_lifecycle_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """WP2+P1: 手动名单/!uid 豁免、masters 免疫、纯限频二人乒乓冷却、window_router 双窗确认与 24h TTL。"""
    from gsuid_core.config import core_config
    from gsuid_core.ai_core import peer_bot as pb
    from gsuid_core.ai_core.memory.observer import is_external_bot_speaker
    from gsuid_core.ai_core.configs.ai_config import memory_config as memory_runtime_config

    pb.reset_peer_bot_state()
    gid = "200000001"
    master_uid = "100000000"
    bot_uid = "100000099"
    human_uid = "100000002"
    manual_ext_uid = "100000088"

    orig_get_cfg = core_config.get_config
    orig_ext = memory_runtime_config.get_config("external_bot_ids").data
    try:
        monkeypatch.setattr(core_config, "get_config", lambda k: [master_uid] if k == "masters" else orig_get_cfg(k))
        monkeypatch.setattr(memory_runtime_config.get_config("external_bot_ids"), "data", [manual_ext_uid])

        t0 = time.time()
        # 1. 手动名单生效 + masters 绝对免疫
        assert is_external_bot_speaker(manual_ext_uid, gid) is True
        pb.record_window_router_suspected(f"group:{gid}", [master_uid], now=t0)
        assert pb.peer_bot_status(master_uid, gid, now=t0) == "none"

        # 2. P1 防线：二人连续乒乓 >= 3 轮仅触发 5 分钟非 @ 冷却，绝不把真人标记为 suspected/confirmed
        ping_uid = "100000077"
        ts = t0
        for _ in range(pb.DYADIC_PINGPONG_LIMIT):
            pb.note_self_reply(gid, now=ts)
            pb.observe_group_message(gid, ping_uid, now=ts + 5.0)
            ts += 10.0
        assert pb.is_dyadic_soft_cooled(gid, ping_uid, now=ts + 1.0) is True
        assert pb.peer_bot_status(ping_uid, gid, now=ts + 1.0) == "none"
        # 冷却到期后无第三人发言再发消息，绝不得无限续期锁死
        t_after = ts + pb.DYADIC_COOLDOWN_S + 5.0
        pb.observe_group_message(gid, ping_uid, now=t_after)
        assert pb.is_dyadic_soft_cooled(gid, ping_uid, now=t_after) is False

        # 2b. 显式 @Bot 轮次不计入乒乓；安静群慢节奏（超过单拍窗口）真人对话不误伤
        at_uid = "100000078"
        ts_at = t_after + 60.0
        for _ in range(pb.DYADIC_PINGPONG_LIMIT):
            pb.note_self_reply(gid, now=ts_at)
            pb.observe_group_message(gid, at_uid, explicit_at=True, now=ts_at + 4.0)
            ts_at += 10.0
        pb.note_self_reply(gid, now=ts_at)
        pb.observe_group_message(gid, at_uid, explicit_at=False, now=ts_at + 4.0)
        assert pb.is_dyadic_soft_cooled(gid, at_uid, now=ts_at + 5.0) is False

        slow_uid = "100000079"
        ts_slow = ts_at + 60.0
        for _ in range(pb.DYADIC_PINGPONG_LIMIT + 1):
            pb.note_self_reply(gid, now=ts_slow)
            pb.observe_group_message(gid, slow_uid, now=ts_slow + pb.DYADIC_WINDOW_S + 15.0)
            ts_slow += pb.DYADIC_WINDOW_S + 25.0
        assert pb.is_dyadic_soft_cooled(gid, slow_uid, now=ts_slow + 1.0) is False

        # 3. window_router 单窗仅标 suspected（可被正常互动立刻洗白），同窗 10 分钟内重复不升格
        pb.record_window_router_suspected(f"group:{gid}", [human_uid], now=t0)
        assert pb.peer_bot_status(human_uid, gid, now=t0) == "suspected"
        assert is_external_bot_speaker(human_uid, gid) is False
        pb.record_agent_engaged(gid, human_uid, now=t0 + 5.0)
        assert pb.peer_bot_status(human_uid, gid, now=t0 + 5.0) == "none"

        # 4. 需 2 个独立窗口（间隔 >= 10m）才自动升格 confirmed；支持 !uid 豁免与 24h 内存 TTL
        pb.record_window_router_suspected(f"group:{gid}", [bot_uid], now=t0)
        pb.record_window_router_suspected(f"group:{gid}", [bot_uid], now=t0 + 60.0)
        assert pb.peer_bot_status(bot_uid, gid, now=t0 + 60.0) == "suspected"

        t_conf = t0 + pb.CONFIRM_MIN_GAP_S + 5.0
        pb.record_window_router_suspected(f"group:{gid}", [bot_uid], now=t_conf)
        assert pb.peer_bot_status(bot_uid, gid, now=t_conf) == "confirmed"

        monkeypatch.setattr(memory_runtime_config.get_config("external_bot_ids"), "data", [f"!{bot_uid}"])
        assert pb.peer_bot_status(bot_uid, gid, now=t_conf + 1.0) == "none"
        monkeypatch.setattr(memory_runtime_config.get_config("external_bot_ids"), "data", [])
        assert pb.peer_bot_status(bot_uid, gid, now=t_conf + pb.BOT_MEM_TTL_S - 10.0) == "confirmed"
        assert pb.peer_bot_status(bot_uid, gid, now=t_conf + pb.BOT_MEM_TTL_S + 10.0) == "none"
    finally:
        monkeypatch.setattr(memory_runtime_config.get_config("external_bot_ids"), "data", orig_ext)
        pb.reset_peer_bot_state()
