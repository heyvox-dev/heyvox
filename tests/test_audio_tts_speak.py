"""DEF-290: speaking must outlive the short limit for control commands."""

import sys
import time

from heyvox.audio import tts


def test_def290_speak_survives_a_slow_model_start(tmp_path, monkeypatch):
    out, script = tmp_path / "out.txt", tmp_path / "slow.py"
    script.write_text(
        "import sys, time, pathlib\n"
        "text = sys.stdin.read()\n"
        "time.sleep(1.0)\n"
        f"pathlib.Path({str(out)!r}).write_text(sys.argv[1] + '|' + text, encoding='utf-8')\n"
    )
    monkeypatch.setattr(tts, "HERALD_CMD", [sys.executable, str(script)])
    monkeypatch.setattr(tts, "_SUBPROCESS_TIMEOUT", 0.2)
    monkeypatch.setattr(tts, "is_muted", lambda: False)

    t0 = time.monotonic()
    tts.speak("Der Build läuft.", verbosity="full")
    assert time.monotonic() - t0 < 0.9, "speak must not wait for the generation"

    deadline = time.monotonic() + 10
    while not out.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.05)
    assert out.read_text(encoding="utf-8") == "speak|Der Build läuft."


def test_def290_missing_herald_does_not_raise(monkeypatch):
    monkeypatch.setattr(tts, "HERALD_CMD", ["/nonexistent/herald"])
    monkeypatch.setattr(tts, "is_muted", lambda: False)
    assert tts.speak("Hallo.", verbosity="full") is None


def test_cli_speak_waits_for_the_generation(tmp_path, monkeypatch):
    """`heyvox speak` blocks until done; speak() itself returns at once."""
    from types import SimpleNamespace

    from heyvox import cli

    done, script = tmp_path / "done", tmp_path / "slow.py"
    script.write_text(f"import time, pathlib\ntime.sleep(1.0)\npathlib.Path({str(done)!r}).touch()\n")
    monkeypatch.setattr(tts, "HERALD_CMD", [sys.executable, str(script)])
    monkeypatch.setattr(tts, "is_muted", lambda: False)
    monkeypatch.setattr(tts, "start_worker", lambda *a, **k: None)
    monkeypatch.setattr("heyvox.constants.HERALD_QUEUE_DIR", str(tmp_path / "queue"))
    monkeypatch.setattr("heyvox.constants.HERALD_PLAYING_PID", str(tmp_path / "pid"))
    cli._cmd_speak(SimpleNamespace(text=["Hallo."], voice=None, speed=None, verbosity="full"))
    assert done.exists()
