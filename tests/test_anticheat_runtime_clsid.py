"""Runtime CLSID resolution: DCS launcher wsType probe, wsTypes mapping and cache merge."""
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
    batch_runtime_clsids, build_allowlist, general_cache_path, general_fingerprint,
    installation_key, load_runtime_weapons, merge_runtime_weapons, read_cache,
    resolve_allowlist, resolve_ws_types, runtime_weapons_path, ws_tuple_type_name,
    write_cache_atomic,
)
from plugins.anticheat.listener import AnticheatEventListener

lupa = pytest.importorskip("lupa")

COMMANDS_PATH = (Path(__file__).resolve().parents[1]
                 / "plugins" / "anticheat" / "lua" / "commands.lua")

CLSID_GBU10 = "{51F9AAE5-964F-4D21-83FB-502E3BFE5F8A}"
CLSID_R77 = "{B4C01D60-A8A3-4237-BD72-CA7655BC0FE9}"
CLSID_NOPE = "{NOPE-0000-0000-0000-000000000000}"
CLSID_ERROR = "{ERROR-0000-0000-0000-000000000000}"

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


def _section_map() -> dict[tuple[int, int], str]:
    return {(4, 19): "P_77", (5, 36): "GBU_10"}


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


# --------------------------------------------------------------- wsType mapping


def test_probe_ws_types_map_to_gbu10_and_r77():
    section_map = _section_map()
    assert ws_tuple_type_name([4, 5, 36, 36], section_map) == "weapons.bombs.GBU_10"
    assert ws_tuple_type_name([4, 4, 7, 19], section_map) == "weapons.missiles.P_77"
    # numeric-keyed table shape from a Lua wsType table
    assert ws_tuple_type_name({"1": 4, "2": 5, "3": 36, "4": 36}, section_map) \
        == "weapons.bombs.GBU_10"
    assert ws_tuple_type_name({1: 4, 2: 4, 3: 7, 4: 19}, section_map) \
        == "weapons.missiles.P_77"


def test_ws_type_mapping_drops_malformed_and_unknown_values():
    section_map = _section_map()
    assert ws_tuple_type_name([4, 5, 36], section_map) is None
    assert ws_tuple_type_name({"1": 4, "2": 5, "3": 36}, section_map) is None
    assert ws_tuple_type_name([4, 5, 99, 99], section_map) is None
    assert ws_tuple_type_name([3, 5, 36, 36], section_map) is None
    assert ws_tuple_type_name("garbage", section_map) is None


def test_resolve_ws_types_maps_the_payload_clsid_map(tmp_path):
    dcs = _make_dcs(tmp_path)
    mapping = resolve_ws_types(str(dcs), {
        CLSID_GBU10: GBU10_TUPLE,
        CLSID_R77: R77_TUPLE,
        CLSID_NOPE: [4, 5, 99, 99],
        "": GBU10_TUPLE,
    })
    assert mapping == {
        CLSID_GBU10: "weapons.bombs.GBU_10",
        CLSID_R77: "weapons.missiles.P_77",
    }
    assert resolve_ws_types(str(dcs), "garbage") == {}


# --------------------------------------------------------------- Lua command


