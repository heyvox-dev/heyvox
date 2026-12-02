"""DEF-284: Herald spoke into a dictation that began while the STT model loaded.

preload_model() waited for the lock the model load holds, and start() wrote
the recording/pause flags only after it.
"""

import os
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

import heyvox.recording as recording
from heyvox.app_context import AppContext
from heyvox.audio import stt


@pytest.fixture
def unloaded_model(monkeypatch):
    monkeypatch.setattr(stt, "_engine", "mlx")
    monkeypatch.setattr(stt, "_mlx_loaded", threading.Event())
    monkeypatch.setattr(stt, "_mlx_lock", threading.Lock())
    monkeypatch.setattr(stt, "_schedule_unload", MagicMock())


def _rsm():
    config = MagicMock()
    config.stt.backend = "local"
    return recording.RecordingStateMachine(
        ctx=AppContext(), config=config, log_fn=lambda s: None, hud_send=lambda m: None
    )


def test_preload_returns_while_another_thread_loads(unloaded_model):
    with patch.object(stt, "_load_mlx_model") as load:
        stt._mlx_lock.acquire()
        done = threading.Event()
        threading.Thread(
            target=lambda: (stt.preload_model(), done.set()), daemon=True
        ).start()
        returned = done.wait(2)
        stt._mlx_loaded.set()  # the other thread finishes its load
        stt._mlx_lock.release()
        assert returned, "preload_model() blocked on the model-load lock"
        deadline = time.time() + 2
        while not stt._schedule_unload.called and time.time() < deadline:
            time.sleep(0.01)
        stt._schedule_unload.assert_called_once()
        load.assert_not_called()


def test_preload_loads_after_an_unload_held_the_lock(unloaded_model):
    loaded = threading.Event()
    with patch.object(stt, "_load_mlx_model", side_effect=loaded.set):
        stt._mlx_lock.acquire()
        threading.Thread(target=stt.preload_model, daemon=True).start()
        assert not loaded.wait(0.1)
        stt._mlx_lock.release()
        assert loaded.wait(2)


def test_tts_is_held_before_cue_and_preload(isolate_flags):
    seen = {}
    paused = MagicMock()

    def at_cue(*a, **k):
        seen["flag_at_cue"] = os.path.exists(recording.RECORDING_FLAG)

    def at_preload():
        seen["flag_at_preload"] = os.path.exists(recording.RECORDING_FLAG)
        seen["paused_at_preload"] = paused.called

    with patch("heyvox.audio.tts.set_recording", paused), \
         patch("heyvox.audio.cues.audio_cue", side_effect=at_cue), \
         patch("heyvox.audio.cues.get_cues_dir", return_value="/tmp"), \
         patch("heyvox.audio.media.pause_media"), \
         patch("heyvox.input.target.capture_lock", return_value=None), \
         patch("heyvox.ipc.update_state"), \
         patch.object(stt, "preload_model", side_effect=at_preload):
        _rsm().start(ptt=True)

    assert seen == {
        "flag_at_cue": True, "flag_at_preload": True, "paused_at_preload": True,
    }
