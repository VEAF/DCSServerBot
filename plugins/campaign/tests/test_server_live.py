"""Tests of the live feed of any VMCT mission (VMCT FEAT-SITAC-LIVE-ANY-MISSION): the lease, the live table, the
website's actions and DCS's point, asked by the server rather than by a campaign.

The mission's side is VEAF-Mission-Creation-Tools' ``veafLive``: outside a campaign it sends both sides' units, each
with ``detected = {blue, red}``, and every player's fuel and weapons; the bot cuts them for the side asked.
"""
import asyncio
import shutil
import sys
import types
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

pytest.importorskip("lupa")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from plugins.campaign import actions, live, reader, slots  # noqa: E402
from plugins.campaign.service import CampaignService, InstanceInfo, make_router  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "Saves"
GOOD = "Bouclier de l_Oronte"
KEY = "test-key"
HEAD = {"X-API-Key": KEY}
SERVER = "VEAF Open Training"


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeVerifier:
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
    """A campaign's instance (inst1) and an Open Training's (inst2, no campaign on disk)."""

    def __init__(self, root: Path):
        self.root = root
        self.status = "Running"
        self.config: dict = {"actions": {"per_minute": 5}, "point": {"per_minute": 5}}
        self.leases: list[tuple[str, int]] = []
        self.weather_asked: list[bool | None] = []
        self.sent: list[tuple[str, dict]] = []
        self.asked: list[tuple[str, float, float]] = []
        self.slots: dict[str, str] = {}
        self.service: CampaignService | None = None
        shutil.copytree(FIXTURES, root / "inst1" / "Missions" / "Saves", copy_function=shutil.copy)
        (root / "inst2" / "Missions").mkdir(parents=True)

    def instances(self):
        return [
            InstanceInfo("inst1", str(self.root / "inst1" / "Missions"), "My Server One", "Running"),
            InstanceInfo("inst2", str(self.root / "inst2" / "Missions"), SERVER, self.status, private=True),
        ]

    async def send_lease(self, instance, seconds, weather_wanted=None):
        self.leases.append((instance, seconds))
        self.weather_asked.append(weather_wanted)
        return True

    async def send_action(self, instance, request):
        self.sent.append((instance, request))
        asyncio.get_running_loop().call_soon(
            self.service.answers.answer, {"command": "campaignActionResult", "id": request["id"], "ok": True})
        return True

    async def ask_point(self, instance, lat, lon):
        self.asked.append((instance, lat, lon))
        return {"theatre": "Caucasus", "inside": True, "elevation": 12.4, "mgrs": "37T GG 12345 67890",
                "lat": lat, "lon": lon}


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def wall():
    return Clock(1_765_000_000.0)


@pytest.fixture
def service(world, clock, wall):
    service = CampaignService(world.instances, lambda: world.config, world.send_lease, live.LiveFeed(clock, wall),
                              send_action=world.send_action, limiter=actions.RateLimiter(Clock()),
                              answer_seconds=0.5, ask_point=world.ask_point, point_limiter=actions.RateLimiter(Clock()),
                              slots=lambda instance: world.slots if instance == "inst2" else {})
    world.service = service
    return service


@pytest.fixture
def verifier():
    return FakeVerifier()


@pytest.fixture
def client(service, verifier):
    app = FastAPI()
    app.include_router(make_router(service, verifier, "/serverapi"))
    return TestClient(app)


def pilot(name, side, **extra):
    return {"name": f"{name}-unit", "playerName": name, "coalition": side, "unitType": "F-16C_50", "latitude": 42.0,
            "longitude": 41.0, "altitude": 3000, "heading": 90, "speed": 200, "fuel": 0.5,
            "weapons": [{"name": "AIM-120C", "count": 4, "kind": "missile"}], **extra}


def ground(name, side, blue, red):
    return {"name": name, "side": side, "kind": "ground", "type": "T-72B", "role": "armor", "group": "G", "lat": 42,
            "lon": 41, "mgrs": "37T GG 1 2", "detected": {"blue": blue, "red": red}}


