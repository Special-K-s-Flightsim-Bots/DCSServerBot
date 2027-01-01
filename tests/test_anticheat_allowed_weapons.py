"""Pins for the allowed-weapons detector and its DCS Lua generator."""
from __future__ import annotations

import asyncio
import json
import logging
import types
from pathlib import Path

import pytest

from core.services.registry import ServiceRegistry
from plugins.anticheat import listener as listener_mod
from plugins.anticheat import writes
from plugins.anticheat.detectors import (
    DETECTOR_DEFAULTS, AllowedWeaponsWatch, Finding, detector_settings, load_weapon_allowlist,
    parse_weapon_exemptions,
)
from plugins.anticheat.listener import AnticheatEventListener
from plugins.anticheat.scripts import build_allowlist

REPO_ROOT = Path(__file__).resolve().parent.parent
SHIPPED_DATA = REPO_ROOT / "plugins" / "anticheat" / "allowed_weapons.json"

AIM9X = "weapons.missiles.AIM_9X"
AIM120 = "weapons.missiles.AIM_120C"
MK82 = "weapons.bombs.Mk_82"
AGM65 = "weapons.missiles.AGM_65D"
PL12 = "weapons.missiles.PL_12"

ALLOWLIST = {
    "F-16C_50": [AIM120, MK82],
    "FA-18C_hornet": [AIM9X, AIM120],
    "A-10A": [MK82],
    "Su-27": [AIM120],
    "Su-33": [AIM120],
    "JF-17": [PL12, AGM65],
}


def _watch(config: dict | None = None, allowlist: dict | None = None) -> AllowedWeaponsWatch:
    return AllowedWeaponsWatch(config or {}, ALLOWLIST if allowlist is None else allowlist)


def _entry(type_name: str, count: int = 2) -> dict:
    return {"typeName": type_name, "category": 4, "count": count}


# --------------------------------------------------------------- detector pins


def test_defaults_and_settings_shape():
    block = detector_settings({}, "allowed_weapons")
    assert block["enabled"] is True
    assert block["alert"] is False
    assert block["screenshot"] == "evidence"
    assert block["cooldown_s"] == 30.0
    assert block["exemptions"] == {}
    assert block["data_file"] == ""
    assert DETECTOR_DEFAULTS["allowed_weapons"]["alert"] is False


def test_allowed_weapon_in_the_snapshot_is_quiet():
    watch = _watch()
    assert watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(AIM120), _entry(MK82)]) == []


def test_disallowed_weapon_in_the_snapshot_raises_one_statistical_finding():
    watch = _watch()
    findings = watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(AIM120), _entry(AIM9X)])
    assert len(findings) == 1
    finding = findings[0]
    assert finding.detector == "allowed_weapons"
    assert finding.severity == "statistical"
    assert finding.detail == (
        "F-16C_50 carried or fired weapons.missiles.AIM_9X, which its DCS loadout does not allow")
    assert finding.measured == {"aircraft": "F-16C_50", "weapon": AIM9X, "source": "ammo"}
    assert finding.expected == {"allowlist": "weapon not listed for this aircraft"}


def test_exact_type_name_exemption_is_quiet_on_the_listed_aircraft_only():
    exemptions = {"Su-27": [PL12], "Su-33": [PL12]}
    watch = _watch({"allowed_weapons": {"exemptions": exemptions}})
    assert watch.ammo_snapshot(1.0, "Pilot", "Su-27", [_entry(PL12)]) == []
    assert watch.ammo_snapshot(2.0, "Pilot", "Su-33", [_entry(PL12)]) == []
    assert watch.record_shot(3.0, "Pilot", "Su-27", PL12) == []


def test_exemption_does_not_cover_another_aircraft():
    # The F/A-18C is in the allowlist without PL-12 and is not listed in exemptions.
    watch = _watch({"allowed_weapons": {"exemptions": {"Su-27": [PL12]}}})
    findings = watch.ammo_snapshot(1.0, "Pilot", "FA-18C_hornet", [_entry(PL12)])
    assert len(findings) == 1
    assert findings[0].measured == {"aircraft": "FA-18C_hornet", "weapon": PL12,
                                    "source": "ammo"}
    watch.clear_session("Pilot")
    assert len(watch.record_shot(2.0, "Pilot", "FA-18C_hornet", PL12)) == 1


