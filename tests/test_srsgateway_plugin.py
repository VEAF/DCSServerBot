"""The SRS gateway plugin against a simulated gateway (``plugins/srsgateway/commands.py``).

The plugin is built without a bot (``__init__`` skipped); the gateway is a small aiohttp server on
127.0.0.1 that records what it receives. Pinned here:

* srsSay posts the contract's JSON to /say with the X-API-Key header, srsPlay posts a multipart
  (meta + file) to /play;
* the SRS port comes from the plugin's srs_port, else the SRS extension (its port, else SERVER_PORT of
  its SRS.cfg), else the instance's extension settings;
* an invalid message, a file outside the allowed folders, a gateway error (4xx, 5xx), a gateway that
  does not answer in time or cannot be reached: logged once and dropped, no second try, no exception;
* submit() returns at once, and drops new messages beyond the pending limit;
* the key never reaches the log;
* the mission time goes to PUT /recordings/clock for a server with a gateway only, one request at a time per
  SRS port (the newest waiting report wins, moved forward by its wait unless paused); a refusal or an
  unreachable gateway is a warning once, then debug until the gateway takes a report again;
* the listener reports the getMissionUpdate of a running or paused mission only, and asks DCS for one at start,
  pause and resume.
"""
from __future__ import annotations

import asyncio
import json
import logging
import types

import pytest
from aiohttp import web

from plugins.srsgateway import commands as sg
from plugins.srsgateway.commands import SrsGateway

KEY = "test-key-not-a-secret"


class FakeGateway:
    """Records the requests; answers with ``status`` after ``delay`` seconds."""

    def __init__(self):
        self.requests: list[dict] = []
        #: what GET /transponders answers
        self.transponders: dict = {"srs_port": 5012, "reception": True, "connected": True, "transponders": []}
        self.status = 202
        self.delay = 0.0
        #: what PUT /recordings/clock answers, and how long it waits
        self.clock_status = 200
        self.clock_delay = 0.0
        self.runner: web.AppRunner | None = None
        self.url = ""

    async def _handle(self, request: web.Request) -> web.Response:
        entry = {"path": request.path, "key": request.headers.get("X-API-Key"),
                 "content_type": request.content_type}
        if request.content_type == "application/json":
            entry["json"] = await request.json()
        else:
            post = await request.post()
            entry["meta"] = json.loads(post["meta"])
            entry["file"] = post["file"].file.read()
            entry["filename"] = post["file"].filename
            entry["file_type"] = post["file"].content_type
        self.requests.append(entry)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.status == 202:
            return web.json_response({"id": "abc", "queued": 0}, status=202)
        return web.json_response({"detail": "nope"}, status=self.status)

    async def _transponders(self, request: web.Request) -> web.Response:
        self.requests.append({"path": request.path, "key": request.headers.get("X-API-Key"),
                              "query": dict(request.query)})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.status != 202:
            return web.json_response({"detail": "nope"}, status=self.status)
        return web.json_response(self.transponders)

    async def _clock(self, request: web.Request) -> web.Response:
        self.requests.append({"path": request.path, "method": request.method,
                              "key": request.headers.get("X-API-Key"), "json": await request.json()})
        if self.clock_delay:
            await asyncio.sleep(self.clock_delay)
        if self.clock_status != 200:
            return web.json_response({"detail": "nope"}, status=self.clock_status)
        return web.json_response({"srs_port": 5012, "recording": True})

    async def start(self):
        app = web.Application()
        app.router.add_post("/say", self._handle)
        app.router.add_post("/play", self._handle)
        app.router.add_get("/transponders", self._transponders)
        app.router.add_put("/recordings/clock", self._clock)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"

    async def stop(self):
        await self.runner.cleanup()


def make_server(name="DCS.test", extension=None, instance_srs=None):
    return types.SimpleNamespace(
        name=name,
        extensions={"SRS": extension} if extension else {},
        instance=types.SimpleNamespace(extensions={"SRS": instance_srs} if instance_srs else {}))


