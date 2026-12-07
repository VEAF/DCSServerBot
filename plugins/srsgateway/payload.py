"""From a mission event to the gateway's request: conversion, validation, and the sound file check.

Pure functions, no bot and no network, so the rules can be tested alone.
The mission fields follow the contract of the SRS gateway (VEAF/VEAF-SRS-Gateway):
frequencies as "251.0,124.0", modulations as "AM,FM", coalition 0 to 2, lat/lon/alt.
The text, the name and the file path sometimes come from an F10 marker: they are hostile data.
"""
from __future__ import annotations

import math
import os
from pathlib import Path, PureWindowsPath, PurePosixPath
from typing import Any, Iterable

__all__ = [
    "InvalidMessage",
    "MODULATIONS",
    "SOUND_EXTENSIONS",
    "MAX_FILE_SIZE",
    "parse_frequencies",
    "parse_modulations",
    "parse_coalition",
    "parse_position",
    "build_meta",
    "build_say",
    "resolve_sound_file",
]

#: modulations the gateway accepts
MODULATIONS = ("AM", "FM")
#: sound files the gateway plays
SOUND_EXTENSIONS = (".mp3", ".ogg")
#: the gateway refuses a bigger file (413); checked here so it is not uploaded for nothing
MAX_FILE_SIZE = 10 * 1024 * 1024
#: a radio frequency in MHz: HF starts at 2 MHz, nothing SRS carries goes above 1 GHz
MIN_FREQUENCY, MAX_FREQUENCY = 1.0, 1000.0
#: more frequencies than this in one message is a mistake, not a radio net
MAX_FREQUENCIES = 10


class InvalidMessage(ValueError):
    """The mission sent something the gateway contract does not allow; the message is dropped."""


def _split(value: Any) -> list[str]:
    """A Lua value as a list of strings: "a,b" or a Lua list (a dict 1..n after the bot's conversion)."""
    if isinstance(value, str):
        return [part.strip() for part in value.split(",")]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [str(value)]
    if isinstance(value, dict):
        # a Lua list may arrive as {"1": .., "2": ..} or {1: .., 2: ..}
        try:
            value = [value[k] for k in sorted(value, key=lambda k: int(k))]
        except (TypeError, ValueError):
            raise InvalidMessage(f"not a list: {value!r}")
    if isinstance(value, (list, tuple)):
        return [str(part).strip() for part in value]
    raise InvalidMessage(f"not a list: {value!r}")


def parse_frequencies(value: Any) -> list[float]:
    if value is None or value == "":
        raise InvalidMessage("no frequency")
    parts = _split(value)
    if not parts or len(parts) > MAX_FREQUENCIES:
        raise InvalidMessage(f"{len(parts)} frequencies, 1 to {MAX_FREQUENCIES} expected")
    frequencies = []
    for part in parts:
        try:
            frequency = float(part)
        except ValueError:
            raise InvalidMessage(f"frequency {part!r} is not a number")
        if not math.isfinite(frequency) or not MIN_FREQUENCY <= frequency <= MAX_FREQUENCY:
            raise InvalidMessage(f"frequency {part!r} is not between {MIN_FREQUENCY} and {MAX_FREQUENCY} MHz")
        frequencies.append(frequency)
    return frequencies


def parse_modulations(value: Any, count: int) -> list[str]:
    """One modulation per frequency, or one for all; default AM."""
    if value is None or value == "":
        return ["AM"]
    modulations = [part.upper() for part in _split(value)]
    for modulation in modulations:
        if modulation not in MODULATIONS:
            raise InvalidMessage(f"modulation {modulation!r} is not one of {', '.join(MODULATIONS)}")
    if len(modulations) not in (1, count):
        raise InvalidMessage(f"{len(modulations)} modulations for {count} frequencies")
    return modulations


