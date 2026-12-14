import asyncio
import discord
import os
import psycopg

from core import Plugin, PluginInstallationError, utils
from discord.ext import commands, tasks
from pathlib import Path
from services.bot import DCSServerBot
from typing import Type

from .generator import (Link, MemberInfo, compute_pilots, diff_pilots, exception_report, level_of_member,
                        parse_pilots_file, render_lua, write_if_changed)
from .listener import VeafPilotsListener

#: The verified links: a link the player confirmed (/linkme code, or set by an admin), never one the bot
#: guessed from the name (manual = FALSE). -1 is "no member"; 32 characters is a real DCS UCID.
VERIFIED_LINKS_SQL = """
    SELECT ucid, discord_id, name FROM players
    WHERE manual = TRUE AND discord_id <> -1 AND LENGTH(ucid) = 32
"""
#: The verified links of one Discord member, for the level the website acts at.
MEMBER_LINKS_SQL = """
    SELECT ucid FROM players
    WHERE manual = TRUE AND discord_id = %s AND LENGTH(ucid) = 32
"""

DEFAULT_FILE = os.path.join('%USERPROFILE%', 'Saved Games', 'veaf-pilots.txt')
DEFAULT_ROLES = {'DCS Super Admin': 99, 'DCS Admin': 50, 'Membre VEAF': 10}
#: seconds to wait after a role change or a new link before writing, so a burst becomes one write
DEBOUNCE = 5.0


def expand_path(path: str) -> str:
    return os.path.abspath(os.path.expandvars(os.path.expanduser(path)))


def default_dry_run_file(path: str) -> str:
    p = Path(path)
    return str(p.with_name(f'{p.stem}.generated{p.suffix}'))


