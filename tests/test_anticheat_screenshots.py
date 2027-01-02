"""Pins for anticheat connection sessions and takeoff screenshot capture and delivery.

No database is reached: every ``writes`` helper is monkeypatched and ``BotService.alert`` is a
recording stub. The shared ``Player.take_screenshot`` helper is driven directly against a duck-typed
player double.
"""
from __future__ import annotations

import asyncio
import logging
import os
import types

import discord
import pytest

from core import UploadStatus
from core.data.player import Player
from core.services.registry import ServiceRegistry
from plugins.anticheat import listener as listener_mod
from plugins.anticheat import writes
from plugins.anticheat.detectors import Finding, Frame
from plugins.anticheat.listener import AnticheatEventListener
from services.bot import BotService

UCID = "ucid-1"
PLAYER = "Pilot"
FLAG_ID = 4242
PNG = b"\x89PNG\r\n\x1a\nframe"
KEY = "/screenshots/Screen_new.png"


class FakePlayer:
    def __init__(self, name: str = PLAYER, ucid: str = UCID, player_id: int = 2):
        self.name = name
        self.display_name = name
        self.ucid = ucid
        self.id = player_id
        self.active = True
        self.shot: str | None = KEY
        self.take_calls: list[int] = []
        self.deleted: list[str] = []

    async def take_screenshot(self, timeout: int = 10) -> str | None:
        self.take_calls.append(timeout)
        return self.shot

    async def deleteScreenshot(self, key: str) -> None:
        self.deleted.append(key)


class FakeServer:
    def __init__(self, player: FakePlayer | None = None, *, can_screenshot: bool | dict = True,
                 settings: dict | None = None):
        self.name = "Gotland"
        self.player = player or FakePlayer()
        self.current_mission = None
        if settings is not None:
            self.settings = settings
        elif can_screenshot == "missing":
            self.settings = {}
        else:
            self.settings = {"advanced": {"server_can_screenshot": bool(can_screenshot)}}
        self.instance = types.SimpleNamespace(home="/srv/inst", webgui_port=8088)
        self.node = types.SimpleNamespace(
            write_file=self._write_file, read_file=self._read_file,
            create_directory=self._create_directory)
        self.write_calls: list[tuple[str, str, bool]] = []
        self.written_bytes: list[bytes] = []
        self.read_calls: list[str] = []
        self.dir_calls: list[str] = []
        self.node_calls: list[tuple[str, str]] = []
        self.sent: list[dict] = []
        self.write_status = UploadStatus.OK
        self.read_error: Exception | None = None
        self.dir_error: Exception | None = None

    async def send_to_dcs(self, message: dict) -> None:
        self.sent.append(message)

    async def _create_directory(self, path: str):
        self.dir_calls.append(path)
        self.node_calls.append(("create_directory", path))
        if self.dir_error is not None:
            raise self.dir_error

    async def _write_file(self, target: str, source: str, overwrite: bool = False):
        with open(source, 'rb') as file:
            self.written_bytes.append(file.read())
        self.write_calls.append((target, source, overwrite))
        self.node_calls.append(("write_file", target))
        return self.write_status

    async def _read_file(self, url: str) -> bytes:
        self.read_calls.append(url)
        if self.read_error is not None:
            raise self.read_error
        return PNG

    def get_player(self, **kwargs):
        player = self.player
        if 'name' in kwargs and player.name != kwargs['name']:
            return None
        if 'id' in kwargs and player.id != kwargs['id']:
            return None
        if 'ucid' in kwargs and player.ucid != kwargs['ucid']:
            return None
        if kwargs.get('active') is not None and player.active != kwargs['active']:
            return None
        return player

    def get_active_players(self):
        return [self.player]


@pytest.fixture(autouse=True)
def _no_poll_delay(monkeypatch):
    monkeypatch.setattr("core.data.player.SCREENSHOT_POLL_SECONDS", 0)


@pytest.fixture
def wiring(monkeypatch):
    calls = {
        "open": [], "ensure": [], "close": [], "screenshots": [], "alerts": [],
        "evidence": [], "flags": [], "incidents": [], "screenshot_kind": [],
        "next_id": 0,
    }

    def new_id() -> int:
        calls["next_id"] += 1
        return calls["next_id"]

    async def open_session(apool, server_name, ucid, mission_name, name=None):
        calls["open"].append((server_name, ucid, mission_name, name))
        return new_id()

    async def ensure_session(apool, server_name, ucid, mission_name):
        calls["ensure"].append((server_name, ucid, mission_name))
        return new_id()

    async def close_session(apool, session_id):
        calls["close"].append(session_id)

    async def close_sessions(apool, server_name):
        calls.setdefault("close_all", []).append(server_name)

    async def insert_screenshot(apool, session_id, ucid, path, mission_time,
                                kind=None, evidence_id=None):
        calls["screenshots"].append((session_id, ucid, path, mission_time))
        calls["screenshot_kind"].append((kind, evidence_id))
        return len(calls["screenshots"])

    async def record_evidence(apool, session_id, finding, mission_time, evidence_ref=None):
        calls["evidence"].append((session_id, finding.detector, finding.severity, mission_time))
        return len(calls["evidence"])

    async def open_flag(apool, ucid, session_id, severity, score, note):
        calls["flags"].append((ucid, session_id, severity, score, note))
        return calls.get("flag_id", FLAG_ID)

    async def record_incident(apool, server_name, finding, mission_time, payload=None):
        calls["incidents"].append((server_name, finding.detector, mission_time))
        return len(calls["incidents"])

    async def alert(**kwargs):
        calls["alerts"].append(kwargs)
        if calls.get("alert_exc") is not None:
            raise calls["alert_exc"]
        return calls.get("alert_result", True)

    monkeypatch.setattr(writes, "open_session", open_session)
    monkeypatch.setattr(writes, "ensure_session", ensure_session)
    monkeypatch.setattr(writes, "close_session", close_session)
    monkeypatch.setattr(writes, "close_sessions", close_sessions)
    monkeypatch.setattr(writes, "insert_screenshot", insert_screenshot)
    monkeypatch.setattr(writes, "record_evidence", record_evidence)
    monkeypatch.setattr(writes, "open_flag", open_flag)
    monkeypatch.setattr(writes, "record_incident", record_incident)
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_: types.SimpleNamespace(alert=alert))
    return calls


def _make_listener(config: dict) -> AnticheatEventListener:
    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = logging.getLogger("tests.anticheat_screenshots")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(
        get_config=lambda server=None, **kwargs: config)
    return listener


def _callback(listener, event_name: str):
    return type(listener).__events__[event_name].callback


async def _connect(listener, server, name: str = PLAYER, ucid: str = UCID) -> None:
    await _callback(listener, "onPlayerConnect")(listener, server, {
        "id": server.player.id, "name": name, "ucid": ucid, "active": True, "side": 0,
    })


async def _disconnect(listener, server) -> None:
    await _callback(listener, "onPlayerDisconnect")(listener, server, {
        "id": server.player.id, "err_code": 0,
    })


async def _drain(listener, server) -> None:
    state = listener._state(server)
    tasks = list(state.capture_tasks.values())
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.sleep(0)


async def _takeoff(listener, server, name: str = PLAYER, mission_time: float = 100.0) -> None:
    await _callback(listener, "onMissionEvent")(listener, server, {
        "eventName": "S_EVENT_TAKEOFF",
        "initiator": {"name": name},
        "time": mission_time,
    })
    await _drain(listener, server)


async def _birth(listener, server, name: str | None = PLAYER, *, in_air: bool | None = True,
                 mission_time: float = 100.0) -> None:
    initiator = {}
    if name is not None:
        initiator["name"] = name
    if in_air is not None:
        initiator["in_air"] = in_air
    await _callback(listener, "onMissionEvent")(listener, server, {
        "eventName": "S_EVENT_BIRTH",
        "initiator": initiator,
        "time": mission_time,
    })
    await _drain(listener, server)


def _config(mode: str = "evidence") -> dict:
    return {"screenshots": {"takeoff": mode}}


# ------------------------------------------------------ connection-scoped session lifecycle

@pytest.mark.asyncio
async def test_connect_opens_a_new_session_and_disconnect_closes_it(wiring):
    listener = _make_listener({})
    server = FakeServer()
    await _connect(listener, server)
    assert wiring["open"] == [(server.name, UCID, None, PLAYER)]
    assert listener._state(server).sessions[UCID] == 1

    await _disconnect(listener, server)
    assert wiring["close"] == [1]
    assert UCID not in listener._state(server).sessions


@pytest.mark.asyncio
async def test_connect_never_reuses_an_open_session(wiring):
    listener = _make_listener({})
    server = FakeServer()
    state = listener._state(server)
    state.sessions[UCID] = 99
    await _connect(listener, server)
    assert state.sessions[UCID] == 1
    assert wiring["open"] == [(server.name, UCID, None, PLAYER)]

    await _disconnect(listener, server)
    await _connect(listener, server)
    assert state.sessions[UCID] == 2
    assert len(wiring["open"]) == 2
    assert wiring["close"] == [1]


@pytest.mark.asyncio
async def test_connect_passes_the_event_player_name_to_open_session(wiring):
    listener = _make_listener({})
    server = FakeServer()
    await _connect(listener, server, name="Falcon-7")

    assert wiring["open"] == [(server.name, UCID, None, "Falcon-7")]


def _f16_frames(start_t: float, count: int = 3) -> list[Frame]:
    return [Frame(t=start_t + i * 0.2, name=PLAYER, type="F-16C_50", fuel=0.5, life=1.0,
                  pos=(750.0 * (start_t + i * 0.2), 5000.0, 0.0), vel=(750.0, 0.0, 0.0))
            for i in range(count)]


