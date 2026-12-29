"""Pins for the anticheat per-detector config blocks, alert gating and alert cooldown.

No database is reached: every ``writes`` call is monkeypatched and ``BotService.alert`` is a
recording stub. The detector pins exercise the framework-free detection logic directly; the
listener pins drive ``_report`` and the injected-spawn path through the real gating code.
"""
from __future__ import annotations

import asyncio
import logging
import types

import pytest

from core.services.registry import ServiceRegistry
from plugins.anticheat import listener as listener_mod
from plugins.anticheat import writes
from plugins.anticheat.detectors import (
    DetectorSet, Finding, Frame, ShotLedger, SpawnWatch, detector_settings,
)
from plugins.anticheat.listener import AnticheatEventListener
from services.bot import BotService


# --------------------------------------------------------------- detector option parsing

def test_detector_blocks_merge_over_defaults_and_expose_alert():
    detectors = {"envelope": {"g_limit_default": 7.5, "alert": False}}
    block = detector_settings(detectors, "envelope")
    assert block["g_limit_default"] == 7.5
    assert block["g_margin"] == 1.25
    assert block["window_s"] == 3.0
    assert block["enabled"] is True
    assert block["alert"] is False

    defaults = DetectorSet({})
    assert defaults.enabled("fuel") is True
    assert defaults.alert("fuel") is True
    assert defaults.alert("fuel_flatline") is False
    assert DetectorSet({"fuel": {"alert": False}}).alert("fuel") is False
    assert defaults.settings("fuel")["cooldown_s"] == 30.0
    assert defaults.settings("fuel_flatline")["cooldown_s"] == 30.0
    assert defaults.settings("envelope")["cooldown_s"] == 30.0
    assert defaults.settings("displacement")["cooldown_s"] == 30.0
    assert defaults.settings("gun_range")["cooldown_s"] == 30.0
    assert defaults.settings("hit_without_shot")["cooldown_s"] == 30.0
    assert defaults.settings("injected_spawn")["cooldown_s"] == 120.0


def _frame(t: float, pos=(0.0, 0.0, 0.0), vel=(0.0, 0.0, 100.0), fuel=0.5,
           name="Pilot", uid=1) -> Frame:
    return Frame(t=t, name=name, type="F-16C_50", fuel=fuel, life=1.0,
                 pos=pos, vel=vel, uid=uid)


def test_disabled_detector_produces_no_findings():
    frames = [_frame(0.0), _frame(1.0, pos=(1000.0, 0.0, 0.0))]
    baseline = DetectorSet({}).feed(frames)
    assert [finding.detector for _, finding in baseline] == ["displacement"]

    disabled = DetectorSet({"displacement": {"enabled": False}})
    assert disabled.enabled("displacement") is False
    assert disabled.feed(frames) == []


def test_flatline_block_reads_window_and_honours_enabled():
    frames = [_frame(t, fuel=0.5, vel=(0.0, 0.0, 200.0)) for t in (0.0, 1.0, 2.0, 3.0, 4.0)]
    detectors = DetectorSet({"fuel_flatline": {"window_s": 10}})
    detectors.feed(frames)
    findings = detectors.flatlines()
    assert [finding.detector for _, finding in findings] == ["fuel_flatline"]
    assert findings[0][1].severity == "statistical"
    assert findings[0][1].measured["samples"] == 5

    off = DetectorSet({"fuel_flatline": {"enabled": False}})
    off.feed(frames)
    assert off.flatlines() == []


def test_shot_ledger_reads_its_blocks_and_honours_enabled():
    ledger = ShotLedger({
        "gun_range": {"max_range_m": 5000},
        "hit_without_shot": {"window_s": 10},
    })
    assert [f.detector for f in ledger.check_hit(1.0, "Pilot", "gun", 6000.0)] == ["gun_range"]
    assert ledger.alert("gun_range") is True
    assert ledger.alert("hit_without_shot") is True
    assert ledger.settings("gun_range")["max_range_m"] == 5000
    assert ledger.settings("hit_without_shot")["window_s"] == 10
    assert ShotLedger({}).settings("gun_range")["max_range_m"] == 10000.0

    gun_off = ShotLedger({"gun_range": {"enabled": False}})
    assert gun_off.check_hit(1.0, "Pilot", "gun", 6000.0) == []
    hit_off = ShotLedger({"hit_without_shot": {"enabled": False}})
    assert hit_off.check_hit(1.0, "Pilot", "AIM-120", 1000.0) == []
    hit_alert_off = ShotLedger({"hit_without_shot": {"alert": False}})
    assert hit_alert_off.alert("hit_without_shot") is False


