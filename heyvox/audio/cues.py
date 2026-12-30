"""
Audio cue playback for heyvox.

Plays .aiff sound files (listening, ok, paused, sending) via afplay.
Manages wake word suppression timing to prevent the mic from picking up
the cue sound and triggering a false wake word detection.
"""

import os
import subprocess
import threading
import time


def _log(msg: str) -> None:
    """Minimal log helper — avoids circular import with heyvox.main."""
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def _reap_async(proc: subprocess.Popen) -> None:
    """Reap a fire-and-forget child (afplay) without blocking the caller.

    DEF-220: this module used to set SIGCHLD=SIG_IGN process-wide to avoid
    zombie accumulation from these un-waited Popen calls. That handler is
    process-global -- it also silently broke every OTHER subprocess.run()/
    Popen.wait() call anywhere in the same process (e.g. tts.py's herald
    calls), whose blocking os.waitpid() can then hang indefinitely if the
    kernel auto-reaps the child before Python's own wait sees the exit
    status. When that happened on the CGEventTap callback thread (ptt.py),
    it wedged the tap permanently -- Escape/PTT looked "dead" with no error.
    A per-Popen daemon thread reaps just this child, so no global signal
    disposition is touched.
    """
    threading.Thread(target=proc.wait, daemon=True).start()


# Module-level suppression timestamp: wake word detection is skipped until this time.
_cue_suppress_until: float = 0.0
_suppress_lock = threading.Lock()

# Cache of decoded cue audio: (cue_file path, target_samplerate) -> (data,
# samplerate). Keyed by target rate too since the same cue gets resampled
# differently depending on which output device is currently default.
# Populated on first successful read per (file, rate) pair, reused thereafter
# to avoid disk I/O and afconvert spawns on the wake-word audible-feedback
# critical path. Plain dict is safe here: worst-case concurrent access is a
# redundant re-read of the same file under the GIL, never corruption.
_cue_cache: dict[tuple[str, int | None], tuple] = {}


def get_cues_dir(config_cues_dir: str = "") -> str:
    """Resolve the cues directory location.

    Args:
        config_cues_dir: Path from config (cues_dir field). If set and exists,
            use it directly. Otherwise, look for 'cues/' relative to the
            package installation root.

    Returns:
        Absolute path to the cues directory. May not exist if cues are missing.
    """
    if config_cues_dir and os.path.isdir(config_cues_dir):
        return config_cues_dir

    # Package dir is two levels up from this file (heyvox/audio/cues.py -> heyvox/audio/ -> heyvox/)
    package_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    resolved = os.path.join(package_dir, "cues")

    if not os.path.isdir(resolved):
        # Log warning — no crash, cues are optional
        print(f"WARNING: No cues directory found at {resolved}. Audio cues will be silent.", flush=True)

    return resolved


_last_refresh: float = 0.0
_refresh_lock = threading.Lock()
_REFRESH_MIN_GAP_SECS = 2.0


def _refresh_sounddevice_device_list(sounddevice) -> None:
    """Re-enumerate PortAudio's device list before resolving the cue output.

    DEF-257: sounddevice's device list is frozen at first use, so after device
    churn (Bluetooth profile switches, hotplug) the name->index match ran
    against a stale list and the cue went to the wrong device (measured: the
    daemon's cues played on MacBook Pro Speakers while the default output was
    the Jabra, a fresh process routed correctly). The CoreAudio output ID can't
    be the trigger: it did not change across the switch. The refresh costs
    ~7 ms; the minimum gap keeps back-to-back cues from tearing down a stream
    that is still playing.
    """
    global _last_refresh
    from heyvox.audio import keepalive
    if keepalive._ACTIVE is not None:
        return  # DEF-300: the re-init would close the keep-alive's open stream
    with _refresh_lock:
        now = time.monotonic()
        if now - _last_refresh < _REFRESH_MIN_GAP_SECS:
            return
        _last_refresh = now
        try:
            sounddevice._terminate()
            sounddevice._initialize()
        except Exception:
            pass


def _resolve_sounddevice_output_index():
    """Match the CoreAudio-verified default output device to its sounddevice
    index, by name + output capability.

    Without this, sounddevice.play() with no device= falls back to
    PortAudio's OWN default-device resolution (via sounddevice.default.device),
    which can diverge from the live CoreAudio default after device churn —
    see keepalive.py's _resolve_output_index() for the same gap on that path.
    Returns None (→ caller falls back to sounddevice's own default) if
    resolution fails for any reason.
    """
    try:
        from heyvox.audio.output import get_default_output_name
        import sounddevice
        _refresh_sounddevice_device_list(sounddevice)
        name = get_default_output_name()
        if not name:
            return None
        for i, info in enumerate(sounddevice.query_devices()):
            if info.get("name") == name and info.get("max_output_channels", 0) > 0:
                return i
    except Exception:
        pass
    return None


