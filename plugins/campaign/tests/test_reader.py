"""The campaign reader: discovery, Lua -> JSON, cleaning, the cache and fallbacks, the public view.

Fixtures are copies of the persistent-campaign test states of the SITAC project (made-up data).
"""
import asyncio
import shutil
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

pytest.importorskip("lupa")

from plugins.campaign import reader  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "Saves"
GOOD = "Bouclier de l_Oronte"
OLD = "Old Campaign"


def text_of(folder: Path) -> str:
    return (folder / reader.STATE_FILE_NAME).read_text(encoding="utf-8")


@pytest.fixture
def saves(tmp_path):
    """A Saves folder with the two fixture campaigns, a backup copy, and a folder of an unrelated kind."""
    root = tmp_path / "Saves"
    shutil.copytree(FIXTURES, root)
    shutil.copytree(root / GOOD, root / "Bouclier.before-reset-20261118")
    (root / "Other").mkdir()
    (root / "Other" / "foothold.status").write_text("x")
    return root


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------------------ names


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\b", "C:", "C:evil", "../x", "a\0b"])
def test_hostile_names_are_not_plain(name):
    assert not reader.is_plain_name(name)


def test_key_round_trip_and_rejections():
    assert reader.split_campaign_key("inst@Northern Syria") == ("inst", "Northern Syria")
    for key in ["inst", "a@b@c", "..@x", "x@..", "x@a/b", "x@C:", "@x", "x@", "a\\b@c"]:
        assert reader.split_campaign_key(key) is None


# ------------------------------------------------------------------------- discovery


def test_find_campaigns_lists_only_sitac_folders(saves):
    found = reader.find_campaigns([reader.InstanceSource("srv", saves)])
    # no "Old Campaign" (no sitac block), no foothold folder
    assert [c.key for c in found] == [f"srv@{GOOD}", "srv@Bouclier.before-reset-20261118"]


def test_find_campaigns_exclude_and_allow_list(saves):
    src = [reader.InstanceSource("srv", saves), reader.InstanceSource("other", saves)]
    found = reader.find_campaigns(src, only_instances=["srv"], folders_exclude=r"\.before-reset-")
    assert [c.key for c in found] == [f"srv@{GOOD}"]


def test_find_campaigns_missing_saves_and_bad_instance(tmp_path, saves):
    src = [reader.InstanceSource("gone", tmp_path / "nope"), reader.InstanceSource("a@b", saves),
           reader.InstanceSource("..", saves)]
    assert reader.find_campaigns(src) == []


def test_find_campaigns_sees_the_temporary_only(saves):
    folder = saves / "Tmp"
    folder.mkdir()
    (folder / "persistent.state.tmp").write_text(text_of(saves / GOOD), encoding="utf-8")
    assert "srv@Tmp" in [c.key for c in reader.find_campaigns([reader.InstanceSource("srv", saves)])]


# -------------------------------------------------------------------------- lua_to_json


class FakeTable:
    def __init__(self, data):
        self._data = data

    def items(self):
        return self._data.items()


def test_lua_to_json_list_object_and_empty():
    assert reader.lua_to_json(FakeTable({1: "a", 2: "b"})) == ["a", "b"]
    assert reader.lua_to_json(FakeTable({2: "b", 1: "a"})) == ["a", "b"]
    assert reader.lua_to_json(FakeTable({3: "c", 1: "a"})) == ["a", "c"]  # a list with holes: by index
    assert reader.lua_to_json(FakeTable({0: "a", 1: "b"})) == {"0": "a", "1": "b"}  # not positive: an object
    assert reader.lua_to_json(FakeTable({"x": 1, 1: 2})) == {"x": 1, "1": 2}
    assert reader.lua_to_json(FakeTable({})) == []
    for key in ("playerStats", "sides", "bullseye", "capture"):
        assert reader.lua_to_json(FakeTable({}), key) == {}
        assert reader.lua_to_json(FakeTable({key: FakeTable({})})) == {key: {}}
    assert reader.lua_to_json(FakeTable({"zones": FakeTable({})})) == {"zones": []}
    assert reader.lua_to_json(1.5) == 1.5 and reader.lua_to_json("s") == "s"


