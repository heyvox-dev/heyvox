# Changelog

All notable changes to HeyVox are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project aims to
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `heyvox build-app` builds HeyVox.app, a small start program around the
  installed Python. Listener, HUD and speech daemons then appear as "HeyVox"
  instead of "python3.12" in permission dialogs and the process list, and their
  permissions no longer apply to other scripts using the same Python. macOS asks
  for all permissions once after each build. Needs the Command Line Tools and a
  Python with a shared library.
- App profiles for browsers can name pages on which hands-free dictation is also
  sent (`pages` with `url`, `enter_count`, `enter_modifier: cmd` for pages that
  submit with Cmd+Return). Only the exact address and multi-line fields count;
  everywhere else the profile's `enter_count` applies. Holding the push-to-talk
  key still only inserts.
- STT engine `cohere` (`stt.local.engine: cohere`): Cohere Transcribe 2 (2B,
  8 bit, 14 languages) on the GPU, in its own process and virtualenv. Install
  once with `python -m heyvox.audio.cohere prepare` (3 GB in the cache folder;
  Apple Silicon, macOS 15+, `uv`). It uses about 2.6 GB of memory while loaded
  and frees it after `stt.local.unload_secs` without dictation. The model takes
  no glossary, so known names are corrected afterwards from the learned
  vocabulary ("Steven" becomes "Stephen" if that is the pinned spelling). Text
  invented on a signal without speech is discarded. `mlx_model` takes over when
  the process fails, hangs or is not installed. The default engine is unchanged.
- German TTS engine `zonos` (`tts.german_engine: zonos`): two female voices,
  `tts.zonos_voice: clara` (default) or `liesel`, on ZONOS3-Mini through
  Zyphra's MLX server. Install once with
  `python -m heyvox.herald.zonos prepare` (2.3 GB in the cache folder, own
  virtualenv). The daemon starts with the first German text (about 6 s to the
  first sound, below 1.1 s after that), uses about 2.3 GB of memory and ends
  after `tts.zonos_idle_timeout` seconds (default 600). English dev terms are
  respelled by `lexicon_de_zonos.yaml` plus the user file
  `tts-lexicon-de-zonos.yaml`. Numbers are written out as words, and the
  finished audio plays 15 % faster at the same pitch (`tts.zonos_speed`,
  default 1.15).
- STT engine `parakeet` (`stt.local.engine: parakeet`): NVIDIA Parakeet TDT
  0.6B v3 via sherpa-onnx, CPU int8, multilingual. On real German dictations
  it decoded 3–15 s clips in 0.1–0.4 s versus 0.8–0.9 s for MLX
  whisper-large-v3-turbo-german. The learned glossary becomes hotwords, audio
  gets 0.5 s of silence padding and is cut at pauses into ≤30 s chunks, and
  an empty result for real audio is re-run with `mlx_model`
  (`stt.local.parakeet_fallback`). Model folder: `stt.local.parakeet_dir`
  (sherpa-onnx `asr-models` release `sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8`).

### Changed

- Herald no longer switches the workspace on its own when a message is
  announced. New default `workspace_switch.mode: jump_key`: every
  announcement replaces the jump target, and a clean double-tap of
  `workspace_switch.jump_key` (default `left_ctrl`, left and right keys are
  told apart) brings the app, the workspace and — for Orca — the chat tab of
  the session that spoke to the front. The target stays valid until the next
  announcement; Escape only stops the audio. `herald jump` does the same from
  the command line. The former countdown switch remains available as
  `mode: countdown`, `mode: off` disables switching.
- The Orca provider now selects the speaking session's chat tab (runtime RPC
  `session.tabs.activate`, tab `agent-session:<ORCA_AGENT_SESSION_ID>`) after
  raising its worktree; before, Orca showed whichever tab was last open there.

### Fixed

