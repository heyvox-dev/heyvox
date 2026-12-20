"""Tests for the Cohere Transcribe engine (issue #100).

The model needs 2.6 GB and its own virtualenv and is not in CI. stt.py is tested
with a fake service, the service with a fake worker process that speaks the real
protocol.
"""
import io
import queue
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from heyvox.audio import cohere, cohere_worker, stt
from heyvox.config import HeyvoxConfig

SR = 16000
MLX_MODEL = "mlx-community/whisper-large-v3-turbo-german-f16-q4"


# --- stt.py with a fake service ---

class _FakeService:
    def __init__(self, text="hallo welt", confidence=-0.05):
        self.text, self.confidence = text, confidence
        self.error = None
        self.hang = None
        self.calls = []
        self.killed = 0
        self.started = threading.Event()

    def transcribe(self, pcm, language="", load_wait=0.0):
        self.calls.append((len(pcm), language, load_wait))
        if self.hang:
            self.hang.wait(10)
            raise RuntimeError("worker ended")
        if self.error:
            raise self.error
        return cohere.Result(self.text, self.confidence)

    def kill(self):
        self.killed += 1
        if self.hang:
            self.hang.set()

    def start(self):
        self.started.set()

    def ready(self):
        return True


@pytest.fixture
def service(monkeypatch):
    fake = _FakeService()
    monkeypatch.setattr(stt, "_engine", "cohere")
    monkeypatch.setattr(stt, "_cohere", fake)
    monkeypatch.setattr(stt, "_cohere_names", {})
    monkeypatch.setattr(stt, "_mlx_model_id", MLX_MODEL)
    monkeypatch.setattr(stt, "_last_engine", "")
    monkeypatch.setattr(stt, "_mlx_loaded", threading.Event())
    return fake


@pytest.fixture
def mlx(monkeypatch):
    """Replace the MLX engine; returns the list of calls to it."""
    calls = []
    real = stt.transcribe_audio

    def fake(chunks, engine="mlx", **kw):
        if engine == "mlx":
            calls.append(kw["mlx_model"])
            stt._last_engine = "mlx"
            return "vom fallback"
        return real(chunks, engine=engine, **kw)

    monkeypatch.setattr(stt, "transcribe_audio", fake)
    return calls


def _speech(secs=3.0):
    rng = np.random.default_rng(0)
    return [(rng.standard_normal(int(secs * SR)) * 1000).astype(np.int16)]


def _transcribe(chunks):
    return stt.transcribe_audio(chunks, engine="cohere", language="de")


def test_transcribes_the_whole_recording(service, mlx):
    assert _transcribe(_speech(1) + _speech(2)) == "hallo welt"
    assert service.calls == [(3 * SR, "de", stt._COHERE_LOAD_WAIT)]
    assert stt.last_engine() == "cohere"
    assert mlx == []


def test_names_are_corrected_from_the_glossary(service, mlx, monkeypatch):
    from heyvox.audio.name_fix import names_from_store
    monkeypatch.setattr(stt, "_cohere_names", names_from_store(
        [{"right": "Stephen", "pinned": True, "confidence": 1.0}]))
    service.text = "Frag Steven."
    assert _transcribe(_speech()) == "Frag Stephen."


@pytest.mark.parametrize("value", [0, 800, 12000])
def test_constant_signal_never_reaches_the_model(service, mlx, value):
    service.text = "Ein ganzer erfundener Satz."
    assert _transcribe([np.full(3 * SR, value, dtype=np.int16)]) == ""
    assert service.calls == [] and mlx == []


def test_invented_text_is_discarded(service, mlx):
    """A sentence made up on a signal without speech has improbable tokens."""
    service.text, service.confidence = "Ein ganzer erfundener Satz.", -1.6
    assert _transcribe(_speech()) == ""


def test_uncertain_speech_is_kept(service, mlx):
    service.confidence = -0.82  # measured: speech 5 dB below the noise
    assert _transcribe(_speech()) == "hallo welt"


def test_no_speech_does_not_ask_whisper(service, mlx):
    """Whisper answers noise with a made-up sentence."""
    service.text, service.confidence = "", 0.0
    assert _transcribe(_speech(9)) == ""
    assert mlx == []


def test_failure_falls_back_to_mlx(service, mlx):
    service.error = RuntimeError("worker ended")
    assert _transcribe(_speech()) == "vom fallback"
    assert mlx == [MLX_MODEL]
    assert stt.last_engine() == "mlx"


