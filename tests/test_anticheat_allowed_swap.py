"""Allowed-weapons matrix swap: running-mission refresh keeps state and drops the stale finding."""
from __future__ import annotations

import asyncio
import logging
import types
from pathlib import Path

import pytest

from plugins.anticheat import allowlist as al
from plugins.anticheat.allowlist import (
    general_fingerprint, merge_runtime_weapons, resolve_allowlist,
)
from plugins.anticheat.detectors import AllowedWeaponsWatch
from plugins.anticheat.listener import AnticheatEventListener

lupa = pytest.importorskip("lupa")

CLSID_GBU10 = "{51F9AAE5-964F-4D21-83FB-502E3BFE5F8A}"
AIM120 = "weapons.missiles.AIM_120C"
GBU10 = "weapons.bombs.GBU_10"
R73 = "weapons.missiles.R_73"

WS_TYPES_LUA = """wsType_Weapon = 4
wsType_Missile = 4
wsType_AA_Missile = 7
wsType_Bomb = 5
wsType_Bomb_A = 9
-- Air-to-Air missiles.
R_73 = 2;
-- Bombs. Bombs.
GBU_10 = 36;
"""

WEAPON_PACK = """
local aim = { name = "AIM_120C", wsTypeOfWeapon = {4, 4, 7, 1} }
local gbu = { name = "GBU_10", wsTypeOfWeapon = {4, 5, 36, 36} }
local r73 = { name = "R_73", wsTypeOfWeapon = {4, 4, 7, 2} }
declare_weapon(aim)
declare_weapon(gbu)
declare_weapon(r73)
declare_loadout({ CLSID = "{AIM120}", attribute = aim.wsTypeOfWeapon })
declare_loadout({ CLSID = "{GBU10}", attribute = gbu.wsTypeOfWeapon })
declare_loadout({ CLSID = "{R73}", attribute = r73.wsTypeOfWeapon })
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_dcs(root: Path) -> Path:
    dcs = root / "dcs"
    _write(dcs / "Scripts" / "Database" / "wsTypes.lua", WS_TYPES_LUA)
    _write(dcs / "CoreMods" / "aircraft" / "AircraftWeaponPack" / "entry.lua", WEAPON_PACK)
    # GBU_10 is known globally through the A-10A but only reaches the F-16C_50 through the
    # runtime CLSID resolution of CLSID_GBU10.
    _write(dcs / "CoreMods" / "aircraft" / "A10A" / "A10A.lua", """
local stations = {
    { CLSID = "{AIM120}" },
    { CLSID = "{GBU10}" },
    { CLSID = "{R73}" },
}
local plane = { Name = "A-10A", Pylons = { pylon(1, 0, 0, 0, 0, {}, stations, 1) } }
add_aircraft(plane)
""")
    _write(dcs / "CoreMods" / "aircraft" / "F16C" / "F16C.lua", f"""
