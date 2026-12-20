"""
Device management for heyvox.

Handles microphone initialization, hotplug scanning, zombie stream detection,
health checks, and manual mic switching.

Requirements: DECOMP-02
"""
import os
import sys
import time
import logging
from typing import TYPE_CHECKING

import numpy as np
import pyaudio

from heyvox.audio.mic import (
    MIN_AUDIO_LEVEL,
    find_best_mic,
    open_mic_stream,
    detect_headset,
    get_dead_input_device_names,
    get_live_input_device_names,
    add_device_cooldown,
    clear_device_cooldown,
    is_builtin_mic,
    is_device_cooled_down,
    is_probe_stuck,
    is_usb_transport,
    last_probe_level,
    probe_device_level,
    run_bounded,
    terminate_pa,
)
from heyvox.audio import restart_guard
from heyvox.audio.mic_check import FreshProcessCheck
from heyvox.audio.bt import BtHfpMixin, mute_output_during_bt_switch as _mute_during_bt_switch
from heyvox.audio.cues import device_change_cue
from heyvox.audio.profile import MicProfileManager, MicProfileEntry
from heyvox.constants import ACTIVE_MIC_FILE, MIC_SWITCH_REQUEST_FILE

if TYPE_CHECKING:
    from heyvox.app_context import AppContext
    from heyvox.config import HeyvoxConfig

log = logging.getLogger(__name__)


