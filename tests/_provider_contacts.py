"""Synthetic Apple/Google contact snapshots for the contact-refresh tests."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import pytest

from saidwhen.integrations import google_api
from saidwhen.store import db

ProviderCards = Iterable[db.ContactCard] | Mapping[str, str] | None

# An autouse fixture in ``conftest.py`` replaces the loader with a refusing
# stub for the length of each test, so the real one is taken here, at import.
# Import this module at the top of a test file, never inside a test.
_REAL_LOAD_APPLE_CONTACTS = db._load_apple_contacts


def nth_address(index: int) -> str:
    """Return the synthetic phone number with this index."""
    return f"+1555123{index:04d}"


PHONE = nth_address(1)
EMAIL = "sam@example.com"


def card(key: str, name: str, *addresses: str, nicknames: Iterable[str] = ()) -> db.ContactCard:
    """Build one provider card the way a loader does: trimmed, addresses as keys."""
    return db.ContactCard(
        key=key,
        name=name.strip(),
        addresses=tuple(dict.fromkeys(db.address_key(address) for address in addresses)),
        nicknames=tuple(nickname.strip() for nickname in nicknames),
    )


def use_providers(
    monkeypatch: pytest.MonkeyPatch,
    *,
    apple: ProviderCards = None,
    google: ProviderCards = None,
) -> None:
    """Make the next refresh read these cards.

    ``None`` is a provider that could not be read; an empty collection is a
    successful read of an empty address book; a mapping is ``{address: name}``
    with no record IDs.
    """

    def snapshot(source: str, cards: ProviderCards) -> db.ProviderSnapshot:
        if cards is None:
            return db.ProviderSnapshot()
        if isinstance(cards, Mapping):
            cards = [
                card(f"{source}:{db.address_key(address)}", name, address)
                for address, name in cards.items()
            ]
        return db.ProviderSnapshot(tuple(cards), ok=True)

    apple_snapshot = snapshot("apple", apple)
    google_snapshot = snapshot("google", google)
    monkeypatch.setattr(db, "_load_apple_contacts", lambda: apple_snapshot)
    monkeypatch.setattr(db, "_load_google_contacts", lambda: google_snapshot)


def refresh_with(
    mirror: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    *,
    apple: ProviderCards = None,
    google: ProviderCards = None,
    **refresh_kwargs: Any,
) -> int:
    """Refresh the mirror's contact names from these cards (see ``use_providers``).

    Other keywords go to ``db.refresh_contact_names``, whose result is returned.
    """
    use_providers(monkeypatch, apple=apple, google=google)
    return db.refresh_contact_names(mirror, **refresh_kwargs)


def use_real_address_book(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Make the real Apple loader read the AddressBook sources under ``root``."""
    monkeypatch.setattr(db, "_APPLE_ADDRESSBOOK_ROOT", root)
    monkeypatch.setattr(db, "_load_apple_contacts", _REAL_LOAD_APPLE_CONTACTS)


def add_handles(mirror: sqlite3.Connection, *addresses: str) -> None:
    """Add unnamed mirror handles, as a first sync stores them."""
    for address in addresses:
        db.upsert_contact(mirror, address, address)
    mirror.commit()


def add_alias(
    mirror: sqlite3.Connection,
    address: str,
    alias: str,
    *,
    source: str = "apple",
    person_key: str | None = None,
    current: bool = True,
    last_seen: float = 1.0,
) -> None:
    """Insert one ``contact_aliases`` row exactly as given; the caller commits.

    ``person_key=None`` stores NULL, as a mirror from before person keys holds it.
    """
    mirror.execute(
        "INSERT INTO contact_aliases"
        "(address,alias,source,is_current,last_seen,person_key) VALUES(?,?,?,?,?,?)",
        (address, alias, source, int(current), last_seen, person_key),
    )


def refresh_attempt(mirror: sqlite3.Connection) -> object:
    """Return the recorded outcome of the last refresh attempt."""
    return db.get_integration_state(mirror, db.CONTACT_REFRESH_ATTEMPT_KEY)


def display_names(mirror: sqlite3.Connection) -> dict[str, str]:
    """Return ``{address: display name}`` of every mirror contact."""
    return {
        row["address"]: row["display_name"]
        for row in mirror.execute("SELECT address,display_name FROM contacts")
    }


