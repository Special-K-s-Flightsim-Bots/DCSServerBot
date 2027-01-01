"""Pins for Flaming Cliffs allowlist coverage: Lua stubs, stock presets and the report."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from plugins.anticheat import allowlist as al
from plugins.anticheat.scripts import build_allowlist

R73 = "weapons.missiles.R_73"
R27ER = "weapons.missiles.R_27ER"
AIM9 = "weapons.missiles.AIM_9"

WEAPON_PACK = '''
local r73 = { name = "R_73", wsTypeOfWeapon = {4, 4, 7, 1} }
local r27 = { name = "R_27ER", wsTypeOfWeapon = {4, 4, 7, 2} }
declare_weapon(r73)
declare_weapon(r27)
declare_loadout({ CLSID = "{R73}", attribute = r73.wsTypeOfWeapon })
declare_loadout({ CLSID = "{R27ER}", attribute = r27.wsTypeOfWeapon })
'''

# A declaration file shaped like the ChinaAssetPack loadout files: a base loadout with
# Elements / shape_table_data and a twin copy built with copyTable before indexing fields.
CHINA_LOADOUTS = '''
local base = {
    CLSID = "{MISSILE_DUAL_L}",
    wsTypeOfWeapon = {4, 4, 7, 1},
    attribute = {4, 4, 32, 1},
    Elements = {
        { ShapeName = "pylon_l", connector_name = "Pylon_in" },
        { ShapeName = "missile" },
    },
    shape_table_data = {
        { name = "Missile", file = "missile", life = 1 },
    },
}
declare_loadout(base)

local right = {}
copyTable(right, base)
right.CLSID = "{MISSILE_DUAL_R}"
right.Elements[1].ShapeName = "pylon_r"
right.Elements[2].connector_name = "Pylon_out"
right.shape_table_data[1].name = "Missile_R"
declare_loadout(right)
'''

STOCK_PRESET = '''local unitPayloads = {
    ["name"] = "Su-27",
    ["unitType"] = "Su-27",
    ["payloads"] = {
        [1] = {
            ["name"] = "R-73,R-27ER",
            ["pylons"] = {
                [1] = { ["CLSID"] = "{R73}", ["num"] = 1 },
                [2] = { ["CLSID"] = "{R27ER}", ["num"] = 2 },
            },
        },
    },
}
return unitPayloads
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


def _stock_preset(dcs: Path, text: str = STOCK_PRESET, filename: str = "Su-27.lua") -> Path:
    path = dcs / "MissionEditor" / "data" / "scripts" / "UnitPayloads" / filename
    _write(path, text)
    return path


def test_copy_table_stub_loads_elements_and_shape_table_data_without_skipping(tmp_path):
    dcs = _dcs(tmp_path)
    _write(dcs / "CoreMods" / "aircraft" / "ChinaAssetPack" / "Entries" / "Loadouts"
           / "bomb_misc.lua", CHINA_LOADOUTS)
    _aircraft(dcs, "J11", "J-11A", ["{MISSILE_DUAL_R}"])
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["J-11A"] == [R73]
    assert report["skipped"] == []
    assert report["loadouts"] == 4
    assert report["unresolved_clsids"] == 0


def test_stock_missioneditor_presets_add_a_type_without_module_lua(tmp_path):
    dcs = _dcs(tmp_path)
    _aircraft(dcs, "TestPlane", "Test_Plane", ["{R73}"])
    _stock_preset(dcs)
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["Su-27"] == [R27ER, R73]
    assert allowlist["Test_Plane"] == [R73]
    assert report["empty_dropped"] == 0
    assert report["skipped"] == []


def test_module_station_data_keeps_its_set_and_joins_the_stock_preset(tmp_path):
    dcs = _dcs(tmp_path)
    _aircraft(dcs, "Su27", "Su-27", ["{R73}"])
    _stock_preset(dcs)
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["Su-27"] == [R27ER, R73]
    assert report["unresolved_clsids"] == 0
    assert report["loadouts"] == 2
    assert report["coverage"]["gap_count"] == 0


def test_stock_preset_fills_an_empty_module_entry(tmp_path):
    dcs = _dcs(tmp_path)
    _aircraft(dcs, "Su27", "Su-27", ["{UNRESOLVED}"])
    _stock_preset(dcs)
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["Su-27"] == [R27ER, R73]
    assert report["empty_dropped"] == 0
    assert report["unresolved_per_aircraft"] == {"Su-27": 1}
    assert report["unresolved_clsids_by_aircraft"] == {"Su-27": ["{UNRESOLVED}"]}


def test_stock_preset_with_only_unresolved_clsids_is_dropped_empty(tmp_path):
    dcs = _dcs(tmp_path)
    _aircraft(dcs, "TestPlane", "Test_Plane", ["{R73}"])
    _stock_preset(dcs, STOCK_PRESET.replace("{R73}", "{MISSING_A}")
                 .replace("{R27ER}", "{MISSING_B}"))
    allowlist, report = al.build_allowlist(str(dcs))
    assert "Su-27" not in allowlist
    assert allowlist["Test_Plane"] == [R73]
    assert report["empty_dropped_aircraft"] == ["Su-27"]
    assert report["unresolved_clsids"] == 2
    assert report["unresolved_per_aircraft"] == {"Su-27": 2}


def test_unresolved_warning_is_logged_once_per_generation_with_top_and_skipped_files(
        tmp_path, caplog):
    dcs = _dcs(tmp_path)
    _aircraft(dcs, "TestPlane", "Test_Plane", ["{R73}", "{UNRESOLVED_A}", "{UNRESOLVED_B}"])
    _stock_preset(dcs, STOCK_PRESET.replace("{R73}", "{MISSING}")
                  .replace("{R27ER}", "{MISSING_2}"))
    _write(dcs / "CoreMods" / "aircraft" / "Broken" / "Broken.lua",
           "declare_loadout({ CLSID = '{X}' })\nerror('boom')\n")
    with caplog.at_level(logging.WARNING, logger="plugins.anticheat.allowlist"):
        allowlist, report = al.build_allowlist(str(dcs))
    assert report["unresolved_clsids"] > 0
    warnings = [record for record in caplog.records
                if record.levelno == logging.WARNING
                and "CLSID reference(s) unresolved" in record.getMessage()]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "CoreMods/aircraft/TestPlane/TestPlane.lua" in message
    assert "CoreMods/aircraft/Broken/Broken.lua" in message
    assert report["unresolved_per_aircraft"] == {"Su-27": 2, "Test_Plane": 2}
    assert report["unresolved_clsids_by_aircraft"] == {
        "Su-27": ["{MISSING_2}", "{MISSING}"],
        "Test_Plane": ["{UNRESOLVED_A}", "{UNRESOLVED_B}"]}


def test_aircraft_module_copy_table_stations_are_captured(tmp_path):
    dcs = _dcs(tmp_path)
    _write(dcs / "CoreMods" / "aircraft" / "CopyPlane" / "CopyPlane.lua", '''
local base = { { CLSID = "{R73}" } }
local clone = {}
copyTable(clone, base)
local plane = { Name = "Copy_Plane", Pylons = { pylon(1, 0, 0, 0, 0, {}, clone, 1) } }
add_aircraft(plane)
''')
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["Copy_Plane"] == [R73]
    assert report["unresolved_clsids"] == 0


def test_fingerprint_changes_when_a_stock_preset_changes(tmp_path):
    dcs = _dcs(tmp_path)
    preset = _stock_preset(dcs)
    before = al.compute_fingerprint(str(dcs))
    _write(preset, STOCK_PRESET + "\n-- edited\n")
    assert al.compute_fingerprint(str(dcs)) != before


def test_mod_allowlist_does_not_add_stock_preset_types(tmp_path):
    dcs = _dcs(tmp_path)
    mods = tmp_path / "mods"
    _stock_preset(dcs)
    _write(mods / "ModPlane" / "ModPlane.lua", '''
local plane = { Name = "Mod_Plane", Pylons = { pylon(1, 0, 0, 0, 0, {}, { { CLSID = "{R73}" } }, 1) } }
add_aircraft(plane)
''')
    allowlist, report = al.build_mod_allowlist(str(dcs), mods)
    assert "Su-27" not in allowlist
    assert allowlist["Mod_Plane"] == [R73]
    assert report["unresolved_clsids"] == 0


def test_cli_prints_unresolved_per_aircraft_and_fc_lines(tmp_path, capsys):
    dcs = _dcs(tmp_path)
    _aircraft(dcs, "Su27", "Su-27", ["{R73}", "{MISSING_FC}"])
    output = tmp_path / "out.json"
    assert build_allowlist.main(["--dcs-path", str(dcs), "--output", str(output)]) == 0
    printed = capsys.readouterr().out
    assert "unresolved Su-27: 1" in printed
    assert "FC unresolved Su-27: 1 {MISSING_FC}" in printed
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data["Su-27"] == [R73]