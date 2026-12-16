"""The dashboard repaints when the frame CHANGED, not once per tick.

``Live(screen=True)`` used to redraw its renderable on its own timer, once per ``refresh`` second,
and the header clock printed the seconds, so every one of those frames was a different screen: the
whole alternate screen was rewritten once a second whether anything moved or not. The loop now owns
the repaint: ``auto_refresh=False`` on the ``Live``, and ``live.update()`` is called only when the
frame signature differs from the one the last repaint left behind.

Every pin here counts the repaints on the fake ``Live`` — never a render count of the widgets — and
the fake draws its frames like a real ``Live`` does, so the state the widgets keep between frames
(the log panel drains its queue while it renders) is the state of a real dashboard.
"""
from __future__ import annotations

import asyncio
import datetime as datetime_module
import io
import logging
import re
from pathlib import Path
from queue import Queue
from types import SimpleNamespace

import pytest
from rich.console import Console

from core import Status
from services.dashboard import service as dashboard_module
from services.dashboard.service import Dashboard, HeaderWidget, LogWidget, ServersWidget


# --------------------------------------------------------------------------- stubs


class _Mission:
    def __init__(self, name: str):
        self.name = name


class _Instance:
    def __init__(self, dcs_port: int = 10308):
        self.dcs_port = SimpleNamespace(port=dcs_port)
        self.locals = {"dcs_port": dcs_port}


class _ServerNode:
    def __init__(self, name: str = "master", master: bool = True):
        self.name = name
        self.master = master
        self.instances = {"SRS-1": object()}


class _Server:
    def __init__(self, name: str, status: Status, *, mission: str | None = None,
                 players: int = 0):
        self.name = name
        self.status = status
        self.node = _ServerNode()
        self.instance = _Instance()
        self.is_remote = False
        self.num_players = players
        self.settings = {"maxPlayers": 60}
        self.current_mission = _Mission(mission) if mission else None

    def get_active_players(self) -> list:
        return []

    async def run_on_extension(self, extension: str, method: str, **kwargs):
        """No SRS extension on these doubles: every lookup answers with an empty port map."""
        return {}

    def __eq__(self, other) -> bool:
        return isinstance(other, _Server) and self.name == other.name

    __hash__ = None  # type: ignore[assignment]


class _Node:
    def __init__(self, config_dir: Path):
        self.name = "master"
        self.master = True
        self.bot_version = "3.10"
        self.sub_version = 4
        self.dcs_version = "2.9.8.110"
        self.config_dir = str(config_dir)
        self.instances = {"SRS-1": object()}
        self.all_nodes = {"master": None}


class _Console:
    """The console as the service sees it: a size the window can change between two ticks."""

    def __init__(self, width: int = 132, height: int = 40):
        self.width = width
        self.height = height

    @property
    def size(self) -> tuple[int, int]:
        return self.width, self.height

    def clear(self) -> None:
        pass


def _record(message: str = "hello", *, level: int = logging.INFO) -> logging.LogRecord:
    return logging.LogRecord("plugins.modmanager.commands", level, "/opt/bot/plugins/nodes.py",
                             194, message, None, None)


class _Dashboard(Dashboard):
    """A ``Dashboard`` with its attributes set directly: the update loop is the subject."""

    log = logging.getLogger("dashboard.test")
    pool = None

    def __init__(self, node: _Node, servers: dict):
        self.node = node
        self.bus = SimpleNamespace(servers=servers,
                                   filter={"server_name": "", "mission_name": ""})
        self.queue = Queue()
        self.old_handler = None
        self.srs_ports: dict[str, str] = {}
        #: seeded with the current statuses so no SRS refresh is scheduled under these pins
        self.srs_status: dict[str, Status] = {name: server.status
                                             for name, server in servers.items()}
        self.srs_retry: dict[str, tuple[int, float]] = {}
        self.srs_refreshing = False
        self.srs_refresh_task = None
        self._layout_dirty = False
        self.console = _Console()
        self.header_widget = HeaderWidget(self)
        self.servers_widget = ServersWidget(self)
        self.log_widget = LogWidget(self)
        self.layout = None
        self.stop_event = asyncio.Event()

    def get_config(self, *args, **kwargs) -> dict:
        return {}

    def is_multinode(self) -> bool:
        return len(self.node.all_nodes) > 1


