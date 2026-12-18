"""Tests of the live feed (FEAT-CAMPAIGN-SITAC-REALTIME): the lease, the tables kept in memory, the routes.

The mission's side is VEAF-Mission-Creation-Tools' ``veafCampaign`` (``campaignLivePlayers``, ``campaignLiveUnits``,
``campaignRefresh``); here the tables are handed to ``LiveFeed`` as the listener would.
"""
import asyncio
import shutil
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

pytest.importorskip("lupa")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from plugins.campaign import live, reader  # noqa: E402
from plugins.campaign.service import CampaignService, InstanceInfo, make_router  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "Saves"
GOOD = "Bouclier de l_Oronte"
KEY = "test-key"
HEAD = {"X-API-Key": KEY}
CAMPAIGN = f"inst1@{GOOD}"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def player(name="Zip"):
    return {"name": "Viper 1-1", "playerName": name, "coalition": "blue", "unitType": "F-16C_50",
            "latitude": 36.5, "longitude": 37.0, "altitude": 3000, "pressure_altitude": 3090.4, "heading": 90,
            "speed": 200}


def unit(name):
    return {"name": name, "side": "red", "kind": "garrison", "type": "T-72B", "group": "G", "lat": 36, "lon": 37,
            "mgrs": "37S BV 12345 67890", "zone": "Anadan", "detected": True}


def batch(number, first, names, last, total=None):
    return {"pass": number, "first": first, "count": len(names), "total": total or 0, "last": last,
            "units": [unit(n) for n in names]}


# ------------------------------------------------------------------------------ LiveFeed


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def feed(clock):
    return live.LiveFeed(clock)


def test_without_a_lease_nothing_is_served(feed):
    feed.on_players("inst1", {"players": [player()]})
    view = feed.view("inst1")
    assert view["players"] == [] and view["units"] == [] and view["lease_seconds_left"] == 0


def test_a_lease_serves_the_last_players_with_their_age(feed, clock):
    feed.open_lease("inst1", 60)
    feed.on_players("inst1", {"players": [player("Old")]})
    clock.now += 1
    feed.on_players("inst1", {"players": [player()]})
    clock.now += 0.5
    view = feed.view("inst1")
    assert [p["playerName"] for p in view["players"]] == ["Zip"]
    assert view["players_age_seconds"] == 0.5
    assert view["lease_seconds_left"] == 58.5


def test_the_lease_runs_out(feed, clock):
    feed.open_lease("inst1", 60)
    feed.on_players("inst1", {"players": [player()]})
    clock.now += 60
    assert feed.view("inst1")["players"] == []
    feed.open_lease("inst1", 60)  # renewed: what arrived during the last lease is served again
    assert feed.view("inst1")["players"] != []


def test_a_table_older_than_the_lease_is_not_served(feed, clock):
    feed.open_lease("inst1", 60)
    feed.on_players("inst1", {"players": [player()]})
    clock.now += 61
    feed.open_lease("inst1", 60)
    assert feed.view("inst1")["players"] == []


def test_units_are_served_once_their_pass_is_complete(feed, clock):
    feed.open_lease("inst1", 60)
    feed.on_units("inst1", batch(1, 1, ["a", "b"], False, 3))
    assert feed.view("inst1")["units"] == []
    feed.on_units("inst1", batch(1, 3, ["c"], True, 3))
    view = feed.view("inst1")
    assert [u["name"] for u in view["units"]] == ["a", "b", "c"]
    assert view["units_pass"] == 1
    # the next pass under way: the complete one stays served
    feed.on_units("inst1", batch(2, 1, ["a"], False, 3))
    assert [u["name"] for u in feed.view("inst1")["units"]] == ["a", "b", "c"]


