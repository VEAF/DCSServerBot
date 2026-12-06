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
    ("theatre",), ("campaign",), ("updated",), ("connections",), ("front",), ("zones",), ("territory",),
    ("zones", "name"), ("zones", "kind"), ("zones", "lat"), ("zones", "lon"), ("zones", "owner"),
    ("zones", "mgrs"), ("zones", "waypoint"), ("zones", "awake"), ("zones", "capture"), ("zones", "capture", "side"),
    ("territory", "zone"), ("territory", "owner"), ("territory", "polygon"),
    ("convoys",), ("players",), ("support",), ("sides",),
    ("convoys", "side"), ("convoys", "from"), ("convoys", "to"), ("convoys", "units"),
    ("players", "playerName"), ("players", "unitType"), ("players", "coalition"), ("players", "latitude"),
    ("players", "longitude"), ("players", "altitude"),
    ("support", "name"), ("support", "kind"), ("support", "side"), ("support", "alive"), ("support", "latitude"),
    ("support", "longitude"), ("support", "altitude"), ("support", "frequency"), ("support", "tacan"),
    ("sides", "blue"), ("sides", "blue", "resources"), ("sides", "blue", "credits"), ("sides", "blue", "stock"),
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
    assert set(public) <= {"theatre", "campaign", "updated", "zones", "connections", "front", "territory",
                           "bullseye", "convoys", "players", "support", "sides"}
    paths = set(key_paths({k: v for k, v in public.items() if k != "bullseye"}))
    assert paths <= ALLOWED_PATHS, paths - ALLOWED_PATHS
    assert public["bullseye"] == {"lat": 1, "lon": 2}


def test_public_view_drops_the_live_intelligence():
    block = reader.parse_state(text_of(FIXTURES / GOOD))
    public = reader.public_view(block)
    for secret in ("playerStats", "ejectedPilots", "missions"):
        assert secret in block and secret not in public
    assert "garrison" not in public["zones"][0] and "structures" not in public["zones"][2]
    assert public["zones"][1]["capture"] == {"side": "blue"}  # the seconds are dropped
    assert "seconds" not in str(public)
    assert public["sides"] == {"blue": {"resources": 600, "credits": 1915}}  # the red stock stays home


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
    assert "playerStats" not in e["sitac"] and "red" not in e["sitac"]["sides"]
    assert "playerStats" in envelope("Running", 1, view="full")["sitac"]
    assert "playerStats" not in envelope("Running", 1, view="advanced")["sitac"]