def _dashboard(tmp_path: Path, records: int = 0) -> _Dashboard:
    servers = {f"SRS-{index}": _Server(f"SRS-{index}", Status.RUNNING,
                                      mission=f"Mission_{index}.miz", players=index)
               for index in (1, 2)}
    dashboard = _Dashboard(_Node(tmp_path), servers)
    for index in range(records):
        dashboard.queue.put_nowait(_record(f"record {index}"))
    dashboard.layout = dashboard.create_layout()
    return dashboard


# --------------------------------------------------------------------------- harness


class _FakeLive:
    """Stand-in for rich's ``Live``: records every repaint and draws it into a record console.

    ``__enter__`` draws the first frame, exactly as ``Live.start(refresh=True)`` does, so a run
    that changes nothing holds one frame and no repaint request. A frame is painted at the size the
    dashboard's console has at that moment, as a real one is.
    """

    #: ``() -> (width, height)``; set by ``_run`` to the dashboard's console
    size_provider = None

    def __init__(self, layout, **kwargs):
        self.renderable = layout
        self.kwargs = kwargs
        #: one entry per repaint request, the initial frame included
        self.updates: list[object] = []
        #: the characters each of those frames painted, in order
        self.frames: list[str] = []

    def __enter__(self):
        self.update(self.renderable, refresh=True)
        return self

    def __exit__(self, *exc_info):
        return False

    def update(self, renderable, *, refresh: bool = False):
        self.renderable = renderable
        self.updates.append(renderable)
        if refresh:
            self._paint(renderable)

    def _paint(self, renderable) -> None:
        width, height = self.size_provider() if self.size_provider else (132, 40)
        # legacy_windows=False keeps rich's recorded size independent of the host console's VT
        # capability (on legacy Windows rich subtracts one column, which would make the width here
        # 99 while the fake console reports 100)
        console = Console(record=True, file=io.StringIO(), width=width, height=height,
                          legacy_windows=False)
        console.print(renderable)
        self.frames.append("".join(segment.text for segment in console._record_buffer))


