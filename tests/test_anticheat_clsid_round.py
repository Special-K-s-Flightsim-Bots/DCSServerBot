"""Anticheat CLSID resolution rounds, known non-weapon accounting and C130J-like fixtures."""
from __future__ import annotations

import asyncio
import json
import logging
import types
from pathlib import Path

import pytest

from plugins.anticheat import allowlist as al
from plugins.anticheat import listener as listener_module
from plugins.anticheat.allowlist import (
    build_allowlist, general_cache_path, general_fingerprint, load_non_weapon_clsids,
    merge_non_weapon_clsids, merge_runtime_weapons, read_cache, runtime_nonweapons_path,
    runtime_weapons_path, write_cache_atomic,
)
from plugins.anticheat.listener import AnticheatEventListener

lupa = pytest.importorskip("lupa")

CLSID_GBU10 = "{51F9AAE5-964F-4D21-83FB-502E3BFE5F8A}"
CLSID_R77 = "{B4C01D60-A8A3-4237-BD72-CA7655BC0FE9}"
CLSID_NOPE = "{NOPE-0000-0000-0000-000000000000}"

GBU10_TUPLE = [4, 5, 36, 36]
R77_TUPLE = [4, 4, 7, 19]

WS_TYPES_LUA = """wsType_Weapon = 4
wsType_Missile = 4
wsType_AA_Missile = 7
wsType_Bomb = 5
wsType_Bomb_A = 9
-- Air-to-Air missiles.
P_77 = 19;
-- Bombs. Bombs.
GBU_10 = 36;
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_dcs(root: Path) -> Path:
    dcs = root / "dcs"
    _write(dcs / "Scripts" / "Database" / "wsTypes.lua", WS_TYPES_LUA)
    _write(dcs / "CoreMods" / "aircraft" / "AircraftWeaponPack" / "entry.lua", """
local aim = { name = "AIM_120C", wsTypeOfWeapon = {wsType_Weapon, wsType_Missile, wsType_AA_Missile, 1} }
declare_weapon(aim)
declare_loadout({ CLSID = "{AIM120}", attribute = aim.wsTypeOfWeapon, displayName = "AIM-120C" })
""")
    _write(dcs / "CoreMods" / "aircraft" / "F16C" / "F16C.lua", f"""
