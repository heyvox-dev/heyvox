"""DEF-295: a USB headset that is switched off while its dongle stays plugged in
must not restart HeyVox every half hour.

Both that headset and stale PortAudio state (DEF-282) look the same inside the
listener. A check in a fresh process tells them apart, and an automatic restart
happens at most once per device until something changes.
"""
import os
import threading
import types

import numpy as np
import pytest

pytest.importorskip("pyaudio")

from heyvox import device_manager as dmod
from heyvox import main as hmain
from heyvox.audio import mic, mic_check, restart_guard
from heyvox.device_manager import DeviceManager

HEADSET = "Test USB Headset"
BUILTIN = "MacBook Pro Microphone"


class FakePyAudio:
    """Two inputs: the headset fails as configured, the built-in mic works."""

    headset_level = 0
    headset_error = None

    def get_device_count(self):
        return 2

    def get_device_info_by_index(self, i):
        return {"name": [HEADSET, BUILTIN][i], "index": i,
                "maxInputChannels": 1, "maxOutputChannels": 0}

    def open(self, *, input_device_index, frames_per_buffer, **_kw):
        if input_device_index == 0 and self.headset_error is not None:
            raise self.headset_error
        level = self.headset_level if input_device_index == 0 else 100
        data = np.full(frames_per_buffer, level, dtype=np.int16).tobytes()
        return types.SimpleNamespace(
            read=lambda *a, **k: data, close=lambda: None, stop_stream=lambda: None,
        )

    def terminate(self):
        pass


class World:
    """The listener across its own restarts, with a clock that is moved by hand."""

    def __init__(self, monkeypatch, tmp_path):
        self.monkeypatch = monkeypatch
        self.now = 1_000_000.0
        self.logs = []
        self.huds = []
        self.restarts = 0
        self.checks = 0
        self.fresh = ("level", 0)  # what a fresh process reads
        self.live = {HEADSET.lower(), BUILTIN.lower()}
        world = self

        class Check:
            done, detail = True, ""

            def __init__(self, name, _rate, _chunk):
                self.name = name
                self.status, self.level = world.fresh
                world.checks += 1

            def start(self):
                return self

        mp = monkeypatch
        mp.setattr("time.time", lambda: self.now)
        mp.setattr("time.sleep", lambda _s: None)
        mp.setattr(dmod, "FreshProcessCheck", Check)
        mp.setattr(dmod.pyaudio, "PyAudio", FakePyAudio)
        mp.setattr(FakePyAudio, "headset_level", 0)
        mp.setattr(FakePyAudio, "headset_error", None)
        for mod in (mic, dmod):
            mp.setattr(mod, "is_usb_transport", lambda n: "usb" in n.lower())
            mp.setattr(mod, "get_dead_input_device_names", lambda: set())
            mp.setattr(mod, "get_live_input_device_names", lambda: self.live)
        mp.setattr(mic, "_log", self.logs.append)
        mp.setattr("heyvox.audio.bt.get_bluetooth_input_device_names", lambda: set())
        mp.setattr(dmod, "device_change_cue", lambda *a: None)
        mp.setattr(DeviceManager, "_maybe_surface_demotion", lambda *a: None)
        mp.setattr(dmod, "ACTIVE_MIC_FILE", str(tmp_path / "active"))
        mp.setattr(dmod, "MIC_SWITCH_REQUEST_FILE", str(tmp_path / "req"))
        mp.setattr(hmain, "MIC_SWITCH_REQUEST_FILE", str(tmp_path / "req"))
        mp.setattr(hmain, "HOTPLUG_RESTART_MARKER", str(tmp_path / "marker"))
        mp.setattr(hmain, "_release_singleton", lambda: None)
        mp.setattr(hmain.os, "execv", self._execv)
        self.start()

    def _execv(self, *_a):
        self.restarts += 1
        self.start()

    def start(self):
        """A fresh process image: module state is gone, files stay."""
        mic._device_cooldowns.clear()
        mic._device_failure_counts.clear()
        mic._probe_error_devices.clear()
        mic._last_probe_levels.clear()
        mic._stuck_probes.clear()
        config = types.SimpleNamespace(
            mic_priority=[HEADSET, BUILTIN], excluded_devices=[],
            audio=types.SimpleNamespace(sample_rate=16000, chunk_size=1280),
        )
        # Rank 0 is accepted without audio at startup (virtual devices), which
        # is not what this is about: start on the built-in mic.
        self.dm = dm = DeviceManager(
            ctx=types.SimpleNamespace(
                is_recording=False, busy=False, last_good_audio_time=0.0,
                dead_mic_zero_chunks=0, dead_mic_low_chunks=0,
                last_read_time=0.0, mic_just_switched=False,
                shutdown=threading.Event(),
            ),
            config=config, log_fn=self.logs.append, hud_send=self.huds.append,
        )
        dm.pa = FakePyAudio()
        dm.stream = dm.pa.open(input_device_index=1, frames_per_buffer=1280)
        dm.dev_index, dm.dev_name = 1, BUILTIN
        dm._report_restart_outcome()

    def run(self, minutes):
        """The part of the main loop that scans and restarts."""
        for _ in range(int(minutes * 60 / 3)):
            self.now += 3.1
            self.dm.scan()
            missed = self.dm.pop_hotplug_restart_request()
            if missed:
                hmain._restart_for_hotplug_candidate(
                    missed, self.logs.append, self.huds.append, self.dm.ctx, 300.0, [],
                    reason=self.dm.hotplug_restart_reason,
                )

    def lines(self, text):
        return [line for line in self.logs if text in line]


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = World(monkeypatch, tmp_path)
    yield w
    w.monkeypatch.undo()
    for state in (mic._device_cooldowns, mic._device_failure_counts,
                  mic._probe_error_devices, mic._last_probe_levels, mic._stuck_probes):
        state.clear()