def test_pattern_exemption_is_quiet_and_case_sensitive():
    watch = _watch({"allowed_weapons": {"exemptions": {"F-16C_50": ["weapons.missiles.AIM_9*"]}}})
    assert watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(AIM9X)]) == []
    wrong_case = _watch(
        {"allowed_weapons": {"exemptions": {"F-16C_50": ["weapons.missiles.aim_9*"]}}})
    assert len(wrong_case.ammo_snapshot(
        1.0, "Pilot", "F-16C_50", [_entry(AIM9X)])) == 1


def test_multiple_patterns_exempt_each_matching_weapon_for_that_aircraft():
    exemptions = {"F-16C_50": [AIM9X, "weapons.missiles.AGM_65*"]}
    watch = _watch({"allowed_weapons": {"exemptions": exemptions}})
    assert watch.ammo_snapshot(1.0, "Pilot", "F-16C_50",
                               [_entry(AIM9X), _entry(AGM65)]) == []
    # the other aircraft is still flagged for both weapons
    assert len(watch.ammo_snapshot(2.0, "Pilot", "FA-18C_hornet", [_entry(AGM65)])) == 1


def test_old_list_exemptions_form_is_dropped_and_marked_legacy():
    exemptions, legacy = parse_weapon_exemptions([PL12])
    assert exemptions == {}
    assert legacy is True
    watch = _watch({"allowed_weapons": {"exemptions": [PL12]}})
    assert watch.exemptions == {}
    assert len(watch.ammo_snapshot(1.0, "Pilot", "Su-27", [_entry(PL12)])) == 1


@pytest.mark.parametrize("raw", [None, "weapons.missiles.PL_12", 7, True])
def test_non_mapping_exemptions_value_is_dropped(raw):
    exemptions, legacy = parse_weapon_exemptions(raw)
    assert exemptions == {}
    assert legacy is False


def test_invalid_exemption_entries_are_dropped_safely():
    exemptions, legacy = parse_weapon_exemptions({
        "Su-27": [PL12, 7, "", None],
        "Su-33": "weapons.missiles.PL_12",
        "": [PL12],
        7: [PL12],
        "JF-17": [],
    })
    assert legacy is False
    assert exemptions == {"Su-27": (PL12,)}


def test_unknown_aircraft_type_is_quiet():
    watch = _watch()
    assert watch.ammo_snapshot(1.0, "Pilot", "MiG-29A", [_entry(AIM9X)]) == []
    assert watch.ammo_snapshot(1.0, "Pilot", "", [_entry(AIM9X)]) == []


def test_an_empty_aircraft_allowlist_is_treated_as_unknown():
    watch = _watch(allowlist={"F-16C_50": [], "FA-18C_hornet": [AIM9X]})
    assert watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(AIM9X)]) == []
    assert watch.record_shot(2.0, "Pilot", "F-16C_50", AIM9X) == []


def test_unknown_weapon_name_is_quiet():
    watch = _watch()
    assert watch.ammo_snapshot(
        1.0, "Pilot", "F-16C_50", [_entry("weapons.missiles.SUPER_CHEAT")]) == []
    assert watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [{"typeName": "", "count": 1}]) == []


def test_zero_count_entry_is_quiet():
    watch = _watch()
    assert watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(AIM9X, count=0)]) == []
    assert watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [{"typeName": AIM9X}]) == []


def test_snapshot_dedupe_reports_the_same_weapon_once_per_session():
    watch = _watch({"allowed_weapons": {"cooldown_s": 1.0}})
    assert len(watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(AIM9X)])) == 1
    assert watch.ammo_snapshot(100.0, "Pilot", "F-16C_50", [_entry(AIM9X)]) == []
    assert watch.ammo_snapshot(200.0, "Pilot", "F-16C_50", [_entry(AIM9X)]) == []


def test_aircraft_change_resets_the_dedupe_memory():
    watch = _watch({"allowed_weapons": {"cooldown_s": 1.0}})
    assert len(watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(AIM9X)])) == 1
    # the same weapon is allowed on the Hornet: no finding, but the aircraft memory changes
    assert watch.ammo_snapshot(5.0, "Pilot", "FA-18C_hornet", [_entry(AIM9X)]) == []
    findings = watch.ammo_snapshot(10.0, "Pilot", "F-16C_50", [_entry(AIM9X)])
    assert len(findings) == 1, "after an aircraft change the tuple is reported again"
    assert findings[0].severity == "statistical"


