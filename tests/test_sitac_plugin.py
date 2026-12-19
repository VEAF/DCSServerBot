"""The SITAC plugin against a simulated website (``plugins/sitac``).

The plugin is built without a bot (``__init__`` skipped); the website is a small aiohttp server on 127.0.0.1 that
records what it receives and answers as the website's ``/api/sitac-bot/*`` does. Pinned here:

* each command, from the chat and from Discord, posts to its route with the key in X-API-Key, the server's name on the
  website, and the player (UCID, and the Discord id of a verified link);
* the answer shown is the website's message: a success, a player without a linked account, a player without the role;
* a website down, slow or answering garbage, and a key refused: a short message to the player, never an exception,
  and the key never in the log;
* the chat words: nothing = the state, ``save`` needs its minutes, anything else gets the usage;
* a mark (ticket 07): its text, blanks collapsed and cut at 80 characters, from the chat and from Discord; an empty
  mark is refused without asking the website.
"""
from __future__ import annotations

import asyncio
import logging
import types

import pytest
import pytest_asyncio
from aiohttp import web

from plugins.sitac import commands as sc
from plugins.sitac.commands import Sitac
from plugins.sitac.listener import EMPTY_MARK, MAX_MARK, MAX_MINUTES, SitacListener, mark_text, parse

pytestmark = pytest.mark.asyncio

KEY = "test-key-not-a-secret"
UCID = "a" * 32
LINK_HELP = "Ton compte du site n'est pas relié à ton pilote DCS. [...] tape /linkme sur le Discord VEAF"
NO_ROLE = "Zip, il te faut le droit d'enregistrer la SITAC (ROLE_SITAC_RECORDER) : demande-le à un administrateur."


class FakeSite:
    """Records the requests; answers what ``answer`` says for the route, after ``delay`` seconds."""

    def __init__(self):
        self.requests: list[dict] = []
        self.delay = 0.0
        #: (status, JSON body or raw text) by action
        self.answers: dict[str, tuple[int, object]] = {}
        self.runner: web.AppRunner | None = None
        self.url = ""

    async def _handle(self, request: web.Request) -> web.Response:
        action = request.match_info["action"]
        self.requests.append({"action": action, "key": request.headers.get("X-API-Key"),
                              "json": await request.json()})
        if self.delay:
            await asyncio.sleep(self.delay)
        status, body = self.answers.get(action, (200, {"message": f"ok {action}"}))
        if isinstance(body, str):
            return web.Response(status=status, text=body, content_type="text/html")
        return web.json_response(body, status=status)

    async def start(self):
        app = web.Application()
        app.router.add_post("/api/sitac-bot/{action}", self._handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def stop(self):
        await self.runner.cleanup()


@pytest_asyncio.fixture
async def site():
    fake = FakeSite()
    await fake.start()
    yield fake
    await fake.stop()


def make_plugin(config: dict) -> Sitac:
    plugin = object.__new__(Sitac)
    plugin.log = logging.getLogger("test.sitac")
    plugin.node = types.SimpleNamespace(config_dir="config-does-not-exist")
    plugin._session = None
    plugin.get_config = lambda server=None, **_kw: config
    plugin.bot = types.SimpleNamespace(get_ucid_by_member=None)
    return plugin


def make_server(name="VEAF Privé 1"):
    return types.SimpleNamespace(name=name)


class FakePlayer:
    def __init__(self, ucid=UCID, member_id: int | None = None, verified=True):
        self.ucid = ucid
        self.member = types.SimpleNamespace(id=member_id) if member_id else None
        self.verified = verified
        self.chat: list[str] = []

    async def sendChatMessage(self, message: str, sender: str = None):
        self.chat.append(message)


def make_listener(plugin: Sitac) -> SitacListener:
    listener = object.__new__(SitacListener)
    listener.plugin = plugin
    listener.log = logging.getLogger("test.sitac.listener")
    listener.prefix = "-"
    listener._tasks = set()
    return listener


async def run_chat(listener: SitacListener, player: FakePlayer, params: list[str], server=None,
                   command: str = "rec") -> None:
    await getattr(SitacListener, command)(listener, server or make_server(), player, params)
    if listener._tasks:
        await asyncio.gather(*listener._tasks)


async def close(plugin: Sitac) -> None:
    if plugin._session:
        await plugin._session.close()


# --- the chat command ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("params", "action", "minutes"), [
    ([], "status", None),
    (["status"], "status", None),
    (["etat"], "status", None),
    (["save", "15"], "save", 15),
    (["sauve", "5"], "save", 5),
    (["start"], "start", None),
    (["start", "10"], "start", 10),
    (["stop"], "stop", None),
])
async def test_each_chat_command_reaches_its_route(site, params, action, minutes):
    # GIVEN a configured plugin and a player linked to a Discord member
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    listener = make_listener(plugin)
    player = FakePlayer(member_id=4242)

    # WHEN the player types the command
    await run_chat(listener, player, params)
    await close(plugin)

    # THEN the website is asked for that action, in his name, with the key
    [request] = site.requests
    assert request["action"] == action
    assert request["key"] == KEY
    expected = {"server": "VEAF Privé 1", "ucid": UCID, "discord_id": "4242"}
    if minutes is not None:
        expected["minutes"] = minutes
    assert request["json"] == expected
    # AND he reads the website's answer
    assert player.chat == [f"ok {action}"]


