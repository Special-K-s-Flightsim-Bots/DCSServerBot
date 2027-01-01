"""Drives the shipped ``plugins/anticheat/lua/mission.lua`` against a fake DCS API.

The sampler is the only piece of this feature that cannot be exercised by the Python pins, so it
is executed here with ``lupa``: a fake coalition/timer/env surface stands in for the mission
scripting environment and every message the sampler would ship is captured instead of sent.
"""
from __future__ import annotations

from pathlib import Path

import pytest

lupa = pytest.importorskip("lupa")

LUA_PATH = Path(__file__).resolve().parents[1] / "plugins" / "anticheat" / "lua" / "mission.lua"

PRELUDE = """
dcsbot = {}
__messages = {}
__infos = {}
__warnings = {}
__now = 0.0
__scheduled = nil
__calls = 0
__send_error = nil
__extra_players = {}

function dcsbot.sendBotTable(msg, channel)
    if __send_error then
        error(__send_error)
    end
    table.insert(__messages, msg)
end

coalition = { side = { NEUTRAL = 0, RED = 1, BLUE = 2 } }
Group = { Category = { AIRPLANE = 0, HELICOPTER = 1, GROUND = 3 } }

function mkunit(pname, utype, fuel, life, x, y, z, vx, vy, vz, uid, in_air, attrs)
    return {
        getPlayerName = function(self) return pname end,
        getTypeName   = function(self) return utype end,
        getFuel       = function(self) return fuel end,
        getLife       = function(self) return life end,
        getPoint      = function(self) return { x = x, y = y, z = z } end,
        getVelocity   = function(self) return { x = vx, y = vy, z = vz } end,
        getID         = function(self) return uid or 0 end,
        inAir         = function(self) return in_air ~= false end,
        hasAttribute  = function(self, name) return (attrs or {})[name] == true end,
        getDesc       = function(self) return { attributes = attrs or {} } end,
        isExist       = function(self) return true end,
        getGroup      = function(self) return nil end
    }
end

-- Pilot1 is 50 m from the tanker, Pilot2 is 6000 m above and far away, Pilot3 is parked.
__player1 = mkunit('Pilot1', 'FA-18C_hornet', 0.812345, 0.987, 1000.4, 5000.2, -2000.6, 250.4, -1.2, 30.7, 11, true)
__player2 = mkunit('Pilot2', 'Su-27', 0.5, 1.0, 0, 6000, 0, 300, 0, 0, 12, true)
__player3 = mkunit('Pilot3', 'F-16C_50', 0.4, 1.0, 0, 100, 0, 0, 0, 0, 13, false)
__ai      = mkunit('', 'F-16C_50', 0.9, 1.0, 0, 6000, 0, 300, 0, 0, 14, true)
__tanker  = mkunit('', 'KC135MPRS', 0.9, 1.0, 1050.0, 5000.0, -2000.0, 250, 0, 30, 900, true,
                   { Tankers = true })
__fighter = mkunit('', 'F-16C_50', 0.9, 1.0, 1050.0, 5000.0, -2000.0, 250, 0, 30, 901, true, {})

__tanker_group  = { getUnits = function(self) return { __tanker } end }
__fighter_group = { getUnits = function(self) return { __fighter } end }

__player_point_calls = 0
__tanker_point_calls = 0
local function track_points(unit, key)
    local original = unit.getPoint
    unit.getPoint = function(self)
        if key == 'tanker' then
            __tanker_point_calls = __tanker_point_calls + 1
        else
            __player_point_calls = __player_point_calls + 1
        end
        return original(self)
    end
end
track_points(__player1, 'player')
track_points(__player2, 'player')
track_points(__player3, 'player')
track_points(__ai, 'player')
track_points(__tanker, 'tanker')

function coalition.getPlayerUnits(side)
    local units = {}
    if side == 1 then
        units = { __player1, __player3 }
    elseif side == 2 then
        units = { __player2, __ai }
    end
    for i = 1, #__extra_players do
        if side == 1 then
            units[#units + 1] = __extra_players[i]
        end
    end
    return units
end

function coalition.getGroups(side, category)
    if category ~= Group.Category.AIRPLANE then
        return {}
    end
    if side == 2 then
        return { __tanker_group, __fighter_group }
    end
    return {}
end

timer = {
    getTime = function() return __now end,
    scheduleFunction = function(fn, args, at)
        __scheduled = fn
        return 77
    end,
    removeFunction = function(id)
        __scheduled = nil
    end
}

env = {
    info = function(msg) table.insert(__infos, msg) end,
    warning = function(msg) table.insert(__warnings, msg) end
}
"""


