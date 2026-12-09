"""Greenieboard board renders are coalesced per board.

Landings arrive continuously on a multi-server install, and every one of them used to start a
render pass of its own: passes stacked without bound, re-drew boards whose content had not
changed, and repeated the global board once per server pass. These pins drive the real landing
handler and count the ``PersistentReport.render`` calls a burst produces — one pass in flight per
board, at most one absorbed re-run, and a minimum interval between two passes of the same board.
"""
from __future__ import annotations

import asyncio
import logging
from collections import namedtuple
from types import SimpleNamespace

import pytest

import plugins.greenieboard.listener as listener_module
from core import Channel
from plugins.greenieboard.listener import GreenieBoardEventListener

#: one landing mark as DCS sends it; only the shape the handler reads is filled in
LANDING = {"eventName": "S_EVENT_LANDING_QUALITY_MARK",
           "initiator": {"name": "Pilot-1", "coalition": 2},
           "comment": "<grade>C</grade><details>--</details><wire>3</wire>"}

Draw = namedtuple("Draw", "embed_name server_name state")


class FakeClock:
    """The listener's clock and sleep seam: no wall time is spent and none is measured."""

    def __init__(self, start: float = 0.0):
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


class FakeReport:
    """Stands in for ``PersistentReport``: records each render instead of drawing a figure."""

    #: every pass that reached a render, whether it then waits, fails or finishes
    entries: list[Draw] = []
    #: the passes that finished a render
    renders: list[Draw] = []
    world: dict = {}
    hold: asyncio.Event | None = None
    failures: int = 0

    def __init__(self, bot, plugin_name, report, embed_name, server=None, channel_id=None):
        self.embed_name = embed_name
        self.server = server
        self.channel_id = channel_id

    async def render(self, **kwargs) -> None:
        draw = Draw(self.embed_name, getattr(self.server, "name", None),
                    FakeReport.world.get("version"))
        FakeReport.entries.append(draw)
        if FakeReport.hold is not None:
            await FakeReport.hold.wait()
        if FakeReport.failures:
            FakeReport.failures -= 1
            raise RuntimeError("the figure blew up")
        FakeReport.renders.append(draw)


class FakeServer:
    def __init__(self, name: str):
        self.name = name
        self.channels = {Channel.STATUS: 4711}
        self.instance = SimpleNamespace(name=name)

    def get_player(self, **kwargs):
        return SimpleNamespace(name=kwargs.get("name"))


class FakeBot:
    def __init__(self, servers):
        self.servers = {server.name: server for server in servers}

    def check_channel(self, channel_id) -> None:
        return None


class FakePlugin:
    def __init__(self, bot, global_config: dict, server_configs: dict):
        self.bot = bot
        self.global_config = global_config
        self.server_configs = server_configs

    def get_config(self, server=None, *, plugin_name=None, use_cache=True) -> dict:
        if server is None:
            return self.global_config
        return self.server_configs[server.name]


LOGGER = "test.greenieboard.coalescing"


@pytest.fixture(autouse=True)
def clean_recorder():
    FakeReport.entries = []
    FakeReport.renders = []
    FakeReport.world = {"version": 0}
    FakeReport.hold = None
    FakeReport.failures = 0
    yield


@pytest.fixture(autouse=True)
def fake_report(monkeypatch):
    """Every ``PersistentReport`` the listener builds is the recorder."""
    monkeypatch.setattr(listener_module, "PersistentReport", FakeReport)


def build(server_configs: dict, global_config: dict | None = None):
    listener = object.__new__(GreenieBoardEventListener)
    bot = FakeBot([FakeServer(name) for name in server_configs])
    listener.bot = bot
    listener.plugin_name = "greenieboard"
    listener.plugin = FakePlugin(bot, global_config or {}, server_configs)
    listener.log = logging.getLogger(LOGGER)
    listener._now = FakeClock()
    listener._sleep = listener._now.sleep
    listener._passes = {}

    async def no_event(*args, **kwargs):
        return None

    listener.process_sc_event = no_event
    listener.send_chat_message = no_event
    return listener, listener._now, bot.servers


def boards(records, server_name=None):
    """Every record of one board: a server board for a name, the global board for ``None``."""
    return [draw for draw in records if draw.server_name == server_name]


async def landing(listener, server) -> None:
    await GreenieBoardEventListener.onMissionEvent.callback(listener, server, dict(LANDING))


async def settle(turns: int = 40) -> None:
    for _ in range(turns):
        await asyncio.sleep(0)


# ---------------------------------------------------------------- coalescing

@pytest.mark.asyncio
async def test_ten_landings_during_one_running_pass_render_twice():
    listener, clock, servers = build({"A": {"persistent_board": True, "persistent_channel": 100}})
    server = servers["A"]
    held = FakeReport.hold = asyncio.Event()
    await landing(listener, server)
    await settle()
    assert len(boards(FakeReport.entries, "A")) == 1, "the first pass draws while the burst arrives"

    for _ in range(9):
        await landing(listener, server)
    await settle()
    assert len(boards(FakeReport.entries, "A")) == 1, "the burst does not start passes of its own"

    FakeReport.hold = None
    held.set()
    await settle()
    assert len(boards(FakeReport.renders, "A")) == 2, "exactly one absorbed re-run, not ten"
    assert clock.sleeps == [listener_module.MIN_PASS_INTERVAL], clock.sleeps


