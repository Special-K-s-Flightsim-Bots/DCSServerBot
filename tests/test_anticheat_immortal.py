"""Immortal detector: hits on a player aircraft that do not reduce its damage meter.

The detector pins drive the framework-free ``DetectorSet`` with synthetic frames and hits.
The listener pins drive the real ``acSamples``/``onMissionEvent`` handlers with every
``writes`` call monkeypatched and ``BotService.alert`` a recording stub.
"""
from __future__ import annotations

import asyncio
import logging
import types

import pytest

from core.services.registry import ServiceRegistry
from plugins.anticheat import writes
from plugins.anticheat.detectors import DETECTOR_DEFAULTS, DetectorSet, Frame, detector_settings
from plugins.anticheat.listener import AnticheatEventListener

PLAYER = "Pilot"
ENEMY = "Enemy"
TYPE = "F-16C_50"


def _frame(t: float, life: float, life0: float = 100.0, uid: int = 11,
           in_air: bool = True, name: str = PLAYER) -> Frame:
    return Frame(t=t, name=name, type=TYPE, fuel=0.5, life=life,
                 pos=(100.0 * t, 1000.0, 0.0), vel=(100.0, 0.0, 0.0),
                 uid=uid, in_air=in_air, life0=life0)


def _run_detector(config: dict, hits: list[float], stop: float,
                  life_at=lambda t: 100.0, life0: float = 100.0,
                  uid: int = 11, dt: float = 0.2, in_air: bool = True):
    detectors = DetectorSet(config)
    findings: list[tuple[str, object]] = []
    hit_times = set(hits)
    t = 0.0
    while t <= stop + 1e-9:
        findings.extend(detectors.feed(
            [_frame(t, life_at(t), life0=life0, uid=uid, in_air=in_air)]))
        if t in hit_times:
            detectors.record_hit(t, uid, ENEMY, "AIM-120C")
        t = round(t + dt, 3)
    return findings, detectors


# --------------------------------------------------------------- detector pins

def test_life0_is_shipped_through_the_frame_parser():
    assert AnticheatEventListener._parse_life0({"F-16C_50": 100, "Su-27": 50.5}) == {
        "F-16C_50": 100.0, "Su-27": 50.5}
    assert AnticheatEventListener._parse_life0({
        "Bad": "100", "Zero": 0, "Neg": -5, "Bool": True, "": 10,
    }) == {}
    assert AnticheatEventListener._parse_life0(None) == {}
    assert AnticheatEventListener._parse_life0("garbage") == {}


def test_without_life0_no_damage_is_computed_and_no_finding_is_raised():
    findings, _ = _run_detector(
        {"immortal": {"settle_s": 1.0}}, hits=[0.4, 0.8, 1.2], stop=2.4, life0=0.0)
    assert [f.detector for _, f in findings] == []
    assert DETECTOR_DEFAULTS["immortal"]["min_damage"] == 0.01
    assert DETECTOR_DEFAULTS["immortal"]["min_hits"] == 1


def test_hit_that_reduces_the_damage_meter_is_not_counted():
    # life drops 100 -> 90 after the hit: a 0.10 drop is above the 0.01 minimum
    findings, _ = _run_detector(
        {"immortal": {"settle_s": 1.0}}, hits=[0.4], stop=2.0,
        life_at=lambda t: 100.0 if t <= 0.4 else 90.0)
    assert [f.detector for _, f in findings] == []


def test_one_hit_raising_the_damage_meter_by_at_least_one_percent_is_not_counted():
    # life drops 100 -> 99 after the hit: a 0.01 drop meets the 0.01 minimum
    findings, _ = _run_detector(
        {"immortal": {"settle_s": 1.0}}, hits=[0.4], stop=2.0,
        life_at=lambda t: 100.0 if t <= 0.4 else 99.0)
    assert [f.detector for _, f in findings] == []


def test_one_zero_damage_hit_alone_raises_one_statistical_finding():
    findings, _ = _run_detector(
        {"immortal": {"settle_s": 1.0}}, hits=[0.4], stop=2.0)
    assert [f.detector for _, f in findings] == ["immortal"]
    finding = findings[0][1]
    assert finding.severity == "statistical"
    assert finding.measured["hits"] == 1
    assert finding.expected == {"min_hits": 1, "min_damage": 0.01}
    assert findings[0][0] == PLAYER


def test_cooldown_still_merges_a_burst_of_zero_damage_hits():
    findings, _ = _run_detector(
        {"immortal": {"settle_s": 1.0, "cooldown_s": 30.0}},
        hits=[0.4, 0.8, 1.2], stop=2.6)
    assert [f.detector for _, f in findings] == ["immortal"]