def new_runtime(extra_prelude: str = ""):
    runtime = lupa.LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(PRELUDE)
    if extra_prelude:
        runtime.execute(extra_prelude)
    runtime.execute(LUA_PATH.read_text(encoding="utf-8"))
    return runtime


def tick_at(runtime, now: float):
    runtime.execute(f"__now = {now}")
    return runtime.eval("__scheduled and __scheduled() or nil")


def run_sampler(steps: int = 11, dt: float = 0.2):
    runtime = new_runtime()
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 2 })")
    for step in range(steps):
        runtime.execute(f"__now = {step * dt}")
        runtime.execute("if __scheduled then __scheduled() end")
    return runtime


def lua_list(table) -> list:
    """A Lua array reached through lupa is a 1-based proxy: flatten it into a Python list."""
    return list(table.values()) if table is not None else []


def messages(runtime) -> list:
    """acSamples messages only; acExemptions is the separate mission exemption notice."""
    return [msg for msg in lua_list(runtime.eval("__messages"))
            if msg["command"] == "acSamples"]


def exemption_messages(runtime) -> list:
    return [msg for msg in lua_list(runtime.eval("__messages"))
            if msg["command"] == "acExemptions"]


def message_rows(message) -> dict[str, list]:
    rows = lua_list(message["rows"])
    return {lua_list(row)[0]: lua_list(row) for row in rows}


def rows_by_name(runtime) -> dict[str, list]:
    return message_rows(messages(runtime)[0])


def test_sampler_ships_one_batched_message_per_flush_window():
    runtime = run_sampler(steps=11)
    msgs = messages(runtime)
    assert len(msgs) == 1
    assert msgs[0]["command"] == "acSamples"
    # three player aircraft per tick, eleven ticks, and the AI unit is skipped
    assert len(lua_list(msgs[0]["rows"])) == 33
    assert msgs[0]["hz"] == 5


def test_rows_carry_the_expected_fields_and_rounding():
    row = rows_by_name(run_sampler(steps=11))["Pilot1"]
    assert len(row) == 13
    assert row[1] == "FA-18C_hornet"
    assert row[2] == 0.8123          # fuel, four decimals
    assert row[4] == 1000.4          # position kept to one decimal
    assert row[7] == 250.4           # velocity kept to one decimal


def test_rows_carry_unit_id_ground_state_and_tanker_proximity():
    rows = rows_by_name(run_sampler(steps=11))
    assert rows["Pilot1"][10] == 11                  # unit id
    assert rows["Pilot1"][11] == 1                   # airborne
    assert rows["Pilot3"][11] == 0                   # parked
    assert rows["Pilot1"][12] == 1                   # 50 m from the KC-135 -> on the tanker
    assert rows["Pilot2"][12] == 0                   # nowhere near one
    assert rows["Pilot3"][12] == 0                   # grounded: never on a tanker


def test_a_fighter_is_not_a_tanker():
    runtime = run_sampler(steps=11)
    runtime.execute("__tanker = __fighter")
    runtime.execute("__now = 60.0")                  # past the 30 s rescan
    runtime.execute("if __scheduled then __scheduled() end")
    latest = lua_list(messages(runtime)[-1]["rows"])
    assert all(lua_list(row)[12] == 0 for row in latest)


def test_no_frames_without_a_player_name():
    rows = lua_list(messages(run_sampler(steps=11))[0]["rows"])
    assert {lua_list(row)[0] for row in rows} == {"Pilot1", "Pilot2", "Pilot3"}


def test_stop_sampling_halts_the_timer():
    runtime = run_sampler(steps=11)
    runtime.execute("dcsbot.stopSampling()")
    before = len(messages(runtime))
    for step in range(11, 25):
        runtime.execute(f"__now = {step * 0.2}")
        runtime.execute("if __scheduled then __scheduled() end")
    assert len(messages(runtime)) == before


def test_restart_replaces_the_previous_timer():
    runtime = run_sampler(steps=11)
    runtime.execute("dcsbot.startSampling({ hz = 2, flush_s = 1 })")
    runtime.execute("__now = 3.0")
    runtime.execute("if __scheduled then __scheduled() end")
    assert messages(runtime)[-1]["hz"] == 2


