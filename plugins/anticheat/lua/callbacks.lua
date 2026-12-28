local base   = _G
local utils  = base.require("DCSServerBotUtils")
local anticheat = anticheat or {}

-- Hook environment. The mission side is installed on every mission load; the sampler itself
-- lives in the mission scripting environment (mission.lua).
function anticheat.onMissionLoadEnd()
    log.write('DCSServerBot', log.DEBUG, 'Anticheat: onMissionLoadEnd()')
    utils.loadScript('anticheat/mission.lua')
end

Sim.setUserCallbacks(anticheat)
