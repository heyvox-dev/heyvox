"""ZONOS3 German voices: install Zyphra's MLX server, locate voices and files.

ZONOS3-Mini (https://huggingface.co/Zyphra/ZONOS3-Mini, weights Apache-2.0,
code MIT) runs in its own virtualenv because it needs a newer mlx than
HeyVox's other engines. Everything lives in one directory under the user
cache dir:

    <cache>/zonos/<commit>/repo      pinned checkout of Zyphra/ZONOS3-Mini code
    <cache>/zonos/<commit>/models    four GGUF files at the pinned HF revision

    python -m heyvox.herald.zonos prepare     # ~1.1 GB models, ~1.3 GB venv

Two non-obvious details:

1. Voices are passed as *reference codes* (the encoded recording), never as a
   speaker embedding. With an embedding the model adds one or two syllables
   after short sentences (7 to 11 of 40 clips); with reference codes 0 of 64
   per voice did. mlx-audio's own ZONOS3 port overruns far more (11 of 24),
   which is why Zyphra's server is used.
2. "clara" is a synthetic voice (designed with Qwen3-TTS VoiceDesign, no real
   person) and ships with HeyVox. "liesel" is Zyphra's preset; its provenance
   is not documented, so it is read from the checkout and not redistributed.
3. A reference must hold ONE voice. The first "clara" was glued from sentences
   Qwen had generated separately, in effect four speakers, and every sentence
   came out as a different one (DEF-292). The current one is a single 19 s take.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

VOICES = ("clara", "liesel")
DEFAULT_VOICE = "clara"

CODE_REPO = "https://github.com/Zyphra/ZONOS3-Mini"
CODE_COMMIT = "77a3bafdeb2eb2b99d1c15d2bf3339b6062bfc74"
MODEL_REPO = "Zyphra/ZONOS3-Mini"
# The "-edit" backbone carries the text rows LACI and short texts need.
BACKBONE = "backbone-ptq-edit.gguf"
MODEL_FILES = (BACKBONE, "zac-keep2.gguf")

# mlx keeps freed buffers for reuse without a limit: the server settled at
# 3.4 GB (peak 4.9). With 64 MB it settles at 2.3 GB (peak 3.3) at the same
# speed. The server has no flag for it, so the limit is set before it starts.
_MLX_CACHE_MB = 64
# The watch thread ends the server when the daemon was killed hard; otherwise
# 2 GB would stay allocated with nobody left to stop it.
_BOOTSTRAP = f"""
import os, runpy, sys, threading, time
import mlx.core as mx
def watch(parent=os.getppid()):
    while os.getppid() == parent:
        time.sleep(2)
    os._exit(0)
threading.Thread(target=watch, daemon=True).start()
mx.set_cache_limit({_MLX_CACHE_MB} * 1024 * 1024)
sys.argv[0] = 'zonos3_mlx'
runpy.run_module('zonos3_mlx', run_name='__main__')
"""

_SHIPPED_VOICES = Path(__file__).with_name("voices")


def root() -> Path:
    env = os.environ.get("HEYVOX_ZONOS_DIR")
    if env:
        return Path(env)
    from platformdirs import user_cache_dir

    return Path(user_cache_dir("heyvox")) / "zonos" / CODE_COMMIT[:8]


def repo_dir() -> Path:
    return root() / "repo"


def python_path() -> Path:
    return repo_dir() / ".venv" / "bin" / "python"


def model_path(name: str = BACKBONE) -> Path:
    return root() / "models" / "gguf" / name


def laci_heads_path() -> Path:
    return repo_dir() / "assets" / "laci_heads" / "zonos3_mini_heads_de.json"


def voice_codes_path(voice: str) -> Path:
    if voice == "clara":
        return _SHIPPED_VOICES / "zonos-clara.codes.npy"
    if voice == "liesel":
        german = repo_dir() / "assets" / "default_voices" / "German"
        found = sorted(german.glob("Liesel*.codes.npy"))
        return found[0] if found else german / "Liesel.codes.npy"
    raise ValueError(f"unknown ZONOS voice {voice!r} (known: {VOICES})")


def is_prepared() -> bool:
    return (
        python_path().is_file()
        and laci_heads_path().is_file()
        and all(model_path(n).is_file() for n in MODEL_FILES)
    )


def server_command(port: int) -> list[str]:
    """Argument list for Zyphra's server: localhost only, one request at a time."""
    return [
        str(python_path()), "-c", _BOOTSTRAP, str(model_path()),
        "--host", "127.0.0.1", "--port", str(port),
        "--batch", "1",
        "--max", "900",  # 60 s of audio per sentence
        "--laci-heads", f"de={laci_heads_path()}",
        "--log-level", "warning",
    ]


def prepare(log=print) -> Path:
    """Install code, virtualenv and models if needed; return the root dir."""
    if is_prepared():
        return root()
    from huggingface_hub import hf_hub_download

    from heyvox.model_pins import MODEL_REVISIONS

    uv, git = shutil.which("uv"), shutil.which("git")
    if not uv or not git:
        raise RuntimeError("ZONOS needs 'git' and 'uv' on PATH (brew install uv)")

    def run(*args: str, cwd: Path) -> None:
        subprocess.run(args, cwd=cwd, check=True, stdout=sys.stderr)

    repo = repo_dir()
    repo.mkdir(parents=True, exist_ok=True)
    log(f"zonos: fetching code {CODE_COMMIT[:8]}")
    if not (repo / ".git").is_dir():
        run(git, "init", "-q", cwd=repo)
    run(git, "fetch", "-q", "--depth", "1", CODE_REPO, CODE_COMMIT, cwd=repo)
    run(git, "checkout", "-q", "--force", CODE_COMMIT, cwd=repo)
    # uv resolves the whole workspace, so the aligner submodule must exist.
    run(git, "submodule", "update", "-q", "--init", "--depth", "1",
        "third_party/fusealign-multilingual", cwd=repo)
    log("zonos: building virtualenv")
    run(uv, "sync", "-q", "--locked", "--no-dev", "--package", "zonos3-mlx", cwd=repo)
    for name in MODEL_FILES:
        log(f"zonos: downloading {name}")
        hf_hub_download(
            MODEL_REPO, f"gguf/{name}",
            revision=MODEL_REVISIONS[MODEL_REPO], local_dir=root() / "models",
        )
    if not is_prepared():
        raise RuntimeError(f"ZONOS install incomplete in {root()}")
    log(f"zonos: ready in {root()}")
    return root()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["prepare"]:
        prepare(log=lambda m: print(m, file=sys.stderr, flush=True))
        return 0
    if argv == ["path"]:
        print(root())
        return 0 if is_prepared() else 1
    print("usage: python -m heyvox.herald.zonos prepare|path", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