def test_shot_of_a_disallowed_weapon_is_flagged_and_unknown_shot_names_are_quiet():
    watch = _watch()
    findings = watch.record_shot(1.0, "Pilot", "F-16C_50", AIM9X)
    assert len(findings) == 1
    assert findings[0].measured["source"] == "shot"
    assert watch.record_shot(1.0, "Pilot", "F-16C_50", "AIM-120C") == []
    assert watch.record_shot(1.0, "Pilot", "F-16C_50", "") == []
    assert watch.record_shot(1.0, "Pilot", "F-16C_50", "Gun") == []


def test_repetition_escalates_to_critical_on_the_third_finding():
    # AIM-9X, AIM-120C and AGM-65D are all known weapons (allowed on the Hornet) and all
    # disallowed on the F-16C allowlist used here.
    watch = _watch({"allowed_weapons": {"cooldown_s": 1.0}},
                   {"F-16C_50": [MK82], "FA-18C_hornet": [AIM9X, AIM120, AGM65]})
    findings = watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(AIM9X)])
    findings += watch.ammo_snapshot(40.0, "Pilot", "F-16C_50", [_entry(AIM120)])
    findings += watch.ammo_snapshot(80.0, "Pilot", "F-16C_50", [_entry(AGM65)])
    assert [f.severity for f in findings] == ["statistical", "statistical", "critical"]
    assert findings[-1].detail.startswith("repeated 3x in this session:")


def test_disabled_detector_is_quiet():
    watch = _watch({"allowed_weapons": {"enabled": False}})
    assert watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(AIM9X)]) == []
    assert watch.record_shot(1.0, "Pilot", "F-16C_50", AIM9X) == []


def test_clear_session_forgets_escalation_and_dedupe():
    watch = _watch({"allowed_weapons": {"cooldown_s": 1.0}})
    assert len(watch.ammo_snapshot(1.0, "Pilot", "F-16C_50", [_entry(AIM9X)])) == 1
    watch.clear_session("Pilot")
    assert len(watch.ammo_snapshot(100.0, "Pilot", "F-16C_50", [_entry(AIM9X)])) == 1


def test_load_weapon_allowlist_reads_flat_and_wrapped_shapes(tmp_path):
    flat = tmp_path / "flat.json"
    flat.write_text(json.dumps({"F-16C_50": [MK82, AIM120, "", 7]}), encoding="utf-8")
    loaded = load_weapon_allowlist(str(flat))
    assert loaded == {"F-16C_50": frozenset({MK82, AIM120})}

    wrapped = tmp_path / "wrapped.json"
    wrapped.write_text(json.dumps({"aircraft": {"A-10A": [MK82]}}), encoding="utf-8")
    assert load_weapon_allowlist(str(wrapped)) == {"A-10A": frozenset({MK82})}

    with pytest.raises(FileNotFoundError):
        load_weapon_allowlist(str(tmp_path / "missing.json"))
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        load_weapon_allowlist(str(broken))


def test_load_weapon_allowlist_rejects_an_oversized_file(tmp_path, monkeypatch):
    path = tmp_path / "big.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("plugins.anticheat.detectors.MAX_ALLOWLIST_BYTES", 1)
    with pytest.raises(ValueError):
        load_weapon_allowlist(str(path))


SHIPPED_FLYABLE_ADDED = (
    "P-47D-30", "P-47D-30bl1", "P-47D-40",
    "P-51D", "P-51D-30-NA",
    "Mirage-F1BE", "Mirage-F1CE", "Mirage-F1EE", "Mirage-F1M-CE", "Mirage-F1M-EE",
)
SHIPPED_AI_ONLY_ADDED = (
    "A-20G", "AH-64A", "AH-64D", "B-17G", "B-52H",
    "F-14A", "F-15E", "F-16C bl.50", "F-16C bl.52d", "F-4E",
    "Mi-24V", "Mi-28N", "MiG-23MLD", "MiG-25PD", "MiG-25RBT", "MiG-29", "MiG-31",
    "Mirage-F1AD", "Mirage-F1AZ", "Mirage-F1BD", "Mirage-F1BQ", "Mirage-F1C-200",
    "Mirage-F1CG", "Mirage-F1CH", "Mirage-F1CJ", "Mirage-F1CK", "Mirage-F1CR",
    "Mirage-F1CT", "Mirage-F1CZ", "Mirage-F1DDA", "Mirage-F1ED", "Mirage-F1EDA",
    "Mirage-F1EH", "Mirage-F1EQ", "Mirage-F1JA",
    "RQ-1A Predator", "S-3B", "Su-24MR", "Su-30", "Tornado IDS", "Tu-142", "Tu-95MS",
)