def make_plugin(config):
    plugin = object.__new__(SrsGateway)
    plugin.log = logging.getLogger("test.srsgateway")
    plugin.node = types.SimpleNamespace(config_dir="config-does-not-exist")
    plugin._session = None
    plugin._semaphore = asyncio.Semaphore(sg.MAX_PARALLEL)
    plugin._tasks = set()
    plugin._transponders = {}
    plugin._transponders_failing = set()
    plugin._clock_pending = {}
    plugin._clock_failing = set()
    plugin._clock_sending = set()
    plugin.get_config = lambda *a, **k: config
    return plugin


def run(coro_factory):
    """Run a test body with a fresh simulated gateway, in its own event loop."""
    async def main():
        gateway = FakeGateway()
        await gateway.start()
        try:
            return await coro_factory(gateway)
        finally:
            await gateway.stop()
    return asyncio.run(main())


SERVER = make_server(instance_srs={"port": 5012})
SAY = {"command": "srsSay", "text": "Bonjour", "frequencies": "251.0,124.0", "modulations": "AM,FM",
       "coalition": 2, "name": "ATIS", "lat": 41.9, "lon": 41.8, "alt": 18}


async def _send(gateway, kind, data, *, server=SERVER, **config):
    plugin = make_plugin({"url": gateway.url + "/", "api_key": KEY} | config)
    try:
        return await plugin.send(server, kind, data)
    finally:
        if plugin._session:
            await plugin._session.close()


# -------------------------------------------------------------------------------------- success

def test_say_posts_the_contract_json_with_the_key():
    async def body(gateway):
        assert await _send(gateway, "say", SAY) is True
        return gateway.requests

    [request] = run(body)
    assert request["path"] == "/say"
    assert request["key"] == KEY
    assert request["json"] == {"srs_port": 5012, "frequencies": [251.0, 124.0], "modulations": ["AM", "FM"],
                               "coalition": 2, "name": "ATIS", "text": "Bonjour", "voice": None,
                               "position": {"lat": 41.9, "lon": 41.8, "alt": 18.0}}


def test_play_posts_meta_and_file(tmp_path):
    (tmp_path / "beacon.mp3").write_bytes(b"ID3 sound")
    data = {"command": "srsPlay", "file": "beacon.mp3", "frequencies": "30", "modulations": "FM",
            "text": "ignored", "voice": "ignored"}

    async def body(gateway):
        assert await _send(gateway, "play", data, allowed_dirs=[str(tmp_path)]) is True
        return gateway.requests

    [request] = run(body)
    assert request["path"] == "/play"
    assert request["key"] == KEY
    assert request["content_type"] == "multipart/form-data"
    assert request["meta"] == {"srs_port": 5012, "frequencies": [30.0], "modulations": ["FM"], "coalition": 0,
                               "name": None}
    assert request["file"] == b"ID3 sound"
    assert request["filename"] == "beacon.mp3"
    assert request["file_type"] == "audio/mpeg"


# ------------------------------------------------------------------------------------- SRS port

def test_port_from_plugin_config_wins():
    plugin = make_plugin({})
    server = make_server(extension=types.SimpleNamespace(config={"port": 5002}, locals={}),
                         instance_srs={"port": 5003})
    assert plugin.srs_port(server, {"srs_port": 5099}) == 5099


def test_port_from_the_extension_setting():
    plugin = make_plugin({})
    server = make_server(extension=types.SimpleNamespace(config={"port": 5002}, locals={}))
    assert plugin.srs_port(server, {}) == 5002


def test_port_from_the_srs_cfg_of_a_local_extension():
    plugin = make_plugin({})
    extension = types.SimpleNamespace(config={}, locals={"Server Settings": {"SERVER_PORT": 5022}})
    assert plugin.srs_port(make_server(extension=extension), {}) == 5022


def test_port_from_the_instance_settings_of_a_remote_server():
    assert make_plugin({}).srs_port(make_server(instance_srs={"port": "5032"}), {}) == 5032


def test_no_port_drops_the_message(caplog):
    async def body(gateway):
        assert await _send(gateway, "say", SAY, server=make_server()) is False
        return gateway.requests

    assert run(body) == []
    assert "no SRS port" in caplog.text


# ------------------------------------------------------------------------------------- failures

