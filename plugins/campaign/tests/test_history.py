"""The save history: tiers, dedupe, summary, the share out of reach, the before-restore copies and the restore.

The store is plain files under a folder (the Storage Box share in production, ``tmp_path`` here).
"""
import asyncio
import gzip
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

pytest.importorskip("lupa")

from plugins.campaign import history, reader  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "Saves"
GOOD = "Bouclier de l_Oronte"
KEY = "inst1@Bouclier"
#: 2026-12-07 00:00:00 UTC, a Monday: the simulated week starts on a day, an hour and a 6-minute boundary
T0 = datetime(2026, 12, 7, tzinfo=timezone.utc).timestamp()


def legacy_text() -> str:
    return (FIXTURES / GOOD / reader.STATE_FILE_NAME).read_text(encoding="utf-8")


def slot(text: str, seq: int, updated: float = 5432.5) -> str:
    """The fixture as a complete slot of ``seq``, its mission time set to ``updated``."""
    body = text.replace('["updated"]=5432.5', f'["updated"]={updated}')
    assert body.startswith("return {")
    return f'return {{["seq"]={seq},' + body[len("return {"):] + f"\n-- VEAF-STATE-COMPLETE {seq}\n"


def block_of(text: str) -> dict:
    return reader.parse_state(text)


# --------------------------------------------------------------------------------------- tiers


def tiers_of(times: list[float], now: float) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for t in times:
        out.setdefault(history.tier_of(t, now), []).append(t)
    return out


def test_tiers_after_a_simulated_week_of_saves_every_minute():
    kept: list[float] = []
    now = T0
    for minute in range(7 * 24 * 60):
        now = T0 + minute * 60
        kept = sorted(history.keep(kept + [now], now))
    tiers = tiers_of(kept, now)
    hour, hourly, daily = tiers["hour"], tiers["hourly"], tiers["daily"]
    assert len(hour) == 10
    assert len(hourly) == 11
    # days 0 to 5 by their last save, day 6 by its last save older than the hourly tier (11:59)
    assert len(daily) == 7
    assert len(kept) == 28
    # one per 6 minutes, one per hour, one per day, and the newest save always kept
    assert now in kept
    assert all(b - a == 360 for a, b in zip(hour, hour[1:]))
    assert all(b - a == 3600 for a, b in zip(hourly, hourly[1:]))
    assert all(b - a == 86400 for a, b in zip(daily[:6], daily[1:6]))
    assert daily[-1] == T0 + 6 * 86400 + 11 * 3600 + 59 * 60
    assert all(now - t < 3600 for t in hour)
    assert all(3600 <= now - t <= 12 * 3600 for t in hourly)


def test_tiers_drop_what_is_older_than_thirty_days():
    now = T0 + 40 * 86400
    times = [T0 + d * 86400 for d in range(41)]
    kept = history.keep(times, now)
    assert min(kept) >= now - 30 * 86400
    assert len([t for t in kept if history.tier_of(t, now) == "daily"]) <= 30


def test_tiers_keep_the_newest_of_each_slot():
    now = T0 + 3600
    times = [now - 400, now - 380, now - 370, now]
    kept = history.keep(times, now)
    assert now in kept
    # now-400 and now-370 share a 6-minute slot with now-380: only the newest of the three is kept
    assert kept == {now, now - 370}


# --------------------------------------------------------------------------------- copies


@pytest.fixture
def store(tmp_path) -> history.HistoryStore:
    return history.HistoryStore(tmp_path / "campaign-saves")


