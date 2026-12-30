"""
Pydantic-based configuration system for heyvox.

Loads from ~/Library/Application Support/heyvox/config.yaml on macOS (via platformdirs).
All fields have sensible defaults so a config file is optional.
Invalid configs produce actionable pydantic v2 error messages.

Requirement: CONF-01, CONF-02, CONF-03, CONF-04
"""

import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Literal

import yaml
from platformdirs import user_config_dir, user_data_dir
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator, ValidationError
from heyvox.constants import LOG_FILE_DEFAULT


# ---------------------------------------------------------------------------
# Config file location
# ---------------------------------------------------------------------------
# Prefer ~/.config/heyvox/ (XDG standard, documented path) over
# ~/Library/Application Support/heyvox/ (macOS-native via platformdirs).
# This avoids the split-brain where users edit ~/.config/ but the code reads
# ~/Library/Application Support/.

_XDG_CONFIG_DIR = Path.home() / ".config" / "heyvox"
_PLATFORM_CONFIG_DIR = Path(user_config_dir("heyvox"))

if (_XDG_CONFIG_DIR / "config.yaml").exists():
    CONFIG_DIR = _XDG_CONFIG_DIR
else:
    CONFIG_DIR = _PLATFORM_CONFIG_DIR

CONFIG_FILE = CONFIG_DIR / "config.yaml"


# ---------------------------------------------------------------------------
# Nested config models
# ---------------------------------------------------------------------------

class WakeWordConfig(BaseModel):
    """Wake word model names for start and stop triggers."""
    # Default ships with hey_jarvis_v0.1 (bundled with openwakeword) so a fresh
    # pip install works out-of-the-box on any voice. Switch to "hey_vox" once the
    # general-purpose model ships (see docs/wakeword-training.md). DEF-159.
    start: str = "hey_jarvis_v0.1"
    stop: str = ""  # Empty = use same as start
    # Additional fallback wake words. Empty by default — do NOT add "hey_vox"
    # until ~/.config/heyvox/models/hey_vox.onnx exists, or openwakeword raises
    # ValueError on the unknown model name (DEF-159).
    also_load: list[str] = []
    model_thresholds: dict[str, float] = {}  # Per-model threshold overrides (e.g. hey_vox: 0.95)
    models_dir: str = ""  # Custom models directory (empty = use default locations)
    # Hard negative mining: passively save audio clips that contain speech but
    # are NOT the wake word, for use as training negatives.
    collect_negatives: bool = False  # Enable passive negative collection
    negatives_dir: str = ""  # Empty = ~/.config/heyvox/negatives/
    negatives_max_clips: int = 1000  # Cap on disk (oldest pruned)
    negatives_score_range: list[float] = [0.1, 0.7]  # Only save clips scoring in this range
    negatives_interval_secs: float = 10.0  # Min seconds between saves (avoid flooding)

    @model_validator(mode="after")
    def set_stop_default(self) -> "WakeWordConfig":
        if not self.stop:
            self.stop = self.start
        return self


def _default_stt_engine() -> str:
    """Default STT engine: MLX Whisper on Apple Silicon, sherpa-onnx elsewhere.

    MLX requires arm64 — defaulting Intel Macs to sherpa avoids a 120s hang
    per dictation when mlx-whisper can't load (DEF-175).
    """
    import platform
    return "mlx" if platform.machine() == "arm64" else "sherpa"


def _default_parakeet_dir() -> str:
    return str(Path(user_data_dir("heyvox")) / "models" / "parakeet-tdt-0.6b-v3-int8")


class STTLocalConfig(BaseModel):
    """Local STT engine configuration (MLX Whisper, sherpa-onnx Whisper, Parakeet or Cohere)."""
    engine: str = Field(default_factory=_default_stt_engine)  # mlx | sherpa | parakeet | cohere
    mlx_model: str = "mlx-community/whisper-small-mlx"
    model_dir: str = "models/sherpa-onnx-whisper-small"
    language: str = ""
    threads: int = 4
    initial_prompt: str = ""   # rendered glossary from `heyvox learn-vocab` (Phase 16)
    unload_secs: float = 300.0  # idle seconds before the mlx or cohere model is unloaded
    # engine "parakeet": sherpa-onnx export of NVIDIA Parakeet TDT 0.6B v3
    # (encoder/decoder/joiner .int8.onnx + tokens.txt). Multilingual, no language
    # setting; the glossary becomes hotwords.
    parakeet_dir: str = Field(default_factory=_default_parakeet_dir)
    # Re-run with mlx_model when Parakeet returns nothing for real audio
    # (seen once in 23 real dictations, 2026-10-16). Needs mlx-whisper.
    parakeet_fallback: bool = True
    # engine "cohere": Cohere Transcribe 2 (2B) in its own process, install once:
    # python -m heyvox.audio.cohere prepare. mlx_model is its fallback.


class STTConfig(BaseModel):
    """Speech-to-text backend selection and configuration."""
    backend: str = "local"
    local: STTLocalConfig = STTLocalConfig()


class MediaPlayerConfig(BaseModel):
    """Scriptable native media player that can be paused/resumed during TTS and recording.

    macOS 15.4+ reportedly withholds MediaRemote now-playing data from unentitled
    processes, so ``nowplaying-cli`` sees nothing (DEF-264). Players with an
    AppleScript dictionary are driven directly instead. All app-specific
    behavior lives here — media.py has no per-app branches. Users add players
    (or switch a shipped one off with ``enabled: false``) under
    ``tts.media_players`` in config.yaml:

        tts:
          media_players:
            - name: VLC
              enabled: false
            - name: MyPlayer
              bundle_id: com.example.myplayer
              is_playing: playing
              pause: pause
              resume: play

    The three fields are AppleScript fragments evaluated inside
    ``tell application id "<bundle_id>"``. ``is_playing`` must yield a boolean.
    ``pause`` is only run after ``is_playing`` returned true, ``resume`` only
    if ``is_playing`` is false again (so a toggle command is safe).
    """
    name: str
    bundle_id: str = ""
    is_playing: str = "playing"
    pause: str = "pause"
    resume: str = "play"
    enabled: bool = True


_DEFAULT_MEDIA_PLAYERS: list[dict] = [
    # VLC's "play" toggles play/pause; "playing" is a read-only property.
    {"name": "VLC", "bundle_id": "org.videolan.vlc",
     "is_playing": "playing", "pause": "play", "resume": "play"},
    {"name": "QuickTime Player", "bundle_id": "com.apple.QuickTimePlayerX",
     "is_playing": "playing of document 1",
     "pause": "pause document 1", "resume": "play document 1"},
    {"name": "Music", "bundle_id": "com.apple.Music",
     "is_playing": "player state is playing", "pause": "pause", "resume": "play"},
    {"name": "Spotify", "bundle_id": "com.spotify.client",
     "is_playing": "player state is playing", "pause": "pause", "resume": "play"},
]


