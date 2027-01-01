"""Pins for the allowed-weapons fingerprints, the general/mod caches and their merge."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import types
from pathlib import Path

import pytest

from core import Status
from plugins.anticheat import allowlist as allowlist_module
from plugins.anticheat import listener as listener_module
from plugins.anticheat.allowlist import (
    cache_path, clear_general_fingerprint_cache, compute_fingerprint, compute_mod_fingerprint,
    general_cache_path, installation_key, read_cache,
    resolve_allowlist, resolve_general_allowlist, write_cache_atomic,
)
from plugins.anticheat.detectors import load_weapon_allowlist
from plugins.anticheat.listener import AnticheatEventListener

AIM120 = "weapons.missiles.AIM_120C"
HYDRA = "weapons.nurs.HYDRA_70_M151"
MK82 = "weapons.bombs.Mk_82"
MOD_WEAPON = "weapons.missiles.MOD_AAM"


@pytest.fixture(autouse=True)
def _fresh_fingerprint_memo(tmp_path, monkeypatch):
    """Each test gets an empty fingerprint memo and an isolated cache root."""
    monkeypatch.setattr(allowlist_module, "CACHE_ROOT", tmp_path / ".cache" / "anticheat")
    clear_general_fingerprint_cache()
    yield
    clear_general_fingerprint_cache()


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
    { CLSID = "{AIM120}" },
    { CLSID = "{HYDRA}" },
    { CLSID = "{MK82rack}" },
}
local plane = { Name = "Test_Plane", Pylons = { pylon(1, 0, 0, 0, 0, {}, stations, 1) } }
add_aircraft(plane)
""")
    _write(dcs / "CoreMods" / "aircraft" / "OtherPlane" / "OtherPlane.lua", """
local stations = { { CLSID = "{AIM120}" } }
local plane = { Name = "Other_Plane", Pylons = { pylon(1, 0, 0, 0, 0, {}, stations, 1) } }
add_aircraft(plane)
""")
    return dcs


def _make_mods(instance_home: Path) -> Path:
    mods = instance_home / "Mods" / "aircraft"
    _write(mods / "ModPlane" / "entry.lua", """
local mod = { name = "MOD_AAM", wsTypeOfWeapon = {wsType_Weapon, wsType_Missile, wsType_AA_Missile, 99} }
declare_weapon(mod)
declare_loadout({ CLSID = "{MODAAM}", attribute = mod.wsTypeOfWeapon, displayName = "Mod AAM" })
local stations = { { CLSID = "{MODAAM}" } }
local plane = { Name = "Mod_Plane", Pylons = { pylon(1, 0, 0, 0, 0, {}, stations, 1) } }
add_aircraft(plane)
""")
    _write(mods / "ModOverride" / "entry.lua", """
local stations = { { CLSID = "{HYDRA}" } }
local plane = { Name = "Test_Plane", Pylons = { pylon(1, 0, 0, 0, 0, {}, stations, 1) } }
add_aircraft(plane)
""")
    return mods


def _fallback(tmp_path: Path, entries: dict | None = None) -> Path:
    path = tmp_path / "fallback.json"
    path.write_text(json.dumps(entries or {}), encoding="utf-8")
    return path


def _bump_mtime(path: Path) -> None:
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000_000))


# --------------------------------------------------------------- fingerprint pins


def test_general_fingerprint_is_stable_and_changes_on_added_or_touched_files(tmp_path):
    dcs = _make_dcs_fixture(tmp_path)

    first = compute_fingerprint(str(dcs))
    assert compute_fingerprint(str(dcs)) == first

    added = dcs / "CoreMods" / "aircraft" / "TestPlane" / "extra.lua"
    _write(added, "-- extra file\n")
    changed_added = compute_fingerprint(str(dcs))
    assert changed_added != first

    _bump_mtime(dcs / "CoreMods" / "aircraft" / "TestPlane" / "TestPlane.lua")
    touched = compute_fingerprint(str(dcs))
    assert touched != changed_added

    # the wsTypes constants file is a generation input too
    _bump_mtime(dcs / "Scripts" / "Database" / "wsTypes.lua")
    assert compute_fingerprint(str(dcs)) != touched


def test_mod_fingerprint_covers_only_the_instance_mod_files(tmp_path):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    mods = _make_mods(instance_home)

    first = compute_mod_fingerprint(mods)
    assert compute_mod_fingerprint(mods) == first

    _bump_mtime(dcs / "CoreMods" / "aircraft" / "TestPlane" / "TestPlane.lua")
    assert compute_mod_fingerprint(mods) == first

    _bump_mtime(mods / "ModPlane" / "entry.lua")
    changed = compute_mod_fingerprint(mods)
    assert changed != first

    _write(mods / "ModPlane" / "extra.lua", "-- extra\n")
    assert compute_mod_fingerprint(mods) != changed


# --------------------------------------------------------------- general cache pins