async def test_a_link_the_player_did_not_confirm_is_not_sent(site):
    # GIVEN a player the bot matched to a member by name only (not verified)
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    player = FakePlayer(member_id=4242, verified=False)

    # WHEN he asks for the state
    await run_chat(make_listener(plugin), player, [])
    await close(plugin)

    # THEN only his UCID is sent
    assert site.requests[0]["json"] == {"server": "VEAF Privé 1", "ucid": UCID}


@pytest.mark.parametrize("params", [["save"], ["save", "x"], ["save", "0"], ["save", str(MAX_MINUTES + 1)],
                                    ["stop", "5"], ["record"], ["start", "5", "6"]])
async def test_a_command_that_does_not_read_gets_the_usage(site, params):
    # GIVEN a configured plugin
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    player = FakePlayer()

    # WHEN the player types something the command does not read
    await run_chat(make_listener(plugin), player, params)

    # THEN he gets the usage, and the website is not asked
    assert site.requests == []
    [usage] = player.chat
    assert "-rec save <minutes>" in usage and "-rec stop" in usage


async def test_parse_reads_nothing_as_the_state():
    assert parse([], MAX_MINUTES) == ("status", None)
    assert parse(["SAVE", "3"], MAX_MINUTES) == ("save", 3)
    assert parse(["save"], MAX_MINUTES) is None


async def test_the_chat_does_not_wait_for_the_website(site):
    # GIVEN a website that takes its time
    site.delay = 0.5
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    listener = make_listener(plugin)
    player = FakePlayer()

    # WHEN the player types the command
    await asyncio.wait_for(SitacListener.rec(listener, make_server(), player, ["stop"]), timeout=0.2)

    # THEN the command returns at once, and the answer comes later
    assert player.chat == []
    await asyncio.gather(*listener._tasks)
    await close(plugin)
    assert player.chat == ["ok stop"]


# --- the website's refusals --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("status", "detail", "shown"), [
    (403, {"reason": "no_linked_account", "message": LINK_HELP}, LINK_HELP),
    (403, {"reason": "recorder_role_needed", "message": NO_ROLE}, NO_ROLE),
    (409, {"reason": "already_recording", "message": "Le magnétoscope enregistre déjà sur ce serveur."},
     "Le magnétoscope enregistre déjà sur ce serveur."),
])
async def test_the_websites_refusal_is_shown_as_it_is(site, status, detail, shown):
    # GIVEN a website that refuses the action
    site.answers["start"] = (status, {"detail": detail})
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    player = FakePlayer()

    # WHEN the player starts the recorder
    await run_chat(make_listener(plugin), player, ["start"])
    await close(plugin)

    # THEN he reads why
    assert player.chat == [shown]