def test_flush_error_does_not_stop_the_sampler():
    runtime = new_runtime()
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1 })")
    runtime.execute("__send_error = 'socket failed'")
    returned = tick_at(runtime, 1.0)
    assert returned is not None, "tick must return the next time after a failed flush"
    assert messages(runtime) == []
    warnings = [msg for msg in lua_list(runtime.eval("__warnings")) if "flush error" in msg]
    assert len(warnings) == 1

    runtime.execute("__send_error = nil")
    for step in range(6, 11):
        assert tick_at(runtime, round(step * 0.2, 3)) is not None
    msgs = messages(runtime)
    assert len(msgs) == 1
    # rows from the failed window are retained and shipped with the next one
    assert len(lua_list(msgs[0]["rows"])) == 18
    warnings = [msg for msg in lua_list(runtime.eval("__warnings")) if "flush error" in msg]
    assert len(warnings) == 1, "the sampler logs only the failed flush"


def test_on_tanker_reuses_caller_pos_and_caches_tanker_points():
    runtime = run_sampler(steps=11)
    # three player aircraft per tick, one getPoint() each; the AI unit is skipped
    assert runtime.eval("__player_point_calls") == 33
    # one tanker, one getPoint() per tick regardless of how many players are airborne
    assert runtime.eval("__tanker_point_calls") == 11
    assert rows_by_name(runtime)["Pilot1"][12] == 1


def test_round_outputs_match_for_positive_and_negative_values():
    runtime = new_runtime()
    runtime.execute("""
__extra_players = {
    mkunit('Pos', 'F-16C_50', 0.1234, 0.875, 1000.46, 5000.24, 2000.44, 250.44, -1.24, 30.76, 21, true),
    mkunit('Neg', 'F-16C_50', -0.1234, -0.875, -1000.46, -5000.24, -2000.44, -250.44, 1.24, -30.76, 22, true)
}
""")
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1 })")
    tick_at(runtime, 1.0)
    rows = rows_by_name(runtime)
    pos, neg = rows["Pos"], rows["Neg"]
    assert pos[2] == 0.1234
    assert pos[3] == 0.875
    assert pos[4] == 1000.5
    assert pos[5] == 5000.2
    assert pos[6] == 2000.4
    assert pos[7] == 250.4
    assert pos[8] == -1.2
    assert pos[9] == 30.8
    for index in range(2, 10):
        assert neg[index] == -pos[index], f"column {index} is not symmetric"


def test_probe_timing_emits_one_line_per_minute_with_numbers():
    import re
    runtime = new_runtime()
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1, probe_timing = true })")
    for step in range(1, 306):
        tick_at(runtime, round(step * 0.2, 3))
    lines = [msg for msg in lua_list(runtime.eval("__infos")) if "timing" in msg]
    assert len(lines) == 1
    pattern = (r"tick max \d+\.\d{3} ms avg \d+\.\d{3} ms, "
               r"flush max \d+\.\d{3} ms avg \d+\.\d{3} ms \(\d+ ticks\)")
    assert re.search(pattern, lines[0])

    for step in range(306, 606):
        tick_at(runtime, round(step * 0.2, 3))
    lines = [msg for msg in lua_list(runtime.eval("__infos")) if "timing" in msg]
    assert len(lines) == 2, "one timing line per minute"


# ----------------------------------------- player discovery without coalition.getPlayerUnits

FALLBACK_PRELUDE = """
coalition.getPlayerUnits = nil
function coalition.getGroups(side, category)
    if category == Group.Category.AIRPLANE then
        if side == 1 then
            return { { getUnits = function() return { __player1, __player3, __ai } end } }
        elseif side == 2 then
            return { { getUnits = function() return { __player2 } end }, __tanker_group }
        end
    end
    return {}
end
"""


def test_player_units_fallback_scans_groups_and_skips_ai_units():
    runtime = new_runtime(FALLBACK_PRELUDE)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1 })")
    tick_at(runtime, 1.0)
    assert set(rows_by_name(runtime)) == {"Pilot1", "Pilot2", "Pilot3"}


