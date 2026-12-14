"""Build the VEAF pilots file from verified links, Discord roles and hand-written exceptions.

Nothing in this module talks to Discord, the database or the event loop: the plugin gathers the
links and the members, hands them over as plain data, and writes what comes back. That keeps the
rule itself testable without a bot.

The file is a Lua chunk read by the VEAF server hook (``VEAF-Server-hook.lua``, ``loadPilots``)::

    pilots = {
      ["<UCID>"] = { name="<name>", level=<N>},
    }

The hook runs it with ``loadfile`` and reads the global ``pilots``. Levels the hook knows:
>= 1 commands, >= 10 scheduled restart and pause, >= 30 reload with players on,
>= 50 stop with players on, >= 90 code execution.
"""
from __future__ import annotations

import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from typing import Iterable, Mapping

__all__ = [
    'Link', 'MemberInfo', 'Pilot', 'Diff', 'level_for_roles', 'level_of_member', 'compute_pilots', 'render_lua',
    'parse_pilots_file', 'diff_pilots', 'exception_report', 'write_if_changed'
]


@dataclass(frozen=True)
class Link:
    """A verified Discord <-> UCID link, as the ``players`` table holds it."""
    ucid: str
    discord_id: int
    dcs_name: str | None = None


@dataclass(frozen=True)
class MemberInfo:
    """What the rule needs to know about a Discord member: a name and the roles (id, name)."""
    display_name: str
    roles: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class Pilot:
    name: str
    level: int
    #: why this entry exists: "role:<role name>" or "exception" (never written to the file)
    source: str = field(default='', compare=False)


def level_for_roles(roles: Iterable[tuple[int, str]], role_levels: Mapping[str, int]) -> tuple[int, str] | None:
    """The highest level the member's roles give, with the role that gives it; None without any.

    A key of ``role_levels`` names a role, or holds its id written as digits.
    """
    best: tuple[int, str] | None = None
    for role_id, role_name in roles:
        for key, level in role_levels.items():
            if str(key) == role_name or str(key) == str(role_id):
                if best is None or level > best[0]:
                    best = (int(level), role_name)
    return best


def level_of_member(roles: Iterable[tuple[int, str]], ucids: Iterable[str], role_levels: Mapping[str, int],
                    exceptions: Mapping[str, Mapping]) -> int | None:
    """The level a Discord member acts at, by the rule ``compute_pilots`` writes to the file; None without any.

    The website asks it for a user it knows by his Discord login (VMCT FEAT-CAMPAIGN-SITAC-ACCESS), so the
    level is the same on the website and in game:

    * each of the member's verified UCIDs gets what ``compute_pilots`` gives it: the exception on that UCID
      when there is one, else the level of the member's roles;
    * a member with several UCIDs acts at the highest of them;
    * a member with no verified UCID acts at the level of his roles: the website knows him by his login,
      not by a link.
    """
    roles = tuple(roles)
    best = level_for_roles(roles, role_levels)
    role_level = best[0] if best else None
    levels = []
    for ucid in ucids:
        entry = (exceptions or {}).get(ucid)
        levels.append(int(entry['level']) if entry is not None else role_level)
    if not levels:
        levels.append(role_level)
    known = [level for level in levels if level is not None]
    return max(known) if known else None


def compute_pilots(links: Iterable[Link], members: Mapping[int, MemberInfo],
                   role_levels: Mapping[str, int], exceptions: Mapping[str, Mapping]) -> dict[str, Pilot]:
    """Apply the rule: the role level of every verified link, then the exceptions on top.

    * A link whose Discord member is unknown (left the guild) or holds none of the configured
      roles gives no entry.
    * The name is the member's Discord display name, or the DCS name when the member is unknown.
    * An exception always wins over the computed entry, whatever its level; its name is optional
      and falls back to the computed one.
    """
    pilots: dict[str, Pilot] = {}
    computed_names: dict[str, str] = {}
    for link in links:
        member = members.get(link.discord_id)
        computed_names[link.ucid] = (member.display_name if member else None) or link.dcs_name or link.ucid
        if not member:
            continue
        best = level_for_roles(member.roles, role_levels)
        if best is None:
            continue
        pilots[link.ucid] = Pilot(name=computed_names[link.ucid], level=best[0], source=f'role:{best[1]}')
    for ucid, entry in (exceptions or {}).items():
        name = entry.get('name') or computed_names.get(ucid) or ucid
        pilots[ucid] = Pilot(name=str(name), level=int(entry['level']), source='exception')
    return pilots


