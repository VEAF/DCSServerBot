import asyncio

from core import EventListener, Player, Server, chat_command
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .commands import Sitac

#: the most minutes a pilot may ask for; the website keeps less in its memory (2 h) and says so
MAX_MINUTES = 24 * 60
#: what a pilot may type after the command, and the action of the website it asks for
WORDS = {
    'status': 'status', 'etat': 'status', 'état': 'status',
    'save': 'save', 'sauve': 'save',
    'start': 'start',
    'stop': 'stop',
}


def parse(params: list[str], max_minutes: int) -> tuple[str, int | None] | None:
    """(action, minutes) of what follows the command; None when it does not read.

    Nothing = the state. `save` needs its minutes, `start` may have some; the others take none."""
    if not params:
        return 'status', None
    action = WORDS.get(params[0].casefold())
    if action is None or len(params) > 2:
        return None
    if len(params) == 1:
        return (None if action == 'save' else (action, None))
    if action not in ('save', 'start') or not params[1].isdigit():
        return None
    minutes = int(params[1])
    return (action, minutes) if 1 <= minutes <= max_minutes else None


class SitacListener(EventListener["Sitac"]):
    """The chat command: the website acts in the name of the player who typed it."""

    def __init__(self, plugin: "Sitac"):
        super().__init__(plugin)
        self._tasks: set[asyncio.Task] = set()

    def usage(self) -> str:
        command = f"{self.prefix}{self.sitac.name}"
        return (f"{command} : état de l'enregistrement de la SITAC\n"
                f"{command} save <minutes> : sauvegarde les dernières minutes de vol\n"
                f"{command} start [minutes] : démarre le magnétoscope (avec les dernières minutes de vol)\n"
                f"{command} stop : arrête le magnétoscope")

    @chat_command(name="sitac", usage="[save <min> | start [min] | stop]",
                  help="enregistrement de la SITAC : état, sauvegarde, magnétoscope")
    async def sitac(self, server: Server, player: Player, params: list[str]):
        parsed = parse(params or [], MAX_MINUTES)
        if parsed is None:
            await player.sendChatMessage(self.usage())
            return
        action, minutes = parsed
        # the website may take a few seconds: the chat goes on meanwhile
        task = asyncio.create_task(self._ask(server, player, action, minutes))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _ask(self, server: Server, player: Player, action: str, minutes: int | None) -> None:
        try:
            member = player.member if player.verified else None
            message = await self.plugin.call(server, action, ucid=player.ucid,
                                             discord_id=member.id if member else None, minutes=minutes)
            await player.sendChatMessage(message)
        except Exception as ex:  # a background task: nobody else would see it
            self.log.exception(ex)

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