HOOK_PRELUDE = """
dcsbot = {}
__messages = {}
__infos = {}
__launcher_calls = {}
__mission = 'mission-a'

log = {
    DEBUG = 1,
    INFO = 2,
    write = function(tag, level, msg) table.insert(__infos, msg) end
}

net = {
    lua2json = function(t) return 'JSON' end,
    dostring_in = function() end
}

Sim = { getMissionName = function() return __mission end }

__utils = {
    sendBotTable = function(msg) table.insert(__messages, msg) end,
    basicSerialize = function(s) return string.format('%q', tostring(s)) end
}
function require(name) return __utils end

function get_weapon_and_count_from_launcher(clsid)
    table.insert(__launcher_calls, clsid)
    if clsid == '__CLSID_GBU10__' then
        return { [1] = 4, [2] = 5, [3] = 36, [4] = 36 }
    elseif clsid == '__CLSID_R77__' then
        return { [1] = 4, [2] = 4, [3] = 7, [4] = 19 }
    elseif clsid == '__CLSID_ERROR__' then
        error('launcher boom')
    elseif clsid == '__CLSID_NOPE__' then
        return { name = 'unknown', count = 1 }
    end
    return { wsType = { [1] = 4, [2] = 5, [3] = 36, [4] = 36 }, count = 1 }
end
"""
HOOK_PRELUDE = (HOOK_PRELUDE
                .replace("__CLSID_GBU10__", CLSID_GBU10)
                .replace("__CLSID_R77__", CLSID_R77)
                .replace("__CLSID_ERROR__", CLSID_ERROR)
                .replace("__CLSID_NOPE__", CLSID_NOPE))


def new_runtime(extra: str = ""):
    runtime = lupa.LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(HOOK_PRELUDE)
    if extra:
        runtime.execute(extra)
    runtime.execute(COMMANDS_PATH.read_text(encoding="utf-8"))
    return runtime


def _lua_list(table) -> list:
    return list(table.values()) if table is not None else []


def _lua_array(table) -> list:
    return [table[index] for index in range(1, len(table) + 1)]


def _messages(runtime, command: str = "acClsidWeapons") -> list:
    return [msg for msg in _lua_list(runtime.eval("__messages"))
            if msg["command"] == command]


def test_lua_resolves_probe_ws_types_and_sends_the_map():
    runtime = new_runtime()
    runtime.execute(
        "dcsbot.acResolveClsids({ clsids = { '%s', '%s', '%s' } })"
        % (CLSID_GBU10, CLSID_R77, CLSID_NOPE))
    messages = _messages(runtime)
    assert len(messages) == 1
    message = messages[0]
    assert message["probe_env"] == "hook"
    assert message["requested"] == 3
    assert message["resolved"] == 2
    ws_types = message["ws_types"]
    assert _lua_array(ws_types[CLSID_GBU10]) == GBU10_TUPLE
    assert _lua_array(ws_types[CLSID_R77]) == R77_TUPLE
    assert ws_types[CLSID_NOPE] is None


def test_lua_echoes_the_batch_id_in_the_answer():
    runtime = new_runtime()
    runtime.execute(
        "dcsbot.acResolveClsids({ clsids = { '%s' }, batch_id = '7:2' })" % CLSID_GBU10)
    message = _messages(runtime)[0]
    assert message["batch_id"] == "7:2"
    runtime.execute("dcsbot.acResolveClsids({ clsids = { '%s' } })" % CLSID_GBU10)
    assert _messages(runtime)[1]["batch_id"] is None


def test_lua_queries_each_clsid_once_per_mission():
    runtime = new_runtime()
    runtime.execute(
        "dcsbot.acResolveClsids({ clsids = { '%s', '%s' } })" % (CLSID_GBU10, CLSID_R77))
    runtime.execute(
        "dcsbot.acResolveClsids({ clsids = { '%s', '%s' } })" % (CLSID_GBU10, CLSID_R77))
    calls = _lua_list(runtime.eval("__launcher_calls"))
    assert calls.count(CLSID_GBU10) == 1
    assert calls.count(CLSID_R77) == 1
    second = _messages(runtime)[1]
    assert second["resolved"] == 2

    runtime.globals().__mission = "mission-b"
    runtime.execute(
        "dcsbot.acResolveClsids({ clsids = { '%s' } })" % CLSID_GBU10)
    calls = _lua_list(runtime.eval("__launcher_calls"))
    assert calls.count(CLSID_GBU10) == 2


def test_lua_launcher_error_is_contained_per_clsid():
    runtime = new_runtime()
    runtime.execute(
        "dcsbot.acResolveClsids({ clsids = { '%s', '%s' } })" % (CLSID_ERROR, CLSID_GBU10))
    message = _messages(runtime)[0]
    assert message["resolved"] == 1
    assert message["ws_types"][CLSID_GBU10] is not None
    assert message["ws_types"][CLSID_ERROR] is None