def test_player_unit_rescan_replaces_dead_cached_units():
    runtime = new_runtime(FALLBACK_PRELUDE)
    runtime.execute("""
__player1_alive = true
__player1.isExist = function(self) return __player1_alive end
__player4 = mkunit('Pilot4', 'F-16C_50', 0.5, 1.0, 200, 4000, 0, 250, 0, 0, 15, true)
""")
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1 })")
    tick_at(runtime, 1.0)
    assert set(rows_by_name(runtime)) == {"Pilot1", "Pilot2", "Pilot3"}

    runtime.execute("""
__player1_alive = false
coalition.getGroups = function(side, category)
    if category == Group.Category.AIRPLANE then
        if side == 1 then
            return { { getUnits = function() return { __player4, __player3 } end } }
        elseif side == 2 then
            return { { getUnits = function() return { __player2 } end } }
        end
    end
    return {}
end
""")
    for now in (1.2, 1.4, 1.6, 1.8, 2.0):
        tick_at(runtime, now)
    second = message_rows(messages(runtime)[1])
    assert "Pilot1" not in second, "a dead cached unit is skipped between rescans"
    assert set(second) == {"Pilot2", "Pilot3"}
    assert "Pilot4" not in second, "the cache must not rescan before PLAYER_SCAN_S"

    for now in (2.2, 2.4, 2.6, 2.8, 3.0):
        tick_at(runtime, now)
    third = message_rows(messages(runtime)[2])
    assert "Pilot1" not in third
    assert set(third) == {"Pilot2", "Pilot3", "Pilot4"}, "replacement is picked up at rescan"


def test_get_player_units_present_does_not_need_get_groups_for_players():
    runtime = new_runtime("""
function coalition.getGroups(side, category)
    error('getGroups must not be used for player units')
end
""")
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1 })")
    tick_at(runtime, 1.0)
    assert set(rows_by_name(runtime)) == {"Pilot1", "Pilot2", "Pilot3"}


# ----------------------------------------- unlimited-weapons ammo snapshots

AMMO_PRELUDE = """
__ammo_calls = 0
__ammo_list = {
    { count = 2, desc = { typeName = 'weapons.missiles.AIM_9X', category = 4, displayName = 'AIM-9X' } },
    { count = 4, desc = { typeName = 'weapons.missiles.AIM_120C', category = 4, displayName = 'AIM-120C' } }
}
__uid1 = 11
function __player1.getAmmo(self)
    __ammo_calls = __ammo_calls + 1
    return __ammo_list
end
function __player1.getID(self)
    return __uid1
end
"""


def _drive(runtime, start: float, stop: float, dt: float = 0.2):
    first = int(round(start / dt))
    last = int(round(stop / dt))
    for index in range(first, last + 1):
        tick_at(runtime, round(index * dt, 3))


def _ammo_messages(runtime) -> list:
    """(message index, ammo array or None) for every flushed message."""
    result = []
    for index, message in enumerate(messages(runtime)):
        ammo = message["ammo"]
        result.append((index, lua_list(ammo) if ammo is not None else None))
    return result


def test_ammo_block_is_shipped_on_the_ammo_interval_only():
    runtime = new_runtime(AMMO_PRELUDE)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1, ammo_sample_seconds = 2.0 })")
    _drive(runtime, 0.0, 4.0)
    ammo = _ammo_messages(runtime)
    assert len(ammo) == 4
    assert [block is not None for _, block in ammo] == [True, True, False, True]
    # three ammo ticks over 21 frames: getAmmo is never called per 5 Hz row
    assert runtime.eval("__ammo_calls") == 3


def test_ammo_snapshot_ships_the_full_loadout_every_time():
    runtime = new_runtime(AMMO_PRELUDE)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1, ammo_sample_seconds = 2.0 })")
    _drive(runtime, 0.0, 2.0)
    ammo = _ammo_messages(runtime)
    first = ammo[0][1][0]
    assert set(first.keys()) == {"name", "uid", "in_air", "list"}
    assert first["name"] == "Pilot1"
    assert first["uid"] == 11
    assert first["in_air"] == 1
    entries = lua_list(first["list"])
    assert len(entries) == 2
    for entry in entries:
        assert set(entry.keys()) == {"typeName", "category", "count"}
    by_type = {entry["typeName"]: entry["count"] for entry in entries}
    assert by_type == {"weapons.missiles.AIM_9X": 2, "weapons.missiles.AIM_120C": 4}

    # the next ammo tick has unchanged ammo: the payload still lists every weapon
    second = ammo[1][1][0]
    entries = lua_list(second["list"])
    assert len(entries) == 2, "unchanged ammo still ships the full loadout"
    by_type = {entry["typeName"]: entry["count"] for entry in entries}
    assert by_type == {"weapons.missiles.AIM_9X": 2, "weapons.missiles.AIM_120C": 4}

    runtime.execute("__ammo_list[1].count = 1")
    _drive(runtime, 2.2, 4.0)
    changed = _ammo_messages(runtime)[-1][1][0]
    entries = lua_list(changed["list"])
    assert len(entries) == 2, "a changed count still ships the full loadout"
    by_type = {entry["typeName"]: entry["count"] for entry in entries}
    assert by_type == {"weapons.missiles.AIM_9X": 1, "weapons.missiles.AIM_120C": 4}


