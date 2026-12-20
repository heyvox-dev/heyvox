"""
Speech-to-text engine management for heyvox.

Supports four backends:
- "mlx": MLX Whisper (Metal GPU, Apple Silicon only) — fast, preferred
- "sherpa": sherpa-onnx Whisper (CPU, int8 quantized) — universal fallback
- "parakeet": sherpa-onnx Parakeet TDT 0.6B v3 (CPU, int8) — 2-6x faster than
  german-q4 on short dictations (bench 2026-10-16), glossary as hotwords
- "cohere": Cohere Transcribe 2 (Metal GPU) in its own process, see
  heyvox/audio/cohere.py; names corrected from the glossary afterwards

MLX model is lazy-loaded on first use and unloaded after idle timeout
to free ~855MB of GPU/unified memory when not dictating.
"""

import ctypes
import ctypes.util
import os
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout

import numpy as np

# Timeout for model loading and transcription calls
_LOAD_TIMEOUT = 120  # seconds — cold load can be very slow under swap pressure
_TRANSCRIBE_TIMEOUT = 30  # seconds — no transcription should take this long


# DEF-221: set while NO abandoned (timed-out) transcription worker is still
# running. Concurrent inference on the one shared MLX/Metal model object (or
# sherpa recognizer) is unverified territory — the old `with ThreadPoolExecutor`
# blockade prevented that overlap by accident; this event makes it explicit.
# DEF-275: one gate per model. A hung Parakeet decode must not block the MLX
# fallback, which runs on a different model; one shared gate turned a single
# bad clip into "every dictation skipped" until the listener was restarted.
_MODEL_KEYS = ("mlx", "sherpa", "parakeet", "cohere")
_orphan_done = {key: threading.Event() for key in _MODEL_KEYS}
for _ev in _orphan_done.values():
    _ev.set()
_orphan_since: dict[str, float] = {}

_ORPHAN_WAIT_SECS = 15.0


def _wait_for_orphan(key: str = "mlx", timeout: float = _ORPHAN_WAIT_SECS) -> bool:
    """Bounded wait until an abandoned worker on model ``key`` has finished.

    Returns True when clear to transcribe, False if the orphan is still
    running after ``timeout`` (caller should skip rather than run
    concurrently on the shared model)."""
    return _orphan_done[key].wait(timeout)


def stuck_transcription_secs() -> float:
    """Seconds the oldest still-running abandoned transcription has been stuck.

    0.0 when none is running. A native decode cannot be cancelled from Python,
    so main.py restarts the listener once this grows past its limit (DEF-275).
    """
    now = time.monotonic()
    stuck = [now - since for key, since in list(_orphan_since.items())
             if not _orphan_done[key].is_set()]
    return max(stuck, default=0.0)


def _run_with_timeout(fn, timeout: float, key: str = "mlx"):
    """Run ``fn`` on a worker thread, bounded by ``timeout`` seconds.

    DEF-221: this must NOT be a ``with ThreadPoolExecutor(...)`` block. The
    context manager's ``__exit__`` calls ``shutdown(wait=True)``, which joins
    the worker — so after ``future.result(timeout=...)`` raised, the with-exit
    still blocked on the wedged transcription thread and the 30s guard was
    silently worthless against a real hang. On success we join (clean release
    of MLX memory before continuing); on timeout we abandon the worker
    (``shutdown(wait=False)``) — but flag it via ``_orphan_done[key]`` so the
    NEXT transcription on the same model waits for the orphan instead of
    running concurrently on it (the race the old blockade accidentally
    prevented).

    Raises FuturesTimeout on deadline; re-raises whatever ``fn`` raised.
    """
    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(fn)
    try:
        result = future.result(timeout=timeout)
    except FuturesTimeout:
        done = _orphan_done[key]
        done.clear()
        _orphan_since[key] = time.monotonic()
        # Fires immediately if the worker finished between raise and here.
        future.add_done_callback(lambda _f: done.set())
        executor.shutdown(wait=False)
        raise
    except BaseException:
        executor.shutdown(wait=False)
        raise
    executor.shutdown(wait=True)
    return result

# DEF-171: pthread QoS class for the transcription worker thread. One tier
# below QOS_CLASS_USER_INTERACTIVE (0x21) on purpose — that top tier is
# reserved for UI-blocking work, and this codebase already has a thread that
# needs to win there (the PTT CGEventTap callback, see DEF-168 — starving it
# under load makes Escape/PTT go silently unresponsive). user_initiated
# (0x19) still outranks the process/thread default, which is what actually
# matters on a system oversubscribed by parallel Conductor/Claude sessions
# (load averages of 13-32 observed on this 8-core machine, see DEF-170).
_QOS_CLASS_USER_INITIATED = 0x19


def _boost_transcribe_thread_priority() -> None:
    """Raise the CALLING thread's QoS class. Must be invoked from inside the
    worker thread itself (pthread_set_qos_class_self_np has no "set on
    another thread" variant) — call this as the first line of whatever
    function actually runs on the ThreadPoolExecutor worker.

    Best-effort and silent: a failure here (non-Darwin, missing symbol,
    sandboxed environment) just leaves the thread at its current QoS.
    Never raises — this must not be able to break transcription itself.
    """
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        libc.pthread_set_qos_class_self_np(_QOS_CLASS_USER_INITIATED, 0)
    except Exception:
        pass

