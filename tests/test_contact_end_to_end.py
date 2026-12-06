"""Provider cards through a refresh to a resolved identity, in one pass.

The loader, linking, and matching tests each cover one stage. These follow
one synthetic address book through all of them, as an agent would see it.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from saidwhen.store import contacts
from tests._provider_contacts import add_handles, card, display_names, nth_address, refresh_with

OLD, NEW, MAIL = nth_address(1), nth_address(2), "alice@example.com"
SHARED, BRAM, CAROL, JOSE = (nth_address(index) for index in range(3, 7))

_ALICE_GMAIL = card("apple:gmail:7", "Alice Example", MAIL)
_BRAM = card("apple:icloud:2", "Bram Example", BRAM, SHARED)
_CAROL = card("apple:icloud:3", "Carol Example", CAROL, nicknames=["Mom"])
_JOSE = card("apple:icloud:4", "José O’Hara", JOSE)


def _refresh(
    mirror: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    *,
    alice_numbers: tuple[str, ...] = (OLD, NEW, SHARED),
    with_carol: bool = True,
) -> None:
    cards = [card("apple:icloud:1", "Alice Example", *alice_numbers), _ALICE_GMAIL, _BRAM, _JOSE]
    if with_carol:
        cards.append(_CAROL)
    refresh_with(mirror, monkeypatch, apple=cards)


@pytest.fixture
def address_book(mirror: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    add_handles(mirror, OLD, NEW, MAIL, SHARED, BRAM, CAROL, JOSE)
    _refresh(mirror, monkeypatch)
    return mirror


def _resolved(mirror: sqlite3.Connection, query: str) -> tuple[Any, ...]:
    result = contacts.resolve_identity(mirror, query)
    return (
        result["status"],
        result["match"],
        result["former_name"],
        [(candidate["name"], candidate["addresses"]) for candidate in result["candidates"]],
    )


def test_one_person_across_two_accounts_is_one_candidate(address_book):
    assert _resolved(address_book, "Alice Example") == (
        "unique",
        "exact",
        False,
        [("Alice Example", [OLD, NEW, MAIL])],
    )


def test_shared_number_is_labelled_and_belongs_to_neither_person(address_book):
    assert display_names(address_book)[SHARED] == "Alice Example or Bram Example"
    assert _resolved(address_book, "Bram Example")[3] == [("Bram Example", [BRAM])]
    status, match, _former, candidates = _resolved(address_book, "Alice")
    assert (status, match) == ("ambiguous", "word")
    assert sorted(name for name, _addresses in candidates) == [
        "Alice Example",
        "Alice Example or Bram Example",
    ]


def test_nickname_and_folded_spelling_find_the_card_name(address_book):
    assert _resolved(address_book, "Mom")[3] == [("Carol Example", [CAROL])]
    assert display_names(address_book)[CAROL] == "Carol Example"
    assert _resolved(address_book, "Jose O'Hara")[:2] == ("unique", "exact")


def test_number_removed_from_a_card_leaves_the_person(address_book, monkeypatch):
    _refresh(address_book, monkeypatch, alice_numbers=(NEW, SHARED))

    assert display_names(address_book)[OLD] == OLD
    assert _resolved(address_book, "Alice Example")[3] == [("Alice Example", [NEW, MAIL])]
    assert _resolved(address_book, OLD)[3] == [(OLD, [OLD])]


def test_deleted_card_is_found_only_as_a_former_name(address_book, monkeypatch):
    _refresh(address_book, monkeypatch, with_carol=False)

    for query in ("Carol Example", "Mom"):
        assert _resolved(address_book, query) == ("unique", "exact", True, [(CAROL, [CAROL])])
