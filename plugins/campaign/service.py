"""The campaign routes, without Discord and without a bot object.

``CampaignService`` answers from three callbacks (the node's instances, an instance's server, the
config) so that the routes can be tested with the FastAPI test client; ``commands.py`` plugs the
real node into it.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from starlette.requests import Request

from . import actions, history, live, notes, point, reader, transponders

log = logging.getLogger(__name__)

DEFAULT_STALE_SECONDS = 600
#: the bot's statuses of a server whose mission can take a lease
LEASE_STATUSES = ("Running", "Paused")
VIEWS = reader.VIEWS
#: the status of a campaign whose server runs another mission
NOT_RUNNING = "Stopped"


@dataclass(frozen=True)
class RunningCampaign:
    """The campaign a mission says it runs (``campaign`` of ``campaignMissionStarted``)."""
    name: str
    #: its folder in ``Missions/Saves``
    folder: str
    #: whether it keeps its state from a mission to the next: the only kind this plugin serves
    persistent: bool


def read_running(value: Any) -> RunningCampaign | None:
    """The campaign of a ``campaignMissionStarted``, None when the mission runs none."""
    if not isinstance(value, dict) or not isinstance(value.get("folder"), str) or not value["folder"]:
        return None
    name = value.get("name")
    return RunningCampaign(name if isinstance(name, str) and name else value["folder"], value["folder"],
                           value.get("persistent") is True)


@dataclass(frozen=True)
class InstanceInfo:
    """An instance of the local node, as the routes need it."""
    name: str
    missions_dir: str
    #: the DCS server's name, None when no server is attached to the instance
    server_name: str | None
    #: the bot's status for the server (``Running``, ``Paused``, ``Shutdown`` ...), None when unknown
    server_status: str | None
    #: True when the DCS server has a password: its campaigns are private (VMCT FEAT-CAMPAIGN-SITAC-ACCESS)
    private: bool = False


@dataclass(frozen=True)
class ServerOps:
    """What a restore needs of an instance's DCS server (``commands.py`` plugs the real one)."""
    #: how many players are connected now
    players: Callable[[], int]
    #: warn the players of a restore in ``seconds`` (DCS text, SRS guard; Discord too when ``first``)
    warn: Callable[[int, bool], Awaitable[None]]
    #: stop the mission, and start it again
    stop: Callable[[], Awaitable[None]]
    start: Callable[[], Awaitable[None]]