def parse_coalition(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise InvalidMessage(f"coalition {value!r} is not a number")
    if number not in (0, 1, 2):
        raise InvalidMessage(f"coalition {value!r} is not 0, 1 or 2")
    return int(number)


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool):
        raise InvalidMessage(f"{what} {value!r} is not a number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise InvalidMessage(f"{what} {value!r} is not a number")
    if not math.isfinite(number):
        raise InvalidMessage(f"{what} {value!r} is not a number")
    return number


def parse_position(data: dict) -> dict | None:
    """lat and lon give a position; alt alone gives none. Absent: heard without range limit."""
    lat, lon, alt = data.get("lat"), data.get("lon"), data.get("alt")
    if lat is None and lon is None:
        return None
    if lat is None or lon is None:
        raise InvalidMessage("lat and lon go together")
    lat, lon = _number(lat, "lat"), _number(lon, "lon")
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise InvalidMessage(f"position {lat}, {lon} is not on Earth")
    return {"lat": lat, "lon": lon, "alt": _number(alt, "alt") if alt is not None else 0.0}


def _optional_text(data: dict, key: str) -> str | None:
    value = data.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise InvalidMessage(f"{key} is not a text")
    return value


def build_meta(data: dict, srs_port: int) -> dict:
    """The JSON common to /say and /play: where and how to transmit."""
    frequencies = parse_frequencies(data.get("frequencies"))
    meta = {
        "srs_port": srs_port,
        "frequencies": frequencies,
        "modulations": parse_modulations(data.get("modulations"), len(frequencies)),
        "coalition": parse_coalition(data.get("coalition")),
        "name": _optional_text(data, "name"),
    }
    position = parse_position(data)
    if position:
        meta["position"] = position
    return meta


def build_say(data: dict, srs_port: int) -> dict:
    """The JSON of POST /say."""
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        raise InvalidMessage("srsSay without text")
    return build_meta(data, srs_port) | {"text": text, "voice": _optional_text(data, "voice")}


def _is_within(path: Path, folder: Path) -> bool:
    try:
        return path.is_relative_to(folder)
    except ValueError:
        return False


def resolve_sound_file(raw: Any, allowed_dirs: Iterable[str]) -> Path:
    """The sound file to send, only if it lies in one of the allowed folders.

    The path may come from an F10 marker. Refused: no allowed folder configured, a ".." anywhere,
    another extension than MP3/OGG, a file outside every allowed folder once links are resolved,
    a missing file, a file over 10 MB. A relative path is looked up in each allowed folder in turn.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise InvalidMessage("srsPlay without file")
    raw = raw.strip()
    # a UNC or device path (\\host\share, //host/share, \\?\, \\.\) would reach the network or a device
    # as soon as the file system is asked about it, before any check: refused on its text alone
    if raw[:2] in ("\\\\", "//", "\\/", "/\\") or PureWindowsPath(raw).drive.startswith(("\\", "/")):
        raise InvalidMessage(f"file {raw!r}: network and device paths are not allowed")
    folders =[Path(os.path.expandvars(folder)).resolve() for folder in allowed_dirs if folder]
    if not folders:
        raise InvalidMessage("no allowed sound folder is configured (allowed_dirs)")
    # both separators count: the mission is on Windows, the parts must be checked whatever the host
    if ".." in PureWindowsPath(raw).parts or ".." in PurePosixPath(raw).parts:
        raise InvalidMessage(f"file {raw!r}: '..' is not allowed")
    if "\x00" in raw:
        raise InvalidMessage("file: NUL character")
    # no expandvars on the mission's path: a variable is a way out of the folders it must not have
    candidate = Path(raw)
    if candidate.suffix.lower() not in SOUND_EXTENSIONS:
        raise InvalidMessage(f"file {raw!r} is not one of {', '.join(SOUND_EXTENSIONS)}")
    if candidate.is_absolute():
        # checked on the text first, so the file system is only asked about paths inside the folders;
        # checked again once resolved, for links
        if not any(_is_within(Path(os.path.normpath(candidate)), folder) for folder in folders):
            raise InvalidMessage(f"file {raw!r} is outside the allowed folders")
        tries = [candidate]
    elif candidate.anchor:
        # "C:file" or "\file": anchored but not absolute, too ambiguous to look up
        raise InvalidMessage(f"file {raw!r}: path not absolute")
    else:
        tries = [folder / candidate for folder in folders]
    for path in tries:
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not any(_is_within(resolved, folder) for folder in folders):
            raise InvalidMessage(f"file {raw!r} is outside the allowed folders")
        if not resolved.is_file():
            raise InvalidMessage(f"file {raw!r} is not a file")
        size = resolved.stat().st_size
        if size > MAX_FILE_SIZE:
            raise InvalidMessage(f"file {raw!r} is {size} bytes, {MAX_FILE_SIZE} at most")
        return resolved
    raise InvalidMessage(f"file {raw!r} not found in the allowed folders")
