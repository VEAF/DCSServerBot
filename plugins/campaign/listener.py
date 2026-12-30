import asyncio

from core import EventListener, Server, Status, event
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .commands import Campaign

#: seconds after onSimulationStart before the bot asks a mission that said nothing which campaign it runs: its scripts
#: have run by then (the srsgateway plugin waits as long for the radio channels)
REQUEST_AFTER_START_SECONDS = 10


def is_local(server: Server) -> bool:
    """Whether the server is this node's.  The master hears every node's servers, and what a mission says is kept by
    instance name, which two nodes may share."""
    return server.instance is not None and not server.is_remote


class CampaignListener(EventListener["Campaign"]):
    """The live feed of any VMCT mission, a campaign or not: the mission sends it through ``dcsbot.sendBotTable`` while a lease
    runs (see ``live.py``).  A server with no instance on this node is ignored: the routes serve the local node's
    instances only."""

    @event(name="onMissionLoadEnd")
    async def onMissionLoadEnd(self, server: Server, _: dict) -> None:
        if is_local(server):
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
        # the mission's scripts are up: they say which campaign runs, and ask for the server's tactical notes
        # (``notes.py``)
        if is_local(server):
            await self.plugin.service.mission_started(server.instance.name, data)

    @event(name="onSimulationStart")
    async def onSimulationStart(self, server: Server, _: dict) -> None:
        # the mission says it 5 s of mission time after its start, which a server paused while empty may never reach
        if is_local(server):
            asyncio.create_task(self._request_mission_later(server))

    async def _request_mission_later(self, server: Server) -> None:
        await asyncio.sleep(REQUEST_AFTER_START_SECONDS)
        if is_local(server) and server.status in (Status.RUNNING, Status.PAUSED) \
                and not self.plugin.service.mission_known(server.instance.name):
            await self.plugin.request_mission(server)

    @event(name="registerDCSServer")
    async def registerDCSServer(self, server: Server, data: dict) -> None:
        # the bot (re)started while a mission runs: what the mission said is lost
        if is_local(server) and data.get('current_mission'):
            asyncio.create_task(self.plugin.request_mission(server))

    @event(name="campaignRefresh")
    async def campaignRefresh(self, server: Server, data: dict) -> None:
        if server.instance:
            await self.plugin.service.refreshed(server.instance.name, data)

    @event(name="campaignActionResult")
    async def campaignActionResult(self, server: Server, data: dict) -> None:
        # the answer of a website action (``actions.py``), matched to its request by id
        self.plugin.service.answers.answer(data)