class CampaignService:

    def __init__(self, instances: Callable[[], Iterable[InstanceInfo]], config: Callable[[], dict[str, Any]],
                 send_lease: Callable[[str, int], Awaitable[bool]] | None = None, feed: live.LiveFeed | None = None,
                 server_ops: Callable[[str], ServerOps | None] | None = None,
                 send_action: Callable[[str, dict[str, Any]], Awaitable[bool]] | None = None,
                 limiter: actions.RateLimiter | None = None, answer_seconds: float = actions.ANSWER_SECONDS,
                 ask_point: Callable[[str, float, float], Awaitable[dict[str, Any] | None]] | None = None,
                 point_limiter: actions.RateLimiter | None = None,
                 fetch_transponders: Callable[[str], Awaitable[list[Any] | None]] | None = None,
                 discord_level: Callable[[int], Awaitable[int | None]] | None = None,
                 send_notes: Callable[[str, dict[str, Any]], Awaitable[bool]] | None = None,
                 slots: Callable[[str], dict[str, str]] | None = None):
        self._instances = instances
        self._config = config
        #: hands a lease to the mission of an instance's server; False when it could not
        self._send_lease = send_lease
        #: an instance's server, for a restore; None when the instance has none
        self._server_ops = server_ops
        #: hands a website action to the mission of an instance's server; False when it could not
        self._send_action = send_action
        #: the lit transponders of an instance's SRS pilots (the srsgateway plugin); None when it cannot tell
        self._fetch_transponders = fetch_transponders
        #: the level the veafpilots table gives a Discord id (the veafpilots plugin); None when it gives none
        self._discord_level = discord_level
        #: hands a message of the tactical notes to the mission of an instance's server; False when it could not
        self._send_notes = send_notes
        #: the side of the slot each player of an instance's server holds now, by UCID (``slots.by_ucid``)
        self._slots = slots
        #: by instance, the version of ``lua/commands.lua`` its DCS server runs, as it tells it (``campaignHook``)
        self.hooks: dict[str, int] = {}
        #: by instance, the campaign its mission says it runs, None when it says it runs none; no entry when the mission
        #: did not say (older than VEAF/website-2026#356, or not VMCT's)
        self._running: dict[str, RunningCampaign | None] = {}
        #: by instance, one set of notes written and sent at a time: the mission puts a set's messages together in order
        self._notes_locks: dict[str, asyncio.Lock] = {}
        self.limiter = limiter or actions.RateLimiter()
        #: asks the hook environment of an instance's server what DCS gives for a point; None when it did not answer
        self._ask_point = ask_point
        #: the points asked per user, apart from the actions: a click on the map is not an action in the mission
        self.point_limiter = point_limiter or actions.RateLimiter()
        self.answers = actions.AnswerBroker()
        self._answer_seconds = answer_seconds
        self.reader = reader.StateReader()
        self.feed = feed or live.LiveFeed()
        #: by campaign key, the (seq, mtime) of the save last copied: a save is copied once
        self._last_copied: dict[str, tuple[int | None, float]] = {}
        #: the campaigns whose share is out of reach and already warned about
        self._share_warned: set[str] = set()
        #: by campaign key, the restore running (warning, then the restore itself)
        self.restoring: dict[str, asyncio.Task] = {}

    # -- config -----------------------------------------------------------------------------

    def _settings(self) -> tuple[list[str] | None, str | None, int]:
        config = self._config() or {}
        return config.get("instances") or None, config.get("folders_exclude") or None, int(
            config.get("stale_seconds", DEFAULT_STALE_SECONDS))

    def _campaigns(self) -> list[tuple[reader.Campaign, InstanceInfo]]:
        only, exclude, _ = self._settings()
        infos = {i.name: i for i in self._instances()}
        sources = [reader.InstanceSource(i.name, Path(i.missions_dir) / "Saves") for i in infos.values()
                   if i.missions_dir]
        return [(c, self._as_of(c, infos[c.instance])) for c in reader.find_campaigns(
            sources, only_instances=only, folders_exclude=exclude)]

    # -- the campaign that runs --------------------------------------------------------------

    def mission_known(self, instance: str) -> bool:
        """Whether the instance's mission said which campaign it runs, or that it runs none."""
        return instance in self._running

    def _as_of(self, campaign: reader.Campaign, info: InstanceInfo) -> InstanceInfo:
        """``info`` as this campaign sees it: ``NOT_RUNNING`` when the server's mission says it runs another campaign, or
        none.  A mission that did not say leaves the server's status, as before."""
        if info.server_status not in LEASE_STATUSES or not self.mission_known(info.name):
            return info
        running = self._running[info.name]
        # Windows ignores the case of a folder's name
        if running is not None and running.folder.casefold() == campaign.folder.casefold():
            return info
        return replace(info, server_status=NOT_RUNNING)

    def running_campaign(self, instance: str) -> dict[str, Any] | None:
        """The campaign an instance's server runs now, as its mission says it: ``{name, persistent, key}``, ``key`` None
        while the plugin cannot serve it (not saved yet, not persistent, or left out by the config).  None when the
        server does not run, runs no campaign, or its mission did not say."""
        info = next((i for i in self._instances() if i.name == instance), None)
        running = self._running.get(instance)
        if running is None or info is None or info.server_status not in LEASE_STATUSES:
            return None
        key = None
        if running.persistent:
            try:
                found, _ = self._find(reader.campaign_key(instance, running.folder), None, None)
                if any(path.exists() for path in reader.state_files(found.state_path)):
                    key = found.key
            except (reader.CampaignError, OSError):
                pass
        return {"name": running.name, "persistent": running.persistent, "key": key}

    # -- the two answers --------------------------------------------------------------------

    async def list_campaigns(self) -> list[dict[str, Any]]:
        out = []
        for campaign, info in self._campaigns():
            theatre = None
            mtime = None
            try:
                # cached: the first call parses, the next ones only stat
                read = await self.reader.read(campaign.state_path)
                theatre = read.block.get("theatre") if isinstance(read.block.get("theatre"), str) else None
                mtime = read.mtime  # the time of the save served, not of a slot being written
            except reader.CampaignError:
                pass  # listed all the same: /campaign/sitac says why it cannot be served
            if mtime is None:
                try:
                    mtime = max(p.stat().st_mtime for p in reader.state_files(campaign.state_path) if p.exists())
                except (OSError, ValueError):
                    mtime = None
            out.append({
                "key": campaign.key,
                "server_name": info.server_name or info.name,
                "instance": info.name,
                "campaign": campaign.folder,
                "theatre": theatre,
                "kind": "veaf",
                "updated_at": reader.iso_utc(mtime) if mtime is not None else None,
                "server_status": info.server_status or "Unknown",
                "private": info.private,
            })
        return out

    def _find_server(self, server: str) -> InstanceInfo:
        """The instance a server name names (the DCS server's name, or the instance's), for the live feed of any VMCT
        mission (VMCT FEAT-SITAC-LIVE-ANY-MISSION); an instance outside the configured ``instances`` is unknown.

        Raises:
            reader.CampaignError: 404 ``unknown_server``.
        """
        only, _, _ = self._settings()
        for info in self._instances():
            if (info.server_name == server or info.name == server) and info.server_name \
                    and not (only and info.name not in only):
                return info
        raise reader.CampaignError(404, "unknown_server", "unknown server")

    def _target(self, key: str | None, server_name: str | None, campaign: str | None, server: str | None
                ) -> tuple[reader.Campaign | None, InstanceInfo]:
        """A campaign and its instance (``_find``), or, given ``server`` alone, no campaign and the server's instance
        (``_find_server``)."""
        if server and not (key or server_name or campaign):
            return None, self._find_server(server)
        return self._find(key, server_name, campaign)

    @staticmethod
    def _names(found: reader.Campaign | None, info: InstanceInfo) -> dict[str, Any]:
        """How an answer names what it was asked for: the campaign's key, or none and the server."""
        return {"key": found.key} if found is not None else {"key": None, "server": info.server_name or info.name}

    def _find(self, key: str | None, server_name: str | None, campaign: str | None
              ) -> tuple[reader.Campaign, InstanceInfo]:
        if key:
            wanted = reader.split_campaign_key(key)
            who, folder = wanted if wanted else (None, None)
        elif server_name and campaign:
            who, folder = server_name, campaign
        else:
            raise reader.CampaignError(422, "missing_parameter", "give key, or server_name and campaign")
        only, exclude, _ = self._settings()
        if who is None or folder is None or not reader.is_plain_name(folder) or reader.CAMPAIGN_SEPARATOR in folder                 or (exclude and re.search(exclude, folder)):
            raise reader.CampaignError(404, "unknown_campaign", "unknown campaign")
        for info in self._instances():
            # a key names the instance; server_name may be either the DCS server's name or the instance's
            if info.name != who and not (not key and info.server_name == who):
                continue
            if not info.missions_dir or (only and info.name not in only) or not reader.is_plain_name(info.name)                     or reader.CAMPAIGN_SEPARATOR in info.name:
                continue
            state = Path(info.missions_dir) / "Saves" / folder / reader.STATE_FILE_NAME
            if not state.parent.is_dir():
                continue
            # no marker check here: a state cut short has none, and the reader decides (no_sitac_block, the
            # temporary, the last good parse, 503)
            campaign_found = reader.Campaign(reader.campaign_key(info.name, folder), info.name, folder, state)
            return campaign_found, self._as_of(campaign_found, info)
        raise reader.CampaignError(404, "unknown_campaign", "unknown campaign")

    async def sitac(self, key: str | None, server_name: str | None, campaign: str | None, view: str
                    ) -> dict[str, Any]:
        found, info = self._find(key, server_name, campaign)
        _, _, stale_seconds = self._settings()
        read = await self.reader.read(found.state_path)
        return reader.build_envelope(found, info.server_name or info.name, info.server_status or "Unknown",
                                     read, view=view, stale_seconds=stale_seconds)

    # -- the save history ------------------------------------------------------------------

    def _history(self) -> tuple[history.HistoryStore | None, dict[str, Any]]:
        conf = (self._config() or {}).get("history") or {}
        directory = conf.get("directory")
        return (history.HistoryStore(Path(directory)) if directory else None), conf

    async def capture_history(self, now: float | None = None) -> int:
        """Copy each campaign's save to the history when it is new; the number of copies taken.

        A share out of reach is warned about once per campaign and tried again at the next save: the campaign is
        never slowed down, the copy of a save missed then is lost.
        """
        store, _ = self._history()
        if store is None:
            return 0
        taken = 0
        for campaign, _info in self._campaigns():
            try:
                read = await self.reader.read(campaign.state_path)
            except reader.CampaignError:
                continue
            if read.from_cache_only or read.text is None:
                continue
            mark = (read.seq, read.mtime)
            if self._last_copied.get(campaign.key) == mark:
                continue
            try:
                summary = await asyncio.to_thread(store.take_copy, campaign.key, read.text, read.block,
                                                  saved_at=read.mtime, now=time.time() if now is None else now)
            except OSError as error:
                if campaign.key not in self._share_warned:
                    self._share_warned.add(campaign.key)
                    log.warning("campaign: %s: save history out of reach, tried again at the next save: %s",
                                campaign.key, error)
                self._last_copied[campaign.key] = mark
                continue
            if campaign.key in self._share_warned:
                self._share_warned.discard(campaign.key)
                log.info("campaign: %s: save history reachable again", campaign.key)
            self._last_copied[campaign.key] = mark
            if summary is not None:
                taken += 1
        return taken

    async def restore(self, key: str, copy_id: str, role: str, by: str, *, warn: bool, delay: int
                      ) -> dict[str, Any]:
        """Start the restore of a copy (FEAT-CAMPAIGN-SAVE-HISTORY); it runs in the background.

        Raises:
            reader.CampaignError: 503 ``history_disabled``, 404 ``unknown_campaign`` or ``unknown_copy``,
                403 ``forbidden``, 409 ``restore_running``, ``players_connected`` or ``server_unknown``.
        """
        store, _ = self._history()
        if store is None:
            raise reader.CampaignError(503, "history_disabled", "no save history is configured")
        found, info = self._find(key, None, None)
        running = self.restoring.get(found.key)
        if running is not None and not running.done():
            raise reader.CampaignError(409, "restore_running", "a restore of this campaign is already running")
        ops = self._server_ops(info.name) if self._server_ops else None
        if ops is None:
            raise reader.CampaignError(409, "server_unknown", "the campaign's server is not known to this node")
        request = history.RestoreRequest(found.key, copy_id, role, by, warn=warn, delay=delay)
        try:
            await asyncio.to_thread(history.check, store, request, ops.players())
        except history.RestoreRefused as refused:
            raise reader.CampaignError(refused.status, refused.reason, str(refused)) from refused
        try:
            current = await self.reader.read(found.state_path)
            text, block = (current.text, current.block) if not current.from_cache_only else (None, None)
        except reader.CampaignError:
            text, block = None, None

        async def run() -> None:
            try:
                await history.restore(
                    store, request, state_path=found.state_path, current_text=text, current_block=block,
                    players=ops.players, warn=ops.warn, stop=ops.stop, start=ops.start,
                    drop_cache=lambda: self._forget(found), sleep=asyncio.sleep, now=time.time)
                log.info("campaign: %s: %s restored by %s (%s)", found.key, copy_id, by, role)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # logged in the restore log too, with its step
                log.error("campaign: %s: restore of %s failed: %s", found.key, copy_id, error)

        self.restoring[found.key] = asyncio.create_task(run())
        return {"key": found.key, "copy": copy_id, "status": "scheduled",
                "delay": delay if (warn and role == "admin") else 0}

    def _forget(self, campaign: reader.Campaign) -> None:
        self.reader.forget(campaign.state_path)
        # the restored save is copied again only if the mission saves something new
        self._last_copied.pop(campaign.key, None)

    # -- the live feed ----------------------------------------------------------------------

    async def open_lease(self, key: str | None, server_name: str | None, campaign: str | None, seconds: Any,
                         server: str | None = None) -> dict[str, Any]:
        """Open or renew the live feed's lease of a campaign's mission (FEAT-CAMPAIGN-SITAC-REALTIME), or of a
        server's mission (``server``, VMCT FEAT-SITAC-LIVE-ANY-MISSION)."""
        found, info = self._target(key, server_name, campaign, server)
        if info.server_status not in LEASE_STATUSES or self._send_lease is None:
            raise reader.CampaignError(409, "server_not_running", "the campaign's server is not running")
        lease = live.lease_seconds(seconds)
        # the mission sends its weather once; the bot asks for it until it has it: at the first lease, and after its own
        # restart (VMCT FEAT-SITAC-LIVE-WEATHER)
        if not await self._send_lease(info.name, lease, not self.feed.has_weather(info.name)):
            raise reader.CampaignError(503, "lease_not_sent", "the lease could not be handed to the mission")
        self.feed.open_lease(info.name, lease)
        return {**self._names(found, info), "lease_seconds": lease}

    async def live(self, key: str | None, server_name: str | None, campaign: str | None, view: str = "full",
                   server: str | None = None, side: str | None = None, with_slots: bool = False) -> dict[str, Any]:
        """The last live tables of a campaign's mission, while its lease runs, in ``view`` (``full`` for the game
        master, ``advanced`` for the controller: the players' side is read from the campaign's save).

        Given ``server`` alone, the tables of that server's mission (VMCT FEAT-SITAC-LIVE-ANY-MISSION): the side whose
        radars count (``detected``) and whose pilots' fuel and weapons the controller sees is the players' side when
        the mission says one (a campaign's: the same cut as by its key, whatever ``side`` asks), else ``side``, blue
        by default.

        ``with_slots`` adds ``slots``, the side of the slot each connected player holds, by UCID (VMCT
        FEAT-SITAC-PILOT-SIDE-BY-SLOT): for the website's backend alone, which must not pass it on, hence never
        unless asked.  Empty for a campaign, whose map follows its players' side whatever the slot."""
        found, info = self._target(key, server_name, campaign, server)
        tables = self.feed.view(info.name)
        # the transponders from SRS, joined to their aircraft before the cut (FEAT-CAMPAIGN-SITAC-CONTROLLER 17)
        if self._fetch_transponders is not None and tables.get("players"):
            lit = await self._fetch_transponders(info.name)
            if lit:
                tables = {**tables, "players": transponders.join(tables["players"], lit)}
        if found is not None and view != "full":
            own = reader.player_side_of((await self.reader.read(found.state_path)).block)
        else:
            own = self.feed.side(info.name) or side or reader.DEFAULT_PLAYER_SIDE
        tables = reader.live_view_of(tables, view, own)
        if with_slots:
            both_play = found is None and self.feed.side(info.name) is None
            tables = {**tables, "slots": self._slots(info.name) if both_play and self._slots is not None else {}}
        # ``view`` says which cut this is, so a website can refuse a bot too old to know the parameter (it would
        # ignore it and serve ``full``)
        return {**self._names(found, info), "view": view, "side": own, **tables}

    # -- the website's actions --------------------------------------------------------------

    async def _level_of_discord_id(self, discord_id: int | None) -> int | None:
        """The level the veafpilots table gives a Discord id; None without an id, without the plugin, or when it cannot
        be read (logged): the user then acts at the base level, never above it."""
        if discord_id is None or self._discord_level is None:
            return None
        try:
            return await self._discord_level(discord_id)
        except Exception as error:  # a lower level, never a refused action nor a higher one
            log.warning("campaign: cannot read the level of Discord id %s, base level taken: %r", discord_id, error)
            return None

    async def run_action(self, key: str | None, user: str, role: str, body: dict[str, Any],
                         discord_id: int | None = None, server: str | None = None) -> dict[str, Any]:
        """Run a website user's action in a campaign's mission and return its answer (FEAT-CAMPAIGN-SITAC-GAME-MASTER).

        The role and the user's Discord id give the level (``actions.level_of``: the game master 90, a pilot the level
        of the veafpilots table, FEAT-CAMPAIGN-SITAC-ACCESS), the rate is bounded per user (``actions.per_minute`` of
        the config), the mission runs the action and answers ``{ok, reason, message}``.

        Raises:
            reader.CampaignError: 403 ``forbidden``, 422 ``bad_request``, 404 ``unknown_campaign``, 409
                ``server_not_running`` or ``hook_outdated``, 429 ``rate_limited``, 503 ``action_not_sent``, 504
                ``no_answer``.
        """
        if body.get("kind") == actions.NOTES_KIND:
            return await self.run_notes(key, user, role, body, server)
        discord_level = None
        if role in actions.PILOT_ROLES:
            discord_level = await self._level_of_discord_id(discord_id)
        try:
            request = actions.build_request(user, role, body, discord_level)
        except actions.ActionRefused as refused:
            raise reader.CampaignError(refused.status, refused.reason, str(refused)) from refused
        found, info = self._target(key, None, None, server)
        if info.server_status not in LEASE_STATUSES or self._send_action is None:
            raise reader.CampaignError(409, "server_not_running", "the campaign's server is not running")
        per_minute = int(((self._config() or {}).get("actions") or {}).get("per_minute", actions.DEFAULT_PER_MINUTE))
        if not self.limiter.allow(user, per_minute):
            raise reader.CampaignError(429, "rate_limited", f"{per_minute} actions a minute at most")
        if self.hooks.get(info.name, actions.HOOK_VERSION) < actions.HOOK_VERSION:
            raise self._hook_outdated(info)
        answer = self.answers.expect(request["id"])
        try:
            if not await self._send_action(info.name, request):
                raise reader.CampaignError(503, "action_not_sent", "the action could not be handed to the mission")
            if info.name not in self.hooks:
                # a current hook tells its version before the mission runs anything: no word of it, nor an answer, and
                # the server runs the file of before the update
                await asyncio.wait({answer}, timeout=min(actions.OLD_HOOK_SECONDS, self._answer_seconds))
                if not answer.done() and info.name not in self.hooks:
                    raise self._hook_outdated(info)
            data = await asyncio.wait_for(answer, self._answer_seconds)
        except asyncio.TimeoutError as error:
            raise reader.CampaignError(504, "no_answer", "the mission did not answer") from error
        finally:
            self.answers.forget(request["id"])
        names = self._names(found, info)
        log.info("campaign: %s: %s (%s, level %s) ran a %s action: %s", names.get("server") or names["key"], user, role,
                 request["level"], request["kind"], "done" if data.get("ok") else f"refused, {data.get('reason')}")
        return {**names, "id": request["id"], "ok": data.get("ok") is True, "reason": data.get("reason"),
                "message": data.get("message")}

    @staticmethod
    def _hook_outdated(info: InstanceInfo) -> reader.CampaignError:
        """The server's DCS runs a ``lua/commands.lua`` older than this plugin: only a restart of DCS loads the new one."""
        return reader.CampaignError(409, "hook_outdated",
                                    f"{info.server_name or info.name} must be restarted: its DCS runs an older version "
                                    "of the bot's campaign plugin")

    def mission_loaded(self, instance: str) -> None:
        """A new mission run: the last one's live tables, lease and campaign are forgotten, and the version its hook told,
        since DCS may have been restarted with the file of an update."""
        self.feed.on_mission_load(instance)
        self._running.pop(instance, None)
        self.hooks.pop(instance, None)

    def hook_told(self, instance: str, data: dict[str, Any]) -> None:
        """A ``campaignHook`` arrived: the version of ``lua/commands.lua`` the instance's DCS server runs."""
        version = data.get("version")
        if isinstance(version, (int, float)) and not isinstance(version, bool):
            self.hooks[instance] = int(version)

    # -- the tactical notes ------------------------------------------------------------------

    async def run_notes(self, key: str | None, user: str, role: str, body: dict[str, Any], server: str | None
                        ) -> dict[str, Any]:
        """Keep a server's tactical notes for a theatre, and draw them in its mission (VMCT FEAT-SITAC-LIVE-FEEDBACK).

        The set is whole: what it lacks is erased.  ``drawn`` is the running mission's own word: false when the server
        is down, its DCS or its mission older than the notes, on another map, or running a campaign (it draws none).
        The notes are kept all the same, and handed to each mission that starts and asks.

        Raises:
            reader.CampaignError: 403 ``forbidden``, 422 ``bad_request``, 404 ``unknown_server``, 503
                ``notes_not_saved``.
        """
        if role not in notes.ROLES:
            raise reader.CampaignError(403, "forbidden", f"the role {role!r} writes no note")
        if not server or key:
            raise reader.CampaignError(422, "bad_request", "the notes are a server's, not a campaign's")
        try:
            theatre, wanted = notes.read_set(body)
        except actions.ActionRefused as refused:
            raise reader.CampaignError(refused.status, refused.reason, str(refused)) from refused
        found, info = self._target(None, None, None, server)
        request_id = uuid.uuid4().hex
        answer = self.answers.expect(request_id)
        drawn = False
        try:
            async with self._notes_lock(info.name):
                if not info.missions_dir:
                    raise OSError("the instance has no missions folder")
                notes.save(info.missions_dir, info.name, theatre, wanted)
                sent = info.server_status in LEASE_STATUSES and await self._draw_notes(
                    info.name, theatre, wanted, request_id)
            if sent:
                drawn = (await asyncio.wait_for(answer, actions.NOTES_SECONDS)).get("ok") is True
        except asyncio.TimeoutError:
            log.info("campaign: %s: the mission did not say it drew the notes", info.name)
        except OSError as error:
            log.warning("campaign: %s: cannot keep the tactical notes: %s", info.name, error)
            raise reader.CampaignError(503, "notes_not_saved", "the notes could not be kept on the server") from error
        finally:
            self.answers.forget(request_id)
        log.info("campaign: %s: %s (%s) set %d notes on %s", info.name, user, role, len(wanted), theatre)
        return {**self._names(found, info), "ok": True, "drawn": drawn}

    def _notes_lock(self, instance: str) -> asyncio.Lock:
        return self._notes_locks.setdefault(instance, asyncio.Lock())

    async def _draw_notes(self, instance: str, theatre: str, wanted: list[dict[str, Any]],
                          request_id: str | None = None) -> bool:
        """Send a set, under the instance's lock; the mission answers the one that carries an id."""
        if self._send_notes is None:
            return False
        for message in notes.messages(theatre, wanted):
            if not await self._send_notes(instance, {**message, "id": request_id} if request_id else message):
                return False
        return True

    async def mission_started(self, instance: str, data: dict[str, Any]) -> None:
        """A mission says which campaign it runs, and asks for its notes, as it starts or when asked
        (``campaignMissionStarted``): it gets the server's notes for that theatre, an empty set included, so that it stops
        asking."""
        if "campaign" in data:  # an older mission does not say
            self._running[instance] = read_running(data["campaign"])
        theatre = data.get("theatre")
        info = next((i for i in self._instances() if i.name == instance), None)
        if not isinstance(theatre, str) or info is None or not info.missions_dir:
            return
        async with self._notes_lock(instance):
            await self._draw_notes(instance, theatre, notes.load(info.missions_dir, instance).get(theatre, []))

    # -- DCS's answer for a point ------------------------------------------------------------

    async def point(self, key: str | None, user: str, role: str, lat: float, lon: float, server: str | None = None
                    ) -> dict[str, Any]:
        """DCS's terrain elevation, MGRS and lat/lon of a point, from the server running a campaign
        (FEAT-CAMPAIGN-SITAC-ELEVATION 02): the website's markpoints and clicks on an empty point.

        The role must be one that acts on the map (``actions.acts``: the base pilot and up), the rate is bounded per user
        (``point.per_minute`` of the config).

        Raises:
            reader.CampaignError: 403 ``forbidden``, 422 ``bad_request`` or ``outside_theatre``, 404 ``unknown_campaign``,
                409 ``server_not_running``, ``hook_outdated`` or ``other_theatre``, 429 ``rate_limited``, 502 ``dcs_error``, 504 ``no_answer``.
        """
        if not actions.acts(role):
            raise reader.CampaignError(403, "forbidden", f"the role {role!r} gets no point from DCS")
        try:
            point.check_lat_lon(lat, lon)
        except point.PointRefused as refused:
            raise reader.CampaignError(refused.status, refused.reason, str(refused)) from refused
        found, info = self._target(key, None, None, server)
        if info.server_status not in LEASE_STATUSES or self._ask_point is None:
            raise reader.CampaignError(409, "server_not_running", "the campaign's server is not running")
        per_minute = int(((self._config() or {}).get("point") or {}).get("per_minute", point.DEFAULT_PER_MINUTE))
        if not self.point_limiter.allow(user, per_minute):
            raise reader.CampaignError(429, "rate_limited", f"{per_minute} points a minute at most")
        try:
            # a server's mission has no save: its own map is the one
            theatre = (await self.reader.read(found.state_path)).block.get("theatre") if found is not None else None
        except reader.CampaignError:
            theatre = None  # a save that cannot be read now: the server's own map is taken as the campaign's
        answer = await self._ask_point(info.name, lat, lon)
        if answer is None and self.hooks.get(info.name, 0) < actions.HOOK_VERSION:
            raise self._hook_outdated(info)
        try:
            return {**self._names(found, info), **point.answer_of(answer, theatre if isinstance(theatre, str) else None)}
        except point.PointRefused as refused:
            raise reader.CampaignError(refused.status, refused.reason, str(refused)) from refused

    async def refreshed(self, instance: str, data: dict[str, Any]) -> None:
        """A save holding a capture was just written (``campaignRefresh``): noted for the live route, and the
        instance's campaigns read at once, so that the next sitac request finds them parsed."""
        self.feed.on_refresh(instance, data)
        for campaign, info in self._campaigns():
            if info.name == instance:
                try:
                    await self.reader.read(campaign.state_path)
                except reader.CampaignError:
                    pass  # /campaign/sitac says why when it is asked