class _Script:
    """``stop_event`` double: runs one scripted step per tick, then reports the loop stopped."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.tick = 0

    def is_set(self) -> bool:
        if self.tick >= len(self.steps):
            return True
        self.steps[self.tick]()
        self.tick += 1
        return False


async def _no_sleep(_delay):
    return None


def _run(dashboard: _Dashboard, monkeypatch: pytest.MonkeyPatch, steps) -> _FakeLive:
    """Drive the real ``Dashboard.update`` loop for one tick per step and return its ``Live``."""
    created: list[_FakeLive] = []

    class RecordingLive(_FakeLive):
        size_provider = staticmethod(lambda: tuple(dashboard.console.size))

        def __init__(self, layout, **kwargs):
            super().__init__(layout, **kwargs)
            created.append(self)

    monkeypatch.setattr(dashboard_module, "Live", RecordingLive)
    monkeypatch.setattr(dashboard_module.asyncio, "sleep", _no_sleep)
    dashboard.stop_event = _Script(steps)  # type: ignore[assignment]
    asyncio.run(dashboard.update())
    assert len(created) == 1, f"the loop started {len(created)} renderers"
    return created[0]


class _Clock:
    """``datetime`` double: a settable wall clock, so a minute is a step and not a second of sleep."""

    def __init__(self, year=2026, month=12, day=10, hour=12, minute=34, second=5):
        self.set(hour, minute, second)

    def set(self, hour: int, minute: int, second: int = 0):
        """Move the clock and return a step that does it on a tick."""
        self._now = datetime_module.datetime(2026, 12, 10, hour, minute, second)
        return lambda: None

    def at(self, hour: int, minute: int, second: int = 0):
        """A step that moves the clock when the tick runs."""
        def step():
            self._now = datetime_module.datetime(2026, 12, 10, hour, minute, second)
        return step

    def now(self):
        return self._now

    @staticmethod
    def fromtimestamp(timestamp, *args, **kwargs):
        return datetime_module.datetime.fromtimestamp(timestamp, *args, **kwargs)


def _quiet() -> None:
    return None


# --------------------------------------------------------------------------- the pins


def test_a_quiet_screen_is_painted_once_and_never_again(monkeypatch, tmp_path):
    """Six idle ticks: the initial frame and nothing else. One update per tick is the regression."""
    dashboard = _dashboard(tmp_path)

    live = _run(dashboard, monkeypatch, [_quiet] * 6)

    assert len(live.updates) == 1, \
        f"{len(live.updates) - 1} repaints of a screen that changed nothing"


def test_the_renderer_has_no_background_repaint(monkeypatch, tmp_path):
    """``auto_refresh=False`` is what removed the once-a-second rewrite of the whole screen."""
    dashboard = _dashboard(tmp_path)

    live = _run(dashboard, monkeypatch, [_quiet] * 2)

    assert live.kwargs.get("auto_refresh") is False, \
        f"Live still repaints itself: auto_refresh={live.kwargs.get('auto_refresh')!r}"
    assert live.kwargs.get("screen") is True
    assert live.kwargs.get("refresh_per_second") == pytest.approx(1.0)


def test_one_log_record_repaints_once_on_the_tick_it_arrives(monkeypatch, tmp_path):
    dashboard = _dashboard(tmp_path)

    def arrive():
        dashboard.queue.put_nowait(_record("late arrival"))

    live = _run(dashboard, monkeypatch, [_quiet, arrive, _quiet, _quiet])

    assert len(live.updates) == 2, f"the record caused {len(live.updates) - 1} repaints, not one"
    assert "late arrival" in live.frames[-1], \
        f"the repaint that followed the record does not show it: {live.frames[-1]!r}"


def test_the_clock_repaints_on_a_new_minute_and_never_between(monkeypatch, tmp_path):
    clock = _Clock()
    monkeypatch.setattr(dashboard_module, "datetime", clock)
    dashboard = _dashboard(tmp_path)

    live = _run(dashboard, monkeypatch, [
        _quiet,                          # 12:34 — nothing moved
        clock.at(12, 34, 50),            # same minute, no repaint
        clock.at(12, 35, 0),             # a new minute, one repaint
        clock.at(12, 35, 40),            # same minute again, nothing
    ])

    assert len(live.updates) == 2, \
        f"{len(live.updates) - 1} repaints for one minute of clock"
    assert "12:35" in live.frames[-1] and "12:34" not in live.frames[-1], \
        f"the repaint does not show the minute that moved it: {live.frames[-1]!r}"


def test_a_console_resize_repaints_once_and_re_renders_every_region(monkeypatch, tmp_path):
    dashboard = _dashboard(tmp_path)
    _run(dashboard, monkeypatch, [_quiet] * 3)          # the screen is warm, every region cached
    before = [cache.renders for cache in dashboard.render_caches]

    def resize():
        dashboard.console.width = 100

    live = _run(dashboard, monkeypatch, [_quiet, resize, _quiet, _quiet])

    assert len(live.updates) == 2, f"the resize caused {len(live.updates) - 1} repaints, not one"
    after = [cache.renders for cache in dashboard.render_caches]
    assert after == [count + 1 for count in before], \
        f"the resize kept frames rendered for the old width: {before} -> {after}"
    assert all(cache.key is not None and cache.key[1] == 100
               for cache in dashboard.render_caches), \
        "a cached region still holds a frame for the old width"


def test_a_new_server_rebuilds_the_layout_and_repaints_once(monkeypatch, tmp_path):
    dashboard = _dashboard(tmp_path)
    built: list[object] = []
    build = dashboard.create_layout

    def create_layout():
        layout = build()
        built.append(layout)
        return layout

    dashboard.create_layout = create_layout    # type: ignore[method-assign]

    def add_server():
        server = _Server("SRS-9", Status.STOPPED)
        dashboard.bus.servers[server.name] = server
        dashboard.srs_status[server.name] = server.status

    live = _run(dashboard, monkeypatch, [_quiet, add_server, _quiet, _quiet])

    assert len(built) == 1, f"a new server rebuilt the layout {len(built)} times"
    assert len(live.updates) == 2, f"the new server caused {len(live.updates) - 1} repaints"
    assert "SRS-9" in live.frames[-1], "the rebuilt frame does not carry the new server"


def test_the_header_clock_has_no_seconds(monkeypatch, tmp_path):
    clock = _Clock(second=56)
    monkeypatch.setattr(dashboard_module, "datetime", clock)
    service = _Dashboard(_Node(tmp_path), {})

    console = Console(record=True, file=io.StringIO(), width=132, height=4)
    console.print(HeaderWidget(service))
    text = "".join(segment.text for segment in console._record_buffer)

    assert "12:34" in text, f"the header shows no clock: {text!r}"
    assert re.search(r"\d{2}:\d{2}:\d{2}", text) is None, \
        f"the header still prints seconds: {text!r}"