@pytest.mark.parametrize("reason", ["invalid_key", "bot_api_disabled"])
async def test_a_key_refused_is_told_and_logged_without_the_key(site, caplog, reason):
    # GIVEN a website that refuses the plugin's key
    site.answers["save"] = (401 if reason == "invalid_key" else 503, {"detail": {"reason": reason}})
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    player = FakePlayer()
    caplog.set_level(logging.DEBUG)

    # WHEN the player saves
    await run_chat(make_listener(plugin), player, ["save", "10"])
    await close(plugin)

    # THEN he is told to warn an admin, the log says it, without the key
    assert player.chat == [sc.KEY_REFUSED]
    assert reason in caplog.text
    assert KEY not in caplog.text


async def test_a_website_down(caplog):
    # GIVEN a website nobody listens on
    plugin = make_plugin({"url": "http://127.0.0.1:9", "api_key": KEY, "timeout": 2})
    player = FakePlayer()
    caplog.set_level(logging.DEBUG)

    # WHEN the player asks for the state
    await run_chat(make_listener(plugin), player, [])
    await close(plugin)

    # THEN he is told the website does not answer, without an exception, and the key stays out of the log
    assert player.chat == [sc.SITE_DOWN]
    assert KEY not in caplog.text


async def test_a_website_too_slow(site):
    # GIVEN a website slower than the timeout
    site.delay = 2.0
    plugin = make_plugin({"url": site.url, "api_key": KEY, "timeout": 1})
    player = FakePlayer()

    # WHEN the player asks for the state
    await run_chat(make_listener(plugin), player, [])
    await close(plugin)

    # THEN he is told the website does not answer
    assert player.chat == [sc.SITE_DOWN]


@pytest.mark.parametrize(("status", "body", "shown"), [
    (502, "<html>Bad Gateway</html>", sc.SITE_DOWN),
    (500, {"detail": "Internal Server Error"}, sc.SITE_DOWN),
    (422, {"detail": [{"msg": "field required"}]}, sc.UNEXPECTED),
    (200, "not json", sc.UNEXPECTED),
])
async def test_an_unexpected_answer(site, status, body, shown):
    # GIVEN a website answering something the plugin does not expect
    site.answers["status"] = (status, body)
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    player = FakePlayer()

    # WHEN the player asks for the state
    await run_chat(make_listener(plugin), player, [])
    await close(plugin)

    # THEN he gets a short message, no exception
    assert player.chat == [shown]


@pytest.mark.parametrize("config", [{}, {"url": "http://x"}, {"api_key": KEY}, {"url": "http://x", "api_key": KEY,
                                                                                 "enabled": False}])
async def test_not_configured(config):
    # GIVEN a plugin without a url or a key, or switched off
    plugin = make_plugin(config)
    player = FakePlayer()

    # WHEN the player asks for the state
    await run_chat(make_listener(plugin), player, [])

    # THEN he is told the commands are not configured
    assert player.chat == [sc.NOT_CONFIGURED]


async def test_the_server_may_have_another_name_on_the_website(site):
    # GIVEN an instance the website knows under another name
    plugin = make_plugin({"url": site.url + "/", "api_key": KEY, "site_server": "Privé 1 (site)"})

    # WHEN a player asks for the state
    await run_chat(make_listener(plugin), FakePlayer(), [])
    await close(plugin)

    # THEN the website's name is sent (and the trailing slash of the url does not matter)
    assert site.requests[0]["json"]["server"] == "Privé 1 (site)"


# --- Discord -------------------------------------------------------------------------------------------------------------


class _Response:
    def __init__(self):
        self.deferred: list[dict] = []

    async def defer(self, **kwargs):
        self.deferred.append(kwargs)


class _Followup:
    def __init__(self):
        self.sent: list[tuple[str, dict]] = []

    async def send(self, content, **kwargs):
        self.sent.append((content, kwargs))


def make_interaction(member_id=777):
    return types.SimpleNamespace(user=types.SimpleNamespace(id=member_id), response=_Response(),
                                 followup=_Followup())


