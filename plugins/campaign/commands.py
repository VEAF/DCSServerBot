import asyncio

from core import Plugin, ServiceRegistry, ServiceProxy, PluginRequiredError, Server, Coalition, Channel
from discord.ext import tasks
from fastapi import FastAPI
from services.bot import DCSServerBot
from services.webservice import WebService
from services.webservice.api_auth import ApiAuthPolicy, ApiVerifier
from services.webservice.registry import exclude_router, include_router_counted
from typing import Any, Type

from . import point, slots
from .listener import CampaignListener, is_local
from .service import CampaignService, InstanceInfo, ServerOps, make_router

#: the guard frequencies (MHz, AM) an admin's restore warning is spoken on, through the srsgateway plugin
DEFAULT_GUARD_FREQUENCIES = "243.0,121.5"
DEFAULT_WARN_MESSAGE = ("The campaign will be restored to an earlier save in {time}: "
                        "the mission will stop and start again.")


class Campaign(Plugin[CampaignListener]):
    """Serves persistent-campaign state files through the REST API (``/campaign/list``, ``/campaign/sitac``), and
    the live feed a game master or a controller asks for (``/campaign/live/lease``, ``/campaign/live``), and the save history: a copy
    of each new save (``history.directory``) and the restore of a copy (``/campaign/history/restore``).

    The routes share the restapi plugin's prefix, key and per-endpoint levels.
    """

    def __init__(self, bot: DCSServerBot, eventlistener: Type[CampaignListener] = None):
        super().__init__(bot, eventlistener)
        self.app: FastAPI | None = None
        #: what this instance's include appended to the app — the only thing an unload can remove
        self._included: list[Any] = []
        self.service = CampaignService(self._instances, self.get_config, self._send_lease,
                                       server_ops=self._server_ops, send_action=self._send_action,
                                       ask_point=self._ask_point, fetch_transponders=self._transponders,
                                       discord_level=self._discord_level, send_notes=self._send_notes,
                                       slots=self._slots)

    async def cog_load(self) -> None:
        await super().cog_load()
        asyncio.create_task(self.init_webservice())
        self.capture_history.start()

    async def cog_unload(self) -> None:
        self.capture_history.cancel()
        if self.app and self._included:
            exclude_router(self.app, self._included)
            self._included = []
        await super().cog_unload()

    def _instances(self) -> list[InstanceInfo]:
        infos = []
        for instance in self.node.instances.values():
            server = instance.server
            infos.append(InstanceInfo(
                name=instance.name,
                missions_dir=instance.missions_dir,
                server_name=server.name if server else None,
                # Status.RUNNING -> "Running", as the bot spells it (Status.value)
                server_status=server.status.value if server else None,
                # a server with a password is private: only members and cadets join it (FEAT-CAMPAIGN-SITAC-ACCESS);
                # an instance with no server cannot say, and is never opened wider than private
                private=server is None or bool(server.settings.get('password'))
            ))
        return infos

    async def _discord_level(self, discord_id: int) -> int | None:
        """The level the veafpilots table gives a Discord id, the one ``veaf-pilots.txt`` is written from; None
        without the veafpilots plugin."""
        veafpilots = self.bot.cogs.get('VeafPilots')
        if veafpilots is None:
            return None
        return await veafpilots.level_of_discord_id(discord_id)

    async def request_mission(self, server: Server) -> None:
        """Ask a server's mission which campaign it runs (``lua/commands.lua``); it answers with a
        ``campaignMissionStarted``, a mission too old to say ignores it."""
        try:
            await server.send_to_dcs({"command": "campaignMissionRequest"})
        except Exception as error:  # the mission is then unknown, as an older one; the bot goes on
            self.log.warning(f"campaign: {server.name}: cannot ask the mission which campaign it runs: {error}")

    def running_campaign(self, server: Server) -> dict[str, Any] | None:
        """The campaign a server runs now, for the restapi plugin's ``/servers`` (``CampaignService.running_campaign``)."""
        return self.service.running_campaign(server.instance.name) if is_local(server) else None

    async def _send_lease(self, instance_name: str, seconds: int, weather_wanted: bool) -> bool:
        """Hand the live feed's lease to the mission of an instance's server (``lua/commands.lua``), saying whether
        the bot waits for the mission's weather."""
        instance = self.node.instances.get(instance_name)
        server = instance.server if instance else None
        if server is None:
            return False
        try:
            await server.send_to_dcs({"command": "campaignRealtimeLease", "seconds": seconds, "weather": weather_wanted})
        except Exception as error:  # the route answers 503; the bot goes on
            self.log.warning(f"campaign: {instance_name}: cannot send the live lease: {error}")
            return False
        return True

    async def _transponders(self, instance_name: str) -> list[Any] | None:
        """The lit transponders of an instance's SRS pilots, through the srsgateway plugin; None without it."""
        instance = self.node.instances.get(instance_name)
        server = instance.server if instance else None
        srs = self.bot.cogs.get('SrsGateway')
        if server is None or srs is None:
            return None
        return await srs.transponders(server)

    def _slots(self, instance_name: str) -> dict[str, str]:
        """The side of the slot each player connected to an instance's server holds now, by UCID."""
        instance = self.node.instances.get(instance_name)
        server = instance.server if instance else None
        return slots.by_ucid(server.get_active_players()) if server else {}

    async def _send_action(self, instance_name: str, request: dict[str, Any]) -> bool:
        """Hand a website action to the mission of an instance's server (``lua/commands.lua``)."""
        instance = self.node.instances.get(instance_name)
        server = instance.server if instance else None
        if server is None:
            return False
        try:
            await server.send_to_dcs({"command": "campaignAction", **request})
        except Exception as error:  # the route answers 503; the bot goes on
            self.log.warning(f"campaign: {instance_name}: cannot send a website action: {error}")
            return False
        return True

    async def _send_notes(self, instance_name: str, message: dict[str, Any]) -> bool:
        """Hand a message of the tactical notes to the mission of an instance's server (``lua/commands.lua``)."""
        instance = self.node.instances.get(instance_name)
        server = instance.server if instance else None
        if server is None:
            return False
        try:
            await server.send_to_dcs({"command": "campaignNotes", **message})
        except Exception as error:  # the notes are kept, and sent again when the mission starts; the bot goes on
            self.log.warning(f"campaign: {instance_name}: cannot send the tactical notes: {error}")
            return False
        return True

    async def _ask_point(self, instance_name: str, lat: float, lon: float) -> dict[str, Any] | None:
        """What DCS gives for a point, asked to the hook environment of an instance's server (``lua/commands.lua``);
        None when the server is not there or did not answer in time."""
        instance = self.node.instances.get(instance_name)
        server = instance.server if instance else None
        if server is None:
            return None
        try:
            return await server.send_to_dcs_sync({"command": "campaignPoint", "lat": lat, "lon": lon},
                                                 timeout=point.ANSWER_SECONDS)
        except Exception as error:  # the route answers 504; the bot goes on
            self.log.warning(f"campaign: {instance_name}: no answer for a point: {error!r}")
            return None

    @tasks.loop(seconds=30)
    async def capture_history(self):
        """A copy of each campaign's save to the history when it is new (one save a minute at most)."""
        try:
            await self.service.capture_history()
        except Exception as error:  # never stop the loop
            self.log.exception(f"campaign: save history: {error}")

    def _server_ops(self, instance_name: str) -> ServerOps | None:
        """The server of an instance, as a restore needs it."""
        instance = self.node.instances.get(instance_name)
        server = instance.server if instance else None
        if server is None:
            return None

        async def warn(seconds: int, first: bool) -> None:
            await self._warn(server, seconds, first)

        async def start() -> None:
            await server.start()

        return ServerOps(players=lambda: len(server.get_active_players()), warn=warn, stop=server.stop, start=start)

    async def _warn(self, server: Server, seconds: int, first: bool) -> None:
        """Warn the players of a restore: a DCS text to all and the guard through SRS at each call, Discord once.

        Each channel is tried on its own: one that fails is logged and the others still go.
        """
        config = (self.get_config() or {}).get('history') or {}
        minutes, rest = divmod(max(0, int(seconds)), 60)
        when = f"{minutes} min {rest:02d} s" if minutes else f"{rest} s"
        text = str(config.get('warn_message', DEFAULT_WARN_MESSAGE)).format(time=when)
        try:
            await server.sendPopupMessage(Coalition.ALL, text, 20)
        except Exception as error:
            self.log.warning(f"campaign: {server.name}: restore warning not shown in DCS: {error}")
        srs = self.bot.cogs.get('SrsGateway')
        if srs is not None:
            srs.submit(server, 'say', {
                'text': text, 'frequencies': config.get('guard_frequencies', DEFAULT_GUARD_FREQUENCIES),
                'modulations': 'AM', 'coalition': 0, 'name': 'Campaign'})
        else:
            self.log.warning(f"campaign: {server.name}: no srsgateway plugin, restore warning not sent on the guard")
        if first:
            channel_id = config.get('discord_channel') or server.channels.get(Channel.EVENTS, -1)
            channel = self.bot.get_channel(channel_id) if channel_id and channel_id != -1 else None
            if channel is None:
                self.log.warning(f"campaign: {server.name}: no Discord channel for the restore warning")
                return
            try:
                await channel.send(f"{server.name}: {text}")
            except Exception as error:
                self.log.warning(f"campaign: {server.name}: restore warning not posted on Discord: {error}")

    async def init_webservice(self):
        # give the webservice 10 seconds to launch on master switches
        web_service = None
        for _ in range(10):
            web_service = ServiceRegistry.get(WebService)
            if isinstance(web_service, ServiceProxy):
                return
            if web_service and web_service.is_running():
                break
            await asyncio.sleep(1)
        else:
            self.log.error(f"  - {self.__cog_name__}: WebService is not running, aborted.")
            return
        self.app = web_service.app
        # also, wait for the bot before exposing API endpoints
        await self.bot.wait_until_ready()
        if not self.app:
            self.log.error(f"  - {self.__cog_name__}: WebService is not available, aborted.")
            return
        self.register_routes()

    def register_routes(self):
        # same prefix, key and levels as every other route of the REST API
        restapi_config = self.get_config(plugin_name='restapi')
        prefix = restapi_config.get('prefix', '') if restapi_config else ''
        if prefix and not prefix.startswith('/'):
            prefix = '/' + prefix
        verifier = ApiVerifier(ApiAuthPolicy.from_plugin_config(restapi_config), self.log)
        router = make_router(self.service, verifier, prefix)
        if self._included:
            exclude_router(self.app, self._included)
        self._included = include_router_counted(self.app, router)


async def setup(bot: DCSServerBot):
    if 'restapi' not in bot.plugins:
        raise PluginRequiredError('restapi')
    await bot.add_cog(Campaign(bot, CampaignListener))
