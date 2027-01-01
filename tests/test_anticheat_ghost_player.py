"""Ghost-player liveness: the fuel flatline needs a moving aircraft, not just flat fuel.

A client that drops leaves its unit behind: the server still lists the player and the unit
still reports constant fuel and in_air, but its position never changes. These pins drive the
real ``acSamples``/``onPlayerStop`` handlers with the ``writes`` calls monkeypatched.
"""
from __future__ import annotations

import asyncio
import logging
import types

import pytest

from core.services.registry import ServiceRegistry
from plugins.anticheat import writes
from plugins.anticheat.listener import AnticheatEventListener

PLAYER = "KFC"
TYPE = "F-16C_50"
UID = 4242
FUEL = 0.30  # constant above the 0.05 glide floor


def _row(t: float, *, x: float, fuel: float = FUEL, uid: int = UID, in_air: int = 1) -> list:
    return [PLAYER, TYPE, fuel, 1.0, x, 5000.0, 0.0, 250.0, 0.0, 0.0,
            uid, in_air, 0]


@pytest.fixture
def wiring(monkeypatch):
    calls = {"evidence": [], "flags": [], "alerts": []}

    async def ensure_session(apool, server_name, ucid, mission_name):
        return 7

    async def record_evidence(apool, session_id, finding, mission_time, evidence_ref=None):
        calls["evidence"].append((finding.detector, finding.severity, mission_time))
        return len(calls["evidence"])

    async def open_flag(apool, ucid, session_id, severity, score, note):
        calls["flags"].append((ucid, session_id, severity, score, note))

    async def record_incident(apool, server_name, finding, mission_time, payload=None):
        return 0

    async def alert(**kwargs):
        calls["alerts"].append(kwargs)
        return True

    monkeypatch.setattr(writes, "ensure_session", ensure_session)
    monkeypatch.setattr(writes, "record_evidence", record_evidence)
    monkeypatch.setattr(writes, "open_flag", open_flag)
    monkeypatch.setattr(writes, "record_incident", record_incident)
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_: types.SimpleNamespace(alert=alert))
    return calls


def _make_listener(config: dict | None = None) -> AnticheatEventListener:
    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = logging.getLogger("tests.anticheat")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(
        get_config=lambda server=None, **kwargs: config or {})
    return listener


def _server(name: str = "Gotland") -> types.SimpleNamespace:
    sent: list[dict] = []
    server = types.SimpleNamespace(name=name, current_mission=None, sent=sent,
                                   settings={"advanced": {}})

    async def send_to_dcs(message: dict) -> None:
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    server.get_player = lambda name=None: types.SimpleNamespace(ucid="ucid-1", name=name)
    server.get_active_players = lambda: []
    return server


def _samples(listener, server, t: float, x: float) -> None:
    state = listener._state(server)
    state.sampling_sent = True
    state.ammo_resync_until = 0.0
    data = {"command": "acSamples", "t": t, "rows": [_row(t, x=x)]}
    asyncio.run(AnticheatEventListener.acSamples.callback(listener, server, data))


def _drive(listener, server, x_at, start: float = 0.0, stop: float = 70.0) -> None:
    t = start
    while t <= stop + 1e-9:
        _samples(listener, server, round(t, 3), x_at(t))
        t += 0.2


def test_frozen_ghost_with_constant_fuel_produces_no_flatline(wiring):
    listener = _make_listener()
    server = _server()
    _drive(listener, server, lambda t: 100.0)          # position never moves
    assert wiring["evidence"] == []
    assert wiring["alerts"] == []


def test_moving_aircraft_with_constant_fuel_is_still_flagged(wiring):
    listener = _make_listener()
    server = _server()
    _drive(listener, server, lambda t: 250.0 * t)      # the original cheat keeps flying
    assert [entry[0] for entry in wiring["evidence"]] == ["fuel_flatline"]


def test_on_player_stop_drops_the_player_track(wiring):
    listener = _make_listener()
    server = _server()
    _samples(listener, server, 0.0, 0.0)
    state = listener._state(server)
    assert PLAYER in state.detectors.tracks
    asyncio.run(AnticheatEventListener.onPlayerStop.callback(
        listener, server, {"id": 2, "name": PLAYER, "ucid": "ucid-1", "active": False}))
    assert PLAYER not in state.detectors.tracks


def test_on_player_stop_without_a_known_player_creates_no_state(wiring):
    listener = _make_listener()
    server = _server()
    asyncio.run(AnticheatEventListener.onPlayerStop.callback(
        listener, server, {"id": 2, "name": PLAYER, "ucid": "ucid-1", "active": False}))
    assert listener.states == {}