def feed_ot(service):
    service.feed.on_players("inst2", {"players": [pilot("Zip", "blue"), pilot("Bob", "red")],
                                      "aircraft": [dict(ground("Bandit-1", "red", True, True), kind="aircraft")],
                                      "weapons": [{"name": "AIM-120C", "side": "blue"}, {"name": "R-77", "side": "red"}],
                                      "started": 1_764_999_000})
    service.feed.on_units("inst2", {"pass": 1, "first": 1, "last": True, "units": [
        ground("Blue-1", "blue", True, False), ground("Red-seen", "red", True, True),
        ground("Red-hidden", "red", False, True)]})


def get_live(client, **params):
    return client.get("/serverapi/campaign/live", params={"server": SERVER, **params}, headers=HEAD)


# ------------------------------------------------------------------------------ the lease


@pytest.mark.parametrize("server", [SERVER, "inst2"])
def test_a_lease_is_asked_by_the_server_or_its_instance(client, world, server):
    r = client.post("/serverapi/campaign/live/lease", params={"server": server, "seconds": 45}, headers=HEAD)
    assert r.status_code == 200
    assert r.json() == {"key": None, "server": SERVER, "lease_seconds": 45}
    assert world.leases == [("inst2", 45)]


def test_an_unknown_server_is_404(client, world):
    r = client.post("/serverapi/campaign/live/lease", params={"server": "Nope"}, headers=HEAD)
    assert r.status_code == 404 and r.json()["reason"] == "unknown_server"
    assert world.leases == []


def test_no_lease_while_the_server_is_down(client, world):
    world.status = "Shutdown"
    r = client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    assert r.status_code == 409 and r.json()["reason"] == "server_not_running"


def test_a_server_outside_the_configured_instances_is_unknown(client, world):
    world.config["instances"] = ["inst1"]
    assert get_live(client).status_code == 404


def test_no_credential_no_live_table(client, verifier):
    verifier.scheme = "none"
    assert get_live(client).status_code == 403


# ------------------------------------------------------------------------------ the live table


def test_the_full_table_holds_every_unit_detected_as_the_side_asked_sees_it(client, service):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    feed_ot(service)
    body = get_live(client, side="red").json()
    assert body["server"] == SERVER and body["key"] is None and body["view"] == "full" and body["side"] == "red"
    assert {u["name"]: u["detected"] for u in body["units"]} == {"Blue-1": False, "Red-seen": True, "Red-hidden": True}
    assert [w["name"] for w in body["weapons"]] == ["AIM-120C", "R-77"]
    assert body["started"] == 1_764_999_000


def test_the_advanced_table_is_cut_for_the_side_asked(client, service):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    feed_ot(service)
    body = get_live(client, view="advanced", side="red").json()
    assert sorted(u["name"] for u in body["units"]) == ["Red-hidden", "Red-seen"]
    assert all(u["detected"] is True for u in body["units"])
    assert [a["name"] for a in body["aircraft"]] == ["Bandit-1"]
    assert [w["name"] for w in body["weapons"]] == ["R-77"]
    by_name = {p["playerName"]: p for p in body["players"]}
    assert "fuel" in by_name["Bob"] and "fuel" not in by_name["Zip"]


def test_the_side_defaults_to_blue(client, service):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    feed_ot(service)
    body = get_live(client, view="advanced").json()
    assert body["side"] == "blue"
    assert sorted(u["name"] for u in body["units"]) == ["Blue-1", "Red-seen"]


def test_a_campaign_asked_by_server_is_cut_for_its_players_side(client, service):
    # GIVEN a campaign's mission, whose players fly red: it says so, and its ``detected`` is red's
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    service.feed.on_players("inst2", {"players": [pilot("Zip", "blue"), pilot("Bob", "red")], "side": "red"})
    service.feed.on_units("inst2", {"pass": 1, "first": 1, "last": True, "units": [
        dict(ground("Blue-seen", "blue", 0, 0), detected=True), dict(ground("Blue-hidden", "blue", 0, 0), detected=False),
        dict(ground("Red-1", "red", 0, 0), detected=False)]})

    # WHEN the website asks by server, for the blue side
    body = get_live(client, view="advanced", side="blue").json()

    # THEN the cut is red's, as by the campaign's key: no hidden enemy, no blue pilot's fuel
    assert body["side"] == "red"
    assert sorted(u["name"] for u in body["units"]) == ["Blue-seen", "Red-1"]
    assert "fuel" not in {p["playerName"]: p for p in body["players"]}["Zip"]


