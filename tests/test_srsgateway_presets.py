"""The radio channels a mission publishes (``plugins/srsgateway/presets.py``, ``service.py``, ``listener.py``).

Pinned here:

* a channel is kept only with a name, a frequency between 1 and 1000 MHz, a known side and AM or FM; an unknown
  kind reads as ``other``; texts are cut and stripped of control characters; a Lua list may arrive as a dict;
* each ``radioPresets`` replaces the instance's list; a mission load or a stop forgets it;
* ``GET /radio/presets`` serves the list of a DCS server name or an instance name, with the mission's name, 404 for
  an unknown server, an empty list with ``seq: null`` when the mission sent nothing, an empty list when no mission
  runs (even if an old list is kept: DCS gone without onSimulationStop), 403 without the key;
* the listener keeps the list per instance, ignores a server with no local instance, and asks a running mission
  for its list again when the bot connects to it and once the mission's scripts have run after its start;
* the plugin asks every running mission of the node for its list once its route is mounted (a reload).
"""
from __future__ import annotations

import asyncio
import logging
import types

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from core import Status  # noqa: E402
from fastapi import FastAPI, HTTPException, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from plugins.srsgateway import listener as listener_module  # noqa: E402
from plugins.srsgateway.listener import SrsGatewayListener  # noqa: E402
from plugins.srsgateway.presets import MAX_PRESETS, PresetStore, parse_preset, parse_presets  # noqa: E402
from plugins.srsgateway.service import make_router  # noqa: E402

