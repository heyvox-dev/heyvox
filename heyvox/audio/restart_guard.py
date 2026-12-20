"""One self-restart per microphone until something changes (DEF-295, DEF-296).

A restart for a failing microphone is only worth repeating when the situation
changed: the device was unplugged, delivered audio again, or the user picked it
in the menu. The record has to survive the restart, so it lives in a file.

``os.execv`` keeps the PID. A record with another PID belongs to a process that
ended on its own, and the freshly launched one starts with a clean slate.
"""

from __future__ import annotations

import json
import os
import time

from heyvox import constants

# Also holds after a record was cleared, so a device that flaps between working
# and failing cannot restart the listener in quick succession.
MIN_INTERVAL_SECS = 300.0


def _load() -> dict[str, dict]:
    try:
        with open(constants.MIC_RESTART_GUARD_FILE) as f:
            data = json.load(f)
        return {
            name: entry for name, entry in data.items()
            if entry["pid"] == os.getpid() and isinstance(entry["ts"], (int, float))
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _save(data: dict[str, dict]) -> None:
    try:
        with open(constants.MIC_RESTART_GUARD_FILE, "w") as f:
            json.dump(data, f)
    except OSError:
        pass


def record(name: str, reason: str) -> None:
    """Note that the process is about to restart because of ``name``."""
    data = _load()
    data[name.lower()] = {
        "pid": os.getpid(), "ts": time.time(), "reason": reason, "open": True,
    }
    _save(data)


def blocked(name: str) -> bool:
    """True while another automatic restart for ``name`` is pointless."""
    entry = _load().get(name.lower())
    if entry is None:
        return False
    return bool(entry.get("open")) or time.time() - entry["ts"] < MIN_INTERVAL_SECS


def open_records() -> dict[str, dict]:
    """Restarts whose device has not come back yet: lowercase name -> entry."""
    return {name: entry for name, entry in _load().items() if entry.get("open")}


def clear(name: str) -> dict | None:
    """Something changed for ``name``. Returns the open record, if there was one."""
    data = _load()
    entry = data.get(name.lower())
    if entry is None or not entry.get("open"):
        return None
    entry["open"] = False
    _save(data)
    return entry