def test_a_copy_is_compressed_with_its_summary(store):
    text = slot(legacy_text(), 7)
    summary = store.take_copy(KEY, text, block_of(text), saved_at=T0, now=T0)
    assert summary is not None
    folder = store.root / KEY / "copies"
    copy_id = history.stamp(T0)
    assert gzip.decompress((folder / f"{copy_id}.state.gz").read_bytes()).decode("utf-8") == text
    assert json.loads(gzip.decompress((folder / f"{copy_id}.sitac.json.gz").read_bytes())) == block_of(text)
    on_disk = json.loads((folder / f"{copy_id}.json").read_text(encoding="utf-8"))
    assert on_disk == summary
    assert summary["id"] == copy_id
    assert summary["kind"] == "copy"
    assert summary["saved_at"] == "2026-12-07T00:00:00Z"
    assert summary["mission_time"] == 5432.5
    assert summary["campaign"] == "Bouclier de l'Oronte"
    assert summary["seq"] == 7
    assert summary["sides"]["blue"] == {"credits": 1915, "resources": 600}
    assert summary["sides"]["red"] == {"resources": 250}
    assert sum(summary["zones"].values()) == len(block_of(text)["zones"])
    assert summary["since_previous"] is None


def test_a_summary_keeps_each_side_s_air_stock_not_its_priority_base(store):
    # VMCT FEAT-CAMPAIGN-AIR-ECONOMY: the air stock is a stock like the others; the priority base is not one
    text = slot(legacy_text(), 7)
    block = block_of(text)
    block["sides"]["red"].update({"air": 120, "priority_base": "Aleppo"})
    summary = store.take_copy(KEY, text, block, saved_at=T0, now=T0)
    assert summary is not None
    assert summary["sides"]["red"] == {"resources": 250, "air": 120}


def test_a_copy_identical_to_the_previous_one_is_not_stored(store):
    text = slot(legacy_text(), 7)
    assert store.take_copy(KEY, text, block_of(text), saved_at=T0, now=T0) is not None
    # the same state saved again under another seq (a server restarted with nothing played): not stored twice
    again = slot(legacy_text(), 8)
    assert store.take_copy(KEY, again, block_of(again), saved_at=T0 + 60, now=T0 + 60) is None
    assert len(store.copies(KEY)) == 1


def test_a_copy_says_what_changed_since_the_previous_one(store):
    first = slot(legacy_text(), 7)
    store.take_copy(KEY, first, block_of(first), saved_at=T0, now=T0)
    block = block_of(first)
    zone = block["zones"][0]
    old_owner = zone["owner"]
    second = slot(legacy_text(), 8, updated=5492.5)
    block2 = block_of(second)
    block2["zones"][0]["owner"] = "red" if old_owner != "red" else "blue"
    summary = store.take_copy(KEY, second, block2, saved_at=T0 + 60, now=T0 + 60)
    assert summary["since_previous"]["zones_changed"] == [
        {"zone": zone["name"], "from": old_owner, "to": block2["zones"][0]["owner"]}]


def test_copies_are_thinned_after_each_copy(store):
    for minute in range(90):
        text = slot(legacy_text(), minute + 1, updated=5432.5 + minute * 60)
        store.take_copy(KEY, text, block_of(text), saved_at=T0 + minute * 60, now=T0 + minute * 60)
    copies = store.copies(KEY)
    ids = [c["id"] for c in copies]
    assert ids == sorted(ids, reverse=True)
    now = T0 + 89 * 60
    kept = {history.parse_stamp(c["id"]) for c in copies}
    assert kept == history.keep(kept, now)
    folder = store.root / KEY / "copies"
    # every copy file has its summary, and nothing else is left
    assert sorted(p.name for p in folder.iterdir()) == sorted(
        [f"{i}{suffix}" for i in ids for suffix in history.COPY_SUFFIXES])


