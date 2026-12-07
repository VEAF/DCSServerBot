"""From a mission event to the gateway's JSON (``plugins/srsgateway/payload.py``).

Pinned here: the conversion of the mission's fields ("251.0,124.0", "AM,FM", lat/lon/alt) to the JSON
of the gateway contract, the refusals (frequencies, modulations, coalition, position), and the sound
file check, whose path may come from an F10 marker: only a MP3/OGG of at most 10 MB, inside an allowed
folder once links are resolved, without "..".
"""
from __future__ import annotations

import pytest

from conftest import needs_symlinks, symlinks_available  # noqa: F401 (the skipif string needs it)
from plugins.srsgateway import payload
from plugins.srsgateway.payload import InvalidMessage, build_meta, build_say, resolve_sound_file


# ------------------------------------------------------------------------------------ conversion

def test_say_from_mission_fields():
    data = {"command": "srsSay", "text": "Kobuleti information Alpha", "frequencies": "251.0,124.0",
            "modulations": "AM,FM", "coalition": 2, "name": "ATIS Kobuleti", "voice": "fr_FR-siwis",
            "lat": 41.93, "lon": 41.86, "alt": 18}
    assert build_say(data, 5002) == {
        "srs_port": 5002,
        "frequencies": [251.0, 124.0],
        "modulations": ["AM", "FM"],
        "coalition": 2,
        "name": "ATIS Kobuleti",
        "text": "Kobuleti information Alpha",
        "voice": "fr_FR-siwis",
        "position": {"lat": 41.93, "lon": 41.86, "alt": 18.0},
    }


def test_defaults_when_optional_fields_are_missing():
    meta = build_say({"text": "hello", "frequencies": "251"}, 5012)
    assert meta == {"srs_port": 5012, "frequencies": [251.0], "modulations": ["AM"], "coalition": 0,
                    "name": None, "text": "hello", "voice": None}


def test_one_modulation_for_every_frequency_is_kept_as_is():
    assert build_meta({"frequencies": "251,124,30", "modulations": "fm"}, 1)["modulations"] == ["FM"]


@pytest.mark.parametrize("frequencies", [251, 251.0, [251, 124], {"1": 251, "2": 124}, " 251 , 124 "])
def test_frequencies_accept_lua_shapes(frequencies):
    assert build_meta({"frequencies": frequencies}, 1)["frequencies"][0] == 251.0


def test_float_coalition_from_lua():
    assert build_meta({"frequencies": "251", "coalition": 2.0}, 1)["coalition"] == 2


def test_position_without_alt_is_on_the_ground():
    assert build_meta({"frequencies": "251", "lat": 1, "lon": 2}, 1)["position"] == {"lat": 1, "lon": 2, "alt": 0}


def test_position_absent_means_no_range_limit():
    assert "position" not in build_meta({"frequencies": "251", "alt": 300}, 1)


# -------------------------------------------------------------------------------------- refusals

@pytest.mark.parametrize("data", [
    {"frequencies": "251"},                                   # no text
    {"frequencies": "251", "text": "   "},                    # blank text
    {"frequencies": "251", "text": 12},                       # not a text
    {"text": "x"},                                            # no frequency
    {"text": "x", "frequencies": "abc"},
    {"text": "x", "frequencies": "251,,124"},
    {"text": "x", "frequencies": "nan"},
    {"text": "x", "frequencies": "inf"},
    {"text": "x", "frequencies": "0"},
    {"text": "x", "frequencies": "251000"},                   # kHz, not MHz
    {"text": "x", "frequencies": ",".join(["251"] * 11)},
    {"text": "x", "frequencies": "251", "modulations": "XM"},
    {"text": "x", "frequencies": "251,124,30", "modulations": "AM,FM"},
    {"text": "x", "frequencies": "251", "coalition": 3},
    {"text": "x", "frequencies": "251", "coalition": 1.5},
    {"text": "x", "frequencies": "251", "coalition": "blue"},
    {"text": "x", "frequencies": "251", "lat": 41},           # lon missing
    {"text": "x", "frequencies": "251", "lat": 91, "lon": 0},
    {"text": "x", "frequencies": "251", "lat": "a", "lon": 0},
    {"text": "x", "frequencies": "251", "lat": 1, "lon": 2, "alt": "high"},
    {"text": "x", "frequencies": "251", "name": {"1": "a"}},
    {"text": "x", "frequencies": "251", "voice": 3},
])
def test_invalid_message_is_refused(data):
    with pytest.raises(InvalidMessage):
        build_say(data, 5002)


# ------------------------------------------------------------------------------------ sound file

