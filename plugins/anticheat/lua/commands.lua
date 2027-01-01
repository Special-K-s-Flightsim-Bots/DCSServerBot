local base   = _G
local utils  = base.require("DCSServerBotUtils")
local dcsbot = base.dcsbot

-- Hook environment: commands the bot reaches with send_to_dcs(). Each one is forwarded into
-- the mission scripting environment, where the sampler lives.

-- --------------------------------------------------------------
-- DCS warehouse / loadout diagnostic probe
-- Runs in this hook environment, where the ME database API sits on the globals
-- (get_all_available_resource_for_warehouse, Objects, get_weapon_display_name_by_clsid...).
-- Runs once per mission, every call pcall-guarded; a failure never affects sampling.
-- --------------------------------------------------------------
local DCS_PROBE_CLSIDS = {
    '{51F9AAE5-964F-4D21-83FB-502E3BFE5F8A}',
    '{B4C01D60-A8A3-4237-BD72-CA7655BC0FE9}'
}
local DCS_PROBE_KNOWN_FUNCTIONS = {
    get_weapon_display_name_by_clsid      = true,
    get_weapon_and_count_from_launcher    = true,
    get_all_available_resource_for_warehouse = true
}
local DCS_PROBE_FUNCTION_LIMIT = 12
local probe_mission_key = false

local function probe_log(message)
    pcall(function()
        log.write('DCSServerBot', log.INFO, message)
    end)
end

