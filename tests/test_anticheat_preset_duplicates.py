"""Preset-only stock MissionEditor types: display-name duplicates are dropped."""
from __future__ import annotations

from pathlib import Path

from plugins.anticheat import allowlist as al

R73 = "weapons.missiles.R_73"
R27ER = "weapons.missiles.R_27ER"
R77 = "weapons.missiles.R_77"
R60 = "weapons.missiles.R_60"
R27T = "weapons.missiles.R_27T"

WEAPON_PACK = '''
local r73 = { name = "R_73", wsTypeOfWeapon = {4, 4, 7, 1} }
local r27er = { name = "R_27ER", wsTypeOfWeapon = {4, 4, 7, 2} }
local r77 = { name = "R_77", wsTypeOfWeapon = {4, 4, 7, 3} }
local r60 = { name = "R_60", wsTypeOfWeapon = {4, 4, 7, 4} }
local r27t = { name = "R_27T", wsTypeOfWeapon = {4, 4, 7, 5} }
declare_weapon(r73)
declare_weapon(r27er)
declare_weapon(r77)
declare_weapon(r60)
declare_weapon(r27t)
declare_loadout({ CLSID = "{R73}", attribute = r73.wsTypeOfWeapon })
declare_loadout({ CLSID = "{R27ER}", attribute = r27er.wsTypeOfWeapon })
declare_loadout({ CLSID = "{R77}", attribute = r77.wsTypeOfWeapon })
declare_loadout({ CLSID = "{R60}", attribute = r60.wsTypeOfWeapon })
declare_loadout({ CLSID = "{R27T}", attribute = r27t.wsTypeOfWeapon })
'''


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _dcs(root: Path) -> Path:
    dcs = root / "dcs"
    _write(dcs / "Scripts" / "Database" / "wsTypes.lua", "")
    _write(dcs / "CoreMods" / "aircraft" / "AircraftWeaponPack" / "entry.lua", WEAPON_PACK)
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


def _preset_text(unit_type: str, clsids: list[str]) -> str:
    stations = ", ".join(
        f'[{index}] = {{ ["CLSID"] = "{clsid}", ["num"] = 1 }}'
        for index, clsid in enumerate(clsids, start=1))
    return f'''local unitPayloads = {{
    ["name"] = "{unit_type}",
    ["payloads"] = {{
        [1] = {{
            ["name"] = "test",
            ["pylons"] = {{ {stations} }},
        }},
    }},
    ["unitType"] = "{unit_type}",
}}
return unitPayloads
'''


def _stock_preset(dcs: Path, unit_type: str, clsids: list[str]) -> Path:
    path = (dcs / "MissionEditor" / "data" / "scripts" / "UnitPayloads"
            / f"{unit_type}.lua")
    _write(path, _preset_text(unit_type, clsids))
    return path


def test_preset_only_display_name_duplicate_is_dropped(tmp_path):
    dcs = _dcs(tmp_path)
    _aircraft(dcs, "F16", "F-16C_50", ["{R73}", "{R27ER}"])
    _stock_preset(dcs, "F-16C bl.50", ["{R73}"])
    allowlist, report = al.build_allowlist(str(dcs))
    assert "F-16C bl.50" not in allowlist
    assert allowlist["F-16C_50"] == [R27ER, R73]
    assert report["preset_dropped"] == 1
    assert report["preset_dropped_aircraft"] == ["F-16C bl.50"]


def test_preset_only_eighty_percent_overlap_is_dropped(tmp_path):
    dcs = _dcs(tmp_path)
    _aircraft(dcs, "TestPlane", "Test_Plane",
              ["{R73}", "{R27ER}", "{R77}", "{R60}"])
    # 4 of the preset's 5 resolved weapons are allowed on Test_Plane = 80 %.
    _stock_preset(dcs, "Display_Alias", ["{R73}", "{R27ER}", "{R77}", "{R60}", "{R27T}"])
    # 3 of 4 = 75 % stays a separate type.
    _stock_preset(dcs, "Below_Threshold", ["{R73}", "{R27ER}", "{R77}", "{R27T}"])
    allowlist, report = al.build_allowlist(str(dcs))
    assert "Display_Alias" not in allowlist
    assert "Below_Threshold" in allowlist
    assert report["preset_dropped_aircraft"] == ["Display_Alias"]


def test_preset_only_new_type_without_overlap_is_kept(tmp_path):
    dcs = _dcs(tmp_path)
    _aircraft(dcs, "TestPlane", "Test_Plane", ["{R73}"])
    _stock_preset(dcs, "New_Flyer", ["{R27ER}"])
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["New_Flyer"] == [R27ER]
    assert report["preset_dropped"] == 0
    assert report["preset_dropped_aircraft"] == []


def test_preset_only_keep_list_type_survives_overlap(tmp_path):
    dcs = _dcs(tmp_path)
    _aircraft(dcs, "Su34", "Su-34", ["{R73}", "{R27ER}"])
    _stock_preset(dcs, "Su-27", ["{R73}", "{R27ER}"])
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["Su-27"] == [R27ER, R73]
    assert allowlist["Su-34"] == [R27ER, R73]
    assert report["preset_dropped"] == 0


def test_exact_name_module_preset_merges_into_module_type(tmp_path):
    dcs = _dcs(tmp_path)
    _aircraft(dcs, "TestPlane", "Test_Plane", ["{R73}"])
    _write(dcs / "CoreMods" / "aircraft" / "TestPlane" / "UnitPayloads"
           / "Test_Plane.lua", _preset_text("Test_Plane", ["{R27ER}"]))
    _stock_preset(dcs, "Test_Plane", ["{R73}"])
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["Test_Plane"] == [R27ER, R73]
    assert report["preset_dropped"] == 0
