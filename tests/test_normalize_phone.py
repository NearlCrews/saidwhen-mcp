"""Phone-number normalization edge cases."""

import itertools

import pytest

from saidwhen import config
from saidwhen.store import contacts, db
from saidwhen.store.db import normalize_phone
from tests._provider_contacts import refresh_with


def test_10_digit_us():
    assert normalize_phone("5551234567") == "+15551234567"


def test_10_digit_us_with_formatting():
    assert normalize_phone("(555) 123-4567") == "+15551234567"
    assert normalize_phone("555-123-4567") == "+15551234567"
    assert normalize_phone("555.123.4567") == "+15551234567"


def test_11_digit_with_leading_one():
    assert normalize_phone("15551234567") == "+15551234567"
    assert normalize_phone("1-555-123-4567") == "+15551234567"


def test_already_e164_passthrough():
    assert normalize_phone("+15551234567") == "+15551234567"


def test_short_code_unchanged():
    """Short codes (5-6 digits) are returned with stripped whitespace, no +."""
    assert normalize_phone("12345") == "12345"


def test_international_long_number_gets_plus():
    assert normalize_phone("447700900123") == "+447700900123"


def test_email_passthrough_strips_whitespace():
    """Non-numeric input has no digits → falls through to stripped input."""
    assert normalize_phone("alice@example.com") == "alice@example.com"
    assert normalize_phone("  alice@example.com  ") == "alice@example.com"


def test_empty_string():
    assert normalize_phone("") == ""


def test_email_containing_digits_is_not_rewritten_as_a_phone():
    # SMS-gateway and numbered addresses must not collide with a real phone key.
    assert normalize_phone("5551234567@example.com") == "5551234567@example.com"
    assert normalize_phone(" pat2024123@example.com ") == "pat2024123@example.com"


def test_explicit_international_prefix_is_not_rewritten_as_a_us_number():
    # Ten digits after an explicit "+" (Norway, Denmark, Singapore) are
    # already E.164; prefixing "+1" would collide with a US number.
    assert normalize_phone("+4715551234") == "+4715551234"
    assert normalize_phone("+47 15 55 12 34") == "+4715551234"
    assert normalize_phone(" +65 6555 1234 ") == "+6565551234"
    # Unchanged: no explicit prefix, or already a +1 number.
    assert normalize_phone("4715551234") == "+14715551234"
    assert normalize_phone("+1 (555) 123-4567") == "+15551234567"
    assert normalize_phone("+12345") == "+12345"


# ---------------------------------------------------------------------------
# Numbers written in forms other than plain US (IMSG_DEFAULT_REGION)
# ---------------------------------------------------------------------------


@pytest.fixture
def region(monkeypatch):
    """Set the default region for one test and drop parses cached under another."""

    def set_region(code: str) -> None:
        monkeypatch.setattr(config, "DEFAULT_REGION", code)

    # Bound now: a test may replace ``db._parse_phone`` with a plain function.
    parse_cache = db._parse_phone
    parse_cache.cache_clear()
    yield set_region
    parse_cache.cache_clear()


def test_national_number_is_read_in_the_default_region(region):
    region("GB")
    assert normalize_phone("07700 900123") == "+447700900123"
    assert normalize_phone("(07700) 900-123") == "+447700900123"
    assert normalize_phone("7700 900123") == "+447700900123"

    # The same text is not a possible US number, so it keeps the digit form.
    region("US")
    assert normalize_phone("07700 900123") == "+07700900123"


@pytest.mark.parametrize("default_region", ["US", "GB"])
@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("0044 7700 900123", "+447700900123"),
        ("00-44-7700-900123", "+447700900123"),
        ("011 44 7700 900123", "+447700900123"),
        ("+44 (0)7700 900123", "+447700900123"),
        ("+44 07700 900123", "+447700900123"),
        ("+1 (555) 123-4567 x89", "+15551234567"),
        ("+1 555 123 4567 ext. 89", "+15551234567"),
        ("+1 555-123-4567,,123", "+15551234567"),
        ("011 44 7700 900123 x5", "+447700900123"),
    ],
)
def test_country_code_forms_read_the_same_in_every_region(
    region, default_region, written, expected
):
    region(default_region)
    assert normalize_phone(written) == expected


