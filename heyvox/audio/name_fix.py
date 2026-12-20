"""Correct misspelled names in a transcript from the learned glossary.

For engines without prompt or glossary support (Cohere Transcribe): they hear a
name correctly but write another spelling ("Steven" for "Stephen", "Light Speed"
for "Lightspeed").

The store's ``wrong`` forms are deliberately not used. They were collected as
hints for a prompt, and replacing them literally would damage normal text: a
real store maps "letter" to a product name. Only the ``right`` forms count,
only those that are names, and only for a spelling that sounds the same. A name
left wrong is easy to spot, a changed normal word is not.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

_MIN_NAME_LEN = 5
# Two separate words may differ from a name by one letter only if it is long;
# with short names that hits ordinary word pairs.
_MIN_FUZZY_LEN = 9
_MIN_CONFIDENCE = 0.9

_WORD = re.compile(r"[^\W\d_]+")
# Part of a file name, path, address or identifier ("CLAUDE.md"): leave alone.
_IN_CODE_BEFORE = re.compile(r"[\w./\\@]\Z")
_IN_CODE_AFTER = re.compile(r"[\d_/\\@]|\.\w")


def _sound(word: str) -> str:
    """Spelling with letters that sound alike made equal: Stephen = Steven."""
    s = "".join(c for c in word.lower() if c.isalpha())
    for old, new in (("ph", "f"), ("th", "t"), ("ck", "k"), ("ß", "ss"), ("v", "f"), ("y", "i")):
        s = s.replace(old, new)
    s = re.sub(r"c(?=[eiäö])", "z", s).replace("c", "k")
    return re.sub(r"(.)\1+", r"\1", s)


def _one_edit_apart(a: str, b: str) -> bool:
    """True for exactly one changed, added or missing letter, but not at the
    end: "Rocket Links" is a plural, not a misspelling."""
    if a == b or abs(len(a) - len(b)) > 1 or a.startswith(b) or b.startswith(a):
        return False
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    return a[i + 1:] == b[i + 1:] or a[i:] == b[i + 1:] or a[i + 1:] == b[i:]


def names_from_store(records: Iterable[dict]) -> dict[str, str]:
    """Return {sound: name} for the names in the vocabulary store.

    A name is one capitalised word the user pinned or the learner marked as
    private. Two names that sound the same are both left out.
    """
    names: dict[str, str] = {}
    ambiguous = set()
    for rec in records:
        right = str(rec.get("right", "")).strip()
        if not (rec.get("pinned") or rec.get("kind") == "private"):
            continue
        if float(rec.get("confidence", 0)) < _MIN_CONFIDENCE:
            continue
        if len(right) < _MIN_NAME_LEN or not _WORD.fullmatch(right):
            continue
        if not right[0].isupper() or right.isupper():
            continue
        sound = _sound(right)
        if names.setdefault(sound, right) != right:
            ambiguous.add(sound)
    return {s: n for s, n in names.items() if s not in ambiguous}


def load_names() -> dict[str, str]:
    from heyvox.audio.vocab_learner import load_store

    return names_from_store(load_store().values())


def _match_pair(first: str, second: str, names: dict[str, str]) -> str | None:
    sound = _sound(first + second)
    if sound in names:
        return names[sound]
    for known, name in names.items():
        if len(name) >= _MIN_FUZZY_LEN and _one_edit_apart(sound, known):
            return name
    return None


def _match_word(word: str, names: dict[str, str]) -> str | None:
    if len(word) < _MIN_NAME_LEN:
        return None
    name = names.get(_sound(word))
    if name:
        return name
    if word.endswith("s"):  # genitive: "Stevens Nachricht"
        name = names.get(_sound(word[:-1]))
        if name and name.lower() != word[:-1].lower():
            return name + "s"
    return None


def correct_names(
    text: str, names: dict[str, str], log: Callable[[str], None] | None = None
) -> str:
    """Return ``text`` with known names spelled as in ``names``.

    Only capitalised words are looked at, alone and as a pair joined by one
    space or hyphen.
    """
    if not names:
        return text
    words = [m for m in _WORD.finditer(text)]
    out, pos, i = [], 0, 0
    while i < len(words):
        m = words[i]
        name, end = None, m.end()
        in_code = _IN_CODE_BEFORE.search(text, max(0, m.start() - 1), m.start()) or (
            _IN_CODE_AFTER.match(text, m.end()))
        if m.group()[0].isupper() and not in_code:
            if i + 1 < len(words):
                n = words[i + 1]
                if (text[m.end():n.start()] in (" ", "-") and n.group()[0].isupper()
                        and not _IN_CODE_AFTER.match(text, n.end())):
                    name = _match_pair(m.group(), n.group(), names)
                    if name:
                        end = n.end()
                        i += 1
            if not name:
                name = _match_word(m.group(), names)
        if name and text[m.start():end] != name:
            if log:
                log(f"Name corrected: {text[m.start():end]!r} -> {name!r}")
            out += [text[pos:m.start()], name]
            pos = end
        i += 1
    return "".join(out) + text[pos:]