def test_an_unreachable_share_raises_oserror_and_leaves_nothing_half_written(tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("x")
    broken = history.HistoryStore(blocker / "campaign-saves")
    text = slot(legacy_text(), 7)
    with pytest.raises(OSError):
        broken.take_copy(KEY, text, block_of(text), saved_at=T0, now=T0)


def test_a_campaign_key_that_is_not_one_is_refused(store):
    with pytest.raises(ValueError):
        store.campaign_dir("../escape")
    with pytest.raises(ValueError):
        store.read_copy(KEY, "copies/../../x")


# ----------------------------------------------------------------------- before restore


def test_before_restore_copies_are_outside_the_tiers_and_the_last_five_are_kept(store):
    text = slot(legacy_text(), 7)
    for i in range(7):
        store.save_before_restore(KEY, text, block_of(text), now=T0 + i * 60)
    before = store.before_restore(KEY)
    assert [b["id"] for b in before] == [history.stamp(T0 + i * 60) for i in range(6, 1, -1)]
    assert all(b["kind"] == "before-restore" for b in before)
    assert store.copies(KEY) == []


# --------------------------------------------------------------------------------- restore


class FakeServer:
    """The steps of a restore, recorded; ``fail_at`` makes one of them raise."""

    def __init__(self, state_path: Path, players: int = 0, fail_at: str | None = None):
        self.state_path = state_path
        self.player_count = players
        self.fail_at = fail_at
        self.steps: list[str] = []
        self.warnings: list[tuple[int, bool]] = []

    def players(self) -> int:
        return self.player_count

    async def warn(self, seconds_left: int, first: bool) -> None:
        self.warnings.append((seconds_left, first))

    def _step(self, name: str) -> None:
        self.steps.append(name)
        if self.fail_at == name:
            raise RuntimeError(f"{name} failed")

    async def stop(self) -> None:
        self._step("stop")

    async def start(self) -> None:
        self._step("start")

    def drop_cache(self) -> None:
        self._step("drop_cache")


async def no_sleep(_seconds: float) -> None:
    return None


@pytest.fixture
def campaign(tmp_path, store):
    """A campaign folder holding a present state (seq 20), and a copy of an older one (seq 7) in the history."""
    folder = tmp_path / "Saves" / "Bouclier"
    folder.mkdir(parents=True)
    state_path = folder / reader.STATE_FILE_NAME
    present = slot(legacy_text(), 20, updated=9999.5)
    state_path.write_text(present, encoding="utf-8")
    reader.second_slot_path(state_path).write_text(slot(legacy_text(), 19, updated=9939.5), encoding="utf-8")
    reader.temporary_path(state_path).write_text("return {", encoding="utf-8")
    old = slot(legacy_text(), 7)
    store.take_copy(KEY, old, block_of(old), saved_at=T0, now=T0)
    return state_path, present, old


def request(role="game_master", warn=False, copy=None, delay=0):
    return history.RestoreRequest(key=KEY, copy_id=copy or f"copies/{history.stamp(T0)}", role=role,
                                  by="Zip", warn=warn, delay=delay)


def run_restore(store, state_path, present, server, req):
    return asyncio.run(history.restore(
        store, req, state_path=state_path, current_text=present, current_block=block_of(present),
        players=server.players, warn=server.warn, stop=server.stop, start=server.start,
        drop_cache=server.drop_cache, sleep=no_sleep, now=lambda: T0 + 7200))


def test_a_restore_writes_the_copy_into_both_slots_after_a_before_restore_copy(store, campaign):
    state_path, present, old = campaign
    server = FakeServer(state_path)
    run_restore(store, state_path, present, server, request())
    assert server.steps == ["stop", "drop_cache", "start"]
    assert state_path.read_text(encoding="utf-8") == old
    assert reader.second_slot_path(state_path).read_text(encoding="utf-8") == old
    assert not reader.temporary_path(state_path).exists()
    before = store.before_restore(KEY)
    assert len(before) == 1
    assert store.read_copy(KEY, f"before-restore/{before[0]['id']}") == present
    log = store.restores(KEY)
    assert [entry["status"] for entry in log] == ["scheduled", "done"]
    assert log[-1]["by"] == "Zip" and log[-1]["role"] == "game_master" and log[-1]["warned"] is False
    assert log[-1]["copy"] == f"copies/{history.stamp(T0)}"
    assert log[-1]["before_restore"] == f"before-restore/{before[0]['id']}"


def test_a_restore_touches_the_history_folder_off_the_event_loop(store, campaign, monkeypatch):
    """The folder may be a share that hangs: every file access of a restore runs in a worker thread."""
    import threading
    state_path, present, _ = campaign
    loop_thread = threading.get_ident()
    seen = []
    for name in ("has_copy", "read_copy", "log_restore", "save_before_restore"):
        original = getattr(store, name)

        def spy(*args, _original=original, _name=name, **kwargs):
            seen.append((_name, threading.get_ident() != loop_thread))
            return _original(*args, **kwargs)
        monkeypatch.setattr(store, name, spy)
    original_write = history.write_slots

    def write_spy(*args):
        seen.append(("write_slots", threading.get_ident() != loop_thread))
        return original_write(*args)
    monkeypatch.setattr(history, "write_slots", write_spy)
    run_restore(store, state_path, present, FakeServer(state_path), request())
    assert {name for name, _ in seen} == {"has_copy", "read_copy", "log_restore", "save_before_restore",
                                          "write_slots"}
    assert all(off_loop for _, off_loop in seen), seen


def test_a_game_master_cannot_restore_while_a_player_is_connected(store, campaign):
    state_path, present, _ = campaign
    server = FakeServer(state_path, players=1)
    with pytest.raises(history.RestoreRefused) as refused:
        run_restore(store, state_path, present, server, request())
    assert refused.value.reason == "players_connected"
    assert server.steps == []
    assert state_path.read_text(encoding="utf-8") == present
    assert store.before_restore(KEY) == []


def test_an_admin_restores_with_players_and_warns_them_first(store, campaign):
    state_path, present, old = campaign
    server = FakeServer(state_path, players=3)
    run_restore(store, state_path, present, server, request(role="admin", warn=True, delay=120))
    # warned at once, then every 30 seconds until the restore
    assert server.warnings == [(120, True), (90, False), (60, False), (30, False)]
    assert state_path.read_text(encoding="utf-8") == old
    log = store.restores(KEY)
    assert log[-1]["warned"] is True and log[-1]["players"] == 3


def test_an_admin_without_warning_does_not_wait(store, campaign):
    state_path, present, _ = campaign
    server = FakeServer(state_path, players=2)
    run_restore(store, state_path, present, server, request(role="admin", warn=False, delay=120))
    assert server.warnings == []
    assert server.steps == ["stop", "drop_cache", "start"]


def test_an_unknown_role_or_copy_is_refused(store, campaign):
    state_path, present, _ = campaign
    server = FakeServer(state_path)
    with pytest.raises(history.RestoreRefused) as refused:
        run_restore(store, state_path, present, server, request(role="pilot"))
    assert refused.value.reason == "forbidden"
    with pytest.raises(history.RestoreRefused) as refused:
        run_restore(store, state_path, present, server, request(copy="copies/20000101T000000Z"))
    assert refused.value.reason == "unknown_copy"
    assert server.steps == []


@pytest.mark.parametrize("step", ["stop", "drop_cache", "start"])
def test_a_failure_at_any_step_leaves_the_before_restore_copy_and_a_readable_state(store, campaign, step):
    state_path, present, _ = campaign
    server = FakeServer(state_path, fail_at=step)
    with pytest.raises(RuntimeError):
        run_restore(store, state_path, present, server, request())
    assert len(store.before_restore(KEY)) == 1
    for path in (state_path, reader.second_slot_path(state_path)):
        assert reader.slot_kind(path.read_text(encoding="utf-8"))[0] == "complete"
    log = store.restores(KEY)
    assert log[-1]["status"] == "failed" and log[-1]["step"] == step


def test_a_before_restore_copy_restores_the_present(store, campaign):
    state_path, present, old = campaign
    run_restore(store, state_path, present, FakeServer(state_path), request())
    back = store.before_restore(KEY)[0]["id"]
    run_restore(store, state_path, old, FakeServer(state_path), request(copy=f"before-restore/{back}"))
    assert state_path.read_text(encoding="utf-8") == present


def test_the_restore_log_survives_a_copy_of_the_share(store, campaign, tmp_path):
    state_path, present, _ = campaign
    run_restore(store, state_path, present, FakeServer(state_path), request())
    moved = tmp_path / "elsewhere"
    shutil.copytree(store.root, moved)
    assert history.HistoryStore(moved).restores(KEY) == store.restores(KEY)
