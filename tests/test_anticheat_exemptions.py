"""Mission exemptions: the acExemptions parser, listener storage and detector suppression.

The sampler ships one ``acExemptions`` payload per mission: the mission-wide forcedOptions
switches and the names of groups/units carrying a ``SetImmortal`` action. No database is
reached: every ``writes`` call is monkeypatched and ``BotService.alert`` is a recording stub.
"""
from __future__ import annotations

import asyncio
import logging
import types

from pathlib import Path

import pytest

from core.services.registry import ServiceRegistry
from plugins.anticheat import writes
from plugins.anticheat.listener import (
    AnticheatEventListener, MissionExemptions, parse_exemptions,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------- config/schema pins

def test_schema_and_sample_do_not_declare_a_mission_exemption_toggle():
    from ruamel.yaml import YAML

    schema = YAML(typ="safe").load(
        (REPO_ROOT / "plugins/anticheat/schemas/anticheat_schema.yaml").read_text(encoding="utf-8"))
    assert "respect_mission_options" not in schema["schema;element_schema"]["mapping"]
    sample = YAML(typ="safe").load(
        (REPO_ROOT / "samples/plugins/anticheat.yaml").read_text(encoding="utf-8"))
    assert "respect_mission_options" not in sample["DEFAULT"]


# --------------------------------------------------------------- payload parser

def test_parse_exemptions_reads_the_full_payload():
    exemptions = parse_exemptions({
        "command": "acExemptions",
        "immortal": True,
        "unlimited_fuel": True,
        "unlimited_weapons": True,
        "immortal_units": ["Hornet-1", "Hornet-1-1", " Hind-1 ", "", 7, None],
    })
    assert exemptions == MissionExemptions(
        immortal=True, unlimited_fuel=True, unlimited_weapons=True,
        immortal_units={"Hornet-1", "Hornet-1-1", "Hind-1"})


def test_parse_exemptions_defaults_everything_off():
    assert parse_exemptions({}) == MissionExemptions()
    assert parse_exemptions(None) == MissionExemptions()
    assert parse_exemptions("garbage") == MissionExemptions()


@pytest.mark.parametrize("value", [1, "true", "yes", None, [], {}])
def test_parse_exemptions_accepts_only_boolean_true_flags(value):
    exemptions = parse_exemptions({
        "immortal": value, "unlimited_fuel": value, "unlimited_weapons": value})
    assert exemptions == MissionExemptions()


def test_parse_exemptions_drops_a_non_list_unit_block():
    assert parse_exemptions({"immortal_units": "Pilot"}).immortal_units == set()
    assert parse_exemptions({"immortal_units": {"Pilot": True}}).immortal_units == set()


def test_exempts_detector_maps_the_mission_flags():
    exemptions = MissionExemptions(immortal=True, unlimited_fuel=True, unlimited_weapons=True)
    assert exemptions.exempts_detector("fuel")
    assert exemptions.exempts_detector("fuel_flatline")
    assert exemptions.exempts_detector("unlimited_weapons")
    assert exemptions.exempts_detector("immortal")
    for detector in ("envelope", "displacement", "gun_range", "hit_without_shot",
                     "injected_spawn"):
        assert not exemptions.exempts_detector(detector)
    assert not MissionExemptions().exempts_detector("fuel")


# --------------------------------------------------------------- listener harness

@pytest.fixture
def wiring(monkeypatch):
    calls = {"evidence": [], "flags": [], "alerts": []}

    async def ensure_session(apool, server_name, ucid, mission_name):
        return 7

    async def record_evidence(apool, session_id, finding, mission_time, evidence_ref=None):
        calls["evidence"].append((session_id, finding.detector, finding.severity, mission_time))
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


def _row(name: str, fuel: float, t: float, uid: int = 11, in_air: int = 1) -> list:
    return [name, "F-16C_50", fuel, 1.0, 200.0 * t, 5000.0, 0.0, 200.0, 0.0, 0.0,
            uid, in_air, 0]


def _send_ammo(listener, server, t: float, counts: dict[str, int]) -> None:
    data = {
        "command": "acSamples", "t": t, "rows": [],
        "ammo": [{
            "name": "Pilot", "uid": 11, "in_air": 1,
            "list": [{"typeName": type_name, "category": 4, "count": count}
                     for type_name, count in counts.items()],
        }],
    }
    asyncio.run(AnticheatEventListener.acSamples.callback(listener, server, data))


def _send_exemptions(listener, server, **payload) -> None:
    asyncio.run(AnticheatEventListener.acExemptions.callback(
        listener, server, {"command": "acExemptions", **payload}))


def _feed_fuel(listener, server, fuels=(0.5, 0.6, 0.7)) -> None:
    state = listener._state(server)
    state.sampling_sent = True
    state.ammo_resync_until = 0.0
    for index, fuel in enumerate(fuels):
        t = round(index * 0.2, 3)
        asyncio.run(AnticheatEventListener.acSamples.callback(
            listener, server, {"command": "acSamples", "t": t,
                               "rows": [_row("Pilot", fuel, t)]}))


def _feed_flatline(listener, server) -> None:
    state = listener._state(server)
    state.sampling_sent = True
    state.ammo_resync_until = 0.0
    for index in range(11):
        t = round(index * 0.2, 3)
        asyncio.run(AnticheatEventListener.acSamples.callback(
            listener, server, {"command": "acSamples", "t": t,
                               "rows": [_row("Pilot", 0.5, t)]}))


def _prepare_ammo_listener(listener, server):
    state = listener._state(server)
    state.sampling_sent = True
    state.ammo_resync_until = 0.0
    return state


FUEL_CONFIG = {"detectors": {"fuel": {"give_up_s": 0.0}, "fuel_flatline": {"enabled": False}}}
FLATLINE_CONFIG = {"detectors": {"fuel": {"enabled": False},
                                 "fuel_flatline": {"window_s": 2.0, "cooldown_s": 1.0}}}
WEAPONS_CONFIG = {
    "detectors": {
        "fuel": {"enabled": False},
        "fuel_flatline": {"enabled": False},
        "unlimited_weapons": {"warmup_s": 0.0},
    }
}


# --------------------------------------------------------------- fuel exemptions

def test_mission_without_flags_leaves_fuel_findings_unchanged(wiring):
    listener = _make_listener(FUEL_CONFIG)
    server = _server()
    _send_exemptions(listener, server)
    _feed_fuel(listener, server)
    assert [entry[1] for entry in wiring["evidence"]] == ["fuel"]


def test_unlimited_fuel_suppresses_fuel_findings(wiring):
    listener = _make_listener(FUEL_CONFIG)
    server = _server()
    _send_exemptions(listener, server, unlimited_fuel=True)
    _feed_fuel(listener, server)
    assert wiring["evidence"] == []
    assert wiring["flags"] == []
    assert wiring["alerts"] == []


def test_unlimited_fuel_suppresses_fuel_flatline_findings(wiring):
    baseline = _make_listener(FLATLINE_CONFIG)
    baseline_server = _server()
    _feed_flatline(baseline, baseline_server)
    assert [entry[1] for entry in wiring["evidence"]] == ["fuel_flatline"]

    wiring["evidence"].clear()
    listener = _make_listener(FLATLINE_CONFIG)
    server = _server()
    _send_exemptions(listener, server, unlimited_fuel=True)
    _feed_flatline(listener, server)
    assert wiring["evidence"] == []


# --------------------------------------------------------------- unlimited weapons exemptions

def test_unlimited_weapons_suppresses_ammo_snapshot_findings(wiring):
    baseline = _make_listener(WEAPONS_CONFIG)
    server = _server()
    _prepare_ammo_listener(baseline, server)
    _send_ammo(baseline, server, 0.0, {"weapons.missiles.AIM_9X": 2})
    _send_ammo(baseline, server, 20.0, {"weapons.missiles.AIM_9X": 3})
    assert [entry[1] for entry in wiring["evidence"]] == ["unlimited_weapons"]

    wiring["evidence"].clear()
    listener = _make_listener(WEAPONS_CONFIG)
    server = _server()
    _prepare_ammo_listener(listener, server)
    _send_exemptions(listener, server, unlimited_weapons=True)
    _send_ammo(listener, server, 0.0, {"weapons.missiles.AIM_9X": 2})
    _send_ammo(listener, server, 20.0, {"weapons.missiles.AIM_9X": 3})
    assert wiring["evidence"] == []


def test_unlimited_weapons_suppresses_shot_findings(wiring):
    listener = _make_listener(WEAPONS_CONFIG)
    server = _server()
    _prepare_ammo_listener(listener, server)
    _send_exemptions(listener, server, unlimited_weapons=True)
    _send_ammo(listener, server, 0.0, {"weapons.missiles.AIM_9X": 1})
    shot = {
        "eventName": "S_EVENT_SHOT", "time": 25.0,
        "initiator": {"name": "Pilot", "type": "UNIT", "unit": {"id_": 0x102E002}},
        "weapon": {"name": "weapons.missiles.AIM_9X", "id": 0x1050002},
    }
    for _ in range(2):
        asyncio.run(AnticheatEventListener.onMissionEvent.callback(listener, server, shot))
    assert wiring["evidence"] == []


def test_ammo_snapshot_findings_still_fire_without_the_flag(wiring):
    listener = _make_listener(WEAPONS_CONFIG)
    server = _server()
    _prepare_ammo_listener(listener, server)
    _send_exemptions(listener, server)
    _send_ammo(listener, server, 0.0, {"weapons.missiles.AIM_9X": 2})
    _send_ammo(listener, server, 20.0, {"weapons.missiles.AIM_9X": 3})
    assert [entry[1] for entry in wiring["evidence"]] == ["unlimited_weapons"]


# --------------------------------------------------------------- immortal units

def test_immortal_units_are_matched_by_player_name(wiring):
    listener = _make_listener({})
    server = _server()
    _send_exemptions(listener, server, immortal_units=["Pilot", "Flight 1"])
    state = listener._state(server)
    assert listener._immortal_exempt(server, state, "Pilot") is True
    assert listener._immortal_exempt(server, state, "Other") is False
    assert state.exemptions.exempts_unit("Flight 1") is True


def test_mission_wide_immortal_is_stored_and_exposed(wiring):
    listener = _make_listener({})
    server = _server()
    _send_exemptions(listener, server, immortal=True)
    state = listener._state(server)
    assert state.exemptions.immortal is True
    assert state.exemptions.exempts_detector("immortal") is True
    assert listener._immortal_exempt(server, state, "Anybody") is True


# --------------------------------------------------------------- exemptions always apply

def test_mission_exemptions_always_apply(wiring):
    listener = _make_listener({**FUEL_CONFIG, "respect_mission_options": False})
    server = _server()
    _send_exemptions(listener, server, unlimited_fuel=True, immortal=True,
                     immortal_units=["Pilot"])
    state = listener._state(server)
    assert listener._immortal_exempt(server, state, "Pilot") is True
    assert listener._immortal_exempt(server, state, "Other") is True
    assert listener._detector_exempt(server, state, "fuel") is True
    _feed_fuel(listener, server)
    assert wiring["evidence"] == []


def test_one_notice_is_logged_per_mission_and_option(wiring, caplog):
    listener = _make_listener({})
    server = _server()
    with caplog.at_level(logging.INFO, logger="tests.anticheat"):
        _send_exemptions(listener, server, unlimited_fuel=True, unlimited_weapons=True)
        _send_exemptions(listener, server, unlimited_fuel=True, unlimited_weapons=True)
    messages = [record.getMessage() for record in caplog.records]
    assert len([m for m in messages if "unlimited fuel" in m]) == 1
    assert len([m for m in messages if "unlimited weapons" in m]) == 1


# --------------------------------------------------------------- reset on mission load

def test_mission_load_end_clears_the_exemptions(wiring):
    listener = _make_listener(FUEL_CONFIG)
    server = _server()
    _send_exemptions(listener, server, unlimited_fuel=True, immortal=True,
                     immortal_units=["Pilot"])
    state = listener._state(server)
    assert state.exemptions.unlimited_fuel is True
    assert state.exemptions.immortal_units == {"Pilot"}

    asyncio.run(AnticheatEventListener.onMissionLoadEnd.callback(listener, server, {}))

    assert state.exemptions == MissionExemptions()
    assert state.exemption_logged == set()
    _feed_fuel(listener, server)
    assert [entry[1] for entry in wiring["evidence"]] == ["fuel"]
