local base   = _G
dcsbot       = base.dcsbot

-- Samples every player aircraft in the mission and ships compact frames to the bot.
-- This file runs in the mission scripting environment; start/stop arrive from
-- commands.lua through a_do_script.
local sampling = {
    active      = false,
    hz          = 5,
    flush_s     = 1,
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
    last_scan   = 0,
    player_units      = {},
    last_player_scan  = nil,
    -- Aircraft descriptor limits (speedMax/speedMax0/speedMax10K/NyMax/NyMin) cached once per
    -- type; only types not yet sent are queued in limits_pending for the next flush.
    aircraft_limits   = {},
    limits_pending    = {},
    -- Initial hit points (unit:getLife0()) cached once per type and shipped in life0_pending.
    aircraft_life0    = {},
    life0_pending     = {},
    -- Diagnostic ammo probe: sampled at most once per ammo_interval and shipped only on change.
    -- Unlimited-weapons ammo snapshots: sampled every ammo_sample_s and shipped as a top-level
    -- ammo array carrying the full loadout of every sampled player.
    -- Diagnostic timing probe: tick and flush durations logged at INFO once per minute.
    probe         = { ammo = false, timing = false },
    ammo_interval = 1.0,
    last_ammo     = 0,
    ammo_sig      = {},
    ammo_sample_s = 2.0,
    last_ammo_sample = 0,
    ammo_pending  = {},
    ammo_pending_index = {},
    -- DCS Group.Category per unit type name (false when the descriptor does not answer); the
    -- ammo snapshot carries it so the bot can exempt ground units from the ammo check.
    unit_category = {},
    timing        = {
        last_log    = 0,
        tick_max    = 0, tick_sum = 0, tick_count = 0,
        flush_max   = 0, flush_sum = 0, flush_count = 0
    }
}

local MAX_ROWS = 3000
local TIMING_LOG_S = 60
-- Not every DCS build exposes coalition.getPlayerUnits; false scans groups for player units.
local HAS_PLAYER_UNITS = type(coalition.getPlayerUnits) == 'function'
local PLAYER_SCAN_S = 2.0

local ROUND_FACTOR = { [1] = 10, [3] = 1000, [4] = 10000 }

local function round(value, digits)
    if value == nil then
        return 0
    end
    local factor = ROUND_FACTOR[digits] or 10 ^ digits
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

