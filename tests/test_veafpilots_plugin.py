"""The VEAF pilots plugin around the rule (``plugins/veafpilots/commands.py``).

The plugin is built without a bot: ``__init__`` is skipped, and the pool and the member lookup are
stubs. Pinned here:

* the verified-link query keeps only confirmed links (``manual = TRUE``), with a member, on a real UCID;
* a dry run writes the generated file next to the real one, leaves the real one alone, and logs what
  the real file would gain and lose, and which exceptions the roles make redundant;
* live, the real file is written, and only when its content changes;
* when no linked member can be resolved (guild not loaded), nothing is written;
* triggers arriving together give one pass, and one arriving during a pass is not lost.

All UCIDs and names are made up.
"""
from __future__ import annotations

import asyncio
import logging
import types

import pytest

from plugins.veafpilots import commands as vp
from plugins.veafpilots.commands import VERIFIED_LINKS_SQL, VeafPilots
from plugins.veafpilots.generator import Pilot, parse_pilots_file, render_lua

U1, U2, U3 = ('a' * 32, 'b' * 32, 'c' * 32)
FAKE_ADMIN = '0123456789ABCDEF012345-AdminVEAF'


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    async def fetchall(self):
        return self._rows


class _Conn:
    def __init__(self, pool):
        self._pool = pool

    async def execute(self, statement, params=None):
        self._pool.statements.append(statement)
        return _Cursor(self._pool.rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class StubPool:
    def __init__(self, rows):
        self.rows = rows
        self.statements = []

    def connection(self):
        return _Conn(self)


def _member(name, *roles):
    return types.SimpleNamespace(display_name=name,
                                 roles=[types.SimpleNamespace(id=i, name=n) for i, n in enumerate(roles, 1)])


class StubBot:
    def __init__(self, members):
        self.members = members

    async def get_members(self, ids, **_kwargs):
        return {i: self.members[i] for i in ids if i in self.members}


def make_plugin(tmp_path, config, rows, members):
    plugin = object.__new__(VeafPilots)
    plugin.log = logging.getLogger('test.veafpilots')
    plugin.apool = StubPool(rows)
    plugin.bot = StubBot(members)
    plugin.lock = asyncio.Lock()
    plugin._pending = None
    plugin._last_content = None
    config = {'file': str(tmp_path / 'veaf-pilots.txt')} | config
    plugin.get_config = lambda *a, **k: config
    return plugin


ROWS = [(U1, 11, 'Ninja 1-1 | Alpha'), (U2, 22, 'Bravo')]
MEMBERS = {11: _member('Alpha', 'DCS Admin', 'Membre VEAF'), 22: _member('Bravo', 'Membre VEAF')}
CURRENT = {FAKE_ADMIN: Pilot('Server administrator', 100), U1: Pilot('Alpha', 10), U3: Pilot('Charlie', 10)}


def test_the_query_keeps_only_verified_links():
    sql = ' '.join(VERIFIED_LINKS_SQL.split())
    assert 'manual = TRUE' in sql
    assert 'discord_id <> -1' in sql
    assert 'LENGTH(ucid) = 32' in sql


def test_dry_run_writes_the_generated_file_and_logs_the_changes(tmp_path, caplog):
    real = tmp_path / 'veaf-pilots.txt'
    real.write_text(render_lua(CURRENT), encoding='utf-8')
    before = real.read_bytes()
    plugin = make_plugin(tmp_path, {'exceptions': {FAKE_ADMIN: {'name': 'Server administrator', 'level': 100},
                                                   U2: {'level': 10}}}, ROWS, MEMBERS)
    with caplog.at_level(logging.INFO, logger='test.veafpilots'):
        assert asyncio.run(plugin.regenerate('test')) is True
    assert real.read_bytes() == before
    generated = tmp_path / 'veaf-pilots.generated.txt'
    assert parse_pilots_file(generated.read_text(encoding='utf-8')) == {
        FAKE_ADMIN: Pilot('Server administrator', 100), U1: Pilot('Alpha', 50), U2: Pilot('Bravo', 10)}
    log = caplog.text
    assert '[DRY RUN]' in log
    assert f'raised: Alpha ({U1}) level 10 -> 50 [role:DCS Admin]' in log
    assert f'enters: Bravo ({U2}) level 10 [exception]' in log
    assert f'leaves: Charlie ({U3}) level 10' in log
    assert f'exception Bravo ({U2}) level 10: redundant' in log


def test_dry_run_is_the_default(tmp_path):
    plugin = make_plugin(tmp_path, {}, ROWS, MEMBERS)
    assert plugin.dry_run is True
    assert plugin.target_file == str(tmp_path / 'veaf-pilots.generated.txt')


def test_dry_run_file_can_be_set(tmp_path):
    plugin = make_plugin(tmp_path, {'dry_run_file': str(tmp_path / 'elsewhere.txt')}, ROWS, MEMBERS)
    assert plugin.target_file == str(tmp_path / 'elsewhere.txt')


def test_live_writes_the_real_file_only_when_it_changes(tmp_path, caplog):
    real = tmp_path / 'veaf-pilots.txt'
    real.write_text(render_lua(CURRENT), encoding='utf-8')
    plugin = make_plugin(tmp_path, {'dry_run': False}, ROWS, MEMBERS)
    with caplog.at_level(logging.INFO, logger='test.veafpilots'):
        assert asyncio.run(plugin.regenerate('first')) is True
    assert parse_pilots_file(real.read_text(encoding='utf-8')) == {U1: Pilot('Alpha', 50), U2: Pilot('Bravo', 10)}
    assert f'leaves: Server administrator ({FAKE_ADMIN}) level 100' in caplog.text
    assert not (tmp_path / 'veaf-pilots.generated.txt').exists()
    assert asyncio.run(plugin.regenerate('second')) is False


def test_the_role_levels_come_from_the_config(tmp_path):
    plugin = make_plugin(tmp_path, {'dry_run': False, 'roles': {'Membre VEAF': 20}}, ROWS, MEMBERS)
    asyncio.run(plugin.regenerate('test'))
    assert parse_pilots_file((tmp_path / 'veaf-pilots.txt').read_text(encoding='utf-8')) == {
        U1: Pilot('Alpha', 20), U2: Pilot('Bravo', 20)}


def test_nothing_is_written_when_no_member_resolves(tmp_path, caplog):
    real = tmp_path / 'veaf-pilots.txt'
    real.write_text(render_lua(CURRENT), encoding='utf-8')
    before = real.read_bytes()
    plugin = make_plugin(tmp_path, {'dry_run': False}, ROWS, {})
    with caplog.at_level(logging.WARNING, logger='test.veafpilots'):
        assert asyncio.run(plugin.regenerate('test')) is False
    assert real.read_bytes() == before
    assert 'none of the 2 linked members' in caplog.text


def test_a_burst_of_triggers_gives_one_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(vp, 'DEBOUNCE', 0.01)
    plugin = make_plugin(tmp_path, {}, ROWS, MEMBERS)
    calls = []

    async def regenerate(reason):
        calls.append(reason)
        return True

    plugin.regenerate = regenerate

    async def scenario():
        for i in range(5):
            plugin.request_regeneration(f'trigger {i}')
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert calls == ['trigger 0']


def test_a_trigger_during_a_pass_is_not_lost(tmp_path, monkeypatch):
    monkeypatch.setattr(vp, 'DEBOUNCE', 0.01)
    plugin = make_plugin(tmp_path, {}, ROWS, MEMBERS)
    calls = []

    async def regenerate(reason):
        calls.append(reason)
        if len(calls) == 1:
            # a role is removed while the first pass is still running
            plugin.request_regeneration('role removed')
            await asyncio.sleep(0.02)
        return True

    plugin.regenerate = regenerate

    async def scenario():
        plugin.request_regeneration('first')
        await asyncio.sleep(0.1)

    asyncio.run(scenario())
    assert calls == ['first', 'role removed']


# ------------------------------------------------------------------------------------ the config

SCHEMAS = ['plugins/veafpilots/schemas/veafpilots_schema.yaml', 'schemas/commands_schema.yaml']


def _validate(path):
    from core.utils.validators import validate
    validate(str(path), SCHEMAS, raise_exception=True)


def test_the_sample_config_passes_the_schema():
    _validate('samples/plugins/veafpilots.yaml')


def test_an_exception_without_level_is_refused(tmp_path):
    bad = tmp_path / 'veafpilots.yaml'
    bad.write_text('DEFAULT:\n  exceptions:\n    "x":\n      name: No level\n', encoding='utf-8')
    with pytest.raises(Exception, match="required key 'level'"):
        _validate(bad)


def test_a_role_written_as_an_id_matches(tmp_path):
    plugin = make_plugin(tmp_path, {'dry_run': False, 'roles': {2: 30}}, ROWS, MEMBERS)
    asyncio.run(plugin.regenerate('test'))
    # role id 2 is Alpha's second role ("Membre VEAF" in _member order); Bravo's only role is id 1
    assert parse_pilots_file((tmp_path / 'veaf-pilots.txt').read_text(encoding='utf-8')) == {U1: Pilot('Alpha', 30)}


def test_a_failing_pass_is_logged_and_does_not_raise(tmp_path, caplog):
    plugin = make_plugin(tmp_path, {}, ROWS, MEMBERS)

    async def broken(_ids, **_kwargs):
        raise RuntimeError('discord is down')

    plugin.bot.get_members = broken
    with caplog.at_level(logging.ERROR, logger='test.veafpilots'):
        assert asyncio.run(plugin.safe_regenerate('test')) is False
    assert 'generation failed (test)' in caplog.text


def test_a_current_file_not_in_utf8_is_still_compared(tmp_path, caplog):
    real = tmp_path / 'veaf-pilots.txt'
    real.write_bytes(render_lua({U1: Pilot('Alpha', 10), U3: Pilot('Zoé', 10)}).encode('cp1252'))
    plugin = make_plugin(tmp_path, {}, ROWS, MEMBERS)
    with caplog.at_level(logging.INFO, logger='test.veafpilots'):
        asyncio.run(plugin.regenerate('test'))
    assert f'raised: Alpha ({U1}) level 10 -> 50' in caplog.text
    assert f'leaves: Zo' in caplog.text


# ------------------------------------------------------------------ one member's level, for the website

def test_a_members_level_reads_his_roles_and_the_exception_on_his_link(tmp_path):
    plugin = make_plugin(tmp_path, {'exceptions': {U1: {'level': 30}}}, [(U1,)], MEMBERS)
    assert asyncio.run(plugin.level_of_discord_id(22)) == 30, 'the exception on his verified UCID wins'
    assert ' '.join(plugin.apool.statements[-1].split()) == (
        'SELECT ucid FROM players WHERE manual = TRUE AND discord_id = %s AND LENGTH(ucid) = 32')
    plugin = make_plugin(tmp_path, {}, [], MEMBERS)
    assert asyncio.run(plugin.level_of_discord_id(11)) == 50, 'no link: the roles alone'
    assert asyncio.run(plugin.level_of_discord_id(99)) is None, 'unknown in the guild, no link'


def test_a_members_level_follows_the_configured_roles(tmp_path):
    plugin = make_plugin(tmp_path, {'roles': {'Membre VEAF': 20}}, [], MEMBERS)
    assert asyncio.run(plugin.level_of_discord_id(22)) == 20
