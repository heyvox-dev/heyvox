"""Guard tests for DEF-287 (issue #87): dictation ended on the clipboard.

2026-12-18/19, 2 of about 30 pastes into Orca:
1. The input's AXTitle/AXDescription is its placeholder, which Orca swaps for a
   suggested next message when the agent finishes. Same input, other title.
2. While Orca rebuilds its view, focus is on the AXWebArea for 1-2 s; the old
   input is gone and a new one appears. AXWebArea counts as a text role, so the
   DEF-271 refocus step did not run.
"""
import sys
import types
from unittest.mock import MagicMock, patch

import pytest

from heyvox.config import HeyvoxConfig
from heyvox.input import target

DEFAULT = "Ask anything"
SUGGESTION = "check whether the mail was sent"


class El:
    def __init__(self, role, text=None, children=()):
        self.attrs = {"AXRole": role, "AXTitle": text, "AXDescription": text}
        self.children = list(children)
        self.parent = None
        self.alive = True
        for c in self.children:
            c.parent = self


class App:
    """AX double: window > web area > (composer, search field) + a second page."""

    def __init__(self):
        self.composer = El("AXTextArea", DEFAULT)
        self.search = El("AXTextField", "Find files")
        self.page = El("AXWebArea", "App", [El("AXGroup", None, [self.composer, self.search])])
        self.other_page = El("AXWebArea", "Embedded page")
        self.window = El("AXWindow", "App", [self.page, self.other_page])
        self.focused = self.composer
        self.focus_sets = []
        self.on_sleep = None

    def replace_composer(self, text):
        new = El("AXTextArea", text)
        new.parent = self.composer.parent
        new.parent.children[0] = new
        self.composer.alive = False
        self.composer = new
        return new

    def copy(self, el, attr, _):
        if el == "ax-app":
            return {
                "AXFocusedUIElement": (0, self.focused),
                "AXFocusedWindow": (0, self.window),
            }.get(attr, (-25205, None))
        if not el.alive:
            return -25202, None
        if attr == "AXChildren":
            return 0, el.children
        if attr == "AXParent":
            return (0, el.parent) if el.parent else (-25205, None)
        v = el.attrs.get(attr)
        return (0, v) if v is not None else (-25205, None)

    def set(self, el, attr, val):
        if el != "ax-app" and not el.alive:
            return -25202
        if attr == "AXFocused" and val:
            self.focus_sets.append(el)
            self.focused = el
        return 0

    def sleep(self, _):
        if self.on_sleep:
            self.on_sleep()


@pytest.fixture
def app(monkeypatch):
    app = App()
    target._KNOWN_FIELDS.clear()
    monkeypatch.setattr(target._time, "sleep", app.sleep)
    app.logs = []
    monkeypatch.setattr(target, "_log", app.logs.append)
    monkeypatch.setattr(target, "_yank_back_app_and_workspace", lambda *a: None)
    monkeypatch.setitem(sys.modules, "AppKit", MagicMock())
    monkeypatch.setitem(sys.modules, "CoreFoundation", MagicMock())
    monkeypatch.setitem(sys.modules, "ApplicationServices", types.SimpleNamespace(
        AXUIElementCreateApplication=lambda pid: "ax-app",
        AXUIElementCopyAttributeValue=app.copy,
        AXUIElementSetAttributeValue=app.set,
    ))
    yield app
    target._KNOWN_FIELDS.clear()


def _lock(app, element="composer", **kw):
    field = app.composer
    base = dict(
        app_bundle_id="com.stablyai.orca", app_pid=123, window_number=0,
        ax_role_path=(), leaf_role="AXTextArea",
        leaf_title=field.attrs["AXTitle"],
        leaf_description=field.attrs["AXDescription"],
        focused_was_text_field=True, app_name="Orca",
        leaf_element=field if element == "composer" else element,
    )
    base.update(kw)
    return target.TargetLock(**base)


def _resolve(lock):
    return target.resolve_lock(lock, config=HeyvoxConfig())


# --- Case 1: the displayed text changed ------------------------------------