class TTSConfig(BaseModel):
    """TTS engine configuration for native Kokoro-based TTS output.

    Phase 3 enables native TTS by default (enabled=True). Voice, speed,
    verbosity, volume boost, and audio ducking are all configurable.

    script_path is kept for backward compatibility but deprecated — Phase 1
    used it as a bridge to an external bash script. Native Kokoro TTS
    (Phase 3) does not use it.

    Requirement: DECP-05, TTS-04, AUDIO-12
    """
    enabled: bool = True  # Phase 3: native Kokoro TTS is enabled by default

    # TTS engine: "kokoro" (high quality, ~400MB RAM, Metal GPU) or
    # "piper" (lighter, ~80MB RAM, CPU only, less natural)
    engine: str = "kokoro"

    # Voice name — engine-specific.
    # Kokoro: af_heart, af_sarah, af_nova, af_sky, etc.
    # Piper: en_US-lessac-high, en_US-ljspeech-high, en_US-ryan-high, etc.
    voice: str = "af_heart"

    # Playback speed multiplier (1.0 = normal)
    speed: float = 1.0

    # Verbosity level: full | short | skip
    # Controls how much of each message is spoken.
    verbosity: str = "full"

    # TTS style: controls how Claude formulates spoken output.
    # detailed  — explain what happened and why, 3-5 sentences
    # concise   — key takeaway only, 1-2 sentences
    # technical — include function names, error details, diffs
    # casual    — conversational, like a coworker chatting
    style: str = "detailed"

    # Added to system volume before TTS playback (0-100 points, capped at 100)
    # Requirement: AUDIO-12
    volume_boost: int = 10

    # Reduce system volume to this percentage of original during TTS playback.
    # 0 = mute other sounds, 100 = no ducking, 60 = reduce to 60% of original.
    # Requirement: TTS-04
    ducking_percent: int = 60

    # Minimum TTS playback volume floor [0.0, 1.0]. If the output volume is
    # below it when Herald starts speaking, Herald raises it to the floor and
    # puts it back afterwards (unless you moved the slider in between); at or
    # above the floor Herald never touches the volume. Set to 0.0 to fully
    # respect the user's slider.
    min_volume: float = 0.10

    # Pause system media (YouTube, Spotify, etc.) during TTS playback.
    # Uses macOS MediaRemote to send explicit pause/play commands.
    pause_media: bool = False

    # Scriptable native players (VLC, QuickTime, Music, ...) paused via
    # AppleScript when pause_media is on. Shipped defaults are merged in by
    # name; a user entry with the same name overrides or disables (enabled:
    # false) the default. See MediaPlayerConfig.
    media_players: list[MediaPlayerConfig] = []

    # Kokoro daemon lifecycle. Lower values free MLX/Metal memory sooner after
    # speech bursts; env KOKORO_IDLE_TIMEOUT still wins for ad-hoc overrides.
    kokoro_idle_timeout: int = 120

    # Allowed output languages.
    #   "auto"           — detect + route freely (default; includes Qwen3 for DE etc.)
    #   ["en-us"]        — English only; foreign text gets demoted to en-us voice
    #   ["en-us", "de"]  — bilingual; German routes to Qwen3, others demoted
    # Any lang not in the list is demoted to the first entry (or en-us fallback).
    # Env override: HEYVOX_TTS_LANGS="en-us,de"
    languages: list[str] | str = "auto"

    # Language agents are asked to write their <tts> blocks in ("en" | "de").
    # Surfaced to agents via voice_status()'s style_instruction and the
    # `heyvox tts-language` command (for session-start hooks). "de" also
    # allows German output regardless of `languages`, so switching the spoken
    # language is this one line.
    reply_language: str = "en"

    # Engine for German speech:
    #   "qwen"   — Qwen3-TTS daemon (separate process, ~650 MB, slower)
    #   "kikiri" — Kokoro with kikiri German weights (Apache-2.0), runs inside
    #              the Kokoro daemon on Metal; one speaker per model
    #   "zonos"  — ZONOS3-Mini female voices (Apache-2.0) in Zyphra's own MLX
    #              server; install once: python -m heyvox.herald.zonos prepare
    german_engine: str = "qwen"
    # ZONOS voice: "clara" (synthetic, shipped) | "liesel" (Zyphra preset)
    zonos_voice: str = "clara"
    # Playback speed for ZONOS, pitch unchanged (1.0 = as generated).
    zonos_speed: float = Field(default=1.15, ge=0.8, le=1.5)
    # Idle seconds before the ZONOS server exits and frees its memory.
    zonos_idle_timeout: int = 600
    # kikiri speaker model: "martin" | "victoria"
    kikiri_voice: str = "martin"
    # Playback speed for kikiri (English Kokoro voices run at 1.2, which
    # rushes German).
    kikiri_speed: float = 1.0

    # Voice overrides — when set, replace the mood-based voice selection.
    # None (default) → mood → voice mapping picks (af_sarah/af_heart/af_nova/af_sky
    # for Kokoro; Serena/Vivian/Aura/Aria for Qwen3).
    voice_override: str | None = None        # Kokoro (English + 8 other langs)
    qwen_voice_override: str | None = None   # Qwen3 (German etc.)

    # Workspace announcement — speak the workspace name before each TTS
    # block (e.g. "Seattle: done with the fix."). The label comes from
    # heyvox.herald.workspace_label.get_workspace_label() which resolves
    # in this order:
    #   1. HEYVOX_WORKSPACE_LABEL env var (ad-hoc override)
    #   2. workspace_labels[<directory_name>] (per-workspace short name)
    #   3. pr_title from the workspace-aware app's DB (what's shown on the
    #      left in Conductor's sidebar)
    #   4. raw directory_name
    announce_workspace: bool = True

    # Skip the prepend for very short speech, where doubling playback
    # length is more annoying than the workspace cue is useful. 0 = always
    # prepend whenever a label is available.
    announce_min_chars: int = 0

    # Per-workspace label overrides. Keyed by the workspace's
    # ``directory_name`` (same string Herald writes into .workspace
    # sidecars), value is the short label to speak instead of the
    # auto-detected pr_title. Example:
    #   workspace_labels:
    #     vox-v2/seattle: "vox"
    #     geminicap-billing-2026-q2: "billing"
    workspace_labels: dict[str, str] = {}

    # Prepend the project ("AI Project Assistant, Plausibility check") to
    # DB-derived labels; skipped when the label already shares a word with
    # it. project_labels maps a repo name to a custom spoken project name
    # ("" = never prepend for that repo), e.g. {"personal-todos": ""}.
    announce_project: bool = True
    project_labels: dict[str, str] = {}

    # DEPRECATED: Path to external TTS control script (Phase 1 bridge).
    # No longer used by the native TTS engine. Kept for backward compatibility.
    script_path: str | None = None

    @field_validator("verbosity")
    @classmethod
    def validate_verbosity(cls, v: str) -> str:
        # "summary" is deprecated — it always behaved identically to "full".
        # Accept it for backward compat but normalize it away so it disappears
        # from the visible config surface.
        if v == "summary":
            return "full"
        valid = {"full", "short", "skip"}
        if v not in valid:
            raise ValueError(f"verbosity must be one of {valid}, got '{v}'")
        return v

    @field_validator("engine")
    @classmethod
    def validate_engine(cls, v: str) -> str:
        valid = {"kokoro", "piper"}
        if v not in valid:
            raise ValueError(f"engine must be one of {valid}, got '{v}'")
        return v

    @field_validator("reply_language")
    @classmethod
    def validate_reply_language(cls, v: str) -> str:
        valid = {"en", "de"}
        if v not in valid:
            raise ValueError(f"reply_language must be one of {valid}, got '{v}'")
        return v

    @field_validator("german_engine")
    @classmethod
    def validate_german_engine(cls, v: str) -> str:
        valid = {"qwen", "kikiri", "zonos"}
        if v not in valid:
            raise ValueError(f"german_engine must be one of {valid}, got '{v}'")
        return v

    @field_validator("zonos_voice")
    @classmethod
    def validate_zonos_voice(cls, v: str) -> str:
        valid = {"clara", "liesel"}
        if v not in valid:
            raise ValueError(f"zonos_voice must be one of {valid}, got '{v}'")
        return v

    @field_validator("kikiri_voice")
    @classmethod
    def validate_kikiri_voice(cls, v: str) -> str:
        valid = {"martin", "victoria"}
        if v not in valid:
            raise ValueError(f"kikiri_voice must be one of {valid}, got '{v}'")
        return v

    @field_validator("style")
    @classmethod
    def validate_style(cls, v: str) -> str:
        valid = {"detailed", "concise", "technical", "casual", "briefing"}
        if v not in valid:
            raise ValueError(f"style must be one of {valid}, got '{v}'")
        return v

    @field_validator("ducking_percent")
    @classmethod
    def validate_ducking_percent(cls, v: int) -> int:
        return max(0, min(100, v))

    @field_validator("min_volume")
    @classmethod
    def validate_min_volume(cls, v: float) -> float:
        return max(0.0, min(1.0, v))

    @field_validator("script_path")
    @classmethod
    def validate_script_path(cls, v: str | None) -> str | None:
        if v is not None and not Path(v).exists():
            raise ValueError(
                f"TTS script not found: {v}. "
                f"Set tts.script_path in config or set tts.enabled: false"
            )
        return v

    @model_validator(mode="after")
    def merge_default_media_players(self) -> "TTSConfig":
        """Append shipped players the user did not override by name."""
        user_names = {p.name.lower() for p in self.media_players}
        for default in _DEFAULT_MEDIA_PLAYERS:
            if default["name"].lower() not in user_names:
                self.media_players.append(MediaPlayerConfig(**default))
        return self


