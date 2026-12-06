"""One person saved in several accounts is one identity.

Cards are linked when they share an address and a name, or when they are in
different accounts under the same name and no account holds two people with
that name. Every address of a linked group stores the same person key.
"""

from __future__ import annotations

import itertools

import pytest

from saidwhen import config
from saidwhen.store import contacts, db
from tests._provider_contacts import (
    EMAIL,
    PHONE,
    add_handles,
    alias_rows,
    card,
    create_address_book_source,
    display_names,
    nth_address,
    person_keys,
    refresh_with,
    use_providers,
    use_real_address_book,
)

OTHER_PHONE = nth_address(2)
THIRD_PHONE = nth_address(3)
OTHER_EMAIL = "sam.example@example.net"


def _keys(*cards: db.ContactCard) -> dict[str, str]:
    """Return ``{address: person key}`` planned for one Apple+Google card set."""
    plan = db._plan_contact_aliases(
        {
            source: db.ProviderSnapshot(
                tuple(c for c in cards if c.key.startswith(f"{source}:")), ok=True
            )
            for source in ("apple", "google")
        }
    )
    keys: dict[str, str] = {}
    for planned in plan.values():
        for address, aliases in planned.items():
            assert keys.setdefault(address, aliases.person_key) == aliases.person_key
    return keys


def test_same_name_sharing_an_address_across_apple_accounts_is_one_person():
    keys = _keys(
        card("apple:icloud:7", "Sam Example", PHONE, EMAIL),
        card("apple:gmail:3", "sam  EXAMPLE", PHONE, OTHER_EMAIL),
    )

    # The lowest Apple key names the whole group, including each card's
    # private address.
    assert keys == {
        PHONE: "apple:gmail:3",
        EMAIL: "apple:gmail:3",
        OTHER_EMAIL: "apple:gmail:3",
    }


def test_same_name_sharing_an_address_across_providers_takes_the_apple_key():
    keys = _keys(
        card("google:people/1", "José Example", PHONE, EMAIL),
        card("apple:icloud:7", "Jose Example", PHONE),
    )

    assert keys == {PHONE: "apple:icloud:7", EMAIL: "apple:icloud:7"}


def test_same_name_in_two_accounts_is_one_person_without_a_shared_address():
    assert _keys(
        card("apple:icloud:7", "Sam Example", PHONE),
        card("apple:gmail:3", "Sam Example", EMAIL),
    ) == {PHONE: "apple:gmail:3", EMAIL: "apple:gmail:3"}
    assert _keys(
        card("apple:icloud:7", "Sam Example", PHONE),
        card("google:people/1", "Sam Example", EMAIL),
    ) == {PHONE: "apple:icloud:7", EMAIL: "apple:icloud:7"}
    # Without an Apple card the lowest key is canonical.
    assert _keys(
        card("google:people/2", "Sam Example", PHONE),
        card("google:people/1", "Sam Example", PHONE, EMAIL),
    ) == {PHONE: "google:people/1", EMAIL: "google:people/1"}


def test_two_same_named_cards_in_one_account_stay_separate_everywhere():
    keys = _keys(
        card("apple:icloud:7", "Sam Example", PHONE),
        card("apple:icloud:8", "Sam Example", OTHER_PHONE),
        card("google:people/1", "Sam Example", EMAIL),
    )

    # iCloud holds two different people named Sam Example, so the Google
    # card cannot be assigned to either.
    assert keys == {
        PHONE: "apple:icloud:7",
        OTHER_PHONE: "apple:icloud:8",
        EMAIL: "google:people/1",
    }


def test_duplicate_cards_of_one_person_do_not_block_linking():
    keys = _keys(
        # The same person entered twice in iCloud: both cards share a number.
        card("apple:icloud:7", "Sam Example", PHONE),
        card("apple:icloud:8", "Sam Example", PHONE, OTHER_PHONE),
        card("google:people/1", "Sam Example", EMAIL),
    )

    assert set(keys.values()) == {"apple:icloud:7"}
    assert set(keys) == {PHONE, OTHER_PHONE, EMAIL}


