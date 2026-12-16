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
                 "routes": [{"zone": "Minakh", "source": "Incirlik", "kind": "factory", "delay": 600},
                            {"zone": "Tal Rifaat", "cut_off": True}],
                 "deliveries": [{"zone": "Minakh", "source": "Incirlik", "how": "convoy", "phase": "on_road",
                                 "eta": 300, "cost": 40, "route": [[36.9, 35.4], [36.5, 36.9]]},
                                {"zone": "Tal Rifaat", "source": "Minakh", "how": "helicopter",
                                 "phase": "in_the_air", "eta": 120, "cost": 25,
                                 "route": [[36.5, 36.9], [36.45, 36.93]]}]},
        "red": {"stock": 7654321, "per_hour": 9, "factories": [{"zone": "Kafr Naya", "standing": 2, "total": 3}],
                "routes": [{"zone": "Aleppo", "source": "Kafr Naya", "kind": "factory", "delay": 900}],
                "deliveries": [{"zone": "Aleppo", "source": "Kafr Naya", "how": "staged", "phase": "staged",
                                "eta": 60, "cost": 30, "route": [[36.37, 36.84]]}]},
    }
    return block


def groups(units):
    # an enemy group leaves the advanced view under a neutral name (conftest.py reads it plain)
    return [u["group"] if "group" in u else u["group_id"] for u in units]


# ----------------------------------------------------------------------------------- reader


def test_public_has_the_old_sitac_and_no_more():
    out = reader.public_view(new_block())
    for key in ("zones", "connections", "front", "territory", "convoys", "players", "support", "sides"):
        assert key in out
    assert out["zones"][0]["mgrs"] == "37SBV0000"
    assert out["convoys"] == [{"from": "Minakh", "side": "blue", "to": "Tal Rifaat", "units": 3}]
    assert out["players"][0]["playerName"] == "Zip"
    assert [s["name"] for s in out["support"]] == ["Arco", "Overlord", "Texaco"]
    for absent in ("units", "supply"):
        assert absent not in out


ORDER = "Escort Colt 1 to the bridge"
BOARD = [
    {"id": 1, "title": "Attack Aleppo (250 cr.)", "description": "", "isRunning": True, "isEscortMission": False,
     "kind": "attack", "zone": "Aleppo", "reward": 250},
    {"id": 2, "title": "Defend Minakh (100 cr.)", "description": "", "kind": "defend", "zone": "Minakh",
     "reward": 100, "by": "gm", "ends": 5400},
    {"id": 3, "title": f"{ORDER} (80 cr.)", "description": "", "kind": "free", "reward": 80, "by": "gm",
     "text": ORDER, "target": [36.41, 37.02]},
]
EJECTED = {"playerName": "Paluche", "latitude": 36.45, "longitude": 36.95, "altitude": 412, "elevation": 405,
           "lostCredits": 15}
STATS = {"Points": 420, "Air": 1, "Helo": 2, "SAM": 2, "Ground Units": 7, "Infantry": 3, "Structure": 1,
         "Warehouse delivery": 2, "Deaths": 1}


def board_block(own="blue"):
    block = new_block()
    block["player_side"] = own
    block["missions"] = [dict(m) for m in BOARD]
    block["ejectedPilots"] = [dict(EJECTED)]
    block["playerStats"] = {"Zip": dict(STATS)}
    return block


@pytest.mark.parametrize("own", ["blue", "red"])
@pytest.mark.parametrize("view", ["public", "advanced"])
def test_missions_ranking_and_ejected_pilots_leave_in_every_view(view, own):
    out = reader.view_of(board_block(own), view)
    assert out["player_side"] == own
    assert out["missions"][0] == {"id": 1, "title": "Attack Aleppo (250 cr.)", "description": "", "kind": "attack",
                                  "zone": "Aleppo", "reward": 250}
    assert out["missions"][1] == BOARD[1]
    assert out["ejectedPilots"] == [EJECTED]
    assert out["playerStats"] == {"Zip": STATS}


def test_public_lists_a_free_task_without_its_order_nor_its_target():
    out = reader.public_view(board_block())
    # its title is made of its text, so it stays home too
    assert out["missions"][2] == {"id": 3, "description": "", "kind": "free", "reward": 80, "by": "gm"}
    assert ORDER not in str(out) and "37.02" not in str(out["missions"])