def _resolve_target_samplerate(device_index: int | None) -> int | None:
    """Return the resolved output device's native sample rate, or None if
    unresolved -- caller then skips resampling and plays at the cue file's
    own rate (the pre-DEF-207 behavior).
    """
    if device_index is None:
        return None
    try:
        import sounddevice
        rate = sounddevice.query_devices(device_index).get("default_samplerate")
        return int(rate) if rate else None
    except Exception:
        return None


def _resample_cue(cue_file: str, target_rate: int):
    """Resample a cue file to target_rate via afconvert (mono, 16-bit) -- the
    same approach keepalive.py already uses for USB output. Cue files are
    22050Hz; feeding that straight into a device with a different native
    rate (e.g. built-in speakers at 48000Hz) with no resampling makes
    PortAudio convert on the fly on a cold, ~0.5s one-shot stream, audibly
    (DEF-207).

    Returns (data, samplerate) like soundfile.read(), or None on any
    failure -- caller falls back to reading the file at its own native rate.
    """
    import subprocess
    import tempfile

    tmp = tempfile.mktemp(suffix=".wav")
    try:
        r = subprocess.run(
            ["afconvert", "-f", "WAVE", "-d", f"LEI16@{target_rate}",
             "-c", "1", cue_file, tmp],
            capture_output=True,
            timeout=2,
        )
        if r.returncode != 0 or not os.path.exists(tmp):
            return None
        import soundfile
        return soundfile.read(tmp)
    except Exception:
        return None
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _play_via_sounddevice(cue_file: str) -> bool:
    """Play a cue file via sounddevice using a pre-loaded, cached PCM buffer.

    Replaces the afplay subprocess spawn on the non-USB output path with a
    direct sounddevice.play() call, eliminating process-spawn latency on the
    wake-word audible-feedback critical path (WW_LATENCY).

    On cache miss, resamples the file to the resolved output device's native
    rate via afconvert (_resample_cue) and caches the result keyed by
    (cue_file, target_rate) -- falls back to the file's own rate if the
    device or its rate can't be resolved. On cache hit, skips the disk
    read/resample entirely. Any failure (missing/corrupt file,
    sounddevice/soundfile unavailable, device busy or removed mid-call) is
    swallowed and reported as False -- callers must fall back to the
    existing afplay path.

    Args:
        cue_file: Absolute path to the cue file (as constructed by audio_cue()).

    Returns:
        True if sounddevice.play() was successfully dispatched, False if any
        step failed and the caller should fall back to afplay.
    """
    try:
        device_index = _resolve_sounddevice_output_index()
        target_rate = _resolve_target_samplerate(device_index)
        cache_key = (cue_file, target_rate)

        if cache_key in _cue_cache:
            data, samplerate = _cue_cache[cache_key]
        else:
            result = _resample_cue(cue_file, target_rate) if target_rate else None
            if result is None:
                import soundfile
                result = soundfile.read(cue_file)
            data, samplerate = result
            _cue_cache[cache_key] = (data, samplerate)

        import sounddevice
        sounddevice.play(data, samplerate, device=device_index)
        return True
    except Exception as e:
        # DEF-251: this used to be a silent False — indistinguishable from
        # "cue file missing" or "muted" by the time anyone went looking.
        _log(f"[cue] sounddevice playback failed, falling back to afplay: {e}")
        return False


_SYSTEM_MUTE_WARN_EVERY = 60.0
_last_system_mute_warn = 0.0


def _warn_if_system_muted(name: str) -> None:
    """Log (at most once a minute) that a cue went out on a muted macOS output.

    audio_cue() deliberately skips the osascript-based system-mute check for
    latency, so with the Mac muted every cue logged "playing via afplay" and
    nothing was audible (T-004). The CoreAudio mute property is a ctypes call
    of microseconds, cheap enough to run after dispatch.
    """
    global _last_system_mute_warn
    now = time.time()
    if now - _last_system_mute_warn < _SYSTEM_MUTE_WARN_EVERY:
        return
    try:
        from heyvox.herald.coreaudio import is_system_muted
        if is_system_muted():
            _last_system_mute_warn = now
            _log(f"[cue] {name}: WARNING system output is muted, the cue is inaudible")
    except Exception:
        pass