def test_shipped_data_is_a_valid_sorted_allowlist():
    loaded = load_weapon_allowlist()
    assert "F-16C_50" in loaded
    assert MK82 in loaded["F-16C_50"]
    assert AIM120 in loaded["F-16C_50"]
    assert "weapons.bombs.GBU_10" in loaded["F-16C_50"]
    assert "weapons.missiles.P_77" in loaded["J-11A"]
    assert "weapons.missiles.AIM-7MH" in loaded["F-15C"]
    assert len(loaded) == 87
    raw = json.loads(SHIPPED_DATA.read_text(encoding="utf-8"))
    assert list(raw) == sorted(raw), "aircraft keys are not sorted"
    assert len(raw) == 87
    for aircraft, weapons in raw.items():
        assert weapons, f"{aircraft} has an empty weapon list"
        assert weapons == sorted(weapons), f"{aircraft} weapon list is not sorted"
        assert all(weapon.startswith("weapons.") for weapon in weapons)
    assert sum(len(weapons) for weapons in raw.values()) == 1683


def test_shipped_data_keeps_flyable_aircraft_and_drops_ai_only_types():
    raw = json.loads(SHIPPED_DATA.read_text(encoding="utf-8"))
    for aircraft in SHIPPED_FLYABLE_ADDED:
        assert aircraft in raw, f"flyable {aircraft} missing from the shipped matrix"
    for aircraft in SHIPPED_AI_ONLY_ADDED:
        assert aircraft not in raw, f"non-flyable {aircraft} shipped in the matrix"


# --------------------------------------------------------------- generator pins


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_dcs_fixture(root: Path) -> Path:
    dcs = root / "dcs"
    _write(dcs / "Scripts" / "Database" / "wsTypes.lua",
           "wsType_Weapon = 4\nwsType_Missile = 4\nwsType_Bomb = 5\nwsType_NURS = 7\n"
           "wsType_AA_Missile = 7\nwsType_Bomb_A = 9\n-- Bombs. Bombs.\nMk_82 = 31;\n")
    _write(dcs / "CoreMods" / "aircraft" / "AircraftWeaponPack" / "entry.lua", """
local aim = { name = "AIM_120C", wsTypeOfWeapon = {wsType_Weapon, wsType_Missile, wsType_AA_Missile, 1} }
declare_weapon(aim)
declare_loadout({ CLSID = "{AIM120}", attribute = aim.wsTypeOfWeapon, displayName = "AIM-120C" })
declare_loadout({ CLSID = "{HYDRA}", wsTypeOfWeapon = "weapons.nurs.HYDRA_70_M151", displayName = "Hydra" })
declare_loadout({ CLSID = "{MK82rack}", wsTypeOfWeapon = {wsType_Weapon, wsType_Bomb, wsType_Bomb_A, Mk_82}, displayName = "2x Mk-82" })
""")
    _write(dcs / "CoreMods" / "aircraft" / "TestPlane" / "TestPlane.lua", """
local stations = {
    { CLSID = "{AIM120}", Cx_gain = 1 },
    { CLSID = "{HYDRA}" },
    { CLSID = "{MK82rack}" },
    { CLSID = "{UNRESOLVED}" },
}
local plane = { Name = "Test_Plane", Pylons = { pylon(1, 0, 0, 0, 0, {}, stations, 1) } }
add_aircraft(plane)
""")
    _write(dcs / "CoreMods" / "aircraft" / "Broken" / "BrokenWeapons.lua", """
declare_loadout({ CLSID = "{BROKEN}", wsTypeOfWeapon = "weapons.bombs.Broken" })
error("this module does not evaluate")
""")
    return dcs


def test_generator_resolves_station_clsids_and_skips_erroring_modules(tmp_path, capsys):
    dcs = _make_dcs_fixture(tmp_path)
    output = tmp_path / "out" / "allowed.json"
    exit_code = build_allowlist.main(["--dcs-path", str(dcs), "--output", str(output)])
    assert exit_code == 0
    data = json.loads(output.read_text(encoding="utf-8"))
    assert data == {
        "Test_Plane": ["weapons.bombs.Mk_82", "weapons.missiles.AIM_120C",
                       "weapons.nurs.HYDRA_70_M151"],
    }
    printed = capsys.readouterr().out
    assert "aircraft: 1" in printed
    assert "weapons resolved: 3" in printed
    assert "skipped modules: 1" in printed
    assert "Broken/BrokenWeapons.lua" in printed


