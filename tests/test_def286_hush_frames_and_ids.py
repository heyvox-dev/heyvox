"""DEF-286: Hush in browsers that derive the ID from the folder path, and
pause results from pages whose iframes answer before the page itself."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import heyvox.hush as hush

HARNESS = Path(__file__).parent / "hush_background_harness.mjs"
BACKGROUND = hush.HUSH_EXTENSION / "background.js"


def _run(**scenario):
    out = subprocess.run(
        ["node", str(HARNESS), str(BACKGROUND), json.dumps(scenario)],
        capture_output=True, text=True, timeout=30,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
IFRAME = {"playing": False, "host": "iframe"}
PAGE = {"playing": True, "host": "page"}


@needs_node
def test_pause_counts_when_empty_iframe_answers_first():
    pause, resume = _run(frames=[IFRAME, PAGE], audible=False)
    assert pause["pausedCount"] == 1
    assert pause["_pause"][0]["method"] == "content-script"
    assert pause["_pause"][0]["cs_host"] == "page"
    assert resume["_resume"][0]["diag"]["played"] == 1


@needs_node
def test_audible_tab_is_paused_not_muted():
    pause, _ = _run(frames=[IFRAME, PAGE], audible=True)
    assert pause["_pause"][0]["method"] == "content-script"


@needs_node
def test_falls_back_to_messages_without_scripting():
    pause, _ = _run(frames=[PAGE], audible=False, noScripting=True)
    assert pause["pausedCount"] == 1


@needs_node
def test_empty_pause_reports_what_was_seen():
    pause, _ = _run(frames=[IFRAME], audible=False)
    assert pause["pausedCount"] == 0
    assert pause["_seen"]["tabs"] == 1 and pause["_seen"]["playing"] == 0
    assert "example.com" not in json.dumps(pause["_seen"])


def test_path_extension_id_matches_chromium_scheme():
    # SHA-256("/a") = 8a5edab2..., mapped 0-f -> a-p
    import hashlib
    digest = hashlib.sha256(b"/a").hexdigest()[:32]
    assert hush.path_extension_id(Path("/a")) == digest.translate(
        str.maketrans("0123456789abcdef", "abcdefghijklmnop"))


def test_manifest_allows_key_id_and_path_id(tmp_path, monkeypatch):
    monkeypatch.setattr(hush, "_STABLE_HOST_DIR", tmp_path / "stable")
    monkeypatch.setattr(hush, "_NMH_DIR", tmp_path / "nmh")
    monkeypatch.setattr(hush, "_NMH_MANIFEST", tmp_path / "nmh" / "m.json")
    ok, _ = hush.install_hush_host(extension_id="b" * 32)
    assert ok
    origins = json.loads((tmp_path / "nmh" / "m.json").read_text())["allowed_origins"]
    for ext_id in ("b" * 32, hush.DEFAULT_EXTENSION_ID,
                   hush.path_extension_id(tmp_path / "stable" / "extension")):
        assert f"chrome-extension://{ext_id}/" in origins
    assert len(origins) == len(set(origins))


def test_install_script_writes_same_ids(tmp_path):
    script = hush.HUSH_SCRIPTS / "install.sh"
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    r = subprocess.run(["bash", str(script)], input="b" * 32 + "\n", env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    manifest = next(tmp_path.rglob("NativeMessagingHosts/com.hush.bridge.json"))
    origins = json.loads(manifest.read_text())["allowed_origins"]
    stable = tmp_path / ".config" / "heyvox" / "hush" / "extension"
    for ext_id in ("b" * 32, hush.DEFAULT_EXTENSION_ID, hush.path_extension_id(stable)):
        assert f"chrome-extension://{ext_id}/" in origins
