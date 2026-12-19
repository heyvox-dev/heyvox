"""Hush — Browser media control for HeyVox.

Chrome extension + native messaging host that pauses/resumes browser media
(YouTube, Spotify Web, etc.) during TTS playback and voice recording.
"""

import hashlib
import json
import shutil
from pathlib import Path

# Package root
HUSH_HOME = Path(__file__).parent

HUSH_EXTENSION = HUSH_HOME / "extension"
HUSH_HOST = HUSH_HOME / "host"
HUSH_SCRIPTS = HUSH_HOME / "scripts"

# Stable install location — survives Conductor workspace archival.
# The native messaging manifest points here instead of into the workspace.
_STABLE_HOST_DIR = Path.home() / ".config" / "heyvox" / "hush"

# Chrome native messaging host manifest location (macOS)
_NMH_DIR = Path.home() / "Library" / "Application Support" / "Google" / "Chrome" / "NativeMessagingHosts"
_NMH_MANIFEST = _NMH_DIR / "com.hush.bridge.json"


# ID Chrome derives from the "key" in extension/manifest.json.
DEFAULT_EXTENSION_ID = "khaokodhclonjnbdnbcgdggffnnmpnim"


def path_extension_id(extension_dir: Path) -> str:
    """Extension ID a browser derives from the folder of an unpacked extension.

    Chromium's scheme: SHA-256 of the absolute path, first 32 hex digits
    mapped to a-p. Browsers that ignore the manifest "key" use this ID.
    """
    digest = hashlib.sha256(str(extension_dir).encode()).hexdigest()[:32]
    return "".join(chr(ord("a") + int(c, 16)) for c in digest)


def allowed_extension_ids(extension_id: str) -> list[str]:
    """IDs under which Hush may reach the native host, without duplicates."""
    return list(dict.fromkeys([
        extension_id,
        DEFAULT_EXTENSION_ID,
        path_extension_id(_STABLE_HOST_DIR / "extension"),
        path_extension_id(HUSH_EXTENSION),
    ]))


def install_hush_host(extension_id: str = DEFAULT_EXTENSION_ID) -> tuple[bool, str]:
    """Install Hush native messaging host to a stable path.

    Copies hush_host.py from the package to ~/.config/heyvox/hush/ and writes
    the Chrome native messaging manifest pointing to that stable path.

    Returns (success, message).
    """
    src = HUSH_HOST / "hush_host.py"
    if not src.exists():
        return False, f"hush_host.py not found: {src}"

    # Copy host script to stable location
    _STABLE_HOST_DIR.mkdir(parents=True, exist_ok=True)
    dest = _STABLE_HOST_DIR / "hush_host.py"
    shutil.copy2(src, dest)
    dest.chmod(0o755)

    # Write native messaging manifest
    _NMH_DIR.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": "com.hush.bridge",
        "description": "Hush native messaging host for media control",
        "path": str(dest),
        "type": "stdio",
        "allowed_origins": [
            f"chrome-extension://{i}/" for i in allowed_extension_ids(extension_id)
        ],
    }
    with open(_NMH_MANIFEST, "w") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")

    return True, f"Installed to {dest}, manifest at {_NMH_MANIFEST}"