def test_public_drops_the_title_of_any_task_that_has_a_text():
    block = board_block()
    block["missions"] = [{"id": 4, "title": ORDER, "kind": "new_kind", "text": ORDER},
                         {"id": 5, "title": ORDER, "text": ORDER}, {"id": 6, "title": ORDER, "kind": "free"}]
    assert reader.public_view(block)["missions"] == [{"id": 4, "kind": "new_kind"}, {"id": 5},
                                                     {"id": 6, "kind": "free"}]


def test_advanced_has_a_free_task_whole():
    assert reader.advanced_view(board_block())["missions"][2] == BOARD[2]


def test_advanced_target_is_a_point_or_nothing():
    block = board_block()
    block["missions"][2]["target"] = {"group": "red hidden"}
    assert "target" not in reader.advanced_view(block)["missions"][2]


@pytest.mark.parametrize("view", ["public", "advanced"])
def test_a_key_added_to_the_three_lists_stays_home(view):
    block = board_block()
    block["missions"][0]["group"] = "secret"
    block["ejectedPilots"][0]["ucid"] = "secret"
    block["playerStats"]["Zip"].update(ucid="secret", SecretCount=99, Air="secret", Helo=True)
    block["playerStats"]["broken"] = "secret"
    out = reader.view_of(block, view)
    assert "secret" not in str(out) and "SecretCount" not in str(out)
    assert out["playerStats"] == {"Zip": {k: v for k, v in STATS.items() if k not in ("Air", "Helo")}}


@pytest.mark.parametrize("view", ["public", "advanced"])
def test_the_three_lists_empty_absent_or_malformed_break_no_view(view):
    block = board_block()
    block.update(missions={}, ejectedPilots={}, playerStats=[])
    out = reader.view_of(block, view)
    assert out["missions"] == [] and out["ejectedPilots"] == [] and out["playerStats"] == {}
    for key in ("missions", "ejectedPilots", "playerStats"):
        del block[key]
    out = reader.view_of(block, view)
    assert not {"missions", "ejectedPilots", "playerStats"} & set(out)


def test_public_has_the_blue_stock_only():
    out = reader.public_view(new_block())
    assert out["sides"] == {"blue": {"resources": 600, "credits": 1915, "stock": 111}}
    assert "7654321" not in str(out) and "250" not in str(out["sides"])


def test_advanced_drops_undetected_red_units_and_keeps_the_tag():
    out = reader.advanced_view(new_block())
    assert groups(out["units"]) == ["blue assault 1", "red seen"]  # untagged red counts as undetected
    assert out["units"][1]["detected"] is True  # the website's advanced profile shows an enemy unit only with it
    assert out["units"][0]["route"] == [[36.5, 36.9], [36.45, 36.93]]
    assert "red hidden" not in str(out)


def aircraft(group, detected):
    return {"side": "red", "kind": "aircraft", "type": "MiG-29A", "role": "fighter", "group": group, "lat": 36.4,
            "lon": 37.1, "mgrs": "37SBV1234", "altitude": 7000, "pressure_altitude": 7150, "heading": 270, "speed": 250,
            "detected": detected, "secret": 1}


def test_enemy_aircraft_are_all_in_full_the_detected_ones_in_advanced_and_none_in_public():
    block = new_block()
    block["units"] += [aircraft("CAP seen", True), aircraft("CAP hidden", False)]
    assert groups(reader.view_of(block, "full")["units"])[-2:] == ["CAP seen", "CAP hidden"]
    out = reader.advanced_view(block)["units"]
    assert groups(out)[-1] == "CAP seen" and "CAP hidden" not in groups(out)
    seen = out[-1]
    assert (seen["altitude"], seen["heading"], seen["speed"], seen["kind"]) == (7000, 270, 250, "aircraft")
    assert seen["pressure_altitude"] == 7150  # VMCT FEAT-CAMPAIGN-SITAC-WEAPONS 06, the website's flight level
    assert seen["detected"] is True and "secret" not in seen
    assert "units" not in reader.public_view(block)