class WorkspaceSwitchConfig(BaseModel):
    """What Herald does with the workspace a TTS message came from.

    mode:
      * "jump_key" (default) — nothing happens on its own. Every new
        (non-continuation) message replaces the jump target; a clean
        double-tap of `jump_key` brings the app, workspace and chat tab of the
        last announced message to the front. The target stays valid until the
        next announcement; Escape only stops the audio. Not switching on its
        own also keeps the app's own "unread/done" markers for that session
        until the user actually goes there.
      * "countdown" — the former behaviour: announce (visual alert + sound
        cue), wait `countdown_secs`, then switch unless `cancel_key` was
        pressed. Only while the workspace-aware app is frontmost.
      * "off" — never switch.

    The countdown replaced the former hold-queue behaviour (DEF-100/094),
    which hid cross-workspace messages until the user went idle.
    """
    mode: str = "jump_key"
    # Device-specific modifier (heyvox.input.ptt._DEVICE_MODIFIER_BITS), so
    # left and right keys are told apart. Unrecognized disables the jump key.
    jump_key: str = "left_ctrl"
    jump_double_tap_secs: float = 0.35
    countdown_secs: float = 2.5
    # Which key cancels a pending switch (countdown mode). Looked up the same
    # way as push_to_talk.key — an unrecognized name just disables this
    # feature rather than failing config load.
    cancel_key: str = "right_ctrl"

    @field_validator("mode")
    @classmethod
    def _known_mode(cls, v: str) -> str:
        v = (v or "").strip().lower()
        if v not in ("jump_key", "countdown", "off"):
            raise ValueError("workspace_switch.mode must be jump_key, countdown or off")
        return v


class PageRuleConfig(BaseModel):
    """A web page in a browser where hands-free dictation is also sent.

    Lets a browser profile stay on "insert only" (enter_count 0) while single
    pages submit. Applies only to multi-line fields: single-line inputs on the
    same page are searches, names or one of several answers.
    """
    # Scheme, host, port and path must match exactly; query and fragment are ignored.
    url: str

    # Number of Return presses after pasting on this page.
    enter_count: int = 1

    # "cmd" sends Cmd+Return, for pages where plain Return is a line break.
    enter_modifier: Literal["", "cmd"] = ""


class AppProfileConfig(BaseModel):
    """Per-application behavior profile for text injection.

    HeyVox is a generic voice layer that works with ANY app. All app-specific
    behavior (focus shortcuts, enter counts, workspace detection) is defined
    here — never hardcoded in logic branches.

    Users can add profiles for any app in their config.yaml:

        app_profiles:
          - name: Conductor
            focus_shortcut: l
            enter_count: 1
            is_electron: true
            has_workspace_detection: true
            workspace_provider: conductor
            workspace_db: ~/Library/Application Support/com.conductor.app/conductor.db
          - name: Cursor
            focus_shortcut: l
            enter_count: 1
            is_electron: true

    Requirement: INPT-06 (app profile system)
    """
    # Application name as reported by macOS (NSRunningApplication.localizedName)
    name: str

    # Keyboard shortcut key (single letter) sent with Cmd to focus input field.
    # Empty = no focus shortcut available for this app.
    focus_shortcut: str = ""

    # Number of Enter presses after pasting (auto-send). 0 = don't auto-send.
    enter_count: int = 2

    # Whether this is an Electron/Tauri app (affects AX tree traversal).
    is_electron: bool = False

    # Delay (seconds) after activating before pasting — Electron apps need more.
    settle_delay: float = 0.3

    # Delay (seconds) between Cmd+V paste and first Enter keystroke.
    # Electron/Tauri apps may need more under CPU pressure for paste to propagate.
    # Terminal apps process paste synchronously and need near-zero delay.
    enter_delay: float = 0.05

    # Whether this app supports workspace/tab detection via AX tree + DB.
    has_workspace_detection: bool = False

    # Name of the WorkspaceProvider (heyvox.adapters registry) that detects
    # and resolves this app's workspaces. Empty = no workspace management.
    # Legacy bridge: profiles that only set has_workspace_detection=True get
    # "conductor" filled in by the validator below (pre-provider configs).
    workspace_provider: str = ""

    # Path to the app's SQLite DB for workspace name resolution.
    # Only used when has_workspace_detection is True.
    workspace_db: str = ""

    # Whether this app supports post-paste AXValue verification (Plan 15-05).
    # Off for Terminal/iTerm2 (TTY content readback isn't via AX). Default True.
    # Requirement: PASTE-15-R7
    supports_ax_verify: bool = True

    # DEF-192: enable the AX value-paste fast path (focus shortcut + direct
    # AXValue set + CGEvent Enter, ~8x faster than osascript Cmd+V) for this
    # app. Requires a workspace-managed lock (workspace_id) and read-back
    # verification guards every set. Validated on Conductor; off by default
    # until proven per app. Supersedes the global injection.ax_conductor.
    ax_value_paste: bool = False

    # Whether the Conductor adapter (or future analog) can enrich the lock with
    # a workspace+session ID at capture time. Currently only Conductor sets this.
    # Requirement: PASTE-15-R3
    has_session_detection: bool = False

    # Delay (seconds) between paste keystroke and AXValue readback for verification.
    # Conductor (Tauri web view) needs slightly more for AXValue commit to land.
    # Requirement: PASTE-15-R7
    ax_settle_before_verify: float = 0.1

    # Multi-monitor fix: when `focused_was_text_field=False` at capture (because
    # the mouse-target app was visible on another monitor but not the OS-level
    # frontmost — Chrome on monitor 1, Slack on monitor 2 etc.) AND this profile
    # has no focus_shortcut, try NSRunningApplication.activate() + re-query AX
    # before fail-closed. Useful for apps that auto-focus their composer on
    # activation (Slack) but lack a deterministic focus keystroke.
    activate_on_mismatch: bool = False

    # Browsers: pages where hands-free dictation is sent, overriding enter_count.
    # Not used by profiles with a focus_shortcut.
    pages: list[PageRuleConfig] = []

    @model_validator(mode="after")
    def _legacy_workspace_provider(self):
        # Pre-provider configs declared workspace detection with
        # has_workspace_detection alone, and the only implementation was the
        # Conductor one — map them onto the named provider so existing user
        # configs keep working unchanged.
        if self.has_workspace_detection and not self.workspace_provider:
            self.workspace_provider = "conductor"
        return self