@pytest.mark.parametrize("status", [400, 401, 404, 413, 429, 503, 500])
def test_gateway_error_is_logged_once_and_not_retried(status, caplog):
    async def body(gateway):
        gateway.status = status
        assert await _send(gateway, "say", SAY) is False
        return gateway.requests

    assert len(run(body)) == 1
    assert f"HTTP {status}" in caplog.text
    assert "nope" in caplog.text
    assert KEY not in caplog.text


@pytest.mark.parametrize("status, level", [(429, logging.WARNING), (503, logging.ERROR), (401, logging.ERROR)])
def test_a_full_queue_is_a_warning_other_refusals_are_errors(status, level, caplog):
    async def body(gateway):
        gateway.status = status
        assert await _send(gateway, "say", SAY) is False

    run(body)
    [record] = [r for r in caplog.records if "refused by the gateway" in r.getMessage()]
    assert record.levelno == level


def test_gateway_too_slow_gives_up(caplog):
    async def body(gateway):
        gateway.delay = 3
        assert await _send(gateway, "say", SAY, timeout=1) is False
        return gateway.requests

    assert len(run(body)) == 1
    assert "no answer" in caplog.text


def test_gateway_unreachable_gives_up(caplog):
    async def main():
        gateway = FakeGateway()
        await gateway.start()
        url = gateway.url
        await gateway.stop()
        plugin = make_plugin({"url": url, "api_key": KEY})
        try:
            return await plugin.send(SERVER, "say", SAY)
        finally:
            await plugin._session.close()

    assert asyncio.run(main()) is False
    assert "unreachable" in caplog.text


def test_invalid_message_is_not_sent(caplog):
    async def body(gateway):
        assert await _send(gateway, "say", SAY | {"coalition": 7}) is False
        return gateway.requests

    assert run(body) == []
    assert "refused: coalition" in caplog.text


def test_file_outside_the_allowed_folders_is_not_sent(tmp_path, caplog):
    allowed = tmp_path / "sounds"
    allowed.mkdir()
    (tmp_path / "secret.mp3").write_bytes(b"secret")

    async def body(gateway):
        data = {"file": str(tmp_path / "secret.mp3"), "frequencies": "251"}
        assert await _send(gateway, "play", data, allowed_dirs=[str(allowed)]) is False
        return gateway.requests

    assert run(body) == []
    assert "outside the allowed folders" in caplog.text


@pytest.mark.parametrize("config, missing", [({"url": ""}, "url"), ({"api_key": None}, "api_key")])
def test_missing_configuration_drops_the_message(config, missing, caplog):
    async def body(gateway):
        assert await _send(gateway, "say", SAY, **config) is False
        return gateway.requests

    assert run(body) == []
    assert f"no {missing} configured" in caplog.text


def test_disabled_sends_nothing():
    async def body(gateway):
        assert await _send(gateway, "say", SAY, enabled=False) is False
        return gateway.requests

    assert run(body) == []


def test_key_from_the_secret_store(monkeypatch):
    monkeypatch.setattr(sg.utils, "get_password", lambda key, config_dir: f"stored:{key}")
    assert make_plugin({}).api_key({}) == "stored:srsgateway_api_key"


def test_key_in_the_yaml_wins_over_the_secret_store(monkeypatch):
    monkeypatch.setattr(sg.utils, "get_password", lambda key, config_dir: "stored")
    assert make_plugin({}).api_key({"api_key": "yaml"}) == "yaml"


# ---------------------------------------------------------------------------------- background

def test_submit_returns_at_once_and_sends_in_the_background():
    async def body(gateway):
        gateway.delay = 0.3
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        loop = asyncio.get_running_loop()
        start = loop.time()
        plugin.submit(SERVER, "say", SAY)
        assert loop.time() - start < 0.1
        assert len(plugin._tasks) == 1
        await asyncio.gather(*plugin._tasks)
        assert not plugin._tasks
        await plugin._session.close()
        return gateway.requests

    assert len(run(body)) == 1