@pytest.mark.parametrize("view", ["public", "advanced", "full"])
def test_the_pressure_altitude_leaves_wherever_an_aircraft_s_altitude_does(view):
    # VMCT FEAT-CAMPAIGN-SITAC-WEAPONS 06: the players' aircraft, the tankers and the AWACS
    block = new_block()
    block["players"] = [{"playerName": "Zip", "coalition": "blue", "altitude": 3000, "pressure_altitude": 3090.4}]
    block["support"] = [{"name": "Arco", "side": "blue", "alive": True, "altitude": 7620, "pressure_altitude": 7700.5}]
    out = reader.view_of(block, view)
    assert (out["players"][0]["altitude"], out["players"][0]["pressure_altitude"]) == (3000, 3090.4)
    assert (out["support"][0]["altitude"], out["support"][0]["pressure_altitude"]) == (7620, 7700.5)


def loss(side, group, detected, **extra):
    out = {"side": side, "kind": "garrison", "type": "T-72B", "role": "heavy_armor", "group": group, "lat": 36.4,
           "lon": 37.1, "mgrs": "37SBV1234", "zone": "Aleppo", "at": 4810.5, "time": 1765648800, "by": "Zip",
           "detected": detected}
    out.update(extra)
    return out


def test_losses_are_all_in_full_ours_and_the_detected_ones_in_advanced_and_none_in_public():
    block = new_block()
    block["losses"] = [loss("blue", "blue lost", True), loss("red", "red seen dead", True),
                       loss("red", "red hidden dead", False), loss("red", "red untagged dead", None)]
    del block["losses"][3]["detected"]
    assert groups(reader.view_of(block, "full")["losses"]) == [
        "blue lost", "red seen dead", "red hidden dead", "red untagged dead"]
    assert reader.view_of(block, "full")["losses"][2]["detected"] is False
    out = reader.advanced_view(block)["losses"]
    assert groups(out) == ["blue lost", "red seen dead"]
    assert out[1]["detected"] is True
    assert "losses" not in reader.public_view(block)


def test_advanced_losses_are_a_whitelist():
    block = new_block()
    block["losses"] = [loss("red", "red seen dead", True, secret=1, name="Aleppo garrison #1")]
    out = reader.advanced_view(block)["losses"]
    assert out == [{"side": "red", "kind": "garrison", "type": "T-72B", "role": "heavy_armor",
                    "group_id": "red seen dead", "lat": 36.4, "lon": 37.1, "mgrs": "37SBV1234", "zone": "Aleppo",
                    "at": 4810.5, "time": 1765648800, "by": "Zip", "detected": True}]


def test_red_campaign_advanced_losses_keep_red_and_detected_blue():
    block = new_block()
    block["player_side"] = "red"
    block["losses"] = [loss("red", "red lost", True), loss("blue", "blue seen dead", True),
                       loss("blue", "blue hidden dead", False)]
    assert groups(reader.advanced_view(block)["losses"]) == ["red lost", "blue seen dead"]


def test_odd_losses_break_no_view():
    assert reader.advanced_view({"losses": "x"})["losses"] == []
    assert reader.advanced_view({"losses": [1, {"side": "blue"}]})["losses"] == [{"side": "blue"}]


def test_advanced_has_the_blue_supply_only():
    out = reader.advanced_view(new_block())
    assert set(out["supply"]) == {"blue"} and out["supply"]["blue"] == new_block()["supply"]["blue"]
    assert out["sides"] == reader.public_view(new_block())["sides"]
    assert "7654321" not in str(out) and "Aleppo" not in str(out["supply"])  # no red delivery, route or factory


def test_advanced_supply_keeps_cut_off_routes_and_every_kind_of_delivery():
    blue = reader.advanced_view(new_block())["supply"]["blue"]
    assert blue["routes"][1] == {"zone": "Tal Rifaat", "cut_off": True}
    assert [d["how"] for d in blue["deliveries"]] == ["convoy", "helicopter"]
    assert blue["deliveries"][0]["cost"] == 40 and "points" not in str(blue)
    assert blue["deliveries"][1]["route"] == [[36.5, 36.9], [36.45, 36.93]]


