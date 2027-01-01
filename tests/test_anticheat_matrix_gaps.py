"""Matrix gaps: MissionGenerator pylons source and placeholder-code typeName bindings."""
from __future__ import annotations

from pathlib import Path

from plugins.anticheat import allowlist as al

M151 = "weapons.nurs.HYDRA_70_M151"
MK5 = "weapons.nurs.HYDRA_70_MK5"
P27TE = "weapons.missiles.P_27TE"
FAB_M62 = "weapons.bombs.FAB-250-M62"
FAB_250 = "weapons.bombs.FAB_250"
R27ET_CLSID = "{B79C379A-9E87-4E50-A1EE-7F7E29C2E87A}"

BOMB_WS_TYPES = """wsType_Weapon = 4
wsType_Missile = 4
wsType_Bomb = 5
wsType_Bomb_A = 9
-- Bombs. Бомбы.
FAB_250 = 6;
AO_2_5RT = 65;
Mk_82 = 31;
Mk_83 = 32;
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _dcs(root: Path, ws_types: str = BOMB_WS_TYPES) -> Path:
    dcs = root / "dcs"
    _write(dcs / "Scripts" / "Database" / "wsTypes.lua", ws_types)
    return dcs


def _weapon_pack(dcs: Path, text: str) -> None:
    _write(dcs / "CoreMods" / "aircraft" / "AircraftWeaponPack" / "entry.lua", text)


def _generator_pylons(dcs: Path, text: str) -> Path:
    path = dcs / "MissionEditor" / "data" / "MissionGenerator" / "GeneratorData" / "others.lua"
    _write(path, text)
    return path


def _stock_preset(dcs: Path, unit_type: str, clsids: list[str]) -> Path:
    stations = ",\n".join(
        f'                [{index}] = {{ ["CLSID"] = "{clsid}", ["num"] = {index} }}'
        for index, clsid in enumerate(clsids, 1))
    text = f"""local unitPayloads = {{
    ["name"] = "{unit_type}",
    ["unitType"] = "{unit_type}",
    ["payloads"] = {{
        [1] = {{
            ["name"] = "Default",
            ["pylons"] = {{
{stations}
            }},
        }},
    }},
}}
return unitPayloads
"""
    path = dcs / "MissionEditor" / "data" / "scripts" / "UnitPayloads" / f"{unit_type}.lua"
    _write(path, text)
    return path


def _uh1h_dcs(root: Path) -> Path:
    dcs = _dcs(root, "")
    _weapon_pack(dcs, """
local m151 = { name = "HYDRA_70_M151", wsTypeOfWeapon = {4, 7, 2, 147} }
local mk5 = { name = "HYDRA_70_MK5", wsTypeOfWeapon = {4, 7, 2, 145} }
declare_weapon(m151)
declare_weapon(mk5)
declare_loadout({ CLSID = "M261_MK151", wsTypeOfWeapon = m151.wsTypeOfWeapon })
declare_loadout({ CLSID = "XM158_MK5", wsTypeOfWeapon = mk5.wsTypeOfWeapon })
declare_loadout({ CLSID = "M134_L", wsTypeOfWeapon = "weapons.nurs.M134_L" })
declare_loadout({ CLSID = "M134_R", wsTypeOfWeapon = "weapons.nurs.M134_R" })
""")
    _stock_preset(dcs, "UH-1H", ["M134_L", "XM158_MK5", "M134_R"])
    _generator_pylons(dcs, """
pylons = {
    ["UH-1H"] = {
        [1] = "M134_L",
        [2] = "M261_MK151",
        [5] = "M261_MK151",
        [6] = "M134_R",
    },
}
""")
    return dcs


def test_generator_pylons_add_m151_to_uh_1h(tmp_path):
    dcs = _uh1h_dcs(tmp_path)
    allowlist, report = al.build_allowlist(str(dcs))
    assert M151 in allowlist["UH-1H"]
    assert MK5 in allowlist["UH-1H"]
    assert report["skipped"] == []
    assert report["unresolved_clsids"] == 0


def test_generator_pylons_resolve_through_the_runtime_map_for_mig_29s(tmp_path):
    dcs = _dcs(tmp_path, "")
    _weapon_pack(dcs, """