def test_a_sparse_list_stays_a_list_and_is_logged_once(caplog):
    reader._sparse_logged.clear()
    code = ('return {["sitac"]={["units"]={[1]={["side"]="blue",["group"]="a"},[3]={["side"]="blue",["group"]="c"}},'
            '["zones"]={[2]={["name"]="Z",["lat"]=1,["lon"]=2}}}}')
    with caplog.at_level("WARNING"):
        block = reader.parse_state(code)
        reader.parse_state(code)
    assert [u["group"] for u in block["units"]] == ["a", "c"]
    assert [u["group"] for u in reader.advanced_view(block)["units"]] == ["a", "c"]
    assert [z["name"] for z in block["zones"]] == ["Z"]
    logged = sorted(r.getMessage() for r in caplog.records if "holes" in r.getMessage())
    assert len(logged) == 2 and "units" in logged[0] and "zones" in logged[1]  # once per key, not per read


def test_parse_state_real_fixture():
    block = reader.parse_state(text_of(FIXTURES / GOOD))
    assert block["theatre"] == "Syria"
    assert [z["name"] for z in block["zones"]][:2] == ["Minakh", "Tal Rifaat"]
    assert block["connections"][0] == ["Minakh", "Tal Rifaat"]
    assert block["front"][0] == [[36.485, 36.7], [36.485, 37.1]]
    assert block["sides"]["blue"]["credits"] == 1915
    assert block["playerStats"]["Zip"]["Points"] == 420
    assert block["support"][2] == {"alive": False, "name": "Texaco"}


def test_state_runs_with_no_environment():
    code = 'return {sitac = {theatre = (os == nil and io == nil and print == nil) and "bare" or "leak"}}'
    assert reader.parse_state(code)["theatre"] == "bare"


def test_parse_errors():
    with pytest.raises(reader.CampaignError) as e:
        reader.parse_state(text_of(FIXTURES / OLD))
    assert (e.value.status, e.value.reason) == (404, "no_sitac_block")
    for bad in ["return {", "garbage", "return 5", 'return {["sitac"]={["zones"]={']:
        with pytest.raises(reader.CampaignError) as e:
            reader.parse_state(bad)
        assert (e.value.status, e.value.reason) in {(503, "state_unreadable"), (404, "no_sitac_block")}
    with pytest.raises(reader.CampaignError) as e:
        reader.parse_state("return {")
    assert e.value.reason == "state_unreadable"


# ---------------------------------------------------------------------------- cleaning


def test_clean_block_drops_malformed_entries_only():
    block = {
        "zones": [{"name": "A", "lat": 1, "lon": 2}, {"lat": 1, "lon": 2}, {"name": "B", "lat": "x", "lon": 2},
                  {"name": "C", "lat": 1}, "junk"],
        "connections": [["A", "B"], ["A"], ["A", 2], "x"],
        "front": [[[1, 2], [3, 4]], [[1, 2]], [[1, 2], [3, "x"]]],
        "territory": [{"zone": "A", "polygon": [[1, 2], [3, 4], [5, 6]]},
                      {"zone": "B", "polygon": [[1, 2], [3, 4]]},
                      {"polygon": [[1, 2], [3, 4], [5, 6]]},
                      {"zone": "D", "polygon": [[1, 2], [3, 4], [5, 6], "bad"]}],
        "extra": {"kept": True},
    }
    out = reader.clean_block(block)
    assert [z["name"] for z in out["zones"]] == ["A"]
    assert out["connections"] == [["A", "B"]]
    assert out["front"] == [[[1, 2], [3, 4]]]
    assert [c["zone"] for c in out["territory"]] == ["A", "D"]
    assert len(out["territory"][1]["polygon"]) == 3
    assert out["extra"] == {"kept": True}
    assert "zones" not in reader.clean_block({"theatre": "x"})  # absent stays absent


# --------------------------------------------------------------------------- public view

