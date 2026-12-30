"""Persistent campaign state files: discovery, reading, cache and the public view.

A persistent campaign saves itself to ``<missions_dir>/Saves/<folder>/persistent.state``, a Lua data
literal (``return { ... }``).  Its ``sitac`` block is written for a map: zones in lat/lon, connections,
front line, territory, convoys, credits, players, support aircraft.

This module is pure: plain paths in, plain dicts out, no Discord and no bot object, so that it can be
tested alone and reused.  Nothing in it names a particular community.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from lupa import LuaRuntime

from . import transponders

log = logging.getLogger(__name__)

CAMPAIGN_SEPARATOR = "@"
STATE_FILE_NAME = "persistent.state"
#: the save is written in turn to the state file and to this second slot (``persistent.state.b``)
SECOND_SLOT_SUFFIX = ".b"
SITAC_MARKER = '["sitac"]='

#: Lua tables that are objects even when empty (everything else empty is a list).
ALWAYS_OBJECT_KEYS = frozenset({"playerStats", "sides", "bullseye", "capture"})

# The state is a data literal: it runs with no environment at all and can call nothing.
_EVAL_DATA = """
function(code)
  local chunk, err = load(code, "persistent.state", "t", {})
  if not chunk then error(err) end
  return chunk()
end
"""


class CampaignError(Exception):
    """A state that cannot be served; ``status`` and ``reason`` are the HTTP answer."""

    def __init__(self, status: int, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.status = status
        self.reason = reason


# --------------------------------------------------------------------------------------- names


def is_plain_name(name: str) -> bool:
    """A single directory name: no separator, no drive, no ``.`` or ``..``."""
    return (
        bool(name)
        and name not in (".", "..")
        and not any(char in name for char in "/\\:\0")
        and Path(name).parts == (name,)
    )


def campaign_key(instance: str, folder: str) -> str:
    return f"{instance}{CAMPAIGN_SEPARATOR}{folder}"


def split_campaign_key(key: str) -> tuple[str, str] | None:
    """The (instance, folder) of a campaign key, or None when the key is not one."""
    parts = key.split(CAMPAIGN_SEPARATOR)
    if len(parts) != 2 or not all(is_plain_name(part) for part in parts):
        return None
    return parts[0], parts[1]


def temporary_path(state_path: Path) -> Path:
    """The complete copy the campaign writes before the state file itself (``persistent.state.tmp``).

    Written by the campaign builds of before the two slots only; still read for a legacy file cut short.
    """
    return state_path.with_name(state_path.name + ".tmp")


def second_slot_path(state_path: Path) -> Path:
    """The second slot of the save (``persistent.state.b``); the state file itself is the first."""
    return state_path.with_name(state_path.name + SECOND_SLOT_SUFFIX)


def state_files(state_path: Path) -> tuple[Path, Path, Path]:
    """Every file a campaign's state may be read from: the two slots, then the legacy temporary."""
    return state_path, second_slot_path(state_path), temporary_path(state_path)


# ------------------------------------------------------------------------------- slot kinds

#: ``return {["seq"]=<n>`` opens a slot: the writer puts ``seq`` first in the table.
_SLOT_HEADER = re.compile(r'\Areturn\s*\{\s*\[\s*"seq"\s*\]\s*=\s*(\d+)')
#: ``-- VEAF-STATE-COMPLETE <n>`` is the last line of a whole slot (a Lua comment: the file stays loadable).
_SLOT_KEYWORD = re.compile(r"\n-- VEAF-STATE-COMPLETE (\d+)\s*\Z")


def slot_kind(text: str) -> tuple[str, int | None]:
    """What a save file is, from its text alone, and its header's ``seq``.

    ``complete``: a slot whose last line is the keyword of its own ``seq``.  ``legacy``: a file of the builds
    before the slots, with neither ``seq`` nor keyword.  ``cut``: anything else (a slot being written, or
    cut short by a crash), never served.
    """
    header = _SLOT_HEADER.match(text)
    keyword = _SLOT_KEYWORD.search(text)
    seq = int(header.group(1)) if header else None
    if header is None and keyword is None:
        return "legacy", None
    if header is not None and keyword is not None and int(keyword.group(1)) == seq:
        return "complete", seq
    return "cut", seq


# ----------------------------------------------------------------------------------- discovery

# (mtime_ns, size, has a sitac block) by state file: listing does not reread unchanged files
_marker_cache: dict[Path, tuple[int, int, bool]] = {}


def has_sitac_block(path: Path) -> bool:
    """Whether a state file carries the ``sitac`` block (older campaign builds do not)."""
    try:
        stat = path.stat()
    except OSError:
        return False
    cached = _marker_cache.get(path)
    if cached is not None and cached[:2] == (stat.st_mtime_ns, stat.st_size):
        return cached[2]
    try:
        found = SITAC_MARKER in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    _marker_cache[path] = (stat.st_mtime_ns, stat.st_size, found)
    return found


@dataclass(frozen=True)
class InstanceSource:
    """What discovery needs to know about a DCS instance."""
    name: str
    saves_dir: Path


@dataclass(frozen=True)
class Campaign:
    key: str
    instance: str
    folder: str
    state_path: Path


