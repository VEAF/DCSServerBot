import asyncio

from core import Plugin, ServiceRegistry, ServiceProxy, PluginRequiredError
from fastapi import FastAPI
from services.bot import DCSServerBot
from services.webservice import WebService
from services.webservice.api_auth import ApiAuthPolicy, ApiVerifier
from services.webservice.registry import exclude_router, include_router_counted
from typing import Any, Type

from .listener import CampaignListener
from .service import CampaignService, InstanceInfo, make_router


class Campaign(Plugin[CampaignListener]):
    """Serves persistent-campaign state files through the REST API (``/campaign/list``, ``/campaign/sitac``), and
    the live feed a game master asks for (``/campaign/live/lease``, ``/campaign/live``).

    The routes share the restapi plugin's prefix, key and per-endpoint levels.
    """

    def __init__(self, bot: DCSServerBot, eventlistener: Type[CampaignListener] = None):
        super().__init__(bot, eventlistener)
        self.app: FastAPI | None = None
        #: what this instance's include appended to the app — the only thing an unload can remove
        self._included: list[Any] = []
        self.service = CampaignService(self._instances, self.get_config, self._send_lease)

    async def cog_load(self) -> None:
        await super().cog_load()
        asyncio.create_task(self.init_webservice())

    async def cog_unload(self) -> None:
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
                server_status=server.status.value if server else None
            ))
        return infos

    async def _send_lease(self, instance_name: str, seconds: int) -> bool:
        """Hand the live feed's lease to the mission of an instance's server (``lua/commands.lua``)."""
        instance = self.node.instances.get(instance_name)
        server = instance.server if instance else None
        if server is None:
            return False
        try:
            await server.send_to_dcs({"command": "campaignRealtimeLease", "seconds": seconds})
        except Exception as error:  # the route answers 503; the bot goes on
            self.log.warning(f"campaign: {instance_name}: cannot send the live lease: {error}")
            return False
        return True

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
