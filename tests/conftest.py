"""Shared fixtures for heyvox tests."""

import os
import sys
import subprocess
import pytest


def _blackhole_available() -> bool:
    """Check if BlackHole virtual audio driver is installed."""
    try:
        r = subprocess.run(
            ["system_profiler", "SPAudioDataType"],
            capture_output=True, text=True, timeout=5,
        )
        return "BlackHole" in r.stdout
    except Exception:
        return False


def _vox_running() -> bool:
    """Check if heyvox process is running."""
    from heyvox.constants import HEYVOX_PID_FILE
    return os.path.exists(HEYVOX_PID_FILE)


# Markers for conditional test skipping
blackhole_installed = pytest.mark.skipif(
    not _blackhole_available(),
    reason="BlackHole virtual audio driver not installed (brew install blackhole-2ch)",
)

vox_running = pytest.mark.skipif(
    not _vox_running(),
    reason="Vox is not running (start with: heyvox start)",
)


def _audio_device_available() -> bool:
    """Return True if a real audio input device is accessible."""
    try:
        import pyaudio
        pa = pyaudio.PyAudio()
        try:
            count = pa.get_device_count()
            for i in range(count):
                info = pa.get_device_info_by_index(i)
                if info.get("maxInputChannels", 0) > 0:
                    return True
            return False
        finally:
            pa.terminate()
    except Exception:
        return False


requires_audio = pytest.mark.skipif(
    not _audio_device_available(),
    reason="No physical audio input device (skip in CI)",
)


@pytest.fixture(autouse=True)
def isolate_flags(tmp_path, monkeypatch):
    """Redirect all flag files to a temp directory so tests never interfere
    with a running HeyVox instance.

    Patches both the constants module AND all modules that import constants
    at module level (e.g. tts.py imports RECORDING_FLAG on load).
    """
    rec_flag = str(tmp_path / "heyvox-recording")
    tts_flag = str(tmp_path / "heyvox-tts-playing")
    cmd_file = str(tmp_path / "heyvox-tts-cmd")
    hud_sock = str(tmp_path / "heyvox-hud.sock")
    tts_echo_journal = str(tmp_path / "heyvox-tts-echo.jsonl")

    # Patch source of truth
    monkeypatch.setattr("heyvox.constants.RECORDING_FLAG", rec_flag)
    monkeypatch.setattr("heyvox.constants.TTS_PLAYING_FLAG", tts_flag)
    monkeypatch.setattr("heyvox.constants.TTS_CMD_FILE", cmd_file)
    monkeypatch.setattr("heyvox.constants.HUD_SOCKET_PATH", hud_sock)
    monkeypatch.setattr("heyvox.constants.TTS_ECHO_JOURNAL", tts_echo_journal)
    try:
        monkeypatch.setattr("heyvox.audio.echo.TTS_ECHO_JOURNAL", tts_echo_journal)
    except AttributeError:
        pass  # Module not yet imported
    # DEF-276: the mic-level check reads the active mic, writes the per-mic
    # level history and may raise a HUD banner — keep all three off the live
    # instance's files.
    monkeypatch.setattr("heyvox.constants.ACTIVE_MIC_FILE", str(tmp_path / "heyvox-active-mic"))
    monkeypatch.setattr("heyvox.constants.HUD_BANNERS_FILE", str(tmp_path / "heyvox-hud-banners.json"))
    # DEF-295/297: restart records and stack dumps of the live listener.
    monkeypatch.setattr("heyvox.constants.MIC_RESTART_GUARD_FILE", str(tmp_path / "mic-restart-guard.json"))
    monkeypatch.setattr("heyvox.constants.DIAGNOSTICS_DIR", str(tmp_path / "diagnostics"))
    if "heyvox.main" in sys.modules:
        monkeypatch.setattr("heyvox.main.DIAGNOSTICS_DIR", str(tmp_path / "diagnostics"))
    monkeypatch.setattr("heyvox.audio.level._default_cache_dir", lambda: tmp_path / "cache")

    # An installed HeyVox.app must not change which program tests expect.
    monkeypatch.setattr("heyvox.setup.app.APP_PATH", tmp_path / "HeyVox.app")

    # Patch consumers that imported at module level
    try:
        monkeypatch.setattr("heyvox.audio.tts.RECORDING_FLAG", rec_flag)
        monkeypatch.setattr("heyvox.audio.tts.TTS_PLAYING_FLAG", tts_flag)
        monkeypatch.setattr("heyvox.audio.tts.TTS_CMD_FILE", cmd_file)
    except AttributeError:
        pass  # Module not imported yet — fine, will pick up patched constants

    try:
        monkeypatch.setattr("heyvox.main.RECORDING_FLAG", rec_flag)
        monkeypatch.setattr("heyvox.main.TTS_PLAYING_FLAG", tts_flag)
        monkeypatch.setattr("heyvox.main.HUD_SOCKET_PATH", hud_sock)
    except AttributeError:
        pass

    try:
        monkeypatch.setattr("heyvox.recording.RECORDING_FLAG", rec_flag)
    except AttributeError:
        pass

    try:
        monkeypatch.setattr("heyvox.recording.TTS_PLAYING_FLAG", tts_flag)
    except AttributeError:
        pass

    yield {
        "recording_flag": rec_flag,
        "tts_flag": tts_flag,
        "cmd_file": cmd_file,
        "hud_sock": hud_sock,
    }


