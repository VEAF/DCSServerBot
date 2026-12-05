"""The three views (public, advanced, full), against a block written with the keys of the newer writer.

The block is made from the documented shapes (``units``, zone ``mgrs``, ``supply``); the older fixtures
(no such key) check that an absent key breaks no view.
"""
import json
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

from plugins.campaign import reader  # noqa: E402
from plugins.campaign.service import CampaignService, InstanceInfo, make_router  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "Saves"
GOOD = "Bouclier de l_Oronte"
KEY = "test-key"
HEAD = {"X-API-Key": KEY}


def unit(side, kind, type_, group, lat, lon, zone, detected, route=None):
    out = {"side": side, "kind": kind, "type": type_, "group": group, "lat": lat, "lon": lon,
           "mgrs": "37SBV1234", "zone": zone, "detected": detected}
    if route:
        out["route"] = route
    return out


def new_block():
    block = reader.parse_state((FIXTURES / GOOD / reader.STATE_FILE_NAME).read_text(encoding="utf-8"))
    for zone in block["zones"]:
        zone["mgrs"] = "37SBV0000"
    block["units"] = [
        unit("blue", "ground", "M-1 Abrams", "blue assault 1", 36.5, 36.9, "Minakh", True,
             route=[[36.5, 36.9], [36.45, 36.93]]),
        unit("red", "ground", "T-72B", "red seen", 36.3, 36.9, "Kafr Naya", True),
        unit("red", "sam", "S-300", "red hidden", 36.2, 37.0, "Aleppo", False),
        unit("red", "ground", "T-90", "red untagged", 36.2, 37.0, "Aleppo", None),
    ]
    del block["units"][3]["detected"]
    block["sides"]["red"]["stock"] = 7654321
    block["sides"]["blue"]["stock"] = 111
    block["supply"] = {
        "blue": {"stock": 111, "per_hour": 5, "factories": [{"zone": "Minakh", "standing": 2, "total": 3}],
                 "routes": [{"zone": "Minakh", "source": "Incirlik", "kind": "road", "delay": 600}],
                 "deliveries": [{"zone": "Minakh", "source": "Incirlik", "how": "convoy", "phase": "route",
                                 "eta": 300, "points": 40}]},
        "red": {"stock": 7654321, "per_hour": 9, "factories": [], "routes": [], "deliveries": []},
    }
    return block


def groups(units):
    return [u["group"] for u in units]


# ----------------------------------------------------------------------------------- reader


def test_public_has_the_old_sitac_and_no_more():
    out = reader.public_view(new_block())
    for key in ("zones", "connections", "front", "territory", "convoys", "players", "support", "sides"):
        assert key in out
    assert out["zones"][0]["mgrs"] == "37SBV0000"
    assert out["convoys"] == [{"from": "Minakh", "side": "blue", "to": "Tal Rifaat", "units": 3}]
    assert out["players"][0]["playerName"] == "Zip"
    assert [s["name"] for s in out["support"]] == ["Arco", "Overlord", "Texaco"]
    for absent in ("units", "supply", "playerStats", "ejectedPilots", "missions"):
        assert absent not in out


def test_public_has_the_blue_stock_only():
    out = reader.public_view(new_block())
    assert out["sides"] == {"blue": {"resources": 600, "credits": 1915, "stock": 111}}
    assert "7654321" not in str(out) and "250" not in str(out["sides"])


def test_advanced_drops_undetected_red_units_and_the_tag():
    out = reader.advanced_view(new_block())
    assert groups(out["units"]) == ["blue assault 1", "red seen"]  # untagged red counts as undetected
    assert all("detected" not in u for u in out["units"])
    assert out["units"][0]["route"] == [[36.5, 36.9], [36.45, 36.93]]
    assert "red hidden" not in str(out)


def test_advanced_has_the_blue_supply_only():
    out = reader.advanced_view(new_block())
    assert set(out["supply"]) == {"blue"} and out["supply"]["blue"]["stock"] == 111
    assert out["sides"] == reader.public_view(new_block())["sides"]
    assert "7654321" not in str(out)


def test_advanced_is_public_plus_units_and_supply():
    block = new_block()
    out = reader.advanced_view(block)
    public = reader.public_view(block)
    assert {k: v for k, v in out.items() if k not in ("units", "supply")} == public


def test_full_is_the_whole_block():
    block = new_block()
    out = reader.view_of(block, "full")
    assert out == block
    assert len(out["units"]) == 4 and out["units"][2]["detected"] is False
    assert out["sides"]["red"]["stock"] == 7654321 and out["supply"]["red"]["stock"] == 7654321


def test_unknown_view_is_never_more_than_public():
    assert reader.view_of(new_block(), "secret") == reader.public_view(new_block())