def test_a_pass_cut_short_is_dropped(feed):
    feed.open_lease("inst1", 60)
    feed.on_units("inst1", batch(1, 1, ["a", "b"], False, 4))
    feed.on_units("inst1", batch(2, 1, ["x"], True, 1))  # pass 1 never ended
    assert [u["name"] for u in feed.view("inst1")["units"]] == ["x"]


def test_a_mission_started_again_restarts_its_passes(feed):
    feed.open_lease("inst1", 60)
    feed.on_units("inst1", batch(1, 1, ["a", "b"], False, 4))
    feed.on_units("inst1", batch(1, 1, ["new"], True, 1))  # pass 1 of the new mission
    assert [u["name"] for u in feed.view("inst1")["units"]] == ["new"]


def test_instances_are_kept_apart(feed):
    feed.open_lease("inst1", 60)
    feed.on_players("inst2", {"players": [player()]})
    assert feed.view("inst1")["players"] == []
    assert feed.view("inst2")["players"] == []  # no lease there


def test_a_refresh_is_counted_with_its_captures(feed):
    assert feed.view("inst1")["refresh"]["seq"] == 0
    feed.on_refresh("inst1", {"captures": [{"zone": "Tal Rifaat", "side": "blue"}]})
    refresh = feed.view("inst1")["refresh"]
    assert refresh["seq"] == 1 and refresh["captures"] == [{"zone": "Tal Rifaat", "side": "blue"}]


@pytest.mark.parametrize(("asked", "lease"), [(None, 60), ("junk", 60), (0, 1), (30, 30), (100000, 300)])
def test_the_lease_asked_is_bounded(asked, lease):
    assert live.lease_seconds(asked) == lease


# ------------------------------------------------------------------------------ routes


class FakeVerifier:
    """403 without the key; ``scheme`` stamps the request as the real verifier does."""

    def __init__(self):
        self.scheme = "api_key"

    def legacy_dependency(self, *, path):
        async def auth(request: Request):
            if self.scheme == "none":
                request.state.auth_scheme = "none"
                return
            if request.headers.get("X-API-Key") != KEY:
                raise HTTPException(status_code=403, detail="Forbidden")
            request.state.auth_scheme = self.scheme
        return auth


class World:
    def __init__(self, root: Path):
        self.root = root
        self.status = "Running"
        self.sent: list[tuple[str, int]] = []
        self.send_ok = True
        saves = root / "inst1" / "Missions" / "Saves"
        shutil.copytree(FIXTURES, saves, copy_function=shutil.copy)

    def instances(self):
        return [InstanceInfo("inst1", str(self.root / "inst1" / "Missions"), "My Server One", self.status)]

    async def send_lease(self, instance, seconds, weather_wanted=None):
        self.sent.append((instance, seconds))
        return self.send_ok


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def verifier():
    return FakeVerifier()


@pytest.fixture
def service(world, clock):
    return CampaignService(world.instances, lambda: {}, world.send_lease, live.LiveFeed(clock))


@pytest.fixture
def client(service, verifier):
    app = FastAPI()
    app.include_router(make_router(service, verifier, "/serverapi"))
    return TestClient(app)


def lease(client, **params):
    return client.post("/serverapi/campaign/live/lease", params={"key": CAMPAIGN, **params}, headers=HEAD)


def test_the_lease_is_passed_on_to_the_mission(client, world):
    r = lease(client, seconds=45)
    assert r.status_code == 200
    assert r.json() == {"key": CAMPAIGN, "lease_seconds": 45}
    assert world.sent == [("inst1", 45)]


def test_the_lease_defaults_to_a_minute(client, world):
    assert lease(client).status_code == 200
    assert world.sent == [("inst1", 60)]


@pytest.mark.parametrize("seconds", [0, 301, "x"])
def test_a_bad_lease_is_422(client, world, seconds):
    assert lease(client, seconds=seconds).status_code == 422
    assert world.sent == []


def test_no_lease_while_the_server_is_down(client, world):
    world.status = "Shutdown"
    r = lease(client)
    assert r.status_code == 409 and r.json()["reason"] == "server_not_running"
    assert world.sent == []


