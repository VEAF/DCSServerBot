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
#: the words of the mark, whose text is the rest of the line
MARK_WORDS = ('mark', 'marque')
#: the longest mark the website keeps; a longer text is cut
MAX_MARK = 80
EMPTY_MARK = "Il manque le texte de la marque."
#: the line added to every answer of the old command `-sitac`, renamed `-rec` on 2026-12-19
RENAMED = "La commande s'appelle désormais {command}."


def mark_text(text: str) -> str:
    """The text of a mark as the website gets it: blanks collapsed, at most MAX_MARK characters; '' when empty."""
    return ' '.join(' '.join(text.split())[:MAX_MARK].split())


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
        command = f"{self.prefix}{self.rec.name}"
        return (f"{command} : état de l'enregistrement de la SITAC\n"
                f"{command} save <minutes> : sauvegarde les dernières minutes de vol\n"
                f"{command} start [minutes] : démarre le magnétoscope (avec les dernières minutes de vol)\n"
                f"{command} stop : arrête le magnétoscope\n"
                f"{command} mark <texte> : pose une marque dans la timeline de l'enregistrement")

    @chat_command(name="rec", usage="[save <min> | start [min] | stop | mark <texte>]",
                  help="enregistrement de la SITAC : état, sauvegarde, magnétoscope, marque")
    async def rec(self, server: Server, player: Player, params: list[str]):
        await self._run(server, player, params)

    # TODO: remove after 2027-01-19. The command was `-sitac` until 2026-12-19: the old name still works for a month,
    # hidden from -help, and every answer tells the player the new name.
    @chat_command(name="sitac", hidden=True, usage="[save <min> | start [min] | stop | mark <texte>]",
                  help="ancien nom de -rec")
    async def sitac(self, server: Server, player: Player, params: list[str]):
        await self._run(server, player, params, notice=RENAMED.format(command=f"{self.prefix}{self.rec.name}"))

    async def _run(self, server: Server, player: Player, params: list[str] | None, notice: str | None = None):
        params = params or []
        if params and params[0].casefold() in MARK_WORDS:
            text = mark_text(' '.join(params[1:]))
            if not text:
                await self._tell(player, f"{EMPTY_MARK} {self.prefix}{self.rec.name} mark <texte>", notice)
                return
            self._spawn(self._ask(server, player, 'mark', text=text, notice=notice))
            return
        parsed = parse(params, MAX_MINUTES)
        if parsed is None:
            await self._tell(player, self.usage(), notice)
            return
        action, minutes = parsed
        # the website may take a few seconds: the chat goes on meanwhile
        self._spawn(self._ask(server, player, action, minutes=minutes, notice=notice))

    @staticmethod
    async def _tell(player: Player, message: str, notice: str | None) -> None:
        await player.sendChatMessage(f"{message}\n{notice}" if notice else message)

    def _spawn(self, coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _ask(self, server: Server, player: Player, action: str, *, minutes: int | None = None,
                   text: str | None = None, notice: str | None = None) -> None:
        try:
            member = player.member if player.verified else None
            message = await self.plugin.call(server, action, ucid=player.ucid,
                                             discord_id=member.id if member else None, minutes=minutes,
                                             text=text)
            await self._tell(player, message, notice)
        except Exception as ex:  # a background task: nobody else would see it
            self.log.exception(ex)

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
