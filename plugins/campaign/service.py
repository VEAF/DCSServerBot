"""The campaign routes, without Discord and without a bot object.

``CampaignService`` answers from three callbacks (the node's instances, an instance's server, the
config) so that the routes can be tested with the FastAPI test client; ``commands.py`` plugs the
real node into it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from starlette.requests import Request

from . import reader

DEFAULT_STALE_SECONDS = 600
VIEWS = reader.VIEWS


@dataclass(frozen=True)
class InstanceInfo:
    """An instance of the local node, as the routes need it."""
    name: str
    missions_dir: str
    #: the DCS server's name, None when no server is attached to the instance
    server_name: str | None
    #: the bot's status for the server (``Running``, ``Paused``, ``Shutdown`` ...), None when unknown
    server_status: str | None


class CampaignService:

    def __init__(self, instances: Callable[[], Iterable[InstanceInfo]], config: Callable[[], dict[str, Any]]):
        self._instances = instances
        self._config = config
        self.reader = reader.StateReader()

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
        return [(c, infos[c.instance]) for c in reader.find_campaigns(
            sources, only_instances=only, folders_exclude=exclude)]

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
            })
        return out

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
            return reader.Campaign(reader.campaign_key(info.name, folder), info.name, folder, state), info
        raise reader.CampaignError(404, "unknown_campaign", "unknown campaign")

    async def sitac(self, key: str | None, server_name: str | None, campaign: str | None, view: str
                    ) -> dict[str, Any]:
        found, info = self._find(key, server_name, campaign)
        _, _, stale_seconds = self._settings()
        read = await self.reader.read(found.state_path)
        return reader.build_envelope(found, info.server_name or info.name, info.server_status or "Unknown",
                                     read, view=view, stale_seconds=stale_seconds)


def _error(error: reader.CampaignError) -> JSONResponse:
    headers = {"Retry-After": "5"} if error.status == 503 else None
    return JSONResponse({"reason": error.reason, "detail": str(error)}, status_code=error.status, headers=headers)


def make_router(service: CampaignService, verifier: Any, prefix: str = "") -> APIRouter:
    """The router of the two routes; ``verifier`` is an ``ApiVerifier`` (the restapi key and levels)."""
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
    return router