#: every key path the public view may ever show (list levels are transparent)
ALLOWED_PATHS = {
    ("theatre",), ("campaign",), ("updated",), ("player_side",), ("connections",), ("front",), ("zones",), ("territory",),
    ("zones", "name"), ("zones", "kind"), ("zones", "lat"), ("zones", "lon"), ("zones", "owner"),
    ("zones", "mgrs"), ("zones", "waypoint"), ("zones", "awake"), ("zones", "capture"), ("zones", "capture", "side"),
    ("territory", "zone"), ("territory", "owner"), ("territory", "polygon"),
    ("convoys",), ("players",), ("support",), ("sides",),
    ("convoys", "side"), ("convoys", "from"), ("convoys", "to"), ("convoys", "units"),
    ("players", "playerName"), ("players", "unitType"), ("players", "coalition"), ("players", "latitude"),
    ("players", "longitude"), ("players", "altitude"), ("players", "pressure_altitude"),
    ("support", "name"), ("support", "kind"), ("support", "side"), ("support", "alive"), ("support", "latitude"),
    ("support", "longitude"), ("support", "altitude"), ("support", "pressure_altitude"), ("support", "frequency"),
    ("support", "tacan"),
    ("sides", "blue"), ("sides", "blue", "resources"), ("sides", "blue", "credits"), ("sides", "blue", "stock"),
    ("sides", "blue", "air"),
    ("missions",), ("missions", "id"), ("missions", "kind"), ("missions", "zone"), ("missions", "reward"),
    ("missions", "by"), ("missions", "ends"), ("missions", "title"), ("missions", "description"),
    ("ejectedPilots",), ("ejectedPilots", "playerName"), ("ejectedPilots", "latitude"), ("ejectedPilots", "longitude"),
    ("ejectedPilots", "altitude"), ("ejectedPilots", "elevation"), ("ejectedPilots", "lostCredits"),
    ("playerStats",), ("playerStats", "Zip"),
    *(("playerStats", "Zip", stat) for stat in ("Points", "Air", "SAM", "Ground Units", "Infantry", "Structure",
                                                "Deaths", "Warehouse delivery")),
}


def key_paths(value, path=()):
    if isinstance(value, list):
        for item in value:
            yield from key_paths(item, path)
    elif isinstance(value, dict):
        for k, v in value.items():
            yield path + (k,)
            yield from key_paths(v, path + (k,))


def test_public_view_only_shows_whitelisted_paths_even_for_new_fields():
    block = reader.parse_state(text_of(FIXTURES / GOOD))
    # a field added tomorrow, at every level, must not leak
    block["newSecret"] = 1
    block["zones"][0]["newZoneSecret"] = 1
    block["zones"][1]["capture"]["newSecret"] = 1
    block["territory"][0]["newCellSecret"] = 1
    block["bullseye"] = {"lat": 1, "lon": 2}
    public = reader.public_view(block)
    assert set(public) <= {"theatre", "campaign", "updated", "player_side", "zones", "connections", "front", "territory",
                           "bullseye", "convoys", "players", "support", "sides", "missions", "playerStats",
                           "ejectedPilots"}
    paths = set(key_paths({k: v for k, v in public.items() if k != "bullseye"}))
    assert paths <= ALLOWED_PATHS, paths - ALLOWED_PATHS
    assert public["bullseye"] == {"lat": 1, "lon": 2}


def test_public_view_drops_the_live_intelligence():
    block = reader.parse_state(text_of(FIXTURES / GOOD))
    public = reader.public_view(block)
    assert "garrison" not in public["zones"][0] and "structures" not in public["zones"][2]
    assert public["zones"][1]["capture"] == {"side": "blue"}  # the seconds are dropped
    assert "seconds" not in str(public)
    assert public["sides"] == {"blue": {"resources": 600, "credits": 1915}}  # the red stock stays home


AIRFIELD_WEATHER = {"qnh_hpa": 1016, "qnh_inhg": 30.0, "qfe_hpa": 970, "qfe_inhg": 28.64, "temperature_c": 15,
                    "wind_from_true": 90, "wind_from_mag": 85, "wind_kt": 15, "wind_mps": 8, "calm": False,
                    "runway": "09", "clouds": {"coverage": "BKN", "base_ft": 3000}}


@pytest.mark.parametrize("view", ["public", "advanced"])
def test_airfield_weather_leaves_in_every_view(view):
    block = reader.parse_state(text_of(FIXTURES / GOOD))
    weather = dict(AIRFIELD_WEATHER, newWeatherSecret=1)
    weather["clouds"] = dict(weather["clouds"], newCloudSecret=1)
    block["zones"][0]["weather"] = weather
    zones = reader.view_of(block, view)["zones"]
    assert zones[0]["weather"] == AIRFIELD_WEATHER  # a key added to the weather later stays home
    assert "weather" not in zones[1]  # a zone without weather (a town, a FARP) gets none