-- Built once per tick: existing tankers and their cached positions.
local function tanker_points()
    local points = {}
    for _, tanker in ipairs(sampling.tankers) do
        if tanker:isExist() then
            local q = tanker:getPoint()
            if q then
                points[#points + 1] = { tanker = tanker, q = q }
            end
        end
    end
    return points
end

-- Appends *unit* to *list* unless its identity was already seen. Identity is the DCS
-- unit id, or the unit reference itself when getID is missing or answers 0.
local function add_player_unit(list, seen, unit)
    local ok, uid = pcall(unit.getID, unit)
    local key = unit
    if ok and uid ~= nil and uid ~= 0 then
        key = uid
    end
    if not seen[key] then
        seen[key] = true
        list[#list + 1] = unit
    end
end

-- Fallback when getPlayerUnits is missing: scan aircraft groups and keep units with a player name.
local function scan_player_units(now)
    local list = {}
    local seen = {}
    for _, side in pairs({ coalition.side.NEUTRAL, coalition.side.RED, coalition.side.BLUE }) do
        for _, category in pairs({ Group.Category.AIRPLANE, Group.Category.HELICOPTER }) do
            local groups = coalition.getGroups(side, category)
            if groups then
                for _, group in pairs(groups) do
                    local units = group:getUnits()
                    if units then
                        for _, unit in pairs(units) do
                            local pname = unit:getPlayerName()
                            if pname and pname ~= '' then
                                add_player_unit(list, seen, unit)
                            end
                        end
                    end
                end
            end
        end
    end
    sampling.player_units, sampling.last_player_scan = list, now
    return list
end

-- Player units for this tick: the engine call when available, otherwise the cached group scan.
-- A unit returned by more than one side query (or listed twice in one) appears once.
local function player_units(now)
    if HAS_PLAYER_UNITS then
        local list = {}
        local seen = {}
        for _, side in pairs({ coalition.side.NEUTRAL, coalition.side.RED, coalition.side.BLUE }) do
            local units = coalition.getPlayerUnits(side)
            if units then
                for _, unit in pairs(units) do
                    add_player_unit(list, seen, unit)
                end
            end
        end
        return list
    end
    if sampling.last_player_scan == nil
            or (now - sampling.last_player_scan) >= PLAYER_SCAN_S then
        scan_player_units(now)
    end
    local list = {}
    local seen = {}
    for _, unit in ipairs(sampling.player_units) do
        if unit:isExist() then
            add_player_unit(list, seen, unit)
        end
    end
    return list
end

-- p is the caller's getPoint() result; points is the per-tick tanker_points() list.
local function on_tanker(unit, p, points)
    if not p or #points == 0 then
        return 0
    end
    local limit = sampling.RANGE * sampling.RANGE
    for _, entry in ipairs(points) do
        if entry.tanker ~= unit then
            local q = entry.q
            local dx, dy, dz = p.x - q.x, p.y - q.y, p.z - q.z
            if dx * dx + dy * dy + dz * dz <= limit then
                return 1
            end
        end
    end
    return 0
end

local LIMIT_FIELDS = { 'speedMax', 'speedMax0', 'speedMax10K', 'NyMax', 'NyMin' }

-- Reads the DCS aircraft descriptor limits once per type name; a failing getDesc is
-- cached as empty so the unit is never sampled again for limits.
local function read_limits(unit, type_name)
    if type_name == nil or type_name == '' or sampling.aircraft_limits[type_name] ~= nil then
        return
    end
    local limits = {}
    local any = false
    local ok, desc = pcall(function() return unit:getDesc() end)
    if ok and type(desc) == 'table' then
        for _, field in ipairs(LIMIT_FIELDS) do
            local value = desc[field]
            if type(value) == 'number' then
                limits[field] = value
                any = true
            end
        end
    end
    sampling.aircraft_limits[type_name] = limits
    if any then
        sampling.limits_pending[type_name] = limits
    end
end

-- Reads the unit's initial hit points once per type name; a failing getLife0 is cached as 0
-- and never shipped, so the bot skips damage computation for that type.
local function read_life0(unit, type_name)
    if type_name == nil or type_name == '' or sampling.aircraft_life0[type_name] ~= nil then
        return
    end
    local value = 0
    local ok, life0 = pcall(function() return unit:getLife0() end)
    if ok and type(life0) == 'number' and life0 > 0 then
        value = life0
    end
    sampling.aircraft_life0[type_name] = value
    if value > 0 then
        sampling.life0_pending[type_name] = round(value, 3)
    end
end

local function read_ammo(unit)
    local ok, ammo = pcall(function() return unit:getAmmo() end)
    if not ok or not ammo then
        return nil
    end
    local list = {}
    for _, entry in ipairs(ammo) do
        local desc = entry.desc or {}
        if desc.typeName then
            list[#list + 1] = {
                typeName    = desc.typeName,
                category    = desc.category or -1,
                count       = entry.count or 0,
                displayName = desc.displayName or ''
            }
        end
    end
    table.sort(list, function(a, b) return a.typeName < b.typeName end)
    return list
end

-- DCS Group.Category of a unit type (0 airplane, 1 helicopter, anything else is a ground, ship
-- or train unit), cached per type name; nil when the descriptor does not answer.
local function read_unit_category(unit, type_name)
    if type_name == nil or type_name == '' then
        return nil
    end
    local known = sampling.unit_category[type_name]
    if known ~= nil then
        if known == false then
            return nil
        end
        return known
    end
    local value = false
    local ok, desc = pcall(function() return unit:getDesc() end)
    if ok and type(desc) == 'table' and type(desc.category) == 'number' then
        value = desc.category
    end
    sampling.unit_category[type_name] = value
    if value == false then
        return nil
    end
    return value
end

local function ammo_signature(list)
    local parts = {}
    for _, item in ipairs(list) do
        parts[#parts + 1] = item.typeName .. ':' .. tostring(item.category) .. '=' .. tostring(item.count)
    end
    return table.concat(parts, '|')
end

-- Full ammo snapshot list for one player: the sorted loadout without display names.
local function ammo_snapshot_list(ammo)
    local list = {}
    for _, item in ipairs(ammo) do
        list[#list + 1] = {
            typeName = item.typeName,
            category = item.category,
            count    = item.count
        }
    end
    return list
end

-- --------------------------------------------------------------
-- sampling
-- --------------------------------------------------------------
local function collect(now)
    local sample_probe_ammo = sampling.probe.ammo
        and (now - sampling.last_ammo) >= sampling.ammo_interval
    if sample_probe_ammo then
        sampling.last_ammo = now
    end
    local sample_ammo_snap = (now - sampling.last_ammo_sample) >= sampling.ammo_sample_s
    if sample_ammo_snap then
        sampling.last_ammo_sample = now
    end
    local next_signatures = {}
    local added = 0
    local tankers = tanker_points()
    for _, unit in pairs(player_units(now)) do
        local player_name = unit:getPlayerName()
        if player_name and player_name ~= '' then
            local pos = unit:getPoint()
            local vel = unit:getVelocity()
            if pos and vel then
                local in_air = unit:inAir() and 1 or 0
                local uid = unit:getID()
                local type_name = unit:getTypeName()
                read_limits(unit, type_name)
                read_life0(unit, type_name)
                local row = {
                    player_name,
                    type_name,
                    round(unit:getFuel() or 0, 4),
                    round(unit:getLife() or 0, 3),
                    round(pos.x, 1), round(pos.y, 1), round(pos.z, 1),
                    round(vel.x, 1), round(vel.y, 1), round(vel.z, 1),
                    uid,                                  -- 11: changes on respawn / slot change
                    in_air,                               -- 12: 0 = on the ground
                    in_air == 1 and on_tanker(unit, pos, tankers) or 0   -- 13: 1 = within RANGE of a tanker
                }
                local ammo
                if sample_probe_ammo or sample_ammo_snap then
                    ammo = read_ammo(unit)
                end
                if sample_probe_ammo and ammo then
                    local key = player_name .. '#' .. tostring(uid)
                    local signature = ammo_signature(ammo)
                    next_signatures[key] = signature
                    if sampling.ammo_sig[key] ~= signature then
                        row[14] = ammo                    -- 14: diagnostic ammo list, present on change only
                    end
                end
                if sample_ammo_snap and ammo then
                    local ammo_key = uid
                    if ammo_key == nil or ammo_key == 0 then
                        ammo_key = player_name .. '#' .. tostring(type_name)
                    end
                    local entry = {
                        name   = player_name,
                        uid    = uid,
                        in_air = in_air,
                        list   = ammo_snapshot_list(ammo)
                    }
                    local category = read_unit_category(unit, type_name)
                    if category ~= nil then
                        entry.unit_category = category
                    end
                    local index = sampling.ammo_pending_index[ammo_key]
                    if index then
                        sampling.ammo_pending[index] = entry
                    else
                        sampling.ammo_pending[#sampling.ammo_pending + 1] = entry
                        sampling.ammo_pending_index[ammo_key] = #sampling.ammo_pending
                    end
                end
                sampling.rows[#sampling.rows + 1] = row
                added = added + 1
            end
        end
    end
    if sample_probe_ammo then
        sampling.ammo_sig = next_signatures
    end
    return added
end

local function flush(now)
    if #sampling.rows == 0 and #sampling.ammo_pending == 0 then
        return
    end
    local message = {
        command = 'acSamples',
        t       = round(now, 3),
        hz      = sampling.hz,
        rows    = sampling.rows
    }
    if #sampling.ammo_pending > 0 then
        message.ammo = sampling.ammo_pending
    end
    if next(sampling.limits_pending) ~= nil then
        message.limits = sampling.limits_pending
        sampling.limits_pending = {}
    end
    if next(sampling.life0_pending) ~= nil then
        message.life0 = sampling.life0_pending
        sampling.life0_pending = {}
    end
    dcsbot.sendBotTable(message)
    sampling.rows = {}
    sampling.ammo_pending = {}
    sampling.ammo_pending_index = {}
end

local function log_timing(now)
    local tm = sampling.timing
    local tick_avg = tm.tick_count > 0 and tm.tick_sum / tm.tick_count or 0
    local flush_avg = tm.flush_count > 0 and tm.flush_sum / tm.flush_count or 0
    env.info(string.format(
        'DCSServerBot - Anticheat timing: tick max %.3f ms avg %.3f ms, flush max %.3f ms avg %.3f ms (%d ticks)',
        tm.tick_max, tick_avg, tm.flush_max, flush_avg, tm.tick_count))
    tm.last_log = now
    tm.tick_max, tm.tick_sum, tm.tick_count = 0, 0, 0
    tm.flush_max, tm.flush_sum, tm.flush_count = 0, 0, 0
end

-- True when any task/action nested under *node* is SetImmortal with value = true.
local function has_immortal_action(node, depth, seen)
    if type(node) ~= 'table' or depth > 32 or seen[node] then
        return false
    end
    seen[node] = true
    if node.id == 'SetImmortal' then
        return type(node.params) == 'table' and node.params.value == true
    end
    for _, value in pairs(node) do
        if type(value) == 'table' and has_immortal_action(value, depth + 1, seen) then
            return true
        end
    end
    return false
end

-- Mission exemptions from the mission table: forcedOptions switches and the names of every
-- group and unit carrying a SetImmortal action. Unreadable parts are skipped silently.
local function collect_exemptions()
    local exemptions = {
        immortal = false,
        unlimited_fuel = false,
        unlimited_weapons = false,
        immortal_units = {}
    }
    local mission = env.mission
    if type(mission) ~= 'table' then
        return exemptions
    end
    local forced = mission.forcedOptions
    if type(forced) == 'table' then
        exemptions.immortal = forced.immortal == true
        exemptions.unlimited_fuel = forced.fuel == true
        exemptions.unlimited_weapons = forced.weapons == true
    end
    local listed = {}
    local function add(name)
        if type(name) == 'string' and name ~= '' and not listed[name] then
            listed[name] = true
            exemptions.immortal_units[#exemptions.immortal_units + 1] = name
        end
    end
    local coalition = mission.coalition
    if type(coalition) ~= 'table' then
        return exemptions
    end
    for _, coa in pairs(coalition) do
        local countries = type(coa) == 'table' and coa.country or nil
        if type(countries) == 'table' then
            for _, country in pairs(countries) do
                if type(country) == 'table' then
                    for _, category in ipairs({ 'plane', 'helicopter', 'vehicle', 'ship' }) do
                        local bucket = country[category]
                        local groups = type(bucket) == 'table' and bucket.group or nil
                        if type(groups) == 'table' then
                            for _, group in pairs(groups) do
                                if type(group) == 'table'
                                        and has_immortal_action(group, 0, {}) then
                                    add(group.name)
                                    if type(group.units) == 'table' then
                                        for _, unit in pairs(group.units) do
                                            if type(unit) == 'table' then
                                                add(unit.name)
                                            end
                                        end
                                    end
                                end
                            end
                        end
                    end
                end
            end
        end
    end
    return exemptions
end

local function send_exemptions()
    local ok, exemptions = pcall(collect_exemptions)
    if not ok or type(exemptions) ~= 'table' then
        return
    end
    exemptions.command = 'acExemptions'
    pcall(dcsbot.sendBotTable, exemptions)
end

local function tick()
    if not sampling.active then
        return nil
    end
    local now = timer.getTime()
    local next_time = now + 1 / sampling.hz
    local timing_on = sampling.probe.timing
    local t_start
    if timing_on then
        t_start = timer.getTime()
    end
    if now - sampling.last_scan > sampling.SCAN then
        local ok, err = pcall(scan_tankers)
        if not ok then
            env.warning('DCSServerBot - Anticheat: tanker scan error: ' .. tostring(err))
            sampling.last_scan = now
        end
    end
    local ok, err = pcall(collect, now)
    if not ok then
        sampling.errors = sampling.errors + 1
        if sampling.errors % 20 == 1 then
            env.warning('DCSServerBot - Anticheat: sampling error: ' .. tostring(err))
        end
    end
    local due = #sampling.rows >= MAX_ROWS or (now - sampling.last_flush) >= sampling.flush_s
    local flush_ms = 0
    if due then
        local f_start
        if timing_on then
            f_start = timer.getTime()
        end
        local flush_ok, flush_err = pcall(flush, now)
        if not flush_ok then
            env.warning('DCSServerBot - Anticheat: flush error: ' .. tostring(flush_err))
        end
        if timing_on and f_start then
            flush_ms = (timer.getTime() - f_start) * 1000
        end
        sampling.last_flush = now
    end
    if timing_on then
        local tick_ms = (timer.getTime() - t_start) * 1000
        local tm = sampling.timing
        tm.tick_count = tm.tick_count + 1
        tm.tick_sum = tm.tick_sum + tick_ms
        if tick_ms > tm.tick_max then
            tm.tick_max = tick_ms
        end
        if due then
            tm.flush_count = tm.flush_count + 1
            tm.flush_sum = tm.flush_sum + flush_ms
            if flush_ms > tm.flush_max then
                tm.flush_max = flush_ms
            end
        end
        if now - tm.last_log >= TIMING_LOG_S then
            log_timing(now)
        end
    end
    return next_time
end

function dcsbot.startSampling(json)
    sampling.hz      = tonumber(json and json.hz) or sampling.hz
    sampling.flush_s = tonumber(json and json.flush_s) or sampling.flush_s
    local ammo_sample_s = tonumber(json and json.ammo_sample_seconds) or sampling.ammo_sample_s
    if ammo_sample_s < 0.5 then
        ammo_sample_s = 0.5
    elseif ammo_sample_s > 30 then
        ammo_sample_s = 30
    end
    sampling.ammo_sample_s = ammo_sample_s
    local probe_ammo = false
    if json and json.probe_ammo == true then
        probe_ammo = true
    elseif json and type(json.probe) == 'table' and json.probe.ammo == true then
        probe_ammo = true
    end
    sampling.probe.ammo = probe_ammo
    local probe_timing = false
    if json and json.probe_timing == true then
        probe_timing = true
    elseif json and type(json.probe) == 'table' and json.probe.timing == true then
        probe_timing = true
    end
    sampling.probe.timing = probe_timing
    sampling.timing = {
        last_log    = timer.getTime(),
        tick_max    = 0, tick_sum = 0, tick_count = 0,
        flush_max   = 0, flush_sum = 0, flush_count = 0
    }
    sampling.ammo_sig   = {}
    sampling.last_ammo  = timer.getTime() - sampling.ammo_interval
    sampling.ammo_pending = {}
    sampling.ammo_pending_index = {}
    sampling.last_ammo_sample = timer.getTime() - sampling.ammo_sample_s
    sampling.rows    = {}
    sampling.active  = true
    sampling.last_flush = timer.getTime()
    sampling.last_scan  = timer.getTime() - sampling.SCAN - 1   -- the first tick rebuilds the list
    sampling.player_units     = {}
    sampling.last_player_scan = nil
    sampling.aircraft_limits  = {}
    sampling.limits_pending   = {}
    sampling.aircraft_life0   = {}
    sampling.life0_pending    = {}
    sampling.unit_category    = {}
    if sampling.timer_id then
        timer.removeFunction(sampling.timer_id)
    end
    sampling.timer_id = timer.scheduleFunction(tick, {}, timer.getTime() + 1 / sampling.hz)
    send_exemptions()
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
    sampling.player_units     = {}
    sampling.last_player_scan = nil
    sampling.aircraft_limits  = {}
    sampling.limits_pending   = {}
    sampling.aircraft_life0   = {}
    sampling.life0_pending    = {}
    sampling.ammo_sig = {}
    sampling.ammo_pending = {}
    sampling.ammo_pending_index = {}
    env.info('DCSServerBot - Anticheat: sampling stopped')
end