local stations = {{
    {{ CLSID = "{{AIM120}}" }},
    {{ CLSID = "{CLSID_GBU10}" }},
    {{ CLSID = "{CLSID_R77}" }},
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
    listener.log = logging.getLogger("tests.anticheat.round")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(
        get_config=lambda server=None, **kwargs: config)
    return listener


def _server(dcs: Path, name: str = "Gotland", instance_name: str = "Gotland"):
    node = types.SimpleNamespace(name="node1", locals={"DCS": {"installation": str(dcs)}})
    instance = types.SimpleNamespace(name=instance_name, home=str(dcs.parent / "instance"))
    return types.SimpleNamespace(
        name=name, node=node, instance=instance, current_mission=None,
        settings={"advanced": {}})


def _feed(listener, server, payload: dict) -> None:
    asyncio.run(AnticheatEventListener.acClsidWeapons.callback(listener, server, payload))


# --------------------------------------------------------------- one round, one regeneration


def test_batches_answered_in_any_order_merge_once_and_regenerate_once(
        tmp_path, isolated_cache, monkeypatch, caplog):
    dcs = _make_dcs(tmp_path)
    listener = _make_listener({"enabled": True})
    server = _server(dcs)
    scheduled: list[str] = []
    listener.states[server.name] = object()
    listener._schedule_allowed_weapons_refresh = \
        lambda srv, state: scheduled.append(srv.name)
    sent: list[dict] = []

    async def send_to_dcs(message):
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    requested = [CLSID_GBU10, CLSID_NOPE, CLSID_R77]
    monkeypatch.setattr(listener_module, "unresolved_clsids",
                        lambda dcs_path, instance_name=None: requested)
    real_batch = listener_module.batch_runtime_clsids
    monkeypatch.setattr(listener_module, "batch_runtime_clsids",
                        lambda clsids, **kwargs: real_batch(clsids, batch_size=1))

    asyncio.run(listener._request_clsid_resolution(server))
    assert len(sent) == 3
    batch_ids = {tuple(message["clsids"]): message["batch_id"] for message in sent}
    assert len(set(batch_ids.values())) == 3

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=listener.log.name):
        # answer the second, then the first, then the third batch
        _feed(listener, server, {"batch_id": batch_ids[(CLSID_NOPE,)], "requested": 1,
                                 "resolved": 0, "ws_types": {}})
        _feed(listener, server, {"batch_id": batch_ids[(CLSID_R77,)], "requested": 1,
                                 "resolved": 1, "ws_types": {CLSID_R77: R77_TUPLE}})
        assert scheduled == []          # still waiting for the third batch
        _feed(listener, server, {"batch_id": batch_ids[(CLSID_GBU10,)], "requested": 1,
                                 "resolved": 1,
                                 "ws_types": {CLSID_GBU10: GBU10_TUPLE}})
    assert scheduled == ["Gotland"]     # exactly one regeneration for the round
    fingerprint = general_fingerprint(str(dcs))
    stored = json.loads(runtime_weapons_path().read_text(encoding="utf-8"))
    assert stored[fingerprint] == {
        CLSID_GBU10: "weapons.bombs.GBU_10",
        CLSID_R77: "weapons.missiles.P_77",
    }
    assert load_non_weapon_clsids(fingerprint) == {CLSID_NOPE}
    assert al.unresolved_clsids(str(dcs)) == []


def test_round_timeout_merges_answered_batches_once(
        tmp_path, isolated_cache, monkeypatch):
    dcs = _make_dcs(tmp_path)
    listener = _make_listener({"enabled": True})
    server = _server(dcs)
    scheduled: list[str] = []
    listener.states[server.name] = object()
    listener._schedule_allowed_weapons_refresh = \
        lambda srv, state: scheduled.append(srv.name)
    sent: list[dict] = []

    async def send_to_dcs(message):
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    monkeypatch.setattr(listener_module, "unresolved_clsids",
                        lambda dcs_path, instance_name=None: [CLSID_GBU10, CLSID_NOPE])
    real_batch = listener_module.batch_runtime_clsids
    monkeypatch.setattr(listener_module, "batch_runtime_clsids",
                        lambda clsids, **kwargs: real_batch(clsids, batch_size=1))
    monkeypatch.setattr(listener_module, "CLSID_ROUND_TIMEOUT_S", 0.01)

    async def run() -> None:
        await listener._request_clsid_resolution(server)
        answered, missed = sent[0], sent[1]
        await AnticheatEventListener.acClsidWeapons.callback(listener, server, {
            "batch_id": answered["batch_id"], "requested": 1, "resolved": 1,
            "ws_types": {answered["clsids"][0]: GBU10_TUPLE}})
        assert scheduled == []
        await asyncio.sleep(0.05)
        assert missed["clsids"] == [CLSID_NOPE]

    asyncio.run(run())
    assert scheduled == ["Gotland"]
    assert load_non_weapon_clsids(general_fingerprint(str(dcs))) == set()


def test_repeat_round_without_new_answers_does_not_regenerate(
        tmp_path, isolated_cache, monkeypatch):
    dcs = _make_dcs(tmp_path)
    listener = _make_listener({"enabled": True})
    server = _server(dcs)
    scheduled: list[str] = []
    listener.states[server.name] = object()
    listener._schedule_allowed_weapons_refresh = \
        lambda srv, state: scheduled.append(srv.name)
    sent: list[dict] = []

    async def send_to_dcs(message):
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    monkeypatch.setattr(listener_module, "unresolved_clsids",
                        lambda dcs_path, instance_name=None: [CLSID_NOPE])

    asyncio.run(listener._request_clsid_resolution(server))
    first_batch = sent[0]["batch_id"]
    _feed(listener, server, {"batch_id": first_batch, "requested": 1, "resolved": 0,
                             "ws_types": {}})
    assert scheduled == ["Gotland"]

    # a second round with the same 0-of-N answer changes neither map nor non-weapon set
    asyncio.run(listener._request_clsid_resolution(server))
    second_batch = sent[1]["batch_id"]
    _feed(listener, server, {"batch_id": second_batch, "requested": 1, "resolved": 0,
                             "ws_types": {}})
    assert scheduled == ["Gotland"]


def test_request_resolution_sends_nothing_once_every_clsid_is_known_non_weapon(
        tmp_path, isolated_cache, monkeypatch):
    dcs = _make_dcs(tmp_path)
    listener = _make_listener({"enabled": True})
    server = _server(dcs)
    sent: list[dict] = []

    async def send_to_dcs(message):
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    # seed the caches with unresolved CLSIDs, then record them as known non-weapons
    fingerprint = general_fingerprint(str(dcs))
    write_cache_atomic(general_cache_path(str(dcs)), fingerprint,
                       {"F-16C_50": ["weapons.missiles.AIM_120C"]},
                       unresolved=[CLSID_GBU10, CLSID_R77])
    merge_non_weapon_clsids(fingerprint, [CLSID_GBU10, CLSID_R77])
    asyncio.run(listener._request_clsid_resolution(server))
    assert sent == []


# --------------------------------------------------------------- unresolved accounting


def test_generator_excludes_known_non_weapons_from_the_warning_but_keeps_the_list(
        tmp_path, caplog):
    dcs = _make_dcs(tmp_path)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="plugins.anticheat.allowlist"):
        allowlist, report = build_allowlist(
            str(dcs), non_weapon_clsids={CLSID_R77})
    assert allowlist["F-16C_50"] == ["weapons.missiles.AIM_120C"]
    assert report["unresolved"] == sorted([CLSID_GBU10, CLSID_R77])
    assert report["non_weapon_clsids"] == [CLSID_R77]
    assert report["known_non_weapon_clsids"] == 1
    assert report["unresolved_weapon_clsids"] == 1
    assert report["unresolved_non_weapon"] == 1
    assert report["unresolved_clsids"] == 2
    warnings = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING
                and "CLSID reference(s) unresolved" in record.getMessage()]
    assert len(warnings) == 1
    assert "left 1 CLSID reference(s) unresolved" in warnings[0]
    assert "1 known non-weapon reference(s) ignored" in warnings[0]
    assert report["unresolved_by_file"]  # raw per-file math is kept