def test_generator_skips_a_module_that_does_not_evaluate(tmp_path):
    dcs = _make_dcs_fixture(tmp_path)
    _write(dcs / "CoreMods" / "aircraft" / "Erroring" / "Junk.lua",
           "declare_loadout({ CLSID = '{X}' })\nthis is not lua\n")
    allowlist, report = build_allowlist.build_allowlist(str(dcs))
    assert allowlist["Test_Plane"] == [
        "weapons.bombs.Mk_82", "weapons.missiles.AIM_120C", "weapons.nurs.HYDRA_70_M151"]
    skipped_files = {item["file"] for item in report["skipped"]}
    assert "CoreMods/aircraft/Erroring/Junk.lua" in skipped_files
    assert "CoreMods/aircraft/Broken/BrokenWeapons.lua" in skipped_files
    assert report["aircraft"] == 1
    assert report["weapons_total"] == 3
    assert report["per_aircraft"] == {"Test_Plane": 3}


def test_generator_cli_rejects_a_directory_without_coremods(tmp_path):
    exit_code = build_allowlist.main(["--dcs-path", str(tmp_path), "--output",
                                      str(tmp_path / "x.json")])
    assert exit_code == 2


def _make_f104_fixture(root: Path) -> Path:
    dcs = root / "dcs"
    _write(dcs / "Scripts" / "Database" / "wsTypes.lua", "")
    _write(dcs / "CoreMods" / "aircraft" / "AircraftWeaponPack" / "entry.lua", """
local sidewinder_b = { name = "AIM_9B", wsTypeOfWeapon = {4, 4, 7, 1} }
local sidewinder_j = { name = "AIM_9J", wsTypeOfWeapon = {4, 4, 7, 2} }
declare_weapon(sidewinder_b)
declare_weapon(sidewinder_j)
declare_loadout({ CLSID = "{AIM-9B}", attribute = sidewinder_b.wsTypeOfWeapon })
declare_loadout({ CLSID = "{AIM-9J}", attribute = sidewinder_j.wsTypeOfWeapon })
""")
    module = dcs / "CoreMods" / "aircraft" / "F-104"
    _write(module / "Tools.lua", """
function copyTable(src, target)
  target = target or {}
  for i, v in pairs(src) do
    if type(v) == 'table' then
      target[i] = target[i] or {}
      copyTable(v, target[i])
    else
      target[i] = v
    end
  end
  return target
end
""")
    _write(module / "Payloads.lua", """
function pylon_loadout(clsid)
  return { CLSID = clsid }
end
local stations = {
  pylon(1, 0, 0, 0, 0, {}, {}),
  pylon(2, 0, 0, 0, 0, {}, {}),
}
Pylons_Common = {}
copyTable(stations, Pylons_Common)
Pylons_Common[1].Launchers[#Pylons_Common[1].Launchers + 1] = pylon_loadout("{AIM-9B}")
Pylons_G = {}
copyTable(Pylons_Common, Pylons_G)
""")
    _write(module / "F-104G.lua", """
local plane = { Name = "F-104G", Pylons = Pylons_G }
add_aircraft(plane)
""")
    _write(module / "entry.lua", """
dofile(current_mod_path .. "/Tools.lua")
dofile(current_mod_path .. "/Payloads.lua")
dofile(current_mod_path .. "/F-104G.lua")
make_flyable("F-104G")
""")
    _write(module / "UnitPayloads" / "F-104G.lua", """
local unitPayloads = {
  ["name"] = "F-104G",
  ["payloads"] = {
    [1] = {
      ["name"] = "Tip 2*AIM-9J",
      ["pylons"] = {
        [1] = { ["CLSID"] = "{AIM-9J}", ["num"] = 1 },
        [2] = { ["CLSID"] = "LEFT_TIP_TANK_F104", ["num"] = 7 },
      },
      ["tasks"] = { Intercept, CAP, Escort, FighterSweep, GAI },
    },
  },
  ["unitType"] = "F-104G",
}
return unitPayloads
""")
    return dcs


