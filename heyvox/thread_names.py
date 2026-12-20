"""Give threads their Python name at the OS level (DEF-296).

Python sets the native thread name itself only since 3.14. Without it a macOS
crash report lists anonymous threads, and which one crashed stays a guess.
"""

from __future__ import annotations

import ctypes
import threading

_MAX_BYTES = 63  # MAXTHREADNAMESIZE is 64 including the terminating NUL


def set_native_name(name: str) -> None:
    """Name the calling thread for crash reports, ``sample`` and lldb."""
    try:
        raw = name.encode("utf-8", "replace")[:_MAX_BYTES]
        setname = ctypes.CDLL(None).pthread_setname_np
        setname.argtypes = [ctypes.c_char_p]  # macOS: current thread only
        setname(raw)
    except Exception:
        pass


def install() -> None:
    """Name every thread started from now on. Idempotent."""
    if hasattr(threading.Thread, "_set_os_name"):
        return  # Python >= 3.14 does this itself
    original = threading.Thread._bootstrap_inner
    if getattr(original, "_heyvox_named", False):
        return

    def _bootstrap_inner(self):
        set_native_name(self.name)
        original(self)

    _bootstrap_inner._heyvox_named = True
    threading.Thread._bootstrap_inner = _bootstrap_inner
