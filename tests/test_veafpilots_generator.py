"""The rule and the file of the VEAF pilots plugin (``plugins/veafpilots/generator.py``).

Pinned here:

* THE RULE — a verified link gets the highest level of its member's configured roles; no role, or a
  member gone from the guild, gives no entry; an exception always wins, up or down, and covers UCIDs
  with no link at all.
* THE FILE — what ``render_lua`` writes is run by a real Lua 5.1 (lupa) the way the VEAF hook runs it
  (``loadfile`` then ``return pilots``), names with quotes, backslashes and accents included; the
  plugin's own reading of a file gives back what was written, and reads the hand-written format.
* THE WRITE — only when the bytes change, atomically, UTF-8 without BOM, LF line ends.

All UCIDs and names are made up.
"""
from __future__ import annotations

import os
import tempfile

import pytest

from plugins.veafpilots.generator import (Link, MemberInfo, Pilot, compute_pilots, diff_pilots, exception_report,
                                          level_for_roles, level_of_member, parse_pilots_file, render_lua,
                                          write_if_changed)

ROLES = {'DCS Super Admin': 99, 'DCS Admin': 50, 'Membre VEAF': 10}
SUPER, ADMIN, MEMBRE, OTHER = (1, 'DCS Super Admin'), (2, 'DCS Admin'), (3, 'Membre VEAF'), (4, 'DCS Pilot')
U1, U2, U3, U4 = ('a' * 32, 'b' * 32, 'c' * 32, 'd' * 32)
FAKE_ADMIN = '0123456789ABCDEF012345-AdminVEAF'


def run_like_the_hook(content: str) -> dict:
    """Load the file as VEAF-Server-hook.lua does, and return the ``pilots`` table as a dict.

    The hook does ``loadfile(path)`` then calls the chunk and reads the global ``pilots``: the same
    steps run here on a real file, written the way the plugin writes it.
    """
    lupa = pytest.importorskip('lupa.lua51')
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, 'veaf-pilots.txt')
        write_if_changed(path, content)
        lua = lupa.LuaRuntime(unpack_returned_tuples=True)
        lua.globals().filepath = path
        lua.execute('local file = assert(loadfile(filepath)); file()')
        pilots = lua.eval('pilots')
        return {key: {'name': entry['name'], 'level': entry['level']} for key, entry in pilots.items()}


# ----------------------------------------------------------------------------------------- the rule

def test_several_roles_give_the_highest_level():
    assert level_for_roles([MEMBRE, ADMIN, OTHER], ROLES) == (50, 'DCS Admin')
    assert level_for_roles([MEMBRE, SUPER, ADMIN], ROLES) == (99, 'DCS Super Admin')


def test_no_configured_role_gives_nothing():
    assert level_for_roles([OTHER], ROLES) is None
    assert level_for_roles([], ROLES) is None


def test_a_role_can_be_named_by_its_id():
    assert level_for_roles([(1234, 'Renamed role')], {'1234': 30}) == (30, 'Renamed role')


def test_levels_come_from_the_config_not_the_code():
    assert level_for_roles([MEMBRE], {'Membre VEAF': 20}) == (20, 'Membre VEAF')


def test_compute_gives_role_levels_to_verified_links():
    links = [Link(U1, 11, 'Ninja 1-1 | Alpha'), Link(U2, 22, 'Bravo'), Link(U3, 33, 'Charlie'), Link(U4, 44, 'Delta')]
    members = {
        11: MemberInfo('Alpha', (SUPER, MEMBRE)),
        22: MemberInfo('Bravo', (MEMBRE,)),
        33: MemberInfo('Charlie', (OTHER,)),     # linked, but no configured role
        # 44 left the guild
    }
    pilots = compute_pilots(links, members, ROLES, {})
    assert pilots == {U1: Pilot('Alpha', 99), U2: Pilot('Bravo', 10)}
    assert pilots[U1].source == 'role:DCS Super Admin'


def test_the_name_is_the_discord_name():
    pilots = compute_pilots([Link(U1, 11, 'Ninja 1-1 | Alpha')], {11: MemberInfo('Alpha', (MEMBRE,))}, ROLES, {})
    assert pilots[U1].name == 'Alpha'


def test_an_exception_wins_up_and_down():
    links = [Link(U1, 11, 'Alpha'), Link(U2, 22, 'Bravo')]
    members = {11: MemberInfo('Alpha', (MEMBRE,)), 22: MemberInfo('Bravo', (SUPER,))}
    exceptions = {U1: {'level': 30}, U2: {'name': 'Bravo (lowered)', 'level': 10}}
    pilots = compute_pilots(links, members, ROLES, exceptions)
    assert pilots[U1] == Pilot('Alpha', 30)          # name falls back to the computed one
    assert pilots[U2] == Pilot('Bravo (lowered)', 10)
    assert pilots[U1].source == 'exception'