def test_a_lease_that_cannot_be_sent_is_503(client, world, service):
    world.send_ok = False
    assert lease(client).status_code == 503
    assert service.feed.view("inst1")["lease_seconds_left"] == 0


def test_the_live_route_serves_what_arrived_during_the_lease(client, service):
    lease(client)
    service.feed.on_players("inst1", {"players": [player()]})
    r = client.get("/serverapi/campaign/live", params={"key": CAMPAIGN}, headers=HEAD)
    assert r.status_code == 200
    body = r.json()
    assert body["key"] == CAMPAIGN and body["players"][0]["playerName"] == "Zip"
    assert body["lease_seconds_left"] == 60


def test_the_enemy_aircraft_travel_with_the_players(client, service):
    lease(client)
    plane = {"name": "CAP-1", "side": "red", "kind": "aircraft", "type": "MiG-29A", "group": "CAP", "heading": 270}
    service.feed.on_players("inst1", {"players": [player()], "aircraft": [plane]})
    body = client.get("/serverapi/campaign/live", params={"key": CAMPAIGN}, headers=HEAD).json()
    assert body["aircraft"] == [plane]
    service.feed.on_players("inst1", {"players": [player()]})  # a table with none: the last ones are forgotten
    assert client.get("/serverapi/campaign/live", params={"key": CAMPAIGN}, headers=HEAD).json()["aircraft"] == []


def test_the_live_route_is_empty_without_a_lease(client, service):
    service.feed.on_players("inst1", {"players": [player()]})
    body = client.get("/serverapi/campaign/live", params={"key": CAMPAIGN}, headers=HEAD).json()
    assert body["players"] == [] and body["units"] == [] and body["aircraft"] == []


@pytest.mark.parametrize("path", ["/serverapi/campaign/live", "/serverapi/campaign/live/lease"])
def test_no_key_is_403(client, path):
    method = client.post if path.endswith("lease") else client.get
    assert method(path, params={"key": CAMPAIGN}).status_code == 403


@pytest.mark.parametrize("path", ["/serverapi/campaign/live", "/serverapi/campaign/live/lease"])
def test_a_route_left_open_to_anyone_still_refuses(client, verifier, world, path):
    verifier.scheme = "none"
    method = client.post if path.endswith("lease") else client.get
    assert method(path, params={"key": CAMPAIGN}).status_code == 403
    assert world.sent == []


def test_an_unknown_campaign_is_404(client, world):
    assert lease(client, key="inst1@Nowhere").status_code == 404
    assert world.sent == []


def test_a_refresh_reads_the_instances_campaigns_at_once(service, world):
    calls = []
    original = service.reader.read

    async def read(path):
        calls.append(path)
        return await original(path)

    service.reader.read = read
    asyncio.run(service.refreshed("inst1", {"captures": [{"zone": "Tal Rifaat", "side": "blue"}]}))
    assert calls and all(p.parent.parent == world.root / "inst1" / "Missions" / "Saves" for p in calls)
    assert service.feed.view("inst1")["refresh"]["seq"] == 1


# ------------------------------------------------------------------------------ the advanced live table (controller)


def live_get(client, **params):
    return client.get("/serverapi/campaign/live", params={"key": CAMPAIGN, **params}, headers=HEAD)


def plane(name, side="red", detected=None):
    entry = {"name": name, "side": side, "kind": "aircraft", "type": "MiG-29A", "group": "CAP", "lat": 36, "lon": 37,
             "mgrs": "37S BV 1 2", "zone": "Anadan", "altitude": 6000, "pressure_altitude": 6120.5, "heading": 270, "speed": 220,
             "secret": 1}
    if detected is not None:
        entry["detected"] = detected
    return entry