def test_advanced_is_a_whitelist_for_units_and_supply():
    # keys VMCT may add later, at every level of units and supply: none leaves the advanced view
    block = new_block()
    block["units"][0]["newSecret"] = 1
    block["units"][1]["health"] = 0.3
    block["supply"]["newSecret"] = 1
    block["supply"]["blue"]["newSecret"] = 1
    block["supply"]["blue"]["factories"][0]["newSecret"] = 1
    block["supply"]["blue"]["routes"][0]["newSecret"] = 1
    block["supply"]["blue"]["deliveries"][0]["newSecret"] = 1
    block["supply"]["blue"]["deliveries"][0]["route"].append({"newSecret": 1})
    out = reader.advanced_view(block)
    assert "newSecret" not in str(out) and "health" not in str(out)
    assert out["supply"]["blue"]["deliveries"][0]["route"] == [[36.9, 35.4], [36.5, 36.9]]
    assert set(out["units"][0]) == {"side", "kind", "type", "group", "lat", "lon", "mgrs", "zone", "route", "detected"}
    block["units"][0]["role"] = "heavy_armor"  # the unit's family, for the map's icon
    assert reader.advanced_view(block)["units"][0]["role"] == "heavy_armor"
    full = reader.view_of(block, "full")
    assert full["units"][0]["newSecret"] == 1 and full["supply"]["blue"]["deliveries"][0]["newSecret"] == 1


def test_supply_never_leaves_the_public_view():
    block = new_block()
    assert "supply" not in reader.public_view(block)
    assert "Incirlik" not in str(reader.public_view(block))


def test_advanced_is_public_plus_units_supply_and_intel():
    block = intel_block()
    out = reader.advanced_view(block)
    public = reader.public_view(block)
    assert {k: v for k, v in out.items() if k not in ("units", "supply", "zones", "convoys")} == {
        k: v for k, v in public.items() if k not in ("zones", "convoys")}
    # zones and convoys: the public keys, plus the intelligence ones only
    for advanced, plain in zip(out["zones"], public["zones"]):
        assert {k: v for k, v in advanced.items() if k not in ("intel", "composition")} == plain
    for advanced, plain in zip(out["convoys"], public["convoys"]):
        assert {k: v for k, v in advanced.items() if k not in ("informed", "route")} == plain


def intel_block():
    """FEAT-CAMPAIGN-SITAC-ENEMY-VISIBILITY: an informed enemy zone, a known own zone, a reported convoy."""
    block = new_block()
    block["zones"][0]["composition"] = [{"type": "M-1 Abrams", "count": 2, "secret": 1}]
    block["zones"][1]["intel"] = {"level": "informed", "seconds": 600, "secret": 1}
    block["zones"][1]["composition"] = [{"type": "T-72B", "count": 3}]
    block["convoys"][0]["informed"] = True
    block["convoys"][0]["route"] = [[36.5, 36.9], "bad", [36.4, 37.0]]
    return block


def test_advanced_keeps_the_intel_and_composition_of_zones_and_the_axis_of_convoys():
    block = intel_block()
    out = reader.advanced_view(block)
    zones = {z["name"]: z for z in out["zones"]}
    first, second = block["zones"][0]["name"], block["zones"][1]["name"]
    assert zones[first]["composition"] == [{"type": "M-1 Abrams", "count": 2}]
    assert "intel" not in zones[first]
    assert zones[second]["intel"] == {"level": "informed", "seconds": 600}
    assert zones[second]["composition"] == [{"type": "T-72B", "count": 3}]
    assert out["convoys"][0]["informed"] is True
    assert out["convoys"][0]["route"] == [[36.5, 36.9], [36.4, 37.0]]
    assert "secret" not in str(out["zones"])


def test_public_drops_the_intel_composition_and_convoy_axis():
    out = reader.public_view(intel_block())
    for zone in out["zones"]:
        assert "intel" not in zone and "composition" not in zone
    assert "informed" not in out["convoys"][0] and "route" not in out["convoys"][0]


def test_full_is_the_whole_block():
    block = new_block()
    out = reader.view_of(block, "full")
    assert out == block
    assert len(out["units"]) == 4 and out["units"][2]["detected"] is False
    assert out["sides"]["red"]["stock"] == 7654321 and out["supply"]["red"]["stock"] == 7654321
    assert out["supply"]["red"]["deliveries"][0]["how"] == "staged"