# Built-in profiles for common apps. Users can override or add more via config.
_DEFAULT_APP_PROFILES: list[dict] = [
    {
        "name": "Conductor",
        "focus_shortcut": "l",
        "enter_count": 1,
        "is_electron": True,
        "settle_delay": 0.3,
        "enter_delay": 0.15,
        "has_workspace_detection": True,
        "workspace_provider": "conductor",
        "workspace_db": "~/Library/Application Support/com.conductor.app/conductor.db",
        "has_session_detection": True,
        "ax_settle_before_verify": 0.15,
    },
    {
        "name": "Cursor",
        "focus_shortcut": "l",
        "enter_count": 1,
        "is_electron": True,
        "settle_delay": 0.3,
        "enter_delay": 0.15,
    },
    {
        "name": "Claude",
        "focus_shortcut": "",
        "enter_count": 2,
        "is_electron": False,
    },
    {
        "name": "Terminal",
        "focus_shortcut": "",
        "enter_count": 1,
        "is_electron": False,
        "supports_ax_verify": False,
    },
    {
        "name": "iTerm2",
        "focus_shortcut": "",
        "enter_count": 1,
        "is_electron": False,
        "supports_ax_verify": False,
    },
    {
        # Slack has no clean focus shortcut for the composer (Cmd+K opens the
        # quick switcher, not the composer). It auto-focuses the active
        # channel's composer when the app becomes frontmost, so the
        # activate_on_mismatch path is the recovery route for the multi-monitor
        # case where Slack is visible on another monitor but Chrome (etc.) is
        # the OS-level frontmost.
        "name": "Slack",
        "focus_shortcut": "",
        "enter_count": 1,
        "is_electron": True,
        "settle_delay": 0.3,
        "enter_delay": 0.15,
        "activate_on_mismatch": True,
    },
    {
        # Orca (com.stablyai.orca, Electron). No focus shortcut: it restores
        # focus to its last composer/terminal on activation. Chromium only
        # exposes the focused element for the ACTIVE app, so with the mouse
        # over Orca and another app frontmost, capture sees no text field —
        # activate_on_mismatch recovers by activating Orca and re-querying.
        "name": "Orca",
        "focus_shortcut": "",
        "enter_count": 1,
        "is_electron": True,
        "settle_delay": 0.3,
        "enter_delay": 0.15,
        "activate_on_mismatch": True,
        # Workspaces via the Orca CLI (heyvox.adapters.orca): voice workspace
        # switching + spoken workspace names. No DB, no session ids.
        "has_workspace_detection": True,
        "workspace_provider": "orca",
        # AX insert into the Tiptap composer is verified (DEF-258/259: async
        # set + placeholder handled in _ax_inject_text); without the flag the
        # workspace_id from the provider forces the slow osascript path (DEF-267).
        "ax_value_paste": True,
    },
]


class PushToTalkConfig(BaseModel):
    """Push-to-talk key binding configuration."""
    enabled: bool = True
    key: str = "fn"

    # Double-tap → hands-free (continuous) recording.
    # A quick double-tap of the PTT key starts a recording that runs until
    # silence / stop wake word / Escape — exactly like a wake-word trigger,
    # but with NO spoken wake word (so no start/end audio trim). A single tap
    # while it runs toggles it off. A plain hold remains classic push-to-talk.
    double_tap_handsfree: bool = True
    # Max press duration (seconds) that still counts as a "tap" rather than a
    # hold. Also the delay before a held key is promoted to push-to-talk — kept
    # short so the latency is imperceptible; the idle pre-roll buffer back-fills
    # any speech spoken during this window so no words are lost.
    tap_max_secs: float = 0.2
    # Max gap (seconds) between the two taps for them to register as a
    # double-tap. Longer than this and the first tap is treated as a no-op.
    double_tap_secs: float = 0.35


class AudioConfig(BaseModel):
    """Audio stream parameters (must match openwakeword requirements)."""
    sample_rate: int = 16000
    chunk_size: int = 1280

    # DEF-148: hold a silent OUTPUT stream open while the default output is a
    # USB device, so USB power-saving headsets (G535 over Lightspeed) don't park
    # the audio path and swallow the cold-start of short cues. No-op on built-in
    # speakers / Bluetooth / virtual outputs (the delay doesn't occur there), so
    # it's safe to leave on. Disable if the suppressed idle deep-sleep costs too
    # much battery on a wireless headset.
    output_keepalive: bool = True


class InjectionConfig(BaseModel):
    """Per-app focus settle delays and retry parameters for paste injection.

    Requirement: PASTE-02, PASTE-03
    """
    focus_settle_secs: float = 0.1
    max_retries: int = 2
    app_delays: dict[str, float] = {
        "Conductor": 0.3,
        "Cursor": 0.15,
        "Windsurf": 0.15,
        "Visual Studio Code": 0.15,
        "iTerm2": 0.03,
        "Terminal": 0.03,
    }
    # DEF-192: enable the mouse-independent AX value-paste fast path for
    # workspace-managed Electron apps — sets the value via Accessibility +
    # in-process CGEvent keystrokes instead of the osascript Cmd+V path
    # (~1036ms → ~130ms, validated on Conductor).
    # DEPRECATED (global switch): prefer the per-app profile flag
    # `ax_value_paste`. Kept working so existing configs don't regress; the
    # HEYVOX_AX_CONDUCTOR env var OR-overrides both for quick testing.
    ax_conductor: bool = False


