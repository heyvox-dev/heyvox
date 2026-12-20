"""DEF-296 / DEF-297: a mic probe that never returns.

Its thread sits inside PortAudio and keeps using its stream. Closing the stream
or terminating its PyAudio instance frees memory under it (SIGSEGV, DEF-272),
and waiting for it without a limit blocks the main loop.
"""
import threading
import time
import types

import pytest

pytest.importorskip("pyaudio")

import pyaudio

from heyvox import device_manager as dmod
from heyvox import main as hmain
from heyvox import thread_names
from heyvox.audio import mic, restart_guard
from heyvox.device_manager import DeviceManager

HEADSET = "Test USB Headset"
BUILTIN = "MacBook Pro Microphone"


class Stream:
    def __init__(self, pa, block_in):
        self.pa, self.block_in = pa, block_in
        self.in_use = False
        self.closed_under_reader = False
        self.closed = False

    def read(self, n, exception_on_overflow=False):
        if self.block_in == "read":
            self.in_use = True
            self.pa.release.wait()
            self.in_use = False
        return b"\x64\x00" * n

    def stop_stream(self):
        pass

    def close(self):
        self.closed_under_reader |= self.in_use
        if self.block_in == "close":
            self.pa.release.wait()
        self.closed = True


class FakePyAudio:
    """Like PyAudio, terminate() closes every stream of the instance."""

    instances: list = []
    release: threading.Event
    block_in = "read"

    def __init__(self):
        self.streams = []
        self.terminated = False
        FakePyAudio.instances.append(self)

    def get_device_count(self):
        return 2

    def get_device_info_by_index(self, i):
        return {"name": [HEADSET, BUILTIN][i], "index": i,
                "maxInputChannels": 1, "maxOutputChannels": 0}

    def open(self, *, input_device_index, **_kw):
        stream = Stream(self, self.block_in if input_device_index == 0 else None)
        self.streams.append(stream)
        if input_device_index == 0 and self.block_in == "open":
            self.release.wait()
        return stream

    def terminate(self):
        self.terminated = True
        for stream in self.streams:
            stream.close()


@pytest.fixture
def pa_world(monkeypatch, tmp_path):
    release = threading.Event()
    monkeypatch.setattr(FakePyAudio, "instances", [])
    monkeypatch.setattr(FakePyAudio, "release", release, raising=False)
    monkeypatch.setattr(FakePyAudio, "block_in", "read")
    monkeypatch.setattr(pyaudio, "PyAudio", FakePyAudio)
    monkeypatch.setattr(mic, "PROBE_DEADLINE_SECS", 0.2, raising=False)
    for mod in (mic, dmod):
        monkeypatch.setattr(mod, "is_usb_transport", lambda n: "usb" in n.lower())
        monkeypatch.setattr(mod, "get_dead_input_device_names", lambda: set())
        monkeypatch.setattr(mod, "get_live_input_device_names",
                            lambda: {HEADSET.lower(), BUILTIN.lower()})
    monkeypatch.setattr(hmain, "_release_singleton", lambda: None)
    monkeypatch.setattr(hmain, "_stuck_probe_logged", set())
    yield types.SimpleNamespace(release=release, pa=FakePyAudio)
    release.set()
    for thread in threading.enumerate():
        if thread.name.startswith(("probe-", "mic-select-")):
            thread.join(5)
    for state in (mic._device_cooldowns, mic._device_failure_counts,
                  mic._probe_error_devices, mic._last_probe_levels, mic._stuck_probes):
        state.clear()


def _dm():
    logs = []
    dm = DeviceManager(
        ctx=types.SimpleNamespace(is_recording=False, busy=False),
        config=types.SimpleNamespace(
            mic_priority=[HEADSET, BUILTIN], excluded_devices=[],
            audio=types.SimpleNamespace(sample_rate=16000, chunk_size=1280),
        ),
        log_fn=logs.append, hud_send=lambda m: None,
    )
    dm.logs = logs
    dm.pa = FakePyAudio()
    dm.stream = dm.pa.open(input_device_index=1)
    dm.dev_index, dm.dev_name = 1, BUILTIN
    return dm


def _all_streams():
    return [s for pa in FakePyAudio.instances for s in pa.streams]


# --- DEF-296: nothing is freed under the thread -------------------------------

