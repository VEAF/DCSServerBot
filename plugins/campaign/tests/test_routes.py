"""HTTP tests of the two campaign routes, with the FastAPI test client and a fake verifier.

The plugin is not built: ``CampaignService`` and ``make_router`` take plain callbacks, and the verifier is a
stand-in that answers 403 without the right ``X-API-Key`` (the real one is ``ApiVerifier``).
"""
import os
import shutil
import sys
import time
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
OLD = "Old Campaign"
KEY = "test-key"
HEAD = {"X-API-Key": KEY}


class FakeVerifier:
    def legacy_dependency(self, *, path):
        async def auth(request: Request):
            if request.headers.get("X-API-Key") != KEY:
                raise HTTPException(status_code=403, detail="Forbidden")
        return auth


class World:
    """Two instances on disk; the status and the config can be changed between requests."""

    def __init__(self, root: Path):
        self.root = root
        self.status = "Running"
        self.config = {}
        for name in ("inst1", "inst2"):
            saves = root / name / "Missions" / "Saves"
            # shutil.copy, not copy2: a fresh mtime, else the state looks older than stale_seconds
            shutil.copytree(FIXTURES, saves, copy_function=shutil.copy)
        shutil.copytree(root / "inst1" / "Missions" / "Saves" / GOOD,
                        root / "inst1" / "Missions" / "Saves" / "Bouclier.before-reset-20261118",
                        copy_function=shutil.copy)

    def instances(self):
        return [
            InstanceInfo("inst1", str(self.root / "inst1" / "Missions"), "My Server One", self.status, private=True),
            InstanceInfo("inst2", str(self.root / "inst2" / "Missions"), None, None),
        ]

    def state(self, instance="inst1", folder=GOOD) -> Path:
        return self.root / instance / "Missions" / "Saves" / folder / reader.STATE_FILE_NAME


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def client(world):
    app = FastAPI()
    service = CampaignService(world.instances, lambda: world.config)
    app.include_router(make_router(service, FakeVerifier(), "/serverapi"))
    return TestClient(app)


def get_sitac(client, **params):
    return client.get("/serverapi/campaign/sitac", params=params, headers=HEAD)


# ------------------------------------------------------------------------------ auth


@pytest.mark.parametrize("path", ["/serverapi/campaign/list", f"/serverapi/campaign/sitac?key=inst1@{GOOD}"])
def test_no_key_is_403(client, path):
    assert client.get(path).status_code == 403
    assert client.get(path, headers={"X-API-Key": "wrong"}).status_code == 403


# ------------------------------------------------------------------------------ list


def test_list(client, world):
    r = client.get("/serverapi/campaign/list", headers=HEAD)
    assert r.status_code == 200
    rows = {row["key"]: row for row in r.json()}
    assert set(rows) == {f"inst1@{GOOD}", "inst1@Bouclier.before-reset-20261118", f"inst2@{GOOD}"}
    row = rows[f"inst1@{GOOD}"]
    assert row["server_name"] == "My Server One" and row["instance"] == "inst1" and row["campaign"] == GOOD
    assert row["theatre"] == "Syria"
    assert row["kind"] == "veaf" and row["server_status"] == "Running" and row["updated_at"].endswith("Z")
    other = rows[f"inst2@{GOOD}"]
    assert other["server_name"] == "inst2" and other["server_status"] == "Unknown"
    # a server with a password makes its campaigns private (FEAT-CAMPAIGN-SITAC-ACCESS); the password stays here
    assert row["private"] is True and other["private"] is False
    assert all("password" not in str(entry) for entry in r.json())


def test_list_config_filters(client, world):
    world.config = {"instances": ["inst1"], "folders_exclude": r"\.before-reset-"}
    keys = [row["key"] for row in client.get("/serverapi/campaign/list", headers=HEAD).json()]
    assert keys == [f"inst1@{GOOD}"]


# ------------------------------------------------------------------------------ sitac