def audio_cue(
    name: str,
    cues_dir: str | None = None,
    *,
    t1: float = 0.0,
    detect_ms: float = 0.0,
) -> None:
    """Play an audio cue by name and set wake word suppression window.

    Uses afplay (macOS built-in) to play the file asynchronously.
    Sets _cue_suppress_until to prevent the wake word detector from
    triggering on the cue audio bleeding back through the microphone.

    No-ops if output is muted (DEF-233) — mirrors the mute check Herald
    TTS already applies, so cue sounds don't play when speech doesn't.

    Args:
        name: Cue name without extension (e.g. "listening", "ok", "paused").
        cues_dir: Directory containing .aiff files. Defaults to package cues/.
        t1: perf_counter timestamp at trigger commit (from wake-word path). When
            non-zero, logs [WW_LATENCY] feedback/total lines at t2 dispatch point.
            Keyword-only so existing call sites are unaffected (default 0.0).
        detect_ms: Pre-computed (t1-t0)*1000 from the wake-word path. Passed in
            so the total latency line can be emitted here without needing t0.
            Keyword-only, default 0.0.
    """
    global _cue_suppress_until

    # DEF-251: every early-return below used to be silent — "muted", "file
    # missing", and "played fine" were indistinguishable from the outside.
    # Only the WW-triggered listening cue had any diagnostic (the t1>0
    # WW_LATENCY print further down), and even that only proved dispatch was
    # reached, not that sound actually came out. Every path now logs.
    from heyvox.audio.tts import is_muted
    if is_muted(check_system=False):
        _log(f"[cue] {name}: skipped (output muted)")
        return

    if cues_dir is None:
        cues_dir = get_cues_dir()

    cue_file = os.path.join(cues_dir, f"{name}.aiff")
    if not os.path.exists(cue_file):
        _log(f"[cue] {name}: skipped (file not found: {cue_file})")
        return

    # [WW_LATENCY] t2: dispatch timestamp, captured after file-existence check but
    # before the suppression window update and before any Popen/stream call. This
    # measures from trigger commit (t1) to the moment afplay/stream is invoked.
    if t1 > 0.0:
        t2 = time.perf_counter()
        feedback_ms = (t2 - t1) * 1000
        total_ms = detect_ms + feedback_ms
        _log(
            f"[WW_LATENCY] feedback={feedback_ms:.0f}ms total={total_ms:.0f}ms cue={name}"
        )

    # Estimate cue duration for suppression window (safe default for short files)
    duration = 1.0
    with _suppress_lock:
        _cue_suppress_until = time.time() + duration + 0.5

    # DEF-150: on a USB power-saving output (G535 over Lightspeed) a fresh
    # afplay process opens a cold stream and its short cue is swallowed. Route
    # the cue through the already-warm keep-alive stream instead. Returns False
    # on built-in/BT/virtual outputs (no keep-alive stream is held there) — then
    # fall back to afplay, which has no cold-start problem on those devices.
    try:
        from heyvox.audio.keepalive import play_cue_via_stream
        if play_cue_via_stream(name, cue_file):
            _log(f"[cue] {name}: played via keepalive stream")
            _warn_if_system_muted(name)
            return
    except Exception as e:
        _log(f"[cue] {name}: keepalive dispatch raised, falling back: {e}")

    # DEF-257: afplay is the default. In-daemon sounddevice playback ran its
    # callback under the daemon's GIL load and against a PortAudio device list
    # that goes stale; cues were cut off ("List", "Send") and once landed on the
    # wrong device. A separate afplay process follows the macOS default output.
    # HEYVOX_CUES_SOUNDDEVICE=1 restores the in-process path for A/B testing.
    if os.environ.get("HEYVOX_CUES_SOUNDDEVICE") == "1" and _play_via_sounddevice(cue_file):
        _log(f"[cue] {name}: played via sounddevice")
    else:
        _log(f"[cue] {name}: playing via afplay")
        proc = subprocess.Popen(
            ["afplay", cue_file],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        _reap_async(proc)
    _warn_if_system_muted(name)


def is_suppressed() -> bool:
    """Return True if wake word detection should be suppressed right now."""
    with _suppress_lock:
        return time.time() < _cue_suppress_until


def device_change_cue(device_name: str, device_type: str = "input") -> None:
    """Play a macOS system sound to notify the user of an audio device change.

    Uses the system Tink sound for a subtle notification.

    Args:
        device_name: Name of the new device (for logging).
        device_type: "input" (mic) or "output" (speaker).

    Requirement: AUDIO-11
    """
    global _cue_suppress_until

    # Use macOS system sounds — subtle ping for device changes
    sound = "/System/Library/Sounds/Tink.aiff"
    if not os.path.exists(sound):
        sound = "/System/Library/Sounds/Pop.aiff"
    if not os.path.exists(sound):
        return

    with _suppress_lock:
        _cue_suppress_until = time.time() + 1.0

    proc = subprocess.Popen(
        ["afplay", sound],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    _reap_async(proc)
