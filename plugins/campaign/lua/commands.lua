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

-- The fields of a website action (plugins/campaign/actions.py) handed to the mission, in a Lua table literal.
local ACTION_FIELDS = { "id", "user", "role", "level", "kind", "lat", "lon", "text", "action", "item", "target",
                        "upgrade", "zone", "from", "to" }

-- Run a website user's action in a persistent campaign (VEAF scripts): a VEAF marker command at a map point, or an
-- action of the players' campaign menu. The mission answers with campaignActionResult; a mission without the function
-- ignores it, and the bot answers no_answer.
function dcsbot.campaignAction(json)
    log.write('DCSServerBot', log.DEBUG, 'Campaign: campaignAction()')
    local parts = {}
    for _, field in ipairs(ACTION_FIELDS) do
        local value = json[field]
        if type(value) == 'number' then
            table.insert(parts, string.format('[%q] = %.10g', field, value))
        elseif type(value) == 'string' then
            table.insert(parts, string.format('[%q] = %s', field, utils.basicSerialize(value)))
        end
    end
    local script = 'if veafCampaignEconomy and veafCampaignEconomy.websiteAction then '
        .. 'veafCampaignEconomy.websiteAction({' .. table.concat(parts, ', ') .. '}) end'
    net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize(script) .. ')')
end
