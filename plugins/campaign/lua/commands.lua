local base 	= _G
local utils	= base.require("DCSServerBotUtils")
local Terrain = base.require('terrain')
local Sim   = base.Sim
local dcsbot= base.dcsbot

-- The version of this file, announced to the bot with each command of the website (actions.HOOK_VERSION). DCS loads this
-- file when it STARTS: after an update of the plugin, a server that was not restarted keeps the old file and ignores
-- the commands it lacks without a word. The bot hears no version then, and says so instead of « no answer ».
-- Raise it, and actions.HOOK_VERSION, when a command or a field is added here.
local HOOK_VERSION = 1

local function announce()
    utils.sendBotTable({ command = 'campaignHook', version = HOOK_VERSION })
end

-- Open or renew the live feed of a VMCT mission, a campaign or not (VEAF scripts' veafLive; veafCampaign before VMCT
-- FEAT-SITAC-LIVE-ANY-MISSION): the mission sends the players' aircraft and the ground units to the bot until the lease
-- runs out. A mission without the function ignores it. `weather` says whether the bot waits for the mission's weather
-- (VMCT FEAT-SITAC-LIVE-WEATHER): veafLive sends it once; an older veafLive ignores the second argument, and a bot that
-- does not say it gets nil, for which the mission sends its weather when a lease opens. Not a new command: a hook of
-- before it still works, so HOOK_VERSION stays.
function dcsbot.campaignRealtimeLease(json)
    log.write('DCSServerBot', log.DEBUG, 'Campaign: campaignRealtimeLease()')
    announce()
    local seconds = math.floor(tonumber(json.seconds) or 60)
    local weather = json.weather == nil and 'nil' or tostring(json.weather == true)
    local script = string.format(
        'if veafLive and veafLive.lease then veafLive.lease(%d, %s) '
        .. 'elseif veafCampaign and veafCampaign.realtimeLease then veafCampaign.realtimeLease(%d) end',
        seconds, weather, seconds)
    net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize(script) .. ')')
end

-- Ask the mission which campaign it runs, if any (VMCT, VEAF/website-2026#356): it answers with campaignMissionStarted, as
-- it does by itself when it loads. A mission without the function ignores it. Nobody waits for the answer: with a hook of
-- before it the bot does not know the mission until its next load, so HOOK_VERSION stays.
function dcsbot.campaignMissionRequest(json)
    log.write('DCSServerBot', log.DEBUG, 'Campaign: campaignMissionRequest()')
    announce()
    local script = 'if veafLive and veafLive.announceMission then veafLive.announceMission() end'
    net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize(script) .. ')')
end

-- The whitelisted fields of a table, as a Lua table literal: numbers, texts and booleans only.
local function literal(source, fields)
    local parts = {}
    for _, field in ipairs(fields) do
        local value = source[field]
        if type(value) == 'number' then
            table.insert(parts, string.format('[%q] = %.10g', field, value))
        elseif type(value) == 'string' then
            table.insert(parts, string.format('[%q] = %s', field, utils.basicSerialize(value)))
        elseif type(value) == 'boolean' then
            table.insert(parts, string.format('[%q] = %s', field, tostring(value)))
        end
    end
    return table.concat(parts, ', ')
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
    announce()
    local request = '{' .. literal(json, ACTION_FIELDS) .. '}'
    local script = 'if veafLive and veafLive.websiteAction then veafLive.websiteAction(' .. request .. ') '
        .. 'elseif veafCampaignEconomy and veafCampaignEconomy.websiteAction then '
        .. 'veafCampaignEconomy.websiteAction(' .. request .. ') end'
    net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize(script) .. ')')
end

-- Hand the mission a message of its server's tactical notes (VMCT FEAT-SITAC-LIVE-FEEDBACK, plugins/campaign/notes.py):
-- veafLive draws them on their side's F10 map. A mission without the function ignores them.
local NOTE_FIELDS = { "id", "side", "kind", "text", "author", "lat", "lon" }
function dcsbot.campaignNotes(json)
    log.write('DCSServerBot', log.DEBUG, 'Campaign: campaignNotes()')
    announce()
    local notes = {}
    for _, note in ipairs(json.notes or {}) do
        table.insert(notes, '{' .. literal(note, NOTE_FIELDS) .. '}')
    end
    local script = 'if veafLive and veafLive.setNotes then veafLive.setNotes({'
        .. literal(json, { "id", "theatre", "first", "last" }) .. ', notes = {' .. table.concat(notes, ', ') .. '}}) end'
    net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize(script) .. ')')
end

-- What DCS gives for a point of the map (VMCT FEAT-CAMPAIGN-SITAC-ELEVATION 02, plugins/campaign/point.py): the terrain
-- elevation, the MGRS and the latitude and longitude back, computed here, in the hook environment, with the very calls
-- of the F10 map's coordinates window (DCS Scripts/UI/coords_info.lua). `inside` says whether the point is within the
-- map's bounds (the mission editor's SW_bound and NE_bound, in km; true when the map gives none); `theatre` is the map
-- the server runs. A failing call answers its `error`, at once.
function dcsbot.campaignPoint(json)
    log.write('DCSServerBot', log.DEBUG, 'Campaign: campaignPoint()')
    announce()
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