def test_generator_unions_code_built_stations_and_unitpayloads_presets(tmp_path):
    dcs = _make_f104_fixture(tmp_path)
    allowlist, report = build_allowlist.build_allowlist(str(dcs))
    assert allowlist["F-104G"] == [
        "weapons.missiles.AIM_9B", "weapons.missiles.AIM_9J"]
    assert report["empty_dropped"] == 0
    assert not any(item["file"].endswith("UnitPayloads/F-104G.lua")
                   for item in report["skipped"])


def test_generator_drops_an_aircraft_with_an_empty_resolved_set(tmp_path):
    dcs = _make_f104_fixture(tmp_path)
    _write(dcs / "CoreMods" / "aircraft" / "Empty" / "Empty.lua", """
local stations = { { CLSID = "{UNRESOLVED}" } }
local plane = { Name = "Empty_Plane", Pylons = { pylon(1, 0, 0, 0, 0, {}, stations, 1) } }
add_aircraft(plane)
make_flyable("Empty_Plane")
""")
    allowlist, report = build_allowlist.build_allowlist(str(dcs))
    assert "Empty_Plane" not in allowlist
    assert report["empty_dropped"] == 1
    assert report["empty_dropped_aircraft"] == ["Empty_Plane"]
    assert "F-104G" in allowlist


def test_make_flyable_does_not_filter_aircraft(tmp_path):
    dcs = _make_f104_fixture(tmp_path)
    _write(dcs / "CoreMods" / "aircraft" / "Ground" / "Ground.lua", """
local stations = { { CLSID = "{AIM-9B}" } }
local plane = { Name = "Ground_Plane", Pylons = { pylon(1, 0, 0, 0, 0, {}, stations, 1) } }
add_aircraft(plane)
""")
    allowlist, report = build_allowlist.build_allowlist(str(dcs))
    assert allowlist["Ground_Plane"] == ["weapons.missiles.AIM_9B"]
    assert "F-104G" in allowlist
    assert "flyable_types" not in report
    assert "dropped" not in report


def test_aircraft_with_an_empty_allowlist_stays_unknown():
    watch = _watch(allowlist={"F-16C_50": [AIM120], "A-10A": [], "FA-18C_hornet": [MK82]})
    assert watch.ammo_snapshot(1.0, "Pilot", "A-10A", [_entry(AIM120)]) == []
    assert watch.record_shot(1.0, "Pilot", "A-10A", AIM120) == []
    findings = watch.record_shot(1.0, "Pilot", "FA-18C_hornet", AIM120)
    assert len(findings) == 1


# --------------------------------------------------------------- listener wiring


@pytest.fixture
def wiring(monkeypatch):
    calls = {"evidence": [], "flags": [], "alerts": []}

    async def ensure_session(apool, server_name, ucid, mission_name):
        return 7

    async def record_evidence(apool, session_id, finding, mission_time, evidence_ref=None):
        calls["evidence"].append((finding.detector, finding.severity, finding.detail))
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
    listener.plugin = types.SimpleNamespace(get_config=lambda server=None, **kwargs: config)
    return listener


def _server() -> types.SimpleNamespace:
    server = types.SimpleNamespace(name="Gotland", current_mission=None,
                                   settings={"advanced": {}})

    async def send_to_dcs(message: dict) -> None:
        pass

    server.send_to_dcs = send_to_dcs
    server.get_player = lambda name=None: types.SimpleNamespace(ucid="ucid-1", name=name)
    server.get_active_players = lambda: []
    return server


def test_listener_reports_a_disallowed_weapon_from_an_ammo_snapshot(wiring, tmp_path):
    data_file = tmp_path / "allow.json"
    data_file.write_text(json.dumps({"F-16C_50": [AIM120], "FA-18C_hornet": [AIM9X, AIM120]}),
                         encoding="utf-8")
    listener = _make_listener({
        "detectors": {
            "fuel": {"enabled": False, "screenshot": "none"},
            "fuel_flatline": {"enabled": False, "screenshot": "none"},
            "envelope": {"enabled": False, "screenshot": "none"},
            "displacement": {"enabled": False, "screenshot": "none"},
            "unlimited_weapons": {"enabled": False},
            "allowed_weapons": {"data_file": str(data_file), "screenshot": "none",
                                "cooldown_s": 1.0},
        }
    })
    server = _server()
    state = listener._state(server)
    state.sampling_sent = True
    state.ammo_resync_until = 0.0
    row = ["Pilot", "F-16C_50", 0.5, 1.0, 0.0, 1000.0, 0.0, 200.0, 0.0, 0.0, 11, 1, 0]
    ammo = [{"name": "Pilot", "uid": 11, "in_air": 1,
             "list": [_entry(AIM120, 2), _entry(AIM9X, 2)]}]
    asyncio.run(AnticheatEventListener.acSamples.callback(listener, server, {
        "command": "acSamples", "t": 1.0, "rows": [row], "ammo": ammo,
    }))
    detectors = [entry for entry in wiring["evidence"] if entry[0] == "allowed_weapons"]
    assert len(detectors) == 1
    assert detectors[0][1] == "statistical"
    assert AIM9X in detectors[0][2]
    assert wiring["alerts"] == []