@pytest.mark.asyncio
async def test_statistical_escalation_survives_a_respawn_and_clears_on_disconnect(wiring):
    config = {"detectors": {"envelope": {"window_s": 3.0, "cooldown_s": 30.0}}}
    listener = _make_listener(config)
    server = FakeServer()
    await _connect(listener, server)
    detector_set = listener._state(server).detectors
    limits = {"F-16C_50": {"speedMax": 588.9}}

    first = detector_set.feed(_f16_frames(0.0), limits)
    second = detector_set.feed(_f16_frames(80.0), limits)
    assert [f.severity for _, f in first] == ["statistical"]
    assert [f.severity for _, f in second] == ["statistical"]

    # a respawn event resets the track only, not the connection session count
    await _callback(listener, "onMissionEvent")(listener, server, {
        "eventName": "S_EVENT_BIRTH", "time": 80.4,
        "initiator": {"name": PLAYER, "type": "unit"},
    })
    third = detector_set.feed(_f16_frames(160.0), limits)
    assert [f.severity for _, f in third] == ["critical"]
    assert third[0][1].detail.startswith("repeated 3x in this session: ")

    # a disconnect and reconnect clear the counter
    await _disconnect(listener, server)
    await _connect(listener, server)
    after = detector_set.feed(_f16_frames(240.0), limits)
    assert [f.severity for _, f in after] == ["statistical"]


# ----------------------------------------------------------- takeoff capture once per session

@pytest.mark.asyncio
async def test_two_takeoffs_in_one_connection_capture_once_and_reconnect_captures_again(wiring):
    listener = _make_listener(_config())
    server = FakeServer()
    await _connect(listener, server)

    await _takeoff(listener, server)
    assert server.player.take_calls == [10]
    assert len(wiring["screenshots"]) == 1
    assert server.player.deleted == [KEY]

    await _takeoff(listener, server)
    assert server.player.take_calls == [10], "a second takeoff in the same connection must not capture"

    await _disconnect(listener, server)
    await _connect(listener, server)
    await _takeoff(listener, server, mission_time=200.0)
    assert server.player.take_calls == [10, 10], "a new connection session captures again"
    assert len(wiring["screenshots"]) == 2
    assert wiring["screenshots"][-1][0] == 2


# ------------------------------------------------------------- air start (BIRTH while airborne)

@pytest.mark.asyncio
async def test_birth_in_air_captures_once_per_session(wiring):
    listener = _make_listener(_config())
    server = FakeServer()
    await _connect(listener, server)

    await _birth(listener, server)
    assert server.player.take_calls == [10]
    assert len(wiring["screenshots"]) == 1
    assert server.player.deleted == [KEY]

    await _birth(listener, server, mission_time=110.0)
    assert server.player.take_calls == [10], "a second airborne birth must not capture again"
    assert len(wiring["screenshots"]) == 1

    await _takeoff(listener, server, mission_time=200.0)
    assert server.player.take_calls == [10], "a later takeoff in the same session must not capture"


@pytest.mark.asyncio
async def test_birth_while_grounded_captures_nothing_and_takeoff_still_captures(wiring):
    listener = _make_listener(_config())
    server = FakeServer()
    await _connect(listener, server)

    await _birth(listener, server, in_air=False)
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []

    await _birth(listener, server, in_air=None)
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []

    await _takeoff(listener, server, mission_time=200.0)
    assert server.player.take_calls == [10]
    assert len(wiring["screenshots"]) == 1


@pytest.mark.asyncio
async def test_birth_without_initiator_name_captures_nothing(wiring):
    listener = _make_listener(_config())
    server = FakeServer()
    await _connect(listener, server)

    await _birth(listener, server, name=None, in_air=True)
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []
    assert wiring["incidents"] == [], "a single unattributed birth is not a spawn incident"


# --------------------------------------------------------------- config and server gates

@pytest.mark.asyncio
async def test_takeoff_none_captures_nothing(wiring):
    listener = _make_listener(_config("none"))
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []
    assert server.write_calls == []
    assert server.read_calls == []
    assert wiring["alerts"] == []
    assert server.player.deleted == []


@pytest.mark.asyncio
async def test_missing_takeoff_key_defaults_to_evidence(wiring):
    listener = _make_listener({})
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)
    assert len(server.write_calls) == 1
    assert len(wiring["screenshots"]) == 1
    assert wiring["alerts"] == []


@pytest.mark.asyncio
async def test_invalid_takeoff_value_logs_one_warning_and_captures_nothing(wiring, caplog):
    listener = _make_listener(_config("bogus"))
    server = FakeServer()
    await _connect(listener, server)
    with caplog.at_level(logging.WARNING, logger="tests.anticheat_screenshots"):
        await _takeoff(listener, server)
        await _takeoff(listener, server)
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []
    warnings = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING and "bogus" in record.getMessage()]
    assert len(warnings) == 1
    assert "screenshots.takeoff" in warnings[0]


@pytest.mark.asyncio
async def test_legacy_on_takeoff_and_deliver_warn_once_and_use_evidence(wiring, caplog):
    config = {"screenshots": {"on_takeoff": False, "deliver": "alert"}}
    listener = _make_listener(config)
    server = FakeServer()
    other = FakeServer(player=FakePlayer(ucid="ucid-2", player_id=3))
    other.name = "Olbia"
    await _connect(listener, server)
    with caplog.at_level(logging.WARNING, logger="tests.anticheat_screenshots"):
        await _takeoff(listener, server)
        await _takeoff(listener, server)
    assert server.player.take_calls == [10], "the legacy keys are ignored; evidence captures"
    assert len(wiring["screenshots"]) == 1
    assert wiring["alerts"] == []
    legacy = [record.getMessage() for record in caplog.records
              if "are no longer read" in record.getMessage()]
    assert len(legacy) == 1
    assert "screenshots.takeoff (none|evidence|alert|both)" in legacy[0]
    assert server.name in legacy[0]

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="tests.anticheat_screenshots"):
        await _takeoff(listener, other)
    legacy = [record.getMessage() for record in caplog.records
              if "are no longer read" in record.getMessage()]
    assert len(legacy) == 1, "the warning is one per server"
    assert other.name in legacy[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [
    {},
    {"advanced": {}},
    {"advanced": {"server_can_screenshot": False}},
])
async def test_server_without_screenshot_feature_skips_silently(wiring, settings):
    listener = _make_listener(_config())
    server = FakeServer(settings=settings)
    await _connect(listener, server)
    await _takeoff(listener, server)
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []
    assert wiring["alerts"] == []
    assert server.player.deleted == []


# ----------------------------------------------------------------------- delivery modes

@pytest.mark.asyncio
async def test_takeoff_evidence_stores_inserts_and_deletes(wiring):
    listener = _make_listener(_config("evidence"))
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    assert len(server.write_calls) == 1
    target, source, overwrite = server.write_calls[0]
    assert target == os.path.join("/srv/inst", "Screenshots", "anticheat", "ac-1-100.0.png")
    assert server.read_calls == [f"http://127.0.0.1:8088{KEY}"]
    assert source != f"http://127.0.0.1:8088{KEY}"
    assert server.written_bytes == [PNG]
    assert not os.path.exists(source), "the local staging file must be removed after the write"
    assert overwrite is True
    assert wiring["screenshots"] == [
        (1, UCID, os.path.join("/srv/inst", "Screenshots", "anticheat", "ac-1-100.0.png"), 100.0),
    ]
    assert server.player.deleted == [KEY]
    assert wiring["alerts"] == []


def _assert_plain_alert_text(message: str) -> None:
    """The alert body is escaped by BotService.alert, so markdown markers would show raw."""
    assert "**" not in message, "no bold marker in an escaped alert body"
    assert "`" not in message, "no code-span marker in an escaped alert body"
    assert "~~" not in message, "no strike marker in an escaped alert body"
    assert "*" not in message
    assert "~" not in message


@pytest.mark.asyncio
async def test_takeoff_alert_sends_the_image_and_deletes_without_storing(wiring):
    listener = _make_listener(_config("alert"))
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    assert server.write_calls == []
    assert server.read_calls == [f"http://127.0.0.1:8088{KEY}"]
    assert wiring["screenshots"] == []
    assert len(wiring["alerts"]) == 1
    assert server.player.deleted == [KEY]
    alert = wiring["alerts"][0]
    assert isinstance(alert["attachment"], discord.File)
    assert alert["server"] is server
    message = alert["message"]
    assert PLAYER in message and UCID in message and server.name in message
    assert "nothing was sanctioned" in message
    _assert_plain_alert_text(message)


@pytest.mark.asyncio
async def test_takeoff_alert_attachment_name_ends_in_png_for_an_extensionless_key(wiring):
    listener = _make_listener(_config("alert"))
    server = FakeServer()
    server.player.shot = "/screenshots/9tcBBHr6qQu7FPo"
    await _connect(listener, server)
    await _takeoff(listener, server)

    attachment = wiring["alerts"][0]["attachment"]
    assert attachment.filename == "9tcBBHr6qQu7FPo.png"
    assert attachment.filename.endswith(".png")
    assert "/" not in attachment.filename and "\\" not in attachment.filename
    assert attachment.fp.read() == PNG


@pytest.mark.asyncio
async def test_takeoff_alert_attachment_name_keeps_an_existing_png_suffix(wiring):
    listener = _make_listener(_config("alert"))
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    attachment = wiring["alerts"][0]["attachment"]
    assert attachment.filename == "Screen_new.png"
    assert not attachment.filename.endswith(".png.png")
    assert attachment.fp.read() == PNG


@pytest.mark.parametrize("key,expected", [
    ("/screenshots/9tcBBHr6qQu7FPo", "9tcBBHr6qQu7FPo.png"),
    ("/screenshots/Screen_new.png", "Screen_new.png"),
    ("/screenshots/Screen_old.PNG", "Screen_old.PNG"),
    ("/screenshots/Shot.jpg", "Shot.jpg"),
    ("/screenshots/Shot.jpeg", "Shot.jpeg"),
    ("/screenshots/Shot.webp", "Shot.webp"),
    ("C:\\screenshots\\Shot", "Shot.png"),
    ("dir/sub/Shot", "Shot.png"),
    ("", "screenshot.png"),
])
def test_screenshot_attachment_name_normalises_the_extension(key, expected):
    name = listener_mod.screenshot_attachment_name(key)
    assert name == expected
    assert "/" not in name and "\\" not in name


@pytest.mark.asyncio
async def test_takeoff_alert_message_is_plain_text_with_player_ucid_and_server(wiring):
    listener = _make_listener(_config("alert"))
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    message = wiring["alerts"][0]["message"]
    assert f"Player {PLAYER} ({UCID}) on {server.name} took off." in message
    assert "Logged for review — nothing was sanctioned." in message
    _assert_plain_alert_text(message)