@pytest.mark.parametrize(("command", "kwargs", "action", "minutes"), [
    ("status", {}, "status", None),
    ("save", {"minutes": 20}, "save", 20),
    ("start", {}, "start", None),
    ("start", {"minutes": 7}, "start", 7),
    ("stop", {}, "stop", None),
])
async def test_each_discord_command_reaches_its_route(site, command, kwargs, action, minutes):
    # GIVEN a configured plugin, and a member with a verified DCS player
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    asked = []

    async def get_ucid_by_member(member, verified=False):
        asked.append((member.id, verified))
        return UCID

    plugin.bot.get_ucid_by_member = get_ucid_by_member
    interaction = make_interaction()

    # WHEN he runs the command
    await getattr(Sitac, command).callback(plugin, interaction, make_server(), **kwargs)
    await close(plugin)

    # THEN the website is asked in his name, his verified player only
    assert asked == [(777, True)]
    [request] = site.requests
    expected = {"server": "VEAF Privé 1", "ucid": UCID, "discord_id": "777"}
    if minutes is not None:
        expected["minutes"] = minutes
    assert (request["action"], request["json"], request["key"]) == (action, expected, KEY)
    # AND only he reads the answer
    assert interaction.response.deferred == [{"ephemeral": True, "thinking": True}]
    assert interaction.followup.sent == [(f"ok {action}", {"ephemeral": True})]


async def test_a_discord_member_without_a_dcs_player_is_sent_by_discord_id(site):
    # GIVEN a member the bot knows no DCS player of, and no account on the website
    site.answers["save"] = (403, {"detail": {"reason": "no_linked_account", "message": LINK_HELP}})
    plugin = make_plugin({"url": site.url, "api_key": KEY})

    async def get_ucid_by_member(member, verified=False):
        return None

    plugin.bot.get_ucid_by_member = get_ucid_by_member
    interaction = make_interaction()

    # WHEN he saves
    await Sitac.save.callback(plugin, interaction, make_server(), minutes=10)
    await close(plugin)

    # THEN only his Discord id is sent, and he is told how to link his account
    assert site.requests[0]["json"] == {"server": "VEAF Privé 1", "discord_id": "777", "minutes": 10}
    assert interaction.followup.sent == [(LINK_HELP, {"ephemeral": True})]


# --- the mark (ticket 07) -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("params", "text"), [
    (["mark", "toto"], "toto"),
    (["MARQUE", "SAM", "", "au", "nord"], "SAM au nord"),
    (["mark", "x" * (MAX_MARK + 20)], "x" * MAX_MARK),
])
async def test_a_mark_from_the_chat(site, params, text):
    # GIVEN a configured plugin and a player linked to a Discord member
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    player = FakePlayer(member_id=4242)

    # WHEN the player marks
    await run_chat(make_listener(plugin), player, params)
    await close(plugin)

    # THEN the website gets the mark's text, in his name
    [request] = site.requests
    assert request["action"] == "mark"
    assert request["json"] == {"server": "VEAF Privé 1", "ucid": UCID, "discord_id": "4242", "text": text}
    # AND he reads the website's answer
    assert player.chat == ["ok mark"]


@pytest.mark.parametrize("params", [["mark"], ["mark", "", "  "]])
async def test_an_empty_mark_is_refused_in_the_chat(site, params):
    # GIVEN a configured plugin
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    player = FakePlayer()

    # WHEN the player marks without a text
    await run_chat(make_listener(plugin), player, params)

    # THEN he is told what is missing, and the website is not asked
    assert site.requests == []
    assert player.chat == [f"{EMPTY_MARK} -rec mark <texte>"]


async def test_the_websites_refusal_of_a_mark_is_shown(site):
    # GIVEN a server whose memory is paused
    paused = "Personne n'est en slot sur ce serveur : pas de marque tant que la mémoire est en pause."
    site.answers["mark"] = (409, {"detail": {"reason": "buffer_paused", "message": paused}})
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    player = FakePlayer()

    # WHEN the player marks
    await run_chat(make_listener(plugin), player, ["mark", "toto"])
    await close(plugin)

    # THEN he reads why
    assert player.chat == [paused]