local r27 = { name = "P_27P", wsTypeOfWeapon = {4, 4, 7, 13} }
declare_weapon(r27)
declare_loadout({ CLSID = "{R27R}", attribute = r27.wsTypeOfWeapon })
""")
    _stock_preset(dcs, "MiG-29S", ["{R27R}"])
    _generator_pylons(dcs, f"""
pylons = {{
    ["MiG-29S"] = {{
        [1] = "{{R73}}",
        [3] = "{R27ET_CLSID}",
        [5] = "{R27ET_CLSID}",
    }},
}}
""")
    runtime_map = {"{R73}": "weapons.missiles.P_73", R27ET_CLSID: P27TE}
    allowlist, report = al.build_allowlist(str(dcs), runtime_map=runtime_map)
    assert P27TE in allowlist["MiG-29S"]
    assert "weapons.missiles.P_73" in allowlist["MiG-29S"]
    assert "weapons.missiles.P_27P" in allowlist["MiG-29S"]
    assert R27ET_CLSID in report["runtime_resolved_clsids"]


def test_placeholder_weapon_binds_legacy_fab_250_code_to_fab_250_m62(tmp_path):
    dcs = _dcs(tmp_path)
    _weapon_pack(dcs, """
FAB_250_M62 = {
    name = "FAB-250-M62",
    display_name_short = "FAB-250",
    wsTypeOfWeapon = {4, 5, 9, WSTYPE_PLACEHOLDER},
}
declare_weapon(FAB_250_M62)
declare_loadout({ CLSID = "{FAB_250_M62}", attribute = FAB_250_M62.wsTypeOfWeapon })
declare_loadout({ CLSID = "{MBD3_U6_5*FAB-250}", wsTypeOfWeapon = {4, 5, 9, FAB_250} })
""")
    _write(dcs / "MissionEditor" / "data" / "scripts" / "Enc" / "Weapon" / "FAB-250-M62.txt",
           "FAB-250-M62 GP\n")
    _stock_preset(dcs, "Su-27", ["{MBD3_U6_5*FAB-250}"])
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["Su-27"] == [FAB_M62]
    assert FAB_250 not in allowlist["Su-27"]
    assert report["skipped"] == []


def test_short_name_binding_requires_the_encyclopedia_entry(tmp_path):
    dcs = _dcs(tmp_path)
    _weapon_pack(dcs, """
FAB_250_M62 = {
    name = "FAB-250-M62",
    display_name_short = "FAB-250",
    wsTypeOfWeapon = {4, 5, 9, WSTYPE_PLACEHOLDER},
}
declare_weapon(FAB_250_M62)
declare_loadout({ CLSID = "{FAB_250_M62}", attribute = FAB_250_M62.wsTypeOfWeapon })
declare_loadout({ CLSID = "{MBD3_U6_5*FAB-250}", wsTypeOfWeapon = {4, 5, 9, FAB_250} })
""")
    _stock_preset(dcs, "Su-27", ["{MBD3_U6_5*FAB-250}"])
    allowlist, _report = al.build_allowlist(str(dcs))
    assert allowlist["Su-27"] == [FAB_250]


def test_ambiguous_short_name_placeholder_family_is_not_bound(tmp_path):
    dcs = _dcs(tmp_path)
    _weapon_pack(dcs, """
Mk_83AIR = {
    name = "Mk_83AIR",
    display_name_short = "Mk-83",
    wsTypeOfWeapon = {4, 5, 9, WSTYPE_PLACEHOLDER},
}
Mk_83CT = {
    name = "Mk_83CT",
    display_name_short = "Mk-83",
    wsTypeOfWeapon = {4, 5, 9, WSTYPE_PLACEHOLDER},
}
declare_weapon(Mk_83AIR)
declare_weapon(Mk_83CT)
declare_loadout({ CLSID = "{Mk_83AIR}", attribute = Mk_83AIR.wsTypeOfWeapon })
declare_loadout({ CLSID = "{Mk_83CT}", attribute = Mk_83CT.wsTypeOfWeapon })
declare_loadout({ CLSID = "{RACK_MK83}", wsTypeOfWeapon = {4, 5, 9, Mk_83} })
""")
    enc_dir = dcs / "MissionEditor" / "data" / "scripts" / "Enc" / "Weapon"
    _write(enc_dir / "Mk_83AIR.txt", "Mk-83 AIR\n")
    _write(enc_dir / "Mk_83CT.txt", "Mk-83 CT\n")
    _stock_preset(dcs, "F-16C_50", ["{RACK_MK83}"])
    allowlist, _report = al.build_allowlist(str(dcs))
    assert allowlist["F-16C_50"] == ["weapons.bombs.Mk_83"]


def test_placeholder_weapon_with_its_identifier_as_name_binds(tmp_path):
    dcs = _dcs(tmp_path)
    _weapon_pack(dcs, """
