local base 	= _G
local utils	= base.require("DCSServerBotUtils")
local dcsbot= base.dcsbot

-- The bot asks the running mission for its radio channels again (VEAF scripts, veafRadioPresets): after a bot
-- restart, or a message lost on the way. The mission answers with a radioPresets table.
-- A mission without the module ignores it.
function dcsbot.radioPresetsRequest(json)
    log.write('DCSServerBot', log.DEBUG, 'SrsGateway: radioPresetsRequest()')
    local script = 'if veafRadioPresets and veafRadioPresets.send then veafRadioPresets.send() end'
    net.dostring_in('mission', 'a_do_script(' .. utils.basicSerialize(script) .. ')')
end
