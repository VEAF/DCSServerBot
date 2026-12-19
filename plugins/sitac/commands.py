import aiohttp
import asyncio
import certifi
import discord
import ssl

from core import Group, Plugin, PluginInstallationError, Server, utils
from discord import app_commands
from services.bot import DCSServerBot
from typing import Type

from .listener import EMPTY_MARK, MAX_MARK, MAX_MINUTES, SitacListener, mark_text

#: the secret store key of the site's key, used when the plugin's yaml has no api_key
SECRET_KEY = 'sitac_bot_api_key'
DEFAULT_TIMEOUT = 10.0
#: at most this much of the site's answer goes to the log
MAX_DETAIL = 300

NOT_CONFIGURED = "Les commandes de la SITAC ne sont pas configurées sur ce bot : préviens un administrateur."
SITE_DOWN = "Le site VEAF ne répond pas pour l'instant : réessaie dans quelques minutes."
KEY_REFUSED = "Le site VEAF refuse le bot (clé du plugin sitac) : préviens un administrateur."
UNEXPECTED = "Le site VEAF a répondu de façon inattendue : préviens un administrateur."


class Sitac(Plugin[SitacListener]):
    """Drives the SITAC's recording on the VEAF website (save from the memory, start and stop the recorder, the
    state, a mark in the timeline) from Discord and the DCS chat. The website checks who may: the bot only names the server and the player."""

    def __init__(self, bot: DCSServerBot, eventlistener: Type[SitacListener] = None):
        super().__init__(bot, eventlistener)
        if not self.locals:
            raise PluginInstallationError(reason=f"No {self.plugin_name}.yaml file found!", plugin=self.plugin_name)
        self._session: aiohttp.ClientSession | None = None

    async def cog_unload(self) -> None:
        if self._session:
            await self._session.close()
            self._session = None
        await super().cog_unload()

    @property
    def session(self) -> aiohttp.ClientSession:
        if not self._session or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where())))
        return self._session

    # ---------------------------------------------------------------------------------- config

    def api_key(self, config: dict) -> str | None:
        if config.get('api_key'):
            return config['api_key']
        try:
            return utils.get_password(SECRET_KEY, self.node.config_dir)
        except ValueError:
            return None

    def site_server(self, server: Server, config: dict) -> str:
        """The server's name on the website: the bot's display name, which the website keeps as `dcsbot_name`."""
        return config.get('site_server') or server.name

    # -------------------------------------------------------------------------------- the call

    async def call(self, server: Server, action: str, *, ucid: str | None = None, discord_id: int | None = None,
                   minutes: int | None = None, text: str | None = None) -> str:
        """Ask the website for *action* in the name of the player, and give back what to tell him.

        Never raises: a website down, a key refused or an unexpected answer become a message, and a line in the log
        (without the key)."""
        config = self.get_config(server)
        url = (config.get('url') or '').rstrip('/')
        key = self.api_key(config)
        if not url or not key or not config.get('enabled', True):
            self.log.warning(f"sitac: {server.name}: no url or no key configured, {action} refused.")
            return NOT_CONFIGURED
        body: dict = {'server': self.site_server(server, config)}
        if ucid:
            body['ucid'] = ucid
        if discord_id:
            body['discord_id'] = str(discord_id)
        if minutes is not None:
            body['minutes'] = minutes
        if text is not None:
            body['text'] = text
        timeout = aiohttp.ClientTimeout(total=float(config.get('timeout', DEFAULT_TIMEOUT)))
        try:
            async with self.session.post(f"{url}/api/sitac-bot/{action}", json=body, headers={'X-API-Key': key},
                                         timeout=timeout) as response:
                try:
                    data = await response.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError, UnicodeDecodeError):
                    data = None
                status = response.status
                text = None if isinstance(data, dict) else (await response.text())[:MAX_DETAIL]
        except (aiohttp.ClientError, asyncio.TimeoutError) as ex:
            self.log.warning(f"sitac: {server.name}: the website did not answer {action}: {ex!r}")
            return SITE_DOWN
        return self._message(server, action, status, data, text)

    def _message(self, server: Server, action: str, status: int, data: dict | None, text: str | None) -> str:
        if status in (401, 503) and isinstance(data, dict) and isinstance(data.get('detail'), dict) \
                and data['detail'].get('reason') in ('invalid_key', 'bot_api_disabled'):
            self.log.error(f"sitac: {server.name}: the website refused the plugin's key ({data['detail']['reason']}).")
            return KEY_REFUSED
        if isinstance(data, dict):
            if 200 <= status < 300 and isinstance(data.get('message'), str):
                return data['message']
            detail = data.get('detail')
            if isinstance(detail, dict) and isinstance(detail.get('message'), str):
                return detail['message']
        if status >= 500:
            self.log.warning(f"sitac: {server.name}: the website answered {status} to {action}: {text or data}")
            return SITE_DOWN
        self.log.error(f"sitac: {server.name}: unexpected answer {status} to {action}: {text or data}")
        return UNEXPECTED

    # -------------------------------------------------------------------------------- Discord

    # `/sitac` until 2026-12-19: Discord drops the old group at the next sync of the bot's commands
    rec = Group(name="rec", description="Enregistrement de la SITAC sur le site VEAF")

    async def _answer(self, interaction: discord.Interaction, server: Server, action: str,
                      minutes: int | None = None, text: str | None = None) -> None:
        # noinspection PyUnresolvedReferences
        await interaction.response.defer(ephemeral=True, thinking=True)
        ucid = await self.bot.get_ucid_by_member(interaction.user, verified=True)
        message = await self.call(server, action, ucid=ucid, discord_id=interaction.user.id, minutes=minutes,
                                  text=text)
        await interaction.followup.send(message, ephemeral=True)

    @rec.command(name='status', description="L'état de l'enregistrement de la SITAC d'un serveur")
    @app_commands.guild_only()
    async def status(self, interaction: discord.Interaction,
                     server: app_commands.Transform[Server, utils.ServerTransformer]):
        await self._answer(interaction, server, 'status')

    @rec.command(name='save', description="Sauvegarde les dernières minutes de vol de la mémoire de la SITAC")
    @app_commands.guild_only()
    @app_commands.describe(minutes="Les dernières minutes de vol à garder (la mémoire en garde 2 h)")
    async def save(self, interaction: discord.Interaction,
                   server: app_commands.Transform[Server, utils.ServerTransformer],
                   minutes: app_commands.Range[int, 1, MAX_MINUTES]):
        await self._answer(interaction, server, 'save', minutes)

    @rec.command(name='start', description="Démarre le magnétoscope de la SITAC")
    @app_commands.guild_only()
    @app_commands.describe(minutes="Commencer avec les dernières minutes de vol de la mémoire (facultatif)")
    async def start(self, interaction: discord.Interaction,
                    server: app_commands.Transform[Server, utils.ServerTransformer],
                    minutes: app_commands.Range[int, 1, MAX_MINUTES] | None = None):
        await self._answer(interaction, server, 'start', minutes)

    @rec.command(name='stop', description="Arrête le magnétoscope de la SITAC")
    @app_commands.guild_only()
    async def stop(self, interaction: discord.Interaction,
                   server: app_commands.Transform[Server, utils.ServerTransformer]):
        await self._answer(interaction, server, 'stop')

    @rec.command(name='mark', description="Pose une marque dans la timeline de l'enregistrement de la SITAC")
    @app_commands.guild_only()
    @app_commands.describe(text=f"Le texte de la marque ({MAX_MARK} caractères au plus)")
    async def mark(self, interaction: discord.Interaction,
                   server: app_commands.Transform[Server, utils.ServerTransformer],
                   text: app_commands.Range[str, 1, MAX_MARK]):
        text = mark_text(text)
        if not text:
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(EMPTY_MARK, ephemeral=True)
            return
        await self._answer(interaction, server, 'mark', text=text)


async def setup(bot: DCSServerBot):
    await bot.add_cog(Sitac(bot, SitacListener))