def test_a_bad_side_is_422(client):
    assert get_live(client, side="green").status_code == 422


def test_a_campaign_keeps_its_own_players_side(client, service):
    # a campaign's mission sends ``detected`` as a boolean, for the players' side read from its save
    client.post("/serverapi/campaign/live/lease", params={"key": f"inst1@{GOOD}"}, headers=HEAD)
    service.feed.on_units("inst1", {"pass": 1, "first": 1, "last": True,
                                    "units": [dict(ground("Red-1", "red", 0, 0), detected=True)]})
    body = client.get("/serverapi/campaign/live", params={"key": f"inst1@{GOOD}", "view": "advanced", "side": "red"},
                      headers=HEAD).json()
    assert body["key"] == f"inst1@{GOOD}" and [u["detected"] for u in body["units"]] == [True]


def test_the_mission_run_started_when_its_mission_loaded_without_os(client, service, wall):
    # the run's start keys the website's contact cards, an integer there: whole seconds
    wall.now = 1_765_000_000.7
    service.feed.on_mission_load("inst2")
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    service.feed.on_players("inst2", {"players": [pilot("Zip", "blue")]})
    started = get_live(client).json()["started"]
    assert started == 1_765_000_000 and isinstance(started, int)


def test_a_mission_loaded_forgets_the_last_one(client, service):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    feed_ot(service)
    service.feed.on_mission_load("inst2")
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    body = get_live(client).json()
    assert body["players"] == [] and body["units"] == [] and body["received"] is False


def test_the_table_says_whether_the_mission_sends_a_feed(client, service):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    assert get_live(client).json()["received"] is False
    service.feed.on_players("inst2", {"players": []})
    assert get_live(client).json()["received"] is True


def test_the_known_entries_read_a_detected_by_side():
    units = [ground("A", "red", True, False), ground("B", "red", False, True), {"side": "red", "detected": True}]
    assert [u.get("name") for u in reader._known(units, "blue")] == ["A", None]


# ------------------------------------------------------------------------------ the bullseye (VMCT FEAT-SITAC-LIVE-GAPS)


BULLSEYE = {"blue": {"latitude": 42.5, "longitude": 41.2}, "red": {"latitude": 41.9, "longitude": 41.3}}


def lease_and_bullseye(client, service, bullseye):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    feed_ot(service)
    service.feed.on_airfields("inst2", {"airfields": [], "bullseye": bullseye})


@pytest.mark.parametrize("side, other", [("blue", "red"), ("red", "blue")])
def test_a_reader_gets_his_sides_bullseye_and_never_the_others(client, service, side, other):
    lease_and_bullseye(client, service, BULLSEYE)
    r = get_live(client, view="advanced", side=side)
    assert r.json()["bullseye"] == {side: BULLSEYE[side]}
    assert str(BULLSEYE[other]["latitude"]) not in r.text


def test_the_game_master_gets_both_bullseyes_whatever_the_side(client, service):
    lease_and_bullseye(client, service, BULLSEYE)
    for side in ("blue", "red"):
        assert get_live(client, side=side).json()["bullseye"] == BULLSEYE


def test_a_mission_that_sends_no_bullseye_answers_as_before(client, service):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    feed_ot(service)
    service.feed.on_airfields("inst2", {"airfields": [{"id": 1, "name": "Batumi", "side": "blue"}]})
    for view in ("full", "advanced"):
        assert "bullseye" not in get_live(client, view=view).json()


def test_a_side_without_a_bullseye_gets_none_not_the_others(client, service):
    lease_and_bullseye(client, service, {"red": BULLSEYE["red"]})
    r = get_live(client, view="advanced", side="blue")
    assert "bullseye" not in r.json() and "41.9" not in r.text


def test_no_lease_no_bullseye(client, service, clock):
    lease_and_bullseye(client, service, BULLSEYE)
    clock.now += 1000
    assert "bullseye" not in get_live(client).json()


@pytest.mark.parametrize("odd", ["junk", [], {}, {"blue": "here"}, {"blue": {"latitude": "42", "longitude": 41}},
                                 {"blue": {"latitude": True, "longitude": 41}}, {"green": {"latitude": 1, "longitude": 2}}])