class EchoSuppressionConfig(BaseModel):
    """Echo suppression configuration.

    When enabled and no headset is detected, the wake word detector is
    silenced while the TTS_PLAYING_FLAG file is present (written by the TTS
    process). This prevents the mic from picking up TTS output through
    speakers and triggering a false wake word detection.

    Requirement: AUDIO-09, AUDIO-10, ECHO-01 through ECHO-06
    """
    enabled: bool = True

    # ECHO-02: Wake word threshold multiplier in speaker mode (no headset).
    speaker_threshold_multiplier: float = 1.4

    # ECHO-03: Enable STT echo filtering (strip recently spoken TTS from transcription).
    stt_echo_filter: bool = True

    # ECHO-05: Enable WebRTC AEC via livekit (requires livekit package).
    aec_enabled: bool = False

    # ECHO-06: AEC stream delay in ms (built-in speakers ~50ms).
    aec_delay_ms: int = 50

    # D-11: Force echo suppression off (bypass speaker mode suppression).
    # When True, wake word detection continues during TTS even without a headset.
    force_disabled: bool = False


class MicProfileEntryConfig(BaseModel):
    """Per-device mic profile override.

    All fields are optional — missing fields fall back to the global config default.
    Use in config.yaml under ``mic_profiles:`` keyed by partial device name.

    Example::

        mic_profiles:
          G435:
            silence_threshold: 300
            echo_safe: true

    Requirement: AUDIO-01, D-02
    """
    noise_floor: int | None = None
    silence_threshold: int | None = None
    buffer_size: int | None = None
    cooldown_tier: int | None = None
    sample_rate: int | None = None
    chunk_size: int | None = None
    gain: float | None = None
    voice_isolation_mode: bool | None = None
    # DEF-101: per-mic minimum dBFS for the energy gate that rejects "too
    # quiet" recordings. Hardcoded global default is -48 in recording.py;
    # BT headsets / USB-C dongles / internal mics differ widely. Override
    # here to make the gate fit the device's actual noise floor.
    min_audio_dbfs: float | None = None
    echo_safe: bool | None = None

    model_config = ConfigDict(extra="ignore")


# ---------------------------------------------------------------------------
# Root config model
# ---------------------------------------------------------------------------

class TelemetryConfig(BaseModel):
    """Anonymous telemetry — opt-in, default OFF.

    What's sent (only when enabled):
    * App version, macOS version, Mac model.
    * Counter deltas: USER_EFFORT, NEAR_MISS, WAKE_VAD_DROP, MIC_ZOMBIE,
      KOKORO_RESTART (numbers only, no log content).
    * Anonymous random UUID stored at ``~/.config/heyvox/telemetry-id``.

    What is NOT sent:
    * Audio samples, transcripts, file paths, config contents, workspace names.

    See ``docs/telemetry.md`` for the full field list.
    """
    # Master switch. Default off; flipped on via setup wizard or HUD menu.
    enabled: bool = False

    # POST endpoint for batched events. Server may not exist yet; the sender
    # tolerates connection failures and keeps queued events on disk.
    endpoint: str = "https://heyvox.dev/telemetry/v1/events"

    # Batch cadence — minimum seconds between upload attempts.
    batch_secs: int = 3600

    # Hard ceiling on a single batch payload to avoid runaway growth.
    max_batch_kb: int = 100


class MemoryConfig(BaseModel):
    """System RAM-pressure monitoring → menu-bar banner.

    Distinct from the self-RSS watchdog in main.py (which restarts heyvox when
    its OWN process balloons). This watches the WHOLE machine and only shows a
    banner: system RAM pressure is what forces MLX Whisper to cold-reload
    (force-unload at RSS>1500MB under swap), which silently slows STT. Surfaced
    via HUDSurface — ⚠️ at warn, ❌ at critical, full text on hover. Read-only,
    no restart side-effect. See heyvox/ram_pressure.py.
    """
    # Master switch. Default ON — it is read-only monitoring, no side-effects.
    monitor_system_ram: bool = True

    # Free system RAM (MB) below which a ⚠️ warn banner shows. Also fires on the
    # macOS pressure level (kern.memorystatus_vm_pressure_level >= 2) regardless.
    system_ram_warn_mb: int = 2048

    # Free system RAM (MB) below which a ❌ critical banner shows (or pressure
    # level >= 4).
    system_ram_critical_mb: int = 1024


class VocabLearnerConfig(BaseModel):
    """Offline vocabulary glossary extractor for STT initial_prompt biasing (Phase 16).

    Opt-in, off the hot path. When `enabled` is False (the default) NO transcript text is
    ever sent to any subprocess or network — the learner is a no-op. The extraction call
    (Haiku via the Max subscription, or the anthropic API-key path for OSS users) only runs
    when the user explicitly flips `enabled` on.
    """
    enabled: bool = False                       # opt-in — MUST default closed (privacy)
    provider: str = "subscription"              # "subscription" (claude CLI) | "api" (ANTHROPIC_API_KEY)
    model: str = "claude-haiku-4-5"
    max_terms: int = 30                         # cap on terms entering initial_prompt
    min_frequency: int = 2                      # corpus-frequency gate (drop one-off junk)
    min_confidence: float = 0.6                 # confidence gate (drop low-conf hallucinations)
    seeds: list[str] = [                        # private terms no model can infer (guardrail layer 2)
        "ngrid", "HeyVox", "Conductor", "Kokoro",
        "Hush", "Herald", "Quartz", "Geminicap",
        "MLX", "sherpa-onnx",
    ]

    model_config = ConfigDict(extra="ignore")


