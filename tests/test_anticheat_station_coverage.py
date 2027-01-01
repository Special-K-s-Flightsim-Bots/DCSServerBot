"""Runtime DCS unit-database station table (Su-33 S-25-O) and the coverage sweep."""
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
    aircraft_stations_path, build_allowlist, general_cache_path, general_fingerprint,
    load_aircraft_stations, read_cache, resolve_allowlist, station_map_digest,
    store_aircraft_stations,
)
from plugins.anticheat.listener import AnticheatEventListener

lupa = pytest.importorskip("lupa")

COMMANDS_PATH = (Path(__file__).resolve().parents[1]
                 / "plugins" / "anticheat" / "lua" / "commands.lua")

S25_O = "weapons.nurs.S-25-O"
C_25 = "weapons.nurs.C_25"
R27ER = "weapons.missiles.R_27ER"
R73 = "weapons.missiles.R_73"
S25O_CLSID = "{S_25_O}"
S25OFM_CLSID = "{A0648264-4BC0-4EE8-A543-D119F6BA4257}"
TWIN_S25O_CLSID = "{TWIN_S25_O}"
UNKNOWN_CLSID = "{UNKNOWN-STATION-CLSID}"
R27ER_CLSID = "{R27ER}"
R73_CLSID = "{R73}"

