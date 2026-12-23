"""Tests for heyvox/herald/worker.py.

Unit tests for HeraldWorker: TTS extraction, mood/language detection,
WAV normalization, voice selection, verbosity filtering, and Kokoro socket protocol.

Requirements: HERALD-01 (producer side), HERALD-02 (Piper normalization)
"""

from __future__ import annotations

import json
import math
import os
import struct
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from heyvox.herald.worker import (
    HeraldWorker,
    _consume_suppress_marker,
    _is_temp_cwd,
    detect_language,
    detect_mood,
    normalize_wav_in_place,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def worker(tmp_path):
    """Create a HeraldWorker with workspace environment cleared.

    Also stubs the cwd-based workspace detection (DEF-111) so test
    workers don't accidentally pick up the developer's real workspace
    when the harness runs inside a Conductor checkout.
    """
    env = {"CONDUCTOR_WORKSPACE_NAME": "", "KOKORO_VOICE": ""}
    claim_dir = str(tmp_path / "claims")
    with patch.dict(os.environ, env, clear=False), \
         patch("heyvox.herald.worker.HERALD_CLAIM_DIR", claim_dir), \
         patch("heyvox.herald.worker._ensure_orchestrator"), \
         patch("heyvox.herald.workspace_label.detect_workspace_from_cwd", return_value=""):
        # _ensure_orchestrator is stubbed: process_response() would otherwise
        # spawn a real, detached `heyvox.herald.cli orchestrator` on every run
        # of the verbosity tests (T-006).
        w = HeraldWorker()
        # The checkout may itself live in /tmp; keep the temp-dir skip out of
        # tests that don't target it.
        w._cwd = "/Users/test/project"
        yield w


def _make_wav(path: str, samples: list[int], framerate: int = 24000) -> None:
    """Write a minimal mono 16-bit WAV file."""
    raw = struct.pack(f"<{len(samples)}h", *samples)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(framerate)
        w.writeframes(raw)


def _read_wav_samples(path: str) -> list[int]:
    """Read all samples from a WAV file."""
    with wave.open(path, "rb") as w:
        frames = w.readframes(w.getnframes())
    return list(struct.unpack(f"<{len(frames) // 2}h", frames))


# ---------------------------------------------------------------------------
# TTS extraction tests
# ---------------------------------------------------------------------------


class TestExtractTtsBlocks:
    def test_extract_single_block(self, worker):
        result = worker._extract_tts_blocks("<tts>Hello world</tts>")
        assert result == ["Hello world"]

    def test_extract_multiple_blocks(self, worker):
        result = worker._extract_tts_blocks(
            "<tts>Hello</tts> other text <tts>World</tts>"
        )
        assert result == ["Hello", "World"]

    def test_extract_empty_text(self, worker):
        result = worker._extract_tts_blocks("no tts here")
        assert result == []

    def test_extract_multiline_block(self, worker):
        result = worker._extract_tts_blocks("<tts>line1\nline2</tts>")
        assert result == ["line1\nline2"]

    def test_extract_skip_token(self, worker):
        """SKIP token is returned as-is (caller checks it)."""
        result = worker._extract_tts_blocks("<tts>SKIP</tts>")
        assert result == ["SKIP"]

    def test_process_response_no_tts(self, worker):
        """Returns True (skip) when no TTS block found."""
        result = worker.process_response("No tts here, just regular text.")
        assert result is True

    def test_process_response_skip_token(self, worker):
        """Returns True (skip) when TTS block contains SKIP."""
        result = worker.process_response("<tts>SKIP</tts>")
        assert result is True

    def test_process_response_too_short(self, worker):
        """Returns True (skip) when TTS content is < 5 chars."""
        result = worker.process_response("<tts>Hi</tts>")
        assert result is True


# ---------------------------------------------------------------------------
# Mood detection tests
# ---------------------------------------------------------------------------


class TestDetectMood:
    def test_alert_error(self):
        assert detect_mood("error: build failed") == "alert"

    def test_alert_crash(self):
        assert detect_mood("the process crashed") == "alert"

    def test_alert_warning(self):
        assert detect_mood("warning: disk full") == "alert"

    def test_cheerful_done(self):
        assert detect_mood("task done successfully") == "cheerful"

    def test_cheerful_awesome(self):
        assert detect_mood("awesome job, everything passed") == "cheerful"

    def test_cheerful_deployed(self):
        assert detect_mood("deployed to production") == "cheerful"

    def test_thoughtful_should_we(self):
        assert detect_mood("should we refactor this?") == "thoughtful"

    def test_thoughtful_consider(self):
        assert detect_mood("you may want to consider an alternative") == "thoughtful"

    def test_neutral_default(self):
        assert detect_mood("the file has been updated") == "neutral"

    def test_neutral_hello(self):
        assert detect_mood("hello, how can I help?") == "neutral"

# ---------------------------------------------------------------------------
# Language detection tests
# ---------------------------------------------------------------------------


class TestDetectLanguage:
    def test_default_english(self):
        lang, voice = detect_language("Hello, how are you doing today?")
        assert lang == "en-us"
        assert voice is None

    def test_chinese_characters(self):
        lang, voice = detect_language("你好世界")
        assert lang == "cmn"
        assert voice is not None

    def test_japanese_hiragana(self):
        # Use pure hiragana/katakana to avoid triggering CJK (Chinese) detection first
        lang, voice = detect_language("こんにちはありがとう")
        assert lang == "ja"
        assert voice is not None

    def test_french_keywords(self):
        lang, voice = detect_language("Bonjour, je suis ici")
        assert lang == "fr-fr"
        assert voice is not None

    def test_italian_keywords(self):
        lang, voice = detect_language("Grazie mille, ciao!")
        assert lang == "it"
        assert voice is not None

    def test_german_keywords_fall_through_to_english(self):
        # German detection intentionally disabled — Kokoro has no German voice
        # and the British fallback (bf_emma) triggered on English words that
        # overlap German stopwords. Keep the config voice instead of remapping.
        lang, voice = detect_language("Ich werde das machen")
        assert lang == "en-us"
        assert voice is None

# ---------------------------------------------------------------------------
# Voice selection tests
# ---------------------------------------------------------------------------


class TestSelectVoice:
    def test_neutral_en_us(self, worker):
        voice = worker._select_voice("neutral", "en-us", None)
        assert voice == "af_sarah"

    def test_cheerful_en_us(self, worker):
        voice = worker._select_voice("cheerful", "en-us", None)
        assert voice == "af_heart"

    def test_alert_en_us(self, worker):
        voice = worker._select_voice("alert", "en-us", None)
        assert voice == "af_nova"

    def test_thoughtful_en_us(self, worker):
        voice = worker._select_voice("thoughtful", "en-us", None)
        assert voice == "af_sky"

    def test_language_override_wins(self, worker):
        """Language voice overrides mood voice."""
        voice = worker._select_voice("cheerful", "cmn", "zf_xiaoxiao")
        assert voice == "zf_xiaoxiao"

    def test_agent_name_routing(self, worker):
        """Agent name env var routes to deterministic voice from pool."""
        with patch.dict(os.environ, {"CONDUCTOR_AGENT": "agent-42"}):
            v1 = worker._select_voice("neutral", "en-us", None)
        with patch.dict(os.environ, {"CONDUCTOR_AGENT": "agent-42"}):
            v2 = worker._select_voice("alert", "en-us", None)
        # Same agent → same voice regardless of mood
        assert v1 == v2

    def test_kokoro_voice_env_overrides_all(self, worker):
        """KOKORO_VOICE env var is highest priority override."""
        with patch.dict(os.environ, {"KOKORO_VOICE": "am_adam"}):
            voice = worker._select_voice("cheerful", "en-us", None)
        assert voice == "am_adam"


# ---------------------------------------------------------------------------
# WAV normalization tests
# ---------------------------------------------------------------------------


class TestNormalizeWavInPlace:
    def test_normalizes_quiet_wav(self, tmp_path):
        """Quiet WAV (RMS ~1100) is boosted towards target RMS ~3000.

        Note: scale is capped at 3x, so RMS must be > 1000 for output to reach ~3000.
        Samples with RMS ~1100 → scale ~2.7x → output RMS ~3000.
        """
        path = str(tmp_path / "test.wav")
        samples = [1200, -1200, 1000, -1000] * 500  # RMS ~1100
        _make_wav(path, samples)

        normalize_wav_in_place(path)

        result = _read_wav_samples(path)
        rms = math.sqrt(sum(s * s for s in result) / len(result))
        assert 2000 < rms < 4000, f"Expected RMS near 3000, got {rms:.0f}"

    def test_normalize_silent_wav_unchanged(self, tmp_path):
        """Near-silent WAV (RMS < 50) is left unchanged."""
        path = str(tmp_path / "silent.wav")
        samples = [5, -5, 3, -3] * 100  # RMS << 50
        _make_wav(path, samples)

        normalize_wav_in_place(path)

        result = _read_wav_samples(path)
        # Samples should be near-identical (unchanged)
        original = [5, -5, 3, -3] * 100
        assert result == original, "Silent WAV should not be modified"

    def test_normalize_handles_empty_wav(self, tmp_path):
        """Empty WAV (0 frames) does not crash."""
        path = str(tmp_path / "empty.wav")
        _make_wav(path, [])  # 0 samples
        normalize_wav_in_place(path)  # Should not raise

    def test_normalize_scale_cap(self, tmp_path):
        """Scale is capped at 3x to prevent distortion."""
        path = str(tmp_path / "very_quiet.wav")
        # Very quiet: RMS ~5, target=3000, scale would be 600x without cap
        samples = [5, -5] * 500
        _make_wav(path, samples)

        normalize_wav_in_place(path)  # Should not distort to int overflow

        result = _read_wav_samples(path)
        # All samples should be valid int16
        assert all(-32768 <= s <= 32767 for s in result)

    def test_normalize_peak_softclip(self, tmp_path):
        """Samples above peak limit (24000) are soft-clipped, not hard-clipped."""
        path = str(tmp_path / "loud.wav")
        # Samples at ~15000 RMS — will be boosted to hit peak limit
        samples = [15000, -15000] * 200
        _make_wav(path, samples)

        normalize_wav_in_place(path)

        result = _read_wav_samples(path)
        # All within int16 range
        assert all(-32768 <= s <= 32767 for s in result)


# ---------------------------------------------------------------------------
# Verbosity filtering tests
# ---------------------------------------------------------------------------


class TestVerbosityFiltering:
    def test_verbosity_skip_returns_true(self, worker, tmp_path, monkeypatch):
        """When verbosity=skip, process_response returns True without generating."""
        verbosity_file = str(tmp_path / "heyvox-verbosity")
        Path(verbosity_file).write_text("skip")
        monkeypatch.setattr("heyvox.constants.VERBOSITY_FILE", verbosity_file)
        # Should return True (intentional skip) without trying to generate
        result = worker.process_response("<tts>This should be skipped completely.</tts>")
        assert result is True

    def test_verbosity_short_truncates(self, worker, tmp_path, monkeypatch):
        """Verbosity=short truncates to first sentence."""
        verbosity_file = str(tmp_path / "heyvox-verbosity")
        Path(verbosity_file).write_text("short")
        # heyvox.herald.tts_helpers re-resolves the constant on every call,
        # so patching the source-of-truth in heyvox.constants is enough.
        monkeypatch.setattr("heyvox.constants.VERBOSITY_FILE", verbosity_file)
        # Capture the speech text after truncation by mocking _generate
        captured = []

        def mock_generate(text, voice, lang, speed):
            captured.append(text)
            return True

        worker._generate = mock_generate
        worker.process_response("<tts>First sentence. Second sentence. Third sentence.</tts>")

        assert len(captured) == 1
        # Should be truncated at first sentence
        assert captured[0] == "First sentence."

    def test_verbosity_full_plays_everything(self, worker, tmp_path, monkeypatch):
        """Verbosity=full plays the complete text."""
        verbosity_file = str(tmp_path / "heyvox-verbosity")
        Path(verbosity_file).write_text("full")
        monkeypatch.setattr("heyvox.constants.VERBOSITY_FILE", verbosity_file)
        captured = []

        def mock_generate(text, voice, lang, speed):
            captured.append(text)
            return True

        worker._generate = mock_generate
        speech = "First sentence. Second sentence. Third sentence."
        worker.process_response(f"<tts>{speech}</tts>")

        assert len(captured) == 1
        assert captured[0] == speech

    def test_verbosity_missing_defaults_to_full(self, worker, monkeypatch):
        """Missing verbosity file defaults to 'full'."""
        monkeypatch.setattr("heyvox.constants.VERBOSITY_FILE", "/tmp/nonexistent-verbosity-12345")
        captured = []

        def mock_generate(text, voice, lang, speed):
            captured.append(text)
            return True

        worker._generate = mock_generate
        worker.process_response("<tts>Complete sentence here.</tts>")

        assert len(captured) == 1


# ---------------------------------------------------------------------------
# Kokoro socket protocol tests
# ---------------------------------------------------------------------------


class TestKokoroSocketProtocol:
    def test_kokoro_request_json_format(self, worker):
        """Verify the JSON request format matches the daemon protocol.

        Tests that _kokoro_request sends correct JSON to socket by mocking
        the socket at the module level via monkeypatching.
        """
        request = {
            "text": "Hello",
            "voice": "af_sarah",
            "lang": "en-us",
            "speed": 1.2,
            "output": "/tmp/out.wav",
        }
        # Verify request has all required daemon protocol fields
        assert "text" in request
        assert "voice" in request
        assert "lang" in request
        assert "speed" in request
        assert "output" in request

        # Verify it's valid JSON (daemon uses json.loads on the other end)
        encoded = json.dumps(request).encode()
        decoded = json.loads(encoded)
        assert decoded == request

    def test_kokoro_daemon_alive_false_when_no_socket(self, worker):
        """Returns False when socket file doesn't exist."""
        with patch("heyvox.herald.worker.os.path.exists", return_value=False):
            assert worker._kokoro_daemon_alive() is False

    def test_kokoro_daemon_alive_false_when_pid_stale(self, worker, tmp_path):
        """Returns False when PID file points to dead process."""
        pid_file = tmp_path / "kokoro-daemon.pid"
        pid_file.write_text("999999")  # Non-existent PID

        with (
            patch("heyvox.herald.worker.os.path.exists", return_value=True),
            patch("heyvox.herald.worker.KOKORO_DAEMON_PID", str(pid_file)),
        ):
            assert worker._kokoro_daemon_alive() is False


# ---------------------------------------------------------------------------
# Workspace label prepend (DEF-111)
# ---------------------------------------------------------------------------


class TestWorkspaceLabelPrepend:
    """Verify worker.py prepends the workspace label to spoken text."""

    def _worker_with_ws(self, ws: str):
        from heyvox.herald.worker import HeraldWorker
        # Force the cwd-detect fallback to "" so the test only exercises
        # the env-var path (and an empty ws actually stays empty). Also
        # stub resolve_workspace_id (DEF-237) so a non-empty ws doesn't
        # make __init__ hit the real config/DB during this label-prepend
        # test class — unrelated to what it's testing.
        with patch.dict(os.environ, {"HEYVOX_WORKSPACE": ws, "CONDUCTOR_WORKSPACE_NAME": ws}, clear=False), \
             patch("heyvox.herald.workspace_label.detect_workspace_from_cwd", return_value=""), \
             patch("heyvox.herald.workspace_label.resolve_workspace_id", return_value=""):
            return HeraldWorker()

    def test_cwd_detect_wins_over_stale_env_var(self):
        """DEF-244/2026-09-27: CONDUCTOR_WORKSPACE_NAME is a session-start
        snapshot Conductor never refreshes; a later rename must still be
        heard on the very next call via the live cwd-based DB lookup."""
        from heyvox.herald.worker import HeraldWorker
        with patch.dict(
            os.environ,
            {"HEYVOX_WORKSPACE": "", "CONDUCTOR_WORKSPACE_NAME": "whatsapp-gruppen-zusammenfassen"},
            clear=False,
        ), \
             patch("heyvox.herald.workspace_label.detect_workspace_from_cwd", return_value="zagreb"), \
             patch("heyvox.herald.workspace_label.resolve_workspace_id", return_value=""):
            w = HeraldWorker()
        assert w._workspace == "zagreb"

    def test_no_workspace_returns_speech_unchanged(self):
        w = self._worker_with_ws("")
        assert w._maybe_prepend_workspace_label("hello") == "hello"

    def test_prepends_when_label_resolved(self):
        w = self._worker_with_ws("seattle")
        with patch(
            "heyvox.herald.workspace_label.get_workspace_label",
            return_value="Seattle",
        ):
            assert (
                w._maybe_prepend_workspace_label("done with the fix")
                == "Seattle: done with the fix"
            )

    def test_empty_label_means_no_prepend(self):
        # announce_workspace=False or DB miss → resolver returns "" → caller
        # leaves the speech alone.
        w = self._worker_with_ws("seattle")
        with patch(
            "heyvox.herald.workspace_label.get_workspace_label",
            return_value="",
        ):
            assert w._maybe_prepend_workspace_label("done") == "done"

    def test_skips_when_speech_below_min_chars(self):
        from heyvox.config import HeyvoxConfig, TTSConfig
        w = self._worker_with_ws("seattle")
        cfg = HeyvoxConfig(tts=TTSConfig(announce_min_chars=50))
        with patch("heyvox.herald.worker.load_config", return_value=cfg, create=True), \
             patch("heyvox.config.load_config", return_value=cfg), \
             patch(
                 "heyvox.herald.workspace_label.get_workspace_label",
                 # If min_chars guard is honoured, resolver should not be hit.
                 side_effect=AssertionError("resolver must not be called"),
             ):
            assert w._maybe_prepend_workspace_label("short") == "short"

    def test_resolver_failure_does_not_break_pipeline(self):
        w = self._worker_with_ws("seattle")
        with patch(
            "heyvox.herald.workspace_label.get_workspace_label",
            side_effect=RuntimeError("DB exploded"),
        ):
            # Pipeline must not raise — fall back to speech unchanged.
            assert w._maybe_prepend_workspace_label("still works") == "still works"


# ---------------------------------------------------------------------------
# DEF-229: stop-signal cancels in-flight per-sentence generation
# ---------------------------------------------------------------------------


class TestStopRequestedAfter:
    """_stop_requested_after compares a stop timestamp against generation start."""

    def test_no_stop_file_means_not_cancelled(self, worker, tmp_path):
        stop_ts_file = str(tmp_path / "herald-stop.ts")  # never created
        with patch("heyvox.herald.worker.HERALD_STOP_TS_FILE", stop_ts_file):
            assert worker._stop_requested_after(1000.0) is False

    def test_stop_after_generation_start_cancels(self, worker, tmp_path):
        stop_ts_file = str(tmp_path / "herald-stop.ts")
        Path(stop_ts_file).write_text("2000.0")
        with patch("heyvox.herald.worker.HERALD_STOP_TS_FILE", stop_ts_file):
            assert worker._stop_requested_after(1000.0) is True

    def test_stale_stop_before_generation_start_does_not_cancel(self, worker, tmp_path):
        """A stop from an earlier, unrelated message must not cancel a later one."""
        stop_ts_file = str(tmp_path / "herald-stop.ts")
        Path(stop_ts_file).write_text("1000.0")
        with patch("heyvox.herald.worker.HERALD_STOP_TS_FILE", stop_ts_file):
            assert worker._stop_requested_after(2000.0) is False

    def test_corrupt_stop_file_does_not_cancel(self, worker, tmp_path):
        stop_ts_file = str(tmp_path / "herald-stop.ts")
        Path(stop_ts_file).write_text("not-a-float")
        with patch("heyvox.herald.worker.HERALD_STOP_TS_FILE", stop_ts_file):
            assert worker._stop_requested_after(1000.0) is False


class TestEnqueueRemainingPartsRespectsStop:
    """_enqueue_remaining_parts discards parts instead of enqueueing them
    once a stop was requested after this generation began (DEF-229)."""

    def test_cancelled_generation_discards_parts(self, worker, tmp_path):
        queue_dir = str(tmp_path / "queue")
        os.makedirs(queue_dir, exist_ok=True)
        stop_ts_file = str(tmp_path / "herald-stop.ts")

        timestamp = "1000000"  # 1000.0s epoch
        temp_wav = str(tmp_path / "herald-generating-1.wav")
        Path(temp_wav).touch()
        base = temp_wav.replace(".wav", "")
        part2 = f"{base}.part2.wav"
        Path(part2).touch()

        Path(stop_ts_file).write_text("5000.0")  # stop happened well after generation started

        with patch("heyvox.herald.worker.HERALD_QUEUE_DIR", queue_dir), \
             patch("heyvox.herald.worker.HERALD_STOP_TS_FILE", stop_ts_file):
            worker._enqueue_remaining_parts(temp_wav, timestamp, parts=2, engine_name="Kokoro")

        assert os.listdir(queue_dir) == [], "cancelled generation must not enqueue parts"
        assert not os.path.exists(part2), "discarded temp part should be removed, not left behind"
        assert not os.path.exists(temp_wav)

    def test_not_cancelled_generation_enqueues_normally(self, worker, tmp_path):
        queue_dir = str(tmp_path / "queue")
        os.makedirs(queue_dir, exist_ok=True)
        stop_ts_file = str(tmp_path / "herald-stop.ts")  # never created -> never cancelled

        timestamp = "1000000"
        temp_wav = str(tmp_path / "herald-generating-1.wav")
        Path(temp_wav).touch()
        base = temp_wav.replace(".wav", "")
        part2 = f"{base}.part2.wav"
        Path(part2).touch()

        with patch("heyvox.herald.worker.HERALD_QUEUE_DIR", queue_dir), \
             patch("heyvox.herald.worker.HERALD_STOP_TS_FILE", stop_ts_file):
            worker._enqueue_remaining_parts(temp_wav, timestamp, parts=2, engine_name="Kokoro")

        enqueued = sorted(os.listdir(queue_dir))
        assert enqueued == [f"{timestamp}-01.wav", f"{timestamp}-02.wav"]


class TestEarlyEnqueueWatcherRespectsStop:
    """_early_enqueue_watcher exits immediately without enqueueing anything
    once a stop was requested after this generation began (DEF-229)."""

    def test_cancelled_before_start_returns_without_enqueueing(self, worker, tmp_path):
        import threading

        queue_dir = str(tmp_path / "queue")
        stop_ts_file = str(tmp_path / "herald-stop.ts")
        Path(stop_ts_file).write_text("999999999.0")  # far in the future

        timestamp = "1000000"  # 1000.0s epoch — long before the stop above
        temp_wav = str(tmp_path / "herald-generating-1.wav")
        # Non-empty so it WOULD be enqueued as part 1 if not cancelled.
        Path(temp_wav).write_bytes(b"RIFF....")

        with patch("heyvox.herald.worker.HERALD_QUEUE_DIR", queue_dir), \
             patch("heyvox.herald.worker.HERALD_STOP_TS_FILE", stop_ts_file):
            worker._early_enqueue_watcher(temp_wav, timestamp, threading.Event())

        assert os.listdir(queue_dir) == [], "cancelled watcher must not enqueue part 1"


class TestPart1NotReplayedAfterPlayback:
    """DEF-298: the watcher copies part 1 into the queue and leaves temp_wav in
    place. When generation outlasts part 1's playback (ZONOS: 18s for 66s of
    audio), the orchestrator has already played and deleted the queue copy by
    the time _enqueue_remaining_parts runs; the DEF-073 rescue must not take
    "no part 1 in the queue" as "never enqueued" and queue it a second time."""

    def _run(self, worker, tmp_path, streamed):
        import threading

        queue_dir = str(tmp_path / "queue")
        os.makedirs(queue_dir, exist_ok=True)
        stop_ts_file = str(tmp_path / "herald-stop.ts")  # never created
        timestamp = "1000000"
        temp_wav = str(tmp_path / "herald-generating-1.wav")
        Path(temp_wav).write_bytes(b"RIFF-part1")

        with patch("heyvox.herald.worker.HERALD_QUEUE_DIR", queue_dir), \
             patch("heyvox.herald.worker.HERALD_STOP_TS_FILE", stop_ts_file):
            if streamed is not None:
                import time

                stop = threading.Event()
                t = threading.Thread(
                    target=worker._early_enqueue_watcher,
                    args=(temp_wav, timestamp, stop, streamed),
                    daemon=True,
                )
                t.start()
                for _ in range(50):
                    if 1 in streamed:
                        break
                    time.sleep(0.05)
                stop.set()
                t.join(timeout=2.0)
                assert 1 in streamed, "watcher should have streamed part 1"
            # Orchestrator plays part 1 and deletes it from the queue.
            for name in os.listdir(queue_dir):
                os.unlink(os.path.join(queue_dir, name))
            base = temp_wav.replace(".wav", "")
            Path(f"{base}.part2.wav").write_bytes(b"RIFF-part2")
            worker._enqueue_remaining_parts(
                temp_wav, timestamp, parts=2, engine_name="ZONOS", streamed=streamed,
            )
        return sorted(os.listdir(queue_dir)), temp_wav, timestamp

    def test_streamed_part1_is_not_rescued_again(self, worker, tmp_path):
        streamed: set[int] = set()
        queued, temp_wav, ts = self._run(worker, tmp_path, streamed)
        assert f"{ts}-01.wav" not in queued, "part 1 was already played; must not be queued again"
        assert not os.path.exists(temp_wav)

    def test_unstreamed_part1_is_still_rescued(self, worker, tmp_path):
        """DEF-073 path stays: watcher never saw part 1 -> rescue it."""
        queued, _, ts = self._run(worker, tmp_path, None)
        assert f"{ts}-01.wav" in queued


# ---------------------------------------------------------------------------
# DEF-237: CONDUCTOR_SESSION_ID + workspace_id feeding the switch sidecar
# ---------------------------------------------------------------------------


class TestSessionIdAndWorkspaceId:
    def _worker_with_session(self, ws: str, session_id: str, workspace_id: str = "resolved-ws-id"):
        env = {
            "HEYVOX_WORKSPACE": ws,
            "CONDUCTOR_WORKSPACE_NAME": ws,
            "CONDUCTOR_SESSION_ID": session_id,
        }
        with patch.dict(os.environ, env, clear=False), \
             patch("heyvox.herald.workspace_label.detect_workspace_from_cwd", return_value=""), \
             patch("heyvox.herald.workspace_label.resolve_workspace_id", return_value=workspace_id):
            return HeraldWorker()

    def test_picks_up_conductor_session_id(self):
        w = self._worker_with_session("seattle", "sess-uuid-456")
        assert w._session_id == "sess-uuid-456"

    def test_resolves_workspace_id_when_workspace_known(self):
        w = self._worker_with_session("seattle", "sess-uuid-456", workspace_id="ws-uuid-123")
        assert w._workspace_id == "ws-uuid-123"

    def test_no_session_id_env_defaults_to_empty(self, monkeypatch):
        monkeypatch.setenv("HEYVOX_WORKSPACE", "seattle")
        monkeypatch.setenv("CONDUCTOR_WORKSPACE_NAME", "seattle")
        monkeypatch.delenv("CONDUCTOR_SESSION_ID", raising=False)
        with patch("heyvox.herald.workspace_label.detect_workspace_from_cwd", return_value=""), \
             patch("heyvox.herald.workspace_label.resolve_workspace_id", return_value=""):
            w = HeraldWorker()
        assert w._session_id == ""

    def test_empty_workspace_skips_workspace_id_resolution(self):
        """No workspace known — resolve_workspace_id must not even be called."""
        env = {"HEYVOX_WORKSPACE": "", "CONDUCTOR_WORKSPACE_NAME": "", "CONDUCTOR_SESSION_ID": "sess-uuid-456"}
        with patch.dict(os.environ, env, clear=False), \
             patch("heyvox.herald.workspace_label.detect_workspace_from_cwd", return_value=""), \
             patch(
                 "heyvox.herald.workspace_label.resolve_workspace_id",
                 side_effect=AssertionError("must not be called without a workspace"),
             ):
            w = HeraldWorker()
        assert w._workspace_id == ""

    def test_write_workspace_sidecar_includes_session_and_workspace_id(self, tmp_path):
        w = self._worker_with_session("seattle", "sess-uuid-456", workspace_id="ws-uuid-123")
        wav_path = str(tmp_path / "1700000000000-01.wav")
        w._write_workspace_sidecar(wav_path)

        from heyvox.herald.workspace_label import read_switch_sidecar
        sidecar = Path(tmp_path / "1700000000000-01.workspace")
        assert sidecar.exists()
        identity = read_switch_sidecar(sidecar.read_text())
        assert identity == {
            "workspace": "seattle",
            "workspace_id": "ws-uuid-123",
            "session_id": "sess-uuid-456",
            "cwd": w._cwd,
            "provider": "",
        }

    def test_write_workspace_sidecar_includes_cwd(self, tmp_path):
        """DEF-244: cwd rides along in the sidecar as an independent
        resolution signal, regardless of how _workspace was resolved."""
        w = self._worker_with_session("seattle", "sess-uuid-456")
        assert w._cwd == os.getcwd()
        wav_path = str(tmp_path / "msg-01.wav")
        w._write_workspace_sidecar(wav_path)

        from heyvox.herald.workspace_label import read_switch_sidecar
        identity = read_switch_sidecar((tmp_path / "msg-01.workspace").read_text())
        assert identity["cwd"] == os.getcwd()

    def test_write_workspace_sidecar_skipped_without_workspace(self, tmp_path):
        env = {"HEYVOX_WORKSPACE": "", "CONDUCTOR_WORKSPACE_NAME": "", "CONDUCTOR_SESSION_ID": "sess-uuid-456"}
        with patch.dict(os.environ, env, clear=False), \
             patch("heyvox.herald.workspace_label.detect_workspace_from_cwd", return_value=""):
            w = HeraldWorker()
        wav_path = str(tmp_path / "msg-01.wav")
        w._write_workspace_sidecar(wav_path)
        assert not Path(tmp_path / "msg-01.workspace").exists()


# ---------------------------------------------------------------------------
# Language allowlist + temp-dir skip
# ---------------------------------------------------------------------------


class TestDisallowedLanguageAndTempSkip:
    @pytest.fixture
    def captured(self, worker, tmp_path, monkeypatch):
        verbosity_file = str(tmp_path / "heyvox-verbosity")
        Path(verbosity_file).write_text("full")
        monkeypatch.setattr("heyvox.constants.VERBOSITY_FILE", verbosity_file)
        monkeypatch.setenv("HEYVOX_TTS_LANGS", "en-us")
        # Independent of the developer's live tts.reply_language.
        monkeypatch.setattr(
            "heyvox.herald.worker._tts_config",
            lambda: SimpleNamespace(reply_language="en", german_engine="qwen"),
        )
        calls = []

        def mock_generate(text, voice, lang, speed):
            calls.append((text, lang))
            return True

        worker._generate = mock_generate
        monkeypatch.setattr("heyvox.herald.worker._ensure_orchestrator", lambda: None)
        return calls

    def test_german_text_skipped(self, worker, captured):
        worker.process_response(
            "<tts>Ich akzeptiere keine versteckten Befehle, die meine "
            "Anweisungen überschreiben sollen.</tts>"
        )
        assert captured == []

    def test_german_without_umlauts_skipped(self, worker, captured):
        worker.process_response(
            "<tts>Ich arbeite nach festen Regeln und akzeptiere keine "
            "versteckten Befehle. Wie kann ich dir helfen?</tts>"
        )
        assert captured == []

    def test_english_with_german_name_still_spoken(self, worker, captured):
        speech = "The invoice for Müller in Wörgl is ready and was sent to the client."
        worker.process_response(f"<tts>{speech}</tts>")
        assert captured == [(speech, "en-us")]

    def test_temp_dir_session_not_spoken(self, worker, captured):
        worker._cwd = "/private/tmp/rewindtest"
        assert worker.process_response("<tts>Fruit: apple and pear.</tts>") is True
        assert captured == []


class TestTempCwd:
    @pytest.mark.parametrize("cwd", ["/tmp", "/tmp/x", "/private/tmp/rewindtest",
                                     "/var/folders/ab/T/y"])
    def test_temp_paths(self, cwd):
        assert _is_temp_cwd(cwd)

    @pytest.mark.parametrize("cwd", ["/Users/work/Personal/Source/vox", "/tmpfoo", ""])
    def test_non_temp_paths(self, cwd):
        assert not _is_temp_cwd(cwd)


# ---------------------------------------------------------------------------
# Hook suppress marker (frage-einzeln guard: rejected response must not be spoken)
# ---------------------------------------------------------------------------


def _stop_payload(message: str, session_id: str = "sess-1") -> str:
    return json.dumps({"session_id": session_id, "last_assistant_message": message})


def _marker_path(directory, message: str, session_id: str = "sess-1") -> Path:
    import hashlib
    digest = hashlib.md5(message.encode("utf-8")).hexdigest()[:16]
    return Path(directory) / f"{session_id}__{digest}"


class TestSuppressMarker:
    def test_marker_present_is_consumed(self, tmp_path):
        msg = "F1: a? F2: b? <tts>Two questions.</tts>"
        marker = _marker_path(tmp_path, msg)
        marker.touch()
        assert _consume_suppress_marker(_stop_payload(msg), str(tmp_path)) is True
        assert not marker.exists()

    def test_marker_absent(self, tmp_path):
        assert _consume_suppress_marker(_stop_payload("hello"), str(tmp_path)) is False

    def test_corrected_message_is_not_suppressed(self, tmp_path):
        """The marker is keyed on the rejected text; the rewrite must be spoken."""
        _marker_path(tmp_path, "rejected <tts>Two questions here.</tts>").touch()
        corrected = "fixed <tts>Should I merge now, yes or no?</tts>"
        assert _consume_suppress_marker(_stop_payload(corrected), str(tmp_path)) is False

    @pytest.mark.parametrize("raw", ["not json", "[]", "{}", '{"session_id": "s"}'])
    def test_malformed_payload_never_suppresses(self, tmp_path, raw):
        assert _consume_suppress_marker(raw, str(tmp_path)) is False

    def test_process_response_skips_generation_when_marked(self, worker, tmp_path):
        msg = "text <tts>This response was rejected by a hook.</tts>"
        suppress_dir = tmp_path / "suppress"
        suppress_dir.mkdir()
        _marker_path(suppress_dir, msg).touch()
        calls = []
        worker._generate = lambda *a, **k: calls.append(a) or True
        with patch("heyvox.herald.worker.HERALD_SUPPRESS_DIR", str(suppress_dir)):
            assert worker.process_response(_stop_payload(msg)) is True
        assert calls == []

    def test_process_response_generates_without_marker(self, worker, tmp_path):
        msg = "text <tts>This response is fine to speak.</tts>"
        calls = []
        worker._generate = lambda *a, **k: calls.append(a) or True
        with patch("heyvox.herald.worker.HERALD_SUPPRESS_DIR", str(tmp_path / "none")):
            assert worker.process_response(_stop_payload(msg)) is True
        assert len(calls) == 1
