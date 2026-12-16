"""The side of the slot each connected player holds, by UCID (VMCT FEAT-SITAC-PILOT-SIDE-BY-SLOT).

A server's live map follows the slot of the pilot who reads it: the website links an account to a UCID, and the bot
says the side that UCID flies for.  The live table cannot: it names the players, and a name can be copied.

Read from the bot's own players, which the mission plugin's hook keeps up to date: nothing is asked to DCS.
"""
from __future__ import annotations

from typing import Any, Iterable

SIDES = ("blue", "red")
#: the Combined Arms slots: the hook gives them the slot -1, as it does a player with no slot, but a type of their own
#: (``getMulticrewAllParameters``)
COMBINED_ARMS = ("artillery_commander", "instructor", "forward_observer", "observer")


def side_of(player: Any) -> str | None:
    """``blue`` or ``red``, the side of the slot a bot's player holds; None for a spectator, or for a player who picked
    a side and no slot yet."""
    if player.slot == -1 and player.unit_type not in COMBINED_ARMS:
        return None
    side = player.side.name.lower()
    return side if side in SIDES else None


def by_ucid(players: Iterable[Any]) -> dict[str, str]:
    """The sides of the players who hold a slot, by UCID.

    A crew member flies for his pilot's side: DCS may give the side 0 to whoever takes the second seat of a multicrew
    aircraft (the mission plugin's hook works round it too)."""
    players = list(players)
    pilots = {player.slot: side_of(player) for player in players if player.sub_slot == 0}
    sides = {}
    for player in players:
        side = side_of(player)
        if side is None and player.sub_slot > 0:
            side = pilots.get(player.slot)
        if side is not None:
            sides[player.ucid] = side
    return sides