async def test_mark_text_never_ends_on_a_blank():
    assert mark_text("  a   b  ") == "a b"
    assert mark_text("a" * (MAX_MARK - 1) + " b") == "a" * (MAX_MARK - 1)
    assert mark_text(" \t ") == ""


async def test_the_usage_names_the_mark(site):
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    player = FakePlayer()
    await run_chat(make_listener(plugin), player, ["record"])
    assert "-rec mark <texte>" in player.chat[0]


class _ResponseWithMessage(_Response):
    def __init__(self):
        super().__init__()
        self.messages: list[tuple[str, dict]] = []

    async def send_message(self, content, **kwargs):
        self.messages.append((content, kwargs))


async def test_a_mark_from_discord(site):
    # GIVEN a configured plugin, and a member with a verified DCS player
    plugin = make_plugin({"url": site.url, "api_key": KEY})

    async def get_ucid_by_member(member, verified=False):
        return UCID

    plugin.bot.get_ucid_by_member = get_ucid_by_member
    interaction = make_interaction()

    # WHEN he marks
    await Sitac.mark.callback(plugin, interaction, make_server(), text="  toto  ")
    await close(plugin)

    # THEN the website gets the trimmed text in his name, and only he reads the answer
    [request] = site.requests
    assert (request["action"], request["json"]) == (
        "mark", {"server": "VEAF Privé 1", "ucid": UCID, "discord_id": "777", "text": "toto"})
    assert interaction.followup.sent == [("ok mark", {"ephemeral": True})]


async def test_a_blank_mark_from_discord_is_refused(site):
    # GIVEN a configured plugin
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    interaction = make_interaction()
    interaction.response = _ResponseWithMessage()

    # WHEN a member marks with blanks only (Discord lets them through its minimum length)
    await Sitac.mark.callback(plugin, interaction, make_server(), text="   ")

    # THEN he is told what is missing, and the website is not asked
    assert site.requests == []
    assert interaction.response.messages == [(EMPTY_MARK, {"ephemeral": True})]


# --- the command renamed: -rec and /rec, -sitac kept until 2027-01-19 ---------------------------------------------------

NOTICE = "La commande s'appelle désormais -rec."


async def test_the_chat_command_is_rec_and_sitac_is_a_hidden_alias():
    commands = SitacListener.__chat_commands__
    assert set(commands) == {"rec", "sitac"}
    assert not commands["rec"].hidden
    assert commands["sitac"].hidden


@pytest.mark.parametrize(("params", "action"), [([], "status"), (["save", "15"], "save"), (["stop"], "stop"),
                                                (["marque", "toto"], "mark")])
async def test_the_old_chat_command_still_works_and_tells_the_new_name(site, params, action):
    # GIVEN a configured plugin
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    player = FakePlayer()

    # WHEN the player types the old command
    await run_chat(make_listener(plugin), player, params, command="sitac")
    await close(plugin)

    # THEN the website is asked as with -rec, and the answer tells him the new name
    [request] = site.requests
    assert request["action"] == action
    assert player.chat == [f"ok {action}\n{NOTICE}"]


@pytest.mark.parametrize(("params", "first"), [(["record"], "-rec : état"), (["mark"], f"{EMPTY_MARK} -rec mark")])
async def test_the_old_chat_command_tells_the_new_name_without_asking_the_website(site, params, first):
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    player = FakePlayer()
    await run_chat(make_listener(plugin), player, params, command="sitac")
    assert site.requests == []
    [message] = player.chat
    assert message.startswith(first) and message.endswith(f"\n{NOTICE}")


async def test_the_new_chat_command_does_not_tell_the_notice(site):
    plugin = make_plugin({"url": site.url, "api_key": KEY})
    player = FakePlayer()
    await run_chat(make_listener(plugin), player, [])
    await close(plugin)
    assert player.chat == ["ok status"]


async def test_the_discord_group_is_rec():
    assert Sitac.rec.name == "rec"
    assert {command.name for command in Sitac.rec.commands} == {"status", "save", "start", "stop", "mark"}
    assert not hasattr(Sitac, "sitac")