@pytest.mark.asyncio
async def test_takeoff_both_stores_inserts_alerts_and_deletes(wiring):
    listener = _make_listener(_config("both"))
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    assert len(server.write_calls) == 1
    assert server.written_bytes == [PNG]
    assert server.read_calls == [f"http://127.0.0.1:8088{KEY}"]
    assert len(wiring["screenshots"]) == 1
    assert len(wiring["alerts"]) == 1
    assert server.player.deleted == [KEY]


@pytest.mark.asyncio
async def test_failed_store_keeps_the_screenshot(wiring):
    listener = _make_listener(_config("evidence"))
    server = FakeServer()
    server.write_status = UploadStatus.WRITE_ERROR
    await _connect(listener, server)
    await _takeoff(listener, server)

    assert wiring["screenshots"] == []
    assert server.player.deleted == [], "a failed store must keep the DCS-side screenshot"


@pytest.mark.asyncio
async def test_store_creates_the_target_directory_before_writing(wiring):
    listener = _make_listener(_config("evidence"))
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    directory = os.path.join("/srv/inst", "Screenshots", "anticheat")
    assert server.dir_calls == [directory]
    assert server.node_calls == [
        ("create_directory", directory),
        ("write_file", os.path.join(directory, "ac-1-100.0.png")),
    ]


@pytest.mark.asyncio
async def test_failed_directory_creation_skips_the_write_and_the_row(wiring):
    listener = _make_listener(_config("evidence"))
    server = FakeServer()
    server.dir_error = PermissionError("cannot create directory")
    await _connect(listener, server)
    await _takeoff(listener, server)

    assert server.write_calls == []
    assert wiring["screenshots"] == []
    assert server.player.deleted == [], "a kept server-side screenshot is not deleted"
    assert UCID not in listener._state(server).captured


# ------------------------------------------------------------------------- timeout retry

@pytest.mark.asyncio
async def test_timeout_marks_the_connection_unresponsive_and_logs_once(wiring, caplog):
    listener = _make_listener(_config("evidence"))
    server = FakeServer()
    server.player.shot = None
    await _connect(listener, server)

    with caplog.at_level(logging.WARNING, logger="tests.anticheat_screenshots"):
        await _takeoff(listener, server)
    assert server.player.take_calls == [10]
    assert wiring["screenshots"] == []
    assert server.player.deleted == []
    assert UCID not in listener._state(server).captured
    assert UCID in listener._state(server).unresponsive
    assert any("timed out" in record.getMessage() for record in caplog.records)

    server.player.shot = KEY
    await _takeoff(listener, server)
    await _takeoff(listener, server)
    assert server.player.take_calls == [10], "an unresponsive connection is never retried"
    assert wiring["screenshots"] == []
    timeout_logs = [record for record in caplog.records if "timed out" in record.getMessage()]
    assert len(timeout_logs) == 1, "the timeout is logged once per connection"

    await _disconnect(listener, server)
    await _connect(listener, server)
    assert UCID not in listener._state(server).unresponsive
    await _takeoff(listener, server)
    assert server.player.take_calls == [10, 10], "a new connection may answer again"
    assert len(wiring["screenshots"]) == 1


@pytest.mark.asyncio
async def test_detector_capture_timeout_marks_unresponsive_and_is_not_retried(wiring, caplog):
    listener = _make_listener(_detector_config(fuel_flatline="evidence"))
    server = FakeServer()
    server.player.shot = None
    await _connect(listener, server)

    with caplog.at_level(logging.WARNING, logger="tests.anticheat_screenshots"):
        await _report_finding(listener, server,
                              _finding("fuel_flatline", "fuel never moved", severity="statistical"))
    assert server.player.take_calls == [10]
    assert UCID in listener._state(server).unresponsive
    timeout_logs = [record for record in caplog.records if "timed out" in record.getMessage()]
    assert len(timeout_logs) == 1

    server.player.shot = KEY
    await _report_finding(listener, server,
                          _finding("fuel_flatline", "fuel never moved", severity="statistical"))
    assert server.player.take_calls == [10], "the unresponsive connection is not retried"
    assert wiring["screenshots"] == []
    timeout_logs = [record for record in caplog.records if "timed out" in record.getMessage()]
    assert len(timeout_logs) == 1, "the timeout is logged once per connection"


@pytest.mark.asyncio
async def test_capture_is_skipped_when_the_player_is_not_active(wiring):
    listener = _make_listener(_detector_config(fuel_flatline="evidence"))
    server = FakeServer()
    await _connect(listener, server)
    server.player.active = False

    await _report_finding(listener, server,
                          _finding("fuel_flatline", "fuel never moved", severity="statistical"))
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []
    assert listener._state(server).unresponsive == set()


# ------------------------------------------------------------------ failed delivery retries

@pytest.mark.asyncio
async def test_failed_read_does_not_mark_the_session_and_retries(wiring):
    listener = _make_listener(_config("evidence"))
    server = FakeServer()
    server.read_error = RuntimeError("webgui down")
    await _connect(listener, server)

    await _takeoff(listener, server)
    assert server.write_calls == []
    assert wiring["screenshots"] == []
    assert server.player.deleted == []
    assert UCID not in listener._state(server).captured

    server.read_error = None
    await _takeoff(listener, server)
    assert server.player.take_calls == [10, 10], "a failed read must let the next takeoff retry"
    assert len(wiring["screenshots"]) == 1
    assert server.player.deleted == [KEY]
    assert UCID in listener._state(server).captured


@pytest.mark.asyncio
async def test_failed_store_does_not_mark_the_session_and_retries(wiring):
    listener = _make_listener(_config("evidence"))
    server = FakeServer()
    server.write_status = UploadStatus.WRITE_ERROR
    await _connect(listener, server)

    await _takeoff(listener, server)
    assert server.player.deleted == []
    assert UCID not in listener._state(server).captured

    server.write_status = UploadStatus.OK
    await _takeoff(listener, server)
    assert server.player.take_calls == [10, 10], "a failed store must let the next takeoff retry"
    assert len(wiring["screenshots"]) == 1
    assert server.player.deleted == [KEY]
    assert UCID in listener._state(server).captured


@pytest.mark.asyncio
async def test_failed_alert_leaves_the_screenshot_and_does_not_mark(wiring):
    listener = _make_listener(_config("alert"))
    server = FakeServer()
    await _connect(listener, server)
    wiring["alert_result"] = False

    await _takeoff(listener, server)
    assert len(wiring["alerts"]) == 1
    assert server.player.deleted == [], "an undelivered alert must keep the screenshot"
    assert UCID not in listener._state(server).captured

    wiring["alert_result"] = True
    await _takeoff(listener, server)
    assert server.player.take_calls == [10, 10], "a failed alert must let the next takeoff retry"
    assert len(wiring["alerts"]) == 2
    assert server.player.deleted == [KEY]
    assert UCID in listener._state(server).captured


@pytest.mark.asyncio
async def test_alert_exception_leaves_the_screenshot_and_does_not_mark(wiring):
    listener = _make_listener(_config("alert"))
    server = FakeServer()
    await _connect(listener, server)
    wiring["alert_exc"] = RuntimeError("discord down")

    await _takeoff(listener, server)
    assert len(wiring["alerts"]) == 1
    assert server.player.deleted == []
    assert UCID not in listener._state(server).captured

    wiring["alert_exc"] = None
    await _takeoff(listener, server)
    assert server.player.take_calls == [10, 10]
    assert server.player.deleted == [KEY]
    assert UCID in listener._state(server).captured


@pytest.mark.asyncio
async def test_both_mode_alert_failure_keeps_the_screenshot_despite_a_successful_store(wiring):
    listener = _make_listener(_config("both"))
    server = FakeServer()
    await _connect(listener, server)
    wiring["alert_result"] = False

    await _takeoff(listener, server)
    assert len(wiring["screenshots"]) == 1
    assert server.player.deleted == [], "a failed alert keeps the server-side screenshot"
    assert UCID not in listener._state(server).captured

    wiring["alert_result"] = True
    await _takeoff(listener, server)
    assert server.player.take_calls == [10, 10]
    assert len(wiring["screenshots"]) == 2
    assert len(wiring["alerts"]) == 2
    assert server.player.deleted == [KEY]


@pytest.mark.asyncio
async def test_both_mode_store_failure_keeps_the_screenshot_despite_a_successful_alert(wiring):
    listener = _make_listener(_config("both"))
    server = FakeServer()
    server.write_status = UploadStatus.WRITE_ERROR
    await _connect(listener, server)

    await _takeoff(listener, server)
    assert len(wiring["alerts"]) == 1
    assert server.player.deleted == [], "a failed store keeps the server-side screenshot"
    assert UCID not in listener._state(server).captured

    server.write_status = UploadStatus.OK
    await _takeoff(listener, server)
    assert server.player.take_calls == [10, 10]
    assert len(wiring["screenshots"]) == 1
    assert len(wiring["alerts"]) == 2
    assert server.player.deleted == [KEY]


@pytest.mark.asyncio
async def test_successful_alert_delivery_marks_the_session_captured(wiring):
    listener = _make_listener(_config("alert"))
    server = FakeServer()
    await _connect(listener, server)

    await _takeoff(listener, server)
    assert UCID in listener._state(server).captured
    assert server.player.deleted == [KEY]

    await _takeoff(listener, server)
    assert server.player.take_calls == [10], "a delivered capture marks the session"
    assert server.player.deleted == [KEY]


# ------------------------------------------------------------- shared Player.take_screenshot

class HelperPlayer:
    def __init__(self, before: list[str], after: list[str]):
        self.before = before
        self.after = after
        self.polls = 0
        self.made = 0

    async def getScreenshots(self) -> list[str]:
        self.polls += 1
        return list(self.before if self.polls == 1 else self.after)

    async def makeScreenshot(self) -> None:
        self.made += 1


@pytest.mark.asyncio
async def test_take_screenshot_picks_the_new_key_by_list_difference():
    stale = "Screen_old.png"
    fresh = "Screen_new.png"
    player = HelperPlayer([stale], [fresh, stale])
    assert await Player.take_screenshot(player, timeout=3) == "/screenshots/" + fresh
    assert player.made == 1


@pytest.mark.asyncio
async def test_take_screenshot_normalises_the_prefix_once():
    player = HelperPlayer([], ["/screenshots/Screen_old.png"])
    assert await Player.take_screenshot(player, timeout=3) == "/screenshots/Screen_old.png"
    assert "screenshots/screenshots" not in await Player.take_screenshot(
        HelperPlayer([], ["/screenshots/Screen_old.png"]), timeout=3)


