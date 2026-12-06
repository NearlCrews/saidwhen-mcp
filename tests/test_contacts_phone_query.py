"""Phone-number queries resolve regardless of punctuation or country prefix."""

import pytest

from saidwhen.store import contacts, db


@pytest.fixture
def phone_contacts(mirror):
    db.upsert_contact(mirror, "+15551234567", "Pat Example", 1)
    db.upsert_contact(mirror, "+447700900123", "London Office", 2)
    db.upsert_contact(mirror, "pat2024123@example.com", "Email Person", 3)
    mirror.commit()
    return mirror


@pytest.mark.parametrize(
    "query",
    [
        "(555) 123-4567",
        "555-123-4567",
        "555.123.4567",
        "5551234567",
        "1 555 123 4567",
        "+1 (555) 123-4567",
        "+15551234567",
    ],
)
def test_us_phone_formats_resolve_to_stored_e164_address(phone_contacts, query):
    result = contacts.resolve_identity(phone_contacts, query)

    assert result["status"] == "unique"
    assert result["candidates"][0]["name"] == "Pat Example"
    assert result["candidates"][0]["addresses"] == ["+15551234567"]


def test_international_phone_with_spaces_resolves(phone_contacts):
    result = contacts.resolve_identity(phone_contacts, "+44 7700 900123")

    assert result["status"] == "unique"
    assert result["candidates"][0]["name"] == "London Office"


def test_partial_phone_digits_match_by_substring(phone_contacts):
    result = contacts.resolve_identity(phone_contacts, "123-4567")

    assert result["status"] == "unique"
    assert result["candidates"][0]["name"] == "Pat Example"


def test_name_and_email_queries_are_not_treated_as_phone_numbers(phone_contacts):
    # Seven digits inside an email must not turn the query into a phone search.
    email = contacts.resolve_identity(phone_contacts, "pat2024123@example.com")
    name = contacts.resolve_identity(phone_contacts, "Pat")

    assert email["status"] == "unique"
    assert email["candidates"][0]["name"] == "Email Person"
    # A whole-word name match outranks the "pat" inside the email address.
    assert name["status"] == "unique"
    assert name["candidates"][0]["name"] == "Pat Example"


def test_short_digit_strings_do_not_trigger_phone_matching(phone_contacts):
    assert contacts.resolve_identity(phone_contacts, "45-67")["status"] == "not_found"
