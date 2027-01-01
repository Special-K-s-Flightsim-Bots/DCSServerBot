"""Runtime station gate: no allowed-weapons finding before the station table is resolved."""
from __future__ import annotations

import asyncio
import json
import logging
import types
from pathlib import Path

import pytest

from core import Status
from plugins.anticheat import allowlist as al
from plugins.anticheat.allowlist import (
    general_cache_path, general_fingerprint, resolve_allowlist, store_aircraft_stations,
)
from plugins.anticheat.detectors import AllowedWeaponsWatch
from plugins.anticheat.listener import AnticheatEventListener

lupa = pytest.importorskip("lupa")

AIM120 = "weapons.missiles.AIM_120C"
AIM7 = "weapons.missiles.AIM_7"
AIM7MH = "weapons.missiles.AIM_7MH"
CLSID_120 = "{AIM120}"
CLSID_7 = "{AIM7}"
CLSID_7MH = "{AIM7MH}"

WEAPON_PACK = f"""
local aim120 = {{ name = "AIM_120C", wsTypeOfWeapon = {{4, 4, 7, 1}} }}
local aim7 = {{ name = "AIM_7", wsTypeOfWeapon = {{4, 4, 7, 2}} }}
local aim7mh = {{ name = "AIM_7MH", wsTypeOfWeapon = {{4, 4, 7, 3}} }}
declare_weapon(aim120)
declare_weapon(aim7)
declare_weapon(aim7mh)
declare_loadout({{ CLSID = "{CLSID_120}", attribute = aim120.wsTypeOfWeapon }})
declare_loadout({{ CLSID = "{CLSID_7}", attribute = aim7.wsTypeOfWeapon }})
declare_loadout({{ CLSID = "{CLSID_7MH}", attribute = aim7mh.wsTypeOfWeapon }})
"""

FALLBACK = {"F-15C": [AIM120, AIM7], "Fallback_Only": [AIM120]}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _aircraft_module(dcs: Path, module: str, name: str, clsids: list[str]) -> None:
    stations = ", ".join(f'{{ CLSID = "{clsid}" }}' for clsid in clsids)
    _write(dcs / "CoreMods" / "aircraft" / module / f"{module}.lua", f'''
local plane = {{ Name = "{name}", Pylons = {{ pylon(1, 0, 0, 0, 0, {{}}, {{ {stations} }}, 1) }} }}
add_aircraft(plane)
''')


def _make_dcs(root: Path) -> Path:
    dcs = root / "dcs"
    _write(dcs / "Scripts" / "Database" / "wsTypes.lua", "")
    _write(dcs / "CoreMods" / "aircraft" / "AircraftWeaponPack" / "entry.lua", WEAPON_PACK)
    # The module station table omits AIM-7MH; only the runtime unit database has it.
    _aircraft_module(dcs, "F15C", "F-15C", [CLSID_120, CLSID_7])
    _aircraft_module(dcs, "FA18C", "FA-18C_hornet", [CLSID_120, CLSID_7MH])
    return dcs


@pytest.fixture
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(al, "CACHE_ROOT", tmp_path / "cache")
    al.clear_general_fingerprint_cache()
    yield tmp_path / "cache"
    al.clear_general_fingerprint_cache()


def _config() -> dict:
    return {
        "enabled": True,
        "detectors": {"allowed_weapons": {"screenshot": "none", "cooldown_s": 1.0}},
    }


def _make_listener(config: dict) -> AnticheatEventListener:
    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = logging.getLogger("tests.anticheat.station_gate")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(
        get_config=lambda server=None, **kwargs: config)
    return listener


def _server(dcs: Path, *, status: Status = Status.RUNNING) -> types.SimpleNamespace:
    sent: list[dict] = []
    server = types.SimpleNamespace(
        name="Gotland", current_mission=None, sent=sent, status=status,
        settings={"advanced": {}},
        node=types.SimpleNamespace(name="node1",
                                   locals={"DCS": {"installation": str(dcs)}}),
        instance=types.SimpleNamespace(name="Gotland", home=str(dcs.parent / "instance")),
    )

    async def send_to_dcs(message: dict) -> None:
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    server.get_player = lambda name=None: types.SimpleNamespace(ucid="ucid-1", name=name)
    server.get_active_players = lambda: []
    return server


def _entry(type_name: str, count: int = 2) -> dict:
    return {"typeName": type_name, "category": 5, "count": count}


def _fallback(tmp_path: Path) -> Path:
    path = tmp_path / "fallback.json"
    path.write_text(json.dumps(FALLBACK), encoding="utf-8")
    return path