def test_generator_logs_info_when_every_unresolved_reference_is_a_known_non_weapon(
        tmp_path, caplog):
    dcs = _make_dcs(tmp_path)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="plugins.anticheat.allowlist"):
        _allowlist, report = build_allowlist(
            str(dcs), non_weapon_clsids={CLSID_GBU10, CLSID_R77})
    messages = [record.getMessage() for record in caplog.records]
    assert not [message for message in messages
                if "CLSID reference(s) unresolved" in message]
    assert any("no weapon CLSID reference unresolved" in message
               and "2 known non-weapon reference(s) ignored" in message
               for message in messages)
    assert report["unresolved_weapon_clsids"] == 0
    assert report["unresolved_non_weapon"] == 2
    assert report["unresolved"] == sorted([CLSID_GBU10, CLSID_R77])


def test_non_weapon_set_is_keyed_by_fingerprint(tmp_path):
    path = tmp_path / "dcs_clsid_nonweapons.json"
    assert merge_non_weapon_clsids("fp-old", {CLSID_GBU10}, path=path) == 1
    assert merge_non_weapon_clsids("fp-old", {CLSID_GBU10}, path=path) == 0
    assert load_non_weapon_clsids("fp-old", path=path) == {CLSID_GBU10}
    assert load_non_weapon_clsids("fp-new", path=path) == set()
    assert merge_non_weapon_clsids("fp-new", [CLSID_R77, CLSID_R77], path=path) == 1
    assert load_non_weapon_clsids("fp-new", path=path) == {CLSID_R77}