@pytest.mark.asyncio
async def test_take_screenshot_times_out_to_none():
    player = HelperPlayer([], [])
    assert await Player.take_screenshot(player, timeout=3) is None
    assert player.made == 1
    assert player.polls == 4, "one look before the request plus one per waited second"


# ------------------------------------------------------------ additive alert attachment kwarg

@pytest.mark.asyncio
async def test_bot_service_alert_attaches_an_optional_file():
    sent: list[dict] = []

    class Channel:
        async def send(self, **kwargs):
            sent.append(kwargs)

    service = object.__new__(BotService)
    service.log = logging.getLogger("tests.anticheat_screenshots")
    service.bot = types.SimpleNamespace(
        mention_admin=lambda server=None: "@admin",
        get_admin_channel=lambda server=None: Channel(),
        get_channel=lambda *_: None,
        locals={},
    )
    attachment = discord.File(fp=__import__("io").BytesIO(b"png"), filename="takeoff.png")

    await service.alert(title="t", message="m", attachment=attachment)
    assert sent[-1]["file"] is attachment

    await service.alert(title="t", message="m")
    assert sent[-1]["file"] is None


class _AlertChannel:
    def __init__(self, error: Exception | None = None):
        self.sent: list[dict] = []
        self.error = error

    async def send(self, **kwargs):
        if self.error is not None:
            raise self.error
        self.sent.append(kwargs)


def _alert_service(channel=None) -> BotService:
    service = object.__new__(BotService)
    service.log = logging.getLogger("tests.anticheat_screenshots")
    service.bot = types.SimpleNamespace(
        mention_admin=lambda server=None: "@admin",
        get_admin_channel=lambda server=None: channel,
        get_channel=lambda *_: None,
        locals={},
    )
    return service


@pytest.mark.asyncio
async def test_bot_service_alert_returns_false_without_a_channel(caplog):
    service = _alert_service(channel=None)
    with caplog.at_level(logging.CRITICAL, logger="tests.anticheat_screenshots"):
        assert await service.alert(title="t", message="m") is False
    assert any("t: m" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_bot_service_alert_returns_true_when_sent_to_a_channel():
    channel = _AlertChannel()
    service = _alert_service(channel=channel)
    assert await service.alert(title="t", message="m") is True
    assert len(channel.sent) == 1


@pytest.mark.asyncio
async def test_bot_service_alert_returns_false_when_the_send_raises():
    channel = _AlertChannel(error=RuntimeError("discord down"))
    service = _alert_service(channel=channel)
    assert await service.alert(title="t", message="m") is False
    assert channel.sent == []


@pytest.mark.asyncio
async def test_no_channel_alert_keeps_the_takeoff_screenshot(wiring, monkeypatch):
    service = _alert_service(channel=None)
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_: service)
    listener = _make_listener(_config("alert"))
    server = FakeServer()
    await _connect(listener, server)

    await _takeoff(listener, server)
    assert server.player.deleted == [], "a no-channel alert must keep the server-side screenshot"
    assert UCID not in listener._state(server).captured


# ------------------------------------------------------------------ detector screenshots

def _finding(detector: str = "fuel", detail: str = "fuel rose in the air",
             severity: str = "critical") -> Finding:
    return Finding(detector=detector, severity=severity, detail=detail)


async def _report_finding(listener, server, finding: Finding | None = None,
                          mission_time: float = 120.0, name: str = PLAYER) -> None:
    await listener._report(server, name, finding or _finding(), mission_time)
    await _drain(listener, server)


def _detector_config(**screenshots: str) -> dict:
    return {"detectors": {name: {"screenshot": mode} for name, mode in screenshots.items()}}


@pytest.mark.asyncio
async def test_fuel_evidence_captures_every_finding_and_reconnect_captures_again(wiring):
    listener = _make_listener(_detector_config(fuel="evidence"))
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server, mission_time=120.0)
    assert server.player.take_calls == [10]
    assert len(wiring["screenshots"]) == 1
    assert wiring["screenshots"] == [(1, UCID, os.path.join(
        "/srv/inst", "Screenshots", "anticheat", "ac-1-120.0-fuel-1.png"), 120.0)]
    assert wiring["screenshot_kind"] == [("detector", 1)]
    assert server.player.deleted == [KEY]

    await _report_finding(listener, server, mission_time=180.0)
    assert server.player.take_calls == [10, 10], "every finding captures its own screenshot"
    assert len(wiring["screenshots"]) == 2
    assert wiring["screenshots"][-1] == (1, UCID, os.path.join(
        "/srv/inst", "Screenshots", "anticheat", "ac-1-180.0-fuel-2.png"), 180.0)
    assert wiring["screenshot_kind"][-1] == ("detector", 2)

    await _disconnect(listener, server)
    await _connect(listener, server)
    await _report_finding(listener, server, _finding("fuel", "second session"),
                          mission_time=240.0)
    assert server.player.take_calls == [10, 10, 10], "a new connection session captures again"
    assert len(wiring["screenshots"]) == 3
    assert wiring["screenshots"][-1][0] == 2


@pytest.mark.asyncio
async def test_flatline_alert_sends_the_screenshot_attachment(wiring):
    listener = _make_listener(_detector_config(fuel_flatline="alert"))
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server, _finding("fuel_flatline", "fuel never moved"))
    assert server.write_calls == []
    assert wiring["screenshots"] == []
    assert server.player.deleted == [KEY]
    screenshot_alerts = [alert for alert in wiring["alerts"]
                         if alert.get("title") == "Anti-cheat: fuel_flatline screenshot"]
    assert len(screenshot_alerts) == 1
    alert = screenshot_alerts[0]
    assert isinstance(alert["attachment"], discord.File)
    assert alert["attachment"].filename == "Screen_new.png"
    assert alert["server"] is server
    message = alert["message"]
    assert message == (
        f"Player {PLAYER} ({UCID}) on {server.name} — fuel_flatline: fuel never moved\n"
        f"Logged for review — nothing was sanctioned."
    )
    _assert_plain_alert_text(message)


@pytest.mark.asyncio
async def test_statistical_finding_with_screenshot_evidence_stores_a_row_per_finding(wiring):
    listener = _make_listener(_detector_config(fuel_flatline="evidence"))
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server,
                          _finding("fuel_flatline", "fuel never moved", severity="statistical"),
                          mission_time=120.0)
    assert server.player.take_calls == [10]
    assert wiring["screenshots"] == [(1, UCID, os.path.join(
        "/srv/inst", "Screenshots", "anticheat", "ac-1-120.0-fuel_flatline-1.png"), 120.0)]
    assert wiring["screenshot_kind"] == [("detector", 1)]
    assert server.player.deleted == [KEY]
    assert wiring["alerts"] == [], "a statistical finding never raises a detector alert"

    await _report_finding(listener, server,
                          _finding("fuel_flatline", "fuel never moved", severity="statistical"),
                          mission_time=180.0)
    assert server.player.take_calls == [10, 10], "a second finding captures its own screenshot"
    assert len(wiring["screenshots"]) == 2
    assert wiring["screenshot_kind"][-1] == ("detector", 2)


@pytest.mark.asyncio
async def test_statistical_finding_with_screenshot_alert_posts_only_the_screenshot_alert(wiring):
    listener = _make_listener({"detectors": {"fuel_flatline": {"screenshot": "alert",
                                                               "alert": True}}})
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server,
                          _finding("fuel_flatline", "fuel never moved", severity="statistical"),
                          mission_time=120.0)
    assert server.write_calls == []
    assert wiring["screenshots"] == []
    assert server.player.deleted == [KEY]
    assert [alert["title"] for alert in wiring["alerts"]] == [
        "Anti-cheat: fuel_flatline screenshot"]
    assert isinstance(wiring["alerts"][0]["attachment"], discord.File)


@pytest.mark.asyncio
async def test_displacement_screenshot_none_captures_nothing(wiring):
    listener = _make_listener(_detector_config(displacement="none"))
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server, _finding("displacement", "jumped 5 km"))
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []
    assert server.player.deleted == []
    assert not any(alert.get("title") == "Anti-cheat: displacement screenshot"
                   for alert in wiring["alerts"])


@pytest.mark.asyncio
async def test_fuel_finding_with_default_config_captures_evidence(wiring):
    listener = _make_listener({"detectors": {"fuel": {"alert": True}}})
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server, mission_time=120.0)
    assert server.player.take_calls == [10]
    assert wiring["screenshots"] == [(1, UCID, os.path.join(
        "/srv/inst", "Screenshots", "anticheat", "ac-1-120.0-fuel-1.png"), 120.0)]
    assert server.player.deleted == [KEY]


@pytest.mark.asyncio
async def test_detector_with_default_none_captures_nothing(wiring):
    listener = _make_listener({"detectors": {"displacement": {"alert": True}}})
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server, _finding("displacement", "jumped 5 km"))
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []
    assert server.player.deleted == []


@pytest.mark.asyncio
async def test_envelope_finding_with_default_config_captures_evidence(wiring):
    listener = _make_listener({"detectors": {"envelope": {"alert": True}}})
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server, _finding("envelope", "g exceeded"),
                          mission_time=120.0)
    assert server.player.take_calls == [10]
    assert wiring["screenshots"] == [(1, UCID, os.path.join(
        "/srv/inst", "Screenshots", "anticheat", "ac-1-120.0-envelope-1.png"), 120.0)]
    assert server.player.deleted == [KEY]


@pytest.mark.asyncio
async def test_envelope_statistical_finding_with_default_config_captures_evidence(wiring):
    listener = _make_listener({"detectors": {"envelope": {"alert": True}}})
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server,
                          _finding("envelope", "speed above the envelope (marginal)",
                                   severity="statistical"),
                          mission_time=120.0)
    assert server.player.take_calls == [10]
    assert wiring["screenshots"] == [(1, UCID, os.path.join(
        "/srv/inst", "Screenshots", "anticheat", "ac-1-120.0-envelope-1.png"), 120.0)]
    assert server.player.deleted == [KEY]


