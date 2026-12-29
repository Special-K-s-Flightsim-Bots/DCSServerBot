local base   = _G
local utils  = base.require("DCSServerBotUtils")
local dcsbot = base.dcsbot

-- Hook environment: commands the bot reaches with send_to_dcs(). Each one is forwarded into
-- the mission scripting environment, where the sampler lives.
function dcsbot.startSampling(json)
    log.write('DCSServerBot', log.DEBUG, 'Anticheat: startSampling()')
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