def test_pause_then_extension_is_dropped_from_a_national_number(region):
    region("US")
    assert normalize_phone("555-123-4567,,123") == "+15551234567"
    assert normalize_phone("555-123-4567;123") == "+15551234567"
    assert normalize_phone("(555) 123-4567 x89") == "+15551234567"


@pytest.mark.parametrize("default_region", ["US", "GB", "DE", "AR"])
def test_e164_handles_are_unchanged_in_every_region(region, default_region):
    region(default_region)
    for handle in ("+15551230001", "+447700900123", "+4715551234", "+6565551234"):
        assert normalize_phone(handle) == handle
        assert normalize_phone(f"  {handle} ") == handle


def test_service_codes_are_not_given_a_country_code(region):
    # "12345" has a length a UK local number can have; it must stay a code.
    region("GB")
    assert normalize_phone("12345") == "12345"
    assert normalize_phone(" 60606 ") == "60606"
    assert normalize_phone("+12345") == "+12345"
    assert normalize_phone("***-***-1234") == "***-***-1234"


def test_number_without_its_area_code_keeps_the_digit_form(region):
    # Seven digits are dialable locally in the US but can never equal a handle.
    region("US")
    assert normalize_phone("555-0100") == "+5550100"


def test_number_too_long_for_the_default_region_keeps_its_digits(region):
    region("GB")
    # Eleven digits beginning with 1 are a US number saved without "+".
    assert normalize_phone("15551230001") == "+15551230001"
    region("US")
    assert normalize_phone("447700900123") == "+447700900123"
    assert normalize_phone("+999 1234 5678") == "+99912345678"


def test_letters_are_never_read_as_keypad_digits(region):
    region("US")
    # Six digits plus a label is not a ten-digit number.
    assert normalize_phone("555-123 home") == "555-123 home"
    assert normalize_phone("1-800-FLOWERS") == "1-800-FLOWERS"
    assert normalize_phone("+44 7700 900123 (work)") == "+447700900123"
    assert normalize_phone("Mobile: 555-123-4567") == "+15551234567"
    # A trailing label is dropped, not dialled.
    assert normalize_phone("555-123-4567 cell") == "+15551234567"
    assert normalize_phone("(555) 123-4567 (work)") == "+15551234567"
    assert normalize_phone("5551234 home") == "+5551234"
    region("GB")
    assert normalize_phone("07700 900123 home") == "+447700900123"


def test_normalized_values_are_stable_when_normalized_again(region):
    for default_region in ("US", "GB"):
        region(default_region)
        for written in (
            "07700 900123",
            "0044 7700 900123",
            "+44 (0)7700 900123",
            "555-123-4567,,123",
            "447700900123",
            "555-0100",
            "12345",
            "alice@example.com",
        ):
            once = normalize_phone(written)
            assert normalize_phone(once) == once


def test_same_text_is_not_served_from_another_regions_cache(region):
    region("US")
    assert normalize_phone("5551230001") == "+15551230001"
    region("GB")
    assert normalize_phone("5551230001") == "+445551230001"
    region("US")
    assert normalize_phone("5551230001") == "+15551230001"


def test_address_key_and_phone_queries_use_the_default_region(region):
    region("GB")
    assert db.address_key("07700 900123") == db.address_key("+447700900123")
    assert contacts.phone_query_forms("07700 900123") == ("+447700900123", "07700900123")


def test_national_address_book_number_names_its_e164_handle(mirror, monkeypatch, region):
    region("GB")
    db.upsert_contact(mirror, "+447700900123", "+447700900123")
    mirror.commit()

    refresh_with(mirror, monkeypatch, apple={"07700 900123": "Alice Example"})

    assert db.get_contact_names(mirror, ["+447700900123"]) == {"+447700900123": "Alice Example"}