@pytest.mark.asyncio
async def test_envelope_screenshot_none_still_disables_capture(wiring):
    listener = _make_listener({"detectors": {"envelope": {"screenshot": "none", "alert": True}}})
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server, _finding("envelope", "g exceeded"))
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []
    assert server.player.deleted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [
    {},
    {"detectors": {"injected_spawn": {"screenshot": "evidence"}}},
])
async def test_injected_spawn_burst_never_captures(wiring, config):
    listener = _make_listener(config)
    server = _QuietServer()
    for index in range(5):
        await _callback(listener, "onMissionEvent")(listener, server, {
            "time": 100.0 + index, "eventName": "S_EVENT_BIRTH", "initiator": {},
        })
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []
    assert server.player.deleted == []
    assert not any(alert.get("title") == "Anti-cheat: injected_spawn screenshot"
                   for alert in wiring["alerts"])


@pytest.mark.asyncio
async def test_invalid_screenshot_value_is_treated_as_none(wiring):
    listener = _make_listener(_detector_config(fuel="bogus"))
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server)
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []


@pytest.mark.asyncio
async def test_detector_screenshot_missing_player_logs_one_warning_and_spawns_no_task(wiring, caplog):
    listener = _make_listener(_detector_config(fuel="evidence"))
    server = FakeServer()
    with caplog.at_level(logging.WARNING, logger="tests.anticheat_screenshots"):
        await listener._maybe_capture_detector(
            server, UCID, "Ghost", _finding("fuel"), 120.0, 1)
        await listener._maybe_capture_detector(
            server, UCID, "Ghost", _finding("fuel"), 120.0, 1)
    messages = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING
                and "screenshot of Ghost" in record.getMessage()]
    assert messages == [
        f"Anticheat: fuel screenshot of Ghost ({UCID}) on {server.name} skipped: player not found"
    ]
    assert listener._state(server).capture_tasks == {}
    assert server.player.take_calls == []


@pytest.mark.asyncio
async def test_per_detector_independence_fuel_evidence_and_envelope_both_capture(wiring):
    listener = _make_listener(_detector_config(fuel="evidence", envelope="both"))
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server, _finding("fuel", "fuel rose"), mission_time=120.0)
    await _report_finding(listener, server, _finding("envelope", "g exceeded"),
                          mission_time=120.0)
    assert server.player.take_calls == [10, 10]
    assert len(wiring["screenshots"]) == 2
    assert {row[2] for row in wiring["screenshots"]} == {
        os.path.join("/srv/inst", "Screenshots", "anticheat", "ac-1-120.0-fuel-1.png"),
        os.path.join("/srv/inst", "Screenshots", "anticheat", "ac-1-120.0-envelope-2.png"),
    }
    envelope_alerts = [alert for alert in wiring["alerts"]
                       if alert.get("title") == "Anti-cheat: envelope screenshot"]
    assert len(envelope_alerts) == 1
    assert isinstance(envelope_alerts[0]["attachment"], discord.File)
    assert server.player.deleted == [KEY, KEY]


@pytest.mark.asyncio
async def test_detector_screenshot_respects_the_server_can_screenshot_gate(wiring):
    listener = _make_listener(_detector_config(fuel="evidence"))
    server = FakeServer(settings={"advanced": {}})
    await _connect(listener, server)

    await _report_finding(listener, server)
    assert server.player.take_calls == []
    assert wiring["screenshots"] == []


@pytest.mark.asyncio
async def test_detector_screenshot_alert_is_independent_of_alerts_enabled(wiring):
    listener = _make_listener({**_detector_config(fuel="alert"), "alerts": {"enabled": False}})
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server)
    assert [alert["title"] for alert in wiring["alerts"]] == ["Anti-cheat: fuel screenshot"]
    assert isinstance(wiring["alerts"][0]["attachment"], discord.File)


@pytest.mark.asyncio
async def test_detector_screenshot_alert_is_independent_of_the_detector_alert_flag(wiring):
    listener = _make_listener({"detectors": {"fuel": {"alert": False, "screenshot": "alert"}}})
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server)
    assert [alert["title"] for alert in wiring["alerts"]] == ["Anti-cheat: fuel screenshot"]


@pytest.mark.asyncio
async def test_detector_screenshot_alert_passes_channel_and_mention(wiring):
    listener = _make_listener({
        **_detector_config(fuel="alert"),
        "alerts": {"mention": False},
        "channel": CHANNEL,
    })
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server)
    screenshot_alerts = [alert for alert in wiring["alerts"]
                         if alert.get("title") == "Anti-cheat: fuel screenshot"]
    assert len(screenshot_alerts) == 1
    assert screenshot_alerts[0]["channel"] == CHANNEL
    assert screenshot_alerts[0]["mention"] is False


# ---------------------------------------------------------------- schema carries the block

def test_the_schema_declares_the_screenshots_block():
    from pathlib import Path
    from ruamel.yaml import YAML

    schema_path = Path(__file__).resolve().parent.parent / "plugins/anticheat/schemas/anticheat_schema.yaml"
    schema = YAML(typ="safe").load(schema_path.read_text(encoding="utf-8"))
    element = schema["schema;element_schema"]["mapping"]
    block = element["screenshots"]["mapping"]
    assert set(block) == {"takeoff", "channel"}
    takeoff = block["takeoff"]
    assert takeoff["type"] == "str"
    assert takeoff["nullable"] is False
    assert takeoff["enum"] == ["none", "evidence", "alert", "both"]
    assert takeoff["default"] == "evidence"
    assert takeoff["example"] == "evidence"
    assert "first takeoff in a connection session" in takeoff["desc"]
    assert "ac_screenshots" in takeoff["desc"]
    channel = block["channel"]
    assert channel["type"] == "int"
    assert channel["nullable"] is False
    assert channel["example"] == "1122334455667788"
    assert "takeoff screenshot alerts only" in channel["desc"]
    assert "top-level channel" in channel["desc"]


# ------------------------------------------------------------ listener: sampling and hit events

def _record_reports(listener) -> list[tuple[str, object, object]]:
    reports: list[tuple[str, object, object]] = []

    async def report(server, name, finding, mission_time):
        reports.append((name, finding, mission_time))

    listener._report = report
    return reports


def _sample_row(t: float, name: str = PLAYER, fuel: float = 0.5, uid: int = 1):
    speed = 250.0
    return [name, "FA-18C_hornet", fuel, 1.0, speed * t, 5000.0, 0.0, speed, 0.0, 0.0,
            uid, 1, 0]


@pytest.mark.asyncio
async def test_flatline_is_evaluated_with_five_rows_per_message():
    config = {
        "detectors": {"fuel_flatline": {"window_s": 60.0, "cooldown_s": 3600.0}},
    }
    listener = _make_listener(config)
    reports = _record_reports(listener)
    server = FakeServer()
    for t in range(61):
        rows = [_sample_row(float(t)) for _ in range(5)]
        await _callback(listener, "acSamples")(listener, server, {
            "command": "acSamples", "t": float(t), "rows": rows,
        })
    flatlines = [(name, finding) for name, finding, _ in reports
                 if finding.detector == "fuel_flatline"]
    assert len(flatlines) == 1
    assert flatlines[0][0] == PLAYER


def _teleport_row(t: float, x: float) -> list:
    row = _sample_row(t)
    row[4] = x
    row[7] = 0.0
    return row


@pytest.mark.asyncio
async def test_player_birth_resets_the_track_so_the_next_position_is_no_displacement():
    listener = _make_listener({})
    reports = _record_reports(listener)
    server = FakeServer()
    samples = _callback(listener, "acSamples")
    await samples(listener, server, {
        "command": "acSamples", "t": 0.0, "rows": [_teleport_row(0.0, 0.0)],
    })
    state = listener._state(server)
    assert PLAYER in state.detectors.tracks
    await _callback(listener, "onMissionEvent")(listener, server, {
        "eventName": "S_EVENT_BIRTH", "time": 0.1,
        "initiator": {"name": PLAYER, "type": "unit"},
    })
    assert PLAYER not in state.detectors.tracks
    assert not state.spawn.events, "a player birth is not an injected spawn"
    await samples(listener, server, {
        "command": "acSamples", "t": 0.2, "rows": [_teleport_row(0.2, 5000.0)],
    })
    assert reports == []


@pytest.mark.asyncio
@pytest.mark.parametrize("event_name", [
    "S_EVENT_DEAD", "S_EVENT_PILOT_DEAD",
    "S_EVENT_PLAYER_ENTER_UNIT", "S_EVENT_PLAYER_LEAVE_UNIT",
])
async def test_lifecycle_event_resets_the_track_so_the_next_position_is_no_displacement(event_name):
    listener = _make_listener({})
    reports = _record_reports(listener)
    server = FakeServer()
    samples = _callback(listener, "acSamples")
    await samples(listener, server, {
        "command": "acSamples", "t": 0.0, "rows": [_teleport_row(0.0, 0.0)],
    })
    state = listener._state(server)
    assert PLAYER in state.detectors.tracks
    await _callback(listener, "onMissionEvent")(listener, server, {
        "eventName": event_name, "time": 0.1,
        "initiator": {"name": PLAYER, "type": "unit"},
    })
    assert PLAYER not in state.detectors.tracks
    assert not state.spawn.events, "a lifecycle event is not an injected spawn"
    await samples(listener, server, {
        "command": "acSamples", "t": 0.2, "rows": [_teleport_row(0.2, 5000.0)],
    })
    assert reports == []


@pytest.mark.asyncio
@pytest.mark.parametrize("event_name", [
    "S_EVENT_DEAD", "S_EVENT_PILOT_DEAD",
    "S_EVENT_PLAYER_ENTER_UNIT", "S_EVENT_PLAYER_LEAVE_UNIT",
])
async def test_lifecycle_event_without_initiator_name_is_ignored(event_name):
    listener = _make_listener({})
    server = FakeServer()
    await _callback(listener, "onMissionEvent")(listener, server, {
        "eventName": event_name, "time": 0.1,
    })
    assert listener.states == {}, "an event without an initiator must not create state"


@pytest.mark.asyncio
@pytest.mark.parametrize("event_name", [
    "S_EVENT_BIRTH", "S_EVENT_DEAD", "S_EVENT_PILOT_DEAD",
    "S_EVENT_PLAYER_ENTER_UNIT", "S_EVENT_PLAYER_LEAVE_UNIT",
])
async def test_lifecycle_event_reset_does_not_create_state(event_name):
    listener = _make_listener({})
    server = FakeServer()
    await _callback(listener, "onMissionEvent")(listener, server, {
        "eventName": event_name, "time": 0.1,
        "initiator": {"name": PLAYER, "type": "unit"},
    })
    assert listener.states == {}


