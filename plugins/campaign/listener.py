from core import EventListener, Server, event
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .commands import Campaign


class CampaignListener(EventListener["Campaign"]):
    """The live feed of any VMCT mission, a campaign or not: the mission sends it through ``dcsbot.sendBotTable`` while a lease
    runs (see ``live.py``).  A server with no instance on this node is ignored: the routes serve the local node's
    instances only."""

    @event(name="onMissionLoadEnd")
    async def onMissionLoadEnd(self, server: Server, _: dict) -> None:
        if server.instance:
            self.plugin.service.mission_loaded(server.instance.name)

    @event(name="campaignLivePlayers")
    async def campaignLivePlayers(self, server: Server, data: dict) -> None:
        if server.instance:
            self.plugin.service.feed.on_players(server.instance.name, data)

    @event(name="campaignLiveUnits")
    async def campaignLiveUnits(self, server: Server, data: dict) -> None:
        if server.instance:
            self.plugin.service.feed.on_units(server.instance.name, data)

    @event(name="campaignLiveAirfields")
    async def campaignLiveAirfields(self, server: Server, data: dict) -> None:
        if server.instance:
            self.plugin.service.feed.on_airfields(server.instance.name, data)

    @event(name="campaignLiveWeather")
    async def campaignLiveWeather(self, server: Server, data: dict) -> None:
        if server.instance:
            self.plugin.service.feed.on_weather(server.instance.name, data)

    @event(name="campaignHook")
    async def campaignHook(self, server: Server, data: dict) -> None:
        # the version of ``lua/commands.lua`` this DCS server runs, told with each command of the website
        if server.instance:
            self.plugin.service.hook_told(server.instance.name, data)

    @event(name="campaignMissionStarted")
    async def campaignMissionStarted(self, server: Server, data: dict) -> None:
        # the mission's scripts are up: they ask for the server's tactical notes (``notes.py``)
        if server.instance:
            await self.plugin.service.mission_started(server.instance.name, data)

    @event(name="campaignRefresh")
    async def campaignRefresh(self, server: Server, data: dict) -> None:
        if server.instance:
            await self.plugin.service.refreshed(server.instance.name, data)

    @event(name="campaignActionResult")
    async def campaignActionResult(self, server: Server, data: dict) -> None:
        # the answer of a website action (``actions.py``), matched to its request by id
        self.plugin.service.answers.answer(data)
