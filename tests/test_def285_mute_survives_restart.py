"""DEF-285: a listener restart deleted the user's Herald mute."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import heyvox.main
from heyvox.audio import tts


@pytest.fixture()
def mute_flag(tmp_path, monkeypatch):
    flag = tmp_path / "herald-mute"
    monkeypatch.setattr("heyvox.constants.HERALD_MUTE_FLAG", str(flag))
    monkeypatch.setattr("heyvox.constants.VERBOSITY_FILE", str(tmp_path / "verbosity"))
    monkeypatch.setattr(tts, "_STYLE_FILE", str(tmp_path / "style"))
    monkeypatch.setattr(tts, "_muted", False)
    monkeypatch.setattr(tts, "_verbosity", tts._verbosity)
    monkeypatch.setenv("HEYVOX_TTS_ENGINE", "kokoro")
    return flag


def _start_listener_tts():
    tts.start_worker(SimpleNamespace(tts=SimpleNamespace(
        verbosity="full", style="detailed", engine="kokoro",
    )))


def test_service_start_keeps_the_mute(mute_flag):
    mute_flag.touch()
    _start_listener_tts()
    assert mute_flag.exists()


def test_service_start_does_not_mute_on_its_own(mute_flag):
    _start_listener_tts()
    assert not mute_flag.exists()


def test_unmute_after_restart_works(mute_flag):
    """The kept mute must live in the file only; `herald mute` just removes it."""
    mute_flag.touch()
    _start_listener_tts()
    mute_flag.unlink()
    assert not tts.is_muted(check_system=False)


def test_choosing_a_verbosity_still_unmutes(mute_flag):
    mute_flag.touch()
    tts.set_verbosity("full")
    assert not mute_flag.exists()


def test_startup_cleanup_does_not_list_the_mute_flag():
    source = re.sub(r"#.*", "", Path(heyvox.main.__file__).read_text())
    assert "HERALD_MUTE_FLAG" not in source