def test_hang_is_killed_and_falls_back(service, mlx, monkeypatch):
    monkeypatch.setattr(stt, "_COHERE_LOAD_WAIT", 0.0)
    monkeypatch.setattr(stt, "_COHERE_TIMEOUT_BASE", 0.1)
    monkeypatch.setattr(stt, "_COHERE_TIMEOUT_PER_SEC", 0.0)
    service.hang = threading.Event()
    assert _transcribe(_speech()) == "vom fallback"
    assert service.killed == 1
    # The kill ends the abandoned thread, so the next dictation is served.
    assert stt._orphan_done["cohere"].wait(5)
    service.hang = None
    assert _transcribe(_speech()) == "hallo welt"


def test_a_loaded_fallback_is_used_instead_of_waiting_for_the_load(service, mlx):
    stt._mlx_loaded.set()
    _transcribe(_speech())
    assert service.calls[0][2] == 0.0


def test_preload_starts_the_service_and_not_mlx(service, monkeypatch):
    monkeypatch.setattr(stt, "_load_mlx_model", lambda: pytest.fail("MLX must stay unloaded"))
    stt.preload_model()
    assert service.started.wait(2)
    assert stt.model_loaded() is True


@pytest.fixture
def restored_stt(monkeypatch):
    for name in ("_engine", "_cohere", "_cohere_names", "_mlx_model_id", "_mlx_load_ref",
                 "_mlx_language", "_mlx_initial_prompt", "_mlx_unload_secs", "_log_fn"):
        monkeypatch.setattr(stt, name, getattr(stt, name))
    monkeypatch.setattr("heyvox.audio.name_fix.load_names", lambda: {})


def _init(language="de"):
    log = []
    stt.init_local_stt(engine="cohere", mlx_model=MLX_MODEL, language=language,
                       unload_secs=86400, log_fn=log.append)
    return "\n".join(log)


def test_init_sets_up_service_and_short_lived_fallback(restored_stt, monkeypatch):
    monkeypatch.setattr(cohere, "is_prepared", lambda: True)
    _init()
    assert isinstance(stt._cohere, cohere.Service)
    assert stt._mlx_model_id == MLX_MODEL
    assert stt._mlx_unload_secs == stt._FALLBACK_UNLOAD_SECS


@pytest.mark.parametrize("prepared, language, reason", [
    (False, "de", "not installed"), (True, "sv", "does not support")])
def test_unusable_engine_runs_as_mlx(restored_stt, monkeypatch, mlx, prepared, language, reason):
    monkeypatch.setattr(cohere, "is_prepared", lambda: prepared)
    assert reason in _init(language)
    assert stt._cohere is None and stt._engine == "mlx"
    assert _transcribe(_speech()) == "vom fallback"


def test_default_engine_is_unchanged():
    assert HeyvoxConfig().stt.local.engine in ("mlx", "sherpa")


# --- The service with a fake worker process ---

FAKE_WORKER = '''
import json, os, sys, time
mode = open(sys.argv[1] + "/mode").read()
out = lambda m: print(json.dumps(m), flush=True)
if mode == "broken":
    out({"error": "no weights"}); sys.exit(1)
if mode == "slow":
    time.sleep(30)
out({"ready": True, "mb": 1})
while True:
    line = sys.stdin.buffer.readline()
    if not line:
        break
    h = json.loads(line); data = sys.stdin.buffer.read(h["bytes"])
    if mode == "hang":
        time.sleep(30)
    if h["language"] == "xx":
        out({"error": "unsupported"}); continue
    out({"text": "%s %d" % (h["language"], len(data)), "confidence": [-0.1, -0.4]})
'''


@pytest.fixture
def make_service(tmp_path, monkeypatch):
    script = tmp_path / "worker.py"
    script.write_text(FAKE_WORKER)
    monkeypatch.setattr(cohere, "_WORKER", script)
    monkeypatch.setattr(cohere, "python_path", lambda: sys.executable)
    monkeypatch.setattr(cohere, "model_dir", lambda: tmp_path)
    services = []

    def make(mode="ok", **kw):
        (tmp_path / "mode").write_text(mode)
        services.append(cohere.Service(log=lambda m: None, **kw))
        return services[-1]

    yield make
    for s in services:
        s.kill()
        s.stop()


PCM = np.arange(1000, dtype=np.int16)


def _wait_until(condition, secs=5.0):
    end = time.monotonic() + secs
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def test_service_answers_and_reports_the_least_certain_part(make_service):
    s = make_service()
    assert s.transcribe(PCM, "de", load_wait=10) == cohere.Result("de 2000", -0.4)
    assert s.transcribe(PCM, "", load_wait=0).text == "auto 2000"


def test_start_does_not_wait_for_the_model(make_service):
    s = make_service("slow")
    t0 = time.monotonic()
    s.start()
    assert time.monotonic() - t0 < 2
    assert not s.ready()
    with pytest.raises(RuntimeError, match="not loaded"):
        s.transcribe(PCM)


def test_worker_that_cannot_load_is_reported_at_once(make_service):
    with pytest.raises(RuntimeError, match="not loaded"):
        make_service("broken").transcribe(PCM, load_wait=10)


