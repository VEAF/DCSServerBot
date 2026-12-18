import aiohttp
import asyncio
import certifi
import json
import logging
import math
import ssl
import time

from core import Plugin, PluginInstallationError, Server, ServiceRegistry, ServiceProxy, Status, utils
from fastapi import FastAPI
from services.bot import DCSServerBot
from services.webservice import WebService
from services.webservice.api_auth import ApiAuthPolicy, ApiVerifier
from services.webservice.registry import exclude_router, include_router_counted
from typing import Any, Type

from .listener import SrsGatewayListener
from .payload import InvalidMessage, build_meta, build_say, resolve_sound_file
from .presets import PresetStore
from .service import make_router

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
#: seconds a server's transponder list is reused: each controller's page asks the campaign's live route every second
TRANSPONDERS_CACHE_SECONDS = 1.0
#: after a failure, the gateway is asked again only this much later: a gateway that times out would otherwise hold
#: every live read of the campaign map (one a second) for the whole timeout
TRANSPONDERS_RETRY_SECONDS = 30.0
#: the most the live route waits for the gateway's transponders (``transponders_timeout`` in the yaml)
DEFAULT_TRANSPONDERS_TIMEOUT = 2.0
#: the most a mission clock report waits for the gateway: the next one comes a minute later at most
CLOCK_TIMEOUT = 5.0


