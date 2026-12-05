from core import EventListener, Server, event
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .commands import VeafPilots


class VeafPilotsListener(EventListener["VeafPilots"]):
    """A link made or removed changes who gets a level: regenerate the pilots file."""

    @event(name="onMemberLinked")
    async def onMemberLinked(self, _server: Server | None, data: dict) -> None:
        # as an exception, "server" might be empty here: the link is not tied to a server
        self.plugin.request_regeneration(f"UCID {data.get('ucid')} linked")

    @event(name="onMemberUnlinked")
    async def onMemberUnlinked(self, _server: Server | None, data: dict) -> None:
        self.plugin.request_regeneration(f"UCID {data.get('ucid')} unlinked")
