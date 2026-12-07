import aiohttp
import asyncio
import certifi
import json
import logging
import ssl

from core import Plugin, PluginInstallationError, Server, utils
from services.bot import DCSServerBot
from typing import Type

from .listener import SrsGatewayListener
from .payload import InvalidMessage, build_meta, build_say, resolve_sound_file

#: the secret store key of the gateway's API key, used when the plugin's yaml has no api_key
SECRET_KEY = 'srsgateway_api_key'
DEFAULT_TIMEOUT = 10.0
#: requests running at once; a mission that floods the radio waits here, the bus never does
MAX_PARALLEL = 4
#: requests waiting or running; beyond, a new message is dropped with a warning
MAX_PENDING = 50
#: at most this much of the gateway's answer goes to the log
MAX_DETAIL = 300
CONTENT_TYPES = {'.mp3': 'audio/mpeg', '.ogg': 'audio/ogg'}


class SrsGateway(Plugin[SrsGatewayListener]):
    """Sends the mission's SRS messages (srsSay, srsPlay) to the VEAF SRS gateway over HTTPS."""

    def __init__(self, bot: DCSServerBot, eventlistener: Type[SrsGatewayListener] = None):
        super().__init__(bot, eventlistener)
        if not self.locals:
            raise PluginInstallationError(reason=f"No {self.plugin_name}.yaml file found!", plugin=self.plugin_name)
        self._session: aiohttp.ClientSession | None = None
        self._semaphore = asyncio.Semaphore(MAX_PARALLEL)
        self._tasks: set[asyncio.Task] = set()

    # ---------------------------------------------------------------------------------- config

    def api_key(self, config: dict) -> str | None:
        if config.get('api_key'):
            return config['api_key']
        try:
            return utils.get_password(SECRET_KEY, self.node.config_dir)
        except ValueError:
            return None

    def srs_port(self, server: Server, config: dict) -> int | None:
        """The port of the SRS server that goes with this DCS server.

        In order: srs_port in this plugin's section for the instance, then the SRS extension of the
        instance (its port setting, else the SERVER_PORT of its SRS.cfg when the server is on this node).
        """
        if config.get('srs_port'):
            return int(config['srs_port'])
        extension = getattr(server, 'extensions', {}).get('SRS')
        if extension:
            port = extension.config.get('port') or (extension.locals or {}).get('Server Settings', {}).get('SERVER_PORT')
            if port:
                return int(port)
        port = (server.instance.extensions.get('SRS') or {}).get('port')
        return int(port) if port else None

    # ------------------------------------------------------------------------------- lifecycle

    async def cog_unload(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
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

    # -------------------------------------------------------------------------------- requests

    def submit(self, server: Server, kind: str, data: dict) -> None:
        """Send in the background; never raises, never waits."""
        if len(self._tasks) >= MAX_PENDING:
            self.log.warning(f"srsgateway: {server.name}: {len(self._tasks)} messages pending, {kind} dropped.")
            return
        task = asyncio.create_task(self._safe_send(server, kind, data))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _safe_send(self, server: Server, kind: str, data: dict) -> bool:
        try:
            async with self._semaphore:
                return await self.send(server, kind, data)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            self.log.exception(f"srsgateway: {server.name}: {kind} failed: {ex}")
            return False

    async def send(self, server: Server, kind: str, data: dict) -> bool:
        """One request to the gateway; logs and gives up on any error. True when the gateway accepted it."""
        config = self.get_config(server)
        if not config.get('enabled', True):
            return False
        url = (config.get('url') or '').rstrip('/')
        key = self.api_key(config)
        if not url or not key:
            self.log.error(f"srsgateway: {server.name}: no {'url' if not url else 'api_key'} configured, "
                           f"{kind} dropped.")
            return False
        port = self.srs_port(server, config)
        if not port:
            self.log.error(f"srsgateway: {server.name}: no SRS port found (SRS extension or srs_port), "
                           f"{kind} dropped.")
            return False
        try:
            if kind == 'say':
                request = dict(json=build_say(data, port))
            else:
                meta = build_meta(data, port)
                path = await asyncio.to_thread(resolve_sound_file, data.get('file'), config.get('allowed_dirs') or [])
                content = await asyncio.to_thread(path.read_bytes)
                form = aiohttp.FormData()
                form.add_field('meta', json.dumps(meta), content_type='application/json')
                form.add_field('file', content, filename=path.name,
                               content_type=CONTENT_TYPES.get(path.suffix.lower(), 'application/octet-stream'))
                request = dict(data=form)
        except InvalidMessage as ex:
            self.log.warning(f"srsgateway: {server.name}: {kind} refused: {ex}")
            return False
        except OSError as ex:
            self.log.warning(f"srsgateway: {server.name}: {kind} refused, file unreadable: {ex}")
            return False
        timeout = aiohttp.ClientTimeout(total=float(config.get('timeout', DEFAULT_TIMEOUT)))
        try:
            async with self.session.post(f"{url}/{kind}", headers={'X-API-Key': key}, timeout=timeout,
                                         **request) as response:
                if response.status == 202:
                    answer = await self._detail(response)
                    self.log.debug(f"srsgateway: {server.name}: {kind} accepted: {answer}")
                    return True
                # 429: the SRS server's queue is full, a burst from the mission rather than a fault
                level = logging.WARNING if response.status == 429 else logging.ERROR
                self.log.log(level, f"srsgateway: {server.name}: {kind} refused by the gateway, "
                                    f"HTTP {response.status}: {await self._detail(response)}")
                return False
        except asyncio.TimeoutError:
            self.log.error(f"srsgateway: {server.name}: {kind}: no answer from the gateway within {timeout.total}s.")
        except aiohttp.ClientError as ex:
            self.log.error(f"srsgateway: {server.name}: {kind}: gateway unreachable: {ex}")
        return False

    @staticmethod
    async def _detail(response: aiohttp.ClientResponse) -> str:
        try:
            text = await response.text()
        except (aiohttp.ClientError, UnicodeDecodeError, asyncio.TimeoutError):
            return '(unreadable answer)'
        return text[:MAX_DETAIL]


async def setup(bot: DCSServerBot):
    await bot.add_cog(SrsGateway(bot, SrsGatewayListener))