def test_listener_reports_a_disallowed_shot_once_aircraft_type_is_known(wiring, tmp_path):
    data_file = tmp_path / "allow.json"
    data_file.write_text(json.dumps({"F-16C_50": [AIM120], "FA-18C_hornet": [AIM9X, AIM120]}),
                         encoding="utf-8")
    listener = _make_listener({
        "detectors": {
            "hit_without_shot": {"enabled": False},
            "unlimited_weapons": {"enabled": False},
            "allowed_weapons": {"data_file": str(data_file), "screenshot": "none"},
        }
    })
    server = _server()
    state = listener._state(server)
    state.types["Pilot"] = "F-16C_50"
    data = {
        "eventName": "S_EVENT_SHOT", "time": 5.0,
        "initiator": {"name": "Pilot", "type": "unit"},
        "weapon": {"name": AIM9X, "type": "missile"},
    }
    asyncio.run(AnticheatEventListener.onMissionEvent.callback(listener, server, data))
    detectors = [entry for entry in wiring["evidence"] if entry[0] == "allowed_weapons"]
    assert len(detectors) == 1
    assert detectors[0][1] == "statistical"


def test_listener_warns_once_on_the_old_list_exemptions_form_and_exempts_nothing(
        wiring, tmp_path, caplog):
    data_file = tmp_path / "allow.json"
    data_file.write_text(json.dumps({"Su-27": [AIM120], "Su-33": [AIM120],
                                     "JF-17": [PL12]}), encoding="utf-8")
    listener = _make_listener({
        "detectors": {
            "allowed_weapons": {
                "data_file": str(data_file),
                "screenshot": "none",
                "cooldown_s": 1.0,
                "exemptions": [PL12],
            },
        }
    })
    server = _server()
    with caplog.at_level(logging.WARNING, logger="tests.anticheat"):
        state = listener._state(server)
        listener._state(server)
        asyncio.run(AnticheatEventListener._refresh_allowed_weapons(listener, server, state))
    warnings = [record for record in caplog.records if "exemptions" in record.getMessage()]
    assert len(warnings) == 1, "one warning per server for the retired flat list form"
    message = warnings[0].getMessage()
    assert server.name in message
    assert "Su-27" in message and "PL_12" in message
    assert state.allowed_weapons.exemptions == {}
    findings = state.allowed_weapons.ammo_snapshot(1.0, "Pilot", "Su-27", [_entry(PL12)])
    assert len(findings) == 1, "the old flat list must never exempt a weapon"


def test_listener_per_aircraft_exemptions_are_quiet_for_listed_aircraft_only(wiring, tmp_path):
    data_file = tmp_path / "allow.json"
    data_file.write_text(json.dumps({"Su-27": [AIM120], "Su-33": [AIM120],
                                     "FA-18C_hornet": [AIM9X, AIM120],
                                     "JF-17": [PL12]}), encoding="utf-8")
    listener = _make_listener({
        "detectors": {
            "allowed_weapons": {
                "data_file": str(data_file),
                "screenshot": "none",
                "cooldown_s": 1.0,
                "exemptions": {"Su-27": [PL12], "Su-33": [PL12]},
            },
        }
    })
    server = _server()
    state = listener._state(server)
    assert state.allowed_weapons.exemptions == {"Su-27": (PL12,), "Su-33": (PL12,)}
    assert state.allowed_weapons.ammo_snapshot(1.0, "Pilot", "Su-27", [_entry(PL12)]) == []
    findings = state.allowed_weapons.ammo_snapshot(
        2.0, "Pilot", "FA-18C_hornet", [_entry(PL12)])
    assert len(findings) == 1
    assert findings[0].measured["aircraft"] == "FA-18C_hornet"