def red_campaign():
    """The same block, for a campaign whose players fly red: the players' side is red, the enemy blue."""
    block = new_block()
    block["player_side"] = "red"
    block["sides"]["red"]["credits"] = 77
    block["units"] = [
        unit("red", "ground", "T-72B", "red own", 36.3, 36.9, "Kafr Naya", True),
        unit("red", "ground", "T-90", "red own untagged", 36.2, 37.0, "Aleppo", None),
        unit("blue", "ground", "M-1 Abrams", "blue seen", 36.5, 36.9, "Minakh", True),
        unit("blue", "sam", "Patriot", "blue hidden", 36.5, 36.9, "Minakh", False),
        unit("blue", "ground", "M-2 Bradley", "blue untagged", 36.5, 36.9, "Minakh", None),
    ]
    for u in block["units"]:
        if u["detected"] is None:
            del u["detected"]
    return block


def test_red_campaign_public_serves_the_red_side_only():
    out = reader.public_view(red_campaign())
    assert out["player_side"] == "red"
    assert set(out["sides"]) == {"red"} and out["sides"]["red"]["stock"] == 7654321
    assert out["sides"]["red"]["credits"] == 77
    assert "1915" not in str(out["sides"]) and "supply" not in out and "units" not in out


def test_red_campaign_advanced_serves_red_units_detected_blue_and_red_supply():
    out = reader.advanced_view(red_campaign())
    assert out["player_side"] == "red"
    # the players' side passes whatever its tag; the other side only when detected is True
    assert groups(out["units"]) == ["red own", "red own untagged", "blue seen"]
    assert set(out["supply"]) == {"red"} and out["supply"]["red"]["stock"] == 7654321
    assert "Incirlik" not in str(out) and set(out["sides"]) == {"red"}


def test_red_campaign_full_serves_both():
    block = red_campaign()
    out = reader.view_of(block, "full")
    assert out == block and set(out["supply"]) == {"blue", "red"} and len(out["units"]) == 5


@pytest.mark.parametrize("value", [None, "neutral", "RED", 1, ["red"]])
def test_absent_or_unknown_player_side_is_blue(value):
    block = new_block()
    if value is not None:
        block["player_side"] = value
    for view in ("public", "advanced"):
        out = reader.view_of(block, view)
        assert out["player_side"] == "blue" and set(out["sides"]) == {"blue"}
    assert set(reader.advanced_view(block)["supply"]) == {"blue"}
    assert groups(reader.advanced_view(block)["units"]) == ["blue assault 1", "red seen"]


def test_unknown_view_is_never_more_than_public():
    assert reader.view_of(new_block(), "secret") == reader.public_view(new_block())


def test_absent_keys_break_no_view():
    old = reader.parse_state((FIXTURES / GOOD / reader.STATE_FILE_NAME).read_text(encoding="utf-8"))
    for view in reader.VIEWS:
        out = reader.view_of(old, view)
        assert "units" not in out and "supply" not in out
    assert reader.advanced_view({}) == {"player_side": "blue"}
    # malformed values are ignored, not fatal
    odd = {"units": "x", "supply": [1], "sides": [], "players": {}, "convoys": [1], "zones": "z"}
    assert reader.advanced_view(odd) == {"player_side": "blue", "zones": [], "convoys": [], "players": [],
                                         "sides": {}, "units": []}
    assert reader.advanced_view({"units": [1, {"side": "blue"}], "supply": {"red": {}}}) == {
        "player_side": "blue", "units": [{"side": "blue"}]}


def timers_block(player_side="blue"):
    """The block with the timers VMCT writes on a zone (FEAT-CAMPAIGN-REX-FEEDBACK-2026-12-12 08)."""
    block = new_block()
    block["player_side"] = player_side
    zone = block["zones"][0]
    zone.update({
        "capture_ends": 4120.5, "rebuilt_at": 6400, "rebuild_kind": "depot",
        "assaults": [{"side": "blue", "from": "Minakh", "at": 4600, "secret": 1},
                     {"side": "red", "from": "Aleppo", "at": 4300}],
        "bans": [{"kind": "assault", "side": "red", "ends": 7600}],
    })
    return block