def test_an_odd_bullseye_is_none(client, service, odd):
    lease_and_bullseye(client, service, odd)
    assert "bullseye" not in get_live(client).json()


def test_a_bullseye_leaves_with_its_place_alone(client, service):
    lease_and_bullseye(client, service, {"blue": {**BULLSEYE["blue"], "secret": 1}})
    assert get_live(client).json()["bullseye"] == {"blue": BULLSEYE["blue"]}


def test_a_weapon_without_a_side_stays_in_the_bot(client, service):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    service.feed.on_players("inst2", {"players": [], "weapons": [{"name": "AIM-120C", "side": "blue"}, {"name": "KAB-500"}]})
    assert [w["name"] for w in get_live(client, view="advanced", side="blue").json()["weapons"]] == ["AIM-120C"]
    assert get_live(client, view="advanced", side="red").json()["weapons"] == []


# ------------------------------------------------------------------------------ the sides of the slots


ZIP, BOB = "a" * 32, "b" * 32


def test_the_slots_give_the_side_of_each_player_by_ucid_when_asked(client, world):
    # GIVEN a pilot in a blue slot and one in a red slot, and no lease
    world.slots = {ZIP: "blue", BOB: "red"}

    # WHEN the website asks for the slots with the live table
    body = get_live(client, view="advanced", slots="true").json()

    # THEN
    assert body["slots"] == {ZIP: "blue", BOB: "red"} and body["side"] == "blue"


def test_a_slot_change_shows_at_the_next_read(client, world):
    world.slots = {ZIP: "blue"}
    assert get_live(client, slots="true").json()["slots"] == {ZIP: "blue"}
    world.slots = {ZIP: "red"}
    assert get_live(client, slots="true").json()["slots"] == {ZIP: "red"}
    world.slots = {}
    assert get_live(client, slots="true").json()["slots"] == {}


def test_no_ucid_leaves_unless_asked(client, world, service):
    # a website that does not know the slots hands the whole answer to the browser
    world.slots = {ZIP: "blue"}
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    feed_ot(service)
    for params in ({}, {"view": "advanced"}, {"slots": "false"}):
        r = get_live(client, **params)
        assert "slots" not in r.json() and ZIP not in r.text


def test_a_campaign_gives_no_slot_side(client, world, service):
    # its map follows its players' side, whatever slot a player holds; by its key or by its server
    world.slots = {ZIP: "blue"}
    service.feed.on_players("inst2", {"players": [], "side": "red"})
    body = get_live(client, slots="true").json()
    assert body["side"] == "red" and body["slots"] == {}
    by_key = client.get("/serverapi/campaign/live", params={"key": f"inst1@{GOOD}", "slots": "true"}, headers=HEAD)
    assert by_key.status_code == 200 and by_key.json().get("slots", {}) == {}


class Player:
    def __init__(self, ucid, side, slot=12, unit_type="F-16C_50", sub_slot=0):
        self.ucid, self.slot, self.unit_type, self.sub_slot = ucid, slot, unit_type, sub_slot
        self.side = types.SimpleNamespace(name=side)


@pytest.mark.parametrize("crew_side", ["NEUTRAL", "RED"])
def test_a_crew_member_flies_for_his_pilot_s_side(crew_side):
    # DCS may give the side 0 to whoever takes the second seat of a multicrew aircraft
    rio = Player(ZIP, crew_side, slot=12, sub_slot=1)
    assert slots.by_ucid([rio, Player(BOB, "RED", slot=12)]) == {ZIP: "red", BOB: "red"}
    assert slots.by_ucid([Player(ZIP, "NEUTRAL", slot=12, sub_slot=1), Player(BOB, "RED", slot=13)]) == {BOB: "red"}


@pytest.mark.parametrize(("player", "side"), [
    (Player(ZIP, "BLUE"), "blue"),
    (Player(ZIP, "RED"), "red"),
    (Player(ZIP, "NEUTRAL"), None),
    (Player(ZIP, "UNKNOWN"), None),
    # a side picked and no slot yet, or back to the spectators (``onPlayerChangeCoalition``, ``change_slot``)
    (Player(ZIP, "RED", slot=-1, unit_type="?"), None),
    # a Combined Arms slot has no unit: the hook gives it the slot -1 and its own type
    (Player(ZIP, "RED", slot=-1, unit_type="artillery_commander"), "red"),
    (Player(ZIP, "BLUE", slot=-1, unit_type="forward_observer"), "blue"),
])
def test_the_side_is_the_slot_held_s(player, side):
    assert slots.by_ucid([player]) == ({ZIP: side} if side else {})


