"""An address only differently named cards name gets one combined label.

Two or three names are joined with " or "; four or more is a switchboard and
stays unnamed. The address belongs to none of those people. The label is a
last resort: a single name from the other provider, or a legacy alias, wins.
"""

from __future__ import annotations

from saidwhen import config
from saidwhen.store import contacts, db
from tests._provider_contacts import (
    add_alias,
    add_handles,
    alias_rows,
    card,
    display_names,
    nth_address,
    refresh_with,
)

SHARED = nth_address(0)
ALICE_PHONE = nth_address(1)
BRAM_EMAIL = "bram@example.com"
ALICE = card("apple:icloud:1", "Alice Example", SHARED, ALICE_PHONE, nicknames=["Ali"])
BRAM = card("apple:icloud:2", "bram Example", SHARED, BRAM_EMAIL)
CAROL = card("apple:icloud:3", "Carol Example", SHARED)
DOV = card("apple:icloud:4", "Dov Example", SHARED)


def _refresh(mirror, monkeypatch, **providers) -> None:
    add_handles(mirror, SHARED, ALICE_PHONE, BRAM_EMAIL)
    refresh_with(mirror, monkeypatch, **providers)


def test_two_names_share_one_label_and_no_identity(mirror, monkeypatch):
    _refresh(mirror, monkeypatch, apple=[BRAM, ALICE])

    assert display_names(mirror) == {
        SHARED: "Alice Example or bram Example",
        ALICE_PHONE: "Alice Example",
        BRAM_EMAIL: "bram Example",
    }
    # One label row under the address's own key: neither person's name or
    # nickname is stored on the shared address.
    assert alias_rows(mirror) == {
        (SHARED, "Alice Example or bram Example", "apple", f"shared:{SHARED}"),
        (ALICE_PHONE, "Alice Example", "apple", "apple:icloud:1"),
        (ALICE_PHONE, "Ali", "apple-nickname", "apple:icloud:1"),
        (BRAM_EMAIL, "bram Example", "apple", "apple:icloud:2"),
    }
    alice = contacts.resolve_identity(mirror, "Alice Example")
    assert alice["status"] == "unique"
    assert alice["candidates"][0]["addresses"] == [ALICE_PHONE]
    shared = contacts.resolve_identity(mirror, SHARED)
    assert shared["status"] == "unique"
    assert shared["candidates"][0]["identity_key"] == f"shared:{SHARED}"
    assert shared["candidates"][0]["addresses"] == [SHARED]


def test_three_names_are_sorted_without_regard_to_case(mirror, monkeypatch):
    _refresh(mirror, monkeypatch, apple=[CAROL, BRAM, ALICE])

    assert display_names(mirror)[SHARED] == "Alice Example or bram Example or Carol Example"


def test_four_names_leave_the_address_unnamed(mirror, monkeypatch):
    _refresh(mirror, monkeypatch, apple=[ALICE, BRAM, CAROL, DOV])

    assert display_names(mirror) == {
        SHARED: SHARED,
        ALICE_PHONE: "Alice Example",
        BRAM_EMAIL: "bram Example",
    }
    assert not any(address == SHARED for address, *_ in alias_rows(mirror))


def test_same_named_cards_on_one_address_are_one_person(mirror, monkeypatch):
    _refresh(
        mirror,
        monkeypatch,
        apple=[ALICE, card("apple:gmail:9", "alice  EXAMPLE", SHARED), BRAM],
    )

    # Three cards, two names.
    assert display_names(mirror)[SHARED] == "alice  EXAMPLE or bram Example"
    refresh_with(
        mirror,
        monkeypatch,
        apple=[ALICE, card("apple:gmail:9", "alice  EXAMPLE", SHARED)],
    )

    # Two cards, one name: an ordinary address of the linked person, named by
    # the card with the lowest key.
    assert display_names(mirror)[SHARED] == "alice  EXAMPLE"
    assert {key for address, _, _, key in alias_rows(mirror) if address == SHARED} == {
        "apple:gmail:9"
    }


def test_label_too_long_to_store_leaves_the_address_unnamed(mirror, monkeypatch):
    monkeypatch.setattr(config, "MIRROR_CONTACT_MAX_FIELD_CHARS", 32)

    _refresh(mirror, monkeypatch, apple=[ALICE, BRAM, CAROL])

    assert display_names(mirror)[SHARED] == SHARED
    assert display_names(mirror)[ALICE_PHONE] == "Alice Example"


def test_shared_addresses_inside_google_get_the_label_too(mirror, monkeypatch):
    _refresh(
        mirror,
        monkeypatch,
        google=[
            card("google:people/1", "Alice Example", SHARED),
            card("google:people/2", "Bram Example", SHARED),
        ],
    )

    assert alias_rows(mirror) == {
        (SHARED, "Alice Example or Bram Example", "google", f"shared:{SHARED}")
    }


def test_single_name_from_the_other_provider_outranks_the_label(mirror, monkeypatch):
    # Apple has the address on two differently named cards; Google has it on
    # one. Google's name is the better answer, and it makes the address part
    # of that person, linked to the same-named Apple card.
    google = [card("google:people/1", "Alice Example", SHARED, ALICE_PHONE)]
    _refresh(mirror, monkeypatch, apple=[ALICE, BRAM], google=google)

    shared_rows = {
        (SHARED, "Alice Example", "google", "apple:icloud:1"),
    }
    assert {row for row in alias_rows(mirror) if row[0] == SHARED} == shared_rows
    assert display_names(mirror)[SHARED] == "Alice Example"
    alice = contacts.resolve_identity(mirror, "Alice Example")
    assert alice["status"] == "unique"
    assert alice["candidates"][0]["addresses"] == [SHARED, ALICE_PHONE]

    # The same holds while Apple cannot be read.
    refresh_with(mirror, monkeypatch, apple=None, google=google)

    assert {row for row in alias_rows(mirror) if row[0] == SHARED} == shared_rows

    # Once nothing names the address on its own, the label is what is left.
    refresh_with(mirror, monkeypatch, apple=[ALICE, BRAM], google=[])

    assert display_names(mirror)[SHARED] == "Alice Example or bram Example"


