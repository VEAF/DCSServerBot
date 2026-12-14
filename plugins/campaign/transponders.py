"""The transponder of each pilot, from SRS, joined to his aircraft in the live table (VMCT FEAT-CAMPAIGN-SITAC-CONTROLLER
17): a controller asks a pilot for a code and an IDENT, and finds the contact on the website's map.

The SRS server relays each client's transponder; the VEAF SRS gateway serves the lit ones on ``GET /transponders``,
one per aircraft, with the aircraft's DCS object id (``unit_id``, SRS's ``unitId``) and the SRS names of its crew.
The mission sends the same object id as ``objectId`` in each live player entry.  The join takes the object id first,
then the player's name: exact, then with case and edge spaces ignored.
"""
from __future__ import annotations

from typing import Any

#: What a live player entry gains, as ``iff``: the codes as text (``None`` for a mode that is off) and the IDENT state.
IFF_KEYS = ("mode1", "mode2", "mode3", "mode4", "ident")


def _loose(name: str) -> str:
    return name.strip().casefold()


def join(players: list[Any], found: list[Any]) -> list[Any]:
    """The live players, each one whose aircraft has a lit transponder with its ``iff``; the others unchanged.

    Args:
        players: the live table's players, as the mission sends them (``objectId``, ``playerName``).
        found: the gateway's transponders (``unit_id``, ``names`` and the ``IFF_KEYS``); malformed ones are skipped.

    Returns:
        A new list; a joined player is a new dict.
    """
    by_id: dict[int, dict[str, Any]] = {}
    exact: dict[str, dict[str, Any]] = {}
    loose: dict[str, dict[str, Any]] = {}
    for item in found if isinstance(found, list) else []:
        if not isinstance(item, dict):
            continue
        unit_id = item.get("unit_id")
        if isinstance(unit_id, int) and not isinstance(unit_id, bool):
            by_id.setdefault(unit_id, item)
        names = item.get("names")
        for name in names if isinstance(names, list) else []:
            if isinstance(name, str):
                exact.setdefault(name, item)
                loose.setdefault(_loose(name), item)
    out: list[Any] = []
    for player in players:
        match = None
        if isinstance(player, dict):
            object_id, name = player.get("objectId"), player.get("playerName")
            match = by_id.get(object_id) if isinstance(object_id, int) else None
            if match is None and isinstance(name, str):
                match = exact.get(name) or loose.get(_loose(name))
        out.append({**player, "iff": {k: match.get(k) for k in IFF_KEYS}} if match else player)
    return out