KEY = "test-key-not-a-secret"
MAGIC = {"side": "blue", "kind": "support", "name": "Magic", "title": "Magic AWACS", "freq": 282.2, "mod": "AM"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# ---------------------------------------------------------------------------------------- parsing

def test_a_full_channel_is_kept_as_it_is():
    assert parse_preset(MAGIC) == MAGIC


def test_defaults_side_all_kind_other_mod_am_title_name():
    assert parse_preset({"name": "Guard", "freq": 243}) == {
        "side": "all", "kind": "other", "name": "Guard", "title": "Guard", "freq": 243.0, "mod": "AM"}


def test_side_kind_and_mod_are_case_insensitive_and_an_unknown_kind_is_other():
    preset = parse_preset({"side": "RED", "kind": "Tanker", "name": "Arco", "freq": "40.5", "mod": "fm"})
    assert (preset["side"], preset["kind"], preset["freq"], preset["mod"]) == ("red", "other", 40.5, "FM")


@pytest.mark.parametrize("entry", [
    {"freq": 282.2},                                  # no name
    {"name": "   ", "freq": 282.2},                   # blank name
    {"name": 12, "freq": 282.2},                      # not a string
    {"name": "Magic"},                                # no frequency
    {"name": "Magic", "freq": "abc"},
    {"name": "Magic", "freq": True},
    {"name": "Magic", "freq": 0.5},                   # below 1 MHz
    {"name": "Magic", "freq": 1500},                  # above 1000 MHz
    {"name": "Magic", "freq": float("nan")},
    {"name": "Magic", "freq": 282.2, "side": "green"},
    {"name": "Magic", "freq": 282.2, "mod": "USB"},
    "Magic",
    None,
])
def test_an_unusable_channel_is_dropped(entry):
    assert parse_preset(entry) is None


def test_texts_are_cut_and_lose_their_control_characters():
    preset = parse_preset({"name": "Ma\x07gic" + "x" * 100, "title": "<b>" + "y" * 300, "freq": 282.2})
    assert preset["name"] == "Magic" + "x" * 59
    assert len(preset["title"]) == 128 and preset["title"].startswith("<b>")


def test_frequency_rounded_to_the_khz():
    assert parse_preset({"name": "Magic", "freq": 282.2000001})["freq"] == 282.2


def test_a_lua_list_may_arrive_as_a_dict_and_bad_entries_are_counted():
    presets, dropped = parse_presets({"2": {"name": "B", "freq": 2}, "1": {"name": "A", "freq": 1}, "3": {}})
    assert [p["name"] for p in presets] == ["A", "B"]
    assert dropped == 1


def test_not_a_list_is_empty():
    assert parse_presets("Magic") == ([], 0)
    assert parse_presets({"a": 1}) == ([], 0)


def test_the_list_is_capped():
    presets, dropped = parse_presets([{"name": f"C{i}", "freq": 100} for i in range(MAX_PRESETS + 3)])
    assert len(presets) == MAX_PRESETS and dropped == 3


# ------------------------------------------------------------------------------------------ store

def test_a_new_list_replaces_the_old_one_and_ages():
    clock = Clock()
    store = PresetStore(clock)
    store.on_presets("inst1", {"seq": 1, "theatre": "Caucasus", "presets": [MAGIC, MAGIC]})
    store.on_presets("inst1", {"seq": 2, "theatre": "Caucasus", "presets": [MAGIC]})
    clock.now += 12.34
    assert store.view("inst1") == {"theatre": "Caucasus", "seq": 2, "age_seconds": 12.3, "presets": [MAGIC]}


def test_an_instance_with_nothing_is_empty_and_instances_are_apart():
    store = PresetStore(Clock())
    store.on_presets("inst1", {"seq": 1, "presets": [MAGIC]})
    assert store.view("inst2") == {"theatre": None, "seq": None, "age_seconds": None, "presets": []}


def test_clear_forgets_the_list():
    store = PresetStore(Clock())
    store.on_presets("inst1", {"seq": 1, "presets": [MAGIC]})
    store.clear("inst1")
    store.clear("never-seen")
    assert store.view("inst1")["presets"] == []


@pytest.mark.parametrize("seq", ["7", True, None, float("inf")])
def test_a_seq_that_is_not_a_number_reads_null(seq):
    store = PresetStore(Clock())
    store.on_presets("inst1", {"seq": seq, "presets": []})
    assert store.view("inst1")["seq"] is None


# ------------------------------------------------------------------------------------------ route

class FakeVerifier:
    def legacy_dependency(self, *, path):
        assert path == "radio/presets"

        async def auth(request: Request):
            if request.headers.get("X-API-Key") != KEY:
                raise HTTPException(status_code=403, detail="Forbidden")
        return auth


def resolve(server_name):
    running = ("inst1", "VEAF Training", True, "Training.miz")
    return {"VEAF Training": running, "inst1": running, "inst2": ("inst2", "inst2", True, None),
            "inst3": ("inst3", "Stopped server", False, None)}.get(server_name)


@pytest.fixture
def store():
    return PresetStore(Clock())


@pytest.fixture
def client(store):
    app = FastAPI()
    app.include_router(make_router(store, resolve, FakeVerifier(), "/serverapi"))
    return TestClient(app)


def test_route_serves_the_list_by_server_name_or_instance(client, store):
    store.on_presets("inst1", {"seq": 7, "theatre": "Caucasus", "presets": [MAGIC]})
    for name in ("VEAF Training", "inst1"):
        response = client.get("/serverapi/radio/presets", params={"server_name": name}, headers={"X-API-Key": KEY})
        assert response.status_code == 200
        assert response.json() == {"server_name": "VEAF Training", "mission": "Training.miz", "theatre": "Caucasus",
                                   "seq": 7, "age_seconds": 0.0, "presets": [MAGIC]}


def test_route_known_server_without_a_list_is_empty(client):
    response = client.get("/serverapi/radio/presets", params={"server_name": "inst2"}, headers={"X-API-Key": KEY})
    assert response.status_code == 200
    assert response.json() == {"server_name": "inst2", "mission": None, "theatre": None, "seq": None,
                               "age_seconds": None, "presets": []}


def test_route_serves_no_old_list_when_no_mission_runs(client, store):
    # GIVEN a list kept for a server whose DCS went away without onSimulationStop
    store.on_presets("inst3", {"seq": 3, "presets": [MAGIC]})
    # WHEN
    response = client.get("/serverapi/radio/presets", params={"server_name": "inst3"}, headers={"X-API-Key": KEY})
    # THEN
    assert response.status_code == 200
    assert response.json()["presets"] == [] and response.json()["seq"] is None


def test_route_unknown_server_is_404(client):
    response = client.get("/serverapi/radio/presets", params={"server_name": "nope"}, headers={"X-API-Key": KEY})
    assert response.status_code == 404
    assert response.json()["reason"] == "unknown_server"


def test_route_needs_the_key_and_a_server_name(client):
    assert client.get("/serverapi/radio/presets", params={"server_name": "inst1"}).status_code == 403
    assert client.get("/serverapi/radio/presets", headers={"X-API-Key": KEY}).status_code == 422


def test_route_switched_off_is_not_mounted(store):
    verifier = FakeVerifier()
    verifier.policy = types.SimpleNamespace(endpoint_enabled=lambda path: path != "radio/presets")
    app = FastAPI()
    app.include_router(make_router(store, resolve, verifier, "/serverapi"))
    response = TestClient(app).get("/serverapi/radio/presets", params={"server_name": "inst1"},
                                   headers={"X-API-Key": KEY})
    assert response.status_code == 404


# --------------------------------------------------------------------------------------- listener

class FakeServer:
    def __init__(self, instance="inst1", status=Status.RUNNING, mission="Training.miz"):
        self.name = "VEAF Training"
        self.instance = types.SimpleNamespace(name=instance) if instance else None
        self.status = status
        self.current_mission = types.SimpleNamespace(name=mission) if mission else None
        self.sent = []

    async def send_to_dcs(self, message):
        self.sent.append(message)


def make_listener():
    listener = object.__new__(SrsGatewayListener)
    async def no_clock(_server):
        pass

    listener.plugin = types.SimpleNamespace(presets=PresetStore(Clock()), request_clock=no_clock)
    listener.log = logging.getLogger("test.srsgateway.presets")
    return listener


def fire(listener, name, server, data):
    asyncio.run(SrsGatewayListener.__events__[name](listener, server, data))


def test_listener_keeps_the_list_per_instance_and_forgets_it_on_load_and_stop():
    listener, server = make_listener(), FakeServer()
    store = listener.plugin.presets
    for forget in ("onMissionLoadBegin", "onSimulationStop"):
        fire(listener, "radioPresets", server, {"command": "radioPresets", "seq": 1, "presets": [MAGIC]})
        assert store.view("inst1")["presets"] == [MAGIC]
        fire(listener, forget, server, {})
        assert store.view("inst1")["presets"] == []


def test_listener_logs_the_dropped_channels(caplog):
    listener, server = make_listener(), FakeServer()
    with caplog.at_level(logging.WARNING):
        fire(listener, "radioPresets", server, {"seq": 1, "presets": [MAGIC, {"name": "x"}]})
    assert "1 radio channel(s)" in caplog.text


def test_listener_ignores_a_server_without_local_instance():
    listener, server = make_listener(), FakeServer(instance=None)
    fire(listener, "radioPresets", server, {"seq": 1, "presets": [MAGIC]})
    fire(listener, "onMissionLoadBegin", server, {})
    assert listener.plugin.presets._lists == {}


def test_listener_asks_a_running_mission_again_when_the_bot_connects():
    listener = make_listener()

    async def body(data):
        server = FakeServer()
        await SrsGatewayListener.__events__["registerDCSServer"](listener, server, data)
        await asyncio.sleep(0)
        return server.sent

    assert asyncio.run(body({"current_mission": "Training.miz"})) == [{"command": "radioPresetsRequest"}]
    assert asyncio.run(body({"current_mission": None})) == []


def started(listener, server):
    async def body():
        await SrsGatewayListener.__events__["onSimulationStart"](listener, server, {})
        for _ in range(3):
            await asyncio.sleep(0)
    asyncio.run(body())
    return server.sent


@pytest.mark.parametrize("status, asked", [(Status.PAUSED, True), (Status.RUNNING, True), (Status.STOPPED, False)])
def test_listener_asks_the_mission_again_once_its_scripts_ran(monkeypatch, status, asked):
    # GIVEN no wait, and a server whose mission is paused, running, or stopped in the meantime
    monkeypatch.setattr(listener_module, "REQUEST_AFTER_START_SECONDS", 0)
    # WHEN the simulation starts / THEN
    expected = [{"command": "radioPresetsRequest"}] if asked else []
    assert started(make_listener(), FakeServer(status=status)) == expected


def test_listener_does_not_ask_a_server_without_local_instance(monkeypatch):
    monkeypatch.setattr(listener_module, "REQUEST_AFTER_START_SECONDS", 0)
    assert started(make_listener(), FakeServer(instance=None)) == []


# ------------------------------------------------------------------------------------ the plugin

def make_plugin(**instances):
    from plugins.srsgateway.commands import SrsGateway
    plugin = object.__new__(SrsGateway)
    plugin.node = types.SimpleNamespace(instances={
        name: types.SimpleNamespace(name=name, server=server) for name, server in instances.items()})
    return plugin


def test_resolve_instance_by_server_name_then_instance_name():
    # GIVEN a running server, an instance without server and a stopped server
    stopped = FakeServer(status=Status.STOPPED)
    stopped.name = "Stopped server"
    plugin = make_plugin(inst1=FakeServer(), inst2=None, inst3=stopped)

    # THEN
    assert plugin.resolve_instance("VEAF Training") == ("inst1", "VEAF Training", True, "Training.miz")
    assert plugin.resolve_instance("inst1") == ("inst1", "VEAF Training", True, "Training.miz")
    assert plugin.resolve_instance("inst2") == ("inst2", "inst2", False, None)
    assert plugin.resolve_instance("Stopped server") == ("inst3", "Stopped server", False, None)
    assert plugin.resolve_instance("nope") is None


def test_the_plugin_asks_every_running_mission_once_its_route_is_mounted():
    # GIVEN a paused mission, a stopped server and an instance without server
    paused, stopped = FakeServer(status=Status.PAUSED), FakeServer(status=Status.STOPPED)
    plugin = make_plugin(inst1=paused, inst2=stopped, inst3=None)

    async def body():
        # WHEN
        plugin.request_presets()
        await asyncio.sleep(0)

    asyncio.run(body())

    # THEN
    assert paused.sent == [{"command": "radioPresetsRequest"}]
    assert stopped.sent == []