def find_campaigns(instances: Iterable[InstanceSource], *, only_instances: Iterable[str] | None = None,
                   folders_exclude: str | None = None) -> list[Campaign]:
    """The campaigns whose state file (either slot, or the temporary) carries a ``sitac`` block, sorted by key."""
    allowed = set(only_instances) if only_instances else None
    exclude = re.compile(folders_exclude) if folders_exclude else None
    found: list[Campaign] = []
    for instance in instances:
        if (allowed is not None and instance.name not in allowed) or not is_plain_name(instance.name) \
                or CAMPAIGN_SEPARATOR in instance.name:
            continue
        try:
            folders = sorted(f for f in instance.saves_dir.iterdir() if f.is_dir())
        except OSError:
            continue
        for folder in folders:
            if CAMPAIGN_SEPARATOR in folder.name or not is_plain_name(folder.name):
                continue
            if exclude is not None and exclude.search(folder.name):
                continue
            state = folder / STATE_FILE_NAME
            # the other files too: a slot is half-written for a moment at every save
            if any(has_sitac_block(path) for path in state_files(state)):
                found.append(Campaign(campaign_key(instance.name, folder.name), instance.name, folder.name, state))
    return sorted(found, key=lambda c: c.key)


# -------------------------------------------------------------------------- Lua -> JSON values


#: the keys under which a list with holes was already logged: once per key and per process, not at every read
_sparse_logged: set[str] = set()


def lua_to_json(value: Any, key: str | None = None) -> Any:
    """A lupa value as JSON data.

    A table whose keys are all positive integers is a list, in the order of its indexes, any other table an
    object.  A list with holes (``{[1]=a, [3]=c}``, a writer that removed an entry with ``t[i] = nil``) stays a
    list without the holes, and is logged once per key.  An empty table is ``[]``, except under the keys that
    are always objects.
    """
    if not hasattr(value, "items"):
        return value
    items = list(value.items())
    if not items:
        return {} if key in ALWAYS_OBJECT_KEYS else []
    keys = [k for k, _ in items]
    if all(isinstance(k, int) and not isinstance(k, bool) and k > 0 for k in keys):
        if max(keys) != len(keys):
            where = key or "a nested list"
            if where not in _sparse_logged:
                _sparse_logged.add(where)
                log.warning("campaign state: the list under %r has holes (indexes up to %d for %d entries); "
                            "read in index order without them", where, max(keys), len(keys))
        return [lua_to_json(v) for _, v in sorted(items, key=lambda kv: kv[0])]
    return {str(k): lua_to_json(v, str(k)) for k, v in items}


def parse_state(code: str) -> dict[str, Any]:
    """Run a state file and return its ``sitac`` block as JSON data, cleaned.

    Raises:
        CampaignError: 503 ``state_unreadable`` (not a readable state), 404 ``no_sitac_block``.
    """
    try:
        lua = LuaRuntime(unpack_returned_tuples=True, register_eval=False)
        state = lua.eval(_EVAL_DATA)(code)
        sitac = state["sitac"] if state is not None and hasattr(state, "items") else None
        block = lua_to_json(sitac, "sitac") if sitac is not None else None
    except Exception as error:  # lupa raises LuaError, or a TypeError on a value that is not a table
        raise CampaignError(503, "state_unreadable", f"unreadable campaign state: {error}") from error
    if not isinstance(block, dict):
        raise CampaignError(404, "no_sitac_block", "the campaign state carries no sitac block")
    return clean_block(block)


# --------------------------------------------------------------------------------- cleaning


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_point(value: Any) -> bool:
    return isinstance(value, list) and len(value) == 2 and all(_is_number(v) for v in value)


def clean_block(block: dict[str, Any]) -> dict[str, Any]:
    """Drop malformed entries (rather than failing the whole read); every other key is kept as is."""
    block = dict(block)
    if "zones" in block:
        zones = block["zones"] if isinstance(block["zones"], list) else []
        block["zones"] = [z for z in zones if isinstance(z, dict) and isinstance(z.get("name"), str)
                          and _is_number(z.get("lat")) and _is_number(z.get("lon"))]
    if "connections" in block:
        conns = block["connections"] if isinstance(block["connections"], list) else []
        block["connections"] = [c for c in conns if isinstance(c, list) and len(c) == 2
                                and all(isinstance(n, str) for n in c)]
    if "front" in block:
        front = block["front"] if isinstance(block["front"], list) else []
        block["front"] = [s for s in front if isinstance(s, list) and len(s) == 2 and all(_is_point(p) for p in s)]
    if "territory" in block:
        cells = block["territory"] if isinstance(block["territory"], list) else []
        kept = []
        for cell in cells:
            if not isinstance(cell, dict) or not isinstance(cell.get("zone"), str):
                continue
            polygon = cell.get("polygon")
            points = [p for p in polygon if _is_point(p)] if isinstance(polygon, list) else []
            if len(points) >= 3:
                kept.append({**cell, "polygon": points})
        block["territory"] = kept
    return block


# ---------------------------------------------------------------------------------- the views

#: The three levels of the map, from the least to the most informed.
VIEWS = ("public", "advanced", "full")

#: The keys the public view lets through; anything else in the block is dropped by default (whitelist).
#: ``started``: the real time the mission run started (VMCT FEAT-CAMPAIGN-SITAC-CONTROLLER 16), a new value is a
#: restart, when the website clears its contact cards.
PUBLIC_TOP_KEYS = ("theatre", "campaign", "updated", "started", "zones", "connections", "front", "territory",
                   "bullseye", "convoys", "players", "support", "sides", "missions", "playerStats", "ejectedPilots")
PUBLIC_ZONE_KEYS = ("name", "kind", "lat", "lon", "mgrs", "owner", "waypoint", "awake",
                    # the terrain elevation at its centre, metres (FEAT-CAMPAIGN-SITAC-ELEVATION 01): on every chart
                    "elevation",
                    # the end of a capture and of a depot or factory rebuild, in mission time like ``updated``
                    # (FEAT-CAMPAIGN-REX-FEEDBACK-2026-12-12 08): both sides are told of them
                    "capture_ends", "rebuilt_at", "rebuild_kind")