def test_non_weapon_change_regenerates_the_general_cache_once(
        tmp_path, isolated_cache, caplog):
    dcs = _make_dcs(tmp_path)
    instance_home = tmp_path / "instance"
    fallback = tmp_path / "fallback.json"
    fallback.write_text("{}", encoding="utf-8")
    log = logging.getLogger("tests.anticheat.round.regenerate")
    first = al.resolve_allowlist(str(dcs), str(instance_home),
                                 fallback_path=fallback, label="Gotland", log=log)
    assert first == {"F-16C_50": frozenset({"weapons.missiles.AIM_120C"})}
    fingerprint = general_fingerprint(str(dcs))
    merge_non_weapon_clsids(fingerprint, {CLSID_GBU10})
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=log.name):
        second = al.resolve_allowlist(str(dcs), str(instance_home),
                                      fallback_path=fallback, label="Gotland", log=log)
    assert second == first
    assert "regenerating general map" in caplog.text
    cached = read_cache(general_cache_path(str(dcs)))
    assert cached["non_weapon_clsids"] == [CLSID_GBU10]
    assert cached["unresolved"] == sorted([CLSID_GBU10, CLSID_R77])


# --------------------------------------------------------------- C130J-like sandbox fixtures


C130J_LIKE = """
function unpack(t, i)
    i = i or 1
    if t[i] ~= nil then
        return t[i], unpack(t, i + 1)
    end
end

function get_cargo_unit(tbl)
    return ""
end

C130J_30 = {
    Name        = 'C-130J-30',
    DisplayName = _('C-130J-30'),
    WorldID     = WSTYPE_PLACEHOLDER,
    openRamp    = 1,
    has_payload_props = require('some.dcs.helper') ~= nil,
    Pylons = {
        pylon(1, 0, 0, 0, 0, { connector = "LEFT_TANK" },
            { { CLSID = "{C130J_Ext_Tank_L}" }, { CLSID = "{AIM120}" } }),
        pylon(2, 0, 0, 0, 0, { connector = "RIGHT_TANK" },
            { { CLSID = "{C130J_Ext_Tank_R}" } }),
    },
}
dofile(current_mod_path..'/Datalinks/AddProp.lua')
"""


def test_c130j_like_declaration_loads_through_entry_and_underscore_dofile(tmp_path):
    dcs = _make_dcs(tmp_path)
    _write(dcs / "CoreMods" / "aircraft" / "C130J" / "entry.lua", """
dofile(current_mod_path..'/Entry/C_130J_30.lua')
add_aircraft(C130J_30)
""")
    _write(dcs / "CoreMods" / "aircraft" / "C130J" / "Entry" / "C_130J_30.lua",
           C130J_LIKE + "\nadd_aircraft(C130J_30)\n")
    allowlist, report = build_allowlist(str(dcs))
    assert "C-130J-30" in allowlist
    assert report["skipped"] == []


def test_c130j_like_file_with_commented_add_aircraft_is_not_a_skipped_file(tmp_path):
    dcs = _make_dcs(tmp_path)
    _write(dcs / "Mods" / "aircraft" / "C130J" / "entry.lua", """
make_flyable('C-130J-30', current_mod_path..'/Cockpit/Scripts/', FM_30,
             current_mod_path..'/comm.lua')
dofile(current_mod_path..'/Entry/C_130J_30.lua')
""")
    _write(dcs / "Mods" / "aircraft" / "C130J" / "Entry" / "C_130J_30.lua",
           C130J_LIKE + "\n-- add_aircraft(C130J_30)\n")
    allowlist, report = build_allowlist(str(dcs))
    assert allowlist["F-16C_50"] == ["weapons.missiles.AIM_120C"]
    assert report["skipped"] == []


def test_a_failing_aircraft_declaration_is_still_reported_as_skipped(tmp_path):
    dcs = _make_dcs(tmp_path)
    _write(dcs / "CoreMods" / "aircraft" / "BrokenJet" / "entry.lua", """
local plane = { Name = "Broken_Jet", Pylons = { pylon(1, 0, 0, 0, 0, {}, {}, 1) } }
add_aircraft(plane)
assert(false, "declaration boom")
""")
    _allowlist, report = build_allowlist(str(dcs))
    skipped = {item["file"]: item["reason"] for item in report["skipped"]}
    assert skipped.get("CoreMods/aircraft/BrokenJet/entry.lua") is not None
    assert "declaration boom" in skipped["CoreMods/aircraft/BrokenJet/entry.lua"]