class SrsGateway(Plugin[SrsGatewayListener]):
    """Sends the mission's SRS messages (srsSay, srsPlay) to the VEAF SRS gateway over HTTPS, and serves the radio
    channels the mission publishes (radioPresets) on ``/radio/presets`` with the restapi prefix, key and levels."""

    def __init__(self, bot: DCSServerBot, eventlistener: Type[SrsGatewayListener] = None):
        super().__init__(bot, eventlistener)
        if not self.locals:
            raise PluginInstallationError(reason=f"No {self.plugin_name}.yaml file found!", plugin=self.plugin_name)
        self._session: aiohttp.ClientSession | None = None
        self._semaphore = asyncio.Semaphore(MAX_PARALLEL)
        self._tasks: set[asyncio.Task] = set()
        #: by SRS port, (when asked, the transponders or None): the gateway is asked once a second at most
        self._transponders: dict[int, tuple[float, list[dict] | None]] = {}
        #: the SRS ports whose transponders could not be read, logged once until the gateway answers again
        self._transponders_failing: set[int] = set()
        #: by SRS port, the mission clock report waiting to be sent (mission time, paused, when read): one at a time
        #: per port, the newest wins
        self._clock_pending: dict[int, tuple[float, bool, float]] = {}
        #: the SRS ports whose clock report the gateway refused or did not get, logged once until it takes one again
        self._clock_failing: set[int] = set()
        #: the SRS ports whose clock reports are being sent by a task right now
        self._clock_sending: set[int] = set()
        #: the radio channels of each instance's mission, in memory only
        self.presets = PresetStore()
        self.app: FastAPI | None = None
        #: what this instance's include appended to the app — the only thing an unload can remove
        self._included: list[Any] = []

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

    def gateway(self, server: Server) -> tuple[dict, str, str, int] | None:
        """(config, base url, key, SRS port) of a server that has a gateway, quietly None for one that has none
        (no url, no key, switched off, or no SRS port)."""
        config = self.get_config(server)
        url = (config.get('url') or '').rstrip('/')
        key = self.api_key(config)
        if not url or not key or not config.get('enabled', True):
            return None
        port = self.srs_port(server, config)
        return (config, url, key, port) if port else None

    # ------------------------------------------------------------------------------- lifecycle

    async def cog_load(self) -> None:
        await super().cog_load()
        asyncio.create_task(self.init_webservice())

    async def cog_unload(self) -> None:
        if self.app and self._included:
            exclude_router(self.app, self._included)
            self._included = []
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

    # ---------------------------------------------------------------------- the presets route

    @staticmethod
    def _mission_runs(server: Server | None) -> bool:
        return server is not None and server.status in (Status.RUNNING, Status.PAUSED)

    def resolve_instance(self, server_name: str) -> tuple[str, str, bool, str | None] | None:
        """(instance name, DCS server name, whether a mission runs, the mission's name) of a DCS server name or an
        instance name of this node."""
        found = None
        for instance in self.node.instances.values():
            if instance.server and instance.server.name == server_name:
                found = instance
                break
        else:
            found = next((i for i in self.node.instances.values() if i.name == server_name), None)
        if found is None:
            return None
        server = found.server
        live = self._mission_runs(server)
        mission = server.current_mission.name if live and server.current_mission else None
        return found.name, server.name if server else found.name, live, mission

    def request_presets(self) -> None:
        """Ask every running mission of this node for its channels: after a (re)load of the plugin the store is
        empty, and a mission sends its list only at its start."""
        for instance in self.node.instances.values():
            if self._mission_runs(instance.server):
                asyncio.create_task(instance.server.send_to_dcs({"command": "radioPresetsRequest"}))

    async def init_webservice(self) -> None:
        # the route needs the REST API (its prefix, key and levels); without it, the plugin only talks to SRS
        if 'restapi' not in self.node.plugins:
            self.log.info(f"  - {self.__cog_name__}: no restapi plugin, /radio/presets not served.")
            return
        # give the webservice 10 seconds to launch on master switches
        for _ in range(10):
            web_service = ServiceRegistry.get(WebService)
            if isinstance(web_service, ServiceProxy):
                return
            if web_service and web_service.is_running():
                break
            await asyncio.sleep(1)
        else:
            self.log.error(f"  - {self.__cog_name__}: WebService is not running, /radio/presets not served.")
            return
        self.app = web_service.app
        await self.bot.wait_until_ready()
        if not self.app:
            self.log.error(f"  - {self.__cog_name__}: WebService is not available, /radio/presets not served.")
            return
        self.register_routes()
        self.request_presets()

    def register_routes(self) -> None:
        restapi_config = self.get_config(plugin_name='restapi')
        prefix = restapi_config.get('prefix', '') if restapi_config else ''
        if prefix and not prefix.startswith('/'):
            prefix = '/' + prefix
        verifier = ApiVerifier(ApiAuthPolicy.from_plugin_config(restapi_config), self.log)
        router = make_router(self.presets, self.resolve_instance, verifier, prefix)
        if self._included:
            exclude_router(self.app, self._included)
        self._included = include_router_counted(self.app, router)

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

    async def transponders(self, server: Server) -> list[dict] | None:
        """The lit transponders of a server's SRS pilots, from the gateway's ``GET /transponders`` (the campaign's
        contact card, VMCT FEAT-CAMPAIGN-SITAC-CONTROLLER 17): one per aircraft, with its DCS object id
        (``unit_id``) and its crew's SRS ``names``.

        Reused for ``TRANSPONDERS_CACHE_SECONDS``; a gateway that cannot answer is logged once, until it answers
        again, and asked again only after ``TRANSPONDERS_RETRY_SECONDS``.

        Returns:
            The gateway's list, or None when it cannot tell (not configured, an error, no answer in time).
        """
        found_gateway = self.gateway(server)
        if found_gateway is None:
            return None
        config, url, key, port = found_gateway
        now = time.monotonic()
        cached = self._transponders.get(port)
        if cached is not None:
            keep = TRANSPONDERS_CACHE_SECONDS if cached[1] is not None else TRANSPONDERS_RETRY_SECONDS
            if now - cached[0] < keep:
                return cached[1]
        found: list[dict] | None = None
        problem = None
        timeout = aiohttp.ClientTimeout(total=float(config.get('transponders_timeout', DEFAULT_TRANSPONDERS_TIMEOUT)))
        try:
            async with self.session.get(f"{url}/transponders", params={'srs_port': port},
                                        headers={'X-API-Key': key}, timeout=timeout) as response:
                if response.status != 200:
                    problem = f"HTTP {response.status}: {await self._detail(response)}"
                else:
                    body = await response.json()
                    listed = body.get('transponders') if isinstance(body, dict) else None
                    if isinstance(listed, list):
                        found = listed
                    else:
                        problem = "unreadable answer"
        except asyncio.TimeoutError:
            problem = f"no answer within {timeout.total}s"
        except (aiohttp.ClientError, ValueError) as ex:
            problem = f"gateway unreachable or unreadable: {ex}"
        if problem is not None:
            if port not in self._transponders_failing:
                self._transponders_failing.add(port)
                self.log.warning(f"srsgateway: {server.name}: transponders not read, {problem}")
        elif port in self._transponders_failing:
            self._transponders_failing.discard(port)
            self.log.info(f"srsgateway: {server.name}: the gateway answers again with the transponders.")
        self._transponders[port] = (now, found)
        return found

    # --------------------------------------------------------------------------- mission clock

    async def request_clock(self, server: Server) -> None:
        """Ask DCS for the mission time now (``getMissionUpdate``): its answer reaches ``report_clock`` through the
        listener. Only for a server with a gateway; never raises."""
        if self.gateway(server) is None:
            return
        try:
            await server.send_to_dcs({"command": "getMissionUpdate"})
        except Exception as ex:
            self.log.debug(f"srsgateway: {server.name}: mission time not asked: {ex}")

    def report_clock(self, server: Server, mission_time: Any, paused: Any) -> None:
        """Send a server's mission time to the gateway's ``PUT /recordings/clock``, in the background (VMCT
        FEAT-RADIO-RECORDING-REPLAY, D8): each transmission the gateway records keeps it.

        ``mission_time`` is DCS's model time, seconds since the mission started, stopped while paused. One request at
        a time per SRS port: a report that arrives while one is on its way replaces any other waiting, and is
        moved forward by the time it waited, unless paused. Never raises, never waits."""
        found_gateway = self.gateway(server)
        if found_gateway is None:
            return
        port = found_gateway[3]
        if isinstance(mission_time, bool) or not isinstance(mission_time, (int, float)) \
                or not math.isfinite(mission_time) or mission_time < 0:
            self.log.debug(f"srsgateway: {server.name}: mission time {mission_time!r} not sent.")
            return
        self._clock_pending[port] = (float(mission_time), bool(paused), time.monotonic())
        if port in self._clock_sending:
            return
        self._clock_sending.add(port)
        task = asyncio.create_task(self._flush_clock(server, port))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _flush_clock(self, server: Server, port: int) -> None:
        try:
            while port in self._clock_pending:
                async with self._semaphore:
                    mission_time, paused, read_at = self._clock_pending.pop(port)
                    if not paused:
                        mission_time += max(0.0, time.monotonic() - read_at)
                    await self.send_clock(server, port, mission_time, paused)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            self.log.exception(f"srsgateway: {server.name}: mission time report failed: {ex}")
        finally:
            self._clock_sending.discard(port)

    async def send_clock(self, server: Server, port: int, mission_time: float, paused: bool) -> bool:
        """One ``PUT /recordings/clock``. A gateway that refuses it or cannot be reached is logged once, as a warning,
        until it takes a report again. True when the gateway took it."""
        found_gateway = self.gateway(server)
        if found_gateway is None:
            return False
        _, url, key, _ = found_gateway
        body = {'srs_port': port, 'mission_time_s': round(mission_time, 3), 'paused': paused}
        timeout = aiohttp.ClientTimeout(total=CLOCK_TIMEOUT)
        problem = None
        try:
            async with self.session.put(f"{url}/recordings/clock", json=body, headers={'X-API-Key': key},
                                        timeout=timeout) as response:
                if response.status != 200:
                    problem = f"HTTP {response.status}: {await self._detail(response)}"
                else:
                    self.log.debug(f"srsgateway: {server.name}: mission time {body['mission_time_s']} s"
                                   f"{' (paused)' if paused else ''} sent: {await self._detail(response)}")
        except asyncio.TimeoutError:
            problem = f"no answer within {timeout.total}s"
        except aiohttp.ClientError as ex:
            problem = f"gateway unreachable: {ex}"
        if problem is not None:
            if port not in self._clock_failing:
                self._clock_failing.add(port)
                self.log.warning(f"srsgateway: {server.name}: mission time not sent, {problem}")
            else:
                self.log.debug(f"srsgateway: {server.name}: mission time not sent, {problem}")
            return False
        if port in self._clock_failing:
            self._clock_failing.discard(port)
            self.log.info(f"srsgateway: {server.name}: the gateway takes the mission time again.")
        return True

    @staticmethod
    async def _detail(response: aiohttp.ClientResponse) -> str:
        try:
            text = await response.text()
        except (aiohttp.ClientError, UnicodeDecodeError, asyncio.TimeoutError):
            return '(unreadable answer)'
        return text[:MAX_DETAIL]


async def setup(bot: DCSServerBot):
    await bot.add_cog(SrsGateway(bot, SrsGatewayListener))