#: An assault convoy announced on a zone, ``at`` the mission time it leaves: the public and advanced views keep the
#: players' side ones only (the other side learns of a convoy once it is on the road); a zone's ``bans`` are the game
#: master's and are never listed.
PUBLIC_ASSAULT_KEYS = ("side", "from", "at")
#: An airfield's weather as its ATIS gives it (VMCT writes it on airfield zones only); not a secret.
PUBLIC_WEATHER_KEYS = ("qnh_hpa", "qnh_inhg", "qfe_hpa", "qfe_inhg", "temperature_c", "wind_from_true",
                       "wind_from_mag", "wind_kt", "wind_mps", "calm", "runway")
#: The clouds of an airfield's weather, as its ATIS gives them: ``coverage`` (FEW, SCT, BKN, OVC or CAVOK) and ``base_ft`` (AGL).
PUBLIC_CLOUDS_KEYS = ("coverage", "base_ft")
#: The mission's weather, the ATIS at a point at sea level (VMCT ``veafWeather.sitacMissionWeather``): the website's
#: weather panel reads it alone. Its ``clouds`` take ``PUBLIC_CLOUDS_KEYS``, the base above SEA LEVEL.
PUBLIC_MISSION_WEATHER_KEYS = ("qnh_hpa", "qnh_inhg", "temperature_c", "wind_from_true", "wind_from_mag", "wind_kt",
                               "wind_mps", "calm", "visibility_m")
PUBLIC_TERRITORY_KEYS = ("zone", "owner", "polygon")
PUBLIC_CONVOY_KEYS = ("side", "from", "to", "units")
#: A player's ``callsign`` (his DCS slot's) and ``spawnedAt`` (the mission time of his birth in that aircraft) are
#: public: the website shows the callsign wherever the aircraft shows, and keys its contact card by the pair « player
#: + spawn » (VMCT FEAT-CAMPAIGN-SITAC-CONTROLLER 16).  ``objectId``, the live table's key to SRS, never leaves.
#: ``pressure_altitude`` (m), what an altimeter set to 1013.25 hPa reads, goes wherever an aircraft's ``altitude`` does:
#: the website's flight level (VMCT FEAT-CAMPAIGN-SITAC-WEAPONS 06).  Absent from an older mission.
PUBLIC_PLAYER_KEYS = ("playerName", "unitType", "coalition", "latitude", "longitude", "altitude", "pressure_altitude",
                      "callsign", "spawnedAt")
PUBLIC_SUPPORT_KEYS = ("name", "kind", "side", "alive", "latitude", "longitude", "altitude", "pressure_altitude",
                       "frequency", "tacan")
#: What a side's stock and credits are called in the block (``resources`` today, ``stock`` in newer writers), and its air
#: stock (``air``, VMCT FEAT-CAMPAIGN-AIR-ECONOMY: what the airbases make, paying everything the AI flies). A side's
#: ``priority_base``, the base it concentrates its defence on when short of aircraft, is not listed: game master only.
PUBLIC_SIDE_KEYS = ("resources", "stock", "credits", "air")
#: A task of the players' board (``missions``), told to their whole side in game; ``by`` is ``gm`` for a game master's.
#: A ``free`` task's order (``text``) and place (``target``) are the side's: its ``title``, made of the text, leaves with
#: them in the advanced view only (``_public_missions``).
PUBLIC_MISSION_KEYS = ("id", "title", "description", "kind", "zone", "reward", "by", "ends")
#: A pilot's figures in the ranking (``playerStats``, by player name): his credits, then what he destroyed, lost and
#: delivered. Numbers only.
PUBLIC_STAT_KEYS = ("Points", "Air", "Helo", "SAM", "Ground Units", "Infantry", "Structure", "Deaths",
                    "Warehouse delivery")
#: A pilot on the ground that the CSAR waits for: VMCT lists the players' side's only.
PUBLIC_EJECTED_KEYS = ("playerName", "latitude", "longitude", "altitude", "elevation", "lostCredits")
#: The sides a campaign's players may fly, and the one assumed when the block does not say (older writers).
PLAYER_SIDES = ("blue", "red")
DEFAULT_PLAYER_SIDE = "blue"


def player_side_of(block: dict[str, Any]) -> str:
    """The players' side, the only one whose stock and supply leave in the public and advanced views.

    Read from the block's ``player_side`` key; absent or any value other than ``blue``/``red`` reads as blue.
    """
    side = block.get("player_side")
    return side if isinstance(side, str) and side in PLAYER_SIDES else DEFAULT_PLAYER_SIDE


def _weather_of(weather: Any, keys: tuple[str, ...]) -> dict[str, Any] | None:
    """A weather record with ``keys`` alone, and its ``clouds`` with ``PUBLIC_CLOUDS_KEYS``; None when it is no record.
    A key the mission adds later stays in the bot until it is listed."""
    if not isinstance(weather, dict):
        return None
    out = {k: weather[k] for k in keys if k in weather}
    clouds = weather.get("clouds")
    if isinstance(clouds, dict):
        out["clouds"] = {k: clouds[k] for k in PUBLIC_CLOUDS_KEYS if k in clouds}
    return out


def _airfields_weather(airfields: Any) -> list[dict[str, Any]] | None:
    """Each airfield's weather of the live feed (VMCT FEAT-SITAC-LIVE-WEATHER), ``{id, weather}``, whatever the
    airfield's side: the weather is no secret.  None when the mission did not send it."""
    if not isinstance(airfields, list):
        return None
    return [{"id": a["id"], "weather": _weather_of(a.get("weather"), PUBLIC_WEATHER_KEYS)}
            for a in airfields if isinstance(a, dict) and "id" in a and isinstance(a.get("weather"), dict)]