class HeyvoxConfig(BaseModel):
    """Root configuration model for the heyvox voice layer.

    All fields have defaults — a config file is completely optional.
    Install and run with zero configuration.

    Requirement: CONF-01
    """
    wake_words: WakeWordConfig = WakeWordConfig()
    threshold: float = 0.5
    cooldown_secs: float = 2.0
    min_recording_secs: float = 1.5
    silence_timeout_secs: float = 2.0
    silence_threshold: int = 200
    max_recording_secs: float = 300.0

    # Target app to focus before typing — empty = paste into whatever is focused
    # Requirement: DECP-01 (decoupling: no hardcoded app default)
    target_app: str = ""

    # Target behavior: how transcribed text reaches the AI agent
    # Requirement: INPT-03, INPT-05
    target_mode: str = "always-focused"  # always-focused | pinned-app | last-agent
    agents: list[str] = ["Claude", "Cursor", "Terminal", "iTerm2"]  # App names for last-agent tracking

    enter_count: int = 1
    transcription_prefix: str = ""

    stt: STTConfig = STTConfig()
    vocab_learner: VocabLearnerConfig = VocabLearnerConfig()
    tts: TTSConfig = TTSConfig()
    workspace_switch: WorkspaceSwitchConfig = WorkspaceSwitchConfig()
    push_to_talk: PushToTalkConfig = PushToTalkConfig()
    audio: AudioConfig = AudioConfig()
    echo_suppression: EchoSuppressionConfig = EchoSuppressionConfig()
    injection: InjectionConfig = InjectionConfig()

    # Per-device mic profiles — keyed by partial device name (case-insensitive).
    # Values override global silence_threshold, sample_rate, etc. for specific mics.
    # Auto-calibration data is merged in at runtime from ~/.cache/heyvox/mic-profiles.json.
    # Requirement: AUDIO-01, D-02
    mic_profiles: dict[str, MicProfileEntryConfig] = {}

    # Per-app behavior profiles — replaces all hardcoded app logic.
    # Requirement: INPT-06 (app profile system)
    app_profiles: list[AppProfileConfig] = []

    # HUD overlay — floating pill with waveform and state indicator
    hud_enabled: bool = True
    # Show only the menu bar icon (no floating pill)
    hud_menu_bar_only: bool = False

    mic_priority: list[str] = ["MacBook Pro Microphone"]

    # Device name substrings that must never be auto-selected as mic input or
    # offered as a speaker output choice. Virtual/loopback devices (BlackHole,
    # Microsoft Teams' virtual audio driver) can carry real signal — so a
    # level probe alone won't reject them — but they're not a real
    # microphone/speaker a user would ever want auto-selected.
    excluded_devices: list[str] = ["BlackHole", "Microsoft Teams"]

    # Path to cues directory — empty = auto-detect from package location
    cues_dir: str = ""

    log_file: str = LOG_FILE_DEFAULT
    log_max_bytes: int = 1_000_000

    # Anonymous telemetry — opt-in (see TelemetryConfig docstring)
    telemetry: TelemetryConfig = TelemetryConfig()

    # System RAM-pressure monitoring → menu-bar banner (see MemoryConfig)
    memory: MemoryConfig = MemoryConfig()

    @field_validator("target_mode")
    @classmethod
    def validate_target_mode(cls, v: str) -> str:
        valid = {"always-focused", "pinned-app", "last-agent"}
        if v not in valid:
            raise ValueError(f"target_mode must be one of {valid}, got '{v}'")
        return v

    @model_validator(mode="after")
    def merge_default_profiles(self) -> "HeyvoxConfig":
        """Merge built-in app profiles with user-defined ones.

        User profiles override built-in profiles with the same name (case-insensitive).
        Built-in profiles not overridden by the user are appended.
        """
        user_names = {p.name.lower() for p in self.app_profiles}
        for default in _DEFAULT_APP_PROFILES:
            if default["name"].lower() not in user_names:
                self.app_profiles.append(AppProfileConfig(**default))
        return self

    @model_validator(mode="after")
    def warn_ptt_cancel_key_collision(self) -> "HeyvoxConfig":
        """Warn if push_to_talk.key and workspace_switch.cancel_key are the same.

        Not fatal — ptt.py itself disables the cancel-key branch when this
        happens (same graceful-degradation contract as an unrecognized key
        name) — but a silent double-binding would be confusing, so surface it
        at config-load time too.
        """
        if (self.push_to_talk.enabled
                and self.push_to_talk.key.lower() == self.workspace_switch.cancel_key.lower()):
            try:
                print(
                    f"WARNING: push_to_talk.key and workspace_switch.cancel_key "
                    f"are both '{self.push_to_talk.key}' — the switch-cancel "
                    f"binding will be disabled to avoid double-booking the key.",
                    file=sys.stderr,
                )
            except (BrokenPipeError, OSError):
                pass
        return self

    def get_app_profile(self, app_name: str) -> AppProfileConfig | None:
        """Look up an app profile by name (case-insensitive substring match).

        Returns the first profile whose name appears in app_name, or None.
        This matches the same substring logic used by LastAgentAdapter.
        """
        app_lower = app_name.lower()
        for profile in self.app_profiles:
            if profile.name.lower() in app_lower:
                return profile
        return None

    model_config = ConfigDict(extra="ignore")


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------

def load_config(config_path: Path | None = None) -> HeyvoxConfig:
    """Load HeyvoxConfig from YAML file or return defaults.

    Args:
        config_path: Override the default config file location
            (~/.config/heyvox/config.yaml). Useful for --config CLI flag
            and testing.

    Returns:
        A validated HeyvoxConfig instance. If no config file exists,
        all fields use their sensible defaults.

    Raises:
        SystemExit(1): If the config file exists but fails pydantic validation.
            The error message includes field paths and expected types.

    Requirement: CONF-02, CONF-03
    """
    path = config_path if config_path is not None else CONFIG_FILE

    if path.exists():
        try:
            with open(path) as f:
                raw: Any = yaml.safe_load(f)
        except yaml.YAMLError as e:
            try:
                print(f"ERROR: Config file has invalid YAML syntax: {e}", file=sys.stderr)
                print(f"  File: {path}", file=sys.stderr)
                print("  Using defaults. Fix the file or delete it to regenerate.", file=sys.stderr)
            except (BrokenPipeError, OSError):
                pass
            return HeyvoxConfig()
        if raw is None:
            raw = {}
        if isinstance(raw, dict) and "hold_queue" in raw:
            try:
                print(
                    "WARNING: config key 'hold_queue' is deprecated and has no "
                    "effect (replaced by 'workspace_switch' — the TTS-triggered "
                    "workspace switch is now a visible, cancelable countdown "
                    "instead of a silent hold queue). Remove it from "
                    f"{path}.",
                    file=sys.stderr,
                )
            except (BrokenPipeError, OSError):
                pass
        try:
            return HeyvoxConfig(**raw)
        except ValidationError as e:
            try:
                print("ERROR: Invalid vox configuration:", file=sys.stderr)
                for err in e.errors():
                    loc = " -> ".join(str(p) for p in err["loc"])
                    print(f"  Field '{loc}': {err['msg']}", file=sys.stderr)
                    if "input" in err:
                        print(f"    Got: {err['input']!r}", file=sys.stderr)
            except (BrokenPipeError, OSError):
                pass
            sys.exit(1)
    else:
        return HeyvoxConfig()


_config_lock = threading.Lock()


def _yaml_escape(value: str) -> str:
    """Escape a string value for safe YAML embedding (double-quoted scalar).

    Control characters (newline, tab, CR) MUST be backslash-escaped: a literal
    newline inside a double-quoted scalar spans multiple lines and YAML folds it
    back to a single space on reload, silently corrupting the stored value.
    """
    specials = (':', '#', '{', '}', '[', ']', ',', '&', '*', '?', '|', '-',
                '<', '>', '=', '!', '%', '@', '`', '"', "'", '\n', '\r', '\t')
    if any(c in value for c in specials):
        # Use double quotes with backslash escaping (backslash first, then quote,
        # then control chars — so each replacement targets the original text).
        escaped = (value.replace('\\', '\\\\')
                        .replace('"', '\\"')
                        .replace('\n', '\\n')
                        .replace('\r', '\\r')
                        .replace('\t', '\\t'))
        return f'"{escaped}"'
    if not value or value != value.strip():
        return f'"{value}"'
    return value


