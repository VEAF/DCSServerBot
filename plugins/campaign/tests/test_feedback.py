"""Tests of David's feedback on the live map (VMCT FEAT-SITAC-LIVE-FEEDBACK): the enemy's names stay home, a DCS server
that was not restarted since an update is told as such, the airfields have a side, and the tactical notes outlive a
restart of the mission."""
import asyncio
import json

import pytest

pytest.importorskip("lupa")
pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from plugins.campaign import actions, notes, reader  # noqa: E402
from plugins.campaign.tests.conftest import real_mask  # noqa: E402
from plugins.campaign.tests.test_commands_lua import MISSION_WITH_LIVE, hook, lupa, mission_script, run_in_mission  # noqa: E402
from plugins.campaign.tests.test_server_live import (HEAD, SERVER, client, clock, feed_ot, get_live, ground, pilot,  # noqa: E402, F401
                                                     service, verifier, wall, world)

# ------------------------------------------------------------------------------ the enemy's names


@pytest.fixture
def masks(monkeypatch):
    monkeypatch.setattr(reader, "_mask", real_mask)


def lease(client):  # noqa: F811
    assert client.post("/serverapi/campaign/live/lease", params={"server": SERVER}, headers=HEAD).status_code == 200


def test_the_controllers_table_names_no_enemy(client, service, masks):  # noqa: F811
    lease(client)
    feed_ot(service)
    body = get_live(client, view="advanced", side="blue").json()
    text = json.dumps(body)
    for name in ("Red-seen", "Bandit-1", "Bob-unit"):
        assert name not in text
    enemy = next(u for u in body["units"] if u["side"] == "red")
    assert "group" not in enemy and enemy["name"].startswith("enemy-") and enemy["type"] == "T-72B"
    ours = next(u for u in body["units"] if u["side"] == "blue")
    assert (ours["name"], ours["group"]) == ("Blue-1", "G")
    # the pilot himself is known: he is in the server's list of players
    assert {p["playerName"] for p in body["players"]} == {"Zip", "Bob"}


def test_an_enemy_keeps_its_neutral_name_from_a_read_to_the_next_and_its_group_too(client, service, masks):  # noqa: F811
    lease(client)
    units = [ground("Kub-1", "red", True, True), ground("Kub-2", "red", True, True)]
    service.feed.on_units("inst2", {"pass": 1, "first": 1, "last": True, "units": units})
    first = get_live(client, view="advanced").json()["units"]
    service.feed.on_units("inst2", {"pass": 2, "first": 1, "last": True, "units": list(reversed(units))})
    second = get_live(client, view="advanced").json()["units"]
    assert [u["name"] for u in first] == [u["name"] for u in reversed(second)]
    assert first[0]["name"] != first[1]["name"] and first[0]["group_id"] == first[1]["group_id"]


def test_the_game_master_still_reads_the_names(client, service, masks):  # noqa: F811
    lease(client)
    feed_ot(service)
    body = get_live(client, view="full").json()
    assert {"Red-seen", "Red-hidden"} <= {u["name"] for u in body["units"]} and body["units"][1]["group"] == "G"


def test_a_campaigns_save_names_no_enemy_either(masks):
    block = {"player_side": "blue", "units": [{**ground("x", "red", 0, 0), "detected": True}],
             "losses": [{"side": "red", "group": "SA-6 nord", "detected": True}]}
    out = reader.advanced_view(block)
    assert "group" not in out["units"][0] and "group" not in out["losses"][0] and "SA-6" not in json.dumps(out)


# ------------------------------------------------------------------------------ a DCS server not restarted


def act(client, **body):  # noqa: F811
    return client.post("/serverapi/campaign/action", params={"server": SERVER, "user": "Zip", "role": "game_master"},
                       json={"kind": "marker", "lat": 42, "lon": 41, "text": "-shell", **body}, headers=HEAD)


def silent(world):  # noqa: F811
    async def send_action(instance, request):
        world.sent.append((instance, request))
        return True
    world.service._send_action = send_action


def test_a_hook_that_never_told_its_version_is_outdated(client, service, world):  # noqa: F811
    silent(world)
    r = act(client)
    assert (r.status_code, r.json()["reason"]) == (409, "hook_outdated")
    assert service.answers._waiting == {}


