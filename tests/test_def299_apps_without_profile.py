"""DEF-299: dictation failed closed in every app without a profile.

The role path never led to the captured field, and the live-focus proof was
reserved for profiles with activate_on_mismatch. Found with the browser Search:
text field captured, then target_unreachable, transcript only on the clipboard.
Also covers page rules: a browser profile that inserts everywhere and sends on
named pages only.
"""
import sys
import types
from unittest.mock import MagicMock, patch

import pytest

from heyvox.config import HeyvoxConfig
from heyvox.input import injection, target

PAGE = "http://127.0.0.1:8452/chat"
CONFIG = HeyvoxConfig(app_profiles=[{
    "name": "Browser", "enter_count": 0, "activate_on_mismatch": True,
    "pages": [{"url": PAGE, "enter_modifier": "cmd"}],
}])


class El:
    def __init__(self, role, parent=None, **attrs):
        self.attrs = {"AXRole": role, "AXParent": parent, **attrs}


def _ax(focused):
    def copy(el, attr, _):
        value = focused if attr == "AXFocusedUIElement" else getattr(el, "attrs", {}).get(attr)
        return (0, value) if value is not None else (-25212, None)

    return types.SimpleNamespace(
        AXUIElementCreateApplication=lambda pid: "app",
        AXUIElementCopyAttributeValue=copy,
        AXUIElementSetAttributeValue=lambda *a: 0,
    )


def _lock(field, app_name="Unknown App"):
    return target.TargetLock(
        app_bundle_id="x.y", app_pid=1, window_number=0, ax_role_path=(),
        leaf_role=field.attrs["AXRole"], focused_was_text_field=True,
        leaf_element=field, app_name=app_name,
    )


def _resolve(lock, focused):
    with patch.dict(sys.modules, {"ApplicationServices": _ax(focused),
                                  "CoreFoundation": MagicMock()}), \
            patch.object(target._time, "sleep"), \
            patch.object(target, "_yank_back_app_and_workspace"):
        return target.resolve_lock(lock, config=HeyvoxConfig())


def test_app_without_profile_accepts_the_captured_field():
    field = El("AXTextArea")
    outcome = _resolve(_lock(field), field)
    assert outcome.ok is True and outcome.tier_used == 2


def test_app_without_profile_still_rejects_another_field():
    outcome = _resolve(_lock(El("AXTextArea")), El("AXTextArea"))
    assert outcome.ok is False
    assert outcome.reason is target.FailReason.TARGET_UNREACHABLE


def _rule(url, role="AXTextArea", profile=None):
    outer = El("AXWebArea", AXURL=PAGE)
    page = El("AXWebArea", parent=outer, AXURL=url)
    field = El(role, parent=El("AXGroup", parent=page))
    with patch.dict(sys.modules, {"ApplicationServices": _ax(field)}):
        return target.page_rule_for(
            _lock(field), profile or CONFIG.get_app_profile("Browser"))


@pytest.mark.parametrize("url", [PAGE, PAGE + "?c=abc#x"])
def test_listed_page_is_sent(url):
    assert _rule(url).enter_modifier == "cmd"


@pytest.mark.parametrize("url", [
    "https://example.com/chat",
    "http://127.0.0.1:8453/chat",
    "http://127.0.0.1:8452/chat/other",
    "http://127.0.0.1:8452.example.com/chat",
    "http://127.0.0.1:8452/blick",  # frame inside a listed page
])
def test_other_pages_are_not_sent(url):
    assert _rule(url) is None


def test_single_line_field_is_not_sent():
    assert _rule(PAGE, role="AXTextField") is None


def test_profile_without_pages_has_no_rule():
    assert _rule(PAGE, profile=HeyvoxConfig().get_app_profile("Orca")) is None


def test_unreadable_page_is_not_sent():
    field = El("AXTextArea")
    with patch.dict(sys.modules, {"ApplicationServices": _ax(field)}):
        assert target.page_rule_for(_lock(field), CONFIG.get_app_profile("Browser")) is None


def test_type_text_hands_the_modifier_to_the_key_press():
    with patch.object(injection, "_ax_inject_text", return_value=True), \
            patch.object(injection, "save_frontmost_pid", return_value=1), \
            patch.object(injection, "_post_return_key", return_value=True) as key:
        injection.type_text("x", app_name="Browser", snap=_lock(El("AXTextArea")),
                            enter_count=1, enter_modifier="cmd")
    key.assert_called_once_with(1, "cmd")


def test_return_keystroke_modifier():
    assert injection._return_keystroke() == "keystroke return"
    assert injection._return_keystroke("cmd") == "keystroke return using command down"


@pytest.fixture
def send_local(tmp_path, isolate_flags):
    """Run the real _send_local up to type_text and return its keyword arguments."""
    from heyvox.app_context import AppContext
    from heyvox.recording import RecordingStateMachine

    def run(profile, rule=None, ptt=False):
        config = HeyvoxConfig()
        ctx = AppContext()
        ctx.adapter = types.SimpleNamespace(should_auto_send=lambda: True, enter_count=1)
        machine = RecordingStateMachine(
            ctx=ctx, config=config, log_fn=lambda m: None, hud_send=lambda m: None)
        lock = types.SimpleNamespace(app_name="App", window_number=0, app_pid=1)
        outcome = types.SimpleNamespace(
            ok=True, tier_used=2, reason=None, element=None, message="", elapsed_ms=1)
        verified = types.SimpleNamespace(verified=True, retried=False, drift=False, detail="")
        with patch.object(HeyvoxConfig, "get_app_profile", return_value=profile), \
                patch("heyvox.audio.stt.transcribe_audio", return_value="Ein ganz normaler Satz"), \
                patch("heyvox.audio.stt.model_loaded", return_value=True), \
                patch("heyvox.input.target.resolve_lock", return_value=outcome), \
                patch("heyvox.input.target.page_rule_for", return_value=rule), \
                patch("heyvox.input.target.verify_paste", return_value=verified), \
                patch("heyvox.input.injection.type_text", return_value=True) as typed, \
                patch("heyvox.input.injection.save_frontmost_pid", return_value=1), \
                patch("heyvox.audio.cues.audio_cue"), \
                patch("heyvox.audio.cues.get_cues_dir", return_value=str(tmp_path)), \
                patch("heyvox.ipc.update_state"), \
                patch("heyvox.recording._release_recording_guard"), \
                patch("heyvox.recording._save_transcript", create=True), \
                patch("heyvox.history.save", create=True), \
                patch("heyvox.audio.media.resume_media"):
            machine._send_local(
                duration=3.0, audio_chunks=[], raw_rms_db=-30.0, ptt=ptt,
                recording_target=lock, stop_time=0.0)
        return typed.call_args.kwargs

    return run


def test_app_without_profile_never_gets_return(send_local):
    assert send_local(None)["enter_count"] == 0


def test_browser_profile_sends_on_listed_page_only(send_local):
    profile = CONFIG.get_app_profile("Browser")
    listed = send_local(profile, rule=profile.pages[0])
    assert (listed["enter_count"], listed["enter_modifier"]) == (1, "cmd")
    other = send_local(profile)
    assert (other["enter_count"], other["enter_modifier"]) == (0, "")


def test_held_key_never_sends(send_local):
    profile = CONFIG.get_app_profile("Browser")
    assert send_local(profile, rule=profile.pages[0], ptt=True)["enter_count"] == 0
