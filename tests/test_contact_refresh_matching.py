"""Provider names reach every matching mirror handle, and leave with the card.

Mirror handles that differ only in formatting share one comparison key. A
display name is the current Apple name, else the current Google name, else a
current legacy alias, else the raw address.
"""

from __future__ import annotations

import pytest

from saidwhen.store import db
from tests._provider_contacts import (
    EMAIL,
    PHONE,
    add_alias,
    add_handles,
    alias_rows,
    card,
    display_names,
    refresh_attempt,
    refresh_with,
)


def test_contact_refresh_names_every_mirror_handle_sharing_one_normalized_key(mirror, monkeypatch):
    handles = ["+15551234567", "5551234567", "Pat@Example.com", "pat@example.com"]
    add_handles(mirror, *handles)

    refresh_with(
        mirror,
        monkeypatch,
        apple={"+15551234567": "Alice Example", "pat@example.com": "Pat Example"},
    )

    assert db.get_contact_names(mirror, list(handles)) == {
        "+15551234567": "Alice Example",
        "5551234567": "Alice Example",
        "Pat@Example.com": "Pat Example",
        "pat@example.com": "Pat Example",
    }


def test_number_removed_from_a_card_reverts_to_the_raw_address(mirror, monkeypatch):
    add_handles(mirror, PHONE, EMAIL)
    refresh_with(mirror, monkeypatch, apple=[card("apple:icloud:1", "Sam Example", PHONE, EMAIL)])
    assert display_names(mirror) == {PHONE: "Sam Example", EMAIL: "Sam Example"}
    changed: set[str] = set()

    # The phone number was deleted from the card; the card itself remains.
    refreshed = refresh_with(
        mirror,
        monkeypatch,
        apple=[card("apple:icloud:1", "Sam Example", EMAIL)],
        changed_addresses=changed,
    )

    assert refreshed == 1

    assert changed == {PHONE}
    assert display_names(mirror) == {PHONE: PHONE, EMAIL: "Sam Example"}
    # The former name stays searchable but is no longer current.
    assert (PHONE, "Sam Example", "apple", "apple:icloud:1") not in alias_rows(mirror)
    assert (PHONE, "Sam Example", "apple", "apple:icloud:1") in alias_rows(
        mirror, current_only=False
    )


def test_partial_snapshot_names_addresses_but_retires_nothing(mirror, monkeypatch):
    add_handles(mirror, PHONE, EMAIL)
    refresh_with(
        mirror,
        monkeypatch,
        apple=[card("apple:icloud:1", "Sam Example", PHONE, EMAIL, nicknames=["Sammy"])],
    )
    before = alias_rows(mirror)

    # The AppleScript fallback reports phone numbers only.
    fallback = db.ProviderSnapshot.from_apple_phone_names({PHONE: "Samuel Example"})
    monkeypatch.setattr(db, "_load_apple_contacts", lambda: fallback)
    db.refresh_contact_names(mirror)

    assert before <= alias_rows(mirror)
    assert display_names(mirror)[EMAIL] == "Sam Example"


def test_number_removed_from_the_apple_card_falls_back_to_the_google_name(mirror, monkeypatch):
    add_handles(mirror, PHONE)
    refresh_with(
        mirror,
        monkeypatch,
        apple=[card("apple:icloud:1", "Mom", PHONE)],
        google=[card("google:people/1", "Jane Example", PHONE)],
    )
    assert display_names(mirror) == {PHONE: "Mom"}

    refresh_with(
        mirror,
        monkeypatch,
        apple=[],
        google=[card("google:people/1", "Jane Example", PHONE)],
    )

    assert display_names(mirror) == {PHONE: "Jane Example"}


@pytest.mark.parametrize("unreadable", ["apple", "google"])
def test_unreadable_provider_keeps_its_last_known_names(mirror, monkeypatch, unreadable):
    add_handles(mirror, PHONE)
    cards = [card(f"{unreadable}:record-1", "Sam Example", PHONE)]
    refresh_with(mirror, monkeypatch, **{unreadable: cards})
    before = alias_rows(mirror)

    # This run the provider cannot be read; the other one reads an empty book.
    other = "google" if unreadable == "apple" else "apple"

    assert refresh_with(mirror, monkeypatch, **{unreadable: None, other: []}) == 0
    assert display_names(mirror) == {PHONE: "Sam Example"}
    assert alias_rows(mirror) == before


def test_no_readable_provider_changes_nothing(mirror, monkeypatch):
    db.upsert_contact(mirror, PHONE, "Sam Example")
    mirror.commit()

    assert refresh_with(mirror, monkeypatch) == 0

    assert display_names(mirror) == {PHONE: "Sam Example"}
    assert refresh_attempt(mirror) == {"status": "no_provider_data"}


def _add_legacy_name(mirror, address: str, name: str) -> None:
    """Store a name the way a mirror from before source tracking holds it."""
    db.upsert_contact(mirror, address, name)
    add_alias(mirror, address, name, source="legacy", person_key=f"legacy:{address}")
    mirror.commit()


def test_legacy_alias_names_an_address_no_provider_lists(mirror, monkeypatch):
    _add_legacy_name(mirror, PHONE, "Old Example")

    assert refresh_with(mirror, monkeypatch, apple=[]) == 0

    assert display_names(mirror) == {PHONE: "Old Example"}


def test_provider_name_replaces_a_legacy_alias_for_good(mirror, monkeypatch):
    _add_legacy_name(mirror, PHONE, "Old Example")
    refresh_with(mirror, monkeypatch, apple=[card("apple:icloud:1", "Sam Example", PHONE)])
    assert display_names(mirror) == {PHONE: "Sam Example"}
    assert (PHONE, "Old Example", "legacy", f"legacy:{PHONE}") not in alias_rows(mirror)

    # Removing the number must not bring the pre-tracking name back.
    refresh_with(mirror, monkeypatch, apple=[])

    assert display_names(mirror) == {PHONE: PHONE}
    assert (PHONE, "Old Example", "legacy", f"legacy:{PHONE}") in alias_rows(
        mirror, current_only=False
    )


def test_rename_queues_the_chats_of_the_changed_address(mirror, monkeypatch):
    add_handles(mirror, PHONE)
    db.upsert_chat(mirror, 7, "guid-7", "", PHONE)
    mirror.commit()

    refresh_with(mirror, monkeypatch, apple=[card("apple:icloud:1", "Sam Example", PHONE)])

    assert db.pending_chunk_rebuild_chat_ids(mirror) == [7]
    assert db.get_integration_state(mirror, db.CONTACT_REFRESH_KEY) == {
        "apple_count": 1,
        "google_count": 0,
        "matched_aliases": 1,
    }
    assert refresh_attempt(mirror) == {"status": "ok"}
