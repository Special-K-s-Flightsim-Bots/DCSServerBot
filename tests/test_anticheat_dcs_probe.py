"""DCS warehouse/loadout diagnostic probe: hook command Lua probe and bot-side dump writer.

The probe runs once per mission inside the DCS hook command environment (``lua/commands.lua``),
the same environment the mission plugin's ``getWarehouseResources`` uses, and ships an
``acDcsWeapons`` message; the listener writes the weapons map to the anticheat cache.
"""
from __future__ import annotations

import asyncio
import json
import logging
import types

from pathlib import Path

import pytest

from plugins.anticheat import listener as listener_module
from plugins.anticheat.listener import (
    AnticheatEventListener, dcs_string_list, dcs_weapon_map, write_dcs_weapons,
)

lupa = pytest.importorskip("lupa")

COMMANDS_PATH = (Path(__file__).resolve().parents[1]
                 / "plugins" / "anticheat" / "lua" / "commands.lua")
MISSION_PATH = (Path(__file__).resolve().parents[1]
                / "plugins" / "anticheat" / "lua" / "mission.lua")

CLSID_GBU10 = "{51F9AAE5-964F-4D21-83FB-502E3BFE5F8A}"
CLSID_R77 = "{B4C01D60-A8A3-4237-BD72-CA7655BC0FE9}"

# Hook command environment: DCS's ME database API sits directly on the globals; no `base` global.
HOOK_PRELUDE = """
dcsbot = {}
__messages = {}
__infos = {}
__dostring = {}
__base_calls = {}
__mission = 'mission-a'

log = {
    DEBUG = 1,
    INFO = 2,
    write = function(tag, level, msg) table.insert(__infos, msg) end
}

net = {
    lua2json = function(t) return 'JSON' end,
    dostring_in = function(where, code)
        table.insert(__dostring, { where = where, code = code })
    end
}

Sim = {
    getMissionName = function() return __mission end
}

__utils = {
    sendBotTable = function(msg, channel)
        table.insert(__messages, msg)
    end,
    basicSerialize = function(s) return string.format('%q', tostring(s)) end
}

function require(name) return __utils end

Objects = {
    [1] = { type = 'FA-18C_hornet', DisplayName = 'F/A-18C Hornet' },
    [2] = { type = 'Su-27', DisplayName = 'Su-27' }
}
function get_all_available_resource_for_warehouse()
    table.insert(__base_calls, 'warehouse')
    return {
        weaponsList = {
            { wsType = 175872, wsTypeStr = 'weapons.bombs.GBU_10' },
            { wsType = 12345, wsTypeStr = 'weapons.missiles.R_77' }
        },
        aircraft_combined = {
            [1] = { wsType = 1, DisplayName = 'F/A-18C Hornet' },
            [2] = { wsType = 2, DisplayName = 'Su-27' }
        }
    }
end
function get_weapon_display_name_by_clsid(clsid)
    table.insert(__base_calls, 'display:' .. clsid)
    return 'GBU-10'
end
function get_weapon_and_count_from_launcher(clsid)
    table.insert(__base_calls, 'launcher:' .. clsid)
    return { name = 'R-77', count = 2 }
end
function get_weapon_display_name_by_wstype(wsType)
    table.insert(__base_calls, 'wstype:' .. tostring(wsType))
    return 'by-wstype'
end
function get_weapon_crash(clsid)
    error('weapon probe boom')
end
function get_aircraft_loadout_station(clsid)
    table.insert(__base_calls, 'station:' .. clsid)
    return 'ok'
end
function unrelated_function(clsid)
    error('unrelated function must not be called')
end
"""