@pytest.mark.asyncio
async def test_a_trigger_after_the_interval_renders_again():
    listener, clock, servers = build({"A": {"persistent_board": True, "persistent_channel": 100}})
    server = servers["A"]
    await landing(listener, server)
    await settle()
    assert len(boards(FakeReport.renders, "A")) == 1

    clock.now += 6.0
    await landing(listener, server)
    await settle()
    assert len(boards(FakeReport.renders, "A")) == 2
    assert clock.sleeps == [], "the interval had already passed: nothing waits"


@pytest.mark.asyncio
async def test_a_trigger_inside_the_interval_runs_once_after_it_and_draws_the_newer_state():
    listener, clock, servers = build({"A": {"persistent_board": True, "persistent_channel": 100}})
    server = servers["A"]
    await landing(listener, server)
    await settle()
    assert len(boards(FakeReport.renders, "A")) == 1

    clock.now = 2.0
    FakeReport.world["version"] = 7
    await landing(listener, server)
    assert len(boards(FakeReport.renders, "A")) == 1, "no pass inside the interval"
    await settle()
    assert len(boards(FakeReport.renders, "A")) == 2, "exactly one when the interval ends"
    assert clock.sleeps == [listener_module.MIN_PASS_INTERVAL - 2.0], clock.sleeps
    assert boards(FakeReport.renders, "A")[-1].state == 7, "the re-run carries the newer state"


@pytest.mark.asyncio
async def test_three_servers_one_landing_each_render_one_global_board():
    configs = {name: {"persistent_board": True, "persistent_channel": 100} for name in ("A", "B", "C")}
    listener, clock, servers = build(
        configs, {"persistent_board": True, "persistent_channel": 999})
    for name in ("A", "B", "C"):
        await landing(listener, servers[name])
    await settle()

    named = [draw for draw in FakeReport.renders if draw.server_name is not None]
    assert len(named) == 3, named
    assert {draw.server_name for draw in named} == {"A", "B", "C"}
    assert len(boards(FakeReport.renders, None)) == 1, "one global board per burst, not one per server"


# ---------------------------------------------------------------- failure and gating

@pytest.mark.asyncio
async def test_a_pass_that_raises_clears_the_marker_and_is_logged(caplog):
    listener, clock, servers = build({"A": {"persistent_board": True, "persistent_channel": 100}})
    server = servers["A"]
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    real = listener.update_greenieboard
    calls = []

    async def flaky(server):
        calls.append(server.name)
        if len(calls) == 1:
            raise RuntimeError("the board blew up")
        await real(server)

    listener.update_greenieboard = flaky
    await landing(listener, server)
    await settle()
    assert len(calls) == 1, calls
    assert "the board blew up" in caplog.text, "a failed pass is logged, not swallowed"
    assert listener._passes[server.name].task is None, "a failed pass must not wedge the board"

    clock.now += 6.0
    await landing(listener, server)
    await settle()
    assert len(calls) == 2, "a later trigger still runs a pass"
    assert len(boards(FakeReport.renders, "A")) == 1


@pytest.mark.asyncio
async def test_a_figure_that_raises_is_logged_and_the_next_pass_still_draws(caplog):
    listener, clock, servers = build({"A": {"persistent_board": True, "persistent_channel": 100}})
    server = servers["A"]
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    FakeReport.failures = 1
    await landing(listener, server)
    await settle()
    assert boards(FakeReport.renders, "A") == []
    assert "the figure blew up" in caplog.text

    clock.now += 6.0
    await landing(listener, server)
    await settle()
    assert len(boards(FakeReport.renders, "A")) == 1


@pytest.mark.asyncio
async def test_persistent_board_false_renders_and_schedules_nothing():
    listener, clock, servers = build(
        {"A": {"persistent_board": False, "persistent_channel": 100}}, {})
    server = servers["A"]
    entered = []
    real = listener.update_greenieboard

    async def counting(server):
        entered.append(server.name)
        await real(server)

    listener.update_greenieboard = counting
    await landing(listener, server)
    await GreenieBoardEventListener.registerDCSServer.callback(listener, server, {})
    await settle()
    assert FakeReport.renders == []
    assert entered == [], "no pass is even scheduled"
    assert listener._passes == {}


@pytest.mark.asyncio
async def test_the_global_board_is_still_refreshed_when_a_server_board_is_off():
    listener, clock, servers = build(
        {"A": {"persistent_board": False, "persistent_channel": 100}},
        {"persistent_board": True, "persistent_channel": 999})
    await landing(listener, servers["A"])
    await settle()
    assert boards(FakeReport.renders, "A") == [], "the server board is off"
    assert len(boards(FakeReport.renders, None)) == 1, "the global board is not"
