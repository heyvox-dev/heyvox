"""DEF-291: shared voice daemons must not carry the mark of the session that started them.

An agent frontend terminates every process whose environment carries its
session mark when the chat is closed. The daemons serve all sessions.
"""

import pytest

from heyvox.herald import worker as w
from heyvox.herald.daemon_env import daemon_env

SESSION = {
    "ORCA_PROVIDER_TREE": "mark",
    "ORCA_AGENT_SESSION_ID": "s1",
    "SOME_FRONTEND_SESSION_MARK": "x",
    "CLAUDE_CODE_MESSAGING_TOKEN": "t",
    "HEYVOX_WORKSPACE": "ws",
    "HEYVOX_AGENT": "agent",
    "HERALD_HOOK_TYPE": "response",
}
SETTINGS = {
    "HOME": "/h", "PATH": "/bin", "TMPDIR": "/t", "LC_ALL": "C",
    "HF_HUB_OFFLINE": "1", "KOKORO_IDLE_TIMEOUT": "7", "ZONOS_IDLE_TIMEOUT": "8",
    "QWEN_TTS_MODEL": "m", "HEYVOX_ZONOS_DIR": "/z", "HERALD_HOME": "/he",
}


def test_keeps_settings_and_drops_session():
    assert daemon_env({**SESSION, **SETTINGS}) == SETTINGS


@pytest.fixture
def spawned(monkeypatch, tmp_path):
    """Environment of every detached process the worker starts; nothing really starts."""
    for k, v in SESSION.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("KOKORO_VOICE", "af_test")
    envs = []

    def popen(argv, **kw):
        if kw.get("start_new_session"):  # not the worker's short git queries
            envs.append(kw.get("env"))
        raise OSError("not started in tests")

    monkeypatch.setattr(w.subprocess, "Popen", popen)
    monkeypatch.setattr(w, "HERALD_DEBUG_LOG", str(tmp_path / "log"))
    for name in ("HERALD_ORCH_PID", "KOKORO_DAEMON_PID", "KOKORO_DAEMON_SOCK",
                 "QWEN_DAEMON_PID", "QWEN_DAEMON_SOCK", "ZONOS_DAEMON_SOCK"):
        monkeypatch.setattr(w, name, str(tmp_path / name))
    monkeypatch.setattr(w.zonos, "is_prepared", lambda: True)
    return envs


@pytest.mark.parametrize("start", [
    lambda: w._ensure_orchestrator(),
    lambda: w.HeraldWorker()._ensure_kokoro_daemon(),
    lambda: w.HeraldWorker()._ensure_qwen_daemon(),
    lambda: w.HeraldWorker()._ensure_zonos_daemon(),
], ids=["orchestrator", "kokoro", "qwen", "zonos"])
def test_every_shared_process_starts_without_session_marks(spawned, start):
    start()
    assert len(spawned) == 1
    env = spawned[0]
    assert env is not None, "inherits the whole session environment"
    assert not set(env) & set(SESSION)
    assert env["KOKORO_VOICE"] == "af_test"