def test_submit_drops_beyond_the_pending_limit(monkeypatch, caplog):
    monkeypatch.setattr(sg, "MAX_PENDING", 2)

    async def body(gateway):
        gateway.delay = 0.2
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        for _ in range(3):
            plugin.submit(SERVER, "say", SAY)
        await asyncio.gather(*plugin._tasks)
        await plugin._session.close()
        return gateway.requests

    assert len(run(body)) == 2
    assert "dropped" in caplog.text


def test_an_unexpected_error_does_not_escape(monkeypatch, caplog):
    async def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    async def main():
        plugin = make_plugin({})
        monkeypatch.setattr(plugin, "send", boom)
        plugin.submit(SERVER, "say", SAY)
        results = await asyncio.gather(*plugin._tasks)
        return results

    assert asyncio.run(main()) == [False]
    assert "boom" in caplog.text


# ------------------------------------------------------------------- transponders (FEAT-CAMPAIGN-SITAC-CONTROLLER 17)

LIT = {"unit_id": 16777729, "unit": "F-16C_50", "names": ["Zip"], "coalition": 2, "mode1": None, "mode2": None,
       "mode3": "4201", "mode4": False, "ident": True}


async def _transponders(gateway, plugin, times=1):
    try:
        return [await plugin.transponders(SERVER) for _ in range(times)]
    finally:
        if plugin._session:
            await plugin._session.close()


def test_transponders_asks_the_gateway_for_the_servers_srs_port():
    async def body(gateway):
        gateway.transponders["transponders"] = [LIT]
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        return await _transponders(gateway, plugin), gateway.requests

    [found], [request] = run(body)
    assert found == [LIT]
    assert request == {"path": "/transponders", "key": KEY, "query": {"srs_port": "5012"}}


def test_transponders_are_reused_for_a_second():
    async def body(gateway):
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        return await _transponders(gateway, plugin, times=3), gateway.requests

    answers, requests = run(body)
    assert answers == [[], [], []] and len(requests) == 1


@pytest.mark.parametrize("status", [401, 404, 503])
def test_a_gateway_error_gives_none_and_is_logged_once(status, caplog):
    async def body(gateway):
        gateway.status = status
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        first = await _transponders(gateway, plugin)
        plugin._transponders.clear()  # the second call asks again
        return first + await _transponders(gateway, plugin)

    assert run(body) == [None, None]
    assert caplog.text.count("transponders") == 1
    assert KEY not in caplog.text


def test_a_gateway_that_answers_again_is_said_once(caplog):
    async def body(gateway):
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        gateway.status = 503
        await _transponders(gateway, plugin)
        plugin._transponders.clear()
        gateway.status = 202
        return await _transponders(gateway, plugin)

    with caplog.at_level(logging.INFO):
        assert run(body) == [[]]
    assert "answers again" in caplog.text


def test_a_failing_gateway_is_not_asked_again_at_each_live_tick():
    # a gateway that times out would otherwise hold every live read (one a second) for the whole timeout
    async def body(gateway):
        gateway.status = 503
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        answers = await _transponders(gateway, plugin, times=1)
        # past the success cache, within the failure back-off
        for port, (at, found) in list(plugin._transponders.items()):
            plugin._transponders[port] = (at - 2, found)
        answers += await _transponders(gateway, plugin, times=1)
        return answers, gateway.requests

    answers, requests = run(body)
    assert answers == [None, None] and len(requests) == 1


def test_a_slow_gateway_gives_none():
    async def body(gateway):
        gateway.delay = 3
        plugin = make_plugin({"url": gateway.url, "api_key": KEY, "transponders_timeout": 0.5})
        return await _transponders(gateway, plugin)

    assert run(body) == [None]


@pytest.mark.parametrize("answer", [[], {"transponders": "x"}, "nope"])
def test_an_unreadable_answer_gives_none(answer):
    async def body(gateway):
        gateway.transponders = answer
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        return await _transponders(gateway, plugin)

    assert run(body) == [None]


@pytest.mark.parametrize("config", [{"api_key": KEY}, {"url": "http://x"}, {"enabled": False}])
def test_transponders_without_configuration_give_none(config):
    plugin = make_plugin(config)
    assert asyncio.run(plugin.transponders(SERVER)) is None


# ----------------------------------------------------------------- mission clock (FEAT-RADIO-RECORDING-REPLAY D8)