def test_the_advanced_live_table_keeps_only_the_detected_enemy_aircraft(client, service):
    lease(client, view="advanced")
    service.feed.on_players("inst1", {"players": [player()], "aircraft": [
        plane("seen", detected=True), plane("unseen", detected=False), plane("untagged"),
        plane("ours", side="blue", detected=False)]})
    body = live_get(client, view="advanced").json()
    assert [a["name"] for a in body["aircraft"]] == ["seen", "ours"]
    assert body["aircraft"][0] == {
        "group_id" if k == "group" else k: v for k, v in plane("seen", detected=True).items() if k != "secret"}


def test_the_advanced_live_table_keeps_the_players_of_both_sides_whitelisted(client, service):
    # as the public and advanced views of the save do: the enemy's human pilots are public already
    lease(client)
    enemy = {**player("Red"), "coalition": "red"}
    service.feed.on_players("inst1", {"players": [{**player(), "extra": 1}, enemy]})
    body = live_get(client, view="advanced").json()
    assert body["players"] == [player(), enemy]


@pytest.mark.parametrize("view", ["advanced", "full"])
def test_the_live_route_says_which_view_it_served(client, view):
    assert live_get(client, view=view).json()["view"] == view
    assert live_get(client).json()["view"] == "full"


def test_the_advanced_live_table_keeps_our_ground_units_and_the_detected_enemy_ones(client, service):
    lease(client)
    ours = {**unit("ours"), "side": "blue", "detected": False}
    hidden = {**unit("hidden"), "detected": False}
    service.feed.on_units("inst1", {"pass": 1, "first": 1, "count": 3, "total": 3, "last": True,
                                    "units": [unit("seen"), hidden, ours]})
    body = live_get(client, view="advanced").json()
    assert [u["name"] for u in body["units"]] == ["seen", "ours"]
    assert body["units"][0]["detected"] is True


def test_the_full_live_table_is_still_whole(client, service):
    lease(client)
    service.feed.on_players("inst1", {"players": [player()], "aircraft": [plane("unseen", detected=False)]})
    assert live_get(client).json()["aircraft"] == [plane("unseen", detected=False)]
    assert live_get(client, view="full").json()["aircraft"] == [plane("unseen", detected=False)]


def test_the_public_view_has_no_live_table(client, world):
    assert live_get(client, view="public").status_code == 422
    assert lease(client, view="public").status_code == 422
    assert world.sent == []


# ------------------------------------------------------------- the controller's scope (FEAT-CAMPAIGN-SITAC-CONTROLLER B)


WEAPONS = [{"name": "AIM-120C", "count": 4, "kind": "missile", "secret": 1}, {"name": "GBU-12", "count": 2, "kind": "bomb"}]


def test_the_advanced_live_table_gives_our_pilots_fuel_and_weapons_and_never_the_enemys(client, service):
    lease(client, view="advanced")
    ours = {**player(), "fuel": 0.42, "weapons": WEAPONS}
    # VMCT never sends them for an enemy pilot: the cut drops them anyway
    enemy = {**player("Red"), "coalition": "red", "fuel": 0.9, "weapons": WEAPONS}
    service.feed.on_players("inst1", {"players": [ours, enemy]})
    body = live_get(client, view="advanced").json()
    assert body["players"][0]["fuel"] == 0.42
    assert body["players"][0]["weapons"] == [{"name": "AIM-120C", "count": 4, "kind": "missile"},
                                             {"name": "GBU-12", "count": 2, "kind": "bomb"}]
    assert "fuel" not in body["players"][1] and "weapons" not in body["players"][1]
    full = live_get(client, view="full").json()
    assert full["players"][0]["weapons"] == WEAPONS


