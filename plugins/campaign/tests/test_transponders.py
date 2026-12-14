"""Tests of the contact card's data (VMCT FEAT-CAMPAIGN-SITAC-CONTROLLER 16 and 17): the slot callsign and the spawn
time of each player, and the transponder the SRS gateway reads, joined to the player of the live table.

The mission's side is VEAF-Mission-Creation-Tools' ``veafCampaign`` (``callsign``, ``spawnedAt``, ``objectId`` in each
player entry); the gateway's is VEAF-SRS-Gateway's ``GET /transponders``.
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

pytest.importorskip("lupa")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from plugins.campaign import live, reader, transponders  # noqa: E402
from plugins.campaign.service import CampaignService, make_router  # noqa: E402
from plugins.campaign.tests.test_live import (  # noqa: E402
    CAMPAIGN, HEAD, Clock, FakeVerifier, World, player)


def transponder(unit_id=16777729, names=("Zip",), mode3="4201", ident=False, **extra):
    """A transponder as the gateway's ``GET /transponders`` lists it."""
    return {"unit_id": unit_id, "unit": "F-16C_50", "names": list(names), "coalition": 2, "mode1": "51",
            "mode2": None, "mode3": mode3, "mode4": True, "ident": ident, **extra}


IFF = {"mode1": "51", "mode2": None, "mode3": "4201", "mode4": True, "ident": False}


# ------------------------------------------------------------------------------ the join


def test_a_transponder_joins_its_aircraft_by_object_id():
    ours = {**player("Someone else"), "objectId": 16777729}
    [joined] = transponders.join([ours], [transponder()])
    assert joined["iff"] == IFF


def test_without_a_matching_id_the_player_name_ties_them():
    [joined] = transponders.join([{**player("Zip"), "objectId": 1}], [transponder()])
    assert joined["iff"] == IFF


def test_the_name_tie_ignores_case_and_edge_spaces():
    [joined] = transponders.join([player("  zIP ")], [transponder(names=["Zip"])])
    assert joined["iff"] == IFF


def test_the_exact_name_wins_over_the_loose_one():
    found = transponders.join([player("Zip")], [transponder(1, names=["zip"], mode3="1111"), transponder(2)])
    assert found[0]["iff"]["mode3"] == "4201"


def test_a_player_with_no_transponder_carries_none_and_is_not_changed():
    alone = player("Nobody")
    [joined] = transponders.join([alone], [transponder()])
    assert "iff" not in joined and joined == alone


def test_an_srs_client_with_no_dcs_unit_still_ties_by_name():
    [joined] = transponders.join([{**player("Zip"), "objectId": 16777729}], [transponder(unit_id=None)])
    assert joined["iff"] == IFF


def test_malformed_transponders_are_ignored():
    [joined] = transponders.join([player()], [None, "x", {"names": "Zip"}, {"unit_id": "1", "names": [3]}])
    assert "iff" not in joined


def test_the_ident_state_is_carried():
    [joined] = transponders.join([player()], [transponder(ident=True)])
    assert joined["iff"]["ident"] is True


# ------------------------------------------------------------------------------ the views


def test_the_public_view_gives_each_player_his_callsign_and_spawn_time_but_not_his_object_id():
    block = {"players": [{**player(), "callsign": "Enfield11", "spawnedAt": 1260, "objectId": 16777729}]}
    [seen] = reader.public_view(block)["players"]
    assert (seen["callsign"], seen["spawnedAt"]) == ("Enfield11", 1260)
    assert "objectId" not in seen


@pytest.fixture
def clock():
    return Clock()


class Gateway:
    """What the srsgateway plugin answers for an instance: a list, or None when it cannot tell."""

    def __init__(self):
        self.answer: list | None = [transponder()]
        self.asked: list[str] = []

    async def fetch(self, instance):
        self.asked.append(instance)
        return self.answer


@pytest.fixture
def gateway():
    return Gateway()


@pytest.fixture
def service(tmp_path, clock, gateway):
    world = World(tmp_path)
    return CampaignService(world.instances, lambda: {}, world.send_lease, live.LiveFeed(clock),
                           fetch_transponders=gateway.fetch)


@pytest.fixture
def client(service):
    app = FastAPI()
    app.include_router(make_router(service, FakeVerifier(), "/serverapi"))
    return TestClient(app)


def live_get(client, **params):
    client.post("/serverapi/campaign/live/lease", params={"key": CAMPAIGN}, headers=HEAD)
    return client.get("/serverapi/campaign/live", params={"key": CAMPAIGN, **params}, headers=HEAD).json()


def test_the_controller_sees_our_pilots_transponder_and_never_the_enemys(client, service, gateway):
    enemy = {**player("Red"), "coalition": "red", "objectId": 2}
    gateway.answer = [transponder(), transponder(unit_id=2, names=["Red"], mode3="7777")]
    service.feed.on_players("inst1", {"players": [{**player(), "objectId": 16777729, "callsign": "Enfield11",
                                                   "spawnedAt": 1260}, enemy]})
    body = live_get(client, view="advanced")
    ours, theirs = body["players"]
    assert ours["iff"] == IFF
    assert (ours["callsign"], ours["spawnedAt"]) == ("Enfield11", 1260)
    assert "objectId" not in ours
    assert "iff" not in theirs and "objectId" not in theirs


def test_the_game_master_sees_every_transponder(client, service, gateway):
    gateway.answer = [transponder(unit_id=2, names=["Red"], mode3="7777")]
    service.feed.on_players("inst1", {"players": [{**player("Red"), "coalition": "red", "objectId": 2}]})
    [red] = live_get(client, view="full")["players"]
    assert red["iff"]["mode3"] == "7777"


def test_the_live_table_goes_on_when_the_gateway_cannot_tell(client, service, gateway):
    gateway.answer = None
    service.feed.on_players("inst1", {"players": [player()]})
    [only] = live_get(client, view="advanced")["players"]
    assert "iff" not in only


def test_the_gateway_is_not_asked_when_no_player_flies(client, gateway):
    live_get(client, view="advanced")
    assert gateway.asked == []


def test_without_a_gateway_the_live_table_is_as_before(tmp_path, clock):
    world = World(tmp_path)
    service = CampaignService(world.instances, lambda: {}, world.send_lease, live.LiveFeed(clock))
    app = FastAPI()
    app.include_router(make_router(service, FakeVerifier(), "/serverapi"))
    service.feed.on_players("inst1", {"players": [player()]})
    [only] = live_get(TestClient(app), view="advanced")["players"]
    assert only == player()


def test_the_public_view_says_when_the_mission_run_started():
    assert reader.public_view({"started": 1765648800})["started"] == 1765648800
