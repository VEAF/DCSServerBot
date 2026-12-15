"""DCS's answer for a point of the map (VMCT FEAT-CAMPAIGN-SITAC-ELEVATION 02): the answer read from the hook environment,
and the route, with a fake server that answers as ``dcsbot.campaignPoint`` does."""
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

from plugins.campaign import actions, point  # noqa: E402
from plugins.campaign.service import CampaignService, InstanceInfo, make_router  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "Saves"
GOOD = "Bouclier de l_Oronte"
KEY = "test-key"
HEAD = {"X-API-Key": KEY}
CAMPAIGN = f"inst1@{GOOD}"
#: what the hook environment sends back for Aleppo, as DCS writes it (the fixture's campaign is on Syria)
ALEPPO = {"command": "campaignPoint", "theatre": "Syria", "inside": True, "elevation": 383.62,
          "mgrs": "37 S BV 12345 67890", "lat": 36.18066, "lon": 37.22457}


# ------------------------------------------------------------------------------ the answer


@pytest.mark.parametrize("raw, spelt", [
    ("37 S BV 12345 67890", "37S BV 12345 67890"),
    ("37SBV1234567890", "37S BV 12345 67890"),
    ("37S BV 1234 6789", "37S BV 1234 6789"),
    ("  4q fj 1 2 ", "4Q FJ 1 2"),
    ("not an mgrs", "not an mgrs"),
    ("", None),
    (None, None),
])
def test_the_mgrs_is_spelt_as_in_the_sitac(raw, spelt):
    assert point.mgrs_of(raw) == spelt


def test_the_answer_carries_the_elevation_rounded_as_the_f10_map_and_dcs_s_lat_lon():
    assert point.answer_of(ALEPPO, "Syria") == {"elevation": 384, "mgrs": "37S BV 12345 67890", "latitude": 36.18066,
                                                "longitude": 37.22457, "theatre": "Syria"}


@pytest.mark.parametrize("data, theatre, status, reason", [
    (None, "Syria", 504, "no_answer"),
    ({**ALEPPO, "error": "boom"}, "Syria", 502, "dcs_error"),
    ({**ALEPPO, "theatre": "Caucasus"}, "Syria", 409, "other_theatre"),
    ({**ALEPPO, "theatre": None}, "Syria", 409, "other_theatre"),
    ({**ALEPPO, "inside": False}, "Syria", 422, "outside_theatre"),
    ({k: v for k, v in ALEPPO.items() if k != "elevation"}, "Syria", 504, "no_answer"),
])
def test_an_answer_that_cannot_be_served_is_refused(data, theatre, status, reason):
    with pytest.raises(point.PointRefused) as refused:
        point.answer_of(data, theatre)
    assert (refused.value.status, refused.value.reason) == (status, reason)


def test_without_the_campaign_s_map_the_server_s_own_is_taken():
    assert point.answer_of({**ALEPPO, "theatre": "Caucasus"}, None)["theatre"] == "Caucasus"


@pytest.mark.parametrize("lat, lon", [(91, 37), (36, 181), (float("nan"), 37), (36, float("inf"))])
def test_a_point_off_the_globe_is_refused(lat, lon):
    with pytest.raises(point.PointRefused):
        point.check_lat_lon(lat, lon)


# ------------------------------------------------------------------------------ the route


class Clock:
    def __init__(self):
        self.now = 1000.0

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
    """One running instance whose server answers each point with ``answer``."""

    def __init__(self, root: Path):
        self.root = root
        self.status = "Running"
        self.asked: list[tuple[str, float, float]] = []
        self.answer: dict | None = ALEPPO
        shutil.copytree(FIXTURES, root / "inst1" / "Missions" / "Saves", copy_function=shutil.copy)

    def instances(self):
        return [InstanceInfo("inst1", str(self.root / "inst1" / "Missions"), "My Server One", self.status)]

    async def ask_point(self, instance, lat, lon):
        self.asked.append((instance, lat, lon))
        return self.answer


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def verifier():
    return FakeVerifier()


@pytest.fixture
def client(world, verifier):
    service = CampaignService(world.instances, lambda: {"point": {"per_minute": 2}}, ask_point=world.ask_point,
                              point_limiter=actions.RateLimiter(Clock()))
    world.service = service
    app = FastAPI()
    app.include_router(make_router(service, verifier, "/serverapi"))
    return TestClient(app)


def ask(client, role="pilot", user="Zip", lat=36.18, lon=37.22, headers=HEAD):
    return client.get("/serverapi/campaign/point", headers=headers,
                      params={"key": CAMPAIGN, "user": user, "role": role, "lat": lat, "lon": lon})


def test_the_route_answers_what_dcs_gives(client, world):
    r = ask(client)
    assert r.status_code == 200
    assert r.json() == {"key": CAMPAIGN, "elevation": 384, "mgrs": "37S BV 12345 67890", "latitude": 36.18066,
                        "longitude": 37.22457, "theatre": "Syria"}
    assert world.asked == [("inst1", 36.18, 37.22)]


@pytest.mark.parametrize("role", ["pilot", "controller", "game_master"])
def test_pilots_and_up_get_a_point(client, role):
    assert ask(client, role=role).status_code == 200


@pytest.mark.parametrize("role", ["visitor", "advanced", ""])
def test_a_visitor_gets_no_point_and_the_server_is_not_asked(client, world, role):
    r = ask(client, role=role)
    assert (r.status_code, r.json()["reason"]) == (403, "forbidden")
    assert world.asked == []


def test_no_key_or_a_route_left_open_is_403(client, verifier, world):
    assert ask(client, headers={}).status_code == 403
    verifier.scheme = "none"
    assert ask(client, headers={}).status_code == 403
    assert world.asked == []


def test_the_rate_is_bounded_per_user(client):
    assert ask(client).status_code == 200
    assert ask(client).status_code == 200
    r = ask(client)
    assert (r.status_code, r.json()["reason"]) == (429, "rate_limited")
    assert ask(client, user="Rex").status_code == 200


def test_no_point_while_the_campaign_s_server_is_not_running(client, world):
    world.status = "Shutdown"
    r = ask(client)
    assert (r.status_code, r.json()["reason"]) == (409, "server_not_running")
    assert world.asked == []


def test_a_server_on_another_map_or_silent_is_unavailable(client, world):
    world.answer = {**ALEPPO, "theatre": "Caucasus"}
    assert ask(client, user="a").json()["reason"] == "other_theatre"
    world.answer = None
    old = ask(client, user="b")
    assert (old.status_code, old.json()["reason"]) == (409, "hook_outdated")
    world.service.hook_told("inst1", {"version": actions.HOOK_VERSION})
    assert ask(client, user="b").status_code == 504


def test_a_point_off_the_map_is_422(client, world):
    world.answer = {**ALEPPO, "inside": False}
    assert (ask(client).status_code, world.asked != []) == (422, True)
    assert ask(client, user="b", lat=95).status_code == 422