class DeviceManager(BtHfpMixin):
    """Manages microphone lifecycle for the heyvox main event loop.

    Encapsulates all device management that was previously inline in main.py:
    - Initialization (find best mic, open stream, detect headset)
    - Hotplug scanning (periodically check for better devices)
    - Zombie stream detection (variance-based AUDIO-12)
    - Time-based dead mic detection (AUDIO-13)
    - IOError recovery
    - Manual mic switch handling (HUD menu)
    - Output device change detection (AUDIO-11)
    - Cleanup on shutdown

    All device-private state lives here. Recording state (is_recording, busy)
    lives on AppContext and is read via self.ctx.

    Args:
        ctx: AppContext instance — used to read is_recording/busy and set
            zombie_mic_reinit/last_good_audio_time.
        config: HeyvoxConfig instance.
        log_fn: Callable[[str], None] — the main.py log() function that writes
            to the log file.  Used for user-visible messages that match the
            existing log format.  New debug-only messages use the module-level
            logging.getLogger() instead.
        hud_send: Callable[[dict], None] — sends a message to the HUD overlay.
    """

    # -------------------------------------------------------------------------
    # Constants
    # -------------------------------------------------------------------------

    _DEVICE_SCAN_INTERVAL = 3.0      # seconds — fast detection for USB/BT hotplug
    _HEALTH_CHECK_INTERVAL = 5.0     # seconds — dead-mic health check cadence
    _ZOMBIE_FAIL_THRESHOLD = 2       # force reinit after N consecutive bad recordings
    _DEAD_MIC_TIMEOUT = 30.0         # force reinit after 30s of silence (AUDIO-13)

    # -------------------------------------------------------------------------
    # Construction
    # -------------------------------------------------------------------------

    def __init__(
        self,
        ctx: "AppContext",
        config: "HeyvoxConfig",
        log_fn,
        hud_send,
        profile_manager: "MicProfileManager | None" = None,
    ) -> None:
        self.ctx = ctx
        self.config = config
        self._log = log_fn
        self._hud_send = hud_send
        self.profile_manager = profile_manager

        # Device state — private to DeviceManager
        self.pa: pyaudio.PyAudio | None = None
        self.stream = None
        self.dev_index: int | None = None
        self.dev_name: str = ""
        self.headset_mode: bool = False
        self.active_profile: MicProfileEntry | None = None

        # Hotplug / pin state
        self._mic_pinned: bool = False
        self._last_device_scan: float = time.time()
        self._last_output_device: str = ""
        # DEF-104: manual HUD-menu pick of a device PortAudio's cache can't
        # see. scan() sets this; the main loop pops it and runs the guarded
        # hotplug self-restart (only a process restart refreshes the cache).
        self._hotplug_restart_request: str | None = None
        self._hotplug_restart_allow_bt = False
        # "hotplug" (DEF-104 cache miss), "stale" (DEF-282: a live USB mic
        # keeps failing probes) or "stale-pin" (same, after a menu pick, so
        # the restarted process re-pins it). main.py picks cooldown + repin.
        self._hotplug_restart_reason = "hotplug"
        # DEF-282: consecutive failed upgrade probes per device (lowercase).
        self._probe_failures: dict[str, int] = {}
        # Rate-limited logging of exceptions swallowed by scan().
        self._last_scan_error: tuple[str, float] = ("", 0.0)

        # Health check state
        self._last_health_check: float = time.time()
        self._last_resort_until: float = 0.0  # Suppress health checks until this time

        # Cooldown tracking (per-DeviceManager, separate from module-level in mic.py)
        self._cooldown: dict[str, float] = {}

    # -------------------------------------------------------------------------
    # Init
    # -------------------------------------------------------------------------

    def init(self) -> None:
        """Initialize PyAudio, find best mic, open stream, detect headset.

        Calls sys.exit(1) if no microphone is available — matching the existing
        behavior in main.py.
        """
        mic_priority = self.config.mic_priority if self.config else None
        excluded_devices = self.config.excluded_devices if self.config else None
        sample_rate = self.config.audio.sample_rate if self.config else 16000
        chunk_size = self.config.audio.chunk_size if self.config else 1280

        self._log("Opening audio stream...")
        self.pa = pyaudio.PyAudio()
        self.dev_index = find_best_mic(
            self.pa,
            mic_priority=mic_priority,
            sample_rate=sample_rate,
            chunk_size=chunk_size,
            excluded_devices=excluded_devices,
        )
        if self.dev_index is None:
            self._log("FATAL: No microphone available, exiting")
            sys.exit(1)

        self.dev_name = self.pa.get_device_info_by_index(self.dev_index)['name']
        self._log(f"Using input: [{self.dev_index}] {self.dev_name}")
        self.stream = open_mic_stream(
            self.pa, self.dev_index,
            sample_rate=sample_rate,
            chunk_size=chunk_size,
        )
        self._write_active_mic(self.dev_name)
        self.headset_mode = detect_headset(self.pa, self.dev_index)
        if self.profile_manager:
            self.active_profile = self.profile_manager.get_profile(self.dev_name)
        self._log(
            f"Headset detected: {self.headset_mode} "
            f"(echo suppression {'inactive' if self.headset_mode else 'active'})"
        )
        self._maybe_surface_demotion(mic_priority)
        self._report_restart_outcome()

        # Initialise AUDIO-13 timer
        self.ctx.last_good_audio_time = time.time()

        # Capture initial output device for change detection (AUDIO-11)
        try:
            _default_out = self.pa.get_default_output_device_info()
            self._last_output_device = _default_out['name']
        except Exception:
            pass

    # -------------------------------------------------------------------------
    # Active-mic file
    # -------------------------------------------------------------------------

    def _write_active_mic(self, name: str) -> None:
        """Write current mic name to ACTIVE_MIC_FILE so HUD menu can display it."""
        try:
            with open(ACTIVE_MIC_FILE, "w") as f:
                f.write(name)
        except OSError:
            pass

    def _arm_post_switch_grace(self) -> None:
        """Reset the main-loop read-stall clock after a mic (re)selection.

        DEF-132. main.py's no-data stall guard evicts the active device after
        ~5 s of ``stream.get_read_available() < 1``. A reinit / IO-recovery
        switch runs a slow PA-terminate → 0.5 s sleep → find_best_mic → open
        sequence — and for Bluetooth an A2DP→HFP renegotiation — during which
        no read happens. Without resetting the clock here, the freshly-selected
        device inherits that dead-air debt and the guard evicts it before its
        first PCM packet, bouncing a just-chosen BT headset straight back to the
        built-in mic. Reset the clock and flag the switch so the guard grants a
        longer first-packet window (main.py clears the flag on the first read).

        Uses time.monotonic() to match main.py's ``_stall`` computation; the
        AUDIO-13 timers next to the call sites stay on time.time() by design.
        """
        self.ctx.last_read_time = time.monotonic()
        self.ctx.mic_just_switched = True

    # -------------------------------------------------------------------------
    # Demotion visibility (DEF-208, ported from the lost DEF-202 build)
    # -------------------------------------------------------------------------

    def _maybe_surface_demotion(self, mic_priority: list[str] | None) -> None:
        """Surface a menu-bar warning when selection landed on the built-in mic
        despite a configured non-built-in priority device.

        Every demotion path (find_best_mic fallback, _do_mic_switch,
        handle_io_error) previously only logged to file — unlike reinit()'s
        DEF-124 zombie banner there was no visible "your preferred mic is gone
        and you're on the worse built-in fallback" signal. Distinct source
        ("mic-demoted") so it never collides with the zombie banner; cleared
        symmetrically once a non-built-in device is active again.

        No-op if there is nothing to demote from (mic_priority empty/None or
        every entry is itself a built-in name).
        """
        if not mic_priority or all(is_builtin_mic(p) for p in mic_priority):
            return
        try:
            from heyvox.hud.surface import HUDSurface
            if is_builtin_mic(self.dev_name):
                from heyvox.constants import MIC_WARN_TTL_SECS
                HUDSurface.banner(
                    level="warn",
                    source="mic-demoted",
                    text="Demoted to built-in mic (preferred device unavailable/cooling down)",
                    ttl_secs=MIC_WARN_TTL_SECS,
                )
            else:
                HUDSurface.clear("mic-demoted")
        except Exception:
            pass

    # -------------------------------------------------------------------------
    # Manual hotplug restart request (DEF-104)
    # -------------------------------------------------------------------------

    def _request_hotplug_restart(
        self, device_name: str, allow_bluetooth: bool = False, reason: str = "hotplug",
    ) -> None:
        """Flag a device for the main loop's guarded self-restart.

        ``allow_bluetooth`` (DEF-256) lifts the DEF-147 Bluetooth exclusion for
        this one request: only set after an explicit user pin whose HFP wait
        already ran out while CoreAudio lists the device as a live input.
        ``reason`` is "hotplug" (DEF-104 cache miss), "stale" or "stale-pin"
        (DEF-282, see ``_stale_restart_eligible``).
        """
        self._hotplug_restart_request = device_name
        self._hotplug_restart_allow_bt = allow_bluetooth
        self._hotplug_restart_reason = reason

    @property
    def hotplug_restart_reason(self) -> str:
        """Why the request just popped was raised (see _request_hotplug_restart)."""
        return self._hotplug_restart_reason

    @property
    def hotplug_restart_allow_bt(self) -> bool:
        """Whether the request just popped may bypass the DEF-147 BT guard."""
        return self._hotplug_restart_allow_bt

    def pop_hotplug_restart_request(self) -> str | None:
        """Return and clear the pending manual cache-miss restart request."""
        req, self._hotplug_restart_request = self._hotplug_restart_request, None
        return req

    def _is_coreaudio_live_portaudio_miss(
        self, requested_name: str, pa_input_names: set[str],
    ) -> bool:
        """True when a requested mic is live in CoreAudio but invisible to
        PortAudio's cached enumeration — the DEF-104 state.

        Distinguishes a USB/Lightspeed PA-cache miss from a Bluetooth device
        in A2DP mode (also "no input yet", but that one is fixed by the HFP
        probe, not by a restart — DEF-147 forbids restarting for BT).
        """
        try:
            target = requested_name.lower()
            if any(target in n.lower() for n in pa_input_names):
                return False  # PortAudio does see it — not a cache miss
            live = get_live_input_device_names()
            if not any(target in n for n in live):
                return False  # not live in CoreAudio either — nothing to clear
            # DEF-147: exclude Bluetooth before considering a restart.
            from heyvox.audio.bt import get_bluetooth_input_device_names
            if any(target in n for n in get_bluetooth_input_device_names()):
                return False
            return True
        except Exception as e:
            self._log(f"[DEF-104] cache-miss check failed (treating as no): {e}")
            return False

    # -------------------------------------------------------------------------
    # Stale PortAudio state for one live USB mic (DEF-282)
    # -------------------------------------------------------------------------

    # Consecutive failed upgrade probes before a fresh process is asked whether
    # the device delivers audio there, and the interval at which it is asked
    # again. Probes run about once a minute (USB cooldown cap 60 s).
    _STALE_PROBE_RESTART_AFTER = 3

    # Upper bound for the whole probe phase of a switch (DEF-297). Each device
    # has its own 4 s limit inside; this one covers the calls around it.
    _PROBE_PHASE_DEADLINE = 20.0

    # DEF-295: the running check, and the last verdict logged per device.
    _fresh_check: "FreshProcessCheck | None" = None
    _fresh_verdict: tuple[str, str] = ("", "")

    def _stale_restart_eligible(self, name: str) -> bool:
        """True when a failing mic is a live, non-Bluetooth USB input.

        That combination is the DEF-282 state: CoreAudio (and System Settings)
        deliver audio, while this process's PortAudio reads zeros or fails the
        open with -9986 — even through a fresh PyAudio() — until the process
        restarts. The DEF-209 storm detector misses it because it needs two
        failing devices and the working built-in fallback clears its tally.
        Bluetooth stays excluded (DEF-147: restarts tear the SCO link apart).
        """
        try:
            if not name or not is_usb_transport(name):
                return False
            if name.lower() not in get_live_input_device_names():
                return False
            from heyvox.audio.bt import get_bluetooth_input_device_names
            if any(name.lower() in n for n in get_bluetooth_input_device_names()):
                return False
            return True
        except Exception as e:
            self._log(f"[DEF-282] stale-restart check failed (treating as no): {e}")
            return False

    def _probe_failure_count(self, name: str) -> int:
        """Consecutive failed probes recorded for ``name`` (substring match)."""
        key = name.lower()
        return max(
            (n for k, n in self._probe_failures.items() if key in k or k in key),
            default=0,
        )

    def _note_probe_failure(self, name: str) -> int:
        """Count a failed upgrade probe; every third one starts a check in a
        fresh process, which decides whether a restart can help (DEF-295)."""
        key = name.lower()
        count = self._probe_failures.get(key, 0) + 1
        self._probe_failures[key] = count
        if (count % self._STALE_PROBE_RESTART_AFTER == 0
                and self._fresh_check is None
                and not is_probe_stuck(name)
                and self._stale_restart_eligible(name)):
            audio = self.config.audio if self.config else None
            self._fresh_check = FreshProcessCheck(
                name,
                audio.sample_rate if audio else 16000,
                audio.chunk_size if audio else 1280,
            ).start()
        return count

    def _poll_fresh_check(self) -> None:
        """Act on a finished fresh-process check (called from scan()).

        Audio there but not here: this process's PortAudio state is stale
        (DEF-282), ask for the guarded restart. Nothing there either: the
        headset is off, muted or connected another way, and a restart cannot
        help. Check inconclusive: one restart, then none until something
        changes (see restart_guard).
        """
        check = self._fresh_check
        if check is None or not check.done:
            return
        self._fresh_check = None
        name = check.name
        if self._probe_failure_count(name) == 0:
            return  # came back while the check was running

        if check.status == "level" and check.level >= MIN_AUDIO_LEVEL:
            verdict = "stale"
            found = f"delivers audio in a fresh process (level={check.level})"
        elif check.status in ("level", "open-error"):
            verdict = "silent"
            found = (
                f"delivers no audio in a fresh process either "
                f"({check.detail or f'level={check.level}'})"
            )
        else:
            verdict = "unknown"
            found = f"could not be checked in a fresh process ({check.status} {check.detail})"

        if verdict == "silent":
            # The headset itself is quiet now. If it later delivers audio again
            # only outside this process, that is a new situation.
            if not is_probe_stuck(name):
                restart_guard.clear(name)
            action = "headset off or muted, not restarting; still probing"
        elif restart_guard.blocked(name):
            action = "already restarted for it, not again until something changes"
        else:
            action = "PortAudio state likely stale, requesting guarded restart"
            self._request_hotplug_restart(name, reason="stale")

        if self._fresh_verdict != (name, action):
            self._fresh_verdict = (name, action)
            self._log(
                f"[DEF-295] '{name}' failed {self._probe_failure_count(name)} probes "
                f"here and {found}: {action}"
            )

    def _clear_probe_failures(self, name: str) -> None:
        key = name.lower()
        for k in [k for k in self._probe_failures if key in k or k in key]:
            del self._probe_failures[k]
        self._fresh_verdict = ("", "")

    def _note_mic_selected(self) -> None:
        """Start over for the active mic once it has delivered audio."""
        if last_probe_level(self.dev_name) < MIN_AUDIO_LEVEL:
            return
        self._clear_probe_failures(self.dev_name)
        record = restart_guard.clear(self.dev_name)
        if record:
            self._log(
                f"MIC_RESTART: '{self.dev_name}' delivers audio again, "
                f"{time.time() - record['ts']:.0f}s after the restart for it "
                f"({record['reason']})"
            )

    def _report_restart_outcome(self) -> None:
        """Log at startup whether a restart for a microphone helped (DEF-295)."""
        self._note_mic_selected()
        for name, record in restart_guard.open_records().items():
            self._log(
                f"MIC_RESTART: the restart for '{name}' ({record['reason']}) did not "
                f"help, running on '{self.dev_name}'; no further automatic restart "
                f"for it until something changes"
            )

    def _forget_vanished_devices(self) -> None:
        """A failing device that was unplugged gets a clean slate.

        Read from CoreAudio, because PortAudio's device list is cached.
        """
        failing = set(self._probe_failures) | set(restart_guard.open_records())
        if not failing:
            return
        live = get_live_input_device_names()
        if not live:
            return  # CoreAudio unavailable: no evidence of a change
        for name in failing - live:
            self._log(f"'{name}' was disconnected: forgetting its failed probes")
            self._clear_probe_failures(name)
            restart_guard.clear(name)
            clear_device_cooldown(name, why="disconnected")

    # -------------------------------------------------------------------------
    # USB same-device retry (DEF-208)
    # -------------------------------------------------------------------------

    def _usb_same_device_retry(
        self, prev_name: str, sample_rate: int, chunk_size: int,
    ) -> bool:
        """Re-open the just-failed device when it sits on a stable USB transport.

        The cooldown/fallback machinery below was built for Bluetooth, where a
        failed device will likely fail again. On USB (e.g. a Lightspeed dongle)
        the opposite holds: failures are transient blips and the device usually
        works again on a fresh PA context — demoting it to the built-in mic for
        a full cooldown window is the wrong move. Caller must already hold a
        FRESH PyAudio instance in ``self.pa`` (created after terminate).

        Returns True when the same device was re-opened and produces real
        audio; the full device state is updated in that case. False otherwise
        (caller falls through to cooldown + full reselection).
        """
        try:
            if not prev_name or not is_usb_transport(prev_name):
                return False
            if prev_name.lower() not in get_live_input_device_names():
                self._log(f"[usb-retry] '{prev_name}' gone from live HAL — full reselection")
                return False
            # Locate by name in the fresh PA enumeration — the index may have
            # drifted across the terminate/recreate (DEF-104 class).
            idx = None
            for i in range(self.pa.get_device_count()):
                try:
                    d = self.pa.get_device_info_by_index(i)
                except Exception:
                    continue
                if d.get('name') == prev_name and d.get('maxInputChannels', 0) > 0:
                    idx = i
                    break
            if idx is None:
                self._log(f"[usb-retry] '{prev_name}' not in PA enumeration — full reselection")
                return False

            level = probe_device_level(self.pa, idx, prev_name, sample_rate, chunk_size)
            if level < MIN_AUDIO_LEVEL:
                self._log(
                    f"[usb-retry] '{prev_name}' still silent (level={level}) — full reselection"
                )
                return False

            # Same device is healthy again — adopt it. No cooldown, no
            # device-change cue (the device did not change).
            self.stream = open_mic_stream(
                self.pa, idx, sample_rate=sample_rate, chunk_size=chunk_size,
            )
            self.dev_index = idx
            self.dev_name = prev_name
            clear_device_cooldown(prev_name)
            self.headset_mode = detect_headset(self.pa, idx)
            if self.profile_manager:
                self.active_profile = self.profile_manager.get_profile(self.dev_name)
            self._write_active_mic(self.dev_name)
            self._hud_send({"type": "state", "text": f"Mic: {self.dev_name}"})
            self.ctx.last_good_audio_time = time.time()
            self.ctx.dead_mic_zero_chunks = 0
            self.ctx.dead_mic_low_chunks = 0
            self._arm_post_switch_grace()  # DEF-132
            self._maybe_surface_demotion(
                self.config.mic_priority if self.config else None
            )
            self._note_mic_selected()
            self._log(
                f"[usb-retry] same-device reopen recovered: [{idx}] {self.dev_name} "
                f"(level={level}, DEF-208)"
            )
            return True
        except Exception as e:
            self._log(f"[usb-retry] failed ({e}) — full reselection")
            return False

    # -------------------------------------------------------------------------
    # Reinit
    # -------------------------------------------------------------------------

    def reinit(self, require_audio: bool = False, expected: bool = False) -> bool:
        """Reinitialize the audio stack after a zombie stream is detected.

        Closes the existing stream and PyAudio instance, sleeps briefly, then
        opens a fresh instance.  Tries with require_audio=True first, falling
        back to any available device.

        IMPORTANT: The caller must ensure ``not ctx.is_recording and not ctx.busy``
        before calling this method.

        Args:
            require_audio: If True, prefer devices that actually produce audio.
            expected: DEF-124. True when the caller knows the reinit is the
                deliberate consequence of an in-progress user action (e.g. the
                BT HFP probe-fallback after the user clicked a new headset in
                the HUD menu). Suppresses the "Mic zombie: reinitializing"
                error toast and the mic-silent warn banner — those signals
                exist to surface *unexpected* dead-mic events to the user,
                and firing them during an expected cache flush misleads the
                user into thinking their current built-in mic just died.

        Returns:
            True if recovery succeeded, False if no mic could be found.
        """
        mic_priority = self.config.mic_priority if self.config else None
        excluded_devices = self.config.excluded_devices if self.config else None
        sample_rate = self.config.audio.sample_rate if self.config else 16000
        chunk_size = self.config.audio.chunk_size if self.config else 1280

        self._log("Zombie stream reinit: forcing mic recovery after consecutive empty recordings")
        try:
            print("[mic] Zombie stream detected, forcing reinit...", file=sys.stderr, flush=True)
        except (BrokenPipeError, OSError):
            pass
        if not expected:
            self._hud_send({"type": "error", "text": "Mic zombie: reinitializing"})
        self._mic_pinned = False

        # Remember the failing device so we can detect "same device re-selected"
        # after reinit — find_best_mic clears built-in-mic cooldowns, so the
        # existing last-resort grace period would miss that loop. See DEF-037.
        _prev_dev_name = self.dev_name

        try:
            self.stream.stop_stream()
            self.stream.close()
        except Exception:
            pass
        terminate_pa(self.pa)
        time.sleep(0.5)

        self.pa = pyaudio.PyAudio()

        # DEF-104 / P-hotplug-cache: PyAudio's HAL device cache is process-
        # wide, so a freshly-recreated PyAudio() can still see a stale list
        # after a USB hotplug. PortAudioHandle.revalidate() checks whether
        # the previously-known device is still reachable under the *current*
        # PA enumeration (possibly at a shifted index). Pure diagnostic for
        # now — find_best_mic below still chooses the new mic — but the
        # log line surfaces silent HAL cache staleness for forensics.
        try:
            from heyvox.audio.device_handle import PortAudioHandle
            if _prev_dev_name:
                _diag_handle = PortAudioHandle(
                    pa=self.pa, idx=self.dev_index, expected_name=_prev_dev_name,
                )
                if _diag_handle.revalidate():
                    if _diag_handle.idx != self.dev_index:
                        self._log(
                            f"[reinit] PA index drift for {_prev_dev_name!r}: "
                            f"{self.dev_index} → {_diag_handle.idx}"
                        )
                else:
                    self._log(
                        f"[reinit] PA cache: {_prev_dev_name!r} not present "
                        f"after reinit (HAL cache stale, hotplug, or device gone)"
                    )
        except Exception as e:
            self._log(f"[reinit] PortAudioHandle diag failed: {e}")

        # DEF-208: on a stable USB transport, prefer re-opening the SAME device
        # over cooldown + demotion to the built-in mic. A USB blip (Lightspeed
        # power-save, brief re-enumeration) usually heals with a fresh PA
        # context + reopen; only when the device stays silent do we fall
        # through to the BT-era cooldown/reselection path below.
        if self._usb_same_device_retry(_prev_dev_name, sample_rate, chunk_size):
            return True

        # Cooldown the zombie device so find_best_mic and hotplug scan skip it
        add_device_cooldown(_prev_dev_name)

        # Surface the silent mic to the menu bar. Reinit can't beat a hardware
        # mute (G435 mute button, Jabra hardware gate, etc.) — only the user
        # can. Patterns P-new + P-detector-without-action: silent state changes
        # need a visible signal. Banner auto-expires after MIC_WARN_TTL_SECS.
        #
        # DEF-124: skip the banner when this reinit is an *expected* HFP-probe
        # cache flush (user just clicked a new headset). Also, tailor the hint
        # to the mic type — "check mute" makes sense for headsets with a mute
        # button (G435, Jabra) but is misleading for built-in mics where no
        # such button exists. For built-ins, point the user at the likely
        # actual causes: macOS Microphone permission, another app holding the
        # device exclusively, or a USB/HAL glitch (DEF-104).
        if not expected:
            try:
                from heyvox.hud.surface import HUDSurface
                from heyvox.constants import MIC_WARN_TTL_SECS
                from heyvox.audio.mic import is_builtin_mic
                if is_builtin_mic(_prev_dev_name):
                    _hint_text = (
                        f"Mic silent — check Microphone permission or "
                        f"another app holding the device "
                        f"({_prev_dev_name[:30]})"
                    )
                else:
                    _hint_text = f"Mic silent — check mute ({_prev_dev_name[:30]})"
                HUDSurface.banner(
                    level="warn",
                    source="mic-zombie",
                    text=_hint_text,
                    ttl_secs=MIC_WARN_TTL_SECS,
                )
            except Exception:
                pass

        dev_index = find_best_mic(
            self.pa,
            mic_priority=mic_priority,
            sample_rate=sample_rate,
            chunk_size=chunk_size,
            require_audio=True,
            excluded_devices=excluded_devices,
        )
        _was_last_resort = False
        if dev_index is None:
            dev_index = find_best_mic(
                self.pa,
                mic_priority=mic_priority,
                sample_rate=sample_rate,
                chunk_size=chunk_size,
                excluded_devices=excluded_devices,
            )
            _was_last_resort = dev_index is not None  # Got it from non-require_audio fallback
        if dev_index is None:
            self._log("No mic found after zombie reinit, retrying in 2s...")
            time.sleep(2)
            return False

        self.dev_index = dev_index
        self.dev_name = self.pa.get_device_info_by_index(dev_index)['name']

        # If this is a last-resort pick (all others in cooldown), suppress
        # health check recovery for 60s to prevent flap loops.
        if _was_last_resort and is_device_cooled_down(self.dev_name):
            grace = 60
            self._last_resort_until = time.time() + grace
            self._log(
                f"Zombie reinit: last-resort device [{dev_index}] {self.dev_name} "
                f"(in cooldown), suppressing recovery for {grace}s"
            )
            try:
                print(f"[mic] Last-resort fallback: {self.dev_name}, grace {grace}s", file=sys.stderr, flush=True)
            except (BrokenPipeError, OSError):
                pass
        elif _prev_dev_name and self.dev_name.lower() == _prev_dev_name.lower():
            # Same device we just flagged as zombie got re-selected — usually
            # happens when find_best_mic special-cases a built-in mic and
            # clears its cooldown. Reinit won't help if the mic is genuinely
            # silent (input level 0, muted, broken), so back off to avoid a
            # 30-second reinit loop. See DEF-037.
            grace = 120
            self._last_resort_until = time.time() + grace
            self._log(
                f"Zombie reinit: same device [{dev_index}] {self.dev_name} "
                f"re-selected, suppressing recovery for {grace}s"
            )
            try:
                print(
                    f"[mic] Same mic after reinit ({self.dev_name}), grace {grace}s",
                    file=sys.stderr, flush=True,
                )
            except (BrokenPipeError, OSError):
                pass
        else:
            self._log(f"Zombie reinit recovered: [{dev_index}] {self.dev_name}")
            try:
                print(f"[mic] Zombie reinit recovered: [{dev_index}] {self.dev_name}", file=sys.stderr, flush=True)
            except (BrokenPipeError, OSError):
                pass
            # DEF-124: recovery succeeded onto a different device, so the
            # mic-silent warn banner (written upstream in this same reinit)
            # is now stale. Clear it explicitly instead of letting it linger
            # for the remainder of MIC_WARN_TTL_SECS — leaving "Mic silent"
            # in the menu bar after the mic actually became live again was
            # the second of the three DEF-124 UX defects.
            try:
                from heyvox.hud.surface import HUDSurface
                HUDSurface.clear("mic-zombie")
            except Exception:
                pass

        self.stream = open_mic_stream(
            self.pa, dev_index,
            sample_rate=sample_rate,
            chunk_size=chunk_size,
        )
        self.headset_mode = detect_headset(self.pa, dev_index)
        if self.profile_manager:
            self.active_profile = self.profile_manager.get_profile(self.dev_name)
        self._write_active_mic(self.dev_name)
        device_change_cue(self.dev_name, "input")
        self._hud_send({"type": "state", "text": f"Mic: {self.dev_name}"})
        self.ctx.last_good_audio_time = time.time()  # AUDIO-13: reset timeout
        self.ctx.dead_mic_zero_chunks = 0
        self.ctx.dead_mic_low_chunks = 0
        self._arm_post_switch_grace()  # DEF-132: reset main-loop no-data stall clock
        self._maybe_surface_demotion(mic_priority)
        self._note_mic_selected()
        return True

    # -------------------------------------------------------------------------
    # Health check (called each main loop iteration when idle)
    # -------------------------------------------------------------------------

    def health_check(self, audio: np.ndarray) -> None:
        """Track audio activity for the time-based dead-mic detector.

        Zombie detection itself lives in :meth:`check_dead_mic_timeout`
        (AUDIO-13), which reinits when no real audio has been seen for
        DEAD_MIC_TIMEOUT seconds.  This method just:

        - Cancels the last-resort grace period once real audio returns.
        - Clears the current device's hotplug cooldown so it stays eligible
          on the next scan.

        The previous CV/variance zombie detector (AUDIO-12) was removed —
        its coverage overlapped the time-based detector (AUDIO-13) and the
        recording-empty detector, but it relied on magic constants
        (``std < 0.05``, ``mean ∈ (0.45, 0.70)``) that were fragile across
        devices and could misfire on steady-noise environments.

        Args:
            audio: Raw audio chunk as int16 numpy array.
        """
        now = time.time()
        if now - self._last_health_check < self._HEALTH_CHECK_INTERVAL:
            return
        self._last_health_check = now

        level = int(np.abs(audio).max())

        if now < self._last_resort_until:
            # Last-resort grace period: stuck on the only available device
            # (others in cooldown).  Cancel the grace period if the device
            # wakes up; otherwise just wait it out.
            if level >= 10:
                self._last_resort_until = 0.0
            return

        # Producing real audio → keep this device eligible for hotplug scans.
        if level >= 10:
            clear_device_cooldown(self.dev_name)

    # -------------------------------------------------------------------------
    # Dead mic timeout (AUDIO-13)
    # -------------------------------------------------------------------------

    def check_dead_mic_timeout(self) -> None:
        """Set zombie_mic_reinit if no real audio has been seen for DEAD_MIC_TIMEOUT seconds.

        Called on every main loop iteration (including during recording).  Does
        nothing if ctx.last_good_audio_time is zero (not yet initialised) or if
        the reinit flag is already set.

        DEF-051: if the user has explicitly pinned a mic from the HUD menu
        (`_mic_pinned`), AUDIO-13 does not force a reinit. A user-pinned mic
        is a deliberate choice — kicking them off after 30 s of idle silence
        (normal when not speaking) was causing the wireless mic to fall back
        to built-in constantly.
        """
        if not self.ctx.last_good_audio_time:
            return
        if self.ctx.zombie_mic_reinit:
            return
        if time.time() < self._last_resort_until:
            return
        if self._mic_pinned:
            return  # DEF-051: pinned mics are not subject to AUDIO-13
        dead_secs = time.time() - self.ctx.last_good_audio_time
        if dead_secs > self._DEAD_MIC_TIMEOUT:
            zero_n = self.ctx.dead_mic_zero_chunks
            low_n = self.ctx.dead_mic_low_chunks
            total = zero_n + low_n
            diag = (
                f"stream diag: {zero_n}/{total} all-zero chunks, "
                f"{low_n}/{total} low (1-9)"
            ) if total else "stream diag: no chunks observed"
            self._log(
                f"WARNING: No good audio for {dead_secs:.0f}s, "
                f"forcing mic reinit (AUDIO-13) — {diag}"
            )
            try:
                print(
                    f"[mic] Dead mic timeout ({dead_secs:.0f}s silence), forcing reinit... {diag}",
                    file=sys.stderr, flush=True,
                )
            except BrokenPipeError:
                pass
            self.ctx.zombie_mic_reinit = True

    # -------------------------------------------------------------------------
    # IOError recovery
    # -------------------------------------------------------------------------

    def handle_io_error(self) -> bool:
        """Recover from a stream IOError (e.g. USB mic disconnected).

        Closes the broken stream, recreates PyAudio, and finds a new mic.
        Updates self.pa, self.stream, self.dev_index, self.dev_name.

        Returns:
            True if recovery succeeded, False if no mic could be found.
        """
        mic_priority = self.config.mic_priority if self.config else None
        excluded_devices = self.config.excluded_devices if self.config else None
        sample_rate = self.config.audio.sample_rate if self.config else 16000
        chunk_size = self.config.audio.chunk_size if self.config else 1280

        _dead_name = self.dev_name
        self._log(f"Mic appears disconnected ({_dead_name}), searching for new mic...")
        self._mic_pinned = False  # Pinned device gone — allow priority-based selection

        try:
            self.stream.stop_stream()
            self.stream.close()
        except Exception:
            pass
        terminate_pa(self.pa)
        time.sleep(0.5)

        self.pa = pyaudio.PyAudio()

        # DEF-208: a USB device that IOErrored (brief re-enumeration, dongle
        # power blip) is usually healthy again on a fresh PA context — try
        # re-opening it before cooldown + demotion.
        if self._usb_same_device_retry(_dead_name, sample_rate, chunk_size):
            return True

        # Cooldown the stalled/dead device so find_best_mic skips it
        add_device_cooldown(_dead_name)

        dev_index = find_best_mic(
            self.pa,
            mic_priority=mic_priority,
            sample_rate=sample_rate,
            chunk_size=chunk_size,
            require_audio=True,
            excluded_devices=excluded_devices,
        )
        if dev_index is None:
            self._log("No mic found, retrying in 2s...")
            time.sleep(2)
            return False

        self.dev_index = dev_index
        self.dev_name = self.pa.get_device_info_by_index(dev_index)['name']
        self._log(f"Switched to: [{dev_index}] {self.dev_name}")

        # If the only available device is in cooldown (last resort), suppress
        # health check recovery for 60s to prevent flap loops.
        if is_device_cooled_down(self.dev_name):
            grace = 60
            self._last_resort_until = time.time() + grace
            self._log(f"IO recovery: last-resort device (in cooldown), suppressing recovery for {grace}s")

        self.stream = open_mic_stream(
            self.pa, dev_index,
            sample_rate=sample_rate,
            chunk_size=chunk_size,
        )
        self._write_active_mic(self.dev_name)
        device_change_cue(self.dev_name, "input")
        self._hud_send({"type": "state", "text": f"Mic: {self.dev_name}"})
        self._arm_post_switch_grace()  # DEF-132: reset main-loop no-data stall clock
        self._maybe_surface_demotion(mic_priority)
        self._note_mic_selected()
        return True

    # -------------------------------------------------------------------------
    # Bluetooth HFP wait + mic switch
    # -------------------------------------------------------------------------

    def _try_switch_to_better_mic(
        self,
        target_name: str,
        current_input_names: set[str],
        mic_priority: list[str] | None,
        sample_rate: int,
        chunk_size: int,
        excluded_devices: list[str] | None = None,
    ) -> bool:
        """Try to switch to a higher-priority mic. Handles Bluetooth A2DP→HFP.

        For Bluetooth devices that only show an output device (A2DP mode), we
        briefly open a mic stream to trigger the profile switch, then return
        False. On subsequent scan() calls, _continue_bt_hfp_wait() re-checks
        whether the input device has appeared (non-blocking).

        Returns True if the switch succeeded, False otherwise.
        """
        has_input = any(
            target_name.lower() in n.lower()
            for n in current_input_names
        )

        if not has_input:
            from heyvox.audio.bt import is_bluetooth_device
            if is_bluetooth_device(target_name):
                # A2DP mode — trigger HFP switch and schedule non-blocking retries
                self._log(f"BT device '{target_name}' has no input yet (A2DP), triggering HFP switch...")
                self._bt_trigger_hfp_switch(target_name, sample_rate, chunk_size)
                self._bt_hfp_target = target_name
                self._bt_hfp_trigger_time = time.time()
                self._bt_hfp_attempts = 0
            else:
                self._log(f"Device '{target_name}' has no input — skipping (not Bluetooth)")
            return False

        # Input device exists — proceed with actual switch
        return self._do_mic_switch(target_name, mic_priority, sample_rate, chunk_size, excluded_devices)

    def _do_mic_switch(
        self,
        target_name: str,
        mic_priority: list[str] | None,
        sample_rate: int,
        chunk_size: int,
        excluded_devices: list[str] | None = None,
    ) -> bool:
        """Actually switch to a new mic via find_best_mic. Returns True on success."""
        old_headset_mode = self.headset_mode
        # Probe first with a fresh PyAudio instance — don't close the live stream
        # unless we're actually going to switch. This prevents a periodic click/toc
        # cycle when find_best_mic keeps returning the current device (e.g. because
        # the "better" candidate is deferred).
        def _probe_candidate() -> str | None:
            probe_pa = pyaudio.PyAudio()
            try:
                index = find_best_mic(
                    probe_pa,
                    mic_priority=mic_priority,
                    sample_rate=sample_rate,
                    chunk_size=chunk_size,
                    require_audio=True,
                    excluded_devices=excluded_devices,
                )
                return (
                    probe_pa.get_device_info_by_index(index)['name']
                    if index is not None else None
                )
            finally:
                terminate_pa(probe_pa)

        # DEF-297: PortAudio and CoreAudio calls in here have no timeout of
        # their own, so the main loop waits for them only up to a limit.
        finished, candidate_name = run_bounded(
            _probe_candidate, target_name, self._PROBE_PHASE_DEADLINE,
        )
        if not finished:
            add_device_cooldown(target_name)
            self._log(
                f"Probe: checking '{target_name}' did not return within "
                f"{self._PROBE_PHASE_DEADLINE:.0f}s, staying on '{self.dev_name}' (DEF-297)"
            )
            return False

        if candidate_name and candidate_name == self.dev_name:
            # Probe rejected target_name (silent mic) — register cooldown so
            # scan() skips it next round instead of retrying every 3s.
            # DEF-158: without this, a silent BT mic causes an infinite probe
            # loop that mutes the system output for ~2s every 3s.
            if target_name.lower() not in self.dev_name.lower():
                add_device_cooldown(target_name)
                self._log(
                    f"Probe: '{target_name}' silent or failed to open — cooldown "
                    f"registered, skipping upgrade"
                )
                self._note_probe_failure(target_name)
            # No actual change — don't close/reopen/cue, stay on current stream
            return False

        try:
            self.stream.stop_stream()
            self.stream.close()
        except Exception:
            pass
        terminate_pa(self.pa)
        self.pa = pyaudio.PyAudio()
        dev_index = find_best_mic(
            self.pa,
            mic_priority=mic_priority,
            sample_rate=sample_rate,
            chunk_size=chunk_size,
            require_audio=True,
            excluded_devices=excluded_devices,
        )
        if dev_index is not None:
            self.dev_index = dev_index
            self.dev_name = self.pa.get_device_info_by_index(dev_index)['name']
            self._log(f"Switched to: [{dev_index}] {self.dev_name}")
            self._note_mic_selected()
            with _mute_during_bt_switch(self.dev_name):
                self.stream = open_mic_stream(
                    self.pa, dev_index,
                    sample_rate=sample_rate,
                    chunk_size=chunk_size,
                )
            self.headset_mode = detect_headset(self.pa, dev_index)
            if self.profile_manager:
                self.active_profile = self.profile_manager.get_profile(self.dev_name)
            self._log(f"Headset mode: {self.headset_mode}")
            self._write_active_mic(self.dev_name)
            device_change_cue(self.dev_name, "input")
            self._hud_send({"type": "state", "text": f"Mic: {self.dev_name}"})
            self._maybe_surface_demotion(mic_priority)
            return True

        # find_best_mic failed — reopen current device, preserve headset_mode
        self._log(f"Mic switch failed — preserving headset_mode={old_headset_mode}")
        self.headset_mode = old_headset_mode
        try:
            self.stream = open_mic_stream(
                self.pa, self.dev_index,
                sample_rate=sample_rate,
                chunk_size=chunk_size,
            )
        except Exception as e:
            self._log(f"Failed to reopen current mic: {e}")
        return False

    def _manual_pin_or_restart(
        self, requested_name: str, sample_rate: int, chunk_size: int,
    ) -> None:
        """Menu pick of a device PortAudio enumerates (DEF-282 aware).

        If this process's probes of the device already failed and it is a live
        USB input, a pin would only reopen the same stale state, so ask for the
        guarded restart instead; the new process re-pins it. A pin that raises
        is logged (it used to vanish in scan()'s blanket except) and gets the
        same restart when eligible.
        """
        restart_guard.clear(requested_name)  # DEF-295: a pick is a fresh start
        if ((self._probe_failure_count(requested_name) > 0 or is_probe_stuck(requested_name))
                and self._stale_restart_eligible(requested_name)):
            self._log(
                f"[DEF-282] '{requested_name}' failed its last probes in this "
                f"process — requesting guarded restart instead of a pin"
            )
            self._request_hotplug_restart(requested_name, reason="stale-pin")
            return
        try:
            self._do_manual_pin(requested_name, sample_rate, chunk_size)
        except Exception as e:
            self._log(f"Manual pin of '{requested_name}' failed: {type(e).__name__}: {e}")
            if self._stale_restart_eligible(requested_name):
                self._request_hotplug_restart(requested_name, reason="stale-pin")

    def _do_manual_pin(
        self, requested_name: str, sample_rate: int, chunk_size: int,
    ) -> bool:
        """Open the user-requested mic by name and pin it.

        Used by the HUD-menu manual-switch flow (direct pick) and by
        _continue_bt_hfp_wait when the pending target is a user pin that had
        to wait for BT A2DP→HFP. Re-enumerates devices to get a fresh index
        (indices shift after profile switches).

        Returns True on success, False if the device still isn't available.
        """
        _pa = pyaudio.PyAudio()
        target_index = None
        try:
            for _di in range(_pa.get_device_count()):
                try:
                    _d = _pa.get_device_info_by_index(_di)
                    if (requested_name.lower() in _d['name'].lower()
                            and _d['maxInputChannels'] > 0):
                        target_index = _di
                        break
                except Exception:
                    pass
        finally:
            _pa.terminate()

        if target_index is None:
            self._log(f"Manual pin failed: '{requested_name}' still has no input")
            return False

        try:
            self.stream.stop_stream()
            self.stream.close()
        except Exception:
            pass
        terminate_pa(self.pa)
        self.pa = pyaudio.PyAudio()
        self.dev_index = target_index
        self.dev_name = self.pa.get_device_info_by_index(target_index)['name']
        self._log(f"Switched to: [{target_index}] {self.dev_name} (pinned)")
        self._clear_probe_failures(self.dev_name)
        with _mute_during_bt_switch(self.dev_name):
            self.stream = open_mic_stream(
                self.pa, target_index,
                sample_rate=sample_rate,
                chunk_size=chunk_size,
            )
        self.headset_mode = detect_headset(self.pa, target_index)
        if self.profile_manager:
            self.active_profile = self.profile_manager.get_profile(self.dev_name)
        self._mic_pinned = True  # Suppress auto-switch back to priority mic
        self._write_active_mic(self.dev_name)
        device_change_cue(self.dev_name, "input")
        self._hud_send({"type": "state", "text": f"Mic: {self.dev_name}"})
        # DEF-051: reset AUDIO-13 timer + diagnostic counters so a just-pinned
        # mic isn't immediately kicked out by a stale dead-mic countdown.
        self.ctx.last_good_audio_time = time.time()
        self.ctx.dead_mic_zero_chunks = 0
        self.ctx.dead_mic_low_chunks = 0
        return True

    # -------------------------------------------------------------------------
    # Hotplug scan
    # -------------------------------------------------------------------------

    def scan(self) -> None:
        """Check for device hotplug events (only when idle — not recording/busy).

        Runs at most once per _DEVICE_SCAN_INTERVAL seconds.  Checks:
        - Whether a higher-priority mic has become available.
        - Whether the user requested a manual mic switch via HUD menu.
        - Whether the default output device changed (AUDIO-11).
        """
        if self.ctx.is_recording or self.ctx.busy:
            return
        now = time.time()
        if now - self._last_device_scan < self._DEVICE_SCAN_INTERVAL:
            return
        self._last_device_scan = now

        mic_priority = self.config.mic_priority if self.config else None
        excluded_devices = self.config.excluded_devices if self.config else None
        sample_rate = self.config.audio.sample_rate if self.config else 16000
        chunk_size = self.config.audio.chunk_size if self.config else 1280

        self._poll_fresh_check()

        # Check pending BT HFP wait (non-blocking, returns early if nothing pending)
        if self._continue_bt_hfp_wait(mic_priority, sample_rate, chunk_size, excluded_devices):
            return  # Switch completed this cycle

        try:
            # PortAudio caches the device list — create a temporary instance
            # to discover newly connected devices (e.g. USB/Bluetooth hotplug).
            _dead_names = get_dead_input_device_names()
            self._forget_vanished_devices()
            _scan_pa = pyaudio.PyAudio()
            try:
                current_count = _scan_pa.get_device_count()
                current_names: set[str] = set()
                for _di in range(current_count):
                    try:
                        _info = _scan_pa.get_device_info_by_index(_di)
                        if (
                            _info['maxInputChannels'] > 0
                            and _info['name'].lower() not in _dead_names
                        ):
                            current_names.add(_info['name'])
                    except Exception:
                        pass
            finally:
                _scan_pa.terminate()

            # If mic is pinned but the pinned device disappeared, unpin
            if self._mic_pinned and not any(
                self.dev_name.lower() in n.lower() or n.lower() in self.dev_name.lower()
                for n in current_names
            ):
                self._log(
                    f"Pinned mic '{self.dev_name}' disappeared — unpinning, "
                    f"reverting to priority list"
                )
                self._mic_pinned = False

            # Check if a higher-priority device is available but not selected.
            better_available = False
            for prio_name in (mic_priority if not self._mic_pinned else []):
                matching = [
                    n for n in current_names
                    if prio_name.lower() in n.lower()
                    and not is_device_cooled_down(n)
                    and not is_probe_stuck(n)
                ]
                if matching:
                    if prio_name.lower() in self.dev_name.lower():
                        break  # Already using this priority level or higher
                    better_available = True
                    self._log(
                        f"Higher-priority mic detected: {matching[0]} "
                        f"(current: {self.dev_name})"
                    )
                    break

            if better_available:
                better_available = self._try_switch_to_better_mic(
                    matching[0], current_names, mic_priority, sample_rate, chunk_size,
                    excluded_devices,
                )

            # Check for manual mic switch request from HUD menu
            if os.path.exists(MIC_SWITCH_REQUEST_FILE):
                requested_name = ""
                try:
                    with open(MIC_SWITCH_REQUEST_FILE) as f:
                        requested_name = f.read().strip()
                    os.unlink(MIC_SWITCH_REQUEST_FILE)
                except Exception as e:
                    self._log(f"Mic switch request error: {e}")

                if requested_name:
                    self._log(f"Mic switch requested from menu: {requested_name}")
                    # If target currently has input channels, switch immediately.
                    # If it's a USB device that CoreAudio sees but PortAudio's
                    # cache doesn't (DEF-104), request the guarded self-restart —
                    # treating that state as "likely BT A2DP" runs pointless HFP
                    # probes and strands the user on the built-in mic until the
                    # periodic hotplug check happens to fire.
                    # Otherwise it's a BT device in A2DP mode — trigger the
                    # A2DP→HFP profile switch and schedule non-blocking retries
                    # (same flow the priority auto-switch uses).
                    has_input = any(
                        requested_name.lower() in n.lower()
                        for n in current_names
                    )
                    if has_input:
                        self._manual_pin_or_restart(requested_name, sample_rate, chunk_size)
                    elif self._is_coreaudio_live_portaudio_miss(
                        requested_name, current_names
                    ):
                        self._log(
                            f"[DEF-104] Requested mic '{requested_name}' is live in "
                            f"CoreAudio but missing from PortAudio's cache — "
                            f"requesting hotplug self-restart"
                        )
                        self._request_hotplug_restart(requested_name)
                    else:
                        self._log(
                            f"Requested mic '{requested_name}' has no input yet "
                            f"(likely BT A2DP), triggering HFP switch..."
                        )
                        self._bt_trigger_hfp_switch(requested_name, sample_rate, chunk_size)
                        self._bt_hfp_target = requested_name
                        self._bt_hfp_trigger_time = time.time()
                        self._bt_hfp_attempts = 0
                        self._bt_hfp_pin_mode = True

            # Check if the default output device changed (AUDIO-11)
            try:
                _cur_out = self.pa.get_default_output_device_info()
                _cur_out_name = _cur_out['name']
                if _cur_out_name != self._last_output_device and self._last_output_device:
                    self._log(
                        f"Output device changed: {self._last_output_device} → {_cur_out_name}"
                    )
                    device_change_cue(_cur_out_name, "output")
                    self._hud_send({"type": "state", "text": f"Speaker: {_cur_out_name}"})
                    # DEF-127: When the system default output switches to a BT
                    # headset that doesn't yet show as an input device (A2DP-only
                    # mode), auto-trigger the HFP probe — same mechanism the
                    # manual HUD-menu pin uses. Previously the user had to click
                    # the headset by hand even though the OS already knew which
                    # device they wanted. The trigger fires only when:
                    #   1. New output isn't already the active input
                    #   2. New output isn't a built-in device (speakers don't
                    #      have mics)
                    #   3. No PyAudio device with this name has input channels
                    #      yet (A2DP-only signal — BT profile hasn't switched)
                    #   4. No probe already running for some other target
                    try:
                        from heyvox.audio.mic import is_builtin_mic as _is_builtin
                        if (
                            _cur_out_name.lower() != (self.dev_name or "").lower()
                            and not _is_builtin(_cur_out_name)
                            and not self._bt_hfp_target
                        ):
                            _has_input = False
                            for _i in range(self.pa.get_device_count()):
                                _info = self.pa.get_device_info_by_index(_i)
                                if (
                                    _info['name'].lower() == _cur_out_name.lower()
                                    and _info['maxInputChannels'] > 0
                                ):
                                    _has_input = True
                                    break
                            if not _has_input:
                                self._log(
                                    f"[DEF-127] Output '{_cur_out_name}' has no "
                                    f"input enumeration yet (likely A2DP-only), "
                                    f"auto-triggering HFP probe — no manual "
                                    f"HUD-menu click needed"
                                )
                                self._bt_trigger_hfp_switch(
                                    _cur_out_name, sample_rate, chunk_size,
                                )
                                self._bt_hfp_target = _cur_out_name
                                self._bt_hfp_trigger_time = time.time()
                                self._bt_hfp_attempts = 0
                                self._bt_hfp_pin_mode = False
                    except Exception as _auto_hfp_err:
                        self._log(f"[DEF-127] Auto-HFP-probe error: {_auto_hfp_err}")
                self._last_output_device = _cur_out_name
            except Exception:
                pass

        except Exception as e:
            # Don't crash the main loop on scan errors — but say so (DEF-282:
            # a menu pick vanished here without any trace). Same message at
            # most once a minute; scan() runs every 3 s.
            msg = f"{type(e).__name__}: {e}"
            last_msg, last_ts = self._last_scan_error
            if msg != last_msg or time.time() - last_ts > 60:
                self._log(f"[scan] error (scan skipped this round): {msg}")
                self._last_scan_error = (msg, time.time())

    # -------------------------------------------------------------------------
    # Cleanup
    # -------------------------------------------------------------------------

    def cleanup(self) -> None:
        """Stop and close the audio stream, terminate PyAudio.

        Called on shutdown. Safe to call even if init() was never completed.
        """
        try:
            if self.stream is not None:
                self.stream.stop_stream()
                self.stream.close()
        except Exception:
            pass
        try:
            if self.pa is not None:
                terminate_pa(self.pa)
        except Exception:
            pass
        self.stream = None
        self.pa = None
