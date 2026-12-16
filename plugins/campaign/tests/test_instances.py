"""The campaign plugin's view of the node's instances: a server with a password makes its campaigns private
(VMCT FEAT-CAMPAIGN-SITAC-ACCESS), and an instance that cannot say is private too."""

from types import SimpleNamespace

import pytest

from plugins.campaign.commands import Campaign


def _instance(name: str, server):
    return SimpleNamespace(name=name, missions_dir=f"/{name}/Missions", server=server)


def _server(password):
    return SimpleNamespace(name="My Server", status=SimpleNamespace(value="Running"), settings={"password": password})


@pytest.mark.parametrize(
    ("server", "private"),
    [
        (_server("secret"), True),
        (_server(""), False),
        (_server(None), False),
        (None, True),
    ],
    ids=["password", "no password", "null password", "no server"],
)
def test_private_follows_the_servers_password(server, private):
    # GIVEN a node with one instance
    cog = SimpleNamespace(node=SimpleNamespace(instances={"inst": _instance("inst", server)}))

    # WHEN
    [info] = Campaign._instances(cog)

    # THEN
    assert info.private is private


def test_the_slots_are_those_of_the_server_s_active_players():
    # GIVEN a server with one player in a red slot, and an instance with no server
    player = SimpleNamespace(ucid="a" * 32, slot=12, sub_slot=0, unit_type="MiG-29S", side=SimpleNamespace(name="RED"))
    server = SimpleNamespace(get_active_players=lambda: [player])
    cog = SimpleNamespace(node=SimpleNamespace(instances={"up": _instance("up", server), "bare": _instance("bare", None)}))

    # WHEN / THEN
    assert Campaign._slots(cog, "up") == {"a" * 32: "red"}
    assert Campaign._slots(cog, "bare") == {} and Campaign._slots(cog, "unknown") == {}