# A build exposing a `base` table with an enumerable metatable.__index.
FAKE_BASE = """
base = {
    Objects = {
        [1] = { type = 'FA-18C_hornet', DisplayName = 'F/A-18C Hornet' },
        [2] = { type = 'Su-27', DisplayName = 'Su-27' }
    },
    get_all_available_resource_for_warehouse = function()
        table.insert(__base_calls, 'warehouse')
        return {
            weaponsList = {
                { wsType = 175872, wsTypeStr = 'weapons.bombs.GBU_10' },
                { wsType = 12345, wsTypeStr = 'weapons.missiles.R_77' }
            },
            aircraft_combined = {
                [1] = { wsType = 1, DisplayName = 'F/A-18C Hornet' },
                [2] = { wsType = 2, DisplayName = 'Su-27' }
            }
        }
    end,
    get_weapon_display_name_by_clsid = function(clsid)
        table.insert(__base_calls, 'display:' .. clsid)
        return 'GBU-10'
    end,
    get_weapon_and_count_from_launcher = function(clsid)
        table.insert(__base_calls, 'launcher:' .. clsid)
        return { name = 'R-77', count = 2 }
    end,
    get_weapon_display_name_by_wstype = function(wsType)
        table.insert(__base_calls, 'wstype:' .. tostring(wsType))
        return 'by-wstype'
    end,
    get_weapon_crash = function(clsid)
        error('weapon probe boom')
    end,
    unrelated_function = function(clsid)
        error('unrelated function must not be called')
    end
}
setmetatable(base, { __index = {
    get_other_weapon_info = function(clsid)
        table.insert(__base_calls, 'other:' .. clsid)
        return 'ok'
    end
} })
"""


def new_runtime(extra_prelude: str = ""):
    runtime = lupa.LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(HOOK_PRELUDE)
    if extra_prelude:
        runtime.execute(extra_prelude)
    runtime.execute(COMMANDS_PATH.read_text(encoding="utf-8"))
    return runtime


def lua_list(table) -> list:
    return list(table.values()) if table is not None else []


def probe_messages(runtime) -> list:
    return [msg for msg in lua_list(runtime.eval("__messages"))
            if msg["command"] == "acDcsWeapons"]


def start(runtime, mission: str | None = None):
    if mission is not None:
        runtime.globals().__mission = mission
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1 })")


def test_probe_ships_warehouse_weapons_and_counts():
    runtime = new_runtime()
    start(runtime)
    msgs = probe_messages(runtime)
    assert len(msgs) == 1
    message = msgs[0]
    assert message["probe_env"] == "hook"
    assert message["weapon_count"] == 2
    assert message["aircraft_count"] == 2
    assert message["aircraft_with_type"] == 2
    weapons = message["weapons"]
    assert weapons["175872"] == "weapons.bombs.GBU_10"
    assert weapons["12345"] == "weapons.missiles.R_77"
    samples = lua_list(message["samples"])
    assert "175872=weapons.bombs.GBU_10" in samples
    assert "12345=weapons.missiles.R_77" in samples
    aircraft_samples = lua_list(message["aircraft_samples"])
    assert "FA-18C_hornet=F/A-18C Hornet" in aircraft_samples


def test_probe_logs_base_keys_metatable_and_summary_at_info():
    runtime = new_runtime(FAKE_BASE)
    start(runtime)
    infos = lua_list(runtime.eval("__infos"))
    assert any("probe base keys" in line and "get_all_available_resource_for_warehouse:function" in line
               for line in infos)
    assert any("get_other_weapon_info:function" in line for line in infos)
    assert any("probe base __index: table" in line for line in infos)
    assert any("probe warehouse: 2 weapons, 2 aircraft, 2 aircraft with type" in line
               for line in infos)
    message = probe_messages(runtime)[0]
    base_keys = lua_list(message["base_keys"])
    assert "get_all_available_resource_for_warehouse:function" in base_keys
    assert "get_other_weapon_info:function" in base_keys
    assert "dcsbot:table" not in base_keys
    assert message["base_index"] == "table"


def test_probe_scans_the_global_env_when_base_is_nil():
    runtime = new_runtime()
    assert runtime.eval("rawget(_G, 'base') == nil") is True
    start(runtime)
    message = probe_messages(runtime)[0]
    base_keys = lua_list(message["base_keys"])
    assert "get_all_available_resource_for_warehouse:function" in base_keys
    assert "get_weapon_display_name_by_clsid:function" in base_keys
    assert message["base_index"] == "none"
    assert message["weapon_count"] == 2
    assert message["aircraft_count"] == 2
    assert message["aircraft_with_type"] == 2
    lines = lua_list(message["clsid_probe"])
    assert len(lines) == 4
    assert any(line.startswith(f"get_weapon_display_name_by_clsid({CLSID_GBU10})=") for line in lines)
    infos = lua_list(runtime.eval("__infos"))
    assert any("probe base keys" in line and "get_all_available_resource_for_warehouse:function" in line
               for line in infos)
    assert not any("base table unavailable" in line for line in infos)