@pytest.mark.parametrize("view", ["public", "advanced"])
def test_airfield_weather_without_runway_or_clouds_stays_without(view):
    block = reader.parse_state(text_of(FIXTURES / GOOD))
    block["zones"][0]["weather"] = {"qnh_hpa": 1016}
    assert reader.view_of(block, view)["zones"][0]["weather"] == {"qnh_hpa": 1016}


@pytest.mark.parametrize("view", ["public", "advanced"])
def test_cavok_clouds_leave_without_a_base(view):
    block = reader.parse_state(text_of(FIXTURES / GOOD))
    block["zones"][0]["weather"] = {"clouds": {"coverage": "CAVOK"}}
    assert reader.view_of(block, view)["zones"][0]["weather"] == {"clouds": {"coverage": "CAVOK"}}


@pytest.mark.parametrize("view", ["public", "advanced"])
def test_mission_clouds_leave_in_every_view(view):
    block = reader.parse_state(text_of(FIXTURES / GOOD))
    block["weather"] = {"clouds": {"coverage": "BKN", "base_ft": 7500, "newCloudSecret": 1}, "newWeatherSecret": 1}
    assert reader.view_of(block, view)["weather"] == {"clouds": {"coverage": "BKN", "base_ft": 7500}}


MISSION_WEATHER = {"qnh_hpa": 1016, "qnh_inhg": 30.0, "temperature_c": 15, "wind_from_true": 90, "wind_from_mag": 85,
                   "wind_kt": 15, "wind_mps": 8, "calm": False, "visibility_m": 10000,
                   "clouds": {"coverage": "FEW", "base_ft": 3000}}


@pytest.mark.parametrize("view", ["public", "advanced"])
def test_mission_weather_leaves_in_every_view(view):
    # FEAT-CAMPAIGN-SITAC-WEATHER 05: the panel's one source, the ATIS at sea level
    block = reader.parse_state(text_of(FIXTURES / GOOD))
    weather = dict(MISSION_WEATHER, newWeatherSecret=1, qfe_hpa=1016, runway="09")
    weather["clouds"] = dict(weather["clouds"], newCloudSecret=1)
    block["weather"] = weather
    # a key added later stays home; an airfield's QFE and runway mean nothing at sea level
    assert reader.view_of(block, view)["weather"] == MISSION_WEATHER


@pytest.mark.parametrize("view", ["public", "advanced"])
def test_mission_weather_without_clouds_or_not_a_table_stays_out(view):
    block = reader.parse_state(text_of(FIXTURES / GOOD))
    block["weather"] = {"newWeatherSecret": 1}
    assert reader.view_of(block, view)["weather"] == {}
    block["weather"] = "x"
    assert "weather" not in reader.view_of(block, view)
    del block["weather"]
    assert "weather" not in reader.view_of(block, view)


def test_mission_clouds_stay_in_the_full_view():
    block = reader.parse_state(text_of(FIXTURES / GOOD))
    block["weather"] = {"clouds": {"coverage": "CAVOK"}}
    assert reader.view_of(block, "full")["weather"] == {"clouds": {"coverage": "CAVOK"}}


# ----------------------------------------------------------------------- cache and fallbacks


def test_read_parses_once_per_change(saves, monkeypatch):
    r = reader.StateReader()
    path = saves / GOOD / reader.STATE_FILE_NAME
    calls = []
    real = reader.parse_state
    monkeypatch.setattr(reader, "parse_state", lambda code: calls.append(1) or real(code))

    async def go():
        return await asyncio.gather(*[r.read(path) for _ in range(10)])

    results = run(go())
    assert len(calls) == 1 and all(x.block["theatre"] == "Syria" for x in results)
    run(r.read(path))
    assert len(calls) == 1  # unchanged (mtime_ns, size)
    path.write_text(path.read_text(encoding="utf-8").replace('["theatre"]="Syria"', '["theatre"]="Cauc"'),
                    encoding="utf-8")
    assert run(r.read(path)).block["theatre"] == "Cauc" and len(calls) == 2