local ao = {
    name = "AO-2.5RT",
    display_name_short = "bomblet",
    wsTypeOfWeapon = {4, 5, 38, WSTYPE_PLACEHOLDER},
}
declare_weapon(ao)
declare_loadout({ CLSID = "{AO_2_5RT}", attribute = ao.wsTypeOfWeapon })
declare_loadout({ CLSID = "{RBK_250}", wsTypeOfWeapon = {4, 5, 38, AO_2_5RT} })
""")
    _stock_preset(dcs, "Su-27", ["{RBK_250}"])
    allowlist, _report = al.build_allowlist(str(dcs))
    assert allowlist["Su-27"] == ["weapons.bombs.AO-2.5RT"]


def test_numeric_declared_code_beats_placeholder_binding(tmp_path):
    dcs = _dcs(tmp_path)
    _weapon_pack(dcs, """
local fab = { name = "FAB_250", wsTypeOfWeapon = {4, 5, 9, 6} }
declare_weapon(fab)
declare_loadout({ CLSID = "{FAB_250}", attribute = fab.wsTypeOfWeapon })
FAB_250_M62 = {
    name = "FAB-250-M62",
    display_name_short = "FAB-250",
    wsTypeOfWeapon = {4, 5, 9, WSTYPE_PLACEHOLDER},
}
declare_weapon(FAB_250_M62)
declare_loadout({ CLSID = "{MBD3_U6_5*FAB-250}", wsTypeOfWeapon = {4, 5, 9, FAB_250} })
""")
    _write(dcs / "MissionEditor" / "data" / "scripts" / "Enc" / "Weapon" / "FAB-250-M62.txt",
           "FAB-250-M62 GP\n")
    _stock_preset(dcs, "Su-27", ["{MBD3_U6_5*FAB-250}"])
    allowlist, _report = al.build_allowlist(str(dcs))
    assert allowlist["Su-27"] == [FAB_250]


def test_fingerprint_covers_generator_pylons_and_encyclopedia(tmp_path):
    dcs = _dcs(tmp_path)
    pylons = _generator_pylons(dcs, 'pylons = { ["UH-1H"] = { [1] = "M261_MK151" } }\n')
    enc = dcs / "MissionEditor" / "data" / "scripts" / "Enc" / "Weapon" / "FAB-250-M62.txt"
    _write(enc, "FAB-250-M62 GP\n")
    first = al.compute_fingerprint(str(dcs))
    _write(pylons, 'pylons = { ["UH-1H"] = { [1] = "XM158_MK5" } }\n')
    second = al.compute_fingerprint(str(dcs))
    assert second != first
    _write(enc, "FAB-250-M62 GP (edited)\n")
    assert al.compute_fingerprint(str(dcs)) != second


def test_a_generator_pylons_file_that_does_not_evaluate_is_skipped(tmp_path):
    dcs = _dcs(tmp_path, "")
    _weapon_pack(dcs, """