def test_same_input_with_changed_title_is_accepted(app):
    lock = _lock(app)
    app.composer.attrs.update(AXTitle=SUGGESTION, AXDescription=SUGGESTION)

    out = _resolve(lock)

    assert out.ok is True and out.tier_used == 2
    assert app.focused is app.composer
    # The next search by description must use the text shown now.
    assert target._KNOWN_FIELDS["com.stablyai.orca"] == ("AXTextArea", SUGGESTION)


def test_different_input_with_same_role_is_refused(app):
    other = El("AXTextArea", "Commit message")
    app.page.children.append(other)
    other.parent = app.page
    lock = _lock(app)
    app.focused = other

    out = _resolve(lock)

    assert out.ok is False
    assert out.reason == target.FailReason.MULTI_FIELD_NO_SHORTCUT
    assert app.focused is other and not app.focus_sets


def test_different_input_with_other_role_is_refused(app):
    lock = _lock(app)
    app.focused = app.search

    assert _resolve(lock).ok is False
    assert app.focused is app.search and not app.focus_sets


def test_recreated_input_with_other_title_is_refused(app):
    # Handle gone and text differs: cannot be told from another input.
    lock = _lock(app)
    app.focused = app.replace_composer(SUGGESTION)

    assert _resolve(lock).ok is False


def test_changed_title_without_a_handle_is_refused(app):
    lock = _lock(app, element=None)
    app.composer.attrs.update(AXTitle=SUGGESTION, AXDescription=SUGGESTION)

    assert _resolve(lock).ok is False


# --- Case 2: focus on the web area -----------------------------------------

def test_web_area_focus_returns_to_the_captured_input(app):
    lock = _lock(app)
    app.composer.attrs.update(AXTitle=SUGGESTION, AXDescription=SUGGESTION)
    app.focused = app.page

    assert _resolve(lock).ok is True
    assert app.focused is app.composer


def test_web_area_focus_finds_the_recreated_input(app):
    lock = _lock(app)
    new = app.replace_composer(DEFAULT)
    app.focused = app.page

    assert _resolve(lock).ok is True
    assert app.focused is new


def test_web_area_focus_waits_for_the_rebuilt_view(app):
    lock = _lock(app)
    old = app.composer
    old.alive = False
    group = old.parent
    group.children.remove(old)
    app.focused = app.page
    sleeps = []

    def rebuild():
        sleeps.append(1)
        if len(sleeps) == 4:
            new = El("AXTextArea", DEFAULT)
            new.parent = group
            group.children.append(new)
            app.focused = app.composer = new

    app.on_sleep = rebuild

    assert _resolve(lock).ok is True
    assert app.focused is app.composer is not old


def test_web_area_focus_moving_to_another_input_is_refused(app):
    lock = _lock(app)
    app.composer.alive = False
    app.composer.parent.children.remove(app.composer)
    app.focused = app.page
    app.on_sleep = lambda: setattr(app, "focused", app.search) if app.focused is app.page else None

    assert _resolve(lock).ok is False
    assert app.focused is app.search and not app.focus_sets


def test_foreign_web_area_keeps_focus(app):
    # An embedded page or rich-text frame that does not contain the input.
    lock = _lock(app)
    app.focused = app.other_page

    assert _resolve(lock).ok is False
    assert app.focused is app.other_page and not app.focus_sets


# --- The handle itself -----------------------------------------------------

@pytest.mark.parametrize("role,kept", [("AXTextArea", True), ("AXWebArea", False), ("AXButton", False)])
def test_capture_keeps_the_handle_of_inputs_only(monkeypatch, role, kept):
    from tests.test_target_lock import _build_ax_mock

    ax, focused, _ = _build_ax_mock(focused_role=role)
    appkit = MagicMock()
    monkeypatch.setitem(sys.modules, "AppKit", appkit)
    monkeypatch.setitem(sys.modules, "ApplicationServices", ax)
    with patch.object(target, "_app_under_mouse", return_value=("App", 1)):
        lock = target.capture_lock()

    assert lock.leaf_role == role
    assert (lock.leaf_element is focused) is kept
    assert "leaf_element" not in repr(lock)
