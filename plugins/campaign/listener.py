from core import EventListener, Server, event
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .commands import Campaign


class CampaignListener(EventListener["Campaign"]):
    """The live feed of a persistent campaign: the mission sends it through ``dcsbot.sendBotTable`` while a lease
    runs (see ``live.py``).  A server with no instance on this node is ignored: the routes serve the local node's
    instances only."""

    @event(name="campaignLivePlayers")
    async def campaignLivePlayers(self, server: Server, data: dict) -> None:
        if server.instance:
            self.plugin.service.feed.on_players(server.instance.name, data)

    @event(name="campaignLiveUnits")
    async def campaignLiveUnits(self, server: Server, data: dict) -> None:
        if server.instance:
            self.plugin.service.feed.on_units(server.instance.name, data)

    @event(name="campaignRefresh")
    async def campaignRefresh(self, server: Server, data: dict) -> None:
        if server.instance:
            await self.plugin.service.refreshed(server.instance.name, data)

    @event(name="campaignActionResult")
    async def campaignActionResult(self, server: Server, data: dict) -> None:
        # the answer of a website action (``actions.py``), matched to its request by id
        self.plugin.service.answers.answer(data)
