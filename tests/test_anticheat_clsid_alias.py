"""Deprecated-CLSID alias resolution fixture tests."""
from __future__ import annotations

from pathlib import Path

from plugins.anticheat import allowlist as al

R73 = "weapons.missiles.R_73"
R27 = "weapons.missiles.R_27R"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _dcs(root: Path) -> Path:
    dcs = root / "dcs"
    _write(dcs / "Scripts" / "Database" / "wsTypes.lua", "")
    return dcs


def _aircraft(dcs: Path, module: str, name: str, clsids: list[str]) -> None:
    stations = ", ".join(f'{{ CLSID = "{clsid}" }}' for clsid in clsids)
    _write(dcs / "CoreMods" / "aircraft" / module / f"{module}.lua", f'''
local plane = {{
    Name = "{name}",
    Pylons = {{ pylon(1, 0, 0, 0, 0, {{}}, {{ {stations} }}, 1) }},
}}
add_aircraft(plane)
''')


ALIAS_MODULE = '''
local R73_CLSID = "{MISSILE_R-73_APU-73}"
local R27_CLSID = "{MISSILE_R-27R_APU-470}"
local replace_deprecated_loadout_with = {
    ["{LEGACY_R73}"] = R73_CLSID,
    ["{LEGACY_R27}"] = R27_CLSID,
}
local r73 = { name = "R_73", wsTypeOfWeapon = {4, 4, 7, 1} }
local r27 = { name = "R_27R", wsTypeOfWeapon = {4, 4, 7, 2} }
declare_weapon(r73)
declare_weapon(r27)
declare_loadout({ CLSID = R73_CLSID, attribute = r73.wsTypeOfWeapon })
declare_loadout({ CLSID = R27_CLSID, attribute = r27.wsTypeOfWeapon })
'''


def test_deprecated_alias_table_resolves_legacy_station_clsids(tmp_path):
    dcs = _dcs(tmp_path)
    _write(dcs / "CoreMods" / "aircraft" / "AliasModule" / "AliasModule.lua",
           ALIAS_MODULE)
    _aircraft(dcs, "Jet", "Test_Jet", ["{LEGACY_R73}", "{LEGACY_R27}"])
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["Test_Jet"] == [R27, R73]
    assert report["loadouts"] == 2
    assert report["unresolved_clsids"] == 0
    assert report["skipped"] == []


def test_alias_chain_is_followed_transitively(tmp_path):
    dcs = _dcs(tmp_path)
    _write(dcs / "CoreMods" / "aircraft" / "Chain" / "Chain.lua", '''
local MID_CLSID = "{MID_STEP}"
local NEW_CLSID = "{MISSILE_R-73_APU-73}"
local aliases = {
    ["{OLD_STEP}"] = MID_CLSID,
    ["{MID_STEP}"] = NEW_CLSID,
}
local r73 = { name = "R_73", wsTypeOfWeapon = {4, 4, 7, 1} }
declare_weapon(r73)
declare_loadout({ CLSID = NEW_CLSID, attribute = r73.wsTypeOfWeapon })
''')
    _aircraft(dcs, "Jet", "Chain_Jet", ["{OLD_STEP}"])
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["Chain_Jet"] == [R73]
    assert report["unresolved_clsids"] == 0


def test_unknown_alias_and_alias_cycle_do_not_crash_and_are_unresolved(tmp_path):
    dcs = _dcs(tmp_path)
    _write(dcs / "CoreMods" / "aircraft" / "Broken" / "Broken.lua", '''
local NOWHERE_CLSID = "{NOWHERE}"
local A_CLSID = "{CYCLE_A}"
local B_CLSID = "{CYCLE_B}"
local aliases = {
    ["{UNKNOWN_OLD}"] = NOWHERE_CLSID,
    ["{CYCLE_A}"] = B_CLSID,
    ["{CYCLE_B}"] = A_CLSID,
}
declare_loadout({ CLSID = "{UNUSED}", attribute = {4, 4, 7, 1} })
''')
    _aircraft(dcs, "Jet", "Broken_Jet", ["{UNKNOWN_OLD}", "{CYCLE_A}"])
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist == {}
    assert report["empty_dropped_aircraft"] == ["Broken_Jet"]
    assert report["unresolved_per_aircraft"] == {"Broken_Jet": 2}


def test_alias_to_unresolved_target_is_dropped_by_the_empty_guard(tmp_path):
    dcs = _dcs(tmp_path)
    _write(dcs / "CoreMods" / "aircraft" / "DeadEnd" / "DeadEnd.lua", '''
local MISSING_CLSID = "{NOT_DECLARED}"
local aliases = { ["{LEGACY_DEAD}"] = MISSING_CLSID }
declare_loadout({ CLSID = "{ELSEWHERE}", attribute = {4, 4, 7, 1} })
''')
    _aircraft(dcs, "Jet", "Dead_Jet", ["{LEGACY_DEAD}"])
    _aircraft(dcs, "Other", "Resolved_Jet", ["{R73}"])
    _write(dcs / "CoreMods" / "aircraft" / "Other" / "Weapon.lua", '''
local r73 = { name = "R_73", wsTypeOfWeapon = {4, 4, 7, 1} }
declare_weapon(r73)
declare_loadout({ CLSID = "{R73}", attribute = r73.wsTypeOfWeapon })
''')
    allowlist, report = al.build_allowlist(str(dcs))
    assert "Dead_Jet" not in allowlist
    assert allowlist["Resolved_Jet"] == [R73]
    assert report["empty_dropped_aircraft"] == ["Dead_Jet"]
    assert report["unresolved_per_aircraft"] == {"Dead_Jet": 1}
