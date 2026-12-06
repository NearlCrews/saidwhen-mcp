"""A refresh sync starts on its own writes nothing when nothing changed.

macOS can touch the address-book files without any card changing. Such a
refresh reads the providers, sees the same cards and the same mirror handles
as the last applied refresh, and stores nothing.
"""

from __future__ import annotations

import pytest

from saidwhen import sync
from saidwhen.store import db
from tests._chat_db_harness import open_chat_db
from tests._provider_contacts import (
    EMAIL,
    PHONE,
    add_handles,
    card,
    display_names,
    refresh_attempt,
    refresh_with,
)

SAM = card("apple:icloud:1", "Sam Example", PHONE)


def _last_seen(mirror) -> list[float]:
    return [row[0] for row in mirror.execute("SELECT last_seen FROM contact_aliases")]


def test_unchanged_refresh_writes_nothing(mirror, monkeypatch):
    add_handles(mirror, PHONE)
    assert refresh_with(mirror, monkeypatch, apple=[SAM]) == 1
    stored = _last_seen(mirror)

    assert refresh_with(mirror, monkeypatch, apple=[SAM], skip_if_unchanged=True) == 0

    assert _last_seen(mirror) == stored
    assert refresh_attempt(mirror) == {"status": "unchanged"}
    assert not mirror.in_transaction


def test_refresh_without_the_flag_always_stores_its_result(mirror, monkeypatch):
    add_handles(mirror, PHONE)
    refresh_with(mirror, monkeypatch, apple=[SAM])
    stored = _last_seen(mirror)

    refresh_with(mirror, monkeypatch, apple=[SAM])

    assert _last_seen(mirror) != stored
    assert refresh_attempt(mirror) == {"status": "ok"}


def test_changed_card_or_new_handle_is_applied(mirror, monkeypatch):
    add_handles(mirror, PHONE)
    refresh_with(mirror, monkeypatch, apple=[SAM])

    renamed = card("apple:icloud:1", "Samuel Example", PHONE, EMAIL)
    assert refresh_with(mirror, monkeypatch, apple=[renamed], skip_if_unchanged=True) == 1
    assert display_names(mirror)[PHONE] == "Samuel Example"

    # The same cards again, but the mirror has since met the email handle.
    add_handles(mirror, EMAIL)
    assert refresh_with(mirror, monkeypatch, apple=[renamed], skip_if_unchanged=True) == 1
    assert display_names(mirror)[EMAIL] == "Samuel Example"


def test_provider_that_becomes_unreadable_is_a_change(mirror, monkeypatch):
    add_handles(mirror, PHONE)
    google = [card("google:people/1", "Sam Example", PHONE)]
    refresh_with(mirror, monkeypatch, apple=[SAM], google=google)

    refresh_with(mirror, monkeypatch, apple=[SAM], google=None, skip_if_unchanged=True)

    assert refresh_attempt(mirror) == {"status": "ok"}


def test_unreadable_record_of_the_last_stored_refresh_is_a_change(mirror, monkeypatch):
    add_handles(mirror, PHONE)
    refresh_with(mirror, monkeypatch, apple=[SAM])
    mirror.execute(
        "UPDATE integration_state SET value='{not json' WHERE key=?",
        (db._CONTACT_PLAN_DIGEST_KEY,),
    )
    mirror.commit()

    refresh_with(mirror, monkeypatch, apple=[SAM], skip_if_unchanged=True)

    assert refresh_attempt(mirror) == {"status": "ok"}


@pytest.fixture
def skip_flags(monkeypatch) -> list[bool]:
    """Record ``skip_if_unchanged`` of every refresh instead of running it."""
    seen: list[bool] = []

    def recording_refresh(conn, *, skip_if_unchanged=False, **_kwargs):
        seen.append(skip_if_unchanged)
        return 0

    monkeypatch.setattr(db, "refresh_contact_names", recording_refresh)
    return seen


@pytest.mark.parametrize(
    ("reason", "skipped"),
    [
        ("explicit", False),
        ("timer", False),
        ("no_names", True),
        ("addressbook", True),
        ("new_handle", True),
    ],
)
def test_only_a_refresh_sync_found_the_reason_for_may_be_skipped(
    mirror, chat_db, monkeypatch, skip_flags, reason, skipped
):
    monkeypatch.setattr(
        sync, "_contact_refresh_due", lambda *_args, **_kwargs: sync._ContactRefresh(reason, None)
    )

    with open_chat_db(chat_db) as source:
        sync._sync_contact_phase(mirror, {}, source)

    assert skip_flags == [skipped]


def test_standalone_refresh_always_stores_its_result(mirror, monkeypatch, skip_flags):
    monkeypatch.setattr(sync, "embed_and_upsert", lambda *_args, **_kwargs: 0)

    sync._run_cli(sync._parse_cli(["--refresh-names"]))

    assert skip_flags == [False]