from heyvox.constants import DEFAULT_SAMPLE_RATE  # noqa: E402


# Global sherpa recognizer (initialized once, reused across calls)
_recognizer = None

# Engine chosen by init_local_stt. preload_model()/model_loaded() are called
# engine-agnostically from recording.py and must not load MLX for parakeet.
_engine: str = "mlx"

# Parakeet state (engine "parakeet")
_parakeet = None                 # sherpa_onnx.OfflineRecognizer, loaded at init
_parakeet_fallback: bool = False  # re-run empty results with the MLX model
# HeyVox trims leading silence; Parakeet garbles or drops the first words of
# short commands without some context ("Review die Antworten" -> "Wie viel die
# Antworten"). 0.5 s of zeros on both ends fixed 3 of 4 such clips and was
# neutral on long ones (bench 2026-10-16).
_PARAKEET_PAD_SECS = 0.5
# The encoder sees the whole input at once, so memory grows with length
# (0.9 GB at <=15 s, 2.0 GB at 95 s, measured). Whisper-sized chunks bound it.
_PARAKEET_CHUNK_SECS = 30.0
_PARAKEET_CUT_SEARCH_SECS = 5.0  # look this far back from a chunk end for a pause
# Below this, an empty result is most likely no speech at all — no fallback.
_PARAKEET_FALLBACK_MIN_SECS = 1.0
# MLX fallback model (engines parakeet and cohere) stays resident at most this
# long, not unload_secs (which may be a day): it only serves the rare miss.
_FALLBACK_UNLOAD_SECS = 300.0

# Cohere state (engine "cohere")
_cohere = None                        # heyvox.audio.cohere.Service, or None: not usable
_cohere_names: dict[str, str] = {}    # see heyvox/audio/name_fix.py
# Which engine produced the last transcript; "cohere" falls back to "mlx".
_last_engine: str = ""
# Loading takes 1-6 s and starts with the recording, so a wait here is rare.
# Going to the MLX model instead would load that one first, which is no faster.
_COHERE_LOAD_WAIT = 10.0
# A decode needs about 0.05 s per second of audio. The limit leaves room for a
# swapped-out model and a busy GPU; after it the worker is killed.
_COHERE_TIMEOUT_BASE = 15.0
_COHERE_TIMEOUT_PER_SEC = 0.2
# Mean token log-probability below which the text counts as invented. Measured
# 2026-12-20: 36 real dictations -0.17 or better, short commands -0.20, speech
# 5 dB below noise down to -0.76; sentences invented on tones and constant
# signals -1.18 to -1.93.
_COHERE_MIN_CONFIDENCE = -1.0

# MLX lazy-load state
_mlx_model_id: str = ""
# DEF-179: the model ref actually passed to mlx_whisper — a local snapshot dir
# pinned to the tested revision (heyvox/model_pins.py) for a known default model,
# else the bare repo id (custom model, or pin resolution failed). Resolved once
# in _load_mlx_model. _mlx_model_id stays the repo string for glossary/logging.
_mlx_load_ref: str = ""
_mlx_language: str = ""
_mlx_loaded = threading.Event()  # Set when model is ready
_mlx_lock = threading.Lock()
_mlx_last_use: float = 0.0
_mlx_unload_secs: float = 300.0  # idle → unload; configurable via stt.local.unload_secs (too-short timeouts cause slow reloads under swap pressure)
_mlx_unloader: threading.Timer | None = None
_mlx_transcribing: bool = False  # Guard: prevents unload during active transcription
_mlx_unavailable: bool = False  # True once an mlx-whisper import fails (e.g. Intel Mac) — makes the load wait fail fast instead of blocking _LOAD_TIMEOUT
_log_fn: Callable[[str], None] | None = None
_mlx_initial_prompt: str = ""   # Phase 16: glossary bias for the first decode window
# DEF-266: mlx_whisper caches exactly ONE model in a class-level slot
# (mlx_whisper.transcribe.ModelHolder). Any transcribe() call with a different
# path_or_hf_repo — the garbled-STT reverify with large-v3 — replaces the live
# model, so the next dictation silently cold-reloads it while _mlx_loaded still
# says "warm". This lock serializes every use of that slot so a reverify can
# borrow it and put the live model back (transcribe_with_other_model).
_holder_lock = threading.Lock()


def _log(msg: str) -> None:
    if _log_fn:
        _log_fn(msg)
    else:
        print(msg, flush=True)


def _release_mlx_cache() -> None:
    """Return MLX's freed-buffer cache to the OS. Never raises.

    DEF-265: MLX keeps freed Metal buffers in a cache that is never trimmed on
    its own — ~1 GB right after loading the model, +4 GB after one large-v3
    reverify. Benchmarked 2026-10-11 on real dictations: clearing before each
    decode costs no measurable time (3.3 s either way on 44 s of audio).
    """
    try:
        import mlx.core as mx
        clear = getattr(mx, "clear_cache", None) or mx.metal.clear_cache
        clear()
    except Exception:
        pass