def test_repetition_escalates_to_critical_on_the_third_finding():
    hits = [round(0.4 + index * 0.4, 3) for index in range(9)]
    findings, _ = _run_detector(
        {"immortal": {"settle_s": 1.0, "cooldown_s": 1.0}}, hits=hits, stop=5.0)
    immortal = [f for _, f in findings if f.detector == "immortal"]
    assert [f.severity for f in immortal] == ["statistical", "statistical", "critical"]
    assert immortal[-1].detail.startswith("repeated 3x in this session:")


def test_hits_while_not_in_the_air_are_ignored():
    findings, _ = _run_detector(
        {"immortal": {"settle_s": 1.0}}, hits=[0.4, 0.8, 1.2], stop=2.6, in_air=False)
    assert [f.detector for _, f in findings] == []


def test_own_weapon_hit_by_the_same_player_is_ignored():
    detectors = DetectorSet({"immortal": {"settle_s": 1.0}})
    for index in range(3):
        t = round(index * 0.2, 3)
        detectors.feed([_frame(t, 100.0)])
    for t in (0.4, 0.8, 1.2):
        detectors.record_hit(t, 11, PLAYER, "AIM-120C")
    findings = []
    for step in range(14, 25):
        findings.extend(detectors.feed([_frame(round(step * 0.2, 3), 100.0)]))
    assert [f.detector for _, f in findings] == []


def test_unknown_target_uid_is_ignored():
    detectors = DetectorSet({"immortal": {"settle_s": 1.0}})
    for index in range(3):
        detectors.feed([_frame(round(index * 0.2, 3), 100.0, uid=11)])
    for t in (0.4, 0.8, 1.2):
        detectors.record_hit(t, 99, ENEMY, "AIM-120C")
    findings = []
    for step in range(14, 25):
        findings.extend(detectors.feed([_frame(round(step * 0.2, 3), 100.0, uid=11)]))
    assert [f.detector for _, f in findings] == []


def test_uid_change_clears_the_hit_record():
    detectors = DetectorSet({"immortal": {"settle_s": 1.0}})
    findings = []
    for index in range(3):
        t = round(index * 0.2, 3)
        findings.extend(detectors.feed([_frame(t, 100.0, uid=11)]))
    detectors.record_hit(0.4, 11, ENEMY, "AIM-120C")
    # a new airframe (uid 12) discards the pending hit of uid 11 before it settles
    for step in range(3, 10):
        uid = 11 if step * 0.2 < 1.0 else 12
        findings.extend(detectors.feed([_frame(round(step * 0.2, 3), 100.0, uid=uid)]))
    assert [f.detector for _, f in findings] == []
    detectors.record_hit(2.0, 12, ENEMY, "AIM-120C")
    for step in range(11, 20):
        findings.extend(detectors.feed([_frame(round(step * 0.2, 3), 100.0, uid=12)]))
    assert [f.detector for _, f in findings] == ["immortal"]


def test_death_reset_clears_the_hit_record():
    detectors = DetectorSet({"immortal": {"settle_s": 1.0}})
    findings = []
    for index in range(3):
        detectors.feed([_frame(round(index * 0.2, 3), 100.0)])
    detectors.record_hit(0.4, 11, ENEMY, "AIM-120C")
    detectors.reset_player(PLAYER)
    detectors.feed([_frame(0.6, 100.0)])
    for step in range(4, 10):
        findings.extend(detectors.feed([_frame(round(step * 0.2, 3), 100.0)]))
    assert [f.detector for _, f in findings] == []
    detectors.record_hit(2.0, 11, ENEMY, "AIM-120C")
    for step in range(11, 20):
        findings.extend(detectors.feed([_frame(round(step * 0.2, 3), 100.0)]))
    assert [f.detector for _, f in findings] == ["immortal"]


def test_immortal_detector_disabled_ignores_everything():
    settings = detector_settings({"immortal": {"enabled": False}}, "immortal")
    assert settings["enabled"] is False
    findings, _ = _run_detector(
        {"immortal": {"enabled": False, "settle_s": 1.0}},
        hits=[0.4, 0.8, 1.2], stop=2.6)
    assert [f.detector for _, f in findings] == []


# --------------------------------------------------------------- listener harness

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


def _make_listener(config: dict) -> AnticheatEventListener:
    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = logging.getLogger("tests.anticheat")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(
        get_config=lambda server=None, **kwargs: config)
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