async def _report(plugin, *reports):
    """Report each (mission time, paused), then wait for every request to end."""
    for mission_time, paused in reports:
        plugin.report_clock(SERVER, mission_time, paused)
    while plugin._tasks:
        await asyncio.gather(*plugin._tasks)
    if plugin._session:
        await plugin._session.close()


def test_the_mission_time_goes_to_the_recordings_clock_with_the_key():
    async def body(gateway):
        plugin = make_plugin({"url": gateway.url + "/", "api_key": KEY})
        await _report(plugin, (3725.4, False))
        return gateway.requests

    [request] = run(body)
    assert request == {"path": "/recordings/clock", "method": "PUT", "key": KEY,
                       "json": {"srs_port": 5012, "mission_time_s": pytest.approx(3725.4, abs=0.1),
                                "paused": False}}


def test_a_paused_mission_time_is_sent_as_it_is():
    async def body(gateway):
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        await _report(plugin, (120, 1))
        return gateway.requests

    [request] = run(body)
    assert request["json"] == {"srs_port": 5012, "mission_time_s": 120.0, "paused": True}


def test_report_clock_returns_at_once():
    async def body(gateway):
        gateway.clock_delay = 0.3
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        loop = asyncio.get_running_loop()
        start = loop.time()
        plugin.report_clock(SERVER, 10.0, False)
        assert loop.time() - start < 0.1
        await _report(plugin)
        return gateway.requests

    assert len(run(body)) == 1


def test_one_request_at_a_time_per_port_and_the_newest_waiting_report_wins():
    # GIVEN a gateway that takes 0.3 s to answer
    async def body(gateway):
        gateway.clock_delay = 0.3
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        # WHEN three reports arrive while the first is on its way
        plugin.report_clock(SERVER, 100.0, False)
        await asyncio.sleep(0.05)
        plugin.report_clock(SERVER, 200.0, False)
        plugin.report_clock(SERVER, 300.0, True)
        await _report(plugin)
        return gateway.requests

    # THEN the second is replaced by the third, which is sent after the first: a pause is never overtaken
    assert [(r["json"]["mission_time_s"], r["json"]["paused"]) for r in run(body)] == [
        (pytest.approx(100.0, abs=0.1), False), (300.0, True)]


def test_a_report_that_waited_is_moved_forward_unless_paused():
    async def body(gateway):
        gateway.clock_delay = 0.4
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        plugin.report_clock(SERVER, 100.0, False)
        await asyncio.sleep(0.05)
        plugin.report_clock(SERVER, 200.0, False)
        await _report(plugin)
        return gateway.requests

    second = run(body)[1]["json"]["mission_time_s"]
    assert 200.3 <= second <= 201.0


@pytest.mark.parametrize("config", [{"url": ""}, {"api_key": None}, {"enabled": False}])
def test_no_gateway_no_clock(config):
    async def body(gateway):
        plugin = make_plugin({"url": gateway.url, "api_key": KEY} | config)
        await _report(plugin, (10.0, False))
        return gateway.requests

    assert run(body) == []


def test_no_srs_port_no_clock():
    async def body(gateway):
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        plugin.report_clock(make_server(), 10.0, False)
        assert not plugin._tasks
        return gateway.requests

    assert run(body) == []


@pytest.mark.parametrize("mission_time", [None, "12", -1, float("nan"), float("inf"), True])
def test_an_unreadable_mission_time_is_not_sent(mission_time):
    async def body(gateway):
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        await _report(plugin, (mission_time, False))
        return gateway.requests

    assert run(body) == []


def test_a_failing_gateway_is_a_warning_once_then_debug_until_it_takes_a_report(caplog):
    caplog.set_level(logging.DEBUG, logger="test.srsgateway")

    async def body(gateway):
        plugin = make_plugin({"url": gateway.url, "api_key": KEY})
        gateway.clock_status = 404
        await _report(plugin, (1.0, False))
        plugin._session = None
        await _report(plugin, (2.0, False))
        gateway.clock_status = 200
        plugin._session = None
        await _report(plugin, (3.0, False))

    run(body)
    levels = [(r.levelno, r.getMessage()) for r in caplog.records if "mission time" in r.getMessage()]
    assert [lvl for lvl, msg in levels if "not sent" in msg] == [logging.WARNING, logging.DEBUG]
    assert any(lvl == logging.INFO and "again" in msg for lvl, msg in levels)
    assert "HTTP 404" in caplog.text
    assert KEY not in caplog.text