def test_the_advanced_live_ground_units_carry_heading_speed_and_threat(client, service):
    lease(client, view="advanced")
    sam = {**unit("sam"), "kind": "garrison", "type": "Kub 2P25 ln", "heading": 87.5, "speed": 0, "threat": 24000}
    convoy = {**unit("truck"), "kind": "convoy", "heading": 12.0, "speed": 9.5}
    service.feed.on_units("inst1", {"pass": 1, "first": 1, "count": 2, "total": 2, "last": True, "units": [sam, convoy]})
    body = live_get(client, view="advanced").json()
    assert (body["units"][0]["heading"], body["units"][0]["speed"], body["units"][0]["threat"]) == (87.5, 0, 24000)
    assert (body["units"][1]["heading"], body["units"][1]["speed"]) == (12.0, 9.5)


# ------------------------------------------------------------------------------ weapons in flight (FEAT-CAMPAIGN-SITAC-WEAPONS)


def weapon(number=1, side="blue"):
    return {"id": number, "type": "AGM_88", "name": "AGM-88C HARM", "category": "missile", "shooter": "Zip",
            "shooterType": "F-16C_50", "side": side, "count": 1, "latitude": 36.5, "longitude": 37.0,
            "altitude": 6000, "heading": 90, "speed": 600}


def test_the_weapons_in_flight_travel_with_the_players(feed, clock):
    feed.open_lease("inst1", 60)
    feed.on_players("inst1", {"players": [player()], "weapons": [weapon(1), weapon(2, "red")]})
    assert feed.view("inst1")["weapons"] == [weapon(1), weapon(2, "red")]
    feed.on_players("inst1", {"players": [player()]})  # a table with none: the last ones are forgotten
    assert feed.view("inst1")["weapons"] == []


def test_without_a_lease_no_weapon_is_served(feed, clock):
    feed.on_players("inst1", {"players": [player()], "weapons": [weapon()]})
    assert feed.view("inst1")["weapons"] == []
    feed.open_lease("inst1", 60)
    feed.on_players("inst1", {"players": [player()], "weapons": [weapon()]})
    clock.now += 61
    assert feed.view("inst1")["weapons"] == []


def test_odd_weapons_are_an_empty_list(feed):
    feed.open_lease("inst1", 60)
    feed.on_players("inst1", {"players": [player()], "weapons": "junk"})
    assert feed.view("inst1")["weapons"] == []


def test_the_game_master_sees_every_weapon_in_flight(client, service):
    lease(client)
    service.feed.on_players("inst1", {"players": [player()], "weapons": [weapon(1), weapon(2, "red")]})
    assert live_get(client).json()["weapons"] == [weapon(1), weapon(2, "red")]
    assert live_get(client, view="full").json()["weapons"] == [weapon(1), weapon(2, "red")]


def test_the_controller_sees_his_sides_weapons_in_flight_alone(client, service):
    # his side's only (David, 2026-12-16): an enemy shot, or one of no known side, would give away what he cannot see
    lease(client, view="advanced")
    nobody = {k: v for k, v in weapon(3).items() if k != "side"}
    ours = {**weapon(1), "target": {"type": "Kub 1S91 str", "side": "red"}}
    service.feed.on_players("inst1", {"players": [player()],
                                      "weapons": [ours, weapon(2, "red"), nobody, weapon(4, "neutral"), "junk"]})
    # the keys listed only: what it is aimed at stays in the bot
    assert live_get(client, view="advanced").json()["weapons"] == [weapon(1)]


@pytest.mark.parametrize("own, kept", [("blue", [1]), ("red", [2])])
def test_the_weapons_are_cut_for_either_side(own, kept):
    tables = {"weapons": [weapon(1), weapon(2, "red")]}
    assert [w["id"] for w in reader.live_view_of(tables, "advanced", own)["weapons"]] == kept
    assert reader.live_view_of(tables, "full", own)["weapons"] == tables["weapons"]


@pytest.mark.parametrize("weapons", [None, "junk", {}])
def test_odd_weapons_are_none_for_the_controller(weapons):
    assert reader.live_view_of({"weapons": weapons}, "advanced", "blue")["weapons"] == []
