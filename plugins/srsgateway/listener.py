from core import EventListener, Server, event
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .commands import SrsGateway


class SrsGatewayListener(EventListener["SrsGateway"]):
    """The mission speaks on SRS through dcsbot.sendBotTable({command = "srsSay" | "srsPlay", ...})."""

    @event(name="srsSay")
    async def srsSay(self, server: Server, data: dict) -> None:
        # returns at once: the request runs in the background, the event loop of the bus does not wait
        self.plugin.submit(server, "say", data)

    @event(name="srsPlay")
    async def srsPlay(self, server: Server, data: dict) -> None:
        self.plugin.submit(server, "play", data)
