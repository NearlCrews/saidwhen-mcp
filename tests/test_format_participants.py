"""``db.format_participants`` — name resolution + truncation rules."""

from saidwhen.store.db import format_participants, lookup_contact_name


def test_empty_returns_unknown():
    assert format_participants("", {}) == "Unknown"
    assert format_participants(None, {}) == "Unknown"


def test_single_known_handle():
    out = format_participants("+15551112222", {"+15551112222": "Alice"})
    assert out == "Alice"


def test_unknown_handle_returned_raw():
    out = format_participants("+15559999999", {})
    assert out == "+15559999999"


def test_three_or_fewer_lists_each():
    contacts = {
        "+1": "Alice",
        "+2": "Bram",
        "+3": "Carol",
    }
    out = format_participants("+1,+2,+3", contacts)
    assert out == "Alice, Bram, Carol"


def test_more_than_three_truncates_with_others_count():
    contacts = {
        "+1": "Alice",
        "+2": "Bram",
        "+3": "Carol",
        "+4": "Dov",
        "+5": "Eve",
    }
    out = format_participants("+1,+2,+3,+4,+5", contacts)
    assert out == "Alice, Bram, Carol, and 2 others"


def test_exactly_four_names_one_other():
    out = format_participants("+1,+2,+3,+4", {"+1": "Alice", "+2": "Bram", "+3": "Carol"})
    assert out == "Alice, Bram, Carol, and 1 other"


def test_normalized_phone_lookup():
    """Raw 10-digit handle resolves via normalized E.164 key."""
    contacts = {"+15551234567": "Alice"}
    out = format_participants("5551234567", contacts)
    assert out == "Alice"


def test_whitespace_around_handles_is_stripped():
    contacts = {"+15551112222": "Alice"}
    out = format_participants(" +15551112222 , ", contacts)
    assert out == "Alice"


def test_partial_phone_number_does_not_resolve_to_wrong_contact():
    contacts = {"+15551234567": "Alice"}
    assert format_participants("+15551234", contacts) == "+15551234"


def test_email_lookup_is_case_insensitive():
    contacts = {"alice@example.com": "Alice"}
    assert format_participants("Alice@Example.com", contacts) == "Alice"


def test_lookup_tries_the_handle_as_written_then_its_comparison_form():
    book = {"+15551234567": "Alice", "bram@example.com": "Bram", "Short Code": "Bank"}

    assert lookup_contact_name(book, "+15551234567") == "Alice"
    assert lookup_contact_name(book, "(555) 123-4567") == "Alice"
    assert lookup_contact_name(book, "Bram@Example.com") == "Bram"
    assert lookup_contact_name(book, "Short Code") == "Bank"
    assert lookup_contact_name(book, "+15559999999") is None
