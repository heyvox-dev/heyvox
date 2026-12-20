"""Model process for Cohere Transcribe 2, started by heyvox.audio.cohere.

Runs in the model's own virtualenv, where heyvox is not installed, so it
imports nothing from it. Requests arrive on stdin as one JSON line followed by
16 kHz mono int16 samples, answers leave on stdout as one JSON line each:

    {"bytes": 64000, "language": "de"}\\n<64000 bytes>
    {"text": "...", "confidence": [-0.05], "secs": 0.3, "mb": 2540}

Never print text of a dictation: stderr ends up in the listener's log.
"""

import ctypes
import json
import os
import queue
import sys
import threading
import time

SAMPLE_RATE = 16000
# mlx keeps freed buffers for reuse without a limit; 64 MB costs no speed.
MLX_CACHE_BYTES = 64 * 1024 * 1024
# The model decodes chunks of up to 35 s and stops only at its end token.
# Dictations use at most 6 tokens per second of audio, so this bounds a loop.
CHUNK_SECS = 35
TOKENS_PER_SEC = 12
QOS_CLASS_USER_INITIATED = 0x19


def token_limit(audio_secs):
    return 32 + int(TOKENS_PER_SEC * min(audio_secs, CHUNK_SECS))


def read_requests(stream, requests):
    """Put (header, samples) on the queue; end the process when stdin closes."""
    while True:
        line = stream.readline()
        if not line:
            break
        header = json.loads(line)
        data = stream.read(header["bytes"])
        if len(data) < header["bytes"]:
            break
        requests.put((header, data))
    os._exit(0)  # the main thread may be inside a decode


class ConfidenceMeter:
    """Collects the log-probability of every chosen token, per audio chunk."""

    def __init__(self, model, mx):
        self.chunks = []
        decode = model.decode

        def measured(ids, memory, valid, cache):
            logits = decode(ids, memory, valid, cache)
            last = logits[:, -1].astype(mx.float32)
            if ids.shape[1] > 1:  # the prompt: a new chunk starts
                self.chunks.append([])
            self.chunks[-1].append(float((mx.max(last, -1) - mx.logsumexp(last, -1)).item()))
            return logits

        model.decode = measured

    def take(self):
        means = [round(sum(c) / len(c), 3) for c in self.chunks if c]
        self.chunks = []
        return means


def main():
    # Libraries may print to stdout; answers go to a private copy of it.
    answers = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)

    def answer(message):
        answers.write(json.dumps(message, ensure_ascii=False) + "\n")
        answers.flush()

    requests = queue.Queue()
    threading.Thread(target=read_requests, args=(sys.stdin.buffer, requests), daemon=True).start()
    try:
        # As in heyvox.audio.stt (DEF-171): tokens are picked one by one in
        # Python, so a busy machine slows the decode at default priority.
        ctypes.CDLL(None).pthread_set_qos_class_self_np(QOS_CLASS_USER_INITIATED, 0)
    except (OSError, AttributeError):
        pass

    import mlx.core as mx
    import numpy as np
    from mlx_audio.stt.utils import load_model

    def megabytes():
        return (mx.get_active_memory() + mx.get_cache_memory()) // 2**20

    def generate(samples, language):
        return model.generate(
            samples, language=language, transcript_mode="clean",
            max_tokens=token_limit(len(samples) / SAMPLE_RATE),
        ).text.strip()

    try:
        mx.set_cache_limit(MLX_CACHE_BYTES)
        model = load_model(sys.argv[1])
        meter = ConfidenceMeter(model, mx)
        # The first decode compiles the graph; do it before anyone waits.
        generate(np.zeros(3 * SAMPLE_RATE, dtype=np.float32), "auto")
        meter.take()
    except Exception as exc:
        answer({"error": f"{type(exc).__name__}: {exc}"})
        raise
    answer({"ready": True, "mb": megabytes()})

    while True:
        header, data = requests.get()
        t0 = time.perf_counter()
        try:
            samples = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0
            text = generate(samples, header["language"])
            answer({"text": text, "confidence": meter.take(),
                    "secs": round(time.perf_counter() - t0, 3), "mb": megabytes()})
        except Exception as exc:
            meter.take()
            answer({"error": f"{type(exc).__name__}: {exc}"})


if __name__ == "__main__":
    main()
