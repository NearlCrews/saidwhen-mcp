"""Nicknames are searchable aliases and never a display name."""

from __future__ import annotations

import pytest

from saidwhen.store import contacts, db
from tests._provider_contacts import (
    EMAIL,
    PHONE,
    add_handles,
    alias_rows,
    card,
    create_address_book_source,
    display_names,
    load_google_pages,
    nth_address,
    refresh_with,
    use_real_address_book,
)

SAM = card("apple:icloud:7", "Sam Example", PHONE, EMAIL, nicknames=["Sammy"])


def test_address_book_nickname_is_loaded(tmp_path):
    source = tmp_path / "icloud" / "AddressBook-v22.abcddb"
    create_address_book_source(
        source,
        phones=[(1, "555-123-0001"), (2, "555-123-0002")],
        emails=[(1, "Sam@Example.com")],
        names={1: ("Sam", "Example"), 2: ("Arlo", "Example")},
        nicknames={1: "  Sammy "},
    )

    cards, rows_read = db._read_abcddb_snapshot(source, max_rows=10)

    assert cards == [
        db.ContactCard(
            key="apple:icloud:1",
            name="Sam Example",
            addresses=(PHONE, "sam@example.com"),
            nicknames=("Sammy",),
        ),
        db.ContactCard(key="apple:icloud:2", name="Arlo Example", addresses=(nth_address(2),)),
    ]
    assert rows_read == 3


def test_address_book_without_a_nickname_column_still_loads(tmp_path, monkeypatch, capsys):
    root = tmp_path / "Sources"
    create_address_book_source(
        root / "icloud" / "AddressBook-v22.abcddb",
        phones=[(1, "555-123-0001")],
        names={1: ("Sam", "Example")},
    )
    use_real_address_book(monkeypatch, root)

    snapshot = db._load_apple_contacts()

    assert snapshot == db.ProviderSnapshot(
        (db.ContactCard(key="apple:icloud:1", name="Sam Example", addresses=(PHONE,)),),
        ok=True,
    )
    # Skipped silently: an older schema is not a failure.
    assert capsys.readouterr().err == ""


def test_oversized_address_book_nickname_discards_the_snapshot(tmp_path, monkeypatch):
    source = tmp_path / "icloud" / "AddressBook-v22.abcddb"
    create_address_book_source(
        source,
        phones=[(1, "555-123-0001")],
        nicknames={1: "n" * 65},
    )
    monkeypatch.setattr(db, "_PROVIDER_CONTACT_FIELD_MAX_BYTES", 64)

    with pytest.raises(RuntimeError, match="nickname exceeded its byte limit"):
        db._read_abcddb_snapshot(source, max_rows=10)


def test_google_nicknames_are_requested_and_loaded(monkeypatch):
    list_kwargs: dict[str, object] = {}

    people = [
        {
            "resourceName": "people/1",
            "names": [{"displayName": "Sam Example"}],
            "nicknames": [{"value": " Sammy "}, {"value": ""}, {"value": "Sammy"}],
            "phoneNumbers": [{"value": "555-123-0001"}],
            "emailAddresses": [{"value": "Sam@Example.com"}],
        },
        # A nickname alone does not make a contact.
        {
            "resourceName": "people/2",
            "nicknames": [{"value": "Nameless"}],
            "phoneNumbers": [{"value": "555-123-0002"}],
        },
    ]

    snapshot = load_google_pages(monkeypatch, [{"connections": people}], list_kwargs)

    assert "nicknames" in str(list_kwargs["personFields"]).split(",")
    assert snapshot == db.ProviderSnapshot(
        (
            db.ContactCard(
                key="google:people/1",
                name="Sam Example",
                addresses=(PHONE, EMAIL),
                nicknames=("Sammy",),
            ),
        ),
        ok=True,
    )


@pytest.mark.parametrize(
    "nicknames",
    [
        "Sammy",
        [{"value": 7}],
        ["Sammy"],
        [{"value": "n" * (16 * 1024 + 1)}],
        [{"value": "Sammy"}] * 101,
    ],
)
def test_malformed_google_nicknames_discard_the_snapshot(monkeypatch, nicknames):
    person = {
        "resourceName": "people/1",
        "names": [{"displayName": "Sam Example"}],
        "nicknames": nicknames,
        "phoneNumbers": [{"value": "555-123-0001"}],
    }

    snapshot = load_google_pages(monkeypatch, [{"connections": [person]}])

    assert snapshot == db.ProviderSnapshot()


def test_nickname_resolves_the_person_but_is_never_the_display_name(mirror, monkeypatch):
    add_handles(mirror, PHONE, EMAIL)

    refresh_with(mirror, monkeypatch, apple=[SAM])

    assert display_names(mirror) == {PHONE: "Sam Example", EMAIL: "Sam Example"}
    assert alias_rows(mirror) == {
        (PHONE, "Sam Example", "apple", "apple:icloud:7"),
        (PHONE, "Sammy", "apple-nickname", "apple:icloud:7"),
        (EMAIL, "Sam Example", "apple", "apple:icloud:7"),
        (EMAIL, "Sammy", "apple-nickname", "apple:icloud:7"),
    }
    resolved = contacts.resolve_identity(mirror, "sammy")
    assert resolved["status"] == "unique"
    assert resolved["candidates"][0]["name"] == "Sam Example"
    assert resolved["candidates"][0]["addresses"] == [PHONE, EMAIL]


def test_nickname_is_not_the_display_name_even_when_it_is_the_newest_alias(mirror, monkeypatch):
    add_handles(mirror, PHONE)
    refresh_with(
        mirror,
        monkeypatch,
        google=[card("google:people/1", "Sam Example", PHONE, nicknames=["Sammy"])],
    )
    mirror.execute("UPDATE contact_aliases SET last_seen=last_seen+60 WHERE alias='Sammy'")
    mirror.commit()

    assert db.refresh_contact_names(mirror) == 0
    assert display_names(mirror) == {PHONE: "Sam Example"}

    # The card keeps its nickname but loses the number: no name is left.
    refresh_with(mirror, monkeypatch, google=[])
    assert display_names(mirror) == {PHONE: PHONE}


def test_nickname_equal_to_the_name_is_not_stored_twice(mirror, monkeypatch):
    add_handles(mirror, PHONE)

    refresh_with(
        mirror,
        monkeypatch,
        apple=[card("apple:icloud:7", "Sam Example", PHONE, nicknames=["sam example", " "])],
    )

    assert alias_rows(mirror) == {(PHONE, "Sam Example", "apple", "apple:icloud:7")}


def test_nickname_is_retired_with_its_provider_and_kept_when_unreadable(mirror, monkeypatch):
    add_handles(mirror, PHONE)
    refresh_with(
        mirror,
        monkeypatch,
        apple=[card("apple:icloud:7", "Sam Example", PHONE, nicknames=["Sammy"])],
    )
    nickname = (PHONE, "Sammy", "apple-nickname", "apple:icloud:7")

    # Unreadable: the last known nickname stays current.
    refresh_with(mirror, monkeypatch, apple=None, google=[])
    assert nickname in alias_rows(mirror)

    # Read again, nickname removed from the card: retired, still on record.
    refresh_with(mirror, monkeypatch, apple=[card("apple:icloud:7", "Sam Example", PHONE)])
    assert nickname not in alias_rows(mirror)
    assert nickname in alias_rows(mirror, current_only=False)
    assert display_names(mirror) == {PHONE: "Sam Example"}
