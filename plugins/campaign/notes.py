"""The controllers' tactical notes of a server, drawn on their side's F10 map (VMCT FEAT-SITAC-LIVE-FEEDBACK).

The website writes them and hands the bot the whole set of a server and a theatre at each change (``kind`` ``notes`` of
``/campaign/action``).  The bot keeps the set on disk, in the server's ``Missions/Saves``, under its instance's name
(two servers may share that folder: private1 and private2 do), and hands it to the
mission at once and each time a mission starts (``campaignMissionStarted``): the notes outlive a restart of the mission,
of DCS and of the bot, whether the website's map is open or not.  The mission draws those of its own theatre only.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

from .actions import SIDES, ActionRefused

FILE_NAME = "veafSitacNotes.json"

#: The note types; the mission names them in its own language.
KINDS = ("attack", "capture", "resupply", "defend", "free")
#: Who writes the notes: the website's controllers and game masters.  A pilot reads them.
ROLES = ("controller", "game_master")
#: The notes of a server and a theatre, both sides together.
MAX_NOTES = 100
MAX_TEXT = 200
MAX_NAME = 100
#: Bytes of JSON a message to DCS holds: its hook reads a datagram of 8192 at most.
MAX_MESSAGE_BYTES = 6000


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise ActionRefused(422, "bad_request", f"a note's {field} is a text of {limit} characters at most")
    return value


def _note(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ActionRefused(422, "bad_request", "a note is an object")
    if value.get("side") not in SIDES or value.get("kind") not in KINDS:
        raise ActionRefused(422, "bad_request", f"a note's side is one of {', '.join(SIDES)}, its kind of {', '.join(KINDS)}")
    place = {}
    for field, limit in (("lat", 90), ("lon", 180)):
        number = value.get(field)
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number) \
                or abs(number) > limit:
            raise ActionRefused(422, "bad_request", f"a note needs its {field}")
        place[field] = float(number)
    return {"id": _text(value.get("id"), "id", 40), "side": value["side"], "kind": value["kind"],
            "text": _text(value.get("text"), "text", MAX_TEXT), "author": _text(value.get("author"), "author", MAX_NAME),
            **place}


def read_set(body: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """The theatre and the notes of a request, checked and whitelisted.

    Raises:
        ActionRefused: 422 ``bad_request``.
    """
    theatre = body.get("theatre")
    if not isinstance(theatre, str) or not theatre or len(theatre) > MAX_NAME:
        raise ActionRefused(422, "bad_request", "the notes need their theatre")
    notes = body.get("notes")
    if not isinstance(notes, list) or len(notes) > MAX_NOTES:
        raise ActionRefused(422, "bad_request", f"notes is a list of {MAX_NOTES} at most")
    return theatre, [_note(n) for n in notes]


def _read(missions_dir: str) -> dict[str, Any]:
    try:
        data = json.loads(_path(missions_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load(missions_dir: str, instance: str) -> dict[str, list[dict[str, Any]]]:
    """An instance's notes by theatre; empty when there are none, or when the file cannot be read."""
    own = _read(missions_dir).get(instance)
    return {k: v for k, v in own.items() if isinstance(v, list)} if isinstance(own, dict) else {}


def save(missions_dir: str, instance: str, theatre: str, notes: list[dict[str, Any]]) -> None:
    """Replace an instance's notes on a theatre, those of the other theatres and instances kept.

    Raises:
        OSError: the file cannot be written.
    """
    own = {k: v for k, v in {**load(missions_dir, instance), theatre: notes}.items() if v}
    kept = {**_read(missions_dir), instance: own}
    path = _path(missions_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part")
    part.write_text(json.dumps({k: v for k, v in kept.items() if v}, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(part, path)


def _path(missions_dir: str) -> Path:
    return Path(missions_dir) / "Saves" / FILE_NAME


def messages(theatre: str, notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The set as messages small enough for DCS: ``{theatre, first, last, notes}``, one at least (an empty set erases
    the notes drawn)."""
    batches: list[list[dict[str, Any]]] = [[]]
    size = 0
    for note in notes:
        weight = len(json.dumps(note)) + 2
        if batches[-1] and size + weight > MAX_MESSAGE_BYTES:
            batches.append([])
            size = 0
        batches[-1].append(note)
        size += weight
    return [{"theatre": theatre, "first": i == 0, "last": i == len(batches) - 1, "notes": batch}
            for i, batch in enumerate(batches)]
