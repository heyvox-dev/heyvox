"""DEF-282: a live USB mic whose probes keep failing in this process (zeros or
-9986 while System Settings shows audio) triggers the guarded self-restart, once
a fresh process confirmed that it gets audio (test_def295_silent_mic.py); a menu
pick of such a device restarts and re-pins instead of vanishing."""
import threading
import types

import pytest

pytest.importorskip("pyaudio")

from heyvox import device_manager as dmod
from heyvox import main as hmain
from heyvox.device_manager import DeviceManager

G435 = "G435 Wireless Gaming Headset"


def _dm(monkeypatch, *, usb=True, live=True, bt=False):
    dm = DeviceManager.__new__(DeviceManager)
    dm._hotplug_restart_request = None
    dm._hotplug_restart_allow_bt = False
    dm._hotplug_restart_reason = "hotplug"
    dm.config = None
    dm._probe_failures = {}
    dm._last_scan_error = ("", 0.0)
    dm.logs = []
    dm._log = dm.logs.append
    dm.checks = []

    class LiveCheck:
        """Stands in for the child process: the mic delivers audio there."""
        done, status, level, detail = True, "level", 300, ""

        def __init__(self, name, rate, chunk):
            self.name = name
            dm.checks.append(name)

        def start(self):
            return self

    monkeypatch.setattr(dmod, "FreshProcessCheck", LiveCheck)
    monkeypatch.setattr(dmod, "is_usb_transport", lambda name: usb)
    monkeypatch.setattr(
        dmod, "get_live_input_device_names", lambda: {G435.lower()} if live else set()
    )
    monkeypatch.setattr(
        "heyvox.audio.bt.get_bluetooth_input_device_names",
        lambda: {G435.lower()} if bt else set(),
    )
    return dm


def test_restart_requested_after_three_failed_probes(monkeypatch):
    dm = _dm(monkeypatch)
    dm._note_probe_failure(G435)
    dm._note_probe_failure(G435)
    dm._poll_fresh_check()
    assert dm.checks == []
    assert dm.pop_hotplug_restart_request() is None
    dm._note_probe_failure(G435)
    dm._poll_fresh_check()
    assert dm.pop_hotplug_restart_request() == G435
    assert dm.hotplug_restart_reason == "stale"
    assert dm.hotplug_restart_allow_bt is False


@pytest.mark.parametrize("kw", [{"usb": False}, {"live": False}, {"bt": True}])
def test_no_restart_for_non_usb_dead_or_bluetooth(monkeypatch, kw):
    dm = _dm(monkeypatch, **kw)
    for _ in range(5):
        dm._note_probe_failure(G435)
        dm._poll_fresh_check()
    assert dm.checks == []
    assert dm.pop_hotplug_restart_request() is None


def test_success_resets_the_streak(monkeypatch):
    dm = _dm(monkeypatch)
    dm._note_probe_failure(G435)
    dm._note_probe_failure(G435)
    dm._clear_probe_failures(G435)
    dm._note_probe_failure(G435)
    assert dm.pop_hotplug_restart_request() is None
    assert dm._probe_failure_count(G435) == 1


def test_menu_pick_of_failing_device_restarts_instead_of_pinning(monkeypatch):
    dm = _dm(monkeypatch)
    pins = []
    dm._do_manual_pin = lambda *a: pins.append(a)
    dm._note_probe_failure(G435)
    dm._manual_pin_or_restart(G435, 16000, 1280)
    assert pins == []
    assert dm.pop_hotplug_restart_request() == G435
    assert dm.hotplug_restart_reason == "stale-pin"


def test_menu_pick_without_failures_pins(monkeypatch):
    dm = _dm(monkeypatch)
    pins = []
    dm._do_manual_pin = lambda *a: pins.append(a)
    dm._manual_pin_or_restart(G435, 16000, 1280)
    assert len(pins) == 1
    assert dm.pop_hotplug_restart_request() is None


def test_menu_pin_that_raises_is_logged_and_restarts(monkeypatch):
    dm = _dm(monkeypatch)

    def boom(*a):
        raise OSError(-9986, "Internal PortAudio error")

    dm._do_manual_pin = boom
    dm._manual_pin_or_restart(G435, 16000, 1280)
    assert any("Manual pin of" in line and "-9986" in line for line in dm.logs)
    assert dm.pop_hotplug_restart_request() == G435
    assert dm.hotplug_restart_reason == "stale-pin"


def test_scan_errors_are_logged_once_per_minute(monkeypatch):
    dm = _dm(monkeypatch)
    dm.ctx = types.SimpleNamespace(is_recording=False, busy=False)
    dm.config = None
    dm._last_device_scan = 0.0
    dm._continue_bt_hfp_wait = lambda *a: False

    def boom():
        raise RuntimeError("enumeration broke")

    monkeypatch.setattr(dmod, "get_dead_input_device_names", boom)
    dm.scan()
    dm._last_device_scan = 0.0
    dm.scan()
    errors = [line for line in dm.logs if line.startswith("[scan] error")]
    assert len(errors) == 1
    assert "enumeration broke" in errors[0]


# --- main-side restart wording, re-pin and cooldown --------------------------

@pytest.fixture
def env(tmp_path, monkeypatch):
    marker = tmp_path / "marker"
    req = tmp_path / "req"
    monkeypatch.setattr(hmain, "HOTPLUG_RESTART_MARKER", str(marker))
    monkeypatch.setattr(hmain, "MIC_SWITCH_REQUEST_FILE", str(req))
    monkeypatch.setattr(hmain.time, "sleep", lambda *_: None)
    monkeypatch.setattr(hmain, "_release_singleton", lambda: None)
    execs = []
    monkeypatch.setattr(hmain.os, "execv", lambda *a: execs.append(a))
    monkeypatch.setattr("heyvox.audio.bt.get_bluetooth_input_device_names", lambda: set())
    return types.SimpleNamespace(marker=marker, req=req, execs=execs)


def _restart(reason, cooldown=1800.0):
    ctx = types.SimpleNamespace(shutdown=threading.Event())
    logs = []
    hmain._restart_for_hotplug_candidate(
        G435, logs.append, lambda m: None, ctx, cooldown, [], reason=reason
    )
    return logs


def test_stale_restart_does_not_repin(env):
    logs = _restart("stale")
    assert len(env.execs) == 1
    assert any("MIC_STALE" in line and "DEF-282" in line for line in logs)
    assert not env.req.exists()


def test_stale_pin_restart_repins(env):
    _restart("stale-pin", cooldown=300.0)
    assert len(env.execs) == 1
    assert env.req.read_text() == G435


def test_stale_restart_is_recorded_for_the_restarted_process(env):
    """DEF-295: the record is what stops the next one."""
    from heyvox.audio import restart_guard
    assert not restart_guard.blocked(G435)
    _restart("stale")
    assert restart_guard.blocked(G435)


def test_stale_restart_bound_by_marker_cooldown(env):
    _restart("stale")
    logs = _restart("stale")
    assert len(env.execs) == 1
    assert any("MIC_STALE" in line and "not looping" in line for line in logs)