def test_lua_batch_cap_limits_one_command():
    runtime = new_runtime()
    runtime.execute("""
local cls = {}
for i = 1, 600 do cls[i] = '{BATCH' .. i .. '}' end
dcsbot.acResolveClsids({ clsids = cls })
""")
    message = _messages(runtime)[0]
    assert message["requested"] == 500
    assert message["resolved"] == 500


def test_lua_send_failure_is_contained():
    runtime = new_runtime(
        "__utils.sendBotTable = function() error('socket down') end")
    runtime.execute("dcsbot.acResolveClsids({ clsids = { '%s' } })" % CLSID_GBU10)
    infos = _lua_list(runtime.eval("__infos"))
    assert any("runtime CLSIDs send failed:" in line and "socket down" in line
               for line in infos)


# --------------------------------------------------------------- generator report


def test_generator_report_lists_unique_unresolved_clsids(tmp_path):
    dcs = _make_dcs(tmp_path)
    allowlist, report = build_allowlist(str(dcs))
    assert allowlist == {"F-16C_50": ["weapons.missiles.AIM_120C"]}
    assert report["unresolved"] == sorted([CLSID_GBU10, CLSID_R77])
    assert report["runtime_resolved"] == 0
    assert report["unresolved_clsids"] == 2


def test_generator_applies_the_runtime_map_before_the_empty_guard(tmp_path):
    dcs = _make_dcs(tmp_path)
    runtime_map = {
        CLSID_GBU10: "weapons.bombs.GBU_10",
        CLSID_R77: "weapons.missiles.P_77",
    }
    allowlist, report = build_allowlist(str(dcs), runtime_map=runtime_map)
    assert allowlist["F-16C_50"] == sorted([
        "weapons.missiles.AIM_120C",
        "weapons.bombs.GBU_10",
        "weapons.missiles.P_77",
    ])
    assert report["runtime_resolved"] == 2
    assert report["runtime_resolved_clsids"] == sorted([CLSID_GBU10, CLSID_R77])
    # the static unresolved list is kept so the cache always knows what to ask DCS
    assert report["unresolved"] == sorted([CLSID_GBU10, CLSID_R77])


# --------------------------------------------------------------- cache persistence


def test_unresolved_and_runtime_clsids_persist_in_cache(tmp_path):
    cache = tmp_path / "allowed_weapons.json"
    write_cache_atomic(cache, "fp1", {"F-16C_50": ["weapons.missiles.AIM_120C"]},
                       unresolved=[CLSID_R77, CLSID_GBU10, CLSID_GBU10],
                       runtime_clsids=[CLSID_GBU10],
                       non_weapon_clsids=[CLSID_NOPE, CLSID_NOPE])
    stored = json.loads(cache.read_text(encoding="utf-8"))
    assert stored["unresolved"] == sorted([CLSID_GBU10, CLSID_R77])
    assert stored["runtime_clsids"] == [CLSID_GBU10]
    assert stored["non_weapon_clsids"] == [CLSID_NOPE]
    cached = read_cache(cache)
    assert cached == {
        "fingerprint": "fp1",
        "aircraft": {"F-16C_50": frozenset({"weapons.missiles.AIM_120C"})},
        "unresolved": sorted([CLSID_GBU10, CLSID_R77]),
        "runtime_clsids": [CLSID_GBU10],
        "non_weapon_clsids": [CLSID_NOPE],
        "station_map_digest": "",
    }


