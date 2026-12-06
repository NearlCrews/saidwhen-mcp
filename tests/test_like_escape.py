"""``db.like_escape`` — escape LIKE wildcards for safe ``LIKE ? ESCAPE '\\'``."""

from saidwhen.store.db import like_escape


def test_percent_is_escaped():
    assert like_escape("a%b") == "a\\%b"


def test_underscore_is_escaped():
    assert like_escape("a_b") == "a\\_b"


def test_backslash_is_escaped():
    assert like_escape("a\\b") == "a\\\\b"


def test_plain_text_unchanged():
    assert like_escape("Mom") == "Mom"


def test_escapes_combine_correctly():
    # Backslash must be escaped FIRST so we don't double-escape the
    # backslashes we add for ``%`` / ``_``.
    assert like_escape("100%\\_off") == "100\\%\\\\\\_off"