@pytest.mark.asyncio
async def test_connect_resets_the_player_track(wiring):
    listener = _make_listener({})
    server = FakeServer()
    await _callback(listener, "acSamples")(listener, server, {
        "command": "acSamples", "t": 0.0, "rows": [_teleport_row(0.0, 0.0)],
    })
    assert PLAYER in listener._state(server).detectors.tracks
    await _connect(listener, server)
    assert PLAYER not in listener._state(server).detectors.tracks


@pytest.mark.asyncio
async def test_disconnect_resets_the_player_track(wiring):
    listener = _make_listener({})
    server = FakeServer()
    await _callback(listener, "acSamples")(listener, server, {
        "command": "acSamples", "t": 0.0, "rows": [_teleport_row(0.0, 0.0)],
    })
    assert PLAYER in listener._state(server).detectors.tracks
    await _disconnect(listener, server)
    assert PLAYER not in listener._state(server).detectors.tracks


def _hit_event(event_name: str, weapon: str, target, distance: float = 1000.0,
               initiator: str = PLAYER, weapon_id: int | None = None) -> dict:
    weapon_payload: dict = {"name": weapon}
    if weapon_id is not None:
        weapon_payload["id"] = weapon_id
    data = {
        "eventName": event_name,
        "initiator": {"name": initiator},
        "weapon": weapon_payload,
    }
    if target is not None:
        data["target"] = target
    if event_name == "S_EVENT_HIT":
        data["distance"] = distance
    return data


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [
    {"type": "SCENERY", "unit_name": "Plant"},
    {"type": "STATIC", "unit_name": "Bunker"},
    {"type": "BASE", "unit_name": "Airbase"},
    {"type": "CARGO", "unit_name": "Truck"},
    None,
])
async def test_hits_that_are_not_unit_hits_are_ignored(target):
    listener = _make_listener({})
    reports = _record_reports(listener)
    server = FakeServer()
    await _callback(listener, "onMissionEvent")(listener, server, _hit_event(
        "S_EVENT_HIT", "AIM-120C", target))
    assert reports == []


@pytest.mark.asyncio
async def test_unit_hit_without_a_shot_is_reported():
    listener = _make_listener({"detectors": {"hit_without_shot": {"restart_grace_s": 0}}})
    reports = _record_reports(listener)
    server = FakeServer()
    await _callback(listener, "onMissionEvent")(listener, server, _hit_event(
        "S_EVENT_HIT", "AIM-120C", {"type": "UNIT", "name": "Target"}))
    assert [finding.detector for _, finding, _ in reports] == ["hit_without_shot"]


@pytest.mark.asyncio
async def test_hit_without_shot_evidence_carries_the_hit_event_mission_time(wiring):
    listener = _make_listener({"detectors": {"hit_without_shot": {"restart_grace_s": 0}}})
    server = FakeServer()
    await _connect(listener, server)
    hit = _hit_event("S_EVENT_HIT", "AIM-120C", {"type": "UNIT", "name": "Target"})
    hit["time"] = 123.5
    await _callback(listener, "onMissionEvent")(listener, server, hit)
    evidence = [row for row in wiring["evidence"] if row[1] == "hit_without_shot"]
    assert len(evidence) == 1
    assert evidence[0][3] == 123.5


@pytest.mark.asyncio
async def test_unit_hit_with_a_matching_shot_is_silent():
    listener = _make_listener({})
    reports = _record_reports(listener)
    server = FakeServer()
    await _callback(listener, "onMissionEvent")(listener, server, _hit_event(
        "S_EVENT_SHOT", "AIM-120C", {"type": "SCENERY", "unit_name": "Plant"}))
    for _ in range(3):
        await _callback(listener, "onMissionEvent")(listener, server, _hit_event(
            "S_EVENT_HIT", "AIM-120C", {"type": "UNIT", "name": "Target"}))
    assert reports == []


@pytest.mark.asyncio
async def test_unit_hit_weapon_id_matches_a_differently_named_shot():
    listener = _make_listener({"detectors": {"hit_without_shot": {"restart_grace_s": 0}}})
    reports = _record_reports(listener)
    server = FakeServer()
    await _callback(listener, "onMissionEvent")(listener, server, _hit_event(
        "S_EVENT_SHOT", "AIM_120C", None, weapon_id=101))
    await _callback(listener, "onMissionEvent")(listener, server, _hit_event(
        "S_EVENT_HIT", "SomethingElse", {"type": "UNIT", "name": "Target"}, weapon_id=101))
    assert reports == []


@pytest.mark.asyncio
async def test_unit_hit_passes_the_weapon_ids_to_the_finding():
    listener = _make_listener({"detectors": {"hit_without_shot": {"restart_grace_s": 0}}})
    reports = _record_reports(listener)
    server = FakeServer()
    await _callback(listener, "onMissionEvent")(listener, server, _hit_event(
        "S_EVENT_HIT", "AIM-9X", {"type": "UNIT", "name": "Target"}, weapon_id=202))
    assert [finding.detector for _, finding, _ in reports] == ["hit_without_shot"]
    finding = reports[0][1]
    assert finding.measured["weapon_id"] == 202
    assert finding.measured["shot_weapon_ids"] == []
    assert finding.measured["shots_in_window"] == []


