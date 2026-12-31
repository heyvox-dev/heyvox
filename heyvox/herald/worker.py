"""Herald Worker — TTS extraction and WAV generation.

Handles the full pipeline from raw Claude response text to WAV files
enqueued in the herald queue directory:
  1. Extract <tts>...</tts> blocks from response text
  2. Apply verbosity filtering (skip/short/full)
  3. Detect mood → voice selection
  4. Detect language → voice override
  5. Multi-agent voice routing
  6. Send generation request to Kokoro daemon via AF_UNIX socket
  7. Early-enqueue part 1 as soon as it appears (multi-part streaming)
  8. Piper TTS fallback if Kokoro unavailable
  9. Write .workspace sidecar next to each WAV

Requirements: HERALD-01 (producer side), HERALD-02 (Piper normalization)
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

from heyvox.constants import (
    HERALD_DEBUG_LOG,
    HERALD_QUEUE_DIR,
    HERALD_ORCH_PID,
    HERALD_CLAIM_DIR,
    HERALD_SUPPRESS_DIR,
    KOKORO_DAEMON_PID,
    KOKORO_DAEMON_SOCK,
    QWEN_DAEMON_PID,
    QWEN_DAEMON_SOCK,
    ZONOS_DAEMON_SOCK,
    HERALD_GENERATING_WAV_PREFIX,
    HERALD_STOP_TS_FILE,
)

# Shared TTS helpers — single source of truth for mood detection + verbosity.
# Both heyvox.herald.worker (hook path) and heyvox.herald.daemon.watcher
# (polling path) consume from the same module. See DEFECT-LOG P-producer-parity.
from heyvox.herald import zonos
from heyvox.herald.daemon_env import daemon_env
from heyvox.setup.app import is_built, service_python
from heyvox.herald.tts_helpers import (
    MOOD_VOICES,
    detect_mood,
    get_verbosity as _shared_get_verbosity,
    strip_code_spans,
    strip_speech_markup,
)

# DEF-120 root cause: when this module runs as `python -m heyvox.herald.worker`
# (the hook entry point), Python sets __name__ == "__main__" and
# getLogger(__name__) returns a logger called "__main__" — disconnected from
# the heyvox.herald handler chain below. Every log.info / log.warning /
# log.debug from the worker then vanishes silently. Pin the logger name
# explicitly so both `import heyvox.herald.worker` and the `-m` entry point
# share the same handler. The user-facing symptom for years: zero worker
# trace in herald-debug.log; only orchestrator (ORCH:) lines visible.
log = logging.getLogger("heyvox.herald.worker")

# File-based log handler — matches herald_log() in config.sh
# DEF-064: force INFO level so voice-selection lines reach the log file.
# Without this, root logger defaults to WARNING, silencing forensic "Generating TTS" entries.
_file_handler = logging.FileHandler(HERALD_DEBUG_LOG, delay=True)
_file_handler.setFormatter(logging.Formatter("[%(asctime)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
_herald_logger = logging.getLogger("heyvox.herald")
_herald_logger.addHandler(_file_handler)
_herald_logger.setLevel(logging.INFO)

# ---------------------------------------------------------------------------
# Voice constants
# ---------------------------------------------------------------------------

# MOOD_VOICES lives in heyvox.herald.tts_helpers (imported at the top of this
# file) so worker.py and watcher.py share one source of truth. Re-exported
# here as a module attribute so existing callers (and tests) that did
# `from heyvox.herald.worker import MOOD_VOICES` keep working.

AGENT_VOICE_POOL = [
    "af_alloy", "af_bella", "af_jessica", "af_kore", "af_nicole",
    "af_river", "am_adam", "am_eric", "am_liam", "am_puck",
]

DEFAULT_VOICE = "af_sarah"
DEFAULT_LANG = "en-us"
DEFAULT_SPEED = 1.2

# Qwen3-TTS voice roster (used for non-Kokoro languages like German).
# Voice identity is cross-lingual — same character speaks all Qwen3 langs.
QWEN_MOOD_VOICES: dict[str, str] = {
    "neutral": "Serena",
    "cheerful": "Vivian",
    "alert": "Aura",
    "thoughtful": "Aria",
}

QWEN_DEFAULT_VOICE = "Serena"

# Languages routed to the Qwen3 daemon (lazy-loaded). Kokoro covers
# en-us, en-gb, es, fr-fr, it, pt, ja, cmn, hi — everything else goes
# here. Start with German since that's what we've validated; extend
# when we confirm quality for other langs.
QWEN_LANGS: frozenset[str] = frozenset({"de"})


# kikiri German Kokoro speakers (see heyvox.herald.kikiri). Speak at 1.0:
# DEFAULT_SPEED (1.2) is tuned for the English voices and rushes German.
KIKIRI_SPEAKERS: frozenset[str] = frozenset({"martin", "victoria"})
KIKIRI_DEFAULT_SPEAKER = "martin"
KIKIRI_DEFAULT_SPEED = 1.0


def _tts_config():
    try:
        from heyvox.config import load_config
        return load_config().tts
    except Exception as exc:
        log.debug("Could not load tts config: %s", exc)
        return None


def _german_engine() -> str:
    """'qwen' (default), 'kikiri' or 'zonos' — config tts.german_engine."""
    engine = getattr(_tts_config(), "german_engine", "qwen")
    return engine if engine in ("qwen", "kikiri", "zonos") else "qwen"


def _engine_for_lang(lang: str) -> str:
    """Return 'qwen', 'kikiri', 'zonos' or 'kokoro' for the given language code."""
    if lang in QWEN_LANGS:
        return _german_engine()
    return "kokoro"


def _allowed_languages() -> frozenset[str] | None:
    """Return the set of TTS languages the user has allowed, or None for 'auto'.

    Priority: HEYVOX_TTS_LANGS env var > config.tts.languages > "auto".
    Value shapes accepted: "auto", "en-us,de", ["en-us", "de"].
    Returning None means "no restriction" (detect + route freely).
    """
    raw: object | None = None
    env = os.environ.get("HEYVOX_TTS_LANGS", "").strip()
    if env:
        raw = env
    else:
        try:
            from heyvox.config import load_config
            cfg = load_config()
            raw = getattr(getattr(cfg, "tts", None), "languages", None)
        except Exception as exc:
            log.debug("Could not load tts.languages from config: %s", exc)
            raw = None

    if raw is None or raw == "" or raw == "auto":
        return None
    if isinstance(raw, str):
        items = [s.strip() for s in raw.split(",") if s.strip()]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = [str(s).strip() for s in raw if str(s).strip()]
    else:
        return None
    if not items or "auto" in items:
        return None
    # tts.reply_language: de asks agents to write German, so German must be
    # speakable without also editing the allowlist (one-line switch).
    if getattr(_tts_config(), "reply_language", "en") == "de":
        items.append("de")
    return frozenset(items)

# ---------------------------------------------------------------------------
# Standalone utility functions
# ---------------------------------------------------------------------------


def normalize_wav_in_place(path: str) -> None:
    """RMS-based WAV loudness normalization (in-place).

    Thin wrapper around heyvox.audio.normalize.normalize_wav_int16.
    Used by the Piper TTS fallback path (HERALD-02).
    """
    from heyvox.audio.normalize import normalize_wav_int16

    try:
        with wave.open(path, "rb") as w:
            params = w.getparams()
            raw_frames = w.readframes(params.nframes)

        normalized = normalize_wav_int16(raw_frames)
        if normalized is not raw_frames:
            with wave.open(path, "wb") as w:
                w.setparams(params)
                w.writeframes(normalized)
    except Exception as exc:
        log.warning("normalize_wav_in_place failed for %s: %s", path, exc)


# ---------------------------------------------------------------------------
# Module-level helper functions (exported for tests)
# ---------------------------------------------------------------------------


# detect_mood now lives in heyvox.herald.tts_helpers and is imported at the
# top of this file. The function is re-exported here as a module attribute
# so existing tests (`from heyvox.herald.worker import detect_mood`) keep
# working without changes.


def detect_language(text: str) -> tuple[str, str | None]:
    """Detect language and return (lang_code, voice_override_or_None).

    Kokoro supports English, French, Italian, Spanish, Portuguese,
    Japanese, Mandarin, Hindi. For those we return the matching voice.
    German is explicitly detected but routed to English — Kokoro has
    no German voice and the Piper Thorsten fallback sounds unnatural.
    All regexes use tight multi-word phrases or unambiguous single
    tokens only (DEF-064: earlier `c.est` / `sono` patterns flipped
    English text to accented voices).
    """
    # CJK detection — character-range based, zero false-positive risk.
    # Japanese check first: JP text mixes kana + kanji, and kanji alone
    # would misroute to Mandarin. Kana presence is the Japanese tell.
    if re.search(r"[\u3040-\u309f\u30a0-\u30ff]", text):
        return "ja", "jf_alpha"
    if re.search(r"[\u4e00-\u9fff]", text):
        return "cmn", "zf_xiaoxiao"

    # German — umlauts + anchored ich/wir phrases. Routes to Qwen3-TTS
    # daemon (lazy-loaded). Voice is picked by mood in _select_voice.
    if re.search(r"[äöüÄÖÜß]", text) or re.search(
        r"\b(ich bin|ich habe|wir haben|das ist|was ist|guten (morgen|tag|abend)|"
        r"danke sch[öo]n|bitte sch[öo]n|auf wiedersehen|entschuldigung)\b",
        text, re.IGNORECASE,
    ):
        return "de", None

    # French — anchored phrases only. No `c.est` wildcard (matched "chest"/"crest").
    if re.search(
        r"\b(je suis|nous sommes|nous avons|vous avez|c'est|il y a|"
        r"s'il vous pla[îi]t|merci beaucoup|bonjour monsieur)\b",
        text, re.IGNORECASE,
    ):
        return "fr-fr", "ff_siwis"

    # Italian — multi-word phrases; single `sono` is a real English word.
    if re.search(
        r"\b(buongiorno|buonasera|buonanotte|grazie mille|prego signore|"
        r"mi scusi|non capisco|parla italiano|come stai|arrivederci)\b",
        text, re.IGNORECASE,
    ):
        return "it", "if_sara"

    # Spanish — greetings and unambiguous phrases.
    if re.search(
        r"\b(hola|buenos d[íi]as|buenas (tardes|noches)|por favor|"
        r"muchas gracias|lo siento|c[óo]mo est[áa]s|hasta luego)\b",
        text, re.IGNORECASE,
    ):
        return "es", "ef_dora"

    # Portuguese — greetings; "obrigado/a" is the cleanest tell.
    if re.search(
        r"\b(ol[áa]|bom dia|boa (tarde|noite)|obrigad[oa]|"
        r"por favor|at[ée] logo|como vai)\b",
        text, re.IGNORECASE,
    ):
        return "pt", "pf_dora"

    return "en-us", None


_GERMAN_FUNCTION_WORDS = frozenset(
    "der die das und ist nicht ich du wir sie es ein eine einen mit für auf "
    "zu den dem des von im ist sind bin hat habe haben kein keine noch auch "
    "aber oder wenn dass nur schon jetzt hier wie".split()
)
_ENGLISH_FUNCTION_WORDS = frozenset(
    "the and is are not i you we they it a an with for on to of in that this "
    "was were be have has but or if only already now here how what".split()
)


def _is_predominantly_german(text: str) -> bool:
    """True if German function words outnumber English ones.

    detect_language() flags any umlaut as German, which also catches English
    text that merely mentions a German name. This tells the two apart.
    """
    words = re.findall(r"[a-zäöüß]+", text.lower())
    de = sum(w in _GERMAN_FUNCTION_WORDS for w in words)
    en = sum(w in _ENGLISH_FUNCTION_WORDS for w in words)
    return de > en


_TEMP_ROOTS = ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders")


def _is_temp_cwd(cwd: str) -> bool:
    """True if cwd lies in a system temp directory."""
    if not cwd:
        return False
    real = os.path.realpath(cwd)
    return any(real == root or real.startswith(root + "/") for root in _TEMP_ROOTS)


def _consume_suppress_marker(raw_text: str, suppress_dir: str | None = None) -> bool:
    """True if a sibling hook asked Herald not to speak this exact response.

    Stop hooks run in parallel. A hook that rejects the response with
    ``decision=block`` (Claude then writes a corrected one) cannot stop Herald
    from speaking the rejected text, so it drops a marker named
    ``<session_id>__<md5(last_assistant_message)[:16]>`` in HERALD_SUPPRESS_DIR.
    Keyed on the message text, so the corrected response is never suppressed.
    Best-effort: if the marker lands after generation started, the text is spoken.
    The marker is removed once honored.
    """
    try:
        payload = json.loads(raw_text)
        message = payload.get("last_assistant_message") or ""
        session_id = re.sub(r"[^A-Za-z0-9_.-]", "_", str(payload.get("session_id") or ""))
    except (ValueError, AttributeError):
        return False
    if not message or not session_id:
        return False
    digest = hashlib.md5(str(message).encode("utf-8")).hexdigest()[:16]
    marker = os.path.join(suppress_dir or HERALD_SUPPRESS_DIR, f"{session_id}__{digest}")
    try:
        os.unlink(marker)
    except FileNotFoundError:
        return False
    except OSError:
        return False
    return True


# ---------------------------------------------------------------------------
# Orchestrator auto-start
# ---------------------------------------------------------------------------

def _ensure_orchestrator() -> None:
    """Start the Herald orchestrator if it isn't already running.

    Called after each successful WAV generation so the queue is always drained.
    Uses flock to prevent multiple simultaneous spawns (TOCTOU-safe).
    """
    import fcntl

    lock_path = HERALD_ORCH_PID + ".lock"
    try:
        lock_fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT, 0o644)
    except OSError:
        return  # Can't open lock file — skip

    try:
        # Non-blocking exclusive lock — if another worker is already spawning, bail
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(lock_fd)
        return  # Another worker is handling the spawn

    try:
        # Re-check PID while holding the lock (no TOCTOU race now)
        if os.path.exists(HERALD_ORCH_PID):
            try:
                pid = int(open(HERALD_ORCH_PID).read().strip())
                os.kill(pid, 0)
                return  # Already running
            except (OSError, ValueError):
                pass  # Stale PID file — start a new one

        subprocess.Popen(
            [service_python(), "-m", "heyvox.herald.cli", "orchestrator"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=daemon_env(),
            start_new_session=True,
        )
        log.info("Auto-started Herald orchestrator")
    except Exception as exc:
        log.warning("Failed to auto-start orchestrator: %s", exc)
    finally:
        # Release lock — the orchestrator's own flock in run() takes over
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


# ---------------------------------------------------------------------------
# HeraldWorker class
# ---------------------------------------------------------------------------


class HeraldWorker:
    """TTS extraction and WAV generation for Herald.

    Stateless per call — multiple instances can run concurrently.
    """

    def __init__(self) -> None:
        self._cwd = os.getcwd()

        # Workspace name resolution order:
        #   1. DEF-111/cwd-detect: cwd-based detection via the workspace DB.
        #      Always fresh — a live rename takes effect on the very next
        #      TTS call, no session restart needed.
        #   2. HEYVOX_WORKSPACE / CONDUCTOR_WORKSPACE_NAME env fallback,
        #      used only when cwd-detect finds nothing (e.g. Conductor
        #      doesn't inject workspace env vars into every hook context —
        #      the original reason DEF-111 added the cwd path at all).
        #
        # cwd-detect used to be the fallback and env the first choice, but
        # that direction is actively harmful: Conductor sets
        # CONDUCTOR_WORKSPACE_NAME once at session start as a snapshot of
        # the then-current name/slug and never refreshes it for a running
        # session. Renaming the workspace later (the whole point of
        # workspace_name being drift-proof, see claude-conductor-setup's
        # CLAUDE.md "Conductor Workspace Names") left TTS announcing the
        # stale pre-rename name/slug forever, since env_ws unconditionally
        # won. Confirmed live 2026-09-27 via herald-debug.log: a workspace
        # renamed away from "Whatsapp Gruppen Zusammenfassen" kept
        # announcing exactly that slug, because CONDUCTOR_WORKSPACE_NAME
        # was still set to the pre-rename value in that session's env.
        #
        # Providers that can describe a cwd themselves (Orca: its CLI knows
        # the worktree and its sidebar name) are asked first and bring their
        # own workspace_id, so the Conductor-DB steps below are skipped for
        # them. Conductor sessions fall through unchanged.
        self._ws_info = None
        try:
            from heyvox.herald.workspace_label import identify_workspace
            self._ws_info = identify_workspace(self._cwd)
        except Exception as e:
            log.warning("workspace identify raised (%s) (cwd=%r)", e, self._cwd)
        self._provider = ""
        self._workspace: str = ""
        if self._ws_info is not None:
            self._workspace = self._ws_info.name
            self._provider = self._ws_info.provider
            log.info(
                "workspace via %s provider: cwd=%r → %r (id=%r)",
                self._provider, self._cwd, self._workspace, self._ws_info.workspace_id,
            )
        else:
            try:
                from heyvox.herald.workspace_label import detect_workspace_from_cwd
                self._workspace = detect_workspace_from_cwd()
                log.info("workspace cwd-detect: cwd=%r → %r", self._cwd, self._workspace)
            except Exception as e:
                log.warning("workspace cwd-detect raised (%s) (cwd=%r)", e, self._cwd)
                self._workspace = ""
        if not self._workspace:
            env_ws = (
                os.environ.get("HEYVOX_WORKSPACE", "")
                or os.environ.get("CONDUCTOR_WORKSPACE_NAME", "")
            )
            if env_ws:
                self._workspace = env_ws
                log.info("workspace resolved via env fallback: %r (cwd=%r)", env_ws, self._cwd)

        # DEF-237: the Conductor session actually speaking right now.
        # Conductor sets this in every session's env; nothing consumed it
        # before, so the workspace-switch sidecar had no way to tell the
        # orchestrator which session tab to select, only which workspace.
        # workspace_id is resolved once here (not per WAV part written
        # below) since it's the same DB round-trip every time for one
        # worker instance.
        self._session_id = os.environ.get("CONDUCTOR_SESSION_ID", "")
        self._workspace_id = ""
        if self._ws_info is not None:
            self._workspace_id = self._ws_info.workspace_id
            # The provider's own session id (Conductor's means nothing to
            # another provider); "" when the provider has none.
            self._session_id = self._ws_info.session_id
        elif self._workspace:
            try:
                from heyvox.herald.workspace_label import resolve_workspace_id
                self._workspace_id = resolve_workspace_id(self._workspace)
            except Exception as e:
                log.debug("workspace_id resolution failed (%s)", e)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def process_response(self, raw_text: str, hook_type: str = "response") -> bool:
        """Main entry point: extract TTS block from raw text and generate WAV.

        Returns True on success or intentional skip, False on generation failure.
        """
        # Throwaway sessions (agents testing `claude -p` in /tmp) inherit the
        # global Stop hook; their replies are not addressed to the user.
        if _is_temp_cwd(self._cwd):
            log.info(
                "WORKER: temp-dir session — not speaking (hook=%s cwd=%r)",
                hook_type, self._cwd,
            )
            return True

        # Extract <tts>...</tts> blocks (multiline, last match wins)
        texts = self._extract_tts_blocks(raw_text)
        if not texts:
            # DEF-120 / P-detector-without-action: was log.debug, but the
            # logger is INFO-level so silent skips left zero trace in
            # herald-debug.log. Low-volume (≤1 per Stop event), promote to
            # INFO with forensic context so "why didn't HeyVox speak?" is
            # answerable from the log alone.
            log.info(
                "WORKER: no <tts> block in response "
                "(raw_len=%d hook=%s ws=%r)",
                len(raw_text), hook_type, self._workspace,
            )
            return True

        # DEF-194: strip residual markdown/escape marks so Kokoro never voices
        # "asterisk"/"backtick"/"backslash" literally, even if a real block
        # slipped some in against the "no markdown in <tts>" rule.
        speech = strip_speech_markup(texts[-1].strip())

        # Validate content
        if not speech or speech == "SKIP" or len(speech) < 5:
            if not speech:
                _reason = "empty"
            elif speech == "SKIP":
                _reason = "SKIP-sentinel"
            else:
                _reason = f"too-short(len={len(speech)})"
            # DEF-120: see above.
            log.info(
                "WORKER: <tts> block rejected (reason=%s hook=%s ws=%r)",
                _reason, hook_type, self._workspace,
            )
            return True

        # Apply mode filter (notify: truncate to first sentence ≤ 60 chars)
        mode = self._read_mode()
        if mode == "notify":
            first = re.split(r"[.!?]", speech)[0].strip()
            speech = (first[:57] + "...") if len(first) > 60 else first

        # Apply verbosity filtering
        verbosity = self._read_verbosity()
        if verbosity == "skip":
            # DEF-120: see above.
            log.info(
                "WORKER: verbosity=skip — not generating (hook=%s ws=%r)",
                hook_type, self._workspace,
            )
            return True
        elif verbosity == "short":
            m = re.search(r"[.!?]", speech)
            if m:
                speech = speech[: m.end()].strip()
            else:
                speech = speech[:100]
        # 'full' and 'summary' (legacy) both play everything

        # Claim dedup — prevent watcher from generating a duplicate
        speech_hash = hashlib.md5(speech.encode()).hexdigest()[:16]
        os.makedirs(HERALD_CLAIM_DIR, exist_ok=True)
        claim_file = os.path.join(HERALD_CLAIM_DIR, speech_hash)
        try:
            fd = os.open(claim_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, b"hook")
            os.close(fd)
        except FileExistsError:
            log.debug("TTS already claimed by watcher (%s) — skipping", speech_hash)
            return True

        # A sibling Stop hook rejected this response (it will be rewritten).
        # Checked AFTER the claim so the watcher fallback dedups against it
        # and does not speak the rejected text either.
        if _consume_suppress_marker(raw_text):
            log.info(
                "WORKER: response suppressed by hook marker (hook=%s ws=%r len=%d)",
                hook_type, self._workspace, len(speech),
            )
            return True

        # Voice/language/mood selection
        mood = detect_mood(speech)
        lang, lang_voice = detect_language(speech)

        # Apply TTS language allowlist (config.tts.languages or
        # HEYVOX_TTS_LANGS env). If the detected language isn't allowed,
        # demote to the fallback (first allowlist entry or en-us) so we
        # never silently pull an unwanted engine (e.g. Qwen3 for German).
        allowed = _allowed_languages()
        german_text = _is_predominantly_german(speech)
        if german_text and lang != "de" and (allowed is None or "de" in allowed):
            # detect_language() only flags German with umlauts or a few fixed
            # phrases; plain German ("Das war der Fehler") would otherwise go
            # to an English voice.
            log.info("TTS lang promoted: %s → de (German function words)", lang)
            lang, lang_voice = "de", None
        if allowed is not None and "de" not in allowed and german_text:
            # A German sentence read by an English voice is unintelligible,
            # and an announcement about it is noise. Stay silent. Checked
            # independently of detect_language(), which misses German
            # without umlauts.
            log.info(
                "TTS German text skipped (allowlist=%s): %r",
                sorted(allowed), speech[:80],
            )
            return True
        elif allowed is not None and lang not in allowed:
            demoted = next(iter(allowed), "en-us")
            log.info("TTS lang demoted: %s → %s (allowlist=%s)", lang, demoted, sorted(allowed))
            lang, lang_voice = demoted, None

        voice = self._select_voice(mood, lang, lang_voice)

        # DEF-111: prepend the workspace label so the user hears
        # "Seattle: done." instead of just "done." — the watcher fallback
        # path always did this; the hook path (which usually wins the
        # race) silently dropped it. Done AFTER mood/lang detection so a
        # workspace called "fix-crash" doesn't push every message into
        # alert mood, and AFTER the dedup claim so worker+watcher agree
        # on the hash.
        speech = self._maybe_prepend_workspace_label(speech)

        # DEF-078: Register the finalized speech text with the cross-process
        # echo buffer BEFORE generation. The heyvox daemon's STT filter reads
        # the shared journal to strip speaker-to-mic bleed from transcriptions.
        # This worker runs in its own short-lived process spawned by a Claude
        # Code hook, so the in-process buffer wouldn't reach the STT filter.
        # Register the LABEL-INCLUDED text so the prepended label doesn't leak
        # back into STT as a phantom transcription.
        try:
            from heyvox.audio.echo import register_tts_text
            register_tts_text(speech)
        except Exception as e:
            log.debug("DEF-078: register_tts_text failed (non-fatal): %s", e)

        # Generate WAV
        speed = DEFAULT_SPEED
        if _engine_for_lang(lang) == "kikiri":
            speed = float(getattr(_tts_config(), "kikiri_speed", KIKIRI_DEFAULT_SPEED) or KIKIRI_DEFAULT_SPEED)
        log.info("Generating TTS: mood=%s lang=%s voice=%s len=%d", mood, lang, voice, len(speech))
        ok = self._generate(speech, voice, lang, speed)
        if ok:
            _ensure_orchestrator()
        return ok

    # ------------------------------------------------------------------
    # Private: text extraction
    # ------------------------------------------------------------------

    def _extract_tts_blocks(self, text: str) -> list[str]:
        """Extract all <tts>...</tts> blocks (DOTALL).

        DEF-194: strip markdown code (fenced ```blocks``` and inline `spans`)
        BEFORE matching. When the assistant explains the TTS mechanism it
        writes `<tts>`/`</tts>` literally inside backticks; the old matcher
        (anchored-first, then widened to every non-anchored match) spliced the
        prose between two such literals into speech, so Kokoro read raw
        markdown aloud. Real <tts> blocks are never wrapped in code
        formatting, so removing code spans leaves only genuine blocks — and
        the plain matcher still handles multiple inline blocks (see tests).
        """
        return re.findall(r"<tts>(.*?)</tts>", strip_code_spans(text), re.DOTALL)

    def _select_voice(self, mood: str, lang: str, lang_voice: str | None) -> str:
        """Select TTS voice name from mood + language + agent context.

        Priority: agent env var > language override > mood.
        Different voice roster per engine: Kokoro (af_*/am_*) vs Qwen3
        (Serena/Ethan/etc.) — picked based on lang.
        """
        engine = _engine_for_lang(lang)

        # kikiri: one speaker per model, no mood/agent variation.
        if engine == "kikiri":
            speaker = os.environ.get("KIKIRI_VOICE", "") or getattr(
                _tts_config(), "kikiri_voice", KIKIRI_DEFAULT_SPEAKER
            )
            return speaker if speaker in KIKIRI_SPEAKERS else KIKIRI_DEFAULT_SPEAKER

        if engine == "zonos":
            voice = os.environ.get("ZONOS_VOICE", "") or getattr(
                _tts_config(), "zonos_voice", zonos.DEFAULT_VOICE
            )
            return voice if voice in zonos.VOICES else zonos.DEFAULT_VOICE

        # Mood → default voice for this engine
        if engine == "qwen":
            voice = QWEN_MOOD_VOICES.get(mood, QWEN_DEFAULT_VOICE)
        else:
            voice = MOOD_VOICES.get(mood, DEFAULT_VOICE)

        # Language override (higher priority than mood)
        if lang_voice and lang != "en-us":
            voice = lang_voice

        # Multi-agent voice routing (highest priority) — Kokoro only.
        # Qwen3's 9-voice roster isn't large enough for agent hashing,
        # and cross-lingual voice identity already gives agents stable
        # character across languages.
        # CONDUCTOR_AGENT is a deprecated fallback; remove once setup
        # wizard ships HEYVOX_AGENT in all generated hook configs.
        if engine == "kokoro":
            agent_name = (
                os.environ.get("HEYVOX_AGENT", "")
                or os.environ.get("CONDUCTOR_AGENT", "")
                or os.environ.get("CLAUDE_AGENT_NAME", "")
            )
            if agent_name:
                idx = int(hashlib.md5(agent_name.encode()).hexdigest(), 16) % len(AGENT_VOICE_POOL)
                voice = AGENT_VOICE_POOL[idx]

        # Explicit voice override from environment
        if engine == "qwen":
            env_voice = os.environ.get("QWEN_VOICE", "")
        else:
            env_voice = os.environ.get("KOKORO_VOICE", "")
        if env_voice:
            voice = env_voice
            return voice

        # Config-level voice override (set via HUD menu or config.yaml).
        # Env wins over config so per-workspace overrides still work.
        try:
            from heyvox.config import load_config
            cfg = load_config()
            if engine == "qwen":
                ov = getattr(cfg.tts, "qwen_voice_override", None)
            else:
                ov = getattr(cfg.tts, "voice_override", None)
            if ov:
                voice = ov
        except Exception as exc:
            log.debug("Could not read voice_override from config: %s", exc)

        return voice

    # ------------------------------------------------------------------
    # Private: workspace announcement
    # ------------------------------------------------------------------

    def _maybe_prepend_workspace_label(self, speech: str) -> str:
        """Return ``speech`` with the workspace label prepended, when applicable.

        DEF-111: mirrors the watcher.py behaviour. Returns the input unchanged
        when there is no workspace, announcing is disabled, the resolver
        can't produce a label, or the speech is shorter than
        ``tts.announce_min_chars``.
        """
        if not self._workspace:
            log.info("workspace_label: skipped (no _workspace)")
            return speech
        try:
            from heyvox.config import load_config
            cfg = load_config()
        except Exception as e:
            log.warning("workspace_label: config load failed (%s)", e)
            return speech
        min_chars = getattr(cfg.tts, "announce_min_chars", 0) or 0
        if min_chars and len(speech) < min_chars:
            log.info("workspace_label: skipped (len=%d < %d)", len(speech), min_chars)
            return speech
        try:
            from heyvox.herald.workspace_label import get_workspace_label
            label = get_workspace_label(self._workspace, cfg=cfg, info=self._ws_info)
        except Exception as e:
            log.warning("workspace_label: lookup failed (%s)", e)
            return speech
        if not label:
            log.info("workspace_label: empty for ws=%r (announce disabled?)", self._workspace)
            return speech
        log.info("workspace_label: prepending %r to ws=%r", label, self._workspace)
        return f"{label}: {speech}"

    # ------------------------------------------------------------------
    # Private: generation dispatch
    # ------------------------------------------------------------------

    def _generate(self, text: str, voice: str, lang: str, speed: float) -> bool:
        """Generate TTS WAV and enqueue it.

        Route by language: QWEN_LANGS (e.g. German) → Qwen3 daemon,
        everything else → Kokoro daemon. Both fall back to Piper if
        their daemon is unreachable.
        """
        timestamp = str(int(time.time() * 1000))
        temp_wav = f"{HERALD_GENERATING_WAV_PREFIX}{os.getpid()}.wav"

        engine = _engine_for_lang(lang)
        if engine == "kikiri":
            # German kikiri weights run inside the Kokoro daemon (lang "de").
            if self._generate_kokoro(text, voice, lang, speed, temp_wav, timestamp):
                return True
            log.warning("Kokoro daemon (kikiri) unavailable — falling back to Piper (lang=%s)", lang)
            return self._generate_piper(text, voice, temp_wav, timestamp, lang)
        if engine == "zonos":
            if self._generate_zonos(text, voice, temp_wav, timestamp):
                return True
            log.warning("ZONOS daemon unavailable — falling back to Piper (lang=%s)", lang)
            return self._generate_piper(text, voice, temp_wav, timestamp, lang)
        if engine == "qwen":
            if self._generate_qwen(text, voice, lang, speed, temp_wav, timestamp):
                return True
            log.warning("Qwen3 daemon unavailable — falling back to Piper (lang=%s)", lang)
            return self._generate_piper(text, voice, temp_wav, timestamp, lang)

        if self._generate_kokoro(text, voice, lang, speed, temp_wav, timestamp):
            return True

        log.warning("Kokoro daemon unavailable — falling back to Piper (lang=%s)", lang)
        return self._generate_piper(text, voice, temp_wav, timestamp, lang)

    def _generate_qwen(
        self,
        text: str,
        voice: str,
        lang: str,
        speed: float,
        temp_wav: str,
        timestamp: str,
    ) -> bool:
        """Generate WAV via Qwen3 daemon. Mirrors _generate_kokoro protocol."""
        if not self._ensure_qwen_daemon():
            return False

        request = {
            "text": text,
            "voice": voice,
            "lang": lang,
            "speed": speed,
            "output": temp_wav,
        }

        watcher_stop = threading.Event()
        streamed: set[int] = set()
        watcher_thread = threading.Thread(
            target=self._early_enqueue_watcher,
            args=(temp_wav, timestamp, watcher_stop, streamed),
            daemon=True,
        )
        watcher_thread.start()

        try:
            resp = self._qwen_request(request, timeout=60.0)
        except Exception as exc:
            log.warning("Qwen3 daemon request failed: %s", exc)
            watcher_stop.set()
            watcher_thread.join(timeout=2.0)
            return False
        finally:
            watcher_stop.set()
            watcher_thread.join(timeout=2.0)

        if not resp.get("ok"):
            log.warning("Qwen3 daemon returned error: %s", resp.get("error"))
            return False

        parts = resp.get("parts", 1)
        log.info("Qwen3 generated %d part(s) in %.2fs", parts, resp.get("duration", 0))
        self._enqueue_remaining_parts(temp_wav, timestamp, parts, "Qwen3", streamed)
        return True

    def _generate_zonos(self, text: str, voice: str, temp_wav: str, timestamp: str) -> bool:
        """Generate WAV parts via the ZONOS daemon; parts are enqueued as they appear."""
        if not self._ensure_zonos_daemon():
            return False
        watcher_stop = threading.Event()
        streamed: set[int] = set()
        watcher_thread = threading.Thread(
            target=self._early_enqueue_watcher,
            args=(temp_wav, timestamp, watcher_stop, streamed),
            daemon=True,
        )
        watcher_thread.start()
        try:
            resp = self._daemon_request(
                ZONOS_DAEMON_SOCK,
                {
                    "text": text, "voice": voice, "output": temp_wav,
                    "speed": getattr(_tts_config(), "zonos_speed", 1.15),
                },
                timeout=90.0,
            )
        except Exception as exc:
            log.warning("ZONOS daemon request failed: %s", exc)
            return False
        finally:
            watcher_stop.set()
            watcher_thread.join(timeout=2.0)
        if not resp.get("ok"):
            log.warning("ZONOS daemon returned error: %s", resp.get("error"))
            return False
        parts = resp.get("parts", 1)
        log.info("ZONOS generated %d part(s) in %.2fs", parts, resp.get("duration", 0))
        self._enqueue_remaining_parts(temp_wav, timestamp, parts, "ZONOS", streamed)
        return True

    def _generate_kokoro(
        self,
        text: str,
        voice: str,
        lang: str,
        speed: float,
        temp_wav: str,
        timestamp: str,
    ) -> bool:
        """Generate WAV via Kokoro daemon (AF_UNIX socket).

        """
        if not self._ensure_kokoro_daemon():
            return False

        # Build request
        request = {
            "text": text,
            "voice": voice,
            "lang": lang,
            "speed": speed,
            "output": temp_wav,
        }

        # Start early-enqueue watcher for part 1
        watcher_stop = threading.Event()
        streamed: set[int] = set()
        watcher_thread = threading.Thread(
            target=self._early_enqueue_watcher,
            args=(temp_wav, timestamp, watcher_stop, streamed),
            daemon=True,
        )
        watcher_thread.start()

        try:
            resp = self._kokoro_request(request, timeout=30.0)
        except Exception as exc:
            log.warning("Kokoro daemon request failed: %s", exc)
            watcher_stop.set()
            watcher_thread.join(timeout=2.0)
            return False
        finally:
            watcher_stop.set()
            watcher_thread.join(timeout=2.0)

        if not resp.get("ok"):
            log.warning("Kokoro daemon returned error: %s", resp.get("error"))
            return False

        parts = resp.get("parts", 1)
        log.info("Kokoro generated %d part(s) in %.2fs", parts, resp.get("duration", 0))
        self._enqueue_remaining_parts(temp_wav, timestamp, parts, "Kokoro", streamed)
        return True

    def _stop_requested_after(self, started_at: float) -> bool:
        """DEF-229: True if an Escape/full-stop (D-07) landed after this generation began.

        Lets in-flight per-sentence generation stop feeding parts of a message
        the user already silenced into the queue, instead of racing the stop
        command's one-shot directory clear (heyvox.herald.cli._cmd_stop) with
        parts that finish generating a moment later. Comparing against this
        generation's own start time means a stale timestamp from an earlier,
        unrelated stop can never cancel a later message.
        """
        try:
            return float(Path(HERALD_STOP_TS_FILE).read_text()) > started_at
        except (OSError, ValueError):
            return False

    def _enqueue_remaining_parts(
        self,
        temp_wav: str,
        timestamp: str,
        parts: int,
        engine_name: str,
        streamed: set[int] | None = None,
    ) -> None:
        """Move parts 2+ from temp dir into the Herald queue and clean up.

        Part 1 is normally enqueued by _early_enqueue_watcher while
        generation runs. DEF-073: if the watcher lost the race (very
        short generations finish before its first 100ms poll), rescue
        part 1 here from temp_wav before the unlink below deletes it.

        DEF-229: if the user stopped TTS while this generation was still
        running, discard the remaining parts instead of enqueueing them.

        DEF-298: ``streamed`` holds the part numbers the watcher already
        put into the queue. Part 1 is copied, not moved, so temp_wav is
        still here after the watcher enqueued it; once the orchestrator has
        played and deleted the queue copy, "no part 1 in the queue" no
        longer means "never enqueued". Rescue only when the watcher did not
        enqueue part 1, otherwise long generations (ZONOS) play it twice.
        """
        base = temp_wav.replace(".wav", "")
        cancelled = self._stop_requested_after(int(timestamp) / 1000.0)

        for part_num in range(2, parts + 1):
            part_path = f"{base}.part{part_num}.wav"
            if os.path.isfile(part_path):
                if cancelled:
                    os.unlink(part_path)
                    continue
                wav_name = f"{timestamp}-{part_num:02d}.wav"
                dest = os.path.join(HERALD_QUEUE_DIR, wav_name)
                try:
                    shutil.move(part_path, dest)
                    self._write_workspace_sidecar(dest)
                    log.debug("Enqueued part %d -> %s", part_num, wav_name)
                except OSError as exc:
                    log.warning("Failed to enqueue part %d: %s", part_num, exc)

        part1_name = f"{timestamp}-01.wav"
        part1_dest = os.path.join(HERALD_QUEUE_DIR, part1_name)
        already_streamed = streamed is not None and 1 in streamed
        if (
            not cancelled
            and not already_streamed
            and not os.path.isfile(part1_dest)
            and os.path.isfile(temp_wav)
        ):
            try:
                os.makedirs(HERALD_QUEUE_DIR, exist_ok=True)
                shutil.move(temp_wav, part1_dest)
                self._write_workspace_sidecar(part1_dest)
                log.info("DEF-073: %s rescued part 1 via main-thread fallback -> %s", engine_name, part1_name)
            except OSError as exc:
                log.warning("Failed to rescue part 1: %s", exc)
        elif cancelled:
            log.debug("DEF-229: stop requested mid-generation, discarding %s", timestamp)

        parts_file = os.path.join(HERALD_QUEUE_DIR, f"{timestamp}.parts")
        try:
            os.unlink(parts_file)
        except FileNotFoundError:
            pass

        try:
            os.unlink(temp_wav)
        except FileNotFoundError:
            pass

    def _early_enqueue_watcher(
        self,
        temp_wav: str,
        timestamp: str,
        stop: threading.Event,
        enqueued_parts: set[int] | None = None,
    ) -> None:
        """Stream-enqueue WAV parts as they appear during Kokoro generation.

        Runs in a daemon thread. Enqueues part 1 as soon as it appears, then
        continues watching for parts 2+ so they reach the queue while part 1
        is still playing (instead of waiting for generation to finish).

        Also writes a .parts manifest when part 1 is enqueued, signaling the
        orchestrator that more parts may be coming. The manifest is removed
        by the main thread after all parts are enqueued.
        """
        os.makedirs(HERALD_QUEUE_DIR, exist_ok=True)
        base = temp_wav.replace(".wav", "")
        # DEF-298: the caller's set, so _enqueue_remaining_parts knows what
        # was already streamed.
        if enqueued_parts is None:
            enqueued_parts = set()
        generation_started = int(timestamp) / 1000.0

        for _ in range(300):  # Up to 30 seconds (300 × 0.1s)
            if self._stop_requested_after(generation_started):
                # DEF-229: user stopped TTS after this message started
                # generating — stop feeding it into the queue and let
                # _enqueue_remaining_parts's own check discard the rest.
                log.debug("Stream-enqueue cancelled by stop request (%s)", timestamp)
                return

            if stop.is_set():
                # Generation finished — do one final sweep then exit
                self._sweep_parts(base, timestamp, enqueued_parts)
                break

            # Part 1: main temp_wav file
            if 1 not in enqueued_parts and os.path.isfile(temp_wav) and os.path.getsize(temp_wav) > 0:
                wav_name = f"{timestamp}-01.wav"
                dest = os.path.join(HERALD_QUEUE_DIR, wav_name)
                try:
                    shutil.copy2(temp_wav, dest)
                    self._write_workspace_sidecar(dest)
                    enqueued_parts.add(1)
                    log.debug("Stream-enqueued part 1 -> %s", wav_name)
                    # Write parts manifest — tells orchestrator more parts may follow
                    parts_file = os.path.join(HERALD_QUEUE_DIR, f"{timestamp}.parts")
                    Path(parts_file).write_text(timestamp)
                except OSError as exc:
                    log.warning("Stream-enqueue part 1 failed: %s", exc)

            # Parts 2+: look for .partN.wav files from Kokoro daemon
            self._sweep_parts(base, timestamp, enqueued_parts)

            time.sleep(0.1)

    def _sweep_parts(
        self,
        base: str,
        timestamp: str,
        enqueued_parts: set[int],
    ) -> None:
        """Sweep for any new .partN.wav files and enqueue them."""
        part_num = 2
        while True:
            if part_num in enqueued_parts:
                part_num += 1
                continue
            part_path = f"{base}.part{part_num}.wav"
            if os.path.isfile(part_path) and os.path.getsize(part_path) > 0:
                wav_name = f"{timestamp}-{part_num:02d}.wav"
                dest = os.path.join(HERALD_QUEUE_DIR, wav_name)
                try:
                    shutil.move(part_path, dest)
                    self._write_workspace_sidecar(dest)
                    enqueued_parts.add(part_num)
                    log.debug("Stream-enqueued part %d -> %s", part_num, wav_name)
                except OSError:
                    pass
                part_num += 1
            else:
                break

    def _generate_piper(
        self,
        text: str,
        voice: str,
        temp_wav: str,
        timestamp: str,
        lang: str = "en-us",
    ) -> bool:
        """Generate WAV via Piper TTS (fallback path).

        Normalizes output via normalize_wav_in_place() per HERALD-02.
        """
        # Find piper model path matching the requested language
        model_path = self._find_piper_model(lang)
        if not model_path:
            log.warning("Piper model not found — TTS unavailable")
            return False

        try:
            result = subprocess.run(
                [
                    sys.executable, "-m", "piper",
                    "--model", model_path,
                    "--output_file", temp_wav,
                ],
                input=text.encode(),
                capture_output=True,
                timeout=30.0,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
            log.warning("Piper generation failed: %s", exc)
            return False

        if result.returncode != 0 or not os.path.isfile(temp_wav):
            log.warning("Piper failed (exit=%d): %s", result.returncode, result.stderr[:200])
            return False

        # Normalize Piper output (HERALD-02 — Piper doesn't normalize at generation time)
        normalize_wav_in_place(temp_wav)

        # Enqueue
        wav_name = f"{timestamp}-01.wav"
        dest = os.path.join(HERALD_QUEUE_DIR, wav_name)
        try:
            os.makedirs(HERALD_QUEUE_DIR, exist_ok=True)
            shutil.move(temp_wav, dest)
            self._write_workspace_sidecar(dest)
            log.info("Piper: enqueued %s", wav_name)
            return True
        except OSError as exc:
            log.warning("Failed to enqueue Piper WAV: %s", exc)
            return False

    # ------------------------------------------------------------------
    # Private: Kokoro daemon management
    # ------------------------------------------------------------------

    def _ensure_kokoro_daemon(self) -> bool:
        """Ensure Kokoro daemon is running. Start it if not.

        Returns True if daemon is ready, False if startup failed.
        """
        if self._kokoro_daemon_alive():
            return True

        # DEF-069: a stale daemon (process alive, socket missing) will trip the
        # new daemon's PID-lock soft-check and abort spawn, causing Piper
        # fallback. Reap it before spawning so the new daemon can take over.
        self._reap_stale_kokoro_daemon()

        log.info("Starting Kokoro daemon...")
        daemon_script = self._find_kokoro_daemon_script()
        if not daemon_script:
            log.warning("Kokoro daemon script not found")
            return False

        python_exe = self._find_kokoro_python()
        try:
            env = daemon_env()
            try:
                from heyvox.config import load_config

                cfg = load_config()
                if "KOKORO_IDLE_TIMEOUT" not in env:
                    idle_timeout = getattr(cfg.tts, "kokoro_idle_timeout", 120)
                    env["KOKORO_IDLE_TIMEOUT"] = str(idle_timeout)
                if "KOKORO_WARMUP_VOICES" not in env:
                    warmup_voice = (
                        getattr(cfg.tts, "voice_override", None)
                        or getattr(cfg.tts, "voice", None)
                    )
                    if warmup_voice:
                        env["KOKORO_WARMUP_VOICES"] = warmup_voice
            except Exception as exc:
                log.debug("Could not derive Kokoro daemon env from config: %s", exc)

            subprocess.Popen(
                [python_exe, str(daemon_script)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=open(HERALD_DEBUG_LOG, "a"),
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            log.warning("Failed to launch Kokoro daemon: %s", exc)
            return False

        # Wait for the socket. 8 s covers the English model; in German mode
        # the daemon also preloads kikiri before binding (measured 7.0 s for
        # both on an M1 Pro, DEF-280), so allow more headroom there.
        tts = _tts_config()
        german_preload = (
            getattr(tts, "reply_language", "en") == "de"
            and getattr(tts, "german_engine", "") == "kikiri"
        )
        for _ in range(200 if german_preload else 80):
            if os.path.exists(KOKORO_DAEMON_SOCK):
                log.info("Kokoro daemon started successfully")
                return True
            time.sleep(0.1)

        log.warning("Kokoro daemon failed to start (socket never appeared)")
        return False

    def _kokoro_daemon_alive(self) -> bool:
        """Check if Kokoro daemon socket exists and PID is alive."""
        if not os.path.exists(KOKORO_DAEMON_SOCK):
            return False
        try:
            pid_str = Path(KOKORO_DAEMON_PID).read_text().strip()
            pid = int(pid_str)
            os.kill(pid, 0)  # Signal 0 = liveness check
            return True
        except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
            return False

    def _reap_stale_kokoro_daemon(self) -> None:
        """Terminate a live-but-socketless Kokoro daemon blocking new spawns.

        DEF-069: The kokoro-daemon PID-lock's soft check (is_pid_alive) aborts
        startup whenever the PID file points to any live process — even one
        that has already closed its socket or is stuck in MLX teardown. The
        worker then waits 8 s for a socket that will never appear and falls
        back to Piper. Proactively SIGTERM the stuck daemon so the lock
        releases and the new daemon can bind.
        """
        try:
            pid_str = Path(KOKORO_DAEMON_PID).read_text().strip()
            pid = int(pid_str)
        except (FileNotFoundError, ValueError):
            return
        if pid <= 0 or pid == os.getpid():
            return
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            return

        log.warning(
            "Stale Kokoro daemon pid=%d has no socket — terminating before respawn",
            pid,
        )
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return

        for _ in range(30):  # up to ~3 s
            try:
                os.kill(pid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.1)

        log.warning("Stale Kokoro daemon pid=%d ignored SIGTERM — SIGKILL", pid)
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        time.sleep(0.2)

    def _find_kokoro_daemon_script(self) -> Path | None:
        """Find the kokoro-daemon.py script path."""
        # Relative to this module's package (heyvox/herald/daemon/)
        script = Path(__file__).parent / "daemon" / "kokoro-daemon.py"
        if script.is_file():
            return script
        # Fallback: env var
        env_home = os.environ.get("HERALD_HOME", "")
        if env_home:
            s = Path(env_home) / "daemon" / "kokoro-daemon.py"
            if s.is_file():
                return s
        return None

    # ------------------------------------------------------------------
    # Private: Qwen3 daemon lifecycle (mirrors the Kokoro lifecycle)
    # ------------------------------------------------------------------

    def _ensure_qwen_daemon(self) -> bool:
        """Ensure Qwen3 daemon is running. Start it lazily on first German hit."""
        if self._qwen_daemon_alive():
            return True

        self._reap_stale_qwen_daemon()

        log.info("Starting Qwen3 daemon...")
        daemon_script = self._find_qwen_daemon_script()
        if not daemon_script:
            log.warning("Qwen3 daemon script not found")
            return False

        python_exe = self._find_kokoro_python()  # same interpreter has mlx-audio
        try:
            subprocess.Popen(
                [python_exe, str(daemon_script)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=open(HERALD_DEBUG_LOG, "a"),
                env=daemon_env(),
                start_new_session=True,
            )
        except OSError as exc:
            log.warning("Failed to launch Qwen3 daemon: %s", exc)
            return False

        # First-load can take ~5s (bf16 weights + warmup). Wait up to 30s.
        for _ in range(300):
            if os.path.exists(QWEN_DAEMON_SOCK):
                log.info("Qwen3 daemon started successfully")
                return True
            time.sleep(0.1)

        log.warning("Qwen3 daemon failed to start (socket never appeared)")
        return False

    def _qwen_daemon_alive(self) -> bool:
        if not os.path.exists(QWEN_DAEMON_SOCK):
            return False
        try:
            pid_str = Path(QWEN_DAEMON_PID).read_text().strip()
            pid = int(pid_str)
            os.kill(pid, 0)
            return True
        except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
            return False

    def _reap_stale_qwen_daemon(self) -> None:
        """Mirror _reap_stale_kokoro_daemon for the Qwen3 PID lock."""
        try:
            pid_str = Path(QWEN_DAEMON_PID).read_text().strip()
            pid = int(pid_str)
        except (FileNotFoundError, ValueError):
            return
        if pid <= 0 or pid == os.getpid():
            return
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            return

        log.warning(
            "Stale Qwen3 daemon pid=%d has no socket — terminating before respawn",
            pid,
        )
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return

        for _ in range(30):
            try:
                os.kill(pid, 0)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.1)

        log.warning("Stale Qwen3 daemon pid=%d ignored SIGTERM — SIGKILL", pid)
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        time.sleep(0.2)

    def _find_qwen_daemon_script(self) -> Path | None:
        script = Path(__file__).parent / "daemon" / "qwen-daemon.py"
        if script.is_file():
            return script
        env_home = os.environ.get("HERALD_HOME", "")
        if env_home:
            s = Path(env_home) / "daemon" / "qwen-daemon.py"
            if s.is_file():
                return s
        return None

    def _ensure_zonos_daemon(self) -> bool:
        """Ensure the ZONOS daemon answers. Started lazily on the first German text."""
        def ready() -> bool:
            try:
                return bool(self._daemon_request(ZONOS_DAEMON_SOCK, {"action": "ping"}, timeout=90.0).get("ok"))
            except (OSError, ValueError):
                return False

        if ready():
            return True
        if not zonos.is_prepared():
            log.warning("ZONOS is not installed — run: python -m heyvox.herald.zonos prepare")
            return False
        env = daemon_env()
        idle = getattr(_tts_config(), "zonos_idle_timeout", None)
        if idle is not None:
            env.setdefault("ZONOS_IDLE_TIMEOUT", str(idle))
        script = Path(__file__).parent / "daemon" / "zonos-daemon.py"
        log.info("Starting ZONOS daemon...")
        try:
            # A second spawn exits on the daemon's own lock, so a race between
            # two workers is harmless: both then wait for the same socket.
            subprocess.Popen(
                [service_python(), str(script)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=open(HERALD_DEBUG_LOG, "a"),
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            log.warning("Failed to launch ZONOS daemon: %s", exc)
            return False
        deadline = time.time() + 45.0
        while time.time() < deadline:
            if os.path.exists(ZONOS_DAEMON_SOCK) and ready():
                log.info("ZONOS daemon started successfully")
                return True
            time.sleep(0.1)
        log.warning("ZONOS daemon failed to start (no answer within 45 s)")
        return False

    def _qwen_request(self, request: dict, timeout: float = 60.0) -> dict:
        """Send JSON request to Qwen3 daemon and return parsed response."""
        return self._daemon_request(QWEN_DAEMON_SOCK, request, timeout)

    @staticmethod
    def _daemon_request(sock_path: str, request: dict, timeout: float) -> dict:
        """Send one JSON request to a TTS daemon socket and parse the answer."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(sock_path)
            sock.sendall(json.dumps(request).encode("utf-8"))
            raw = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw += chunk
            if not raw:
                return {"ok": False, "error": "empty response"}
            return json.loads(raw.decode("utf-8"))
        finally:
            sock.close()

    def _find_kokoro_python(self) -> str:
        """Find the Python executable to use for the Kokoro daemon.

        Prefers system python3 (which has mlx-audio for Metal GPU TTS).
        Falls back to uv tool venv (kokoro-onnx CPU only).
        """
        # Check env var first (set by config.sh KOKORO_DAEMON_PYTHON)
        env_python = os.environ.get("KOKORO_DAEMON_PYTHON", "")
        if env_python and os.path.isfile(env_python):
            return env_python

        # HeyVox.app runs this Python, so it only fits if mlx-audio is installed here
        if is_built() and importlib.util.find_spec("mlx_audio"):
            return service_python()

        # Prefer system python3 — has mlx-audio for Metal GPU acceleration
        pyenv_python = os.path.expanduser("~/.pyenv/shims/python3")
        if os.path.isfile(pyenv_python):
            return pyenv_python

        # Fallback to uv tool venv (kokoro-onnx CPU only)
        uv_python = os.path.expanduser("~/.local/share/uv/tools/kokoro-tts/bin/python")
        if os.path.isfile(uv_python):
            return uv_python

        return sys.executable

    def _find_piper_model(self, lang: str = "en-us") -> str | None:
        """Find a Piper TTS model file.

        DEF-065: Previous implementation returned `matches[0]` from an
        alphabetical glob, so `de_DE-thorsten-*.onnx` always beat
        `en_US-*.onnx`. English text then played with a German voice.
        Now we score candidates: (a) exact lang prefix match first
        (e.g. `en_US` for en-us), (b) any `en_*` as second choice,
        (c) never silently fall to a different language. German
        (`de_*`) is skipped unless explicitly requested.
        """
        import glob

        search_dirs = [
            os.path.expanduser("~/.local/share/piper"),
            os.path.expanduser("~/.local/share/piper-voices"),
            os.path.expanduser("~/.piper"),
            "/usr/local/share/piper",
        ]
        candidates: list[str] = []
        for d in search_dirs:
            candidates.extend(glob.glob(os.path.join(d, "**", "*.onnx"), recursive=True))

        if not candidates:
            return None

        # Map request language → piper file prefix
        lang_prefix = {
            "en-us": "en_US", "en-gb": "en_GB",
            "fr-fr": "fr_FR", "it": "it_IT",
            "es": "es_ES", "pt": "pt_PT",
            "ja": "ja_JP", "cmn": "zh_CN",
        }.get(lang, "en_US")

        def score(path: str) -> int:
            # Match against both filename and parent dir (piper-voices layout
            # uses `<lang>/<voice>.onnx` with unprefixed basenames).
            base = os.path.basename(path).lower()
            parent = os.path.basename(os.path.dirname(path)).lower()
            tokens = f"{parent}/{base}"
            if lang_prefix.lower() in tokens or parent == lang_prefix.split("_")[0].lower():
                return 0  # exact lang match
            if "en_" in tokens or parent == "en":
                return 1  # English fallback
            if "de_" in tokens or "thorsten" in base or parent == "de":
                return 99  # German last resort only (user dislikes Thorsten)
            return 50  # other language, ahead of German

        best = sorted(candidates, key=score)[0]
        if score(best) >= 99:
            log.warning("No suitable Piper model; only German present — skipping TTS")
            return None
        return best

    # ------------------------------------------------------------------
    # Private: socket communication
    # ------------------------------------------------------------------

    def _kokoro_request(self, request: dict, timeout: float = 30.0) -> dict:
        """Send a request to the Kokoro daemon via AF_UNIX socket.

        """
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(KOKORO_DAEMON_SOCK)
            sock.sendall(json.dumps(request).encode())
            sock.shutdown(socket.SHUT_WR)
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        return json.loads(data)

    # ------------------------------------------------------------------
    # Private: queue management
    # ------------------------------------------------------------------

    def _write_workspace_sidecar(self, wav_path: str) -> None:
        """Write .workspace sidecar next to WAV file if workspace is known."""
        if not self._workspace:
            return
        from heyvox.herald.workspace_label import write_switch_sidecar
        write_switch_sidecar(
            wav_path, self._workspace, self._workspace_id, self._session_id, self._cwd,
            self._provider,
        )

    # ------------------------------------------------------------------
    # Private: state readers
    # ------------------------------------------------------------------

    def _read_verbosity(self) -> str:
        """Read verbosity level from shared state file (thin wrapper).

        Delegates to heyvox.herald.tts_helpers.get_verbosity so worker.py
        and watcher.py read identical values with identical fallback rules.
        """
        return _shared_get_verbosity()

    def _read_mode(self) -> str:
        """Read herald mode from shared state file."""
        try:
            from heyvox.constants import HERALD_MODE_FILE
            return Path(HERALD_MODE_FILE).read_text().strip() or "narrate"
        except (FileNotFoundError, ImportError):
            return "narrate"


# ---------------------------------------------------------------------------
# Module __main__ entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # Entry point for hook shims: python3 -m heyvox.herald.worker [raw_file]
    worker = HeraldWorker()

    raw_file = None
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        raw_file = sys.argv[1]
        raw = Path(raw_file).read_text()
    else:
        raw = sys.stdin.read()

    hook_type = os.environ.get("HERALD_HOOK_TYPE", "response")
    success = worker.process_response(raw, hook_type=hook_type)

    # Clean up temp file created by async hook shims
    if raw_file and raw_file.startswith("/tmp/herald-hook."):
        try:
            os.unlink(raw_file)
        except OSError:
            pass

    sys.exit(0 if success else 1)