def test_an_unreachable_gateway_does_not_escape(caplog):
    async def main():
        gateway = FakeGateway()
        await gateway.start()
        url = gateway.url
        await gateway.stop()
        plugin = make_plugin({"url": url, "api_key": KEY})
        await _report(plugin, (1.0, False))
        return plugin

    plugin = asyncio.run(main())
    assert "unreachable" in caplog.text
    assert not plugin._clock_sending


def test_an_unexpected_error_in_the_clock_does_not_escape(monkeypatch, caplog):
    async def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    async def main():
        plugin = make_plugin({"url": "http://x", "api_key": KEY})
        monkeypatch.setattr(plugin, "send_clock", boom)
        await _report(plugin, (1.0, False))
        return plugin

    plugin = asyncio.run(main())
    assert "boom" in caplog.text
    assert not plugin._clock_sending and not plugin._clock_pending


class DcsServer:
    """SERVER, plus what the plugin asks DCS for."""

    def __init__(self, fail=False):
        self.name, self.extensions, self.instance = SERVER.name, SERVER.extensions, SERVER.instance
        self.sent: list[dict] = []
        self.fail = fail

    async def send_to_dcs(self, message):
        if self.fail:
            raise ConnectionError("DCS gone")
        self.sent.append(message)


@pytest.mark.parametrize("config, asked", [({"url": "http://x", "api_key": KEY}, True), ({"api_key": KEY}, False)])
def test_request_clock_asks_dcs_only_for_a_server_with_a_gateway(config, asked):
    server = DcsServer()
    asyncio.run(make_plugin(config).request_clock(server))
    assert server.sent == ([{"command": "getMissionUpdate"}] if asked else [])


def test_request_clock_never_raises():
    asyncio.run(make_plugin({"url": "http://x", "api_key": KEY}).request_clock(DcsServer(fail=True)))


def _listener():
    from plugins.srsgateway.listener import SrsGatewayListener

    calls = []

    async def request_clock(server):
        calls.append(("ask", server.name))

    listener = object.__new__(SrsGatewayListener)
    listener.plugin = types.SimpleNamespace(
        request_clock=request_clock, report_clock=lambda server, t, p: calls.append(("report", t, p)),
        presets=types.SimpleNamespace(clear=lambda _name: None))
    listener.log = logging.getLogger("test.srsgateway")
    return listener, calls


@pytest.mark.parametrize("status, reported", [
    ("RUNNING", True), ("PAUSED", True), ("STOPPED", False), ("LOADING", False)])
def test_the_listener_reports_the_mission_update_of_a_running_or_paused_mission(status, reported):
    from core import Status
    from plugins.srsgateway.listener import SrsGatewayListener

    listener, calls = _listener()
    server = types.SimpleNamespace(name=SERVER.name, status=getattr(Status, status))
    asyncio.run(SrsGatewayListener.__events__["getMissionUpdate"](
        listener, server, {"command": "getMissionUpdate", "pause": True, "mission_time": 42.5, "real_time": 50}))
    assert calls == ([("report", 42.5, True)] if reported else [])


@pytest.mark.parametrize("name", ["onSimulationPause", "onSimulationResume", "onSimulationStart"])
def test_the_listener_asks_for_the_mission_time_at_start_pause_and_resume(name, monkeypatch):
    from plugins.srsgateway import listener as listener_module
    from plugins.srsgateway.listener import SrsGatewayListener

    monkeypatch.setattr(listener_module.SrsGatewayListener, "_request_presets_later", lambda *_a: asyncio.sleep(0))
    listener, calls = _listener()

    async def body():
        await SrsGatewayListener.__events__[name](listener, SERVER, {})
        await asyncio.sleep(0)

    asyncio.run(body())
    assert calls == [("ask", SERVER.name)]