def test_runtime_weapons_map_is_keyed_by_fingerprint(tmp_path):
    path = tmp_path / "dcs_clsid_weapons.json"
    assert merge_runtime_weapons("fp-old", {CLSID_GBU10: "weapons.bombs.GBU_10"},
                                 path=path) == 1
    assert merge_runtime_weapons("fp-old", {CLSID_GBU10: "weapons.bombs.GBU_10"},
                                 path=path) == 0
    assert load_runtime_weapons("fp-old", path=path) == {
        CLSID_GBU10: "weapons.bombs.GBU_10"}
    assert load_runtime_weapons("fp-new", path=path) == {}
    assert merge_runtime_weapons("fp-new", {CLSID_R77: "weapons.missiles.P_77"},
                                 path=path) == 1
    assert load_runtime_weapons("fp-new", path=path) == {
        CLSID_R77: "weapons.missiles.P_77"}
    assert load_runtime_weapons("fp-old", path=path) == {
        CLSID_GBU10: "weapons.bombs.GBU_10"}


def test_runtime_map_merge_regenerates_cache_and_then_hits(tmp_path, isolated_cache, caplog):
    dcs = _make_dcs(tmp_path)
    instance_home = tmp_path / "instance"
    log = logging.getLogger("tests.anticheat.runtime.cache")
    fallback = tmp_path / "fallback.json"
    fallback.write_text("{}", encoding="utf-8")

    first = resolve_allowlist(str(dcs), str(instance_home), fallback_path=fallback,
                              label="Gotland", log=log)
    assert first == {"F-16C_50": frozenset({"weapons.missiles.AIM_120C"})}
    general_cache = general_cache_path(str(dcs))
    cached = read_cache(general_cache)
    assert cached["unresolved"] == sorted([CLSID_GBU10, CLSID_R77])
    assert cached["runtime_clsids"] == []

    fingerprint = general_fingerprint(str(dcs))
    assert general_cache.parent.name == installation_key(dcs)
    added = merge_runtime_weapons(fingerprint, {
        CLSID_GBU10: "weapons.bombs.GBU_10",
        CLSID_R77: "weapons.missiles.P_77",
    })
    assert added == 2

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=log.name):
        second = resolve_allowlist(str(dcs), str(instance_home), fallback_path=fallback,
                                   label="Gotland", log=log)
    assert second["F-16C_50"] == frozenset({
        "weapons.missiles.AIM_120C",
        "weapons.bombs.GBU_10",
        "weapons.missiles.P_77",
    })
    cached = read_cache(general_cache)
    assert cached["unresolved"] == sorted([CLSID_GBU10, CLSID_R77])
    assert cached["runtime_clsids"] == sorted([CLSID_GBU10, CLSID_R77])
    assert "regenerating general map" in caplog.text
    assert "runtime resolved 2 CLSIDs" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=log.name):
        third = resolve_allowlist(str(dcs), str(instance_home), fallback_path=fallback,
                                  label="Gotland", log=log)
    assert third == second
    assert "general cache hit" in caplog.text
    assert "runtime resolved 2 CLSIDs" in caplog.text


def test_cache_hit_reads_the_persisted_unresolved_list(tmp_path, isolated_cache):
    dcs = _make_dcs(tmp_path)
    fingerprint = general_fingerprint(str(dcs))
    write_cache_atomic(
        general_cache_path(str(dcs)), fingerprint,
        {"F-16C_50": ["weapons.missiles.AIM_120C"]},
        unresolved=[CLSID_GBU10, CLSID_R77])
    assert al.unresolved_clsids(str(dcs)) == sorted([CLSID_GBU10, CLSID_R77])

    merge_runtime_weapons(fingerprint, {CLSID_GBU10: "weapons.bombs.GBU_10"})
    assert al.unresolved_clsids(str(dcs)) == [CLSID_R77]
    assert al.unresolved_clsids(str(dcs), skip_resolved=False) == sorted(
        [CLSID_GBU10, CLSID_R77])
    assert load_runtime_weapons("not-the-fingerprint") == {}


# --------------------------------------------------------------- listener wiring


