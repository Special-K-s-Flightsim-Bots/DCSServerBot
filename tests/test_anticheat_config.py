"""Pins for the anticheat per-detector config blocks, alert gating and alert cooldown.

No database is reached: every ``writes`` call is monkeypatched and ``BotService.alert`` is a
recording stub. The detector pins exercise the framework-free detection logic directly; the
listener pins drive ``_report`` and the injected-spawn path through the real gating code.
The sample pin compares ``samples/plugins/anticheat.yaml`` with the schema and the code defaults.
"""
from __future__ import annotations

import asyncio
import logging
import types

from pathlib import Path

import pytest

from core.services.registry import ServiceRegistry
from plugins.anticheat import listener as listener_mod
from plugins.anticheat import writes
from plugins.anticheat.detectors import (
    DETECTOR_DEFAULTS, DetectorSet, Finding, Frame, ShotLedger, SpawnWatch, detector_settings,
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
    assert block["screenshot"] == "evidence"

    defaults = DetectorSet({})
    assert defaults.enabled("fuel") is True
    assert defaults.alert("fuel") is True
    assert defaults.alert("fuel_flatline") is False
    assert DetectorSet({"fuel": {"alert": False}}).alert("fuel") is False
    evidence = {"fuel", "fuel_flatline", "envelope", "immortal", "allowed_weapons",
                "unlimited_weapons"}
    for name in DETECTOR_DEFAULTS:
        if name == "injected_spawn":
            assert "screenshot" not in defaults.settings(name)
        else:
            expected = "evidence" if name in evidence else "none"
            assert defaults.settings(name)["screenshot"] == expected
    assert DetectorSet({"fuel": {"screenshot": "both"}}).settings("fuel")["screenshot"] == "both"
    assert DetectorSet({"fuel": {"screenshot": "bogus"}}).settings("fuel")["screenshot"] == "none"
    assert detector_settings({"fuel": {}}, "fuel")["screenshot"] == "evidence"
    assert detector_settings({"fuel": {"screenshot": "evidence"}}, "fuel")["screenshot"] == "evidence"
    assert detector_settings({"fuel": {"screenshot": "alert"}}, "fuel")["screenshot"] == "alert"
    assert detector_settings({"fuel": {"screenshot": "nope"}}, "fuel")["screenshot"] == "none"
    assert defaults.settings("fuel")["cooldown_s"] == 30.0
    assert defaults.settings("fuel_flatline")["cooldown_s"] == 30.0
    assert defaults.settings("envelope")["cooldown_s"] == 30.0
    assert defaults.settings("displacement")["cooldown_s"] == 30.0
    assert defaults.settings("gun_range")["cooldown_s"] == 30.0
    assert defaults.settings("hit_without_shot")["cooldown_s"] == 30.0
    assert defaults.settings("injected_spawn")["cooldown_s"] == 120.0
    assert defaults.settings("unlimited_weapons")["cooldown_s"] == 30.0
    assert defaults.settings("unlimited_weapons")["warmup_s"] == 10.0
    assert defaults.settings("immortal")["cooldown_s"] == 30.0
    assert defaults.settings("immortal")["alert"] is False
    assert defaults.settings("immortal")["min_damage"] == 0.01
    assert defaults.settings("immortal")["min_hits"] == 1
    assert defaults.settings("immortal")["window_s"] == 120.0
    assert defaults.settings("immortal")["settle_s"] == 3.0
    assert defaults.settings("allowed_weapons")["cooldown_s"] == 30.0
    assert defaults.settings("allowed_weapons")["alert"] is False
    assert defaults.settings("allowed_weapons")["exemptions"] == {}
    assert defaults.settings("allowed_weapons")["data_file"] == ""
    assert defaults.enabled("allowed_weapons") is True
    assert defaults.alert("allowed_weapons") is False
    assert defaults.enabled("unlimited_weapons") is True
    assert defaults.alert("unlimited_weapons") is True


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
    frames = [_frame(float(t), pos=(0.0, 0.0, 200.0 * t), fuel=0.5, vel=(0.0, 0.0, 200.0))
              for t in range(11)]
    detectors = DetectorSet({"fuel_flatline": {"window_s": 10}})
    detectors.feed(frames)
    findings = detectors.flatlines()
    assert [finding.detector for _, finding in findings] == ["fuel_flatline"]
    assert findings[0][1].severity == "statistical"
    assert findings[0][1].measured["samples"] == 11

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
    sent: list[dict] = []
    server = types.SimpleNamespace(name=name, current_mission=None, sent=sent,
                                   settings={"advanced": {}})

    async def send_to_dcs(message: dict) -> None:
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    server.get_player = lambda name=None: types.SimpleNamespace(ucid=players[name], name=name)
    server.get_active_players = lambda: []
    return server


def _report(listener, server, detector, severity="critical", player="Pilot") -> None:
    finding = Finding(detector=detector, severity=severity, detail=f"{detector} detail")
    asyncio.run(listener._report(server, player, finding, 12.5))


def _assert_plain_alert_text(message: str) -> None:
    """The alert body is escaped by BotService.alert, so markdown markers would show raw."""
    assert "**" not in message, "no bold marker in an escaped alert body"
    assert "`" not in message, "no code-span marker in an escaped alert body"
    assert "~~" not in message, "no strike marker in an escaped alert body"
    assert "*" not in message
    assert "~" not in message


def test_default_config_alerts_on_a_critical_finding(wiring):
    listener = _make_listener({})
    _report(listener, _server(), "fuel")
    assert len(wiring["evidence"]) == 1
    assert len(wiring["flags"]) == 1
    assert len(wiring["alerts"]) == 1
    assert "fuel" in wiring["alerts"][0]["message"]


def test_suspicious_activity_alert_message_is_plain_text_and_complete(wiring):
    listener = _make_listener({})
    server = _server()
    _report(listener, server, "unlimited_weapons", player="Pilot")
    message = wiring["alerts"][0]["message"]
    assert f"Player Pilot (ucid-1) on {server.name}" in message
    assert "unlimited_weapons: unlimited_weapons detail" in message
    assert "Logged for review — nothing was sanctioned." in message
    _assert_plain_alert_text(message)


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


def test_alerts_mention_false_posts_without_ping_for_suspicious_activity(wiring):
    listener = _make_listener({"alerts": {"mention": False}})
    _report(listener, _server(), "fuel")
    assert len(wiring["alerts"]) == 1
    assert wiring["alerts"][0]["mention"] is False


def test_alerts_mention_false_posts_without_ping_for_injected_spawn(wiring):
    listener = _make_listener({"alerts": {"mention": False}})
    _birth(listener, _server())
    assert len(wiring["alerts"]) == 1
    assert wiring["alerts"][0]["mention"] is False


@pytest.mark.parametrize("config", [{}, {"alerts": {"mention": True}}])
def test_alerts_mention_defaults_to_true_for_suspicious_activity(wiring, config):
    listener = _make_listener(config)
    _report(listener, _server(), "fuel")
    assert wiring["alerts"][0]["mention"] is True


@pytest.mark.parametrize("config", [{}, {"alerts": {"mention": True}}])
def test_alerts_mention_defaults_to_true_for_injected_spawn(wiring, config):
    listener = _make_listener(config)
    _birth(listener, _server())
    assert wiring["alerts"][0]["mention"] is True


def test_the_schema_declares_the_screenshot_key_on_every_detector():
    from pathlib import Path
    from ruamel.yaml import YAML

    schema_path = Path(__file__).resolve().parent.parent / "plugins/anticheat/schemas/anticheat_schema.yaml"
    schema = YAML(typ="safe").load(schema_path.read_text(encoding="utf-8"))
    detectors = schema["schema;element_schema"]["mapping"]["detectors"]["mapping"]
    assert set(detectors) == DETECTOR_NAMES
    evidence = {"fuel", "fuel_flatline", "envelope", "immortal", "allowed_weapons",
                "unlimited_weapons"}
    assert "screenshot" not in detectors["injected_spawn"]["mapping"]
    for name in DETECTOR_NAMES - {"injected_spawn"}:
        block = detectors[name]["mapping"]["screenshot"]
        assert block["type"] == "str"
        assert block["nullable"] is False
        assert block["enum"] == ["none", "evidence", "alert", "both"]
        expected = "evidence" if name in evidence else "none"
        assert block["default"] == expected
        assert block["example"] == expected
        assert "ac_screenshots" in block["desc"]
    screenshots = schema["schema;element_schema"]["mapping"]["screenshots"]["mapping"]
    assert set(screenshots) == {"takeoff", "channel"}
    assert screenshots["takeoff"]["enum"] == ["none", "evidence", "alert", "both"]
    assert screenshots["takeoff"]["default"] == "evidence"
    assert screenshots["channel"]["type"] == "int"
    assert screenshots["channel"]["nullable"] is False
    assert screenshots["channel"]["example"] == "1122334455667788"
    assert "takeoff screenshot alerts only" in screenshots["channel"]["desc"]
    assert "on_takeoff" not in screenshots and "deliver" not in screenshots


def test_the_schema_declares_the_alerts_mention_key():
    from pathlib import Path
    from ruamel.yaml import YAML

    schema_path = Path(__file__).resolve().parent.parent / "plugins/anticheat/schemas/anticheat_schema.yaml"
    schema = YAML(typ="safe").load(schema_path.read_text(encoding="utf-8"))
    block = schema["schema;element_schema"]["mapping"]["alerts"]["mapping"]["mention"]
    assert block["type"] == "bool"
    assert block["nullable"] is False
    assert block["desc"] == (
        "Post the alert without pinging admins when false; the message is still sent."
    )
    assert block["example"] == "true"


def test_the_schema_declares_the_restart_grace_key():
    from pathlib import Path
    from ruamel.yaml import YAML

    schema_path = Path(__file__).resolve().parent.parent / "plugins/anticheat/schemas/anticheat_schema.yaml"
    schema = YAML(typ="safe").load(schema_path.read_text(encoding="utf-8"))
    block = schema["schema;element_schema"]["mapping"]["detectors"]["mapping"][
        "hit_without_shot"]["mapping"]["restart_grace_s"]
    assert block["type"] == "float"
    assert block["range"] == {"min": 0, "max": 900}
    assert block["example"] == "180"
    assert "window_s" in block["desc"]


def test_displacement_max_gap_defaults_to_5():
    assert DETECTOR_DEFAULTS["displacement"]["max_gap_s"] == 5.0


def test_envelope_max_speed_defaults_to_1100():
    assert DETECTOR_DEFAULTS["envelope"]["max_speed_ms"] == 1100.0


def test_the_schema_declares_the_envelope_max_speed_key():
    block = _schema_element_mapping()["detectors"]["mapping"]["envelope"]["mapping"]["max_speed_ms"]
    assert block["type"] == "float"
    assert block["range"] == {"min": 0, "max": 5000}
    assert block["example"] == "1100"
    assert "0 disables" in block["desc"]
    assert "speedMax" in block["desc"]


def test_envelope_speed_margin_defaults_to_1_25():
    assert DETECTOR_DEFAULTS["envelope"]["speed_margin"] == 1.25


def test_the_schema_declares_the_envelope_speed_margin_key():
    block = _schema_element_mapping()["detectors"]["mapping"]["envelope"]["mapping"]["speed_margin"]
    assert block["type"] == "float"
    assert block["range"] == {"min": 1, "max": 3}
    assert block["example"] == "1.25"
    assert "level-flight top speed" in block["desc"]


def test_envelope_dive_descent_defaults_to_20():
    assert DETECTOR_DEFAULTS["envelope"]["dive_descent_ms"] == 20.0


def test_the_schema_declares_the_envelope_dive_descent_key():
    block = _schema_element_mapping()["detectors"]["mapping"]["envelope"]["mapping"][
        "dive_descent_ms"]
    assert block["type"] == "float"
    assert block["range"] == {"min": 0, "max": 200}
    assert block["example"] == "20.0"
    assert "0 disables the exemption" in block["desc"]
    assert "gravity" in block["desc"]


def test_envelope_gross_speed_factor_defaults_to_1_6():
    assert DETECTOR_DEFAULTS["envelope"]["gross_speed_factor"] == 1.6


def test_the_schema_declares_the_envelope_gross_speed_factor_key():
    block = _schema_element_mapping()["detectors"]["mapping"]["envelope"]["mapping"][
        "gross_speed_factor"]
    assert block["type"] == "float"
    assert block["range"] == {"min": 1, "max": 10}
    assert block["example"] == "1.6"
    assert "critical immediately" in block["desc"]
    assert "statistical" in block["desc"]
    assert "regardless of vertical speed" in block["desc"]
    assert "mach-9 cheat" in block["desc"]


def test_the_schema_declares_the_displacement_max_gap_key():
    from pathlib import Path
    from ruamel.yaml import YAML

    schema_path = Path(__file__).resolve().parent.parent / "plugins/anticheat/schemas/anticheat_schema.yaml"
    schema = YAML(typ="safe").load(schema_path.read_text(encoding="utf-8"))
    block = schema["schema;element_schema"]["mapping"]["detectors"]["mapping"][
        "displacement"]["mapping"]["max_gap_s"]
    assert block["type"] == "float"
    assert block["range"] == {"min": 1, "max": 60}
    assert block["example"] == "5.0"
    assert "gap" in block["desc"]


def test_hit_without_shot_restart_grace_defaults_to_180():
    assert DETECTOR_DEFAULTS["hit_without_shot"]["restart_grace_s"] == 180.0


def test_hit_without_shot_window_defaults_to_180():
    assert DETECTOR_DEFAULTS["hit_without_shot"]["window_s"] == 180.0


def test_the_schema_declares_the_hit_without_shot_window_key():
    from pathlib import Path
    from ruamel.yaml import YAML

    schema_path = Path(__file__).resolve().parent.parent / "plugins/anticheat/schemas/anticheat_schema.yaml"
    schema = YAML(typ="safe").load(schema_path.read_text(encoding="utf-8"))
    block = schema["schema;element_schema"]["mapping"]["detectors"]["mapping"][
        "hit_without_shot"]["mapping"]["window_s"]
    assert block["type"] == "float"
    assert block["range"] == {"min": 5, "max": 900}
    assert block["example"] == "180"
    assert "longest guided weapon" in block["desc"]


def test_hit_inside_the_restart_grace_is_not_a_finding():
    ledger = ShotLedger()
    ledger.started = 1000.0
    assert ledger.check_hit(1010.0, "Pilot", "AIM-120C", 20000.0) == []


def test_hit_at_150_s_inside_the_restart_grace_is_not_a_finding():
    ledger = ShotLedger()
    ledger.started = 1000.0
    assert ledger.check_hit(1150.0, "Pilot", "GBU-32", 20000.0) == []


def test_hit_at_200_s_after_the_restart_grace_is_a_finding():
    ledger = ShotLedger()
    ledger.started = 1000.0
    findings = ledger.check_hit(1200.0, "Pilot", "GBU-32", 20000.0)
    assert [f.detector for f in findings] == ["hit_without_shot"]


def test_hit_after_the_restart_grace_is_a_finding():
    ledger = ShotLedger()
    ledger.started = 1000.0
    findings = ledger.check_hit(1181.0, "Pilot", "AIM-120C", 20000.0)
    assert [f.detector for f in findings] == ["hit_without_shot"]


def test_restart_grace_zero_flags_immediately():
    ledger = ShotLedger({"hit_without_shot": {"restart_grace_s": 0}})
    ledger.started = 1000.0
    findings = ledger.check_hit(1000.0, "Pilot", "AIM-120C", 20000.0)
    assert [f.detector for f in findings] == ["hit_without_shot"]


def test_reset_restarts_the_restart_grace(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr("plugins.anticheat.detectors.time.monotonic", lambda: clock["now"])
    ledger = ShotLedger()
    ledger.started = 1000.0
    clock["now"] = 1061.0
    ledger.reset()
    assert ledger.started == 1061.0
    assert ledger.check_hit(1070.0, "Pilot", "AIM-120C", 20000.0) == []


def test_gun_hit_during_the_restart_grace_is_still_checked_by_range():
    ledger = ShotLedger({"hit_without_shot": {"restart_grace_s": 180.0}})
    ledger.started = 1000.0
    findings = ledger.check_hit(1010.0, "Pilot", "Gun", 15000.0)
    assert [f.detector for f in findings] == ["gun_range"]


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


def test_injected_spawn_alert_message_is_plain_text_and_complete(wiring):
    listener = _make_listener({})
    server = _server()
    _birth(listener, server)
    message = wiring["alerts"][0]["message"]
    assert "5 objects" in message
    assert f"on {server.name}" in message
    assert "Mission time:" in message
    assert "nothing was sanctioned" in message
    _assert_plain_alert_text(message)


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
    detections = DetectorSet({"fuel": {"cooldown_s": 30.0},
                              "displacement": {"max_gap_s": 60.0}})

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
    assert set(alerts) == {"enabled", "cooldown_s", "mention"}
    detectors = element["detectors"]["mapping"]
    assert set(detectors) == {
        "fuel", "fuel_flatline", "envelope", "displacement",
        "gun_range", "hit_without_shot", "injected_spawn", "unlimited_weapons",
        "immortal", "allowed_weapons",
    }
    assert set(detectors["fuel"]["mapping"]) == {"enabled", "alert", "screenshot", "cooldown_s", "gauge_floor", "give_up_s"}
    assert set(detectors["fuel_flatline"]["mapping"]) == {"enabled", "alert", "screenshot", "cooldown_s", "window_s"}
    assert set(detectors["envelope"]["mapping"]) == {
        "enabled", "alert", "screenshot", "cooldown_s", "g_limit_default", "g_margin", "window_s",
        "max_speed_ms", "speed_margin", "dive_descent_ms", "gross_speed_factor",
    }
    assert set(detectors["displacement"]["mapping"]) == {
        "enabled", "alert", "screenshot", "cooldown_s", "margin", "max_gap_s",
    }
    assert set(detectors["gun_range"]["mapping"]) == {"enabled", "alert", "screenshot", "cooldown_s", "max_range_m"}
    assert set(detectors["hit_without_shot"]["mapping"]) == {
        "enabled", "alert", "screenshot", "cooldown_s", "window_s", "restart_grace_s",
    }
    assert set(detectors["injected_spawn"]["mapping"]) == {
        "enabled", "alert", "window_s", "min_events", "cooldown_s",
    }
    assert set(detectors["unlimited_weapons"]["mapping"]) == {
        "enabled", "alert", "screenshot", "cooldown_s", "warmup_s",
    }
    assert set(detectors["immortal"]["mapping"]) == {
        "enabled", "alert", "screenshot", "cooldown_s", "min_damage", "min_hits",
        "window_s", "settle_s",
    }
    assert set(detectors["allowed_weapons"]["mapping"]) == {
        "enabled", "alert", "screenshot", "cooldown_s", "exemptions", "data_file",
    }
    exemptions = detectors["allowed_weapons"]["mapping"]["exemptions"]
    assert exemptions["type"] == "map"
    assert exemptions["allowempty"] is True
    exemption_entry = exemptions["mapping"]["regex;(.+)"]
    assert exemption_entry["type"] == "seq"
    assert exemption_entry["sequence"] == [{"type": "str", "nullable": False}]
    assert detectors["allowed_weapons"]["mapping"]["data_file"]["type"] == "str"
    warmup = detectors["unlimited_weapons"]["mapping"]["warmup_s"]
    assert warmup["type"] == "float"
    assert warmup["range"] == {"min": 0, "max": 120}
    assert warmup["example"] == "10"
    for name in ("fuel", "fuel_flatline", "envelope", "displacement", "gun_range",
                 "hit_without_shot", "immortal", "allowed_weapons"):
        cooldown = detectors[name]["mapping"]["cooldown_s"]
        assert cooldown["type"] == "float"
        assert cooldown["range"] == {"min": 1, "max": 600}
        assert cooldown["example"] == "30"
    injected = detectors["injected_spawn"]["mapping"]["cooldown_s"]
    assert injected["range"] == {"min": 10, "max": 3600}
    assert injected["example"] == "120"


# --------------------------------------------------------------- diagnostic probe block

def test_the_schema_declares_the_probe_block_default_off():
    from pathlib import Path
    from ruamel.yaml import YAML

    schema_path = Path(__file__).resolve().parent.parent / "plugins/anticheat/schemas/anticheat_schema.yaml"
    schema = YAML(typ="safe").load(schema_path.read_text(encoding="utf-8"))
    element = schema["schema;element_schema"]["mapping"]
    probe = element["probe"]
    assert probe["desc"] == "temporary diagnostic"
    assert set(probe["mapping"]) == {"ammo", "shots", "timing"}
    for name in ("ammo", "shots", "timing"):
        block = probe["mapping"][name]
        assert block["type"] == "bool"
        assert block["example"] == "false"


def test_the_schema_declares_the_alert_channel_key():
    from pathlib import Path
    from ruamel.yaml import YAML

    schema_path = Path(__file__).resolve().parent.parent / "plugins/anticheat/schemas/anticheat_schema.yaml"
    schema = YAML(typ="safe").load(schema_path.read_text(encoding="utf-8"))
    element = schema["schema;element_schema"]["mapping"]
    block = element["channel"]
    assert block["type"] == "int"
    assert block["nullable"] is False
    assert block["desc"] == (
        "Discord channel id for anti-cheat alerts and takeoff screenshots; "
        "absent = the server's admin channel."
    )
    assert block["example"] == "1122334455667788"


def test_the_schema_declares_ammo_sample_seconds():
    from pathlib import Path
    from ruamel.yaml import YAML

    schema_path = Path(__file__).resolve().parent.parent / "plugins/anticheat/schemas/anticheat_schema.yaml"
    schema = YAML(typ="safe").load(schema_path.read_text(encoding="utf-8"))
    element = schema["schema;element_schema"]["mapping"]
    block = element["ammo_sample_seconds"]
    assert block["type"] == "float"
    assert block["range"] == {"min": 0.5, "max": 30}
    assert block["example"] == "2.0"


class _SamplingServer:
    def __init__(self):
        self.name = "Gotland"
        self.current_mission = None
        self.sent: list[dict] = []

    async def send_to_dcs(self, message: dict) -> None:
        self.sent.append(message)


def test_start_sampling_payload_is_unchanged_when_probe_is_off():
    listener = _make_listener({})
    server = _SamplingServer()
    asyncio.run(listener._start_sampling(server))
    assert server.sent == [{
        'command': 'startSampling', 'hz': 5, 'flush_s': 1,
        'ammo_sample_seconds': 2.0,
    }]


def test_start_sampling_forwards_ammo_sample_seconds():
    listener = _make_listener({"ammo_sample_seconds": 4.5})
    server = _SamplingServer()
    asyncio.run(listener._start_sampling(server))
    assert server.sent[0]["ammo_sample_seconds"] == 4.5


def test_start_sampling_forwards_the_probe_switches_when_on():
    listener = _make_listener({"probe": {"ammo": True}})
    server = _SamplingServer()
    asyncio.run(listener._start_sampling(server))
    assert server.sent[0]["probe_ammo"] is True
    assert "probe_shots" not in server.sent[0]

    listener = _make_listener({"probe": {"ammo": True, "shots": True}})
    server = _SamplingServer()
    asyncio.run(listener._start_sampling(server))
    assert server.sent[0]["probe_ammo"] is True
    assert server.sent[0]["probe_shots"] is True


def test_probe_shots_logs_the_raw_event_only_when_on(wiring, caplog):
    data = {
        "eventName": "S_EVENT_SHOT",
        "time": 42.5,
        "initiator": {"name": "Pilot", "type": "unit"},
        "weapon": {"name": "AIM-120C", "type": "missile"},
        "shell": {"type": "unit"},
    }

    listener = _make_listener({})
    server = _server()
    with caplog.at_level(logging.INFO, logger="tests.anticheat"):
        asyncio.run(AnticheatEventListener.onMissionEvent.callback(listener, server, data))
    assert not any("Anticheat probe shot" in record.message for record in caplog.records)
    assert "AIM-120C" in str(listener._state(server).ledger.shots)

    caplog.clear()
    listener = _make_listener({"probe": {"shots": True}})
    server = _server()
    with caplog.at_level(logging.INFO, logger="tests.anticheat"):
        asyncio.run(AnticheatEventListener.onMissionEvent.callback(listener, server, data))
    logged = [record for record in caplog.records if "Anticheat probe shot" in record.message]
    assert len(logged) == 1
    assert logged[0].levelno == logging.INFO
    assert "AIM-120C" in logged[0].getMessage()
    assert "S_EVENT_SHOT" in logged[0].getMessage()
    assert "AIM-120C" in str(listener._state(server).ledger.shots)


AMMO_ROW = [
    "Pilot", "F-16C_50", 0.5, 1.0, 0.0, 1000.0, 0.0, 200.0, 0.0, 0.0, 11, 1, 0,
    [{"typeName": "weapons.missiles.AIM_120C", "category": 4, "count": 2,
      "displayName": "AIM-120C"}],
]


def test_ac_samples_logs_an_ammo_block_only_when_probe_ammo_is_on(wiring, caplog):
    data = {"command": "acSamples", "t": 1.0, "rows": [AMMO_ROW]}
    listener = _make_listener({})
    server = _server()
    with caplog.at_level(logging.INFO, logger="tests.anticheat"):
        asyncio.run(AnticheatEventListener.acSamples.callback(listener, server, data))
    assert not any("Anticheat probe ammo" in record.message for record in caplog.records)
    assert listener._state(server).samples == {"Pilot": 1}
    frames = listener._parse(data)
    assert len(frames) == 1 and frames[0].name == "Pilot" and frames[0].uid == 11

    caplog.clear()
    listener = _make_listener({"probe": {"ammo": True}})
    server = _server()
    with caplog.at_level(logging.INFO, logger="tests.anticheat"):
        asyncio.run(AnticheatEventListener.acSamples.callback(listener, server, data))
    logged = [record for record in caplog.records if "Anticheat probe ammo" in record.message]
    assert len(logged) == 1
    assert logged[0].levelno == logging.INFO
    assert "AIM_120C" in logged[0].getMessage()
    assert "F-16C_50" not in logged[0].getMessage() or "Pilot" in logged[0].getMessage()
    assert listener._state(server).samples == {"Pilot": 1}


def test_ac_samples_stores_airframe_limits_per_type(wiring):
    data = {"command": "acSamples", "t": 1.0, "rows": [AMMO_ROW],
            "limits": {"F-16C_50": {"speedMax": 236.0, "NyMax": 5.9}}}
    listener = _make_listener({})
    server = _server()
    asyncio.run(AnticheatEventListener.acSamples.callback(listener, server, data))
    assert listener._state(server).limits == {
        "F-16C_50": {"speedMax": 236.0, "NyMax": 5.9},
    }


def test_mission_load_end_clears_airframe_limits(wiring):
    listener = _make_listener({})
    server = _server()
    state = listener._state(server)
    state.types["Pilot"] = "F-16C_50"
    state.limits["F-16C_50"] = {"speedMax": 236.0, "NyMax": 5.9}
    asyncio.run(AnticheatEventListener.onMissionLoadEnd.callback(listener, server, {}))
    assert state.limits == {}
    assert state.types == {}


LUA_PRELUDE = """
dcsbot = {}
__messages = {}
__now = 0.0
__scheduled = nil
__ammo_calls = 0
__ammo = {
    { count = 2, desc = { typeName = 'weapons.missiles.AIM_120C', category = 4, displayName = 'AIM-120C' } },
}

function dcsbot.sendBotTable(msg, channel)
    table.insert(__messages, msg)
end

coalition = { side = { NEUTRAL = 0, RED = 1, BLUE = 2 } }
Group = { Category = { AIRPLANE = 0, HELICOPTER = 1, GROUND = 3 } }

__player = {
    getPlayerName = function(self) return 'Pilot1' end,
    getTypeName   = function(self) return 'F-16C_50' end,
    getFuel       = function(self) return 0.5 end,
    getLife       = function(self) return 1.0 end,
    getPoint      = function(self) return { x = 0, y = 1000, z = 0 } end,
    getVelocity   = function(self) return { x = 200, y = 0, z = 0 } end,
    getID         = function(self) return 11 end,
    inAir         = function(self) return true end,
    hasAttribute  = function(self, name) return false end,
    getDesc       = function(self) return { attributes = {} } end,
    isExist       = function(self) return true end,
    getGroup      = function(self) return nil end,
    getAmmo       = function(self) __ammo_calls = __ammo_calls + 1; return __ammo end
}

function coalition.getPlayerUnits(side)
    if side == 1 then
        return { __player }
    end
    return {}
end

function coalition.getGroups(side, category)
    return {}
end

timer = {
    getTime = function() return __now end,
    scheduleFunction = function(fn, args, at) __scheduled = fn; return 77 end,
    removeFunction = function(id) __scheduled = nil end
}

env = {
    info = function(msg) end,
    warning = function(msg) end
}
"""

LUA_PATH = Path(__file__).resolve().parents[1] / "plugins" / "anticheat" / "lua" / "mission.lua"


def _run_lua_probe(steps: int, dt: float = 0.2, **start_args):
    lupa = pytest.importorskip("lupa")
    runtime = lupa.LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(LUA_PRELUDE)
    runtime.execute(LUA_PATH.read_text(encoding="utf-8"))
    args = ", ".join(f"{key} = {value}" for key, value in {"hz": 5, "flush_s": 1, **start_args}.items())
    runtime.execute(f"dcsbot.startSampling({{ {args} }})")
    for step in range(steps):
        runtime.execute(f"__now = {step * dt}")
        runtime.execute("if __scheduled then __scheduled() end")
    return runtime


def _lua_list(table):
    return list(table.values()) if table is not None else []


def _lua_rows(runtime) -> list[list]:
    rows: list[list] = []
    for message in _lua_list(runtime.eval("__messages")):
        for row in _lua_list(message["rows"]):
            rows.append(_lua_list(row))
    return rows


def test_lua_sampler_samples_ammo_snapshots_even_when_probe_off():
    runtime = _run_lua_probe(steps=6)
    rows = _lua_rows(runtime)
    assert rows and all(len(row) == 13 for row in rows)
    # six 0.2 s ticks at the default 2.0 s ammo interval: one getAmmo call, on the first tick only
    assert runtime.eval("__ammo_calls") == 1


def test_lua_sampler_ships_ammo_on_change_only():
    runtime = _run_lua_probe(steps=6, probe_ammo="true")
    rows = _lua_rows(runtime)
    with_ammo = [row for row in rows if len(row) == 14]
    assert len(with_ammo) == 1, "one ammo block for the first sample, none for identical repeats"
    ammo = _lua_list(with_ammo[0][13])
    assert len(ammo) == 1
    entry = ammo[0]
    assert entry["typeName"] == "weapons.missiles.AIM_120C"
    assert entry["category"] == 4
    assert entry["count"] == 2
    assert entry["displayName"] == "AIM-120C"

    runtime.execute("__ammo[1].count = 1")
    for step in range(6, 12):
        runtime.execute(f"__now = {step * 0.2}")
        runtime.execute("if __scheduled then __scheduled() end")
    rows = _lua_rows(runtime)
    with_ammo = [row for row in rows if len(row) == 14]
    assert len(with_ammo) == 2, "the changed ammo ships one more block"
    assert _lua_list(with_ammo[1][13])[0]["count"] == 1


# --------------------------------------------------------------- shipped sample config

REPO_ROOT = Path(__file__).resolve().parent.parent
ANTICHEAT_SAMPLE = REPO_ROOT / "samples/plugins/anticheat.yaml"
ANTICHEAT_SCHEMA = REPO_ROOT / "plugins/anticheat/schemas/anticheat_schema.yaml"

DETECTOR_NAMES = {
    "fuel", "fuel_flatline", "envelope", "displacement",
    "gun_range", "hit_without_shot", "injected_spawn", "unlimited_weapons",
    "immortal", "allowed_weapons",
}


def _load_yaml(path: Path) -> dict:
    from ruamel.yaml import YAML

    return YAML(typ="safe").load(path.read_text(encoding="utf-8"))


def _schema_element_mapping() -> dict:
    return _load_yaml(ANTICHEAT_SCHEMA)["schema;element_schema"]["mapping"]


def _assert_same_shape(sample: dict, schema: dict) -> None:
    """Every schema map key is present in the sample block, and no other key is.

    A schema block whose mapping only declares ``regex;(.+)`` accepts any key: each sample
    entry is checked against that regex block's own mapping when it declares one.
    """
    for key, block in schema.items():
        assert key in sample, f"sample is missing {key}"
        mapping = block.get("mapping")
        if mapping is None:
            continue
        assert isinstance(sample[key], dict), f"{key} must be a block"
        if all(str(name).startswith("regex;") for name in mapping):
            nested = next(iter(mapping.values())).get("mapping")
            if nested is not None:
                for entry in sample[key].values():
                    assert isinstance(entry, dict), f"{key} entries must be blocks"
                    assert set(entry) == set(nested), (
                        f"{key} entry keys differ: "
                        f"missing {sorted(set(nested) - set(entry))}, "
                        f"unknown {sorted(set(entry) - set(nested))}")
                    _assert_same_shape(entry, nested)
            continue
        assert set(sample[key]) == set(mapping), (
            f"sample {key} keys differ: "
            f"missing {sorted(set(mapping) - set(sample[key]))}, "
            f"unknown {sorted(set(sample[key]) - set(mapping))}")
        _assert_same_shape(sample[key], mapping)


def _assert_value_types(sample: dict, schema: dict) -> None:
    """Each sample leaf value has the type and enum membership the schema declares."""
    for key, block in schema.items():
        if key not in sample:
            continue
        mapping = block.get("mapping")
        if mapping is not None:
            _assert_value_types(sample[key], mapping)
            continue
        value = sample[key]
        declared = block.get("type")
        if declared == "bool":
            assert isinstance(value, bool), f"{key} must be a bool"
        elif declared == "int":
            assert isinstance(value, int) and not isinstance(value, bool), f"{key} must be an int"
        elif declared == "float":
            assert (isinstance(value, (int, float)) and not isinstance(value, bool)), (
                f"{key} must be a number")
        elif declared == "str":
            assert isinstance(value, str), f"{key} must be a string"
        enum = block.get("enum")
        if enum is not None:
            assert value in enum, f"{key} must be one of {enum}"


README = REPO_ROOT / "plugins/anticheat/README.md"


def _readme_yaml_block() -> str:
    text = README.read_text(encoding="utf-8")
    start = text.index("```yaml\n") + len("```yaml\n")
    end = text.index("```", start)
    return text[start:end]


def test_the_readme_yaml_block_parses_to_the_sample_default():
    from ruamel.yaml import YAML

    block = _readme_yaml_block()
    assert YAML(typ="safe").load(block) == _load_yaml(ANTICHEAT_SAMPLE)


def test_every_readme_yaml_key_line_carries_a_comment():
    lines = [line for line in _readme_yaml_block().splitlines() if line.strip()]
    uncommented = [line for line in lines
                   if line != "DEFAULT:" and not line.lstrip().startswith("#") and "#" not in line]
    assert uncommented == [], f"README yaml keys without a comment: {uncommented}"


def test_the_sample_config_exists_parses_and_only_default_is_live():
    assert ANTICHEAT_SAMPLE.is_file(), "samples/plugins/anticheat.yaml is missing"
    sample = _load_yaml(ANTICHEAT_SAMPLE)
    assert isinstance(sample, dict)
    assert set(sample) == {"DEFAULT"}, "the per-instance example must stay commented out"
    assert isinstance(sample["DEFAULT"], dict)


def test_the_sample_default_carries_every_schema_key_and_nothing_else():
    schema = _schema_element_mapping()
    sample = _load_yaml(ANTICHEAT_SAMPLE)["DEFAULT"]
    expected = {key: block for key, block in schema.items() if key != "channel"}
    expected["screenshots"] = {
        **expected["screenshots"],
        "mapping": {key: block for key, block in expected["screenshots"]["mapping"].items()
                    if key != "channel"},
    }
    _assert_same_shape(sample, expected)
    assert set(sample) == set(expected)
    assert set(sample["detectors"]) == DETECTOR_NAMES
    _assert_value_types(sample, expected)


def test_the_sample_detector_blocks_equal_the_code_defaults():
    sample = _load_yaml(ANTICHEAT_SAMPLE)["DEFAULT"]
    assert sample["detectors"] == DETECTOR_DEFAULTS


def test_the_sample_top_level_values_match_the_code_defaults():
    sample = _load_yaml(ANTICHEAT_SAMPLE)["DEFAULT"]
    assert sample["enabled"] is True
    assert sample["samples_per_second"] == 5
    assert sample["flush_seconds"] == 1
    assert sample["ammo_sample_seconds"] == 2.0
    assert sample["alerts"] == {"enabled": True, "cooldown_s": 300.0, "mention": True}
    assert sample["screenshots"] == {"takeoff": "evidence"}
    assert sample["probe"] == {"ammo": False, "shots": False, "timing": False}


def test_the_sample_documents_channel_as_an_optional_comment():
    text = ANTICHEAT_SAMPLE.read_text(encoding="utf-8")
    assert "channel" in _schema_element_mapping()
    assert "channel" not in _load_yaml(ANTICHEAT_SAMPLE)["DEFAULT"]
    channel_line = next((line for line in text.splitlines()
                         if line.lstrip().startswith("# channel:")), None)
    assert channel_line is not None, "the sample does not document the optional channel key"
    assert "# channel: 1122334455667788" in channel_line
    assert "absent" in channel_line and "admin channel" in channel_line


def test_the_sample_comments_the_screenshots_channel_as_an_optional_key():
    text = ANTICHEAT_SAMPLE.read_text(encoding="utf-8")
    sample = _load_yaml(ANTICHEAT_SAMPLE)["DEFAULT"]
    assert "channel" in _schema_element_mapping()["screenshots"]["mapping"]
    assert sample["screenshots"] == {"takeoff": "evidence"}
    assert "channel" not in sample["screenshots"]
    lines = text.splitlines()
    screenshots_index = next(index for index, line in enumerate(lines)
                             if line.lstrip().startswith("screenshots:"))
    takeoff_index = next(index for index, line in enumerate(lines)
                         if line.lstrip().startswith("takeoff:"))
    screenshot_channel = next((line for line in lines[screenshots_index:takeoff_index]
                               if line.lstrip().startswith("# channel:")), None)
    assert screenshot_channel is not None, \
        "the sample does not document the optional screenshots.channel key"
    assert "# channel: 1122334455667788" in screenshot_channel
    assert "takeoff screenshot alerts only" in screenshot_channel


def test_the_sample_comments_a_per_instance_override_example():
    text = ANTICHEAT_SAMPLE.read_text(encoding="utf-8")
    assert any(line.startswith("# Gotland:") for line in text.splitlines())
    assert any(line.lstrip().startswith("#   samples_per_second:")
               for line in text.splitlines())


def test_screenshot_defaults_agree_across_code_sample_and_schema():
    evidence = {"fuel", "fuel_flatline", "envelope", "immortal", "allowed_weapons",
                "unlimited_weapons"}
    sample = _load_yaml(ANTICHEAT_SAMPLE)["DEFAULT"]
    schema = _schema_element_mapping()
    for name in DETECTOR_NAMES:
        schema_block = schema["detectors"]["mapping"][name]["mapping"]
        if name == "injected_spawn":
            assert "screenshot" not in DETECTOR_DEFAULTS[name]
            assert "screenshot" not in sample["detectors"][name]
            assert "screenshot" not in schema_block
            assert "screenshot" not in detector_settings({}, name)
            assert "screenshot" not in detector_settings(
                {"injected_spawn": {"screenshot": "evidence"}}, name)
            continue
        expected = "evidence" if name in evidence else "none"
        assert DETECTOR_DEFAULTS[name]["screenshot"] == expected
        assert sample["detectors"][name]["screenshot"] == expected
        assert schema_block["screenshot"]["default"] == expected