def test_probe_calls_both_clsid_functions_for_both_clsids_and_logs_results():
    runtime = new_runtime()
    start(runtime)
    lines = lua_list(probe_messages(runtime)[0]["clsid_probe"])
    assert len(lines) == 4
    assert any(line.startswith(f"get_weapon_display_name_by_clsid({CLSID_GBU10})=") for line in lines)
    assert any(line.startswith(f"get_weapon_display_name_by_clsid({CLSID_R77})=") for line in lines)
    assert any(line.startswith(f"get_weapon_and_count_from_launcher({CLSID_GBU10})=") for line in lines)
    assert any(line.startswith(f"get_weapon_and_count_from_launcher({CLSID_R77})=") for line in lines)
    infos = lua_list(runtime.eval("__infos"))
    assert sum(1 for line in infos if "probe clsid:" in line) == 4


def test_probe_tries_weapon_launcher_loadout_functions_and_guards_errors():
    runtime = new_runtime()
    start(runtime)
    lines = lua_list(probe_messages(runtime)[0]["weapon_probe"])
    assert any(line.startswith("get_weapon_display_name_by_wstype(") for line in lines)
    assert any(line.startswith("get_aircraft_loadout_station(") for line in lines)
    crash = [line for line in lines if line.startswith("get_weapon_crash(")]
    assert len(crash) == 2
    assert all("error" in line and "weapon probe boom" in line for line in crash)
    calls = lua_list(runtime.eval("__base_calls"))
    assert not any("unrelated" in call for call in calls)


def test_probe_tries_metatable_index_functions():
    runtime = new_runtime(FAKE_BASE)
    start(runtime)
    lines = lua_list(probe_messages(runtime)[0]["weapon_probe"])
    assert any(line.startswith("get_other_weapon_info(") for line in lines)


def test_probe_missing_clsid_functions_are_reported_without_error():
    runtime = new_runtime("""
get_weapon_display_name_by_clsid = nil
get_weapon_and_count_from_launcher = nil
""")
    start(runtime)
    lines = lua_list(probe_messages(runtime)[0]["clsid_probe"])
    assert len(lines) == 4
    assert all(line.endswith(": missing") for line in lines)


def test_probe_runs_once_per_mission_start():
    runtime = new_runtime()
    start(runtime)
    start(runtime)
    start(runtime)
    assert len(probe_messages(runtime)) == 1
    calls = lua_list(runtime.eval("__base_calls"))
    assert calls.count("warehouse") == 1


def test_probe_runs_again_for_a_new_mission():
    runtime = new_runtime()
    start(runtime, "mission-a")
    start(runtime, "mission-a")
    assert len(probe_messages(runtime)) == 1
    start(runtime, "mission-b")
    assert len(probe_messages(runtime)) == 2
    calls = lua_list(runtime.eval("__base_calls"))
    assert calls.count("warehouse") == 2


def test_probe_failure_never_breaks_start_sampling():
    runtime = new_runtime("""
function get_all_available_resource_for_warehouse()
    error('warehouse boom')
end
""")
    start(runtime)
    message = probe_messages(runtime)[0]
    assert message["weapons"] is None
    assert message["weapon_count"] is None
    infos = lua_list(runtime.eval("__infos"))
    assert any("probe warehouse: warehouse call failed:" in line and "warehouse boom" in line
               for line in infos)
    # startSampling still forwards into the mission scripting environment
    assert len(lua_list(runtime.eval("__dostring"))) == 1


def test_probe_crash_is_contained_and_sampling_still_starts():
    runtime = new_runtime("""
__utils.sendBotTable = function() error('socket down') end
""")
    start(runtime)
    infos = lua_list(runtime.eval("__infos"))
    assert any("probe: send failed:" in line and "socket down" in line for line in infos)
    assert len(lua_list(runtime.eval("__dostring"))) == 1


def test_start_sampling_still_forwards_to_mission_after_probe():
    runtime = new_runtime()
    start(runtime)
    calls = lua_list(runtime.eval("__dostring"))
    assert len(calls) == 1
    assert calls[0]["where"] == "mission"
    assert "dcsbot.startSampling" in calls[0]["code"]


def test_mission_sampler_no_longer_carries_the_dcs_probe():
    source = MISSION_PATH.read_text(encoding="utf-8")
    assert "get_all_available_resource_for_warehouse" not in source
    assert "acDcsWeapons" not in source
    assert "run_dcs_probe" not in source


# ------------------------------------------------------------------ bot-side writer and handler

@pytest.fixture
def wiring(monkeypatch):
    async def alert(**kwargs):
        return True

    from core.services.registry import ServiceRegistry
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_: types.SimpleNamespace(alert=alert))


