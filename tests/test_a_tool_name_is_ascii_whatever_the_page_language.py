"""A localised page produced a mixed-script tool name.

MEASURED on board 13's C21, which passed while compiling:

    input_wolframalphaの入力フィールド

WolframAlpha served a Japanese-localised DOM and the label went into the tool
name verbatim. The cause is one line in `_sanitize_name`:

    if char.isalnum():

`str.isalnum()` is True for EVERY Unicode letter -- `'入'.isalnum()` is `True` --
so the filter that looks like it keeps `[a-z0-9]` actually keeps all the world's
alphabets. Only punctuation was ever removed.

Why it matters beyond tidiness: a tool name is an identifier a model must repeat
back exactly to call the tool. Asking a driver to reproduce
`の入力フィールド` character-for-character is a needless failure mode, it is
unreadable in a trace when diagnosing a run, and the same element yields a
different name depending on which locale the site decided to serve -- so a name
is not stable across runs of the same task.

Fixed by normalising rather than deleting: NFKD first, so accented Latin
degrades to its base letters (`Preisprüfung` -> `preisprufung`) instead of losing
them. Only when nothing ASCII survives -- a wholly non-Latin label -- does the
name fall back to a short deterministic digest of the original text, which keeps
it STABLE for the same label and DISTINCT between different ones. Collisions are
already handled by `_unique_name`.
"""
from __future__ import annotations

import pytest

from hydra_aci.heads.head4_schema import SchemaEngine as _H4

_sanitize = _H4._sanitize_name


def test_the_leak_mechanism_is_real():
    """Records why the old filter did not work, so nobody restores it."""
    assert "入".isalnum() is True
    assert "の".isalnum() is True


def test_the_measured_name_is_now_ascii():
    """THE REGRESSION -- board 13's C21."""
    name = _sanitize("wolframalphaの入力フィールド")
    assert name.isascii(), name
    assert "wolframalpha" in name


def test_plain_english_labels_are_unchanged():
    """The common path must not move."""
    assert _sanitize("Search Query") == "search_query"
    assert _sanitize("First Name") == "first_name"
    assert _sanitize("Add to Cart") == "add_to_cart"


def test_accented_latin_degrades_to_its_base_letters():
    """Deleting them would turn `Preisprüfung` into `preispr_fung`; normalising
    keeps the word readable."""
    assert _sanitize("Preisprüfung") == "preisprufung"
    assert _sanitize("Café Menu") == "cafe_menu"
    assert _sanitize("Año Nuevo") == "ano_nuevo"


@pytest.mark.parametrize(
    "label",
    ["入力フィールド", "搜索", "поиск", "بحث", "검색"],
)
def test_a_wholly_non_latin_label_still_gets_a_usable_name(label):
    """An empty name would be unusable and would collide with every other
    empty one. A digest keeps it addressable."""
    name = _sanitize(label)
    assert name, f"{label!r} produced no name at all"
    assert name.isascii(), name


def test_the_same_label_always_gets_the_same_name():
    """Stability is the point -- a name that changed between runs would make a
    task unrepeatable."""
    assert _sanitize("入力フィールド") == _sanitize("入力フィールド")


def test_different_non_latin_labels_get_different_names():
    assert _sanitize("入力フィールド") != _sanitize("検索ボタン")


def test_mixed_scripts_keep_the_latin_part():
    """`input_wolframalphaの入力フィールド` should still say wolframalpha -- the
    readable part is the useful part."""
    name = _sanitize("click_送信 submit")
    assert name.isascii()
    assert "submit" in name


def test_the_length_limit_still_holds():
    assert len(_sanitize("a" * 200)) <= 64


def test_empty_input_is_not_an_error():
    assert isinstance(_sanitize(""), str)