def test_arbitrary_text_never_raises_and_is_deterministic(region):
    fragments = [
        "",
        " ",
        "+",
        "00",
        "011",
        "44",
        "(0)",
        "7700 900123",
        "555-123-4567",
        " x89",
        ",,123",
        "ext",
        "tel:",
        ";phone-context=+44",
        "@",
        "*#",
        "\x00",
        "\ud800",
        "٤٤",
        "７７",
        "＋",
    ]
    samples = ["".join(parts) for parts in itertools.product(fragments, repeat=3)]
    samples += ["+" * 70, "5" * 10_000, "(" * 300 + "5551234567", "+1 555\x00123 4567"]
    for default_region in ("US", "GB"):
        region(default_region)
        for sample in samples:
            first = normalize_phone(sample)
            assert isinstance(first, str)
            assert normalize_phone(sample) == first


def test_overlong_text_is_not_handed_to_the_parser(region, monkeypatch):
    region("US")
    parsed: list[str] = []

    def record(text: str, configured_region: str) -> str | None:
        parsed.append(text)
        return None

    monkeypatch.setattr(db, "_parse_phone", record)
    at_limit = "555-123-4567".ljust(db._PHONE_PARSE_MAX_CHARS, "-")
    over_limit = at_limit + "-"

    assert normalize_phone(at_limit) == "+5551234567"
    assert normalize_phone(over_limit) == "+5551234567"
    assert normalize_phone("5" * 10_000) == "+" + "5" * 10_000

    assert parsed == [at_limit]
    assert db._PHONE_PARSE_MAX_CHARS <= 250


def test_region_the_library_does_not_know_falls_back_to_the_default(monkeypatch, capsys):
    monkeypatch.setenv("IMSG_DEFAULT_REGION", "ZZ")

    assert config._region_code("IMSG_DEFAULT_REGION", "US") == "US"
    err = capsys.readouterr().err
    assert "the United Kingdom is GB" in err
    assert "using default US" in err
    assert "ZZ" not in err


@pytest.mark.parametrize(("raw", "expected"), [("GB", "GB"), ("gb", "GB"), (" de ", "DE")])
def test_region_setting_accepts_two_letter_codes(monkeypatch, capsys, raw, expected):
    monkeypatch.setenv("IMSG_DEFAULT_REGION", raw)

    assert config._region_code("IMSG_DEFAULT_REGION", "US") == expected
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("raw", ["GBR", "4", "U1", "G B", "en_GB", "ÅÄ", "x" * 300])
def test_region_setting_rejects_other_text_without_echoing_it(monkeypatch, capsys, raw):
    monkeypatch.setenv("IMSG_DEFAULT_REGION", raw)

    assert config._region_code("IMSG_DEFAULT_REGION", "US") == "US"
    err = capsys.readouterr().err
    assert err.startswith("Warning: IMSG_DEFAULT_REGION must be a two-letter ISO 3166-1 region")
    assert raw not in err


def test_unset_or_blank_region_setting_is_the_default_without_a_warning(monkeypatch, capsys):
    monkeypatch.delenv("IMSG_DEFAULT_REGION", raising=False)
    assert config._region_code("IMSG_DEFAULT_REGION", "US") == "US"
    monkeypatch.setenv("IMSG_DEFAULT_REGION", "  ")
    assert config._region_code("IMSG_DEFAULT_REGION", "US") == "US"
    assert capsys.readouterr().err == ""
    assert config.DEFAULT_REGION == "US"


def test_phone_library_is_not_imported_at_module_level():
    # The MCP server and local search import these modules at startup; the
    # parser's data is loaded only when a number is first normalized.
    for module in (config, db, contacts):
        assert not any(
            getattr(value, "__name__", "") == "phonenumbers" for value in vars(module).values()
        )