local m151 = { name = "HYDRA_70_M151", wsTypeOfWeapon = {4, 7, 2, 147} }
declare_weapon(m151)
declare_loadout({ CLSID = "M261_MK151", attribute = m151.wsTypeOfWeapon })
""")
    _stock_preset(dcs, "UH-1H", ["M261_MK151"])
    broken = _generator_pylons(dcs, 'pylons = { ["UH-1H"] = { [1] = }\n')
    allowlist, report = al.build_allowlist(str(dcs))
    assert M151 in allowlist["UH-1H"]
    assert any(item["file"].endswith("GeneratorData/others.lua")
               for item in report["skipped"])
    assert broken.is_file()


S25_O = "weapons.nurs.S-25-O"
C25 = "weapons.nurs.C_25"
S25O_CLSID = "{S_25_O}"
S25OFM_CLSID = "{A0648264-4BC0-4EE8-A543-D119F6BA4257}"

S25_WEAPON_PACK = f"""
local s25o = {{ name = "S-25-O", wsTypeOfWeapon = {{4, 7, 3, 11}} }}
local c25 = {{ name = "C_25", wsTypeOfWeapon = {{4, 7, 3, 35}} }}
declare_weapon(s25o)
declare_weapon(c25)
declare_loadout({{ CLSID = "{S25O_CLSID}", attribute = s25o.wsTypeOfWeapon }})
declare_loadout({{ CLSID = "{S25OFM_CLSID}", attribute = c25.wsTypeOfWeapon }})
"""


def _aircraft_module(dcs: Path, module: str, name: str, clsids: list[str]) -> None:
    stations = ", ".join(f'{{ CLSID = "{clsid}" }}' for clsid in clsids)
    _write(dcs / "CoreMods" / "aircraft" / module / f"{module}.lua", f'''
local plane = {{
    Name = "{name}",
    Pylons = {{ pylon(1, 0, 0, 0, 0, {{}}, {{ {stations} }}, 1) }},
}}
add_aircraft(plane)
''')


def test_su_25t_and_su_25tm_inherit_the_su_25_station_s_25_o(tmp_path):
    dcs = _dcs(tmp_path, "")
    _weapon_pack(dcs, S25_WEAPON_PACK)
    _aircraft_module(dcs, "Su25", "Su-25", [S25O_CLSID, S25OFM_CLSID])
    _stock_preset(dcs, "Su-25T", [S25OFM_CLSID])
    _stock_preset(dcs, "Su-25TM", [S25OFM_CLSID])
    allowlist, report = al.build_allowlist(str(dcs))
    assert S25_O in allowlist["Su-25"]
    assert S25_O in allowlist["Su-25T"]
    assert S25_O in allowlist["Su-25TM"]
    assert C25 in allowlist["Su-25T"]
    assert C25 in allowlist["Su-25TM"]
    assert report["variant_inherited"] == {"Su-25T": "Su-25", "Su-25TM": "Su-25"}
    assert report["skipped"] == []
    assert report["unresolved_clsids"] == 0


def test_preset_only_variant_inherits_a_module_base_without_the_keep_list(tmp_path):
    dcs = _dcs(tmp_path, "")
    _weapon_pack(dcs, """
local r73 = { name = "R_73", wsTypeOfWeapon = {4, 4, 7, 1} }
local r27 = { name = "R_27ER", wsTypeOfWeapon = {4, 4, 7, 2} }
declare_weapon(r73)
declare_weapon(r27)
declare_loadout({ CLSID = "{R73}", attribute = r73.wsTypeOfWeapon })
declare_loadout({ CLSID = "{R27ER}", attribute = r27.wsTypeOfWeapon })
""")
    _aircraft_module(dcs, "TestPlane", "Test_Plane", ["{R73}"])
    _stock_preset(dcs, "Test_PlaneB", ["{R73}", "{R27ER}"])
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["Test_PlaneB"] == ["weapons.missiles.R_27ER", "weapons.missiles.R_73"]
    assert report["variant_inherited"] == {"Test_PlaneB": "Test_Plane"}
    assert report["preset_dropped"] == 0


def test_a_non_variant_preset_only_type_does_not_inherit(tmp_path):
    dcs = _dcs(tmp_path, "")
    _weapon_pack(dcs, """
local r73 = { name = "R_73", wsTypeOfWeapon = {4, 4, 7, 1} }
local r27 = { name = "R_27ER", wsTypeOfWeapon = {4, 4, 7, 2} }
declare_weapon(r73)
declare_weapon(r27)
declare_loadout({ CLSID = "{R73}", attribute = r73.wsTypeOfWeapon })
declare_loadout({ CLSID = "{R27ER}", attribute = r27.wsTypeOfWeapon })
""")
    _aircraft_module(dcs, "TestPlane", "Test_Plane", ["{R73}"])
    _stock_preset(dcs, "Different_Aircraft", ["{R27ER}"])
    _stock_preset(dcs, "Test_Plane_Trainer", ["{R27ER}"])
    allowlist, report = al.build_allowlist(str(dcs))
    assert allowlist["Different_Aircraft"] == ["weapons.missiles.R_27ER"]
    assert allowlist["Test_Plane_Trainer"] == ["weapons.missiles.R_27ER"]
    assert report["variant_inherited"] == {}