def test_a_hook_that_answers_without_a_version_still_runs_the_action(client, world):  # noqa: F811
    assert act(client).json()["ok"] is True


def test_a_current_hook_whose_mission_is_silent_is_no_answer(client, service, world):  # noqa: F811
    async def send_action(instance, request):
        asyncio.get_running_loop().call_soon(service.hook_told, instance, {"version": actions.HOOK_VERSION})
        return True
    service._send_action = send_action
    r = act(client)
    assert (r.status_code, r.json()["reason"]) == (504, "no_answer")


def test_an_older_version_is_refused_before_anything_is_sent(client, service, world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(actions, "HOOK_VERSION", 3)
    service.hook_told("inst2", {"version": 2})
    r = act(client)
    assert (r.status_code, r.json()["reason"], world.sent) == (409, "hook_outdated", [])


def run_hook(command, request):
    runtime = hook()
    runtime.globals().dcsbot[command](runtime.table_from(request, recursive=True))
    return runtime


@pytest.mark.parametrize("command, request_", [
    ("campaignRealtimeLease", {"seconds": 60}), ("campaignAction", {"id": "a", "kind": "marker"}),
    ("campaignNotes", {"theatre": "Syria", "first": True, "last": True, "notes": []}),
    ("campaignPoint", {"lat": 35, "lon": 36})])
def test_the_hook_tells_its_version_with_each_command(command, request_):
    runtime = run_hook(command, request_)
    told = runtime.globals().bot[1]
    assert (told.command, told.version) == ("campaignHook", actions.HOOK_VERSION)


# ------------------------------------------------------------------------------ the airfields


AIRFIELDS = [{"id": 16, "name": "Incirlik", "side": "blue"}, {"id": 21, "name": "Hatay", "side": "neutral"},
             {"id": 7, "name": "Damascus", "side": "red"}]


def test_the_airfields_go_to_each_view(client, service):  # noqa: F811
    lease(client)
    assert get_live(client).json()["airfields"] is None
    service.feed.on_airfields("inst2", {"airfields": AIRFIELDS})
    assert get_live(client).json()["airfields"] == AIRFIELDS
    assert get_live(client, view="advanced").json()["airfields"] == [AIRFIELDS[0]]
    assert get_live(client, view="advanced", side="red").json()["airfields"] == [AIRFIELDS[2]]


# ------------------------------------------------------------------------------ the tactical notes


NOTE = {"id": "7", "side": "blue", "kind": "attack", "text": "SA-6 détruit ?", "author": "Zip", "lat": 35.5, "lon": 36.5}


@pytest.fixture
def drawn(service):  # noqa: F811
    sent = []

    async def send_notes(instance, message):
        # what the mission does: it answers the last message of a set that carries an id
        request_id = message.pop("id", None)
        sent.append((instance, message))
        if message["last"] and request_id and service.mission_draws is not None:
            service.answers.answer({"id": request_id, "ok": service.mission_draws})
        return True
    service._send_notes = send_notes
    service.mission_draws = True
    return sent


def put(client, wanted, role="controller", theatre="Syria", **params):  # noqa: F811
    return client.post("/serverapi/campaign/action", params={"server": SERVER, "user": "Zip", "role": role, **params},
                       json={"kind": "notes", "theatre": theatre, "notes": wanted}, headers=HEAD)


def start(service, theatre="Syria"):  # noqa: F811
    asyncio.run(service.mission_started("inst2", {"theatre": theatre}))


def test_the_notes_are_drawn_and_drawn_again_when_the_mission_starts(client, service, drawn):  # noqa: F811
    r = put(client, [{**NOTE, "extra": "dropped"}])
    assert r.status_code == 200 and r.json()["drawn"] is True
    whole = ("inst2", {"theatre": "Syria", "first": True, "last": True, "notes": [NOTE]})
    assert drawn == [whole]
    start(service)
    assert drawn == [whole, whole]


def test_the_notes_outlive_a_restart_of_the_bot(client, world, drawn):  # noqa: F811
    put(client, [NOTE])
    assert notes.load(str(world.root / "inst2" / "Missions"), "inst2") == {"Syria": [NOTE]}


@pytest.mark.parametrize("word", [False, None])
def test_drawn_is_the_missions_own_word(client, service, drawn, monkeypatch, word):  # noqa: F811
    monkeypatch.setattr(actions, "NOTES_SECONDS", 0.05)
    service.mission_draws = word
    r = put(client, [NOTE])
    assert (r.status_code, r.json()["drawn"], len(drawn)) == (200, False, 1)
    assert service.answers._waiting == {}


def test_two_servers_sharing_a_folder_keep_their_own_notes(tmp_path):
    folder = str(tmp_path)
    notes.save(folder, "private1", "Syria", [NOTE])
    notes.save(folder, "private2", "Syria", [{**NOTE, "id": "8"}])
    notes.save(folder, "private2", "Kola", [NOTE])
    notes.save(folder, "private2", "Syria", [])
    assert (notes.load(folder, "private1"), notes.load(folder, "private2")) == ({"Syria": [NOTE]}, {"Kola": [NOTE]})


def test_a_mission_load_forgets_the_hooks_version(service):  # noqa: F811
    service.hook_told("inst2", {"version": 1})
    service.mission_loaded("inst2")
    assert service.hooks == {}


def test_another_map_gets_its_own_notes(client, service, drawn):  # noqa: F811
    put(client, [NOTE])
    put(client, [{**NOTE, "id": "9"}], theatre="Caucasus")
    drawn.clear()
    start(service, "Caucasus")
    start(service, "Kola")
    start(service)
    assert [[n["id"] for n in m["notes"]] for _, m in drawn] == [["9"], [], ["7"]]


def test_a_server_that_is_down_keeps_the_notes_for_its_next_mission(client, service, world, drawn):  # noqa: F811
    world.status = "Shutdown"
    assert put(client, [NOTE]).json()["drawn"] is False
    assert drawn == []
    start(service)
    assert drawn[0][1]["notes"] == [NOTE]


def test_an_emptied_set_erases_the_marks(client, service, drawn):  # noqa: F811
    put(client, [NOTE])
    put(client, [])
    assert drawn[-1][1]["notes"] == [] and drawn[-1][1]["last"] is True


@pytest.mark.parametrize("change", [{"side": "green"}, {"kind": "raid"}, {"lat": "x"}, {"lon": 181}, {"text": "x" * 201},
                                    {"author": None}, {"id": 3}])
def test_a_bad_note_is_422_and_nothing_is_kept(client, world, drawn, change):  # noqa: F811
    assert put(client, [{**NOTE, **change}]).status_code == 422
    assert drawn == [] and notes.load(str(world.root / "inst2" / "Missions"), "inst2") == {}


def test_a_pilot_writes_no_note(client, drawn):  # noqa: F811
    assert put(client, [NOTE], role="pilot").status_code == 403


def test_a_campaign_takes_no_note(client, drawn):  # noqa: F811
    r = client.post("/serverapi/campaign/action", params={"key": "inst1@x", "user": "Zip", "role": "controller"},
                    json={"kind": "notes", "theatre": "Syria", "notes": []}, headers=HEAD)
    assert r.status_code == 422


def test_a_long_set_is_cut_in_messages_dcs_can_read():
    many = [{**NOTE, "id": str(i), "text": "é" * 200} for i in range(40)]
    sent = notes.messages("Syria", many)
    assert len(sent) > 1 and [n["id"] for m in sent for n in m["notes"]] == [n["id"] for n in many]
    assert [m["first"] for m in sent] == [True] + [False] * (len(sent) - 1)
    assert [m["last"] for m in sent] == [False] * (len(sent) - 1) + [True]
    assert all(len(json.dumps({"command": "campaignNotes", **m})) < 8192 for m in sent)


def test_the_hook_hands_the_notes_to_veaf_live():
    runtime = run_hook("campaignNotes", {"id": "n1", "theatre": "Syria", "first": True, "last": False,
                                         "notes": [{**NOTE, "text": 'a "quoted" ]] text\n'}]})
    script = mission_script(runtime)
    mission = lupa.LuaRuntime()
    mission.execute("veafLive = { setNotes = function(r) got = r end }")
    mission.execute(script)
    got = mission.globals().got
    assert (got.theatre, got.first, got.last) == ("Syria", True, False)
    assert got.id == "n1"
    assert (got.notes[1].text, got.notes[1].lat, got.notes[1].side) == ('a "quoted" ]] text\n', 35.5, "blue")
    assert run_in_mission(script, MISSION_WITH_LIVE.replace("veafLive = {", "veafLive = { setNotes = nil,")) == []
