"""``db.is_fts_query_error`` classifies user MATCH syntax, not store damage."""

import sqlite3

import pytest

from saidwhen.store import db


def _match_error(query: str) -> sqlite3.OperationalError:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE f USING fts5(text)")
        with pytest.raises(sqlite3.OperationalError) as caught:
            conn.execute("SELECT * FROM f WHERE f MATCH ?", (query,)).fetchall()
        return caught.value
    finally:
        conn.close()


@pytest.mark.parametrize(
    "query",
    [
        # Hyphens and colons parse as FTS5 column filters.
        "check-in",
        "Wi-Fi",
        "re: dinner",
        "3:30",
        "-x",
        # Ordinary syntax errors.
        '"unterminated',
        "don't",
        "c++",
        "a OR",
        "*",
        "NEAR(a b, x)",
        pytest.param("(" * 2000 + "a" + ")" * 2000, id="deep-nesting"),
    ],
)
def test_natural_language_punctuation_is_a_query_error(query):
    assert db.is_fts_query_error(_match_error(query))


@pytest.mark.parametrize(
    "message",
    [
        "no such table: messages_fts",
        "database disk image is malformed",
        "fts5: missing row 7 from content table 'main'.'messages'",
        "database is locked",
    ],
)
def test_store_failures_are_not_query_errors(message):
    assert not db.is_fts_query_error(sqlite3.OperationalError(message))
