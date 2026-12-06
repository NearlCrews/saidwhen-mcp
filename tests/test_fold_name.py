"""``db.fold_name`` is the one comparison form shared by name matching."""

from __future__ import annotations

import pytest

from saidwhen.store import db


@pytest.mark.parametrize(
    ("raw", "folded"),
    [
        ("José Example", "jose example"),
        ("Jose\u0301 Example", "jose example"),
        ("  Sam   J.  Example ", "sam j example"),
        ("Example, Sam", "example sam"),
        ("Pat O’Hara", "pat ohara"),
        ("Pat O'Hara", "pat ohara"),
        ("Anne-Marie Example", "anne marie example"),
        ("STRASSE", "strasse"),
        ("Straße", "strasse"),
        ("", ""),
        ("Mom \u2764\ufe0f", "mom"),
        # Nothing to fold: compared as written, so the name still equals itself.
        (" ... ", "..."),
        ("\u2764\ufe0f", "\u2764\ufe0f"),
    ],
)
def test_fold_name_ignores_case_accents_apostrophes_and_punctuation(raw, folded):
    assert db.fold_name(raw) == folded


def test_fold_name_keeps_marks_that_distinguish_non_latin_letters():
    # A voiced kana differs from its unvoiced base only by a combining mark
    # outside the Latin diacritics block; the two must not compare equal.
    assert db.fold_name("\u304c") != db.fold_name("\u304b")
    assert db.fold_name("\u304b\u3099") == db.fold_name("\u304c")


def test_ascii_names_fold_the_same_way_as_any_other_text():
    # ASCII takes a table-driven shortcut; appending a non-ASCII letter sends
    # the same text down the general path, where it must fold identically.
    samples = ["".join(map(chr, range(128))), "  O'Hara-Sample, Jr.  ", "a_b`c\td", "42 Main St #3"]
    for sample in samples:
        assert db.fold_name(sample + " \u00e9") == f"{db.fold_name(sample)} e".strip()