def test_different_names_are_never_linked():
    keys = _keys(
        card("apple:icloud:7", "Sam Example", PHONE),
        card("google:people/1", "Samuel Example", EMAIL),
        card("google:people/2", "Arlo Example", OTHER_PHONE),
    )

    assert keys == {
        PHONE: "apple:icloud:7",
        EMAIL: "google:people/1",
        OTHER_PHONE: "google:people/2",
    }


def test_punctuation_only_names_link_like_any_other_name():
    assert _keys(
        card("apple:icloud:7", "???", PHONE),
        card("google:people/1", "???", EMAIL),
    ) == {PHONE: "apple:icloud:7", EMAIL: "apple:icloud:7"}


def test_linking_does_not_depend_on_card_order():
    cards = [
        card("apple:icloud:7", "Sam Example", PHONE),
        card("apple:icloud:8", "Sam Example", PHONE, OTHER_PHONE),
        card("apple:gmail:3", "Sam Example", EMAIL),
        card("google:people/1", "sam example", OTHER_EMAIL),
        card("google:people/2", "Arlo Example", THIRD_PHONE),
        card("apple:icloud:9", "Arlo Example", THIRD_PHONE),
    ]
    expected = _keys(*cards)

    assert expected == {
        PHONE: "apple:gmail:3",
        OTHER_PHONE: "apple:gmail:3",
        EMAIL: "apple:gmail:3",
        OTHER_EMAIL: "apple:gmail:3",
        THIRD_PHONE: "apple:icloud:9",
    }
    for order in itertools.permutations(cards):
        assert _keys(*order) == expected


def test_refresh_gives_one_identity_to_a_person_saved_in_two_accounts(mirror, monkeypatch):
    add_handles(mirror, PHONE, EMAIL)

    refresh_with(
        mirror,
        monkeypatch,
        apple=[card("apple:icloud:7", "Sam Example", PHONE)],
        google=[card("google:people/1", "Sam Example", EMAIL)],
    )

    assert display_names(mirror) == {PHONE: "Sam Example", EMAIL: "Sam Example"}
    assert person_keys(mirror) == {PHONE: {"apple:icloud:7"}, EMAIL: {"apple:icloud:7"}}
    resolved = contacts.resolve_identity(mirror, "Sam Example")
    assert resolved["status"] == "unique"
    assert resolved["candidates"][0]["addresses"] == [PHONE, EMAIL]


def test_refresh_keeps_same_account_namesakes_ambiguous(mirror, monkeypatch):
    add_handles(mirror, PHONE, OTHER_PHONE)

    refresh_with(
        mirror,
        monkeypatch,
        apple=[
            card("apple:icloud:7", "Sam Example", PHONE),
            card("apple:icloud:8", "Sam Example", OTHER_PHONE),
        ],
    )

    assert contacts.resolve_identity(mirror, "Sam Example")["status"] == "ambiguous"


def test_link_to_an_apple_person_survives_while_apple_is_unreadable(mirror, monkeypatch):
    add_handles(mirror, PHONE, EMAIL)
    google = [card("google:people/1", "Sam Example", EMAIL)]
    refresh_with(
        mirror,
        monkeypatch,
        apple=[card("apple:icloud:7", "Sam Example", PHONE)],
        google=google,
    )
    linked = alias_rows(mirror)

    # Apple Contacts cannot be read, so its card cannot be linked again.
    assert refresh_with(mirror, monkeypatch, apple=None, google=google) == 0
    assert alias_rows(mirror) == linked
    assert contacts.resolve_identity(mirror, "Sam Example")["status"] == "unique"

    # A renamed Google card is a new alias and is not held to the old link.
    refresh_with(
        mirror, monkeypatch, apple=None, google=[card("google:people/1", "Arlo Example", EMAIL)]
    )

    assert person_keys(mirror) == {PHONE: {"apple:icloud:7"}, EMAIL: {"google:people/1"}}


