"""Name correction after engines that cannot take a glossary (issue #100)."""
import pytest

from heyvox.audio.name_fix import correct_names, names_from_store


def _rec(right, *, pinned=True, kind="public", confidence=1.0, wrong=()):
    return {"right": right, "pinned": pinned, "kind": kind,
            "confidence": confidence, "wrong": list(wrong)}


@pytest.fixture
def names():
    return names_from_store([_rec("Stephen"), _rec("Lightspeed"), _rec("Conductor"), _rec("AcmeCloud")])


@pytest.mark.parametrize("heard, expected", [
    ("Frag Steven danach.", "Frag Stephen danach."),
    ("Stevens Nachricht kam an.", "Stephens Nachricht kam an."),
    ("Das läuft in Light Speed.", "Das läuft in Lightspeed."),
    ("Das läuft in Light-Speed.", "Das läuft in Lightspeed."),
    ("Der Konduktor, nicht der andere.", "Der Conductor, nicht der andere."),
    ("Lösung von Acne Cloud, ja.", "Lösung von AcmeCloud, ja."),
    ("Steven und Steven", "Stephen und Stephen"),
])
def test_corrects_a_name_that_sounds_the_same(names, heard, expected):
    assert correct_names(heard, names) == expected


@pytest.mark.parametrize("text", [
    "",
    "Stephen hat geschrieben, Stephens Antwort fehlt.",
    "ein steven im Satz",                       # not capitalised: not a name
    "Die CONDUCTOR.md und Conductor/Steven.py",  # file names and paths
    "steven@example.com, @Steven, Steven_2",
    "Die Light Speeds sind zwei.",              # plural, not a misspelling
    "Die Steine und Stephan, Stefanie",
    "Light\nSpeed",                             # not one phrase
])
def test_leaves_everything_else_alone(names, text):
    assert correct_names(text, names) == text


def test_learned_misspellings_are_not_replaced_literally():
    names = names_from_store([_rec("Lettuce", wrong=["letter", "Brief"])])
    assert correct_names("Der Brief, the letter", names) == "Der Brief, the letter"


@pytest.mark.parametrize("record", [
    _rec("Anna"),                               # too short to be safe
    _rec("Stephen", confidence=0.5),
    _rec("Stephen", pinned=False),              # an ordinary learned word
    _rec("stephen"),
    _rec("STEPHEN"),
    _rec("Stephen Miller"),
])
def test_only_confirmed_single_word_names_are_used(record):
    assert names_from_store([record]) == {}


def test_names_that_sound_alike_are_both_left_out():
    assert names_from_store([_rec("Stephen"), _rec("Steven")]) == {}


def test_private_names_count_without_a_pin():
    assert list(names_from_store([_rec("Stephen", pinned=False, kind="private")]).values()) == ["Stephen"]


def test_corrections_are_logged(names):
    lines = []
    correct_names("Frag Steven.", names, lines.append)
    assert lines == ["Name corrected: 'Steven' -> 'Stephen'"]
