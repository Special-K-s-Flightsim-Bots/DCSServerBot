local base   = _G
dcsbot       = base.dcsbot

-- Samples every player aircraft in the mission and ships compact frames to the bot.
-- This file runs in the mission scripting environment; start/stop arrive from
-- commands.lua through a_do_script.
local sampling = {
    active      = false,
    hz          = 5,
    flush_s     = 2,
    rows        = {},
    last_flush  = 0,
    timer_id    = nil,
    errors      = 0,
    -- Tanker detection, same numbers as the AAR module in missionstats' mission.lua:
    -- the attribute is type-static so it is cached per type, and the unit list is
    -- rebuilt every SCAN seconds instead of on every tick.
    SCAN        = 30,
    RANGE       = 100,
    tankers     = {},
    tanker_type = {},
    last_scan   = 0
}

local MAX_ROWS = 3000

local function round(value, digits)
    if value == nil then
        return 0
    end
    local factor = 10 ^ digits
    if value >= 0 then
        return math.floor(value * factor + 0.5) / factor
    end
    return math.ceil(value * factor - 0.5) / factor
end

-- --------------------------------------------------------------
-- tanker table
-- --------------------------------------------------------------
local function has_attribute(unit, attribute)
    local ok, has = pcall(function() return unit:hasAttribute(attribute) end)
    if ok and has ~= nil then
        return has
    end
    local desc = unit:getDesc()          -- modded units may not answer hasAttribute()
    return desc ~= nil and desc.attributes ~= nil and desc.attributes[attribute] == true
end

local function is_tanker(unit)
    local type_name = unit:getTypeName()
    local known = sampling.tanker_type[type_name]
    if known ~= nil then
        return known
    end
    local value = has_attribute(unit, 'Tankers') and true or false
    sampling.tanker_type[type_name] = value
    return value
end

local function scan_tankers()
    local list = {}
    for _, side in pairs({ coalition.side.RED, coalition.side.BLUE }) do
        local groups = coalition.getGroups(side, Group.Category.AIRPLANE)
        if groups then
            for _, group in pairs(groups) do
                local units = group:getUnits()
                if units then
                    for _, unit in pairs(units) do
                        if unit:isExist() and is_tanker(unit) then
                            list[#list + 1] = unit
                        end
                    end
                end
            end
        end
    end
    sampling.tankers, sampling.last_scan = list, timer.getTime()
end

local function on_tanker(unit)
    if #sampling.tankers == 0 then
        return 0
    end
    local p = unit:getPoint()
    local limit = sampling.RANGE * sampling.RANGE
    for _, tanker in ipairs(sampling.tankers) do
        if tanker ~= unit and tanker:isExist() then
            local q = tanker:getPoint()
            local dx, dy, dz = p.x - q.x, p.y - q.y, p.z - q.z
            if dx * dx + dy * dy + dz * dz <= limit then
                return 1
            end
        end
    end
    return 0
end

-- --------------------------------------------------------------
-- sampling
-- --------------------------------------------------------------
local function collect()
    local added = 0
    for _, side in pairs({ coalition.side.NEUTRAL, coalition.side.RED, coalition.side.BLUE }) do
        local units = coalition.getPlayerUnits(side)
        if units then
            for _, unit in pairs(units) do
                local player_name = unit:getPlayerName()
                if player_name and player_name ~= '' then
                    local pos = unit:getPoint()
                    local vel = unit:getVelocity()
                    if pos and vel then
                        local in_air = unit:inAir() and 1 or 0
                        sampling.rows[#sampling.rows + 1] = {
                            player_name,
                            unit:getTypeName(),
                            round(unit:getFuel() or 0, 4),
                            round(unit:getLife() or 0, 3),
                            round(pos.x, 1), round(pos.y, 1), round(pos.z, 1),
                            round(vel.x, 1), round(vel.y, 1), round(vel.z, 1),
                            unit:getID(),                         -- 11: changes on respawn / slot change
                            in_air,                               -- 12: 0 = on the ground
                            in_air == 1 and on_tanker(unit) or 0   -- 13: 1 = within RANGE of a tanker
                        }
                        added = added + 1
                    end
                end
            end
        end
    end
    return added
end

local function flush(now)
    if #sampling.rows == 0 then
        return
    end
    dcsbot.sendBotTable({
        command = 'acSamples',
        t       = round(now, 3),
        hz      = sampling.hz,
        rows    = sampling.rows
    })
    sampling.rows = {}
end

local function tick()
    if not sampling.active then
        return nil
    end
    local now = timer.getTime()
    if now - sampling.last_scan > sampling.SCAN then
        local ok, err = pcall(scan_tankers)
        if not ok then
            env.warning('DCSServerBot - Anticheat: tanker scan error: ' .. tostring(err))
            sampling.last_scan = now
        end
    end
    local ok, err = pcall(collect)
    if not ok then
        sampling.errors = sampling.errors + 1
        if sampling.errors % 20 == 1 then
            env.warning('DCSServerBot - Anticheat: sampling error: ' .. tostring(err))
        end
    end
    if #sampling.rows >= MAX_ROWS or (now - sampling.last_flush) >= sampling.flush_s then
        flush(now)
        sampling.last_flush = now
    end
    return now + 1 / sampling.hz
end

function dcsbot.startSampling(json)
    sampling.hz      = tonumber(json and json.hz) or sampling.hz
    sampling.flush_s = tonumber(json and json.flush_s) or sampling.flush_s
    sampling.rows    = {}
    sampling.active  = true
    sampling.last_flush = timer.getTime()
    sampling.last_scan  = timer.getTime() - sampling.SCAN - 1   -- the first tick rebuilds the list
    if sampling.timer_id then
        timer.removeFunction(sampling.timer_id)
    end
    sampling.timer_id = timer.scheduleFunction(tick, {}, timer.getTime() + 1 / sampling.hz)
    env.info('DCSServerBot - Anticheat: sampling started at ' .. tostring(sampling.hz) .. ' Hz')
end

function dcsbot.stopSampling()
    sampling.active = false
    if sampling.timer_id then
        timer.removeFunction(sampling.timer_id)
        sampling.timer_id = nil
    end
    sampling.rows    = {}
    sampling.tankers = {}
    env.info('DCSServerBot - Anticheat: sampling stopped')
end