def update_config(**kwargs) -> bool:
    """Update specific keys in the config file, preserving comments and structure.

    Thread-safe (uses _config_lock). Writes atomically via temp file + rename.
    Uses simple line-based replacement for top-level keys. For nested keys,
    use dot notation (e.g., ``tts.verbosity="short"``).

    Top-level keys are appended at the end if not present. A nested key is
    inserted into its enclosing section, but if an INTERMEDIATE section is
    missing (e.g. ``stt.local`` when the file has no ``stt:`` block) the write
    is skipped — the line-based editor will not synthesize section headers.

    Returns True only if EVERY requested key was applied; False if any key was
    skipped (e.g. missing intermediate section, or no/blank config file). Callers
    that need accurate user feedback MUST check the return value rather than
    assume success.
    """
    with _config_lock:
        if not CONFIG_FILE.exists():
            return False

        content = CONFIG_FILE.read_text()
        if not content.strip():
            return False  # Don't clobber an empty/blank config with partial updates

        lines = content.splitlines(keepends=True)
        applied_all = True

        for key, value in kwargs.items():
            # Convert Python values to YAML scalars
            if value is None:
                yaml_val = "null"
            elif isinstance(value, bool):
                yaml_val = "true" if value else "false"
            elif isinstance(value, str):
                yaml_val = _yaml_escape(value)
            elif isinstance(value, (list, tuple)):
                # Compact flow style for small lists
                items = ", ".join(_yaml_escape(str(v)) for v in value)
                yaml_val = f"[{items}]"
            else:
                yaml_val = str(value)

            key_parts = key.split(".")

            if len(key_parts) == 1:
                # Top-level key
                found = False
                for i, line in enumerate(lines):
                    stripped = line.lstrip()
                    if stripped.startswith(f"{key}:") and not stripped.startswith("#"):
                        indent = line[:len(line) - len(stripped)]
                        lines[i] = f"{indent}{key}: {yaml_val}\n"
                        found = True
                        break
                if not found:
                    lines.append(f"{key}: {yaml_val}\n")
            else:
                # Nested key with arbitrary depth (e.g., tts.verbosity or stt.local.initial_prompt).
                # Walk down the key_parts hierarchy, each section narrowing the search window.
                # search_start / search_end track the current section's line range.
                search_start = 0
                search_end = len(lines)
                # current_min_indent: the indent level we require the SECTION header to have.
                # Top-level sections start at column 0 (indent=""), then 2-space children, etc.
                section_indent_required: str | None = None

                found = False
                for depth, part in enumerate(key_parts):
                    is_leaf = (depth == len(key_parts) - 1)
                    in_section = False
                    section_start_idx = -1
                    section_last_idx = -1
                    next_section_indent = ""

                    for i in range(search_start, search_end):
                        line = lines[i]
                        stripped = line.lstrip()
                        current_indent = line[:len(line) - len(stripped)]

                        if is_leaf:
                            # We're inside the parent section; look for the leaf key.
                            if not in_section:
                                # Not yet entered the section — skip until we are inside it.
                                # (search_start was set to point inside the section by previous
                                # depth iterations; in_section will be True from the first line
                                # that is indented relative to the section header)
                                if stripped and not stripped.startswith("#") and not line[0].isspace():
                                    break  # Left the enclosing section
                                if line.strip():
                                    in_section = True
                                    section_last_idx = i
                                    if not next_section_indent:
                                        next_section_indent = current_indent
                                    if stripped.startswith(f"{part}:"):
                                        lines[i] = f"{current_indent}{part}: {yaml_val}\n"
                                        found = True
                                        break
                                continue
                            # Already in the section
                            if stripped and not stripped.startswith("#") and not line[0].isspace():
                                break  # Left the enclosing section
                            if line.strip() and line[0].isspace():
                                section_last_idx = i
                                if not next_section_indent:
                                    next_section_indent = current_indent
                                if stripped.startswith(f"{part}:"):
                                    lines[i] = f"{current_indent}{part}: {yaml_val}\n"
                                    found = True
                                    break
                        else:
                            # Intermediate depth — find the section header for this part.
                            if section_indent_required is None:
                                # Top-level section: header must be at column 0
                                header_match = (not line[0].isspace()
                                                if line.strip() else False)
                            else:
                                header_match = (current_indent == section_indent_required
                                                if line.strip() else False)

                            if header_match and stripped.startswith(f"{part}:") and not stripped.startswith("#"):
                                section_start_idx = i
                                in_section = True
                                continue

                            if in_section:
                                if stripped and not stripped.startswith("#") and not line[0].isspace():
                                    # Returned to top-level — section ended
                                    search_end = i
                                    break
                                if line.strip() and line[0].isspace():
                                    section_last_idx = i
                                    if not next_section_indent:
                                        next_section_indent = current_indent

                    if not is_leaf:
                        if section_start_idx < 0:
                            applied_all = False  # missing intermediate section — key skipped
                            break  # Section not found at all — give up
                        # Narrow search window to the contents of this section.
                        search_start = section_start_idx + 1
                        # search_end already narrowed above when we left the section
                        section_indent_required = next_section_indent or None
                    else:
                        if not found:
                            # Leaf key missing — insert inside the enclosing section.
                            insert_after = section_last_idx if section_last_idx >= 0 else search_start - 1
                            insert_idx = insert_after + 1
                            insert_indent = next_section_indent or section_indent_required or "    "
                            lines.insert(insert_idx, f"{insert_indent}{part}: {yaml_val}\n")

        # Atomic write: temp file + rename prevents partial writes on crash
        new_content = "".join(lines)
        try:
            fd, tmp_path = tempfile.mkstemp(
                dir=CONFIG_FILE.parent, suffix=".tmp", prefix=".config-"
            )
            try:
                os.write(fd, new_content.encode("utf-8"))
            finally:
                os.close(fd)
            os.replace(tmp_path, CONFIG_FILE)
        except OSError:
            # Fallback: direct write if atomic fails (e.g., cross-device)
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            CONFIG_FILE.write_text(new_content)

        return applied_all


# ---------------------------------------------------------------------------
# Default config generation
# ---------------------------------------------------------------------------