def test_an_error_does_not_end_the_worker(make_service):
    s = make_service()
    with pytest.raises(RuntimeError, match="unsupported"):
        s.transcribe(PCM, "xx", load_wait=10)
    assert s.transcribe(PCM, "de").text == "de 2000"


def test_killing_a_hung_worker_frees_its_caller_and_a_new_one_starts(make_service, tmp_path):
    s = make_service("hang")
    s.start()
    _wait_until(s.ready)
    failed = threading.Event()

    def call():
        with pytest.raises(RuntimeError):
            s.transcribe(PCM)
        failed.set()

    threading.Thread(target=call, daemon=True).start()
    _wait_until(s._exchange.locked)
    s.kill()
    assert failed.wait(5)
    (tmp_path / "mode").write_text("ok")
    assert s.transcribe(PCM, "de", load_wait=10).text == "de 2000"


def test_a_dead_worker_is_replaced(make_service):
    s = make_service()
    s.transcribe(PCM, load_wait=10)
    s._worker.proc.kill()
    s._worker.proc.wait()
    assert not s.ready()
    assert s.transcribe(PCM, "de", load_wait=10).text == "de 2000"


def test_idle_worker_ends_and_frees_its_memory(make_service):
    s = make_service(unload_secs=0.3)
    s.transcribe(PCM, load_wait=10)
    proc = s._worker.proc
    _wait_until(lambda: proc.poll() is not None)
    assert proc.returncode == 0
    assert not s.ready()


def test_worker_ends_when_the_listener_closes_the_pipe(make_service):
    s = make_service()
    s.start()
    _wait_until(s.ready)
    proc = s._worker.proc
    s.stop()
    assert proc.returncode == 0


# --- The worker's own helpers ---

def test_token_limit_allows_fast_speech_and_bounds_a_loop():
    assert cohere_worker.token_limit(5) >= 5 * 6
    assert cohere_worker.token_limit(3600) == cohere_worker.token_limit(35)


def test_requests_are_read_until_stdin_closes(monkeypatch):
    class _Exit(Exception):
        pass

    def fake_exit(code):
        raise _Exit

    monkeypatch.setattr(cohere_worker.os, "_exit", fake_exit)
    stream = io.BytesIO(b'{"bytes": 4, "language": "de"}\n\x01\x00\x02\x00'
                        b'{"bytes": 8, "language": "de"}\n\x01\x00')  # cut off: not queued
    requests = queue.Queue()
    with pytest.raises(_Exit):
        cohere_worker.read_requests(stream, requests)
    assert requests.get_nowait() == ({"bytes": 4, "language": "de"}, b"\x01\x00\x02\x00")
    assert requests.empty()


def test_confidence_is_averaged_per_audio_chunk():
    fake_mx = SimpleNamespace(
        float32=None, max=lambda a, axis: np.max(a, axis),
        logsumexp=lambda a, axis: np.log(np.exp(a).sum(axis)))
    model = SimpleNamespace(decode=lambda ids, *rest: rest[0])
    meter = cohere_worker.ConfidenceMeter(model, fake_mx)
    sure, unsure = np.array([[[50.0, 0.0]]]), np.array([[[0.0, 0.0]]])
    prompt, token = np.zeros((1, 5)), np.zeros((1, 1))
    model.decode(prompt, sure, None, None)
    model.decode(token, sure, None, None)
    model.decode(prompt, unsure, None, None)  # second chunk
    assert meter.take() == [0.0, round(float(np.log(0.5)), 3)]
    assert meter.take() == []


# --- Installation ---

def test_model_is_pinned_and_packages_are_hashed():
    from heyvox.model_pins import MODEL_REVISIONS
    assert len(MODEL_REVISIONS[cohere.MODEL_REPO]) == 40
    text = cohere._REQUIREMENTS.read_text()
    packages = [line for line in text.splitlines() if "==" in line and not line.startswith((" ", "#"))]
    assert any(p.startswith("mlx-audio==") for p in packages)
    assert text.count("--hash=sha256:") >= len(packages)


def test_changed_requirements_count_as_not_installed(tmp_path, monkeypatch):
    monkeypatch.setenv("HEYVOX_COHERE_DIR", str(tmp_path))
    assert not cohere.is_prepared()
    cohere.python_path().parent.mkdir(parents=True)
    cohere.python_path().touch()
    cohere.model_dir().mkdir()
    for name in ("model.safetensors", "config.json", "tokenizer.json"):
        (cohere.model_dir() / name).touch()
    cohere._installed_marker().write_bytes(cohere._REQUIREMENTS.read_bytes())
    assert cohere.is_prepared()
    cohere._installed_marker().write_text("mlx-audio==0.0.1")
    assert not cohere.is_prepared()
