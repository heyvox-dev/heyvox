"""Ask a fresh process whether a microphone delivers audio (DEF-295).

A USB headset that is switched off while its dongle stays plugged in reads as
exact zeros, and so does a healthy headset behind stale PortAudio state in a
long-running process (DEF-282). Only the second case is cured by restarting
HeyVox. A short-lived child process has a fresh PortAudio and tells them apart:
zeros there too mean the headset delivers nothing.

The child is the same interpreter, started by the listener, so macOS applies
the listener's microphone permission to it. It can be killed, so a hung audio
driver cannot take the listener down with it.

Child: ``python -m heyvox.audio.mic_check <device name> <rate> <chunk>`` prints
one JSON line ``{"status": "level" | "open-error" | "missing", ...}``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading

CHECK_TIMEOUT_SECS = 15.0
_FRAMES = 15  # ~1.2 s at 16 kHz / 1280, same as mic.probe_device_level


def measure(name: str, sample_rate: int, chunk_size: int) -> dict:
    """Open ``name`` in this process and return its peak level (child side)."""
    import numpy as np
    import pyaudio

    pa = pyaudio.PyAudio()
    index = None
    for i in range(pa.get_device_count()):
        info = pa.get_device_info_by_index(i)
        if info["maxInputChannels"] > 0 and info["name"].lower() == name.lower():
            index = i
            break
    if index is None:
        return {"status": "missing"}
    try:
        stream = pa.open(
            format=pyaudio.paInt16, channels=1, rate=sample_rate, input=True,
            input_device_index=index, frames_per_buffer=chunk_size,
        )
        peak = 0
        for _ in range(_FRAMES):
            data = np.frombuffer(
                stream.read(chunk_size, exception_on_overflow=False), dtype=np.int16
            )
            peak = max(peak, int(np.abs(data.astype(np.int32)).max()))
        return {"status": "level", "level": peak}
    except OSError as e:
        return {"status": "open-error", "error": str(e)}


class FreshProcessCheck:
    """Runs the child on its own thread; the main loop polls ``done``.

    ``status`` is "level", "open-error", "missing", "timeout" or "failed".
    """

    def __init__(self, name: str, sample_rate: int, chunk_size: int) -> None:
        self.name = name
        self.status = "failed"
        self.level = 0
        self.detail = ""
        self._finished = threading.Event()
        self._cmd = [
            sys.executable, "-m", "heyvox.audio.mic_check",
            name, str(sample_rate), str(chunk_size),
        ]

    def start(self) -> "FreshProcessCheck":
        threading.Thread(target=self._run, name="mic-fresh-check", daemon=True).start()
        return self

    @property
    def done(self) -> bool:
        return self._finished.is_set()

    def _run(self) -> None:
        try:
            proc = subprocess.run(
                self._cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=CHECK_TIMEOUT_SECS, text=True,
            )
            result = json.loads(proc.stdout.strip().splitlines()[-1])
            self.level = int(result.get("level", 0))
            self.detail = str(result.get("error", ""))
            self.status = result["status"]
        except subprocess.TimeoutExpired:
            self.status = "timeout"
        except Exception as e:
            self.status = "failed"
            self.detail = f"{type(e).__name__}: {e}"
        finally:
            self._finished.set()


if __name__ == "__main__":
    print(json.dumps(measure(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))), flush=True)
