"""Tests of the website's actions (VMCT FEAT-CAMPAIGN-SITAC-GAME-MASTER): the role's level, the rate, the request handed to
the mission and its answer passed back.  The mission's side is VMCT's ``veafCampaignEconomy.websiteAction``; here a
fake sender answers as the listener would.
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

from plugins.campaign import actions, reader  # noqa: E402
from plugins.campaign.service import CampaignService, InstanceInfo, make_router  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "Saves"
GOOD = "Bouclier de l_Oronte"
KEY = "test-key"
HEAD = {"X-API-Key": KEY}
CAMPAIGN = f"inst1@{GOOD}"
SMOKE = {"kind": "marker", "lat": 36.5, "lon": 37.1, "text": "-smoke red"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# ------------------------------------------------------------------------------ the request


@pytest.mark.parametrize("role, level", [("advanced", 1), ("controller", 1), ("game_master", 90)])
def test_each_role_acts_at_its_level(role, level):
    assert actions.build_request("Zip", role, SMOKE)["level"] == level


@pytest.mark.parametrize("role", ["public", "visitor", "", "admin", "GAME_MASTER"])
def test_a_visitor_or_an_unknown_role_is_refused(role):
    with pytest.raises(actions.ActionRefused) as refused:
        actions.build_request("Zip", role, SMOKE)
    assert refused.value.status == 403


def test_the_request_carries_its_fields_and_nothing_else():
    request = actions.build_request("Zip", "advanced", {**SMOKE, "level": 90, "lua": "os.exit()"})
    assert request["level"] == 1 and "lua" not in request
    assert {k: request[k] for k in ("user", "role", "kind", "lat", "lon", "text")} == {
        "user": "Zip", "role": "advanced", "kind": "marker", "lat": 36.5, "lon": 37.1, "text": "-smoke red"}
    assert len(request["id"]) == 32


@pytest.mark.parametrize("body", [
    {"kind": "lua", "text": "x"},
    {"kind": "marker", "lat": 36.5, "text": "-smoke red"},
    {"kind": "marker", "lat": True, "lon": 37, "text": "-smoke red"},
    {"kind": "marker", "lat": 36.5, "lon": 37},
    {"kind": "marker", "lat": 36.5, "lon": 37, "text": "x" * 201},
    {"kind": "campaign", "action": "steal"},
    {"kind": "campaign", "action": "buy", "item": 3},
])
def test_a_bad_request_is_422(body):
    with pytest.raises(actions.ActionRefused) as refused:
        actions.build_request("Zip", "game_master", body)
    assert refused.value.status == 422


def test_the_rate_is_bounded_per_user_in_a_sliding_minute():
    clock = Clock()
    limiter = actions.RateLimiter(clock)
    assert all(limiter.allow("Zip", 3) for _ in range(3))
    assert not limiter.allow("Zip", 3)
    assert limiter.allow("Rex", 3), "another user has his own count"
    clock.now += 59
    assert not limiter.allow("Zip", 3)
    clock.now += 1
    assert limiter.allow("Zip", 3)


def test_an_answer_nobody_waits_for_is_dropped():
    assert actions.AnswerBroker().answer({"id": "nobody"}) is False


# ------------------------------------------------------------------------------ the route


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
    """One running instance; the mission answers each action at once with ``answer``, or never when it is None."""

    def __init__(self, root: Path):
        self.root = root
        self.status = "Running"
        self.sent: list[tuple[str, dict]] = []
        self.send_ok = True
        self.answer: dict | None = {"ok": True}
        self.service: CampaignService | None = None
        shutil.copytree(FIXTURES, root / "inst1" / "Missions" / "Saves", copy_function=shutil.copy)

    def instances(self):
        return [InstanceInfo("inst1", str(self.root / "inst1" / "Missions"), "My Server One", self.status)]

    async def send_action(self, instance, request):
        self.sent.append((instance, request))
        if self.send_ok and self.answer is not None:
            # as the listener does when campaignActionResult arrives, a moment later
            asyncio.get_running_loop().call_soon(
                self.service.answers.answer, {"command": "campaignActionResult", "id": request["id"], **self.answer})
        return self.send_ok


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def verifier():
    return FakeVerifier()


@pytest.fixture
def service(world):
    service = CampaignService(world.instances, lambda: {"actions": {"per_minute": 2}}, send_action=world.send_action,
                              limiter=actions.RateLimiter(Clock()), answer_seconds=0.2)
    world.service = service
    return service


@pytest.fixture
def client(service, verifier):
    app = FastAPI()
    app.include_router(make_router(service, verifier, "/serverapi"))
    return TestClient(app)


def act(client, body=None, user="Zip", role="advanced", key=CAMPAIGN, headers=HEAD):
    return client.post("/serverapi/campaign/action", params={"key": key, "user": user, "role": role},
                       json=SMOKE if body is None else body, headers=headers)


def test_the_action_is_handed_to_the_mission_and_its_answer_passed_back(client, world):
    world.answer = {"ok": False, "reason": "refused", "message": "Too expensive"}
    r = act(client, {"kind": "campaign", "action": "buy", "item": "intel", "target": "Anadan"})
    assert r.status_code == 200
    body = r.json()
    assert body["key"] == CAMPAIGN and body["ok"] is False
    assert body["reason"] == "refused" and body["message"] == "Too expensive"
    instance, request = world.sent[0]
    assert instance == "inst1" and request["id"] == body["id"]
    assert {k: request[k] for k in ("action", "item", "target", "level")} == {
        "action": "buy", "item": "intel", "target": "Anadan", "level": 1}


def test_a_visitor_is_refused_before_the_mission(client, world):
    r = act(client, role="public")
    assert r.status_code == 403 and r.json()["reason"] == "forbidden"
    assert world.sent == []


def test_the_rate_limit_is_429(client, world):
    assert act(client).status_code == 200
    assert act(client).status_code == 200
    r = act(client)
    assert r.status_code == 429 and r.json()["reason"] == "rate_limited"
    assert len(world.sent) == 2


def test_a_mission_that_does_not_answer_is_504(client, world, service):
    world.answer = None
    r = act(client)
    assert r.status_code == 504 and r.json()["reason"] == "no_answer"
    assert service.answers._waiting == {}


def test_no_action_while_the_server_is_down_or_cannot_be_reached(client, world):
    world.status = "Shutdown"
    assert act(client).status_code == 409
    world.status = "Running"
    world.send_ok = False
    assert act(client).status_code == 503


def test_no_key_or_a_route_left_open_is_403(client, verifier, world):
    assert act(client, headers={}).status_code == 403
    verifier.scheme = "none"
    assert act(client).status_code == 403
    assert world.sent == []


def test_a_body_that_is_not_an_object_is_422(client, world):
    r = client.post("/serverapi/campaign/action", params={"key": CAMPAIGN, "user": "Zip", "role": "advanced"},
                    content=b"[1]", headers={**HEAD, "Content-Type": "application/json"})
    assert r.status_code == 422
    assert world.sent == []


def test_an_unknown_campaign_is_404(client, world):
    assert act(client, key="inst1@Nowhere").status_code == 404


# ------------------------------------------------------------------------------ the shop in the advanced view


SHOP = {
    "items": [{"id": "intel", "title": "Intel", "price": 150, "secret": 1,
               "targets": [{"name": "Anadan", "title": "Anadan", "x": 1}]},
              {"id": "cap", "title": "CAP", "price": 400}],
    "upgrades": [{"id": "sa15", "title": "Tor", "price": 900}],
    "upgrade_zones": [{"name": "Minakh", "title": "Minakh"}],
    "assaults": {"price": 300, "orders": [{"from": "Minakh", "to": "Tal Rifaat", "other": 1}]},
}


def test_the_advanced_view_carries_the_shop_and_the_public_one_does_not():
    block = {"zones": [], "shop": SHOP}
    assert "shop" not in reader.public_view(block)
    shop = reader.advanced_view(block)["shop"]
    assert shop["items"][0] == {"id": "intel", "title": "Intel", "price": 150,
                                "targets": [{"name": "Anadan", "title": "Anadan"}]}
    assert shop["items"][1] == {"id": "cap", "title": "CAP", "price": 400}
    assert shop["upgrades"] == [{"id": "sa15", "title": "Tor", "price": 900}]
    assert shop["upgrade_zones"] == [{"name": "Minakh", "title": "Minakh"}]
    assert shop["assaults"] == {"price": 300, "orders": [{"from": "Minakh", "to": "Tal Rifaat"}]}
