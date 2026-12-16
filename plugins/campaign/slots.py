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
    """The sides of the players who hold a slot, by UCID."""
    return {player.ucid: side for player in players if (side := side_of(player)) is not None}
