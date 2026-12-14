"""The website's actions in a running campaign (VMCT FEAT-CAMPAIGN-SITAC-GAME-MASTER): a VEAF marker command at a map
point, or an action of the players' campaign menu (the shop, the zone upgrades, the assault order).

The bot is a thin adapter: it maps the website user's role to a VEAF security level, bounds the rate per user, hands
the request to the mission (``campaignAction``, run by ``veafCampaignEconomy.websiteAction``) and waits for its answer
(``campaignActionResult``).  The mission decides everything else, with the same functions as in game.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque
from typing import Any, Callable

#: The VEAF security level each website role acts at (``veafSecurity.LEVEL_*``): the advanced pilot and the controller
#: type what a known pilot types; the game master what an admin does.  A role not listed acts at no level: refused.
ROLE_LEVELS = {"advanced": 1, "controller": 1, "game_master": 90}

#: The kinds of action, and the campaign menu's actions.
KINDS = ("marker", "campaign")
CAMPAIGN_ACTIONS = ("buy", "upgrade", "assault")

#: The fields a request may carry to the mission, beyond its kind; anything else is dropped.
TEXT_FIELDS = ("text", "action", "item", "target", "upgrade", "zone", "from", "to")
MAX_TEXT = 200

#: Actions a user may run in ``RATE_WINDOW_SECONDS``, by default; ``actions.per_minute`` in the plugin's config.
DEFAULT_PER_MINUTE = 6
RATE_WINDOW_SECONDS = 60.0

#: Seconds the bot waits for the mission's answer.
ANSWER_SECONDS = 10.0


class ActionRefused(Exception):
    """A request the bot refuses before the mission sees it: ``status`` and ``reason`` for the route."""

    def __init__(self, status: int, reason: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.reason = reason


def level_of(role: str | None) -> int | None:
    """The VEAF level a website role acts at, None when it acts at none."""
    return ROLE_LEVELS.get(role or "")


def build_request(user: str, role: str, body: dict[str, Any]) -> dict[str, Any]:
    """The table handed to the mission: an id, who asks and at which level, and the action's whitelisted fields.

    Raises:
        ActionRefused: 403 ``forbidden`` for a role that acts at no level; 422 ``bad_request`` for a kind, an action
            or a field that is not one.
    """
    level = level_of(role)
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
