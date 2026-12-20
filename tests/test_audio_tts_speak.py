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
    tts.speak("Hallo.", verbosity="full")
