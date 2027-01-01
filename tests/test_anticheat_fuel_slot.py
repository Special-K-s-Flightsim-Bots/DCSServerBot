"""Fuel rise baseline across aircraft changes, deaths and refuelling events.

Detector pins import ``detectors.py`` directly; listener pins drive the real ``acSamples`` and
``onMissionEvent`` / ``onPlayerChangeSlot`` handlers with the ``writes`` calls monkeypatched.
"""
from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import types

from pathlib import Path

import pytest

from core.services.registry import ServiceRegistry
from plugins.anticheat import writes
from plugins.anticheat.listener import AnticheatEventListener

MODULE_PATH = Path(__file__).resolve().parents[1] / "plugins" / "anticheat" / "detectors.py"


def load_detectors():
    spec = importlib.util.spec_from_file_location("anticheat_detectors_fuel_slot", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


detectors = load_detectors()
Frame = detectors.Frame
DetectorSet = detectors.DetectorSet

PLAYER = "Pilot"
UID = 4242
OLD_FUEL = 0.4699
NEW_FUEL = 0.9969


def frame(t: float, fuel: float, uid: int = 1, utype: str = "F-14BU", life: float = 1.0,
          name: str = "Pilot1", in_air: bool = True, on_tanker: bool = False) -> Frame:
    return Frame(t=t, name=name, type=utype, fuel=fuel, life=life,
                 pos=(250.0 * t, 5000.0, 0.0), vel=(250.0, 0.0, 0.0),
                 uid=uid, in_air=in_air, on_tanker=on_tanker)


def run(fuel_at, start: float, count: int, dt: float = 0.2, **kwargs) -> list[Frame]:
    return [frame(start + i * dt, fuel_at(start + i * dt), **kwargs) for i in range(count)]


# --------------------------------------------------------------- detector pins

def test_mid_air_slot_change_to_another_type_never_flags():
    """Old F-14B at 0.47, slot change to an F-14BU at 0.997: new baseline, no finding."""
    detections = DetectorSet()
    findings = detections.feed(run(lambda t: 0.47, 0.0, 5, uid=1, utype="F-14B"))
    findings += detections.feed(run(lambda t: 0.997, 1.0, 1, uid=2, utype="F-14BU"))
    assert findings == []
    assert detections.tracks["Pilot1"]._fuel_min == 0.997
    findings = detections.feed(run(lambda t: 0.997 - 0.0005 * (t - 1.0), 1.2, 60, uid=2,
                                   utype="F-14BU"))
    assert [f.detector for _, f in findings] == []


def test_same_type_new_unit_resets_the_fuel_baseline():
    """A respawn into the same aircraft type is a new unit id and must re-baseline fuel."""
    detections = DetectorSet()
    findings = detections.feed(run(lambda t: 0.30, 0.0, 5, uid=1))
    findings += detections.feed(run(lambda t: 0.99, 1.0, 1, uid=2))
    assert findings == []
    assert detections.tracks["Pilot1"]._fuel_min == 0.99
    findings = detections.feed(run(lambda t: 0.99 - 0.0005 * (t - 1.0), 1.2, 60, uid=2))
    assert findings == []


def test_aircraft_type_change_on_the_same_unit_resets_the_baseline():
    detections = DetectorSet()
    findings = detections.feed(run(lambda t: 0.30, 0.0, 5, uid=1, utype="F-14B"))
    findings += detections.feed(run(lambda t: 0.99, 1.0, 1, uid=1, utype="F-14BU"))
    assert findings == []
    assert detections.tracks["Pilot1"]._fuel_min == 0.99


def test_real_in_air_rise_on_one_aircraft_still_fires():
    detections = DetectorSet()
    frames = run(lambda t: 0.45, 0.0, 5) + run(lambda t: 0.90, 1.0, 60)
    findings = [f for _, f in detections.feed(frames)]
    assert [f.detector for f in findings] == ["fuel"]
    assert findings[0].measured["baseline"] == 0.45
    assert findings[0].measured["rise"] == 0.45


def test_ground_and_tanker_resets_are_unchanged():
    detections = DetectorSet()
    frames = run(lambda t: 0.20, 0.0, 5)
    frames += run(lambda t: 0.80, 1.0, 10, in_air=False)
    frames += run(lambda t: 0.80, 3.0, 60)
    assert detections.feed(frames) == []

    detections = DetectorSet()
    frames = run(lambda t: 0.40 + 0.01 * t, 0.0, 60, on_tanker=True)
    assert detections.feed(frames) == []


def test_refuel_event_rebaselines_and_covers_mixed_batch_rows():
    """A batch sampled before and after the event cannot anchor the old level."""
    detections = DetectorSet()
    detections.feed(run(lambda t: OLD_FUEL, 0.0, 5, uid=UID, utype="F-14BU"))
    detections.refuel_player("Pilot1", 1.0)
    # one flush timestamp shared by old and new rows, as the sampler sends it
    batch = [frame(1.4, 0.4708, uid=UID), frame(1.4, 0.9969, uid=UID),
             frame(1.4, 0.9969, uid=UID)]
    findings = detections.feed(batch)
    findings += detections.feed(run(lambda t: NEW_FUEL, 2.0, 60, uid=UID, utype="F-14BU"))
    assert [f.detector for _, f in findings] == []
    assert detections.tracks["Pilot1"]._fuel_min == NEW_FUEL


def test_refuel_event_still_allows_a_later_unexplained_rise():
    detections = DetectorSet()
    detections.feed(run(lambda t: 0.40, 0.0, 5, uid=UID))
    detections.refuel_player("Pilot1", 1.0)
    detections.feed(run(lambda t: 0.80, 1.0, 30, uid=UID))
    findings = [f for _, f in detections.feed(run(lambda t: 1.40, 8.0, 60, uid=UID))]
    assert [f.detector for f in findings] == ["fuel"]


# --------------------------------------------------------------- listener pins

def _row(t: float, fuel: float, uid: int = UID, in_air: int = 1, life: float = 1.0) -> list:
    return [PLAYER, "F-14BU", fuel, life, 250.0 * t, 5000.0, 0.0, 250.0, 0.0, 0.0,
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


def _make_listener() -> AnticheatEventListener:
    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = logging.getLogger("tests.anticheat")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(get_config=lambda server=None, **kwargs: {})
    return listener


def _server() -> types.SimpleNamespace:
    sent: list[dict] = []
    server = types.SimpleNamespace(name="Gotland", current_mission=None, sent=sent,
                                   settings={"advanced": {}})

    async def send_to_dcs(message: dict) -> None:
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    server.get_player = lambda name=None, ucid=None: types.SimpleNamespace(ucid="ucid-1",
                                                                           name=name)
    server.get_active_players = lambda: []
    return server


def _samples_rows(listener, server, t: float, rows: list[list]) -> None:
    state = listener._state(server)
    state.sampling_sent = True
    state.ammo_resync_until = 0.0
    asyncio.run(AnticheatEventListener.acSamples.callback(
        listener, server, {"command": "acSamples", "t": t, "rows": rows}))


def _samples(listener, server, t: float, fuel: float, uid: int = UID, life: float = 1.0) -> None:
    _samples_rows(listener, server, t, [_row(t, fuel, uid, life=life)])


def _event(listener, server, data: dict) -> None:
    asyncio.run(AnticheatEventListener.onMissionEvent.callback(listener, server, data))


def _initiator(name: str = PLAYER, uid: int = UID) -> dict:
    return {"name": name, "type": "UNIT", "unit": {"id_": uid}}


def test_pilot_death_then_refueling_event_never_flags(wiring):
    """Einen777: death resets the track, DCS refuels the same unit, no fuel finding."""
    listener = _make_listener()
    server = _server()
    for i in range(0, 11):
        _samples(listener, server, float(i), OLD_FUEL)
    _event(listener, server, {"eventName": "S_EVENT_PILOT_DEAD", "time": 10.1,
                              "initiator": _initiator()})
    _event(listener, server, {"eventName": "S_EVENT_REFUELING", "time": 10.5,
                              "initiator": _initiator()})
    # a flush batch carrying rows sampled on both sides of the refuel, one shared timestamp
    _samples_rows(listener, server, 11.0, [
        _row(11.0, 0.4699, life=1.0), _row(11.0, 0.4699, life=1.0),
        _row(11.0, NEW_FUEL, life=0.75), _row(11.0, NEW_FUEL, life=0.75),
    ])
    for i in range(12, 40):
        _samples(listener, server, float(i), NEW_FUEL, life=0.75)
    assert wiring["evidence"] == []
    assert listener._state(server).detectors.tracks[PLAYER]._fuel_min == NEW_FUEL


def test_refueling_event_before_the_first_frame_keeps_the_settle_window(wiring):
    listener = _make_listener()
    server = _server()
    for i in range(0, 6):
        _samples(listener, server, float(i), OLD_FUEL)
    _event(listener, server, {"eventName": "S_EVENT_PILOT_DEAD", "time": 5.1,
                              "initiator": _initiator()})
    _event(listener, server, {"eventName": "S_EVENT_REFUELING", "time": 5.2,
                              "initiator": _initiator()})
    # pre-refuel rows flushed late, then the post-refuel level, both inside the settle window
    _samples(listener, server, 5.4, OLD_FUEL)
    for i in range(6, 14):
        _samples(listener, server, float(i), NEW_FUEL)
    assert wiring["evidence"] == []
    assert listener._state(server).detectors.tracks[PLAYER]._fuel_min == NEW_FUEL


def test_unexplained_in_air_rise_on_the_same_aircraft_still_reports(wiring):
    listener = _make_listener()
    server = _server()
    for i in range(0, 6):
        _samples(listener, server, float(i), 0.45)
    for i in range(6, 20):
        _samples(listener, server, float(i), 0.90)
    assert [entry[0] for entry in wiring["evidence"]] == ["fuel"]
    assert wiring["alerts"]


def test_player_change_slot_resets_the_track(wiring):
    listener = _make_listener()
    server = _server()
    for i in range(0, 5):
        _samples(listener, server, float(i), 0.30)
    asyncio.run(AnticheatEventListener.onPlayerChangeSlot.callback(
        listener, server, {"command": "onPlayerChangeSlot", "name": PLAYER,
                           "ucid": "ucid-1", "unit_type": "F-14BU"}))
    state = listener._state(server)
    assert PLAYER not in state.detectors.tracks
    for i in range(5, 20):
        _samples(listener, server, float(i), 0.99, uid=UID + 1)
    assert wiring["evidence"] == []


def test_enter_aircraft_event_resets_the_track(wiring):
    listener = _make_listener()
    server = _server()
    for i in range(0, 5):
        _samples(listener, server, float(i), 0.30)
    _event(listener, server, {"eventName": "S_EVENT_PLAYER_ENTER_AIRCRAFT", "time": 4.5,
                              "initiator": _initiator()})
    assert PLAYER not in listener._state(server).detectors.tracks
    for i in range(5, 20):
        _samples(listener, server, float(i), 0.99)
    assert wiring["evidence"] == []