def test_general_cache_generated_once_and_reused_by_a_second_instance(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    home_one = tmp_path / "instance1"
    home_two = tmp_path / "instance2"
    fallback = _fallback(tmp_path)
    calls: list[str] = []

    def general_generator(dcs_path):
        calls.append(str(dcs_path))
        return {"F-16C_50": [AIM120]}, {"mod_aircraft": 0}

    log = logging.getLogger("tests.anticheat.general.reuse")
    with caplog.at_level(logging.INFO, logger=log.name):
        first = resolve_allowlist(str(dcs), str(home_one),
                                  fallback_path=fallback,
                                  generator=general_generator, label="One", log=log)
        second = resolve_allowlist(str(dcs), str(home_two),
                                   fallback_path=fallback,
                                   generator=lambda *a: (_ for _ in ()).throw(
                                       AssertionError("second instance must reuse the general map")),
                                   label="Two", log=log)

    assert calls == [str(dcs)]
    assert first == second == {"F-16C_50": frozenset({AIM120})}
    shared = general_cache_path(dcs)
    assert read_cache(shared)["aircraft"] == {"F-16C_50": frozenset({AIM120})}
    assert read_cache(cache_path("instance1"))["aircraft"] == {}
    assert read_cache(cache_path("instance2"))["aircraft"] == {}
    assert "general cache hit for Two" in caplog.text


def test_general_cache_lives_under_the_bot_cache_root_not_the_instance_or_node_config(
        tmp_path):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    resolve_allowlist(str(dcs), str(instance_home),
                      fallback_path=_fallback(tmp_path),
                      generator=lambda _p: ({"F-16C_50": [AIM120]}, {}))

    shared = general_cache_path(dcs)
    assert shared.is_file()
    assert shared == tmp_path / ".cache" / "anticheat" / "general" \
        / installation_key(dcs) / "allowed_weapons.json"
    assert shared.parent.name == installation_key(dcs)
    assert instance_home not in shared.parents
    assert not (config_dir / "cache").exists()
    assert not (instance_home / "anticheat").exists()


def test_cache_root_is_derived_from_the_bot_root():
    assert allowlist_module.BOT_ROOT == Path(allowlist_module.__file__).resolve().parents[2]
    assert allowlist_module.default_cache_root() == \
        allowlist_module.BOT_ROOT / ".cache" / "anticheat"


def test_both_cache_paths_are_under_dot_cache_anticheat(tmp_path):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    resolve_allowlist(str(dcs), str(instance_home), instance_name="Gotland",
                      fallback_path=_fallback(tmp_path),
                      generator=lambda _p: ({"F-16C_50": [AIM120]}, {}))

    general = general_cache_path(dcs)
    mod = cache_path("Gotland")
    assert general.is_file() and mod.is_file()
    assert general == tmp_path / ".cache" / "anticheat" / "general" \
        / installation_key(dcs) / "allowed_weapons.json"
    assert mod == tmp_path / ".cache" / "anticheat" / "mods" / "Gotland" \
        / "allowed_weapons.json"
    assert not (config_dir / "cache").exists()
    assert not (instance_home / "anticheat").exists()


def test_installation_path_change_regenerates_and_keeps_separate_caches(tmp_path):
    dcs_a = _make_dcs_fixture(tmp_path / "a")
    dcs_b = _make_dcs_fixture(tmp_path / "b")
    instance_home = tmp_path / "instance"
    fallback = _fallback(tmp_path)
    calls: list[tuple[str, str]] = []

    def general_generator(dcs_path):
        calls.append((str(dcs_path), "A" if "a" in Path(dcs_path).parts else "B"))
        return {"Plane_A": [AIM120]}, {}

    resolve_allowlist(str(dcs_a), str(instance_home),                       fallback_path=fallback, generator=general_generator, label="Gotland")
    result = resolve_allowlist(str(dcs_b), str(instance_home),                                fallback_path=fallback, generator=general_generator,
                               label="Gotland")
    assert [entry[0] for entry in calls] == [str(dcs_a), str(dcs_b)]
    assert result["Plane_A"] == frozenset({AIM120})
    path_a = general_cache_path(dcs_a)
    path_b = general_cache_path(dcs_b)
    assert path_a.is_file() and path_b.is_file()
    assert path_a != path_b


def test_general_fingerprint_is_computed_once_per_installation_in_the_process(
        tmp_path, monkeypatch):
    dcs_a = _make_dcs_fixture(tmp_path / "a")
    dcs_b = _make_dcs_fixture(tmp_path / "b")
    fallback = _fallback(tmp_path)
    counted: list[str] = []
    real = allowlist_module.compute_fingerprint

    def counting(dcs_path, extra_roots=None):
        counted.append(str(dcs_path))
        return real(dcs_path, extra_roots)

    monkeypatch.setattr(allowlist_module, "compute_fingerprint", counting)
    generator = lambda _p: ({"F-16C_50": [AIM120]}, {})

    resolve_allowlist(str(dcs_a), str(tmp_path / "one"),                       fallback_path=fallback, generator=generator)
    resolve_allowlist(str(dcs_a), str(tmp_path / "two"),                       fallback_path=fallback, generator=generator)
    assert counted == [str(dcs_a)]

    resolve_allowlist(str(dcs_b), str(tmp_path / "three"),                       fallback_path=fallback, generator=generator)
    assert counted == [str(dcs_a), str(dcs_b)]


def test_deleting_the_general_cache_forces_a_fresh_fingerprint_and_regeneration(tmp_path):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    fallback = _fallback(tmp_path)
    calls: list[str] = []

    def general_generator(dcs_path):
        calls.append(str(dcs_path))
        return {"F-16C_50": [AIM120]}, {}

    resolve_allowlist(str(dcs), str(instance_home),                       fallback_path=fallback, generator=general_generator)
    shared = general_cache_path(dcs)
    assert shared.is_file()
    shared.unlink()
    result = resolve_allowlist(str(dcs), str(instance_home),                                fallback_path=fallback, generator=general_generator)
    assert len(calls) == 2
    assert result["F-16C_50"] == frozenset({AIM120})


# --------------------------------------------------------------- mod map pins


def test_mod_map_is_merged_over_the_general_map(tmp_path):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _make_mods(instance_home)

    result = resolve_allowlist(str(dcs), str(instance_home),                                fallback_path=_fallback(tmp_path))

    general = read_cache(general_cache_path(dcs))["aircraft"]
    mods = read_cache(cache_path("instance"))["aircraft"]
    assert general["Test_Plane"] == frozenset({AIM120, HYDRA, MK82})
    assert general["Other_Plane"] == frozenset({AIM120})
    assert "Mod_Plane" not in general
    assert mods == {"Mod_Plane": frozenset({MOD_WEAPON}), "Test_Plane": frozenset({HYDRA})}
    assert result == {
        "Mod_Plane": frozenset({MOD_WEAPON}),
        "Test_Plane": frozenset({HYDRA}),
        "Other_Plane": frozenset({AIM120}),
    }


def test_missing_mods_dir_caches_an_empty_mod_map_and_logs_it(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    fallback = _fallback(tmp_path)
    log = logging.getLogger("tests.anticheat.mods.missing")

    with caplog.at_level(logging.INFO, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home),
                                   fallback_path=fallback,
                                   generator=lambda _p: ({"F-16C_50": [AIM120]}, {}), log=log)

    assert result == {"F-16C_50": frozenset({AIM120})}
    mods = cache_path("instance")
    assert mods.is_file()
    assert read_cache(mods) == {
        "fingerprint": compute_mod_fingerprint(instance_home / "Mods" / "aircraft"),
        "aircraft": {},
        "unresolved": [],
        "runtime_clsids": [],
        "non_weapon_clsids": [],
        "station_map_digest": "",
    }
    assert "Anticheat: allowed-weapons mod map regenerated" in caplog.text
    assert "0 mod aircraft (no Mods/aircraft files)" in caplog.text


def test_mods_dir_without_lua_files_caches_an_empty_mod_map(tmp_path):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _write(instance_home / "Mods" / "aircraft" / "Readme.txt", "not a lua module\n")

    result = resolve_allowlist(str(dcs), str(instance_home),
                               fallback_path=_fallback(tmp_path),
                               generator=lambda _p: ({"F-16C_50": [AIM120]}, {}),
                               mod_generator=lambda *a: (_ for _ in ()).throw(
                                   AssertionError("no mod lua files must not run the mod generator")))
    assert result == {"F-16C_50": frozenset({AIM120})}
    assert read_cache(cache_path("instance"))["aircraft"] == {}


def test_mod_generation_failure_keeps_previous_mod_cache(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    mods = _make_mods(instance_home)
    fallback = _fallback(tmp_path)
    log = logging.getLogger("tests.anticheat.mods.previous")
    general = lambda _p: ({"F-16C_50": [AIM120]}, {})

    resolve_allowlist(str(dcs), str(instance_home),                       fallback_path=fallback, generator=general,
                      mod_generator=lambda *a: ({"Mod_Plane": [MOD_WEAPON]}, {}), log=log)
    _bump_mtime(mods / "ModPlane" / "entry.lua")

    def failing_mod(*_args):
        raise RuntimeError("mod lua exploded")

    with caplog.at_level(logging.WARNING, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home),                                    fallback_path=fallback, generator=general,
                                   mod_generator=failing_mod, label="Gotland", log=log)
    assert result["Mod_Plane"] == frozenset({MOD_WEAPON})
    assert "mod allowed-weapons regeneration failed for Gotland" in caplog.text
    assert "using previous mod allowed-weapons cache for Gotland" in caplog.text


def test_mod_generation_failure_without_a_previous_cache_uses_an_empty_mod_map(
        tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _make_mods(instance_home)
    log = logging.getLogger("tests.anticheat.mods.empty")

    def failing_mod(*_args):
        raise RuntimeError("mod lua exploded")

    with caplog.at_level(logging.INFO, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home),                                    fallback_path=_fallback(tmp_path),
                                   generator=lambda _p: ({"F-16C_50": [AIM120]}, {}),
                                   mod_generator=failing_mod, label="Gotland", log=log)
    assert result == {"F-16C_50": frozenset({AIM120})}
    assert "Anticheat: using empty mod map for Gotland" in caplog.text
    assert not cache_path("instance").exists()


# --------------------------------------------------------------- fallback pins


def test_general_failure_merges_the_shipped_fallback_with_the_mod_map(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _make_mods(instance_home)
    fallback = _fallback(tmp_path, {"Fallback_Plane": [AIM120]})
    log = logging.getLogger("tests.anticheat.general.fail")

    def failing_general(*_args):
        raise RuntimeError("lupa exploded")

    with caplog.at_level(logging.INFO, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home),                                    fallback_path=fallback, generator=failing_general,
                                   mod_generator=lambda *a: ({"Mod_Plane": [MOD_WEAPON]}, {}),
                                   label="Gotland", log=log)
    assert result == {
        "Fallback_Plane": frozenset({AIM120}),
        "Mod_Plane": frozenset({MOD_WEAPON}),
    }
    assert "general allowed-weapons regeneration failed for Gotland" in caplog.text
    assert "Anticheat: using shipped matrix for Gotland: 1 aircraft" in caplog.text
    assert "lupa exploded" in caplog.text
    assert not general_cache_path(dcs).exists()
    assert read_cache(cache_path("instance"))["aircraft"] == {
        "Mod_Plane": frozenset({MOD_WEAPON})}


def test_shipped_entries_missing_from_the_general_map_fill_the_gaps(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    fallback = _fallback(tmp_path, {"F-16C_50": [AIM120], "A-10A": [MK82]})
    log = logging.getLogger("tests.anticheat.general.fill")

    with caplog.at_level(logging.INFO, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home),
                                   fallback_path=fallback,
                                   generator=lambda _p: ({"A-10A": [MK82]}, {}),
                                   label="Gotland", log=log)
    assert result == {
        "F-16C_50": frozenset({AIM120}),
        "A-10A": frozenset({MK82}),
    }
    assert "shipped matrix filled 1 aircraft missing from the general map for Gotland" in \
        caplog.text


def test_failing_general_generator_falls_back_to_shipped_and_never_raises(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    log = logging.getLogger("tests.anticheat.general.fail2")
    fallback = _fallback(tmp_path, {"A-10A": [MK82]})

    def generator(*_args):
        raise RuntimeError("lupa exploded")

    with caplog.at_level(logging.WARNING, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home),                                    fallback_path=fallback, generator=generator, log=log)
    assert result == {"A-10A": frozenset({MK82})}
    assert "general allowed-weapons regeneration failed" in caplog.text
    assert not general_cache_path(dcs).exists()


def test_failing_general_generator_keeps_the_previous_general_cache(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    fallback = _fallback(tmp_path)
    log = logging.getLogger("tests.anticheat.general.previous")

    resolve_allowlist(str(dcs), str(instance_home),                       fallback_path=fallback, generator=lambda _p: ({"F-16C_50": [AIM120]}, {}),
                      log=log)
    shared = general_cache_path(dcs)
    shared.unlink()

    # Put a stale general cache back, then fail regeneration with a different input path.
    write_cache_atomic(shared, "stale", {"F-16C_50": [AIM120]})
    _bump_mtime(dcs / "CoreMods" / "aircraft" / "TestPlane" / "TestPlane.lua")
    clear_general_fingerprint_cache()

    def failing(*_args):
        raise RuntimeError("regeneration broke")

    with caplog.at_level(logging.WARNING, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home),                                    fallback_path=fallback, generator=failing, log=log)
    assert result == {"F-16C_50": frozenset({AIM120})}
    assert "using previous general allowed-weapons cache" in caplog.text


def test_corrupt_general_cache_never_raises_and_regenerates_or_falls_back(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    shared = general_cache_path(dcs)
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_text("{not json", encoding="utf-8")
    log = logging.getLogger("tests.anticheat.general.corrupt")

    def failing(*_args):
        raise RuntimeError("cannot generate")

    with caplog.at_level(logging.WARNING, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home),                                    fallback_path=_fallback(tmp_path, {"A-10A": [MK82]}),
                                   generator=failing, log=log)
    assert result == {"A-10A": frozenset({MK82})}
    assert "unreadable" in caplog.text
    assert "regeneration failed" in caplog.text

    result = resolve_allowlist(str(dcs), str(instance_home),                                fallback_path=_fallback(tmp_path),
                               generator=lambda _p: ({"F-16C_50": [AIM120]}, {}), log=log)
    assert result == {"F-16C_50": frozenset({AIM120})}
    assert read_cache(shared)["aircraft"] == {"F-16C_50": frozenset({AIM120})}


def test_without_dcs_or_instance_home_uses_the_shipped_fallback(tmp_path):
    assert resolve_allowlist() == load_weapon_allowlist()
    assert resolve_allowlist(str(tmp_path / "missing")) == load_weapon_allowlist()
    assert resolve_allowlist(None, str(tmp_path)) == load_weapon_allowlist()


# --------------------------------------------------------------- source logging pins


def test_data_file_source_logs_info_with_aircraft_and_weapon_counts(tmp_path, caplog):
    data_file = tmp_path / "allow.json"
    data_file.write_text(json.dumps({"F-16C_50": [AIM120, MK82]}), encoding="utf-8")
    log = logging.getLogger("tests.anticheat.source.datafile")
    with caplog.at_level(logging.INFO, logger=log.name):
        result = resolve_allowlist(data_file=str(data_file), label="Gotland", log=log)
    assert result == {"F-16C_50": frozenset({AIM120, MK82})}
    expected = ("Anticheat: allowed-weapons data file for Gotland: 1 aircraft, 2 weapons (%s)"
                % data_file)
    assert expected in caplog.text


def test_missing_dcs_path_warns_once_per_server_then_logs_info(tmp_path, caplog):
    log = logging.getLogger("tests.anticheat.source.nodcs")
    warned = set()
    with caplog.at_level(logging.INFO, logger=log.name):
        first = resolve_allowlist(None, str(tmp_path), label="Gotland", log=log, warned=warned)
        second = resolve_allowlist(None, str(tmp_path), label="Gotland", log=log, warned=warned)
    assert first == second == load_weapon_allowlist()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert len(caplog.records) == 2
    expected = ("Anticheat: node configures no DCS installation path for Gotland; "
                "using shipped matrix: %d aircraft" % len(first))
    assert expected in caplog.text


def test_missing_instance_home_warns_once_per_server(tmp_path, caplog):
    log = logging.getLogger("tests.anticheat.source.nohome")
    warned = set()
    with caplog.at_level(logging.INFO, logger=log.name):
        first = resolve_allowlist(str(tmp_path), None, label="Gotland", log=log, warned=warned)
        second = resolve_allowlist(str(tmp_path), None, label="Gotland", log=log, warned=warned)
    assert first == second == load_weapon_allowlist()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    expected = ("Anticheat: instance home unavailable for Gotland; "
                "using shipped matrix: %d aircraft" % len(first))
    assert expected in caplog.text


def test_non_generate_initial_load_logs_both_cached_parts(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _make_mods(instance_home)
    fallback = _fallback(tmp_path)
    generated = resolve_allowlist(str(dcs), str(instance_home),
                                  fallback_path=fallback)

    log = logging.getLogger("tests.anticheat.source.initial")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home),                                    fallback_path=fallback, generate=False,
                                   label="Gotland", log=log)
    assert result == generated
    assert ("Anticheat: allowed-weapons general cached matrix for Gotland (%s): "
            "2 aircraft, 4 weapons") % dcs in caplog.text
    assert ("Anticheat: allowed-weapons mod map cached matrix for Gotland (%s): "
            "2 mod aircraft") % instance_home in caplog.text
    assert re.search(
        r"Anticheat: allowed-weapons merged for Gotland in \d+\.\d s: "
        r"3 aircraft \(2 mod\), 3 weapons", caplog.text)


