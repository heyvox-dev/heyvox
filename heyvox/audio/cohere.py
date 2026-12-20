"""Cohere Transcribe 2 (2B, 8 bit): installation and the model process.

The model needs mlx-audio >= 0.6.10, newer than what HeyVox's voices run on,
so it lives in its own virtualenv and its own process:

    <cache>/cohere/<revision>/venv     hash-pinned packages (cohere-requirements.txt)
    <cache>/cohere/<revision>/model    weights at the pinned HF revision

    python -m heyvox.audio.cohere prepare     # 2.4 GB model, 0.5 GB virtualenv

The process (``cohere_worker.py``) belongs to the listener and talks over its
stdin and stdout. Only the listener transcribes, so there is no socket, lock
file or ping, and a listener that dies in any way closes the pipe, which ends
the worker. A hung decode is ended with SIGKILL, and ending the process is also
what returns the memory.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

MODEL_REPO = "mlx-community/cohere-transcribe-2.0-8bit"
PYTHON_VERSION = "3.12"
LANGUAGES = ("ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh")

_REQUIREMENTS = Path(__file__).with_name("cohere-requirements.txt")
_WORKER = Path(__file__).with_name("cohere_worker.py")


# --- Installation ---

def root() -> Path:
    env = os.environ.get("HEYVOX_COHERE_DIR")
    if env:
        return Path(env)
    from platformdirs import user_cache_dir

    from heyvox.model_pins import MODEL_REVISIONS

    return Path(user_cache_dir("heyvox")) / "cohere" / MODEL_REVISIONS[MODEL_REPO][:8]


def python_path() -> Path:
    return root() / "venv" / "bin" / "python"


def model_dir() -> Path:
    return root() / "model"


def _installed_marker() -> Path:
    """Copy of the requirements file, written last: an update reinstalls."""
    return root() / "venv" / "cohere-requirements.txt"


def is_prepared() -> bool:
    try:
        same_packages = _installed_marker().read_bytes() == _REQUIREMENTS.read_bytes()
    except OSError:
        return False
    return (
        same_packages
        and python_path().exists()
        and all((model_dir() / n).is_file() for n in ("model.safetensors", "config.json", "tokenizer.json"))
    )


def prepare(log: Callable[[str], None] = print) -> Path:
    """Install the virtualenv and the model if needed; return the root dir."""
    if is_prepared():
        return root()
    from huggingface_hub import snapshot_download

    from heyvox.model_pins import MODEL_REVISIONS

    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("Cohere Transcribe needs 'uv' on PATH (brew install uv)")
    root().mkdir(parents=True, exist_ok=True)
    log("cohere: building virtualenv")
    venv = root() / "venv"
    subprocess.run([uv, "venv", "-q", "--clear", "--python", PYTHON_VERSION, str(venv)],
                   check=True, stdout=sys.stderr)
    subprocess.run([uv, "pip", "install", "-q", "--python", str(python_path()),
                    "--require-hashes", "--only-binary", ":all:", "-r", str(_REQUIREMENTS)],
                   check=True, stdout=sys.stderr)
    log(f"cohere: fetching {MODEL_REPO}")
    snapshot_download(MODEL_REPO, revision=MODEL_REVISIONS[MODEL_REPO], local_dir=model_dir())
    shutil.copyfile(_REQUIREMENTS, _installed_marker())
    if not is_prepared():
        raise RuntimeError(f"Cohere Transcribe install incomplete in {root()}")
    log(f"cohere: ready in {root()}")
    return root()


# --- Model process ---

@dataclass
class Result:
    text: str
    # Mean token log-probability of the least certain part. Real dictations
    # score -0.17 or better, text invented on a constant signal -1.6.
    confidence: float


class _Worker:
    """One running worker process. ``started`` is set once it is ready or dead."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.ready = False
        self.proc = subprocess.Popen(
            # -I: no PYTHONPATH and no script directory on sys.path, where
            # HeyVox's own module names could shadow the virtualenv's packages.
            [str(python_path()), "-I", str(_WORKER), str(model_dir())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )

    def alive(self) -> bool:
        return self.proc.poll() is None

    def read(self) -> dict:
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("Cohere worker ended")
        answer = json.loads(line)
        if "error" in answer:
            raise RuntimeError(answer["error"])
        return answer

    def end(self, timeout: float = 3.0) -> None:
        """Ask the worker to exit by closing its stdin; kill it if it does not."""
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill()

    def kill(self) -> None:
        self.proc.kill()
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


class Service:
    """Starts, uses and ends the worker process. All methods are thread-safe."""

    def __init__(self, unload_secs: float = 300.0, log: Callable[[str], None] = print) -> None:
        self._unload_secs = unload_secs
        self._log = log
        self._lock = threading.Lock()       # guards _worker and _idle_timer
        self._exchange = threading.Lock()   # held while a request is running
        self._worker: _Worker | None = None
        self._idle_timer: threading.Timer | None = None

    def ready(self) -> bool:
        worker = self._worker
        return worker is not None and worker.ready and worker.alive()

    def start(self) -> None:
        """Start the worker unless it runs, and restart the idle countdown.

        Returns without waiting for the model to load.
        """
        with self._lock:
            self._restart_idle_timer()
            if self._worker is not None and self._worker.alive():
                return
            self._worker = worker = _Worker()
        threading.Thread(target=self._await_ready, args=(worker,), daemon=True).start()

    def _await_ready(self, worker: _Worker) -> None:
        t0 = time.monotonic()
        try:
            answer = worker.read()
            worker.ready = True
            self._log(f"Cohere Transcribe ready after {time.monotonic() - t0:.1f}s "
                      f"({answer.get('mb', 0)} MB, pid={worker.proc.pid})")
        except Exception as exc:
            self._log(f"ERROR: Cohere Transcribe did not start: {exc}")
        finally:
            worker.started.set()

    def transcribe(self, pcm: np.ndarray, language: str = "", load_wait: float = 0.0) -> Result:
        """Transcribe 16 kHz mono int16 audio.

        Raises RuntimeError when the model is not loaded within ``load_wait``
        seconds, when the worker dies or when it reports an error. A hung
        decode blocks; the caller bounds it and calls ``kill()``.
        """
        self.start()
        worker = self._worker
        if worker is None or not worker.started.wait(load_wait) or not worker.ready:
            raise RuntimeError("model not loaded")
        data = pcm.astype("<i2", copy=False).tobytes()
        header = json.dumps({"bytes": len(data), "language": language or "auto"})
        with self._exchange:
            try:
                worker.proc.stdin.write(header.encode() + b"\n" + data)
                worker.proc.stdin.flush()
                answer = worker.read()
            except (OSError, ValueError) as exc:  # ValueError: pipe closed by end()
                raise RuntimeError(f"Cohere worker gone: {exc}") from exc
            finally:
                with self._lock:
                    self._restart_idle_timer()
        return Result(answer["text"], min(answer["confidence"], default=0.0))

    def kill(self) -> None:
        """End a worker that does not answer. The next start() makes a new one."""
        with self._lock:
            worker, self._worker = self._worker, None
        if worker is not None:
            worker.kill()

    def stop(self) -> None:
        """End the worker and free its memory."""
        with self._lock:
            worker, self._worker = self._worker, None
            if self._idle_timer is not None:
                self._idle_timer.cancel()
        if worker is not None:
            worker.end()

    def _restart_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
        self._idle_timer = threading.Timer(self._unload_secs, self._idle)
        self._idle_timer.daemon = True
        self._idle_timer.start()

    def _idle(self) -> None:
        # A timer that fired just before start() restarted the countdown must
        # not end the worker that dictation is about to use.
        with self._lock:
            if threading.current_thread() is not self._idle_timer:
                return
            if self._exchange.locked():
                self._restart_idle_timer()
                return
            worker, self._worker = self._worker, None
        if worker is not None:
            worker.end()
            self._log(f"Cohere Transcribe ended after {self._unload_secs:.0f}s idle (memory freed)")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["prepare"]:
        prepare(log=lambda m: print(m, file=sys.stderr, flush=True))
        return 0
    if argv == ["path"]:
        print(root())
        return 0 if is_prepared() else 1
    print("usage: python -m heyvox.audio.cohere prepare|path", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
