local base 	= _G
local utils	= base.require("DCSServerBotUtils")
local Terrain = base.require('terrain')
local Sim   = base.Sim
local dcsbot= base.dcsbot

-- Open or renew the live feed of a VMCT mission, a campaign or not (VEAF scripts' veafLive; veafCampaign before VMCT
-- FEAT-SITAC-LIVE-ANY-MISSION): the mission sends the players' aircraft and the ground units to the bot until the lease
-- runs out. A mission without the function ignores it.
function dcsbot.campaignRealtimeLease(json)
    log.write('DCSServerBot', log.DEBUG, 'Campaign: campaignRealtimeLease()')
    local seconds = math.floor(tonumber(json.seconds) or 60)
    local script = string.format(
        'if veafLive and veafLive.lease then veafLive.lease(%d) '
        .. 'elseif veafCampaign and veafCampaign.realtimeLease then veafCampaign.realtimeLease(%d) end',
        seconds, seconds)
    net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize(script) .. ')')
end

-- The fields of a website action (plugins/campaign/actions.py) handed to the mission, in a Lua table literal.
local ACTION_FIELDS = { "id", "user", "role", "level", "kind", "lat", "lon", "text", "action", "item", "target",
                        "upgrade", "zone", "from", "to", "side" }

-- Run a website user's action in a VMCT mission (VEAF scripts' veafLive, which hands a campaign's to
-- veafCampaignEconomy; veafCampaignEconomy alone before VMCT FEAT-SITAC-LIVE-ANY-MISSION): a VEAF marker command at a
-- map point, or an action of the players' campaign menu. The mission answers with campaignActionResult; a mission
-- without the function ignores it, and the bot answers no_answer.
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
    local request = '{' .. table.concat(parts, ', ') .. '}'
    local script = 'if veafLive and veafLive.websiteAction then veafLive.websiteAction(' .. request .. ') '
        .. 'elseif veafCampaignEconomy and veafCampaignEconomy.websiteAction then '
        .. 'veafCampaignEconomy.websiteAction(' .. request .. ') end'
    net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize(script) .. ')')
end

-- What DCS gives for a point of the map (VMCT FEAT-CAMPAIGN-SITAC-ELEVATION 02, plugins/campaign/point.py): the terrain
-- elevation, the MGRS and the latitude and longitude back, computed here, in the hook environment, with the very calls
-- of the F10 map's coordinates window (DCS Scripts/UI/coords_info.lua). `inside` says whether the point is within the
-- map's bounds (the mission editor's SW_bound and NE_bound, in km; true when the map gives none); `theatre` is the map
-- the server runs. A failing call answers its `error`, at once.
function dcsbot.campaignPoint(json)
    log.write('DCSServerBot', log.DEBUG, 'Campaign: campaignPoint()')
    local msg = { command = 'campaignPoint' }
    local ok, err = base.pcall(function()
        local mission = Sim.getCurrentMission()
        msg.theatre = mission and mission.mission and mission.mission.theatre or nil
        local x, z = Terrain.convertLatLonToMeters(base.tonumber(json.lat), base.tonumber(json.lon))
        local sw, ne = Terrain.GetTerrainConfig('SW_bound'), Terrain.GetTerrainConfig('NE_bound')
        msg.inside = sw == nil or ne == nil or (x >= sw[1] * 1000 and x <= ne[1] * 1000
            and z >= sw[3] * 1000 and z <= ne[3] * 1000)
        msg.elevation = Terrain.GetHeight(x, z)
        msg.mgrs = Terrain.GetMGRScoordinates(x, z)
        msg.lat, msg.lon = Terrain.convertMetersToLatLon(x, z)
    end)
    if not ok then
        log.write('DCSServerBot', log.ERROR, 'Campaign: campaignPoint() failed: ' .. base.tostring(err))
        msg.error = base.tostring(err)
    end
    utils.sendBotTable(msg, json.channel)
end