def transcribe_with_other_model(audio, **kwargs) -> dict:
    """Run mlx_whisper.transcribe with a non-live model, then restore the live one.

    DEF-266: without this, the reverify's large-v3 evicts the live model from
    mlx_whisper's single ModelHolder slot (next dictation cold-reloads it) and
    leaves ~4 GB of freed buffers in MLX's cache. Holds _holder_lock, so a live
    dictation that starts meanwhile waits for the reverify instead of running
    on the borrowed model.
    """
    import gc
    import mlx_whisper
    from mlx_whisper.transcribe import ModelHolder

    # A timed-out live worker may still be decoding on the live model (DEF-221)
    if not _wait_for_orphan():
        raise RuntimeError("timed-out live transcription still running")
    with _holder_lock:
        saved = (ModelHolder.model, ModelHolder.model_path)
        try:
            return mlx_whisper.transcribe(audio, **kwargs)
        finally:
            ModelHolder.model, ModelHolder.model_path = saved
            gc.collect()
            _release_mlx_cache()


def _load_mlx_model() -> None:
    """Load MLX Whisper model into GPU memory (blocking)."""
    global _mlx_last_use, _mlx_unavailable, _mlx_load_ref
    if _mlx_loaded.is_set():
        return
    with _mlx_lock:
        if _mlx_loaded.is_set():
            return  # Another thread loaded while we waited
        try:
            import mlx_whisper
        except ImportError:
            _mlx_unavailable = True
            _log("ERROR: mlx-whisper is not installed. Install with: pip install 'heyvox[apple-silicon]'")
            _log("MLX Whisper requires Apple Silicon. Use engine: sherpa for Intel Macs.")
            return
        # DEF-179: resolve the pinned-revision load ref once (local snapshot dir
        # for a known default model, else the repo id unchanged). Never raises.
        if not _mlx_load_ref:
            from heyvox.model_pins import resolve_pinned
            _mlx_load_ref = resolve_pinned(_mlx_model_id, log=_log)
        _log(f"Loading MLX whisper model ({_mlx_model_id})...")
        t0 = time.perf_counter()
        dummy = np.zeros(16000, dtype=np.float32)
        with _holder_lock:
            mlx_whisper.transcribe(dummy, path_or_hf_repo=_mlx_load_ref)
        _release_mlx_cache()  # DEF-265: loading leaves ~1 GB of freed buffers cached
        elapsed = time.perf_counter() - t0
        _mlx_last_use = time.time()
        _mlx_loaded.set()
        _log(f"MLX model loaded in {elapsed:.1f}s")
        _schedule_unload()


def _unload_mlx_model() -> None:
    """Unload MLX Whisper model to free GPU memory."""
    global _mlx_unloader
    with _mlx_lock:
        if not _mlx_loaded.is_set():
            return
        if _mlx_transcribing:
            # Transcription in progress — reschedule, don't unload
            _schedule_unload()
            return
        idle = time.time() - _mlx_last_use
        if idle < _mlx_unload_secs:
            # Not idle long enough — reschedule
            _schedule_unload()
            return
        # Release the cached model. DEF-265: importlib.reload(mlx_whisper) did
        # NOT do this — it re-runs only the package __init__, the transcribe
        # submodule (and its ModelHolder) survives, so the weights stayed put.
        try:
            from mlx_whisper.transcribe import ModelHolder
            with _holder_lock:
                ModelHolder.model = None
                ModelHolder.model_path = None
        except ImportError:
            pass
        import gc
        gc.collect()
        _release_mlx_cache()
        _mlx_loaded.clear()
        _log(f"MLX model unloaded after {idle:.0f}s idle (memory freed)")


def _schedule_unload() -> None:
    """Schedule model unload after idle timeout. Must hold _mlx_lock or be called from within it."""
    global _mlx_unloader
    if _mlx_unloader is not None:
        _mlx_unloader.cancel()
    _mlx_unloader = threading.Timer(_mlx_unload_secs, _unload_mlx_model)
    _mlx_unloader.daemon = True
    _mlx_unloader.start()


def preload_model() -> None:
    """Start loading MLX model in background thread.

    Call this when wake word triggers to hide load latency behind
    the user's speaking time.

    DEF-164: if the model is already loaded, this must still touch the
    idle-unload timer. Otherwise a timer armed by the *previous*
    transcription keeps counting down unaffected by this new recording,
    and can fire mid-recording (_mlx_transcribing is False until
    transcribe_audio() actually runs) — evicting a model that's warm
    and in active use, forcing an un-hidden cold reload right after the
    user stops talking.

    DEF-284: must not block. A load or unload in another thread holds
    _mlx_lock for its whole duration (11 s cold), and the caller is
    RecordingStateMachine.start() on the PTT event-tap thread.
    """
    if _engine == "parakeet":
        return  # loaded at init; MLX is only the lazy fallback
    if _cohere is not None:
        # Spawning a process is too slow for the event-tap thread (DEF-284).
        threading.Thread(target=_start_cohere, daemon=True).start()
        return
    if _mlx_lock.acquire(blocking=False):
        try:
            if _refresh_idle_timer():
                return
        finally:
            _mlx_lock.release()
        target = _load_mlx_model
    else:
        target = _preload_when_lock_free
    threading.Thread(target=target, daemon=True).start()


def _refresh_idle_timer() -> bool:
    """Restart the idle-unload countdown if the model is loaded. Must hold _mlx_lock."""
    global _mlx_last_use
    if not _mlx_loaded.is_set():
        return False
    _mlx_last_use = time.time()
    _schedule_unload()
    return True