def _row(t: float, life: float, uid: int = 11, in_air: int = 1) -> list:
    return [PLAYER, TYPE, 0.5, life, 100.0 * t, 1000.0, 0.0, 100.0, 0.0, 0.0,
            uid, in_air, 0]


def _samples(listener, server, t: float, life: float, life0: float | None = None,
             uid: int = 11, in_air: int = 1) -> None:
    state = listener._state(server)
    state.sampling_sent = True
    state.ammo_resync_until = 0.0
    data = {"command": "acSamples", "t": t, "rows": [_row(t, life, uid, in_air)]}
    if life0 is not None:
        data["life0"] = {TYPE: life0}
    asyncio.run(AnticheatEventListener.acSamples.callback(listener, server, data))


def _hit(listener, server, t: float, uid: int = 11, shooter: str = ENEMY,
         target_name: str = "Target", weapon: str = "AIM-120C") -> None:
    target = {"type": "UNIT", "name": target_name, "unit": {"id_": uid}}
    data = {
        "eventName": "S_EVENT_HIT", "time": t,
        "initiator": {"name": shooter},
        "target": target,
        "weapon": {"name": weapon},
        "distance": 1000.0,
    }
    asyncio.run(AnticheatEventListener.onMissionEvent.callback(listener, server, data))


def _exemptions(listener, server, **payload) -> None:
    asyncio.run(AnticheatEventListener.acExemptions.callback(
        listener, server, {"command": "acExemptions", **payload}))


def _drive_listener(listener, server, hits: list[float], stop: float,
                    life_at=lambda t: 100.0, uid: int = 11, in_air: int = 1,
                    ship_life0: float | None = 100.0) -> None:
    hit_times = set(hits)
    t = 0.0
    first = True
    while t <= stop + 1e-9:
        _samples(listener, server, t, life_at(t),
                 life0=ship_life0 if first else None, uid=uid, in_air=in_air)
        first = False
        if t in hit_times:
            _hit(listener, server, t, uid=uid)
        t = round(t + 0.2, 3)


IMMORTAL_CONFIG = {
    "detectors": {
        "hit_without_shot": {"enabled": False},
        "gun_range": {"enabled": False},
        "immortal": {"settle_s": 1.0},
    }
}


def test_listener_reports_one_zero_damage_hit_as_one_statistical_finding(wiring):
    listener = _make_listener(IMMORTAL_CONFIG)
    server = _server()
    _drive_listener(listener, server, hits=[0.4], stop=2.0)
    assert [entry[0] for entry in wiring["evidence"]] == ["immortal"]
    assert wiring["evidence"][0][1] == "statistical"
    assert wiring["alerts"] == []
    assert listener._state(server).life0 == {TYPE: 100.0}


def test_listener_ignores_hits_without_life0_payload(wiring):
    listener = _make_listener(IMMORTAL_CONFIG)
    server = _server()
    _drive_listener(listener, server, hits=[0.4, 0.8, 1.2], stop=2.6, ship_life0=None)
    assert wiring["evidence"] == []


def test_listener_ignores_a_hit_that_reduces_damage(wiring):
    listener = _make_listener(IMMORTAL_CONFIG)
    server = _server()
    _drive_listener(listener, server, hits=[0.4], stop=2.0,
                    life_at=lambda t: 100.0 if t <= 0.4 else 90.0)
    assert wiring["evidence"] == []


def test_mission_wide_immortal_option_exempts_the_detector(wiring):
    listener = _make_listener(IMMORTAL_CONFIG)
    server = _server()
    _exemptions(listener, server, immortal=True)
    _drive_listener(listener, server, hits=[0.4, 0.8, 1.2], stop=2.6)
    assert wiring["evidence"] == []


def test_immortal_unit_list_exempts_by_unit_name_and_player_name(wiring):
    for listed in ("Target", PLAYER):
        listener = _make_listener(IMMORTAL_CONFIG)
        server = _server()
        _exemptions(listener, server, immortal_units=[listed])
        _drive_listener(listener, server, hits=[0.4, 0.8, 1.2], stop=2.6)
        assert wiring["evidence"] == [], f"{listed} should be exempt"


def test_mission_exemptions_always_apply_to_immortal_hits(wiring):
    listener = _make_listener({**IMMORTAL_CONFIG, "respect_mission_options": False})
    server = _server()
    _exemptions(listener, server, immortal=True, immortal_units=["Target"])
    _drive_listener(listener, server, hits=[0.4], stop=2.0)
    assert wiring["evidence"] == []


