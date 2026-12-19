"""The live feed of a running campaign, in memory: what the mission sends while a lease is open (asked for by a
game master or a controller).

The mission (VEAF scripts, ``veafLive``: any VMCT mission, a campaign or not, VMCT FEAT-SITAC-LIVE-ANY-MISSION)
sends nothing until the bot opens a lease (``campaignRealtimeLease``, forwarded to ``veafLive.lease(seconds)``).  While the lease runs it sends, through
``dcsbot.sendBotTable``:

- ``campaignLivePlayers``: ``{time, started, players, aircraft, weapons}`` (``time`` is the mission time,
  ``timer.getTime()``), the players' aircraft, the AI aircraft in
  flight (the enemy's in a campaign, both sides' in any other mission) and the missiles, bombs and rocket salvos in flight (VMCT FEAT-CAMPAIGN-SITAC-WEAPONS), every second by
  default;
- ``campaignLiveUnits``: ``{time, pass, first, count, total, last, units}``, the ground units, a batch at a time; a
  pass is complete when its ``last`` batch arrives, and only complete passes are served;
- ``campaignLiveAirfields``: ``{time, airfields, bullseye}``, ``{id, name, side}`` per airfield, when a lease opens or is
  renewed and when one changes sides (VMCT FEAT-SITAC-LIVE-FEEDBACK), with each side's bullseye outside a campaign
  (VMCT FEAT-SITAC-LIVE-GAPS);
- ``campaignLiveWeather``: ``{time, weather, airfields}``, the mission's weather and ``{id, weather}`` per airfield,
  outside a campaign, read once per mission and sent when the lease asks for it (VMCT FEAT-SITAC-LIVE-WEATHER);
- ``campaignRefresh``: ``{time, captures}``, at each capture, once the save that holds it is written.

Nothing is written to disk: a bot restart forgets the feed, and the next lease starts it again.  The run's start of a
mission that cannot read the clock (``started`` nil) is then reckoned from the first players' table: the real time less
its mission time.  It may differ from the load time served before the restart: the mission time stops while the server
is paused, and the load is not exactly mission time 0.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable

DEFAULT_LEASE_SECONDS = 60
MAX_LEASE_SECONDS = 300


@dataclass
class _Feed:
    """One instance's feed."""
    lease_until: float | None = None
    lease_seconds: float = DEFAULT_LEASE_SECONDS
    players: list[Any] = field(default_factory=list)
    players_at: float | None = None
    #: the AI aircraft in flight, sent with the players (``aircraft`` of ``campaignLivePlayers``): a campaign's enemy
    #: ones, or both sides' outside a campaign
    aircraft: list[Any] = field(default_factory=list)
    #: the missiles, bombs and rocket salvos in flight, sent with the players (``weapons`` of ``campaignLivePlayers``):
    #: all for the game master, ``reader.live_view_of`` keeps a side's own for its controllers and pilots
    weapons: list[Any] = field(default_factory=list)
    units: list[Any] = field(default_factory=list)
    units_at: float | None = None
    units_pass: int | None = None
    #: the pass being received: its number and the units of its batches so far
    pending_pass: int | None = None
    pending_units: list[Any] = field(default_factory=list)
    refresh_seq: int = 0
    refresh_at: float | None = None
    captures: list[Any] = field(default_factory=list)
    #: the real time the mission run started, as the mission says (``started`` of ``campaignLivePlayers``)
    started: int | None = None
    #: the real time the bot saw the mission load: the run's start when the mission cannot read the clock (``os``
    #: sanitized)
    loaded_at: int | None = None
    #: the run's start reckoned from the first ``campaignLivePlayers`` when the bot never saw the mission load (it
    #: restarted while the mission ran): the real time then less the mission time the table carries (``time``,
    #: ``timer.getTime()``).  Reckoned once and kept for the run: the website keys its contact cards on it
    reckoned_start: int | None = None
    #: whether the mission sent a feed since it loaded: a mission without VMCT's ``veafLive`` never does
    received: bool = False
    #: the airfields and their sides (``campaignLiveAirfields``), None until the mission sends them: an older VMCT never
    #: does, and the website then draws them with no side
    airfields: list[Any] | None = None
    #: each side's bullseye outside a campaign (``bullseye`` of ``campaignLiveAirfields``), by side; empty when the mission
    #: sends none: a campaign (its save has it) or an older VMCT
    bullseye: dict[str, dict[str, float]] = field(default_factory=dict)
    #: the players' side, when the mission says one (a campaign's, ``side`` of ``campaignLivePlayers``); None when
    #: both sides play
    side: str | None = None
    #: the mission's weather at sea level (``weather`` of ``campaignLiveWeather``), None until the mission sends it:
    #: a campaign (its save has it) or an older VMCT never does
    weather: dict[str, Any] | None = None
    #: each airfield's weather, ``{id, weather}`` (``airfields`` of ``campaignLiveWeather``), None until the mission
    #: sends it
    airfields_weather: list[Any] | None = None