# ------------------------------------------------------------------------------------------ Lua

def _lua_string(value: str) -> str:
    """A double-quoted Lua 5.1 string literal for ``value`` (UTF-8 bytes pass through)."""
    out = []
    for ch in value:
        if ch == '\\':
            out.append('\\\\')
        elif ch == '"':
            out.append('\\"')
        elif ch == '\n':
            out.append('\\n')
        elif ch == '\r':
            out.append('\\r')
        elif ord(ch) < 32 or ord(ch) == 127:
            out.append('\\%03d' % ord(ch))
        else:
            out.append(ch)
    return '"' + ''.join(out) + '"'


_BANDS = (
    (90, 'administrators: everything, code execution included'),
    (50, 'can stop the server even if someone is connected'),
    (30, 'can reload the mission even if someone is connected'),
    (10, 'can schedule a restart and pause the server'),
    (1, 'can run commands'),
    (None, 'no power'),
)


def _band(level: int) -> int:
    for idx, (floor, _) in enumerate(_BANDS):
        if floor is None or level >= floor:
            return idx
    return len(_BANDS) - 1


def render_lua(pilots: Mapping[str, Pilot]) -> str:
    """The file content: sorted by level (highest first), then name, then UCID; one comment per band.

    The content carries no timestamp, so the same pilots always give the same bytes and the plugin
    can tell "nothing changed" by comparing them.
    """
    lines = [
        '-- Generated by the DCSServerBot plugin "veafpilots". Do not edit this file:',
        '-- edit the roles and exceptions in config/plugins/veafpilots.yaml instead.',
        'pilots =',
        '{',
    ]
    ordered = sorted(pilots.items(), key=lambda kv: (-kv[1].level, kv[1].name.casefold(), kv[0]))
    current_band = None
    for ucid, pilot in ordered:
        band = _band(pilot.level)
        if band != current_band:
            lines.append(f'  -- {_BANDS[band][1]}')
            current_band = band
        lines.append(f'  [{_lua_string(ucid)}] = {{ name={_lua_string(pilot.name)}, level={int(pilot.level)}}},')
    lines.append('} -- end of pilots')
    return '\n'.join(lines) + '\n'


_LUA_ESCAPES = {'n': '\n', 'r': '\r', 't': '\t', '\\': '\\', '"': '"', "'": "'", 'a': '\a', 'b': '\b',
                'f': '\f', 'v': '\v'}
_STR = r'"((?:[^"\\\n]|\\.)*)"'
_ENTRY = re.compile(r'\[\s*' + _STR + r'\s*\]\s*=\s*\{\s*name\s*=\s*' + _STR + r'\s*,\s*level\s*=\s*(-?\d+)\s*,?\s*\}')


def _lua_unescape(text: str) -> str:
    def repl(m: re.Match) -> str:
        esc = m.group(1)
        if esc.isdigit():
            return chr(int(esc))
        return _LUA_ESCAPES.get(esc, esc)
    return re.sub(r'\\(\d{1,3}|.)', repl, text)


def parse_pilots_file(text: str) -> dict[str, Pilot]:
    """Read the entries of a pilots file, hand-written or generated, without running any Lua.

    Lines that are Lua comments are skipped, so a commented-out entry does not count. The reading
    covers the format the file has always had (one ``["UCID"] = { name="…", level=N}`` per entry);
    it is used to tell what a new file changes, never to feed the hook.
    """
    pilots: dict[str, Pilot] = {}
    for line in text.splitlines():
        if line.lstrip().startswith('--'):
            continue
        for m in _ENTRY.finditer(line):
            pilots[_lua_unescape(m.group(1))] = Pilot(name=_lua_unescape(m.group(2)), level=int(m.group(3)))
    return pilots


