"""ZONOS3 German voices: files, server command, text prep, routing, daemon."""

from __future__ import annotations

import importlib.util
import io
import json
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from pydantic import ValidationError

from heyvox import model_pins
from heyvox.config import TTSConfig
from heyvox.herald import german_text, zonos
from heyvox.herald import worker as worker_mod


@pytest.fixture(autouse=True)
def _no_user_lexicon(tmp_path, monkeypatch):
    monkeypatch.setenv("HEYVOX_TTS_LEXICON_DE_ZONOS", str(tmp_path / "none.yaml"))
    monkeypatch.delenv("ZONOS_VOICE", raising=False)


@pytest.fixture
def daemon():
    path = Path(worker_mod.__file__).parent / "daemon" / "zonos-daemon.py"
    spec = importlib.util.spec_from_file_location("zonos_daemon", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestFiles:
    def test_synthetic_voice_ships_as_plain_codes(self):
        codes = np.load(zonos.voice_codes_path("clara"), allow_pickle=False)
        assert codes.shape[1] == 10 and codes.min() >= 0 and codes.max() < 4096

    def test_unknown_voice_raises(self):
        with pytest.raises(ValueError):
            zonos.voice_codes_path("nobody")

    def test_model_repo_is_pinned(self):
        assert len(model_pins.MODEL_REVISIONS[zonos.MODEL_REPO]) == 40

    def test_not_prepared_in_empty_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HEYVOX_ZONOS_DIR", str(tmp_path))
        assert not zonos.is_prepared()

    def test_server_is_local_only_and_caps_the_mlx_cache(self):
        cmd = zonos.server_command(4711)
        assert cmd[cmd.index("--host") + 1] == "127.0.0.1"
        assert cmd[cmd.index("--port") + 1] == "4711"
        assert "set_cache_limit" in cmd[2]


class TestText:
    def test_words_zonos_misreads_are_respelled(self):
        out = german_text.prepare_zonos("Gemergt: zwei Worktrees, der Daemon läuft.")
        assert out == "ge-merged: zwei Work-Trees, der Diemen läuft."

    def test_kikiri_respellings_do_not_leak_in(self):
        assert german_text.prepare_zonos("Cache, Headset, Pull Request") == "Cache, Headset, Pull Request"

    def test_user_entries_extend_and_remove(self, tmp_path, monkeypatch):
        f = tmp_path / "lex.yaml"
        f.write_text('Xero: Siero\nDaemon: ""\n')
        monkeypatch.setenv("HEYVOX_TTS_LEXICON_DE_ZONOS", str(f))
        assert german_text.prepare_zonos("Xero Daemon Worktree") == "Siero Daemon Work-Tree"


class TestConfig:
    def test_defaults_leave_the_engine_unchanged(self):
        cfg = TTSConfig()
        assert (cfg.german_engine, cfg.zonos_voice) == ("qwen", "clara")

    def test_both_voices_and_the_engine_are_accepted(self):
        for voice in zonos.VOICES:
            assert TTSConfig(german_engine="zonos", zonos_voice=voice).zonos_voice == voice

    def test_unknown_voice_is_rejected(self):
        with pytest.raises(ValidationError):
            TTSConfig(zonos_voice="bob")


def _cfg(**kw):
    base = dict(german_engine="zonos", zonos_voice="clara", zonos_idle_timeout=600)
    return SimpleNamespace(**{**base, **kw})


class TestWorker:
    @pytest.fixture
    def worker(self):
        return worker_mod.HeraldWorker.__new__(worker_mod.HeraldWorker)

    def test_german_uses_zonos_and_english_stays_kokoro(self):
        with patch.object(worker_mod, "_tts_config", return_value=_cfg()):
            assert worker_mod._engine_for_lang("de") == "zonos"
            assert worker_mod._engine_for_lang("en-us") == "kokoro"

    def test_voice_comes_from_config_whatever_the_mood(self, worker):
        with patch.object(worker_mod, "_tts_config", return_value=_cfg(zonos_voice="liesel")):
            assert worker._select_voice("alert", "de", None) == "liesel"

    def test_missing_install_falls_back_to_piper(self, worker, tmp_path, monkeypatch):
        monkeypatch.setenv("HEYVOX_ZONOS_DIR", str(tmp_path))
        monkeypatch.setattr(worker_mod, "ZONOS_DAEMON_SOCK", str(tmp_path / "no.sock"))
        with patch.object(worker_mod, "_tts_config", return_value=_cfg()), \
             patch.object(worker_mod.subprocess, "Popen") as popen, \
             patch.object(worker, "_generate_piper", return_value=True, create=True) as piper:
            assert worker._generate("Hallo.", "clara", "de", 1.0)
        popen.assert_not_called()
        piper.assert_called_once()


class TestNumbers:
    @pytest.mark.parametrize("text, spoken", [
        ("alle 42 Tests", "alle zweiundvierzig Tests"),
        ("um 18:30 Uhr", "um achtzehn Uhr dreißig"),
        ("PR #102 und DEF-290", "PR einhundertzwei und DEF zweihundertneunzig"),
        ("Version 1.2.1 läuft", "Version eins Punkt zwei Punkt eins läuft"),
        ("am 3. Dezember", "am dritten Dezember"),
        ("am 20.12. fertig", "am zwanzigsten zwölften fertig"),
        ("0,25 s", "null Komma zwei fünf Sekunden"),
        ("10-12 Minuten", "zehn bis zwölf Minuten"),
        ("1.625 Zeilen", "eintausendsechshundertfünfundzwanzig Zeilen"),
        ("-5 Grad", "minus fünf Grad"),
        ("Es waren 7.", "Es waren sieben."),
        ("1 Datei, Modell q4", "1 Datei, Modell q4"),
    ])
    def test_numbers_are_written_as_words(self, text, spoken):
        assert german_text.prepare_zonos(text) == spoken


class TestOneVoice:
    def test_first_sentence_alone_then_pairs(self, daemon):
        assert daemon.group_sentences(["a.", "b.", "c.", "d.", "e.", "f."]) == ["a.", "b. c.", "d. e.", "f."]
        assert daemon.group_sentences([]) == []
        long = "x" * 200
        assert daemon.group_sentences(["a.", long, long]) == ["a.", long, long]

    def test_speed_up_shortens_and_keeps_pitch_and_level(self, daemon):
        rate = 44100
        tone = (0.3 * np.sin(2 * np.pi * 200 * np.arange(2 * rate) / rate)).astype(np.float32)
        out = daemon.speed_up(tone, rate, 1.15)
        assert len(out) == int(len(tone) / 1.15)
        peak = np.argmax(np.abs(np.fft.rfft(out))) * rate / len(out)
        assert abs(peak - 200) < 2
        assert abs(np.std(out) - np.std(tone)) < 0.02
        assert daemon.speed_up(tone, rate, 1.0) is tone


class TestDaemon:
    def _server(self, daemon):
        seen = []

        def synth(text, voice):
            seen.append((text, voice))
            return np.full(4410, 0.1, dtype=np.float32), 44100

        return SimpleNamespace(alive=lambda: True, synthesize=synth, seen=seen)

    def test_one_file_per_sentence_and_abbreviations_do_not_split(self, daemon, tmp_path):
        server, out = self._server(daemon), tmp_path / "x.wav"
        resp = daemon.generate_tts(server, "Das ist z. B. gemergt. Der Build läuft.", "liesel", str(out))
        assert resp["ok"] and resp["parts"] == 2
        assert server.seen == [("Das ist zum Beispiel ge-merged.", "liesel"), ("Der Build läuft.", "liesel")]
        assert sorted(p.name for p in tmp_path.iterdir()) == ["x.part2.wav", "x.wav"]
        with wave.open(str(out)) as wf:
            assert (wf.getframerate(), wf.getnframes()) == (44100, 4410)

    def test_dead_server_is_restarted(self, daemon, tmp_path):
        server, started = self._server(daemon), []
        server.alive, server.start = (lambda: bool(started)), (lambda: started.append(1))
        assert daemon.generate_tts(server, "Hallo.", "clara", str(tmp_path / "x.wav"))["ok"]
        assert started == [1]

    def test_ping_says_yes_while_the_child_is_dead(self, daemon):
        # A "no" would send the worker into a 45 s wait for a daemon that
        # cannot start twice; the next request restarts the child instead.
        ours, theirs = daemon.socket.socketpair()
        with ours, theirs:
            ours.sendall(b'{"action": "ping"}')
            daemon.handle_client(theirs, SimpleNamespace(alive=lambda: False))
            assert json.loads(ours.recv(4096))["ok"] is True

    def test_request_sends_reference_codes_never_an_embedding(self, daemon):
        sent = {}
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(44100)
            wf.writeframes(b"\0\0" * 10)

        def fake_open(req, timeout):
            sent.update(json.loads(req.data))
            return io.BytesIO(buf.getvalue())

        server = daemon.Server()
        server.url = "http://127.0.0.1:1"
        with patch.object(daemon.urllib.request, "urlopen", fake_open):
            samples, rate = server.synthesize("Hallo.", "clara")
        assert (len(samples), rate) == (10, 44100)
        assert sent["speaker_mode"] == "reference" and sent["speaker_reference_codes"]
        assert not any("embedding" in k for k in sent)