def test_death_event_clears_a_hit_before_it_settles(wiring):
    listener = _make_listener(IMMORTAL_CONFIG)
    server = _server()
    _drive_listener(listener, server, hits=[0.4], stop=1.2, ship_life0=100.0)
    assert wiring["evidence"] == []
    asyncio.run(AnticheatEventListener.onMissionEvent.callback(listener, server, {
        "eventName": "S_EVENT_DEAD", "time": 1.3,
        "initiator": {"name": PLAYER},
    }))
    for step in range(7, 11):
        _samples(listener, server, round(step * 0.2, 3), 100.0)
    assert wiring["evidence"] == []
    _hit(listener, server, 2.2)
    for step in range(12, 21):
        _samples(listener, server, round(step * 0.2, 3), 100.0)
    assert [entry[0] for entry in wiring["evidence"]] == ["immortal"]


def test_uid_change_clears_a_hit_before_it_settles(wiring):
    listener = _make_listener(IMMORTAL_CONFIG)
    server = _server()
    _drive_listener(listener, server, hits=[0.4], stop=1.2, uid=11)
    assert wiring["evidence"] == []
    for step in range(7, 11):
        _samples(listener, server, round(step * 0.2, 3), 100.0, uid=12)
    assert wiring["evidence"] == []
    _hit(listener, server, 2.2, uid=12)
    for step in range(12, 21):
        _samples(listener, server, round(step * 0.2, 3), 100.0, uid=12)
    assert [entry[0] for entry in wiring["evidence"]] == ["immortal"]


def test_own_hit_and_grounded_hits_are_ignored_by_the_listener(wiring):
    listener = _make_listener(IMMORTAL_CONFIG)
    server = _server()
    _samples(listener, server, 0.0, 100.0, life0=100.0)
    for t in (0.2, 0.4, 0.6):
        _hit(listener, server, t, shooter=PLAYER)          # own weapon
    for step in range(2, 10):
        _samples(listener, server, round(step * 0.2, 3), 100.0)
    # parked aircraft: all hits ignored
    for step in range(10, 20):
        _samples(listener, server, round(step * 0.2, 3), 100.0, in_air=0)
    for t in (2.2, 2.4, 2.6):
        _hit(listener, server, t)
    for step in range(15, 25):
        _samples(listener, server, round(step * 0.2, 3), 100.0, in_air=0)
    assert wiring["evidence"] == []


def test_malformed_hit_and_sample_payloads_never_flag(wiring):
    listener = _make_listener(IMMORTAL_CONFIG)
    server = _server()
    _samples(listener, server, 0.0, 100.0, life0="garbage")
    # life0 garbage is dropped, so no damage can be computed
    _samples(listener, server, 0.2, 100.0, life0=100.0)
    bad_events = [
        {"eventName": "S_EVENT_HIT", "time": 0.4, "initiator": {"name": ENEMY},
         "target": {"type": "UNIT"}, "weapon": {"name": "AIM-120C"}},
        {"eventName": "S_EVENT_HIT", "time": 0.4, "initiator": {"name": ENEMY},
         "target": {"type": "UNIT", "unit": {"id_": "11"}}, "weapon": {"name": "AIM-120C"}},
        {"eventName": "S_EVENT_HIT", "time": 0.4, "initiator": {"name": ENEMY},
         "target": {"type": "UNIT", "object_id": -5}, "weapon": {"name": "AIM-120C"}},
        {"eventName": "S_EVENT_HIT", "time": 0.4, "initiator": {"name": ENEMY},
         "target": {"type": "UNIT", "unit": {"id_": True}}, "weapon": {"name": "AIM-120C"}},
        {"eventName": "S_EVENT_HIT", "initiator": {"name": ENEMY},
         "target": {"type": "UNIT", "unit": {"id_": 11}}, "weapon": {"name": "AIM-120C"}},
        {"eventName": "S_EVENT_HIT", "time": 0.4, "initiator": {"name": ENEMY},
         "target": {"type": "SCENERY", "unit": {"id_": 11}}, "weapon": {"name": "AIM-120C"}},
        {"eventName": "S_EVENT_HIT", "time": "bad", "initiator": {"name": ENEMY},
         "target": {"type": "UNIT", "unit": {"id_": 11}}, "weapon": {"name": "AIM-120C"}},
    ]
    for event in bad_events:
        asyncio.run(AnticheatEventListener.onMissionEvent.callback(listener, server, event))
    for step in range(1, 10):
        _samples(listener, server, round(step * 0.2, 3), 100.0)
    assert wiring["evidence"] == []
