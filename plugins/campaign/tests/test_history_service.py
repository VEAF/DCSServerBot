"""The save history wired into the service: a copy after each complete save, the share out of reach, the restore
route and its refusals.

The plugin is not built: ``CampaignService`` takes plain callbacks, the DCS server is a fake (``FakeOps``).
"""
import asyncio
import logging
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

from plugins.campaign import history, reader  # noqa: E402
from plugins.campaign.service import CampaignService, InstanceInfo, ServerOps, make_router  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "Saves"
GOOD = "Bouclier de l_Oronte"
KEY = f"inst1@{GOOD}"
API_KEY = "test-key"
HEAD = {"X-API-Key": API_KEY}


class FakeVerifier:
    def legacy_dependency(self, *, path):
        async def auth(request: Request):
            if request.headers.get("X-API-Key") != API_KEY:
                raise HTTPException(status_code=403, detail="Forbidden")
        return auth


class FakeOps:
    def __init__(self, players: int = 0):
        self.player_count = players
        self.steps: list[str] = []
        self.warnings: list[tuple[int, bool]] = []

    def ops(self) -> ServerOps:
        async def warn(left, first):
            self.warnings.append((left, first))

        async def stop():
            self.steps.append("stop")

        async def start():
            self.steps.append("start")

        return ServerOps(players=lambda: self.player_count, warn=warn, stop=stop, start=start)


class World:
    def __init__(self, root: Path):
        self.root = root
        self.share = root / "share" / "campaign-saves"
        self.config = {"history": {"directory": str(self.share)}}
        self.server = FakeOps()
        saves = root / "inst1" / "Missions" / "Saves"
        shutil.copytree(FIXTURES, saves, copy_function=shutil.copy)

    def instances(self):
        return [InstanceInfo("inst1", str(self.root / "inst1" / "Missions"), "My Server One", "Running")]

    def server_ops(self, instance: str):
        return self.server.ops() if instance == "inst1" else None

    def state(self) -> Path:
        return self.root / "inst1" / "Missions" / "Saves" / GOOD / reader.STATE_FILE_NAME


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def service(world):
    return CampaignService(world.instances, lambda: world.config, server_ops=world.server_ops)


def complete_slot(path: Path, seq: int, marker: str = "") -> None:
    """Rewrite the legacy fixture as a complete slot of ``seq``; ``marker`` changes what it holds."""
    text = path.read_text(encoding="utf-8")
    body = text[text.index("return {") + len("return {"):]
    body = body.split("\n-- VEAF-STATE-COMPLETE")[0]
    if body.startswith('["seq"]='):
        body = body[body.index(",") + 1:]
    if marker:
        body = body.replace('["campaign"]="Bouclier de l\'Oronte"', f'["campaign"]="Bouclier {marker}"', 1)
    path.write_text(f'return {{["seq"]={seq},{body}\n-- VEAF-STATE-COMPLETE {seq}\n', encoding="utf-8")
    # saves 400 s apart in the last hour: each in a 6-minute slot of its own, so the thinning keeps both
    when = time.time() - 3600 + seq * 400
    os.utime(path, (when, when))


# --------------------------------------------------------------------------------- copies


def test_a_copy_after_each_new_complete_save_and_none_while_nothing_changes(service, world):
    store = history.HistoryStore(world.share)
    # "Old Campaign" has no sitac block: not a campaign
    assert asyncio.run(service.capture_history()) == 1
    assert len(store.copies(KEY)) == 1
    # nothing saved since (a paused server): no copy
    assert asyncio.run(service.capture_history()) == 0
    complete_slot(world.state(), 2, marker="B")
    assert asyncio.run(service.capture_history()) == 1
    assert len(store.copies(KEY)) == 2


def test_no_directory_no_history(service, world):
    world.config = {}
    assert asyncio.run(service.capture_history()) == 0
    assert not world.share.exists()


def test_an_unreachable_share_warns_once_and_retries_at_the_next_save(service, world, caplog):
    blocker = world.root / "share"
    blocker.write_text("not a folder")
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(service.capture_history()) == 0
        complete_slot(world.state(), 2, marker="B")
        assert asyncio.run(service.capture_history()) == 0
    warnings = [r for r in caplog.records if "save history" in r.getMessage()]
    assert len(warnings) == 1
    blocker.unlink()
    # the save missed is not copied late; the next one is
    assert asyncio.run(service.capture_history()) == 0
    complete_slot(world.state(), 3, marker="C")
    assert asyncio.run(service.capture_history()) == 1


# --------------------------------------------------------------------------------- restore


def take_two_copies(service, world) -> str:
    """Two copies in the history; the id of the older one."""
    complete_slot(world.state(), 1)
    asyncio.run(service.capture_history())
    old = history.HistoryStore(world.share).copies(KEY)[0]["id"]
    complete_slot(world.state(), 2, marker="B")
    asyncio.run(service.capture_history())
    return old


def test_a_restore_puts_the_copy_back_and_drops_the_cache(service, world):
    old = take_two_copies(service, world)

    async def run():
        answer = await service.restore(KEY, f"copies/{old}", "game_master", "Zip", warn=False, delay=0)
        assert answer["status"] == "scheduled"
        await service.restoring[KEY]
        return await service.reader.read(world.state())

    read = asyncio.run(run())
    assert world.server.steps == ["stop", "start"]
    assert read.block["campaign"] == "Bouclier de l'Oronte"
    log = history.HistoryStore(world.share).restores(KEY)
    assert [e["status"] for e in log] == ["scheduled", "done"]
    assert len(history.HistoryStore(world.share).before_restore(KEY)) == 1


def test_a_second_restore_while_one_runs_is_refused(service, world):
    old = take_two_copies(service, world)
    world.server.player_count = 2

    async def run():
        await service.restore(KEY, f"copies/{old}", "admin", "Zip", warn=True, delay=60)
        with pytest.raises(reader.CampaignError) as refused:
            await service.restore(KEY, f"copies/{old}", "admin", "Zip", warn=False, delay=0)
        service.restoring[KEY].cancel()
        return refused.value

    refused = asyncio.run(run())
    assert refused.status == 409 and refused.reason == "restore_running"


@pytest.fixture
def client(service):
    app = FastAPI()
    app.include_router(make_router(service, FakeVerifier(), "/serverapi"))
    return TestClient(app)


def post_restore(client, **params):
    return client.post("/serverapi/campaign/history/restore", params=params, headers=HEAD)


def test_the_route_refuses_a_game_master_with_players(client, service, world):
    old = take_two_copies(service, world)
    world.server.player_count = 1
    r = post_restore(client, key=KEY, copy=f"copies/{old}", role="game_master", by="Zip")
    assert r.status_code == 409 and r.json()["reason"] == "players_connected"
    assert world.server.steps == []


def test_the_route_refuses_an_unknown_copy_and_a_disabled_history(client, service, world):
    r = post_restore(client, key=KEY, copy="copies/20000101T000000Z", role="admin", by="Zip")
    assert r.status_code == 404 and r.json()["reason"] == "unknown_copy"
    world.config = {}
    r = post_restore(client, key=KEY, copy="copies/20000101T000000Z", role="admin", by="Zip")
    assert r.status_code == 503 and r.json()["reason"] == "history_disabled"


def test_the_route_needs_a_key(client):
    assert client.post("/serverapi/campaign/history/restore", params={"key": KEY}).status_code == 403