def test_read_falls_back_to_the_temporary_when_the_state_is_missing(saves):
    path = saves / GOOD / reader.STATE_FILE_NAME
    path.rename(reader.temporary_path(path))
    got = run(reader.StateReader().read(path))
    assert got.block["theatre"] == "Syria" and not got.from_cache_only


def test_read_falls_back_to_the_temporary_when_the_state_is_cut_short(saves):
    path = saves / GOOD / reader.STATE_FILE_NAME
    whole = path.read_text(encoding="utf-8")
    reader.temporary_path(path).write_text(whole, encoding="utf-8")
    path.write_text(whole[: len(whole) // 2], encoding="utf-8")
    assert run(reader.StateReader().read(path)).block["theatre"] == "Syria"


def test_read_serves_the_last_good_parse_when_both_files_go(saves):
    r = reader.StateReader()
    path = saves / GOOD / reader.STATE_FILE_NAME

    async def go():
        await r.read(path)
        path.unlink()
        gone = await r.read(path)
        path.write_text("return {", encoding="utf-8")  # unreadable, the cache still answers
        return gone, await r.read(path)

    gone, cut = run(go())
    assert gone.from_cache_only and gone.block["theatre"] == "Syria" and cut.from_cache_only


def test_read_errors_without_a_cache(saves):
    path = saves / GOOD / reader.STATE_FILE_NAME
    path.unlink()
    with pytest.raises(reader.CampaignError) as e:
        run(reader.StateReader().read(path))
    assert (e.value.status, e.value.reason) == (503, "state_missing")
    path.write_text("return {", encoding="utf-8")
    with pytest.raises(reader.CampaignError) as e:
        run(reader.StateReader().read(path))
    assert (e.value.status, e.value.reason) == (503, "state_unreadable")
    with pytest.raises(reader.CampaignError) as e:
        run(reader.StateReader().read(saves / OLD / reader.STATE_FILE_NAME))
    assert (e.value.status, e.value.reason) == (404, "no_sitac_block")


# ------------------------------------------------------------- two slots (FEAT-CAMPAIGN-SAVE-INCREMENTAL)


def slot_text(seq, theatre="Syria", keyword_seq="same"):
    """A state as the slot writer writes it: ``seq`` first in the table, the keyword on the last line."""
    body = text_of(FIXTURES / GOOD).replace('["theatre"]="Syria"', f'["theatre"]="{theatre}"')
    assert body.startswith("return {")
    text = f'return {{["seq"]={seq},' + body[len("return {"):].rstrip("\n")
    keyword = seq if keyword_seq == "same" else keyword_seq
    return text + (f"\n-- VEAF-STATE-COMPLETE {keyword}\n" if keyword is not None else "\n")


def cut(text):
    return text[: len(text) // 2]


@pytest.fixture
def folder(tmp_path):
    root = tmp_path / "Saves" / "Camp"
    root.mkdir(parents=True)
    return root


def slot_a(folder):
    return folder / reader.STATE_FILE_NAME


def slot_b(folder):
    return reader.second_slot_path(slot_a(folder))


def read_theatre(folder, r=None):
    return run((r or reader.StateReader()).read(slot_a(folder))).block["theatre"]


def test_slot_kinds():
    assert reader.slot_kind(slot_text(4)) == ("complete", 4)
    assert reader.slot_kind(cut(slot_text(4))) == ("cut", 4)
    assert reader.slot_kind(slot_text(4, keyword_seq=3)) == ("cut", 4)  # keyword of another save
    assert reader.slot_kind(slot_text(4, keyword_seq=None)) == ("cut", 4)
    assert reader.slot_kind(text_of(FIXTURES / GOOD)) == ("legacy", None)
    assert reader.slot_kind(text_of(FIXTURES / GOOD) + "\n-- VEAF-STATE-COMPLETE 2\n") == ("cut", None)


@pytest.mark.parametrize("which", [slot_a, slot_b])
def test_one_whole_slot_is_served(folder, which):
    which(folder).write_text(slot_text(3, "One"), encoding="utf-8")
    assert read_theatre(folder) == "One"


@pytest.mark.parametrize("which", [slot_a, slot_b])
def test_a_cut_slot_alone_is_never_served(folder, which):
    which(folder).write_text(cut(slot_text(3)), encoding="utf-8")
    with pytest.raises(reader.CampaignError) as e:
        run(reader.StateReader().read(slot_a(folder)))
    assert (e.value.status, e.value.reason) == (503, "state_unreadable")


@pytest.mark.parametrize("newer", [slot_a, slot_b])
def test_two_whole_slots_the_newer_wins(folder, newer):
    older = slot_b if newer is slot_a else slot_a
    newer(folder).write_text(slot_text(8, "Newer"), encoding="utf-8")
    older(folder).write_text(slot_text(7, "Older"), encoding="utf-8")
    assert read_theatre(folder) == "Newer"


@pytest.mark.parametrize("newer", [slot_a, slot_b])
def test_a_cut_newer_slot_and_a_whole_older_one(folder, newer):
    older = slot_b if newer is slot_a else slot_a
    newer(folder).write_text(cut(slot_text(9, "Newer")), encoding="utf-8")
    older(folder).write_text(slot_text(8, "Older"), encoding="utf-8")
    got = run(reader.StateReader().read(slot_a(folder)))
    assert got.block["theatre"] == "Older" and not got.from_cache_only


def test_a_slot_whose_keyword_names_another_save_is_not_whole(folder):
    slot_a(folder).write_text(slot_text(9, "Mismatch", keyword_seq=5), encoding="utf-8")
    slot_b(folder).write_text(slot_text(4, "Whole"), encoding="utf-8")
    assert read_theatre(folder) == "Whole"


def test_a_legacy_file_alone_is_served(folder):
    slot_a(folder).write_text(text_of(FIXTURES / GOOD), encoding="utf-8")
    assert read_theatre(folder) == "Syria"


def test_a_legacy_file_while_the_first_slot_is_drained(folder):
    # the first save after the upgrade goes to the second slot; the legacy file is the last whole one
    slot_a(folder).write_text(text_of(FIXTURES / GOOD), encoding="utf-8")
    slot_b(folder).write_text(cut(slot_text(1, "Cut")), encoding="utf-8")
    assert read_theatre(folder) == "Syria"
    slot_b(folder).write_text(slot_text(1, "Done"), encoding="utf-8")
    assert read_theatre(folder) == "Done"  # a whole slot is worth more than the legacy file


def test_a_cut_slot_and_a_whole_temporary_serves_the_temporary(folder):
    # the writer's reload takes the whole legacy .tmp whatever persistent.state holds, a cut slot included
    slot_a(folder).write_text(cut(slot_text(5, "Cut")), encoding="utf-8")
    reader.temporary_path(slot_a(folder)).write_text(text_of(FIXTURES / GOOD).replace("Syria", "Tmp"),
                                                     encoding="utf-8")
    got = run(reader.StateReader().read(slot_a(folder)))
    assert got.block["theatre"] == "Tmp" and not got.from_cache_only


def test_a_cut_legacy_file_and_a_whole_temporary_serves_the_temporary(folder):
    whole = text_of(FIXTURES / GOOD)
    slot_a(folder).write_text(cut(whole), encoding="utf-8")
    reader.temporary_path(slot_a(folder)).write_text(whole.replace("Syria", "Tmp"), encoding="utf-8")
    assert read_theatre(folder) == "Tmp"


def test_a_cut_slot_tmp_is_never_read_as_a_slot(folder):
    # a .tmp that is itself a slot is not a legacy file
    slot_a(folder).write_text(cut(slot_text(5)), encoding="utf-8")
    reader.temporary_path(slot_a(folder)).write_text(slot_text(4, "TmpSlot"), encoding="utf-8")
    with pytest.raises(reader.CampaignError) as e:
        run(reader.StateReader().read(slot_a(folder)))
    assert e.value.reason == "state_unreadable"


def half_a_character(text):
    """The bytes of a file cut in the middle of a two-byte UTF-8 character (a player's name)."""
    data = text.replace('["playerName"]="Zip"', '["playerName"]="Zé"').encode("utf-8")
    at = data.index("é".encode("utf-8")) + 1
    return data[:at]


def test_a_slot_cut_in_the_middle_of_a_character_is_cut_not_an_error(folder):
    slot_a(folder).write_bytes(half_a_character(slot_text(5)))
    with pytest.raises(reader.CampaignError) as e:
        run(reader.StateReader().read(slot_a(folder)))
    assert (e.value.status, e.value.reason) == (503, "state_unreadable")
    slot_b(folder).write_text(slot_text(4, "Whole"), encoding="utf-8")
    assert read_theatre(folder) == "Whole"


def test_a_legacy_file_cut_in_the_middle_of_a_character_falls_back_on_the_temporary(folder):
    whole = text_of(FIXTURES / GOOD)
    slot_a(folder).write_bytes(half_a_character(whole))
    reader.temporary_path(slot_a(folder)).write_text(whole.replace("Syria", "Tmp"), encoding="utf-8")
    assert read_theatre(folder) == "Tmp"


def test_no_whole_slot_serves_the_last_whole_copy_in_memory(folder):
    r = reader.StateReader()
    slot_a(folder).write_text(slot_text(1, "First"), encoding="utf-8")
    assert read_theatre(folder, r) == "First"
    slot_a(folder).write_text(cut(slot_text(3, "Cut")), encoding="utf-8")  # crash during a drain, no slot b
    got = run(r.read(slot_a(folder)))
    assert got.block["theatre"] == "First" and got.from_cache_only


def test_slots_are_cached_by_mtime_and_size(folder, monkeypatch):
    calls = []
    real = reader.parse_state
    monkeypatch.setattr(reader, "parse_state", lambda code: calls.append(code[:20]) or real(code))
    slot_a(folder).write_text(slot_text(1, "A1"), encoding="utf-8")
    slot_b(folder).write_text(slot_text(2, "B2"), encoding="utf-8")
    r = reader.StateReader()
    assert read_theatre(folder, r) == "B2"
    parsed = len(calls)
    assert read_theatre(folder, r) == "B2" and len(calls) == parsed  # neither moved: nothing parsed
    slot_a(folder).write_text(cut(slot_text(3, "A3")), encoding="utf-8")  # a drain into the older slot
    assert read_theatre(folder, r) == "B2" and len(calls) == parsed  # a cut slot is never parsed
    slot_a(folder).write_text(slot_text(3, "A3"), encoding="utf-8")
    assert read_theatre(folder, r) == "A3" and len(calls) == parsed + 1  # only the slot that moved


def test_find_campaigns_sees_the_second_slot_only(saves):
    folder = saves / "SlotB"
    folder.mkdir()
    reader.second_slot_path(folder / reader.STATE_FILE_NAME).write_text(slot_text(1), encoding="utf-8")
    assert "srv@SlotB" in [c.key for c in reader.find_campaigns([reader.InstanceSource("srv", saves)])]


# -------------------------------------------------------------------------------- envelope


def envelope(status, age, view="public", cached=False):
    now = time.time()
    camp = reader.Campaign(f"srv@{GOOD}", "srv", GOOD, Path("x"))
    block = reader.parse_state(text_of(FIXTURES / GOOD))
    return reader.build_envelope(camp, "My Server", status, reader.StateRead(block, now - age, cached),
                                 view=view, stale_seconds=600, now=now)


def test_envelope_stale_rules():
    assert envelope("Running", 30)["stale"] is False
    assert envelope("Paused", 30)["stale"] is False
    assert envelope("Running", 700)["stale"] is True
    assert envelope("Shutdown", 5)["stale"] is True
    assert envelope("Unknown", 5)["stale"] is True
    assert envelope("Running", 5, cached=True)["stale"] is True


def test_envelope_fields_and_views():
    e = envelope("Running", 42)
    assert e["key"] == f"srv@{GOOD}" and e["campaign"] == "Bouclier de l'Oronte" and e["theatre"] == "Syria"
    assert e["view"] == "public" and e["age_seconds"] == 42 and e["updated_at"].endswith("Z")
    assert "garrison" not in e["sitac"]["zones"][0] and "red" not in e["sitac"]["sides"]
    assert "garrison" in envelope("Running", 1, view="full")["sitac"]["zones"][0]
    assert "garrison" not in envelope("Running", 1, view="advanced")["sitac"]["zones"][0]
