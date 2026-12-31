"""HeyVox.app: services run as their own program instead of "python3.12"."""

import plistlib
import subprocess
import sys
import sysconfig

import pytest

from heyvox.herald.worker import HeraldWorker
from heyvox.setup import app, launchd

can_build = pytest.mark.skipif(
    sys.platform != "darwin" or not sysconfig.get_config_var("Py_ENABLE_SHARED")
    or bool(sysconfig.get_config_var("PYTHONFRAMEWORK")),
    reason="needs macOS and a Python with a plain shared library",
)


def _fake_app(prefix=sys.prefix):
    app._binary().parent.mkdir(parents=True)
    app._binary().write_text("")
    app._stamp_path().write_text(f'{{"prefix": "{prefix}"}}')


def _written_plist(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd, "PLIST_DIR", tmp_path)
    monkeypatch.setattr(launchd, "PLIST_PATH", tmp_path / "x.plist")
    return plistlib.loads(launchd.write_plist().read_bytes())


def test_plist_without_app_uses_this_python(tmp_path, monkeypatch):
    plist = _written_plist(tmp_path, monkeypatch)
    assert plist["ProgramArguments"] == [sys.executable, "-m", "heyvox.main"]


def test_plist_with_app_keeps_cli_on_path(tmp_path, monkeypatch):
    _fake_app()
    plist = _written_plist(tmp_path, monkeypatch)
    assert plist["ProgramArguments"][0] == str(app._binary())
    assert plist["EnvironmentVariables"]["PATH"].startswith(sysconfig.get_path("scripts") + ":")


def test_app_of_another_environment_is_ignored():
    _fake_app(prefix="/somewhere/else")
    assert app.service_python() == sys.executable


def test_kokoro_uses_app_only_with_mlx_audio(monkeypatch):
    monkeypatch.delenv("KOKORO_DAEMON_PYTHON", raising=False)
    _fake_app()
    spec = {"mlx_audio": object()}
    monkeypatch.setattr("heyvox.herald.worker.importlib.util.find_spec", spec.get)
    find = HeraldWorker._find_kokoro_python
    assert find(None) == str(app._binary())
    spec.clear()
    assert find(None) != str(app._binary())


@can_build
def test_children_and_execv_restarts_stay_heyvox(tmp_path):
    assert app.build() is True
    assert app.build() is False, "an unchanged app must not be rebuilt: macOS would ask for all permissions again"
    script = tmp_path / "probe.py"
    script.write_text(
        "import os, subprocess, sys\n"
        "step = sys.argv[1]\n"
        "print(step, os.path.realpath(sys.executable), sys.prefix, flush=True)\n"
        "if step == 'start':\n"
        "    subprocess.run([sys.executable, __file__, 'child'], check=True)\n"
        "    os.execv(sys.executable, [sys.executable, __file__, 'execv'])\n"
    )
    out = subprocess.run([app.service_python(), str(script), "start"], capture_output=True, text=True, timeout=60)
    binary = app._binary().resolve()
    assert out.stdout.splitlines() == [f"{s} {binary} {sys.prefix}" for s in ("start", "child", "execv")], out.stderr


@can_build
def test_failed_build_keeps_the_working_app(monkeypatch):
    app.build()
    before = app._binary().read_bytes()
    monkeypatch.setattr(app, "SOURCE", app.APP_PATH.with_name("broken.c"))
    app.SOURCE.write_text("int main(")
    with pytest.raises(app.BuildError, match="clang failed"):
        app.build()
    assert app._binary().read_bytes() == before
    assert app.is_built()
