"""The website's actions in a running campaign (VMCT FEAT-CAMPAIGN-SITAC-GAME-MASTER): a VEAF marker command at a map
point, or an action of the players' campaign menu (the shop, the zone upgrades, the assault order).

The bot is a thin adapter: it gives the website user a VEAF security level, bounds the rate per user, hands the request
to the mission (``campaignAction``, run by ``veafLive.websiteAction``, which a campaign hands to
``veafCampaignEconomy.websiteAction``) and waits for its answer
(``campaignActionResult``).  The mission decides everything else, with the same functions as in game.

The level is the one the user has in game (VMCT FEAT-CAMPAIGN-SITAC-ACCESS): the website says whether he has the base
level (``pilot``, or ``controller``) and gives his Discord id; the bot reads the level of that id in the table the
``veafpilots`` plugin writes ``veaf-pilots.txt`` from.  The website's game master acts at the admin's level.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque
from typing import Any, Callable

#: The website's roles that act in the mission: the base pilot, the controller (a base pilot with scope tools), and the
#: game master.  Any other role acts on nothing: refused.
PILOT_ROLES = ("pilot", "controller")
GAME_MASTER_ROLE = "game_master"
#: The game master acts at the admin's level (``veafSecurity.LEVEL_ADMIN``), whatever his Discord roles.
GAME_MASTER_LEVEL = 90
#: A base pilot the veafpilots table gives no level acts at 0: the commands open to any player in game (the shop).
BASE_LEVEL = 0

#: The kinds of action, and the campaign menu's actions.
KINDS = ("marker", "campaign")
#: The kind that hands a server's tactical notes over (``notes.py``): no marker command, no mission answer.
NOTES_KIND = "notes"
CAMPAIGN_ACTIONS = ("buy", "upgrade", "assault")

#: The fields a request may carry to the mission, beyond its kind; anything else is dropped.
TEXT_FIELDS = ("text", "action", "item", "target", "upgrade", "zone", "from", "to")
MAX_TEXT = 200

#: The sides an action may be run for, outside a campaign (VMCT FEAT-SITAC-LIVE-ANY-MISSION): the mission runs a marker
#: command for the side asked, blue by default.  A campaign runs it for its players' side and ignores the field.
SIDES = ("blue", "red")

#: Actions a user may run in ``RATE_WINDOW_SECONDS``, by default; ``actions.per_minute`` in the plugin's config.
DEFAULT_PER_MINUTE = 6
RATE_WINDOW_SECONDS = 60.0

#: Seconds the bot waits for the mission's answer.
ANSWER_SECONDS = 10.0
#: Seconds it waits when the server's hook never told its version (``lua/commands.lua``): a current hook tells it as it
#: takes the command, before the mission runs it.
OLD_HOOK_SECONDS = 3.0
#: Seconds the mission has to say it drew a set of tactical notes; they are kept whatever it says.
NOTES_SECONDS = 3.0
#: The version of ``lua/commands.lua`` this plugin goes with.  DCS loads the file when it starts: a server not restarted
#: since an update runs the old one (VMCT FEAT-SITAC-LIVE-FEEDBACK).
HOOK_VERSION = 1


class ActionRefused(Exception):
    """A request the bot refuses before the mission sees it: ``status`` and ``reason`` for the route."""

    def __init__(self, status: int, reason: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.reason = reason


def acts(role: str | None) -> bool:
    """Whether a website role acts in the mission at all."""
    return role == GAME_MASTER_ROLE or role in PILOT_ROLES


def level_of(role: str | None, discord_level: int | None = None) -> int | None:
    """The VEAF level a website role acts at, None when it acts at none.

    The game master: ``GAME_MASTER_LEVEL``.  A pilot or a controller: the level the veafpilots table gives his Discord
    id, never below ``BASE_LEVEL`` (an exception below 0 still leaves him the open commands, as in game).
    """
    if role == GAME_MASTER_ROLE:
        return GAME_MASTER_LEVEL
    if role in PILOT_ROLES:
        return max(discord_level, BASE_LEVEL) if discord_level is not None else BASE_LEVEL
    return None


def build_request(user: str, role: str, body: dict[str, Any], discord_level: int | None = None) -> dict[str, Any]:
    """The table handed to the mission: an id, who asks and at which level, and the action's whitelisted fields.

    ``discord_level`` is the level the veafpilots table gives the user's Discord id (None without any): see
    ``level_of``.

    Raises:
        ActionRefused: 403 ``forbidden`` for a role that acts at no level; 422 ``bad_request`` for a kind, an action
            or a field that is not one.
    """
    level = level_of(role, discord_level)
    if level is None:
        raise ActionRefused(403, "forbidden", f"the role {role!r} acts on nothing in the mission")
    kind = body.get("kind")
    if kind not in KINDS:
        raise ActionRefused(422, "bad_request", "kind is marker or campaign")
    request: dict[str, Any] = {"id": uuid.uuid4().hex, "user": user, "role": role, "level": level, "kind": kind}
    for field in TEXT_FIELDS:
        value = body.get(field)
        if value is None:
            continue
        if not isinstance(value, str) or len(value) > MAX_TEXT:
            raise ActionRefused(422, "bad_request", f"{field} is a text of {MAX_TEXT} characters at most")
        request[field] = value
    side = body.get("side")
    if side is not None:
        if side not in SIDES:
            raise ActionRefused(422, "bad_request", f"side is one of {', '.join(SIDES)}")
        request["side"] = side
    if kind == "marker":
        for field in ("lat", "lon"):
            value = body.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ActionRefused(422, "bad_request", f"a marker command needs {field}")
            request[field] = float(value)
        if not request.get("text"):
            raise ActionRefused(422, "bad_request", "a marker command needs its text")
    elif request.get("action") not in CAMPAIGN_ACTIONS:
        raise ActionRefused(422, "bad_request", f"action is one of {', '.join(CAMPAIGN_ACTIONS)}")
    return request


class RateLimiter:
    """At most ``per_window`` actions per user in a sliding window.  ``clock`` is ``time.monotonic`` but in tests."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, window: float = RATE_WINDOW_SECONDS):
        self._clock = clock
        self._window = window
        self._seen: dict[str, deque[float]] = {}

    def allow(self, user: str, per_window: int) -> bool:
        """Whether the user may act now; counted when allowed."""
        now = self._clock()
        seen = self._seen.setdefault(user, deque())
        while seen and now - seen[0] >= self._window:
            seen.popleft()
        if len(seen) >= per_window:
            return False
        seen.append(now)
        return True


class AnswerBroker:
    """The mission's answers, matched to the requests waiting for them by id."""

    def __init__(self):
        self._waiting: dict[str, asyncio.Future] = {}

    def expect(self, request_id: str) -> asyncio.Future:
        """A future the answer of that request will resolve."""
        future = asyncio.get_running_loop().create_future()
        self._waiting[request_id] = future
        return future

    def forget(self, request_id: str) -> None:
        self._waiting.pop(request_id, None)

    def answer(self, data: dict[str, Any]) -> bool:
        """A ``campaignActionResult`` arrived: resolve its request; False when nobody waits for it (late, or unknown)."""
        future = self._waiting.pop(str(data.get("id")), None)
        if future is None or future.done():
            return False
        future.set_result(data)
        return True