def test_spawn_watch_reads_its_block_and_honours_enabled():
    watch = SpawnWatch({"injected_spawn": {"min_events": 2, "window_s": 5, "cooldown_s": 60}})
    assert watch.enabled is True
    assert watch.alert is True
    assert watch.feed(1.0) is None
    finding = watch.feed(2.0)
    assert finding is not None
    assert finding.detector == "injected_spawn"
    assert finding.measured == {"events": 2, "window_s": 5.0}

    off = SpawnWatch({"injected_spawn": {"enabled": False, "min_events": 2}})
    assert off.enabled is False
    assert off.feed(1.0) is None
    assert off.feed(2.0) is None


# --------------------------------------------------------------- listener gating (no database)

@pytest.fixture
def wiring(monkeypatch):
    calls = {"sessions": [], "evidence": [], "flags": [], "incidents": [], "alerts": []}

    async def ensure_session(apool, server_name, ucid, mission_name):
        calls["sessions"].append((server_name, ucid, mission_name))
        return 7

    async def record_evidence(apool, session_id, finding, mission_time, evidence_ref=None):
        calls["evidence"].append((session_id, finding.detector, finding.severity, mission_time))
        return len(calls["evidence"])

    async def open_flag(apool, ucid, session_id, severity, score, note):
        calls["flags"].append((ucid, session_id, severity, score, note))

    async def record_incident(apool, server_name, finding, mission_time, payload=None):
        calls["incidents"].append((server_name, finding.detector, mission_time))
        return len(calls["incidents"])

    async def alert(**kwargs):
        calls["alerts"].append(kwargs)
        if calls.get("alert_exc") is not None:
            raise calls["alert_exc"]
        return calls.get("alert_result", True)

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


def _server(name: str = "Gotland", ucid: str = "ucid-1",
            ucids: dict | None = None) -> types.SimpleNamespace:
    players = ucids if ucids is not None else {"Pilot": ucid}
    server = types.SimpleNamespace(name=name, current_mission=None)
    server.get_player = lambda name=None: types.SimpleNamespace(ucid=players[name], name=name)
    server.get_active_players = lambda: []
    return server


def _report(listener, server, detector, severity="critical", player="Pilot") -> None:
    finding = Finding(detector=detector, severity=severity, detail=f"{detector} detail")
    asyncio.run(listener._report(server, player, finding, 12.5))


def test_default_config_alerts_on_a_critical_finding(wiring):
    listener = _make_listener({})
    _report(listener, _server(), "fuel")
    assert len(wiring["evidence"]) == 1
    assert len(wiring["flags"]) == 1
    assert len(wiring["alerts"]) == 1
    assert "fuel" in wiring["alerts"][0]["message"]


def test_detector_alert_false_writes_evidence_and_flag_without_alert(wiring):
    listener = _make_listener({"detectors": {"fuel": {"alert": False}}})
    _report(listener, _server(), "fuel")
    assert [row[1] for row in wiring["evidence"]] == ["fuel"]
    assert len(wiring["flags"]) == 1
    assert wiring["alerts"] == []


def test_alerts_enabled_false_suppresses_the_alert_for_every_detector(wiring):
    critical = ["fuel", "envelope", "displacement", "gun_range", "hit_without_shot"]
    listener = _make_listener({"alerts": {"enabled": False}})
    server = _server()
    for index, detector in enumerate(critical):
        _report(listener, server, detector)
        assert [row[1] for row in wiring["evidence"]] == critical[:index + 1]
        assert len(wiring["flags"]) == index + 1
        assert wiring["alerts"] == []


def test_statistical_finding_never_alerts(wiring):
    listener = _make_listener({})
    _report(listener, _server(), "fuel_flatline", severity="statistical")
    assert [row[1] for row in wiring["evidence"]] == ["fuel_flatline"]
    assert len(wiring["flags"]) == 1
    assert wiring["alerts"] == []