@pytest.mark.parametrize("view", ["public", "advanced"])
def test_every_view_keeps_the_capture_and_rebuild_timers_and_the_players_assaults(view):
    zone = reader.view_of(timers_block(), view)["zones"][0]
    assert zone["capture_ends"] == 4120.5
    assert zone["rebuilt_at"] == 6400 and zone["rebuild_kind"] == "depot"
    # the players' side assault only, whitelisted; the enemy's leaves once its convoy is on the road
    assert zone["assaults"] == [{"side": "blue", "from": "Minakh", "at": 4600}]
    assert "bans" not in zone


@pytest.mark.parametrize("view", ["public", "advanced"])
def test_a_red_campaign_keeps_the_red_assaults(view):
    zone = reader.view_of(timers_block("red"), view)["zones"][0]
    assert zone["assaults"] == [{"side": "red", "from": "Aleppo", "at": 4300}]


def test_no_assault_of_the_players_side_leaves_no_assaults_key():
    block = timers_block()
    block["zones"][0]["assaults"] = [{"side": "red", "from": "Aleppo", "at": 4300}, "odd"]
    for view in ("public", "advanced"):
        assert "assaults" not in reader.view_of(block, view)["zones"][0]
    block["zones"][0]["assaults"] = "odd"
    assert "assaults" not in reader.public_view(block)["zones"][0]


def test_full_keeps_every_assault_and_the_bans():
    zone = reader.view_of(timers_block(), "full")["zones"][0]
    assert [a["side"] for a in zone["assaults"]] == ["blue", "red"]
    assert zone["bans"] == [{"kind": "assault", "side": "red", "ends": 7600}]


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
    assert "red hidden" not in str(body)
    assert [u["detected"] for u in body["sitac"]["units"]] == [True, True]
    assert set(body["sitac"]["supply"]) == {"blue"}
    assert body["sitac"]["supply"]["blue"]["routes"][1] == {"zone": "Tal Rifaat", "cut_off": True}
    assert "red" not in body["sitac"]["sides"] and "7654321" not in str(body["sitac"])


def test_route_full(client):
    body = sitac(client, "full")["sitac"]
    assert len(body["units"]) == 4 and groups(body["units"])[2] == "red hidden"
    assert body["units"][2]["detected"] is False
    assert body["sides"]["red"]["stock"] == 7654321 and body["supply"]["red"]["stock"] == 7654321
    assert body["supply"]["red"]["deliveries"][0]["route"] == [[36.37, 36.84]]


def test_route_red_campaign(client, tmp_path):
    state = tmp_path / "inst1" / "Missions" / "Saves" / GOOD / reader.STATE_FILE_NAME
    state.write_text("return {[\"sitac\"]=" + lua(red_campaign()) + "}", encoding="utf-8")
    public = sitac(client)["sitac"]
    assert public["player_side"] == "red" and set(public["sides"]) == {"red"}
    advanced = sitac(client, "advanced")["sitac"]
    assert groups(advanced["units"]) == ["red own", "red own untagged", "blue seen"]
    assert set(advanced["supply"]) == {"red"} and "blue hidden" not in str(advanced)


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


# ------------------------------------------------------------- the air stock (VMCT FEAT-CAMPAIGN-AIR-ECONOMY)


def air_block():
    """Both stocks per side, the air production in the supply, and a red side concentrating on Aleppo."""
    block = new_block()
    block["sides"]["blue"].update({"air": 300})
    block["sides"]["red"].update({"air": 4321, "priority_base": "Aleppo"})
    block["supply"]["blue"].update({"air_stock": 300, "air_per_hour": 480})
    block["supply"]["red"].update({"air_stock": 4321, "air_per_hour": 720})
    return block


@pytest.mark.parametrize("view", ["public", "advanced"])
def test_the_players_air_stock_leaves_beside_their_ground_stock_and_the_enemy_s_stays_home(view):
    out = reader.view_of(air_block(), view)
    assert out["sides"] == {"blue": {"resources": 600, "credits": 1915, "stock": 111, "air": 300}}
    assert "4321" not in str(out)


@pytest.mark.parametrize("view", ["public", "advanced"])
def test_the_priority_base_is_for_the_game_master_only(view):
    assert "priority_base" not in str(reader.view_of(air_block(), view))