def test_headset_off_never_restarts(world):
    world.run(minutes=180)
    assert world.restarts == 0
    assert world.checks > 10
    assert world.huds == []
    assert len(world.lines("headset off or muted")) == 1


def test_switching_the_headset_on_is_noticed_within_two_minutes(world):
    world.run(minutes=60)
    world.monkeypatch.setattr(FakePyAudio, "headset_level", 300)
    world.run(minutes=2)
    assert world.dm.dev_name == HEADSET
    assert world.restarts == 0


@pytest.mark.parametrize("error", [None, OSError(-9986, "Internal PortAudio error")])
def test_stale_portaudio_still_restarts(world, error):
    """DEF-282 in both forms: zeros, and -9986 on every open."""
    world.monkeypatch.setattr(FakePyAudio, "headset_error", error)
    world.fresh = ("level", 300)
    world.run(minutes=8)
    assert world.restarts == 1


def test_a_restart_that_helped_is_logged_and_allows_the_next_one(world):
    world.fresh = ("level", 300)
    world.run(minutes=8)
    assert world.restarts == 1
    world.monkeypatch.setattr(FakePyAudio, "headset_level", 300)
    world.run(minutes=2)
    assert world.dm.dev_name == HEADSET
    assert world.lines("delivers audio again")
    assert restart_guard.open_records() == {}


@pytest.mark.parametrize("fresh", [("timeout", 0), ("failed", 0), ("missing", 0), ("level", 300)])
def test_a_useless_restart_is_not_repeated(world, fresh):
    """Issue #90: one restart, not a series, also when the check cannot tell."""
    world.fresh = fresh
    world.run(minutes=240)
    assert world.restarts == 1
    assert len(world.lines("did not help")) == 1
    assert len(world.lines("not again until something changes")) == 1


def test_unplugging_allows_another_restart(world):
    world.fresh = ("level", 300)
    world.run(minutes=30)
    assert world.restarts == 1
    world.live = {BUILTIN.lower()}
    world.run(minutes=1)
    world.live = {HEADSET.lower(), BUILTIN.lower()}
    world.run(minutes=10)
    assert world.restarts == 2


def test_headset_quiet_then_live_only_elsewhere_allows_another_restart(world):
    world.fresh = ("level", 300)
    world.run(minutes=30)
    assert world.restarts == 1
    world.fresh = ("level", 0)
    world.run(minutes=10)
    world.fresh = ("level", 300)
    world.run(minutes=10)
    assert world.restarts == 2


def test_menu_pick_clears_the_record(world):
    restart_guard.record(HEADSET, "stale")
    world.dm._do_manual_pin = lambda *a: True
    world.dm._manual_pin_or_restart(HEADSET, 16000, 1280)
    assert restart_guard.open_records() == {}


# --- record across processes -------------------------------------------------

def test_record_of_another_process_does_not_count(monkeypatch):
    restart_guard.record(HEADSET, "stale")
    assert restart_guard.blocked(HEADSET)
    pid = os.getpid()
    monkeypatch.setattr(restart_guard.os, "getpid", lambda: pid + 1)
    assert not restart_guard.blocked(HEADSET)


def test_unreadable_record_file_blocks_nothing(tmp_path):
    with open(tmp_path / "mic-restart-guard.json", "w") as f:
        f.write('{"x": 1}')
    assert not restart_guard.blocked(HEADSET)
    restart_guard.record(HEADSET, "stale")
    assert restart_guard.blocked(HEADSET)


# --- the child process -------------------------------------------------------

def _run_check(monkeypatch, code, timeout=15.0):
    import sys
    monkeypatch.setattr(mic_check, "CHECK_TIMEOUT_SECS", timeout)
    check = mic_check.FreshProcessCheck(HEADSET, 16000, 1280)
    check._cmd = [sys.executable, "-c", code]
    check.start()
    assert check._finished.wait(20)
    return check


def test_check_reads_the_result_line(monkeypatch):
    check = _run_check(monkeypatch, """print('noise'); print('{"status": "level", "level": 42}')""")
    assert (check.status, check.level) == ("level", 42)


def test_check_that_hangs_is_killed(monkeypatch):
    check = _run_check(monkeypatch, "import time; time.sleep(60)", timeout=0.5)
    assert check.status == "timeout"


def test_check_that_crashes_is_inconclusive(monkeypatch):
    assert _run_check(monkeypatch, "import os; os.abort()").status == "failed"


@pytest.mark.parametrize("level,error,expected", [
    (300, None, {"status": "level", "level": 300}),
    (0, None, {"status": "level", "level": 0}),
    (0, OSError(-9986, "Internal PortAudio error"), "open-error"),
])
def test_measure(monkeypatch, level, error, expected):
    monkeypatch.setattr("pyaudio.PyAudio", FakePyAudio)
    monkeypatch.setattr(FakePyAudio, "headset_level", level)
    monkeypatch.setattr(FakePyAudio, "headset_error", error)
    result = mic_check.measure(HEADSET, 16000, 1280)
    assert result == expected or result["status"] == expected
    assert mic_check.measure("Not There", 16000, 1280) == {"status": "missing"}