class VeafPilots(Plugin[VeafPilotsListener]):
    """Generates the VEAF pilots file (veaf-pilots.txt) from verified links and Discord roles."""

    def __init__(self, bot: DCSServerBot, eventlistener: Type[VeafPilotsListener] = None):
        super().__init__(bot, eventlistener)
        if not self.locals:
            raise PluginInstallationError(reason=f"No {self.plugin_name}.yaml file found!", plugin=self.plugin_name)
        self.lock = asyncio.Lock()
        self._pending: asyncio.Task | None = None
        self._last_content: str | None = None

    # ---------------------------------------------------------------------------------- config

    @property
    def config(self) -> dict:
        return self.get_config()

    @property
    def dry_run(self) -> bool:
        return self.config.get('dry_run', True)

    @property
    def pilots_file(self) -> str:
        return expand_path(self.config.get('file', DEFAULT_FILE))

    @property
    def target_file(self) -> str:
        if not self.dry_run:
            return self.pilots_file
        return expand_path(self.config.get('dry_run_file') or default_dry_run_file(self.pilots_file))

    # ------------------------------------------------------------------------------- lifecycle

    async def cog_load(self) -> None:
        await super().cog_load()
        self.log.info(f"  => veafpilots: {'DRY RUN, writing ' if self.dry_run else 'writing '}{self.target_file}")
        # the first iteration runs as soon as the bot is ready: that is the start-up generation
        utils.safe_start(self.schedule)

    async def cog_unload(self) -> None:
        await utils.safe_cancel(self.schedule)
        if self._pending and not self._pending.done():
            self._pending.cancel()
        await super().cog_unload()

    @tasks.loop(hours=1.0)
    async def schedule(self):
        await self.safe_regenerate('hourly pass' if self._last_content is not None else 'start-up')

    @schedule.before_loop
    async def before_schedule(self):
        await self.bot.wait_until_ready()

    # ---------------------------------------------------------------------------------- triggers

    def request_regeneration(self, reason: str) -> None:
        """Regenerate shortly, once, however many triggers arrive meanwhile."""
        if self._pending and not self._pending.done():
            return

        async def _delayed():
            await asyncio.sleep(DEBOUNCE)
            # from here on, a new trigger schedules a new pass: one arriving while this pass reads
            # the database must not be swallowed, or a removed role would last until the hourly pass
            self._pending = None
            await self.safe_regenerate(reason)

        self._pending = asyncio.create_task(_delayed())

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.roles != after.roles or before.display_name != after.display_name:
            self.request_regeneration(f'member {after.display_name} changed')

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        self.request_regeneration(f'member {member.display_name} left')

    # ---------------------------------------------------------------------------- one member's level

    async def level_of_discord_id(self, discord_id: int) -> int | None:
        """The level a Discord member acts at, by the table the file is written from; None without any.

        Asked by the campaign plugin for a website user (VMCT FEAT-CAMPAIGN-SITAC-ACCESS): his Discord roles,
        and the exception on any of his verified UCIDs, exactly as ``compute_pilots`` reads them.
        """
        async with self.apool.connection() as conn:
            cursor = await conn.execute(MEMBER_LINKS_SQL, (discord_id,))
            ucids = [row[0] for row in await cursor.fetchall()]
        member = (await self.bot.get_members({discord_id})).get(discord_id)
        roles = tuple((role.id, role.name) for role in member.roles) if member else ()
        config = self.config
        return level_of_member(roles, ucids, config.get('roles', DEFAULT_ROLES), config.get('exceptions') or {})

    # -------------------------------------------------------------------------------- generation

    async def _read_links(self) -> list[Link]:
        async with self.apool.connection() as conn:
            cursor = await conn.execute(VERIFIED_LINKS_SQL)
            return [Link(ucid=row[0], discord_id=int(row[1]), dcs_name=row[2]) for row in await cursor.fetchall()]

    async def _read_members(self, links: list[Link]) -> dict[int, MemberInfo]:
        members = await self.bot.get_members({link.discord_id for link in links})
        return {
            member_id: MemberInfo(display_name=member.display_name,
                                  roles=tuple((role.id, role.name) for role in member.roles))
            for member_id, member in members.items()
        }

    async def safe_regenerate(self, reason: str) -> bool:
        """regenerate(), with any failure logged: an exception must not stop the hourly loop for good."""
        try:
            return await self.regenerate(reason)
        except Exception as ex:
            self.log.exception(f"veafpilots: generation failed ({reason}), file left as it is: {ex}")
            return False

    async def regenerate(self, reason: str) -> bool:
        """Compute the pilots and write the file when its content changes. True when written."""
        async with self.lock:
            try:
                links = await self._read_links()
            except psycopg.Error as ex:
                self.log.error(f"veafpilots: cannot read the verified links, file left as it is: {ex}")
                return False
            members = await self._read_members(links)
            if links and not members:
                # every verified member unknown at once means the guild is not loaded, not that
                # everyone left: writing now would strip every role level from the file
                self.log.warning(f"veafpilots: none of the {len(links)} linked members could be resolved in "
                                 f"Discord, file left as it is ({reason}).")
                return False
            config = self.config
            role_levels = config.get('roles', DEFAULT_ROLES)
            exceptions = config.get('exceptions') or {}
            pilots = compute_pilots(links, members, role_levels, exceptions)
            content = render_lua(pilots)
            first = self._last_content is None
            target = self.target_file
            # read the real file BEFORE writing: in a dry run it is what the new file is compared with,
            # live it is the content about to be replaced
            current_text = await self._read_current()
            try:
                written = await asyncio.to_thread(write_if_changed, target, content)
            except OSError as ex:
                self.log.error(f"veafpilots: cannot write {target}: {ex}")
                return False
            self._last_content = content
            if written or first:
                self._report(current_text, pilots, links, members, role_levels, exceptions, reason, written, target)
            return written

    async def _read_current(self) -> str:
        try:
            raw = await asyncio.to_thread(Path(self.pilots_file).read_bytes)
            # a hand-written file may not be UTF-8: a wrong accent must not make the whole file unreadable
            return raw.decode('utf-8', errors='replace')
        except FileNotFoundError:
            return ''
        except OSError as ex:
            self.log.warning(f"veafpilots: cannot read {self.pilots_file} to compare: {ex}")
            return ''

    def _report(self, current_text, pilots, links, members, role_levels, exceptions, reason, written,
                target) -> None:
        mode = 'DRY RUN' if self.dry_run else 'LIVE'
        state = 'written' if written else 'unchanged'
        self.log.info(f"veafpilots [{mode}] {target} {state} ({reason}): {len(pilots)} pilots, "
                      f"{len(links)} verified links, {len(members)} members resolved.")
        diff = diff_pilots(parse_pilots_file(current_text), pilots)
        verb = 'would change' if self.dry_run else 'changed'
        if not diff:
            self.log.info(f"veafpilots [{mode}] what the new file {verb} in {self.pilots_file}: nothing")
        else:
            self.log.info(f"veafpilots [{mode}] what the new file {verb} in {self.pilots_file}:")
            for line in diff.lines():
                self.log.info(f"  {line}")
        computed = compute_pilots(links, members, role_levels, {})
        for line in exception_report(computed, exceptions):
            self.log.info(f"veafpilots [{mode}] {line}")


async def setup(bot: DCSServerBot):
    await bot.add_cog(VeafPilots(bot, VeafPilotsListener))