def test_first_snapshot_after_a_uid_change_ships_the_full_list_again():
    runtime = new_runtime(AMMO_PRELUDE)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1, ammo_sample_seconds = 2.0 })")
    _drive(runtime, 0.0, 2.0)
    assert _ammo_messages(runtime)[0][1][0]["uid"] == 11

    runtime.execute("__uid1 = 21")
    _drive(runtime, 2.2, 4.0)
    changed = _ammo_messages(runtime)[-1][1][0]
    assert changed["uid"] == 21
    entries = lua_list(changed["list"])
    assert len(entries) == 2, "a new unit id ships its full loadout"
    assert {entry["typeName"] for entry in entries} == {
        "weapons.missiles.AIM_9X", "weapons.missiles.AIM_120C"}


def test_ammo_snapshot_payload_carries_no_delta_bookkeeping():
    source = LUA_PATH.read_text(encoding="utf-8")
    assert "ammo_mem" not in source
    assert "ammo_uid" not in source
    assert "ammo_changes" not in source


def test_ammo_snapshots_leave_the_row_shape_unchanged():
    runtime = new_runtime(AMMO_PRELUDE)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1, ammo_sample_seconds = 2.0 })")
    _drive(runtime, 0.0, 2.0)
    for message in messages(runtime):
        for row in lua_list(message["rows"]):
            assert len(lua_list(row)) == 13


# ----------------------------------------- duplicate player units in one sample

DUP_PRELUDE = """
-- The same unit can come back from more than one side query and twice in one table.
function coalition.getPlayerUnits(side)
    if side == 0 then
        return { __player1, __player2, __player1 }
    elseif side == 1 then
        return { __player1, __player2 }
    elseif side == 2 then
        return { __player2 }
    end
    return {}
end
function __player2.getAmmo(self)
    return {
        { count = 1, desc = { typeName = 'weapons.missiles.AIM_7', category = 4, displayName = 'AIM-7' } }
    }
end
"""


def test_a_player_unit_returned_by_several_sides_is_sampled_once():
    runtime = new_runtime(DUP_PRELUDE + AMMO_PRELUDE)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1, ammo_sample_seconds = 2.0 })")
    _drive(runtime, 0.0, 1.0)
    message = messages(runtime)[0]
    rows = [lua_list(row) for row in lua_list(message["rows"])]
    names = [row[0] for row in rows]
    # six ticks between the start and the first flush, two players each, no duplicates
    assert names.count("Pilot1") == 6
    assert names.count("Pilot2") == 6
    assert len(rows) == 12

    ammo = lua_list(message["ammo"])
    assert [item["uid"] for item in ammo] == [11, 12]
    row_uids = {row[0]: row[10] for row in rows}
    ammo_uids = {item["name"]: item["uid"] for item in ammo}
    assert ammo_uids == row_uids


def test_ammo_block_has_one_entry_per_uid_when_samples_share_a_flush():
    runtime = new_runtime(DUP_PRELUDE + AMMO_PRELUDE)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 2, ammo_sample_seconds = 0.5 })")
    _drive(runtime, 0.0, 2.0)
    ammo = lua_list(messages(runtime)[0]["ammo"])
    assert sorted(item["uid"] for item in ammo) == [11, 12]
    assert len(ammo) == 2


def test_duplicate_units_do_not_multiply_the_ammo_sample_block():
    runtime = new_runtime(DUP_PRELUDE + AMMO_PRELUDE)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1, ammo_sample_seconds = 2.0 })")
    _drive(runtime, 0.0, 4.0)
    for message in messages(runtime):
        ammo = message["ammo"]
        if ammo is None:
            continue
        uids = [item["uid"] for item in lua_list(ammo)]
        assert len(uids) == len(set(uids)) == 2