# ------------------------------------------------------------------------------ the actions and the point


def test_an_action_is_asked_by_the_server_for_a_side(client, world):
    r = client.post("/serverapi/campaign/action", params={"server": SERVER, "user": "Zip", "role": "game_master"},
                    json={"kind": "marker", "lat": 42, "lon": 41, "text": "_spawn group, name sa6", "side": "red"},
                    headers=HEAD)
    assert r.status_code == 200
    body = r.json()
    assert body["key"] is None and body["server"] == SERVER and body["ok"] is True
    instance, request = world.sent[0]
    assert instance == "inst2" and request["side"] == "red" and request["level"] == 90


def test_a_bad_side_of_an_action_is_422(client, world):
    r = client.post("/serverapi/campaign/action", params={"server": SERVER, "user": "Zip", "role": "game_master"},
                    json={"kind": "marker", "lat": 42, "lon": 41, "text": "_mark", "side": "green"}, headers=HEAD)
    assert r.status_code == 422 and world.sent == []


def test_an_action_needs_a_campaign_or_a_server(client):
    r = client.post("/serverapi/campaign/action", params={"user": "Zip", "role": "game_master"},
                    json={"kind": "marker", "lat": 42, "lon": 41, "text": "_mark"}, headers=HEAD)
    assert r.status_code == 422


def test_a_point_is_asked_by_the_server_on_its_own_map(client, world):
    r = client.get("/serverapi/campaign/point", headers=HEAD,
                   params={"server": SERVER, "user": "Zip", "role": "pilot", "lat": 42.0, "lon": 41.0})
    assert r.status_code == 200
    body = r.json()
    assert body["key"] is None and body["server"] == SERVER and body["mgrs"] == "37T GG 12345 67890"
    assert world.asked == [("inst2", 42.0, 41.0)]


# ------------------------------------------------------------------------------ the weather (VMCT FEAT-SITAC-LIVE-WEATHER)


MISSION_WEATHER = {"qnh_hpa": 1013, "qnh_inhg": 29.92, "temperature_c": 15, "wind_from_true": 270, "wind_from_mag": 264,
                   "wind_kt": 12, "wind_mps": 6, "calm": False, "visibility_m": 10000,
                   "clouds": {"coverage": "BKN", "base_ft": 7500}}
BATUMI_WEATHER = {"qnh_hpa": 1013, "qnh_inhg": 29.92, "qfe_hpa": 1012, "qfe_inhg": 29.88, "temperature_c": 15,
                  "wind_from_true": 270, "wind_from_mag": 264, "wind_kt": 12, "wind_mps": 6, "calm": False,
                  "runway": "31", "clouds": {"coverage": "BKN", "base_ft": 7000}}
AIRFIELDS = [{"id": 22, "name": "Batumi", "side": "blue"}, {"id": 18, "name": "Kobuleti", "side": "red"}]


def lease_and_weather(client, service, weather=None, airfields=None):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    feed_ot(service)
    service.feed.on_airfields("inst2", {"airfields": AIRFIELDS})
    service.feed.on_weather("inst2", {
        "weather": MISSION_WEATHER if weather is None else weather,
        "airfields": [{"id": 22, "weather": BATUMI_WEATHER}, {"id": 18, "weather": BATUMI_WEATHER}]
        if airfields is None else airfields})


@pytest.mark.parametrize("view, side", [("full", "blue"), ("full", "red"), ("advanced", "blue"), ("advanced", "red")])
def test_the_weather_leaves_in_every_view_and_for_both_sides(client, service, view, side):
    lease_and_weather(client, service)
    body = get_live(client, view=view, side=side).json()
    assert body["weather"] == MISSION_WEATHER
    assert body["airfields_weather"] == [{"id": 22, "weather": BATUMI_WEATHER}, {"id": 18, "weather": BATUMI_WEATHER}]