local stations = {{
    {{ CLSID = "{{AIM120}}" }},
    {{ CLSID = "{CLSID_GBU10}" }},
}}
local plane = {{ Name = "F-16C_50", Pylons = {{ pylon(1, 0, 0, 0, 0, {{}}, stations, 1) }} }}
add_aircraft(plane)
""")
    return dcs


@pytest.fixture
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(al, "CACHE_ROOT", tmp_path / "cache")
    al.clear_general_fingerprint_cache()
    yield tmp_path / "cache"
    al.clear_general_fingerprint_cache()


def _make_listener(config: dict) -> AnticheatEventListener:
    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = logging.getLogger("tests.anticheat.swap")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(
        get_config=lambda server=None, **kwargs: config)
    return listener


def _server(dcs: Path, name: str = "Gotland", instance_name: str = "Gotland"):
    node = types.SimpleNamespace(name="node1", locals={"DCS": {"installation": str(dcs)}})
    instance = types.SimpleNamespace(name=instance_name, home=str(dcs.parent / "instance"))
    server = types.SimpleNamespace(
        name=name, node=node, instance=instance, current_mission=None,
        settings={"advanced": {}})

    async def send_to_dcs(message: dict) -> None:
        pass

    server.send_to_dcs = send_to_dcs
    return server


def _entry(type_name: str, count: int = 2) -> dict:
    return {"typeName": type_name, "category": 5, "count": count}


def _pre_runtime_state(tmp_path, isolated_cache):
    dcs = _make_dcs(tmp_path)
    fallback = tmp_path / "fallback.json"
    fallback.write_text("{}", encoding="utf-8")
    log = logging.getLogger("tests.anticheat.swap")
    initial = resolve_allowlist(str(dcs), str(dcs.parent / "instance"),
                                fallback_path=fallback, label="Gotland", log=log)
    assert initial["F-16C_50"] == frozenset({AIM120})
    config = {
        "enabled": True,
        "detectors": {"allowed_weapons": {"screenshot": "none", "cooldown_s": 1.0}},
    }
    listener = _make_listener(config)
    server = _server(dcs)
    state = listener._state(server)
    return dcs, listener, server, state


def test_running_mission_refresh_swaps_the_matrix_and_keeps_session_state(
        tmp_path, isolated_cache):
    dcs, listener, server, state = _pre_runtime_state(tmp_path, isolated_cache)
    watch = state.allowed_weapons
    assert len(watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(GBU10)])) == 1
    assert len(watch.ammo_snapshot(2.0, "Pilot", "F-16C_50", [_entry(R73)])) == 1

    fingerprint = general_fingerprint(str(dcs))
    assert merge_runtime_weapons(fingerprint, {CLSID_GBU10: GBU10}) == 1
    asyncio.run(AnticheatEventListener._refresh_allowed_weapons(listener, server, state))
    # the runtime station table is not cached yet: checks stay suspended after the swap
    assert watch.suspended is True
    asyncio.run(AnticheatEventListener.acAircraftStations.callback(
        listener, server, {"chunk_count": 0, "error": "unit database unavailable"}))
    assert watch.suspended is False

    assert state.allowed_weapons is watch, "the refresh swaps the allowlist, not the detector"
    assert GBU10 in watch.allowlist["F-16C_50"]
    assert watch.ammo_snapshot(100.0, "Pilot", "F-16C_50", [_entry(GBU10)]) == []
    # R_73 was reported before the swap and must stay deduplicated after it
    assert watch.ammo_snapshot(101.0, "Pilot", "F-16C_50", [_entry(R73)]) == []
    watch.clear_session("Pilot")
    findings = watch.ammo_snapshot(200.0, "Pilot", "F-16C_50", [_entry(R73)])
    assert len(findings) == 1, "a still-disallowed weapon is reported again for a new session"


def test_a_scheduled_refresh_suspends_checks_until_the_swap(tmp_path, isolated_cache):
    _dcs, listener, server, state = _pre_runtime_state(tmp_path, isolated_cache)
    watch = state.allowed_weapons

    async def run() -> None:
        listener._schedule_allowed_weapons_refresh(server, state)
        assert watch.suspended is True
        assert watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(GBU10)]) == []
        await state.allowed_weapons_task
        assert watch.suspended is True, "checks wait for the runtime station round too"
        await AnticheatEventListener.acAircraftStations.callback(
            listener, server, {"chunk_count": 0, "error": "unit database unavailable"})
        assert watch.suspended is False

    asyncio.run(run())
    assert state.allowed_weapons is watch
    # the refresh was a cache hit with the same matrix: the weapon ignored while suspended is
    # not remembered and is reported once checks resume
    findings = watch.ammo_snapshot(2.0, "Pilot", "F-16C_50", [_entry(GBU10)])
    assert len(findings) == 1


def test_detector_swap_keeps_dedupe_and_escalation(tmp_path):
    watch = AllowedWeaponsWatch(
        {"allowed_weapons": {"cooldown_s": 1.0}},
        {"F-16C_50": [AIM120], "FA-18C_hornet": [AIM120, GBU10, R73]})
    assert len(watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(GBU10)])) == 1
    assert len(watch.ammo_snapshot(3.0, "Pilot", "F-16C_50", [_entry(R73)])) == 1
    watch.suspend()
    assert watch.ammo_snapshot(5.0, "Pilot", "F-16C_50", [_entry(AIM120)]) == []
    watch.set_allowlist({"F-16C_50": [AIM120, GBU10], "FA-18C_hornet": [AIM120, GBU10, R73]})
    assert watch.suspended is False
    assert watch.ammo_snapshot(100.0, "Pilot", "F-16C_50", [_entry(GBU10)]) == []
    assert watch.ammo_snapshot(101.0, "Pilot", "F-16C_50", [_entry(R73)]) == []
