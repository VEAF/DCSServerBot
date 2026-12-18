import asyncio

from core import EventListener, Server, Status, event
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .commands import SrsGateway

#: after onSimulationStart, when the mission's scripts have run: the smooth pause of the VEAF servers
#: (servers.yaml, smooth_pause: 5) runs the mission a few seconds, then pauses it again
REQUEST_AFTER_START_SECONDS = 10


class SrsGatewayListener(EventListener["SrsGateway"]):
    """The mission speaks on SRS through dcsbot.sendBotTable({command = "srsSay" | "srsPlay", ...}),
    and publishes its radio channels with {command = "radioPresets", ...} (see ``presets.py``).

    It also gives the gateway each server's mission time (``getMissionUpdate``, which the monitoring asks DCS for
    every minute; asked again at start, pause and resume), so that the radio recordings keep it.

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

    @event(name="getMissionUpdate")
    async def getMissionUpdate(self, server: Server, data: dict) -> None:
        # the monitoring also asks a stopped or loading server, whose mission time means nothing
        if server.status in (Status.RUNNING, Status.PAUSED):
            self.plugin.report_clock(server, data.get('mission_time'), data.get('pause'))

    @event(name="onSimulationPause")
    async def onSimulationPause(self, server: Server, _data: dict) -> None:
        await self.plugin.request_clock(server)

    @event(name="onSimulationResume")
    async def onSimulationResume(self, server: Server, _data: dict) -> None:
        await self.plugin.request_clock(server)

    @event(name="onSimulationStart")
    async def onSimulationStart(self, server: Server, _data: dict) -> None:
        await self.plugin.request_clock(server)
        # The mission sends its list 1 s of mission time after its start, which a paused empty server may never
        # reach; ask again once its scripts have run (a_do_script also runs while the mission is paused)
        if server.instance:
            asyncio.create_task(self._request_presets_later(server))

    async def _request_presets_later(self, server: Server) -> None:
        await asyncio.sleep(REQUEST_AFTER_START_SECONDS)
        if server.status in (Status.RUNNING, Status.PAUSED):
            await server.send_to_dcs({"command": "radioPresetsRequest"})

    @event(name="registerDCSServer")
    async def registerDCSServer(self, server: Server, data: dict) -> None:
        # the bot (re)connects to a server: a running mission sends its channels again, a mission without the
        # VEAF module ignores the request (lua/commands.lua)
        if data.get('current_mission'):
            asyncio.create_task(server.send_to_dcs({"command": "radioPresetsRequest"}))