@pytest.mark.asyncio
async def test_shot_five_minutes_before_the_hit_is_silent(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(listener_mod.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr("plugins.anticheat.detectors.time.monotonic", lambda: clock["now"])
    listener = _make_listener({"detectors": {"hit_without_shot": {"restart_grace_s": 0}}})
    reports = _record_reports(listener)
    server = FakeServer()
    shot = _hit_event("S_EVENT_SHOT", "AIM-54C", None, weapon_id=101)
    shot["time"] = 10.0
    await _callback(listener, "onMissionEvent")(listener, server, shot)

    clock["now"] = 1300.0
    hit = _hit_event("S_EVENT_HIT", "AIM-54C", {"type": "UNIT", "name": "Target"},
                     distance=2500.0, weapon_id=202)
    hit["time"] = 310.0
    await _callback(listener, "onMissionEvent")(listener, server, hit)

    assert reports == []


@pytest.mark.asyncio
async def test_hit_without_any_shot_has_a_null_last_shot_and_hit_event(monkeypatch):
    import json

    clock = {"now": 1000.0}
    monkeypatch.setattr(listener_mod.time, "monotonic", lambda: clock["now"])
    listener = _make_listener({"detectors": {"hit_without_shot": {"restart_grace_s": 0}}})
    reports = _record_reports(listener)
    server = FakeServer()
    hit = _hit_event("S_EVENT_HIT", "AIM-120C", {"type": "UNIT", "name": "Target"},
                     distance=1200.0, weapon_id=303)
    await _callback(listener, "onMissionEvent")(listener, server, hit)

    assert [finding.detector for _, finding, _ in reports] == ["hit_without_shot"]
    measured = reports[0][1].measured
    assert measured["last_shot"] is None
    assert measured["hit_event"] == hit
    json.dumps(measured, allow_nan=False)


# ---------------------------------------------------- listener: unlimited-weapons plumbing

def _ammo_block(uid: int, in_air: int, entries: list[dict]) -> dict:
    return {"name": PLAYER, "uid": uid, "in_air": in_air, "list": entries}


def _aim9x(count: int) -> dict:
    return {"typeName": "weapons.missiles.AIM_9X", "category": 4, "count": count}


def _aim120(count: int) -> dict:
    return {"typeName": "weapons.missiles.AIM_120C", "category": 4, "count": count}


@pytest.mark.asyncio
async def test_ac_samples_with_an_ammo_block_feeds_the_weapons_detector():
    listener = _make_listener(
        {"detectors": {"unlimited_weapons": {"warmup_s": 0}}})
    reports = _record_reports(listener)
    server = FakeServer()
    listener._state(server).sampling_sent = True
    callback = _callback(listener, "acSamples")
    await callback(listener, server, {
        "command": "acSamples", "t": 1.0, "rows": [],
        "ammo": [_ammo_block(11, 0, [_aim9x(2)])],
    })
    assert reports == []

    await callback(listener, server, {
        "command": "acSamples", "t": 2.0, "rows": [],
        "ammo": [_ammo_block(11, 1, [_aim9x(2)])],
    })
    assert reports == []

    await callback(listener, server, {
        "command": "acSamples", "t": 30.0,
        "rows": [_sample_row(30.0, uid=11)],
        "ammo": [_ammo_block(11, 1, [_aim9x(3)])],
    })
    assert len(reports) == 1
    name, finding, mission_time = reports[0]
    assert name == PLAYER
    assert finding.detector == "unlimited_weapons"
    assert finding.severity == "critical"
    assert "rose from 2 to 3" in finding.detail
    assert mission_time == 30.0


@pytest.mark.asyncio
async def test_shot_event_is_forwarded_to_the_weapons_detector():
    listener = _make_listener({})
    server = FakeServer()
    listener._state(server).sampling_sent = True
    await _callback(listener, "acSamples")(listener, server, {
        "command": "acSamples", "t": 1.0, "rows": [],
        "ammo": [_ammo_block(11, 0, [_aim9x(2)])],
    })
    await _callback(listener, "onMissionEvent")(listener, server, {
        "eventName": "S_EVENT_SHOT", "time": 5.0,
        "initiator": {"name": PLAYER},
        "weapon": {"name": "weapons.missiles.AIM_9X"},
    })
    state = listener._state(server)
    assert len(state.ledger.shots[PLAYER]) == 1
    assert state.weapons.players[PLAYER].shots == {"weapons.missiles.AIM_9X": 1}


@pytest.mark.asyncio
async def test_a_shot_beyond_the_carry_raises_a_recorded_weapons_finding():
    listener = _make_listener({})
    reports = _record_reports(listener)
    server = FakeServer()
    listener._state(server).sampling_sent = True
    await _callback(listener, "acSamples")(listener, server, {
        "command": "acSamples", "t": 1.0, "rows": [],
        "ammo": [_ammo_block(11, 0, [_aim9x(2)])],
    })
    event = _callback(listener, "onMissionEvent")
    for second in range(3):
        await event(listener, server, {
            "eventName": "S_EVENT_SHOT", "time": 5.0 + second,
            "initiator": {"name": PLAYER},
            "weapon": {"name": "weapons.missiles.AIM_9X"},
        })
    weapons = [(name, finding, mission_time) for name, finding, mission_time in reports
               if finding.detector == "unlimited_weapons"]
    assert len(weapons) == 1
    assert weapons[0][0] == PLAYER
    assert weapons[0][1].measured == {
        "weapon": "weapons.missiles.AIM_9X", "shots": 3, "carried": 2,
        "carried_by_weapon": {"weapons.missiles.AIM_9X": 2},
        "baseline_entries": [{"weapon": "weapons.missiles.AIM_9X", "count": 2}],
    }
    assert weapons[0][2] == 7.0


@pytest.mark.asyncio
async def test_first_ac_samples_after_a_bot_restart_requests_start_sampling_once():
    listener = _make_listener({})
    server = FakeServer()
    state = listener._state(server)
    assert state.sampling_sent is False
    callback = _callback(listener, "acSamples")
    await callback(listener, server, {"command": "acSamples", "t": 1.0, "rows": []})
    assert [message["command"] for message in server.sent] == ["startSampling"]
    assert state.sampling_sent is True

    await callback(listener, server, {"command": "acSamples", "t": 2.0, "rows": []})
    assert len(server.sent) == 1, "startSampling is requested once per listener state"


@pytest.mark.asyncio
async def test_ammo_snapshots_inside_the_resync_window_are_ignored(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(listener_mod.time, "monotonic", lambda: clock["now"])
    listener = _make_listener({"detectors": {"unlimited_weapons": {"warmup_s": 0}}})
    reports = _record_reports(listener)
    server = FakeServer()
    callback = _callback(listener, "acSamples")

    # the first acSamples after a bot restart sends startSampling; its ammo block is pre-resync
    await callback(listener, server, {
        "command": "acSamples", "t": 1.0, "rows": [],
        "ammo": [_ammo_block(11, 1, [_aim9x(4)])],
    })
    state = listener._state(server)
    assert len(server.sent) == 1
    assert state.ammo == {}

    clock["now"] = 1002.9
    await callback(listener, server, {
        "command": "acSamples", "t": 2.0, "rows": [],
        "ammo": [_ammo_block(11, 1, [_aim9x(9)])],
    })
    assert state.ammo == {}, "snapshots inside the 3 s window must not become a baseline"
    assert reports == []

    clock["now"] = 1003.0
    await callback(listener, server, {
        "command": "acSamples", "t": 3.0, "rows": [],
        "ammo": [_ammo_block(11, 1, [_aim9x(2), _aim120(4)])],
    })
    assert state.ammo[PLAYER]["counts"] == {
        "weapons.missiles.AIM_9X": {"category": 4, "count": 2},
        "weapons.missiles.AIM_120C": {"category": 4, "count": 4},
    }
    assert reports == []

    clock["now"] = 1020.0
    await callback(listener, server, {
        "command": "acSamples", "t": 20.0, "rows": [_sample_row(20.0, uid=11)],
        "ammo": [_ammo_block(11, 1, [_aim9x(3), _aim120(4)])],
    })
    weapons = [(name, finding) for name, finding, _ in reports
               if finding.detector == "unlimited_weapons"]
    assert len(weapons) == 1
    assert "rose from 2 to 3" in weapons[0][1].detail


@pytest.mark.asyncio
async def test_legacy_delta_payload_after_the_baseline_does_not_raise_a_bogus_rise():
    listener = _make_listener({"detectors": {"unlimited_weapons": {"warmup_s": 0}}})
    reports = _record_reports(listener)
    server = FakeServer()
    listener._state(server).sampling_sent = True
    callback = _callback(listener, "acSamples")

    await callback(listener, server, {
        "command": "acSamples", "t": 1.0, "rows": [],
        "ammo": [_ammo_block(11, 1, [_aim9x(2), _aim120(4)])],
    })
    assert reports == []

    # a legacy sampler ships only the weapon it considered changed
    await callback(listener, server, {
        "command": "acSamples", "t": 3.0, "rows": [],
        "ammo": [_ammo_block(11, 1, [_aim9x(2)])],
    })
    assert reports == [], "a one-weapon delta must not be read as an ammo rise"

    await callback(listener, server, {
        "command": "acSamples", "t": 5.0, "rows": [],
        "ammo": [_ammo_block(11, 1, [_aim9x(2), _aim120(4)])],
    })
    assert reports == [], "the full snapshot equal to the baseline raises nothing"


def test_ammo_snapshot_replaces_the_stored_counts_wholesale():
    listener = _make_listener({})
    server = FakeServer()
    state = listener._state(server)
    listener._ammo_snapshots(state, {
        "ammo": [_ammo_block(11, 1, [_aim9x(2), _aim120(4)])],
    })
    listener._ammo_snapshots(state, {
        "ammo": [_ammo_block(11, 1, [_aim9x(5)])],
    })
    assert state.ammo[PLAYER]["counts"] == {
        "weapons.missiles.AIM_9X": {"category": 4, "count": 5},
    }, "a full snapshot replaces the stored loadout instead of merging entries"


def test_ammo_snapshots_sum_duplicate_type_name_entries():
    listener = _make_listener({})
    server = FakeServer()
    state = listener._state(server)
    snapshots = listener._ammo_snapshots(state, {
        "ammo": [_ammo_block(11, 1, [_aim9x(8), _aim9x(8)])],
    })
    assert state.ammo[PLAYER]["counts"] == {
        "weapons.missiles.AIM_9X": {"category": 4, "count": 16},
    }
    assert snapshots[0][3] == [
        {"typeName": "weapons.missiles.AIM_9X", "category": 4, "count": 16},
    ]


def test_ammo_snapshot_with_a_missing_list_leaves_the_stored_loadout_alone():
    listener = _make_listener({})
    server = FakeServer()
    state = listener._state(server)
    listener._ammo_snapshots(state, {
        "ammo": [_ammo_block(11, 1, [_aim9x(2), _aim120(4)])],
    })
    snapshots = listener._ammo_snapshots(state, {
        "ammo": [{"name": PLAYER, "uid": 11, "in_air": 1}],
    })
    assert snapshots == []
    assert state.ammo[PLAYER]["counts"] == {
        "weapons.missiles.AIM_9X": {"category": 4, "count": 2},
        "weapons.missiles.AIM_120C": {"category": 4, "count": 4},
    }


# ------------------------------------------------------- configurable alert channel (3 paths)

CHANNEL = 1122334455667788


class _QuietServer(FakeServer):
    def get_active_players(self):
        return []


def _with_channel(config: dict, value) -> dict:
    return {**config, "channel": value}


def _with_screenshot_channel(config: dict, value) -> dict:
    return {**config, "screenshots": {**config.get("screenshots", {}), "channel": value}}


def _suspicious(listener, server) -> None:
    asyncio.run(listener._report(
        server, PLAYER, Finding(detector="fuel", severity="critical", detail="fuel detail"), 12.5))


def _spawn(listener, server) -> None:
    for index in range(5):
        asyncio.run(listener._on_unattributed_birth(server, {
            "time": 100.0 + index, "eventName": "S_EVENT_BIRTH", "initiator": {},
        }))


@pytest.mark.asyncio
async def test_takeoff_screenshot_alert_passes_the_configured_channel(wiring):
    listener = _make_listener(_with_channel(_config("alert"), CHANNEL))
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    assert wiring["alerts"][0]["channel"] == CHANNEL
    assert wiring["alerts"][0]["message"] == (
        f"Player {PLAYER} ({UCID}) on {server.name} took off.\n"
        f"Logged for review — nothing was sanctioned."
    )


@pytest.mark.asyncio
async def test_takeoff_screenshot_alert_passes_no_channel_when_absent(wiring):
    listener = _make_listener(_config("alert"))
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    assert wiring["alerts"][0]["channel"] is None


SCREENSHOT_CHANNEL = 9988776655443322


@pytest.mark.asyncio
async def test_takeoff_screenshot_alert_uses_the_screenshots_channel_over_the_top_level(wiring):
    listener = _make_listener(_with_screenshot_channel(
        _with_channel(_config("alert"), CHANNEL), SCREENSHOT_CHANNEL))
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    assert wiring["alerts"][0]["channel"] == SCREENSHOT_CHANNEL
    assert wiring["alerts"][0]["channel"] != CHANNEL


@pytest.mark.asyncio
async def test_takeoff_screenshot_alert_without_a_screenshots_channel_keeps_the_top_level(wiring):
    listener = _make_listener(_with_channel(
        _with_screenshot_channel(_config("alert"), None), CHANNEL))
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    assert wiring["alerts"][0]["channel"] == CHANNEL


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [0, -5, "1122334455667788", True])
async def test_invalid_screenshots_channel_warns_once_and_falls_back_to_the_top_level(
        wiring, caplog, bad):
    listener = _make_listener(_with_screenshot_channel(
        _with_channel(_config("alert"), CHANNEL), bad))
    server = FakeServer()
    await _connect(listener, server)
    with caplog.at_level(logging.WARNING, logger="tests.anticheat_screenshots"):
        assert listener._screenshot_channel(server) == CHANNEL
        assert listener._screenshot_channel(server) == CHANNEL
        await _takeoff(listener, server)

    assert wiring["alerts"][0]["channel"] == CHANNEL
    warnings = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING
                and "screenshots.channel" in record.getMessage()]
    assert len(warnings) == 1
    assert server.name in warnings[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [0, -5, "1122334455667788", True])
async def test_invalid_screenshots_channel_without_a_top_level_falls_back_to_none(
        wiring, caplog, bad):
    listener = _make_listener(_with_screenshot_channel(_config("alert"), bad))
    server = FakeServer()
    await _connect(listener, server)
    with caplog.at_level(logging.WARNING, logger="tests.anticheat_screenshots"):
        await _takeoff(listener, server)

    assert wiring["alerts"][0]["channel"] is None
    assert len([record for record in caplog.records
                if record.levelno == logging.WARNING
                and "screenshots.channel" in record.getMessage()]) == 1


@pytest.mark.asyncio
async def test_detector_screenshot_alert_ignores_the_screenshots_channel(wiring):
    listener = _make_listener({
        **_detector_config(fuel="alert"),
        "channel": CHANNEL,
        "screenshots": {"channel": SCREENSHOT_CHANNEL},
    })
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server)
    screenshot_alerts = [alert for alert in wiring["alerts"]
                         if alert.get("title") == "Anti-cheat: fuel screenshot"]
    assert len(screenshot_alerts) == 1
    assert screenshot_alerts[0]["channel"] == CHANNEL