@pytest.fixture
def sounds(tmp_path):
    folder = tmp_path / "sounds"
    (folder / "sub").mkdir(parents=True)
    (folder / "beacon.mp3").write_bytes(b"ID3 beacon")
    (folder / "sub" / "atis.OGG").write_bytes(b"OggS atis")
    (folder / "notes.txt").write_text("not a sound")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.mp3").write_bytes(b"secret")
    return folder


def test_absolute_file_inside_the_folder(sounds):
    assert resolve_sound_file(str(sounds / "beacon.mp3"), [str(sounds)]) == (sounds / "beacon.mp3").resolve()


def test_relative_file_is_looked_up_in_the_folders(sounds, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    assert resolve_sound_file("sub/atis.OGG", [str(other), str(sounds)]) == (sounds / "sub" / "atis.OGG").resolve()


@pytest.mark.parametrize("raw", [
    "../outside/secret.mp3",
    "sub/../../outside/secret.mp3",
    "sub\\..\\..\\outside\\secret.mp3",
])
def test_dot_dot_is_refused(sounds, raw):
    with pytest.raises(InvalidMessage, match=r"'\.\.'"):
        resolve_sound_file(raw, [str(sounds)])


def test_absolute_file_outside_the_folders_is_refused(sounds, tmp_path):
    with pytest.raises(InvalidMessage, match="outside"):
        resolve_sound_file(str(tmp_path / "outside" / "secret.mp3"), [str(sounds)])


@pytest.mark.parametrize("raw", [
    r"\\attacker\share\x.mp3",
    "//attacker/share/x.mp3",
    r"\\?\C:\x.mp3",
    r"\\.\pipe\x.mp3",
])
def test_network_and_device_paths_are_refused_before_any_access(sounds, raw, monkeypatch):
    def no_access(*_args, **_kwargs):
        raise AssertionError("the file system was asked about a hostile path")

    monkeypatch.setattr(payload.Path, "resolve", no_access)
    monkeypatch.setattr(payload.Path, "stat", no_access)
    with pytest.raises(InvalidMessage):
        resolve_sound_file(raw, [str(sounds)])


def test_absolute_path_outside_is_refused_before_any_access(sounds, tmp_path, monkeypatch):
    allowed = [str(sounds)]
    folders_resolved = sounds.resolve()  # resolved before the patch, as the function does with its folders

    def resolve_only_folders(self, *args, **kwargs):
        if self == sounds:
            return folders_resolved
        raise AssertionError("the file system was asked about a path outside the folders")

    monkeypatch.setattr(payload.Path, "resolve", resolve_only_folders)
    with pytest.raises(InvalidMessage, match="outside"):
        resolve_sound_file(str(tmp_path / "outside" / "secret.mp3"), allowed)


def test_other_extension_is_refused(sounds):
    with pytest.raises(InvalidMessage, match="not one of"):
        resolve_sound_file(str(sounds / "notes.txt"), [str(sounds)])


def test_no_allowed_folder_refuses_everything(sounds):
    with pytest.raises(InvalidMessage, match="allowed_dirs"):
        resolve_sound_file(str(sounds / "beacon.mp3"), [])


@pytest.mark.parametrize("raw", [None, "", "  ", 12])
def test_no_file_is_refused(sounds, raw):
    with pytest.raises(InvalidMessage):
        resolve_sound_file(raw, [str(sounds)])


def test_missing_file_is_refused(sounds):
    with pytest.raises(InvalidMessage, match="not found"):
        resolve_sound_file("ghost.mp3", [str(sounds)])


def test_folder_named_like_a_sound_is_refused(sounds):
    (sounds / "dir.mp3").mkdir()
    with pytest.raises(InvalidMessage, match="not a file"):
        resolve_sound_file("dir.mp3", [str(sounds)])


def test_prefix_of_the_folder_name_is_not_inside(sounds, tmp_path):
    twin = tmp_path / "sounds2"
    twin.mkdir()
    (twin / "x.mp3").write_bytes(b"x")
    with pytest.raises(InvalidMessage, match="outside"):
        resolve_sound_file(str(twin / "x.mp3"), [str(sounds)])


def test_file_over_the_limit_is_refused(sounds, monkeypatch):
    monkeypatch.setattr(payload, "MAX_FILE_SIZE", 5)
    with pytest.raises(InvalidMessage, match="at most"):
        resolve_sound_file(str(sounds / "beacon.mp3"), [str(sounds)])


@needs_symlinks
def test_link_leading_out_of_the_folder_is_refused(sounds, tmp_path):
    (sounds / "escape").symlink_to(tmp_path / "outside", target_is_directory=True)
    with pytest.raises(InvalidMessage, match="outside"):
        resolve_sound_file("escape/secret.mp3", [str(sounds)])
