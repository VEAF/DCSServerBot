"""Where a side last saw an enemy ground unit (VMCT FEAT-SITAC-GROUND-CONTACTS).

The mission sends every unit at its true place, with what each side holds on it (``contacts``).  A side's view shows the
last known place and never the true one; the game master's shows the true one."""
import copy
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from plugins.campaign import reader  # noqa: E402

TRUE_PLACE = {"lat": 42.6, "lon": 41.6, "mgrs": "37T TRUE", "elevation": 777, "heading": 123.5, "speed": 14.25}
LAST_PLACE = {"lat": 42.5, "lon": 41.5, "mgrs": "37T LAST", "elevation": 12, "heading": 90}


def tank(detected, contacts=None, **extra):
    out = {"name": "Armor-1", "side": "red", "kind": "ground", "type": "T-72B", "role": "heavy_armor", "group": "Armor",
           **TRUE_PLACE, "detected": detected, **extra}
    if contacts is not None:
        out["contacts"] = contacts
    return out


def live(unit, view, own):
    return reader.live_view_of({"units": [copy.deepcopy(unit)]}, view, own)["units"]


def saved(unit, view, own):
    return reader.view_of({"player_side": own, "units": [copy.deepcopy(unit)]}, view)["units"]


LOST = {"blue": {"age": 90, "left": 510, **LAST_PLACE}}


@pytest.mark.parametrize("read, detected", [(live, {"blue": True, "red": True}), (live, True), (saved, True)])
def test_a_lost_vehicle_shows_its_last_known_place_to_the_side_that_saw_it(read, detected):
    # GIVEN a red vehicle blue saw, that drove off since
    unit = tank(detected, LOST)

    # WHEN blue's view is read
    [seen] = read(unit, "advanced", "blue")

    # THEN it stands where blue last saw it, with its age and its time left, and nothing of its true place leaves
    assert {k: seen[k] for k in LAST_PLACE} == LAST_PLACE
    assert "speed" not in seen
    assert seen["contact"] == {"age": 90, "left": 510}
    assert seen["detected"] is True and "contacts" not in seen
    for value in TRUE_PLACE.values():
        assert str(value) not in str(seen)


@pytest.mark.parametrize("read, detected", [(live, {"blue": True, "red": True}), (saved, True)])
def test_the_game_master_sees_its_true_place(read, detected):
    [seen] = read(tank(detected, LOST), "full", "blue")
    assert {k: seen[k] for k in TRUE_PLACE} == TRUE_PLACE
    assert "contact" not in seen


def test_a_side_that_never_saw_it_gets_nothing():
    unit = tank({"blue": False, "red": True})
    assert live(unit, "advanced", "blue") == []


def test_its_own_side_sees_it_where_it_is_and_not_that_the_enemy_knows_it():
    [seen] = live(tank({"blue": True, "red": True}, LOST), "advanced", "red")
    assert {k: seen[k] for k in TRUE_PLACE} == TRUE_PLACE
    assert "contact" not in seen and "contacts" not in seen


def test_a_vehicle_seen_now_is_where_it_is():
    [seen] = live(tank({"blue": True, "red": True}, {"blue": {"age": 0, "left": 600}}), "advanced", "blue")
    assert {k: seen[k] for k in TRUE_PLACE} == TRUE_PLACE
    assert seen["contact"] == {"age": 0, "left": 600}


def test_what_the_last_place_lacks_is_not_taken_from_the_true_one():
    contact = {"age": 30, "left": 10, "lat": 42.5, "lon": 41.5}
    [seen] = live(tank({"blue": True, "red": True}, {"blue": contact}), "advanced", "blue")
    assert not {"mgrs", "elevation", "heading", "speed"} & set(seen)


@pytest.mark.parametrize("contact", [{"age": 30, "left": 10}, {"left": 10}, {"age": 30, "lat": 42.5, "lon": None}])
def test_a_lost_contact_without_a_place_is_left_out(contact):
    assert live(tank({"blue": True, "red": True}, {"blue": contact}), "advanced", "blue") == []


@pytest.mark.parametrize("contacts", [None, "x", {"red": {"age": 5, "left": 5, "lat": 1, "lon": 1}}, {"blue": None}])
def test_a_unit_without_a_contact_of_this_side_is_served_as_before(contacts):
    # a radar alone sees it, or the mission was built before the contacts
    [seen] = live(tank({"blue": True, "red": True}, contacts, contact={"secret": 1}), "advanced", "blue")
    assert {k: seen[k] for k in TRUE_PLACE} == TRUE_PLACE
    assert "contact" not in seen and "secret" not in str(seen)
