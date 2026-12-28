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
__now = 0.0
__scheduled = nil
__calls = 0

function dcsbot.sendBotTable(msg, channel)
    table.insert(__messages, msg)
end

coalition = { side = { NEUTRAL = 0, RED = 1, BLUE = 2 } }
Group = { Category = { AIRPLANE = 0, HELICOPTER = 1, GROUND = 3 } }

local function mkunit(pname, utype, fuel, life, x, y, z, vx, vy, vz, uid, in_air, attrs)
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

function coalition.getPlayerUnits(side)
    if side == 1 then
        return { __player1, __player3 }
    elseif side == 2 then
        return { __player2, __ai }
    end
    return {}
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
    info = function(msg) end,
    warning = function(msg) end
}
"""


def run_sampler(steps: int = 11, dt: float = 0.2):
    runtime = lupa.LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(PRELUDE)
    runtime.execute(LUA_PATH.read_text(encoding="utf-8"))
    runtime.execute("dcsbot.startSampling({ hz = 5, flush_s = 2 })")
    for step in range(steps):
        runtime.execute(f"__now = {step * dt}")
        runtime.execute("if __scheduled then __scheduled() end")
    return runtime


def lua_list(table) -> list:
    """A Lua array reached through lupa is a 1-based proxy: flatten it into a Python list."""
    return list(table.values()) if table is not None else []


def messages(runtime) -> list:
    return lua_list(runtime.eval("__messages"))


def rows_by_name(runtime) -> dict[str, list]:
    rows = lua_list(messages(runtime)[0]["rows"])
    return {lua_list(row)[0]: lua_list(row) for row in rows}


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
