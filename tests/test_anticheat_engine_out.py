"""Engine-out awareness: S_EVENT_ENGINE_SHUTDOWN/STARTUP suppress the fuel flatline.

The listener pins drive the real ``acSamples``/``onMissionEvent``/``onMissionLoadEnd``
handlers with the ``writes`` calls monkeypatched and module-level state reset, so the
engine events are parsed from the DCS payload shape and routed by unit id.
"""
from __future__ import annotations

import asyncio
import logging
import types

import pytest

from core.services.registry import ServiceRegistry
from plugins.anticheat import writes
from plugins.anticheat.listener import AnticheatEventListener

PLAYER = "Pilot"
TYPE = "F-16C_50"
UID = 4242
FUEL = 0.30  # residual fuel above the 0.05 glide floor; constant while gliding


def _row(t: float, fuel: float = FUEL, uid: int = UID, in_air: int = 1) -> list:
    return [PLAYER, TYPE, fuel, 1.0, 250.0 * t, 5000.0, 0.0, 250.0, 0.0, 0.0,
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


def _samples(listener, server, t: float, fuel: float = FUEL, uid: int = UID,
             in_air: int = 1) -> None:
    state = listener._state(server)
    state.sampling_sent = True
    state.ammo_resync_until = 0.0
    data = {"command": "acSamples", "t": t, "rows": [_row(t, fuel, uid, in_air)]}
    asyncio.run(AnticheatEventListener.acSamples.callback(listener, server, data))


def _engine_event(listener, server, event_name: str, t: float, uid: int = UID) -> None:
    data = {
        "eventName": event_name,
        "time": t,
        "initiator": {"name": PLAYER, "unit": {"id_": uid}},
        "unit_type": TYPE,
    }
    asyncio.run(AnticheatEventListener.onMissionEvent.callback(listener, server, data))


def _drive(listener, server, start: float, stop: float, uid: int = UID) -> None:
    t = start
    while t <= stop + 1e-9:
        _samples(listener, server, round(t, 3), uid=uid)
        t += 0.2


# --------------------------------------------------------------- listener pins

def test_shutdown_in_air_suppresses_the_fuel_flatline_on_residual_fuel(wiring):
    listener = _make_listener()
    server = _server()
    _engine_event(listener, server, "S_EVENT_ENGINE_SHUTDOWN", 5.0)
    _drive(listener, server, 0.0, 70.0)
    assert [entry[0] for entry in wiring["evidence"]] == []
    assert wiring["alerts"] == []


def test_relight_restores_the_flatline_only_after_a_fresh_window(wiring):
    listener = _make_listener()
    server = _server()
    _engine_event(listener, server, "S_EVENT_ENGINE_SHUTDOWN", 5.0)
    _drive(listener, server, 0.0, 65.0)
    assert wiring["evidence"] == []
    _engine_event(listener, server, "S_EVENT_ENGINE_STARTUP", 65.0)
    _drive(listener, server, 65.2, 95.0)
    assert wiring["evidence"] == []
    _drive(listener, server, 95.2, 131.0)
    assert [entry[0] for entry in wiring["evidence"]] == ["fuel_flatline"]


def test_second_engine_shutdown_and_single_startup_clears_the_out_state(wiring):
    listener = _make_listener()
    server = _server()
    _engine_event(listener, server, "S_EVENT_ENGINE_SHUTDOWN", 5.0)
    _engine_event(listener, server, "S_EVENT_ENGINE_SHUTDOWN", 6.0)
    _drive(listener, server, 0.0, 70.0)
    assert wiring["evidence"] == []
    _engine_event(listener, server, "S_EVENT_ENGINE_STARTUP", 70.0)
    _drive(listener, server, 70.2, 131.0)
    assert [entry[0] for entry in wiring["evidence"]] == ["fuel_flatline"]


def test_death_event_clears_engine_out(wiring):
    listener = _make_listener()
    server = _server()
    _engine_event(listener, server, "S_EVENT_ENGINE_SHUTDOWN", 5.0)
    _drive(listener, server, 0.0, 30.0)
    asyncio.run(AnticheatEventListener.onMissionEvent.callback(listener, server, {
        "eventName": "S_EVENT_DEAD", "time": 30.0,
        "initiator": {"name": PLAYER, "unit": {"id_": UID}},
    }))
    _drive(listener, server, 30.2, 131.0)
    assert wiring["evidence"] and all(entry[0] == "fuel_flatline"
                                      for entry in wiring["evidence"])


def test_uid_change_clears_engine_out(wiring):
    listener = _make_listener()
    server = _server()
    _engine_event(listener, server, "S_EVENT_ENGINE_SHUTDOWN", 5.0, uid=UID)
    _drive(listener, server, 0.0, 30.0, uid=UID)
    _drive(listener, server, 30.2, 131.0, uid=UID + 1)
    assert wiring["evidence"] and all(entry[0] == "fuel_flatline"
                                      for entry in wiring["evidence"])


def test_mission_load_clears_engine_out(wiring, monkeypatch):
    listener = _make_listener()
    server = _server()
    monkeypatch.setattr(AnticheatEventListener, "_schedule_allowed_weapons_refresh",
                        lambda *args, **kwargs: None)
    _engine_event(listener, server, "S_EVENT_ENGINE_SHUTDOWN", 5.0)
    _drive(listener, server, 0.0, 40.0)
    asyncio.run(AnticheatEventListener.onMissionLoadEnd.callback(listener, server, {}))
    assert listener._state(server).detectors._engine_glide == {}
    _drive(listener, server, 40.2, 131.0)
    assert wiring["evidence"] and all(entry[0] == "fuel_flatline"
                                      for entry in wiring["evidence"])


def test_malformed_engine_events_never_set_engine_out(wiring):
    listener = _make_listener()
    server = _server()
    for event in (
        {"eventName": "S_EVENT_ENGINE_SHUTDOWN", "time": 5.0},
        {"eventName": "S_EVENT_ENGINE_SHUTDOWN", "time": 5.0, "initiator": {"name": PLAYER}},
        {"eventName": "S_EVENT_ENGINE_SHUTDOWN", "time": 5.0,
         "initiator": {"unit": {"id_": "not-an-int"}}},
    ):
        asyncio.run(AnticheatEventListener.onMissionEvent.callback(listener, server, event))
    assert listener._state(server).detectors._engine_glide == {}
    _drive(listener, server, 0.0, 70.0)
    assert [entry[0] for entry in wiring["evidence"]] == ["fuel_flatline"]