def _make_listener(config: dict) -> AnticheatEventListener:
    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = logging.getLogger("tests.anticheat.dcs_probe")
    listener.apool = None
    listener.plugin = types.SimpleNamespace(
        get_config=lambda server=None, **kwargs: config)
    return listener


def _server(name: str = "Gotland") -> types.SimpleNamespace:
    return types.SimpleNamespace(name=name, current_mission=None, settings={"advanced": {}})


def _payload() -> dict:
    return {
        "command": "acDcsWeapons",
        "probe_env": "hook",
        "weapon_count": 2,
        "aircraft_count": 2,
        "aircraft_with_type": 2,
        "samples": ["175872=weapons.bombs.GBU_10"],
        "aircraft_samples": ["FA-18C_hornet=F/A-18C Hornet"],
        "base_index": "none",
        "base_keys": ["get_all_available_resource_for_warehouse:function"],
        "clsid_probe": [f'get_weapon_display_name_by_clsid({CLSID_GBU10})="GBU-10"'],
        "weapon_probe": ['get_weapon_display_name_by_wstype(...)="by-wstype"'],
        "weapons": {"175872": "weapons.bombs.GBU_10", "12345": "weapons.missiles.R_77"},
    }


def test_dcs_weapon_map_and_string_list_drop_malformed_entries():
    assert dcs_weapon_map({"1": " weapons.bombs.GBU_10 ", "2": "", "3": 7, None: "x"}) == {
        "1": "weapons.bombs.GBU_10"}
    assert dcs_weapon_map("garbage") == {}
    assert dcs_string_list(["a", 1, True, None, {"x": 1}, "b"]) == ["a", "1", "b"]
    assert dcs_string_list(None) == []


def test_write_dcs_weapons_writes_the_json_atomically(tmp_path):
    target = tmp_path / "nested" / "dcs_weapons.json"
    path = write_dcs_weapons({"weapons": {"1": "weapons.bombs.GBU_10"}}, target)
    assert path == target
    stored = json.loads(target.read_text(encoding="utf-8"))
    assert stored == {"weapons": {"1": "weapons.bombs.GBU_10"}}
    assert list(target.parent.glob("*.tmp")) == []


def test_ac_dcs_weapons_handler_writes_the_cache_file(wiring, monkeypatch, tmp_path, caplog):
    target = tmp_path / "dcs_weapons.json"
    monkeypatch.setattr(listener_module, "DCS_WEAPONS_PATH", target)
    listener = _make_listener({"enabled": True})
    server = _server()
    with caplog.at_level(logging.INFO, logger="tests.anticheat.dcs_probe"):
        asyncio.run(AnticheatEventListener.acDcsWeapons.callback(listener, server, _payload()))
    assert target.exists()
    stored = json.loads(target.read_text(encoding="utf-8"))
    assert stored["server"] == "Gotland"
    assert stored["probe_env"] == "hook"
    assert stored["weapon_count"] == 2
    assert stored["weapons"] == {"175872": "weapons.bombs.GBU_10",
                                 "12345": "weapons.missiles.R_77"}
    assert stored["clsid_probe"] == _payload()["clsid_probe"]
    assert stored["base_index"] == "none"
    assert "env_payloads" not in stored
    assert any("Anticheat probe DCS weapons on Gotland: 2 weapons, 2 aircraft (2 with type)"
               in record.getMessage() for record in caplog.records)


def test_ac_dcs_weapons_handler_is_skipped_when_disabled(wiring, monkeypatch, tmp_path):
    target = tmp_path / "dcs_weapons.json"
    monkeypatch.setattr(listener_module, "DCS_WEAPONS_PATH", target)
    listener = _make_listener({"enabled": False})
    asyncio.run(AnticheatEventListener.acDcsWeapons.callback(listener, _server(), _payload()))
    assert not target.exists()


def test_ac_dcs_weapons_handler_logs_a_warning_on_write_failure(wiring, monkeypatch, caplog):
    def fail(payload, path=None):
        raise OSError("disk full")

    monkeypatch.setattr(listener_module, "write_dcs_weapons", fail)
    listener = _make_listener({"enabled": True})
    with caplog.at_level(logging.WARNING, logger="tests.anticheat.dcs_probe"):
        asyncio.run(AnticheatEventListener.acDcsWeapons.callback(listener, _server(), _payload()))
    assert any("could not write" in record.getMessage() and "disk full" in record.getMessage()
               for record in caplog.records)
