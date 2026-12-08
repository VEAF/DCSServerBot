import asyncio

from core import EventListener, Server, event
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .commands import SrsGateway


class SrsGatewayListener(EventListener["SrsGateway"]):
    """The mission speaks on SRS through dcsbot.sendBotTable({command = "srsSay" | "srsPlay", ...}),
    and publishes its radio channels with {command = "radioPresets", ...} (see ``presets.py``).

    A server with no instance on this node is ignored for the channels: the route serves the local node's
    instances only."""

    @event(name="srsSay")
    async def srsSay(self, server: Server, data: dict) -> None:
        # returns at once: the request runs in the background, the event loop of the bus does not wait
        self.plugin.submit(server, "say", data)

    @event(name="srsPlay")
    async def srsPlay(self, server: Server, data: dict) -> None:
        self.plugin.submit(server, "play", data)

    @event(name="radioPresets")
    async def radioPresets(self, server: Server, data: dict) -> None:
        if not server.instance:
            return
        dropped = self.plugin.presets.on_presets(server.instance.name, data)
        if dropped:
            self.log.warning(f"srsgateway: {server.name}: {dropped} radio channel(s) of the mission dropped "
                             f"(no name, bad frequency, side or modulation, or more than the limit).")

    @event(name="onMissionLoadBegin")
    async def onMissionLoadBegin(self, server: Server, _data: dict) -> None:
        if server.instance:
            self.plugin.presets.clear(server.instance.name)

    @event(name="onSimulationStop")
    async def onSimulationStop(self, server: Server, _data: dict) -> None:
        if server.instance:
            self.plugin.presets.clear(server.instance.name)

    @event(name="registerDCSServer")
    async def registerDCSServer(self, server: Server, data: dict) -> None:
        # the bot (re)connects to a server: a running mission sends its channels again, a mission without the
        # VEAF module ignores the request (lua/commands.lua)
        if data.get('current_mission'):
            asyncio.create_task(server.send_to_dcs({"command": "radioPresetsRequest"}))
