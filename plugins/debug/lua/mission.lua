local base	    = _G
local dcsbot    = base.dcsbot
local JSON 	    = loadfile(lfs.currentdir() .. "Scripts\\JSON.lua")()


local event_by_id = {}

local CATEGORY_NAMES = {}
do
    local ok, cats = pcall(function() return Object.Category end)
    if ok and type(cats) == "table" then
        for k, v in pairs(cats) do
            if type(k) == "string" and type(v) == "number" then
                CATEGORY_NAMES[v] = k
            end
        end
    end
end

local function kind_of_value(value)
    if value == nil then
        return nil
    end
    return CATEGORY_NAMES[value] or value
end

local function call_method(obj, method)
    local ok, fn = pcall(function() return obj[method] end)
    if not ok or type(fn) ~= "function" then
        return nil
    end
    local ok2, value = pcall(fn, obj)
    if ok2 then
        return value
    end
    return nil
end

local function is_object(value)
    if type(value) ~= "table" then
        return false
    end
    local ok, id = pcall(function() return value.id_ end)
    if ok and id ~= nil then
        return true
    end
    local ok2, hit = pcall(function()
        return type(value.getTypeName) == "function" or type(value.getName) == "function"
    end)
    return ok2 and hit
end

-- Fill the summary from a live DCS object. Returns true when any field answered.
local function apply_live(out, obj)
    local fields = {}
    fields.unit_name = call_method(obj, "getName")
    fields.unit_type = call_method(obj, "getTypeName")

    local player = call_method(obj, "getPlayerName")
    if player == nil or player == "" then
        local ok, value = pcall(function() return Unit.getPlayerName(obj) end)
        if ok and type(value) == "string" and value ~= "" then
            player = value
        end
    end
    fields.player = player
    fields.coalition = call_method(obj, "getCoalition")

    local ok, cat = pcall(function() return Object.getCategory(obj) end)
    if ok and cat ~= nil then
        fields.kind = kind_of_value(cat)
    end

    local group = call_method(obj, "getGroup")
    if group ~= nil then
        local gname = call_method(group, "getName")
        if gname ~= nil and gname ~= "" then
            fields.group = gname
        end
    end

    local got = false
    for k, v in pairs(fields) do
        if v ~= nil and v ~= "" then
            out[k] = v
            got = true
        end
    end
    return got
end

local function find_unit_by_id(id)
    for _, side in ipairs({coalition.side.BLUE, coalition.side.RED}) do
        local ok, groups = pcall(function() return coalition.getGroups(side) end)
        if ok and type(groups) == "table" then
            for _, group in ipairs(groups) do
                local ok2, units = pcall(function() return group:getUnits() end)
                if ok2 and type(units) == "table" then
                    for _, unit in ipairs(units) do
                        local ok3, uid = pcall(function() return unit:getID() end)
                        if ok3 and uid == id then
                            return unit
                        end
                    end
                end
            end
        end
    end
    return nil
end

-- Compact summary of a DCS object reference (live or already gone).
-- Resolution order: the object itself, the sibling <field>_data table, the
-- object found by name in the world, the object found by id in the world.
local function describe(obj, data, key)
    local out = {}
    local ok, id = pcall(function() return obj.id_ end)
    if ok and id ~= nil then
        out.id_ = id
    else
        id = call_method(obj, "getID")
        if id ~= nil then
            out.id_ = id
        end
    end

    local src = nil
    if apply_live(out, obj) then
        src = "object"
    else
        if type(data) == "table" then
            local got = false
            local fields = {
                unit_name = data.unit_name,
                unit_type = data.unit_type,
                coalition = data.coalition,
                kind = kind_of_value(data.object_category)
            }
            for k, v in pairs(fields) do
                if v ~= nil and v ~= "" and out[k] == nil then
                    out[k] = v
                    got = true
                end
            end
            if out.id_ == nil and data.object_id ~= nil then
                out.id_ = data.object_id
                got = true
            end
            if got then
                src = "data"
            end
        end

        local can_look_up = (key ~= "weapon" and key ~= "place")
        if can_look_up and out.unit_name ~= nil then
            local ok2, unit = pcall(function() return Unit.getByName(out.unit_name) end)
            if ok2 and unit ~= nil and is_object(unit) then
                if apply_live(out, unit) then
                    src = "lookup"
                end
            end
        end

        if src ~= "lookup" and can_look_up and out.id_ ~= nil then
            local unit = find_unit_by_id(out.id_)
            if unit ~= nil then
                if apply_live(out, unit) then
                    src = "scan"
                end
            end
        end

        if src == nil then
            src = "id"
        end
    end
    out.src = src
    return out
end

local function sanitizer(t)
    local visitedTable = {}
    local function sanitize_table(ta, top)
        local out = {}
        for k, v in pairs(ta) do
            local key = k
            if type(key) ~= "string" then
                key = tostring(key)
            end
            if type(v) == "number" then
                if v == math.huge or v == -math.huge then
                    v = nil
                elseif v ~= v then
                    v = "NAN"
                end
            end
            if type(v) == "function" then
                out[key] = "function"
            elseif type(v) == "userdata" then
                out[key] = "userdata"
            elseif type(v) == "table" then
                if is_object(v) then
                    local data = nil
                    if top and type(k) == "string" then
                        local d = ta[k .. "_data"]
                        if type(d) == "table" and not is_object(d) then
                            data = d
                        end
                    end
                    out[key] = describe(v, data, k)
                elseif not visitedTable[tostring(v)] then
                    visitedTable[tostring(v)] = 1
                    out[key] = sanitize_table(v, false)
                else
                    out[key] = "visited " .. tostring(v)
                end
            else
                out[key] = v
            end
        end
        return out
    end

    return sanitize_table(t, true)
end

dcsbot.debugEventHandler = {}
function dcsbot.debugEventHandler:onEvent(event)
	status, err = pcall(onDebugEvent, event)
	if not status then
		env.warning("DCSServerBot - Error during Debug:onEvent(): " .. err)
	end
end

function onDebugEvent(event)
    if not event then
        return
    end
    log.write('EVENT DEBUGGER', log.DEBUG, tostring(event_by_id[event.id]) .. '(' .. JSON:encode(sanitizer(event)) .. ')')
end


if not dcsbot.debug_enabled then
    for k, v in pairs(world.event) do
        event_by_id[v] = k
    end

    world.addEventHandler(dcsbot.debugEventHandler)
    env.info('DCSServerBot - Event-Debugger enabled.')
    dcsbot.debug_enabled = true
end