#: The views the live routes serve: the game master's and the controller's; never the public one.
LIVE_VIEWS = "^(advanced|full)$"
#: The sides a server's live table is cut for (VMCT FEAT-SITAC-LIVE-ANY-MISSION).
LIVE_SIDES = "^(blue|red)$"


def _error(error: reader.CampaignError) -> JSONResponse:
    headers = {"Retry-After": "5"} if error.status == 503 else None
    return JSONResponse({"reason": error.reason, "detail": str(error)}, status_code=error.status, headers=headers)


def make_router(service: CampaignService, verifier: Any, prefix: str = "") -> APIRouter:
    """The router of the campaign routes; ``verifier`` is an ``ApiVerifier`` (the restapi key and levels)."""
    router = APIRouter(prefix=prefix)

    async def list_route():
        return await service.list_campaigns()

    async def sitac_route(request: Request, key: str | None = Query(default=None), server_name: str | None = Query(default=None),
                          campaign: str | None = Query(default=None),
                          view: str = Query(default="public", pattern="^(public|advanced|full)$")):
        # belt and braces: a restapi.yaml that lets this route through with no credential (level "none")
        # must hand out the public view only.  Beyond that the website is trusted to ask for the view it
        # grants its user: the bot has no per-key view level.
        if view != "public" and getattr(request.state, "auth_scheme", None) == "none":
            return JSONResponse({"reason": "forbidden", "detail": f"the {view} view needs a credential"}, status_code=403)
        try:
            return await service.sitac(key, server_name, campaign, view)
        except reader.CampaignError as error:
            return _error(error)

    def refused(request: Request) -> JSONResponse | None:
        # the live routes are the game master's and the controller's: never with no credential, whatever
        # restapi.yaml says
        if getattr(request.state, "auth_scheme", None) == "none":
            return JSONResponse({"reason": "forbidden", "detail": "the live feed needs a credential"}, status_code=403)
        return None

    async def lease_route(request: Request, key: str | None = Query(default=None),
                          server_name: str | None = Query(default=None), campaign: str | None = Query(default=None),
                          seconds: int = Query(default=live.DEFAULT_LEASE_SECONDS, ge=1, le=live.MAX_LEASE_SECONDS),
                          view: str = Query(default="full", pattern=LIVE_VIEWS),
                          server: str | None = Query(default=None, max_length=200)):
        # ``view`` changes nothing to the lease (one per mission, whoever asks): only ``public`` is refused, a 422
        if (refusal := refused(request)) is not None:
            return refusal
        try:
            return await service.open_lease(key, server_name, campaign, seconds, server)
        except reader.CampaignError as error:
            return _error(error)

    async def live_route(request: Request, key: str | None = Query(default=None),
                         server_name: str | None = Query(default=None), campaign: str | None = Query(default=None),
                         view: str = Query(default="full", pattern=LIVE_VIEWS),
                         server: str | None = Query(default=None, max_length=200),
                         side: str | None = Query(default=None, pattern=LIVE_SIDES),
                         slots: bool = Query(default=False)):
        if (refusal := refused(request)) is not None:
            return refusal
        try:
            return await service.live(key, server_name, campaign, view, server, side, slots)
        except reader.CampaignError as error:
            return _error(error)

    async def restore_route(request: Request, key: str = Query(...), copy: str = Query(...),
                            role: str = Query(..., pattern="^(game_master|admin)$"), by: str = Query(..., max_length=100),
                            warn: bool = Query(default=False),
                            delay: int = Query(default=history.DEFAULT_DELAY, ge=0, le=900)):
        # a restore stops the mission: never with no credential, whatever restapi.yaml says
        if getattr(request.state, "auth_scheme", None) == "none":
            return JSONResponse({"reason": "forbidden", "detail": "a restore needs a credential"}, status_code=403)
        try:
            return JSONResponse(await service.restore(key, copy, role, by, warn=warn, delay=delay), status_code=202)
        except reader.CampaignError as error:
            return _error(error)

    async def action_route(request: Request, key: str | None = Query(default=None),
                           server: str | None = Query(default=None, max_length=200),
                           user: str = Query(..., min_length=1, max_length=100),
                           role: str = Query(..., max_length=40),
                           discord_id: str | None = Query(default=None, pattern=r"^\d{1,20}$")):
        # an action changes the mission: never with no credential, whatever restapi.yaml says
        if getattr(request.state, "auth_scheme", None) == "none":
            return JSONResponse({"reason": "forbidden", "detail": "an action needs a credential"}, status_code=403)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"reason": "bad_request", "detail": "a JSON object is expected"}, status_code=422)
        if not key and not server:
            return JSONResponse({"reason": "missing_parameter", "detail": "give key or server"}, status_code=422)
        try:
            return await service.run_action(key, user, role, body, int(discord_id) if discord_id else None, server)
        except reader.CampaignError as error:
            return _error(error)

    async def point_route(request: Request, key: str | None = Query(default=None),
                          server: str | None = Query(default=None, max_length=200),
                          user: str = Query(..., min_length=1, max_length=100),
                          role: str = Query(..., max_length=40), lat: float = Query(...), lon: float = Query(...)):
        # never with no credential, whatever restapi.yaml says: it reaches into a running server
        if getattr(request.state, "auth_scheme", None) == "none":
            return JSONResponse({"reason": "forbidden", "detail": "a point needs a credential"}, status_code=403)
        if not key and not server:
            return JSONResponse({"reason": "missing_parameter", "detail": "give key or server"}, status_code=422)
        try:
            return await service.point(key, user, role, lat, lon, server)
        except reader.CampaignError as error:
            return _error(error)

    # like restapi: an endpoint switched off (``endpoints.<path>.enabled: false``) is not mounted at all
    policy = getattr(verifier, "policy", None)

    def enabled(path: str) -> bool:
        return policy is None or policy.endpoint_enabled(path)

    if enabled("campaign/list"):
        router.add_api_route("/campaign/list", list_route, methods=["GET"], tags=["Campaign"],
                             summary="Campaigns found on this node.",
                             dependencies=[Depends(verifier.legacy_dependency(path="campaign/list"))])
    if enabled("campaign/sitac"):
        router.add_api_route("/campaign/sitac", sitac_route, methods=["GET"], tags=["Campaign"],
                             summary="The sitac block of one campaign (public, advanced or full view).",
                             dependencies=[Depends(verifier.legacy_dependency(path="campaign/sitac"))])
    if enabled("campaign/live/lease"):
        router.add_api_route("/campaign/live/lease", lease_route, methods=["POST"], tags=["Campaign"],
                             summary="Open or renew the live feed of a campaign's mission (game master or controller).",
                             dependencies=[Depends(verifier.legacy_dependency(path="campaign/live/lease"))])
    if enabled("campaign/live"):
        router.add_api_route("/campaign/live", live_route, methods=["GET"], tags=["Campaign"],
                             summary="The last live positions of a campaign's mission (full or advanced view).",
                             dependencies=[Depends(verifier.legacy_dependency(path="campaign/live"))])
    if enabled("campaign/history/restore"):
        router.add_api_route("/campaign/history/restore", restore_route, methods=["POST"], tags=["Campaign"],
                             summary="Restore a copy of a campaign's save history (game master or admin).",
                             dependencies=[Depends(verifier.legacy_dependency(path="campaign/history/restore"))])
    if enabled("campaign/action"):
        router.add_api_route("/campaign/action", action_route, methods=["POST"], tags=["Campaign"],
                             summary="Run a website user's action in a campaign's mission (marker command, campaign menu).",
                             dependencies=[Depends(verifier.legacy_dependency(path="campaign/action"))])
    if enabled("campaign/point"):
        router.add_api_route("/campaign/point", point_route, methods=["GET"], tags=["Campaign"],
                             summary="DCS's terrain elevation, MGRS and lat/lon of a point, from the campaign's server.",
                             dependencies=[Depends(verifier.legacy_dependency(path="campaign/point"))])
    return router
