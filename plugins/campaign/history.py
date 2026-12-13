"""The save history of a persistent campaign: whole compressed copies thinned out by tiers, and the restore.

After each complete save the bot reads, a compressed copy of the state is written to a folder off the DCS server
(the Storage Box share in production), with a small JSON summary.  The copies are then thinned out by tiers
(``TIERS``): the newest copy of each 6-minute slot over the last hour (10), of each hour over the last 12 hours (11),
of each day over the last 30 days (30).  A restore writes a copy back into both save slots, after keeping the present state as a
« before restore » copy (outside the tiers, the last ``BEFORE_RESTORE_KEEP`` kept).

Layout under the root, one folder per campaign key::

    <key>/copies/<stamp>.state.gz + <stamp>.sitac.json.gz + <stamp>.json
    <key>/before-restore/<stamp>.state.gz + <stamp>.sitac.json.gz + <stamp>.json
    <key>/restores.jsonl            (one JSON line per restore step: scheduled, done, failed)

``<stamp>.sitac.json.gz`` is the copy's ``sitac`` block as JSON (all of it, the game master's view): a website draws
the copy's map from it without reading Lua.

Like ``reader``, this module is pure: plain paths and callbacks, no Discord and no bot object.
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import reader

COPIES = "copies"
BEFORE_RESTORE = "before-restore"
RESTORE_LOG = "restores.jsonl"
BEFORE_RESTORE_KEEP = 5
#: the roles that may restore; a game master only while no player is connected
ROLES = ("game_master", "admin")
#: an admin's warning is repeated this often (seconds) until the restore
WARN_EVERY = 30
DEFAULT_DELAY = 120
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
_STAMP = re.compile(r"\A\d{8}T\d{6}Z\Z")
#: the files of one copy, the summary last (a copy is listed only once its summary is there)
COPY_SUFFIXES = (".state.gz", ".sitac.json.gz", ".json")


@dataclass(frozen=True)
class Tier:
    name: str
    #: the size of a slot, seconds: the newest copy of each slot is kept
    slot: int
    #: how many slots the tier spans, the current one included
    count: int


#: Each tier spans whole slots, counted back from the slot ``now`` is in: the hour tier the 10 latest 6-minute
#: slots, the hourly tier the 12 latest hours (11 of them hold copies: the current hour is always inside the hour
#: tier), the daily tier the 30 latest days.  A copy belongs to the youngest tier that spans it.  No tier caps its
#: count: the newest copy of a slot is the one the next tier keeps when the slot ages out, so a cap would drop it.
TIERS = (
    Tier("hour", 360, 10),
    Tier("hourly", 3600, 12),
    Tier("daily", 86400, 30),
)


# ----------------------------------------------------------------------------------- stamps


def stamp(timestamp: float) -> str:
    """The id of a copy: its save time, UTC, to the second (``20261213T101500Z``)."""
    return datetime.fromtimestamp(int(timestamp), tz=timezone.utc).strftime(STAMP_FORMAT)


def parse_stamp(value: str) -> float:
    return datetime.strptime(value, STAMP_FORMAT).replace(tzinfo=timezone.utc).timestamp()


# ------------------------------------------------------------------------------------ tiers


def tier_of(timestamp: float, now: float) -> str | None:
    """The tier a copy of this time belongs to now, None when it is older than every tier."""
    for tier in TIERS:
        if int(timestamp // tier.slot) > int(now // tier.slot) - tier.count:
            return tier.name
    return None


def keep(times: Any, now: float) -> set[float]:
    """The copy times to keep: in each tier, the newest copy of each slot."""
    by_bucket: dict[tuple[str, int], float] = {}
    slots = {tier.name: tier.slot for tier in TIERS}
    for t in times:
        name = tier_of(t, now)
        if name is None:
            continue
        bucket = (name, int(t // slots[name]))
        if bucket not in by_bucket or t > by_bucket[bucket]:
            by_bucket[bucket] = t
    return set(by_bucket.values())


# ---------------------------------------------------------------------------------- summary

#: ``["seq"]=<n>,`` opens a slot, ``-- VEAF-STATE-COMPLETE <n>`` closes it: neither says what the state holds
_SEQ_FIELD = re.compile(r'\A(return\s*\{)\s*\[\s*"seq"\s*\]\s*=\s*\d+\s*,?')
_KEYWORD_LINE = re.compile(r"\n-- VEAF-STATE-COMPLETE \d+\s*\Z")


def content_hash(text: str) -> str:
    """The hash of what a state holds, its slot's ``seq`` and keyword left out: a state saved again unchanged
    under another ``seq`` hashes the same."""
    body = _KEYWORD_LINE.sub("", _SEQ_FIELD.sub(r"\1", text))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _owners(block: dict[str, Any]) -> dict[str, Any]:
    zones = block.get("zones") if isinstance(block.get("zones"), list) else []
    return {z["name"]: z.get("owner") for z in zones if isinstance(z, dict) and isinstance(z.get("name"), str)}


def _units_by_side(block: dict[str, Any]) -> dict[str, int]:
    units = block.get("units") if isinstance(block.get("units"), list) else []
    out: dict[str, int] = {}
    for unit in units:
        if isinstance(unit, dict) and isinstance(unit.get("side"), str):
            out[unit["side"]] = out.get(unit["side"], 0) + 1
    return out


def summarize(block: dict[str, Any], text: str, *, copy_id: str, kind: str, saved_at: float,
              previous: dict[str, Any] | None) -> dict[str, Any]:
    """The summary of a copy: when, which mission time, who holds what, and what changed since ``previous``."""
    owners = _owners(block)
    zones: dict[str, int] = {}
    for owner in owners.values():
        key = owner if isinstance(owner, str) else "neutral"
        zones[key] = zones.get(key, 0) + 1
    sides = block.get("sides") if isinstance(block.get("sides"), dict) else {}
    units = _units_by_side(block)
    since = None
    if previous is not None:
        before = previous.get("zone_owners") or {}
        changed = [{"zone": name, "from": before.get(name), "to": owner}
                   for name, owner in owners.items() if name in before and before[name] != owner]
        lost = {side: count - units.get(side, 0) for side, count in (previous.get("units") or {}).items()
                if count > units.get(side, 0)}
        since = {"previous": previous.get("id"), "zones_changed": changed, "units_lost": lost}
    seq = reader.slot_kind(text)[1]
    return {
        "id": copy_id,
        "kind": kind,
        "saved_at": reader.iso_utc(saved_at),
        "mission_time": block.get("updated") if isinstance(block.get("updated"), (int, float)) else None,
        "campaign": block.get("campaign") if isinstance(block.get("campaign"), str) else None,
        "theatre": block.get("theatre") if isinstance(block.get("theatre"), str) else None,
        "seq": seq,
        "sha256": content_hash(text),
        "size": len(text.encode("utf-8")),
        "zones": zones,
        "zone_owners": owners,
        "sides": {side: {k: v for k, v in values.items() if k in reader.PUBLIC_SIDE_KEYS}
                  for side, values in sides.items() if isinstance(values, dict)},
        "units": units,
        "since_previous": since,
    }


# ------------------------------------------------------------------------------------ store


def _write_atomic(path: Path, data: bytes) -> None:
    """Write next to the target, then rename over it: a reader sees the old file or the new one, never half."""
    part = path.with_name(path.name + ".part")
    part.write_bytes(data)
    os.replace(part, path)


class HistoryStore:
    """The copies of every campaign under ``root``; every method may raise ``OSError`` (share out of reach)."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def campaign_dir(self, key: str) -> Path:
        if reader.split_campaign_key(key) is None:
            raise ValueError(f"not a campaign key: {key!r}")
        return self.root / key

    def _copy_path(self, key: str, copy_id: str) -> tuple[Path, str]:
        """``copies/<stamp>`` or ``before-restore/<stamp>`` as the path of its state, without extension."""
        parts = copy_id.split("/")
        if len(parts) != 2 or parts[0] not in (COPIES, BEFORE_RESTORE) or not _STAMP.match(parts[1]):
            raise ValueError(f"not a copy id: {copy_id!r}")
        return self.campaign_dir(key) / parts[0] / parts[1], parts[0]

    def _write(self, folder: Path, copy_id: str, text: str, block: dict[str, Any], summary: dict[str, Any]) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        _write_atomic(folder / f"{copy_id}.state.gz", gzip.compress(text.encode("utf-8"), mtime=0))
        _write_atomic(folder / f"{copy_id}.sitac.json.gz",
                      gzip.compress(json.dumps(block, ensure_ascii=False).encode("utf-8"), mtime=0))
        # the summary last: a copy is listed only once its state is whole
        _write_atomic(folder / f"{copy_id}.json", json.dumps(summary, ensure_ascii=False, indent=1).encode("utf-8"))

    @staticmethod
    def _summaries(folder: Path) -> list[dict[str, Any]]:
        if not folder.is_dir():
            return []
        out = []
        for path in folder.glob("*.json"):
            if not _STAMP.match(path.stem) or not (folder / f"{path.stem}.state.gz").exists():
                continue
            try:
                out.append(json.loads(path.read_text(encoding="utf-8")))
            except (ValueError, UnicodeDecodeError):
                continue  # a summary cut short: the copy is not listed, the next thinning removes it
        return sorted(out, key=lambda s: s.get("id", ""), reverse=True)

    def copies(self, key: str) -> list[dict[str, Any]]:
        """The tiered copies of a campaign, newest first."""
        return self._summaries(self.campaign_dir(key) / COPIES)

    def before_restore(self, key: str) -> list[dict[str, Any]]:
        """The « before restore » copies of a campaign, newest first."""
        return self._summaries(self.campaign_dir(key) / BEFORE_RESTORE)

    def take_copy(self, key: str, text: str, block: dict[str, Any], *, saved_at: float, now: float
                  ) -> dict[str, Any] | None:
        """Copy a complete save and thin the tiers; None when it holds the same as the newest copy."""
        folder = self.campaign_dir(key) / COPIES
        existing = self._summaries(folder)
        previous = existing[0] if existing else None
        if previous is not None and previous.get("sha256") == content_hash(text):
            return None
        copy_id = stamp(saved_at)
        summary = summarize(block, text, copy_id=copy_id, kind="copy", saved_at=saved_at, previous=previous)
        self._write(folder, copy_id, text, block, summary)
        self.thin(key, now)
        return summary

    def thin(self, key: str, now: float) -> list[str]:
        """Delete the copies no tier keeps; the ids deleted."""
        folder = self.campaign_dir(key) / COPIES
        if not folder.is_dir():
            return []
        ids = {p.name.split(".")[0] for p in folder.iterdir() if _STAMP.match(p.name.split(".")[0])}
        kept = keep({parse_stamp(i) for i in ids}, now)
        removed = sorted(i for i in ids if parse_stamp(i) not in kept)
        for copy_id in removed:
            for suffix in COPY_SUFFIXES + tuple(f"{x}.part" for x in COPY_SUFFIXES):
                (folder / f"{copy_id}{suffix}").unlink(missing_ok=True)
        return removed

    def save_before_restore(self, key: str, text: str, block: dict[str, Any], *, now: float,
                            keep_last: int = BEFORE_RESTORE_KEEP) -> dict[str, Any]:
        """Keep the present state before a restore; only the last ``keep_last`` are kept."""
        folder = self.campaign_dir(key) / BEFORE_RESTORE
        copy_id = stamp(now)
        summary = summarize(block, text, copy_id=copy_id, kind="before-restore", saved_at=now, previous=None)
        self._write(folder, copy_id, text, block, summary)
        ids = sorted({p.name.split(".")[0] for p in folder.iterdir() if _STAMP.match(p.name.split(".")[0])},
                     reverse=True)
        for old in ids[keep_last:]:
            for suffix in COPY_SUFFIXES + tuple(f"{x}.part" for x in COPY_SUFFIXES):
                (folder / f"{old}{suffix}").unlink(missing_ok=True)
        return summary

    def read_copy(self, key: str, copy_id: str) -> str:
        path, _ = self._copy_path(key, copy_id)
        return gzip.decompress(path.with_name(path.name + ".state.gz").read_bytes()).decode("utf-8")

    def has_copy(self, key: str, copy_id: str) -> bool:
        try:
            path, _ = self._copy_path(key, copy_id)
        except ValueError:
            return False
        return path.with_name(path.name + ".state.gz").is_file() and path.with_name(path.name + ".json").is_file()

    def log_restore(self, key: str, entry: dict[str, Any]) -> None:
        folder = self.campaign_dir(key)
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / RESTORE_LOG, "a", encoding="utf-8") as log:
            log.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def restores(self, key: str) -> list[dict[str, Any]]:
        """The restore log of a campaign, oldest first; a line cut short is skipped."""
        path = self.campaign_dir(key) / RESTORE_LOG
        if not path.is_file():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out


