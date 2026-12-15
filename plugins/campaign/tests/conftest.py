"""The neutral names of the enemy's units are drawn at random at each start of the bot: the suites that check which units
a view lets through read them plain.  ``test_feedback.py`` checks the real ones."""
import pytest

pytest.importorskip("lupa")

from plugins.campaign import reader  # noqa: E402

real_mask = reader._mask


@pytest.fixture(autouse=True)
def plain_masks(monkeypatch):
    monkeypatch.setattr(reader, "_mask", lambda name: name)
