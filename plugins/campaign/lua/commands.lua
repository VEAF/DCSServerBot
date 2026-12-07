local base 	= _G
local utils	= base.require("DCSServerBotUtils")
local dcsbot= base.dcsbot

-- Open or renew the live feed of a persistent campaign (VEAF scripts): the mission sends the players' aircraft
-- and the ground units to the bot until the lease runs out. A mission without the function ignores it.
function dcsbot.campaignRealtimeLease(json)
    log.write('DCSServerBot', log.DEBUG, 'Campaign: campaignRealtimeLease()')
    local seconds = math.floor(tonumber(json.seconds) or 60)
    local script = string.format(
        'if veafCampaign and veafCampaign.realtimeLease then veafCampaign.realtimeLease(%d) end', seconds)
    net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize(script) .. ')')
end
