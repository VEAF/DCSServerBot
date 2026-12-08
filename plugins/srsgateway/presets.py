"""The radio channels a mission publishes (``radioPresets``), checked and kept in memory per instance.

The mission (VEAF scripts, ``veafRadioPresets``) sends its whole list through ``dcsbot.sendBotTable``:

    {command = "radioPresets", seq = 7, theatre = "Caucasus",
     presets = {{side = "blue", kind = "support", name = "Magic", title = "Magic", freq = 282.2, mod = "AM"}, ...}}

Each message replaces the previous list; there is nothing to merge.  The bot asks for it again with
``radioPresetsRequest`` when it connects to a running server (``lua/commands.lua``).
Nothing is written to disk: the list is forgotten at each mission load and at each stop.

The names come from the mission, so from whoever built it: they are checked and cut, never trusted.
Pure functions and a small store, no bot and no network, so the rules can be tested alone.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .payload import MAX_FREQUENCY, MIN_FREQUENCY, MODULATIONS

__all__ = ["SIDES", "KINDS", "MAX_PRESETS", "parse_preset", "parse_presets", "PresetStore"]

#: the camps a channel serves; ``all`` is for both
SIDES = ("blue", "red", "neutral", "all")
#: the headings of the list on the website; an unknown kind reads as ``other``
KINDS = ("airfield", "support", "carrier", "jtac", "flight", "beacon", "other")
#: more channels than this in one list is a mistake (the default VEAF plan has about 45 per side)
MAX_PRESETS = 500
MAX_NAME = 64
MAX_TITLE = 128
MAX_THEATRE = 64


def _as_list(value: Any) -> list[Any]:
    """A Lua list: a list, or a dict 1..n after the bot's conversion; anything else is empty."""
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        try:
            return [value[k] for k in sorted(value, key=lambda k: int(k))]
        except (TypeError, ValueError):
            return []
    return []


def _text(value: Any, limit: int) -> str | None:
    """A printable string cut to ``limit``; None when empty or not a string."""
    if not isinstance(value, str):
        return None
    text = "".join(ch for ch in value if ch.isprintable()).strip()
    return text[:limit] or None


def parse_preset(entry: Any) -> dict[str, Any] | None:
    """One channel, normalised; None when it cannot be used (no name, no valid frequency, bad side or mode)."""
    if not isinstance(entry, dict):
        return None
    name = _text(entry.get("name"), MAX_NAME)
    if name is None:
        return None
    side = entry.get("side")
    side = side.lower() if isinstance(side, str) else "all"
    if side not in SIDES:
        return None
    kind = entry.get("kind")
    kind = kind.lower() if isinstance(kind, str) else "other"
    if kind not in KINDS:
        kind = "other"
    freq = entry.get("freq")
    if isinstance(freq, bool):
        return None
    try:
        freq = float(freq)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(freq) or not MIN_FREQUENCY <= freq <= MAX_FREQUENCY:
        return None
    mod = entry.get("mod")
    mod = mod.upper() if isinstance(mod, str) and mod else "AM"
    if mod not in MODULATIONS:
        return None
    return {
        "side": side,
        "kind": kind,
        "name": name,
        "title": _text(entry.get("title"), MAX_TITLE) or name,
        # a frequency in MHz, to the kHz: 282.2000001 from Lua reads 282.2
        "freq": round(freq, 3),
        "mod": mod,
    }


def parse_presets(value: Any) -> tuple[list[dict[str, Any]], int]:
    """The usable channels of a list, at most ``MAX_PRESETS``, and how many entries were dropped."""
    entries = _as_list(value)
    presets = []
    dropped = 0
    for entry in entries:
        preset = parse_preset(entry)
        if preset is None or len(presets) >= MAX_PRESETS:
            dropped += 1
            continue
        presets.append(preset)
    return presets, dropped


@dataclass
class _List:
    seq: int | None = None
    theatre: str | None = None
    at: float | None = None
    presets: list[dict[str, Any]] = field(default_factory=list)


class PresetStore:
    """The last list of each instance.  ``clock`` is ``time.monotonic`` but in tests."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lists: dict[str, _List] = {}

    def on_presets(self, instance: str, data: dict[str, Any]) -> int:
        """A ``radioPresets`` table arrived: it replaces the instance's list.  Returns the entries dropped."""
        presets, dropped = parse_presets(data.get("presets"))
        seq = data.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, (int, float)) or not math.isfinite(seq):
            seq = None
        self._lists[instance] = _List(
            seq=int(seq) if seq is not None else None,
            theatre=_text(data.get("theatre"), MAX_THEATRE),
            at=self._clock(),
            presets=presets,
        )
        return dropped

    def clear(self, instance: str) -> None:
        """The mission is gone (a new one loads, or the server stops): its list goes with it."""
        self._lists.pop(instance, None)

    def view(self, instance: str | None) -> dict[str, Any]:
        """What the route serves: the last list, its ``seq`` and its age; an empty list and ``seq: null`` when
        the mission has sent nothing (a mission without the VEAF module, or not yet), or for ``None``."""
        current = (self._lists.get(instance) if instance is not None else None) or _List()
        return {
            "theatre": current.theatre,
            "seq": current.seq,
            "age_seconds": round(self._clock() - current.at, 1) if current.at is not None else None,
            "presets": list(current.presets),
        }