def test_suspicious_activity_alert_ignores_the_screenshots_channel(wiring):
    listener = _make_listener({
        "channel": CHANNEL,
        "screenshots": {"channel": SCREENSHOT_CHANNEL},
    })
    _suspicious(listener, FakeServer())

    assert len(wiring["alerts"]) == 1
    assert wiring["alerts"][0]["channel"] == CHANNEL


def test_suspicious_activity_alert_passes_the_configured_channel(wiring):
    listener = _make_listener(_with_channel({}, CHANNEL))
    server = FakeServer()
    _suspicious(listener, server)

    assert len(wiring["alerts"]) == 1
    assert wiring["alerts"][0]["channel"] == CHANNEL
    assert wiring["alerts"][0]["message"] == (
        f"Player {PLAYER} ({UCID}) on {server.name}\n"
        f"fuel: fuel detail\n"
        f"Logged for review — nothing was sanctioned."
    )


def test_suspicious_activity_alert_passes_no_channel_when_absent(wiring):
    listener = _make_listener({})
    _suspicious(listener, FakeServer())

    assert wiring["alerts"][0]["channel"] is None


def test_injected_spawn_alert_passes_the_configured_channel(wiring):
    listener = _make_listener(_with_channel({}, CHANNEL))
    server = _QuietServer()
    _spawn(listener, server)

    assert len(wiring["alerts"]) == 1
    assert wiring["alerts"][0]["channel"] == CHANNEL
    assert wiring["alerts"][0]["message"] == (
        f"5 objects were born on {server.name} within 10 s of each other with no initiator — "
        f"they were created outside the mission.\n"
        f"Mission time: 104.0s\n"
        f"Connected accounts in no aircraft (candidates only, not proof): "
        f"no connected account was in no aircraft at that moment\n"
        f"Logged for review — nothing was sanctioned and no player is accused."
    )


def test_injected_spawn_alert_passes_no_channel_when_absent(wiring):
    listener = _make_listener({})
    _spawn(listener, _QuietServer())

    assert wiring["alerts"][0]["channel"] is None


@pytest.mark.asyncio
async def test_takeoff_screenshot_alert_mention_false_posts_without_ping(wiring):
    listener = _make_listener({**_config("alert"), "alerts": {"mention": False}})
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    assert len(wiring["alerts"]) == 1
    assert wiring["alerts"][0]["mention"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("alerts", [{}, {"mention": True}])
async def test_takeoff_screenshot_alert_mention_defaults_to_true(wiring, alerts):
    listener = _make_listener({**_config("alert"), "alerts": alerts})
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    assert wiring["alerts"][0]["mention"] is True


@pytest.mark.parametrize("bad", [0, -5, "1122334455667788", True, 12.5, []])
def test_an_invalid_channel_value_is_ignored_with_a_debug_log(wiring, caplog, bad):
    listener = _make_listener(_with_channel({}, bad))
    server = FakeServer()
    with caplog.at_level(logging.DEBUG, logger="tests.anticheat_screenshots"):
        _suspicious(listener, server)

    assert wiring["alerts"][0]["channel"] is None
    assert any("ignoring invalid alert channel" in record.getMessage()
               for record in caplog.records)
    assert any(record.levelno == logging.DEBUG and "ignoring invalid alert channel"
               in record.getMessage() for record in caplog.records)


# ---------------------------------------- write order: players row before the FK children

class _RecordingCursor:
    def __init__(self, statements: list[tuple[str, tuple]]):
        self.statements = statements
        self.rowcount = 0

    async def execute(self, sql, params=None):
        statement = " ".join(str(sql).split())
        self.statements.append((statement, tuple(params or ())))
        self.rowcount = 0
        return self

    async def fetchone(self):
        if self.statements and self.statements[-1][0].startswith("INSERT") \
                and "RETURNING id" in self.statements[-1][0]:
            return (7,)
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _RecordingConnection:
    def __init__(self, statements: list[tuple[str, tuple]]):
        self.statements = statements

    def cursor(self):
        return _RecordingCursor(self.statements)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _RecordingPool:
    """Records every (statement, params) pair an anticheat write executes."""

    def __init__(self):
        self.statements: list[tuple[str, tuple]] = []

    def connection(self):
        return _RecordingConnection(self.statements)


def _position(statements: list[tuple[str, tuple]], prefix: str) -> int:
    for index, (statement, _params) in enumerate(statements):
        if statement.startswith(prefix):
            return index
    raise AssertionError(f"no statement starting with {prefix!r}: "
                         f"{[statement for statement, _ in statements]}")


@pytest.mark.asyncio
async def test_open_session_creates_the_players_row_before_the_session():
    pool = _RecordingPool()
    session_id = await writes.open_session(pool, "Gotland", "ucid-1", "mission", name="Falcon-7")

    assert session_id == 7
    players = _position(pool.statements, "INSERT INTO players")
    assert players < _position(pool.statements, "INSERT INTO ac_sessions")
    statement, params = pool.statements[players]
    assert "ON CONFLICT (ucid) DO NOTHING" in statement
    assert params == ("ucid-1", "Falcon-7")


@pytest.mark.asyncio
async def test_open_session_without_a_name_falls_back_to_the_ucid():
    pool = _RecordingPool()
    await writes.open_session(pool, "Gotland", "ucid-1", "mission")

    statement, params = pool.statements[_position(pool.statements, "INSERT INTO players")]
    assert "ON CONFLICT (ucid) DO NOTHING" in statement
    assert params == ("ucid-1", "ucid-1")


@pytest.mark.asyncio
async def test_ensure_session_creates_the_players_row_before_the_session():
    pool = _RecordingPool()
    await writes.ensure_session(pool, "Gotland", "ucid-1", "mission")

    assert (_position(pool.statements, "INSERT INTO players")
            < _position(pool.statements, "INSERT INTO ac_sessions"))


@pytest.mark.asyncio
async def test_open_flag_creates_the_players_row_before_the_flag():
    pool = _RecordingPool()
    await writes.open_flag(pool, "ucid-1", 7, "critical", 1.0, "detail")

    players = _position(pool.statements, "INSERT INTO players")
    assert players < _position(pool.statements, "INSERT INTO ac_flags")
    statement, params = pool.statements[players]
    assert "ON CONFLICT (ucid) DO NOTHING" in statement
    assert params == ("ucid-1", "ucid-1")


# --------------------------------------------------------- finding alert action buttons


def _button_ids(view) -> list[str]:
    return [item.custom_id for item in view.children]


@pytest.mark.asyncio
async def test_detector_alert_carries_the_three_finding_buttons(wiring):
    listener = _make_listener({})
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server)

    alerts = [alert for alert in wiring["alerts"]
              if alert.get("title") == "Anti-cheat: suspicious activity"]
    assert len(alerts) == 1
    view = alerts[0].get("view")
    assert view is not None
    assert view.timeout is None
    assert _button_ids(view) == [
        f"ac:dismiss:{FLAG_ID}",
        f"ac:watch:{FLAG_ID}:{UCID}",
        f"ac:ban:{FLAG_ID}:{UCID}",
    ]
    assert [item.label for item in view.children] == ["Dismiss", "Watch", "Ban"]
    assert [item.style for item in view.children] == [
        discord.ButtonStyle.secondary,
        discord.ButtonStyle.primary,
        discord.ButtonStyle.danger,
    ]


@pytest.mark.asyncio
async def test_detector_screenshot_alert_carries_the_three_finding_buttons(wiring):
    listener = _make_listener(_detector_config(fuel="alert"))
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server)

    alerts = [alert for alert in wiring["alerts"]
              if alert.get("title") == "Anti-cheat: fuel screenshot"]
    assert len(alerts) == 1
    view = alerts[0].get("view")
    assert view is not None
    assert _button_ids(view) == [
        f"ac:dismiss:{FLAG_ID}",
        f"ac:watch:{FLAG_ID}:{UCID}",
        f"ac:ban:{FLAG_ID}:{UCID}",
    ]


@pytest.mark.asyncio
async def test_takeoff_screenshot_alert_carries_no_buttons(wiring):
    listener = _make_listener(_config("alert"))
    server = FakeServer()
    await _connect(listener, server)

    await _takeoff(listener, server)

    assert len(wiring["alerts"]) == 1
    assert wiring["alerts"][0].get("view") is None


def test_injected_spawn_alert_carries_no_buttons(wiring):
    listener = _make_listener({})
    _spawn(listener, _QuietServer())

    assert len(wiring["alerts"]) == 1
    assert wiring["alerts"][0].get("view") is None


@pytest.mark.asyncio
async def test_a_finding_without_an_id_raises_no_buttons(wiring):
    wiring["flag_id"] = None
    listener = _make_listener({})
    server = FakeServer()
    await _connect(listener, server)

    await _report_finding(listener, server)

    alerts = [alert for alert in wiring["alerts"]
              if alert.get("title") == "Anti-cheat: suspicious activity"]
    assert len(alerts) == 1
    assert alerts[0].get("view") is None


# --------------------------------------------------------- screenshot trigger metadata

@pytest.mark.asyncio
async def test_a_takeoff_screenshot_is_stored_with_kind_takeoff(wiring):
    listener = _make_listener(_config("evidence"))
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)

    assert wiring["screenshot_kind"] == [("takeoff", None)]


@pytest.mark.asyncio
async def test_a_detector_screenshot_is_stored_with_its_evidence_id(wiring):
    listener = _make_listener(_detector_config(fuel="evidence"))
    server = FakeServer()
    await _connect(listener, server)
    await _report_finding(listener, server, _finding("fuel", "fuel rose"), mission_time=120.0)

    assert wiring["screenshot_kind"] == [("detector", 1)]


@pytest.mark.asyncio
async def test_mixed_takeoff_and_detector_screenshots_record_their_own_kinds(wiring):
    listener = _make_listener({**_config("evidence"), **_detector_config(fuel="evidence")})
    server = FakeServer()
    await _connect(listener, server)
    await _takeoff(listener, server)
    await _report_finding(listener, server, _finding("fuel", "fuel rose"), mission_time=120.0)

    assert wiring["screenshot_kind"] == [("takeoff", None), ("detector", 1)]