local function probe_fmt(value, depth)
    local kind = type(value)
    if kind == 'string' then
        if #value > 200 then
            return string.format('%q', value:sub(1, 200) .. '...')
        end
        return string.format('%q', value)
    elseif kind == 'number' or kind == 'boolean' or kind == 'nil' then
        return tostring(value)
    elseif kind == 'table' then
        if (depth or 0) >= 2 then
            return '<table>'
        end
        local parts, shown, total = {}, 0, 0
        local ok = pcall(function()
            for _ in pairs(value) do
                total = total + 1
            end
        end)
        if not ok then
            return '<table>'
        end
        pcall(function()
            for k, v in pairs(value) do
                if shown >= 6 then
                    return
                end
                shown = shown + 1
                parts[#parts + 1] = tostring(k) .. '=' .. probe_fmt(v, (depth or 0) + 1)
            end
        end)
        local text = '{' .. table.concat(parts, ', ') .. '}'
        if total > shown then
            text = text .. string.format(' (+%d more)', total - shown)
        end
        return text
    end
    return '<' .. kind .. '>'
end

-- The DCS database API sits as globals on the hook _G; a build exposing a `base` table is
-- scanned through it.
local function probe_base_table()
    local ok, b = pcall(function() return rawget(_G, 'base') end)
    if ok and type(b) == 'table' then
        return b
    end
    if type(_G) == 'table' then
        return _G
    end
    return nil
end

-- Plain keys of base plus the enumerable names of metatable.__index.
local function probe_base_scan(b)
    local names, seen, kinds = {}, {}, {}
    local function record(k, v)
        if type(k) ~= 'string' or seen[k] then
            return
        end
        seen[k] = true
        names[#names + 1] = k
        kinds[k] = type(v)
    end
    pcall(function()
        for k, v in pairs(b) do
            record(k, v)
        end
    end)
    local index_kind = 'none'
    local mt_ok, mt = pcall(function() return getmetatable(b) end)
    if mt_ok and type(mt) == 'table' then
        local idx = mt.__index
        if type(idx) == 'table' then
            index_kind = 'table'
            pcall(function()
                for k, v in pairs(idx) do
                    record(k, v)
                end
            end)
        elseif type(idx) == 'function' then
            index_kind = 'function'
        end
    end
    table.sort(names)
    local lines, functions = {}, {}
    for _, name in ipairs(names) do
        lines[#lines + 1] = name .. ':' .. kinds[name]
        if kinds[name] == 'function' then
            functions[#functions + 1] = name
        end
    end
    return lines, functions, index_kind
end

-- get_all_available_resource_for_warehouse(): compact wsType -> wsTypeStr map plus counts.
local function probe_warehouse(b)
    local call_ok, res = pcall(function() return b.get_all_available_resource_for_warehouse() end)
    if not call_ok then
        return nil, { 'warehouse call failed: ' .. tostring(res) }
    end
    if type(res) ~= 'table' then
        return nil, { 'warehouse returned ' .. type(res) }
    end
    local weapons, count, samples = {}, 0, {}
    local scan_ok, scan_err = pcall(function()
        for _, entry in pairs(res.weaponsList or {}) do
            if type(entry) == 'table' then
                count = count + 1
                local ws_type, ws_str = entry.wsType, entry.wsTypeStr
                if ws_type ~= nil and type(ws_str) == 'string' and ws_str ~= '' then
                    weapons[tostring(ws_type)] = ws_str
                end
                if #samples < 5 then
                    samples[#samples + 1] = tostring(ws_type) .. '=' .. tostring(ws_str)
                end
            end
        end
    end)
    if not scan_ok then
        return nil, { 'weaponsList scan failed: ' .. tostring(scan_err) }
    end
    local objects = b.Objects
    if type(objects) ~= 'table' then
        objects = nil
    end
    local aircraft_count, aircraft_typed, aircraft_samples = 0, 0, {}
    pcall(function()
        for key, entry in pairs(res.aircraft_combined or {}) do
            aircraft_count = aircraft_count + 1
            local obj = objects and objects[key] or nil
            local type_name = type(obj) == 'table' and obj.type or nil
            if type(type_name) == 'string' and type_name ~= '' then
                aircraft_typed = aircraft_typed + 1
            end
            if aircraft_count <= 5 then
                local label = type(entry) == 'table' and entry.DisplayName or nil
                if not label and type(obj) == 'table' then
                    label = obj.DisplayName
                end
                aircraft_samples[#aircraft_samples + 1] = tostring(type_name or '?')
                    .. '=' .. tostring(label or '?')
            end
        end
    end)
    return {
        weapons = weapons,
        weapon_count = count,
        samples = samples,
        aircraft_count = aircraft_count,
        aircraft_with_type = aircraft_typed,
        aircraft_samples = aircraft_samples
    }, nil
end

local function probe_clsid_calls(b)
    local lines = {}
    for _, clsid in ipairs(DCS_PROBE_CLSIDS) do
        for _, fn_name in ipairs({ 'get_weapon_display_name_by_clsid',
                                   'get_weapon_and_count_from_launcher' }) do
            local name_ok, fn = pcall(function() return b[fn_name] end)
            if not name_ok then
                lines[#lines + 1] = fn_name .. '(' .. clsid .. '): lookup error ' .. tostring(fn)
            elseif type(fn) ~= 'function' then
                lines[#lines + 1] = fn_name .. '(' .. clsid .. '): missing'
            else
                local ok, result = pcall(fn, clsid)
                if ok then
                    lines[#lines + 1] = fn_name .. '(' .. clsid .. ')=' .. probe_fmt(result, 0)
                else
                    lines[#lines + 1] = fn_name .. '(' .. clsid .. '): error ' .. tostring(result)
                end
            end
        end
    end
    return lines
end

-- Calls every other weapon/launcher/loadout-looking base function with each probe CLSID.
local function probe_weapon_functions(b, functions)
    local lines, tried = {}, 0
    for _, name in ipairs(functions) do
        if tried >= DCS_PROBE_FUNCTION_LIMIT then
            break
        end
        local lower = name:lower()
        if not DCS_PROBE_KNOWN_FUNCTIONS[name]
                and (lower:find('weapon', 1, true) or lower:find('launcher', 1, true)
                     or lower:find('clsid', 1, true) or lower:find('warehouse', 1, true)
                     or lower:find('payload', 1, true) or lower:find('station', 1, true)
                     or lower:find('loadout', 1, true)) then
            tried = tried + 1
            local name_ok, fn = pcall(function() return b[name] end)
            if name_ok and type(fn) == 'function' then
                for _, clsid in ipairs(DCS_PROBE_CLSIDS) do
                    local ok, result = pcall(fn, clsid)
                    if ok then
                        lines[#lines + 1] = name .. '(' .. clsid .. ')=' .. probe_fmt(result, 0)
                    else
                        lines[#lines + 1] = name .. '(' .. clsid .. '): error ' .. tostring(result)
                    end
                end
            end
        end
    end
    return lines
end

local function run_dcs_probe()
    local b = probe_base_table()
    if b == nil then
        probe_log('DCSServerBot - Anticheat probe: base table unavailable')
        return
    end
    local base_lines, functions, index_kind = probe_base_scan(b)
    probe_log('DCSServerBot - Anticheat probe base keys (' .. #base_lines
        .. '): ' .. table.concat(base_lines, ','))
    probe_log('DCSServerBot - Anticheat probe base __index: ' .. tostring(index_kind))
    local message = {
        command = 'acDcsWeapons',
        probe_env = 'hook',
        base_keys = base_lines,
        base_index = index_kind
    }
    local warehouse, warehouse_errors = probe_warehouse(b)
    if warehouse then
        probe_log(string.format(
            'DCSServerBot - Anticheat probe warehouse: %d weapons, %d aircraft, '
                .. '%d aircraft with type, samples=%s',
            warehouse.weapon_count, warehouse.aircraft_count,
            warehouse.aircraft_with_type, table.concat(warehouse.samples, ',')))
        message.weapons = warehouse.weapons
        message.weapon_count = warehouse.weapon_count
        message.aircraft_count = warehouse.aircraft_count
        message.aircraft_with_type = warehouse.aircraft_with_type
        message.samples = warehouse.samples
        message.aircraft_samples = warehouse.aircraft_samples
    else
        probe_log('DCSServerBot - Anticheat probe warehouse: '
            .. table.concat(warehouse_errors or { 'failed' }, '; '))
    end
    local clsid_lines = probe_clsid_calls(b)
    for _, line in ipairs(clsid_lines) do
        probe_log('DCSServerBot - Anticheat probe clsid: ' .. line)
    end
    message.clsid_probe = clsid_lines
    local function_lines = probe_weapon_functions(b, functions)
    for _, line in ipairs(function_lines) do
        probe_log('DCSServerBot - Anticheat probe base function: ' .. line)
    end
    message.weapon_probe = function_lines
    local send_ok, send_err = pcall(utils.sendBotTable, message)
    if not send_ok then
        probe_log('DCSServerBot - Anticheat probe: send failed: ' .. tostring(send_err))
    end
end

-- Mission identity for the guard: the probe runs once per mission DCS load.
local function current_mission_key()
    local ok, name = pcall(function() return Sim.getMissionName() end)
    if ok and type(name) == 'string' and name ~= '' then
        return name
    end
    return true
end

local function probe_once()
    local key = current_mission_key()
    if probe_mission_key == key then
        return
    end
    probe_mission_key = key
    local ok, err = pcall(run_dcs_probe)
    if not ok then
        probe_log('DCSServerBot - Anticheat probe failed: ' .. tostring(err))
    end
end

-- --------------------------------------------------------------
-- Runtime CLSID -> wsType resolution
-- Called from the bot with the unresolved CLSIDs stored in the allowlist cache; each
-- CLSID is queried once per mission through get_weapon_and_count_from_launcher().
-- --------------------------------------------------------------
local DCS_CLSID_BATCH_LIMIT = 500
local clsid_resolution = { mission = nil, resolved = {} }

local function mission_clsid_cache()
    local key = current_mission_key()
    if clsid_resolution.mission ~= key then
        clsid_resolution.mission = key
        clsid_resolution.resolved = {}
    end
    return clsid_resolution.resolved
end

-- Finds the numeric wsType tuple (weapon type 4, category, subcategory, name code).
local function clsid_ws_tuple(value, depth)
    if depth > 2 or type(value) ~= 'table' then
        return nil
    end
    local a, b, c, d = value[1], value[2], value[3], value[4]
    if type(a) == 'number' and type(b) == 'number'
            and type(c) == 'number' and type(d) == 'number' and a == 4 then
        return { a, b, c, d }
    end
    for _, candidate in ipairs({ value.wsType, value.wsTypeOfWeapon, value[1] }) do
        if type(candidate) == 'table' then
            local found = clsid_ws_tuple(candidate, depth + 1)
            if found then
                return found
            end
        end
    end
    local ok, scanned = pcall(function()
        for _, candidate in pairs(value) do
            if type(candidate) == 'table' then
                local found = clsid_ws_tuple(candidate, depth + 1)
                if found then
                    return found
                end
            end
        end
    end)
    if ok and type(scanned) == 'table' then
        return scanned
    end
    return nil
end

local function resolve_clsid_batch(b, clsids)
    local cache = mission_clsid_cache()
    local ws_types = {}
    local requested, resolved_count = 0, 0
    local fn_ok, fn = pcall(function() return b.get_weapon_and_count_from_launcher end)
    if not fn_ok or type(fn) ~= 'function' then
        return ws_types, 0, 0, 'get_weapon_and_count_from_launcher unavailable'
    end
    for _, clsid in ipairs(clsids) do
        if requested >= DCS_CLSID_BATCH_LIMIT then
            break
        end
        if type(clsid) == 'string' and clsid ~= '' then
            requested = requested + 1
            local tuple = cache[clsid]
            if not tuple then
                local ok, result = pcall(fn, clsid)
                if ok then
                    tuple = clsid_ws_tuple(result, 0)
                    if tuple then
                        cache[clsid] = tuple
                    end
                end
            end
            if tuple then
                ws_types[clsid] = tuple
                resolved_count = resolved_count + 1
            end
        end
    end
    return ws_types, requested, resolved_count, nil
end

function dcsbot.acResolveClsids(json)
    local clsids = {}
    if type(json) == 'table' and type(json.clsids) == 'table' then
        clsids = json.clsids
    end
    local b = probe_base_table()
    if b == nil then
        probe_log('DCSServerBot - Anticheat runtime CLSIDs: base table unavailable')
        return
    end
    local ok, ws_types, requested, resolved_count, err =
        pcall(resolve_clsid_batch, b, clsids)
    if not ok then
        probe_log('DCSServerBot - Anticheat runtime CLSIDs failed: ' .. tostring(ws_types))
        return
    end
    if err then
        probe_log('DCSServerBot - Anticheat runtime CLSIDs: ' .. err)
    end
    local message = {
        command = 'acClsidWeapons',
        probe_env = 'hook',
        batch_id = type(json) == 'table' and json.batch_id or nil,
        requested = requested,
        resolved = resolved_count,
        ws_types = ws_types
    }
    local send_ok, send_err = pcall(utils.sendBotTable, message)
    if not send_ok then
        probe_log('DCSServerBot - Anticheat runtime CLSIDs send failed: '
            .. tostring(send_err))
    end
    probe_log(string.format(
        'DCSServerBot - Anticheat runtime CLSIDs: resolved %d of %d',
        resolved_count, requested))
end

-- --------------------------------------------------------------
-- Station allowed CLSIDs from the DCS unit database
-- The hook globals expose the engine's own unit database (db.Units.<class>.<group>[..]),
-- whose Pylons[].Launchers[].CLSID lists every store each station accepts. That list is the
-- complete per-aircraft allowlist; the MissionEditor presets are rearm menus only.
-- Read once per DCS process and answered in chunks that fit one bot message.
-- --------------------------------------------------------------
local STATION_CHUNK_CLSIDS = 600
local station_cache = nil

local function station_db()
    local ok, db = pcall(function() return rawget(_G, 'db') end)
    if ok and type(db) == 'table' then
        return db
    end
    local base = probe_base_table()
    if type(base) == 'table' then
        local ok_base, found = pcall(function() return base.db end)
        if ok_base and type(found) == 'table' then
            return found
        end
    end
    return nil
end

local function add_station_clsids(entry, found)
    pcall(function()
        for _, station in pairs(entry.Pylons) do
            if type(station) == 'table' and type(station.Launchers) == 'table' then
                for _, launcher in pairs(station.Launchers) do
                    if type(launcher) == 'table' then
                        local clsid = launcher.CLSID
                        if type(clsid) == 'string' and clsid ~= '' then
                            found[clsid] = true
                        end
                    end
                end
            end
        end
    end)
end

local function read_station_map()
    if station_cache ~= nil then
        return station_cache
    end
    local db = station_db()
    if db == nil then
        return nil
    end
    local found = {}
    local ok = pcall(function()
        local units = db.Units
        if type(units) ~= 'table' then
            return
        end
        for _, category in pairs(units) do
            if type(category) == 'table' then
                for _, group in pairs(category) do
                    if type(group) == 'table' then
                        for _, entry in pairs(group) do
                            if type(entry) == 'table' and type(entry.type) == 'string'
                                    and entry.type ~= '' and type(entry.Pylons) == 'table' then
                                local clsids = found[entry.type]
                                if clsids == nil then
                                    clsids = {}
                                    found[entry.type] = clsids
                                end
                                add_station_clsids(entry, clsids)
                            end
                        end
                    end
                end
            end
        end
    end)
    if not ok then
        return nil
    end
    local result, count = {}, 0
    for name, clsids in pairs(found) do
        local list = {}
        for clsid in pairs(clsids) do
            list[#list + 1] = clsid
        end
        table.sort(list)
        if #list > 0 then
            result[name] = list
            count = count + 1
        end
    end
    if count == 0 then
        return nil
    end
    station_cache = result
    return result
end

local function station_chunks(map)
    local names = {}
    for name in pairs(map) do
        names[#names + 1] = name
    end
    table.sort(names)
    local chunks, current, count = {}, {}, 0
    for _, name in ipairs(names) do
        local clsids = map[name]
        if count > 0 and count + #clsids > STATION_CHUNK_CLSIDS then
            chunks[#chunks + 1] = current
            current, count = {}, 0
        end
        current[name] = clsids
        count = count + #clsids
    end
    if count > 0 then
        chunks[#chunks + 1] = current
    end
    return chunks, #names
end

function dcsbot.acReadStations(json)
    local batch_id = type(json) == 'table' and json.batch_id or nil
    local ok, map = pcall(read_station_map)
    if not ok or type(map) ~= 'table' then
        probe_log('DCSServerBot - Anticheat runtime stations: DCS unit database unavailable')
        pcall(utils.sendBotTable, {
            command = 'acAircraftStations',
            probe_env = 'hook',
            aircraft = {},
            chunk_index = 0,
            chunk_count = 0,
            total_aircraft = 0,
            batch_id = batch_id,
            error = 'unit database unavailable'
        })
        return
    end
    local chunks, total = station_chunks(map)
    for index, chunk in ipairs(chunks) do
        local message = {
            command = 'acAircraftStations',
            probe_env = 'hook',
            aircraft = chunk,
            chunk_index = index - 1,
            chunk_count = #chunks,
            total_aircraft = total,
            batch_id = batch_id
        }
        local send_ok, send_err = pcall(utils.sendBotTable, message)
        if not send_ok then
            probe_log('DCSServerBot - Anticheat runtime stations send failed: '
                .. tostring(send_err))
            break
        end
    end
    probe_log(string.format(
        'DCSServerBot - Anticheat runtime stations: %d aircraft in %d chunk(s)',
        total, #chunks))
end

function dcsbot.startSampling(json)
    log.write('DCSServerBot', log.DEBUG, 'Anticheat: startSampling()')
    pcall(probe_once)
    local payload = net.lua2json({
        hz                  = tonumber(json.hz) or 5,
        flush_s             = tonumber(json.flush_s) or 2,
        ammo_sample_seconds = tonumber(json.ammo_sample_seconds) or 2.0,
        probe_ammo          = json.probe_ammo == true,
        probe_shots         = json.probe_shots == true
    })
    net.dostring_in('mission', 'a_do_script(' ..
        utils.basicSerialize('dcsbot.startSampling(' .. utils.basicSerialize(payload) .. ')') .. ')')
end

function dcsbot.stopSampling()
    log.write('DCSServerBot', log.DEBUG, 'Anticheat: stopSampling()')
    net.dostring_in('mission', 'a_do_script("dcsbot.stopSampling()")')
end