def test_legacy_name_outranks_the_label(mirror, monkeypatch):
    add_handles(mirror, SHARED)
    add_alias(mirror, SHARED, "Family Example", source="legacy", person_key=f"legacy:{SHARED}")
    mirror.commit()

    _refresh(mirror, monkeypatch, apple=[ALICE, BRAM])

    assert display_names(mirror)[SHARED] == "Family Example"
    assert {row for row in alias_rows(mirror) if row[0] == SHARED} == {
        (SHARED, "Family Example", "legacy", f"legacy:{SHARED}")
    }


def test_apple_label_is_not_doubled_by_a_google_label(mirror, monkeypatch):
    _refresh(
        mirror,
        monkeypatch,
        apple=[ALICE, BRAM],
        google=[
            card("google:people/1", "Carol Example", SHARED),
            card("google:people/2", "Dov Example", SHARED),
        ],
    )

    assert {row for row in alias_rows(mirror) if row[0] == SHARED} == {
        (SHARED, "Alice Example or bram Example", "apple", f"shared:{SHARED}")
    }


def test_google_shared_label_is_not_added_to_an_address_apple_names(mirror, monkeypatch):
    _refresh(
        mirror,
        monkeypatch,
        apple=[card("apple:icloud:1", "Alice Example", SHARED)],
        google=[
            card("google:people/1", "Alice Example", SHARED),
            card("google:people/2", "Bram Example", SHARED),
        ],
    )

    assert alias_rows(mirror) == {(SHARED, "Alice Example", "apple", "apple:icloud:1")}
    assert display_names(mirror)[SHARED] == "Alice Example"


def test_differently_named_cards_in_two_providers_keep_apple_first(mirror, monkeypatch):
    # One card per provider is not a shared address: Apple names it and the
    # Google name stays a searchable alias of the same address.
    _refresh(
        mirror,
        monkeypatch,
        apple=[card("apple:icloud:1", "Mom", SHARED)],
        google=[card("google:people/1", "Jane Example", SHARED)],
    )

    assert display_names(mirror)[SHARED] == "Mom"
    assert alias_rows(mirror) == {
        (SHARED, "Mom", "apple", "apple:icloud:1"),
        (SHARED, "Jane Example", "google", "google:people/1"),
    }


def test_single_name_replaces_a_label_whose_provider_cannot_be_read(mirror, monkeypatch):
    # Apple stored the label, then became unreadable, so its aliases are kept
    # as they were. Google's single name for the address must still win.
    other = nth_address(9)
    add_handles(mirror, SHARED, other)
    refresh_with(
        mirror,
        monkeypatch,
        apple=[
            card("apple:icloud:1", "Alice Example", SHARED),
            card("apple:icloud:2", "Bram Example", SHARED),
        ],
    )
    assert display_names(mirror)[SHARED] == "Alice Example or Bram Example"

    refresh_with(
        mirror,
        monkeypatch,
        apple=None,
        google=[card("google:people/3", "Carol Example", SHARED, other)],
    )

    assert display_names(mirror) == {SHARED: "Carol Example", other: "Carol Example"}
    carol = contacts.resolve_identity(mirror, "Carol Example")
    assert carol["status"] == "unique"
    assert carol["candidates"][0]["addresses"] == [SHARED, other]
    # The label is retired: its words no longer find Carol's address.
    assert alias_rows(mirror) == {
        (SHARED, "Carol Example", "google", "google:people/3"),
        (other, "Carol Example", "google", "google:people/3"),
    }
    assert contacts.resolve_identity(mirror, "Bram")["former_name"] is True


def test_stored_label_ranks_after_every_single_name_when_read(mirror):
    # A mirror that already holds a current label beside a single name, as a
    # refresh before the label was retired left it.
    other = nth_address(9)
    add_handles(mirror, SHARED, other, ALICE_PHONE)
    label = "Alice Example or Bram Example"
    add_alias(mirror, SHARED, label, person_key=f"shared:{SHARED}", last_seen=9.0)
    add_alias(mirror, SHARED, "Carol Example", source="google", person_key="google:people/3")
    add_alias(mirror, other, "Carol Example", source="google", person_key="google:people/3")
    add_alias(mirror, ALICE_PHONE, label, person_key=f"shared:{ALICE_PHONE}", last_seen=9.0)
    add_alias(
        mirror, ALICE_PHONE, "Family Example", source="legacy", person_key=f"legacy:{ALICE_PHONE}"
    )

    db._apply_preferred_contact_names(mirror)

    assert display_names(mirror) == {
        SHARED: "Carol Example",
        other: "Carol Example",
        ALICE_PHONE: "Family Example",
    }
    carol = contacts.resolve_identity(mirror, "Carol Example")
    assert carol["status"] == "unique"
    assert carol["candidates"][0]["identity_key"] == "google:people/3"
    assert carol["candidates"][0]["addresses"] == [SHARED, other]
    family = contacts.resolve_identity(mirror, "Family Example")
    assert family["candidates"][0]["identity_key"] == f"legacy:{ALICE_PHONE}"