def _preload_when_lock_free() -> None:
    """preload_model() for a busy _mlx_lock: wait for it, then refresh or load."""
    with _mlx_lock:
        if _refresh_idle_timer():
            return
    _load_mlx_model()


# DEF-152: the glossary initial_prompt collapses prompt-fragile Whisper decoders —
# whisper-small degenerates to "!" on healthy audio, large-v3 stalls — while only the
# "turbo" class (large-v3-turbo, turbo-german-f16-q4) is prompt-robust. Gate the glossary
# so switching to a fragile model auto-disables biasing instead of breaking dictation.
# Prompts are model-sensitive (cf. P-detector-tuned-to-model, DEF-137).
def _model_supports_glossary(model_id: str) -> bool:
    """True only for prompt-robust MLX Whisper models (the turbo class, DEF-152)."""
    return "turbo" in (model_id or "").lower()


def _parakeet_bpe_vocab(tokens_path: str, out_dir: str) -> str:
    """Write the sentencepiece-style vocab sherpa-onnx needs to encode hotwords.

    The sherpa-onnx Parakeet export ships tokens.txt but no bpe.vocab. Its ids
    match NVIDIA's BPE tokenizer 1:1 (checked 2026-10-16, 8192 pieces), and
    sentencepiece BPE scores a piece by -merge rank, so "piece\\t-id" is the
    same file. Returns its path.
    """
    out = os.path.join(out_dir, "bpe.vocab")
    if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(tokens_path):
        return out
    lines = []
    with open(tokens_path, encoding="utf-8") as f:
        for line in f:
            piece, _, idx = line.rstrip("\n").rpartition(" ")
            if piece and idx.isdigit():
                lines.append(f"{piece}\t{-int(idx)}\n")
    os.makedirs(out_dir, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.writelines(lines)
    return out


def _init_parakeet(model_dir: str, threads: int, initial_prompt: str) -> None:
    """Load the Parakeet recognizer; the glossary becomes hotwords (beam search)."""
    global _parakeet
    import sherpa_onnx
    from platformdirs import user_cache_dir

    files = {name: os.path.join(model_dir, f"{name}.int8.onnx")
             for name in ("encoder", "decoder", "joiner")}
    files["tokens"] = os.path.join(model_dir, "tokens.txt")
    missing = [p for p in files.values() if not os.path.exists(p)]
    if missing:
        _log(f"FATAL: Parakeet model file(s) not found: {', '.join(missing)}")
        _log("Download sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8.tar.bz2 from "
             "https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models "
             "and set stt.local.parakeet_dir to the extracted folder.")
        sys.exit(1)

    kwargs = dict(**files, num_threads=threads, sample_rate=DEFAULT_SAMPLE_RATE,
                  feature_dim=128, model_type="nemo_transducer",
                  decoding_method="greedy_search")
    hotwords = initial_prompt.split()
    if hotwords:
        # Hotwords only work with modified_beam_search (sherpa-onnx 1.12,
        # offline-recognizer-transducer-nemo-impl.h). Generated files go to the
        # cache dir: the model dir may belong to another app and be read-only.
        cache = os.path.join(user_cache_dir("heyvox"), "parakeet")
        os.makedirs(cache, exist_ok=True)
        hw_file = os.path.join(cache, "hotwords.txt")
        with open(hw_file, "w", encoding="utf-8") as f:
            f.write("\n".join(hotwords) + "\n")
        kwargs.update(decoding_method="modified_beam_search", hotwords_file=hw_file,
                      hotwords_score=1.5, modeling_unit="bpe",
                      bpe_vocab=_parakeet_bpe_vocab(files["tokens"], cache))
    t0 = time.perf_counter()
    _parakeet = sherpa_onnx.OfflineRecognizer.from_transducer(**kwargs)
    _log(f"Local STT ready (Parakeet sherpa-onnx CPU int8, {threads} threads, "
         f"hotwords={len(hotwords)}, loaded in {time.perf_counter() - t0:.1f}s)")


def _split_at_pauses(samples: np.ndarray, sample_rate: int) -> list[np.ndarray]:
    """Cut audio into <= _PARAKEET_CHUNK_SECS pieces, each ending at the quietest
    100 ms in the last _PARAKEET_CUT_SEARCH_SECS, so cuts land between words."""
    max_len = int(_PARAKEET_CHUNK_SECS * sample_rate)
    search = int(_PARAKEET_CUT_SEARCH_SECS * sample_rate)
    win = sample_rate // 10
    chunks = []
    start = 0
    while len(samples) - start > max_len:
        lo = start + max_len - search
        region = samples[lo:start + max_len]
        n = len(region) // win
        energy = (region[:n * win].reshape(n, win) ** 2).mean(axis=1)
        cut = lo + int(np.argmin(energy)) * win + win // 2
        chunks.append(samples[start:cut])
        start = cut
    chunks.append(samples[start:])
    return chunks


def _parakeet_transcribe(samples: np.ndarray, sample_rate: int) -> str:
    _boost_transcribe_thread_priority()
    pad = np.zeros(int(_PARAKEET_PAD_SECS * sample_rate), dtype=np.float32)
    parts = []
    for chunk in _split_at_pauses(samples, sample_rate):
        stream = _parakeet.create_stream()
        stream.accept_waveform(sample_rate, np.concatenate([pad, chunk, pad]))
        _parakeet.decode_stream(stream)
        text = stream.result.text.strip()
        if text:
            parts.append(text)
    return " ".join(parts)


def _configure_fallback(label: str, mlx_model: str, language: str,
                        initial_prompt: str, unload_secs: float) -> None:
    """Set up the MLX model as lazy second engine: like engine "mlx" without
    preload and with a short idle unload. Same glossary gate (DEF-152)."""
    global _mlx_model_id, _mlx_load_ref, _mlx_language, _mlx_initial_prompt, _mlx_unload_secs
    _mlx_model_id = mlx_model
    _mlx_load_ref = ""
    _mlx_language = language
    _mlx_initial_prompt = initial_prompt if _model_supports_glossary(mlx_model) else ""
    _mlx_unload_secs = min(unload_secs, _FALLBACK_UNLOAD_SECS) \
        if unload_secs > 0 else _FALLBACK_UNLOAD_SECS
    _log(f"{label} fallback: {mlx_model} (lazy, unload={int(_mlx_unload_secs)}s)")


def _init_cohere(language: str, unload_secs: float) -> bool:
    """Create the Cohere service. False when it cannot be used on this machine."""
    global _cohere, _cohere_names
    from heyvox.audio import cohere, name_fix

    _cohere = None
    if not cohere.is_prepared():
        _log("ERROR: Cohere Transcribe is not installed. Run: "
             f"{sys.executable} -m heyvox.audio.cohere prepare")
        return False
    if language and language not in cohere.LANGUAGES:
        _log(f"ERROR: Cohere Transcribe does not support language {language!r} "
             f"(supported: {', '.join(cohere.LANGUAGES)})")
        return False
    try:
        _cohere_names = name_fix.load_names()
    except Exception as e:
        _log(f"WARNING: no name correction, glossary unreadable: {e}")
        _cohere_names = {}
    _cohere = cohere.Service(unload_secs=unload_secs if unload_secs > 0 else 300.0, log=_log)
    _log(f"Local STT configured (Cohere Transcribe 2, own process, "
         f"lang={language or 'auto'}, names={len(_cohere_names)}, unload={int(unload_secs)}s)")
    return True


def _start_cohere() -> None:
    try:
        _cohere.start()
    except Exception as e:
        _log(f"ERROR: could not start Cohere Transcribe: {e}")


def _cohere_transcribe(audio: np.ndarray, language: str, sample_rate: int) -> str | None:
    """Transcribe with Cohere. None: it failed, ask the fallback model.

    An empty or improbable result is final and not passed on. Measured
    2026-12-20 on 46 badly damaged recordings that Cohere gave up on: Whisper got
    at best half the words back, in 4 of them, and for 17 others it invented a
    sentence that passes the text checks.
    """
    secs = len(audio) / sample_rate
    if audio.min() == audio.max():
        _log("Cohere: constant signal, no speech")
        return ""
    if not _wait_for_orphan("cohere", 0.0):
        _log("ERROR: previous timed-out Cohere transcription still running")
        return None
    # A loaded fallback model answers at once; otherwise waiting is faster.
    load_wait = 0.0 if _mlx_loaded.is_set() else _COHERE_LOAD_WAIT
    limit = load_wait + _COHERE_TIMEOUT_BASE + _COHERE_TIMEOUT_PER_SEC * secs
    try:
        result = _run_with_timeout(
            lambda: _cohere.transcribe(audio, language, load_wait), limit, key="cohere")
    except FuturesTimeout:
        _log(f"ERROR: Cohere transcription timed out after {limit:.0f}s, ending its process")
        _cohere.kill()  # closes the pipe, which also ends the abandoned thread
        return None
    except Exception as e:
        _log(f"ERROR: Cohere transcription failed: {e}")
        return None
    if result.text and result.confidence >= _COHERE_MIN_CONFIDENCE:
        from heyvox.audio.name_fix import correct_names
        return correct_names(result.text, _cohere_names, _log)
    _log(f"Cohere heard no speech in {secs:.1f}s (confidence={result.confidence:.2f}, "
         f"{len(result.text)} chars discarded)")
    return ""


def last_engine() -> str:
    """Engine that produced the last transcript ("mlx" after a fallback)."""
    return _last_engine


def init_local_stt(
    engine: str = "mlx",
    mlx_model: str = "mlx-community/whisper-small-mlx",
    model_dir: str = "",
    language: str = "",
    threads: int = 4,
    log_fn: Callable[[str], None] | None = None,
    initial_prompt: str = "",
    unload_secs: float = 300.0,
    parakeet_dir: str = "",
    parakeet_fallback: bool = True,
) -> None:
    """Initialize local STT engine.

    For MLX: stores config but does NOT load the model (lazy loading).
    For sherpa and parakeet: loads immediately.
    For cohere: starts nothing yet; preload_model() starts its process.

    Args:
        engine: "mlx" (Metal GPU), "sherpa" (CPU int8), "parakeet" (CPU int8)
            or "cohere" (Metal GPU, own process).
        mlx_model: HuggingFace repo ID for MLX model.
        model_dir: Directory containing sherpa-onnx model files.
        language: Language code (e.g. "en") or "" for auto-detect.
        threads: CPU thread count for sherpa backend.
        log_fn: Optional callable(str) for log messages. Defaults to print.
        initial_prompt: Rendered glossary string for MLX Whisper biasing (Phase 16).
        unload_secs: Idle seconds before the MLX model is unloaded from RAM.
        parakeet_dir: Directory with the sherpa-onnx Parakeet int8 export.
        parakeet_fallback: Re-run empty Parakeet results with ``mlx_model``.
    """
    global _recognizer, _mlx_model_id, _mlx_language, _log_fn, _mlx_initial_prompt
    global _mlx_unload_secs, _mlx_load_ref, _engine, _parakeet_fallback, _cohere
    _log_fn = log_fn
    _engine = engine
    _cohere = None

    if engine == "parakeet":
        try:
            import sherpa_onnx  # noqa: F401
        except ImportError:
            _log("ERROR: sherpa-onnx is not installed. Install with: pip install sherpa-onnx>=1.0")
            sys.exit(1)
        _init_parakeet(parakeet_dir, threads, initial_prompt)
        _parakeet_fallback = parakeet_fallback
        if parakeet_fallback:
            _configure_fallback("Parakeet", mlx_model, language, initial_prompt, unload_secs)
        return

    if engine == "cohere":
        if _init_cohere(language, unload_secs):
            _configure_fallback("Cohere", mlx_model, language, initial_prompt, unload_secs)
            return
        # Dictation has to keep working: run as engine "mlx" from here on.
        _log(f"Using {mlx_model} instead of Cohere Transcribe")
        _engine = engine = "mlx"

    if engine == "mlx":
        _mlx_model_id = mlx_model
        _mlx_load_ref = ""  # DEF-179: force pin re-resolution on (re)configure
        _mlx_language = language
        # DEF-152 model-gate: only turbo-class models survive the glossary prompt.
        if initial_prompt and not _model_supports_glossary(mlx_model):
            _log(f"glossary DISABLED for prompt-fragile model {mlx_model} "
                 f"(DEF-152 — only turbo-class models are prompt-robust); biasing skipped")
            _mlx_initial_prompt = ""
        else:
            _mlx_initial_prompt = initial_prompt
        if unload_secs > 0:
            _mlx_unload_secs = unload_secs
        _log(f"Local STT configured (MLX Metal GPU, lazy load, "
             f"lang={'auto' if not language else language}, "
             f"glossary={'on' if _mlx_initial_prompt else 'off'}, "
             f"unload={int(_mlx_unload_secs)}s)")
    else:
        try:
            import sherpa_onnx
        except ImportError:
            _log("ERROR: sherpa-onnx is not installed. Install with: pip install sherpa-onnx>=1.0")
            _log("This is required for STT on Intel Macs (or as fallback on Apple Silicon).")
            sys.exit(1)

        encoder = os.path.join(model_dir, "small-encoder.int8.onnx")
        decoder = os.path.join(model_dir, "small-decoder.int8.onnx")
        tokens = os.path.join(model_dir, "small-tokens.txt")

        for f in [encoder, decoder, tokens]:
            if not os.path.exists(f):
                _log(f"FATAL: Whisper model file not found: {f}")
                _log("Download from: https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models")
                sys.exit(1)

        kwargs = dict(
            encoder=encoder,
            decoder=decoder,
            tokens=tokens,
            num_threads=threads,
            task="transcribe",
        )
        if language:
            kwargs["language"] = language

        _recognizer = sherpa_onnx.OfflineRecognizer.from_whisper(**kwargs)
        _log(f"Local STT ready (sherpa-onnx CPU int8, lang={'auto' if not language else language})")


def transcribe_audio(
    audio_chunks: list[np.ndarray],
    engine: str = "mlx",
    mlx_model: str = "mlx-community/whisper-small-mlx",
    language: str = "",
    sample_rate: int = DEFAULT_SAMPLE_RATE,
) -> str:
    """Transcribe recorded audio chunks using the configured engine.

    For MLX: loads model on first call if not already loaded (lazy).

    Args:
        audio_chunks: List of numpy int16 arrays from the mic stream.
        engine: must match what init_local_stt used.
        mlx_model: HuggingFace repo ID (only used for "mlx" engine).
        language: Language code or "" for auto-detect.
        sample_rate: Sample rate of the audio (Hz).

    Returns:
        Transcribed text string (stripped), or "" if audio_chunks is empty.
    """
    global _mlx_last_use, _last_engine
    if not audio_chunks:
        return ""

    audio = np.concatenate(audio_chunks)
    if engine == "cohere":
        if _cohere is not None and len(audio):
            _last_engine = "cohere"
            answer = _cohere_transcribe(audio, language, sample_rate)
            if answer is not None:
                return answer
            _log(f"Falling back to {_mlx_model_id}")
        return transcribe_audio(audio_chunks, engine="mlx", mlx_model=_mlx_model_id or mlx_model,
                                language=language, sample_rate=sample_rate)
    _last_engine = engine

    samples = audio.astype(np.float32) / 32768.0

    if engine == "parakeet":
        if _parakeet is None:
            _log("ERROR: Parakeet not initialized — call init_local_stt(engine='parakeet')")
            return ""
        # DEF-221: same orphan gate as the other engines. DEF-275: with the
        # fallback on, don't wait for a hung Parakeet decode, go to MLX now.
        text = ""
        if not _wait_for_orphan("parakeet", 0.0 if _parakeet_fallback else _ORPHAN_WAIT_SECS):
            _log("ERROR: previous timed-out Parakeet transcription still running — "
                 "skipping Parakeet for this transcription")
        else:
            try:
                text = _run_with_timeout(
                    lambda: _parakeet_transcribe(samples, sample_rate),
                    _TRANSCRIBE_TIMEOUT, key="parakeet")
            except FuturesTimeout:
                _log(f"ERROR: Parakeet transcription timed out after {_TRANSCRIBE_TIMEOUT}s")
            except Exception as e:
                _log(f"ERROR: Parakeet transcription failed: {e}")
        audio_secs = len(samples) / sample_rate
        if not text and _parakeet_fallback and audio_secs >= _PARAKEET_FALLBACK_MIN_SECS:
            _log(f"Parakeet returned nothing for {audio_secs:.1f}s audio — "
                 f"falling back to {_mlx_model_id}")
            text = transcribe_audio(audio_chunks, engine="mlx", mlx_model=_mlx_model_id,
                                    language=language, sample_rate=sample_rate)
        return text

    if engine == "mlx":
        # DEF-081: hard 30s splits cut mid-sentence and leaked silence/partial
        # words into segment boundaries, producing repetition hallucinations
        # that `is_garbled()` then discarded. mlx_whisper.transcribe handles
        # long-form internally via 30s windows with proper context, so split
        # only above 4 minutes (safety net against memory ballooning for very
        # long recordings). Normal long dictations now use whole-file mode.
        split_after_secs = 240
        max_samples = split_after_secs * sample_rate
        segments = [samples[i:i + max_samples] for i in range(0, len(samples), max_samples)]
        if len(segments) > 1:
            _log(f"Long recording ({len(samples)/sample_rate:.1f}s), splitting into {len(segments)} segments for MLX")

        # Ensure model is loaded (blocks if preload hasn't finished yet).
        # B1: Always go through _mlx_loaded.wait() so the total block is
        # bounded by _LOAD_TIMEOUT, regardless of whether a background
        # preload thread is already running or we trigger the load here.
        if _mlx_unavailable:
            _log("ERROR: MLX unavailable (mlx-whisper not installed). Set "
                 "stt.local.engine to 'sherpa' on Intel Macs, or install "
                 "heyvox[apple-silicon].")
            return ""
        if not _mlx_loaded.is_set():
            threading.Thread(target=_load_mlx_model, daemon=True).start()
        # Poll for load, but bail the instant the load thread reports mlx-whisper
        # is unavailable — otherwise a missing import blocks the full
        # _LOAD_TIMEOUT (120s) on the first dictation before failing (DEF-175).
        _deadline = time.time() + _LOAD_TIMEOUT
        while not _mlx_loaded.is_set():
            if _mlx_unavailable:
                _log("ERROR: MLX unavailable (mlx-whisper not installed) — set "
                     "stt.local.engine to 'sherpa' or install heyvox[apple-silicon].")
                return ""
            if time.time() > _deadline:
                _log(f"ERROR: MLX model failed to load within {_LOAD_TIMEOUT}s")
                return ""
            time.sleep(0.1)

        try:
            import mlx_whisper
        except ImportError:
            _log("ERROR: mlx-whisper is not installed. Install with: pip install 'heyvox[apple-silicon]'")
            return ""
        kwargs = dict(path_or_hf_repo=_mlx_load_ref or _mlx_model_id or mlx_model)
        if _mlx_language or language:
            kwargs["language"] = _mlx_language or language
        # DEF-075: defensive Whisper config for interactive dictation.
        # condition_on_previous_text=True amplifies repetition loops across
        # segments; tighter compression_ratio + logprob thresholds let the
        # temperature fallback escape degenerate decoding sooner.
        kwargs["condition_on_previous_text"] = False
        kwargs["compression_ratio_threshold"] = 2.2
        kwargs["logprob_threshold"] = -0.8
        # DEF-195: cap the temperature fallback. mlx_whisper defaults to a
        # 6-step fallback (0.0..1.0); when the tightened thresholds above fail
        # on borderline audio (e.g. English terms inside German speech —
        # "Google Doc"→"Dugel-Dog"), Whisper re-decodes at EVERY step, so a
        # warm 0.3s decode balloons to 5-8s (measured RTF 3.2) AND still returns
        # garbage. Tightened 6→3→2 steps: the 07-08 3-step cap still left ~4.8s
        # low-load outliers (3 passes), so 07-09 dropped it to 2. The fallback
        # rarely rescues the garbage anyway (verified against real debug WAVs),
        # so fewer passes trade almost nothing for a lower ceiling. NOT a
        # mic-level issue: the fast clean clips measured quieter; the trigger is
        # decode-difficulty, not level.
        kwargs["temperature"] = (0.0, 0.2)
        # Phase 16: bias the first decode window toward the learned glossary. Engine-gated
        # (sherpa-onnx has no initial_prompt equivalent, Pitfall 5) AND model-gated to the
        # prompt-robust turbo class (DEF-152 — fragile models collapse under the prompt;
        # init already clears _mlx_initial_prompt for them, this is belt-and-suspenders).
        # With condition_on_previous_text=False (above) this only affects the first 30s window.
        if _mlx_initial_prompt and engine == "mlx" and _model_supports_glossary(_mlx_model_id or mlx_model):
            kwargs["initial_prompt"] = _mlx_initial_prompt

        # Run transcription with timeout to prevent hangs.
        # Use context manager so the executor waits for completion on success,
        # ensuring MLX memory is released before we continue. On timeout,
        # abandon the thread (it will finish eventually) but force-unload
        # the model to reclaim memory.
        global _mlx_transcribing
        _timed_out = False
        parts = []
        # DEF-221: if a previously timed-out worker is still running on the
        # shared model, wait (bounded) instead of inferring concurrently.
        if not _wait_for_orphan():
            _log(
                f"ERROR: previous timed-out transcription still running after "
                f"{_ORPHAN_WAIT_SECS:.0f}s — skipping this transcription"
            )
            return ""
        with _mlx_lock:
            _mlx_transcribing = True
        # DEF-266: wait out a reverify borrowing mlx_whisper's model slot. Taken
        # here, not in the worker, so the wait does not count against
        # _TRANSCRIBE_TIMEOUT. Lock order: load/unload take _mlx_lock, then
        # _holder_lock; this path never holds both, so it cannot deadlock them.
        if not _holder_lock.acquire(timeout=_LOAD_TIMEOUT):
            with _mlx_lock:
                _mlx_transcribing = False
            _log(f"ERROR: MLX model slot still busy after {_LOAD_TIMEOUT}s "
                 f"(reverify running?) — skipping this transcription")
            return ""
        def _run_mlx_transcribe(seg):
            _boost_transcribe_thread_priority()
            return mlx_whisper.transcribe(seg, **kwargs)

        try:
            for seg_idx, segment in enumerate(segments):
                # DEF-221: _run_with_timeout, NOT `with ThreadPoolExecutor` —
                # the context manager's exit joined the wedged worker and
                # nullified the timeout.
                result = _run_with_timeout(
                    lambda seg=segment: _run_mlx_transcribe(seg),
                    _TRANSCRIBE_TIMEOUT,
                )
                text = result["text"].strip()
                if text:
                    parts.append(text)
                if len(segments) > 1:
                    _log(f"Segment {seg_idx+1}/{len(segments)}: {len(text)} chars")
        except FuturesTimeout:
            _timed_out = True
            _log(f"ERROR: MLX transcription timed out after {_TRANSCRIBE_TIMEOUT}s")
            # Reclaim cached buffers (the orphaned worker keeps the model itself)
            _release_mlx_cache()
            # Return whatever we transcribed so far
            return " ".join(parts)
        except Exception as e:
            _log(f"ERROR: MLX transcription failed: {e}")
            return " ".join(parts)
        finally:
            _holder_lock.release()
            with _mlx_lock:
                _mlx_transcribing = False

        _release_mlx_cache()  # DEF-265: keep the footprint at the model's size
        with _mlx_lock:
            _mlx_last_use = time.time()
            _schedule_unload()  # Reset the idle timer
        return " ".join(parts)
    else:
        # sherpa-onnx: split into <=30s segments (Whisper's input limit).
        # B2: Wrap the entire sherpa transcription loop in a thread with
        # _TRANSCRIBE_TIMEOUT to match the protection the MLX path has.
        def _sherpa_transcribe() -> str:
            _boost_transcribe_thread_priority()
            max_samples = 30 * sample_rate
            parts = []
            for i in range(0, len(samples), max_samples):
                chunk = samples[i:i + max_samples]
                stream = _recognizer.create_stream()
                stream.accept_waveform(sample_rate, chunk)
                _recognizer.decode_stream(stream)
                text = stream.result.text.strip()
                if text:
                    parts.append(text)
            return " ".join(parts)

        # DEF-221: same orphan gate as the MLX path — never infer concurrently
        # with an abandoned worker on the shared recognizer.
        if not _wait_for_orphan("sherpa"):
            _log(
                f"ERROR: previous timed-out transcription still running after "
                f"{_ORPHAN_WAIT_SECS:.0f}s — skipping this transcription"
            )
            return ""
        try:
            # DEF-221: see _run_with_timeout — the previous `with` form joined
            # the wedged worker on exit, nullifying the timeout.
            return _run_with_timeout(_sherpa_transcribe, _TRANSCRIBE_TIMEOUT, key="sherpa")
        except FuturesTimeout:
            _log(f"ERROR: Sherpa transcription timed out after {_TRANSCRIBE_TIMEOUT}s")
            return ""
        except Exception as e:
            _log(f"ERROR: Sherpa transcription failed: {e}")
            return ""


def model_loaded() -> bool:
    """Return True if the configured engine's model is currently loaded.

    recording.py uses it as the warm/cold tag of the live engine, test_stress.py
    for memory introspection.
    """
    if _engine == "parakeet":
        return _parakeet is not None
    if _cohere is not None:
        return _cohere.ready()
    return _mlx_loaded.is_set()


def memory_mb() -> float:
    """Return approximate memory used by the STT model (MB).

    Kept for test_stress.py memory introspection.
    """
    if _mlx_loaded.is_set():
        return 855.0  # Measured: whisper-small-mlx baseline
    return 0.0