# ----------------------------------------- unit category on the ammo snapshot

CATEGORY_PRELUDE = """
__ammo_list = {
    { count = 10, desc = { typeName = 'weapons.shells.2A46M_125_AP', category = 0, displayName = 'HE' } }
}
__tank = mkunit('Tanker', 'T-72B', 0.0, 1.0, 100, 0, 100, 0, 0, 0, 31, false)
function __tank.getAmmo(self)
    return __ammo_list
end
function __tank.getDesc(self)
    return { attributes = {}, category = 2 }
end
__extra_players = { __tank }
"""


def test_ammo_snapshot_carries_the_unit_category_of_a_ground_unit():
    runtime = new_runtime(AMMO_PRELUDE + CATEGORY_PRELUDE)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1, ammo_sample_seconds = 2.0 })")
    _drive(runtime, 0.0, 2.0)
    entries = _ammo_messages(runtime)[0][1]
    by_name = {entry["name"]: entry for entry in entries}
    assert by_name["Tanker"]["unit_category"] == 2
    assert "unit_category" not in by_name["Pilot1"], "an unknown category is left out"
    assert by_name["Tanker"]["uid"] == 31
    weapons = lua_list(by_name["Tanker"]["list"])
    assert len(weapons) == 1
    assert weapons[0]["typeName"] == "weapons.shells.2A46M_125_AP"
    assert weapons[0]["category"] == 0
    assert weapons[0]["count"] == 10


def test_ground_unit_ammo_snapshot_keeps_the_thirteen_field_rows():
    runtime = new_runtime(AMMO_PRELUDE + CATEGORY_PRELUDE)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1, ammo_sample_seconds = 2.0 })")
    _drive(runtime, 0.0, 1.0)
    rows = [lua_list(row) for message in messages(runtime)
            for row in lua_list(message["rows"])]
    tank_rows = [row for row in rows if row[0] == "Tanker"]
    assert tank_rows and all(len(row) == 13 for row in tank_rows)


def test_cached_player_units_are_deduplicated_between_rescans():
    fallback_dup = """
coalition.getPlayerUnits = nil
function coalition.getGroups(side, category)
    if category == Group.Category.AIRPLANE then
        return {
            { getUnits = function() return { __player1, __player2 } end },
            { getUnits = function() return { __player1 } end }
        }
    end
    return {}
end
"""
    runtime = new_runtime(fallback_dup)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1 })")
    _drive(runtime, 0.0, 1.0)
    row_names = [lua_list(row)[0] for row in lua_list(messages(runtime)[0]["rows"])]
    assert row_names.count("Pilot1") == 6
    assert row_names.count("Pilot2") == 6


# --------------------------------------------------- missionstats lua initiator id

MISSIONSTATS_LUA = (Path(__file__).resolve().parents[1]
                    / "plugins" / "missionstats" / "lua" / "mission.lua")

MISSIONSTATS_PRELUDE = """
__messages = {}
function require(name)
    return { convertMetersToLatLon = function(x, z) return 0.0, 0.0 end }
end
Group = { Category = { AIRPLANE = 0, HELICOPTER = 1, GROUND = 3, SHIP = 4 } }
Object = {
    Category = { UNIT = 1, WEAPON = 2, STATIC = 3, BASE = 4, SCENERY = 5, CARGO = 6 },
    getCategory = function(unit) return 1 end,
}
world = {
    event = { S_EVENT_BIRTH = 15 },
    addEventHandler = function(handler) end,
    removeEventHandler = function(handler) end,
}
env = { info = function() end, warning = function() end }
net = { json2lua = function(s) return {} end, lua2json = function(t) return '{}' end }
timer = {
    getTime = function() return 0 end,
    scheduleFunction = function(fn, args, at) return 1 end,
    removeFunction = function(id) end,
}
coalition = {
    side = { NEUTRAL = 0, RED = 1, BLUE = 2 },
    getGroups = function(side, category) return {} end,
    getAirbases = function(side) return {} end,
    getStaticObjects = function(side) return {} end,
}
dcsbot = {
    sendBotTable = function(msg, channel) table.insert(__messages, msg) end,
}
function mk_birth_unit(unit_id, reported_id)
    local unit = {
        getName = function(self) return 'Bandit-1' end,
        getPlayerName = function(self) return 'Pilot1' end,
        getGroup = function(self) return nil end,
        getCoalition = function(self) return 2 end,
        getTypeName = function(self) return 'F-16C_50' end,
        getDesc = function(self) return { category = 0, attributes = {} } end,
        getFuel = function(self) return 0.5 end,
        getLife = function(self) return 1.0 end,
        inAir = function(self) return true end,
        getPosition = function(self) return { p = { x = 0, y = 1000, z = 0 } } end,
        _id = unit_id,
    }
    if reported_id ~= nil then
        unit.getID = function(self) return reported_id end
    end
    return unit
end
function __emit_birth(unit)
    onMissionEvent({ id = world.event.S_EVENT_BIRTH, time = 42.0, initiator = unit })
end
"""