def alias_rows(
    mirror: sqlite3.Connection, *, current_only: bool = True
) -> set[tuple[str, str, str, str]]:
    """Return ``(address, alias, source, person_key)`` of the stored aliases."""
    clause = "WHERE is_current=1" if current_only else ""
    return {
        (row["address"], row["alias"], row["source"], row["person_key"])
        for row in mirror.execute(
            f"SELECT address,alias,source,person_key FROM contact_aliases {clause}"
        )
    }


def person_keys(mirror: sqlite3.Connection) -> dict[str, set[str]]:
    """Return the current person keys stored for each address."""
    keys: dict[str, set[str]] = {}
    for address, _alias, _source, person_key in alias_rows(mirror):
        keys.setdefault(address, set()).add(person_key)
    return keys


def create_address_book_source(
    path: Path,
    *,
    phones: list[tuple[int, str]] | None = None,
    emails: list[tuple[int, str]] | None = None,
    names: Mapping[int, tuple[str, str]] | None = None,
    nicknames: Mapping[int, str] | None = None,
) -> None:
    """Create a synthetic AddressBook database.

    People are named ``Person<id> Example`` unless ``names`` gives
    ``(first, last)``. The ``ZNICKNAME`` column exists only when
    ``nicknames`` is given.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    nickname_column = ", ZNICKNAME TEXT" if nicknames is not None else ""
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE ZABCDRECORD "
            f"(Z_PK INTEGER, ZFIRSTNAME TEXT, ZLASTNAME TEXT, ZORGANIZATION TEXT{nickname_column})"
        )
        connection.execute("CREATE TABLE ZABCDPHONENUMBER (ZOWNER INTEGER, ZFULLNUMBER TEXT)")
        connection.execute("CREATE TABLE ZABCDEMAILADDRESS (ZOWNER INTEGER, ZADDRESS TEXT)")
        person_ids = sorted({person_id for person_id, _ in [*(phones or []), *(emails or [])]})
        for person_id in person_ids:
            first, last = (names or {}).get(person_id, (f"Person{person_id}", "Example"))
            connection.execute(
                "INSERT INTO ZABCDRECORD (Z_PK, ZFIRSTNAME, ZLASTNAME) VALUES (?, ?, ?)",
                (person_id, first, last),
            )
        for person_id, nickname in (nicknames or {}).items():
            connection.execute(
                "UPDATE ZABCDRECORD SET ZNICKNAME=? WHERE Z_PK=?", (nickname, person_id)
            )
        connection.executemany("INSERT INTO ZABCDPHONENUMBER VALUES (?, ?)", phones or [])
        connection.executemany("INSERT INTO ZABCDEMAILADDRESS VALUES (?, ?)", emails or [])


def fake_people_service(pages, list_kwargs=None):
    """Build a service stub whose people().connections().list().execute()
    returns ``pages[0]`` then ``pages[1]`` etc.

    ``list_next(request, response)`` returns the next request iff the
    response had a ``nextPageToken``; otherwise None. ``list_kwargs``, when
    given, records the arguments of the first ``list`` call.
    """
    state = {"i": 0}

    class _Request:
        def execute(self):
            page = pages[state["i"]]
            state["i"] += 1
            return page

    class _Connections:
        def list(self, **kwargs):
            if list_kwargs is not None:
                list_kwargs.update(kwargs)
            return _Request()

        def list_next(self, request, response):
            if "nextPageToken" in response and state["i"] < len(pages):
                return _Request()
            return None

    class _People:
        def connections(self):
            return _Connections()

    class _Service:
        def people(self):
            return _People()

    return _Service()


def load_google_pages(
    monkeypatch: pytest.MonkeyPatch, pages: list[Any], list_kwargs: dict[str, Any] | None = None
) -> db.ProviderSnapshot:
    """Run the real Google loader against ``fake_people_service(pages, list_kwargs)``.

    The loader's cache is left as it is: empty at the start of a test, or
    whatever the test seeded.
    """
    monkeypatch.setattr(
        google_api,
        "get_people_service",
        lambda **_kwargs: fake_people_service(pages, list_kwargs),
    )
    return db._load_google_contacts()
