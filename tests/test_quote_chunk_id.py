"""``sync._quote_chunk_id`` — accept/reject + injection edge cases."""

from saidwhen import sync


def test_quote_valid_ids():
    assert sync._quote_chunk_id("123_0") == "'123_0'"
    assert sync._quote_chunk_id("abc-42_7") == "'abc-42_7'"


def test_reject_single_quote():
    assert sync._quote_chunk_id("123'0") is None


def test_reject_semicolon():
    assert sync._quote_chunk_id("123;DROP") is None


def test_reject_parens():
    assert sync._quote_chunk_id("123)") is None


def test_reject_empty():
    assert sync._quote_chunk_id("") is None


def test_reject_non_string():
    assert sync._quote_chunk_id(None) is None
    assert sync._quote_chunk_id(42) is None


def test_double_dash_inside_quotes_is_safe():
    # ``--`` is comment-out only if unquoted; inside the SQL literal it's fine.
    assert sync._quote_chunk_id("123--DROP") == "'123--DROP'"


def test_reject_space():
    assert sync._quote_chunk_id("123 0") is None


def test_reject_quote_inside():
    # Reject even though we'd also escape it — defence in depth.
    assert sync._quote_chunk_id("a'b") is None


def test_reject_backslash():
    assert sync._quote_chunk_id("a\\b") is None


def test_reject_null_byte():
    assert sync._quote_chunk_id("a\x00b") is None


def test_reject_trailing_newline():
    assert sync._quote_chunk_id("abc\n") is None


def test_reject_unicode_letters():
    # Strict ASCII — unicode lookalikes are out.
    assert sync._quote_chunk_id("café_1") is None


def test_accept_underscore_dash_alnum():
    assert sync._quote_chunk_id("Chat-42_idx_7") == "'Chat-42_idx_7'"


def test_identifier_length_is_bounded():
    accepted = "a" * 128
    assert sync._quote_chunk_id(accepted) == f"'{accepted}'"
    assert sync._quote_chunk_id("a" * 129) is None