def test_batch_runtime_clsids_dedupes_splits_and_caps():
    clsids = [f"{{C{index}}}" for index in range(600)]
    batches = batch_runtime_clsids(clsids, batch_size=250)
    assert [len(batch) for batch in batches] == [250, 250, 100]
    assert sum(len(batch) for batch in batches) == 600
    capped = batch_runtime_clsids(clsids, batch_size=200, limit=450)
    assert [len(batch) for batch in capped] == [200, 200, 50]
    assert batch_runtime_clsids([]) == []
    assert batch_runtime_clsids(["{A}", "{A}", "", None, 7]) == [["{A}"]]


def _make_listener(config: dict) -> AnticheatEventListener:
    listener = object.__new__(AnticheatEventListener)
    listener.states = {}
    listener.log = logging.getLogger("tests.anticheat.runtime")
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


def test_ac_clsid_weapons_handler_persists_map_and_refreshes(tmp_path, isolated_cache, caplog):
    dcs = _make_dcs(tmp_path)
    listener = _make_listener({"enabled": True})
    server = _server(dcs)
    scheduled = []
    listener.states[server.name] = object()
    listener._schedule_allowed_weapons_refresh = \
        lambda srv, state: scheduled.append((srv.name, state))
    payload = {
        "command": "acClsidWeapons",
        "probe_env": "hook",
        "requested": 3,
        "resolved": 2,
        "ws_types": {
            CLSID_GBU10: GBU10_TUPLE,
            CLSID_R77: R77_TUPLE,
            CLSID_NOPE: [4, 5, 99, 99],
        },
    }
    with caplog.at_level(logging.INFO, logger=listener.log.name):
        asyncio.run(AnticheatEventListener.acClsidWeapons.callback(listener, server, payload))
    stored = json.loads(runtime_weapons_path().read_text(encoding="utf-8"))
    fingerprint = general_fingerprint(str(dcs))
    assert stored[fingerprint] == {
        CLSID_GBU10: "weapons.bombs.GBU_10",
        CLSID_R77: "weapons.missiles.P_77",
    }
    assert len(scheduled) == 1
    assert any("2 CLSIDs mapped to a typeName, 2 new" in record.getMessage()
               for record in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=listener.log.name):
        asyncio.run(AnticheatEventListener.acClsidWeapons.callback(listener, server, payload))
    assert len(scheduled) == 1  # unchanged map does not refresh again
    assert any("2 CLSIDs mapped to a typeName, 0 new" in record.getMessage()
               for record in caplog.records)


def test_ac_clsid_weapons_handler_skips_when_disabled(tmp_path, isolated_cache):
    dcs = _make_dcs(tmp_path)
    listener = _make_listener({"enabled": False})
    server = _server(dcs)
    asyncio.run(AnticheatEventListener.acClsidWeapons.callback(listener, server, {
        "ws_types": {CLSID_GBU10: GBU10_TUPLE}}))
    assert not runtime_weapons_path().exists()


def test_request_clsid_resolution_sends_batches(tmp_path, monkeypatch):
    dcs = _make_dcs(tmp_path)
    listener = _make_listener({"enabled": True})
    server = _server(dcs)
    sent: list[dict] = []

    async def send_to_dcs(message):
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    clsids = [f"{{C{index}}}" for index in range(501)]
    monkeypatch.setattr(listener_module, "unresolved_clsids",
                        lambda dcs_path, instance_name=None: clsids)
    asyncio.run(listener._request_clsid_resolution(server))
    assert [len(message["clsids"]) for message in sent] == [250, 250, 1]
    assert all(message["command"] == "acResolveClsids" for message in sent)
    assert sum(len(message["clsids"]) for message in sent) == 501


def test_request_clsid_resolution_sends_nothing_when_list_empty(tmp_path, monkeypatch):
    dcs = _make_dcs(tmp_path)
    listener = _make_listener({"enabled": True})
    server = _server(dcs)
    sent = []

    async def send_to_dcs(message):
        sent.append(message)

    server.send_to_dcs = send_to_dcs
    monkeypatch.setattr(listener_module, "unresolved_clsids",
                        lambda dcs_path, instance_name=None: [])
    asyncio.run(listener._request_clsid_resolution(server))
    assert sent == []
