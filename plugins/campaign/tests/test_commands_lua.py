"""Tests of ``lua/commands.lua``, the hook side of the campaign plugin: the scripts it hands the mission must call VMCT's
``veafLive`` when the mission has it (VMCT FEAT-SITAC-LIVE-ANY-MISSION), and the older campaign functions otherwise.

The hook file runs in lupa with stand-ins for DCSServerBot's hook globals; the script it hands ``net.dostring_in`` is
then run in a second Lua state standing for the mission.
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

lupa = pytest.importorskip("lupa")

COMMANDS = PROJECT_ROOT / "plugins" / "campaign" / "lua" / "commands.lua"

HOOK = r"""
dcsbot = {}
sent = {}
bot = {}
log = { write = function() end, DEBUG = 0, ERROR = 1 }
net = { dostring_in = function(env, code) table.insert(sent, { env = env, code = code }) end }
local utils = { basicSerialize = function(s) return string.format('%q', s) end, sendBotTable = function(t) table.insert(bot, t) end }
require = function(name) if name == 'DCSServerBotUtils' then return utils end return {} end
"""


def hook():
    runtime = lupa.LuaRuntime(unpack_returned_tuples=True)
    runtime.execute(HOOK)
    runtime.execute(COMMANDS.read_text(encoding="utf-8"))
    return runtime


def mission_script(runtime):
    """The script the hook handed the mission: the argument of its ``a_do_script``."""
    code = runtime.globals().sent[1].code
    return lupa.LuaRuntime().eval(code[len("a_do_script("):-1])


MISSION_WITH_LIVE = """
calls = {}
veafLive = {
  lease = function(seconds, weather) table.insert(calls, 'live.lease ' .. seconds .. ' ' .. tostring(weather)) end,
  websiteAction = function(r) table.insert(calls, 'live.action ' .. r.kind .. ' ' .. tostring(r.side) .. ' ' .. r.text) end,
}
veafCampaign = { realtimeLease = function() table.insert(calls, 'campaign.lease') end }
veafCampaignEconomy = { websiteAction = function() table.insert(calls, 'economy.action') end }
"""

MISSION_WITHOUT_LIVE = """
calls = {}
veafCampaign = { realtimeLease = function(seconds) table.insert(calls, 'campaign.lease ' .. seconds) end }
veafCampaignEconomy = { websiteAction = function(r) table.insert(calls, 'economy.action ' .. r.kind) end }
"""


def run_in_mission(script, mission):
    runtime = lupa.LuaRuntime()
    runtime.execute(mission)
    runtime.execute(script)
    calls = runtime.globals().calls
    return [calls[i] for i in range(1, len(calls) + 1)]


def lease_script(seconds, **extra):
    runtime = hook()
    runtime.globals().dcsbot.campaignRealtimeLease(runtime.table_from({"seconds": seconds, **extra}))
    return mission_script(runtime)


def action_script(request):
    runtime = hook()
    runtime.globals().dcsbot.campaignAction(runtime.table_from(request))
    return mission_script(runtime)


def test_the_lease_goes_to_veaf_live():
    assert run_in_mission(lease_script(45), MISSION_WITH_LIVE) == ["live.lease 45 nil"]


@pytest.mark.parametrize("weather, said", [(True, "true"), (False, "false")])
def test_the_lease_says_whether_the_bot_waits_for_the_weather(weather, said):
    # VMCT FEAT-SITAC-LIVE-WEATHER: the mission sends its weather once, when the bot asks for it
    assert run_in_mission(lease_script(45, weather=weather), MISSION_WITH_LIVE) == [f"live.lease 45 {said}"]


def test_a_mission_of_before_the_weather_takes_the_lease_as_before():
    older = MISSION_WITH_LIVE.replace("lease = function(seconds, weather) table.insert(calls, 'live.lease ' .. seconds .. ' ' .. tostring(weather)) end",
                                      "lease = function(seconds) table.insert(calls, 'live.lease ' .. seconds) end")
    assert run_in_mission(lease_script(45, weather=True), older) == ["live.lease 45"]


def test_the_lease_falls_back_on_the_campaign_before_veaf_live():
    assert run_in_mission(lease_script(45), MISSION_WITHOUT_LIVE) == ["campaign.lease 45"]


def test_the_lease_is_ignored_by_a_mission_without_either():
    assert run_in_mission(lease_script(45), "calls = {}") == []


REQUEST = {"id": "a1", "user": "Zip \"the\" pilot", "role": "game_master", "level": 90, "kind": "marker", "lat": 42.5,
           "lon": 41.25, "text": "_spawn group, name sa6", "side": "red", "ignored": "x"}


def test_an_action_goes_to_veaf_live_with_its_side():
    assert run_in_mission(action_script(REQUEST), MISSION_WITH_LIVE) == [
        "live.action marker red _spawn group, name sa6"]


def test_an_action_falls_back_on_the_campaign_economy_before_veaf_live():
    assert run_in_mission(action_script(REQUEST), MISSION_WITHOUT_LIVE) == ["economy.action marker"]


def test_the_bot_asks_the_mission_which_campaign_it_runs():
    # GIVEN
    runtime = hook()

    # WHEN
    runtime.globals().dcsbot.campaignMissionRequest(runtime.table_from({}))

    # THEN a mission that can say does, an older one ignores it, and the hook told its version
    script = mission_script(runtime)
    mission = "calls = {} veafLive = { announceMission = function() table.insert(calls, 'announce') end }"
    assert run_in_mission(script, mission) == ["announce"]
    assert run_in_mission(script, MISSION_WITH_LIVE) == []
    assert run_in_mission(script, MISSION_WITHOUT_LIVE) == []
    assert runtime.globals().bot[1].command == "campaignHook"