def test_sitac_public_by_default_and_full(client):
    r = get_sitac(client, key=f"inst1@{GOOD}")
    assert r.status_code == 200
    body = r.json()
    assert body["view"] == "public" and body["server_name"] == "My Server One" and body["kind"] == "veaf"
    assert body["stale"] is False and body["server_status"] == "Running" and body["theatre"] == "Syria"
    assert body["sitac"]["playerStats"]["Zip"]["Points"] == 420 and "red" not in body["sitac"]["sides"] and len(body["sitac"]["zones"]) == 5
    full = get_sitac(client, key=f"inst1@{GOOD}", view="full").json()
    assert full["view"] == "full" and full["sitac"]["playerStats"]["Zip"]["Points"] == 420
    assert full["sitac"]["sides"]["red"]["resources"] == 250
    assert full["sitac"]["sides"]["blue"]["credits"] == 1915


def test_sitac_by_server_name_or_instance_and_campaign(client):
    assert get_sitac(client, server_name="My Server One", campaign=GOOD).json()["key"] == f"inst1@{GOOD}"
    assert get_sitac(client, server_name="inst2", campaign=GOOD).json()["key"] == f"inst2@{GOOD}"


@pytest.mark.parametrize("view", ["", "secret", "FULL", "public;full"])
def test_bad_view_is_422(client, view):
    assert get_sitac(client, key=f"inst1@{GOOD}", view=view).status_code == 422


def test_missing_parameters_is_422(client):
    r = get_sitac(client)
    assert r.status_code == 422 and r.json()["reason"] == "missing_parameter"
    assert get_sitac(client, server_name="inst1").status_code == 422


@pytest.mark.parametrize("params", [
    {"key": "nope@nope"}, {"key": f"inst9@{GOOD}"}, {"key": "inst1@Missing"}, {"key": "inst1"},
    {"key": "inst1@.."}, {"key": "..@x"}, {"key": "inst1@C:"}, {"key": "inst1@a/b"}, {"key": "a@b@c"},
    {"server_name": "inst1", "campaign": ".."}, {"server_name": "inst1", "campaign": "../inst2"},
    {"server_name": "ghost", "campaign": GOOD},
])
def test_unknown_campaign_is_404(client, params):
    r = get_sitac(client, **params)
    assert r.status_code == 404 and r.json()["reason"] == "unknown_campaign"


def test_excluded_folder_and_other_instance_are_unknown(client, world):
    world.config = {"instances": ["inst1"], "folders_exclude": r"\.before-reset-"}
    assert get_sitac(client, key="inst1@Bouclier.before-reset-20261118").json()["reason"] == "unknown_campaign"
    assert get_sitac(client, key=f"inst2@{GOOD}").json()["reason"] == "unknown_campaign"


def test_folder_without_sitac_block_is_404_no_sitac_block(client):
    r = get_sitac(client, key=f"inst1@{OLD}")
    assert r.status_code == 404 and r.json()["reason"] == "no_sitac_block"


def test_state_missing_is_503_with_retry_after(client, world):
    world.state().unlink()
    r = get_sitac(client, key=f"inst1@{GOOD}")
    assert r.status_code == 503 and r.json()["reason"] == "state_missing" and r.headers["Retry-After"] == "5"
    assert r.json()["reason"] == "state_missing"


def test_state_missing_serves_the_temporary(client, world):
    path = world.state()
    path.rename(reader.temporary_path(path))
    assert get_sitac(client, key=f"inst1@{GOOD}").status_code == 200