WEAPON_PACK = f"""
local s25o = {{ name = "S-25-O", wsTypeOfWeapon = {{4, 7, 3, 11}} }}
local c25 = {{ name = "C_25", wsTypeOfWeapon = {{4, 7, 3, 35}} }}
local r73 = {{ name = "R_73", wsTypeOfWeapon = {{4, 4, 7, 1}} }}
local r27 = {{ name = "R_27ER", wsTypeOfWeapon = {{4, 4, 7, 2}} }}
declare_weapon(s25o)
declare_weapon(c25)
declare_weapon(r73)
declare_weapon(r27)
declare_loadout({{ CLSID = "{S25O_CLSID}", attribute = s25o.wsTypeOfWeapon }})
declare_loadout({{ CLSID = "{S25OFM_CLSID}", attribute = c25.wsTypeOfWeapon }})
declare_loadout({{ CLSID = "{TWIN_S25O_CLSID}", attribute = s25o.wsTypeOfWeapon }})
declare_loadout({{ CLSID = "{R73_CLSID}", attribute = r73.wsTypeOfWeapon }})
declare_loadout({{ CLSID = "{R27ER_CLSID}", attribute = r27.wsTypeOfWeapon }})
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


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


def _aircraft_module(dcs: Path, module: str, name: str, clsids: list[str]) -> None:
    stations = ", ".join(f'{{ CLSID = "{clsid}" }}' for clsid in clsids)
    _write(dcs / "CoreMods" / "aircraft" / module / f"{module}.lua", f'''
local plane = {{ Name = "{name}", Pylons = {{ pylon(1, 0, 0, 0, 0, {{}}, {{ {stations} }}, 1) }} }}
add_aircraft(plane)
''')


def _su33_dcs(root: Path) -> Path:
    dcs = root / "dcs"
    _write(dcs / "Scripts" / "Database" / "wsTypes.lua", "")
    _write(dcs / "CoreMods" / "aircraft" / "AircraftWeaponPack" / "entry.lua", WEAPON_PACK)
    # The stock Su-33 rearm presets carry the S-25 OFM only; the S-25-O station exists in the
    # DCS unit database, not in the preset list.
    _stock_preset(dcs, "Su-33", [S25OFM_CLSID])
    return dcs


@pytest.fixture
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(al, "CACHE_ROOT", tmp_path / "cache")
    al.clear_general_fingerprint_cache()
    yield tmp_path / "cache"
    al.clear_general_fingerprint_cache()


# --------------------------------------------------------------- generator station source

def test_su_33_gets_s_25_o_from_the_runtime_station_table(tmp_path):
    dcs = _su33_dcs(tmp_path)
    without = build_allowlist(str(dcs))[0]
    assert C_25 in without["Su-33"]
    assert S25_O not in without["Su-33"]

    allowlist, report = build_allowlist(
        str(dcs), station_map={"Su-33": [S25OFM_CLSID, S25O_CLSID]})
    assert S25_O in allowlist["Su-33"]
    assert C_25 in allowlist["Su-33"]
    assert report["station_aircraft"] == 1
    assert report["station_clsids"] == 2
    assert report["coverage"]["gap_count"] == 0
    assert report["skipped"] == []
    assert report["unresolved_clsids"] == 0


def test_station_clsids_resolve_through_the_runtime_map(tmp_path):
    dcs = _su33_dcs(tmp_path)
    allowlist, report = build_allowlist(
        str(dcs), station_map={"Su-33": [S25OFM_CLSID, UNKNOWN_CLSID]},
        runtime_map={UNKNOWN_CLSID: S25_O})
    assert S25_O in allowlist["Su-33"]
    assert UNKNOWN_CLSID in report["runtime_resolved_clsids"]
    assert report["coverage"]["unknown_count"] == 0


def test_unresolved_station_clsids_are_reported_as_unknown_not_gaps(tmp_path):
    dcs = _su33_dcs(tmp_path)
    _allowlist, report = build_allowlist(
        str(dcs), station_map={"Su-33": [S25OFM_CLSID, UNKNOWN_CLSID]})
    assert UNKNOWN_CLSID in report["unresolved"]
    coverage = report["coverage"]
    assert coverage["gap_count"] == 0
    assert coverage["unknown_count"] == 1
    assert coverage["unknown_examples"][0]["aircraft"] == "Su-33"
    assert coverage["unknown_examples"][0]["clsid"] == UNKNOWN_CLSID
    assert coverage["unknown_examples"][0]["source"] == al.STATION_SOURCE


def test_known_non_weapon_station_clsids_are_not_unknown(tmp_path):
    dcs = _su33_dcs(tmp_path)
    _allowlist, report = build_allowlist(
        str(dcs), station_map={"Su-33": [S25OFM_CLSID, UNKNOWN_CLSID]},
        non_weapon_clsids={UNKNOWN_CLSID})
    assert report["coverage"]["unknown_count"] == 0
    assert report["coverage"]["gap_count"] == 0


def test_station_table_adds_an_aircraft_type_with_no_module_or_preset(tmp_path):
    dcs = _su33_dcs(tmp_path)
    allowlist, report = build_allowlist(
        str(dcs), station_map={"Su-33": [S25OFM_CLSID], "Su-33K": [TWIN_S25O_CLSID]})
    assert S25_O in allowlist["Su-33K"]
    assert report["station_aircraft"] == 2


# --------------------------------------------------------------- sweep

def test_sweep_reports_a_declared_pair_missing_from_the_matrix():
    resolver = {
        R73_CLSID: R73,
        R27ER_CLSID: R27ER,
    }.get
    coverage = al._coverage_report(
        {"Test_Plane": {R73_CLSID: "CoreMods/aircraft/TestPlane/TestPlane.lua",
                        R27ER_CLSID: "UnitPayloads/Test_Plane.lua"}},
        {"Test_Plane": [R73]},
        resolver, set(), set())
    assert coverage["gap_count"] == 1
    gap = coverage["gap_examples"][0]
    assert gap["aircraft"] == "Test_Plane"
    assert gap["weapon"] == R27ER
    assert gap["clsid"] == R27ER_CLSID
    assert gap["reason"] == "weapon missing for aircraft"
    assert gap["source"] == "UnitPayloads/Test_Plane.lua"


def test_sweep_reports_a_declared_aircraft_missing_from_the_matrix():
    resolver = {R73_CLSID: R73}.get
    coverage = al._coverage_report(
        {"Test_Plane": {R73_CLSID: "CoreMods/aircraft/TestPlane/TestPlane.lua"}},
        {"Other_Plane": [R73]}, resolver, set(), set())
    assert coverage["gap_count"] == 1
    assert coverage["gap_examples"][0]["reason"] == "aircraft missing from matrix"
    # a deliberately dropped aircraft is counted separately, never as a gap
    dropped = al._coverage_report(
        {"Test_Plane": {R73_CLSID: "UnitPayloads/Test_Plane.lua"}},
        {"Other_Plane": [R73]}, resolver, set(), {"Test_Plane"})
    assert dropped["gap_count"] == 0
    assert dropped["dropped_aircraft_references"] == 1


def test_sweep_reports_no_gaps_when_every_source_is_merged(tmp_path):
    dcs = _su33_dcs(tmp_path)
    _allowlist, report = build_allowlist(
        str(dcs), station_map={"Su-33": [S25OFM_CLSID, S25O_CLSID]})
    coverage = report["coverage"]
    assert coverage["gap_count"] == 0
    assert coverage["declared_references"] == 2
    assert coverage["resolved_references"] == 2


def test_sweep_counts_declared_preset_references_of_a_dropped_alias(tmp_path):
    dcs = tmp_path / "dcs"
    _write(dcs / "Scripts" / "Database" / "wsTypes.lua", "")
    _write(dcs / "CoreMods" / "aircraft" / "AircraftWeaponPack" / "entry.lua", WEAPON_PACK)
    _aircraft_module(dcs, "TestPlane", "Test_Plane", [R73_CLSID])
    _stock_preset(dcs, "Test_Plane display", [R73_CLSID, R73_CLSID])
    _allowlist, report = build_allowlist(str(dcs))
    assert report["preset_dropped_aircraft"] == ["Test_Plane display"]
    coverage = report["coverage"]
    assert coverage["gap_count"] == 0
    assert coverage["dropped_aircraft_references"] >= 1


# --------------------------------------------------------------- station cache

def test_station_map_cache_is_keyed_by_fingerprint(tmp_path):
    path = tmp_path / "dcs_aircraft_stations.json"
    assert store_aircraft_stations("fp-old", {"Su-33": [S25O_CLSID]}, path=path) == 1
    assert store_aircraft_stations("fp-old", {"Su-33": [S25O_CLSID]}, path=path) == 0
    assert load_aircraft_stations("fp-old", path=path) == {"Su-33": [S25O_CLSID]}
    assert load_aircraft_stations("fp-new", path=path) == {}
    assert store_aircraft_stations("fp-new", {"Su-33": [S25OFM_CLSID]}, path=path) == 1
    assert load_aircraft_stations("fp-old", path=path) == {"Su-33": [S25O_CLSID]}
    assert store_aircraft_stations("fp-old", {"Su-33": [S25O_CLSID, S25OFM_CLSID]},
                                   path=path) == 1


def test_station_map_digest_tracks_aircraft_and_clsids():
    assert station_map_digest({}) == ""
    assert station_map_digest({"Su-33": [S25O_CLSID]}) == \
        station_map_digest({"Su-33": [S25O_CLSID, S25O_CLSID]})
    assert station_map_digest({"Su-33": [S25O_CLSID]}) != \
        station_map_digest({"Su-33": [S25OFM_CLSID]})


def test_a_new_station_map_regenerates_the_general_cache_once(
        tmp_path, isolated_cache, caplog):
    dcs = _su33_dcs(tmp_path)
    instance_home = tmp_path / "instance"
    fallback = tmp_path / "fallback.json"
    fallback.write_text("{}", encoding="utf-8")
    log = logging.getLogger("tests.anticheat.stations.regenerate")
    first = resolve_allowlist(str(dcs), str(instance_home),
                              fallback_path=fallback, label="Gotland", log=log)
    assert S25_O not in first["Su-33"]
    fingerprint = general_fingerprint(str(dcs))
    assert store_aircraft_stations(fingerprint, {"Su-33": [S25OFM_CLSID, S25O_CLSID]}) == 1
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=log.name):
        second = resolve_allowlist(str(dcs), str(instance_home),
                                   fallback_path=fallback, label="Gotland", log=log)
    assert S25_O in second["Su-33"]
    assert "runtime station table for Gotland" in caplog.text
    cached = read_cache(general_cache_path(str(dcs)))
    assert cached["station_map_digest"] == station_map_digest(
        {"Su-33": [S25OFM_CLSID, S25O_CLSID]})
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=log.name):
        third = resolve_allowlist(str(dcs), str(instance_home),
                                  fallback_path=fallback, label="Gotland", log=log)
    assert third == second
    assert "general cache hit" in caplog.text


# --------------------------------------------------------------- Lua hook command

HOOK_PRELUDE = """
dcsbot = {}
__messages = {}
__infos = {}
log = {
    DEBUG = 1,
    INFO = 2,
    write = function(tag, level, msg) table.insert(__infos, msg) end
}
net = { lua2json = function(t) return 'JSON' end, dostring_in = function() end }
__utils = {
    sendBotTable = function(msg) table.insert(__messages, msg) end,
    basicSerialize = function(s) return string.format('%q', tostring(s)) end
}
function require(name) return __utils end
"""


def _station_runtime(db_lua: str | None):
    runtime = lupa.LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(HOOK_PRELUDE)
    if db_lua:
        runtime.execute(db_lua)
    runtime.execute(COMMANDS_PATH.read_text(encoding="utf-8"))
    return runtime


def _messages(runtime) -> list:
    raw = runtime.eval("__messages")
    return list(raw.values()) if raw is not None else []


def _lua_array(table) -> list:
    return [table[index] for index in range(1, len(table) + 1)]


STATION_DB = f"""
db = {{
  Units = {{
    Planes = {{
      Plane = {{
        [1] = {{
          type = "Su-33",
          Pylons = {{
            {{ Launchers = {{ {{ CLSID = "{S25O_CLSID}" }}, {{ CLSID = "{S25OFM_CLSID}" }} }} }},
            {{ Launchers = {{ {{ CLSID = "{TWIN_S25O_CLSID}" }} }} }},
          }},
        }},
        [2] = {{
          type = "NoStations",
          Pylons = {{}},
        }},
      }},
    }},
  }},
}}
"""


def test_lua_reads_station_clsids_from_the_unit_database():
    runtime = _station_runtime(STATION_DB)
    runtime.execute("dcsbot.acReadStations({ batch_id = '1:0' })")
    messages = _messages(runtime)
    assert len(messages) == 1
    message = messages[0]
    assert message["command"] == "acAircraftStations"
    assert message["probe_env"] == "hook"
    assert message["chunk_count"] == 1
    assert message["total_aircraft"] == 1
    assert message["batch_id"] == "1:0"
    assert _lua_array(message["aircraft"]["Su-33"]) == sorted(
        [S25OFM_CLSID, S25O_CLSID, TWIN_S25O_CLSID])


def test_lua_chunks_the_station_table():
    def clsids(prefix: str, count: int) -> str:
        return ", ".join(f'{{ CLSID = "{prefix}-{index:04d}" }}' for index in range(count))

    db_lua = f"""
