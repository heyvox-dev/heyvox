"""Environment for processes shared by all agent sessions (DEF-291).

The voice daemons and the orchestrator are started by whichever agent session
speaks first, but they serve every session. They must not inherit that
session's environment: agent frontends mark their sessions with variables and,
when a chat is closed, terminate every process that carries the mark, even one
that was detached with ``start_new_session``. The same environment also holds
the session's access tokens, which a shared daemon has no use for.

So this is an allowlist: the base environment a launchd service would get,
plus the settings of the daemons themselves. A variable a daemon reads must
match one of the prefixes below.
"""

import os
from collections.abc import Mapping

_KEEP = frozenset({
    "HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "LANG", "TZ",
    "__CF_USER_TEXT_ENCODING", "SSH_AUTH_SOCK",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "VIRTUAL_ENV",
})
_KEEP_PREFIXES = (
    "LC_", "XDG_", "PYTHON", "PYENV_",
    "HF_", "HUGGINGFACE_", "TRANSFORMERS_", "MLX_",
    "KOKORO_", "ZONOS_", "QWEN_", "KIKIRI_",
)
# HEYVOX_*/HERALD_* are settings, except these, which describe one session.
_OWN_PREFIXES = ("HEYVOX_", "HERALD_")
_PER_SESSION = frozenset({
    "HEYVOX_WORKSPACE", "HEYVOX_WORKSPACE_LABEL", "HEYVOX_AGENT", "HERALD_HOOK_TYPE",
})


def daemon_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy of ``source`` (default: os.environ) without anything tied to a session."""
    source = os.environ if source is None else source
    return {
        k: v for k, v in source.items()
        if k in _KEEP
        or k.startswith(_KEEP_PREFIXES)
        or (k.startswith(_OWN_PREFIXES) and k not in _PER_SESSION)
    }