def lease_seconds(value: Any) -> int:
    """The lease asked for, as whole seconds between 1 and ``MAX_LEASE_SECONDS``; ``DEFAULT_LEASE_SECONDS`` when
    the value is not a number."""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LEASE_SECONDS
    return max(1, min(seconds, MAX_LEASE_SECONDS))


def read_bullseye(value: Any) -> dict[str, dict[str, float]]:
    """Each side's bullseye, ``{latitude, longitude}`` by side, from the mission's table; a side whose place is no pair of
    numbers is left out."""
    out: dict[str, dict[str, float]] = {}
    for side in ("blue", "red"):
        place = value.get(side) if isinstance(value, dict) else None
        pair = [place.get("latitude"), place.get("longitude")] if isinstance(place, dict) else []
        if pair and all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in pair):
            out[side] = {"latitude": pair[0], "longitude": pair[1]}
    return out


class LiveFeed:
    """The last live tables of each instance, and its lease.  ``clock`` is ``time.monotonic`` and ``wall`` is
    ``time.time`` but in tests."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time):
        self._clock = clock
        self._wall = wall
        self._feeds: dict[str, _Feed] = {}

    def _feed(self, instance: str) -> _Feed:
        return self._feeds.setdefault(instance, _Feed())

    def _leased(self, feed: _Feed, now: float) -> bool:
        return feed.lease_until is not None and now < feed.lease_until

    def open_lease(self, instance: str, seconds: int) -> None:
        """Open or renew the lease of an instance for ``seconds``."""
        feed = self._feed(instance)
        feed.lease_until = self._clock() + seconds
        feed.lease_seconds = seconds

    def on_mission_load(self, instance: str) -> None:
        """A mission loaded on the instance's server: the last one's tables and lease are forgotten, and the load time
        stands for the run's start until the mission says otherwise."""
        self._feeds[instance] = _Feed(loaded_at=int(self._wall()))

    def on_players(self, instance: str, data: dict[str, Any]) -> None:
        """A ``campaignLivePlayers`` table arrived."""
        players = data.get("players")
        feed = self._feed(instance)
        feed.received = True
        started = data.get("started")
        if isinstance(started, (int, float)) and not isinstance(started, bool):
            # whole seconds: the website keys its contact cards on it, an integer there
            feed.started = int(started)
        elif feed.loaded_at is None and feed.reckoned_start is None:
            feed.reckoned_start = self._reckon_start(data.get("time"))
        side = data.get("side")
        feed.side = side if side in ("blue", "red") else None
        feed.players = players if isinstance(players, list) else []
        aircraft = data.get("aircraft")
        feed.aircraft = aircraft if isinstance(aircraft, list) else []
        weapons = data.get("weapons")
        feed.weapons = weapons if isinstance(weapons, list) else []
        feed.players_at = self._clock()

    def _reckon_start(self, mission_time: Any) -> int | None:
        """The real time the run started, from the mission time a table carries (seconds since the run started), in
        whole seconds; None when the table carries no usable time."""
        if not isinstance(mission_time, (int, float)) or isinstance(mission_time, bool):
            return None
        if not math.isfinite(mission_time) or mission_time < 0:
            return None
        return int(round(self._wall() - mission_time))

    def on_airfields(self, instance: str, data: dict[str, Any]) -> None:
        """A ``campaignLiveAirfields`` table arrived: the map's airfields, ``{id, name, side}`` each, and the bullseyes."""
        airfields = data.get("airfields")
        feed = self._feed(instance)
        # an empty Lua table arrives as an object
        feed.airfields = [a for a in airfields if isinstance(a, dict)] if isinstance(airfields, list) else []
        feed.bullseye = read_bullseye(data.get("bullseye"))

    def on_weather(self, instance: str, data: dict[str, Any]) -> None:
        """A ``campaignLiveWeather`` table arrived: the mission's weather and each airfield's, kept until the mission
        is loaded again (static weather does not change: the mission sends it once)."""
        feed = self._feed(instance)
        weather = data.get("weather")
        airfields = data.get("airfields")
        feed.weather = weather if isinstance(weather, dict) else None
        # an empty Lua table arrives as an object
        feed.airfields_weather = [a for a in airfields if isinstance(a, dict)] if isinstance(airfields, list) else []

    def has_weather(self, instance: str) -> bool:
        """Whether the mission of an instance sent its weather since it loaded: the lease asks for it until it did."""
        feed = self._feeds.get(instance)
        return feed is not None and feed.airfields_weather is not None

    def on_units(self, instance: str, data: dict[str, Any]) -> None:
        """A ``campaignLiveUnits`` batch arrived: added to its pass, and the pass served once its last batch is in.
        A batch of another pass, or the first batch of a pass (a mission started again counts from 1), starts a new
        one."""
        feed = self._feed(instance)
        feed.received = True
        number = data.get("pass")
        units = data.get("units")
        if number != feed.pending_pass or data.get("first") == 1:
            feed.pending_pass, feed.pending_units = number, []
        if isinstance(units, list):
            feed.pending_units.extend(units)
        if data.get("last"):
            feed.units, feed.units_at, feed.units_pass = feed.pending_units, self._clock(), number
            feed.pending_pass, feed.pending_units = None, []

    def on_refresh(self, instance: str, data: dict[str, Any]) -> None:
        """A ``campaignRefresh`` arrived: a save holding a capture was just written."""
        feed = self._feed(instance)
        captures = data.get("captures")
        feed.refresh_seq += 1
        feed.refresh_at = self._clock()
        feed.captures = captures if isinstance(captures, list) else []

    def side(self, instance: str) -> str | None:
        """The players' side the mission says (a campaign's), None when both sides play or nothing arrived."""
        feed = self._feeds.get(instance)
        return feed.side if feed else None

    def view(self, instance: str) -> dict[str, Any]:
        """What the live route serves: the lease left, the last players and the last complete pass of units, each
        with its age; empty lists when no lease runs, or for a table older than the lease.  ``refresh`` counts the
        captures pushed since the mission loaded, so the website reads the sitac again when it moves (a new mission
        counts from 0 again: a client compares with ``!=``, never ``>``).  ``bullseye`` is there only when the mission
        sent one."""
        feed = self._feeds.get(instance) or _Feed()
        now = self._clock()
        leased = self._leased(feed, now)

        def fresh(at: float | None) -> bool:
            return leased and at is not None and now - at <= feed.lease_seconds

        def age(at: float | None) -> float | None:
            return round(now - at, 1) if at is not None else None

        players_fresh, units_fresh = fresh(feed.players_at), fresh(feed.units_at)
        return {
            "lease_seconds_left": round(feed.lease_until - now, 1) if leased and feed.lease_until else 0,
            "players": feed.players if players_fresh else [],
            "aircraft": feed.aircraft if players_fresh else [],
            "weapons": feed.weapons if players_fresh else [],
            "players_age_seconds": age(feed.players_at) if players_fresh else None,
            "units": feed.units if units_fresh else [],
            "units_age_seconds": age(feed.units_at) if units_fresh else None,
            "units_pass": feed.units_pass if units_fresh else None,
            "airfields": feed.airfields if leased else None,
            "weather": feed.weather if leased else None,
            "airfields_weather": feed.airfields_weather if leased else None,
            **({"bullseye": feed.bullseye} if leased and feed.bullseye else {}),
            "refresh": {"seq": feed.refresh_seq, "age_seconds": age(feed.refresh_at), "captures": feed.captures},
            "started": next((s for s in (feed.started, feed.loaded_at, feed.reckoned_start) if s is not None), None),
            "received": feed.received,
        }
