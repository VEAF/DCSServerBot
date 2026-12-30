"""The campaign a mission says it runs (VEAF/website-2026#356): ``campaignMissionStarted`` carries it, ``/servers`` shows
it, and a campaign whose server runs another mission no longer borrows that server's status."""
import asyncio
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

pytest.importorskip("lupa")
pytest.importorskip("fastapi")

from core import Status  # noqa: E402

from plugins.campaign import listener, reader  # noqa: E402
from plugins.campaign.commands import Campaign  # noqa: E402
from plugins.campaign.service import CampaignService, InstanceInfo  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "Saves"
FOLDER = "Bouclier de l_Oronte"
KEY = f"inst1@{FOLDER}"
SAID = {"name": "Bouclier de l'Oronte", "folder": FOLDER, "persistent": True}


class World:
    def __init__(self, root: Path):
        self.missions = root / "inst1" / "Missions"
        self.status = "Running"
        self.config: dict = {}
        shutil.copytree(FIXTURES, self.missions / "Saves", copy_function=shutil.copy)

    def instances(self):
        return [InstanceInfo("inst1", str(self.missions), "My Server", self.status)]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def service(world):
    async def send_lease(instance, seconds, weather_wanted=None):
        return True

    return CampaignService(world.instances, lambda: world.config, send_lease)


def say(service, campaign):
    asyncio.run(service.mission_started("inst1", {"theatre": "Syria", "campaign": campaign}))


def listed_status(service):
    return {c["key"]: c["server_status"] for c in asyncio.run(service.list_campaigns())}[KEY]


def test_the_campaign_that_runs_is_told_with_its_key(service):
    say(service, SAID)

    assert service.running_campaign("inst1") == {"name": "Bouclier de l'Oronte", "persistent": True, "key": KEY}
    assert listed_status(service) == "Running"


def test_a_campaign_not_saved_yet_has_no_key(service, world):
    # GIVEN a campaign with no folder, then with an empty one: the mission creates it as it loads
    say(service, {"name": "New", "folder": "New", "persistent": True})
    assert service.running_campaign("inst1") == {"name": "New", "persistent": True, "key": None}
    (world.missions / "Saves" / "New").mkdir()

    # THEN
    assert service.running_campaign("inst1")["key"] is None


def test_a_campaign_that_is_not_persistent_has_no_key(service):
    say(service, {**SAID, "persistent": False})

    assert service.running_campaign("inst1") == {"name": "Bouclier de l'Oronte", "persistent": False, "key": None}


@pytest.mark.parametrize("said", [False, {"name": "Other", "folder": "Other", "persistent": True}],
                         ids=["no campaign", "another campaign"])
def test_an_old_save_does_not_borrow_the_status_of_another_mission(service, said):
    # GIVEN a save on disk, and a server that runs something else
    say(service, said)

    # THEN it is stopped wherever it is asked, and takes no lease: it would open on the other mission
    assert listed_status(service) == "Stopped"
    assert asyncio.run(service.sitac(KEY, None, None, "public"))["server_status"] == "Stopped"
    with pytest.raises(reader.CampaignError) as error:
        asyncio.run(service.open_lease(KEY, None, None, 60))
    assert error.value.reason == "server_not_running"
    # the server's own live map does not change
    assert asyncio.run(service.open_lease(None, None, None, 60, "My Server"))["lease_seconds"] == 60


def test_a_mission_that_does_not_say_leaves_the_status_as_before(service):
    # GIVEN a mission older than the announcement: its message has no `campaign`
    asyncio.run(service.mission_started("inst1", {"theatre": "Syria"}))

    # THEN
    assert not service.mission_known("inst1")
    assert service.running_campaign("inst1") is None
    assert listed_status(service) == "Running"


@pytest.mark.parametrize("said", [[], {}, {"name": "X"}, {"folder": 3}, "text", None])
def test_a_malformed_campaign_is_none(service, said):
    say(service, said)

    assert service.running_campaign("inst1") is None


def test_a_server_that_does_not_run_runs_no_campaign(service, world):
    say(service, SAID)
    world.status = "Shutdown"

    assert service.running_campaign("inst1") is None
    assert listed_status(service) == "Shutdown"


def test_a_mission_load_forgets_the_campaign(service):
    say(service, SAID)

    service.mission_loaded("inst1")

    assert not service.mission_known("inst1")
    assert service.running_campaign("inst1") is None


# ------------------------------------------------------------------------------ the bot asks


class Plugin:
    def __init__(self, known=False):
        self.asked = []
        self.service = SimpleNamespace(mission_known=lambda instance: known)

    async def request_mission(self, server):
        self.asked.append(server.name)


def _server(status=Status.PAUSED, instance="inst1", is_remote=False):
    return SimpleNamespace(name="My Server", status=status, is_remote=is_remote,
                           instance=SimpleNamespace(name=instance) if instance else None)


@pytest.mark.parametrize(("known", "status", "asked"), [
    (False, Status.PAUSED, ["My Server"]),
    (False, Status.RUNNING, ["My Server"]),
    (True, Status.PAUSED, []),
    (False, Status.SHUTDOWN, []),
])
def test_a_mission_that_said_nothing_after_its_start_is_asked(monkeypatch, known, status, asked):
    # GIVEN a mission paused before its fifth second: its own announcement never leaves
    monkeypatch.setattr(listener, "REQUEST_AFTER_START_SECONDS", 0)
    plugin = Plugin(known)

    # WHEN
    asyncio.run(listener.CampaignListener._request_mission_later(SimpleNamespace(plugin=plugin), _server(status)))

    # THEN
    assert plugin.asked == asked


@pytest.mark.parametrize(("data", "asked"), [({"current_mission": "OT"}, ["My Server"]), ({}, [])])
def test_a_bot_that_starts_asks_the_mission_that_runs(data, asked):
    plugin = Plugin()

    async def register():
        await listener.CampaignListener.registerDCSServer(SimpleNamespace(plugin=plugin), _server(), data)
        await asyncio.sleep(0)

    asyncio.run(register())

    assert plugin.asked == asked


def test_the_command_goes_to_dcs_and_a_failure_does_not_stop_the_bot():
    sent, warned = [], []

    async def send_to_dcs(message):
        sent.append(message)
        raise ConnectionError("down")

    cog = SimpleNamespace(log=SimpleNamespace(warning=warned.append))
    asyncio.run(Campaign.request_mission(cog, SimpleNamespace(name="My Server", send_to_dcs=send_to_dcs)))

    assert sent == [{"command": "campaignMissionRequest"}]
    assert len(warned) == 1


def test_the_servers_route_reads_the_instance_s_campaign():
    cog = SimpleNamespace(service=SimpleNamespace(running_campaign=lambda instance: {"name": instance}))

    assert Campaign.running_campaign(cog, _server()) == {"name": "inst1"}
    assert Campaign.running_campaign(cog, _server(instance=None)) is None
    assert Campaign.running_campaign(cog, _server(is_remote=True)) is None


def test_another_node_s_instance_of_the_same_name_changes_nothing(service):
    # GIVEN the campaign of this node, and a server of another node on an instance of the same name
    say(service, SAID)
    me, remote = SimpleNamespace(plugin=SimpleNamespace(service=service)), _server(is_remote=True)

    # WHEN
    asyncio.run(listener.CampaignListener.campaignMissionStarted(me, remote, {"theatre": "Syria", "campaign": False}))
    asyncio.run(listener.CampaignListener.onMissionLoadEnd(me, remote, {}))

    # THEN
    assert service.running_campaign("inst1")["key"] == KEY