def generate_default_config() -> str:
    """Return a commented YAML string showing all config options with defaults.

    This is written to ~/.config/heyvox/config.yaml on first run via
    ensure_config_dir().

    Requirement: CONF-04
    """
    return """\
# heyvox configuration
# Generated by: heyvox --setup
# Location: ~/.config/heyvox/config.yaml
# All values shown are defaults — only override what you need.

# ---------------------------------------------------------------------------
# Wake word detection
# ---------------------------------------------------------------------------

wake_words:
  start: hey_jarvis_v0.1           # Bundled default (works on any voice). Switch to "hey_vox" after the general model ships — see docs/wakeword-training.md
  stop: hey_jarvis_v0.1            # Leave same as start to toggle; use different for separate start/stop
  also_load: []                    # Extra fallback wake words; add "hey_vox" only once its .onnx model is present

threshold: 0.5             # Detection confidence threshold (0.0–1.0)
cooldown_secs: 2.0         # Minimum seconds between triggers

# ---------------------------------------------------------------------------
# Recording behavior
# ---------------------------------------------------------------------------

min_recording_secs: 1.5    # Discard recordings shorter than this
silence_timeout_secs: 5.0  # Auto-cancel after this many seconds of silence
silence_threshold: 200     # Audio level below this is considered silence

# ---------------------------------------------------------------------------
# Text injection
# ---------------------------------------------------------------------------

target_app: ""             # App to focus before typing — empty = paste into focused app
target_mode: always-focused  # always-focused | pinned-app | last-agent
agents:                    # App names to track in last-agent mode
  - Claude
  - Cursor
  - Terminal
  - iTerm2
enter_count: 2             # Number of Enter presses after pasting
transcription_prefix: ""   # Prepend this text to every transcription

# ---------------------------------------------------------------------------
# App profiles — per-app injection behavior (focus shortcut, enter count, etc.)
# Built-in profiles: Conductor, Cursor, Claude, Terminal, iTerm2
# Override or add your own here:
# ---------------------------------------------------------------------------

# app_profiles:
#   - name: MyApp            # App name as shown by macOS
#     focus_shortcut: l       # Cmd+key to focus input field (empty = none)
#     enter_count: 1          # Enter presses after pasting (0 = don't auto-send)
#     is_electron: true       # Electron/Tauri app (affects AX tree traversal)
#     settle_delay: 0.3       # Seconds to wait after activating before pasting
#     has_workspace_detection: false  # Supports workspace/tab detection via AX+DB
#     pages:                  # Browsers: also send on these pages (hands-free only)
#       - url: http://127.0.0.1:8000/chat  # exact address, query is ignored
#         enter_count: 1
#         enter_modifier: cmd # Cmd+Return; leave out for plain Return

# ---------------------------------------------------------------------------
# Push-to-talk
# ---------------------------------------------------------------------------

push_to_talk:
  enabled: true
  key: fn                  # Supported: fn, right_cmd, right_alt, right_ctrl, right_shift
  double_tap_handsfree: true  # Double-tap the PTT key → hands-free recording
                              # (runs until silence/stop-word/Escape, like wake word).
                              # A single tap while it runs toggles it off.
                              # A plain hold stays classic push-to-talk.
  tap_max_secs: 0.2        # Max press to count as a "tap" (also hold-detect delay)
  double_tap_secs: 0.35    # Max gap between the two taps

# ---------------------------------------------------------------------------
# Speech-to-text (STT)
# ---------------------------------------------------------------------------

stt:
  backend: local           # "local" only for now

  local:
    engine: mlx            # "mlx" (Apple Silicon), "sherpa" (CPU), "parakeet" (CPU)
                           # or "cohere" (Apple Silicon, macOS 15+, 2.6 GB of memory)
    mlx_model: mlx-community/whisper-small-mlx
    model_dir: models/sherpa-onnx-whisper-small
    # parakeet: model dir with encoder/decoder/joiner.int8.onnx + tokens.txt from
    # sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8 (github.com/k2-fsa/sherpa-onnx
    # releases, asr-models). Default: <app data>/models/parakeet-tdt-0.6b-v3-int8
    # parakeet_dir: /path/to/parakeet-tdt-0.6b-v3-int8
    # parakeet_fallback: true  # re-run with mlx_model when Parakeet returns nothing
    # cohere: install once with `python -m heyvox.audio.cohere prepare` (3 GB).
    # mlx_model takes over when Cohere fails or is not loaded yet.
    language: ""           # Empty = auto-detect. Set to "en" for faster English-only
    threads: 4

# ---------------------------------------------------------------------------
# Text-to-speech (TTS) — Kokoro native engine
# ---------------------------------------------------------------------------

tts:
  enabled: true            # Phase 3: native Kokoro TTS enabled by default
  voice: af_heart          # Kokoro voice name (af_heart = US English female)
  speed: 1.0               # Playback speed multiplier (0.5–2.0)
  verbosity: full          # full | short | skip
  volume_boost: 10         # Added to system volume during TTS (capped at 100)
  ducking_percent: 60      # Reduce system volume to this % during TTS playback (0=off, 100=no ducking)
  min_volume: 0.10         # Minimum TTS playback volume [0.0–1.0]. A lower volume is raised to it
                           # while Herald speaks, then put back. 0.0 = fully respect your slider.
  pause_media: false       # Pause YouTube/Spotify/VLC/etc. during TTS, resume after
                           # Scriptable players (VLC, QuickTime, Music, Spotify) are built in;
                           # add or disable players via tts.media_players (see MediaPlayerConfig).
  kokoro_idle_timeout: 120 # Seconds before warm Kokoro daemon exits and frees MLX/Metal memory

  # Allowed output languages. "auto" = detect + route freely.
  # List form forces a fallback: text in any language not listed is spoken
  # with the first entry's voice. Set to ["en-us"] for strict English-only
  # (skips the Qwen3 German daemon entirely — saves 1.2 GB download + 650 MB RAM).
  # Env override: HEYVOX_TTS_LANGS="en-us,de"
  languages: auto          # auto | [en-us] | [en-us, de] | [de]

  # Workspace announcement — speak the workspace name before each TTS
  # block ("Seattle: done with the fix."). Default = on; the label comes
  # from the workspace-aware app's pr_title (Conductor sidebar) unless
  # overridden below.
  announce_workspace: true
  announce_min_chars: 0    # Skip prepend when speech is shorter than this (0 = always)

  # Per-workspace short labels. Keyed by directory_name (matches the
  # workspace sidecar Herald writes); value is what gets spoken.
  # Env override for one-off testing: HEYVOX_WORKSPACE_LABEL="my short name"
  # workspace_labels:
  #   vox-v2/seattle: "vox"
  #   geminicap-billing-2026-q2: "billing"

  # script_path: null      # DEPRECATED: external TTS script path (Phase 1 bridge, no longer needed)

# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------

audio:
  sample_rate: 16000       # Must match openwakeword requirements
  chunk_size: 1280

mic_priority:
  - MacBook Pro Microphone  # List mic names in preference order (partial match OK)

cues_dir: ""               # Empty = auto-detect from package location

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

log_file: /tmp/heyvox.log
log_max_bytes: 1000000     # 1 MB — rotate to heyvox.log.1 when exceeded

# ---------------------------------------------------------------------------
# Echo suppression
# ---------------------------------------------------------------------------

# Echo suppression — auto-mutes mic during TTS when no headset detected
echo_suppression:
  enabled: true
  speaker_threshold_multiplier: 1.4  # Wake word threshold boost in speaker mode (no headset)
  stt_echo_filter: true           # Strip recently spoken TTS text from STT output
  aec_enabled: false              # WebRTC AEC via livekit (pip install heyvox[aec])
  aec_delay_ms: 50                # Speaker-to-mic delay in ms (50 = built-in speakers)
"""


# ---------------------------------------------------------------------------
# Config directory initialization
# ---------------------------------------------------------------------------

def ensure_config_dir() -> Path:
    """Create config directory and write default config if not present.

    Returns:
        Path to the config file (whether it existed or was just created).
    """
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(generate_default_config())
    return CONFIG_FILE