def test_link_survives_while_google_is_unreadable(mirror, monkeypatch):
    add_handles(mirror, PHONE, EMAIL)
    apple = [card("apple:icloud:7", "Sam Example", PHONE)]
    refresh_with(
        mirror,
        monkeypatch,
        apple=apple,
        google=[card("google:people/1", "Sam Example", EMAIL)],
    )

    assert refresh_with(mirror, monkeypatch, apple=apple, google=None) == 0
    assert person_keys(mirror) == {PHONE: {"apple:icloud:7"}, EMAIL: {"apple:icloud:7"}}


def test_cards_in_two_address_book_sources_become_one_person(tmp_path, mirror, monkeypatch):
    root = tmp_path / "Sources"
    create_address_book_source(
        root / "icloud" / "AddressBook-v22.abcddb",
        phones=[(7, "555-123-0001")],
        names={7: ("Sam", "Example")},
    )
    create_address_book_source(
        root / "gmail" / "AddressBook-v22.abcddb",
        emails=[(3, "Sam@Example.com")],
        names={3: ("Sam", "Example")},
    )
    use_real_address_book(monkeypatch, root)
    monkeypatch.setattr(db, "_load_google_contacts", db.ProviderSnapshot)
    add_handles(mirror, PHONE, EMAIL)

    db.refresh_contact_names(mirror)

    assert person_keys(mirror) == {PHONE: {"apple:gmail:3"}, EMAIL: {"apple:gmail:3"}}
    assert contacts.resolve_identity(mirror, "Sam Example")["status"] == "unique"


def test_two_database_versions_in_one_source_directory_are_one_record(tmp_path, monkeypatch):
    root = tmp_path / "Sources"
    create_address_book_source(
        root / "icloud" / "AddressBook-v22.abcddb",
        phones=[(7, "555-123-0001")],
        names={7: ("Sam", "Example")},
    )
    create_address_book_source(
        root / "icloud" / "AddressBook-v23.abcddb",
        phones=[(7, "555-123-0001")],
        emails=[(7, "Sam@Example.com")],
        names={7: ("Samuel", "Example")},
        nicknames={7: "Sammy"},
    )
    use_real_address_book(monkeypatch, root)

    # Same record key in both files: one card, not two people sharing a number.
    assert db._load_apple_contacts() == db.ProviderSnapshot(
        (
            db.ContactCard(
                key="apple:icloud:7",
                name="Sam Example",
                addresses=(PHONE, EMAIL),
                nicknames=("Sammy",),
            ),
        ),
        ok=True,
    )


def test_held_links_fail_closed_above_the_mirror_row_limit(mirror, monkeypatch):
    add_handles(mirror, EMAIL)
    google = [card("google:people/1", "Sam Example", EMAIL, nicknames=["Sammy"])]
    refresh_with(
        mirror,
        monkeypatch,
        apple=[card("apple:icloud:7", "Sam Example", PHONE)],
        google=google,
    )
    before = alias_rows(mirror)
    assert len(before) == 2

    monkeypatch.setattr(config, "MIRROR_CONTACT_MAX_ROWS", 1)
    use_providers(monkeypatch, apple=None, google=google)

    with pytest.raises(RuntimeError, match="contact row limit"):
        db.refresh_contact_names(mirror)
    assert alias_rows(mirror) == before


def test_canonical_key_prefers_apple_over_a_lower_sorting_key():
    # "apple:" happens to sort before "google:"; the preference must not
    # depend on that.
    cards = [
        card("aaa:1", "Sam Example", PHONE),
        card("apple:icloud:7", "Sam Example", PHONE),
        card("apple:icloud:9", "Sam Example", PHONE),
    ]
    linked = db._link_contact_cards(cards, db._fold_card_names(cards))

    assert set(linked.values()) == {"apple:icloud:7"}