def test_timed_out_probe_keeps_its_stream_and_context(pa_world):
    """Issue #86 "Done when": stream not closed, context not terminated."""
    dm = _dm()
    assert dm._do_mic_switch(HEADSET, [HEADSET, BUILTIN], 16000, 1280) is False
    stuck = [s for s in _all_streams() if s.in_use]
    assert len(stuck) == 1
    assert not stuck[0].closed_under_reader
    assert not stuck[0].pa.terminated
    assert dm.dev_name == BUILTIN


@pytest.mark.parametrize("recover", ["reinit", "handle_io_error", "cleanup"])
def test_recovery_paths_leave_the_stuck_context_alone(pa_world, monkeypatch, recover):
    """The probe may run on the manager's own instance (startup, recovery)."""
    dm = _dm()
    monkeypatch.setattr(dmod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(dmod, "device_change_cue", lambda *a: None)
    monkeypatch.setattr(dm, "_maybe_surface_demotion", lambda *a: None)
    monkeypatch.setattr(dmod, "ACTIVE_MIC_FILE", "/dev/null")
    old_pa = dm.pa
    assert mic.probe_device_level(old_pa, 0, HEADSET) == 0
    dm.ctx.last_good_audio_time = 0.0
    getattr(dm, recover)()
    assert not old_pa.terminated
    assert not any(s.closed_under_reader for s in _all_streams())


def test_stuck_device_is_not_probed_again(pa_world):
    pa = FakePyAudio()
    mic.probe_device_level(pa, 0, HEADSET)
    mic.probe_device_level(pa, 0, HEADSET)
    assert len(pa.streams) == 1
    assert mic.is_probe_stuck(HEADSET)


def test_late_probe_cleans_up_after_itself(pa_world):
    pa = FakePyAudio()
    mic.probe_device_level(pa, 0, HEADSET)
    thread = mic._stuck_probes[0][1]
    pa_world.release.set()
    thread.join(5)
    assert pa.streams[0].closed and not pa.streams[0].closed_under_reader
    assert mic.stuck_probes() == []
    mic.terminate_pa(pa)
    assert pa.terminated


def test_healthy_probe_closes_its_stream_and_context(pa_world, monkeypatch):
    monkeypatch.setattr(FakePyAudio, "block_in", None)
    pa = FakePyAudio()
    assert mic.probe_device_level(pa, 0, HEADSET) == 100
    assert pa.streams[0].closed
    mic.terminate_pa(pa)
    assert pa.terminated


# --- DEF-296: restart once idle, not in a loop --------------------------------

@pytest.fixture
def restart(pa_world, monkeypatch):
    execs, logs = [], []
    monkeypatch.setattr(hmain.os, "execv", lambda *a: execs.append(a))
    monkeypatch.setattr(hmain.time, "sleep", lambda _s: None)
    monkeypatch.setattr(hmain, "_STUCK_PROBE_RESTART_SECS", 0.0)
    ctx = types.SimpleNamespace(shutdown=threading.Event())
    return types.SimpleNamespace(
        execs=execs, logs=logs,
        tick=lambda: hmain._maybe_restart_for_stuck_probe(logs.append, lambda m: None, ctx),
    )


def test_stuck_probe_restarts_once_and_then_stays_put(restart):
    restart.tick()
    assert restart.execs == []  # nothing stuck
    mic.probe_device_level(FakePyAudio(), 0, HEADSET)
    restart.tick()
    assert len(restart.execs) == 1
    # The new process hangs on the same device again.
    for _ in range(5):
        restart.tick()
    assert len(restart.execs) == 1
    assert len([line for line in restart.logs if "not looping" in line]) == 1


def test_slow_probe_gets_time_to_return(restart, monkeypatch):
    monkeypatch.setattr(hmain, "_STUCK_PROBE_RESTART_SECS", 20.0)
    mic.probe_device_level(FakePyAudio(), 0, HEADSET)
    restart.tick()
    assert restart.execs == []


def test_stuck_probe_restarts_again_after_a_change(restart, monkeypatch):
    monkeypatch.setattr(restart_guard, "MIN_INTERVAL_SECS", 0.0)
    mic.probe_device_level(FakePyAudio(), 0, HEADSET)
    restart.tick()
    restart_guard.clear(HEADSET)
    restart.tick()
    assert len(restart.execs) == 2


def test_stuck_probe_check_runs_only_while_idle():
    """Source guard: the call sits in the not-recording, not-busy block."""
    import inspect
    src = inspect.getsource(hmain._run_loop)
    before, _after = src.split("_maybe_restart_for_stuck_probe(")
    assert before.rstrip().endswith("_maybe_restart_for_stuck_stt(log, hud_send, ctx)  # DEF-275")
    assert "if not _is_rec and not _is_busy:" in before[-400:]


# --- DEF-297: the main loop is never blocked for long --------------------------

@pytest.mark.parametrize("block_in", ["open", "read", "close"])
def test_hanging_probe_returns_within_its_limit(pa_world, monkeypatch, block_in):
    monkeypatch.setattr(FakePyAudio, "block_in", block_in)
    dm = _dm()
    start = time.monotonic()
    dm._do_mic_switch(HEADSET, [HEADSET, BUILTIN], 16000, 1280)
    assert time.monotonic() - start < 3.0
    assert mic.is_probe_stuck(HEADSET)


def test_hang_outside_the_level_probe_is_bounded_too(pa_world, monkeypatch):
    """PyAudio() itself, enumeration or the built-in mic's open may hang."""
    dm = _dm()
    monkeypatch.setattr(dm, "_PROBE_PHASE_DEADLINE", 0.2, raising=False)
    monkeypatch.setattr(dmod, "find_best_mic", lambda *a, **k: pa_world.release.wait())
    start = time.monotonic()
    assert dm._do_mic_switch(HEADSET, [HEADSET, BUILTIN], 16000, 1280) is False
    assert time.monotonic() - start < 3.0
    assert mic.is_probe_stuck(HEADSET)
    assert not dm.stream.closed
    assert any("DEF-297" in line for line in dm.logs)


def test_run_bounded_passes_result_and_error():
    assert mic.run_bounded(lambda: 7, "x", 1.0) == (True, 7)
    with pytest.raises(OSError):
        mic.run_bounded(lambda: (_ for _ in ()).throw(OSError("boom")), "x", 1.0)


def test_failing_opens_back_off_but_silence_stays_at_a_minute(pa_world):
    """Wanted in #82: repeated failures get rarer. A headset that is only
    switched off must still be noticed within a minute."""
    key = HEADSET.lower()
    mic._device_failure_counts[key] = 20
    assert mic._get_adaptive_cooldown(key) == 60
    mic._probe_error_devices.add(key)
    assert mic._get_adaptive_cooldown(key) == 600
    waits = []
    for n in range(1, 12):
        mic._device_failure_counts[key] = n
        waits.append(mic._get_adaptive_cooldown(key))
    assert waits == sorted(waits)
    mic.clear_device_cooldown(HEADSET)
    assert key not in mic._probe_error_devices


def test_wedge_dump_names_the_blocking_line(tmp_path, monkeypatch):
    import subprocess
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))
    folder = tmp_path / "dumps"
    monkeypatch.setattr(hmain, "DIAGNOSTICS_DIR", str(folder))
    monkeypatch.setattr(hmain, "_WEDGE_DUMPS_KEPT", 1)
    folder.mkdir()
    for i in range(4):
        (folder / f"wedge-20200101-00000{i}-python.txt").write_text("old")
    logs = []
    hmain._capture_wedge_stacks(logs.append)
    newest = sorted(folder.glob("wedge-*-python.txt"))[-1]
    assert "test_wedge_dump_names_the_blocking_line" in newest.read_text()
    assert calls[0][0][0] == "/usr/bin/sample"
    assert calls[0][1]["timeout"] <= 60
    assert len(list(folder.glob("wedge-*.txt"))) == 2


def test_wedge_dump_never_prevents_the_restart(monkeypatch):
    monkeypatch.setattr(hmain, "DIAGNOSTICS_DIR", "/dev/null/nope")
    logs = []
    hmain._capture_wedge_stacks(logs.append)
    assert any("incomplete" in line for line in logs)


# --- DEF-296: thread names in crash reports -------------------------------------

def test_threads_carry_their_name_natively(monkeypatch):
    import ctypes
    monkeypatch.setattr(threading.Thread, "_bootstrap_inner", threading.Thread._bootstrap_inner)
    thread_names.install()
    thread_names.install()  # idempotent
    libc = ctypes.CDLL(None)
    libc.pthread_self.restype = ctypes.c_void_p
    libc.pthread_getname_np.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
    seen = []

    def read_name():
        buf = ctypes.create_string_buffer(64)
        libc.pthread_getname_np(libc.pthread_self(), buf, 64)
        seen.append(buf.value.decode())

    for name in ("probe-Test Headset", "x" * 100):
        t = threading.Thread(target=read_name, name=name)
        t.start()
        t.join()
    assert seen == ["probe-Test Headset", "x" * 63]