def _missionstats_runtime():
    runtime = lupa.LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(MISSIONSTATS_PRELUDE)
    runtime.execute(MISSIONSTATS_LUA.read_text(encoding="utf-8"))
    runtime.execute("dcsbot.enableMissionStats('[]')")
    return runtime


def test_missionstats_lua_initiator_carries_the_unit_reported_id():
    runtime = _missionstats_runtime()
    runtime.execute("__emit_birth(mk_birth_unit(1, 257))")
    assert runtime.eval("__messages[1].initiator.id") == 257


def test_missionstats_lua_initiator_falls_back_to_the_object_id():
    runtime = _missionstats_runtime()
    runtime.execute("__emit_birth(mk_birth_unit(513, nil))")
    assert runtime.eval("__messages[1].initiator.id") == 513


def test_missionstats_lua_initiator_id_is_nil_when_the_unit_reports_none():
    runtime = _missionstats_runtime()
    runtime.execute("__emit_birth(mk_birth_unit(nil, nil))")
    assert runtime.eval("__messages[1].initiator.id") is None


def test_missionstats_lua_initiator_carries_the_object_internal_id():
    runtime = _missionstats_runtime()
    runtime.execute("__emit_birth(mk_birth_unit(16965633, 257))")
    assert runtime.eval("__messages[1].initiator.object_id") == 16965633
    assert runtime.eval("__messages[1].initiator.id") == 257


def test_missionstats_lua_initiator_omits_object_id_when_the_unit_has_none():
    runtime = _missionstats_runtime()
    runtime.execute("__emit_birth(mk_birth_unit(nil, 257))")
    assert runtime.eval("__messages[1].initiator.object_id") is None
    assert runtime.eval("__messages[1].initiator.id") == 257


# --------------------------------------------------------------- aircraft descriptor limits

LIMITS_OVERRIDES = """
__player1.getDesc = function(self)
    return { attributes = {}, speedMax = 236, speedMax0 = 200, speedMax10K = 220,
             NyMax = 5.9, NyMin = -2.4, speedLit = 'bogus' }
end
__player2.getDesc = function(self)
    return { attributes = {}, speedMax = 280, NyMax = 2.5, NyMin = 'bogus' }
end
"""


def _run_custom(extra_prelude: str, steps: int = 21, dt: float = 0.2):
    runtime = new_runtime(extra_prelude)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 2 })")
    for step in range(steps):
        runtime.execute(f"__now = {step * dt}")
        runtime.execute("if __scheduled then __scheduled() end")
    return runtime


def test_airframe_limits_are_shipped_once_per_type_with_the_descriptor_values():
    runtime = _run_custom(LIMITS_OVERRIDES)
    msgs = messages(runtime)
    assert len(msgs) == 2
    limits = msgs[0]["limits"]
    hornet = limits["FA-18C_hornet"]
    assert hornet["speedMax"] == 236
    assert hornet["speedMax0"] == 200
    assert hornet["speedMax10K"] == 220
    assert hornet["NyMax"] == 5.9
    assert hornet["NyMin"] == -2.4
    assert hornet["speedLit"] is None
    su27 = limits["Su-27"]
    assert su27["speedMax"] == 280
    assert su27["NyMax"] == 2.5
    assert su27["NyMin"] is None
    # Pilot3's F-16C_50 reports no descriptor limits: absent from the map
    assert limits["F-16C_50"] is None
    # sent once per type: the second flush carries no limits key
    assert msgs[1]["limits"] is None