# ---------------------------------------------------------------------------------- restore


class RestoreRefused(Exception):
    """A restore that does not start; ``status`` and ``reason`` are the HTTP answer."""

    def __init__(self, status: int, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.status = status
        self.reason = reason


@dataclass(frozen=True)
class RestoreRequest:
    key: str
    #: ``copies/<stamp>`` or ``before-restore/<stamp>``
    copy_id: str
    role: str
    #: who asked, as the website names them (logged)
    by: str
    #: an admin's option: warn the players, then restore after ``delay`` seconds
    warn: bool = False
    delay: int = DEFAULT_DELAY


def check(store: HistoryStore, request: RestoreRequest, players: int) -> None:
    """Refuse a restore that may not start: an unknown role or copy, a game master with players connected."""
    if request.role not in ROLES:
        raise RestoreRefused(403, "forbidden", f"the role {request.role!r} may not restore")
    if not store.has_copy(request.key, request.copy_id):
        raise RestoreRefused(404, "unknown_copy", f"no copy {request.copy_id!r}")
    if request.role == "game_master" and players > 0:
        raise RestoreRefused(409, "players_connected", f"{players} player(s) connected: only an admin may restore")


def write_slots(state_path: Path, text: str) -> None:
    """Write a state into both slots (the reload cannot pick the other one) and drop the legacy temporary."""
    first, second, temporary = reader.state_files(state_path)
    data = text.encode("utf-8")
    _write_atomic(first, data)
    _write_atomic(second, data)
    temporary.unlink(missing_ok=True)


async def restore(store: HistoryStore, request: RestoreRequest, *, state_path: Path, current_text: str | None,
                  current_block: dict[str, Any] | None, players: Callable[[], int],
                  warn: Callable[[int, bool], Awaitable[None]], stop: Callable[[], Awaitable[None]],
                  start: Callable[[], Awaitable[None]], drop_cache: Callable[[], None],
                  sleep: Callable[[float], Awaitable[None]], now: Callable[[], float]) -> dict[str, Any]:
    """Restore a copy: warn (an admin's option), keep the present, stop the mission, write both slots, start it.

    Every file access runs in a worker thread: the history folder may be a network share that hangs, and the
    bot's event loop must not hang with it.

    Raises:
        RestoreRefused: before anything is done (see ``check``).
        Exception: whatever a step raised; logged as ``failed`` with the step, the before-restore copy kept.
    """
    count = players()
    await asyncio.to_thread(check, store, request, count)
    chosen = await asyncio.to_thread(store.read_copy, request.key, request.copy_id)
    warned = request.role == "admin" and request.warn
    entry = {"at": reader.iso_utc(now()), "by": request.by, "role": request.role, "copy": request.copy_id,
             "warned": warned, "players": count, "delay": request.delay if warned else 0}
    await asyncio.to_thread(store.log_restore, request.key, {**entry, "status": "scheduled"})
    step = "warn"
    try:
        if warned:
            left = max(0, int(request.delay))
            first = True
            while left > 0:
                await warn(left, first)
                first = False
                pause = min(WARN_EVERY, left)
                await sleep(pause)
                left -= pause
        step = "before_restore"
        before_id = None
        if current_text is not None and current_block is not None:
            saved = await asyncio.to_thread(store.save_before_restore, request.key, current_text, current_block,
                                            now=now())
            before_id = f"{BEFORE_RESTORE}/{saved['id']}"
        entry["before_restore"] = before_id
        step = "stop"
        await stop()
        step = "write"
        await asyncio.to_thread(write_slots, state_path, chosen)
        step = "drop_cache"
        drop_cache()
        step = "start"
        await start()
    except Exception as error:
        await asyncio.to_thread(store.log_restore, request.key, {**entry, "at": reader.iso_utc(now()),
                                                                 "status": "failed", "step": step, "error": str(error)})
        raise
    done = {**entry, "at": reader.iso_utc(now()), "status": "done"}
    await asyncio.to_thread(store.log_restore, request.key, done)
    return done