db = {{
  Units = {{
    Planes = {{
      Plane = {{
        [1] = {{
          type = "Big_One",
          Pylons = {{ {{ Launchers = {{ {clsids("A", 400)} }} }} }},
        }},
        [2] = {{
          type = "Big_Two",
          Pylons = {{ {{ Launchers = {{ {clsids("B", 400)} }} }} }},
        }},
      }},
    }},
  }},
}}
"""
    runtime = _station_runtime(db_lua)
    runtime.execute("dcsbot.acReadStations({})")
    messages = _messages(runtime)
    assert len(messages) == 2
    assert [message["chunk_index"] for message in messages] == [0, 1]
    assert all(message["chunk_count"] == 2 for message in messages)
    assert all(message["total_aircraft"] == 2 for message in messages)
    assert len(_lua_array(messages[0]["aircraft"]["Big_One"])) == 400
    assert len(_lua_array(messages[1]["aircraft"]["Big_Two"])) == 400


def test_lua_reports_unavailable_when_the_unit_database_is_missing():
    runtime = _station_runtime(None)
    runtime.execute("dcsbot.acReadStations({ batch_id = '2:0' })")
    messages = _messages(runtime)
    assert len(messages) == 1
    message = messages[0]
    assert message["command"] == "acAircraftStations"
    assert message["chunk_count"] == 0
    assert message["total_aircraft"] == 0
    assert message["batch_id"] == "2:0"
    assert message["error"]


def test_lua_station_map_is_cached_for_the_hook_session():
    runtime = _station_runtime(STATION_DB)
    runtime.execute("dcsbot.acReadStations({})")
    runtime.execute("dcsbot.acReadStations({})")
    messages = _messages(runtime)
    assert len(messages) == 2
    assert _lua_array(messages[1]["aircraft"]["Su-33"]) == _lua_array(
        messages[0]["aircraft"]["Su-33"])


# --------------------------------------------------------------- listener round

def _make_listener(config: dict) -> AnticheatEventListener:
    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = logging.getLogger("tests.anticheat.stations.round")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(
        get_config=lambda server=None, **kwargs: config)
    return listener


def _server(dcs: Path, name: str = "Gotland"):
    node = types.SimpleNamespace(name="node1", locals={"DCS": {"installation": str(dcs)}})
    instance = types.SimpleNamespace(name=name, home=str(dcs.parent / "instance"))
    return types.SimpleNamespace(
        name=name, node=node, instance=instance, current_mission=None,
        settings={"advanced": {}})


def _feed(listener, server, payload: dict) -> None:
    asyncio.run(AnticheatEventListener.acAircraftStations.callback(listener, server, payload))


def test_station_dump_is_requested_once_and_not_when_cached(tmp_path, isolated_cache):
    dcs = _su33_dcs(tmp_path)
    listener = _make_listener({"enabled": True})
    server = _server(dcs)
    sent: list[dict] = []

    async def send_to_dcs(message):
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    asyncio.run(listener._request_station_dump(server))
    assert [message["command"] for message in sent] == ["acReadStations"]
    # a pending round suppresses a second request
    asyncio.run(listener._request_station_dump(server))
    assert len(sent) == 1
    listener._cancel_station_timer(listener._station_rounds().pop(server.name))
    fingerprint = general_fingerprint(str(dcs))
    store_aircraft_stations(fingerprint, {"Su-33": [S25O_CLSID]})
    asyncio.run(listener._request_station_dump(server))
    assert len(sent) == 1


def test_station_chunks_reassemble_store_and_regenerate_once(tmp_path, isolated_cache):
    dcs = _su33_dcs(tmp_path)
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
    asyncio.run(listener._request_station_dump(server))
    round_id = sent[0]["round_id"]
    _feed(listener, server, {"chunk_index": 1, "chunk_count": 2, "total_aircraft": 2,
                             "round_id": round_id,
                             "aircraft": {"Su-27": [R27ER_CLSID]}})
    assert scheduled == []
    _feed(listener, server, {"chunk_index": 0, "chunk_count": 2, "total_aircraft": 2,
                             "round_id": round_id,
                             "aircraft": {"Su-33": [S25O_CLSID]}})
    assert scheduled == ["Gotland"]
    fingerprint = general_fingerprint(str(dcs))
    assert load_aircraft_stations(fingerprint) == {
        "Su-33": [S25O_CLSID], "Su-27": [R27ER_CLSID]}
    # a repeated identical dump changes nothing and schedules nothing new
    listener._station_rounds()[server.name] = listener_module.StationRound(round_id="x")
    _feed(listener, server, {"chunk_index": 0, "chunk_count": 1, "total_aircraft": 2,
                             "round_id": "x",
                             "aircraft": {"Su-33": [S25O_CLSID], "Su-27": [R27ER_CLSID]}})
    assert scheduled == ["Gotland"]


def test_unavailable_station_database_warns_once_and_stores_nothing(
        tmp_path, isolated_cache, caplog):
    dcs = _su33_dcs(tmp_path)
    listener = _make_listener({"enabled": True})
    server = _server(dcs)
    sent: list[dict] = []

    async def send_to_dcs(message):
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    state = types.SimpleNamespace(allowed_weapons_warned=set())
    listener.states[server.name] = state
    asyncio.run(listener._request_station_dump(server))
    with caplog.at_level(logging.WARNING, logger=listener.log.name):
        _feed(listener, server, {"chunk_index": 0, "chunk_count": 0,
                                 "error": "unit database unavailable"})
        assert server.name not in listener._station_rounds()
        asyncio.run(listener._request_station_dump(server))
        with caplog.at_level(logging.DEBUG, logger=listener.log.name):
            _feed(listener, server, {"chunk_count": 0, "error": "unit database unavailable"})
    warnings = [record for record in caplog.records
                if record.levelno == logging.WARNING
                and "unit database unavailable" in record.getMessage()]
    assert len(warnings) == 1
    assert load_aircraft_stations(general_fingerprint(str(dcs))) == {}


def test_station_round_times_out_without_complete_chunks(
        tmp_path, isolated_cache, monkeypatch, caplog):
    dcs = _su33_dcs(tmp_path)
    listener = _make_listener({"enabled": True})
    server = _server(dcs)
    sent: list[dict] = []

    async def send_to_dcs(message):
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    monkeypatch.setattr(listener_module, "STATION_ROUND_TIMEOUT_S", 0.01)

    async def run():
        await listener._request_station_dump(server)
        await AnticheatEventListener.acAircraftStations.callback(listener, server, {
            "chunk_index": 0, "chunk_count": 2, "total_aircraft": 2,
            "round_id": sent[0]["round_id"], "aircraft": {"Su-33": [S25O_CLSID]}})
        assert server.name in listener._station_rounds()
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert server.name not in listener._station_rounds()
    assert load_aircraft_stations(general_fingerprint(str(dcs))) == {}
    assert "timed out with 1 of 2 chunk(s) received" in caplog.text