def test_restart_never_uses_the_shipped_file_when_a_general_cache_exists(tmp_path, isolated_cache):
    dcs = _make_dcs(tmp_path)
    fallback = _fallback(tmp_path)
    log = logging.getLogger("tests.anticheat.station_gate.restart")
    # A valid general cache exists with the F-15C station entry the shipped file lacks.
    fingerprint = general_fingerprint(str(dcs))
    assert store_aircraft_stations(fingerprint, {"F-15C": [CLSID_120, CLSID_7, CLSID_7MH]}) == 1
    resolved = resolve_allowlist(str(dcs), str(dcs.parent / "instance"),
                                 fallback_path=fallback, label="Gotland", log=log)
    assert AIM7MH in resolved["F-15C"]
    assert general_cache_path(dcs).is_file()

    listener = _make_listener(_config())
    server = _server(dcs)
    state = listener._state(server)
    # The initial (non-generating) load reads the general cache, not the shipped matrix.
    assert state.allowed_weapons.allowlist["F-15C"] == frozenset({AIM120, AIM7, AIM7MH})
    assert "Fallback_Only" not in state.allowed_weapons.allowlist


def test_restart_keeps_checks_suspended_until_the_station_table_is_resolved(
        tmp_path, isolated_cache):
    dcs = _make_dcs(tmp_path)
    fallback = _fallback(tmp_path)
    log = logging.getLogger("tests.anticheat.station_gate.round")
    # The general cache was generated without the runtime station table: F-15C lacks AIM-7MH.
    before = resolve_allowlist(str(dcs), str(dcs.parent / "instance"),
                               fallback_path=fallback, label="Gotland", log=log)
    assert AIM7MH not in before["F-15C"]

    listener = _make_listener(_config())
    server = _server(dcs)

    async def scenario() -> None:
        await AnticheatEventListener.registerDCSServer.callback(listener, server, {})
        state = listener._state(server)
        watch = state.allowed_weapons
        task = state.allowed_weapons_task
        assert task is not None
        await task
        # The refresh swapped the matrix in, but no station map is cached yet.
        assert AIM7MH not in watch.allowlist["F-15C"]
        assert [m["command"] for m in server.sent] == ["startSampling", "acReadStations"]
        assert watch.suspended is True
        # The unresolved matrix would flag AIM-7MH on an active detector.
        active = AllowedWeaponsWatch(_config()["detectors"], watch.allowlist)
        assert active.ammo_snapshot(1.0, "Pilot", "F-15C", [_entry(AIM7MH)])
        # The live detector raises nothing while the station table is outstanding.
        assert watch.ammo_snapshot(1.0, "Pilot", "F-15C", [_entry(AIM7MH)]) == []

        await AnticheatEventListener.acAircraftStations.callback(listener, server, {
            "chunk_index": 0, "chunk_count": 1, "total_aircraft": 2,
            "round_id": server.sent[1]["round_id"],
            "aircraft": {"F-15C": [CLSID_120, CLSID_7, CLSID_7MH]},
        })
        refresh = state.allowed_weapons_task
        assert refresh is not None
        await refresh
        assert AIM7MH in watch.allowlist["F-15C"]
        assert watch.suspended is False
        assert watch.ammo_snapshot(2.0, "Pilot", "F-15C", [_entry(AIM7MH)]) == []

    asyncio.run(scenario())


def test_cached_station_table_restart_does_not_suspend_or_request_a_dump(
        tmp_path, isolated_cache):
    dcs = _make_dcs(tmp_path)
    fallback = _fallback(tmp_path)
    log = logging.getLogger("tests.anticheat.station_gate.cached")
    fingerprint = general_fingerprint(str(dcs))
    assert store_aircraft_stations(fingerprint, {"F-15C": [CLSID_120, CLSID_7, CLSID_7MH]}) == 1
    before = resolve_allowlist(str(dcs), str(dcs.parent / "instance"),
                               fallback_path=fallback, label="Gotland", log=log)
    assert AIM7MH in before["F-15C"]

    listener = _make_listener(_config())
    server = _server(dcs)

    async def scenario() -> None:
        await AnticheatEventListener.registerDCSServer.callback(listener, server, {})
        state = listener._state(server)
        task = state.allowed_weapons_task
        assert task is not None
        await task
        assert state.allowed_weapons.suspended is False
        assert AIM7MH in state.allowed_weapons.allowlist["F-15C"]
        assert [m["command"] for m in server.sent] == ["startSampling"]
        assert state.allowed_weapons.ammo_snapshot(
            1.0, "Pilot", "F-15C", [_entry(AIM7MH)]) == []

    asyncio.run(scenario())