def test_an_exception_needs_no_link():
    exceptions = {FAKE_ADMIN: {'name': 'Server administrator', 'level': 100}, U3: {'name': 'No link', 'level': 10}}
    pilots = compute_pilots([], {}, ROLES, exceptions)
    assert pilots == {FAKE_ADMIN: Pilot('Server administrator', 100), U3: Pilot('No link', 10)}


def test_an_exception_on_a_link_without_role_keeps_the_discord_name():
    pilots = compute_pilots([Link(U1, 11, 'Alpha DCS')], {11: MemberInfo('Alpha', (OTHER,))}, ROLES,
                            {U1: {'level': 10}})
    assert pilots[U1] == Pilot('Alpha', 10)


def test_an_exception_can_take_an_entry_out_of_power():
    pilots = compute_pilots([Link(U1, 11)], {11: MemberInfo('Alpha', (SUPER,))}, ROLES, {U1: {'level': 0}})
    assert pilots[U1].level == 0


# ------------------------------------------------------------- a member's level, for the website

@pytest.mark.parametrize('roles, level', [
    ((MEMBRE,), 10),             # Membre VEAF
    ((ADMIN, MEMBRE), 50),       # DCS Admin, the highest wins
    ((SUPER,), 99),
    ((OTHER,), None),            # a cadet, or any role the table does not list
    ((), None),                  # unknown in the guild
])
def test_a_member_without_a_link_acts_at_his_roles_level(roles, level):
    assert level_of_member(roles, (), ROLES, {}) == level


def test_an_exception_on_the_members_link_wins_up_and_down():
    exceptions = {U1: {'level': 30}, U2: {'level': 0}}
    assert level_of_member((OTHER,), (U1,), ROLES, exceptions) == 30
    assert level_of_member((ADMIN,), (U2,), ROLES, exceptions) == 0


def test_an_exception_on_another_ucid_does_not_count():
    assert level_of_member((MEMBRE,), (U1,), ROLES, {U2: {'level': 90}}) == 10


def test_a_member_with_several_links_acts_at_the_highest():
    assert level_of_member((MEMBRE,), (U1, U2), ROLES, {U1: {'level': 0}}) == 10
    assert level_of_member((OTHER,), (U1, U2), ROLES, {U2: {'level': 30}}) == 30


def test_the_website_and_the_file_give_the_same_level():
    """The level the website acts at is the one the file gives the member's UCIDs, whatever the case."""
    links = [Link(U1, 11), Link(U2, 22), Link(U3, 33), Link(U4, 44), Link(FAKE_ADMIN, 44)]
    members = {11: MemberInfo('Alpha', (ADMIN, MEMBRE)), 22: MemberInfo('Bravo', (MEMBRE,)),
               33: MemberInfo('Charlie', (OTHER,)), 44: MemberInfo('Delta', (SUPER,))}
    exceptions = {U2: {'level': 0}, U3: {'level': 30}, FAKE_ADMIN: {'level': 100}}
    pilots = compute_pilots(links, members, ROLES, exceptions)
    for discord_id, member in members.items():
        ucids = [link.ucid for link in links if link.discord_id == discord_id]
        from_file = max((pilots[u].level for u in ucids if u in pilots), default=None)
        assert level_of_member(member.roles, ucids, ROLES, exceptions) == from_file, member.display_name


# ----------------------------------------------------------------------------------------- the file

TRICKY = {
    FAKE_ADMIN: Pilot('Server administrator', 100),
    U1: Pilot('Ti\'Rco', 99),
    U2: Pilot('The "Reaper" \\ é ]] --', 50),
    U3: Pilot('line\nbreak', 10),
    U4: Pilot('Zoé', 0),
}


def test_the_hook_reads_what_is_written():
    loaded = run_like_the_hook(render_lua(TRICKY))
    assert loaded == {ucid: {'name': p.name, 'level': p.level} for ucid, p in TRICKY.items()}


def test_the_plugin_reads_back_what_it_writes():
    assert parse_pilots_file(render_lua(TRICKY)) == TRICKY


def test_the_output_is_sorted_and_stable():
    content = render_lua(TRICKY)
    assert content == render_lua(dict(reversed(list(TRICKY.items()))))
    order = [ucid for ucid in parse_pilots_file(content)]
    assert order == [FAKE_ADMIN, U1, U2, U3, U4]
    assert content.startswith('-- Generated by the DCSServerBot plugin "veafpilots"')
    assert content.endswith('} -- end of pilots\n')


def test_an_empty_list_is_still_a_valid_file():
    assert run_like_the_hook(render_lua({})) == {}


HAND_WRITTEN = '''pilots =
{
    -- server administrator - fake user
  ["0123456789ABCDEF012345-AdminVEAF"] = { name="Server administrator", level=100},
  -- administrators
  ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"] = { name="Alpha", level=99},
  --["bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"] = { name="Commented out", level=50},
  ["cccccccccccccccccccccccccccccccc"] = { name="Ti'Rco", level=50}, -- trailing comment
  ["fffffffffffffffffffffffffffffff2"] = { name="Jim Doe", level=0}
} -- end of pilots
'''


