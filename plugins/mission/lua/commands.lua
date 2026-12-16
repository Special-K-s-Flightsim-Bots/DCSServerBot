local base 		= _G
local Terrain   = base.require('terrain')
local UC   		= base.require("utils_common")
local Weather   = base.require('Weather')
local magvar    = base.require("magvar")
local dcsbot	= base.dcsbot
local config	= base.require("DCSServerBotConfig")
local utils 	= base.require("DCSServerBotUtils")

local mod_dictionary= require('dictionary')

dcsbot.registered = false
dcsbot.server_locked = false
dcsbot.banList = dcsbot.banList or {}
dcsbot.locked = dcsbot.locked or {}
dcsbot.userInfo = dcsbot.userInfo or {}
dcsbot.red_slots = dcsbot.red_slots or {}
dcsbot.blue_slots = dcsbot.blue_slots or {}
dcsbot.extensions = dcsbot.extension or {}
dcsbot.whitelist = dcsbot.whitelist or {}

function dcsbot.loadParams(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: loadParams(' .. json.plugin ..')')
    dcsbot.params = dcsbot.params or {}
    dcsbot.params[json.plugin] = json.params
end

local function add_name(name)
    if type(name) == "string" and name ~= "" then
        dcsbot.whitelist[name] = true
    end
end

function dcsbot.uploadWhitelist(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: uploadWhitelist()')
    if json.name then
        add_name(json.name)
    end
    if json.name_list and type(json.name_list) == "table" then
        for _, name in ipairs(json.name_list) do
            add_name(name)
        end
    end
end

function dcsbot.registerDCSServer(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: registerDCSServer()')
	local msg = {}
	msg.command = 'registerDCSServer'
	msg.hook_version = config.VERSION
	msg.dcs_version = Export.LoGetVersionInfo().ProductVersion[1] .. '.' .. Export.LoGetVersionInfo().ProductVersion[2] .. '.' .. Export.LoGetVersionInfo().ProductVersion[3] .. '.' .. Export.LoGetVersionInfo().ProductVersion[4]
    msg.host = config.DCS_HOST
	msg.port = config.DCS_PORT
    -- airbases
    msg.airbases = {}
    -- mission
    local mission = Sim.getCurrentMission()
    if Sim.getCurrentMission() then
        msg.filename = Sim.getMissionFilename()
        msg.current_mission = Sim.getMissionName()
        msg.current_map = mission.mission.theatre
        msg.mission_time = Sim.getModelTime()
        msg.real_time = Sim.getRealTime()
        msg.start_time = mission.mission.start_time
        msg.date = mission.mission.date
        msg.pause = Sim.getPause()
        -- weather
        msg.weather = {}
        -- slots
        num_slots_red = 0
        local availableSlots = Sim.getAvailableSlots("red")
        dcsbot.red_slots = {}
        if availableSlots ~= nil then
            for _k,v in pairs(availableSlots) do
                dcsbot.red_slots[v.unitId] = v
                num_slots_red = num_slots_red + 1
            end
        end

        num_slots_blue = 0
        availableSlots = Sim.getAvailableSlots("blue")
        dcsbot.blue_slots = {}
        if availableSlots ~= nil then
            for _k,v in pairs(availableSlots) do
                dcsbot.blue_slots[v.unitId] = v
                num_slots_blue = num_slots_blue + 1
            end
        end

        msg.num_slots_blue = num_slots_blue
        msg.num_slots_red = num_slots_red
        -- players
        msg.players = {}
        local plist = net.get_player_list()
        for i = 1, #plist do
            msg.players[i] = net.get_player_info(plist[i])
            msg.players[i].ipaddr = utils.getIP(msg.players[i].ipaddr)
            msg.players[i].unit_type, msg.players[i].slot, msg.players[i].sub_slot = utils.getMulticrewAllParameters(plist[i])
            msg.players[i].unit_name = Sim.getUnitProperty(msg.players[i].slot, Sim.UNIT_NAME)
            msg.players[i].unit_display_name = Sim.getUnitTypeAttribute(Sim.getUnitType(msg.players[i].slot), "DisplayName")
            msg.players[i].group_name = Sim.getUnitProperty(msg.players[i].slot, Sim.UNIT_GROUPNAME)
            msg.players[i].group_id = Sim.getUnitProperty(msg.players[i].slot, Sim.UNIT_GROUP_MISSION_ID)
            msg.players[i].unit_callsign = Sim.getUnitProperty(msg.players[i].slot, Sim.UNIT_CALLSIGN)
            -- DCS MC bug workaround
            if msg.players[i].sub_slot > 0 and msg.players[i].side == 0 then
                if dcsbot.blue_slots[msg.players[i].slot] ~= nil then
                    msg.players[i].side = 2
                elseif dcsbot.red_slots[msg.players[i].slot] ~= nil then
                    msg.players[i].side = 1
                end
            end
            -- server user is never active
            if (msg.players[i].id == 1) then
                msg.players[i].active = false
            else
                msg.players[i].active = true
            end
        end
    end
    -- check if DSMC is enabled
    msg.dsmc_enabled = (base.HOOK ~= nil)
    if (json ~= nil) then
        utils.sendBotTable(msg, json.channel)
    else
        utils.sendBotTable(msg)
    end
    net.dostring_in('mission', 'a_do_script("dcsbot._clearExtensions()")')
    dcsbot.registered = true
end

function dcsbot.getMissionDetails(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getMissionDetails()')
	local msg = {
        command = 'getMissionDetails',
        current_mission = Sim.getMissionName(),
        mission_time = Sim.getModelTime(),
        real_time = Sim.getRealTime(),
        briefing = mod_dictionary.getBriefingData(Sim.getMissionFilename(), 'EN'),
        results = {
            blue = Sim.getMissionResult("blue"),
            red = Sim.getMissionResult("red"),
            neutrals = Sim.getMissionResult("neutrals"),
        }
    }
	utils.sendBotTable(msg, json.channel)
end

function dcsbot.getMissionUpdate(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getMissionUpdate()')
	local msg = {
        command = 'getMissionUpdate',
        pause = Sim.getPause(),
        mission_time = Sim.getModelTime(),
        real_time = Sim.getRealTime()
    }
	utils.sendBotTable(msg, json.channel)
end

function dcsbot.getAirbases(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getAirbases()')
    local msg = {
        command = 'getAirbases',
        airbases = {}
    }
    local airdromes = Terrain.GetTerrainConfig("Airdromes")
    if (airdromes == nil) then
    	utils.sendBotTable(msg, json.channel)
    	return
    end
    for airdromeID, airdrome in pairs(airdromes) do
        if (airdrome.reference_point) and (airdrome.abandoned ~= true)  then
            local airbase = {}
            airbase.code = airdrome.code
            if airdrome.display_name then
                airbase.name = airdrome.display_name
            else
                airbase.name = airdrome.names.en
            end
            airbase.id = airdrome.id
            airbase.type = airdrome.airbaseType or 'Airbase'
            airbase.category = 0 -- Airbase.Category.AIRDROME
            airbase.lat, airbase.lng = Terrain.convertMetersToLatLon(airdrome.reference_point.x, airdrome.reference_point.y)
            airbase.alt = Terrain.GetHeight(airdrome.reference_point.x, airdrome.reference_point.y)
            airbase.mgrs =  Terrain.GetMGRScoordinates(airdrome.reference_point.x, airdrome.reference_point.y)
            airbase.magVar = UC.toDegrees(magvar.get_mag_decl(airbase.lat, airbase.lng), true)
            airbase.position = {}
            airbase.position.x = airdrome.reference_point.x
            airbase.position.y = airbase.alt
            airbase.position.z = airdrome.reference_point.y
            local frequencyList = {}
            if airdrome.frequency then
                frequencyList	= airdrome.frequency
            else
                if airdrome.radio then
                    for _k, radioId in pairs(airdrome.radio) do
                        local frequencies = Sim.getATCradiosData(radioId)
                        if frequencies then
                            for _kk,vv in pairs(frequencies) do
                                table.insert(frequencyList, vv)
                            end
                        end
                    end
                end
            end
            airbase.frequencyList = frequencyList
            airbase.runwayList = {}
            if (airdrome.runwayName ~= nil) then
                for _r, runwayName in pairs(airdrome.runwayName) do
                    table.insert(airbase.runwayList, runwayName)
                end
            end
            local heading = UC.toDegrees(Terrain.getRunwayHeading(airdrome.roadnet))
            if (heading < 0) then
                heading = 360 + heading
            end
            airbase.rwy_heading = heading
            airbase.dynamic = DCS.getDynamicSpawnSettings(airdromeID, true)
            table.insert(msg.airbases, airbase)
        end
    end
    local farpsAndCarriers = DCS.getFarpsAndCarriersMissionData()
    for carrierID, carrier in pairs(farpsAndCarriers.carriers) do
        local airbase = {}
        airbase.name = carrier.name
        airbase.type = 'Carrier'
        airbase.category = 2  -- Airbase.Category.SHIP
        airbase.coalition = carrier.coalition
        airbase.lat, airbase.lng = Terrain.convertMetersToLatLon(carrier.x, carrier.y)
        airbase.alt = Terrain.GetHeight(carrier.x, carrier.y)
        airbase.position = {}
        airbase.position.x = carrier.x
        airbase.position.y = airbase.alt
        airbase.position.z = carrier.y
        airbase.dynamic = DCS.getDynamicSpawnSettings(carrierID, true) or {
            dynamicSpawnAvailable = false,
            allowHotSpawn = false
        }
        table.insert(msg.airbases, airbase)
    end
    for farpID, farp in pairs(farpsAndCarriers.farps) do
        local airbase = {}
        airbase.name = farp.name
        airbase.type = 'FARP'
        airbase.category = 1  -- Airbase.Category.HELIPAD
        airbase.coalition = farp.coalition
        airbase.lat, airbase.lng = Terrain.convertMetersToLatLon(farp.x, farp.y)
        airbase.alt = Terrain.GetHeight(farp.x, farp.y)
        airbase.position = {}
        airbase.position.x = farp.x
        airbase.position.y = airbase.alt
        airbase.position.z = farp.y
        airbase.dynamic = DCS.getDynamicSpawnSettings(farpID, true) or {
            dynamicSpawnAvailable = false,
            allowHotSpawn = false
        }
        table.insert(msg.airbases, airbase)
    end
	utils.sendBotTable(msg, json.channel)
end

function dcsbot.getWarehouseResources(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getWarehouseResources()')
    local all_resources = base.get_all_available_resource_for_warehouse()
    local weapons = {}
    for _i, o in pairs(all_resources.weaponsList) do
        local weapon = {
            wstype = o.wsTypeStr,
            name = base.get_weapon_display_name_by_wstype(o.wsType),
        }
        table.insert(weapons, weapon)
    end
    local aircraft_list = {}
    for i, o in pairs(all_resources.aircraft_combined) do
        local obj = base.Objects[i]
        local aircraft = {
            wstype = base.wsTypeToString(o.wsType),
            type = obj.type,
            name = obj.DisplayName
        }
        table.insert(aircraft_list, aircraft)
    end
    local msg = {
        command = "getWarehouseResources",
        weapon = weapons,
        aircraft = aircraft_list,
        liquids = {
            [1] = {
                name = "Jet Fuel",
                wstype = 0
            },
            [2] = {
                name = "Aviation Gasoline",
                wstype = 1
            },
            [3] = {
                name = "MW-50",
                wstype = 2
            },
            [4] = {
                name = "Diesel",
                wstype = 3
            }
        }
    }
	utils.sendBotTable(msg, json.channel)
end

function dcsbot.getAirbase(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getAirbase()')
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.getAirbase(' .. utils.basicSerialize(json.name) .. ', ' .. utils.basicSerialize(json.channel) .. ')') .. ')')
end

function dcsbot.captureAirbase(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: captureAirbase()')
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.captureAirbase(' .. utils.basicSerialize(json.name) .. ', ' .. tonumber(json.coalition) .. ', ' .. utils.basicSerialize(json.channel) .. ')') .. ')')
end

local function repr(obj)
  if type(obj) ~= "table" then
    return utils.basicSerialize(obj)
  end

  local parts = {"{"}
  local first = true

  for _i, v in ipairs(obj) do
    if not first then parts[#parts+1] = ", " end
    parts[#parts+1] = repr(v)
    first = false
  end

  parts[#parts+1] = "}"
  return table.concat(parts)
end

function dcsbot.getWarehouseItem(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getWarehouseItem()')
    local item
    if type(json.item) == "table" then
        item = repr(json.item)
    else
        item = utils.basicSerialize(json.item)
    end
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.getWarehouseItem(' .. utils.basicSerialize(json.name) .. ', ' .. item .. ', ' .. utils.basicSerialize(json.channel) .. ')') .. ')')
end

function dcsbot.setWarehouseItem(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: setWarehouseItem()')
    local item
    if type(json.item) == "table" then
        item = repr(json.item)
    else
        item = utils.basicSerialize(json.item)
    end
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.setWarehouseItem(' .. utils.basicSerialize(json.name) .. ', ' .. item .. ', ' .. tonumber(json.value) .. ', ' .. utils.basicSerialize(json.channel) .. ')') .. ')')
end

function dcsbot.getWarehouseLiquid(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getWarehouseLiquid()')
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.getWarehouseLiquid(' .. utils.basicSerialize(json.name) .. ', ' .. tonumber(json.item) .. ', ' .. utils.basicSerialize(json.channel) .. ')') .. ')')
end

function dcsbot.setWarehouseLiquid(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: setWarehouseLiquid()')
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.setWarehouseLiquid(' .. utils.basicSerialize(json.name) .. ', ' .. tonumber(json.item) .. ', ' .. tonumber(json.value) .. ', ' .. utils.basicSerialize(json.channel) .. ')') .. ')')
end

function dcsbot.setAutoCapture(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: setAutoCapture()')
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.setAutoCapture(' .. utils.basicSerialize(json.name) .. ', ' .. (json.value and 'true' or 'false') .. ')') .. ')')
end

function dcsbot.setRadioSilentMode(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: setRadioSilentMode()')
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.setRadioSilentMode(' .. utils.basicSerialize(json.name) .. ', ' .. (json.value and 'true' or 'false') .. ')') .. ')')
end

function dcsbot.listMissions(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: listMissions()')
	local msg = net.missionlist_get()
	msg.command = json.command
	utils.sendBotTable(msg, json.channel)
end

function dcsbot.startMission(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: startMission()')
    if json.id ~= nil then
        json.result = net.missionlist_run(json.id)
        if json.result == true then
            utils.saveSettings({
                listStartIndex = json.id,
                current = json.id
            })
        end
    else
        json.result = net.load_mission(json.filename)
    end
	utils.sendBotTable(json, json.channel)
end

function dcsbot.startNextMission(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: startNextMission()')
	json.result = net.load_next_mission()
	if json.result == false then
		json.result = net.missionlist_run(1)
	end
	if json.result == true then
        local mission_list = net.missionlist_get()
		utils.saveSettings({
			listStartIndex = mission_list.listStartIndex,
			current = mission_list.listStartIndex
		})
	end
	utils.sendBotTable(json, json.channel)
end

function dcsbot.restartMission(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: restartMission()')
	json.result = net.load_mission(Sim.getMissionFilename())
	utils.sendBotTable(json, json.channel)
end

function dcsbot.pauseMission(_json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: pauseMission()')
	Sim.setPause(true)
end

function dcsbot.unpauseMission(_json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: unpauseMission()')
	Sim.setPause(false)
end

function dcsbot.setStartIndex(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: setStartIndex()')
	utils.saveSettings({
		listStartIndex = json.id
    })
end

function dcsbot.addMission(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: addMission()')
    local path
    if not string.find(json.path, '\\') then
		path = lfs.writedir() .. 'Missions\\' .. json.path
	else
		path = json.path
	end
	net.missionlist_append(path)
	if json.index ~= nil and tonumber(json.index) > 0 then
	    net.missionlist_move(#current_missions.missionList, tonumber(json.index))
	end
	local current_missions = net.missionlist_get()
	local listStartIndex = current_missions.listStartIndex
    if json.autostart == true then
        listStartIndex = #current_missions.missionList
    -- workaround DCS bug
    elseif #current_missions.missionList < listStartIndex then
        listStartIndex = 1
    end
	utils.saveSettings({
        missionList = current_missions.missionList,
		listStartIndex = listStartIndex
    })
	dcsbot.listMissions(json)
end

function dcsbot.deleteMission(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: deleteMission()')
	net.missionlist_delete(json.id)
	local current_missions = net.missionlist_get()
    -- workaround DCS bug
	local listStartIndex = current_missions.listStartIndex
    if #current_missions.missionList < listStartIndex then
        listStartIndex = 1
    end
	utils.saveSettings({
		missionList = current_missions.missionList,
		listStartIndex = listStartIndex
	})
	dcsbot.listMissions(json)
end

function dcsbot.replaceMission(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: replaceMission()')
	local current_missions = net.missionlist_get()
	local listStartIndex = current_missions.listStartIndex
    net.missionlist_delete(tonumber(json.index))
    net.missionlist_append(json.path)
    net.missionlist_move(#current_missions.missionList, tonumber(json.index))
	current_missions = net.missionlist_get()
	utils.saveSettings({
		missionList = current_missions.missionList,
		listStartIndex = listStartIndex
    })
	dcsbot.listMissions(json)
end

function dcsbot.listMizFiles(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: listMizFiles()')
	local msg = {
        command = 'listMizFiles'
    }
	msg.missions = {}
	for file in lfs.dir(lfs.writedir() .. 'Missions') do
		if ((lfs.attributes(file, 'mode') ~= 'directory') and (file:sub(-4) == '.miz')) then
			table.insert(msg.missions, file)
		end
	end
	utils.sendBotTable(msg, json.channel)
end

function dcsbot.getWeatherInfo(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getWeatherInfo()')
	local msg = {
        command = 'getWeatherInfo'
    }
	local weather = Sim.getCurrentMission().mission.weather
    if json.x then
        local position = {
            x = json.x,
            y = json.y,
            z = json.z
        }
    	Weather.initAtmospere(weather)
	    local temp, pressure = Weather.getTemperatureAndPressureAtPoint({position = position})
	    msg.temp = temp
	    local pressureQFE = pressure / 100
        msg.qfe = {
            pressureHPA = pressureQFE,
            pressureMM = pressureQFE * 0.7500637554192,
            pressureIN = pressureQFE * 0.0295300586467
        }
        local pressureQNH = pressureQFE + position.y * 0.12017
        msg.qnh = {
            pressureHPA = pressureQNH,
            pressureMM = pressureQNH * 0.7500637554192,
            pressureIN = pressureQNH * 0.0295300586467
        }
        msg.turbulence = weather.groundTurbulence / 10.0
        local wind = Weather.getGroundWindAtPoint({position = position})
        msg.wind = {
            speed = wind.v,
            dir = UC.toPositiveDegrees(wind.a + math.pi)
        }
    end
	msg.weather = weather
	local clouds = msg.weather.clouds
	if clouds.preset ~= nil then
		local func, _err = loadfile(lfs.currentdir() .. '/Config/Effects/clouds.lua')

		local env = {
			type = _G.type,
			next = _G.next,
			setmetatable = _G.setmetatable,
			getmetatable = _G.getmetatable,
			_ = _,
		}
		setfenv(func, env)
		func()
		local preset = env.clouds and env.clouds.presets and env.clouds.presets[clouds.preset]
        if preset ~= nil then
			msg.clouds = {
                base = clouds.base,
                preset = preset
            }
        end
	else
		msg.clouds = clouds
	end
	utils.sendBotTable(msg, json.channel)
end

function dcsbot.getGroupWaypoints(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getGroupWaypoints()')
    local msg = {
        command = 'getGroupWaypoints'
    }

    local targetGroupName = json.name
    local groupType = json.group_type
    local allowedTypes = { plane = true, helicopter = true, vehicle = true, ship = true, static = true }

    if type(targetGroupName) ~= "string" or targetGroupName == "" then
        msg.error = "Missing or invalid group name. Must be a non-empty string."
        utils.sendBotTable(msg, json.channel)
        return
    end

    if type(groupType) ~= "string" or not allowedTypes[groupType] then
        msg.error = string.format("Invalid group type '%s'. Must be 'plane', 'helicopter', 'vehicle', 'ship', or 'static'.", tostring(groupType))
        utils.sendBotTable(msg, json.channel)
        return
    end

    local mission = Sim.getCurrentMission()
    if not mission then
        msg.error = "No mission is currently loaded."
        utils.sendBotTable(msg, json.channel)
        return
    end

    local groupFound = false
    local routePoints = nil

    for _, coa_data in pairs(mission.mission.coalition) do
        if type(coa_data) == 'table' and coa_data.country then
            for _, country in ipairs(coa_data.country) do
                if country[groupType] and country[groupType].group then
                    for _, group in ipairs(country[groupType].group) do
                        if group.name == targetGroupName then
                            groupFound = true
                            if group.route and group.route.points then
                                routePoints = group.route.points
                            end
                        end
                    end
                end
            end
        end
    end

    if not groupFound then
        msg.error = string.format("Group '%s' was not found under the '%s' category.", targetGroupName, groupType)
        utils.sendBotTable(msg, json.channel)
        return
    end

    if not routePoints then
        msg.error = string.format("Group '%s' was found but has no route data (static object or no waypoints assigned).", targetGroupName)
        utils.sendBotTable(msg, json.channel)
        return
    end

    msg.waypoints = {}
    for i, wp in ipairs(routePoints) do
        local lat, lon = Terrain.convertMetersToLatLon(wp.x, wp.y)
        msg.waypoints["wp" .. i] = {
            lat = lat,
            lon = lon
        }
    end

    utils.sendBotTable(msg, json.channel)
end

local function getMissionCoalitionData(mission, coalition_name)
    if not mission or not mission.mission or not mission.mission.coalition then
        return nil, "No mission coalition data is currently loaded."
    end
    if type(coalition_name) ~= "string" or coalition_name == "" then
        return nil, "Missing or invalid coalition. Must be 'blue', 'red', or 'neutral'."
    end
    local coa_key = string.lower(coalition_name)
    local coa_data = mission.mission.coalition[coa_key]
    if not coa_data then
        if coa_key == "neutral" then
            coa_data = mission.mission.coalition["neutrals"]
            if coa_data then coa_key = "neutrals" end
        elseif coa_key == "neutrals" then
            coa_data = mission.mission.coalition["neutral"]
            if coa_data then coa_key = "neutral" end
        end
    end
    if not coa_data then
        return nil, string.format("Coalition '%s' was not found in the loaded mission.", coalition_name)
    end
    return coa_data, coa_key
end

local allowedGroupTypes = { plane = true, helicopter = true, vehicle = true, ship = true, static = true }
local function resolveMissionCategories(group_type)
    if group_type and group_type ~= "" then
        local gt = string.lower(tostring(group_type))
        if not allowedGroupTypes[gt] then
            return nil, string.format("Invalid group type '%s'. Must be 'plane', 'helicopter', 'vehicle', 'ship', or 'static'.", tostring(group_type))
        end
        return { gt }
    end
    return { "plane", "helicopter", "vehicle", "ship", "static" }
end

local function parseMissionGroup(group, category, country_name, coa_name, include_raw)
    local g = {
        name = group.name,
        group_id = group.groupId,
        coalition = coa_name,
        group_type = category,
        country = country_name,
        task = type(group.task) == "string" and group.task or nil,
        hidden = group.hidden or false,
        frequency = group.frequency,
        modulation = group.modulation,
        start_time = group.start_time,
        uncontrolled = group.uncontrolled or false,
        unit_count = 0,
        units = {},
        waypoints = {}
    }

    if group.units and type(group.units) == "table" then
        for _, u in pairs(group.units) do
            if type(u) == "table" then
                local lat, lon = nil, nil
                if u.x and u.y then
                    lat, lon = Terrain.convertMetersToLatLon(u.x, u.y)
                end
                local unit_callsign = nil
                if type(u.callsign) == "table" then
                    unit_callsign = u.callsign.name or tostring(u.callsign[1] or "")
                elseif u.callsign ~= nil then
                    unit_callsign = tostring(u.callsign)
                end

                table.insert(g.units, {
                    name = u.name,
                    unit_id = u.unitId,
                    type = u.type,
                    skill = u.skill,
                    lat = lat,
                    lon = lon,
                    alt = u.alt,
                    heading = u.heading,
                    speed = u.speed,
                    callsign = unit_callsign,
                    onboard_num = u.onboard_num,
                    livery_id = u.livery_id,
                    x = u.x,
                    y = u.y
                })
            end
        end
    end
    g.unit_count = #g.units

    if group.route and group.route.points and type(group.route.points) == "table" then
        for i = 1, #group.route.points do
            local wp = group.route.points[i]
            if type(wp) == "table" then
                local wp_lat, wp_lon = nil, nil
                if wp.x and wp.y then
                    wp_lat, wp_lon = Terrain.convertMetersToLatLon(wp.x, wp.y)
                end
                table.insert(g.waypoints, {
                    name = wp.name,
                    lat = wp_lat,
                    lon = wp_lon,
                    alt = wp.alt,
                    speed = wp.speed,
                    action = wp.action,
                    type = wp.type,
                    eta = wp.ETA,
                    x = wp.x,
                    y = wp.y
                })
            end
        end
    end

    if include_raw then
        g.raw = group
    end

    return g
end

function dcsbot.getMissionGroup(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getMissionGroup()')
    local msg = {
        command = 'getMissionGroup'
    }

    local targetGroupName = json.group_name or json.name
    if type(targetGroupName) ~= "string" or targetGroupName == "" then
        msg.error = "Missing or invalid group name. Must be a non-empty string."
        utils.sendBotTable(msg, json.channel)
        return
    end

    local mission = Sim.getCurrentMission()
    local coa_data, coa_err_or_name = getMissionCoalitionData(mission, json.coalition)
    if not coa_data then
        msg.error = coa_err_or_name
        utils.sendBotTable(msg, json.channel)
        return
    end

    local categories, cat_err = resolveMissionCategories(json.group_type)
    if not categories then
        msg.error = cat_err
        utils.sendBotTable(msg, json.channel)
        return
    end

    local groupFound = nil
    local groupCategory = nil
    local groupCountry = nil

    if coa_data.country and type(coa_data.country) == "table" then
        for _, country in pairs(coa_data.country) do
            if type(country) == "table" then
                local country_name = country.name or "Unknown"
                for _, cat in ipairs(categories) do
                    if country[cat] and country[cat].group and type(country[cat].group) == "table" then
                        for _, grp in pairs(country[cat].group) do
                            if type(grp) == "table" and grp.name == targetGroupName then
                                groupFound = grp
                                groupCategory = cat
                                groupCountry = country_name
                                break
                            end
                        end
                    end
                    if groupFound then break end
                end
            end
            if groupFound then break end
        end
    end

    if not groupFound then
        if json.group_type and json.group_type ~= "" then
            msg.error = string.format("Group '%s' was not found under category '%s' in coalition '%s'.", targetGroupName, tostring(json.group_type), tostring(json.coalition))
        else
            msg.error = string.format("Group '%s' was not found in coalition '%s'.", targetGroupName, tostring(json.coalition))
        end
        utils.sendBotTable(msg, json.channel)
        return
    end

    msg.group = parseMissionGroup(groupFound, groupCategory, groupCountry, coa_err_or_name, true)
    utils.sendBotTable(msg, json.channel)
end

function dcsbot.getMissionGroups(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getMissionGroups()')
    local msg = {
        command = 'getMissionGroups',
        groups = {}
    }

    local mission = Sim.getCurrentMission()
    local coa_data, coa_err_or_name = getMissionCoalitionData(mission, json.coalition)
    if not coa_data then
        msg.error = coa_err_or_name
        utils.sendBotTable(msg, json.channel)
        return
    end

    local categories, cat_err = resolveMissionCategories(json.group_type)
    if not categories then
        msg.error = cat_err
        utils.sendBotTable(msg, json.channel)
        return
    end

    if coa_data.country and type(coa_data.country) == "table" then
        for _, country in pairs(coa_data.country) do
            if type(country) == "table" then
                for _, cat in ipairs(categories) do
                    if country[cat] and country[cat].group and type(country[cat].group) == "table" then
                        for _, grp in pairs(country[cat].group) do
                            if type(grp) == "table" and grp.name then
                                local u_count = 0
                                if grp.units and type(grp.units) == "table" then
                                    for _ in pairs(grp.units) do
                                        u_count = u_count + 1
                                    end
                                end
                                table.insert(msg.groups, {
                                    group_type = cat,
                                    name = grp.name,
                                    task = type(grp.task) == "string" and grp.task or nil,
                                    unit_count = u_count
                                })
                            end
                        end
                    end
                end
            end
        end
    end

    utils.sendBotTable(msg, json.channel)
end


function dcsbot.getMissionBullseyes(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getMissionBullseyes()')
    local msg = {
        command = 'getMissionBullseyes',
        bullseyes = {}
    }

    local mission = Sim.getCurrentMission()
    if not mission or not mission.mission or not mission.mission.coalition then
        msg.error = 'No mission coalition data is currently available.'
        utils.sendBotTable(msg, json.channel)
        return
    end

    for _, coalition_name in ipairs({ 'blue', 'red' }) do
        local coa_data = mission.mission.coalition[coalition_name]
        if coa_data and coa_data.bullseye and coa_data.bullseye.x and coa_data.bullseye.y then
            local lat, lng = Terrain.convertMetersToLatLon(coa_data.bullseye.x, coa_data.bullseye.y)
            table.insert(msg.bullseyes, {
                coalition = coalition_name,
                lat = lat,
                lng = lng
            })
        end
    end

    if #msg.bullseyes == 0 then
        msg.error = 'No coalition bullseyes found in the loaded mission.'
    end

    utils.sendBotTable(msg, json.channel)
end

function dcsbot.getMissionDrawings(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getMissionDrawings()')
    local JSON_NULL = {}
    local function or_null(value)
        if value == nil then
            return JSON_NULL
        end
        return value
    end

    local msg = {
        command = 'getMissionDrawings',
        drawings = {}
    }

    local mission = Sim.getCurrentMission()
    if not mission or not mission.mission or not mission.mission.drawings or not mission.mission.drawings.layers then
        msg.error = 'No mission drawings found in the loaded mission.'
        utils.sendBotTable(msg, json.channel)
        return
    end

    for _, layer in pairs(mission.mission.drawings.layers) do
        local layer_name = layer.name or 'Unknown'
        local layer_drawings = {}

        if layer.objects then
            for _, obj in pairs(layer.objects) do
                local drawing = {
                    name = obj.name or 'Unnamed',
                    primitiveType = obj.primitiveType or 'Unknown',
                    layerName = layer_name,
                    visible = or_null(obj.visible),
                    mapX = or_null(obj.mapX),
                    mapY = or_null(obj.mapY),
                    colorString = or_null(obj.colorString),
                    fillColorString = or_null(obj.fillColorString),
                    style = or_null(obj.style),
                    thickness = or_null(obj.thickness),
                    text = or_null(obj.text),
                    location = JSON_NULL,
                    points = JSON_NULL,
                    lineMode = JSON_NULL,
                    closed = JSON_NULL,
                    polygonMode = JSON_NULL,
                    radius = JSON_NULL,
                    r1 = JSON_NULL,
                    r2 = JSON_NULL,
                    width = JSON_NULL,
                    height = JSON_NULL,
                    length = JSON_NULL,
                    angle = JSON_NULL,
                    font = JSON_NULL,
                    fontSize = JSON_NULL,
                    borderThickness = JSON_NULL,
                    file = JSON_NULL,
                    scale = JSON_NULL
                }

                local origin_x = obj.mapX
                local origin_y = obj.mapY
                if origin_x ~= nil and origin_y ~= nil then
                    local lat, lng = Terrain.convertMetersToLatLon(origin_x, origin_y)
                    drawing.location = {
                        lat = lat,
                        lng = lng
                    }
                end

                if drawing.primitiveType == 'Line' then
                    drawing.lineMode = or_null(obj.lineMode)
                    drawing.closed = or_null(obj.closed)
                elseif drawing.primitiveType == 'Polygon' then
                    drawing.polygonMode = or_null(obj.polygonMode)
                    drawing.radius = or_null(obj.radius)
                    drawing.r1 = or_null(obj.r1)
                    drawing.r2 = or_null(obj.r2)
                    drawing.width = or_null(obj.width)
                    drawing.height = or_null(obj.height)
                    drawing.length = or_null(obj.length)
                    drawing.angle = or_null(obj.angle)
                elseif drawing.primitiveType == 'TextBox' then
                    drawing.angle = or_null(obj.angle)
                    drawing.font = or_null(obj.font)
                    drawing.fontSize = or_null(obj.fontSize)
                    drawing.borderThickness = or_null(obj.borderThickness)
                elseif drawing.primitiveType == 'Icon' then
                    drawing.angle = or_null(obj.angle)
                    drawing.scale = or_null(obj.scale)
                    drawing.file = or_null(obj.file)
                else
                    drawing.angle = or_null(obj.angle)
                end

                local pts = obj.points or obj.polygon
                if pts and origin_x ~= nil and origin_y ~= nil then
                    drawing.points = {}
                    for _, pt in ipairs(pts) do
                        local pt_x = origin_x + (pt.x or 0)
                        local pt_y = origin_y + (pt.y or 0)
                        local pt_lat, pt_lng = Terrain.convertMetersToLatLon(pt_x, pt_y)
                        table.insert(drawing.points, {
                            lat = pt_lat,
                            lng = pt_lng
                        })
                    end
                end

                table.insert(layer_drawings, drawing)
            end
        end

        if #layer_drawings > 0 then
            msg.drawings[layer_name] = layer_drawings
        end
    end

    utils.sendBotTable(msg, json.channel)
end

function dcsbot.getMissionUnit(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getMissionUnit()')
    net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.getMissionUnit(' .. utils.basicSerialize(json.name) .. ', ' .. utils.basicSerialize(json.channel) .. ')') .. ')')
end

function dcsbot.sendChatMessage(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: sendChatMessage()')
	local message = json.message
	if (json.from) then
		message = json.from .. ': ' .. message
	end
	if json.to then
		if net.get_player_info(json.to) then
			net.send_chat_to(message, json.to)
		end
	else
		net.send_chat(message, true)
	end
end

function dcsbot.sendPopupMessage(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: sendPopupMessage()')

    local message = json.message
    if json.from then
        message = json.from .. ': ' .. message
    end

    local time = json.time or 10

    -- serialize each argument individually
    local code = string.format(
        [[dcsbot.sendPopupMessage2(%s, %s, %s, %s)]],
        utils.basicSerialize(json.to),
        utils.basicSerialize(json.id),
        utils.basicSerialize(message),
        tostring(time)
    )

    -- now serialize the whole call that will be executed in the mission env
    net.dostring_in('mission',
        'a_do_script(' .. utils.basicSerialize(code) .. ')')
end

function dcsbot.playSound(json)
	log.write('DCSServerBot', log.DEBUG, 'Mission: playSound()')
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.playSound2(' .. utils.basicSerialize(json.to) .. ', ' .. utils.basicSerialize(json.id) .. ', ' .. utils.basicSerialize(json.sound) .. ')') .. ')')
end

local function setUserRoles(json)
    dcsbot.userInfo[json.ucid] = dcsbot.userInfo[json.ucid] or {}
    dcsbot.userInfo[json.ucid].roles = json.roles
    local plist = net.get_player_list()

    for i = 2, #plist do
        if (net.get_player_info(plist[i], 'ucid') == json.ucid) then
            name = net.get_player_info(plist[i], 'name')
            break
        end
    end
    if name then
        local script = ''
        if json.discord_id then
            script = script .. 'dcsbot._setDiscordID(' .. utils.basicSerialize(name) .. ', ' .. utils.basicSerialize(json.discord_id) .. ')\n'
        end
        script = script .. 'dcsbot._setUserRoles(' .. utils.basicSerialize(name) .. ', ' .. utils.basicSerialize(net.lua2json(json.roles)) .. ')'
        net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize(script) .. ')')
    end
end

function dcsbot.uploadUserRoles(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: uploadUserRoles()')
    if json.batch then
        for _, user_role in ipairs(json.batch) do
            setUserRoles(user_role)
        end
    else
        setUserRoles(json)
    end
end

function dcsbot.addExtension(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: addExtension()')
    local script = 'dcsbot._addExtension(' .. utils.basicSerialize(json.extension) .. ')'
    net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize(script) .. ')')
    dcsbot.extensions[json.extension] = True
end

function dcsbot.removeExtension(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: removeExtension()')
    local script = 'dcsbot._removeExtension(' .. utils.basicSerialize(json.extension) .. ')'
    net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize(script) .. ')')
    dcsbot.extensions[json.extension] = nil
end

function dcsbot.kick(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: kick()')
    if json.id then
        net.kick(json.id, json.reason)
        return
    end
    local plist = net.get_player_list()
    for i = 2, #plist do
        if ((json.ucid and net.get_player_info(plist[i], 'ucid') == json.ucid) or
                (json.name and net.get_player_info(plist[i], 'name') == json.name)) then
            net.kick(plist[i], json.reason)
            break
        end
    end
end

function dcsbot.force_player_slot(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: force_player_slot()')
    net.force_player_slot(json.playerID, json.sideID or 0, json.slotID or '')
    if json.reason ~= 'n/a' then
        net.send_chat_to(reason, json.playerID)
    end
end

local function relative_date(ts)
    local now   = os.time()     -- seconds since 1970‑01‑01 UTC
    local diff  = ts - now      -- seconds left

    local sign  = diff < 0 and "-" or ""
    diff = math.abs(diff)

    local days   = math.floor(diff / 86400)
    diff = diff % 86400
    local hours  = math.floor(diff / 3600)
    diff = diff % 3600
    local minutes = math.floor(diff / 60)

    return string.format("%s%dd %02dh %02dm",
        sign, days, hours, minutes)
end

local function single_ban(json)
    local banned_until = json.banned_until or 'never'
    if tonumber(banned_until) ~= nil then
        local ts = tonumber(json.banned_until)
        banned_until = 'in ' .. relative_date(ts) .. ' at ' .. os.date("!%Y-%m-%d %H:%M (UTC)", ts)
    end
    local reason = json.reason .. '.\nExpires ' .. banned_until
    dcsbot.banList[json.ucid] = reason
    local plist = net.get_player_list()
    for i = 2, #plist do
        if net.get_player_info(plist[i], 'ucid') == json.ucid then
            net.kick(plist[i], reason)
            ipaddr = utils.getIP(net.get_player_info(plist[i], 'ipaddr'))
            dcsbot.banList[ipaddr] = json.ucid
            break
        end
    end
end

function dcsbot.ban(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: ban()')
    -- do we run a batch upload?
    if json.batch then
        for _, ban in ipairs(json.batch) do
            single_ban(ban)
        end
    else
        single_ban(json)
    end
end

function dcsbot.unban(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: unban()')
	dcsbot.banList[json.ucid] = nil
end

function dcsbot.lock_player(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: lock_player()')
	dcsbot.locked[json.ucid] = true
end

function dcsbot.unlock_player(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: unlock_player()')
	dcsbot.locked[json.ucid] = nil
end

function dcsbot.mute_player(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: mute_player()')
	dcsbot.muted[json.ucid] = true
end

function dcsbot.unmute_player(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: unmute_player()')
	dcsbot.muted[json.ucid] = nil
end

function dcsbot.lock_server(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: lock_server()')
    dcsbot.server_locked = true

    if json.message then
        local m = dcsbot.params.mission.messages
        m.message_server_locked_old, m.message_server_locked = m.message_server_locked, json.message
    end
end

function dcsbot.unlock_server(_json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: unlock_server()')
	dcsbot.server_locked = false

    -- reset the message to default
    local m = dcsbot.params.mission.messages
    m.message_server_locked = m.message_server_locked_old
end

function dcsbot.makeScreenshot(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: makeScreenshot()')
    net.screenshot_request(json.id)
end

function dcsbot.getScreenshots(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getScreenshots()')
    local msg = {
        command = "getScreenshots",
        screens = net.get_player_info(json.id, 'screens')
    }
    utils.sendBotTable(msg, json.channel)
end

function dcsbot.deleteScreenshot(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: deleteScreenshot()')
    net.screenshot_del(json.id, json.key)
end

function dcsbot.setFog(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: setFog()')
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.setFog(' .. tonumber(json.visibility) .. ',' .. tonumber(json.thickness) .. ',' .. utils.basicSerialize(json.channel) .. ')') .. ')')
end

function dcsbot.getFog(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: getFog()')
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.getFog(' .. utils.basicSerialize(json.channel) .. ')') .. ')')
end

function dcsbot.setFogAnimation(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: setFogAnimation()')
    local animation = '{'
    for _i, value in pairs(json.values) do
        animation = animation .. '{' .. tonumber(value[1]) .. ',' .. tonumber(value[2]) .. ',' .. tonumber(value[3]) .. '},'
    end
    animation = animation .. '}'
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.setFogAnimation(' .. animation .. ',' .. utils.basicSerialize(json.channel) .. ')') .. ')')
end

function dcsbot.createMenu(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: createMenu()')
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.createMenu(' .. tonumber(json.playerID) .. ',' .. tonumber(json.groupID) .. ',' .. utils.basicSerialize(net.lua2json(json.menu)) .. ')') .. ')')
end

function dcsbot.deleteMenu(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: deleteMenu()')
    local groupID = tonumber(json.groupID)
    if not groupID then
        log.write('DCSServerBot', log.DEBUG, 'Mission: deleteMenu() skipped, no group id')
        return
    end
	net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize('dcsbot.deleteMenu(' .. groupID .. ')') .. ')')
end

function dcsbot.endMission(json)
    log.write('DCSServerBot', log.DEBUG, 'Mission: endMission()')
	net.dostring_in('mission', 'a_end_mission(' .. utils.basicSerialize(json.winner or '') .. ',' .. utils.basicSerialize(json.message or '') .. ',' .. (json.time or 0) .. ')')
end

function dcsbot.convertMetersToLatLon(json)
    local lat, lon = Terrain.convertMetersToLatLon(json.x, json.y)
    local msg = {
        command = "convertMetersToLatLon",
        lat = lat,
        lon = lon
    }
    utils.sendBotTable(msg, json.channel)
end

function dcsbot.convertLatLonToMeters(json)
    local x, y = Terrain.convertLatLonToMeters(json.lat, json.lon)
    local msg = {
        command = "convertLatLonToMeters",
        x = x,
        y = y
    }
    utils.sendBotTable(msg, json.channel)
end
