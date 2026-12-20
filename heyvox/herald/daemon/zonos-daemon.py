#!/usr/bin/env python3
"""ZONOS3 daemon: German voices via Zyphra's MLX server.

Speaks the same protocol as qwen-daemon.py (Unix socket, PID lock, idle
timeout) and runs Zyphra's HTTP server as a child process on a free localhost
port. The child has its own virtualenv (see heyvox.herald.zonos), so HeyVox's
mlx version stays untouched. The idle timeout ends both processes and frees
the model memory.

  {"text": "...", "voice": "clara", "output": "/tmp/out.wav"}
  -> {"ok": true, "duration": 1.23, "parts": 3} or {"ok": false, "error": "..."}

Runs with HeyVox's own interpreter (not the ZONOS virtualenv).
"""

import fcntl
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import wave

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

from heyvox.audio.normalize import normalize_samples_float32  # noqa: E402
from heyvox.constants import ZONOS_DAEMON_PID as PID_FILE  # noqa: E402
from heyvox.constants import ZONOS_DAEMON_SOCK as SOCKET_PATH  # noqa: E402
from heyvox.herald import german_text, zonos  # noqa: E402

IDLE_TIMEOUT = int(os.environ.get("ZONOS_IDLE_TIMEOUT", "600"))
START_TIMEOUT = 60.0
REQUEST_TIMEOUT = 60.0
# Longest pair of sentences sent as one request (the server stops at 60 s).
MAX_PAIR_CHARS = 300

last_activity = time.time()
shutdown_event = threading.Event()
_pid_lock_fd = None


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] zonos-daemon: {msg}", file=sys.stderr, flush=True)


# --- Child server ---

class Server:
    """Zyphra's server as a child process."""

    def __init__(self):
        self.proc = None
        self.url = ""
        self._codes = {}

    def start(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        t0 = time.time()
        self.proc = subprocess.Popen(
            zonos.server_command(port),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=sys.stderr,
            cwd=zonos.repo_dir(),
        )
        while time.time() - t0 < START_TIMEOUT:
            if self.proc.poll() is not None:
                raise RuntimeError(f"ZONOS server exited with code {self.proc.returncode}")
            try:
                urllib.request.urlopen(f"{self.url}/v2/capabilities", timeout=2).read()
                log(f"server ready after {time.time() - t0:.1f}s (pid={self.proc.pid})")
                return
            except (urllib.error.URLError, OSError):
                time.sleep(0.1)
        self.stop()
        raise RuntimeError(f"ZONOS server not ready after {START_TIMEOUT:.0f}s")

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        if not self.alive():
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)

    def codes(self, voice):
        if voice not in self._codes:
            self._codes[voice] = np.load(zonos.voice_codes_path(voice), allow_pickle=False).tolist()
        return self._codes[voice]

    def synthesize(self, text, voice):
        """Return (float32 samples, sample rate) for one sentence."""
        body = {
            "text": text, "language": "de", "stream": False, "format": "wav",
            # Reference codes, not an embedding: see heyvox.herald.zonos.
            "speaker_mode": "reference", "speaker_reference_codes": self.codes(voice),
            "laci": True,
        }
        req = urllib.request.Request(
            f"{self.url}/v2/generate", json.dumps(body).encode(), {"Content-Type": "application/json"},
        )
        try:
            data = urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT).read()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"HTTP {exc.code}: {exc.read()[:300]!r}") from exc
        with wave.open(io.BytesIO(data)) as wf:
            pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)
            return pcm.astype(np.float32) / 32767.0, wf.getframerate()


# --- Generation ---

def split_sentences(text):
    return [p.strip() for p in re.split(r"(?<=[.!?])\s+", text.strip()) if p.strip()]


def group_sentences(sentences):
    """First sentence alone (fast first sound), then pairs.

    Every request is a new take with its own pitch and timbre, so fewer and
    longer requests sound more like one speaker (similarity 0.78 vs 0.70).
    """
    groups = sentences[:1]
    open_pair = False
    for sentence in sentences[1:]:
        if open_pair and len(groups[-1]) + len(sentence) < MAX_PAIR_CHARS:
            groups[-1] += " " + sentence
            open_pair = False
        else:
            groups.append(sentence)
            open_pair = True
    return groups