def test_the_advanced_supply_gives_the_players_air_stock_and_production():
    blue = reader.advanced_view(air_block())["supply"]["blue"]
    assert (blue["air_stock"], blue["air_per_hour"]) == (300, 480)


def test_full_gives_both_sides_air_and_the_priority_base():
    out = reader.view_of(air_block(), "full")
    assert out["sides"]["red"]["air"] == 4321 and out["sides"]["red"]["priority_base"] == "Aleppo"
    assert out["supply"]["red"]["air_per_hour"] == 720


def test_ground_heading_speed_and_threat_leave_in_advanced_and_full_and_no_unit_in_public():
    # FEAT-CAMPAIGN-SITAC-CONTROLLER 06, 07 and 12: every unit's true heading and ground speed, an air defence unit's reach
    block = new_block()
    block["units"][1].update({"heading": 271.4, "speed": 0, "threat": 3000})
    block["units"][0].update({"heading": 45.0, "speed": 8.3})
    out = reader.advanced_view(block)["units"]
    assert (out[0]["heading"], out[0]["speed"]) == (45.0, 8.3) and "threat" not in out[0]
    assert (out[1]["heading"], out[1]["speed"], out[1]["threat"]) == (271.4, 0, 3000)
    full = reader.view_of(block, "full")["units"]
    assert (full[1]["heading"], full[1]["speed"], full[1]["threat"]) == (271.4, 0, 3000)
    assert "units" not in reader.public_view(block)


# ------------------------------------------------------------------ FEAT-CAMPAIGN-SITAC-ELEVATION


def test_the_terrain_elevation_leaves_with_zones_ground_units_and_losses():
    block = new_block()
    block["zones"][0]["elevation"] = 410
    block["units"][0]["elevation"] = 395
    block["losses"] = [{**loss("blue", "lost", True), "elevation": 380}]
    # a zone's elevation is no secret: an airfield's is on every chart
    assert reader.public_view(block)["zones"][0]["elevation"] == 410
    out = reader.advanced_view(block)
    assert out["zones"][0]["elevation"] == 410
    assert out["units"][0]["elevation"] == 395
    assert out["losses"][0]["elevation"] == 380


def test_the_live_ground_units_keep_their_elevation():
    tables = {"players": [], "aircraft": [], "units": [{**unit("blue", "garrison", "T-72B", "g", 36.4, 37.1, "Z", True),
                                                        "name": "g-1", "elevation": 395}]}
    assert reader.live_view_of(tables, "advanced", "blue")["units"][0]["elevation"] == 395


# ------------------------------------------------------------------------------ impacts (FEAT-CAMPAIGN-SITAC-WEAPONS)


IMPACTS_LUA = """
return { format_version = 1, sitac = {
  theatre = "Syria", campaign = "Bouclier", updated = 5432.1, player_side = "blue", zones = {},
  impacts = {
    { lat = 36.43, lon = 37.05, mgrs = "37S BV 12345 67890", altitude = 312, elevation = 310, at = 4805.2,
      time = 1765648795, firedAt = 4771.0, type = "AGM_88", name = "AGM-88C HARM", category = "missile",
      shooter = "Zip", shooterType = "F-16C_50", side = "blue", count = 1,
      target = { type = "Kub 1S91 str", side = "red" } },
    { lat = 36.40, lon = 37.00, altitude = 900, elevation = 300, at = 4900, category = "rocket", count = 19,
      side = "red", shooter = "Hind 1", shooterType = "Mi-24P", type = "S_8KOM" },
  },
} }
"""


def test_impacts_are_the_game_masters_only():
    block = reader.parse_state(IMPACTS_LUA)
    impacts = reader.view_of(block, "full")["impacts"]
    assert [i["type"] for i in impacts] == ["AGM_88", "S_8KOM"]
    assert impacts[0]["target"] == {"type": "Kub 1S91 str", "side": "red"}
    assert impacts[1]["count"] == 19
    assert "impacts" not in reader.view_of(block, "advanced")
    assert "impacts" not in reader.view_of(block, "public")


def test_a_mission_with_no_impact_yet_reads_an_empty_list():
    block = reader.parse_state(IMPACTS_LUA.replace("impacts = {", "impacts = {}, ignored = {", 1))
    assert reader.view_of(block, "full")["impacts"] == []