def test_non_generate_without_caches_logs_shipped_general_and_empty_mod_map(
        tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    fallback = _fallback(tmp_path, {"F-16C_50": [AIM120]})
    log = logging.getLogger("tests.anticheat.source.nocache")
    with caplog.at_level(logging.INFO, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home),                                    fallback_path=fallback, generate=False,
                                   label="Gotland", log=log)
    assert result == {"F-16C_50": frozenset({AIM120})}
    assert ("Anticheat: allowed-weapons general cache missing for Gotland (%s); "
            "using shipped matrix: 1 aircraft") % dcs in caplog.text
    assert ("Anticheat: allowed-weapons mod map cache missing for Gotland (%s); "
            "using 0 mod aircraft") % instance_home in caplog.text


def test_source_log_lines_include_durations_per_part_and_merged(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    fallback = _fallback(tmp_path)
    log = logging.getLogger("tests.anticheat.source.timing")

    def general_generator(*_args):
        return {"F-16C_50": [AIM120]}, {"mod_aircraft": 0}

    with caplog.at_level(logging.INFO, logger=log.name):
        resolve_allowlist(str(dcs), str(instance_home),                           fallback_path=fallback, generator=general_generator,
                          label="Gotland", log=log)
        resolve_allowlist(str(dcs), str(instance_home),                           fallback_path=fallback, generator=general_generator,
                          label="Gotland", log=log)
    text = caplog.text
    assert re.search(
        r"Anticheat: allowed-weapons general regenerated for Gotland \(.*\) in \d+\.\d s: "
        r"1 aircraft, 1 weapons", text)
    assert re.search(
        r"Anticheat: allowed-weapons mod map regenerated for Gotland \(.*\) in \d+\.\d s: "
        r"0 mod aircraft \(no Mods/aircraft files\)", text)
    assert re.search(
        r"Anticheat: allowed-weapons general cache hit for Gotland \(.*\) "
        r"\(fingerprint \d+\.\d s\): 1 aircraft, 1 weapons", text)
    assert re.search(
        r"Anticheat: allowed-weapons mod map cache hit for Gotland \(.*\) "
        r"\(fingerprint \d+\.\d s\): 0 mod aircraft", text)
    assert re.search(
        r"Anticheat: allowed-weapons merged for Gotland in \d+\.\d s: "
        r"1 aircraft \(0 mod\), 1 weapons", text)


def test_listener_warns_once_per_server_on_missing_paths(caplog):
    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = logging.getLogger("tests.anticheat.source.listener")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(
        get_config=lambda server=None, **kwargs: {"detectors": {}})
    server = types.SimpleNamespace(name="Gotland")
    with caplog.at_level(logging.INFO, logger=listener.log.name):
        state = listener._state(server)
        asyncio.run(listener._refresh_allowed_weapons(server, state))
        asyncio.run(listener._refresh_allowed_weapons(server, state))
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    expected = ("Anticheat: node configures no DCS installation path for Gotland; "
                "using shipped matrix: %d aircraft" % len(load_weapon_allowlist()))
    assert expected in caplog.text


# --------------------------------------------------------------- mod aircraft pins


def test_mod_aircraft_are_merged_and_mod_type_wins_its_own_type_name(tmp_path):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _make_mods(instance_home)

    result = resolve_allowlist(str(dcs), str(instance_home),                                fallback_path=_fallback(tmp_path))
    assert result["Mod_Plane"] == frozenset({MOD_WEAPON})
    assert result["Test_Plane"] == frozenset({HYDRA})
    raw = json.loads(cache_path("instance").read_text(encoding="utf-8"))
    assert raw["aircraft"]["Test_Plane"] == [HYDRA]


def test_detector_uses_the_instance_matrix(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _make_mods(instance_home)
    config_dir = tmp_path / "config"
    config_dir.mkdir()

    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = logging.getLogger("tests.anticheat.cache.listener")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(get_config=lambda server=None, **kwargs: {
        "detectors": {"allowed_weapons": {"cooldown_s": 1.0, "screenshot": "none"}}
    })
    server = types.SimpleNamespace(
        name="Gotland",
        node=types.SimpleNamespace(locals={"DCS": {"installation": str(dcs)}},
                                   config_dir=str(config_dir)),
        instance=types.SimpleNamespace(home=str(instance_home)),
    )
    state = listener._state(server)
    asyncio.run(listener._refresh_allowed_weapons(server, state))

    assert general_cache_path(dcs).is_file()
    assert not (config_dir / "cache").exists()
    assert state.allowed_weapons.allowlist["Mod_Plane"] == frozenset({MOD_WEAPON})
    assert state.allowed_weapons.allowlist["Test_Plane"] == frozenset({HYDRA})
    findings = state.allowed_weapons.ammo_snapshot(
        1.0, "Pilot", "Mod_Plane", [{"typeName": AIM120, "count": 2}])
    assert len(findings) == 1
    assert findings[0].detector == "allowed_weapons"
    assert AIM120 in findings[0].detail
    assert state.allowed_weapons.ammo_snapshot(
        1.0, "Pilot", "Mod_Plane", [{"typeName": MOD_WEAPON, "count": 2}]) == []


# --------------------------------------------------------------- background resolution pins


def _listener_with_config(config: dict | None = None) -> AnticheatEventListener:
    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = logging.getLogger("tests.anticheat.async")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(
        get_config=lambda server=None, **kwargs: config or {"detectors": {}})
    return listener


def _running_server(dcs: Path, instance_home: Path,
                    status: Status = Status.RUNNING) -> types.SimpleNamespace:
    sent: list[dict] = []
    server = types.SimpleNamespace(
        name="Gotland", current_mission=None, sent=sent,
        settings={"advanced": {}}, status=status,
        node=types.SimpleNamespace(locals={"DCS": {"installation": str(dcs)}},
                                   config_dir=str(instance_home.parent / "config")),
        instance=types.SimpleNamespace(home=str(instance_home)),
    )

    async def send_to_dcs(message: dict) -> None:
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    server.get_player = lambda name=None: types.SimpleNamespace(ucid="ucid-1", name=name)
    server.get_active_players = lambda: []
    return server


INITIAL_MATRIX = {"Initial_Plane": [AIM120], "Other_Plane": [MK82]}


def test_sampling_starts_before_the_background_generator_returns(tmp_path, monkeypatch):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _make_mods(instance_home)
    write_cache_atomic(cache_path("instance"), "old", INITIAL_MATRIX)

    real_resolve = listener_module.resolve_allowlist
    started = threading.Event()
    release = threading.Event()

    def slow_resolve(*args, **kwargs):
        if not kwargs.get("generate", True):
            return real_resolve(*args, **kwargs)
        started.set()
        assert release.wait(5), "test never released the generator"
        return {"F-16C_50": frozenset({MK82})}

    monkeypatch.setattr(listener_module, "resolve_allowlist", slow_resolve)
    listener = _listener_with_config()
    server = _running_server(dcs, instance_home)

    async def scenario():
        await AnticheatEventListener.registerDCSServer.callback(listener, server, {})
        state = listener._state(server)
        assert state.sampling_sent is True
        assert [message["command"] for message in server.sent] == ["startSampling"]
        assert state.allowed_weapons.allowlist["Initial_Plane"] == frozenset({AIM120})
        assert state.allowed_weapons.allowlist["Other_Plane"] == frozenset({MK82})
        findings = state.allowed_weapons.ammo_snapshot(
            1.0, "Pilot", "Initial_Plane", [{"typeName": MK82, "count": 1}])
        assert findings == [], "checks stay suspended while the refresh is pending"
        assert state.allowed_weapons.suspended is True
        assert not release.is_set()
        assert await asyncio.to_thread(started.wait, 5)
        release.set()
        task = state.allowed_weapons_task
        assert task is not None
        await task
        assert state.allowed_weapons.allowlist == {"F-16C_50": frozenset({MK82})}
        assert [message["command"] for message in server.sent] == ["startSampling",
                                                                    "acReadStations"]
        assert state.allowed_weapons.suspended is True
        await AnticheatEventListener.acAircraftStations.callback(
            listener, server, {"chunk_count": 0, "error": "unit database unavailable"})
        assert state.allowed_weapons.suspended is False

    asyncio.run(scenario())


def test_mission_load_starts_sampling_and_swaps_when_the_task_finishes(tmp_path, monkeypatch):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _make_mods(instance_home)
    write_cache_atomic(cache_path("instance"), "old", INITIAL_MATRIX)

    real_resolve = listener_module.resolve_allowlist

    def resolve(*args, **kwargs):
        if not kwargs.get("generate", True):
            return real_resolve(*args, **kwargs)
        return {"F-16C_50": frozenset({MK82})}

    monkeypatch.setattr(listener_module, "resolve_allowlist", resolve)
    listener = _listener_with_config()
    server = _running_server(dcs, instance_home, status=Status.STOPPED)

    async def scenario():
        state = listener._state(server)
        await AnticheatEventListener.onMissionLoadEnd.callback(listener, server, {})
        assert state.sampling_sent is True
        assert [message["command"] for message in server.sent] == ["startSampling"]
        task = state.allowed_weapons_task
        assert task is not None
        await task
        assert state.allowed_weapons.allowlist == {"F-16C_50": frozenset({MK82})}

    asyncio.run(scenario())


def test_background_failure_keeps_previous_matrix_and_warns_once(
        tmp_path, monkeypatch, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _make_mods(instance_home)
    write_cache_atomic(cache_path("instance"), "old", INITIAL_MATRIX)

    real_resolve = listener_module.resolve_allowlist

    def failing(*args, **kwargs):
        if not kwargs.get("generate", True):
            return real_resolve(*args, **kwargs)
        raise RuntimeError("generator exploded")

    monkeypatch.setattr(listener_module, "resolve_allowlist", failing)
    listener = _listener_with_config()
    server = _running_server(dcs, instance_home)

    async def scenario():
        state = listener._state(server)
        for _ in range(2):
            listener._schedule_allowed_weapons_refresh(server, state)
            task = state.allowed_weapons_task
            await task
            assert state.allowed_weapons.allowlist["Initial_Plane"] == frozenset({AIM120})
            assert state.allowed_weapons.allowlist["Other_Plane"] == frozenset({MK82})

    with caplog.at_level(logging.DEBUG, logger=listener.log.name):
        asyncio.run(scenario())
    warnings = [record for record in caplog.records
                if record.levelno == logging.WARNING
                and "refresh failed" in record.getMessage()]
    assert len(warnings) == 1
    assert "generator exploded" in warnings[0].getMessage()


def test_second_mission_load_supersedes_running_generator_and_writes_once(
        tmp_path, monkeypatch):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _make_mods(instance_home)
    releases = {1: threading.Event(), 2: threading.Event()}
    entered = {1: threading.Event(), 2: threading.Event()}
    finished = {1: threading.Event(), 2: threading.Event()}
    calls: list[int] = []

    def fake_general_generator(dcs_path, extra_roots=None):
        index = len(calls) + 1
        calls.append(index)
        entered[index].set()
        assert releases[index].wait(5), "test never released the generator"
        finished[index].set()
        return {"Plane_%d" % index: [AIM120]}, {"mod_aircraft": 0}

    monkeypatch.setattr(allowlist_module, "build_allowlist", fake_general_generator)
    monkeypatch.setattr(allowlist_module, "build_mod_allowlist",
                        lambda dcs_path, mods: ({"Mod_Plane": [MOD_WEAPON]}, {}))
    listener = _listener_with_config()
    server = _running_server(dcs, instance_home)

    async def scenario():
        state = listener._state(server)
        listener._schedule_allowed_weapons_refresh(server, state)
        first_task = state.allowed_weapons_task
        assert first_task is not None
        assert await asyncio.to_thread(entered[1].wait, 5)
        listener._schedule_allowed_weapons_refresh(server, state)
        second_task = state.allowed_weapons_task
        assert second_task is not None and second_task is not first_task
        assert await asyncio.to_thread(entered[2].wait, 5)
        releases[2].set()
        await second_task
        shared = general_cache_path(dcs)
        assert read_cache(shared)["aircraft"] == {"Plane_2": frozenset({AIM120})}
        assert state.allowed_weapons.allowlist["Plane_2"] == frozenset({AIM120})
        assert "Plane_1" not in state.allowed_weapons.allowlist
        releases[1].set()
        assert await asyncio.to_thread(finished[1].wait, 5)
        await asyncio.sleep(0.05)
        assert read_cache(shared)["aircraft"] == {"Plane_2": frozenset({AIM120})}
        assert read_cache(cache_path("instance"))["aircraft"] == {
            "Mod_Plane": frozenset({MOD_WEAPON})}
        assert state.allowed_weapons.allowlist["Plane_2"] == frozenset({AIM120})

    asyncio.run(scenario())


# --------------------------------------------------------------- startup general map pins


def _no_plugin_lifecycle(monkeypatch) -> None:
    """Stand under ``Plugin``'s lifecycle: it installs a plugin and unregisters a listener."""
    async def noop(self) -> None:
        return None

    monkeypatch.setattr("core.plugin.Plugin.cog_load", noop)
    monkeypatch.setattr("core.plugin.Plugin.cog_unload", noop)


def _startup_listener(node, log=None) -> AnticheatEventListener:
    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = log or logging.getLogger("tests.anticheat.startup")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(
        node=node, get_config=lambda server=None, **kwargs: {"detectors": {}})
    listener.general_startup_task = None
    listener.general_startup_key = None
    return listener


def _startup_cog(listener):
    from plugins.anticheat.commands import Anticheat

    cog = object.__new__(Anticheat)
    cog.eventlistener = listener
    cog.log = listener.log
    return cog


def test_cog_load_starts_the_general_map_task_and_logs(tmp_path, monkeypatch, caplog):
    _no_plugin_lifecycle(monkeypatch)
    dcs = _make_dcs_fixture(tmp_path)
    config_dir = tmp_path / "config"
    node = types.SimpleNamespace(name="Master", config_dir=str(config_dir),
                                 locals={"DCS": {"installation": str(dcs)}})
    log = logging.getLogger("tests.anticheat.startup.load")
    listener = _startup_listener(node, log)
    cog = _startup_cog(listener)
    entered = threading.Event()
    release = threading.Event()

    def slow_generator(dcs_path, extra_roots=None):
        entered.set()
        assert release.wait(5), "test never released the generator"
        return {"F-16C_50": [AIM120]}, {"mod_aircraft": 0}

    monkeypatch.setattr(allowlist_module, "build_allowlist", slow_generator)

    async def scenario():
        with caplog.at_level(logging.INFO, logger=log.name):
            await cog.cog_load()
            task = listener.general_startup_task
            assert task is not None
            assert not task.done(), "cog_load must not wait for the general map"
            assert await asyncio.to_thread(entered.wait, 5)
            release.set()
            await task

    asyncio.run(scenario())
    shared = general_cache_path(dcs)
    assert read_cache(shared)["aircraft"] == {"F-16C_50": frozenset({AIM120})}
    assert re.search(
        r"Anticheat: allowed-weapons general regenerated for Master \(.*\) in \d+\.\d s: "
        r"1 aircraft, 1 weapons", caplog.text)


def test_cog_load_general_cache_hit_logs_info_and_does_not_regenerate(
        tmp_path, monkeypatch, caplog):
    _no_plugin_lifecycle(monkeypatch)
    dcs = _make_dcs_fixture(tmp_path)
    config_dir = tmp_path / "config"
    resolve_general_allowlist(str(dcs),
                              generator=lambda _p: ({"F-16C_50": [AIM120]}, {}))
    node = types.SimpleNamespace(name="Master", config_dir=str(config_dir),
                                 locals={"DCS": {"installation": str(dcs)}})
    log = logging.getLogger("tests.anticheat.startup.hit")
    listener = _startup_listener(node, log)
    cog = _startup_cog(listener)
    monkeypatch.setattr(allowlist_module, "build_allowlist",
                        lambda *_a: (_ for _ in ()).throw(
                            AssertionError("cache hit must not regenerate")))

    async def scenario():
        with caplog.at_level(logging.INFO, logger=log.name):
            await cog.cog_load()
            await listener.general_startup_task

    asyncio.run(scenario())
    assert re.search(
        r"Anticheat: allowed-weapons general cache hit for Master \(.*\) "
        r"\(fingerprint \d+\.\d s\): 1 aircraft, 1 weapons", caplog.text)


def test_cog_load_warns_when_the_node_has_no_dcs_installation(tmp_path, monkeypatch, caplog):
    _no_plugin_lifecycle(monkeypatch)
    node = types.SimpleNamespace(name="Master", config_dir=str(tmp_path / "config"),
                                 locals={"DCS": {}})
    log = logging.getLogger("tests.anticheat.startup.nodcs")
    listener = _startup_listener(node, log)
    cog = _startup_cog(listener)
    with caplog.at_level(logging.INFO, logger=log.name):
        asyncio.run(cog.cog_load())
    assert listener.general_startup_task is None
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "DCS.installation" in warnings[0].getMessage()


def test_server_register_during_a_running_startup_task_does_not_generate_twice(
        tmp_path, monkeypatch):
    _no_plugin_lifecycle(monkeypatch)
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _make_mods(instance_home)
    config_dir = instance_home.parent / "config"
    node = types.SimpleNamespace(name="Master", config_dir=str(config_dir),
                                 locals={"DCS": {"installation": str(dcs)}})
    log = logging.getLogger("tests.anticheat.startup.attach")
    listener = _startup_listener(node, log)
    cog = _startup_cog(listener)
    entered = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def slow_generator(dcs_path, extra_roots=None):
        calls.append(str(dcs_path))
        entered.set()
        assert release.wait(5), "test never released the generator"
        return {"F-16C_50": [AIM120]}, {"mod_aircraft": 0}

    monkeypatch.setattr(allowlist_module, "build_allowlist", slow_generator)
    monkeypatch.setattr(allowlist_module, "build_mod_allowlist",
                        lambda dcs_path, mods: ({"Mod_Plane": [MOD_WEAPON]}, {}))
    server = _running_server(dcs, instance_home)

    async def scenario():
        await cog.cog_load()
        startup = listener.general_startup_task
        assert startup is not None
        assert await asyncio.to_thread(entered.wait, 5)
        await AnticheatEventListener.registerDCSServer.callback(listener, server, {})
        state = listener._state(server)
        refresh = state.allowed_weapons_task
        assert refresh is not None and not refresh.done()
        await asyncio.sleep(0.05)
        assert calls == [str(dcs)], "the register refresh must attach, not generate again"
        release.set()
        await refresh
        await startup
        assert calls == [str(dcs)]
        assert [message["command"] for message in server.sent] == ["startSampling",
                                                                    "acReadStations"]

    asyncio.run(scenario())
    shared = general_cache_path(dcs)
    assert read_cache(shared)["aircraft"] == {"F-16C_50": frozenset({AIM120})}


def test_startup_resolution_failure_warns_and_keeps_the_shipped_fallback(
        tmp_path, monkeypatch, caplog):
    _no_plugin_lifecycle(monkeypatch)
    dcs = _make_dcs_fixture(tmp_path)
    config_dir = tmp_path / "config"
    fallback = _fallback(tmp_path, {"A-10A": [MK82]})
    monkeypatch.setattr(allowlist_module, "DEFAULT_ALLOWLIST_FILE", str(fallback))
    node = types.SimpleNamespace(name="Master", config_dir=str(config_dir),
                                 locals={"DCS": {"installation": str(dcs)}})
    log = logging.getLogger("tests.anticheat.startup.fail")
    listener = _startup_listener(node, log)
    cog = _startup_cog(listener)

    def failing_generator(*_args):
        raise RuntimeError("lupa exploded")

    monkeypatch.setattr(allowlist_module, "build_allowlist", failing_generator)

    async def scenario():
        with caplog.at_level(logging.INFO, logger=log.name):
            await cog.cog_load()
            task = listener.general_startup_task
            assert task is not None
            await task

    asyncio.run(scenario())
    assert "general allowed-weapons regeneration failed for Master" in caplog.text
    assert "lupa exploded" in caplog.text
    assert "Anticheat: using shipped matrix for Master: 1 aircraft" in caplog.text
    assert not general_cache_path(dcs).exists()


# --------------------------------------------------------------- make_flyable and empty guards


def _add_make_flyable_entry(dcs: Path) -> None:
    _write(dcs / "CoreMods" / "aircraft" / "TestPlane" / "entry.lua",
           "make_flyable('Test_Plane', current_mod_path .. '/Cockpit/Scripts/', "
           "{self_ID, 'Test'}, current_mod_path .. '/comm.lua')\n")


def test_make_flyable_does_not_filter_the_general_map(tmp_path):
    dcs = _make_dcs_fixture(tmp_path)
    _add_make_flyable_entry(dcs)
    instance_home = tmp_path / "instance"

    result = resolve_allowlist(str(dcs), str(instance_home),
                               fallback_path=_fallback(tmp_path))

    assert result == {
        "Test_Plane": frozenset({AIM120, HYDRA, MK82}),
        "Other_Plane": frozenset({AIM120}),
    }
    general = read_cache(general_cache_path(dcs))["aircraft"]
    assert set(general) == {"Test_Plane", "Other_Plane"}


def test_mod_aircraft_with_make_flyable_is_kept_in_the_mod_map(tmp_path):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    _write(instance_home / "Mods" / "aircraft" / "FlyMod" / "entry.lua", """
make_flyable('Fly_Mod', current_mod_path .. '/Cockpit/Scripts/', {}, current_mod_path .. '/comm.lua')
local stations = { { CLSID = "{AIM120}" } }
local plane = { Name = "Fly_Mod", Pylons = { pylon(1, 0, 0, 0, 0, {}, stations, 1) } }
add_aircraft(plane)
""")

    result = resolve_allowlist(
        str(dcs), str(instance_home), instance_name="Gotland",
        fallback_path=_fallback(tmp_path),
        generator=lambda _p: ({"F-16C_50": [AIM120]}, {}))

    assert result["Fly_Mod"] == frozenset({AIM120})
    assert read_cache(cache_path("Gotland"))["aircraft"] == {"Fly_Mod": frozenset({AIM120})}


def test_empty_general_generation_is_not_written_and_falls_back_to_shipped(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    fallback = _fallback(tmp_path, {"A-10A": [MK82]})
    log = logging.getLogger("tests.anticheat.empty.generation")

    with caplog.at_level(logging.INFO, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home), fallback_path=fallback,
                                   generator=lambda _p: ({}, {"aircraft": 0}), log=log)

    assert result == {"A-10A": frozenset({MK82})}
    assert not general_cache_path(dcs).exists()
    assert "general allowed-weapons regeneration failed" in caplog.text
    assert "generation returned 0 aircraft" in caplog.text
    assert "Anticheat: using shipped matrix for" in caplog.text


def test_empty_general_generation_keeps_the_previous_cache(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    fallback = _fallback(tmp_path)
    log = logging.getLogger("tests.anticheat.empty.previous")

    resolve_allowlist(str(dcs), str(instance_home), fallback_path=fallback,
                      generator=lambda _p: ({"F-16C_50": [AIM120]}, {}), log=log)
    shared = general_cache_path(dcs)
    _bump_mtime(dcs / "CoreMods" / "aircraft" / "TestPlane" / "TestPlane.lua")
    clear_general_fingerprint_cache()

    with caplog.at_level(logging.WARNING, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home), fallback_path=fallback,
                                   generator=lambda _p: ({}, {}), log=log)

    assert result == {"F-16C_50": frozenset({AIM120})}
    assert read_cache(shared)["aircraft"] == {"F-16C_50": frozenset({AIM120})}
    assert "using previous general allowed-weapons cache" in caplog.text


def test_empty_general_cache_is_ignored_and_regenerated(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    shared = general_cache_path(dcs)
    write_cache_atomic(shared, compute_fingerprint(str(dcs)), {})
    calls: list[str] = []

    def generator(dcs_path):
        calls.append(str(dcs_path))
        return {"F-16C_50": [AIM120]}, {}

    log = logging.getLogger("tests.anticheat.empty.cache")
    with caplog.at_level(logging.WARNING, logger=log.name):
        result = resolve_allowlist(str(dcs), str(instance_home),
                                   fallback_path=_fallback(tmp_path),
                                   generator=generator, log=log)

    assert calls == [str(dcs)]
    assert result == {"F-16C_50": frozenset({AIM120})}
    assert read_cache(shared)["aircraft"] == {"F-16C_50": frozenset({AIM120})}
    assert "is empty; regenerating" in caplog.text


def test_empty_general_cache_is_treated_as_missing_without_generation(tmp_path):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    write_cache_atomic(general_cache_path(dcs), "old", {})

    result = resolve_allowlist(str(dcs), str(instance_home),
                               fallback_path=_fallback(tmp_path, {"A-10A": [MK82]}),
                               generate=False)

    assert result == {"A-10A": frozenset({MK82})}


def test_empty_merged_matrix_warns_once_per_server(tmp_path, caplog):
    dcs = _make_dcs_fixture(tmp_path)
    instance_home = tmp_path / "instance"
    fallback = _fallback(tmp_path)
    log = logging.getLogger("tests.anticheat.empty.merged")
    warned: set[str] = set()

    with caplog.at_level(logging.INFO, logger=log.name):
        first = resolve_allowlist(str(dcs), str(instance_home), fallback_path=fallback,
                                  generator=lambda _p: ({}, {}), label="Gotland",
                                  log=log, warned=warned)
        second = resolve_allowlist(str(dcs), str(instance_home), fallback_path=fallback,
                                   generate=False, label="Gotland", log=log, warned=warned)

    assert first == second == {}
    records = [record for record in caplog.records
               if "matrix for Gotland is empty; every weapon stays unknown" in
               record.getMessage()]
    assert [record.levelno for record in records] == [logging.WARNING, logging.INFO]