def test_two_slots_serve_the_whole_one_and_list_its_time(client, world):
    path = world.state()
    whole = path.read_text(encoding="utf-8")
    slot = 'return {["seq"]=2,' + whole[len("return {"):].rstrip("\n").replace("Syria", "SlotTwo") \
        + "\n-- VEAF-STATE-COMPLETE 2\n"
    reader.second_slot_path(path).write_text(slot, encoding="utf-8")
    os.utime(reader.second_slot_path(path), (1_700_000_000, 1_700_000_000))
    # the older slot is being written: header of seq 3, no keyword yet, and the newest file on disk
    path.write_text('return {["seq"]=3,' + whole[len("return {"):len(whole) // 2], encoding="utf-8")
    body = get_sitac(client, key=f"inst1@{GOOD}").json()
    assert body["theatre"] == "SlotTwo" and body["updated_at"] == "2023-11-14T22:13:20Z"
    row = {r["key"]: r for r in client.get("/serverapi/campaign/list", headers=HEAD).json()}[f"inst1@{GOOD}"]
    assert row["theatre"] == "SlotTwo" and row["updated_at"] == "2023-11-14T22:13:20Z"


def test_a_state_cut_in_the_middle_of_a_character_lists_and_answers_503(client, world):
    path = world.state()
    data = path.read_text(encoding="utf-8").replace('"Zip"', '"Zé"').encode("utf-8")
    path.write_bytes(data[: data.index("é".encode("utf-8")) + 1])
    r = client.get("/serverapi/campaign/list", headers=HEAD)
    assert r.status_code == 200 and f"inst1@{GOOD}" in [row["key"] for row in r.json()]
    r = get_sitac(client, key=f"inst1@{GOOD}")
    assert r.status_code == 503 and r.json()["reason"] == "state_unreadable"


def test_state_unreadable_is_503_then_cache_serves_stale(client, world):
    key = f"inst1@{GOOD}"
    path = world.state()
    assert get_sitac(client, key=key).json()["stale"] is False
    path.write_text("return {", encoding="utf-8")
    r = get_sitac(client, key=key)
    assert r.status_code == 200 and r.json()["stale"] is True  # the last good parse
    other = world.state("inst2")
    other.write_text("return {", encoding="utf-8")
    r = get_sitac(client, key=f"inst2@{GOOD}")
    assert r.status_code == 503 and r.json()["reason"] == "state_unreadable" and r.headers["Retry-After"] == "5"


def test_stopped_server_is_200_and_stale(client, world):
    world.status = "Shutdown"
    body = get_sitac(client, key=f"inst1@{GOOD}").json()
    assert body["stale"] is True and body["server_status"] == "Shutdown"


def test_old_file_is_stale_while_the_server_runs(client, world):
    old = time.time() - 3600
    os.utime(world.state(), (old, old))
    body = get_sitac(client, key=f"inst1@{GOOD}").json()
    assert body["stale"] is True and body["age_seconds"] >= 3600
    world.config = {"stale_seconds": 7200}
    assert get_sitac(client, key=f"inst1@{GOOD}").json()["stale"] is False


# ------------------------------------------------------------- the real verifier (restapi's key)


def test_with_the_real_api_verifier(world):
    api_auth = pytest.importorskip("services.webservice.api_auth")
    config = {"auth": {"api_key": KEY}, "security": {"default": {"local": "api_key", "trusted": "api_key",
                                                                 "remote": "api_key"}},
              "endpoints": {"campaign/list": {"security": {"remote": "disabled"}},
                            "campaign/sitac": {"enabled": True}}}
    verifier = api_auth.ApiVerifier(api_auth.ApiAuthPolicy.from_plugin_config(config))
    app = FastAPI()
    app.include_router(make_router(CampaignService(world.instances, lambda: {}), verifier, "/serverapi"))
    http = TestClient(app)
    path = f"/serverapi/campaign/sitac?key=inst1@{GOOD}"
    assert http.get(path).status_code == 403
    assert http.get(path, headers=HEAD).status_code == 200
    assert http.get("/serverapi/campaign/list", headers=HEAD).status_code == 404  # level "disabled"
    config["endpoints"]["campaign/sitac"]["enabled"] = False
    off = FastAPI()
    off.include_router(make_router(CampaignService(world.instances, lambda: {}), verifier, "/serverapi"))
    assert TestClient(off).get(path, headers=HEAD).status_code == 404  # enabled: false, not even mounted


def test_full_view_is_refused_without_a_credential(world):
    api_auth = pytest.importorskip("services.webservice.api_auth")
    config = {"auth": {"api_key": KEY}, "endpoints": {"campaign/sitac": {"security": {"remote": "none"}}}}
    verifier = api_auth.ApiVerifier(api_auth.ApiAuthPolicy.from_plugin_config(config))
    app = FastAPI()
    app.include_router(make_router(CampaignService(world.instances, lambda: {}), verifier, "/serverapi"))
    http = TestClient(app)
    path = f"/serverapi/campaign/sitac?key=inst1@{GOOD}"
    assert http.get(path).status_code == 200  # public stays open when the level says so
    r = http.get(path + "&view=full")
    assert r.status_code == 403 and r.json()["reason"] == "forbidden"