def test_a_unit_whose_get_desc_fails_is_guarded_without_a_limits_entry():
    runtime = _run_custom(
        "__player3.getDesc = function(self) error('boom') end\n" + LIMITS_OVERRIDES)
    msgs = messages(runtime)
    limits = msgs[0]["limits"]
    assert limits["F-16C_50"] is None
    assert limits["FA-18C_hornet"]["NyMax"] == 5.9


# --------------------------------------------------------------- initial hit points (life0)

LIFE0_OVERRIDES = """
__life0_calls = 0
function __player1.getLife0(self)
    __life0_calls = __life0_calls + 1
    return 50.25
end
function __player2.getLife0(self) return 20 end
function __player3.getLife0(self) error('boom') end
"""


def test_life0_is_shipped_once_per_type_and_a_failing_call_is_omitted():
    runtime = _run_custom(LIFE0_OVERRIDES)
    msgs = messages(runtime)
    life0 = msgs[0]["life0"]
    assert life0["FA-18C_hornet"] == 50.25
    assert life0["Su-27"] == 20
    assert life0["F-16C_50"] is None
    assert msgs[1]["life0"] is None
    assert runtime.eval("__life0_calls") == 1


def test_missing_get_life0_ships_no_life0_key():
    runtime = run_sampler(steps=11)
    assert messages(runtime)[0]["life0"] is None


# --------------------------------------------------------------- mission exemptions

EXEMPTIONS_PRELUDE = """
env.mission = {
    forcedOptions = { immortal = true, fuel = true, weapons = true, easyFlight = true },
    coalition = {
        blue = { country = { { plane = { group = {
            { name = 'Hornet-1',
              units = { { name = 'Hornet-1-1' }, { name = 'Hornet-1-2' } },
              route = { points = {
                { task = { id = 'ComboTask', params = { tasks = {
                    { id = 'WrappedAction', params = { action = {
                        id = 'SetImmortal', params = { value = true } } } },
                } } } },
              } } },
            { name = 'Viper-1',
              units = { { name = 'Viper-1-1' } },
              route = { points = {
                { task = { id = 'ComboTask', params = { tasks = {
                    { id = 'WrappedAction', params = { action = {
                        id = 'SetImmortal', params = { value = false } } } },
                } } } },
              } } },
        } } } } },
        red = { country = { { helicopter = { group = {
            { name = 'Hind-1',
              units = { { name = 'Hind-1-1' } },
              task = { id = 'WrappedAction', params = { action = {
                  id = 'SetImmortal', params = { value = true } } } } },
        } } } } },
    },
}
"""


def test_mission_exemptions_report_forced_options_and_immortal_units():
    runtime = new_runtime(EXEMPTIONS_PRELUDE)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1 })")
    msgs = exemption_messages(runtime)
    assert len(msgs) == 1
    msg = msgs[0]
    assert msg["immortal"] is True
    assert msg["unlimited_fuel"] is True
    assert msg["unlimited_weapons"] is True
    assert set(lua_list(msg["immortal_units"])) == {
        "Hornet-1", "Hornet-1-1", "Hornet-1-2", "Hind-1", "Hind-1-1"}


def test_mission_without_options_sends_default_exemptions():
    runtime = new_runtime()
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1 })")
    msgs = exemption_messages(runtime)
    assert len(msgs) == 1
    msg = msgs[0]
    assert msg["immortal"] is False
    assert msg["unlimited_fuel"] is False
    assert msg["unlimited_weapons"] is False
    assert lua_list(msg["immortal_units"]) == []
    assert lua_list(runtime.eval("__warnings")) == []


def test_malformed_mission_table_is_skipped_silently():
    runtime = new_runtime("env.mission = 'garbage'")
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 1 })")
    msgs = exemption_messages(runtime)
    assert len(msgs) == 1
    assert msgs[0]["immortal"] is False
    assert lua_list(msgs[0]["immortal_units"]) == []
    assert lua_list(runtime.eval("__warnings")) == []


def test_exemptions_are_sent_once_per_sampling_start():
    runtime = new_runtime(EXEMPTIONS_PRELUDE)
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 2 })")
    for step in range(11):
        runtime.execute(f"__now = {step * 0.2}")
        runtime.execute("if __scheduled then __scheduled() end")
    assert len(exemption_messages(runtime)) == 1
    assert len(messages(runtime)) == 1