# ----------------------------------------------------------------------------------------- diff

@dataclass
class Diff:
    entered: list[tuple[str, Pilot]] = field(default_factory=list)
    left: list[tuple[str, Pilot]] = field(default_factory=list)
    raised: list[tuple[str, Pilot, Pilot]] = field(default_factory=list)
    lowered: list[tuple[str, Pilot, Pilot]] = field(default_factory=list)
    renamed: list[tuple[str, Pilot, Pilot]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return any((self.entered, self.left, self.raised, self.lowered, self.renamed))

    def lines(self) -> list[str]:
        out = []
        for ucid, new in self.entered:
            out.append(f'enters: {new.name} ({ucid}) level {new.level}{_why(new)}')
        for ucid, old, new in self.raised:
            out.append(f'raised: {new.name} ({ucid}) level {old.level} -> {new.level}{_why(new)}')
        for ucid, old, new in self.lowered:
            out.append(f'lowered: {new.name} ({ucid}) level {old.level} -> {new.level}{_why(new)}')
        for ucid, old in self.left:
            out.append(f'leaves: {old.name} ({ucid}) level {old.level}')
        for ucid, old, new in self.renamed:
            out.append(f'renamed: {old.name} -> {new.name} ({ucid}) level {new.level}')
        return out


def _why(pilot: Pilot) -> str:
    return f' [{pilot.source}]' if pilot.source else ''


def diff_pilots(old: Mapping[str, Pilot], new: Mapping[str, Pilot]) -> Diff:
    diff = Diff()
    for ucid in sorted(new.keys() - old.keys(), key=lambda u: (-new[u].level, new[u].name.casefold())):
        diff.entered.append((ucid, new[ucid]))
    for ucid in sorted(old.keys() - new.keys(), key=lambda u: (-old[u].level, old[u].name.casefold())):
        diff.left.append((ucid, old[ucid]))
    for ucid in sorted(old.keys() & new.keys(), key=lambda u: (-new[u].level, new[u].name.casefold())):
        o, n = old[ucid], new[ucid]
        if n.level > o.level:
            diff.raised.append((ucid, o, n))
        elif n.level < o.level:
            diff.lowered.append((ucid, o, n))
        elif n.name != o.name:
            diff.renamed.append((ucid, o, n))
    return diff


def exception_report(computed: Mapping[str, Pilot], exceptions: Mapping[str, Mapping]) -> list[str]:
    """For each exception on a UCID the roles already give a level to: is it still needed?

    ``computed`` is the result of the rule WITHOUT the exceptions. An exception equal to the role
    level is redundant and can go; one above or below it is a decision someone has to keep.
    """
    out = []
    for ucid, entry in sorted((exceptions or {}).items()):
        pilot = computed.get(ucid)
        if pilot is None:
            continue
        level = int(entry['level'])
        name = entry.get('name') or pilot.name
        if level == pilot.level:
            verdict = 'redundant, the roles give the same level'
        elif level > pilot.level:
            verdict = f'raises the role level {pilot.level}'
        else:
            verdict = f'lowers the role level {pilot.level}'
        out.append(f'exception {name} ({ucid}) level {level}: {verdict} [{pilot.source}]')
    return out


# ---------------------------------------------------------------------------------------- write

def write_if_changed(path: str, content: str, retries: int = 5, delay: float = 0.5) -> bool:
    """Write ``content`` to ``path`` atomically, only when the bytes differ. True when written.

    The content goes to a temporary file in the same folder, then replaces the target in one
    step, so the hook never reads half a file. UTF-8 without BOM and LF line ends: ``loadfile``
    rejects a BOM. On Windows the replacement fails while another process holds the target open,
    so it is retried a few times before giving up.
    """
    data = content.encode('utf-8')
    try:
        with open(path, 'rb') as current:
            if current.read() == data:
                return False
    except FileNotFoundError:
        pass
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.veafpilots-', suffix='.tmp', dir=folder)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        for attempt in range(retries):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == retries - 1:
                    raise
                time.sleep(delay)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return True