def test_the_hand_written_format_is_read():
    assert parse_pilots_file(HAND_WRITTEN) == {
        FAKE_ADMIN: Pilot('Server administrator', 100),
        U1: Pilot('Alpha', 99),
        U3: Pilot("Ti'Rco", 50),
        'fffffffffffffffffffffffffffffff2': Pilot('Jim Doe', 0),
    }
    # and the reading agrees with Lua on it
    assert {k: v.level for k, v in parse_pilots_file(HAND_WRITTEN).items()} == \
        {k: v['level'] for k, v in run_like_the_hook(HAND_WRITTEN).items()}


# ----------------------------------------------------------------------------------------- the write

def test_write_only_when_the_content_changes(tmp_path):
    target = tmp_path / 'veaf-pilots.txt'
    first = render_lua({U1: Pilot('Alpha', 10)})
    assert write_if_changed(str(target), first) is True
    mtime = os.stat(target).st_mtime_ns
    assert write_if_changed(str(target), first) is False
    assert os.stat(target).st_mtime_ns == mtime
    assert write_if_changed(str(target), render_lua({U1: Pilot('Alpha', 50)})) is True
    assert parse_pilots_file(target.read_text(encoding='utf-8')) == {U1: Pilot('Alpha', 50)}


def test_the_file_is_utf8_without_bom_with_lf(tmp_path):
    target = tmp_path / 'veaf-pilots.txt'
    write_if_changed(str(target), render_lua({U1: Pilot('Zoé', 10)}))
    raw = target.read_bytes()
    assert not raw.startswith(b'\xef\xbb\xbf')
    assert b'\r\n' not in raw
    assert 'Zoé'.encode('utf-8') in raw


def test_no_temporary_file_is_left(tmp_path):
    target = tmp_path / 'veaf-pilots.txt'
    write_if_changed(str(target), render_lua({U1: Pilot('Alpha', 10)}))
    write_if_changed(str(target), render_lua({U1: Pilot('Alpha', 30)}))
    assert sorted(p.name for p in tmp_path.iterdir()) == ['veaf-pilots.txt']


def test_a_failed_replace_leaves_the_old_file_and_no_temporary(tmp_path, monkeypatch):
    target = tmp_path / 'veaf-pilots.txt'
    old = render_lua({U1: Pilot('Alpha', 10)})
    write_if_changed(str(target), old)

    def locked(*_args):
        raise PermissionError('held open')

    monkeypatch.setattr(os, 'replace', locked)
    with pytest.raises(PermissionError):
        write_if_changed(str(target), render_lua({U1: Pilot('Alpha', 99)}), retries=2, delay=0)
    assert target.read_text(encoding='utf-8') == old
    assert sorted(p.name for p in tmp_path.iterdir()) == ['veaf-pilots.txt']


# ------------------------------------------------------------------------------------------ the diff

def test_the_diff_names_who_enters_leaves_rises_and_falls():
    old = {U1: Pilot('Alpha', 10), U2: Pilot('Bravo', 50), U3: Pilot('Charlie', 10), FAKE_ADMIN: Pilot('Admin', 100)}
    new = {U1: Pilot('Alpha', 50, 'role:DCS Admin'), U2: Pilot('Bravo', 10, 'role:Membre VEAF'),
           U4: Pilot('Delta', 10, 'role:Membre VEAF'), FAKE_ADMIN: Pilot('Server administrator', 100)}
    diff = diff_pilots(old, new)
    assert [u for u, _ in diff.entered] == [U4]
    assert [u for u, _ in diff.left] == [U3]
    assert [u for u, _, _ in diff.raised] == [U1]
    assert [u for u, _, _ in diff.lowered] == [U2]
    assert [u for u, _, _ in diff.renamed] == [FAKE_ADMIN]
    lines = diff.lines()
    assert f'raised: Alpha ({U1}) level 10 -> 50 [role:DCS Admin]' in lines
    assert f'leaves: Charlie ({U3}) level 10' in lines


def test_no_change_is_an_empty_diff():
    assert not diff_pilots({U1: Pilot('Alpha', 10)}, {U1: Pilot('Alpha', 10, 'role:Membre VEAF')})


def test_the_exception_report_says_which_exceptions_still_matter():
    computed = {U1: Pilot('Alpha', 10, 'role:Membre VEAF'), U2: Pilot('Bravo', 99, 'role:DCS Super Admin'),
                U3: Pilot('Charlie', 10, 'role:Membre VEAF')}
    exceptions = {U1: {'level': 10}, U2: {'level': 50}, U3: {'level': 30}, U4: {'name': 'No link', 'level': 10}}
    report = exception_report(computed, exceptions)
    assert report == [
        f'exception Alpha ({U1}) level 10: redundant, the roles give the same level [role:Membre VEAF]',
        f'exception Bravo ({U2}) level 50: lowers the role level 99 [role:DCS Super Admin]',
        f'exception Charlie ({U3}) level 30: raises the role level 10 [role:Membre VEAF]',
    ]