@pytest.fixture(autouse=True)
def isolate_user_settings(tmp_path, monkeypatch):
    """DEF-293: the suite must not change the user's settings. set_verbosity()
    and set_tts_style() write state files and persist into config.yaml."""
    import heyvox.audio.tts

    monkeypatch.setattr("heyvox.config.CONFIG_FILE", tmp_path / "no-user-config" / "config.yaml")
    monkeypatch.setattr("heyvox.constants.VERBOSITY_FILE", str(tmp_path / "heyvox-verbosity"))
    monkeypatch.setattr("heyvox.constants.TTS_STYLE_FILE", str(tmp_path / "heyvox-tts-style"))
    monkeypatch.setattr(heyvox.audio.tts, "_STYLE_FILE", str(tmp_path / "heyvox-tts-style"))
    # main.py imported the name at module level and deletes the file at startup.
    if "heyvox.main" in sys.modules:
        monkeypatch.setattr("heyvox.main.VERBOSITY_FILE", str(tmp_path / "heyvox-verbosity"))


@pytest.fixture(autouse=True)
def isolate_orca_session_env(monkeypatch):
    """Tests must not talk to a real Orca: describe_cwd() (Herald worker label
    path) is gated on ORCA_AGENT_SESSION_ID, which a session running inside
    Orca has set. Same class of local-vs-CI coupling as the Hush socket below."""
    monkeypatch.delenv("ORCA_AGENT_SESSION_ID", raising=False)


@pytest.fixture(autouse=True)
def disable_live_frontmost(monkeypatch):
    """Keep tests that mock AppKit.NSWorkspace deterministic.

    heyvox.input.frontmost.frontmost_app() asks `lsappinfo` first (the live
    frontmost app of whatever machine runs the suite) and only then falls back
    to NSWorkspace. Disable the lsappinfo leg so the suite sees the mocked
    NSWorkspace, like CI does. tests/test_frontmost.py exercises the real leg
    with subprocess mocked."""
    monkeypatch.setattr("heyvox.input.frontmost._lsappinfo_front", lambda: None)


@pytest.fixture(autouse=True)
def disable_hush_socket(monkeypatch):
    """Force injection's osascript fallback so the suite is deterministic.

    press_enter()/type_text() try the Hush Chrome-extension socket first and
    skip subprocess entirely when it answers. With a real HeyVox/Hush running
    locally that socket exists, so tests that mock subprocess.run see zero calls
    and fail — while CI (no socket) passes. Neutralise the Hush path everywhere
    so `pytest` is green regardless of a running local HeyVox.
    """
    try:
        monkeypatch.setattr(
            "heyvox.input.injection._hush_send", lambda *a, **k: None
        )
    except (AttributeError, ImportError):
        pass  # injection module not importable in this environment — fine


@pytest.fixture
def mock_config():
    """Return a HeyvoxConfig with test-friendly defaults."""
    from heyvox.config import HeyvoxConfig

    return HeyvoxConfig(
        target_mode="always-focused",
        enter_count=0,
        push_to_talk={"enabled": False, "key": "fn"},
        tts={"enabled": False},
        mic_priority=["BlackHole 2ch", "MacBook Pro Microphone"],
        log_file="/dev/null",
    )