def test_an_enemy_airfields_weather_is_kept_while_its_side_stays_cut(client, service):
    lease_and_weather(client, service)
    body = get_live(client, view="advanced", side="blue").json()
    assert body["airfields"] == [{"id": 22, "name": "Batumi", "side": "blue"}]
    assert {a["id"] for a in body["airfields_weather"]} == {22, 18}


def test_a_key_the_mission_adds_later_stays_home(client, service):
    lease_and_weather(client, service,
                      weather={**MISSION_WEATHER, "secret": 1, "clouds": {"coverage": "FEW", "base_ft": 3000, "x": 2}},
                      airfields=[{"id": 22, "weather": {**BATUMI_WEATHER, "secret": 1}, "name": "Batumi"},
                                 {"weather": BATUMI_WEATHER}, "junk"])
    for view in ("full", "advanced"):
        body = get_live(client, view=view).json()
        assert "secret" not in str(body["weather"]) and body["weather"]["clouds"] == {"coverage": "FEW", "base_ft": 3000}
        assert body["airfields_weather"] == [{"id": 22, "weather": BATUMI_WEATHER}]


def test_a_mission_that_sends_no_weather_answers_null(client, service):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    feed_ot(service)
    for view in ("full", "advanced"):
        body = get_live(client, view=view).json()
        assert body["weather"] is None and body["airfields_weather"] is None


def test_no_lease_no_weather(client, service, clock):
    lease_and_weather(client, service)
    clock.now += 1000
    body = get_live(client).json()
    assert body["weather"] is None and body["airfields_weather"] is None


def test_the_lease_asks_for_the_weather_until_the_bot_has_it(client, service, world):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    service.feed.on_weather("inst2", {"weather": MISSION_WEATHER, "airfields": []})
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    assert world.weather_asked == [True, False]


def test_a_mission_loaded_again_is_asked_for_its_weather_again(client, service, world):
    service.feed.on_weather("inst2", {"weather": MISSION_WEATHER, "airfields": []})
    service.mission_loaded("inst2")
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    assert world.weather_asked == [True]


def test_an_odd_weather_message_is_no_weather(client, service):
    lease_and_weather(client, service, weather="junk", airfields={})
    body = get_live(client).json()
    assert body["weather"] is None and body["airfields_weather"] == []


def test_a_bot_restarted_during_the_run_reckons_its_start_from_the_mission_time(client, service, wall):
    # GIVEN a bot that never saw the mission load (it restarted while the mission ran), a mission without ``os``
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)

    # WHEN the first players' table arrives, 3600.4 s of mission time into the run
    wall.now = 1_765_000_000.2
    service.feed.on_players("inst2", {"time": 3600.4, "players": [pilot("Zip", "blue")]})
    started = get_live(client).json()["started"]

    # THEN the run started an hour ago, in whole seconds
    assert started == 1_764_996_400 and isinstance(started, int)

    # AND it does not move with the next tables, whose clocks drift a little against each other
    wall.now = 1_765_000_031.9
    service.feed.on_players("inst2", {"time": 3631.0, "players": [pilot("Zip", "blue")]})
    assert get_live(client).json()["started"] == started


def test_the_start_the_mission_says_wins_over_the_reckoned_one(client, service, wall):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    service.feed.on_players("inst2", {"time": 3600.0, "players": []})
    service.feed.on_players("inst2", {"time": 3601.0, "started": 1_764_000_000, "players": []})
    assert get_live(client).json()["started"] == 1_764_000_000


def test_a_mission_loaded_after_a_restart_starts_from_its_load_again(client, service, wall):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    service.feed.on_players("inst2", {"time": 3600.0, "players": []})
    wall.now = 1_765_000_500.0
    service.feed.on_mission_load("inst2")
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    service.feed.on_players("inst2", {"time": 2.0, "players": []})
    assert get_live(client).json()["started"] == 1_765_000_500


@pytest.mark.parametrize("time", [None, "3600", True, -1, float("nan")])
def test_a_table_without_a_usable_mission_time_reckons_nothing(client, service, time):
    client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD)
    service.feed.on_players("inst2", {"time": time, "players": []})
    assert get_live(client).json()["started"] is None
    # the next good table still gives the start
    service.feed.on_players("inst2", {"time": 10.0, "players": []})
    assert get_live(client).json()["started"] == 1_764_999_990