def speed_up(samples, rate, factor):
    """Shorten speech by ``factor`` at the same pitch (WSOLA).

    Not done with the model's own speaking_rate: that cuts off sentence ends
    (10 of 32 short sentences at the rate needed here; 0 of 32 this way).
    """
    frame = int(rate * 0.04) // 2 * 2
    hop, search = frame // 2, int(rate * 0.01)
    if factor == 1.0 or len(samples) < 4 * frame:
        return samples
    window = np.hanning(frame + 1)[:-1].astype(np.float32)
    count = int(np.ceil(len(samples) / factor / hop)) + 1
    padded = np.concatenate([np.zeros(search, np.float32), samples, np.zeros(2 * frame + 2 * search, np.float32)])
    out = np.zeros(count * hop + frame, np.float32)
    weight = np.zeros_like(out)
    last = len(padded) - frame
    previous = None
    for i in range(count):
        ideal = min(int(i * hop * factor) + search, last)
        start = ideal
        if previous is not None and previous + hop <= last:
            # Continue where the last frame would naturally have gone on.
            target = padded[previous + hop:previous + hop + frame]
            low = max(0, ideal - search)
            region = padded[low:min(len(padded), ideal + search + frame)]
            score = np.correlate(region, target, "valid")
            energy = np.convolve(region ** 2, np.ones(frame, np.float32), "valid")
            start = low + int(np.argmax(score / np.sqrt(np.maximum(energy, 0) + 1e-6)))
        out[i * hop:i * hop + frame] += padded[start:start + frame] * window
        weight[i * hop:i * hop + frame] += window
        previous = start
    return (out / np.maximum(weight, 1e-3))[:int(len(samples) / factor)]


def write_wav(path, samples, sample_rate):
    """Write atomically: the worker enqueues a part as soon as the file exists."""
    tmp = f"{path}.tmp"
    with wave.open(tmp, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes((np.clip(samples, -1.0, 1.0) * 32767).astype(np.int16).tobytes())
    os.replace(tmp, path)


def generate_tts(server, text, voice, output_path, speed=1.0):
    t0 = time.time()
    if not server.alive():
        log("server is gone, restarting it")
        server.start()
    # Expand abbreviations first: "z. B." must not end a sentence.
    parts = group_sentences(split_sentences(german_text.prepare_zonos(text)))
    if not parts:
        return {"ok": False, "error": "empty text"}
    base = output_path.removesuffix(".wav")
    audio_len = 0.0
    for i, sentence in enumerate(parts, start=1):
        samples, rate = server.synthesize(sentence, voice)
        samples = speed_up(samples, rate, speed)
        path = output_path if i == 1 else f"{base}.part{i}.wav"
        write_wav(path, normalize_samples_float32(samples), rate)
        audio_len += len(samples) / rate
        if i == 1:
            log(f"part 1 after {time.time() - t0:.2f}s")
    duration = time.time() - t0
    log(f"generated {audio_len:.1f}s in {duration:.2f}s ({len(parts)} parts, voice={voice})")
    return {"ok": True, "duration": duration, "audio_length": audio_len, "parts": len(parts)}


# --- Client handling ---

def handle_client(conn, server):
    global last_activity
    last_activity = time.time()
    try:
        conn.settimeout(10.0)
        raw, request = b"", None
        while request is None:
            chunk = conn.recv(4096)
            if not chunk:
                return
            raw += chunk
            try:
                request = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
        if request.get("action") == "ping":
            # A dead child is no reason to say no: the next request restarts it.
            response = {"ok": True, "engine": "zonos3-mlx"}
        else:
            voice = request.get("voice")
            response = generate_tts(
                server, request.get("text", ""),
                voice if voice in zonos.VOICES else zonos.DEFAULT_VOICE, request["output"],
                float(request.get("speed", 1.0)),
            )
    except Exception as exc:
        log(f"request failed: {exc}")
        response = {"ok": False, "error": str(exc)}
    finally:
        last_activity = time.time()
    try:
        conn.sendall(json.dumps(response).encode("utf-8"))
    except OSError as exc:
        log(f"could not answer client: {exc}")


# --- Lifecycle ---

def acquire_pid_lock():
    """flock on the PID file, taken before the model loads (as in DEF-062)."""
    global _pid_lock_fd
    _pid_lock_fd = os.open(PID_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(_pid_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another zonos-daemon holds the PID lock, exiting")
        sys.exit(0)
    os.ftruncate(_pid_lock_fd, 0)
    os.pwrite(_pid_lock_fd, f"{os.getpid()}\n".encode(), 0)


def main():
    try:
        os.setpgrp()
    except OSError:
        pass
    acquire_pid_lock()

    def handle_signal(signum, frame):
        shutdown_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    server = Server()
    listener = None
    try:
        server.start()
        # First request compiles the graph; do it before anyone waits for it.
        server.synthesize("Hallo, ich bin bereit.", zonos.DEFAULT_VOICE)
        try:
            os.unlink(SOCKET_PATH)
        except FileNotFoundError:
            pass
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(SOCKET_PATH)
        os.chmod(SOCKET_PATH, 0o600)
        listener.listen(4)
        listener.settimeout(2.0)
        log(f"listening on {SOCKET_PATH} (idle timeout {IDLE_TIMEOUT}s)")
        while not shutdown_event.is_set():
            if time.time() - last_activity > IDLE_TIMEOUT:
                log(f"idle for {IDLE_TIMEOUT}s, shutting down")
                break
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            with conn:
                handle_client(conn, server)
    finally:
        if listener is not None:
            listener.close()
            for path in (SOCKET_PATH, PID_FILE):
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
        server.stop()
        log("stopped")


if __name__ == "__main__":
    main()