def test_alert_cooldown_comes_from_config(wiring, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(listener_mod.time, "monotonic", lambda: clock["now"])
    listener = _make_listener({"alerts": {"cooldown_s": 60}})
    server = _server()

    _report(listener, server, "fuel")
    assert len(wiring["alerts"]) == 1

    clock["now"] = 1030.0
    _report(listener, server, "fuel")
    assert len(wiring["evidence"]) == 2
    assert len(wiring["alerts"]) == 1, "a second alert inside the window must be suppressed"

    clock["now"] = 1061.0
    _report(listener, server, "fuel")
    assert len(wiring["evidence"]) == 3
    assert len(wiring["alerts"]) == 2, "the alert is allowed again after the window"


def test_alert_exception_is_logged_and_does_not_poison_the_cooldown(wiring, monkeypatch, caplog):
    clock = {"now": 1000.0}
    monkeypatch.setattr(listener_mod.time, "monotonic", lambda: clock["now"])
    listener = _make_listener({"alerts": {"cooldown_s": 300}})
    server = _server()
    wiring["alert_exc"] = RuntimeError("discord down")

    with caplog.at_level(logging.ERROR, logger="tests.anticheat"):
        _report(listener, server, "fuel")
    assert len(wiring["alerts"]) == 1
    assert any(record.exc_info for record in caplog.records), "the failure must be logged"
    assert ("ucid-1", "fuel") not in listener._state(server).alerted

    wiring["alert_exc"] = None
    _report(listener, server, "fuel")
    assert len(wiring["alerts"]) == 2, "the next finding retries after a failed alert"

    clock["now"] = 1030.0
    _report(listener, server, "fuel")
    assert len(wiring["alerts"]) == 2, "the successful alert starts the cooldown"


def test_undelivered_alert_does_not_poison_the_cooldown(wiring, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(listener_mod.time, "monotonic", lambda: clock["now"])
    listener = _make_listener({"alerts": {"cooldown_s": 300}})
    server = _server()
    wiring["alert_result"] = False

    _report(listener, server, "fuel")
    assert len(wiring["alerts"]) == 1
    assert ("ucid-1", "fuel") not in listener._state(server).alerted

    wiring["alert_result"] = True
    _report(listener, server, "fuel")
    assert len(wiring["alerts"]) == 2, "an alert that was not sent must not suppress the retry"


def test_default_cooldown_is_not_the_old_hardcoded_behaviour(wiring, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(listener_mod.time, "monotonic", lambda: clock["now"])
    listener = _make_listener({})
    server = _server()
    _report(listener, server, "fuel")
    clock["now"] = 1061.0
    _report(listener, server, "fuel")
    assert len(wiring["alerts"]) == 1, "default cooldown_s is 300, not the old per-detector value"


def test_cooldown_is_per_player_and_detector(wiring, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(listener_mod.time, "monotonic", lambda: clock["now"])
    listener = _make_listener({"alerts": {"cooldown_s": 300}})
    server = _server(ucids={"Pilot": "ucid-1", "Second": "ucid-2"})
    _report(listener, server, "fuel")
    _report(listener, server, "displacement")
    _report(listener, server, "fuel", player="Second")
    assert len(wiring["alerts"]) == 3


def _birth(listener, server, times=range(5)) -> None:
    for index in times:
        asyncio.run(listener._on_unattributed_birth(server, {
            "time": 100.0 + index, "eventName": "S_EVENT_BIRTH", "initiator": {},
        }))


def test_injected_spawn_alert_false_records_incident_without_alert(wiring):
    listener = _make_listener({"detectors": {"injected_spawn": {"alert": False}}})
    _birth(listener, _server())
    assert len(wiring["incidents"]) == 1
    assert wiring["alerts"] == []


def test_injected_spawn_alerts_enabled_false_records_incident_without_alert(wiring):
    listener = _make_listener({"alerts": {"enabled": False}})
    _birth(listener, _server())
    assert len(wiring["incidents"]) == 1
    assert wiring["alerts"] == []


def test_injected_spawn_disabled_records_nothing(wiring):
    listener = _make_listener({"detectors": {"injected_spawn": {"enabled": False}}})
    _birth(listener, _server())
    assert wiring["incidents"] == []
    assert wiring["alerts"] == []


def test_injected_spawn_default_config_alerts(wiring):
    listener = _make_listener({})
    _birth(listener, _server())
    assert len(wiring["incidents"]) == 1
    assert len(wiring["alerts"]) == 1


def test_injected_spawn_alert_consumes_the_burst_when_gated_off(wiring):
    listener = _make_listener({"detectors": {"injected_spawn": {"alert": False}}})
    server = _server()
    _birth(listener, server)
    state = listener._state(server)
    assert state.spawn_alert is None
    assert state.spawn.pending is False


def _fuel_frames(start: float, count: int, fuel_at, dt: float = 0.2) -> list[Frame]:
    return [_frame(start + i * dt, fuel=fuel_at(start + i * dt)) for i in range(count)]


def test_finding_cooldown_is_independent_of_the_alert_cooldown(wiring, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(listener_mod.time, "monotonic", lambda: clock["now"])
    listener = _make_listener({
        "detectors": {"fuel": {"cooldown_s": 30.0}},
        "alerts": {"cooldown_s": 60.0},
    })
    server = _server()
    detections = DetectorSet({"fuel": {"cooldown_s": 30.0}})

    first = detections.feed(_fuel_frames(0.0, 60, lambda t: 0.50 if t < 0.4 else 0.55))
    inside = detections.feed(_fuel_frames(12.2, 60, lambda t: 0.60))
    assert [f.detector for _, f in first] == ["fuel"]
    assert inside == [], "a finding inside the detector cooldown is suppressed"
    for name, finding in first:
        asyncio.run(listener._report(server, name, finding, 8.4))
    assert len(wiring["evidence"]) == 1
    assert len(wiring["alerts"]) == 1

    outside = detections.feed(_fuel_frames(50.0, 60, lambda t: 0.70))
    assert [f.detector for _, f in outside] == ["fuel"], "the detector cooldown expired"
    for name, finding in outside:
        asyncio.run(listener._report(server, name, finding, 58.0))
    assert len(wiring["evidence"]) == 2
    assert len(wiring["alerts"]) == 1, "alerts.cooldown_s still gates the alert"

    clock["now"] = 1061.0
    for name, finding in outside:
        asyncio.run(listener._report(server, name, finding, 58.0))
    assert len(wiring["alerts"]) == 2, "outside alerts.cooldown_s the finding alerts"


# --------------------------------------------------------------- schema carries the new shape

def test_the_schema_declares_the_alerts_and_detector_blocks():
    from pathlib import Path
    from ruamel.yaml import YAML

    schema_path = Path(__file__).resolve().parent.parent / "plugins/anticheat/schemas/anticheat_schema.yaml"
    schema = YAML(typ="safe").load(schema_path.read_text(encoding="utf-8"))
    element = schema["schema;element_schema"]["mapping"]
    assert "weapons" not in element
    alerts = element["alerts"]["mapping"]
    assert set(alerts) == {"enabled", "cooldown_s"}
    detectors = element["detectors"]["mapping"]
    assert set(detectors) == {
        "fuel", "fuel_flatline", "envelope", "displacement",
        "gun_range", "hit_without_shot", "injected_spawn",
    }
    assert set(detectors["fuel"]["mapping"]) == {"enabled", "alert", "cooldown_s", "gauge_floor", "give_up_s"}
    assert set(detectors["fuel_flatline"]["mapping"]) == {"enabled", "alert", "cooldown_s", "window_s"}
    assert set(detectors["envelope"]["mapping"]) == {
        "enabled", "alert", "cooldown_s", "g_limit_default", "g_margin", "window_s",
    }
    assert set(detectors["displacement"]["mapping"]) == {"enabled", "alert", "cooldown_s", "margin"}
    assert set(detectors["gun_range"]["mapping"]) == {"enabled", "alert", "cooldown_s", "max_range_m"}
    assert set(detectors["hit_without_shot"]["mapping"]) == {"enabled", "alert", "cooldown_s", "window_s"}
    assert set(detectors["injected_spawn"]["mapping"]) == {
        "enabled", "alert", "window_s", "min_events", "cooldown_s",
    }
    for name in ("fuel", "fuel_flatline", "envelope", "displacement", "gun_range", "hit_without_shot"):
        cooldown = detectors[name]["mapping"]["cooldown_s"]
        assert cooldown["type"] == "float"
        assert cooldown["range"] == {"min": 1, "max": 600}
        assert cooldown["example"] == "30"
    injected = detectors["injected_spawn"]["mapping"]["cooldown_s"]
    assert injected["range"] == {"min": 10, "max": 3600}
    assert injected["example"] == "120"
