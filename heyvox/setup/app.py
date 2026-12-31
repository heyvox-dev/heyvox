"""HeyVox.app: the program the background services run as.

Run by a plain Python, the services appear in macOS permission dialogs and in
the process list as "python3.12", and every other script using that Python
shares their permissions. ``heyvox build-app`` compiles a small start program
around the same Python; launchd and the Herald daemons use it once it exists.

The signature is ad hoc, so macOS asks for all permissions again after every
rebuild. ``build()`` therefore does nothing while source and Python are unchanged.
"""

import hashlib
import json
import plistlib
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

from platformdirs import user_data_dir

BUNDLE_ID = "dev.heyvox.app"
APP_PATH = Path(user_data_dir("heyvox", appauthor=False)) / "HeyVox.app"
SOURCE = Path(__file__).with_name("app_start.c")

INFO = {
    "CFBundleIdentifier": BUNDLE_ID,
    "CFBundleName": "HeyVox",
    "CFBundleDisplayName": "HeyVox",
    "CFBundleExecutable": "HeyVox",
    "CFBundlePackageType": "APPL",
    "CFBundleShortVersionString": "1.0",
    "LSUIElement": True,
    # Without this text macOS refuses the microphone to an app bundle.
    "NSMicrophoneUsageDescription": "HeyVox listens for the wake word and transcribes your dictation on this Mac.",
    "NSAppleEventsUsageDescription": "HeyVox inserts dictated text into the active app and switches to the chat being read aloud.",
}


class BuildError(Exception):
    """The program could not be built; the message says why."""


def _binary() -> Path:
    return APP_PATH / "Contents" / "MacOS" / "HeyVox"


def _stamp_path() -> Path:
    return APP_PATH.with_name(APP_PATH.name + ".json")


def _python() -> str:
    """The interpreter heyvox is installed in, also when called from inside the app."""
    return str(Path(sysconfig.get_path("scripts")) / "python3")


def _stamp() -> dict:
    source = SOURCE.read_bytes() + plistlib.dumps(INFO)
    return {
        "source": hashlib.sha256(source).hexdigest(),
        "python": _python(),
        "prefix": sys.prefix,
        "version": sys.version.split()[0],
        "libdir": sysconfig.get_config_var("LIBDIR"),
    }


def _read_stamp() -> dict:
    try:
        stamp = json.loads(_stamp_path().read_text())
    except (OSError, ValueError):
        return {}
    return stamp if isinstance(stamp, dict) else {}


def is_built() -> bool:
    """True if HeyVox.app exists for this Python environment.

    An app built for another one does not count: it would lack our packages.
    """
    return _binary().is_file() and _read_stamp().get("prefix") == sys.prefix


def service_python() -> str:
    """Program to start a background service with: HeyVox.app if built, else this Python."""
    return str(_binary()) if is_built() else sys.executable


def build() -> bool:
    """Build HeyVox.app. Returns False if it was already up to date."""
    stamp = _stamp()
    if _binary().is_file() and _read_stamp() == stamp:
        return False
    if not sysconfig.get_config_var("Py_ENABLE_SHARED") or sysconfig.get_config_var("PYTHONFRAMEWORK"):
        raise BuildError("This Python has no plain shared library to build against (pyenv: --enable-shared).")
    if not Path(stamp["python"]).exists():
        raise BuildError(f"Python not found: {stamp['python']}")

    APP_PATH.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=APP_PATH.parent, prefix="build-") as tmp:
        app = Path(tmp) / APP_PATH.name
        binary = app / "Contents" / "MacOS" / "HeyVox"
        binary.parent.mkdir(parents=True)
        (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(INFO))
        libdir = stamp["libdir"]
        _run([
            "clang", "-O1", "-Wall", f"-I{sysconfig.get_path('include')}",
            f"-DHEYVOX_PYTHON={json.dumps(stamp['python'])}", str(SOURCE),
            f"-L{libdir}", f"-lpython{sysconfig.get_config_var('LDVERSION')}", f"-Wl,-rpath,{libdir}",
            "-Wl,-stack_size,1000000",  # main-thread stack of the regular python binary (hex)
            "-o", str(binary),
        ])
        _run(["codesign", "--force", "--sign", "-", str(app)])
        # Run it before it replaces a working one
        _run([str(binary), "-c", "import heyvox"])
        if APP_PATH.exists():
            shutil.rmtree(APP_PATH)
        app.rename(APP_PATH)
    _stamp_path().write_text(json.dumps(stamp, indent=1))
    return True


def _run(cmd: list[str]) -> None:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BuildError(f"{Path(cmd[0]).name}: {exc}") from exc
    if result.returncode != 0:
        raise BuildError(f"{Path(cmd[0]).name} failed: {result.stderr.strip() or result.stdout.strip()}")
