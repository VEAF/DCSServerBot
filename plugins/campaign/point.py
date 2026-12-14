"""DCS's own answer for a point of the map (VMCT FEAT-CAMPAIGN-SITAC-ELEVATION 02): the terrain elevation, the MGRS and
the latitude and longitude DCS gives for a latitude and a longitude, as the F10 map's coordinates window shows them.

The website asks it for a markpoint or a click on an empty point of the map: it has no terrain of its own, and DCS's
terrain differs from the real relief by metres to tens of metres.  The bot asks the hook environment of the server
running the campaign (``dcsbot.campaignPoint``, ``lua/commands.lua``), which calls the very functions of DCS's
``Scripts/UI/coords_info.lua``: ``Terrain.convertLatLonToMeters``, ``Terrain.GetHeight``,
``Terrain.GetMGRScoordinates`` and ``Terrain.convertMetersToLatLon``.  The mission's scripts are not involved: any
campaign mission answers, whatever its VEAF version.
"""
from __future__ import annotations

import math
import re
from typing import Any

#: Points a user may ask in ``actions.RATE_WINDOW_SECONDS``, by default; ``point.per_minute`` in the plugin's config.
#: A markpoint is a click, not a stream.
DEFAULT_PER_MINUTE = 30

#: Seconds the bot waits for the hook environment's answer: it computes, it never waits on the mission.
ANSWER_SECONDS = 5

#: An MGRS as DCS may write it, spaces or not: zone, band, the 100 km square, then an even number of digits.
_MGRS = re.compile(r"^(\d{1,2})([C-HJ-NP-X])([A-HJ-NP-Z]{2})(\d*)$")


class PointRefused(Exception):
    """A point the bot cannot answer: ``status`` and ``reason`` for the route."""

    def __init__(self, status: int, reason: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.reason = reason


def check_lat_lon(lat: float, lon: float) -> None:
    """Refuse a latitude or a longitude that is no number on the globe.

    Raises:
        PointRefused: 422 ``bad_request``.
    """
    if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
        raise PointRefused(422, "bad_request", "lat is within -90 and 90, lon within -180 and 180")


def mgrs_of(raw: Any) -> str | None:
    """DCS's MGRS in the sitac's spelling, ``37S BV 12345 67890``; a text that does not read as an MGRS is passed as
    DCS wrote it, and anything else is None."""
    if not isinstance(raw, str):
        return None
    match = _MGRS.match(re.sub(r"\s+", "", raw).upper())
    if not match or len(match.group(4)) % 2:
        return raw.strip() or None
    zone, band, square, digits = match.groups()
    half = len(digits) // 2
    return " ".join(part for part in (f"{zone}{band}", square, digits[:half], digits[half:]) if part)


def answer_of(data: dict[str, Any] | None, theatre: str | None) -> dict[str, Any]:
    """The route's answer from what the hook environment sent back, for a campaign played on ``theatre``.

    Raises:
        PointRefused: 504 ``no_answer`` when nothing came back; 502 ``dcs_error`` when a call of DCS failed; 409 ``other_theatre`` when the server runs another map
            than the campaign's; 422 ``outside_theatre`` for a point off the map's bounds.
    """
    if not isinstance(data, dict):
        raise PointRefused(504, "no_answer", "the server did not answer")
    if data.get("error"):
        raise PointRefused(502, "dcs_error", f"DCS failed on the point: {data['error']}")
    running = data.get("theatre")
    if not isinstance(running, str) or (theatre and running != theatre):
        raise PointRefused(409, "other_theatre", f"the server runs {running!r}, not the campaign's map")
    if data.get("inside") is not True:
        raise PointRefused(422, "outside_theatre", f"the point is off the {running} map")
    elevation, lat, lon = data.get("elevation"), data.get("lat"), data.get("lon")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (elevation, lat, lon)):
        raise PointRefused(504, "no_answer", "the server's answer is incomplete")
    return {
        # whole metres, as the F10 map rounds them (``coords_info.lua``: floor(alt + 0.5))
        "elevation": math.floor(elevation + 0.5),
        "mgrs": mgrs_of(data.get("mgrs")),
        "latitude": lat,
        "longitude": lon,
        "theatre": running,
    }