def test_absent_keys_break_no_view():
    old = reader.parse_state((FIXTURES / GOOD / reader.STATE_FILE_NAME).read_text(encoding="utf-8"))
    for view in reader.VIEWS:
        out = reader.view_of(old, view)
        assert "units" not in out and "supply" not in out
    assert reader.advanced_view({}) == {}
    # malformed values are ignored, not fatal
    odd = {"units": "x", "supply": [1], "sides": [], "players": {}, "convoys": [1], "zones": "z"}
    assert reader.advanced_view(odd) == {"zones": [], "convoys": [], "players": [], "sides": {}, "units": []}
    assert reader.advanced_view({"units": [1, {"side": "blue"}], "supply": {"red": {}}}) == {
        "units": [{"side": "blue"}]}


def test_public_whitelist_holds_for_new_fields_in_nested_entries():
    block = new_block()
    block["players"][0]["secret"] = 1
    block["convoys"][0]["route"] = [[1, 2]]
    block["support"][0]["secret"] = 1
    block["sides"]["blue"]["secret"] = 1
    block["zones"][0]["secret"] = 1
    text = str(reader.public_view(block))
    assert "secret" not in text and "route" not in text


# ------------------------------------------------------------------------------------ routes


def lua(value):
    if isinstance(value, dict):
        return "{" + ",".join(f"[{json.dumps(k)}]={lua(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "{" + ",".join(lua(v) for v in value) + "}"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return repr(value)


class FakeVerifier:
    def legacy_dependency(self, *, path):
        async def auth(request: Request):
            if request.headers.get("X-API-Key") != KEY:
                raise HTTPException(status_code=403, detail="Forbidden")
        return auth


@pytest.fixture
def client(tmp_path):
    saves = tmp_path / "inst1" / "Missions" / "Saves"
    shutil.copytree(FIXTURES, saves)
    (saves / GOOD / reader.STATE_FILE_NAME).write_text("return {[\"sitac\"]=" + lua(new_block()) + "}",
                                                       encoding="utf-8")
    infos = lambda: [InstanceInfo("inst1", str(tmp_path / "inst1" / "Missions"), "S1", "Running")]  # noqa: E731
    app = FastAPI()
    app.include_router(make_router(CampaignService(infos, lambda: {}), FakeVerifier(), "/serverapi"))
    return TestClient(app)


def sitac(client, view=None, key=f"inst1@{GOOD}"):
    params = {"key": key, **({"view": view} if view else {})}
    r = client.get("/serverapi/campaign/sitac", params=params, headers=HEAD)
    assert r.status_code == 200, r.text
    return r.json()


def test_route_public_is_the_default_and_has_no_units_nor_red_stock(client):
    body = sitac(client)
    assert body["view"] == "public"
    assert "units" not in body["sitac"] and "supply" not in body["sitac"]
    assert "red" not in body["sitac"]["sides"] and "7654321" not in str(body["sitac"])
    assert body["sitac"]["zones"][0]["mgrs"] == "37SBV0000"


def test_route_advanced(client):
    body = sitac(client, "advanced")
    assert body["view"] == "advanced"
    assert groups(body["sitac"]["units"]) == ["blue assault 1", "red seen"]
    assert "red hidden" not in str(body) and "detected" not in str(body["sitac"]["units"])
    assert set(body["sitac"]["supply"]) == {"blue"}
    assert "red" not in body["sitac"]["sides"] and "7654321" not in str(body["sitac"])


def test_route_full(client):
    body = sitac(client, "full")["sitac"]
    assert len(body["units"]) == 4 and groups(body["units"])[2] == "red hidden"
    assert body["units"][2]["detected"] is False
    assert body["sides"]["red"]["stock"] == 7654321 and body["supply"]["red"]["stock"] == 7654321


def test_route_old_state_has_no_units_in_any_view(client):
    # the older fixture carries none of the new keys
    for view in reader.VIEWS:
        r = client.get("/serverapi/campaign/sitac", params={"key": f"inst1@{GOOD}", "view": view}, headers=HEAD)
        assert r.status_code == 200


@pytest.mark.parametrize("view", ["admin", "Advanced", "advanced,full"])
def test_route_unknown_view_is_422(client, view):
    r = client.get("/serverapi/campaign/sitac", params={"key": f"inst1@{GOOD}", "view": view}, headers=HEAD)
    assert r.status_code == 422


@pytest.mark.parametrize("view,status", [("public", 200), ("advanced", 403), ("full", 403)])
def test_route_without_credential_gets_public_only(tmp_path, view, status):
    api_auth = pytest.importorskip("services.webservice.api_auth")
    saves = tmp_path / "inst1" / "Missions" / "Saves"
    shutil.copytree(FIXTURES, saves)
    config = {"auth": {"api_key": KEY}, "endpoints": {"campaign/sitac": {"security": {"remote": "none"}}}}
    verifier = api_auth.ApiVerifier(api_auth.ApiAuthPolicy.from_plugin_config(config))
    infos = lambda: [InstanceInfo("inst1", str(tmp_path / "inst1" / "Missions"), "S1", "Running")]  # noqa: E731
    app = FastAPI()
    app.include_router(make_router(CampaignService(infos, lambda: {}), verifier, "/serverapi"))
    r = TestClient(app).get("/serverapi/campaign/sitac", params={"key": f"inst1@{GOOD}", "view": view})
    assert r.status_code == status