- Audio cues return within about 5 seconds after a USB headset reconnects
  instead of 2 minutes, and HeyVox no longer restarts itself for it, so
  push-to-talk and Escape keep working (#89).
- Dictation into an app without an app profile no longer ends on the clipboard
  with "target is unreachable" (DEF-299). The text goes into the field captured
  at the start of the recording, and is inserted without Return.
- `voice_speak` and `heyvox speak` no longer lose the message when the voice
  model has to load first (DEF-290).
- Long spoken announcements play to the end again. The Herald queue limit
  counted sentence parts instead of messages, so any announcement over ten
  sentences was cut after the first one; it now counts messages and never
  drops the one that is playing (DEF-273).

- The listener no longer crashes hours after a microphone stall. A read that
  stalled mid-chunk left a reader thread behind on a stream that recovery then
  closed; the thread later read freed memory and took the process down, once
  right after a finished transcription, losing the dictation (DEF-272). The
  main loop now reads only full chunks, and a read that still times out
  restarts the process cleanly.

- Push-to-talk keys `right_cmd`, `right_alt`, `right_ctrl` and `right_shift`
  (and the countdown cancel key) no longer fire on every Command press. Their
  masks carried the generic Command flag besides the device bit, so left or
  right Command counted as the configured key; they now use the device bit
  only. `fn` (the default) was not affected.
- Dictations recorded at a low microphone level are no longer dropped
  silently (DEF-255). A recording whose mean level falls below the energy
  gate is now transcribed anyway when its speech level (95th percentile of
  20 ms frames) still reaches -48 dBFS and it lasts at least 3 s, and a
  dropped recording of 3 s or more shows the "Mic too quiet" banner on the
  first occurrence instead of only after two in a row. The per-recording
  log line now includes `speech_p95=`.

## [1.2.2] - 2026-07-28

### Fixed

- The TTS-triggered workspace-switch working-directory fallback (DEF-244)
  now also covers the secondary, JSONL-tailing trigger path — previously
  only the primary hook-driven path had it (DEF-248).

### Changed

- Every dependency in `pyproject.toml` now has an upper version bound,
  capped one major version above whatever is currently installed and
  tested — an unbounded floor is what let `mcp` 2.0.0 silently break
  installs in DEF-246; the rest of the dependency list had the same gap
  (DEF-247).

## [1.2.1] - 2026-07-28

### Fixed

- TTS-triggered workspace switching now also matches a workspace by its
  display name (case-insensitive, spaces as hyphens), not only its internal
  directory codename — Conductor exports either form depending on the
  workspace, and the codename-only match silently failed to switch for any
  workspace where it exported the display name instead (DEF-242).
- The Bluetooth pop-suppression mute no longer fires for USB/wired
  microphones — it was muting system output on every retry of a
  persistently failing USB mic, indefinitely, because the mute step wasn't
  checking device transport (DEF-243).
- TTS-triggered workspace switching now falls back to matching by working
  directory when the workspace name it was given doesn't match anything at
  all — covers workspaces where Conductor's exported name is neither the
  directory codename nor the display name (DEF-244).
- TTS-triggered workspace switching now always lands on the session that
  actually produced the TTS, even when the workspace itself had to be
  resolved by name or working directory — those fallback paths previously
  landed on whichever session Conductor had last focused in that workspace
  instead (DEF-245).
- Capped the `mcp` SDK dependency to `<2.0` — an unbounded lower-only
  version constraint let a same-day upstream major release silently break
  fresh installs and CI (DEF-246).

## [1.2.0] - 2026-07-28

**If you installed an earlier version, re-run `heyvox setup`.** Voice output did
not work on a fresh install before this release — the hooks were written in a
shape Claude Code does not execute, and nothing ever told the agent to produce
the `<tts>` blocks those hooks look for. Both are fixed, and the Claude Code
integration now ships as a plugin instead of edits to your settings file.

The first-run problems were found by a readiness audit that walked the whole
install-to-first-use path on a clean machine.

### Fixed

- **Voice output was dead on every fresh install.** `heyvox setup` wrote Herald
  hooks in a shape Claude Code does not execute (flat entries without the
  required `type`, and a `Stop_session` event that does not exist — the real
  name is `SessionEnd`). Existing broken entries are migrated automatically
  (DEF-223).
- **Nothing told the agent to emit `<tts>` blocks**, so even correctly wired
  hooks stayed silent. The MCP server now ships usage instructions that reach
  the agent at connection time (DEF-224).
- `pyobjc-framework-ApplicationServices` was never declared as a dependency.
  Accessibility-based target capture and the fast paste path silently never
  ran, and `heyvox doctor` reported a green Accessibility check regardless of
  the real permission state (DEF-225).
- The wake word is **"Hey Jarvis"**, not "Hey Vox" — the default is
  openwakeword's stock model. Setup, `heyvox doctor` and the README now say so
  instead of printing only the model filename (DEF-226).
- `~/.claude/settings.json` is written atomically, so an interrupted setup can
  no longer truncate unrelated Claude Code settings (DEF-226).
- Opening a new agent session no longer resets your TTS verbosity and style
  back to the config defaults. The MCP server runs one process per session
  under the stdio transport, and each one was overwriting the shared settings;
  `heyvox speak` did the same. Both now only seed values that are genuinely
  unset (DEF-228).
- Escape now clears the held-message queue too and tells in-flight TTS
  generation to stop feeding it more sentence-parts — previously a long
  spoken response needed one Escape press per remaining part instead of
  one (DEF-229).
- HUD IPC reconnects no longer occasionally lose the race against the
  server's accept loop (DEF-230).
- Cross-workspace speech is no longer silently swallowed: re-enabling the hold
  queue had suppressed the workspace switch for most held messages, and the
  switch itself could block audio start for up to 5 seconds while an idle-gate
  vetoed most switches outright (DEF-231, DEF-232).
- Wake-word audio cues (listening / ok / paused / sending) now respect the mute
  setting instead of playing regardless of it (DEF-233).
- The HUD menu item "Mute Microphone" now mutes the microphone. It previously
  only paused wake-word detection, which is a different thing (DEF-234).
- Workspace switching matches the workspace name shown in the sidebar rather
  than the pull-request title, and now carries the session ID — so it lands on
  the intended session instead of whichever one was last focused
  (DEF-236, DEF-237).
- Virtual and loopback audio devices (Microsoft Teams' driver, BlackHole and
  similar) are no longer auto-selected as your microphone or output. Add your
  own via the new `excluded_devices` config key (DEF-239).
- The workspace-switch recording guard reads the configured recording flag
  instead of a hard-coded global, which also stops its tests depending on
  whether the machine happened to be recording (DEF-240).

### Changed

- **Claude Code integration now ships as a plugin.** `heyvox setup` generates
  and registers a HeyVox plugin carrying both the Herald hooks and the MCP
  voice server, instead of hand-editing `~/.claude/settings.json`. The schema
  belongs to Claude Code, uninstall is `claude plugin uninstall heyvox@heyvox`,
  and the added context cost is zero. Machines without the `claude` CLI keep
  the previous behaviour. Existing settings.json hooks are removed on migration
  (DEF-227).
- MCP registration for Cursor, Windsurf and Continue.dev is now labelled
  experimental — those config paths remain unverified.
- Conductor workspace switching runs in-process through
  `WorkspaceProvider.activate()`. It previously depended on an external,
  untracked, hand-maintained Hammerspoon script parsing undocumented
  accessibility structure — that dependency is retired, and Hammerspoon is no
  longer needed for this operation (DEF-241).
- The workspace-switch countdown is now visible and cancelable (DEF-231).

## [1.1.3] - 2026-07-24

STT reliability fixes, a wake-word stop-word retry fix, and the last Conductor-specific
code paths generalized into the per-app profile system.

### Fixed

- STT warm-decode could balloon to 5-8s and still return garbled text; the
  temperature-fallback step is capped again (DEF-195).
- Emphatic word repetition ("viel viel viel viel") no longer gets a whole
  coherent dictation discarded as garbled (DEF-199).
- Auto-glossary no longer inflates short terms via plain substring matching,
  and no longer extracts fake corrections from a garbled wake-word tail
  (DEF-218, DEF-219).
- Repeated stop-word attempts with pauses in between no longer reset the
  wake-word model's accumulated confidence, so "Hey Vox… Hey Vox" reliably
  stops listening (DEF-216).
- A process-wide `SIGCHLD` handler in the audio-cue player no longer wedges
  the Escape / push-to-talk event tap (DEF-220).
- The 30s STT transcription timeout is now real — the code no longer blocks
  on joining an already-wedged worker thread, and an abandoned timeout
  worker can no longer overlap the next transcription (DEF-221).

### Changed

- Removed the remaining Conductor-specific branches from workspace/injection
  code; app behavior is now driven entirely by the generic
  `WorkspaceProvider` protocol and per-app profile flags.

## [1.1.2] - 2026-07-19

Startup and mic-recovery hardening — a wedged init no longer hangs the whole
daemon, and a flaky USB mic no longer gets demoted for 30 minutes.

### Added

- Out-of-process liveness watchdog: catches startup/init wedges (e.g. a
  17-minute GIL-held hang) that happen before the in-process watchdog exists
  (DEF-213).
- HUD banner for output-audio stalls, so a dead output device is visible
  instead of silently logged (DEF-214).

### Fixed

- Audio cues no longer crackle on internal speakers / Bluetooth — cue files
  are resampled to the device's actual rate instead of played raw (DEF-207).
- USB microphones rebuilt onto a gentler, USB-aware recovery/cooldown path
  instead of inheriting the old 30-minute Bluetooth-era cooldown on a
  transient blip (DEF-208, DEF-209, DEF-210, DEF-211).
- A USB mic that briefly drops out of CoreAudio no longer degrades to the
  old 30-minute cooldown (DEF-217).
- HUD overlay restart no longer drops the first state message, which used
  to desync the menu bar until the next transition (DEF-215).

## [1.1.1] - 2026-07-13

Paste-speed and STT/wake-word reliability, plus a lower Kokoro idle memory
footprint.

### Added

- Live transcription progress shown in the HUD.

### Fixed

- Raw markdown ("asterisk", "backtick", "backslash") is no longer spoken
  aloud from prose spliced between literal `<tts>` mentions (DEF-194).
- STT latency, wake-word reliability, and mic self-heal fixes (DEF-188,
  DEF-189, DEF-190, DEF-191).
- Restored the sub-millisecond Accessibility-API paste fast-path for
  Conductor, which had been disabled by a stale workaround — paste is
  roughly 8x faster (DEF-192).
- Kokoro TTS daemon idle RAM usage cut by suppressing an unused PyTorch
  import and trimming warmup/idle behavior (DEF-193).

### Changed

- Bluetooth HFP handling isolated into its own `heyvox.audio.bt` module.

## [1.1.0] - 2026-07-03

Launch-readiness hardening — the first release where a fresh `pip install heyvox`
actually runs, plus security fixes and public-repo hygiene.

### Fixed

- Fresh installs now provision the wake-word model automatically, so
  `heyvox start` no longer crashes on a clean install.
- Intel Macs no longer hang ~120 s per dictation — the STT engine defaults to
  `sherpa` on non-Apple-Silicon and fails fast when MLX is unavailable.
- `heyvox doctor` now runs a real diagnostics checklist (previously crashed with
  a missing-module error).

### Added

- `SECURITY.md`, `CONTRIBUTING.md`, and this changelog.
- CI security scanning: gitleaks secret scan (blocking) and pip-audit dependency
  audit (reporting).

### Changed

- Text-to-speech dependency (`mlx-audio`) is now part of the `tts` extra, so
  `pip install 'heyvox[tts]'` yields a working TTS daemon.
- Model downloads are pinned to specific, tested revisions instead of tracking a
  moving `main`.
- Privacy policy (`docs/privacy.html`) now accurately discloses the two optional,
  off-by-default network features (anonymous telemetry; `learn-vocab`).

### Security

- Removed an unauthenticated local TCP port opened by the Hush native host that
  could inject text into the focused browser tab.
- Fixed a Lua string-escaping flaw in the Herald notifier that a crafted
  workspace label / PR title could exploit.
- Documented the MCP HTTP server's loopback-only, single-user-Mac assumption and
  added a guard against binding a non-loopback address.
- Validated the `QWEN_TTS_MODEL` override against a trusted source.

### Removed

- Stale duplicate Chrome extension at the repository root (the canonical copy
  lives in `heyvox/hush/extension/`).
- The opt-in Chrome WebSocket bridge (superseded by the Hush extension).

## [1.0.0]

Initial public release: macOS voice layer for AI coding agents — wake-word
detection, local STT (MLX Whisper / sherpa-onnx), local TTS (Kokoro / Piper),
HUD overlay, MCP integration, and Hush browser media control. Earlier
development history is available in the git log.

[Unreleased]: https://github.com/heyvox-dev/heyvox/compare/v1.2.0...HEAD
[1.2.0]: https://github.com/heyvox-dev/heyvox/compare/v1.1.3...v1.2.0
[1.1.3]: https://github.com/heyvox-dev/heyvox/compare/v1.1.2...v1.1.3
[1.1.2]: https://github.com/heyvox-dev/heyvox/compare/v1.1.1...v1.1.2
[1.1.1]: https://github.com/heyvox-dev/heyvox/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/heyvox-dev/heyvox/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/heyvox-dev/heyvox/releases/tag/v1.0.0