def _public_zone(zone: dict[str, Any], own: str) -> dict[str, Any]:
    out = {k: zone[k] for k in PUBLIC_ZONE_KEYS if k in zone}
    assaults = zone.get("assaults")
    mine = [a for a in assaults if isinstance(a, dict) and a.get("side") == own] if isinstance(assaults, list) else []
    if mine:
        out["assaults"] = _pick_all(mine, PUBLIC_ASSAULT_KEYS)
    capture = zone.get("capture")
    if isinstance(capture, dict) and "side" in capture:
        out["capture"] = {"side": capture["side"]}
    weather = _weather_of(zone.get("weather"), PUBLIC_WEATHER_KEYS)
    if weather is not None:
        out["weather"] = weather
    return out


def _public_bullseye(value: Any) -> Any:
    """Bullseye is map geometry: nested tables and numbers/strings are kept, nothing else."""
    if isinstance(value, dict):
        return {k: _public_bullseye(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_public_bullseye(v) for v in value]
    return value if isinstance(value, (str, int, float)) and not isinstance(value, bool) else None


def _pick_all(items: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    return [{k: i[k] for k in keys if k in i} for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _public_missions(missions: Any) -> list[dict[str, Any]]:
    """The tasks of the players' board; one with an order of the game master's (``free``, or any with a ``text``) is
    listed without its title, which says that order."""
    out = []
    for mission in missions if isinstance(missions, list) else []:
        if isinstance(mission, dict):
            hidden = mission.get("kind") == "free" or "text" in mission
            out.append({k: mission[k] for k in PUBLIC_MISSION_KEYS if k in mission and not (hidden and k == "title")})
    return out


def _public_stats(stats: Any) -> dict[str, dict[str, Any]]:
    """The ranking: each player's known figures."""
    if not isinstance(stats, dict):
        return {}
    return {name: {k: figures[k] for k in PUBLIC_STAT_KEYS if _is_number(figures.get(k))}
            for name, figures in stats.items() if isinstance(figures, dict)}


def public_view(block: dict[str, Any]) -> dict[str, Any]:
    """The part of a ``sitac`` block that a visitor may see: the old SITAC, and only the players' side stock.

    This is a whitelist: a key that is not listed here never leaves, so a field added to the block
    later stays private until it is added on purpose.  ``units`` and ``supply`` are not listed.
    A task's order and target are dropped (``_public_missions``): the advanced view adds them.
    ``player_side`` always leaves, as the side the view was cut for (blue when the block does not say).
    """
    own = player_side_of(block)
    out: dict[str, Any] = {k: block[k] for k in PUBLIC_TOP_KEYS if k in block}
    out["player_side"] = own
    if "zones" in out:
        out["zones"] = [_public_zone(z, own) for z in out["zones"] if isinstance(z, dict)] \
            if isinstance(out["zones"], list) else []
    # the mission's weather at sea level, clouds base above SEA LEVEL (an airfield's are above the ground): the
    # website's weather panel
    weather = _weather_of(block.get("weather"), PUBLIC_MISSION_WEATHER_KEYS)
    if weather is not None:
        out["weather"] = weather
    if "territory" in out:
        out["territory"] = _pick_all(out["territory"], PUBLIC_TERRITORY_KEYS)
    if "convoys" in out:
        out["convoys"] = _pick_all(out["convoys"], PUBLIC_CONVOY_KEYS)
    if "players" in out:
        out["players"] = _pick_all(out["players"], PUBLIC_PLAYER_KEYS)
    if "support" in out:
        out["support"] = _pick_all(out["support"], PUBLIC_SUPPORT_KEYS)
    if "missions" in out:
        out["missions"] = _public_missions(out["missions"])
    if "playerStats" in out:
        out["playerStats"] = _public_stats(out["playerStats"])
    if "ejectedPilots" in out:
        out["ejectedPilots"] = _pick_all(out["ejectedPilots"], PUBLIC_EJECTED_KEYS)
    if "bullseye" in out:
        out["bullseye"] = _public_bullseye(out["bullseye"])
    if "sides" in out:
        sides = out["sides"] if isinstance(out["sides"], dict) else {}
        mine = sides.get(own)
        out["sides"] = {own: {k: mine[k] for k in PUBLIC_SIDE_KEYS if k in mine}} if isinstance(mine, dict) else {}
    return out


#: The keys the advanced view lets through, per unit and per part of a side's supply (whitelists, as in public).
#: ``detected`` decides what leaves (``_known``) and leaves too: it reveals nothing, an enemy entry that leaves is
#: ``detected = true``, and the website's profiles show an enemy unit only with it (FEAT-CAMPAIGN-SITAC-CONTROLLER).
#: ``altitude`` and ``pressure_altitude`` (m) belong to the enemy aircraft (``kind = "aircraft"``); ``heading`` (degrees true) and ``speed`` (ground
#: speed, m/s) to every unit, aircraft and ground (FEAT-CAMPAIGN-SITAC-CONTROLLER 06 and 07); ``threat`` (m) to an air
#: defence unit, its engagement range (FEAT-CAMPAIGN-SITAC-CONTROLLER 12); ``elevation`` (m) to a ground unit, the
#: terrain at its place (FEAT-CAMPAIGN-SITAC-ELEVATION 01); ``contact`` to an enemy ground unit the side detected
#: (``_as_last_seen``, VMCT FEAT-SITAC-GROUND-CONTACTS).
ADVANCED_UNIT_KEYS = ("side", "kind", "type", "role", "group", "lat", "lon", "mgrs", "zone", "route",
                      "altitude", "pressure_altitude", "heading", "speed", "threat", "elevation", "detected",
                      "contact")
#: What the advanced view adds to a zone and to a convoy (FEAT-CAMPAIGN-SITAC-ENEMY-VISIBILITY): the intelligence the
#: players' side has on an enemy zone (``intel``: ``level`` « informed » or « detected », ``seconds`` left), the
#: composition of a zone it knows (its own, or an enemy one under intelligence), and a convoy it knows of with its axis.
#: VMCT writes them only where the players' side knows; the public view drops them all.
ADVANCED_INTEL_KEYS = ("level", "seconds")
ADVANCED_COMPOSITION_KEYS = ("type", "count")
ADVANCED_CONVOY_KEYS = ("informed", "route")
#: What the advanced view adds to a task of the players' board: a game master's ``free`` one's order and place
#: (``[lat, lon]``), which the players' side reads on its F10 map.
ADVANCED_MISSION_KEYS = ("text", "target")
ADVANCED_SUPPLY_KEYS = ("stock", "per_hour", "air_stock", "air_per_hour")
ADVANCED_FACTORY_KEYS = ("zone", "standing", "total")
ADVANCED_SUPPLY_ROUTE_KEYS = ("zone", "source", "kind", "delay", "cut_off")
ADVANCED_DELIVERY_KEYS = ("zone", "source", "how", "phase", "eta", "cost", "route")
#: The keys the advanced view lets through per destroyed unit (``losses``, FEAT-CAMPAIGN-SITAC-LOSSES): a unit's, plus
#: ``at`` (the simulation time of the loss), ``time`` (its real time, seconds since 1970 UTC, for the site's timeline) and
#: ``by`` (a player's name, or ``ai``), and ``elevation`` (m), the terrain at the wreck (FEAT-CAMPAIGN-SITAC-ELEVATION 01).
#: ``detected`` decides, and leaves, as for units.
ADVANCED_LOSS_KEYS = ("side", "kind", "type", "role", "group", "lat", "lon", "mgrs", "zone", "at", "time", "by",
                      "elevation", "detected")
#: The players' shop, as the website's campaign panel offers it (VMCT FEAT-CAMPAIGN-SITAC-GAME-MASTER 06): each item
#: with its title, price and the targets it applies to now, the zone upgrades with the zones that take them, the
#: assault orders and their price. A pilot buys from it in game: no secret, but nothing for a visitor to do with.
ADVANCED_SHOP_ITEM_KEYS = ("id", "title", "price")
ADVANCED_SHOP_TARGET_KEYS = ("name", "title")
ADVANCED_SHOP_ORDER_KEYS = ("from", "to")


def _path(value: Any) -> list[Any]:
    """A ``route`` as ``[lat, lon]`` pairs; anything else in it is dropped."""
    return [p for p in value if _is_point(p)] if isinstance(value, list) else []


def _pick_with_path(items: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    out = _pick_all(items, keys)
    for item in out:
        if "route" in item:
            item["route"] = _path(item["route"])
    return out


def _advanced_missions(missions: Any) -> list[dict[str, Any]]:
    """The players' tasks with their order and their target; a target that is no point is dropped."""
    out = _pick_all(missions, PUBLIC_MISSION_KEYS + ADVANCED_MISSION_KEYS)
    for mission in out:
        if "target" in mission and not _is_point(mission["target"]):
            del mission["target"]
    return out


def detected_by(entry: dict[str, Any], own: str) -> bool:
    """Whether ``own``'s radars see an entry: its ``detected`` tag, a boolean in a campaign (the players' side's),
    ``{blue, red}`` in any other mission (VMCT FEAT-SITAC-LIVE-ANY-MISSION: both sides are played). No tag reads as
    not detected (the safe reading)."""
    detected = entry.get("detected")
    if isinstance(detected, dict):
        detected = detected.get(own)
    return detected is True


def with_detected_for(entries: Any, own: str) -> Any:
    """The entries with a ``detected`` of ``{blue, red}`` turned into ``own``'s boolean (``detected_by``); the others
    as they are."""
    if not isinstance(entries, list):
        return entries
    return [{**u, "detected": detected_by(u, own)} if isinstance(u, dict) and isinstance(u.get("detected"), dict)
            else u for u in entries]


def _known(entries: Any, own: str) -> list[dict[str, Any]]:
    """The entries an advanced pilot knows: the players' side ones, and the others that are detected
    (``detected_by``)."""
    return [u for u in entries if isinstance(u, dict) and (u.get("side") == own or detected_by(u, own))] \
        if isinstance(entries, list) else []


#: What says where a unit is and goes: a contact no longer seen has the contact's, never the unit's own.
PLACE_KEYS = ("lat", "lon", "mgrs", "elevation", "heading", "speed")


def _as_last_seen(units: list[dict[str, Any]], own: str) -> list[dict[str, Any]]:
    """The units ``own`` knows (``_known``), each enemy one where ``own`` last saw it (VMCT FEAT-SITAC-GROUND-CONTACTS).

    The mission gives an enemy ground unit its ``contacts``, by the side that detected it: ``age`` and ``left``, the
    whole seconds since it was seen and before it leaves the map, and, once it is lost from sight, the ``lat``, ``lon``,
    ``mgrs``, ``elevation`` and ``heading`` it had then.  ``own``'s leaves as ``contact`` (``age`` and ``left``) and its
    place replaces the unit's; the true place, heading and speed stay in the bot, and so does the other side's contact.
    A lost contact without a place is left out rather than shown where the unit is.  A unit without ``contacts`` (its
    own side's, one only a radar sees, one of an older mission) is as it was sent."""
    out = []
    for unit in units:
        contacts = unit.get("contacts")
        contact = contacts.get(own) if isinstance(contacts, dict) and unit.get("side") != own else None
        if isinstance(contact, dict):
            placed = all(isinstance(contact.get(k), (int, float)) for k in ("lat", "lon"))
            if not placed and contact.get("age") != 0:
                continue
            if placed:
                unit = {k: v for k, v in unit.items() if k not in PLACE_KEYS}
                unit.update({k: contact[k] for k in PLACE_KEYS if k in contact})
            unit = {**unit, "contact": {k: contact[k] for k in ("age", "left") if k in contact}}
        else:
            # never the mission's word for something else: only this function writes ``contact``
            unit = {k: v for k, v in unit.items() if k != "contact"}
        out.append(unit)
    return out


#: Made anew at each start of the bot: the neutral names cannot be worked out from the mission's file.
_MASK_KEY = secrets.token_bytes(16)


def _mask(name: str) -> str:
    """A neutral name in place of an enemy one: the same for the same name while the bot runs, and it says nothing."""
    return "enemy-" + hashlib.blake2b(name.encode("utf-8"), key=_MASK_KEY, digest_size=6).hexdigest()


def _without_enemy_names(entries: list[dict[str, Any]], own: str, side_key: str = "side") -> list[dict[str, Any]]:
    """The entries with the names the mission maker gave the enemy taken away (VMCT FEAT-SITAC-LIVE-FEEDBACK): « SA-6
    nord » tells what no radar sees.  An enemy ``group`` becomes ``group_id`` and an enemy unit's ``name`` is replaced,
    both by a neutral name (``_mask``): the website still knows a contact from a read to the next, and a battery's
    units from another's."""
    out = []
    for entry in entries:
        if entry.get(side_key) != own:
            entry = dict(entry)
            group = entry.pop("group", None)
            if isinstance(group, str) and group:
                entry["group_id"] = _mask(group)
            if isinstance(entry.get("name"), str) and entry["name"]:
                entry["name"] = _mask(entry["name"])
            else:
                entry.pop("name", None)
        out.append(entry)
    return out


def _advanced_units(units: Any, own: str) -> list[dict[str, Any]]:
    """The units an advanced pilot knows (``_known``), each where his side last saw it (``_as_last_seen``), whitelisted,
    the enemy's without their names."""
    return _without_enemy_names(_pick_with_path(_as_last_seen(_known(units, own), own), ADVANCED_UNIT_KEYS), own)


def _advanced_zones(zones: list[dict[str, Any]], source: Any) -> None:
    """Add to the public zones the ``intel`` and ``composition`` of the block's zone of the same name, whitelisted."""
    by_name = {z.get("name"): z for z in source if isinstance(z, dict)} if isinstance(source, list) else {}
    for zone in zones:
        origin = by_name.get(zone.get("name"), {})
        intel = origin.get("intel")
        if isinstance(intel, dict):
            zone["intel"] = {k: intel[k] for k in ADVANCED_INTEL_KEYS if k in intel}
        if isinstance(origin.get("composition"), list):
            zone["composition"] = _pick_all(origin["composition"], ADVANCED_COMPOSITION_KEYS)


def _advanced_supply(side: dict[str, Any]) -> dict[str, Any]:
    """One side's supply as the advanced view shows it: listed keys only, at every level."""
    out: dict[str, Any] = {k: side[k] for k in ADVANCED_SUPPLY_KEYS if k in side}
    for key, keys in (("factories", ADVANCED_FACTORY_KEYS), ("routes", ADVANCED_SUPPLY_ROUTE_KEYS),
                      ("deliveries", ADVANCED_DELIVERY_KEYS)):
        if key in side:
            out[key] = _pick_with_path(side[key], keys)
    return out


def _advanced_shop(shop: dict[str, Any]) -> dict[str, Any]:
    """The players' shop, listed keys only."""
    items = []
    for item in shop.get("items") or []:
        if isinstance(item, dict):
            entry = {k: item[k] for k in ADVANCED_SHOP_ITEM_KEYS if k in item}
            if "targets" in item:
                entry["targets"] = _pick_all(item["targets"], ADVANCED_SHOP_TARGET_KEYS)
            items.append(entry)
    out: dict[str, Any] = {
        "items": items,
        "upgrades": _pick_all(shop.get("upgrades"), ADVANCED_SHOP_ITEM_KEYS),
        "upgrade_zones": _pick_all(shop.get("upgrade_zones"), ADVANCED_SHOP_TARGET_KEYS),
    }
    assaults = shop.get("assaults")
    if isinstance(assaults, dict):
        out["assaults"] = {"orders": _pick_all(assaults.get("orders"), ADVANCED_SHOP_ORDER_KEYS)}
        if "price" in assaults:
            out["assaults"]["price"] = assaults["price"]
    return out


def advanced_view(block: dict[str, Any]) -> dict[str, Any]:
    """The public view, plus the detected units and losses, the players' side part of the supply (both optional), the
    intelligence on zones and convoys, and the order and target of the players' tasks.

    A whitelist like the public view: a key VMCT adds later to a unit or to the supply stays out until listed.
    """
    own = player_side_of(block)
    out = public_view(block)
    if "zones" in out:
        _advanced_zones(out["zones"], block.get("zones"))
    if "convoys" in out:
        out["convoys"] = _pick_with_path(block["convoys"], PUBLIC_CONVOY_KEYS + ADVANCED_CONVOY_KEYS)
    if "missions" in out:
        out["missions"] = _advanced_missions(block["missions"])
    if "units" in block:
        out["units"] = _advanced_units(block["units"], own)
    if "losses" in block:
        out["losses"] = _without_enemy_names(_pick_all(_known(block["losses"], own), ADVANCED_LOSS_KEYS), own)
    supply = block.get("supply")
    if isinstance(supply, dict) and isinstance(supply.get(own), dict):
        out["supply"] = {own: _advanced_supply(supply[own])}
    if isinstance(block.get("shop"), dict):
        out["shop"] = _advanced_shop(block["shop"])
    return out


#: What the advanced live table lets through (FEAT-CAMPAIGN-SITAC-CONTROLLER 02): a player's keys of the public view
#: plus the unit's ``name``, ``heading`` and ``speed``; an aircraft's and a ground unit's keys of the advanced view
#: plus ``name``.
LIVE_PLAYER_KEYS = PUBLIC_PLAYER_KEYS + ("name", "heading", "speed")
LIVE_UNIT_KEYS = ADVANCED_UNIT_KEYS + ("name",)
#: What a players' side pilot adds in the advanced live table (FEAT-CAMPAIGN-SITAC-CONTROLLER 13), what LotATC calls
#: datalink data: ``fuel`` (a fraction of a full internal tank) and ``weapons`` (``{name, count, kind}`` each). Never
#: for an enemy pilot: VMCT does not send them, and the cut drops them anyway.  And ``iff``, his transponder from SRS
#: (FEAT-CAMPAIGN-SITAC-CONTROLLER 17, ``transponders.join``): the controller sees our pilots' codes only.
LIVE_OWN_PLAYER_KEYS = LIVE_PLAYER_KEYS + ("fuel", "weapons", "iff")
LIVE_WEAPON_KEYS = ("name", "count", "kind")
#: What the advanced live table gives of a weapon in flight its side fired (VMCT FEAT-CAMPAIGN-SITAC-WEAPONS 04).
LIVE_SHOT_KEYS = ("id", "type", "name", "category", "shooter", "shooterType", "side", "count", "latitude", "longitude",
                  "altitude", "heading", "speed")


def _live_players(players: Any, own: str) -> list[dict[str, Any]]:
    """The live players as the advanced live table shows them: both sides with ``LIVE_PLAYER_KEYS``, the players' side
    (``own``) with its fuel and weapons too (``LIVE_OWN_PLAYER_KEYS``)."""
    out: list[dict[str, Any]] = []
    for player in players if isinstance(players, list) else []:
        if not isinstance(player, dict):
            continue
        if player.get("coalition") == own:
            item = {k: player[k] for k in LIVE_OWN_PLAYER_KEYS if k in player}
            if "weapons" in item:
                item["weapons"] = _pick_all(item["weapons"], LIVE_WEAPON_KEYS)
            if isinstance(item.get("iff"), dict):
                item["iff"] = {k: item["iff"][k] for k in transponders.IFF_KEYS if k in item["iff"]}
            else:
                item.pop("iff", None)
        else:
            item = {k: player[k] for k in LIVE_PLAYER_KEYS if k in player}
        out.append(item)
    return _without_enemy_names(out, own, "coalition")


def _live_units(units: Any, own: str) -> list[dict[str, Any]]:
    """The live units an advanced pilot knows, each where his side last saw it (``_as_last_seen``), whitelisted, the
    enemy's without their names."""
    return _without_enemy_names(_pick_with_path(_as_last_seen(_known(units, own), own), LIVE_UNIT_KEYS), own)


def _own_airfields(airfields: Any, own: str) -> list[dict[str, Any]] | None:
    """The airfields ``own`` holds (VMCT FEAT-SITAC-ATC-OWN-SIDE: a controller works his side's fields); None when the
    mission did not send them."""
    if not isinstance(airfields, list):
        return None
    return [{k: a[k] for k in ("id", "name", "side") if k in a} for a in airfields if a.get("side") == own]


def _own_shots(weapons: Any, own: str) -> list[dict[str, Any]]:
    """The weapons in flight ``own`` fired, whitelisted (VMCT FEAT-CAMPAIGN-SITAC-WEAPONS 04).  An enemy one, even
    aimed at the reader, and one without a side stay in the bot: they would give away what he cannot see."""
    return _pick_all([w for w in weapons if isinstance(w, dict) and w.get("side") == own], LIVE_SHOT_KEYS) \
        if isinstance(weapons, list) else []


def live_view_of(tables: dict[str, Any], view: str, own: str) -> dict[str, Any]:
    """The live tables (``LiveFeed.view``) as a view shows them: ``full`` whole; ``advanced`` (the controller's) keeps
    the players of both sides, as the public and advanced views of the save do (the players' side ones with their fuel
    and weapons, ``_live_players``), and the aircraft and ground units an
    advanced pilot knows (``_known``, ``own`` the players' side), whitelisted, the enemy's names taken away
    (``_without_enemy_names``), and the airfields ``own`` holds, and the weapons in flight ``own`` fired
    (``_own_shots``), and ``own``'s bullseye alone (VMCT FEAT-SITAC-LIVE-GAPS).  In both, a ``detected`` of ``{blue, red}`` is ``own``'s,
    and the weather, the mission's and every airfield's whatever its side, keeps its listed keys alone (VMCT
    FEAT-SITAC-LIVE-WEATHER).  Any other view is refused upstream, never served."""
    tables = {**tables, "aircraft": with_detected_for(tables.get("aircraft"), own),
              "units": with_detected_for(tables.get("units"), own),
              "weather": _weather_of(tables.get("weather"), PUBLIC_MISSION_WEATHER_KEYS),
              "airfields_weather": _airfields_weather(tables.get("airfields_weather"))}
    if view == "full":
        return tables
    bullseye = tables.pop("bullseye", None)
    if isinstance(bullseye, dict) and own in bullseye:
        tables["bullseye"] = {own: bullseye[own]}
    return {**tables,
            "players": _live_players(tables.get("players"), own),
            "aircraft": _live_units(tables.get("aircraft"), own),
            "units": _live_units(tables.get("units"), own),
            "airfields": _own_airfields(tables.get("airfields"), own),
            "weapons": _own_shots(tables.get("weapons"), own)}


def view_of(block: dict[str, Any], view: str) -> dict[str, Any]:
    """The block as a view shows it; an unknown view is the public one (never more)."""
    if view == "full":
        return block
    if view == "advanced":
        return advanced_view(block)
    return public_view(block)


# ------------------------------------------------------------------------------- the cache


@dataclass
class StateRead:
    block: dict[str, Any]
    mtime: float
    #: True when the block is the last good parse, served because the file could not be read now
    from_cache_only: bool = False
    #: the text of the file the block was read from (None from the cache only): the save history copies it
    text: str | None = None
    #: the ``seq`` of the slot read (None for a legacy file)
    seq: int | None = None


@dataclass
class _Slot:
    """What one save file held at ``(mtime_ns, size)``: its kind, and its block when it is whole and parses."""
    mtime_ns: int
    size: int
    mtime: float
    kind: str
    seq: int | None
    block: dict[str, Any] | None = None
    error: CampaignError | None = None
    #: the file's text when it is whole (``complete`` or ``legacy``), for the save history
    text: str | None = None


@dataclass
class _Whole:
    """The last whole block served for a campaign, with the time of its file."""
    block: dict[str, Any]
    mtime: float


@dataclass
class StateReader:
    """Reads a campaign's save from its two slots, re-reading a file only when its ``(mtime_ns, size)`` changed.

    The newest ``complete`` slot is served; with none, a ``legacy`` file (``persistent.state``, then its
    temporary); with none either, the last whole block kept in memory.  A slot cut short is never parsed nor
    served.  One lock per campaign: ten simultaneous requests read once.  Only converted ``sitac`` blocks are kept.
    """
    _slots: dict[Path, _Slot] = field(default_factory=dict)
    _whole: dict[Path, _Whole] = field(default_factory=dict)
    _locks: dict[Path, asyncio.Lock] = field(default_factory=dict)

    async def read(self, state_path: Path) -> StateRead:
        lock = self._locks.setdefault(state_path, asyncio.Lock())
        async with lock:
            return await self._read(state_path)

    def forget(self, state_path: Path) -> None:
        """Drop everything kept for a campaign: its files were rewritten behind the cache's back (a restore)."""
        for path in state_files(state_path):
            self._slots.pop(path, None)
        self._whole.pop(state_path, None)

    async def _slot(self, path: Path) -> _Slot | None:
        """The file as it stands, from the cache when it did not move; None when it does not exist."""
        try:
            stat = path.stat()
        except OSError:
            self._slots.pop(path, None)
            return None
        cached = self._slots.get(path)
        if cached is not None and (cached.mtime_ns, cached.size) == (stat.st_mtime_ns, stat.st_size):
            return cached
        try:
            slot = await asyncio.to_thread(self._load, path, stat.st_mtime_ns, stat.st_size, stat.st_mtime)
        except OSError:
            return _Slot(stat.st_mtime_ns, stat.st_size, stat.st_mtime, "cut", None)  # there, but unreadable now
        self._slots[path] = slot
        return slot

    @staticmethod
    def _load(path: Path, mtime_ns: int, size: int, mtime: float) -> _Slot:
        # the stat is taken before the read: a file that grows meanwhile has a new stat at the next read
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            # cut in the middle of a multi-byte character (a player's name): a file cut short, never served
            return _Slot(mtime_ns, size, mtime, "cut", None)
        kind, seq = slot_kind(text)
        slot = _Slot(mtime_ns, size, mtime, kind, seq)
        if kind != "cut":
            slot.text = text
            try:
                slot.block = parse_state(text)
            except CampaignError as error:
                slot.error = error
        return slot

    async def _read(self, state_path: Path) -> StateRead:
        first, second, temporary = state_files(state_path)
        slots = [(path, await self._slot(path)) for path in (first, second)]
        present = [(path, slot) for path, slot in slots if slot is not None]
        candidates = sorted(((p, s) for p, s in present if s.kind == "complete"), key=lambda ps: ps[1].seq or 0,
                            reverse=True)
        if not candidates:
            # the writer's reload order: a whole legacy persistent.state, then a whole legacy .tmp whatever
            # persistent.state holds (a cut slot included)
            first_slot = slots[0][1]
            if first_slot is not None and first_slot.kind == "legacy":
                candidates.append((first, first_slot))
            temporary_slot = await self._slot(temporary)
            if temporary_slot is not None:
                present.append((temporary, temporary_slot))
                if temporary_slot.kind == "legacy":
                    candidates.append((temporary, temporary_slot))
        no_block = False
        for _, slot in candidates:
            if slot.block is not None:
                self._whole[state_path] = _Whole(slot.block, slot.mtime)
                return StateRead(slot.block, slot.mtime, text=slot.text, seq=slot.seq)
            if slot.error is not None and slot.error.reason == "no_sitac_block":
                no_block = True
        whole = self._whole.get(state_path)
        if whole is not None:
            return StateRead(whole.block, whole.mtime, from_cache_only=True)
        if no_block:
            raise CampaignError(404, "no_sitac_block", "the campaign state carries no sitac block")
        if present:
            raise CampaignError(503, "state_unreadable", "the campaign state cannot be read")
        raise CampaignError(503, "state_missing", "the campaign state file is missing")


# ----------------------------------------------------------------------------- the envelope


def build_envelope(campaign: Campaign, server_name: str, server_status: str, read: StateRead, *,
                   view: str, stale_seconds: int, now: float | None = None) -> dict[str, Any]:
    """The answer of ``/campaign/sitac`` around a block."""
    now = time.time() if now is None else now
    age = max(0, int(now - read.mtime))
    running = server_status in ("Running", "Paused")
    block = read.block
    theatre = block.get("theatre") if isinstance(block.get("theatre"), str) else None
    name = block.get("campaign") if isinstance(block.get("campaign"), str) else campaign.folder
    return {
        "key": campaign.key,
        "server_name": server_name,
        "campaign": name,
        "theatre": theatre,
        "kind": "veaf",
        "view": view,
        "updated_at": iso_utc(read.mtime),
        "age_seconds": age,
        "stale": read.from_cache_only or not running or age > stale_seconds,
        "server_status": server_status,
        "sitac": view_of(block, view),
    }


def iso_utc(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat().replace("+00:00", "Z")
